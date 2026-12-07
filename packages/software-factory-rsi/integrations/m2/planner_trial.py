"""Local planner evaluation. Inputs and expected outcomes come from accepted Factory records."""
import argparse
from contextlib import closing
from functools import partial
import difflib
import importlib.util
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile

_spec = importlib.util.spec_from_file_location('rsi_m2_trace', Path(__file__).with_name('trace.py'))
trace = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(trace)

REPO = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(REPO))
from jiuwenswarm.factory import ai_planner, node_contract, plan_catalog, planner_versions as versions
from jiuwenswarm.factory import requirements, plan_select, taskgraph, tla_check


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
    selection = json.loads((folder / 'selection.json').read_bytes())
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


def correction(home, history):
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
    raise ValueError('No supported applied correction with pinned before and after evidence')


def original(config, role):
    case = config[role]
    return archive(Path(case['home']).resolve(), Path(case['planner_root']).resolve(), case['run_id'],
                   case.get('origin_home'))


def graph_digest(plan, document):
    graph = ai_planner.graph_preview('rsi-planner-trial', 'rsi-planner-contract', plan, document)
    return ai_planner._sha(ai_planner._canonical(dict(graph=graph['nodes'], node_contracts=document, plan=plan)))


def evaluate(case, catalog, source, folder):
    _, _, task, ir, selection, _ = case
    layer, problems, _, verification, compiled = ai_planner.evaluate(ir, task, selection, catalog, folder,
                                                                     compiler_source=source)
    if problems or layer != 'passed':
        return dict(passed=False, layer=layer, problems=problems[:12]), {}
    doc, plan = compiled['node_contracts'], compiled['plan']
    nodes = {n['node_id']: dict(n) for n in doc['nodes']}
    for node in plan['nodes']:
        nodes[node['node_id']]['plan'] = node
    return dict(passed=True, graph_sha256=graph_digest(plan, doc), tlc=verification.get('spec_sha256')), nodes


def digest(value):
    return ai_planner._sha(ai_planner._canonical(value))


def parent_graph(root, case, catalog, baseline, folder, identity):
    key = digest([identity, case[1]['task_input']['sha256'], digest(case[3]), digest(case[4])])
    with closing(sqlite3.connect(root / 'versions.sqlite')) as db:
        cached = db.execute('SELECT result FROM parent_graphs WHERE cache_key=?', (key,)).fetchone()
        if cached:
            return json.loads(cached[0])
        output = evaluate(case, catalog, baseline, folder)
        if output[0]['passed']:
            db.execute('INSERT OR IGNORE INTO parent_graphs VALUES(?,?)', (key, json.dumps(output)))
            db.commit()
        return output


def transfer_case(spec):
    if 'file' not in spec:
        return original({'transfer': spec}, 'transfer')
    data = json.loads(checked(Path(spec['file']), spec['sha256']))
    task, ir = data['task_input'], data['ir']
    problems = requirements.problems(task)
    if problems:
        raise ValueError('Invalid transfer TaskInput: ' + str(problems[:3]))
    catalog = plan_catalog.load()
    record = dict(task_input=dict(sha256=digest(task)), catalog_sha256=catalog['sha256'])
    provenance = dict(run_id=data['origin'], handoff=dict(plan_record_sha256=spec['sha256']))
    return provenance, record, task, ir, plan_select.context(task, catalog), catalog


def differences(before, after):
    changes = {}
    for key in sorted(before.keys() | after.keys()):
        a, b = before.get(key, {}), after.get(key, {})
        fields = {k:dict(before=a.get(k), after=b.get(k)) for k in sorted(a.keys() | b.keys())
                  if k not in a or k not in b or a[k] != b[k]}
        if fields:
            changes[key] = fields
    return changes


def decide(root, config, source):
    ticket = config['ticket']
    with closing(sqlite3.connect(root / 'versions.sqlite')) as db:
        row = db.execute('SELECT proof FROM planner_reviews WHERE ticket=?', (ticket,)).fetchone()
    if not row:
        raise ValueError('Unknown planner comparison')
    proof = json.loads(row[0])
    if digest(proof) != ticket or versions.sha(source) != proof['candidate_sha256']:
        raise ValueError('Candidate or comparison receipt changed')
    review = config['review']
    role, node, field = (review.get(k) for k in ('case','node','field'))
    if (review.get('decision') != 'admit' or role not in ('transfer','control') or
            field not in proof['cases'].get(role, {}).get('changes', {}).get(node, {}) or
            not all(isinstance(review.get(k), str) and review[k].strip() for k in ('cause','feedback'))):
        raise ValueError('Admission requires a reason and a measured change on an independent task')
    rollback = proof['action'] == 'rollback'
    installing = None if rollback and proof['restore_version'] == versions.BUILTIN else source
    evidence = dict(proof, ticket=ticket, review=review, status='rolled_back' if rollback else 'admitted')
    receipt = digest(evidence)
    head = versions.activate(root, tuple(proof['identity']['head']), installing, receipt, rollback=rollback, evidence=evidence)
    return dict(status=evidence['status'], head=head, receipt=receipt, candidate_sha256=proof['candidate_sha256'],
                ticket=ticket, review=review)


