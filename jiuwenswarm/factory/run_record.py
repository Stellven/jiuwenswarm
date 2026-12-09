"""A task's release-time provenance, read at a single SQLite snapshot."""
from collections import Counter
import hashlib
import json
import math
import re
from uuid import uuid4

from . import node_check, parallel, run_pause, scheduler, scheduler_actions, taskgraph, telemetry
from .contract_v2 import schema_errors
from .node_contract import from_contract
from .redact import sanitize
from .release import digest_of
from .store import NotFound

SCHEMA = 'factory.run-record/2'
MEDIA_TYPE = 'application/vnd.factory.run-record+json'
CONTRACT_KIND = 'release_contract'


def retain_contract(store, task, contract, sha256, *, planner_handoff=None):
    """Retain the release input for offline export, including before any scheduler turn."""
    task_id = task['task_id']
    data = contract.path.read_bytes()
    if hashlib.sha256(data).hexdigest() != sha256:
        raise ValueError('The release contract changed while it was being stored')
    document = json.loads(data)
    if sanitize(document) != document:
        raise ValueError('Release contract contains credential material and cannot be retained')
    store.put_artifact(task_id, 'release-contract:' + sha256, data, 'application/json', None)
    if planner_handoff is not None:
        return scheduler.host_record(
            store, task_id, CONTRACT_KIND, dict(sha256=sha256, revision=task['revision'], planner_handoff=planner_handoff),
            by='scheduler_handoff', module=__name__, limitations='Accepted planner bundle and operative intake contract.')
    if 'contract_sha256' not in task['constraints']:
        # A direct lab task can have a contract id without an intake pin. Record what
        # the lab manager actually sealed, without changing the operator's task.
        scheduler.host_record(store, task_id, CONTRACT_KIND, dict(sha256=sha256, revision=task['revision']),
                              by='lab_manager', module=__name__, limitations='Contract read for this release.')


def planner_handoff_receipt(store, task_id):
    """Return the original host receipt even after an operator revises the task contract."""
    for obs_id, values, _ in scheduler._host_records(store, task_id, CONTRACT_KIND):
        if 'planner_handoff' in values:
            return dict(values['planner_handoff'], receipt=obs_id, contract_sha256=values['sha256'])
    return None


BOUNDARY_KIND = 'scheduler_component_boundary'
BOUNDARY_HOST = dict(by='scheduler', module=__name__)


def _call_prefix(task_id, node_id):
    return 'factory.node/' + digest_of([task_id, node_id]) + '/'


def component_call_key(task_id, node_id):
    """Allocate an invocation key for a task/node-scoped scheduler capsule call."""
    return _call_prefix(task_id, node_id) + uuid4().hex


def graph_boundary(graph):
    return dict(rev=graph['rev'], ready_frontier=graph['ready_frontier'], nodes=[
        {k: node[k] for k in ('node_id', 'node_contract', 'state', 'depends_on', 'hold') if k in node}
        for node in graph['nodes']])


def boundary_call(home, task_id, node_id, call_id):
    from jiuwenswarm.ccv2.ccv2 import Host
    call = Host.archived_call(home / 'ccstore', call_id)
    if not re.fullmatch(re.escape(_call_prefix(task_id, node_id)) + '[0-9a-f]{32}', call['key']):
        raise ValueError('Capsule call was not issued for this task and node')
    return call


