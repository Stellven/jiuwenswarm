"""Offline compatibility with the real factory schemas at 780acb251eb9."""

import copy
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from jiuwenswarm.lab_agent.assets import AssetCache
from jiuwenswarm.lab_agent.factory_bridge import (
    EXTENSION,
    factory_report,
    prepare_agent_request,
    to_agent_request,
)
from jiuwenswarm.lab_agent.journal import canonical
from jiuwenswarm.lab_agent.muk_worker import _release_image_resolver, _resolved_engine
from jiuwenswarm.lab_agent.policy import Policy

HERE = Path(__file__).resolve().parent
EXAMPLES = HERE.parents[2] / "deploy" / "lab_agent" / "examples"


def sha(data):
    return hashlib.sha256(data).hexdigest()


def fixture(*, case=None, metrics=None):
    native = json.loads((EXAMPLES / "request.json").read_text())
    if case is not None:
        native["cases"] = [case]
    ext = {
        k: v
        for k, v in native.items()
        if k not in ("schema", "request_id", "idempotency_key", "package_sha256", "contract_sha256")
    }
    test = native["cases"][0]
    subject = dict(kind="container_image", identity=dict(engine_image=native["arms"][0]["engine_image"]))
    doc = dict(
        schema="factory.contract/2",
        contract_id="test-contract",
        target={"profile": native["target"]},
        measurement={"metrics": metrics or {"latency_s": {"unit": "s"}}},
    )
    contract = json.dumps(doc, indent=2).encode() + b"\n"
    task = dict(
        schema="factory.lab-task/1",
        lab_task_id="smoke-task",
        purpose="Confirm smoke correctness.",
        contract=dict(id=doc["contract_id"], sha256=sha(contract)),
        subjects={"spark": subject},
        arms={test["arm"]: dict(subject="spark")},
        tests=[dict(id=test["id"], arms=[test["arm"]], check=test["checks"][0], measure=test["metrics"])],
        extensions={EXTENSION: ext},
    )
    package = dict(
        schema="factory.lab-package/1",
        origin={"task_id": "compat"},
        lab_task=task,
        subjects={
            "spark": dict(
                subject, verification={"verified": False, "against": None, "note": "Protocol fixture."}
            )
        },
        contract=dict(task["contract"], format=2, document=doc),
    )
    package["package_id"] = "labpkg-" + sha(canonical(package))[:32]
    request = "labreq-" + sha(f"compat\0{package['package_id']}\0initial".encode())[:24]
    message = dict(
        schema="factory.lab-message/1",
        request_id=request,
        id="factory-000001",
        seq=1,
        sender="factory",
        type="request",
        at="2026-11-30T16:55:00Z",
        files=[],
        body=dict(
            package_id=package["package_id"],
            lab_task_id=task["lab_task_id"],
            purpose=task["purpose"],
            lab_profile=native["target"],
        ),
    )
    return package, message, contract


