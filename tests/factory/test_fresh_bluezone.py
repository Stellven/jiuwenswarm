"""CPU-only workload, custody, and native graph boundary checks for #333."""

from collections import Counter

import pytest


def test_fixed_matrix_partitions_legal_compute_lanes_without_renumbering(monkeypatch):
    from jiuwenswarm.factory import fresh_bluezone, plan_ir, tla_check

    monkeypatch.setattr(plan_ir, 'MAX_STEPS', 9)
    monkeypatch.setattr(tla_check, 'MAX_PARALLEL', 8)
    batches = fresh_bluezone.batches()
    assert all(1 <= len(batch) <= 3 and len({cell[2] for cell in batch}) == 1 for batch in batches)
    assert Counter(cell for batch in batches for cell in batch) == Counter(fresh_bluezone.CELLS)
    left, right = fresh_bluezone.split(batches[0])
    assert left + right == batches[0]


@pytest.mark.parametrize('override', [
    {'dimension_shape': '4x2x8'}, {'deliveries_per_run': 63}, {'iterations_k': True},
    {'target_profile': 'spark-gb10'}, {'kv_cache': 'q8_0'}, {'parent_winner': 'latest'},
    {'weight_quant': 'Q2_K'}, {'carry_over_best': True}, {'release_gate': {}},
])
def test_exact_request_rejects_workload_substitution(override):
    from jiuwenswarm.factory.fresh_bluezone import request

    with pytest.raises(ValueError):
        request({'prompt': 'Improve decode', **override})


def test_exact_request_accepts_existing_prompt_and_shape_aliases():
    from jiuwenswarm.factory.fresh_bluezone import request

    result = request({'requirement': 'Improve decode', 'dimension_shape': '8×1×8', 'parent_winner': None})
    assert result['prompt'] == 'Improve decode'
    assert result['dimension_shape'] == {'C': 8, 'D': 1, 'R': 8}
    assert result['deliveries_per_run'] == 64


def test_plan_and_source_custody_keep_original_cells_after_split():
    from jiuwenswarm.factory import fresh_bluezone
    from jiuwenswarm.factory.release_gate import ontology

    first = fresh_bluezone.batches()[0]
    left, right = fresh_bluezone.split(first)
    assert left and right
    nodes = [{'node_id': f'deliver_{i}', 'kind': 'deliver'} for i, _ in enumerate(right)]
    graph = {'nodes': nodes, 'delivery_routes': [
        {'deliver_node_id': node['node_id'], 'delivery_mode': 'source_only', 'pack_id': ontology.PACK,
         'pack_manifest_sha256': ontology._digest(ontology.MANIFEST)} for node in nodes]}
    plan = fresh_bluezone.bind_cells(graph, right)
    partial = [{'node_id': nodes[-1]['node_id'], 'source': {'head_tree': 'varied-source'}}]
    assert fresh_bluezone.bind_deliveries(partial, plan) == {nodes[-1]['node_id']}
    assert partial[0]['cell'] == right[-1]
    with pytest.raises(ValueError, match='duplicate or unplanned'):
        fresh_bluezone.bind_deliveries(partial * 2, plan)
    with pytest.raises(ValueError, match='candidate_cap_invalid'):
        fresh_bluezone.bind_cells(graph, left + right)


