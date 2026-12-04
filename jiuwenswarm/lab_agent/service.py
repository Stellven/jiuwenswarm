"""Single-target coordinator. The HTTP connection never owns a running experiment."""

from __future__ import annotations

import contextlib
import math
import fcntl
import os
import resource
import stat
import shutil
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from .assets import canonical_bytes, digest as payload_digest, instant
from .policy import asset_digests
from . import probe_contract
from .evidence import manifest_digest, validate_manifest


def utc():
    return datetime.now(timezone.utc).isoformat()


class Deferred(RuntimeError):
    """The target cannot safely admit or start work right now."""


@contextlib.contextmanager
def host_lock(path):
    """All instances for the physical target share this operator-owned file."""
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


class SparkAgent:
    def __init__(self, journal, cache, evidence, policy, backend, spool, reserve_bytes, scratch_root):
        self.journal, self.cache, self.evidence = journal, cache, evidence
        self.policy, self.backend = policy, backend
        self.spool, self.reserve_bytes = Path(spool), reserve_bytes
        self.scratch = Path(scratch_root)
        self.scratch.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.scratch.is_symlink() or self.scratch.stat().st_mode & 0o022:
            raise ValueError("Scratch root requires a private host-controlled directory")
        self._admission = threading.RLock()
        self.stopping = threading.Event()

    def capabilities(self):
        state = self.journal.readiness()
        host = self.backend.doctor()
        ready = state["ready"] and host["ready"] and self._space(0)
        result = self.policy.capabilities(
            self.backend.catalog(), ready=ready, reason=None if ready else "see journal, SSD and host checks"
        )
        return {
            **result,
            "journal": state,
            "host": host,
            "spool_free_bytes": shutil.disk_usage(self.spool).free,
            "supervisor": {
                "scope": "Linux Agent process since startup",
                "peak_rss_bytes": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024,
                "cpu_s": time.process_time(),
                "idle_target_bytes": 128 << 20,
                "active_target_bytes": 256 << 20,
            },
        }

    def _space(self, required):
        return shutil.disk_usage(self.spool).free >= required + self.reserve_bytes

    def confirm_unstarted(self, request_id, attempt_id, package_sha256):
        """Check live ownership and readiness under the same gate as native admission and claim."""
        with self._admission:
            if not self.journal.idle_for_unstarted(request_id, attempt_id, package_sha256):
                return False
            deadline = time.monotonic() + min(10, self.policy.config["limits"]["staging_s"])
            return (
                not self.stopping.is_set()
                and not any(self.scratch.iterdir())
                and not os.path.lexists(self.spool / attempt_id)
                and attempt_id not in self.cache.pin_owners()
                and self._space(0)
                and self.backend.doctor(deadline=deadline)["ready"]
                and not self.backend.ownership_inventory(deadline=deadline)
            )

    def submit(self, request):
        with self._admission:
            # A retransmission is an identity lookup, even after a grant expires.
            attempt = request.get("attempt_id")
            if not isinstance(attempt, str) or not attempt:
                raise ValueError("Missing attempt ID")
            try:
                previous = self.journal.get(attempt)
            except KeyError:
                previous = None
            if previous:
                if previous["payload_sha256"] != payload_digest(request):
                    raise ValueError("Conflicting attempt payload")
                return previous
            if self.stopping.is_set():
                raise Deferred("Agent is stopping")
            # Untrusted requests cannot set longer deadlines than local admission policy.
            admission_end = time.monotonic() + min(10, self.policy.config["limits"]["staging_s"])
            with self.cache.deadline(admission_end):
                self.policy.validate(request, self.backend.catalog(deadline=admission_end))
                if not self.backend.doctor(deadline=admission_end)["ready"]:
                    raise Deferred("Host preflight unavailable. Inspect capabilities.")
                if self.journal.readiness()["state"] == "quarantined":
                    raise Deferred("Target is quarantined")
                if not self._space(request["budgets"]["evidence_bytes"]):
                    raise Deferred("Insufficient evidence spool space")
                # Pin first, so no accepted package can reference an evicted asset.
                self.cache.pin(attempt, asset_digests(request))
            try:
                return self.journal.submit(request, retry_of=self.policy.retry_of(request))
            except Exception:
                self.cache.release(attempt)
                raise

    def reconcile(self):
        """Called before serving, with exclusive host ownership already established."""
        for owner in self.cache.pin_owners():
            try:
                self.journal.get(owner)
            except KeyError:
                self.journal.quarantine(
                    "Asset pins without matching journal identity; inspect persistent storage"
                )
                return
        job = self.journal.active()
        if job:
            try:
                self._finish(job, recovered=True)
            except (OSError, ValueError, RuntimeError, KeyError) as exc:
                self.journal.quarantine(f"Interrupted attempt cannot be reconciled: {type(exc).__name__}")
                return
        # Even a restored or empty journal must not supersede leftover host objects.
        try:
            self.verify_spool_inventory()
            objects = self.backend.ownership_inventory()
        except (OSError, RuntimeError, ValueError, KeyError):
            self.journal.quarantine("Unable to reconcile retained evidence or runtime inventory at startup")
        else:
            if objects or any(self.scratch.iterdir()):
                self.journal.quarantine("Unreconciled Docker objects. Inspect ownership before target reuse.")

    def verify_spool_inventory(self):
        """Compare both directions, including evidence left behind by a stale journal restore."""
        retained = self.journal.retained_manifests()
        for attempt, expected in retained.items():
            if manifest_digest(self.evidence.manifest(attempt)) != expected:
                raise ValueError("Sealed manifest differs from persistent journal")
        for entry in self.spool.iterdir():
            if entry.is_symlink() or not entry.is_dir():
                raise ValueError("Unreconciled file in retained spool")
            owner = entry.name.removeprefix(".retiring-")
            job = self.journal.get(owner)
            if entry.name != owner:
                if job["transfer_state"] != "retiring":
                    raise ValueError("Unexpected retirement directory")
            elif owner not in retained and job["transfer_state"] not in ("retiring", "loss_reported"):
                raise ValueError("Spool directory has no matching retained attempt")

    def once(self):
        # submit and worker transition share one process-local gate. Execution runs unlocked.
        with self._admission:
            if self.stopping.is_set() or not self._space(0):
                return False
            job = self.journal.next_job()
        if job is None:
            return False
        self._finish(job, recovered=False)
        return True

    def _finish(self, job, recovered):
        attempt = job["attempt_id"]
        request = job["request"]
        evidence = self.evidence
        scratch_name = f"g{job['generation']}-{attempt}"
        journal = self.journal
        directory = evidence.directory(attempt)
        # Replay the disk -> SQLite commit after a crash. Never rerun a sealed attempt.
        if recovered:
            try:
                frozen = evidence.pending_report(attempt)
            except FileNotFoundError:
                if (directory / "manifest.json").exists():
                    raise ValueError("Sealed manifest is missing its frozen report")
            else:
                if (
                    job["stage"] != "finalizing"
                    or frozen.get("generation") != job["generation"]
                    or frozen.get("attempt_id") != attempt
                    or frozen.get("request_id") != request["request_id"]
                    or frozen.get("request_sha256") != job["payload_sha256"]
                ):
                    raise ValueError("Frozen evidence does not match the finalizing generation")
                # seal verifies an existing manifest or completes an interrupted publication.
                manifest = evidence.seal(attempt, frozen, max_bytes=request["budgets"]["evidence_bytes"])
                self._record_seal(frozen, manifest)
                return

        def cancelled():
            return self.stopping.is_set() or journal.get(attempt)["cancel_requested"]

        def phase(name):
            journal.advance(attempt, name)

        verified_inputs = {}
        result = {"execution_outcome": "interrupted", "observations": [], "checks": []}
        try:
            if not recovered:
                if cancelled():
                    result["execution_outcome"] = "cancelled"
                else:
                    admitted = journal.admitted_at(attempt)
                    age = max(0.0, time.time() - admitted)
                    budget = request["budgets"]
                    remaining = budget["total_s"] - age - budget["cleanup_s"]
                    if age > budget["queue_s"] or remaining <= 0:
                        raise TimeoutError("Queue or total budget exhausted before execution")
                    deadline = time.monotonic() + remaining
                    phase("staging")
                    stage_start = time.monotonic()
                    stage_end = min(deadline, stage_start + budget["staging_s"])
                    with self.cache.deadline(stage_end):
                        self.policy.validate(request, self.backend.catalog(deadline=stage_end))
                        if not self._space(request["budgets"]["evidence_bytes"]):
                            raise Deferred("Insufficient evidence space before start")
                        assets = {d: self.cache.path(d) for d in asset_digests(request)}
                        verified_inputs = {d: self.cache.verification(d) for d in assets}
                    scratch = self.scratch / scratch_name
                    journal.intent(attempt, "scratch", scratch_name)
                    scratch.mkdir(mode=0o700)
                    identity = scratch.stat(follow_symlinks=False)
                    journal.obtained(attempt, "scratch", scratch_name, f"{identity.st_dev}:{identity.st_ino}")
                    stage_elapsed = time.monotonic() - stage_start
                    journal.event(
                        attempt,
                        "inputs_verified",
                        {"manifest_digests": sorted(assets), "elapsed_s": stage_elapsed},
                    )
                    if stage_elapsed > budget["staging_s"] or time.monotonic() >= deadline:
                        raise TimeoutError("Staging exceeded its time budget")
                    result = self.backend.execute(
                        request,
                        assets,
                        directory,
                        generation=job["generation"],
                        cancelled=cancelled,
                        phase=phase,
                        deadline=deadline,
                        scratch_dir=scratch,
                        observation=lambda row: journal.event(attempt, "observation", row),
                        intent=lambda k, n: journal.intent(attempt, k, n),
                        obtained=lambda k, n, i: journal.obtained(attempt, k, n, i),
                        start_intent=lambda k, n: journal.start_intent(attempt, k, n),
                        started=lambda k, n: journal.started(attempt, k, n),
                    )
        except Exception as exc:
            result = {
                "execution_outcome": "cancelled"
                if cancelled()
                else "timed_out"
                if isinstance(exc, TimeoutError)
                else "failed",
                "reason": str(exc)[:1024],
                "observations": [],
                "checks": [],
            }
        finally:
            try:
                if job["stage"] != "finalizing":
                    phase("cleanup")
                resources = journal.resources(attempt)
                docker_rows = [r for r in resources if r["kind"] != "scratch"]
                cleanup = self.backend.cleanup(
                    request, docker_rows, directory,
                    obtained=lambda kind, name, oid: journal.obtained(attempt, kind, name, oid),
                )
                if cleanup["cleanup_status"] == "clean" and cleanup["machine_readiness"] == "ready":
                    for row in docker_rows:
                        journal.cleaned(attempt, row["kind"], row["name"])
                    for row in resources:
                        if row["kind"] != "scratch":
                            continue
                        if row["name"] != scratch_name or not row["object_id"]:
                            raise ValueError("Uncertain scratch directory ownership")
                        path = self.scratch / scratch_name
                        try:
                            identity = path.stat(follow_symlinks=False)
                        except FileNotFoundError:
                            pass  # Crash after removal and before acknowledgement is recoverable.
                        else:
                            if (
                                not stat.S_ISDIR(identity.st_mode)
                                or row["object_id"] != f"{identity.st_dev}:{identity.st_ino}"
                            ):
                                raise ValueError("Scratch directory identity changed")
                            shutil.rmtree(path)
                        journal.cleaned(attempt, "scratch", scratch_name)
                    if not self._space(0):
                        raise Deferred("SSD headroom below operator floor after cleanup")
            except Exception as exc:
                cleanup = {
                    "cleanup_status": "uncertain",
                    "machine_readiness": "quarantined",
                    "reason": str(exc)[:1024],
                }
        frozen = journal.begin_finalization(attempt)
        if frozen["cancel_requested"] and result["execution_outcome"] in ("completed", "partial"):
            result["execution_outcome"] = "cancelled"
        result["verified_inputs"] = verified_inputs
        if self.policy.config["docker"].get("mode") == probe_contract.MODE:
            cleanup["journaled_resources"] = journal.resources(attempt)
        report = build_report(request, job["generation"], result, cleanup, directory)
        manifest = evidence.seal(attempt, report, max_bytes=request["budgets"]["evidence_bytes"])
        self._record_seal(report, manifest)

    def _record_seal(self, report, manifest):
        ready = report["machine_readiness"] == "ready" and report["cleanup_status"] == "clean"
        attempt = report["attempt_id"]
        if ready:
            self.cache.release(attempt)
        self.journal.seal(
            attempt,
            manifest_digest(manifest),
            report["execution_outcome"],
            report["cleanup_status"],
            ready,
            validity=report["report_validity"],
        )


