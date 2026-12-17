"""Seeded negative-control & contract tests for N-axis DimensionSpec, 'auto' inference, and exact 4096 budgeting (#446)."""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import subprocess
import sys

import jsonschema
import pytest
import yaml

from jiuwenswarm.factory import ai_planner, intent_compiler, plan_catalog, plan_ir, plan_select, requirements, scheduler, tla_check, variant_matrix
from jiuwenswarm.factory.variant_matrix import SlotOption, SlotSpec, plan_dimensional_wave

REPO_ROOT = Path(__file__).resolve().parents[2]
ONTO_ROOT = REPO_ROOT / 'system-ontology'
COMPILER_CLI = ONTO_ROOT / 'compiler' / 'intent_compile.py'
SCRIPTS_DIR = ONTO_ROOT / 'compiler' / 'scripts'
TOOLS_DIR = ONTO_ROOT / 'tools'
CONTRACT_SCHEMA = ONTO_ROOT / 'compiler' / 'references' / 'contract.schema.json'
TASK_INPUT_SCHEMA = ONTO_ROOT / 'compiler' / 'references' / 'task-input.schema.json'
GRANITE_TARGET = 'spec/granite-4.0-h-tiny-on-bluezone-sm89/target'

for _p in (SCRIPTS_DIR, TOOLS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import grounding_checks  # noqa: E402
import so_catalog  # noqa: E402


def _make_slot(name: str, count: int, *, dimension: str | None = None) -> SlotSpec:
    options = (SlotOption('stock'), *(SlotOption(f'opt_{i}') for i in range(1, count)))
    return SlotSpec(name, (), options, dimension=dimension)


def _dummy_kernel_profile() -> dict:
    return {
        'schema': 'factory.kernel-profile/1',
        'profiler_tier': 'tier3b_ncu',
        'bottleneck_class': 'memory_bw',
        'provenance': {'target_profile': 'bluezone-sm89'},
        'top_kernels': [
            {'name': 'matmul', 'op_type': 'MUL_MAT', 'total_us': 40, 'pct_of_decode': 40, 'calls_per_tok': 1},
        ],
        'recommended_cc_targets': [],
    }


def _run_py(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, '-B', *args],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding='utf-8',
        env={**os.environ, 'PYTHONUTF8': '1', 'PYTHONDONTWRITEBYTECODE': '1'},
        timeout=60,
        check=False,
    )


def test_parse_dimension_spec_accepts_auto_and_arbitrary_n_axis():
    parse_spec = variant_matrix.parse_dimension_spec

    auto_spec = parse_spec('auto')
    assert auto_spec.mode == 'auto'
    assert auto_spec.axes == {}
    assert auto_spec.total == 0

    auto_none = parse_spec(None)
    assert auto_none.mode == 'auto'
    assert auto_none.axes == {}

    spec_2d = parse_spec('2x8')
    assert spec_2d.mode == 'explicit'
    assert len(spec_2d.axes) == 2
    assert list(spec_2d.axes.values()) == [2, 8]
    assert spec_2d.total == 16

    spec_4d = parse_spec('2x4x4x2')
    assert spec_4d.mode == 'explicit'
    assert len(spec_4d.axes) == 4
    assert list(spec_4d.axes.values()) == [2, 4, 4, 2]
    assert spec_4d.total == 64

    spec_named = parse_spec({'attn': 4, 'kv': 2})
    assert spec_named.mode == 'explicit'
    assert spec_named.axes == {'attn': 4, 'kv': 2}
    assert spec_named.total == 8

    # Backwards-compatible C/D/R formats preserve canonical {'C', 'D', 'R'} keys.
    for raw, expected in (
        ('4x2x4', {'C': 4, 'D': 2, 'R': 4}),
        ('4 2 4', {'C': 4, 'D': 2, 'R': 4}),
        ('4\u00d71\u00d74', {'C': 4, 'D': 1, 'R': 4}),
        ({'C': 4, 'D': 2, 'R': 4}, {'C': 4, 'D': 2, 'R': 4}),
        ({'compute': 4, 'data': 2, 'runtime': 4}, {'C': 4, 'D': 2, 'R': 4}),
    ):
        parsed = parse_spec(raw)
        assert parsed.mode == 'explicit'
        assert parsed.axes == expected
        assert variant_matrix.parse_dimension_shape(raw) == expected


