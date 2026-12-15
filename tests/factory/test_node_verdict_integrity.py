"""Node-check regressions using real task records, sealed verifiers and local CPU fixtures."""

import json
import shutil
from pathlib import Path

import pytest

from jiuwenswarm.factory import (
    contract,
    contract_v2,
    node_check,
    node_contract,
    parallel,
    run_record,
    scheduler,
    taskgraph,
)
from test_multi_verifier import FIRST, SECOND, pair, run, verify_node
from test_node_check import git, PASS, Reviewer
from test_node_check_binding import ccs, checkout, new_task, update, node_of
from test_node_contracts import tiny_nodes
from test_node_kit_fixtures import RoleReviewer, check_diff, judge_candidate
from test_muse_node_verifiers import call, CCS


def test_export_after_integration(pair, store):
    checks, repo = pair
    task = store.get_task('pair')
    doc = contract.load_for_task(task, task['contract_id'])
    run_record.retain_contract(store, task, doc, contract_v2.file_sha256(doc.path))
    ids = [run(checks, repo, v)['obs_id'] for v in (FIRST, SECOND)]
    verdict = verify_node(checks, repo)
    update(store, 'pair', node_id='integrate', state='done', evidence_ids=[*ids, verdict['obs_id']])
    ids = [row['obs_id'] for row in verdict['measurements']]
    done = parallel.integrate(store, 'pair', repo, git(repo, 'rev-parse', 'HEAD'))
    assert done['failed'] is None and done['applied'][0]['check'] == ids[0]
    assert run_record.run_record(store, 'pair')['integration']['applied'][0]['check'] == ids[0]
    for index in range(len(ids)):
        entry = dict(done['applied'][0], check='absent')
        scheduler.host_record(
            store,
            'pair',
            parallel.INTEGRATION_KIND,
            dict(done, applied=[entry]),
            by='test',
            module=__name__,
            limitations='corrupt integration fixture',
        )
        with pytest.raises(ValueError, match='absent'):
            run_record.run_record(store, 'pair')


def test_partial_optional_output(store, tmp_path, ccs, checkout):
    doc = tiny_nodes()
    doc['nodes'][0]['outputs'][0]['required'] = False
    doc['nodes'][0]['ccs'].append(dict(cc='test.checkout_only', outputs=['change'], checker={'tools': [{'tool':SECOND, 'outputs': ['change']}]}))
    new_task(store, tmp_path, 'pair', doc)
    (checkout / 'a.c').write_text('int a = 1;\n')
    checks = node_check.NodeChecks(store, reviewer=RoleReviewer(), ccs_roots=[ccs])
    only = run(checks, checkout, FIRST)
    assert only['passed']
    with pytest.raises(ValueError, match='test.checkout_only'):
        update(store, 'pair', node_id='integrate', state='done', evidence_ids=[only['obs_id']])
    with pytest.raises(node_check.CheckError):
        node_check.accepted_output(store, 'pair', node_of(store, 'pair', 'integrate'), 'change')
    result = parallel.integrate(store, 'pair', checkout, git(checkout, 'rev-parse', 'HEAD'))
    facts = scheduler.accepted_checks(store, 'pair', 'integrate')
    assert result is None and facts == {}


def test_superseded_citation(pair, store):
    checks, repo = pair
    old = run(checks, repo, FIRST)
    (repo / 'a.c').write_text('int newer;\n')
    ids = [run(checks, repo, v)['obs_id'] for v in (FIRST, SECOND)]
    verdict = verify_node(checks, repo)
    update(store, 'pair', node_id='integrate', state='done', evidence_ids=[old['obs_id'], *ids, verdict['obs_id']])
    accepted = node_check.accepted_output(store, 'pair', node_of(store, 'pair', 'integrate'), 'change')
    assert set(accepted['cc_signoffs'].values()) == set(ids)
    assert accepted['node_verdict'] == verdict['obs_id']
    plan, _ = parallel.merge_plan(store, 'pair', 'build', git(repo, 'rev-parse', 'HEAD'))
    assert plan[0]['check'] == accepted['obs_id']


