"""Unit tests for the terminal combine_cdr node, tree-SHA binary cache, and dual-GPU screened sweep."""
from __future__ import annotations

from pathlib import Path
import subprocess

from jiuwenswarm.factory import cdr_fast_build, cdr_pipeline, scheduler_direct, variant_matrix
from jiuwenswarm.factory.variant_matrix import SlotOption, SlotSpec


def _make_git_lane(tmp_path: Path, name: str, rel_file: str, content: str, base_repo: Path | None = None):
    if base_repo is None:
        repo = tmp_path / 'base'
        repo.mkdir()
        subprocess.run(['git', 'init', '-q'], cwd=repo, check=True)
        subprocess.run(['git', 'config', 'user.email', 'test@example.invalid'], cwd=repo, check=True)
        subprocess.run(['git', 'config', 'user.name', 'Test'], cwd=repo, check=True)
        (repo / 'mmvq.cu').write_text('int mmvq() { return 0; }\n')
        (repo / 'norm.cu').write_text('int norm() { return 0; }\n')
        subprocess.run(['git', 'add', '.'], cwd=repo, check=True)
        subprocess.run(['git', 'commit', '-q', '-m', 'base'], cwd=repo, check=True)
        base = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=repo, text=True).strip()
        return repo, base
    wt = tmp_path / f'wt-{name}'
    subprocess.run(['git', 'worktree', 'add', '--detach', str(wt), 'HEAD'], cwd=base_repo, check=True)
    (wt / rel_file).write_text(content)
    subprocess.run(['git', 'add', rel_file], cwd=wt, check=True)
    subprocess.run(['git', 'commit', '-q', '-m', f'patch-{name}'], cwd=wt, check=True)
    base = subprocess.check_output(['git', 'rev-parse', 'HEAD~1'], cwd=wt, text=True).strip()
    return wt, base


def test_direct_combine_cdr_fault_isolates_failed_lane_and_dedups_builds(tmp_path: Path, monkeypatch) -> None:
    base_repo, base_commit = _make_git_lane(tmp_path, 'base', '', '')
    wt1, _ = _make_git_lane(tmp_path, 'c1', 'mmvq.cu', 'int mmvq() { return 8; }\n', base_repo)
    wt2, _ = _make_git_lane(tmp_path, 'c2', 'norm.cu', 'int norm() { return 4; }\n', base_repo)

    receipts = {
        'integrate_c1': {'checkout': str(wt1), 'base_commit': base_commit},
        'integrate_c2': {'checkout': str(wt2), 'base_commit': base_commit},
        'integrate_c3_failed': None,  # Failed upstream lane — must be fault-isolated, not fatal!
    }
    monkeypatch.setattr(
        scheduler_direct,
        '_upstream_diff_receipt',
        lambda host, tid, node: receipts.get(node['node_id']),
    )

    d_slot = SlotSpec(
        name='D_data',
        dimension='D',
        owned_paths=(),
        options=(
            SlotOption(name='stock', launch_flags={'-m': 'q4km.gguf'}),
            SlotOption(name='moe_q3k', launch_flags={'-m': 'q3k.gguf'}),
        ),
    )

    node = {
        'node_id': 'combine_cdr',
        'kind': 'merge',
        'depends_on': ['integrate_c1', 'integrate_c2', 'integrate_c3_failed'],
        'capsules': ['scheduler.select_cdr_wave', 'scheduler.dispatch_cdr_matrix'],
    }
    wave_dir = tmp_path / 'wave-test-cdr'
    res = scheduler_direct.try_direct_combine_cdr(
        host=None,
        task_id='t-cdr',
        node=node,
        wave_dir=wave_dir,
        base_repo=base_repo,
        base_ref=base_commit,
        data_slot=d_slot,
        deliveries_budget=16,
        target_profile='bluezone-sm89',
    )
    assert res is not None and res['mode'] == 'direct_combine_cdr'
    assert res['patch_count'] == 2
    assert res['raw_total'] == 32  # 2 x 2 x 2 x 4 = 32 combinations
    assert res['selected_count'] == 16
    assert res['unique_builds'] == 4  # 2 x 2 unique C-patch trees for 16 combos (4.0x dedup!)
    assert len(res['skipped_lanes']) == 1 and res['skipped_lanes'][0]['node_id'] == 'integrate_c3_failed'
    assert Path(res['report_path']).is_file()
    assert Path(res['heatmap_path']).is_file()
    assert Path(res['manifest_path']).is_file()


def test_tree_sha_binary_cache_and_dual_gpu_screened_sweep(tmp_path: Path) -> None:
    cache_root = tmp_path / 'build-cache'
    wt = tmp_path / 'wt'
    wt.mkdir()
    builds = []

    def fake_build(worktree: Path, out_bin: Path) -> Path:
        builds.append(worktree)
        out_bin.write_text('#!/bin/sh\nexit 0\n')
        out_bin.chmod(0o755)
        return out_bin

    r1 = cdr_fast_build.lookup_or_build_binary(wt, 'abc123tree', cache_root=cache_root, build_fn=fake_build)
    r2 = cdr_fast_build.lookup_or_build_binary(wt, 'abc123tree', cache_root=cache_root, build_fn=fake_build)
    assert r1['cache_hit'] is False
    assert r2['cache_hit'] is True
    assert len(builds) == 1  # Compiled ONCE, reused on second wave!

    # Test dual-GPU concurrent Tier-1 screen + Top-3 certification across 16 combos
    slots = [
        SlotSpec(name='C_slot', dimension='C', owned_paths=(), options=(SlotOption('stock'), SlotOption('c1', env_flags={'C': '1'}))),
        SlotSpec(name='D_slot', dimension='D', owned_paths=(), options=(SlotOption('stock'), SlotOption('d1', launch_flags={'-m': 'd1'}))),
        SlotSpec(name='R_slot', dimension='R', owned_paths=(), options=(
            SlotOption('stock'),
            SlotOption('r1', env_flags={'R': '1'}),
            SlotOption('r2', env_flags={'R': '2'}),
            SlotOption('r3', env_flags={'R': '3'}),
        )),
    ]
    combos, _, _ = cdr_pipeline.run_cdr_selection(slots, wave_id='w-dual', target_profile='bluezone-sm89', deliveries_budget=16)
    seen_gpus: set[str] = set()
    cert_count = [0]

    def screen_fn(cid: str, combo, gpu: str, port: int) -> dict:
        seen_gpus.add(gpu)
        tok = 250.0 + (10.0 if combo.choices['D_slot'] == 'd1' else 0.0) + (5.0 if combo.choices['R_slot'] == 'r3' else 0.0)
        return {'id': cid, 'decode_tok_s': tok, 'parity': True, 'status': 'screened'}

    def certify_fn(cid: str, combo, gpu: str, port: int) -> dict:
        cert_count[0] += 1
        return {'id': cid, 'decode_tok_s': 266.0, 'parity': True, 'status': 'certified'}

    out = cdr_fast_build.run_dual_gpu_screened_sweep(
        combos, wave_id='w-dual', gpu_ids=('0', '1'), screen_fn=screen_fn, certify_fn=certify_fn, finalist_k=3,
    )
    assert seen_gpus == {'0', '1'}
    assert cert_count[0] == 3
    assert len(out['results']) == 16
    assert out['timing']['gpus_used'] == 2
