"""CPU-only GSM8K protocol/receiver tests. All canned HTTP predictions are fixtures."""

from contextlib import contextmanager
import copy
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch

from deploy.lab_agent.prepare_gsm8k import prepare
from jiuwenswarm.lab_agent import adapters, gsm8k
from jiuwenswarm.lab_agent.assets import digest


ROWS = [
    {"question": "Add six and four.", "answer": "The sum is ten. #### 10"},
    {"question": "Subtract one from five.", "answer": "Five less one. #### 4"},
]


@contextmanager
def endpoint():
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            if self.path != "/completion":
                self.send_error(404)
                return
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(body)
            output = {
                "content": "Working. #### 10",
                "tokens_predicted": 6,
                "tokens_evaluated": 25,
                "truncated": False,
            }
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(output).encode())

        def log_message(self, fmt, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"127.0.0.1:{server.server_port}", requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


class GSM8KTests(unittest.TestCase):
    def setUp(self):
        self.config = {
            "min_accuracy": 1,
            "max_tokens": 64,
            "samples": [{"index": i, "row_sha256": gsm8k.row_identity(row)} for i, row in enumerate(ROWS)],
        }
        self.case = {
            "id": "math",
            "arm": "model",
            "adapter": "gsm8k",
            "version": gsm8k.VERSION,
            "dataset": "a" * 64,
            "config": self.config,
            "metrics": ["accuracy"],
            "checks": ["accuracy_threshold"],
            "artifacts": ["gsm8k.jsonl"],
            "scorer_revision": gsm8k.VERSION,
            "required": True,
        }

    def test_http_per_example_and_independent_report_score(self):
        records = []
        with endpoint() as (host, submitted):
            gsm8k.run(self.config, ROWS, lambda payload: gsm8k.predict(host, payload), records.append)
        self.assertEqual(submitted, [gsm8k.payload(row["question"], 64) for row in ROWS])
        self.assertFalse(any(row["answer"] in wire["prompt"] for row, wire in zip(ROWS, submitted)))
        self.assertEqual([r["score"]["correct"] for r in records], [True, False])
        self.assertEqual(gsm8k.score(records, self.config), 0.5)
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            directory = root / "model/math"
            directory.mkdir(parents=True)
            (directory / "gsm8k.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records))
            obs, checks = adapters.score_case(
                {"request_id": "r", "attempt_id": "a"}, self.case, root, "start", "end"
            )
            self.assertEqual(
                (obs[0]["value"], obs[0]["sample_count"], obs[0]["raw_artifact"]),
                (0.5, 2, "model/math/gsm8k.jsonl"),
            )
            self.assertEqual(checks[0]["status"], "fail")
            self.config["min_accuracy"] = 0.5
            self.assertEqual(
                adapters.score_case({"request_id": "r", "attempt_id": "a"}, self.case, root, "start", "end")[
                    1
                ][0]["status"],
                "pass",
            )
        for bad in (records[:1], records[::-1], records + records[:1]):
            with self.assertRaises(ValueError):
                gsm8k.score(bad, self.config)
        for mutate in (
            lambda r: r["response"].update(content=""),
            lambda r: r["reference"].update(answer="#### 2"),
            lambda r: r["request"].update(seed=1),
            lambda r: r["score"].update(correct=False),
            lambda r: r["response"].update(tokens_predicted=1200),
        ):
            changed = copy.deepcopy(records)
            mutate(changed[0])
            with self.assertRaises(ValueError):
                gsm8k.score(changed, self.config)

    def test_exact_scorer_and_invalid_configs(self):
        self.assertEqual(gsm8k.extract("prefix #### -1,015.5\n#### 200"), "-1015.5")
        self.assertIsNone(gsm8k.extract("The final answer is 4"))
        self.assertNotEqual(gsm8k.extract("#### 4.0"), gsm8k.extract("#### 4"))
        for change in (
            {"samples": []},
            {"samples": self.config["samples"] * 2},
            {"min_accuracy": True},
            {"max_tokens": 513},
            {"samples": [{"index": 0, "row_sha256": "z" * 64}]},
        ):
            with self.assertRaises(ValueError):
                adapters.validate_case({**self.case, "config": {**self.config, **change}})
        for change in ({"dataset": None}, {"metrics": []}, {"checks": []}):
            with self.assertRaises(ValueError):
                adapters.validate_case({**self.case, **change})

    def test_split_bytes_membership_and_row_digests(self):
        with TemporaryDirectory() as tmp:
            directory = Path(tmp)
            dataset = directory / "test.jsonl"
            dataset.write_text("".join(json.dumps(r) + "\n" for r in ROWS))
            # Synthetic corpus only. Production constants are never configurable.
            fixture = {
                "name": "test.jsonl",
                "sha256": hashlib.sha256(dataset.read_bytes()).hexdigest(),
                "size": dataset.stat().st_size,
            }
            with patch.object(gsm8k, "DATASET_FILE", fixture), patch.object(gsm8k, "TOTAL_ROWS", len(ROWS)):
                doc = {
                    "kind": "dataset",
                    "format": gsm8k.FORMAT,
                    "revision": gsm8k.UPSTREAM,
                    "source": {"snapshot": gsm8k.UPSTREAM},
                    "files": [fixture],
                    "selection": {"split": "test", "ordered_ids": ["0", "1"]},
                }
                gsm8k.validate_dataset(doc, directory, self.config)
                self.assertEqual(gsm8k.sample_plan(dataset, [1, 0]), list(reversed(self.config["samples"])))
                with self.assertRaisesRegex(ValueError, "selection"):
                    gsm8k.validate_dataset(
                        {**doc, "selection": {"split": "train", "ordered_ids": ["0", "1"]}},
                        directory,
                        self.config,
                    )
                with self.assertRaisesRegex(ValueError, "row digest"):
                    gsm8k.validate_dataset(
                        doc,
                        directory,
                        {
                            **self.config,
                            "samples": [{"index": 0, "row_sha256": "a" * 64}, self.config["samples"][1]],
                        },
                    )
                dataset.write_bytes(dataset.read_bytes().replace(b"six", b"two"))
                with self.assertRaisesRegex(ValueError, "SHA"):
                    gsm8k.sample_plan(dataset, [0])

    @unittest.skipUnless(
        os.environ.get("GSM8K_TEST_JSONL"), "supply the pinned upstream test.jsonl for offline identity test"
    )
    def test_canonical_split_with_pinned_selected_row(self):
        source = Path(os.environ["GSM8K_TEST_JSONL"])
        manifest, case = prepare(source, [1318, 0], 128, 0.5, "qwen", "offline test", "2026-01-01T00:00:00Z")
        self.assertEqual(case["dataset"], digest(manifest))
        self.assertEqual(manifest["selection"]["ordered_ids"], ["1318", "0"])
        self.assertEqual(case["scorer_revision"], gsm8k.VERSION)
        samples = case["config"]["samples"]
        self.assertEqual(
            samples[1],
            {"index": 0, "row_sha256": "d975fa1ff1b1742a786bd2d002ab394f2a743f185353bc51eebf03bad875cbe6"},
        )


if __name__ == "__main__":
    unittest.main()