@pytest.mark.parametrize('same_subject', [False, True])
def test_split_artifact(store, tmp_path, ccs, same_subject):
    caps = ['test.pack_thing.verify', 'test.pack_end.verify']
    shutil.copytree(ccs / 'pack', ccs / 'end')
    p = ccs / 'end/cc.yaml'
    p.write_text(p.read_text().replace('test.pack_thing', 'test.pack_end'))
    for cc, expr in [('pack', 'payload.startswith("A")'), ('end', 'payload.endswith("Z")')]:
        script = f"""import json
import sys
from pathlib import Path

inputs = json.load(sys.stdin)["inputs"]
payload = Path(inputs["pack"]).read_text()
good = {expr}
row = dict(name="pack", status="pass" if good else "fail", stage="fixture", detail=payload)
print(json.dumps(dict(outcome="ok", outputs=dict(done=good, checks=[row]))))
"""
        (ccs / cc / 'run.py').write_text(script)
    # This verifier also reads a reference input. The sealed declaration owns the port roles.
    p.write_text(
        p.read_text()
        .replace('    does:', '    guarantees: [candidate_input:pack]\n    does:')
        .replace('      pack: text', '      pack: text\n      reference: text')
    )
    doc = tiny_nodes()
    n = doc['nodes'][0]
    n['outputs'] = [dict(name='change', kind='evidence', criteria=['The one pack starts with A and ends with Z.'])]
    n['ccs'] = [dict(cc=v.rpartition('.')[0], outputs=['change'], checker={'tools': [{'tool':v, 'stage':'fixture', 'outputs': ['change']}]}) for v in caps]
    new_task(store, tmp_path, 'pair', doc)
    a, b = tmp_path / 'previous', tmp_path / 'candidate'
    a.write_text('AbZ' if same_subject else 'Abc')
    b.write_text('AbZ' if same_subject else 'xyZ')
    o = store.append_observation(
        'pair', dict(kind='pack_paths', values=dict(node_id='integrate', candidate=str(b), previous=str(a)))
    )
    checks = node_check.NodeChecks(store, reviewer=RoleReviewer(), ccs_roots=[ccs])
    verdicts = [
        checks.start(
            'pair',
            'integrate',
            output='cc:' + cap.rpartition('.')[0], step_claim='checked pack',
            candidates={'change': {'refs':{'evidence_ids':[o['obs_id']]}, 'verifier_inputs':ports}},
            background=False,
        )
        for cap, ports in zip(caps, [{'pack': str(a)}, {'pack': str(b), 'reference': str(a)}], strict=True)
    ]
    assert all(v['passed'] for v in verdicts), verdicts
    change = dict(node_id='integrate', state='done', evidence_ids=[v['obs_id'] for v in verdicts])
    verdict = checks.start('pair', 'integrate', 'node', candidates={'change':{'refs':{'evidence_ids':[o['obs_id']]}}}, background=False)
    change['evidence_ids'].append(verdict['obs_id'])
    if same_subject:
        assert verdict['passed'], verdict['reason']
        update(store, 'pair', **change)
    else:
        with pytest.raises(ValueError, match='different candidates'):
            update(store, 'pair', **change)


def test_a_part_failure_is_visible_without_a_revisable_node_verdict(pair, store):
    checks, repo = pair
    (repo / 'a.c').write_text('int BAD;')
    failed = run(checks, repo, FIRST)
    node = node_of(store, 'pair', 'integrate')
    assert node_check.part_failures(store, 'pair', node)[0]['obs_id'] == failed['obs_id']
    assert node_check.node_verdict(store, 'pair', node) is None


