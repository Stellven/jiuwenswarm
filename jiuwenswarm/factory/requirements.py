"""Official TaskInput loader and canonical extractor (``schema: intent.contract/2`` YAML).

``intent.contract/2`` YAML is the sole accepted TaskInput format for the TaskGraph Planner.
Legacy custom formats (``factory.task-input/1`` / ``factory.requirements/1`` JSON) are
explicitly rejected. All field normalization and ``factory.contract/2`` projection live here
so planner modules share a single source of truth.
"""
from __future__ import annotations

from decimal import Decimal
from functools import wraps
import hashlib
import json
import math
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
MAX_DELIVERIES = 4096
_CONTRACT_TOP_KEYS = frozenset({'schema', 'contract', 'objective', 'subject', 'obligations', 'measurement', 'basis'})
_DELIVERY_KEYS = frozenset({'min_deliveries', 'max_deliveries', 'mode', 'distinct'})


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


def _is_source_only(document):
    return objective_info(document).get('kind') in ('change', 'deliver') and not document.get('measurement')


def _has_deferred_build_delivery(document) -> bool:
    """Recognize a source handoff with build and evaluation work deferred beyond it."""
    if not isinstance(document, dict) or document.get('schema') != FORMAT:
        return False
    obligations = obligations_list(document)
    withheld = {item['id']: item['until_then'] for item in withheld_verdicts(document)}

    def kind(obligation):
        deliverable = obligation.get('deliverable')
        return deliverable.get('kind') if isinstance(deliverable, dict) else None

    build_or_evaluation = [
        str(ob.get('id') or '') for ob in obligations
        if kind(ob) in {'build', 'container', 'evidence'} or ob.get('judged_by') == 'measurement'
    ]
    return (
        bool(build_or_evaluation)
        and all(withheld.get(oid) == 'not judged' for oid in build_or_evaluation)
        and any(kind(ob) == 'source_change' and str(ob.get('id') or '') not in withheld for ob in obligations)
    )


def _canonical_json_bytes(value) -> bytes:
    try:
        return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode('utf-8')
    except ValueError as exc:
        if 'integer string conversion' not in str(exc):
            raise

    # Preserve JSON numeric tokens even beyond Python's int-to-string limit.
    # Do not change the process-wide limit or replace an integer with a user-constructible object.
    if type(value) is int:
        return str(Decimal(value)).encode('ascii')
    if isinstance(value, dict):
        def key_bytes(key):
            if not isinstance(key, str):
                key = _canonical_json_bytes(key).decode('ascii')
            return _canonical_json_bytes(key)

        return b'{' + b','.join(
            key_bytes(key) + b':' + _canonical_json_bytes(value[key]) for key in sorted(value)
        ) + b'}'
    return b'[' + b','.join(map(_canonical_json_bytes, value)) + b']'


def _integer_safe_findings(check):
    """Keep typed diagnostics if Python cannot format an integer in a message or an inline digest."""
    @wraps(check)
    def checked(*args, **kwargs):
        try:
            return check(*args, **kwargs)
        except ValueError as exc:
            if 'integer string conversion' not in str(exc):
                raise
            return [{
                'code': 'schema_validation_error', 'field': '(top)', 'component': 'planner',
                'stage': 'contract_admission', 'expected': 'serializable contract field',
                'observed': 'oversized integer', 'reason': 'integer exceeds Python decimal conversion limit',
                'next_owner': 'intent_compiler', 'issue_ref': '#134',
            }]

    return checked


def _normalize_digest(raw) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip().lower()
    if cleaned.startswith('sha256:'):
        cleaned = cleaned[7:].strip()
    if re.fullmatch(r'[a-f0-9]{64}', cleaned):
        return cleaned
    return None


def declared_contract_digest(document) -> str | None:
    """Return an explicit SHA-256 contract digest carried inside ``document``, if any."""
    if not isinstance(document, dict):
        return None
    contract = document.get('contract') if isinstance(document.get('contract'), dict) else {}
    basis = document.get('basis') if isinstance(document.get('basis'), dict) else {}
    for candidate in (
        contract.get('digest'),
        contract.get('sha256'),
        basis.get('contract_digest'),
        document.get('contract_digest'),
    ):
        norm = _normalize_digest(candidate)
        if norm:
            return norm
    return None


def contract_digest(document, *, raw_yaml: str | bytes | None = None) -> dict:
    """Compute stable canonical and (optional) raw-YAML SHA-256 digests for an ``intent.contract/2`` artifact."""
    canonical = hashlib.sha256(_canonical_json_bytes(document)).hexdigest()
    raw_sha = None
    if raw_yaml is not None:
        raw_bytes = raw_yaml.encode('utf-8') if isinstance(raw_yaml, str) else bytes(raw_yaml)
        raw_sha = hashlib.sha256(raw_bytes).hexdigest()
    return {
        'digest': raw_sha or canonical,
        'canonical_sha256': canonical,
        'raw_sha256': raw_sha,
    }


def _raw_delivery_block(document) -> tuple[dict | None, str]:
    if not isinstance(document, dict):
        return None, 'default'
    if 'delivery' in document:
        return document.get('delivery'), 'delivery'
    obj = objective_info(document)
    if 'delivery' in obj:
        return obj.get('delivery'), 'objective.delivery'
    if not (_CONTRACT_TOP_KEYS & document.keys()) and (_DELIVERY_KEYS & document.keys()):
        return document, 'delivery'
    return None, 'default'


def _is_strict_int(value) -> bool:
    return type(value) is int


@_integer_safe_findings
def delivery_problems(document) -> list[dict]:
    """Structured typed validation findings for the optional ``delivery`` block (#115 / #133)."""
    if not isinstance(document, dict):
        return []
    raw, src_field = _raw_delivery_block(document)
    if raw is None and src_field == 'default':
        return []
    found: list[dict] = []

    def _err(field: str, expected: str, observed, reason: str) -> None:
        try:
            str(observed)
        except ValueError:
            observed = '<integer exceeds Python decimal conversion limit>'
        found.append({
            'code': 'invalid_delivery_spec',
            'field': field,
            'component': 'planner',
            'stage': 'contract_admission',
            'expected': expected,
            'observed': observed,
            'reason': reason,
            'next_owner': 'intent_compiler',
            'issue_ref': '#134',
        })

    if not isinstance(raw, dict):
        _err(src_field, 'non-empty mapping', type(raw).__name__, f'{src_field} must be a non-empty mapping')
        return found
    if not raw:
        _err(src_field, 'at least one delivery key', {}, f'{src_field} must not be empty')
        return found

    min_d = raw.get('min_deliveries')
    max_d = raw.get('max_deliveries')
    if 'min_deliveries' in raw:
        if not _is_strict_int(min_d) or not (1 <= min_d <= MAX_DELIVERIES):
            _err(f'{src_field}.min_deliveries', f'integer in 1..{MAX_DELIVERIES}', min_d,
                 f'min_deliveries must be a strict integer in 1..{MAX_DELIVERIES} (whole floats and booleans are rejected)')
    if 'max_deliveries' in raw:
        if not _is_strict_int(max_d) or not (1 <= max_d <= MAX_DELIVERIES):
            _err(f'{src_field}.max_deliveries', f'integer in 1..{MAX_DELIVERIES}', max_d,
                 f'max_deliveries must be a strict integer in 1..{MAX_DELIVERIES} (whole floats and booleans are rejected)')
    if _is_strict_int(min_d) and _is_strict_int(max_d) and min_d > max_d:
        _err(
            f'{src_field}.min_deliveries',
            f'<= max_deliveries ({max_d})',
            min_d,
            f'min_deliveries ({min_d}) cannot exceed max_deliveries ({max_d})',
        )
    if 'mode' in raw and raw.get('mode') not in {'source_only', 'built'}:
        _err(f'{src_field}.mode', "'source_only' | 'built'", raw.get('mode'),
             f"unsupported delivery mode {raw.get('mode')!r}; expected 'source_only' or 'built'")
    if 'distinct' in raw and not isinstance(raw.get('distinct'), bool):
        _err(f'{src_field}.distinct', 'boolean', raw.get('distinct'), 'delivery.distinct must be a boolean')
    return found


