"""Offline factory capsules through the real CC host; Docker is always a fake."""
import json
from pathlib import Path
import os
import shlex
import shutil
import subprocess
import sys
from xml.etree import ElementTree

import jsonschema
import pytest
import yaml

from jiuwenswarm.ccv2.ccv2 import CCError, Host, load
from jiuwenswarm.ccv2.agent_mcp import Catalog
from jiuwenswarm.factory.store import Store

ROOT = Path(__file__).resolve().parents[2]
CCS = ROOT / 'jiuwenswarm/factory/ccs'
NAMES = ['builder', 'engine_inspector', 'evidence', 'integration_skill', 'lab_client', 'lab_manager', 'node_check']


@pytest.mark.parametrize('name', NAMES)
def test_declarations_and_materials(name):
    folder = CCS / name
    declaration = yaml.safe_load((folder / 'cc.yaml').read_text())
    schema = json.loads((ROOT / 'jiuwenswarm/ccv2/schemas/cc.schema.json').read_text())
    jsonschema.validate(declaration, schema)
    assert load(folder / 'cc.yaml')['id'] == 'factory.' + name
    for material in declaration.get('materials', {}).values():
        path = (folder / material['path']).resolve()
        assert path.is_relative_to(folder.resolve()) and path.is_file()


SELF_TESTED = sorted(path.name for path in CCS.iterdir()
                     if any(path.glob('test_*.py')) or (path / 'tests').is_dir())


def run_capsule_suite(folder, tmp_path):
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1', PYTHONPATH=str(ROOT), TMPDIR=str(tmp_path))
    report = tmp_path / 'capsule-suite.xml'
    command = [sys.executable, '-m', 'pytest', '-q', '-rs', '-p', 'no:cacheprovider', '-o', 'addopts=',
               f'--junitxml={report}', '--rootdir', '.', '.']
    process = subprocess.run(command, cwd=folder, env=env, capture_output=True, text=True, timeout=300)
    assert process.returncode != pytest.ExitCode.NO_TESTS_COLLECTED, f'{folder.name} collected zero tests\n{process.stdout}'
    assert process.returncode == 0, process.stdout[-3000:] + process.stderr[-2000:]
    assert ElementTree.parse(report).find('.//testcase') is not None, f'{folder.name} collected zero tests'
    return '\n'.join(line for line in process.stdout.splitlines() if line.startswith('SKIPPED '))


@pytest.mark.parametrize('name', SELF_TESTED)
def test_capsule_self_tests_pass(name, tmp_path, capsys):
    """Each capsule's own helper/verifier tests run from the capsule directory and pass."""
    # Some self-tests create temporary Git fixtures beside their test files.
    folder = tmp_path / name
    shutil.copytree(CCS / name, folder, ignore=shutil.ignore_patterns('__pycache__', '.pytest_cache'))
    skips = run_capsule_suite(folder, tmp_path)
    if skips:
        with capsys.disabled():
            print(f'\n{name}\n{skips}', flush=True)


def test_capsule_suite_reports_skip_reason(tmp_path):
    suite = tmp_path / 'skipping'
    suite.mkdir()
    (suite / 'test_tool.py').write_text("import pytest\ndef test_tool(): pytest.skip('needs g++')\n")
    assert 'needs g++' in run_capsule_suite(suite, tmp_path)


@pytest.mark.parametrize('override_exit_code', [False, True])
def test_capsule_suite_requires_collected_tests(tmp_path, override_exit_code):
    suite = tmp_path / 'empty'
    suite.mkdir()
    (suite / 'test_empty.py').touch()
    if override_exit_code:
        (suite / 'conftest.py').write_text('def pytest_sessionfinish(session): session.exitstatus = 0\n')
    with pytest.raises(AssertionError, match='empty collected zero tests'):
        run_capsule_suite(suite, tmp_path)