def test_infer_dimension_shape_respects_fixed_axes_slots_and_4096_cap():
    infer = variant_matrix.infer_dimension_shape

    # Deliveries=6 with D pinned to 1 -> exact product 6 (or >= 6), D == 1, <= 4096.
    shape_6 = infer(deliveries=6, fixed_axes={'D': 1})
    assert shape_6['D'] == 1
    assert math.prod(shape_6.values()) == 6
    assert math.prod(shape_6.values()) <= 4096

    # Positional / deliveries_per_run signature works identically.
    assert infer(6, {'D': 1}) == shape_6
    assert infer(deliveries_per_run=6, fixed_axes={'D': 1}) == shape_6

    # Full 4096 inference across 3 axes and 2 active axes (D=1).
    shape_4096 = infer(4096)
    assert shape_4096 == {'C': 16, 'D': 16, 'R': 16}
    shape_4096_d1 = infer(4096, fixed_axes={'D': 1})
    assert shape_4096_d1 == {'C': 64, 'D': 1, 'R': 64}

    # Custom N-axis available_slot_counts respected cleanly.
    shape_custom = infer(12, available_slot_counts={'attn': 4, 'kv': 4, 'mlp': 2})
    assert set(shape_custom) == {'attn', 'kv', 'mlp'}
    assert all(1 <= shape_custom[k] <= cap for k, cap in {'attn': 4, 'kv': 4, 'mlp': 2}.items())
    assert 12 <= math.prod(shape_custom.values()) <= 4096

    # Prime delivery count bounded by slot counts rounds up minimally without exceeding 4096.
    shape_prime = infer(7, fixed_axes={'D': 1}, available_slot_counts={'C': 4, 'D': 1, 'R': 4})
    assert shape_prime['D'] == 1
    assert shape_prime['C'] <= 4 and shape_prime['R'] <= 4
    assert 7 <= math.prod(shape_prime.values()) <= 4096


def test_exact_4096_budgeting_preserves_16x16x16_64x1x64_and_1x1x64():
    # Direct _axis_caps checks: zero IEEE-754 floor(4096**(1/3))==15 truncation.
    caps_16 = variant_matrix._axis_caps({'C': 16, 'D': 16, 'R': 16}, 4096)
    assert caps_16 == {'C': 16, 'D': 16, 'R': 16}
    assert math.prod(caps_16.values()) == 4096

    caps_64_1_64 = variant_matrix._axis_caps({'C': 64, 'D': 1, 'R': 64}, 4096)
    assert caps_64_1_64 == {'C': 64, 'D': 1, 'R': 64}
    assert math.prod(caps_64_1_64.values()) == 4096

    caps_1_1_64 = variant_matrix._axis_caps({'C': 1, 'D': 1, 'R': 64}, 4096)
    assert caps_1_1_64 == {'C': 1, 'D': 1, 'R': 64}
    assert math.prod(caps_1_1_64.values()) == 64

    # Real plan_dimensional_wave hitting the bounded pool branch (raw_total > cartesian_cap):
    # 1) 16x16x16 (raw 17x16x16 = 4352 > 4096) must preserve all 4096, NOT 15^3 = 3375!
    slots_16 = (
        _make_slot('C_k', 17, dimension='C'),
        _make_slot('D_k', 16, dimension='D'),
        _make_slot('R_k', 16, dimension='R'),
    )
    wave_16 = plan_dimensional_wave(
        slots_16,
        dimension_shape='16x16x16',
        ranking_mode='post_cartesian',
        cartesian_cap=4096,
    )
    assert len(wave_16) == 4096

    # 2) 64x1x64 (raw 65x2x64 with D=1 -> 4160 > 4096) must preserve all 4096, NOT 15x1x15 = 225!
    slots_64 = (
        _make_slot('C_k', 65, dimension='C'),
        _make_slot('D_k', 2, dimension='D'),
        _make_slot('R_k', 64, dimension='R'),
    )
    wave_64 = plan_dimensional_wave(
        slots_64,
        dimension_shape='64x1x64',
        ranking_mode='post_cartesian',
        cartesian_cap=4096,
    )
    assert len(wave_64) == 4096
    assert all(c.choices['D_k'] == 'stock' for c in wave_64)

    # 3) 1x1x64 with kernel_profile in per_dimension mode (hits bounded branch!) must preserve all 64, NOT 15!
    slots_1_1_64 = (
        _make_slot('C_k', 2, dimension='C'),
        _make_slot('D_k', 2, dimension='D'),
        _make_slot('R_k', 64, dimension='R'),
    )
    wave_r64 = plan_dimensional_wave(
        slots_1_1_64,
        dimension_shape='1x1x64',
        ranking_mode='per_dimension',
        kernel_profile=_dummy_kernel_profile(),
        cartesian_cap=4096,
    )
    assert len(wave_r64) == 64
    assert all(c.choices['C_k'] == 'stock' and c.choices['D_k'] == 'stock' for c in wave_r64)


