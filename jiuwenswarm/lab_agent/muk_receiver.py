"""Factory-side Spark custody helper for Muk's LabManager and task-scoped store.

Pass the native request approved by the factory. The factory process owns the
store and factory mailbox credential. This helper runs on the POSIX factory
host where Muk's Store supports fsync on directories and advisory file locks.
Raw attachments are verified on disk in Store's 1 MiB chunks. JSON metadata
and individual scorer inputs use the existing Manager and Spark parser limits.
"""

from copy import copy
import fcntl
import hashlib
import json
import os
import tempfile
from pathlib import Path

from . import control_evidence, profile_binding
from .evidence import MAX_ENTRIES, MAX_METADATA
from .factory_bridge import factory_report, native_markdown, native_markdown_media
from .journal import canonical, check_digest, check_name
from .service import verify_received_report

ACK_PREFIX = "spark-agent.ack/1 "


def custody_ack(body):
    """Parse our typed question text, leaving ordinary Manager questions alone."""
    text = body.get("text") if isinstance(body, dict) else None
    if not isinstance(text, str) or not text.startswith(ACK_PREFIX):
        return None
    encoded = text[len(ACK_PREFIX) :]
    if len(encoded) > 1024 or set(body) != {"text"}:
        raise ValueError("invalid Spark custody question")
    ack = json.loads(encoded)
    if (
        not isinstance(ack, dict)
        or set(ack) != {"schema", "attempt_id", "manifest_sha256", "receipt_sha256"}
        or ack["schema"] != "spark-agent.ack/1"
        or canonical(ack).decode() != encoded
    ):
        raise ValueError("invalid Spark custody acknowledgement")
    check_name(ack["attempt_id"])
    check_digest(ack["manifest_sha256"])
    check_digest(ack["receipt_sha256"])
    return ack


def _inventory(files):
    """File names and exact byte identities, independent of MIME type and order."""
    entries = {}
    for row in files:
        name, size = row["name"], row["size"]
        if name in entries or type(size) is not int or size < 0:
            raise ValueError("duplicate or invalid factory attachment")
        entries[name] = (check_digest(row["sha256"]), size)
    return entries


def _check_budget(refs, limit):
    files = _inventory(refs)
    metadata = ("spark-report.json", "spark-manifest.json")
    if any(name not in files or files[name][1] > MAX_METADATA for name in metadata):
        raise ValueError("missing or oversized Spark report or manifest")
    evidence_bytes = sum(size for name, (_, size) in files.items() if name != "spark-manifest.json")
    if len(files) > MAX_ENTRIES + 1 + int("report.md" in files) or evidence_bytes > limit:
        raise ValueError("Spark evidence exceeds the approved inventory or byte budget")


