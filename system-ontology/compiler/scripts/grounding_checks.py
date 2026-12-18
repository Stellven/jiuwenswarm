"""Shared grounding, pack, provenance, delivery, and arm-role checks for `intent.contract/2`.

Imported by both ``assemble_core.py`` and ``check_core.py``; imports nothing from
``ground_core.py`` or ``assemble_core.py``.
"""
from __future__ import annotations

import functools
import hashlib
import math
import re
import threading

import yaml

_YAML_LOADER = getattr(yaml, 'CSafeLoader', yaml.SafeLoader)
_SHA256_RE = re.compile(r'^[0-9a-f]{64}$')
_DIGITS_RE = re.compile(r'[0-9]+')
_SHARD_PROP_RE = re.compile(r'shard_(\d+)_(name|bytes|size|sha256)')
_U_ID_RE = re.compile(r'\bU-[a-z0-9-]+\b')
_YAML_CACHE_LOCK = threading.Lock()
_YAML_CACHE: dict[tuple[str, str], object] = {}


@functools.lru_cache(maxsize=256)
def _req_id_re(rid: str) -> re.Pattern[str]:
    return re.compile(r'(?<![\w-])' + re.escape(rid) + r'(?![\w-])')


@functools.lru_cache(maxsize=32)
def _compiled_taut_patterns(pats: tuple[str, ...]) -> tuple[re.Pattern[str], ...]:
    return tuple(re.compile(pat, re.I) for pat in pats)


def _load_yaml_cached(path):
    raw = path.read_bytes()
    key = (str(path), hashlib.sha256(raw).hexdigest())
    with _YAML_CACHE_LOCK:
        cached = _YAML_CACHE.get(key)
        if cached is not None:
            return cached
    loaded = yaml.load(raw.decode('utf-8'), Loader=_YAML_LOADER)
    with _YAML_CACHE_LOCK:
        if len(_YAML_CACHE) >= 128:
            _YAML_CACHE.clear()
        _YAML_CACHE[key] = loaded
    return loaded
ARM_ROLES = frozenset({'stock', 'candidate', 'parent', 'cross_quant_reference'})
REF_ARM_ROLES = frozenset({'stock', 'parent', 'cross_quant_reference'})
_SEMANTIC_EXPLICIT_ROLES = frozenset({
    'stock', 'parent', 'cross_quant_reference', 'baseline', 'reference', 'yardstick', 'candidate', 'combined',
})
_UNRESOLVED_STATES = frozenset({
    'clarification',
    'clarification_required',
    'needs_clarification',
    'unresolved',
    'ambiguous',
    'blocked',
    'rejected',
    'conflict',
    'mismatch',
})
_GROUNDING_ABOUT_RE = re.compile(
    r'^(?:subject\.(?:model|machine|engine\.revision|pack)|given\.(?:model|hardware)|contract\.(?:model|machine))'
)
SHARD_NAME_PATH_RE = re.compile(r'^/subject/model/(?:(?:packs/\d+|reference_pack)/)?files/\d+/name$')
FEATURE_OPT_PATH_RE = re.compile(
    r'^/objective/features/\d+/(?:opt_in|opt_out|flag)$|^/provenance/parent/inherited_opt_outs/\d+$'
)
MAX_DELIVERIES = 4096
RELATION_BASIS = {
    'at_most': 'absolute',
    'at_least': 'absolute',
    'holds': 'absolute',
    'no_worse_than_ref': 'relative_to_ref',
    'below_ref': 'relative_to_ref',
    'above_ref': 'relative_to_ref',
}
_DIM_AUTO_RE = re.compile(r'^\s*auto\s*$', re.IGNORECASE)
_DIM_X_RE = re.compile(r'^\s*[1-9][0-9]*(?:\s*[xX' '\u00d7' r']\s*[1-9][0-9]*)+\s*$')
_DIM_SPACE_RE = re.compile(r'^\s*[1-9][0-9]*(?:\s+[1-9][0-9]*)+\s*$')
DIMENSION_SHAPE_RE = re.compile(
    r'^\s*(?:[Aa][Uu][Tt][Oo]|[1-9][0-9]*(?:\s*[xX' '\u00d7' r']\s*[1-9][0-9]*)+|[1-9][0-9]*(?:\s+[1-9][0-9]*)+)\s*$'
)
_DIM_AXIS_MAP = {'c': 'C', 'compute': 'C', 'd': 'D', 'data': 'D', 'r': 'R', 'runtime': 'R'}
_DIM_AXIS_NAME_RE = re.compile(r'^[A-Za-z][A-Za-z0-9_.-]{0,63}$')


def _axis_repr(value):
    try:
        return repr(value)
    except ValueError:
        return '<integer exceeds Python decimal conversion limit>'


def dimension_shape_error(val):
    """Validate dimension_shape as 'auto', an N-axis string ('2x8', '4x4x4', '2x4x4x2'), or an {axis: width} map (prod <= 4096)."""
    if isinstance(val, str):
        if _DIM_AUTO_RE.fullmatch(val):
            return None
        if not (_DIM_X_RE.fullmatch(val) or _DIM_SPACE_RE.fullmatch(val)):
            return f'invalid dimension_shape {val!r}; expected "auto" or positive integer axes like "4x4x4", "2x8", or "4 4 4"'
        tokens = _DIGITS_RE.findall(val)
        max_digits = len(str(MAX_DELIVERIES))
        prod = 1
        for tok in tokens:
            if len(tok) > max_digits:
                return f'dimension_shape product exceeds maximum {MAX_DELIVERIES}'
            width = int(tok)
            if width > MAX_DELIVERIES or prod * width > MAX_DELIVERIES:
                return f'dimension_shape product exceeds maximum {MAX_DELIVERIES}'
            prod *= width
        return None
    if isinstance(val, dict):
        if not val:
            return 'dimension_shape object must specify at least 1 axis'
        seen_lower = set()
        prod = 1
        for k, v in val.items():
            if not isinstance(k, str):
                return f'invalid dimension_shape axis {_axis_repr(k)}; expected a non-empty axis identifier'
            if not _DIM_AXIS_NAME_RE.fullmatch(k):
                return f'invalid dimension_shape axis {_axis_repr(k)}'
            axis = _DIM_AXIS_MAP.get(k.lower(), k)
            if axis.lower() in seen_lower:
                return f'duplicate dimension_shape axis {axis} ({k!r})'
            seen_lower.add(axis.lower())
            if type(v) is not int or v < 1:
                return f'dimension_shape[{k!r}] must be an integer >= 1, got {_axis_repr(v)}'
            if v > MAX_DELIVERIES or prod * v > MAX_DELIVERIES:
                return f'dimension_shape product exceeds maximum {MAX_DELIVERIES}'
            prod *= v
        return None
    return f'dimension_shape must be "auto", an N-axis string, or an object, got {type(val).__name__}'


def _matrix_covers_minimum(contract, minimum):
    """A candidate arm can generate an entire N-axis or 'auto' wave at dispatch."""
    ec = contract.get('execution_constraints')
    shape = ec.get('dimension_shape') if isinstance(ec, dict) else None
    if shape is None or dimension_shape_error(shape):
        return False
    if isinstance(shape, str) and _DIM_AUTO_RE.fullmatch(shape):
        return type(minimum) is int and 1 <= minimum <= MAX_DELIVERIES
    try:
        widths = shape.values() if isinstance(shape, dict) else map(int, _DIGITS_RE.findall(shape))
        return math.prod(widths) >= minimum
    except ValueError:
        # An axis may exceed Python's decimal conversion limit.
        return False


