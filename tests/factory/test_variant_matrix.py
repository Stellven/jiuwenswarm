"""Host matrix tests. Git fixtures are real, and no agent or Lab GPU is needed."""

from dataclasses import replace
import hashlib
from itertools import product
import os
import subprocess

import pytest

from jiuwenswarm.factory import scheduler_direct, tactics_ledger, targets
from jiuwenswarm.factory.variant_matrix import (
    DEFAULT_GRANITE_GPU_SLOTS,
    DEFAULT_MIMO_SLOTS,
    SlotOption,
    SlotSpec,
    VariantCombo,
    compose_variant_tree,
    plan_exploration_batch,
    validate_slot_disjointness,
)


def git(repo, *args):
    env = dict(os.environ, GIT_AUTHOR_DATE='2026-12-09T12:00:00Z', GIT_COMMITTER_DATE='2026-12-09T12:00:00Z')
    return subprocess.check_output(
        ['git', '-C', str(repo), '-c', 'user.name=Matrix Test', '-c', 'user.email=test@localhost', *args],
        env=env, stderr=subprocess.PIPE,
    )


def slot(name, patterns=None, *options, merge_hook=None):
    return SlotSpec(name, (name + '.cpp',) if patterns is None else patterns,
                    (SlotOption('stock'), *options), merge_hook)


def combo(slots, choices):
    return VariantCombo(tuple((spec, next(option for option in spec.options if option.name == name))
                              for spec, name in zip(slots, choices, strict=True)))


def test_disjoint_recursive_globs_and_default_mimo_slots():
    validate_slot_disjointness(DEFAULT_MIMO_SLOTS)
    validate_slot_disjointness([slot('a', ('src/**/attn[0-2].cpp',)), slot('b', ('src/**/attn[3-9].cpp',))])
    validate_slot_disjointness([slot('a', ('src/*.h',)), slot('b', ('src/sub/*.h',))])


def test_bluezone_granite_gpu_target_and_slots():
    validate_slot_disjointness(DEFAULT_GRANITE_GPU_SLOTS)
    slots = {spec.name: spec for spec in DEFAULT_GRANITE_GPU_SLOTS}
    assert {name: spec.owned_paths for name, spec in slots.items()} == {
        'C_cuda_quant': ('ggml/src/ggml-cuda/hooks/cuda_mmvq_*.cuh',),
        'C_cuda_ssm': ('ggml/src/ggml-cuda/hooks/cuda_ssm_*.cuh',),
        'C_graph_fuse': ('src/models/hooks/granite_*.inc',),
        'D_hybrid_mem': ('src/hooks/hybrid_*.inc',),
        'D_pack': (),
        'R_spec': (),
        'R_gpu_runtime': (),
    }
    assert all(spec.merge_hook is None for spec in slots.values())
    runtime = slots['R_gpu_runtime']
    with pytest.raises(ValueError, match='requires owned_paths'):
        validate_slot_disjointness([replace(runtime, options=(*runtime.options, SlotOption('patched', b'patch')))])

    assert targets.profile('bluezone-sm89') == 'bluezone-sm89'
    assert targets.labels('bluezone-sm89') == {
        'campaign.target.profile': 'bluezone-sm89',
        'factory.target.architecture': 'amd64',
        'factory.target.cuda': '12.8',
        'factory.target.sm': '89',
    }


@pytest.mark.parametrize(('left', 'right'), [
    ('src/*.cpp', 'src/llama-context.cpp'),
    ('src/**/file?.cpp', 'src/file[0-9].cpp'),
    ('src/prefix*/*.h', 'src/*suffix/test.h'),
    ('**/*.cpp', 'main.cpp'),
    ('src/[!a].cpp', 'src/[!b].cpp'),
    ('src/x', 'src/x'),
])
def test_overlap_is_rejected_deterministically_unless_a_hook_is_declared(left, right):
    a, b = slot('a', (left,)), slot('b', (right,))
    with pytest.raises(ValueError, match=r'Slots a .* and b .* overlap'):
        validate_slot_disjointness([b, a])
    validate_slot_disjointness([b, replace(a, merge_hook=lambda *_: None)])


def test_stock_and_seal_are_required():
    with pytest.raises(ValueError, match='including stock'):
        validate_slot_disjointness([SlotSpec('broken', ('a',), (SlotOption('test'),))])
    with pytest.raises(ValueError, match='digest mismatch'):
        SlotOption('bad', b'patch', patch_sha256='wrong')


