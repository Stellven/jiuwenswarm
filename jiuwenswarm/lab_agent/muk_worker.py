"""One operator-bound factory mailbox request serviced by the existing Spark supervisor."""

from __future__ import annotations

import errno
import hashlib
import http.client
import json
import logging
import os
import re
import shutil
import socket
import sqlite3
import stat
import time
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

from . import control_evidence
from .assets import digest, valid_id
from .docker_backend import _inspect
from .evidence import MANIFEST, manifest_digest
from .factory_bridge import (EXTENSION, dispatch_ids, factory_report, native_markdown, native_markdown_media,
                             prepare_agent_request, to_agent_request)
from .journal import _sync_dir, check_name
from .policy import pinned_image
from .probe_contract import MODE as PROBE_MODE, local_image_id, probe_architecture
from .service import Deferred


def mailbox_at(url, token_file):
    """Use Muk's transport with a role-specific credential from a private file."""
    from jiuwenswarm.factory.lab_mailbox import open_mailbox

    endpoint = urlsplit(url)
    if (
        endpoint.scheme not in ("https", "http")
        or not endpoint.hostname
        or endpoint.username is not None
        or endpoint.password is not None
        or endpoint.query
        or endpoint.fragment
        or (endpoint.scheme == "http" and endpoint.hostname not in ("127.0.0.1", "::1", "localhost"))
    ):
        raise ValueError("Use HTTPS or a loopback HTTP mailbox, with credentials in a separate file")
    with os.fdopen(os.open(token_file, os.O_NOFOLLOW | os.O_RDONLY), "rb") as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_size > 4096:
            raise ValueError("Mailbox token requires a private regular file (0400 or 0600)")
        token = source.read(4097).strip().decode("ascii")
    if not token or any(ord(ch) <= 32 or ord(ch) >= 127 for ch in token):
        raise ValueError("Invalid mailbox token file")
    return open_mailbox(url, token=token)


def bound_worker(spark, binding):
    try:
        from jiuwenswarm.factory.lab_agent import LabAgent
        from jiuwenswarm.factory.lab_mailbox import REQUEST_ID
        from jiuwenswarm.factory.lab_manager import report_problems  # noqa: F401 - check factory dependencies on startup
        from jsonschema import Draft202012Validator  # noqa: F401 - required for admission and reports
    except ImportError as exc:
        raise ValueError(
            "Install the pinned factory modules and their dependencies; see deploy/lab_agent/factory.md"
        ) from exc

    fields = {
        "request_id",
        "mailbox",
        "token_file",
        "contract_file",
        "idempotency_key",
        "state_dir",
        "max_release_bytes",
    }
    if set(binding) != fields or not REQUEST_ID.fullmatch(binding["request_id"]):
        raise ValueError("Invalid factory mailbox binding")
    state = Path(binding["state_dir"])
    protected = [Path(v) for v in spark.policy.config["paths"].values()]
    if (
        not state.is_absolute()
        or state != state.resolve()
        or any(state.is_relative_to(p) or p.is_relative_to(state) for p in protected)
    ):
        raise ValueError("Use a separate absolute directory for mailbox state and verified release blobs")
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    if state.stat().st_mode & 0o077:
        raise ValueError("Mailbox state directory must be private (0700)")
    with Path(binding["contract_file"]).open("rb") as source:
        contract_bytes = source.read((1 << 20) + 1)
    if len(contract_bytes) > 1 << 20:
        raise ValueError("Factory contract exceeds one MiB")
    target = spark.policy.config["target"]
    lab = LabAgent(
        mailbox_at(binding["mailbox"], binding["token_file"]),
        name=target,
        kind="external",
        profile=target,
        state=state,
        cache=state / "blobs",
    )
    return SparkMailboxWorker(
        lab,
        spark,
        contract_bytes=contract_bytes,
        idempotency_key=binding["idempotency_key"],
        max_release_bytes=binding["max_release_bytes"],
    )


class _MailboxBindingError(ValueError):
    """A fixed, operator-facing diagnostic. Never include package or response contents."""


