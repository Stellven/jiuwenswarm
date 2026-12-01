"""Regression tests of host decisions on a changing candidate, dispatch or approval."""
import hashlib
import json
from pathlib import Path

import pytest

from jiuwenswarm.ccv2.ccv2 import Host
from jiuwenswarm.factory import final_binding, node_check, node_contract, scheduler, wiring_fixture
from jiuwenswarm.factory.node_finalize import draft_final
from test_node_check import PASS, Reviewer, setup
from test_node_check_binding import ccs, checkout, new_task, node_of, prelim, update
from test_node_contracts import tiny_nodes
from test_node_finalize import good_final


CATALOG = Path(node_check.__file__).parent / 'ccs'


@pytest.fixture
def finalized(prelim, ccs):
    store, checks, repo = prelim
    checks.ccs_roots = [ccs, CATALOG]
    assert scheduler.finalize(store, 'pf', 'integrate', good_final(), 'bind verifier')['admitted']
    (repo / 'a.c').write_text('int a = 1;\n')
    return store, checks, repo


@pytest.fixture
def evidence(store, tmp_path, ccs, request, monkeypatch):
    ref_type = getattr(request, 'param', 'path')
    if ref_type == 'artifact':
        declaration = ccs / 'pack/cc.yaml'
        declaration.write_text(declaration.read_text().replace('pack: text', 'pack: artifact'))
        monkeypatch.chdir(tmp_path)
    (ccs / 'pack/run.py').write_text(
        'import json, pathlib, sys\n'
        'from urllib.parse import unquote, urlsplit\n'
        'value = json.load(sys.stdin)["inputs"]["pack"]\n'
        'if isinstance(value, dict): value = value["path"]\n'
        'path = pathlib.Path(unquote(urlsplit(value).path) if value.startswith("file:") else value)\n'
        'ok = path.read_bytes() == b"first"\n'
        'row = dict(name="content", stage="native CC execution", status="pass" if ok else "fail")\n'
        'print(json.dumps(dict(outcome="ok", outputs=dict(done=ok, checks=[row]))))\n')
    document = tiny_nodes()
    node = document['nodes'][0]
    node['stage'] = 'preliminary'
    node['outputs'][0]['kind'] = 'evidence'
    node['verifiers'][0]['verifier'] = 'test.pack_thing.verify'
    new_task(store, tmp_path, 'ev', document)
    final = draft_final(node)
    final['work']['bound_ccs'] = ['factory.evidence']
    assert scheduler.finalize(store, 'ev', 'integrate', final, 'check files')['admitted']
    pack = tmp_path / 'candidate'
    pack.write_bytes(b'first')
    ref = pack.as_uri() if ref_type == 'uri' else str(pack)
    if ref_type == 'artifact':
        ref = dict(uri=pack.name, sha256=hashlib.sha256(pack.read_bytes()).hexdigest())
    record = store.append_observation('ev', dict(kind='measurement', values=dict(node_id='integrate', pack=ref)))
    checks = node_check.NodeChecks(store, reviewer=Reviewer(PASS), ccs_roots=[ccs, CATALOG])

    def submit():
        return checks.start('ev', 'integrate', refs={'evidence_ids': [record['obs_id']]},
                            verifier_inputs={'pack': ref}, background=False)
    return pack, submit


@pytest.mark.parametrize('evidence', ['path', 'uri', 'artifact'], indirect=True)
def test_evidence_replacement_requires_a_new_call(evidence):
    path, submit = evidence
    first = submit()
    assert first['passed'] and submit()['cached']
    path.write_bytes(b'other')
    second = submit()
    assert second['outcome'] == 'fail' and not second.get('cached')
    assert second['verifier']['call'] != first['verifier']['call']


