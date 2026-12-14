"""The normal output and CC sign-off routes use the sealed source verifier."""

import json
import shlex
import shutil
import sys
import time
from pathlib import Path

import pytest

from jiuwenswarm.ccv2.ccv2 import Host
from jiuwenswarm.factory import final_binding, node_check, parallel, scheduler, taskgraph
from jiuwenswarm.factory.node_finalize import draft_final
from test_node_check import Reviewer, PASS, git
from test_node_contracts import tiny_nodes, write_contract
from test_node_kit_fixtures import RoleReviewer


CC = 'factory.engine_inspector'
TOOL = CC + '.verify_source'


def inspect_source(store, task_id, node_id, workspace, monkeypatch, subpath=None):
    binding = final_binding.freeze_binding(store, task_id, node_id)
    release = binding['releases'][CC]['release']
    with monkeypatch.context() as patch:
        patch.setenv('FACTORY_HOME', str(store.home))
        patch.setenv('FACTORY_TASK_ID', task_id)
        patch.setenv('FACTORY_NODE_ID', node_id)
        patch.setenv('FACTORY_ACTOR_DISPATCH_DIGEST', binding['digest'])
        patch.setenv('FACTORY_DOCKER', '/bin/false')
        patch.delenv('FACTORY_PYTHON', raising=False)
        host = Host(store.home / 'ccstore', resources={'owned': dict(kind='workspace', path=str(workspace))})
        inputs = {'source': 'owned'}
        if subpath is not None:
            inputs['subpath'] = subpath
        receipt = host.call(release, 'inspect', inputs, grants=['workspace.read', 'process.exec'])
    assert receipt['state'] == 'succeeded', receipt
    return receipt['outputs']['evidence']['observation_id']


@pytest.fixture(params=['output', 'signoff', 'node', 'default'])
def source_check(request, store, tmp_path, monkeypatch):
    route = request.param
    worktree = route.startswith('worktree')
    signoff = route in ('signoff', 'worktree', 'worktree-explicit')
    monkeypatch.setenv('PYTHONPATH', str(Path(__file__).resolve().parents[2]), prepend=':')
    task_id, node_id, output = 'source-task', 'inspect_engine', 'engine_map'
    checkout = store.home / 'agent-workspace' / 'engine'
    checkout.mkdir(parents=True)
    git(checkout, 'init', '-q')
    git(checkout, 'commit', '--allow-empty', '-qm', 'stock')
    commit = git(checkout, 'rev-parse', 'HEAD')
    stage = 'native CC execution'
    entry = dict(tool=TOOL, stage=stage, inputs=dict(expected_commit=commit), outputs=[output])
    task = dict(task_id=task_id, objective='Inspect the pinned source', source=dict(subpath=checkout.name))
    if worktree:
        task['constraints'] = {'parallel': {'max_nodes': 2, 'worktrees': True}}
        task['source']['pre_integration_commit'] = commit
    check = dict(outputs=[dict(name=output, kind='evidence', verifier=TOOL, stage=stage,
                               inputs=entry['inputs'], review=True)])
    if route in ('default', 'default-frozen'):
        task['constraints'] = {'node_checks': {'inspect': check}}
    if signoff or route == 'node':
        document = tiny_nodes()
        source, build, _ = document['nodes']
        source.update(node_id=node_id, kind='inspect', stage='preliminary',
                      outputs=[dict(name=output, kind='evidence', criteria=['Inspect the current source.'])],
                      work=dict(helpful_ccs=[CC]),
                      ccs=[dict(cc=CC, outputs=[output], checker=dict(tools=[entry]))],
                      verifier=dict(review=route != 'node'))
        build.update(predecessors=[node_id], inputs=[dict(name='source', **{'from': f'{node_id}.{output}'})],
                     ccs=[dict(cc=CC, outputs=['sources'], checker=dict(tools=[]))])
        document['nodes'][-1]['ccs'][0]['cc'] = CC
        task['contract_id'] = write_contract(tmp_path, document)
    task = store.create_task(task)
    store.advance_decision(task_id, 0, dict(hypothesis='Inspect current source'))
    if 'contract_id' in task and task['contract_id']:
        taskgraph.seed_plan(store, task)
        decision = scheduler.finalize(store, task_id, node_id, draft_final(source), 'Verify the source pin')
        assert decision['admitted'], decision
    else:
        planned = dict(node_id=node_id, kind='inspect', title='Inspect')
        if route in ('output', 'worktree-output-explicit'):
            planned['check'] = check
        taskgraph.plan_patch(store, task_id, dict(add=[planned]), 0, 1)
    monkeypatch.setenv('FACTORY_DOCKER', '/bin/false')
    assigned = checkout
    if worktree:
        assigned, failure = parallel.node_worktree(store, task_id, node_id, checkout, commit)
        assert failure is None
    obs_id = (None if route.endswith('-explicit') or route == 'default-frozen'
              else inspect_source(store, task_id, node_id, assigned, monkeypatch))
    reviewer = RoleReviewer() if signoff else Reviewer(PASS)

    def submit(refs, *, given=None, configured=reviewer):
        args = dict(refs=dict(evidence_ids=refs))
        if given is not None:
            args['verifier_inputs'] = given
        checks = node_check.NodeChecks(store, reviewer=configured)
        if signoff or route == 'node':
            selector = 'node' if route == 'node' else 'cc:' + CC
            return checks.start(task_id, node_id, selector, candidates={output: args},
                                step_claim='Inspected source', background=False)
        return checks.start(task_id, node_id, output, **args, background=False)

    return store, task_id, node_id, checkout, commit, obs_id, submit