def parent_winner_error(val):
    """Validate parent_winner as a mapping of non-empty strings to non-empty strings."""
    if not isinstance(val, dict):
        return f'parent_winner must be a JSON object, got {type(val).__name__}'
    for k, v in val.items():
        if not isinstance(k, str) or not k.strip():
            return f'parent_winner key must be a non-empty string, got {k!r}'
        if not isinstance(v, str) or not v.strip():
            return f'parent_winner[{k!r}] must be a non-empty string, got {v!r}'
    return None


def expected_bound_basis(relation):
    """Single source of truth mapping a bound relation to its deterministic basis."""
    return RELATION_BASIS.get(relation)


def build_polarity_map(checks, quantities):
    """Build registered quantity polarity map from checks.yaml overlaid with ontology quantities."""
    polarity = {k: dict(v) for k, v in (checks.get('quantity_polarity') or {}).items()}
    for qname, qdoc in (quantities or {}).items():
        pe = polarity.setdefault(qname, {})
        if 'better' in qdoc:
            better = str(qdoc['better']).strip().lower()
            pe['better'] = 'lower' if better.startswith('lower') else ('higher' if better.startswith('higher') else better)
        for qk in ('measured_by_quantity', 'absolute_relation'):
            if qk in qdoc:
                pe[qk] = qdoc[qk]
        if 'absolute_relation' not in pe and 'better' in pe:
            pe['absolute_relation'] = 'at_most' if pe['better'] == 'lower' else 'at_least'
    return polarity


def baseline_arm_ids(arms):
    """Return arm IDs representing baseline/reference/stock/parent arms."""
    return {a['id'] for a in (arms or []) if a.get('role') in REF_ARM_ROLES} | {'reference', 'baseline'}


def obligation_compares_baseline(ob, kind, base_arms):
    """Return True when an obligation compares against a reference/baseline arm."""
    f = ob.get('from') or {}
    v = ob.get('verdict') or {}
    return (
        (ob.get('form') == 'bound' and (ob.get('bound') or {}).get('basis') == 'relative_to_ref')
        or f.get('item') == 'OPT-OFF'
        or (
            kind != 'characterize'
            and ob.get('judged_by') == 'comparison'
            and (
                bool(base_arms.intersection(ob.get('arms') or []))
                or 'baseline' in (str(ob.get('observe', '')) + ' ' + str(v)).lower()
            )
        )
    )


def obligation_referenced_reqs(ob, reqs_by_id):
    """Return the set of target requirement IDs referenced by an obligation."""
    f = ob.get('from') or {}
    o_reqs = ({f['requirement']} if f.get('requirement') in reqs_by_id else set()) | {
        rid for rid in (ob.get('deliverable') or {}).get('verifies', []) if rid in reqs_by_id
    }
    txt = str(ob.get('observe', '')) + ' ' + str((ob.get('bound') or {}).get('against', ''))
    o_reqs.update(rid for rid in reqs_by_id if rid in txt and _req_id_re(rid).search(txt))
    return o_reqs


def linked_uncomputed_reqs(target, polarity_map):
    """Map target requirements that require an instrument need to the uncomputed requirement ID."""
    reqs = (target.get('contract') or {}).get('requirements') or []
    reqs_by_id = {r['id']: r for r in reqs}
    uncomputed = {r['id'] for r in reqs if 'has not been computed' in str(r.get('note', '')).lower()}
    linked = {}
    for rid, r in reqs_by_id.items():
        if rid in uncomputed:
            linked[rid] = rid
        elif mq := (polarity_map.get(r.get('quantity')) or {}).get('measured_by_quantity'):
            for oid_r, other_r in reqs_by_id.items():
                if other_r.get('quantity') == mq and oid_r in uncomputed:
                    linked[rid] = oid_r
    return linked


def delivery_problems(delivery):
    """Check delivery rules beyond JSON Schema Draft 2020-12 (bool/float rejection, 1..4096 bounds, min <= max)."""
    issues = []
    for key in ('min_deliveries', 'max_deliveries'):
        if key not in delivery:
            continue
        val = delivery[key]
        if isinstance(val, bool):
            issues.append((f'/delivery/{key}', 'must be an integer, got boolean'))
        elif isinstance(val, float):
            issues.append((f'/delivery/{key}', 'must be an integer, got float'))
        elif not isinstance(val, int):
            issues.append((f'/delivery/{key}', f'must be an integer in 1..{MAX_DELIVERIES}'))
        elif not (1 <= val <= MAX_DELIVERIES):
            issues.append((f'/delivery/{key}', f'must be between 1 and {MAX_DELIVERIES}, got {val}'))
    min_d, max_d = delivery.get('min_deliveries'), delivery.get('max_deliveries')
    if (
        type(min_d) is int
        and type(max_d) is int
        and min_d > max_d
    ):
        issues.append(('/delivery', f'min_deliveries ({min_d}) must be <= max_deliveries ({max_d})'))
    return issues


def rev_matches(rev_a, rev_b):
    if not rev_a or not rev_b:
        return False
    a = str(rev_a).strip().lower()
    b = str(rev_b).strip().lower()
    return len(a) >= 7 and len(b) >= 7 and (a.startswith(b) or b.startswith(a))


def norm_sha256(raw):
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip().lower()
    if cleaned.startswith('sha256:'):
        cleaned = cleaned[7:].strip()
    return cleaned if _SHA256_RE.fullmatch(cleaned) else None


def norm_pack_files(raw_files, path_prefix='/subject/model/files'):
    if raw_files is None:
        return [], []
    if not isinstance(raw_files, list):
        return [], [(path_prefix, 'files must be a list')]
    out = []
    errs = []
    seen = set()
    for i, entry in enumerate(raw_files):
        ep = f'{path_prefix}/{i}'
        if not isinstance(entry, dict):
            errs.append((ep, 'file entry must be a mapping'))
            continue
        name = str(entry.get('name') or entry.get('file') or entry.get('filename') or '').strip()
        if not name or '/' in name or '\\' in name or '..' in name.split('/'):
            errs.append((f'{ep}/name', f'invalid shard basename {name!r}'))
            continue
        if name in seen:
            errs.append((f'{ep}/name', f'duplicate shard basename {name!r}'))
            continue
        seen.add(name)
        sha = norm_sha256(entry.get('sha256') or entry.get('digest'))
        if not sha:
            errs.append((f'{ep}/sha256', f'shard {name!r} requires valid 64-hex sha256'))
            continue
        rec = {'name': name, 'sha256': sha}
        raw_size = entry.get('size') if entry.get('size') is not None else entry.get('size_bytes')
        if raw_size is not None:
            if isinstance(raw_size, bool) or not isinstance(raw_size, int) or raw_size < 0:
                errs.append((f'{ep}/size', f'shard {name!r} size must be non-negative int'))
                continue
            rec['size'] = raw_size
        out.append(rec)
    return out, errs


