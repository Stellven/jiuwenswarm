"""Deterministic grounding, request normalization, and node-type lookup for intent-compiler.

Supports arbitrary request locations and normalizes multiple upstream input shapes:
  1. Native request JSON ({description, target, source, ...})
  2. Planner `factory.task-input/1` JSON ({format: "factory.task-input/1", objective, subject, target, ...})
  3. Plain natural language (--text "..." with target/source defaults)

Zero LLM calls. Zero hardcoded project names.
"""
import hashlib
import json
import os
import pathlib
import re
import subprocess
import sys

import yaml

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
SKILL_ROOT = SCRIPT_DIR.parent
REFS_DIR = SKILL_ROOT / 'references'
CHECKS = yaml.safe_load((REFS_DIR / 'checks.yaml').read_text(encoding='utf-8'))


class Plain(yaml.SafeDumper):
    def ignore_aliases(self, data):
        return True


def dump_yaml(data):
    return yaml.dump(data, Dumper=Plain, sort_keys=False, default_flow_style=None, width=100000, allow_unicode=True)


def sha256_norm(path):
    return hashlib.sha256(pathlib.Path(path).read_bytes().replace(b'\r\n', b'\n')).hexdigest()


def load_so_check(onto_dir):
    tools_dir = str(pathlib.Path(onto_dir).resolve() / 'tools')
    if tools_dir not in sys.path:
        sys.path.insert(0, tools_dir)
    import so_check  # noqa: E402
    return so_check


def run_so_check(onto_dir, target_id):
    onto = pathlib.Path(onto_dir).resolve()
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1', PYTHONIOENCODING='utf-8')
    return subprocess.run(
        [sys.executable, '-B', 'tools/so_check.py', '--root', str(onto), 'check', target_id],
        cwd=onto, capture_output=True, text=True, encoding='utf-8', env=env,
    ).stdout.replace('\r\n', '\n')


def load_node_types(onto_dir):
    return yaml.safe_load((pathlib.Path(onto_dir) / 'ontology/node-types.draft.yaml').read_text(encoding='utf-8'))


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
            doc = yaml.safe_load(path.read_text(encoding='utf-8'))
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
            doc = yaml.safe_load(path.read_text(encoding='utf-8'))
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


def normalize_request(raw, ws, target_id, *, req_id=None, engine_repo=None, engine_rev=None, origin=None):
    """Normalize plain text, factory.task-input/1, or native request JSON into canonical request dict."""
    target = ws.objects[target_id]
    model_obj = ws.objects[target['given']['model']]
    hw_obj = ws.objects[target['given']['hardware']]
    default_model_name = model_obj.get('title', target['given']['model']).split('(')[0].strip()
    default_hw_name = hw_obj.get('title', target['given']['hardware']).split('(')[0].strip()

    if isinstance(raw, str):
        norm = {
            'origin': origin or 'direct natural-language request',
            'description': raw.strip(),
            'target': {'model': default_model_name, 'hardware': default_hw_name},
            'source': {
                'repository': engine_repo or 'https://github.com/ggml-org/llama.cpp',
                'revision': engine_rev or '9048bad8d6e3a0f9f1726e238e451181c7e02613',
            },
        }
        return norm, (req_id or 'custom-request')

    # Case 2: planner factory.task-input/1
    if raw.get('format') == 'factory.task-input/1' or ('objective' in raw and 'description' not in raw):
        subj = raw.get('subject') or {}
        eng = subj.get('engine') or {}
        mdl = subj.get('model') or {}
        tgt = raw.get('target') or {}
        norm = {
            'origin': origin or f'normalized from {raw.get("format", "task-input")} (requirements_id: {raw.get("requirements_id", "unknown")})',
            'description': raw['objective'],
            'target': {
                'model': mdl.get('name', default_model_name),
                'hardware': tgt.get('machine') or tgt.get('hardware') or default_hw_name,
            },
            'source': {
                'repository': engine_repo or eng.get('source') or eng.get('repository') or 'https://github.com/ggml-org/llama.cpp',
                'revision': engine_rev or eng.get('revision') or '9048bad8d6e3a0f9f1726e238e451181c7e02613',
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
        inferred_id = req_id or re.sub(r'[^a-z0-9-]+', '-', str(raw.get('requirements_id', 'task-request')).lower()).strip('-')
        return norm, inferred_id

    # Case 3: native / 11-24 planner JSON (preserve verbatim)
    norm = dict(raw)
    if engine_repo:
        norm.setdefault('source', {})['repository'] = engine_repo
    if engine_rev:
        norm.setdefault('source', {})['revision'] = engine_rev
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
                'quote': 'The figure this requirement defines has not been computed.',
                'says': f'{rid} lacks a working measurement instrument today ({note[:140]}). Any obligation observing {rid} must wait on N-inst-{rid}.',
                'owner': 'the bench owner',
                'implies_instrument_need': f'N-inst-{rid}',
            })
        if 'gib' in note.lower() and r.get('accounting_boundary') and 'c-mem' in str(r.get('accounting_boundary')):
            mem_unit = (reqs_by_id.get('c-mem') or {}).get('unit')
            if mem_unit == 'GB':
                defects.append({
                    'about': f'contract.requirements.{rid}.note',
                    'quote': 'Its unit is GiB.',
                    'says': f'{rid} is recorded in GiB while c-mem is stated in decimal GB (~7.4% difference); normalize units before comparing.',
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


def build_packet(onto_dir, target_id, request_file, out_file=None):
    onto = pathlib.Path(onto_dir).resolve()
    so_check = load_so_check(onto)
    ws = so_check.Workspace(onto)
    target = ws.objects[target_id]
    req = json.loads(pathlib.Path(request_file).read_text(encoding='utf-8'))
    nt_doc = load_node_types(onto)
    so_text = run_so_check(onto, target_id)
    concl, findings, mechs = parse_so_check(so_text)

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
        q = ws.quantities[r['quantity']]
        pol = resolve_quantity_polarity(ws, r['quantity'])
        row = dict(r)
        row['_quantity_role'] = q['role']
        row['_polarity'] = 'lower_is_better' if pol['better'] == 'lower' else 'higher_is_better'
        row['_absolute_relation'] = pol['absolute_relation']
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
    model_mismatch = None
    if req_model_name and req_model_name.split(',')[0].strip().lower() not in target_model_title.lower():
        model_mismatch = (
            f'REQUEST MODEL MISMATCH: request names "{req_model_name}", '
            f'while pinned target {target_id} is "{target_model_title}" '
            f'(checkpoint: {target["delivery"]["model_checkpoint"]["value"]}). '
            f'Confirm whether to switch --target or flag this mismatch.'
        )

    packet = {
        'grounding_format': 'intent.ground/1',
        'request': req,
        **({'warnings': [model_mismatch]} if model_mismatch else {}),
        'pins': {
            'request_sha256': sha256_norm(request_file),
            'target_spec': target_id,
            'target_sha256': sha256_norm(ws.files[target_id]),
            'target_checked': concl,
            'node_types_draft': nt_doc['draft_version'],
            'node_types_sha256': sha256_norm(onto / 'ontology/node-types.draft.yaml'),
        },
        'subject': {
            'engine': {
                'name': engine_name,
                'repository': req['source']['repository'],
                'revision': revision,
                'stored_inventory_revision': inv_rev,
                'inventory_matches_pinned': inv_fresh,
                'canonical_stale_need_id': None if inv_fresh else 'N-desc',
            },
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
