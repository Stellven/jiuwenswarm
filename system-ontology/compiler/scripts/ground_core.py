"""Deterministic grounding, request normalization, input preflight, and node-type lookup for intent-compiler.

Supports arbitrary request locations and normalizes multiple upstream input shapes:
  1. Structured `intent.task-input/1` JSON (via --task-dir or --input)
  2. Native request JSON ({description, target, source, ...})
  3. Planner `factory.task-input/1` JSON ({format: "factory.task-input/1", objective, subject, target, ...})
  4. Plain natural language (--text "..." with target/source defaults)

Zero LLM calls. Zero hardcoded project names.
Host absolute paths for user-supplied resources are NEVER written to request.json, ground.yaml,
or contract.yaml; they are returned separately as resource_bindings for meta.json only.
"""
import argparse
import collections
from contextlib import redirect_stdout
import csv
import hashlib
import io
import json
import os
import pathlib
import re
import subprocess
import sys

import jsonschema
import yaml

from check_core import host_path_pattern
import repo_policy as _repo_policy
from repo_policy import (
    REPOSITORY_FIELD_PATHS,
    RES_ID_RE,
    is_valid_repository,
    strip_git_suffix as _strip_git_suffix,
)

_YAML_LOADER = getattr(yaml, 'CSafeLoader', yaml.SafeLoader)

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
SKILL_ROOT = SCRIPT_DIR.parent
REFS_DIR = SKILL_ROOT / 'references'
CHECKS = yaml.safe_load((REFS_DIR / 'checks.yaml').read_text(encoding='utf-8'))

HOST_PATH = host_path_pattern(CHECKS['forbidden_in_a_contract'])

DOC_EXTS = {'.txt', '.md', '.pdf'}
DOC_ROLES = {'design_spec', 'paper', 'policy_note', 'benchmark_spec', 'reference'}
DATASET_EXTS = {'.jsonl', '.json', '.csv', '.txt'}
DATASET_ROLES = {'speed_prompts', 'quality_eval', 'calibration_ranking', 'validation_other'}
CODE_DIR_ROLES = {'patched_engine', 'reference_impl', 'local_project'}
INLINE_DOC_CHAR_LIMIT = 3000
INLINE_TOTAL_DOC_CHARS = 6000
PREVIEW_CHAR_LIMIT = 1500
CHUNK_TARGET_CHARS = 10000
MAX_CHANGED_FILES = 30
DIGEST_TEMPLATE_BY_ROLE = {
    'design_spec': 'spec_constraints',
    'policy_note': 'spec_constraints',
    'benchmark_spec': 'spec_constraints',
    'paper': 'paper_method',
    'reference': 'paper_method',
}
HEADING_RE = re.compile(r'^#{1,3}[ \t]+(.+?)[ \t#]*$', re.MULTILINE)
TAIL_TITLE_RE = re.compile(
    r'^\s*(?:#{1,6}\s*)?(?:(?:\d+|[IVX]+)(?:\.\d+)*\.?\s+)?(references|bibliography|acknowledge?ments?)\s*:?\s*$',
    re.IGNORECASE,
)
BODY_AFTER_TAIL_RE = re.compile(
    r'^\s*(?:#{1,6}\s+\S|(?i:appendix|appendices|supplementary)\b'
    r'|(?:\d{1,2}(?:\.\d+)*\.?|[A-Z]\.|[A-Z](?:\.\d+)+\.?|[IVX]+\.)\s+[A-Z][^,.;]{0,76}$)'
)
_BOUND = r'(?:<=|>=|≤|≥|\bat most|\bat least)\s*'
_NUMBER = r'(?<![\w.,])\d+(?:,\d{3})*(?:\.\d+)?'
HARD_SIGNAL_RE = re.compile(
    rf'(?:{_BOUND})?{_NUMBER}\s*(?:%|(?:GiB|GB|MB|ms|tok/s|tokens?|s)\b)'
    rf'|{_BOUND}{_NUMBER}'
    r'|\b(?:must not|default(?:s to)?[\s*_`]*off|off-mode|evictable|do not regress|non-regression|required)\b',
    re.IGNORECASE,
)
HINT_STOPWORDS = {
    'loading', 'reading', 'execution', 'request', 'resource', 'sequence', 'session', 'storage', 'secondary',
    'verification', 'constraint', 'planning', 'capture', 'proposal', 'encoding', 'communication',
    'interpretation', 'routing',
}
NEED_ID_RE = re.compile(r'^N-[a-z0-9-]+\Z')


BoilerplateTail = collections.namedtuple('BoilerplateTail', 'start title')


class PreflightError(ValueError):
    """Raised when structured task input or user-supplied workspace resources fail deterministic preflight."""


class Plain(yaml.SafeDumper):
    def ignore_aliases(self, data):
        return True


def dump_yaml(data):
    return yaml.dump(data, Dumper=Plain, sort_keys=False, default_flow_style=None, width=100000, allow_unicode=True)


def sha256_norm(path):
    return hashlib.sha256(pathlib.Path(path).read_bytes().replace(b'\r\n', b'\n')).hexdigest()


def sha256_raw(path):
    return hashlib.sha256(pathlib.Path(path).read_bytes()).hexdigest()


def slugify_id(text, prefix=''):
    slug = re.sub(r'[^a-z0-9-]+', '-', str(text).lower()).strip('-')
    if prefix:
        slug = f'{prefix}-{slug}' if slug else prefix
    if not slug or not slug[0].isalnum():
        slug = 'res-' + (slug or 'item')
    return slug


def _split_resource_spec(spec):
    """Split optional '<lhs>=<path>' prefix safely even when Windows paths contain 'C:\\...'."""
    if '=' in spec:
        lhs, rhs = spec.split('=', 1)
        if lhs and ':' in lhs and '/' not in lhs and '\\' not in lhs:
            return lhs, rhs
    return None, spec


def parse_doc_spec(spec):
    lhs, raw_path = _split_resource_spec(spec)
    if lhs is not None:
        parts = lhs.split(':')
        if len(parts) != 2:
            raise PreflightError(f'invalid --doc spec "{spec}": expected <path> or <id>:<role>=<path>')
        doc_id, role = parts
    else:
        doc_id = slugify_id(pathlib.Path(raw_path).stem, prefix='doc')
        role = 'reference'
    if not RES_ID_RE.match(doc_id):
        raise PreflightError(f'invalid document id "{doc_id}" (must match ^[a-z0-9][a-z0-9-]*$)')
    if role not in DOC_ROLES:
        raise PreflightError(f'invalid document role "{role}" for {doc_id} (allowed: {sorted(DOC_ROLES)})')
    return {'id': doc_id, 'path': raw_path, 'role': role}


def parse_dataset_spec(spec):
    lhs, raw_path = _split_resource_spec(spec)
    satisfies_need = None
    if lhs is not None:
        parts = lhs.split(':')
        if len(parts) == 2:
            ds_id, role = parts
        elif len(parts) == 3:
            ds_id, role, satisfies_need = parts
        else:
            raise PreflightError(
                f'invalid --dataset spec "{spec}": expected <path>, <id>:<role>=<path>, or <id>:<role>:<N-need>=<path>'
            )
    else:
        ds_id = slugify_id(pathlib.Path(raw_path).stem, prefix='ds')
        role = 'validation_other'
    if not RES_ID_RE.match(ds_id):
        raise PreflightError(f'invalid dataset id "{ds_id}" (must match ^[a-z0-9][a-z0-9-]*$)')
    if role not in DATASET_ROLES:
        raise PreflightError(f'invalid dataset role "{role}" for {ds_id} (allowed: {sorted(DATASET_ROLES)})')
    if satisfies_need is not None and not NEED_ID_RE.match(satisfies_need):
        raise PreflightError(f'invalid satisfies_need "{satisfies_need}" for {ds_id} (must match ^N-[a-z0-9-]+$)')
    entry = {'id': ds_id, 'path': raw_path, 'role': role}
    if satisfies_need:
        entry['satisfies_need'] = satisfies_need
    return entry


def parse_code_dir_spec(spec):
    lhs, raw_path = _split_resource_spec(spec)
    if lhs is not None:
        parts = lhs.split(':')
        if len(parts) != 2:
            raise PreflightError(f'invalid --code-dir spec "{spec}": expected <path> or <id>:<role>=<path>')
        cd_id, role = parts
    else:
        cd_id = slugify_id(pathlib.Path(raw_path).name or 'workspace', prefix='code')
        role = 'local_project'
    if not RES_ID_RE.match(cd_id):
        raise PreflightError(f'invalid code_dir id "{cd_id}" (must match ^[a-z0-9][a-z0-9-]*$)')
    if role not in CODE_DIR_ROLES:
        raise PreflightError(f'invalid code_dir role "{role}" for {cd_id} (allowed: {sorted(CODE_DIR_ROLES)})')
    return {'id': cd_id, 'path': raw_path, 'role': role}


def validate_task_input(raw):
    schema_path = REFS_DIR / 'task-input.schema.json'
    schema = json.loads(schema_path.read_text(encoding='utf-8'))
    errs = sorted(jsonschema.Draft202012Validator(schema).iter_errors(raw), key=lambda e: list(e.absolute_path))
    if errs:
        lines = [f'[TASK-INPUT-SCHEMA] /{"/".join(map(str, e.absolute_path))}: {e.message}' for e in errs]
        raise PreflightError('\n'.join(lines))