@pytest.fixture
def setup(tmp_path, monkeypatch):
    home = tmp_path / 'factory'
    with Store(home) as store:
        store.create_task({'task_id': 'task', 'objective': 'offline capsule checks'})
    monkeypatch.setenv('FACTORY_HOME', str(home))
    # Exercise the host interpreter binding without the legacy wrapper override.
    monkeypatch.delenv('FACTORY_PYTHON', raising=False)
    monkeypatch.setenv('CCV2_PYTHON', sys.executable)
    monkeypatch.setenv('PYTHONPATH', str(ROOT))
    monkeypatch.setenv('FACTORY_TASK_ID', 'task')
    monkeypatch.setenv('FACTORY_READ_TASKS', '')
    fake = tmp_path / 'docker.py'
    fake.write_text('''import json, os, sys
from pathlib import Path
args = sys.argv[1:]
with open(os.environ['FAKE_LOG'], 'a') as stream:
    stream.write(json.dumps(args) + '\\n')
if args[:2] == ['image', 'inspect']:
    print(json.dumps([{'Id': 'sha256:' + os.environ.get('FAKE_IMAGE_HEX', 'a') * 64,
                      'Architecture': 'arm64', 'Config': {'Labels': {'source': 'offline'}}}]))
elif args[0] == 'run':
    if args[-1] == '--help':
        print('usage: llama-completion -m MODEL -p PROMPT -n TOKENS -ngl N -c CTX --temp N -no-cnv --help')
    elif os.environ.get('FAKE_MODE', 'invalid') == 'invalid':
        print('expert_config: invalid LLAMA_EXPERT_PREGATE_K=99 (range 1..32)', file=sys.stderr)
        sys.exit(134)
    elif os.environ.get('FAKE_MODE') == 'timeout':
        import time
        time.sleep(5)
    elif os.environ.get('FAKE_MODE') == 'missing':
        print('model load failed', file=sys.stderr)
        sys.exit(1)
    else:
        print('expert_config: effective fill=1 random=decode max_tokens=1 threads=16 chunk_kib=2048 pregate=1 k=8 order=after max_inflight=4 lookahead=1 min_tokens=0 diag=0 populate=0 diag_csv=(unset) prefetch=0 prefetch_next=0', file=sys.stderr)
''')
    monkeypatch.setenv('FACTORY_DOCKER', shlex.join([sys.executable, str(fake)]))
    monkeypatch.setenv('FAKE_LOG', str(tmp_path / 'docker.jsonl'))
    # A real group wrapper must never run when the fake seam is installed.
    monkeypatch.setenv('DOCKER_CMD_PREFIX', 'unavailable-group-wrapper -c')
    return home, tmp_path / 'docker.jsonl'


def call(tmp_path, name, capability, inputs, grants):
    host = Host(tmp_path / ('host-' + name), session_grants=grants)
    return host.call(host.prepare(CCS / name), capability, inputs)


def test_evidence_host_roundtrip(setup, tmp_path):
    result = call(tmp_path, 'evidence', 'query', {}, ['process.exec'])
    assert result['state'] == 'succeeded', result
    assert result['provenance']['resolved_executable']['path'] == sys.executable
    assert result['outputs']['items'][0]['type'] == 'task'
    published = call(tmp_path, 'evidence', 'publish', {'type': 'observation', 'record': {'obs_id': 'obs', 'values': {'count': 1}}}, ['process.exec'])
    assert published['state'] == 'succeeded', published
    read = call(tmp_path, 'evidence', 'read', {'id': 'obs'}, ['process.exec'])
    assert read['outputs']['record']['values'] == {'count': 1}


def test_lab_manager_capsule_runs_through_the_host(setup, tmp_path, monkeypatch):
    monkeypatch.setenv('FACTORY_LAB_MAILBOX', str(tmp_path / 'mailbox'))
    subjects = {'stock': {'kind': 'native_build', 'identity': {'executable_sha256': 'a' * 64}}}
    draft = call(tmp_path, 'lab_manager', 'draft_task',
                 {'arm_subjects': {'A': 'stock'}, 'subjects': subjects, 'contract_id': 'star-deepseek-v2'}, ['process.exec'])
    assert draft['state'] == 'succeeded', draft
    assert draft['outputs']['result']['problems'] == []
    assert draft['outputs']['result']['lab_task']['arms'] == {'A': {'subject': 'stock'}}
    unknown = call(tmp_path, 'lab_manager', 'status', {'request_id': 'labreq-' + '0' * 24}, ['process.exec'])
    assert unknown['state'] == 'failed' and unknown['reason'] == 'INVALID_INPUT', unknown


