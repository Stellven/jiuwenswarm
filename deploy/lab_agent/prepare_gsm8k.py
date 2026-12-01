"""Prepare a bounded zero-shot GSM8K manifest and required case; grants are issued separately."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path

from jiuwenswarm.lab_agent import adapters, gsm8k
from jiuwenswarm.lab_agent.assets import digest, validate_manifest


def prepare(path, indices, max_tokens, min_accuracy, arm, creator, retrieved_at):
    samples = gsm8k.sample_plan(path, indices)
    ids = [str(i) for i in indices]
    manifest = {
        "schema": "spark.lab-asset/1",
        "asset_id": "gsm8k-test",
        "kind": "dataset",
        "revision": gsm8k.UPSTREAM,
        "format": gsm8k.FORMAT,
        "creator": creator,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "source": {"kind": "git", "snapshot": gsm8k.UPSTREAM, "retrieved_at": retrieved_at},
        "parents": [],
        "transform": None,
        "license": "MIT",
        "sensitivity": "public",
        "retention": "operator-managed",
        "selection": {
            "split": "test",
            "ordered_ids": ids,
            "rule": "predeclared zero-based test.jsonl row indices",
            "membership_sha256": digest(ids),
            "exclusions": [],
        },
        "files": [gsm8k.DATASET_FILE.copy()],
        "metadata": {
            "upstream": "https://github.com/openai/grade-school-math",
            "total_records": gsm8k.TOTAL_ROWS,
            "prompt": "zero-shot plain completion",
            "few_shot_count": 0,
        },
    }
    dataset = validate_manifest(manifest)
    case = {
        "id": "gsm8k-selected",
        "arm": arm,
        "adapter": "gsm8k",
        "version": gsm8k.VERSION,
        "required": True,
        "dataset": dataset,
        "config": {"samples": samples, "max_tokens": max_tokens, "min_accuracy": min_accuracy},
        "metrics": ["accuracy"],
        "checks": ["accuracy_threshold"],
        "artifacts": ["gsm8k.jsonl"],
        "scorer_revision": gsm8k.VERSION,
    }
    adapters.validate_case(case)
    return manifest, case


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--test-jsonl", type=Path, required=True)
    parser.add_argument("--indices", type=int, nargs="+", required=True)
    parser.add_argument("--max-tokens", type=int, required=True)
    parser.add_argument("--min-accuracy", type=float, required=True)
    parser.add_argument("--arm", required=True)
    parser.add_argument("--creator", required=True)
    parser.add_argument("--retrieved-at", required=True)
    parser.add_argument("--out-dir", type=Path, required=True, help="must be a new directory")
    args = parser.parse_args()
    manifest, case = prepare(
        args.test_jsonl,
        args.indices,
        args.max_tokens,
        args.min_accuracy,
        args.arm,
        args.creator,
        args.retrieved_at,
    )
    args.out_dir.mkdir(mode=0o700)
    for name, value in (("manifest", manifest), ("case", case)):
        with (args.out_dir / f"{name}.json").open("x", encoding="utf-8") as stream:
            json.dump(value, stream, sort_keys=True, indent=2)
            stream.write("\n")


if __name__ == "__main__":
    main()
