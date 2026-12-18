"""Deterministic Contract IR assembler (`intent.decision/1` + ontology -> `intent.contract/2`).

Works on any arbitrary request/decision/output path (zero hardcoded project directories).
Auto-populates self-contained planner facts (model profile, platform/pools/bandwidth/storage,
target boundary, node-type meanings, workload, operational metric definitions, verbatim
execution_constraints, misfits, target defects, canonical U-*/N-* items, and verbatim must-rules)
at zero LLM cost, and self-validates against contract.schema.json before writing.
"""
import hashlib
import json
import os
import pathlib
import re
import threading

import jsonschema
import yaml

from grounding_checks import (
    _req_id_re,
    baseline_arm_ids,
    build_polarity_map,
    delivery_problems,
    dimension_shape_error,
    exp_platform,
    expected_bound_basis,
    extract_grounding_facts,
    linked_uncomputed_reqs,
    obligation_compares_baseline,
    obligation_referenced_reqs,
    parent_winner_error,
    stock_evidence_description,
    policy_report_ref,
    norm_features,
    norm_report_ref,
)
import ground_core as ground

_YAML_LOADER = getattr(yaml, 'CSafeLoader', yaml.SafeLoader)
_BASE_DUMPER = getattr(yaml, 'CSafeDumper', yaml.SafeDumper)


class _FastPlainDumper(_BASE_DUMPER):
    def ignore_aliases(self, data):
        return True


def _fast_dump_yaml(data):
    return yaml.dump(data, Dumper=_FastPlainDumper, sort_keys=False, default_flow_style=None, width=100000, allow_unicode=True)
_N_INST_RE = re.compile(r'\bN-inst-[a-z0-9-]+\b')
_U_ID_RE = re.compile(r'\bU-[a-z0-9-]+\b')

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
SKILL_ROOT = SCRIPT_DIR.parent
REFS_DIR = SKILL_ROOT / 'references'
CHECKS = yaml.load((REFS_DIR / 'checks.yaml').read_text(encoding='utf-8'), Loader=_YAML_LOADER)

_CACHE_LOCK = threading.Lock()
_SCHEMA_VALIDATOR_CACHE: dict[tuple[str, str], jsonschema.Draft202012Validator] = {}
_CHECKS_CACHE: dict[tuple[str, str], dict] = {}
_ONTO_TARGET_CACHE: dict[tuple[str, str, str], dict] = {}
_INV_CACHE: dict[tuple[str, str, str, str], tuple] = {}


def _get_checks():
    p = REFS_DIR / 'checks.yaml'
    raw = p.read_bytes()
    key = (str(p), hashlib.sha256(raw).hexdigest())
    with _CACHE_LOCK:
        cached = _CHECKS_CACHE.get(key)
        if cached is not None:
            return cached
    loaded = yaml.load(raw.decode('utf-8'), Loader=_YAML_LOADER)
    with _CACHE_LOCK:
        if len(_CHECKS_CACHE) >= 16:
            _CHECKS_CACHE.clear()
        _CHECKS_CACHE[key] = loaded
    return loaded


def _get_validator(schema_path: pathlib.Path) -> jsonschema.Draft202012Validator:
    raw = schema_path.read_bytes()
    key = (str(schema_path), hashlib.sha256(raw).hexdigest())
    with _CACHE_LOCK:
        cached = _SCHEMA_VALIDATOR_CACHE.get(key)
        if cached is not None:
            return cached
    validator = jsonschema.Draft202012Validator(json.loads(raw.decode('utf-8')))
    with _CACHE_LOCK:
        if len(_SCHEMA_VALIDATOR_CACHE) >= 32:
            _SCHEMA_VALIDATOR_CACHE.clear()
        _SCHEMA_VALIDATOR_CACHE[key] = validator
    return validator


def _ontology_content_fp(onto: pathlib.Path) -> str:
    """Content SHA-256 fingerprint of all ontology/example YAML files read by Workspace + node-types."""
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
    so_check_p = onto / 'tools' / 'so_check.py'
    if so_check_p.is_file():
        with open(so_check_p, 'rb') as fh:
            entries.append(('tools/so_check.py', hashlib.file_digest(fh, 'sha256').hexdigest()))
    entries.sort()
    h = hashlib.sha256()
    for rel, dig in entries:
        h.update(f'{rel}\0{dig}\0'.encode('utf-8'))
    return h.hexdigest()


def _validation_engines_fp(onto: pathlib.Path) -> str:
    entries: list[tuple[str, str]] = []
    for sub in ('validation/engines', 'validation/held-out'):
        d = onto / sub
        if not d.is_dir():
            continue
        with os.scandir(d) as it:
            for de in it:
                if de.name.lower().endswith('.yaml') and de.is_file(follow_symlinks=True):
                    with open(de.path, 'rb') as fh:
                        entries.append((f'{sub}/{de.name}', hashlib.file_digest(fh, 'sha256').hexdigest()))
    entries.sort()
    h = hashlib.sha256()
    for rel, dig in entries:
        h.update(f'{rel}\0{dig}\0'.encode('utf-8'))
    return h.hexdigest()


