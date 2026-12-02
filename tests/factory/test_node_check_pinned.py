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
from test_node_kit_fixtures import RoleReviewer, check_diff, complete_diff
from test_node_contracts import tiny_nodes
from test_node_finalize import good_final


@pytest.fixture
def dispatched(store, tmp_path, ccs, checkout):
    from test_node_check_binding import new_task
    new_task(store, tmp_path, 'pf', tiny_nodes())
    checks = node_check.NodeChecks(store, reviewer=RoleReviewer(), ccs_roots=[ccs])
    binding = final_binding.freeze_binding(store, 'pf', 'integrate', ccs_roots=checks.ccs_roots)
    (checkout / 'a.c').write_text('int a = 1;\n')
    return checks, checkout, ccs / 'thing', binding['releases']['test.build_thing']['release']


def test_check_uses_the_dispatch_folder_when_another_root_shadows_it(dispatched, tmp_path):
    checks, checkout, folder, pinned = dispatched
    shadow = tmp_path / 'shadow' / 'thing'
    shutil.copytree(folder, shadow)
    (shadow / 'METHOD.md').write_text('A different method.')
    checks.ccs_roots = [shadow.parent]
    result = check_diff(checks, 'pf', checkout)
    assert result['passed'] and result['release'] == pinned
    assert 'validation' in checks.reviewer.packets[0]['materials'] and 'method' not in checks.reviewer.packets[0]['materials']


@pytest.mark.parametrize('when', ['before_check', 'during_prepare'])
def test_drift_reports_both_digests(dispatched, monkeypatch, when):
    checks, checkout, folder, pinned = dispatched

    def drift():
        (folder / 'run.py').write_text('# changed after dispatch\n')

    if when == 'before_check':
        drift()
        with pytest.raises(ValueError) as exc:
            check_diff(checks, 'pf', checkout)
        message = str(exc.value)
    else:
        prepare = checks._prepare_verifier

        def change_after_prepare(entry, releases):
            verifier = prepare(entry, releases)
            drift()
            return verifier

        monkeypatch.setattr(checks, '_prepare_verifier', change_after_prepare)
        result = check_diff(checks, 'pf', checkout)
        assert result['outcome'] == 'error'
        message = result['reason']
    assert 'test.build_thing' in message and pinned in message and final_binding.release_digest(folder) in message


def test_unreadable_sealed_release_names_the_pin(dispatched):
    checks, checkout, folder, pinned = dispatched
    host = Host(checks.store.home / 'ccstore')
    assert host.prepare(folder) == pinned
    _, bundle = host.release(pinned)
    (bundle / 'run.py').write_text('# corrupt sealed implementation\n')
    with pytest.raises(ValueError) as exc:
        check_diff(checks, 'pf', checkout)
    assert 'test.build_thing' in str(exc.value) and pinned in str(exc.value) and 'release' in str(exc.value).lower()


def test_malformed_declaration_has_no_release_digest(tmp_path):
    (tmp_path / 'cc.yaml').write_text('cc: [\n')
    with pytest.raises(ValueError, match='cc.yaml'):
        final_binding.release_digest(tmp_path)


def test_capsule_contract_preserves_an_optional_verifier_stage(ccs):
    document = tiny_nodes()
    del document['nodes'][0]['ccs'][0]['checker']['tools'][0]['stage']
    assert node_contract.problems(document) == []
    node = document['nodes'][0]
    assert 'stage' not in next(node_check.tool_entries(node_contract.check_spec(node)))
    node['ccs'][0]['checker']['tools'][0]['stage'] = 'runtime acceptance'
    entry, = node_check.tool_entries(node_contract.check_spec(node))
    assert not node_check.assess(receipt(), entry['stage'])[0]  # only compile passed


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
@pytest.mark.parametrize('status', ['fail', 'skipped'])
def test_tool_names_in_detail_follow_the_row_status(detail, status):
    row = dict(name='syntax', stage='compile', status=status, detail=detail)
    passed, reached, reason = node_check.assess(receipt(row), 'compile')
    assert reached == ('compile' if status == 'skipped' else None)
    assert passed is (status == 'skipped')
    assert ('syntax (skipped)' if passed else 'checks failed: syntax') in reason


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
    queued = check_diff(checks, 'pf', checkout, background=True)
    (folder / 'run.py').write_text('# replaced while the worker was queued\n')
    monkeypatch.setattr(checks, '_call_verifier', lambda *args: pytest.fail('dispatch binding changed'))
    result = checks._decide(json.loads((checks._root() / queued['check_id'] / 'request.json').read_text()))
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