def test_checkpoint_with_review(store, tmp_path, ccs):
    doc = tiny_nodes()
    n = doc['nodes'][0]
    n['outputs'] = [dict(name='change', kind='evidence')]
    n['ccs'] = [dict(cc='test.pack_thing', outputs=['change'], checker={'tools': [
        dict(tool='test.pack_thing.verify', seal='trace', outputs=['change'])]})]
    n['verifier'] = {'review':True}
    folder = ccs / 'pack'
    y = folder / 'cc.yaml'
    y.write_text(y.read_text().replace('      done: json', '      trace: json\n      done: json'))
    s = folder / 'run.py'
    s.write_text(
        s.read_text().replace('done=bool(size)', 'trace=dict(eligibility="eligible",may_build=True),done=bool(size)')
    )
    checkpoint = dict(node_id='integrate', output='change', protected_nodes=['build'])
    new_task(store, tmp_path, 'pair', doc, dict(dispatch_checkpoint=checkpoint))
    pack = tmp_path / 'packfile'
    pack.write_text('abc')
    obs = store.append_observation('pair', dict(kind='sample', values=dict(pack=str(pack), node_id='integrate')))
    refs = dict(evidence_ids=[obs['obs_id']])
    checks = node_check.NodeChecks(store, ccs_roots=[ccs], reviewer=RoleReviewer())
    ids, verdict = judge_candidate(checks, 'pair', 'integrate', {
        'change': {'refs':refs, 'verifier_inputs':{'pack':str(pack)}}})
    update(store, 'pair', node_id='integrate', state='done', evidence_ids=ids)
    taskgraph.dispatch_precondition(store, 'pair', 'build')


@pytest.mark.parametrize('settings', [dict(stage='compile'), dict(inputs=dict(tolerance=2))])
def test_status_after_strengthening(pair, store, settings):
    checks, repo = pair
    for cap in (FIRST, SECOND):
        assert run(checks, repo, cap)['passed']
    path = Path(store.get_task('pair')['contract_id'])
    doc = json.loads(path.read_text())
    doc['extensions']['factory.node-contracts']['nodes'][0]['ccs'][1]['checker']['tools'][0].update(settings)
    path.write_text(json.dumps(doc))
    taskgraph.operator_revise(store, 'pair', 'strengthen verifier settings')
    status = checks.status('pair', 'integrate')
    assert status['signoffs'] == {} and status['node_verdict'] is None


def test_real_retry_task_context(store, tmp_path, ccs, checkout, monkeypatch):
    import shlex
    import sys
    import time
    from jiuwenswarm.factory import scheduler_actions
    from jiuwenswarm.factory.node_finalize import draft_final
    from jiuwenswarm.factory import scheduler_brief

    task = 'context'
    doc = tiny_nodes()
    n, build, deliver = doc['nodes']
    n['stage'] = 'preliminary'
    build['ccs'][0]['cc'] = 'factory.builder'
    deliver['ccs'][0]['cc'] = 'factory.lab_manager'
    commit = git(checkout, 'rev-parse', 'HEAD')
    n['outputs'] = [dict(name='change', kind='evidence')]
    n['ccs'] = [dict(cc='factory.engine_inspector', outputs=['change'],
                     checker={'tools': [{'tool':'factory.engine_inspector.verify_source','inputs':{'expected_commit':commit}, 'outputs': ['change']}]})]
    ws = store.home / 'agent-workspace'
    ws.mkdir()
    shutil.copytree(checkout, ws / 'src')
    from test_node_contracts import write_contract

    store.create_task(
        dict(task_id=task, objective='inspect', source=dict(subpath='src'), contract_id=write_contract(tmp_path, doc))
    )
    taskgraph.seed_plan(store, store.get_task(task))
    final = draft_final(n)
    monkeypatch.setattr(scheduler_brief, 'ccs_root', lambda: CCS)
    proposal = scheduler.finalize(store, task, 'integrate', final, 'verify source')
    assert proposal['admitted'], proposal
    obs = store.append_observation(task, dict(kind='source', values=dict(node_id='integrate', commit=commit)))
    reviewer = 'import json; print(json.dumps(dict(verdict="pass", rules=[dict(rule="source", status="pass", evidence="checkout")], findings=[])))'
    monkeypatch.setenv('FACTORY_REVIEW_CMD', shlex.join([sys.executable, '-c', reviewer]))
    checks = node_check.NodeChecks(store, ccs_roots=[CCS, ccs])
    monkeypatch.setenv('FACTORY_HOME', str(store.home))
    monkeypatch.setenv('FACTORY_TASK_ID', task)
    with monkeypatch.context() as patch:
        patch.setenv('FACTORY_DOCKER', shlex.join([sys.executable, '-c', 'import time; time.sleep(10)']))
        e = checks.start(
            task,
            'integrate',
            output='cc:factory.engine_inspector', step_claim='verified checkout',
            candidates={'change':{'refs':{'evidence_ids':[obs['obs_id']]}, 'verifier_inputs':{'commit':commit}}},
            background=False,
        )
        assert e['outcome'] == 'error'
        verifier = e['measurements'][0]['verifier']
        assert verifier['call_reason'] == 'TIMEOUT' and verifier['checks'] == []
        assert not node_check.part_failures(store, task, node_of(store, task, 'integrate'))
    monkeypatch.delenv('FACTORY_TASK_ID')
    assert scheduler_actions.retry_check_errors(store, task)[0] == {'integrate'}
    for _ in range(200):
        history = node_check.checks_for(store, task, 'integrate', 'cc:factory.engine_inspector')
        if history[-1].get('request_seq') == 2 and history[-1]['state'] == 'finished':
            break
        time.sleep(0.05)
    assert history[-1]['passed'], history[-1]['reason']


