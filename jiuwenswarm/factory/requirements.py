"""Official TaskInput loader and canonical extractor (``schema: intent.contract/2`` YAML).

``intent.contract/2`` YAML is the sole accepted TaskInput format for the TaskGraph Planner.
Legacy custom formats (``factory.task-input/1`` / ``factory.requirements/1`` JSON) are
explicitly rejected. All field normalization and ``factory.contract/2`` projection live here
so planner modules share a single source of truth.
"""
from __future__ import annotations

import json
from pathlib import Path
import re

import yaml

from . import contract_v2, targets

FORMAT = 'intent.contract/2'
FORMATS = frozenset({FORMAT})
LEGACY_FORMATS = frozenset({'factory.task-input/1', 'factory.requirements/1'})
SCHEMA = Path(__file__).with_name('schemas') / 'intent-contract-2.schema.json'
SHIPPED = Path(__file__).with_name('requirements')
PINNED_COMMIT_SHA = re.compile(r'^[0-9a-fA-F]{40}$')


def is_pinned_commit_sha(raw: str | None) -> bool:
    """True iff ``raw`` is an immutable 40-character hexadecimal Git commit SHA."""
    return bool(isinstance(raw, str) and PINNED_COMMIT_SHA.fullmatch(raw.strip()))

_BETTER_MAP = {
    'lower_is_better': 'lower',
    'higher_is_better': 'higher',
    'none': 'none',
    'lower': 'lower',
    'higher': 'higher',
}


def input_id(document):
    """Canonical TaskInput identifier from ``contract.id``."""
    if not isinstance(document, dict):
        return None
    contract = document.get('contract')
    if isinstance(contract, dict) and contract.get('id'):
        return str(contract['id'])
    return None


def objective_info(document):
    """Structured ``objective`` block from an ``intent.contract/2`` document."""
    obj = document.get('objective') if isinstance(document, dict) else None
    return dict(obj) if isinstance(obj, dict) else {}


def objective_text(document):
    """Natural-language main objective request string."""
    return str(objective_info(document).get('request') or '').strip()


def objective_terms(document):
    """Target sub-module change declarations from ``objective.in_target_terms.changes``."""
    terms = objective_info(document).get('in_target_terms')
    if not isinstance(terms, dict):
        return []
    return [dict(c) for c in (terms.get('changes') or []) if isinstance(c, dict)]


def engine_info(document):
    """Normalized engine metadata ``{name, repository, source, revision, description_status}``."""
    subject = (document.get('subject') or {}) if isinstance(document, dict) else {}
    engine = subject.get('engine') if isinstance(subject.get('engine'), dict) else {}
    repo = str(engine.get('repository') or engine.get('source') or '')
    return {
        'name': str(engine.get('name') or 'llama.cpp'),
        'repository': repo,
        'source': repo,
        'revision': str(engine.get('revision') or ''),
        'description_status': str(engine.get('description_status') or ''),
    }


def model_info(document):
    """Normalized model metadata ``{name, checkpoint, manifest, format, profile}``."""
    subject = (document.get('subject') or {}) if isinstance(document, dict) else {}
    model = subject.get('model') if isinstance(subject.get('model'), dict) else {}
    checkpoint_raw = model.get('checkpoint')
    if isinstance(checkpoint_raw, dict):
        checkpoint = str(checkpoint_raw.get('value') or '')
        manifest = str(checkpoint_raw.get('manifest') or '')
    else:
        checkpoint = str(checkpoint_raw or '')
        manifest = str(model.get('manifest') or '')
    profile = model.get('profile') if isinstance(model.get('profile'), dict) else {}
    fmt = str(profile.get('checkpoint_format') or model.get('format') or '')
    return {
        'name': str(model.get('name') or 'target model'),
        'description': str(model.get('description') or ''),
        'checkpoint': checkpoint,
        'manifest': manifest,
        'format': fmt,
        'profile': dict(profile),
    }


def _slug_profile(raw: str) -> str:
    cleaned = re.sub(r'[^a-z0-9._-]+', '-', (raw or '').strip().lower()).strip('-')
    return cleaned or 'target'


def target_info(document):
    """Normalized machine/target descriptor derived from ``subject.machine``."""
    subject = (document.get('subject') or {}) if isinstance(document, dict) else {}
    machine = subject.get('machine') if isinstance(subject.get('machine'), dict) else {}
    platform = machine.get('platform') if isinstance(machine.get('platform'), dict) else {}

    name = str(machine.get('name') or 'target')
    hardware = str(machine.get('hardware') or '')
    gpu = str(platform.get('gpu') or '')
    arch = str(platform.get('arch') or '')
    cuda = str(platform.get('cuda') or '')
    hw_hint = f'{name} {hardware} {gpu}'.lower()

    if 'dgx-spark' in hw_hint or 'dgx spark' in hw_hint or 'gb10' in hw_hint:
        profile = 'spark-gb10'
    elif 'jetson' in hw_hint or 'orin' in hw_hint:
        profile = 'jetson-orin'
    elif hardware:
        profile = _slug_profile(hardware.rsplit('/', 1)[-1])
    else:
        profile = _slug_profile(name)

    sm_raw = platform.get('sm')
    if sm_raw is not None and str(sm_raw).strip():
        sm = str(sm_raw).strip().removeprefix('sm_')
    elif 'gb10' in hw_hint or 'blackwell' in hw_hint or 'dgx-spark' in hw_hint:
        sm = '121'
    else:
        sm = ''

    memory_gb = _safe_memory_gb(machine.get('memory_gb'))
    pools = platform.get('allocatable_pools') if isinstance(platform.get('allocatable_pools'), list) else []
    if memory_gb is None and pools:
        first_pool = pools[0] if isinstance(pools[0], dict) else {}
        val = first_pool.get('value')
        if isinstance(val, (int, float)):
            memory_gb = float(val)

    return {
        'profile': profile,
        'name': name,
        'machine': f'{name} GB10' if ('gb10' in gpu.lower() and 'gb10' not in name.lower()) else name,
        'hardware': hardware,
        'environment': str(machine.get('environment') or ''),
        'arch': arch,
        'gpu': gpu,
        'cuda': cuda,
        'sm': sm,
        'memory_gb': memory_gb,
        'unified_memory': bool(platform.get('unified_memory', False)),
        'node_count': int(machine.get('node_count') or 1),
    }


DEFAULT_ALLOWED_EFFECTS = ('workspace.read', 'workspace.write', 'process.exec')
DEFAULT_BUDGET = {'max_turns': 300, 'wall_clock_s': 21600}