class _VerifiedMailbox:
    """Hand Muk immutable, verified copies while its ordinary report validator runs."""

    def __init__(self, mailbox, snapshots):
        self.mailbox = mailbox
        self.snapshots = snapshots
        self.previous = None

    def __getattr__(self, name):
        return getattr(self.mailbox, name)

    def file_path(self, request_id, reference):
        from jiuwenswarm.factory.blobstore import BlobError
        from jiuwenswarm.factory.lab_http import RemoteMailbox
        from jiuwenswarm.factory.lab_mailbox import MailboxError

        sha, size = reference["sha256"], reference["size"]
        snapshot = self.snapshots.path(sha)
        if self.previous == snapshot and self.snapshots.has(sha, size):
            return snapshot
        if self.previous is not None:
            # Muk has finished storing the preceding file before asking for another.
            self.previous.unlink()
        try:
            source = self.mailbox.file_path(request_id, reference)
        except MailboxError as exc:
            # Letting Muk catch this exception would record an immutable invalid
            # observation for an interrupted download.
            raise OSError("Spark evidence transfer could not be verified; retry collection") from exc
        try:
            with source.open("rb") as stream:
                if os.fstat(stream.fileno()).st_size != size:
                    raise BlobError("Unexpected cached attachment size")
                self.snapshots.receive(sha, size, 0, stream, size)
        except BlobError as exc:
            # Only replace a damaged download cache entry. Keep the authoritative
            # mailbox and any previous Manager evidence untouched.
            if not isinstance(self.mailbox, RemoteMailbox):
                raise OSError("Spark evidence differs from the declared attachment") from exc
            cache = self.mailbox.cache
            if source != cache / "blobs" / "sha256" / sha:
                raise OSError("Spark evidence differs from the declared attachment") from exc
            with tempfile.TemporaryDirectory(dir=cache) as scratch:
                fresh = copy(self.mailbox)
                fresh.cache = Path(scratch)
                try:
                    verified = fresh.file_path(request_id, reference)
                except MailboxError as recovery:
                    raise OSError("Spark evidence could not be recovered from the mailbox") from recovery
                # Both directories share a filesystem. Replace the cache entry only
                # after the fresh HTTP download has checked its complete digest.
                os.replace(verified, source)
            # A shortened read can have left a prefix in our private snapshot store.
            partial = self.snapshots.root / "partial" / sha
            partial.unlink(missing_ok=True)
            with source.open("rb") as stream:
                try:
                    self.snapshots.receive(sha, size, 0, stream, size)
                except BlobError as recovery:
                    raise OSError("Recovered Spark evidence differs from the declared attachment") from recovery
        self.previous = snapshot
        return snapshot


def collect_spark_report(manager, task_id, request_id, evidence_bytes):
    """Ingest a bounded Spark report without registering any unverified file."""
    from jiuwenswarm.factory.blobstore import BlobStore

    thread = manager.mailbox.thread(request_id)
    if thread["state"] != "reported":
        raise ValueError("no final Spark report")
    ignored = {m["id"] for m in thread["ignored"]}
    (message,) = [
        m for m in thread["messages"]
        if m["sender"] == "lab" and m["type"] == "report" and m["id"] not in ignored
    ]
    _check_budget(message["files"], evidence_bytes)
    with tempfile.TemporaryDirectory(dir=manager.store.home) as scratch:
        scoped = copy(manager)
        scoped.mailbox = _VerifiedMailbox(manager.mailbox, BlobStore(scratch))
        result = scoped.report(task_id, request_id)
    if result.get("valid") is True:
        observation = manager.store.read(task_id, result["evidence_id"])
        if observation["kind"] != "lab_report" or observation["values"] != result["report"]:
            raise ValueError("Stored Manager observation differs from the accepted report; reconcile its history")
    return result, message


def _post_custody(manager, task_id, request_id, record, ack):
    text = ACK_PREFIX + canonical(ack).decode()
    # Serialize retries on the immutable record itself. A post may have succeeded
    # before the previous process got its response. A retry finds that question.
    with (manager.store.home / record["location"]).open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        messages = manager.mailbox.thread(request_id)["messages"]
        if not any(
            m["sender"] == "factory" and m["type"] == "question" and m["body"] == {"text": text}
            for m in messages
        ):
            manager.ask(task_id, request_id, text)


