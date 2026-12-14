"""TDD suite for #291: Unified Cockpit CC Catalog, ROI View & External-Repo CC Ingestion."""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

from fastapi.testclient import TestClient

from jiuwenswarm.factory.cc_catalog import (
    build_cc_factory_catalog,
    ingest_external_repo_recipe,
)

DEPLOY_FACTORY = Path(__file__).resolve().parents[2] / 'deploy' / 'factory'
if str(DEPLOY_FACTORY) not in sys.path:
    sys.path.insert(0, str(DEPLOY_FACTORY))

from cockpit_tailnet_server import create_cockpit_app  # noqa: E402


def _make_external_git_repo(tmp_path: Path) -> tuple[Path, str, str]:
    """Create a real pinned external git repo simulating an upstream llama.cpp PR."""
    repo = tmp_path / 'upstream-llamacpp'
    repo.mkdir()
    src = b'int llama_kv_cell_budget(int tokens) {\n  return tokens > 0 ? tokens : 0;\n}\n'
    (repo / 'src').mkdir()
    (repo / 'src' / 'llama-kv-cache.cpp').write_bytes(src)
    git = ['git', '-C', str(repo)]
    for args in [
        ['init', '-q'],
        ['add', 'src/llama-kv-cache.cpp'],
        ['-c', 'user.name=Upstream', '-c', 'user.email=upstream@example.invalid', 'commit', '-qm', 'Add KV slot budget helper'],
    ]:
        subprocess.run(git + args, check=True)
    rev = subprocess.check_output(git + ['rev-parse', 'HEAD'], text=True).strip()
    # Mutate working copy after commit to prove cc_factory reads the pinned git blob only
    (repo / 'src' / 'llama-kv-cache.cpp').write_bytes(b'// dirty unpinned worktree edit\n')
    return repo, rev, hashlib.sha256(src).hexdigest()


def test_cc_catalog_discovers_real_capsules_roi_and_rsi_repair_links():
    waves = [
        {
            'wave_id': 'run6-top4-64',
            'stock_baseline_decode': 300.0,
            'best_decode_tok_s': 492.8,
            'best_speedup_x': 1.64,
            'cc_actions': [
                {'cc': 'roofline_kernel_profiler', 'version': '1.1.0', 'role': 'profiler', 'action': 'upgrade'},
            ],
            'candidates': [
                {
                    'id': 'cand-win',
                    'control': False,
                    'evaluated': True,
                    'parity': True,
                    'eligible': True,
                    'decode_tok_s': 492.8,
                    'speedup_x': 1.64,
                    'stack': {'C': 'roofline_kernel_profiler', 'D': 'Q2_K', 'R': 'speculative_decode_suite'},
                },
                {
                    'id': 'cand-fail',
                    'control': False,
                    'evaluated': True,
                    'parity': False,
                    'eligible': False,
                    'decode_tok_s': 180.0,
                    'speedup_x': 0.60,
                    'stack': {'C': 'mamba_spec_rollback', 'D': 'Q2_K', 'R': 'stock'},
                },
            ],
        },
    ]
    rsi_loop = {
        'diagnoses': [
            {
                'diagnosis_id': 'diag-cc-01',
                'state': 'open',
                'cc_id': 'profiler.cuda_op_timer',
                'summary': 'Investigate timer step count mismatch on multi-GPU capture',
                'patch_receipt': 'sha256:deadbeef',
            },
        ],
        'report_handoffs': [],
    }

    catalog = build_cc_factory_catalog(waves=waves, rsi_loop=rsi_loop)
    assert catalog['schema'] == 'cockpit.cc_factory.catalog/1'
    assert catalog['summary']['total_count'] >= 10
    assert catalog['summary']['active_count'] >= 5
    assert catalog['summary']['rsi_repair_link_count'] >= 1

    by_dir = {row['dir_name']: row for row in catalog['entries']}
    assert 'roofline_kernel_profiler' in by_dir
    rk = by_dir['roofline_kernel_profiler']
    assert len(rk['sealed_sha256']) == 64
    assert 'bluezone-sm89' in rk['profile_bindings']
    assert rk['roi']['dispatches'] >= 1
    assert rk['roi']['build_pass_rate'] == 1.0
    assert rk['roi']['median_tok_s_delta'] > 100.0
    assert rk['roi']['recommended_action'] == 'promote'

    # RSI diagnosis linkage marks CC under_repair without mutating RSI package
    assert 'cuda_op_timer' in by_dir
    ct = by_dir['cuda_op_timer']
    assert ct['status'] == 'under_repair'
    assert ct['rsi_repair']['diagnosis_id'] == 'diag-cc-01'


