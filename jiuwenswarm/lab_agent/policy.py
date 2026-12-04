"""Operator policy for spark.lab-request/1. Only operator-issued grants authorize work."""

from __future__ import annotations

from datetime import datetime
import hashlib
from pathlib import Path
import re
import shutil
import time

from .assets import canonical_bytes, digest, exact, instant, require, sha, text_field, valid_id
from . import gsm8k, probe_contract
from .evidence import model_report_reserve


VERSION = "spark.lab-request/1"
FEATURES = frozenset(
    ("asset-manifest/1", "receipt-ack/1", "event-replay/1", "owned-docker/1", "separate-diagnostics/1")
)
BUDGETS = (
    "queue_s",
    "staging_s",
    "startup_s",
    "case_s",
    "diagnostic_s",
    "total_s",
    "cleanup_s",
    "transfer_s",
    "mem_available_floor_bytes",
    "evidence_bytes",
    "scratch_bytes",
)
IMAGE = re.compile(r"(?=[a-z0-9])[a-z0-9._:-]+(?:/[a-z0-9][a-z0-9_.-]*)+@sha256:[0-9a-f]{64}")
COMMIT = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")


def pinned_image(value):
    return isinstance(value, str) and IMAGE.fullmatch(value) is not None


def asset_digests(request):
    keys = set()
    for arm in request["arms"]:
        if "input" in arm:
            keys.add(arm["input"])
        else:
            keys.update(arm[k] for k in ("model", "tokenizer", "chat_template"))
    for case in request["cases"]:
        if case.get("dataset"):
            keys.add(case["dataset"])
        if case["adapter"] == "llama-benchy":
            keys.add(case["config"]["corpus"])
    return sorted(keys)


def _unique_strings(value, name):
    require(
        isinstance(value, list)
        and len(value) <= 256
        and all(text_field(x, 160) for x in value)
        and len(value) == len(set(value)),
        f"Invalid or duplicate {name}",
    )
    return set(value)