def _cached_onto_bundle(onto: pathlib.Path, target_id: str) -> dict:
    fp = _ontology_content_fp(onto)
    key = (str(onto), fp, target_id)
    with _CACHE_LOCK:
        cached = _ONTO_TARGET_CACHE.get(key)
        if cached is not None:
            return cached
    so_check = ground.load_so_check(onto)
    ws = so_check.Workspace(onto)
    target = ws.objects[target_id]
    nt_doc = ground.load_node_types(onto)
    types_map = {t['id']: t for t in nt_doc['types']}
    so_text = ground.run_so_check(onto, target_id, ws=ws)
    target.pop('_derived_budgets', None)
    concl, findings, mechs = ground.parse_so_check(so_text)
    u_map = ground.canonical_u_map(findings)
    auto_defects = ground.detect_target_defects(ws, target)
    misfits = ground.compute_misfits(ws, target)
    bundle = {
        'ws': ws,
        'target': target,
        'nt_doc': nt_doc,
        'types': types_map,
        'concl': concl,
        'findings': findings,
        'mechs': mechs,
        'u_map': u_map,
        'auto_defects': auto_defects,
        'misfits': misfits,
        'target_sha': ground.sha256_norm(ws.files[target_id]),
        'nt_sha': ground.sha256_norm(onto / 'ontology/node-types.draft.yaml'),
    }
    with _CACHE_LOCK:
        if len(_ONTO_TARGET_CACHE) >= 32:
            _ONTO_TARGET_CACHE.clear()
        _ONTO_TARGET_CACHE[key] = bundle
    return bundle


def _cached_engine_inventory(onto: pathlib.Path, engine_name: str, revision: str):
    key = (str(onto), _validation_engines_fp(onto), engine_name, revision)
    with _CACHE_LOCK:
        cached = _INV_CACHE.get(key)
        if cached is not None:
            return cached
    res = ground.load_engine_inventory(onto, engine_name, revision)
    with _CACHE_LOCK:
        if len(_INV_CACHE) >= 64:
            _INV_CACHE.clear()
        _INV_CACHE[key] = res
    return res


def held_ids(verdict):
    w = verdict.get('withheld', [])
    return [w] if isinstance(w, str) else list(w)


def extract_model_profile(model):
    prof = {}
    int_props = ('layers', 'hidden_dim', 'vocab_size', 'context_length', 'attention_window_tokens', 'attention_windowed_layers')
    for st in model.get('statements') or []:
        prop = st.get('property')
        if prop in int_props and prop not in prof and st.get('value') is not None:
            prof[prop] = int(st['value'])
        elif prop == 'checkpoint_format' and prop not in prof and st.get('value') is not None:
            prof[prop] = str(st['value'])
        elif prop == 'attention_state_per_token' and prop not in prof and st.get('value') is not None:
            prof[prop] = f'{st["value"]} {st.get("unit", "")}'.strip()
    weights = {}
    for d in model.get('data') or []:
        if d.get('kind') == 'weight' and isinstance(d.get('size'), dict):
            w = {k: d['size'][k] for k in ('value', 'unit', 'unit_basis', 'status') if k in d['size']}
            if 'encoded_bits' in d:
                w['encoded_bits'] = d['encoded_bits']
            weights[d['id']] = w
    if weights:
        prof['weights'] = weights
    return prof


def extract_platform(hw, env):
    return exp_platform(hw, env)


def extract_target_boundary(target):
    b, ifc = target.get('boundary') or {}, target.get('interface') or {}
    out = {}
    for k in ('form', 'packaging'):
        if isinstance(b.get(k), dict):
            sub = {f: b[k][f] for f in ('value', 'status', 'resolution') if f in b[k]}
            if sub:
                out[k] = sub
    if isinstance(ifc, dict):
        i_out = {}
        for k in ('input', 'output'):
            if isinstance(ifc.get(k), dict) and 'modality' in ifc[k]:
                i_out[k] = ifc[k]['modality']
        if 'streaming' in ifc:
            i_out['streaming'] = ifc['streaming']
        if i_out:
            out['interface'] = i_out
    return out


def extract_req_definition(r, workload_def):
    defn = {}
    for k in ('pool', 'unit', 'unit_basis', 'accounting_boundary', 'timing_start', 'timing_end', 'includes_first_token', 'baseline', 'taskset', 'comparison'):
        if k in r and r[k] is not None:
            defn[k] = r[k]
    if 'unit_basis' not in defn and r.get('candidates'):
        bases = {c.get('unit_basis') for c in r['candidates'] if c.get('unit_basis')}
        if len(bases) == 1:
            defn['unit_basis'] = next(iter(bases))
    if 'unit' not in defn and 'its unit is gib' in str(r.get('note', '')).lower():
        defn['reported_unit'] = 'GiB'
    if 'workload' in r and r['workload'] and r['workload'] not in str(workload_def):
        defn['workload'] = r['workload']
    return defn


def extract_execution_constraints(req, grd=None):
    exec_c = {}
    req_c = req.get('constraints') or {}
    if 'allowed_effects' in req_c:
        exec_c['allowed_effects'] = list(req_c['allowed_effects'])
    if 'budget' in req_c:
        exec_c['budget'] = dict(req_c['budget'])
    g_ec = {}
    if isinstance(req.get('grounding'), dict) and isinstance(req['grounding'].get('execution_constraints'), dict):
        g_ec.update(req['grounding']['execution_constraints'])
    if isinstance(grd, dict) and isinstance(grd.get('grounding'), dict) and isinstance(grd['grounding'].get('execution_constraints'), dict):
        g_ec.update(grd['grounding']['execution_constraints'])
    for key in ('dimension_shape', 'parent_winner'):
        if key in req_c:
            exec_c[key] = req_c[key]
        elif key in g_ec:
            exec_c[key] = g_ec[key]
    if req.get('notes'):
        exec_c['operational_notes'] = list(req['notes'])
    return exec_c or None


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


