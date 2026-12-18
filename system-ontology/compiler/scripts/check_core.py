"""Completely independent validator for `intent.contract/2` (v5.2).

    python -B check_core.py --request FILE --contract FILE --ontology DIR [--out-check FILE] [--review FILE] [--quiet]

Imports NOTHING from ground_core.py or assemble_core.py. Re-reads the ontology, target,
node types, evidence files, request JSON, checks.yaml, and contract.schema.json from disk.
"""
import argparse
from collections import Counter
from contextlib import redirect_stdout
import copy
import hashlib
import importlib.util
import io
import json
import math
import os
import pathlib
import re
import sys
import threading

import jsonschema
import yaml

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
REFS_DIR = SCRIPT_DIR.parent / 'references'
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from grounding_checks import (  # noqa: E402
    FEATURE_OPT_PATH_RE,
    REF_ARM_ROLES,
    SHARD_NAME_PATH_RE,
    arms_fit,
    baseline_arm_ids as compute_baseline_arm_ids,
    build_polarity_map,
    check_arms_block,
    check_grounding,
    delivery_problems,
    dimension_shape_error,
    exp_model_profile,
    exp_obs_def,
    exp_platform,
    exp_target_boundary,
    expected_bound_basis,
    find_engine_doc,
    linked_uncomputed_reqs,
    obligation_compares_baseline,
    obligation_referenced_reqs,
    parent_winner_error,
    rev_matches,
    stock_evidence_description,
)
from repo_policy import is_scp_repository  # noqa: E402

_YAML_LOADER = getattr(yaml, 'CSafeLoader', yaml.SafeLoader)
_DECIMAL_WORD_RE = re.compile(r'\bdecimal\b')
_BINARY_WORD_RE = re.compile(r'\bbinary\b')
_ALPHA_WORD_RE = re.compile(r'([A-Za-z]+)')
_MET_PATH_RE = re.compile(r'/open/needs/\d+/met')
_SO_BLOCKING_RE = re.compile(r'^\s*\d+\.\s+\[(\w+)\] ([^\n]+)\n\s+([^\n]+)', re.MULTILINE)
_SO_MECH_RE = re.compile(r'\[(holds|fails|unknown)\] (.*?)( \(not essential\))?\n\s+(.*)')
_SO_CONCL_RE = re.compile(r'Conclusion: (.*)')
_HEX_TOK_RE = re.compile(r'\b[0-9a-f]{7,40}\b')
_U_ID_RE = re.compile(r'\bU-[a-z0-9-]+\b')
_N_INST_RE = re.compile(r'\bN-inst-[a-z0-9-]+\b')
_O_ID_RE = re.compile(r'\bO[0-9]+\b')
_ASKS_ALONE_RE = re.compile(r'\b(alone|individually|independently|each\s+can\s+be\s+enabled)\b', re.I)
_SOLO_SPLIT_RE = re.compile(r';|\bwithout\b|\bwhile\b', re.I)
_SOLO_STMT_SPLIT_RE = re.compile(r'\bwithout\b|\bwhile\b', re.I)
_VERBATIM_PATH_RE = re.compile(
    r'/objective/request|/execution_constraints/operational_notes/\d+'
    r'|/obligations/\d+/from/quote|/scope/parts/\d+/stays/because_quote|/open/target_defects/\d+/quote'
)

_CACHE_LOCK = threading.Lock()
_CMD_CHECK_LOCK = threading.RLock()
_CHECKS_BUNDLE_CACHE: dict[tuple[str, str], tuple] = {}
_CONTRACT_VALIDATOR_CACHE: dict[tuple[str, str], jsonschema.Draft202012Validator] = {}
_SO_CHECK_MOD_CACHE: dict[tuple[str, str], object] = {}
_NODE_TYPES_CACHE: dict[tuple[str, str], tuple] = {}
_ONTO_WS_CACHE: dict[tuple[str, str], dict] = {}
_ENGINE_PAIR_CACHE: dict[tuple[str, str, str, str], tuple] = {}


def _cached_checks_bundle(refs_dir: pathlib.Path):
    p = refs_dir / 'checks.yaml'
    raw = p.read_bytes()
    key = (str(p), hashlib.sha256(raw).hexdigest())
    with _CACHE_LOCK:
        cached = _CHECKS_BUNDLE_CACHE.get(key)
        if cached is not None:
            return cached
    checks = yaml.load(raw.decode('utf-8'), Loader=_YAML_LOADER)
    hp_re = host_path_pattern(checks['forbidden_in_a_contract'])
    compiled_forbidden = tuple(
        (rule['id'], rule['what'], re.compile(rule['pattern']))
        for rule in checks['forbidden_in_a_contract']
        if rule['id'] != 'host_path'
    )
    bundle = (checks, hp_re, compiled_forbidden)
    with _CACHE_LOCK:
        if len(_CHECKS_BUNDLE_CACHE) >= 16:
            _CHECKS_BUNDLE_CACHE.clear()
        _CHECKS_BUNDLE_CACHE[key] = bundle
    return bundle


def _cached_contract_validator(refs_dir: pathlib.Path) -> jsonschema.Draft202012Validator:
    p = refs_dir / 'contract.schema.json'
    raw = p.read_bytes()
    key = (str(p), hashlib.sha256(raw).hexdigest())
    with _CACHE_LOCK:
        cached = _CONTRACT_VALIDATOR_CACHE.get(key)
        if cached is not None:
            return cached
    validator = jsonschema.Draft202012Validator(json.loads(raw.decode('utf-8')))
    with _CACHE_LOCK:
        if len(_CONTRACT_VALIDATOR_CACHE) >= 16:
            _CONTRACT_VALIDATOR_CACHE.clear()
        _CONTRACT_VALIDATOR_CACHE[key] = validator
    return validator


def _load_so_check_for_onto(onto: pathlib.Path):
    so_path = (onto / 'tools' / 'so_check.py').resolve()
    if so_path.is_file():
        dig = hashlib.sha256(so_path.read_bytes()).hexdigest()
        key = (str(so_path), dig)
        with _CACHE_LOCK:
            mod = _SO_CHECK_MOD_CACHE.get(key)
            if mod is not None:
                return mod
        mod_name = f'_check_core_so_check_{dig[:12]}'
        spec = importlib.util.spec_from_file_location(mod_name, so_path)
        if spec is not None and spec.loader is not None:
            mod = importlib.util.module_from_spec(spec)
            sys.modules[mod_name] = mod
            try:
                spec.loader.exec_module(mod)
            except Exception:
                sys.modules.pop(mod_name, None)
                raise
            with _CACHE_LOCK:
                if len(_SO_CHECK_MOD_CACHE) >= 16:
                    _SO_CHECK_MOD_CACHE.clear()
                _SO_CHECK_MOD_CACHE[key] = mod
            return mod
    tdir = str(onto / 'tools')
    if tdir not in sys.path:
        sys.path.insert(0, tdir)
    import so_check  # noqa: E402
    return so_check


def _ontology_content_fp(onto: pathlib.Path) -> str:
    entries: list[tuple[str, str]] = []
    stack: list[tuple[str, str, bool]] = [(str(onto), '', False)]
    while stack:
        cur_dir, rel_prefix, in_onto = stack.pop()
        try:
            with os.scandir(cur_dir) as it:
                for de in it:
                    name = de.name
                    rel = f'{rel_prefix}/{name}' if rel_prefix else name
                    is_top_onto = (not rel_prefix) and name == 'ontology'
                    if de.is_dir(follow_symlinks=is_top_onto):
                        if in_onto or is_top_onto:
                            stack.append((de.path, rel, True))
                        elif name not in ('validation', 'compiler', '_parts', '__pycache__'):
                            stack.append((de.path, rel, False))
                    elif name.lower().endswith('.yaml') and de.is_file(follow_symlinks=True):
                        if in_onto or not name.startswith('_'):
                            with open(de.path, 'rb') as fh:
                                entries.append((rel, hashlib.file_digest(fh, 'sha256').hexdigest()))
        except OSError:
            entries.append((rel_prefix or '.', 'err'))
    so_path = onto / 'tools' / 'so_check.py'
    if so_path.is_file():
        with open(so_path, 'rb') as fh:
            entries.append(('tools/so_check.py', hashlib.file_digest(fh, 'sha256').hexdigest()))
    entries.sort()
    h = hashlib.sha256()
    for rel, dig in entries:
        h.update(f'{rel}\0{dig}\0'.encode('utf-8'))
    return h.hexdigest()


def _cached_node_types(onto: pathlib.Path):
    nt_path = onto / 'ontology' / 'node-types.draft.yaml'
    raw = nt_path.read_bytes()
    key = (str(nt_path), hashlib.sha256(raw).hexdigest())
    with _CACHE_LOCK:
        cached = _NODE_TYPES_CACHE.get(key)
        if cached is not None:
            return cached
    nt_doc = yaml.load(raw.decode('utf-8'), Loader=_YAML_LOADER)
    types_map = {t['id']: t for t in nt_doc['types']}
    lf_dig = hashlib.sha256(raw.replace(b'\r\n', b'\n')).hexdigest()
    res = (nt_doc, types_map, lf_dig)
    with _CACHE_LOCK:
        if len(_NODE_TYPES_CACHE) >= 16:
            _NODE_TYPES_CACHE.clear()
        _NODE_TYPES_CACHE[key] = res
    return res


def _cached_workspace_state(onto: pathlib.Path):
    fp = _ontology_content_fp(onto)
    key = (str(onto), fp)
    with _CACHE_LOCK:
        cached = _ONTO_WS_CACHE.get(key)
        if cached is not None:
            return cached
    so_check = _load_so_check_for_onto(onto)
    ws = so_check.Workspace(onto)
    state = {
        'so_check': so_check,
        'ws': ws,
        'ev_by_id': {e['id']: e for e in ws.of_kind('evidence')},
        'targets': {},
        'lock': threading.Lock(),
    }
    with _CACHE_LOCK:
        if len(_ONTO_WS_CACHE) >= 16:
            _ONTO_WS_CACHE.clear()
        _ONTO_WS_CACHE[key] = state
    return state


