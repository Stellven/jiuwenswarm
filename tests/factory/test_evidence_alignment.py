"""CPU-only replay of competing CCs on the same evidence output."""
import json
from pathlib import Path

import pytest

from jiuwenswarm.factory import evidence_alignment, final_binding, node_check, node_finalize, scheduler, scheduler_actions
from jiuwenswarm.factory import taskgraph
from jiuwenswarm.factory.store import Store
from test_node_check_binding import ccs, new_task, node_of, update
from test_node_contracts import tiny_nodes
from test_node_kit_fixtures import RoleReviewer

TASK = 'alignment'
NODE = 'integrate'
OUTPUT = 'engine_map'
INSPECTOR = 'test.pack_thing'
WORKBENCH = 'test.checkout_only'


class Reviewer(RoleReviewer):
    required_read = None
    unavailable = False

    def __call__(self, prompt, *, role, workspace):
        packet = json.loads(prompt.split('\n')[-1])
        if role == 'checker' and packet['cc'] == WORKBENCH:
            if self.unavailable:
                raise node_check.TransientTransportError('fixture HTTP 502')
            if self.required_read and self.required_read not in packet['outputs'][OUTPUT]['refs']['evidence_ids']:
                return json.dumps(dict(verdict='fail',
                    rules=[dict(rule=packet['rules'], status='fail', evidence='candidate')], findings=[
                    dict(severity='blocker', what='Missing bounded-read evidence', evidence='candidate')]))
        return super().__call__(prompt, role=role, workspace=workspace)


@pytest.fixture
def checks(store, tmp_path, ccs):
    document = tiny_nodes()
    node, successor, _ = document['nodes']
    node['outputs'] = [dict(name=OUTPUT, kind='evidence')]
    node['ccs'] = [dict(cc=cc, outputs=[OUTPUT], checker=dict(tools=[]))
                   for cc in (INSPECTOR, WORKBENCH)]
    node['ccs'][0]['checker']['tools'] = [dict(tool=INSPECTOR + '.verify', outputs=[OUTPUT],
                                              stage='native CC execution')]
    node['node_limits'] = dict(fix_turns=2)
    successor.pop('inputs')
    new_task(store, tmp_path, TASK, document)
    result = scheduler.finalize(store, TASK, NODE, node_finalize.draft_final(node), 'Lock fixture contract')
    assert result['admitted'], result
    return node_check.NodeChecks(store, reviewer=Reviewer(), ccs_roots=[ccs])


def evidence(store, text):
    return store.append_observation(TASK, dict(kind='fixture', values=dict(node_id=NODE, text=text)))['obs_id']


def candidate(*ids):
    return {OUTPUT: dict(refs=dict(evidence_ids=list(ids)))}


@pytest.fixture
def source(store, tmp_path):
    pack = tmp_path / 'map'
    pack.write_text('engine map')
    row = store.append_observation(TASK, dict(kind='fixture', values=dict(node_id=NODE, pack=str(pack))))
    return row['obs_id'], str(pack)


def inspect(checks, source, *extra):
    ref, pack = source
    candidates = candidate(ref, *extra)
    candidates[OUTPUT]['verifier_inputs'] = dict(pack=pack)
    return start(checks, INSPECTOR, candidates)


def inspection_receipt(store, call, text, binding):
    blob = store.put_artifact(TASK, None, text.encode(), 'text/plain', call)
    row = store.append_observation(TASK, dict(kind='inspector.inspect', source_artifacts=[blob['artifact_id']],
        values=dict(node_id=NODE, measured=text),
        host_run=dict(node_id=NODE, dispatch_digest=binding, call_id=call, cc_attempt='attempt-' + call)))
    return row['obs_id']


def start(checks, cc, candidates, claim='checked the evidence', **options):
    return checks.start(TASK, NODE, 'cc:' + cc, candidates=candidates, step_claim=claim,
                        **(dict(background=False) | options))


def work_item(store):
    work = scheduler.next_work(store, TASK)
    item = next((item for item in work['runnable'] if item['node_id'] == NODE), None)
    assert item, work['waiting']
    return item


