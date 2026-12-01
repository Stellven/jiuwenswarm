"""Offline checks of dispatch pins, verifier evidence and operator authority."""
import hashlib
import json
import shutil

import pytest

from jiuwenswarm.ccv2.ccv2 import Host
from jiuwenswarm.factory.scheduler_brief import ccs_root
from jiuwenswarm.factory import final_binding, node_check, node_contract, scheduler, wiring_fixture
from test_node_check import PASS, Reviewer, setup
from test_node_check_binding import ccs, checkout, prelim
from test_node_contracts import tiny_nodes
from test_node_finalize import good_final


@pytest.fixture
def dispatched(prelim, ccs):
    store, checks, checkout = prelim
    scheduler.finalize(store, 'pf', 'integrate', good_final(), 'tolerance 2')
    binding = final_binding.freeze_binding(store, 'pf', 'integrate', ccs_roots=checks.ccs_roots)
    (checkout / 'a.c').write_text('int a = 1;\n')
    return checks, checkout, ccs / 'thing', binding['releases']['test.build_thing']['release']


def test_check_uses_the_dispatch_folder_when_another_root_shadows_it(dispatched, tmp_path):
    checks, checkout, folder, pinned = dispatched
    shadow = tmp_path / 'shadow' / 'thing'
    shutil.copytree(folder, shadow)
    (shadow / 'METHOD.md').write_text('A different method.')
    checks.ccs_roots = [shadow.parent]
    result = checks.start('pf', 'integrate', checkout=checkout, background=False)
    assert result['passed'] and result['verifier']['release'] == pinned
    assert 'Keep the feature off by default' in checks.reviewer.prompts[0]


@pytest.mark.parametrize('when', ['before_check', 'during_prepare'])
def test_drift_reports_both_digests(dispatched, monkeypatch, when):
    checks, checkout, folder, pinned = dispatched

    def drift():
        (folder / 'run.py').write_text('# changed after dispatch\n')

    if when == 'before_check':
        drift()
        with pytest.raises(node_check.CheckError) as exc:
            checks.start('pf', 'integrate', checkout=checkout, background=False)
        message = str(exc.value)
    else:
        prepare = checks._prepare_verifier

        def change_after_prepare(entry, releases):
            verifier = prepare(entry, releases)
            drift()
            return verifier

        monkeypatch.setattr(checks, '_prepare_verifier', change_after_prepare)
        result = checks.start('pf', 'integrate', checkout=checkout, background=False)
        assert result['outcome'] == 'error'
        message = result['reason']
    assert 'test.build_thing' in message and pinned in message and final_binding.release_digest(folder) in message


def test_unreadable_sealed_release_names_the_pin(dispatched):
    checks, checkout, folder, pinned = dispatched
    host = Host(checks.store.home / 'ccstore')
    assert host.prepare(folder) == pinned
    _, bundle = host.release(pinned)
    (bundle / 'run.py').write_text('# corrupt sealed implementation\n')
    with pytest.raises(node_check.CheckError) as exc:
        checks.start('pf', 'integrate', checkout=checkout, background=False)
    assert 'test.build_thing' in str(exc.value) and pinned in str(exc.value) and 'found' in str(exc.value)


def test_malformed_declaration_has_no_release_digest(tmp_path):
    (tmp_path / 'cc.yaml').write_text('cc: [\n')
    with pytest.raises(ValueError, match='cc.yaml'):
        final_binding.release_digest(tmp_path)


def test_capsule_contract_verifier_needs_a_stage():
    document = tiny_nodes()
    del document['nodes'][0]['verifiers'][0]['stage']
    assert any('integrate/verifiers/change' in p and 'stage' in p for p in node_contract.problems(document))


def receipt(*rows):
    return dict(state='succeeded', outputs=dict(done=True, checks=[
        dict(name='compile', stage='compile', status='pass'), *rows]))


@pytest.mark.parametrize('status', ['skipped', 'inconclusive'])
def test_rows_not_run_are_named_and_do_not_reach_a_stage(status):
    row = dict(name='optional_probe', status=status, stage='compile')
    passed, reached, reason = node_check.assess(receipt(row), 'compile')
    assert passed and reached == 'compile' and f'optional_probe ({status})' in reason
    only = dict(state='succeeded', outputs=dict(done=True, checks=[row]))  # nothing passed: the stage is not reached
    assert not node_check.assess(only, 'compile')[0]


