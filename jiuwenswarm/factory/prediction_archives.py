"""Factory replay fixtures from immutable Granite measurement exports."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import random
import zipfile
from pathlib import Path

from .prediction import Candidate, Observation, digest_of
from .prediction_replay import Campaign

RUN5 = "leaderboards/run5-intent-bigjump-64/run5-64-leaderboard.json"
RUN6 = "leaderboards/run6-top4-64/run6-64-leaderboard.json"
RUN_CONFIGS = "model_configurations.csv"


def _archive_digest(path: Path, expected_sha256: str) -> str:
    with path.open("rb") as source:
        fingerprint = hashlib.file_digest(source, "sha256").hexdigest()
    if fingerprint != expected_sha256:
        raise ValueError(f"Measurement archive digest mismatch: {path.name}")
    return fingerprint


def run6(path: Path, expected_sha256: str, *, seed: int = 6, warmup: int = 8) -> Campaign:
    """Load the two original GPU queues, retaining their coupling to weight format."""
    archive_sha256 = _archive_digest(path, expected_sha256)
    if type(warmup) is not int or not 1 <= warmup <= 8:
        raise ValueError("Run 6 warmup must fit the Run 5 stage")
    settings: dict[str, dict] = {}
    measurements: dict[str, dict] = {}
    features: dict[str, dict[str, int]] = {}
    stock_order: list[str] = []
    tie_order: list[str] = []
    stages = []
    with zipfile.ZipFile(path) as archive:
        records = list(csv.DictReader(io.StringIO(archive.read(RUN_CONFIGS).decode("utf-8"))))
        for wave, leaderboard, start in ((5, RUN5, 1), (6, RUN6, 9)):
            source = {
                row["id"]: row for row in records if row["source"] == leaderboard.removeprefix("leaderboards/")
            }
            queues: tuple[list[str], list[str]] = ([], [])
            for measured in json.loads(archive.read(leaderboard))["results"]:
                name = measured["id"]
                row = source[name]
                gpu = int(row["gpu_id"])
                if (row["quant"], gpu) not in (("Q4_K_M", 0), ("Q2_K", 1)):
                    continue
                if wave == 6 and name.startswith("stock__"):
                    continue
                candidate_id = f"{wave}/{name}"
                if candidate_id in settings:
                    raise ValueError(f"Duplicate Run 6 setting: {candidate_id}")
                flags = json.loads(row["flags"])
                pairs = list(zip(flags[::2], flags[1::2], strict=True))
                encoded = {"Q2_K": int(row["quant"] == "Q2_K")}
                encoded.update({
                    key: int(value or 0) for key, value in row.items() if key.startswith(("env__", "source__"))
                })
                encoded.update({f"{key}={value}": 1 for key, value in pairs})
                features[candidate_id] = encoded
                settings[candidate_id] = {
                    "id": candidate_id, "archive_sha256": archive_sha256, "wave": wave,
                    "build": row["binary_dir_by_runner"], "gpu": gpu, "weight": row["quant"], "flags": flags,
                    "env": {key[5:]: value for key, value in row.items() if key.startswith("env__") and value},
                    "file_set_sha256_at_export": row["file_set_sha256_at_export"],
                }
                speed = float(row["fresh_decode_mean"])
                parity = measured["parity_vs_quant_stock"]
                prompts = measured["fresh_decode_tok_s"]
                if (
                    (row["quant"], gpu) != (measured["quant"], measured["gpu_id"])
                    or flags != measured["flags"]
                    or measured["status"] != "ok"
                    or type(parity) is not bool
                    or row["parity_vs_quant_stock"] != str(parity).lower()
                    or len(prompts) != 3 or not all(math.isfinite(value) and value > 0 for value in prompts)
                    or not math.isclose(sum(prompts) / len(prompts), speed)
                    or speed != measured["fresh_decode_mean"]
                ):
                    raise ValueError(f"Inconsistent Run 6 archived measurement: {candidate_id}")
                measurements[candidate_id] = measured
                queues[gpu].append(candidate_id)
            ordered = [cid for pair in zip(*queues, strict=True) for cid in pair]
            stock_order.extend(ordered)
            stages.append((start, tuple(ordered)))
            random.Random(10_000 * wave + seed).shuffle(ordered)
            tie_order.extend(ordered)

    # Preserve the historical feature order after dropping constant and duplicate columns.
    first = next(iter(features.values()))
    keys = [key for key in first if "=" not in key]
    keys.extend(sorted({key for row in features.values() for key in row if "=" in key}))
    schema = []
    seen = set()
    for key in keys:
        column = tuple(row.get(key, 0) for row in features.values())
        if len(set(column)) > 1 and column not in seen:
            schema.append(key)
            seen.add(column)
    candidates = {
        cid: Candidate(cid, tuple(features[cid].get(key, 0) for key in schema), digest_of(setting))
        for cid, setting in settings.items()
    }

    def release(candidate_id: str) -> Observation:
        measured = measurements[candidate_id]
        return Observation(candidates[candidate_id], "measured",
                           digest_of({"archive": archive_sha256, "id": candidate_id, "row": measured}),
                           measured["fresh_decode_mean"], measured["parity_vs_quant_stock"])

    target = max(
        measurements[cid]["fresh_decode_mean"] for cid in stages[-1][1]
        if measurements[cid]["parity_vs_quant_stock"]
    )
    return Campaign(
        f"granite-run6-seed-{seed}-warmup-{warmup}", archive_sha256, tuple(schema), seed,
        tuple(candidates[cid] for cid in tie_order), tuple(stock_order), tuple(stock_order[:warmup]),
        40, target, release, tuple(stages),
    )


def q2(
    path: Path,
    expected_sha256: str,
    *,
    seed: int,
    warmup_order: str,
    warmup: int = 8,
) -> Campaign:
    """Pool repeated Q2_K measurements and preserve original archived and seeded orderings."""
    archive_sha256 = _archive_digest(path, expected_sha256)
    if warmup_order not in ("archive", "seeded") or type(warmup) is not int or not 1 <= warmup <= 8:
        raise ValueError("Invalid Q2_K warmup protocol")
    source = json.loads(path.read_bytes())["q2"]
    settings = source["configuration_features"]
    schema = tuple(source["features"])
    collected: dict[str, list[dict]] = {}
    for row in source["observations"]:
        cid = row["id"]
        if (
            row["flags"]["-m"].rsplit("-", 1)[-1] != "Q2_K.gguf"
            or type(row["parity"]) is not bool
            or not math.isfinite(row["speed"]) or row["speed"] <= 0
        ):
            raise ValueError(f"Invalid Q2_K measurement: {cid}")
        collected.setdefault(cid, []).append(row)
    if set(collected) != set(settings):
        raise ValueError("Q2_K observations differ from original candidate menu")
    rows = {}
    candidates = {}
    for cid, repeats in collected.items():
        launch = {k: repeats[0][k] for k in ("bin", "flags", "env")}
        if any({k: row[k] for k in launch} != launch for row in repeats):
            raise ValueError(f"Inconsistent launch settings for Q2_K repeated measurements: {cid}")
        encoded = tuple(settings[cid]["x"])
        if len(encoded) != len(schema):
            raise ValueError(f"Q2_K feature width mismatch: {cid}")
        candidates[cid] = Candidate(cid, encoded, digest_of({
            "archive": archive_sha256, "id": cid, "settings": launch, "features": encoded,
        }))
        parity = all(row["parity"] for row in repeats)
        speed = math.fsum(row["speed"] for row in repeats) / len(repeats)
        rows[cid] = (speed, parity)

    def release(candidate_id: str) -> Observation:
        speed, parity = rows[candidate_id]
        fingerprint = digest_of({"archive": archive_sha256, "observations": collected[candidate_id]})
        return Observation(candidates[candidate_id], "measured", fingerprint, speed, parity)

    shuffled = sorted(set(settings) - {"stock"})
    random.Random(60_000 + seed).shuffle(shuffled)
    seeded = ("stock", *shuffled)
    stock = seeded if warmup_order == "seeded" else tuple(collected)
    target = max(speed for speed, parity in rows.values() if parity)
    return Campaign(
        f"granite-q2-seed-{seed}-{warmup_order}-warmup-{warmup}", archive_sha256, schema, seed,
        tuple(candidates[cid] for cid in seeded), stock, stock[:warmup], len(settings), target, release,
    )
