"""Performance invariant, equivalence, and soundness negative-control tests across Stages A-D.

Covers:
- Stage A: exact equivalence of O(N + B log N) `_select_diverse_fast` vs reference `select_diverse`,
  monkeypatch preservation, and N=4096 dimensional expansion invariants.
- Stage B: symmetry group discovery + automorphism verifier negative controls, and real Java TLC
  positive + mandatory soundness negative controls (`NoStuck`, `DeliveredMeansAllDone`, `Assumption`,
  `ParallelBound`, missing deliver) under active `SymView`/`SymBreak`.
- Stage C: `check_core.py` AST import isolation, `so_catalog` mutation & identity isolation,
  `so_lower.compute_overlay_tree_sha256` canonical equivalence + link rejection, and A-09
  equal-length same-`mtime_ns` content-hash cache invalidation across `so_lower`, `assemble_core`,
  and `check_core`.
- Stage D: bit-for-bit artifact parity of in-process CLI fast path vs subprocess CLI, tampered
  script/reference automatic subprocess fallback, and cooperative cancellation handling.
"""
from __future__ import annotations

import ast
import asyncio
import copy
import hashlib
import json
import os
from pathlib import Path
import random
import shutil
import sys
import threading

import pytest
import yaml

from jiuwenswarm.factory import (
    intent_compiler as compiler,
    post_cartesian_predictor as pcp,
    tla_check,
    tla_graph,
    variant_matrix,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
ONTO_ROOT = REPO_ROOT / 'system-ontology'
TOOLS_DIR = ONTO_ROOT / 'tools'
SCRIPTS_DIR = ONTO_ROOT / 'compiler' / 'scripts'
PRELOAD = ONTO_ROOT / 'compiler' / 'examples' / 'muse-nvfp4-preload'

if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import assemble_core  # noqa: E402
import check_core  # noqa: E402
import so_catalog  # noqa: E402
import so_lower  # noqa: E402


def _has_tlc() -> bool:
    try:
        tla_check.tools()
        return True
    except tla_check.TlaUnavailable:
        return False


def _equal_len_same_mtime_edit(path: Path, old: str, new: str) -> None:
    """Replace ``old`` with equal-byte-length ``new`` and restore exact ``(atime_ns, mtime_ns)``."""
    assert len(old.encode('utf-8')) == len(new.encode('utf-8'))
    orig_st = path.stat()
    raw = path.read_text(encoding='utf-8')
    assert old in raw, f'{old!r} not found in {path}'
    mutated = raw.replace(old, new, 1)
    assert len(mutated.encode('utf-8')) == len(raw.encode('utf-8'))
    path.write_text(mutated, encoding='utf-8', newline='')
    os.utime(path, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))


