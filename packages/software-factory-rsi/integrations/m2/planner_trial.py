"""Local planner evaluation. Inputs and expected outcomes come from accepted Factory records."""
import argparse
from contextlib import closing
from functools import partial
import importlib.util
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
from types import SimpleNamespace

_spec = importlib.util.spec_from_file_location('rsi_m2_trace', Path(__file__).with_name('trace.py'))
trace = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(trace)

REPO = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(REPO))
from jiuwenswarm.factory import ai_planner, node_contract, plan_catalog, planner_versions as versions
from jiuwenswarm.factory import requirements, taskgraph, tla_check, final_binding, run_record
from jiuwenswarm.factory.redact import sanitize
from jiuwenswarm.ccv2.ccv2 import Host


def checked(path, expected):
    data = path.read_bytes()
    if versions.sha(data) != expected:
        raise ValueError(f'{path.name} differs from its Factory receipt')
    return data


def archive(home, plan_root, run_id, origin_home=None):
    history = trace.trace_run(home, run_id, origin_home=origin_home, planner_only=True)
    handoff = history['handoff']
    if not handoff or not handoff['graph_verified'] or not re.fullmatch(r'plan-[a-zA-Z0-9-]+', handoff['source_plan_id']):
        raise ValueError('Missing verified original planner graph')
    folder = plan_root / handoff['source_plan_id']
    if folder.resolve().parent != plan_root.resolve():
        raise ValueError('Unexpected planner archive path')
    record = json.loads(checked(folder / 'plan-record.json', handoff['plan_record_sha256']))
    if record['outcome'] != 'accepted' or record['outputs']['graph.json'] != handoff['graph_sha256']:
        raise ValueError('Original plan was not accepted for this run')
    task = requirements.load(folder / 'task_input.yaml')
    if ai_planner._sha(ai_planner._canonical(task)) != record['task_input']['sha256']:
        raise ValueError('Original TaskInput differs from the accepted input')
    ir = json.loads(checked(folder / 'ir.json', record['aux_outputs']['ir.json']))
    selection_path = folder / 'selection.json'
    sealed = record['aux_outputs'].get('selection.json')
    selection = json.loads(checked(selection_path, sealed) if sealed else selection_path.read_bytes())
    if selection.get('schema') == 'factory.planner-selection/1':
        # M2 publishes the delivery binding at this path after acceptance.
        # Recover the distinct planner input from the last signed-off round.
        rounds = record.get('rounds') or []
        accepted = rounds[-1] if rounds else {}
        number = accepted.get('round')
        if (not sealed or selection.get('graph_sha256') != handoff['graph_sha256']
                or selection.get('plan_id') != folder.name or type(number) is not int or number < 1
                or not accepted.get('prompt_sha256') or accepted.get('layer') != 'passed'):
            raise ValueError('Unverified planner selection or round')
        selection = ai_planner._round_selection(folder / 'rounds' / str(number), accepted, None)
        if not isinstance(selection, dict):
            raise ValueError('Missing original planner selection')
        # build_prompt adds the current execution defaults after hashing the input.
        selection.pop('defaults', None)
        if selection.get('no_code_change'):
            # Prompt redaction omits rejected capsules. Only the sealed catalog
            # may restore those, and the original input digest must still match.
            snapshot = record['aux_outputs'].get('catalog.json')
            if not snapshot:
                raise ValueError('Missing sealed catalog for planner input')
            catalog = json.loads(checked(folder / 'catalog.json', snapshot))
            full = ai_planner.plan_select.context(task, catalog, cc_lifecycle=record.get('cc_lifecycle'))
            selection['rejected'] = full['rejected']
    if ai_planner._sha(ai_planner._canonical(selection)) != record['selection_sha256']:
        raise ValueError('Selection differs from the accepted plan')
    snapshot = record['aux_outputs'].get('catalog.json')
    catalog = json.loads(checked(folder / 'catalog.json', snapshot)) if snapshot else None
    return history, record, task, ir, selection, catalog


