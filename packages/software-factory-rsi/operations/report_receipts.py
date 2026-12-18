"""Page through an attested observer journal and corroborate its receipts with M2."""

from contextlib import contextmanager
import json
from pathlib import Path
import re
import sqlite3
import sys

from collect import RUN_ID, original_path, verified_report
from ops_state import database_file_stamp, database_snapshot

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "integrations" / "m2"))
from trace import Trace, factory_run_id, require


PAGE_SIZE = 8
RECENT_RUNS = 8
RECENT_REQUESTS = 8
DOCUMENT_BYTES = 16 * 1024 * 1024
PACKET_BYTES = 64 * 1024
REQUEST_ID = re.compile(r"labreq-[a-f0-9]{24}")
TASK_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,199}")
OBSERVATION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,255}")
UNAVAILABLE = (OSError, sqlite3.Error)
INVALID = (ValueError, TypeError, KeyError, AttributeError, RecursionError, OverflowError)


def matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def sequence(value):
    return type(value) is int and 0 <= value <= 2**53 - 1


def source_paths(source):
    root = Path(source["root"])
    journal = Path(source["journal"])
    workspace = Path(source["observerWorkspace"])
    require(root.is_absolute() and root.resolve(strict=True) == root and root.is_dir(),
            "Factory scheduler root is unavailable or has changed")
    require(workspace.is_absolute() and workspace.resolve(strict=True) == workspace
            and journal == workspace / "observer.sqlite" and not workspace.is_relative_to(root)
            and not root.is_relative_to(workspace), "Observer workspace is outside its verified scope")
    origin = original_path(source["origin_root"])
    require(origin.is_absolute() and ".." not in origin.parts, "Invalid original Factory root")
    return root, journal, origin


def home_for(root, origin, run, task, source_home, standalone=False):
    require(matches(RUN_ID, run) and matches(TASK_ID, task), "Invalid Factory run or task identity")
    relative = original_path(source_home).relative_to(origin)
    require(len(relative.parts) <= (0 if standalone else 1) and ".." not in relative.parts
            and factory_run_id(source_home, task) == run, "Observer run is outside its verified scope")
    home = root.joinpath(*relative.parts)
    require(home.is_relative_to(root) and home.resolve() == home, "Unexpected Factory home path")
    return home


@contextmanager
def factory_trace(home, task):
    with database_snapshot(home / "factory.sqlite") as db:
        db.row_factory = sqlite3.Row
        require(db.execute("SELECT 1 FROM tasks WHERE task_id=?", (task,)).fetchone(),
                "Observer task is unavailable in the Factory home")
        yield Trace(db, home, task, False, include_results=False, max_document_bytes=DOCUMENT_BYTES)


def receipt(root, origin, row, standalone=False):
    seq, report_id, run, request, sha, record_sha, serialized, task, source_home = row
    scope = dict(seq=seq, run_id=run if matches(RUN_ID, run) else None,
                 request_id=request if matches(REQUEST_ID, request) else None)
    try:
        require(scope["request_id"] and serialized, "Invalid observer report scope or size")
        ref = verified_report((report_id, run, request, sha, record_sha, serialized))
        packet = json.loads(serialized)
        require(packet["task_id"] == task and packet["source_home"] == source_home,
                "Observer report differs from the observer run receipt")
        home = home_for(root, origin, run, task, source_home, standalone)
    except INVALID:
        return dict(scope, status="unverified", reason="Observer receipt, scope or hash could not be verified.")
    matched_request = False
    try:
        with factory_trace(home, task) as trace:
            report_row = trace.db.execute("""
                SELECT obs_id, "values", source_artifacts FROM observations
                WHERE task_id=? AND obs_id=? AND kind='lab_report'
            """, (task, request + ":report")).fetchone()
            if report_row is None:
                return dict(scope, status="pending", reason="Matching Factory report observation is unavailable.")
            matched_request = True
            require(type(json.loads(report_row["values"])["valid"]) is bool, "Invalid Factory report verdict")
            require(trace.observed_report(report_row, source_home) == packet,
                    "Observer packet differs from the Factory report")
    except UNAVAILABLE:
        return dict(scope, status="pending", reason="Factory evidence is temporarily unavailable.")
    except INVALID:
        return dict(scope, status="unverified", matched_request=matched_request,
                    reason="Factory evidence does not corroborate the observer receipt.")
    return dict(seq=seq, status="verified", ref=dict(id=ref["id"], sha256=ref["record_sha256"]), packet=packet)


def recent_requests(db, root, origin, standalone=False):
    runs = db.execute("SELECT run_id,task_id,source_home FROM runs ORDER BY seq DESC LIMIT ?", (RECENT_RUNS,))
    requests = []
    for run, task, source_home in runs:
        try:
            home = home_for(root, origin, run, task, source_home, standalone)
            with factory_trace(home, task) as trace:
                requests.extend(run_requests(db, trace, run))
        except (*UNAVAILABLE, *INVALID):
            continue
    return requests


