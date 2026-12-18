"""Verify an existing terminal Lab delivery without resubmitting or releasing it."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import sys
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener

from . import engine_experiment as engine, managed_engine_experiment as managed
from .lab_manager import package_run_id
from .lab_mailbox import canonical, request_id_for
from .store import NotFound, Store


TERMINAL_FAILURES = {"failed", "rejected", "cancelled"}
COLLISION = "Engine experiment wave is already bound to a different Scheduler admission"
UNAVAILABLE = {"status": "unavailable"}


def _digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def _collision(root, request, worker_delivery, state, reason):
    """Prove this particular failure occurred at the pre-build admission check."""
    source_line = f"raise ValueError('{COLLISION}')"
    if (state != "failed" or not reason.startswith("lab command exited 1 without a report: ")
            or (not reason.endswith("ValueError: " + COLLISION)
                and source_line not in [line.strip() for line in reason.split(" | ")])):
        return None
    jobs = root / "jobs"
    binding = engine.validate_request(request)
    key = engine.digest_of([request["factory_id"], request["case_id"], binding["wave"]])
    directory = jobs / "managed" / request["job_id"]
    admission = jobs / ".scheduler" / (key + ".json")
    try:
        actual_request = engine.object_json((directory / "request.json").read_bytes())
        actual_delivery = engine.object_json((directory / "delivery.json").read_bytes())
        prior = engine.object_json(admission.read_bytes())
        if not engine.valid_digest(prior.get("job_id")) or prior["job_id"] == request["job_id"]:
            return None
        prior_directory = jobs / "managed" / prior["job_id"]
        prior_request = engine.object_json((prior_directory / "request.json").read_bytes())
    except FileNotFoundError:
        return None
    if (actual_request != request or actual_delivery != worker_delivery
            or (directory / "build.json").exists() or (directory / "response.json").exists()
            or prior_request.get("schema") != engine.MATRIX_REQUEST_SCHEMA
            or prior_request["factory_id"] != request["factory_id"] or prior_request["case_id"] != request["case_id"]
            or prior.get("wave") != binding["wave"] or engine.validate_request(prior_request) != prior):
        return None
    return {"wave": binding["wave"], "prior_job_id": prior["job_id"], "prior_admission_sha256": _digest(prior),
            "worker_request_sha256": _digest(actual_request), "worker_delivery_sha256": _digest(actual_delivery)}


def verify_terminal(store, root, request, run, manager_run_id, executable, target, team):
    """Bind an authenticated Manager result to retained native Factory and worker custody."""
    if run["state"] not in TERMINAL_FAILURES:
        return UNAVAILABLE
    job = request["job_id"]
    task = "engine-wave-" + job
    expected_factory_run = hashlib.sha256(f"{store.home}\0{task}".encode()).hexdigest()[:24]
    expected_run = {"run_id": manager_run_id, "task_id": task, "idem_key": job, "engine_id": executable,
                    "factory_run_id": expected_factory_run, "target_id": target, "team_id": team,
                    "proposal_id": request["proposal_sha256"], "hypothesis_id": request["case_id"]}
    if any(run.get(key) != value for key, value in expected_run.items()):
        raise ValueError("Manager run differs from the reserved engine job")
    rid, pkg, release = (run.get(key) for key in ("request_id", "package_id", "release_digest"))
    if rid is None:
        return UNAVAILABLE
    if (not re.fullmatch(r"labreq-[a-f0-9]{24}", rid) or not isinstance(pkg, str) or not pkg
            or not engine.valid_digest(release) or run.get("report_sha256") is not None
            or run.get("report_valid") is not None or run.get("outcome") is not None):
        raise ValueError("Manager terminal run has inconsistent delivery or report fields")
    package_artifact = "lab-package:" + pkg
    try:
        sent = store.read(task, rid + ":request")
        terminal = store.read(task, rid + ":terminal")
    except NotFound:
        return UNAVAILABLE
    try:
        issued_report = store.read(task, rid + ":report")
    except NotFound:
        issued_report = None
    if issued_report:
        raise ValueError("Factory already retained a report for this terminal request")
    sealed = engine.object_json(store.artifact_bytes(task, package_artifact))
    package_sha256 = _digest(sealed)
    package_run = package_run_id(sealed)
    delivery, stopped = sent["values"], terminal["values"]
    fail_state = run["state"]
    reason = stopped.get("note")
    terminal_id = stopped.get("message_id")
    expected_request = {"request_id": rid, "idem_key": job, "package_id": pkg, "release_digest": release,
                        "package_sha256": package_sha256}
    if (sent["kind"] != "lab_request" or terminal["kind"] != "lab_delivery_blocker"
            or package_artifact not in sent["source_artifacts"] or package_artifact not in terminal["source_artifacts"]
            or any(delivery.get(key) != value for key, value in expected_request.items())
            or rid != request_id_for(task, pkg, job, run_id=package_run)
            or delivery.get("run_id") != package_run or stopped.get("delivery") != delivery.get("delivery")
            or stopped.get("request_id") != rid or stopped.get("package_id") != pkg
            or stopped.get("state") != fail_state or stopped.get("request_state") != fail_state
            or stopped.get("published") is not True or "report" not in stopped or stopped["report"] is not None
            or not isinstance(terminal_id, str) or not terminal_id or len(terminal_id) > 128
            or not isinstance(reason, str) or not reason.strip() or len(reason) > 1024
            or reason != stopped.get("blocker") or reason != run.get("summary")
            or sealed["package_id"] != pkg or sealed["origin"]["task_id"] != task
            or sealed["release"]["digest"] != release
            or sealed["contract"]["sha256"] != run.get("contract_sha256")
            or sealed["contract"]["document"]["extensions"][managed.EXTENSION] !=
               {"request": request, "executable_sha256": executable}):
        raise ValueError("Manager, sealed Factory delivery and terminal Lab observation disagree")
    worker_delivery = {"request_id": rid, "package_id": pkg, "release_digest": release}
    collision = _collision(root, request, worker_delivery, fail_state, reason)
    return {"status": "verified_terminal_failure", "failure": {
        "job_id": job, "case_id": request["case_id"], "factory_id": request["factory_id"],
        "request_id": rid, "task_id": task, "package_id": pkg, "release_digest": release,
        "manager_run_id": manager_run_id, "terminal_message_id": terminal_id, "state": fail_state,
        "reason": reason, "request_sha256": engine.digest_of(request), "retryable": collision is not None,
        "classification": "scheduler_wave_collision" if collision else "native_terminal_failure",
        "proof": {"factory_package_sha256": package_sha256, "factory_request_sha256": _digest(sent),
                  "factory_terminal_sha256": _digest(terminal), **(collision or {})},
    }}


def lookup(request, manager_path, base):
    parts = urlsplit(base)
    if (parts.scheme != "http" or parts.hostname not in {"127.0.0.1", "::1"}
            or parts.username or parts.password or parts.path not in {"", "/"} or parts.query or parts.fragment):
        raise ValueError("Terminal lookup requires the private loopback Manager endpoint")
    if request["schema"] != engine.MATRIX_REQUEST_SCHEMA:
        raise ValueError("Terminal lookup requires an exact reserved matrix request")
    config = engine.object_json(manager_path.read_bytes())
    if "isolated_lab_url" in config and config["isolated_lab_url"].rstrip("/") != base.rstrip("/"):
        raise ValueError("Terminal lookup URL differs from the enrolled Manager endpoint")
    settings = config["engine_experiment"]
    worker, executable = managed.enrollment(settings, request)
    home = Path(config["factory_home"]).expanduser().resolve(strict=True)
    root = Path(worker["root"]).resolve(strict=True)
    if not home.is_relative_to(root):
        raise ValueError("Factory custody is outside the private experiment root")
    target = settings["target_id"]
    targets = [row for row in config["targets"] if row.get("target_id") == target]
    if len(targets) != 1 or targets[0]["profile"] != managed.PROFILE:
        raise ValueError("Terminal lookup requires the enrolled native experiment target")
    team = targets[0]["team_id"]
    identity = json.dumps([team, request["job_id"]]).encode()
    run_id = "labrun-" + hashlib.sha256(identity).hexdigest()[:24]
    token = Path(config["factory_token_file"]).expanduser().read_text().strip()
    if not token:
        raise ValueError("Manager Factory token is empty")
    query = Request(base.rstrip("/") + "/v1/runs/" + run_id, headers={"Authorization": "Bearer " + token})
    try:
        with build_opener(ProxyHandler({}), managed.NoRedirect()).open(query, timeout=30) as response:
            run = engine.object_json(response.read(128 * 1024))
    except HTTPError as exc:
        if exc.code == 404:
            return UNAVAILABLE
        raise
    with Store.open_readonly(home) as store:
        return verify_terminal(store, root, request, run, run_id, executable, target, team)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manager-config", required=True, type=Path)
    parser.add_argument("--manager-url", required=True)
    args = parser.parse_args()
    try:
        raw = sys.stdin.buffer.read(engine.REQUEST_LIMIT + 1)
        if not 0 < len(raw) <= engine.REQUEST_LIMIT:
            raise ValueError("Invalid matrix request size")
        result = lookup(engine.object_json(raw), args.manager_config, args.manager_url)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(engine.compact_json(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