def norm_pack_descriptor(entry, idx=0, *, is_ref=False, path_prefix='/subject/model/packs'):
    ep = path_prefix if is_ref else f'{path_prefix}/{idx}'
    if not isinstance(entry, dict):
        return None, [(ep, 'pack descriptor must be a mapping')]
    errs = []
    pid = str(entry.get('pack_id') or entry.get('id') or '').strip()
    if not pid:
        errs.append((f'{ep}/pack_id', 'pack descriptor requires pack_id'))
    out = {'pack_id': pid} if pid else {}
    for key in ('id', 'label', 'recipe', 'quant', 'arm', 'staged_on', 'physical_target'):
        val = entry.get(key)
        if val is not None and str(val).strip():
            out[key] = str(val).strip()
    if 'quant' in out and 'recipe' not in out:
        out['recipe'] = out['quant']
    role = str(entry.get('role') or '').strip()
    if role:
        out['role'] = role
    if is_ref or entry.get('is_reference') is True:
        out['is_reference'] = bool(entry.get('is_reference', is_ref))
    raw_sha = entry.get('manifest_sha256') or entry.get('pack_manifest_sha256') or entry.get('sha256')
    if raw_sha is not None:
        msha = norm_sha256(raw_sha)
        if not msha:
            errs.append((f'{ep}/manifest_sha256', f'invalid 64-hex manifest digest {raw_sha!r}'))
        else:
            key = 'pack_manifest_sha256' if 'pack_manifest_sha256' in entry and 'manifest_sha256' not in entry else 'manifest_sha256'
            out[key] = msha
    if entry.get('files') is not None:
        files, ferrs = norm_pack_files(entry['files'], f'{ep}/files')
        errs.extend(ferrs)
        if files:
            out['files'] = files
    return out, errs


def parent_revision_disagrees(revision, commit, stock_revision):
    return bool(commit and revision and revision not in (commit, stock_revision))


def policy_report_ref(report):
    if isinstance(report, str):
        return {'ref': report}
    if isinstance(report, dict):
        result = dict(report)
        ref = next((report[k] for k in ('report_id', 'request_id', 'id', 'ref', 'run_ref') if report.get(k)), None)
        digest = next((report[k] for k in ('digest', 'sha256', 'report_sha256') if report.get(k)), None)
        if ref:
            result.setdefault('ref', ref)
        if digest:
            result['digest'] = digest
        if ref or digest:
            return result
    return None


def stock_evidence_description(report):
    binding = policy_report_ref(report)
    if binding:
        identifier = binding.get('ref') or binding['digest']
        return f'Stock report {identifier} (subject to shared stock policy)'
    return None


def norm_report_ref(raw, path_prefix='/measurement/stock_report_ref'):
    if raw is None:
        return None, []
    if isinstance(raw, str):
        cleaned = raw.strip()
        if not cleaned or cleaned.lower().startswith('none'):
            return None, []
        return cleaned, []
    if not isinstance(raw, dict) or not raw:
        return None, [(path_prefix, 'report_ref must be non-empty string or mapping')]
    out = {
        k: str(raw[k]).strip()
        for k in ('report_id', 'request_id', 'id', 'ref', 'run_ref', 'arm', 'status', 'note')
        if raw.get(k) is not None and str(raw[k]).strip()
    }
    errs = []
    for dk in ('digest', 'sha256', 'report_sha256'):
        if raw.get(dk) is not None:
            digest = norm_sha256(raw[dk])
            if not digest:
                errs.append((f'{path_prefix}/{dk}', f'invalid 64-hex digest {raw[dk]!r}'))
            else:
                out[dk] = digest
    if not stock_evidence_description(out):
        errs.append((path_prefix, 'report_ref has no identifier or digest'))
    return out, errs


def norm_features(raw_features, path_prefix='/objective/features'):
    if raw_features is None:
        return [], []
    if not isinstance(raw_features, list):
        return [], [(path_prefix, 'features must be a list')]
    out = []
    errs = []
    for i, feat in enumerate(raw_features):
        fp = f'{path_prefix}/{i}'
        if isinstance(feat, str) and feat.strip():
            out.append({'name': feat.strip()})
            continue
        if not isinstance(feat, dict) or not (str(feat.get('id') or '').strip() or str(feat.get('name') or '').strip()):
            errs.append((fp, 'feature requires non-empty id or name'))
            continue
        rec = {
            k: str(feat[k]).strip()
            for k in ('id', 'name', 'opt_in', 'opt_out', 'flag', 'description')
            if feat.get(k) is not None and str(feat[k]).strip()
        }
        for bk in ('default_on', 'optional'):
            if bk in feat:
                rec[bk] = bool(feat[bk])
        out.append(rec)
    return out, errs


def norm_parent_provenance(parent_in):
    if not isinstance(parent_in, dict) or not parent_in:
        return None, []
    errs = []
    p_out = {
        k: str(parent_in[k]).strip()
        for k in ('commit', 'tree', 'run_id', 'arm_id', 'arm', 'engine_identity', 'stock_revision')
        if parent_in.get(k) is not None and str(parent_in[k]).strip()
    }
    if parent_in.get('source_digest') is not None:
        sd = norm_sha256(parent_in['source_digest'])
        if not sd:
            errs.append(('/provenance/parent/source_digest', 'invalid 64-hex source_digest'))
        else:
            p_out['source_digest'] = sd
    if parent_in.get('report_ref') is not None:
        pref, rerrs = norm_report_ref(parent_in['report_ref'], '/provenance/parent/report_ref')
        errs.extend(rerrs)
        if pref is not None:
            p_out['report_ref'] = pref
    for lk in ('inherited_features', 'inherited_opt_outs'):
        if parent_in.get(lk):
            p_out[lk] = [str(x).strip() for x in parent_in[lk] if str(x).strip()]
    if 'required' in parent_in:
        p_out['required'] = bool(parent_in['required'])
    return p_out or None, errs


def extract_onto_pack(model_obj):
    stmts = {
        str(s.get('property')): s.get('value')
        for s in (model_obj.get('statements') or [])
        if isinstance(s, dict) and s.get('property')
    }
    mp = model_obj.get('pack') if isinstance(model_obj.get('pack'), dict) else {}
    pack_id = str(mp.get('pack_id') or mp.get('id') or model_obj.get('pack_id') or stmts.get('pack_id') or '').strip()
    quant = str(mp.get('quant') or model_obj.get('quant') or stmts.get('quantization') or '').strip()
    recipe = str(mp.get('recipe') or model_obj.get('recipe') or stmts.get('recipe') or '').strip()
    msha = norm_sha256(
        mp.get('pack_manifest_sha256')
        or mp.get('manifest_sha256')
        or model_obj.get('pack_manifest_sha256')
        or stmts.get('pack_manifest_sha256')
    )
    pt = str(model_obj.get('physical_target') or stmts.get('physical_target') or '').strip()
    shards = {}
    for prop, val in stmts.items():
        match = _SHARD_PROP_RE.fullmatch(prop)
        if match:
            shards.setdefault(match.group(1), {})[match.group(2)] = val
    raw_files = mp.get('files') or model_obj.get('files') or (
        [
            {
                'name': shards[k].get('name'),
                'size': shards[k].get('bytes', shards[k].get('size')),
                'sha256': shards[k].get('sha256'),
            }
            for k in sorted(shards)
            if shards[k].get('name') and shards[k].get('sha256')
        ]
        or None
    )
    files, _ = norm_pack_files(raw_files) if raw_files else ([], [])
    out = {
        k: v
        for k, v in (
            ('pack_id', pack_id),
            ('quant', quant),
            ('recipe', recipe),
            ('pack_manifest_sha256', msha),
            ('files', files),
        )
        if v
    }
    return out, pt