def constraints_info(document):
    """Normalized execution constraints ``{allowed_effects, budget, operational_notes}``.

    ``execution_constraints`` is optional in ``intent.contract/2``; when omitted by the
    Intent Compiler, safe factory defaults are supplied automatically.
    """
    has_ec = isinstance(document, dict) and isinstance(document.get('execution_constraints'), dict)
    ec = document['execution_constraints'] if has_ec else {}
    if has_ec and 'allowed_effects' in ec and ec['allowed_effects'] is not None:
        allowed_effects = [str(e) for e in ec['allowed_effects']]
    else:
        allowed_effects = list(DEFAULT_ALLOWED_EFFECTS)
    budget = ec.get('budget') if isinstance(ec.get('budget'), dict) else {}
    max_turns = budget.get('max_turns')
    wall_clock_s = budget.get('wall_clock_s')
    return {
        'allowed_effects': allowed_effects,
        'budget': {
            'max_turns': int(max_turns) if isinstance(max_turns, (int, float)) and max_turns > 0 else DEFAULT_BUDGET['max_turns'],
            'wall_clock_s': int(wall_clock_s) if isinstance(wall_clock_s, (int, float)) and wall_clock_s > 0 else DEFAULT_BUDGET['wall_clock_s'],
        },
        'operational_notes': [str(n) for n in (ec.get('operational_notes') or [])],
    }


def scope_parts(document):
    """Return ``(changed_parts, relied_on_parts, all_parts)`` from ``scope.parts``."""
    scope = (document.get('scope') or {}) if isinstance(document, dict) else {}
    parts = [dict(p) for p in (scope.get('parts') or []) if isinstance(p, dict)]
    changed = [p for p in parts if p.get('role') == 'changed']
    relied_on = [p for p in parts if p.get('role') == 'relied_on']
    return changed, relied_on, parts


def is_part_optional(part_spec: dict | None, term_spec: dict | None = None) -> bool:
    """True iff ``part_spec`` or ``term_spec`` explicitly marks a part/change as optional.

    Never inferred from prose: requires an explicit boolean ``optional: true`` or
    ``required: false`` on ``scope.parts[*]`` or ``objective.in_target_terms.changes[*]``.
    An explicit ``optional: false`` or ``required: true`` on either spec takes precedence
    and keeps the part required.
    """
    def _explicit_optional(spec: dict | None) -> bool | None:
        if not isinstance(spec, dict):
            return None
        opt = spec.get('optional') if isinstance(spec.get('optional'), bool) else None
        req_flag = spec.get('required') if isinstance(spec.get('required'), bool) else None
        if opt is False or req_flag is True:
            return False
        if opt is True or req_flag is False:
            return True
        return None

    p_flag = _explicit_optional(part_spec)
    t_flag = _explicit_optional(term_spec)
    if p_flag is False or t_flag is False:
        return False
    return bool(p_flag or t_flag)


def is_open_means_task(document) -> bool:
    """True when ``document`` leaves engine implementation means open (``scope.means == 'open'``)."""
    if not isinstance(document, dict):
        return False
    changed_parts, _, _ = scope_parts(document)
    if changed_parts or objective_terms(document):
        return False
    scope = document.get('scope') if isinstance(document.get('scope'), dict) else {}
    means = str(scope.get('means') or '').strip().lower()
    if means == 'open':
        return True
    obj_kind = str(objective_info(document).get('kind') or '').strip().lower()
    return obj_kind in {'improve', 'enable'} and means != 'none'


def is_pure_build_or_delivery_task(document) -> bool:
    """True when ``document`` specifies a build/delivery/bring-up/characterize run with zero source code changes."""
    if not isinstance(document, dict):
        return False
    if is_open_means_task(document):
        return False
    changed_parts, _, _ = scope_parts(document)
    if changed_parts or objective_terms(document):
        return False
    obj_kind = str(objective_info(document).get('kind') or '').strip().lower()
    if obj_kind in {'change', 'improve', 'enable'}:
        return False
    obs = obligations_list(document)
    if any(isinstance(o.get('deliverable'), dict) and o['deliverable'].get('kind') == 'source_change' for o in obs):
        return False
    scope = document.get('scope')
    if isinstance(scope, dict):
        means = str(scope.get('means') or '').strip().lower()
        if means == 'none':
            return True
        if means not in {'named', 'open'} and len(changed_parts) == 0:
            return True
    return obj_kind in {'deliver', 'characterize'}


def stays_info(document) -> list[dict]:
    """Extract preserved invariants (``stays``) from ``scope.parts[*].stays`` and top-level/objective ``stays``."""
    if not isinstance(document, dict):
        return []
    out: list[dict] = []
    scope = document.get('scope') if isinstance(document.get('scope'), dict) else {}
    for part in (scope.get('parts') or []):
        if not isinstance(part, dict):
            continue
        pname = str(part.get('node_type') or part.get('part') or '').strip()
        raw_stays = part.get('stays')
        if isinstance(raw_stays, dict) and raw_stays:
            forms = [str(x) for x in (raw_stays.get('forms') or []) if str(x).strip()]
            choices = [str(x) for x in (raw_stays.get('choices') or []) if str(x).strip()]
            quote = str(raw_stays.get('because_quote') or raw_stays.get('because') or '').strip()
            clauses = [*forms, *choices]
            detail = '; '.join(clauses) if clauses else (quote or 'preserve unchanged default behavior')
            if quote and clauses:
                summary = f"{pname}: keep {detail} ({quote})"
            else:
                summary = f"{pname}: keep {detail}" if pname else detail
            out.append({
                'part': pname,
                'role': str(part.get('role') or ''),
                'forms': forms,
                'choices': choices,
                'because_quote': quote,
                'summary': summary,
            })
        elif isinstance(raw_stays, str) and raw_stays.strip():
            txt = raw_stays.strip()
            out.append({
                'part': pname,
                'role': str(part.get('role') or ''),
                'forms': [txt],
                'choices': [],
                'because_quote': '',
                'summary': f"{pname}: keep {txt}" if pname else txt,
            })

    itt = (objective_info(document).get('in_target_terms') or {})
    extra_sources = [
        scope.get('stays'),
        itt.get('stays') if isinstance(itt, dict) else None,
        document.get('stays'),
    ]
    for src in extra_sources:
        if isinstance(src, list):
            for item in src:
                if isinstance(item, dict):
                    pname = str(item.get('part') or item.get('node_type') or 'boundary').strip()
                    forms = [str(x) for x in (item.get('forms') or []) if str(x).strip()]
                    choices = [str(x) for x in (item.get('choices') or []) if str(x).strip()]
                    stmt = str(item.get('statement') or item.get('summary') or item.get('invariant') or '').strip()
                    quote = str(item.get('because_quote') or item.get('because') or '').strip()
                    detail = stmt or '; '.join([*forms, *choices]) or quote
                    if detail:
                        out.append({
                            'part': pname,
                            'role': 'stays',
                            'forms': forms or ([stmt] if stmt else []),
                            'choices': choices,
                            'because_quote': quote,
                            'summary': f"{pname}: {detail}" if pname and not detail.startswith(pname) else detail,
                        })
                elif isinstance(item, str) and item.strip():
                    out.append({
                        'part': 'boundary',
                        'role': 'stays',
                        'forms': [item.strip()],
                        'choices': [],
                        'because_quote': '',
                        'summary': item.strip(),
                    })
        elif isinstance(src, str) and src.strip():
            out.append({
                'part': 'boundary',
                'role': 'stays',
                'forms': [src.strip()],
                'choices': [],
                'because_quote': '',
                'summary': src.strip(),
            })
    return out