def verified_spark_receipt(manager, task_id, native_request, result, message):
    """Check the accepted factory projection against the approved request and stored raw evidence."""
    from jiuwenswarm.factory.store import NotFound

    request_id = native_request["request_id"]
    if result.get("valid") is not True or result.get("state") != "reported":
        raise ValueError(f"factory did not accept the report: {result.get('problems', [])}")
    store = manager.store
    values = result["report"]
    evidence_id = result["evidence_id"]
    # Use the exact envelope and package committed by Muk's scoped Manager.
    envelope = json.loads(store.artifact_bytes(task_id, request_id + ":report.json"))
    if envelope != message:
        raise ValueError("stored and observed report messages differ")
    package = json.loads(store.artifact_bytes(task_id, "lab-package:" + values["package_id"]))
    files = _inventory(values["files"])
    if files != _inventory(message["files"]):
        raise ValueError("stored factory inventory differs from the report attachments")
    with tempfile.TemporaryDirectory() as tmp:
        objects = Path(tmp) / "objects"
        objects.mkdir()
        for entry in values["files"]:
            record = store.read_artifact(task_id, entry["artifact_id"])
            digest, size = files[entry["name"]]
            if (record["sha256"], record["size"]) != (digest, size):
                raise ValueError("stored factory artifact differs from its declared identity")
            link = objects / digest
            if not link.exists():
                link.symlink_to((store.home / record["location"]).resolve(strict=True))
        manifest = json.loads((objects / files["spark-manifest.json"][0]).read_bytes())
        report = json.loads((objects / files["spark-report.json"][0]).read_bytes())
        sidecar = None
        if control_evidence.plan_of(package) is not None:
            sample = None
            sample_ref = next((ref for ref in manifest["artifacts"] if ref["name"] == control_evidence.SAMPLE), None)
            if sample_ref is not None:
                if sample_ref["size"] > control_evidence.MAX_SIZE:
                    raise ValueError("Oversized stored control telemetry")
                sample_digest = check_digest(sample_ref["sha256"])
                if (sample_digest, sample_ref["size"]) not in files.values():
                    raise ValueError("Native control telemetry is missing from the stored report attachments")
                with (objects / sample_digest).open("rb") as stream:
                    sample = stream.read(control_evidence.MAX_SIZE + 1)
            sidecar = control_evidence.make_evidence(package, native_request, report, sample)
            stored = files.get(control_evidence.FILENAME)
            if stored != (hashlib.sha256(sidecar).hexdigest(), len(sidecar)):
                raise ValueError("Stored control evidence differs from the independently reconstructed sidecar")
        projected = factory_report(
            package, native_request, report, manifest, control_evidence=sidecar,
            open_artifact=lambda ref: (objects / ref["sha256"]).open("rb"),
        )
        body = dict(envelope["body"])
        requested_files = package["lab_task"].get("deliverables", {}).get("files", [])
        if "report.md" not in files and any(ref["name"] == "report.md" for ref in requested_files):
            raise ValueError("Required Agent Markdown is missing from the returned evidence")
        if "report.md" in files:
            media = native_markdown_media(package, native_request)
            if media is None or not any(ref["name"] == "report.md" and ref.get("media_type") == media
                                        for ref in message["files"]):
                raise ValueError("Unexpected Agent Markdown attachment or media type")
            readable_sha, size = files["report.md"]
            projected["files"].append(dict(name="report.md", sha256=readable_sha, size=size))
        if _inventory(projected.pop("files")) != files or _inventory(body.pop("files")) != files:
            raise ValueError("native manifest and factory attachment inventories differ")
        if package.get("release"):
            # LabManager.report validates this independently generated admission.
            body.pop("admission")
        if body != projected:
            raise ValueError("factory report differs from the native Spark projection")
        verify_received_report(native_request, report, manifest, objects)
        if "report.md" in files:
            # Reconstruct once on the receiving host. A durable receipt pins the original sender
            # bytes across renderer upgrades and lost ACKs.
            try:
                previous = json.loads(store.artifact_bytes(task_id, request_id + ":spark-custody.json"))
            except NotFound:
                markdown = native_markdown(envelope["body"], package, report, manifest,
                                           lambda ref: (objects / ref["sha256"]).open("rb"))
                if (hashlib.sha256(markdown).hexdigest(), len(markdown)) != files["report.md"]:
                    raise ValueError("Stored Agent Markdown differs from the native execution evidence") from None
            else:
                if previous["receipt"].get("readable_sha256") != files["report.md"][0]:
                    raise ValueError("Stored Agent Markdown differs from its original custody receipt")
        capture = None
        binding = package["lab_task"].get("extensions", {}).get(profile_binding.EXTENSION)
        if binding and report["execution_outcome"] == "completed":
            capture = profile_binding.verify_capture(binding, native_request, manifest, objects, Path(tmp))
    receipt = dict(
        schema="spark-agent.muk-receipt/1",
        request_id=request_id,
        attempt_id=report["attempt_id"],
        package_sha256=native_request["package_sha256"],
        evidence_id=evidence_id,
        manifest_sha256=files["spark-manifest.json"][0],
        report_sha256=files["spark-report.json"][0],
    )
    if capture is not None:
        receipt["verified_capture"] = capture
    if "report.md" in files:
        receipt["readable_sha256"] = files["report.md"][0]
    if sidecar is not None:
        receipt["control_evidence_sha256"] = hashlib.sha256(sidecar).hexdigest()
    return receipt


