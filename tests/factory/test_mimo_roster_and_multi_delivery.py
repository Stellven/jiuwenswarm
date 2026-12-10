"""Tests for CT-01 minimal contracts, SC-03/CC-05 multi-delivery & actor-only seams, and CC-04/CC-06 MiMo roster & specialist CC."""
from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import sys

import jsonschema
import pytest
import yaml

from jiuwenswarm.ccv2.ccv2 import Host, read_yaml
from jiuwenswarm.factory import (
    cc_roles,
    cc_roster,
    contract_v2,
    node_contract,
    parallel,
    plan_catalog,
    requirements as req,
    scheduler,
)
from jiuwenswarm.factory.controller import Controller
from jiuwenswarm.factory.loop import FactoryLoop
from jiuwenswarm.factory.store import Store

REPO = Path(__file__).resolve().parents[2]
CCS = REPO / 'jiuwenswarm' / 'factory' / 'ccs'
MIMO_CC_DIR = CCS / 'mimo_moe_specialist'


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ['git', '-C', str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_git_repo(repo: Path, files: dict[str, str]) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, 'init', '-q')
    _git(repo, 'config', 'user.email', 'test@example.com')
    _git(repo, 'config', 'user.name', 'Test User')
    for rel, content in files.items():
        fpath = repo / rel
        fpath.parent.mkdir(parents=True, exist_ok=True)
        fpath.write_text(content, encoding='utf-8')
    _git(repo, 'add', '.')
    _git(repo, 'commit', '-q', '-m', 'base')
    return _git(repo, 'rev-parse', 'HEAD')


def _load_mimo_run_module():
    spec = importlib.util.spec_from_file_location('mimo_moe_specialist_run', MIMO_CC_DIR / 'run.py')
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------------------
# 1. CT-01 â€” Minimal source-only contracts & preserved strict negative checks
# ---------------------------------------------------------------------------

def test_ct01_minimal_source_only_contract_v2_validates_and_guards_helpers():
    minimal = {
        'schema': 'factory.contract/2',
        'contract_id': 'mimo-source-only',
        'version': 1,
        'target': {'profile': 'spark-gb10'},
        'subject': {'engine': {'name': 'llama.cpp'}},
        'arms': [],
    }
    assert contract_v2.problems(minimal) == []
    assert contract_v2.arm_ids(minimal) == []
    assert contract_v2.check_ids(minimal) == []
    assert contract_v2.request_ids(minimal) == []
    assert contract_v2.metric_ids(minimal) == []
    assert contract_v2.arms_for(minimal, ['candidate']) == []
    assert contract_v2.is_frozen(minimal) is False
    assert contract_v2.resolve(minimal, {}) == {'argv': [], 'env': {}, 'requests': []}

    # Omitting arms completely is also valid when measurement is absent.
    no_arms = dict(minimal)
    no_arms.pop('arms')
    assert contract_v2.problems(no_arms) == []

    # Invalid values when optional fields ARE present still fail cleanly.
    bad_meas = dict(minimal, measurement={
        'primary': 'missing_metric',
        'metrics': {'ttft': {'unit': 'ms', 'better': 'lower', 'how': 'measured'}},
        'protocol': {'repeats': 1, 'order': 'sequential'},
    })
    errs = contract_v2.problems(bad_meas)
    assert any('at least one declared arm' in e for e in errs), errs
    assert any('not a declared metric' in e for e in errs), errs

    bad_extra = dict(minimal, unexpected='nope')
    assert any('Additional properties' in e for e in contract_v2.problems(bad_extra))