def _make_chain_branches(
    n_branches: int,
    *,
    depth: int = 2,
    multi_deliver: bool = False,
    distinct_branches: bool = True,
) -> dict:
    nodes = [
        {
            'node_id': 'inspect_engine',
            'kind': 'inspect',
            'objective': 'Inspect checkout.',
            'predecessors': [],
            'inputs': [],
            'outputs': [{'name': 'report', 'kind': 'evidence'}],
            'verifiers': [],
            'authority_ceiling': {'workspace': 'read', 'effects': ['workspace.read']},
            'node_limits': {},
        }
    ]
    tails = []
    for i in range(1, n_branches + 1):
        prev = 'inspect_engine'
        if depth >= 2:
            pf = f'preflight_b{i}'
            nodes.append({
                'node_id': pf,
                'kind': 'inspect',
                'objective': f'Preflight {i}',
                'predecessors': [prev],
                'inputs': [],
                'outputs': [{'name': 'pf', 'kind': 'evidence'}],
                'verifiers': [],
                'authority_ceiling': {'workspace': 'read', 'effects': ['workspace.read']},
                'node_limits': {},
            })
            prev = pf
        integ = f'integrate_b{i}'
        node = {
            'node_id': integ,
            'kind': 'integrate',
            'objective': f'Integrate {i}',
            'predecessors': [prev],
            'inputs': [],
            'outputs': [{'name': 'patch', 'kind': 'diff'}],
            'verifiers': [],
            'authority_ceiling': {'workspace': 'write', 'effects': ['workspace.read', 'workspace.write']},
            'node_limits': {},
        }
        if distinct_branches:
            node['branch'] = f'b{i}'
        nodes.append(node)
        prev = integ
        if multi_deliver:
            bld = f'build_b{i}'
            nodes.append({
                'node_id': bld,
                'kind': 'build',
                'objective': f'Build {i}',
                'predecessors': [prev],
                'inputs': [],
                'outputs': [{'name': 'bin', 'kind': 'evidence'}],
                'verifiers': [],
                'authority_ceiling': {'workspace': 'read', 'effects': ['workspace.read', 'process.exec']},
                'node_limits': {'build_attempts': 2},
            })
            dlv = f'deliver_b{i}'
            nodes.append({
                'node_id': dlv,
                'kind': 'deliver',
                'objective': f'Deliver {i}',
                'predecessors': [bld],
                'inputs': [],
                'outputs': [{'name': 'handoff', 'kind': 'evidence'}],
                'verifiers': [],
                'authority_ceiling': {'workspace': 'none', 'effects': []},
                'node_limits': {},
            })
        else:
            tails.append(prev)
    if not multi_deliver:
        nodes.append({
            'node_id': 'combine',
            'kind': 'merge',
            'objective': 'Combine',
            'predecessors': tails,
            'inputs': [],
            'outputs': [{'name': 'merged', 'kind': 'diff'}],
            'verifiers': [],
            'authority_ceiling': {'workspace': 'write', 'effects': ['workspace.read', 'workspace.write']},
            'node_limits': {},
        })
        nodes.append({
            'node_id': 'build_candidate',
            'kind': 'build',
            'objective': 'Build',
            'predecessors': ['combine'],
            'inputs': [],
            'outputs': [{'name': 'bin', 'kind': 'evidence'}],
            'verifiers': [],
            'authority_ceiling': {'workspace': 'read', 'effects': ['workspace.read', 'process.exec']},
            'node_limits': {'build_attempts': 2},
        })
        nodes.append({
            'node_id': 'deliver_to_lab',
            'kind': 'deliver',
            'objective': 'Deliver',
            'predecessors': ['build_candidate'],
            'inputs': [],
            'outputs': [{'name': 'handoff', 'kind': 'evidence'}],
            'verifiers': [],
            'authority_ceiling': {'workspace': 'none', 'effects': []},
            'node_limits': {},
        })
    return {'format': 'factory.node-contracts/1', 'nodes': nodes}


# ---------------------------------------------------------------------------
# Stage A: variant_matrix exact equivalence & 4096 invariants
# ---------------------------------------------------------------------------


def _make_slots(shape: dict[str, int]) -> tuple[variant_matrix.SlotSpec, ...]:
    slots = []
    for axis, width in shape.items():
        opts = (
            variant_matrix.SlotOption('stock'),
            *(variant_matrix.SlotOption(f'{axis.lower()}_{i}') for i in range(1, width)),
        )
        slots.append(variant_matrix.SlotSpec(f'{axis}_slot', (), opts, dimension=axis))
    return tuple(slots)


