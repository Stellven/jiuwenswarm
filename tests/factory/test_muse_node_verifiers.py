"""Exercise the sealed Muse output gates with CPU-only receipts, Git and tiny pack fixtures."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import yaml
import pytest

from jiuwenswarm.factory.node_contract import check_spec
from jiuwenswarm.factory.store import Store
from jiuwenswarm.factory.ccs.weight_pack_compiler.tests import wpc_gguf_fixture

FACTORY = Path(__file__).resolve().parents[2] / 'jiuwenswarm/factory'
CCS = FACTORY / 'ccs'
NATIVE = 'native CC execution'
SHA = 'b' * 64
COMMIT = 'a' * 40


def call(package, cap, **inputs):
    root = CCS / package
    decl = yaml.safe_load((root / 'cc.yaml').read_text())
    binding = decl['capabilities'][cap].get('using', 'default')
    script = decl['bindings'][binding]['command'][1].replace('{bundle}', str(root))
    process = subprocess.run([sys.executable, script],
                             input=json.dumps(dict(capability=cap, inputs=inputs)),
                             capture_output=True, text=True, check=True)
    response = json.loads(process.stdout)
    assert response['outcome'] == 'ok', response
    return response['outputs']


@pytest.fixture
def factory(tmp_path, monkeypatch):
    monkeypatch.setenv('FACTORY_HOME', str(tmp_path))
    monkeypatch.setenv('FACTORY_TASK_ID', 'task')
    with Store(tmp_path) as store:
        store.create_task(dict(task_id='task', objective='test Muse node checks', contract_id='muse-q2-ttft-v2',
                               allowed_effects=['workspace.write'], constraints=dict(local_commits=True),
                               source=dict(subpath='src')))
        yield store


@pytest.mark.parametrize('contract,build', [('muse-2bit-demo-r8', 'build_image'), ('muse-q2-ttft-v2', 'build_candidate')])
def test_muse_build_nodes_have_selected_deciders(contract, build):
    task = json.loads((FACTORY / 'tasks' / f'{contract.removesuffix("-v2")}.json').read_bytes())
    from jiuwenswarm.factory.contract import load_for_task
    doc = load_for_task(task, contract)
    for node in doc['extensions']['factory.node-contracts']['nodes']:
        check_spec(node)
        caps = [c for c in node['ccs'] if c['checker']['tools']]
        if node['node_id'] in {build, 'build_base_engine', 'pin_inputs'}:
            assert caps, node['node_id']
        for entry in caps:
            for checker in entry['checker']['tools']:
                assert checker['tool'].rsplit('.', 1)[0] == entry['cc']
            assert entry['cc'] in task['resources']['capsules']


def test_reader_cannot_verify_layout_from_unrelated_header(tmp_path):
    index = tmp_path / 'model.safetensors.index.json'
    index.write_text(json.dumps({'weight_map': {'embedding': 'shard.safetensors'}}))
    header = tmp_path / 'shard.safetensors.json'
    header.write_text(json.dumps({'embedding': {'dtype': 'F32', 'shape': [2]}}))
    assert not call('muse_nvfp4_reader', 'inspect_scale_layout', index=str(index), headers=[str(header)])['done']


@pytest.mark.parametrize('capsule', ['expert_scale_wiring', 'muse_nvfp4_reader'])
def test_required_cap_never_executes_without_systemd(capsule):
    sys_path = CCS / capsule / 'helpers'
    proc = subprocess.run([sys.executable, '-c',
        'from checkout import capped; capped(["unused"], "16G")'],
        cwd=sys_path, env=dict(os.environ, PATH='/nonexistent'), capture_output=True, text=True)
    assert proc.returncode and 'systemd-run' in proc.stderr


@pytest.mark.parametrize('capsule', ['expert_scale_wiring', 'muse_nvfp4_reader'])
def test_missing_git_is_retryable(capsule, tmp_path, monkeypatch):
    monkeypatch.setenv('PATH', '/nonexistent')
    (tmp_path / '.git').mkdir()
    out = call(capsule, 'verify', checkout=str(tmp_path))
    assert not out['done'] and out['checks'][0]['missing_tool'] == 'git'


@pytest.mark.parametrize('fault', ['omitted', 'second repetition', 'partial memory', 'missing both prompts', 'unmeasured prompts', 'different baseline prompt'])
def test_prefill_requires_the_complete_run(fault):
    fix = CCS / 'prefill_batch_sizing/tests/fixtures'
    rows = json.loads((fix / 'rows.json').read_bytes())
    log = (fix / 'Bub.server.log').read_text()
    candidate = rows['candidate']
    if fault == 'unmeasured prompts':
        for row in candidate:
            del row['prompt_tokens']
    elif fault == 'different baseline prompt':
        rows['baseline'][0]['prompt_tokens'] += 1
    elif fault == 'omitted':
        candidate[:] = [r for r in candidate if r['request'] != 'p2048']
    elif fault == 'second repetition':
        candidate[1].update(output_sha256='0'*64, text_head='wrong')
    elif fault == 'missing both prompts':
        for group in rows['baseline'], candidate:
            group[:] = [r for r in group if r['request'] == 'p512']
    else:
        log = '\n'.join(line for line in log.splitlines() if 'CUDA0 model buffer' not in line)
    plan = call('prefill_batch_sizing', 'plan', baseline_log=str(fix / 'B.server.log'),
                device_budget_mib=110000, prompt_tokens=[511, 2047])['plan']
    assert not call('prefill_batch_sizing', 'verify', plan=plan, server_log=log, device_budget_mib=110000,
                    baseline_rows=rows['baseline'], candidate_rows=candidate)['done']


@pytest.mark.parametrize('fault', ['source', 'imatrix', 'argv'])
def test_recipe_binds_digests_and_actual_command(tmp_path, fault):
    parts = wpc_gguf_fixture.make_source(tmp_path)
    manifest = tmp_path / 'manifest.json'
    manifest.write_text(json.dumps({'files': [dict(name=p.name, bytes=p.stat().st_size,
        sha256=hashlib.sha256(p.read_bytes()).hexdigest()) for p in parts]}))
    path = tmp_path / 'recipe.json'
    matrix = tmp_path / 'matrix'
    matrix.write_bytes(b'importance')
    call('weight_pack_compiler', 'plan_recipe', pack_manifest=str(manifest), recipe_out=str(path), imatrix=str(matrix))
    recipe = json.loads(path.read_bytes())
    if fault == 'source':
        recipe['source']['files'][0]['sha256'] = SHA
    elif fault == 'imatrix':
        matrix.write_bytes(b'replaced')
    else:
        recipe['argv'][recipe['argv'].index(str(parts[0]))] = str(tmp_path / 'other' / parts[0].name)
    path.write_text(json.dumps(recipe))
    assert not call('weight_pack_compiler', 'verify_recipe', target='q2_k', recipe=str(path),
                    pack_manifest=str(manifest))['done']


def git(root, *args):
    return subprocess.run(['git', '-C', str(root), *args], capture_output=True, text=True, check=True).stdout.strip()


def test_owned_change_and_clean_source_pin(factory, tmp_path):
    root = tmp_path / 'agent-workspace/src'
    root.mkdir(parents=True)
    git(root, 'init', '-q')
    (root / 'engine.cc').write_text('old\n')
    git(root, 'add', 'engine.cc')
    git(root, '-c', 'user.name=test', '-c', 'user.email=test@localhost', 'commit', '-qm', 'base')
    commit = git(root, 'rev-parse', 'HEAD')
    assert call('engine_inspector', 'verify_source', commit=commit, expected_commit=commit)['done']
    (root / 'engine.cc').write_text('new\n')
    assert not call('engine_inspector', 'verify_source', commit=commit, expected_commit=commit)['done']
    assert call('source_workbench', 'verify_change', checkout=str(root))['done']
    patch = tmp_path / 'bad.diff'
    patch.write_text(git(root, 'diff').replace('-old', '-different') + '\n')
    assert not call('source_workbench', 'verify_change', checkout=str(root), diff_path=str(patch))['done']
    assert (root / 'engine.cc').read_text() == 'new\n'


def test_capped_smoke_requires_the_matching_host_run(factory):
    task, attempt, node = 'task', 'feed1234'*4, 'build_base_engine'
    req = dict(recipe='serve', node_id=node, model='/pack', build='E0', repeat=1,
               prompts=[dict(id='cold')])
    factory.create_attempt(task, dict(attempt_id=attempt, kind='model_run', idem_key='serve', fingerprint=SHA, request=req))
    factory.transition_attempt(task, attempt, 'running')
    factory.transition_attempt(task, attempt, 'succeeded')
    result = dict(rows=1, model='/pack', build='E0', available_gib_before=101)
    doc = dict(format='factory.capped-run/1', recipe='serve', outcome='ok', error=None, request=req, result=result,
               memory_cap='96G', peak_memory_bytes=12000, min_available_bytes=100, node_id=node, attempt_id=attempt)
    rows = [dict(request='cold', rep=0, text='answer', output_sha256=hashlib.sha256(b'answer').hexdigest())]
    aid = f'run-{attempt[:12]}-rows.json'
    factory.put_artifact(task, aid, json.dumps(rows).encode(), 'application/json', None)
    def observe(doc):
        return factory.append_observation(task, dict(kind='capped_run', values=doc, source_artifacts=[aid],
            host_run=dict(by='capped runner', module='jiuwenswarm.factory.capped_run', attempt_id=attempt)))['obs_id']
    def check(doc, **overrides):
        return call('capped_runner', 'verify_run', evidence_ids=observe(doc), **(dict(node_id=node, runs=[dict(recipe='serve', memory_cap='96G')]) | overrides))
    assert check(doc)['done']
    assert not check(doc, node_id='other')['done']
    assert not check(dict(doc, peak_memory_bytes=None))['done']
    assert not check(dict(doc, outcome='error'))['done']
    assert not check(dict(doc, result=dict(result, rows=0)))['done']


def test_build_receipt_and_offline_probe(factory):
    request = dict(node_id='image', source=dict(commit=COMMIT), target='spark-gb10',
                   build_target='llama-server', verify_image=True)
    image = 'sha256:' + SHA
    exe = '/opt/llamacpp/llama-server'
    probe = dict(format='factory.image-check/1', status='passed', network='none', gpu_devices=[], model_mounts=[],
                 executable=exe, argv=[exe, '--version'], output=f'{SHA}  {exe}\nversion: test (build 3, commit {COMMIT})',
                 executable_sha256=SHA, source_commit=COMMIT, build_number=3, version='test', image_id=image)

    def build(check, flags):
        attempt = factory.create_attempt('task', dict(kind='build', request=request, fingerprint='fingerprint',
            idem_key=str(len(factory.dump('task')['attempts']))))
        aid = attempt['attempt_id']
        refs = []

        def put(name, value):
            key = aid + ':' + name
            row = factory.put_artifact('task', key, json.dumps(value).encode(), 'application/json', aid)
            refs.append(key)
            return dict(artifact_id=key, sha256=row['sha256'])

        record = dict(status='success', target=request['target'], source=request['source'], flags=flags,
                      build_target='llama-server', image={'Id': image}, image_check=check, executable_sha256=SHA)
        put('receipt', dict(target=request['target'], request_fingerprint=attempt['fingerprint'], image_id=image,
                            executable_sha256=SHA, build_record=put('build-record', record),
                            image_check=put('image-check', check)))
        factory.transition_attempt('task', aid, 'running')
        factory.transition_attempt('task', aid, 'succeeded', result_refs=refs)
        return aid

    def verify(aid, **updates):
        from jiuwenswarm.ccv2.ccv2 import Host
        host = Host(factory.home / 'ccstore', session_grants=['workspace.read'])
        receipt = host.call(host.prepare(CCS / 'builder'), 'verify_build', dict(node_id='image', attempt_id=aid,
                    target='spark-gb10', build_target='llama-server', image_start=True) | updates)
        assert receipt['state'] == 'succeeded', receipt
        assert all(c['stage'] == NATIVE and c['detail'] for c in receipt['outputs']['checks'])
        return receipt['outputs']['done']

    flags = ['-DGGML_CUDA=ON', '-DCMAKE_CUDA_ARCHITECTURES=121-real;121-virtual']
    aid = build(probe, flags)
    assert verify(aid) and verify(aid, image_start=False)
    assert not verify(aid, node_id='sibling')
    assert not verify(build(dict(probe, network='bridge'), flags))
    assert not verify(build(dict(probe, output=probe['output'].replace(COMMIT, '0' * 40)), flags))
    assert not verify(build(probe, []), image_start=False)


@pytest.mark.parametrize('subject', ['sum', 'reference'])
def test_wiring_slice_rejects_nonfinite_measurements(tmp_path, subject):
    labels = ['ffn_moe_gate', 'ffn_moe_up', 'ffn_moe_down', 'ffn_moe_out']
    log = ''.join(f'common_debug_cb_eval: {label}-1 = (f32)\n [1.0, 2.0]\n sum = 3.0\n' for label in labels)
    ref, cand = tmp_path / 'ref', tmp_path / 'cand'
    cand.write_text(log.replace('sum = 3.0', 'sum = nan') if subject == 'sum' else log)
    ref.write_text(log.replace('1.0', 'nan') if subject == 'reference' else log)
    proc = subprocess.run([sys.executable, str(CCS / 'expert_scale_wiring/helpers/slice_compare.py'),
                           str(cand), str(ref), '--layer', '1'], capture_output=True, text=True, check=True)
    assert not json.loads(proc.stdout)['ok']


def test_pack_requires_source_dtype_even_for_excluded_layers(tmp_path):
    from jiuwenswarm.factory.ccs.muse_nvfp4_reader.tests import muse_pack_fixture as fx
    index = fx.make_checkpoint(tmp_path / 'checkpoint')
    pack = fx.make_pack(tmp_path / 'pack')
    first_shard = sorted(index.parent.glob('*.safetensors'))[0]
    first_shard.unlink()
    assert not call('muse_nvfp4_reader', 'verify_pack', pack=str(pack[0]), source_index=str(index))['done']


@pytest.mark.parametrize('value,rc,expected', [(0.0, 0, False), (0.3, 0, True), (float('nan'), 0, True),
                                                (None, 0, False), (0.3, 1, False)])
def test_stock_control_detects_an_insensitive_fixture(value, rc, expected):
    # Only parse already-measured CPU control results. No runtime processes.
    import importlib.util
    path = CCS / 'expert_scale_wiring/run.py'
    spec = importlib.util.spec_from_file_location('wiring_control', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    row = module.stock_control(dict(rc=rc, mean_kld=value), 0.005)
    assert (row['status'] == 'pass') is expected


@pytest.mark.parametrize('field', ['args', 'estimate_mib', 'fits'])
def test_prefill_rejects_a_plan_the_lab_cannot_apply(field):
    fix = CCS / 'prefill_batch_sizing/tests/fixtures'
    rows = json.loads((fix / 'rows.json').read_bytes())
    plan = call('prefill_batch_sizing', 'plan', baseline_log=str(fix / 'B.server.log'),
                device_budget_mib=110000, prompt_tokens=[511, 2047])['plan']
    if field == 'args':
        plan['args'][1] = '1'
    elif field == 'fits':
        plan[field] = False
    else:
        del plan[field]
    assert not call('prefill_batch_sizing', 'verify', plan=plan, server_log=str(fix / 'Bub.server.log'),
                    device_budget_mib=110000, baseline_rows=rows['baseline'], candidate_rows=rows['candidate'])['done']


def test_capped_build_rechecks_the_built_binary(factory):
    binary = factory.home / 'builds/e0/build/bin/llama-server'
    binary.parent.mkdir(parents=True)
    binary.write_bytes(b'built executable')
    req = dict(recipe='build', node_id='base', commit=COMMIT, name='e0', targets=['llama-server'], cuda=True)
    attempt = factory.create_attempt('task', dict(kind='build', idem_key='build', fingerprint=SHA, request=req))
    aid = attempt['attempt_id']
    factory.transition_attempt('task', aid, 'running')
    factory.transition_attempt('task', aid, 'succeeded')
    result = dict(commit=COMMIT, name='e0', base_commit=COMMIT,
                  cmake_flags=['-DGGML_CUDA=ON', '-DCMAKE_CUDA_ARCHITECTURES=121-real'],
                  binaries={'llama-server': dict(path=str(binary), sha256=hashlib.sha256(binary.read_bytes()).hexdigest())})
    doc = dict(format='factory.capped-run/1', request=req, recipe='build', node_id='base', attempt_id=aid,
               outcome='ok', error=None, result=result)
    obs = factory.append_observation('task', dict(kind='capped_run', values=doc,
                    host_run=dict(module='jiuwenswarm.factory.capped_run', attempt_id=aid)))
    inputs = dict(evidence_ids=obs['obs_id'], node_id='base',
                  runs=[dict(recipe='build', base_commit=COMMIT, target='llama-server', cuda_arch='121-real')])
    assert call('capped_runner', 'verify_build', binary=str(binary), **inputs)['done']
    binary.write_bytes(b'other executable')
    assert not call('capped_runner', 'verify_build', binary=str(binary), **inputs)['done']


@pytest.mark.parametrize('recipe', ['convert', 'quantize'])
def test_capped_replay_verifies_original_job_and_retained_manifest(factory, recipe):
    from jiuwenswarm.factory.capped_run import REPLAY_KIND
    origin = dict(job_id='original', run_id='original-run', duration_seconds=5800)
    req = dict(recipe=recipe, node_id='replay', replayed_from=origin)
    aid = factory.create_attempt('task', dict(kind=REPLAY_KIND, request=req, fingerprint=SHA,
                                 idem_key='replay'))['attempt_id']
    factory.transition_attempt('task', aid, 'running')
    factory.transition_attempt('task', aid, 'succeeded')
    manifest = b'{"format": "factory.pack-manifest/1"}'
    key = f'run-{aid[:12]}-pack-manifest.json'
    factory.put_artifact('task', key, manifest, 'application/json', None)
    doc = dict(format='factory.capped-run/1', request=req, recipe=recipe, node_id='replay', attempt_id=aid,
               outcome='ok', error=None, replayed_from=origin, result=dict(replayed_from=origin, bytes=500,
               commit=COMMIT, tensors=10, manifest_sha256=hashlib.sha256(manifest).hexdigest()))
    obs = factory.append_observation('task', dict(kind='capped_run', values=doc, source_artifacts=[key],
                     host_run=dict(module='jiuwenswarm.factory.capped_run', attempt_id=aid)))
    inputs = dict(evidence_ids=obs['obs_id'], node_id='replay')
    policy = dict(recipe=recipe, replay_job='original', producer=COMMIT)
    assert call('capped_runner', 'verify_run', runs=[policy], **inputs)['done']
    assert not call('capped_runner', 'verify_run', runs=[dict(policy, replay_job='unrelated')], **inputs)['done']
    assert not call('capped_runner', 'verify_run', runs=[dict(policy, producer='f'*40)], **inputs)['done']


def test_converter_cannot_pass_on_conversion_alone():
    script = """
