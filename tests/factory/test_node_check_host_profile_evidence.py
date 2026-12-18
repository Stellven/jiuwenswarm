"""TDD regressions for host-seeded cuda_op_profile evidence linkage and sibling-check preflight repair."""

from __future__ import annotations

import json
import pytest

from jiuwenswarm.factory.node_check import EvidenceLinkError, NodeChecks
from jiuwenswarm.factory.scheduler_actions import _require_unreviewed_preflight
from jiuwenswarm.factory.store import Store


def _make_task(store: Store, task_id: str = 't-profile'):
    store.create_task({
        'task_id': task_id,
        'objective': 'Optimize Granite decode',
        'allowed_effects': [],
        'source': {'pre_integration_commit': '4767f8f5a26a7daca2f2c35b3574a7e35b755c4b'},
    })
    return store.get_task(task_id)


def test_host_seeded_gui_cuda_op_profile_and_artifact_are_linked(tmp_path):
    store = Store(tmp_path / 'factory')
    try:
        task = _make_task(store)
        profile_bytes = b'# Tier-3a Nsight Systems Kernel Profile\n'
        store.put_artifact(task['task_id'], 'wave-kernel-profile', profile_bytes, 'text/markdown', None)
        store.append_observation(task['task_id'], {
            'obs_id': 'gui-cuda-op-profile',
            'kind': 'cuda_op_profile',
            'source_artifacts': ['wave-kernel-profile'],
            'values': {'profile': 'tier3a_nsys', 'sha256': 'deadbeef'},
            'limitations': 'Paired decode measurements on stock and seed.',
        })
        node = {'node_id': 'inspect_engine', 'kind': 'inspect', 'node_contract': 'inspect_engine', 'attempt_ids': [], 'retry_from': 0}
        svc = NodeChecks(store)
        found = svc._linked_evidence(task, node, {'evidence_ids': ['gui-cuda-op-profile', 'wave-kernel-profile']})
        assert found['evidence_ids'] == ['gui-cuda-op-profile', 'wave-kernel-profile']
    finally:
        store.close()


def test_managed_cuda_profile_publishes_the_exact_intent_input(tmp_path, monkeypatch):
    import hashlib
    from jiuwenswarm.factory import contract, gui_wave_executor
    from jiuwenswarm.factory.source_check_evidence import _claims

    profile = {'decode_steps': 9}
    raw = json.dumps(profile).encode()
    data = b'# CUDA operation profile\n\n' + json.dumps(profile, indent=2).encode() + b'\n'
    name = 'wave-kernel-profile'
    locked = dict(sha256=hashlib.sha256(data).hexdigest(), size=len(data))
    monkeypatch.setattr(contract, 'load_for_task', lambda *_: {'inputs': {'cuda-op-profile': locked}})
    with Store(tmp_path / 'factory') as store:
        task = _make_task(store)
        tid = task['task_id']
        for bad in (raw, data[:-1], data[:-1] + b' '):
            with pytest.raises(ValueError, match='admitted Intent'):
                gui_wave_executor._publish_cuda_profile(store, task, profile, bad, managed=True, measured=False)
        gui_wave_executor._publish_cuda_profile(store, task, profile, data, managed=True, measured=False)
        obs = store.read(tid, 'gui-cuda-op-profile')
        assert obs['values']['sha256'] == locked['sha256'] and obs['source_artifacts'] == [name]
        assert store.artifact_bytes(tid, name) == data
        packet = dict(
            outputs=dict(engine_map=dict(kind='evidence', records=[obs],
                                         refs=dict(artifact_ids=[name], evidence_ids=[obs['obs_id']]))),
            artifact_sources={name: dict(store.read_artifact(tid, name), content=data.decode())},
            locked_source_profile=dict(id='cuda-op-profile', **locked))
        claims, problems = _claims(packet, linked_workbench=False)
        assert not problems and {'output': 'engine_map', 'artifact': name} in claims


def test_unlinked_other_node_observation_still_rejected(tmp_path):
    store = Store(tmp_path / 'factory')
    try:
        task = _make_task(store)
        store.append_observation(task['task_id'], {
            'obs_id': 'other-node-obs',
            'kind': 'inspection',
            'values': {'node_id': 'integrate_mmvq'},
        })
        node = {'node_id': 'inspect_engine', 'kind': 'inspect', 'node_contract': 'inspect_engine', 'attempt_ids': [], 'retry_from': 0}
        svc = NodeChecks(store)
        with pytest.raises(EvidenceLinkError) as exc_info:
            svc._linked_evidence(task, node, {'evidence_ids': ['other-node-obs']})
        assert 'other-node-obs' in exc_info.value.details['unlinked_ids']
    finally:
        store.close()