def node_value(contract, key):
    return next(node for node in node_contract.from_contract(contract)['nodes'] if node['node_id'] == key)


def dependency_correction(db, task, request, result):
    applied = result.get('applied_patch')
    proposed = request.get('plan_patch') or {}
    if not applied or set(proposed) != {'update'} or len(proposed['update']) != 1:
        return None
    row = proposed['update'][0]
    changes = applied['patch'].get('revise', [])
    if (len(changes) != 1 or changes[0].get('action') != 'update' or changes[0].get('reason') != request['reason'] or
            row != {k:changes[0].get(k) for k in ('node_id', 'depends_on')}):
        return None
    key = row['node_id']
    history = [json.loads(data) for (data,) in db.execute(
        'SELECT "values" FROM observations WHERE task_id=? AND kind=?', (task, 'taskgraph_patch'))]
    component_cc, = db.execute('SELECT component_cc FROM tasks WHERE task_id=?', (task,)).fetchone()
    def dependencies(rev):
        graph = taskgraph.replay(task, history, rev, component_cc=component_cc)
        return next((n['depends_on'] for n in graph['nodes'] if n['node_id'] == key), None)
    before, after = dependencies(applied['parent_rev']), dependencies(applied['rev'])
    if before is None or after != row['depends_on'] or before == after or before != dependencies(1):
        return None
    return dict(node=key, previous=dict(depends_on=before), expected=dict(depends_on=after),
                reason=request['reason'], evidence=request['evidence_ids'], request_id=request['request_id'],
                result_id=result['observation_id'], revision=applied['observation_id'])


def correction(home, history, *, required=True):
    """Freeze the changed contract fields for the node that requested replanning."""
    with trace.snapshot_db(home, 'rsi-planner-contract-') as db:
        reader = trace.Trace(db, home, history['task_id'], False)
        for request in history['requests']:
            for result in request['results']:
                receipt = result.get('contract_repin')
                if not request.get('reason') or not request.get('evidence_ids'):
                    continue
                if not receipt:
                    target = dependency_correction(db, reader.task, request, result)
                    if target:
                        return target
                    continue
                contracts = []
                for field in ('previous_sha256', 'contract_sha256'):
                    sha = receipt[field]
                    if not re.fullmatch('[a-f0-9]{64}', sha):
                        raise ValueError('Invalid contract digest')
                    # Older runs kept the revision file without indexing it as an artifact.
                    row = db.execute('SELECT 1 FROM artifacts WHERE task_id=? AND artifact_id=?',
                                     (reader.task, 'release-contract:' + sha)).fetchone()
                    if row:
                        _, contract = reader.artifact('release-contract:' + sha, document=True)
                    else:
                        name = 'contract.json' if field == 'previous_sha256' else receipt['contract_file']
                        if Path(name).name != name:
                            raise ValueError('Unexpected contract filename')
                        path = home / 'planner_handoff'
                        file = path / name if field == 'previous_sha256' else path / 'revisions' / name
                        contract = json.loads(checked(file, sha))
                    contracts.append(node_value(contract, request['node_id']))
                before, after = contracts
                fields = [field for field in ('authority_ceiling', 'predecessors', 'requirement_ids', 'inputs',
                                              'outputs', 'work', 'node_limits', 'evidence_obligations')
                          if field in before and field in after and before[field] != after[field]]
                if fields:
                    return dict(node=request['node_id'], previous={k:before[k] for k in fields},
                                expected={k:after[k] for k in fields}, reason=request['reason'], evidence=request['evidence_ids'],
                                request_id=request['request_id'], result_id=result['observation_id'], revision=receipt)
    if required:
        raise ValueError('No supported applied correction with pinned before and after evidence')


def original(config, role):
    case = config[role]
    return archive(Path(case['home']).resolve(), Path(case['planner_root']).resolve(), case['run_id'],
                   case.get('origin_home'))