@pytest.mark.parametrize(
    'shape,budgets',
    [
        ({'C': 16, 'D': 16, 'R': 16}, (1, 16, 64, 256)),
        ({'C': 64, 'D': 1, 'R': 64}, (1, 16, 256)),
        ({'C': 8, 'D': 8, 'R': 4, 'S': 2}, (1, 12, 64)),
        ({'D': 8, 'R': 8}, (1, 16, 32)),
    ],
)
def test_select_diverse_fast_matches_reference_bit_for_bit(shape, budgets):
    from itertools import product

    slots = _make_slots(shape)
    groups = {slot.dimension: (slot.name,) for slot in slots}
    rng = random.Random(42)
    combos = []
    for picked in product(*(s.options for s in slots)):
        sel = tuple(zip(slots, picked))
        combos.append(variant_matrix.VariantCombo(selections=sel))
    rng.shuffle(combos)
    for budget in budgets:
        ref = pcp.select_diverse(combos, groups, budget)
        fast = variant_matrix._select_diverse_fast(combos, groups, budget)
        assert [c.choices for c in fast] == [c.choices for c in ref]
        # Also check canonical_layout=True matches bit-for-bit.
        fast_canon = variant_matrix._select_diverse_fast(combos, groups, budget, _canonical_layout=True)
        assert [c.choices for c in fast_canon] == [c.choices for c in ref]


def test_variant_matrix_honors_monkeypatched_select_diverse(monkeypatch):
    slots = _make_slots({'C': 4, 'D': 4, 'R': 4})
    called = []

    def spy_select(ranked, groups, budget):
        called.append(budget)
        return list(ranked[:budget])

    monkeypatch.setattr(pcp, 'select_diverse', spy_select)
    wave = variant_matrix.plan_dimensional_wave(
        slots,
        ranking_mode='post_cartesian',
        max_combos=8,
        dimension_shape='4x4x4',
    )
    assert called == [7]
    assert len(wave) == 8


def test_variant_matrix_4096_expansion_invariants():
    slots = _make_slots({'C': 16, 'D': 16, 'R': 16})
    wave = variant_matrix.plan_dimensional_wave(
        slots,
        ranking_mode='post_cartesian',
        max_combos=256,
        dimension_shape='16x16x16',
        cartesian_cap=4096,
    )
    assert len(wave) == 256
    assert len({tuple(sorted(c.choices.items())) for c in wave}) == 256

    full_wave = variant_matrix.plan_dimensional_wave(
        slots,
        ranking_mode='post_cartesian',
        max_combos=4096,
        dimension_shape='16x16x16',
        cartesian_cap=4096,
    )
    assert len(full_wave) == 4096
    assert len({tuple(sorted(c.choices.items())) for c in full_wave}) == 4096


# ---------------------------------------------------------------------------
# Stage B: tla_check symmetry discovery, automorphism negative controls & TLC soundness
# ---------------------------------------------------------------------------


def test_symmetry_groups_and_automorphism_verifier_negative_controls():
    doc = _make_chain_branches(6, depth=2)
    model = tla_check.execution_model(doc)
    groups = tla_check._symmetry_groups(model)
    assert len(groups) == 1 and len(groups[0]) == 6
    assert tla_check._verify_automorphism_group(model, groups[0])

    # Seeded negative control 1: different attempt limit breaks symmetry for branch 6.
    m_lim = copy.deepcopy(model)
    m_lim['limits']['integrate_b6'] = 5
    assert not tla_check._verify_automorphism_group(m_lim, groups[0])
    g_lim = tla_check._symmetry_groups(m_lim)
    assert len(g_lim) == 1 and len(g_lim[0]) == 5

    # Seeded negative control 2: cross-branch dependency breaks symmetry.
    m_edge = copy.deepcopy(model)
    m_edge['preds']['integrate_b6'].append('integrate_b5')
    assert not tla_check._verify_automorphism_group(m_edge, groups[0])

    # Seeded negative control 3: asymmetric external shared resource breaks symmetry.
    m_res = copy.deepcopy(model)
    m_res['exclusive']['integrate_b6'] = ['builder']
    assert not tla_check._verify_automorphism_group(m_res, groups[0])
    g_res = tla_check._symmetry_groups(m_res)
    assert len(g_res) == 1 and len(g_res[0]) == 5

    # Seeded negative control 3b: cross-branch shared exclusive lock breaks symmetry.
    m_res2 = copy.deepcopy(model)
    m_res2['exclusive']['integrate_b6'] = ['checkout:b1']
    assert not tla_check._verify_automorphism_group(m_res2, groups[0])

    # Seeded negative control 4: branch 6 dropped from join (orphan) breaks symmetry.
    m_join = copy.deepcopy(model)
    m_join['preds']['combine'] = [p for p in m_join['preds']['combine'] if p != 'integrate_b6']
    assert not tla_check._verify_automorphism_group(m_join, groups[0])