def acted_through_info(document) -> dict:
    """Extract ``acted_through`` boundary parts and ``scope.acted_through_status``."""
    if not isinstance(document, dict):
        return {'status': '', 'parts': [], 'part_names': []}
    scope = document.get('scope') if isinstance(document.get('scope'), dict) else {}
    parts = [
        dict(p)
        for p in (scope.get('parts') or [])
        if isinstance(p, dict) and p.get('role') == 'acted_through'
    ]
    top_at = document.get('acted_through')
    if isinstance(top_at, list):
        for item in top_at:
            if isinstance(item, dict):
                parts.append(dict(item))
            elif isinstance(item, str) and item.strip():
                parts.append({'node_type': item.strip(), 'role': 'acted_through'})
    names = list(dict.fromkeys(
        str(p.get('node_type') or p.get('part') or '').strip()
        for p in parts
        if str(p.get('node_type') or p.get('part') or '').strip()
    ))
    status = str(scope.get('acted_through_status') or document.get('acted_through_status') or '').strip()
    return {'status': status, 'parts': parts, 'part_names': names}


def withheld_verdicts(document) -> list[dict]:
    """Extract obligations (or contract-level verdicts) whose pass/fail verdict is ``withheld``."""
    if not isinstance(document, dict):
        return []
    out: list[dict] = []
    for ob in obligations_list(document):
        verdict = ob.get('verdict')
        if not isinstance(verdict, dict) or not verdict.get('withheld'):
            continue
        raw_w = verdict['withheld']
        w_ids = [str(x) for x in raw_w if str(x).strip()] if isinstance(raw_w, list) else [str(raw_w).strip()]
        out.append({
            'id': str(ob.get('id') or ''),
            'form': str(ob.get('form') or ''),
            'statement': str(ob.get('statement') or ''),
            'arms': [str(a) for a in (ob.get('arms') or []) if str(a).strip()],
            'withheld': w_ids,
            'until_then': str(verdict.get('until_then') or 'report'),
            'rule_once_decided': str(verdict.get('rule_once_decided') or ''),
            'instrument': str(verdict.get('instrument') or ''),
        })
    top_verdict = document.get('verdict')
    if isinstance(top_verdict, dict) and top_verdict.get('withheld'):
        raw_w = top_verdict['withheld']
        w_ids = [str(x) for x in raw_w if str(x).strip()] if isinstance(raw_w, list) else [str(raw_w).strip()]
        out.append({
            'id': 'contract_verdict',
            'form': 'verdict',
            'statement': str(top_verdict.get('rule_once_decided') or top_verdict.get('reason') or 'Contract verdict withheld pending open decision.'),
            'arms': [],
            'withheld': w_ids,
            'until_then': str(top_verdict.get('until_then') or 'report'),
            'rule_once_decided': str(top_verdict.get('rule_once_decided') or ''),
            'instrument': str(top_verdict.get('instrument') or ''),
        })
    return out


def misfit_info(document) -> list[dict]:
    """Extract hardware/model capacity misfits from ``subject.misfit`` (or top-level ``misfit``)."""
    if not isinstance(document, dict):
        return []
    subject = document.get('subject') if isinstance(document.get('subject'), dict) else {}
    raw = subject.get('misfit') if isinstance(subject.get('misfit'), list) else document.get('misfit')
    if not isinstance(raw, list):
        return []
    out: list[dict] = []
    for idx, item in enumerate(raw):
        if not isinstance(item, dict):
            continue
        mid = str(item.get('id') or f'M{idx + 1}')
        what = item.get('what') if isinstance(item.get('what'), dict) else {}
        dnf = item.get('does_not_fit') if isinstance(item.get('does_not_fit'), dict) else {}
        data_desc = str(what.get('data') or item.get('summary') or mid)
        size = what.get('size') if isinstance(what.get('size'), dict) else {}
        alloc = dnf.get('allocatable') if isinstance(dnf.get('allocatable'), dict) else {}
        pool = str(dnf.get('pool') or '')
        size_txt = f"{size.get('value')} {size.get('unit') or ''}".strip() if size.get('value') is not None else ''
        alloc_txt = f"{alloc.get('value')} {alloc.get('unit') or ''}".strip() if alloc.get('value') is not None else ''
        summary = data_desc
        if size_txt and pool:
            summary = f"{mid}: {data_desc} ({size_txt}) exceeds {pool}" + (f" ({alloc_txt})" if alloc_txt else "")
        out.append({
            'id': mid,
            'what': dict(what),
            'does_not_fit': dict(dnf),
            'summary': summary,
        })
    return out


def is_stale_description_status(status: str | None) -> bool:
    """True when ``subject.engine.description_status`` indicates stale/mismatched/unverified ontology anchors."""
    low = str(status or '').strip().lower()
    if not low:
        return False
    return any(tok in low for tok in ('stale', 'outdated', 'mismatch', 'unknown', 'unverified', 'missing', 'behind', 'drift'))


_FORMAT_MEDIA_TYPES = {
    'md': 'text/markdown',
    'txt': 'text/plain',
    'pdf': 'application/pdf',
    'json': 'application/json',
    'jsonl': 'application/x-ndjson',
    'csv': 'text/csv',
}
_SHA256_RE = re.compile(r'^[a-f0-9]{64}$')


def _clean_sha256(value) -> str | None:
    if isinstance(value, str):
        low = value.strip().lower()
        if _SHA256_RE.fullmatch(low):
            return low
    return None