def run_requests(journal, trace, run):
    rows = trace.db.execute("""
        SELECT obs_id, kind, "values" FROM observations WHERE task_id=? AND kind IN
          ('lab_request','lab_report','lab_delivery_blocker','delivery_blocker')
        ORDER BY created DESC, rowid DESC LIMIT ?
    """, (trace.task, RECENT_REQUESTS * 4))
    seen = set()
    for observation, kind, raw in rows:
        try:
            values = json.loads(raw)
            request = values.get("request_id")
            if not matches(REQUEST_ID, request) or request in seen or not matches(OBSERVATION_ID, observation):
                continue
            if len(seen) >= RECENT_REQUESTS:
                break
            seen.add(request)
            has_report = trace.db.execute("""
                SELECT 1 FROM observations WHERE task_id=? AND obs_id=? AND kind='lab_report'
            """, (trace.task, request + ":report")).fetchone()
            if has_report and journal.execute("SELECT 1 FROM reports WHERE run_id=? AND request_id=? LIMIT 1",
                                              (run, request)).fetchone():
                continue
            blocked = kind in ("lab_delivery_blocker", "delivery_blocker")
            rejected = (blocked and values.get("request_state") == "failed"
                        and "report" in values and values["report"] is None
                        and isinstance(values.get("blocker"), str) and "invalid-report" in values["blocker"].lower())
            request_row = trace.db.execute("""
                SELECT obs_id, "values", source_artifacts FROM observations
                WHERE task_id=? AND obs_id=? AND kind='lab_request'
            """, (trace.task, request + ":request")).fetchone()
            if not request_row and not rejected and not has_report:
                continue
            release = None
            if request_row:
                sha = json.loads(request_row["values"]).get("release_digest")
                release = trace.request(request_row, None, {sha: trace.release(sha)} if sha else {})["release_digest"]
            if has_report:
                status = "needs_evidence"
                reason = "Factory ingested a report that has no observer receipt yet."
                observation = request + ":report"
            elif rejected:
                status = "rejected"
                reason = "Factory recorded an invalid-report rejection with no ingested report."
            else:
                status = "waiting_report"
                reason = ("Factory recorded a Lab delivery blocker without an ingested report." if blocked else
                          "Factory published the Lab request and has no ingested report yet.")
            yield dict(run_id=run, request_id=request, release_digest=release,
                       status=status, reason=reason, observation_id=observation)
        except (*UNAVAILABLE, *INVALID):
            continue


def report_rows(db, predicate, parameters):
    return db.execute(f"""
        SELECT r.seq,r.id,r.run_id,r.request_id,r.sha256,r.record_sha256,
               CASE WHEN length(CAST(r.packet AS BLOB))<=? THEN r.packet END, u.task_id,u.source_home
        FROM reports r LEFT JOIN runs u ON r.run_id=u.run_id
        {predicate}
    """, (PACKET_BYTES, *parameters)).fetchall()


def read_page(source, after=0, pending=(), anchor=None, generation=None):
    require(sequence(after) and isinstance(pending, (list, tuple)) and len(pending) <= PAGE_SIZE
            and all(sequence(seq) and 0 < seq <= after for seq in pending), "Invalid observer receipt cursor")
    root, journal, origin = source_paths(source)
    stamp = database_file_stamp(journal)
    require(stamp, "Observer journal is unavailable")
    current_generation = f"{stamp[0]}:{stamp[1]}"
    with database_snapshot(journal) as db:
        [pinned] = db.execute("SELECT source FROM observer_state WHERE slot=1").fetchone()
        pinned = json.loads(pinned)
        require(pinned["factory_home"] == source["mount"]
                and original_path(pinned.get("origin_home") or pinned["factory_home"]) == origin,
                "Observer journal does not match the verified Factory source")
        checkpoint = db.execute("SELECT id FROM reports WHERE seq=?", (after,)).fetchone() if after else None
        rewound = bool(after and (checkpoint is None or (anchor is not None and checkpoint[0] != anchor)
                                  or (generation is not None and current_generation != generation)))
        if rewound:
            after, pending = 0, ()
        rows = report_rows(db, "WHERE r.seq>? ORDER BY r.seq LIMIT ?", (after, PAGE_SIZE + 1))
        page = rows[:PAGE_SIZE]
        retries = []
        if pending:
            placeholders = ",".join("?" for _ in pending)
            retries = report_rows(db, f"WHERE r.seq IN ({placeholders}) ORDER BY r.seq", pending)
        cursor, next_anchor = page[-1][:2] if page else (after, checkpoint[0] if after else None)
        standalone = bool(source.get("standalone_observer"))
        receipts = [receipt(root, origin, row, standalone) for row in [*retries, *page]]
        missing = set(pending) - {row[0] for row in retries}
        receipts.extend(dict(seq=seq, status="pending", run_id=None, request_id=None,
                             reason="The observer receipt is unavailable at its recorded sequence.") for seq in sorted(missing))
        requests = recent_requests(db, root, origin, standalone)
    require((database_file_stamp(journal) or ())[:2] == stamp[:2], "Observer journal was replaced during verification")
    return dict(cursor=cursor, anchor=next_anchor, generation=current_generation, rewound=rewound,
                more=len(rows) > PAGE_SIZE, receipts=receipts, requests=requests)


def main():
    try:
        raw = sys.stdin.buffer.read(65_537)
        require(len(raw) <= 65_536, "Observer receipt input exceeds the read limit")
        options = json.loads(raw)
        result = read_page(options["source"], options.get("after", 0), options.get("pending", ()),
                           options.get("anchor"), options.get("generation"))
        print(json.dumps(result, allow_nan=False, separators=(",", ":")))
    except (*UNAVAILABLE, *INVALID):
        print('{"error":"Observer receipt source is unavailable or could not be verified."}')
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