def test_ct01_minimal_source_only_intent_contract_avoids_fake_placeholders():
    source_only_intent = {
        'schema': 'intent.contract/2',
        'contract': {'id': 'mimo-source-patch', 'version': 1},
        'objective': {
            'kind': 'change',
            'request': 'Optimize MiMo MoE routing path in llama.cpp and deliver source diff.',
        },
        'subject': {
            'engine': {'name': 'llama.cpp', 'revision': '9048bad8d6e3a0f9f1726e238e451181c7e02613'},
        },
        'obligations': [
            {'id': 'O1', 'form': 'provide', 'statement': 'Deliver a clean source diff for MiMo MoE routing.'},
        ],
    }
    assert req.problems(source_only_intent) == []
    projected = req.contract_of(source_only_intent)
    assert contract_v2.problems(projected) == []
    assert 'model' not in projected['subject']
    assert 'workload' not in projected
    assert 'measurement' not in projected
    assert projected['arms'] == []
    assert req.contract_ids(projected) == {'arms': {}, 'built_arms': [], 'checks': {}, 'metrics': []}

    # Hardware-measured / non-source-only intent still requires measurement, model, and valid target profile.
    bad_improve = dict(source_only_intent, objective={'kind': 'improve', 'request': 'Improve TTFT on Spark.'})
    errs = req.problems(bad_improve)
    assert any('measurement' in e for e in errs), errs
    assert any('model' in e for e in errs), errs
    assert any('machine' in e for e in errs), errs

    bad_machine = dict(
        source_only_intent,
        subject={
            'engine': {'name': 'llama.cpp', 'revision': '9048bad8d6e3a0f9f1726e238e451181c7e02613'},
            'model': {'name': 'MiMo'},
            'machine': {'name': 'unknown-gpu-box'},
        },
        measurement={
            'arms': [{'id': 'base', 'role': 'baseline'}],
            'observed': {'ttft': {'quantity': 'TTFT', 'kind': 'latency'}},
        },
    )
    assert any('unsupported target hardware profile' in e for e in req.problems(bad_machine))


# ---------------------------------------------------------------------------
# 2. SC-03 / CC-05 / CE-01 â€” Multi-delivery, actor-only nodes, Loop, Worktree
# ---------------------------------------------------------------------------

def _make_actor_only_capsule(root: Path, cc_id: str = 'test.actor_only') -> Path:
    folder = root / cc_id.replace('.', '_')
    folder.mkdir(parents=True, exist_ok=True)
    (folder / 'METHOD.md').write_text('# Actor method\n', encoding='utf-8')
    (folder / 'roles.json').write_text(json.dumps({
        'format': 'factory-roles/2',
        'capabilities': {'locate': {'for': 'actor', 'kind': 'tool'}},
        'materials': {
            'method': {'for': 'actor', 'kind': 'method'},
            'roles': {'for': 'both', 'kind': 'reference'},
        },
    }), encoding='utf-8')
    (folder / 'cc.yaml').write_text(yaml.safe_dump({
        'cc': '2',
        'id': cc_id,
        'version': '1.0.0',
        'materials': {
            'method': {'path': 'METHOD.md'},
            'roles': {'path': 'roles.json', 'media_type': 'application/json'},
        },
        'capabilities': {
            'locate': {
                'does': 'Locate symbols',
                'takes': {'checkout': 'text'},
                'gives': {'result': 'json'},
                'needs': ['python'],
                'changes': ['workspace.read'],
            },
        },
    }, sort_keys=False), encoding='utf-8')
    return folder


