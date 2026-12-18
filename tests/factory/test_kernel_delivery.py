"""Real manager-side scoring, mailbox admission bindings and independent diagnostic artifacts."""
import copy
import hashlib
import json
import threading
from pathlib import Path
import runpy
from types import SimpleNamespace

import pytest

from deploy.lab_agent import spark_command_adapter as adapter
from deploy.lab_agent.lab_loop_manager import NSparkLabManager
from jiuwenswarm.factory import kernel_delivery as kd, kernel_profile as kp, lab_packaging, release
from jiuwenswarm.factory.ccs.roofline_kernel_profiler.run import _profile_decode
from jiuwenswarm.factory.lab_agent import LabAgent
from jiuwenswarm.factory.lab_mailbox import Mailbox, canonical, request_id_for
from jiuwenswarm.factory.store import Store
from jiuwenswarm.factory.variant_matrix import SlotOption, SlotSpec, export_sealed_wave_bundle, plan_dimensional_wave

GPU = 'GPU-8541770f-4028-4dfb-ae75-2bfa8452646f'
TARGET = 'bluezone-sm89'


def wave(root, options=None):
    shape = dict(C=1, D=5, R=1)
    slots = (SlotSpec('D_choice', (), tuple(SlotOption(s) for s in ['stock', 'a', 'b', 'c', 'd'])),)
    return export_sealed_wave_bundle(root, campaign_id='wave', target_profile=TARGET,
                                     dimension_shape=shape, parent_winner=None, model_packs={},
                                     combos=plan_dimensional_wave(slots, dimension_shape=shape), profiling=options)


def test_plan(tmp_path):
    plain = wave(tmp_path)
    assert plain == wave(tmp_path, dict(kernel_profile=False))
    plan = wave(tmp_path, dict(profile_tier='tier3a'))
    assert kd.verify_wave(plan)['finalists'] == 1
    assert plan['sha256'] != plain['sha256']
    plan['comparison_plan']['profiling']['finalists'] = 3
    with pytest.raises(ValueError):
        kd.verify_wave(plan)


def setup(root, binary, model, gpu):
    prompt = b'Write a list of ten interesting facts about the planets in the solar system.'
    inputs = root / 'inputs' / 'workload'
    inputs.mkdir(parents=True)
    (inputs / 'prompt').write_bytes(prompt)
    sha = hashlib.sha256(prompt).hexdigest()
    view = dict(schema='factory.contract/2', contract_id='contract', target=dict(profile=TARGET),
                arms=[dict(id='candidate', role='candidate')], inputs=dict(prompt=dict(sha256=sha)),
                workload=dict(requests=[dict(id='decode', input='prompt', params=dict(
                    temperature=0, seed=42, n_predict=33, cache_prompt=False))]),
                measurement=dict(metrics=dict(decode_tokens_per_second=dict(unit='tokens/s'))))
    imagesha = 'sha256:' + 'b' * 64
    member = dict(name=model.name, sha256=kp.file_digest(model), size=model.stat().st_size)
    manifest = dict(name='pack.json', sha256=kp.digest(member), size=100)
    launch = release.launch_section(dict(candidate=dict(argv=[], env={}, mounts=[dict(role='pack', target='/pack')])))
    doc = dict(engine=dict(platform=dict(os='linux', architecture='amd64'), requires=dict(cuda='12.8'),
                           manifest=dict(digest=imagesha), executable=dict(path='/opt/llama-server',
                                                                          sha256=kp.file_digest(binary))),
               pack=dict(first=model.name, members=[member], bytes=member['size'], manifest=manifest),
               workload=dict(assets=[dict(name='prompt', sha256=sha, size=len(prompt))]), launch=launch)
    rec = dict(task_id='wave', contract=dict(id='contract', sha256=kp.digest(view), document=view),
               target_id='host', target_profile=TARGET, engine_id='b' * 64, role='candidate',
               arm=dict(id='candidate', args=[], env={}), stages={},
               release=dict(document=doc, digest=release.digest_of(doc)),
               assembly_receipt=dict(release_digest=release.digest_of(doc)),
               model=dict(pack_manifest_sha256=manifest['sha256'], pack_manifest_size=100),
               tests=[dict(id='measure', profiled=False, repeats=1, workload=dict(ref='prompt', sha256=sha),
                           benchmark=dict(ref='llama-server', sha256=kp.file_digest(adapter.__file__)))])
    return rec


def package(rec, name):
    rec.update(candidate_id=name, request_id='delivery-' + name, package_id='parent-' + name)
    pkg = lab_packaging.build_v2_execution_package(
        rec=rec, release_doc=rec['release']['document'], release_digest=rec['release']['digest'],
        container_entrypoint='/opt/llama-server', image_digest='sha256:' + 'b' * 64)
    rec['agent_request_id'] = request_id_for(rec['request_id'], rec['release']['digest'], 'agent-exec')
    return pkg


