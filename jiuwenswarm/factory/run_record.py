"""A task's release-time provenance, read at a single SQLite snapshot."""
from collections import Counter
import hashlib
import json

from . import node_check, parallel, run_pause, scheduler, scheduler_actions, taskgraph
from .contract_v2 import schema_errors
from .node_contract import from_contract
from .node_finalize import is_preliminary
from .redact import sanitize
from .release import digest_of
from .store import NotFound

SCHEMA = 'factory.run-record/1'
MEDIA_TYPE = 'application/vnd.factory.run-record+json'
CONTRACT_KIND = 'release_contract'


def retain_contract(store, task, contract, sha256):
    """Retain the release input for offline export, including before any scheduler turn."""
    task_id = task['task_id']
    data = contract.path.read_bytes()
    if hashlib.sha256(data).hexdigest() != sha256:
        raise ValueError('The release contract changed while it was being stored')
    document = json.loads(data)
    if sanitize(document) != document:
        raise ValueError('Release contract contains credential material and cannot be retained')
    store.put_artifact(task_id, 'release-contract:' + sha256, data, 'application/json', None)
    if 'contract_sha256' not in task['constraints']:
        # A direct lab task can have a contract id without an intake pin. Record what
        # the lab manager actually sealed, without changing the operator's task.
        scheduler.host_record(store, task_id, CONTRACT_KIND, dict(sha256=sha256, revision=task['revision']),
                              by='lab_manager', module=__name__, limitations='Contract read for this release.')


def _contract(store, task):
    task_id = task['task_id']
    if 'contract_sha256' in task['constraints']:
        sha = task['constraints']['contract_sha256']
    else:
        rows = store._db.execute('SELECT * FROM observations WHERE task_id=? AND kind=? ORDER BY rowid DESC',
                                 (task_id, CONTRACT_KIND))
        for row in rows:
            receipt = store._decode('observations', row)
            if receipt['host_run'] and receipt['values']['revision'] == task['revision']:
                sha = receipt['values']['sha256']
                break
        else:
            raise ValueError(f'Task {task_id} has no stored contract digest')
    document = _stored_contract(store, task_id, sha)
    if document is None:
        if 'contract_sha256' not in task['constraints']:
            raise ValueError(f'Task {task_id} is missing the retained release contract {sha}')
        return dict(id=task['contract_id'], sha256=sha), None
    contracts = from_contract(document)
    return (dict(id=document['contract_id'], sha256=sha),
            {n['node_id']: n for n in contracts['nodes']} if contracts is not None else {})


def _stored_contract(store, task_id, sha):
    row = store._db.execute('SELECT artifact_id FROM artifacts WHERE task_id=? AND sha256=? ORDER BY rowid LIMIT 1',
                            (task_id, sha)).fetchone()
    if row is not None:
        return json.loads(store.artifact_bytes(task_id, row['artifact_id']))
    return None


def _retired_declaration(store, task_id, node, history):
    """Resolve the contract in force immediately before retirement, from retained bytes only."""
    key = node['node_id']
    for event in history:
        patch = event['patch']
        retirements = [*patch.get('cancel', []), *patch.get('retire', []), *patch.get('supersede', [])]
        retirements.extend(c for c in patch.get('revise', []) if c['action'] == 'cancel')
        retirements.extend(c for c in patch.get('add', []) if c.get('state') in taskgraph.TERMINAL)
        if any(c['node_id'] == key for c in retirements):
            break
    else:
        raise ValueError(f'No retirement in graph history for node {key}')
    receipt = store._db.execute(
        'SELECT kind, "values" FROM observations WHERE task_id=? AND host_run != ? AND kind IN (?, ?) '
        'AND rowid < (SELECT rowid FROM observations WHERE task_id=? AND obs_id=?) ORDER BY rowid DESC LIMIT 1',
        (task_id, '{}', CONTRACT_KIND, 'operator_contract_revision', task_id, f'{task_id}:plan:{event["rev"]}')).fetchone()
    if receipt:
        kind, values = receipt['kind'], json.loads(receipt['values'])
        if kind == CONTRACT_KIND:
            sha = values['sha256']
        else:
            sha = values['previous_sha256'] if values['graph_rev_after'] == event['rev'] else values['contract_sha256']
    else:
        initial = store._db.execute("SELECT record FROM evidence WHERE task_id=? AND type='task' ORDER BY cursor LIMIT 1",
                                    (task_id,)).fetchone()
        sha = json.loads(initial['record'])['constraints'].get('contract_sha256')
    if sha:
        document = _stored_contract(store, task_id, sha)
        if document is not None:
            contracts = from_contract(document)
            if contracts is not None:
                return next((n for n in contracts['nodes'] if n['node_id'] == node['node_contract']), None)
    return None