def _cached_target_check(ws_state: dict, target_id: str):
    targets_cache = ws_state['targets']
    cached = targets_cache.get(target_id)
    if cached is not None:
        return cached
    ws_src = ws_state['ws']
    so_check = ws_state['so_check']
    with ws_state['lock']:
        cached = targets_cache.get(target_id)
        if cached is not None:
            return cached
        ws_local = so_check.Workspace.__new__(so_check.Workspace)
        ws_local.root = ws_src.root
        ws_local.schema = ws_src.schema
        ws_local.quantities = ws_src.quantities
        ws_local.rules = ws_src.rules
        ws_local.predicates = ws_src.predicates
        ws_local.objects = dict(ws_src.objects)
        if target_id in ws_local.objects:
            ws_local.objects[target_id] = copy.deepcopy(ws_src.objects[target_id])
        ws_local.files = dict(ws_src.files)
        ws_local.load_errors = list(ws_src.load_errors)
        output = io.StringIO()
        with _CMD_CHECK_LOCK, redirect_stdout(output):
            so_check.cmd_check(ws_local, argparse.Namespace(spec=target_id))
        so_text = output.getvalue()
        head = so_text.split('Left to the factory')[0].split('Mechanism matching')[0].split('Conclusion:')[0]
        blocking = [
            {'path': p.strip(), 'says': d.partition('  → ')[0].strip(), 'owner': d.partition('  → ')[2].strip()}
            for _, p, d in _SO_BLOCKING_RE.findall(head.split('Non-blocking issues', 1)[0])
        ]
        mech = {
            b.split('\n')[0].split(' → ')[0].strip(): (
                b.split('\n')[0].split(' → ')[1].strip(),
                _SO_MECH_RE.findall(b),
            )
            for b in so_text.split('\n  mechanism ')[1:]
        }
        concl = _SO_CONCL_RE.search(so_text).group(1)
        target_dig = digest(ws_src.files[target_id])
        entry = (blocking, mech, concl, target_dig)
        targets_cache[target_id] = entry
        return entry


def _cached_engine_pair(onto: pathlib.Path, engine_name: str, norm_eng: str, revision: str):
    eng_dirs = (onto / 'validation/engines', onto / 'validation/held-out')
    entries: list[tuple[str, str]] = []
    for sub_dir in eng_dirs:
        if not sub_dir.is_dir():
            continue
        with os.scandir(sub_dir) as it:
            for de in it:
                if de.name.lower().endswith('.yaml') and de.is_file(follow_symlinks=True):
                    with open(de.path, 'rb') as fh:
                        entries.append((f'{sub_dir.name}/{de.name}', hashlib.file_digest(fh, 'sha256').hexdigest()))
    entries.sort()
    h = hashlib.sha256()
    for rel, dig in entries:
        h.update(f'{rel}\0{dig}\0'.encode('utf-8'))
    key = (str(onto), h.hexdigest(), engine_name, revision)
    with _CACHE_LOCK:
        cached = _ENGINE_PAIR_CACHE.get(key)
        if cached is not None:
            return cached
    inv_doc, inv_rev = find_engine_doc(eng_dirs, engine_name, norm_eng, revision)
    map_doc, _ = find_engine_doc(eng_dirs, engine_name, norm_eng, revision, is_map=True, inv_rev=inv_rev)
    res = (inv_doc, inv_rev, map_doc)
    with _CACHE_LOCK:
        if len(_ENGINE_PAIR_CACHE) >= 64:
            _ENGINE_PAIR_CACHE.clear()
        _ENGINE_PAIR_CACHE[key] = res
    return res


def host_path_pattern(rules):
    pinned = next(rule['pattern'] for rule in rules if rule['id'] == 'host_path')
    roots = (
        r'(?:~[/\\]|/(?:home|Users|root|mnt|usr|tmp|var|opt|private/(?:var|tmp))[/\\]'
        r'|[A-Za-z]:[/\\]|\\\\(?:(?:\?\\UNC\\)?[\w.-]+)\\)'
    )
    return re.compile(rf'(?<![\w./+-])(?:file:///?)?(?:{roots}[^\s"\'\x60<>|]+|{pinned})')


def digest(path):
    return hashlib.sha256(pathlib.Path(path).read_bytes().replace(b'\r\n', b'\n')).hexdigest()


def squash(text):
    return ' '.join(str(text).split())


def strings(node, path='', *, include_keys=False):
    if isinstance(node, dict):
        for key, value in node.items():
            child = f'{path}/{str(key).replace("~", "~0").replace("/", "~1")}'
            if include_keys and isinstance(key, str):
                yield child, key
            yield from strings(value, child, include_keys=include_keys)
    elif isinstance(node, list):
        for index, value in enumerate(node):
            yield from strings(value, f'{path}/{index}', include_keys=include_keys)
    elif isinstance(node, str):
        yield path, node


def held(verdict):
    withheld = verdict.get('withheld', [])
    return [withheld] if isinstance(withheld, str) else list(withheld)


_BINARY_BYTE_UNITS = {
    'b': 1.0, 'byte': 1.0, 'bytes': 1.0,
    'kib': float(1024), 'mib': float(1024 ** 2), 'gib': float(1024 ** 3), 'tib': float(1024 ** 4),
}
_DEC_BYTE_UNITS = {'kb': 1e3, 'mb': 1e6, 'gb': 1e9, 'tb': 1e12}
_BIN_DEC_BYTE_UNITS = {
    'kb': float(1024), 'mb': float(1024 ** 2), 'gb': float(1024 ** 3), 'tb': float(1024 ** 4),
}
_OTHER_UNITS = {
    'token': ('tokens', 1.0), 'tokens': ('tokens', 1.0), 'tok': ('tokens', 1.0), 'toks': ('tokens', 1.0),
    'ns': ('time', 1e-9), 'nanosecond': ('time', 1e-9), 'nanoseconds': ('time', 1e-9),
    'us': ('time', 1e-6), 'µs': ('time', 1e-6), 'μs': ('time', 1e-6),
    'microsecond': ('time', 1e-6), 'microseconds': ('time', 1e-6),
    'ms': ('time', 1e-3), 'millisecond': ('time', 1e-3), 'milliseconds': ('time', 1e-3),
    's': ('time', 1.0), 'sec': ('time', 1.0), 'secs': ('time', 1.0), 'second': ('time', 1.0), 'seconds': ('time', 1.0),
    'min': ('time', 60.0), 'mins': ('time', 60.0), 'minute': ('time', 60.0), 'minutes': ('time', 60.0),
    'tok/s': ('rate', 1.0), 'token/s': ('rate', 1.0), 'tokens/s': ('rate', 1.0),
    'tok/sec': ('rate', 1.0), 'token/sec': ('rate', 1.0), 'tokens/sec': ('rate', 1.0), 'tps': ('rate', 1.0),
    '%': ('score', 0.01), 'percent': ('score', 0.01),
}
_ALL_UNIT_PAT = '(?:' + '|'.join(
    re.escape(u) for u in sorted({*_BINARY_BYTE_UNITS, *_DEC_BYTE_UNITS, *_OTHER_UNITS}, key=len, reverse=True)
) + ')'
_NUM_PAT = r'(-?[0-9][0-9,]*(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?)'
_VAL_UNIT_RE = re.compile(rf'(?<![\w.]) {_NUM_PAT} \s* ({_ALL_UNIT_PAT}) (?![A-Za-z0-9_/])', re.I | re.X)
_AGAINST_BARE_RE = re.compile(
    rf'^\s*(?:<=|>=|<|>|≤|≥|at\s+most|at\s+least|under|below|within)?\s*{_NUM_PAT}(?:\s+([A-Za-z][A-Za-z0-9_/-]*))?',
    re.I,
)
_UPPER_CMP = (
    r'(?:<=|≤|<|\bat\s+most\b|\bno\s+more\s+than\b|\bnot\s+exceed(?:ing)?\b|\bexceed(?:s|ing)?\b'
    r'|\bunder\b|\bbelow\b|\bwithin\b|\binside\b|\bup\s+to\b|\bmaximum(?:\s+(?:of|is))?\b'
    r'|\bcap(?:ped)?(?:\s+(?:at|is|of))?\b|\blimit(?:ed)?(?:\s+(?:to|is|of))?\b)'
)
_LOWER_CMP = (
    r'(?:>=|≥|>|\bat\s+least\b|\bno\s+less\s+than\b|\babove\b|\bminimum(?:\s+(?:of|is))?\b|\bfloor(?:\s+(?:of|is))?\b)'
)
_STRONG_CMP_RE = re.compile(
    r'^(?:<=|≤|>=|≥|at\s+most|at\s+least|no\s+more\s+than|no\s+less\s+than|not\s+exceed(?:ing)?)$',
    re.I,
)
_UPPER_PROSE_RE = re.compile(
    rf'({_UPPER_CMP})\s*(?:the\s+)?{_NUM_PAT}(?:\s*({_ALL_UNIT_PAT})(?![A-Za-z0-9_/]))?',
    re.I,
)
_LOWER_PROSE_RE = re.compile(
    rf'({_LOWER_CMP})\s*(?:the\s+)?{_NUM_PAT}(?:\s*({_ALL_UNIT_PAT})(?![A-Za-z0-9_/]))?',
    re.I,
)
_AGAINST_QUALIFIERS = frozenset({
    'per', 'total', 'of', 'on', 'in', 'for', 'across', 'from', 'to', 'strictly',
    'under', 'below', 'above', 'over', 'and', 'or', 'max', 'min', 'cap', 'limit',
    'gpu', 'gpus', 'card', 'cards', 'device', 'devices', 'arm', 'arms',
    'binary', 'decimal', 'score', 'parity', 'ratio', 'exact',
})


def _request_delivery(req):
    pinned = {}
    for src in (req.get('compile_options'), req):
        if not isinstance(src, dict):
            continue
        if isinstance(src.get('delivery_mode'), str) and src['delivery_mode'].strip() and 'mode' not in pinned:
            pinned['mode'] = src['delivery_mode'].strip()
        if type(src.get('delivery_count')) is int and 'min_deliveries' not in pinned and 'max_deliveries' not in pinned:
            pinned['min_deliveries'] = src['delivery_count']
            pinned['max_deliveries'] = src['delivery_count']
            pinned.setdefault('distinct', True)
        if type(src.get('min_deliveries')) is int and 'min_deliveries' not in pinned:
            pinned['min_deliveries'] = src['min_deliveries']
        if type(src.get('max_deliveries')) is int and 'max_deliveries' not in pinned:
            pinned['max_deliveries'] = src['max_deliveries']
    grounding = req.get('grounding')
    if isinstance(grounding, dict) and isinstance(grounding.get('delivery'), dict) and grounding['delivery']:
        pinned.update(grounding['delivery'])
    if isinstance(req.get('delivery'), dict) and req['delivery']:
        pinned.update(req['delivery'])
    return pinned or None