def retain_component_boundary(store, task_id, *, node_id, call_id):
    """Record the scheduler view next to the host call consumed for this node."""
    call = boundary_call(store.home, task_id, node_id, call_id)
    with store._transaction():
        handoff = planner_handoff_receipt(store, task_id)
        graph = taskgraph.plan_get(store, task_id)
        if not handoff or node_id not in {node['node_id'] for node in graph['nodes']}:
            raise ValueError('An accepted handoff and scoped graph node are required')
        work = scheduler.next_work(store, task_id)
        if work['task_id'] != task_id or work['graph_rev'] != graph['rev']:
            raise ValueError('Scheduler response differs from the scoped graph')
        next_work = {k: [item['node_id'] for item in work[k]] for k in ('runnable', 'to_finalize')}
        next_work.update(waiting=work['waiting'], done=work['done'])
        return scheduler.host_record(store, task_id, BOUNDARY_KIND,
            dict(node_id=node_id, handoff=handoff['receipt'], graph=graph_boundary(graph), next_work=next_work,
                 call_id=call_id, request_sha256=call['request_sha256'], receipt_sha256=call['receipt_sha256']),
            **BOUNDARY_HOST, limitations='Host call and scheduler view at one graph revision.')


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
    artifacts = dict.fromkeys([*obs['source_artifacts'], *found.get('artifacts', [])])
    ids = [*refs.get('evidence_ids', []), *found.get('evidence_ids', [])]
    # An actor can cite an observation alongside file receipts. Export its recorded
    # identity as evidence. Host-owned source and sealed-artifact references stay strict.
    for ref in refs.get('artifact_ids', []):
        cited_observation = store._db.execute(
            "SELECT 1 FROM evidence WHERE task_id=? AND id=? AND type='observation' AND cursor < "
            "(SELECT cursor FROM evidence WHERE task_id=? AND id=? AND type='observation') "
            "AND NOT EXISTS (SELECT 1 FROM artifacts WHERE task_id=? AND artifact_id=?)",
            (task_id, ref, task_id, obs['obs_id'], task_id, ref)).fetchone()
        if cited_observation:
            ids.append(ref)
        else:
            artifacts.setdefault(ref, None)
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


