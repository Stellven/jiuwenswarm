"""Exercise the operator HTTP boundary, real worker restart and collector handshake together."""
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import secrets
import sqlite3
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch
from urllib.request import build_opener, ProxyHandler, Request

import collect
from ops_state import atomic_json, read_json
from test_collect import make_factory, make_reader, studio_endpoint


PACKAGE = Path(__file__).resolve().parents[1]


@contextmanager
def node_process(args, env):
    with subprocess.Popen(["node", *args], cwd=PACKAGE, stdout=subprocess.PIPE, text=True, env=env) as proc:
        try:
            yield proc
        finally:
            if proc.poll() is None:
                proc.terminate()
            proc.wait(timeout=10)
            proc.stdout.close()


def wait_for(proc, read):
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise AssertionError(f"Worker exited early: {proc.stdout.read()}")
        try:
            value = read()
            if value:
                return value
        except FileNotFoundError:
            pass
        time.sleep(.05)
    raise AssertionError("Timed out waiting for a published worker transition")


class ServiceTest(unittest.TestCase):
    def test_start_over_http_and_resume_warmup_after_restart(self):
        with tempfile.TemporaryDirectory() as temp, studio_endpoint([]) as studio:
            root = Path(temp)
            factory, run_store, ops = root / "checkout", root / "runs", root / "operations"
            factory.mkdir()
            (factory / "README.md").write_text("# Factory\nStudio runs the scheduler and workers.\n")
            make_factory(run_store, "example-task")
            reader, _, run, origin = make_reader(root, "observer", run_store, "example-task")
            config = root / "instances.json"
            atomic_json(config, {"studios": [{"id": "acceptance", "url": studio, "root": str(run_store), "origin_root": origin}]})
            key = secrets.token_hex(32)
            env = {**os.environ, "RSI_OPERATIONS_DIR": str(ops), "RSI_OPERATOR_TOKEN": key}
            subprocess.run(["node", "rsi/cli/index.js", "init", "--workspace", str(ops / "controller"),
                            "--factory", str(factory)], cwd=PACKAGE, check=True, capture_output=True)
            listen = """
              import {createCockpitServer} from './operations/cockpit/server.mjs';
              const s = createCockpitServer({stateDir:process.env.RSI_OPERATIONS_DIR,operatorToken:process.env.RSI_OPERATOR_TOKEN});
              s.listen(0,'127.0.0.1',()=>console.log(s.address().port));
            """
            with patch.dict(os.environ, {"RSI_STUDIO_INSTANCES": str(config)}), (
                    patch.object(collect, "inspect_containers", return_value=([reader], []))), (
                    patch.object(collect, "native_studios", return_value=[])), (
                    node_process(["--input-type=module", "-e", listen], env)) as server:
                collect.publish_status(ops)
                url = "http://127.0.0.1:" + server.stdout.readline().strip()
                http = build_opener(ProxyHandler({}))
                headers = {"Origin": url, "X-RSI-Operator": key, "Content-Type": "application/json"}
                start = dict(action="start", expected=None, mode="Manual", modeVersion="initial", tokens=120000, days=1)
                with http.open(Request(url + "/operator/orchestration", data=json.dumps(start).encode(), headers=headers),
                               timeout=10) as response:
                    self.assertTrue(json.load(response)["ok"])
                daemon = ["operations/orchestrator.mjs"]
                with node_process(daemon, env) as worker:
                    epoch = wait_for(worker, lambda: (ops / "orchestrator/discover").read_text())
                view = collect.publish_status(ops)
                self.assertEqual(view["topology_epoch"], epoch)
                self.assertEqual(view["studios"][0]["runs"], [run])
                with node_process(daemon, env) as resumed:
                    wait_for(resumed, lambda: read_json(ops / "orchestrator/status.json")["state"] == "Watching for diagnosis requests")
                collect.publish_status(ops)
                with http.open(Request(url + "/status.json", headers=headers), timeout=10) as response:
                    status = json.load(response)
                self.assertEqual(status["orchestration"]["mode"], "Manual")
                self.assertEqual(status["usage"]["level"], "A1")
                self.assertEqual(status["sources"]["matchedRuns"], 1)
                self.assertGreater(status["map"]["files"], 0)
                with closing(sqlite3.connect(ops / "controller/journal.sqlite")) as db:
                    for event in ("orchestration_start", "orchestration_warm", "map_published"):
                        self.assertEqual(db.execute("SELECT count(*) FROM events WHERE type=?", (event,)).fetchone(), (1,))