def graph_digest(plan, document):
    graph = ai_planner.graph_preview('rsi-planner-trial', 'rsi-planner-contract', plan, document)
    return ai_planner._sha(ai_planner._canonical(dict(graph=graph['nodes'], node_contracts=document, plan=plan)))


def evaluate(case, catalog, source, folder, target=None):
    _, _, task, ir, selection, _ = case
    layer, problems, _, verification, compiled = ai_planner.evaluate(ir, task, selection, catalog, folder,
                                                                     compiler_source=source)
    if problems or layer != 'passed':
        return dict(passed=False, layer=layer, problems=problems[:12]), {}
    doc, plan = compiled['node_contracts'], compiled['plan']
    result = dict(passed=True, graph_sha256=graph_digest(plan, doc), tlc=verification.get('spec_sha256'))
    nodes = {n['node_id']: n for n in doc['nodes']}
    if target and target['node'] in nodes:
        key = target['node']
        updates = target['expected']
        if 'depends_on' in updates:
            expected = doc['nodes']
            original = next(n for n in plan['nodes'] if n['node_id'] == key)
            nodes[key] = dict(nodes[key], depends_on=original.get('depends_on', []))
        else:
            expected = [dict(n, **updates) if n['node_id'] == key else n for n in doc['nodes']]
        edges = updates.get('depends_on', updates.get('predecessors'))
        if edges is not None:
            plan = dict(plan, nodes=[dict(n, depends_on=edges)
                                     if n['node_id'] == key else n for n in plan['nodes']])
        result['expected_graph_sha256'] = graph_digest(plan, dict(doc, nodes=expected))
    return result, nodes


def parent_graph(root, case, catalog, baseline, folder, identity, target=None):
    key = ai_planner._sha(ai_planner._canonical([identity, case[0]['handoff']['plan_record_sha256']]))
    with closing(sqlite3.connect(root / 'versions.sqlite')) as db:
        cached = db.execute('SELECT result FROM parent_graphs WHERE cache_key=?', (key,)).fetchone()
        if cached:
            return json.loads(cached[0])
        output = evaluate(case, catalog, baseline, folder, target)
        if output[0]['passed']:
            db.execute('INSERT OR IGNORE INTO parent_graphs VALUES(?,?)', (key, json.dumps(output)))
            db.commit()
        return output


