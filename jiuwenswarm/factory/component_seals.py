"""E2E Component Sealing System.

Tracks which stages of the Software Factory E2E pipeline have been proven
reliable across repeated verified runs, sealing each stage against the exact
SHA-256 digest of its owning source files.

States per component:
  - ``unsealed``: fewer than ``min_passes`` consecutive verified passes.
  - ``sealed``: >= ``min_passes`` consecutive verified passes on the current
    file digest, with zero intervening failures. Safe & decent — do not rewrite
    blindly when debugging downstream stages.
  - ``drifted``: was ``sealed``, but one or more owning files changed since the
    seal was recorded. Prime suspect if an E2E run regresses.
  - ``broken``: recorded a failure on the current digest; requires
    ``min_passes`` fresh consecutive passes to re-seal.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA = "factory.component-seals/1"
DEFAULT_MIN_PASSES = 3
DEFAULT_REGISTRY = Path(__file__).with_name("component-seals.json")
REPO_ROOT = Path(__file__).resolve().parents[2]

DEFAULT_COMPONENTS: dict[str, dict[str, Any]] = {
    "browser_intake": {
        "stage_order": 1,
        "description": "Cockpit SPA intake, Tailnet server routing, and authenticated launch API",
        "min_passes": 3,
        "files": [
            "deploy/factory/cockpit_tailnet_server.py",
            "jiuwenswarm/channels/web/frontend/src/features/factoryRuns/TailnetCockpit.tsx",
            "jiuwenswarm/channels/web/frontend/src/features/factoryRuns/cockpit/CdrWaveIntakeCard.tsx",
        ],
    },
    "reviewer_preflight": {
        "stage_order": 2,
        "description": "Fail-closed reviewer/actor/planner model, Java/TLC, and CUDA toolkit preflight",
        "min_passes": 3,
        "files": [
            "jiuwenswarm/factory/reviewer_preflight.py",
            "jiuwenswarm/factory/fresh_bluezone.py",
        ],
    },
    "intent_compiler": {
        "stage_order": 3,
        "description": "Plain-English Bluezone Granite intent compilation and 16-check contract freeze",
        "min_passes": 3,
        "files": [
            "jiuwenswarm/factory/intent_compiler.py",
            "system-ontology/compiler/scripts/assemble_core.py",
            "system-ontology/examples/specs/granite-4.0-h-tiny-on-bluezone-sm89.target.yaml",
        ],
    },
    "planner_tlc": {
        "stage_order": 4,
        "description": "Formal Planner IR synthesis, lane selection, and TLC safety verification",
        "min_passes": 3,
        "files": [
            "jiuwenswarm/factory/ai_planner.py",
            "jiuwenswarm/factory/plan_select.py",
            "jiuwenswarm/factory/tla_check.py",
        ],
    },
    "inspect_engine": {
        "stage_order": 5,
        "description": "Engine Inspector + Source Workbench + whole-node review closure",
        "min_passes": 3,
        "files": [
            "jiuwenswarm/factory/node_check.py",
            "jiuwenswarm/factory/source_claim.py",
            "jiuwenswarm/factory/source_workbench.py",
        ],
    },
    "scheduler_integration": {
        "stage_order": 6,
        "description": "Compact Scheduler brief, DeepAgent Granite Builder CC integration, and non-masking halts",
        "min_passes": 3,
        "files": [
            "jiuwenswarm/factory/scheduler.py",
            "jiuwenswarm/factory/scheduler_brief.py",
            "jiuwenswarm/factory/agent_runtime.py",
        ],
    },
    "lab_execution": {
        "stage_order": 7,
        "description": "Dual-GPU Lab Manager, Lab Agent parity/screening, and Tier-3 kernel profiling",
        "min_passes": 3,
        "files": [
            "deploy/lab_agent/lab_loop_manager.py",
            "deploy/lab_agent/spark_command_adapter.py",
            "jiuwenswarm/factory/gui_wave_lab.py",
            "jiuwenswarm/factory/kernel_profile.py",
        ],
    },
    "cockpit_readback": {
        "stage_order": 8,
        "description": "Cockpit snapshot ingestion, Roofline provenance, and live campaign readback",
        "min_passes": 3,
        "files": [
            "jiuwenswarm/factory/cockpit_adapters.py",
            "jiuwenswarm/channels/web/frontend/src/features/factoryRuns/cockpit/LiveBenchmarkingPage.tsx",
        ],
    },
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _file_sha256(path: Path) -> str:
    raw = path.read_bytes().replace(b"\r\n", b"\n")
    return hashlib.sha256(raw).hexdigest()


def compute_component_digest(files: list[str], *, repo_root: Path = REPO_ROOT) -> tuple[str, dict[str, str | None]]:
    """Compute a deterministic combined SHA-256 over the sorted owning files."""
    per_file: dict[str, str | None] = {}
    h = hashlib.sha256()
    for rel in sorted(dict.fromkeys(files)):
        target = (repo_root / rel).resolve()
        try:
            target.relative_to(repo_root.resolve())
        except ValueError as exc:
            raise ValueError(f"Component file escapes repo root: {rel}") from exc
        if not target.is_file():
            per_file[rel] = None
            h.update(f"{rel}:MISSING\n".encode("utf-8"))
        else:
            digest = _file_sha256(target)
            per_file[rel] = digest
            h.update(f"{rel}:{digest}\n".encode("utf-8"))
    return h.hexdigest(), per_file


def new_registry(components: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    spec = components if components is not None else DEFAULT_COMPONENTS
    entries: dict[str, dict[str, Any]] = {}
    for name, cfg in spec.items():
        entries[name] = {
            "stage_order": int(cfg.get("stage_order", 99)),
            "description": str(cfg.get("description", "")),
            "min_passes": int(cfg.get("min_passes", DEFAULT_MIN_PASSES)),
            "files": list(cfg.get("files", [])),
            "status": "unsealed",
            "sealed_digest": None,
            "sealed_at": None,
            "sealed_file_digests": {},
            "consecutive_passes": 0,
            "receipts": [],
        }
    return {"schema": SCHEMA, "updated_at": _now_iso(), "components": entries}


def load_registry(path: Path = DEFAULT_REGISTRY) -> dict[str, Any]:
    if not path.is_file():
        return new_registry()
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("schema") != SCHEMA or not isinstance(data.get("components"), dict):
        raise ValueError(f"Invalid component seals registry schema at {path}")
    return data


def save_registry(registry: dict[str, Any], path: Path = DEFAULT_REGISTRY) -> Path:
    registry["schema"] = SCHEMA
    registry["updated_at"] = _now_iso()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(registry, indent=2, sort_keys=False) + "\n", encoding="utf-8")
    return path


def evaluate_component(
    name: str,
    entry: dict[str, Any],
    *,
    repo_root: Path = REPO_ROOT,
) -> dict[str, Any]:
    """Evaluate live seal status of a single component against current files on disk."""
    files = list(entry.get("files") or [])
    current_digest, current_files = compute_component_digest(files, repo_root=repo_root)
    missing = [rel for rel, dig in current_files.items() if dig is None]
    stored_status = str(entry.get("status") or "unsealed")
    sealed_digest = entry.get("sealed_digest")
    min_passes = int(entry.get("min_passes", DEFAULT_MIN_PASSES))
    consecutive = int(entry.get("consecutive_passes", 0))

    changed_files: list[str] = []
    sealed_map = entry.get("sealed_file_digests") or {}
    if sealed_digest and sealed_digest != current_digest:
        for rel, dig in current_files.items():
            if sealed_map.get(rel) != dig:
                changed_files.append(rel)

    if missing:
        effective_status = "drifted" if stored_status == "sealed" else "broken"
        reason = f"Missing owning files: {', '.join(missing)}"
    elif stored_status == "sealed":
        if sealed_digest == current_digest and consecutive >= min_passes:
            effective_status = "sealed"
            reason = f"Sealed ({consecutive}/{min_passes} verified passes, files unchanged)"
        else:
            effective_status = "drifted"
            reason = (
                f"Files changed since seal: {', '.join(changed_files)}"
                if changed_files
                else "Sealed digest mismatch or insufficient pass count"
            )
    elif stored_status == "broken":
        effective_status = "broken"
        reason = "Last recorded run failed; requires fresh passes to re-seal"
    else:
        effective_status = "unsealed"
        reason = f"Needs {max(0, min_passes - consecutive)} more verified pass(es) ({consecutive}/{min_passes})"

    return {
        "component": name,
        "stage_order": int(entry.get("stage_order", 99)),
        "description": str(entry.get("description", "")),
        "status": effective_status,
        "stored_status": stored_status,
        "min_passes": min_passes,
        "consecutive_passes": consecutive,
        "current_digest": current_digest,
        "sealed_digest": sealed_digest,
        "sealed_at": entry.get("sealed_at"),
        "changed_files": changed_files,
        "missing_files": missing,
        "reason": reason,
    }


def record_run(
    registry: dict[str, Any],
    component: str,
    *,
    passed: bool,
    receipt_id: str,
    evidence: str = "",
    run_kind: str = "live",
    repo_root: Path = REPO_ROOT,
) -> dict[str, Any]:
    """Record a verified pass or failure for a component and update its seal state."""
    components = registry.get("components") or {}
    if component not in components:
        raise KeyError(f"Unknown component: {component}")
    if not receipt_id or not receipt_id.strip():
        raise ValueError("receipt_id must be a non-empty string")

    entry = components[component]
    files = list(entry.get("files") or [])
    current_digest, current_files = compute_component_digest(files, repo_root=repo_root)
    missing = [rel for rel, dig in current_files.items() if dig is None]
    if passed and missing:
        raise ValueError(f"Cannot record passing receipt with missing files: {', '.join(missing)}")

    receipts = list(entry.get("receipts") or [])
    # Deduplicate identical (receipt_id, digest) so replaying one receipt cannot inflate pass count.
    if any(r.get("receipt_id") == receipt_id and r.get("digest") == current_digest for r in receipts):
        return evaluate_component(component, entry, repo_root=repo_root)

    receipt = {
        "receipt_id": receipt_id.strip(),
        "passed": bool(passed),
        "run_kind": str(run_kind),
        "digest": current_digest,
        "evidence": str(evidence),
        "recorded_at": _now_iso(),
    }
    receipts.append(receipt)
    entry["receipts"] = receipts[-50:]

    if not passed:
        entry["consecutive_passes"] = 0
        entry["status"] = "broken"
        entry["sealed_digest"] = None
        entry["sealed_at"] = None
        entry["sealed_file_digests"] = {}
        return evaluate_component(component, entry, repo_root=repo_root)

    # Count trailing consecutive passes matching the current digest.
    consecutive = 0
    for item in reversed(entry["receipts"]):
        if item.get("passed") is True and item.get("digest") == current_digest:
            consecutive += 1
        else:
            break
    entry["consecutive_passes"] = consecutive
    min_passes = int(entry.get("min_passes", DEFAULT_MIN_PASSES))

    if consecutive >= min_passes:
        entry["status"] = "sealed"
        entry["sealed_digest"] = current_digest
        entry["sealed_at"] = _now_iso()
        entry["sealed_file_digests"] = current_files
    else:
        entry["status"] = "unsealed"
        if entry.get("sealed_digest") != current_digest:
            entry["sealed_digest"] = None
            entry["sealed_at"] = None
            entry["sealed_file_digests"] = {}

    return evaluate_component(component, entry, repo_root=repo_root)


def verify_all(registry: dict[str, Any], *, repo_root: Path = REPO_ROOT) -> dict[str, Any]:
    """Verify every component in the registry and return a triage summary."""
    rows = [
        evaluate_component(name, entry, repo_root=repo_root)
        for name, entry in (registry.get("components") or {}).items()
    ]
    rows.sort(key=lambda r: (r["stage_order"], r["component"]))
    counts = {"sealed": 0, "unsealed": 0, "drifted": 0, "broken": 0}
    for row in rows:
        counts[row["status"]] = counts.get(row["status"], 0) + 1
    prime_suspects = [r["component"] for r in rows if r["status"] in {"drifted", "broken"}]
    if not prime_suspects:
        prime_suspects = [r["component"] for r in rows if r["status"] == "unsealed"]
    return {
        "schema": SCHEMA,
        "verified_at": _now_iso(),
        "counts": counts,
        "all_sealed": counts["sealed"] == len(rows) and len(rows) > 0,
        "prime_suspects": prime_suspects,
        "components": rows,
    }


def _print_table(report: dict[str, Any]) -> None:
    print(f"E2E Component Seals ({report['verified_at']})")
    print(f"{'#':>2}  {'Component':22s}  {'Status':10s}  {'Passes':7s}  Notes")
    print("-" * 92)
    for r in report["components"]:
        passes = f"{r['consecutive_passes']}/{r['min_passes']}"
        print(f"{r['stage_order']:>2}  {r['component']:22s}  {r['status'].upper():10s}  {passes:7s}  {r['reason']}")
    print("-" * 92)
    c = report["counts"]
    print(
        f"Summary: sealed={c['sealed']} unsealed={c['unsealed']} "
        f"drifted={c['drifted']} broken={c['broken']} | "
        f"focus_next={', '.join(report['prime_suspects']) or 'none'}"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Software Factory E2E Component Sealing System")
    parser.add_argument("--registry", type=Path, default=DEFAULT_REGISTRY)
    parser.add_argument("--repo-root", type=Path, default=REPO_ROOT)
    parser.add_argument("--json", action="store_true", dest="as_json")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status", help="Show live seal status of all E2E components")
    v = sub.add_parser("verify", help="Exit non-zero if any sealed component drifted or is broken")
    v.add_argument("--require-all-sealed", action="store_true")

    rec = sub.add_parser("record", help="Record a verified pass or failure receipt for a component")
    rec.add_argument("component")
    rec.add_argument("--passed", dest="passed", action="store_true")
    rec.add_argument("--failed", dest="passed", action="store_false")
    rec.set_defaults(passed=True)
    rec.add_argument("--receipt", required=True)
    rec.add_argument("--evidence", default="")
    rec.add_argument("--kind", default="live")

    args = parser.parse_args(argv)
    reg = load_registry(args.registry)

    if args.cmd == "record":
        res = record_run(
            reg,
            args.component,
            passed=args.passed,
            receipt_id=args.receipt,
            evidence=args.evidence,
            run_kind=args.kind,
            repo_root=args.repo_root,
        )
        save_registry(reg, args.registry)
        if args.as_json:
            print(json.dumps(res, indent=2))
        else:
            print(f"{res['component']}: {res['status'].upper()} ({res['consecutive_passes']}/{res['min_passes']}) - {res['reason']}")
        return 0

    report = verify_all(reg, repo_root=args.repo_root)
    if args.as_json:
        print(json.dumps(report, indent=2))
    else:
        _print_table(report)

    if args.cmd == "verify":
        if report["counts"]["drifted"] > 0 or report["counts"]["broken"] > 0:
            return 1
        if args.require_all_sealed and not report["all_sealed"]:
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
