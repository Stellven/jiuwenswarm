"""Ordinary Spark model report deliverables, using synthetic evidence only."""

import hashlib
import io
import json
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from deploy.lab_agent import mailbox_fixture, workload_client
from deploy.lab_agent.offline_demo import FixtureBackend, setup
from jiuwenswarm.lab_agent import adapters, gsm8k
from jiuwenswarm.lab_agent.factory_bridge import _model_samples, factory_report, native_token_problems
from jiuwenswarm.lab_agent.journal import canonical
from jiuwenswarm.lab_agent.muk_receiver import receive_spark_report


def sha(data):
    return hashlib.sha256(data).hexdigest()


class ModelReportProjectionTests(unittest.TestCase):
    def model_request(self, *, diagnostic=False, media="application/json", token_check=False, readable_media=None):
        root = Path(self.enterContext(TemporaryDirectory()))
        backend = FixtureBackend()
        native, config, agent = setup(root / "spark", backend)
        if diagnostic:
            native["cases"][0].update(adapter="nsys", artifacts=["response.json", "trace.nsys-rep"])
        if token_check:
            native["cases"][0]["checks"] = ["tokens_present"]
        agent.reconcile()
        manager, lab = self.enterContext(mailbox_fixture.mailbox_peers(root))
        original = mailbox_fixture.task_for
        smoke_contract = mailbox_fixture.smoke_contract

        def requested_contract(native):
            contract = smoke_contract(native)
            contract["workload"]["tool"] = native["cases"][0]["adapter"]
            if token_check:
                contract["correctness"]["checks"][0]["id"] = "tokens_present"
            return contract

        def with_deliverables(native, contract):
            task = original(native, contract)
            if token_check:
                task["tests"][0]["check"] = "tokens_present"
            task["deliverables"] = dict(raw_samples=True, sections=["setup", "results", "deviations"],
                                        files=[{"name": "spark-manifest.json", "media_type": media}])
            if readable_media:
                task["deliverables"]["files"].append({"name": "report.md", "media_type": readable_media})
            return task

        with patch.object(mailbox_fixture, "task_for", with_deliverables), \
                patch.object(mailbox_fixture, "smoke_contract", requested_contract):
            request, contract = mailbox_fixture.dispatch_smoke(root, manager, native, config, "project", "initial")
        worker = mailbox_fixture.smoke_worker(root, lab, agent, request, contract)
        return manager, agent, backend, request, worker

    def test_requested_sections_and_raw_samples_survive_http_and_manager_custody(self):
        manager, agent, backend, request, worker = self.model_request(readable_media="text/markdown")
        rid = request["request_id"]
        worker.step(rid)
        self.assertTrue(agent.once(), manager.mailbox.thread(rid)["state"])
        worker.step(rid)
        result = manager.report("project", rid)
        self.assertTrue(result["valid"], result["problems"])
        self.assertEqual(result["report"]["verdict"], "pass")
        envelope = json.loads(manager.store.artifact_bytes("project", rid + ":report.json"))
        body = envelope["body"]
        self.assertNotIn("view", body["admission"]["pack"])
        self.assertTrue(Path(worker.lab.admission(rid)["pack"]["view"]).is_dir())
        self.assertEqual(set(body["sections"]), {"setup", "results", "deviations"})
        self.assertIn(request["target"], body["sections"]["setup"])
        self.assertIn("offline-fixture", body["sections"]["setup"])
        self.assertEqual({r["metric"]: r["samples"] for r in body["results"]},
                         {"input_tokens": [2], "output_tokens": [1], "latency_s": [0.125]})
        stored = {r["name"]: manager.store.artifact_bytes("project", r["artifact_id"])
                  for r in result["report"]["files"]}
        sender = stored["report.md"]
        sender_ref, = (ref for ref in envelope["files"] if ref["name"] == "report.md")
        self.assertEqual(sender_ref["media_type"], "text/markdown")
        self.assertEqual((sender_ref["size"], sender_ref["sha256"]), (len(sender), sha(sender)))
        for expected in ('Synthetic execution', 'Experiment verdict **pass**', '0.125', 'Receiving-side validation'):
            self.assertIn(expected, sender.decode())
        manifest = json.loads(stored["spark-manifest.json"])
        index, ref = next((i, r) for i, r in enumerate(manifest["artifacts"])
                          if r["name"].endswith("/response.json"))
        raw = stored[f"artifact-{index:04d}"]
        self.assertEqual((len(raw), sha(raw)), (ref["size"], ref["sha256"]))
        self.assertEqual(json.loads(raw)["response"]["content"], "OK")
        from jiuwenswarm.factory.lab_report_custody import export_received_report
        output = Path(self.enterContext(TemporaryDirectory()))
        early = output / 'before-custody'
        export_received_report(manager, 'project', rid, early)
        self.assertIn('no stored custody receipt', (early / 'report.md').read_text())
        self.assertFalse((early / 'spark-custody.json').exists())
        ack = receive_spark_report(manager, "project", rid, request)
        worker.step(rid)
        self.assertEqual(agent.journal.get(request["attempt_id"])["receipt_sha256"], ack["receipt_sha256"])
        self.assertEqual(backend.launches, 1)
        dest = output / 'received'
        export_received_report(manager, 'project', rid, dest)
        rendered = (dest / 'report.md').read_text()
        custody = manager.store.artifact_bytes('project', rid + ':spark-custody.json')
        self.assertEqual((dest / 'spark-custody.json').read_bytes(), custody)
        self.assertEqual((dest / 'files' / 'report.md').read_bytes(), sender)
        self.assertEqual(json.loads(custody)['receipt']['readable_sha256'], sha(sender))
        self.assertEqual(json.loads(custody)['ack'], ack)
        self.assertIn('[Spark custody receipt](spark-custody.json)', rendered)
        for expected in ('Synthetic execution', 'offline-fixture', 'latency_s', '0.125',
                         'output_tokens', 'response.json', 'valid=true', 'pass'):
            self.assertIn(expected, rendered)
        self.assertEqual(json.loads((dest / 'report.json').read_bytes()), body)
        self.assertEqual((dest / 'files' / f"artifact-{index:04d}").read_bytes(), raw)
        with patch("jiuwenswarm.factory.lab_report_markdown.render", return_value="Updated receipt view\n"):
            self.assertEqual(receive_spark_report(manager, 'project', rid, request), ack)
            later = output / 'after-upgrade'
            export_received_report(manager, 'project', rid, later)
            self.assertEqual((later / 'files' / 'report.md').read_bytes(), sender)
            self.assertIn("Updated receipt view", (later / 'report.md').read_text())
        self.assertEqual(backend.launches, 1)

    def test_native_markdown_must_match_execution_before_custody(self):
        from jiuwenswarm.factory.store import NotFound

        manager, agent, backend, request, worker = self.model_request()
        rid = request["request_id"]
        worker.step(rid)
        self.assertTrue(agent.once())
        with patch("jiuwenswarm.lab_agent.muk_worker.native_markdown", return_value=b"Wrong measurement\n"):
            worker.step(rid)
        with self.assertRaisesRegex(ValueError, "Markdown differs"):
            receive_spark_report(manager, "project", rid, request)
        with self.assertRaises(NotFound):
            manager.store.read_artifact("project", rid + ":spark-custody.json")
        self.assertEqual(backend.launches, 1)

    def test_older_envelope_without_optional_markdown_is_still_retrievable(self):
        from jiuwenswarm.factory.lab_report_custody import export_received_report

        manager, agent, _, request, worker = self.model_request()
        rid = request["request_id"]
        worker.step(rid)
        self.assertTrue(agent.once())
        original_post = worker.lab.mailbox.post

        def older_sender(request_id, sender, kind, body, files=()):
            if kind == "report":
                files = [ref for ref in files if ref["name"] != "report.md"]
                body = dict(body, files=[ref for ref in body["files"] if ref["name"] != "report.md"])
            return original_post(request_id, sender, kind, body, files)

        with patch.object(worker.lab.mailbox, "post", side_effect=older_sender):
            worker.step(rid)
        receive_spark_report(manager, 'project', rid, request)
        dest = Path(self.enterContext(TemporaryDirectory())) / 'original'
        receipt = export_received_report(manager, 'project', rid, dest)
        self.assertTrue(receipt['valid'])
        self.assertIn('valid=true', (dest / 'report.md').read_text())
        self.assertFalse((dest / 'files' / 'report.md').exists())

    def test_native_token_check_round_trip_and_missing_evidence(self):
        for ids, verdict in (([0], "pass"), ([], "incomplete")):
            with self.subTest(ids=ids):
                manager, agent, _, request, worker = self.model_request(token_check=True)
                rid = request["request_id"]

                def capture(native, case, directory, start, finish):
                    answer = dict(content="OK", tokens_evaluated=2, tokens_predicted=1, tokens=ids,
                                  completion_probabilities=[dict(id=0, bytes=[79, 75])],
                                  truncated=False, stop=True, stop_type="eos",
                                  generation_settings=dict(seed=1234, temperature=0, n_predict=4))
                    raw_bytes = json.dumps(answer).encode()
                    config = dict(case["config"], native_tokens=True, timeout=1)
                    with patch("sys.argv", ["client", "smoke", "engine"]), \
                            patch("sys.stdin", io.StringIO(json.dumps(config))), \
                            patch.object(workload_client, "build_opener") as http, redirect_stdout(io.StringIO()) as output:
                        http.return_value.open.return_value = io.BytesIO(raw_bytes)
                        workload_client.main()
                    (directory / case["arm"] / case["id"] / "response.json").write_text(output.getvalue())
                    return adapters.score_case(native, case, directory, start, finish)

                with patch("deploy.lab_agent.offline_demo.score_case", capture):
                    worker.step(rid)
                    self.assertTrue(agent.once())
                    worker.step(rid)
                result = manager.report("project", rid)
                self.assertTrue(result["valid"], result["problems"])
                self.assertEqual(result["report"]["verdict"], verdict)
                body = json.loads(manager.store.artifact_bytes("project", rid + ":report.json"))["body"]
                count, = [r for r in body["results"] if r["metric"] == "output_tokens"]
                self.assertEqual(count["samples"], [1])
                if not ids:
                    self.assertIn("native generation IDs", body["not_run"][0]["reason"])
                else:
                    package = manager.mailbox.package(rid)
                    saved = {f["name"]: manager.store.artifact_bytes("project", f["artifact_id"])
                             for f in result["report"]["files"]}
                    native_report = json.loads(saved["spark-report.json"])
                    native_report["request_id"] = "other-request"
                    saved["spark-report.json"] = canonical(native_report)
                    manifest = json.loads(saved["spark-manifest.json"])
                    metadata = next(item for item in manifest["artifacts"] if item["name"] == "report.json")
                    metadata.update(sha256=sha(saved["spark-report.json"]), size=len(saved["spark-report.json"]))
                    saved["spark-manifest.json"] = canonical(manifest)
                    errors = native_token_problems(body, package, lambda name, limit: saved[name])
                    self.assertTrue(any("differs from the sealed request" in error for error in errors), errors)
                ack = receive_spark_report(manager, "project", rid, request)
                self.assertEqual(ack["attempt_id"], request["attempt_id"])
                from jiuwenswarm.factory.lab_report_custody import export_received_report
                dest = Path(self.enterContext(TemporaryDirectory())) / "received"
                export_received_report(manager, "project", rid, dest)
                markdown = (dest / "report.md").read_text()
                for text in ("Generated text", "Original completion for", "Native IDs in generation order",
                             "eos", "valid=true"):
                    self.assertIn(text, markdown)

    def test_required_diagnostic_survives_publication_and_is_explicitly_rejected(self):
        manager, agent, backend, request, worker = self.model_request(diagnostic=True)
        rid = request["request_id"]
        pack = manager.mailbox.package(rid)
        self.assertEqual(pack["contract"]["document"]["workload"]["tool"], "nsys")
        case, = pack["lab_task"]["extensions"]["spark.agent-v1"]["cases"]
        self.assertTrue(case["required"])
        self.assertIn("trace.nsys-rep", case["artifacts"])
        self.assertEqual(worker.step(rid), "rejected")
        thread = manager.mailbox.thread(rid)
        rejection, = [m for m in thread["messages"] if m["type"] == "rejected"]
        self.assertIn("capture", str(rejection["body"]))
        from jiuwenswarm.factory.lab_report_custody import export_received_report
        dest = Path(self.enterContext(TemporaryDirectory())) / 'rejected'
        state = export_received_report(manager, 'project', rid, dest)
        self.assertEqual(state['state'], 'rejected')
        self.assertIn('capture', (dest / 'report.md').read_text())
        self.assertFalse((dest / 'report.json').exists())
        self.assertFalse(agent.once())
        self.assertEqual(backend.launches, 0)
        manager, _, backend, request, worker = self.model_request(media="application/zip")
        self.assertEqual(worker.step(request["request_id"]), "rejected")
        rejection = manager.mailbox.thread(request["request_id"])["messages"][-1]
        self.assertIn("spark-manifest.json/media_type", str(rejection["body"]))
        self.assertEqual(backend.launches, 0)

    def test_failed_start_and_timeout_return_sections_and_a_receipt_without_samples(self):
        for outcome, reason in (("failed", "Model unavailable at start"), ("timeout", "Engine deadline expired")):
            with self.subTest(outcome=outcome):
                manager, agent, backend, request, worker = self.model_request()
                rid = request["request_id"]
                worker.step(rid)
                with patch.object(backend, "execute", return_value={"execution_outcome": outcome, "reason": reason}):
                    self.assertTrue(agent.once())
                worker.step(rid)
                result = manager.report("project", rid)
                self.assertTrue(result["valid"], result["problems"])
                self.assertEqual(result["report"]["verdict"], "fail")
                message = json.loads(manager.store.artifact_bytes("project", rid + ":report.json"))
                body = message["body"]
                self.assertEqual((body["results"], body["checks"]), ([], []))
                self.assertIn(reason, body["sections"]["deviations"])
                self.assertIn(outcome, body["sections"]["results"])
                self.assertEqual([row["test_id"] for row in body["not_run"]], [request["cases"][0]["id"]])
                ack = receive_spark_report(manager, "project", rid, request)
                worker.step(rid)
                self.assertEqual(agent.journal.get(request["attempt_id"])["receipt_sha256"], ack["receipt_sha256"])

    def benchy(self, samples, *, saved=None, repeat=2, aggregate=3.0):
        contract = {"id": "policy", "sha256": "d" * 64}
        task = {"lab_task_id": "task", "contract": contract, "deliverables": {"raw_samples": True},
                "tests": [{"id": "bench", "arms": ["single"], "measure": ["ttft_ms"]}]}
        package = {"package_id": "pkg", "lab_task": task, "contract": {
            "document": {"measurement": {"metrics": {"ttft_ms": {"unit": "ms"}}}}}}
        case = {"id": "bench", "arm": "single", "adapter": "llama-benchy", "metrics": ["ttft_ms"],
                "config": {"runs": repeat}}
        request = {"request_id": "request", "attempt_id": "attempt", "target": "offline",
                   "package_sha256": sha(canonical(package)), "cases": [case]}
        path = "single/bench/benchy.json"
        raw = canonical({"benchmarks": [{"e2e_ttft": {"mean": aggregate, "values": samples}}]})
        report = {"schema": "spark-agent.report/1", "report_validity": "valid", "execution_outcome": "completed",
                  "attempt_id": "attempt", "request_id": "request", "request_sha256": sha(canonical(request)),
                  "observations": [{"case": "bench", "arm": "single", "status": "available", "metric": "ttft_ms",
                                    "unit": "ms", "value": aggregate, "aggregation": "mean",
                                    "sample_count": repeat, "raw_artifact": path}],
                  "checks": [], "missing": []}
        objects = {path: raw, "report.json": canonical(report)}
        manifest = {"schema": "spark-agent.manifest/1", "attempt_id": "attempt",
                    "artifacts": [{"name": k, "size": len(v), "sha256": sha(v)} for k, v in objects.items()]}
        return factory_report(package, request, report, manifest,
                              open_artifact=lambda ref: io.BytesIO(raw if saved is None else saved))

    def test_aggregate_preserves_each_ordered_observation(self):
        row, = self.benchy([4, 2])["results"]
        self.assertEqual((row["value"], row["statistic"], row["samples"]), (3.0, "mean", [4, 2]))

    def test_raw_samples_cannot_be_invented_or_changed(self):
        for samples, options in (([3], {}), ([8, 8], {}), ([4, 2], {"saved": b"{}"})):
            with self.subTest(samples=samples, options=options), self.assertRaisesRegex(ValueError, "samples"):
                self.benchy(samples, **options)

    def test_fraction_metrics_keep_ordered_per_response_and_per_example_scores(self):
        answers = [{"question": "Add one and one.", "answer": "#### 2"},
                   {"question": "Subtract one from two.", "answer": "#### 1"}]
        config = {"samples": [{"index": i, "row_sha256": gsm8k.row_identity(row)}
                              for i, row in enumerate(answers)], "max_tokens": 8, "min_accuracy": 1}
        records = []
        responses = iter(["#### 2", "#### 3"])
        gsm8k.run(config, answers, lambda _: {"content": next(responses), "tokens_evaluated": 4,
                                              "tokens_predicted": 3, "truncated": False}, records.append)
        datasets = [
            ("gsm8k", config, "gsm8k.jsonl", b"\n".join(map(canonical, records)), "accuracy", [1, 0]),
            ("infer-check", {"runs": 3}, "determinism.json",
             canonical({"samples": [{"text": "α "}, {"text": "α"}, {"text": "α "}]}),
             "determinism_score", [1, 0, 1]),
        ]
        for adapter, settings, filename, raw, metric, expected in datasets:
            with self.subTest(adapter=adapter):
                case = {"arm": "arm1", "id": "c", "adapter": adapter, "config": settings}
                name = "arm1/c/" + filename
                ref = {"name": name, "size": len(raw), "sha256": sha(raw)}
                self.assertEqual(_model_samples(case, {name: ref}, lambda _: io.BytesIO(raw)),
                                 (name, {metric: expected}))