@pytest.fixture
def source(tmp_path):
    repo = tmp_path / 'engine'
    repo.mkdir()
    git(repo, 'init', '-q')
    for name in 'abc':
        (repo / f'{name}.cpp').write_text(f'int {name} = 0;\n')
    git(repo, 'add', '.')
    git(repo, 'commit', '-qm', 'base')
    base = git(repo, 'rev-parse', 'HEAD').decode().strip()

    def make_patch(path, content):
        git(repo, 'checkout', '-q', '--detach', base)
        (repo / path).write_text(content)
        git(repo, 'add', '--', path)
        git(repo, 'commit', '-qm', f'Update {path}')
        return git(repo, 'format-patch', '--stdout', '-1')

    slots = []
    for name in 'abc':
        patch = make_patch(f'{name}.cpp', f'int {name} = 1;\n')
        slots.append(slot(name, None, SlotOption(
            'fast', patch, hashlib.sha256(patch).hexdigest(),
            env_flags={name.upper(): '1'}, launch_flags={'--' + name: '1'},
        )))
    second_a = make_patch('a.cpp', 'int a = 2;\n')
    git(repo, 'checkout', '-q', '--detach', base)
    return repo, base, slots, second_a


def test_composes_every_three_by_two_variant_and_stable_identity(source, tmp_path):
    repo, base, slots, _ = source
    ids = set()
    for index, choices in enumerate(product(('stock', 'fast'), repeat=3)):
        selected = combo(slots, choices)
        result = compose_variant_tree(repo, base, selected, tmp_path / f'variant-{index}')
        assert result.ok, result.conflict_receipt
        assert result.commit == git(result.worktree_dir, 'rev-parse', 'HEAD').decode().strip()
        assert result.tree == git(result.worktree_dir, 'rev-parse', 'HEAD^{tree}').decode().strip()
        assert not git(result.worktree_dir, 'status', '--porcelain')
        assert result.variant_id not in ids
        ids.add(result.variant_id)
        active = {name for name, choice in zip('abc', choices) if choice == 'fast'}
        assert result.env_flags == {name.upper(): '1' for name in active}
        assert result.launch_flags == {'--' + name: '1' for name in active}
        for name in 'abc':
            assert (result.worktree_dir / f'{name}.cpp').read_text() == f'int {name} = {int(name in active)};\n'

    reverse = VariantCombo(tuple(reversed(selected.selections)))
    replay = compose_variant_tree(repo, 'HEAD', reverse, tmp_path / 'replay')
    assert (replay.variant_id, replay.commit) == (result.variant_id, result.commit)
    assert git(repo, 'rev-parse', 'HEAD').decode().strip() == base
    assert not git(repo, 'status', '--porcelain')


def test_textual_conflict_removes_partial_worktree_and_hook_can_resolve(source, tmp_path):
    repo, base, slots, overlap = source
    b = slot('b', ('a.cpp',), SlotOption('fast', overlap))
    # The first hook allows shared ownership, but its resolution can still fail.
    def fail(*_):
        raise ValueError('manual resolution required')

    a = replace(slots[0], merge_hook=fail)
    result = compose_variant_tree(repo, base, combo([a, b], ['fast', 'fast']), tmp_path / 'conflict')
    assert not result.ok and result.commit is None
    assert result.conflict_receipt['stage'] == 'merge_hook'
    assert result.conflict_receipt['slot'] == 'b'
    assert 'manual resolution required' in result.conflict_receipt['reason']
    assert not result.worktree_dir.exists()

    def resolve(worktree, patch):
        assert patch == overlap
        assert (worktree / 'a.cpp').read_text() == 'int a = 1;\n'
        (worktree / 'a.cpp').write_text('int a = 3;\n')
        git(worktree, 'commit', '-qam', 'Integrate both effects')

    resolved = compose_variant_tree(repo, base, combo([replace(a, merge_hook=resolve), b], ['fast', 'fast']),
                                    tmp_path / 'resolved')
    assert resolved.ok
    assert (resolved.worktree_dir / 'a.cpp').read_text() == 'int a = 3;\n'


