"""Factory C/D/R screening and runtime capsule admission regressions."""

import json

import pytest

from jiuwenswarm.ccv2.ccv2 import CCError
from jiuwenswarm.factory import node_worker, plan_catalog, plan_compile, plan_ir, plan_select, requirements, scheduler
from jiuwenswarm.factory.taskgraph import plan_get
from jiuwenswarm.factory.variant_matrix import (
    SlotOption,
    SlotSpec,
    VariantCombo,
    effective_gate_policy,
    export_screening_handoff,
    plan_exploration_batch,
    validate_combo_traits,
)

from test_node_finalize import good_final, planned  # noqa: F401
from test_planner_open_means_and_presets import MIMO_CONTRACT

MATRIX = 'C:C1.matrix_path'
NO_REPACK = 'D:D2.no_repack'
QUALITY = 'D:D5.quantized'


def slot(name, option):
    return SlotSpec(name, (name + '.cpp',), (SlotOption('stock'), option))


@pytest.fixture
def trait_slots():
    return (
        slot('compute', SlotOption('matrix', cdr_traits=(MATRIX,), requires_traits=(NO_REPACK,))),
        slot('data', SlotOption('direct', cdr_traits=(NO_REPACK,))),
        slot('residency', SlotOption('compressed', cdr_traits=(QUALITY,), conflicts_with_traits=(MATRIX,))),
    )


def choose(slots, *indices):
    return VariantCombo(tuple((spec, spec.options[index]) for spec, index in zip(slots, indices, strict=True)))


def test_validate_combo_traits(trait_slots):
    valid, problems = validate_combo_traits(choose(trait_slots, 1, 0, 0))
    assert not valid and len(problems) == 1 and NO_REPACK in problems[0]
    valid, problems = validate_combo_traits(choose(trait_slots, 1, 1, 1))
    assert not valid and len(problems) == 1 and MATRIX in problems[0]
    assert validate_combo_traits(choose(trait_slots, 1, 1, 0)) == (True, [])


@pytest.mark.parametrize(('traits', 'policy', 'expected'), [
    ((NO_REPACK,), 'bit_exact', 'bit_exact'),
    (('D:D1.layout',), 'bit_exact', 'quality_non_inferiority'),
    ((QUALITY,), 'bit_exact', 'quality_non_inferiority'),
    (('D:D8.codec',), 'bit_exact', 'quality_non_inferiority'),
    ((MATRIX,), 'quality_non_inferiority', 'quality_non_inferiority'),
])
def test_effective_policy(traits, policy, expected):
    spec = slot('data', SlotOption('treatment', cdr_traits=traits, gate_policy=policy))
    assert effective_gate_policy(choose((spec,), 1)) == expected
    assert effective_gate_policy(choose((spec,), 0)) == 'bit_exact'


def test_trait_pruning_preserves_combinations_that_resolve_a_later_requirement(trait_slots):
    main_effects = plan_exploration_batch(trait_slots, phase='main_effects')
    assert all(combo.choices['compute'] == 'stock' for combo in main_effects)
    assert len(main_effects) == 3
    effects = {(spec.name, spec.options[1].name): dict(
        decode_gain_pct=5, parity_passed=True, ttft_passed=True, memory_passed=True,
    ) for spec in trait_slots}
    interactions = plan_exploration_batch(trait_slots, phase='interactions', measured_main_effects=effects)
    assert set(tuple(combo.choices.values()) for combo in interactions) == {
        ('matrix', 'direct', 'stock'),
        ('stock', 'direct', 'compressed'),
    }


def test_screening_export_emits_effective_traits_and_policy(tmp_path, trait_slots):
    path = tmp_path / 'handoff.json'
    data = export_screening_handoff(path, campaign_id='example', model_id='test',
                                   model_sha256='a' * 64, base_commit='b' * 40, slots=trait_slots,
                                   tier1_combos=[choose(trait_slots, 0, 0, 0), choose(trait_slots, 0, 0, 1)],
                                   tier2_combos=[choose(trait_slots, 1, 1, 0)])
    assert json.loads(path.read_text()) == data
    stock, quality = data['screening_plan']['tier1_main_effects']
    exact, = data['screening_plan']['tier2_combinations']
    assert (stock['cdr_traits'], stock['gate_policy']) == ([], 'bit_exact')
    assert (quality['cdr_traits'], quality['gate_policy']) == ([QUALITY], 'quality_non_inferiority')
    assert (exact['cdr_traits'], exact['gate_policy']) == ([MATRIX, NO_REPACK], 'bit_exact')