def test_missing_verifier_prevents_dispatch_until_it_is_available(store, tmp_path, ccs):
    from test_node_check_binding import new_task
    new_task(store, tmp_path, 'pf', tiny_nodes())
    with pytest.raises(ValueError, match='No capsule test.build_thing'):
        final_binding.freeze_binding(store, 'pf', 'integrate', ccs_roots=[tmp_path / 'empty'])
    assert final_binding.frozen_binding(store, 'pf', 'integrate') is None
    assert final_binding.freeze_binding(store, 'pf', 'integrate', ccs_roots=[ccs])['releases']['test.build_thing']


def test_evidence_verifier_uses_its_frozen_release(store, tmp_path, ccs):
    from jiuwenswarm.factory.node_finalize import draft_final
    from test_node_check_binding import new_task

    document = tiny_nodes()
    node = document['nodes'][0]
    node['outputs'][0]['kind'] = 'evidence'
    node['ccs'][0].update(cc='test.pack_thing', checker={'tools': [{'tool':'test.pack_thing.verify', 'outputs': ['change']}]})
    new_task(store, tmp_path, 'ev', document)
    binding = final_binding.freeze_binding(store, 'ev', 'integrate', ccs_roots=[ccs, ccs_root()])
    pack = tmp_path / 'pack'
    pack.write_bytes(b'candidate pack')
    evidence = store.append_observation('ev', dict(kind='measurement', values=dict(node_id='integrate', pack=str(pack))))
    checks = node_check.NodeChecks(store, reviewer=RoleReviewer(), ccs_roots=[ccs])
    result = checks.start('ev', 'integrate', 'cc:test.pack_thing', step_claim='pack inspected',
                          candidates={'change': {'refs': {'evidence_ids':[evidence['obs_id']]},
                                                 'verifier_inputs': {'pack':str(pack)}}}, background=False)
    assert result['passed'] and result['release'] == binding['releases']['test.pack_thing']['release']


def test_closure_refuses_an_existing_pass_for_another_release(dispatched):
    from test_node_check_binding import update

    checks, checkout, _, pinned = dispatched
    row = check_diff(checks, 'pf', checkout)
    other = 'a' * 64
    values = {k: v for k,v in row.items() if k not in ('obs_id', 'source_artifacts')}
    values['measurements'][0]['verifier']['release'] = other
    superseding = checks.store.append_observation('pf', dict(kind=node_check.KIND, values=values))
    verdict = checks.start('pf', 'integrate', 'node', candidates={'change':{'checkout':str(checkout)}}, background=False)
    ids = [superseding['obs_id'], verdict['obs_id']]
    with pytest.raises(ValueError) as exc:
        update(checks.store, 'pf', node_id='integrate', state='done', evidence_ids=ids)
    assert 'test.build_thing' in str(exc.value) and pinned in str(exc.value) and other in str(exc.value)


def test_missing_tool_field_alone_makes_a_skipped_check_retryable():
    row = dict(name='syntax', stage='compile', status='skipped', detail='No C++ units in scope or g++ unavailable.')
    passed, _, reason = node_check.assess(receipt(row), 'compile')
    assert passed and 'syntax (skipped)' in reason
    with pytest.raises(node_check.ExecutionError, match=r'tool unavailable: g\+\+'):
        node_check.assess(receipt(dict(row, missing_tool='g++')), 'compile')
