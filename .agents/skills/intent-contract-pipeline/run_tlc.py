#!/usr/bin/env python3
"""Headless TLC runner for `.agents/skills/intent-contract-pipeline/model/IntentPipeline.tla`.

Uses repository-standard `FACTORY_JAVA` / `java` and `FACTORY_TLA2TOOLS` /
`third_party/tlaplus/tla2tools.jar` inside an isolated temporary `-metadir`.
"""
from __future__ import annotations

import argparse
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile

SKILL_DIR = pathlib.Path(__file__).resolve().parent
MODEL_DIR = SKILL_DIR / "model"
REPO_ROOT = SKILL_DIR.parents[2]


def _resolve_tools(jar_arg: str | None, java_arg: str | None) -> tuple[str, pathlib.Path]:
    java_bin = java_arg or os.environ.get("FACTORY_JAVA") or shutil.which("java")
    if not java_bin:
        raise FileNotFoundError("Java 11+ binary not found; pass --java or set FACTORY_JAVA")
    jar_raw = jar_arg or os.environ.get("FACTORY_TLA2TOOLS") or str(REPO_ROOT / "third_party" / "tlaplus" / "tla2tools.jar")
    jar_path = pathlib.Path(jar_raw).expanduser().resolve()
    if not jar_path.is_file():
        raise FileNotFoundError(f"tla2tools.jar not found at {jar_path}; pass --jar or set FACTORY_TLA2TOOLS")
    return java_bin, jar_path


def _parse_cfg(cfg_text: str) -> tuple[list[str], list[str]]:
    base_lines: list[str] = []
    invariants: list[str] = []
    for raw in cfg_text.splitlines():
        line = raw.strip()
        m = re.match(r"^INVARIANT\s+(\S+)$", line)
        if m:
            invariants.append(m.group(1))
        else:
            base_lines.append(raw)
    return base_lines, invariants


def _run_tlc(java_bin: str, jar_path: pathlib.Path, spec: pathlib.Path, cfg: pathlib.Path) -> tuple[int, str]:
    with tempfile.TemporaryDirectory(prefix="intent-pipeline-tlc-") as tmpdir:
        proc = subprocess.run(
            [
                java_bin,
                "-XX:TieredStopAtLevel=1",
                f"-DTLA-Library={spec.parent}",
                "-cp",
                str(jar_path),
                "tlc2.TLC",
                "-noGenerateSpecTE",
                "-workers",
                "1",
                "-fp",
                "0",
                "-lncheck",
                "final",
                "-metadir",
                tmpdir,
                "-config",
                str(cfg),
                str(spec),
            ],
            cwd=tmpdir,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Run TLC on IntentPipeline.tla")
    ap.add_argument("--spec", default=str(MODEL_DIR / "IntentPipeline.tla"))
    ap.add_argument("--config", default=str(MODEL_DIR / "IntentPipeline.cfg"))
    ap.add_argument("--jar", default=None, help="Path to tla2tools.jar (default: FACTORY_TLA2TOOLS or third_party/tlaplus/tla2tools.jar)")
    ap.add_argument("--java", default=None, help="Path to java binary (default: FACTORY_JAVA or PATH)")
    ap.add_argument("--all", action="store_true", help="Check every invariant individually so one violation does not mask others")
    ap.add_argument("--invariant", default=None, help="Check only this named invariant")
    args = ap.parse_args(argv)

    try:
        java_bin, jar_path = _resolve_tools(args.jar, args.java)
    except FileNotFoundError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 2

    spec = pathlib.Path(args.spec).resolve()
    cfg = pathlib.Path(args.config).resolve()
    base_lines, invariants = _parse_cfg(cfg.read_text(encoding="utf-8"))

    if args.invariant:
        targets = [args.invariant]
    elif args.all:
        targets = invariants
    else:
        rc, out = _run_tlc(java_bin, jar_path, spec, cfg)
        print(out.rstrip())
        return rc

    any_failed = False
    with tempfile.TemporaryDirectory(prefix="intent-pipeline-cfg-") as cfgdir:
        for inv in targets:
            sub_cfg = pathlib.Path(cfgdir) / f"{inv}.cfg"
            sub_cfg.write_text("\n".join([*base_lines, f"INVARIANT {inv}"]) + "\n", encoding="utf-8", newline="\n")
            rc, out = _run_tlc(java_bin, jar_path, spec, sub_cfg)
            m_states = re.search(r"(\d+) states generated, (\d+) distinct states found", out)
            states_info = f" ({m_states.group(2)} distinct states)" if m_states else ""
            if rc == 0:
                print(f"[PASS] {inv}{states_info}")
            else:
                any_failed = True
                print(f"[VIOLATED] {inv}{states_info}")
                trace_lines = [ln for ln in out.splitlines() if ln.startswith(("Error:", "State ", "/\\"))]
                for ln in trace_lines:
                    print(f"  {ln}")
    return 1 if any_failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