@pytest.mark.parametrize('removed', [False, True])
def test_evidence_closure_reads_the_checked_file(store, evidence, removed):
    path, submit = evidence
    first = submit()
    assert first['passed']
    if removed:
        path.unlink()
    else:
        path.write_bytes(b'other')
    with pytest.raises(ValueError, match='candidate'):
        update(store, 'ev', node_id='integrate', state='done', evidence_ids=[first['obs_id']])


def test_unavailable_binding_is_retryable(setup):
    store, ccs, repo = setup
    decl = ccs / 'thing/cc.yaml'
    decl.write_text(decl.read_text().replace('{python}', 'missing-test-interpreter'))
    checks = node_check.NodeChecks(store, reviewer=Reviewer(PASS), ccs_roots=[ccs])
    (repo / 'a.c').write_text('int a = 2;\n')
    for _ in range(2):
        result = checks.start('t', 'integrate', checkout=repo, background=False)
        assert result['outcome'] == 'error' and not result.get('cached')
        assert 'missing-test-interpreter' in result['reason']


def test_retry_cannot_take_a_sequence_after_newer_work(finalized, monkeypatch):
    store, checks, repo = finalized
    with monkeypatch.context() as m:
        def unavailable(*args):
            raise node_check.ExecutionError('unavailable')
        m.setattr(checks, '_call_verifier', unavailable)
        failed = checks.start('pf', 'integrate', checkout=repo, background=False)
    work = checks._root() / failed['check_id']
    packet = json.loads((work / 'request.json').read_text())
    subject = (work / 'patch.diff').read_bytes()
    reserve = checks._request
    newer = {}

    def interleave(task_id, node_id, output, request):
        if 'request_seq' in request:
            # B arrives after A's retry launch has claimed its work, just before numbering.
            (repo / 'a.c').write_text('int a = 2;\n')
            newer.update(checks.start(task_id, node_id, checkout=repo, background=False))
        return reserve(task_id, node_id, output, request)

    monkeypatch.setattr(checks, '_request', interleave)
    checks._launch(packet, subject, background=False)
    assert newer['passed']
    node = node_of(store, 'pf', 'integrate')
    assert node_check.decisive(store, 'pf', node, 'change')[0]['obs_id'] == newer['obs_id']
    assert not (work / 'running').exists()


@pytest.mark.parametrize('tamper', ['runner', 'capability', 'entry', 'omit'])
def test_prepared_packet_cannot_choose_the_verifier(finalized, monkeypatch, tamper):
    store, checks, repo = finalized
    monkeypatch.setattr(node_check, '_spawn', lambda *a, **kw: None)
    queued = checks.start('pf', 'integrate', checkout=repo)
    work = checks._root() / queued['check_id']
    path = work / 'request.json'
    packet = json.loads(path.read_text())
    if tamper == 'omit':
        packet.update(verifier=None, binding=None)
    elif tamper == 'runner':
        packet['verifier']['cc'] = 'another.capsule'
    else:
        packet['verifier']['capability'] = 'other'
        if tamper == 'entry':
            packet['entry']['verifier'] = 'test.build_thing.other'
    path.write_text(json.dumps(packet))
    calls = []
    def observe(*args):
        calls.append(args)
        return dict(state='succeeded', outputs={'done': True})
    monkeypatch.setattr(checks, '_call_verifier', observe)
    result = checks.work(work)
    assert result['outcome'] == 'error' and not calls


@pytest.mark.parametrize('field', ['release', 'capability'])
def test_receipt_identity_is_checked(finalized, monkeypatch, field):
    store, checks, repo = finalized
    call = checks._call_verifier
    def wrong_receipt(*args):
        return call(*args) | {field: 'wrong'}
    monkeypatch.setattr(checks, '_call_verifier', wrong_receipt)
    result = checks.start('pf', 'integrate', checkout=repo, background=False)
    assert result['outcome'] == 'error' and field in result['reason']


