"""Tests for the Deliverable Activation Envelope and runtime security policy (Wave 2.1)."""
from __future__ import annotations

import pytest

from jiuwenswarm.factory import bluezone_screen as screen
from jiuwenswarm.factory import contract_v2
from jiuwenswarm.factory.lab_manager import LabManager, dispatch as lab_dispatch, task_problems
from jiuwenswarm.factory.store import Store


@pytest.fixture
def lab_setup(tmp_path, monkeypatch):
    monkeypatch.setenv('FACTORY_LAB_MAILBOX', str(tmp_path / 'mailbox'))
    with Store(tmp_path / 'factory') as store:
        store.create_task(dict(
            task_id='t-act',
            objective='Verify deliverable activation envelope',
            contract_id='star-deepseek-v2',
        ))
        manager = LabManager(store, route='mailbox')
        subjects = {
            'stock': dict(kind='stock', identity=dict(name='stock')),
            'cand': dict(kind='stock', identity=dict(name='cand')),
        }
        yield store, manager, subjects


def test_draft_task_preserves_backwards_compatibility_when_arm_runtimes_omitted(lab_setup):
    _, manager, subjects = lab_setup
    draft = manager.draft_task('t-act', {'A': 'stock', 'C3': 'cand'}, subjects)
    assert draft['problems'] == []
    assert draft['lab_task']['arms'] == {
        'A': {'subject': 'stock'},
        'C3': {'subject': 'cand'},
    }


def test_draft_task_emits_activation_envelope_and_composes_cleanly(lab_setup):
    _, manager, subjects = lab_setup
    draft = manager.draft_task(
        't-act',
        {'A': 'stock', 'C3': 'cand'},
        subjects,
        arm_runtimes={
            'C3': {
                'env': {
                    'LLAMA_MOE_BLOCK_FUSE': '1',
                    'GGML_CUDA_GRANITE_SSM_DECODE': '1',
                    'LLAMA_WORKSPACE_BUDGET_MIB': '2048',
                },
                'args': ['--flash-attn', 'on', '--ubatch-size', '512'],
                'activation_markers': ['moe_block_fuser: active', 'granite_ssm_decode: active'],
            },
        },
    )
    assert draft['problems'] == []
    assert draft['lab_task']['arms']['A'] == {'subject': 'stock'}
    c3 = draft['lab_task']['arms']['C3']
    assert c3['subject'] == 'cand'
    assert c3['env'] == {
        'LLAMA_MOE_BLOCK_FUSE': '1',
        'GGML_CUDA_GRANITE_SSM_DECODE': '1',
        'LLAMA_WORKSPACE_BUDGET_MIB': '2048',
    }
    assert c3['args'] == ['--flash-attn', 'on', '--ubatch-size', '512']
    assert c3['activation_markers'] == ['moe_block_fuser: active', 'granite_ssm_decode: active']
    assert contract_v2.schema_errors(draft['lab_task'], 'lab-task-1.schema.json') == []

    loaded_contract, digest = manager._contract(manager.store.get_task('t-act'), None)
    assert task_problems(draft['lab_task'], loaded_contract, digest) == []

    decoded = screen.arm_runtime(c3)
    assert decoded['switches'] == {
        'LLAMA_MOE_BLOCK_FUSE': True,
        'GGML_CUDA_GRANITE_SSM_DECODE': True,
    }
    assert decoded['env'] == {'LLAMA_WORKSPACE_BUDGET_MIB': '2048'}
    assert decoded['launch'] == {'--flash-attn': 'on', '--ubatch-size': '512'}
    assert decoded['activation_markers'] == ['moe_block_fuser: active', 'granite_ssm_decode: active']
    launch_args, launch_env = screen.launch(decoded)
    assert launch_args == ['--flash-attn', 'on', '--ubatch-size', '512']
    assert launch_env == {
        'LLAMA_MOE_BLOCK_FUSE': '1',
        'GGML_CUDA_GRANITE_SSM_DECODE': '1',
        'LLAMA_WORKSPACE_BUDGET_MIB': '2048',
    }


def test_draft_task_accepts_explicit_cc_declared_env_key_and_rejects_unknown_arm(lab_setup):
    _, manager, subjects = lab_setup
    draft = manager.draft_task(
        't-act',
        {'A': 'stock', 'C3': 'cand'},
        subjects,
        arm_runtimes={'C3': {'env': {'CUSTOM_CC_GATE': '1'}}},
        allowed_env_keys={'CUSTOM_CC_GATE'},
    )
    assert draft['problems'] == []
    assert draft['lab_task']['arms']['C3'] == {
        'subject': 'cand',
        'env': {'CUSTOM_CC_GATE': '1'},
    }

    with pytest.raises(ValueError, match='arm_runtimes'):
        manager.draft_task(
            't-act',
            {'A': 'stock', 'C3': 'cand'},
            subjects,
            arm_runtimes={'NONEXISTENT_ARM': {'env': {'LLAMA_MOE_BLOCK_FUSE': '1'}}},
        )