def test_resolves_cited_source_before_dispatch(source_check):
    _, _, _, _, _, obs_id, submit = source_check
    result = submit([obs_id])
    assert result['passed'], result['reason']


@pytest.mark.parametrize('explicit', [False, True])
def test_start_through_node_check_dispatch(source_check, monkeypatch, explicit):
    store, task_id, node_id, checkout, commit, obs_id, _ = source_check
    node = next(n for n in taskgraph.plan_get(store, task_id)['nodes'] if n['node_id'] == node_id)
    spec = node_check.effective_spec(store.get_task(task_id), node)
    args = {'refs': {'evidence_ids': [obs_id]}}
    if explicit:
        record = store.scoped(task_id).append_observation(
            task_id, dict(kind='engine_map', values=dict(node_id=node_id, revision=commit)))
        args = dict(refs={'evidence_ids': [record['obs_id']]}, verifier_inputs={'commit': commit})
    if 'ccs' in spec:
        selector = 'cc:' + CC if spec['verifier']['review'] else 'node'
        inputs = dict(candidates={'engine_map': args}, step_claim='Inspected source')
    else:
        selector = 'engine_map'
        inputs = args
    monkeypatch.setenv('FACTORY_HOME', str(store.home))
    monkeypatch.setenv('FACTORY_TASK_ID', task_id)
    monkeypatch.setenv('FACTORY_WORKSPACE', str(checkout))
    monkeypatch.delenv('FACTORY_PYTHON', raising=False)
    program = (
        'import json,os,sys\n'
        'prompt = sys.stdin.read()\n'
        'reply = dict(verdict="pass", findings=[])\n'
        'if os.environ["FACTORY_REVIEW_ROLE"] == "checker":\n'
        '    packet = json.loads(prompt.splitlines()[-1])\n'
        '    reply["rules"] = [dict(rule=packet["rules"], status="pass", evidence="fixture")]\n'
        'else:\n'
        '    reply["summary"] = "fixture"\n'
        'print(json.dumps(reply))\n'
    )
    monkeypatch.setenv('FACTORY_REVIEW_CMD', shlex.join([sys.executable, '-c', program]))
    start = dict(node_id=node_id, output=selector, **inputs)
    if selector == 'engine_map':
        # The host output route predates the scheduler final required by the actor capsule.
        started = node_check.dispatch(store.scoped(task_id), task_id, 'start', start)
    else:
        host = Host(store.home / 'ccstore')
        release = host.prepare(node_check.capsule_folder('factory.node_check'))
        receipt = host.call(release, 'start', start, grants=['process.exec'])
        assert receipt['state'] == 'succeeded', receipt['diagnostics']
        started = receipt['outputs']['result']
    assert started['state'] == 'running'
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        checks = node_check.checks_for(store, task_id, node_id, selector)
        if checks and checks[-1]['state'] == 'finished':
            assert checks[-1]['passed'], checks[-1]['reason']
            assert len(node_check.requests_for(store, task_id, node, selector)) == 1
            status = node_check.dispatch(store.scoped(task_id), task_id, 'status', {'node_id': node_id})
            if selector == 'node':
                assert status['node_verdict']['passed']
            elif selector.startswith('cc:'):
                assert status['signoffs'][CC]['passed']
            else:
                assert status['outputs'][selector]['latest']['passed']
            return
        time.sleep(0.05)
    pytest.fail('The capsule-started check did not finish')