def discover_task_dir_resources(task_dir):
    """Auto-discover docs/*.{txt,md,pdf} and datasets/*.{jsonl,json,csv,txt} when resources is omitted."""
    tdir = pathlib.Path(task_dir).resolve()
    docs, datasets = [], []
    seen_ids = set()

    def unique_id(base):
        cand = base
        idx = 2
        while cand in seen_ids:
            cand = f'{base}-{idx}'
            idx += 1
        seen_ids.add(cand)
        return cand

    docs_dir = tdir / 'docs'
    if docs_dir.is_dir():
        for p in sorted(docs_dir.iterdir()):
            if p.is_file() and p.suffix.lower() in DOC_EXTS:
                docs.append({
                    'id': unique_id(slugify_id(p.stem, prefix='doc')),
                    'path': str(p.relative_to(tdir)),
                    'role': 'reference',
                })

    ds_dir = tdir / 'datasets'
    if ds_dir.is_dir():
        for p in sorted(ds_dir.iterdir()):
            if p.is_file() and p.suffix.lower() in DATASET_EXTS:
                datasets.append({
                    'id': unique_id(slugify_id(p.stem, prefix='ds')),
                    'path': str(p.relative_to(tdir)),
                    'role': 'validation_other',
                })

    out = {}
    if docs:
        out['documents'] = docs
    if datasets:
        out['datasets'] = datasets
    return out


def _resolve_resource_path(raw_path, base_dir):
    p = pathlib.Path(raw_path)
    if not p.is_absolute():
        p = pathlib.Path(base_dir) / p
    return p.resolve()


def _extract_document(doc_spec, base_dir):
    doc_id = doc_spec['id']
    role = doc_spec['role']
    note = doc_spec.get('note')
    if not RES_ID_RE.match(doc_id):
        raise PreflightError(f'document "{doc_id}": invalid logical id')
    if role not in DOC_ROLES:
        raise PreflightError(f'document "{doc_id}": unsupported role "{role}"')

    p = _resolve_resource_path(doc_spec['path'], base_dir)
    if not p.exists() or not p.is_file():
        raise PreflightError(f'document "{doc_id}": file not found ({doc_spec["path"]})')
    ext = p.suffix.lower()
    if ext not in DOC_EXTS:
        raise PreflightError(f'document "{doc_id}": unsupported extension "{ext}" (allowed: {sorted(DOC_EXTS)})')
    # Derive the source pin and extracted text from the same read.
    try:
        raw = p.read_bytes()
    except OSError as exc:
        raise PreflightError(f'document "{doc_id}": unable to read original source') from exc
    if not raw:
        raise PreflightError(f'document "{doc_id}": file is empty')

    page_count = None
    page_spans = None
    if ext == '.pdf':
        try:
            import pypdf
        except ImportError as exc:
            raise PreflightError(f'document "{doc_id}": pypdf is required to read PDF documents') from exc
        try:
            reader = pypdf.PdfReader(io.BytesIO(raw))
            page_count = len(reader.pages)
            pages = [(pg.extract_text() or '') for pg in reader.pages]
        except Exception as exc:
            raise PreflightError(f'document "{doc_id}": failed to read PDF ({exc})') from exc
        if page_count <= 0:
            raise PreflightError(f'document "{doc_id}": PDF has 0 pages')
        parts, page_spans = [], []
        for page_no, body in enumerate((pg.strip() for pg in pages), 1):
            if body:
                page_spans.append((page_no, sum(len(x) + 2 for x in parts)))
                parts.append(body)
        text = '\n\n'.join(parts)
        if not text.strip():
            raise PreflightError(f'document "{doc_id}": PDF contains no extractable text')
        digest = hashlib.sha256(raw).hexdigest()
    else:
        normalized = raw.replace(b'\r\n', b'\n')
        try:
            text = normalized.decode('utf-8').replace('\r', '\n')
        except UnicodeDecodeError as exc:
            raise PreflightError(f'document "{doc_id}": failed to read UTF-8 text ({exc})') from exc
        if not text.strip():
            raise PreflightError(f'document "{doc_id}": document text is blank')
        digest = hashlib.sha256(normalized).hexdigest()

    logical = {
        'id': doc_id,
        'role': role,
        'format': ext.lstrip('.'),
        'sha256': digest,
        'size_bytes': len(raw),
        'char_count': len(text),
    }
    if page_count is not None:
        logical['page_count'] = page_count
    if note:
        logical['note'] = note
    return logical, text, page_spans, str(p)


def hard_signals(text, max_samples=8):
    hits = [re.sub(r'\s+', ' ', m.group(0)).strip() for m in HARD_SIGNAL_RE.finditer(text)]
    return len(hits), list(dict.fromkeys(hits))[:max_samples]


def _page_or_heading_units(text, page_spans, end):
    if page_spans:
        starts = [(start, {'page': no}) for no, start in page_spans if start < end]
    else:
        starts = [(m.start(), {'heading': m.group(1).strip()}) for m in HEADING_RE.finditer(text, 0, end)]
        if not starts or text[:starts[0][0]].strip():
            starts.insert(0, (0, {}))
    units = []
    for i, (start, meta) in enumerate(starts):
        unit_end = starts[i + 1][0] if i + 1 < len(starts) else end
        units.append(dict(meta, sec=i + 1, start=0 if i == 0 else start, end=unit_end))
    return units


def _locator(units):
    key = 'page' if 'page' in units[0] else 'sec'
    first, last = units[0][key], units[-1][key]
    span = str(first) if first == last else f'{first}-{last}'
    if key == 'page':
        return f'p.{span}'
    return f'S{span}: {units[0]["heading"]}' if units[0].get('heading') else f'S{span}'


def _boilerplate_tail(text):
    tail, pos, second_half = None, 0, len(text) // 2
    for line in text.splitlines(keepends=True):
        m = TAIL_TITLE_RE.match(line) if pos >= second_half else None
        if m:
            tail = tail or BoilerplateTail(pos, m.group(1).title())
        elif tail and BODY_AFTER_TAIL_RE.match(line):
            tail = None
        pos += len(line)
    return tail if tail and text[:tail.start].strip() else None


def _chunk_document(text, page_spans, end):
    pieces = []
    for unit in _page_or_heading_units(text, page_spans, end):
        start = unit['start']
        while unit['end'] - start > CHUNK_TARGET_CHARS:
            limit = start + CHUNK_TARGET_CHARS
            floor = start + CHUNK_TARGET_CHARS // 2
            cut = text.rfind('\n\n', floor, limit)
            cut = cut + 2 if cut != -1 else (text.rfind('\n', floor, limit) + 1 or limit)
            pieces.append(dict(unit, start=start, end=cut))
            start = cut
        pieces.append(dict(unit, start=start))
    groups = []
    for piece in pieces:
        if groups and piece['end'] - groups[-1][0]['start'] <= CHUNK_TARGET_CHARS:
            groups[-1].append(piece)
        else:
            groups.append([piece])
    chunks = []
    for i, group in enumerate(groups, 1):
        start, stop = group[0]['start'], group[-1]['end']
        body = text[start:stop]
        count, samples = hard_signals(body)
        chunk = {'chunk_id': f'C{i}', 'locator': _locator(group)}
        if group[0].get('heading'):
            chunk['heading'] = group[0]['heading']
        if page_spans:
            chunk['pages'] = sorted({u['page'] for u in group})
        chunk.update(char_range=[start, stop], char_count=len(body), hard_signal_count=count, hard_signals=samples, text=body)
        chunks.append(chunk)
    return chunks


def _fits_inline(char_count, inline_used):
    return char_count <= INLINE_DOC_CHAR_LIMIT and inline_used + char_count <= INLINE_TOTAL_DOC_CHARS


def _inline_entry(logical, text, page_spans):
    entry = {k: logical[k] for k in ('id', 'role', 'char_count', 'page_count') if k in logical}
    entry.update(
        tier='inline', truncated=False, needs_digest=False,
        sections=[_locator([u]) for u in _page_or_heading_units(text, page_spans, len(text))], text=text,
    )
    return entry


def _chunk_payload(logical, text, page_spans):
    total = len(text)
    tail = _boilerplate_tail(text) if logical['role'] == 'paper' else None
    end = tail.start if tail else total
    payload = {
        'doc_id': logical['id'],
        'role': logical['role'],
        'digest_template': DIGEST_TEMPLATE_BY_ROLE[logical['role']],
        'char_count': total,
    }
    if 'page_count' in logical:
        payload['page_count'] = logical['page_count']
    if tail:
        skipped = {'title': tail.title, 'char_range': [end, total], 'char_count': total - end}
        if page_spans:
            tail_units = [u for u in _page_or_heading_units(text, page_spans, total) if u['end'] > end]
            skipped['pages'] = [u['page'] for u in tail_units]
            skipped['locator'] = _locator(tail_units)
        skipped['note'] = f'boilerplate tail left out of chunks; read it with read-doc --offset {end}'
        payload['skipped_tail'] = skipped
        payload['skipped_tail_text'] = text[end:]
    payload['chunks'] = _chunk_document(text, page_spans, end)
    return payload


def _chunked_entry(logical, payload, text):
    entry = {k: logical[k] for k in ('id', 'role', 'char_count', 'page_count') if k in logical}
    entry.update(
        tier='chunked', truncated=True, needs_digest=True, digest_template=payload['digest_template'],
        chunk_file=f'extracted_docs/{logical["id"]}.chunks.json',
        chunks_sha256=hashlib.sha256(_chunk_bytes(payload)).hexdigest(),
        chunks_index=[
            {k: c[k] for k in ('chunk_id', 'locator', 'char_count', 'hard_signal_count')} for c in payload['chunks']
        ],
    )
    if 'skipped_tail' in payload:
        entry['skipped_tail'] = payload['skipped_tail']
    entry['preview'] = text[:PREVIEW_CHAR_LIMIT]
    return entry