def test_overreported_runtime_stage():
    fix = CCS / 'prefill_batch_sizing/tests/fixtures'
    rows = json.loads((fix / 'rows.json').read_text())
    plan = call(
        'prefill_batch_sizing',
        'plan',
        baseline_log=str(fix / 'B.server.log'),
        device_budget_mib=110000,
        prompt_tokens=[511, 2047],
    )['plan']
    log = '\n'.join(
        line for line in (fix / 'Bub.server.log').read_text().splitlines() if 'CUDA0 model buffer' not in line
    )
    output = call(
        'prefill_batch_sizing',
        'verify',
        plan=plan,
        server_log=log,
        device_budget_mib=110000,
        baseline_rows=rows['baseline'],
        candidate_rows=rows['candidate'],
    )
    assert not output['done'] and output['stage_reached'] == 'native CC execution'
    _, reported, _ = node_check.assess(dict(state='succeeded', outputs=output), None)
    assert reported == output['stage_reached']


def test_nullable_legacy_entry(store, tmp_path, ccs):
    entry = dict(name='result', kind='evidence', verifier=None)
    doc = tiny_nodes()
    from test_node_contracts import write_contract

    task = store.create_task(dict(task_id='old', objective='inspect', contract_id=write_contract(tmp_path, doc)))
    d = contract.load_for_task(task, task['contract_id'])
    run_record.retain_contract(store, task, d, contract_v2.file_sha256(d.path))
    taskgraph.seed_plan(store, task)
    store.advance_decision('old', 0, dict(hypothesis='inspect'))
    taskgraph.plan_patch(
        store,
        'old',
        dict(add=[dict(node_id='extra', kind='inspect', title='inspect', check=dict(outputs=[entry]))]),
        1,
        1,
    )
    r = node_check.NodeChecks(store).start('old', 'extra', refs=dict(evidence_ids=['old']), background=False)
    assert r['passed']
    update(store, 'old', node_id='extra', state='done', evidence_ids=[r['obs_id']])
    run_record.run_record(store, 'old')


@pytest.mark.parametrize('status', ['error', 'unknown', None])
def test_stageless_execution_error(status):
    receipt = dict(
        state='succeeded',
        outputs=dict(done=True, checks=[dict(name='parse', status=status, detail='parser crashed')]),
    )
    with pytest.raises(node_check.ExecutionError, match='parse.*parser crashed'):
        node_check.assess(receipt, None)


@pytest.mark.parametrize('kind', ['diff', 'evidence'])
def test_release_selftest_has_no_candidate_input(kind, ccs):
    doc = tiny_nodes()
    node = doc['nodes'][0]
    node['outputs'][0]['kind'] = kind
    import yaml
    declaration = ccs / 'thing/cc.yaml'
    spec = yaml.safe_load(declaration.read_text())
    spec['capabilities']['verify']['takes'] = {}
    declaration.write_text(yaml.safe_dump(spec))
    node['ccs'][0]['checker'] = {'tools': [{'tool':FIRST, 'outputs': ['change']}]}
    assert any('candidate-bound input' in message for message in node_contract.problems(doc))


