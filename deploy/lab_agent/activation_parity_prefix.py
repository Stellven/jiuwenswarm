"""Paired greedy verification for an admitted llama-server release."""

import base64
from datetime import datetime, timezone
import fcntl
import hashlib
from http.client import HTTPException
import json
import math
import os
from pathlib import Path
import re
import socket
from statistics import median
import subprocess
import time
from urllib.error import HTTPError
from urllib.request import build_opener, ProxyHandler, Request

from jiuwenswarm.factory import release
from jiuwenswarm.factory.contract import atomic_json
from jiuwenswarm.factory.lab_manager import PAIRED_VERIFICATION_EXTENSION as EXTENSION, admission_problems, paired_stock_arm
from jiuwenswarm.factory.lab_report_markdown import render
from jiuwenswarm.factory.lab_screening import BIT_EXACT, HANDOFF_FIELDS, QUALITY, decode_screen_enabled, gate_policy
from jiuwenswarm.factory.lab_source_models import RESERVED_ARGS

ARTIFACT = "activation-parity-prefix.json"
CHECKS = {"candidate_activation", "candidate_opt_out", "greedy_token_parity", "exact_prefix_reuse"}
METRICS = {
    "client_ttft_ms": ("ms", "client_stream_first_token", "client_request_to_first_token"),
    "warm_decode_tok_s": ("tokens/s", "client_stream_token_arrivals", "first_to_last_token"),
    "bit_exact_parity": ("ratio", "native_response_token_ids", "paired_greedy_completion"),
}
UNIFIED_METRICS = {"client_ttft_ms": "ttft", "warm_decode_tok_s": "decode_rate"}
MAX_WIRE = 1024 * 1024
PROMOTE_WARMED = "promote_warmed_on_smoke_pass"
WARMED_CONTEXT = 4096
WARMED_MIN_PREDICT = 128
WARMED_REPEATS = 3
STOCK_WARMED_CACHE = "factory.lab-stock-warmed-cache/1"


class VerificationError(ValueError):
    def __init__(self, code, message, recipient="lab_manager"):
        super().__init__(message)
        self.diagnostic = dict(code=code, message=message, recipient=recipient)


def _require(condition, message, code="unsupported_benchmark_request"):
    if not condition:
        raise VerificationError(code, message)


def _token_ids(value):
    return isinstance(value, list) and bool(value) and all(type(token) is int and token >= 0 for token in value)


def _fixture(package, *, native=False):
    contract = package["contract"]["document"]
    extension = contract["extensions"][EXTENSION]
    required = {"env_gate", "marker", "pack_sha256"}
    policy_fields = HANDOFF_FIELDS | {"gate_policy"}
    _require(isinstance(extension, dict) and required <= set(extension)
             <= required | policy_fields | {"baseline_image_id", "activity_counter", PROMOTE_WARMED},
             "Expected a gate, activation marker and pack digest")
    _require(all(isinstance(value, str) for key, value in extension.items()
                 if key != PROMOTE_WARMED and key not in HANDOFF_FIELDS),
             "Expected string fixture settings")
    policy = gate_policy(extension)
    policy_declared = bool(policy_fields.intersection(extension))
    _require(type(extension.get(PROMOTE_WARMED, False)) is bool, f"Expected a boolean {PROMOTE_WARMED}")
    _require(re.fullmatch(r"LLAMA_[A-Z0-9_]+", extension["env_gate"])
             and not extension["env_gate"].startswith("LLAMA_ARG_"), "Unsupported feature gate")
    _require(0 < len(extension["marker"]) <= 256 and extension["marker"].isprintable(),
             "Expected a single literal feature-path marker")
    _require(re.fullmatch(r"[0-9a-f]{64}", extension["pack_sha256"]), "Expected a pack SHA-256")
    _require("activity_counter" not in extension or re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", extension["activity_counter"]),
             "Expected a single native activity counter name")
    extras = contract["extensions"]
    _require(not (extras.get("factory.ifbench") or extras.get("factory.lab-loop")),
             "The paired benchmark cannot be combined with other runner settings")

    roles = {arm["role"]: arm["id"] for arm in contract["arms"]}
    task = package["lab_task"]
    stock = "baseline" in roles
    allowed_roles = ({"baseline", "candidate"}, {"candidate"}) if policy_declared else ({"baseline", "candidate"},)
    _require(len(contract["arms"]) == len(roles) and set(roles) in allowed_roles
             and set(task["arms"]) == set(roles.values()), "Expected the sealed Stage 1 arms")
    if stock:
        _require(re.fullmatch(r"sha256:[0-9a-f]{64}", extension.get("baseline_image_id", "")),
                 "The planned baseline requires a stock SHA-256 identity")
    else:
        _require("baseline_image_id" not in extension, "A candidate-only contract cannot pin a stock arm")
    workload = contract["workload"]
    requests = workload["requests"]
    _require(workload["tool"] == "llama-server" and len(requests) == 2,
             "Expected two native llama-server requests in fresh, extended order")
    protocol = contract["measurement"].get("protocol", {})
    _require(protocol.get("repeats", 1) == 1 and protocol.get("order", "sequential") == "sequential"
             and not any(protocol.get(key) for key in ("discard_first_request", "confidence", "quiet"))
             and protocol.get("cold_load", "not_recorded") == "not_recorded",
             "The paired fixture measures one sequential pass after readiness")
    launches = 3 if stock else 2
    if extension.get(PROMOTE_WARMED):
        launches += 2 if native and stock else 1
    _require(contract.get("limits", {}).get("gpu_launches", launches) >= launches
             and task.get("constraints", {}).get("max_gpu_launches", launches) >= launches,
             f"The paired fixture requires a budget of {launches} isolated launches")
    _require(len({request["id"] for request in requests}) == 2, "Expected distinct request IDs")
    for request in requests:
        params = request["params"]
        _require(not (set(request) - {"id", "params"}) and set(params) <= {
            "prompt", "n_predict", "temperature", "seed", "cache_prompt", "stream", "return_tokens",
        }, "Unsupported native completion settings")
        _require(isinstance(params.get("prompt"), str) and 0 < len(params["prompt"]) <= 32768
                 and type(params.get("temperature")) in (int, float) and params["temperature"] == 0
                 and type(params.get("seed")) is int and 0 <= params["seed"] < 2**32 - 1
                 and type(params.get("n_predict")) is int and 2 <= params["n_predict"] <= 256
                 and all(params.get(key, True) is True for key in ("cache_prompt", "stream", "return_tokens")),
                 "Expected bounded greedy requests with streaming, token IDs and slot caching")
    fresh, extended = [request["params"]["prompt"] for request in requests]
    _require(extended.startswith(fresh) and len(extended) > len(fresh), "Expected a strict text prefix")

    request_ids = {request["id"] for request in requests}
    correctness = contract["correctness"]
    reference = correctness.get("reference") or {}
    _require((policy == QUALITY or correctness.get("equivalence") == "bit_exact_tokens")
             and not reference.get("output_sha256"),
             "Expected a Stage 1 contract without a fixed output hash")
    if policy_declared and policy == BIT_EXACT and reference:
        _require(reference.get("arm") == roles.get("baseline", roles["candidate"]),
                 "The Stage 1 exact reference must identify its planned stock or candidate opt-out")
    declared_checks = {check["id"] for check in correctness["checks"]}
    declared_metrics = contract["measurement"]["metrics"]
    for test in task["tests"]:
        check = test.get("check")
        _require(check is None or (check in CHECKS and check in declared_checks), "Unsupported paired check")
        _require(set(test["arms"]) <= set(roles.values())
                 and set(test.get("requests", request_ids)) <= request_ids, "Unknown arm or request")
        _require(check in (None, "greedy_token_parity") or test["arms"] == [roles["candidate"]],
                 "Activation, opt-out and exact-prefix checks apply to the candidate arm")
        for metric in test.get("measure", []):
            _require(metric in METRICS and declared_metrics.get(metric, {}).get("unit") == METRICS[metric][0],
                     f"Unsupported paired metric or unit: {metric}")
            _require(metric != "warm_decode_tok_s" or test.get("requests", [requests[1]["id"]]) == [requests[1]["id"]],
                     "Warm decode measures the extended request")
    return extension, roles, requests