def delivery_info(document) -> dict:
    """Normalized delivery policy from ``delivery`` (or compatible defaults with provenance audit)."""
    raw, src_field = _raw_delivery_block(document)
    defaults_applied: list[dict] = []
    declared = isinstance(raw, dict) and bool(raw)
    block = raw if isinstance(raw, dict) else {}

    if block.get('mode') in {'source_only', 'built'}:
        mode = str(block['mode'])
        mode_source = f'{src_field}.mode'
    elif src_field == 'default' and _has_deferred_build_delivery(document):
        mode = 'source_only'
        mode_source = 'obligations.verdict.withheld'
    elif _is_source_only(document):
        mode = 'source_only'
        mode_source = 'objective.kind_without_measurement'
    else:
        mode = 'built'
        mode_source = 'default'
        defaults_applied.append({'field': 'delivery.mode', 'value': 'built', 'source': 'planner_default'})

    raw_min = block.get('min_deliveries')
    raw_max = block.get('max_deliveries')
    if _is_strict_int(raw_min) and raw_min >= 1:
        min_d = raw_min
    else:
        min_d = 1
        if declared and 'min_deliveries' not in block:
            defaults_applied.append({'field': 'delivery.min_deliveries', 'value': 1, 'source': 'planner_default'})
    if _is_strict_int(raw_max) and raw_max >= 1:
        max_d = raw_max
    else:
        max_d = min_d
        if declared and 'max_deliveries' not in block:
            defaults_applied.append({'field': 'delivery.max_deliveries', 'value': max_d, 'source': 'planner_default'})

    if isinstance(block.get('distinct'), bool):
        distinct = block['distinct']
    else:
        distinct = max_d > 1
        if declared and 'distinct' not in block:
            defaults_applied.append({'field': 'delivery.distinct', 'value': distinct, 'source': 'planner_default'})

    info = {
        'declared': declared,
        'source': src_field if declared else mode_source,
        'mode': mode,
        'source_only': mode == 'source_only',
        'min_deliveries': min_d,
        'max_deliveries': max_d,
        'distinct': distinct,
        'defaults_applied': defaults_applied,
    }
    ec = document.get('execution_constraints') if isinstance(document, dict) else None
    if declared and isinstance(ec, dict) and ec.get('dimension_shape') is not None:
        from .variant_matrix import parse_dimension_spec

        try:
            spec = parse_dimension_spec(ec['dimension_shape'])
        except (TypeError, ValueError):
            return info
        # This only relaxes the static minimum. A smaller grid cannot invalidate a static plan.
        if spec.is_auto:
            if 1 <= min_d <= MAX_DELIVERIES and max_d <= MAX_DELIVERIES:
                info['matrix_wave'] = True
        elif spec.total >= min_d:
            info['matrix_wave'] = True
    return info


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


def _normalize_model_files(raw_files) -> list[dict]:
    """Normalize real staged model/pack shard descriptors into portable ``{name, size, sha256}`` records."""
    if not isinstance(raw_files, list):
        return []
    out: list[dict] = []
    seen: set[str] = set()
    for idx, entry in enumerate(raw_files):
        if isinstance(entry, str) and entry.strip():
            base = entry.strip().replace('\\', '/').rsplit('/', 1)[-1]
            if base and base not in seen:
                seen.add(base)
                out.append({'name': base, 'size': 0, 'sha256': None})
            continue
        if not isinstance(entry, dict):
            continue
        raw_name = str(entry.get('name') or entry.get('file') or entry.get('filename') or entry.get('path') or '').strip()
        base = raw_name.replace('\\', '/').rsplit('/', 1)[-1] if raw_name else f'shard_{idx + 1}.gguf'
        base = re.sub(r'[^A-Za-z0-9._-]+', '_', base).strip('_') or f'shard_{idx + 1}.gguf'
        if base in seen:
            continue
        seen.add(base)
        raw_size = entry.get('size') if entry.get('size') is not None else entry.get('size_bytes')
        size = int(raw_size) if isinstance(raw_size, int) and not isinstance(raw_size, bool) and raw_size >= 0 else 0
        sha = _normalize_digest(entry.get('sha256') or entry.get('digest'))
        out.append({'name': base, 'size': size, 'sha256': sha})
    return out


def _normalize_pack_entry(entry: dict, idx: int) -> dict:
    pack_id = str(entry.get('pack_id') or entry.get('id') or entry.get('name') or f'pack_{idx + 1}').strip()
    recipe = str(entry.get('recipe') or entry.get('quant') or entry.get('quantization') or '').strip()
    label = str(entry.get('label') or entry.get('title') or pack_id).strip()
    arm = str(entry.get('arm') or entry.get('arm_id') or '').strip()
    role = str(entry.get('role') or '').strip().lower()
    is_ref = bool(entry.get('is_reference')) or role in {'reference', 'cross_quant_reference', 'baseline', 'stock'}
    manifest_sha = _normalize_digest(
        entry.get('manifest_sha256') or entry.get('pack_manifest_sha256') or entry.get('sha256') or entry.get('digest')
    )
    files = _normalize_model_files(entry.get('files') or entry.get('shards'))
    return {
        'id': pack_id,
        'pack_id': pack_id,
        'label': label,
        'recipe': recipe,
        'quant': recipe,
        'arm': arm,
        'role': role or ('reference' if is_ref else 'candidate'),
        'is_reference': is_ref,
        'manifest_sha256': manifest_sha,
        'files': files,
        'staged_on': str(entry.get('staged_on') or entry.get('host') or entry.get('physical_target') or '').strip(),
    }


def pack_info(document) -> dict:
    """Normalized model-pack identity, shard digests, and (for Run 3) multi-pack route list."""
    subject = (document.get('subject') or {}) if isinstance(document, dict) else {}
    model = subject.get('model') if isinstance(subject.get('model'), dict) else {}
    ckpt_raw = model.get('checkpoint')
    ckpt_dict = ckpt_raw if isinstance(ckpt_raw, dict) else {}
    pack_raw = model.get('pack')
    pack_dict = pack_raw if isinstance(pack_raw, dict) else {}
    deliv_raw, _ = _raw_delivery_block(document)
    deliv_dict = deliv_raw if isinstance(deliv_raw, dict) else {}

    pack_id = str(
        model.get('pack_id')
        or pack_dict.get('id')
        or pack_dict.get('pack_id')
        or (pack_raw if isinstance(pack_raw, str) else '')
        or ckpt_dict.get('pack_id')
        or ''
    ).strip()
    quant = str(
        model.get('quant')
        or model.get('quantization')
        or model.get('recipe')
        or pack_dict.get('quant')
        or pack_dict.get('quantization')
        or pack_dict.get('recipe')
        or ckpt_dict.get('quant')
        or ckpt_dict.get('recipe')
        or ''
    ).strip()
    manifest_sha = _normalize_digest(
        model.get('pack_manifest_sha256')
        or model.get('manifest_sha256')
        or pack_dict.get('pack_manifest_sha256')
        or pack_dict.get('manifest_sha256')
        or pack_dict.get('sha256')
        or ckpt_dict.get('pack_manifest_sha256')
        or ckpt_dict.get('manifest_sha256')
        or ckpt_dict.get('sha256')
    )
    files = _normalize_model_files(
        model.get('files')
        or model.get('shards')
        or pack_dict.get('files')
        or pack_dict.get('shards')
        or ckpt_dict.get('files')
        or ckpt_dict.get('shards')
    )

    raw_routes = (
        model.get('packs')
        or model.get('staged_packs')
        or deliv_dict.get('pack_routes')
        or deliv_dict.get('routes')
        or []
    )
    all_routes = [
        _normalize_pack_entry(item, idx)
        for idx, item in enumerate(raw_routes)
        if isinstance(item, dict)
    ]
    staged_packs = [r for r in all_routes if not r['is_reference']]
    ref_pack_raw = model.get('reference_pack') or deliv_dict.get('reference_pack')
    if isinstance(ref_pack_raw, dict):
        reference_pack = _normalize_pack_entry({**ref_pack_raw, 'is_reference': True}, 0)
    else:
        reference_pack = next((r for r in all_routes if r['is_reference']), None)

    return {
        'name': str(model.get('name') or '').strip(),
        'pack_id': pack_id,
        'quant': quant,
        'recipe': quant,
        'manifest_sha256': manifest_sha,
        'files': files,
        'staged_packs': staged_packs,
        'reference_pack': reference_pack,
    }