def test_sc03_multi_deliver_node_contract_and_actor_only_capsule(tmp_path):
    actor_folder = _make_actor_only_capsule(tmp_path)
    decl = read_yaml(actor_folder / 'cc.yaml')

    # cc_roles.release_kit defaults to require_rules=True, while require_rules=False allows checker inspection without CHECKER.md.
    with pytest.raises(ValueError, match='CHECKER.md'):
        cc_roles.release_kit(decl, actor_folder, 'checker')
    kit = cc_roles.release_kit(decl, actor_folder, 'checker', require_rules=False)
    assert kit['capabilities'] == []

    # 4 independent candidate branches each ending in a deliver leaf; exploratory diff node omits objective & uses review=False.
    nodes = []
    for name in ('a', 'b', 'c', 'd'):
        cand_id = f'cand_{name}'
        del_id = f'deliver_{name}'
        nodes.append({
            'node_id': cand_id,
            'kind': 'integrate',
            # Intentionally omit purely descriptive `objective` on branch a to verify CT-01 schema update.
            **({} if name == 'a' else {'objective': f'Implement candidate {name}.'}),
            'outputs': [{'name': 'patch', 'kind': 'diff', 'criteria': ['Applies cleanly to HEAD.']}],
            'hands_to': del_id,
            'ccs': [{'cc': 'test.actor_only', 'outputs': ['patch'], 'checker': {'tools': []}}],
            'verifier': {'review': False},
        })
        nodes.append({
            'node_id': del_id,
            'kind': 'deliver',
            'predecessors': [cand_id],
            'inputs': [{'name': 'patch', 'from': f'{cand_id}.patch'}],
            'outputs': [{'name': 'req', 'kind': 'lab_request'}],
            'hands_to': 'lab_manager',
            'ccs': [{'cc': 'test.actor_only', 'outputs': ['req'], 'checker': {'tools': []}}],
            'verifier': {'review': False},
        })

    doc = {'format': 'factory.node-contracts/2', 'nodes': nodes}
    assert node_contract.problems(doc, roots=[tmp_path]) == []

    # Non-semantic_assessment obligations on diff pass with review=False, while semantic_assessment still requires review.
    assert node_contract.obligation_problems(nodes[0]) == []
    sem_node = dict(nodes[0], evidence_obligations=['semantic_assessment'])
    assert any('semantic_assessment' in p for p in node_contract.obligation_problems(sem_node))

    # Empty objective string is still rejected when present.
    bad_obj = dict(doc, nodes=[dict(nodes[0], objective=''), *nodes[1:]])
    assert node_contract.problems(bad_obj, roots=[tmp_path]) != []


def test_sc03_source_only_staged_release_with_parallel_deliver_leaf(tmp_path):
    _make_actor_only_capsule(tmp_path)
    nodes = [
        {
            'node_id': 'stage_src',
            'kind': 'build',
            'outputs': [{'name': 'bundle', 'kind': 'source_bundle'}],
            'hands_to': 'deliver_main',
            'ccs': [{'cc': 'test.actor_only', 'outputs': ['bundle'], 'checker': {'tools': []}}],
            'verifier': {'review': False},
        },
        {
            'node_id': 'deliver_main',
            'kind': 'deliver',
            'predecessors': ['stage_src'],
            'outputs': [{'name': 'req', 'kind': 'lab_request'}],
            'hands_to': 'lab_manager',
            'ccs': [{'cc': 'test.actor_only', 'outputs': ['req'], 'checker': {'tools': []}}],
            'verifier': {'review': False},
        },
        {
            'node_id': 'measure_main',
            'kind': 'measure',
            'predecessors': ['deliver_main'],
            'outputs': [{'name': 'metrics', 'kind': 'evidence'}],
            'hands_to': 'accept_main',
            'ccs': [{
                'cc': 'mimo.moe_specialist',
                'outputs': ['metrics'],
                'checker': {'tools': [{
                    'tool': 'mimo.moe_specialist.verify',
                    'outputs': ['metrics'],
                    'stage': 'hardware measurement',
                }]},
            }],
            'verifier': {'review': False},
        },
        {
            'node_id': 'accept_main',
            'kind': 'accept',
            'predecessors': ['measure_main'],
            'outputs': [{'name': 'rel', 'kind': 'release'}],
            'hands_to': 'operator',
            'ccs': [{'cc': 'test.actor_only', 'outputs': ['rel'], 'checker': {'tools': []}}],
            'verifier': {'review': False},
        },
        {
            'node_id': 'deliver_side',
            'kind': 'deliver',
            'outputs': [{'name': 'req', 'kind': 'lab_request'}],
            'hands_to': 'lab_manager',
            'ccs': [{'cc': 'test.actor_only', 'outputs': ['req'], 'checker': {'tools': []}}],
            'verifier': {'review': False},
        },
    ]
    doc = {
        'format': 'factory.node-contracts/2',
        'staged_release': {
            'factory_stage': 'stage_src.bundle',
            'runtime_stage': 'measure_main.metrics',
            'release_gate': 'accept_main',
        },
        'nodes': nodes,
    }
    assert node_contract.problems(doc, roots=[tmp_path, CCS]) == []