def _chunk_bytes(payload):
    return (json.dumps(payload, indent=1, ensure_ascii=False) + '\n').encode('utf-8')


def write_doc_chunks(work_dir, doc_chunks):
    """Replace <work_dir>/extracted_docs/*.chunks.json with the given payloads; returns written paths."""
    out_dir = pathlib.Path(work_dir) / 'extracted_docs'
    if out_dir.is_dir():
        for suffix in ('.chunks.json', '.receipt.json', '.read.json', '.read.lock'):
            for path in out_dir.glob(f'*{suffix}'):
                if path.name.removesuffix(suffix) not in doc_chunks:
                    path.unlink(missing_ok=True)
    written = []
    for doc_id, payload in doc_chunks.items():
        out_dir.mkdir(parents=True, exist_ok=True)
        path = out_dir / f'{doc_id}.chunks.json'
        path.write_bytes(_chunk_bytes(payload))
        written.append(path)
    return written


def document_pin(source, entry):
    """Bind an exact document entry to its request source in host-only metadata."""
    return hashlib.sha256(json.dumps([source, entry], sort_keys=True).encode('utf-8')).hexdigest()


def grounded_documents(work):
    """Resolve all document entries against the current request before applying tier rules."""
    request = json.loads((work / 'request.json').read_bytes())
    sources = (request.get('workspace_resources') or {}).get('documents') or []
    meta_path = work / 'meta.json'
    meta = json.loads(meta_path.read_bytes()) if meta_path.exists() else {}
    pins = meta.get('document_pins', {})
    try:
        packet = yaml.safe_load((work / 'ground.yaml').read_bytes())
    except FileNotFoundError as exc:
        if not sources and not pins:
            return {}
        raise PreflightError('Document grounding is missing; run ground with the original sources') from exc
    except (OSError, ValueError, yaml.YAMLError) as exc:
        raise PreflightError('Document grounding is missing or unreadable; run ground with the original sources') from exc
    if not isinstance(packet, dict):
        raise PreflightError('Document grounding is invalid; run ground with the original sources')
    ground_docs = (packet.get('user_resources') or {}).get('documents') or []
    entries = {doc['id']: doc for doc in ground_docs}
    ground_sources = ((packet.get('request') or {}).get('workspace_resources') or {}).get('documents') or []
    if (ground_sources != sources or len(ground_docs) != len(entries) or len(sources) != len(entries)
            or entries.keys() != {doc['id'] for doc in sources}
            or ('document_pins' in meta and (not isinstance(pins, dict) or pins.keys() != entries.keys()))):
        raise PreflightError('Grounded documents do not match the request; run ground with the original sources')

    documents = {}
    inline_used = 0
    for source in sources:
        doc_id = source['id']
        entry = entries[doc_id]
        source_sha = source.get('sha256')
        char_count = source.get('char_count')
        if (not isinstance(source_sha, str) or not re.fullmatch(r'[0-9a-f]{64}', source_sha)
                or type(char_count) is not int or char_count <= 0):
            raise PreflightError(f'document "{doc_id}": invalid request source pin; run ground')
        tier = 'inline' if _fits_inline(char_count, inline_used) else 'chunked'
        if entry.get('tier') != tier or any(entry.get(key) != source.get(key) for key in ('role', 'char_count', 'page_count')):
            raise PreflightError(f'document "{doc_id}": grounded entry does not match the request; run ground')
        if pins:
            if document_pin(source, entry) != pins[doc_id]:
                raise PreflightError(f'document "{doc_id}": grounded entry does not match the request; run ground')
        else:
            entry = _bind_historical_entry(work, meta, source, entry)
        if tier == 'inline':
            inline_used += char_count
        documents[doc_id] = (entry, source)
    return documents


def _bind_historical_entry(work, meta, source, entry):
    """Reestablish the source binding for packets written without document pins."""
    doc_id = source['id']
    inline = entry['tier'] == 'inline'
    text = entry.get('text')
    if (inline and source.get('format') in ('md', 'txt') and isinstance(text, str)
            and hashlib.sha256(text.encode('utf-8')).hexdigest() == source['sha256']
            and entry == _inline_entry(source, text, None)):
        return entry

    # PDF extraction and lone carriage-return normalization lose source bytes.
    try:
        original = (meta.get('resource_bindings') or {}).get(doc_id)
        base_dir = work
        if original is None:
            base_dir = pathlib.Path(meta.get('task_dir', work))
            task = json.loads((base_dir / 'task.json').read_bytes())
            resources = task.get('resources')
            if resources is None:
                resources = discover_task_dir_resources(base_dir)
            original = next(doc['path'] for doc in resources.get('documents', []) if doc['id'] == doc_id)
        logical, text, page_spans, _ = _extract_document(dict(source, path=original), base_dir)
    except (KeyError, OSError, StopIteration, TypeError, ValueError) as exc:
        raise PreflightError(f'document "{doc_id}": cannot restore the extraction pin; run ground with the original source') from exc
    if logical != source:
        raise PreflightError(f'document "{doc_id}": original source no longer matches its grounded pin; restore it and run ground')
    if inline:
        if entry != _inline_entry(logical, text, page_spans):
            raise PreflightError(f'document "{doc_id}": inline text differs from the grounded source; run ground')
        return entry
    payload = _chunk_payload(logical, text, page_spans)
    expected = _chunked_entry(logical, payload, text)
    if dict(entry, chunks_sha256=entry.get('chunks_sha256', expected['chunks_sha256'])) != expected:
        raise PreflightError(f'document "{doc_id}": extraction differs from the grounded source; restore it or run ground')
    return expected


def load_doc(work_dir, doc_id, documents=None):
    """Load inline text or the exact extraction bound to the grounded source."""
    if not RES_ID_RE.match(str(doc_id)):
        raise PreflightError(f'invalid document id "{doc_id}" (must match ^[a-z0-9][a-z0-9-]*$)')
    work = pathlib.Path(work_dir)
    if documents is None:
        documents = grounded_documents(work)
    if doc_id not in documents:
        raise PreflightError(f'document "{doc_id}" is not declared in the current ground snapshot')
    doc, source = documents[doc_id]
    if doc.get('tier') == 'chunked':
        chunk_file = work / 'extracted_docs' / f'{doc_id}.chunks.json'
        try:
            chunk_bytes = chunk_file.read_bytes()
        except OSError as exc:
            raise PreflightError(f'document "{doc_id}": grounded extraction is unavailable; restore it or run ground') from exc
        chunks_sha = hashlib.sha256(chunk_bytes).hexdigest()
        if chunks_sha != doc['chunks_sha256']:
            raise PreflightError(f'document "{doc_id}": extraction differs from the grounded source; restore it or run ground')
        try:
            payload = json.loads(chunk_bytes.decode('utf-8'))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise PreflightError(f'document "{doc_id}": grounded extraction is unreadable') from exc
        chunks = payload.get('chunks') if isinstance(payload, dict) else None
        if not isinstance(chunks, list) or not chunks or payload.get('doc_id') != doc_id:
            raise PreflightError(f'document "{doc_id}": grounded extraction is invalid')
        return dict(payload, tier='chunked', source_sha256=source['sha256'], chunks_sha256=chunks_sha)
    if doc.get('tier') != 'inline' or not isinstance(doc.get('text'), str):
        raise PreflightError(f'document "{doc_id}": inline grounding is invalid')
    text = doc['text']
    count, samples = hard_signals(text)
    chunk = {
        'chunk_id': 'C1', 'locator': 'full text', 'char_range': [0, len(text)], 'char_count': len(text),
        'hard_signal_count': count, 'hard_signals': samples, 'text': text,
    }
    return {
        'doc_id': doc_id, 'role': doc.get('role'), 'tier': 'inline', 'char_count': len(text),
        'digest_template': DIGEST_TEMPLATE_BY_ROLE.get(doc.get('role')), 'chunks': [chunk],
    }


def dataset_supply_status(dataset):
    scope = dataset.get('usage_scope', 'smoke_only')
    return 'needs_qualification' if scope == 'production_candidate' else scope


def is_non_input_need(nid):
    return nid in ('N-baseline', 'N-desc', 'N-local-diff') or nid.startswith(('N-inst-', 'N-mech-'))


def check_dataset_binding(dataset):
    nid = dataset.get('satisfies_need')
    if nid is None:
        return
    if not isinstance(nid, str) or not NEED_ID_RE.match(nid):
        raise PreflightError(f'dataset "{dataset["id"]}": invalid satisfies_need "{nid}"')
    if is_non_input_need(nid):
        raise PreflightError(f'dataset "{dataset["id"]}" cannot declare satisfies_need "{nid}": datasets may only bind need=="input"')


