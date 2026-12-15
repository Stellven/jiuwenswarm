"""TDD tests for the E2E Component Sealing System."""
from __future__ import annotations

from pathlib import Path

import pytest

from jiuwenswarm.factory import component_seals as cs


def _make_repo(tmp_path: Path) -> tuple[Path, dict]:
    (tmp_path / "a.py").write_text("print('a v1')\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("print('b v1')\n", encoding="utf-8")
    reg = cs.new_registry({
        "stage_a": {"stage_order": 1, "description": "Stage A", "min_passes": 3, "files": ["a.py"]},
        "stage_b": {"stage_order": 2, "description": "Stage B", "min_passes": 2, "files": ["b.py"]},
    })
    return tmp_path, reg


def test_component_seals_after_min_consecutive_distinct_passes(tmp_path: Path):
    repo, reg = _make_repo(tmp_path)

    r1 = cs.record_run(reg, "stage_a", passed=True, receipt_id="run-1", repo_root=repo)
    assert r1["status"] == "unsealed"
    assert r1["consecutive_passes"] == 1

    # Replaying the exact same receipt_id on the same digest must NOT inflate pass count.
    r1_dup = cs.record_run(reg, "stage_a", passed=True, receipt_id="run-1", repo_root=repo)
    assert r1_dup["consecutive_passes"] == 1
    assert r1_dup["status"] == "unsealed"

    r2 = cs.record_run(reg, "stage_a", passed=True, receipt_id="run-2", repo_root=repo)
    assert r2["status"] == "unsealed"
    assert r2["consecutive_passes"] == 2

    r3 = cs.record_run(reg, "stage_a", passed=True, receipt_id="run-3", repo_root=repo)
    assert r3["status"] == "sealed"
    assert r3["consecutive_passes"] == 3
    assert r3["sealed_digest"] == r3["current_digest"]


def test_editing_sealed_file_immediately_marks_component_drifted(tmp_path: Path):
    repo, reg = _make_repo(tmp_path)
    cs.record_run(reg, "stage_b", passed=True, receipt_id="run-1", repo_root=repo)
    sealed = cs.record_run(reg, "stage_b", passed=True, receipt_id="run-2", repo_root=repo)
    assert sealed["status"] == "sealed"

    # Mutate owning file -> seal must detect drift immediately.
    (repo / "b.py").write_text("print('b v2 mutated')\n", encoding="utf-8")
    report = cs.verify_all(reg, repo_root=repo)
    row = next(r for r in report["components"] if r["component"] == "stage_b")
    assert row["status"] == "drifted"
    assert row["changed_files"] == ["b.py"]
    assert "stage_b" in report["prime_suspects"]


def test_recording_failure_breaks_seal_and_requires_fresh_passes(tmp_path: Path):
    repo, reg = _make_repo(tmp_path)
    cs.record_run(reg, "stage_b", passed=True, receipt_id="run-1", repo_root=repo)
    cs.record_run(reg, "stage_b", passed=True, receipt_id="run-2", repo_root=repo)
    assert cs.evaluate_component("stage_b", reg["components"]["stage_b"], repo_root=repo)["status"] == "sealed"

    broken = cs.record_run(reg, "stage_b", passed=False, receipt_id="run-3-fail", evidence="502", repo_root=repo)
    assert broken["status"] == "broken"
    assert broken["consecutive_passes"] == 0
    assert broken["sealed_digest"] is None

    # One pass is not enough; needs min_passes=2 fresh passes.
    p1 = cs.record_run(reg, "stage_b", passed=True, receipt_id="run-4", repo_root=repo)
    assert p1["status"] == "unsealed"
    assert p1["consecutive_passes"] == 1
    p2 = cs.record_run(reg, "stage_b", passed=True, receipt_id="run-5", repo_root=repo)
    assert p2["status"] == "sealed"


def test_cli_verify_exit_codes_and_shipped_registry_valid(tmp_path: Path):
    repo, reg = _make_repo(tmp_path)
    reg_path = tmp_path / "seals.json"
    cs.save_registry(reg, reg_path)

    # Unsealed (not drifted/broken) passes ordinary verify, fails --require-all-sealed.
    assert cs.main(["--registry", str(reg_path), "--repo-root", str(repo), "verify"]) == 0
    assert cs.main(["--registry", str(reg_path), "--repo-root", str(repo), "verify", "--require-all-sealed"]) == 1

    # Seal stage_b, then drift it -> verify must exit 1.
    assert cs.main(["--registry", str(reg_path), "--repo-root", str(repo), "record", "stage_b", "--passed", "--receipt", "r1"]) == 0
    assert cs.main(["--registry", str(reg_path), "--repo-root", str(repo), "record", "stage_b", "--passed", "--receipt", "r2"]) == 0
    (repo / "b.py").write_text("changed\n", encoding="utf-8")
    assert cs.main(["--registry", str(reg_path), "--repo-root", str(repo), "verify"]) == 1

    # Shipped M2 component-seals.json must load cleanly and have zero drifted/broken stages.
    shipped = cs.load_registry()
    report = cs.verify_all(shipped)
    assert report["counts"]["drifted"] == 0, report
    assert report["counts"]["broken"] == 0, report
    assert len(report["components"]) == 8
