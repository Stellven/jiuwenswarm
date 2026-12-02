"""Tiny, CPU-only inputs shared by the executable mailbox demo and its integration suite."""

from __future__ import annotations

import hashlib
import json
import secrets
import threading
from contextlib import contextmanager

from jiuwenswarm.lab_agent.assets import digest
from jiuwenswarm.lab_agent.factory_bridge import EXTENSION


def smoke_contract(native):
    arm, case = native["arms"][0], native["cases"][0]
    return {
        "schema": "factory.contract/2",
        "contract_id": "fixture-smoke",
        "version": 1,
        "title": "Single-arm smoke fixture",
        "purpose": "Measure and score a synthetic response.",
        "scope": {"covers": ["One fixture prediction"], "excludes": ["GPU execution"]},
        "target": {"profile": native["target"]},
        "subject": {"engine": {"name": "fixture", "revision": arm["engine_revision"]}},
        "workload": {"tool": "smoke", "argv": [], "requests": [{"id": case["id"], "params": case["config"]}]},
        "arms": [{"id": arm["id"], "role": "baseline", "summary": "One local fixture arm"}],
        "correctness": {
            "equivalence": "not_required",
            "checks": [
                {"id": "exact_text", "does": "Compare with the expected response.", "applies_to": [arm["id"]]}
            ],
        },
        "measurement": {
            "primary": "latency_s",
            "protocol": {"repeats": 1, "order": "sequential"},
            "metrics": {
                name: {"unit": unit, "better": "none", "how": "Recorded by the synthetic fixture."}
                for name, unit in (
                    ("input_tokens", "tokens"),
                    ("output_tokens", "tokens"),
                    ("latency_s", "s"),
                )
            },
        },
        "execution": {"by": "lab_agent"},
    }


def task_for(native, contract):
    case, arm = native["cases"][0], native["arms"][0]
    generated = {"schema", "request_id", "package_sha256", "contract_sha256", "idempotency_key"}
    return {
        "schema": "factory.lab-task/1",
        "lab_task_id": "fixture-task",
        "contract": {"id": contract["contract_id"]},
        "purpose": contract["purpose"],
        "subjects": {
            "fixture": {"kind": "container_image", "identity": {"engine_image": arm["engine_image"]}}
        },
        "arms": {arm["id"]: {"subject": "fixture"}},
        "tests": [{"id": case["id"], "arms": [arm["id"]], "measure": case["metrics"], "check": "exact_text"}],
        "extensions": {EXTENSION: {key: value for key, value in native.items() if key not in generated}},
    }


def fixture_release(manager, task_id, native, root, cfg):
    arm = native["arms"][0]
    directory = root / "examples" / "inputs"
    repo, image_digest = arm["engine_image"].split("@")
    config = cfg["docker"]
    launch = {
        "argv": [
            "--host",
            "0.0.0.0",
            "--port",
            "8080",
            "-m",
            "{pack}/" + config["model_file"],
            "--alias",
            "lab-engine",
            "--chat-template-file",
            "/template.jinja",
            "-c",
            "8192",
            "-np",
            "1",
        ],
        "mounts": [{"role": "pack", "target": "/model", "readonly": True}],
        "env": {},
        "limits": {
            "memory_bytes": config["memory_bytes"],
            "swap_bytes": 0,
            "cpus": config["cpus"],
            "gpus": 1,
        },
    }
    return manager.release(
        task_id,
        pack_files=[directory / config["model_file"]],
        workload=[directory / "tokenizer.json", directory / "chat-template.txt"],
        engine={
            "repository": repo,
            "manifest_digest": image_digest,
            "entrypoint": ["llama-server"],
            "platform": "linux/arm64",
        },
        launch={arm["id"]: launch},
    )


@contextmanager
def mailbox_peers(directory, on_lab_post=None):
    """Start a private Muk HTTP mailbox with independent Manager and Lab credentials."""
    from jiuwenswarm.factory.lab_http import MailboxServer, RemoteMailbox
    from jiuwenswarm.factory.lab_mailbox import Mailbox
    from jiuwenswarm.factory.lab_manager import LabManager
    from jiuwenswarm.factory.store import Store

    class ObservedLabMailbox(RemoteMailbox):
        def post(self, request_id, sender, kind, body=None, files=()):
            message = super().post(request_id, sender, kind, body, files)
            on_lab_post(message)
            return message

    tokens = {role: secrets.token_hex(24) for role in ("lab", "factory")}
    with Store(directory / "factory") as store:
        with MailboxServer(("127.0.0.1", 0), Mailbox(directory / "mailbox"), tokens) as http:
            thread = threading.Thread(target=http.serve_forever, daemon=True)
            thread.start()
            try:
                url = f"http://127.0.0.1:{http.server_port}"
                factory = RemoteMailbox(url, tokens["factory"], directory / "factory-downloads")
                lab_client = RemoteMailbox if on_lab_post is None else ObservedLabMailbox
                lab = lab_client(url, tokens["lab"], directory / "lab-downloads")
                yield LabManager(store, factory, route="mailbox"), lab
            finally:
                http.shutdown()
                thread.join()


def dispatch_smoke(directory, manager, native, cfg, task_id, idem, *, approved=True):
    """Seal and send one factory request, binding a fixture-only grant to the exact native request."""
    contract = smoke_contract(native)
    path = directory / "contract.json"
    path.write_text(json.dumps(contract, indent=2) + "\n", encoding="utf-8")
    contract_bytes = path.read_bytes()
    manager.store.create_task(
        {"task_id": task_id, "objective": contract["purpose"], "contract_id": str(path)}
    )
    release = fixture_release(manager, task_id, native, directory / "spark", cfg)
    package_id = manager.compose(task_id, task_for(native, contract), release=release["release_digest"])[
        "package_id"
    ]
    request_id = manager.send(task_id, package_id, idem)["request_id"]
    package = manager.mailbox.package(request_id)
    request = {
        **native,
        "request_id": request_id,
        "idempotency_key": idem,
        "contract_sha256": hashlib.sha256(contract_bytes).hexdigest(),
        "package_sha256": digest(package),
    }
    if approved:
        cfg["grants"][request["authorization"]]["request_sha256"] = digest(request)
    return request, contract_bytes


def smoke_worker(directory, lab_box, spark, request, contract_bytes):
    from jiuwenswarm.factory.lab_agent import LabAgent
    from jiuwenswarm.lab_agent.muk_worker import SparkMailboxWorker

    target = request["target"]
    lab = LabAgent(
        lab_box, target, "external", target, cache=directory / "lab-blobs", state=directory / "lab-state"
    )
    manifest = json.loads((directory / "spark/examples/inputs/empty-image-manifest.json").read_bytes())
    config_id = manifest["config"]["digest"]
    ref = request["arms"][0]["engine_image"].split("@")[1]

    def inspect_fixture(docker_ref):
        if docker_ref == ref:
            return {"Id": config_id, "Architecture": "arm64"}
        return None

    return SparkMailboxWorker(
        lab,
        spark,
        contract_bytes=contract_bytes,
        idempotency_key=request["idempotency_key"],
        docker=inspect_fixture,
    )