@pytest.mark.skipif(not _has_tlc(), reason='Java 11+ or tla2tools.jar unavailable')
def test_tla_check_symmetry_positives_and_soundness_negative_controls(tmp_path: Path):
    # Positive 1: 6-branch 2-step DAG (unreduced ~90M states) verifies cleanly under symmetry.
    doc6 = _make_chain_branches(6, depth=2)
    res6 = tla_check.check(doc6, tmp_path / 'pos_6b_2step', timeout=30)
    assert res6['passed'], res6
    assert [r['run'] for r in res6['runs']] == ['safety', 'delivery']

    # Positive 2: 8-branch 1-step DAG verifies cleanly.
    doc8 = _make_chain_branches(8, depth=1)
    res8 = tla_check.check(doc8, tmp_path / 'pos_8b_1step', timeout=30)
    assert res8['passed'], res8

    # Positive 3: standalone Graph.tla (check_graph_tla) with symmetry wrapper.
    res_g = tla_check.check_graph_tla(tla_graph.render_graph_tla(doc6), tmp_path / 'pos_graph6', timeout=30)
    assert res_g['passed'], res_g

    # Mandatory Soundness Negative Control 1: build_attempts = 0 -> NoStuck.
    d_zero = _make_chain_branches(6, depth=2)
    d_zero['nodes'][-2]['node_limits']['build_attempts'] = 0
    r_zero = tla_check.check(d_zero, tmp_path / 'neg_zero', timeout=30)
    assert not r_zero['passed']
    assert r_zero['runs'][0]['violation']['property'] == 'NoStuck'

    # Mandatory Soundness Negative Control 2: cycle -> NoStuck.
    d_cyc = _make_chain_branches(6, depth=2)
    d_cyc['nodes'][1]['predecessors'].append('integrate_b1')
    r_cyc = tla_check.check(d_cyc, tmp_path / 'neg_cycle', timeout=30)
    assert not r_cyc['passed']
    assert r_cyc['runs'][0]['violation']['property'] == 'NoStuck'

    # Mandatory Soundness Negative Control 3: orphan branch (missing delivery route) -> DeliveredMeansAllDone.
    d_orp = _make_chain_branches(6, depth=2)
    d_orp['nodes'][-3]['predecessors'] = [p for p in d_orp['nodes'][-3]['predecessors'] if p != 'integrate_b6']
    r_orp = tla_check.check(d_orp, tmp_path / 'neg_orphan', timeout=30)
    assert not r_orp['passed']
    assert r_orp['runs'][0]['violation']['property'] == 'DeliveredMeansAllDone'

    # Mandatory Soundness Negative Control 4: dangling predecessor -> Assumption.
    d_pred = _make_chain_branches(6, depth=2)
    d_pred['nodes'][2]['predecessors'].append('nonexistent_step')
    r_pred = tla_check.check(d_pred, tmp_path / 'neg_pred', timeout=30)
    assert not r_pred['passed']
    assert r_pred['runs'][0]['violation']['property'] == 'Assumption'

    # Mandatory Soundness Negative Control 5: max_parallel = 0 -> Assumption.
    r_mp0 = tla_check.check(doc6, tmp_path / 'neg_mp0', max_parallel=0, timeout=30)
    assert not r_mp0['passed']
    assert r_mp0['runs'][0]['violation']['property'] == 'Assumption'

    # Mandatory Soundness Negative Control 6: standalone Graph.tla ASSUME failure under symmetry.
    d_ro = _make_chain_branches(6, depth=2)
    d_ro['nodes'][2]['authority_ceiling']['workspace'] = 'read'
    r_ro = tla_check.check_graph_tla(tla_graph.render_graph_tla(d_ro), tmp_path / 'neg_graph_ro', timeout=30)
    assert not r_ro['passed']
    assert r_ro['runs'][0]['violation']['property'] == 'Assumption'

    # Mandatory Soundness Negative Control 7: missing deliver node -> ValueError.
    d_nodeliv = _make_chain_branches(6, depth=1)
    d_nodeliv['nodes'] = [n for n in d_nodeliv['nodes'] if n['kind'] != 'deliver']
    with pytest.raises(ValueError, match='no deliver node'):
        tla_check.check(d_nodeliv, tmp_path / 'neg_nodeliv', timeout=30)

    # Mandatory Soundness Negative Control 8: broken scheduler exceeding MAX_PARALLEL STILL caught with SymView+SymBreak!
    pb_dir = tmp_path / 'neg_par_bound'
    pb_dir.mkdir()
    broken_spec = tla_check.SPEC.read_text(encoding='utf-8').replace(
        '/\\ Cardinality(Active) < MaxParallel',
        '/\\ Cardinality(Active) <= MaxParallel',
    )
    assert broken_spec != tla_check.SPEC.read_text(encoding='utf-8')
    (pb_dir / 'TaskGraphExec.tla').write_text(broken_spec, encoding='utf-8')
    model6 = tla_check.execution_model(doc6, max_parallel=2)
    sym6 = tla_check._symmetry_groups(model6)
    assert sym6 and tla_check._estimate_group_states(model6, sym6) > tla_check._SYM_REDUCTION_STATE_THRESHOLD
    (pb_dir / 'Plan.tla').write_text(tla_check.plan_module(model6, symmetry_groups=sym6), encoding='utf-8')
    (pb_dir / 'safety.cfg').write_text(tla_check.config(model6, False, use_symmetry=True), encoding='utf-8')
    out_pb, to_pb, _ = tla_check.run_tlc(pb_dir, 'safety', timeout=30)
    assert not to_pb
    viol = tla_check._violation(out_pb, model6)
    assert viol is not None and viol['property'] == 'ParallelBound', out_pb[-1200:]


