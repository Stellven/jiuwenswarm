"""Tests for generic Lab Manager target capability probing, pre-dispatch gating, and linked retries."""
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hashlib
import json
import threading
import urllib.error
import urllib.request

import pytest

from deploy.lab_agent.lab_loop_manager import NSparkLabManager, TargetConfigError, make_handler
from jiuwenswarm.factory.lab_agent import LabAgent
from jiuwenswarm.factory.lab_http import RemoteError, RemoteMailbox
from jiuwenswarm.factory.lab_mailbox import Mailbox, canonical, request_id_for
from test_lab_http import FACTORY, LAB, server  # noqa: F401


def _http_json(url: str, method: str = "GET", body: dict | None = None, token: str | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {}
    if data is not None:
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def _make_capability_health_server(health_state: dict):
    """Tiny HTTP server wrapping a real Mailbox while serving dynamic /v1/health capabilities."""
    mailbox_box = {}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _send(self, code: int, payload: dict):
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            if self.path == "/v1/health":
                self._send(200, health_state["body"])
                return
            self._send(404, {"error": "not found"})

        def do_PUT(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length)
            mailbox_box.setdefault("puts", []).append((self.path, json.loads(body.decode("utf-8"))))
            self._send(201, {"created": True})

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    return f"http://127.0.0.1:{srv.server_port}", srv, mailbox_box


def _source_bundle_package(
    *,
    profile: str = "spark-gb10",
    subject: str = "mimo",
    recipe: str = "llama-server-cuda-sm121",
    sha256: str = "a" * 64,
    size: int = 16,
    target_affinity: str | None = None,
    model_id: str | None = None,
) -> dict:
    ctrl_ext = {}
    if target_affinity:
        ctrl_ext["target_affinity"] = target_affinity
    loop_ext = {"context": 2048, "n_predict": 8}
    if model_id:
        loop_ext["model_id"] = model_id
    return {
        "schema": "factory.lab-package/1",
        "package_id": "labpkg-" + sha256[:32],
        "contract": {
            "id": "test-contract-1",
            "format": 2,
            "sha256": "b" * 64,
            "document": {
                "schema": "factory.contract/2",
                "contract_id": "test-contract-1",
                "version": 1,
                "arms": [{"id": "candidate", "role": "candidate", "summary": "Candidate engine"}],
                "target": {"profile": profile},
                "workload": {"tool": "llama-server", "argv": [], "requests": [{"id": "short"}]},
                "measurement": {"primary": "decode_tokens_per_second", "metrics": {}, "protocol": {"repeats": 1}},
                "correctness": {
                    "equivalence": "approximate",
                    "checks": [{"id": "smoke", "does": "Smoke test", "applies_to": ["candidate"]}],
                },
                "extensions": {
                    "factory.lab-control": ctrl_ext,
                    "factory.lab-loop": loop_ext,
                },
            },
        },
        "lab_task": {
            "schema": "factory.lab-task/1",
            "lab_task_id": "test-contract-1-deliver-a",
            "arms": {"candidate": {"subject": subject}},
            "subjects": {subject: {"kind": "source", "transfer": "attach"}},
            "tests": [{"id": "smoke", "arms": ["candidate"], "check": "smoke"}],
        },
        "subjects": {
            subject: {
                "kind": "source",
                "transfer": "attach",
                "payload": {
                    "format": "source-bundle",
                    "name": f"{subject}.src.tar",
                    "media_type": "application/vnd.factory.lab-source+tar",
                    "recipe": recipe,
                    "sha256": sha256,
                    "size": size,
                },
            }
        },
    }


def _start_gateway(manager: NSparkLabManager):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(manager))
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    return f"http://127.0.0.1:{srv.server_port}", srv