def _mailbox_failure(exc):
    """Classify failures without exposing the response body, request contents or credentials."""
    from jiuwenswarm.factory.lab_http import RemoteError

    if isinstance(exc, _MailboxBindingError):
        return "stop", str(exc)
    # Both supported Muk clients encode HTTP status in RemoteError text and wrap
    # transfer failures with an outer RemoteError. Inspect only their status prefix.
    while isinstance(exc, RemoteError):
        match = re.match(r"(GET|HEAD|POST|PUT|upload|download) ([^: ]+): ([1-5][0-9]{2})(?: |$)", str(exc))
        if match:
            method, path, raw_status = match.groups()
            status = int(raw_status)
            if status == 409 and method == "POST" and path.endswith("/messages"):
                return "reconcile", "HTTP 409"
            retry = status in (408, 425, 429, 500, 502, 503, 504)
            return ("retry" if retry else "stop"), f"HTTP {status}"
        cause = exc.__cause__ or exc.__context__
        if not isinstance(cause, (RemoteError, OSError, http.client.HTTPException)):
            break
        exc = cause

    if isinstance(exc, sqlite3.OperationalError):
        # Extended SQLite result codes retain the primary code in the low byte.
        retry = (getattr(exc, "sqlite_errorcode", 0) & 0xff) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
    elif isinstance(exc, socket.gaierror):
        retry = exc.errno == socket.EAI_AGAIN
    elif isinstance(exc, OSError):
        # The resumable blob reader reports a truncated transfer as an OSError without errno.
        retry = (
            isinstance(exc, (ConnectionError, TimeoutError, BlockingIOError, InterruptedError))
            or exc.errno in (errno.ENETDOWN, errno.ENETUNREACH, errno.EHOSTUNREACH, errno.ENOBUFS)
            or (type(exc) is OSError and exc.args == ("Transfer ended early",))
        )
    else:
        retry = isinstance(exc, (Deferred, http.client.IncompleteRead))
    return ("retry" if retry else "stop"), type(exc).__name__


def follow(worker, request_id, stop):
    """Retain the native service during a mailbox outage. All delivery state is replayable."""
    delay = 2
    replayed_conflict = False
    log = logging.getLogger(__name__)
    while not stop.is_set():
        try:
            status = worker.step(request_id)
            if status in ("acknowledged", "cancelled", "failed", "rejected"):
                log.info("Factory request %s: %s", request_id, status)
                return
            delay = 2
            replayed_conflict = False
        except (
            OSError, http.client.HTTPException, ValueError, RuntimeError, LookupError, TypeError,
            sqlite3.OperationalError,
        ) as exc:
            action, reason = _mailbox_failure(exc)
            if action == "stop" or (action == "reconcile" and replayed_conflict):
                log.error(
                    "Mailbox worker stopped for request %s (%s). Inspect the binding and mailbox state.",
                    request_id, reason,
                )
                return
            # A concurrent post (e.g. cancellation) may have won between reading and writing.
            # Fold the current thread once before treating a persistent post conflict as terminal.
            if action == "reconcile":
                replayed_conflict = True
            delay = min(30, delay * 2)
            log.warning("Mailbox request %s: %s; retry in %ss", request_id, reason, delay)
        stop.wait(delay)


def _resolved_engine(pin, reference, *, probe_arch=None):
    """Resolve Muk's bare manifest/config digest against the operator's exact local image."""
    image = _inspect("image", pin)
    if not image or image.get("Architecture") != (probe_arch or "arm64") or image.get("Os") != "linux":
        return None
    if probe_arch is not None and local_image_id(pin):
        return image if pin == reference == image.get("Id") else None
    if (
        pinned_image(pin)
        and pin in (image.get("RepoDigests") or [])
        and reference in (pin.partition("@")[2], image.get("Id"))
    ):
        return image
    return None