def test_rejected_config_is_failed_receipt_with_evidence(setup, tmp_path):
    result = call(tmp_path, 'engine_inspector', 'verify_effective_config',
                  {'image': {'tag': 'test:mutable'}, 'env': {'LLAMA_EXPERT_PREGATE_K': '99'}}, ['process.exec', 'gpu.use'])
    assert result['state'] == 'failed', result
    assert result['reason'] == 'CONFIG_REJECTED'
    output = result['outputs']
    assert output['invalid_line'] == 'expert_config: invalid LLAMA_EXPERT_PREGATE_K=99 (range 1..32)'
    assert output['exit_status'] == 134 and output['aborted']
    home, log = setup
    with Store(home) as store:
        observation = store.read('task', output['evidence']['observation_id'])
        assert observation['error']['code'] == 'CONFIG_REJECTED'
        artifact = store.artifact_bytes('task', output['evidence']['artifact_id']).decode()
        assert output['invalid_line'] in artifact
    calls = [json.loads(row) for row in log.read_text().splitlines()]
    run = next(c for c in calls if c[0] == 'run')
    assert '--runtime' in run and 'nvidia' in run and 'factory=1' in run
    assert run[run.index('--entrypoint') + 2] == 'sha256:' + 'a' * 64
    assert run[-13:] == ['-m', '/probe/granite-3.1-1b-a400m-instruct-Q8_0.gguf', '-p', 'x', '-n', '1', '-ngl', '0', '-c', '256', '--temp', '0', '-no-cnv']
    name = run[run.index('--name') + 1]
    assert calls[-1] == ['rm', '-f', name]


@pytest.mark.parametrize('requested,code', [('8', None), ('10', 'CONFIG_MISMATCH')])
def test_effective_values(setup, tmp_path, monkeypatch, requested, code):
    monkeypatch.setenv('FAKE_MODE', 'effective')
    result = call(tmp_path, 'engine_inspector', 'verify_effective_config',
                  {'image': {'id': 'sha256:' + 'a' * 64}, 'env': {'LLAMA_EXPERT_PREGATE_K': requested}}, ['process.exec', 'gpu.use'])
    assert result['state'] == ('failed' if code else 'succeeded'), result
    assert result['outputs']['effective']['k'] == '8'
    if code:
        assert result['reason'] == code
        assert result['outputs']['mismatches']['LLAMA_EXPERT_PREGATE_K']['requested'] == requested


def test_missing_config_is_failed(setup, tmp_path, monkeypatch):
    monkeypatch.setenv('FAKE_MODE', 'missing')
    result = call(tmp_path, 'engine_inspector', 'verify_effective_config', {'image': {'tag': 'test:mutable'}, 'env': {}}, ['process.exec', 'gpu.use'])
    assert result['reason'] == 'CONFIG_MISSING' and result['state'] == 'failed'
    assert result['outputs']['evidence']['artifact_id']


@pytest.mark.parametrize('name,cap,inputs,grants', [
    ('evidence', 'query', {}, []),
    ('engine_inspector', 'verify_effective_config', {'image': {'tag': 'test:mutable'}, 'env': {}}, ['process.exec']),
])
def test_missing_grant_denied(setup, tmp_path, name, cap, inputs, grants):
    result = call(tmp_path, name, cap, inputs, grants)
    assert result['state'] in {'blocked', 'failed'} and result['reason'] == 'DENIED', result
    assert not setup[1].exists()


def test_preflight_flags_and_id_cache(setup, tmp_path, monkeypatch):
    inputs = {'image': {'tag': 'test:mutable'}, 'tool': 'llama-completion', 'argv': ['-m', 'model', '--cache-ram=4']}
    result = call(tmp_path, 'engine_inspector', 'preflight', inputs, ['process.exec', 'gpu.use'])
    assert result['state'] == 'failed' and result['reason'] == 'UNSUPPORTED_FLAG', result
    assert result['outputs']['unsupported_flags'] == ['--cache-ram']
    inputs['argv'] = ['-n', '1', '--temp=0']
    assert call(tmp_path, 'engine_inspector', 'preflight', inputs, ['process.exec', 'gpu.use'])['state'] == 'succeeded'
    log = setup[1]
    assert sum(json.loads(row)[0] == 'run' for row in log.read_text().splitlines()) == 1
    monkeypatch.setenv('FAKE_IMAGE_HEX', 'b')
    assert call(tmp_path, 'engine_inspector', 'preflight', inputs, ['process.exec', 'gpu.use'])['state'] == 'succeeded'
    assert sum(json.loads(row)[0] == 'run' for row in log.read_text().splitlines()) == 2
    assert len(list((setup[0] / 'preflight').glob('*.txt'))) == 2