def run(config, command, source=None):
    root = versions.registry()
    if root is None:
        raise ValueError('Set FACTORY_PLANNER_RELEASES to the shared Factory planner release directory')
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
    if command == 'decide':
        return decide(root, config, source)
    defect = original(config, 'defect')
    target = correction(Path(config['defect']['home']).resolve(), defect[0])
    cases = {'trigger': defect, 'control': original(config, 'control')}
    if config.get('transfer'):
        cases['transfer'] = transfer_case(config['transfer'])
    task_ids = [c[1]['task_input']['sha256'] for c in cases.values()]
    if len(set(task_ids)) != len(task_ids):
        raise ValueError('Cross-run evaluation requires distinct TaskInputs')
    legacy = None
    if any(c[5] is None for c in cases.values()):
        legacy = plan_catalog.reload(config.get('cc_root'), include_builtin=config.get('include_builtin', True))
    catalogs = {role:c[5] or legacy for role,c in cases.items()}
    if any(c[1]['catalog_sha256'] != catalogs[role]['sha256'] for role,c in cases.items()):
        raise ValueError('Catalog differs from the original planner inputs')
    _, jar = tla_check.tools()
    identity = dict(policy='cross-run-planner-admission/2', head=list(state), correction=target,
                    cases={role:dict(run=c[0]['run_id'], plan_record=c[0]['handoff']['plan_record_sha256'],
                                     task=c[1]['task_input']['sha256'], catalog=catalogs[role]['sha256'])
                           for role,c in cases.items()}, host_revision=versions.host_revision(),
                    verifier_sha256=versions.sha(Path(jar).read_bytes()), evaluator_sha256=versions.sha(Path(__file__).read_bytes()),
                    trace_sha256=versions.sha(Path(trace.__file__).read_bytes()))
    baseline = versions.pinned(state[1])
    with closing(sqlite3.connect(root / 'versions.sqlite')) as db:
        last = db.execute('SELECT a.parent,a.action,t.evidence FROM activations a LEFT JOIN trials t ON '
                          'a.receipt=t.receipt WHERE a.seq=?', (state[0],)).fetchone()
    previous = None
    if last and last[1] == 'admit':
        if last[2]:
            prior = json.loads(last[2]).get('identity',{})
            if prior.get('cases') == identity['cases'] and prior.get('correction') == target:
                return dict(status='already_addressed')
        if defect[1].get('compiler_version') == state[1]:
            previous = last[0]
    with tempfile.TemporaryDirectory(prefix='rsi-planner-tlc-') as folder:
        root_tmp = Path(folder)
        parents = {role:parent_graph(root,c,catalogs[role],baseline,root_tmp/(role+'-parent'),identity)
                   for role,c in cases.items()}
        failed = [role for role,(r,_) in parents.items() if not r['passed']]
        if failed:
            return dict(status='parent_unavailable', reason='Parent failed on '+', '.join(failed), parent=parents[failed[0]][0])
        if command == 'inspect':
            return dict(status='reproduced', identity=identity, rollback_parent=previous,
                        inputs=dict(ir=defect[3], task_input=defect[2]), source=versions.source_for(root,state[1]).decode())
        if config.get('expected_identity') != identity:
            raise ValueError('Trial inputs or active parent changed during proposal')
        if command == 'recover':
            if previous is None:
                raise ValueError('No recovery candidate for this evidence')
            source = versions.source_for(root, previous)
        proof = dict(identity=identity, candidate_sha256=versions.sha(source), attempt_id=config['attempt_id'],
                     action='rollback' if command == 'recover' else 'admit', restore_version=previous, cases={})
        for role,c in cases.items():
            child, nodes = evaluate(c,catalogs[role],source,root_tmp/(role+'-candidate'))
            parent, old_nodes = parents[role]
            if not child['passed']:
                return dict(status='rejected', candidate_sha256=proof['candidate_sha256'], child=child,
                            reason=f"{role}: {child['layer']} checks failed: " + str(child['problems'][:4]))
            changes = differences(old_nodes, nodes)
            proof['cases'][role] = dict(parent=parent, candidate=child, changes=changes,
                                        task_input=c[2], ir=c[3])
        if not any(case['changes'] for role,case in proof['cases'].items() if role != 'trigger'):
            return dict(status='rejected', candidate_sha256=proof['candidate_sha256'],
                        reason='The edit had no observable effect on the independent tasks. Generalize the rule or select a relevant transfer case.')
        active = versions.source_for(root,state[1]).decode().splitlines(keepends=True)
        proof['diff'] = ''.join(difflib.unified_diff(active,source.decode().splitlines(keepends=True),n=3))
        ticket = digest(proof)
        with closing(sqlite3.connect(root / 'versions.sqlite')) as db:
            db.execute('CREATE TABLE IF NOT EXISTS planner_reviews(ticket TEXT PRIMARY KEY, proof TEXT NOT NULL)')
            db.execute('INSERT OR IGNORE INTO planner_reviews VALUES(?,?)',(ticket,json.dumps(proof)))
            db.commit()
        return dict(status='review', ticket=ticket, proof=proof,
                    **({'restore_source':source.decode()} if command == 'recover' else {}))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['init', 'inspect', 'compare', 'decide', 'recover', 'rollback', 'receipts'])
    args = parser.parse_args()
    packet = json.load(sys.stdin)
    try:
        if endpoint := os.environ.get('RSI_PLANNER_COMPILE_SOCKET'):
            # Only this one-shot adapter uses the sibling compiler. The Factory owns
            # graph checking, TLC, the admission transaction and Studio's run pin.
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            from planner_compiler_socket import compile_remote
            versions.isolated_compile = partial(compile_remote, endpoint)
        source = Path(packet['source']).read_bytes() if args.command in ('compare','decide') else None
        print(json.dumps(run(packet, args.command, source)))
    except (OSError, KeyError, ValueError, StopIteration, RuntimeError) as exc:
        sys.exit(f'Planner trial unavailable: {exc}')