def test_external_repo_recipe_ingests_and_seals_ccv2_package(tmp_path: Path):
    repo, rev, blob_sha = _make_external_git_repo(tmp_path)
    store_home = tmp_path / 'cc-factory-store'

    preview = ingest_external_repo_recipe(
        {
            'locator': 'https://github.com/ggml-org/llama.cpp',
            'local_path': str(repo),
            'revision': rev,
            'file': 'src/llama-kv-cache.cpp',
            'license': 'MIT',
            'reuse_approved': True,
            'cc_id': 'runtime.kv_slot_accounting',
            'target': 'serving.kv_slot_accounting',
            'version': '1.0.0',
            'symbol': 'llama_kv_cell_budget',
            'profile_bindings': ['bluezone-sm89', 'spark-gb10'],
            'changes': 'Clamp positive KV cell reservations and compute complete page-aligned blocks.',
            'preserves': 'Preserve exact greedy parity and non-negative KV bounds.',
            'operations': {
                'reserve_cells': 'Clamp KV cell reservation at zero.',
                'aligned_pages': 'Count complete KV pages by floor division.',
            },
            'reference_programs': {
                'reserve_cells': {'max': [{'get': ['tokens']}, {'value': 0}]},
                'aligned_pages': {'floor_div': [{'get': ['tokens']}, {'get': ['page_size']}]},
            },
            'training': [
                {'id': 'kv-r-t', 'operation': 'reserve_cells', 'argument': {'tokens': 256}, 'expected': 256},
                {'id': 'kv-p-t', 'operation': 'aligned_pages', 'argument': {'tokens': 512, 'page_size': 64}, 'expected': 8},
            ],
            'held_out': [
                {'id': 'kv-r-h', 'operation': 'reserve_cells', 'argument': {'tokens': -12}, 'expected': 0},
                {'id': 'kv-p-h', 'operation': 'aligned_pages', 'argument': {'tokens': 1000, 'page_size': 64}, 'expected': 15},
            ],
        },
        store_home=store_home,
    )

    assert preview['ok'] is True
    assert preview['outcome'] == 'experimental_admitted'
    assert len(preview['sealed_sha256']) >= 32
    assert preview['qualification_verdict'] == 'passed'
    assert preview['parity_summary']['held_out_passed'] == 2
    assert preview['parity_summary']['held_out_total'] == 2
    assert preview['parity_summary']['fault_controls_passed'] >= 2
    assert preview['source_provenance']['sha256'] == blob_sha
    assert preview['manifest'] is not None
    assert preview['manifest']['id'] == 'runtime.kv_slot_accounting'
    assert 'cc.yaml' in preview['bundle_files'] or 'TOOLS.json' in preview['bundle_files']
    assert preview['preview_only'] is True

    # Catalog immediately reflects the newly qualified receipt
    catalog = build_cc_factory_catalog(receipt_dirs=[store_home])
    assert catalog['summary']['qualified_receipt_count'] == 1
    ingested = next(r for r in catalog['entries'] if r['id'] == 'runtime.kv_slot_accounting')
    assert ingested['status'] == 'experimental'
    assert ingested['sealed_sha256'] == preview['sealed_sha256']


