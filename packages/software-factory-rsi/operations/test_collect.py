"""Exercise Studio discovery and the read-only observer evidence boundary."""
from contextlib import closing, contextmanager
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch

import collect
from local_observer import review
from ops_state import atomic_json, controller_snapshot, database_snapshot, read_json, stamp


@contextmanager
def studio_endpoint(requests):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            self.send_response(200 if self.path == collect.SCHEDULER_ENDPOINT else 405)
            self.end_headers()
            self.wfile.write(b'{"ready_for_rehearse":true}')

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


def make_reader(base, studio, factory, task):
    state = base / studio
    state.mkdir()
    journal = state / "observer.sqlite"
    origin = "/studio/" + studio + "/scheduler"
    home = origin + "/sched-example"
    run = collect.run_id(home, task)
    data = dict(schema="software-factory-rsi/observed-report/1", run_id=run, request_id="request",
                artifact=dict(sha256="9" * 64))
    receipt = json.dumps(data, separators=(",", ":"))
    identity = json.dumps(dict(request_id="request", run_id=run, sha256="9" * 64), separators=(",", ":"))
    report_id = "m2-report/" + hashlib.sha256(identity.encode()).hexdigest()
    with closing(sqlite3.connect(journal)) as db:
        db.executescript("""
            CREATE TABLE observer_state(slot, source, last_poll_at, last_error);
            CREATE TABLE runs(seq, run_id, task_id, source_home, discovered_at);
            CREATE TABLE reports(seq, id, run_id, request_id, sha256, record_sha256, packet);
        """)
        db.execute("INSERT INTO observer_state VALUES(1,?,?,NULL)",
                   (json.dumps(dict(factory_home=origin, origin_home=None)), stamp()))
        db.execute("INSERT INTO runs VALUES(1,?,?,?,?)", (run, task, home, stamp()))
        db.execute("INSERT INTO reports VALUES(1,?,?,?,?,?,?)",
                   (report_id, run, "request", "9" * 64, hashlib.sha256(receipt.encode()).hexdigest(), receipt))
        db.commit()
    return dict(
        Id=studio, Name="/" + studio, State=dict(Running=True), Config={},
        Args=["rsi/cli/index.js", "observe", "--workspace", "/state", "--home", origin],
        Mounts=[dict(Type="bind", Source=str(factory), Destination=origin, RW=False),
                dict(Type="bind", Source=str(state), Destination="/state", RW=True)],
    ), journal, run, origin


def make_factory(path, task):
    home = path / "sched-example"
    home.mkdir(parents=True)
    with closing(sqlite3.connect(home / "factory.sqlite")) as db:
        db.execute("CREATE TABLE tasks(task_id, created)")
        db.execute("INSERT INTO tasks VALUES(?,1)", (task,))
        db.commit()


def content_hashes(root):
    return {file.relative_to(root): hashlib.sha256(file.read_bytes()).hexdigest()
            for file in root.rglob("*") if file.is_file()}