def extract_grounding_facts(req, target, model_obj, hw, grd=None):
    """Extract normalized grounded facts from ground.yaml, request JSON, and ontology."""
    errs = []
    g = (grd or {}).get('grounding') if isinstance((grd or {}).get('grounding'), dict) else {}
    rg = req.get('grounding') if isinstance(req.get('grounding'), dict) else {}
    rtgt = req.get('target') if isinstance(req.get('target'), dict) else {}
    rsrc = req.get('source') if isinstance(req.get('source'), dict) else {}
    rprov = req.get('provenance') if isinstance(req.get('provenance'), dict) else {}

    onto_pack, onto_pt = extract_onto_pack(model_obj)
    pt = str(
        g.get('physical_target')
        or rg.get('physical_target')
        or rtgt.get('physical_target')
        or target.get('physical_target')
        or hw.get('physical_target')
        or onto_pt
        or ''
    ).strip()

    gm = g.get('model') if isinstance(g.get('model'), dict) else {}
    rm = rg.get('model') if isinstance(rg.get('model'), dict) else {}
    cp = (target.get('delivery') or {}).get('model_checkpoint') or {}
    cp = cp if isinstance(cp, dict) else {}
    explicit_m = {**rm, **gm}
    explicit_pid = str(explicit_m.get('pack_id') or '').strip()
    onto_pid = str(onto_pack.get('pack_id') or cp.get('pack_id') or '').strip()
    onto_matches = (not explicit_pid) or (not onto_pid) or (explicit_pid == onto_pid)

    raw_packs = g.get('packs') if 'packs' in g else (
        gm.get('packs') if 'packs' in gm else (rg.get('packs') if 'packs' in rg else rm.get('packs'))
    )
    raw_ref_pack = g.get('reference_pack') or gm.get('reference_pack') or rg.get('reference_pack') or rm.get('reference_pack')
    model = {}
    if not raw_packs:
        pid = explicit_pid or onto_pid
        if pid:
            model['pack_id'] = pid
        quant = str(
            explicit_m.get('quant')
            or explicit_m.get('quantization')
            or explicit_m.get('recipe')
            or (onto_pack.get('quant') or cp.get('quant') or '' if onto_matches else '')
        ).strip()
        if quant:
            model['quant'] = quant
        recipe = str(
            explicit_m.get('recipe')
            or (onto_pack.get('recipe') or cp.get('recipe') or '' if onto_matches else '')
        ).strip()
        if recipe:
            model['recipe'] = recipe
        raw_msha = explicit_m.get('pack_manifest_sha256') or explicit_m.get('manifest_sha256') or (
            (onto_pack.get('pack_manifest_sha256') or cp.get('pack_manifest_sha256')) if onto_matches else None
        )
        if raw_msha is not None:
            msha = norm_sha256(raw_msha)
            if not msha:
                errs.append(('/subject/model/pack_manifest_sha256', f'invalid 64-hex pack_manifest_sha256 {raw_msha!r}'))
            else:
                model['pack_manifest_sha256'] = msha
        raw_files = explicit_m.get('files') if 'files' in explicit_m else (
            (onto_pack.get('files') or cp.get('files')) if onto_matches else None
        )
        if raw_files is not None:
            files, ferrs = norm_pack_files(raw_files)
            errs.extend(ferrs)
            if files:
                model['files'] = files
    if raw_packs:
        packs = []
        for idx, entry in enumerate(raw_packs):
            pd, perrs = norm_pack_descriptor(entry, idx)
            errs.extend(perrs)
            if pd:
                packs.append(pd)
        if packs:
            model['packs'] = packs
    if raw_ref_pack:
        rpd, rperrs = norm_pack_descriptor(raw_ref_pack, is_ref=True, path_prefix='/subject/model/reference_pack')
        errs.extend(rperrs)
        if rpd:
            model['reference_pack'] = rpd

    gprov = {
        **(rg.get('provenance') if isinstance(rg.get('provenance'), dict) else {}),
        **(g.get('provenance') if isinstance(g.get('provenance'), dict) else {}),
    }
    mprov = {**rprov, **gprov}
    stock_rev = str(
        mprov.get('stock_revision') or g.get('stock_revision') or rg.get('stock_revision') or rsrc.get('stock_revision') or ''
    ).strip()
    prov = {'stock_revision': stock_rev} if stock_rev else {}
    if isinstance(mprov.get('parent'), dict) and mprov['parent']:
        p_out, perrs = norm_parent_provenance(mprov['parent'])
        errs.extend(perrs)
        if p_out:
            prov['parent'] = p_out
    if mprov.get('derived_from') is not None:
        prov['derived_from'] = mprov['derived_from']
    for rkey in ('stock_report_ref', 'parent_report_ref'):
        if mprov.get(rkey) is not None:
            rr, rerrs = norm_report_ref(mprov[rkey], f'/provenance/{rkey}')
            errs.extend(rerrs)
            if rr is not None:
                prov[rkey] = rr

    gmeas = {
        **(rg.get('measurement') if isinstance(rg.get('measurement'), dict) else {}),
        **(g.get('measurement') if isinstance(g.get('measurement'), dict) else {}),
    }
    meas = {}
    srr_raw = (
        gmeas.get('stock_report_ref')
        or g.get('stock_report_ref')
        or rg.get('stock_report_ref')
        or mprov.get('stock_report_ref')
        or req.get('stock_report_ref')
    )
    if srr_raw is not None:
        srr, rerrs = norm_report_ref(srr_raw, '/measurement/stock_report_ref')
        errs.extend(rerrs)
        if srr is not None:
            meas['stock_report_ref'] = srr
    ssp_raw = (
        gmeas.get('shared_stock_policy')
        or g.get('shared_stock_policy')
        or rg.get('shared_stock_policy')
        or mprov.get('shared_stock_policy')
        or req.get('shared_stock_policy')
    )
    if ssp_raw is not None:
        if isinstance(ssp_raw, str) and ssp_raw.strip():
            meas['shared_stock_policy'] = ssp_raw.strip()
        elif isinstance(ssp_raw, dict) and ssp_raw:
            meas['shared_stock_policy'] = dict(ssp_raw)
        else:
            errs.append(('/measurement/shared_stock_policy', 'shared_stock_policy must be non-empty string or mapping'))

    raw_feats = (
        g.get('features')
        if 'features' in g
        else (rg.get('features') if 'features' in rg else (req.get('features') or (req.get('objective') or {}).get('features')))
    )
    feats, ferrs = norm_features(raw_feats)
    errs.extend(ferrs)
    return {
        'physical_target': pt,
        'model': model,
        'stock_revision': stock_rev,
        'provenance': prov,
        'measurement': meas,
        'features': feats,
    }, errs


