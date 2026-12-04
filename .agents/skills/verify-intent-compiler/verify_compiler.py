#!/usr/bin/env python3
"""Drive the Intent Compiler, Ontology upgrades, pinned O1 inventory, and Planner handoff
the way a user does and keep the proof.

    python -B .agents/skills/verify-intent-compiler/verify_compiler.py doctor
    python -B .agents/skills/verify-intent-compiler/verify_compiler.py features
    python -B .agents/skills/verify-intent-compiler/verify_compiler.py drive FEATURE [FEATURE ...]
    python -B .agents/skills/verify-intent-compiler/verify_compiler.py drive all [--profile auto|runtime|full]
    python -B .agents/skills/verify-intent-compiler/verify_compiler.py cleanup

Run from the repository root (or anywhere — paths resolve relative to this script).
`doctor` is read-only. `drive` executes real CLI commands via subprocess in disposable
scratch directories, records stdout/stderr/exit codes/artifacts under
`.claude/verify-evidence/verify-intent-compiler/<timestamp>-<feature>/`, and reports
open items honestly. `cleanup` deletes ONLY tracked scratch directories and the lock
file, never evidence folders.

Exit codes:
  0  all expectations held (or doctor WORTH DRIVING / cleanup ok)
  1  at least one expectation failed
  2  doctor refused (NOT WORTH DRIVING) or invalid CLI arguments
"""
from __future__ import annotations

import argparse
import ast
import datetime
import hashlib
import json
import os
import pathlib
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile

import yaml

HERE = pathlib.Path(__file__).resolve().parent
REPO = HERE.parents[2]  # d:\huawei\system ontology
ONTO = REPO / "system-ontology"
COMPILER = ONTO / "compiler"
EXAMPLE_DIR = COMPILER / "examples" / "muse-nvfp4-preload"
DEMO_DIR = COMPILER / "examples" / "muse-nvfp4-task-input-demo"
EVIDENCE = REPO / ".claude" / "verify-evidence" / "verify-intent-compiler"
LOCK = EVIDENCE / "RUNNING.lock"
SCRATCH = EVIDENCE / "scratch.txt"
TARGET = "spec/muse-spark-open-on-dgx-spark/target"
FROZEN_DRAFT_09_SHA = "a65acca0ad5f54476bb1953fd7d79ac45059779d1a13365b4c068d5f7e6ce4fb"
ANSI = re.compile(r"\x1b\[[0-9;]*m")
HOST_PATH_RE = re.compile(
    r"(?:(?:~|/home|/mnt|/usr|/tmp)[/\\]|(?<![A-Za-z0-9_])[A-Za-z]:[/\\])[\w.-]+"
)


def find_host_paths(text: str) -> list[str]:
    return HOST_PATH_RE.findall(text)


def sha256_bytes(path: pathlib.Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def sha256_text_lf(path: pathlib.Path) -> str:
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def recorded_draft_sha(onto: pathlib.Path) -> str | None:
    crit = onto / "validation" / "criteria.yaml"
    if not crit.exists():
        return None
    m = re.search(
        r"node-types\.draft\.yaml, draft [\d.]+, sha256 ([0-9a-f]{64})",
        crit.read_text(encoding="utf-8"),
    )
    return m.group(1) if m else None


def recorded_open_result(onto: pathlib.Path, step: str) -> str | None:
    of = onto / "validation" / "open-findings.yaml"
    if not of.exists():
        return None
    data = yaml.safe_load(of.read_text(encoding="utf-8")) or {}
    return (data.get(step) or {}).get("result")


def fmt_cmd(argv: list[str]) -> str:
    parts = []
    for a in argv:
        if a == sys.executable:
            parts.append("python")
        elif any(c in a for c in (" ", "\t", '"', "'")):
            parts.append(f'"{a}"')
        else:
            parts.append(a)
    return " ".join(parts)


def run_argv(argv: list[str], cwd: pathlib.Path, timeout: int = 600) -> tuple[int, str, str, float]:
    """Run a real subprocess command, returning (exit_code, stdout, stderr, seconds)."""
    env = {
        **os.environ,
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUTF8": "1",
    }
    started = datetime.datetime.now()
    proc = subprocess.run(
        argv,
        cwd=str(cwd),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
    )
    secs = (datetime.datetime.now() - started).total_seconds()
    out = ANSI.sub("", proc.stdout.decode("utf-8", "replace").replace("\r\n", "\n"))
    err = ANSI.sub("", proc.stderr.decode("utf-8", "replace").replace("\r\n", "\n"))
    return proc.returncode, out, err, secs


def make_scratch(label: str) -> pathlib.Path:
    """Create a disposable scratch directory and track it for `cleanup`."""
    d = pathlib.Path(tempfile.mkdtemp(prefix=f"verify-ic-{label}-"))
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    with SCRATCH.open("a", encoding="utf-8") as f:
        f.write(str(d) + "\n")
    return d


def remove_scratch(path: pathlib.Path):
    path = path.resolve()
    if path.parent != pathlib.Path(tempfile.gettempdir()).resolve() or not path.name.startswith("verify-ic-"):
        raise ValueError(f"unexpected scratch directory: {path}")

    def retry_readonly(unlink, filename, exc_info):
        if os.name != "nt" or unlink not in (os.unlink, os.remove) or not isinstance(exc_info[1], PermissionError):
            raise exc_info[1]
        os.chmod(filename, stat.S_IWRITE)
        unlink(filename)

    shutil.rmtree(path, onerror=retry_readonly)


class Proof:
    """Expectations and honest open items for one feature drive."""

    def __init__(self) -> None:
        self.items: list[dict] = []
        self.open_items: list[dict] = []

    def expect(self, what: str, ok: bool, seen: object = "") -> bool:
        entry = {"expectation": what, "held": bool(ok), "seen": str(seen)[:400]}
        self.items.append(entry)
        tag = "ok  " if ok else "FAIL"
        tail = f"\n          seen: {str(seen)[:300]}" if (not ok and seen) else ""
        print(f"  {tag}  {what}{tail}")
        return bool(ok)

    def note_open(self, item_id: str, status: str, detail: str, owner: str = "") -> None:
        self.open_items.append({
            "id": item_id,
            "status": status,
            "detail": detail,
            **({"owner": owner} if owner else {}),
        })

    @property
    def held(self) -> bool:
        return all(i["held"] for i in self.items)


def write_text_pdf(path: pathlib.Path, pages: list[list[str]]) -> None:
    def esc(line: str) -> str:
        return line.replace("\\", r"\\").replace("(", r"\(").replace(")", r"\)")

    kids = " ".join(f"{4 + 2 * i} 0 R" for i in range(len(pages)))
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        f"<< /Type /Pages /Kids [{kids}] /Count {len(pages)} >>".encode(),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    for i, lines in enumerate(pages):
        stream = ("BT /F1 8 Tf 30 810 Td 10 TL\n" + "\n".join(f"({esc(ln)}) Tj T*" for ln in lines) + "\nET").encode("latin-1")
        objs.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Resources << /Font << /F1 3 0 R >> >> /Contents {5 + 2 * i} 0 R >>".encode()
        )
        objs.append(f"<< /Length {len(stream)} >>\nstream\n".encode() + stream + b"\nendstream")
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for num, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{num} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{off:010d} 00000 n \n".encode() for off in offsets)
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    path.write_bytes(bytes(out))


def long_spec_markdown() -> str:
    filler = "The preload controller records every admission decision so operators can audit cache behaviour after a run. " * 20
    parts = [
        "# Long Preload Policy Specification\n\nSynthetic specification that exists only to exercise chunked grounding.\n"
        "Every request keeps at most 16,000 tokens of prompt.\n"
    ]
    for k in range(1, 9):
        parts.append(
            f"## {k}. Policy area {k}\n\n{filler}\n\n"
            f"Rule {k}: startup preloading MUST fill <= 75% of the cache budget in area {k}; the feature is default off.\n\n{filler}\n"
        )
    return "\n".join(parts)


def long_paper_pages() -> list[list[str]]:
    filler = "Routing statistics were gathered across warm and cold starts to compare expert cache residency."
    pages = []
    for k in range(1, 7):
        lines = [filler] * 40
        lines.insert(20, f"Method claim {k}: peak memory stays at most 110 GB and decode holds >= 12.5 tok/s in run {k}.")
        pages.append(lines)
    pages.append([filler] * 5 + ["References"] + [f"[{n}] A. Author. Synthetic reference entry number {n}. 2026." for n in range(1, 31)])
    pages.append([f"[{n}] B. Author. Synthetic reference entry number {n}. 2026." for n in range(31, 71)])
    return pages


def tail_probe_papers() -> dict[str, str]:
    body = "The evaluation compares warm and cold starts across repeated runs of the same workload.\n" * 45
    return {
        "doc-tail-numbered": body + "5. Acknowledgments\nWe thank the lab.\n6. Limitations\nThe method must not run beyond 4 GB.\n",
        "doc-tail-lettered": body + "References\n[1] A. Author. Some title. 2026.\nA. Hyperparameters\nEach step takes at most 5 ms.\n",
        "doc-tail-reflist": body + "References\n1. Smith, J. A study of caches. 2024.\n2. Doe, A. and Roe, B. Another study. 2025.\n",
    }


def last_nonempty(text: str) -> str:
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return lines[-1] if lines else ""


def last_line_starting(text: str, prefix: str) -> str:
    return next((ln.strip() for ln in reversed(text.splitlines()) if ln.strip().startswith(prefix)), "")