def test_fresh_compiler_cli_pins_q4_and_certified_parent(tmp_path):
    import json
    from pathlib import Path
    import subprocess
    import sys

    import yaml

    from jiuwenswarm.factory import fresh_bluezone
    from jiuwenswarm.factory.ai_planner import admit_contract
    from jiuwenswarm.factory.release_gate import ontology

    root = Path(__file__).resolve().parents[2]
    local_ontology = tmp_path / 'ontology'
    ontology.prepare_ontology(root / 'system-ontology', local_ontology, provenance='M2 Cockpit #333')
    cmd = [sys.executable, '-B', str(local_ontology / 'compiler/intent_compile.py')]
    work = tmp_path / 'work'
    stock, seed, tree = '1' * 40, '2' * 40, '3' * 40
    pins = {'stock': {'commit': stock}, 'seed': {'commit': seed, 'tree': tree}}
    request = fresh_bluezone.intent_input('fresh-q4-batch1', 'Improve Granite Q4_K_M decode with exact parity.', pins)
    source = tmp_path / 'input.json'
    source.write_text(json.dumps(request), encoding='utf-8')
    profile = tmp_path / 'profile.md'
    profile.write_text('# Paired Bluezone decode profile\n\nSynthetic CLI fixture.\n', encoding='utf-8')
    grounded = subprocess.run([
        *cmd, 'ground', '--input', str(source), '--target', 'bluezone-sm89',
        '--ontology', str(local_ontology), '--out-dir', str(work), '--delivery-mode', 'source_only',
        '--delivery-count', '1', '--parent-commit', seed, '--parent-tree', tree, '--parent-run', 'fixture-seed',
        '--doc', 'cuda-op-profile:benchmark_spec=' + str(profile),
    ], capture_output=True, text=True)
    assert grounded.returncode == 0, grounded.stdout + grounded.stderr
    decision = Path(__file__).with_name('fixtures') / 'bluezone-source-only.decision.yaml'
    fixture = yaml.safe_load(decision.read_text().replace('Q2_K', 'Q4_K_M'))
    fixture['request_id'] = json.loads((work / 'meta.json').read_text())['request_id']
    (work / 'decision.yaml').write_text(yaml.safe_dump(fixture), encoding='utf-8')
    proof = subprocess.run([*cmd, 'verify', '--work-dir', str(work), '--ontology', str(local_ontology)],
                           capture_output=True, text=True)
    assert proof.returncode == 0, proof.stdout + proof.stderr
    raw = (work / 'contract.yaml').read_bytes()
    contract = yaml.safe_load(raw)
    ontology.verify_contract(contract, 1)
    fresh_bluezone.verify_lineage(contract, pins)
    assert admit_contract(contract, raw_contract_yaml=raw)['admitted']
    with pytest.raises(ValueError, match='certified stock or seed'):
        fresh_bluezone.verify_lineage(contract, {**pins, 'stock': {'commit': '4' * 40}})


def test_staged_stock_and_seed_are_revalidated_by_content(tmp_path, monkeypatch):
    import json
    import subprocess

    from jiuwenswarm.factory import fresh_bluezone, lab_build

    def git(repository, *args):
        return subprocess.check_output(['git', '-C', str(repository), *args], text=True).strip()

    def snapshot(repository, binary):
        return {'commit': git(repository, 'rev-parse', 'HEAD'),
                'tree': git(repository, 'rev-parse', 'HEAD^{tree}'),
                'executable_sha256': lab_build.sha256_file(binary)}

    def write_commit(repository, message):
        git(repository, 'add', 'engine.cpp')
        git(repository, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '-qm', message)

    stock = tmp_path / 'stock'
    stock.mkdir()
    git(stock, 'init', '-q')
    (stock / 'engine.cpp').write_text('stock source', encoding='utf-8')
    write_commit(stock, 'stock')
    seed = tmp_path / 'seed'
    git(tmp_path, 'clone', '-q', '--', str(stock), str(seed))
    (seed / 'engine.cpp').write_text('seed source', encoding='utf-8')
    write_commit(seed, 'seed')
    model = tmp_path / 'fixture.gguf'
    model.write_bytes(b'synthetic model fixture')
    cuda = tmp_path / 'cuda'
    (cuda / 'bin').mkdir(parents=True)
    stock_bin, seed_bin = tmp_path / 'stock-app/llama-server', tmp_path / 'seed-app/llama-server'
    for file in (stock_bin, seed_bin, cuda / 'bin/nvcc'):
        file.parent.mkdir(exist_ok=True)
        file.write_bytes(file.name.encode())
        file.chmod(0o700)
    evidence = tmp_path / 'build-evidence.json'
    pins = {'stock': snapshot(stock, stock_bin), 'seed': snapshot(seed, seed_bin), 'seed_runtime': {}}
    evidence.write_text(json.dumps({'schema': 'factory.bluezone-build-evidence/1', **pins}), encoding='utf-8')
    for name, value in {
        'FACTORY_BLUEZONE_MODEL': model, 'FACTORY_BLUEZONE_CUDA_ROOT': cuda,
        'FACTORY_SOURCE_MIRROR_DIR': stock, 'FACTORY_BLUEZONE_SEED_SOURCE': seed,
        'FACTORY_BLUEZONE_STOCK_BINARY': stock_bin, 'FACTORY_BLUEZONE_SEED_BINARY': seed_bin,
        'FACTORY_BLUEZONE_BUILD_EVIDENCE': evidence, 'FACTORY_BLUEZONE_ENGINE_REVISION': pins['stock']['commit'],
    }.items():
        monkeypatch.setenv(name, str(value))
    with pytest.raises(ValueError, match='model_identity_mismatch'):
        fresh_bluezone.inputs()
    monkeypatch.setattr(fresh_bluezone, 'verify_model', lambda supplied: supplied == model)
    staged = fresh_bluezone.inputs().identity
    assert staged == {'model': fresh_bluezone.MODEL, **pins, 'cuda_runtime_libraries': {},
                      'stock': dict(pins['stock'], runtime_libraries={}),
                      'seed': dict(pins['seed'], runtime_libraries={})}
    library = seed_bin.parent / 'libfixture.so.1'
    library.write_bytes(b'synthetic library fixture')
    (library.parent / 'libfixture.so').symlink_to(library.name)
    digest = lab_build.sha256_file(library)
    libraries = {'libfixture.so': digest, library.name: digest}
    pins['seed']['runtime_libraries'] = libraries
    evidence.write_text(json.dumps({'schema': 'factory.bluezone-build-evidence/1', **pins}), encoding='utf-8')
    library.parent.chmod(0o555)
    try:
        assert fresh_bluezone.inputs().identity['seed']['runtime_libraries'] == libraries
    finally:
        library.parent.chmod(0o755)
    library.write_bytes(b'replaced library fixture')
    with pytest.raises(ValueError, match='runtime libraries differ from the build evidence'):
        fresh_bluezone.inputs()
    library.write_bytes(b'synthetic library fixture')
    seed_bin.write_bytes(b'different executable')
    with pytest.raises(ValueError, match='differs from its build evidence'):
        fresh_bluezone.inputs()