def publish(mb, rid, pkg, report, files):
    bundle = pkg['release']
    doc = bundle['document']
    agent = LabAgent(mb)
    if rid not in mb.requests():
        mb.open_request(rid, pkg)
        mb.post(rid, 'factory', 'request', dict(package_id=pkg['package_id'], release_digest=bundle['digest']))
    agent.accept(rid)
    report['admission'] = dict(schema='factory.admission/1', decision='admitted', request_id=rid,
                               package_id=pkg['package_id'], contract_sha256=pkg['contract']['sha256'],
                               release_digest=bundle['digest'], launch_digest=doc['launch']['digest'],
                               image=dict(manifest_digest=doc['engine']['manifest']['digest']),
                               executable_sha256=doc['engine']['executable']['sha256'],
                               pack=release.pack_identity(doc['pack']))
    agent.report(rid, report, files)
    return kd._sha(mb.latest(rid, 'report'))


def manager(mb, records):
    # Exercise actual custody, durable state, observation and reconciliation code with local transport.
    mgr = NSparkLabManager.__new__(NSparkLabManager)
    mgr._lock = threading.RLock()
    mgr._mailbox = lambda *_: mb
    mgr.deliveries = records
    mgr.factory_home = mb.root / 'factory'
    mgr.state_file = mb.root / 'state.json'
    for name in ('runs', 'req_custody', 'req_to_target', 'profile_waves', 'profile_bindings',
                 'delivery_views', 'retries', 'retry_intents'):
        setattr(mgr, name, {})
    with Store(mgr.factory_home) as store:
        store.create_task(dict(task_id='wave', objective='Diagnostic integration', contract_id='contract'))
    return mgr


@pytest.mark.parametrize('field', ['workload_sha256', 'target_profile'])
def test_incomparable_candidates_cannot_share_a_ranking(tmp_path, monkeypatch, field):
    plan = wave(tmp_path, dict(kernel_profile=True))
    requests = {r['combo_id']: 'delivery-' + r['combo_id'] for r in plan['deliveries'][1:]}
    records = {rid: dict(candidate_id=name, runtime_receipt={'valid': True}) for name, rid in requests.items()}
    context = dict(workload_sha256='a' * 64, target_profile=TARGET, gpu_uuid=GPU)

    def qualified(manager, row, rid, rec):
        ctx = dict(context)
        if row == plan['deliveries'][-1]:
            ctx[field] = 'b' * 64 if field == 'workload_sha256' else 'other'
        return dict(context=ctx, target='host', score=42)

    monkeypatch.setattr(kd, '_candidate', qualified)
    with pytest.raises(ValueError, match='incomparable'):
        kd.dispatch(SimpleNamespace(deliveries=records), plan, requests)