class CollectorTests(unittest.TestCase):
    def test_only_a_completed_live_run_with_matching_handoff_supplies_future_evidence(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp).resolve()
            version, run = "a"*64, "b"*24
            (home/"sessions").mkdir()
            (home/"planner_handoff").mkdir()
            graph = home/"planner_handoff/graph.json"
            graph.write_text(json.dumps(dict(compiler_version=version)))
            proof = dict(planner_handoff=dict(run_id=run, outputs={"graph.json":hashlib.sha256(graph.read_bytes()).hexdigest()}))
            with closing(sqlite3.connect(home/"factory.sqlite")) as db:
                db.execute('CREATE TABLE observations(task_id,obs_id,kind,"values")')
                for kind, obs, value in [("release_contract","pin",proof),("replan_request","q",{}),
                                         ("replan_result","r",dict(request_id="q",outcome="revised"))]:
                    db.execute("INSERT INTO observations VALUES(?,?,?,?)",("task",obs,kind,json.dumps(value)))
                db.commit()
            meta=dict(compiler_version=version,mode="live",run_id=run,planner_handoff_receipt="pin")
            self.assertIsNone(collect.later_planner_check(home,meta,run,"task"))
            (home/"sessions/task.state.json").write_text(json.dumps(dict(outcome="accept",finished=12345)))
            result=collect.later_planner_check(home,meta,run,"task")
            self.assertEqual((result["version"],result["revisions"],result["outcome"]),(version,1,"accept"))
            self.assertIsNone(collect.later_planner_check(home,dict(meta,mode="rehearse"),run,"task"))
            graph.write_text("{}")
            self.assertIsNone(collect.later_planner_check(home,meta,run,"task"))

    def test_mailbox_identity_uses_the_studio_endpoint_and_exact_peer(self):
        def studio(value):
            return dict(listener="listener", root="/scheduler", active=True, _mailbox=value)

        rows = [studio("https://user:password@192.0.2.21:8756/private?token=test"),
                studio("http://[2001:db8::2]:8757"), studio("/local/mailbox"),
                studio("https://unknown.example"), studio(None)]
        peers = {"one": dict(HostName="device-a", TailscaleIPs=["192.0.2.21"], Online=True),
                 "two": dict(HostName="device-b", TailscaleIPs=["2001:db8::2"], Online=False)}
        with patch.object(collect, "command", return_value=json.dumps({"Peer": peers})) as command:
            identities = collect.studio_devices(rows)
            command.assert_called_once_with("tailscale", "status", "--json")
        self.assertEqual([row["labState"] for row in identities],
                         ["Mailbox peer online", "Mailbox peer offline", "Local directory mailbox",
                          "Configured mailbox", "No verified Lab device"])
        self.assertEqual(identities[0]["labDevices"], [dict(id="192.0.2.21:8756", hostname="device-a", model=None)])
        self.assertEqual(identities[1]["labDevices"][0]["hostname"], "device-b")
        self.assertEqual(identities[2]["labDevices"], [])
        self.assertIsNone(identities[3]["labDevices"][0]["hostname"])
        self.assertNotIn("password", json.dumps([rows, identities]))

    @unittest.skipUnless(os.name == "posix", "Linux mount namespace layout")
    def test_runtime_pid_uses_kernel_mounts_without_docker_or_proc_root(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp).resolve()
            root, state, proc = base / "factory", base / "state", base / "proc"
            for folder in (root, state, proc / "123", proc / "self"):
                folder.mkdir(parents=True)
            journal = state / "observer.sqlite"
            journal.touch()
            pid = base / "init.pid"
            pid.write_text("123")
            (proc / "123/cmdline").write_bytes(b"node\0rsi/cli/index.js\0observe\0--home\0/store\0--workspace\0/journal\0")
            (proc / "self/mountinfo").write_text("1 0 8:0 / / ro - ext4 /dev/demo rw\n")
            mounts = (f"3 2 8:0 {root} /store ro - ext4 /dev/demo rw\n"
                      f"4 2 8:0 {state} /journal rw - ext4 /dev/demo rw\n")
            table = proc / "123/mountinfo"
            item = dict(id="observer", root=str(root), mount="/store", pid_file=str(pid), journal=str(journal))
            for content, expected in [(mounts, True), (mounts.replace("/store ro", "/store rw"), False),
                                      (mounts.replace(str(state), str(root)), False),
                                      (mounts + f"5 2 8:0 {root} /alias rw - ext4 /dev/demo rw\n", False)]:
                table.write_text(content)
                self.assertEqual(collect.native_observer(item, proc)["read_only"], expected)
            pid.write_text("999")
            self.assertFalse(collect.native_observer(item, proc)["read_only"])

    def test_standalone_requires_named_read_only_observer_matching_root_and_task(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp).resolve()
            task = "operator-crossbuild"
            make_factory(base / "producer", task)
            factory = (base / "producer/sched-example").rename(base / "producer/factory")
            reader, journal, _, origin = make_reader(base, "reader", factory, task)
            with closing(sqlite3.connect(journal)) as db:
                db.execute("UPDATE runs SET run_id=?,source_home=?", (collect.run_id(origin, task), origin))
                db.execute("DELETE FROM reports")
                db.commit()
            config = base / "instances.json"
            entry = dict(id="selected", container="reader", standalone_root=str(factory))
            with patch.dict(os.environ, {"RSI_STUDIO_INSTANCES": str(config)}), (
                patch.object(collect, "inspect_containers", return_value=([reader], []))
            ), patch.object(collect, "native_studios", return_value=[]):
                def discover():
                    atomic_json(config, {"observers": [entry]})
                    studios, [observer], failures = collect.topology(base / "operations")
                    self.assertEqual(studios, [])
                    return observer, failures
                observer, failures = discover()
                self.assertFalse(failures)
                self.assertEqual(observer["_report_source"]["standalone_observer"], "selected")
                self.assertEqual(observer["standalone_run"], collect.run_id(origin, task))
                entry["standalone_root"] = str(factory.parent)
                self.assertNotIn("standalone_run", discover()[0])
                entry["standalone_root"] = str(factory)
                reader["Mounts"][0]["RW"] = True
                self.assertNotIn("standalone_run", discover()[0])
                reader["Mounts"][0]["RW"] = False
                with closing(sqlite3.connect(journal)) as db:
                    db.execute("DELETE FROM runs")
                    db.commit()
                self.assertNotIn("standalone_run", discover()[0])

    def test_compose_studio_and_observer_use_the_same_named_volume_subpath(self):
        with tempfile.TemporaryDirectory() as temp:
            volumes = Path(temp)
            studio_data = volumes / "factory_studio-data" / "_data"
            observer_state = volumes / "factory_rsi-observer-state" / "_data"
            studio_home = "/home/studio/.jiuwenswarm"
            scheduler_home = studio_home + "/factory-scheduler"
            studio = dict(Id="studio", Name="/factory-studio-1", State=dict(Running=True),
                          Config=dict(Labels={"com.docker.compose.service": "studio"},
                                      Env=["HOME=/home/studio", "FRONTEND_PORT=5175"]),
                          NetworkSettings=dict(Ports={"5175/tcp": [dict(HostIp="127.0.0.1", HostPort="5175")]}),
                          Mounts=[dict(Type="volume", Source=str(studio_data), Destination=studio_home, RW=True)])
            observer = dict(Id="reader", Name="/factory-rsi-observer-1", State=dict(Running=True), Config={
                "Cmd": ["node", "rsi/cli/index.js", "observe", "--workspace", "/var/lib/rsi-observer", "--home", scheduler_home],
            }, HostConfig=dict(Mounts=[dict(Target=scheduler_home, VolumeOptions=dict(Subpath="factory-scheduler"))]),
                Mounts=[
                    dict(Type="volume", Source=str(studio_data), Destination=scheduler_home, RW=False),
                    dict(Type="volume", Source=str(observer_state), Destination="/var/lib/rsi-observer", RW=True),
                ])
            [host] = collect.docker_studios([studio, observer])
            self.assertEqual(host["url"], "http://127.0.0.1:5175")
            self.assertEqual(host["origin_root"], scheduler_home)
            for reported_source in (studio_data, studio_data / "factory-scheduler"):
                observer["Mounts"][0]["Source"] = str(reported_source)
                [reader] = collect.docker_observers([studio, observer], [])
                self.assertEqual(Path(host["root"]).resolve(), Path(reader["root"]))
                self.assertTrue(reader["read_only"])
                self.assertEqual(reader["origin_root"], scheduler_home)
                self.assertEqual(Path(reader["journal"]), observer_state / "observer.sqlite")
            observer["Mounts"].append(dict(Type="bind", Source=str(studio_data / "factory-scheduler" / "run"),
                                           Destination="/other", RW=True))
            [reader] = collect.docker_observers([observer], [])
            self.assertFalse(reader["read_only"])

    def test_multiple_studios_read_real_stores_and_recover_from_bad_receipt(self):
        with tempfile.TemporaryDirectory() as temp, studio_endpoint(requests := []) as left, studio_endpoint(requests) as right:
            root = Path(temp)
            factory = root / "factory"
            state = root / "observer"
            state.mkdir()
            factories = [factory / "one", factory / "two"]
            make_factory(factories[0], "task-one")
            make_factory(factories[1], "task-two")
            failed_run = factories[1] / "sched-example/sessions/task-two.state.json"
            atomic_json(failed_run, dict(outcome="end_run", scheduler_end_record="failure-receipt"))
            a, a_db, a_run, a_home = make_reader(state, "reader-one", factories[0], "task-one")
            b, b_db, b_run, b_home = make_reader(state, "reader-two", factories[1], "task-two")
            config = root / "instances.json"
            atomic_json(config, dict(studios=[
                dict(id="one", url=left, root=str(factories[0]), origin_root=a_home),
                dict(id="two", url=right, root=str(factories[1]), origin_root=b_home),
            ]))
            ops = root / "operations"
            (ops / "controller").mkdir(parents=True)
            (ops / "orchestrator").mkdir()
            with closing(sqlite3.connect(ops / "controller/journal.sqlite")) as db:
                db.executescript("""
                    CREATE TABLE events(seq,id,type,payload);
                    INSERT INTO events VALUES(1,'start','orchestration_start','{}');
                """)
            (ops / "orchestrator/discover").write_text("start", encoding="utf-8")
            existing = content_hashes(factory), content_hashes(state)
            with patch.dict(os.environ, {"RSI_STUDIO_INSTANCES": str(config)}), (
                patch.object(collect, "inspect_containers", return_value=([a, b], []))
            ), patch.object(collect, "native_studios", return_value=[]):
                first = collect.publish_status(ops)
                self.assertTrue(first["discovery"]["healthy"])
                manifest = read_json(ops / "view/report-sources.json")
                self.assertEqual((manifest["epoch"], manifest["discovered"]), ("start", first["at"]))
                self.assertEqual(manifest["sources"], [dict(root=str(factory.resolve()), origin_root=origin, mount=origin,
                    journal=str(journal.resolve()), observerWorkspace=str(journal.parent.resolve()))
                    for factory, origin, journal in zip(factories, (a_home, b_home), (a_db, b_db))])
                self.assertNotIn("journal", first["observers"][0])
                self.assertEqual([(r["runs"], r["matched"]) for r in first["studios"]], [([a_run], 1), ([b_run], 1)])
                self.assertEqual(first["observers"][1]["last_report"]["run"], b_run)
                [failed] = first["failed_runs"]
                self.assertEqual((failed["run"], failed["task"], failed["studio"], failed["state"],
                                  failed["record"], failed["observed"]),
                                 (b_run, "task-two", "two", "failed", "failure-receipt", True))
                self.assertEqual(existing, (content_hashes(factory), content_hashes(state)))
                clean_journal = a_db.read_bytes()
                with closing(sqlite3.connect(a_db)) as db:
                    db.execute("UPDATE reports SET packet='{}'")
                    db.commit()
                invalid = collect.publish_status(ops)
                self.assertEqual(invalid["observers"][0]["runs"], [])
                self.assertIsNone(invalid["observers"][0]["last_report"])
                again = collect.publish_status(ops)
                failed = invalid["discovery"]["failures"]["observer/reader-one"]
                repeated = again["discovery"]["failures"]["observer/reader-one"]
                self.assertEqual((repeated["count"], repeated["first"]), (2, failed["first"]))
                a_db.write_bytes(clean_journal)
                a["Mounts"][0]["RW"] = True
                writable = collect.publish_status(ops)
                self.assertFalse(writable["observers"][0]["read_only"])
                self.assertEqual(writable["studios"][0]["matched"], 0)
                self.assertEqual([row["journal"] for row in read_json(ops / "view/report-sources.json")["sources"]],
                                 [str(b_db.resolve())])
                a["Mounts"][0]["RW"] = False
                recovered = collect.publish_status(ops)
                self.assertTrue(recovered["discovery"]["healthy"])
                self.assertEqual(existing, (content_hashes(factory), content_hashes(state)))
                self.assertEqual(set(requests), {collect.SCHEDULER_ENDPOINT})

    def test_empty_workspace_and_epoch_validation(self):
        with tempfile.TemporaryDirectory() as temp, (
            patch.object(collect, "configuration", return_value=([], []))
        ), patch.object(collect, "inspect_containers", return_value=([], [])), (
            patch.object(collect, "native_studios", return_value=[])
        ):
            root = Path(temp)
            self.assertIsNone(collect.publish_status(root)["controller"])
            (root / "controller").mkdir()
            (root / "orchestrator").mkdir()
            with closing(sqlite3.connect(root / "controller/journal.sqlite")) as db:
                db.execute("CREATE TABLE events(seq,id,type,payload)")
                db.execute("INSERT INTO events VALUES(1,'start','orchestration_start','{}')")
                db.execute("INSERT INTO events VALUES(2,'state','controller_state',?)",
                           (json.dumps(dict(level=0, budget=None)),))
                db.commit()
            discover = root / "orchestrator/discover"
            discover.write_text("untrusted")
            before = collect.publish_status(root)
            self.assertIsNone(before["topology_epoch"])
            self.assertTrue(before["controller"]["budgetReady"])
            self.assertIsNone(before["controller"]["allowance"])
            discover.write_text("start")
            self.assertEqual(collect.publish_status(root)["topology_epoch"], "start")
            self.assertTrue((root / "view/warmup-topology.json").exists())

    def test_snapshot_reads_committed_wal_without_source_side_effects(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            production = root / "production.sqlite"
            readonly = root / "readonly.sqlite"
            with closing(sqlite3.connect(production)) as live:
                live.execute("CREATE TABLE sample(seq)")
                live.commit()
                live.execute("PRAGMA journal_mode=WAL")
                live.execute("PRAGMA wal_autocheckpoint=0")
                live.execute("INSERT INTO sample VALUES(42)")
                live.commit()
                shutil.copyfile(production, readonly)
                shutil.copyfile(str(production) + "-wal", str(readonly) + "-wal")
            before = content_hashes(root)
            with database_snapshot(readonly) as snapshot:
                self.assertEqual(snapshot.execute("SELECT seq FROM sample").fetchall(), [(42,)])
                with self.assertRaises(sqlite3.OperationalError):
                    snapshot.execute("DELETE FROM sample")
            self.assertEqual(content_hashes(root), before)


    def test_large_owned_controller_reads_committed_wal_and_authenticates_the_map(self):
        with tempfile.TemporaryDirectory() as temp:
            ops = Path(temp)
            controller = ops / "controller"
            artifacts = controller / "artifacts"
            artifacts.mkdir(parents=True)
            (ops / "orchestrator").mkdir()
            (ops / "orchestrator/discover").write_text("approved-epoch", encoding="utf-8")
            journal = controller / "journal.sqlite"
            with closing(sqlite3.connect(journal)) as live:
                live.executescript("""
                    CREATE TABLE events(seq INTEGER PRIMARY KEY, id TEXT, type TEXT, payload TEXT);
                    CREATE TABLE records(id TEXT PRIMARY KEY, sha256 TEXT);
                    CREATE TABLE prior_controller_history(payload BLOB);
                    INSERT INTO prior_controller_history VALUES (zeroblob(129 * 1024 * 1024));
                    INSERT INTO events VALUES (1, 'old-state', 'controller_state', '{"level":"A0","budget":null}');
                """)
                self.assertGreater(journal.stat().st_size, 128 * 1024 * 1024)
                self.assertEqual(live.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
                live.execute("PRAGMA wal_autocheckpoint=0")
                mapping = dict(kind="factory_map_snapshot", id="map",
                    payload=dict(created_at=stamp(), factory_path="/factory", scope="fixture",
                                 findings=[], gaps=[], readiness=[], partial=False, question_reports=[], sources=[]))
                raw = json.dumps(mapping).encode()
                pin = dict(id="map", sha256=hashlib.sha256(raw).hexdigest())
                map_file = artifacts / (pin["sha256"] + ".json")
                map_file.write_bytes(raw)
                live.execute("INSERT INTO records VALUES (?, ?)", (pin["id"], pin["sha256"]))
                live.execute("INSERT INTO events VALUES(2, 'approved-epoch', 'orchestration_start', '{}')")
                budget = dict(id="budget", budget_unit="codex_tokens", tokens=2000, spent=dict(tokens=1500),
                              expires_at="2030-01-01T12:00:00Z")
                live.execute("INSERT INTO events VALUES(3, 'wal-state', 'controller_state', ?)",
                             (json.dumps(dict(level="A2", budget=budget)),))
                live.execute("INSERT INTO events VALUES(4, 'map-page', 'map_published', ?)", (json.dumps(dict(ref=pin)),))
                live.commit()
                live.execute("INSERT INTO events VALUES(5, 'pending-state', 'controller_state', '{\"level\":\"A4\"}')")

                def source_hashes():
                    hashes = {}
                    for file in controller.glob("journal.sqlite*"):
                        before = file.stat()
                        checksum = None
                        # Windows can hold a mandatory byte-range lock in SQLite shared memory.
                        if os.name != "nt" or not file.name.endswith("-shm"):
                            with file.open("rb") as stream:
                                checksum = hashlib.file_digest(stream, "sha256").hexdigest()
                        hashes[file.name] = (before.st_size, before.st_mtime_ns, checksum)
                    return hashes

                before = source_hashes()
                with self.assertRaisesRegex(ValueError, "Unsupported database source"), database_snapshot(journal):
                    self.fail("Provider snapshots must retain the size limit")
                with controller_snapshot(ops) as snapshot:
                    self.assertEqual(snapshot.execute("SELECT MAX(seq) FROM events").fetchone(), (4,))
                    with self.assertRaises(sqlite3.OperationalError):
                        snapshot.execute("UPDATE events SET id='tampered'")
                failures = {}
                epoch, state, snapshot_map = collect.controller_status(ops, failures)
                self.assertEqual((epoch, state["level"], state["allowance"]["used"]), ("approved-epoch", "A2", 1500))
                self.assertEqual(snapshot_map["ref"], pin)
                self.assertFalse(failures)
                map_file.write_bytes(raw + b" ")
                failures = {}
                self.assertIsNone(collect.controller_status(ops, failures)[2])
                self.assertIn("controller", failures)
                self.assertEqual(source_hashes(), before)
                live.rollback()


class LocalObserverTests(unittest.TestCase):
    def test_uses_current_policy_and_writes_only_a_validated_vote(self):
        with tempfile.TemporaryDirectory() as temp:
            ops = Path(temp)
            status = dict(at=stamp(), studios=[], observers=[], discovery=dict(failures={}))
            candidate = dict(key="1" * 64, source_ref=dict(sha256="2" * 64), run_id="run",
                             quantity="duration", runs=3, tasks=2, symptom="delay", measured=20, baseline=5,
                             unit="s", conditions={}, checks={})
            context = dict(published=stamp(), warmup=None, requested=0, last=None, candidates=[candidate],
                           guidance=dict(pin="3" * 64, skills=[], policies=[], thresholds={}))
            atomic_json(ops / "view/status.json", status)
            atomic_json(ops / "triage/context.json", context)
            model = [sys.executable, "-c", "import json,sys; x=json.load(sys.stdin); print(json.dumps(dict(choice=next(iter(x['choices'])))))"]
            with patch.dict(os.environ, {"RSI_LOCAL_OBSERVER_COMMAND": json.dumps(model)}):
                self.assertEqual(review(ops)["status"], "reviewed")
                vote = ops / "observer-state/requests" / ("1" * 64 + ".json")
                self.assertEqual(json.loads(vote.read_bytes()), dict(key="1" * 64, source_sha="2" * 64, pin="3" * 64))
                self.assertEqual(review(ops)["status"], "unchanged")
                context["published"] = "2026-01-01T00:00:00+00:00"
                atomic_json(ops / "triage/context.json", context)
                self.assertEqual(review(ops)["status"], "deferred")


if __name__ == "__main__":
    unittest.main()