def test_plan_dimensional_wave_supports_arbitrary_named_axes_and_auto():
    # Named 2D axes: {'attn': 4, 'kv': 2} without collapsing into 'C'.
    slots_named = (
        _make_slot('attn_kernel', 4, dimension='attn'),
        _make_slot('kv_quant', 2, dimension='kv'),
    )
    wave_named = plan_dimensional_wave(
        slots_named,
        dimension_shape={'attn': 4, 'kv': 2},
        ranking_mode='post_cartesian',
    )
    assert len(wave_named) == 8
    assert len({c.choices['attn_kernel'] for c in wave_named}) == 4
    assert len({c.choices['kv_quant'] for c in wave_named}) == 2

    # Positional 4D string '2x4x4x2' across 4 custom axes.
    slots_4d = (
        _make_slot('a_slot', 2, dimension='a'),
        _make_slot('b_slot', 4, dimension='b'),
        _make_slot('c_slot', 4, dimension='c'),
        _make_slot('d_slot', 2, dimension='d'),
    )
    wave_4d = plan_dimensional_wave(slots_4d, dimension_shape='2x4x4x2', ranking_mode='post_cartesian')
    assert len(wave_4d) == 64

    # 'auto' shape infers cleanly from slots + max_combos.
    slots_auto = (
        _make_slot('C_k', 4, dimension='C'),
        _make_slot('D_k', 1, dimension='D'),
        _make_slot('R_k', 4, dimension='R'),
    )
    wave_auto = plan_dimensional_wave(slots_auto, dimension_shape='auto', max_combos=6, ranking_mode='post_cartesian')
    assert len(wave_auto) == 6
    assert all(c.choices['D_k'] == 'stock' for c in wave_auto)


@pytest.mark.parametrize('oversized', [
    '100x100x100',
    '17x16x16',
    '65x64',
    {'C': 100, 'D': 100, 'R': 100},
    {'attn': 65, 'kv': 64},
    {'C': 4097},
])
def test_oversized_dimension_shapes_rejected_across_all_boundaries(oversized):
    with pytest.raises(ValueError, match='4096'):
        variant_matrix.parse_dimension_spec(oversized)
    with pytest.raises(ValueError, match='4096'):
        variant_matrix.parse_dimension_shape(oversized)

    err = grounding_checks.dimension_shape_error(oversized)
    assert err is not None and '4096' in err, (oversized, err)

    with pytest.raises(so_catalog.Stage0ValidationError):
        so_catalog.validate_compile_options({'dimension_shape': oversized})

    with pytest.raises(ValueError):
        intent_compiler.compile_options({'dimension_shape': oversized}, ontology_dir=ONTO_ROOT)


@pytest.mark.parametrize('valid_shape', [
    'auto',
    'AUTO',
    '2x8',
    '2x4x4x2',
    '16x16x16',
    '64x1x64',
    '1x1x64',
    '4x2x4',
    '4 2 4',
    {'attn': 4, 'kv': 2},
    {'C': 4, 'D': 2, 'R': 4},
    {'compute': 4, 'data': 2, 'runtime': 4},
    {'C': 16},
])
def test_n_axis_and_auto_accepted_across_ontology_schemas_and_compiler(valid_shape):
    assert grounding_checks.dimension_shape_error(valid_shape) is None
    assert so_catalog.validate_compile_options({'dimension_shape': valid_shape})['dimension_shape'] == valid_shape
    assert intent_compiler.compile_options({'dimension_shape': valid_shape}, ontology_dir=ONTO_ROOT)['dimension_shape'] == valid_shape

    task_schema = json.loads(TASK_INPUT_SCHEMA.read_text(encoding='utf-8'))
    ds_validator = jsonschema.Draft202012Validator(
        {'$ref': '#/$defs/dimension_shape', '$defs': task_schema['$defs']}
    )
    assert list(ds_validator.iter_errors(valid_shape)) == []

    contract_schema = json.loads(CONTRACT_SCHEMA.read_text(encoding='utf-8'))
    ec_ds_schema = contract_schema['properties']['execution_constraints']['properties']['dimension_shape']
    assert list(jsonschema.Draft202012Validator(ec_ds_schema).iter_errors(valid_shape)) == []


