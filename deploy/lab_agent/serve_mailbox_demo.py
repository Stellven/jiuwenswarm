"""Run a fresh Manager → Spark Agent → Manager fixture from a loopback browser."""

from __future__ import annotations

import argparse
from copy import deepcopy
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sys
import tempfile
from threading import Lock, Thread
import time
from urllib.parse import urlsplit
from uuid import uuid4

from .live_mailbox_demo import run_demo


PAGE = Path(__file__).with_name("live_mailbox.html")
PAUSE_SECONDS = 1.3


class Runs:
    def __init__(self, root, *, control=False):
        self.root = root
        self.control = control
        self.lock = Lock()
        self.status = "idle"
        self.run_id = None
        self.events = []
        self.error = None

    def snapshot(self):
        with self.lock:
            return dict(status=self.status, run_id=self.run_id, events=list(self.events), error=self.error)

    def start(self):
        with self.lock:
            if self.status == "running":
                return False
            self.run_id = uuid4().hex
            self.events = []
            self.status = "running"
            self.error = None
            Thread(target=self.execute, args=(self.run_id,), name="single-mailbox-demo", daemon=False).start()
            return True

    def execute(self, run_id):
        def emit(stage, detail):
            with self.lock:
                self.events.append(
                    dict(
                        seq=len(self.events) + 1,
                        stage=stage,
                        at=datetime.now(timezone.utc).isoformat(),
                        detail=deepcopy(detail),
                    )
                )
            print(f"[{run_id[:8]}] {stage}", flush=True)
            # The original synthetic model walkthrough pauses between steps for presentation.
            if not self.control and stage != "acknowledged":
                time.sleep(PAUSE_SECONDS)

        try:
            if self.control:
                from .control_roundtrip import fixture

                fixture(self.root / run_id, on_event=emit)
            else:
                run_demo(self.root / run_id, emit)
        except Exception as exc:
            # Do not send a traceback, environment or mailbox credentials to the browser.
            print(f"Demo {run_id} failed: {type(exc).__name__}", file=sys.stderr, flush=True)
            with self.lock:
                self.error = f"{type(exc).__name__} during the fixture run. See the last recorded stage."
                self.status = "failed"
        else:
            with self.lock:
                self.status = "completed"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send_bytes(self, status, data, content_type):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (ConnectionResetError, BrokenPipeError):
            pass

    def send_json(self, status, value):
        self.send_bytes(
            status, json.dumps(value, allow_nan=False).encode(), "application/json; charset=utf-8"
        )

    def local_request(self):
        host = self.headers.get("Host", "")
        try:
            parsed = urlsplit("http://" + host)
            if parsed.hostname not in {"localhost", "127.0.0.1", "::1"} or parsed.username is not None:
                return False
        except ValueError:
            return False
        origin = self.headers.get("Origin")
        return origin is None or origin in {"http://" + host, "https://" + host}

    def do_GET(self):
        if not self.local_request():
            return self.send_json(403, {"error": "Open the local forwarded address."})
        path = urlsplit(self.path).path
        if path == "/":
            return self.send_bytes(200, self.server.page, "text/html; charset=utf-8")
        if path == "/api/run":
            return self.send_json(200, self.server.runs.snapshot())
        if path == "/favicon.ico":
            return self.send_bytes(204, b"", "image/x-icon")
        return self.send_json(404, {"error": "Unknown path."})

    def do_POST(self):
        if not self.local_request():
            return self.send_json(403, {"error": "Open the local forwarded address."})
        if self.path != "/api/run":
            return self.send_json(404, {"error": "Unknown path."})
        if (
            self.headers.get_content_type() != "application/json"
            or self.headers.get("Content-Length") != "2"
            or self.rfile.read(2) != b"{}"
        ):
            return self.send_json(400, {"error": "Send an empty JSON object."})
        if not self.server.runs.start():
            return self.send_json(409, {"error": "A run is already in progress."})
        return self.send_json(202, self.server.runs.snapshot())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--control", action="store_true", help="run the working-tree v0.4 baseline and screening probe")
    parser.add_argument("--port", type=int, help="loopback port (v0.4 default 5175, original mailbox demo 5176)")
    parser.add_argument(
        "--runs-dir", type=Path, help="private evidence directory (default: a new temporary directory)"
    )
    args = parser.parse_args()
    os.umask(0o077)
    root = (
        args.runs_dir.expanduser().resolve()
        if args.runs_dir
        else Path(tempfile.mkdtemp(prefix="spark-mailbox-runs-"))
    )
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if root.stat().st_mode & 0o077:
        parser.error("--runs-dir must be private to the current user (0700)")
    page = PAGE.with_name("control_mailbox.html") if args.control else PAGE
    port = args.port if args.port is not None else (5175 if args.control else 5176)
    try:
        server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    except OSError as exc:
        parser.exit(1, f"Cannot listen on 127.0.0.1:{port}: {exc}\n")
    with server:
        server.runs = Runs(root, control=args.control)
        server.page = page.read_bytes()
        print(f"Live mailbox demo at http://127.0.0.1:{server.server_port}/", flush=True)
        print(f"Run evidence: {root}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