def _release_image_resolver(pin, engine, probe_arch, docker):
    """Verify optional OCI index membership before either supported Manager version admits the request."""
    by_digest = docker or (lambda ref: _resolved_engine(pin, ref, probe_arch=probe_arch))
    platform = engine["platform"]
    index = engine.get("index_digest")
    if not index and "variant" not in platform:
        return by_digest
    manifest = engine.get("manifest", {}).get("digest")
    config = engine.get("config", {}).get("digest")
    pinned = by_digest(manifest or config)
    if not pinned or not local_image_id(pinned.get("Id")) or (config and pinned["Id"] != config):
        raise ValueError("Cannot resolve the sealed image to its local configuration")
    selected = pinned
    if index:
        selector = "/".join(platform[k] for k in ("os", "architecture", "variant") if k in platform)
        # Inspect the exact index reference for the sealed platform. Image ID or
        # RepoDigests alone cannot show which child this index selects.
        index_ref = pin.partition("@")[0] + "@" + index
        selected = docker(index) if docker else _inspect("image", index_ref, platform=selector)
        if (
            not selected
            or (selected.get("Descriptor") or {}).get("digest") != manifest
            or selected.get("Id") != pinned["Id"]
        ):
            raise ValueError("Local OCI index does not select the sealed platform manifest and configuration")
    if (
        selected.get("Os") != platform["os"] or selected.get("Architecture") != platform["architecture"]
        or ("variant" in platform and selected.get("Variant") != platform["variant"])
    ):
        raise ValueError("Local image does not confirm the sealed platform variant or architecture")
    verified_refs = {ref for ref in (index, manifest, config) if ref is not None}
    return lambda ref: selected if ref in verified_refs else None