def exp_model_profile(model_obj):
    prof = {}
    int_props = (
        'layers',
        'hidden_dim',
        'vocab_size',
        'context_length',
        'attention_window_tokens',
        'attention_windowed_layers',
    )
    for st in model_obj.get('statements') or []:
        prop, val = st.get('property'), st.get('value')
        if prop in int_props and prop not in prof and val is not None:
            prof[prop] = int(val)
        elif prop == 'checkpoint_format' and prop not in prof and val is not None:
            prof[prop] = str(val)
        elif prop == 'attention_state_per_token' and prop not in prof and val is not None:
            prof[prop] = f'{val} {st.get("unit", "")}'.strip()
    weights = {
        d['id']: {
            **{k: d['size'][k] for k in ('value', 'unit', 'unit_basis', 'status') if k in d['size']},
            **({'encoded_bits': d['encoded_bits']} if 'encoded_bits' in d else {}),
        }
        for d in (model_obj.get('data') or [])
        if d.get('kind') == 'weight' and isinstance(d.get('size'), dict)
    }
    if weights:
        prof['weights'] = weights
    return prof


def _cell_val(node):
    return node.get('value') if isinstance(node, dict) else node


def exp_platform(hw, env):
    sw = (env or {}).get('software') or {}
    pools = {p['id']: p for p in (hw.get('memory_pools') or [])}
    cpu = next((u for u in hw.get('compute_units', []) if u.get('kind') == 'cpu'), None)
    gpus = [u for u in hw.get('compute_units', []) if u.get('kind') == 'gpu']
    gpu = gpus[0] if gpus else None
    plat = {}
    arch = _cell_val(((cpu or {}).get('properties') or {}).get('isa_family')) or _cell_val(sw.get('machine'))
    if arch is not None:
        plat['arch'] = str(arch)
    ccnt = _cell_val(sw.get('cpu_count')) or _cell_val(((cpu or {}).get('properties') or {}).get('core_count'))
    if ccnt is not None:
        plat['cpu_count'] = int(ccnt)
    gn = _cell_val(sw.get('gpu_name')) or _cell_val(((gpu or {}).get('properties') or {}).get('model'))
    ga = _cell_val(((gpu or {}).get('properties') or {}).get('architecture'))
    if gn or ga:
        plat['gpu'] = f'{gn} ({ga})' if (gn and ga) else str(gn or ga)
    sw_gcnt = _cell_val(sw.get('gpu_count'))
    stmt_gcnt = next((st.get('value') for st in (hw.get('statements') or []) if st.get('property') == 'gpu_count' and st.get('value') is not None), None)
    unit_gcnt = None
    if gpus:
        total_g = 0
        for u in gpus:
            uprops = u.get('properties') or {}
            uc = _cell_val(uprops.get('count'))
            if uc is None:
                uc = _cell_val(uprops.get('gpu_count'))
            total_g += int(uc) if uc is not None else 1
        unit_gcnt = total_g
    raw_gcnt = sw_gcnt if sw_gcnt is not None else (stmt_gcnt if stmt_gcnt is not None else unit_gcnt)
    if raw_gcnt is not None and int(raw_gcnt) > 1:
        plat['gpu_count'] = int(raw_gcnt)
    cuda_val = _cell_val(sw.get('cuda'))
    if cuda_val is None:
        cuda_val = _cell_val(sw.get('cuda_version'))
    if cuda_val is not None:
        plat['cuda'] = str(cuda_val)
    sm_val = _cell_val(sw.get('sm'))
    if sm_val is None:
        for u in gpus:
            uprops = u.get('properties') or {}
            for sk in ('sm', 'sm_arch', 'cuda_arch'):
                cand = _cell_val(uprops.get(sk))
                if cand is not None and str(cand).strip():
                    sm_val = cand
                    break
            if sm_val is not None:
                break
    if sm_val is None:
        for st in [*(hw.get('statements') or []), *((env or {}).get('statements') or [])]:
            if st.get('property') in ('sm', 'sm_arch', 'cuda_arch') and st.get('value') is not None and str(st['value']).strip():
                sm_val = st['value']
                break
    if sm_val is not None and str(sm_val).strip():
        plat['sm'] = str(sm_val).strip()
    for k in ('gpu_driver', 'os'):
        if _cell_val(sw.get(k)) is not None:
            plat[k] = str(_cell_val(sw.get(k)))
    if any(p.get('kind') == 'unified_ram' for p in pools.values()):
        plat['unified_memory'] = True
    alloc = [
        {
            'pool': a['pool'],
            **({'kind': pools[a['pool']]['kind']} if a['pool'] in pools and 'kind' in pools[a['pool']] else {}),
            **{k: a[k] for k in ('value', 'unit', 'unit_basis', 'status') if k in a},
        }
        for a in ((env or {}).get('allocatable') or [])
    ]
    if alloc:
        plat['allocatable_pools'] = alloc
    bw, bw_best, storage = {}, {}, {}
    for p in pools.values():
        pbw = (p.get('properties') or {}).get('bandwidth')
        if isinstance(pbw, dict) and 'value' in pbw and 'unit' in pbw:
            bw[f'{p["id"]}_nominal'] = f'{pbw["value"]} {pbw["unit"]}'
    for st in ((env or {}).get('statements') or []):
        prop, subj = str(st.get('property', '')), str(st.get('subject', ''))
        if prop.endswith('bandwidth') and 'value' in st and 'unit' in st:
            k, v = f'{subj}_{prop}', float(st['value'])
            if k not in bw_best or v > bw_best[k][0]:
                bw_best[k] = (v, f'{st["value"]} {st["unit"]}')
        elif prop == 'capacity_reported_by_os' and subj in pools and pools[subj].get('kind') in ('nvme', 'ssd', 'disk'):
            ub = f' ({st["unit_basis"]})' if 'unit_basis' in st else ''
            storage[f'{subj}_reported'] = f'{st["value"]} {st["unit"]}{ub}'
    bw.update({k: vs for k, (_, vs) in bw_best.items()})
    if bw:
        plat['bandwidth'] = bw
    if storage:
        plat['storage'] = storage
    return plat


def exp_target_boundary(target):
    tb_b, tb_i, exp = target.get('boundary') or {}, target.get('interface') or {}, {}
    for k in ('form', 'packaging'):
        if isinstance(tb_b.get(k), dict):
            sub = {f: tb_b[k][f] for f in ('value', 'status', 'resolution') if f in tb_b[k]}
            if sub:
                exp[k] = sub
    if isinstance(tb_i, dict):
        io_d = {
            k: tb_i[k]['modality']
            for k in ('input', 'output')
            if isinstance(tb_i.get(k), dict) and 'modality' in tb_i[k]
        }
        if 'streaming' in tb_i:
            io_d['streaming'] = tb_i['streaming']
        if io_d:
            exp['interface'] = io_d
    return exp