def _extract_dataset(ds_spec, base_dir, target_obj=None, ws=None):
    ds_id = ds_spec['id']
    role = ds_spec['role']
    satisfies_need = ds_spec.get('satisfies_need')
    is_smoke = ds_spec.get('is_smoke_fixture')
    note = ds_spec.get('note')

    if not RES_ID_RE.match(ds_id):
        raise PreflightError(f'dataset "{ds_id}": invalid logical id')
    if role not in DATASET_ROLES:
        raise PreflightError(f'dataset "{ds_id}": unsupported role "{role}"')
    check_dataset_binding(ds_spec)

    p = _resolve_resource_path(ds_spec['path'], base_dir)
    if not p.exists() or not p.is_file():
        raise PreflightError(f'dataset "{ds_id}": file not found ({ds_spec["path"]})')
    ext = p.suffix.lower()
    if ext not in DATASET_EXTS:
        raise PreflightError(f'dataset "{ds_id}": unsupported extension "{ext}" (allowed: {sorted(DATASET_EXTS)})')
    size_bytes = p.stat().st_size
    if size_bytes <= 0:
        raise PreflightError(f'dataset "{ds_id}": file is empty')

    try:
        raw_text = p.read_text(encoding='utf-8').replace('\r\n', '\n')
    except Exception as exc:
        raise PreflightError(f'dataset "{ds_id}": failed to read UTF-8 text ({exc})') from exc
    if not raw_text.strip():
        raise PreflightError(f'dataset "{ds_id}": file is blank')

    digest = sha256_norm(p)
    record_count = None
    top_level_type = None
    columns = None
    keys_preview = []
    preview = []
    ranking_layers = None

    if ext == '.jsonl':
        count = 0
        seen_keys = []
        for lineno, line in enumerate(raw_text.splitlines(), 1):
            if not line.strip():
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError as exc:
                raise PreflightError(f'dataset "{ds_id}": malformed JSONL on line {lineno}: {exc.msg}') from exc
            count += 1
            if isinstance(obj, dict):
                for k in obj.keys():
                    if k not in seen_keys and len(seen_keys) < 20:
                        seen_keys.append(str(k))
            if len(preview) < 2:
                s = json.dumps(obj, ensure_ascii=False)
                preview.append(s[:300] + ('...' if len(s) > 300 else ''))
        if count == 0:
            raise PreflightError(f'dataset "{ds_id}": JSONL contains 0 records')
        record_count = count
        keys_preview = seen_keys
    elif ext == '.json':
        try:
            obj = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise PreflightError(f'dataset "{ds_id}": malformed JSON: {exc.msg}') from exc
        if isinstance(obj, dict):
            top_level_type = 'object'
            if obj.get('is_smoke_fixture') is True:
                is_smoke = True
            if role == 'calibration_ranking' and isinstance(obj.get('layers'), (list, dict)):
                ranking_layers = len(obj['layers'])
            keys_preview = [str(k) for k in list(obj.keys())[:20]]
            record_count = len(obj)
        elif isinstance(obj, list):
            top_level_type = 'array'
            record_count = len(obj)
            if obj and isinstance(obj[0], dict):
                keys_preview = [str(k) for k in list(obj[0].keys())[:20]]
        else:
            top_level_type = type(obj).__name__
        s = json.dumps(obj, ensure_ascii=False)
        preview.append(s[:400] + ('...' if len(s) > 400 else ''))
    elif ext == '.csv':
        reader = csv.reader(io.StringIO(raw_text))
        rows = [r for r in reader if any(cell.strip() for cell in r)]
        if len(rows) < 2:
            raise PreflightError(f'dataset "{ds_id}": CSV must contain a header row and at least 1 data row')
        header = [c.strip() for c in rows[0]]
        if not any(header):
            raise PreflightError(f'dataset "{ds_id}": CSV header row is empty')
        columns = header
        record_count = len(rows) - 1
        for r in rows[1:3]:
            preview.append(', '.join(r)[:300])
    elif ext == '.txt':
        lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip()]
        if not lines:
            raise PreflightError(f'dataset "{ds_id}": text dataset contains 0 non-empty lines')
        record_count = len(lines)
        preview = [ln[:300] for ln in lines[:2]]

    warnings = []
    scope_note = None
    partial_eval = role == 'quality_eval' and record_count is not None and record_count < 20
    if partial_eval:
        requirements = ((target_obj or {}).get('contract') or {}).get('requirements', [])
        quality = next((r for r in requirements if r.get('quantity') == 'quality_score' or r.get('taskset')), None)
        if quality:
            quality_ref = quality['id']
            if quality.get('taskset'):
                quality_ref += f'.taskset ({str(quality["taskset"])[:140]}...)'
            scope_note = (
                f'Partial/smoke subset ({record_count} records); does not substitute for full target '
                f'{quality["id"]} taskset delivery verification.'
            )
            warnings.append(
                f'QUALITY DATASET SUBSET ({ds_id}): only {record_count} record(s) supplied vs full target '
                f'{quality_ref}; treat as smoke/partial subset only.'
            )
        else:
            scope_note = f'Partial/smoke subset ({record_count} records); does not substitute for full delivery verification.'
            warnings.append(
                f'QUALITY DATASET SUBSET ({ds_id}): only {record_count} record(s) supplied; treat as partial/smoke subset only.'
            )

    usage_scope = 'production_candidate'
    if is_smoke is True:
        usage_scope = 'smoke_only'
    elif partial_eval:
        usage_scope = 'partial'
    elif role == 'calibration_ranking' and ext == '.json' and ranking_layers is None:
        warnings.append(f'CALIBRATION RANKING MISSING LAYER MAP ({ds_id}): expected layers as a list or object; layer coverage requires runtime inspection.')
    elif ranking_layers is not None and ws is not None and target_obj:
        model = ws.objects[target_obj['given']['model']]
        model_layers = next((int(s['value']) for s in model.get('statements', [])
                             if s.get('property') == 'layers' and str(s.get('value')).isdecimal()), None)
        if model_layers is not None and ranking_layers < model_layers:
            usage_scope = 'partial'
            warnings.append(f'PARTIAL CALIBRATION RANKING ({ds_id}): {ranking_layers} layer(s) < target model {model_layers} layers; cannot be treated as production candidate.')

    logical = {
        'id': ds_id,
        'role': role,
        'usage_scope': usage_scope,
        'format': ext.lstrip('.'),
        'sha256': digest,
        'size_bytes': size_bytes,
    }
    if record_count is not None:
        logical['record_count'] = record_count
    if top_level_type is not None:
        logical['top_level_type'] = top_level_type
    if columns is not None:
        logical['columns'] = columns
    if keys_preview:
        logical['keys_preview'] = keys_preview
    if satisfies_need:
        logical['satisfies_need'] = satisfies_need
    if is_smoke is not None:
        logical['is_smoke_fixture'] = bool(is_smoke)
    if scope_note:
        logical['scope_note'] = scope_note
    if note:
        logical['note'] = note

    ground_ds = {k: v for k, v in logical.items() if k not in ('sha256', 'size_bytes', 'note')}
    if preview:
        ground_ds['preview'] = preview
    return logical, ground_ds, str(p), warnings


def _run_git(repo_dir, *git_args):
    return subprocess.run(
        ['git', *git_args],
        cwd=repo_dir,
        capture_output=True,
        text=True,
        encoding='utf-8',
        errors='replace',
    )


def _filesystem_path(path):
    """Use a Windows extended path for I/O, including short roots with long descendants."""
    raw = str(path)
    if os.name != 'nt' or raw.startswith('\\\\?\\'):
        return path
    resolved = str(pathlib.Path(path).resolve())
    if resolved.startswith('\\\\?\\'):
        return pathlib.Path(resolved)
    if resolved.startswith('\\\\'):
        return pathlib.Path('\\\\?\\UNC\\' + resolved[2:])
    return pathlib.Path('\\\\?\\' + resolved)


def _inspect_code_dir(cd_spec, base_dir):
    cd_id = cd_spec['id']
    role = cd_spec['role']
    note = cd_spec.get('note')

    if not RES_ID_RE.match(cd_id):
        raise PreflightError(f'code_dir "{cd_id}": invalid logical id')
    if role not in CODE_DIR_ROLES:
        raise PreflightError(f'code_dir "{cd_id}": unsupported role "{role}"')

    p = _resolve_resource_path(cd_spec['path'], base_dir)
    io_root = _filesystem_path(p)
    if not io_root.is_dir():
        raise PreflightError(f'code_dir "{cd_id}": directory not found ({cd_spec["path"]})')
    try:
        os.listdir(io_root)
    except OSError as exc:
        raise PreflightError(f'code_dir "{cd_id}": directory is not readable ({exc.strerror})') from exc

    is_git = (io_root / '.git').exists()
    changed_files = []
    if is_git:
        head_proc = _run_git(p, 'rev-parse', 'HEAD')
        if head_proc.returncode != 0 or not head_proc.stdout.strip():
            raise PreflightError(f'code_dir "{cd_id}": git repository has no readable HEAD commit')
        head_commit = head_proc.stdout.strip()

        br_proc = _run_git(p, 'rev-parse', '--abbrev-ref', 'HEAD')
        branch = br_proc.stdout.strip() if br_proc.returncode == 0 and br_proc.stdout.strip() else 'HEAD'

        orig_proc = _run_git(p, 'remote', 'get-url', 'origin')
        raw_origin = orig_proc.stdout.strip() if orig_proc.returncode == 0 else ''
        safe_origin = (
            raw_origin
            if raw_origin
            and is_valid_repository(raw_origin, allow_local_id=False)
            and is_valid_repository(_strip_git_suffix(raw_origin), allow_local_id=False)
            else None
        )

        st_proc = _run_git(p, '-c', 'core.quotepath=false', 'status', '--porcelain')
        if st_proc.returncode != 0:
            raise PreflightError(f'code_dir "{cd_id}": git status failed')
        status_lines = [ln for ln in st_proc.stdout.splitlines() if ln.strip()]
        dirty = bool(status_lines)
        changed_files_count = len(status_lines)
        for line in status_lines:
            rel = line[3:].split(' -> ')[-1].strip().strip('"').replace('\\', '/')
            if rel and not rel.startswith('/') and ':' not in rel and '..' not in rel.split('/'):
                changed_files.append(rel)

        h = hashlib.sha256()
        if dirty:
            h.update((head_commit + '\n').encode('utf-8'))
            h.update(('\n'.join(sorted(status_lines)) + '\n').encode('utf-8'))
            diff_proc = subprocess.run(['git', 'diff', 'HEAD'], cwd=p, capture_output=True)
            h.update(diff_proc.stdout or b'')
            tree_or_diff_sha256 = h.hexdigest()
        else:
            h.update(head_commit.encode('utf-8'))
            tree_or_diff_sha256 = h.hexdigest()

        logical = {
            'id': cd_id,
            'role': role,
            'is_git': True,
            'head_commit': head_commit,
            'branch': branch,
            **({'origin_url': safe_origin} if safe_origin else {}),
            'dirty': dirty,
            'changed_files_count': changed_files_count,
            'tree_or_diff_sha256': tree_or_diff_sha256,
            **({'note': note} if note else {}),
        }
    else:
        h = hashlib.sha256()
        file_count = 0
        def walk_error(exc):
            raise PreflightError(f'code_dir "{cd_id}": cannot enumerate snapshot ({exc.strerror})') from exc

        for root, dirs, files in os.walk(io_root, onerror=walk_error):
            dirs[:] = sorted(d for d in dirs if d not in ('.git', '__pycache__'))
            for fname in sorted(files):
                fpath = pathlib.Path(root) / fname
                rel = fpath.relative_to(io_root).as_posix()
                try:
                    fhash = hashlib.sha256(fpath.read_bytes()).hexdigest()
                except OSError as exc:
                    raise PreflightError(f'code_dir "{cd_id}": unreadable file {rel} ({exc.strerror})') from exc
                h.update(f'{rel}\0{fhash}\n'.encode('utf-8'))
                file_count += 1
        logical = {
            'id': cd_id,
            'role': role,
            'is_git': False,
            'manifest_sha256': h.hexdigest(),
            'file_count': file_count,
            **({'note': note} if note else {}),
        }

    ground_cd = {k: v for k, v in logical.items() if k not in ('tree_or_diff_sha256', 'manifest_sha256', 'note')}
    if changed_files:
        ground_cd['changed_files'] = sorted(changed_files)
    return logical, ground_cd, str(p)


