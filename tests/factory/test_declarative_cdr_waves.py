"""Declarative matrix plans from structured Intent through Factory scheduling."""

import json
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from jiuwenswarm.factory import ai_planner, requirements, scheduler, scheduler_direct
from jiuwenswarm.factory.store import Store
from jiuwenswarm.factory.variant_matrix import SlotOption, SlotSpec, plan_dimensional_wave


@pytest.mark.parametrize(('spec', 'expected'), [
    ({'C': 4, 'D': 4, 'R': 1}, (4, 4, 1)),
    ({'compute': 4, 'data': 4, 'runtime': 1}, (4, 4, 1)),
    ('4x4x1', (4, 4, 1)),
    ('1x2x8', (1, 2, 8)),
    ('5 5 2', (5, 5, 2)),
])
def test_parse_dimension_shape(spec, expected):
    assert scheduler.parse_dimension_shape(spec) == dict(zip('CDR', expected))


@pytest.mark.parametrize('spec', [
    None, [], {}, '4x4 1', '4x-4x1', '4x0x1', '100x100x100',
    {'C': 4, 'compute': 4, 'R': 1}, {'C': 4, 'D': 4, 'R': True},
    {'C': 4, 'D': 4.0, 'R': 1}, {'C': 100, 'D': 100, 'R': 100},
])
def test_reject_invalid_dimension_shape(spec):
    with pytest.raises(ValueError, match='dimension_shape'):
        scheduler.parse_dimension_shape(spec)


@pytest.mark.parametrize(('spec', 'expected'), [
    ('4x4', {'axis_0': 4, 'axis_1': 4}),
    ('2x4x4x2', {'axis_0': 2, 'axis_1': 4, 'axis_2': 4, 'axis_3': 2}),
    ({'C': 4, 'D': 4}, {'C': 4, 'D': 4}),
    ({'C': 4, 'D': 4, 'R': 1, 'X': 2}, {'C': 4, 'D': 4, 'R': 1, 'X': 2}),
])
def test_parse_dimension_shape_n_axis(spec, expected):
    assert scheduler.parse_dimension_shape(spec) == expected


def slot(name, *options, dimension=None):
    return SlotSpec(name, (), (SlotOption('stock'), *options), dimension=dimension)


@pytest.fixture
def wave_slots():
    enabled = SlotOption('enabled')
    return (
        slot('C_kernel', enabled),
        slot('compute_graph', enabled),
        slot('cpu_path', SlotOption('simd', cdr_traits=('compute:simd',))),
        slot('D_pack', enabled),
        slot('data_layout', enabled),
        slot('residency', enabled, dimension='D'),
        slot('R_spec', enabled),
        slot('runtime_threads', enabled),
        slot('launch', SlotOption('async', cdr_traits=('R:R1.launch',))),
    )


@pytest.mark.parametrize(('shape', 'expected'), [
    ({'C': 2, 'D': 2, 'R': 2}, 8),
    ({'C': 4, 'D': 4, 'R': 1}, 16),
    ({'C': 5, 'D': 5, 'R': 2}, 50),
    ({'C': 5, 'D': 5, 'R': 4}, 100),
    ({'C': 5, 'D': 5, 'R': 5}, 125),
])
def test_dimensional_product(wave_slots, shape, expected):
    wave = plan_dimensional_wave(wave_slots, dimension_shape=shape)
    assert len(wave) == len({tuple(combo.choices.items()) for combo in wave}) == expected
    assert set(wave[0].choices.values()) == {'stock'}
    dimension_names = (('C_kernel', 'compute_graph', 'cpu_path'),
                       ('D_pack', 'data_layout', 'residency'),
                       ('R_spec', 'runtime_threads', 'launch'))
    for names, width in zip(dimension_names, shape.values(), strict=True):
        assert len({tuple(combo.choices[name] for name in names) for combo in wave}) == width


def test_parent_winner_becomes_control_and_pins_compute(wave_slots):
    first = plan_dimensional_wave(wave_slots, dimension_shape={'C': 4, 'D': 4, 'R': 1})
    parent = next(combo.choices for combo in first
                  if combo.choices['C_kernel'] == combo.choices['D_pack'] == 'enabled')
    followup = plan_dimensional_wave(
        wave_slots, dimension_shape={'C': 1, 'D': 2, 'R': 8}, parent_winner=parent,
    )
    assert len(followup) == 16
    assert followup[0].choices == parent
    assert all(all(combo.choices[key] == parent[key] for key in ('C_kernel', 'compute_graph', 'cpu_path'))
               for combo in followup)
    assert any(combo.choices != parent for combo in followup)


def test_caps_and_ranked_pool_are_bounded():
    slots = [slot(f'C_{index:02}', SlotOption('enabled')) for index in range(30)]
    calls = 0

    def score(combo):
        nonlocal calls
        calls += 1
        return 10 * (combo.choices.get('C_29') == 'enabled') - sum(
            choice == 'enabled' for choice in combo.choices.values()
        )

    kwargs = dict(dimension_shape={'C': 5, 'D': 1, 'R': 1}, predictor=score)
    wave = plan_dimensional_wave(slots, **kwargs, max_combos=2)
    assert len(wave) == 2
    assert set(wave[0].choices.values()) == {'stock'}
    assert wave[1].choices['C_29'] == 'enabled'
    assert sum(choice == 'enabled' for choice in wave[1].choices.values()) == 1
    assert calls < 10_000
    assert plan_dimensional_wave(slots, **kwargs, max_combos=0) == []