def _resolve_unit(unit_tok, context_text='', *, req_unit=None, req_unit_basis=None):
    if not unit_tok:
        return None, None
    u = str(unit_tok).strip().lower()
    if u in _BINARY_BYTE_UNITS:
        return 'bytes', _BINARY_BYTE_UNITS[u]
    if u in _DEC_BYTE_UNITS:
        ctx = str(context_text).lower()
        if _DECIMAL_WORD_RE.search(ctx):
            return 'bytes', _DEC_BYTE_UNITS[u]
        if _BINARY_WORD_RE.search(ctx):
            return 'bytes', _BIN_DEC_BYTE_UNITS[u]
        if req_unit_basis == 'binary' and str(req_unit or '').strip().lower() in _DEC_BYTE_UNITS:
            return 'bytes', _BIN_DEC_BYTE_UNITS[u]
        return 'bytes', _DEC_BYTE_UNITS[u]
    if u in _OTHER_UNITS:
        return _OTHER_UNITS[u]
    return None, None


def _requirement_numeric_pin(rmeta, quantities):
    raw_val = rmeta.get('value')
    if not (isinstance(raw_val, (int, float)) and not isinstance(raw_val, bool)):
        raw_val = rmeta.get('threshold')
        if not (isinstance(raw_val, (int, float)) and not isinstance(raw_val, bool)):
            return None
    req_unit = rmeta.get('unit')
    req_basis = rmeta.get('unit_basis')
    q_dim = (quantities.get(rmeta.get('quantity')) or {}).get('dimension')
    if req_unit:
        u_dim, scale = _resolve_unit(req_unit, req_unit_basis=req_basis, req_unit=req_unit)
        if u_dim is None:
            return None
        return (q_dim or u_dim), float(raw_val) * scale, scale, str(req_unit), req_basis, raw_val
    return (q_dim or 'score'), float(raw_val), 1.0, None, req_basis, raw_val


def _check_numeric_bound(ob, path, rid, rmeta, quantities, bad):
    b = ob['bound']
    rel, bb = b['relation'], b['basis']
    if bb != 'absolute' or rel not in ('at_most', 'at_least'):
        return
    pin = _requirement_numeric_pin(rmeta, quantities)
    if pin is None:
        return
    req_dim, req_canon, req_scale, req_unit, req_basis, raw_val = pin
    pin_label = f'{raw_val} {req_unit}' if req_unit else f'{raw_val}'
    tol = max(1e-9, abs(req_canon) * 1e-6)

    def _compare(val_num, unit_tok, ctx, err_path):
        if not math.isfinite(val_num):
            bad('SOURCE', err_path, f'non-finite bound limit on pinned {rid} ({pin_label})')
            return
        if unit_tok:
            dim, scale = _resolve_unit(unit_tok, ctx, req_unit=req_unit, req_unit_basis=req_basis)
            if dim != req_dim or scale is None:
                bad('SOURCE', err_path, f'unit {unit_tok!r} does not match pinned {rid} ({pin_label}, dimension {req_dim})')
                return
            canon = val_num * scale
        else:
            canon = val_num * req_scale
        if not math.isfinite(canon):
            bad('SOURCE', err_path, f'non-finite bound limit on pinned {rid} ({pin_label})')
            return
        if rel == 'at_most' and (canon < 0 or canon > req_canon + tol):
            bad('SOURCE', err_path, f'bound limit ({val_num:g}{" " + unit_tok if unit_tok else ""}) weakens pinned {rid} ({pin_label})')
        elif rel == 'at_least' and canon < req_canon - tol:
            bad('SOURCE', err_path, f'bound limit ({val_num:g}{" " + unit_tok if unit_tok else ""}) weakens pinned {rid} ({pin_label})')

    against = b.get('against')
    if isinstance(against, str) and against.strip():
        matches = list(_VAL_UNIT_RE.finditer(against))
        if matches:
            for m in matches:
                num = float(m.group(1).replace(',', ''))
                win = against[max(0, m.start() - 24): m.end() + 24]
                _compare(num, m.group(2), win, path + '/bound/against')
        elif bm := _AGAINST_BARE_RE.match(against):
            num = float(bm.group(1).replace(',', ''))
            tail = (bm.group(2) or '').strip()
            if tail and tail.lower() not in _AGAINST_QUALIFIERS:
                bad('SOURCE', path + '/bound/against', f'unit {tail!r} does not match pinned {rid} ({pin_label}, dimension {req_dim})')
            else:
                _compare(num, None, against, path + '/bound/against')

    prose_re = _UPPER_PROSE_RE if rel == 'at_most' else _LOWER_PROSE_RE
    v = ob.get('verdict') or {}
    prose_fields = (
        (path + '/verdict/rule', v.get('rule')),
        (path + '/verdict/rule_once_decided', v.get('rule_once_decided')),
        (path + '/statement', ob.get('statement')),
    )
    for fpath, text in prose_fields:
        if not isinstance(text, str) or not text.strip():
            continue
        found = list(prose_re.finditer(text))
        if not found:
            continue
        matched_dim = False
        wrong_strong = []
        for m in found:
            cmp_tok, num_s, unit_tok = m.group(1).strip(), m.group(2), m.group(3)
            num = float(num_s.replace(',', ''))
            win = text[max(0, m.start() - 24): m.end() + 24]
            if unit_tok:
                dim, scale = _resolve_unit(unit_tok, win, req_unit=req_unit, req_unit_basis=req_basis)
                if dim == req_dim and scale is not None:
                    matched_dim = True
                    _compare(num, unit_tok, win, fpath)
                elif _STRONG_CMP_RE.match(cmp_tok):
                    wrong_strong.append(unit_tok)
            elif req_dim == 'score':
                tail = text[m.end():].lstrip()
                tail_word = _ALPHA_WORD_RE.match(tail)
                if not tail_word or tail_word.group(1).lower() in _AGAINST_QUALIFIERS:
                    matched_dim = True
                    _compare(num, None, win, fpath)
        if not matched_dim and wrong_strong:
            bad('SOURCE', fpath, f'unit {wrong_strong[0]!r} does not match pinned {rid} ({pin_label}, dimension {req_dim})')


