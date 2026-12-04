"""Check the Factory and observer receipt boundary using offline SQLite fixtures."""

from contextlib import closing, nullcontext
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest

from report_receipts import PAGE_SIZE, factory_run_id, factory_trace, read_page


def canonical(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def sha(data):
    return hashlib.sha256(data.encode()).hexdigest()


class ReportReceiptsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name).resolve()
        self.root = self.directory / "scheduler"
        self.home = self.root / "sched-one"
        self.home.mkdir(parents=True)
        self.workspace = self.directory / "observer"
        self.workspace.mkdir()
        self.journal = self.workspace / "observer.sqlite"
        self.origin = "/studio/scheduler"
        self.source_home = self.origin + "/" + self.home.name
        self.task = "factory-task"
        self.run = factory_run_id(self.source_home, self.task)
        self.source = dict(root=str(self.root), origin_root=self.origin, mount="/readonly/scheduler",
                           journal=str(self.journal), observerWorkspace=str(self.workspace))
        self.factory = sqlite3.connect(self.home / "factory.sqlite")
        self.addCleanup(self.factory.close)
        self.factory.executescript("""
            CREATE TABLE tasks(task_id TEXT PRIMARY KEY);
            CREATE TABLE observations(task_id, obs_id, kind, "values", source_artifacts, created,
                                      PRIMARY KEY (task_id,obs_id));
            CREATE TABLE artifacts(task_id, artifact_id, sha256, size, media_type, location, complete,
                                    PRIMARY KEY (task_id,artifact_id));
        """)
        self.factory.execute("INSERT INTO tasks VALUES(?)", (self.task,))
        self.factory.commit()
        with closing(sqlite3.connect(self.journal)) as db:
            db.executescript("""
                CREATE TABLE observer_state(slot INTEGER PRIMARY KEY, source);
                CREATE TABLE runs(seq INTEGER PRIMARY KEY, run_id TEXT UNIQUE, task_id, source_home);
                CREATE TABLE reports(seq INTEGER PRIMARY KEY, id TEXT UNIQUE, run_id, request_id, sha256,
                                     record_sha256,packet);
            """)
            db.execute("INSERT INTO observer_state VALUES(1,?)",
                       (canonical(dict(factory_home=self.source["mount"], origin_home=self.origin)),))
            db.execute("INSERT INTO runs(run_id,task_id,source_home) VALUES(?,?,?)",
                       (self.run, self.task, self.source_home))
            db.commit()
        self.release = dict(schema="factory.release/1", launch=dict(digest="a" * 64))
        self.release_digest = sha(canonical(self.release))
        self.artifact("release:" + self.release_digest, self.release)

    def artifact(self, artifact_id, content):
        raw = canonical(content).encode()
        digest = hashlib.sha256(raw).hexdigest()
        relative = Path("artifacts") / digest[:2] / digest
        path = self.home / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
        self.factory.execute("INSERT OR IGNORE INTO artifacts VALUES(?,?,?,?,?,?,1)",
                             (self.task, artifact_id, digest, len(raw), "application/json", relative.as_posix()))
        return path

    def observation(self, obs_id, kind, values, sources=()):
        self.factory.execute('INSERT INTO observations VALUES(?,?,?,?,?,1)',
                             (self.task, obs_id, kind, canonical(values), canonical(sources)))
        self.factory.commit()

    def request(self, key):
        contract = dict(id="latency", sha256="b" * 64)
        package = dict(schema="factory.lab-package/1", origin=dict(task_id=self.task), contract=contract,
                       lab_task=dict(lab_task_id="first-token", arms={"A": dict(subject="candidate")}),
                       subjects=dict(candidate=dict(kind="native_build", identity={})),
                       release=dict(digest=self.release_digest, document=self.release))
        package_id = "labpkg-" + sha(canonical(package))[:32]
        request = "labreq-" + sha(f"{self.task}\0{package_id}\0{key}")[:24]
        aid = "lab-package:" + package_id
        self.artifact(aid, dict(package, package_id=package_id))
        self.observation(request + ":request", "lab_request", dict(request_id=request, package_id=package_id,
             idem_key=key, lab_task_id="first-token", contract=contract["id"], release_digest=self.release_digest), [aid])
        return request, package_id, contract

    def report(self, key, *, valid=True):
        request, package, contract = self.request(key)
        verdict = dict(outcome="completed", results=[dict(trials=2)], checks=[], not_run=[])
        admission = dict(request_id=request, package_id=package, release_digest=self.release_digest,
                         decision="admitted", contract_sha256=contract["sha256"], admission_id="admission",
                         launch_digest=self.release["launch"]["digest"])
        body = dict(schema="factory.lab-report/1", request_id=request, package_id=package,
                    lab_task_id="first-token", contract=contract, admission=admission, lab="lab", limits=[],
                    files=[], **verdict) if valid else {}
        report = self.artifact(request + ":report.json", dict(schema="factory.lab-message/1", sender="lab",
                               type="report", request_id=request, body=body, files=[]))
        self.observation(request + ":report", "lab_report", dict(request_id=request, package_id=package,
                         valid=valid, problems=[] if valid else ["Report is invalid"],
                         release_digest=self.release_digest, admission_id="admission", files=[], **verdict),
                         [request + ":report.json"])
        with factory_trace(self.home, self.task) as trace:
            row = trace.db.execute('SELECT obs_id,"values",source_artifacts FROM observations WHERE obs_id=?',
                                   (request + ":report",)).fetchone()
            return trace.observed_report(row, self.source_home), report

    def append(self, packet, writer=None):
        request = packet["request_id"]
        digest = packet["artifact"]["sha256"]
        encoded = canonical(packet)
        report_id = "m2-report/" + sha(canonical(dict(run_id=self.run, request_id=request, sha256=digest)))
        connection = nullcontext(writer) if writer else closing(sqlite3.connect(self.journal))
        with connection as db:
            db.execute("INSERT INTO reports(id,run_id,request_id,sha256,record_sha256,packet) VALUES(?,?,?,?,?,?)",
                       (report_id, self.run, request, digest, sha(encoded), encoded))
            db.commit()
        return dict(id=report_id, sha256=sha(encoded))

    def test_verified_wal_receipts_and_null_rejection_do_not_write_source(self):
        valid, _ = self.report("valid")
        invalid, _ = self.report("invalid", valid=False)
        unobserved, _ = self.report("unobserved")
        waiting, _, _ = self.request("waiting")
        rejected = "labreq-" + "0" * 24
        self.observation("delivery-failed", "lab_delivery_blocker", dict(request_id=rejected,
                         request_state="failed", report=None, blocker="invalid-report from factory"))
        live = self.directory / "live.sqlite"
        shutil.copyfile(self.journal, live)
        with closing(sqlite3.connect(live)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA wal_autocheckpoint=0")
            valid_ref = self.append(valid, db)
            invalid_ref = self.append(invalid, db)
            shutil.copyfile(live, self.journal)
            shutil.copyfile(str(live) + "-wal", str(self.journal) + "-wal")
        snapshot = lambda: {p: p.read_bytes() for base in (self.root, self.workspace)
                            for p in base.rglob("*") if p.is_file()}
        before = snapshot()
        result = read_page(self.source)
        self.assertEqual(before, snapshot())
        self.assertEqual(result["cursor"], 2)
        self.assertEqual(result["anchor"], invalid_ref["id"])
        first, second = result["receipts"]
        self.assertEqual((first["status"], first["ref"], first["packet"]), ("verified", valid_ref, valid))
        self.assertEqual(first["packet"]["admitted_release_digest"], self.release_digest)
        self.assertEqual((second["status"], second["ref"], second["packet"]["report_status"], second["packet"]["outcome"]),
                         ("verified", invalid_ref, "invalid", None))
        self.assertEqual({item["request_id"]: item["status"] for item in result["requests"]},
                         {waiting: "waiting_report", rejected: "rejected", unobserved["request_id"]: "needs_evidence"})

    def test_corrupt_rows_do_not_starve_later_pages_and_retries(self):
        accepted, path = self.report("accepted")
        for index in range(PAGE_SIZE):
            self.append(dict(accepted, request_id="labreq-" + f"{index:024x}"))
        self.append(accepted)
        with closing(sqlite3.connect(self.journal)) as db:
            db.execute("UPDATE reports SET packet='{}' WHERE seq=2")
            db.commit()
        first = read_page(self.source)
        self.assertTrue(first["more"])
        self.assertEqual(first["cursor"], PAGE_SIZE)
        self.assertEqual([row["status"] for row in first["receipts"]],
                         ["pending", "unverified", *("pending" for _ in range(PAGE_SIZE - 2))])
        original = path.read_bytes()
        path.write_bytes(original.replace(b"completed", b"tampered!"))
        last = read_page(self.source, first["cursor"], [1], first["anchor"], first["generation"])
        self.assertEqual([row["status"] for row in last["receipts"]], ["pending", "unverified"])
        path.write_bytes(original)
        resumed = read_page(self.source, last["cursor"], [PAGE_SIZE + 1], last["anchor"], last["generation"])
        self.assertEqual(resumed["receipts"][0]["status"], "verified")
        rewound = read_page(self.source, last["cursor"], anchor="wrong anchor")
        self.assertTrue(rewound["rewound"])
        self.assertEqual(rewound["cursor"], PAGE_SIZE)

    def test_rejects_an_unpinned_workspace_and_self_consistent_forgery(self):
        accepted, _ = self.report("accepted")
        self.append(dict(accepted, release_digest="f" * 64))
        result = read_page(self.source)
        self.assertEqual(result["receipts"][0]["status"], "unverified")
        with self.assertRaisesRegex(ValueError, "does not match"):
            read_page(dict(self.source, mount="/different-source"))


if __name__ == "__main__":
    unittest.main()