def test_catalog_factory_capsules(tmp_path):
    catalog = Catalog([CCS, CCS / 'expert_streaming/components'], tmp_path / 'catalog')
    rows = catalog.scan()
    assert not catalog.errors
    by_id = {row['cc']: row for row in rows}
    assert len(rows) == len(by_id)
    assert set(by_id) == {'observability.build_runtime_event_recorder', 'placement.build_weight_placement_planner', 'engine.build_expert_weight_cache', 'engine.build_expert_residency_preloader', 'routing.build_expert_demand_predictor', 'engine.build_batch_layout_mapper', 'engine.expert_weight_residency_builder', 'engine.expert_weight_streaming_builder', 'engine.performance_baseline', 'engine.expert_streaming', 'engine.strata_verified_drafting', 'engine.strata_prefill_chunk', 'engine.strata_prefill_workbench', 'engine.strata_throughput_workbench', 'engine.expert_cache_lab', 'engine.ssd_streaming_lab', 'engine.heterogeneous_placement_lab', 'engine.precision_lab', 'engine.kv_reuse_lab', 'engine.serving_scheduler_lab', 'factory.methodology_transfer_lab', 'engine.memory_residency_lab', 'engine.gpu_kernel_lab', 'factory.branch_workbench', 'factory.cc_workflow_lab', 'factory.evidence_digest_lab', 'factory.numerical_investigation_lab', 'factory.source_workbench', 'factory.capped_runner', 'analysis.expert_routing_profile', 'factory.spark_gap_analysis', 'analysis.request_fault_io', 'analysis.quant_kernel_profile', 'analysis.cache_size_pareto', 'analysis.expert_prefetch_readiness',
                          'weights.build_weight_pack_compiler', 'weights.build_muse_nvfp4_reader',
                          'weights.build_checkpoint_reader', 'backend.build_cpu_weight_repack', 'weights.build_expert_precision_bank', 'tool.expert_precision_pack', 'engine.build_host_expert_store', 'memory.build_prefix_state_cache', 'backend.build_quantized_matmul_kernel', 'memory.build_sequence_kv_cache', 'decode.build_speculative_decoder', 'memory.build_workspace_allocator',
                          'weights.build_expert_scale_wiring', 'engine.size_prefill_batch', 'engine.build_expert_fill', 'eval.paired_accuracy', 'mimo.moe_specialist'} | {'factory.' + name for name in NAMES + ['methodology_ab','methodology_diagnosis','methodology_out_of_core','methodology_ablation','methodology_followup','lab_lifecycle','standard_benchmark','deep_profile','engine_factory_loop','expert_prediction','methodology_hypothesis','inference_lab','cc_qualification'] + ['components.' + n for n in ['mmap_advice', 'router_prefetch', 'expert_fill', 'expert_pregate', 'thread_names', 'expert_readiness', 'inflight_join', 'phase_stats']]}
    assert set(by_id['factory.engine_inspector']['capabilities']) == {
        'inspect', 'inspect_strata', 'measure_executable', 'preflight', 'verify_effective_config',
        'verify_executable', 'verify_source'}
    assert 'factory.source_workbench' in by_id
    assert set(by_id['factory.source_workbench']['capabilities']) == {'inspect', 'read', 'write', 'edit', 'localcommit', 'verify_change'}
    assert set(by_id['factory.builder']['capabilities']) == {'submit', 'status', 'cancel', 'result', 'verify_build', 'inspect_checkout'}
    assert set(by_id['factory.lab_client']['capabilities']) == {
        'submit', 'status', 'cancel', 'result', 'ab_submit', 'ab_status', 'ab_result', 'intake', 'check',
    }
    assert set(by_id['factory.lab_manager']['capabilities']) == {
        'source_bundle', 'release', 'draft_task', 'compose', 'send', 'status', 'cancel', 'ask', 'reply', 'report', 'check',
    }
    assert set(by_id['factory.node_check']['capabilities']) == {'start', 'status'}
    assert set(by_id['factory.evidence']['capabilities']) == {
        'query', 'read', 'publish', 'plan_get', 'plan_next', 'plan_patch', 'check',
    }
    for cc in ('factory.lab_client', 'factory.lab_manager', 'factory.evidence'):
        capabilities = by_id[cc]['capabilities']
        assert capabilities['check']['audience'] == 'checker'
        assert all(cap['audience'] in ('actor', 'both') for name, cap in capabilities.items() if name != 'check')
    component = by_id['factory.components.expert_fill']
    assert component['material_kinds']['component'] == 'component'
    assert component['material_audiences']['component'] == 'both'
    from jiuwenswarm.factory.job_packages import ROUTES
    assert set(by_id['engine.strata_prefill_workbench']['capabilities']) == set(ROUTES['engine.strata_prefill_workbench'])
    assert set(by_id['factory.cc_qualification']['capabilities']) == {'inspect_package','verify_unit','assess_admission'}
    assert set(by_id['factory.inference_lab']['capabilities']) == set(ROUTES['factory.inference_lab'])
    assert set(by_id['factory.integration_skill']['capabilities']) == set(ROUTES['factory.integration_skill'])