def touched_components(changed_files, inventory, mapping, known_types, limit=12):
    rows = []
    for part in (inventory or {}).get('parts') or []:
        ev_paths = [str(ev).split()[0].split(':')[0].rstrip(',') for ev in part.get('evidence') or [] if str(ev).strip()]
        ev_paths = [e for e in ev_paths if '/' in e or '.' in e]
        hits = [
            f for f in changed_files
            if any(f == e or (e.endswith('/') and f.startswith(e)) or ('/' not in e and f.rsplit('/', 1)[-1] == e) for e in ev_paths)
        ]
        if hits:
            pid = part['id']
            types = [(mapping or {}).get('assignment', {}).get(pid)] + list((mapping or {}).get('also', {}).get(pid) or [])
            rows.append({'component': pid, 'node_types': [t for t in types if t in known_types], 'files': hits[:5]})
    return rows[:limit]


def document_type_hints(node_types, doc_texts, limit=12):
    ids = [t['id'] for t in node_types]
    tokens = [tok for tid in ids for tok in tid.split('-')]
    rows = []
    for tid in ids:
        alts = [r'[\s_-]+'.join(map(re.escape, tid.split('-')))]
        alts += [
            re.escape(tok) for tok in tid.split('-')
            if tok != tid and tokens.count(tok) == 1 and len(tok) >= 7 and tok not in HINT_STOPWORDS
        ]
        pattern = re.compile(r'\b(?:' + '|'.join(alts) + r')s?\b', re.IGNORECASE)
        per_doc = {doc_id: len(pattern.findall(text)) for doc_id, text in doc_texts.items()}
        if any(per_doc.values()):
            rows.append({
                'node_type': tid,
                'doc_ids': [doc_id for doc_id, n in per_doc.items() if n],
                'match_count': sum(per_doc.values()),
            })
    rows.sort(key=lambda r: (-r['match_count'], r['node_type']))
    return rows[:limit]


def preflight_resources(resource_specs, base_dir, target_obj=None, ws=None):
    """Run deterministic preflight on all declared/CLI user resources.

    Returns (workspace_resources, user_resources, provided_needs, resource_bindings, warnings, doc_extracts),
    where doc_extracts maps doc id to {'text': full text, 'chunks': chunk-file payload or None}.
    When no resources are present, returns (None, None, None, {}, [], {}).
    """
    specs = resource_specs or {}
    raw_docs = list(specs.get('documents') or [])
    raw_datasets = list(specs.get('datasets') or [])
    raw_code_dir = specs.get('code_dir')

    if not raw_docs and not raw_datasets and not raw_code_dir:
        return None, None, None, {}, [], {}

    seen_ids = set()
    def _claim_id(rid):
        if rid in seen_ids:
            raise PreflightError(f'duplicate resource id "{rid}" across workspace resources')
        seen_ids.add(rid)

    ws_res = {}
    usr_res = {}
    provided_needs = {}
    bindings = {}
    warnings = []
    doc_extracts = {}

    if raw_docs:
        ws_docs, usr_docs = [], []
        inline_used = 0
        for item in raw_docs:
            _claim_id(item['id'])
            item_base = item.get('_base_dir', base_dir)
            logical, text, page_spans, abs_path = _extract_document(item, item_base)
            chunk_payload = None
            if _fits_inline(len(text), inline_used):
                gdoc = _inline_entry(logical, text, page_spans)
                inline_used += len(text)
            else:
                chunk_payload = _chunk_payload(logical, text, page_spans)
                gdoc = _chunked_entry(logical, chunk_payload, text)
            doc_extracts[logical['id']] = {'text': text, 'chunks': chunk_payload}
            ws_docs.append(logical)
            usr_docs.append(gdoc)
            bindings[logical['id']] = abs_path
        ws_res['documents'] = ws_docs
        usr_res['documents'] = usr_docs

    if raw_datasets:
        ws_ds, usr_ds = [], []
        for item in raw_datasets:
            _claim_id(item['id'])
            item_base = item.get('_base_dir', base_dir)
            logical, gds, abs_path, ds_warns = _extract_dataset(item, item_base, target_obj=target_obj, ws=ws)
            sn = logical.get('satisfies_need')
            if sn:
                if sn in provided_needs:
                    raise PreflightError(
                        f'multiple datasets claim satisfies_need "{sn}" ({provided_needs[sn]["resource_id"]} and {logical["id"]})'
                    )
                provided_needs[sn] = {
                    'resource_id': logical['id'],
                    'sha256': logical['sha256'],
                    'role': logical['role'],
                    'usage_scope': logical['usage_scope'],
                    'status': dataset_supply_status(logical),
                }
            ws_ds.append(logical)
            usr_ds.append(gds)
            bindings[logical['id']] = abs_path
            warnings.extend(ds_warns)
        ws_res['datasets'] = ws_ds
        usr_res['datasets'] = usr_ds

    if raw_code_dir:
        _claim_id(raw_code_dir['id'])
        item_base = raw_code_dir.get('_base_dir', base_dir)
        logical, gcd, abs_path = _inspect_code_dir(raw_code_dir, item_base)
        ws_res['code_dir'] = logical
        usr_res['code_dir'] = gcd
        bindings[logical['id']] = abs_path

    return ws_res, usr_res, (provided_needs or None), bindings, warnings, doc_extracts


def load_so_check(onto_dir):
    tools_dir = str(pathlib.Path(onto_dir).resolve() / 'tools')
    if tools_dir not in sys.path:
        sys.path.insert(0, tools_dir)
    import so_check  # noqa: E402
    return so_check


def run_so_check(onto_dir, target_id, ws=None):
    so_check = load_so_check(onto_dir)
    if ws is None:
        ws = so_check.Workspace(pathlib.Path(onto_dir).resolve())
    output = io.StringIO()
    with redirect_stdout(output):
        so_check.cmd_check(ws, argparse.Namespace(spec=target_id))
    return output.getvalue()


def load_node_types(onto_dir):
    return yaml.load((pathlib.Path(onto_dir) / 'ontology/node-types.draft.yaml').read_text(encoding='utf-8'), Loader=_YAML_LOADER)


def rev_matches(rev_a, rev_b):
    """Return True when two git revision SHAs (short or full, >=7 chars) refer to the same prefix."""
    if not rev_a or not rev_b:
        return False
    a, b = str(rev_a).strip().lower(), str(rev_b).strip().lower()
    if len(a) < 7 or len(b) < 7:
        return False
    return a.startswith(b) or b.startswith(a)


def _engine_matches(doc, engine_name):
    if not isinstance(doc, dict):
        return False
    eng = str(doc.get('engine', ''))
    norm = engine_name.lower().replace('.', '-')
    return eng.lower() == engine_name.lower() or eng.lower().replace('.', '-') == norm