def runtime_rows(reader, handoff, change):
    db, task, home = reader.db, reader.task, reader.home
    store = SimpleNamespace(_db=db)
    cutoff = db.execute('SELECT rowid FROM observations WHERE task_id=? AND obs_id=?',
                        (task, change['result_id'])).fetchone()[0] if change else None
    rows = []
    calls = {}

    def add_call(call, node, record):
        identifier = 'cc-call/' + call['call_id']
        previous = calls.get(identifier)
        if previous and previous != (node, call):
            raise ValueError('Conflicting producers for a single capsule call')
        if not previous:
            calls[identifier] = (node, call)
            rows.append(dict(id=identifier, kind='capsule_call_output', node_id=node,
                             host_record=record, **sanitize(call)))

    patches = [json.loads(r[0]) for r in db.execute(
        'SELECT "values" FROM observations WHERE task_id=? AND kind=? ORDER BY rowid', (task, taskgraph.KIND))]
    component, = db.execute('SELECT component_cc FROM tasks WHERE task_id=?', (task,)).fetchone()
    kinds = (final_binding.BINDING_KIND, run_record.BOUNDARY_KIND, 'node_check', 'node_contract_refusal')
    for oid, kind, data, host_json, artifacts in db.execute(
            'SELECT obs_id,kind,"values",host_run,source_artifacts FROM observations WHERE task_id=? '
            'AND kind IN (?,?,?,?) AND (? IS NULL OR rowid<=?) ORDER BY rowid', (task, *kinds, cutoff, cutoff)):
        value, host = json.loads(data), json.loads(host_json or '{}')
        node = value.get('node_id')
        if not node or (change and node != change['node']):
            continue
        ref = 'observation/' + oid
        if kind == final_binding.BINDING_KIND:
            if not host:
                continue
            binding = final_binding.binding_record(store, task, node, value['digest'])
            if (binding != value or value.get('task_id') != task or value.get('format') != final_binding.BINDING_FORMAT
                    or final_binding._sha({k: v for k, v in value.items() if k != 'digest'}) != value['digest']):
                raise ValueError('Historical dispatch binding differs from its host digest')
            rows.append(dict(id=ref, kind=kind, **trace.fields(value,
                'node_id digest generation contract_sha256 final_digest dependencies inputs source'),
                releases={cc: trace.fields(pin, 'version release') for cc, pin in value['releases'].items()}))
        elif kind == run_record.BOUNDARY_KIND:
            if host != run_record.BOUNDARY_HOST:
                continue
            graph = taskgraph.replay(task, patches, value['graph']['rev'], component_cc=component)
            if value['graph'] != run_record.graph_boundary(graph) or value['handoff'] != handoff['observation_id']:
                raise ValueError('Host scheduler view does not match the committed graph or accepted handoff')
            call = run_record.boundary_call(home, task, node, value['call_id'])
            if any(value[k] != call[k] for k in ('request_sha256', 'receipt_sha256')):
                raise ValueError('Host scheduler view does not match the retained capsule call')
            add_call(call, node, ref)
            rows.append(dict(id=ref, kind=kind, **trace.fields(value, 'node_id call_id graph next_work handoff')))
        elif kind == 'node_contract_refusal':
            if oid.startswith(f'{task}:final-refused:{node}:'):
                rows.append(dict(id=ref, kind=kind, **trace.fields(value, 'node_id node_contract problems')))
        elif oid.startswith(f'node-check:{node}:'):
            rows.append(dict(id=ref, kind=kind, **trace.fields(value,
                'node_id output state passed outcome binding generation request_seq')))
            verifier = value.get('verifier') or {}
            if not verifier.get('call') or verifier.get('state') != 'succeeded':
                continue
            digest = value.get('binding')
            binding = next((row for row in rows if row['kind'] == final_binding.BINDING_KIND
                            and row['node_id'] == node and row['digest'] == digest), None)
            if not binding or binding['releases'].get(verifier['cc'], {}).get('release') != verifier['release']:
                raise ValueError('Checker output has no matching host dispatch and release')
            call = Host.archived_call(home / 'ccstore', verifier['call'])
            call_key = f"{value['key']}-{value['request_seq']}"
            if (call['key'] not in {'node-check-' + call_key, 'node-check-capped-' + call_key}
                    or (call['producer'], call['release'], call['capability'], call['version']) != (
                        verifier['cc'], verifier['release'], verifier['capability'], binding['releases'][verifier['cc']]['version'])):
                raise ValueError('Checker and capsule output identities disagree')
            sealed = verifier.get('sealed_artifact')
            if sealed:
                artifact, output = reader.artifact(sealed, document=True)
                if sealed not in json.loads(artifacts) or output not in call['outputs'].values():
                    raise ValueError('Sealed checker output differs from its capsule receipt')
                rows[-1]['sealed_output'] = trace.fields(artifact, 'artifact_id sha256')
            add_call(call, node, ref)
    return rows