def test_sc03_factory_loop_concurrent_cycle_selection_and_default_barrier(tmp_path):
    import copy
    from jiuwenswarm.factory.benchmark import EXECUTION_FILES
    from tests.factory.test_loop import FakeBenchmark

    args = [
        '--pack', '/pack', '--max-context', '8192', '--eos', '1', '--vision', 'off',
        '--dspark', 'none', '--prefill-chunk', '256', '--cpu-threads', '8', '--vram-experts', '1.0',
        '--reserve-mib', '16384', '--ssd-cache', '0', '--mmap-experts', 'on', '--experts', '6',
        '--dspark-conf', '0.65', '--no-expert-cache',
    ]
    arm_a = dict(args=args, environment={'STRATA_DS4_REUSE': '0'})
    arm_b = copy.deepcopy(arm_a)
    arm_b['args'][arm_b['args'].index('--dspark') + 1] = 'on'
    template_contract = dict(
        adapter='strata-benchmark-v1', version=1, stage='pilot', target='spark-gb10',
        tolerance='arc-exact-answer-regression-v1', image={'id': 'sha256:' + 'a' * 64},
        arms={'A': arm_a, 'B': arm_b}, order=['A', 'B'], workload={'pack': '/pack'},
        limits=dict(cpus=8, memory_bytes=104 * 2**30, guard_gib=8, extra_swap_bytes=0,
                    quality_timeout_s=900, speed_timeout_s=300),
        gates=dict(minimum_accuracy=0.5, minimum_speedup=1.05, confidence=0.95,
                   bootstrap_resamples=20000, seed=42, correctness='no_per_question_regression'),
        campaign_timeout_s=60, dataset_sha256='a' * 64,
        execution_sha256={f: 'a' * 64 for f in EXECUTION_FILES},
    )

    def _make_loop(sub: Path, extra_policy: dict) -> tuple[Store, FactoryLoop, FakeBenchmark]:
        sub.mkdir(parents=True, exist_ok=True)
        store = Store(sub / 'factory')
        tpl = sub / 'tpl.json'
        tpl.write_text(json.dumps(template_contract), encoding='utf-8')
        sha = hashlib.sha256(tpl.read_bytes()).hexdigest()
        policy = {
            'max_cycles': 6,
            'max_experiments': 6,
            'wall_clock_s': 600,
            'templates': [{
                'id': 'draft-pilot',
                'path': str(tpl),
                'sha256': sha,
                'allowed_hypothesis_ids': ['measure_io_readiness', 'measure_placement'],
            }],
            **extra_policy,
        }
        store.create_task({
            'task_id': 'parent',
            'objective': 'Concurrent candidate delivery test',
            'allowed_effects': ['process.exec', 'gpu.use'],
            'constraints': {'factory_loop': policy},
        })
        store.append_observation('parent', {
            'obs_id': 'seed',
            'kind': 'report',
            'values': {'status': 'success', 'summary': 'baseline'},
            'limitations': 'test',
        })
        adapter = FakeBenchmark(store)
        return store, FactoryLoop(store, 'parent', benchmark=adapter, clock=lambda: 10), adapter

    # Default policy keeps single-cycle collect-before-select barrier.
    store_s, serial_loop, _ = _make_loop(tmp_path / 'serial', {})
    try:
        serial_loop.select('c1', ['seed'], 'measure_io_readiness', 'draft-pilot', 0)
        with pytest.raises(ValueError, match='Collect the pending cycle before selecting another'):
            serial_loop.select('c2', ['seed'], 'measure_placement', 'draft-pilot', 1)
    finally:
        store_s.close()

    # With max_concurrent_cycles=4, candidate C can be selected/executed/collected while A & B remain active!
    store_c, conc_loop, _ = _make_loop(tmp_path / 'concurrent', {'max_concurrent_cycles': 4})
    try:
        ca = conc_loop.select('cand_a', ['seed'], 'measure_io_readiness', 'draft-pilot', 0)
        cb = conc_loop.select('cand_b', ['seed'], 'measure_placement', 'draft-pilot', 1)
        cc = conc_loop.select('cand_c', ['seed'], 'measure_io_readiness', 'draft-pilot', 2)
        cd = conc_loop.select('cand_d', ['seed'], 'measure_placement', 'draft-pilot', 3)
        assert [ca['state'], cb['state'], cc['state'], cd['state']] == ['selected'] * 4

        with pytest.raises(ValueError, match='Concurrent cycle limit'):
            conc_loop.select('cand_e', ['seed'], 'measure_io_readiness', 'draft-pilot', 4)

        # Execute & collect C independently while A, B, D stay uncollected!
        conc_loop.execute('cand_c')
        collected_c = conc_loop.collect('cand_c')
        assert collected_c['state'] == 'collected'

        # Now a slot freed up so cand_e can be admitted while A, B, D are still active.
        ce = conc_loop.select('cand_e', ['seed'], 'measure_io_readiness', 'draft-pilot', 4)
        assert ce['state'] == 'selected'
    finally:
        store_c.close()