def _check(store, task_id, obs):
    v = obs['values']
    refs = v.get('refs')
    # A failed host check may have been submitted without refs.
    refs = {} if refs is None else refs
    found = v.get('found', {})
    artifacts = dict.fromkeys([*obs['source_artifacts'], *refs.get('artifact_ids', []), *found.get('artifacts', [])])
    ids = [*refs.get('evidence_ids', []), *found.get('evidence_ids', [])]
    if 'build_attempt_id' in refs:
        ids.append(refs['build_attempt_id'])
    if 'request_id' in refs:
        ids.append(refs['request_id'] + ':request')
    for key in ('factory_check_id', 'delivery_check_id', 'runtime_check_id'):
        if key in found:
            ids.append(found[key])
    evidence, unresolved = [], []

    def resolve(ref, kind, read):
        failed = v['passed'] is False and v['state'] == 'finished'
        try:
            record = read(task_id, ref)
        except NotFound:
            if not failed:
                raise
        else:
            # A record published after a failed check cannot retroactively resolve its reference.
            if not failed or store._db.execute(
                "SELECT 1 FROM evidence WHERE task_id=? AND id=? AND (? != 'artifact' OR type='artifact') "
                "AND cursor < (SELECT cursor FROM evidence WHERE task_id=? AND type='observation' AND id=?) LIMIT 1",
                (task_id, ref, kind, task_id, obs['obs_id'])).fetchone():
                return record
        unresolved.append(dict(kind=kind, id=ref, reason=v['reason']))
        return None

    for ref in dict.fromkeys(ids):
        row = resolve(ref, 'evidence', store.read)
        if row is None:
            continue
        if 'artifact_id' in row:
            sha = row['sha256']
            artifacts[ref] = sha
        else:
            # Later attempt transitions and task updates must not change what this check cites.
            if ref == task_id or 'attempt_id' in row:
                kind = 'task' if ref == task_id else 'attempt'
                snapshot = store._db.execute(
                    'SELECT record FROM evidence WHERE task_id=? AND id=? AND type=? AND cursor < '
                    '(SELECT cursor FROM evidence WHERE task_id=? AND id=? AND type=?) '
                    'ORDER BY cursor DESC LIMIT 1', (task_id, ref, kind, task_id, obs['obs_id'], 'observation')).fetchone()
                if snapshot is None:
                    raise ValueError(f'No stored version of {ref} at check {obs["obs_id"]}')
                row = json.loads(snapshot['record'])
            sha = digest_of(row)
            artifacts.update(dict.fromkeys(row.get('source_artifacts', [])))
        evidence.append(dict(id=ref, sha256=sha))
    verifier = v.get('verifier')
    if v['passed'] and v.get('entry', {}).get('verifier') and verifier is None:
        raise ValueError(f'Passing check {obs["obs_id"]} has no verifier result')
    if verifier is not None:
        if 'sealed_artifact' in verifier:
            artifacts[verifier['sealed_artifact']] = None
        verifier = {**{k: verifier[k] for k in ('cc', 'capability', 'release', 'stage_reached', 'checks')},
                    **{k: verifier[k] for k in ('passed', 'reason', 'sealed_artifact') if k in verifier}}
        verifier['summary'] = dict(Counter(row['status'] for row in verifier['checks']))
    verified = []
    for ref, sha in artifacts.items():
        if sha is None:
            artifact = resolve(ref, 'artifact', store.read_artifact)
            if artifact is None:
                continue
            sha = artifact['sha256']
        verified.append(dict(id=ref, sha256=sha))
    return dict(obs_id=obs['obs_id'], created=obs['created'], output=v['output'], state=v['state'], passed=v['passed'],
                outcome=v['outcome'] if v['state'] == 'finished' else None,
                verifier=verifier, evidence=evidence, artifacts=verified, unresolved=unresolved,
                **{k: v[k] for k in ('reason', 'generation', 'binding', 'request_seq', 'diff_sha256', 'refs') if k in v})