# ---------------------------------------------------------------------------- features
def feat_compiler_pipeline(out: pathlib.Path, log, proof: Proof) -> dict:
    for name in ("check_core", "sheet_core"):
        source = (COMPILER / "scripts" / f"{name}.py").read_text(encoding="utf-8")
        imports = set()
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Import):
                imports.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                imports.update(f"{node.module or ''}.{alias.name}" for alias in node.names)
        if name == "check_core":
            forbidden = {item for item in imports if {"ground_core", "assemble_core"}.intersection(item.split("."))}
        else:
            forbidden = {item for item in imports if item.split(".")[0] not in sys.stdlib_module_names | {"yaml"}}
        proof.expect(f"{name} AST import isolation", not forbidden, f"imports={sorted(imports)}, forbidden={sorted(forbidden)}")
    duplicate_workspace = make_scratch("duplicate-key")
    shutil.copytree(ONTO / "ontology", duplicate_workspace / "ontology")
    (duplicate_workspace / "duplicate.yaml").write_text("a: 1\na: 2\n", encoding="utf-8")
    code, stdout, _, _ = log(
        [sys.executable, "-B", str(ONTO / "tools/so_check.py"), "--root", str(duplicate_workspace), "validate"],
        REPO,
    )
    proof.expect("duplicate description keys produce a blocking schema error with a source location",
                 code == 1 and "[schema] duplicate.yaml" in stdout
                 and "line 2, column 1: the key 'a' is written twice" in stdout, stdout)

    # 1. intent_compile.py doctor
    code, stdout, stderr, _ = log(
        [sys.executable, "-B", str(COMPILER / "intent_compile.py"), "doctor"],
        REPO,
    )
    proof.expect(
        "intent_compile.py doctor exits 0 and ends with READY",
        code == 0 and last_nonempty(stdout) == "READY",
        f"exit={code}, last={last_nonempty(stdout)!r}",
    )

    # 2. intent_compile.py ground
    tmp_ground = make_scratch("ground")
    smoke_text = (
        "Add optional startup preloading of top-frequency MoE experts from an offline "
        "ranking table into the GPU expert cache for Muse Spark Open NVFP4 on DGX Spark."
    )
    code, stdout, stderr, _ = log(
        [
            sys.executable,
            "-B",
            str(COMPILER / "intent_compile.py"),
            "ground",
            "--text",
            smoke_text,
            "--id",
            "smoke-verify",
            "--out-dir",
            str(tmp_ground),
        ],
        REPO,
    )
    ground_yaml = tmp_ground / "ground.yaml"
    req_json = tmp_ground / "request.json"
    g_doc = yaml.safe_load(ground_yaml.read_text(encoding="utf-8")) if ground_yaml.exists() else {}
    inv_match = (((g_doc or {}).get("subject") or {}).get("engine") or {}).get("inventory_matches_pinned")
    proof.expect(
        "intent_compile.py ground exits 0 and writes ground.yaml and request.json",
        code == 0 and ground_yaml.exists() and req_json.exists(),
        f"exit={code}, ground={ground_yaml.exists()}, req={req_json.exists()}",
    )
    proof.expect(
        "ground.yaml reports inventory_matches_pinned: true",
        inv_match is True,
        f"inventory_matches_pinned={inv_match!r}",
    )
    if ground_yaml.exists():
        shutil.copy2(ground_yaml, out / "smoke-ground.yaml")
        shutil.copy2(req_json, out / "smoke-request.json")

    # 3. intent_compile.py type
    code, stdout, stderr, _ = log(
        [sys.executable, "-B", str(COMPILER / "intent_compile.py"), "type", "residency-policy", "expert-cache"],
        REPO,
    )
    t_doc = yaml.safe_load(stdout) if code == 0 and stdout.strip() else {}
    t_ids = sorted(t.get("id", "") for t in (t_doc or {}).get("types", []))
    proof.expect(
        "intent_compile.py type residency-policy expert-cache exits 0 and prints both node types with missing: []",
        code == 0 and t_ids == ["expert-cache", "residency-policy"] and (t_doc or {}).get("missing") == [],
        f"exit={code}, types={t_ids}, missing={(t_doc or {}).get('missing')}",
    )

    # 4. Re-verify muse-nvfp4-preload in a disposable copy
    tmp_copy = make_scratch("muse-verify")
    for fname in ("request.json", "decision.yaml", "meta.json"):
        src = EXAMPLE_DIR / fname
        if src.exists():
            shutil.copy2(src, tmp_copy / fname)
    code, stdout, stderr, _ = log(
        [sys.executable, "-B", str(COMPILER / "intent_compile.py"), "verify", "--work-dir", str(tmp_copy)],
        REPO,
    )
    c_out = tmp_copy / "contract.yaml"
    s_out = tmp_copy / "sheet.txt"
    k_out = tmp_copy / "check.txt"
    proof.expect(
        "verify on disposable muse-nvfp4-preload copy exits 0 with 0 findings and CONTRACT READY",
        code == 0 and "0 findings" in stdout and "CONTRACT READY" in stdout and c_out.exists() and s_out.exists(),
        f"exit={code}, tail={last_nonempty(stdout)!r}",
    )
    contract_matches = c_out.exists() and sha256_text_lf(c_out) == sha256_text_lf(EXAMPLE_DIR / "contract.yaml")
    sheet_matches = s_out.exists() and sha256_text_lf(s_out) == sha256_text_lf(EXAMPLE_DIR / "sheet.txt")
    proof.expect(
        "freshly assembled contract.yaml and sheet.txt match committed muse-nvfp4-preload outputs",
        contract_matches and sheet_matches,
        f"contract_matches={contract_matches}, sheet_matches={sheet_matches}",
    )
    if c_out.exists():
        shutil.copy2(c_out, out / "verified-contract.yaml")
    if k_out.exists():
        shutil.copy2(k_out, out / "verified-check.txt")
    if s_out.exists():
        shutil.copy2(s_out, out / "verified-sheet.txt")

    # 5. Negative fault proof: tamper with disposable contract.yaml and run check_core.py directly
    tmp_tamper = make_scratch("tamper")
    shutil.copy2(tmp_copy / "request.json", tmp_tamper / "request.json")
    tampered = yaml.safe_load(c_out.read_text(encoding="utf-8"))
    # Drop subject.model.profile so check_core.py must report [SOURCE] or [SHAPE]
    tampered["subject"]["model"].pop("profile", None)
    tampered_contract = tmp_tamper / "contract.yaml"
    tampered_contract.write_text(
        yaml.safe_dump(tampered, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
        newline="\n",
    )
    code, stdout, stderr, _ = log(
        [
            sys.executable,
            "-B",
            str(COMPILER / "scripts" / "check_core.py"),
            "--request",
            str(tmp_tamper / "request.json"),
            "--contract",
            str(tampered_contract),
            "--ontology",
            str(ONTO),
            "--out-check",
            str(tmp_tamper / "check.txt"),
        ],
        REPO,
    )
    has_source_or_shape = ("[SOURCE]" in stdout) or ("[SHAPE]" in stdout)
    proof.expect(
        "negative fault proof: tampering contract.yaml (dropping subject.model.profile) makes check_core.py fail with [SOURCE] or [SHAPE]",
        code != 0 and has_source_or_shape,
        f"exit={code}, first_line={(stdout.splitlines() or [''])[0]!r}",
    )

    check_summary = last_nonempty(k_out.read_text(encoding="utf-8")) if k_out.exists() else ""
    return {
        "smoke_ground_inventory_matches_pinned": inv_match,
        "inspected_types": t_ids,
        "verify_check_summary": check_summary,
        "contract_matches_committed": contract_matches,
        "sheet_matches_committed": sheet_matches,
        "negative_fault_exit_code": code,
        "negative_fault_finding": (stdout.splitlines() or [""])[0],
    }


def feat_ontology_upgrades(out: pathlib.Path, log, proof: Proof) -> dict:
    # 1. tools/so_docs.py
    code, stdout, stderr, _ = log([sys.executable, "-B", "tools/so_docs.py"], ONTO)
    proof.expect(
        "tools/so_docs.py exits 0 and reports all checks pass",
        code == 0 and "all checks pass" in stdout,
        f"exit={code}, last={last_nonempty(stdout)!r}",
    )

    # 2. tools/so_check.py validate
    code, stdout, stderr, _ = log([sys.executable, "-B", "tools/so_check.py", "validate"], ONTO)
    val_lines = [ln for ln in stdout.splitlines() if ln.strip()]
    proof.expect(
        "tools/so_check.py validate exits 0 and every description passes",
        code == 0 and bool(val_lines) and all(ln.lstrip().startswith("pass") for ln in val_lines),
        f"exit={code}, count={len(val_lines)}",
    )

    # 3. tools/so_check.py check spec/muse-spark-open-on-dgx-spark/target
    code, stdout, stderr, _ = log([sys.executable, "-B", "tools/so_check.py", "check", TARGET], ONTO)
    concl = last_line_starting(stdout, "Conclusion:")
    recorded = recorded_open_result(ONTO, "target-muse")
    risk_lines = re.findall(r"^\s*\d+\.\s+\[risk\]\s+(.+)$", stdout, re.M)
    proof.expect(
        "target check exits 1 and matches validation/open-findings.yaml (blocking 7, non-blocking 8)",
        code == 1 and concl == recorded and "blocking 7, non-blocking 8" in concl,
        f"exit={code}, concl={concl!r}, recorded={recorded!r}",
    )
    proof.expect(
        "all 5 [risk] target defects are visible in so_check target output",
        len(risk_lines) == 5,
        f"risk_count={len(risk_lines)}, items={risk_lines}",
    )
    proof.note_open(
        "target-muse",
        "open",
        f"{concl} (7 blocking target decisions + 8 non-blocking including 5 [risk] target defects; recorded in validation/open-findings.yaml)",
        owner="the project and the bench owner",
    )

    # 4. ontology/quantities.yaml + tools/spark_kit/measure.py --help
    q_doc = yaml.safe_load((ONTO / "ontology" / "quantities.yaml").read_text(encoding="utf-8"))
    qs = (q_doc or {}).get("quantities") or {}
    expected_qs = ("memory_budget", "peak_memory", "ttft", "decode_rate", "quality_score", "context_length")
    better_map = {k: (qs.get(k) or {}).get("better") for k in expected_qs}
    mb_measured_by = (qs.get("memory_budget") or {}).get("measured_by_quantity")
    proof.expect(
        "ontology/quantities.yaml defines `better` on all 6 quantities and `measured_by_quantity: peak_memory` on memory_budget",
        len(qs) == 6 and all(better_map.get(k) in ("lower", "higher") for k in expected_qs) and mb_measured_by == "peak_memory",
        f"better={better_map}, memory_budget.measured_by_quantity={mb_measured_by!r}",
    )
    code, stdout, stderr, _ = log([sys.executable, "-B", "tools/spark_kit/measure.py", "--help"], ONTO)
    flags_present = all(flag in stdout for flag in ("--model-id", "--arm-id", "--resolved-settings"))
    proof.expect(
        "tools/spark_kit/measure.py --help exits 0 and exposes --model-id, --arm-id, --resolved-settings",
        code == 0 and flags_present,
        f"exit={code}, flags_present={flags_present}",
    )

    # 5. tools/so_selftest.py (negative fault proof)
    code, stdout, stderr, _ = log([sys.executable, "-B", "tools/so_selftest.py"], ONTO)
    m_st = re.search(r"(\d+) faults planted, (\d+) known limits shown; (\d+) did not behave as written", stdout)
    proof.expect(
        "tools/so_selftest.py exits 0 with 38 faults planted and 0 did not behave as written",
        code == 0 and bool(m_st) and int(m_st.group(1)) == 38 and int(m_st.group(3)) == 0,
        m_st.group(0) if m_st else f"exit={code}, tail={last_nonempty(stdout)!r}",
    )

    return {
        "descriptions_validated": len(val_lines),
        "target_conclusion": concl,
        "target_risk_defects_count": len(risk_lines),
        "target_risk_defects": risk_lines,
        "quantities_better": better_map,
        "memory_budget_measured_by_quantity": mb_measured_by,
        "selftest_summary": m_st.group(0) if m_st else "",
    }


def feat_pinned_engine_o1(out: pathlib.Path, log, proof: Proof) -> dict:
    # 1. Inspect validation/engines/llama-cpp-9048bad8.yaml, check-llama-cpp-9048bad8.yaml, held-out/llama-cpp.yaml
    inv_p = ONTO / "validation" / "engines" / "llama-cpp-9048bad8.yaml"
    chk_p = ONTO / "validation" / "engines" / "check-llama-cpp-9048bad8.yaml"
    held_p = ONTO / "validation" / "held-out" / "llama-cpp.yaml"
    nt_p = ONTO / "ontology" / "node-types.draft.yaml"

    inv_doc = yaml.safe_load(inv_p.read_text(encoding="utf-8")) if inv_p.exists() else {}
    chk_doc = yaml.safe_load(chk_p.read_text(encoding="utf-8")) if chk_p.exists() else {}
    held_doc = yaml.safe_load(held_p.read_text(encoding="utf-8")) if held_p.exists() else {}
    nt_doc = yaml.safe_load(nt_p.read_text(encoding="utf-8")) if nt_p.exists() else {}

    known_types = {t["id"] for t in (nt_doc or {}).get("types", [])}
    parts = (inv_doc or {}).get("parts") or []
    part_ids = [p["id"] for p in parts]
    assignment = (chk_doc or {}).get("assignment") or {}
    also = (chk_doc or {}).get("also") or {}
    unmapped = [pid for pid in part_ids if pid not in assignment]
    bad_types = [
        (pid, tid)
        for pid, tid in assignment.items()
        if tid != "none" and tid not in known_types
    ] + [
        (pid, tid)
        for pid, tids in also.items()
        for tid in (tids or [])
        if tid not in known_types
    ]
    inv_rev = str((inv_doc or {}).get("revision", ""))
    held_rev = str((held_doc or {}).get("revision", ""))

    proof.expect(
        "validation/engines/llama-cpp-9048bad8.yaml and check-llama-cpp-9048bad8.yaml exist with 47 parts all mapped to draft-0.9 types or none",
        inv_p.exists()
        and chk_p.exists()
        and inv_rev.startswith("9048bad8")
        and len(parts) == 47
        and not unmapped
        and not bad_types,
        f"parts={len(parts)}, rev={inv_rev[:16]!r}, unmapped={unmapped}, bad_types={bad_types}",
    )
    proof.expect(
        "validation/held-out/llama-cpp.yaml remains untouched at revision 92192d3",
        held_p.exists() and held_rev.startswith("92192d3"),
        f"held_out_revision={held_rev[:40]!r}",
    )

    # 2. Fresh-revision proof (--revision 9048bad8)
    tmp_fresh = make_scratch("fresh-o1")
    code, stdout, stderr, _ = log(
        [
            sys.executable,
            "-B",
            str(COMPILER / "intent_compile.py"),
            "ground",
            "--text",
            "Add optional startup preloading of top-frequency MoE experts into GPU expert cache.",
            "--id",
            "fresh-o1",
            "--revision",
            "9048bad8",
            "--out-dir",
            str(tmp_fresh),
        ],
        REPO,
    )
    f_doc = yaml.safe_load((tmp_fresh / "ground.yaml").read_text(encoding="utf-8")) if (tmp_fresh / "ground.yaml").exists() else {}
    f_eng = ((f_doc or {}).get("subject") or {}).get("engine") or {}
    menu = {m["id"]: m for m in (f_doc or {}).get("node_types_menu", [])}
    rp_in_engine = (menu.get("residency-policy") or {}).get("in_engine")
    proof.expect(
        "fresh revision 9048bad8 grounds with inventory_matches_pinned: true, canonical_stale_need_id: null, and residency-policy -> [moe-expert-cache]",
        code == 0
        and f_eng.get("inventory_matches_pinned") is True
        and f_eng.get("canonical_stale_need_id") is None
        and rp_in_engine == ["moe-expert-cache"],
        f"exit={code}, match={f_eng.get('inventory_matches_pinned')}, stale={f_eng.get('canonical_stale_need_id')}, in_engine={rp_in_engine}",
    )
    if (tmp_fresh / "ground.yaml").exists():
        shutil.copy2(tmp_fresh / "ground.yaml", out / "fresh-ground.yaml")

    # 3. Stale-revision negative proof (--revision 0000000000000000000000000000000000000000)
    tmp_stale = make_scratch("stale-o1")
    stale_rev = "0000000000000000000000000000000000000000"
    code, stdout, stderr, _ = log(
        [
            sys.executable,
            "-B",
            str(COMPILER / "intent_compile.py"),
            "ground",
            "--input",
            str(EXAMPLE_DIR / "request.json"),
            "--id",
            "muse-nvfp4-preload",
            "--revision",
            stale_rev,
            "--out-dir",
            str(tmp_stale),
        ],
        REPO,
    )
    s_doc = yaml.safe_load((tmp_stale / "ground.yaml").read_text(encoding="utf-8")) if (tmp_stale / "ground.yaml").exists() else {}
    s_eng = ((s_doc or {}).get("subject") or {}).get("engine") or {}
    proof.expect(
        "stale revision grounds with inventory_matches_pinned: false and canonical_stale_need_id: N-desc",
        code == 0
        and s_eng.get("inventory_matches_pinned") is False
        and s_eng.get("canonical_stale_need_id") == "N-desc",
        f"exit={code}, match={s_eng.get('inventory_matches_pinned')}, stale={s_eng.get('canonical_stale_need_id')}",
    )
    if (tmp_stale / "ground.yaml").exists():
        shutil.copy2(tmp_stale / "ground.yaml", out / "stale-ground.yaml")

    # Copy decision.yaml (which omits N-desc because it was authored for fresh 9048bad8) and run verify -> must fail with [SCOPE_HONESTY]
    shutil.copy2(EXAMPLE_DIR / "decision.yaml", tmp_stale / "decision.yaml")
    code, stdout, stderr, _ = log(
        [sys.executable, "-B", str(COMPILER / "intent_compile.py"), "verify", "--work-dir", str(tmp_stale)],
        REPO,
    )
    scope_honesty_lines = [ln for ln in stdout.splitlines() if "[SCOPE_HONESTY]" in ln]
    proof.expect(
        "stale revision verify with decision omitting N-desc fails (exit 1) with [SCOPE_HONESTY]",
        code == 1 and bool(scope_honesty_lines),
        f"exit={code}, findings={scope_honesty_lines[:2]}",
    )

    return {
        "inventory_revision": inv_rev.split()[0] if inv_rev else "",
        "inventory_parts_count": len(parts),
        "held_out_revision": held_rev.split()[0] if held_rev else "",
        "fresh_residency_policy_in_engine": rp_in_engine,
        "stale_canonical_need_id": s_eng.get("canonical_stale_need_id"),
        "stale_verify_exit_code": code,
        "stale_verify_scope_honesty_findings": scope_honesty_lines,
    }


def feat_planner_handoff(out: pathlib.Path, log, proof: Proof) -> dict:
    # 1. Verify muse-nvfp4-preload in disposable copy and inspect contract handoff fields
    tmp_handoff = make_scratch("handoff")
    for fname in ("request.json", "decision.yaml", "meta.json"):
        src = EXAMPLE_DIR / fname
        if src.exists():
            shutil.copy2(src, tmp_handoff / fname)
    code, stdout, stderr, _ = log(
        [sys.executable, "-B", str(COMPILER / "intent_compile.py"), "verify", "--work-dir", str(tmp_handoff)],
        REPO,
    )
    c_path = tmp_handoff / "contract.yaml"
    s_path = tmp_handoff / "sheet.txt"
    k_path = tmp_handoff / "check.txt"
    c_doc = yaml.safe_load(c_path.read_text(encoding="utf-8")) if c_path.exists() else {}
    parts = ((c_doc or {}).get("scope") or {}).get("parts") or []
    acted = [p["node_type"] for p in parts if p.get("role") == "acted_through"]
    acted_status = ((c_doc or {}).get("scope") or {}).get("acted_through_status", "")
    all_have_in_engine = bool(parts) and all(bool(p.get("in_engine")) for p in parts)
    out_lvl_ob = next(
        (o for o in (c_doc or {}).get("obligations", []) if (o.get("from") or {}).get("origin") == "output_level"),
        {},
    )
    levels = out_lvl_ob.get("levels") or {}
    o1_ob = next((o for o in (c_doc or {}).get("obligations", []) if o.get("id") == "O1"), {})
    o1_judgeable_now = bool(o1_ob) and ("rule" in (o1_ob.get("verdict") or {})) and not o1_ob.get("depends_on")

    proof.expect(
        "muse-nvfp4-preload verifies cleanly (exit 0, 0 findings, judgeable_now 1)",
        code == 0 and "0 findings" in stdout and "judgeable_now 1" in stdout,
        f"exit={code}, summary={last_line_starting(stdout, 'muse-nvfp4-preload:')!r}",
    )
    proof.expect(
        "contract carries fresh 9048bad8 in_engine on all parts, derived acted_through, levels.can_reach, and O1 judgeable_now",
        all_have_in_engine
        and bool(acted)
        and "9048bad8" in str(acted_status)
        and bool(levels.get("can_reach"))
        and "9048bad8" in str(levels.get("status", ""))
        and o1_judgeable_now,
        f"in_engine_all={all_have_in_engine}, acted={acted}, levels={levels}, o1_judgeable_now={o1_judgeable_now}",
    )
    for src, dst in ((c_path, "contract.yaml"), (k_path, "check.txt"), (s_path, "sheet.txt")):
        if src.exists():
            shutil.copy2(src, out / dst)

    # 2. Single-file self-containment proof: copy ONLY contract.yaml to isolated temp dir (NO ontology dir)
    tmp_iso = make_scratch("isolated-sheet")
    iso_contract = tmp_iso / "contract.yaml"
    iso_sheet = tmp_iso / "isolated_sheet.txt"
    shutil.copy2(EXAMPLE_DIR / "contract.yaml", iso_contract)
    # Note: sheet_core.py currently defines render_sheet() without an `if __name__ == '__main__':` CLI block;
    # invoke it in a completely fresh subprocess whose cwd contains ONLY contract.yaml (zero ontology files).
    inline_runner = (
        "import sys; "
        f"sys.path.insert(0, {str(COMPILER / 'scripts')!r}); "
        "import sheet_core; "
        "p, n = sheet_core.render_sheet(sys.argv[1], sys.argv[2]); "
        "print(f'wrote {p} ({n} lines)')"
    )
    code, stdout, stderr, _ = log(
        [sys.executable, "-B", "-c", inline_runner, str(iso_contract), str(iso_sheet)],
        tmp_iso,
    )
    iso_exists = iso_sheet.exists() and iso_sheet.stat().st_size > 0
    iso_identical = iso_exists and sha256_text_lf(iso_sheet) == sha256_text_lf(EXAMPLE_DIR / "sheet.txt")
    proof.expect(
        "single-file self-containment: rendering sheet from ONLY contract.yaml in an isolated dir (no ontology) exits 0 and matches muse-nvfp4-preload/sheet.txt",
        code == 0 and iso_identical,
        f"exit={code}, exists={iso_exists}, identical={iso_identical}, out={last_nonempty(stdout)!r}",
    )
    if iso_sheet.exists():
        shutil.copy2(iso_sheet, out / "isolated-sheet.txt")

    code, stdout, stderr, _ = log(["git", "show", "origin/M2:jiuwenswarm/factory/planner.py"], REPO)
    has_plan_v1 = "factory.plan/1" in stdout
    proof.expect(
        "read-only git show origin/M2:jiuwenswarm/factory/planner.py succeeds and confirms factory.plan/1 seam",
        code == 0 and has_plan_v1,
        f"exit={code}, factory.plan/1={has_plan_v1}",
    )
    schema_path = "origin/M2:jiuwenswarm/factory/schemas/intent-contract-2.schema.json"
    schema_code, schema_text, _, _ = log(["git", "show", schema_path], REPO)
    has_contract_v2 = schema_code == 0
    if has_contract_v2:
        import jsonschema

        schema = json.loads(schema_text)
        validator = jsonschema.validators.validator_for(schema)(schema)
        for name, path in ((EXAMPLE_DIR.name, c_path), (DEMO_DIR.name, DEMO_DIR / "contract.yaml")):
            errors = list(validator.iter_errors(yaml.safe_load(path.read_text(encoding="utf-8"))))
            proof.expect(f"M2 Planner input schema accepts {name}", not errors,
                         [f"{e.json_path}: {e.message}" for e in errors])
    else:
        proof.note_open(
            "origin-M2-planner-adapter",
            "open",
            f"Planner input schema unavailable at {schema_path} (git show exit {schema_code}).",
            owner="planner colleague (origin/M2)",
        )

    return {
        "schema": (c_doc or {}).get("schema"),
        "engine_description_status": (((c_doc or {}).get("subject") or {}).get("engine") or {}).get("description_status"),
        "acted_through_parts": acted,
        "levels_can_reach": levels.get("can_reach"),
        "o1_judgeable_now": o1_judgeable_now,
        "isolated_sheet_identical": iso_identical,
        "origin_M2_has_factory_plan_1": has_plan_v1,
        "origin_M2_has_intent_contract_2": has_contract_v2,
    }


def check_tier0_inline_docs(log, proof: Proof, tmp_demo: pathlib.Path, grd_doc: dict, docs_by_id: dict, ds_by_id: dict) -> dict:
    note_src = (DEMO_DIR / "docs" / "preload-design-note.md").read_text(encoding="utf-8").replace("\r\n", "\n")
    tier0_ok = all(
        docs_by_id.get(i, {}).get("tier") == "inline"
        and docs_by_id[i].get("truncated") is False
        and docs_by_id[i].get("needs_digest") is False
        for i in ("doc-preload-note", "doc-nvfp4-brief")
    )
    lossless_ok = docs_by_id.get("doc-preload-note", {}).get("text") == note_src
    dup_keys = sorted(
        {k for d in [*docs_by_id.values(), *ds_by_id.values()] for k in ("sha256", "size_bytes") if k in d}
    )
    hint_types = [h.get("node_type") for h in grd_doc.get("document_type_hints") or []]
    t0_code, t0_out, _, _ = log(
        [sys.executable, "-B", str(COMPILER / "intent_compile.py"), "read-doc", "--work-dir", str(tmp_demo), "doc-preload-note"],
        REPO,
    )
    proof.expect(
        "Tier 0: both demo docs stay tier inline (truncated false, needs_digest false, text equals source), no sha256/size_bytes repeated in user_resources, document_type_hints present, no top-level needs_digest, no extracted_docs/, and read-doc returns the inline text",
        tier0_ok
        and lossless_ok
        and not dup_keys
        and "expert-cache" in hint_types
        and "needs_digest" not in grd_doc
        and not (tmp_demo / "extracted_docs").exists()
        and t0_code == 0
        and note_src.strip() in t0_out,
        f"tier0={tier0_ok}, lossless={lossless_ok}, dup_keys={dup_keys}, hints={hint_types}, read_doc_exit={t0_code}",
    )
    return {
        "demo_document_tiers": {i: d.get("tier") for i, d in docs_by_id.items()},
        "demo_document_type_hints": hint_types,
    }


def planted_digest(doc_id: str, template: str, chunks: list[dict], line_re: str) -> dict:
    items = []
    for c in chunks:
        m = re.search(line_re, c["text"])
        if m:
            items.append({
                "chunk_id": c["chunk_id"],
                "locator": c["locator"],
                "category": "numeric_bound",
                "statement": f"Planted bound found in {c['chunk_id']}.",
                "verbatim_quote": m.group(0),
            })
    return {
        "schema": "intent.resource-digest/1",
        "doc_id": doc_id,
        "template": template,
        "chunks_covered": [i["chunk_id"] for i in items],
        "items": items,
    }


def check_ingestion_guard(out: pathlib.Path, log, proof: Proof) -> dict:
    tmp = make_scratch("ingestion-guard")
    work = tmp / "work"
    spec_path = tmp / "long-spec.md"
    wrapped_tail = "\nCost is normalised embedding-\ninput work per revision, and gener-\nation stays unchanged.\n"
    spec_path.write_text(long_spec_markdown() + wrapped_tail, encoding="utf-8", newline="\n")
    icli = [sys.executable, "-B", str(COMPILER / "intent_compile.py")]
    ground_cmd = [*icli, "ground", "--task-dir", str(DEMO_DIR), "--doc", f"doc-long-spec:design_spec={spec_path}", "--out-dir", str(work)]
    verify_cmd = [*icli, "verify", "--work-dir", str(work)]
    read_cmd = [*icli, "read-doc", "--work-dir", str(work), "doc-long-spec"]
    docs_dir = work / "extracted_docs"

    def chunk_ids() -> list[str]:
        return [c["chunk_id"] for c in json.loads((docs_dir / "doc-long-spec.chunks.json").read_text(encoding="utf-8"))["chunks"]]

    def state(kind: str) -> dict:
        path = docs_dir / f"doc-long-spec.{kind}.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}

    log(ground_cmd, REPO)
    shutil.copy2(DEMO_DIR / "decision.yaml", work / "decision.yaml")
    early_code, early_out, _, _ = log(verify_cmd, REPO)
    early_contract = (work / "contract.yaml").exists()
    bypass_code, bypass_out, _, _ = log([*verify_cmd, "--allow-undigested-docs"], REPO)
    (work / "contract.yaml").unlink(missing_ok=True)
    proof.expect(
        "premature verify on a Tier-1 work-dir exits 1 with [INGESTION_GUARD] and writes no contract.yaml; --allow-undigested-docs bypasses it with a loud warning (exit 0, CONTRACT READY)",
        early_code == 1
        and '[INGESTION_GUARD] Tier-1 chunked document "doc-long-spec"' in early_out
        and not early_contract
        and bypass_code == 0
        and "[WARN] [INGESTION_GUARD] bypassed via --allow-undigested-docs" in bypass_out
        and "CONTRACT READY" in bypass_out,
        f"premature=({early_code}, {last_nonempty(early_out)[:120]}), bypass=({bypass_code}, {last_nonempty(bypass_out)[:60]})",
    )

    chunks = json.loads((docs_dir / "doc-long-spec.chunks.json").read_text(encoding="utf-8"))["chunks"]
    digest = planted_digest("doc-long-spec", "spec_constraints", chunks, r"Rule \d+: [^\n]+")
    dropped = digest["items"].pop()["chunk_id"]
    digest["chunks_covered"].remove(dropped)
    digest_path = tmp / "digest-omitted.yaml"
    digest_path.write_text(yaml.safe_dump(digest, sort_keys=False), encoding="utf-8", newline="\n")
    cd_code, cd_out, _, _ = log([*icli, "check-digest", "--work-dir", str(work), "--digest", str(digest_path)], REPO)
    receipt = state("receipt")
    receipt_text = (docs_dir / "doc-long-spec.receipt.json").read_text(encoding="utf-8") if receipt else ""
    ok_code, ok_out, _, _ = log(verify_cmd, REPO)
    strict_code, strict_out, _, _ = log([*verify_cmd, "--strict-docs"], REPO)
    log([*read_cmd, "--chunk", dropped], REPO)
    strict2_code, strict2_out, _, _ = log([*verify_cmd, "--strict-docs"], REPO)
    proof.expect(
        "a passing check-digest writes a host-path-free receipt (chunks_sha256, covered and uncovered hard-signal chunks, digest hashes) that unlocks verify with an unread-chunk warning; --strict-docs exits 1 until read-doc --chunk reads the uncovered chunk",
        cd_code == 0
        and receipt.get("chunks_sha256") == sha256_bytes(docs_dir / "doc-long-spec.chunks.json")
        and receipt.get("verified_items") == len(digest["items"])
        and receipt.get("covered_chunks") == digest["chunks_covered"]
        and receipt.get("uncovered_hard_signal_chunks") == [dropped]
        and receipt.get("digest_sha256s") == [sha256_bytes(digest_path)]
        and not find_host_paths(receipt_text)
        and ok_code == 0
        and "CONTRACT READY" in ok_out
        and f"unread hard-signal chunk(s): {dropped}" in ok_out
        and strict_code == 1
        and "CONTRACT READY" not in strict_out
        and strict2_code == 0
        and "CONTRACT READY" in strict2_out
        and "[INGESTION_GUARD]" not in strict2_out,
        f"check_digest={cd_code}, receipt={ {k: v for k, v in receipt.items() if k not in ('chunks_sha256', 'digest_sha256s')} }, verify={ok_code}, strict={strict_code}, strict_after_read={strict2_code}",
    )
    receipt_path = docs_dir / "doc-long-spec.receipt.json"
    if receipt_path.exists():
        shutil.copy2(receipt_path, out / "guard-doc-long-spec.receipt.json")

    def run_digest(name: str, doc: dict) -> tuple[int, str]:
        path = tmp / name
        path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8", newline="\n")
        code, text, _, _ = log([*icli, "check-digest", "--work-dir", str(work), "--digest", str(path)], REPO)
        return code, text

    receipt_before = receipt_path.read_bytes() if receipt_path.exists() else b""
    empty_code, empty_out = run_digest("digest-empty.yaml", dict(digest, items=[]))
    empty_kept_receipt = receipt_path.exists() and receipt_path.read_bytes() == receipt_before
    last = chunks[-1]
    wrapped_item = {
        "chunk_id": last["chunk_id"],
        "locator": last["locator"],
        "category": "method_claim",
        "statement": "Cost is normalised embedding-input work per revision.",
        "verbatim_quote": "normalised embedding-input work per revision, and generation stays unchanged",
    }
    wrapped_code, wrapped_out = run_digest("digest-wrapped.yaml", dict(digest, chunks_covered=[last["chunk_id"]], items=[wrapped_item]))
    lock_path = docs_dir / "doc-long-spec.read.lock"
    lock_path.write_text("", encoding="utf-8")
    old = datetime.datetime.now().timestamp() - 60
    os.utime(lock_path, (old, old))
    lock_code, _, _, lock_secs = log([*read_cmd, "--chunk", "C1"], REPO)
    proof.expect(
        "check-digest rejects an empty items list with [DIGEST-SCHEMA] and leaves the receipt untouched, accepts a quote whose source wraps at line-break hyphens (embedding-/input, gener-/ation), and a 60-second-old read lock is removed instead of stalling read-doc",
        empty_code == 1
        and "[DIGEST-SCHEMA] digest-empty.yaml /items:" in empty_out
        and empty_kept_receipt
        and wrapped_code == 0
        and "verified_items=1 unanchored_items=0" in wrapped_out
        and lock_code == 0
        and not lock_path.exists()
        and "C1" in (state("read").get("read_chunks") or []),
        f"empty=({empty_code}, receipt_kept={empty_kept_receipt}), wrapped=({wrapped_code}, {last_line_starting(wrapped_out, 'check-digest:')}), stale_lock=(exit {lock_code}, removed={not lock_path.exists()}, {lock_secs:.1f}s)",
    )

    spec_path.write_text(long_spec_markdown() + "\n## 9. Late addition\n\nThe cap moves to <= 60% and stays default off.\n", encoding="utf-8", newline="\n")
    log(ground_cmd, REPO)
    stale_code, stale_out, _, _ = log(verify_cmd, REPO)
    receipt_path.write_text(
        json.dumps({"chunks_sha256": sha256_bytes(docs_dir / "doc-long-spec.chunks.json")}), encoding="utf-8", newline="\n"
    )
    forged_code, forged_out, _, _ = log([*verify_cmd, "--strict-docs"], REPO)
    proof.expect(
        "a forged receipt carrying only the current chunks_sha256 is rejected: verify --strict-docs still exits 1 with [INGESTION_GUARD]",
        forged_code == 1 and '[INGESTION_GUARD] Tier-1 chunked document "doc-long-spec"' in forged_out,
        f"forged=({forged_code}, {last_nonempty(forged_out)[:100]})",
    )
    log([*read_cmd, "--offset", "9000", "--limit", "3000"], REPO)
    partial_read = state("read").get("read_chunks")
    partial_code, _, _, _ = log(verify_cmd, REPO)
    index_code, _, _, _ = log(read_cmd, REPO)
    index_read = state("read").get("read_chunks")
    log([*read_cmd, "--chunk", ",".join(chunk_ids())], REPO)
    read_state = state("read")
    read_text = (docs_dir / "doc-long-spec.read.json").read_text(encoding="utf-8") if read_state else ""
    full_code, full_out, _, _ = log(verify_cmd, REPO)
    proof.expect(
        "re-running ground on a changed document invalidates the stale receipt and read log (verify exits 1 again); an offset read marks only the overlapping chunks, the index listing marks none, a partial read stays blocked, and reading every chunk unlocks verify without a digest",
        stale_code == 1
        and "[INGESTION_GUARD]" in stale_out
        and partial_read == ["C1", "C2"]
        and partial_code == 1
        and index_code == 0
        and index_read == ["C1", "C2"]
        and read_state.get("read_chunks") == chunk_ids()
        and read_state.get("chunks_sha256") == sha256_bytes(docs_dir / "doc-long-spec.chunks.json")
        and not find_host_paths(read_text)
        and full_code == 0
        and "CONTRACT READY" in full_out,
        f"stale={stale_code}, offset_read={partial_read}, partial={partial_code}, index_read={index_read}, full_read={read_state.get('read_chunks')}, verify={full_code}",
    )
    if (docs_dir / "doc-long-spec.read.json").exists():
        shutil.copy2(docs_dir / "doc-long-spec.read.json", out / "guard-doc-long-spec.read.json")
    lock_path.touch()
    sidecars = [docs_dir / f"doc-long-spec.{suffix}" for suffix in ("chunks.json", "receipt.json", "read.json", "read.lock")]
    before = all(path.is_file() for path in sidecars)
    exit_code, _, _, _ = log([*icli, "ground", "--task-dir", str(DEMO_DIR), "--out-dir", str(work)], REPO)
    proof.expect("re-ground without the chunked document removes its chunks, receipt, read log and lock",
                 before and exit_code == 0 and not any(path.exists() for path in sidecars),
                 f"present_before={before}, exit={exit_code}, remaining={[p.name for p in sidecars if p.exists()]}")
    return {
        "ingestion_guard_exits": {
            "premature_verify": early_code,
            "allow_undigested_docs": bypass_code,
            "after_passing_digest": ok_code,
            "strict_docs_unread": strict_code,
            "strict_docs_after_read": strict2_code,
            "stale_after_reground": stale_code,
            "partial_read": partial_code,
            "full_read": full_code,
        },
    }


def check_tier1_chunked_docs(out: pathlib.Path, log, proof: Proof) -> dict:
    tmp_t1 = make_scratch("tier1-docs")
    src_t1 = tmp_t1 / "src"
    work_t1 = tmp_t1 / "work"
    src_t1.mkdir()
    spec_src = long_spec_markdown()
    (src_t1 / "long-spec.md").write_text(spec_src, encoding="utf-8", newline="\n")
    write_text_pdf(src_t1 / "long-paper.pdf", long_paper_pages())
    probe_src = tail_probe_papers()
    probe_args = []
    for probe_id, probe_text in probe_src.items():
        (src_t1 / f"{probe_id}.txt").write_text(probe_text, encoding="utf-8", newline="\n")
        probe_args += ["--doc", f"{probe_id}:paper={src_t1 / (probe_id + '.txt')}"]
    icli = [sys.executable, "-B", str(COMPILER / "intent_compile.py")]
    g1_code, g1_out, _, _ = log(
        [
            *icli,
            "ground",
            "--text",
            "Add optional startup expert preloading honoring the attached long specification.",
            "--id",
            "tier1-long-docs",
            "--revision",
            "9048bad8d6e3a0f9f1726e238e451181c7e02613",
            "--doc",
            f"doc-long-spec:design_spec={src_t1 / 'long-spec.md'}",
            "--doc",
            f"doc-long-paper:paper={src_t1 / 'long-paper.pdf'}",
            *probe_args,
            "--out-dir",
            str(work_t1),
        ],
        REPO,
    )
    g1_text = (work_t1 / "ground.yaml").read_text(encoding="utf-8") if (work_t1 / "ground.yaml").exists() else ""
    g1_doc = yaml.safe_load(g1_text) if g1_text else {}
    t1_docs = {d["id"]: d for d in ((g1_doc or {}).get("user_resources") or {}).get("documents") or []}
    chunk_docs, chunk_leaks = {}, []
    for doc_id in ("doc-long-spec", "doc-long-paper", *probe_src):
        cf = work_t1 / "extracted_docs" / f"{doc_id}.chunks.json"
        if cf.exists():
            chunk_docs[doc_id] = json.loads(cf.read_text(encoding="utf-8"))
            chunk_leaks += find_host_paths(cf.read_text(encoding="utf-8"))
            shutil.copy2(cf, out / f"tier1-{cf.name}")
    if g1_text:
        shutil.copy2(work_t1 / "ground.yaml", out / "tier1-ground.yaml")
    spec_chunks = (chunk_docs.get("doc-long-spec") or {}).get("chunks") or []
    paper = chunk_docs.get("doc-long-paper") or {}
    paper_chunks = paper.get("chunks") or []
    index_ok = all(
        t1_docs.get(i, {}).get("tier") == "chunked"
        and t1_docs[i].get("truncated") is True
        and t1_docs[i].get("needs_digest") is True
        and t1_docs[i].get("chunk_file") == f"extracted_docs/{i}.chunks.json"
        and "text" not in t1_docs[i]
        and len(t1_docs[i].get("preview", "")) <= 1500
        and [c["chunk_id"] for c in t1_docs[i].get("chunks_index") or []] == [c["chunk_id"] for c in chunk_docs.get(i, {}).get("chunks") or []]
        for i in ("doc-long-spec", "doc-long-paper")
    )
    spec_ok = (
        len(spec_src) > 15000
        and len(spec_chunks) >= 3
        and "".join(c["text"] for c in spec_chunks) == spec_src
        and all(spec_src[c["char_range"][0]:c["char_range"][1]] == c["text"] and len(c["text"]) <= 10000 for c in spec_chunks)
        and all(c["hard_signal_count"] >= 2 and "<= 75%" in c["hard_signals"] and "default off" in c["hard_signals"] for c in spec_chunks)
        and "at most 16,000 tokens" in spec_chunks[0]["hard_signals"]
        and chunk_docs["doc-long-spec"].get("digest_template") == "spec_constraints"
        and "skipped_tail" not in chunk_docs["doc-long-spec"]
    )
    tail = paper.get("skipped_tail") or {}
    paper_ok = (
        paper.get("digest_template") == "paper_method"
        and paper.get("page_count") == 8
        and len(paper_chunks) >= 3
        and paper_chunks[0].get("locator", "").startswith("p.1")
        and all(c.get("pages") and c["hard_signal_count"] >= 2 for c in paper_chunks[:3])
        and tail.get("title") == "References"
        and tail.get("pages") == [7, 8]
        and tail.get("char_count", 0) > 0
        and not any("Synthetic reference entry" in c["text"] for c in paper_chunks)
        and t1_docs.get("doc-long-paper", {}).get("skipped_tail") == tail
    )
    t1_leaks = find_host_paths(g1_text) + chunk_leaks
    proof.expect(
        "Tier 1: a >15,000-char Markdown spec and an 8-page PDF paper ground as tier chunked (truncated true, needs_digest true, top-level needs_digest), with multi-chunk extracted_docs/<id>.chunks.json carrying exact text, hard_signals, the 2 digest templates, an explicit skipped References tail, and zero host paths",
        g1_code == 0 and (g1_doc or {}).get("needs_digest") is True and index_ok and spec_ok and paper_ok and not t1_leaks,
        f"exit={g1_code}, index={index_ok}, spec={spec_ok} ({len(spec_chunks)} chunks), paper={paper_ok} ({len(paper_chunks)} chunks, tail={ {k: v for k, v in tail.items() if k != 'note'} }), leaks={t1_leaks}",
    )

    rd = [*icli, "read-doc", "--work-dir", str(work_t1)]

    def chunk_text_of(doc_id: str) -> str:
        return "".join(c["text"] for c in (chunk_docs.get(doc_id) or {}).get("chunks") or [])

    reflist = chunk_docs.get("doc-tail-reflist") or {}
    reflist_start = (reflist.get("skipped_tail") or {}).get("char_range", [0])[0]
    rd_tail_code, rd_tail_out, _, _ = log([*rd, "doc-long-paper", "--offset", str((tail.get("char_range") or [0])[0]), "--limit", "400"], REPO)
    rd_ref_code, rd_ref_out, _, _ = log([*rd, "doc-tail-reflist", "--offset", str(reflist_start), "--limit", "400"], REPO)
    sections_kept = (
        "skipped_tail" not in (chunk_docs.get("doc-tail-numbered") or {"skipped_tail": 1})
        and chunk_text_of("doc-tail-numbered") == probe_src["doc-tail-numbered"]
        and "skipped_tail" not in (chunk_docs.get("doc-tail-lettered") or {"skipped_tail": 1})
        and chunk_text_of("doc-tail-lettered") == probe_src["doc-tail-lettered"]
    )
    reflist_skipped = (
        (reflist.get("skipped_tail") or {}).get("title") == "References"
        and probe_src["doc-tail-reflist"][reflist_start:].startswith("References\n1. Smith, J.")
        and chunk_text_of("doc-tail-reflist") == probe_src["doc-tail-reflist"][:reflist_start]
    )
    proof.expect(
        "tail skipping keeps '6. Limitations' after '5. Acknowledgments' and 'A. Hyperparameters' after 'References' in the chunks, still skips a numbered reference list, and read-doc --offset <tail start> returns the skipped tail text for the PDF paper and the text paper",
        sections_kept
        and reflist_skipped
        and rd_tail_code == 0
        and "Synthetic reference entry number 1." in rd_tail_out
        and rd_ref_code == 0
        and "1. Smith, J. A study of caches. 2024." in rd_ref_out,
        f"sections_kept={sections_kept}, reflist_skipped={reflist_skipped}, read_tail_exits=({rd_tail_code}, {rd_ref_code})",
    )

    rd_empty_code, _, rd_empty_err, _ = log([*rd, "doc-long-spec", "--chunk", ""], REPO)
    rd_far_code, rd_far_out, _, _ = log([*rd, "doc-long-spec", "--offset", "999999"], REPO)
    far = re.search(r"chars (\d+)-(\d+) of (\d+)", rd_far_out)
    proof.expect(
        "read-doc rejects --chunk \"\" (non-zero) and clamps an out-of-range --offset to an empty, non-inverted range at the end of the document (exit 0)",
        rd_empty_code != 0
        and rd_far_code == 0
        and bool(far)
        and far.group(1) == far.group(2) == far.group(3) == str(len(spec_src)),
        f"empty_chunk=({rd_empty_code}, {rd_empty_err.strip()[:120]}), far_offset=({rd_far_code}, {far.group(0) if far else rd_far_out[:80]})",
    )

    rd_c1_code, rd_c1_out, _, _ = log([*rd, "doc-long-spec", "--chunk", "C1"], REPO)
    rd_sl_code, rd_sl_out, _, _ = log([*rd, "doc-long-spec", "--offset", "9000", "--limit", "3000"], REPO)
    rd_ix_code, rd_ix_out, _, _ = log([*rd, "doc-long-spec"], REPO)
    rd_pdf_code, rd_pdf_out, _, _ = log([*rd, "doc-long-paper", "--chunk", "C1,C2"], REPO)
    rd_trav_code, _, rd_trav_err, _ = log([*rd, "../meta"], REPO)
    rd_miss_code, _, _, _ = log([*rd, "doc-long-spec", "--chunk", "C99"], REPO)
    (out / "tier1-read-doc-index.txt").write_text(rd_ix_out, encoding="utf-8", newline="\n")
    read_ok = (
        rd_c1_code == 0
        and bool(spec_chunks)
        and spec_chunks[0]["text"] in rd_c1_out
        and spec_chunks[1]["text"][:200] not in rd_c1_out
        and rd_sl_code == 0
        and spec_src[9000:12000] in rd_sl_out
        and len(rd_sl_out) < 3200
        and rd_ix_code == 0
        and all(f"{c['chunk_id']} | " in rd_ix_out for c in spec_chunks)
        and rd_pdf_code == 0
        and all(c["text"] in rd_pdf_out for c in paper_chunks[:2])
    )
    proof.expect(
        "read-doc returns the exact C1 text, the exact --offset 9000 --limit 3000 slice of the source, the chunk index, and comma-separated PDF chunks (exit 0); path traversal ../meta and an unknown chunk id are rejected (non-zero)",
        read_ok and rd_trav_code != 0 and "invalid document id" in rd_trav_err and rd_miss_code != 0,
        f"read_ok={read_ok}, exits=(C1 {rd_c1_code}, slice {rd_sl_code}, index {rd_ix_code}, pdf {rd_pdf_code}), traversal={rd_trav_code}, unknown_chunk={rd_miss_code}",
    )

    def write_digest(name: str, doc: dict) -> str:
        p = tmp_t1 / name
        p.write_text(yaml.safe_dump(doc, sort_keys=False, allow_unicode=True), encoding="utf-8", newline="\n")
        shutil.copy2(p, out / f"tier1-{name}")
        return str(p)

    spec_digest = planted_digest("doc-long-spec", "spec_constraints", spec_chunks, r"Rule \d+: [^\n]+")
    paper_digest = planted_digest("doc-long-paper", "paper_method", paper_chunks, r"Method claim \d+: [^\n]+")
    omitted = json.loads(json.dumps(spec_digest))
    dropped = omitted["items"].pop()["chunk_id"] if omitted["items"] else ""
    omitted["chunks_covered"] = [c for c in omitted["chunks_covered"] if c != dropped]
    fabricated = json.loads(json.dumps(spec_digest))
    if fabricated["items"]:
        fabricated["items"][0]["verbatim_quote"] = fabricated["items"][0]["verbatim_quote"].replace("75%", "95%")
    bad_schema = dict(spec_digest, template="free_form")
    wrong_template = dict(spec_digest, template="paper_method")
    unlisted_item = dict(spec_digest, chunks_covered=spec_digest["chunks_covered"][:1])

    cd = [*icli, "check-digest", "--work-dir", str(work_t1), "--digest"]
    cd_ok_code, cd_ok_out, _, _ = log([*cd, write_digest("digest-spec.yaml", spec_digest), write_digest("digest-paper.yaml", paper_digest)], REPO)
    cd_om_code, cd_om_out, _, _ = log([*cd, write_digest("digest-omitted.yaml", omitted)], REPO)
    cd_st_code, _, _, _ = log([*cd, str(tmp_t1 / "digest-omitted.yaml"), "--strict"], REPO)
    cd_fab_code, cd_fab_out, _, _ = log([*cd, write_digest("digest-fabricated.yaml", fabricated)], REPO)
    cd_sch_code, cd_sch_out, _, _ = log([*cd, write_digest("digest-bad-schema.yaml", bad_schema)], REPO)
    cd_tpl_code, cd_tpl_out, _, _ = log([*cd, write_digest("digest-wrong-template.yaml", wrong_template)], REPO)
    cd_unl_code, cd_unl_out, _, _ = log([*cd, write_digest("digest-unlisted-item.yaml", unlisted_item)], REPO)
    proof.expect(
        "check-digest exits 1 with [DIGEST-SCHEMA] when the digest template does not match the document's template, and when an item's chunk_id is not listed in chunks_covered",
        cd_tpl_code == 1
        and "[DIGEST-SCHEMA] digest-wrong-template.yaml /template:" in cd_tpl_out
        and cd_unl_code == 1
        and "[DIGEST-SCHEMA] digest-unlisted-item.yaml /items/1/chunk_id:" in cd_unl_out,
        f"wrong_template=({cd_tpl_code}, {'/template:' in cd_tpl_out}), unlisted_item=({cd_unl_code}, {'/items/1/chunk_id:' in cd_unl_out})",
    )
    n_expected = len(spec_digest["items"]) + len(paper_digest["items"])
    proof.expect(
        "check-digest accepts real verbatim quotes across both documents (exit 0, DIGEST OK, no uncovered warning)",
        cd_ok_code == 0
        and len(spec_digest["items"]) == len(spec_chunks) > 0
        and f"verified_items={n_expected} unanchored_items=0" in cd_ok_out
        and "UNCOVERED_HARD_SIGNALS" not in cd_ok_out
        and "DIGEST OK" in cd_ok_out,
        f"exit={cd_ok_code}, summary={last_line_starting(cd_ok_out, 'check-digest:')}",
    )
    proof.expect(
        "check-digest prints [WARN] UNCOVERED_HARD_SIGNALS for an omitted hard-signal chunk (exit 0; exit 1 with --strict), exits 1 with [UNANCHORED_QUOTE] when 75% is mutated to 95%, and exits 1 with [DIGEST-SCHEMA] on an invalid template",
        cd_om_code == 0
        and f"[WARN] UNCOVERED_HARD_SIGNALS (doc-long-spec, {dropped}," in cd_om_out
        and cd_st_code == 1
        and cd_fab_code == 1
        and "[UNANCHORED_QUOTE]" in cd_fab_out
        and "unanchored_items=1" in cd_fab_out
        and cd_sch_code == 1
        and "[DIGEST-SCHEMA]" in cd_sch_out,
        f"omitted=({cd_om_code}, dropped={dropped}, warn={'UNCOVERED_HARD_SIGNALS' in cd_om_out}), strict={cd_st_code}, fabricated=({cd_fab_code}, {'[UNANCHORED_QUOTE]' in cd_fab_out}), schema=({cd_sch_code}, {'[DIGEST-SCHEMA]' in cd_sch_out})",
    )
    return {
        "tier1_chunk_counts": {i: len(d.get("chunks") or []) for i, d in chunk_docs.items()},
        "tier1_paper_skipped_tail": {k: v for k, v in tail.items() if k != "note"},
        "check_digest_exits": {
            "valid": cd_ok_code,
            "omitted_chunk": cd_om_code,
            "omitted_chunk_strict": cd_st_code,
            "fabricated_quote": cd_fab_code,
            "bad_schema": cd_sch_code,
            "wrong_template": cd_tpl_code,
            "item_not_in_chunks_covered": cd_unl_code,
        },
    }


def check_dataset_qualification(log, proof: Proof):
    task_dir = make_scratch("ranking-input")
    task = json.loads((DEMO_DIR / "task.json").read_text(encoding="utf-8"))
    dataset = {"id": "ranking-input", "path": "ranking.json", "role": "calibration_ranking", "satisfies_need": "N-ranking"}
    task["resources"] = {"datasets": [dataset]}
    manifest = task_dir / "task.json"
    cli = [sys.executable, "-B", str(COMPILER / "intent_compile.py")]
    work = make_scratch("ranking-work")
    ground = [*cli, "ground", "--task-dir", str(task_dir), "--out-dir", str(work)]
    shutil.copy2(EXAMPLE_DIR / "decision.yaml", work / "decision.yaml")
    for payload, scope, status in (
        ({"layers": 62}, "production_candidate", "needs_qualification"),
        ({"layers": list(range(62))}, "production_candidate", "needs_qualification"),
        ({"layers": {"0": [], "1": []}}, "partial", "partial"),
        ({"layers": [], "is_smoke_fixture": True}, "smoke_only", "smoke_only"),
    ):
        nid = "N-extra-ranking" if scope == "smoke_only" else "N-ranking"
        dataset["satisfies_need"] = nid
        manifest.write_text(json.dumps(task), encoding="utf-8")
        (task_dir / "ranking.json").write_text(json.dumps(payload), encoding="utf-8")
        gc, gout, _, _ = log(ground, REPO)
        vc, vout, _, _ = log([*cli, "verify", "--work-dir", str(work)], REPO)
        doc = yaml.safe_load((work / "contract.yaml").read_text(encoding="utf-8"))
        ds = doc["workspace_resources"]["datasets"][0]
        need = next(n for n in doc["open"]["needs"] if n["id"] == nid)
        source = {"origin": "request", "field": "workspace_resources.datasets", "item": ds["id"]}
        quals = [o for o in doc["obligations"] if o["from"] == source]
        has_qual = status == "needs_qualification"
        packet = yaml.safe_load((work / "ground.yaml").read_text(encoding="utf-8"))
        binding = {"resource_id": ds["id"], "status": status}
        proof.expect(f"{scope} ranking retains an unmet input with {status} supply",
                     gc == vc == 0 and "0 findings" in vout and ds["usage_scope"] == scope
                     and (ds.get("is_smoke_fixture") is True) == (scope == "smoke_only")
                     and need["met"] is False and need["supplied"] == binding
                     and packet["provided_needs"][nid] == dict(binding, role=ds["role"], sha256=ds["sha256"], usage_scope=scope)
                     and len(quals) == int(has_qual)
                     and ("[WARN] CALIBRATION RANKING MISSING LAYER MAP" in gout) == (payload.get("layers") == 62)
                     and ("[WARN] PARTIAL CALIBRATION RANKING" in gout) == (scope == "partial"),
                     f"ground={gc}, verify={vc}, supplied={need.get('supplied')}, obligations={[o['id'] for o in quals]}")
        if has_qual and quals:
            q = quals[0]
            others = [o for o in doc["obligations"] if o != q]
            proof.expect("qualification is independently numbered and referenced by the input",
                         q["id"] == f"O{1 + max(int(o['id'][1:]) for o in others)}"
                         and q["id"] in need["settled_by"] and not q.get("depends_on")
                         and all(q["id"] not in o.get("depends_on", []) for o in others),
                         f"id={q['id']}, settled_by={need['settled_by']}")
            doc["obligations"] = others
            tampered = work / "missing-qualification.yaml"
            tampered.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
            tc, tout, _, _ = log([sys.executable, "-B", str(COMPILER / "scripts/check_core.py"),
                                  "--request", str(work / "request.json"), "--contract", str(tampered),
                                  "--ontology", str(ONTO), "--out-check", str(work / "tampered-check.txt")], REPO)
            proof.expect("dropping the qualification obligation fails SOURCE", tc == 1 and "[SOURCE] /obligations" in tout, tout)
    for nid in ("N-baseline", "N-inst-c-peak"):
        dataset["satisfies_need"] = nid
        manifest.write_text(json.dumps(task), encoding="utf-8")
        code, _, err, _ = log(ground, REPO)
        proof.expect(f"ground rejects a dataset binding {nid}", code == 1 and f'cannot declare satisfies_need "{nid}"' in err, err)


def feat_task_input_resources(out: pathlib.Path, log, proof: Proof) -> dict:
    tmp_demo = make_scratch("task-input-demo")
    code, stdout, stderr, _ = log(
        [
            sys.executable,
            "-B",
            str(COMPILER / "intent_compile.py"),
            "ground",
            "--task-dir",
            str(DEMO_DIR),
            "--out-dir",
            str(tmp_demo),
        ],
        REPO,
    )
    req_p = tmp_demo / "request.json"
    grd_p = tmp_demo / "ground.yaml"
    meta_p = tmp_demo / "meta.json"
    req_text = req_p.read_text(encoding="utf-8") if req_p.exists() else ""
    grd_text = grd_p.read_text(encoding="utf-8") if grd_p.exists() else ""
    meta_doc = json.loads(meta_p.read_text(encoding="utf-8")) if meta_p.exists() else {}
    grd_doc = yaml.safe_load(grd_text) if grd_text else {}

    usr_res = (grd_doc or {}).get("user_resources") or {}
    docs_by_id = {d["id"]: d for d in usr_res.get("documents") or []}
    ds_by_id = {d["id"]: d for d in usr_res.get("datasets") or []}
    prov_needs = (grd_doc or {}).get("provided_needs") or {}
    warns = (grd_doc or {}).get("warnings") or []

    md_ok = "doc-preload-note" in docs_by_id and len(docs_by_id["doc-preload-note"].get("text", "")) > 200
    pdf_doc = docs_by_id.get("doc-nvfp4-brief") or {}
    pdf_ok = (
        pdf_doc.get("sections") == ["p.1"]
        and pdf_doc.get("page_count") == 1
        and len(pdf_doc.get("text", "")) > 200
        and "Muse-Spark-Open-816B-A42B-NVFP4" in pdf_doc.get("text", "")
    )
    ds_ok = (
        (ds_by_id.get("ds-speed-prompts") or {}).get("record_count") == 3
        and (ds_by_id.get("ds-gsm8k-smoke") or {}).get("record_count") == 3
        and bool((ds_by_id.get("ds-gsm8k-smoke") or {}).get("scope_note"))
        and (ds_by_id.get("ds-ranking") or {}).get("satisfies_need") == "N-ranking"
        and (ds_by_id.get("ds-ranking") or {}).get("is_smoke_fixture") is True
        and (prov_needs.get("N-ranking") or {}).get("resource_id") == "ds-ranking"
    )
    subset_warn_ok = (
        "QUALITY DATASET SUBSET (ds-gsm8k-smoke)" in stdout
        and any("QUALITY DATASET SUBSET (ds-gsm8k-smoke)" in w for w in warns)
    )
    bindings = meta_doc.get("resource_bindings") or {}
    meta_has_host = len(bindings) == 5 and all(bool(find_host_paths(str(v))) for v in bindings.values())
    req_leaks = find_host_paths(req_text)
    grd_leaks = find_host_paths(grd_text)

    proof.expect(
        "ground --task-dir extracts .md + .pdf (pypdf), validates .txt/.jsonl/.json, and emits quality_eval <20 subset warning",
        code == 0 and req_p.exists() and grd_p.exists() and md_ok and pdf_ok and ds_ok and subset_warn_ok,
        f"exit={code}, md={md_ok}, pdf={pdf_ok}, ds={ds_ok}, warn={subset_warn_ok}",
    )
    proof.expect(
        "host paths appear ONLY in meta.json resource_bindings; zero host paths in request.json and ground.yaml",
        meta_has_host and not req_leaks and not grd_leaks,
        f"meta_bindings={len(bindings)}, meta_has_host={meta_has_host}, req_leaks={req_leaks}, grd_leaks={grd_leaks}",
    )
    if req_p.exists():
        shutil.copy2(req_p, out / "demo-request.json")
    if grd_p.exists():
        shutil.copy2(grd_p, out / "demo-ground.yaml")

    tier0_summary = check_tier0_inline_docs(log, proof, tmp_demo, grd_doc or {}, docs_by_id, ds_by_id)
    tier1_summary = check_tier1_chunked_docs(out, log, proof)
    guard_summary = check_ingestion_guard(out, log, proof)
    check_dataset_qualification(log, proof)

    shutil.copy2(DEMO_DIR / "decision.yaml", tmp_demo / "decision.yaml")
    code, stdout, stderr, _ = log(
        [sys.executable, "-B", str(COMPILER / "intent_compile.py"), "verify", "--work-dir", str(tmp_demo)],
        REPO,
    )
    con_p = tmp_demo / "contract.yaml"
    sht_p = tmp_demo / "sheet.txt"
    chk_p = tmp_demo / "check.txt"
    con_text = con_p.read_text(encoding="utf-8") if con_p.exists() else ""
    sht_text = sht_p.read_text(encoding="utf-8") if sht_p.exists() else ""
    con_doc = yaml.safe_load(con_text) if con_text else {}
    needs_by_id = {n["id"]: n for n in ((con_doc or {}).get("open") or {}).get("needs") or []}
    n_rank = needs_by_id.get("N-ranking") or {}
    ws_res = (con_doc or {}).get("workspace_resources") or {}
    con_leaks = find_host_paths(con_text)
    sht_leaks = find_host_paths(sht_text)

    proof.expect(
        "demo is CONTRACT READY with an unmet smoke-only N-ranking, no qualification obligation and zero host paths",
        code == 0
        and "0 findings" in stdout
        and "CONTRACT READY" in stdout
        and len(ws_res.get("documents") or []) == 2
        and len(ws_res.get("datasets") or []) == 3
        and n_rank.get("met") is False
        and n_rank.get("supplied") == {"resource_id": "ds-ranking", "status": "smoke_only"}
        and not any(o["from"].get("field") == "workspace_resources.datasets" for o in con_doc["obligations"])
        and not con_leaks
        and not sht_leaks,
        f"exit={code}, n_rank={n_rank}, con_leaks={con_leaks}, sht_leaks={sht_leaks}",
    )

    tmp_iso = make_scratch("task-input-isolated-sheet")
    iso_contract = tmp_iso / "contract.yaml"
    iso_sheet = tmp_iso / "isolated_sheet.txt"
    shutil.copy2(con_p, iso_contract)
    iso_code, iso_out, iso_err, _ = log(
        [sys.executable, "-B", str(COMPILER / "scripts" / "sheet_core.py"), str(iso_contract), str(iso_sheet)],
        tmp_iso,
    )
    iso_text = iso_sheet.read_text(encoding="utf-8") if iso_sheet.exists() else ""
    iso_identical = iso_sheet.exists() and sha256_text_lf(iso_sheet) == sha256_text_lf(sht_p)
    proof.expect(
        "standalone sheet_core.py in isolated empty dir containing ONLY contract.yaml reproduces byte-for-byte identical sheet.txt including WORKSPACE RESOURCES",
        iso_code == 0 and iso_identical and "scope=smoke_only" in iso_text and "supplied=ds-ranking (smoke_only)" in iso_text,
        f"exit={iso_code}, identical={iso_identical}, has_section={'WORKSPACE RESOURCES' in iso_text}",
    )
    for src, dst in (
        (con_p, "demo-contract.yaml"),
        (chk_p, "demo-check.txt"),
        (sht_p, "demo-sheet.txt"),
        (iso_sheet, "demo-isolated-sheet.txt"),
    ):
        if src.exists():
            shutil.copy2(src, out / dst)

    tmp_git = make_scratch("git-codedir")
    clean_ok = dirty_ok = False
    clean_lw = dirty_lw = {}
    clean_desc = dirty_desc = ""
    dirty_cd = {}
    dirty_ground_leaks = []
    many_cd = {}
    try:
        log(["git", "clone", "--shared", "--no-checkout", str(REPO), "."], tmp_git)
        log(["git", "sparse-checkout", "set", "--no-cone", "/AGENTS.md"], tmp_git)
        log(["git", "checkout", "--detach", "HEAD"], tmp_git)
        _, head, _, _ = log(["git", "rev-parse", "HEAD"], tmp_git)
        pin = head.strip()
        cli = [sys.executable, "-B", str(COMPILER / "intent_compile.py")]
        source_task = json.loads((DEMO_DIR / "task.json").read_text(encoding="utf-8"))
        mismatched = source_task["anchors"]["engine"]["revision"]
        git_task = make_scratch("codedir-task")
        source_task["resources"] = {}
        source_task["anchors"]["engine"]["revision"] = pin
        (git_task / "task.json").write_text(json.dumps(source_task), encoding="utf-8")
        pinned_ontology = make_scratch("codedir-ontology")
        shutil.copytree(ONTO, pinned_ontology, dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns(".claude", "__pycache__"))
        for name in ("llama-cpp-9048bad8.yaml", "check-llama-cpp-9048bad8.yaml"):
            path = pinned_ontology / "validation" / "engines" / name
            inventory = yaml.safe_load(path.read_text(encoding="utf-8"))
            inventory["revision"] = pin
            path.write_text(yaml.safe_dump(inventory, sort_keys=False, allow_unicode=True), encoding="utf-8")
        mismatch_work = make_scratch("mismatched-pin")
        mismatch_code, _, mismatch_err, _ = log([*cli, "ground", "--task-dir", str(git_task), "--revision", mismatched,
                                                "--code-dir", f"local-eng:patched_engine={tmp_git}", "--out-dir", str(mismatch_work)], REPO)
        proof.expect("git HEAD mismatching the explicit pin fails before request publication",
                     mismatch_code == 1 and "does not match pinned engine revision" in mismatch_err
                     and not (mismatch_work / "request.json").exists(), mismatch_err)

        tmp_cd_clean = make_scratch("codedir-clean")
        c_gc, _, _, _ = log(
            [
                sys.executable,
                "-B",
                str(COMPILER / "intent_compile.py"),
                "ground",
                "--ontology", str(pinned_ontology),
                "--task-dir",
                str(git_task),
                "--code-dir",
                f"local-eng:patched_engine={tmp_git}",
                "--out-dir",
                str(tmp_cd_clean),
            ],
            REPO,
        )
        shutil.copy2(EXAMPLE_DIR / "decision.yaml", tmp_cd_clean / "decision.yaml")
        c_vc, c_vout, _, _ = log(
            [sys.executable, "-B", str(COMPILER / "intent_compile.py"), "verify", "--work-dir", str(tmp_cd_clean)],
            REPO,
        )
        cc_text = (tmp_cd_clean / "contract.yaml").read_text(encoding="utf-8") if (tmp_cd_clean / "contract.yaml").exists() else ""
        cc_doc = yaml.safe_load(cc_text) if cc_text else {}
        clean_eng = ((cc_doc or {}).get("subject") or {}).get("engine") or {}
        clean_lw = clean_eng.get("local_workspace") or {}
        clean_desc = str(clean_eng.get("description_status", ""))
        clean_leaks = find_host_paths(cc_text)
        clean_ground = yaml.safe_load((tmp_cd_clean / "ground.yaml").read_text(encoding="utf-8"))
        clean_acted = [p for p in cc_doc.get("scope", {}).get("parts", []) if p["role"] == "acted_through"]
        clean_ok = (
            c_gc == 0
            and c_vc == 0
            and "0 findings" in c_vout
            and clean_ground["subject"]["engine"]["inventory_matches_pinned"] is True
            and bool(clean_acted)
            and clean_lw.get("resource_id") == "local-eng"
            and clean_lw.get("dirty") is False
            and clean_lw.get("changed_files_count") == 0
            and "(unverified)" not in clean_desc
            and not any(n["id"] == "N-local-diff" for n in cc_doc["open"]["needs"])
            and not clean_leaks
        )
        if (tmp_cd_clean / "contract.yaml").exists():
            shutil.copy2(tmp_cd_clean / "contract.yaml", out / "codedir-clean-contract.yaml")

        (tmp_git / "src").mkdir(exist_ok=True)
        (tmp_git / "src" / "llama-quant.cpp").write_text("// base\n// local patch\n", encoding="utf-8", newline="\n")
        log(["git", "add", "--sparse", "-f", "src/llama-quant.cpp"], tmp_git)
        tmp_cd_dirty = make_scratch("codedir-dirty")
        d_gc, _, _, _ = log(
            [
                sys.executable,
                "-B",
                str(COMPILER / "intent_compile.py"),
                "ground",
                "--ontology", str(pinned_ontology),
                "--task-dir",
                str(git_task),
                "--code-dir",
                f"local-eng:patched_engine={tmp_git}",
                "--out-dir",
                str(tmp_cd_dirty),
            ],
            REPO,
        )
        dg_text = (tmp_cd_dirty / "ground.yaml").read_text(encoding="utf-8") if (tmp_cd_dirty / "ground.yaml").exists() else ""
        dirty_cd = ((yaml.safe_load(dg_text) if dg_text else {}).get("user_resources") or {}).get("code_dir") or {}
        dirty_ground_leaks = find_host_paths(dg_text)
        shutil.copy2(EXAMPLE_DIR / "decision.yaml", tmp_cd_dirty / "decision.yaml")
        d_vc, d_vout, _, _ = log(
            [sys.executable, "-B", str(COMPILER / "intent_compile.py"), "verify", "--work-dir", str(tmp_cd_dirty)],
            REPO,
        )
        dc_text = (tmp_cd_dirty / "contract.yaml").read_text(encoding="utf-8") if (tmp_cd_dirty / "contract.yaml").exists() else ""
        dc_doc = yaml.safe_load(dc_text) if dc_text else {}
        dirty_eng = ((dc_doc or {}).get("subject") or {}).get("engine") or {}
        dirty_lw = dirty_eng.get("local_workspace") or {}
        dirty_desc = str(dirty_eng.get("description_status", ""))
        dirty_leaks = find_host_paths(dc_text)
        dirty_ok = (
            d_gc == 0
            and d_vc == 0
            and "0 findings" in d_vout
            and yaml.safe_load(dg_text)["subject"]["engine"]["inventory_matches_pinned"] is True
            and dc_doc["scope"]["acted_through_status"] == "omitted: local code_dir has unverified changes (requires N-local-diff)"
            and dirty_lw.get("resource_id") == "local-eng"
            and dirty_lw.get("dirty") is True
            and dirty_lw.get("changed_files_count") == 1
            and dirty_desc.endswith("+ local uncommitted drift (unverified)")
            and yaml.safe_load(dg_text)["subject"]["engine"].get("canonical_dirty_need_id") == "N-local-diff"
            and any(n["id"] == "N-local-diff" and n["need"] == "description" and n["met"] is False for n in dc_doc["open"]["needs"])
            and all(p["role"] != "acted_through" for p in dc_doc["scope"]["parts"])
            and not dirty_leaks
        )
        if (tmp_cd_dirty / "contract.yaml").exists():
            shutil.copy2(tmp_cd_dirty / "contract.yaml", out / "codedir-dirty-contract.yaml")

        for n in range(35):
            (tmp_git / f"a{n:02d}-untracked.txt").write_text("untracked\n", encoding="utf-8", newline="\n")
        tmp_cd_many = make_scratch("codedir-many-dirty")
        log(
            [
                sys.executable,
                "-B",
                str(COMPILER / "intent_compile.py"),
                "ground",
                "--ontology", str(pinned_ontology),
                "--task-dir",
                str(git_task),
                "--code-dir",
                f"local-eng:patched_engine={tmp_git}",
                "--out-dir",
                str(tmp_cd_many),
            ],
            REPO,
        )
        mg_text = (tmp_cd_many / "ground.yaml").read_text(encoding="utf-8") if (tmp_cd_many / "ground.yaml").exists() else ""
        many_cd = ((yaml.safe_load(mg_text) if mg_text else {}).get("user_resources") or {}).get("code_dir") or {}
    finally:
        remove_scratch(tmp_git)

    snapshot = make_scratch("unversioned-engine")
    (snapshot / "engine.txt").write_text("local snapshot", encoding="utf-8")
    local_work = make_scratch("unversioned-work")
    gc, _, _, _ = log([*cli, "ground", "--task-dir", str(DEMO_DIR), "--code-dir", f"local-eng:patched_engine={snapshot}",
                       "--out-dir", str(local_work)], REPO)
    shutil.copy2(DEMO_DIR / "decision.yaml", local_work / "decision.yaml")
    vc, vout, _, _ = log([*cli, "verify", "--work-dir", str(local_work)], REPO)
    local = yaml.safe_load((local_work / "contract.yaml").read_text(encoding="utf-8"))
    proof.expect("unversioned snapshot gates even fresh inventory on N-local-diff",
                 gc == vc == 0 and "0 findings" in vout
                 and local["subject"]["engine"]["description_status"].endswith("+ unversioned local snapshot (unverified)")
                 and any(n["id"] == "N-local-diff" and n["need"] == "description" and n["met"] is False for n in local["open"]["needs"])
                 and all(p["role"] != "acted_through" for p in local["scope"]["parts"]), vout)

    proof.expect(
        "disposable git --code-dir cleanly populates subject.engine.local_workspace (git_dirty false -> true) and dirty description_status with zero host paths",
        clean_ok and dirty_ok,
        f"clean_ok={clean_ok} ({clean_lw}, {clean_desc!r}), dirty_ok={dirty_ok} ({dirty_lw}, {dirty_desc!r})",
    )
    many_touched = [t.get("component") for t in many_cd.get("touched_components") or []]
    proof.expect(
        "with 36 dirty paths, changed_files is cut to 30 (changed_files_truncated true, src/llama-quant.cpp cut off) while touched_components still finds weight-quantizer from the full list",
        many_cd.get("changed_files_count") == 36
        and len(many_cd.get("changed_files") or []) == 30
        and many_cd.get("changed_files_truncated") is True
        and "src/llama-quant.cpp" not in (many_cd.get("changed_files") or [])
        and "weight-quantizer" in many_touched,
        f"count={many_cd.get('changed_files_count')}, listed={len(many_cd.get('changed_files') or [])}, truncated={many_cd.get('changed_files_truncated')}, touched={many_touched}",
    )
    touched = {t.get("component"): t for t in dirty_cd.get("touched_components") or []}
    proof.expect(
        "dirty --code-dir lists relative-only changed_files in ground.yaml and maps src/llama-quant.cpp to engine component weight-quantizer (node type model-conversion) with zero host paths and no repeated tree hash",
        dirty_cd.get("changed_files") == ["src/llama-quant.cpp"]
        and "model-conversion" in (touched.get("weight-quantizer") or {}).get("node_types", [])
        and "tree_or_diff_sha256" not in dirty_cd
        and not dirty_ground_leaks,
        f"code_dir={dirty_cd}, ground_leaks={dirty_ground_leaks}",
    )

    tmp_neg = make_scratch("neg-preflight")
    neg_missing_code, _, neg_missing_err, _ = log(
        [
            sys.executable,
            "-B",
            str(COMPILER / "intent_compile.py"),
            "ground",
            "--text",
            "Test missing doc",
            "--id",
            "neg-missing",
            "--doc",
            f"doc-missing:design_spec={tmp_neg / 'does-not-exist.md'}",
            "--out-dir",
            str(tmp_neg / "out-missing"),
        ],
        REPO,
    )
    bad_jsonl = tmp_neg / "bad.jsonl"
    bad_jsonl.write_text('{"ok": 1}\n{not-valid-json\n', encoding="utf-8", newline="\n")
    neg_jsonl_code, _, neg_jsonl_err, _ = log(
        [
            sys.executable,
            "-B",
            str(COMPILER / "intent_compile.py"),
            "ground",
            "--text",
            "Test malformed jsonl",
            "--id",
            "neg-jsonl",
            "--dataset",
            f"ds-bad:quality_eval={bad_jsonl}",
            "--out-dir",
            str(tmp_neg / "out-jsonl"),
        ],
        REPO,
    )
    bad_tdir = tmp_neg / "bad-task-dir"
    bad_tdir.mkdir(parents=True, exist_ok=True)
    (bad_tdir / "task.json").write_text(
        json.dumps(
            {
                "schema": "intent.task-input/1",
                "task_id": "neg-no-engine",
                "intent": {"goal": "Missing anchors.engine must fail preflight."},
                "anchors": {"target_spec": TARGET},
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )
    neg_eng_code, _, neg_eng_err, _ = log(
        [
            sys.executable,
            "-B",
            str(COMPILER / "intent_compile.py"),
            "ground",
            "--task-dir",
            str(bad_tdir),
            "--out-dir",
            str(tmp_neg / "out-no-engine"),
        ],
        REPO,
    )
    proof.expect(
        "negative preflight rejects missing resource file, malformed .jsonl, and missing anchors.engine (all exit non-zero)",
        neg_missing_code != 0 and neg_jsonl_code != 0 and neg_eng_code != 0,
        f"missing={neg_missing_code}, jsonl={neg_jsonl_code}, no_engine={neg_eng_code}",
    )

    tmp_tamper = make_scratch("neg-check-core")

    def run_tamper(label: str, mutate_fn, work=tmp_demo, ontology=ONTO) -> tuple[int, str]:
        tdoc = yaml.safe_load((work / "contract.yaml").read_text(encoding="utf-8"))
        mutate_fn(tdoc)
        tc_path = tmp_tamper / f"contract-{label}.yaml"
        tc_path.write_text(yaml.safe_dump(tdoc, sort_keys=False, allow_unicode=True), encoding="utf-8", newline="\n")
        tc, tout, _, _ = log(
            [
                sys.executable,
                "-B",
                str(COMPILER / "scripts" / "check_core.py"),
                "--request",
                str(work / "request.json"),
                "--contract",
                str(tc_path),
                "--ontology",
                str(ontology),
                "--out-check",
                str(tmp_tamper / f"check-{label}.txt"),
            ],
            REPO,
        )
        return tc, tout

    def _tamper_sha(d):
        cur = d["workspace_resources"]["documents"][0]["sha256"]
        d["workspace_resources"]["documents"][0]["sha256"] = ("0" if cur[0] != "0" else "1") + cur[1:]

    def _tamper_pbr(d):
        for n in d["open"]["needs"]:
            if n["id"] == "N-model-files":
                n["supplied"] = {"resource_id": "ds-fake", "status": "partial"}
                break

    def _tamper_hostpath(d):
        d["objective"]["not_also"]["because"] = r"Leaked host path D:\secret\path in contract."

    def mark_ranking_met(doc):
        next(n for n in doc["open"]["needs"] if n["id"] == "N-ranking")["met"] = True

    def duplicate_ranking_need(doc):
        needs = doc["open"]["needs"]
        needs.append(next(n.copy() for n in needs if n["id"] == "N-ranking"))

    def add_qualification(doc, rid, opinion):
        ob = {
            "id": f"O{1 + max(int(o['id'][1:]) for o in doc['obligations'])}",
            "from": {"origin": "request", "field": "workspace_resources.datasets", "item": rid},
            "form": "report" if opinion else "invariant",
            "statement": f"Qualify workspace dataset {rid} before use.",
            "observe": "dataset loading and compatibility",
            "judged_by": "review" if opinion else "inspection",
            "verdict": ({"opinion": "Review dataset compatibility", "reviewer": "bench owner"} if opinion
                        else {"rule": "Require dataset compatibility", "instrument": "dataset inspection"}),
        }
        doc["obligations"].append(ob)

    for rid, opinion, finding in (
        ("ds-ranking", True, "[SCOPE_HONESTY] /obligations/"),
        ("ds-speed-prompts", False, "[SCOPE_HONESTY] /obligations/"),
        ("ds-nonexistent", False, "[SOURCE] /obligations/"),
    ):
        code, result = run_tamper(rid, lambda doc: add_qualification(doc, rid, opinion))
        proof.expect(f"reject qualification for {rid}", code == 1 and finding in result, result)

    def change_scope(doc):
        ds = next(ds for ds in doc["workspace_resources"]["datasets"] if ds["id"] == "ds-ranking")
        ds["usage_scope"] = "production_candidate"

    code, result = run_tamper("usage-scope", change_scope)
    proof.expect("contract dataset scope must equal its request", code == 1 and "[SOURCE] /workspace_resources" in result, result)

    def remove_local_need(doc):
        doc["open"]["needs"] = [n for n in doc["open"]["needs"] if n["id"] != "N-local-diff"]

    def settle_local_need(doc):
        next(n for n in doc["open"]["needs"] if n["id"] == "N-local-diff")["met"] = True

    def strip_drift(doc):
        doc["subject"]["engine"]["description_status"] = clean_desc

    def inject_clean_part(doc):
        doc["scope"]["parts"].append(clean_acted[0])

    def inject_fresh_ndesc(doc):
        doc["open"]["needs"].append({
            "id": "N-desc",
            "need": "description",
            "met": False,
            "says": "Inspect pinned commit and local workspace edits before editing source.",
            "settled_by": "Inspection of pinned engine tree.",
        })
        doc["obligations"][0].setdefault("depends_on", []).append("N-desc")

    def inject_undeclared_u_in_rule(doc):
        ob = next(o for o in doc["obligations"] if "rule" in (o.get("verdict") or {}))
        ob["verdict"]["rule"] = ob["verdict"]["rule"] + " Record U-release-exception as unresolved."

    def inject_declared_u_in_rule(doc):
        ob = next(o for o in doc["obligations"] if "rule" in (o.get("verdict") or {}))
        ob["verdict"]["rule"] = ob["verdict"]["rule"] + " Enforce U-allowed once settled."

    for label, mutate, finding in (
        ("missing-local-need", remove_local_need, "[SCOPE_HONESTY] /open/needs/N-local-diff"),
        ("settled-local-need", settle_local_need, "[SCOPE_HONESTY] /open/needs/N-local-diff"),
        ("missing-drift", strip_drift, "[SOURCE] /subject/engine/description_status"),
        ("dirty-acted-through", inject_clean_part, "[SCOPE_HONESTY] /scope/parts/"),
        ("fresh-ndesc-nonstale", inject_fresh_ndesc, "[SCOPE_HONESTY] /open/needs/N-desc"),
    ):
        code, result = run_tamper(label, mutate, tmp_cd_dirty, pinned_ontology)
        proof.expect(f"independent checker rejects {label}", code == 1 and finding in result, result)

    ru_code, ru_out = run_tamper("rule-undeclared-u", inject_undeclared_u_in_rule)
    rd_code, rd_out = run_tamper("rule-declared-u", inject_declared_u_in_rule)
    proof.expect(
        "independent checker rejects undeclared U-* in obligation text and any U-* cited inside verdict.rule",
        ru_code == 1
        and "[SOURCE] /obligations/" in ru_out
        and "[BINDING] /obligations/" in ru_out
        and rd_code == 1
        and "[BINDING] /obligations/" in rd_out,
        f"undeclared=({ru_code}, source={'[SOURCE] /obligations/' in ru_out}, binding={'[BINDING] /obligations/' in ru_out}), declared=({rd_code}, binding={'[BINDING] /obligations/' in rd_out})",
    )

    tmp_char = make_scratch("char-repeat-no-baseline")
    char_g_code, _, _, _ = log(
        [
            sys.executable,
            "-B",
            str(COMPILER / "intent_compile.py"),
            "ground",
            "--text",
            "Characterize baseline TTFT and repeatability on the unchanged pinned engine.",
            "--id",
            "char-repeat-regression",
            "--revision",
            "9048bad8d6e3a0f9f1726e238e451181c7e02613",
            "--out-dir",
            str(tmp_char),
        ],
        REPO,
    )
    char_dec = {
        "schema": "intent.decision/1",
        "request_id": "char-repeat-regression",
        "objective": {"kind": "characterize", "in_target_terms": {"requirements": ["c-ttft"]}},
        "scope": {
            "parts": [
                {"node_type": "configuration", "role": "relied_on", "why": "Resolve reference workload settings."},
                {"node_type": "telemetry", "role": "relied_on", "why": "Record request timing events."},
            ]
        },
        "arms": {
            "list": [{"id": "reference", "settings": "Unchanged pinned engine at 0 earlier context, 2000-token prompt, 128 output tokens, prompt cache disabled."}],
            "held_equal": ["Checkpoint digest, build, prompt tokens, and seed across repeats."],
            "recorded_settings": ["configuration: resolved engine settings and seed.", "telemetry: request timing endpoints."],
        },
        "not_observed": [
            {"requirement": "c-mem", "because": "Only TTFT repeatability is measured in this regression check."},
            {"requirement": "c-context", "because": "Only TTFT repeatability is measured in this regression check."},
            {"requirement": "c-quality", "because": "Only TTFT repeatability is measured in this regression check."},
            {"requirement": "c-decode", "because": "Only TTFT repeatability is measured in this regression check."},
            {"requirement": "c-peak", "because": "Only TTFT repeatability is measured in this regression check."},
        ],
        "obligations": [
            {
                "id": "O1",
                "form": "report",
                "from": {"origin": "kind", "item": "CHAR-COMPLETES"},
                "statement": "Report whether the unchanged engine completes the reference request.",
                "arms": ["reference"],
                "observe": "Request completion status under configuration and telemetry logging.",
                "judged_by": "measurement",
                "verdict": {"none": "Completion is a reportable observation.", "who_could": "Bench owner.", "instrument": "Engine request event log."},
            },
            {
                "id": "O2",
                "form": "provide",
                "from": {"origin": "kind", "item": "EVIDENCE"},
                "statement": "Provide reference evidence covering c-ttft.",
                "deliverable": {"kind": "evidence", "per_arm": True, "verifies": ["c-ttft"]},
                "arms": ["reference"],
                "depends_on": ["O1"],
                "judged_by": "inspection",
                "verdict": {"rule": "Evidence records pinned build, settings, and per-repeat timings.", "instrument": "Ontology evidence validator."},
            },
            {
                "id": "O3",
                "form": "report",
                "from": {"origin": "target_requirement", "item": "CHAR-REPORT", "requirement": "c-ttft", "as": "report"},
                "statement": "Report c-ttft across repeated reference runs.",
                "observe": "c-ttft",
                "arms": ["reference"],
                "depends_on": ["O2"],
                "judged_by": "measurement",
                "verdict": {"none": "Report observed TTFT distribution.", "who_could": "Bench owner.", "instrument": "Request-level timing harness."},
            },
            {
                "id": "O4",
                "form": "report",
                "from": {"origin": "kind", "item": "CHAR-REPEAT"},
                "statement": "Report within-arm repeatability spread of repeated reference runs.",
                "observe": "Spread across repeated runs of the reference arm.",
                "arms": ["reference"],
                "depends_on": ["O2"],
                "judged_by": "comparison",
                "verdict": {"none": "Report repeat spread without an external baseline.", "who_could": "Bench owner.", "instrument": "Statistical spread calculation over recorded repeat traces."},
            },
        ],
    }
    (tmp_char / "decision.yaml").write_text(yaml.safe_dump(char_dec, sort_keys=False), encoding="utf-8", newline="\n")
    char_v_code, char_v_out, _, _ = log(
        [sys.executable, "-B", str(COMPILER / "intent_compile.py"), "verify", "--work-dir", str(tmp_char)],
        REPO,
    )
    char_c = yaml.safe_load((tmp_char / "contract.yaml").read_text(encoding="utf-8")) if (tmp_char / "contract.yaml").exists() else {}
    char_need_ids = [n["id"] for n in ((char_c or {}).get("open") or {}).get("needs") or []]
    proof.expect(
        "single-arm characterize CHAR-REPEAT verifies cleanly without requiring a circular N-baseline dependency",
        char_g_code == 0 and char_v_code == 0 and "0 findings" in char_v_out and "N-baseline" not in char_need_ids,
        f"ground={char_g_code}, verify={char_v_code}, needs={char_need_ids}, tail={last_nonempty(char_v_out)[:120]}",
    )

    duplicate_code, duplicate_out = run_tamper("duplicate-ranking", duplicate_ranking_need)
    proof.expect("duplicate supplied needs fail the one-to-one source check",
                 duplicate_code == 1 and "[SOURCE] /open/needs: N-ranking requires exactly one" in duplicate_out, duplicate_out)

    t_sha_code, t_sha_out = run_tamper("sha256", _tamper_sha)
    met_code, met_out = run_tamper("ranking-met", mark_ranking_met)
    proof.expect("supplied smoke ranking cannot claim met", met_code == 1 and "[SCOPE_HONESTY]" in met_out, met_out)
    t_pbr_code, t_pbr_out = run_tamper("pbr", _tamper_pbr)
    t_hp_code, t_hp_out = run_tamper("hostpath", _tamper_hostpath)
    proof.expect(
        "check_core catches tampered workspace_resources sha256, fabricated supplied bindings and injected host paths",
        t_sha_code == 1
        and "[SOURCE]" in t_sha_out
        and t_pbr_code == 1
        and "[SOURCE]" in t_pbr_out
        and t_hp_code == 1
        and "[FORBIDDEN]" in t_hp_out,
        f"sha=({t_sha_code}, {'[SOURCE]' in t_sha_out}), pbr=({t_pbr_code}, {'[SOURCE]' in t_pbr_out}), hostpath=({t_hp_code}, {'[FORBIDDEN]' in t_hp_out})",
    )

    tmp_compat = make_scratch("compat-preload")
    for fname in ("request.json", "decision.yaml", "meta.json"):
        src = EXAMPLE_DIR / fname
        if src.exists():
            shutil.copy2(src, tmp_compat / fname)
    comp_code, comp_out, _, _ = log(
        [sys.executable, "-B", str(COMPILER / "intent_compile.py"), "verify", "--work-dir", str(tmp_compat)],
        REPO,
    )
    comp_c = tmp_compat / "contract.yaml"
    comp_s = tmp_compat / "sheet.txt"
    def matches_committed(candidate):
        source = (EXAMPLE_DIR / candidate.name).relative_to(REPO).as_posix()
        rc, expected, _, _ = log(["git", "rev-parse", f"HEAD:{source}"], REPO)
        hc, actual, _, _ = log(["git", "hash-object", "--no-filters", str(candidate)], REPO)
        return rc == hc == 0 and expected.strip() == actual.strip()

    comp_c_match = matches_committed(comp_c)
    comp_s_match = matches_committed(comp_s)
    comp_doc = yaml.safe_load(comp_c.read_text(encoding="utf-8")) if comp_c.exists() else {}
    no_ws_key = "workspace_resources" not in (comp_doc or {}) and "local_workspace" not in (((comp_doc or {}).get("subject") or {}).get("engine") or {})
    proof.expect(
        "backward-compatibility regression: re-verifying muse-nvfp4-preload produces byte-for-byte identical contract.yaml and sheet.txt with no workspace_resources key",
        comp_code == 0 and "0 findings" in comp_out and comp_c_match and comp_s_match and no_ws_key,
        f"exit={comp_code}, contract_match={comp_c_match}, sheet_match={comp_s_match}, no_ws_key={no_ws_key}",
    )

    return {
        "demo_documents": sorted(docs_by_id),
        "demo_datasets": sorted(ds_by_id),
        "demo_pdf_pages": pdf_doc.get("page_count"),
        "demo_pdf_chars": pdf_doc.get("char_count"),
        **tier0_summary,
        **tier1_summary,
        **guard_summary,
        "codedir_dirty_touched_components": sorted(touched),
        "demo_n_ranking_met": n_rank.get("met"),
        "demo_n_ranking_supplied": n_rank.get("supplied"),
        "demo_isolated_sheet_identical": iso_identical,
        "codedir_clean_local_workspace": clean_lw,
        "codedir_dirty_local_workspace": dirty_lw,
        "codedir_dirty_description_status": dirty_desc,
        "negative_preflight_exits": {
            "missing_file": neg_missing_code,
            "malformed_jsonl": neg_jsonl_code,
            "missing_anchors_engine": neg_eng_code,
        },
        "negative_check_core_exits": {
            "tampered_sha256": t_sha_code,
            "fabricated_supplied": t_pbr_code,
            "injected_host_path": t_hp_code,
        },
        "backward_compat_identical": comp_c_match and comp_s_match and no_ws_key,
    }


def feat_generalization_invariants(out: pathlib.Path, log, proof: Proof) -> dict:
    # 1. Dynamic target discovery: every registered ontology target passes doctor + ground without KeyError
    discovered_targets: list[tuple[str, pathlib.Path]] = []
    seen_targets: set[str] = set()
    for path in sorted(ONTO.rglob("*target*.yaml")):
        try:
            doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        except yaml.YAMLError:
            continue
        if isinstance(doc, dict) and doc.get("kind") == "engine_spec" and doc.get("spec_level") == "target":
            tid = str(doc.get("id") or "").strip()
            if tid and tid not in seen_targets:
                seen_targets.add(tid)
                discovered_targets.append((tid, path))

    target_ids = [tid for tid, _ in discovered_targets]
    proof.expect(
        "dynamic target discovery finds >= 2 ontology targets",
        len(target_ids) >= 2,
        f"targets={target_ids}",
    )

    target_results: dict[str, dict] = {}
    for idx, (tid, _) in enumerate(discovered_targets):
        d_code, d_out, d_err, _ = log(
            [sys.executable, "-B", str(COMPILER / "intent_compile.py"), "doctor", "--target", tid],
            REPO,
        )
        d_ok = d_code == 0 and last_nonempty(d_out) == "READY"
        tmp_t = make_scratch(f"gen-target-{idx}")
        g_code, g_out, g_err, _ = log(
            [
                sys.executable, "-B", str(COMPILER / "intent_compile.py"), "ground",
                "--target", tid,
                "--text", "Add optional startup preloading of top-frequency MoE experts into the GPU expert cache.",
                "--id", f"gen-target-{idx}",
                "--out-dir", str(tmp_t),
            ],
            REPO,
        )
        combined = g_out + "\n" + g_err
        g_ok = (
            g_code == 0
            and (tmp_t / "ground.yaml").exists()
            and "KeyError" not in combined
            and "Traceback (most recent call last):" not in combined
        )
        target_results[tid] = {"doctor_ok": d_ok, "ground_ok": g_ok}
        proof.expect(
            f"target {tid} passes doctor (READY) and ground without KeyError",
            d_ok and g_ok,
            f"doctor_exit={d_code}, ground_exit={g_code}, err={g_err[:200]!r}",
        )

    # 2. Static anti-overfitting gate across generic compiler scripts
    forbidden_tokens = ("c-mem", "c-quality", "c-context", "muse", "mimo", "stories260k")
    static_hits: list[str] = []
    for script_name in ("ground_core.py", "assemble_core.py", "check_core.py"):
        script_path = COMPILER / "scripts" / script_name
        src = script_path.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=str(script_path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                low = node.value.lower()
                for tok in forbidden_tokens:
                    if re.search(rf"(?<![a-z0-9]){re.escape(tok)}(?![a-z0-9])", low):
                        static_hits.append(f"{script_name}:{getattr(node, 'lineno', 0)} literal {tok!r}")
        for lineno, line in enumerate(src.splitlines(), 1):
            low = line.lower()
            for tok in forbidden_tokens:
                if re.search(rf"(?<![a-z0-9]){re.escape(tok)}(?![a-z0-9])", low):
                    static_hits.append(f"{script_name}:{lineno} line {tok!r}")
    static_hits = sorted(set(static_hits))
    proof.expect(
        "static anti-overfitting scan finds 0 hardcoded Muse requirement IDs or model names in generic compiler scripts",
        not static_hits,
        f"hits={static_hits[:6]}",
    )

    # 3. Dirty provenance positive (flags + filenames + URL + YAML-hazardous notes) vs authored-field negative
    tmp_dirty = make_scratch("gen-dirty")
    dirty_notes = [
        "Run smoke launch -m /fixture.gguf -ngl 99 --ctx-size 16384 --port 8080 against stories260K.gguf and bench.py.",
        "wait_for_report false.",
        "key: value",
        "ratio 1:4",
        "Reference framing https://example.org/spec.",
    ]
    dirty_goal = (
        "Add optional startup preloading of top-frequency MoE experts from an offline ranking table "
        "into the GPU expert cache to reduce cold-start and steady-state TTFT while keeping off-mode parity "
        "(smoke stories260K.gguf --ctx-size 16384 -ngl 99 moe_cache.cpp)."
    )
    dirty_input = {
        "schema": "intent.task-input/1",
        "task_id": "gen-dirty-provenance",
        "intent": {"goal": dirty_goal, "kind_hint": "change"},
        "anchors": {
            "target_spec": TARGET,
            "engine": {
                "repository": "https://github.com/ggml-org/llama.cpp",
                "revision": "9048bad8d6e3a0f9f1726e238e451181c7e02613",
            },
        },
        "execution_constraints": {"notes": dirty_notes},
    }
    dirty_in_path = tmp_dirty / "task-dirty.json"
    dirty_in_path.write_text(json.dumps(dirty_input, indent=2), encoding="utf-8")
    work_dirty = tmp_dirty / "work"
    dg_code, dg_out, dg_err, _ = log(
        [sys.executable, "-B", str(COMPILER / "intent_compile.py"), "ground", "--input", str(dirty_in_path), "--out-dir", str(work_dirty)],
        REPO,
    )
    dec_doc = yaml.safe_load((EXAMPLE_DIR / "decision.yaml").read_text(encoding="utf-8"))
    dec_doc["request_id"] = "gen-dirty-provenance"
    (work_dirty / "decision.yaml").write_text(
        yaml.safe_dump(dec_doc, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
        newline="\n",
    )
    dv_code, dv_out, dv_err, _ = log(
        [sys.executable, "-B", str(COMPILER / "intent_compile.py"), "verify", "--work-dir", str(work_dirty)],
        REPO,
    )
    dirty_contract_path = work_dirty / "contract.yaml"
    dirty_contract = yaml.safe_load(dirty_contract_path.read_text(encoding="utf-8")) if dirty_contract_path.exists() else {}
    preserved_ok = (
        (dirty_contract.get("objective") or {}).get("request") == dirty_goal
        and (dirty_contract.get("execution_constraints") or {}).get("operational_notes") == dirty_notes
    )
    proof.expect(
        "dirty provenance request (CLI flags, filenames, URL, YAML-hazardous notes) grounds and verifies with 0 findings and verbatim preservation",
        dg_code == 0 and dv_code == 0 and "0 findings" in dv_out and "CONTRACT READY" in dv_out and preserved_ok,
        f"ground={dg_code}, verify={dv_code}, preserved={preserved_ok}, err={dv_err[:200]!r}",
    )
    if dirty_contract_path.exists():
        shutil.copy2(dirty_contract_path, out / "dirty-contract.yaml")
    if (work_dirty / "check.txt").exists():
        shutil.copy2(work_dirty / "check.txt", out / "dirty-check.txt")

    # Negative check: authored fields injecting CLI flag & source filename MUST fail with [FORBIDDEN]
    tmp_auth = make_scratch("gen-authored-forbidden")
    tampered = yaml.safe_load(dirty_contract_path.read_text(encoding="utf-8")) if dirty_contract_path.exists() else {}
    if tampered:
        tampered["obligations"][0]["statement"] += " with --ctx-size 16384"
        tampered["scope"]["parts"][0]["why"] += " modifying moe_cache.cpp"
    tampered_path = tmp_auth / "contract.yaml"
    tampered_path.write_text(yaml.safe_dump(tampered, sort_keys=False, allow_unicode=True), encoding="utf-8", newline="\n")
    neg_code, neg_out, neg_err, _ = log(
        [
            sys.executable, "-B", str(COMPILER / "scripts" / "check_core.py"),
            "--request", str(work_dirty / "request.json"),
            "--contract", str(tampered_path),
            "--ontology", str(ONTO),
            "--out-check", str(tmp_auth / "check.txt"),
        ],
        REPO,
    )
    proof.expect(
        "compiler-authored fields carrying CLI flag or source filename fail check_core.py with [FORBIDDEN]",
        neg_code != 0
        and "[FORBIDDEN] /obligations/0/statement:" in neg_out
        and "[FORBIDDEN] /scope/parts/0/why:" in neg_out,
        f"exit={neg_code}, out={neg_out[:300]!r}",
    )

    # 4. Host-path fail-fast at Round 0 (ground exit != 0, clean [ERROR] naming field, no traceback)
    tmp_hp = make_scratch("gen-host-path")
    hp1_code, hp1_out, hp1_err, _ = log(
        [
            sys.executable, "-B", str(COMPILER / "intent_compile.py"), "ground",
            "--text", r"Load weights from /home/alice/model.gguf and C:\Users\dev\a.txt before preload.",
            "--id", "gen-hp-text",
            "--out-dir", str(tmp_hp / "text"),
        ],
        REPO,
    )
    hp_input = dict(dirty_input, task_id="gen-hp-notes", execution_constraints={"notes": ["Read file:///home/alice/secret.md"]})
    hp_in_path = tmp_hp / "task-hp.json"
    hp_in_path.write_text(json.dumps(hp_input, indent=2), encoding="utf-8")
    hp2_code, hp2_out, hp2_err, _ = log(
        [sys.executable, "-B", str(COMPILER / "intent_compile.py"), "ground", "--input", str(hp_in_path), "--out-dir", str(tmp_hp / "notes")],
        REPO,
    )
    hp_ok = (
        hp1_code != 0 and "[ERROR]" in hp1_err and "description" in hp1_err and "Traceback" not in (hp1_out + hp1_err)
        and hp2_code != 0 and "[ERROR]" in hp2_err and "execution_constraints.notes[0]" in hp2_err and "Traceback" not in (hp2_out + hp2_err)
    )
    proof.expect(
        "host-path inputs in description and execution_constraints.notes fail fast in ground (exit != 0, clean [ERROR], no traceback)",
        hp_ok,
        f"text_exit={hp1_code} err={hp1_err[:120]!r}; notes_exit={hp2_code} err={hp2_err[:120]!r}",
    )

    return {
        "discovered_targets": target_ids,
        "target_results": target_results,
        "static_overfit_hits": static_hits,
        "dirty_provenance_verified": dg_code == 0 and dv_code == 0 and preserved_ok,
        "authored_forbidden_exit": neg_code,
        "host_path_fail_fast_exits": {"description": hp1_code, "notes": hp2_code},
    }


FEATURES = {
    "compiler-pipeline": (
        feat_compiler_pipeline,
        "intent_compile.py doctor, ground, type, verify on disposable copy, and check_core.py negative fault proof",
    ),
    "ontology-upgrades": (
        feat_ontology_upgrades,
        "so_docs.py, so_check.py validate/target (5 [risk] defects open), quantities polarity, measure.py flags, and 38-fault so_selftest.py",
    ),
    "pinned-engine-o1": (
        feat_pinned_engine_o1,
        "O1 llama.cpp @ 9048bad8 inventory (47 parts), untouched 92192d3 held-out, fresh ground, and stale revision [SCOPE_HONESTY] fault",
    ),
    "planner-handoff": (
        feat_planner_handoff,
        "muse-nvfp4-preload contract handoff readiness, isolated zero-ontology sheet render, and read-only origin/M2 planner seam check",
    ),
    "task-input-resources": (
        feat_task_input_resources,
        "intent.task-input/1 --task-dir resource preflight, Tier 0 inline / Tier 1 chunked documents, read-doc, check-digest, N-ranking binding, clean/dirty --code-dir, negative preflight & tamper checks, and zero-resource backward compat",
    ),
    "generalization-invariants": (
        feat_generalization_invariants,
        "I1-I6 generalization invariants: all ontology targets doctor+ground, static anti-overfitting scan, dirty provenance vs authored [FORBIDDEN], and Round-0 host-path fail-fast",
    ),
}


# ---------------------------------------------------------------------------- commands
def doctor(quiet: bool = False) -> bool:
    """Read-only environment & repo readiness check."""
    problems: list[str] = []
    notes: list[str] = []
    say = (lambda *a: None) if quiet else print

    if sys.version_info < (3, 10):
        problems.append(f"Python {sys.version.split()[0]}: 3.10+ required")
    else:
        notes.append(f"python: {sys.version.split()[0]}")

    for mod in ("yaml", "jsonschema"):
        try:
            __import__(mod)
        except ImportError:
            problems.append(f"Python package `{mod}` is not installed")

    try:
        __import__("pypdf")
        notes.append("pypdf: installed (optional; enables .pdf doc extraction)")
    except ImportError:
        notes.append("pypdf: missing (optional; needed only for .pdf docs / task-input-resources)")

    for label, path in (
        ("compiler CLI", COMPILER / "intent_compile.py"),
        ("node-types.draft.yaml", ONTO / "ontology" / "node-types.draft.yaml"),
        ("so_check.py", ONTO / "tools" / "so_check.py"),
        ("llama-cpp-9048bad8.yaml", ONTO / "validation" / "engines" / "llama-cpp-9048bad8.yaml"),
        ("check-llama-cpp-9048bad8.yaml", ONTO / "validation" / "engines" / "check-llama-cpp-9048bad8.yaml"),
    ):
        if not path.exists():
            problems.append(f"missing {label}: {path}")

    if not problems:
        want_sha = recorded_draft_sha(ONTO)
        have_sha = sha256_bytes(ONTO / "ontology" / "node-types.draft.yaml")
        if want_sha is not None:
            if want_sha != have_sha:
                problems.append(
                    f"node-types.draft.yaml sha256 {have_sha[:16]}... != criteria.yaml {str(want_sha)[:16]}..."
                )
            else:
                notes.append(f"node-types.draft.yaml sha256: {have_sha[:16]}... (matches criteria.yaml)")
        else:
            if have_sha != FROZEN_DRAFT_09_SHA:
                problems.append(
                    f"node-types.draft.yaml sha256 {have_sha[:16]}... != frozen draft 0.9 {FROZEN_DRAFT_09_SHA[:16]}..."
                )
            else:
                notes.append(
                    f"node-types.draft.yaml sha256: {have_sha[:16]}... (matches frozen draft 0.9; criteria.yaml absent in this branch)"
                )

        code, out, err, _ = run_argv(
            [sys.executable, "-B", str(COMPILER / "intent_compile.py"), "doctor"],
            REPO,
        )
        if code != 0 or last_nonempty(out) != "READY":
            problems.append(f"intent_compile.py doctor failed (exit {code}): {last_nonempty(out or err)[:200]}")
        else:
            notes.append("intent_compile.py doctor: READY")

        code, out, err, _ = run_argv(
            [sys.executable, "-B", str(ONTO / "tools" / "so_check.py"), "--root", str(ONTO), "validate"],
            REPO,
        )
        if code != 0:
            problems.append(f"so_check.py validate failed (exit {code}): {last_nonempty(out or err)[:200]}")
        else:
            val_n = len([ln for ln in out.splitlines() if ln.strip()])
            notes.append(f"so_check.py validate: ok ({val_n} descriptions)")

    if LOCK.exists():
        problems.append(
            f"active lock file found at {LOCK} ({LOCK.read_text(encoding='utf-8').strip()}); run `cleanup` if no drive is active"
        )

    br_code, br_out, _, _ = run_argv(["git", "rev-parse", "--abbrev-ref", "HEAD"], REPO)
    hd_code, hd_out, _, _ = run_argv(["git", "log", "-1", "--format=%h %s"], REPO)
    st_code, st_out, _, _ = run_argv(["git", "status", "--porcelain"], REPO)
    if br_code == 0 and hd_code == 0:
        dirty_n = len([ln for ln in st_out.splitlines() if ln.strip()]) if st_code == 0 else -1
        notes.append(f"git: branch={br_out.strip()} HEAD={hd_out.strip()[:72]} ({dirty_n} uncommitted path(s))")
    else:
        notes.append("git: unavailable")

    ci_skill = REPO / ".claude" / "skills" / "compile-intent"
    notes.append(f".claude/skills/compile-intent: {'present' if ci_skill.exists() else 'absent'}")

    say(f"repo: {REPO}")
    for n in notes:
        say("  " + n)
    for p in problems:
        say("  PROBLEM " + p)
    say("WORTH DRIVING" if not problems else "NOT WORTH DRIVING")
    return not problems


RUNTIME_FEATURES = ('compiler-pipeline', 'planner-handoff', 'task-input-resources', 'generalization-invariants')
OFFLINE_ONTOLOGY_FEATURES = ('ontology-upgrades', 'pinned-engine-o1')
OFFLINE_FILES = ('tools/so_docs.py', 'tools/so_selftest.py', 'validation/held-out/llama-cpp.yaml',
                 'tools/spark_kit/measure.py', 'validation/open-findings.yaml')


def drive(names: list[str], profile: str = 'auto') -> int:
    selected = list(FEATURES) if names == ["all"] else names
    unknown = [n for n in selected if n not in FEATURES]
    if unknown:
        print(f"unknown feature(s): {', '.join(unknown)}. Known: {', '.join(FEATURES)}")
        return 2
    missing = [name for name in OFFLINE_FILES if not (ONTO / name).is_file()]
    if names == ['all'] and (profile == 'runtime' or (profile == 'auto' and missing)):
        selected = list(RUNTIME_FEATURES)
        reason = 'runtime subset: offline ontology files absent in this branch' if missing else 'runtime profile requested'
        for name in OFFLINE_ONTOLOGY_FEATURES:
            print(f'{name}: SKIPPED ({reason})')
    elif profile == 'runtime' and any(name in OFFLINE_ONTOLOGY_FEATURES for name in selected):
        print('Offline ontology features require the full profile.')
        return 2
    if not doctor(quiet=True):
        doctor(quiet=False)
        return 2

    EVIDENCE.mkdir(parents=True, exist_ok=True)
    LOCK.write_text(
        f"pid {os.getpid()}, started {datetime.datetime.now().isoformat(timespec='seconds')}",
        encoding="utf-8",
    )
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    all_ok = True
    try:
        for name in selected:
            out = EVIDENCE / f"{stamp}-{name}"
            out.mkdir(parents=True, exist_ok=True)
            transcript: list[str] = []

            def log(argv: list[str], cwd: pathlib.Path, _t=transcript):
                code, stdout, stderr, secs = run_argv(argv, cwd)
                block = [f"$ (cwd={cwd}) {fmt_cmd(argv)}"]
                if stdout.strip():
                    block.append(stdout.rstrip())
                if stderr.strip():
                    block.append("--- stderr ---")
                    block.append(stderr.rstrip())
                block.append(f"(exit {code}, {secs:.2f}s)\n")
                _t.append("\n".join(block))
                return code, stdout, stderr, secs

            print(f"\n{name}: {FEATURES[name][1]}")
            proof = Proof()
            try:
                if name in OFFLINE_ONTOLOGY_FEATURES and missing:
                    proof.expect("offline ontology files present", False, "missing: " + ", ".join(missing))
                facts = FEATURES[name][0](out, log, proof)
            except Exception as exc:
                facts = {}
                proof.expect("feature drive completed without unhandled exception", False, repr(exc))

            (out / "transcript.txt").write_text("\n".join(transcript), encoding="utf-8", newline="\n")
            summary = {
                "feature": name,
                "held": proof.held,
                "repo": str(REPO),
                "when": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
                "python": sys.version.split()[0],
                "expectations": proof.items,
                "open_items": proof.open_items,
                "facts": facts,
            }
            (out / "summary.json").write_text(
                json.dumps(summary, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
                newline="\n",
            )
            rel_ev = out.relative_to(REPO).as_posix()
            print(f"  {'PROVED' if proof.held else 'NOT PROVED'}; evidence: {rel_ev}")
            all_ok = all_ok and proof.held
    finally:
        if LOCK.exists():
            LOCK.unlink()
    return 0 if all_ok else 1


def cleanup() -> int:
    removed = 0
    if SCRATCH.exists():
        for line in SCRATCH.read_text(encoding="utf-8").splitlines():
            raw = line.strip()
            if not raw:
                continue
            p = pathlib.Path(raw)
            if p.name.startswith("verify-ic-") and p.is_dir():
                try:
                    remove_scratch(p)
                except (OSError, ValueError) as exc:
                    print(f"cleanup failed (tracking retained): {exc}")
                    return 1
                removed += 1
        SCRATCH.unlink()
    lock_removed = False
    if LOCK.exists():
        LOCK.unlink()
        lock_removed = True
    kept = len([p for p in EVIDENCE.iterdir() if p.is_dir()]) if EVIDENCE.exists() else 0
    print(
        f"removed {removed} scratch dir(s)"
        + (" and RUNNING.lock" if lock_removed else " (no active lock)")
        + f"; kept {kept} evidence folder(s) in {EVIDENCE}"
    )
    return 0


def main() -> int:
    for s in (sys.stdout, sys.stderr):
        if hasattr(s, "reconfigure"):
            s.reconfigure(encoding="utf-8", errors="replace")
    args = sys.argv[1:]
    if not args or args[0] in ("-h", "--help"):
        print(__doc__)
        return 0
    if args[0] == "doctor":
        return 0 if doctor() else 2
    if args[0] == "features":
        for name, (_, desc) in FEATURES.items():
            print(f"{name:20} {desc}")
        return 0
    if args[0] == "cleanup":
        return cleanup()
    if args[0] == "drive":
        parser = argparse.ArgumentParser(prog=f"{pathlib.Path(__file__).name} drive")
        parser.add_argument("--profile", choices=("auto", "runtime", "full"), default="auto")
        parser.add_argument("features", nargs="+")
        opts = parser.parse_args(args[1:])
        return drive(opts.features, opts.profile)
    print(__doc__)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