def test_matrix_covers_minimum_for_auto_n_axis_and_rejects_oversized():
    assert grounding_checks._matrix_covers_minimum({'execution_constraints': {'dimension_shape': 'auto'}}, 64) is True
    assert grounding_checks._matrix_covers_minimum({'execution_constraints': {'dimension_shape': '2x8'}}, 16) is True
    assert grounding_checks._matrix_covers_minimum({'execution_constraints': {'dimension_shape': '2x8'}}, 17) is False
    assert grounding_checks._matrix_covers_minimum({'execution_constraints': {'dimension_shape': '2x4x4x2'}}, 64) is True
    assert grounding_checks._matrix_covers_minimum({'execution_constraints': {'dimension_shape': {'attn': 4, 'kv': 2}}}, 8) is True
    assert grounding_checks._matrix_covers_minimum({'execution_constraints': {'dimension_shape': '100x100x100'}}, 1) is False


def test_cli_ground_accepts_auto_n_axis_and_rejects_100x100x100(tmp_path: Path):
    prompt = 'Optimize llama.cpp for Granite-4.0-H-Tiny on Bluezone (bluezone-sm89, 2x RTX 4080 SUPER).'
    for label, raw_arg in (
        ('auto', 'auto'),
        ('2d', '2x8'),
        ('4d', '2x4x4x2'),
        ('named', json.dumps({'attn': 4, 'kv': 2})),
        ('noncubic-4096', '64x1x64'),
    ):
        out = tmp_path / f'ok_{label}'
        proc = _run_py(
            str(COMPILER_CLI), 'ground',
            '--text', prompt,
            '--target', GRANITE_TARGET,
            '--dimension-shape', raw_arg,
            '--out-dir', str(out),
        )
        assert proc.returncode == 0, (label, proc.stdout, proc.stderr)
        assert (out / 'ground.yaml').is_file()

    bad_out = tmp_path / 'bad_100x100x100'
    bad = _run_py(
        str(COMPILER_CLI), 'ground',
        '--text', prompt,
        '--target', GRANITE_TARGET,
        '--dimension-shape', '100x100x100',
        '--out-dir', str(bad_out),
    )
    assert bad.returncode != 0
    assert 'Traceback' not in bad.stderr
    assert '4096' in (bad.stdout + bad.stderr)
    assert not (bad_out / 'ground.yaml').exists()


def test_system_ontology_remains_standalone_zero_jiuwenswarm_imports():
    code = (
        'import sys; '
        f'sys.path.insert(0, {str(SCRIPTS_DIR)!r}); '
        f'sys.path.insert(0, {str(TOOLS_DIR)!r}); '
        'import grounding_checks, so_catalog; '
        'assert grounding_checks.dimension_shape_error("auto") is None; '
        'assert grounding_checks.dimension_shape_error("100x100x100") is not None; '
        'assert so_catalog.validate_compile_options({"dimension_shape": "2x8"})["dimension_shape"] == "2x8"; '
        'assert not any(m == "jiuwenswarm" or m.startswith("jiuwenswarm.") for m in sys.modules)'
    )
    proc = _run_py('-c', code)
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_edge_cases_waterfilling_5d_auto_cap_whitespace_and_huge_ints():
    # Water-filling preserves small axes and reallocates budget to wide axes.
    assert variant_matrix._axis_caps({'C': 2, 'D': 1, 'R': 100}, 64) == {'C': 2, 'D': 1, 'R': 32}
    assert variant_matrix._axis_caps({'C': 10, 'D': 10}, 30) == {'C': 6, 'D': 5}

    # 5D+ inference and sequence fixed_axes.
    shape_5d = variant_matrix.infer_dimension_shape(
        64, available_slot_counts={'attn': 4, 'kv': 4, 'mlp': 4, 'batch': 4, 'tile': 4},
    )
    assert set(shape_5d) == {'attn', 'kv', 'mlp', 'batch', 'tile'}
    assert math.prod(shape_5d.values()) == 64
    assert variant_matrix.infer_dimension_shape(6, fixed_axes=('d',))['D'] == 1
    with pytest.raises(ValueError):
        variant_matrix.infer_dimension_shape(0)
    with pytest.raises(ValueError):
        variant_matrix.infer_dimension_shape(4097)

    # Bounded auto cap when cartesian_cap < max_combos.
    slots = (_make_slot('C_k', 8, dimension='C'), _make_slot('R_k', 8, dimension='R'))
    wave = plan_dimensional_wave(slots, dimension_shape='auto', max_combos=16, cartesian_cap=8, ranking_mode='post_cartesian')
    assert 1 <= len(wave) <= 8

    # Whitespace-padded axis keys and huge decimal-limit ints rejected cleanly everywhere.
    huge = 10 ** (sys.get_int_max_str_digits() or 4300)
    for bad in ({' C ': 4}, {huge: 1}, {'C': huge}, '9' * 4305 + 'x1x1'):
        with pytest.raises(ValueError):
            variant_matrix.parse_dimension_spec(bad)
        assert grounding_checks.dimension_shape_error(bad) is not None
        with pytest.raises(so_catalog.Stage0ValidationError):
            so_catalog.validate_compile_options({'dimension_shape': bad})