def exp_obs_def(req_entry, workload_val):
    defn = {
        k: req_entry[k]
        for k in (
            'pool',
            'unit',
            'unit_basis',
            'accounting_boundary',
            'timing_start',
            'timing_end',
            'includes_first_token',
            'baseline',
            'taskset',
            'comparison',
        )
        if req_entry.get(k) is not None
    }
    if 'unit_basis' not in defn and req_entry.get('candidates'):
        bases = {cand.get('unit_basis') for cand in req_entry['candidates'] if cand.get('unit_basis')}
        if len(bases) == 1:
            defn['unit_basis'] = next(iter(bases))
    if 'unit' not in defn and 'its unit is gib' in str(req_entry.get('note', '')).lower():
        defn['reported_unit'] = 'GiB'
    if 'workload' in req_entry and req_entry['workload'] and req_entry['workload'] not in str(workload_val):
        defn['workload'] = req_entry['workload']
    return defn


def find_engine_doc(dirs, engine_name, norm_eng, revision, *, is_map=False, inv_rev=None):
    fb_doc = fb_rev = None
    for directory in dirs:
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob('check-*.yaml' if is_map else '*.yaml')):
            if not is_map and path.name.startswith('check-'):
                continue
            loaded = _load_yaml_cached(path)
            if not isinstance(loaded, dict):
                continue
            eng = str(loaded.get('engine', ''))
            if eng.lower() != engine_name.lower() and eng.lower().replace('.', '-') != norm_eng:
                continue
            cand = str(loaded.get('revision', '')).split()[0] if loaded.get('revision') else None
            if (cand and rev_matches(revision, cand)) or (is_map and inv_rev and (inv_rev[:8] in path.stem or inv_rev in path.stem)):
                return loaded, cand
            if fb_doc is None and (is_map or cand):
                fb_doc, fb_rev = loaded, cand
    return fb_doc, fb_rev