def test_sc03_parallel_integrate_multi_deliver_branches_without_collision(tmp_path):
    from tests.factory.test_parallel_dag import _accept, _diff
    from jiuwenswarm.factory.taskgraph import plan_patch

    home = tmp_path / 'factory'
    controller = Controller(home)
    checkout = home / 'agent-workspace' / 'src'
    base = _init_git_repo(checkout, {'moe.cpp': 'int route() { return 0; }\n'})
    store = controller.store

    store.create_task({
        'task_id': 'p',
        'objective': 'Multi-delivery integration',
        'source': {'subpath': 'src', 'pre_integration_commit': base},
        'constraints': {'parallel': {'max_nodes': 2, 'worktrees': True}},
    })
    nodes = [
        {'node_id': 'cand_a', 'kind': 'integrate', 'title': 'Candidate A', 'depends_on': [],
         'check': {
             'outputs': [{'name': 'result', 'kind': 'diff'}],
             'ccs': [{'cc': 'factory.evidence', 'outputs': ['result'], 'checker': {'tools': []}}],
             'verifier': {'review': True},
         }},
        {'node_id': 'deliver_a', 'kind': 'deliver', 'title': 'Deliver A', 'depends_on': ['cand_a'],
         'check': {
             'outputs': [{'name': 'req', 'kind': 'lab_request'}],
             'ccs': [{'cc': 'factory.lab_manager', 'outputs': ['req'], 'checker': {'tools': []}}],
             'verifier': {'review': False},
         }},
        {'node_id': 'cand_b', 'kind': 'integrate', 'title': 'Candidate B', 'depends_on': [],
         'check': {
             'outputs': [{'name': 'result', 'kind': 'diff'}],
             'ccs': [{'cc': 'factory.evidence', 'outputs': ['result'], 'checker': {'tools': []}}],
             'verifier': {'review': True},
         }},
        {'node_id': 'deliver_b', 'kind': 'deliver', 'title': 'Deliver B', 'depends_on': ['cand_b'],
         'check': {
             'outputs': [{'name': 'req', 'kind': 'lab_request'}],
             'ccs': [{'cc': 'factory.lab_manager', 'outputs': ['req'], 'checker': {'tools': []}}],
             'verifier': {'review': False},
         }},
    ]
    store.advance_decision('p', 0, {'action': {'type': 'plan'}, 'evidence_ids': []})
    plan_patch(store, 'p', {'add': nodes}, 0, 1)

    # Mutually exclusive diffs editing the exact same line of moe.cpp!
    diff_a = _diff('int route() { return 0; }\n', 'int route() { return 1; }\n', 'moe.cpp')
    diff_b = _diff('int route() { return 0; }\n', 'int route() { return 2; }\n', 'moe.cpp')
    _accept(store, 'cand_a', diff_a)
    _accept(store, 'cand_b', diff_b)

    res = parallel.integrate(store, 'p', checkout, base, home / 'node-worktrees')
    assert res is not None and res['multi_delivery'] is True
    assert set(res['branches']) == {'deliver_a', 'deliver_b'}
    rec_a = res['branches']['deliver_a']
    rec_b = res['branches']['deliver_b']
    assert rec_a['failed'] is None and rec_b['failed'] is None
    assert _git(checkout, 'show', f'{rec_a["commit"]}:moe.cpp') == 'int route() { return 1; }'
    assert _git(checkout, 'show', f'{rec_b["commit"]}:moe.cpp') == 'int route() { return 2; }'
    assert parallel.integration(store, 'p', branch_node_id='deliver_a')['commit'] == rec_a['commit']
    assert parallel.integration(store, 'p', branch_node_id='deliver_b')['commit'] == rec_b['commit']
    # Scoped single-branch integrate call also works cleanly.
    scoped_a = parallel.integrate(store, 'p', checkout, base, home / 'node-worktrees', target_node_id='deliver_a')
    assert scoped_a['commit'] == rec_a['commit']