class BridgeTests(unittest.TestCase):
    def test_index_resolution_inspects_local_repository_and_selected_platform(self):
        manifest, index, config = ["sha256:" + ch * 64 for ch in ("a", "b", "c")]
        pin = "registry.example/engine@" + manifest
        platform = dict(os="linux", architecture="arm64", variant="v8")
        engine = dict(manifest={"digest": manifest}, index_digest=index, platform=platform)
        pinned = dict(Id=config, Os="linux", Architecture="arm64", RepoDigests=[pin])
        selected = dict(pinned, Descriptor={"digest": manifest}, Variant="v8")
        with patch("jiuwenswarm.lab_agent.muk_worker._inspect", side_effect=[pinned, selected]) as inspect:
            lookup = _release_image_resolver(pin, engine, None, None)
        self.assertEqual(lookup(index), selected)
        self.assertIsNone(lookup("sha256:" + "d" * 64))
        inspect.assert_called_with("image", "registry.example/engine@" + index, platform="linux/arm64/v8")
        for field, wrong in (("Variant", "v7"), ("Id", "sha256:" + "e" * 64), ("Descriptor", {})):
            images = {manifest: pinned, index: dict(selected, **{field: wrong})}
            with self.subTest(field=field), self.assertRaises(ValueError):
                _release_image_resolver(pin, engine, None, images.get)

    def test_local_image_id_requires_probe_profile_and_matching_arm64_image(self):
        pin = "sha256:" + "b" * 64
        inspected = {"Id": pin, "Architecture": "arm64", "Os": "linux", "RepoDigests": []}
        with patch("jiuwenswarm.lab_agent.muk_worker._inspect", return_value=inspected):
            self.assertEqual(_resolved_engine(pin, pin, probe_arch="arm64"), inspected)
            self.assertIsNone(_resolved_engine(pin, pin))
            self.assertIsNone(_resolved_engine(pin, "sha256:" + "c" * 64, probe_arch="arm64"))
            inspected["Architecture"] = "amd64"
            self.assertIsNone(_resolved_engine(pin, pin, probe_arch="arm64"))
            self.assertEqual(_resolved_engine(pin, pin, probe_arch="amd64"), inspected)

    def test_identity_binding_and_original_schema_compatibility(self):
        # The full project's jsonschema dependency is used only in this test; the runtime adapter is stdlib.
        from jsonschema import Draft202012Validator

        p, m, c = fixture()
        q = to_agent_request(p, m, c, idempotency_key="initial")
        case = q["cases"][0]
        native = dict(
            schema="spark-agent.report/1",
            request_id=q["request_id"],
            attempt_id=q["attempt_id"],
            request_sha256=sha(canonical(q)),
            report_validity="valid",
            execution_outcome="partial",
            observations=[
                dict(
                    case=case["id"],
                    arm=case["arm"],
                    metric="latency_s",
                    unit="s",
                    value=0.3,
                    aggregation="single",
                    status="available",
                )
            ],
            checks=[],
            missing=[dict(case=case["id"], arm=case["arm"], kind="check", name="exact_text")],
        )
        raw = canonical(native)
        manifest = dict(
            schema="spark-agent.manifest/1",
            attempt_id=q["attempt_id"],
            artifacts=[dict(name="report.json", size=len(raw), sha256=sha(raw))],
        )
        result = factory_report(p, q, native, manifest)
        reply = dict(
            m, id="lab-000002", sender="lab", type="report", seq=2, body=result, files=result["files"]
        )
        for value, stem in [
            (p, "package"),
            (p["lab_task"], "task"),
            (m, "message"),
            (reply, "message"),
            (result, "report"),
        ]:
            schema = json.loads((HERE / "factory_reference" / f"lab-{stem}-1.schema.json").read_text())
            Draft202012Validator.check_schema(schema)
            # Installed jsonschema 4.10 uses the relative factory $id as a URL base twice.
            # All references in these four schemas are local fragments. Supply an
            # absolute retrieval base while retaining every validation keyword.
            resolved = dict(schema, **{"$id": "https://example.invalid/" + schema["$id"]})
            Draft202012Validator(resolved, format_checker=Draft202012Validator.FORMAT_CHECKER).validate(value)
        self.assertEqual(q["contract_sha256"], sha(c))
        self.assertEqual(q["package_sha256"], sha(canonical(p)))
        self.assertEqual(result["files"][0]["sha256"], sha(raw))

    def test_native_model_fractions_project_to_a_factory_ratio(self):
        from jsonschema import Draft202012Validator
        from jiuwenswarm.lab_agent import adapters

        schema = json.loads((HERE / "factory_reference/lab-report-1.schema.json").read_text())
        validator = Draft202012Validator(dict(schema, **{"$id": "https://example.invalid/lab-report"}))
        for name, aggregation in (("infer-check", "fraction_identical_to_first"), ("gsm8k", "fraction_correct")):
            with self.subTest(adapter=name):
                spec = adapters.catalog()[name]
                metric, check = spec["metrics"][0], spec["checks"][0]
                case = dict(id="model-case", arm="single", adapter=name, version=spec["version"],
                            metrics=[metric], checks=[check], required=True)
                package, message, contract = fixture(case=case, metrics={metric: {"unit": "fraction"}})
                request = to_agent_request(package, message, contract, idempotency_key="initial")
                observation = dict(case=case["id"], arm=case["arm"], metric=metric, unit="fraction",
                                   value=0.5, aggregation=aggregation, status="available")
                report = dict(schema="spark-agent.report/1", request_id=request["request_id"],
                              attempt_id=request["attempt_id"], request_sha256=sha(canonical(request)),
                              report_validity="valid", execution_outcome="completed", observations=[observation],
                              checks=[dict(case=case["id"], arm=case["arm"], check=check, status="fail")],
                              missing=[])
                raw = canonical(report)
                manifest = dict(schema="spark-agent.manifest/1", attempt_id=request["attempt_id"],
                                artifacts=[dict(name="report.json", size=len(raw), sha256=sha(raw))])
                body = factory_report(package, request, report, manifest)
                validator.validate(body)
                self.assertEqual(body["results"][0]["statistic"], "ratio")
                self.assertEqual(body["results"][0]["value"], 0.5)
                self.assertEqual(body["checks"][0]["verdict"], "fail")
                self.assertEqual(report["observations"][0]["aggregation"], aggregation)
                self.assertEqual(body["files"][0]["sha256"], sha(raw))

    def test_negative_factory_inputs(self):
        p, m, c = fixture()
        with self.assertRaises(ValueError):
            to_agent_request(p, m, c.rstrip(), idempotency_key="initial")
        with self.assertRaises(ValueError):
            to_agent_request(p, dict(m, sender="lab"), c, idempotency_key="initial")
        with self.assertRaises(ValueError):
            to_agent_request(p, m, c, idempotency_key="different")
        for edit in ("change-plan", "drop-extension"):
            changed = copy.deepcopy(p)
            if edit == "change-plan":
                changed["lab_task"]["tests"][0]["measure"] = []
            else:
                del changed["lab_task"]["extensions"]
            with self.assertRaises(ValueError):
                to_agent_request(changed, m, c, idempotency_key="initial")


class SealedReleaseTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        cache = AssetCache(root / "cache", EXAMPLES / "inputs")
        cfg = json.loads((EXAMPLES / "policy.json").read_bytes())
        self.policy = Policy(cfg, cache)
        package, message, _ = fixture()
        task = package["lab_task"]
        plan = task["extensions"][EXTENSION]
        arm, case = plan["arms"][0], plan["cases"][0]
        for kind in ("model", "tokenizer", "chat_template"):
            doc = json.loads((EXAMPLES / (kind + ".json")).read_bytes())
            self.assertEqual(cache.stage(doc, max_bytes=10000), arm[kind])
        files = cache.manifest(arm["model"])["files"]
        workload = [r for kind in ("tokenizer", "chat_template") for r in cache.manifest(arm[kind])["files"]]
        self.model = files[0]["name"]
        doc = package["contract"]["document"]
        doc.update(
            arms=[dict(id=arm["id"])],
            subject=dict(engine=dict(revision=arm["engine_revision"])),
            execution=dict(by="lab_agent"),
            correctness=dict(equivalence="not_required", checks=[dict(id="exact_text")]),
            workload=dict(
                tool=case["adapter"], argv=[], requests=[dict(id=case["id"], params=case["config"])]
            ),
            measurement=dict(
                protocol=dict(repeats=1, order="sequential"),
                metrics={
                    m: dict(unit=unit)
                    for m, unit in zip(case["metrics"], ("s", "tokens", "tokens"), strict=True)
                },
            ),
        )
        engine = dict(
            manifest=dict(digest=arm["engine_image"].split("@")[1]),
            platform=dict(os="linux", architecture="arm64"),
        )
        self.spec = dict(
            argv=[
                "--host",
                "0.0.0.0",
                "--port",
                "8080",
                "-m",
                "{pack}/" + self.model,
                "--alias",
                "lab-engine",
                "--chat-template-file",
                "/template.jinja",
                "-c",
                "8192",
                "-np",
                "1",
            ],
            limits=dict(
                cpus=cfg["docker"]["cpus"], memory_bytes=cfg["docker"]["memory_bytes"], swap_bytes=0, gpus=1
            ),
            mounts=[dict(role="pack", target="/model", readonly=True)],
        )
        release = dict(
            schema="factory.release/1",
            engine=engine,
            launch=dict(arms={arm["id"]: self.spec}),
            pack=dict(first=self.model, members=files, bytes=sum(r["size"] for r in files), format="files"),
            workload=dict(assets=workload),
        )
        package["release"] = dict(document=release, fetch=dict(blobs="lab-manager"))
        self.p, self.m, self.release, self.contract = package, message, release, doc

    def seal(self):
        # Generate fresh, internally consistent outer IDs for each negative fixture.
        # Otherwise a stale package hash could mask an omitted release or launch check.
        raw = json.dumps(self.contract, indent=2).encode()
        pin = dict(id=self.contract["contract_id"], sha256=sha(raw))
        self.p["contract"].update(pin)
        self.p["lab_task"]["contract"] = self.release["contract"] = pin
        launch = self.release["launch"]
        launch["digest"] = sha(canonical(launch["arms"]))
        release_hash = sha(canonical(self.release))
        self.p["release"]["digest"] = self.m["body"]["release_digest"] = release_hash
        identity = sha(canonical({k: v for k, v in self.p.items() if k != "package_id"}))
        pkg = self.p["package_id"] = self.m["body"]["package_id"] = "labpkg-" + identity[:32]
        self.m["request_id"] = "labreq-" + sha(f"compat\0{pkg}\0initial".encode())[:24]
        return raw

    def prepare(self):
        return prepare_agent_request(
            self.p, self.m, self.seal(), idempotency_key="initial", policy=self.policy
        )

    def test_run_record_is_bound_to_the_release_without_changing_the_plan(self):
        previous = self.prepare()
        self.release["run_record"] = {
            "name": "run-record.json", "role": "run-record",
            "media_type": "application/vnd.factory.run-record+json",
            "sha256": sha(b"{}"), "size": 2,
        }
        current = self.prepare()
        self.assertNotEqual(current["package_sha256"], previous["package_sha256"])
        self.assertEqual(current["cases"], previous["cases"])
        contract = self.seal()
        self.release["run_record"]["sha256"] = "0" * 64
        with self.assertRaises(ValueError):
            prepare_agent_request(self.p, self.m, contract, idempotency_key="initial", policy=self.policy)

        for field, value in (("name", "other.json"), ("role", "workload"), ("media_type", "text/plain"),
                             ("sha256", "bad"), ("size", 0), ("size", True), ("argv", ["ignored"])):
            with self.subTest(field=field, value=value):
                with patch.dict(self.release["run_record"], {field: value}):
                    with self.assertRaisesRegex(ValueError, "run record"):
                        self.prepare()

    def test_preflight_binds_all_staged_inputs_and_requires_local_admission(self):
        native = self.prepare()
        self.assertEqual(native["request_id"], self.m["request_id"])
        with self.assertRaisesRegex(ValueError, "locally verified admission"):
            to_agent_request(self.p, self.m, self.seal(), idempotency_key="initial", policy=self.policy)
        receipt = dict(
            schema="factory.admission/1",
            decision="admitted",
            problems=[],
            profile=native["target"],
            request_id=native["request_id"],
            package_id=self.p["package_id"],
            contract_sha256=native["contract_sha256"],
            release_digest=self.p["release"]["digest"],
            launch_digest=self.release["launch"]["digest"],
            image=dict(
                delivery="reference",
                resolved=True,
                platform=self.release["engine"]["platform"],
                manifest_digest=self.release["engine"]["manifest"]["digest"],
            ),
            pack=dict(sha256=sha(canonical(self.release["pack"]["members"]))),
            workload=[dict(name=r["name"], sha256=r["sha256"]) for r in self.release["workload"]["assets"]],
        )
        for field in (
            "release_digest",
            "contract_sha256",
            "profile",
            "decision",
            "request_id",
            "package_id",
            "launch_digest",
            "workload",
        ):
            with self.subTest(field=field), self.assertRaises(ValueError):
                to_agent_request(
                    self.p,
                    self.m,
                    self.seal(),
                    idempotency_key="initial",
                    policy=self.policy,
                    admission=dict(receipt, **{field: "changed"}),
                )
        self.assertEqual(
            to_agent_request(
                self.p, self.m, self.seal(), idempotency_key="initial", policy=self.policy, admission=receipt
            ),
            native,
        )

    def test_rejects_resealed_launch_and_limit_changes(self):
        self.spec["argv"][-3] = "4096"
        with self.assertRaisesRegex(ValueError, "Sealed launch arguments"):
            self.prepare()
        self.spec["argv"][-3] = "8192"
        self.spec["limits"]["device_budget_mib"] = 256
        with self.assertRaisesRegex(ValueError, "resource limits"):
            self.prepare()

    def test_reference_only_worker_refuses_layer_delivery_and_executable_attestation(self):
        for key, value, reason in (
            ("layers", [{"digest": "sha256:" + "d" * 64}], "image-loading plan"),
            ("executable", {"path": "/bin/llama-server", "sha256": "a" * 64}, "pinned executable"),
        ):
            with (
                self.subTest(key=key),
                patch.dict(self.release["engine"], {key: value}),
                self.assertRaisesRegex(ValueError, reason),
            ):
                self.prepare()

    def test_a_platform_manifest_cannot_also_identify_its_index(self):
        engine = self.release["engine"]
        engine["index_digest"] = engine["manifest"]["digest"]
        with self.assertRaisesRegex(ValueError, "distinct digest"):
            self.prepare()

    def test_rejects_resealed_model_or_tool_input_changes(self):
        self.release["pack"]["members"][0]["sha256"] = "f" * 64
        with self.assertRaisesRegex(ValueError, "Sealed model pack"):
            self.prepare()
        self.release["pack"]["members"][0]["sha256"] = sha((EXAMPLES / "inputs" / self.model).read_bytes())
        self.release["workload"]["assets"].pop()
        with self.assertRaisesRegex(ValueError, "Sealed workload"):
            self.prepare()

    def test_rejects_conflicting_contract_even_after_resealing(self):
        self.contract["workload"]["requests"] = [dict(id="other", params={"prompt": "Different test"})]
        with self.assertRaisesRegex(ValueError, "Factory engine, target or workload"):
            self.prepare()

    def test_rejects_incompatible_metric_units_before_execution(self):
        self.contract["measurement"]["metrics"]["latency_s"]["unit"] = "ms"
        with self.assertRaisesRegex(ValueError, "measurement protocol, metrics"):
            self.prepare()

    def test_rejects_whole_job_resource_controls_the_worker_cannot_enforce(self):
        self.contract["limits"] = {"memory_bytes": self.policy.config["docker"]["memory_bytes"]}
        with self.assertRaisesRegex(ValueError, "Contract-wide limits"):
            self.prepare()

    def test_rejects_unresolved_build_image_id(self):
        identity = {"id": "sha256:" + "d" * 64}
        self.p["lab_task"]["subjects"]["spark"]["identity"] = self.p["subjects"]["spark"]["identity"] = (
            identity
        )
        with self.assertRaisesRegex(ValueError, "Sealed engine identity"):
            self.prepare()