def test_missing_commit_is_rejected_before_reviewer_or_child_check(source_check, monkeypatch):
    store, task_id, node_id, _, commit, _, submit = source_check
    actor_record = store.scoped(task_id).append_observation(
        task_id, dict(kind='engine_map', values=dict(node_id=node_id, commit=commit, revision=commit)))
    imitation = store.scoped(task_id).append_observation(
        task_id, dict(kind='inspector.inspect', values=dict(node_id=node_id, source=dict(commit=commit))))

    def reviewer():
        pytest.fail('Missing source input must be rejected before selecting a reviewer')

    monkeypatch.setattr(node_check, 'default_reviewer', reviewer)
    for refs in ([actor_record['obs_id']], [actor_record['obs_id'], imitation['obs_id']]):
        with pytest.raises(node_check.CheckError, match='cite.*inspector.inspect'):
            submit(refs, configured=None)
    assert not node_check.checks_for(store, task_id, node_id)
    for selector in ('engine_map', 'cc:' + CC, 'node'):
        assert not node_check.requests_for(store, task_id, {'node_id': node_id}, selector)


@pytest.mark.parametrize('case', ['wrong_commit', 'moved_checkout', 'match'])
def test_explicit_commit_reaches_independent_native_check(source_check, monkeypatch, case):
    store, task_id, node_id, checkout, commit, obs_id, submit = source_check
    def unexpected_archive(*args, **kwargs):
        pytest.fail('An explicit commit must not consult the inspector archive')

    monkeypatch.setattr(Host, 'archived_call', unexpected_archive)
    with pytest.raises(node_check.CheckError, match='contract pins verifier inputs expected_commit'):
        submit([obs_id], given={'expected_commit': 'f' * 40})
    assert not node_check.checks_for(store, task_id, node_id)
    actor_record = store.scoped(task_id).append_observation(
        task_id, dict(kind='engine_map', values=dict(node_id=node_id, revision=commit, different='f' * 40)))
    refs = [actor_record['obs_id']]
    if case == 'moved_checkout':
        git(checkout, 'commit', '--allow-empty', '-qm', 'new revision')
    result = submit(refs, given={'commit': 'f' * 40 if case == 'wrong_commit' else commit})
    matches = case == 'match'
    assert result['passed'] == matches, result
    measurement = next(row for row in result.get('measurements', [result]) if row.get('verifier'))
    assert measurement['verifier']['checks'][0]['status'] == ('pass' if matches else 'fail')


@pytest.mark.parametrize('cite_new_head', [False, True])
def test_checkout_and_expected_pin_are_verified_independently(source_check, monkeypatch, cite_new_head):
    store, task_id, node_id, checkout, _, original, submit = source_check
    git(checkout, 'commit', '--allow-empty', '-qm', 'new revision')
    updated = inspect_source(store, task_id, node_id, checkout, monkeypatch)
    with pytest.raises(node_check.CheckError, match='observations disagree'):
        submit([original, updated])
    result = submit([updated if cite_new_head else original])
    assert result['outcome'] == 'fail', result
    measurement = next(row for row in result.get('measurements', [result]) if row.get('verifier'))
    verifier = measurement['verifier']
    assert verifier['call'] and verifier['checks'][0]['name'] == 'source_pin'
    assert verifier['checks'][0]['status'] == 'fail'