# ---------------------------------------------------------------------------
# 3. CC-04 & CC-06 â€” Active MiMo Roster & Packaged MiMo Specialist CC
# ---------------------------------------------------------------------------

def test_cc04_mimo_roster_prunes_catalog_to_effective_defaults():
    roster = cc_roster.load_roster('mimo_spark')
    assert set(roster['generalist_defaults']) == {
        'factory.source_workbench',
        'factory.engine_inspector',
        'factory.lab_manager',
    }
    assert 'mimo.moe_specialist' in roster['mimo_specialists']
    assert 'factory.builder' in roster['excluded_from_default_delivery']

    assert cc_roster.is_default_allowed('factory.source_workbench') is True
    assert cc_roster.is_default_allowed('mimo.moe_specialist') is True
    assert cc_roster.is_default_allowed('engine.build_expert_weight_cache') is True
    assert cc_roster.is_default_allowed('memory.build_prefix_state_cache') is True
    assert cc_roster.is_default_allowed('factory.builder') is False
    assert cc_roster.is_default_allowed('factory.lab_client') is False
    assert cc_roster.is_default_allowed('factory.methodology_ab') is False
    assert cc_roster.is_default_allowed('engine.expert_streaming') is False
    assert cc_roster.is_default_allowed('mimo.moe_specialist', include_specialists=False) is False

    full_catalog = plan_catalog.load()
    pruned = cc_roster.filter_catalog(full_catalog, profile='mimo_spark', include_specialists=True)
    kept_ids = set(pruned['capsules'].keys())
    assert len(kept_ids) < len(full_catalog['capsules'])
    assert len(kept_ids) <= 16
    assert 'factory.source_workbench' in kept_ids
    assert 'factory.lab_manager' in kept_ids
    assert 'mimo.moe_specialist' in kept_ids
    assert 'factory.builder' not in kept_ids
    assert 'factory.lab_client' not in kept_ids
    assert not any(cid.startswith('factory.methodology_') for cid in kept_ids)

    gen_only = cc_roster.filter_catalog(list(full_catalog['capsules'].keys()), include_specialists=False)
    assert set(gen_only) == {'factory.source_workbench', 'factory.engine_inspector', 'factory.lab_manager'}
    assert cc_roster.default_ccs_for_kind('deliver') == ['factory.lab_manager']
    assert 'mimo.moe_specialist' in cc_roster.default_ccs_for_kind('integrate')


