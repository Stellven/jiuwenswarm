"""Installed worker for the outbound Bluezone poller (M2-RELEASE-IF-001 r1)."""

from dataclasses import dataclass, field
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
from time import monotonic, sleep, time
from urllib.parse import urlsplit

from deploy.factory.m2_release_poller import (
    RECEIPT_SCHEMA, REF, REPOSITORY, TERMINAL_STATUSES, observe_ref, read_receipt,
)
from jiuwenswarm.factory.contract import atomic_json
from jiuwenswarm.factory.release_gate.contract import RELEASE_LOOPBACK_ORIGIN, SHA, GateError, campaign_id, matches
from jiuwenswarm.factory.release_gate.deployment import deployment_pin

from .browser import REASONS as COCKPIT_REASONS, configure_live_routes, run_journey

CONFIG = Path("/opt/ai4r/m2-release-check/config")
READINESS_SECONDS = 900
EXECUTION_SECONDS = 30_600
EVIDENCE_SECONDS = 900
RETRY_SECONDS = 8
PENDING = 2
REASONS = COCKPIT_REASONS | {
    "browser_or_cockpit_unavailable", "browser_poll_timeout", "deployment_changed_during_run",
    "flat", "improved", "m2_head_unavailable", "rsi_rejected", "settled_evidence_unverified",
    "stopped_before_submission", "superseded_before_submission", "workload_pin_mismatch",
}
EVIDENCE_FIELDS = (
    "wave_id", "iteration", "counts", "coverage", "pipeline", "paired_evidence", "artifacts", "engine_revision", "stock_sha256",
    "baseline_decode_tok_s", "candidate_decode_tok_s", "candidate_id", "accounting",
    "rsi_handoff_sha256", "rsi",
)


def trusted_file(path, *, secret=False):
    for parent in path.parents:
        info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise ValueError("untrusted install directory")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0
                or info.st_mode & (0o037 if secret else 0o022)):
            raise ValueError("untrusted install file")
        data = stream.read(4097)
    if len(data) > 4096:
        raise ValueError("oversized install file")
    return data


def exact_origin(origin):
    if origin == RELEASE_LOOPBACK_ORIGIN:
        return origin
    url = urlsplit(origin)
    if (url.scheme != "https" or not re.fullmatch(r"[a-z0-9.-]+", url.hostname or "")
            or url.port in {0, 443, 5175}):
        raise ValueError("invalid Cockpit origin")
    canonical = f"https://{url.hostname}" + (f":{url.port}" if url.port else "")
    if origin != canonical:
        raise ValueError("invalid Cockpit origin")
    return origin


@dataclass(frozen=True)
class Install:
    origin: str
    pin: dict
    token: str = field(repr=False)


def load_install():
    try:
        config = json.loads(trusted_file(CONFIG / "cockpit.json"))
        origin = exact_origin(config["origin"])
        pin = deployment_pin(config["identity"])
        credential = json.loads(trusted_file(CONFIG / "cockpit-credential.json", secret=True))
        token = credential["token"]
        if credential["origin"] != origin or not matches(re.compile(r"[A-Za-z0-9._~-]{32,256}"), token):
            raise ValueError("invalid Cockpit credential")
        return Install(origin, pin, token)
    except (AttributeError, OSError, ValueError, TypeError, KeyError):
        raise GateError("pending", "release_cockpit_unconfigured") from None


class Attempt:
    def __init__(self, env, cwd):
        sha = env["M2_RELEASE_SHA"]
        attempt_id = env["M2_RELEASE_CAMPAIGN_ID"]
        receipt = Path(env["M2_RELEASE_RECEIPT"])
        home = Path(env["HOME"])
        info = cwd.stat()
        if (
            env["M2_RELEASE_REPOSITORY"] != REPOSITORY or env["M2_RELEASE_REF"] != REF
            or not matches(SHA, sha) or sha == "0" * 40
            or not re.fullmatch(r"[0-9a-f]{32}", attempt_id)
            or not home.is_absolute() or cwd != home.resolve() / "campaigns" / attempt_id
            or receipt != cwd / "receipt.json" or info.st_uid != os.geteuid() or info.st_mode & 0o077
        ):
            raise ValueError("invalid poller invocation")
        self.identity = dict(repository=REPOSITORY, ref=REF, sha=sha, campaign_id=attempt_id)
        self.sha = sha
        self.cockpit_id = campaign_id(sha)
        self.root = cwd
        self.receipt = receipt
        self.state_path = cwd / "browser-attempt.json"
        self.state = None

    def restore(self):
        try:
            state = json.loads(self.state_path.read_bytes())
        except FileNotFoundError:
            return
        if state["identity"] != self.identity or state["pin"]["executor_sha"] != self.sha:
            raise ValueError("browser attempt does not match poller identity")
        exact_origin(state["origin"])
        deployment_pin(state["pin"])
        for key in ("started", "settled"):
            if key in state and (type(state[key]) is not int or state[key] <= 0):
                raise ValueError("invalid browser attempt timestamp")
        if "started" not in state:
            raise ValueError("missing browser attempt timestamp")
        self.state = state

    def bind(self, install, *, busy=False):
        if self.state is None or (self.state.get("busy") and not busy):
            state = dict(identity=self.identity, origin=install.origin, pin=install.pin, started=int(time()))
            if busy:
                state["busy"] = True
            atomic_json(self.state_path, state)
            self.state = state

    def clear_busy(self):
        if self.state and self.state.get("busy"):
            self.state_path.unlink()
            directory = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
            self.state = None

    def authorize_post(self, install, before_post):
        if self.state is not None or self.stop_requested():
            raise GateError("pending", "submission_not_authorized")
        before_post()
        self.bind(install)

    def settled(self, install):
        self.bind(install)
        if "settled" not in self.state:
            state = dict(self.state, settled=int(time()))
            atomic_json(self.state_path, state)
            self.state = state

    def running(self, install):
        self.bind(install)
        if "settled" in self.state:
            state = self.state.copy()
            del state["settled"]
            atomic_json(self.state_path, state)
            self.state = state

    def stop_requested(self):
        return (self.root / "stop.request").is_file()

    def publish(self, status, reason, result=None):
        receipt = dict(self.identity, schema=RECEIPT_SCHEMA, status=status, reason=reason)
        if self.state is not None:
            receipt.update(cockpit_campaign_id=self.cockpit_id, deployment=self.state["pin"])
        if result and "identity" in result:
            receipt.update({key: result[key] for key in EVIDENCE_FIELDS if key in result})
            receipt["workload"] = result["identity"]
        atomic_json(self.receipt, receipt)
        return 0 if status == "passed" else 1