def model_info(document):
    """Normalized model metadata ``{name, checkpoint, manifest, format, profile, pack_id, quant, manifest_sha256, files, ...}``."""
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
    pinfo = pack_info(document)
    return {
        'name': str(model.get('name') or 'target model'),
        'description': str(model.get('description') or ''),
        'checkpoint': checkpoint,
        'manifest': manifest,
        'format': fmt,
        'profile': dict(profile),
        'pack_id': pinfo['pack_id'],
        'quant': pinfo['quant'],
        'recipe': pinfo['recipe'],
        'manifest_sha256': pinfo['manifest_sha256'],
        'files': pinfo['files'],
        'staged_packs': pinfo['staged_packs'],
        'reference_pack': pinfo['reference_pack'],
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
    sm_raw = platform.get('sm')
    hw_hint = f'{name} {hardware} {gpu} {sm_raw or ""}'.lower()

    if 'dgx-spark' in hw_hint or 'dgx spark' in hw_hint or 'gb10' in hw_hint:
        profile = 'spark-gb10'
    elif any(tok in hw_hint for tok in ('bluezone-sm89', 'bluezone', '4080', 'sm89', 'sm_89')):
        profile = 'bluezone-sm89'
    elif 'jetson' in hw_hint or 'orin' in hw_hint:
        profile = 'jetson-orin'
    elif hardware:
        profile = _slug_profile(hardware.rsplit('/', 1)[-1])
    else:
        profile = _slug_profile(name)

    if sm_raw is not None and str(sm_raw).strip():
        sm_txt = str(sm_raw).strip()
        m_sm = re.fullmatch(r'(?:sm_?)?(\d+[a-z]?)', sm_txt, re.IGNORECASE)
        sm = m_sm.group(1) if m_sm else sm_txt.removeprefix('sm_')
    elif 'gb10' in hw_hint or 'blackwell' in hw_hint or 'dgx-spark' in hw_hint:
        sm = '121'
    elif profile == 'bluezone-sm89' or any(tok in hw_hint for tok in ('bluezone', '4080', 'sm89', 'sm_89')):
        sm = '89'
    else:
        sm = ''

    raw_gpu_count = platform.get('gpu_count')
    if raw_gpu_count is None:
        raw_gpu_count = machine.get('gpu_count')
    gpu_count = raw_gpu_count if _is_strict_int(raw_gpu_count) and raw_gpu_count >= 1 else None

    memory_gb = _safe_memory_gb(machine.get('memory_gb'))
    pools = platform.get('allocatable_pools') if isinstance(platform.get('allocatable_pools'), list) else []
    if memory_gb is None and pools:
        first_pool = pools[0] if isinstance(pools[0], dict) else {}
        val = first_pool.get('value')
        if isinstance(val, (int, float)) and not isinstance(val, bool) and val > 0:
            unit = str(first_pool.get('unit') or 'GB').strip().lower()
            if unit == 'mib':
                memory_gb = round(float(val) / 1024.0, 4)
            elif unit == 'mb':
                memory_gb = round(float(val) / 1000.0, 4)
            elif unit == 'kib':
                memory_gb = round(float(val) / (1024.0 ** 2), 6)
            elif unit == 'kb':
                memory_gb = round(float(val) / 1_000_000.0, 6)
            elif unit == 'tib':
                memory_gb = round(float(val) * 1024.0, 4)
            elif unit == 'tb':
                memory_gb = round(float(val) * 1000.0, 4)
            elif unit in {'b', 'bytes'}:
                memory_gb = round(float(val) / 1_000_000_000.0, 6)
            else:
                memory_gb = float(val)

    physical_target = str(
        machine.get('physical_target')
        or machine.get('host')
        or machine.get('node')
        or machine.get('site')
        or machine.get('location')
        or ''
    ).strip()

    return {
        'profile': profile,
        'name': name,
        'machine': f'{name} GB10' if ('gb10' in gpu.lower() and 'gb10' not in name.lower()) else name,
        'physical_target': physical_target,
        'hardware': hardware,
        'environment': str(machine.get('environment') or ''),
        'arch': arch,
        'gpu': gpu,
        **({'gpu_count': gpu_count} if gpu_count is not None else {}),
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
    result = {
        'allowed_effects': allowed_effects,
        'budget': {
            'max_turns': int(max_turns) if isinstance(max_turns, (int, float)) and max_turns > 0 else DEFAULT_BUDGET['max_turns'],
            'wall_clock_s': int(wall_clock_s) if isinstance(wall_clock_s, (int, float)) and wall_clock_s > 0 else DEFAULT_BUDGET['wall_clock_s'],
        },
        'operational_notes': [str(n) for n in (ec.get('operational_notes') or [])],
    }
    if 'dimension_shape' in ec and ec['dimension_shape'] is not None:
        raw_shape = ec['dimension_shape']
        result['dimension_shape'] = dict(raw_shape) if isinstance(raw_shape, dict) else str(raw_shape).strip()
    if 'parent_winner' in ec and isinstance(ec['parent_winner'], dict):
        result['parent_winner'] = {str(k): str(v) for k, v in ec['parent_winner'].items()}
    return result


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
        'stock_report_ref': meas.get('stock_report_ref'),
        'shared_stock_policy': meas.get('shared_stock_policy') or meas.get('baseline_policy'),
        'comparison_policy': meas.get('comparison_policy'),
    }


def _normalize_report_ref(raw) -> dict | None:
    if isinstance(raw, str) and raw.strip():
        txt = raw.strip()
        if txt.lower().startswith('none'):
            return None
        return {'ref': txt}
    if isinstance(raw, dict) and raw:
        ref = str(raw.get('report_id') or raw.get('request_id') or raw.get('id') or raw.get('ref') or raw.get('run_ref') or '').strip()
        digest = _normalize_digest(raw.get('digest') or raw.get('sha256') or raw.get('report_sha256'))
        if ref or digest:
            out = {k: v for k, v in raw.items() if v not in (None, '')}
            if ref:
                out.setdefault('ref', ref)
            if digest:
                out['digest'] = digest
            return out
    return None


def _semantic_arm_role(arm: dict, idx: int, total: int) -> str:
    explicit = str(arm.get('role') or '').strip().lower()
    aid = str(arm.get('id') or '').strip().lower()
    if explicit in {'stock', 'parent', 'cross_quant_reference', 'baseline', 'reference', 'yardstick', 'candidate', 'combined'}:
        if explicit == 'baseline' and 'stock' in aid:
            return 'stock'
        return explicit
    if 'parent' in aid or 'run1' in aid:
        return 'parent'
    if 'stock' in aid:
        return 'stock'
    if 'ref' in aid or 'reference' in aid:
        return 'reference'
    if aid in {'on', 'combined'}:
        return 'combined'
    if idx == 0 and total > 1:
        return 'reference'
    return 'candidate'


def features_info(document) -> list[dict]:
    """Extract declared feature switches, preserving ``default_on: false`` and ``opt_in``/``opt_out``."""
    if not isinstance(document, dict):
        return []
    obj = objective_info(document)
    scope = document.get('scope') if isinstance(document.get('scope'), dict) else {}
    deliv_raw = _raw_delivery_block(document)[0]
    raw_features = (
        obj.get('features')
        or scope.get('features')
        or (deliv_raw.get('features') if isinstance(deliv_raw, dict) else None)
        or []
    )
    out: list[dict] = []
    for item in raw_features:
        if isinstance(item, dict) and item:
            entry = dict(item)
            for key in ('id', 'name', 'opt_in', 'opt_out', 'flag', 'description'):
                if key in entry and isinstance(entry[key], str):
                    entry[key] = entry[key].strip()
            out.append(entry)
        elif isinstance(item, str) and item.strip():
            out.append({'name': item.strip()})
    return out


def provenance_info(document) -> dict:
    """Extract follow-up parent lineage (#160), Run 3 pinned engine (#161), and stock-reuse policy (#143)."""
    if not isinstance(document, dict):
        return {
            'stock_revision': '',
            'parent': None,
            'stock_report_ref': None,
            'parent_report_ref': None,
            'shared_stock_policy': {},
            'comparison_policy': {},
            'physical_target': '',
            'features': [],
        }
    subject = document.get('subject') if isinstance(document.get('subject'), dict) else {}
    engine_raw = subject.get('engine') if isinstance(subject.get('engine'), dict) else {}
    eng = engine_info(document)
    target = target_info(document)
    meas = measurement_info(document)
    prov_raw = document.get('provenance') if isinstance(document.get('provenance'), dict) else {}
    run_inputs = document.get('run_inputs') if isinstance(document.get('run_inputs'), dict) else {}
    comp_raw = (
        document.get('comparison_policy')
        or meas.get('comparison_policy')
        or prov_raw.get('comparison_policy')
        or {}
    )
    comp_dict = comp_raw if isinstance(comp_raw, dict) else {}

    parent_raw = (
        document.get('parent')
        or prov_raw.get('parent')
        or engine_raw.get('parent')
        or run_inputs.get('parent')
    )
    parent: dict | None = None
    if isinstance(parent_raw, dict) and parent_raw:
        parent = {
            'commit': str(parent_raw.get('commit') or parent_raw.get('source_commit') or parent_raw.get('revision') or '').strip(),
            'tree': str(parent_raw.get('tree') or parent_raw.get('head_tree') or parent_raw.get('source_tree') or '').strip(),
            'source_digest': str(parent_raw.get('source_digest') or parent_raw.get('digest') or '').strip(),
            'run_id': str(parent_raw.get('run_id') or parent_raw.get('parent_run_id') or '').strip(),
            'report_ref': _normalize_report_ref(parent_raw.get('report_ref') or parent_raw.get('report_digest') or parent_raw.get('report_id')),
            'arm_id': str(parent_raw.get('arm_id') or parent_raw.get('arm') or '').strip(),
            'engine_identity': str(parent_raw.get('engine_identity') or parent_raw.get('engine_id') or '').strip(),
            'inherited_features': [str(x) for x in (parent_raw.get('inherited_features') or []) if str(x).strip()],
            'inherited_opt_outs': [str(x) for x in (parent_raw.get('inherited_opt_outs') or []) if str(x).strip()],
            'required': bool(parent_raw.get('required', True)),
        }
    elif engine_raw.get('parent_commit') or engine_raw.get('parent_tree'):
        parent = {
            'commit': str(engine_raw.get('parent_commit') or '').strip(),
            'tree': str(engine_raw.get('parent_tree') or '').strip(),
            'source_digest': str(engine_raw.get('parent_source_digest') or '').strip(),
            'run_id': str(engine_raw.get('parent_run_id') or '').strip(),
            'report_ref': _normalize_report_ref(engine_raw.get('parent_report_ref')),
            'arm_id': str(engine_raw.get('parent_arm') or '').strip(),
            'engine_identity': str(engine_raw.get('engine_identity') or '').strip(),
            'inherited_features': [str(x) for x in (engine_raw.get('inherited_features') or []) if str(x).strip()],
            'inherited_opt_outs': [str(x) for x in (engine_raw.get('inherited_opt_outs') or []) if str(x).strip()],
            'required': True,
        }

    stock_revision = str(
        engine_raw.get('stock_revision')
        or prov_raw.get('stock_revision')
        or (parent_raw.get('stock_revision') if isinstance(parent_raw, dict) else '')
        or comp_dict.get('stock_revision')
        or run_inputs.get('stock_revision')
        or ''
    ).strip()
    if not stock_revision and not parent:
        stock_revision = eng['revision']

    stock_report_ref = None
    for candidate in (
        meas.get('stock_report_ref'),
        comp_dict.get('stock_report_ref'),
        prov_raw.get('stock_report_ref'),
        run_inputs.get('stock_report_ref'),
        document.get('stock_report_ref'),
        meas.get('reference_evidence') if isinstance(meas.get('reference_evidence'), dict) else None,
    ):
        stock_report_ref = _normalize_report_ref(candidate)
        if stock_report_ref:
            break

    parent_report_ref = (parent or {}).get('report_ref')
    if parent_report_ref is None:
        for candidate in (
            comp_dict.get('parent_report_ref'),
            prov_raw.get('parent_report_ref'),
            run_inputs.get('parent_report_ref'),
        ):
            parent_report_ref = _normalize_report_ref(candidate)
            if parent_report_ref:
                break

    arms_detail: list[dict] = []
    stock_arm = ''
    parent_arm = (parent or {}).get('arm_id') or ''
    cross_quant_ref_arm = ''
    candidate_arms: list[str] = []
    for idx, arm in enumerate(meas['arms']):
        aid = str(arm.get('id') or '').strip()
        if not aid:
            continue
        sem_role = _semantic_arm_role(arm, idx, len(meas['arms']))
        contract_role = _arm_role(arm, idx, len(meas['arms']))
        entry = {
            'id': aid,
            'role': contract_role,
            'semantic_role': sem_role,
            'summary': str(arm.get('is') or arm.get('settings') or aid),
        }
        if arm.get('from'):
            entry['from'] = str(arm['from'])
        if arm.get('pack') or arm.get('pack_id'):
            entry['pack'] = str(arm.get('pack') or arm.get('pack_id'))
        arms_detail.append(entry)
        if sem_role in {'stock', 'baseline'} and not stock_arm:
            stock_arm = aid
        elif sem_role == 'parent' and not parent_arm:
            parent_arm = aid
        elif sem_role == 'cross_quant_reference' and not cross_quant_ref_arm:
            cross_quant_ref_arm = aid
        elif sem_role == 'reference' and not stock_arm and not cross_quant_ref_arm:
            stock_arm = aid
        elif sem_role in {'candidate', 'combined'}:
            candidate_arms.append(aid)

    raw_ssp = (
        meas.get('shared_stock_policy')
        or comp_dict.get('shared_stock_policy')
        or prov_raw.get('shared_stock_policy')
        or document.get('shared_stock_policy')
    )
    if isinstance(raw_ssp, dict):
        shared_stock_policy = dict(raw_ssp)
    elif isinstance(raw_ssp, str) and raw_ssp.strip():
        shared_stock_policy = {'mode': raw_ssp.strip()}
    elif stock_report_ref or stock_arm:
        shared_stock_policy = {'mode': 'reuse_compatible_or_measure_once'}
    else:
        shared_stock_policy = {}

    if shared_stock_policy:
        shared_stock_policy.setdefault('mode', 'reuse_compatible_or_measure_once')
        shared_stock_policy.setdefault('reuse_compatible', True)
        shared_stock_policy.setdefault('measure_once_on_miss', True)
        shared_stock_policy.setdefault('owner', 'lab_manager')
        if stock_arm:
            shared_stock_policy.setdefault('stock_arm', stock_arm)
        if stock_report_ref:
            shared_stock_policy.setdefault('stock_report_ref', stock_report_ref)
        if parent_arm:
            shared_stock_policy.setdefault('parent_arm', parent_arm)
        if parent_report_ref:
            shared_stock_policy.setdefault('parent_report_ref', parent_report_ref)
        if cross_quant_ref_arm:
            shared_stock_policy.setdefault('cross_quant_reference_arm', cross_quant_ref_arm)

    features = features_info(document)

    comparison_policy = {
        **{k: v for k, v in comp_dict.items() if k not in {'shared_stock_policy'}},
        'arms': arms_detail,
        'stock_arm': stock_arm or None,
        'parent_arm': parent_arm or None,
        'cross_quant_reference_arm': cross_quant_ref_arm or None,
        'candidate_arms': candidate_arms,
        'stock_report_ref': stock_report_ref,
        'parent_report_ref': parent_report_ref,
        'shared_stock_policy': shared_stock_policy,
    }
    return {
        'stock_revision': stock_revision,
        'parent': parent,
        'stock_report_ref': stock_report_ref,
        'parent_report_ref': parent_report_ref,
        'shared_stock_policy': shared_stock_policy,
        'comparison_policy': comparison_policy,
        'physical_target': target['physical_target'],
        'features': features,
    }


_UNRESOLVED_STATES = frozenset({
    'clarification', 'clarification_required', 'needs_clarification',
    'unresolved', 'ambiguous', 'blocked', 'rejected', 'conflict', 'mismatch',
})
_GROUNDING_PATH_RE = re.compile(
    r'^(?:'
    r'subject\.(?:model|machine|engine)(?:\.[a-z0-9_]+)*|'
    r'provenance\.parent(?:\.[a-z0-9_]+)*|'
    r'parent(?:\.[a-z0-9_]+)*|'
    r'model\.(?:name|id|pack|pack_id|checkpoint|quant|quantization|recipe|files|shards)|'
    r'machine\.(?:name|physical_target|host|node|site|location|hardware|profile)|'
    r'engine\.(?:name|revision|repository|source)'
    r')$',
    re.IGNORECASE,
)
_BARE_GROUNDING_KEYS = frozenset({
    'model', 'model_id', 'model_name', 'checkpoint', 'pack', 'pack_id',
    'quant', 'quantization', 'recipe', 'physical_target', 'target_machine',
    'target_hardware', 'target_profile', 'machine', 'host', 'engine_revision',
    'revision', 'parent', 'parent_commit', 'parent_source',
})
_GROUNDING_NOUN_TOKENS = frozenset({
    'model', 'checkpoint', 'pack', 'quant', 'quantization', 'recipe',
    'machine', 'target', 'physical_target', 'spark', 'host', 'revision', 'parent',
})
_GROUNDING_BINDING_QUALIFIERS = frozenset({
    'binding', 'bindings', 'selection', 'identity', 'pin', 'pinned', 'grounding',
    'choice', 'variant', 'shard', 'shards', 'digest', 'digests', 'commit',
    'revision', 'checkpoint', 'pack', 'quant', 'quantization', 'recipe',
    'physical_target', 'machine', 'hardware', 'profile', 'host', 'node', 'site',
})
_DEFERRED_EXEC_TOKENS = frozenset({
    'build', 'builds', 'building', 'evaluation', 'eval', 'measure', 'measurement',
    'measurements', 'benchmark', 'benchmarking', 'streaming', 'interface',
    'workload', 'schedule', 'scheduling', 'verdict', 'verdicts', 'threshold',
    'repeat', 'repeats', 'timeout', 'packaging', 'container', 'service',
    'metric', 'metrics', 'telemetry', 'report', 'reporting', 'smoke', 'soak',
    'policy', 'opt', 'switch', 'flag', 'budget', 'arbitration', 'eviction',
    'cap', 'quality', 'context', 'decode', 'ttft', 'latency', 'memory',
    'throughput', 'transformations', 'allowed_transformations',
})


def _is_grounding_about_ref(raw_ref: str) -> bool:
    """True iff an ``open.undecided`` ``about``/``field`` entry names an unresolved model/pack/target/revision binding.

    Deferred execution items such as ``target build``, ``Spark evaluation``, or ``interface.streaming``
    are explicitly excluded so source-only handoffs with pinned subjects are not falsely refused (#146).
    """
    cleaned = str(raw_ref or '').strip().lower()
    if not cleaned:
        return False
    if _GROUNDING_PATH_RE.fullmatch(cleaned):
        return True
    if cleaned in _BARE_GROUNDING_KEYS:
        return True
    # Dotted non-subject paths (e.g. interface.streaming, contract.allowed_transformations) are not subject grounding.
    if '.' in cleaned and ' ' not in cleaned:
        return False
    tokens = set(re.findall(r'[a-z0-9_]+', cleaned))
    if not tokens or (tokens & _DEFERRED_EXEC_TOKENS):
        return False
    nouns = tokens & _GROUNDING_NOUN_TOKENS
    if not nouns:
        return False
    # Require a binding/identity qualifier (or >=2 distinct grounding nouns like "model pack" / "physical spark host")
    qualifiers = tokens & _GROUNDING_BINDING_QUALIFIERS
    return bool(qualifiers - nouns) or len(nouns) >= 2


def _undecided_grounding_refs(item: dict) -> list[str]:
    """Return matching grounding references inside one ``open.undecided`` entry, or [] when non-grounding/resolved."""
    if not isinstance(item, dict):
        return []
    status = str(item.get('status') or '').strip().lower()
    if status in {'resolved', 'decided', 'closed', 'waived'}:
        return []
    refs: list[str] = []
    field_val = item.get('field')
    if isinstance(field_val, str) and field_val.strip():
        refs.append(field_val.strip())
    about = item.get('about')
    if isinstance(about, list):
        refs.extend(str(x).strip() for x in about if str(x).strip())
    elif isinstance(about, str) and about.strip():
        refs.append(about.strip())
    if refs:
        return [r for r in refs if _is_grounding_about_ref(r)]
    # Fallback to id only when neither about nor field is supplied
    uid = str(item.get('id') or '').strip()
    if uid:
        uid_norm = re.sub(r'^u[-_]', '', uid, flags=re.IGNORECASE).replace('-', ' ')
        if _is_grounding_about_ref(uid_norm):
            return [uid]
    return []
_MODEL_FAMILY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ('mimo', re.compile(r'\bmimo(?:[-_\s]v?\d+(?:\.\d+)?)?\b', re.IGNORECASE)),
    ('muse', re.compile(r'\bmuse(?:[-_\s]spark)?\b', re.IGNORECASE)),
    ('qwen', re.compile(r'\bqwen(?:[-_\s]?\d+(?:\.\d+)?)?\b', re.IGNORECASE)),
    ('deepseek', re.compile(r'\bdeepseek\b', re.IGNORECASE)),
    ('granite', re.compile(r'(?<![a-z0-9])granite(?:[-_\s]?\d+(?:\.\d+)?)?(?![a-z0-9])', re.IGNORECASE)),
    ('lfm', re.compile(r'(?<![a-z0-9])lfm(?:[-_\s]?\d+(?:\.\d+)?)?(?![a-z0-9])', re.IGNORECASE)),
)
_MIMO_VARIANT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ('flash', re.compile(r'\bflash(?:[-_\s]mopd)?\b', re.IGNORECASE)),
    ('pro', re.compile(r'\bmimo[-_\s]v?\d*(?:\.\d+)?[-_\s]*pro\b|\bpro\b', re.IGNORECASE)),
)
# Only pack quantizations belong here. Runtime precision (f16 KV, bf16 norms)
# is independent of the weight format, including in mixed-precision requests.
_QUANT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ('iq2_xxs', re.compile(r'\b(?:ud[-_\s]?)?iq2[-_\s]?xxs\b', re.IGNORECASE)),
    ('iq2_xs', re.compile(r'\b(?:uniform[-_\s]?)?iq2[-_\s]?xs\b', re.IGNORECASE)),
    ('mxfp4', re.compile(r'\bmxfp4\b', re.IGNORECASE)),
    ('nvfp4', re.compile(r'\bnvfp4\b', re.IGNORECASE)),
    ('bpw25', re.compile(r'\bbpw[-_\s]?2\.?5\b|\bbpw25\b', re.IGNORECASE)),
    ('down_iq3', re.compile(r'\bdown[-_\s]?iq3\b', re.IGNORECASE)),
    ('q2_k', re.compile(r'\bq2[-_\s]?k\b', re.IGNORECASE)),
    ('q4_k_m', re.compile(r'\bq4[-_\s]?k[-_\s]?m\b', re.IGNORECASE)),
)


