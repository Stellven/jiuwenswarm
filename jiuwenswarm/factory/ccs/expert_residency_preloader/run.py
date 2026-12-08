"""CCv2 native entrypoint for ``engine.build_expert_residency_preloader``."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Any

from helpers.verify_gate import (
    check_default_off_gate,
    check_markers_and_gate_guard,
    check_ranking_and_arbitration_hooks,
)
from helpers.verify_ranking import validate_and_plan_ranking

DEFAULT_ENV_GATE = "LLAMA_EXPERT_PRELOAD"
ALLOWED_PATHS = frozenset({
    "src/CMakeLists.txt",
    "src/llama-context.cpp",
    "src/llama-context.h",
    "src/llama-moe-cache.cpp",
    "src/llama-moe-cache.h",
    "src/llama-expert-weight-cache.cpp",
    "src/llama-expert-weight-cache.h",
    "src/llama-expert-preload.cpp",
    "src/llama-expert-preload.h",
    "tools/server/server-context.cpp",
})
STATIC_STAGE = "native CC execution"
COMPILE_STAGE = "compile"


def _git(checkout: Path, *args: str, patch: bytes | None = None, accepted: tuple[int, ...] = (0,)) -> bytes:
    cmd = ["git", "--no-optional-locks", "-C", str(checkout), *args]
    res = subprocess.run(cmd, input=patch, capture_output=True)
    if res.returncode not in accepted:
        detail = (res.stderr or res.stdout).decode(errors="replace").strip()
        raise ValueError(f"git {args[0]} exited {res.returncode}: {detail}")
    return res.stdout


def _working_diff(checkout: Path) -> bytes:
    opts = ("--binary", "--no-ext-diff", "--no-textconv", "--no-renames", "--src-prefix=a/", "--dst-prefix=b/")
    patch = _git(checkout, "diff", *opts, "HEAD", "--")
    for raw in _git(checkout, "ls-files", "--others", "--exclude-standard", "-z").split(b"\0"):
        if raw:
            patch += _git(
                checkout, "diff", "--no-index", *opts, "--", "/dev/null", os.fsdecode(raw), accepted=(0, 1),
            )
    return patch


def _patch_paths(checkout: Path, patch: bytes) -> set[str]:
    if not patch.strip():
        raise ValueError("Candidate patch is empty")
    unsafe = rb"^(?:rename |copy |old mode |new mode |deleted file mode |new file mode (?!100644$))"
    if re.search(unsafe, patch, re.MULTILINE):
        raise ValueError("Expected regular text edits and 0644 file additions only")
    stats = _git(checkout, "apply", "--numstat", "-z", "-", patch=patch)
    paths: set[str] = set()
    for record in stats.split(b"\0")[:-1]:
        added, removed, raw_path = record.split(b"\t", 2)
        if not raw_path or added == b"-" or removed == b"-":
            raise ValueError("Binary diffs are not allowed in residency preloader patches")
        paths.add(os.fsdecode(raw_path))
    if not paths:
        raise ValueError("Candidate patch touched zero files")
    return paths


def _extract_added_cpp(patch: bytes) -> str:
    lines: list[str] = []
    in_cpp = False
    for line in patch.decode("utf-8", errors="replace").splitlines():
        if line.startswith("diff --git "):
            in_cpp = False
        elif line.startswith("+++ "):
            target = line[4:].split("\t", 1)[0].removeprefix("b/")
            in_cpp = Path(target).suffix in {".cpp", ".cc", ".h", ".hpp"}
        elif in_cpp and line.startswith("+") and not line.startswith("+++"):
            lines.append(line[1:])
    return "\n".join(lines)


def _materialize_and_check_syntax(checkout: Path, patch: bytes, touched: set[str], from_worktree: bool) -> tuple[str, str, str]:
    with tempfile.TemporaryDirectory(prefix="residency-preloader-") as tmp:
        scratch = Path(tmp)
        new_cpp_files: list[Path] = []
        for rel in sorted(touched):
            dest = scratch / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            src = checkout / rel
            if from_worktree and src.is_file():
                shutil.copy2(src, dest)
                if Path(rel).name.startswith("llama-expert-preload.") and Path(rel).suffix in {".cpp", ".h"}:
                    new_cpp_files.append(dest)
            elif not from_worktree and src.is_file():
                shutil.copy2(src, dest)
        if not from_worktree:
            subprocess.run(["git", "init", "-q"], cwd=scratch, check=True, capture_output=True)
            for rel in sorted(touched):
                src = checkout / rel
                if src.is_file():
                    dest = scratch / rel
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src, dest)
            _git(scratch, "apply", "--whitespace=nowarn", "-", patch=patch)
            for rel in sorted(touched):
                dest = scratch / rel
                if dest.is_file() and Path(rel).name.startswith("llama-expert-preload.") and Path(rel).suffix in {".cpp", ".h"}:
                    new_cpp_files.append(dest)

        if not new_cpp_files:
            return "pass", STATIC_STAGE, "No standalone llama-expert-preload.{h,cpp} files added; scope diff clean"

        cxx = shutil.which("clang++") or shutil.which("g++") or shutil.which("c++")
        if not cxx:
            return "skipped", STATIC_STAGE, "No host C++ compiler found for -fsyntax-only check"

        # Compile the materialized candidate with access to unchanged headers
        # from the pinned checkout. Prefer materialized headers over base copies.
        include_dirs = (scratch / "src", checkout / "src", checkout / "include",
                        checkout / "ggml/include", checkout / "vendor")
        include_flags = [f"-I{directory}" for directory in include_dirs]
        for cpp_file in new_cpp_files:
            cmd = [cxx, "-std=c++17", "-fsyntax-only", *include_flags, "-x", "c++", str(cpp_file)]
            proc = subprocess.run(cmd, capture_output=True, text=True)
            if proc.returncode != 0:
                return "fail", COMPILE_STAGE, f"{cpp_file.name}: {(proc.stderr or proc.stdout).strip()[:300]}"
        return "pass", COMPILE_STAGE, f"Verified C++17 syntax on {[p.name for p in new_cpp_files]}"


def verify(inputs: dict[str, Any]) -> dict[str, Any]:
    checks: list[dict[str, str]] = []

    def record(name: str, status: str, detail: str, stage: str = STATIC_STAGE) -> None:
        checks.append({"name": name, "status": status, "stage": stage, "detail": str(detail)})

    checkout = Path(str(inputs["checkout"])).expanduser().resolve()
    env_gate = str(inputs.get("env_gate") or DEFAULT_ENV_GATE).strip() or DEFAULT_ENV_GATE
    diff_path = inputs.get("diff_path")
    ranking_path = inputs.get("ranking_path")
    extra_markers = list(inputs.get("markers") or [])

    if not (checkout / ".git").exists():
        record("patch_scope", "fail", f"Not a Git checkout: {checkout}")
        return {"done": False, "checks": checks}

    try:
        patch = Path(str(diff_path)).expanduser().read_bytes() if diff_path else _working_diff(checkout)
        touched = _patch_paths(checkout, patch)
        if diff_path:
            _git(checkout, "apply", "--check", "-", patch=patch)
        forbidden = sorted(touched - ALLOWED_PATHS)
        if forbidden:
            record("patch_scope", "fail", f"Forbidden paths touched outside SOURCE-MAP.md: {forbidden}")
            applicable = False
        else:
            record("patch_scope", "pass", f"Clean patch within allowed paths: {sorted(touched)}")
            applicable = True
    except (OSError, ValueError) as exc:
        record("patch_scope", "fail", str(exc))
        return {"done": False, "checks": checks}

    added_cpp = _extract_added_cpp(patch)
    gate_status, gate_detail = check_default_off_gate(added_cpp, env_gate)
    record("env_gate_default_off", gate_status, gate_detail)

    marker_status, marker_detail = check_markers_and_gate_guard(added_cpp, extra_markers)
    record("activation_markers", marker_status, marker_detail)

    (rank_status, rank_detail), (arb_status, arb_detail) = check_ranking_and_arbitration_hooks(added_cpp)
    record("n_ranking_validation", rank_status, rank_detail)
    record("slot_arbitration_and_lease_guard", arb_status, arb_detail)

    if ranking_path:
        try:
            ranking_doc = json.loads(Path(str(ranking_path)).expanduser().read_text(encoding="utf-8"))
            r_out = validate_and_plan_ranking(ranking_doc)
            record(
                "ranking_fixture",
                "pass" if r_out["done"] else "fail",
                json.dumps(r_out["plan"]) if r_out["done"] else "; ".join(
                    c["detail"] for c in r_out["checks"] if c["status"] == "fail"
                ),
            )
        except (OSError, ValueError) as exc:
            record("ranking_fixture", "fail", f"Failed to load ranking_path: {exc}")

    if applicable:
        syn_status, syn_stage, syn_detail = _materialize_and_check_syntax(
            checkout, patch, touched, from_worktree=not bool(diff_path),
        )
        record("new_files_syntax", syn_status, syn_detail, stage=syn_stage)
    else:
        record("new_files_syntax", "skipped", "Skipped because patch_scope failed")

    done = all(c["status"] != "fail" for c in checks)
    return {"done": done, "checks": checks}



DOMAIN_HOOK_PATTERNS = (
    'llama_moe_cache',
    'copy_experts',
    'moe_cache_size',
    'llama_context',
    'sched_copy_experts',
    'build_moe_ffn',
    'ggml_mul_mat_id',
    'n_expert',
    'LLAMA_EXPERT_PRELOAD',
    'warming_headroom',
)


def _dispatch_actor_capability(packet):
    capability = packet.get("capability") if isinstance(packet, dict) else None
    if capability not in ("locate_hooks", "local_patch_check"):
        return None
    repo_root = Path(__file__).resolve().parents[3]
    if (repo_root / "jiuwenswarm").is_dir() and str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    from jiuwenswarm.factory.cc_mimo_tools import dispatch_actor_tool

    return dispatch_actor_tool(
        capability,
        packet.get("inputs"),
        domain_patterns=DOMAIN_HOOK_PATTERNS,
    )


def main() -> None:
    packet = json.load(sys.stdin)
    actor_reply = _dispatch_actor_capability(packet)
    if actor_reply is not None:
        print(json.dumps(actor_reply))
        return
    capability = packet.get("capability")
    inputs = packet.get("inputs") or {}
    if capability == "verify":
        outputs = verify(inputs)
    elif capability == "check_ranking":
        kwargs: dict[str, Any] = {}
        for k in ("layers", "experts_per_layer", "cache_slots", "max_preload_share"):
            if inputs.get(k) is not None:
                kwargs[k] = inputs[k]
        outputs = validate_and_plan_ranking(inputs.get("ranking"), **kwargs)
    else:
        print(
            json.dumps({
                "outcome": "error",
                "error": {
                    "code": "INVALID_INPUT",
                    "message": f"Unsupported capability {capability!r}; expected 'verify' or 'check_ranking'",
                },
            })
        )
        return
    print(json.dumps({"outcome": "ok", "outputs": outputs}))


if __name__ == "__main__":
    main()