def _delivery_pin_errors(req_delivery, dec_delivery):
    issues = []
    if 'mode' in req_delivery and 'mode' in dec_delivery and dec_delivery['mode'] != req_delivery['mode']:
        issues.append(('/delivery/mode', f'cannot override pinned delivery.mode {req_delivery["mode"]!r} with {dec_delivery["mode"]!r}'))
    if req_delivery.get('distinct') is True and 'distinct' in dec_delivery and dec_delivery['distinct'] is not True:
        issues.append(('/delivery/distinct', 'cannot weaken pinned delivery.distinct=true'))
    rmin, rmax = req_delivery.get('min_deliveries'), req_delivery.get('max_deliveries')
    dmin, dmax = dec_delivery.get('min_deliveries'), dec_delivery.get('max_deliveries')
    if type(rmin) is int:
        if type(dmin) is int and dmin < rmin:
            issues.append(('/delivery/min_deliveries', f'cannot lower pinned min_deliveries ({rmin}) to {dmin}'))
        if type(dmax) is int and dmax < rmin:
            issues.append(('/delivery/max_deliveries', f'max_deliveries ({dmax}) is below pinned min_deliveries ({rmin})'))
    if type(rmax) is int:
        if type(dmax) is int and dmax > rmax:
            issues.append(('/delivery/max_deliveries', f'cannot raise pinned max_deliveries ({rmax}) to {dmax}'))
        if type(dmin) is int and dmin > rmax:
            issues.append(('/delivery/min_deliveries', f'min_deliveries ({dmin}) exceeds pinned max_deliveries ({rmax})'))
    return issues


def arm_is_text(arm_id, arm=None, *, checks=None):
    eff_checks = checks if checks is not None else CHECKS
    if isinstance(arm, dict) and arm.get('role') and arm.get('is'):
        return arm['is']
    if arm_id in eff_checks['arm_texts']:
        return eff_checks['arm_texts'][arm_id]
    if arm_id.startswith('on-'):
        return f'the engine with the changes built in and only the {arm_id[3:]} feature switched on'
    if isinstance(arm, dict) and arm.get('role'):
        pack_ref = arm.get('pack') or arm.get('pack_id')
        suffix = f' on pack {pack_ref}' if pack_ref else ''
        return f'{arm["role"]} arm ({arm_id}){suffix}'
    raise ValueError(f'unknown arm id: {arm_id}')


def _load_ground_yaml(out_p, req_path):
    for cand in (out_p.parent / 'ground.yaml', req_path.parent / 'ground.yaml'):
        if cand.is_file():
            doc = yaml.load(cand.read_text(encoding='utf-8'), Loader=_YAML_LOADER)
            if isinstance(doc, dict):
                return doc
    return None