@pytest.mark.parametrize('change', ['json', 'pins', 'mode'])
def test_cached_policy_is_validated_and_digest_bound(setup, monkeypatch, change):
    store, ccs, repo = setup
    checks = node_check.NodeChecks(store, reviewer=Reviewer(PASS), ccs_roots=[ccs])
    monkeypatch.setitem(node_check.HOST_SCOPED_VERIFIERS, 'test.build_thing', wiring_fixture.__name__)
    monkeypatch.setattr(wiring_fixture, 'CC', 'test.build_thing')
    monkeypatch.setattr(wiring_fixture, 'STAGE', 'native CC execution')
    monkeypatch.setattr(wiring_fixture, 'submit', lambda store, request, work: checks._call_verifier(request, work))
    path = store.home / wiring_fixture.POLICY_FILE
    policy = dict(task_id='t', node_id='integrate', loads=7, files={f: '1'*64 for f in wiring_fixture.FILES})
    path.write_text(json.dumps(policy))
    path.chmod(0o600)
    (repo / 'a.c').write_text('int a = 2;\n')
    def start():
        return checks.start('t', 'integrate', checkout=repo, background=False)
    first = start()
    assert first['passed']
    cached = start()
    assert cached['cached']
    if change == 'pins':
        policy['files'] = {f: '2'*64 for f in wiring_fixture.FILES}
        path.write_text(json.dumps(policy))
        second = start()
        assert second['passed'] and not second.get('cached') and second['check_id'] != first['check_id']
    else:
        if change == 'json':
            path.write_text('{')
        else:
            path.chmod(0o666)
        with pytest.raises(node_check.CheckError, match=wiring_fixture.POLICY_FILE):
            start()
        with pytest.raises(ValueError, match=wiring_fixture.POLICY_FILE):
            update(store, 't', node_id='integrate', state='done', evidence_ids=[cached['obs_id']])


def test_dispatch_demands_every_selected_release(finalized, ccs):
    store, _, _ = finalized
    with pytest.raises(ValueError, match='factory.evidence'):
        final_binding.freeze_binding(store, 'pf', 'integrate', ccs_roots=[ccs])
    assert final_binding.frozen_binding(store, 'pf', 'integrate') is None


def test_dispatch_materializes_releases_for_source_removal(finalized, ccs):
    store, checks, repo = finalized
    binding = final_binding.freeze_binding(store, 'pf', 'integrate', ccs_roots=checks.ccs_roots)
    (ccs / 'thing').rename(ccs / 'relocated')
    host = Host(store.home / 'ccstore')
    for cc, pin in binding['releases'].items():
        assert host.release(pin['release'])[0]['id'] == cc
    result = checks.start('pf', 'integrate', checkout=repo, background=False)
    assert result['passed']
    update(store, 'pf', node_id='integrate', state='done', evidence_ids=[result['obs_id']])


@pytest.mark.parametrize('spec', [
    {'verifier': 'test.build_thing.verify'},
    {'outputs': [dict(name='pack', kind='evidence', verifier='test.pack_thing.verify')]},
])
def test_new_graph_checks_require_an_evidence_stage(spec):
    with pytest.raises(ValueError, match='requires a stage'):
        node_check.validate_spec(spec)


def test_persisted_contract_names_the_stageless_verifier_at_dispatch(store, tmp_path):
    new_task(store, tmp_path, 'old', tiny_nodes())
    task = store.get_task('old')
    path = Path(task['contract_id'])
    saved = json.loads(path.read_text())
    del saved['extensions'][node_contract.EXTENSION]['nodes'][0]['verifiers'][0]['stage']
    path.write_text(json.dumps(saved))
    document = node_contract.for_task(task)
    assert 'stage' not in document['nodes'][0]['verifiers'][0]
    with pytest.raises(ValueError, match=r'integrate.*stage.*test\.build_thing\.verify'):
        with scheduler.admitted(store, 'old', 'builder.submit', {'node_id': 'integrate', 'idem_key': 'k'}):
            pytest.fail('stage-less dispatch')