def _detect_model_families(text: str) -> set[str]:
    if not text:
        return set()
    return {name for name, pat in _MODEL_FAMILY_PATTERNS if pat.search(text)}


def _detect_mimo_variants(text: str) -> set[str]:
    if not text or not _MODEL_FAMILY_PATTERNS[0][1].search(text):
        return set()
    found = set()
    if re.search(r'\bflash(?:[-_\s]mopd)?\b', text, re.IGNORECASE):
        found.add('flash')
    if re.search(r'\bmimo[-_\s]v?\d*(?:\.\d+)?[-_\s]*pro\b|\bmodel/mimo[-_\s\w.]*pro\b', text, re.IGNORECASE):
        found.add('pro')
    return found


def _detect_quants(text: str) -> set[str]:
    if not text:
        return set()
    return {name for name, pat in _QUANT_PATTERNS if pat.search(text)}


def grounding_problems(
    document,
    *,
    expected_digest: str | None = None,
    raw_yaml: str | bytes | None = None,
) -> list[dict]:
    """Return structured typed refusals for grounding, binding, digest, delivery, or provenance conflicts (#133/#146/#138/#160/#161)."""
    if not isinstance(document, dict):
        return [{
            'code': 'invalid_contract_document',
            'field': '(top)',
            'component': 'planner',
            'stage': 'contract_admission',
            'expected': 'intent.contract/2 mapping',
            'observed': type(document).__name__,
            'reason': 'Contract document must be a mapping.',
            'next_owner': 'intent_compiler',
            'issue_ref': '#134',
        }]

    found: list[dict] = []

    def _refuse(code: str, field: str, expected, observed, reason: str, *, next_owner: str = 'intent_compiler', issue_ref: str = '#134') -> None:
        found.append({
            'code': code,
            'field': field,
            'component': 'planner',
            'stage': 'contract_admission',
            'expected': expected,
            'observed': observed,
            'reason': reason,
            'next_owner': next_owner,
            'issue_ref': issue_ref,
        })

    # 1. Digest check (expected_digest from handoff or declared inside contract)
    digests = contract_digest(document, raw_yaml=raw_yaml)
    valid_digests = {d for d in (digests['canonical_sha256'], digests['raw_sha256']) if d}
    if expected_digest is not None:
        norm_exp = _normalize_digest(expected_digest)
        if not norm_exp or norm_exp not in valid_digests:
            _refuse(
                'digest_mismatch',
                'contract.digest',
                norm_exp or str(expected_digest),
                digests['digest'],
                f'Supplied contract digest {expected_digest!r} does not match admitted contract bytes/canonical digest {digests["digest"]!r}.',
            )
    inline_digest = declared_contract_digest(document)
    if inline_digest and expected_digest is None and raw_yaml is not None:
        # An inline digest refers to the contract without the self-referential digest field
        stripped = json.loads(json.dumps(document))
        if isinstance(stripped.get('contract'), dict):
            stripped['contract'].pop('digest', None)
            stripped['contract'].pop('sha256', None)
        stripped.pop('contract_digest', None)
        if isinstance(stripped.get('basis'), dict):
            stripped['basis'].pop('contract_digest', None)
        stripped_sha = hashlib.sha256(_canonical_json_bytes(stripped)).hexdigest()
        if inline_digest not in (valid_digests | {stripped_sha}):
            _refuse(
                'digest_mismatch',
                'contract.digest',
                inline_digest,
                digests['digest'],
                f'Inline contract.digest {inline_digest!r} disagrees with computed contract digest {digests["digest"]!r}.',
            )

    # 2. Compiler disposition / state check
    contract_meta = document.get('contract') if isinstance(document.get('contract'), dict) else {}
    for key in ('disposition', 'state'):
        val = str(contract_meta.get(key) or '').strip().lower()
        if val in _UNRESOLVED_STATES:
            _refuse(
                'unresolved_disposition',
                f'contract.{key}',
                'resolved (or admitted draft/final)',
                val,
                f'Originating contract carries unresolved disposition contract.{key}={val!r}; Intent Compiler must resolve clarification before Planner admission.',
            )

    # 3. Unresolved model/pack/target grounding in open.undecided or subject.model/machine
    op = open_info(document)
    for item in op['undecided']:
        uid = str(item.get('id') or 'undecided')
        matched_refs = _undecided_grounding_refs(item)
        if matched_refs:
            _refuse(
                'unresolved_grounding_binding',
                f'open.undecided.{uid}',
                'resolved model/pack/target/revision binding',
                matched_refs,
                f'Unresolved grounding decision {uid!r} ({matched_refs}) blocks Planner admission until resolved.',
            )

    subject = document.get('subject') if isinstance(document.get('subject'), dict) else {}
    model_raw = subject.get('model') if isinstance(subject.get('model'), dict) else {}
    ckpt_raw = model_raw.get('checkpoint')
    ckpt_dict = ckpt_raw if isinstance(ckpt_raw, dict) else {}
    for field_path, val in (
        ('subject.model.status', model_raw.get('status')),
        ('subject.model.resolution', model_raw.get('resolution')),
        ('subject.model.checkpoint.status', ckpt_dict.get('status')),
        ('subject.model.checkpoint.resolution', ckpt_dict.get('resolution')),
    ):
        low_val = str(val or '').strip().lower()
        if low_val in _UNRESOLVED_STATES:
            _refuse(
                'unresolved_model_binding',
                field_path,
                'resolved model/pack binding',
                low_val,
                f'Model grounding field {field_path} is {low_val!r}; Planner refuses unresolved model bindings.',
            )

    machine_raw = subject.get('machine') if isinstance(subject.get('machine'), dict) else {}
    for field_path, val in (
        ('subject.machine.status', machine_raw.get('status')),
        ('subject.machine.resolution', machine_raw.get('resolution')),
    ):
        low_val = str(val or '').strip().lower()
        if low_val in _UNRESOLVED_STATES:
            _refuse(
                'unresolved_target_binding',
                field_path,
                'resolved physical target binding',
                low_val,
                f'Target grounding field {field_path} is {low_val!r}; Planner refuses unresolved target bindings.',
            )

    # 4. Model family, variant (Flash vs Pro), and quantization conflict checks (#134/#146/#138)
    req_text = objective_text(document)
    model_name = str(model_raw.get('name') or '')
    model_desc = str(model_raw.get('description') or '')
    ckpt_str = str(ckpt_dict.get('value') or (ckpt_raw if isinstance(ckpt_raw, str) else ''))
    pinfo = pack_info(document)
    basis = document.get('basis') if isinstance(document.get('basis'), dict) else {}
    basis_spec = str((basis.get('target') or {}).get('spec') or '') if isinstance(basis.get('target'), dict) else ''
    is_conversion_request = bool(re.search(r'\b(?:convert|requantiz\w*|quantiz\w*\s+(?:from|to|into))\b', req_text, re.IGNORECASE))

    req_families = _detect_model_families(req_text)
    name_families = _detect_model_families(model_name)
    expected_families = req_families or name_families
    if expected_families:
        pin_fields = [
            ('subject.model.name', model_name),
            ('subject.model.description', model_desc),
            ('subject.model.checkpoint', ckpt_str),
            ('subject.model.pack', pinfo['pack_id']),
            ('subject.model.files', ' '.join(f['name'] for f in pinfo['files'])),
        ]
        model_positively_grounded = bool(
            (_detect_model_families(model_name) | _detect_model_families(ckpt_str) | _detect_model_families(pinfo['pack_id']))
            & expected_families
        )
        if not model_positively_grounded:
            pin_fields.append(('basis.target.spec', basis_spec))
        for field_path, field_val in pin_fields:
            obs_fams = _detect_model_families(field_val)
            if obs_fams and not (obs_fams & expected_families):
                _refuse(
                    'model_binding_conflict',
                    field_path,
                    sorted(expected_families),
                    sorted(obs_fams),
                    f'Explicit request/model targets {sorted(expected_families)} but {field_path} pins conflicting model family {sorted(obs_fams)} ({field_val!r}).',
                )

    req_mimo_vars = _detect_mimo_variants(req_text)
    name_mimo_vars = _detect_mimo_variants(model_name)
    expected_mimo_vars = req_mimo_vars or name_mimo_vars
    if expected_mimo_vars:
        for field_path, field_val in (
            ('subject.model.name', model_name),
            ('subject.model.description', model_desc),
            ('subject.model.checkpoint', ckpt_str),
            ('subject.model.pack', pinfo['pack_id']),
            ('subject.model.files', ' '.join(f['name'] for f in pinfo['files'])),
        ):
            obs_vars = _detect_mimo_variants(field_val)
            if obs_vars and not (obs_vars & expected_mimo_vars):
                _refuse(
                    'model_binding_conflict',
                    field_path,
                    sorted(expected_mimo_vars),
                    sorted(obs_vars),
                    f'Explicit MiMo variant {sorted(expected_mimo_vars)} conflicts with {field_path} ({field_val!r} -> {sorted(obs_vars)}).',
                )

    # Quantization / pack conflict check (skip conversion requests and Run 3 multi-pack comparisons)
    if not is_conversion_request and not pinfo['staged_packs']:
        req_quants = _detect_quants(req_text)
        name_quants = _detect_quants(model_name)
        expected_quants = req_quants or name_quants
        if expected_quants:
            for field_path, field_val in (
                ('subject.model.name', model_name),
                ('subject.model.description', model_desc),
                ('subject.model.checkpoint', ckpt_str),
                ('subject.model.quant', pinfo['quant']),
                ('subject.model.pack', pinfo['pack_id']),
                ('subject.model.files', ' '.join(f['name'] for f in pinfo['files'])),
            ):
                obs_quants = _detect_quants(field_val)
                if obs_quants and not (obs_quants & expected_quants):
                    _refuse(
                        'quantization_binding_conflict',
                        field_path,
                        sorted(expected_quants),
                        sorted(obs_quants),
                        f'Explicit quantization {sorted(expected_quants)} conflicts with {field_path} ({field_val!r} -> {sorted(obs_quants)}).',
                    )

    # 5. Delivery block validation (#115 / #133)
    found.extend(delivery_problems(document))
    dinfo = delivery_info(document)
    prov = provenance_info(document)
    if dinfo['declared']:
        cand_arms = prov['comparison_policy']['candidate_arms']
        if cand_arms and len(cand_arms) > dinfo['max_deliveries']:
            _refuse(
                'delivery_cardinality_conflict',
                'measurement.arms',
                f'<= {dinfo["max_deliveries"]} candidate arm(s) matching delivery.max_deliveries',
                cand_arms,
                f'Contract declares {len(cand_arms)} candidate arms {cand_arms} but delivery.max_deliveries is {dinfo["max_deliveries"]}.',
            )
        if (cand_arms and len(cand_arms) < dinfo['min_deliveries']
                and not pinfo['staged_packs'] and not dinfo.get('matrix_wave')):
            _refuse(
                'delivery_cardinality_conflict',
                'measurement.arms',
                f'>= {dinfo["min_deliveries"]} candidate arm(s) matching delivery.min_deliveries',
                cand_arms,
                f'Contract requires at least {dinfo["min_deliveries"]} deliveries but only names {len(cand_arms)} candidate arm(s) {cand_arms}.',
            )

    # 6. Run 2 parent provenance validation (#160)
    parent = prov['parent']
    has_parent_arm = bool(prov['comparison_policy'].get('parent_arm'))
    if parent is not None or has_parent_arm:
        eng = engine_info(document)
        if parent is None or (parent.get('required', True) and not (parent.get('commit') or parent.get('tree') or parent.get('source_digest') or parent.get('engine_identity'))):
            _refuse(
                'missing_parent_binding',
                'provenance.parent',
                'pinned parent commit/tree/source_digest/engine_identity',
                parent,
                'Follow-up contract references a parent run/arm but omits the pinned parent source commit, tree, or source digest.',
            )
        elif parent:
            p_commit = parent.get('commit') or ''
            stock_rev = prov['stock_revision']
            if p_commit and stock_rev and p_commit == stock_rev and parent.get('inherited_features'):
                _refuse(
                    'contradictory_provenance_binding',
                    'provenance.parent.commit',
                    'distinct accepted Run 1 parent commit (different from stock_revision)',
                    p_commit,
                    f'Parent commit {p_commit!r} is identical to stock_revision {stock_rev!r} while declaring inherited features {parent["inherited_features"]}.',
                )
            if p_commit and eng['revision'] and eng['revision'] != p_commit and eng['revision'] != stock_rev:
                _refuse(
                    'contradictory_provenance_binding',
                    'subject.engine.revision',
                    p_commit,
                    eng['revision'],
                    f'subject.engine.revision ({eng["revision"]!r}) disagrees with pinned parent.commit ({p_commit!r}).',
                )
            stock_arm = prov['comparison_policy'].get('stock_arm') or ''
            parent_arm = prov['comparison_policy'].get('parent_arm') or ''
            cand_arms = prov['comparison_policy'].get('candidate_arms') or []
            if parent_arm and stock_arm and parent_arm == stock_arm:
                _refuse(
                    'contradictory_provenance_binding',
                    'measurement.arms',
                    'distinct stock and parent arm identities',
                    parent_arm,
                    f'Parent arm {parent_arm!r} collides with stock arm {stock_arm!r}.',
                )
            if parent_arm and parent_arm in cand_arms:
                _refuse(
                    'contradictory_provenance_binding',
                    'measurement.arms',
                    'distinct parent and candidate arm identities',
                    parent_arm,
                    f'Parent arm {parent_arm!r} collides with candidate treatment arm.',
                )

    # 7. Run 3 multi-pack route validation (#161)
    staged_packs = pinfo['staged_packs']
    if staged_packs:
        eng = engine_info(document)
        if not (eng['revision'] or (parent and (parent.get('commit') or parent.get('engine_identity')))):
            _refuse(
                'missing_required_field',
                'subject.engine.revision',
                'pinned Run 2 winning engine revision/identity',
                eng['revision'],
                'Multi-pack comparison routes require a pinned engine revision/identity shared across all routes.',
            )
        seen_pack_ids: set[str] = set()
        seen_pack_digests: set[str] = set()
        seen_pack_arms: set[str] = set()
        ref_pack = pinfo['reference_pack']
        ref_id = (ref_pack or {}).get('pack_id') or ''
        ref_digest = (ref_pack or {}).get('manifest_sha256') or ''
        for idx, pack in enumerate(staged_packs):
            pid = pack['pack_id']
            if not pid or not pack['recipe'] or not (pack['manifest_sha256'] or pack['files']):
                _refuse(
                    'missing_pack_binding',
                    f'subject.model.packs[{idx}]',
                    'pack_id, recipe/quant, and manifest_sha256 or shard files',
                    pack,
                    f'Staged pack route {pid or idx!r} is missing required recipe or shard/manifest digest binding.',
                )
            if pid in seen_pack_ids:
                _refuse(
                    'duplicate_pack_route',
                    f'subject.model.packs[{idx}].pack_id',
                    'distinct staged pack identity per route',
                    pid,
                    f'Duplicate staged pack identity {pid!r} across comparison routes.',
                )
            seen_pack_ids.add(pid)
            if pack['manifest_sha256']:
                if pack['manifest_sha256'] in seen_pack_digests:
                    _refuse(
                        'duplicate_pack_route',
                        f'subject.model.packs[{idx}].manifest_sha256',
                        'distinct staged pack manifest digest per route',
                        pack['manifest_sha256'],
                        f'Duplicate staged pack manifest digest {pack["manifest_sha256"]!r} across routes.',
                    )
                seen_pack_digests.add(pack['manifest_sha256'])
            if pack['arm']:
                if pack['arm'] in seen_pack_arms:
                    _refuse(
                        'duplicate_pack_route',
                        f'subject.model.packs[{idx}].arm',
                        'distinct arm identity per pack route',
                        pack['arm'],
                        f'Duplicate arm {pack["arm"]!r} across staged pack routes.',
                    )
                seen_pack_arms.add(pack['arm'])
            if ref_pack and ((ref_id and pid == ref_id) or (ref_digest and pack['manifest_sha256'] == ref_digest)):
                _refuse(
                    'contradictory_pack_reference',
                    f'subject.model.packs[{idx}]',
                    f'treatment pack distinct from reference pack ({ref_id})',
                    pid,
                    f'Treatment pack route {pid!r} must remain distinct from the reference pack ({ref_id!r}).',
                )
        if dinfo['declared'] and not (dinfo['min_deliveries'] <= len(staged_packs) <= dinfo['max_deliveries']):
            _refuse(
                'delivery_cardinality_conflict',
                'subject.model.packs',
                f'{dinfo["min_deliveries"]}..{dinfo["max_deliveries"]} staged pack routes',
                len(staged_packs),
                f'Contract declares {len(staged_packs)} staged treatment packs but delivery requires {dinfo["min_deliveries"]}..{dinfo["max_deliveries"]}.',
            )

    return found