def load_engine_inventory(onto_dir, engine_name, revision=None):
    """Load engine inventory and node-type mapping, checking validation/engines/ first."""
    onto = pathlib.Path(onto_dir)
    inventory = fallback_inv = None
    for inv_dir in (onto / 'validation/engines', onto / 'validation/held-out'):
        if not inv_dir.is_dir():
            continue
        for path in sorted(inv_dir.glob('*.yaml')):
            if path.name.startswith('check-'):
                continue
            doc = yaml.load(path.read_text(encoding='utf-8'), Loader=_YAML_LOADER)
            if not _engine_matches(doc, engine_name):
                continue
            inv_rev = str(doc.get('revision', '')).split()[0] if doc.get('revision') else None
            if revision and inv_rev and rev_matches(revision, inv_rev):
                inventory = doc
                break
            if fallback_inv is None:
                fallback_inv = doc
        if inventory is not None:
            break
    if inventory is None:
        inventory = fallback_inv

    inv_rev = str(inventory.get('revision', '')).split()[0] if isinstance(inventory, dict) and inventory.get('revision') else None
    mapping = fallback_map = None
    for map_dir in (onto / 'validation/engines', onto / 'validation/heldout'):
        if not map_dir.is_dir():
            continue
        for path in sorted(map_dir.glob('check-*.yaml')):
            doc = yaml.load(path.read_text(encoding='utf-8'), Loader=_YAML_LOADER)
            if not _engine_matches(doc, engine_name):
                continue
            map_rev = str(doc.get('revision', '')).split()[0] if doc.get('revision') else None
            if revision and map_rev and rev_matches(revision, map_rev):
                mapping = doc
                break
            if inv_rev and (inv_rev[:8] in path.stem or inv_rev in path.stem):
                mapping = doc
                break
            if fallback_map is None:
                fallback_map = doc
        if mapping is not None:
            break
    if mapping is None:
        mapping = fallback_map
    return inventory, mapping


def resolve_quantity_polarity(ws, qname):
    """Read quantity polarity from ontology/quantities.yaml when present, falling back to checks.yaml."""
    pol = dict(CHECKS.get('quantity_polarity', {}).get(qname, {}))
    qdoc = ws.quantities.get(qname, {})
    if 'better' in qdoc:
        b = str(qdoc['better']).strip().lower()
        pol['better'] = 'lower' if b.startswith('lower') else ('higher' if b.startswith('higher') else b)
    if 'measured_by_quantity' in qdoc:
        pol['measured_by_quantity'] = qdoc['measured_by_quantity']
    if 'absolute_relation' in qdoc:
        pol['absolute_relation'] = qdoc['absolute_relation']
    elif 'absolute_relation' not in pol and 'better' in pol:
        pol['absolute_relation'] = 'at_most' if pol['better'] == 'lower' else 'at_least'
    return pol


def requirement_measure(ws, requirement):
    """A behavioral predicate holds or fails and has no numeric direction."""
    quantity = requirement.get('quantity')
    if quantity is None:
        return 'behavior', 'behavior', 'none', 'holds'
    polarity = resolve_quantity_polarity(ws, quantity)
    direction = {'lower': 'lower_is_better', 'higher': 'higher_is_better'}[polarity['better']]
    return quantity, ws.quantities[quantity]['role'], direction, polarity['absolute_relation']


def parse_so_check(text):
    head = text.split('Left to the factory')[0].split('Mechanism matching')[0].split('Conclusion:')[0]
    if 'Non-blocking issues' in head:
        blocking_part, nonblocking_part = head.split('Non-blocking issues', 1)
    else:
        blocking_part, nonblocking_part = head, ''
    issue_re = re.compile(r'^\s*\d+\.\s+\[(\w+)\] ([^\n]+)\n\s+([^\n]+)', re.MULTILINE)
    findings = []
    for is_blocking, section in ((True, blocking_part), (False, nonblocking_part)):
        for kind, path, detail in issue_re.findall(section):
            msg, _, owner = detail.partition('  → ')
            findings.append({
                'kind': kind, 'path': path.strip(), 'says': msg.strip(), 'owner': owner.strip(),
                'blocking': is_blocking,
            })
    m_concl = re.search(r'Conclusion: (.*)', text)
    concl = m_concl.group(1) if m_concl else 'unknown'
    mechs = {}
    for block in text.split('\n  mechanism ')[1:]:
        mech_id, verdict = block.split('\n')[0].split(' → ')
        rows = re.findall(r'\[(holds|fails|unknown)\] (.*?)( \(not essential\))?\n\s+(.*)', block)
        mechs[mech_id.strip()] = (verdict.strip(), rows)
    return concl, findings, mechs


def code_dir_unverified(code_dir):
    return bool(code_dir and (not code_dir.get('is_git') or code_dir.get('dirty')))


def check_repository_value(field, value, *, allow_local_id=True):
    _repo_policy.check_repository_value(field, value, allow_local_id=allow_local_id, error_cls=PreflightError)


def validate_request_repositories(raw=None, *, repo=None, repo_field='repo'):
    _repo_policy.validate_request_repositories(raw, repo=repo, repo_field=repo_field, error_cls=PreflightError)


def _origin_repository(code_dir):
    if not code_dir:
        return None
    return _repo_policy.check_origin_url(
        'workspace_resources.code_dir.origin_url',
        code_dir.get('origin_url'),
        error_cls=PreflightError,
    )


def _expect_dict(value, field):
    if value is not None and not isinstance(value, dict):
        raise PreflightError(f'{field} must be a JSON object.')
    return value


def check_request_prose(raw):
    """Reject local paths in prose and invalid repository fields before reading resources."""
    def check(field, value):
        if isinstance(value, list):
            for index, item in enumerate(value):
                check(f'{field}[{index}]', item)
        elif isinstance(value, str):
            hit = HOST_PATH.search(value)
            if hit:
                raise PreflightError(
                    f'{field} contains host path "{hit.group()}". Use a logical resource ID in prose '
                    'and supply the local path through a resource binding.'
                )

    if isinstance(raw, str):
        check('description', raw)
        return
    if not isinstance(raw, dict):
        raise PreflightError('request input must be a JSON object or text string.')
    for key in ('description', 'objective', 'notes', 'desired_outcomes'):
        check(key, raw.get(key))
    intent = _expect_dict(raw.get('intent'), 'intent')
    if intent is not None:
        check('intent.goal', intent.get('goal'))
        check('intent.desired_outcomes', intent.get('desired_outcomes'))
    exec_constraints = _expect_dict(raw.get('execution_constraints'), 'execution_constraints')
    if exec_constraints is not None:
        check('execution_constraints.notes', exec_constraints.get('notes'))
    validate_request_repositories(raw)
    for key in ('resources', 'workspace_resources'):
        resources = _expect_dict(raw.get(key), key)
        if resources is None:
            continue
        for group in ('documents', 'datasets'):
            items = resources.get(group)
            if items is None:
                continue
            if not isinstance(items, list):
                raise PreflightError(f'{key}.{group} must be a list.')
            for index, item in enumerate(items):
                if not isinstance(item, dict):
                    raise PreflightError(f'{key}.{group}[{index}] must be a JSON object.')
                check(f'{key}.{group}[{index}].note', item.get('note'))
        code_dir_node = _expect_dict(resources.get('code_dir'), f'{key}.code_dir')
        if code_dir_node is not None:
            check(f'{key}.code_dir.note', code_dir_node.get('note'))