def _non_moe_argv(argv):
    """Keep all launch arguments except the one MoE placement option allowed to differ."""
    common = []
    index = 0
    seen = False
    while index < len(argv):
        arg = argv[index]
        option, equal, value = arg.partition("=")
        index += 1
        if option not in ("--n-cpu-moe", "-ncmoe"):
            common.append(arg)
            continue
        if not equal:
            value = argv[index] if index < len(argv) else ""
            index += 1
        _require(not seen and re.fullmatch(r"[0-9]+", value), "Expected one nonnegative n-cpu-moe value")
        seen = True
    return common


def _admission(package, request_id, extension, roles):
    wrapper = package.get("release") or {}
    document = wrapper.get("document") or {}
    engine, pack = document.get("engine") or {}, document.get("pack") or {}
    code = "pack_or_manifest_mismatch"
    _require(engine.get("manifest") and engine.get("config") and pack.get("members"),
             "Paired verification requires a sealed OCI engine and model pack", code)
    _require(release.digest_of(document) == wrapper.get("digest"),
             "The release document differs from its sealed digest", code)
    try:
        staged = json.loads(Path(os.environ["FACTORY_LAB_RELEASE"]).read_bytes())
        receipt = json.loads(Path(os.environ["FACTORY_LAB_ADMISSION"]).read_bytes())
        view = release.payload_path(os.environ["FACTORY_LAB_PACK_DIR"], directory=True)
        admitted_view = release.payload_path(receipt["pack"]["view"], directory=True)
    except (KeyError, OSError, TypeError, ValueError) as exc:
        raise VerificationError(code, "The staged release, pack or admission is unavailable") from exc
    _require(staged == wrapper and view == admitted_view, "The staged release or pack differs from admission", code)
    problems = admission_problems({"admission": receipt}, package, request_id)
    _require(not problems, "; ".join(problems), code)
    lab_task = package["lab_task"]
    contract = package["contract"]["document"]
    subjects = package["subjects"]
    stock_arm = roles.get("baseline")
    if stock_arm is not None:
        _require(paired_stock_arm(contract, lab_task, subjects) == stock_arm,
                 "The baseline arm must name the contract's pinned stock subject", code)
    candidate_subject = subjects[lab_task["arms"][roles["candidate"]]["subject"]]
    _require(candidate_subject["kind"] == "container_image"
             and candidate_subject["identity"].get("id") in (engine["config"]["digest"], engine["manifest"]["digest"])
             and (not engine.get("build_attempt_id") or candidate_subject.get("build_attempt_id") == engine["build_attempt_id"]),
             "The candidate subject does not identify the sealed engine", code)

    identity = release.pack_identity(pack)
    _require(identity["sha256"] == extension["pack_sha256"], "The fixture pins a different model pack", code)
    members = {member["name"]: member for member in pack["members"]}
    model = identity["first"]
    _require(model in members and model.lower().endswith(".gguf"), "The pack lacks a GGUF entrypoint", code)
    try:
        for name, member in members.items():
            path = release.payload_path(view / name, view)
            with release.open_payload(path) as stream:
                _require(os.fstat(stream.fileno()).st_size == member["size"]
                         and (name != model or stream.read(4) == b"GGUF"), f"Invalid admitted pack member: {name}", code)
                stream.seek(0)
                _require(hashlib.file_digest(stream, "sha256").hexdigest() == member["sha256"],
                         f"Admitted pack member has different bytes: {name}", code)
    except VerificationError:
        raise
    except (OSError, ValueError) as exc:
        raise VerificationError(code, "An admitted pack member could not be read") from exc

    pins = contract.get("subject", {}).get("model", {}).get("files", [])
    for pin in pins:
        member = members.get(pin["name"], {})
        _require(member.get("size") == pin["size"]
                 and (not pin.get("sha256") or member.get("sha256") == pin["sha256"]),
                 f"Pack member differs from contract: {pin['name']}", code)

    _validate_launch(document, lab_task, contract, extension, roles, model)
    return document, identity, receipt.get("admission_id")