def test_fixed_kv_and_candidate_switches_are_passed_to_llama_server(tmp_path):
    from jiuwenswarm.factory.gui_wave_lab import _server

    files = {'model': tmp_path / 'fixture.gguf', 'cuda': tmp_path / 'cuda'}
    options = {'switches': {'LLAMA_BLUEZONE_CUDA_DECODE': True},
               'speculation': {'mode': 'ngram-mod', 'batch': 4, 'exact': True}}
    command, env = _server(tmp_path / 'llama-server', files, 'fixture-gpu', '127.0.0.1', options)
    assert command[command.index('-m') + 1] == str(files['model'])
    assert command[command.index('-ctk') + 1] == command[command.index('-ctv') + 1] == 'f16'
    assert env['LLAMA_BLUEZONE_CUDA_DECODE'] == '1'
    assert command[command.index('--spec-type') + 1] == 'ngram-mod'
    assert env['LLAMA_M6_MAMBA_SPEC_BATCH'] == '4'
    with pytest.raises(ValueError, match='allowlisted booleans'):
        _server(tmp_path / 'llama-server', files, 'fixture-gpu', '127.0.0.1', {'switches': {'LD_PRELOAD': True}})
    with pytest.raises(ValueError, match='bounded self-speculation'):
        _server(tmp_path / 'llama-server', files, 'fixture-gpu', '127.0.0.1',
                {'speculation': {'mode': 'draft-model', 'batch': 4}})


def test_completion_refuses_lost_or_relabelled_cells():
    from copy import deepcopy

    from jiuwenswarm.factory import fresh_bluezone

    pins = {'seed': {'commit': 'a' * 40}}
    gpus = ['left-fixture', 'right-fixture']
    tiers = {name: [{'gpu': gpu} for gpu in gpus] for name in ('tier1', 'tier2')}
    measurements = {'quant': 'Q4_K_M', 'gpu_results': tiers, 'stage1_ok': True, 'parity': True}
    handoff = {'fresh_inputs': pins, 'gpu_ids': gpus, 'requested_cells': fresh_bluezone.CELLS, 'deliveries': [
        {'combo_id': str(i), 'cell': cell, 'source': {'base_commit': 'a' * 40, 'head_tree': str(i)}}
        for i, cell in enumerate(fresh_bluezone.CELLS)
    ]}
    board = {'results': [
        {'id': str(i), 'cell': cell, **measurements} for i, cell in enumerate(fresh_bluezone.CELLS)
    ] + [{'id': 'stock-q4-k-m', 'role': 'baseline', **measurements}]}
    fresh_bluezone.verify_matrix(handoff, board, pins)
    changed = deepcopy(board)
    changed['results'][0]['cell'], changed['results'][1]['cell'] = (
        changed['results'][1]['cell'], changed['results'][0]['cell'],
    )
    with pytest.raises(ValueError, match='originally requested'):
        fresh_bluezone.verify_matrix(handoff, changed, pins)
    changed['results'].pop(0)
    with pytest.raises(ValueError, match='originally requested'):
        fresh_bluezone.verify_matrix(handoff, changed, pins)