def receive_spark_report(manager, task_id, request_id, native_request):
    """Verify and retain the complete result, then send the same ACK on retry.

    Requires a mailbox-routed LabManager, a local factory Store and a lab task
    allowing questions. A valid failed test is eligible for evidence custody.
    """
    if manager.route != "mailbox" or native_request["request_id"] != request_id:
        raise ValueError("expected a mailbox-routed Manager and its approved Spark request")
    package = manager.mailbox.package(request_id)
    questions_allowed = package["lab_task"].get("questions", {}).get("allowed", True)
    if package["origin"]["task_id"] != task_id or not questions_allowed:
        raise ValueError("wrong factory task or custody questions disabled")
    result, message = collect_spark_report(manager, task_id, request_id, native_request["budgets"]["evidence_bytes"])
    receipt = verified_spark_receipt(manager, task_id, native_request, result, message)
    ack = dict(
        schema="spark-agent.ack/1",
        attempt_id=receipt["attempt_id"],
        manifest_sha256=receipt["manifest_sha256"],
        receipt_sha256=hashlib.sha256(canonical(receipt)).hexdigest(),
    )
    # One atomic Store registration binds the immutable report, receipt and
    # outgoing ACK. A crash before or after the subsequent post is replayable.
    outbox = manager.store.put_artifact(
        task_id,
        request_id + ":spark-custody.json",
        canonical({"receipt": receipt, "ack": ack}),
        "application/json",
        None,
    )
    _post_custody(manager, task_id, request_id, outbox, ack)
    return ack


def main(argv=None):
    import argparse

    parser = argparse.ArgumentParser(
        description="Verify a Spark report in an existing POSIX Muk factory store and post its custody ACK."
    )
    parser.add_argument("--home", required=True, type=Path, help="existing factory home containing factory.sqlite")
    parser.add_argument("--task-id", required=True)
    parser.add_argument("--request-id", required=True)
    parser.add_argument("--native-request-file", required=True, help="the factory's approved native Spark request")
    parser.add_argument("--mailbox", required=True, help="Muk HTTPS endpoint or loopback HTTP tunnel")
    parser.add_argument("--token-file", required=True, help="private file containing the factory-role mailbox token")
    args = parser.parse_args(argv)
    home = args.home.expanduser().resolve()
    if not (home / "factory.sqlite").is_file():
        parser.error("--home must name the existing factory store that dispatched the request")
    try:
        from jiuwenswarm.factory.lab_manager import LabManager
        from jiuwenswarm.factory.store import Store
    except ModuleNotFoundError as exc:
        if exc.name and exc.name.startswith("jiuwenswarm.factory"):
            parser.error("install the pinned m2-muk-2 factory package alongside jiuwenswarm.lab_agent")
        raise
    from .__main__ import load
    from .muk_worker import mailbox_at

    request = load(args.native_request_file)
    mailbox = mailbox_at(args.mailbox, args.token_file)
    with Store(home) as store:
        manager = LabManager(store, mailbox, route="mailbox")
        ack = receive_spark_report(manager, args.task_id, args.request_id, request)
    print(canonical(ack).decode())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