def _validate_launch(document, lab_task, contract, extension, roles, model):
    """Check the sealed launch both before screen dispatch and during Agent admission."""
    code = "pack_or_manifest_mismatch"
    stock_arm = roles.get("baseline")
    launch = document.get("launch") or {}
    arms = launch.get("arms") or {}
    _require(launch == release.launch_section(arms) and set(arms) == set(roles.values()),
             "Expected a sealed launch for each arm")
    for arm_id, spec in lab_task["arms"].items():
        _require(not spec.get("args") or spec["args"] == arms[arm_id].get("argv"),
                 "Lab task arguments differ from the sealed launch")
        _require(all(arms[arm_id].get("env", {}).get(key) == value for key, value in spec.get("env", {}).items()),
                 "Lab task environment differs from the sealed launch")
    candidate = arms[roles["candidate"]]
    baseline = arms[stock_arm] if stock_arm is not None else None
    gate_policy(extension, launch=candidate)
    gate = extension["env_gate"]
    _require((baseline is None or baseline.get("env", {}).get(gate) in (None, "0"))
             and candidate.get("env", {}).get(gate) == "1",
             "The sealed launch must enable the gate only on the candidate")

    def common(arm):
        return _non_moe_argv(arm.get("argv", [])), arm.get("mounts", []), arm.get("limits", {}), {
            key: value for key, value in arm.get("env", {}).items() if key != gate
        }

    argv, mounts, limits, env = common(candidate)
    _require(baseline is None or common(baseline) == (argv, mounts, limits, env),
             "Paired launch settings must match apart from the gate and n-cpu-moe")
    workload = contract["workload"]
    _require(not workload.get("argv") or workload["argv"] == (baseline or candidate).get("argv"),
             "Contract and release launch arguments differ")
    _require(not workload.get("env") or all(candidate.get("env", {}).get(key) == value
                                           for key, value in workload["env"].items()),
             "Contract and release launch environment differ")
    _require(mounts == [{"role": "pack", "target": "/pack", "readonly": True}],
             "Expected a single read-only /pack mount")
    _require(set(limits) <= {"memory_bytes", "swap_bytes", "cpus"} and limits.get("swap_bytes", 0) == 0
             and ("swap_bytes" not in limits or "memory_bytes" in limits), "Unsupported paired launch limits")
    _require(type(limits.get("memory_bytes", 1)) is int and limits.get("memory_bytes", 1) > 0
             and type(limits.get("cpus", 1)) in (int, float) and 0 < limits.get("cpus", 1) < math.inf,
             "Expected positive launch limits")
    _require(all(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key) and not key.startswith("LLAMA_ARG_")
                 for key in env), "Launch environment may override sealed server settings")
    # The adapter binds the listener. The sealed argv must bind the admitted entrypoint and one isolated slot.
    expected = {"-m": "{pack}/" + model, "-np": "1"}
    runtime_args = {"-c", "--ctx-size", "-ngl", "--gpu-layers", "--n-gpu-layers"}
    observed = {}
    for index, arg in enumerate(argv):
        option = arg.partition("=")[0]
        if option in expected:
            _require(option == arg and option not in observed and argv[index + 1:index + 2] == [expected[option]],
                     "The sealed launch must use the admitted model and a single slot", code)
            observed[option] = expected[option]
        else:
            _require(option not in RESERVED_ARGS - runtime_args and not arg.startswith(("-m=", "{workload}", "{output}")),
                     f"Unsupported paired launch argument: {option}")
    _require(observed == expected, "The sealed launch must pin the model and single slot", code)
    _require("activity_counter" not in extension or "--no-warmup" in argv,
             "A process-wide activity counter requires --no-warmup")


def _request(http, base, path, payload, observation):
    observation["wire_request"] = payload
    req = Request(base + path, json.dumps(payload).encode(), {"Content-Type": "application/json"})
    try:
        return http.open(req, timeout=120)
    except HTTPError as exc:
        with exc:
            observation["http_status"] = exc.code
            observation["error_body_base64"] = base64.b64encode(exc.read(MAX_WIRE)).decode()
        if exc.code in (404, 405, 501):
            raise VerificationError("missing_engine_hook", f"Engine does not expose {path}", "variant_owner") from exc
        raise


def _tokenize(http, base, prompt, observation):
    with _request(http, base, "/tokenize", {"content": prompt, "add_special": True}, observation) as response:
        observation["http_status"] = response.status
        body = response.read(MAX_WIRE + 1)
    _require(len(body) <= MAX_WIRE, "Tokenization response exceeded capture limit")
    observation["response_body_base64"] = base64.b64encode(body).decode()
    ids = json.loads(body).get("tokens")
    if not _token_ids(ids):
        raise VerificationError("missing_engine_hook", "The tokenize response lacks native IDs", "variant_owner")
    return ids


def _completion(http, base, params, observation):
    observation["events"] = events = []
    start = time.monotonic_ns()
    with _request(http, base, "/completion", params, observation) as response:
        observation["http_status"] = response.status
        size = 0
        while line := response.readline(MAX_WIRE + 1):
            size += len(line)
            if size > MAX_WIRE:
                raise VerificationError("capture_limit", "Completion stream exceeded capture limit")
            elapsed = time.monotonic_ns() - start
            events.append(dict(elapsed_ns=elapsed, wire_base64=base64.b64encode(line).decode()))
    observation["client_completion_ms"] = (time.monotonic_ns() - start) / 1e6
    _parse_completion(params, observation)


def _parse_completion(params, observation):
    """Derive completion evidence from the captured SSE stream, including on report replay."""
    events = observation["events"]
    tokens, arrivals = [], []
    first = final = None
    for event in events:
        line = base64.b64decode(event["wire_base64"])
        if not line.startswith(b"data:") or line[5:].strip() == b"[DONE]":
            continue
        chunk = json.loads(line[5:])
        if final is not None or "error" in chunk:
            raise VerificationError("invalid_completion_stream", "Unexpected SSE event")
        output = chunk.get("tokens", [])
        if output != [] and not _token_ids(output):
            raise VerificationError("missing_engine_hook", "Invalid native completion IDs", "variant_owner")
        if output:
            tokens.extend(output)
            arrivals.extend([event["elapsed_ns"]] * len(output))
            if first is None and chunk.get("content"):
                first = event["elapsed_ns"]
        if chunk.get("stop") is True:
            final = chunk
    observation.update(output_ids=tokens, final=final)
    if not final:
        raise VerificationError("invalid_completion_stream", "Completion stream lacks a terminal event")
    if not tokens or type(final.get("tokens_predicted")) is not int or len(tokens) != final["tokens_predicted"]:
        raise VerificationError("missing_engine_hook", "Completion lacks a full native token trace", "variant_owner")
    if (final.get("truncated") or len(tokens) > params["n_predict"]
            or final.get("tokens_evaluated") != len(params["prompt"]) or final.get("id_slot") != 0):
        raise VerificationError("unsupported_benchmark_request", "Completion changed the prompt, slot or token limit")

    timings = final.get("timings") or {}
    # The final tokens_cached field is the slot population after decode. It is not a cache-hit counter.
    cached = timings.get("cache_n", final.get("prompt_cached", final.get("n_past")))
    observation["cached_prompt_tokens"] = cached
    observation["client_ttft_ms"] = first / 1e6 if first is not None else None
    if len(tokens) > 1 and arrivals[-1] > arrivals[0]:
        observation["warm_decode_tok_s"] = (len(tokens) - 1) * 1e9 / (arrivals[-1] - arrivals[0])
    observation["complete"] = True
    if type(cached) is not int or cached < 0:
        observation["cached_prompt_tokens"] = None
        raise VerificationError("missing_engine_hook", "Completion lacks a prompt-reuse counter", "variant_owner")