@pytest.mark.parametrize('scope', ['other_checkout', 'other_node', 'other_task', 'stale_dispatch'])
def test_only_current_owned_candidate_evidence_is_accepted(source_check, monkeypatch, scope):
    store, task_id, node_id, checkout, commit, obs_id, submit = source_check
    if scope == 'other_checkout':
        other = checkout.parent / 'other'
        shutil.copytree(checkout, other)  # Even an identical HEAD in a different checkout is foreign.
        cited = inspect_source(store, task_id, node_id, other, monkeypatch)
    elif scope == 'stale_dispatch':
        final = final_binding.current_final(store, task_id, node_id)
        taskgraph.operator_patch(store, task_id, 'reopen', node_id, 'new dispatch')
        if final:
            decision = scheduler.finalize(store, task_id, node_id, final['final'], 'Check the new dispatch')
            assert decision['admitted'], decision
        cited = obs_id
    else:
        producing_task = task_id
        if scope == 'other_task':
            producing_task = 'foreign-task'
            store.create_task(dict(task_id=producing_task, objective='Inspect another task',
                                   source=dict(subpath=checkout.name)))
            store.advance_decision(producing_task, 0, dict(hypothesis='Inspect source'))
        producing_node = 'unrelated' if scope == 'other_node' else node_id
        graph = taskgraph.plan_get(store, producing_task)
        entry = dict(name='engine_map', kind='evidence', verifier=TOOL, stage='native CC execution',
                     inputs=dict(expected_commit=commit))
        taskgraph.plan_patch(store, producing_task, dict(add=[dict(node_id=producing_node, kind='inspect',
                             title='Separate inspection', check=dict(outputs=[entry]))]), graph['rev'], 1)
        cited = inspect_source(store, producing_task, producing_node, checkout, monkeypatch)
    with pytest.raises(node_check.CheckError, match='cite.*inspector.inspect'):
        submit([cited])
    assert not node_check.checks_for(store, task_id, node_id)


@pytest.mark.parametrize('source_check', ['output', 'worktree'], indirect=True)
def test_foreign_worktree_receipt_cannot_follow_retargeted_alias(source_check, monkeypatch):
    store, task_id, node_id, checkout, commit, current, submit = source_check
    actual = store.read(task_id, current)['host_run']['source_checkout']['path']
    foreign = checkout.parent / 'foreign-worktree'
    git(checkout, 'worktree', 'add', '--quiet', '--detach', str(foreign), commit)
    alias = checkout.parent / '.venv' / 'alias'
    alias.parent.mkdir()
    alias.symlink_to(foreign, target_is_directory=True)
    receipt = inspect_source(store, task_id, node_id, checkout.parent, monkeypatch,
                             subpath=str(alias.relative_to(checkout.parent)))
    with pytest.raises(node_check.CheckError, match='cite.*inspector.inspect'):
        submit([receipt])
    alias.unlink()
    alias.symlink_to(actual, target_is_directory=True)
    with pytest.raises(node_check.CheckError, match='cite.*inspector.inspect'):
        submit([receipt])
    assert not node_check.checks_for(store, task_id, node_id)
    result = submit([receipt, current])
    assert result['passed'], result['reason']


@pytest.mark.parametrize('source_check', ['worktree'], indirect=True)
def test_dirty_assigned_worktree_cannot_pass_on_clean_primary_checkout(source_check):
    store, task_id, node_id, _, _, obs_id, submit = source_check
    workspace = Path(store.read(task_id, obs_id)['host_run']['source_checkout']['path'])
    (workspace / 'untracked.txt').write_text('new content\n')
    reviewer = RoleReviewer()
    result = submit([obs_id], configured=reviewer)
    assert not result['passed']
    assert 'worktree must still be clean' in result['reason']
    assert not reviewer.packets