def _decision(store, task_id, obs, bindings):
    values = obs['values']
    record = _check(store, task_id, obs)
    record.pop('verifier')
    output = values['output']
    binding = bindings.get(values['binding'])
    if binding is None or binding['node_id'] != values['node_id']:
        raise ValueError(f'Decision {obs["obs_id"]} has no matching dispatch binding')
    record.update(verdict=values['outcome'], session=values.get('session_id'),
                  candidates=values['candidates'], reply=values.get('agent_reply'))
    measurements = []
    for entry in values.get('measurements', []):
        measurement_id = entry['obs_id']
        measurement = store._get('observations', task_id, measurement_id)
        measured = measurement['values']
        # Older receipts may omit the binding. A format-5 measurement always carries it.
        measured_binding = (measured.get('binding') if measured.get('format') == node_check.FORMAT
                            else measured.get('binding', values['binding']))
        if (measurement['kind'] != node_check.KIND or 'subjects' in measured
                or measured['node_id'] != values['node_id'] or measured['output'] not in values['candidates']
                or measured_binding != values['binding']):
            raise ValueError(f'Decision {obs["obs_id"]} cites an unrelated measurement {measurement_id}')
        check = _check(store, task_id, measurement)
        if verifier := check['verifier']:
            pin = binding['releases'].get(verifier['cc'])
            if pin is None or verifier['release'] != pin['release']:
                raise ValueError(f'Measurement {measurement_id} differs from its pinned verifier release')
        measurements.append(check)
    record['measurements'] = measurements
    if output == 'node':
        record.update(issues=values.get('issues', []), signoffs=values['signoffs'])
    else:
        cc = output.removeprefix('cc:')
        pin = binding['releases'].get(cc)
        if pin is None or values.get('release', pin['release']) != pin['release']:
            raise ValueError(f'Capsule check {obs["obs_id"]} differs from its pinned release')
        if values['outcome'] == 'pass' and (not values.get('kit_version') or not values.get('session_id')):
            raise ValueError(f'Passing capsule check {obs["obs_id"]} has no checker kit or session')
        kit = values.get('kit_version')
        tools = values.get('tool_rows')
        record.update(cc=cc, release=pin['release'], checker_kit_digest=digest_of(kit) if kit is not None else None,
                      tool_rows_digest=digest_of(tools) if tools is not None else None,
                      findings=values.get('findings', []), rules=(values.get('agent_reply') or {}).get('rules', []))
    return record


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
        signoffs = {c['obs_id']: c for c in node['cc_signoffs']}
        decisions = [*signoffs.values(), *node['node_verdicts']]
        failures = {c['obs_id'] for c in decisions if c['verdict'] == 'fail'}
        for verdict in node['node_verdicts']:
            for cc, obs_id in verdict['signoffs'].items():
                signed = signoffs.get(obs_id)
                if (signed is None or signed['cc'] != cc or not signed['passed']
                        or signed['binding'] != verdict['binding']
                        or any(verdict['candidates'].get(k) != v for k, v in signed['candidates'].items())):
                    raise ValueError(f'Node verdict {verdict["obs_id"]} cites an invalid sign-off {obs_id}')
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
    from .final_binding import BINDING_KIND
    bindings = {v['digest']: v for _, v, _ in scheduler._host_records(store, task_id, BINDING_KIND)}
    nodes = {n['node_id']: dict(node_id=n['node_id'], state=n['state'], preliminary_digest=None, finals=[], revisions=[],
                                turns=[], turn_outcomes=[], scheduler_gave_up=[], cc_signoffs=[], node_verdicts=[]) for n in graph['nodes']}
    buckets = {scheduler.TURN_KIND: 'turns', scheduler.TURN_END_KIND: 'turn_outcomes',
               scheduler_actions.REVISION_KIND: 'revisions', 'scheduler_gave_up': 'scheduler_gave_up'}
    actions, pause_history = [], []
    integration = None
    kinds = (*buckets, run_pause.KIND, run_pause.ACTOR_UNAVAILABLE, scheduler.REFUSAL_KIND, node_check.KIND, parallel.INTEGRATION_KIND,
             scheduler_actions.MERGE_REOPEN_KIND, scheduler_actions.END_KIND, scheduler_actions.FIX_TURN_KIND,
             'capsule_check', 'node_verdict', 'node_check', 'scheduler_check_stale')
    # Decode the selected observations at this snapshot, preserving the host_run boundary.
    rows = store._db.execute(f'SELECT * FROM observations WHERE task_id=? AND (kind IN '
                             f'({",".join("?" for _ in kinds)}) OR kind GLOB ? OR kind GLOB ?) ORDER BY rowid',
                             (task_id, *kinds, 'cc_request*', 'replan_*'))
    observations = [store._decode('observations', row) for row in rows]
    measurements = {row['obs_id'] for obs in observations if 'subjects' in obs['values']
                    for row in obs['values'].get('measurements', [])}
    for obs in observations:
        kind, obs_id = obs['kind'], obs['obs_id']
        try:
            if kind in {node_check.KIND, 'capsule_check', 'node_verdict', 'node_check'}:
                values = obs['values']
                if 'subjects' not in values:
                    if obs_id not in measurements and values.get('format') != node_check.FORMAT:
                        raise ValueError(f'Legacy node_check observation {obs_id} cannot enter a format-2 run record')
                    continue
                output = values['output']
                if output != 'node' and not output.startswith('cc:'):
                    raise ValueError(f'Unknown decision selector {output} in {obs_id}')
                bucket = 'node_verdicts' if output == 'node' else 'cc_signoffs'
                nodes[values['node_id']][bucket].append(_decision(store, task_id, obs, bindings))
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

    handoff = planner_handoff_receipt(store, task_id)
    for final in scheduler.recorded_finals(store, task_id):
        if digest_of(final['final']) != final['digest']:
            raise ValueError(f'Final contract digest mismatch for {final["node_id"]}')
        if final.get('planner_handoff_receipt') != (handoff or {}).get('receipt'):
            raise ValueError(f'Planner handoff receipt mismatch for final {final["digest"]}')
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
        declaration = node['retired_declaration'] if retired else (declared or {}).get(name)
        if declaration is not None:
            node['preliminary_digest'] = digest_of(dict(declaration, stage='preliminary'))
        elif node['turns'] or node['finals']:
            observations = [(t['issued'], t['preliminary_digest']) for t in node['turns']]
            observations.extend((f['created'], f['preliminary_digest']) for f in node['finals'])
            node['preliminary_digest'] = max(observations, key=lambda item: item[0])[1]
        elif name is not None and not retired:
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
            if not any(change['check'] in (verdict['obs_id'], *(m['obs_id'] for m in verdict['measurements']))
                       for verdict in nodes[change['node_id']]['node_verdicts']):
                raise ValueError(f'Integration cites missing node check {change["check"]}')
    decisions = [store._decode('decisions', row) for row in store._db.execute(
        'SELECT * FROM decisions WHERE task_id=? ORDER BY rev', (task_id,))]
    return dict(schema=SCHEMA, task=dict(id=task_id, objective=task['objective'], contract=contract,
                                         target=task['target'], budget=task['budget'],
                                         **({'planner_handoff': handoff} if handoff else {})),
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
    problems = schema_errors(document, 'run-record-2.schema.json')
    if problems:
        raise ValueError('Invalid run record: ' + '; '.join(problems))
    if sanitize(document) != document:
        raise ValueError('Run record contains credential material and cannot be exported')
    return document


def _num(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _tokens_of(value):
    if _num(value):
        return int(value)
    if isinstance(value, dict):
        if _num(value.get('total_tokens')):
            return int(value['total_tokens'])
        return sum(int(value[k]) for k in ('input_tokens', 'output_tokens') if _num(value.get(k)))
    return 0


def _is_lab_kind(kind):
    if not isinstance(kind, str):
        return False
    low = kind.strip().lower()
    return low in {'lab', 'lab_run', 'lab_ab', 'ab', 'spark', 'spark_eval', 'capped_run', 'native_result', 'measure'} or low.startswith(('lab', 'spark'))


def compute_run_metrics(snapshot):
    """Pure, deterministic KPI summary computed from a run snapshot.

    Accepts a run-record snapshot (or partial dict) with ``nodes``, ``attempts``,
    ``decisions``, ``pause_history``, ``actions``, and ``evaluations``.
    """
    snapshot = snapshot if isinstance(snapshot, dict) else {}
    nodes = list(snapshot.get('nodes') or [])
    attempts = list(snapshot.get('attempts') or [])
    decisions = list(snapshot.get('decisions') or [])
    pause_history = list(snapshot.get('pause_history') or [])
    actions = list(snapshot.get('actions') or [])
    evaluations = {
        row['inputs']['observation_id']: row
        for row in (snapshot.get('evaluations') or [])
        if isinstance(row, dict) and isinstance(row.get('inputs'), dict)
        and isinstance(row['inputs'].get('observation_id'), str)
    }

    timestamps = []

    def _note_ts(val):
        if _num(val):
            timestamps.append(float(val))

    first_custody_ts = None
    first_inference_ts = None

    def _note_custody(val):
        nonlocal first_custody_ts
        if _num(val) and (first_custody_ts is None or float(val) < first_custody_ts):
            first_custody_ts = float(val)

    def _note_inference(val):
        nonlocal first_inference_ts
        if _num(val) and (first_inference_ts is None or float(val) < first_inference_ts):
            first_inference_ts = float(val)

    accepted_deliveries = set()
    accepted_improvements = set()
    spark_s = 0.0

    reviewer_by_role = {}
    reviewer_total = 0
    reviewer_passed = 0
    reviewer_failed = 0
    reviewer_errors = 0
    reviewer_duration_ms = 0.0
    seen_reviewer_ids = set()

    def _tally_reviewer(role, verdict, passed, duration_ms=None, error_kind=None):
        nonlocal reviewer_total, reviewer_passed, reviewer_failed, reviewer_errors, reviewer_duration_ms
        reviewer_total += 1
        reviewer_by_role[role] = reviewer_by_role.get(role, 0) + 1
        if verdict == 'error' or bool(error_kind):
            reviewer_errors += 1
        elif passed is True or verdict in {'pass', 'ok'}:
            reviewer_passed += 1
        elif passed is False or verdict == 'fail':
            reviewer_failed += 1
        if _num(duration_ms):
            reviewer_duration_ms += float(duration_ms)

    scheduler_turns = 0
    actor_turns = 0
    total_tokens = 0

    for node in nodes:
        if not isinstance(node, dict):
            continue
        for t in (node.get('turns') or []):
            scheduler_turns += 1
            if isinstance(t, dict):
                _note_ts(t.get('issued'))
                _note_ts(t.get('created'))
                total_tokens += _tokens_of(t.get('tokens'))
        for o in (node.get('turn_outcomes') or []):
            if isinstance(o, dict):
                _note_ts(o.get('ended'))
                _note_ts(o.get('created'))
        for at in (node.get('actor_turns') or []):
            actor_turns += 1
            if isinstance(at, dict):
                _note_ts(at.get('created') or at.get('start') or at.get('ts'))
                total_tokens += _tokens_of(at.get('tokens'))
        for signoff in (node.get('cc_signoffs') or []):
            if not isinstance(signoff, dict):
                continue
            _note_ts(signoff.get('created'))
            if signoff.get('obs_id'):
                seen_reviewer_ids.add(('obs_id', signoff['obs_id']))
            if signoff.get('session'):
                seen_reviewer_ids.add(('session', signoff['session']))
            _tally_reviewer(
                'checker', signoff.get('verdict'), signoff.get('passed'),
                signoff.get('duration_ms'), signoff.get('error_kind'),
            )
            total_tokens += _tokens_of(signoff.get('tokens'))
        for verdict in (node.get('node_verdicts') or []):
            if not isinstance(verdict, dict):
                continue
            created = verdict.get('created')
            _note_ts(created)
            if verdict.get('obs_id'):
                seen_reviewer_ids.add(('obs_id', verdict['obs_id']))
            if verdict.get('session'):
                seen_reviewer_ids.add(('session', verdict['session']))
            _tally_reviewer(
                'node_verifier', verdict.get('verdict'), verdict.get('passed'),
                verdict.get('duration_ms'), verdict.get('error_kind'),
            )
            total_tokens += _tokens_of(verdict.get('tokens'))

    excused_attempts = set(str(x) for x in (snapshot.get('excused_attempts') or []))
    failed_lab_ids = set()
    reuse_counts = dict(receipts_reused=0, inflight_linked=0, stable_failures_skipped=0)

    for idx, action in enumerate(actions):
        if not isinstance(action, dict):
            continue
        kind = action.get('kind')
        values = action.get('values') if isinstance(action.get('values'), dict) else {}
        created = action.get('created', values.get('at', values.get('created')))
        _note_ts(created)
        if kind == 'attempt_excused':
            if values.get('attempt_id'):
                excused_attempts.add(str(values['attempt_id']))
        elif kind in {'reuse_decision', 'reuse.decision'}:
            act = values.get('action')
            if act == 'reuse_receipt':
                reuse_counts['receipts_reused'] += 1
            elif act == 'link_inflight':
                reuse_counts['inflight_linked'] += 1
            elif act == 'skip_stable_failure':
                reuse_counts['stable_failures_skipped'] += 1
        elif kind in {'actor_turn', 'agent_turn', 'agent.turn'}:
            actor_turns += 1
            total_tokens += _tokens_of(values.get('tokens'))
        elif kind in {'scheduler_turn', 'scheduler.turn'}:
            scheduler_turns += 1
            total_tokens += _tokens_of(values.get('tokens'))
        elif kind in {'reviewer_call', 'reviewer.call'}:
            oid = action.get('obs_id') or values.get('record_id')
            sid = values.get('session_id') or values.get('session')
            if (oid and ('obs_id', oid) in seen_reviewer_ids) or (sid and ('session', sid) in seen_reviewer_ids):
                continue
            _tally_reviewer(
                values.get('role') or 'reviewer',
                values.get('outcome') or values.get('verdict'),
                values.get('passed'),
                values.get('duration_ms'),
                values.get('error_kind'),
            )
            total_tokens += _tokens_of(values.get('tokens'))
        elif kind in {'lab_report', 'lab.report'}:
            _note_inference(created)
            verdict = values.get('verdict')
            passed = values.get('passed')
            if passed is None:
                passed = bool(
                    values.get('valid') is not False
                    and (verdict in {'pass', 'passed', 'accept', 'accepted', 'improved'}
                         or values.get('outcome') in {'pass', 'passed', 'ok', 'accepted'})
                )
            req_key = values.get('request_id') or action.get('obs_id') or idx
            if passed:
                accepted_deliveries.add(('req', req_key) if values.get('request_id') else ('lab_report', req_key))
                _note_custody(created)
                ratio = values.get('ratio')
                if values.get('improved') is True or verdict == 'improved' or (_num(ratio) and float(ratio) > 1.0):
                    accepted_improvements.add(('lab_report', req_key))
            elif values.get('valid') is False or verdict in {'fail', 'failed', 'invalid', 'error'} or passed is False:
                failed_lab_ids.add(str(values.get('attempt_id') or req_key))
            for field in ('spark_s', 'lease_s', 'eval_s', 'wall_s', 'wall_seconds'):
                if _num(values.get(field)) and float(values[field]) > 0:
                    spark_s += float(values[field])
                    break
        elif kind in {'lab_custody', 'lab.custody'}:
            if values.get('accepted') is True or values.get('passed') is True or values.get('outcome') in {'ok', 'pass', 'accepted'}:
                req_key = values.get('request_id') or action.get('obs_id') or idx
                accepted_deliveries.add(('req', req_key) if values.get('request_id') else ('lab_custody', req_key))
                _note_custody(created)
        elif kind in {'lab_result', 'ab_result', 'capped_run'}:
            if values.get('outcome') in {'ok', 'pass', 'passed'} or values.get('passed') is True or kind in {'lab_result', 'ab_result'}:
                _note_inference(created)
            if kind == 'ab_result':
                verified = telemetry.ab_improved(values, evaluations.get(action.get('obs_id'), {}))
            else:
                ratio = values.get('ratio')
                verified = (values.get('improved') is True or (_num(ratio) and float(ratio) > 1.0)) and values.get('gate') != 'fail'
            if verified:
                accepted_improvements.add((kind, action.get('obs_id') or idx))
            for field in ('spark_s', 'lease_s', 'eval_s', 'wall_s', 'wall_seconds'):
                if _num(values.get(field)) and float(values[field]) > 0:
                    spark_s += float(values[field])
                    break

    for idx, att in enumerate(attempts):
        if not isinstance(att, dict):
            continue
        _note_ts(att.get('started'))
        _note_ts(att.get('ended'))
        for h in (att.get('history') or []):
            if isinstance(h, dict):
                _note_ts(h.get('created'))
        kind = att.get('kind')
        if _is_lab_kind(kind):
            if att.get('state') == 'succeeded':
                _note_inference(att.get('ended') if _num(att.get('ended')) else att.get('started'))
            if att.get('state') == 'failed':
                failed_lab_ids.add(str(att.get('attempt_id') or idx))
            res = att.get('resources') if isinstance(att.get('resources'), dict) else {}
            if _num(res.get('spark_s')) and float(res['spark_s']) > 0:
                spark_s += float(res['spark_s'])
            elif _num(att.get('started')) and _num(att.get('ended')) and float(att['ended']) > float(att['started']):
                spark_s += float(att['ended']) - float(att['started'])

    for idx, dec in enumerate(decisions):
        if not isinstance(dec, dict):
            continue
        _note_ts(dec.get('created'))
        act = dec.get('action') if isinstance(dec.get('action'), dict) else {}
        if act.get('type') == 'accept':
            if not accepted_deliveries:
                accepted_deliveries.add(('decision', dec.get('rev') or dec.get('decision_id') or idx))
            ratio = act.get('ratio')
            if act.get('improved') is True or (_num(ratio) and float(ratio) > 1.0):
                accepted_improvements.add(('decision', dec.get('rev') or dec.get('decision_id') or idx))

    sorted_pauses = sorted(
        enumerate(p for p in pause_history if isinstance(p, dict)),
        key=lambda pair: (float(pair[1]['at']) if _num(pair[1].get('at')) else 0.0, pair[0]),
    )
    open_pauses = {}
    rescue_incidents = 0
    rescue_total_s = 0.0
    for idx, rec in sorted_pauses:
        at = float(rec['at']) if _num(rec.get('at')) else None
        _note_ts(at)
        act = rec.get('action')
        if act == 'pause':
            rescue_incidents += 1
            pid = rec.get('obs_id') or f'_pause_{idx}'
            if at is not None:
                open_pauses[pid] = at
        elif act == 'resume':
            ref = rec.get('pause')
            start_ts = open_pauses.pop(ref, None) if ref and ref in open_pauses else (
                open_pauses.pop(next(iter(open_pauses))) if open_pauses else None
            )
            if start_ts is not None and at is not None:
                rescue_total_s += max(0.0, at - start_ts)
    open_pause_since = next(iter(open_pauses.values())) if open_pauses else None

    t0 = min(timestamps) if timestamps else None
    wall_span_s = (max(timestamps) - t0) if len(timestamps) >= 2 and t0 is not None else 0.0
    candidates_accepted = len(accepted_deliveries)
    verified_improvements = len(accepted_improvements)
    excused_count = sum(1 for aid in failed_lab_ids if aid in excused_attempts)
    failed_total = len(failed_lab_ids)

    return dict(
        candidates_accepted=candidates_accepted,
        candidates_per_factory_hour=(candidates_accepted / (wall_span_s / 3600.0)) if wall_span_s > 0 else None,
        verified_improvements=verified_improvements,
        verified_improvements_per_spark_hour=(verified_improvements / (spark_s / 3600.0)) if spark_s > 0 else None,
        time_to_first_custody_s=(max(0.0, first_custody_ts - t0) if (t0 is not None and first_custody_ts is not None) else None),
        time_to_first_inference_s=(max(0.0, first_inference_ts - t0) if (t0 is not None and first_inference_ts is not None) else None),
        reviewer_calls=dict(
            total=reviewer_total,
            by_role=reviewer_by_role,
            passed=reviewer_passed,
            failed=reviewer_failed,
            errors=reviewer_errors,
            duration_ms=reviewer_duration_ms,
        ),
        model_turns=dict(
            actor_turns=actor_turns,
            scheduler_turns=scheduler_turns,
            reviewer_calls=reviewer_total,
            total_turns=actor_turns + scheduler_turns + reviewer_total,
            total_tokens=total_tokens,
        ),
        failed_lab_attempts=dict(
            total=failed_total,
            excused=excused_count,
            unexcused=failed_total - excused_count,
        ),
        operator_rescue=dict(
            incidents=rescue_incidents,
            total_s=rescue_total_s,
            open_pause_since=open_pause_since,
        ),
        reuse=reuse_counts,
    )


def run_metrics(store, task_id):
    """Compute deterministic KPI metrics for a task from its validated run record plus attempts/excused/reuse records."""
    host = taskgraph._host(store, task_id)
    document = run_record(host, task_id)
    attempts = [host._decode('attempts', row) for row in host._db.execute(
        'SELECT * FROM attempts WHERE task_id=? ORDER BY rowid', (task_id,))]
    extra_kinds = ('attempt_excused', 'reuse_decision', 'lab_report', 'capped_run', 'lab_result', 'ab_result', 'lab_request', 'lab_compiled_custody')
    extra_rows = host._db.execute(
        f'SELECT * FROM observations WHERE task_id=? AND kind IN ({",".join("?" for _ in extra_kinds)}) ORDER BY rowid',
        (task_id, *extra_kinds),
    ).fetchall()
    task = host.get_task(task_id)
    nodes = {node['node_id']: node for node in document['graph']['nodes']}
    extra_actions = []
    for row in extra_rows:
        obs = host._decode('observations', row)
        kind, values = obs['kind'], obs['values']
        if kind in {'lab_request', 'lab_compiled_custody'}:
            values = telemetry.custody_publication(host, task, nodes, obs)
            if values is None:
                continue
            kind = 'lab_custody'
        extra_actions.append(dict(kind=kind, obs_id=obs['obs_id'], created=obs['created'], values=values))
    evaluations = [host._decode('evaluations', row) for row in host._db.execute(
        'SELECT * FROM evaluations WHERE task_id=? ORDER BY rowid', (task_id,))]
    return compute_run_metrics(dict(document, attempts=attempts, evaluations=evaluations,
                                    actions=[*document['actions'], *extra_actions]))