def workspace_resources_info(document) -> list[dict]:
    """Normalize ``workspace_resources`` / ``local_workspace`` (PR #31 + legacy shapes) into host-free descriptors."""
    if not isinstance(document, dict):
        return []
    subject = document.get('subject') if isinstance(document.get('subject'), dict) else {}
    engine_block = subject.get('engine') if isinstance(subject.get('engine'), dict) else {}
    raw = (
        document.get('workspace_resources')
        or document.get('local_workspace')
        or subject.get('workspace_resources')
        or subject.get('local_workspace')
        or engine_block.get('local_workspace')
    )
    items: list[tuple[str | None, str | None, dict]] = []
    if isinstance(raw, dict):
        has_pr31_sections = any(k in raw for k in ('documents', 'datasets', 'code_dir'))
        if has_pr31_sections:
            if isinstance(raw.get('documents'), list):
                for entry in raw['documents']:
                    if isinstance(entry, dict):
                        items.append((None, 'document', entry))
            if isinstance(raw.get('datasets'), list):
                for entry in raw['datasets']:
                    if isinstance(entry, dict):
                        items.append((None, 'dataset', entry))
            code_dir_raw = raw.get('code_dir')
            if isinstance(code_dir_raw, dict):
                items.append((None, 'code_dir', code_dir_raw))
            elif isinstance(code_dir_raw, list):
                for entry in code_dir_raw:
                    if isinstance(entry, dict):
                        items.append((None, 'code_dir', entry))
            for k, entry in raw.items():
                if k in {'documents', 'datasets', 'code_dir', 'resources'}:
                    continue
                if isinstance(entry, dict):
                    items.append((str(k), None, entry))
        elif 'resources' in raw and isinstance(raw['resources'], list):
            for entry in raw['resources']:
                if isinstance(entry, dict):
                    items.append((None, None, entry))
        elif 'resource_id' in raw and 'id' not in raw:
            items.append((str(raw['resource_id']), 'code_dir', {**raw, 'id': raw['resource_id']}))
        else:
            for k, entry in raw.items():
                if isinstance(entry, dict):
                    items.append((str(k), None, entry))
    elif isinstance(raw, list):
        for entry in raw:
            if isinstance(entry, dict):
                items.append((None, None, entry))

    eng_lw = engine_block.get('local_workspace')
    if isinstance(eng_lw, dict) and (eng_lw.get('resource_id') or eng_lw.get('id')):
        lw_rid = str(eng_lw.get('resource_id') or eng_lw.get('id'))
        already_present = any(
            str(ent.get('id') or ent.get('resource_id') or kh or '') == lw_rid
            for kh, _, ent in items
        )
        if not already_present:
            items.append((lw_rid, 'code_dir', {**eng_lw, 'id': lw_rid}))

    supplied_by_res: dict[str, dict[str, str]] = {}
    for need_item in open_info(document)['needs']:
        nid = str(need_item.get('id') or '').strip()
        sup = need_item.get('supplied')
        if isinstance(sup, dict) and sup.get('resource_id'):
            s_rid = str(sup['resource_id']).strip()
            s_stat = str(sup.get('status') or '').strip()
            supplied_by_res[s_rid] = {'need_id': nid, 'status': s_stat}
            norm_s_rid = re.sub(r'[^A-Za-z0-9._-]+', '_', s_rid).strip('_.-')
            if norm_s_rid:
                supplied_by_res.setdefault(norm_s_rid, {'need_id': nid, 'status': s_stat})

    out: list[dict] = []
    seen: set[str] = set()
    for idx, (key_hint, kind_hint, entry) in enumerate(items):
        raw_id = str(entry.get('id') or entry.get('resource_id') or key_hint or f'resource_{idx + 1}')
        rid = re.sub(r'[^A-Za-z0-9._-]+', '_', raw_id).strip('_.-') or f'resource_{idx + 1}'
        if not rid[0].isalnum():
            rid = f'r_{rid}'
        rid = rid[:64]
        while rid in seen:
            rid = f'{rid[:58]}_{idx + 1}'
        seen.add(rid)

        resolved_kind = _safe_contract_text(str(entry.get('kind') or kind_hint or 'artifact'), kind_hint or 'artifact')
        fmt_raw = str(entry.get('format') or '').strip().lower()
        default_media = _FORMAT_MEDIA_TYPES.get(fmt_raw, 'application/x-directory' if resolved_kind == 'code_dir' else 'application/octet-stream')
        desc_raw = entry.get('description') or entry.get('summary') or entry.get('note') or entry.get('scope_note') or rid
        is_dirty = bool(entry.get('dirty', False))
        explicit_sha = _clean_sha256(entry.get('sha256'))
        tree_or_diff_sha = _clean_sha256(entry.get('tree_or_diff_sha256'))
        manifest_sha = _clean_sha256(entry.get('manifest_sha256'))

        if resolved_kind == 'code_dir':
            det_sha = None if is_dirty else (explicit_sha or manifest_sha or tree_or_diff_sha)
            is_mutable = bool(entry.get('mutable', False)) or is_dirty or (det_sha is None)
        else:
            det_sha = explicit_sha
            is_mutable = bool(entry.get('mutable', False))

        rec: dict = {
            'id': rid,
            'kind': resolved_kind,
            'description': _safe_contract_text(str(desc_raw), rid),
            'media_type': _safe_contract_text(str(entry.get('media_type') or default_media), default_media),
            'mutable': is_mutable,
        }
        if entry.get('role'):
            rec['role'] = _safe_contract_text(str(entry['role']), '')
        if fmt_raw:
            rec['format'] = _safe_contract_text(fmt_raw, '')
        if entry.get('note'):
            rec['note'] = _safe_contract_text(str(entry['note']), '')
        if entry.get('scope_note'):
            rec['scope_note'] = _safe_contract_text(str(entry['scope_note']), '')

        if entry.get('repo_path'):
            clean_rel = str(entry['repo_path']).lstrip('/').replace('\\', '/')
            if not contract_v2.HOST_PATH.search(clean_rel) and re.fullmatch(r'[A-Za-z0-9._-][A-Za-z0-9._/-]*', clean_rel):
                rec['repo_path'] = clean_rel

        if det_sha:
            rec['sha256'] = det_sha

        raw_size = entry.get('size_bytes') if entry.get('size_bytes') is not None else entry.get('size')
        if isinstance(raw_size, int) and not isinstance(raw_size, bool) and raw_size >= 0:
            rec['size_bytes'] = raw_size
            rec['size'] = raw_size
        elif resolved_kind == 'code_dir' and not is_mutable and det_sha:
            rec['size'] = 0

        for int_field in ('page_count', 'char_count', 'record_count', 'changed_files_count', 'file_count'):
            val = entry.get(int_field)
            if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
                rec[int_field] = val
        if entry.get('top_level_type'):
            rec['top_level_type'] = _safe_contract_text(str(entry['top_level_type']), '')
        for list_field in ('columns', 'keys_preview'):
            if isinstance(entry.get(list_field), list):
                rec[list_field] = [_safe_contract_text(str(x), '') for x in entry[list_field] if str(x).strip()]

        if resolved_kind == 'code_dir' or any(k in entry for k in ('is_git', 'head_commit', 'dirty', 'tree_or_diff_sha256', 'manifest_sha256')):
            if 'is_git' in entry:
                rec['is_git'] = bool(entry['is_git'])
            if 'dirty' in entry:
                rec['dirty'] = is_dirty
            for git_str_field in ('head_commit', 'branch', 'origin_url'):
                if entry.get(git_str_field):
                    rec[git_str_field] = _safe_contract_text(str(entry[git_str_field]), '')
            if tree_or_diff_sha:
                rec['tree_or_diff_sha256'] = tree_or_diff_sha
            if manifest_sha:
                rec['manifest_sha256'] = manifest_sha

        sup_meta = supplied_by_res.get(raw_id) or supplied_by_res.get(rid) or {}
        raw_need = entry.get('satisfies_need') or entry.get('for_need') or sup_meta.get('need_id')
        if raw_need:
            safe_need = _safe_contract_text(str(raw_need), rid)
            rec['satisfies_need'] = safe_need
            rec['for_need'] = safe_need

        usage_scope = str(entry.get('usage_scope') or '').strip()
        if usage_scope:
            rec['usage_scope'] = _safe_contract_text(usage_scope, '')
        is_smoke = bool(entry['is_smoke_fixture']) if 'is_smoke_fixture' in entry else False
        if 'is_smoke_fixture' in entry or is_smoke:
            rec['is_smoke_fixture'] = is_smoke
        supplied_status = str(sup_meta.get('status') or '').strip()
        if supplied_status:
            rec['supplied_status'] = _safe_contract_text(supplied_status, '')

        if is_smoke or usage_scope == 'smoke_only' or supplied_status == 'smoke_only':
            rec['qualification_status'] = 'smoke_only'
            rec['production_eligible'] = False
        elif usage_scope == 'partial' or supplied_status == 'partial':
            rec['qualification_status'] = 'partial'
            rec['production_eligible'] = False
        elif supplied_status == 'needs_qualification' or usage_scope == 'needs_qualification':
            rec['qualification_status'] = 'needs_qualification'
            rec['production_eligible'] = False
        elif usage_scope in {'', 'production_candidate', 'eligible'} and supplied_status in {'', 'production_candidate', 'eligible', 'met'}:
            rec['qualification_status'] = usage_scope or 'eligible'
            rec['production_eligible'] = True
        else:
            rec['qualification_status'] = usage_scope or supplied_status or 'unqualified'
            rec['production_eligible'] = False

        out.append(rec)
    return out