class SparkMailboxWorker:
    """Call step from one designated supervisor per physical target, under its existing host lock."""

    def __init__(
        self,
        muk_agent,
        spark_agent,
        *,
        contract_bytes,
        idempotency_key,
        docker=None,
        max_release_bytes=64 << 20,
    ):
        self.lab, self.spark = muk_agent, spark_agent
        self.contract_bytes = contract_bytes
        self.key = check_name(idempotency_key)
        if type(max_release_bytes) is not int or max_release_bytes < 0:
            raise ValueError("Invalid release byte ceiling")
        self.max_release_bytes = max_release_bytes
        self.docker = docker

    def _admit(self, rid, package, message):
        from jiuwenswarm.factory.contract_v2 import problems as contract_problems, schema_errors
        from jiuwenswarm.factory.lab_manager import task_problems
        from jiuwenswarm.factory.release import blobs, problems_of

        # At b05166d, LabManager.send adds release_digest to a sealed request but the
        # message schema still lists only the original fields. Validate those fields here.
        # prepare_agent_request binds the actual release_digest to the exact document below.
        base_message = dict(message, body={k: v for k, v in message["body"].items() if k != "release_digest"})
        issues = schema_errors(package, "lab-package-1.schema.json") or schema_errors(
            base_message, "lab-message-1.schema.json"
        )
        if issues:
            raise ValueError("Invalid factory package or message: " + issues[0][:300])
        if not package.get("release") or package["lab_task"].get("questions", {}).get("allowed") is False:
            raise ValueError("A sealed release with custody questions enabled is required")
        contract = package["contract"]
        document = package["release"]["document"]
        issues = (
            contract_problems(contract["document"])
            or task_problems(package["lab_task"], contract["document"], contract["sha256"])
            or problems_of(document)
        )
        if issues:
            raise ValueError("Invalid factory release or task: " + issues[0][:300])
        descriptors = blobs(document)
        record = document.get("run_record")
        # Muk transfers a shared digest once. Its verified size must also cover the run record.
        if record is not None and not any(
            row["sha256"] == record["sha256"] and row["size"] == record["size"] for row in descriptors
        ):
            raise ValueError("Factory run record differs from the release blob inventory")
        policy = self.spark.policy
        deadline = time.monotonic() + min(10, policy.config["limits"]["staging_s"])
        with self.spark.cache.deadline(deadline):
            request = prepare_agent_request(
                package, message, self.contract_bytes, idempotency_key=self.key, policy=policy
            )
            policy.validate(request, self.spark.backend.catalog(deadline=deadline))
        if sum(row["size"] for row in descriptors) > self.max_release_bytes:
            raise ValueError("Sealed inputs exceed the operator's release byte ceiling")
        store = self.lab.blob_store()
        store.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        required = sum(row["size"] for row in descriptors if not store.has(row["sha256"], row["size"]))
        if shutil.disk_usage(store.root).free < required + self.spark.reserve_bytes:
            raise Deferred("Insufficient release cache space")
        engine = request["arms"][0]["engine_image"]
        docker = policy.config["docker"]
        probe_arch = probe_architecture(docker) if docker.get("mode") == PROBE_MODE else None
        receipt = self.lab.admit(
            rid,
            verify=True,
            docker=_release_image_resolver(engine, document["engine"], probe_arch, self.docker),
        )
        native = to_agent_request(
            package, message, self.contract_bytes, idempotency_key=self.key, admission=receipt, policy=policy
        )
        # Muk writes the receipt before returning. Persist the admission before a durable native
        # submission so a restarted supervisor can still publish the matching report.
        if self.lab.state:
            path = self.lab.state / "admissions" / f"{rid}.json"
            with path.open("rb") as saved:
                os.fsync(saved.fileno())
            _sync_dir(path.parent)
            _sync_dir(self.lab.state)
        return native

    def _publish(self, rid, package, job):
        from jiuwenswarm.factory.lab_http import RemoteError
        from jiuwenswarm.factory.lab_manager import admission_problems, report_problems

        request, attempt = job["request"], job["attempt_id"]
        evidence = self.spark.evidence
        manifest = evidence.manifest(attempt)
        if manifest_digest(manifest) != job["manifest_sha256"] or job["report_validity"] != "valid":
            raise ValueError("Native evidence differs from the sealed journal or report is invalid")
        with evidence.open_artifact(attempt, "report.json") as stream:
            native = json.load(stream)
        sidecar = None
        if control_evidence.plan_of(package) is not None:
            sample = None
            if any(row["name"] == control_evidence.SAMPLE for row in manifest["artifacts"]):
                with evidence.open_artifact(attempt, control_evidence.SAMPLE) as stream:
                    sample = stream.read(control_evidence.MAX_SIZE + 1)
            sidecar = control_evidence.make_evidence(package, request, native, sample)
        body = factory_report(
            package, request, native, manifest, control_evidence=sidecar,
            open_artifact=lambda ref: evidence.open_artifact(attempt, ref["name"]),
        )
        filled = self.lab.complete_report(rid, body, body["files"])
        readable_media = native_markdown_media(package, request)
        markdown = None
        if readable_media is not None:
            markdown = native_markdown(filled, package, native, manifest,
                                       lambda ref: evidence.open_artifact(attempt, ref["name"]))
            ref = dict(name="report.md", size=len(markdown), sha256=hashlib.sha256(markdown).hexdigest(),
                       media_type=readable_media)
            body["files"].append(ref)
            filled["files"].append(ref)
        if sidecar is not None or markdown is not None:
            from .muk_receiver import _check_budget

            _check_budget(body["files"], request["budgets"]["evidence_bytes"])
        # Validate the projected report and admission before sending any large attachment.
        problems = report_problems(filled, package) or admission_problems(filled, package, rid)
        if problems:
            raise ValueError("Factory report validation: " + "; ".join(problems[:4]))
        requested_types = {ref["name"]: ref["media_type"] for ref in
                           package["lab_task"].get("deliverables", {}).get("files", []) if "media_type" in ref}
        refs = []
        for i, expected in enumerate(body["files"]):
            if expected["name"] in (control_evidence.FILENAME, "report.md"):
                stream = tempfile.TemporaryFile()
                stream.write(sidecar if expected["name"] == control_evidence.FILENAME else markdown)
                stream.seek(0)
                media = expected.get("media_type", "application/json")
            elif expected["name"] == "spark-manifest.json":
                stream = os.fdopen(
                    os.open(evidence.directory(attempt) / MANIFEST, os.O_RDONLY | os.O_NOFOLLOW), "rb"
                )
                media = "application/json"
            else:
                name = manifest["artifacts"][i]["name"]
                stream = evidence.open_artifact(attempt, name)
                media = "application/json" if name.endswith(".json") else "application/octet-stream"
            with stream:
                # Muk accepts a pathname. Keep the safe, already-open spool inode for the entire upload.
                try:
                    ref = self.lab.mailbox.attach(
                        rid,
                        Path(f"/proc/self/fd/{stream.fileno()}"),
                        expected["name"],
                        requested_types.get(expected["name"], media),
                        sha256=expected["sha256"],
                    )
                except RemoteError:
                    # Muk reports both an interrupted upload and changed source bytes through
                    # RemoteError. Retry a transport failure only while the sealed bytes exist.
                    stream.seek(0)
                    if hashlib.file_digest(stream, "sha256").hexdigest() != expected["sha256"]:
                        raise ValueError("Local attachment differs from its sealed digest") from None
                    raise
            if any(expected[k] != ref[k] for k in ("name", "size", "sha256")):
                raise ValueError("Uploaded attachment differs from the sealed inventory")
            refs.append(ref)
        return self.lab.mailbox.post(rid, "lab", "report", self.lab.complete_report(rid, body, refs), refs)

    def _custody(self, rid, thread, job):
        from .muk_receiver import custody_ack

        if job is None:
            raise ValueError("Reported mailbox request has no corresponding native attempt")
        for message in thread["messages"]:
            if (
                message["sender"] != "factory"
                or message["type"] != "question"
                or message["id"] not in thread["open_questions"]
            ):
                continue
            try:
                ack = custody_ack(message["body"])
                if ack is None:
                    continue
                if ack["attempt_id"] != job["attempt_id"]:
                    raise ValueError("Receipt names a different native attempt")
                self.spark.journal.ack(job["attempt_id"], ack["manifest_sha256"], ack["receipt_sha256"])
            except ValueError as exc:
                self.lab.answer(
                    rid, message["id"], f"Custody receipt declined: {exc}", data={"accepted": False}
                )
                continue
            self.lab.answer(rid, message["id"], "Spark recorded the evidence custody receipt.", data=ack)
        return "acknowledged" if self.spark.journal.get(job["attempt_id"])["receipt_sha256"] else "reported"

    def step(self, request_id):
        from jiuwenswarm.factory.lab_agent import owned
        from jiuwenswarm.factory.lab_http import RemoteError

        box = self.lab.mailbox
        thread = box.thread(request_id)
        if thread["ignored"] or thread["invalid"]:
            raise _MailboxBindingError("Mailbox history contains conflicting or invalid messages")
        message = next(
            (m for m in thread["messages"] if m["sender"] == "factory" and m["type"] == "request"), None
        )
        if message is None:
            return "waiting"
        if not owned(self.lab, thread):
            raise _MailboxBindingError("Another Lab Agent already owns this request")
        state = thread["state"]
        package = box.package(request_id)
        plan = control_evidence.plan_of(package)
        terminal = state in ("failed", "rejected", "cancelled")
        if terminal and plan is None:
            return state
        if not self.lab.matches(package):
            raise _MailboxBindingError("Package targets a different Lab Agent profile")
        # Bind replay, including late ACKs, to this operator-selected request and the original bytes.
        package_id, rid = dispatch_ids(package, self.key)
        if (
            rid != request_id
            or package_id != package["package_id"]
            or package_id != message["body"]["package_id"]
            or package["contract"]["sha256"] != hashlib.sha256(self.contract_bytes).hexdigest()
        ):
            raise _MailboxBindingError("Operator binding differs from factory request")
        extension = package["lab_task"].get("extensions", {}).get(EXTENSION, {})
        attempt = extension.get("attempt_id")
        try:
            job = self.spark.journal.get(attempt)
        except KeyError:
            job = None
        package_sha256 = digest(package)
        if job and (job["request"]["request_id"] != rid or job["request"]["package_sha256"] != package_sha256):
            raise ValueError("Attempt belongs to another factory package")
        queue = getattr(box, "delivery_queue", None)
        if state == "requested" and queue is not None:
            try:
                deliveries = queue()
            except NotImplementedError:
                pass  # Older HTTP mailboxes have no preparation holds.
            else:
                if not any(
                    row["request_id"] == rid and row["state"] == "requested" and row["readiness"] == "ready"
                    for row in deliveries
                ):
                    return "waiting"
        waiting = "awaiting_teardown" if plan is not None else None

        def close_before_submission():
            # A native control client can concurrently submit the same approved plan.
            # The durable fence and submission compete in one journal write transaction.
            if (
                plan and valid_id(attempt) and job is None
                and extension.get("target") == plan.get("context", {}).get("target_id") == self.spark.journal.target
                and not any(m["type"] == "progress" for m in thread["messages"])
            ):
                return self.spark.journal.close_unstarted(rid, attempt, package_sha256)
            return False

        if terminal:
            if not valid_id(attempt) or plan.get("context", {}).get("target_id") != self.spark.journal.target:
                raise ValueError("Terminal lifecycle request has no valid bound target and attempt")
            if job and not job["manifest_sha256"] and not job["cancel_requested"]:
                self.spark.journal.cancel(attempt)

            def confirm_unstarted():
                # Older workers could post pre-submission rejection/cancellation before
                # the journal supported fences. A failed run alone cannot prove absence.
                if state in ("rejected", "cancelled") and not close_before_submission():
                    return False
                return self.spark.confirm_unstarted(rid, attempt, package_sha256)

            done = control_evidence.handle_teardown(
                self.lab, rid, package, job, [], thread, attempt_id=attempt, confirm_unstarted=confirm_unstarted
            )
            return state if done else waiting
        if state == "reported":
            status = self._custody(rid, thread, job)
            if plan is not None:
                done = control_evidence.handle_teardown(
                    self.lab, rid, package, job, self.spark.journal.resources(attempt), thread
                )
                if not done:
                    return "reported"
            return status

        def cancel_before_submission():
            close_before_submission()
            # If native submission won the race, let the supervisor seal its
            # cancellation report rather than declaring that nothing started.
            try:
                pending = self.spark.journal.get(attempt)
            except KeyError:
                self.lab.cancelled(rid)
                return waiting or "cancelled"
            if pending["request"]["request_id"] != rid or pending["request"]["package_sha256"] != package_sha256:
                raise ValueError("Concurrent attempt belongs to another factory package")
            self.spark.journal.cancel(attempt)
            return "running"

        if state == "cancel_requested":
            if job is None:
                return cancel_before_submission()
            job = self.spark.journal.cancel(attempt)
        if job is None or state == "requested":
            admission_started = time.monotonic()
            try:
                request = self._admit(rid, package, message)
            except RemoteError:
                raise  # The follower distinguishes an outage from a permanent HTTP refusal.
            except (ValueError, KeyError, TypeError, IndexError) as exc:
                close_before_submission()
                if state == "requested":
                    self.lab.reject(rid, str(exc)[:512])
                    return waiting or "rejected"
                self.lab.fail(rid, str(exc)[:512])
                return waiting or "failed"
            if state == "requested":
                self.lab.accept(rid, "Release verified. Preparing the approved Spark attempt.")
            # A cancel or another claimant may have arrived during release verification.
            current = box.thread(rid)
            if current["ignored"] or current["invalid"] or not owned(self.lab, current):
                raise ValueError("Conflicting mailbox claim")
            if current["state"] == "cancel_requested":
                return cancel_before_submission()
            if current["state"] not in ("accepted", "running"):
                return waiting or current["state"]
            try:
                if plan is not None:
                    budget = request["budgets"]
                    reserved = budget["staging_s"] + budget["startup_s"]
                    if time.monotonic() - admission_started + reserved > plan["phase_caps"]["admit_build_s"]:
                        raise ValueError("Verified admission exhausted the Manager's admission/startup budget")
                job = self.spark.submit(request)
            except ValueError as exc:
                close_before_submission()
                self.lab.fail(rid, str(exc)[:512])
                return waiting or "failed"
        if not job["manifest_sha256"]:
            data = {"attempt_id": attempt, "stage": job["stage"]}
            if not any(m["type"] == "progress" and m["body"].get("data") == data for m in thread["messages"]):
                self.lab.progress(rid, f"Spark attempt {job['stage']}", data=data)
            return "running"
        # A cancelled native attempt can still have a sealed report and recoverable evidence.
        if job["report_validity"] != "valid":
            self.lab.fail(rid, "Native report failed validation. Inspect the retained Spark spool.")
            return waiting or "failed"
        try:
            self._publish(rid, package, job)
        except RemoteError:
            raise
        except FileNotFoundError:
            self.lab.fail(rid, "A local file required for sealed report delivery is missing. Inspect the Spark spool.")
            return waiting or "failed"
        except (ValueError, KeyError, TypeError) as exc:
            self.lab.fail(rid, f"Could not verify sealed report: {str(exc)[:384]}")
            return waiting or "failed"
        return "reported"