def test_ledger_and_traits_prune_before_and_after_pool_capping():
    matrix = 'C:C1.matrix'
    layout = 'D:D2.layout'
    slots = (
        slot('C_path', SlotOption('blocked', tactic_ids=('bad-compute',)),
             SlotOption('impossible', requires_traits=('C:missing',)),
             SlotOption('matrix', cdr_traits=(matrix,), requires_traits=(layout,))),
        slot('D_pack', SlotOption('direct', cdr_traits=(layout,)),
             SlotOption('conflict', cdr_traits=(layout,), conflicts_with_traits=(matrix,))),
        slot('R_launch', SlotOption('async')),
    )
    ledger = [
        {'tactic_id': 'bad-compute'},
        {'matrix_options': {'C_path': 'matrix', 'R_launch': 'async'}},
    ]
    wave = plan_dimensional_wave(slots, dimension_shape={'C': 2, 'D': 3, 'R': 2}, tactics_ledger=ledger)
    choices = {tuple(combo.choices.values()) for combo in wave}
    assert choices == {
        ('stock', pack, launch)
        for pack in ('stock', 'direct', 'conflict') for launch in ('stock', 'async')
    } | {('matrix', 'direct', 'stock')}


def test_parent_only_uses_winner_and_rejects_unknown_options(wave_slots):
    parent = {'C_kernel': 'enabled'}
    wave = scheduler_direct.plan_matrix_batch(wave_slots, task={'constraints': {'parent_winner': parent}})
    assert len(wave) == 16
    assert wave[0].choices['C_kernel'] == 'enabled'
    with pytest.raises(ValueError, match='parent_winner'):
        plan_dimensional_wave(wave_slots, parent_winner={'C_kernel': 'missing'})


def test_explicit_parent_cannot_bypass_a_declared_quality_gate():
    slots = (slot('D_pack', SlotOption('q2', cdr_traits=('D:D1.weights',))),)
    parent = {'D_pack': 'q2'}
    with pytest.raises(ValueError, match='passing retained Lab quality receipt'):
        scheduler_direct.plan_matrix_batch(slots, task={'constraints': {'parent_winner': parent}})


def test_blocked_control_leaves_room_for_legal_alternatives():
    slots = [slot('C_path', SlotOption('fast'), SlotOption('balanced'))]
    wave = plan_dimensional_wave(
        slots, dimension_shape={'C': 2, 'D': 1, 'R': 1},
        tactics_ledger=[{'matrix_options': {'C_path': 'stock'}}],
    )
    assert [combo.choices['C_path'] for combo in wave] == ['balanced', 'fast']


def test_structured_intent_reaches_scheduler_matrix(tmp_path, wave_slots):
    compiler = Path(__file__).resolve().parents[2] / 'system-ontology' / 'compiler'
    examples = compiler / 'examples'
    preload = examples / 'muse-nvfp4-preload'
    request = json.loads((examples / 'muse-nvfp4-task-input-demo' / 'task.json').read_text())
    request['intent']['goal'] = json.loads((preload / 'request.json').read_text())['description']
    request['intent'].pop('desired_outcomes')
    request['resources'] = {'code_dir': None}
    parent = {'C_kernel': 'enabled', 'D_pack': 'enabled'}
    request['execution_constraints'].update(dimension_shape='1x2x8', parent_winner=parent)
    input_path = tmp_path / 'input.json'
    input_path.write_text(json.dumps(request))

    run = tmp_path / 'run'
    cli = [sys.executable, '-B', str(compiler / 'intent_compile.py')]
    ground = subprocess.run([*cli, 'ground', '--input', str(input_path), '--out-dir', str(run),
                             '--id', 'muse-nvfp4-preload'], capture_output=True, text=True, timeout=30)
    assert ground.returncode == 0, ground.stdout + ground.stderr
    shutil.copyfile(preload / 'decision.yaml', run / 'decision.yaml')
    verify = subprocess.run([*cli, 'verify', '--work-dir', str(run)],
                            capture_output=True, text=True, timeout=30)
    assert verify.returncode == 0, verify.stdout + verify.stderr
    intent = requirements.load(run / 'contract.yaml')
    assert intent['execution_constraints']['dimension_shape'] == '1x2x8'
    assert intent['execution_constraints']['parent_winner'] == parent
    compiled = {'node_contracts': {'nodes': []}}
    task = ai_planner._task_bundle(intent, compiled, run / 'contract.json', run / 'plan.json')
    assert task['constraints']['dimension_shape'] == {'C': 1, 'D': 2, 'R': 8}
    del task['plan']
    with Store(tmp_path / 'factory') as store:
        store.create_task(task)
        wave = scheduler_direct.plan_matrix_batch(wave_slots, task=store.get_task(task['task_id']), tactics_store=store)
    assert len(wave) == 16
    assert all(combo.choices['C_kernel'] == 'enabled' for combo in wave)
    assert wave[0].choices['D_pack'] == 'enabled'

    contract = run / 'contract.yaml'
    contract.write_text(contract.read_text().replace('1x2x8', '2x2x8'))
    check = subprocess.run(
        [sys.executable, '-B', str(compiler / 'scripts' / 'check_core.py'),
         '--request', str(run / 'request.json'), '--contract', str(contract),
         '--ontology', str(compiler.parent), '--out-check', str(run / 'tampered-check.txt')],
        capture_output=True, text=True, timeout=30,
    )
    assert check.returncode != 0
    assert '[SOURCE] /execution_constraints' in (run / 'tampered-check.txt').read_text()