def test_next_work_exposes_current_shared_snapshot(checks, store, source, monkeypatch):
    original, pack = source
    addendum = evidence(store, 'bounded reads')
    first = inspect(checks, source)
    assert first['passed'] and first['measurements'][0]['passed'], first['reason']
    missing = work_item(store)['evidence_alignment']['ccs'][WORKBENCH]
    assert missing['state'] == 'missing'
    assert missing['call']['inputs']['candidates'] == candidate(original)
    second = start(checks, WORKBENCH, candidate(original, addendum))
    assert first['passed'] and second['passed'], (first['reason'], second['reason'])

    alignment = work_item(store)['evidence_alignment']
    brief = scheduler.brief(scheduler.next_work(store, TASK))
    assert brief['runnable'][0]['evidence_alignment'] == alignment
    snapshot = alignment['outputs'][OUTPUT]
    assert snapshot['digest'] == second['candidates'][OUTPUT]
    assert snapshot['refs'] == candidate(original, addendum)[OUTPUT]['refs']
    assert snapshot['reservation'] == dict(output='cc:' + WORKBENCH, seq=second['request_seq'],
        obs_id=f'node-check-request:{NODE}:cc:{WORKBENCH}:{second["request_seq"]}')
    with pytest.raises(ValueError, match='retained snapshot changed'):
        checks.start(TASK, **missing['call']['inputs'], background=False)
    assert alignment['ccs'][INSPECTOR]['state'] == 'superseded'
    assert alignment['ccs'][WORKBENCH]['state'] == 'current'
    reuse = alignment['ccs'][INSPECTOR]['call']['inputs']
    assert reuse['candidates'] == candidate(original, addendum)
    assert alignment['ccs'][INSPECTOR]['changed'][OUTPUT]['reservation'] == snapshot['reservation']
    assert 'node_verification' not in work_item(store)
    with pytest.raises(ValueError, match='passing sign-off'):
        checks.start(TASK, NODE, 'node', candidates=reuse['candidates'], background=False)
    assert not scheduler_actions.complete_verified_node(store, TASK)

    reuse['candidates'][OUTPUT]['verifier_inputs'] = dict(pack=pack)
    aligned = checks.start(TASK, **reuse, background=False)
    assert aligned['passed'], aligned['reason']
    assert checks.start(TASK, **reuse, background=False)['cached']
    item = work_item(store)
    assert item['evidence_alignment']['outputs'][OUTPUT] == snapshot
    progress = item['node_verification']
    assert progress['state'] == 'ready'
    assert progress['call']['inputs']['candidates'] == candidate(original, addendum)
    assert not scheduler_actions.complete_verified_node(store, TASK)
    paths = []
    monkeypatch.setattr(node_check, '_spawn', lambda argv, **kwargs: paths.append(Path(argv[-1])))
    checks.start(TASK, **progress['call']['inputs'], background=True)
    assert work_item(store)['node_verification']['state'] == 'running'
    assert not scheduler_actions.complete_verified_node(store, TASK)
    verdict = checks._decide(json.loads((paths[0] / 'request.json').read_text()))
    assert verdict['passed'] and verdict['signoffs'] == {INSPECTOR: aligned['obs_id'], WORKBENCH: second['obs_id']}
    assert work_item(store)['node_verification']['state'] == 'passed'
    with pytest.raises(ValueError, match='cite .* to close'):
        update(store, TASK, node_id=NODE, state='done', evidence_ids=[aligned['obs_id'], verdict['obs_id']])
    assert scheduler_actions.complete_verified_node(store, TASK) == NODE
    node = node_of(store, TASK, NODE)
    assert node['state'] == 'done'
    assert set(node['evidence_ids']) == {aligned['obs_id'], second['obs_id'], verdict['obs_id']}
    successor = scheduler.next_work(store, TASK)
    assert 'build' in {item['node_id'] for item in successor['to_finalize'] + successor['runnable']}


