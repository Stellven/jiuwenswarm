"""Check one existing Lab measurement against Factory report bytes and RSI's journal."""

import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import sqlite3
from urllib.parse import urlencode
from urllib.request import urlopen


def get_json(url, route, **params):
    query = "?" + urlencode(params) if params else ""
    with urlopen(url.rstrip("/") + "/v1/" + route + query, timeout=10) as response:
        return json.load(response)


def check(args):
    dictionary = get_json(args.url, "dictionary")
    page = get_json(args.url, "measurements", request_id=args.request_id, metric=args.metric)
    if dictionary.get("schema") != "lab-loop.dictionary/1" or page.get("schema") != "lab-loop.measurements/1":
        raise ValueError("Unrecognized Lab dictionary or measurement response")
    matches = [row for row in page["measurements"] if row["request_id"] == args.request_id
               and row["unified_metric"] == args.metric and row["report_pointer"] == args.pointer]
    if len(matches) != 1:
        raise ValueError(f"Expected one indexed result at {args.pointer}, found {len(matches)}")
    row = matches[0]
    if dictionary["terms"][row["original_metric"]]["unified_term"] != args.metric:
        raise ValueError("Indexed metric disagrees with the Lab dictionary")

    sha = row["report_sha256"]
    if not re.fullmatch(r"[a-f0-9]{64}", sha):
        raise ValueError("Invalid indexed report digest")
    raw = (args.factory_home / "artifacts" / sha[:2] / sha).read_bytes()
    if hashlib.sha256(raw).hexdigest() != sha:
        raise ValueError("Factory report bytes disagree with the indexed digest")
    report = json.loads(raw)
    pointer = re.fullmatch(r"/body/results/(0|[1-9][0-9]*)", args.pointer)
    if not pointer or report["type"] != "report" or report["request_id"] != args.request_id:
        raise ValueError("Invalid result pointer or mismatched Factory report")
    result = report["body"]["results"][int(pointer[1])]
    if (result["metric"], result["value"], result["unit"]) != (row["original_metric"], row["value"], row["unit"]):
        raise ValueError("Indexed metric, value or unit differs from the Factory report cell")

    with closing(sqlite3.connect(args.journal.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        receipt = db.execute("""
            SELECT json_extract(payload, '$.report_sha256'), json_extract(payload, '$.decision.status')
            FROM events WHERE type = 'factory_report_decision'
              AND json_extract(payload, '$.request_id') = ? AND json_extract(payload, '$.run_id') = ?
            ORDER BY seq DESC LIMIT 1
        """, (args.request_id, row["factory_run_id"])).fetchone()
    if not receipt or receipt[0] != sha:
        raise ValueError("RSI's latest receipt for this run and request does not match the report")
    return {"request_id": args.request_id, "run_id": row["factory_run_id"], "report_sha256": sha,
            "pointer": args.pointer, "metric": args.metric, "value": row["value"], "unit": row["unit"],
            "indexed_boundary": row["boundary"], "rsi_decision": receipt[1]}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", required=True, help="Lab Manager HTTP base URL")
    parser.add_argument("--factory-home", type=Path, required=True)
    parser.add_argument("--journal", type=Path, required=True, help="RSI controller journal.sqlite")
    parser.add_argument("--request-id", required=True)
    parser.add_argument("--metric", required=True, help="Unified Lab metric name")
    parser.add_argument("--pointer", required=True, help="For example /body/results/0")
    try:
        print(json.dumps(check(parser.parse_args())))
    except (ValueError, OSError, KeyError, IndexError, TypeError, sqlite3.Error) as error:
        parser.exit(1, f"Lab measurement check failed: {error}\n")
