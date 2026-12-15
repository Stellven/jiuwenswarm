"""Release-gate regressions. All deployments, measurements and authorities here are fixtures."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
from urllib.parse import urlsplit

from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
import pytest

from deploy.factory.release_gate.browser import _verify_identity, run_journey
from jiuwenswarm.factory.release_gate import deployment as release_deployment
from jiuwenswarm.factory.release_gate.campaigns import ReleaseCampaigns, lease
from jiuwenswarm.factory.release_gate.contract import (
    CAP, CELLS, MODEL, RELEASE, RUNS, SHAPE, TARGET, GateError, campaign_id, prompt, validate_submission, wave_scope,
    workload,
)
from jiuwenswarm.factory.release_gate.evidence import delivery_scope, release_receipt, rsi_decision, wave_evidence

SHA = 'a' * 40
TREE = 'b' * 40
NEWER = 'c' * 40
DIGEST = 'e' * 64
CID = campaign_id(SHA)
WAVE = f'gui-wave-{CID}-iter1'
ORIGIN = 'http://cockpit.test'
ROOT = Path(__file__).resolve().parents[2]
DIST = Path(os.environ.get('BLUEZONE_TEST_DIST', ROOT / release_deployment.FRONTEND / 'dist'))
LOCK_SHA256 = hashlib.sha256((ROOT / release_deployment.LOCKFILE).read_bytes()).hexdigest()
SOURCE = {'executor_sha': SHA, 'source_tree': TREE}
BUILD_RECEIPT = {
    'schema': 'factory.bluezone-frontend-build/1', 'approved_sha': SHA,
    'source_before': SOURCE, 'source_after': SOURCE, 'frontend_sha256': DIGEST,
    'package_lock_sha256': LOCK_SHA256, 'node_version': 'v24.13.0', 'npm_version': '11.6.2',
    'install_command': ['npm', 'ci', '--offline', '--include=dev', '--no-audit', '--no-fund'],
    'build_command': ['npm', 'run', 'build'],
}
IDENTITY = {'m2_sha': SHA, **SOURCE, 'frontend_sha256': DIGEST, 'frontend_build': BUILD_RECEIPT, **workload()}
PIN = release_deployment.deployment_pin(IDENTITY)
TOKEN = 'private-controlled-test-credential'
LINEAGE = {'intent_id': 'intent-20261214T000000Z-aaaaaa', 'plan_id': 'plan-20261214T000000Z-bbbbbb',
           'run_id': 'c' * 24, 'task_id': 'offline-fixture', 'contract_sha256': DIGEST, 'graph_sha256': DIGEST}
REQUEST = json.loads(Path(__file__).with_name('fixtures').joinpath('bluezone-release-request.json').read_text())


def _write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding='utf-8')


@pytest.fixture
def release_build_checkout(tmp_path, monkeypatch):
    root = tmp_path / 'checkout'
    frontend = root / release_deployment.FRONTEND
    frontend.mkdir(parents=True)
    (root / '.gitignore').write_text('dist/\nnode_modules/\nlocal-input.txt\n')
    (root / release_deployment.LOCKFILE).write_text('{"lockfileVersion":3}\n')
    (frontend / 'approved.txt').write_text('approved source')
    subprocess.run(['git', 'init', '-q', str(root)], check=True)
    subprocess.run(['git', '-C', str(root), 'add', '.'], check=True)
    subprocess.run(['git', '-C', str(root), '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
                    'commit', '-qm', 'Approved source'], check=True)
    sha = subprocess.check_output(['git', '-C', str(root), 'rev-parse', 'HEAD'], text=True).strip()
    (frontend / 'local-input.txt').write_text('ignored local input')

    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    node = bin_dir / 'node'
    node.write_text('#!/bin/sh\n[ "$1" = "--version" ] && printf "v24.13.0\\n"\n')
    node.chmod(0o755)
    npm = bin_dir / 'npm'
    npm.write_text(f"""#!{sys.executable}
import os
from pathlib import Path
import sys

assert os.environ['npm_config_globalconfig'] != os.environ['npm_config_userconfig']
args = sys.argv[1:]
if args == ['--version']:
    print('11.6.2')
elif args == ['ci', '--offline', '--include=dev', '--no-audit', '--no-fund']:
    assert Path('package-lock.json').is_file()
    assert not Path('local-input.txt').exists()
    assert not Path('node_modules').exists()
    assert not Path('dist').exists()
    Path('node_modules').mkdir()
elif args == ['run', 'build']:
    assert Path('node_modules').is_dir()
    assert list(Path('dist').iterdir()) == []
    Path('dist/index.html').write_bytes(Path('approved.txt').read_bytes())
