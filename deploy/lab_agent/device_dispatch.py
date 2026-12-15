"""Manager-side staging, GPU selection and recoverable mailbox publication."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import json
import logging

from deploy.lab_agent.device_queue import DeviceQueue
from jiuwenswarm.factory import release
from jiuwenswarm.factory.blobstore import _fsync_dir, push
from jiuwenswarm.factory.lab_device import DEVICE_TTL_S, GPU_PROFILES, memory_headroom, observation_time
from jiuwenswarm.factory.lab_http import MailboxIO
from jiuwenswarm.factory.lab_mailbox import (
    Mailbox, MailboxError, TERMINAL, _install, canonical, check_message, request_published,
)

_LOG = logging.getLogger(__name__)
_PUBLIC = ("sequence", "request_id", "state", "target_id", "gpu_uuid", "attempts", "reason", "next_attempt_at")


def _digest(package):
    return hashlib.sha256(canonical(package).encode()).hexdigest()


def _blobs(package):
    return release.blobs((package.get("release") or {}).get("document") or {})


def _worker_body(job):
    payload = job["payload"]
    body = dict(payload["body"], dispatch_gpu_uuid=job["gpu_uuid"])
    if minimum := payload["requirements"].get("min_free_vram_bytes"):
        body["dispatch_min_free_vram_bytes"] = minimum
    return body


def _device(tid, info):
    row = dict(target_id=tid, profile=info.get("profile"), gpu_uuid=None, free_vram_bytes=None,
               observed_at=None, lease_owner=None, state="unavailable", queue_depth=0)
    health = info.get("health") or {}
    if not info.get("enabled", True):
        return dict(row, state="disabled")
    if not health.get("reachable"):
        return dict(row, state="offline")
    body = health.get("body")
    device = body.get("device") if isinstance(body, dict) else None
    try:
        age = (datetime.now(timezone.utc) - observation_time(device)).total_seconds()
    except ValueError:
        return row
    row.update({key: device[key] for key in ("gpu_uuid", "free_vram_bytes", "observed_at", "lease_owner")})
    if "available_unified_bytes" in device:
        row["available_unified_bytes"] = device["available_unified_bytes"]
    if "profile" in device and device["profile"] != row["profile"]:
        return row  # A worker for another hardware class is attached to this mailbox.
    if not 0 <= age <= DEVICE_TTL_S:
        row["state"] = "stale"
    elif device["busy"] or (info.get("registry_state") or {}).get("state", "ready") != "ready":
        row["state"] = "busy"
    elif (info.get("readiness") or {}).get("ready") is not False:
        row["state"] = "idle"
    return row


class DeviceDispatcher:
    def __init__(self, manager, config):
        self.manager = manager
        self.inbox = Mailbox(manager.factory_home / "dispatch-inbox")
        self.io = MailboxIO(self.inbox)
        self.queue = DeviceQueue(self.inbox.root / "dispatch.sqlite",
                                 capacity=config.get("capacity", 128), max_attempts=config.get("max_attempts", 3))
        self._recover_cancellations()

    def supports(self, reqs):
        return reqs.get("profile") in GPU_PROFILES or bool(reqs.get("eligible_profiles"))

    def require_match(self, reqs):
        if not any(self._matches(tid, reqs) for tid in self.manager.targets_cfg):
            raise ValueError("No configured device matches the sealed delivery requirements")

    def _matches(self, tid, reqs):
        cfg = self.manager.targets_cfg[tid]
        return (cfg.get("enabled") and reqs.get("target_affinity") in (None, tid)
                and cfg.get("profile") in (reqs.get("eligible_profiles") or GPU_PROFILES)
                and reqs.get("profile") in (None, cfg.get("profile"))
                and (self.manager.registry.allow_spillover or reqs.get("team_id") in (None, cfg["team_id"])))

    def metadata(self, request_id):
        try:
            return json.loads((self.inbox._dir(request_id) / "dispatch.json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None

    def stage(self, request_id, package, reqs, *, kind="mailbox"):
        meta = dict(kind=kind, requirements=reqs, package_sha256=_digest(package))
        directory = self.inbox._dir(request_id)
        if not self.metadata(request_id):
            self.require_match(reqs)
        self.inbox.open_request(request_id, package)
        try:
            _install(directory, "dispatch.json", canonical(meta).encode())
        except FileExistsError:
            if self.metadata(request_id) != meta:
                raise MailboxError("Request already staged with different routing requirements") from None
            return False
        for parent in (directory, directory.parent, self.inbox.root):
            _fsync_dir(parent)
        return True

    def _package(self, rid, payload):
        package = self.inbox.package(rid)
        if _digest(package) != payload["package_sha256"]:
            raise MailboxError("Staged package changed")
        return package

    def submit(self, request_id, message, files=(), *, delivery_id=None):
        meta = self.metadata(request_id)
        if not meta or meta["kind"] == "v2":
            raise MailboxError("An execution package must be staged before dispatch")
        if message is not None and not isinstance(message, dict):
            raise MailboxError("Expected a request object")
        if {"dispatch_gpu_uuid", "dispatch_min_free_vram_bytes"}.intersection(message or {}):
            raise MailboxError("Only the dispatcher selects a GPU")
        payload = dict(meta, body=message or {}, files=list(files), delivery_id=delivery_id)
        package = self._package(request_id, payload)
        if self.inbox.blobs_missing(request_id, _blobs(package)):
            raise MailboxError("Stage all release blobs before dispatch")
        with self.io.post_lock:
            posted = self.inbox.latest(request_id, "request")
            if posted:
                if posted["body"] != payload["body"] or posted["files"] != payload["files"]:
                    raise MailboxError("Request already published with a different payload")
            else:
                check_message("factory", "request", message, self.inbox.thread(request_id))
                self.inbox._check_post_files(request_id, payload["files"])
            job = self.queue.enqueue(request_id, payload)
            self._ensure_receipt(job)
            return job

    def _ensure_receipt(self, job):
        # A restart between SQLite admission and writing the receipt must not lose a send.
        rid, payload = job["request_id"], job["payload"]
        if not self.inbox.latest(rid, "request"):
            self.inbox.post(rid, "factory", "request", payload["body"], payload["files"])

    def cancel(self, rid, body):
        if body is not None and not isinstance(body, dict):
            raise MailboxError("Expected a cancellation object")
        body = body or {"reason": "Cancelled before dispatch"}
        if set(body) != {"reason"} or not isinstance(body["reason"], str):
            raise MailboxError("A cancellation must include a text reason")
        with self.io.post_lock:
            try:
                self.queue.cancel(rid, reason="cancelled_before_dispatch", body=body)
            except ValueError as exc:
                raise MailboxError("Assignment changed. Check the request and retry cancellation") from exc
            self._recover_cancellations()
            return self.inbox.latest(rid, "cancel")

    def _recover_cancellations(self):
        for rid, body in self.queue.pending_cancellations():
            self._ensure_receipt(self.queue.get(rid))
            if not self.inbox.latest(rid, "cancel"):
                self.inbox.post(rid, "factory", "cancel", body)
            if not self.inbox.latest(rid, "cancelled"):
                self.inbox.post(rid, "lab", "cancelled", {"note": "Cancelled at Manager before dispatch"})
            _fsync_dir(self.inbox._dir(rid) / "messages")
            self.queue.acknowledge_cancellation(rid)

    def _probe(self, tid):
        try:
            info = self.manager.probe_target(tid)
        except (OSError, ValueError):
            info = {"health": {"reachable": False}}
        info.setdefault("profile", self.manager.targets_cfg[tid].get("profile"))
        return info, _device(tid, info)

    def probes(self):
        targets = self.manager.targets_cfg
        with ThreadPoolExecutor(max_workers=min(16, len(targets))) as pool:
            probes = dict(zip(targets, pool.map(self._probe, targets)))
        # Two routes to one physical GPU must agree it is idle.
        busy = {d["gpu_uuid"] for _, d in probes.values() if d["state"] == "busy"}
        for _, device in probes.values():
            if device["state"] == "idle" and device["gpu_uuid"] in busy:
                device["state"] = "busy"
        return probes

    def _eligible(self, tid, reqs, probe):
        info, device = probe
        if not self._matches(tid, reqs) or device["state"] != "idle":
            return None
        if device["profile"] != self.manager.targets_cfg[tid].get("profile"):
            return None
        if (memory_headroom(device) or 0) < reqs.get("min_free_vram_bytes", 0):
            return None
        ok, _, _, _, details = self.manager._check_target_eligibility(tid, reqs, probe=info)
        return details if ok else None

    def _candidates(self, job, probes):
        reqs = job["payload"]["requirements"]
        choices = []
        for tid, probe in probes.items():
            if tid in job["fenced_targets"] or tid == job["target_id"]:
                continue
            details = self._eligible(tid, reqs, probe)
            if details is not None:
                team = self.manager.targets_cfg[tid]["team_id"]
                choices.append((tid == job["last_target_id"], reqs.get("team_id") not in (None, team),
                                not details.get("pack_staged"), tid, probe[1]["gpu_uuid"]))
        return [(tid, uuid) for *_, tid, uuid in sorted(choices)]

    def _transfer(self, job, mb):
        rid, payload = job["request_id"], job["payload"]
        package = self._package(rid, payload)
        mb.open_request(rid, package)
        for ref in payload["files"]:
            copied = mb.attach(rid, self.inbox.file_path(rid, ref), ref["name"],
                               media_type=ref.get("media_type", "application/octet-stream"), sha256=ref["sha256"])
            if any(copied[key] != ref[key] for key in ("name", "size", "sha256")):
                raise MailboxError("Transferred file differs from staged reference")
        blobs = _blobs(package)
        if blobs:
            push(mb, rid, [(row, self.inbox.blob_path(rid, row["sha256"])) for row in blobs])
            if mb.blobs_missing(rid, blobs):
                raise MailboxError("Incomplete release transfer")

    def _ready(self, job, probe):
        return (probe[1]["gpu_uuid"] == job["gpu_uuid"]
                and self._eligible(job["target_id"], job["payload"]["requirements"], probe) is not None)

    def _publish(self, job):
        rid, tid, generation = job["request_id"], job["target_id"], job["generation"]
        try:
            mb = self.manager._mailbox(tid, "factory")
            self._transfer(job, mb)
            if not self._ready(job, self._probe(tid)):
                return self.queue.retry(rid, "device_changed_during_transfer", generation=generation)
        except Exception:
            _LOG.warning("Preflight failed for %s on %s", rid, tid, exc_info=True)
            return self.queue.retry(rid, "preflight_failed", generation=generation)
        # From this commit onwards even a lost POST acknowledgement holds both leases.
        job = self.queue.publishing(rid, generation=generation)
        self._post(job, mb)

    def _post(self, job, mb):
        rid, payload = job["request_id"], job["payload"]
        mb.post(rid, "factory", "request", _worker_body(job), payload["files"])
        self._activate(job)

    def _activate(self, job):
        rid = job["request_id"]
        self.manager.bind_dispatch(job, self._package(rid, job["payload"]))
        return self.queue.activate(rid, generation=job["generation"])

    def _has_spare(self, job, probes):
        leased = {item["gpu_uuid"] for item in self.queue.pending() if item["target_id"]}
        return any(gpu not in leased for _, gpu in self._candidates(job, probes))

    def _close(self, job, mb):
        rid, generation = job["request_id"], job["generation"]
        self.queue.fencing(rid, generation=generation)
        if mb.close_if_unclaimed(rid) is True:
            self.queue.requeue_unstarted(rid, "closed_before_claim", generation=generation)
            return True
        self.queue.note(rid, "awaiting_claim_confirmation", generation=generation)
        return False

    def _reconcile(self, job, probes):
        rid, tid, generation = job["request_id"], job["target_id"], job["generation"]
        if tid not in probes or not probes[tid][0]["health"].get("reachable"):
            return self.queue.note(rid, "awaiting_original_mailbox", generation=generation)
        mb = self.manager._mailbox(tid, "factory")
        mb.timeout_s, mb.retries = 4, 1
        thread = mb.thread(rid)
        if thread["invalid"] or thread["ignored"]:
            return self.queue.note(rid, "invalid_mailbox_history", generation=generation)
        if job["state"] in {"publishing", "fencing"}:
            payload = job["payload"]
            if _digest(mb.package(rid)) != payload["package_sha256"]:
                return self.queue.note(rid, "remote_package_conflict", generation=generation)
            if request_published(thread):
                sent = next(m for m in thread["messages"] if m["type"] == "request")
                if sent["body"] != _worker_body(job) or sent["files"] != payload["files"]:
                    return self.queue.note(rid, "remote_request_conflict", generation=generation)
            if job["state"] == "fencing":
                # A fence can race with acceptance or a previous successful close.
                # Check the tombstone before interpreting any cancellation as final.
                if self._close(job, mb) or not request_published(thread):
                    return
            elif not request_published(thread):
                # A timed-out POST could still arrive. Even an empty mailbox must
                # permanently refuse that POST before a replacement can be used.
                ready = self._ready(job, probes[tid])
                if (not ready or job["attempts"] >= self.queue.max_attempts) and self._has_spare(job, probes):
                    return self._close(job, mb)
                if not ready:
                    return self.queue.note(rid, "awaiting_original_device", generation=generation)
                if retry := self.queue.retry_post(rid, generation=generation):
                    self._post(retry, mb)
                return
            job = self._activate(job)
        if not request_published(thread):
            return self.queue.note(rid, "awaiting_original_mailbox", generation=generation)
        if thread["state"] in TERMINAL:
            outcome = {"reported": "completed", "cancelled": "cancelled"}.get(thread["state"], "failed")
            return self.queue.finish(rid, outcome, generation=generation)
        if any(m["type"] == "accepted" for m in thread["messages"]):
            if job.get("reason"):
                self.queue.note(rid, None, generation=generation)
            return
        if job["state"] == "active" and thread["state"] == "requested":
            receipt = mb.delivery_receipt(rid) or {}
            held = receipt.get("readiness") == "waiting_prep"
            if held and not (receipt.get("reason") or "").startswith("Target configuration: "):
                return self.queue.note(rid, "preparation_hold", generation=generation)
            if held or not self._ready(job, probes[tid]):
                if not self._has_spare(job, probes):
                    return self.queue.note(rid, "awaiting_compatible_device", generation=generation)
                return self._close(job, mb)
        if job.get("reason"):
            self.queue.note(rid, None, generation=generation)

    def _advance(self, job, probes):
        try:
            if job["state"] == "reserved":
                if job["target_id"] not in probes or not self._ready(job, probes[job["target_id"]]):
                    self.queue.retry(job["request_id"], "reservation_unavailable", generation=job["generation"])
                    return
                self._publish(job)
            else:
                self._reconcile(job, probes)
        except Exception:
            _LOG.warning("Cannot confirm dispatch of %s", job["request_id"], exc_info=True)
            current = self.queue.get(job["request_id"])
            if current["state"] in {"publishing", "active", "fencing"}:
                self.queue.note(job["request_id"], "awaiting_mailbox_confirmation", generation=job["generation"])

    def _schedule(self, pool, transfers):
        with self.io.post_lock:
            self._recover_cancellations()
        for rid, future in list(transfers.items()):
            if future.done():
                del transfers[rid]
                future.result()
        jobs = self.queue.pending()
        if not jobs:
            return
        probes = self.probes()
        # Control requests run separately. A long model transfer on one worker
        # must not prevent the next pass from feeding another GPU.
        active = [j for j in jobs if j["state"] in {"publishing", "active", "fencing"}
                  and j["request_id"] not in transfers]
        if active:
            with ThreadPoolExecutor(max_workers=min(16, len(active))) as control:
                list(control.map(lambda job: self._advance(job, probes), active))
        pending = self.queue.pending()
        leased = {job["gpu_uuid"] for job in pending if job["target_id"]}
        for job in pending:
            rid = job["request_id"]
            if rid in transfers:
                continue
            if job["state"] == "queued" and job["next_attempt_at"] <= self.queue.clock():
                with self.io.post_lock:
                    self._ensure_receipt(job)
                for tid, uuid in self._candidates(job, probes):
                    if uuid not in leased and (reserved := self.queue.reserve(rid, tid, uuid)):
                        job = reserved
                        leased.add(uuid)
                        break
                else:
                    self.queue.defer(rid, "no_idle_compatible_device")
            if job["state"] == "reserved":
                transfers[rid] = pool.submit(self._advance, job, probes)

    def tick(self):
        """Run one complete pass, waiting for this pass's transfers."""
        self.run(once=True)

    def run(self, *, once=False):
        """Only one coordinator can publish from an inbox during a restart."""
        import fcntl

        with (self.inbox.root / "dispatch.lock").open("a") as lock:
            while not self.manager._stop.is_set():
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if once or self.manager._stop.wait(1):
                        return
            transfers = {}
            with ThreadPoolExecutor(max_workers=min(16, len(self.manager.targets_cfg))) as pool:
                while not self.manager._stop.is_set():
                    try:
                        self._schedule(pool, transfers)
                    except Exception:
                        if once:
                            raise
                        _LOG.exception("Lab Manager dispatch pass failed")
                    if once:
                        for future in transfers.values():
                            future.result()
                        return
                    self.manager._stop.wait(1)

    def snapshot(self, result, probes, target_id=None):
        devices = {tid: device for tid, (_, device) in probes.items() if target_id in (None, tid)}
        pending = self.queue.pending()
        leases = {job["gpu_uuid"]: job for job in pending if job["target_id"]}
        for job in leases.values():
            if row := devices.get(job["target_id"]):
                row["gpu_uuid"] = row["gpu_uuid"] or job["gpu_uuid"]
                row["lease_owner"] = job["request_id"]
        for row in devices.values():
            if job := leases.get(row["gpu_uuid"]):
                row["lease_owner"] = job["request_id"]
            if row["lease_owner"] and row["state"] == "idle":
                row["state"] = "busy"
        deliveries = []
        for receipt in result["deliveries"]:
            tid, rid = receipt["target_id"], receipt["request_id"]
            if self.metadata(rid):
                job = self.queue.get(rid)
                if not job or job["target_id"] != tid:
                    continue
            deliveries.append(receipt)
            if tid in devices and receipt["state"] == "requested" and devices[tid]["lease_owner"] != rid:
                devices[tid]["queue_depth"] += 1
        visible = []
        for job in pending:
            assigned = job["target_id"]
            affinity = job["payload"]["requirements"].get("target_affinity")
            if target_id is not None and target_id != (assigned or affinity):
                continue
            if not assigned and affinity in devices:
                devices[affinity]["queue_depth"] += 1
            visible.append(dict({k: job[k] for k in _PUBLIC}, target_affinity=affinity))
        seen = {row["request_id"] for row in deliveries}
        for job in visible:
            if job["request_id"] not in seen and (receipt := self.inbox.delivery_receipt(job["request_id"])):
                deliveries.append(dict(receipt, target_id=job["target_id"]))
        return dict(result, deliveries=deliveries, devices=list(devices.values()), pending=visible)