class Policy:
    """The config is private, operator-owned host configuration, never request input."""

    def __init__(self, config, cache):
        self.config = config
        self.cache = cache

    def security_digest(self):
        # Excludes rotating grants and transport credentials. Tool implementation
        # identity is part of the policy so a grant cannot survive a scorer change.
        identity = {
            k: self.config[k] for k in ("target", "policy_id", "limits", "images", "adapters", "docker")
        }
        identity["adapter_source_sha256"] = self.scorer_digest()
        return digest(identity)

    def scorer_digest(self):
        files = ("adapters.py", "gsm8k.py", "token_evidence.py")
        if self.config["docker"].get("mode") == probe_contract.MODE:
            files = ("probe_contract.py", "docker_probe.py")
        return digest(
            {name: hashlib.sha256(Path(__file__).with_name(name).read_bytes()).hexdigest() for name in files}
        )

    def retry_of(self, request):
        return self.config["grants"][request["authorization"]].get("retry_of")

    def capabilities(self, catalog, *, ready=True, reason=None):
        visible = {}
        enabled = self.config["adapters"]
        for key, spec in catalog.items():
            permitted = enabled.get(key) == spec["version"]
            visible[key] = {**spec, "available": bool(spec["available"] and permitted)}
            if not permitted:
                visible[key]["reason"] = "Disabled or version unpinned by operator"
        for key, missing in (
            ("gsm8k", "pinned GSM8K runner, dataset, scorer and image binding"),
            ("ruler", "pinned RULER runner, corpus, context ranges and image binding"),
            ("infer-check", "pinned infer-check runner and deterministic scoring contract"),
            ("token-probability", "paired reference/candidate token-alignment protocol"),
            ("ncu", "registered Nsight Compute adapter and operator-authorized counter access"),
        ):
            visible.setdefault(key, {"version": None, "available": False, "reason": "Missing " + missing})
        caps = {
            "schema": "spark.lab-capabilities/1",
            "request_schema": VERSION,
            "report_schema": "spark-agent.report/1",
            "features": sorted(FEATURES),
            "target": self.config["target"],
            "policy_id": self.config["policy_id"],
            "policy_sha256": self.security_digest(),
            "adapter_source_sha256": self.scorer_digest(),
            "limits": self.config["limits"],
            "allowed_images": self.config["images"],
            "permitted_engine_commit": self.config["docker"].get("engine_commit"),
            "configured_target": {
                k: self.config["docker"].get(k)
                for k in (
                    "gpu_name",
                    "device",
                    "driver_version",
                    "engine_image",
                    "client_image",
                    "profile_image",
                    "model_file",
                    "nsight_version",
                )
            },
            "engine_constraints": {
                "os": "linux",
                "architecture": "arm64",
                "format": "GGUF",
                "context_tokens": 8192,
                "simultaneous_slots": 1,
                "arms_per_attempt": 1,
                "model_compatibility": "requires approved model manifest and pinned engine build",
            },
            "arm_inputs": ["model", "tokenizer", "chat_template"],
            "asset_schema": "spark.lab-asset/1",
            "adapter_capabilities": visible,
            "ready": bool(ready),
            "readiness_reason": reason,
            "cache_free_bytes": shutil.disk_usage(self.cache.root).free,
        }
        if self.config["docker"].get("mode") == probe_contract.MODE:
            caps["configured_target"] = {
                "mode": probe_contract.MODE,
                "engine_image": self.config["docker"]["engine_image"],
            }
            caps["engine_constraints"] = {
                "os": "linux",
                "architecture": probe_contract.probe_architecture(self.config["docker"]),
                "gpus": 0,
                "arms_per_attempt": 1,
            }
            caps["arm_inputs"] = ["input"]
        return caps

    def validate(self, request, catalog, *, now=None):
        from .adapters import validate_case

        exact(
            request,
            "schema request_id attempt_id idempotency_key target policy_id policy_sha256 "
            "authorization required_features arms cases budgets contract_sha256 package_sha256",
            "request",
        )
        require(request["schema"] == VERSION, "Unsupported request version")
        require(len(canonical_bytes(request)) <= 1024 * 1024, "Request exceeds admission limit")
        for field in ("request_id", "attempt_id", "idempotency_key", "target", "policy_id", "authorization"):
            require(valid_id(request[field]), f"Invalid {field}")
        for field in ("policy_sha256", "contract_sha256", "package_sha256"):
            require(sha(request[field]), f"Invalid {field}")
        cfg = self.config
        require(
            request["target"] == cfg["target"]
            and request["policy_id"] == cfg["policy_id"]
            and request["policy_sha256"] == self.security_digest(),
            "Target or policy pin mismatch",
        )
        require(
            _unique_strings(request["required_features"], "required_features") <= FEATURES,
            "Unknown mandatory feature",
        )
        limits = request["budgets"]
        exact(limits, " ".join(BUDGETS), "budgets")
        for key in BUDGETS:
            value, bound = limits[key], cfg["limits"][key]
            require(
                type(value) is int and type(bound) is int and 0 < value < 2**63 and bound > 0,
                f"Invalid budget: {key}",
            )
            within = value >= bound if key == "mem_available_floor_bytes" else value <= bound
            require(within, f"Budget exceeds operator policy: {key}")
        require(limits["scratch_bytes"] >= 6 * 1024**2, "Scratch budget below isolated tmpfs minimum")
        grant = cfg["grants"].get(request["authorization"])
        require(isinstance(grant, dict), "No operator grant")
        exact(grant, "request_sha256 not_before expires_at", "grant", ("retry_of",))
        require(grant["request_sha256"] == digest(request), "No approval for exact request")
        timestamp = time.time() if now is None else now.timestamp() if isinstance(now, datetime) else now
        require(
            instant(grant["not_before"]) <= timestamp
            and timestamp + limits["total_s"] <= instant(grant["expires_at"]),
            "Approval window does not cover execution",
        )
        if "retry_of" in grant:
            require(
                valid_id(grant["retry_of"]) and grant["retry_of"] != request["attempt_id"],
                "Invalid retry grant",
            )
        arms = request["arms"]
        # v1 reserves one GPU and starts one engine per attempt (plus explicitly requested capture).
        require(isinstance(arms, list) and len(arms) == 1, "One engine arm per attempt supported")
        arm = arms[0]
        if cfg["docker"].get("mode") == probe_contract.MODE:
            from .docker_probe import FILE_CAP

            require(limits["evidence_bytes"] >= 4 * FILE_CAP, "Insufficient infrastructure probe evidence budget")
            exact(arm, "id engine_image input", "infrastructure arm")
            image = arm["engine_image"]
            require(
                valid_id(arm["id"])
                and (pinned_image(image) or probe_contract.local_image_id(image))
                and image == cfg["docker"]["engine_image"]
                and image in cfg["images"],
                "Unapproved infrastructure image or invalid arm",
            )
            spec = catalog.get(probe_contract.ADAPTER, {})
            require(
                cfg["adapters"] == {probe_contract.ADAPTER: probe_contract.VERSION}
                and spec.get("available")
                and spec.get("version") == probe_contract.VERSION
                and isinstance(request["cases"], list)
                and len(request["cases"]) == 1,
                "One enabled infrastructure probe is required",
            )
            case = request["cases"][0]
            require(
                isinstance(case, dict) and case.get("arm") == arm["id"], "Unknown infrastructure probe arm"
            )
            probe_contract.validate_probe_case(case)
            require(sha(arm["input"]), "Invalid infrastructure input digest")
            doc = self.cache.manifest(arm["input"])
            require(
                doc["kind"] == "dataset" and doc["files"] == [probe_contract.INPUT_FILE],
                "Infrastructure probe requires the registered, verified input",
            )
            return
        exact(arm, "id model tokenizer chat_template engine_image engine_revision", "arm")
        require(
            valid_id(arm["id"])
            and pinned_image(arm["engine_image"])
            and arm["engine_image"] in cfg["images"]
            and arm["engine_image"] == cfg["docker"]["engine_image"],
            "Unapproved engine image or invalid arm",
        )
        require(
            isinstance(arm["engine_revision"], str)
            and COMMIT.fullmatch(arm["engine_revision"])
            and arm["engine_revision"] == cfg["docker"]["engine_commit"],
            "Engine source pin mismatch",
        )
        require(
            pinned_image(cfg["docker"]["client_image"]) and cfg["docker"]["client_image"] in cfg["images"],
            "Client image missing from operator allowlist",
        )
        arm_files = {}
        for kind in ("model", "tokenizer", "chat_template"):
            require(sha(arm[kind]), f"Invalid {kind} asset")
            doc = self.cache.manifest(arm[kind])
            require(doc["kind"] == kind, f"Invalid {kind} asset")
            arm_files[kind] = {r["name"] for r in doc["files"]}
        require(cfg["docker"]["model_file"] in arm_files["model"], "Pinned engine model entry absent")
        require(len(arm_files["chat_template"]) == 1, "Engine requires a single chat template file")
        cases = request["cases"]
        require(isinstance(cases, list) and 0 < len(cases) <= 64, "Expected one to 64 cases")
        seen = set()
        for index, case in enumerate(cases):
            exact(
                case,
                "id arm adapter version required config metrics checks artifacts scorer_revision",
                "case",
                ("dataset",),
            )
            require(
                valid_id(case["id"]) and case["id"] not in seen and case["arm"] == arm["id"],
                "Duplicate case or unknown arm",
            )
            seen.add(case["id"])
            adapter = case["adapter"]
            require(
                valid_id(adapter) and isinstance(case["version"], str) and type(case["required"]) is bool,
                "Invalid adapter declaration",
            )
            if adapter == "nsys":
                require(index == len(cases) - 1, "Only one final diagnostic pass is supported")
                profile_image = cfg["docker"].get("profile_image")
                require(
                    pinned_image(profile_image) and profile_image in cfg["images"],
                    "Profiler image missing from operator allowlist",
                )
            spec = catalog.get(adapter, {})
            require(
                spec.get("available")
                and spec.get("version") == case["version"] == cfg["adapters"].get(adapter),
                f"Unavailable adapter/version: {adapter}",
            )
            for key in ("metrics", "checks", "artifacts"):
                requested = _unique_strings(case[key], key)
                require(requested <= set(spec[key]), f"Unsupported {adapter} {key}")
            require(
                case["scorer_revision"] == (spec["version"] if case["checks"] else None),
                "Incompatible scorer revision",
            )
            require(isinstance(case["config"], dict), "Invalid adapter parameters")
            validate_case(case)
            if adapter == "llama-benchy":
                corpus = case["config"]["corpus"]
                require(sha(corpus), "Invalid benchmark corpus")
                corpus_manifest = self.cache.manifest(corpus)
                require(
                    corpus_manifest["kind"] in ("corpus", "dataset") and len(corpus_manifest["files"]) == 1,
                    "Benchmark requires a single staged corpus file",
                )
                require(
                    "tokenizer.json" in arm_files["tokenizer"], "Benchmark requires staged tokenizer.json"
                )
                require(case.get("dataset", corpus) == corpus, "Inconsistent corpus identities")
            elif adapter == "gsm8k":
                key = case["dataset"]
                gsm8k.validate_dataset(self.cache.manifest(key), self.cache.path(key), case["config"])
            elif "dataset" in case:
                raise ValueError("This adapter does not consume a dataset")
        require(
            limits["evidence_bytes"] > model_report_reserve(cases),
            "Evidence budget leaves no room for model output and its sealed report",
        )