def _check_links(store, task_id, nodes, actions):
    requests = {a['obs_id']: a['kind'] for a in actions}
    parents = {'cc_request_dispatch': scheduler_actions.CC_REQUEST_KIND,
               scheduler_actions.CC_RESOLVED_KIND: scheduler_actions.CC_REQUEST_KIND,
               scheduler_actions.REPLAN_DONE_KIND: scheduler_actions.REPLAN_KIND}
    for action in actions:
        values = action['values']
        if action['kind'] in parents:
            request_id = values['request_id']
            expected = parents[action['kind']]
            if requests.get(request_id) != expected:
                raise ValueError(f'{action["kind"]} cites missing {expected} {request_id}')
        if 'evidence_ids' in values:
            store.validate_evidence(task_id, values['evidence_ids'])

    for node in nodes.values():
        issued = {t['turn_id'] for t in node['turns']}
        ended = set()
        for outcome in node['turn_outcomes']:
            turn = outcome['turn_id']
            if turn not in issued or turn in ended:
                raise ValueError(f'No unique issued turn for outcome {turn}')
            ended.add(turn)
        revised = {(r['digest'], r['previous_digest'], r['failed_check']) for r in node['revisions']}
        finals = {(f['digest'], f['previous_digest'], f['failed_check']) for f in node['finals'] if 'revision' in f}
        if revised != finals:
            raise ValueError(f'Final and revision records disagree for node {node["node_id"]}')
        failures = {c['obs_id'] for c in node['checks'] if c['state'] == 'finished' and not c['passed']}
        for _, _, failed_check in revised:
            if failed_check in failures:
                continue
            # A scheduler revision can also follow a host-recorded merge conflict.
            try:
                merge = store._get('observations', task_id, failed_check)
            except NotFound as exc:
                raise ValueError(f'Revision cites missing failed check {failed_check}') from exc
            if (merge['kind'] != parallel.MERGE_KIND or not merge['host_run']
                    or merge['values']['outcome'] != 'conflict' or merge['values']['node_id'] != node['node_id']):
                raise ValueError(f'Revision cites {failed_check} without a failed check or merge conflict')


