"""CPU-only workload, custody, and native graph boundary checks for #333."""

from collections import Counter

import pytest


def test_fixed_matrix_partitions_legal_compute_lanes_without_renumbering(monkeypatch):
    from jiuwenswarm.factory import fresh_bluezone, plan_ir, tla_check

    monkeypatch.setattr(plan_ir, 'MAX_STEPS', 9)
    monkeypatch.setattr(tla_check, 'MAX_PARALLEL', 8)
    batches = fresh_bluezone.batches()
    assert all(1 <= len(batch) <= 3 and len({cell[2] for cell in batch}) == 1 for batch in batches)
    assert Counter(cell for batch in batches for cell in batch) == Counter(fresh_bluezone.cells_for(fresh_bluezone.SHAPE))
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

    result = request({'requirement': 'Improve decode', 'dimension_shape': '4×1×4', 'parent_winner': None})
    assert result['prompt'] == 'Improve decode'
    assert result['dimension_shape'] == {'C': 4, 'D': 1, 'R': 4}
    assert result['deliveries_per_run'] == 16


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


def test_smoke_admits_two_cells_with_the_same_stock_pins():
    from jiuwenswarm.factory import fresh_bluezone

    result = fresh_bluezone.request({'prompt': 'Keep exact greedy parity', 'dimension_shape': '2x1x1'})
    assert result['deliveries_per_run'] == 2
    assert result['weight_quant'] == 'Q4_K_M' and result['kv_cache'] == 'f16'
    assert fresh_bluezone.batches(result['dimension_shape']) == [((1, 1, 1), (2, 1, 1))]
    with pytest.raises(ValueError, match='matching delivery count'):
        fresh_bluezone.request(dict(result, deliveries_per_run=16))
