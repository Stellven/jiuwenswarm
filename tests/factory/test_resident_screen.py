"""Resident admission must replay a separately retained decode screen when requested."""
from importlib.util import find_spec
import sys

import pytest

from jiuwenswarm.factory.resident_screen import require_screen


def test_requested_screen_cannot_be_replaced_with_a_claim(store, monkeypatch):
    with pytest.raises(ValueError, match='request ID'):
        require_screen(store, 't', {'verdict': 'screening_pass'}, '', '', [])
    monkeypatch.setitem(sys.modules, 'jiuwenswarm.factory.lab_control.decode_evidence', None)
    with pytest.raises(ValueError, match='verifier is unavailable'):
        require_screen(store, 't', 'labreq-' + 'a' * 24, '', '', [])


if find_spec('jiuwenswarm.factory.lab_control.decode_evidence'):
    import json
    from pathlib import Path

    from jiuwenswarm.factory import contract, resident_ab, targets
    from jiuwenswarm.factory.contract_v2 import file_sha256
    from jiuwenswarm.factory.manager import Manager
    from test_resident_admission import DRIVER, GPU
    from tests.unit_tests.lab_agent.test_decode_screen_284 import (
        _run_agent, campaign, draft, screen, submitted,  # noqa: F401
    )

    def _contexts(screen):
        return [dict(id=r['id'], prompt=r['params']['prompt'], n_predict=r['params']['n_predict'], n_ctx=2048)
                for r in screen.contract['workload']['requests']]

    def _alter_candidate_log(store, report):
        log = next(ref for ref in report['report']['files'] if ref['name'] == 'llama-server-candidate.log')
        blob = store.read_artifact('screen', log['artifact_id'])
        (store.home / blob['location']).write_bytes(b'altered')

    @pytest.mark.parametrize('mode', ['pass', 'token_mismatch'])
    def test_resident_replays_prior_screen_and_checks_identity(screen, submitted, tmp_path, monkeypatch, mode):
        manager = screen.manager
        package = _run_agent(manager.mailbox, submitted, tmp_path, monkeypatch, mode)
        release = package['release']['document']
        plan = package['lab_task']['extensions']['factory.lab-control']
        contexts = _contexts(screen)
        args = dict(store=manager.store, task_id='screen', request_id=submitted, contexts=contexts,
                    image_id=release['engine']['config']['digest'], model_sha256=release['pack']['members'][0]['sha256'])
        with pytest.raises(ValueError, match='Missing'):
            require_screen(**args)
        report = manager.report('screen', submitted)
        if mode == 'token_mismatch':
            assert report['valid'] and report['report']['verdict'] == 'fail'
            with pytest.raises(ValueError, match='screening_pass'):
                require_screen(**args)
            return
        assert require_screen(**args) == dict(
            task_id='screen', request_id=submitted, package_id=package['package_id'],
            report_sha256=report['report_sha256'], plan_sha256=plan['plan_sha256'])
        assert require_screen(**dict(args, contexts=contexts[:1]))['request_id'] == submitted
        for change in [dict(task_id='elsewhere'), dict(image_id='sha256:' + 'a' * 64),
                       dict(model_sha256='0' * 64), dict(contexts=[dict(contexts[0], prompt='other')]),
                       dict(contexts=[dict(contexts[0], n_ctx=8192)]), dict(contexts=[dict(contexts[0], n_predict=32)])]:
            with pytest.raises(ValueError):
                require_screen(**dict(args, **change))
        _alter_candidate_log(manager.store, report)
        with pytest.raises(ValueError):
            require_screen(**args)

    @pytest.fixture
    def screened_job(screen, submitted, tmp_path, monkeypatch):
        store = screen.manager.store
        package = _run_agent(screen.manager.mailbox, submitted, tmp_path, monkeypatch, 'pass')
        report = screen.manager.report('screen', submitted)
        assert report['valid'] and report['report']['verdict'] == 'screening_pass'

        # The second task pins the same candidate, weights and requests in its format-1 contract.
        image_id = package['release']['document']['engine']['config']['digest']
        model = Path(screen.options['pack_files'][0])
        path = tmp_path / 'resident.json'
        policy = dict(version=resident_ab.VERSION, purpose='fast_screening', image_id=image_id,
                      driver_sha256=DRIVER, gpu_uuid=GPU, max_variation=0.2, rounds=1, time_budget_s=120,
                      decode_screen=dict(task_id='screen', request_id=submitted))
        contract.atomic_json(path, dict(
            contract_id='resident', version=1, tolerance='byte-identical stdout', scope='Decode screening',
            model=dict(path=str(model), size=model.stat().st_size, sha256=file_sha256(model)),
            workload=dict(tool='llama-resident', contexts=_contexts(screen)),
            extensions={resident_ab.EXTENSION: policy}))
        store.create_task(dict(task_id='resident', objective='Compare attention kernels', target=resident_ab.TARGET,
                               contract_id=str(path), constraints=dict(contract_sha256=file_sha256(path))))
        build = store.create_attempt('resident', dict(kind='build', idem_key='driver', fingerprint='driver',
                                                     request=dict(target=resident_ab.TARGET)))['attempt_id']
        store.put_artifact('resident', build + ':receipt', json.dumps(dict(image_id=image_id)).encode(),
                           'application/json', build)
        store.transition_attempt('resident', build, 'running')
        store.transition_attempt('resident', build, 'succeeded')
        labels = {**targets.labels(resident_ab.TARGET), resident_ab.EXTENSION: resident_ab.VERSION,
                  'factory.resident-driver-sha256': DRIVER}
        row = dict(Id=image_id, Architecture='arm64', Config=dict(Labels=labels))
        monkeypatch.setattr('jiuwenswarm.factory.manager.inspect_image', lambda _: row)
        monkeypatch.setattr('jiuwenswarm.factory.lab_runner.inspect_image', lambda _: row)

        manager = Manager(store, store.home / 'lab-spool')
        image = dict(tag='fixture:driver', id=image_id, build_attempt_id=build)
        first = manager.ab_submit('resident', base_image=image, candidate_image=image, base_env={}, candidate_env={},
                                  rounds=1, component=resident_ab.COMPONENT, idem_key='first',
                                  resident_comparison=resident_ab.advertised(row))
        return manager, first, report

    def test_retry_rechecks_retained_decode_screen(screened_job, isolated_jobq):
        # Cancel before any worker starts so the real queue never launches a GPU process.
        manager, first, report = screened_job
        run_id = first['attempt_id']
        assert manager.jobs.cancel(run_id)['state'] == 'cancelled'
        retry = manager.jobs.retry(run_id, 'intact')
        assert retry['state'] == 'queued' and retry['jobq_id'] != first['jobq_id']
        assert any(entry.get('retry_of') == run_id for entry in retry['history'])
        assert resident_ab.get_plan(retry['request'])['decode_screen']['report_sha256'] == report['report_sha256']

        _alter_candidate_log(manager.store, report)
        with pytest.raises((resident_ab.Ineligible, ValueError), match='decode screen'):
            manager.jobs.retry(run_id, 'altered')
        assert {p.stem for p in isolated_jobq.glob('job-*.json')} == {first['jobq_id'], retry['jobq_id']}

    def test_queued_run_cannot_clear_a_screen_with_lost_evidence(screened_job):
        manager, first, report = screened_job
        plan = resident_ab.get_plan(first['request'])
        assert resident_ab._verified_screen(manager.store, plan) == plan['decode_screen']
        _alter_candidate_log(manager.store, report)
        worker = dict(execution_outcome='ok', lab_run_id=first['attempt_id'],
                      plan_sha256=plan['plan_sha256'], elapsed_ms=100)
        attempt = dict(first, state='succeeded', resources=dict(concurrent_jobs=[]),
                       cleanup_state='process_groups_reaped;containers_unverified')
        values, _, _ = resident_ab.analyse(attempt, {'worker.json': json.dumps(worker).encode()},
                                           store=manager.store)
        assert values['gate'] == 'inconclusive'
        assert 'decode screen' in values['problems'][0]
