#!/usr/bin/env python3
"""Deterministic zero-dependency IFBench ``.toml`` harness probe for Stage-0.

Uses Python 3.11+ stdlib ``tomllib`` to parse ``benchmarks/ifbench/configs/*.toml``
into a normalized, JSON-safe, host-path-free ``harness`` object for ``stage0.plan/1``
(``system_facts.harness``) and cross-source conflict detection against catalog ``target.yaml`` specs.
"""
from __future__ import annotations

import argparse
import datetime
import json
import math
import pathlib
import re
import sys
import tomllib
from typing import Any

TOOLS_DIR = pathlib.Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import so_security  # noqa: E402

_QUALITY_TASK_HINTS = ("gsm8k", "ruler", "mmlu", "hellaswag", "arc", "humaneval")
_PP_TG_NAME_RE = re.compile(r"^pp(\d+)_tg(\d+)(?:_|$)", re.IGNORECASE)


class HarnessProbeError(ValueError):
    """Raised when a benchmark harness TOML file cannot be read or parsed."""


def _json_safe(value: Any, *, field: str, config_name: str) -> Any:
    """Normalize TOML values into strict JSON-safe scalars; reject NaN/Inf."""
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise HarnessProbeError(f"non-finite float in {config_name} field '{field}'")
        return value
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return value.isoformat()
    if isinstance(value, list):
        return [_json_safe(v, field=f"{field}[{i}]", config_name=config_name) for i, v in enumerate(value)]
    if isinstance(value, dict):
        return {str(k): _json_safe(v, field=f"{field}.{k}", config_name=config_name) for k, v in value.items()}
    raise HarnessProbeError(f"unsupported TOML value type {type(value).__name__} in {config_name} field '{field}'")


def _pos_int(raw: str) -> int | None:
    try:
        n = int(raw)
    except ValueError:
        return None
    return n if n > 0 else None


def _flag_int(argv: list[str], *flags: str) -> int | None:
    for i, tok in enumerate(argv):
        if tok in flags and i + 1 < len(argv):
            return _pos_int(argv[i + 1])
        for fl in flags:
            if tok.startswith(fl + "="):
                return _pos_int(tok.split("=", 1)[1])
    return None


def _cmd_int(cmd: str, *flags: str) -> int | None:
    for flag in flags:
        m = re.search(rf"(?:^|\s){re.escape(flag)}(?:\s+|=)(\d+)\b", cmd)
        if m:
            n = int(m.group(1))
            if n > 0:
                return n
    return None


def _active_set_name(sets: dict[str, dict[str, Any]], preferred: str = "compact") -> str | None:
    if preferred in sets:
        return preferred
    return next(iter(sets.keys()), None)


def quality_tasks_for_set(harness: dict[str, Any], set_name: str | None = None) -> list[str]:
    """Return quality/determinism/token_probs tasks scoped to ``sets.<set_name>``.

    Reads ``all_quality_tasks`` (never pre-scoped ``quality_tasks``) so switching to non-default
    sets like ``smoke`` or ``baseline`` retains their tasks, and respects explicit ``benchmarks = []``
    (e.g. ``profile`` / ``probe`` sets) by returning ``[]``.
    """
    source = harness.get("all_quality_tasks")
    all_q = list(source) if isinstance(source, list) else list(harness.get("quality_tasks") or [])
    sets = harness.get("sets") or {}
    preferred = set_name if set_name is not None else str(harness.get("default_set") or "compact")
    active = preferred if preferred in sets else (_active_set_name(sets, "compact") if set_name is None else None)
    if active is None:
        return all_q
    scfg = sets.get(active) or {}
    raw_members = scfg.get("benchmarks")
    if raw_members is None:
        return all_q
    members = set(raw_members)
    return [t for t in all_q if t in members]


def _parse_benchmark_entry(bname: str, bcfg: dict[str, Any]) -> dict[str, Any]:
    cmd = str(bcfg.get("command") or "")
    low_name = bname.lower()
    low_cmd = cmd.lower()
    prompt_tokens = _cmd_int(cmd, "--prompt-tokens", "--pp")
    max_tokens = _cmd_int(cmd, "--max-tokens", "--tg")
    if max_tokens is None:
        m_gen = re.search(r"max_gen_toks=(\d+)", cmd)
        max_tokens = _pos_int(m_gen.group(1)) if m_gen else None
    m_pptg = _PP_TG_NAME_RE.match(low_name)
    tokens_inferred = False
    if m_pptg:
        if prompt_tokens is None:
            prompt_tokens = _pos_int(m_pptg.group(1))
            tokens_inferred = prompt_tokens is not None
        if max_tokens is None:
            max_tokens = _pos_int(m_pptg.group(2))
            tokens_inferred = tokens_inferred or (max_tokens is not None)

    repeats = _cmd_int(cmd, "--repeats", "--runs")
    limit = _cmd_int(cmd, "--limit")
    fewshot = _cmd_int(cmd, "--num_fewshot")
    prompt_cache = bcfg.get("prompt_cache")
    if prompt_cache is None and "--no-cache" in low_cmd:
        prompt_cache = "off"

    if "performance" in low_cmd or "llama-benchy" in low_cmd or m_pptg or "benchy" in low_name:
        task_type = "performance"
    elif any(h in low_name or h in low_cmd for h in ("infer_check", "determinism")):
        task_type = "determinism"
    elif any(h in low_name or h in low_cmd for h in _QUALITY_TASK_HINTS):
        task_type = "quality"
    else:
        task_type = "other"

    return {
        "name": bname,
        "task_type": task_type,
        "prompt_tokens": prompt_tokens,
        "max_tokens": max_tokens,
        "repeats": repeats,
        "prompt_cache": prompt_cache,
        "timeout_min": bcfg.get("timeout_min"),
        **({"tokens_from_name": True} if tokens_inferred else {}),
        **({"limit": limit} if limit is not None else {}),
        **({"num_fewshot": fewshot} if fewshot is not None else {}),
    }


