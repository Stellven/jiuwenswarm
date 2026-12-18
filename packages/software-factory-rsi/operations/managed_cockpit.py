"""Serve the real Factory Cockpit and verify a pinned managed Lab request over HTTP."""

import argparse
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
from threading import Thread
import time
from urllib.parse import urlsplit
import xml.etree.ElementTree as ET


ROOT = Path(__file__).resolve().parents[3]
TEST = "test_uc6_rsi_ingests_lab_receipt_and_surfaces_fresh_telemetry"


def serve(args):
    # Isolate all Factory roots before importing the normal Cockpit application.
    runtime = args.operations / "managed-factory-cockpit"
    runtime.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.environ["JIUWENSWARM_DATA_DIR"] = str(runtime)
    if args.lab_url:
        target = urlsplit(args.lab_url)
        if (target.scheme != "http" or target.hostname not in {"127.0.0.1", "localhost"} or
                target.username is not None or target.path not in {"", "/"} or target.query or target.fragment):
            raise ValueError("Managed Lab Manager must be a private HTTP loopback origin")

    from deploy.factory.cockpit_tailnet_server import create_cockpit_app
    import uvicorn

    app = create_cockpit_app(
        read_only=True,
        extra_stores=[args.factory_home],
        lab_url=args.lab_url,
        rsi_url=args.rsi_url,
        rsi_ops_dir=args.operations,
    )
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(app, access_log=False))
        url = "http://127.0.0.1:" + str(listener.getsockname()[1])

        def announce():
            while not server.started:
                if server.should_exit:
                    return
                time.sleep(0.02)
            print(json.dumps({"url": url}), flush=True)

        Thread(target=announce, daemon=True).start()
        server.run(sockets=[listener])


def verify(args):
    path = "tests/factory/test_bluezone_user_case_e2e.py::" + TEST
    command = [sys.executable, "-B", "-m", "pytest", "-q", "-o", "addopts=", "-o", "log_cli=false",
               "-o", "junit_family=xunit1", "--junitxml", str(args.junit), path]
    result = subprocess.run(command, cwd=ROOT, stdout=sys.stderr, stderr=sys.stderr, timeout=80, check=False)
    if result.returncode:
        raise SystemExit(result.returncode)

    cases = ET.parse(args.junit).findall(".//testcase")
    if (len(cases) != 1 or cases[0].get("name") != TEST or
            any(cases[0].find(kind) is not None for kind in ("skipped", "error", "failure"))):
        raise ValueError("The exact live UC6 test must run and pass")
    evidence = {row.attrib["name"]: row.attrib["value"] for row in cases[0].findall("properties/property")}
    if evidence.get("request_id") != os.environ["BLUEZONE_RSI_REQUEST_ID"] or not evidence.get("improvement_ref"):
        raise ValueError("UC6 did not report the pinned request and proposal")
    print(json.dumps({"test": path, "result": "passed", "evidence": evidence}))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    cockpit = commands.add_parser("serve")
    cockpit.add_argument("operations", type=Path)
    cockpit.add_argument("factory_home", type=Path)
    cockpit.add_argument("rsi_url")
    cockpit.add_argument("lab_url")
    test = commands.add_parser("verify")
    test.add_argument("junit", type=Path)
    args = parser.parse_args()
    if args.command == "serve":
        serve(args)
    else:
        verify(args)


if __name__ == "__main__":
    main()