def _factory_intent_contract(
    *,
    dimension_shape,
    deliveries: int,
    locked_data: bool = False,
    model_name: str = 'Granite-4.0-H-Tiny',
    contract_id: str = 'auto-intake-triplet',
) -> dict:
    stock_rev = '9048bad8d6e3a0f9f1726e238e451181c7e02613'
    if locked_data:
        objective_req = (
            f'Improve {model_name} decode speed on Bluezone while keeping Q4_K_M weights, '
            'f16 KV cache, and exact greedy parity fixed.'
        )
        scope_block = {'means': 'open', 'parts': []}
        in_target_terms = {'requirements': ['c-decode'], 'optional': True}
        obj_kind = 'improve'
    else:
        objective_req = f'Optimize {model_name} on Bluezone across Compute, Data, and Runtime combinations.'
        scope_block = {
            'means': 'named',
            'parts': [{'node_type': 'prefix-reuse', 'role': 'changed', 'why': 'Add opt-in prefix KV state reuse.'}],
        }
        in_target_terms = {'changes': [{'part': 'prefix-reuse'}]}
        obj_kind = 'change'

    obligations = [
        {
            'id': 'O1',
            'form': 'provide',
            'statement': 'Provide source change against baseline llama.cpp.',
            'from': {'origin': 'kind', 'item': 'SOURCE'},
            'deliverable': {'kind': 'source_change'},
            'arms': ['candidate'],
            'judged_by': 'inspection',
            'verdict': {'rule': 'Patch applies cleanly.', 'instrument': 'git diff inspector'},
        },
        {
            'id': 'O2',
            'form': 'provide',
            'statement': 'Collect comparable per-arm evidence covering c-decode.',
            'from': {'origin': 'kind', 'item': 'EVIDENCE'},
            'deliverable': {'kind': 'evidence', 'per_arm': True, 'verifies': ['c-decode']},
            'arms': ['stock', 'candidate'],
            'judged_by': 'inspection',
            'verdict': {'rule': 'Per-arm evidence covers all arms.', 'instrument': 'evidence validator'},
            'depends_on': ['O1'],
        },
    ]
    if locked_data:
        obligations.append({
            'id': 'O3',
            'form': 'invariant',
            'statement': 'Greedy output tokens match baseline stock bit-for-bit on lossless f16 KV cache.',
            'from': {'origin': 'output_level'},
            'observe': 'greedy output tokens across stock and candidate arms',
            'arms': ['stock', 'candidate'],
            'level': 'bit_exact',
            'judged_by': 'comparison',
            'verdict': {'rule': 'Greedy tokens match stock bit-for-bit.', 'instrument': 'token comparator'},
            'depends_on': ['O2'],
        })

    return {
        'schema': 'intent.contract/2',
        'contract': {'id': contract_id, 'version': 1, 'disposition': 'resolved', 'state': 'accepted'},
        'objective': {'kind': obj_kind, 'request': objective_req, 'in_target_terms': in_target_terms},
        'subject': {
            'engine': {
                'name': 'llama.cpp',
                'repository': 'https://github.com/ggml-org/llama.cpp',
                'revision': stock_rev,
                'stock_revision': stock_rev,
            },
            'model': {'name': model_name, 'quant': 'Q4_K_M'},
            'machine': {
                'name': 'bluezone-sm89',
                'hardware': '2x RTX 4080 SUPER',
                'platform': {'cuda': '13.2', 'sm': 'sm_89', 'gpu_count': 2},
            },
        },
        'scope': scope_block,
        'delivery': {
            'mode': 'source_only',
            'min_deliveries': deliveries,
            'max_deliveries': deliveries,
            'distinct': True,
        },
        'execution_constraints': {'dimension_shape': dimension_shape},
        'measurement': {
            'arms': [
                {'id': 'stock', 'role': 'stock', 'settings': 'Unmodified baseline llama.cpp.'},
                {'id': 'candidate', 'role': 'candidate', 'from': 'stock', 'settings': 'Candidate wave arm.'},
            ],
            'held_equal': ['Identical bluezone-sm89 hardware and checkpoint.'],
            'observed': {'c-decode': {'quantity': 'decode_rate', 'kind': 'objective', 'unit': 'tok/s'}},
        },
        'obligations': obligations,
    }