def build_report(request, generation, result, cleanup, directory):
    """Verify coverage independently of the subprocess exit code."""
    problems, missing = [], []
    lookup = {}
    for collection, key in [("observations", "metric"), ("checks", "check")]:
        for row in result.get(collection, []):
            identity = (row.get("arm"), row.get("case"), key, row.get(key))
            if identity in lookup:
                problems.append(f"Duplicate row {identity}")
            lookup[identity] = row
            if (
                row.get("attempt_id") != request["attempt_id"]
                or row.get("request_id") != request["request_id"]
            ):
                problems.append(f"Wrong row identity {identity}")
    expected = set()
    failed = False
    case_errors = result.get("case_errors", {})
    for case in request["cases"]:
        case_error = case_errors.get(case["arm"], {}).get(case["id"])
        common_reason = case_error or result.get("reason")
        if common_reason and len(canonical_bytes(common_reason)) > 1024:
            # Preserve the full diagnostic once. JSON escaping can otherwise
            # repeat several KiB for every missing result in a large plan.
            common_reason = "See case_errors in the native report." if case_error else "See reason in the native report."
        for group, key in [("metrics", "metric"), ("checks", "check")]:
            for name in case[group]:
                identity = (case["arm"], case["id"], key, name)
                expected.add(identity)
                row = lookup.get(identity)
                if not row or row.get("status") == "unavailable":
                    reason = (
                        (row or {}).get("reason")
                        or common_reason
                        or (f"No scored result. Execution outcome: {result['execution_outcome']}.")
                    )
                    missing.append(
                        {
                            "arm": case["arm"],
                            "case": case["id"],
                            "kind": key,
                            "name": name,
                            "required": case["required"],
                            "status": "unavailable",
                            "value": None,
                            "source": case["adapter"],
                            "reason": reason,
                        }
                    )
                elif key == "check":
                    failed |= row["status"] == "fail"
                    if row["status"] not in ("pass", "fail"):
                        problems.append(f"Unknown check status {identity}")
                elif row.get("status") != "available" or row.get("value") is None:
                    problems.append(f"Invalid observation {identity}")
        for name in case["artifacts"]:
            artifact = directory / case["arm"] / case["id"] / name
            if not artifact.is_file() or artifact.is_symlink():
                missing.append(
                    {
                        "arm": case["arm"],
                        "case": case["id"],
                        "kind": "artifact",
                        "reason": common_reason if case_error else "Requested regular artifact absent at finalization",
                        "name": name,
                        "required": case["required"],
                    }
                )
    if lookup.keys() - expected:
        problems.append("Unexpected observation/check rows")
    outcome = result["execution_outcome"]
    required_case_error = any(
        case["required"] and case["id"] in case_errors.get(case["arm"], {}) for case in request["cases"]
    )
    if outcome == "completed" and (required_case_error or any(x["required"] for x in missing)):
        outcome = "partial"
    requested_checks = any(case["checks"] for case in request["cases"])
    check_outcome = (
        "failed"
        if failed
        else "incomplete"
        if any(item["kind"] == "check" for item in missing)
        else "passed"
        if requested_checks
        else "not_requested"
    )
    return {
        "schema": "spark-agent.report/1",
        "request_id": request["request_id"],
        "attempt_id": request["attempt_id"],
        "target": request["target"],
        "generation": generation,
        "request_sha256": payload_digest(request),
        "contract_sha256": request["contract_sha256"],
        "package_sha256": request["package_sha256"],
        "policy_id": request["policy_id"],
        "execution_outcome": outcome,
        "report_validity": "invalid" if problems else "valid",
        "acceptance": "pending_manager",
        "check_outcome": check_outcome,
        "policy_sha256": request["policy_sha256"],
        "arms": request["arms"],
        "budgets": request["budgets"],
        "verified_inputs": result.get("verified_inputs", {}),
        "cleanup_status": cleanup["cleanup_status"],
        "machine_readiness": cleanup["machine_readiness"],
        "cleanup": cleanup,
        "checks": result.get("checks", []),
        "observations": result.get("observations", []),
        "runtime": result.get("runtime", {}),
        "missing": missing,
        **({"case_errors": case_errors} if case_errors else {}),
        "problems": problems,
        "reason": result.get("reason"),
        "finalizing_utc": utc(),
    }