# ---------------------------------------------------------------------------
# Stage C: AST isolation, mutation isolation, overlay SHA parity & A-09 cache invalidation
# ---------------------------------------------------------------------------


def test_check_core_preserves_strict_ast_import_isolation():
    tree = ast.parse((SCRIPTS_DIR / 'check_core.py').read_text(encoding='utf-8'))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split('.')[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split('.')[0])
    assert 'ground_core' not in imported
    assert 'assemble_core' not in imported
    assert 'jiuwenswarm' not in imported


def test_so_catalog_fast_clone_mutation_isolation_and_doc_identity():
    so_catalog.clear_catalog_cache()
    cat1 = so_catalog.build_catalog_index(ONTO_ROOT)
    tid = cat1['targets'][0]['id']
    assert cat1['targets'][0]['doc'] is cat1['workspace'].objects[tid]
    assert cat1['targets_by_id'][tid] is cat1['targets'][0]

    # Mutate returned catalog, doc, and workspace aggressively.
    orig_title = cat1['targets'][0]['title']
    cat1['targets'][0]['title'] = 'POISONED'
    cat1['targets'][0]['doc']['title'] = 'POISONED_DOC'
    cat1['workspace'].objects[tid]['_poison'] = True
    cat1['targets'].clear()

    cat2 = so_catalog.build_catalog_index(ONTO_ROOT)
    assert len(cat2['targets']) >= 1
    assert cat2['targets'][0]['title'] == orig_title
    assert cat2['targets'][0]['doc'].get('title') != 'POISONED_DOC'
    assert '_poison' not in cat2['workspace'].objects[tid]
    assert cat2['targets'][0]['doc'] is cat2['workspace'].objects[tid]


