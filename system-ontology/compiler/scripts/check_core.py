"""Completely independent validator for `intent.contract/2` (v5.2).

    python -B check_core.py --request FILE --contract FILE --ontology DIR [--out-check FILE] [--review FILE] [--quiet]

Imports NOTHING from ground_core.py or assemble_core.py. Re-reads the ontology, target,
node types, evidence files, request JSON, checks.yaml, and contract.schema.json from disk.
"""
import argparse
from collections import Counter
from contextlib import redirect_stdout
import hashlib
import io
import json
import pathlib
import re
import sys

import jsonschema
import yaml

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
REFS_DIR = SCRIPT_DIR.parent / 'references'
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from repo_policy import is_scp_repository

_YAML_LOADER = getattr(yaml, 'CSafeLoader', yaml.SafeLoader)

def delivery_problems(delivery):
    """Check delivery rules beyond JSON Schema Draft 2020-12 (integral floats, min <= max)."""
    issues = []
    for key in ('min_deliveries', 'max_deliveries'):
        if isinstance(delivery.get(key), float):
            issues.append((f'/delivery/{key}', 'must be an integer, got float'))
    min_d, max_d = delivery.get('min_deliveries'), delivery.get('max_deliveries')
    if (
        isinstance(min_d, int) and not isinstance(min_d, bool)
        and isinstance(max_d, int) and not isinstance(max_d, bool)
        and min_d > max_d
    ):
        issues.append(('/delivery', f'min_deliveries ({min_d}) must be <= max_deliveries ({max_d})'))
    return issues


def host_path_pattern(rules):
    # Extend the pinned host-path rule to additional OS roots and consume the full path.
    pinned = next(rule['pattern'] for rule in rules if rule['id'] == 'host_path')
    roots = r'(?:~[/\\]|/(?:home|Users|root|mnt|usr|tmp|var|opt|private/(?:var|tmp))[/\\]|[A-Za-z]:[/\\]|\\\\(?:(?:\?\\UNC\\)?[\w.-]+)\\)'
    token = r"""[^\s"'\x60<>|]+"""
    return re.compile(rf'(?<![\w./+-])(?:file:///?)?(?:{roots}{token}|{pinned})')


def digest(path):
    return hashlib.sha256(pathlib.Path(path).read_bytes().replace(b'\r\n', b'\n')).hexdigest()


def squash(text):
    return ' '.join(str(text).split())


def strings(node, path='', *, include_keys=False):
    if isinstance(node, dict):
        for key, value in node.items():
            field = str(key).replace('~', '~0').replace('/', '~1')
            child = f'{path}/{field}'
            if include_keys and isinstance(key, str):
                yield child, key
            yield from strings(value, child, include_keys=include_keys)
    elif isinstance(node, list):
        for index, value in enumerate(node):
            yield from strings(value, f'{path}/{index}', include_keys=include_keys)
    elif isinstance(node, str):
        yield path, node


def held(v):
    w = v.get('withheld', [])
    return [w] if isinstance(w, str) else list(w)