def test_patch_conflict_and_out_of_slot_changes_are_distinct(source, tmp_path):
    repo, base, slots, overlap = source
    b = slot('b', None, SlotOption('fast', overlap))
    result = compose_variant_tree(repo, base, combo([slots[0], b], ['fast', 'fast']),
                                  tmp_path / 'textual-conflict')
    assert result.conflict_receipt['stage'] == 'apply'
    assert 'a.cpp' in result.conflict_receipt['reason']
    assert not result.worktree_dir.exists()
    result = compose_variant_tree(repo, base, combo([b], ['fast']), tmp_path / 'ownership')
    assert result.conflict_receipt['stage'] == 'ownership'
    assert result.conflict_receipt['paths'] == ['a.cpp']
    assert not result.worktree_dir.exists()


def effect(gain=10, **overrides):
    return dict(dict(decode_gain_pct=gain, parity_passed=True, ttft_passed=True, memory_passed=True), **overrides)


def test_analytical_screen_uses_predictor_and_ledger(store):
    a = slot('a', None,
             SlotOption('graph-off', prediction_inputs={'cuda_graph': False}),
             SlotOption('ram-cliff', prediction_inputs={'pack': {'size_gb': 167}}),
             SlotOption('known-bad'),
             SlotOption('spec', prediction_inputs={'speculative_k': 4, 'speculative_al': 2.6}))
    b = slot('b', None, SlotOption('repack'))
    c = slot('c', None, SlotOption('preload'))
    tactics_ledger.record_tactic(store, 't', dict(tactic_id='negative-main', outcome='regressed',
                                                 matrix_options={'a': 'known-bad'}))
    rule = dict(tactic_id='negative-pair', outcome='regressed', matrix_options={'a': 'spec', 'b': 'repack'})
    tactics_ledger.record_tactic(store, 't', rule)
    phase_one = plan_exploration_batch([a, b, c], tactics_store=store)
    assert [choice.choices for choice in phase_one] == [
        dict(a='stock', b='stock', c='stock'), dict(a='spec', b='stock', c='stock'),
        dict(a='stock', b='repack', c='stock'), dict(a='stock', b='stock', c='preload'),
    ]
    effects = {(name, option): effect() for name, option in [('a', 'spec'), ('b', 'repack'), ('c', 'preload')]}
    phase_two = plan_exploration_batch([a, b, c], tactics_store=store, measured_main_effects=effects)
    assert {tuple(batch.choices.values()) for batch in phase_two} == {
        ('spec', 'stock', 'preload'), ('stock', 'repack', 'preload'),
    }
    tactics_ledger.record_tactic(store, 't', dict(rule, outcome='promoted'))
    cleared = plan_exploration_batch([a, b, c], tactics_store=store, measured_main_effects=effects)
    assert cleared[0].choices == dict(a='spec', b='repack', c='preload')


def test_main_effects_then_bounded_interactions_filter_gate_failures():
    slots = [slot(name, None, SlotOption('fast'), SlotOption('faster'), SlotOption('parity'),
                  SlotOption('ttft'), SlotOption('memory'), SlotOption('unmeasured'), SlotOption('slower'))
             for name in 'abcd']
    main = plan_exploration_batch(slots, max_combos=4)
    assert len(main) == 1 + 4 * 7
    assert [sum(value != 'stock' for value in candidate.choices.values()) for candidate in main] == [0] + [1] * 28
    measurements = {(spec.name, option): row for spec in slots for option, row in {
        'fast': effect(), 'faster': effect(20), 'parity': effect(50, parity_passed=False),
        'ttft': effect(50, ttft_passed=False), 'memory': effect(50, memory_passed=False), 'slower': effect(-1),
    }.items()}
    interactions = plan_exploration_batch(slots, measured_main_effects=measurements, max_combos=4)
    assert len(interactions) == 4
    assert interactions[0].choices == {name: 'faster' for name in 'abcd'}
    assert {sum(v != 'stock' for v in item.choices.values()) for item in interactions} == {2, 3, 4}
    assert all(set(item.choices.values()) <= {'stock', 'fast', 'faster'} for item in interactions)
    assert interactions == plan_exploration_batch(list(reversed(slots)), measured_main_effects=measurements, max_combos=4)
    assert plan_exploration_batch(slots, measured_main_effects=measurements, max_combos=0) == []


