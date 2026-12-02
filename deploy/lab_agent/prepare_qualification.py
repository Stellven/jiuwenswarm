"""Compose an unapproved Qwen2.5-1.5B request from operator/manifests on disk.

Only reads metadata and emits a proposal. No grant creation, submission,
weights access, job reservation, image pulls, or access to Docker.
"""

import argparse
import hashlib
import json
from pathlib import Path

from jiuwenswarm.lab_agent.adapters import catalog, validate_case
from jiuwenswarm.lab_agent.assets import digest, require, valid_id, validate_manifest
from jiuwenswarm.lab_agent.policy import Policy, pinned_image


def load(path):
    with Path(path).open("rb") as stream:
        raw = stream.read(4 * 1024**2 + 1)
    require(len(raw) <= 4 * 1024**2, "Metadata exceeds maximum size")
    return json.loads(raw)


def file_sha(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def prepare(*, profile, manifests, contract, package, request_id, attempt_id, grant_id):
    for value in (request_id, attempt_id, grant_id):
        require(valid_id(value), "Invalid identity")
    cfg = load(profile)
    docker = cfg["docker"]
    require(
        docker["model_file"] == "qwen2.5-1.5b-instruct-q8_0.gguf",
        "Qualification is specific to the Qwen2.5-1.5B-Instruct Q8_0 entry",
    )
    for name in ("engine_image", "client_image", "profile_image"):
        require(
            pinned_image(docker.get(name)) and docker[name] in cfg["images"],
            f"Missing allowlisted digest-pinned {name}",
        )
    inputs = {}
    for kind in ("model", "tokenizer", "chat_template", "corpus"):
        doc = load(Path(manifests) / f"{kind}.json")
        require(doc["kind"] == kind, "Asset kind differs")
        inputs[kind] = validate_manifest(doc)
        if kind == "model":
            files = {row["name"]: row for row in doc["files"]}
            require(
                files.get(docker["model_file"], {}).get("size") == 1894532128,
                "Qualifying model size/name differs from the selected small model",
            )
    cases = []
    specs = catalog()
    for name, adapter in (
        ("health-text", "smoke"),
        ("short-speed", "llama-benchy"),
        ("engine-trace", "nsys"),
    ):
        spec = specs[adapter]
        params = {"prompt": "The capital of France is", "expected": " Paris", "max_tokens": 1}
        if adapter == "llama-benchy":
            params = {"pp": 128, "tg": 16, "runs": 1, "corpus": inputs["corpus"]}
        case = {
            "id": name,
            "arm": "qwen",
            "adapter": adapter,
            "version": spec["version"],
            "required": True,
            "metrics": spec["metrics"],
            "checks": spec["checks"],
            "artifacts": spec["artifacts"],
            "config": params,
            "scorer_revision": spec["version"] if spec["checks"] else None,
        }
        validate_case(case)
        require(cfg["adapters"].get(adapter) == spec["version"], f"Operator has disabled {adapter}")
        cases.append(case)
    budgets = {
        "queue_s": 120,
        "staging_s": 30,
        "startup_s": 120,
        "case_s": 90,
        "diagnostic_s": 120,
        "total_s": 600,
        "cleanup_s": 30,
        "transfer_s": 120,
        "mem_available_floor_bytes": 16 * 1024**3,
        "evidence_bytes": 512 * 1024**2,
        "scratch_bytes": 1024**3,
    }
    for k, v in budgets.items():
        require(
            v >= cfg["limits"][k] if k == "mem_available_floor_bytes" else v <= cfg["limits"][k],
            f"Proposed {k} outside operator limits",
        )
    return {
        "schema": "spark.lab-request/1",
        "required_features": [
            "separate-diagnostics/1",
            "event-replay/1",
            "receipt-ack/1",
            "owned-docker/1",
            "asset-manifest/1",
        ],
        "target": cfg["target"],
        "policy_id": cfg["policy_id"],
        "policy_sha256": Policy(cfg, None).security_digest(),
        "request_id": request_id,
        "attempt_id": attempt_id,
        "idempotency_key": attempt_id,
        "authorization": grant_id,
        "contract_sha256": file_sha(contract),
        "package_sha256": file_sha(package),
        "arms": [
            {
                "id": "qwen",
                "engine_image": docker["engine_image"],
                "engine_revision": docker["engine_commit"],
                **{k: inputs[k] for k in ("model", "tokenizer", "chat_template")},
            }
        ],
        "cases": cases,
        "budgets": budgets,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("profile", "manifests", "contract", "package", "request-id", "attempt-id", "grant-id", "out"):
        parser.add_argument("--" + key, required=True)
    args = vars(parser.parse_args())
    dest = Path(args.pop("out"))
    proposal = prepare(**args)
    with dest.open("x", encoding="utf-8") as stream:
        json.dump(proposal, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.write("\n")
    print(f"Proposal {dest} | request_sha256 {digest(proposal)} | grant needed: {proposal['authorization']}")


if __name__ == "__main__":
    main()