def test_pre_dispatch_rejects_missing_model_recipe_and_profile_mismatch(tmp_path):
    health_state = {
        "body": {
            "format": "factory.lab-mailbox/1",
            "role": "factory",
            "target": {"lab_id": "tpc-spark-001", "profile": "spark-gb10", "arch": "aarch64"},
            "capabilities": {
                "recipes": ["llama-server-cuda-sm121", "llama-server-cpu"],
                "build_cache_ready": True,
                "disk_free_bytes": 165_000_000_000,
                "models": {},
            },
            "readiness": {"ready": True, "issues": []},
        }
    }
    target_url, target_srv, target_box = _make_capability_health_server(health_state)
    factory_token = tmp_path / "factory.token"
    factory_token.write_text(FACTORY)
    config = tmp_path / "targets.json"
    config.write_text(
        json.dumps(
            {
                "factory_home": str(tmp_path / "factory"),
                "factory_token_file": str(factory_token),
                "rsi_token_file": str(factory_token),
                "targets": [
                    {
                        "target_id": "tpc-spark-001",
                        "team_id": "team-b",
                        "profile": "spark-gb10",
                        "enabled": True,
                        "mailbox_url": target_url,
                        "factory_token_file": str(factory_token),
                        "lab_token_file": str(factory_token),
                    }
                ],
            }
        )
    )
    mgr = NSparkLabManager(config)
    gw_url, gw_srv = _start_gateway(mgr)
    try:
        # 1. /v1/targets and /v1/health surface generic capabilities & readiness
        st, targets_body = _http_json(gw_url + "/v1/targets")
        assert st == 200
        t0 = targets_body["targets"][0]
        assert t0["readiness"]["advertised"] is True
        assert t0["capabilities"]["recipes"] == ["llama-server-cuda-sm121", "llama-server-cpu"]

        # 2. Missing model -> HTTP 412 fast-fail BEFORE reaching upstream mailbox
        pkg_mimo = _source_bundle_package(subject="mimo", recipe="llama-server-cuda-sm121", target_affinity="tpc-spark-001")
        st, err = _http_json(
            gw_url + "/v1/requests/labreq-1111111111111111/package",
            method="PUT",
            body=pkg_mimo,
            token=FACTORY,
        )
        assert st == 412
        assert err["code"] == "model_not_staged"
        assert "mimo" in err["error"].lower()
        assert target_box.get("puts") is None

        # 3. Profile mismatch (requesting H100 when only spark-gb10 exists) -> HTTP 412, NO silent fallback
        pkg_h100 = _source_bundle_package(profile="h100-sxm", subject="deepseek", recipe="llama-server-cuda-sm90")
        st, err = _http_json(
            gw_url + "/v1/requests/labreq-2222222222222222/package",
            method="PUT",
            body=pkg_h100,
            token=FACTORY,
        )
        assert st == 412
        assert err["code"] == "target_profile_mismatch"

        # 4. Unsupported build recipe -> HTTP 412
        health_state["body"]["capabilities"]["models"] = {
            "mimo-mxfp4": {"aliases": ["mimo"], "ready": True, "readable": True}
        }
        pkg_rocm = _source_bundle_package(subject="mimo", recipe="llama-server-rocm-gfx942", target_affinity="tpc-spark-001")
        st, err = _http_json(
            gw_url + "/v1/requests/labreq-3333333333333333/package",
            method="PUT",
            body=pkg_rocm,
            token=FACTORY,
        )
        assert st == 412
        assert err["code"] == "unsupported_recipe"

        # 5. Once model + recipe + profile match -> proxied cleanly (201)
        st, ok = _http_json(
            gw_url + "/v1/requests/labreq-4444444444444444/package",
            method="PUT",
            body=pkg_mimo,
            token=FACTORY,
        )
        assert st == 201 and ok["created"] is True
        assert len(target_box["puts"]) == 1

        # The sealed model name takes precedence over source labels and routing hints.
        pinned = _source_bundle_package(model_id="mimo-mxfp4")
        pinned["contract"]["document"]["subject"] = {"model": {"name": "mimo-iq2-xs"}}
        pinned_url = gw_url + "/v1/requests/labreq-7777777777777777/package"
        st, err = _http_json(pinned_url, method="PUT", body=pinned, token=FACTORY)
        assert (st, err["code"]) == (412, "model_not_staged")
        assert err["details"]["requirements"]["models"] == ["mimo-iq2-xs"]
        assert len(target_box["puts"]) == 1
        health_state["body"]["capabilities"]["models"] = {
            "mimo-iq2-xs": {"ready": True, "readable": True},
        }
        assert _http_json(pinned_url, method="PUT", body=pinned, token=FACTORY)[0] == 201
        assert len(target_box["puts"]) == 2

        # 6. RemoteMailbox gets immediate 412 RemoteError when target advertises ready=False
        health_state["body"]["readiness"] = {"ready": False, "issues": ["disk_low"]}
        rm = RemoteMailbox(gw_url, token=FACTORY, cache=tmp_path / "rm-cache", retries=3)
        with pytest.raises(RemoteError, match="412.*disk_low"):
            rm.open_request("labreq-5555555555555555", pkg_mimo)
    finally:
        gw_srv.shutdown()
        target_srv.shutdown()


