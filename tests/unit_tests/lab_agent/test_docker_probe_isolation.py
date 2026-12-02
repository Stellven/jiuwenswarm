"""Check the effective Docker host boundary independently of a successful probe return."""

import copy
import io
import os
from pathlib import Path
import runpy
import sys
import tempfile
import unittest

from jiuwenswarm.lab_agent import docker_backend, probe_contract
from jiuwenswarm.lab_agent.docker_probe import DockerProbeBackend


fake = runpy.run_path(str(Path(__file__).with_name("fake_docker_cli.py")))


class ProbeIsolationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.paths = {k: self.root / k for k in ("spool", "scratch", "source", "cache", "lock", "journal")}
        self.conf = {
            "paths": self.paths,
            "credential_files": {"control": self.root / "control.key"},
            "docker": {
                "mode": probe_contract.MODE,
                "owner": "node",
                "engine_image": fake["REPO_PIN"],
                "cpus": 1,
                "pids": 16,
                "memory_bytes": 64 << 20,
                "log_bytes": 4096,
                "stop_grace_s": 1,
            },
        }
        self.backend = DockerProbeBackend(self.conf)
        self.attempt = "qualification"
        self.arm = {"id": "probe", "input": "1" * 64}
        self.request = {
            "attempt_id": self.attempt,
            "arms": [self.arm],
            "cases": [probe_contract.probe_case("probe")],
        }
        self.scratch = self.paths["scratch"] / "g1-qualification"
        self.evidence = self.paths["spool"] / self.attempt
        self.asset = self.paths["cache"] / "objects" / self.arm["input"]
        for directory in (
            self.paths["spool"],
            self.paths["scratch"],
            self.scratch,
            self.evidence,
            self.asset,
        ):
            directory.mkdir(mode=0o700, parents=True)
        (self.asset / "input.txt").write_bytes(probe_contract.INPUT_BYTES)
        (self.asset / "input.txt").chmod(0o444)

    def directories(self):
        return self.backend._directories(
            self.request, 1, {self.arm["input"]: self.asset}, self.evidence, self.scratch
        )

    def test_output_write_mount_stays_separate_from_the_sealed_copy(self):
        mounts = self.directories()
        self.assertEqual([dest for _, dest, _ in mounts], ["/input/input.txt", "/output", "/scratch"])
        self.assertEqual([ro for _, _, ro in mounts], [True, False, False])
        output = mounts[1][0]
        for private in self.paths.values():
            self.assertFalse(output.is_relative_to(private))
        self.assertEqual(output.stat().st_mode & 0o777, 0o700)
        (output / "output.txt").write_bytes(probe_contract.OUTPUT_BYTES)
        self.backend._capture_output(self.request, 1, self.evidence)
        (output / "output.txt").write_bytes(b"later write")
        snap = self.evidence / "probe" / "docker-probe" / "output.txt"
        self.assertEqual(snap.read_bytes(), probe_contract.OUTPUT_BYTES)

    def test_symlinked_shared_and_dirty_mounts_fail_before_create(self):
        with self.subTest("symlink"):
            source = self.asset / "input.txt"
            renamed = self.root / "other"
            source.rename(renamed)
            source.symlink_to(renamed)
            with self.assertRaises(ValueError):
                self.directories()
            source.unlink()
            renamed.rename(source)
        with self.subTest("shared"):
            self.scratch.chmod(0o777)
            with self.assertRaises(ValueError):
                self.directories()
            self.scratch.chmod(0o700)
        with self.subTest("dirty"):
            (self.scratch / "probe.marker").touch()
            with self.assertRaises(ValueError):
                self.directories()
        with self.subTest("credential path overlap"):
            self.conf["credential_files"]["control"] = self.backend.output_root / "private.key"
            with self.assertRaises(ValueError):
                DockerProbeBackend(self.conf)

    def test_only_expected_inspected_container_can_start(self):
        mounts = self.directories()
        budget = {"scratch_bytes": 2 << 20, "evidence_bytes": 2 << 20, "case_s": 5}
        args = self.backend._create_args("example", {}, mounts, budget)
        obj = fake["record"](args)
        expected = self.backend._limits(obj, mounts, budget, fake["IMAGE_ID"])
        self.assertEqual(expected["NetworkMode"], "none")
        changes = [
            ("Config", "User", "0:0" if os.getuid() != 0 else "12345:12345"),
            ("Config", "Cmd", ["different"]),
            ("Config", "Entrypoint", ["different"]),
            ("Config", "Healthcheck", {"Test": ["CMD", "other"]}),
            ("HostConfig", "CapDrop", []),
            ("HostConfig", "CapAdd", ["SYS_ADMIN"]),
            ("HostConfig", "SecurityOpt", []),
            ("HostConfig", "Privileged", True),
            ("HostConfig", "DeviceRequests", [{"Capabilities": [["gpu"]]}]),
            ("HostConfig", "NetworkMode", "host"),
            ("HostConfig", "PidMode", "host"),
            ("HostConfig", "ReadonlyRootfs", False),
            ("HostConfig", "MemorySwap", -1),
            ("HostConfig", "PidsLimit", 0),
            ("HostConfig", "NanoCpus", 0),
            ("HostConfig", "Ulimits", []),
            ("HostConfig", "PortBindings", {"80/tcp": [{"HostPort": "8080"}]}),
        ]
        for part, key, replacement in changes:
            with self.subTest(setting=key):
                modified = copy.deepcopy(obj)
                modified[part][key] = replacement
                with self.assertRaises(ValueError):
                    self.backend._limits(modified, mounts, budget, fake["IMAGE_ID"])
        for change in ("writable-input", "wrong-source", "extra-mount"):
            with self.subTest(mount=change):
                modified = copy.deepcopy(obj)
                if change == "writable-input":
                    modified["Mounts"][0]["RW"] = True
                elif change == "wrong-source":
                    modified["Mounts"][0]["Source"] = "/var/run/docker.sock"
                else:
                    modified["Mounts"].append({"Type": "tmpfs", "Destination": "/unowned", "RW": True})
                with self.assertRaises(ValueError):
                    self.backend._limits(modified, mounts, budget, fake["IMAGE_ID"])

    def test_received_output_symlinks_and_hardlinks_never_enter_spool(self):
        mounts = self.directories()
        output = mounts[1][0] / "output.txt"
        secret = self.root / "local"
        secret.write_bytes(b"private")
        for link in (lambda: output.symlink_to(secret), lambda: os.link(secret, output)):
            link()
            with self.assertRaises(ValueError):
                self.backend._capture_output(self.request, 1, self.evidence)
            output.unlink()
        self.assertEqual(list(self.evidence.iterdir()), [])

    def test_docker_stderr_byte_budget_preserves_bounded_prefix(self):
        stdout, stderr = io.BytesIO(), io.BytesIO()
        with self.assertRaisesRegex(ValueError, "byte budget"):
            docker_backend._command(
                [sys.executable, "-c", "import sys; print('x'*100,file=sys.stderr)"],
                limit=25,
                out=stdout,
                err_out=stderr,
            )
        self.assertEqual(stderr.getvalue(), b"x" * 25)
        self.assertFalse(stdout.getvalue())

    def test_docker_unredirected_stderr_shares_stdout_byte_budget(self):
        command = [sys.executable, "-c", "import os; os.write(1, b'OK'); os.write(2, b'warn')"]
        self.assertEqual(docker_backend._command(command, limit=6), b"OK")
        with self.assertRaisesRegex(ValueError, "byte budget"):
            docker_backend._command(command, limit=5)

    def test_docker_stderr_only_command_obeys_byte_budget(self):
        command = [sys.executable, "-c", "import os; os.write(2, b'x' * 32768)"]
        with self.assertRaisesRegex(ValueError, "byte budget"):
            docker_backend._command(command, limit=1024)

    def test_docker_stderr_at_limit_preserves_command_error(self):
        command = [sys.executable, "-c", "import sys; sys.stderr.write('failed'); sys.exit(2)"]
        with self.assertRaisesRegex(docker_backend.CommandError, "^failed$"):
            docker_backend._command(command, limit=6)