@pytest.mark.parametrize(
    ('shape', 'deliveries', 'locked_data', 'expected_axes'),
    [
        ('auto', 16, True, {'C': 4, 'D': 1, 'R': 4}),
        ('auto', 6, True, {'C': 3, 'D': 1, 'R': 2}),
        ('auto', 16, False, {'C': 4, 'D': 2, 'R': 2}),
        ('auto', 6, False, {'C': 3, 'D': 2, 'R': 1}),
        ('2x8', 16, False, {'axis_0': 2, 'axis_1': 8}),
        ('3x2x1', 6, False, {'C': 3, 'D': 2, 'R': 1}),
        ('2x4x4x2', 64, False, {'axis_0': 2, 'axis_1': 4, 'axis_2': 4, 'axis_3': 2}),
        ({'attn': 4, 'kv': 2}, 8, False, {'attn': 4, 'kv': 2}),
    ],
)
def test_triplet_case_a_auto_and_n_axis_pass_full_planner_intake_and_scheduler(
    tmp_path: Path, shape, deliveries: int, locked_data: bool, expected_axes: dict[str, int],
):
    """Case A (trigger + valid): full boundary through intent-contract-2.schema.json, requirements, ai_planner, and scheduler."""
    doc = _factory_intent_contract(
        dimension_shape=shape,
        deliveries=deliveries,
        locked_data=locked_data,
        model_name='LFM2.5-24B-A2B' if (shape == 'auto' and deliveries == 6) else 'Granite-4.0-H-Tiny',
    )
    # 1. Real YAML round-trip + intent-contract-2.schema.json validation (NO schema bypass).
    raw_yaml = requirements.dump_yaml(doc)
    parsed = requirements.parse_text(raw_yaml)
    assert requirements.problems(parsed) == []
    assert requirements.grounding_problems(parsed, raw_yaml=raw_yaml) == []

    # 2. delivery_info enables matrix_wave so PlanIR relaxes deliveries > MAX_STEPS - 1.
    dinfo = requirements.delivery_info(parsed)
    assert dinfo.get('matrix_wave') is True, dinfo

    # 3. factory.contract/2 projection succeeds.
    fc = requirements.contract_of(parsed)
    assert fc['extensions']['factory.intent-seam']['dimension_shape'] == shape

    # 4. ai_planner.admit_contract admits cleanly.
    admission = ai_planner.admit_contract(parsed, raw_contract_yaml=raw_yaml)
    assert admission['admitted'] is True, admission
    assert admission['delivery'].get('matrix_wave') is True

    # 5. plan_select + plan_ir accept a single deliver sink even when deliveries >= 16.
    if not locked_data:
        cat = plan_catalog.load()
        sel = plan_select.context(parsed, cat)
        ir = {
            'format': plan_ir.FORMAT,
            'steps': [
                {'id': 'inspect_engine', 'kind': 'inspect', 'objective': 'Inspect baseline.', 'depends_on': []},
                {
                    'id': 'integrate_prefix',
                    'kind': 'integrate',
                    'parts': ['prefix-reuse'],
                    'objective': 'Implement prefix reuse.',
                    'depends_on': ['inspect_engine'],
                },
                {
                    'id': 'deliver_wave',
                    'kind': 'deliver',
                    'arm': 'candidate',
                    'objective': 'Deliver matrix wave candidate.',
                    'depends_on': ['integrate_prefix'],
                },
            ],
        }
        assert plan_ir.problems(ir, sel, catalog=cat) == []

    # 6. scheduler.matrix_wave_options + ai_planner._task_bundle resolve concrete axes without raising ValueError.
    wave_opts = scheduler.matrix_wave_options(parsed['execution_constraints'], task_input=parsed)
    assert wave_opts['dimension_shape'] == expected_axes
    assert 1 <= math.prod(wave_opts['dimension_shape'].values()) <= 4096

    bare_opts = scheduler.matrix_wave_options(parsed['execution_constraints'])
    assert isinstance(bare_opts['dimension_shape'], dict)
    assert 1 <= math.prod(bare_opts['dimension_shape'].values()) <= 4096

    task = ai_planner._task_bundle(parsed, {'node_contracts': {'nodes': []}}, tmp_path / 'c.json', tmp_path / 'p.json')
    assert task['constraints']['dimension_shape'] == expected_axes