else:
    sys.exit('unexpected npm command')
""")
    npm.chmod(0o755)
    monkeypatch.setenv('PATH', str(bin_dir) + os.pathsep + os.environ['PATH'])
    monkeypatch.setattr(release_deployment, 'ROOT', root)
    return root, sha, npm


def test_build_and_seal_binds_approved_source_and_assets(release_build_checkout, tmp_path, monkeypatch, capsys):
    root, sha, _ = release_build_checkout
    output = tmp_path / 'release'
    monkeypatch.setattr(sys, 'argv', ['deployment', '--sha', sha, '--output', str(output),
                                    '--npm-cache', str(tmp_path / 'cache')])
    release_deployment.main()
    manifest_path = output / 'manifest.json'
    assert capsys.readouterr().out.strip() == str(manifest_path)
    monkeypatch.setenv('FACTORY_BLUEZONE_RELEASE_MANIFEST', str(manifest_path))
    dist = output / 'dist'
    assert (dist / 'index.html').read_text() == 'approved source'
    identity = release_deployment.deployment(dist)
    assert identity == release_deployment.deployment()
    expected_digest = hashlib.sha256(b'index.html\0' + hashlib.sha256(b'approved source').digest()).hexdigest()
    tree = subprocess.check_output(['git', '-C', str(root), 'rev-parse', 'HEAD^{tree}'], text=True).strip()
    lock_sha256 = hashlib.sha256((root / release_deployment.LOCKFILE).read_bytes()).hexdigest()
    source = {'executor_sha': sha, 'source_tree': tree}
    assert identity == {
        **source, 'frontend_sha256': expected_digest, 'frontend_build': {
            **BUILD_RECEIPT, 'approved_sha': sha, 'source_before': source, 'source_after': source,
            'frontend_sha256': expected_digest, 'package_lock_sha256': lock_sha256,
        },
    }
    assert _verify_identity({**identity, 'm2_sha': sha, **workload()},
                            sha, release_deployment.deployment_pin(identity))['frontend_build'] == identity['frontend_build']
    second = release_deployment.build_and_seal(sha, tmp_path / 'repeat', tmp_path / 'cache')
    assert second.read_bytes() == manifest_path.read_bytes()
    assert not (root / release_deployment.FRONTEND / 'dist').exists()


@pytest.mark.parametrize('case', ['wrong_sha', 'short_sha', 'dirty', 'ignored_dist', 'existing_output', 'legacy_cli',
                                  'install_writes_dist', 'build_changes_source'])
def test_build_and_seal_refuses_untrusted_inputs(release_build_checkout, tmp_path, monkeypatch, case):
    root, sha, npm = release_build_checkout
    output = tmp_path / 'release'
    frontend = root / release_deployment.FRONTEND
    if case == 'legacy_cli':
        monkeypatch.setattr(sys, 'argv', ['deployment', str(frontend / 'dist'), str(output / 'manifest.json')])
        with pytest.raises(SystemExit, match='2'):
            release_deployment.main()
    else:
        if case == 'dirty':
            (frontend / 'approved.txt').write_text('changed source')
        if case == 'ignored_dist':
            (frontend / 'dist').mkdir()
            (frontend / 'dist/index.html').write_text('old SHA')
        if case == 'existing_output':
            (output / 'dist').mkdir(parents=True)
            (output / 'dist/index.html').write_text('old SHA')
        if case == 'install_writes_dist':
            npm.write_text(npm.read_text().replace("Path('node_modules').mkdir()", "Path('dist').mkdir()"))
        if case == 'build_changes_source':
            npm.write_text(npm.read_text().replace(
                "Path('dist/index.html').write_bytes", "Path('approved.txt').write_text('changed')\n"
                "    Path('dist/index.html').write_bytes"))
        requested = {'wrong_sha': '0' * 40, 'short_sha': sha[:8]}.get(case, sha)
        with pytest.raises((ValueError, FileExistsError)):
            release_deployment.build_and_seal(requested, output, tmp_path / 'cache')
    assert not (output / 'manifest.json').exists()


@pytest.mark.parametrize('case', ['legacy', 'no_receipt', 'changed_tree', 'changed_lock', 'changed_digest',
                                  'missing_tool_version', 'changed_build_command', 'changed_assets', 'other_dist'])
def test_runtime_refuses_unverified_frontend(release_build_checkout, tmp_path, monkeypatch, case):
    _, sha, _ = release_build_checkout
    output = tmp_path / 'release'
    path = release_deployment.build_and_seal(sha, output, tmp_path / 'cache')
    monkeypatch.setenv('FACTORY_BLUEZONE_RELEASE_MANIFEST', str(path))
    manifest = json.loads(path.read_bytes())
    identity = manifest['identity']
    receipt = identity['frontend_build']
    dist = output / 'dist'
    if case == 'legacy':
        manifest = {'dist': str(dist), 'identity': {key: value for key, value in identity.items()
                                                   if key != 'frontend_build'}}
    if case == 'no_receipt':
        del identity['frontend_build']
    if case == 'changed_tree':
        receipt['source_after']['source_tree'] = TREE
    if case == 'changed_lock':
        receipt['package_lock_sha256'] = DIGEST
    if case == 'changed_digest':
        receipt['frontend_sha256'] = DIGEST
    if case == 'missing_tool_version':
        del receipt['npm_version']
    if case == 'changed_build_command':
        receipt['build_command'] = ['unexpected', 'build']
    if case == 'changed_assets':
        (dist / 'index.html').write_text('old SHA')
    if case == 'other_dist':
        dist = tmp_path / 'other'
        dist.mkdir()
        (dist / 'index.html').write_text('approved source')
    _write(path, manifest)
    with pytest.raises(GateError, match='deployment_unverified'):
        release_deployment.deployment(dist)


def test_browser_checks_build_provenance_against_the_pinned_lock():
    assert _verify_identity(IDENTITY, SHA, PIN) == IDENTITY
    changed = {**IDENTITY, 'frontend_build': {**BUILD_RECEIPT, 'package_lock_sha256': DIGEST}}
    with pytest.raises(GateError, match='deployment_unverified'):
        _verify_identity(changed, SHA, PIN)
    without_receipt = {key: value for key, value in IDENTITY.items() if key != 'frontend_build'}
    with pytest.raises(GateError, match='deployment_unverified'):
        _verify_identity(without_receipt, SHA, PIN)


def test_browser_requires_the_full_submit_identity(monkeypatch):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from unittest.mock import Mock

    from playwright import sync_api

    from deploy.factory.release_gate.browser import _submit

    monkeypatch.setattr(sync_api, 'expect', Mock())
    page = Mock()
    response = Mock()
    page.expect_response.return_value = nullcontext(SimpleNamespace(value=response))
    response.ok = True
    response.request.post_data_json = REQUEST
    body = {**REQUEST, 'campaign_id': CID, 'execution_mode': 'live', 'release_gate': IDENTITY}
    response.json.return_value = body
    _submit(page, ORIGIN, SHA, IDENTITY, lambda: None)
    response.json.return_value = {**body, 'release_gate': {**IDENTITY, 'frontend_sha256': '0' * 64}}
    with pytest.raises(GateError, match='live_campaign_identity_missing'):
        _submit(page, ORIGIN, SHA, IDENTITY, lambda: None)


def test_fixed_matrix_request_and_legacy_profiles():
    from jiuwenswarm.factory.variant_matrix import parse_dimension_shape

    validate_submission(REQUEST)
    assert REQUEST['prompt'] == prompt()
    assert REQUEST['dimension_shape'] == SHAPE == {'C': 8, 'D': 1, 'R': 8}
    assert len(CELLS) == len(set(CELLS)) == CAP == 64
    assert all(cell[1] == 1 for cell in CELLS)
    for shape in ({'C': 8, 'D': 2, 'R': 4}, {'C': 16, 'D': 1, 'R': 8}):
        assert parse_dimension_shape(shape) == shape
        with pytest.raises(GateError, match='release_request_mismatch'):
            validate_submission({**REQUEST, 'dimension_shape': shape})
    with pytest.raises(GateError, match='release_request_mismatch'):
        validate_submission({**REQUEST, 'kv_cache': 'q8_0'})
    old = {key: value for key, value in IDENTITY.items() if key != 'evidence_schema'}
    with pytest.raises(GateError, match='workload_pin_mismatch'):
        _verify_identity(old, SHA, PIN)


def fake_measurement(directory, *, flat=False, disqualification=None, admitted_count=CAP):
    """Offline-only artifacts exercising the same wire format as the managed wave."""
    from jiuwenswarm.factory.release_gate.ontology import MANIFEST, PACK, _digest

    gpus = [f'GPU-{num}2345678-1234-1234-1234-123456789abc' for num in (1, 2)]
    candidate_id = WAVE + '-1'
    scope = wave_scope(IDENTITY, CID)
    pins = {'stock': DIGEST, 'model': MODEL['sha256']}
    binary_sha = 'd' * 64
    revision = '1' * 40
    base = 'stock-q4-k-m'
    def measurement(candidate, role, rates):
        rows = [{'gpu': gpu, 'decode_tok_s': rate, 'parity': True, 'vram_peak_mib': 100,
                 'ttft_p95_ms': 4, 'itl_p95_ms': 6} for gpu, rate in zip(gpus, rates, strict=True)]
        return {'id': candidate, 'role': role, 'parity': True, 'stage1_ok': True,
                'quant': MODEL['quant'], 'decode_tok_s': sum(rates) / 2,
                'gpu_results': {'tier1': rows, 'tier2': rows}}
    candidate = measurement(candidate_id, 'candidate', (95, 101) if flat else (105, 107))
    if disqualification == 'parity':
        candidate['parity'] = False
    elif disqualification == 'unpaired':
        candidate['gpu_results']['tier2'] = candidate['gpu_results']['tier2'][:1]
    board = [measurement(base, 'baseline', (100, 100))]
    cells = {f'deliver_{cell}': cell for cell in range(1, CAP + 1)}
    contract = directory / LINEAGE['intent_id'] / 'contract.yaml'
    graph = directory / LINEAGE['plan_id'] / 'graph.json'
    _write(contract, {'fixture': True})
    _write(graph, {
        'nodes': [{'node_id': node, 'kind': 'deliver'} for node in cells],
        'delivery_routes': [{'deliver_node_id': node, 'delivery_mode': 'source_only', 'pack_id': PACK,
                             'pack_manifest_sha256': _digest(MANIFEST)} for node in cells],
    })
    batch = {**LINEAGE, 'batch_id': WAVE + '-batch1', 'cells': cells,
             'contract_sha256': hashlib.sha256(contract.read_bytes()).hexdigest(),
             'graph_sha256': hashlib.sha256(graph.read_bytes()).hexdigest(), 'admitted': []}
    deliveries = []
    binding = None
    if disqualification != 'stock_only':
        board.append(candidate)
        batch['admitted'] = [f'deliver_{cell}' for cell in range(1, admitted_count + 1)]
        source = {'base_commit': revision, 'head_tree': '2' * 40}
        row = {'combo_id': candidate_id, 'quant': MODEL['quant'], 'node_id': 'deliver_1',
               'batch_id': batch['batch_id'], 'package_id': 'fixture-package', 'bundle_sha256': DIGEST,
               'executable_sha256': binary_sha, 'source': source}
        binding = delivery_scope(scope, batch, row)
        deliveries.append(dict(row, release_scope=binding))
        _write(directory / 'builds' / f'{candidate_id}.json',
               dict(source, status='succeeded', image_built=False, release_scope=binding, executable_sha256=binary_sha))
    for row in board:
        stock = row['id'] == base
        for tier, results in row['gpu_results'].items():
            _write(directory / 'lab' / f"{row['id']}-{tier}.json", {
                'scope': scope, 'delivery': None if stock else binding,
                'executable_sha256': DIGEST if stock else binary_sha, 'input_sha256': pins,
                'id': row['id'], 'tier': int(tier[-1]), 'results': results,
            })
    _write(directory / 'wave-request.json', dict(REQUEST, release_gate=IDENTITY, campaign_id=CID,
                                                wave_id=WAVE, iteration=1))
    _write(directory / 'wave-handoff.json', {
        'campaign_id': WAVE, 'continuous_campaign_id': CID, 'target_profile': TARGET,
        'release_gate': IDENTITY, 'scope': scope, 'dimension_shape': SHAPE,
        'counts': {'planned': CAP, 'admitted': len(batch['admitted']), 'distinct': len(deliveries)},
        'deliveries': deliveries,
        'gpu_ids': gpus, 'vram_limit_mib': 16376, 'pipeline': [batch], 'engine_revision': revision,
        'accounting': {'scheduler_observed_tokens': 32, 'cost_usd': None},
    })
    _write(directory / f'{WAVE}-leaderboard.json',
           {'campaign_id': WAVE, 'target': TARGET, 'scope': scope, 'results': board})
    _write(directory / 'lab/inputs.json', {
        'sha256': pins, 'quant': MODEL['quant'], 'kv': MODEL['kv'], 'scope': scope, 'execution_mode': 'live',
        'model_size': MODEL['size'], 'campaign_id': WAVE, 'gpu_ids': gpus,
    })
    return wave_evidence(directory, IDENTITY, CID)


def test_restart_only_recovers_owned_campaign_after_worker_lease(tmp_path):
    store = ReleaseCampaigns(tmp_path)
    store.save({'release_gate': IDENTITY, 'status': 'running', 'campaign_id': CID})
    with lease(tmp_path / '.gui-wave.lock'):
        assert store.read(SHA)['status'] == 'running'
        with pytest.raises(GateError, match='campaign_busy'):
            with lease(tmp_path / '.gui-wave.lock'):
                pytest.fail('A second owner acquired the worker lease')
    assert store.read(SHA)['release_error'] == 'campaign_interrupted'


def test_failed_evidence_and_paired_flat(tmp_path):
    wave = tmp_path / WAVE
    evidence = fake_measurement(wave, flat=True)
    receipt = release_receipt(evidence, SHA)
    assert receipt['state'] == 'pending'
    assert receipt['reason'] == 'rsi_decision_missing'
    assert (wave / 'release-rsi-handoff.json').is_file()
    for mutation, reason in (
        ({'mode': 'declarative'}, 'live_campaign_identity_missing'),
        ({'identity': {**IDENTITY, 'executor_sha': NEWER}}, 'deployment_sha_mismatch'),
        ({'identity': {**IDENTITY, 'model': {**MODEL, 'kv': {'k': 'q8', 'v': 'f16'}}}}, 'workload_pin_mismatch'),
        ({'counts': {'planned': 65, 'admitted': 1, 'distinct': 1}}, 'candidate_cap_invalid'),
        ({'counts': {'planned': 64, 'admitted': 65, 'distinct': 1}}, 'candidate_cap_invalid'),
        ({'counts': {'planned': 64, 'admitted': 2, 'distinct': 1}}, 'candidate_cap_invalid'),
        ({'iteration': 2}, 'live_campaign_identity_missing'),
    ):
        with pytest.raises(GateError, match=reason):
            release_receipt({**evidence, **mutation}, SHA)


@pytest.mark.parametrize('flat', [False, True])
def test_incomplete_admission_preserves_measurement_without_passing(tmp_path, flat):
    wave = tmp_path / WAVE
    evidence = fake_measurement(wave, flat=flat, admitted_count=63)
    receipt = release_receipt(evidence, SHA)
    assert receipt['state'] == 'failed'
    assert receipt['reason'] == 'candidate_admission_incomplete'
    assert receipt['counts'] == {'planned': CAP, 'admitted': 63, 'distinct': 1}
    assert receipt['coverage']['admitted'] == list(range(1, 64))
    assert receipt['coverage']['paired'] == [1]
    assert receipt['candidate_decode_tok_s'] == evidence['candidate_decode_tok_s']
    assert not (wave / 'release-rsi-handoff.json').exists()


@pytest.mark.parametrize('artifact,field,value', [
    ('wave-request.json', 'dimension_shape', {'C': 8, 'D': 2, 'R': 4}),
    ('wave-request.json', 'prompt', 'Changed prompt'),
    ('wave-request.json', 'iteration', 2),
    ('lab/inputs.json', 'execution_mode', 'mock'),
    (f'builds/{WAVE}-1.json', 'head_tree', '3' * 40),
    (f'lab/{WAVE}-1-tier2.json', 'scope', {'wave_id': f'{WAVE}0'}),
    (f'lab/{WAVE}-1-tier2.json', 'delivery', {'task_id': 'some-other-task'}),
    ('wave-handoff.json', 'counts', {'planned': 64, 'admitted': 2, 'distinct': 1}),
    ('wave-handoff.json', 'deliveries', 'duplicate'),
    ('wave-handoff.json', 'pipeline', 'duplicate_cell'),
    (f'{WAVE}-leaderboard.json', 'results', 'duplicate'),
])
def test_mismatched_native_evidence_fails_closed(tmp_path, artifact, field, value):
    wave = tmp_path / WAVE
    fake_measurement(wave)
    path = wave / artifact
    data = json.loads(path.read_text())
    if value == 'duplicate':
        data[field].append(data[field][-1])
    elif value == 'duplicate_cell':
        data[field][0]['cells']['deliver_2'] = 1
    else:
        data[field] = value
    _write(path, data)
    with pytest.raises(GateError):
        wave_evidence(wave, IDENTITY, CID)
    assert json.loads(path.read_text()) == data


@pytest.mark.parametrize('disqualification', ['stock_only', 'parity', 'unpaired'])
def test_wave_requires_a_paired_parity_qualified_candidate(tmp_path, disqualification):
    wave = tmp_path / WAVE
    with pytest.raises(GateError, match='candidate_measurement_missing') as failure:
        fake_measurement(wave, disqualification=disqualification)
    assert failure.value.state == 'failed'
    assert not (wave / 'release-rsi-handoff.json').exists()


def test_rsi_acceptance_cannot_promote_baseline_only_receipt(tmp_path):
    evidence = fake_measurement(tmp_path / WAVE, flat=True)
    decision = {'receipt_sha256': DIGEST, 'decision_sha256': DIGEST, 'disposition': 'accept_flat'}
    assert release_receipt(evidence, SHA, rsi=decision)['state'] == 'passed'
    evidence.update(candidate_id=None, candidate_decode_tok_s=None)
    with pytest.raises(GateError, match='candidate_measurement_missing') as failure:
        release_receipt(evidence, SHA, rsi=decision)
    assert failure.value.state == 'failed'


@pytest.mark.parametrize('decision,expected', [('accept_flat', 'passed'), ('reject', 'failed')])
def test_rsi_decision_uses_verified_handoff_and_native_journal(tmp_path, decision, expected):
    wave = tmp_path / WAVE
    evidence = fake_measurement(wave, flat=True)
    ops = tmp_path / 'ops'
    journal = ops / 'controller/journal.sqlite'
    package = ROOT / 'packages/software-factory-rsi'
    node = os.environ.get('RSI_TEST_NODE', 'node')
    init = [node, str(package / 'rsi/cli/index.js'), 'init', '--factory', str(ROOT),
            '--workspace', str(journal.parent)]
    subprocess.run(init, check=True, capture_output=True)
    assert rsi_decision(journal, evidence) is None
    command = [node, str(package / 'operations/bluezone-release.mjs'), str(wave), SHA, decision]
    env = dict(os.environ, RSI_OPERATIONS_DIR=str(ops), RSI_BLUEZONE_RELEASE_PYTHON=sys.executable)
    tampered = [*command[:3], NEWER, decision]
    assert subprocess.run(tampered, env=env, capture_output=True).returncode != 0
    assert rsi_decision(journal, evidence) is None
    for _ in range(2):
        subprocess.run(command, check=True, env=env, capture_output=True)
    receipt = release_receipt(evidence, SHA, rsi=rsi_decision(journal, evidence))
    assert receipt['state'] == expected
    assert receipt['rsi']['disposition'] == decision
    assert rsi_decision(journal, {**evidence, 'rsi_handoff_sha256': '0' * 64}) is None


def test_release_ontology_grounds_the_exact_q4_artifact(tmp_path):
    import yaml
    from jiuwenswarm.factory.ai_planner import admit_contract
    from jiuwenswarm.factory.release_gate.ontology import PACK, prepare_ontology, verify_contract, verify_plan

    ontology = tmp_path / 'ontology'
    prepare_ontology(ROOT / 'system-ontology', ontology)
    work = tmp_path / 'work'
    compiler = [sys.executable, '-B', str(ontology / 'compiler/intent_compile.py')]
    subprocess.run([
        *compiler, 'ground', '--text', prompt(),
        '--target', TARGET, '--ontology', str(ontology), '--out-dir', str(work),
        '--delivery-mode', 'source_only', '--delivery-count', '1', '--revision', '1' * 40,
    ], check=True, capture_output=True)
    ground = yaml.safe_load((work / 'ground.yaml').read_text())
    grounding = ground['grounding']
    assert grounding['model']['pack_id'] == PACK
    assert grounding['model']['quant'] == MODEL['quant']
    assert grounding['model']['files'] == [
        {'name': MODEL['filename'], 'size': MODEL['size'], 'sha256': MODEL['sha256']},
    ]
    assert grounding['delivery']['max_deliveries'] == 1
    fixture = Path(__file__).with_name('fixtures') / 'bluezone-source-only.decision.yaml'
    decision = yaml.safe_load(fixture.read_text().replace('Q2_K', 'Q4_K_M'))
    decision['request_id'] = json.loads((work / 'meta.json').read_text())['request_id']
    (work / 'decision.yaml').write_text(yaml.safe_dump(decision), encoding='utf-8')
    subprocess.run([*compiler, 'verify', '--work-dir', str(work), '--ontology', str(ontology)],
                   check=True, capture_output=True)
    raw_contract = (work / 'contract.yaml').read_bytes()
    contract = yaml.safe_load(raw_contract)
    verify_contract(contract, 1)
    assert admit_contract(contract, raw_contract_yaml=raw_contract)['admitted']
    graph = {
        'nodes': [{'kind': 'deliver', 'node_id': 'deliver_one'}],
        'delivery_routes': [{'deliver_node_id': 'deliver_one', 'delivery_mode': 'source_only', 'pack_id': PACK,
                             'pack_manifest_sha256': grounding['model']['pack_manifest_sha256']}],
    }
    assert verify_plan(graph, 1) == {'deliver_one'}
    with pytest.raises(GateError, match='candidate_cap_invalid'):
        verify_plan({**graph, 'delivery_routes': graph['delivery_routes'] * 2}, 1)


@pytest.fixture(scope='module')
def chromium():
    from playwright.sync_api import sync_playwright

    assert (DIST / 'index.html').is_file(), 'Build the current Cockpit SPA before running this browser regression'
    with sync_playwright() as runtime, runtime.chromium.launch() as browser:
        yield browser


@pytest.fixture
def release_app(monkeypatch, tmp_path):
    from deploy.factory.cockpit_tailnet_server import create_cockpit_app
    from jiuwenswarm.factory.cockpit_adapters import LabBridgeAdapter, RsiBridgeAdapter
    from jiuwenswarm.factory.release_gate import http

    monkeypatch.setenv('FACTORY_CONTINUOUS_RUN_ROOT', str(tmp_path))
    monkeypatch.delenv('FACTORY_CONTINUOUS_RUN_MOCK', raising=False)
    monkeypatch.delenv('FACTORY_CONTINUOUS_RUN_EXECUTOR', raising=False)
    monkeypatch.setenv('COCKPIT_RELEASE_TOKEN', TOKEN)
    monkeypatch.setattr(LabBridgeAdapter, 'collect', lambda *_args, **_kwargs: {
        'status': 'offline', 'summary': {}, 'requests': [],
    })
    monkeypatch.setattr(RsiBridgeAdapter, 'get_status', lambda _: {
        'status': 'offline', 'summary': {}, 'diagnoses': [], 'report_handoffs': [],
    })
    monkeypatch.setattr(http, 'deployment', lambda dist: PIN)
    monkeypatch.setattr(http, 'admission', lambda sha, dist: IDENTITY)
    return create_cockpit_app(dist_dir=DIST, release_gate=True, read_only=False, lab_url='', rsi_url='')


@pytest.mark.asyncio
async def test_offline_release_route_errors(release_app, monkeypatch, tmp_path):
    monkeypatch.delenv('FACTORY_BLUEZONE_RELEASE_WINDOW', raising=False)
    headers = {'x-bluezone-release-token': TOKEN, 'x-bluezone-release-sha': SHA}
    async with AsyncClient(transport=ASGITransport(app=release_app), base_url=ORIGIN) as client:
        for method, path, request_headers, status, state, reason in (
            ('GET', f'{RELEASE}/{SHA}', {}, 401, 'pending', 'release_auth_required'),
            ('GET', f'{RELEASE}/{NEWER}', headers, 403, 'failed', 'release_route_forbidden'),
            ('POST', '/api/factory/cockpit/cc-factory/ingest', headers, 403, 'failed', 'release_route_forbidden'),
            ('POST', f'{RUNS}/{CID}/stop-after-current', headers, 403, 'failed', 'release_campaign_not_owned'),
            ('GET', f'{RELEASE}/{SHA}/preflight?for_submission=true', headers, 409, 'pending', 'gpu_clearance_required'),
        ):
            response = await client.request(method, path, headers=request_headers)
            assert response.status_code == status
            assert response.json() == {'state': state, 'reason': reason}
        campaign = {**REQUEST, 'campaign_id': CID, 'status': 'completed', 'execution_mode': 'live',
                    'completed_iterations': 1, 'release_gate': IDENTITY, 'wave_id': WAVE,
                    'iterations': [{'status': 'completed', 'iteration': 1, 'wave_id': WAVE}]}
        store = ReleaseCampaigns(tmp_path)
        store.save(campaign)
        response = await client.get(f'{RELEASE}/{SHA}', headers=headers)
        assert response.json()['reason'] == 'release_evidence_missing'
        wave = tmp_path / WAVE
        wave.mkdir()
        evidence = fake_measurement(wave)
        mismatch = {**IDENTITY, 'frontend_build': {**BUILD_RECEIPT, 'package_lock_sha256': DIGEST}}
        store.save({**campaign, 'release_evidence': {**evidence, 'identity': mismatch}})
        response = await client.get(f'{RELEASE}/{SHA}', headers=headers)
        assert response.json()['state'] == 'pending'
        assert response.json()['reason'] == 'deployment_unverified'
        store.save({**campaign, 'release_evidence': evidence})
        response = await client.get(f'{RELEASE}/{SHA}', headers=headers)
        assert response.json()['state'] == 'passed'
        assert response.json()['evidence']['identity'] == IDENTITY
        store.save({**campaign, 'wave_id': WAVE + '0', 'release_evidence': evidence})
        response = await client.get(f'{RELEASE}/{SHA}', headers=headers)
        assert response.json()['reason'] == 'live_campaign_completion_missing'


@pytest.mark.asyncio
@pytest.mark.parametrize('matching', [True, False])
async def test_offline_cockpit_posts_and_completes_only_matching_wave(release_app, monkeypatch, tmp_path, matching):
    from jiuwenswarm.factory.gui_wave_executor import WaveExecutor

    def fixture_run(_executor, _campaign, _iteration, spec, _command):
        assert spec['dimension_shape'] == SHAPE
        return {'status': 'completed', 'wave_id': WAVE if matching else WAVE + '0',
                'release_evidence': fake_measurement(tmp_path / WAVE)}

    monkeypatch.setattr(WaveExecutor, 'run', fixture_run)
    headers = {'x-bluezone-release-token': TOKEN, 'x-bluezone-release-sha': SHA}
    async with AsyncClient(transport=ASGITransport(app=release_app), base_url=ORIGIN, headers=headers) as client:
        wrong = await client.post(RUNS, json={**REQUEST, 'dimension_shape': '8x2x4'})
        assert wrong.status_code == 400
        post = await client.post(RUNS, json=REQUEST)
        assert post.status_code == 200
        validate_submission(post.json())
        assert post.json()['release_gate'] == IDENTITY
        async with asyncio.timeout(5):
            while True:
                record = (await client.get(f'{RELEASE}/{SHA}')).json()
                if record['state'] != 'running':
                    break
                await asyncio.sleep(.01)
        assert record['state'] == ('passed' if matching else 'failed')
        saved = ReleaseCampaigns(tmp_path).read(SHA)
        assert saved['completed_iterations'] == int(matching)
        if not matching:
            assert record['reason'] == 'live_campaign_completion_missing'


@pytest.mark.parametrize('case,expected', [
    ('improved', 'passed'), ('flat', 'pending'), ('partial', 'failed'), ('stop', 'cancelled'),
])
def test_offline_browser_release_path(chromium, release_app, monkeypatch, tmp_path, case, expected):
    from jiuwenswarm.factory import gui_wave_executor
    from jiuwenswarm.factory.release_gate import http

    monkeypatch.setattr(http, 'check_window', lambda sha: None)
    release = threading.Event()

    def measured(executor, campaign, iteration, spec, command):
        assert release.wait(30)
        return {'status': 'completed', 'wave_id': WAVE, 'intent_id': LINEAGE['intent_id'],
                'release_evidence': fake_measurement(
                    tmp_path / WAVE, flat=case == 'flat', admitted_count=63 if case == 'partial' else CAP)}

    monkeypatch.setattr(gui_wave_executor.WaveExecutor, 'run', measured)
    posts = []
    with TestClient(release_app, base_url=ORIGIN) as client:
        with chromium.new_context(viewport={'width': 1440, 'height': 900}, service_workers='block') as browser:
            def route_offline(route):
                req = route.request
                url = urlsplit(req.url)
                if not req.url.startswith(ORIGIN + '/'):
                    route.abort()
                    return
                headers = {**req.headers, 'x-bluezone-release-token': TOKEN, 'x-bluezone-release-sha': SHA}
                if req.method == 'POST':
                    posts.append((url.path, req.post_data_json))
                response = client.request(req.method, url.path, params=url.query, headers=headers,
                                          content=req.post_data_buffer)
                route.fulfill(status=response.status_code, body=response.content, headers=dict(response.headers))
                if url.path.endswith('/stop-after-current'):
                    release.set()

            browser.route('**/*', route_offline)
            browser.route_web_socket('**/*', lambda websocket: websocket.close())
            checks = []
            def start_confirmed(cid):
                checks.append(cid)
                if case != 'stop':
                    release.set()
            try:
                result = run_journey(browser.new_page(), ORIGIN, SHA, PIN, before_submit=lambda: None,
                                     on_running=start_confirmed, wait=.1, timeout=35,
                                     stop_requested=lambda: case == 'stop' and bool(checks))
            finally:
                release.set()
    assert result['state'] == expected
    assert result['campaign_id'] == CID
    if case == 'stop':
        assert result['reason'] == 'stopped_after_current'
    else:
        assert result['identity']['frontend_build'] == BUILD_RECEIPT
    assert checks == [CID]
    assert posts[0] == (RUNS, REQUEST)
    assert [path for path, _ in posts] == [RUNS] + ([f'{RUNS}/{CID}/stop-after-current'] if case == 'stop' else [])
    assert TOKEN not in json.dumps(result)