def normalize_request(raw, ws, target_id, *, req_id=None, engine_repo=None, engine_rev=None, origin=None, workspace_resources=None):
    """Normalize plain text, intent.task-input/1, factory.task-input/1, or native request JSON into canonical request dict."""
    target = ws.objects[target_id]
    model_obj = ws.objects[target['given']['model']]
    hw_obj = ws.objects[target['given']['hardware']]
    default_model_name = model_obj.get('title', target['given']['model']).split('(')[0].strip()
    default_hw_name = hw_obj.get('title', target['given']['hardware']).split('(')[0].strip()
    code_dir = _expect_dict(workspace_resources.get('code_dir'), 'workspace_resources.code_dir') if isinstance(workspace_resources, dict) else None
    validate_request_repositories(raw if isinstance(raw, dict) else None, repo=engine_repo, repo_field='repository')
    origin_repo = _origin_repository(code_dir)

    def resolve_revision(declared=None):
        explicit = engine_rev or declared
        if not code_dir:
            return explicit
        head = code_dir.get('head_commit')
        if explicit and head and not rev_matches(head, explicit):
            raise PreflightError(f'code_dir "{code_dir["id"]}" HEAD ({head[:12]}) does not match pinned engine revision ({explicit[:12]})')
        return explicit or head or 'local-unversioned'

    if isinstance(raw, str):
        eff_repo = engine_repo or origin_repo
        eff_rev = resolve_revision()
        norm = {
            'origin': origin or 'direct natural-language request',
            'description': raw.strip(),
            'target': {'model': default_model_name, 'hardware': default_hw_name},
            'source': {
                'repository': eff_repo or 'https://github.com/ggml-org/llama.cpp',
                'revision': eff_rev or '9048bad8d6e3a0f9f1726e238e451181c7e02613',
            },
        }
        if workspace_resources:
            norm['workspace_resources'] = workspace_resources
        return norm, (req_id or 'custom-request')

    if isinstance(raw, dict) and raw.get('schema') == 'intent.task-input/1':
        validate_task_input(raw)
        intent = raw['intent']
        anchors = raw['anchors']
        eng = anchors.get('engine') or {}

        eff_repo = engine_repo or eng.get('repository')
        eff_rev = resolve_revision(eng.get('revision') or eng.get('base_revision'))

        if code_dir:
            if not eff_repo:
                eff_repo = origin_repo or f'local://{code_dir["id"]}'
        else:
            if not eff_rev:
                raise PreflightError(
                    'intent.task-input/1 requires anchors.engine.revision (with repository) or a code_dir; '
                    'silent fallback to a default revision is not allowed.'
                )
            if not eff_repo:
                raise PreflightError(
                    'intent.task-input/1 requires anchors.engine.repository when no code_dir is provided.'
                )

        goal = intent['goal'].strip()
        outcomes = [s.strip() for s in (intent.get('desired_outcomes') or []) if str(s).strip()]
        if outcomes:
            sep = ' ' if goal.endswith(('.', '!', '?')) else '. '
            description = f'{goal}{sep}Desired outcomes: {"; ".join(outcomes)}'
        else:
            description = goal

        norm = {
            'origin': origin or f'normalized from intent.task-input/1 (task_id: {raw["task_id"]})',
            'description': description,
            'target': {'model': default_model_name, 'hardware': default_hw_name},
            'source': {'repository': eff_repo, 'revision': eff_rev},
        }
        if intent.get('kind_hint'):
            norm['kind_hint'] = intent['kind_hint']
        if outcomes:
            norm['desired_outcomes'] = outcomes
        ec = raw.get('execution_constraints') or {}
        constraints = {}
        if 'allowed_effects' in ec:
            constraints['allowed_effects'] = list(ec['allowed_effects'])
        if 'budget' in ec:
            constraints['budget'] = dict(ec['budget'])
        for key in ('dimension_shape', 'parent_winner'):
            if key in ec:
                constraints[key] = ec[key]
        if constraints:
            norm['constraints'] = constraints
        if ec.get('notes'):
            norm['notes'] = list(ec['notes'])
        if workspace_resources:
            norm['workspace_resources'] = workspace_resources
        return norm, (req_id or raw['task_id'])

    if raw.get('format') == 'factory.task-input/1' or ('objective' in raw and 'description' not in raw):
        subj = raw.get('subject') or {}
        eng = subj.get('engine') or {}
        mdl = subj.get('model') or {}
        tgt = raw.get('target') or {}
        eff_repo = engine_repo or eng.get('source') or eng.get('repository') or origin_repo
        eff_rev = resolve_revision(eng.get('revision'))
        norm = {
            'origin': origin or f'normalized from {raw.get("format", "task-input")} (requirements_id: {raw.get("requirements_id", "unknown")})',
            'description': raw['objective'],
            'target': {
                'model': mdl.get('name', default_model_name),
                'hardware': tgt.get('machine') or tgt.get('hardware') or default_hw_name,
            },
            'source': {
                'repository': eff_repo or 'https://github.com/ggml-org/llama.cpp',
                'revision': eff_rev or '9048bad8d6e3a0f9f1726e238e451181c7e02613',
            },
        }
        if 'constraints' in raw:
            norm['constraints'] = raw['constraints']
        if 'notes' in raw:
            norm['notes'] = raw['notes']
        if 'acceptance_criteria' in raw:
            norm['acceptance_criteria'] = raw['acceptance_criteria']
        if 'requirements_id' in raw:
            norm['requirements_id'] = raw['requirements_id']
        if workspace_resources:
            norm['workspace_resources'] = workspace_resources
        inferred_id = req_id or re.sub(r'[^a-z0-9-]+', '-', str(raw.get('requirements_id', 'task-request')).lower()).strip('-')
        return norm, inferred_id

    norm = dict(raw)
    if workspace_resources is None:
        resources = _expect_dict(norm.get('workspace_resources'), 'workspace_resources') or {}
        code_dir = _expect_dict(resources.get('code_dir'), 'workspace_resources.code_dir')
        origin_repo = _origin_repository(code_dir)
        for dataset in resources.get('datasets', []):
            check_dataset_binding(dataset)
    if engine_repo:
        norm.setdefault('source', {})['repository'] = engine_repo
    elif origin_repo and not (norm.get('source') or {}).get('repository'):
        norm.setdefault('source', {})['repository'] = origin_repo
    check_repository_value('source.repository', (norm.get('source') or {}).get('repository'))
    if engine_rev or code_dir:
        norm.setdefault('source', {})['revision'] = resolve_revision(norm.get('source', {}).get('revision'))
    if workspace_resources:
        norm['workspace_resources'] = workspace_resources
    return norm, (req_id or 'request')


def compute_misfits(ws, target):
    model = ws.objects[target['given']['model']]
    hw = ws.objects[target['given']['hardware']]
    env = ws.objects.get(target['given'].get('environment'))
    if not env:
        return []
    direct = {}
    for path in hw['access_paths']:
        if path['kind'] == 'direct':
            direct.setdefault(path['pool'], []).append(path['unit'])
    misfits = []
    idx = 1
    for data in model.get('data', []):
        size = data.get('size')
        if data.get('kind') != 'weight' or not isinstance(size, dict):
            continue
        for alloc in env.get('allocatable', []):
            if alloc['pool'] not in direct or alloc['unit'] != size['unit']:
                continue
            if size['value'] <= alloc['value']:
                continue
            pool = next(p for p in hw['memory_pools'] if p['id'] == alloc['pool'])
            row = {
                'id': f'M{idx}',
                'what': {'data': data['id'], 'size': {k: size[k] for k in ('value', 'unit', 'unit_basis', 'status') if k in size}},
                'does_not_fit': {
                    'pool': pool['id'], 'kind': pool['kind'],
                    'used_directly_by': direct[pool['id']],
                    'allocatable': {k: alloc[k] for k in ('value', 'unit', 'unit_basis', 'status') if k in alloc},
                },
                'ratio': round(size['value'] / alloc['value'], 2),
            }
            if 'encoded_bits' in data:
                row['what']['size']['at_bits_per_weight'] = data['encoded_bits']
            for op in model.get('operations', []):
                sel = op.get('selects')
                if sel and any(data['id'] in (o.get('reads') or []) for o in model['operations'] if o['id'] == sel['operation']):
                    row['what']['selected'] = {k: sel[k] for k in ('pick', 'out_of', 'per')}
            misfits.append(row)
            idx += 1
    return misfits


def detect_target_defects(ws, target):
    """Auto-detect objective defects in the pinned target (generic across any target)."""
    defects = []
    checkpoint = str((target.get('delivery') or {}).get('model_checkpoint', {}).get('value', ''))
    reqs = target['contract']['requirements']
    reqs_by_id = {r['id']: r for r in reqs}
    for r in reqs:
        rid = r['id']
        note = str(r.get('note', ''))
        source = str(r.get('source', ''))
        baseline = str(r.get('baseline', ''))
        comparison = str(r.get('comparison', ''))
        if baseline and ('not been set again' in source.lower() or (checkpoint and checkpoint.lower() not in baseline.lower() and 'conversion' in baseline.lower())):
            defects.append({
                'about': f'contract.requirements.{rid}.baseline',
                'quote': source if 'not been set again' in source.lower() else baseline,
                'says': f'{rid}.baseline references a different checkpoint/conversion than delivery.model_checkpoint ({checkpoint}).',
                'owner': 'the project and the bench owner',
            })
        if comparison and 'not set' in comparison.lower():
            defects.append({
                'about': f'contract.requirements.{rid}.comparison',
                'quote': comparison,
                'says': f'{rid}.comparison leaves the pass/fail comparison rule unsettled.',
                'owner': 'the project and the bench owner',
            })
        if 'has not been computed' in note.lower():
            defects.append({
                'about': f'contract.requirements.{rid}.note',
                'quote': ('The figure this requirement defines has not been computed.'
                          if 'The figure this requirement defines has not been computed.' in note else note),
                'says': f'{rid} lacks a working measurement instrument today ({note[:140]}). Any obligation observing {rid} must wait on N-inst-{rid}.',
                'owner': 'the bench owner',
                'implies_instrument_need': f'N-inst-{rid}',
            })
        if re.search(r'\bGiB\b', note, re.I):
            references = re.findall(r'[\w-]+', str(r.get('accounting_boundary', '')))
            for ref in dict.fromkeys(references):
                if reqs_by_id.get(ref, {}).get('unit') != 'GB':
                    continue
                defects.append({
                    'about': f'contract.requirements.{rid}.note',
                    'quote': 'Its unit is GiB.' if 'Its unit is GiB.' in note else note,
                    'says': f'{rid} is recorded in GiB while {ref} is stated in decimal GB (~7.4% difference); normalize units before comparing.',
                    'owner': 'the bench owner',
                })
        if 'was not checked in the runtime' in note.lower():
            defects.append({
                'about': f'contract.requirements.{rid}.note',
                'quote': note,
                'says': f'{rid} definition (e.g. includes_first_token={r.get("includes_first_token")}) has not been verified in the runtime source.',
                'owner': 'the bench owner',
            })
    return defects


def screen_evidence(ws, target, target_id, engine_name, revision, req_ids):
    """Screen all ontology evidence against all 6 comparability conditions."""
    rows = []
    for ev in sorted(ws.of_kind('evidence'), key=lambda e: e['id']):
        build = str(ev.get('engine_build_digest', ''))
        under = ev.get('measured_under') or {}
        tokens = re.findall(r'\b[0-9a-f]{7,40}\b', build)
        written = re.search(r'\+ (.*?)(?: \(|;|$)', build)
        fails = []
        if engine_name.lower() not in build.lower():
            fails.append('engine')
        if not any(rev_matches(revision, t) for t in tokens):
            fails.append('revision')
        if under.get('model') != target['given']['model']:
            fails.append('model')
        if under.get('hardware') != target['given']['hardware'] or under.get('environment') != target['given']['environment']:
            fails.append('machine')
        speaks = {v.split('#')[1] for v in ev.get('verifies') or [] if v.startswith(target_id + '#')}
        if not speaks & set(req_ids):
            fails.append('requirement')
        if not (under.get('resolved_settings') or ev.get('resolved_settings')):
            fails.append('settings')
        rows.append({
            'evidence': ev['id'],
            'revision': tokens[0] if tokens else None,
            'model': under.get('model') or f'UNSET (written: {written.group(1) if written else "?"})',
            'verifies': sorted(speaks),
            'fails': fails,
        })
    return rows