def test_multi_target_routes_to_capable_node_and_avoids_spark_hardcoding(tmp_path):
    node_a_health = {
        "body": {
            "format": "factory.lab-mailbox/1",
            "role": "factory",
            "target": {"lab_id": "node-a", "profile": "rtx4090-x86", "arch": "x86_64"},
            "capabilities": {
                "recipes": ["llama-server-cuda-sm89"],
                "models": {"qwen2.5-7b": {"aliases": ["qwen"], "ready": True, "readable": True}},
            },
            "readiness": {"ready": True, "issues": []},
        }
    }
    node_b_health = {
        "body": {
            "format": "factory.lab-mailbox/1",
            "role": "factory",
            "target": {"lab_id": "node-b", "profile": "rtx4090-x86", "arch": "x86_64"},
            "capabilities": {
                "recipes": ["llama-server-cuda-sm89"],
                "models": {"deepseek-v3": {"aliases": ["deepseek"], "ready": True, "readable": True}},
            },
            "readiness": {"ready": True, "issues": []},
        }
    }
    url_a, srv_a, box_a = _make_capability_health_server(node_a_health)
    url_b, srv_b, box_b = _make_capability_health_server(node_b_health)
    tok = tmp_path / "factory.token"
    tok.write_text(FACTORY)
    config = tmp_path / "targets.json"
    config.write_text(
        json.dumps(
            {
                "factory_home": str(tmp_path / "factory"),
                "factory_token_file": str(tok),
                "rsi_token_file": str(tok),
                "targets": [
                    {
                        "target_id": "node-a",
                        "team_id": "team-a",
                        "profile": "rtx4090-x86",
                        "enabled": True,
                        "mailbox_url": url_a,
                        "factory_token_file": str(tok),
                        "lab_token_file": str(tok),
                    },
                    {
                        "target_id": "node-b",
                        "team_id": "team-a",
                        # Omit static profile to verify dynamic discovery from /v1/health
                        "enabled": True,
                        "mailbox_url": url_b,
                        "factory_token_file": str(tok),
                        "lab_token_file": str(tok),
                    },
                ],
            }
        )
    )
    mgr = NSparkLabManager(config)
    gw_url, gw_srv = _start_gateway(mgr)
    try:
        # Requesting deepseek automatically skips node-a (only has qwen) and routes to node-b
        pkg_ds = _source_bundle_package(profile="rtx4090-x86", subject="deepseek", recipe="llama-server-cuda-sm89")
        st, _ = _http_json(
            gw_url + "/v1/requests/labreq-6666666666666666/package",
            method="PUT",
            body=pkg_ds,
            token=FACTORY,
        )
        assert st == 201
        assert box_a.get("puts") is None
        assert len(box_b["puts"]) == 1

        # Generic contract metadata for non-Spark hardware profile
        contract_path, _ = mgr._build_contract("c-rtx", "fast_screening", "rtx4090-x86", {})
        doc = json.loads(contract_path.read_text(encoding="utf-8"))
        assert doc["target"]["profile"] == "rtx4090-x86"
        assert "DGX Spark" not in doc["title"]
        assert "rtx4090-x86" in doc["title"]
        assert doc["workload"]["tool"] == "lab_command_adapter"
    finally:
        gw_srv.shutdown()
        srv_a.shutdown()
        srv_b.shutdown()