def assemble_contract(onto_dir, target_id, request_path, decision_path, out_path, review_path=None):
    onto = pathlib.Path(onto_dir).resolve()
    req_path = pathlib.Path(request_path).resolve()
    dec_path = pathlib.Path(decision_path).resolve()
    out_p = pathlib.Path(out_path).resolve()

    req_raw = req_path.read_bytes()
    req = json.loads(req_raw.decode('utf-8'))
    dec_text = dec_path.read_text(encoding='utf-8')
    dec = yaml.load(dec_text, Loader=_YAML_LOADER)
    checks = _get_checks()

    errs = list(_get_validator(REFS_DIR / 'decision.schema.json').iter_errors(dec))
    if errs:
        return False, [f'[DECISION-SHAPE] /{"/".join(map(str, e.absolute_path))}: {e.message}' for e in errs]
    if 'delivery' in dec:
        d_errs = delivery_problems(dec['delivery'])
        if d_errs:
            return False, [f'[DELIVERY] {path}: {msg}' for path, msg in d_errs]

    bundle = _cached_onto_bundle(onto, target_id)
    ws = bundle['ws']
    target = bundle['target']
    nt_doc = bundle['nt_doc']
    TYPES = bundle['types']
    concl = bundle['concl']
    mechs = bundle['mechs']
    u_map = bundle['u_map']
    auto_defects = bundle['auto_defects']
    misfits = bundle['misfits']

    engine_name = req['source']['repository'].rstrip('/').split('/')[-1]
    revision = req['source']['revision']
    inv, mapping = _cached_engine_inventory(onto, engine_name, revision)
    inv_rev = str(inv['revision']).split()[0] if inv and inv.get('revision') else None
    inv_fresh = bool(inv and mapping and ground.rev_matches(revision, inv_rev))

    req_id = dec['request_id']
    kind = dec['objective']['kind']
    kind_cfg = checks['kinds'][kind]

    rev_p = pathlib.Path(review_path) if review_path else (out_p.parent / 'review.yaml')
    if not rev_p.exists():
        alt_rev = out_p.parent / f'{req_id}.review.yaml'
        if alt_rev.exists():
            rev_p = alt_rev
    review_state = rev_p.name if rev_p.exists() else 'none run'

    wb = dec.get('written_by') or {}
    basis = {
        'request': {
            'sha256': hashlib.sha256(req_raw.replace(b'\r\n', b'\n')).hexdigest(),
            'origin': req.get('origin', 'team/planner request (no origin field in request JSON)'),
        },
        'target': {
            'spec': target_id,
            'sha256': bundle['target_sha'],
            'checked': concl,
        },
        'node_types': {
            'draft': nt_doc['draft_version'],
            'sha256': bundle['nt_sha'],
        },
        'written_by': {
            'agent': wb.get('agent', 'intent-compiler skill agent'),
            'assembler': 'intent_compile.py (v5.2)',
            'instructions': wb.get('instructions', 'SKILL.md'),
            'review': review_state,
        },
    }

    cp = target['delivery']['model_checkpoint']
    model_obj = ws.objects[target['given']['model']]
    hw = ws.objects[target['given']['hardware']]
    env_obj = ws.objects.get(target['given'].get('environment'))
    grd_doc = _load_ground_yaml(out_p, req_path)
    facts, g_errs = extract_grounding_facts(req, target, model_obj, hw, grd=grd_doc)
    if g_errs:
        return False, [f'[GROUNDING] {p}: {m}' for p, m in g_errs]
    ws_res = req.get('workspace_resources') or None
    code_dir = ws_res.get('code_dir') if isinstance(ws_res, dict) else None
    desc_status = (
        f'described at pinned revision ({inv_rev[:8]})' if inv_fresh
        else (f'stale (stored description is at {inv_rev[:8]}, pinned is {revision[:8]})' if inv_rev else 'no stored engine description')
    )
    local_unverified = ground.code_dir_unverified(code_dir)
    if local_unverified:
        desc_status += (' + local uncommitted drift (unverified)' if code_dir['is_git']
                        else ' + unversioned local snapshot (unverified)')
    engine_sec = {
        'name': engine_name,
        'repository': req['source']['repository'],
        'revision': revision,
        **({'stock_revision': facts['stock_revision']} if facts['stock_revision'] else {}),
        'description_status': desc_status,
    }
    if code_dir:
        lw = {'resource_id': code_dir['id'], 'dirty': bool(code_dir.get('dirty', False))}
        if 'changed_files_count' in code_dir:
            lw['changed_files_count'] = int(code_dir['changed_files_count'])
        engine_sec['local_workspace'] = lw
    model_prof = extract_model_profile(model_obj)
    tb = extract_target_boundary(target)
    model_sec = {
        'name': req['target']['model'],
        'description': target['given']['model'],
        'checkpoint': {k: cp[k] for k in ('value', 'resolution', 'status') if k in cp},
        **({'profile': model_prof} if model_prof else {}),
    }
    for fk in ('pack_id', 'quant', 'recipe', 'pack_manifest_sha256', 'files', 'packs', 'reference_pack'):
        if fk in facts['model']:
            model_sec[fk] = facts['model'][fk]
    machine_sec = {
        'name': req['target']['hardware'],
        **({'physical_target': facts['physical_target']} if facts['physical_target'] else {}),
        'hardware': target['given']['hardware'],
        'environment': target['given']['environment'],
        'platform': extract_platform(hw, env_obj),
    }
    subject = {
        'engine': engine_sec,
        'model': model_sec,
        'machine': machine_sec,
        **({'target_boundary': tb} if tb else {}),
    }

    clean_misfits = [{k: v for k, v in m.items() if k != 'ratio'} for m in misfits]
    chosen_because = dec['objective'].get('because')
    if chosen_because is None and clean_misfits and kind != 'deliver':
        chosen_because = [m['id'] for m in clean_misfits]
    if chosen_because:
        subject['misfit'] = [m for m in clean_misfits if m['id'] in chosen_because]

    auto_needs = {}

    objective = {
        'kind': kind,
        'request': req['description'],
        'in_target_terms': dec['objective']['in_target_terms'],
    }
    if facts['features']:
        objective['features'] = facts['features']
    elif dec['objective'].get('features'):
        dec_feats, df_errs = norm_features(dec['objective']['features'])
        if df_errs:
            return False, [f'[GROUNDING] {p}: {m}' for p, m in df_errs]
        if dec_feats:
            objective['features'] = dec_feats
    if chosen_because:
        objective['because'] = chosen_because
    if 'not_also' in dec['objective']:
        objective['not_also'] = dec['objective']['not_also']

    mech_id = dec['objective'].get('mechanism')
    if mech_id and mech_id in mechs:
        verdict, rows = mechs[mech_id]
        mech_doc = ws.objects[mech_id]
        unk = []
        for status, words, _, found in rows:
            if status == 'unknown':
                b = next(x for x in mech_doc['because'] if x['text'] == words)
                prop = (b.get('args') or {}).get('property')
                nid = f'N-mech-{prop.replace("_", "-")}' if prop else 'N-mech-unknown'
                unk.append({'text': words, **({'property': prop} if prop else {}), 'need': nid})
                auto_needs[nid] = {
                    'id': nid, 'need': 'evidence',
                    'says': f'Unknown precondition of {mech_id}: "{words}" ({found}).',
                    'met': False,
                    'precondition_of': mech_id,
                    'settled_by': f'a characterize run producing a workload profile for {prop or "this precondition"}',
                }
        objective['rests_on'] = {'mechanism': mech_id, 'on_this_target': verdict, 'unknown_preconditions': unk}

    scope_parts = []
    for p in dec['scope']['parts']:
        nt = TYPES.get(p['node_type'])
        entry = {'node_type': p['node_type'], 'role': p['role']}
        if nt and 'summary' in nt:
            entry['meaning'] = nt['summary']
        for k in ('why', 'change', 'stays', 'optional', 'required'):
            if k in p:
                entry[k] = p[k]
        scope_parts.append(entry)

    scope = {'means': kind_cfg['means'], 'parts': scope_parts}
    if kind_cfg['means'] == 'open':
        scope['changed_parts'] = 'open'
    if 'means_bounded_by' in dec['scope']:
        scope['means_bounded_by'] = dec['scope']['means_bounded_by']

    changed_types = [p['node_type'] for p in scope_parts if p['role'] == 'changed']
    relied_types = [p['node_type'] for p in scope_parts if p['role'] == 'relied_on']
    through = set()

    if inv_fresh:
        known = set(TYPES)
        realises = {
            part['id']: [t for t in [mapping.get('assignment', {}).get(part['id'])] + mapping.get('also', {}).get(part['id'], []) if t in known]
            for part in inv.get('parts', [])
        }
        for sp in scope_parts:
            sp['in_engine'] = [e for e, ts in realises.items() if sp['node_type'] in ts]
        if kind_cfg['engine_changed'] and changed_types and not local_unverified:
            for tid in changed_types:
                if not TYPES.get(tid, {}).get('indirect_effect'):
                    continue
                for ep, ts in realises.items():
                    if tid not in ts:
                        continue
                    through.update(ts)
                    inv_part = next(x for x in inv['parts'] if x['id'] == ep)
                    for g in inv_part.get('gives', []):
                        through.update(realises.get(g['to'], []))
            for tid in sorted(through - set(changed_types) - set(relied_types)):
                nt = TYPES.get(tid) or {}
                scope_parts.append({
                    'node_type': tid, 'role': 'acted_through',
                    **({'meaning': nt['summary']} if 'summary' in nt else {}),
                    'in_engine': [e for e, ts in realises.items() if tid in ts],
                })
            scope['acted_through_status'] = f'derived from engine description at pinned revision ({inv_rev[:8]})'
    elif kind_cfg['engine_changed']:
        auto_needs['N-desc'] = {
            'id': 'N-desc', 'need': 'description',
            'says': f'Engine parts description at pinned revision {revision[:8]} (stored inventory is at {inv_rev[:8] if inv_rev else "none"}).',
            'met': False,
            'settled_by': 'an inspect/description obligation or characterize task on the pinned revision',
        }
        if changed_types:
            scope['acted_through_status'] = f'unknown until N-desc (stored description is at {inv_rev[:8] if inv_rev else "none"}, pinned is {revision[:8]})'

    if local_unverified:
        scope['acted_through_status'] = 'omitted: local code_dir has unverified changes (requires N-local-diff)'
        snapshot = (f'{code_dir["changed_files_count"]} changed file(s)' if code_dir['is_git']
                    else f'unversioned snapshot with {code_dir["file_count"]} file(s)')
        auto_needs['N-local-diff'] = {
            'id': 'N-local-diff', 'need': 'description', 'met': False,
            'says': f'Inspect {code_dir["id"]} ({snapshot}) relative to pinned revision {revision}.',
            'settled_by': 'inspecting local code_dir diff against the pinned revision and updating the engine component description before patching',
        }

    obligations = [dict(o) for o in dec['obligations']]
    for o in obligations:
        if o.get('form') == 'bound' and isinstance(o.get('bound'), dict) and 'basis' not in o['bound']:
            b = dict(o['bound'])
            derived_basis = expected_bound_basis(b.get('relation'))
            if derived_basis:
                ordered = {'relation': b['relation'], 'basis': derived_basis}
                for bk, bv in b.items():
                    if bk not in ordered:
                        ordered[bk] = bv
                o['bound'] = ordered
    next_o = max((int(o['id'][1:]) for o in obligations), default=0) + 1

    if kind_cfg['engine_changed']:
        impl_obs = [o['id'] for o in obligations if o['from'].get('item') in ('SOURCE', 'IMPLEMENT')]
        fallback_obs = [o['id'] for o in obligations if o['from'].get('item') in ('BUILD', 'DECLARE')]
        review_dep = impl_obs[:1] or fallback_obs[:1]
        existing_musts = {
            (o['from'].get('part'), o['statement'])
            for o in obligations if o['from'].get('origin') == 'node_type_rule'
        }
        for tid in changed_types + relied_types:
            for r in TYPES.get(tid, {}).get('rules', []):
                if r['strength'] != 'must' or (tid, r['rule']) in existing_musts:
                    continue
                ob = {
                    'id': f'O{next_o}', 'form': 'report', 'statement': r['rule'],
                    'from': {'origin': 'node_type_rule', 'part': tid},
                    'observe': f'code review of the changed engine against this must-rule of {tid}',
                    'judged_by': 'review',
                    'verdict': {
                        'opinion': 'Code-level invariant; checked by human/agent review of the diff, recorded as a reviewed opinion rather than an automated pass/fail verdict.',
                        'reviewer': 'engine code reviewer',
                        'who_could_automate': 'adding a concurrency/runtime stress-test instrument covering this invariant',
                    },
                }
                if review_dep:
                    ob['depends_on'] = list(review_dep)
                obligations.append(ob)
                next_o += 1
        if kind_cfg['means'] == 'open' and not any(o['from'].get('item') == 'MUST-DECLARED' for o in obligations):
            ob = {
                'id': f'O{next_o}', 'form': 'report',
                'statement': 'Every `must` rule of every node type named by the change description holds in the changed engine.',
                'from': {'origin': 'node_type_rule', 'item': 'MUST-DECLARED'},
                'observe': 'code review of the implemented change against the `must` rules of every node type named in the change description',
                'judged_by': 'review',
                'verdict': {
                    'opinion': 'Recorded as a reviewed opinion once the implementation and change description exist; not an automated pass/fail verdict.',
                    'reviewer': 'engine code reviewer',
                    'who_could_automate': 'adding automated tests per declared invariant',
                },
            }
            if review_dep:
                ob['depends_on'] = list(review_dep)
            obligations.append(ob)
            next_o += 1

    for o in obligations:
        if o['from'].get('origin') == 'output_level':
            if kind_cfg['means'] == 'named':
                if local_unverified:
                    o['levels'] = {'status': 'unbounded until N-local-diff (local code_dir is unverified)'}
                elif inv_fresh:
                    levels_through = sorted(through - set(changed_types))
                    lv_order = [x['id'] for x in nt_doc['effect_levels']]
                    reach = [lv for lv in lv_order if any(lv in TYPES[t]['effect_on_output'] for t in changed_types + levels_through if t in TYPES)]
                    o['levels'] = {'status': f'from pinned revision ({inv_rev[:8]})', 'can_reach': reach, 'through': levels_through}
                else:
                    o['levels'] = {'status': f'unbounded until N-desc (stored description is at {inv_rev[:8] if inv_rev else "none"}, not pinned {revision[:8]})'}
            elif kind_cfg['means'] == 'open':
                o['levels'] = {'status': 'open until change description names touched node types'}

    REQS = {r['id']: r for r in target['contract']['requirements']}
    workload_obj = target['contract']['workload']
    workload_def = workload_obj.get('value', '')
    used_reqs = set()
    for o in obligations:
        if o['from'].get('requirement') in REQS:
            used_reqs.add(o['from']['requirement'])
        watched = o.get('observe', '') + ' ' + str((o.get('bound') or {}).get('against', ''))
        for rid in REQS:
            if rid in watched and _req_id_re(rid).search(watched):
                used_reqs.add(rid)
        for rid in (o.get('deliverable') or {}).get('verifies', []):
            if rid in REQS:
                used_reqs.add(rid)

    observed = {}
    for rid in [r['id'] for r in target['contract']['requirements'] if r['id'] in used_reqs]:
        r = REQS[rid]
        quantity, _, direction, _ = ground.requirement_measure(ws, r)
        entry = {
            'quantity': quantity,
            'kind': r['kind'],
            'polarity': direction,
        }
        if 'status' in r:
            entry['status'] = r['status']
        defn = extract_req_definition(r, workload_def)
        if defn:
            entry['definition'] = defn
        state = {}
        if 'candidates' in r:
            state['candidates'] = [
                f'{x["value"]} {x["unit"]}' + (f' ({x["unit_basis"]})' if x.get('unit_basis') else '')
                for x in r['candidates']
            ]
        if 'value' in r and r['kind'] == 'pass_fail':
            state['value'] = r['value']
            if 'unit' in r:
                state['unit'] = r['unit']
        uid = f'U-{rid}'
        if uid in u_map and any(uid in held_ids(o['verdict']) for o in obligations):
            state['undecided'] = uid
        if state:
            entry['state'] = state
        observed[rid] = entry

    arms = []
    for a in dec['arms']['list']:
        a_out = {'id': a['id'], 'is': arm_is_text(a['id'], a, checks=checks), 'settings': a['settings']}
        for ak in ('role', 'from', 'pack', 'pack_id'):
            if ak in a and a[ak]:
                a_out[ak] = a[ak]
        arms.append(a_out)
    ev_screen = ground.screen_evidence(ws, target, target_id, engine_name, revision, list(observed))
    comparable_ids = [e['evidence'] for e in ev_screen if not e['fails']]
    same_em = [e for e in ev_screen if 'engine' not in e['fails'] and 'machine' not in e['fails']]
    fail_reasons = sorted({f for e in same_em for f in e['fails']})
    seen_models = sorted({e['model'] for e in same_em})
    screened_summary = (
        f'{len(same_em)} stored run(s) on {engine_name}/{target["given"]["hardware"]}: 0 comparable '
        f'(fail {", ".join(fail_reasons)}; stored models: {"; ".join(seen_models)})'
        if same_em else '0 stored runs on this engine and machine'
    )

    measured_reqs = [rid for rid, entry in observed.items() if ws.quantities.get(entry['quantity'], {}).get('role') == 'measurement']
    auto_needs['N-baseline'] = {
        'id': 'N-baseline', 'need': 'evidence',
        'says': f'Comparable baseline evidence for reference arm on {target["given"]["model"]} at {revision[:8]} with matching settings (including two-run repeatability spread).',
        'met': bool(comparable_ids),
        'comparable_evidence_for': measured_reqs,
        'screened_summary': screened_summary,
        'settled_by': 'a characterize contract on this subject with matching reference settings',
    }
    for d in auto_defects:
        nid = d.get('implies_instrument_need')
        if nid:
            rid = d['about'].split('.')[2]
            auto_needs[nid] = {
                'id': nid, 'need': 'instrument',
                'says': f'Measurement instrument computing {rid} as the target defines it (currently not computed).',
                'met': False,
                'for_requirement': rid,
                'owner': d['owner'],
                'settled_by': f'adding compliant {rid} accounting to the bench measurement tool',
            }

    srr = facts['measurement'].get('stock_report_ref')
    if dec['arms'].get('stock_report_ref') is not None:
        decision_ref, errors = norm_report_ref(dec['arms']['stock_report_ref'])
        if errors or srr is None or decision_ref != srr:
            return False, ['[GROUNDING] /measurement/stock_report_ref: decision reference must match grounded facts']
    ssp = facts['measurement'].get('shared_stock_policy') or dec['arms'].get('shared_stock_policy')

    reference_evidence = comparable_ids or f'none comparable ({screened_summary})'
    if srr is not None:
        stock_evidence = stock_evidence_description(srr)
        if ssp is None:
            ssp = {
                'mode': 'reuse_compatible_or_measure_once', 'reuse_compatible': True,
                'measure_once_on_miss': True, 'owner': 'lab_manager',
                'stock_report_ref': policy_report_ref(srr),
            }
            for idx, arm in enumerate(arms):
                aid = arm['id']
                role = arm.get('role')
                if not role:
                    name = aid.lower()
                    if 'parent' in name or 'run1' in name:
                        role = 'parent'
                    elif 'stock' in name:
                        role = 'stock'
                    elif 'ref' in name or (idx == 0 and len(arms) > 1):
                        role = 'reference'
                if role in ('stock', 'baseline') or (role == 'reference' and 'cross_quant_reference_arm' not in ssp):
                    ssp.setdefault('stock_arm', aid)
                elif role in ('parent', 'cross_quant_reference'):
                    ssp.setdefault(role + '_arm', aid)
            parent_report = ((facts['provenance'].get('parent') or {}).get('report_ref')
                             or facts['provenance'].get('parent_report_ref'))
            if parent_report:
                ssp['parent_report_ref'] = policy_report_ref(parent_report)
        reference_evidence = comparable_ids or stock_evidence
        auto_needs['N-baseline'].update(met=True, screened_summary=stock_evidence,
                                        settled_by='stock report with shared stock policy')

    measurement = {
        'workload': {
            'from': f'{target_id}#contract.workload',
            'status': workload_obj.get('status', 'stated'),
            'definition': workload_def,
        },
        'arms': arms,
        **({'held_equal': dec['arms']['held_equal']} if dec['arms'].get('held_equal') else {}),
        **({'recorded_settings': dec['arms']['recorded_settings']} if dec['arms'].get('recorded_settings') else {}),
        'observed': observed,
        **({'not_observed': dec['not_observed']} if dec.get('not_observed') else {}),
        'reference_evidence': reference_evidence,
        **({'stock_report_ref': srr} if srr is not None else {}),
        **({'shared_stock_policy': ssp} if ssp is not None else {}),
    }

    extra_u = {u['id']: u for u in dec.get('extra_undecided', [])}
    extra_n = {
        n['id']: {'id': n['id'], 'need': n['need'], 'says': n['says'], 'met': False,
                  **{k: n[k] for k in ('for_requirement', 'produced_by_node_type', 'owner') if k in n},
                  'settled_by': n['settled_by']}
        for n in dec.get('extra_needs', [])
    }

    base_arms = baseline_arm_ids(arms)
    has_stock_policy = bool(srr is not None and ssp is not None)
    needs_base_attach = (not isinstance(reference_evidence, list)) and (not has_stock_policy)
    polarity_map = build_polarity_map(checks, ws.quantities)
    linked_uncomp = linked_uncomputed_reqs(target, polarity_map)
    inst_need_by_req = {
        n['for_requirement']: nid
        for nid, n in auto_needs.items()
        if n.get('need') == 'instrument' and n.get('for_requirement')
    }
    known_needs = {**auto_needs, **extra_n}

    def _settled_by_ob(nid, oid):
        return bool(re.search(r'\b' + re.escape(oid) + r'\b', str(known_needs.get(nid, {}).get('settled_by', ''))))

    for o in obligations:
        deps = list(o.get('depends_on') or [])
        changed_deps = False
        if (
            needs_base_attach
            and obligation_compares_baseline(o, kind, base_arms)
            and 'N-baseline' not in deps
            and not _settled_by_ob('N-baseline', o['id'])
        ):
            deps.append('N-baseline')
            changed_deps = True
        o_reqs = obligation_referenced_reqs(o, REQS)
        for rid in [r['id'] for r in target['contract']['requirements'] if r['id'] in o_reqs]:
            req_inst_target = linked_uncomp.get(rid)
            if not req_inst_target:
                continue
            if any(
                d.startswith('N-')
                and known_needs.get(d, {}).get('need') == 'instrument'
                and known_needs[d].get('for_requirement') == req_inst_target
                for d in deps
            ):
                continue
            nid = inst_need_by_req.get(req_inst_target)
            if nid and nid not in deps and not _settled_by_ob(nid, o['id']):
                deps.append(nid)
                changed_deps = True
        for ri in _N_INST_RE.findall(str((o.get('verdict') or {}).get('instrument', ''))):
            if ri in auto_needs and ri not in deps and not _settled_by_ob(ri, o['id']):
                deps.append(ri)
                changed_deps = True
        if changed_deps:
            o['depends_on'] = deps

    ref_u, ref_n = set(), set()
    if local_unverified:
        ref_n.add('N-local-diff')
    if 'means_bounded_by' in scope:
        ref_u.add(scope['means_bounded_by'])
    for a in arms:
        ref_u.update(_U_ID_RE.findall(a['settings']))
    for o in obligations:
        ref_u.update(held_ids(o['verdict']))
        for d in o.get('depends_on', []):
            if d.startswith('N-'):
                ref_n.add(d)
    for p in scope_parts:
        tn = (p.get('change') or {}).get('takes_from_need')
        if tn:
            ref_n.add(tn)
    if 'rests_on' in objective:
        for u in objective['rests_on']['unknown_preconditions']:
            ref_n.add(u['need'])

    unresolved, final_u = [], []
    for uid in sorted(ref_u):
        if uid in u_map:
            final_u.append(dict(u_map[uid]))
        elif uid in extra_u:
            final_u.append(dict(extra_u[uid]))
        else:
            unresolved.append(f'undecided item {uid}')

    provided_by = {}
    if isinstance(ws_res, dict):
        for ds in ws_res.get('datasets') or []:
            sn = ds.get('satisfies_need')
            if sn:
                if sn in provided_by:
                    return False, [f'[ASSEMBLE-ERROR] multiple datasets bind input need "{sn}"']
                provided_by[sn] = ds
                ref_n.add(sn)
                auto_needs.setdefault(sn, {
                    'id': sn,
                    'need': 'input',
                    'says': f'Provided by workspace dataset {ds["id"]} (role: {ds["role"]}, sha256: {ds["sha256"][:12]}).',
                    'met': False,
                    'settled_by': f'generating {sn} from the target workload',
                })

    all_needs = dict(auto_needs)
    for nid, n_obj in extra_n.items():
        if nid == 'N-local-diff' and local_unverified:
            continue
        merged = dict(all_needs.get(nid, {}))
        merged.update(n_obj)
        all_needs[nid] = merged
    final_n = []
    for nid in sorted(ref_n):
        if nid in all_needs:
            n_item = dict(all_needs[nid])
            if nid in provided_by:
                ds = provided_by[nid]
                rid = ds['id']
                if n_item['need'] != 'input' or ground.is_non_input_need(nid):
                    return False, [f'[ASSEMBLE-ERROR] dataset "{rid}" cannot bind non-input need "{nid}" (need={n_item["need"]})']
                status = ground.dataset_supply_status(ds)
                n_item['met'] = False
                n_item['supplied'] = {'resource_id': rid, 'status': status}
                if status == 'needs_qualification':
                    oid = f'O{next_o}'
                    next_o += 1
                    obligations.append({
                        'id': oid, 'form': 'invariant',
                        'statement': f'Qualify workspace dataset {rid} ({ds["role"]}, sha256 {ds["sha256"][:12]}) against target model dimensions, engine loading, and provenance before using it to satisfy {nid}.',
                        'from': {'origin': 'request', 'field': 'workspace_resources.datasets', 'item': rid},
                        'observe': f'runtime qualification of workspace dataset {rid} for {nid}',
                        'judged_by': 'inspection',
                        'verdict': {
                            'rule': f'Workspace dataset {rid} loads cleanly in the target engine, matches target model dimensions and schema, and passes provenance check for {nid}; otherwise reject and fall back to generating {nid}.',
                            'instrument': 'workspace input qualification check',
                        },
                    })
                    n_item['settled_by'] = f'runtime qualification ({oid}) of workspace dataset {rid}, or generating {nid} from the target workload'
            final_n.append(n_item)
        else:
            unresolved.append(f'need {nid}')

    if unresolved:
        canonical = f'needs [{", ".join(sorted(auto_needs))}], undecided [{", ".join(sorted(u_map))}]'
        return False, [
            f'[ASSEMBLE-ERROR] referenced {item} is not defined. Canonical IDs for this target: {canonical}. '
            'Use an existing canonical ID or declare the new item under extra_needs or extra_undecided.'
            for item in unresolved
        ]

    rel_defects = [
        {k: v for k, v in d.items() if k != 'implies_instrument_need'}
        for d in auto_defects
        if any(f'contract.requirements.{rid}.' in d['about'] for rid in observed)
    ] + dec.get('extra_target_defects', [])

    open_sec = {'undecided': final_u, 'needs': final_n}
    if rel_defects:
        open_sec['target_defects'] = rel_defects

    exec_c = extract_execution_constraints(req, grd=grd_doc)
    if exec_c:
        if 'dimension_shape' in exec_c and (ds_err := dimension_shape_error(exec_c['dimension_shape'])):
            return False, [f'[GROUNDING] /execution_constraints/dimension_shape: {ds_err}']
        if 'parent_winner' in exec_c and (pw_err := parent_winner_error(exec_c['parent_winner'])):
            return False, [f'[GROUNDING] /execution_constraints/parent_winner: {pw_err}']
    prov_sec = dict(facts['provenance'])
    req_delivery = _request_delivery(req)
    if req_delivery and 'delivery' in dec:
        pin_errs = _delivery_pin_errors(req_delivery, dec['delivery'])
        if pin_errs:
            return False, [f'[DELIVERY] {p}: {m}' for p, m in pin_errs]
        delivery_sec = {**req_delivery, **dec['delivery']}
    elif 'delivery' in dec:
        delivery_sec = dict(dec['delivery'])
    elif req_delivery:
        delivery_sec = dict(req_delivery)
    else:
        delivery_sec = None
    if delivery_sec is not None:
        d_errs = delivery_problems(delivery_sec)
        if d_errs:
            return False, [f'[DELIVERY] {p}: {m}' for p, m in d_errs]
    has_grounded = (
        any(facts[k] for k in ('physical_target', 'model', 'stock_revision', 'provenance', 'measurement', 'features'))
        or bool(objective.get('features'))
        or delivery_sec is not None
        or any('role' in a for a in arms)
    )
    contract_meta = {'id': req_id, 'version': 1, 'state': 'draft'}
    if has_grounded:
        contract_meta.update(state='accepted', disposition='resolved')
    contract = {
        'schema': 'intent.contract/2',
        'contract': contract_meta,
        'basis': basis,
        **({'provenance': prov_sec} if prov_sec else {}),
        'objective': objective,
        'subject': subject,
        **({'workspace_resources': ws_res} if ws_res else {}),
        'scope': scope,
        **({'proposals': dec['proposals']} if dec.get('proposals') else {}),
        'obligations': obligations,
        'measurement': measurement,
        **({'execution_constraints': exec_c} if exec_c else {}),
        **({'delivery': delivery_sec} if delivery_sec is not None else {}),
        'open': open_sec,
    }

    c_errs = list(_get_validator(REFS_DIR / 'contract.schema.json').iter_errors(contract))
    if c_errs:
        return False, [f'[ASSEMBLE-SCHEMA] /{"/".join(map(str, e.absolute_path))}: {e.message}' for e in c_errs]

    out_p.parent.mkdir(parents=True, exist_ok=True)
    text = _fast_dump_yaml(contract)
    out_p.write_text(text, encoding='utf-8', newline='\n')
    dec_lines = len(dec_text.splitlines())
    return True, f'assembled {out_p.name}: {len(text.splitlines())} lines (from {dec_path.name}: {dec_lines} lines)'