def main():
    ap = argparse.ArgumentParser(description='Independent 16-check validator for intent.contract/2.')
    ap.add_argument('--request', required=True, help='Path to normalized request JSON')
    ap.add_argument('--contract', required=True, help='Path to assembled contract YAML')
    ap.add_argument('--ontology', required=True, help='Path to system-ontology directory')
    ap.add_argument('--out-check', default=None, help='Optional path to write check summary')
    ap.add_argument('--review', default=None, help='Optional path to review YAML file')
    ap.add_argument('--quiet', action='store_true')
    args = ap.parse_args()

    onto = pathlib.Path(args.ontology).resolve()
    contract_path = pathlib.Path(args.contract).resolve()
    req_file = pathlib.Path(args.request).resolve()
    out_check = pathlib.Path(args.out_check).resolve() if args.out_check else contract_path.with_suffix('').with_suffix('.check.txt')

    if not contract_path.exists():
        print(f'[IO] contract file not found: {contract_path}')
        raise SystemExit(1)

    sys.path.insert(0, str(onto / 'tools'))
    import so_check  # noqa: E402

    findings = []
    def bad(check, path, msg):
        findings.append((check, path, msg))

    c = yaml.safe_load(contract_path.read_text(encoding='utf-8'))
    checks = yaml.safe_load((REFS_DIR / 'checks.yaml').read_text(encoding='utf-8'))
    schema = json.loads((REFS_DIR / 'contract.schema.json').read_text(encoding='utf-8'))
    req = json.loads(req_file.read_text(encoding='utf-8'))

    # --- SHAPE ---
    for err in sorted(jsonschema.Draft202012Validator(schema).iter_errors(c), key=lambda e: list(e.absolute_path)):
        path = '/' + '/'.join(map(str, err.absolute_path))
        bad('SHAPE', path, err.message[:220])
        if re.fullmatch(r'/open/needs/\d+/met', path):
            bad('SCOPE_HONESTY', path, 'need satisfaction requires a boolean')
    if findings:
        out_lines = [f'[{ch}] {p}: {m}' for ch, p, m in findings]
        summary = f'{len(findings)} findings (shape only)'
        for ln in out_lines:
            print(ln)
        print(summary)
        if not args.quiet:
            out_check.write_text('\n'.join(out_lines + [summary]) + '\n', encoding='utf-8', newline='\n')
        raise SystemExit(1)

    ws = so_check.Workspace(onto)
    target_id = c['basis']['target']['spec']
    target = ws.objects.get(target_id)
    if target is None:
        print(f'[PIN] /basis/target/spec: unknown target {target_id}')
        raise SystemExit(1)

    nt_doc = yaml.load((onto / 'ontology/node-types.draft.yaml').read_text(encoding='utf-8'), Loader=_YAML_LOADER)
    TYPES = {t['id']: t for t in nt_doc['types']}
    REQS = {r['id']: r for r in target['contract']['requirements']}
    POLARITY = {k: dict(v) for k, v in checks.get('quantity_polarity', {}).items()}
    for qname, qdoc in ws.quantities.items():
        pol_entry = POLARITY.setdefault(qname, {})
        if 'better' in qdoc:
            b = str(qdoc['better']).strip().lower()
            pol_entry['better'] = 'lower' if b.startswith('lower') else ('higher' if b.startswith('higher') else b)
        if 'measured_by_quantity' in qdoc:
            pol_entry['measured_by_quantity'] = qdoc['measured_by_quantity']
        if 'absolute_relation' in qdoc:
            pol_entry['absolute_relation'] = qdoc['absolute_relation']
        elif 'absolute_relation' not in pol_entry and 'better' in pol_entry:
            pol_entry['absolute_relation'] = 'at_most' if pol_entry['better'] == 'lower' else 'at_least'
    OPEN_CANDIDATES = checks.get('open_means_primary_candidates', {})

    output = io.StringIO()
    with redirect_stdout(output):
        so_check.cmd_check(ws, argparse.Namespace(spec=target_id))
    so_text = output.getvalue()
    head = so_text.split('Left to the factory')[0].split('Mechanism matching')[0].split('Conclusion:')[0]
    blocking_part = head.split('Non-blocking issues', 1)[0]
    BLOCKING = []
    for _, p, detail in re.findall(r'^\s*\d+\.\s+\[(\w+)\] ([^\n]+)\n\s+([^\n]+)', blocking_part, re.MULTILINE):
        msg, _, owner = detail.partition('  → ')
        BLOCKING.append({'path': p.strip(), 'says': msg.strip(), 'owner': owner.strip()})
    MECH = {}
    for block in so_text.split('\n  mechanism ')[1:]:
        mid, verdict = block.split('\n')[0].split(' → ')
        MECH[mid.strip()] = (verdict.strip(), re.findall(r'\[(holds|fails|unknown)\] (.*?)( \(not essential\))?\n\s+(.*)', block))

    req_name = c['contract']['id']
    kind = c['objective']['kind']
    KIND = checks['kinds'][kind]
    terms = c['objective']['in_target_terms']
    obligations = c['obligations']
    obs_by_id = {o['id']: o for o in obligations}
    parts = c['scope']['parts']
    meas = c['measurement']
    arm_ids = [a['id'] for a in meas['arms']]
    undecided = {u['id']: u for u in c['open']['undecided']}
    needs = {n['id']: n for n in c['open']['needs']}
    optional = bool(terms.get('optional'))
    source_only = (c.get('delivery') or {}).get('mode') == 'source_only'
    if 'delivery' in c:
        for d_path, d_msg in delivery_problems(c['delivery']):
            bad('DELIVERY', d_path, d_msg)
    engine_name = c['subject']['engine']['name']
    revision = c['subject']['engine']['revision']

    def rev_matches(rev_a, rev_b):
        if not rev_a or not rev_b:
            return False
        a, b = str(rev_a).strip().lower(), str(rev_b).strip().lower()
        return len(a) >= 7 and len(b) >= 7 and (a.startswith(b) or b.startswith(a))

    norm_eng = engine_name.lower().replace('.', '-')
    inv_doc = fallback_inv_doc = None
    inv_rev = fallback_inv_rev = None
    for inv_dir in (onto / 'validation/engines', onto / 'validation/held-out'):
        if not inv_dir.is_dir():
            continue
        for path in sorted(inv_dir.glob('*.yaml')):
            if path.name.startswith('check-'):
                continue
            doc = yaml.load(path.read_text(encoding='utf-8'), Loader=_YAML_LOADER)
            if not isinstance(doc, dict):
                continue
            eng = str(doc.get('engine', ''))
            if eng.lower() != engine_name.lower() and eng.lower().replace('.', '-') != norm_eng:
                continue
            cand_rev = str(doc.get('revision', '')).split()[0] if doc.get('revision') else None
            if cand_rev and rev_matches(revision, cand_rev):
                inv_doc, inv_rev = doc, cand_rev
                break
            if fallback_inv_rev is None and cand_rev:
                fallback_inv_doc, fallback_inv_rev = doc, cand_rev
        if inv_doc is not None:
            break
    if inv_doc is None:
        inv_doc, inv_rev = fallback_inv_doc, fallback_inv_rev

    map_doc = fallback_map_doc = None
    for map_dir in (onto / 'validation/engines', onto / 'validation/heldout'):
        if not map_dir.is_dir():
            continue
        for path in sorted(map_dir.glob('check-*.yaml')):
            doc = yaml.load(path.read_text(encoding='utf-8'), Loader=_YAML_LOADER)
            if not isinstance(doc, dict):
                continue
            eng = str(doc.get('engine', ''))
            if eng.lower() != engine_name.lower() and eng.lower().replace('.', '-') != norm_eng:
                continue
            map_rev = str(doc.get('revision', '')).split()[0] if doc.get('revision') else None
            if map_rev and rev_matches(revision, map_rev):
                map_doc = doc
                break
            if inv_rev and (inv_rev[:8] in path.stem or inv_rev in path.stem):
                map_doc = doc
                break
            if fallback_map_doc is None:
                fallback_map_doc = doc
        if map_doc is not None:
            break
    if map_doc is None:
        map_doc = fallback_map_doc

    INV_FRESH = bool(inv_doc and map_doc and rev_matches(revision, inv_rev))
    REALISES = {}
    if INV_FRESH:
        _known = set(TYPES)
        REALISES = {
            part['id']: [t for t in [map_doc.get('assignment', {}).get(part['id'])] + map_doc.get('also', {}).get(part['id'], []) if t in _known]
            for part in inv_doc.get('parts', [])
        }

    # --- PIN ---
    if c['basis']['request']['sha256'] != digest(req_file):
        bad('PIN', '/basis/request/sha256', 'request digest mismatch')
    if c['basis']['target']['sha256'] != digest(ws.files[target_id]):
        bad('PIN', '/basis/target/sha256', 'target digest mismatch')
    if c['basis']['node_types']['sha256'] != digest(onto / 'ontology/node-types.draft.yaml'):
        bad('PIN', '/basis/node_types/sha256', 'node types digest mismatch')
    if c['basis']['node_types']['draft'] != nt_doc['draft_version']:
        bad('PIN', '/basis/node_types/draft', f'expected {nt_doc["draft_version"]}')
    concl = re.search(r'Conclusion: (.*)', so_text).group(1)
    if c['basis']['target']['checked'] != concl:
        bad('PIN', '/basis/target/checked', f'so_check conclusion is now "{concl}"')

    # --- SOURCE ---
    if c['objective']['request'] != req['description']:
        bad('SOURCE', '/objective/request', 'does not match request description')
    if c['subject']['engine']['repository'] != req['source']['repository'] or revision != req['source']['revision']:
        bad('SOURCE', '/subject/engine', 'engine repo/revision does not match request')
    if c['subject']['model']['description'] != target['given']['model']:
        bad('SOURCE', '/subject/model/description', 'does not match target given.model')
    if c['subject']['machine']['hardware'] != target['given']['hardware'] or c['subject']['machine']['environment'] != target['given']['environment']:
        bad('SOURCE', '/subject/machine', 'does not match target given hardware/environment')

    _model_obj = ws.objects[target['given']['model']]
    _exp_prof = {}
    for _st in _model_obj.get('statements') or []:
        _prop = _st.get('property')
        if _prop in ('layers', 'hidden_dim', 'vocab_size', 'context_length', 'attention_window_tokens', 'attention_windowed_layers') and _prop not in _exp_prof and _st.get('value') is not None:
            _exp_prof[_prop] = int(_st['value'])
        elif _prop == 'checkpoint_format' and _prop not in _exp_prof and _st.get('value') is not None:
            _exp_prof[_prop] = str(_st['value'])
        elif _prop == 'attention_state_per_token' and _prop not in _exp_prof and _st.get('value') is not None:
            _exp_prof[_prop] = f'{_st["value"]} {_st.get("unit", "")}'.strip()
    _exp_w = {}
    for _d in _model_obj.get('data') or []:
        if _d.get('kind') == 'weight' and isinstance(_d.get('size'), dict):
            _w = {k: _d['size'][k] for k in ('value', 'unit', 'unit_basis', 'status') if k in _d['size']}
            if 'encoded_bits' in _d:
                _w['encoded_bits'] = _d['encoded_bits']
            _exp_w[_d['id']] = _w
    if _exp_w:
        _exp_prof['weights'] = _exp_w
    if (c['subject']['model'].get('profile') or {}) != _exp_prof:
        bad('SOURCE', '/subject/model/profile', 'model profile does not match pinned model ontology')

    _hw = ws.objects[target['given']['hardware']]
    _env = ws.objects.get(target['given'].get('environment')) or {}
    _sw = _env.get('software') or {}
    _cpu = next((u for u in _hw.get('compute_units', []) if u.get('kind') == 'cpu'), None)
    _gpu = next((u for u in _hw.get('compute_units', []) if u.get('kind') == 'gpu'), None)
    _pools_by_id = {p['id']: p for p in (_hw.get('memory_pools') or [])}
    _exp_plat = {}
    _arch = ((_cpu or {}).get('properties') or {}).get('isa_family', {}).get('value') or (_sw.get('machine') or {}).get('value')
    if _arch is not None:
        _exp_plat['arch'] = str(_arch)
    _ccnt = (_sw.get('cpu_count') or {}).get('value') or ((_cpu or {}).get('properties') or {}).get('core_count', {}).get('value')
    if _ccnt is not None:
        _exp_plat['cpu_count'] = int(_ccnt)
    _gname = (_sw.get('gpu_name') or {}).get('value')
    _garch = ((_gpu or {}).get('properties') or {}).get('architecture', {}).get('value')
    if _gname and _garch:
        _exp_plat['gpu'] = f'{_gname} ({_garch})'
    elif _gname or _garch:
        _exp_plat['gpu'] = str(_gname or _garch)
    if (_sw.get('cuda') or {}).get('value') is not None:
        _exp_plat['cuda'] = str(_sw['cuda']['value'])
    if (_sw.get('gpu_driver') or {}).get('value') is not None:
        _exp_plat['gpu_driver'] = str(_sw['gpu_driver']['value'])
    if (_sw.get('os') or {}).get('value') is not None:
        _exp_plat['os'] = str(_sw['os']['value'])
    if any(p.get('kind') == 'unified_ram' for p in _pools_by_id.values()):
        _exp_plat['unified_memory'] = True
    _alloc_pools = []
    for _a in (_env.get('allocatable') or []):
        _ent = {'pool': _a['pool']}
        if _a['pool'] in _pools_by_id and 'kind' in _pools_by_id[_a['pool']]:
            _ent['kind'] = _pools_by_id[_a['pool']]['kind']
        for k in ('value', 'unit', 'unit_basis', 'status'):
            if k in _a:
                _ent[k] = _a[k]
        _alloc_pools.append(_ent)
    if _alloc_pools:
        _exp_plat['allocatable_pools'] = _alloc_pools
    _bw, _bw_best, _storage = {}, {}, {}
    for _p in _pools_by_id.values():
        _pbw = (_p.get('properties') or {}).get('bandwidth')
        if isinstance(_pbw, dict) and 'value' in _pbw and 'unit' in _pbw:
            _bw[f'{_p["id"]}_nominal'] = f'{_pbw["value"]} {_pbw["unit"]}'
    for _st in (_env.get('statements') or []):
        _prop, _subj = str(_st.get('property', '')), str(_st.get('subject', ''))
        if _prop.endswith('bandwidth') and 'value' in _st and 'unit' in _st:
            _k, _v = f'{_subj}_{_prop}', float(_st['value'])
            if _k not in _bw_best or _v > _bw_best[_k][0]:
                _bw_best[_k] = (_v, f'{_st["value"]} {_st["unit"]}')
        elif _prop == 'capacity_reported_by_os' and _subj in _pools_by_id and _pools_by_id[_subj].get('kind') in ('nvme', 'ssd', 'disk'):
            _ub = f' ({_st["unit_basis"]})' if 'unit_basis' in _st else ''
            _storage[f'{_subj}_reported'] = f'{_st["value"]} {_st["unit"]}{_ub}'
    for _k, (_, _vs) in _bw_best.items():
        _bw[_k] = _vs
    if _bw:
        _exp_plat['bandwidth'] = _bw
    if _storage:
        _exp_plat['storage'] = _storage
    if c['subject']['machine'].get('platform') != _exp_plat:
        bad('SOURCE', '/subject/machine/platform', 'platform summary does not match pinned hardware/environment ontology')

    _tb_b, _tb_i, _exp_tb = target.get('boundary') or {}, target.get('interface') or {}, {}
    for k in ('form', 'packaging'):
        if isinstance(_tb_b.get(k), dict):
            _sub = {f: _tb_b[k][f] for f in ('value', 'status', 'resolution') if f in _tb_b[k]}
            if _sub:
                _exp_tb[k] = _sub
    if isinstance(_tb_i, dict):
        _io = {}
        for k in ('input', 'output'):
            if isinstance(_tb_i.get(k), dict) and 'modality' in _tb_i[k]:
                _io[k] = _tb_i[k]['modality']
        if 'streaming' in _tb_i:
            _io['streaming'] = _tb_i['streaming']
        if _io:
            _exp_tb['interface'] = _io
    if (c['subject'].get('target_boundary') or {}) != _exp_tb:
        bad('SOURCE', '/subject/target_boundary', 'target_boundary does not match pinned target boundary/interface')

    _wl = target['contract']['workload']
    _exp_wl = {'from': f'{target_id}#contract.workload', 'status': _wl.get('status', 'stated'), 'definition': _wl['value']}
    if meas.get('workload') != _exp_wl:
        bad('SOURCE', '/measurement/workload', 'workload definition/status does not match pinned target')
    for rid, obs_entry in meas['observed'].items():
        r = REQS.get(rid)
        if not r:
            bad('SOURCE', f'/measurement/observed/{rid}', f'unknown target requirement {rid}')
            continue
        if obs_entry['quantity'] != r.get('quantity', 'behavior') or obs_entry['kind'] != r['kind']:
            bad('SOURCE', f'/measurement/observed/{rid}', 'quantity or kind differs from target requirement')
        better = POLARITY.get(r.get('quantity'), {}).get('better')
        expected_direction = {'lower': 'lower_is_better', 'higher': 'higher_is_better'}.get(better, 'none')
        if obs_entry['polarity'] != expected_direction:
            bad('DIRECTION', f'/measurement/observed/{rid}/polarity', f'expected {expected_direction}')
        _exp_def = {}
        for k in ('pool', 'unit', 'unit_basis', 'accounting_boundary', 'timing_start', 'timing_end', 'includes_first_token', 'baseline', 'taskset', 'comparison'):
            if k in r and r[k] is not None:
                _exp_def[k] = r[k]
        if 'unit_basis' not in _exp_def and r.get('candidates'):
            _bases = {cand.get('unit_basis') for cand in r['candidates'] if cand.get('unit_basis')}
            if len(_bases) == 1:
                _exp_def['unit_basis'] = next(iter(_bases))
        if 'unit' not in _exp_def and 'its unit is gib' in str(r.get('note', '')).lower():
            _exp_def['reported_unit'] = 'GiB'
        if 'workload' in r and r['workload'] and r['workload'] not in str(_wl['value']):
            _exp_def['workload'] = r['workload']
        if (obs_entry.get('definition') or {}) != _exp_def:
            bad('SOURCE', f'/measurement/observed/{rid}/definition', f'operational definition of {rid} does not match pinned target')

    _req_c = req.get('constraints') or {}
    _exp_ec = {}
    if 'allowed_effects' in _req_c:
        _exp_ec['allowed_effects'] = list(_req_c['allowed_effects'])
    if 'budget' in _req_c:
        _exp_ec['budget'] = dict(_req_c['budget'])
    for key in ('dimension_shape', 'parent_winner'):
        if key in _req_c:
            _exp_ec[key] = _req_c[key]
    if req.get('notes'):
        _exp_ec['operational_notes'] = list(req['notes'])
    if c.get('execution_constraints') != (_exp_ec or None):
        bad('SOURCE', '/execution_constraints', 'execution_constraints must match request constraints/notes exactly')

    _exp_ws_res = req.get('workspace_resources') or None
    if c.get('workspace_resources') != _exp_ws_res:
        bad('SOURCE', '/workspace_resources', 'workspace_resources does not match request.json')

    _req_cd = _exp_ws_res.get('code_dir') if isinstance(_exp_ws_res, dict) else None
    if _req_cd:
        _exp_lw = {'resource_id': _req_cd['id'], 'dirty': bool(_req_cd.get('dirty', False))}
        if 'changed_files_count' in _req_cd:
            _exp_lw['changed_files_count'] = int(_req_cd['changed_files_count'])
    else:
        _exp_lw = None
    if c['subject']['engine'].get('local_workspace') != _exp_lw:
        bad('SOURCE', '/subject/engine/local_workspace', 'local_workspace does not match request workspace_resources.code_dir')
    if INV_FRESH:
        expected_description = f'described at pinned revision ({inv_rev[:8]})'
    elif inv_rev:
        expected_description = f'stale (stored description is at {inv_rev[:8]}, pinned is {revision[:8]})'
    else:
        expected_description = 'no stored engine description'
    local_unverified = bool(_req_cd and (not _req_cd.get('is_git') or _req_cd.get('dirty')))
    if local_unverified:
        expected_description += (' + local uncommitted drift (unverified)' if _req_cd['is_git']
                                 else ' + unversioned local snapshot (unverified)')
        local_need = needs.get('N-local-diff', {})
        if local_need.get('need') != 'description' or local_need.get('met') is not False:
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
        source = ob['from']
        if source.get('origin') != 'request' or source.get('field') != 'workspace_resources.datasets':
            continue
        path = f'/obligations/{i}'
        rid = source.get('item')
        ds = dataset_by_id.get(rid)
        if ds is None:
            bad('SOURCE', path + '/from/item', f'unknown request dataset {rid!r}')
            continue
        qualification_counts[rid] += 1
        need = needs.get(ds.get('satisfies_need'), {})
        if (ds.get('usage_scope') != 'production_candidate' or need.get('need') != 'input'
                or need.get('supplied') != {'resource_id': rid, 'status': 'needs_qualification'}):
            bad('SCOPE_HONESTY', path, f'{rid} is not bound to an input pending qualification')
        elif ob['form'] != 'invariant' or ob['judged_by'] != 'inspection' or 'rule' not in ob['verdict']:
            bad('SOURCE', path, f'{rid} requires a qualification invariant with an inspection rule')
        elif ob.get('depends_on') or ob['id'] not in re.findall(r'\bO[0-9]+\b', need['settled_by']):
            bad('DEPENDENCY', path, f'{rid} requires an independent qualification referenced by its input')
    for nid, ds in bindings.items():
        if dataset_ids[ds['id']] != 1 or claims[nid] != 1 or need_ids[nid] != 1:
            bad('SOURCE', '/open/needs', f'{nid} requires exactly one matching request dataset and one open need')
    for i, need in enumerate(c['open']['needs']):
        nid = need['id']
        path = f'/open/needs/{i}'
        ds = bindings.get(nid)
        supplied_input = ds is not None or 'supplied' in need
        if need['met'] is True and (supplied_input or nid != 'N-baseline'):
            bad('SCOPE_HONESTY', path + '/met', f'{nid} must remain unmet at compilation')
        if supplied_input and (need['need'] != 'input' or nid in ('N-baseline', 'N-desc', 'N-local-diff') or nid.startswith(('N-inst-', 'N-mech-'))):
            bad('SCOPE_HONESTY', path, f'dataset cannot bind non-input need {nid}')
        if not ds:
            if 'supplied' in need:
                bad('SOURCE', path + '/supplied', f'no request dataset binds {nid}')
            continue
        scope = ds.get('usage_scope', 'smoke_only')
        status = 'needs_qualification' if scope == 'production_candidate' else scope
        rid = ds['id']
        if need.get('supplied') != {'resource_id': rid, 'status': status}:
            bad('SOURCE', path + '/supplied', f'expected dataset {rid} with status {status}')
        if status == 'needs_qualification' and qualification_counts[rid] != 1:
            bad('SOURCE', '/obligations', f'{rid} requires exactly one runtime qualification by inspection')

    rests = c['objective'].get('rests_on')
    if rests:
        mid = rests['mechanism']
        if mid not in MECH:
            bad('SOURCE', '/objective/rests_on/mechanism', f'unknown mechanism {mid}')
        else:
            verdict, rows = MECH[mid]
            if rests['on_this_target'] != verdict:
                bad('SOURCE', '/objective/rests_on/on_this_target', f'so_check says "{verdict}"')
            unk_texts = {t for s, t, _, _ in rows if s == 'unknown'}
            stated_unk = {u['text'] for u in rests['unknown_preconditions']}
            if unk_texts != stated_unk:
                bad('SOURCE', '/objective/rests_on/unknown_preconditions', f'expected unknown preconditions {sorted(unk_texts)}')
            for u in rests['unknown_preconditions']:
                if u['need'] not in needs:
                    bad('DEPENDENCY', '/objective/rests_on/unknown_preconditions', f'missing need {u["need"]}')

    # --- Parts & SCOPE_HONESTY ---
    changed = [p['node_type'] for p in parts if p['role'] == 'changed']
    relied = [p['node_type'] for p in parts if p['role'] == 'relied_on']
    seen_part_ids = set()
    for i, p in enumerate(parts):
        path = f'/scope/parts/{i}'
        if p['node_type'] in seen_part_ids:
            bad('SCOPE_HONESTY', path + '/node_type', f'duplicate node_type {p["node_type"]} in scope.parts')
        seen_part_ids.add(p['node_type'])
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
        ch = p.get('change') or {}
        if 'form_added' in ch and ch['form_added'] not in t.get('forms', []):
            bad('SOURCE', path + '/change/form_added', f'"{ch["form_added"]}" not in forms of {t["id"]}')
        for fld in ('takes', 'gives', 'owns_state'):
            if fld in ch and not any(ch[fld] in x for x in t.get(fld, [])):
                bad('SOURCE', path + f'/change/{fld}', f'"{ch[fld]}" not in {fld} of {t["id"]}')
        st = p.get('stays') or {}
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
            if not TYPES.get(tid, {}).get('indirect_effect'):
                continue
            for ep, ts in REALISES.items():
                if tid not in ts:
                    continue
                EXPECTED_THROUGH.update(ts)
                inv_part = next(x for x in inv_doc['parts'] if x['id'] == ep)
                for g in inv_part.get('gives', []):
                    EXPECTED_THROUGH.update(REALISES.get(g['to'], []))
        exp_acted = sorted(EXPECTED_THROUGH - set(changed) - set(relied))
        got_acted = sorted(p['node_type'] for p in parts if p['role'] == 'acted_through')
        if got_acted != exp_acted:
            bad('SCOPE_HONESTY', '/scope/parts', f'acted_through parts mismatch at {inv_rev[:8]}: expected {exp_acted}, got {got_acted}')
        at_status = str(c['scope'].get('acted_through_status', ''))
        if 'unknown until N-desc' in at_status or inv_rev[:8] not in at_status:
            bad('SCOPE_HONESTY', '/scope/acted_through_status', f'fresh inventory ({inv_rev[:8]}) must report derived acted_through_status, got "{at_status}"')

    if KIND['engine_changed'] and not INV_FRESH and 'N-desc' not in needs:
        bad('SCOPE_HONESTY', '/open/needs', f'engine_changed contract with stale inventory ({inv_rev} != {revision[:8]}) must carry N-desc')
    if KIND['engine_changed'] and INV_FRESH and 'N-desc' in needs:
        bad('SCOPE_HONESTY', '/open/needs/N-desc', f'inventory at {inv_rev[:8]} matches pinned {revision[:8]}; do not attach N-desc (use N-local-diff for local uncommitted/unversioned drift)')
    if c['scope']['means'] == 'open':
        if c['scope'].get('changed_parts') != 'open':
            bad('KIND', '/scope/changed_parts', 'open means requires changed_parts: open')
        if changed:
            bad('SCOPE_HONESTY', '/scope/parts', 'open means cannot pre-name changed parts')
        aim_req = REQS.get(terms.get('aims_at', ''))
        if aim_req:
            quantity = aim_req.get('quantity')
            for nt in OPEN_CANDIDATES.get(quantity, []):
                if nt in relied:
                    bad('SCOPE_HONESTY', '/scope/parts', f'{nt} is a primary candidate to change for {quantity}; do not lock it as relied_on under open means')
    if (kind == 'change') != bool(changed):
        bad('KIND', '/scope/parts', 'change contracts name >=1 changed part; other kinds name none')

    # --- COMPARABLE ---
    TAUT = [re.compile(pat, re.I) for pat in checks.get('tautological_settings_patterns', [])]
    arm_u_refs = set()
    solo_arms = [a['id'] for a in meas['arms'] if a['id'].startswith('on-')]
    for i, arm in enumerate(meas['arms']):
        aid = arm['id']
        exp_is = checks['arm_texts'].get(aid) or (f'the engine with the changes built in and only the {aid[3:]} feature switched on' if aid.startswith('on-') else None)
        if arm['is'] != exp_is:
            bad('SOURCE', f'/measurement/arms/{i}/is', f'arm text does not match expected text for {aid}')
        u_in_s = re.findall(r'\bU-[a-z0-9-]+\b', arm['settings'])
        for uid in u_in_s:
            arm_u_refs.add(uid)
            if uid not in undecided:
                bad('COMPARABLE', f'/measurement/arms/{i}/settings', f'undecided item {uid} not declared in open.undecided')
        if not u_in_s and any(pat.search(arm['settings']) for pat in TAUT):
            bad('COMPARABLE', f'/measurement/arms/{i}/settings', f'tautological arm settings "{arm["settings"]}" must declare concrete configuration or reference a U-* item')
    wanted_arms = KIND.get('arms_when_optional') if optional and 'arms_when_optional' in KIND else KIND['arms']
    allow_solo = bool(KIND.get('allow_solo_on_arms_when_multi_change') and optional and len(terms.get('changes', [])) > 1)
    if solo_arms and not allow_solo:
        bad('KIND', '/measurement/arms', f'solo on-* arms {solo_arms} are only permitted on multi-change optional change contracts')
    base_arms = [a for a in arm_ids if not a.startswith('on-')]
    if base_arms != wanted_arms:
        bad('KIND', '/measurement/arms', f'expected base arms {wanted_arms}, got {base_arms}')
    if len(arm_ids) != len(set(arm_ids)):
        bad('KIND', '/measurement/arms', 'duplicate arm id in measurement.arms')
    if len(arm_ids) > 1 and not meas.get('held_equal'):
        bad('COMPARABLE', '/measurement/held_equal', 'multi-arm comparison must state what is held equal across arms')

    def screen_ev(ev, req_ids):
        build = str(ev.get('engine_build_digest', ''))
        under = ev.get('measured_under') or {}
        tokens = re.findall(r'\b[0-9a-f]{7,40}\b', build)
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
        return fails

    EVIDENCE = {e['id']: e for e in ws.of_kind('evidence')}
    comp_ids = [eid for eid, ev in EVIDENCE.items() if not screen_ev(ev, list(meas['observed']))]
    ref_ev = meas['reference_evidence']
    if needs.get('N-baseline', {}).get('met') and not (isinstance(ref_ev, list) and set(ref_ev).intersection(comp_ids)):
        bad('SCOPE_HONESTY', '/open/needs/N-baseline/met', 'met baseline requires comparable reference evidence')
    if isinstance(ref_ev, list):
        for eid in ref_ev:
            if eid not in comp_ids:
                bad('COMPARABLE', '/measurement/reference_evidence', f'{eid} is not comparable under all 6 conditions')
    elif comp_ids:
        bad('COMPARABLE', '/measurement/reference_evidence', f'comparable evidence exists and was omitted: {comp_ids}')

    UNCOMPUTED_REQS = {r['id'] for r in target['contract']['requirements'] if 'has not been computed' in str(r.get('note', '')).lower()}
    LINKED_UNCOMPUTED = {}
    for rid, r in REQS.items():
        if rid in UNCOMPUTED_REQS:
            LINKED_UNCOMPUTED[rid] = rid
        else:
            m_q = POLARITY.get(r.get('quantity'), {}).get('measured_by_quantity')
            if m_q:
                for other_id, other_r in REQS.items():
                    if other_r.get('quantity') == m_q and other_id in UNCOMPUTED_REQS:
                        LINKED_UNCOMPUTED[rid] = other_id

    used_u, used_n, used_arms, used_reqs, used_parts = set(), set(), set(), set(), set()
    by_item = {}
    needs_baseline_any = False

    def blocking_under(prefix):
        return [f for f in BLOCKING if f['path'] == prefix or f['path'].startswith(prefix + '.')]

    for i, o in enumerate(obligations):
        p = f'/obligations/{i}'
        f = o['from']
        v = o['verdict']
        item = f.get('item')
        if item is None and f.get('origin') == 'target_requirement' and f.get('as') == 'aim':
            item = 'AIM'  # `as: aim` on a target requirement is the AIM the kind owes; one fact, one spelling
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
        u_in_ob = set(re.findall(r'\bU-[a-z0-9-]+\b', json.dumps({'statement': o.get('statement', ''), 'observe': o.get('observe', ''), 'verdict': v}, ensure_ascii=False)))
        for uid in sorted(u_in_ob):
            if uid not in undecided:
                bad('SOURCE', p, f'undeclared undecided item {uid} referenced in obligation')
        u_in_rule = sorted(set(re.findall(r'\bU-[a-z0-9-]+\b', str(v.get('rule', '')))))
        if u_in_rule:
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

        for ref_inst in re.findall(r'\bN-inst-[a-z0-9-]+\b', str(v.get('instrument', ''))):
            if ref_inst not in deps:
                bad('INSTRUMENT', p + '/depends_on', f'verdict.instrument cites {ref_inst} but depends_on omits it')
        for arm in o.get('arms', []):
            used_arms.add(arm)
            if arm not in arm_ids:
                bad('SOURCE', p + '/arms', f'unknown arm {arm}')

        o_reqs = set()
        if f.get('requirement') in REQS:
            o_reqs.add(f['requirement'])
        txt = o.get('observe', '') + ' ' + str((o.get('bound') or {}).get('against', ''))
        for rid in REQS:
            if re.search(r'(?<![\w-])' + re.escape(rid) + r'(?![\w-])', txt):
                o_reqs.add(rid)
        for rid in (o.get('deliverable') or {}).get('verifies', []):
            if rid in REQS:
                o_reqs.add(rid)
        for rid in o_reqs:
            used_reqs.add(rid)
            if rid not in meas['observed']:
                bad('COVER', p, f'references {rid} which is not in measurement.observed')
            if rid in LINKED_UNCOMPUTED:
                inst_target = LINKED_UNCOMPUTED[rid]
                if not any(d.startswith('N-') and needs.get(d, {}).get('need') == 'instrument' and needs[d].get('for_requirement') == inst_target for d in deps):
                    bad('INSTRUMENT', p + '/depends_on', f'uses {rid} (requires instrument for {inst_target}) without depending on an instrument need for {inst_target}')

        compares_baseline = (
            (o['form'] == 'bound' and o['bound']['basis'] == 'relative_to_ref')
            or (f.get('item') == 'OPT-OFF')
            or (
                kind != 'characterize'
                and o['judged_by'] == 'comparison'
                and ('reference' in o.get('arms', []) or 'baseline' in (o.get('observe', '') + ' ' + str(v)).lower())
            )
        )
        if compares_baseline and not isinstance(ref_ev, list):
            needs_baseline_any = True
            if 'N-baseline' not in deps:
                bad('COMPARABLE', p + '/depends_on', 'compares against reference/baseline with no comparable reference_evidence, so depends_on must include N-baseline')

        if o['form'] == 'bound':
            b = o['bound']
            rel, basis_b = b['relation'], b['basis']
            if rel in ('at_most', 'at_least', 'holds') and basis_b != 'absolute':
                bad('DIRECTION', p + '/bound', f'relation {rel} must have basis: absolute')
            if rel in ('no_worse_than_ref', 'below_ref', 'above_ref') and basis_b != 'relative_to_ref':
                bad('DIRECTION', p + '/bound', f'relation {rel} must have basis: relative_to_ref')
            req_meta = REQS.get(f.get('requirement'), {}) if f.get('origin') == 'target_requirement' else {}
            qname = b.get('quantity') or req_meta.get('quantity')
            is_behavior_req = bool(req_meta) and not req_meta.get('quantity')
            if qname and qname in POLARITY:
                pol = POLARITY[qname]
                if rel == 'holds':
                    bad('DIRECTION', p + '/bound/relation', f'numeric quantity {qname} cannot use boolean relation holds')
                if pol['better'] == 'lower' and rel in ('at_least', 'above_ref'):
                    bad('DIRECTION', p + '/bound/relation', f'{qname} is lower-is-better; relation {rel} is inverted')
                if pol['better'] == 'higher' and rel in ('at_most', 'below_ref'):
                    bad('DIRECTION', p + '/bound/relation', f'{qname} is higher-is-better; relation {rel} is inverted')
            elif is_behavior_req and rel != 'holds':
                bad('DIRECTION', p + '/bound/relation', f'behavior requirement {f.get("requirement")} must use boolean relation holds (not {rel})')
            if kind == 'change' and f.get('origin') == 'target_requirement' and not is_behavior_req and basis_b != 'relative_to_ref':
                bad('BINDING', p + '/bound/basis', f'target_requirement bound on {f.get("requirement")} in a change contract must be relative_to_ref')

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
                    if blocked and 'withheld' in v:
                        about = {a for w in held(v) if w in undecided for a in undecided[w]['about']}
                        if not about & {b['path'] for b in blocked}:
                            bad('BINDING', p + '/verdict/withheld', f'withheld items do not cover blocking paths of {rid}')
                if kind == 'improve' and f.get('as') == 'aim' and r.get('quantity') == 'memory_budget':
                    for ctx_id, ctx in REQS.items():
                        if ctx.get('quantity') == 'context_length' and blocking_under(f'contract.requirements.{ctx_id}'):
                            if f'U-{ctx_id}' not in held(v):
                                bad('BINDING', p + '/verdict/withheld', f'aim on {rid} must also be withheld on U-{ctx_id}')

        if 'quote' in f and squash(f['quote']) not in squash(req['description']):
            source = {}
            if f['origin'] == 'target_requirement':
                source = REQS.get(f.get('requirement'), {})
            elif f['origin'] == 'node_type_rule':
                source = TYPES.get(f.get('part'), {})
            if not any(squash(f['quote']) in squash(value) for _, value in strings(source)):
                bad('SOURCE', p + '/from/quote', 'quote not found in its cited source')
        if f['origin'] == 'request' and 'field' in f:
            node = req
            try:
                field = f['field']
                steps = field.split('/') if '/' in field or field in req else field.split('.')
                for step in steps:
                    node = node[int(step)] if isinstance(node, list) else node[step]
            except (KeyError, IndexError, ValueError, TypeError):
                bad('SOURCE', p + '/from/field', f'request has no field {f["field"]}')

        if f['origin'] == 'node_type_rule' and f.get('item') != 'MUST-DECLARED':
            part_id = f.get('part')
            used_parts.add(part_id)
            musts = [r['rule'] for r in TYPES.get(part_id, {}).get('rules', []) if r['strength'] == 'must']
            if o['statement'] not in musts:
                bad('MUST', p + '/statement', f'not a verbatim must-rule of {part_id}')
            if o['form'] != 'report' or o['judged_by'] != 'review' or 'opinion' not in v:
                bad('MUST', p, 'must-rule must be form: report, judged_by: review, verdict.opinion')

        if f['origin'] == 'output_level':
            floor = so_check.contract_floor(target)
            if floor is None and 'rule' in v:
                bad('BINDING', p + '/verdict', 'cannot give rule on output_level while allowed_transformations is UNSET')
            if floor is not None and 'withheld' in v:
                bad('BINDING', p + '/verdict', f'target allows {floor}; do not withhold')
            lv = o.get('levels') or {}
            if KIND['means'] == 'named' and local_unverified:
                if lv != {'status': 'unbounded until N-local-diff (local code_dir is unverified)'}:
                    bad('LEVEL', p + '/levels', 'unverified code_dir cannot establish an output-level bound')
            elif KIND['means'] == 'named' and not INV_FRESH:
                if 'can_reach' in lv or 'through' in lv or 'unbounded until N-desc' not in str(lv.get('status', '')):
                    bad('LEVEL', p + '/levels', f'stale inventory ({inv_rev} != {revision[:8]}): output_level cannot assert can_reach/through')
            elif KIND['means'] == 'named' and INV_FRESH:
                exp_through = sorted(EXPECTED_THROUGH - set(changed))
                lv_order = [x['id'] for x in nt_doc['effect_levels']]
                exp_reach = [x for x in lv_order if any(x in TYPES[t]['effect_on_output'] for t in changed + exp_through if t in TYPES)]
                if 'unbounded until N-desc' in str(lv.get('status', '')) or inv_rev[:8] not in str(lv.get('status', '')):
                    bad('LEVEL', p + '/levels/status', f'fresh inventory ({inv_rev[:8]}): levels.status must cite {inv_rev[:8]}')
                if lv.get('through') != exp_through:
                    bad('LEVEL', p + '/levels/through', f'expected through {exp_through}, got {lv.get("through")}')
                if lv.get('can_reach') != exp_reach:
                    bad('LEVEL', p + '/levels/can_reach', f'expected can_reach {exp_reach}, got {lv.get("can_reach")}')
            elif KIND['means'] == 'open':
                if 'can_reach' in lv or 'through' in lv or 'open until' not in str(lv.get('status', '')):
                    bad('LEVEL', p + '/levels', 'open means output_level cannot pre-assert can_reach/through')

    # --- DEPENDENCY DAG ---
    def obs_parents(oid):
        o = obs_by_id[oid]
        parents = [(d, False) for d in o.get('depends_on', []) if d.startswith('O')]
        pid = (o.get('deliverable') or {}).get('part_of')
        if pid:
            parents.append((pid, True))
        return parents

    bad_part_of = set()
    for o in obligations:
        pid = (o.get('deliverable') or {}).get('part_of')
        if pid and pid not in obs_by_id:
            bad('DEPENDENCY', f'/obligations/{o["id"]}/deliverable/part_of', f'part_of references unknown obligation {pid}')
            bad_part_of.add(o['id'])

    visiting, visited = set(), set()
    def dfs(oid, src_oid=None, via_part_of=False):
        if oid in visiting:
            if via_part_of and src_oid:
                bad('DEPENDENCY', f'/obligations/{src_oid}/deliverable/part_of', f'part_of cycle involving {oid}')
            else:
                bad('DEPENDENCY', f'/obligations/{oid}', 'dependency cycle detected')
            return
        if oid in visited or oid not in obs_by_id:
            return
        visiting.add(oid)
        for pid, is_part_of in obs_parents(oid):
            dfs(pid, oid, is_part_of)
        visiting.remove(oid)
        visited.add(oid)

    for oid in obs_by_id:
        dfs(oid)

    def reachable_obs(oid):
        seen, stack = set(), [pid for pid, _ in obs_parents(oid)]
        while stack:
            cur = stack.pop()
            if cur in seen or cur not in obs_by_id:
                continue
            seen.add(cur)
            stack.extend(pid for pid, _ in obs_parents(cur))
        seen.discard(oid)
        return seen

    src_ids = {o['id'] for o in obligations if (o.get('deliverable') or {}).get('kind') == 'source_change'}
    bld_ids = {o['id'] for o in obligations if (o.get('deliverable') or {}).get('kind') == 'build' and (o.get('deliverable') or {}).get('named') != 'clean_rebuild'}
    for o in obligations:
        dk = (o.get('deliverable') or {}).get('kind')
        if dk not in ('build', 'evidence'):
            continue
        anc = reachable_obs(o['id'])
        if dk == 'build' and (o.get('deliverable') or {}).get('named') != 'clean_rebuild' and src_ids and not (anc & src_ids):
            bad('DEPENDENCY', f'/obligations/{o["id"]}/depends_on', f'build obligation must depend on source_change {sorted(src_ids)}')
        if dk == 'evidence' and o['id'] not in bad_part_of:
            if bld_ids:
                if not (anc & bld_ids):
                    bad('DEPENDENCY', f'/obligations/{o["id"]}/depends_on', f'evidence obligation must depend on build {sorted(bld_ids)}')
            elif source_only and src_ids:
                if not (anc & src_ids):
                    bad('DEPENDENCY', f'/obligations/{o["id"]}/depends_on', f'evidence obligation must depend on source_change {sorted(src_ids)} in source_only mode')

    # --- KIND ---
    aimed_ids = terms.get('requirements') or ([terms['aims_at']] if 'aims_at' in terms else [])
    for entry in KIND['owes']:
        when = entry.get('when')
        if when is not None and when not in {'optional', 'not_optional', 'not_source_only'}:
            raise ValueError(f'unknown checks.yaml when condition: {when!r}')
        if (when == 'optional' and not optional) or (when == 'not_optional' and optional):
            continue
        met_by = by_item.get(entry['item'], [])
        per = {'aimed_requirement': aimed_ids, 'delivery_item': [d['item'] for d in (target.get('delivery') or {}).get('deliverables', [])]}.get(entry.get('per'), [None])
        for one in per:
            fit = [
                o for o in met_by
                if (one is None or o['from'].get('requirement') == one or (o.get('deliverable') or {}).get('named') == one)
                and (not entry.get('arms') or set(entry['arms']) <= set(o.get('arms', [])))
            ]
            if not fit:
                if when == 'not_source_only' and source_only:
                    continue
                hint = ''
                if entry.get('per') == 'aimed_requirement' and one:
                    hint = (f' Add a bound on {one} with from: {{origin: target_requirement, requirement: {one}, as: aim}},'
                            f' or, if the request only keeps {one} rather than improving it, remove {one} from'
                            f' objective.in_target_terms.requirements and bind it with as: guard.')
                says = entry['says'].rstrip('.') + ('.' if hint else '')
                bad('KIND', '/obligations', f'{kind} owes {entry["item"]}{" for " + one if one else ""}: {says}{hint}')
                continue
            for o in fit:
                if o['form'] != entry['form']:
                    bad('KIND', f'/obligations/{o["id"]}/form', f'{entry["item"]} requires form {entry["form"]}')
                if 'deliverable' in entry and (o.get('deliverable') or {}).get('kind') != entry['deliverable']:
                    bad('KIND', f'/obligations/{o["id"]}/deliverable/kind', f'{entry["item"]} requires deliverable kind {entry["deliverable"]}')
                if 'arms' in entry and not set(entry['arms']) <= set(o.get('arms', [])):
                    bad('KIND', f'/obligations/{o["id"]}/arms', f'{entry["item"]} requires arms {entry["arms"]}')
                if entry.get('quotes_request') and ('quote' not in o['from'] or squash(o['from']['quote']) not in squash(req['description'])):
                    bad('KIND', f'/obligations/{o["id"]}/from/quote', f'{entry["item"]} must quote the request')

    ev_obs = by_item.get('EVIDENCE', [])
    if ev_obs:
        if len(arm_ids) > 1:
            ev_covered = {a for o in ev_obs for a in o.get('arms', [])}
            miss_arms = [a for a in arm_ids if a not in ev_covered]
            if miss_arms:
                bad('KIND', '/obligations', f'EVIDENCE obligation(s) must cover all declared arms; missing {miss_arms}')
        ev_verifies = {rid for o in ev_obs for rid in (o.get('deliverable') or {}).get('verifies', [])}
        miss_reqs = [rid for rid in meas['observed'] if rid not in ev_verifies]
        if miss_reqs:
            bad('KIND', '/obligations', f'EVIDENCE deliverable.verifies must collectively cover all observed requirements; missing {miss_reqs}')

    if kind != 'characterize':
        for rid in meas['observed']:
            if REQS[rid]['kind'] == 'pass_fail':
                if not any(o['form'] == 'bound' and o['from'].get('origin') == 'target_requirement' and o['from'].get('requirement') == rid for o in obligations):
                    bad('BINDING', '/obligations', f'observed pass_fail requirement {rid} cannot be downgraded to report-only on a {kind} contract')

    asks_alone = bool(re.search(r'\b(alone|individually|independently|each\s+can\s+be\s+enabled)\b', req['description'], re.I))
    if allow_solo and asks_alone and len(solo_arms) != len(terms.get('changes', [])):
        bad('KIND', '/measurement/arms', f'multi-change request asking for independent/alone activation needs {len(terms.get("changes", []))} solo on-* arms, found {len(solo_arms)}')
    if solo_arms:
        arm_by_id = {a['id']: a for a in meas['arms']}
        matched_parts = set()
        for s_arm in solo_arms:
            solo_bounds = [o for o in obligations if o['form'] == 'bound' and s_arm in o.get('arms', []) and 'off' in o.get('arms', [])]
            if not solo_bounds:
                bad('KIND', '/obligations', f'solo arm {s_arm} must have a bound obligation distinguishing {s_arm} from off')
            pos_settings = re.split(r';|\bwithout\b|\bwhile\b', arm_by_id[s_arm]['settings'], maxsplit=1, flags=re.I)[0]
            pos_stmts = ' '.join(re.split(r'\bwithout\b|\bwhile\b', o['statement'], maxsplit=1, flags=re.I)[0] for o in solo_bounds)
            hit_parts = [nt for nt in changed if nt in (pos_settings + ' ' + pos_stmts)]
            if len(hit_parts) != 1:
                bad('KIND', '/measurement/arms', f'solo arm {s_arm} must map 1-to-1 to one changed node type in {changed}, matched {hit_parts}')
            else:
                if hit_parts[0] in matched_parts:
                    bad('KIND', '/measurement/arms', f'duplicate solo arm mapping to changed node type {hit_parts[0]}')
                matched_parts.add(hit_parts[0])
        if allow_solo and asks_alone and set(changed) - matched_parts:
            bad('KIND', '/measurement/arms', f'changed node type(s) {sorted(set(changed) - matched_parts)} lack a corresponding solo on-* arm')
        guard_reqs = sorted({o['from']['requirement'] for o in obligations if o['from'].get('origin') == 'target_requirement' and o['form'] == 'bound'})
        for rid in guard_reqs:
            guarded_arms = {a for o in obligations if o['from'].get('requirement') == rid and o['form'] == 'bound' for a in o.get('arms', [])}
            miss_g = [sa for sa in solo_arms if sa not in guarded_arms]
            if miss_g:
                bad('KIND', '/obligations', f'solo arm(s) {miss_g} are not covered by target guard on {rid}')
        lvl_arms = {a for o in obligations if o['from'].get('origin') == 'output_level' for a in o.get('arms', [])}
        miss_lvl = [sa for sa in solo_arms if sa not in lvl_arms]
        if miss_lvl:
            bad('KIND', '/obligations', f'solo arm(s) {miss_lvl} are not covered by output_level equivalence obligation')

    # --- MUST, LEVEL & BASELINE ---
    if KIND['engine_changed']:
        for tid in changed + relied:
            for r in TYPES.get(tid, {}).get('rules', []):
                if r['strength'] == 'must' and not any(o['from'].get('origin') == 'node_type_rule' and o['from'].get('part') == tid and o['statement'] == r['rule'] for o in obligations):
                    bad('MUST', '/obligations', f'missing must-rule of {tid}')
        if KIND['means'] == 'open' and 'MUST-DECLARED' not in by_item:
            bad('MUST', '/obligations', 'open means requires MUST-DECLARED obligation')
        lvl_obs = [o for o in obligations if o['from']['origin'] == 'output_level']
        if len(lvl_obs) != 1:
            bad('LEVEL', '/obligations', f'engine_changed contract needs 1 output_level obligation, found {len(lvl_obs)}')
        if kind != 'enable' and not isinstance(ref_ev, list) and not any('comparable_evidence_for' in n for n in needs.values()):
            bad('COMPARABLE', '/open/needs', 'needs a comparable baseline evidence need when no reference evidence is comparable')
    if needs_baseline_any and not isinstance(ref_ev, list) and 'N-baseline' not in needs:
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
    used_u |= arm_u_refs
    if 'means_bounded_by' in c['scope']:
        used_u.add(c['scope']['means_bounded_by'])
    for u in c['open']['undecided']:
        if u['id'] not in used_u:
            bad('USED', f'/open/undecided/{u["id"]}', 'undecided item is not referenced')
    for p in parts:
        tn = (p.get('change') or {}).get('takes_from_need')
        if tn:
            used_n.add(tn)
    if rests:
        for u in rests['unknown_preconditions']:
            used_n.add(u['need'])
    if local_unverified:
        used_n.add('N-local-diff')
    used_n.update(bindings)
    for n in c['open']['needs']:
        if n['id'] not in used_n:
            bad('USED', f'/open/needs/{n["id"]}', 'need is not referenced')

    target_values = [value for _, value in strings(target)]
    for index, defect in enumerate(c['open'].get('target_defects', [])):
        if not any(defect['quote'] in value for value in target_values):
            bad('SOURCE', f'/open/target_defects/{index}/quote', 'quote not found in pinned target')

    # --- FORBIDDEN ---
    verbatim = re.compile(
        r'/objective/request|/execution_constraints/operational_notes/\d+|/obligations/\d+/from/quote'
        r'|/scope/parts/\d+/stays/because_quote|/open/target_defects/\d+/quote'
    )
    host_path = host_path_pattern(checks['forbidden_in_a_contract'])
    repository = re.escape(c['subject']['engine']['repository'])
    repo_reference = re.compile(r'(?<![\w/.-])' + repository + r'(?![\w/#?-]|\.\w)')
    engine_reference = re.compile(r'(?<![\w./-])' + re.escape(engine_name) + r'(?![\w-])')
    scp_repo_pointers = frozenset({'/subject/engine/repository', '/workspace_resources/code_dir/origin_url'})
    for path, text in strings(c, include_keys=True):
        is_scp_field = path in scp_repo_pointers and is_scp_repository(text)
        if not is_scp_field:
            hit = host_path.search(text)
            if hit:
                bad('FORBIDDEN', path, f'holds a host path: "{hit.group()}"')
        if verbatim.fullmatch(path):
            continue
        without_repo = repo_reference.sub('', text)
        if (path.startswith('/proposals/') and path.endswith('/raw_value')) or path.startswith('/basis/written_by/'):
            continue
        for rule in checks['forbidden_in_a_contract']:
            if (
                rule['id'] == 'host_path'
                or (
                    path == '/workspace_resources/code_dir/origin_url'
                    and (rule['id'] == 'link' or (rule['id'] == 'source_file' and is_scp_field))
                )
            ):
                continue
            value = text
            if rule['id'] == 'link':
                value = without_repo
            elif rule['id'] == 'source_file':
                value = engine_reference.sub('', without_repo)
            hit = re.search(rule['pattern'], value)
            if hit:
                bad('FORBIDDEN', path, f'holds {rule["what"]}: "{hit.group(0).strip()}"')
    for arm in arm_ids:
        if arm in TYPES:
            bad('FORBIDDEN', '/measurement/arms', f'node type {arm} used as an arm')
    for i, o in enumerate(obligations):
        if (o.get('deliverable') or {}).get('named') in TYPES:
            bad('FORBIDDEN', f'/obligations/{i}/deliverable/named', f'node type {o["deliverable"]["named"]} used as deliverable name')

    # --- REVIEW ---
    rev_file = pathlib.Path(args.review) if args.review else (contract_path.parent / 'review.yaml')
    if not rev_file.exists():
        alt_rev = contract_path.parent / f'{req_name}.review.yaml'
        if alt_rev.exists():
            rev_file = alt_rev
    said_rev = c['basis']['written_by']['review']
    if rev_file.exists():
        rev = yaml.safe_load(rev_file.read_text(encoding='utf-8')) or {}
        for j, fnd in enumerate(rev.get('findings', [])):
            if not fnd.get('answer'):
                bad('REVIEW', f'{rev_file.name}#/findings/{j}', 'unanswered review finding')
        if said_rev == 'none run':
            bad('REVIEW', '/basis/written_by/review', 'review file exists but contract says none run')
    elif said_rev != 'none run':
        bad('REVIEW', '/basis/written_by/review', f'says "{said_rev}" but review file does not exist')

    def is_blocked(oid):
        return any((d.startswith('N-') and needs.get(d, {}).get('met') is not True) or d.startswith('O') for d in obs_by_id[oid].get('depends_on', []))

    judge_now = sum(1 for o in obligations if 'rule' in o['verdict'] and not is_blocked(o['id']))
    judge_wait = sum(1 for o in obligations if 'rule' in o['verdict'] and is_blocked(o['id']))
    opinions = sum(1 for o in obligations if 'opinion' in o['verdict'])
    withheld_n = sum(1 for o in obligations if 'withheld' in o['verdict'])
    report_n = sum(1 for o in obligations if 'none' in o['verdict'])
    lines_n = len(contract_path.read_text(encoding='utf-8').splitlines())

    out_lines = [f'[{ch}] {p}: {m}' for ch, p, m in findings]
    summary = (
        f'{req_name}: {kind}; {lines_n} lines; obligations {len(obligations)} '
        f'(judgeable_now {judge_now}, rule_waiting {judge_wait}, review_opinion {opinions}, withheld {withheld_n}, report {report_n}); '
        f'{len(findings)} findings'
    )
    for ln in out_lines:
        print(ln)
    print(summary)
    if not args.quiet:
        out_check.write_text('\n'.join(out_lines + [summary]) + '\n', encoding='utf-8', newline='\n')
    raise SystemExit(1 if findings else 0)


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')
    main()