def test_linked_retry_preserves_original_and_reuses_exact_source_digest(tmp_path, server, monkeypatch):
    url, mailbox_dir = server
    factory_token, lab_token = tmp_path / "factory.token", tmp_path / "lab.token"
    factory_token.write_text(FACTORY)
    lab_token.write_text(LAB)
    rsi_token = tmp_path / "rsi.token"
    rsi_token.write_text("rsi-read-only")

    # First configure target with static capabilities showing mimo NOT staged yet
    config = tmp_path / "targets.json"
    cfg_doc = {
        "factory_home": str(tmp_path / "factory"),
        "factory_token_file": str(factory_token),
        "rsi_token_file": str(rsi_token),
        "targets": [
            {
                "target_id": "tpc-spark-001",
                "team_id": "team-b",
                "profile": "spark-gb10",
                "enabled": True,
                "mailbox_url": url,
                "factory_token_file": str(factory_token),
                "lab_token_file": str(lab_token),
                "capabilities": {
                    "recipes": ["llama-server-cuda-sm121"],
                    "models": {},
                },
            }
        ],
    }
    config.write_text(json.dumps(cfg_doc))

    # Seed an archived failed PR #83-style request directly on the mailbox
    src_bytes = b"archived-source-bundle-bytes-for-pr83"
    src_sha = hashlib.sha256(src_bytes).hexdigest()
    src_file = tmp_path / "mimo.src.tar"
    src_file.write_bytes(src_bytes)

    orig_pkg = _source_bundle_package(
        profile="spark-gb10",
        subject="mimo",
        recipe="llama-server-cuda-sm121",
        sha256=src_sha,
        size=len(src_bytes),
        target_affinity="tpc-spark-001",
    )
    orig_req_id = request_id_for("pr83-task", orig_pkg["package_id"], "deliver-a")
    remote = RemoteMailbox(url, token=FACTORY, cache=tmp_path / "seed-cache")
    remote.open_request(orig_req_id, orig_pkg)
    ref = remote.attach(orig_req_id, src_file, "mimo.src.tar", media_type="application/vnd.factory.lab-source+tar", sha256=src_sha)
    remote.post(orig_req_id, "factory", "request", {"origin": "pr83"}, files=[ref])

    agent = LabAgent(Mailbox(mailbox_dir), "tpc-spark-001", "command")
    agent.accept(orig_req_id)
    agent.report(
        orig_req_id,
        {
            "outcome": "failed",
            "summary": "FAILED: Stage the MiMo weights and configure FACTORY_LAB_MIMO_MODEL",
            "checks": [{"test_id": "smoke", "check": "smoke", "arm": "candidate", "verdict": "fail"}],
            "results": [],
            "sections": {"setup": "tpc-spark-001", "results": "FAILED", "deviations": "None"},
        },
    )
    mb = Mailbox(mailbox_dir)
    original_report = mb.latest(orig_req_id, "report")
    original_report_sha = hashlib.sha256((canonical(original_report) + "\n").encode()).hexdigest()

    mgr = NSparkLabManager(config)
    # While model is missing, retry is blocked cleanly BEFORE creating a new request
    with pytest.raises(TargetConfigError) as excinfo:
        mgr.retry_request(original_request_id=orig_req_id, retry_key="restore-1")
    assert excinfo.value.code == "model_not_staged"

    # Now restore model capability on target and retry via HTTP API
    mgr.targets_cfg["tpc-spark-001"]["capabilities"]["models"] = {
        "mimo-mxfp4": {"aliases": ["mimo"], "ready": True, "readable": True}
    }
    gw_url, gw_srv = _start_gateway(mgr)
    try:
        retry_url = gw_url + "/v1/retries"
        payload = {"original_request_id": orig_req_id, "retry_key": "restore-1", "reason": "Issue #102 restored"}
        assert _http_json(retry_url, "POST", payload)[0] == 401
        assert _http_json(retry_url, "POST", payload, "rsi-read-only")[0] == 403
        st, refused = _http_json(retry_url, "POST", dict(payload, target_id="unknown-spark"), FACTORY)
        assert (st, refused["code"], refused["target_id"]) == (412, "unknown_target", "unknown-spark")
        assert mb.requests() == [orig_req_id]

        with ThreadPoolExecutor(max_workers=2) as clients:
            attempts = [clients.submit(_http_json, retry_url, "POST", payload, FACTORY) for _ in range(2)]
            st, retried = attempts[0].result()
            assert attempts[1].result() == (st, retried)
        assert st == 200
        retry_id = retried["retry_request_id"]
        assert retry_id != orig_req_id
        assert retried["original_request_id"] == orig_req_id
        assert retried["original_outcome"] == "failed"
        assert retried["original_report_sha256"] == original_report_sha
        assert retried["source_digests"] == {"mimo": src_sha}

        # A saved retry receipt can be returned after restart without a live mailbox.
        restarted = NSparkLabManager(config)
        gw_srv.RequestHandlerClass = make_handler(restarted)

        def offline_mailbox(*args):
            raise OSError("Spark mailbox is offline")

        with monkeypatch.context() as outage:
            outage.setattr(restarted, "_mailbox", offline_mailbox)
            assert _http_json(retry_url, "POST", payload, FACTORY) == (200, retried)
            assert _http_json(retry_url, "POST", dict(payload, target_id="unknown-spark"), FACTORY)[0] == 400

        # Original request & failed report remain untouched; new request has identical package & digest + linkage
        assert mb.thread(orig_req_id)["state"] == "reported"
        assert mb.latest(orig_req_id, "report") == original_report
        assert mb.file_path(orig_req_id, ref).read_bytes() == src_bytes
        assert mb.package(retry_id) == mb.package(orig_req_id)
        retry_thread = mb.thread(retry_id)
        req_msgs = [m for m in retry_thread["messages"] if m["sender"] == "factory" and m["type"] == "request"]
        assert len(req_msgs) == 1
        assert req_msgs[0]["body"]["retry_of"] == orig_req_id
        assert req_msgs[0]["body"]["original_report_sha256"] == retried["original_report_sha256"]
        assert req_msgs[0]["files"][0]["sha256"] == src_sha

        # GET /v1/retries lists the linked retry
        st3, listed = _http_json(gw_url + f"/v1/retries?original_request_id={orig_req_id}")
        assert st3 == 200 and len(listed["retries"]) == 1
        assert listed["retries"][0]["retry_request_id"] == retry_id
    finally:
        gw_srv.shutdown()