def test_so_lower_overlay_sha_canonical_and_rejects_symlink(tmp_path: Path):
    ov = tmp_path / 'ov'
    (ov / 'sub').mkdir(parents=True)
    (ov / 'a.yaml').write_text('hello: 1\n', encoding='utf-8', newline='\n')
    (ov / 'sub' / 'b.txt').write_text('world\n', encoding='utf-8', newline='\n')

    # Reference hash computed via independent os.walk
    ref_entries = []
    for dp, _, fns in os.walk(ov):
        for fn in fns:
            fp = Path(dp) / fn
            ref_entries.append((fp.relative_to(ov).as_posix(), hashlib.sha256(fp.read_bytes()).hexdigest()))
    ref_entries.sort()
    ref_h = hashlib.sha256()
    for rel, dig in ref_entries:
        ref_h.update(f'{rel}\0{dig}\0'.encode('utf-8'))

    got1 = so_lower.compute_overlay_tree_sha256(ov)
    assert got1 == ref_h.hexdigest()

    # Equal-length edit changes hash.
    (ov / 'a.yaml').write_text('hello: 2\n', encoding='utf-8', newline='\n')
    assert so_lower.compute_overlay_tree_sha256(ov) != got1

    # Real symlink inside overlay is rejected (when OS permits symlink creation).
    outside = tmp_path / 'outside.txt'
    outside.write_text('secret', encoding='utf-8')
    link_p = ov / 'sub' / 'escape.txt'
    try:
        os.symlink(outside, link_p)
    except (OSError, NotImplementedError):
        pass
    else:
        with pytest.raises(so_catalog.Stage0ValidationError, match='symlink|junction'):
            so_lower.compute_overlay_tree_sha256(ov)


def test_stage_c_caches_invalidate_on_same_mtime_equal_length_edit(tmp_path: Path):
    onto_copy = tmp_path / 'onto'
    shutil.copytree(ONTO_ROOT, onto_copy, ignore=shutil.ignore_patterns('__pycache__', '*.pyc', '.git'))

    req_p = PRELOAD / 'request.json'
    dec_p = PRELOAD / 'decision.yaml'
    con_p = tmp_path / 'contract.yaml'
    chk_p = tmp_path / 'check.txt'
    tid = 'spec/muse-spark-open-on-dgx-spark/target'

    ok1, _ = assemble_core.assemble_contract(onto_copy, tid, req_p, dec_p, con_p)
    assert ok1
    rc1, out1 = check_core.check_contract(req_p, con_p, onto_copy, out_check=chk_p)
    assert rc1 == 0, out1

    # Equal-length, identical-mtime_ns edit on target spec MUST invalidate BOTH check_core and assemble_core caches!
    target_file = onto_copy / 'examples' / 'specs' / 'muse-spark-open-on-dgx-spark.target.yaml'
    _equal_len_same_mtime_edit(target_file, 'DGX Spark', 'dgx spark')

    # Re-checking the old contract against the mutated ontology MUST fail [PIN] /basis/target/sha256!
    rc2, out2 = check_core.check_contract(req_p, con_p, onto_copy, out_check=chk_p)
    assert rc2 == 1
    assert '[PIN] /basis/target/sha256' in out2, out2

    # Re-assembling against the mutated ontology MUST produce a new target sha256 that passes check_core!
    con_p2 = tmp_path / 'contract2.yaml'
    ok2, _ = assemble_core.assemble_contract(onto_copy, tid, req_p, dec_p, con_p2)
    assert ok2
    assert con_p2.read_bytes() != con_p.read_bytes()
    rc3, out3 = check_core.check_contract(req_p, con_p2, onto_copy, out_check=chk_p)
    assert rc3 == 0, out3


# ---------------------------------------------------------------------------
# Stage D: in-process CLI parity, tamper fallback & cooperative cancellation
# ---------------------------------------------------------------------------