def _exercise(port, requests, arm, marker=None, read_logs=None, context=None):
    http = build_opener(ProxyHandler({}))
    base = f"http://127.0.0.1:{port}"
    for request in requests:
        row = dict(request_id=request["id"], tokenize={})
        arm["requests"][request["id"]] = row
        try:
            row["input_ids"] = _tokenize(http, base, request["params"]["prompt"], row["tokenize"])
        except VerificationError as exc:
            row["diagnostic"] = exc.diagnostic
        except (OSError, HTTPException, ValueError, AttributeError) as exc:
            row["diagnostic"] = dict(code="engine_http_error", recipient="variant_owner", message=str(exc))

    fresh, extended = arm["requests"].values()
    if "diagnostic" in fresh or "diagnostic" in extended:
        return
    prefix, followup = fresh["input_ids"], extended["input_ids"]
    if not (len(followup) > len(prefix) and followup[:len(prefix)] == prefix):
        extended["diagnostic"] = dict(code="unsupported_benchmark_request", recipient="lab_manager",
                                      message="The extended prompt does not preserve the exact token prefix")
        return
    if context is not None and any(len(row["input_ids"]) + request["params"]["n_predict"] > context
                                   for request, row in zip(requests, (fresh, extended), strict=True)):
        extended["diagnostic"] = dict(code="warmed_context_exceeded", recipient="lab_manager",
                                      message="The warmed prompts and decode budget must fit the context")
        return

    for request, row in zip(requests, (fresh, extended), strict=True):
        params = dict(request["params"], prompt=row["input_ids"], cache_prompt=True,
                      stream=True, return_tokens=True, id_slot=0)
        if read_logs is not None:
            before = read_logs()
        try:
            _completion(http, base, params, row)
        except VerificationError as exc:
            row["diagnostic"] = exc.diagnostic
        except (OSError, HTTPException, ValueError, AttributeError) as exc:
            row["diagnostic"] = dict(code="engine_http_error", recipient="variant_owner", message=str(exc))
        if read_logs is not None:
            after = read_logs()
            if all(end.startswith(start) for start, end in zip(before, after, strict=True)):
                row["request_logs"] = [end[len(start):] for start, end in zip(before, after, strict=True)]
                row["activation_marker"] = any(marker in log for log in row["request_logs"])


def _proofs(arms, requests, *, gate_policy=BIT_EXACT, baseline=True, strict=False):
    fresh_id, extended_id = [request["id"] for request in requests]
    stock, candidate, off = [arms.get(role, {}).get("requests", {}) for role in ("baseline", "candidate", "opt_out")]
    all_ids = (fresh_id, extended_id)

    def verdict(passed, failed, problem):
        return dict(verdict="pass" if passed else "fail" if failed else "not_run",
                    code="verified" if passed else problem)

    def parity(reference, other, request_id):
        a, b = reference.get(request_id, {}), other.get(request_id, {})
        if not (a.get("complete") and b.get("complete")) or a["input_ids"] != b["input_ids"]:
            return None
        return a["output_ids"] == b["output_ids"]

    exact = gate_policy == BIT_EXACT
    reference = stock if baseline else off
    paired = {request_id: parity(reference, candidate, request_id) if exact else None for request_id in all_ids}
    off_paired = [parity(stock, off, request_id) for request_id in all_ids] if exact and baseline else []
    on_markers = [row.get("activation_marker") for row in candidate.values() if row.get("complete")]
    off_markers = [off.get(request_id, {}).get("activation_marker") for request_id in all_ids]
    candidate_run = arms.get("candidate", {})
    if "activity_counter" in candidate_run:
        activated = (bool(candidate_run.get("activity_witnesses")) and not candidate_run.get("diagnostic")
                     and all(candidate.get(request_id, {}).get("complete") for request_id in all_ids))
    else:
        activated = any(marker is True for marker in on_markers)
        if not strict and candidate_run.get("startup_marker_lines"):
            activated = (not candidate_run.get("diagnostic")
                         and all(candidate.get(request_id, {}).get("complete") for request_id in all_ids))
    stock_marker = arms.get("baseline", {}).get("marker_in_full_log")
    off_marker = arms.get("opt_out", {}).get("marker_in_full_log")
    reuse = {}
    for role, rows in (("baseline", stock), ("candidate", candidate), ("opt_out", off)):
        fresh, extended = (rows.get(request_id, {}) for request_id in all_ids)
        reuse[role] = _prefix_reused(fresh, extended)

    off_complete = all(off.get(request_id, {}).get("complete") for request_id in all_ids)
    checks = {
        "candidate_activation": verdict(activated and (not baseline or stock_marker is False), stock_marker,
                                        "activation_marker_in_stock" if stock_marker else "activation_marker_absent"),
        "candidate_opt_out": verdict(activated and off_complete and off_marker is False
                                     and off_markers == [False, False] and all(off_paired),
                                     off_marker is True or True in off_markers or False in off_paired,
                                     "opt_out_not_verified"),
        "greedy_token_parity": verdict(all(paired.values()), False in paired.values(),
                                      "held_out_quality_required" if not exact else
                                      "greedy_token_mismatch" if False in paired.values() else "greedy_tokens_unproven"),
        "exact_prefix_reuse": verdict(reuse["candidate"], False, "prefix_reuse_unobserved"),
    }
    return checks, paired, reuse


def _decode_screen_proofs(arms, requests):
    """A short or interrupted trace cannot certify the fixed decode window."""
    for role in ("baseline", "candidate", "opt_out"):
        arm = arms.get(role, {})
        _require(arm.get("ready") is True and "diagnostic" not in arm
                 and type(arm.get("marker_in_full_log")) is bool,
                 f"Missing launch or log evidence for {role}", "incomplete_decode_screen")
        for request in requests:
            row = arm.get("requests", {}).get(request["id"], {})
            _require(row.get("complete") is True and "diagnostic" not in row
                     and type(row.get("activation_marker")) is bool
                     and _token_ids(row.get("input_ids")) and _token_ids(row.get("output_ids"))
                     and len(row["output_ids"]) == request["params"]["n_predict"],
                     f"Incomplete decode evidence for {role}/{request['id']}", "incomplete_decode_screen")
    checks, paired, reuse = _proofs(arms, requests, strict=True)
    # Once every arm and log is accounted for, an inert candidate is a definite failure.
    if checks["candidate_activation"]["code"] == "activation_marker_absent":
        checks["candidate_activation"]["verdict"] = "fail"
    return checks, paired, reuse


def _prefix_reused(fresh, extended):
    cached = extended.get("cached_prompt_tokens")
    if not (fresh.get("complete") and extended.get("complete")
            and fresh.get("cached_prompt_tokens") == 0 and type(cached) is int):
        return False
    # A continuation can share generated tokens as well. Attribute every reported
    # cache hit to token IDs from the immediately preceding request in this slot.
    prime = fresh["input_ids"]
    followup = extended["input_ids"]
    previous = prime + fresh["output_ids"]
    return len(prime) <= cached < len(followup) and previous[:cached] == followup[:cached]


def _inspect_image(image_id):
    result = subprocess.run(["docker", "image", "inspect", image_id, "--format", "{{.Id}}"],
                            capture_output=True, text=True, timeout=15)
    _require(result.returncode == 0 and result.stdout.strip() == image_id,
             f"Pinned image unavailable or mismatched: {image_id}", "pack_or_manifest_mismatch")


def _marker_lines(log, marker):
    return [line for line in log.splitlines() if marker in line]


def _activity_witnesses(counter, startup_lines, final_lines):
    pattern = re.compile(rf"(?<!\w){re.escape(counter)}=([0-9]+)(?=\s|$)")

    def samples(lines):
        return ((line, int(match[1])) for line in lines if (match := pattern.search(line)))

    startup_value = max((value for _, value in samples(startup_lines)), default=0)
    return [line for line, value in samples(final_lines) if value > startup_value]


