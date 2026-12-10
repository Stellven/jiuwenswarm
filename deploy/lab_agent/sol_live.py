"""Run one real SOL Lab qualification against an operator-started remote Agent.

Uses existing production classes and credentials by file reference. It starts
an isolated Manager, submits over HTTP, verifies returned artifact hashes and
the SOL input digest, then verifies the Discord message by its returned ID.
No model, evaluator, mailbox, or Agent is installed/started by this utility.
"""
from __future__ import annotations

import argparse
import hashlib
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import threading
import time
import urllib.parse
import urllib.request

from deploy.lab_agent.lab_loop_manager import NSparkLabManager, make_handler
from deploy.lab_agent.sol_execbench import normalize_request
from jiuwenswarm.factory.lab_discord import USER_AGENT, stored_report, validate_webhook_url
from jiuwenswarm.factory.lab_http import read_token
from jiuwenswarm.factory.store import Store


def write(path, value):
    path.write_text(json.dumps(value, indent=2, allow_nan=False) + "\n", encoding="utf-8")


def http_json(url, body=None, token=None):
    headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
    if token:
        headers["Authorization"] = "Bearer " + token
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    with urllib.request.urlopen(urllib.request.Request(url, data=data, headers=headers), timeout=30) as response:
        return json.loads(response.read())


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, required=True, help="New isolated output directory")
    parser.add_argument("--source-config", type=Path, required=True, help="Existing Manager config; only token references are reused")
    parser.add_argument("--source-target", required=True)
    parser.add_argument("--target", required=True, help="Dedicated qualification Agent name")
    parser.add_argument("--profile", default="spark-gb10")
    parser.add_argument("--mailbox-url", required=True, help="Isolated authenticated remote mailbox")
    parser.add_argument("--request", type=Path, required=True, help="Real inference request with inline sol_execbench")
    parser.add_argument("--webhook-file", type=Path, required=True, help="Private Discord URL file, never copied to artifacts")
    parser.add_argument("--timeout", type=int, default=900)
    parser.add_argument("--resume", action="store_true", help="Reverify the existing run without submitting or sending again")
    args = parser.parse_args(argv)
    if args.timeout < 30 or args.timeout > 3600:
        parser.error("timeout must be 30..3600 seconds")
    os.umask(0o077)
    directory = args.directory.expanduser().resolve()
    if args.resume and not (directory / "run.json").is_file():
        parser.error("resume requires an existing run.json")
    directory.mkdir(parents=True, exist_ok=args.resume)
    original = json.loads(args.source_config.expanduser().read_text())
    source = next(t for t in original["targets"] if t["target_id"] == args.source_target)
    request = json.loads(args.request.read_text())
    expected = normalize_request(request["sol_execbench"])
    request.update(sol_execbench=expected, wait=False, target_profile=args.profile,
                   target_affinity=args.target, auto_request_diagnosis=False)
    request.setdefault("idem_key", directory.name)
    config = {
        "factory_home": str(directory / "factory"),
        "factory_token_file": original["factory_token_file"],
        "rsi_token_file": original["rsi_token_file"],
        "discord": {"webhook_url_file": str(args.webhook_file.expanduser().resolve()),
                    "attach_markdown": True, "notify_on": "all"},
        "targets": [{"target_id": args.target, "team_id": source.get("team_id", "team-b"),
                     "profile": args.profile, "enabled": True, "mailbox_url": args.mailbox_url,
                     **{k: source[k] for k in ("factory_token_file", "lab_token_file", "rsi_token_file") if k in source}}],
    }
    if args.resume:
        previous_request = json.loads((directory / "submitted-request.json").read_text())
        if previous_request != request:
            parser.error("resume inputs must exactly match the original request")
    else:
        write(directory / "config.json", config)
        write(directory / "submitted-request.json", request)
    gateway = NSparkLabManager(directory / "config.json")
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(gateway))
    base = f"http://127.0.0.1:{server.server_port}"
    token = read_token(path=config["factory_token_file"])
    evidence = {"schema": "factory.sol-live-qualification/1", "mailbox": args.mailbox_url,
                "target": args.target, "expected_bundle_sha256": expected["bundle_sha256"]}
    run = json.loads((directory / "run.json").read_text()) if args.resume else None
    serving = False
    try:
        gateway.start()
        threading.Thread(target=server.serve_forever, daemon=True).start()
        serving = True
        if not args.resume:
            run = http_json(base + "/v1/experiments", request, token)
        evidence["run_id"] = run["run_id"]
        print(json.dumps({"stage": "submitted", "run_id": run["run_id"]}), flush=True)
        deadline, previous = time.monotonic() + args.timeout, None
        while time.monotonic() < deadline:
            run = http_json(base + "/v1/runs/" + run["run_id"])
            write(directory / "run.json", run)
            if run["state"] != previous:
                previous = run["state"]
                print(json.dumps({"stage": previous, "request_id": run.get("request_id")}), flush=True)
            if run["state"] == "reported":
                break
            if run["state"] in {"failed", "cancelled", "refused", "rejected"}:
                raise RuntimeError("Lab request ended before a report: " + run["state"])
            time.sleep(0.5)
        else:
            raise TimeoutError("Timed out waiting for the remote Lab report")

        artifacts = directory / "returned"
        artifacts.mkdir(exist_ok=args.resume)
        with Store(gateway.factory_home) as store:
            collected = stored_report(store, run["task_id"], run["request_id"])
            write(directory / "collected-report.json", collected)
            manifest = []
            for ref in run["files"]:
                name = ref["name"]
                if Path(name).name != name or name in {".", ".."}:
                    raise RuntimeError("Returned artifact has a non-flat name")
                identity = f"{run['request_id']}:file:{ref['sha256'][:16]}:{name}"
                raw = store.artifact_bytes(run["task_id"], identity)
                if hashlib.sha256(raw).hexdigest() != ref["sha256"]:
                    raise RuntimeError("Stored artifact digest mismatch: " + name)
                (artifacts / name).write_bytes(raw)
                manifest.append({"name": name, "sha256": ref["sha256"], "size": len(raw)})
            write(directory / "returned-manifest.json", manifest)
        sol = json.loads((artifacts / "sol-execbench.json").read_text())
        evidence.update(request_id=run["request_id"], task_id=run["task_id"],
                        report_sha256=run["report_sha256"], report_valid=run["report_valid"],
                        outcome=run["outcome"], sol_status=sol["status"], sol_results=sol["results"],
                        sol_environment=sol.get("environment"), sol_provenance=sol.get("provenance"),
                        received_bundle_sha256=sol.get("bundle_sha256"))
        if sol.get("bundle_sha256") != expected["bundle_sha256"]:
            raise RuntimeError("Returned SOL input digest does not match the submission")
        query = urllib.parse.urlencode({"request_id": run["request_id"]})
        indexed = http_json(base + "/v1/measurements?" + query)
        write(directory / "indexed-measurements.json", indexed)
        rows = [m for m in indexed["measurements"] if m["original_metric"] == "sol_kernel_latency_ms"]
        evidence["indexed_sol_rows"] = len(rows)
        if sol["status"] == "completed":
            if len(rows) != len(expected["workloads"]):
                raise RuntimeError("SOL measurements were not indexed completely")
            for row, result in zip(sorted(rows, key=lambda r: r["workload"]),
                                   sorted(sol["results"], key=lambda r: r["workload_uuid"])):
                if row["value"] != result["latency_ms"] or row["report_sha256"] != run["report_sha256"]:
                    raise RuntimeError("Indexed SOL measurement differs from returned evidence")
        notification_deadline = time.monotonic() + 90
        while time.monotonic() < notification_deadline:
            run = http_json(base + "/v1/runs/" + run["run_id"])
            receipt = run.get("discord_notification") or {}
            if receipt.get("status") in {"sent", "already_sent"}:
                break
            time.sleep(0.5)
        else:
            raise RuntimeError("Discord notification did not return a sent receipt")
        write(directory / "discord-receipt.json", receipt)
        evidence["discord_receipt"] = receipt
        hook = validate_webhook_url(args.webhook_file.expanduser().read_text().strip())
        message_id = receipt.get("message_id")
        if not message_id:
            raise RuntimeError("Discord receipt lacks a message ID")
        # A GET verifies the exact created message; it does not send a second post.
        target = urllib.parse.urlsplit(hook)
        message_url = urllib.parse.urlunsplit((target.scheme, target.netloc,
                                              target.path + "/messages/" + message_id, "", ""))
        message = http_json(message_url)
        safe_message = {key: message.get(key) for key in ("id", "channel_id", "embeds")}
        safe_message["attachments"] = [{k: a.get(k) for k in ("id", "filename", "size")}
                                       for a in message.get("attachments", [])]
        write(directory / "discord-observed-message.json", safe_message)
        text = json.dumps(safe_message)
        if message.get("id") != message_id or run["request_id"] not in text or "SOL-ExecBench" not in text:
            raise RuntimeError("The observed Discord message is missing the SOL request report")
        fields = {f.get("name"): f.get("value", "") for e in message.get("embeds", [])
                  for f in e.get("fields", [])}
        subject = fields.get("Test target", "")
        coverage = fields.get("Benchmarks / Test cases", "")
        expected_labels = [request.get("model_id"), request.get("engine_id")]
        definition_name = expected["definition"]["name"]
        hardware = (sol.get("environment") or {}).get("hardware")
        expected_cases = [definition_name, f"workloads={len(expected['workloads'])}"]
        for workload in expected["workloads"]:
            expected_cases.append(workload["uuid"])
            expected_cases += [f"{key}={value:g}" for key, value in workload.get("axes", {}).items()
                               if isinstance(value, (int, float)) and not isinstance(value, bool)]
        if (not subject or not coverage or not hardware or hardware not in subject
                or any(label and label not in subject for label in expected_labels)
                or "SOL-ExecBench" not in coverage or any(value not in coverage for value in expected_cases)):
            raise RuntimeError("Discord subject, hardware or test coverage is missing expected identities")
        attachment = next((a for a in message.get("attachments", [])
                           if a.get("filename") == receipt.get("attachment_name")), None)
        if not attachment:
            raise RuntimeError("Discord Markdown attachment is missing")
        attachment_url = attachment.get("url", "")
        parsed = urllib.parse.urlsplit(attachment_url)
        if parsed.scheme != "https" or parsed.hostname not in {"cdn.discordapp.com", "media.discordapp.net"}:
            raise RuntimeError("Discord returned an unexpected attachment location")
        req = urllib.request.Request(attachment_url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=30) as response:
            markdown = response.read(2 * 1024 * 1024 + 1)
        if len(markdown) > 2 * 1024 * 1024 or len(markdown) != attachment.get("size"):
            raise RuntimeError("Discord attachment size differs from its receipt")
        report_text = markdown.decode("utf-8")
        if any(label and label not in report_text for label in
               [*expected_labels, hardware, *expected_cases, "Test target", "Benchmarks and test cases",
                "## 2. Setup and execution", collected["report_message_id"]]):
            raise RuntimeError("Discord Markdown is missing the subject or benchmark coverage")
        (directory / "discord-report.md").write_bytes(markdown)
        evidence["discord_message_verified"] = True
        evidence["discord_report_context_verified"] = True
        if not run["report_valid"] or run["outcome"] != "completed" or sol["status"] != "completed" or sol.get("passed") is not True:
            raise RuntimeError("Report returned, but the real inference/SOL qualification did not pass")
        evidence["status"] = "passed"
        print(json.dumps({"stage": "passed", "request_id": run["request_id"],
                          "sol_workloads": len(sol["results"]), "discord_message_id": message_id}), flush=True)
        return 0
    except Exception as exc:
        # Do not serialize network exception text: it can include a webhook URL.
        evidence.update(status="failed", error_type=type(exc).__name__, error_status=getattr(exc, "code", None))
        print(json.dumps({"stage": "failed", "error_type": type(exc).__name__,
                          "detail": str(exc) if isinstance(exc, (RuntimeError, TimeoutError)) else "See retained state and artifacts"}), flush=True)
        return 1
    finally:
        write(directory / "evidence.json", evidence)
        if run is not None:
            write(directory / "run.json", run)
        if serving:
            server.shutdown()
        server.server_close()
        gateway.close()


if __name__ == "__main__":
    raise SystemExit(main())
