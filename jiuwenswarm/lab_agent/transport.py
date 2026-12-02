"""Version 1 control API on IPv4 loopback, optionally reached through an SSH forward."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit

from .evidence import CHUNK, MAX_METADATA, manifest_digest, relative_name, validate_manifest
from .journal import check_name
from .service import Deferred

MAX_BODY = 1024 * 1024
ROLES = {"control", "reader", "receipt"}


def decode(raw):
    def pairs(entries):
        result = {}
        for key, value in entries:
            if key in result:
                raise ValueError("Duplicate JSON key")
            result[key] = value
        return result

    def invalid(value):
        raise ValueError(f"Invalid JSON number {value}")

    value = json.loads(raw, object_pairs_hook=pairs, parse_constant=invalid)
    if not isinstance(value, dict):
        raise ValueError("Expected a JSON object")
    return value


class ControlServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, port, agent, tokens):
        if set(tokens) != ROLES or len(set(tokens.values())) != len(ROLES):
            raise ValueError("Configure a distinct credential for each role")
        if any(
            not isinstance(v, str) or not v.isascii() or not v.isalnum() or len(v) < 32
            for v in tokens.values()
        ):
            raise ValueError("Use random alphanumeric credentials of at least 32 characters")
        self.agent, self.tokens = agent, tokens
        self.slots = threading.BoundedSemaphore(8)
        super().__init__(("127.0.0.1", port), Handler)

    def process_request(self, request, address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            request.settimeout(10)
            super().process_request(request, address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.slots.release()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status, body):
        raw = json.dumps(body, allow_nan=False, separators=(",", ":")).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def handle_op(self):
        try:
            self.dispatch()
        except (BrokenPipeError, ConnectionResetError, socket.timeout):
            return
        except KeyError:
            self.reply(404, {"error": "Unknown identity or missing field"})
        except FileNotFoundError:
            self.reply(404, {"error": "File unavailable"})
        except PermissionError:
            self.reply(403, {"error": "Permission denied"})
        except Deferred as exc:
            self.reply(503, {"error": str(exc)})
        except (ValueError, TypeError, OverflowError, RecursionError) as exc:
            self.reply(400, {"error": str(exc)[:256]})
        except Exception:
            self.reply(500, {"error": "Operation failed; inspect local journal and service status"})

    do_GET = handle_op
    do_POST = handle_op

    def dispatch(self):
        role = None
        credential = self.headers.get("Authorization", "").encode()
        for key, token in self.server.tokens.items():
            if hmac.compare_digest(credential, ("Bearer " + token).encode()):
                role = key
        if role is None:
            self.reply(401, {"error": "Credential required"})
            return
        url = urlsplit(self.path)
        parts = url.path.strip("/").split("/")
        if parts[0] != "v1":
            self.reply(404, {"error": "Unsupported endpoint"})
            return
        agent = self.server.agent
        journal = agent.journal
        if self.command == "POST":
            if (
                self.headers.get("Transfer-Encoding")
                or len(self.headers.get_all("Content-Length", [])) != 1
                or not self.headers.get("Content-Length", "").isdigit()
            ):
                raise ValueError("A bounded Content-Length is required")
            size = int(self.headers["Content-Length"])
            if size > MAX_BODY:
                self.reply(413, {"error": "Request too large"})
                return
            raw = self.rfile.read(size)
            if len(raw) != size:
                raise ValueError("Incomplete request body")
            body = decode(raw)
            if parts == ["v1", "jobs"] and role == "control":
                self.reply(200, agent.submit(body))
                return
            if len(parts) == 4 and parts[1] == "jobs":
                attempt = check_name(parts[2])
                op = parts[3]
                if op == "cancel" and role == "control" and not body:
                    self.reply(200, journal.cancel(attempt))
                    return
                if op == "ack-events" and role == "receipt":
                    journal.ack_events(attempt, body["seq"])
                    self.reply(200, {"seq": body["seq"]})
                    return
                if op == "ack" and role == "receipt":
                    if set(body) != {"schema", "attempt_id", "manifest_sha256", "receipt_sha256"} or (
                        body["schema"] != "spark-agent.ack/1" or body["attempt_id"] != attempt
                    ):
                        raise ValueError("Invalid ACK envelope")
                    job = journal.get(attempt)
                    if job["manifest_sha256"] != body["manifest_sha256"]:
                        raise ValueError("ACK digest mismatch")
                    # A transport receipt cannot overrule an invalid report.
                    if not job["receipt_sha256"]:
                        manifest = self.sealed_manifest(job)
                        expected = validate_manifest(manifest, attempt)["report.json"]
                        with agent.evidence.open_artifact(attempt, "report.json") as src:
                            raw = src.read(MAX_METADATA + 1)
                        if (
                            len(raw) != expected["size"]
                            or hashlib.sha256(raw).hexdigest() != expected["sha256"]
                        ):
                            raise ValueError("Report no longer matches seal")
                        report = decode(raw)
                        if report.get("attempt_id") != attempt or report.get("report_validity") != "valid":
                            raise ValueError("Invalid report is ineligible for receipt")
                    self.reply(200, journal.ack(attempt, body["manifest_sha256"], body["receipt_sha256"]))
                    return
            self.reply(403, {"error": "Unsupported operation for credential role"})
            return
        if role != "reader":
            self.reply(403, {"error": "Read credential required"})
            return
        if parts == ["v1", "capabilities"]:
            self.reply(200, agent.capabilities())
            return
        if len(parts) < 3 or parts[1] != "jobs":
            self.reply(404, {"error": "Unknown endpoint"})
            return
        attempt = check_name(parts[2])
        job = journal.get(attempt)
        if len(parts) == 3:
            self.reply(200, job)
        elif parts[3:] == ["transfers"]:
            self.reply(200, journal.transfers(attempt))
        elif parts[3:] == ["events"]:
            qs = parse_qs(url.query, max_num_fields=2)
            self.reply(200, {"events": journal.events(attempt, int(qs.get("after", [0])[0]))})
        elif not job["manifest_sha256"]:
            self.reply(409, {"error": "Evidence has not been sealed"})
        elif parts[3:] == ["manifest"]:
            self.reply(200, self.sealed_manifest(job))
        elif len(parts) > 4 and parts[3] == "files":
            self.send_artifact(job, relative_name(unquote("/".join(parts[4:]))))
        else:
            self.reply(404, {"error": "Unknown endpoint"})

    def sealed_manifest(self, job):
        manifest = self.server.agent.evidence.manifest(job["attempt_id"])
        if manifest_digest(manifest) != job["manifest_sha256"]:
            raise ValueError("Stored manifest no longer matches journal seal")
        return manifest

    def send_artifact(self, job, name):
        attempt = job["attempt_id"]
        manifest = self.sealed_manifest(job)
        size = validate_manifest(manifest, attempt)[name]["size"]
        ranges = self.headers.get_all("Range", [])
        offset = 0
        if ranges:
            match = re.fullmatch(r"bytes=([0-9]{1,20})-", ranges[0])
            if not match or len(ranges) != 1 or int(match[1]) >= size:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            offset = int(match[1])
        agent = self.server.agent
        with agent.evidence.open_artifact(attempt, name, offset) as src:
            agent.journal.begin_transfer(attempt, name, job["manifest_sha256"], size)
            cursor, last_checkpoint = offset, offset
            result = "interrupted"
            try:
                self.send_response(206 if ranges else 200)
                self.send_header("Content-Length", str(size - offset))
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Accept-Ranges", "bytes")
                if ranges:
                    self.send_header("Content-Range", f"bytes {offset}-{size - 1}/{size}")
                self.end_headers()
                deadline = time.monotonic() + job["request"]["budgets"]["transfer_s"]
                while cursor < size:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        result = "deadline"
                        return
                    self.connection.settimeout(min(10, remaining))
                    chunk = src.read(min(CHUNK, size - cursor))
                    if not chunk:
                        return
                    self.wfile.write(chunk)
                    cursor += len(chunk)
                    if cursor - last_checkpoint >= 8 * 1024**2:
                        agent.journal.transfer_progress(attempt, name, cursor - last_checkpoint, cursor)
                        last_checkpoint = cursor
                result = "served"
            finally:
                agent.journal.transfer_progress(
                    attempt, name, cursor - last_checkpoint, cursor, result=result
                )