def _run_arms(package, request_id, files, extension, roles, requests, evidence, await_server, launch, load_image,
              prepare_native):
    document, identity, admission_id = _admission(package, request_id, extension, roles)
    engine = document["engine"]
    candidate_image = engine["config"]["digest"]
    baseline_image = extension.get("baseline_image_id")
    evidence.update(pack=identity, admission_id=admission_id, release_digest=package["release"]["digest"],
                    engine_manifest_digest=engine["manifest"]["digest"], launch_digest=document["launch"]["digest"])
    if prepare_native is not None:
        launch = prepare_native(document, baseline_image)
    else:
        if baseline_image is not None:
            _require(baseline_image != candidate_image, "Stock and candidate must identify distinct images")
            _inspect_image(baseline_image)
        load_image(document)
        _inspect_image(candidate_image)

    execution_roles = ("baseline", "candidate", "opt_out") if "baseline" in roles else ("candidate", "opt_out")
    for role in execution_roles:
        baseline = role == "baseline"
        arm_id = roles["baseline" if baseline else "candidate"]
        image_id = baseline_image if baseline else candidate_image
        gate_value = "1" if role == "candidate" else "0"
        overrides = {extension["env_gate"]: gate_value}
        log_path = files / f"llama-server-{role}.log"
        record = dict(arm=arm_id, image_id=image_id, env_override=overrides, requests={}, log=log_path.name)
        evidence["arms"][role] = record
        counter = extension.get("activity_counter")
        if counter:
            record["activity_counter"] = counter

        def benchmark(port, check_alive, read_logs):
            await_server(port, check_alive)
            record["ready"] = True
            if counter or prepare_native is not None:
                record["startup_marker_lines"] = _marker_lines("\n".join(read_logs()), extension["marker"])
            _exercise(port, requests, record, extension["marker"], read_logs)
            return {}

        try:
            _, record["launch"] = launch(document, request_id, None, [], 0, 0, log_path,
                                         arm_name=arm_id, env_override=overrides, pinned_image=image_id,
                                         benchmark=benchmark)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            logs = log_path.read_text(errors="replace") if log_path.is_file() else ""
            if re.search(r"unknown (?:argument|option)|invalid argument:|unrecognized (?:argument|option)", logs, re.I):
                code = "missing_engine_flag"
            else:
                code = "engine_execution_failed"
            record["diagnostic"] = dict(code=code, recipient="variant_owner", message=str(exc))
        if log_path.is_file():
            if "plan_sha256" in evidence:
                raw = log_path.read_bytes()
                record["log_sha256"] = hashlib.sha256(raw).hexdigest()
                log = raw.decode(errors="replace")
            else:
                log = log_path.read_text(errors="replace")
            marker_lines = _marker_lines(log, extension["marker"])
            record["marker_in_full_log"] = bool(marker_lines)
            if counter and "startup_marker_lines" in record:
                record["activity_witnesses"] = _activity_witnesses(counter, record["startup_marker_lines"], marker_lines)
    return document, launch


def _warm_metrics(rows):
    metrics = {}
    for name, read in (
        ("ttft_ms", lambda row: row.get("client_ttft_ms")),
        ("decode_tok_s", lambda row: row.get("warm_decode_tok_s")),
        ("prefill_tok_s", lambda row: (row["final"].get("timings") or {}).get("prompt_per_second")),
    ):
        values = [read(row) for row in rows]
        samples = [value for value in values if type(value) in (int, float) and math.isfinite(value) and value > 0]
        metrics[name] = dict(median=median(samples) if samples else None, sample_count=len(samples))
    return metrics


def _warmed_requests(requests):
    return [dict(request, params=dict(request["params"],
                                     n_predict=max(WARMED_MIN_PREDICT, request["params"]["n_predict"])))
            for request in requests]


def _stock_warmed_identity(document, extension, stock_arm, requests, baseline):
    pack = document["pack"]
    return dict(
        stock_binary_sha256=baseline["launch"]["executable_sha256"],
        model_sha256=next(member["sha256"] for member in pack["members"] if member["name"] == pack["first"]),
        pack_sha256=release.pack_identity(pack)["sha256"],
        context=WARMED_CONTEXT,
        prompt_panel_sha256=release.digest_of(requests),
        request_ids=[row["id"] for row in requests],
        n_predict={row["id"]: row["params"]["n_predict"] for row in _warmed_requests(requests)},
        stock_launch_sha256=release.digest_of(document["launch"]["arms"][stock_arm]),
        disabled_gate=extension["env_gate"], repeats=WARMED_REPEATS, host=socket.gethostname(),
    )


def _stock_cache_entries(path):
    try:
        document = json.loads(path.read_bytes())
        if document["schema"] == STOCK_WARMED_CACHE and isinstance(document["entries"], dict):
            return document["entries"]
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return {}


def _verified_stock_warmed(stock, identity):
    try:
        launch = stock["launch"]
        if not (
            stock["status"] == "completed" and stock["startup_warmup"] is True
            and stock["context"] == identity["context"] and stock["n_predict"] == identity["n_predict"]
            and stock["repeats"] == len(stock["samples"]) == identity["repeats"]
            and launch["execution_mode"] == "native_x86_64" and launch["teardown"] == "reaped"
            and launch["executable_sha256"] == identity["stock_binary_sha256"]
            and stock["peak_memory_boundary"] == "process_rss_hwm"
            and type(stock["peak_memory_bytes"]) is int
            and stock["peak_memory_bytes"] == launch["peak_memory_bytes"] > 0
        ):
            return False
        fresh, extended = [], []
        for sample in stock["samples"]:
            reset = sample["slot_reset"]["response"]
            if reset["id_slot"] != 0 or type(reset["n_erased"]) is not int or reset["n_erased"] < 0:
                return False
            first, second = (sample["requests"][name] for name in identity["request_ids"])
            if any(row.get("diagnostic") for row in (first, second)) or not _prefix_reused(first, second):
                return False
            if any(row["wire_request"]["n_predict"] != identity["n_predict"][row["request_id"]]
                   for row in (first, second)):
                return False
            fresh.append(first)
            extended.append(second)
        return all(stock[key] == (metrics := _warm_metrics(rows))
                   and all(metric["sample_count"] == identity["repeats"] for metric in metrics.values())
                   for key, rows in (("fresh", fresh), ("reused_prefix", extended)))
    except (AttributeError, KeyError, TypeError, ValueError):
        return False


def _load_stock_warmed(path, identity):
    entry = _stock_cache_entries(path).get(release.digest_of(identity))
    try:
        receipt = entry["receipt"]
        if (receipt["identity"] == identity and release.digest_of(receipt) == entry["sha256"]
                and _verified_stock_warmed(receipt["stock"], identity)):
            stock = dict(receipt["stock"])
            stock["source_log"] = stock.pop("log")
            return dict(stock, source_request_id=receipt["request_id"], receipt_sha256=entry["sha256"])
    except (KeyError, TypeError, ValueError):
        pass
    return None