@pytest.mark.parametrize(
    'folder, capability',
    [
        ('checkpoint_reader', 'verify'),
        ('expert_weight_cache', 'verify'),
        ('expert_fill', 'verify'),
        ('engine_inspector', 'verify_source'),
        ('muse_nvfp4_reader', 'inspect_scale_layout'),
    ],
)
def test_retired_sealed_verifier(store, tmp_path, folder, capability):
    import subprocess
    import tarfile
    import io
    import yaml
    from jiuwenswarm.ccv2.ccv2 import Host

    migrations = [
        row
        for path in CCS.glob('*migration.json')
        for row in json.loads(path.read_bytes())['releases']
    ]
    row = next(r for r in migrations if r['path'] == folder + '/cc.yaml' and 'retired_reason' in r)
    path = (CCS / folder).relative_to(CCS.parents[2])
    archive = subprocess.check_output(['git', 'archive', row['from_commit'], str(path)])
    with tarfile.open(fileobj=io.BytesIO(archive)) as source:
        source.extractall(tmp_path, filter='data')
    old = tmp_path / path
    cc = yaml.safe_load((old / 'cc.yaml').read_bytes())['id']
    pin = Host(store.home / 'ccstore').prepare(old)
    assert pin == row['from_release']
    with pytest.raises(node_check.CheckError, match=row['to_release']):
        node_check.NodeChecks(store)._prepare_verifier(
            dict(name='change', kind='diff', verifier=f'{cc}.{capability}'), {cc: {'release': pin}}
        )


@pytest.mark.parametrize('subject', ['checkout', 'observed_checkout', 'index'])
def test_live_source_pin(store, checkout, monkeypatch, subject):
    from jiuwenswarm.factory.ccs.muse_nvfp4_reader.tests import muse_pack_fixture

    store.create_task(dict(task_id='live', objective='verify pins', source=dict(subpath='src')))
    monkeypatch.setenv('FACTORY_HOME', str(store.home))
    monkeypatch.setenv('FACTORY_TASK_ID', 'live')
    if subject in ('checkout', 'observed_checkout'):
        root = store.home / 'agent-workspace/src'
        shutil.copytree(checkout, root)
        commit = git(root, 'rev-parse', 'HEAD')
        entry = dict(verifier='factory.engine_inspector.verify_source', inputs=dict(expected_commit=commit))
        inputs = {'commit' if subject == 'checkout' else 'observed_commit': commit}
        changed = root / 'a.c'
    else:
        index = muse_pack_fixture.make_checkpoint(store.home / 'checkpoint')
        changed = next(index.parent.glob('*.safetensors'))
        entry = dict(verifier='weights.build_muse_nvfp4_reader.inspect_scale_layout')
        inputs = dict(index=str(index))
    entry.update(name='pins', kind='evidence', stage='native CC execution')
    store.advance_decision('live', 0, dict(hypothesis='inspect'))
    taskgraph.plan_patch(
        store, 'live', dict(add=[dict(node_id='pin', kind='inspect', title='pin', check=dict(outputs=[entry]))]), 0, 1
    )
    obs = store.append_observation('live', dict(values=inputs))
    checks = node_check.NodeChecks(store)
    args = dict(refs=dict(evidence_ids=[obs['obs_id']]), verifier_inputs=inputs, background=False)
    passed = checks.start('live', 'pin', **args)
    assert passed['passed'], passed
    contents = changed.read_bytes()
    changed.unlink()
    with pytest.raises(ValueError, match='cannot be done'):
        update(store, 'live', node_id='pin', state='done', evidence_ids=[passed['obs_id']])
    failed = checks.start('live', 'pin', **args)
    assert not failed['passed'] and not failed.get('cached')
    changed.write_bytes(contents)
    again = checks.start('live', 'pin', **args)
    assert again['passed'] and not again.get('cached'), again
    update(store, 'live', node_id='pin', state='done', evidence_ids=[again['obs_id']])


def test_foreign_checkout(store, checkout, monkeypatch):
    store.create_task(dict(task_id='missing', objective='inspect', source=dict(subpath='absent')))
    store.create_task(dict(task_id='other', objective='inspect', source=dict(subpath='other-tree')))
    root = store.home / 'agent-workspace/other-tree'
    shutil.copytree(checkout, root)
    commit = git(root, 'rev-parse', 'HEAD')
    store.advance_decision('missing', 0, dict(hypothesis='inspect'))
    entry = dict(
        name='pins',
        kind='evidence',
        verifier='factory.engine_inspector.verify_source',
        stage='native CC execution',
        inputs=dict(expected_commit=commit),
    )
    taskgraph.plan_patch(
        store,
        'missing',
        dict(add=[dict(node_id='pin', kind='inspect', title='pin', check=dict(outputs=[entry]))]),
        0,
        1,
    )
    obs = store.append_observation('missing', dict(values=dict(commit=commit)))
    monkeypatch.setenv('FACTORY_HOME', str(store.home))
    monkeypatch.setenv('FACTORY_TASK_ID', 'other')
    result = node_check.NodeChecks(store).start(
        'missing',
        'pin',
        refs=dict(evidence_ids=[obs['obs_id']]),
        verifier_inputs=dict(commit=commit),
        background=False,
    )
    assert result['outcome'] == 'fail', result
    assert result['verifier']['checks'][0]['detail'] == 'source must remain in workspace'


