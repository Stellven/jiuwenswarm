"""Local tests. CPU Docker use requires two explicit operator environment settings."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, mock, skipUnless
import json
import os
import sys
import time
import tracemalloc
import uuid

from jiuwenswarm.lab_agent import adapters
from jiuwenswarm.lab_agent import docker_backend as docker
from jiuwenswarm.lab_agent import telemetry
from jiuwenswarm.lab_agent.journal import Journal

ID = "1" * 64
REQ = {
    "attempt_id": "a",
    "request_id": "r",
    "budgets": {"cleanup_s": 10, "mem_available_floor_bytes": 1, "evidence_bytes": 262144},
}
PROFILE = {"docker": {"owner": "spark", "log_bytes": 4096, "stop_grace_s": 1}}


class DockerBoundaryTests(TestCase):
    def _run_case_sequence(
        self, root, failure, *, required=True, artifact_only=False, native=False, diagnostic=False
    ):
        from deploy.lab_agent.offline_demo import setup
        from jiuwenswarm.lab_agent.assets import digest
        from jiuwenswarm.lab_agent.evidence import model_report_reserve
        from jiuwenswarm.lab_agent.receiver import FixtureReceiver
        from jiuwenswarm.lab_agent.service import verify_received_report

        request, cfg, agent = setup(root, None)
        before = request["cases"][0]
        subject = {**before, "id": "bad", "required": required}
        if native:
            subject.update(
                adapter="infer-check",
                version="0.2.6",
                scorer_revision="0.2.6",
                config={"runs": 2, "max_tokens": 4, "prompt": "Return OK"},
                metrics=["determinism_score"],
                checks=["identical_outputs"],
                artifacts=["determinism.json"],
            )
            cfg["adapters"]["infer-check"] = subject["version"]
        if artifact_only:
            subject.update(metrics=[], checks=[], scorer_revision=None)
        request["cases"] = [before, subject, {**before, "id": "after"}]
        if failure == "capture shares budget":
            request["budgets"]["evidence_bytes"] = model_report_reserve(request["cases"]) + (12 << 10)
        if diagnostic:
            request["cases"][-1]["adapter"] = "nsys"
            request["cases"][-1]["artifacts"] = ["response.json", "trace.nsys-rep"]
            cfg["adapters"]["nsys"] = "1"
            cfg["docker"]["profile_image"] = cfg["docker"]["engine_image"]
        if failure in ("bound trace", "different traced executable"):
            cfg["docker"]["profile_engine_sha256"] = "a" * 64
            cfg["docker"]["nsight_version"] = "2025.3.2"
        request["policy_sha256"] = agent.policy.security_digest()
        request["contract_sha256"] = digest(
            {k: request[k] for k in ("schema", "policy_sha256", "cases", "arms", "budgets")}
        )
        request["package_sha256"] = digest(
            {k: request[k] for k in ("contract_sha256", "target", "request_id")}
        )
        cfg["grants"][request["authorization"]]["request_sha256"] = digest(request)
        agent.backend = backend = docker.DockerBackend(cfg)
        backend.conf.update(driver_version="1.0", gpu_name="NVIDIA GB10")
        host = {
            "ready": True,
            "reasons": [],
            "adapter_versions": cfg["adapters"],
            "image_ids": {"engine": ID, "client": ID, "profile": ID},
        }
        calls = []
        profile_events = []
        created = iter(["1" * 64, "2" * 64, "3" * 64, "4" * 64])
        raw = json.dumps(
            {
                "request": {"prompt": "Return OK", "n_predict": 4},
                "response": {
                    "content": "OK",
                    "tokens_evaluated": 2,
                    "tokens_predicted": 1,
                    "truncated": False,
                },
                "latency_s": 0.125,
            }
        ).encode()

        run_subprocess = docker._command

        def cli(*args, **kwargs):
            if args[:2] in (("network", "create"), ("container", "create")):
                return next(created).encode()
            if args[:2] == ("exec", "-i"):
                output = Path(kwargs["out"].name)
                case_id = output.parent.name
                calls.append(case_id)
                if case_id == "after" and failure == "rejected diagnostic":
                    raise docker.CommandError("lab-case: HTTP 422", returncode=65)
                if case_id == "bad" and failure == "cancel":
                    agent.journal.cancel(request["attempt_id"])
                    kwargs["guard"]()
                if case_id == "bad" and isinstance(failure, Exception):
                    raise failure
                if case_id == "bad" and failure == "capture shares budget":
                    room = docker._remaining(output.parents[2], request["budgets"]["evidence_bytes"])
                    initial_limit = room - model_report_reserve(request["cases"])
                    clock = time.monotonic
                    # Advance one sampling tick inside the real subprocess reader.
                    with mock.patch.object(time, "monotonic", side_effect=lambda: clock() + 2):
                        return run_subprocess(
                            [sys.executable, "-c", "import os,sys; os.write(1,b'x'*int(sys.argv[1]))", str(initial_limit)],
                            **kwargs,
                        )
                if case_id == "bad" and failure == "malformed":
                    kwargs["out"].write(b"{")
                else:
                    kwargs["out"].write(raw)
            elif args[2:4] == ("nsys", "--version"):
                return b"NVIDIA Nsight Systems version 2025.3.2"
            elif docker._READ_PROFILE_TARGET in args:
                self.assertEqual(args[-len(docker.engine_command(cfg["docker"]["model_file"])):],
                                 tuple(docker.engine_command(cfg["docker"]["model_file"])))
                sha = ("a" if failure == "bound trace" else "b") * 64
                return json.dumps(dict(profiled_engine_pid=77, engine_executable_sha256=sha)).encode()
            elif args[2:4] == ("nsys", "stop"):
                profile_events.append("stop")
            elif args[0] == "exec" and args[-1] == "/work/trace.nsys-rep" and "cat" in args:
                profile_events.append("collect")
                self.assertEqual(args[1], "4" * 64)
                kwargs["out"].write(b"NVIDIA Tegra Profiler Report " + b"fixture")
            elif args[0] == "exec" and args[-1] == "test ! -f /work/exited || echo exited":
                return b"exited"
            elif args[2:4] == ("nsys", "export"):
                profile_events.append("export")
            elif args[0] == "exec" and "CUPTI_ACTIVITY_KIND_KERNEL" in args[-1]:
                self.assertEqual(profile_events, ["stop", "collect", "export"])
                return b"0" if failure in ("empty trace", "rejected diagnostic") else b"7"
            elif args[0] == "exec" and args[-1] == "/work/bad/determinism.json":
                raise docker.CommandError("lab-case: missing file", returncode=66)
            return b""

        inspected = {"Internal": True, "State": {"Running": True, "Pid": 42}}
        with (
            mock.patch.object(backend, "_configured"),
            mock.patch.object(backend, "_salvage"),
            mock.patch.object(backend, "_shutdown_engine"),
            mock.patch.object(backend, "doctor", return_value=host),
            mock.patch.object(backend, "_gpu"),
            mock.patch.object(backend, "ownership_inventory", return_value=[]),
            mock.patch.object(backend, "_effective_limits", return_value={}),
            mock.patch.object(
                backend, "cleanup", return_value={"machine_readiness": "ready", "cleanup_status": "clean"}
            ),
            mock.patch.object(docker, "_owned", return_value=inspected),
            mock.patch.object(docker, "_docker", side_effect=cli),
            mock.patch.object(docker, "_command", return_value=b"0"),
            mock.patch.object(docker.telemetry, "available_memory", return_value=2**32),
            mock.patch.object(docker.telemetry, "sample", return_value={}),
        ):
            agent.submit(request)
            self.assertTrue(agent.once())

        attempt = request["attempt_id"]
        report = agent.evidence.pending_report(attempt)
        manifest = agent.evidence.manifest(attempt)
        receiver = FixtureReceiver(root / "receiver")
        ack = receiver.receive(
            attempt,
            manifest,
            agent.evidence.open_artifact,
            verify_report=lambda r: verify_received_report(request, r, manifest, receiver.objects),
        )
        self.assertEqual(ack["attempt_id"], attempt)
        return report, calls, {f["name"]: f for f in manifest["artifacts"]}

    def test_bound_diagnostic_checks_actual_target_before_running_case(self):
        with TemporaryDirectory() as temp:
            report, calls, files = self._run_case_sequence(Path(temp), "bound trace", diagnostic=True)
            self.assertEqual((report["execution_outcome"], calls[-1]), ("completed", "after"))
            capture_name = files["single/after/capture.json"]["sha256"]
            stored = Path(temp) / "receiver" / "objects" / capture_name
            capture = json.loads(stored.read_bytes())
            self.assertEqual(capture["profiled_engine_pid"], 77)
            self.assertEqual(capture["engine_executable_sha256"], "a" * 64)
            self.assertIn(docker._PROFILE_TARGET, capture["command"])
        with TemporaryDirectory() as temp:
            report, calls, files = self._run_case_sequence(Path(temp), "different traced executable", diagnostic=True)
            self.assertEqual(report["execution_outcome"], "failed")
            self.assertNotIn("after", calls)
            self.assertNotIn("single/after/trace.nsys-rep", files)

    def test_malformed_case_retains_raw_bytes_and_independent_results(self):
        from hashlib import sha256

        for required in (True, False):
            for artifact_only in (True, False):
                with (
                    self.subTest(required=required, artifact_only=artifact_only),
                    TemporaryDirectory() as tmp,
                ):
                    report, calls, files = self._run_case_sequence(
                        Path(tmp),
                        "malformed",
                        required=required,
                        artifact_only=artifact_only,
                    )
                    self.assertEqual(calls, ["example-case", "bad", "after"])
                    self.assertEqual(report["execution_outcome"], "partial" if required else "completed")
                    self.assertEqual([row["case"] for row in report["checks"]], ["example-case", "after"])
                    self.assertEqual(len(report["observations"]), 6)
                    self.assertEqual(files["single/bad/response.json"]["sha256"], sha256(b"{").hexdigest())
                    reason = report["case_errors"]["single"]["bad"]
                    self.assertIn("Unscorable smoke evidence:", reason)
                    self.assertEqual(len(report["missing"]), 0 if artifact_only else 4)
                    self.assertTrue(all(row["reason"] == reason for row in report["missing"]))

    def test_client_data_error_and_missing_native_file_preserve_later_cases(self):
        for native, failure, reason in [
            (
                False,
                docker.CommandError("private raw stderr\nlab-case: HTTP 422", returncode=65),
                "Engine rejected case input (HTTP 422)",
            ),
            (True, None, "Missing client evidence: determinism.json"),
        ]:
            with self.subTest(native=native), TemporaryDirectory() as tmp:
                report, calls, files = self._run_case_sequence(Path(tmp), failure, native=native)
                self.assertEqual(calls, ["example-case", "bad", "after"])
                self.assertEqual(report["execution_outcome"], "partial")
                self.assertEqual(report["case_errors"]["single"]["bad"], reason)
                self.assertTrue(all(row["reason"] == reason for row in report["missing"]))
                artifact = "determinism.json" if native else "response.json"
                self.assertIn(f"single/bad/{artifact}.partial", files)
                self.assertNotIn(f"single/bad/{artifact}", files)

    def test_system_failures_end_attempt_and_preserve_completed_case(self):
        for failure, expected in [
            (docker.CommandError("daemon unavailable"), "failed"),
            (docker.CommandError("unrecognized exit", returncode=65), "failed"),
            (ValueError("command output exceeds byte budget"), "failed"),
            (TimeoutError("case deadline exceeded"), "timed_out"),
            ("cancel", "cancelled"),
        ]:
            with self.subTest(failure=failure), TemporaryDirectory() as tmp:
                report, calls, _ = self._run_case_sequence(Path(tmp), failure)
                self.assertEqual(calls, ["example-case", "bad"])
                self.assertEqual(report["execution_outcome"], expected)
                self.assertEqual([row["case"] for row in report["checks"]], ["example-case"])

    def test_telemetry_and_streamed_output_share_one_evidence_budget(self):
        with TemporaryDirectory() as tmp:
            report, calls, files = self._run_case_sequence(Path(tmp), "capture shares budget")
        self.assertEqual(calls, ["example-case", "bad"])
        self.assertEqual(report["execution_outcome"], "failed")
        self.assertIn("command output exceeds byte budget", report["reason"])
        raw = sum(ref["size"] for name, ref in files.items() if name != "report.json")
        self.assertEqual(raw, 12 << 10)
        self.assertGreater(files["single/bad/response.json.partial"]["size"], 0)

    def test_separate_final_diagnostic_retains_native_capture_and_independent_scores(self):
        for failure in ("malformed", "empty trace", "rejected diagnostic"):
            with self.subTest(failure=failure), TemporaryDirectory() as tmp:
                report, calls, files = self._run_case_sequence(Path(tmp), failure, diagnostic=True)
                self.assertEqual(calls, ["example-case", "bad", "after"])
                self.assertIn("single/after/trace.nsys-rep", files)
                self.assertIn("single/after/capture.json", files)
                self.assertEqual(report["execution_outcome"], "partial")
                if failure == "rejected diagnostic":
                    self.assertEqual(report["case_errors"]["single"]["after"], "Engine rejected case input (HTTP 422)")
                    self.assertIn("single/after/response.json.partial", files)
                    self.assertNotIn("single/after/response.json", files)
                    self.assertEqual([row["case"] for row in report["checks"]], ["example-case", "bad"])
                    self.assertFalse(any(row["case"] == "after" for row in report["observations"]))
                elif failure == "empty trace":
                    self.assertEqual(
                        report["case_errors"]["single"]["after"], "Capture contains no CUDA kernel activity"
                    )
                else:
                    self.assertEqual([row["case"] for row in report["checks"]], ["example-case", "after"])

    def test_pinned_client_exit_codes_distinguish_case_input_from_service_failure(self):
        scripts = [
            ("import json; json.loads('!')", 65, "lab-case: invalid JSON"),
            (
                "from urllib.error import HTTPError; raise HTTPError('example', 400, '', {}, None)",
                65,
                "lab-case: HTTP 400",
            ),
            (
                "from urllib.error import HTTPError; raise HTTPError('example', 503, '', {}, None)",
                1,
                "HTTP Error 503",
            ),
            ("raise TimeoutError('engine unavailable')", 1, "TimeoutError"),
        ]
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "client.py"
            path.write_text("import sys; print(sys.argv[1], sys.stdin.read())")
            cmd = [sys.executable, "-c", docker._CLIENT_ENTRY, str(path), "smoke"]
            self.assertEqual(docker._command(cmd, data=b"payload"), b"smoke payload\n")
            for source, code, detail in scripts:
                with self.subTest(detail=detail):
                    path.write_text(source)
                    with self.assertRaises(docker.CommandError) as error:
                        docker._command(cmd)
                    self.assertEqual(error.exception.returncode, code)
                    self.assertIn(detail, str(error.exception))

    def test_unconfigured_doctor_never_probes_gpu(self):
        with mock.patch.object(docker, "_command", side_effect=AssertionError):
            self.assertFalse(docker.DockerBackend({}).doctor()["ready"])
            self.assertFalse(docker.DockerBackend({}).catalog()["nsys"]["available"])

    def test_catalog_withholds_all_work_if_profile_preflight_fails(self):
        roles = ("engine", "client", "profile")
        pins = {role: f"registry/{role}@sha256:" + "1" * 64 for role in roles}
        ids = {role: "sha256:" + str(i) * 64 for i, role in enumerate(roles, 2)}
        profile = {
            **{role + "_image": pin for role, pin in pins.items()},
            "owner": "spark",
            "engine_commit": "f" * 40,
            "model_file": "test.gguf",
            "cpus": 1,
            "memory_bytes": 67108864,
            "pids": 16,
            "log_bytes": 4096,
            "stop_grace_s": 1,
            "device": 0,
            "driver_version": "1.0",
            "gpu_name": "NVIDIA GB10",
            "nsight_version": "2.0",
        }
        labels = {
            "client": {docker.LABEL + ".client-version": "1"},
            "engine": {docker.LABEL + ".engine-revision": profile["engine_commit"]},
            "profile": {docker.LABEL + ".engine-revision": profile["engine_commit"]},
        }

        def inspect(*args, **kwargs):
            if args[0] == "info":
                return b'{"nvidia": {}}'
            role = next(role for role in roles if pins[role] == args[2])
            image = {
                "RepoDigests": [pins[role]],
                "Id": ids[role],
                "Architecture": "arm64",
                "Os": "linux",
                "Config": {"Labels": labels[role]},
            }
            return json.dumps([image]).encode()

        backend = docker.DockerBackend({"docker": profile})
        with (
            mock.patch.object(docker.platform, "machine", return_value="aarch64"),
            mock.patch.object(docker.platform, "system", return_value="Linux"),
            mock.patch.object(Path, "read_text", return_value="fixture driver 1.0"),
            mock.patch.object(docker, "_docker", side_effect=inspect),
        ):
            for adapter in backend.catalog().values():
                self.assertFalse(adapter["available"])
                self.assertEqual(adapter["reason"], "unverified profiler version")
            labels["profile"][docker.LABEL + ".nsys-version"] = "2.0"
            preflight = backend.doctor()
            self.assertTrue(preflight["ready"])
            self.assertEqual(preflight["image_ids"], ids)

    def test_failed_gpu_preflight_rechecked_without_resources_but_unstarted_job_never_probes(self):
        backend = docker.DockerBackend(PROFILE)
        with (
            TemporaryDirectory() as temp,
            mock.patch.object(backend, "ownership_inventory", return_value=[]),
            mock.patch.object(backend, "_gpu", side_effect=ValueError("GPU busy")) as probe,
        ):
            root = Path(temp)
            self.assertEqual(backend.cleanup(REQ, [], root)["machine_readiness"], "ready")
            probe.assert_not_called()
            backend._probe_attempt = REQ["attempt_id"]
            with self.assertRaisesRegex(ValueError, "GPU busy"):
                backend.cleanup(REQ, [], root)
            probe.assert_called_once()

    def test_no_unapproved_owner_cleanup(self):
        runner = docker.DockerBackend(PROFILE)
        row = dict(kind="container", name="foreign", object_id=ID, state="started", generation=7)
        with (
            mock.patch.object(docker, "_inspect", return_value={"Id": ID, "Config": {"Labels": {}}}),
            mock.patch.object(docker, "_docker") as cli,
        ):
            with self.assertRaisesRegex(ValueError, "ownership mismatch"):
                runner.cleanup(REQ, [row], Path("."))
            cli.assert_not_called()

    def test_unknown_intent_with_no_object_quarantines(self):
        runner = docker.DockerBackend(PROFILE)
        with mock.patch.object(docker, "_inspect", return_value=None):
            with self.assertRaisesRegex(ValueError, "unresolved create"):
                runner.cleanup(
                    REQ,
                    [dict(kind="network", name="net", object_id=None, state="create_intent", generation=8)],
                    Path("."),
                )

    def test_recover_after_external_creation_before_id_persist(self):
        runner = docker.DockerBackend(PROFILE)

        def crash_after_remove(*args, **kwargs):
            self.assertEqual(args, ("network", "rm", ID))
            self.assertEqual(journal.resources("a")[0]["object_id"], ID)
            raise ConnectionError("lost removal reply")

        with (
            TemporaryDirectory() as temp,
            mock.patch.object(docker, "_docker", side_effect=crash_after_remove) as cli,
            mock.patch.object(runner, "_gpu"),
            mock.patch.object(runner, "ownership_inventory", return_value=[]),
        ):
            db = Path(temp) / "state" / "agent.sqlite3"
            journal = Journal.initialize(db, "spark")
            journal.submit({**REQ, "target": "spark", "idempotency_key": "k"})
            generation = journal.next_job()["generation"]
            journal.intent("a", "network", "net")
            labels = docker._labels("spark", "a", generation, "net")
            obj = {"Id": ID, "Name": "net", "Labels": labels}
            with (
                mock.patch.object(docker, "_inspect", return_value=obj),
                self.assertRaisesRegex(ConnectionError, "lost removal reply"),
            ):
                runner.cleanup(
                    REQ, journal.resources("a"), Path(temp),
                    obtained=lambda kind, name, oid: journal.obtained("a", kind, name, oid),
                )
            reopened = Journal(db, "spark")
            with mock.patch.object(docker, "_inspect", return_value=None) as inspect:
                result = runner.cleanup(REQ, reopened.resources("a"), Path(temp))
                inspect.assert_called_once_with("network", ID, timeout=mock.ANY)
            self.assertEqual(result["machine_readiness"], "ready")
            cli.assert_called_once_with("network", "rm", ID, timeout=mock.ANY)

    def test_effective_limits_reject_access_to_other_devices_or_ports(self):
        pinned = "example/engine@sha256:" + "2" * 64
        image_id = "sha256:" + "3" * 64
        conf = {
            "cpus": 1,
            "memory_bytes": 67108864,
            "device": 0,
            "pids": 16,
            "log_bytes": 4096,
            "engine_image": pinned,
        }
        backend = docker.DockerBackend({"docker": conf})
        budget = {"scratch_bytes": 12 * docker.MIB}
        part = budget["scratch_bytes"] // 6
        gpu = {"DeviceIDs": ["0"], "Capabilities": [["gpu"]]}
        host = {
            "Memory": conf["memory_bytes"],
            "MemorySwap": conf["memory_bytes"],
            "NanoCpus": 10**9,
            "PidsLimit": 16,
            "ShmSize": part,
            "ReadonlyRootfs": True,
            "Privileged": False,
            "NetworkMode": ID,
            "Runtime": "nvidia",
            "CapDrop": ["ALL"],
            "SecurityOpt": ["no-new-privileges:true"],
            "DeviceRequests": [gpu],
            "LogConfig": {"Type": "local", "Config": {"max-size": "4096", "max-file": "1"}},
            "Tmpfs": {p: f"nosuid,nodev,size={part}" for p in ("/tmp", "/work")},
        }
        config = {
            "User": f"{os.getuid()}:{os.getgid()}",
            "Image": pinned,
            "Entrypoint": ["/bin/sleep"],
            "Cmd": ["infinity"],
        }
        obj = {"HostConfig": host, "Image": image_id, "Config": config}
        allowed = [(Path("/cache/approved"), "/model")]
        mount = {"Type": "bind", "RW": False, "Source": "/cache/approved", "Destination": "/model"}
        obj["Mounts"] = [mount]
        self.assertEqual(
            backend._effective_limits(obj, "engine", ID, budget, allowed, image_id)["device_requests"], [gpu]
        )
        for changed in (
            {**obj, "Image": "sha256:" + "4" * 64},
            {**obj, "Config": {**config, "Image": "another-engine"}},
            {**obj, "Config": {**config, "Entrypoint": ["/bin/true"]}},
            {**obj, "Config": {**config, "Cmd": ["5"]}},
        ):
            with self.subTest(config=changed["Config"], image_id=changed["Image"]), self.assertRaises(ValueError):
                backend._effective_limits(changed, "engine", ID, budget, allowed, image_id)
        obj["Config"]["Healthcheck"] = {"Test": ["CMD", "probe"]}
        with self.assertRaisesRegex(ValueError, "healthcheck"):
            backend._effective_limits(obj, "engine", ID, budget, allowed, image_id)
        obj["Config"]["Healthcheck"] = {"Test": ["NONE"]}
        for observed in (
            [mount, {**mount, "Source": "/var/run/docker.sock", "Destination": "/socket"}],
            [{**mount, "Source": "/var/run/docker.sock"}],
            [{**mount, "RW": True}],
            [],
        ):
            with self.subTest(mounts=observed), self.assertRaisesRegex(ValueError, "mount"):
                backend._effective_limits({**obj, "Mounts": observed}, "engine", ID, budget, allowed, image_id)
        for defect in (
            {"DeviceRequests": [{**gpu, "DeviceIDs": ["1"]}]},
            {"Privileged": True},
            {"CapAdd": ["SYS_ADMIN"]},
            {"PortBindings": {"8080/tcp": [{"HostPort": "80"}]}},
            {"Tmpfs": {}},
        ):
            with self.subTest(defect=defect), self.assertRaises(ValueError):
                backend._effective_limits(
                    {**obj, "HostConfig": {**host, **defect}}, "engine", ID, budget, allowed, image_id
                )

    def test_bounded_output_and_deadline(self):
        with self.assertRaises(ValueError):
            docker._command([sys.executable, "-c", "print('x'*10000)"], limit=100)
        with self.assertRaises(TimeoutError):
            docker._command([sys.executable, "-c", "import time;time.sleep(1)"], timeout=0.04)

    def test_interrupted_export_retains_bytes_and_reports_promised_artifact_missing(self):
        from hashlib import sha256

        from deploy.lab_agent.examples.make_fixture import fixture
        from jiuwenswarm.lab_agent.evidence import Evidence
        from jiuwenswarm.lab_agent.service import build_report, verify_received_report

        with TemporaryDirectory() as temp:
            root = Path(temp)
            request, _ = fixture(root)
            case = request["cases"][0]
            spool = Evidence(root / "spool")
            attempt = spool.directory(request["attempt_id"])
            directory = attempt / case["arm"] / case["id"]
            directory.mkdir(parents=True)
            output = directory / "response.json"
            with self.assertRaises(docker.CommandError), docker._capture(output) as stream:
                docker._command([sys.executable, "-c", "print(123); raise SystemExit(1)"], out=stream)
            self.assertFalse(output.exists())
            self.assertEqual((directory / "response.json.partial").read_bytes(), b"123\n")
            report = build_report(
                request,
                1,
                {"execution_outcome": "failed"},
                {"cleanup_status": "clean", "machine_readiness": "ready"},
                attempt,
            )
            missing = [row["name"] for row in report["missing"] if row["kind"] == "artifact"]
            self.assertIn("response.json", missing)
            with docker._capture(directory / "client.log") as stream:
                stream.write(b"completed")
            self.assertEqual((directory / "client.log").read_bytes(), b"completed")
            self.assertFalse((directory / "client.log.partial").exists())
            manifest = spool.seal(request["attempt_id"], report, max_bytes=request["budgets"]["evidence_bytes"])
            self.assertTrue(verify_received_report(request, report, manifest))
            partial = next(
                item for item in manifest["artifacts"] if item["name"].endswith("response.json.partial")
            )
            self.assertEqual(partial["sha256"], sha256(b"123\n").hexdigest())

    def test_cancel_after_command_closes_its_output_pipes(self):
        with TemporaryDirectory() as temp:
            cancel = Path(temp) / "cancel"

            def guard():
                if cancel.exists():
                    raise InterruptedError("cancelled")

            script = (
                "import os, pathlib, sys, time\n"
                "os.close(1)\nos.close(2)\n"
                "time.sleep(0.1)\npathlib.Path(sys.argv[1]).touch()\ntime.sleep(1)"
            )
            with self.assertRaisesRegex(InterruptedError, "cancelled"):
                docker._command([sys.executable, "-c", script, str(cancel)], guard=guard, timeout=4)

    def test_model_containers_disable_inherited_healthcheck_workloads(self):
        conf = {"cpus": 1, "memory_bytes": 67108864, "pids": 16, "log_bytes": 4096, "device": 0}
        backend = docker.DockerBackend({"docker": conf})
        budget = {"scratch_bytes": 12 * docker.MIB}
        for gpu in (True, False):
            with self.subTest(gpu=gpu):
                self.assertIn("--no-healthcheck", backend._container_args(budget, ID, "pin", [], gpu=gpu))

    def test_stream_large_artifact_without_buffering_file(self):
        from tempfile import TemporaryFile

        with TemporaryFile() as file:
            tracemalloc.start()
            try:
                docker._command(
                    [sys.executable, "-c", "import os\nfor i in range(256): os.write(1,b'x'*65536)"],
                    out=file,
                    limit=16 * docker.MIB,
                )
                self.assertEqual(file.tell(), 16 * docker.MIB)
                self.assertLess(tracemalloc.get_traced_memory()[1], 2 * docker.MIB)
            finally:
                tracemalloc.stop()

    def test_container_and_agent_same_tick_scope(self):
        with (
            mock.patch.object(telemetry, "_group", side_effect=[{"rss_bytes": 17}, {"rss_bytes": 9}]),
            mock.patch.object(telemetry, "_proc", return_value={"rss_bytes": 23}),
        ):
            row = telemetry.sample({"engine": 11, "client": 12}, REQ, "case")
            self.assertEqual(row["same_tick_rss_sum_bytes"], 49)
            self.assertIsNone(row["engine_cuda_allocation_bytes"])
            self.assertIsNone(row["gpu_utilization_pct"])

    def test_partial_cpu_cgroup_signal_does_not_mean_zero(self):
        with mock.patch.object(telemetry, "_group", side_effect=ValueError):
            row = telemetry.sample({"engine": 11}, REQ, "case")
            self.assertIsNone(row["same_tick_rss_sum_bytes"])

    def test_smoke_scoring_preserves_raw_failure(self):
        case = {
            "id": "answer",
            "arm": "A",
            "adapter": "smoke",
            "version": "1",
            "config": {"prompt": "answer?", "expected": "yes", "max_tokens": 8},
            "metrics": ["latency_s", "input_tokens", "output_tokens"],
            "checks": ["exact_text"],
            "artifacts": ["response.json"],
        }
        with TemporaryDirectory() as tmp:
            p = Path(tmp) / "A/answer"
            p.mkdir(parents=True)
            raw = {
                "request": {"prompt": "answer?", "n_predict": 8},
                "response": {
                    "tokens_evaluated": 4,
                    "tokens_predicted": 2,
                    "truncated": False,
                    "content": "no",
                },
                "latency_s": 0.8,
            }
            (p / "response.json").write_text(json.dumps(raw))
            obs, checks = adapters.score_case(REQ, case, Path(tmp), "t0", "t1")
            self.assertEqual([x["value"] for x in obs], [0.8, 4, 2])
            self.assertEqual(checks[0]["status"], "fail")
            raw["response"]["content"] = ""
            (p / "response.json").write_text(json.dumps(raw))
            with self.assertRaises(ValueError):
                adapters.score_case(REQ, case, Path(tmp), "t0", "t1")

            case["config"]["max_tokens"] = 1
            raw["response"].update(content="yes", tokens_predicted=1)
            for cap in (True, 1.0):
                with self.subTest(invalid_request_cap=cap):
                    raw["request"]["n_predict"] = cap
                    (p / "response.json").write_text(json.dumps(raw))
                    with self.assertRaisesRegex(ValueError, "mismatched prediction"):
                        adapters.score_case(REQ, case, Path(tmp), "t0", "t1")

    def test_benchy_rejects_inflated_summary_coverage_gaps_and_duplicates(self):
        cfg = {"pp": 32, "tg": 8, "runs": 1}
        row = {
            "context_size": 0,
            "prompt_size": 32,
            "response_size": 8,
            "concurrency": 1,
            "is_context_prefill_phase": False,
        }
        for source, unit in adapters.BENCHY_METRICS.values():
            row[source] = {"mean": 5, "values": [5]}
        data = {"version": "0.4.0", "benchmarks": [row]}
        events = [
            {"type": "header", "llama_benchy_version": "0.4.0"},
            {"type": "request_start", "request_id": 0, "prompt_size": 32, "response_size": 8},
            {"type": "request_end", "request_id": 0, "prompt_tokens": 32, "total_tokens": 6, "error": ""},
            {"type": "bench_complete", "status": "ok"},
        ]
        with TemporaryDirectory() as d:
            p = Path(d)
            (p / "benchy.json").write_text(json.dumps(data))
            (p / "prompts.jsonl").write_text(json.dumps({"request_id": 0, "sha256": "a" * 64}))

            def save(rows):
                (p / "progress.jsonl").write_text(
                    "\n".join(json.dumps({"schema": "llama-benchy-progress.v1", **r}) for r in rows)
                )

            save(events)
            self.assertEqual(adapters._speed(p, cfg)["prefill_tok_s"], (5, "tokens/s"))
            for rows in (events[1:], events[:-1], events[:2] + events[1:]):
                save(rows)
                with self.assertRaises(ValueError):
                    adapters._speed(p, cfg)
            save(events)
            for field, value in (
                ("concurrency", True), ("context_size", False), ("prompt_size", 32.0),
                ("response_size", 8.0), ("is_context_prefill_phase", 0),
            ):
                with self.subTest(summary_field=field):
                    changed = {**data, "benchmarks": [{**row, field: value}]}
                    (p / "benchy.json").write_text(json.dumps(changed))
                    with self.assertRaisesRegex(ValueError, "workload mismatch"):
                        adapters._speed(p, cfg)
            (p / "benchy.json").write_text(json.dumps(data))
            for index, field, value in (
                (1, "prompt_size", 32.0), (1, "response_size", 8.0),
                (2, "prompt_tokens", 1.5), (2, "prompt_tokens", True),
                (2, "total_tokens", 2.5), (2, "total_tokens", True),
            ):
                with self.subTest(event_index=index, event_field=field, value=value):
                    changed = list(events)
                    changed[index] = {**events[index], field: value}
                    save(changed)
                    with self.assertRaises(ValueError):
                        adapters._speed(p, cfg)
            save(events)
            for invalid_id in (False, 0.0):
                with self.subTest(prompt_id=invalid_id):
                    (p / "prompts.jsonl").write_text(json.dumps({"request_id": invalid_id, "sha256": "a" * 64}))
                    with self.assertRaisesRegex(ValueError, "prompt identity"):
                        adapters._speed(p, cfg)
            (p / "prompts.jsonl").write_text(json.dumps({"request_id": 0, "sha256": "a" * 64}))
            row["pp_throughput"]["mean"] = 900
            (p / "benchy.json").write_text(json.dumps(data))
            with self.assertRaisesRegex(ValueError, "summary differs"):
                adapters._speed(p, cfg)

    def test_llama_benchy_040_native_orchestration_with_fixture_timings(self):
        # Real package CLI, native runner, tokenizer/corpus and native output
        # serialization. Only the network timer and completion transport are fixtures.
        from importlib.metadata import PackageNotFoundError, version

        try:
            if version("llama-benchy") != "0.4.0":
                self.skipTest("optional pinned client environment")
            from llama_benchy.client import LLMClient, RequestResult
            from tokenizers import Tokenizer, models, pre_tokenizers
        except (PackageNotFoundError, ImportError):
            self.skipTest("optional pinned client environment")
        from contextlib import redirect_stdout
        from io import StringIO
        from deploy.lab_agent.workload_client import benchy

        async def generate(self, session, **params):
            result = RequestResult(
                start_ts=10,
                end_ts=10.4,
                first_response_ts=10.1,
                first_token_ts=10.2,
                prompt_tokens=8,
                total_tokens=3,
                token_timestamps=[10.2, 10.3, 10.4],
            )
            self._emit_request_end(params["progress"], params["request_id"], result)
            return result

        with (
            TemporaryDirectory() as tmp,
            mock.patch.dict(os.environ, {"HOME": tmp}),
            mock.patch.object(LLMClient, "measure_latency", new=mock.AsyncMock(return_value=0.02)),
            mock.patch.object(LLMClient, "run_generation", new=generate),
            redirect_stdout(StringIO()),
        ):
            root = Path(tmp)
            tok = Tokenizer(models.WordLevel({"x": 0, "y": 1, "[unk]": 2}, unk_token="[unk]"))
            tok.pre_tokenizer = pre_tokenizers.Whitespace()
            tok.save(str(root / "tokenizer.json"))
            (root / "input.txt").write_text("x y " * 40)
            cfg = {
                "case": "speed",
                "tokenizer_path": str(root),
                "corpus_path": str(root / "input.txt"),
                "pp": 8,
                "tg": 3,
                "runs": 2,
            }
            benchy(cfg, "http://fixture.invalid", root)
            scores = adapters._speed(root / "speed", cfg)
            self.assertAlmostEqual(scores["prefill_tok_s"][0], 100)
            self.assertAlmostEqual(scores["decode_tok_s"][0], 10)
            self.assertAlmostEqual(scores["ttft_ms"][0], 200)

    def test_one_token_benchmark_can_measure_only_ttft(self):
        cfg = {"pp": 8, "tg": 1, "runs": 1, "corpus": "a" * 64}
        case = dict(
            id="first-token", arm="A", adapter="llama-benchy", version="0.4.0", config=cfg,
            metrics=["ttft_ms"], checks=[], artifacts=adapters.BENCHY_FILES,
        )
        events = [
            dict(type="header", llama_benchy_version="0.4.0"),
            dict(type="request_start", request_id=0, prompt_size=8, response_size=1),
            dict(type="request_end", request_id=0, prompt_tokens=8, total_tokens=1, error=""),
            dict(type="bench_complete", status="ok"),
        ]
        row = dict(context_size=0, prompt_size=8, response_size=1, concurrency=1,
                   is_context_prefill_phase=False, e2e_ttft={"mean": 100, "values": [100]},
                   tg_throughput=None)
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            directory = root / "A/first-token"
            directory.mkdir(parents=True)
            (directory / "prompts.jsonl").write_text(json.dumps(dict(request_id=0, sha256="a" * 64)))

            def save_benchmark():
                (directory / "benchy.json").write_text(json.dumps({"version": "0.4.0", "benchmarks": [row]}))
                (directory / "progress.jsonl").write_text("\n".join(
                    json.dumps(dict(schema="llama-benchy-progress.v1", **event)) for event in events
                ))

            save_benchmark()
            observations, checks = adapters.score_case(REQ, case, root, "t0", "t1")
            self.assertEqual([(o["metric"], o["value"]) for o in observations], [("ttft_ms", 100)])
            self.assertEqual(checks, [])
            case["metrics"].append("decode_tok_s")
            with self.assertRaisesRegex(ValueError, "decode_tok_s"):
                adapters.score_case(REQ, case, root, "t0", "t1")
            # Even with a larger token ceiling, the model may finish after one.
            cfg["tg"] = row["response_size"] = events[1]["response_size"] = 4
            save_benchmark()
            with self.assertRaisesRegex(ValueError, "missing benchmark samples for decode_tok_s"):
                adapters.score_case(REQ, case, root, "t0", "t1")

            # A summary cannot supply a decode sample for an early one-token completion.
            row["tg_throughput"] = {"mean": 123, "values": [123]}
            save_benchmark()
            with self.assertRaisesRegex(ValueError, "decode_tok_s"):
                adapters.score_case(REQ, case, root, "t0", "t1")

            # TTFT still covers both runs when only the second has a decode interval.
            cfg["runs"] = 2
            events[3:3] = [{**events[1], "request_id": 1}, {**events[2], "request_id": 1, "total_tokens": 3}]
            (directory / "prompts.jsonl").write_text("\n".join(
                json.dumps(dict(request_id=i, sha256="a" * 64)) for i in (0, 1)
            ))
            row["e2e_ttft"] = {"mean": 100, "values": [110, 90]}
            row["tg_throughput"] = {"mean": 123, "values": [123, 123]}
            save_benchmark()
            with self.assertRaisesRegex(ValueError, "decode_tok_s"):
                adapters.score_case(REQ, case, root, "t0", "t1")
            case["metrics"] = ["ttft_ms"]
            observations, _ = adapters.score_case(REQ, case, root, "t0", "t1")
            self.assertEqual([(o["value"], o["sample_count"]) for o in observations], [(100, 2)])

    def test_infer_check_replays_native_scores_and_rejects_missing_responses(self):
        case = {
            "id": "repeat",
            "arm": "A",
            "adapter": "infer-check",
            "version": "0.2.6",
            "config": {"prompt": "hello", "runs": 2, "max_tokens": 4},
            "metrics": ["determinism_score"],
            "checks": ["identical_outputs"],
            "artifacts": ["determinism.json"],
        }
        sample = {
            "text": "hello",
            "prompt_wire": "hello",
            "model_id": "lab-engine",
            "usage": {"prompt_tokens": 3, "completion_tokens": 1},
        }
        raw = {
            "prompt": "hello",
            "samples": [sample, {**sample, "text": "different"}],
            "summary": {"prompt_id": "repeat", "identical_count": 1, "num_runs": 2, "determinism_score": 0.5},
        }
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "A/repeat"
            path.mkdir(parents=True)
            (path / "determinism.json").write_text(json.dumps(raw))
            observations, checks = adapters.score_case(REQ, case, root, "t0", "t1")
            self.assertEqual(observations[0]["value"], 0.5)
            self.assertEqual(checks[0]["status"], "fail")
            for field, value in (("identical_count", True), ("identical_count", 1.0), ("num_runs", 2.0)):
                with self.subTest(invalid_summary_field=field, value=value):
                    changed = {**raw, "summary": {**raw["summary"], field: value}}
                    (path / "determinism.json").write_text(json.dumps(changed))
                    with self.assertRaisesRegex(ValueError, "score/coverage"):
                        adapters.score_case(REQ, case, root, "t0", "t1")
            raw["samples"].pop()
            (path / "determinism.json").write_text(json.dumps(raw))
            with self.assertRaisesRegex(ValueError, "missing responses"):
                adapters.score_case(REQ, case, root, "t0", "t1")

    def test_infer_check_026_native_client_with_isolated_http_transport(self):
        import asyncio
        from importlib.metadata import PackageNotFoundError, version

        try:
            if version("infer-check") != "0.2.6":
                self.skipTest("optional pinned client environment")
            import httpx
        except (PackageNotFoundError, ImportError):
            self.skipTest("optional pinned client environment")
        from deploy.lab_agent.workload_client import infer_check

        standard_client = httpx.AsyncClient
        seen = []

        def respond(request):
            seen.append((request.url.path, json.loads(request.content)))
            return httpx.Response(
                200,
                json={
                    "model": "lab-engine",
                    "choices": [{"text": " OK"}],
                    "usage": {"prompt_tokens": 2, "completion_tokens": 1},
                },
            )

        def isolated(**kwargs):
            return standard_client(transport=httpx.MockTransport(respond), **kwargs)

        with TemporaryDirectory() as temp, mock.patch.object(httpx, "AsyncClient", side_effect=isolated):
            path = Path(temp)
            cfg = {"prompt": "hello", "runs": 2, "max_tokens": 4, "case": "repeat"}
            asyncio.run(infer_check(cfg, "http://fixture.invalid", path))
            result = json.loads((path / "determinism.json").read_text())
            self.assertEqual(result["summary"]["determinism_score"], 1.0)
            self.assertEqual(len(result["samples"]), 2)
            self.assertEqual(seen[0], seen[1])
            self.assertEqual(seen[0][0], "/v1/completions")
            self.assertEqual(seen[0][1]["prompt"], cfg["prompt"])

    def test_client_partial_recovery_uses_only_registered_paths(self):
        backend = docker.DockerBackend(PROFILE)
        req = {**REQ, "cases": [{"id": "repeat", "arm": "A", "adapter": "infer-check"}]}

        def cat(*argv, **kw):
            self.assertEqual(argv[:3], ("exec", ID, "head"))
            if argv[-1].endswith("samples.jsonl"):
                kw["out"].write(b"partial")
                return b""
            raise docker.CommandError("no output")

        with TemporaryDirectory() as tmp, mock.patch.object(docker, "_docker", side_effect=cat):
            root = Path(tmp)
            backend._salvage(ID, "test-client", root, req, time.monotonic() + 2)
            self.assertEqual((root / "recovered/A/repeat/samples.jsonl.partial").read_bytes(), b"partial")
            self.assertFalse((root / "A/repeat/determinism.json").exists())

    def test_cleanup_stops_exact_started_container_after_journal_crash(self):
        backend = docker.DockerBackend(PROFILE)
        row = dict(kind="container", name="test-engine", object_id=ID, state="start_intent", generation=1)
        labels = docker._labels("spark", "a", 1, "test-engine")
        base = {"Id": ID, "Name": "/test-engine", "Config": {"Labels": labels}}
        states = [
            {**base, "State": {"Running": True}},
            {**base, "State": {"Running": False, "ExitCode": 137, "OOMKilled": True}},
            None,
        ]
        with (
            TemporaryDirectory() as tmp,
            mock.patch.object(docker, "_inspect", side_effect=states),
            mock.patch.object(backend, "_salvage") as salvage,
            mock.patch.object(backend, "_shutdown_engine") as grace,
            mock.patch.object(backend, "ownership_inventory", return_value=[]),
            mock.patch.object(backend, "_gpu"),
            mock.patch.object(docker, "_docker") as cli,
        ):
            result = backend.cleanup(REQ, [row], Path(tmp))
            self.assertEqual(grace.call_args.args[0], ID)
            self.assertEqual(salvage.call_args.args[0], ID)
            self.assertEqual(
                [c.args for c in cli.call_args_list],
                [("container", "stop", "--time", "1", ID), ("container", "rm", ID)],
            )
            self.assertTrue(result["containers"][0]["oom_killed"])

    def test_freezes_client_before_diagnostic_finalize_and_resumes_after_engine_removal(self):
        backend = docker.DockerBackend(PROFILE)
        engine, client = "e" * 64, "c" * 64
        rows = [
            dict(kind="container", name=name, object_id=oid, generation=1, state="started")
            for name, oid in [("lab-client", client), ("lab-profile", engine)]
        ]
        state = {
            row["object_id"]: {
                "Id": row["object_id"],
                "Name": row["name"],
                "State": {"Running": True, "Paused": False},
                "Config": {"Labels": docker._labels("spark", "a", 1, row["name"])},
            }
            for row in rows
        }
        calls = []

        def command(*args, **kw):
            calls.append(args)
            if args[0] in ("pause", "unpause"):
                state[args[1]]["State"]["Paused"] = args[0] == "pause"
            if args[:2] == ("container", "stop"):
                state[args[-1]]["State"]["Running"] = False
            if args[:2] == ("container", "rm"):
                del state[args[-1]]
            return b""

        def inspect(_kind, ref, **_kw):
            return state.get(ref)

        with (
            TemporaryDirectory() as temp,
            mock.patch.object(docker, "_docker", side_effect=command),
            mock.patch.object(docker, "_inspect", side_effect=inspect),
            mock.patch.object(backend, "_gpu"),
            mock.patch.object(backend, "ownership_inventory", return_value=[]),
            mock.patch.object(backend, "_shutdown_engine"),
            mock.patch.object(backend, "_salvage"),
        ):
            result = backend.cleanup(REQ, rows, Path(temp))
        self.assertEqual(result["cleanup_status"], "clean")
        self.assertEqual(calls[0], ("pause", client))
        self.assertLess(
            calls.index(("exec", engine, "nsys", "stop", "--session=labcapture")),
            calls.index(("container", "rm", engine)),
        )
        self.assertLess(calls.index(("container", "rm", engine)), calls.index(("unpause", client)))
        self.assertEqual(calls[-1], ("container", "rm", client))

    @skipUnless(os.environ.get("SPARK_AGENT_CPU_DOCKER_TEST") == "1", "opt-in disposable CPU container test")
    def test_disposable_cpu_image(self):
        image = os.environ["SPARK_AGENT_CPU_TEST_IMAGE"]
        self.assertRegex(image, docker.IMAGE)
        meta = json.loads(docker._docker("image", "inspect", image))[0]
        self.assertIn(image, meta["RepoDigests"])
        self.assertFalse(meta["Config"].get("Volumes"))
        name = "spark-agent-cpu-test-" + uuid.uuid4().hex
        labels = docker._labels("selftest", "fixture", 1, name)
        flags = [x for k, v in labels.items() for x in ("--label", k + "=" + v)]
        oid = (
            docker._docker(
                "create",
                "--name",
                name,
                "--pull=never",
                "--runtime",
                "runc",
                "--network",
                "none",
                "--read-only",
                "--cap-drop",
                "ALL",
                "--pids-limit",
                "16",
                "--memory",
                "32m",
                *flags,
                "--entrypoint",
                "/bin/sh",
                image,
                "-c",
                "printf tested",
            )
            .decode()
            .strip()
        )
        try:
            self.assertIsNotNone(docker._owned("container", oid, labels))
            self.assertEqual(docker._docker("start", "--attach", oid), b"tested")
        finally:
            if docker._owned("container", oid, labels):
                docker._docker("rm", "-f", oid)