def _save_stock_warmed(path, identity, request_id, stock):
    if not _verified_stock_warmed(stock, identity):
        return
    try:
        receipt = dict(identity=identity, request_id=request_id, stock=stock)
        entry = dict(receipt=receipt, sha256=release.digest_of(receipt))
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.with_name(path.name + ".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            entries = _stock_cache_entries(path)
            entries[release.digest_of(identity)] = entry
            atomic_json(path, dict(schema=STOCK_WARMED_CACHE, entries=entries))
    except (OSError, ValueError):
        pass  # A cache write failure does not invalidate the live measurements.


def _run_warmed(document, request_id, files, extension, arm, requests, record, await_server, launch, *, stock=False):
    requests = _warmed_requests(requests)
    log_path = files / ("llama-server-warmed-stock.log" if stock else "llama-server-warmed.log")
    record.update(arm=arm, context=WARMED_CONTEXT, repeats=WARMED_REPEATS, log=log_path.name,
                  startup_warmup=True, n_predict={request["id"]: request["params"]["n_predict"] for request in requests},
                  samples=[])
    fresh_rows, reused_rows = [], []

    def benchmark(port, check_alive, _read_logs):
        await_server(port, check_alive)
        http = build_opener(ProxyHandler({}))
        base = f"http://127.0.0.1:{port}"
        for repeat in range(WARMED_REPEATS):
            check_alive()
            sample = dict(repeat=repeat + 1, requests={}, slot_reset={})
            record["samples"].append(sample)
            # Reset the slot KV state between pairs while keeping the warmed engine alive.
            with _request(http, base, "/slots/0?action=erase", {}, sample["slot_reset"]) as response:
                sample["slot_reset"]["http_status"] = response.status
                body = response.read(MAX_WIRE + 1)
                _require(len(body) <= MAX_WIRE, "Slot reset response exceeded capture limit", "capture_limit")
                reset = json.loads(body)
            _require(reset.get("id_slot") == 0 and type(reset.get("n_erased")) is int and reset["n_erased"] >= 0,
                     "Engine did not confirm the slot reset", "slot_reset_unconfirmed")
            sample["slot_reset"]["response"] = reset
            _exercise(port, requests, sample, context=WARMED_CONTEXT)
            fresh, extended = (sample["requests"][request["id"]] for request in requests)
            for row in (fresh, extended):
                if diagnostic := row.get("diagnostic"):
                    raise VerificationError(diagnostic["code"], diagnostic["message"], diagnostic["recipient"])
            if fresh["cached_prompt_tokens"] == 0:
                fresh_rows.append(fresh)
            if _prefix_reused(fresh, extended):
                reused_rows.append(extended)
        return {}

    try:
        _, record["launch"] = launch(document, request_id, None, [], 0, 0, log_path,
                                     arm_name=arm, env_override={extension["env_gate"]: "0" if stock else "1"},
                                     pinned_image=(extension["baseline_image_id"] if stock else
                                                   document["engine"]["config"]["digest"]),
                                     benchmark=benchmark, warmed_context=WARMED_CONTEXT)
    except VerificationError as exc:
        record.update(status="failed", diagnostic=exc.diagnostic)
        return
    except (OSError, HTTPException, RuntimeError, TypeError, ValueError, AttributeError, subprocess.SubprocessError) as exc:
        record.update(status="failed", diagnostic=dict(code="warmed_execution_failed", recipient="variant_owner",
                                                       message=str(exc)))
        return

    record["fresh"] = _warm_metrics(fresh_rows)
    record["reused_prefix"] = _warm_metrics(reused_rows)
    boundary = record["launch"]["peak_memory_boundary"]
    peak = record["launch"]["peak_memory_bytes"] if boundary in (
        "container_cgroup_memory_peak", "process_rss_hwm", "nvidia_smi_sampled_process_vram") else None
    record["peak_memory_bytes"] = peak
    record["peak_memory_boundary"] = boundary
    complete = peak is not None and all(
        metric["sample_count"] == WARMED_REPEATS
        for group in (record["fresh"], record["reused_prefix"]) for metric in group.values()
    )
    record["status"] = "completed" if complete else "partial"


def _warmed_section(warmed):
    if "stock" in warmed:
        candidate = {key: value for key, value in warmed.items() if key != "stock"}
        stock = warmed["stock"]
        origin = f'Reused from Lab request {stock["source_request_id"]}. ' if warmed["stock_warmed_reused"] else ""
        return f'Stock. {origin}{_warmed_section(stock)} Candidate. {_warmed_section(candidate)}'
    status = warmed["status"]
    if status == "not_run":
        return "Not run because smoke did not pass."
    if status == "failed":
        return f'Failed ({warmed["diagnostic"]["code"]}). See {ARTIFACT}.'
    lines = [f'{status.title()} after startup warmup with context {warmed["context"]} and '
             f'{warmed["repeats"]} shared-prefix pairs.']
    for label, key in (("Fresh", "fresh"), ("Reused prefix", "reused_prefix")):
        metrics = warmed[key]
        values = []
        for name, unit in (("ttft_ms", "ms TTFT"), ("decode_tok_s", "decode tok/s"), ("prefill_tok_s", "prefill tok/s")):
            value = metrics[name]["median"]
            values.append(f"{value:.2f} {unit}" if value is not None else f"{unit} unavailable")
        lines.append(f'{label} medians: {", ".join(values)}.')
    peak = warmed["peak_memory_bytes"]
    label = {
        "native_x86_64": "Peak process RSS",
        "native_bluezone_cuda": "Peak sampled GPU VRAM",
    }.get(warmed["launch"].get("execution_mode"), "Peak container memory")
    lines.append(f"{label}: {peak} bytes." if peak is not None else f"{label} unavailable.")
    return " ".join(lines)


def _write_report(package, output, evidence, roles, requests, proofs, paired, reuse, started):
    results, checks, not_run, measurements = [], [], [], []
    tests = package["lab_task"]["tests"]
    diagnostic = evidence.get("diagnostic")
    check_failed = any(proof["verdict"] == "fail" for proof in proofs.values())
    arm_error = any("diagnostic" in arm for arm in evidence["arms"].values())
    for test in tests:
        test_id = test["id"]
        missing = []
        for arm in test["arms"]:
            role = next((role for role, name in roles.items() if name == arm), None)
            if check := test.get("check"):
                proof = proofs.get(check)
                if proof and check == "greedy_token_parity" and evidence.get("gate_policy") != QUALITY:
                    values = [paired.get(rid) for rid in test.get("requests", paired)]
                    proof = dict(verdict="fail" if False in values else "pass" if values and all(values) else "not_run",
                                 code="greedy_token_mismatch" if False in values else
                                 "verified" if values and all(values) else "greedy_tokens_unproven")
                detail = proof["code"] if proof else diagnostic["code"]
                checks.append(dict(test_id=test_id, arm=arm, check=check,
                                   verdict=proof["verdict"] if proof else "not_run", detail=f"{detail}. See {ARTIFACT}."))
            for metric in test.get("measure", []):
                implicit_requests = requests[1:] if metric == "warm_decode_tok_s" else requests
                for rid in test.get("requests", [request["id"] for request in implicit_requests]):
                    row = evidence["arms"].get(role, {}).get("requests", {}).get(rid, {})
                    fresh = bool(requests) and requests[0]["id"] == rid
                    value = None
                    if metric == "bit_exact_parity" and paired.get(rid) is not None:
                        value = int(paired[rid])
                    if metric == "client_ttft_ms" and row.get("complete"):
                        if (fresh and row["cached_prompt_tokens"] == 0) or (not fresh and reuse.get(role)):
                            value = row.get(metric)
                    if metric == "warm_decode_tok_s" and not fresh and reuse.get(role):
                        value = row.get(metric)
                    if diagnostic:
                        value = None
                    unit, source, boundary = METRICS.get(metric, ("unit", None, None))
                    measurement = dict(test_id=test_id, arm=arm, workload=f"llama-server:{rid}",
                                       original_metric=metric, unified_metric=UNIFIED_METRICS.get(metric, metric),
                                       value=value, unit=unit,
                                       timing_source=source, boundary=boundary, memory_pool=None,
                                       aggregation="single" if value is not None else None,
                                       sample_count=int(value is not None),
                                       measurement_status="measured" if value is not None else "missing")
                    measurements.append(measurement)
                    if value is None:
                        missing.append(measurement)
                    else:
                        measurement["report_pointer"] = f"/body/results/{len(results)}"
                        results.append(dict(test_id=test_id, arm=arm, request=rid, metric=metric, unit=unit,
                                            value=value, statistic="single", samples=[value]))
        if missing or diagnostic:
            for row in missing:
                row["report_pointer"] = f"/body/not_run/{len(not_run)}"
            not_run.append(dict(test_id=test_id, reason=f"{diagnostic['code'] if diagnostic else 'Measurement unproven'}. See {ARTIFACT}."))

    request_errors = [row["diagnostic"] for arm in evidence["arms"].values()
                      for row in arm["requests"].values() if "diagnostic" in row]
    codes = ([diagnostic["code"]] if diagnostic else [])
    codes.extend(arm["diagnostic"]["code"] for arm in evidence["arms"].values() if "diagnostic" in arm)
    codes.extend(error["code"] for error in request_errors)
    codes.extend(proof["code"] for proof in proofs.values() if proof["verdict"] != "pass")
    candidate_requests = evidence["arms"].get("candidate", {}).get("requests", {})
    if "plan_sha256" not in evidence and reuse.get("candidate"):
        if any(candidate_requests[request["id"]].get("client_ttft_ms") is None for request in requests):
            codes.append("client_ttft_unproven")
        if candidate_requests[requests[1]["id"]].get("warm_decode_tok_s") is None:
            codes.append("warm_decode_unproven")
    outcome = "completed"
    if diagnostic or check_failed or arm_error:
        outcome = "failed"
    elif codes or not_run:
        outcome = "partial"
    if smoke := evidence.get("smoke"):
        warmed = evidence["warmed_benchmark"]
        warmed_arms = [warmed]
        if "stock" in warmed:
            warmed_arms.append(warmed["stock"])
        if smoke["status"] == "failed" or any(row["status"] == "failed" for row in warmed_arms):
            outcome = "failed"
        elif any(row["status"] == "partial" for row in warmed_arms):
            outcome = "partial"
        codes.extend(row.get("diagnostic", {}).get("code", "warmed_measurements_incomplete")
                     for row in warmed_arms if row["status"] in {"partial", "failed"})
    if evidence.get("quality_gate") and outcome == "completed":
        outcome = "partial"
    summary = f"Paired greedy verification {outcome}."
    if "plan_sha256" in evidence:
        summary = (f"Decode screen {outcome} in {evidence['elapsed_ns'] / 1e9:.3f} s. "
                   "A pass can shortlist the candidate. Promotion requires independent acceptance validation.")
    if codes:
        summary += " " + ", ".join(dict.fromkeys(codes)) + "."
    summary += f" Raw evidence is in {ARTIFACT}."
    contract = package["contract"]["document"]
    profile = os.environ.get("FACTORY_LAB_PROFILE") or (contract.get("target") or {}).get("profile") or "spark-gb10"
    host = socket.gethostname()
    setup = dict(profile=profile, runner="spark_command_adapter.py", started_at=started,
                 ended_at=datetime.now(timezone.utc).isoformat())
    report = dict(outcome=outcome, summary=summary, setup=setup, results=results, checks=checks, not_run=not_run,
                  limits=[], sections=dict(setup=f"{host}/{profile}", results=summary,
                                           deviations=", ".join(dict.fromkeys(codes)) or "None."))
    if evidence.get("quality_gate"):
        report["sections"]["quality_gate"] = "Pending held-out non-inferiority evidence (#228)."
        report["limits"].append("Stage 1 screening alone cannot establish model quality non-inferiority.")
    if smoke:
        report["sections"].update(smoke=f'{smoke["status"].title()}. See {ARTIFACT} for Stage 1 evidence.',
                                  warmed_benchmark=_warmed_section(warmed))
        if "stock_warmed_reused" in warmed:
            report["stock_warmed_reused"] = warmed["stock_warmed_reused"]
    files = output / "files"
    _write(files / "measurement-record.json", dict(schema="factory.lab-measurement-record/1", measurements=measurements,
           run_context=dict(model=(evidence.get("pack") or {}).get("first"), hardware=f"{host}/{profile}",
                            target_profile=profile, environment=evidence["execution_mode"],
                            protocol=contract.get("measurement", {}).get("protocol", {}),
                            baseline=roles.get("baseline"), outcome=outcome)))
    references = []
    for path in sorted(files.iterdir()):
        if path.is_file() and path.name != "report.md":
            with path.open("rb") as stream:
                references.append(dict(name=path.name, size=path.stat().st_size,
                                       sha256=hashlib.file_digest(stream, "sha256").hexdigest()))
    readable_report = dict(report, request_id=evidence["request_id"], package_id=package["package_id"],
                           lab_task_id=package["lab_task"]["lab_task_id"], contract=package["contract"], files=references)
    if evidence.get("admission_id"):
        readable_report["admission"] = dict(admission_id=evidence["admission_id"], decision="admitted")
    readable = render(readable_report, package, {})
    (files / "report.md").write_text(readable, encoding="utf-8")
    report["files"] = [dict(name="report.md", media_type="text/markdown")]
    _write(output / "report.json", report)


def _write(path, document):
    path.write_text(json.dumps(document, indent=2, allow_nan=False) + "\n", encoding="utf-8")


def run(package, request_id, output, await_server, launch, load_image, *, prepare_native=None):
    started = datetime.now(timezone.utc).isoformat()
    files = output / "files"
    evidence = dict(schema="factory.lab-activation-parity-prefix/1", request_id=request_id,
                    package_id=package.get("package_id"), contract_sha256=package["contract"].get("sha256"),
                    tests=package["lab_task"]["tests"], arms={},
                    execution_mode="native_x86_64" if prepare_native is not None else "docker_oci")
    roles, requests, proofs, paired, reuse = {}, [], {}, {}, {}
    contract = package["contract"]["document"]
    settings = contract.get("extensions", {}).get(EXTENSION)
    screen = decode_screen_enabled(contract)
    promote = not screen and isinstance(settings, dict) and settings.get(PROMOTE_WARMED) is True
    plan = None
    smoke_start = time.monotonic_ns()
    native = prepare_native is not None
    policy = BIT_EXACT
    policy_declared = False
    pending_stock = None
    try:
        if screen:
            from jiuwenswarm.factory.lab_control import decode_screen
            plan = decode_screen.validate_task(package["lab_task"], contract, evidence["contract_sha256"])
            evidence["plan_sha256"] = plan["plan_sha256"]
        extension, roles, requests = _fixture(package, native=native)
        evidence["fixture"] = extension
        policy_declared = bool((HANDOFF_FIELDS | {"gate_policy"}).intersection(extension))
        policy = gate_policy(extension)
        if policy_declared:
            evidence["gate_policy"] = policy
            if policy == QUALITY:
                evidence["quality_gate"] = dict(status="pending", required="held_out_non_inferiority")
            else:
                evidence["parity_reference"] = "baseline" if "baseline" in roles else "opt_out"
        document, launch = _run_arms(package, request_id, files, extension, roles, requests, evidence, await_server,
                                     launch, load_image, prepare_native)
        candidate_launch = evidence["arms"].get("candidate", {}).get("launch", {})
        if mode := candidate_launch.get("execution_mode"):
            evidence["execution_mode"] = mode
        request_diagnostics = (row["diagnostic"] for arm in evidence["arms"].values()
                               for row in arm["requests"].values() if "diagnostic" in row)
        unsupported = next((item for item in request_diagnostics if item["recipient"] == "lab_manager"), None)
        if unsupported:
            raise VerificationError(unsupported["code"], unsupported["message"])
        for request in requests:
            inputs = {
                tuple(row["input_ids"]) for arm in evidence["arms"].values()
                if "input_ids" in (row := arm["requests"].get(request["id"], {}))
            }
            _require(len(inputs) <= 1, f"Arm tokenization differs for request {request['id']}", "pack_or_manifest_mismatch")
        if screen:
            proofs, paired, reuse = _decode_screen_proofs(evidence["arms"], requests)
        else:
            proofs, paired, reuse = _proofs(evidence["arms"], requests, gate_policy=policy,
                                            baseline="baseline" in roles, strict=policy_declared)
        if policy_declared and not any(test.get("check") == "exact_prefix_reuse"
                                       for test in package["lab_task"]["tests"]):
            proofs.pop("exact_prefix_reuse")
    except VerificationError as exc:
        evidence["diagnostic"] = exc.diagnostic
    except (KeyError, TypeError, AttributeError, ValueError) as exc:
        evidence["diagnostic"] = dict(code="unsupported_benchmark_request", recipient="lab_manager", message=str(exc))
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        evidence["diagnostic"] = dict(code="engine_preparation_failed", recipient="lab_manager", message=str(exc))
    if screen:
        evidence["elapsed_ns"] = time.monotonic_ns() - smoke_start
        if plan and evidence["elapsed_ns"] > plan["decode_screen"]["time_budget_s"] * 1_000_000_000:
            evidence["diagnostic"] = dict(code="decode_screen_timeout", recipient="lab_manager",
                                          message="Decode screen exceeded its sealed time budget")
            proofs, paired, reuse = {}, {}, {}
    evidence.update(checks=proofs, parity_by_request=paired, exact_prefix_reuse_by_arm=reuse)
    if promote:
        if policy_declared:
            required = {"candidate_activation", "candidate_opt_out"}
            if policy == BIT_EXACT:
                required.add("greedy_token_parity")
            if "exact_prefix_reuse" in proofs:
                required.add("exact_prefix_reuse")
        else:
            required = CHECKS if native else ("candidate_activation", "greedy_token_parity")
        smoke_passed = (
            "diagnostic" not in evidence
            and all(proofs.get(check, {}).get("verdict") == "pass" for check in required)
            and proofs["candidate_opt_out"]["verdict"] != "fail"
            and all(arm.get("ready") and "diagnostic" not in arm
                    and all(row.get("complete") and "diagnostic" not in row for row in arm["requests"].values())
                    for arm in evidence["arms"].values())
        )
        evidence["smoke"] = dict(status="passed" if smoke_passed else "failed",
                                 elapsed_ns=time.monotonic_ns() - smoke_start)
        warmed = evidence["warmed_benchmark"] = dict(status="not_run")
        if smoke_passed:
            warm_start = time.monotonic_ns()
            stock, reused = {}, False
            if native and "baseline" in roles:
                baseline = evidence["arms"]["baseline"]
                cache = None
                if baseline["launch"].get("execution_mode") == "native_x86_64":
                    cache = os.environ.get("FACTORY_LAB_STOCK_WARMED_CACHE")
                if cache:
                    cache_path = Path(cache).expanduser()
                    identity = _stock_warmed_identity(document, extension, roles["baseline"], requests, baseline)
                    if cached := _load_stock_warmed(cache_path, identity):
                        stock, reused = cached, True
                if not reused:
                    _run_warmed(document, request_id, files, extension, roles["baseline"], requests, stock,
                                await_server, launch, stock=True)
                    stock["elapsed_ns"] = time.monotonic_ns() - warm_start
                    if cache:
                        pending_stock = (cache_path, identity, request_id, stock)
            candidate_start = time.monotonic_ns()
            _run_warmed(document, request_id, files, extension, roles["candidate"], requests, warmed,
                        await_server, launch)
            if native and "baseline" in roles:
                warmed.update(stock=stock, stock_warmed_reused=reused)
            end = time.monotonic_ns()
            warmed["candidate_elapsed_ns"] = end - candidate_start
            warmed["elapsed_ns"] = end - warm_start
    _write(files / ARTIFACT, evidence)
    if plan and "context" in plan:
        # The LabControl facade also needs the dispatch identity for teardown and history.
        failed = "diagnostic" in evidence or any(row["verdict"] == "fail" for row in proofs.values())
        _write(files / "control-evidence.json", dict(
            schema="factory.lab-control-evidence/1", **plan["context"], plan_sha256=plan["plan_sha256"],
            failure_class="smoke_failed" if failed else "none", readiness="ready", telemetry={}, paired_samples=[],
        ))
    _write_report(package, output, evidence, roles, requests, proofs, paired, reuse, started)
    if pending_stock:
        _save_stock_warmed(*pending_stock)