def check_grounding(c, req, target, model_obj, hw, revision, bad):
    cm = c['contract']
    if cm.get('disposition') == 'resolved' and cm.get('state') == 'draft':
        bad('GROUNDING', '/contract/state', 'resolved contracts cannot have draft state')
    if 'disposition' in cm and str(cm['disposition']).strip().lower() != 'resolved':
        bad('GROUNDING', '/contract/disposition', f'contract disposition must be resolved, got {cm["disposition"]!r}')
    if str(cm.get('state', '')).strip().lower() in _UNRESOLVED_STATES:
        bad('GROUNDING', '/contract/state', f'contract state {cm.get("state")!r} is unresolved')
    for idx, u in enumerate(c['open']['undecided']):
        for ref in u.get('about', []):
            if _GROUNDING_ABOUT_RE.match(str(ref).strip()):
                bad('GROUNDING', f'/open/undecided/{idx}', f'unresolved grounding binding {u["id"]}: {ref}')

    mdl, mach, eng = c['subject']['model'], c['subject']['machine'], c['subject']['engine']
    for fp, val in (
        ('subject.model.status', mdl.get('status')),
        ('subject.model.resolution', mdl.get('resolution')),
        ('subject.machine.status', mach.get('status')),
        ('subject.machine.resolution', mach.get('resolution')),
    ):
        if str(val or '').strip().lower() in _UNRESOLVED_STATES:
            bad('GROUNDING', '/' + fp.replace('.', '/'), f'unresolved grounding status {val!r}')
    if isinstance(mdl.get('checkpoint'), dict):
        for fk in ('status', 'resolution'):
            if str(mdl['checkpoint'].get(fk) or '').strip().lower() in _UNRESOLVED_STATES:
                bad('GROUNDING', f'/subject/model/checkpoint/{fk}', f'unresolved checkpoint grounding {mdl["checkpoint"].get(fk)!r}')

    if mdl.get('files') is not None:
        for p, msg in norm_pack_files(mdl['files'])[1]:
            bad('GROUNDING', p, msg)

    rg = req.get('grounding') if isinstance(req.get('grounding'), dict) else {}
    rtgt = req.get('target') if isinstance(req.get('target'), dict) else {}
    rprov = req.get('provenance') if isinstance(req.get('provenance'), dict) else {}
    rsrc = req.get('source') if isinstance(req.get('source'), dict) else {}
    onto_pack, onto_pt = extract_onto_pack(model_obj)
    exp_pt = str(
        rg.get('physical_target')
        or rtgt.get('physical_target')
        or target.get('physical_target')
        or hw.get('physical_target')
        or onto_pt
        or ''
    ).strip()
    if exp_pt and mach.get('physical_target') != exp_pt:
        bad('SOURCE', '/subject/machine/physical_target', f'expected grounded physical_target {exp_pt!r}')

    rm = rg.get('model') if isinstance(rg.get('model'), dict) else {}
    if not (rg.get('packs') or rm.get('packs')):
        exp_m = {**onto_pack, **rm}
        for fk in ('pack_id', 'quant', 'recipe', 'pack_manifest_sha256'):
            if fk in exp_m and mdl.get(fk) != exp_m[fk]:
                bad('SOURCE', f'/subject/model/{fk}', f'subject.model.{fk} does not match grounded facts')
        if 'files' in exp_m and mdl.get('files') != norm_pack_files(exp_m['files'])[0]:
            bad('SOURCE', '/subject/model/files', 'subject.model.files does not match grounded files')
    raw_req_packs = rg.get('packs') or rm.get('packs')
    if raw_req_packs:
        exp_packs = [p for p, _ in (norm_pack_descriptor(x, i) for i, x in enumerate(raw_req_packs)) if p]
        if mdl.get('packs') != exp_packs:
            bad('SOURCE', '/subject/model/packs', 'subject.model.packs does not match grounded packs')
    raw_ref_pack = rg.get('reference_pack') or rm.get('reference_pack')
    if raw_ref_pack:
        exp_rp = norm_pack_descriptor(raw_ref_pack, is_ref=True, path_prefix='/subject/model/reference_pack')[0]
        if mdl.get('reference_pack') != exp_rp:
            bad('SOURCE', '/subject/model/reference_pack', 'subject.model.reference_pack does not match grounded reference_pack')

    gprov = {**rprov, **(rg.get('provenance') if isinstance(rg.get('provenance'), dict) else {})}
    exp_sr = str(gprov.get('stock_revision') or rg.get('stock_revision') or rsrc.get('stock_revision') or '').strip()
    prov_sr = (c.get('provenance') or {}).get('stock_revision')
    if exp_sr:
        if not eng.get('stock_revision') or not rev_matches(eng.get('stock_revision'), exp_sr):
            bad('SOURCE', '/subject/engine/stock_revision', 'stock_revision is missing or does not match grounded stock_revision')
        if not prov_sr or not rev_matches(prov_sr, exp_sr):
            bad('SOURCE', '/provenance/stock_revision', 'provenance.stock_revision is missing or does not match grounded stock_revision')
    elif eng.get('stock_revision') and prov_sr and not rev_matches(eng['stock_revision'], prov_sr):
        bad('PROVENANCE', '/provenance/stock_revision', 'provenance.stock_revision disagrees with subject.engine.stock_revision')

    if gprov.get('parent') is not None:
        exp_parent, perrs = norm_parent_provenance(gprov['parent'])
        for p, msg in perrs:
            bad('GROUNDING', p, msg)
        got_parent, gperrs = norm_parent_provenance((c.get('provenance') or {}).get('parent'))
        for p, msg in gperrs:
            bad('GROUNDING', p, msg)
        if got_parent != exp_parent:
            bad('SOURCE', '/provenance/parent', 'provenance.parent does not match grounded provenance facts')
    if gprov.get('derived_from') is not None and (c.get('provenance') or {}).get('derived_from') != gprov['derived_from']:
        bad('SOURCE', '/provenance/derived_from', 'provenance.derived_from does not match grounded provenance facts')

    gmeas = rg.get('measurement') if isinstance(rg.get('measurement'), dict) else {}
    expected_ref = (gmeas.get('stock_report_ref') or rg.get('stock_report_ref')
                    or gprov.get('stock_report_ref') or req.get('stock_report_ref'))
    exp_srr = norm_report_ref(expected_ref)[0]
    got_srr, ref_errors = norm_report_ref(c['measurement'].get('stock_report_ref'))
    if got_srr != exp_srr or ('stock_report_ref' in c['measurement'] and exp_srr is None):
        bad('SOURCE', '/measurement/stock_report_ref', 'measurement.stock_report_ref does not match grounded facts')
    for p, msg in ref_errors:
        bad('GROUNDING', p, msg)
    if 'shared_stock_policy' in gmeas and c['measurement'].get('shared_stock_policy') != gmeas['shared_stock_policy']:
        bad('SOURCE', '/measurement/shared_stock_policy', 'measurement.shared_stock_policy does not match grounded facts')

    raw_req_feats = rg.get('features') if 'features' in rg else (req.get('features') or (req.get('objective') or {}).get('features'))
    if raw_req_feats:
        exp_feats, ferrs = norm_features(raw_req_feats)
        for p, msg in ferrs:
            bad('GROUNDING', p, msg)
        got_feats, gferrs = norm_features(c['objective'].get('features'))
        for p, msg in gferrs:
            bad('GROUNDING', p, msg)
        if got_feats != exp_feats:
            bad('SOURCE', '/objective/features', 'objective.features does not match grounded features')

    prov = c.get('provenance') or {}
    arms = c['measurement']['arms']
    arm_ids = [a['id'] for a in arms]
    parent = prov.get('parent')
    parent_arms = [a['id'] for a in arms if a.get('role') == 'parent']
    if parent is not None or parent_arms:
        has_parent_pin = isinstance(parent, dict) and any(
            parent.get(k) for k in ('commit', 'tree', 'source_digest', 'engine_identity')
        )
        if not isinstance(parent, dict) or (parent.get('required', True) and not has_parent_pin):
            bad('PROVENANCE', '/provenance/parent', 'parent provenance requires commit, tree, source_digest, or engine_identity')
        elif isinstance(parent, dict):
            p_commit = str(parent.get('commit') or '').strip()
            s_rev = str(eng.get('stock_revision') or prov.get('stock_revision') or parent.get('stock_revision') or '').strip()
            if p_commit and s_rev and p_commit == s_rev and parent.get('inherited_features'):
                bad('PROVENANCE', '/provenance/parent/commit', 'parent commit must differ from stock_revision when declaring inherited_features')
            if parent_revision_disagrees(revision, p_commit, s_rev):
                bad('PROVENANCE', '/subject/engine/revision', 'engine revision disagrees with provenance.parent.commit')
            p_arm = str(parent.get('arm_id') or parent.get('arm') or (parent_arms[0] if parent_arms else '')).strip()
            if p_arm and p_arm in {a['id'] for a in arms if a.get('role') in ('stock', 'candidate')}:
                bad('PROVENANCE', '/measurement/arms', f'parent arm {p_arm!r} collides with stock or candidate arm')

    staged = mdl.get('packs') or []
    ref_pack = mdl.get('reference_pack')
    if ref_pack is not None:
        for p, msg in norm_pack_descriptor(ref_pack, is_ref=True, path_prefix='/subject/model/reference_pack')[1]:
            bad('GROUNDING', p, msg)
    if staged:
        if len(str(revision).strip()) < 7 and not (isinstance(parent, dict) and (parent.get('commit') or parent.get('engine_identity'))):
            bad('PROVENANCE', '/subject/engine/revision', 'multi-pack comparison routes require pinned engine revision')
        seen_ids, seen_shas, seen_arms = set(), set(), set()
        ref_id = str((ref_pack or {}).get('pack_id') or '').strip()
        ref_sha = norm_sha256((ref_pack or {}).get('manifest_sha256') or (ref_pack or {}).get('pack_manifest_sha256'))
        for i, pk in enumerate(staged):
            np, perrs = norm_pack_descriptor(pk, i)
            for p, msg in perrs:
                bad('GROUNDING', p, msg)
            pid = (np or {}).get('pack_id', '')
            msha = (np or {}).get('manifest_sha256') or (np or {}).get('pack_manifest_sha256')
            if not pid or not (pk.get('recipe') or pk.get('quant')) or not (msha or pk.get('files')):
                bad('GROUNDING', f'/subject/model/packs/{i}', 'pack requires pack_id, recipe/quant, and manifest digest or files')
            if pid and pid in seen_ids:
                bad('SOURCE', f'/subject/model/packs/{i}/pack_id', f'duplicate pack_id {pid!r}')
            seen_ids.add(pid)
            if msha:
                if msha in seen_shas:
                    bad('SOURCE', f'/subject/model/packs/{i}/manifest_sha256', f'duplicate pack manifest digest {msha[:12]}')
                seen_shas.add(msha)
            parm = str(pk.get('arm') or '').strip()
            if parm:
                if parm in seen_arms:
                    bad('SOURCE', f'/subject/model/packs/{i}/arm', f'duplicate pack arm {parm!r}')
                if parm not in arm_ids:
                    bad('SOURCE', f'/subject/model/packs/{i}/arm', f'unknown arm {parm!r} in subject.model.packs')
                seen_arms.add(parm)
            if ref_pack and ((ref_id and pid == ref_id) or (ref_sha and msha == ref_sha)):
                bad('SOURCE', f'/subject/model/packs/{i}', f'treatment pack {pid!r} must stay distinct from reference_pack')
        deliv = c.get('delivery')
        if isinstance(deliv, dict) and 'min_deliveries' in deliv and 'max_deliveries' in deliv:
            if not (deliv['min_deliveries'] <= len(staged) <= deliv['max_deliveries']):
                bad('DELIVERY', '/subject/model/packs', f'staged pack count {len(staged)} outside delivery range')


def _semantic_cand_arms(arms):
    stock_arm = parent_arm = cross_arm = ''
    cands = []
    total = len(arms)
    for idx, arm in enumerate(arms):
        aid = str(arm.get('id') or '').strip()
        if not aid:
            continue
        explicit = str(arm.get('role') or '').strip().lower()
        low = aid.lower()
        if explicit in _SEMANTIC_EXPLICIT_ROLES:
            sem = 'stock' if explicit == 'baseline' and 'stock' in low else explicit
        elif 'parent' in low or 'run1' in low:
            sem = 'parent'
        elif 'stock' in low:
            sem = 'stock'
        elif 'ref' in low or 'reference' in low:
            sem = 'reference'
        elif low in {'on', 'combined'}:
            sem = 'combined'
        elif idx == 0 and total > 1:
            sem = 'reference'
        else:
            sem = 'candidate'
        if sem in {'stock', 'baseline'} and not stock_arm:
            stock_arm = aid
        elif sem == 'parent' and not parent_arm:
            parent_arm = aid
        elif sem == 'cross_quant_reference' and not cross_arm:
            cross_arm = aid
        elif sem == 'reference' and not stock_arm and not cross_arm:
            stock_arm = aid
        elif sem in {'candidate', 'combined'}:
            cands.append(aid)
    return cands