@pytest.mark.parametrize('detail', ['g++ unavailable', 'g++ is unavailable', 'g++ unavailable.', 'cmake not found'])
def test_capsule_missing_tool_details_are_infrastructure_errors(detail):
    row = dict(name='syntax', stage='compile', status='skipped', detail=detail)
    with pytest.raises(node_check.ExecutionError, match='cmake' if 'cmake' in detail else r'g\+\+'):
        node_check.assess(receipt(row), 'fixture')


@pytest.mark.parametrize('state', ['succeeded', 'blocked'])
def test_unavailable_ccv2_checker_is_an_infrastructure_error(state):
    result = dict(receipt(), state=state, assessment={'checks': [{'id': 'tools.lint', 'verdict': 'UNAVAILABLE'}]})
    with pytest.raises(node_check.ExecutionError, match='tools.lint'):
        node_check.assess(result, 'compile')


def test_missing_tool_can_be_retried_on_the_same_work(setup, tmp_path):
    store, root, checkout = setup
    available = tmp_path / 'installed'
    (root / 'thing' / 'run.py').write_text(
        'import json, pathlib, sys\njson.load(sys.stdin)\n'
        'checks = [dict(name="syntax", status="pass", stage="native CC execution")]\n'
        f'if not pathlib.Path({str(available)!r}).exists():\n'
        '    checks.append(dict(name="link", stage="compile", status="skipped", missing_tool="ld.lld"))\n'
        'print(json.dumps(dict(outcome="ok", outputs=dict(done=True, checks=checks))))\n')
    checks = node_check.NodeChecks(store, reviewer=Reviewer(PASS), ccs_roots=[root])
    (checkout / 'a.c').write_text('int a = 2;\n')
    result = checks.start('t', 'integrate', checkout=checkout, background=False)
    assert result['outcome'] == 'error' and not result['passed'] and 'ld.lld' in result['reason']
    assert not checks.reviewer.prompts
    available.touch()
    retried = checks.start('t', 'integrate', checkout=checkout, background=False)
    assert retried['passed'] and not retried.get('cached')


def test_unapproved_host_scoped_verifier_never_runs_normally(setup, monkeypatch):
    store, root, checkout = setup
    checks = node_check.NodeChecks(store, reviewer=Reviewer(PASS), ccs_roots=[root])
    monkeypatch.setitem(node_check.HOST_SCOPED_VERIFIERS, 'test.build_thing', wiring_fixture.__name__)
    monkeypatch.setattr(checks, '_call_verifier', lambda *args: pytest.fail('unapproved ordinary call'))
    (checkout / 'a.c').write_text('int a = 3;\n')
    result = checks.start('t', 'integrate', checkout=checkout, background=False)
    assert result['outcome'] == 'error' and not result['passed']
    assert wiring_fixture.POLICY_FILE in result['reason'] and 'test.build_thing' in result['reason']


def test_queued_check_refuses_changed_capsule_before_calling(dispatched, monkeypatch):
    checks, checkout, folder, pinned = dispatched
    monkeypatch.setattr(node_check, '_spawn', lambda *args, **kwargs: None)
    queued = checks.start('pf', 'integrate', checkout=checkout)
    (folder / 'run.py').write_text('# replaced while the worker was queued\n')
    monkeypatch.setattr(checks, '_call_verifier', lambda *args: pytest.fail('dispatch binding changed'))
    result = checks.work(checks.store.home / 'node-checks' / queued['check_id'])
    assert result['outcome'] == 'error' and not result['passed']
    assert pinned in result['reason'] and final_binding.release_digest(folder) in result['reason']


