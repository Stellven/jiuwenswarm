"""Read the normalized engine benchmark dataset and its fixed report documents without following source references.

The operator configures one dataset directory (FactoryHttpService engine_bench_root / FACTORY_ENGINE_BENCH_ROOT).
Only these server-selected files are read from it:

* ``engine-bench.jsonl``: one ``engine-bench/1`` row per measurement (required; without it: ``unavailable``);
* ``engine-bench.meta.json``: optional report metadata. ``title``, ``summary``, ``headline``, ``acceptance``
  and ``method`` (a list of paragraphs) are display text; ``runs`` maps a row's ``run`` to a label; ``arms`` lists
  ``{run, arm, title, role}`` with role ``baseline``, ``candidate`` or ``control``. Matching rows carry
  ``arm_title`` and ``role``, so the viewer selects report arms from the data rather than from fixed names;
* ``README.md`` and ``strict-history.md``: plain-text report documents.
"""

import json
import os
from pathlib import Path
import stat

from jiuwenswarm.factory.redact import sanitize

SCHEMA = 'engine-bench/1'
MAX_DATASET_BYTES = 4 * 1024 * 1024
MAX_DOCUMENT_BYTES = 256 * 1024
DOCUMENTS = {'readme': 'README.md', 'method-history': 'strict-history.md'}
META_FILE = 'engine-bench.meta.json'
ROLES = frozenset(('baseline', 'candidate', 'control'))
META_TEXT = ('title', 'summary', 'headline', 'acceptance')
SOURCE_EXCERPT_FIELDS = frozenset((
    'arm', 'request', 'state', 'repeat', 'n_predict', 'prompt_tokens', 'generated_tokens',
    'client_ttft_ms', 'request_total_ms', 'prompt_ms', 'prompt_tokens_per_second',
    'decode_tokens_per_second', 'output_sha256',
))
REPORT_FIELDS = frozenset((
    'schema', 'id', 'date', 'run', 'comparison_group', 'arm', 'kind', 'label', 'error',
    'engine', 'pack', 'settings', 'request', 'metrics', 'memory', 'quiet', 'source', 'sources',
    'launch_verdict', 'corrected_verdict', 'attempt_id', 'test', 'n', 'acc', 'reference_acc', 'delta', 'interval', 'margin', 'verdict',
))


def _reject_constant(value):
    raise ValueError(f'Invalid JSON constant {value}')


def _read_fixed_file(directory: Path | None, filename: str, limit: int):
    """Only use server-selected filenames. Refuse symlinks and nonregular files. No directory: nothing to read."""
    if directory is None:
        return None
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    *parents, leaf = filename.split('/')
    try:
        directory_fd = os.open(directory, flags)
    except FileNotFoundError:
        return None
    try:
        for parent in parents:
            child_fd = os.open(parent, flags, dir_fd=directory_fd)
            os.close(directory_fd)
            directory_fd = child_fd
        data_fd = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
    except FileNotFoundError:
        return None
    finally:
        os.close(directory_fd)
    with os.fdopen(data_fd, 'rb') as resource:
        if not stat.S_ISREG(os.fstat(resource.fileno()).st_mode):
            raise ValueError('Benchmark resource must be a regular file')
        data = resource.read(limit + 1)
    if len(data) > limit:
        raise ValueError('Benchmark resource exceeds the size limit')
    return data.decode('utf-8')


def read_engine_bench_document(directory: Path | None, document: str):
    data = _read_fixed_file(directory, DOCUMENTS[document], MAX_DOCUMENT_BYTES)
    return sanitize(data) if data is not None else None


def _text(value, limit=2000):
    return value.strip()[:limit] if isinstance(value, str) and value.strip() else None


def _report_meta(directory):
    """Display metadata for the report; malformed entries are dropped, never trusted as paths."""
    data = _read_fixed_file(directory, META_FILE, MAX_DOCUMENT_BYTES)
    if data is None:
        return None
    value = json.loads(data, parse_constant=_reject_constant)
    if not isinstance(value, dict):
        raise ValueError('Benchmark metadata must be an object')
    meta = {key: text for key in META_TEXT if (text := _text(value.get(key)))}
    method = value.get('method')
    if isinstance(method, list):
        meta['method'] = [text for text in map(_text, method) if text][:20]
    runs = value.get('runs')
    if isinstance(runs, dict):
        meta['runs'] = {key: text for key, label in runs.items() if isinstance(key, str) and (text := _text(label, 200))}
    arms = []
    for arm in value.get('arms') if isinstance(value.get('arms'), list) else []:
        if (isinstance(arm, dict) and isinstance(arm.get('arm'), str) and arm['arm']
                and isinstance(arm.get('run'), str) and arm.get('role') in ROLES):
            arms.append(dict(run=arm['run'], arm=arm['arm'], role=arm['role'], title=_text(arm.get('title'), 200)))
    if arms:
        meta['arms'] = arms
    return meta


def read_engine_bench(directory: Path | None):
    """The caller supplies the trusted, configured directory (None: unavailable). The request supplies no path."""
    data = _read_fixed_file(directory, 'engine-bench.jsonl', MAX_DATASET_BYTES)
    if data is None:
        return {'schema': SCHEMA, 'status': 'unavailable', 'rows': []}

    rows = []
    ids = set()
    for line in data.splitlines():
        if not line.strip():
            continue
        row = json.loads(line, parse_constant=_reject_constant)
        if (not isinstance(row, dict) or row.get('schema') != SCHEMA
                or row.get('kind') not in {'performance', 'load', 'accuracy'}
                or not isinstance(row.get('id'), str) or not row['id'] or row['id'] in ids
                or not isinstance(row.get('source'), dict)
                or not isinstance(row['source'].get('path'), str)):
            raise ValueError('Benchmark dataset contains an invalid row')
        ids.add(row['id'])
        report = {key: value for key, value in row.items() if key in REPORT_FIELDS}
        raw = row.get('raw')
        server = raw.get('server') if isinstance(raw, dict) else None
        if row['kind'] == 'performance' and isinstance(raw, dict):
            excerpt = {key: value for key, value in raw.items() if key in SOURCE_EXCERPT_FIELDS
                       and isinstance(value, (str, int, float))}
            if excerpt:
                report['source_excerpt'] = excerpt
        if (isinstance(report.get('pack'), dict) and isinstance(server, dict)
                and isinstance(server.get('census'), dict)):
            report['pack'].setdefault('census', server['census'])
        rows.append(report)
    # Validate JSON compatibility before the response is serialized (e.g. a 1e999 value).
    json.dumps(rows, allow_nan=False)
    result = {'schema': SCHEMA, 'status': 'ready', 'rows': rows}
    meta = _report_meta(directory)
    if meta is not None:
        roles = {(arm['run'], arm['arm']): arm for arm in meta.get('arms', [])}
        for row in rows:
            if (arm := roles.get((row.get('run'), row.get('arm')))) is not None:
                row['role'] = arm['role']
                if arm['title']:
                    row['arm_title'] = arm['title']
        result['report'] = meta
    return sanitize(result)