@pytest.mark.parametrize(
    'bad_shape',
    [
        '100x100x100',
        'auto-invalid',
        'auto-bad',
        '0x4',
        {'C': 4097},
        {'C': 100, 'D': 100, 'R': 100},
        {'C': 4, 'compute': 4},
        None,
    ],
)
def test_triplet_case_b_invalid_and_oversized_shapes_rejected_at_intake_and_scheduler(bad_shape):
    """Case B (deliberate counterexample): invalid/oversized shapes MUST fail closed everywhere."""
    doc = _factory_intent_contract(dimension_shape=bad_shape, deliveries=16, locked_data=False)

    probs = requirements.problems(doc)
    assert probs, f'Expected requirements.problems() to reject {bad_shape!r}'
    assert any('dimension_shape' in p for p in probs), (bad_shape, probs)

    dinfo = requirements.delivery_info(doc)
    assert not dinfo.get('matrix_wave'), (bad_shape, dinfo)

    admission = ai_planner.admit_contract(doc)
    assert admission['admitted'] is False, (bad_shape, admission)
    assert admission['problems'] and json.dumps(admission)

    with pytest.raises(ValueError):
        scheduler.matrix_wave_options({'dimension_shape': bad_shape})


def test_triplet_cli_compile_auto_and_2x8_reach_admit_contract_and_task_bundle(tmp_path: Path):
    """Real subprocess intent_compile.py ground+verify with --dimension-shape auto and 2x8 passes full Factory intake."""
    spec = yaml.safe_load(
        (ONTO_ROOT / 'examples' / 'specs' / 'granite-4.0-h-tiny-on-bluezone-sm89.target.yaml').read_text(encoding='utf-8')
    )
    reqs = spec['contract']['requirements']
    decode_rid = next(r['id'] for r in reqs if r.get('quantity') == 'decode_rate')
    peak_rid = next(r['id'] for r in reqs if r.get('quantity') == 'peak_memory')
    other_rids = [r['id'] for r in reqs if r['id'] not in {decode_rid, peak_rid}]
    stock_rev = '9048bad8d6e3a0f9f1726e238e451181c7e02613'

    for label, shape_arg, count, expected_axes in (
        ('auto16', 'auto', 16, {'C': 4, 'D': 2, 'R': 2}),
        ('shape2x8', '2x8', 16, {'axis_0': 2, 'axis_1': 8}),
    ):
        work = tmp_path / label
        req_file = tmp_path / f'{label}_req.json'
        req_file.write_text(
            json.dumps({
                'origin': f'test-{label}',
                'description': (
                    'Optimize llama.cpp for Granite-4.0-H-Tiny on Bluezone (bluezone-sm89, 2x RTX 4080 SUPER) '
                    'and add prefix KV state reuse across Compute, Data, and Runtime combinations.'
                ),
                'target': {'model': 'Granite-4.0-H-Tiny', 'hardware': 'Bluezone (bluezone-sm89, 2x RTX 4080 SUPER)'},
                'source': {'repository': 'https://github.com/ggml-org/llama.cpp', 'revision': stock_rev},
            }),
            encoding='utf-8',
        )
        grd = _run_py(
            str(COMPILER_CLI), 'ground',
            '--input', str(req_file),
            '--id', f'granite-{label}',
            '--target', GRANITE_TARGET,
            '--delivery-mode', 'source_only',
            '--min-deliveries', str(count),
            '--max-deliveries', str(count),
            '--dimension-shape', shape_arg,
            '--out-dir', str(work),
        )
        assert grd.returncode == 0, grd.stdout + grd.stderr
        decision = {
            'schema': 'intent.decision/1',
            'request_id': f'granite-{label}',
            'written_by': {'agent': 'triplet-test', 'instructions': 'SKILL.md'},
            'objective': {
                'kind': 'change',
                'in_target_terms': {'changes': [{'part': 'prefix-reuse'}], 'observed_by': decode_rid},
            },
            'scope': {
                'parts': [{'node_type': 'prefix-reuse', 'role': 'changed', 'why': 'Add opt-in prefix KV state reuse.'}],
            },
            'arms': {
                'list': [
                    {'id': 'stock', 'role': 'stock', 'is': 'Baseline llama.cpp.', 'settings': 'Unmodified baseline.'},
                    {'id': 'candidate', 'role': 'candidate', 'from': 'stock', 'is': 'Candidate arm.', 'settings': 'With prefix reuse.'},
                ],
                'held_equal': ['Identical bluezone-sm89 hardware and Granite-4.0-H-Tiny checkpoint.'],
            },
            'not_observed': [{'requirement': rid, 'because': 'Out of scope for intake triplet.'} for rid in other_rids],
            'obligations': [
                {
                    'id': 'O1', 'form': 'provide',
                    'statement': 'Provide source patch adding opt-in prefix KV state reuse.',
                    'from': {'origin': 'kind', 'item': 'SOURCE', 'quote': 'add prefix KV state reuse'},
                    'deliverable': {'kind': 'source_change'}, 'arms': ['candidate'], 'judged_by': 'inspection',
                    'verdict': {'rule': 'Patch applies cleanly.', 'instrument': 'git diff inspector'},
                },
                {
                    'id': 'O2', 'form': 'provide',
                    'statement': f'Collect per-arm evidence covering {decode_rid} and {peak_rid}.',
                    'from': {'origin': 'kind', 'item': 'EVIDENCE'},
                    'deliverable': {'kind': 'evidence', 'per_arm': True, 'verifies': [decode_rid, peak_rid]},
                    'arms': ['stock', 'candidate'], 'judged_by': 'inspection',
                    'verdict': {'rule': 'Per-arm evidence covers all arms.', 'instrument': 'evidence validator'},
                    'depends_on': ['O1'],
                },
                {
                    'id': 'O3', 'form': 'bound',
                    'statement': f'Prefix reuse activates and improves {decode_rid} over stock.',
                    'from': {'origin': 'kind', 'item': 'ACTS', 'quote': 'add prefix KV state reuse'},
                    'observe': f'prefix reuse activation and {decode_rid} across stock and candidate',
                    'bound': {'relation': 'above_ref', 'basis': 'relative_to_ref', 'quantity': 'decode_rate', 'against': 'stock'},
                    'arms': ['candidate', 'stock'], 'judged_by': 'comparison',
                    'verdict': {'rule': 'Candidate improves decode_rate over stock.', 'instrument': 'bluezone benchmark'},
                    'depends_on': ['O2'],
                },
                {
                    'id': 'O4', 'form': 'invariant',
                    'statement': 'Greedy output tokens match baseline stock bit-for-bit on lossless f16 KV cache.',
                    'from': {'origin': 'output_level'},
                    'observe': 'greedy output tokens across stock and candidate arms',
                    'arms': ['stock', 'candidate'], 'level': 'bit_exact', 'judged_by': 'comparison',
                    'verdict': {'rule': 'Greedy tokens match stock bit-for-bit.', 'instrument': 'token comparator'},
                    'depends_on': ['O2'],
                },
            ],
        }
        (work / 'decision.yaml').write_text(requirements.dump_yaml(decision), encoding='utf-8', newline='\n')
        ver = _run_py(str(COMPILER_CLI), 'verify', '--work-dir', str(work))
        assert ver.returncode == 0 and '0 findings' in ver.stdout, ver.stdout + ver.stderr

        # Full Factory planner_intake + admit_contract + _task_bundle
        loaded = requirements.load(work / 'contract.yaml')
        assert loaded['execution_constraints']['dimension_shape'] == shape_arg
        assert requirements.delivery_info(loaded).get('matrix_wave') is True
        admitted = ai_planner.admit_contract(loaded, raw_contract_yaml=(work / 'contract.yaml').read_bytes())
        assert admitted['admitted'] is True, admitted
        task = ai_planner._task_bundle(loaded, {'node_contracts': {'nodes': []}}, work / 'c.json', work / 'p.json')
        assert task['constraints']['dimension_shape'] == expected_axes