def test_scheduler_host_direct_hook_queues_only_clean_candidates(source, tmp_path, monkeypatch):
    repo, base, slots, overlap = source
    broken = slot('d', None, SlotOption('broken', overlap))

    def forbidden(*args, **kwargs):
        pytest.fail('Matrix host-direct path used the Scheduler agent')

    monkeypatch.setattr('jiuwenswarm.factory.scheduler_agent.turn', forbidden)
    monkeypatch.setattr('jiuwenswarm.factory.scheduler.bind_dispatch', forbidden)
    queued = {}

    def enqueue(result, *, idem_key):
        assert result.commit and result.tree
        assert idem_key == result.variant_id
        return queued.setdefault(idem_key, {'request_id': f'queue-{len(queued)}'})

    plan = scheduler_direct.plan_matrix_batch([*slots, broken])
    run = scheduler_direct.compose_matrix(repo, base, plan, tmp_path / 'batch', enqueue=enqueue)
    assert len(run) == 5
    assert len(queued) == 4
    assert run[-1]['queued'] is None and run[-1]['composition'].conflict_receipt['stage'] == 'ownership'
    repeated = scheduler_direct.compose_matrix(repo, base, plan, tmp_path / 'batch', enqueue=enqueue)
    assert [item['queued'] for item in repeated] == [item['queued'] for item in run]
    assert len(queued) == 4


def test_scheduler_matrix_submits_to_native_builder_queue(source, store, tmp_path):
    from functools import partial

    from jiuwenswarm.factory import node_contract, scheduler
    from jiuwenswarm.factory.parallel import worktree_root
    from jiuwenswarm.factory.taskgraph import seed_plan
    from test_node_contracts import write_contract

    repo, base, slots, _ = source
    owned = store.home / 'agent-workspace' / 'engine'
    owned.parent.mkdir()
    repo.rename(owned)
    build = dict(node_id='compile', kind='build', stage='preliminary', objective='Build one pinned variant',
                 hands_to='deliver', work=dict(capability='factory.builder.submit', eligible_ccs=['factory.builder']),
                 authority_ceiling=dict(workspace='read', effects=['process.exec']),
                 outputs=[dict(name='build', kind='evidence', criteria=['Retain the compiled engine'])],
                 ccs=[dict(cc='factory.builder', outputs=['build'], checker=dict(tools=[]))],
                 verifier=dict(review=True), node_limits=dict(build_attempts=1))
    deliver = dict(node_id='deliver', kind='deliver', objective='Deliver', hands_to='lab_manager',
                   predecessors=['compile'], outputs=[dict(name='request', kind='lab_request')],
                   ccs=[dict(cc='factory.lab_manager', outputs=['request'], checker=dict(tools=[]))],
                   verifier=dict(review=False))
    contract = write_contract(tmp_path, dict(format=node_contract.FORMAT, nodes=[build, deliver]))
    task = store.create_task(dict(
        task_id='matrix', objective='Build a sealed candidate', contract_id=contract,
        source=dict(subpath='engine', pre_integration_commit=base),
        allowed_effects=['workspace.write', 'process.exec'],
        constraints=dict(local_commits=True, parallel=dict(max_nodes=2, worktrees=True)),
    ))
    seed_plan(store, task)
    store.advance_decision('matrix', 0, {'hypothesis': 'Measure a slot ablation'})
    assert scheduler.auto_finalize_ready(store, 'matrix') == ['compile']
    selected = combo(slots, ['fast', 'stock', 'stock'])
    request = dict(target='x86-64-cpu', build_target='llama-server', delivery='native', tag='factory/llamacpp:matrix')
    enqueue = partial(scheduler_direct.enqueue_matrix_build, store, 'matrix', 'compile', request)
    root = worktree_root(store.home) / 'matrix'
    item, = scheduler_direct.compose_matrix(owned, base, [selected], root, enqueue=enqueue)
    variant, attempt = item['composition'], item['queued']
    assert attempt['state'] == 'queued' and attempt['jobq_id']
    assert attempt['request']['source'] == dict(path=str(variant.worktree_dir), commit=variant.commit, tree=variant.tree)
    assert attempt['request']['node_id'] == 'compile'
    repeated, = scheduler_direct.compose_matrix(owned, base, [selected], root, enqueue=enqueue)
    assert repeated['queued']['attempt_id'] == attempt['attempt_id']
    assert scheduler.turn_outcomes(store, 'matrix') == []