@pytest.mark.parametrize('finalists', [1, 3])
@pytest.mark.parametrize('workers', [1, 2])
def test_finalists_and_independent_report(tmp_path, monkeypatch, finalists, workers):
    gpus = {'host': GPU, 'second': GPU[:-1] + '0'}
    targets = list(gpus)[:workers]
    mail = {target: Mailbox(tmp_path / target) for target in targets}
    for box in mail.values():
        monkeypatch.setattr(box, 'blobs_missing', lambda *_: [])
    records = {}
    mgr = manager(mail['host'], records)
    mgr._mailbox = lambda target, role: mail[target]
    plan = wave(tmp_path, dict(kernel_profile=True, finalists=finalists))
    binary = tmp_path / 'llama-server'
    binary.write_bytes(b'engine')
    binary.chmod(0o700)
    model = tmp_path / 'granite.gguf'
    model.write_bytes(b'GGUF')
    template = setup(tmp_path, binary, model, GPU)
    candidates = [row['combo_id'] for row in plan['deliveries'][1:]]
    for i, (name, score) in enumerate(zip(candidates, [34, 52, 25, 50], strict=True)):
        rec = records['delivery-' + name] = copy.deepcopy(template)
        target = rec['target_id'] = targets[i % workers]
        mb = mail[target]
        pkg = package(rec, name)
        report = dict(outcome='completed', summary='Uninstrumented', setup={},
                      results=[dict(test_id='measure', arm='candidate', request='decode',
                                    metric='decode_tokens_per_second', unit='tokens/s', value=score)])
        meta = dict(execution_mode='native_bluezone_cuda', executable_sha256=kp.file_digest(binary),
                    cuda_visible_devices=gpus[target])
        summary = tmp_path / 'summary.json'
        summary.write_text(json.dumps(dict(
            execution=dict(compiled_tests=dict(measure=dict(arms=dict(candidate=meta)))),
            live=dict(compiled_tests=dict(measure=dict(requests=dict(decode=dict(completions=[
                dict(token_ids=list(range(33)))]))))))))
        sha = publish(mb, rec['agent_request_id'], pkg, report, {'summary.json': summary})
        rec['runtime_receipt'] = dict(valid=True, verdict='pass', outcome='completed', report_sha256=sha)
        parent = rec['agent_request_id']
        with Store(mgr.factory_home) as store:
            for aid, value in [(parent + ':report.json', mb.latest(parent, 'report')),
                               ('lab-package:' + pkg['package_id'], pkg)]:
                store.put_artifact('wave', aid, (canonical(value) + '\n').encode(), 'application/json', None)
            store.append_observation('wave', dict(obs_id=parent + ':report', kind='lab_report',
                source_artifacts=[parent + ':report.json'], values=dict(request_id=parent,
                package_id=pkg['package_id'], valid=True, verdict='pass')))
    request = dict(wave_handoff=plan, requests={n: 'delivery-' + n for n in candidates})
    with pytest.raises(ValueError):
        NSparkLabManager.profile_wave(mgr, dict(request, rank=[]))
    last = records['delivery-' + candidates[-1]]
    receipt = last.pop('runtime_receipt')
    assert NSparkLabManager.profile_wave(mgr, request)['state'] == 'waiting'
    assert sum(len(box.requests()) for box in mail.values()) == 4
    mgr.profile_waves.clear()
    mgr._load_state()
    assert mgr.profile_waves[plan['sha256']] == request
    last['runtime_receipt'] = receipt
    original = copy.deepcopy(records)
    result = NSparkLabManager.profile_wave(mgr, request)
    assert result == NSparkLabManager.profile_wave(mgr, request)
    jobs = result['diagnostics']
    assert sum(len(box.requests()) for box in mail.values()) == 4 + finalists
    assert [j['context']['candidate_id'] for j in jobs] == [candidates[i] for i in [1, 3, 0][:finalists]]
    assert [j['tier'] for j in jobs] == ['auto'] + ['tier3a'] * (finalists - 1)
    for job in jobs:
        parent = records[request['requests'][job['context']['candidate_id']]]
        target = parent['target_id']
        assert mgr.req_custody[job['request_id']]['target_id'] == target
        spec, _ = kd.validate_child(mail[target].package(job['request_id']))
        assert spec['parent_request_id'] == parent['agent_request_id']
        assert spec['context']['gpu_uuid'] == gpus[target]
    rid = jobs[0]['request_id']
    mb = mail[mgr.req_custody[rid]['target_id']]
    child = mb.package(rid)
    spec, _ = kd.validate_child(child)
    bad = copy.deepcopy(child)
    bad['lab_task']['tests'][0]['measure'].append('decode_tokens_per_second')
    with pytest.raises(ValueError):
        kd.validate_child(bad)
    doc = dict(schema=kp.SCHEMA, context=spec['context'], requested_tier=spec['tier'], status='unavailable',
               tier3a=dict(status='unavailable', top_kernels=[]), tier3b=dict(status='unavailable'))
    report = dict(kd.report_fields(spec, doc), summary='No counters', setup={})
    assert not report['results'] and report['outcome'] == 'partial'
    assert kd.report_fields(dict(spec, strict=True), doc)['outcome'] == 'failed'
    evidence = tmp_path / kp.FILE
    evidence.write_text(json.dumps(doc))
    publish(mb, rid, child, report, {kp.FILE: evidence})
    mgr._collect_profiles()
    mgr._collect_profiles()
    assert mgr.req_custody[rid]['profile_archived']
    with Store(mgr.factory_home) as store:
        trace = runpy.run_path(str(Path(__file__).resolve().parents[2] /
                                   'packages/software-factory-rsi/integrations/m2/trace.py'))['Trace']
        reports = {row['obs_id']: row for row in store._db.execute(
            "SELECT * FROM observations WHERE task_id='wave' AND kind='lab_report'")}
        parent_id = spec['parent_request_id']
        compiled = {
            parent_id: dict(
                candidate_id=spec['context']['candidate_id'],
                report_status='valid',
                report_verdict='pass',
                report=dict(artifact=dict(sha256=spec['context']['parent_sha256'])),
            ),
        }
        profiles = trace(store._db, mgr.factory_home, 'wave', True).kernel_profiles(compiled)
        assert len(profiles) == 1 and len(reports) == 4
        with pytest.raises(ValueError, match='Invalid v2 diagnostic parent'):
            trace(store._db, mgr.factory_home, 'wave', True).kernel_profiles(
                {parent_id: dict(compiled[parent_id], candidate_id='elsewhere')},
            )
        assert store.artifact_bytes('wave', rid + ':' + kp.FILE) == evidence.read_bytes()
    status = NSparkLabManager.profile_wave(mgr, request)['diagnostics'][0]
    assert status['summary']['status'] == 'unavailable'
    assert records == original
    with pytest.raises(ValueError):
        kd.validate_attachment(child, report, lambda *_: json.dumps(dict(doc, context=dict(
            spec['context'], candidate_id='elsewhere'))))
    payload = dict(target_profile=TARGET, measured_tok_s=52, active_bytes_gb=3,
                   kernel_profile=doc, profile_context=spec['context'])
    profile = _profile_decode(payload)['profile']
    assert profile['launch_overhead_ms'] is None and profile['calibration'] == 'modeled'
    with pytest.raises(ValueError):
        _profile_decode(dict(payload, profile_context=dict(spec['context'], parent_sha256='9'*64)))