@pytest.mark.parametrize('source_check', ['worktree-output-explicit', 'worktree-explicit'], indirect=True)
@pytest.mark.parametrize('case', ['clean', 'replaced', 'dirty', 'stale_head', 'wrong_pin'])
def test_explicit_commit_checks_assigned_worktree(source_check, monkeypatch, case):
    store, task_id, node_id, _, commit, _, submit = source_check
    node = next(n for n in taskgraph.plan_get(store, task_id)['nodes'] if n['node_id'] == node_id)
    workspace = parallel.assigned_worktree(store, task_id, node, commit)
    if case == 'dirty':
        (workspace / 'untracked.txt').write_text('new content\n')
    if case in ('stale_head', 'wrong_pin'):
        git(workspace, 'commit', '--allow-empty', '-qm', 'new revision')
    supplied = git(workspace, 'rev-parse', 'HEAD') if case == 'wrong_pin' else commit
    actor_record = store.scoped(task_id).append_observation(
        task_id, dict(kind='engine_map', values=dict(node_id=node_id, revision=supplied)))
    monkeypatch.setattr(Host, 'archived_call', lambda *a, **kw: pytest.fail('Explicit input loaded an archive'))
    signoff = 'ccs' in node['check']
    reviewer = RoleReviewer() if signoff else Reviewer(PASS)
    result = submit([actor_record['obs_id']], given={'commit': supplied}, configured=reviewer)
    assert result['passed'] == (case in ('clean', 'replaced')), result['reason']
    if not result['passed']:
        assert 'worktree must still be clean at the cited and pinned commit' in result['reason']
        assert not (reviewer.packets if signoff else reviewer.prompts)
        return
    check = next(row for row in result.get('measurements', [result]) if row.get('verifier'))
    check = dict(store.read(task_id, check['obs_id'])['values'], obs_id=check['obs_id'])
    request_file = store.home / 'node-checks' / check['key'][:32] / 'request.json'
    original = request_file.read_bytes()
    packet = json.loads(original)
    identity = packet['source_observation']
    assert (identity['path'], identity['device'], identity['inode']) == (
        str(workspace), workspace.stat().st_dev, workspace.stat().st_ino)
    patch = dict(update=[dict(node_id=node_id, state='done', evidence_ids=[result['obs_id']])])
    if case == 'replaced':
        parked = workspace.with_name('parked-worktree')
        git(workspace, 'worktree', 'move', str(workspace), str(parked))
        git(parked, 'worktree', 'add', '--detach', str(workspace), commit)
        expected = 'checkout was replaced'
    else:
        identity['inode'] += 1
        request_file.write_text(json.dumps(packet))
        with pytest.raises(node_check.ExecutionError, match='differs from the host reservation'):
            with node_check.closure_checks(store, task_id, patch):
                pytest.fail('Closure accepted a changed custody packet')
        request_file.write_bytes(original)
        (workspace / 'untracked.txt').write_text('changed after sign-off\n')
        expected = 'worktree must still be clean'
    with pytest.raises(node_check.CheckError, match=expected):
        with node_check.closure_checks(store, task_id, patch):
            pytest.fail(f'Closure accepted stale source evidence {check["obs_id"]}')


