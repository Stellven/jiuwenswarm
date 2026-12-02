"""Frozen zero-shot GSM8K adapter, shared by the image client and independent receiver.

The upstream grade-school-math scorer uses the first '#### ' numeric marker,
removes thousands separators, and compares the resulting strings exactly.
Run this module directly in the pinned client image; it uses only stdlib.
"""

from __future__ import annotations

import hashlib
import http.client
import json
from pathlib import Path
import re
import sys


VERSION = "openai-exact-0shot-1"
UPSTREAM = "3101c7d5072418e28b9008a6636bde82a006892c"
DATASET_FILE = {
    "name": "test.jsonl",
    "size": 749738,
    "sha256": "3730d312f6e3440559ace48831e51066acaca737f6eabec99bccb9e4b3c39d14",
}
FORMAT = "openai.grade-school-math-jsonl/1"
TOTAL_ROWS = 1319
MAX_ROWS = 32
ANSWER = re.compile(r"#### (-?[0-9.,]+)")
SHA = re.compile("[0-9a-f]{64}")


def _line(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _index(i):
    return type(i) is int and 0 <= i < TOTAL_ROWS


def validate(config):
    if not isinstance(config, dict) or set(config) != {"samples", "max_tokens", "min_accuracy"}:
        raise ValueError("GSM8K requires ordered samples, generation limit and minimum accuracy")
    if type(config["max_tokens"]) is not int or not 1 <= config["max_tokens"] <= 512:
        raise ValueError("GSM8K generation limit outside 1..512")
    threshold = config["min_accuracy"]
    if type(threshold) not in (int, float) or not 0 <= threshold <= 1:
        raise ValueError("GSM8K accuracy threshold outside 0..1")
    samples = config["samples"]
    if not isinstance(samples, list) or not 1 <= len(samples) <= MAX_ROWS:
        raise ValueError("GSM8K selection outside 1..32")
    seen = set()
    for sample in samples:
        if (
            not isinstance(sample, dict)
            or set(sample) != {"index", "row_sha256"}
            or not _index(sample["index"])
            or sample["index"] in seen
            or not isinstance(sample["row_sha256"], str)
            or not SHA.fullmatch(sample["row_sha256"])
        ):
            raise ValueError("Invalid GSM8K sample identity or duplicate index")
        seen.add(sample["index"])


def extract(text):
    match = ANSWER.search(text)
    return match.group(1).replace(",", "") if match else None


def row_identity(row):
    if (
        not isinstance(row, dict)
        or set(row) != {"question", "answer"}
        or any(not isinstance(text, str) or not 0 < len(text.encode()) <= 8192 for text in row.values())
        or extract(row["answer"]) is None
    ):
        raise ValueError("Invalid GSM8K reference row")
    return hashlib.sha256(_line(row).encode()).hexdigest()


def selected(dataset, indices):
    """Return a bounded ordered subset, only after validating all canonical split bytes."""
    indices = list(indices)
    if (
        not 1 <= len(indices) <= MAX_ROWS
        or not all(map(_index, indices))
        or len(set(indices)) != len(indices)
    ):
        raise ValueError("Invalid GSM8K indices")
    if dataset.stat().st_size != DATASET_FILE["size"]:
        raise ValueError("GSM8K split byte size mismatch")
    found, wanted, checksum, count = {}, set(indices), hashlib.sha256(), 0
    with dataset.open("rb") as stream:
        while line := stream.readline(16385):
            if len(line) > 16384:
                raise ValueError("GSM8K dataset record exceeds limit")
            checksum.update(line)
            if count in wanted:
                found[count] = json.loads(line)
                row_identity(found[count])
            count += 1
    if count != TOTAL_ROWS or checksum.hexdigest() != DATASET_FILE["sha256"]:
        raise ValueError("GSM8K canonical test split SHA or size mismatch")
    return [found[index] for index in indices]


def sample_plan(dataset, indices):
    """Operator-side selection helper; reads local file, makes no network requests."""
    return [
        {"index": i, "row_sha256": row_identity(row)}
        for i, row in zip(indices, selected(dataset, indices), strict=True)
    ]


def validate_dataset(manifest, directory, config):
    ids = [s["index"] for s in config["samples"]]
    if (
        manifest["kind"] != "dataset"
        or manifest["format"] != FORMAT
        or manifest["revision"] != UPSTREAM
        or manifest["source"]["snapshot"] != UPSTREAM
        or manifest["files"] != [DATASET_FILE]
        or manifest["selection"]["split"] != "test"
        or manifest["selection"]["ordered_ids"] != [str(i) for i in ids]
    ):
        raise ValueError("GSM8K requires the exact pinned source, split and ordered sample selection")
    if config["samples"] != sample_plan(directory / DATASET_FILE["name"], ids):
        raise ValueError("GSM8K row digest mismatch")


def payload(question, max_tokens):
    return {
        "prompt": f"Question: {question}\nSolve the problem. End your answer with #### followed by a space and the final number.\nAnswer:",
        "n_predict": max_tokens,
        "temperature": 0,
        "seed": 0,
        "cache_prompt": False,
        "stream": False,
    }


def evaluate(record, sample, config):
    if (
        type(record["index"]) is not int
        or record["index"] != sample["index"]
        or row_identity(record["reference"]) != sample["row_sha256"]
    ):
        raise ValueError("GSM8K reference identity or ordering mismatch")
    if _line(record["request"]) != _line(payload(record["reference"]["question"], config["max_tokens"])):
        raise ValueError("GSM8K wire prompt or generation settings mismatch")
    response = record["response"]
    if (
        not isinstance(response["content"], str)
        or not response["content"]
        or response.get("truncated") is not False
        or type(response["tokens_evaluated"]) is not int
        or response["tokens_evaluated"] <= 0
        or type(response["tokens_predicted"]) is not int
        or not 1 <= response["tokens_predicted"] <= config["max_tokens"]
    ):
        raise ValueError("GSM8K missing or incomplete engine response")
    predicted, expected = extract(response["content"]), extract(record["reference"]["answer"])
    return {"predicted": predicted, "expected": expected, "correct": predicted == expected}


def score(records, config):
    validate(config)
    count = 0
    for sample, record in zip(config["samples"], records, strict=True):
        evaluated = evaluate(record, sample, config)
        if (
            not isinstance(record["score"], dict)
            or type(record["score"].get("correct")) is not bool
            or record["score"] != evaluated
        ):
            raise ValueError("GSM8K per-example score mismatch")
        count += evaluated["correct"]
    return count / len(config["samples"])


def run(config, rows, predict, write):
    validate(config)
    for sample, row in zip(config["samples"], rows, strict=True):
        if row_identity(row) != sample["row_sha256"]:
            raise ValueError("GSM8K source row differs from approved sample")
        request = payload(row["question"], config["max_tokens"])
        record = {
            "index": sample["index"],
            "reference": row,
            "request": request,
            "response": predict(request),
        }
        record["score"] = evaluate(record, sample, config)
        if len(_line(record).encode()) >= 65536:
            raise ValueError("GSM8K raw record exceeds evidence limit")
        write(record)


def predict(host, request):
    connection = http.client.HTTPConnection(host, timeout=600)
    try:
        connection.request(
            "POST", "/completion", body=_line(request).encode(), headers={"Content-Type": "application/json"}
        )
        response = connection.getresponse()
        content = response.read(65537)
        if response.status != 200 or len(content) > 65536:
            raise ValueError("GSM8K completion failed or exceeded evidence limit")
        return json.loads(content)
    finally:
        connection.close()


def main():
    if len(sys.argv) != 3:
        raise SystemExit("usage: gsm8k.py HOST:PORT /dataset/test.jsonl")
    config = json.loads(sys.stdin.buffer.read(262145))
    validate(config)
    rows = selected(Path(sys.argv[2]), [s["index"] for s in config["samples"]])
    run(config, rows, lambda req: predict(sys.argv[1], req), lambda record: print(_line(record), flush=True))


if __name__ == "__main__":
    main()