def task_input_evidence(task, sha256):
    """Project the accepted requirements without exporting authoring history or workspace attachments."""
    row = dict(id='task-input/' + sha256, kind='accepted_task_input')
    row.update(trace.fields(task, 'schema objective requirements'))
    if task.get('schema') == requirements.FORMAT:
        row['contract'] = trace.fields(task['contract'], 'id version state')
        subject = task['subject']
        row['subject'] = {
            'engine': trace.fields(subject['engine'], 'name repository source revision description_status'),
            'model': trace.fields(subject['model'], 'name description checkpoint format profile'),
            'machine': trace.fields(subject['machine'], 'name hardware environment platform memory_gb node_count'),
        }
        if 'scope' in task:
            row['scope'] = trace.fields(task['scope'], 'means parts')
        row['obligations'] = [trace.fields(item,
            'id form statement deliverable observe bound arms judged_by verdict depends_on verifiable_by')
            for item in task['obligations']]
        row['measurement'] = trace.fields(task['measurement'], 'workload arms held_equal observed reference_evidence')
        if 'execution_constraints' in task:
            row['execution_constraints'] = trace.fields(task['execution_constraints'],
                                                       'allowed_effects budget operational_notes')
    # Do not silently drop a later obligation and then diagnose the graph against a partial task.
    encoded = json.dumps(row, ensure_ascii=False)
    if len(encoded.encode('utf-8')) > 32 * 1024:
        raise ValueError('Accepted task requirements exceed the 32 KiB diagnosis allocation')
    if re.search(r'://[^\s/"?#]+@|://[^\s"]*\?[^\s"]*(?:token|signature|credential|key)=', encoded, re.I):
        raise ValueError('Accepted task contains a credential-bearing locator')
    return sanitize(row)


def diagnosis_evidence(config):
    history, record, task, ir, _, _ = original(config, 'defect')
    case = config['defect']
    home = Path(case['home']).resolve()
    change = correction(home, history, required=False)
    handoff = history['handoff']
    graph = json.loads(checked(home / 'planner_handoff' / 'graph.json', handoff['graph_sha256']))
    folder = Path(case['planner_root']).resolve() / handoff['source_plan_id']
    contract = json.loads(checked(folder / 'contract.json', record['outputs']['contract.json']))
    def relevant(node):
        return not change or node == change['node']
    rows = [
        task_input_evidence(task, record['task_input']['sha256']),
        dict(id='handoff/' + handoff['graph_sha256'], kind='accepted_graph', receipt=handoff['observation_id'],
             nodes=[trace.fields(n, 'node_id node_contract kind title depends_on inputs capability')
                    for n in graph['nodes'] if relevant(n['node_id'])]),
        dict(id='ir/' + record['aux_outputs']['ir.json'], kind='accepted_plan_ir',
             steps=[n for n in ir.get('steps', []) if relevant(n.get('id'))]),
        dict(id='contract/' + record['outputs']['contract.json'], kind='compiled_node_contract',
             nodes=[trace.fields(n, 'node_id objective work predecessors inputs outputs requirement_ids evidence_obligations')
                    for n in node_contract.from_contract(contract)['nodes'] if relevant(n['node_id'])]),
    ]
    if change:
        rows.append(dict(id='correction/' + change['result_id'], node=change['node'],
                         before=change['previous'], after=change['expected']))
    with trace.snapshot_db(home, 'rsi-component-run-') as db:
        reader = trace.Trace(db, home, history['task_id'], True, max_document_bytes=1024*1024)
        if reader.planner_history(case['run_id']) != history:
            raise ValueError('Scheduler history changed while reading the accepted run')
        runtime = runtime_rows(reader, handoff, change)
    rows.extend(runtime)
    complete = any(row['kind'] == 'capsule_call_output' for row in runtime)
    gap = '' if change or complete else 'Missing verified producer, dispatch or capsule output for the accepted run'
    return dict(run_id=case['run_id'], run=rows, gap=gap, plan_record_sha256=handoff['plan_record_sha256'],
                correction_id=change['result_id'] if change else None)


def proposal_authority(config, identity, candidate, *, trial_only):
    packet = dict(attempt_id=config.get('attempt_id'), identity=identity, candidate_sha256=versions.sha(candidate),
                  diagnosis_ref=config.get('diagnosis_ref'), trial_only=trial_only)
    verifier = Path(__file__).with_name('planner-proposal.mjs')
    response = subprocess.run(['node', str(verifier)], input=json.dumps(packet), text=True,
                              capture_output=True, timeout=60, check=False)
    if response.returncode:
        raise ValueError('Missing or invalid trusted planner proposal/diagnosis receipt')
    return json.loads(response.stdout)