def test_planner_accepts_installed_hints_outside_matcher_without_assigning_outputs():
    task = requirements.load(MIMO_CONTRACT)
    catalog = plan_catalog.load()
    selection = plan_select.context(task, catalog)
    hint = 'factory.source_workbench'
    primary = 'memory.build_prefix_state_cache'
    assert hint not in {candidate['capsule'] for candidate in selection['candidates']}
    # A keyword ranking may omit an eligible CC. Its exact ID still works as an implementation choice.
    selection['cc_resolution']['open_means_candidates'] = [
        candidate for candidate in selection['cc_resolution']['open_means_candidates'] if candidate['capsule'] != primary
    ]
    ir = {'format': plan_ir.FORMAT, 'steps': [
        dict(id='inspect_engine', kind='inspect', objective='Inspect stock.', depends_on=[], cc_hints=[hint]),
        dict(id='integrate', kind='integrate', objective='Integrate prefix reuse.',
             depends_on=['inspect_engine'], parts=[primary]),
        dict(id='build', kind='build', objective='Build candidate.', depends_on=['integrate']),
        dict(id='deliver', kind='deliver', objective='Deliver candidate.', depends_on=['build']),
    ]}
    assert plan_ir.problems(ir, selection, catalog) == []
    nodes, _, _ = plan_compile.compile_plan(ir, selection, task, catalog)
    inspect = next(node for node in nodes['nodes'] if node['node_id'] == 'inspect_engine')
    assert hint in inspect['work']['helpful_ccs']
    assert hint not in {entry['cc'] for entry in inspect['ccs']}
    ir['steps'][0]['cc_hints'] = ['factory.missing']
    assert any('cc_hints: unknown CC Library capsule' in problem for problem in plan_ir.problems(ir, selection, catalog))


def test_scheduler_admits_and_pins_extra_capsule_for_dispatched_actor(planned):
    task_id, node_id = 'pf', 'integrate'
    hint = 'factory.source_workbench'
    planned._db.execute('UPDATE tasks SET allowed_effects=? WHERE task_id=?',
                        (json.dumps(['process.exec', 'workspace.read']), task_id))
    final = good_final()
    assert scheduler.finalize(planned, task_id, node_id, final, 'Use the declared checker.')['admitted']
    graph = plan_get(planned, task_id)
    node = next(node for node in graph['nodes'] if node['node_id'] == node_id)
    binding = scheduler.bind_dispatch(planned, task_id, node)
    assert hint not in binding['releases']
    assert hint not in scheduler.actor_kits(planned, binding)
    with pytest.raises(ValueError, match='Unknown installed capsule'):
        scheduler.admit_extra_capsules(planned, task_id, node_id, [hint, 'factory.missing'], reason='Inspect source.')
    assert scheduler.extra_capsules(planned, binding) == {}

    record = scheduler.admit_extra_capsules(planned, task_id, node_id, [hint, hint], reason='Inspect source.')
    assert scheduler.admit_extra_capsules(planned, task_id, node_id, [hint], reason='Retry admission.') == {}
    assert plan_get(planned, task_id) == graph
    assert scheduler.bind_dispatch(planned, task_id, node) == binding
    event = planned.read(task_id, record['obs_id'])
    assert event['kind'] == scheduler.EXTRA_CAPSULES_KIND
    assert event['values']['reason'] == 'Inspect source.'
    assert event['values']['binding'] == binding['digest']
    assert scheduler.extra_capsules(planned, dict(binding, digest='another-generation')) == {}

    kit = scheduler.actor_kits(planned, binding)[hint]
    actor = node_worker.actor_catalog([plan_catalog.CCS], planned.home / 'ccstore', ['process.exec', 'workspace.read'],
                                     planned.home, planned.home, task_id, node_id)
    assert kit['release'] == actor.release_for(hint) == record['capsules'][hint]['release']
    assert {'inspect', 'read'} <= set(kit['capabilities'])
    assert {'write', 'verify_change'}.isdisjoint(kit['capabilities'])
    with pytest.raises(CCError, match='write'):
        actor.host.call(kit['release'], 'write', {})