def test_draft_task_dispatch_accepts_arm_runtimes_and_blocks_allowed_env_keys(lab_setup):
    store, _, subjects = lab_setup
    result = lab_dispatch(store, 't-act', 'draft_task', {
        'arm_subjects': {'A': 'stock', 'C3': 'cand'},
        'subjects': subjects,
        'arm_runtimes': {
            'C3': {
                'env': {'AI4R_FUSE_SSM': '1'},
                'args': ['--flash-attn', 'on'],
                'activation_markers': ['ai4r_fuse_ssm: active'],
            },
        },
    })
    assert result['problems'] == []
    assert result['lab_task']['arms']['C3']['env'] == {'AI4R_FUSE_SSM': '1'}

    with pytest.raises(ValueError):
        lab_dispatch(store, 't-act', 'draft_task', {
            'arm_subjects': {'A': 'stock', 'C3': 'cand'},
            'subjects': subjects,
            'arm_runtimes': {'C3': {'env': {'CUSTOM_CC_GATE': '1'}}},
            'allowed_env_keys': ['CUSTOM_CC_GATE'],
        })


@pytest.mark.parametrize('key,value', [
    ('LLAMA_MOE_BLOCK_FUSE', '1'),
    ('LLAMA_MOE_BLOCK_FUSE', '0'),
    ('GGML_CUDA_GRANITE_SSM_DECODE', '1'),
    ('GGML_CUDA_GRAPH_OPT', '1'),
    ('AI4R_FUSE_SSM', '1'),
    ('FACTORY_OPT_TEST', '1'),
    ('LLAMA_WORKSPACE_BUDGET_MIB', '2048'),
    ('LLAMA_EXPERT_PRELOAD_MAX_SHARE', '0.50'),
])
def test_arm_runtime_and_launch_accept_safe_namespace_switches(key, value):
    arm = {'env': {key: value}, 'args': ['--flash-attn', 'on'], 'activation_markers': ['kernel: active']}
    runtime = screen.arm_runtime(arm)
    args, env = screen.launch(runtime)
    assert args == ['--flash-attn', 'on']
    assert env == {key: value}
    assert runtime['activation_markers'] == ['kernel: active']


def test_arm_runtime_and_launch_accept_cc_declared_allowed_keys():
    arm = {'env': {'GRANITE_CUSTOM_SWITCH': '1', 'GRANITE_TILE_N': '64'}}
    with pytest.raises(ValueError, match='environment'):
        screen.arm_runtime(arm)

    allowed = {'GRANITE_CUSTOM_SWITCH', 'GRANITE_TILE_N'}
    runtime = screen.arm_runtime(arm, allowed_env_keys=allowed)
    assert runtime == {
        'switches': {'GRANITE_CUSTOM_SWITCH': True},
        'env': {'GRANITE_TILE_N': '64'},
    }
    args, env = screen.launch(runtime, allowed_env_keys=allowed)
    assert args == []
    assert env == {'GRANITE_CUSTOM_SWITCH': '1', 'GRANITE_TILE_N': '64'}


def test_bounded_cli_args_and_canonical_aliases():
    rt_long = screen.arm_runtime({
        'args': [
            '--batch-size', '1024',
            '--ubatch-size', '256',
            '--flash-attn', 'on',
            '--threads', '8',
            '--threads-batch', '16',
            '--cache-type-k', 'q8_0',
            '--cache-type-v', 'f16',
        ],
    })
    rt_short = screen.arm_runtime({
        'args': [
            '-b', '1024',
            '-ub', '256',
            '-fa', 'on',
            '-t', '8',
            '-tb', '16',
            '-ctk', 'q8_0',
            '-ctv', 'f16',
        ],
    })
    assert rt_long == rt_short
    args, env = screen.launch(rt_long)
    assert env == {}
    assert args == [
        '--batch-size', '1024',
        '--cache-type-k', 'q8_0',
        '--cache-type-v', 'f16',
        '--flash-attn', 'on',
        '--threads', '8',
        '--threads-batch', '16',
        '--ubatch-size', '256',
    ]