def run(config, command, source=None):
    if command == 'diagnosis-evidence':
        return diagnosis_evidence(config)
    root = versions.registry()
    if root is None:
        raise ValueError('Set FACTORY_PLANNER_RELEASES to the shared Factory planner release directory')
    trial_only = command in ('preview', 'trial')
    if not trial_only:
        versions.initialize(root)
    state = versions.head(root)
    if command == 'init':
        return dict(head=state, host_revision=versions.host_revision())
    if command == 'receipts':
        with closing(sqlite3.connect(root / 'versions.sqlite')) as db:
            return [dict(seq=seq, version=version, receipt=receipt, action=action,
                         evidence=json.loads(data) if data else None)
                    for seq, version, receipt, action, data in db.execute(
                        'SELECT a.seq,a.version,a.receipt,a.action,t.evidence FROM activations a '
                        'LEFT JOIN trials t ON t.receipt=a.receipt WHERE a.seq>? ORDER BY a.seq LIMIT 32',
                        (config.get('after', 0),))]
    if command == 'rollback':
        if config.get('expected_head') != list(state):
            raise ValueError('Rollback must identify the current activation')
        with closing(sqlite3.connect(root / 'versions.sqlite')) as db:
            last = db.execute('SELECT parent FROM activations WHERE seq=?', (state[0],)).fetchone()
        if not last:
            raise ValueError('No active admission to roll back')
        parent = last[0]
        restored = None if parent == versions.BUILTIN else versions.source_for(root, parent)
        return dict(head=versions.activate(root, state, restored, f'rollback-{state[0]}', rollback=True))
    defect = original(config, 'defect')
    target = correction(Path(config['defect']['home']).resolve(), defect[0])
    control = original(config, 'control')
    if defect[1]['task_input']['sha256'] == control[1]['task_input']['sha256']:
        raise ValueError('A distinct control TaskInput is required')
    current_catalog = None
    if any(case[5] is None for case in (defect, control)):
        current_catalog = plan_catalog.reload(config.get('cc_root'),
                                              include_builtin=config.get('include_builtin', True))
    catalog, control_catalog = (case[5] or current_catalog for case in (defect, control))
    if any(case[1]['catalog_sha256'] != cat['sha256'] for case, cat in ((defect,catalog),(control,control_catalog))):
        raise ValueError('Catalog differs from the original planner inputs')
    inputs = [dict(run=c[0]['run_id'], plan_record=c[0]['handoff']['plan_record_sha256']) for c in (defect, control)]
    _, jar = tla_check.tools()
    identity = dict(policy='local-planner-admission/1', head=list(state), cases=inputs, correction=target,
                    catalog_sha256=catalog['sha256'], control_catalog_sha256=control_catalog['sha256'],
                    verifier_sha256=versions.sha(Path(jar).read_bytes()), host_revision=versions.host_revision(),
                    evaluator_sha256=versions.sha(Path(__file__).read_bytes()),
                    trace_sha256=versions.sha(Path(trace.__file__).read_bytes()))
    baseline = versions.pinned(state[1])
    def replay(case, catalog, folder, target=None):
        if trial_only:
            return evaluate(case, catalog, baseline, folder, target)
        return parent_graph(root, case, catalog, baseline, folder, identity, target)

    with tempfile.TemporaryDirectory(prefix='rsi-planner-tlc-') as folder:
        parent, nodes = replay(defect, catalog, Path(folder) / 'parent', target)
        key = target['node']
        if not parent['passed'] or any(nodes.get(key, {}).get(k) != v for k,v in target['previous'].items()):
            return dict(status='parent_not_reproduced', identity=identity, parent=parent)
        if command in ('inspect','recover') and state[1] != versions.BUILTIN and defect[1].get('compiler_version') == state[1]:
            with closing(sqlite3.connect(root / 'versions.sqlite')) as db:
                last = db.execute('SELECT parent,action FROM activations WHERE seq=?', (state[0],)).fetchone()
            if last and last[1] == 'admit':
                previous_version = last[0]
                previous_source = versions.pinned(previous_version)
                restored, _ = evaluate(defect, catalog, previous_source, Path(folder) / 'rollback-parent')
                if restored['passed'] and restored['graph_sha256'] == parent['expected_graph_sha256']:
                    if command == 'inspect':
                        return dict(status='rollback_available', identity=identity)
                    if config.get('expected_identity') != identity:
                        raise ValueError('Active planner or rollback evidence changed')
                    proof = dict(identity=identity, current=parent, restored=restored)
                    receipt = 'rollback-' + ai_planner._sha(ai_planner._canonical(proof))
                    return dict(status='rolled_back', head=versions.activate(root,state,previous_source,receipt,
                                rollback=True,evidence=proof))
        if command == 'recover':
            raise ValueError('Rollback evidence is no longer current')
        if command in ('inspect', 'preview'):
            if trial_only:
                # The proposer receives the bounded projection, never the control or private attachments.
                task = task_input_evidence(defect[2], defect[1]['task_input']['sha256'])
            else:
                task = defect[2]
            return dict(status='reproduced', identity=identity, parent=parent,
                        inputs=dict(ir=sanitize(defect[3]) if trial_only else defect[3], task_input=task),
                        source=versions.source_for(root, state[1]).decode())
        if command not in ('trial', 'compare'):
            raise ValueError('Unknown planner comparison')
        if config.get('expected_identity') != identity:
            raise ValueError('Trial inputs or active parent changed during proposal')
        authority = proposal_authority(config, identity, source, trial_only=trial_only)
        child, _ = evaluate(defect, catalog, source, Path(folder) / 'candidate')
        result = dict(status='rejected', identity=identity, parent=parent, child=child,
                      candidate_sha256=versions.sha(source), proposal=authority, diagnosis_ref=authority['diagnosis_ref'])
        if not child['passed']:
            return result
        if child['graph_sha256'] != parent['expected_graph_sha256']:
            result['reason'] = 'Candidate graph differs from the recorded correction'
            return result
        old, _ = replay(control, control_catalog, Path(folder) / 'control-parent')
        new, _ = evaluate(control, control_catalog, source, Path(folder) / 'control-candidate')
        result.update(control_parent=old, control_candidate=new)
        if not old['passed'] or not new['passed'] or old['graph_sha256'] != new['graph_sha256']:
            return result
        result['attempt_id'] = config['attempt_id']
        if trial_only:
            if versions.head(root) != state:
                raise ValueError('Active planner changed during isolated verification')
            result['status'] = 'verified'
            result['receipt'] = ai_planner._sha(ai_planner._canonical(result))
            return result
        result['status'] = 'admitted'
        result['receipt'] = ai_planner._sha(ai_planner._canonical(result))
        result['head'] = versions.activate(root, state, source, result['receipt'], evidence=result)
        return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['init', 'inspect', 'compare', 'preview', 'trial', 'recover',
                                            'rollback', 'receipts', 'diagnosis-evidence'])
    args = parser.parse_args()
    packet = json.load(sys.stdin)
    try:
        if endpoint := os.environ.get('RSI_PLANNER_COMPILE_SOCKET'):
            # Only this one-shot adapter uses the sibling compiler. The Factory owns
            # graph checking, TLC, the admission transaction and Studio's run pin.
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            from planner_compiler_socket import compile_remote
            versions.isolated_compile = partial(compile_remote, endpoint)
        source = Path(packet['source']).read_bytes() if args.command in ('compare', 'trial') else None
        print(json.dumps(run(packet, args.command, source)))
    except (OSError, KeyError, ValueError, StopIteration, RuntimeError) as exc:
        sys.exit(f'Planner trial unavailable: {exc}')