def test_forged_wave_kernel_profile_without_parent_obs_rejected(tmp_path):
    store = Store(tmp_path / 'factory')
    try:
        task = _make_task(store)
        store.put_artifact(task['task_id'], 'wave-kernel-profile', b'forged', 'text/markdown', None)
        node = {'node_id': 'inspect_engine', 'kind': 'inspect', 'node_contract': 'inspect_engine', 'attempt_ids': [], 'retry_from': 0}
        svc = NodeChecks(store)
        with pytest.raises(EvidenceLinkError) as exc_info:
            svc._linked_evidence(task, node, {'evidence_ids': ['wave-kernel-profile']})
        assert 'wave-kernel-profile' in exc_info.value.details['unlinked_ids']
    finally:
        store.close()


def test_preflight_repair_allows_finished_sibling_fail_but_blocks_running(monkeypatch):
    from jiuwenswarm.factory import node_check as nc

    gen = {'final': 'abc', 'final_generation': 2, 'reopen': None}
    node = {
        'node_id': 'inspect_engine',
        'check': {
            'ccs': [{'cc': 'factory.engine_inspector'}, {'cc': 'factory.source_workbench'}],
        },
    }
    source = {
        'obs_id': 'obs-sw-24',
        'output': 'cc:factory.source_workbench',
        'generation': gen,
        'binding': 'bind-1',
        'candidates': {'engine_map': 'sha-1'},
        'request_seq': 10,
    }

    monkeypatch.setattr(nc, 'current_checks', lambda host, tid, n, out: [])
    monkeypatch.setattr(
        nc,
        'requests_for',
        lambda host, tid, n, label: (
            [{'obs_id': 'req-ei-8', 'generation': gen, 'candidates': {'engine_map': 'sha-1'}}]
            if label == 'cc:factory.engine_inspector'
            else []
        ),
    )

    # Finished sibling failure must NOT deadlock Source Workbench repair
    monkeypatch.setattr(
        nc,
        'decisive',
        lambda host, tid, n, label: ({'state': 'finished', 'outcome': 'fail'}, None),
    )
    _require_unreviewed_preflight(None, 't-1', node, source)

    # In-flight/running sibling review MUST still block repair
    monkeypatch.setattr(
        nc,
        'decisive',
        lambda host, tid, n, label: ({'state': 'running', 'outcome': 'pending'}, None),
    )
    with pytest.raises(ValueError, match='separate review is pending'):
        _require_unreviewed_preflight(None, 't-1', node, source)


def test_source_check_evidence_accepts_gui_cuda_op_profile():
    import hashlib
    from jiuwenswarm.factory.source_check_evidence import _claims

    profile_text = '# Verified Tier-3a Nsight Systems Kernel Profile\n'
    digest = hashlib.sha256(profile_text.encode('utf-8')).hexdigest()
    size = len(profile_text.encode('utf-8'))
    packet = {
        'outputs': {
            'engine_map': {
                'kind': 'evidence',
                'refs': {'artifact_ids': ['wave-kernel-profile'], 'evidence_ids': ['gui-cuda-op-profile']},
                'records': [
                    {
                        'obs_id': 'gui-cuda-op-profile',
                        'kind': 'cuda_op_profile',
                        'source_artifacts': ['wave-kernel-profile'],
                        'values': {'profile': profile_text, 'sha256': digest},
                    }
                ],
            }
        },
        'artifact_sources': {
            'wave-kernel-profile': {
                'artifact_id': 'wave-kernel-profile',
                'sha256': digest,
                'size': size,
                'content': profile_text,
            }
        },
    }
    packet['locked_source_profile'] = {'id': 'cuda-op-profile', 'sha256': digest, 'size': size}
    claims, problems = _claims(packet, linked_workbench=False)
    assert dict(problems) == {}
    assert {'output': 'engine_map', 'artifact': 'wave-kernel-profile'} in claims


def test_source_check_evidence_skips_locked_profile_on_diff_outputs():
    from jiuwenswarm.factory.source_check_evidence import _claims

    packet = {
        'outputs': {
            'change': {
                'kind': 'diff',
                'refs': {},
                'records': [],
            }
        },
        'artifact_sources': {},
        'locked_source_profile': {'id': 'cuda-op-profile', 'sha256': 'a' * 64, 'size': 123},
    }
    claims, problems = _claims(packet, linked_workbench=False)
    assert dict(problems) == {}