def test_stageless_error_receipt_cannot_close_node(store, tmp_path, ccs, checkout):
    doc = tiny_nodes()
    doc['nodes'][0]['ccs'][0]['checker'] = {'tools': [{'tool':FIRST, 'outputs': ['change']}]}
    new_task(store, tmp_path, 'row', doc)
    (checkout / 'a.c').write_text('int parsed;\n')
    row = dict(name='parse', status='error', detail='parser crashed')
    receipt = dict(outcome='ok', outputs=dict(done=True, checks=[row]))
    (ccs / 'thing/run.py').write_text(f'print({json.dumps(receipt)!r})\n')
    verdict = check_diff(node_check.NodeChecks(store, ccs_roots=[ccs], reviewer=RoleReviewer()), 'row', checkout)
    assert verdict['outcome'] == 'error'
    with pytest.raises(ValueError, match='parser crashed'):
        update(store, 'row', node_id='integrate', state='done', evidence_ids=[verdict['obs_id']])
def test_two_checker_tools_inspect_distinct_ports_of_one_signed_candidate(store, tmp_path, ccs):
    import copy
    import yaml
    from test_node_kit_fixtures import classify_capsule

    folder = ccs / 'pack'
    manifest = folder / 'cc.yaml'
    declaration = yaml.safe_load(manifest.read_text())
    second = copy.deepcopy(declaration['capabilities']['verify'])
    second['takes'] = {'manifest': 'text'}
    declaration['capabilities']['verify_manifest'] = second
    manifest.write_text(yaml.safe_dump(declaration, sort_keys=False))
    classify_capsule(folder)
    script = folder / 'run.py'
    script.write_text(script.read_text().replace('json.load(sys.stdin)["inputs"]["pack"]',
                                                 'next(iter(json.load(sys.stdin)["inputs"].values()))'))
    cc, name = 'test.pack_thing', 'change'
    doc = tiny_nodes()
    entry = doc['nodes'][0]
    entry['outputs'] = [dict(name=name, kind='evidence', criteria=['Verify both files.'])]
    entry['ccs'] = [dict(cc=cc, outputs=[name], checker=dict(tools=[
        dict(tool=cc + '.' + cap, outputs=[name]) for cap in ('verify', 'verify_manifest')]))]
    new_task(store, tmp_path, 'pair', doc)
    ports = {}
    for key in ('pack', 'manifest'):
        path = tmp_path / key
        path.write_text(key)
        ports[key] = str(path)
    def candidate():
        row = store.append_observation('pair', dict(values=dict(node_id='integrate', **ports)))
        return {name: dict(refs={'evidence_ids': [row['obs_id']]}, verifier_inputs=ports)}
    checks = node_check.NodeChecks(store, reviewer=RoleReviewer(), ccs_roots=[ccs])
    product = candidate()
    signoff = checks.start('pair', 'integrate', 'cc:' + cc, candidates=product, step_claim='Measured both files',
                           background=False)
    assert signoff['passed'], signoff
    assert len({m['candidate_sha256'] for m in signoff['measurements']}) == 2
    with pytest.raises(node_check.CheckError, match='for this candidate'):
        checks.start('pair', 'integrate', 'node', candidates={name: {'refs': candidate()[name]['refs']}}, background=False)
    verdict = checks.start('pair', 'integrate', 'node', candidates={name: {'refs': product[name]['refs']}}, background=False)
    assert verdict['passed'], verdict['reason']
    update(store, 'pair', node_id='integrate', state='done', evidence_ids=[signoff['obs_id'], verdict['obs_id']])