def canonical_u_map(findings):
    grouped = {}
    for f in findings:
        if not f['blocking']:
            continue
        p = f['path']
        if p.startswith('contract.requirements.'):
            req_id = p.split('.')[2]
            uid = f'U-{req_id}'
        elif p == 'contract.allowed_transformations':
            uid = 'U-allowed'
        elif p == 'interface.streaming':
            uid = 'U-streaming'
        else:
            uid = 'U-' + re.sub(r'[^a-z0-9]+', '-', p.lower()).strip('-')
        entry = grouped.setdefault(uid, {'id': uid, 'in': 'the target', 'about': [], 'says': [], 'owner': f['owner']})
        entry['about'].append(p)
        entry['says'].append(f['says'])
    return grouped


def build_packet(onto_dir, target_id, request_file, out_file=None, *, ws=None, user_resources=None, provided_needs=None, extra_warnings=None, doc_texts=None):
    onto = pathlib.Path(onto_dir).resolve()
    so_check = load_so_check(onto)
    if ws is None:
        ws = so_check.Workspace(onto)
    target = ws.objects[target_id]
    req = json.loads(pathlib.Path(request_file).read_text(encoding='utf-8'))
    nt_doc = load_node_types(onto)
    so_text = run_so_check(onto, target_id, ws=ws)
    concl, findings, mechs = parse_so_check(so_text)
    schema_findings = [f for f in findings if f['kind'] == 'schema']
    if schema_findings:
        # A description that breaks the ontology schema is not a target with open decisions;
        # it is invalid input and goes back to its author. Never turn it into undecided items.
        raise PreflightError(
            f'target {target_id} does not pass the ontology schema ({len(schema_findings)} findings): '
            + '; '.join(f"{f['path']}: {f['says']}" for f in schema_findings)
        )

    engine_name = req['source']['repository'].rstrip('/').split('/')[-1]
    revision = req['source']['revision']
    inv, mapping = load_engine_inventory(onto, engine_name, revision)
    inv_rev = str(inv['revision']).split()[0] if inv and inv.get('revision') else None
    inv_fresh = bool(inv and mapping and rev_matches(revision, inv_rev))
    in_engine_by_type = {}
    if inv_fresh:
        known_types = {t['id'] for t in nt_doc['types']}
        for part in inv.get('parts', []):
            pid = part['id']
            ts = [t for t in [mapping.get('assignment', {}).get(pid)] + mapping.get('also', {}).get(pid, []) if t in known_types]
            for tid in ts:
                in_engine_by_type.setdefault(tid, []).append(pid)

    u_map = canonical_u_map(findings)
    defects = detect_target_defects(ws, target)
    misfits = compute_misfits(ws, target)

    req_rows, all_req_ids = [], []
    for r in target['contract']['requirements']:
        all_req_ids.append(r['id'])
        quantity, role, direction, absolute_relation = requirement_measure(ws, r)
        row = dict(r, quantity=quantity)
        row['_quantity_role'] = role
        row['_polarity'] = direction
        row['_absolute_relation'] = absolute_relation
        row['_canonical_undecided_id'] = f'U-{r["id"]}' if f'U-{r["id"]}' in u_map else None
        req_rows.append(row)

    mech_rows = []
    for mid, (verdict, rows) in mechs.items():
        doc = ws.objects[mid]
        unknowns = []
        for status, words, _, _ in rows:
            if status == 'unknown':
                b = next(x for x in doc['because'] if x['text'] == words)
                prop = (b.get('args') or {}).get('property')
                unknowns.append({
                    'text': words,
                    'property': prop,
                    'canonical_need_id': f'N-mech-{prop.replace("_", "-")}' if prop else 'N-mech-unknown',
                    'how_to_measure': b.get('measure'),
                })
        mech_rows.append({
            'id': mid,
            'on_this_target': verdict,
            'summary': doc.get('summary'),
            'equivalence': doc.get('equivalence'),
            'unknown_preconditions': unknowns,
            'observation_points': (doc.get('needs') or {}).get('observation_points'),
        })

    ev_rows = screen_evidence(ws, target, target_id, engine_name, revision, all_req_ids)
    same_engine_ev = [e for e in ev_rows if 'engine' not in e['fails'] and 'machine' not in e['fails']]

    # Warn explicitly if request model name differs from pinned target model
    target_model_title = str(ws.objects[target['given']['model']].get('title', ''))
    req_model_name = str(req.get('target', {}).get('model', ''))
    warnings = []
    if req_model_name and req_model_name.split(',')[0].strip().lower() not in target_model_title.lower():
        warnings.append(
            f'REQUEST MODEL MISMATCH: request names "{req_model_name}", '
            f'while pinned target {target_id} is "{target_model_title}" '
            f'(checkpoint: {target["delivery"]["model_checkpoint"]["value"]}). '
            f'Confirm whether to switch --target or flag this mismatch.'
        )
    if extra_warnings:
        warnings.extend(extra_warnings)

    ws_res = req.get('workspace_resources') or {}
    code_dir = ws_res.get('code_dir') if isinstance(ws_res, dict) else None
    engine_ground = {
        'name': engine_name,
        'repository': req['source']['repository'],
        'revision': revision,
        'stored_inventory_revision': inv_rev,
        'inventory_matches_pinned': inv_fresh,
        'canonical_stale_need_id': None if inv_fresh else 'N-desc',
    }
    if code_dir:
        lw = {'resource_id': code_dir['id'], 'dirty': bool(code_dir.get('dirty', False))}
        if 'changed_files_count' in code_dir:
            lw['changed_files_count'] = int(code_dir['changed_files_count'])
        engine_ground['local_workspace'] = lw
        if code_dir_unverified(code_dir):
            engine_ground['canonical_dirty_need_id'] = 'N-local-diff'

    usr_code_dir = (user_resources or {}).get('code_dir') or {}
    changed_files = usr_code_dir.get('changed_files') or []
    if changed_files:
        shown_code_dir = dict(usr_code_dir, changed_files=changed_files[:MAX_CHANGED_FILES])
        if len(changed_files) > MAX_CHANGED_FILES:
            shown_code_dir['changed_files_truncated'] = True
        touched = touched_components(changed_files, inv, mapping, {t['id'] for t in nt_doc['types']})
        if touched:
            shown_code_dir['touched_components'] = touched
        user_resources = dict(user_resources, code_dir=shown_code_dir)
    needs_digest = any(d.get('needs_digest') for d in (user_resources or {}).get('documents') or [])
    type_hints = document_type_hints(nt_doc['types'], doc_texts) if doc_texts else []

    packet = {
        'grounding_format': 'intent.ground/1',
        'request': req,
        **({'warnings': warnings} if warnings else {}),
        **({'user_resources': user_resources} if user_resources else {}),
        **({'needs_digest': True} if needs_digest else {}),
        **({'document_type_hints': type_hints} if type_hints else {}),
        **({'provided_needs': provided_needs} if provided_needs else {}),
        'pins': {
            'request_sha256': sha256_norm(request_file),
            'target_spec': target_id,
            'target_sha256': sha256_norm(ws.files[target_id]),
            'target_checked': concl,
            'node_types_draft': nt_doc['draft_version'],
            'node_types_sha256': sha256_norm(onto / 'ontology/node-types.draft.yaml'),
        },
        'subject': {
            'engine': engine_ground,
            'model': {
                'id': target['given']['model'],
                'title': target_model_title,
                'checkpoint': target['delivery']['model_checkpoint'],
                'note': ws.objects[target['given']['model']].get('note'),
            },
            'machine': {
                'hardware': target['given']['hardware'],
                'environment': target['given']['environment'],
                'hardware_title': ws.objects[target['given']['hardware']].get('title'),
            },
            'misfits': misfits,
        },
        'target': {
            'requirements': req_rows,
            'allowed_transformations': target['contract'].get('allowed_transformations'),
            'equivalence_floor': so_check.contract_floor(target),
            'workload': target['contract']['workload'],
            'delivery': target['delivery'],
            'canonical_target_undecided': list(u_map.values()),
            'auto_detected_target_defects': defects,
        },
        'mechanisms': mech_rows,
        'evidence_screening': {
            'comparable_count': sum(1 for e in ev_rows if not e['fails']),
            'canonical_baseline_need_id': 'N-baseline',
            'same_engine_and_machine': same_engine_ev,
        },
        'node_types_menu': [
            {'id': t['id'], 'group': t['group'], 'summary': t['summary'],
             **({'needed_when': t['needed_when']} if 'needed_when' in t else {}),
             **({'in_engine': in_engine_by_type[t['id']]} if t['id'] in in_engine_by_type else {})}
            for t in nt_doc['types']
        ],
    }

    text = dump_yaml(packet)
    if out_file:
        pathlib.Path(out_file).parent.mkdir(parents=True, exist_ok=True)
        pathlib.Path(out_file).write_text(text, encoding='utf-8', newline='\n')
    return packet, text


def inspect_types(onto_dir, ids):
    nt_doc = load_node_types(onto_dir)
    found = [t for t in nt_doc['types'] if t['id'] in ids]
    missing = sorted(set(ids) - {t['id'] for t in found})
    return dump_yaml({'effect_levels': nt_doc['effect_levels'], 'missing': missing, 'types': found})