def check_contract(request_path, contract_path, ontology_dir, *, out_check=None, review=None, quiet=False):
    """Run all 16 independent contract checks without mutating global stdout; return ``(exit_code, output_text)``."""
    onto = pathlib.Path(ontology_dir).resolve()
    contract_path = pathlib.Path(contract_path).resolve()
    req_file = pathlib.Path(request_path).resolve()
    out_check_path = (
        pathlib.Path(out_check).resolve()
        if out_check
        else contract_path.with_suffix('').with_suffix('.check.txt')
    )
    if not contract_path.exists():
        return 1, f'[IO] contract file not found: {contract_path}\n'

    findings = []

    def bad(check, path, msg):
        findings.append((check, path, msg))

    contract_text = contract_path.read_text(encoding='utf-8')
    c = yaml.load(contract_text, Loader=_YAML_LOADER)
    checks, host_path, compiled_forbidden = _cached_checks_bundle(REFS_DIR)
    validator = _cached_contract_validator(REFS_DIR)
    req_raw = req_file.read_bytes()
    req = json.loads(req_raw.decode('utf-8'))

    for err in sorted(validator.iter_errors(c), key=lambda e: list(e.absolute_path)):
        path = '/' + '/'.join(map(str, err.absolute_path))
        bad('SHAPE', path, err.message[:220])
        if _MET_PATH_RE.fullmatch(path):
            bad('SCOPE_HONESTY', path, 'need satisfaction requires a boolean')
    if findings:
        out_lines = [f'[{ch}] {p}: {m}' for ch, p, m in findings]
        summary = f'{len(findings)} findings (shape only)'
        text_out = '\n'.join(out_lines + [summary]) + '\n'
        if not quiet:
            out_check_path.write_text(text_out, encoding='utf-8', newline='\n')
        return 1, text_out

    ws_state = _cached_workspace_state(onto)
    so_check = ws_state['so_check']
    ws = ws_state['ws']
    target_id = c['basis']['target']['spec']
    target = ws.objects.get(target_id)
    if target is None:
        return 1, f'[PIN] /basis/target/spec: unknown target {target_id}\n'
    nt_doc, TYPES, nt_lf_digest = _cached_node_types(onto)
    REQS = {r['id']: r for r in target['contract']['requirements']}
    POLARITY = build_polarity_map(checks, ws.quantities)
    OPEN_CANDIDATES = checks.get('open_means_primary_candidates', {})

    BLOCKING, MECH, concl, target_lf_digest = _cached_target_check(ws_state, target_id)

    def blocking_under(prefix):
        return [f for f in BLOCKING if f['path'] == prefix or f['path'].startswith(prefix + '.')]

    req_name = c['contract']['id']
    kind = c['objective']['kind']
    KIND = checks['kinds'][kind]
    terms = c['objective']['in_target_terms']
    obligations = c['obligations']
    parts = c['scope']['parts']
    meas = c['measurement']
    obs_by_id = {o['id']: o for o in obligations}
    arm_ids = [a['id'] for a in meas['arms']]
    undecided = {u['id']: u for u in c['open']['undecided']}
    needs = {n['id']: n for n in c['open']['needs']}
    optional = bool(terms.get('optional'))
    source_only = (c.get('delivery') or {}).get('mode') == 'source_only'
    if 'delivery' in c:
        for d_path, d_msg in delivery_problems(c['delivery']):
            bad('DELIVERY', d_path, d_msg)
    req_delivery = _request_delivery(req)
    if req_delivery:
        got_d = c.get('delivery')
        if not isinstance(got_d, dict):
            bad('DELIVERY', '/delivery', 'contract omits delivery block pinned by request')
        else:
            if 'mode' in req_delivery and got_d.get('mode') != req_delivery['mode']:
                bad('DELIVERY', '/delivery/mode', f'expected pinned delivery.mode {req_delivery["mode"]!r}, got {got_d.get("mode")!r}')
            if req_delivery.get('distinct') is True and got_d.get('distinct') is not True:
                bad('DELIVERY', '/delivery/distinct', f'expected pinned delivery.distinct=true, got {got_d.get("distinct")!r}')
            elif req_delivery.get('distinct') is False and got_d.get('distinct') not in (False, True):
                bad('DELIVERY', '/delivery/distinct', 'missing pinned delivery.distinct')
            rmin, rmax = req_delivery.get('min_deliveries'), req_delivery.get('max_deliveries')
            gmin, gmax = got_d.get('min_deliveries'), got_d.get('max_deliveries')
            if type(rmin) is int:
                if type(gmin) is not int or gmin < rmin:
                    bad('DELIVERY', '/delivery/min_deliveries', f'min_deliveries ({gmin!r}) weakens pinned request min_deliveries ({rmin})')
                if type(gmax) is int and gmax < rmin:
                    bad('DELIVERY', '/delivery/max_deliveries', f'max_deliveries ({gmax}) is below pinned request min_deliveries ({rmin})')
            if type(rmax) is int:
                if type(gmax) is not int or gmax > rmax:
                    bad('DELIVERY', '/delivery/max_deliveries', f'max_deliveries ({gmax!r}) exceeds pinned request max_deliveries ({rmax})')
                if type(gmin) is int and gmin > rmax:
                    bad('DELIVERY', '/delivery/min_deliveries', f'min_deliveries ({gmin}) exceeds pinned request max_deliveries ({rmax})')

    engine_name = c['subject']['engine']['name']
    revision = c['subject']['engine']['revision']
    norm_eng = engine_name.lower().replace('.', '-')
    inv_doc, inv_rev, map_doc = _cached_engine_pair(onto, engine_name, norm_eng, revision)
    INV_FRESH = bool(inv_doc and map_doc and rev_matches(revision, inv_rev))
    known_types = set(TYPES)
    REALISES = (
        {
            part['id']: [
                t
                for t in [map_doc.get('assignment', {}).get(part['id'])] + map_doc.get('also', {}).get(part['id'], [])
                if t in known_types
            ]
            for part in inv_doc.get('parts', [])
        }
        if INV_FRESH
        else {}
    )

    # --- PIN ---
    req_lf_digest = hashlib.sha256(req_raw.replace(b'\r\n', b'\n')).hexdigest()
    for bp, expected_dig, msg in (
        ('/basis/request/sha256', req_lf_digest, 'request digest mismatch'),
        ('/basis/target/sha256', target_lf_digest, 'target digest mismatch'),
        ('/basis/node_types/sha256', nt_lf_digest, 'node types digest mismatch'),
    ):
        if c['basis'][bp.split('/')[2]]['sha256'] != expected_dig:
            bad('PIN', bp, msg)
    if c['basis']['node_types']['draft'] != nt_doc['draft_version']:
        bad('PIN', '/basis/node_types/draft', f'expected {nt_doc["draft_version"]}')
    if c['basis']['target']['checked'] != concl:
        bad('PIN', '/basis/target/checked', f'so_check conclusion is now "{concl}"')

    # --- SOURCE & GROUNDING ---
    if c['objective']['request'] != req['description']:
        bad('SOURCE', '/objective/request', 'does not match request description')
    if c['subject']['engine']['repository'] != req['source']['repository'] or revision != req['source']['revision']:
        bad('SOURCE', '/subject/engine', 'engine repo/revision does not match request')
    if c['subject']['model']['description'] != target['given']['model']:
        bad('SOURCE', '/subject/model/description', 'does not match target given.model')
    if c['subject']['machine']['hardware'] != target['given']['hardware'] or c['subject']['machine']['environment'] != target['given']['environment']:
        bad('SOURCE', '/subject/machine', 'does not match target given hardware/environment')
    model_obj = ws.objects[target['given']['model']]
    hw_obj = ws.objects[target['given']['hardware']]
    env_obj = ws.objects.get(target['given'].get('environment')) or {}
    if (c['subject']['model'].get('profile') or {}) != exp_model_profile(model_obj):
        bad('SOURCE', '/subject/model/profile', 'model profile does not match pinned model ontology')
    if c['subject']['machine'].get('platform') != exp_platform(hw_obj, env_obj):
        bad('SOURCE', '/subject/machine/platform', 'platform summary does not match pinned hardware/environment ontology')
    if (c['subject'].get('target_boundary') or {}) != exp_target_boundary(target):
        bad('SOURCE', '/subject/target_boundary', 'target_boundary does not match pinned target boundary/interface')
    check_grounding(c, req, target, model_obj, hw_obj, revision, bad)

    wl = target['contract']['workload']
    if meas.get('workload') != {'from': f'{target_id}#contract.workload', 'status': wl.get('status', 'stated'), 'definition': wl['value']}:
        bad('SOURCE', '/measurement/workload', 'workload definition/status does not match pinned target')
    for rid, obs_entry in meas['observed'].items():
        r = REQS.get(rid)
        if not r:
            bad('SOURCE', f'/measurement/observed/{rid}', f'unknown target requirement {rid}')
            continue
        if obs_entry['quantity'] != r.get('quantity', 'behavior') or obs_entry['kind'] != r['kind']:
            bad('SOURCE', f'/measurement/observed/{rid}', 'quantity or kind differs from target requirement')
        exp_dir = {'lower': 'lower_is_better', 'higher': 'higher_is_better'}.get(POLARITY.get(r.get('quantity'), {}).get('better'), 'none')
        if obs_entry['polarity'] != exp_dir:
            bad('DIRECTION', f'/measurement/observed/{rid}/polarity', f'expected {exp_dir}')
        if (obs_entry.get('definition') or {}) != exp_obs_def(r, wl['value']):
            bad('SOURCE', f'/measurement/observed/{rid}/definition', f'operational definition of {rid} does not match pinned target')
        if obs_entry.get('status') != r.get('status'):
            bad('SOURCE', f'/measurement/observed/{rid}/status', f'status of {rid} does not match pinned target')
        exp_state = {}
        if 'candidates' in r:
            exp_state['candidates'] = [
                f'{x["value"]} {x["unit"]}' + (f' ({x["unit_basis"]})' if x.get('unit_basis') else '')
                for x in r['candidates']
            ]
        if 'value' in r and r['kind'] == 'pass_fail':
            exp_state['value'] = r['value']
            if 'unit' in r:
                exp_state['unit'] = r['unit']
        uid = f'U-{rid}'
        if blocking_under('contract.requirements.' + rid) and any(uid in held(o['verdict']) for o in obligations):
            exp_state['undecided'] = uid
        if (obs_entry.get('state') or {}) != exp_state:
            bad('SOURCE', f'/measurement/observed/{rid}/state', f'state of {rid} does not match pinned target')

    rc = req.get('constraints') or {}
    g_ec = req['grounding'].get('execution_constraints') if isinstance(req.get('grounding'), dict) and isinstance(req['grounding'].get('execution_constraints'), dict) else {}
    exp_ec = {k: (list(rc[k]) if k == 'allowed_effects' else dict(rc[k])) for k in ('allowed_effects', 'budget') if k in rc}
    for key in ('dimension_shape', 'parent_winner'):
        if key in rc:
            exp_ec[key] = rc[key]
        elif key in g_ec:
            exp_ec[key] = g_ec[key]
    if req.get('notes'):
        exp_ec['operational_notes'] = list(req['notes'])
    if c.get('execution_constraints') != (exp_ec or None):
        bad('SOURCE', '/execution_constraints', 'execution_constraints must match request constraints/notes exactly')
    if isinstance(c.get('execution_constraints'), dict):
        if 'dimension_shape' in c['execution_constraints'] and (ds_err := dimension_shape_error(c['execution_constraints']['dimension_shape'])):
            bad('SHAPE', '/execution_constraints/dimension_shape', ds_err)
        if 'parent_winner' in c['execution_constraints'] and (pw_err := parent_winner_error(c['execution_constraints']['parent_winner'])):
            bad('SHAPE', '/execution_constraints/parent_winner', pw_err)
    exp_ws_res = req.get('workspace_resources') or None
    if c.get('workspace_resources') != exp_ws_res:
        bad('SOURCE', '/workspace_resources', 'workspace_resources does not match request.json')
    req_cd = exp_ws_res.get('code_dir') if isinstance(exp_ws_res, dict) else None
    exp_lw = (
        {
            'resource_id': req_cd['id'],
            'dirty': bool(req_cd.get('dirty', False)),
            **({'changed_files_count': int(req_cd['changed_files_count'])} if 'changed_files_count' in req_cd else {}),
        }
        if req_cd
        else None
    )
    if c['subject']['engine'].get('local_workspace') != exp_lw:
        bad('SOURCE', '/subject/engine/local_workspace', 'local_workspace does not match request workspace_resources.code_dir')
    expected_description = (
        f'described at pinned revision ({inv_rev[:8]})'
        if INV_FRESH
        else (f'stale (stored description is at {inv_rev[:8]}, pinned is {revision[:8]})' if inv_rev else 'no stored engine description')
    )
    local_unverified = bool(req_cd and (not req_cd.get('is_git') or req_cd.get('dirty')))
    if local_unverified:
        expected_description += ' + local uncommitted drift (unverified)' if req_cd['is_git'] else ' + unversioned local snapshot (unverified)'
        if needs.get('N-local-diff', {}).get('need') != 'description' or needs.get('N-local-diff', {}).get('met') is not False:
            bad('SCOPE_HONESTY', '/open/needs/N-local-diff', 'unverified workspace requires an open description need')
        if c['scope'].get('acted_through_status') != 'omitted: local code_dir has unverified changes (requires N-local-diff)':
            bad('SCOPE_HONESTY', '/scope/acted_through_status', 'local workspace requires inspection before deriving acted_through')
    if c['subject']['engine']['description_status'] != expected_description:
        bad('SOURCE', '/subject/engine/description_status', f'expected "{expected_description}"')

    datasets = (req.get('workspace_resources') or {}).get('datasets', [])
    bindings = {ds['satisfies_need']: ds for ds in datasets if ds.get('satisfies_need')}
    dataset_ids = Counter(ds['id'] for ds in datasets)
    claims = Counter(ds['satisfies_need'] for ds in datasets if ds.get('satisfies_need'))
    need_ids = Counter(n['id'] for n in c['open']['needs'])
    dataset_by_id = {ds['id']: ds for ds in datasets}
    qualification_counts = Counter()
    for i, ob in enumerate(obligations):
        src = ob['from']
        if src.get('origin') != 'request' or src.get('field') != 'workspace_resources.datasets':
            continue
        path, rid = f'/obligations/{i}', src.get('item')
        ds = dataset_by_id.get(rid)
        if ds is None:
            bad('SOURCE', path + '/from/item', f'unknown request dataset {rid!r}')
            continue
        qualification_counts[rid] += 1
        need = needs.get(ds.get('satisfies_need'), {})
        if (
            ds.get('usage_scope') != 'production_candidate'
            or need.get('need') != 'input'
            or need.get('supplied') != {'resource_id': rid, 'status': 'needs_qualification'}
        ):
            bad('SCOPE_HONESTY', path, f'{rid} is not bound to an input pending qualification')
        elif ob['form'] != 'invariant' or ob['judged_by'] != 'inspection' or 'rule' not in ob['verdict']:
            bad('SOURCE', path, f'{rid} requires a qualification invariant with an inspection rule')
        elif ob.get('depends_on') or ob['id'] not in _O_ID_RE.findall(need['settled_by']):
            bad('DEPENDENCY', path, f'{rid} requires an independent qualification referenced by its input')
    for nid, ds in bindings.items():
        if dataset_ids[ds['id']] != 1 or claims[nid] != 1 or need_ids[nid] != 1:
            bad('SOURCE', '/open/needs', f'{nid} requires exactly one matching request dataset and one open need')
    for i, need in enumerate(c['open']['needs']):
        nid, path, ds = need['id'], f'/open/needs/{i}', bindings.get(need['id'])
        supplied_input = ds is not None or 'supplied' in need
        if need['met'] is True and (supplied_input or nid != 'N-baseline'):
            bad('SCOPE_HONESTY', path + '/met', f'{nid} must remain unmet at compilation')
        if supplied_input and (
            need['need'] != 'input'
            or nid in ('N-baseline', 'N-desc', 'N-local-diff')
            or nid.startswith(('N-inst-', 'N-mech-'))
        ):
            bad('SCOPE_HONESTY', path, f'dataset cannot bind non-input need {nid}')
        if not ds:
            if 'supplied' in need:
                bad('SOURCE', path + '/supplied', f'no request dataset binds {nid}')
            continue
        sc = ds.get('usage_scope', 'smoke_only')
        status = 'needs_qualification' if sc == 'production_candidate' else sc
        if need.get('supplied') != {'resource_id': ds['id'], 'status': status}:
            bad('SOURCE', path + '/supplied', f'expected dataset {ds["id"]} with status {status}')
        if status == 'needs_qualification' and qualification_counts[ds['id']] != 1:
            bad('SOURCE', '/obligations', f'{ds["id"]} requires exactly one runtime qualification by inspection')

    if rests := c['objective'].get('rests_on'):
        mid = rests['mechanism']
        if mid not in MECH:
            bad('SOURCE', '/objective/rests_on/mechanism', f'unknown mechanism {mid}')
        else:
            verdict, rows = MECH[mid]
            if rests['on_this_target'] != verdict:
                bad('SOURCE', '/objective/rests_on/on_this_target', f'so_check says "{verdict}"')
            unk_texts = {t for s, t, _, _ in rows if s == 'unknown'}
            if unk_texts != {u['text'] for u in rests['unknown_preconditions']}:
                bad('SOURCE', '/objective/rests_on/unknown_preconditions', f'expected unknown preconditions {sorted(unk_texts)}')
            for u in rests['unknown_preconditions']:
                if u['need'] not in needs:
                    bad('DEPENDENCY', '/objective/rests_on/unknown_preconditions', f'missing need {u["need"]}')

    # --- Parts & SCOPE_HONESTY ---
    changed = [p['node_type'] for p in parts if p['role'] == 'changed']
    relied = [p['node_type'] for p in parts if p['role'] == 'relied_on']
    seen_parts = set()
    for i, p in enumerate(parts):
        path = f'/scope/parts/{i}'
        if p['node_type'] in seen_parts:
            bad('SCOPE_HONESTY', path + '/node_type', f'duplicate node_type {p["node_type"]} in scope.parts')
        seen_parts.add(p['node_type'])
        t = TYPES.get(p['node_type'])
        if t is None:
            bad('SOURCE', path + '/node_type', f'unknown node type {p["node_type"]}')
            continue
        if p.get('meaning') != t.get('summary'):
            bad('SOURCE', path + '/meaning', f'meaning does not match draft {nt_doc["draft_version"]} summary of {t["id"]}')
        if 'in_engine' in p and not INV_FRESH:
            bad('SCOPE_HONESTY', path + '/in_engine', f'cannot assert in_engine from stale inventory {inv_rev} for pinned {revision[:8]}')
        if INV_FRESH:
            exp_ie = [e for e, ts in REALISES.items() if p['node_type'] in ts]
            if p.get('in_engine') != exp_ie:
                bad('SCOPE_HONESTY', path + '/in_engine', f'in_engine mismatch for {p["node_type"]} at {inv_rev[:8]}: expected {exp_ie}, got {p.get("in_engine")}')
        if p['role'] == 'acted_through' and not INV_FRESH:
            bad('SCOPE_HONESTY', path, f'cannot assert acted_through from stale inventory {inv_rev} for pinned {revision[:8]}')
        if p['role'] == 'acted_through' and local_unverified:
            bad('SCOPE_HONESTY', path, 'cannot assert acted_through from an unverified local workspace')
        if p['role'] != 'changed' and ('change' in p or 'stays' in p):
            bad('SOURCE', path, 'only a changed part may have change/stays')
        ch, st = p.get('change') or {}, p.get('stays') or {}
        if 'form_added' in ch and ch['form_added'] not in t.get('forms', []):
            bad('SOURCE', path + '/change/form_added', f'"{ch["form_added"]}" not in forms of {t["id"]}')
        for fld in ('takes', 'gives', 'owns_state'):
            if fld in ch and not any(ch[fld] in x for x in t.get(fld, [])):
                bad('SOURCE', path + f'/change/{fld}', f'"{ch[fld]}" not in {fld} of {t["id"]}')
        for fm in st.get('forms', []):
            if fm not in t.get('forms', []):
                bad('SOURCE', path + '/stays/forms', f'"{fm}" not in forms of {t["id"]}')
        for choice in st.get('choices', []):
            if choice not in [x['what'] for x in t.get('choices', [])]:
                bad('SOURCE', path + '/stays/choices', f'"{choice}" not in choices of {t["id"]}')
        if 'because_quote' in st and squash(st['because_quote']) not in squash(req['description']):
            bad('SOURCE', path + '/stays/because_quote', 'quote not found in request description')

    EXPECTED_THROUGH = set()
    if INV_FRESH and not local_unverified and KIND['engine_changed'] and changed:
        for tid in changed:
            if TYPES.get(tid, {}).get('indirect_effect'):
                for ep, ts in REALISES.items():
                    if tid in ts:
                        EXPECTED_THROUGH.update(ts)
                        for g in next(x for x in inv_doc['parts'] if x['id'] == ep).get('gives', []):
                            EXPECTED_THROUGH.update(REALISES.get(g['to'], []))
        exp_acted = sorted(EXPECTED_THROUGH - set(changed) - set(relied))
        got_acted = sorted(p['node_type'] for p in parts if p['role'] == 'acted_through')
        if got_acted != exp_acted:
            bad('SCOPE_HONESTY', '/scope/parts', f'acted_through parts mismatch at {inv_rev[:8]}: expected {exp_acted}, got {got_acted}')
        at_s = str(c['scope'].get('acted_through_status', ''))
        if 'unknown until N-desc' in at_s or inv_rev[:8] not in at_s:
            bad('SCOPE_HONESTY', '/scope/acted_through_status', f'fresh inventory ({inv_rev[:8]}) must report derived acted_through_status, got "{at_s}"')
    if KIND['engine_changed'] and not INV_FRESH and 'N-desc' not in needs:
        bad('SCOPE_HONESTY', '/open/needs', f'engine_changed contract with stale inventory ({inv_rev} != {revision[:8]}) must carry N-desc')
    if KIND['engine_changed'] and INV_FRESH and 'N-desc' in needs:
        bad('SCOPE_HONESTY', '/open/needs/N-desc', f'inventory at {inv_rev[:8]} matches pinned {revision[:8]}; do not attach N-desc (use N-local-diff for local uncommitted/unversioned drift)')
    if c['scope']['means'] == 'open':
        if c['scope'].get('changed_parts') != 'open':
            bad('KIND', '/scope/changed_parts', 'open means requires changed_parts: open')
        if changed:
            bad('SCOPE_HONESTY', '/scope/parts', 'open means cannot pre-name changed parts')
        aim_check_ids = list(terms['requirements']) if terms.get('requirements') else ([terms['aims_at']] if terms.get('aims_at') else [])
        seen_locked = set()
        for aim_id in aim_check_ids:
            if aim_req := REQS.get(aim_id):
                qty = aim_req.get('quantity')
                for nt in OPEN_CANDIDATES.get(qty, []):
                    if nt in relied and (nt, qty) not in seen_locked:
                        seen_locked.add((nt, qty))
                        bad('SCOPE_HONESTY', '/scope/parts', f'{nt} is a primary candidate to change for {qty}; do not lock it as relied_on under open means')
    if (kind == 'change') != bool(changed):
        bad('KIND', '/scope/parts', 'change contracts name >=1 changed part; other kinds name none')

    # --- COMPARABLE ---
    has_grounded_delivery = bool(isinstance(req.get('grounding'), dict) and req['grounding'].get('delivery'))
    arm_u_refs, solo_arms, role_tagged = check_arms_block(
        c, meas, KIND, checks, optional, undecided, bad, has_grounded_delivery=has_grounded_delivery
    )
    allow_solo = bool(
        KIND.get('allow_solo_on_arms_when_multi_change')
        and optional
        and len(terms.get('changes', [])) > 1
        and not role_tagged
        and not has_grounded_delivery
    )
    baseline_arm_ids = compute_baseline_arm_ids(meas['arms'])
    has_stock_policy = bool(meas.get('stock_report_ref') and meas.get('shared_stock_policy'))

    def screen_ev(ev, req_ids):
        build, under = str(ev.get('engine_build_digest', '')), ev.get('measured_under') or {}
        tokens, fails = _HEX_TOK_RE.findall(build), []
        if engine_name.lower() not in build.lower():
            fails.append('engine')
        if not any(rev_matches(revision, t) for t in tokens):
            fails.append('revision')
        if under.get('model') != target['given']['model']:
            fails.append('model')
        if under.get('hardware') != target['given']['hardware'] or under.get('environment') != target['given']['environment']:
            fails.append('machine')
        if not ({v.split('#')[1] for v in ev.get('verifies') or [] if v.startswith(target_id + '#')} & set(req_ids)):
            fails.append('requirement')
        if not (under.get('resolved_settings') or ev.get('resolved_settings')):
            fails.append('settings')
        return fails

    obs_req_keys = list(meas['observed'])
    comp_ids = [eid for eid, ev in ws_state['ev_by_id'].items() if not screen_ev(ev, obs_req_keys)]
    ref_ev = meas['reference_evidence']
    stock_evidence = stock_evidence_description(meas.get('stock_report_ref')) if has_stock_policy else None
    if has_stock_policy and 'N-baseline' in needs and not needs['N-baseline']['met']:
        bad('COMPARABLE', '/open/needs/N-baseline/met', 'the shared stock policy supplies the baseline evidence route')
    if has_stock_policy and not isinstance(ref_ev, list) and ref_ev != stock_evidence:
        bad('COMPARABLE', '/measurement/reference_evidence', 'must identify the supplied stock report')
    comparable = isinstance(ref_ev, list) and bool(set(ref_ev).intersection(comp_ids))
    if needs.get('N-baseline', {}).get('met') and not (comparable or (stock_evidence and ref_ev == stock_evidence)):
        bad('SCOPE_HONESTY', '/open/needs/N-baseline/met', 'met baseline requires comparable reference evidence')
    if isinstance(ref_ev, list):
        for eid in ref_ev:
            if eid not in comp_ids:
                bad('COMPARABLE', '/measurement/reference_evidence', f'{eid} is not comparable under all 6 conditions')
    elif comp_ids:
        bad('COMPARABLE', '/measurement/reference_evidence', f'comparable evidence exists and was omitted: {comp_ids}')

    LINKED_UNCOMPUTED = linked_uncomputed_reqs(target, POLARITY)

    used_u, used_n, used_arms, used_reqs, used_parts = set(), set(), set(), set(), set()
    by_item, needs_baseline_any = {}, False

    for i, o in enumerate(obligations):
        p, f, v = f'/obligations/{i}', o['from'], o['verdict']
        item = f.get('item') or ('AIM' if f.get('origin') == 'target_requirement' and f.get('as') == 'aim' else None)
        by_item.setdefault(item, []).append(o)
        if 'changes only the parts' in (o['statement'] + ' ' + str(v)).lower() or 'changes nothing else of the parts' in o['statement'].lower():
            bad('SCOPE_HONESTY', p, 'do not use unjudgeable "changes only the parts named in scope" rule; use observable build/test/parity criteria')
        if o['judged_by'] == 'review':
            if 'rule' in v:
                bad('INSTRUMENT', p + '/verdict', 'judged_by: review cannot carry an automated verdict.rule; use verdict.opinion')
            if o['form'] != 'report':
                bad('INSTRUMENT', p + '/form', 'code review opinions must use form: report')
        if 'opinion' in v and o['judged_by'] != 'review':
            bad('INSTRUMENT', p + '/judged_by', 'verdict.opinion must use judged_by: review')
        for w in held(v):
            used_u.add(w)
            if w not in undecided:
                bad('SOURCE', p + '/verdict/withheld', f'undeclared undecided item {w}')
        for uid in sorted(set(_U_ID_RE.findall(json.dumps({'statement': o.get('statement', ''), 'observe': o.get('observe', ''), 'verdict': v}, ensure_ascii=False)))):
            if uid not in undecided:
                bad('SOURCE', p, f'undeclared undecided item {uid} referenced in obligation')
        if u_in_rule := sorted(set(_U_ID_RE.findall(str(v.get('rule', ''))))):
            bad('BINDING', p + '/verdict/rule', f'verdict.rule cites undecided item(s) {u_in_rule}; use verdict.withheld instead')
        deps = o.get('depends_on', [])
        for d in deps:
            if d.startswith('N-'):
                used_n.add(d)
                if d not in needs:
                    bad('DEPENDENCY', p + '/depends_on', f'undeclared need {d}')
                elif re.search(r'\b' + re.escape(o['id']) + r'\b', str(needs[d].get('settled_by', ''))):
                    bad('DEPENDENCY', p + '/depends_on', f'{o["id"]} depends on {d}, which is settled by {o["id"]} itself')
            elif d.startswith('O'):
                if d not in obs_by_id:
                    bad('DEPENDENCY', p + '/depends_on', f'undeclared obligation {d}')
                if d == o['id']:
                    bad('DEPENDENCY', p + '/depends_on', 'self-dependency')
        for ri in _N_INST_RE.findall(str(v.get('instrument', ''))):
            if ri not in deps:
                bad('INSTRUMENT', p + '/depends_on', f'verdict.instrument cites {ri} but depends_on omits it')
        for arm in o.get('arms', []):
            used_arms.add(arm)
            if arm not in arm_ids:
                bad('SOURCE', p + '/arms', f'unknown arm {arm}')
        o_reqs = obligation_referenced_reqs(o, REQS)
        for rid in o_reqs:
            used_reqs.add(rid)
            if rid not in meas['observed']:
                bad('COVER', p, f'references {rid} which is not in measurement.observed')
            if rid in LINKED_UNCOMPUTED and not any(
                d.startswith('N-')
                and needs.get(d, {}).get('need') == 'instrument'
                and needs[d].get('for_requirement') == LINKED_UNCOMPUTED[rid]
                for d in deps
            ):
                bad(
                    'INSTRUMENT',
                    p + '/depends_on',
                    f'uses {rid} (requires instrument for {LINKED_UNCOMPUTED[rid]}) without depending on an instrument need for {LINKED_UNCOMPUTED[rid]}',
                )
        compares_base = obligation_compares_baseline(o, kind, baseline_arm_ids)
        if compares_base and not isinstance(ref_ev, list) and not has_stock_policy:
            needs_baseline_any = True
            if 'N-baseline' not in deps:
                bad('COMPARABLE', p + '/depends_on', 'compares against reference/baseline with no comparable reference_evidence, so depends_on must include N-baseline')
        if o['form'] == 'bound':
            b, rel, bb = o['bound'], o['bound']['relation'], o['bound']['basis']
            exp_basis = expected_bound_basis(rel)
            if exp_basis and bb != exp_basis:
                bad('DIRECTION', p + '/bound', f'relation {rel} must have basis: {exp_basis}')
            rmeta = REQS.get(f.get('requirement'), {}) if f.get('origin') == 'target_requirement' else {}
            if b.get('quantity') and rmeta.get('quantity') and b['quantity'] != rmeta['quantity']:
                bad('SOURCE', p + '/bound/quantity', f'bound quantity {b["quantity"]!r} does not match pinned requirement quantity {rmeta["quantity"]!r}')
            qn = b.get('quantity') or rmeta.get('quantity')
            is_beh = bool(rmeta) and not rmeta.get('quantity')
            if qn and qn in POLARITY:
                pol = POLARITY[qn]
                if rel == 'holds':
                    bad('DIRECTION', p + '/bound/relation', f'numeric quantity {qn} cannot use boolean relation holds')
                if pol['better'] == 'lower' and rel in ('at_least', 'above_ref'):
                    bad('DIRECTION', p + '/bound/relation', f'{qn} is lower-is-better; relation {rel} is inverted')
                if pol['better'] == 'higher' and rel in ('at_most', 'below_ref'):
                    bad('DIRECTION', p + '/bound/relation', f'{qn} is higher-is-better; relation {rel} is inverted')
            elif is_beh and rel != 'holds':
                bad('DIRECTION', p + '/bound/relation', f'behavior requirement {f.get("requirement")} must use boolean relation holds (not {rel})')
            if kind == 'change' and f.get('origin') == 'target_requirement' and not is_beh and bb != 'relative_to_ref':
                bad('BINDING', p + '/bound/basis', f'target_requirement bound on {f.get("requirement")} in a change contract must be relative_to_ref')
            if rmeta:
                _check_numeric_bound(o, p, f.get('requirement'), rmeta, ws.quantities, bad)
        if f['origin'] == 'target_requirement':
            rid = f.get('requirement')
            if rid not in REQS:
                bad('SOURCE', p + '/from/requirement', f'unknown requirement {rid}')
            else:
                r = REQS[rid]
                aimed = f.get('as') == 'aim' or rid == terms.get('aims_at') or rid in (terms.get('requirements') or [])
                if r['kind'] == 'report' and o['form'] != 'report' and not aimed and not (o['form'] == 'bound' and o['bound']['basis'] == 'relative_to_ref'):
                    bad('BINDING', p + '/form', f'{rid} is report-only in target; cannot impose an absolute verdict unless aimed')
                blocked = blocking_under('contract.requirements.' + rid)
                if o['form'] == 'bound' and o['bound']['basis'] == 'absolute':
                    if blocked and 'rule' in v:
                        bad('BINDING', p + '/verdict', f'absolute rule given on undecided target requirement {rid}')
                    if blocked and 'withheld' in v and not ({a for w in held(v) if w in undecided for a in undecided[w]['about']} & {blk['path'] for blk in blocked}):
                        bad('BINDING', p + '/verdict/withheld', f'withheld items do not cover blocking paths of {rid}')
                if kind == 'improve' and f.get('as') == 'aim' and r.get('quantity') == 'memory_budget':
                    for ctx_id, ctx in REQS.items():
                        if ctx.get('quantity') == 'context_length' and blocking_under(f'contract.requirements.{ctx_id}') and f'U-{ctx_id}' not in held(v):
                            bad('BINDING', p + '/verdict/withheld', f'aim on {rid} must also be withheld on U-{ctx_id}')
        if 'quote' in f and squash(f['quote']) not in squash(req['description']):
            src_obj = (
                REQS.get(f.get('requirement'), {})
                if f['origin'] == 'target_requirement'
                else (TYPES.get(f.get('part'), {}) if f['origin'] == 'node_type_rule' else {})
            )
            if not any(squash(f['quote']) in squash(val) for _, val in strings(src_obj)):
                bad('SOURCE', p + '/from/quote', 'quote not found in its cited source')
        if f['origin'] == 'request' and 'field' in f:
            node = req
            try:
                for step in (f['field'].split('/') if '/' in f['field'] or f['field'] in req else f['field'].split('.')):
                    node = node[int(step)] if isinstance(node, list) else node[step]
            except (KeyError, IndexError, ValueError, TypeError):
                bad('SOURCE', p + '/from/field', f'request has no field {f["field"]}')
        if f['origin'] == 'node_type_rule' and f.get('item') != 'MUST-DECLARED':
            part_id = f.get('part')
            used_parts.add(part_id)
            if o['statement'] not in [r['rule'] for r in TYPES.get(part_id, {}).get('rules', []) if r['strength'] == 'must']:
                bad('MUST', p + '/statement', f'not a verbatim must-rule of {part_id}')
            if o['form'] != 'report' or o['judged_by'] != 'review' or 'opinion' not in v:
                bad('MUST', p, 'must-rule must be form: report, judged_by: review, verdict.opinion')
        if f['origin'] == 'output_level':
            floor, lv = so_check.contract_floor(target), o.get('levels') or {}
            if floor is None and 'rule' in v:
                bad('BINDING', p + '/verdict', 'cannot give rule on output_level while allowed_transformations is UNSET')
            if floor is not None and 'withheld' in v and (
                'U-allowed' in held(v)
                or any('allowed_transformations' in a for w in held(v) if w in undecided for a in undecided[w].get('about', []))
            ):
                bad('BINDING', p + '/verdict', f'target allows {floor}; do not withhold')
            if KIND['means'] == 'named' and local_unverified:
                if lv != {'status': 'unbounded until N-local-diff (local code_dir is unverified)'}:
                    bad('LEVEL', p + '/levels', 'unverified code_dir cannot establish an output-level bound')
            elif KIND['means'] == 'named' and not INV_FRESH:
                if 'can_reach' in lv or 'through' in lv or 'unbounded until N-desc' not in str(lv.get('status', '')):
                    bad('LEVEL', p + '/levels', f'stale inventory ({inv_rev} != {revision[:8]}): output_level cannot assert can_reach/through')
            elif KIND['means'] == 'named' and INV_FRESH:
                exp_th = sorted(EXPECTED_THROUGH - set(changed))
                exp_rc = [
                    x
                    for x in [el['id'] for el in nt_doc['effect_levels']]
                    if any(x in TYPES[t]['effect_on_output'] for t in changed + exp_th if t in TYPES)
                ]
                if 'unbounded until N-desc' in str(lv.get('status', '')) or inv_rev[:8] not in str(lv.get('status', '')):
                    bad('LEVEL', p + '/levels/status', f'fresh inventory ({inv_rev[:8]}): levels.status must cite {inv_rev[:8]}')
                if lv.get('through') != exp_th:
                    bad('LEVEL', p + '/levels/through', f'expected through {exp_th}, got {lv.get("through")}')
                if lv.get('can_reach') != exp_rc:
                    bad('LEVEL', p + '/levels/can_reach', f'expected can_reach {exp_rc}, got {lv.get("can_reach")}')
            elif KIND['means'] == 'open' and ('can_reach' in lv or 'through' in lv or 'open until' not in str(lv.get('status', ''))):
                bad('LEVEL', p + '/levels', 'open means output_level cannot pre-assert can_reach/through')

    # --- DEPENDENCY DAG ---
    def obs_parents(oid):
        o = obs_by_id[oid]
        pid = (o.get('deliverable') or {}).get('part_of')
        return [(d, False) for d in o.get('depends_on', []) if d.startswith('O')] + ([(pid, True)] if pid else [])

    bad_part_of, visiting, visited = set(), set(), set()
    for o in obligations:
        if (pid := (o.get('deliverable') or {}).get('part_of')) and pid not in obs_by_id:
            bad('DEPENDENCY', f'/obligations/{o["id"]}/deliverable/part_of', f'part_of references unknown obligation {pid}')
            bad_part_of.add(o['id'])

    def dfs(oid, src_oid=None, via_part_of=False):
        if oid in visiting:
            path = f'/obligations/{src_oid}/deliverable/part_of' if (via_part_of and src_oid) else f'/obligations/{oid}'
            msg = f'part_of cycle involving {oid}' if (via_part_of and src_oid) else 'dependency cycle detected'
            bad('DEPENDENCY', path, msg)
            return
        if oid in visited or oid not in obs_by_id:
            return
        visiting.add(oid)
        for pid, is_po in obs_parents(oid):
            dfs(pid, oid, is_po)
        visiting.remove(oid)
        visited.add(oid)

    for oid in obs_by_id:
        dfs(oid)

    def reachable_obs(oid):
        seen, stack = set(), [pid for pid, _ in obs_parents(oid)]
        while stack:
            cur = stack.pop()
            if cur not in seen and cur in obs_by_id:
                seen.add(cur)
                stack.extend(pid for pid, _ in obs_parents(cur))
        seen.discard(oid)
        return seen

    src_ids = {o['id'] for o in obligations if (o.get('deliverable') or {}).get('kind') == 'source_change'}
    bld_ids = {
        o['id']
        for o in obligations
        if (o.get('deliverable') or {}).get('kind') == 'build' and (o.get('deliverable') or {}).get('named') != 'clean_rebuild'
    }
    for o in obligations:
        dk = (o.get('deliverable') or {}).get('kind')
        if dk not in ('build', 'evidence'):
            continue
        anc = reachable_obs(o['id'])
        if dk == 'build' and (o.get('deliverable') or {}).get('named') != 'clean_rebuild' and src_ids and not (anc & src_ids):
            bad('DEPENDENCY', f'/obligations/{o["id"]}/depends_on', f'build obligation must depend on source_change {sorted(src_ids)}')
        if dk == 'evidence' and o['id'] not in bad_part_of:
            if bld_ids and not (anc & bld_ids):
                bad('DEPENDENCY', f'/obligations/{o["id"]}/depends_on', f'evidence obligation must depend on build {sorted(bld_ids)}')
            elif not bld_ids and source_only and src_ids and not (anc & src_ids):
                bad('DEPENDENCY', f'/obligations/{o["id"]}/depends_on', f'evidence obligation must depend on source_change {sorted(src_ids)} in source_only mode')

    # --- KIND ---
    aimed_ids = list(terms['requirements']) if terms.get('requirements') else ([terms['aims_at']] if terms.get('aims_at') else [])
    for entry in KIND['owes']:
        when = entry.get('when')
        if when is not None and when not in {'optional', 'not_optional', 'not_source_only'}:
            raise ValueError(f'unknown checks.yaml when condition: {when!r}')
        if (when == 'optional' and not optional) or (when == 'not_optional' and optional):
            continue
        met_by = by_item.get(entry['item'], [])
        targets_for_per = {
            'aimed_requirement': aimed_ids,
            'delivery_item': [d['item'] for d in (target.get('delivery') or {}).get('deliverables', [])],
        }.get(entry.get('per'), [None])
        for one in targets_for_per:
            fit = [
                o
                for o in met_by
                if (one is None or o['from'].get('requirement') == one or (o.get('deliverable') or {}).get('named') == one)
                and arms_fit(entry.get('arms'), o.get('arms', []), meas, role_tagged)
            ]
            if not fit:
                if when == 'not_source_only' and source_only:
                    continue
                hint = (
                    f' Add a bound on {one} with from: {{origin: target_requirement, requirement: {one}, as: aim}}, '
                    f'or, if the request only keeps {one} rather than improving it, remove {one} from '
                    f'objective.in_target_terms.requirements and bind it with as: guard.'
                    if entry.get('per') == 'aimed_requirement' and one
                    else ''
                )
                bad('KIND', '/obligations', f'{kind} owes {entry["item"]}{" for " + one if one else ""}: {entry["says"].rstrip(".") + ("." if hint else "")}{hint}')
                continue
            for o in fit:
                if o['form'] != entry['form']:
                    bad('KIND', f'/obligations/{o["id"]}/form', f'{entry["item"]} requires form {entry["form"]}')
                if 'deliverable' in entry and (o.get('deliverable') or {}).get('kind') != entry['deliverable']:
                    bad('KIND', f'/obligations/{o["id"]}/deliverable/kind', f'{entry["item"]} requires deliverable kind {entry["deliverable"]}')
                if entry.get('arms') and not arms_fit(entry['arms'], o.get('arms', []), meas, role_tagged):
                    bad('KIND', f'/obligations/{o["id"]}/arms', f'{entry["item"]} requires arms {entry["arms"]}')
                if entry.get('quotes_request') and ('quote' not in o['from'] or squash(o['from']['quote']) not in squash(req['description'])):
                    bad('KIND', f'/obligations/{o["id"]}/from/quote', f'{entry["item"]} must quote the request')

    if ev_obs := by_item.get('EVIDENCE', []):
        if len(arm_ids) > 1 and (miss_arms := [a for a in arm_ids if a not in {arm for o in ev_obs for arm in o.get('arms', [])}]):
            bad('KIND', '/obligations', f'EVIDENCE obligation(s) must cover all declared arms; missing {miss_arms}')
        if miss_reqs := [rid for rid in meas['observed'] if rid not in {rid for o in ev_obs for rid in (o.get('deliverable') or {}).get('verifies', [])}]:
            bad('KIND', '/obligations', f'EVIDENCE deliverable.verifies must collectively cover all observed requirements; missing {miss_reqs}')
    if kind != 'characterize':
        for rid in meas['observed']:
            if REQS[rid]['kind'] == 'pass_fail' and not any(
                o['form'] == 'bound' and o['from'].get('origin') == 'target_requirement' and o['from'].get('requirement') == rid
                for o in obligations
            ):
                bad('BINDING', '/obligations', f'observed pass_fail requirement {rid} cannot be downgraded to report-only on a {kind} contract')

    asks_alone = bool(_ASKS_ALONE_RE.search(req['description']))
    if allow_solo and asks_alone and len(solo_arms) != len(terms.get('changes', [])):
        bad('KIND', '/measurement/arms', f'multi-change request asking for independent/alone activation needs {len(terms.get("changes", []))} solo on-* arms, found {len(solo_arms)}')
    if solo_arms:
        arm_by_id, matched_parts = {a['id']: a for a in meas['arms']}, set()
        for s_arm in solo_arms:
            sb = [o for o in obligations if o['form'] == 'bound' and s_arm in o.get('arms', []) and 'off' in o.get('arms', [])]
            if not sb:
                bad('KIND', '/obligations', f'solo arm {s_arm} must have a bound obligation distinguishing {s_arm} from off')
            ps = _SOLO_SPLIT_RE.split(arm_by_id[s_arm]['settings'], maxsplit=1)[0]
            pst = ' '.join(_SOLO_STMT_SPLIT_RE.split(o['statement'], maxsplit=1)[0] for o in sb)
            hp = [nt for nt in changed if nt in (ps + ' ' + pst)]
            if len(hp) != 1:
                bad('KIND', '/measurement/arms', f'solo arm {s_arm} must map 1-to-1 to one changed node type in {changed}, matched {hp}')
            elif hp[0] in matched_parts:
                bad('KIND', '/measurement/arms', f'duplicate solo arm mapping to changed node type {hp[0]}')
            else:
                matched_parts.add(hp[0])
        if allow_solo and asks_alone and set(changed) - matched_parts:
            bad('KIND', '/measurement/arms', f'changed node type(s) {sorted(set(changed) - matched_parts)} lack a corresponding solo on-* arm')
        for rid in sorted({o['from']['requirement'] for o in obligations if o['from'].get('origin') == 'target_requirement' and o['form'] == 'bound'}):
            if miss_g := [sa for sa in solo_arms if sa not in {a for o in obligations if o['from'].get('requirement') == rid and o['form'] == 'bound' for a in o.get('arms', [])}]:
                bad('KIND', '/obligations', f'solo arm(s) {miss_g} are not covered by target guard on {rid}')
        if miss_lvl := [sa for sa in solo_arms if sa not in {a for o in obligations if o['from'].get('origin') == 'output_level' for a in o.get('arms', [])}]:
            bad('KIND', '/obligations', f'solo arm(s) {miss_lvl} are not covered by output_level equivalence obligation')

    # --- MUST, LEVEL & BASELINE ---
    if KIND['engine_changed']:
        for tid in changed + relied:
            for r in TYPES.get(tid, {}).get('rules', []):
                if r['strength'] == 'must' and not any(
                    o['from'].get('origin') == 'node_type_rule' and o['from'].get('part') == tid and o['statement'] == r['rule']
                    for o in obligations
                ):
                    bad('MUST', '/obligations', f'missing must-rule of {tid}')
        if KIND['means'] == 'open' and 'MUST-DECLARED' not in by_item:
            bad('MUST', '/obligations', 'open means requires MUST-DECLARED obligation')
        ol_obs = [o for o in obligations if o['from']['origin'] == 'output_level']
        if not ol_obs:
            bad('LEVEL', '/obligations', 'engine_changed contract needs at least 1 output_level obligation')
        elif len(ol_obs) > 1:
            seen_regimes = set()
            for o in ol_obs:
                regime_key = (
                    o.get('level'),
                    o['from'].get('item'),
                    o['from'].get('requirement'),
                    tuple(sorted(o.get('arms') or [])),
                )
                if regime_key in seen_regimes:
                    bad(
                        'LEVEL',
                        f'/obligations/{o["id"]}',
                        'duplicate output_level regime; multiple output_level obligations must cover distinct correctness regimes (differing by level, from.item/requirement, or arms)',
                    )
                    break
                seen_regimes.add(regime_key)
        if kind != 'enable' and not isinstance(ref_ev, list) and not has_stock_policy and not any('comparable_evidence_for' in n for n in needs.values()):
            bad('COMPARABLE', '/open/needs', 'needs a comparable baseline evidence need when no reference evidence is comparable')
    if needs_baseline_any and not isinstance(ref_ev, list) and not has_stock_policy and 'N-baseline' not in needs:
        bad('COMPARABLE', '/open/needs', 'contract compares against baseline with no comparable reference_evidence; N-baseline is required')

    # --- COVER & USED ---
    not_obs = {x['requirement'] for x in meas.get('not_observed', [])}
    for rid in REQS:
        if rid in not_obs and rid in used_reqs:
            bad('COVER', '/measurement/not_observed', f'{rid} is both observed and listed in not_observed')
        if rid not in not_obs and rid not in used_reqs:
            bad('COVER', '/measurement', f'target requirement {rid} is neither observed nor listed in not_observed')
    used_parts |= {x['part'] for x in terms.get('changes', [])}
    for o in obligations:
        used_parts.update((o.get('levels') or {}).get('through', []))
    rec_text = json.dumps(meas.get('recorded_settings', []), ensure_ascii=False)
    for i, p in enumerate(parts):
        if p['role'] == 'relied_on' and KIND['engine_changed'] and any(r['strength'] == 'must' for r in TYPES.get(p['node_type'], {}).get('rules', [])):
            used_parts.add(p['node_type'])
        if p['node_type'] not in used_parts and p['node_type'] not in rec_text and not any(p['node_type'] in json.dumps(o) for o in obligations):
            bad('USED', f'/scope/parts/{i}', f'part {p["node_type"]} is not used by any obligation, recorded_settings, or objective')
    for rid in meas['observed']:
        if rid not in used_reqs:
            bad('USED', f'/measurement/observed/{rid}', 'not referenced by any obligation')
    for a in meas['arms']:
        if a['id'] not in used_arms:
            bad('USED', '/measurement/arms', f'arm {a["id"]} not referenced by any obligation')
    used_u |= arm_u_refs | ({c['scope']['means_bounded_by']} if 'means_bounded_by' in c['scope'] else set())
    for u in c['open']['undecided']:
        if u['id'] not in used_u:
            bad('USED', f'/open/undecided/{u["id"]}', 'undecided item is not referenced')
    used_n |= (
        {p['change']['takes_from_need'] for p in parts if (p.get('change') or {}).get('takes_from_need')}
        | ({u['need'] for u in rests['unknown_preconditions']} if rests else set())
        | ({'N-local-diff'} if local_unverified else set())
        | set(bindings)
    )
    for n in c['open']['needs']:
        if n['id'] not in used_n:
            bad('USED', f'/open/needs/{n["id"]}', 'need is not referenced')
    target_values = [value for _, value in strings(target)]
    for index, defect in enumerate(c['open'].get('target_defects', [])):
        if not any(defect['quote'] in value for value in target_values):
            bad('SOURCE', f'/open/target_defects/{index}/quote', 'quote not found in pinned target')

    # --- FORBIDDEN ---
    repo = re.escape(c['subject']['engine']['repository'])
    repo_ref = re.compile(r'(?<![\w/.-])' + repo + r'(?![\w/#?-]|\.\w)')
    eng_ref = re.compile(r'(?<![\w./-])' + re.escape(engine_name) + r'(?![\w-])')
    scp_fields = frozenset({'/subject/engine/repository', '/workspace_resources/code_dir/origin_url'})
    for path, text in strings(c, include_keys=True):
        is_scp = path in scp_fields and is_scp_repository(text)
        if not is_scp and (hit := host_path.search(text)):
            bad('FORBIDDEN', path, f'holds a host path: "{hit.group()}"')
        if _VERBATIM_PATH_RE.fullmatch(path) or (path.startswith('/proposals/') and path.endswith('/raw_value')) or path.startswith('/basis/written_by/'):
            continue
        without_repo = repo_ref.sub('', text)
        for rr, r_what, r_pat in compiled_forbidden:
            if path == '/workspace_resources/code_dir/origin_url' and (rr == 'link' or (rr == 'source_file' and is_scp)):
                continue
            if (rr == 'source_file' and SHARD_NAME_PATH_RE.fullmatch(path)) or (rr == 'option' and FEATURE_OPT_PATH_RE.fullmatch(path)):
                continue
            val = without_repo if rr == 'link' else (eng_ref.sub('', without_repo) if rr == 'source_file' else text)
            if hit := r_pat.search(val):
                bad('FORBIDDEN', path, f'holds {r_what}: "{hit.group(0).strip()}"')
    for arm in arm_ids:
        if arm in TYPES:
            bad('FORBIDDEN', '/measurement/arms', f'node type {arm} used as an arm')
    for i, o in enumerate(obligations):
        if (o.get('deliverable') or {}).get('named') in TYPES:
            bad('FORBIDDEN', f'/obligations/{i}/deliverable/named', f'node type {o["deliverable"]["named"]} used as deliverable name')

    # --- REVIEW ---
    rev_file = pathlib.Path(review) if review else (contract_path.parent / 'review.yaml')
    if not rev_file.exists() and (contract_path.parent / f'{req_name}.review.yaml').exists():
        rev_file = contract_path.parent / f'{req_name}.review.yaml'
    said_rev = c['basis']['written_by']['review']
    if rev_file.exists():
        rev = yaml.load(rev_file.read_text(encoding='utf-8'), Loader=_YAML_LOADER) or {}
        for j, fnd in enumerate(rev.get('findings', [])):
            if not fnd.get('answer'):
                bad('REVIEW', f'{rev_file.name}#/findings/{j}', 'unanswered review finding')
        if said_rev == 'none run':
            bad('REVIEW', '/basis/written_by/review', 'review file exists but contract says none run')
    elif said_rev != 'none run':
        bad('REVIEW', '/basis/written_by/review', f'says "{said_rev}" but review file does not exist')

    def is_blocked(oid):
        return any((d.startswith('N-') and needs.get(d, {}).get('met') is not True) or d.startswith('O') for d in obs_by_id[oid].get('depends_on', []))

    j_now = sum(1 for o in obligations if 'rule' in o['verdict'] and not is_blocked(o['id']))
    j_wait = sum(1 for o in obligations if 'rule' in o['verdict'] and is_blocked(o['id']))
    opin = sum(1 for o in obligations if 'opinion' in o['verdict'])
    wh = sum(1 for o in obligations if 'withheld' in o['verdict'])
    rep = sum(1 for o in obligations if 'none' in o['verdict'])
    out_lines = [f'[{ch}] {p}: {m}' for ch, p, m in findings]
    summary = (
        f'{req_name}: {kind}; {len(contract_text.splitlines())} lines; '
        f'obligations {len(obligations)} (judgeable_now {j_now}, rule_waiting {j_wait}, review_opinion {opin}, withheld {wh}, report {rep}); '
        f'{len(findings)} findings'
    )
    text_out = '\n'.join(out_lines + [summary]) + '\n'
    if not quiet:
        out_check_path.write_text(text_out, encoding='utf-8', newline='\n')
    return (1 if findings else 0), text_out


def main():
    ap = argparse.ArgumentParser(description='Independent validator for intent.contract/2.')
    ap.add_argument('--request', required=True)
    ap.add_argument('--contract', required=True)
    ap.add_argument('--ontology', required=True)
    ap.add_argument('--out-check', default=None)
    ap.add_argument('--review', default=None)
    ap.add_argument('--quiet', action='store_true')
    args = ap.parse_args()

    rc, text_out = check_contract(
        args.request,
        args.contract,
        args.ontology,
        out_check=args.out_check,
        review=args.review,
        quiet=args.quiet,
    )
    if text_out:
        sys.stdout.write(text_out)
    raise SystemExit(rc)


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')
    main()