def _parse_sets(doc: dict[str, Any], config_name: str) -> dict[str, dict[str, Any]]:
    sets_raw = doc.get("sets")
    if sets_raw is not None and not isinstance(sets_raw, dict):
        raise HarnessProbeError(f"[sets] in {config_name} must be a table")
    sets: dict[str, dict[str, Any]] = {}
    for sname, scfg in (sets_raw or {}).items():
        if not isinstance(scfg, dict):
            raise HarnessProbeError(f"[sets.{sname}] in {config_name} must be a table")
        if "benchmarks" not in scfg or scfg["benchmarks"] is None:
            b_clean: list[str] | None = None
        elif isinstance(scfg["benchmarks"], list) and all(isinstance(x, str) for x in scfg["benchmarks"]):
            b_clean = list(scfg["benchmarks"])
        else:
            raise HarnessProbeError(f"[sets.{sname}].benchmarks in {config_name} must be a list of strings")
        sets[sname] = {
            "benchmarks": b_clean,
            **({"time_budget_min": scfg["time_budget_min"]} if "time_budget_min" in scfg else {}),
            **({"profile": bool(scfg["profile"])} if "profile" in scfg else {}),
            **({"probe_only": bool(scfg["probe_only"])} if "probe_only" in scfg else {}),
        }
    return sets


def parse_ifbench_toml(text: str, *, config_name: str) -> dict[str, Any]:
    """Parse raw IFBench TOML string into a normalized ``stage0.plan/1`` ``harness`` block."""
    try:
        raw_doc = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise HarnessProbeError(f"invalid TOML in {config_name}: {exc}") from None
    if not isinstance(raw_doc, dict):
        raise HarnessProbeError(f"TOML root in {config_name} must be a table")
    doc = _json_safe(raw_doc, field="(root)", config_name=config_name)

    srv = doc.get("server") if isinstance(doc.get("server"), dict) else {}
    cmd_list = [str(x) for x in (srv.get("command") or [])] if isinstance(srv.get("command"), list) else []
    server_info = {
        "engine_name": str(srv.get("engine_name") or ""),
        "model_alias": str(srv.get("model") or ""),
        "context_length": _flag_int(cmd_list, "-c", "--ctx-size"),
        "batch_size": _flag_int(cmd_list, "-b", "--batch-size"),
        "ubatch_size": _flag_int(cmd_list, "-ub", "--ubatch-size"),
        "parallel": _flag_int(cmd_list, "-np", "--parallel"),
        "threads": _flag_int(cmd_list, "-t", "--threads"),
        "threads_batch": _flag_int(cmd_list, "-tb", "--threads-batch"),
        "cpu_moe": "--cpu-moe" in cmd_list,
        "jinja": "--jinja" in cmd_list,
        "metrics": "--metrics" in cmd_list,
        "slots": "--slots" in cmd_list,
        "ready_timeout_s": srv.get("ready_timeout_s"),
    }
    gen = doc.get("generation") if isinstance(doc.get("generation"), dict) else {}
    benchmarks_raw = doc.get("benchmarks") if isinstance(doc.get("benchmarks"), dict) else {}
    benchmarks: dict[str, dict[str, Any]] = {}
    perf_entries: list[dict[str, Any]] = []
    all_quality_tasks: list[str] = []
    for bname, bcfg in benchmarks_raw.items():
        if not isinstance(bcfg, dict):
            continue
        entry = _parse_benchmark_entry(bname, bcfg)
        benchmarks[bname] = entry
        if entry["task_type"] == "performance" and "warmup" not in bname.lower():
            perf_entries.append(entry)
        elif entry["task_type"] in ("quality", "determinism"):
            all_quality_tasks.append(bname)

    token_probs: dict[str, Any] | None = None
    if isinstance(doc.get("token_probs"), dict):
        tp = doc["token_probs"]
        all_quality_tasks.append("token_probs")
        token_probs = {"n_prompts": tp.get("n_prompts"), "n_tokens": tp.get("n_tokens"), "top_k": tp.get("top_k")}

    sets = _parse_sets(doc, config_name)
    default_set = _active_set_name(sets, "compact")
    primary_perf: dict[str, Any] | None = None
    if default_set and perf_entries:
        members = sets[default_set]["benchmarks"]
        if isinstance(members, list):
            mset = set(members)
            primary_perf = next((e for e in perf_entries if e["name"] in mset), None)
    if primary_perf is None and perf_entries:
        primary_perf = perf_entries[0]

    assets_raw = doc.get("assets") if isinstance(doc.get("assets"), dict) else {}
    assets = {
        aname: {
            **({"size": acfg["size"]} if "size" in acfg else {}),
            **({"sha256": acfg["sha256"]} if "sha256" in acfg else {}),
        }
        for aname, acfg in assets_raw.items() if isinstance(acfg, dict)
    }

    out = {
        "config_name": pathlib.Path(config_name).name,
        "format": "ifbench.toml",
        "sha256": so_security.lf_sha256_text(text),
        "sample_interval_s": doc.get("sample_interval_s"),
        "default_set": default_set,
        "server": server_info,
        "generation": {"temperature": gen.get("temperature"), "seed": gen.get("seed")},
        "primary_perf": primary_perf,
        "benchmarks": benchmarks,
        "all_quality_tasks": all_quality_tasks,
        "quality_tasks": [],
        **({"token_probs": token_probs} if token_probs else {}),
        "sets": sets,
        "assets": assets,
    }
    out["quality_tasks"] = quality_tasks_for_set(out, default_set)
    return so_security.scrub_host_info(out)