def test_a_cached_verdict_cannot_bypass_operator_approval(setup, monkeypatch):
    store, root, checkout = setup
    checks = node_check.NodeChecks(store, reviewer=Reviewer(PASS), ccs_roots=[root])
    monkeypatch.setitem(node_check.HOST_SCOPED_VERIFIERS, 'test.build_thing', wiring_fixture.__name__)
    monkeypatch.setattr(wiring_fixture, 'CC', 'test.build_thing')
    monkeypatch.setattr(wiring_fixture, 'STAGE', 'native CC execution')
    monkeypatch.setattr(wiring_fixture, 'submit', lambda store, request, work: checks._call_verifier(request, work))
    files = {}
    for name in wiring_fixture.FILES:
        path = root.parent / name
        path.write_bytes(name.encode())
        files[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    approval = store.home / wiring_fixture.POLICY_FILE
    approval.write_text(json.dumps(dict(task_id='t', node_id='integrate', loads=wiring_fixture.LOADS, files=files)))
    approval.chmod(0o600)
    (checkout / 'a.c').write_text('int a = 1;\n')
    assert checks.start('t', 'integrate', checkout=checkout, background=False)['passed']
    assert checks.start('t', 'integrate', checkout=checkout, background=False)['cached']
    approval.unlink()
    result = checks.start('t', 'integrate', checkout=checkout, background=False)
    assert result['outcome'] == 'error' and wiring_fixture.POLICY_FILE in result['reason']


def test_missing_verifier_prevents_dispatch_until_it_is_available(prelim):
    store, checks, checkout = prelim
    scheduler.finalize(store, 'pf', 'integrate', good_final(), 'tolerance 2')
    with pytest.raises(ValueError, match='No capsule test.build_thing'):
        final_binding.freeze_binding(store, 'pf', 'integrate')
    assert final_binding.frozen_binding(store, 'pf', 'integrate') is None
    binding = final_binding.freeze_binding(store, 'pf', 'integrate', ccs_roots=checks.ccs_roots)
    (checkout / 'a.c').write_text('int a = 1;\n')
    result = checks.start('pf', 'integrate', checkout=checkout, background=False)
    assert result['passed'] and result['verifier']['release'] == binding['releases']['test.build_thing']['release']


def test_evidence_verifier_uses_its_frozen_release(store, tmp_path, ccs):
    from jiuwenswarm.factory.node_finalize import draft_final
    from test_node_check_binding import new_task

    document = tiny_nodes()
    node = document['nodes'][0]
    node['stage'] = 'preliminary'
    node['outputs'][0]['kind'] = 'evidence'
    node['verifiers'][0]['verifier'] = 'test.pack_thing.verify'
    new_task(store, tmp_path, 'ev', document)
    final = draft_final(node)
    final['work']['bound_ccs'] = ['factory.evidence']
    final['outputs'][0]['criteria'].append('Check the cited pack.')
    admission = scheduler.finalize(store, 'ev', 'integrate', final, 'check the pack')
    assert admission['admitted'], admission['problems']
    binding = final_binding.freeze_binding(store, 'ev', 'integrate', ccs_roots=[ccs, ccs_root()])
    pack = tmp_path / 'pack'
    pack.write_bytes(b'candidate pack')
    evidence = store.append_observation('ev', dict(kind='measurement', values=dict(node_id='integrate', pack=str(pack))))
    checks = node_check.NodeChecks(store, reviewer=Reviewer(PASS), ccs_roots=[tmp_path / 'empty'])
    result = checks.start('ev', 'integrate', refs={'evidence_ids': [evidence['obs_id']]},
                          verifier_inputs={'pack': str(pack)}, background=False)
    assert result['passed'] and result['verifier']['release'] == binding['releases']['test.pack_thing']['release']


def test_closure_refuses_an_existing_pass_for_another_release(dispatched):
    from test_node_check_binding import update

    checks, checkout, _, pinned = dispatched
    passed = checks.start('pf', 'integrate', checkout=checkout, background=False)
    [row] = node_check.checks_for(checks.store, 'pf', 'integrate')
    # A host observation as written when a verifier could be sealed from a shadowing root.
    other = 'a' * 64
    values = {k: v for k, v in row.items() if k not in ('obs_id', 'source_artifacts')}
    values['verifier'] = dict(row['verifier'], release=other)
    old = checks.store.append_observation('pf', dict(kind='node_check', values=values,
                                                     source_artifacts=row['source_artifacts']))
    assert passed['passed']
    with pytest.raises(ValueError) as exc:
        update(checks.store, 'pf', node_id='integrate', state='done', evidence_ids=[old['obs_id']])
    assert 'test.build_thing' in str(exc.value) and pinned in str(exc.value) and other in str(exc.value)


def test_an_ambiguous_nothing_to_compile_message_is_not_a_missing_tool():
    row = dict(name='syntax', stage='compile', status='skipped', detail='No C++ units in scope or g++ unavailable.')
    passed, _, reason = node_check.assess(receipt(row), 'compile')
    assert passed and 'syntax (skipped)' in reason