def test_actor_catalog_preserves_visible_roles_and_refuses_checker_entries(store, tmp_path):
    from jiuwenswarm.factory.node_worker import actor_catalog

    catalog = actor_catalog([CCS], store.home / 'ccstore', ['process.exec'], tmp_path, store.home, 't')
    by_id = {row['cc']: row for row in catalog.scan()}
    row = by_id['engine.expert_cache_lab']
    assert row['material_kinds']['component'] == 'component'
    assert row['material_kinds']['integration'] == 'skill'
    assert row['material_audiences']['component'] == 'both'
    assert row['capabilities']['replay']['audience'] == 'actor'
    assert 'checker' not in row['materials']
    assert 'checker' not in row['material_audiences']
    assert 'check' not in row['capabilities']
    with pytest.raises(CCError, match='checker'):
        catalog.material(row['cc'], 'checker')
    with pytest.raises(CCError, match='check'):
        catalog.host.call(row['release'], 'check', {})


def test_actor_capsules_admit_registered_and_tool_artifacts_without_reviewer_credentials(store, tmp_path, monkeypatch):
    from jiuwenswarm.ccv2.ccv2 import file_sha
    from jiuwenswarm.factory.node_worker import actor_catalog

    package = tmp_path / 'ccs' / 'artifact_fixture'
    package.mkdir(parents=True)
    (package / 'cc.yaml').write_text(json.dumps({
        'cc': '2', 'id': 'factory.artifact_fixture', 'version': '1.0.0',
        'materials': {'roles': {'path': 'roles.json'}},
        'bindings': {'default': {'kind': 'native', 'command': ['{python}', '{bundle}/run.py']}},
        'capabilities': {
            'create': {'does': 'Produce a fixture artifact', 'takes': {}, 'gives': {'file': 'artifact'},
                       'needs': ['python'], 'changes': ['process.exec']},
            'read': {'does': 'Read a fixture artifact', 'takes': {'file': 'artifact'}, 'gives': {'result': 'json'},
                     'needs': ['python'], 'changes': ['process.exec']},
        },
    }), encoding='utf-8')
    (package / 'roles.json').write_text(json.dumps(dict(
        format='factory-roles/2', materials={},
        capabilities={key: {'for': 'actor', 'kind': 'tool'} for key in ('create', 'read')})), encoding='utf-8')
    (package / 'run.py').write_text('''import json
import os
from pathlib import Path
import sys

request = json.load(sys.stdin)
if request['capability'] == 'create':
    (Path(request['output_dir']) / 'fixture.txt').write_text('tool artifact')
    outputs = {'file': {'path': 'fixture.txt'}}
else:
    text = Path(request['inputs']['file']['path']).read_text()
    review_env = [key for key in ('FACTORY_REVIEW_API_KEY', 'FACTORY_REVIEW_API_KEY_FILE', 'FACTORY_REVIEW_CMD',
                                  'FACTORY_REVIEW_OPENAI_BASE_URL')
                  if key in os.environ]
    outputs = {'result': {'text': text, 'review_env': review_env}}
print(json.dumps({'outcome': 'ok', 'outputs': outputs}))
''', encoding='utf-8')
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    inside, outside = workspace / 'registered.txt', tmp_path / 'foreign.txt'
    inside.write_text('registered artifact')
    outside.write_text('another file')
    for key in ('FACTORY_REVIEW_API_KEY', 'FACTORY_REVIEW_API_KEY_FILE', 'FACTORY_REVIEW_CMD',
                'FACTORY_REVIEW_OPENAI_BASE_URL'):
        monkeypatch.setenv(key, 'fixture-value')
    catalog = actor_catalog([package.parent], store.home / 'ccstore', ['process.exec'], workspace, store.home, 't')
    release = catalog.release_for('factory.artifact_fixture')

    foreign = {'uri': outside.as_uri(), 'sha256': file_sha(outside)}
    prior_host = Host(store.home / 'ccstore', resources=catalog.host.resources, session_grants=['process.exec'])
    old = prior_host.call(release, 'read', {'file': foreign}, key='old-unscoped-call')
    assert old['state'] == 'succeeded', old
    for key in ('new-scoped-call', 'old-unscoped-call'):
        with pytest.raises(CCError, match='Use cc_artifact') as blocked:
            catalog.host.call(release, 'read', {'file': foreign}, key=key)
        assert blocked.value.code == 'ARTIFACT_NOT_REGISTERED'
    registered = catalog.host.put_artifact(catalog.workspace_file(str(inside)))
    created = catalog.host.call(release, 'create', {})
    assert created['state'] == 'succeeded', created
    for ref, text in [(registered, 'registered artifact'), (created['outputs']['file'], 'tool artifact')]:
        read = catalog.host.call(release, 'read', {'file': ref})
        assert read['outputs']['result'] == {'text': text, 'review_env': []}
    assert catalog.host.native_environment('factory.node_check', 'start')['FACTORY_REVIEW_API_KEY'] == 'fixture-value'