def probe_ifbench_file(path: pathlib.Path) -> dict[str, Any]:
    p = pathlib.Path(path)
    if not p.is_file():
        raise HarnessProbeError(f"harness config not found: {p.name}")
    try:
        text = p.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise HarnessProbeError(f"unable to read harness config {p.name}: {exc}") from None
    return parse_ifbench_toml(text, config_name=p.name)


def discover_ifbench_configs(repo_or_onto: pathlib.Path) -> list[dict[str, Any]]:
    """Discover and parse all ``benchmarks/ifbench/configs/*.toml`` relative to a repo or ontology root."""
    base = pathlib.Path(repo_or_onto).resolve()
    candidates = [base / "benchmarks" / "ifbench" / "configs", base.parent / "benchmarks" / "ifbench" / "configs"]
    cfg_dir = next((d for d in candidates if d.is_dir()), None)
    if cfg_dir is None:
        return []
    out: list[dict[str, Any]] = []
    for p in sorted(cfg_dir.glob("*.toml")):
        try:
            out.append(probe_ifbench_file(p))
        except HarnessProbeError:
            continue
    return out


def format_perf_details(perf: dict[str, Any], *, include_prompt: bool = True, include_gen: bool = True) -> str:
    """Format non-None performance benchmark fields without ever emitting literal 'None'."""
    bits: list[str] = []
    if include_prompt and perf.get("prompt_tokens") is not None:
        bits.append(f"prompt={perf['prompt_tokens']} tok")
    if include_gen and perf.get("max_tokens") is not None:
        bits.append(f"gen={perf['max_tokens']} tok")
    if perf.get("repeats") is not None:
        bits.append(f"repeats={perf['repeats']}")
    if perf.get("prompt_cache") is not None:
        bits.append(f"prompt_cache={perf['prompt_cache']}")
    return ", ".join(bits) if bits else "harness defaults"


def format_harness_workload(harness: dict[str, Any], *, set_name: str | None = None) -> str:
    """Render a deterministic, human-readable workload summary string from a parsed IFBench harness."""
    srv = harness.get("server") or {}
    gen = harness.get("generation") or {}
    perf = harness.get("primary_perf") or {}
    eff_set = set_name if set_name is not None else (harness.get("default_set") or "compact")
    parts = [f"IFBench ({harness['config_name']}, set={eff_set})"]
    if srv.get("context_length"):
        parts.append(f"ctx={srv['context_length']}")
    if srv.get("parallel"):
        parts.append(f"np={srv['parallel']}")
    if gen.get("temperature") == 0:
        parts.append("greedy (temperature=0)")
    if gen.get("seed") is not None:
        parts.append(f"seed {gen['seed']}")
    if perf:
        parts.append(f"perf={perf['name']} ({format_perf_details(perf)})")
    qtasks = quality_tasks_for_set(harness, eff_set)
    if qtasks:
        parts.append("quality=[" + ", ".join(qtasks) + "]")
    return "; ".join(parts) + "."


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="so_probe_harness.py", description="Zero-dep IFBench TOML harness probe.")
    ap.add_argument("toml_path", help="Path to an IFBench .toml configuration file.")
    ap.add_argument("--out", default=None)
    args = ap.parse_args(argv)
    try:
        res = probe_ifbench_file(pathlib.Path(args.toml_path))
    except HarnessProbeError as exc:
        print(f"[HARNESS-PROBE-ERROR] {so_security.scrub_text(str(exc))}", file=sys.stderr)
        return 1
    text = json.dumps(res, indent=2, ensure_ascii=False) + "\n"
    if args.out:
        out_p = pathlib.Path(args.out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(text, encoding="utf-8", newline="\n")
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