def test_cockpit_cc_factory_http_routes_read_only_and_operator_gated(tmp_path: Path, monkeypatch):
    monkeypatch.setenv('FACTORY_EXTRA_SCHEDULER_HOMES', '')
    monkeypatch.delenv('FACTORY_EXTRA_SCHEDULER_HOMES', raising=False)
    repo, rev, _ = _make_external_git_repo(tmp_path)
    recipe = {
        'locator': 'https://github.com/ggml-org/llama.cpp',
        'local_path': str(repo),
        'revision': rev,
        'file': 'src/llama-kv-cache.cpp',
        'license': 'MIT',
        'reuse_approved': True,
        'cc_id': 'runtime.kv_slot_http',
        'target': 'serving.kv_slot_http',
        'version': '1.0.0',
        'symbol': 'llama_kv_cell_budget',
        'profile_bindings': ['bluezone-sm89'],
        'operations': {
            'reserve_cells': 'Clamp KV cell reservation at zero.',
            'aligned_pages': 'Compute complete KV cache pages.',
        },
        'reference_programs': {
            'reserve_cells': {'max': [{'get': ['tokens']}, {'value': 0}]},
            'aligned_pages': {'floor_div': [{'get': ['tokens']}, {'get': ['page_size']}]},
        },
        'training': [
            {'id': 't1', 'operation': 'reserve_cells', 'argument': {'tokens': 16}, 'expected': 16},
            {'id': 't2', 'operation': 'aligned_pages', 'argument': {'tokens': 128, 'page_size': 64}, 'expected': 2},
        ],
        'held_out': [
            {'id': 'h1', 'operation': 'reserve_cells', 'argument': {'tokens': -5}, 'expected': 0},
            {'id': 'h2', 'operation': 'aligned_pages', 'argument': {'tokens': 300, 'page_size': 64}, 'expected': 4},
        ],
    }

    # 1) Read-only mode: GET catalog works, POST ingest is blocked with 403
    ro_app = create_cockpit_app(
        dist_dir=tmp_path,
        extra_stores=[tmp_path / 'ro'],
        lab_url='',
        rsi_url='',
        rsi_ops_dir=tmp_path / 'rsi',
        read_only=True,
    )
    with TestClient(ro_app) as client:
        cat_resp = client.get('/api/factory/cockpit/cc-factory/catalog')
        assert cat_resp.status_code == 200
        assert cat_resp.json()['summary']['total_count'] >= 10
        post_resp = client.post('/api/factory/cockpit/cc-factory/ingest', json=recipe)
        assert post_resp.status_code == 403

    # 2) Operator-gated writable mode: POST ingest qualifies and seals draft CCv2 package
    monkeypatch.setenv('COCKPIT_OPERATOR_TOKEN', 'op-secret-291')
    rw_app = create_cockpit_app(
        dist_dir=tmp_path,
        extra_stores=[tmp_path / 'rw'],
        lab_url='',
        rsi_url='',
        rsi_ops_dir=tmp_path / 'rsi',
        read_only=False,
    )
    with TestClient(rw_app) as client:
        unauth = client.post('/api/factory/cockpit/cc-factory/ingest', json=recipe)
        assert unauth.status_code == 401
        ok = client.post(
            '/api/factory/cockpit/cc-factory/ingest',
            json=recipe,
            auth=('operator', 'op-secret-291'),
        )
        assert ok.status_code == 200, ok.text
        body = ok.json()
        assert body['ok'] is True
        assert body['outcome'] == 'experimental_admitted'
        assert body['cc_id'] == 'runtime.kv_slot_http'
        assert body['manifest']['id'] == 'runtime.kv_slot_http'

        cat_after = client.get('/api/factory/cockpit/cc-factory/catalog', auth=('operator', 'op-secret-291')).json()
        assert any(r['id'] == 'runtime.kv_slot_http' for r in cat_after['entries'])
