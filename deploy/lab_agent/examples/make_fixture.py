"""Regenerate tiny, CPU-test-only wire examples from explicit bytes. Never run a GPU job.

From the repository root: python -m deploy.lab_agent.examples.make_fixture [DIRECTORY]
The fixture manifest describes an empty OCI image with no executable.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sys

from jiuwenswarm.lab_agent.assets import canonical_bytes, digest
from jiuwenswarm.lab_agent.policy import Policy


def write(path, value):
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def fixture(root):
    root = Path(root)
    sources = root / "inputs"
    sources.mkdir(parents=True, exist_ok=True)
    at = "2026-01-01T00:00:00Z"
    assets = {}
    for kind, name, data in [
        ("model", "fixture-model.txt", b"Example model identity only; no weights.\n"),
        ("tokenizer", "tokenizer.json", b'{"fixture":true}\n'),
        ("chat_template", "chat-template.txt", b"{{ prompt }}\n"),
        ("corpus", "example-prompts.jsonl", b'{"id":"p1","prompt":"Example ticket"}\n'),
    ]:
        (sources / name).write_bytes(data)
        manifest = {
            "schema": "spark.lab-asset/1",
            "asset_id": f"fixture-{kind}",
            "kind": kind,
            "revision": "1",
            "format": "fixture/1",
            "creator": "jiuwenswarm offline test",
            "created_at": at,
            "source": {"kind": "fixture", "snapshot": "examples/inputs/" + name, "retrieved_at": at},
            "parents": [],
            "transform": None,
            "license": "Apache-2.0",
            "sensitivity": "public",
            "retention": "fixture",
            "files": [{"name": name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}],
            "metadata": {"quantization": "fixture-no-weights"} if kind == "model" else {},
            "selection": {
                "split": "example",
                "ordered_ids": ["p1"],
                "rule": "all in file order",
                "membership_sha256": digest(["p1"]),
                "exclusions": [],
            }
            if kind == "corpus"
            else None,
        }
        write(root / f"{kind}.json", manifest)
        assets[kind] = digest(manifest)
    # Hash a real minimal fixture OCI manifest and a reproducible synthetic git commit
    # object. These exercise pin syntax & identity verification and cannot launch Muse.
    cfg = canonical_bytes(
        {"architecture": "arm64", "os": "linux", "config": {}, "rootfs": {"type": "layers", "diff_ids": []}}
    )
    manifest = canonical_bytes(
        {
            "schemaVersion": 2,
            "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "config": {
                "mediaType": "application/vnd.oci.image.config.v1+json",
                "size": len(cfg),
                "digest": "sha256:" + hashlib.sha256(cfg).hexdigest(),
            },
            "layers": [],
        }
    )
    (sources / "empty-image-config.json").write_bytes(cfg)
    (sources / "empty-image-manifest.json").write_bytes(manifest)
    image = "fixture.invalid/lab/empty@sha256:" + hashlib.sha256(manifest).hexdigest()
    tree = hashlib.sha1(b"tree 0\0").hexdigest()
    commit = (
        f"tree {tree}\nauthor Fixture <offline@example.invalid> 0 +0000\n"
        "committer Fixture <offline@example.invalid> 0 +0000\n\nEmpty test fixture\n"
    ).encode()
    (sources / "empty-commit.txt").write_bytes(commit)
    revision = hashlib.sha1(f"commit {len(commit)}\0".encode() + commit).hexdigest()
    budgets = {
        "queue_s": 60,
        "staging_s": 10,
        "startup_s": 15,
        "case_s": 10,
        "diagnostic_s": 10,
        "total_s": 60,
        "cleanup_s": 5,
        "transfer_s": 30,
        "mem_available_floor_bytes": 1024**3,
        "evidence_bytes": 16 * 1024**2,
        "scratch_bytes": 16 * 1024**2,
    }
    policy = {
        "target": "offline-fixture",
        "policy_id": "offline-smoke-1",
        "limits": budgets.copy(),
        "images": [image],
        "adapters": {"smoke": "1"},
        "grants": {},
        "docker": {
            "owner": "offline-fixture",
            "engine_image": image,
            "client_image": image,
            "model_file": "fixture-model.txt",
            "cpus": 1,
            "memory_bytes": 256 * 1024**2,
            "pids": 32,
            "log_bytes": 1024**2,
            "stop_grace_s": 3,
            "engine_commit": revision,
            "driver_version": "fixture",
            "nsight_version": "fixture",
            "device": 0,
            "gpu_name": "fixture-no-device",
        },
    }
    required = {
        "schema": "spark.lab-request/1",
        "request_id": "demo-request",
        "attempt_id": "demo-attempt-1",
        "idempotency_key": "demo-dispatch-1",
        "target": policy["target"],
        "policy_id": policy["policy_id"],
        "policy_sha256": Policy(policy, None).security_digest(),
        "authorization": "offline-fixture-grant",
        "required_features": ["receipt-ack/1", "owned-docker/1"],
        "arms": [
            {
                "id": "single",
                **{k: assets[k] for k in ("model", "tokenizer", "chat_template")},
                "engine_revision": revision,
                "engine_image": image,
            }
        ],
        "cases": [
            {
                "id": "example-case",
                "arm": "single",
                "adapter": "smoke",
                "version": "1",
                "required": True,
                "config": {"prompt": "Return OK", "expected": "OK", "max_tokens": 4},
                "metrics": ["latency_s", "input_tokens", "output_tokens"],
                "checks": ["exact_text"],
                "artifacts": ["response.json"],
                "scorer_revision": "1",
            }
        ],
        "budgets": budgets,
    }
    contract = {k: required[k] for k in ("schema", "policy_sha256", "cases", "arms", "budgets")}
    package = {
        "contract_sha256": digest(contract),
        "target": required["target"],
        "request_id": required["request_id"],
    }
    (root / "fixture-contract.json").write_bytes(canonical_bytes(contract))
    (root / "fixture-package.json").write_bytes(canonical_bytes(package))
    required.update(contract_sha256=digest(contract), package_sha256=digest(package))
    # Fixture grant is intentionally expired. Tests supply an explicit historical clock.
    policy["grants"]["offline-fixture-grant"] = {
        "request_sha256": digest(required),
        "not_before": at,
        "expires_at": "2026-01-02T00:00:00Z",
    }
    write(root / "policy.json", policy)
    write(root / "request.json", required)
    return required, policy


if __name__ == "__main__":
    fixture(Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parent)