def test_duplicate_and_dropped_coverage_exhaust_alignment_across_restart(checks, store, source):
    original, _ = source
    binding = scheduler.bind_dispatch(store, TASK, node_of(store, TASK, NODE))['digest']
    native = inspection_receipt(store, 'first', 'bounded source content', binding)
    initial = inspect(checks, source, native)
    assert initial['passed']
    original_scope = candidate(original, native)
    addendum = evidence(store, 'map citations resolved to bounded reads')
    scoped = start(checks, WORKBENCH, candidate(original, native, addendum))
    assert scoped['passed']
    checks.reviewer.required_read = addendum
    duplicate = inspection_receipt(store, 'repeat', 'bounded source content', binding)
    widened = inspect(checks, source, native, addendum, duplicate)
    assert widened['passed'] and widened['candidates'] != scoped['candidates']
    assert work_item(store)['evidence_alignment']['ccs'][WORKBENCH]['state'] == 'superseded'
    assert node_check.signoffs(store, TASK, node_of(store, TASK, NODE)).keys() == {INSPECTOR}
    with pytest.raises(ValueError, match='passing sign-off'):
        checks.start(TASK, NODE, 'node', candidates=candidate(original, native, addendum, duplicate),
                     background=False)

    # Transport failure and unrelated observation traffic cannot spend or reset alignment repair.
    checks.reviewer.unavailable = True
    assert start(checks, WORKBENCH, original_scope)['outcome'] == 'error'
    assert 'blockers' not in scheduler.next_work(store, TASK)
    evidence(store, 'unrelated late observation')
    with Store(store.home) as restarted:
        resumed = node_check.NodeChecks(restarted, reviewer=Reviewer(), ccs_roots=checks.ccs_roots)
        resumed.reviewer.required_read = addendum
        dropped = start(resumed, WORKBENCH, original_scope)
        assert dropped['outcome'] == 'fail', dropped['reason']
        statuses = resumed.status(TASK, NODE)['evidence_alignment']['ccs']
        assert statuses[WORKBENCH]['state'] == 'failed'
        assert statuses[INSPECTOR]['state'] == 'superseded'
        work = scheduler.next_work(restarted, TASK)
        blocker = work['blockers'][NODE]
        assert blocker == dict(kind='evidence_alignment', output=OUTPUT, result_id=dropped['obs_id'],
                               used=2, limit=2, digest=dropped['candidates'][OUTPUT])
        assert 'alignment exhausted' in work['waiting'][NODE]
        assert scheduler_actions.failures(restarted, TASK)[0]['kind'] == 'evidence_alignment'
        assert not node_check.requests_for(restarted, TASK, node_of(restarted, TASK, NODE), 'node')
        assert not scheduler_actions.complete_verified_node(restarted, TASK)
        assert work['waiting']['build'] == 'waiting for integrate'
        assert scheduler_actions.fix_progress(restarted, TASK, node_of(restarted, TASK, NODE),
                                              dict(node_limits=dict(fix_turns=2)))['used'] == 0

        # Reopening the node removes the old final and binding from the budget scope.
        old_node = node_of(restarted, TASK, NODE)
        final, _ = scheduler.effective_contract(restarted, TASK, old_node,
                                                scheduler._contracts(restarted, restarted.get_task(TASK)))
        taskgraph.operator_patch(restarted, TASK, 'reopen', NODE, 'start a new fixture generation')
        assert scheduler.finalize(restarted, TASK, NODE, final, 'admit reopened fixture')['admitted']
        fresh = start(resumed, WORKBENCH, candidate(original, addendum))
        assert fresh['passed'] and fresh['binding'] != binding and fresh['generation'] != scoped['generation']
        assert work_item(restarted)['evidence_alignment']['ccs'][INSPECTOR]['state'] == 'missing'
        assert scheduler_actions.failures(restarted, TASK) == []


