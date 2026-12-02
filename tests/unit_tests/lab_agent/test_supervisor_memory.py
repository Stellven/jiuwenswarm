"""Linux supervisor measurements with synthetic file I/O and a real HTTP worker."""

import json
import os
from pathlib import Path
import secrets
import select
import signal
import subprocess
import sys
import tempfile
import time
import unittest

from deploy.lab_agent.offline_demo import FixtureBackend, setup
from jiuwenswarm.lab_agent.__main__ import serve
from jiuwenswarm.lab_agent.client import Client


class StreamingFixture(FixtureBackend):
    def execute(self, request, assets, directory, **callbacks):
        (directory.parent.parent / "running").touch()
        # A slow, known-size producer makes both phases repeatably observable.
        block = b"x" * (1 << 18)
        with (directory / "synthetic-stream.bin").open("xb") as output:
            for _ in range(32):
                output.write(block)
                time.sleep(0.01)
        return super().execute(request, assets, directory, **callbacks)


def worker(root):
    request, _, agent = setup(root, StreamingFixture())
    (root / "request.json").write_text(json.dumps(request))
    tokens = json.loads((root / "roles.json").read_bytes())
    serve(agent, 0, tokens)


def sample(pid):
    fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    return int(fields[21]) * os.sysconf("SC_PAGE_SIZE"), (int(fields[11]) + int(fields[12])) / os.sysconf(
        "SC_CLK_TCK"
    )


@unittest.skipUnless(sys.platform == "linux", "requires Linux procfs")
class SupervisorMemory(unittest.TestCase):
    def test_idle_and_active_same_process_and_cadence(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tokens = {k: secrets.token_hex(32) for k in ("reader", "control", "receipt")}
            (root / "roles.json").write_text(json.dumps(tokens))
            os.chmod(root / "roles.json", 0o600)
            src = Path(__file__).resolve()
            env = dict(
                os.environ,
                PYTHONDONTWRITEBYTECODE="1",
                PYTHONPATH=os.pathsep.join([str(src.parents[3]), str(src.parent)]),
            )
            with subprocess.Popen(
                [
                    sys.executable,
                    "-B",
                    "-c",
                    "from pathlib import Path; import sys; from test_supervisor_memory import worker; worker(Path(sys.argv[1]))",
                    str(root),
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                env=env,
                text=True,
            ) as proc:
                try:
                    self.assertTrue(select.select([proc.stderr], [], [], 10)[0], "worker did not start")
                    line = proc.stderr.readline()
                    self.assertTrue(line.startswith("Lab Agent listening on 127.0.0.1:"), line)
                    port = int(line.rsplit(":", 1)[1])
                    cadence = 0.01
                    idle = []
                    for _ in range(25):
                        idle.append(sample(proc.pid))
                        time.sleep(cadence)
                    reader = Client(port, tokens["reader"])
                    request = json.loads((root / "request.json").read_bytes())
                    job = Client(port, tokens["control"]).json("jobs", request)
                    endpoint = "jobs/" + job["attempt_id"]
                    end = time.monotonic() + 10
                    active = []
                    while time.monotonic() < end:
                        if (root / "running").exists():
                            active.append(sample(proc.pid))
                            if len(active) % 10 == 1 and reader.json(endpoint)["manifest_sha256"]:
                                break
                        time.sleep(cadence)
                    self.assertEqual(reader.json(endpoint)["execution_outcome"], "completed")
                    self.assertGreater(len(active), 10)
                    for label, values, target in [("idle", idle, 128), ("fixture active", active, 256)]:
                        peak = max(value[0] for value in values) / (1 << 20)
                        cpu = values[-1][1] - values[0][1]
                        print(
                            f"{label}: {peak:.2f} MiB sampled peak RSS, {cpu:.2f} CPU-s, {len(values)} samples, 10 ms cadence"
                        )
                        self.assertLessEqual(peak, target)
                finally:
                    if proc.poll() is None:
                        proc.send_signal(signal.SIGTERM)
                        try:
                            proc.wait(6)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                            proc.wait()