def test_cc06_mimo_moe_specialist_declaration_roles_and_callable_tools(tmp_path):
    # 1. Validate cc.yaml against cc.schema.json and cc_roles actor/checker kits.
    decl = yaml.safe_load((MIMO_CC_DIR / 'cc.yaml').read_text(encoding='utf-8'))
    schema = json.loads((REPO / 'jiuwenswarm/ccv2/schemas/cc.schema.json').read_text(encoding='utf-8'))
    jsonschema.validate(decl, schema)
    assert decl['id'] == 'mimo.moe_specialist'

    actor_kit = cc_roles.release_kit(decl, MIMO_CC_DIR, 'actor')
    checker_kit = cc_roles.release_kit(decl, MIMO_CC_DIR, 'checker')
    assert set(actor_kit['capabilities']) == {'locate_moe_symbols', 'local_patch_check'}
    assert set(checker_kit['capabilities']) == {'verify'}
    assert 'checker' not in actor_kit['materials']
    assert Path(checker_kit['materials'][checker_kit['rules']]).name == 'CHECKER.md'

    # 2. Exercise real callable tools on a real temp git repo mimicking llama.cpp MiMo files.
    repo = tmp_path / 'llama_repo'
    _init_git_repo(repo, {
        'src/llama-graph.cpp': (
            '#include "llama-graph.h"\n'
            'struct ggml_tensor * llm_build_mimo::build_moe_ffn(struct ggml_tensor * cur) {\n'
            '    auto * probs = ggml_soft_max(ctx0, cur);\n'
            '    return ggml_mul_mat_id(ctx0, cur, probs, nullptr);\n'
            '}\n'
        ),
        'src/llama-kv-cache.cpp': (
            'struct llama_kv_cache {\n'
            '    int n_expert_used = 8;\n'
            '};\n'
        ),
    })

    run_mod = _load_mimo_run_module()
    located = run_mod.locate_moe_symbols(repo)
    symbols_found = {a['symbol'] for a in located['anchors']}
    assert {'llm_build_mimo', 'build_moe_ffn', 'ggml_mul_mat_id', 'llama_kv_cache', 'n_expert_used'} <= symbols_found
    assert all(isinstance(a['line'], int) and a['line'] >= 1 and a['file'] for a in located['anchors'])

    # Make a clean MiMo MoE source change in the temp repo and check local_patch_check + verify.
    (repo / 'src/llama-graph.cpp').write_text(
        '#include "llama-graph.h"\n'
        'struct ggml_tensor * llm_build_mimo::build_moe_ffn(struct ggml_tensor * cur) {\n'
        '    // Optimized MiMo MoE routing path\n'
        '    auto * probs = ggml_soft_max(ctx0, cur);\n'
        '    return ggml_mul_mat_id(ctx0, cur, probs, nullptr);\n'
        '}\n',
        encoding='utf-8',
    )
    local_res = run_mod.local_patch_check(repo)
    assert local_res['passed'] is True, local_res
    assert local_res['changed_files'] == ['src/llama-graph.cpp']

    verify_res = run_mod.verify({'checkout': str(repo)})
    assert verify_res['done'] is True, verify_res
    assert any(c['name'] == 'mimo_symbol_target' and c['status'] == 'pass' for c in verify_res['checks'])

    # Also invoke via real CCv2 Host native binding to verify end-to-end packaging!
    host = Host(tmp_path / 'ccstore', python=sys.executable)
    release = host.prepare(MIMO_CC_DIR)
    call_loc = host.call(release, 'locate_moe_symbols', {'checkout': str(repo)}, grants=['workspace.read'])
    assert call_loc['state'] == 'succeeded', call_loc
    assert any(a['symbol'] == 'build_moe_ffn' for a in call_loc['outputs']['anchors'])

    call_chk = host.call(release, 'local_patch_check', {'checkout': str(repo)}, grants=['workspace.read', 'process.exec'])
    assert call_chk['state'] == 'succeeded', call_chk
    assert call_chk['outputs']['passed'] is True

    # Introduce broken C++ syntax (unclosed brace) and verify local_patch_check catches it deterministically.
    (repo / 'src/llama-graph.cpp').write_text(
        'struct ggml_tensor * llm_build_mimo::build_moe_ffn(struct ggml_tensor * cur) {\n'
        '    return ggml_mul_mat_id(ctx0, cur, cur, nullptr);\n',
        encoding='utf-8',
    )
    bad_local = run_mod.local_patch_check(repo)
    assert bad_local['passed'] is False
    assert any(c['name'] == 'syntax_check' and c['status'] == 'fail' for c in bad_local['checks'])