def test_unstarted_and_late_jobs_cannot_reacquire_custody(checks, store, source, monkeypatch):
    original, _ = source
    initial = inspect(checks, source)
    assert initial['passed']
    paths = []
    monkeypatch.setattr(node_check, '_spawn', lambda argv, **kwargs: paths.append(Path(argv[-1])))
    pending = start(checks, WORKBENCH, candidate(original), background=True)
    assert pending['state'] == 'running'
    addendum = evidence(store, 'new source coverage')
    fresh = inspect(checks, source, addendum)
    assert fresh['passed'] and fresh['candidates'] != initial['candidates']
    assert not scheduler_actions.pending_decisions(store, TASK)
    late_packet = json.loads((paths[0] / 'request.json').read_text())
    late = checks._decide(late_packet)
    assert late['passed'], late['reason']  # Historical judgment retains its original meaning.
    assert not scheduler_actions.complete_verified_node(store, TASK)
    assert node_check.signoffs(store, TASK, node_of(store, TASK, NODE)).keys() == {INSPECTOR}

    alignment = work_item(store)['evidence_alignment']
    assert alignment['outputs'][OUTPUT]['digest'] == fresh['candidates'][OUTPUT]
    assert alignment['ccs'][WORKBENCH]['state'] == 'superseded'
    assert alignment['ccs'][WORKBENCH]['result_id'] == late['obs_id']
    reuse = alignment['ccs'][WORKBENCH]['call']['inputs']
    assert reuse['candidates'] == candidate(original, addendum)
    # Submit the same envelope the actor receives via the normal capability dispatch.
    monkeypatch.setattr(node_check, 'default_reviewer', lambda: checks.reviewer)
    node_check.dispatch(store, TASK, 'start', reuse)
    aligned = checks._decide(json.loads((paths[1] / 'request.json').read_text()))
    assert aligned['passed'], aligned['reason']
    assert work_item(store)['node_verification']['state'] == 'ready'

    checks.reviewer.unavailable = True
    error = start(checks, WORKBENCH, candidate(original, addendum), claim='recheck')
    assert error['error_kind'] == 'transient_transport'
    additional = evidence(store, 'another file and its bounded reads')
    latest = inspect(checks, source, addendum, additional)
    assert latest['passed']
    assert scheduler_actions.retry_check_errors(store, TASK) == (set(), set())
    assert len(paths) == 2  # No worker can retry the now-superseded transport failure.
    assert work_item(store)['evidence_alignment']['outputs'][OUTPUT]['digest'] == latest['candidates'][OUTPUT]


def test_new_coverage_and_another_current_signoff_advance_alignment(checks, store, source):
    original, pack = source
    node = node_of(store, TASK, NODE)
    binding = scheduler.bind_dispatch(store, TASK, node)
    native = inspection_receipt(store, 'first', 'initial source', binding['digest'])
    assert inspect(checks, source, native)['passed']
    read = evidence(store, 'bounded reads')
    assert start(checks, WORKBENCH, candidate(original, native, read))['passed']
    duplicate = inspection_receipt(store, 'repeat', 'initial source', binding['digest'])
    assert inspect(checks, source, native, read, duplicate)['passed']
    progress = evidence_alignment.repair_progress(store, TASK, node, node['check'], binding)
    assert progress[OUTPUT]['used'] == 1

    extra = inspection_receipt(store, 'new', 'new covered source', binding['digest'])
    corrected = start(checks, WORKBENCH, candidate(original, native, read, extra))
    assert corrected['passed']
    progress = evidence_alignment.repair_progress(store, TASK, node, node['check'], binding)
    assert progress[OUTPUT]['used'] == 0
    alignment = work_item(store)['evidence_alignment']
    assert alignment['ccs'][INSPECTOR]['state'] == 'superseded'
    reuse = alignment['ccs'][INSPECTOR]['call']['inputs']
    reuse['candidates'][OUTPUT]['verifier_inputs'] = dict(pack=pack)
    assert checks.start(TASK, **reuse, background=False)['passed']
    assert evidence_alignment.repair_progress(store, TASK, node, node['check'], binding) == {}
    assert final_binding.frozen_binding(store, TASK, NODE)['digest'] == binding['digest']
    assert work_item(store)['node_verification']['state'] == 'ready'