def test_lab_unknown_attempt_is_not_found(setup, tmp_path):
    result = call(tmp_path, 'lab_client', 'status', {'attempt_id': 'not-yet'}, ['process.exec'])
    assert result['state'] == 'failed' and result['reason'] == 'NOT_FOUND', result


def test_inspect_checkout_and_source_containment(setup, tmp_path):
    from jiuwenswarm.factory.inspector import dispatch
    home, _ = setup
    import subprocess
    source = tmp_path / 'independent-source'
    subprocess.run(['git','init','-q',str(source)],check=True)
    (source/'README.md').write_text('Independent source fixture, no borrowed Git objects.')
    subprocess.run(['git','-C',str(source),'add','README.md'],check=True)
    subprocess.run(['git','-C',str(source),'-c','user.name=Factory fixture','-c','user.email=factory@example.invalid','commit','-qm','fixture'],check=True)
    with Store(home) as store:
        result = dispatch(store.scoped('task'), 'task', 'inspector.inspect', {
            'inputs': {'source': 'workspace', 'subpath': '.'},
            'resources': {'workspace': {'kind': 'workspace', 'path': str(source)}}})
        assert result['outcome'] == 'ok', result
        assert len(result['outputs']['source']['commit']) == 40
        assert isinstance(result['outputs']['source']['dirty'], bool)
        assert isinstance(result['outputs']['source']['applied_patches'], list)
        assert result['outputs']['host']['docker'] is True
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    host = Host(tmp_path / 'inspect-host', resources={'workspace': {'kind': 'workspace', 'path': str(workspace)}},
                session_grants=['workspace.read', 'process.exec'])
    result = host.call(host.prepare(CCS / 'engine_inspector'), 'inspect', {'source': 'workspace', 'subpath': '..'})
    assert result['state'] == 'failed' and result['reason'] == 'INVALID_INPUT'
    assert result['outputs']['evidence']['observation_id']


def test_probe_timeout_removes_only_owned_container(setup, monkeypatch, tmp_path):
    from jiuwenswarm.factory.inspector import Inspector, InspectionError
    monkeypatch.setenv('FAKE_MODE', 'timeout')
    inspector = Inspector(tmp_path)
    with pytest.raises(InspectionError) as error:
        inspector.container('sha256:' + 'a' * 64, 'llama-completion', ['-n', '1'], timeout=.2)
    assert error.value.code == 'TIMEOUT'
    calls = [json.loads(row) for row in setup[1].read_text().splitlines()]
    run = calls[0]
    name = run[run.index('--name') + 1]
    assert name.startswith('factory-inspector-')
    assert calls[-1] == ['rm', '-f', name]