def test_merged_runtime_and_delivery_key_distinguish_novel_switches():
    base = {'base_commit': '1' * 40, 'head_tree': '2' * 40}
    build_rt = {
        'switches': {'LLAMA_MOE_BLOCK_FUSE': False},
        'activation_markers': ['build_marker: active'],
    }
    arm_on = screen.arm_runtime({
        'env': {'LLAMA_MOE_BLOCK_FUSE': '1', 'GGML_CUDA_GRANITE_SSM_DECODE': '1'},
        'activation_markers': ['moe_block_fuser: active'],
    })
    merged_on = screen.merged_runtime(build_rt, arm_on)
    assert build_rt['switches'] == {'LLAMA_MOE_BLOCK_FUSE': False}
    assert merged_on['switches'] == {
        'LLAMA_MOE_BLOCK_FUSE': True,
        'GGML_CUDA_GRANITE_SSM_DECODE': True,
    }
    assert merged_on['activation_markers'] == ['build_marker: active', 'moe_block_fuser: active']

    row_off = {'source': base, 'runtime': build_rt}
    row_on = {'source': base, 'runtime': merged_on}
    assert screen.delivery_key(row_off) != screen.delivery_key(row_on)


@pytest.mark.parametrize('forbidden_key', [
    'LD_PRELOAD',
    'LD_LIBRARY_PATH',
    'LD_AUDIT',
    'DYLD_INSERT_LIBRARIES',
    'PATH',
    'PYTHONPATH',
    'PYTHONSTARTUP',
    'CUDA_VISIBLE_DEVICES',
    'CUDA_DEVICE_ORDER',
    'HOME',
    'TMPDIR',
    'SHELL',
    'USER',
    'OPENAI_API_KEY',
    'HF_TOKEN',
    'COCKPIT_OPERATOR_TOKEN',
    'FACTORY_AGENT_API_KEY',
    'LLAMA_ARG_MODEL',
    'LLAMA_ARG_HOST',
    'LLAMA_ARG_PORT',
    'LLAMA_API_KEY',
])
def test_security_negative_controls_reject_forbidden_env_keys(lab_setup, forbidden_key):
    _, manager, subjects = lab_setup
    with pytest.raises(ValueError, match='environment'):
        screen.arm_runtime({'env': {forbidden_key: '1'}})
    with pytest.raises(ValueError, match='environment'):
        screen.arm_runtime({'env': {forbidden_key: '1'}}, allowed_env_keys={forbidden_key})
    with pytest.raises(ValueError, match='environment'):
        screen.launch({'env': {forbidden_key: '1'}}, allowed_env_keys={forbidden_key})
    with pytest.raises(ValueError, match='environment'):
        screen.launch({'switches': {forbidden_key: True}}, allowed_env_keys={forbidden_key})
    with pytest.raises(ValueError, match='environment'):
        manager.draft_task(
            't-act',
            {'A': 'stock', 'C3': 'cand'},
            subjects,
            arm_runtimes={'C3': {'env': {forbidden_key: '1'}}},
            allowed_env_keys={forbidden_key},
        )


@pytest.mark.parametrize('bad_env', [
    {'LLAMA_MOE_BLOCK_FUSE': '1\x00evil'},
    {'LLAMA_MOE_BLOCK_FUSE': '1\nLD_PRELOAD=/tmp/x.so'},
    {'LLAMA_MOE_BLOCK_FUSE': '1\r\nfoo'},
    {'LLAMA_MOE_BLOCK_FUSE': '1' * 129},
    {'LLAMA_MOE_BLOCK_FUSE': ''},
    {'LLAMA_MOE_BLOCK_FUSE': 1},
    {'LLAMA_MOE_BLOCK_FUSE': '../etc/passwd'},
    {'LLAMA_MOE_BLOCK_FUSE': '/tmp/evil.so'},
    {'LLAMA_MOE_BLOCK_FUSE': 'C:\\Windows\\System32'},
    {'LLAMA_MOE_BLOCK_FUSE': '$(whoami)'},
    {'LLAMA_MOE_BLOCK_FUSE': '1;id'},
    {'LLAMA_MAMBA_BLOCK_FUSE': 'yes'},
    {'llama_moe_block_fuse': '1'},
    {'LLAMA_': '1'},
    {'UNPREFIXED_KEY': '1'},
])
def test_security_negative_controls_reject_bad_env_values_and_keys(bad_env):
    with pytest.raises(ValueError, match='environment'):
        screen.arm_runtime({'env': bad_env})


@pytest.mark.parametrize('bad_args', [
    ['-m', '/models/other.gguf'],
    ['--model', 'other.gguf'],
    ['--host', '0.0.0.0'],
    ['--port', '8000'],
    ['--api-key', 'secret'],
    ['--batch-size', '../etc/passwd'],
    ['--flash-attn', '../../evil'],
    ['--cache-type-k', '../f16'],
    ['--cache-type-k', 'invalid_quant'],
    ['--batch-size', '0'],
    ['--batch-size', '4097'],
    ['--threads', '0'],
    ['--threads', '257'],
    ['--batch-size'],
    ['--flash-attn', 'on', '--flash-attn', 'off'],
    ['--flash-attn', 'on', '-fa', 'off'],
    ['--batch-size', '16\n--port\n9999'],
    ['--batch-size', '16\x00'],
])
def test_security_negative_controls_reject_forbidden_cli_args(lab_setup, bad_args):
    _, manager, subjects = lab_setup
    with pytest.raises(ValueError):
        screen.arm_runtime({'args': bad_args})
    with pytest.raises(ValueError):
        manager.draft_task(
            't-act',
            {'A': 'stock', 'C3': 'cand'},
            subjects,
            arm_runtimes={'C3': {'args': bad_args}},
        )