def verify_received_report(request, report, manifest, objects=None):
    """Fixture receiver verifies identity and all declared coverage before recording a receipt."""
    if (
        report.get("schema") != "spark-agent.report/1"
        or report.get("report_validity") != "valid"
        or report.get("problems")
        or report.get("acceptance") != "pending_manager"
    ):
        raise ValueError("Invalid report envelope or validation outcome")
    if (
        report.get("execution_outcome")
        not in {"completed", "partial", "failed", "interrupted", "cancelled", "timeout", "timed_out"}
        or report.get("cleanup_status") not in {"clean", "uncertain", "failed"}
        or report.get("machine_readiness") not in {"ready", "quarantined"}
        or (report["machine_readiness"] == "ready" and report["cleanup_status"] != "clean")
        or type(report.get("generation")) is not int
        or report["generation"] < 1
    ):
        raise ValueError("Invalid execution, cleanup or ownership state")
    for field in (
        "attempt_id",
        "request_id",
        "target",
        "policy_id",
        "package_sha256",
        "contract_sha256",
        "arms",
        "budgets",
        "policy_sha256",
    ):
        if report[field] != request[field]:
            raise ValueError(f"Mismatched report {field}")
    if report["request_sha256"] != payload_digest(request):
        raise ValueError("Report is for another request")
    files = validate_manifest(manifest, request["attempt_id"])
    expected, missing, actual, recorded_rows = set(), set(), {}, {}
    required = {(c["arm"], c["id"]): c["required"] for c in request["cases"]}
    case_errors = report.get("case_errors", {})
    if not isinstance(case_errors, dict):
        raise ValueError("Invalid case errors")
    for arm, errors in case_errors.items():
        if not isinstance(errors, dict) or not errors:
            raise ValueError("Invalid case errors")
        for case_id, reason in errors.items():
            if (arm, case_id) not in required or not isinstance(reason, str) or not reason.strip():
                raise ValueError("Unbound case error or missing reason")
    for c in request["cases"]:
        for field, kind in [("metrics", "metric"), ("checks", "check"), ("artifacts", "artifact")]:
            expected.update((c["arm"], c["id"], kind, name) for name in c[field])
    for item in report["missing"]:
        key = (item["arm"], item["case"], item["kind"], item["name"])
        if key in missing or key not in expected or item.get("required") is not required[key[:2]]:
            raise ValueError("Unexpected, duplicate or misclassified missing result")
        missing.add(key)
    for collection, kind in [("observations", "metric"), ("checks", "check")]:
        for row in report[collection]:
            key = (row["arm"], row["case"], kind, row[kind])
            if (
                key in recorded_rows
                or key not in expected
                or any(row[f] != request[f] for f in ("attempt_id", "request_id"))
            ):
                raise ValueError("Duplicate, unbound or unbacked observation")
            recorded_rows[key] = row
            if row["status"] == "unavailable":
                if key not in missing or not row.get("reason") or row.get("value") is not None:
                    raise ValueError("Invalid missing observation")
                continue
            if (
                row.get("raw_artifact") not in files
                or type(row.get("sample_count")) is not int
                or row["sample_count"] < 1
                or any(
                    not row.get(k)
                    for k in (
                        "phase",
                        "scope",
                        "source",
                        "definition_version",
                        "aggregation",
                        "comparability",
                    )
                )
                or (kind == "metric" and not row.get("unit"))
            ):
                raise ValueError("Missing measurement provenance")
            window = row["sampling_window"]
            if instant(window["finished_utc"]) < instant(window["started_utc"]):
                raise ValueError("Reversed measurement window")
            if kind == "metric" and (
                row["status"] != "available"
                or type(row["value"]) not in (float, int)
                or not math.isfinite(row["value"])
            ):
                raise ValueError("Invalid metric row")
            if kind == "check" and row["status"] not in ("pass", "fail"):
                raise ValueError("Invalid check verdict")
            actual[key] = row
    present = set(actual)
    for arm, case, kind, name in expected:
        if kind == "artifact" and f"{arm}/{case}/{name}" in files:
            present.add((arm, case, kind, name))
    if present & missing or present | missing != expected:
        raise ValueError("Incomplete or unexpected case coverage")
    for c in request["cases"]:
        key = (c["arm"], c["id"])
        errored = c["id"] in case_errors.get(c["arm"], {})
        if errored and any(row_key[:2] == key for row_key in actual):
            raise ValueError("Case with an execution or scoring error has scored results")
        case_missing = errored or any(row_key[:2] == key for row_key in missing)
        if case_missing and c["required"] and report["execution_outcome"] == "completed":
            raise ValueError("Completed report missing required work")
    check_verdicts = [row["status"] for key, row in actual.items() if key[2] == "check"]
    expected_verdict = (
        "failed"
        if "fail" in check_verdicts
        else "incomplete"
        if any(k[2] == "check" for k in missing)
        else "passed"
        if check_verdicts
        else "not_requested"
    )
    if report.get("check_outcome") != expected_verdict:
        raise ValueError("Check outcome differs from observed coverage")
    if objects is not None:
        # Hash-verified objects are already in the receiver filesystem. Rebuild only
        # the directory entries for native scoring; even a large trace stays on disk.
        import tempfile
        from .adapters import score_case

        if (
            request["cases"][0]["adapter"] == probe_contract.ADAPTER
            and report["execution_outcome"] == "completed"
            and report["machine_readiness"] == "ready"
        ):
            probe_contract.verify_clean_completion(request, report, files, objects)

        with tempfile.TemporaryDirectory(dir=objects.parent) as tmp:
            # Private temporary links point only to hash-verified immutable objects.
            # They cannot change object link counts if a receiver dies during scoring.
            root = Path(tmp)
            for name, ref in files.items():
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.symlink_to(objects / ref["sha256"])
            for c in request["cases"]:
                recorded = [r for k, r in actual.items() if k[:2] == (c["arm"], c["id"])]
                if recorded:
                    window = recorded[0]["sampling_window"]
                    started, finished = window["started_utc"], window["finished_utc"]
                elif (
                    c["artifacts"] and not c["metrics"] and not c["checks"]
                    and report["execution_outcome"] in ("completed", "partial")
                    and c["id"] not in case_errors.get(c["arm"], {})
                    and not any(key[:2] == (c["arm"], c["id"]) for key in missing)
                ):
                    # The adapter validates the saved bytes even when the request
                    # selected no rows. No observation needs a sampling window.
                    started = finished = None
                else:
                    continue
                scorer = probe_contract.score_probe if c["adapter"] == probe_contract.ADAPTER else score_case
                try:
                    observations, checks = scorer(request, c, root, started, finished)
                except (LookupError, TypeError, ValueError, AttributeError, OverflowError, RecursionError) as exc:
                    raise ValueError(f"Unscorable stored evidence for {c['arm']}/{c['id']}") from exc
                for row in observations + checks:
                    field = "metric" if "metric" in row else "check"
                    if recorded_rows.get((c["arm"], c["id"], field, row[field])) != row:
                        raise ValueError("Returned summary disagrees with native evidence")
    return True