@pytest.mark.parametrize('source_check', ['default-frozen'], indirect=True)
def test_operator_reopens_baseline_task_default_binding(source_check, monkeypatch):
    from jiuwenswarm.factory.cli import main

    store, task_id, node_id, checkout, commit, _, submit = source_check
    actor_record = store.scoped(task_id).append_observation(
        task_id, dict(kind='engine_map', values=dict(node_id=node_id, revision=commit)))
    old = submit([actor_record['obs_id']], given={'commit': commit})
    assert old['passed'], old
    old_observation = store.read(task_id, old['obs_id'])
    old_call = old_observation['values']['verifier']['call']
    archive = store.home / 'ccstore' / 'attempts' / old_call / 'receipt.json'
    old_receipt = archive.read_bytes()

    # Emitted by freeze_binding on baseline M2 3f4c70d38748e468ed0edfd356a4acf59c4f8593
    # for this task and node. The task default was omitted from the baseline release selection.
    baseline = dict(
        format='factory.dispatch-binding/1', task_id='source-task', node_id='inspect_engine',
        node_contract=None, final_digest=None, preliminary_digest=None, generation=None, reopen=None,
        dependencies=[], inputs={}, contract_sha256=None, releases={},
        source=dict(digest='daaedecf90d0990ca2c278354c0439c0da09aa683e158c033659c339ef12e7b3'),
        digest='775a908adbeba3a67d022cfbb4196bb553d76adfab992865479f91b0945d8f26',
        compat_digest='dd8f6fef2021563edca5a9833bff12acb89325a443bff2e5aa72bf0db318b0bd',
    )
    binding_id = f'{task_id}:binding:{node_id}:{baseline["digest"][:16]}'
    with store._transaction():
        store._insert('observations', dict(
            obs_id=binding_id, task_id=task_id, source_artifacts=[], kind=final_binding.BINDING_KIND,
            values=baseline, error={}, host_run=dict(by='host'), confidence=None, limitations='',
            created=time.time()))
    old_binding = store.read(task_id, binding_id)
    guidance = 'reopen source-task inspect_engine'
    with pytest.raises(ValueError, match=guidance):
        final_binding.freeze_binding(store, task_id, node_id)
    with pytest.raises(node_check.CheckError, match=guidance):
        submit([actor_record['obs_id']], given={'commit': commit})
    assert final_binding.frozen_binding(store, task_id, node_id) == baseline

    main(['--home', str(store.home), 'reopen', task_id, node_id, 'Refresh task-default source verifier pin'])
    graph = taskgraph.plan_get(store, task_id)
    node = next(n for n in graph['nodes'] if n['node_id'] == node_id)
    assert final_binding.frozen_binding(store, task_id, node_id) is None
    assert node_check.decisive(store, task_id, node, 'engine_map')[0] is None

    def close(obs_id):
        return taskgraph.plan_patch(store, task_id, dict(update=[
            dict(node_id=node_id, state='done', evidence_ids=[obs_id])]), graph['rev'], 1)

    with pytest.raises(ValueError, match='needs a passing node check'):
        close(old['obs_id'])
    current_obs = inspect_source(store, task_id, node_id, checkout, monkeypatch)
    binding = final_binding.frozen_binding(store, task_id, node_id)
    assert binding['reopen'] == node['checks_after']
    assert binding['digest'] != baseline['digest']
    assert binding['releases'][CC]['release']
    new = submit([current_obs])
    assert new['passed'], new
    check = store.read(task_id, new['obs_id'])['values']
    assert check['binding'] == binding['digest']
    assert check['verifier']['call'] != old_call
    assert next(n for n in close(new['obs_id'])['nodes'] if n['node_id'] == node_id)['state'] == 'done'
    assert store.read(task_id, binding_id) == old_binding
    assert store.read(task_id, old['obs_id']) == old_observation
    assert archive.read_bytes() == old_receipt


@pytest.mark.parametrize('source_check', ['signoff'], indirect=True)
def test_slow_archive_is_read_once_for_large_inspection_and_repeated_refs(source_check, monkeypatch):
    store, task_id, node_id, checkout, _, _, submit = source_check
    # Ignored Git working files still appear in the CC workspace snapshot.
    (checkout / '.git' / 'info' / 'exclude').write_text('snapshot/\n')
    extra = checkout / 'snapshot'
    for level in range(9):
        extra /= f'{level}-{("directory-" * 16)}'
    extra.mkdir(parents=True)
    for index in range(3500):
        (extra / f'{index:04d}-{("data-" * 20)}').touch()
    obs_id = inspect_source(store, task_id, node_id, checkout, monkeypatch)
    call_id = store.read(task_id, obs_id)['host_run']['call_id']
    receipt = store.home / 'ccstore' / 'attempts' / call_id / 'receipt.json'
    assert receipt.stat().st_size > 4 << 20
    read = Host.archived_call
    reads = []

    def slow_read(*args, **kwargs):
        reads.append(args[1])
        time.sleep(0.05)
        return read(*args, **kwargs)

    monkeypatch.setattr(Host, 'archived_call', slow_read)
    reviewer = RoleReviewer()
    result = submit([obs_id] * 20, configured=reviewer)
    assert result['passed'], result
    assert reads == [call_id]
    assert len(reviewer.packets) == 1
    assert len(node_check.checks_for(store, task_id, node_id, 'engine_map')) == 1