def test_inproc_cli_bit_exact_parity_with_subprocess(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    req_text = json.loads((PRELOAD / 'request.json').read_text(encoding='utf-8'))['description']
    dec_text = (PRELOAD / 'decision.yaml').read_text(encoding='utf-8')

    async def stub_invoke(prompt: str, system: str):
        return {'text': dec_text}

    compiler.clear_doctor_cache()
    run_inproc = tmp_path / 'run_inproc'
    st_in = asyncio.run(
        compiler.compile_intent(req_text, run_inproc, ontology_dir=ONTO_ROOT, invoke=stub_invoke, rounds=1)
    )
    assert st_in['state'] == 'succeeded', st_in

    monkeypatch.setenv('FACTORY_INTENT_CLI_SUBPROCESS', '1')
    compiler.clear_doctor_cache()
    run_sub = tmp_path / 'run_sub'
    st_sub = asyncio.run(
        compiler.compile_intent(req_text, run_sub, ontology_dir=ONTO_ROOT, invoke=stub_invoke, rounds=1)
    )
    assert st_sub['state'] == 'succeeded', st_sub

    for fname in ('request.json', 'ground.yaml', 'inspected_types.yaml', 'contract.yaml', 'check.txt', 'sheet.txt'):
        assert (run_inproc / fname).read_bytes() == (run_sub / fname).read_bytes(), f'mismatch in {fname}'


def test_inproc_cli_falls_back_to_subprocess_when_script_or_ref_modified(tmp_path: Path):
    onto_copy = tmp_path / 'onto_tamper'
    shutil.copytree(ONTO_ROOT, onto_copy, ignore=shutil.ignore_patterns('__pycache__', '*.pyc', '.git'))
    assert compiler._inproc_bundle_matches(onto_copy) is not None

    # Equal-length same-mtime edit to compiler/intent_compile.py MUST disable in-process shortcut!
    cli_copy = onto_copy / 'compiler' / 'intent_compile.py'
    _equal_len_same_mtime_edit(cli_copy, 'Stateless', 'STATELESS')
    assert compiler._inproc_bundle_matches(onto_copy) is None

    # Subprocess fallback still succeeds cleanly.
    proc = compiler._run_cli(['type', 'expert-cache', '--ontology', str(onto_copy)], onto=onto_copy, timeout=60)
    assert proc.returncode == 0
    assert 'expert-cache' in proc.stdout


def test_inproc_cli_respects_cancel_event():
    ev = threading.Event()
    ev.set()
    with pytest.raises(compiler.RunCancelledError):
        compiler._run_cli(['type', 'expert-cache', '--ontology', str(ONTO_ROOT)], onto=ONTO_ROOT, cancel_event=ev)


def test_inproc_doctor_ground_verify_concurrent_never_mutates_cached_ws(tmp_path: Path):
    """Concurrent in-process doctor/ground/verify must never mutate cached workspace objects or race on stdio."""
    bundle = compiler._inproc_bundle_matches(ONTO_ROOT)
    assert bundle is not None
    inproc_check_core = bundle['check_core']
    target_id = compiler.DEFAULT_TARGET
    ws_state = inproc_check_core._cached_workspace_state(ONTO_ROOT)
    ws_state['targets'].pop(target_id, None)

    class _ReadOnlyGuardDict(dict):
        def __setitem__(self, key, value):
            raise AssertionError(f'cached workspace target dict mutated in place: set {key!r}')

        def pop(self, *args, **kwargs):
            raise AssertionError(f'cached workspace target dict mutated in place: pop {args!r}')

        def __delitem__(self, key):
            raise AssertionError(f'cached workspace target dict mutated in place: del {key!r}')

        def update(self, *args, **kwargs):
            raise AssertionError('cached workspace target dict mutated in place: update')

        def __deepcopy__(self, memo):
            return {k: copy.deepcopy(v, memo) for k, v in self.items()}

    orig_target = ws_state['ws'].objects[target_id]
    ws_state['ws'].objects[target_id] = _ReadOnlyGuardDict(orig_target)

    req_text = json.loads((PRELOAD / 'request.json').read_text(encoding='utf-8'))['description']
    dec_text = (PRELOAD / 'decision.yaml').read_text(encoding='utf-8')
    errors: list[str] = []
    barrier = threading.Barrier(6)

    def _run_doctor(idx: int) -> None:
        try:
            barrier.wait(timeout=10)
            for _ in range(3):
                proc = compiler._run_cli(
                    ['doctor', '--ontology', str(ONTO_ROOT), '--target', target_id],
                    onto=ONTO_ROOT,
                    timeout=60,
                )
                if proc.returncode != 0 or 'READY' not in proc.stdout:
                    errors.append(f'doctor[{idx}] rc={proc.returncode} out={proc.stdout!r} err={proc.stderr!r}')
        except BaseException as exc:
            errors.append(f'doctor[{idx}] exc={type(exc).__name__}: {exc}')

    def _run_ground_verify(idx: int) -> None:
        try:
            barrier.wait(timeout=10)
            wdir = tmp_path / f'concurrent_{idx}'
            wdir.mkdir(parents=True, exist_ok=True)
            gproc = compiler._run_cli(
                ['ground', '--text', req_text, '--ontology', str(ONTO_ROOT), '--target', target_id, '--out-dir', str(wdir)],
                onto=ONTO_ROOT,
                timeout=60,
            )
            if gproc.returncode != 0 or not (wdir / 'ground.yaml').is_file():
                errors.append(f'ground[{idx}] rc={gproc.returncode} out={gproc.stdout!r} err={gproc.stderr!r}')
                return
            (wdir / 'decision.yaml').write_text(dec_text, encoding='utf-8')
            vproc = compiler._run_cli(
                ['verify', '--work-dir', str(wdir), '--ontology', str(ONTO_ROOT)],
                onto=ONTO_ROOT,
                timeout=60,
            )
            if vproc.returncode != 0 or 'CONTRACT READY:' not in vproc.stdout:
                errors.append(f'verify[{idx}] rc={vproc.returncode} out={vproc.stdout!r} err={vproc.stderr!r}')
        except BaseException as exc:
            errors.append(f'ground_verify[{idx}] exc={type(exc).__name__}: {exc}')

    try:
        threads = [
            threading.Thread(target=_run_doctor, args=(i,)) if i < 3 else threading.Thread(target=_run_ground_verify, args=(i,))
            for i in range(6)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=120)
            assert not t.is_alive(), 'concurrent inproc thread hung'
        assert errors == [], '\n'.join(errors)
        assert '_derived_budgets' not in ws_state['ws'].objects[target_id]
    finally:
        ws_state['ws'].objects[target_id] = orig_target


def test_tlc_command_and_child_env_isolate_java_io_tmpdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Concurrent TLC JVMs must each get an isolated java.io.tmpdir so they never race extracting TLC.tla."""
    monkeypatch.setenv('JAVA_TOOL_OPTIONS', '-Djava.io.tmpdir=/shared/tmp -XX:+UseG1GC')
    sub_a = tmp_path / '.tlc-tmp-safety-1'
    sub_b = tmp_path / '.tlc-tmp-delivery-2'
    cmd_a = tla_check._tlc_command('java', tmp_path / 'tla2tools.jar', tmp_path, 'safety', 'Plan.tla', workers='2', tmpdir=sub_a)
    cmd_b = tla_check._tlc_command('java', tmp_path / 'tla2tools.jar', tmp_path, 'delivery', 'Plan.tla', workers='2', tmpdir=sub_b)
    assert f'-Djava.io.tmpdir={sub_a}' in cmd_a
    assert f'-Djava.io.tmpdir={sub_b}' in cmd_b
    assert cmd_a != cmd_b
    env_a = tla_check._tlc_child_env(sub_a)
    assert env_a['TMPDIR'] == str(sub_a)
    assert env_a['TEMP'] == str(sub_a)
    assert '-Djava.io.tmpdir=/shared/tmp' not in env_a.get('JAVA_TOOL_OPTIONS', '')
    assert '-XX:+UseG1GC' in env_a.get('JAVA_TOOL_OPTIONS', '')