grounding_problems = _integer_safe_findings(grounding_problems)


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


_EQUIV_NORMALIZE = {
    'byte_identical_output': 'byte_identical_output',
    'byte_identical': 'byte_identical_output',
    'bit_exact': 'bit_exact_tokens',
    'bit_exact_tokens': 'bit_exact_tokens',
    'numeric': 'numeric',
    'distribution_exact': 'distribution_exact',
    'within_ref_spread': 'approximate',
    'approximate': 'approximate',
    'not_required': 'not_required',
}
_EQUIV_RANK = {
    'not_required': 0,
    'approximate': 1,
    'distribution_exact': 2,
    'numeric': 3,
    'bit_exact_tokens': 4,
    'byte_identical_output': 5,
}


def correctness_regimes(document, *, ref_arm_id: str | None = None) -> dict:
    """Derive single- or dual-regime correctness equivalence policy from obligations.

    Single-regime contracts keep exact backward-compatible equivalence mapping (e.g. sole
    ``bit_exact`` -> ``bit_exact_tokens``). Dual-regime contracts (e.g. lossless f16 KV
    ``bit_exact`` paired with quantized KV ``approximate`` quality) preserve every per-obligation
    regime in ``regimes`` and ``equivalence_by_obligation`` with ``mixed_regimes: True`` and set
    the contract-wide ``equivalence`` floor to the shared bound so quantized arms are not falsely
    forced into ``bit_exact_tokens``.
    """
    obs = obligations_list(document)
    source_only = _is_source_only(document)
    has_ref = bool(ref_arm_id)
    if ref_arm_id is None and isinstance(document, dict):
        arms_in = measurement_info(document)['arms']
        has_ref = any(
            _arm_role(arm, idx, len(arms_in)) in {'reference', 'baseline'}
            for idx, arm in enumerate(arms_in)
        )

    output_level_count = sum(
        1 for ob in obs
        if isinstance(ob.get('from'), dict) and ob['from'].get('origin') == 'output_level'
    )
    regimes: list[dict] = []
    equivalence_by_obligation: dict[str, str] = {}
    distinct_levels: set[str] = set()
    for ob in obs:
        origin = ob.get('from') if isinstance(ob.get('from'), dict) else {}
        raw_level = str(ob.get('level') or '').strip().lower()
        is_output_level = origin.get('origin') == 'output_level'
        if not raw_level and not (is_output_level and output_level_count >= 2):
            continue
        oid = str(ob.get('id') or '').strip()
        norm = _EQUIV_NORMALIZE.get(raw_level, 'approximate') if raw_level else 'approximate'
        if norm in {'bit_exact_tokens', 'numeric', 'distribution_exact'} and not has_ref:
            norm = 'approximate'
        distinct_levels.add(norm)
        entry = {
            'obligation_id': oid,
            'raw_level': raw_level or 'approximate',
            'equivalence': norm,
            'arms': [str(a) for a in (ob.get('arms') or []) if str(a).strip()],
            'statement': str(ob.get('statement') or '').strip(),
        }
        if origin.get('origin'):
            entry['origin'] = str(origin['origin'])
        if origin.get('requirement'):
            entry['requirement'] = str(origin['requirement'])
        regimes.append(entry)
        if oid:
            equivalence_by_obligation[oid] = norm

    if source_only:
        equivalence = 'not_required'
        strictest = 'not_required'
        mixed_regimes = False
    elif not distinct_levels:
        equivalence = 'approximate'
        strictest = 'approximate'
        mixed_regimes = False
    elif len(distinct_levels) == 1:
        sole = next(iter(distinct_levels))
        equivalence = sole
        strictest = sole
        mixed_regimes = False
    else:
        mixed_regimes = True
        equivalence = min(distinct_levels, key=lambda lv: _EQUIV_RANK.get(lv, 1))
        strictest = max(distinct_levels, key=lambda lv: _EQUIV_RANK.get(lv, 1))

    return {
        'equivalence': equivalence,
        'strictest_equivalence': strictest,
        'mixed_regimes': mixed_regimes,
        'regimes': regimes,
        'equivalence_by_obligation': equivalence_by_obligation,
    }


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
    dinfo = delivery_info(document)
    pinfo = pack_info(document)
    prov = provenance_info(document)
    digests = contract_digest(document)
    return {
        'id': input_id(document) or '',
        'schema': str(document.get('schema') or FORMAT),
        'contract_digest': digests['digest'],
        'objective': objective_text(document),
        'engine': engine,
        'model': model,
        'model_pack': pinfo,
        'target': target,
        'delivery': dinfo,
        'provenance': prov,
        'features': prov['features'],
        'correctness_regimes': correctness_regimes(document),
        'constraints': {
            'allowed_effects': ec['allowed_effects'],
            'budget': ec['budget'],
            **({'dimension_shape': ec['dimension_shape']} if 'dimension_shape' in ec else {}),
            **({'parent_winner': ec['parent_winner']} if 'parent_winner' in ec else {}),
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
    explicit = str(arm.get('role') or '').strip().lower()
    if explicit in {'baseline', 'reference', 'yardstick', 'candidate', 'combined'}:
        return explicit
    if explicit == 'stock':
        return 'baseline'
    if explicit in {'parent', 'cross_quant_reference'}:
        return 'reference'
    aid = str(arm.get('id') or '').lower()
    if aid in {'reference', 'ref'} or 'parent' in aid or 'run1' in aid:
        return 'reference'
    if aid in {'baseline', 'stock'} or 'stock' in aid:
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
            ('physical_target', target['physical_target']),
            ('hardware', target['hardware']),
            ('arch', target['arch']),
            ('gpu', target['gpu']),
            ('gpu_count', target.get('gpu_count')),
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
        explicit_from = str(arm.get('from') or '').strip()
        if explicit_from:
            mapped_from = arm_id_map.get(explicit_from, _safe_arm_id(explicit_from, idx))
            if mapped_from != aid:
                entry['from'] = mapped_from
        elif role in {'candidate', 'combined'} and ref_arm_id and ref_arm_id != aid:
            entry['from'] = ref_arm_id
        arms_out.append(entry)
    valid_arm_ids = {a['id'] for a in arms_out}
    for entry in arms_out:
        if 'from' in entry and entry['from'] not in valid_arm_ids:
            if ref_arm_id and ref_arm_id != entry['id']:
                entry['from'] = ref_arm_id
            else:
                entry.pop('from', None)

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
        applies_to = matched_arms or default_applies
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
    source_only = _is_source_only(document)
    dinfo = delivery_info(document)
    pinfo = pack_info(document)
    prov_meta = provenance_info(document)
    digests = contract_digest(document)

    raw_ckpt = model['checkpoint'] or model['manifest'] or model['name']
    safe_file = re.sub(r'[^A-Za-z0-9._-]+', '_', raw_ckpt.rsplit('/', 1)[-1]).strip('_') or 'model.safetensors'

    # Derive correctness equivalence floor and per-obligation regimes from obligations
    eq_info = correctness_regimes(document, ref_arm_id=ref_arm_id or '')
    equivalence = eq_info['equivalence']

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
    if dinfo['declared']:
        provenance_notes.append(_safe_contract_text(
            f"Delivery policy: mode={dinfo['mode']}, deliveries={dinfo['min_deliveries']}..{dinfo['max_deliveries']}, distinct={dinfo['distinct']}",
            'Delivery policy recorded.',
        ))
    if prov_meta['stock_report_ref']:
        provenance_notes.append(_safe_contract_text(
            f"Proposed stock report reference: {prov_meta['stock_report_ref'].get('ref') or prov_meta['stock_report_ref'].get('digest')}",
            'Proposed stock report reference recorded.',
        ))
    if prov_meta['parent'] and prov_meta['parent'].get('commit'):
        provenance_notes.append(_safe_contract_text(
            f"Parent source commit: {prov_meta['parent']['commit']}",
            'Parent source provenance recorded.',
        ))
    if eq_info['mixed_regimes']:
        regime_summary = ', '.join(
            f"{oid}={lvl}" for oid, lvl in eq_info['equivalence_by_obligation'].items()
        )
        provenance_notes.append(_safe_contract_text(
            f"Mixed correctness regimes (floor={equivalence}, strictest={eq_info['strictest_equivalence']}): {regime_summary}",
            'Mixed correctness regimes recorded.',
        ))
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
            'contract_digest': digests['digest'],
            'stays': stays,
            'withheld_verdicts': withheld,
            'open': op,
            'misfit': misfit,
            'acted_through': acted_through,
            'operational_notes': safe_op_notes,
            'engine_description_status': engine['description_status'],
            'engine_description_stale': is_stale_description_status(engine['description_status']),
            'delivery': dinfo,
            'model_pack': pinfo,
            'provenance': prov_meta,
            'correctness_regimes': eq_info,
            **({'dimension_shape': ec['dimension_shape']} if 'dimension_shape' in ec else {}),
            **({'parent_winner': ec['parent_winner']} if 'parent_winner' in ec else {}),
            'defaults_applied': dinfo['defaults_applied'],
        }),
        'factory.delivery': _sanitize_extension_value({
            'format': 'factory.delivery/1',
            'mode': dinfo['mode'],
            'source_only': dinfo['source_only'],
            'min_deliveries': dinfo['min_deliveries'],
            'max_deliveries': dinfo['max_deliveries'],
            'distinct': dinfo['distinct'],
            'declared': dinfo['declared'],
            'model_pack': pinfo,
            'features': prov_meta['features'],
        }),
        'factory.comparison-policy': _sanitize_extension_value({
            'format': 'factory.comparison-policy/1',
            'stock_revision': prov_meta['stock_revision'],
            'parent': prov_meta['parent'],
            'stock_report_ref': prov_meta['stock_report_ref'],
            'parent_report_ref': prov_meta['parent_report_ref'],
            'shared_stock_policy': prov_meta['shared_stock_policy'],
            'comparison_policy': prov_meta['comparison_policy'],
        }),
    }
    if eq_info['mixed_regimes']:
        extensions['factory.correctness-regimes'] = _sanitize_extension_value({
            'format': 'factory.correctness-regimes/1',
            **eq_info,
        })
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
        model_files = pinfo['files'] or [{'name': safe_file, 'size': 0, 'sha256': None}]
        model_out: dict = {
            'name': _safe_contract_text(model['name'], 'target-model'),
            'files': model_files,
        }
        if pinfo['files'] and all(f.get('sha256') for f in pinfo['files']):
            model_out['digest_status'] = 'verified'
        elif pinfo['manifest_sha256']:
            model_out['digest_status'] = f"manifest:{pinfo['manifest_sha256'][:16]}"
        subject_out['model'] = model_out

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
        'correctness': {
            'equivalence': equivalence,
            'checks': checks_out,
        },
        'acceptance': {'rules': acceptance_rules},
        'execution': {
            'by': 'lab_agent',
            'notes': exec_notes,
        },
        'provenance': {
            'derived_from': [{
                'contract_id': cid,
                'sha256': digests['digest'],
                'how': 'Projected from intent.contract/2 by Planner.',
            }],
            'notes': provenance_notes,
        },
        'extensions': extensions,
    }
    if source_only:
        contract['scope']['source_only'] = True
    else:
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
    try:
        errors = sorted(validator.iter_errors(document), key=lambda e: [str(p) for p in e.absolute_path])
    except ValueError as exc:
        # jsonschema may format an oversized integer while reporting a type/oneOf error.
        if 'integer string conversion' not in str(exc):
            raise
        return ['(top): integer exceeds Python decimal conversion limit']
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

    for dprob in delivery_problems(document):
        found.append(f"{dprob['field']}: {dprob['reason']}")

    ec = document.get('execution_constraints')
    if isinstance(ec, dict) and 'dimension_shape' in ec and ec['dimension_shape'] is not None:
        from .variant_matrix import parse_dimension_spec

        try:
            parse_dimension_spec(ec['dimension_shape'])
        except (TypeError, ValueError) as exc:
            found.append(f'execution_constraints/dimension_shape: {exc}')

    if not _is_source_only(document):
        if not document.get('measurement'):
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