def test_scheduler_plan_matrix_batch_accepts_auto_and_tla_timeout_cleans_metadir(tmp_path: Path, monkeypatch):
    slots = (
        _make_slot('C_k', 4, dimension='C'),
        _make_slot('D_k', 1, dimension='D'),
        _make_slot('R_k', 4, dimension='R'),
    )
    wave = scheduler.plan_matrix_batch(
        slots,
        task={'constraints': {'dimension_shape': 'auto', 'delivery': {'min_deliveries': 6, 'max_deliveries': 6}}},
        ranking_mode='post_cartesian',
    )
    assert len(wave) == 6
    assert all(c.choices['D_k'] == 'stock' for c in wave)

    # Prove tla_check.run_tlc removes states-<cfg> metadir even on TimeoutExpired.
    metadir = tmp_path / 'states-safety'

    def fake_run(*_args, **_kwargs):
        metadir.mkdir(parents=True, exist_ok=True)
        (metadir / 'big.chkpt').write_bytes(b'x' * 1024)
        raise subprocess.TimeoutExpired(cmd=['java'], timeout=1, output='partial', stderr='')

    monkeypatch.setattr(tla_check, 'tools', lambda: ('java', Path('tla2tools.jar')))
    monkeypatch.setattr(tla_check.subprocess, 'run', fake_run)
    out, timed_out, _ = tla_check.run_tlc(tmp_path, 'safety', timeout=1)
    assert timed_out is True
    assert 'partial' in out
    assert not metadir.exists()
    assert (tmp_path / 'safety.out').is_file()