@pytest.mark.parametrize('bad_markers', [
    'moe_block_fuser: active',
    [''],
    ['   '],
    ['moe_block_fuser: active\x00'],
    ['moe_block_fuser: active\nforged'],
    ['m' * 129],
    ['/home/user/secret'],
    ['../traversal'],
    [f'marker_{i}: active' for i in range(33)],
])
def test_security_negative_controls_reject_invalid_activation_markers(lab_setup, bad_markers):
    _, manager, subjects = lab_setup
    with pytest.raises(ValueError):
        screen.arm_runtime({'activation_markers': bad_markers})
    with pytest.raises(ValueError):
        manager.draft_task(
            't-act',
            {'A': 'stock', 'C3': 'cand'},
            subjects,
            arm_runtimes={'C3': {'activation_markers': bad_markers}},
        )


@pytest.mark.parametrize('mode', ['ngram-mod', 'ngram-simple', 'ngram-map-k', 'ngram-cache'])
def test_speculation_combined_with_novel_switch_roundtrips(mode):
    base_rt = {
        'speculation': {'mode': mode, 'lookup': 4, 'batch': 4},
        'switches': {'LLAMA_MOE_BLOCK_FUSE': True, 'GGML_CUDA_GRANITE_SSM_DECODE': True},
    }
    args, env = screen.launch(base_rt)
    decoded = screen.arm_runtime({'args': args, 'env': env})
    assert decoded == base_rt
    assert screen.launch(screen.merged_runtime({}, decoded)) == (args, env)
    with pytest.raises(ValueError):
        screen.arm_runtime({'args': args, 'env': dict(env, LLAMA_M6_MAMBA_SPEC_BATCH='999')})


@pytest.mark.parametrize('mode', ['ngram-mod', 'ngram-simple', 'ngram-map-k', 'ngram-cache'])
@pytest.mark.parametrize('batch', range(2, 9))
def test_pinned_ngram_arm_roundtrip_backwards_compat(mode, batch):
    runtime = {'speculation': dict(mode=mode, lookup=4, batch=batch)}
    args, env = screen.launch(runtime)
    arm = dict(args=args, env=env)
    assert screen.arm_runtime(arm) == runtime
    assert screen.launch(screen.merged_runtime({}, screen.arm_runtime(arm))) == (args, env)


@pytest.mark.parametrize('batch', [None, '1', '9', '02', '-2', 2, 'Ⅵ', ''])
def test_ngram_cache_requires_canonical_batch(batch):
    env = {} if batch is None else {'LLAMA_M6_MAMBA_SPEC_BATCH': batch}
    with pytest.raises(ValueError, match='batch'):
        screen.arm_runtime(dict(args=['--spec-type', 'ngram-cache'], env=env))


def test_merged_runtime_preserves_legacy_override_and_switch_env_precedence():
    defaults = {
        'speculation': {'mode': 'ngram-mod', 'batch': 4},
        'switches': {'LLAMA_MAMBA_BLOCK_FUSE': True, 'LLAMA_WORKSPACE_BUDGET': True},
        'env': {'LLAMA_WORKSPACE_BUDGET_MIB': '1024'},
    }
    arm = screen.arm_runtime({
        'env': {'LLAMA_MAMBA_BLOCK_FUSE': '0', 'LLAMA_WORKSPACE_BUDGET_MIB': '2048'},
        'args': ['--batch-size', '512'],
    })
    merged = screen.merged_runtime(defaults, arm)
    assert defaults['switches']['LLAMA_MAMBA_BLOCK_FUSE'] is True
    assert defaults['env']['LLAMA_WORKSPACE_BUDGET_MIB'] == '1024'
    args, env = screen.launch(merged)
    assert env['LLAMA_MAMBA_BLOCK_FUSE'] == '0'
    assert env['LLAMA_WORKSPACE_BUDGET'] == '1'
    assert env['LLAMA_WORKSPACE_BUDGET_MIB'] == '2048'
    assert '--spec-type' in args and args[-2:] == ['--batch-size', '512']

    base = {'base_commit': '1' * 40, 'head_tree': '2' * 40}
    a = {'source': base, 'runtime': {'speculation': {'mode': 'ngram-cache', 'batch': 4}}}
    b = {'source': base, 'runtime': {'speculation': {'mode': 'ngram-cache', 'batch': 4, 'lookup': 8, 'exact': False}}}
    assert screen.delivery_key(a) == screen.delivery_key(b)
