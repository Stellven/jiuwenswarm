"""Offline controls for operator grants, asset provenance, crash-safe publication and pins."""

from __future__ import annotations

import copy
import hashlib
import fcntl
import time
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import tracemalloc
import unittest

from deploy.lab_agent.examples.make_fixture import fixture
from deploy.lab_agent.prepare_qualification import prepare
from jiuwenswarm.lab_agent.adapters import catalog
from jiuwenswarm.lab_agent.assets import AssetCache, digest, instant, validate_manifest
from jiuwenswarm.lab_agent.policy import Policy, asset_digests
from jiuwenswarm.lab_agent import probe_contract


class PolicyAndCacheTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.request, self.cfg = fixture(self.base)
        self.sources = self.base / "inputs"
        self.cache = AssetCache(self.base / "cache", self.sources)
        self.records = {}
        for kind in ("model", "tokenizer", "chat_template", "corpus"):
            manifest = json.loads((self.base / f"{kind}.json").read_bytes())
            key = self.cache.stage(manifest, max_bytes=1024)
            self.records[kind] = (manifest, key)
        self.policy = Policy(self.cfg, self.cache)
        self.catalog = catalog()
        self.catalog["smoke"]["available"] = True
        self.at = instant("2026-01-01T12:00:00Z")

    def admit(self, request=None):
        self.policy.validate(self.request if request is None else request, self.catalog, now=self.at)

    def approve(self, request):
        self.cfg["grants"][request["authorization"]]["request_sha256"] = digest(request)

    def test_exact_approval_covers_complete_request(self):
        self.admit()
        for mutation in (
            lambda r: r["cases"][0]["config"].update(expected="ALLOW"),
            lambda r: r.update(attempt_id="different"),
            lambda r: r["budgets"].update(case_s=9),
        ):
            req = copy.deepcopy(self.request)
            mutation(req)
            with self.assertRaisesRegex(ValueError, "exact request"):
                self.admit(req)
        for date in ("2025-12-31T23:59:00Z", "2026-01-01T23:59:50Z"):
            with self.assertRaisesRegex(ValueError, "window"):
                self.policy.validate(self.request, self.catalog, now=instant(date))

    def test_grant_cannot_exceed_local_authority(self):
        scenarios = [
            lambda r: r.update(schema="spark.lab-request/2"),
            lambda r: r.update(required_features=["unknown-new-feature"]),
            lambda r: r.update(approved=True),
            lambda r: r.update(target="other-host"),
            lambda r: r["budgets"].update(total_s=6000),
            lambda r: r["budgets"].update(mem_available_floor_bytes=1),
            lambda r: r["arms"][0].update(engine_image="fixture.invalid/image:latest"),
            lambda r: r["arms"][0].update(engine_revision="0" * 40),
            lambda r: r["cases"][0].update(config={"shell": "echo test"}),
            lambda r: r["cases"][0].update(metrics=["unsupported"]),
            lambda r: r["cases"][0].update(metrics=["latency_s", "latency_s"]),
            lambda r: r["cases"][0].update(adapter="ruler"),
            lambda r: r["cases"][0].update(scorer_revision="999"),
            lambda r: r["cases"].append(r["cases"][0]),
        ]
        for mutate in scenarios:
            req = copy.deepcopy(self.request)
            mutate(req)
            self.approve(req)
            with self.subTest(change=str(req["cases"][0])), self.assertRaises(ValueError):
                self.admit(req)

    def test_model_entry_and_every_image_are_checked_before_execution(self):
        for field, value, error in (
            ("model_file", "absent.gguf", "model entry absent"),
            ("client_image", "fixture.invalid/unapproved@sha256:" + "a" * 64, "Client image"),
        ):
            with self.subTest(field=field):
                original = self.cfg["docker"][field]
                self.cfg["docker"][field] = value
                self.request["policy_sha256"] = self.policy.security_digest()
                self.approve(self.request)
                with self.assertRaisesRegex(ValueError, error):
                    self.admit()
                self.cfg["docker"][field] = original

    def test_changed_profile_and_disabled_capabilities(self):
        self.cfg["docker"]["cpus"] = 2
        with self.assertRaisesRegex(ValueError, "pin mismatch"):
            self.admit()
        snapshot = self.policy.capabilities(self.catalog)
        self.assertNotIn("grants", snapshot)
        for name in ("gsm8k", "infer-check", "ruler", "ncu"):
            self.assertFalse(snapshot["adapter_capabilities"][name]["available"])
        self.assertEqual(snapshot["adapter_capabilities"]["smoke"]["ranges"]["max_tokens"], [1, 256])

    def test_infrastructure_profile_admits_only_the_fixed_image_input_and_case(self):
        self.cfg["docker"]["mode"] = probe_contract.MODE
        self.cfg["adapters"] = {probe_contract.ADAPTER: probe_contract.VERSION}
        self.catalog = probe_contract.probe_catalog()
        self.catalog[probe_contract.ADAPTER]["available"] = True
        doc = copy.deepcopy(self.records["corpus"][0])
        doc.update(kind="dataset", files=[probe_contract.INPUT_FILE])
        self.sources.joinpath("input.txt").write_bytes(probe_contract.INPUT_BYTES)
        input_digest = self.cache.stage(doc, max_bytes=1024)
        self.request["cases"] = [probe_contract.probe_case("probe")]
        # Both a repository digest and an immutable local config ID can authorize the CPU fixture.
        for pin in (self.cfg["docker"]["engine_image"], "sha256:" + "a" * 64):
            self.cfg["docker"]["engine_image"] = pin
            self.cfg["images"] = [pin]
            self.request["arms"] = [dict(id="probe", engine_image=pin, input=input_digest)]
            self.request["policy_sha256"] = self.policy.security_digest()
            self.approve(self.request)
            self.admit()
            self.assertEqual(asset_digests(self.request), [input_digest])
        for mutate in (
            lambda r: r["budgets"].update(evidence_bytes=(256 << 10) - 1),
            lambda r: r["cases"][0]["config"].update(extra=True),
            lambda r: r["cases"][0].update(adapter="smoke"),
            lambda r: r["cases"][0].update(checks=[]),
            lambda r: r["arms"][0].update(input=self.records["corpus"][1]),
            lambda r: r["arms"][0].update(model=self.records["model"][1]),
        ):
            req = copy.deepcopy(self.request)
            mutate(req)
            self.approve(req)
            with self.assertRaises(ValueError):
                self.admit(req)

    def test_probe_scorer_independently_checks_whole_output(self):
        case = probe_contract.probe_case("probe")
        output = self.base / "probe" / case["id"] / "output.txt"
        output.parent.mkdir(parents=True)
        for data in (probe_contract.OUTPUT_BYTES, probe_contract.OUTPUT_BYTES + b"x", b""):
            output.write_bytes(data)
            metrics, checks = probe_contract.score_probe(self.request, case, self.base, "start", "finish")
            self.assertEqual((metrics[0]["value"], metrics[0]["unit"]), (len(data), "bytes"))
            self.assertEqual(checks[0]["status"], "pass" if data == probe_contract.OUTPUT_BYTES else "fail")
            self.assertEqual(checks[0]["raw_artifact"], str(output.relative_to(self.base)))

    def test_probe_custody_rejects_inconsistent_container_lifecycle(self):
        req = dict(self.request, cases=[probe_contract.probe_case("probe")])
        oid = "b" * 64
        name = "fixture-container"
        objects = self.base / "objects"
        objects.mkdir()
        inventory = {}

        def publish(filename, contents):
            data = contents if isinstance(contents, bytes) else json.dumps(contents).encode()
            key = hashlib.sha256(data).hexdigest()
            (objects / key).write_bytes(data)
            inventory[filename] = {"sha256": key, "size": len(data)}
            return key

        key = publish("probe/docker-probe/output.txt", probe_contract.OUTPUT_BYTES)
        publish("stdout.log", b"stdout")
        publish("stderr.log", b"stderr")
        publish(
            "resources.jsonl",
            {
                "schema": "spark-agent.telemetry/1",
                "container_id": oid,
                "request_id": req["request_id"],
                "attempt_id": req["attempt_id"],
            },
        )
        runtime = {"container_id": oid, "fresh_scratch": True, "output_sha256": key}
        exited = {
            "name": name,
            "id": oid,
            "exit_code": 0,
            "status": "exited",
            "removed": True,
            "oom_killed": False,
            "logs_preserved": True,
            "output_sha256": key,
        }
        publish("probe-runtime.json", runtime)
        publish("container-exit.json", exited)
        row = {
            "attempt_id": req["attempt_id"],
            "generation": 1,
            "state": "removed",
            "kind": "container",
            "object_id": oid,
            "name": name,
        }
        report = {
            "generation": 1,
            "runtime": runtime,
            "cleanup": {
                "containers": [exited],
                "journaled_resources": [row, dict(row, kind="scratch", object_id="1:2")],
                "cleanup_status": "clean",
                "machine_readiness": "ready",
            },
        }

        def verify():
            probe_contract.verify_clean_completion(req, report, inventory, objects)

        verify()
        row["object_id"] = "c" * 64
        with self.assertRaisesRegex(ValueError, "journaled resource"):
            verify()
        row["object_id"] = oid
        for mutation in ({"exit_code": 1}, {"id": "c" * 64}, {"output_sha256": "d" * 64}, {"removed": False}):
            changed = {**exited, **mutation}
            publish("container-exit.json", changed)
            report["cleanup"]["containers"] = [changed]
            with self.assertRaisesRegex(ValueError, "container evidence"):
                verify()
        del inventory["resources.jsonl"]
        with self.assertRaisesRegex(ValueError, "Missing completed probe evidence"):
            verify()

    def test_small_model_proposal_is_bounded_and_never_issues_a_grant(self):
        # Deliberately synthetic metadata. The builder does not open weights or contact Docker.
        cfg = self.cfg
        cfg["docker"]["model_file"] = "qwen2.5-1.5b-instruct-q8_0.gguf"
        cfg["docker"]["profile_image"] = cfg["docker"]["engine_image"]
        cfg["adapters"] = {"smoke": "1", "nsys": "1", "llama-benchy": "0.4.0"}
        cfg["limits"] = {k: (1 if k == "mem_available_floor_bytes" else 2**40) for k in cfg["limits"]}
        cfg["grants"] = {}
        profile = self.base / "operator.json"
        profile.write_text(json.dumps(cfg))
        before = profile.read_bytes()
        model = self.records["model"][0]
        model["files"][0].update(name=cfg["docker"]["model_file"], size=1894532128)
        (self.base / "model.json").write_text(json.dumps(model))
        proposal = prepare(
            profile=profile,
            manifests=self.base,
            contract=self.base / "fixture-contract.json",
            package=self.base / "fixture-package.json",
            request_id="trial",
            attempt_id="one",
            grant_id="needs-an-operator",
        )
        self.assertEqual([c["adapter"] for c in proposal["cases"]], ["smoke", "llama-benchy", "nsys"])
        self.assertTrue(all(c["required"] for c in proposal["cases"]))
        self.assertEqual((proposal["cases"][1]["config"]["runs"], proposal["budgets"]["total_s"]), (1, 600))
        self.assertEqual(profile.read_bytes(), before)
        with self.assertRaisesRegex(ValueError, "No operator grant"):
            self.admit(proposal)

    def test_inputs_hashes_match_manifest_and_bound_to_immutable_request(self):
        for field, name in [
            ("contract_sha256", "fixture-contract.json"),
            ("package_sha256", "fixture-package.json"),
        ]:
            self.assertEqual(hashlib.sha256((self.base / name).read_bytes()).hexdigest(), self.request[field])
        self.assertGreaterEqual(
            self.cache.verification(self.request["arms"][0]["model"])["stage_elapsed_s"], 0.0
        )

    def test_invalid_membership_or_file_name_fails(self):
        sample = self.records["corpus"][0]
        for bad_name in ("../escape", "/etc/test", ".", "tree/../x", "a\\b"):
            doc = copy.deepcopy(sample)
            doc["files"][0]["name"] = bad_name
            with self.assertRaises(ValueError):
                validate_manifest(doc)
        bad = copy.deepcopy(sample)
        bad["selection"]["ordered_ids"] = ["other"]
        with self.assertRaisesRegex(ValueError, "membership"):
            validate_manifest(bad)

    def test_mutation_and_missing_cache_fail_closed(self):
        model = self.request["arms"][0]["model"]
        file = next(self.cache.path(model).iterdir())
        payload = file.read_bytes()
        file.chmod(0o600)
        file.write_bytes(b"X" * len(payload))
        file.chmod(0o444)
        with self.assertRaisesRegex(ValueError, "changed"):
            self.admit()
        file.unlink()
        with self.assertRaises(ValueError):
            self.cache.path(model)

    def test_pins_reopen_and_atomic_failed_pin(self):
        ids = asset_digests(self.request)
        self.cache.pin("run-1", ids)
        self.cache.pin("run-1", ids)
        reopened = AssetCache(self.cache.root, self.sources)
        self.assertEqual(reopened.pin_owners(), ["run-1"])
        reopened.pin("another", [ids[0]])
        self.assertEqual(reopened.pin_owners(), ["another", "run-1"])
        reopened.release("another")
        with self.assertRaisesRegex(ValueError, "pinned"):
            reopened.evict(ids[0])
        reopened.release("run-1")
        self.assertEqual(reopened.pin_owners(), [])
        with self.assertRaisesRegex(ValueError, "not staged"):
            reopened.pin("run-2", [ids[0], "0" * 64])
        self.assertTrue(reopened.evict(ids[0]))
        self.assertFalse(reopened.evict(ids[0]))

    def test_missing_symlink_source_disk_budget_and_manifest_hash(self):
        doc, _ = self.records["model"]
        doc = copy.deepcopy(doc)
        doc["asset_id"] = "new"
        file = self.sources / doc["files"][0]["name"]
        file.rename(file.with_suffix(".moved"))
        with self.assertRaises(FileNotFoundError):
            self.cache.stage(doc, max_bytes=1024)
        file.symlink_to(file.with_suffix(".moved"))
        with self.assertRaises(OSError):
            self.cache.stage(doc, max_bytes=1024)
        file.unlink()
        file.write_bytes(b"x" * doc["files"][0]["size"])
        with self.assertRaisesRegex(ValueError, "Wrong digest"):
            self.cache.stage(doc, max_bytes=1024)
        with self.assertRaisesRegex(ValueError, "budget"):
            self.cache.stage(doc, max_bytes=1)
        with self.assertRaisesRegex(ValueError, "headroom"):
            self.cache.stage(doc, max_bytes=1024, min_free_bytes=2**62)
        self.assertFalse((self.cache.objects / digest(doc)).exists())
        self.assertFalse(list(self.cache.objects.glob(".partial-*")))

    def test_missing_index_with_cached_objects_does_not_erase_pins(self):
        self.cache.pin("protected", asset_digests(self.request))
        self.cache.db.unlink()
        with self.assertRaisesRegex(ValueError, "index lost"):
            AssetCache(self.cache.root, self.sources)
        self.assertTrue(all((self.cache.objects / d).is_dir() for d in asset_digests(self.request)))

    def test_future_cache_schema_rejected(self):
        with sqlite3.connect(self.cache.db) as db:
            db.execute("PRAGMA user_version=99")
        with self.assertRaisesRegex(ValueError, "Unsupported cache index version"):
            AssetCache(self.cache.root, self.sources)

    def test_post_rename_precommit_crash_recovery(self):
        doc, key = self.records["model"]
        # Same bytes left in an unstaged directory after death between rename and commit.
        with sqlite3.connect(self.cache.db) as db:
            db.execute("DELETE FROM assets WHERE digest=?", (key,))
        with self.assertRaisesRegex(ValueError, "not staged"):
            self.cache.path(key)
        self.assertEqual(self.cache.stage(doc, max_bytes=1024), key)
        self.assertEqual(self.cache.manifest(key), doc)

    def test_competing_stager_lock_honors_phase_and_staging_deadlines(self):
        doc, key = self.records["model"]
        with (self.cache.root / ".lock").open("ab") as staging_lock:
            # Same flock held by the staging process while it copies and hashes large weights.
            fcntl.flock(staging_lock, fcntl.LOCK_EX)
            start = time.monotonic()
            with self.assertRaises(TimeoutError):
                self.cache.stage(doc, max_bytes=1024, timeout_seconds=0.04)
            for read in (self.cache.manifest, self.cache.verification, self.cache.path):
                with self.assertRaises(TimeoutError), self.cache.deadline(time.monotonic() + 0.04):
                    with self.cache.deadline(time.monotonic() + 60):
                        read(key)
            self.assertLess(time.monotonic() - start, 0.75)
        self.assertEqual(self.cache.manifest(key), doc)

    def test_external_sqlite_writer_cannot_block_cache_past_phase_deadline(self):
        doc, key = self.records["model"]
        with sqlite3.connect(self.cache.db) as writer:
            writer.execute("BEGIN IMMEDIATE")
            start = time.monotonic()
            with self.assertRaises(TimeoutError), self.cache.deadline(start + 0.04):
                self.cache.pin("pending", [key])
            self.assertLess(time.monotonic() - start, 0.5)
        self.assertEqual(self.cache.pin_owners(), [])
        self.assertEqual(self.cache.manifest(key), doc)

    def test_staging_memory_independent_of_asset_size(self):
        doc = copy.deepcopy(self.records["model"][0])
        row = doc["files"][0]
        chunk = b"a" * (1024 * 1024)
        file = self.sources / row["name"]
        h = hashlib.sha256()
        with file.open("wb") as out:
            for _ in range(16):
                out.write(chunk)
                h.update(chunk)
        row.update(size=file.stat().st_size, sha256=h.hexdigest())
        tracemalloc.start()
        try:
            self.cache.stage(doc, max_bytes=row["size"])
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertLess(peak, 4 * 1024**2)
