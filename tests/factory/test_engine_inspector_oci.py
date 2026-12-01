import copy
import hashlib
import io
import json
import tarfile

import pytest

from jiuwenswarm.factory import release
from jiuwenswarm.factory.ccs.engine_inspector.measure import layer_member, measure
from test_capsules import setup  # noqa: F401 (fixture)
from test_lab_release import EXECUTABLE, oci_layout


@pytest.fixture
def image(tmp_path):
    layout = oci_layout(tmp_path / 'oci')
    pin = dict(path='/opt/llamacpp/llama-server', sha256=hashlib.sha256(EXECUTABLE).hexdigest())
    engine, _ = release.engine_section(layout, 'linux/arm64', executable=pin)
    return layout, engine, copy.deepcopy(pin)


def test_verified_oci_executable(image):
    layout, engine, pin = image
    result = measure(layout, engine, pin)
    assert result['manifest_digest'] == engine['manifest']['digest']
    assert result['layer_digest'] == engine['layers'][0]['digest']
    assert (result['member_path'], result['bytes'], result['sha256']) == (pin['path'], len(EXECUTABLE), pin['sha256'])


@pytest.mark.parametrize('fault, reason', [('wrong_manifest', 'absent'), ('tampered_manifest', 'differs'),
    ('tampered_layer', 'differs'), ('wrong_member', 'absent'), ('wrong_digest', 'differs'),
    ('wrong_platform', 'platform')])
def test_oci_measurement_rejects_wrong_subject_or_bytes(image, fault, reason):
    layout, engine, pin = image
    if fault == 'wrong_manifest':
        engine['manifest']['digest'] = 'sha256:' + '0' * 64
    elif fault.startswith('tampered_'):
        descriptor = engine['manifest'] if fault == 'tampered_manifest' else engine['layers'][0]
        path = layout / 'blobs' / 'sha256' / descriptor['digest'][7:]
        data = path.read_bytes()
        path.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
    elif fault in {'wrong_member', 'wrong_digest'}:
        pin.update({'path': '/opt/another'} if fault == 'wrong_member' else {'sha256': '0' * 64})
        engine['executable'] = dict(pin)
    else:
        index = json.loads((layout / 'index.json').read_text())
        index['manifests'][0]['platform']['architecture'] = 'amd64'
        (layout / 'index.json').write_text(json.dumps(index))
    with pytest.raises(ValueError, match=reason):
        measure(layout, engine, pin)


def layer(names):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w') as archive:
        for name in names:
            member = tarfile.TarInfo(name)
            archive.addfile(member, io.BytesIO())
    buf.seek(0)
    return buf


@pytest.mark.parametrize('mask', ['.wh.opt', 'opt/.wh.bin', 'opt/bin/.wh.tool', 'opt/.wh..wh..opq'])
def test_overlay_whiteouts_mask_inherited_member_but_allow_same_layer_replacement(mask):
    name = 'opt/bin/tool'
    with pytest.raises(ValueError, match='masked'):
        layer_member(layer([mask]), name)
    for entries in [[mask, name], [name, mask]]:
        assert layer_member(layer(entries), name)['bytes'] == 0


def test_opaque_non_directory_parent_cannot_resolve_in_lower_layer():
    with pytest.raises(ValueError, match='masked'):
        layer_member(layer(['opt/bin']), 'opt/bin/tool')
def test_actor_and_checker_use_the_sealed_release_and_current_dispatch(tmp_path, monkeypatch, setup):
    from pathlib import Path
    from jiuwenswarm.ccv2.ccv2 import Host
    from jiuwenswarm.factory import node_contract, node_finalize, scheduler
    from jiuwenswarm.factory.store import Store
    from jiuwenswarm.factory.taskgraph import seed_plan
    from test_capsules import CCS
    from test_node_contracts import write_contract
    from test_scheduler_runtime_v2 import graph_node, proposal

    task, node = 'engine-task', 'inspect_engine'
    grants = ['process.exec', 'workspace.read']
    home, _ = setup
    layout = oci_layout(home / 'agent-workspace' / 'image')
    path = '/opt/llamacpp/llama-server'
    pin = dict(path=path, sha256=hashlib.sha256(EXECUTABLE).hexdigest())
    engine, _ = release.engine_section(layout, 'linux/arm64', executable=pin)
    entry = proposal(node)
    entry['ccs'][0]['cc'] = 'factory.engine_inspector'
    deliver = dict(node_id='deliver', stage='preliminary', kind='deliver', objective='Deliver evidence',
        predecessors=[node], hands_to='lab_manager', verifier=dict(review=True),
        outputs=[dict(name='request', kind='lab_request')],
        ccs=[dict(cc='factory.evidence', outputs=['request'], checker=dict(tools=[]))])
    contract_id = write_contract(tmp_path, dict(format=node_contract.FORMAT, nodes=[entry, deliver]))
    data = Path(contract_id).read_bytes()
    monkeypatch.setenv('FACTORY_TASK_ID', task)
    monkeypatch.setenv('FACTORY_NODE_ID', node)
    with Store(home) as store:
        task_row = store.create_task(dict(task_id=task, objective='Capture engine executable identity',
            allowed_effects=grants, contract_id=contract_id, target='spark-gb10',
            constraints=dict(contract_sha256=hashlib.sha256(data).hexdigest())))
        store.put_artifact(task, 'contract', data, 'application/json', None)
        seed_plan(store, task_row)
        store.advance_decision(task, 0, {'hypothesis': 'Measure the executable'})
        final = node_finalize.draft_final(entry)
        assert scheduler.finalize(store, task, node, final, 'Inspect the admitted bytes')['admitted']
        binding = scheduler.bind_dispatch(store, task, graph_node(store, task, node))
        args = json.dumps(dict(engine=dict(oci_layout=str(layout), platform='linux/arm64', executable=pin))).encode()
        store.put_artifact(task, 'release-arguments', args, 'application/json', None)
        operator = store.append_observation(task, dict(kind='operator_input', source_artifacts=['release-arguments'],
            values=dict(node_id=node, provenance=dict(image=engine)), host_run=dict(by='operator')))
        host = Host(home / 'ccstore', session_grants=grants)
        sealed = host.prepare(CCS / 'engine_inspector')
        monkeypatch.setenv('FACTORY_ACTOR_DISPATCH_DIGEST', binding['digest'])
        result = host.call(sealed, 'measure_executable', dict(provenance_id=operator['obs_id'], release_args_id='release-arguments'))
        assert result['state'] == 'succeeded', result
        ref = result['outputs']['evidence']['observation_id']
        receipt = store.read(task, ref)
        assert receipt['host_run']['call_id'] == result['call']
        assert receipt['host_run']['dispatch_digest'] == binding['digest']
        assert receipt['values']['measurement']['sha256'] == pin['sha256']
        checked = host.call(sealed, 'verify_executable', dict(node_id=node, measurement_id=ref))
        assert checked['state'] == 'succeeded' and checked['outputs']['done'], checked
        wrong_node = host.call(sealed, 'verify_executable', dict(node_id='elsewhere', measurement_id=ref))
        assert not wrong_node['outputs']['done'], wrong_node