def check_head(sha, observe):
    try:
        head = observe()
    except (OSError, ValueError, subprocess.SubprocessError):
        raise GateError("pending", "m2_head_unavailable") from None
    if head != sha:
        raise GateError("cancelled", "superseded_before_submission")


def play(attempt, install, before_post):
    from playwright.sync_api import sync_playwright

    armed = False

    def arm():
        nonlocal armed
        armed = True

    def authorize_post():
        if not armed:
            raise GateError("pending", "submission_not_authorized")
        attempt.authorize_post(install, before_post)

    with sync_playwright() as runtime, runtime.chromium.launch(chromium_sandbox=True) as browser:
        context = browser.new_context(viewport={"width": 1440, "height": 900}, service_workers="block")
        configure_live_routes(context, install.origin, attempt.sha, install.token,
                              authorize_post=authorize_post,
                              allow_stop=lambda: attempt.state is not None and not attempt.state.get("busy")
                              and attempt.stop_requested())
        return run_journey(
            context.new_page(), install.origin, attempt.sha, install.pin, before_submit=arm,
            may_submit=lambda: attempt.state is None, on_running=lambda _: attempt.running(install),
            on_settled=lambda: attempt.settled(install), stop_requested=attempt.stop_requested,
            on_busy=lambda: attempt.bind(install, busy=True), on_idle=attempt.clear_busy, timeout=60,
        )


def run_attempt(attempt, *, observe=observe_ref, load=load_install, journey=play):
    from playwright.sync_api import Error

    if attempt.receipt.exists() or attempt.receipt.is_symlink():
        receipt, _ = read_receipt(attempt.receipt, attempt.identity)
        return (0 if receipt[0] == "passed" else 1) if receipt else PENDING
    attempt.restore()
    ready_by = monotonic() + READINESS_SECONDS
    reason = "release_cockpit_unconfigured"
    reported = None

    while True:
        result = None
        status = None
        try:
            if attempt.state is None:
                check_head(attempt.sha, observe)
                if attempt.stop_requested():
                    return attempt.publish("cancelled", "stopped_before_submission")
            install = load()
            if attempt.state is not None:
                if install.origin != attempt.state["origin"]:
                    raise GateError("pending", "release_cockpit_unconfigured")
                install = Install(install.origin, attempt.state["pin"], install.token)
            if install.pin["executor_sha"] != attempt.sha:
                raise GateError("pending", "deployment_sha_mismatch")

            def before_post():
                check_head(attempt.sha, observe)
                if monotonic() >= ready_by:
                    raise GateError("pending", "browser_poll_timeout")

            result = journey(attempt, install, before_post)
            reason = result["reason"]
            status = result["state"]
        except GateError as exc:
            reason = exc.reason
            if attempt.state is None and reason == "superseded_before_submission":
                return attempt.publish("cancelled", reason)
        except (Error, AssertionError, AttributeError, OSError, KeyError, ValueError, TypeError):
            # Browser errors may contain URLs, request headers, or page content.
            reason = "browser_or_cockpit_unavailable"

        if attempt.state and "settled" in attempt.state and status in TERMINAL_STATUSES:
            return attempt.publish(status, reason if reason in REASONS else "invalid_release_evidence", result)
        if attempt.state is None and status == "cancelled" and reason == "stopped_before_submission":
            return attempt.publish(status, reason)
        if reason not in REASONS:
            reason = "browser_or_cockpit_unavailable"
        if reason != reported:
            atomic_json(attempt.root / "progress.json", dict(attempt.identity, state="pending", reason=reason))
            reported = reason

        if attempt.state is None:
            if monotonic() >= ready_by:
                return attempt.publish("missing_evidence", reason)
        elif "settled" in attempt.state:
            if time() >= attempt.state["settled"] + EVIDENCE_SECONDS:
                reason = "rsi_decision_missing" if reason == "rsi_decision_missing" else "settled_evidence_unverified"
                return attempt.publish("missing_evidence", reason, result)
        elif time() >= attempt.state["started"] + EXECUTION_SECONDS:
            # The poller retains dispatch custody. A resume can still read Cockpit state.
            return PENDING
        sleep(RETRY_SECONDS)


def main():
    if len(sys.argv) != 1:
        return PENDING
    try:
        attempt = Attempt(os.environ, Path.cwd())
        with (attempt.root / "browser.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with tempfile.TemporaryDirectory(dir=attempt.root, prefix="browser-") as scratch:
                os.environ["TMPDIR"] = scratch
                return run_attempt(attempt)
    except (OSError, ValueError, KeyError, TypeError, ImportError, KeyboardInterrupt):
        # A malformed local state or interrupted worker cannot release dispatch custody.
        print("Bluezone browser adapter pending; inspect the private attempt state", file=sys.stderr)
        return PENDING