def _snapshot(store, task_id):
    task = store.get_task(task_id)
    contract, declared = _contract(store, task)
    graph = taskgraph.plan_get(store, task_id)
    nodes = {n['node_id']: dict(node_id=n['node_id'], state=n['state'], preliminary_digest=None, finals=[], revisions=[],
                                turns=[], turn_outcomes=[], scheduler_gave_up=[], checks=[]) for n in graph['nodes']}
    buckets = {scheduler.TURN_KIND: 'turns', scheduler.TURN_END_KIND: 'turn_outcomes',
               scheduler_actions.REVISION_KIND: 'revisions', 'scheduler_gave_up': 'scheduler_gave_up'}
    actions, pause_history = [], []
    integration = None
    kinds = (*buckets, run_pause.KIND, scheduler.REFUSAL_KIND, node_check.KIND, parallel.INTEGRATION_KIND,
             scheduler_actions.MERGE_REOPEN_KIND, 'scheduler_check_stale')
    # Decode the selected observations at this snapshot, preserving the host_run boundary.
    rows = store._db.execute(f'SELECT * FROM observations WHERE task_id=? AND (kind IN '
                             f'({",".join("?" for _ in kinds)}) OR kind GLOB ? OR kind GLOB ?) ORDER BY rowid',
                             (task_id, *kinds, 'cc_request*', 'replan_*'))
    for row in rows:
        obs = store._decode('observations', row)
        kind, obs_id = obs['kind'], obs['obs_id']
        try:
            if kind == node_check.KIND:
                nodes[obs['values']['node_id']]['checks'].append(_check(store, task_id, obs))
            elif obs['host_run'] or kind == scheduler.REFUSAL_KIND:
                values = dict(obs['values'], obs_id=obs_id)
                if kind in buckets:
                    nodes[values['node_id']][buckets[kind]].append(values)
                elif kind == run_pause.KIND:
                    pause_history.append(values)
                elif kind == parallel.INTEGRATION_KIND:
                    integration = values  # includes a failed integration, even after an earlier success
                else:
                    actions.append(dict(kind=kind, obs_id=obs_id, created=obs['created'], values=obs['values']))
        except (KeyError, NotFound, TypeError) as exc:
            raise ValueError(f'Cannot read {kind} {obs_id}: {exc}') from exc

    for final in scheduler.recorded_finals(store, task_id):
        if digest_of(final['final']) != final['digest']:
            raise ValueError(f'Final contract digest mismatch for {final["node_id"]}')
        nodes[final['node_id']]['finals'].append(final)

    for entry in graph['history']:
        for change in entry['patch'].get('finalize', []):
            finals = nodes[change['node_id']]['finals']
            if not any(f['digest'] == change['digest'] for f in finals):
                raise ValueError(f'Graph revision {entry["rev"]} refers to missing final {change["digest"]}')

    for n in graph['nodes']:
        node = nodes[n['node_id']]
        name = n.get('node_contract')
        retired = n['state'] in taskgraph.TERMINAL
        if retired:
            node['retired_declaration'] = _retired_declaration(store, task_id, n, graph['history']) if name else None
        if name is None:
            continue
        declaration = node['retired_declaration'] if retired else (declared or {}).get(name)
        if declaration is not None:
            if is_preliminary(declaration):
                node['preliminary_digest'] = digest_of(declaration)
        elif node['turns'] or node['finals']:
            observations = [(t['issued'], t['preliminary_digest']) for t in node['turns']]
            observations.extend((f['created'], f['preliminary_digest']) for f in node['finals'])
            node['preliminary_digest'] = max(observations, key=lambda item: item[0])[1]
        elif not retired:
            raise ValueError(f'No stored contract declaration or preliminary digest for node {n["node_id"]}')

    _check_links(store, task_id, nodes, actions)
    if integration is not None:
        changes = list(integration['applied'])
        if integration['failed'] is None:
            artifact = store.read_artifact(task_id, integration['artifact_id'])
            if artifact['sha256'] != integration['diff_sha256']:
                raise ValueError('Integrated diff differs from its recorded digest')
        else:
            changes.append(integration['failed'])
        for change in changes:
            if not any(c['obs_id'] == change['check'] for c in nodes[change['node_id']]['checks']):
                raise ValueError(f'Integration cites missing node check {change["check"]}')
    decisions = [store._decode('decisions', row) for row in store._db.execute(
        'SELECT * FROM decisions WHERE task_id=? ORDER BY rev', (task_id,))]
    return dict(schema=SCHEMA, task=dict(id=task_id, objective=task['objective'], contract=contract,
                                         target=task['target'], budget=task['budget']),
                graph=graph, nodes=list(nodes.values()), integration=integration, actions=actions,
                decisions=decisions, pause_history=pause_history)


def run_record(store, task_id):
    """Return a validated document. Its blob identity is release.digest_of(document)."""
    store = taskgraph._host(store, task_id)
    try:
        if store._db.in_transaction:
            document = _snapshot(store, task_id)
        else:
            with store._db:
                store._db.execute('BEGIN')
                document = _snapshot(store, task_id)
    except (KeyError, TypeError) as exc:
        raise ValueError(f'Incomplete run record for task {task_id}: {exc}') from exc
    problems = schema_errors(document, 'run-record-1.schema.json')
    if problems:
        raise ValueError('Invalid run record: ' + '; '.join(problems))
    if sanitize(document) != document:
        raise ValueError('Run record contains credential material and cannot be exported')
    return document