import subprocess
import run
p = subprocess.CompletedProcess([], 0, stdout=b'[]', stderr=b'')
rows = run.comparison_checks(p)
assert any(c['stage'] == 'runtime acceptance' and c['status'] == 'fail' for c in rows)
"""
    subprocess.run([sys.executable, '-c', script], cwd=CCS / 'muse_nvfp4_reader', check=True)


def test_capped_fixture_binds_the_checked_patch(factory, tmp_path):
    from jiuwenswarm.factory import wiring_fixture
    patch = tmp_path / 'candidate.diff'
    patch.write_bytes(b'first patch')
    check = dict(diff_sha256=hashlib.sha256(patch.read_bytes()).hexdigest(), verifier=dict(release=SHA, cc=wiring_fixture.CC, capability=wiring_fixture.CAPABILITY))
    req = dict(recipe='wire_fixture', node_id='wire', check=check)
    aid = factory.create_attempt('task', dict(kind='wire_fixture', request=req, fingerprint=SHA,
                                 idem_key=wiring_fixture.ONCE_KEY))['attempt_id']
    factory.transition_attempt('task', aid, 'running')
    factory.transition_attempt('task', aid, 'succeeded')
    doc = dict(format='factory.capped-run/1', request=req, recipe='wire_fixture', node_id='wire', attempt_id=aid,
               outcome='ok', error=None, memory_cap='96G', peak_memory_bytes=100, min_available_bytes=100,
               result=dict(receipt=dict(state='succeeded', release=SHA, capability=wiring_fixture.CAPABILITY, outputs=dict(done=True))))
    factory.append_observation('task', dict(kind='capped_run', values=doc,
                     host_run=dict(module='jiuwenswarm.factory.capped_run', attempt_id=aid)))
    inputs = dict(checkout=str(tmp_path), diff_path=str(patch), node_id='wire',
                  runs=[dict(recipe='wire_fixture', memory_cap='96G')])
    assert call('capped_runner', 'verify_fixture', **inputs)['done']
    patch.write_bytes(b'other patch')
    assert not call('capped_runner', 'verify_fixture', **inputs)['done']


def test_build_runs_via_node_check_with_the_real_muse_policy(factory, monkeypatch):
    from jiuwenswarm.factory.node_check import NodeChecks
    from jiuwenswarm.factory.taskgraph import plan_patch
    contract = json.loads((FACTORY / 'contracts/muse-2bit-demo-r8-rev9.json').read_bytes())
    base = next(n for n in contract['extensions']['factory.node-contracts']['nodes']
                if n['node_id'] == 'build_base_engine')
    from jiuwenswarm.factory.node_check import tool_entries
    spec = next(o for o in tool_entries(check_spec(base)) if o['name'] == 'build_receipt')
    factory.create_task(dict(task_id='e0', objective='verify the E0 build'))
    monkeypatch.setenv('FACTORY_TASK_ID', 'e0')
    factory.advance_decision('e0', 0, dict(hypothesis='verify the node-owned build'))
    plan_patch(factory, 'e0', dict(add=[dict(node_id='build_base_engine', kind='build', title='E0',
                                             check=dict(outputs=[spec]))]), 0, 1)
    target = 'llama-server'
    binary = factory.home / 'builds/candidate/build/bin' / target
    binary.parent.mkdir(parents=True)
    binary.write_bytes(b'cpu fixture executable bytes')
    req = dict(node_id='build_base_engine', recipe='build', name='candidate', commit=COMMIT, cuda=True, targets=[target])
    aid = factory.create_attempt('e0', dict(kind='build', request=req, fingerprint=SHA, idem_key='e0'))['attempt_id']
    factory.transition_attempt('e0', aid, 'running')
    factory.transition_attempt('e0', aid, 'succeeded')
    result = dict(name='candidate', commit=COMMIT, base_commit=spec['inputs']['runs'][0]['base_commit'],
                  binaries={target: dict(path=str(binary), sha256=hashlib.sha256(binary.read_bytes()).hexdigest())},
                  cmake_flags=['-DGGML_CUDA=ON', '-DCMAKE_CUDA_ARCHITECTURES=121-real'])
    obs = factory.append_observation('e0', dict(kind='capped_run', values=dict(format='factory.capped-run/1',
        node_id=req['node_id'], recipe='build', outcome='ok', error=None, attempt_id=aid, request=req, result=result),
        host_run=dict(module='jiuwenswarm.factory.capped_run', attempt_id=aid)))
    checks = NodeChecks(factory)
    inputs = dict(refs=dict(evidence_ids=[obs['obs_id']]), verifier_inputs=dict(evidence_ids=obs['obs_id'],
                  binary=str(binary)), background=False)
    verdict = checks.start('e0', 'build_base_engine', **inputs)
    assert verdict['passed'], verdict
    binary.write_bytes(b'replaced')
    assert not checks.start('e0', 'build_base_engine', **inputs)['passed']


@pytest.mark.parametrize('name', ['muse-2bit-demo-r8', 'muse-q2-ttft-v2'])
def test_audited_muse_ccs_are_selected_and_admitted(name, store, tmp_path):
    from jiuwenswarm.factory import contract, node_contract, scheduler, taskgraph
    from jiuwenswarm.factory.node_finalize import draft_final
    task = json.loads((FACTORY / f'tasks/{name.removesuffix("-v2")}.json').read_bytes())
    document = contract.load_for_task(task, name)
    nodes = {n['node_id']: n for n in node_contract.from_contract(document)['nodes']}
    plan = json.loads((FACTORY / 'tasks' / task['plan']).read_bytes())
    declarations = {d['id']: d for p in CCS.glob('*/cc.yaml') if (d := yaml.safe_load(p.read_text()))}
    audit = (FACTORY.parents[1] / 'docs/architecture/factory/MUSE-CC-AUDIT.md').read_text()
    for node_id, node in nodes.items():
        assert f'| {node_id} |' in audit
        assert len(node['ccs']) == len({c['cc'] for c in node['ccs']})
        assert set(node['verifier']) == {'review'}
        for cc in node['ccs']:
            assert cc['cc'] in task['resources']['capsules']
            for checker in cc['checker']['tools']:
                owner, cap = checker['tool'].rsplit('.', 1)
                assert owner == cc['cc']
                assert set(checker.get('inputs', {})) <= declarations[owner]['capabilities'][cap]['takes'].keys()

    task_id = task['task_id']
    store.create_task(dict(task_id=task_id, objective=task['objective'], contract_id=name,
                           constraints=dict(task['constraints'], finalize_ahead_of_dependencies=True)))
    graph = taskgraph.seed_plan(store, store.get_task(task_id), plan)
    for node in graph['nodes']:
        assert node['check'] == check_spec(nodes[node['node_id']])
    if name == 'muse-q2-ttft-v2':
        # Q2 ships static nodes. Exercise final admission of the same entries in a preliminary copy.
        for node_id in nodes:
            nodes[node_id]['stage'] = 'preliminary'
        path = tmp_path / 'q2-preliminary.json'
        path.write_text(json.dumps(document))
        task_id = 'q2-preliminary'
        store.create_task(dict(task_id=task_id, objective=task['objective'], contract_id=str(path),
                               constraints=dict(finalize_ahead_of_dependencies=True)))
        taskgraph.seed_plan(store, store.get_task(task_id), plan)

    criteria = {'size_criterion': 'Check the pack is within the planned 240–290 GB range.',
                'batch_choice': 'Try micro-batch 2048 first for the 2047-token prompt.'}
    for node_id in nodes:
        node = nodes[node_id]
        final = draft_final(node)
        final['verifier']['review'] = True
        for slot in node.get('slots', []):
            if slot['kind'] == 'criteria':
                output = next(o for o in final['outputs'] if o['name'] == slot['at'].split('.')[1])
                output['criteria'].append(criteria[slot['id']])
        result = scheduler.finalize(store, task_id, node_id, final, 'Bind the selected output verifiers')
        assert result['admitted'], result
        admitted = next(n for n in taskgraph.plan_get(store, task_id)['nodes'] if n['node_id'] == node_id)
        assert admitted['check'] == check_spec(final)


def test_pin_inventory_requires_every_indexed_header(tmp_path):
    from jiuwenswarm.factory.ccs.muse_nvfp4_reader.tests.muse_pack_fixture import make_checkpoint
    index = make_checkpoint(tmp_path)
    assert call('muse_nvfp4_reader', 'inspect_scale_layout', index=str(index))['done']
    supplied = sorted(tmp_path.glob('*.safetensors'))[1:2]
    verdict = call('muse_nvfp4_reader', 'inspect_scale_layout', index=str(index), headers=list(map(str, supplied)))
    assert not verdict['done'] and 'header' in str(verdict['checks'])


def test_raw_pack_recipe_detects_changed_payload_with_unchanged_header(tmp_path):
    parts = wpc_gguf_fixture.make_source(tmp_path)
    matrix = tmp_path / 'imatrix'
    matrix.write_bytes(b'calibration')
    recipe = tmp_path / 'recipe.json'
    inputs = dict(pack_manifest=str(parts[0]), target='q2_k')
    assert call('weight_pack_compiler', 'plan_recipe', **inputs, hash=True, recipe_out=str(recipe),
                imatrix=str(matrix))['done']
    assert call('weight_pack_compiler', 'verify_recipe', recipe=str(recipe), **inputs)['done']
    with parts[-1].open('r+b') as fp:
        fp.seek(-1, os.SEEK_END)
        byte = fp.read(1)[0]
        fp.seek(-1, os.SEEK_END)
        fp.write(bytes([byte ^ 1]))
    assert not call('weight_pack_compiler', 'verify_recipe', recipe=str(recipe), **inputs)['done']


def test_r8_generator_validates_the_authored_build_receipt_and_worker_bindings():
    from jiuwenswarm.factory.node_contract import checker_tools
    from scripts.factory.make_muse_2bit_demo_r8 import checked_contract
    contract = json.loads((FACTORY / 'contracts/muse-2bit-demo-r8-rev9.json').read_text())
    checked_contract(FACTORY.parents[1], contract)
    nodes = contract['extensions']['factory.node-contracts']['nodes']
    base = next(n for n in nodes if n['node_id'] == 'build_base_engine')
    assert any(o['name'] == 'build_receipt' for o in base['outputs'])
    assert any(row['tool'] == 'factory.capped_runner.verify_build' and name == 'build_receipt'
               for name, row in checker_tools(base))
    assert any('evidence_ids' in line for line in base['briefing']['how_to_fill'])