def check_arms_block(c, meas, KIND, checks, optional, undecided, bad, *, has_grounded_delivery=False):
    arms = meas['arms']
    arm_ids = [a['id'] for a in arms]
    role_tagged = any('role' in a for a in arms)
    if role_tagged and not all('role' in a for a in arms):
        bad('KIND', '/measurement/arms', 'either every arm or no arm must carry an explicit role')
    taut = _compiled_taut_patterns(tuple(checks.get('tautological_settings_patterns', [])))
    arm_u_refs = set()
    solo_arms = [] if role_tagged else [a['id'] for a in arms if a['id'].startswith('on-')]
    mdl = c['subject']['model']
    known_packs = (
        {p['pack_id'] for p in (mdl.get('packs') or []) if p.get('pack_id')}
        | ({mdl['reference_pack']['pack_id']} if (mdl.get('reference_pack') or {}).get('pack_id') else set())
        | ({mdl['pack_id']} if mdl.get('pack_id') else set())
    )
    for i, arm in enumerate(arms):
        aid = arm['id']
        if role_tagged:
            if arm.get('role') not in ARM_ROLES:
                bad('KIND', f'/measurement/arms/{i}/role', f'invalid arm role {arm.get("role")!r}')
            if arm.get('from') and (arm['from'] == aid or arm['from'] not in arm_ids):
                bad('SOURCE', f'/measurement/arms/{i}/from', f'invalid arm lineage reference {arm.get("from")!r}')
            apack = arm.get('pack') or arm.get('pack_id')
            if apack and known_packs and apack not in known_packs:
                bad('SOURCE', f'/measurement/arms/{i}/pack', f'arm pack {apack!r} not in subject.model')
        else:
            exp_is = checks['arm_texts'].get(aid) or (
                f'the engine with the changes built in and only the {aid[3:]} feature switched on'
                if aid.startswith('on-')
                else None
            )
            if arm['is'] != exp_is:
                bad('SOURCE', f'/measurement/arms/{i}/is', f'arm text does not match expected text for {aid}')
        u_in_s = _U_ID_RE.findall(arm['settings'])
        for uid in u_in_s:
            arm_u_refs.add(uid)
            if uid not in undecided:
                bad('COMPARABLE', f'/measurement/arms/{i}/settings', f'undecided item {uid} not declared in open.undecided')
        if not u_in_s and any(pat.search(arm['settings']) for pat in taut):
            bad(
                'COMPARABLE',
                f'/measurement/arms/{i}/settings',
                f'tautological arm settings "{arm["settings"]}" must declare concrete configuration or reference a U-* item',
            )
    if role_tagged:
        cand_arms = [a['id'] for a in arms if a.get('role') == 'candidate']
        ref_arms = [a['id'] for a in arms if a.get('role') in REF_ARM_ROLES]
        kind = c['objective']['kind']
        if kind != 'characterize' and not cand_arms:
            bad('KIND', '/measurement/arms', f'{kind} role-tagged contract requires >= 1 candidate arm')
        if kind in ('change', 'improve') and not ref_arms:
            bad('KIND', '/measurement/arms', f'{kind} role-tagged contract requires >= 1 stock/parent/reference arm')
        if (mdl.get('packs') or []) and not any(a.get('role') == 'cross_quant_reference' for a in arms):
            bad('KIND', '/measurement/arms', 'multi-pack comparison requires a cross_quant_reference arm')
        deliv = c.get('delivery')
        if isinstance(deliv, dict) and not (mdl.get('packs') or []):
            min_d = deliv.get('min_deliveries', 1 if has_grounded_delivery else None)
            max_d = deliv.get('max_deliveries', min_d if has_grounded_delivery else None)
            if max_d is not None and cand_arms and len(cand_arms) > max_d:
                bad('DELIVERY', '/measurement/arms', f'candidate arm count {len(cand_arms)} exceeds delivery.max_deliveries ({max_d})')
            if (min_d is not None and len(cand_arms) < min_d
                    and not (cand_arms and _matrix_covers_minimum(c, min_d))):
                bad('DELIVERY', '/measurement/arms', f'candidate arm count {len(cand_arms)} below delivery.min_deliveries ({min_d})')
    else:
        wanted = KIND.get('arms_when_optional') if optional and 'arms_when_optional' in KIND else KIND['arms']
        allow_solo = bool(
            KIND.get('allow_solo_on_arms_when_multi_change')
            and optional
            and len(c['objective']['in_target_terms'].get('changes', [])) > 1
            and not has_grounded_delivery
        )
        if solo_arms and not allow_solo:
            bad('KIND', '/measurement/arms', f'solo on-* arms {solo_arms} are only permitted on multi-change optional change contracts')
        base_arms = [a for a in arm_ids if not a.startswith('on-')]
        if base_arms != wanted:
            bad('KIND', '/measurement/arms', f'expected base arms {wanted}, got {base_arms}')
        deliv = c.get('delivery')
        if has_grounded_delivery and isinstance(deliv, dict) and not (mdl.get('packs') or []):
            min_d = deliv.get('min_deliveries', 1)
            max_d = deliv.get('max_deliveries', min_d)
            sem_cands = _semantic_cand_arms(arms)
            below_min = len(sem_cands) < min_d and not _matrix_covers_minimum(c, min_d)
            if (sem_cands and (len(sem_cands) > max_d or below_min)) or any(
                a['id'] == 'off' or a['id'].startswith('on-') for a in arms
            ):
                bad(
                    'DELIVERY',
                    '/measurement/arms',
                    f'grounded delivery requires {min_d}..{max_d} role-tagged candidate arm(s) (found {len(sem_cands)} semantic candidate(s) {sem_cands}); '
                    'declare explicit role: stock + role: candidate arm(s) and express opt-in (default_on: false, opt_in) or opt-out (default_on: true, opt_out) switches in objective.features and arms.recorded_settings instead of legacy off / on-* solo arms',
                )
    if len(arm_ids) != len(set(arm_ids)):
        bad('KIND', '/measurement/arms', 'duplicate arm id in measurement.arms')
    if len(arm_ids) > 1 and not meas.get('held_equal'):
        bad('COMPARABLE', '/measurement/held_equal', 'multi-arm comparison must state what is held equal across arms')
    return arm_u_refs, solo_arms, role_tagged


def arms_fit(required_arms, ob_arms, meas, role_tagged):
    if not required_arms:
        return True
    ob_set = set(ob_arms or [])
    if not role_tagged:
        return set(required_arms) <= ob_set
    cand_s = {a['id'] for a in meas['arms'] if a.get('role') == 'candidate'}
    ref_s = {a['id'] for a in meas['arms'] if a.get('role') in REF_ARM_ROLES}
    for req_arm in required_arms:
        if req_arm in ob_set:
            continue
        if req_arm in ('reference', 'off') and (ob_set & ref_s):
            continue
        if req_arm in ('changed', 'on', 'delivered') and (ob_set & cand_s):
            continue
        return False
    return True