def obligations_list(document):
    """Return the list of obligation mappings from ``obligations``."""
    raw = (document.get('obligations') or []) if isinstance(document, dict) else []
    return [dict(o) for o in raw if isinstance(o, dict)]


def measurement_info(document):
    """Return the normalized ``measurement`` block."""
    meas = (document.get('measurement') or {}) if isinstance(document, dict) else {}
    return {
        'workload': meas.get('workload') if isinstance(meas.get('workload'), dict) else {},
        'arms': [dict(a) for a in (meas.get('arms') or []) if isinstance(a, dict)],
        'held_equal': list(meas.get('held_equal') or []),
        'observed': dict(meas.get('observed') or {}) if isinstance(meas.get('observed'), dict) else {},
        'reference_evidence': meas.get('reference_evidence'),
    }


def open_info(document):
    """Return open questions, unmet needs, and target defects."""
    op = (document.get('open') or {}) if isinstance(document, dict) else {}
    return {
        'undecided': [dict(u) for u in (op.get('undecided') or []) if isinstance(u, dict)],
        'needs': [dict(n) for n in (op.get('needs') or []) if isinstance(n, dict)],
        'target_defects': [dict(d) for d in (op.get('target_defects') or []) if isinstance(d, dict)],
    }


def _sanitize_extension_value(value):
    """Recursively scrub host paths from ``extensions`` values for portable contracts."""
    if isinstance(value, str):
        return contract_v2.HOST_PATH.sub('<host-path>', value)
    if isinstance(value, list):
        return [_sanitize_extension_value(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _sanitize_extension_value(v) for k, v in value.items()}
    return value


def summary_metadata(document):
    """Compact JSON-ready summary used by HTTP API and UI views."""
    engine = engine_info(document)
    model = model_info(document)
    target = target_info(document)
    ec = constraints_info(document)
    changed, relied_on, _ = scope_parts(document)
    stays = stays_info(document)
    acted_through = acted_through_info(document)
    withheld = withheld_verdicts(document)
    misfit = misfit_info(document)
    ws_resources = workspace_resources_info(document)
    obs = obligations_list(document)
    meas = measurement_info(document)
    op = open_info(document)
    return {
        'id': input_id(document) or '',
        'schema': str(document.get('schema') or FORMAT),
        'objective': objective_text(document),
        'engine': engine,
        'model': model,
        'target': target,
        'constraints': {
            'allowed_effects': ec['allowed_effects'],
            'budget': ec['budget'],
        },
        'notes': ec['operational_notes'],
        'changed_parts': [p.get('node_type') for p in changed if p.get('node_type')],
        'relied_on_parts': [p.get('node_type') for p in relied_on if p.get('node_type')],
        'acted_through_parts': acted_through['part_names'],
        'acted_through': acted_through,
        'stays': stays,
        'withheld_verdicts': withheld,
        'misfit': misfit,
        'workspace_resources': ws_resources,
        'obligations_count': len(obs),
        'obligations': [
            {
                'id': o.get('id'),
                'form': o.get('form'),
                'statement': o.get('statement'),
                'judged_by': o.get('judged_by'),
                'deliverable_kind': (o.get('deliverable') or {}).get('kind')
                if isinstance(o.get('deliverable'), dict) else None,
                'withheld': (o.get('verdict') or {}).get('withheld')
                if isinstance(o.get('verdict'), dict) else None,
            }
            for o in obs
        ],
        'arms': [a.get('id') for a in meas['arms'] if a.get('id')],
        'observed': list(meas['observed'].keys()),
        'open_counts': {
            'undecided': len(op['undecided']),
            'needs': len(op['needs']),
            'target_defects': len(op['target_defects']),
        },
        'open': op,
        'proposals': [dict(p) for p in (document.get('proposals') or []) if isinstance(p, dict)],
    }


def _safe_contract_text(text: str, fallback: str = 'value') -> str:
    """Normalize text for ``factory.contract/2`` projection (non-empty and free of host paths)."""
    cleaned = contract_v2.HOST_PATH.sub('<host-path>', str(text or '')).strip()
    return cleaned or fallback


def _safe_arm_id(raw: str, idx: int) -> str:
    cleaned = re.sub(r'[^A-Za-z0-9+._-]+', '_', str(raw or '').strip()).strip('_+.-')
    if not cleaned or not cleaned[0].isalnum():
        cleaned = f'arm_{idx + 1}'
    return cleaned[:64]


def _safe_metric_id(raw: str, idx: int) -> str:
    cleaned = re.sub(r'[^A-Za-z0-9._-]+', '_', str(raw or '').strip()).strip('_.-')
    if not cleaned or not cleaned[0].isalnum():
        cleaned = f'metric_{idx + 1}'
    return cleaned[:128]


def _safe_positive_int(raw, default: int = 1) -> int:
    if isinstance(raw, bool):
        return default
    if isinstance(raw, int):
        return max(1, raw)
    m = re.search(r'\d+', str(raw or ''))
    if m:
        return max(1, int(m.group(0)))
    return default


def _safe_memory_gb(raw) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return float(raw) if raw > 0 else None
    m = re.search(r'\d+(?:\.\d+)?', str(raw))
    if m:
        val = float(m.group(0))
        return val if val > 0 else None
    return None


def _arm_role(arm: dict, index: int, total: int) -> str:
    explicit = str(arm.get('role') or '').strip()
    if explicit in {'baseline', 'reference', 'yardstick', 'candidate', 'combined'}:
        return explicit
    aid = str(arm.get('id') or '').lower()
    if aid in {'reference', 'ref'}:
        return 'reference'
    if aid in {'baseline', 'stock'}:
        return 'baseline'
    if aid in {'on', 'combined'} or ('combined' in str(arm.get('is') or '').lower() and total > 2):
        return 'combined'
    if index == 0 and total > 1:
        return 'reference'
    return 'candidate'


def to_contract(document):
    """Build a valid ``factory.contract/2`` document from ``intent.contract/2``."""
    cid = input_id(document) or 'task'
    obj = objective_text(document) or 'Satisfy the official intent.contract/2 specification.'
    engine = engine_info(document)
    model = model_info(document)
    target = target_info(document)
    ec = constraints_info(document)
    changed, relied_on, _ = scope_parts(document)
    obs = obligations_list(document)
    meas = measurement_info(document)

    target_requires = {
        k: v for k, v in (
            ('machine', target['machine']),
            ('hardware', target['hardware']),
            ('arch', target['arch']),
            ('gpu', target['gpu']),
            ('cuda', target['cuda']),
            ('sm', f"sm_{target['sm']}" if target['sm'] else ''),
            ('nodes', target['node_count']),
        )
        if v not in ('', None)
    }

    arms_in = meas['arms']
    arms_out = []
    arm_id_map = {}
    used_arm_ids = set()
    ref_arm_id = None
    for idx, arm in enumerate(arms_in):
        raw_aid = str(arm['id'])
        aid = _safe_arm_id(raw_aid, idx)
        while aid in used_arm_ids:
            aid = f'{aid[:58]}_{idx + 1}'
        used_arm_ids.add(aid)
        arm_id_map[raw_aid] = aid
        role = _arm_role(arm, idx, len(arms_in))
        if role in {'reference', 'baseline'} and ref_arm_id is None:
            ref_arm_id = aid
        entry = {
            'id': aid,
            'role': role,
            'summary': _safe_contract_text(str(arm.get('is') or arm.get('settings') or aid)[:500], aid),
        }
        if role in {'candidate', 'combined'} and ref_arm_id and ref_arm_id != aid:
            entry['from'] = ref_arm_id
        arms_out.append(entry)

    non_ref_arms = [a['id'] for a in arms_out if a['role'] not in {'reference', 'baseline', 'yardstick'}]
    default_applies = non_ref_arms[:1] or ([arms_out[0]['id']] if arms_out else [])

    metrics_out = {}
    for idx, (raw_mid, spec) in enumerate(meas['observed'].items()):
        mid = _safe_metric_id(raw_mid, idx)
        while mid in metrics_out:
            mid = f'{mid[:120]}_{idx + 1}'
        defn = spec.get('definition') if isinstance(spec.get('definition'), dict) else {}
        unit = _safe_contract_text(str(spec.get('unit') or defn.get('unit') or defn.get('reported_unit') or 'value'), 'value')
        better = _BETTER_MAP.get(str(spec.get('polarity') or 'none'), 'none')
        how = str(spec.get('quantity') or mid)
        if defn.get('timing_start') or defn.get('timing_end'):
            how = f"{how}: {defn.get('timing_start', '')} -> {defn.get('timing_end', '')}".strip(' :->')
        elif defn.get('pool'):
            how = f"{how} on {defn['pool']}"
        metrics_out[mid] = {'unit': unit, 'better': better, 'how': _safe_contract_text(how, mid)}

    if not metrics_out:
        metrics_out['primary_metric'] = {'unit': 'value', 'better': 'none', 'how': 'Measured task outcome'}

    primary = (
        'c-ttft' if 'c-ttft' in metrics_out else
        next((k for k, v in metrics_out.items() if v['better'] != 'none'), next(iter(metrics_out)))
    )

    checks_out = []
    valid_arm_set = {a['id'] for a in arms_out}
    for ob in obs:
        raw_arms = [arm_id_map.get(str(a), str(a)) for a in (ob.get('arms') or [])]
        matched_arms = [a for a in raw_arms if a in valid_arm_set]
        applies_to = matched_arms or default_applies or ['candidate']
        checks_out.append({
            'id': str(ob['id']),
            'does': _safe_contract_text(str(ob['statement']), str(ob['id'])),
            'applies_to': applies_to,
        })

    safe_obj = _safe_contract_text(obj, cid)
    stays = stays_info(document)
    acted_through = acted_through_info(document)
    withheld = withheld_verdicts(document)
    misfit = misfit_info(document)
    op = open_info(document)
    ws_resources = workspace_resources_info(document)

    covers = [_safe_contract_text(f"{p.get('node_type')} ({p.get('role')})", 'scope') for p in (changed + relied_on) if p.get('node_type')]
    if not covers:
        covers = [safe_obj[:300]]

    safe_op_notes = [
        cleaned
        for raw_n in ec['operational_notes']
        if str(raw_n or '').strip()
        for cleaned in (_safe_contract_text(raw_n, ''),)
        if cleaned
    ]
    excludes_list: list[str] = []
    for s in stays:
        s_txt = _safe_contract_text(f"Preserved boundary ({s['summary']})", '')
        if s_txt and s_txt not in excludes_list:
            excludes_list.append(s_txt)
    if not excludes_list:
        excludes_list = ['Only the scoped engine components and contract checks.']

    acceptance_rules = [safe_obj]
    for s in stays:
        s_rule = _safe_contract_text(f"Boundary invariant [stays:{s['part']}]: {s['summary']}", '')
        if s_rule and s_rule not in acceptance_rules:
            acceptance_rules.append(s_rule)
    for w in withheld:
        u_str = ','.join(w['withheld'])
        w_rule = _safe_contract_text(
            f"Withheld verdict gate [{w['id']} -> {u_str} (until_then={w['until_then']})]: "
            f"{w['rule_once_decided'] or w['statement']}",
            '',
        )
        if w_rule and w_rule not in acceptance_rules:
            acceptance_rules.append(w_rule)
    for n in op['needs']:
        nid = str(n.get('id') or 'need')
        n_rule = _safe_contract_text(
            f"Prerequisite need [{nid} ({n.get('need') or 'input'}, met={n.get('met')})]: {n.get('says') or nid}",
            '',
        )
        if n_rule and n_rule not in acceptance_rules:
            acceptance_rules.append(n_rule)

    subject_raw = (document.get('subject') or {}) if isinstance(document, dict) else {}
    has_model = isinstance(subject_raw.get('model'), dict) and bool(subject_raw['model'].get('name'))
    has_measurement = isinstance(document.get('measurement'), dict) and bool(document.get('measurement'))

    raw_ckpt = model['checkpoint'] or model['manifest'] or model['name']
    safe_file = re.sub(r'[^A-Za-z0-9._-]+', '_', raw_ckpt.rsplit('/', 1)[-1]).strip('_') or 'model.safetensors'

    workload_def = _safe_contract_text(str(meas['workload'].get('definition') or 'Run contract measurement workload.'), 'Run contract measurement workload.')
    engine_fields = {
        k: _safe_contract_text(v, '')
        for k, v in (('name', engine['name']), ('source', engine['source']), ('revision', engine['revision']))
        if v
    }
    engine_fields = {k: v for k, v in engine_fields.items() if v}
    safe_target_requires = {k: _safe_contract_text(v, str(k)) for k, v in target_requires.items()}

    provenance_notes = [_safe_contract_text(f'Derived from {FORMAT} ({cid}).', 'Derived from intent.contract/2.')]
    if engine['description_status']:
        provenance_notes.append(_safe_contract_text(f"Engine description status: {engine['description_status']}", 'Engine description status recorded.'))
    if acted_through['status']:
        provenance_notes.append(_safe_contract_text(f"Acted-through status: {acted_through['status']}", 'Acted-through status recorded.'))
    for op_note in safe_op_notes:
        note_entry = _safe_contract_text(f'Operational note: {op_note}', '')
        if note_entry and note_entry not in provenance_notes:
            provenance_notes.append(note_entry)

    exec_notes_base = 'Planned from intent.contract/2 YAML; executable downstream contract envelope.'
    if safe_op_notes:
        exec_notes = _safe_contract_text(
            f"{exec_notes_base} Operational constraints: {'; '.join(safe_op_notes)}"[:1000],
            exec_notes_base,
        )
    else:
        exec_notes = exec_notes_base

    extensions: dict = {
        'factory.intent-seam': _sanitize_extension_value({
            'format': 'factory.intent-seam/1',
            'stays': stays,
            'withheld_verdicts': withheld,
            'open': op,
            'misfit': misfit,
            'acted_through': acted_through,
            'operational_notes': safe_op_notes,
            'engine_description_status': engine['description_status'],
            'engine_description_stale': is_stale_description_status(engine['description_status']),
        }),
    }
    pinned_inputs: dict = {}
    if ws_resources:
        extensions['factory.workspace-resources'] = _sanitize_extension_value({
            'format': 'factory.workspace-resources/1',
            'resources': ws_resources,
        })
        for r in ws_resources:
            if (
                not r.get('mutable')
                and r.get('production_eligible', True) is not False
                and 'sha256' in r
                and 'size' in r
            ):
                entry_in = {
                    'media_type': r['media_type'],
                    'sha256': r['sha256'],
                    'size': r['size'],
                    'description': r['description'],
                }
                if r.get('repo_path'):
                    entry_in['repo_path'] = r['repo_path']
                pinned_inputs[r['id']] = entry_in

    subject_out: dict = {
        'engine': engine_fields or {'name': 'llama.cpp'},
    }
    if has_model:
        subject_out['model'] = {
            'name': _safe_contract_text(model['name'], 'target-model'),
            'files': [{'name': safe_file, 'size': 0, 'sha256': None}],
        }

    contract = {
        'schema': contract_v2.SCHEMA_ID,
        'contract_id': cid,
        'version': _safe_positive_int((document.get('contract') or {}).get('version'), 1),
        'title': safe_obj[:200],
        'purpose': safe_obj,
        'scope': {
            'covers': covers,
            'excludes': excludes_list,
        },
        'target': {
            'profile': target['profile'],
            'requires': safe_target_requires,
        },
        'subject': subject_out,
        'arms': arms_out,
        'acceptance': {'rules': acceptance_rules},
        'execution': {
            'by': 'lab_agent',
            'notes': exec_notes,
        },
        'provenance': {
            'notes': provenance_notes,
        },
        'extensions': extensions,
    }
    if has_measurement:
        contract['workload'] = {
            'tool': 'bench',
            'argv': [],
            'requests': [{'id': 'workload_main', 'params': {'definition': workload_def[:400]}}],
        }
        contract['measurement'] = {
            'primary': primary,
            'metrics': metrics_out,
            'protocol': {
                'repeats': 1,
                'order': 'ABBA' if len(arms_out) >= 2 else 'sequential',
                'notes': _safe_contract_text('; '.join(str(x) for x in meas['held_equal'][:3]), 'Projected from intent.contract/2 measurement.'),
            },
        }
        contract['correctness'] = {
            'equivalence': 'approximate',
            'checks': checks_out,
        }
        if ref_arm_id:
            contract['correctness']['reference'] = {'arm': ref_arm_id}
    elif arms_out:
        contract['correctness'] = {
            'equivalence': 'approximate',
            'checks': checks_out,
        }
        if ref_arm_id:
            contract['correctness']['reference'] = {'arm': ref_arm_id}
    if pinned_inputs:
        contract['inputs'] = pinned_inputs
    mem_gb = _safe_memory_gb(target.get('memory_gb'))
    if mem_gb:
        contract['limits'] = {
            'memory_bytes': max(1, int(mem_gb * 1_000_000_000)),
            'wall_clock_s': max(1, int(ec['budget']['wall_clock_s'])),
        }
    return contract


def contract_of(document):
    """The validated ``factory.contract/2`` document implied by ``intent.contract/2``."""
    return contract_v2.validate(to_contract(document))


def contract_ids(contract):
    """``{arms, built_arms, checks, metrics}`` for an explicit ``factory.contract/2`` document."""
    arms = {arm['id']: arm['role'] for arm in (contract.get('arms') or [])}
    checks = {check['id']: check['does'] for check in ((contract.get('correctness') or {}).get('checks') or [])}
    metrics = list(((contract.get('measurement') or {}).get('metrics') or {}))
    return {
        'arms': arms,
        'built_arms': [aid for aid, role in arms.items() if role != 'baseline' and role != 'reference'],
        'checks': checks,
        'metrics': metrics,
    }


def ids(document):
    """Canonical requirement identifiers extracted from ``intent.contract/2``."""
    obs = obligations_list(document)
    meas = measurement_info(document)
    arms_out = {}
    built_arms = []
    for idx, arm in enumerate(meas['arms']):
        aid = str(arm['id'])
        role = _arm_role(arm, idx, len(meas['arms']))
        arms_out[aid] = role
        if role not in {'reference', 'baseline'}:
            built_arms.append(aid)

    checks = {str(o['id']): str(o['statement']) for o in obs}
    metrics = list(meas['observed'].keys())
    all_criteria = list(dict.fromkeys([*checks.keys(), *metrics]))
    return {
        'arms': arms_out,
        'built_arms': built_arms,
        'checks': checks,
        'metrics': metrics,
        'all_criteria': all_criteria,
        'provide_ids': [str(o['id']) for o in obs if o.get('form') == 'provide'],
        'invariant_ids': [str(o['id']) for o in obs if o.get('form') == 'invariant'],
        'bound_ids': [str(o['id']) for o in obs if o.get('form') == 'bound'],
        'report_ids': [str(o['id']) for o in obs if o.get('form') == 'report'],
        'review_ids': [str(o['id']) for o in obs if o.get('judged_by') == 'review'],
        'no_code_change': is_pure_build_or_delivery_task(document),
    }


def problems(document):
    """Return every reason ``document`` is not a valid ``intent.contract/2`` TaskInput."""
    if not isinstance(document, dict):
        return ['TaskInput must be a YAML mapping (object), not ' + type(document).__name__]
    raw_legacy = document.get('format')
    if raw_legacy in LEGACY_FORMATS or (raw_legacy and document.get('schema') != FORMAT):
        return [
            f'Unsupported legacy format {raw_legacy!r}; only official schema {FORMAT!r} YAML is accepted'
        ]
    from jsonschema import Draft202012Validator
    validator = Draft202012Validator(json.loads(SCHEMA.read_text(encoding='utf-8')))
    errors = sorted(validator.iter_errors(document), key=lambda e: [str(p) for p in e.absolute_path])
    found = [('/'.join(str(p) for p in e.absolute_path) or '(top)') + ': ' + e.message for e in errors]
    if found:
        return found

    seen_obs: set[str] = set()
    for ob in obligations_list(document):
        oid = str(ob['id'])
        if oid in seen_obs:
            found.append(f'obligations/{oid}: duplicate obligation id')
        seen_obs.add(oid)

    meas = measurement_info(document)
    seen_arms: set[str] = set()
    for arm in meas['arms']:
        aid = str(arm['id'])
        if aid in seen_arms:
            found.append(f'measurement/arms/{aid}: duplicate arm id')
        seen_arms.add(aid)

    obj_kind = str(objective_info(document).get('kind') or '').strip().lower()
    has_measurement = isinstance(document.get('measurement'), dict) and bool(document.get('measurement'))
    is_source_only = obj_kind in {'change', 'deliver'} and not has_measurement

    if not is_source_only:
        if not has_measurement:
            found.append('(top): measurement is required when objective.kind is not a source-only change/deliver')
        subject = document.get('subject') if isinstance(document.get('subject'), dict) else {}
        if not isinstance(subject.get('model'), dict):
            found.append('subject: model is required when hardware measurement is requested')
        if not isinstance(subject.get('machine'), dict):
            found.append('subject: machine is required when hardware measurement is requested')
        else:
            tinfo = target_info(document)
            if tinfo['profile'] not in targets.PROFILES:
                supported = ', '.join(sorted(targets.PROFILES))
                found.append(
                    f"subject/machine: unsupported target hardware profile {tinfo['profile']!r} "
                    f"(derived from {tinfo['name']!r}); supported factory profiles are [{supported}]"
                )

    return found


def parse_text(text: str) -> dict:
    """Parse YAML text as an ``intent.contract/2`` document and validate it strictly."""
    if not isinstance(text, str) or not text.strip():
        raise ValueError('Empty TaskInput YAML')
    try:
        document = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ValueError(f'Invalid YAML syntax: {exc}') from None
    found = problems(document)
    if found:
        raise ValueError('Invalid intent.contract/2 TaskInput: ' + '; '.join(found[:20]))
    return document


def dump_yaml(document: dict) -> str:
    """Serialize an ``intent.contract/2`` dict cleanly to YAML."""
    return yaml.safe_dump(document, sort_keys=False, allow_unicode=True)


def load(path):
    """Load and validate an ``intent.contract/2`` YAML file from ``path``."""
    p = Path(path)
    if p.suffix.lower() == '.json':
        raise ValueError(
            f'Unsupported legacy JSON TaskInput {p.name}; only official {FORMAT} YAML (.yaml/.yml) is accepted'
        )
    text = p.read_text(encoding='utf-8')
    return parse_text(text)


def shipped():
    """All valid ``intent.contract/2`` YAML files under ``factory/requirements/``, keyed by ``contract.id``."""
    found = {}
    if SHIPPED.is_dir():
        paths = sorted([*SHIPPED.glob('*.yaml'), *SHIPPED.glob('*.yml')])
        for path in paths:
            doc = yaml.safe_load(path.read_text(encoding='utf-8'))
            if isinstance(doc, dict) and input_id(doc):
                doc_with_raw = dict(doc)
                found[input_id(doc_with_raw)] = doc_with_raw
    return found


def shipped_with_raw():
    """Return ``{id: (document, raw_yaml_text, filename)}`` for UI and API inspection."""
    found = {}
    if SHIPPED.is_dir():
        paths = sorted([*SHIPPED.glob('*.yaml'), *SHIPPED.glob('*.yml')])
        for path in paths:
            raw = path.read_text(encoding='utf-8')
            doc = yaml.safe_load(raw)
            cid = input_id(doc)
            if isinstance(doc, dict) and cid:
                found[cid] = (doc, raw, path.name)
    return found
