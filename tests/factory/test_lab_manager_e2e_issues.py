"""End-to-end Lab Manager tests for #145, #143, #127, #135, model-pack transfer, and v2 IR alignment.

Uses real local HTTP servers (lab_http target mailbox + NSparkLabManager gateway)
with zero changes to Lab Agent (spark_command_adapter.py).
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
from http.server import ThreadingHTTPServer
import io
import json
from pathlib import Path
import runpy
import struct
import sys
import tarfile
import threading
import time
import urllib.error
import urllib.request

import pytest

from lab_discord_fixture import _parse_multipart, _start_mock_discord

REPO_ROOT = Path(__file__).resolve().parents[2]
DEPLOY_DIR = REPO_ROOT / "deploy" / "lab_agent"
if str(DEPLOY_DIR) not in sys.path:
    sys.path.insert(0, str(DEPLOY_DIR))

import lab_loop_manager as llm  # noqa: E402
from jiuwenswarm.factory import contract_v2  # noqa: E402
from jiuwenswarm.factory import lab_packaging  # noqa: E402
from jiuwenswarm.factory import release as release_mod  # noqa: E402
from jiuwenswarm.factory.lab_agent import LabAgent  # noqa: E402
from jiuwenswarm.factory.lab_http import RemoteError, RemoteMailbox, serve  # noqa: E402
from jiuwenswarm.factory.lab_mailbox import Mailbox, canonical, request_id_for  # noqa: E402
from jiuwenswarm.factory.lab_manager import LabManager, package_run_id  # noqa: E402
from jiuwenswarm.factory.lab_packaging import (  # noqa: E402
    DeliveryConflictError,
    StageError,
    build_model_pack_descriptor,
    seal_lab_package_v2,
)
from jiuwenswarm.factory.store import Store  # noqa: E402

import os  # noqa: E402

if not hasattr(os, "O_DIRECTORY"):
    Store._fsync_dir = staticmethod(lambda _p: None)

FACTORY_TOKEN = "factory-secret-token"
LAB_TOKEN = "lab-secret-token"
RSI_TOKEN = "rsi-secret-token"


def _fixture_arm64_elf(payload: bytes) -> bytes:
    identity = b"\x7fELF\x02\x01\x01" + bytes(9)
    return struct.pack("<16sHHIQQQIHHHHHH", identity, 3, 183, 1, 0, 0, 0, 0, 64, 0, 0, 0, 0, 0) + payload


def _fixture_oci_layer(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        for name, content in sorted(files.items()):
            member = tarfile.TarInfo(name)
            member.size = len(content)
            tar.addfile(member, io.BytesIO(content))
    return buffer.getvalue()


@pytest.fixture
def offline_oci_export(monkeypatch):
    """Replace BuildKit only. Exercise the gateway, OCI blobs and Agent without a registry."""
    base_layer = _fixture_oci_layer({"lib/fixture-runtime-base": b"pinned test base"})
    base_digest = "sha256:" + hashlib.sha256(base_layer).hexdigest()
    calls = []

    def export(context, directory, platform_name, *, reproducible):
        spec = lab_packaging.ASSEMBLY_RECIPES["llama-spark-runtime"]
        assert platform_name == "linux/arm64" and reproducible is True
        dockerfile = (Path(context) / "Dockerfile").read_text(encoding="utf-8").splitlines()
        base = next(line.split()[-1] for line in dockerfile if line.startswith("FROM "))
        assert base == spec["runtime_base"] and "@sha256:" in base
        entrypoint = next(json.loads(line.removeprefix("ENTRYPOINT "))
                          for line in dockerfile if line.startswith("ENTRYPOINT "))
        rootfs = Path(context) / "rootfs"
        overlay = {path.relative_to(rootfs).as_posix(): path.read_bytes()
                   for path in rootfs.rglob("*") if path.is_file()}
        assert entrypoint[0].removeprefix("/") in overlay
        if os.name != "nt":
            assert (rootfs / entrypoint[0].removeprefix("/")).stat().st_mode & 0o111
        tools_path = spec["tools_mount"]["target"].strip("/") + "/assembly-manifest.json"
        tools = json.loads(overlay[tools_path])
        assert tools["runtime_base"] == base
        assert tools["pinned_tools"]
        assert all({"test_id", "workload", "benchmark", "repeats"} <= test.keys() for test in tools["pinned_tools"])
        destination = Path(directory)
        blobs = destination / "blobs" / "sha256"
        blobs.mkdir(parents=True)

        def write_blob(data, media_type):
            sha = hashlib.sha256(data).hexdigest()
            (blobs / sha).write_bytes(data)
            return {"digest": "sha256:" + sha, "size": len(data), "mediaType": media_type}

        def write_document(document, media_type):
            return write_blob(canonical(document).encode("utf-8"), media_type)

        layer_type = "application/vnd.oci.image.layer.v1.tar"
        layers = [write_blob(base_layer, layer_type), write_blob(_fixture_oci_layer(overlay), layer_type)]
        config = write_document({
            **spec["platform"],
            "config": {"Entrypoint": entrypoint, "Env": ["FIXTURE_INHERITED_BASE=1"]},
            "rootfs": {"type": "layers", "diff_ids": [layer["digest"] for layer in layers]},
        }, release_mod.MEDIA["oci-config"])
        manifest = write_document({
            "schemaVersion": 2, "mediaType": release_mod.MEDIA["oci-manifest"], "config": config, "layers": layers,
        }, release_mod.MEDIA["oci-manifest"])
        (destination / "oci-layout").write_text('{"imageLayoutVersion":"1.0.0"}', encoding="utf-8")
        (destination / "index.json").write_text(canonical({
            "schemaVersion": 2, "manifests": [{**manifest, "platform": spec["platform"]}],
        }), encoding="utf-8")
        calls.append([layer["digest"] for layer in layers])

    monkeypatch.setattr(lab_packaging, "build_oci_layout", export)
    return base_digest, calls


def _http_json(method: str, url: str, body: dict | None = None, token: str | None = None) -> tuple[int, dict]:
    headers = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw.strip() else {})
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        return exc.code, (json.loads(raw) if raw.strip() else {})


def _write_contract(path: Path, *, contract_id: str = "mimo-iq2-xs-v1", profile: str = "spark-gb10", extra_loop: dict | None = None):
    doc = {
        "schema": "factory.contract/2",
        "contract_id": contract_id,
        "version": 1,
        "title": "MiMo IQ2_XS Spark Evaluation",
        "purpose": "Evaluate MiMo candidate vs stock on DGX Spark.",
        "subject": {
            "engine": {"name": "llama.cpp", "revision": "12b1c811e915bbe450d81feaf2a429a5f86cb7ed"},
            "model": {
                "name": "MiMo-V2.6-Flash-IQ2_XS",
                "files": [{"name": "mimo-iq2-xs.gguf", "sha256": "a" * 64, "size": 1024}],
            },
        },
        "target": {"profile": profile},
        "execution": {"by": "lab_agent", "lab_profile": profile},
        "arms": [
            {"id": "baseline", "role": "baseline", "summary": "Stock llama.cpp"},
            {"id": "candidate", "role": "candidate", "from": "baseline", "summary": "Optimized candidate"},
        ],
        "workload": {
            "tool": "llama-server",
            "argv": ["-m", "{model}", "-c", "2048"],
            "env": {},
            "requests": [{"id": "pp512_tg32", "params": {"prompt_tokens": 512, "max_tokens": 32, "temperature": 0}}],
        },
        "correctness": {
            "equivalence": "approximate",
            "checks": [
                {"id": "smoke_gate", "does": "Basic non-empty valid generation", "applies_to": ["candidate"], "required": True},
            ],
        },
        "measurement": {
            "primary": "decode_rate",
            "metrics": {
                "decode_rate": {"unit": "tokens/s", "better": "higher", "how": "Server decode speed"},
                "ttft": {"unit": "ms", "better": "lower", "how": "Client streaming TTFT"},
            },
            "protocol": {"order": "ABBA", "repeats": 3},
        },
        "limits": {"wall_clock_s": 1800, "memory_bytes": 118111600640},
        "scope": {"covers": ["speed", "smoke"], "excludes": ["multi-gpu"]},
        "extensions": {
            "factory.lab-loop": dict({"context": 2048}, **(extra_loop or {})),
        },
    }
    path.write_text(json.dumps(doc, indent=2), encoding="utf-8")
    return path, contract_v2.file_sha256(path)


def _start_target_mailbox(tmp_path: Path, name: str = "tpc-spark-001"):
    mb_dir = tmp_path / f"{name}-mailbox"
    mb_dir.mkdir(parents=True, exist_ok=True)
    server = serve(
        mb_dir,
        "127.0.0.1",
        0,
        factory_token=FACTORY_TOKEN,
        lab_token=LAB_TOKEN,
        rsi_token=RSI_TOKEN,
        log=None,
    )
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{port}", Mailbox(mb_dir)


def _start_gateway(tmp_path: Path, targets_cfg: list[dict], factory_home: Path | None = None):
    f_tok = tmp_path / "gw-factory.token"
    l_tok = tmp_path / "gw-lab.token"
    r_tok = tmp_path / "gw-rsi.token"
    f_tok.write_text(FACTORY_TOKEN, encoding="utf-8")
    l_tok.write_text(LAB_TOKEN, encoding="utf-8")
    r_tok.write_text(RSI_TOKEN, encoding="utf-8")

    home = factory_home or (tmp_path / "factory-home")
    home.mkdir(parents=True, exist_ok=True)
    cfg_targets = []
    for entry in targets_cfg:
        row = dict(entry)
        row.setdefault("factory_token_file", str(f_tok))
        row.setdefault("lab_token_file", str(l_tok))
        row.setdefault("rsi_token_file", str(r_tok))
        cfg_targets.append(row)

    cfg_path = tmp_path / "sparks.json"
    cfg_path.write_text(
        json.dumps(
            {
                "factory_home": str(home),
                "factory_token_file": str(f_tok),
                "rsi_token_file": str(r_tok),
                "allow_spillover": True,
                "targets": cfg_targets,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    mgr = llm.NSparkLabManager(cfg_path)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), llm.make_handler(mgr))
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return mgr, srv, f"http://127.0.0.1:{port}", cfg_path


# ---------------------------------------------------------------------------
# 1. #145: Request Identity Reconciliation Across Publication, Restart, & Conflict
# ---------------------------------------------------------------------------
def test_issue_145_request_identity_restart_legacy_intent_and_conflict(tmp_path):
    target_srv, target_url, target_mb = _start_target_mailbox(tmp_path, "spark-a")
    gw_mgr, gw_srv, gw_url, cfg_path = _start_gateway(
        tmp_path,
        [
            {
                "target_id": "spark-a",
                "team_id": "team-a",
                "profile": "spark-gb10",
                "enabled": True,
                "mailbox_url": target_url,
                "capabilities": {
                    "recipes": ["llama-server-cuda-sm121"],
                    "build_cache_ready": True,
                    "models": {"mimo-iq2-xs": {"ready": True, "readable": True, "aliases": ["mimo"]}},
                },
            }
        ],
    )
    try:
        sender_home = tmp_path / "sender-factory"
        cpath, _ = _write_contract(tmp_path / "contract.json")
        with Store(sender_home) as store:
            store.create_task({"task_id": "task-145", "objective": "E2E #145", "contract_id": str(cpath)})
            gw_remote = RemoteMailbox(gw_url, token=FACTORY_TOKEN, cache=tmp_path / "sender-cache")
            lm = LabManager(store, mailbox=gw_remote, route="mailbox")
            subjects = {"cand": {"kind": "stock", "identity": {"name": "mimo-cand"}}}
            draft = lm.draft_task("task-145", {"candidate": "cand"}, subjects, lab_task_id="task-145-lab", purpose="fast_screening")
            composed = lm.compose("task-145", draft["lab_task"], node_id="deliver")
            # #145: compose() must surface sealed run_id so callers never compute a mismatched provisional ID.
            assert composed.get("run_id")
            pkg_id = composed["package_id"]
            pkg_bytes = store.artifact_bytes("task-145", f"lab-package:{pkg_id}")
            pkg = json.loads(pkg_bytes.decode("utf-8"))
            assert package_run_id(pkg) == composed["run_id"]

            expected_req_id = request_id_for("task-145", pkg_id, "deliv-key-1", run_id=composed["run_id"])
            sent = lm.send("task-145", pkg_id, "deliv-key-1")
            assert sent["request_id"] == expected_req_id
            assert sent["published"] is True
            assert len(target_mb.delivery_queue()) == 1

            # Simulate changed payload at the same request_id -> HTTP 409 Conflict.
            tampered_pkg = json.loads(json.dumps(pkg))
            tampered_pkg["lab_task"]["purpose"] = "tampered-purpose"
            status_409, body_409 = _http_json(
                "PUT", f"{gw_url}/v1/requests/{expected_req_id}/package", tampered_pkg, token=FACTORY_TOKEN
            )
            assert status_409 == 409
            assert body_409["code"] == "delivery_payload_conflict"

        # Simulate upgrade + gateway restart + retained LEGACY send-intent (missing delivery & mailbox_sha256)
        # where remote publication already committed before local :request observation was written!
        gw_srv.shutdown()
        gw_srv.server_close()

        # Wipe gateway state file to simulate a clean restart losing in-memory/state req_to_target!
        gw_mgr.state_file.unlink(missing_ok=True)
        restarted_mgr = llm.NSparkLabManager(cfg_path)
        restarted_srv = ThreadingHTTPServer(("127.0.0.1", 0), llm.make_handler(restarted_mgr))
        restarted_url = f"http://127.0.0.1:{restarted_srv.server_address[1]}"
        threading.Thread(target=restarted_srv.serve_forever, daemon=True).start()
        try:
            rec_info = restarted_mgr.reconcile_gateway_state()
            assert expected_req_id in rec_info["recovered_requests"]

            # Create a second Store mimicking pre-upgrade crash: has package + legacy send-intent (no delivery/mailbox_sha256),
            # NO :request observation yet, while remote target ALREADY has the committed publication!
            upgrade_home = tmp_path / "upgrade-factory"
            with Store(upgrade_home) as ustore:
                ustore.create_task({"task_id": "task-145", "objective": "E2E #145", "contract_id": str(cpath)})
                ustore.put_artifact("task-145", f"lab-package:{pkg_id}", pkg_bytes, "application/json", None)
                legacy_intent = {
                    "request_id": expected_req_id,
                    "package_id": pkg_id,
                    "idem_key": "deliv-key-1",
                }
                ustore.put_artifact(
                    "task-145",
                    f"{expected_req_id}:send-intent",
                    canonical(legacy_intent).encode("utf-8"),
                    "application/json",
                    None,
                )
                restarted_remote = RemoteMailbox(restarted_url, token=FACTORY_TOKEN, cache=tmp_path / "u-cache")
                ulm = LabManager(ustore, mailbox=restarted_remote, route="mailbox")
                # Force _factory_run_id to match the original sealed package run_id (same factory home before upgrade).
                ulm._factory_run_id = lambda _tid: composed["run_id"]
                recovered = ulm.send("task-145", pkg_id, "deliv-key-1")
                assert recovered["request_id"] == expected_req_id
                assert recovered["published"] is True
                # Exactly one queue entry on target — no duplicate publication!
                assert len(target_mb.delivery_queue()) == 1
                assert ustore.read("task-145", f"{expected_req_id}:request")["values"]["request_id"] == expected_req_id
        finally:
            restarted_srv.shutdown()
            restarted_srv.server_close()
    finally:
        target_srv.shutdown()
        target_srv.server_close()


# ---------------------------------------------------------------------------
# 2. #143: Reusable Stock IQ2_XS Report, Rejections, Single Shared Stock Run, & Task Comparisons
# ---------------------------------------------------------------------------
def test_issue_143_baseline_reuse_rejections_and_shared_stock_dedup(tmp_path):
    target_srv, target_url, _ = _start_target_mailbox(tmp_path, "spark-143")
    gw_mgr, gw_srv, gw_url, _ = _start_gateway(
        tmp_path,
        [{"target_id": "spark-143", "team_id": "team-a", "profile": "spark-gb10", "enabled": True, "mailbox_url": target_url}],
    )
    try:
        iq2_pack_sha = "a" * 64
        mxfp4_pack_sha = "b" * 64
        expected_iq2_spec = {
            "model": {"id": "mimo-iq2-xs", "quantization": "IQ2_XS", "pack_manifest_sha256": iq2_pack_sha},
            "engine": {"revision": "rev-stock-001", "recipe": "llama-server-cuda-sm121", "executable_sha256": "1" * 64},
            "hardware": {"physical_device_id": "gn100-730a/spark-gb10", "target_profile": "spark-gb10"},
            "launch": {"argv": ["-c", "2048", "--cpu-moe"], "env": {}, "context": 2048},
            "contract": {"id": "mimo-iq2-xs-v1", "sha256": "c" * 64},
            "workload": {
                "tool": "llama-server",
                "requests": [{"id": "pp512_tg32", "prompt_tokens": 512, "max_tokens": 32}],
                "decoding": {"temperature": 0, "seed": 42, "max_tokens": 32, "stream": True, "greedy": True},
                "scorer": "exact_match_v1",
            },
        }

        # Register 2 incompatible receipts: (1) MXFP4 cross-quantization, (2) IQ2_XS missing exact-prefix reuse.
        mxfp4_receipt = {
            "report_sha256": "f" * 64,
            "reference_role": "stock",
            "report_valid": True,
            "outcome": "completed",
            "provenance": {
                **expected_iq2_spec,
                "model": {"id": "mimo-mxfp4", "quantization": "MXFP4", "pack_manifest_sha256": mxfp4_pack_sha},
            },
            "raw_evidence": {
                "ttft_samples": [120.1, 118.4, 119.0],
                "greedy_parity": {"present": True, "hash": "d" * 64},
                "exact_prefix_reuse": {"verified": True},
            },
        }
        missing_prefix_receipt = {
            "report_sha256": "e" * 64,
            "reference_role": "stock",
            "report_valid": True,
            "outcome": "completed",
            "provenance": expected_iq2_spec,
            "raw_evidence": {
                "ttft_samples": [110.0, 108.5],
                "greedy_parity": {"present": True, "hash": "d" * 64},
                "exact_prefix_reuse": {"verified": False},
            },
        }
        assert _http_json("POST", f"{gw_url}/v1/baselines/register", mxfp4_receipt)[0] == 200
        assert _http_json("POST", f"{gw_url}/v1/baselines/register", missing_prefix_receipt)[0] == 200

        # Reject cross-quantization MXFP4 receipt explicitly.
        st, cross_res = _http_json(
            "POST",
            f"{gw_url}/v1/baselines/resolve",
            {
                "expected_spec": expected_iq2_spec,
                "candidate_id": "cand-1",
                "reference_role": "stock",
                "baseline_report_sha256": mxfp4_receipt["report_sha256"],
            },
        )
        assert st == 200 and cross_res["compatible"] is False
        cross_codes = {m["code"] for m in cross_res["mismatches"]}
        assert "cross_quantization_mismatch" in cross_codes
        assert "model_pack_mismatch" in cross_codes
        assert cross_res["launched_new_measurement"] is True
        shared_req_1 = cross_res["shared_measurement_request"]["shared_request_id"]

        # Reject missing-prefix IQ2_XS receipt AND verify dedup: cand-2 & cand-3 reuse the EXACT SAME shared stock request!
        st2, pref_res = _http_json(
            "POST",
            f"{gw_url}/v1/baselines/resolve",
            {
                "expected_spec": expected_iq2_spec,
                "candidate_id": "cand-2",
                "reference_role": "stock",
                "baseline_report_sha256": missing_prefix_receipt["report_sha256"],
            },
        )
        assert st2 == 200 and pref_res["compatible"] is False
        assert "missing_prefix_evidence" in {m["code"] for m in pref_res["mismatches"]}
        assert pref_res["launched_new_measurement"] is False
        assert pref_res["shared_measurement_request"]["shared_request_id"] == shared_req_1

        st3, cand3_res = _http_json(
            "POST",
            f"{gw_url}/v1/baselines/resolve",
            {"expected_spec": expected_iq2_spec, "candidate_id": "cand-3", "reference_role": "stock"},
        )
        assert st3 == 200 and cand3_res["launched_new_measurement"] is False
        assert cand3_res["shared_measurement_request"]["shared_request_id"] == shared_req_1
        assert cand3_res["shared_measurement_request"]["shared_by_candidates"] == ["cand-1", "cand-2", "cand-3"]

        # Now register the completed valid IQ2_XS stock receipt -> reused without launching stock!
        valid_stock = {
            "report_sha256": "9" * 64,
            "reference_role": "stock",
            "report_valid": True,
            "outcome": "completed",
            "provenance": expected_iq2_spec,
            "raw_evidence": {
                "ttft_samples": [95.2, 94.8, 95.0],
                "greedy_parity": {"present": True, "hash": "d" * 64},
                "exact_prefix_reuse": {"verified": True},
            },
            "metrics": {"decode_rate": 42.5, "ttft": 95.0},
        }
        assert _http_json("POST", f"{gw_url}/v1/baselines/register", valid_stock)[0] == 200
        st4, reused = _http_json(
            "POST",
            f"{gw_url}/v1/baselines/resolve",
            {"expected_spec": expected_iq2_spec, "candidate_id": "cand-4", "reference_role": "stock"},
        )
        assert st4 == 200 and reused["status"] == "reused" and reused["compatible"] is True
        assert reused["launched_new_measurement"] is False
        assert reused["baseline_receipt"]["report_sha256"] == valid_stock["report_sha256"]
        assert reused["comparison_kind"] == "same_pack_stock_parity"

        # Run 3 cross-quantization reference is tracked distinctly from same-pack stock parity.
        st5, run3_ref = _http_json(
            "POST",
            f"{gw_url}/v1/baselines/resolve",
            {"expected_spec": expected_iq2_spec, "candidate_id": "run3-pack-a", "reference_role": "cross_quant_reference"},
        )
        assert st5 == 200 and run3_ref["comparison_kind"] == "cross_quantization"
        assert run3_ref["launched_new_measurement"] is True
        st6, run3_ref_b = _http_json(
            "POST",
            f"{gw_url}/v1/baselines/resolve",
            {"expected_spec": expected_iq2_spec, "candidate_id": "run3-pack-b", "reference_role": "cross_quant_reference"},
        )
        assert st6 == 200 and run3_ref_b["launched_new_measurement"] is False
        assert run3_ref_b["shared_measurement_request"]["shared_request_id"] == run3_ref["shared_measurement_request"]["shared_request_id"]
    finally:
        gw_srv.shutdown()
        gw_srv.server_close()
        target_srv.shutdown()
        target_srv.server_close()


# ---------------------------------------------------------------------------
# 3. #127 + Packaging + General Model Weight Blob Transfer + Correlated Receipts
# ---------------------------------------------------------------------------
def test_issue_127_source_delivery_packaging_model_transfer_and_conflicts(tmp_path):
    target_srv, target_url, target_mb = _start_target_mailbox(tmp_path, "spark-127")
    gw_mgr, gw_srv, gw_url, _ = _start_gateway(
        tmp_path,
        [
            {
                "target_id": "spark-127",
                "team_id": "team-a",
                "profile": "spark-gb10",
                "enabled": True,
                "mailbox_url": target_url,
                "capabilities": {
                    "recipes": ["llama-server-cuda-sm121"],
                    "build_cache_ready": True,
                    "disk_free_bytes": 200 * (1 << 30),
                    "models": {
                        "staged-mimo-iq2": {
                            "ready": True,
                            "readable": True,
                            "pack_manifest_sha256": "7" * 64,
                            "aliases": ["mimo-iq2-xs"],
                        }
                    },
                },
            }
        ],
    )
    try:
        base_handoff = {
            "task_id": "campaign-138",
            "node_id": "deliver_cand_1",
            "run_id": "run-001",
            "candidate_id": "cand-1",
            "delivery_key": "cand-1-key",
            "target_profile": "spark-gb10",
            "source": {
                "base_commit": "12b1c811e915bbe450d81feaf2a429a5f86cb7ed",
                "head_tree": "fdc5f086f04569a844bd5ffd600c4424c9342f8d",
                "patch_sha256": "2" * 64,
                "recipe": "llama-server-cuda-sm121",
            },
            "model": {"id": "staged-mimo-iq2", "quantization": "IQ2_XS", "pack_manifest_sha256": "7" * 64},
            "contract": {"id": "mimo-iq2-xs-v1", "sha256": "c" * 64},
        }

        # Stage 1 custody ACK + idempotent retry + 409 conflict on changed payload (Factory token required).
        assert _http_json("POST", f"{gw_url}/v1/deliveries/source", base_handoff)[0] == 401
        assert _http_json("POST", f"{gw_url}/v1/deliveries/source", base_handoff, token=RSI_TOKEN)[0] == 403
        st1, ack1 = _http_json("POST", f"{gw_url}/v1/deliveries/source", base_handoff, token=FACTORY_TOKEN)
        assert st1 == 200 and ack1["reused"] is False
        req_id = ack1["request_id"]
        assert ack1["custody_receipt"]["candidate_revision"]["head_tree"] == base_handoff["source"]["head_tree"]

        st2, ack2 = _http_json("POST", f"{gw_url}/v1/deliveries/source", base_handoff, token=FACTORY_TOKEN)
        assert st2 == 200 and ack2["reused"] is True and ack2["request_id"] == req_id

        changed = json.loads(json.dumps(base_handoff))
        changed["source"]["head_tree"] = "a" * 40
        st_conflict, body_conflict = _http_json("POST", f"{gw_url}/v1/deliveries/source", changed, token=FACTORY_TOKEN)
        assert st_conflict == 409 and body_conflict["code"] == "delivery_payload_conflict"

        # Now run Stages 2..5 on a NEW non-pre-staged quantized model pack -> verifies Test Target assembly
        # (engine + model weights + benchmark/profiling/test tools) AND missing-only blob upload to target!
        shard1 = tmp_path / "new-quant-00001-of-00002.gguf"
        shard2 = tmp_path / "new-quant-00002-of-00002.gguf"
        shard1.write_bytes(b"GGUF-SHARD-1-PAYLOAD-BYTES" * 128)
        shard2.write_bytes(b"GGUF-SHARD-2-PAYLOAD-BYTES" * 128)
        pack_desc = build_model_pack_descriptor(
            model_id="user-selected-q2-k-s",
            quantization="Q2_K_S",
            pack_files=[shard1, shard2],
        )
        assert pack_desc["delivery_mode"] == "transfer_blobs"
        assert len(pack_desc["members"]) == 2

        new_model_handoff = dict(base_handoff)
        new_model_handoff["delivery_key"] = "cand-2-new-model"
        new_model_handoff["candidate_id"] = "cand-2"
        new_model_handoff["model"] = {
            "id": "user-selected-q2-k-s",
            "quantization": "Q2_K_S",
            "pack_manifest_sha256": pack_desc["pack_manifest_sha256"],
        }
        accepted2 = gw_mgr.deliveries.accept_source_handoff(new_model_handoff)
        req2 = accepted2["request_id"]

        # Open a release-bearing request on target mailbox so /blobs authorization matches real M2 protocol.
        pkg_for_blobs = {
            "schema": "factory.lab-package/1",
            "package_id": accepted2["delivery"]["package_id"],
            "origin": {"task_id": "campaign-138"},
            "contract": {"id": "mimo-iq2-xs-v1", "sha256": "c" * 64, "format": 2, "document": {}},
            "lab_task": {"schema": "factory.lab-task/1", "lab_task_id": "t", "purpose": "p", "contract": {"id": "mimo-iq2-xs-v1"}, "subjects": {}, "arms": {}, "tests": []},
            "subjects": {},
            "release": {
                "digest": "5" * 64,
                "document": {
                    "schema": "factory.release/1",
                    "pack": {
                        "format": "gguf-split",
                        "first": pack_desc["first"],
                        "bytes": pack_desc["total_bytes"],
                        "members": pack_desc["members"],
                    },
                },
            },
        }
        target_mb.open_request(req2, pkg_for_blobs)
        # Pre-seed shard1 in target blob cache to prove missing-only deduplication uploads ONLY shard2!
        target_mb.blobs.put_file(shard1, pack_desc["members"][0]["sha256"])

        def mock_compiler(rec, resolved_recipe):
            assert resolved_recipe["name"] == "llama-server-cuda-sm121"
            return {
                "recipe": resolved_recipe["name"],
                "recipe_sha256": resolved_recipe["sha256"],
                "executable_sha256": "3" * 64,
                "compile_log_sha256": "4" * 64,
                "warm": True,
                "seconds": 3.4,
            }

        assembled = gw_mgr.deliveries.run_compilation_and_assembly(
            req2,
            compiler_fn=mock_compiler,
            model_pack=pack_desc,
            benchmark_tools={"suite": "ifbench", "version": "2026.12"},
            profiling_tools={"tools": ["nsys"], "profiled_pass_separated": True},
            test_tools={"harness": "lab_adapter", "checks": ["smoke_gate", "greedy_parity"]},
        )
        bundle = assembled["target_bundle"]
        assert bundle["assembled_image_digest"].startswith("sha256:")
        assert bundle["container_image"]["inference_engine"]["executable"]["sha256"] == "3" * 64
        assert bundle["container_image"]["benchmark_testing_tools"]["suite"] == "ifbench"
        assert bundle["container_image"]["profiling_tools"]["profiled_pass_separated"] is True
        assert bundle["model_pack"]["mount"] == {"role": "pack", "target": "/pack", "readonly": True}

        # Stage 4: Transfer missing shard2 only to target Spark!
        readiness = gw_mgr.deliveries.ensure_model_readiness(
            req2,
            model_pack=pack_desc,
            target_capabilities=gw_mgr.probe_target("spark-127")["capabilities"],
            transfer_fn=lambda rid, members, paths: gw_mgr.transfer_model_pack_blobs("spark-127", rid, members, paths),
        )
        assert readiness["mode"] == "transferred_blobs"
        assert readiness["reused_shards"] == 1
        assert readiness["uploaded_shards"] == 1
        assert target_mb.blobs.has(pack_desc["members"][1]["sha256"])

        # Stage 5: Separate correlated build and runtime receipts under the same request_id.
        gw_mgr.deliveries.record_runtime_dispatch(req2, target_id="spark-127")
        rt = gw_mgr.deliveries.record_runtime_outcome(
            req2, report_sha256="8" * 64, outcome="completed", valid=True, verdict="pass", summary="All gates passed"
        )
        assert rt["build_image_digest"] == assembled["build_receipt"]["image_digest"]

        st_get, rec_view = _http_json("GET", f"{gw_url}/v1/deliveries/{req2}")
        assert st_get == 200
        for stage_name in ("source_materialization", "compilation", "image_assembly", "model_readiness", "runtime_evaluation"):
            assert rec_view["stages"][stage_name]["status"] == "completed"
        assert rec_view["build_receipt"]["executable_sha256"] == "3" * 64
        assert rec_view["runtime_receipt"]["report_sha256"] == "8" * 64

        # Verify disk headroom failure is attributed to model_readiness (not compilation).
        low_disk_handoff = dict(new_model_handoff, delivery_key="cand-3-low-disk", candidate_id="cand-3")
        req3 = gw_mgr.deliveries.accept_source_handoff(low_disk_handoff)["request_id"]
        with pytest.raises(StageError) as exc_info:
            gw_mgr.deliveries.ensure_model_readiness(
                req3,
                model_pack=pack_desc,
                target_capabilities={"disk_free_bytes": 100, "models": {}},
                transfer_fn=lambda *a: {},
            )
        assert exc_info.value.stage == "model_readiness"
        assert exc_info.value.code == "insufficient_target_disk"
    finally:
        gw_srv.shutdown()
        gw_srv.server_close()
        target_srv.shutdown()
        target_srv.server_close()


# ---------------------------------------------------------------------------
# 4. #135 + /readiness Proxy + /custody Inspection + task_id Comparison + v2 IR
# ---------------------------------------------------------------------------
def test_issue_135_custody_inspection_readiness_proxy_task_comparison_and_v2_ir(tmp_path):
    target_srv, target_url, target_mb = _start_target_mailbox(tmp_path, "spark-135")
    gw_mgr, gw_srv, gw_url, _ = _start_gateway(
        tmp_path,
        [
            {
                "target_id": "spark-135",
                "team_id": "team-a",
                "profile": "spark-gb10",
                "enabled": True,
                "mailbox_url": target_url,
                "capabilities": {
                    "recipes": ["llama-server-cuda-sm121"],
                    "build_cache_ready": True,
                    "models": {
                        "mimo-iq2-xs": {
                            "ready": True,
                            "readable": True,
                            "pack_manifest_sha256": "a" * 64,
                            "aliases": ["iq2_xs"],
                        }
                    },
                },
            }
        ],
    )
    try:
        # 1. Retained historical request sitting on target with readiness hold (waiting_prep / model_not_staged)
        # — never submitted through /v1/experiments (zero Factory recoding needed!).
        hist_req_id = "labreq-ae5c56a5ead3068a987a7fcf"
        hist_pkg = {
            "schema": "factory.lab-package/1",
            "package_id": "labpkg-" + "1" * 32,
            "origin": {"task_id": "hist-mxfp4-task", "node_id": "deliver_1"},
            "contract": {"id": "mimo-mxfp4-v1", "sha256": "c" * 64, "format": 2, "document": {}},
            "lab_task": {
                "schema": "factory.lab-task/1",
                "lab_task_id": "hist-mxfp4-lab",
                "purpose": "acceptance",
                "contract": {"id": "mimo-mxfp4-v1"},
                "subjects": {},
                "arms": {},
                "tests": [],
                "extensions": {"factory.delivery-origin": {"run_id": "run-hist-001"}},
            },
            "subjects": {},
        }
        target_mb.open_request(hist_req_id, hist_pkg)
        target_mb.post(
            hist_req_id,
            "factory",
            "request",
            {"package_id": hist_pkg["package_id"], "lab_task_id": "hist-mxfp4-lab", "purpose": "acceptance", "lab_profile": "spark-gb10"},
            [],
        )
        target_mb.set_delivery_readiness(hist_req_id, False, "model_not_staged")

        # Proxy GET /v1/requests/<id>/readiness works through Gateway!
        st_r, r_body = _http_json("GET", f"{gw_url}/v1/requests/{hist_req_id}/readiness", token=FACTORY_TOKEN)
        assert st_r == 200
        assert r_body["delivery"]["readiness"] == "waiting_prep"
        assert r_body["delivery"]["reason"] == "model_not_staged"

        # Inspect custody without Factory recoding -> surfaces exact origin, last durable event, and missing transition!
        st_c, custody = _http_json("GET", f"{gw_url}/v1/requests/{hist_req_id}/custody")
        assert st_c == 200
        assert custody["origin"]["task_id"] == "hist-mxfp4-task"
        assert custody["origin"]["run_id"] == "run-hist-001"
        assert custody["last_durable_event"]["type"] == "request"
        assert custody["readiness"]["reason"] == "model_not_staged"
        assert "model_not_staged" in custody["missing_next_transition"]

        # 2. Task-ID report comparison (Muk/Saket v2 agreement: 1 engine per package, compare 2 reports sharing task_id).
        cpath_base, _ = _write_contract(
            tmp_path / "c-base.json",
            extra_loop={"engine_id": "eng-stock-01", "candidate_id": "stock-v0", "role": "baseline", "pack_manifest_sha256": "a" * 64},
        )
        cpath_cand, _ = _write_contract(
            tmp_path / "c-cand.json",
            extra_loop={"engine_id": "eng-opt-02", "candidate_id": "cand-v1", "role": "candidate", "pack_manifest_sha256": "a" * 64},
        )
        with Store(gw_mgr.factory_home) as store:
            store.create_task({"task_id": "task-ab-compare", "objective": "Compare 2 reports by task_id", "contract_id": str(cpath_base)})
            lm = LabManager(store, mailbox=RemoteMailbox(gw_url, token=FACTORY_TOKEN, cache=tmp_path / "c1"), route="mailbox")
            agent = LabAgent(target_mb, name="spark-135", kind="operator", profile="spark-gb10")

            # Report 1: baseline
            d1 = lm.draft_task("task-ab-compare", {"candidate": "s1"}, {"s1": {"kind": "stock", "identity": {"name": "s1"}}}, lab_task_id="t-base", purpose="baseline")
            p1 = lm.compose("task-ab-compare", d1["lab_task"])["package_id"]
            r1 = lm.send("task-ab-compare", p1, "k-base")["request_id"]
            agent.accept(r1)
            agent.report(r1, {
                "outcome": "completed",
                "summary": "baseline ok",
                "sections": {"setup": "ok", "results": "ok", "deviations": "none"},
                "results": [
                    {"test_id": "measure", "arm": "candidate", "metric": "decode_rate", "unit": "tokens/s", "value": 40.0, "samples": [40.0]},
                    {"test_id": "measure", "arm": "candidate", "metric": "ttft", "unit": "ms", "value": 100.0, "samples": [100.0]},
                ],
                "checks": [{"test_id": "smoke_gate", "check": "smoke_gate", "arm": "candidate", "verdict": "pass"}],
            })
            assert lm.report("task-ab-compare", r1)["valid"]
            gw_mgr.index.index_request("task-ab-compare", r1)

            # Update contract to candidate metadata and report 2: candidate
            store._db.execute("UPDATE tasks SET contract_id=? WHERE task_id=?", (str(cpath_cand), "task-ab-compare"))
            store._db.commit()
            d2 = lm.draft_task("task-ab-compare", {"candidate": "s2"}, {"s2": {"kind": "stock", "identity": {"name": "s2"}}}, lab_task_id="t-cand", purpose="candidate")
            p2 = lm.compose("task-ab-compare", d2["lab_task"])["package_id"]
            r2 = lm.send("task-ab-compare", p2, "k-cand")["request_id"]
            agent.accept(r2)
            agent.report(r2, {
                "outcome": "completed",
                "summary": "candidate faster",
                "sections": {"setup": "ok", "results": "ok", "deviations": "none"},
                "results": [
                    {"test_id": "measure", "arm": "candidate", "metric": "decode_rate", "unit": "tokens/s", "value": 50.0, "samples": [50.0]},
                    {"test_id": "measure", "arm": "candidate", "metric": "ttft", "unit": "ms", "value": 80.0, "samples": [80.0]},
                ],
                "checks": [{"test_id": "smoke_gate", "check": "smoke_gate", "arm": "candidate", "verdict": "pass"}],
            })
            assert lm.report("task-ab-compare", r2)["valid"]
            gw_mgr.index.index_request("task-ab-compare", r2)

        st_cmp, cmp_body = _http_json("GET", f"{gw_url}/v1/comparisons?task_id=task-ab-compare")
        assert st_cmp == 200
        assert cmp_body["reference"]["engine_id"] == "eng-stock-01"
        assert cmp_body["candidate"]["engine_id"] == "eng-opt-02"
        assert cmp_body["comparison"]["metrics"]["decode_rate"]["speedup"] == 1.25
        assert cmp_body["comparison"]["metrics"]["decode_rate"]["improved"] is True
        assert cmp_body["comparison"]["metrics"]["ttft"]["improved"] is True

        # 3. Forward-compatible factory.lab-package/2 requirement extraction & content-addressed model match!
        v2_pkg = {
            "schema": "factory.lab-package/2",
            "package_id": "labpkg-" + "f" * 32,
            "origin": {"run_id": "run-v2", "task_id": "task-v2", "node_id": "deliver", "candidate_id": "cand-v2", "role": "candidate"},
            "contract": {"id": "mimo-iq2-xs-v1", "sha256": "c" * 64, "document": {}},
            "compiled_engine": {"id": "eng-v2-001", "archive": {"sha256": "1" * 64, "size": 1024}, "builder_receipt": {"sha256": "2" * 64, "size": 256}},
            "lab_task": {
                "lab_profile": "spark-gb10",
                "assembly_recipe_sha256": "3" * 64,
                "model": {"pack_manifest_sha256": "a" * 64, "id": "mimo-iq2-xs"},
                "arms": {},
                "tests": [],
            },
        }
        reqs = llm._extract_package_requirements(v2_pkg)
        assert reqs["profile"] == "spark-gb10"
        assert reqs["models"] == []
        chosen = gw_mgr._select_target_for_package(v2_pkg, check_readiness=True)
        assert chosen == "spark-135"
    finally:
        gw_srv.shutdown()
        gw_srv.server_close()
        target_srv.shutdown()
        target_srv.server_close()


# ---------------------------------------------------------------------------
# 5. Sibling Isolation (#135) + Full Auto-Prepare Model Transfer E2E (#127)
# ---------------------------------------------------------------------------
def test_sibling_isolation_and_auto_prepare_model_pack_transfer(tmp_path):
    target_srv, target_url, target_mb = _start_target_mailbox(tmp_path, "spark-sib")
    gw_mgr, gw_srv, gw_url, _ = _start_gateway(
        tmp_path,
        [
            {
                "target_id": "spark-sib",
                "team_id": "team-a",
                "profile": "spark-gb10",
                "enabled": True,
                "mailbox_url": target_url,
                "capabilities": {
                    "recipes": ["llama-server-cuda-sm121"],
                    "build_cache_ready": True,
                    "disk_free_bytes": 100 * (1 << 30),
                    "models": {
                        "staged-mimo": {
                            "ready": True,
                            "readable": True,
                            "pack_manifest_sha256": "1" * 64,
                        }
                    },
                },
            }
        ],
    )
    try:
        new_shard = tmp_path / "custom-user-model.gguf"
        new_shard.write_bytes(b"CUSTOM-QUANTIZED-MODEL-WEIGHTS" * 256)

        def sibling_compiler(rec, resolved_recipe):
            if rec["candidate_id"] == "sib-2":
                raise RuntimeError("linker defect in candidate sib-2")
            return {
                "recipe": resolved_recipe["name"],
                "recipe_sha256": resolved_recipe["sha256"],
                "executable_sha256": hashlib.sha256(rec["candidate_id"].encode()).hexdigest(),
                "compile_log_sha256": "f" * 64,
                "warm": True,
                "seconds": 2.1,
            }

        # Sibling 1: staged model -> succeeds cleanly.
        res1 = gw_mgr.submit_source_delivery(
            {
                "task_id": "campaign-sib",
                "run_id": "run-sib-1",
                "candidate_id": "sib-1",
                "delivery_key": "sib-1-key",
                "target_profile": "spark-gb10",
                "auto_prepare": True,
                "source": {"base_commit": "1" * 40, "head_tree": "a" * 40, "recipe": "llama-server-cuda-sm121"},
                "model": {"id": "staged-mimo", "pack_manifest_sha256": "1" * 64},
            },
            compiler_fn=sibling_compiler,
        )
        assert res1["model_readiness"]["mode"] == "staged"
        assert res1["delivery"]["stages"]["image_assembly"]["status"] == "completed"

        # Sibling 2: fails at compilation -> isolated failure, does not poison siblings.
        with pytest.raises(StageError) as exc2:
            gw_mgr.submit_source_delivery(
                {
                    "task_id": "campaign-sib",
                    "run_id": "run-sib-1",
                    "candidate_id": "sib-2",
                    "delivery_key": "sib-2-key",
                    "target_profile": "spark-gb10",
                    "auto_prepare": True,
                    "source": {"base_commit": "1" * 40, "head_tree": "b" * 40, "recipe": "llama-server-cuda-sm121"},
                    "model": {"id": "staged-mimo", "pack_manifest_sha256": "1" * 64},
                },
                compiler_fn=sibling_compiler,
            )
        assert exc2.value.stage == "compilation"

        # Sibling 3: brand-new non-pre-staged user model -> auto-opens target request & transfers blob automatically!
        res3 = gw_mgr.submit_source_delivery(
            {
                "task_id": "campaign-sib",
                "run_id": "run-sib-1",
                "candidate_id": "sib-3",
                "delivery_key": "sib-3-key",
                "target_profile": "spark-gb10",
                "auto_prepare": True,
                "source": {"base_commit": "1" * 40, "head_tree": "c" * 40, "recipe": "llama-server-cuda-sm121"},
                "model": {"id": "custom-user-model", "quantization": "Q2_K_S", "pack_files": [str(new_shard)]},
            },
            compiler_fn=sibling_compiler,
        )
        assert res3["model_readiness"]["mode"] == "transferred_blobs"
        assert res3["model_readiness"]["uploaded_shards"] == 1
        shard_sha = hashlib.sha256(new_shard.read_bytes()).hexdigest()
        assert target_mb.blobs.has(shard_sha)

        # Verify GET /v1/deliveries?task_id=campaign-sib shows all 3 siblings with exact distinct stage states!
        st, listed = _http_json("GET", f"{gw_url}/v1/deliveries?task_id=campaign-sib")
        assert st == 200
        by_cand = {row["candidate_id"]: row for row in listed["deliveries"]}
        assert set(by_cand) == {"sib-1", "sib-2", "sib-3"}
        assert by_cand["sib-1"]["stages"]["model_readiness"]["status"] == "completed"
        assert by_cand["sib-2"]["stages"]["compilation"]["status"] == "failed"
        assert by_cand["sib-2"]["stages"]["image_assembly"]["status"] == "pending"
        assert by_cand["sib-3"]["stages"]["model_readiness"]["status"] == "completed"
    finally:
        gw_srv.shutdown()
        gw_srv.server_close()
        target_srv.shutdown()
        target_srv.server_close()


# ---------------------------------------------------------------------------
# 6. Finalized factory.lab-package/2 + factory.compiled-engine/1 + assembly_recipe + factory.pack-manifest/1
# ---------------------------------------------------------------------------
def test_finalized_lab_package_v2_archive_assembly_and_pack_manifest_blobs(tmp_path, offline_oci_export, monkeypatch):
    from jiuwenswarm.factory.lab_packaging import assembly_recipe_definition

    target_srv, target_url, target_mb = _start_target_mailbox(tmp_path, "spark-v2")
    other_srv, other_url, other_mb = _start_target_mailbox(tmp_path, "spark-other-pack")
    profile_srv, profile_url, profile_mb = _start_target_mailbox(tmp_path, "other-profile")

    # Use synthetic ELF headers for the offline archive fixture.
    bin_bytes = _fixture_arm64_elf(b"LLAMA-SERVER-BINARY" * 64)
    lib_bytes = _fixture_arm64_elf(b"LIBGGML-SO" * 64)
    bin_sha = hashlib.sha256(bin_bytes).hexdigest()
    lib_sha = hashlib.sha256(lib_bytes).hexdigest()
    ce_manifest = {
        "schema": "factory.compiled-engine/1",
        "executable": "llama-server",
        # The retained Builder archive names binaries by basename inside the manifest.
        "files": {"llama-server": bin_sha, "libggml.so": lib_sha},
    }
    ce_manifest_bytes = json.dumps(ce_manifest, sort_keys=True).encode("utf-8")
    archive_path = tmp_path / "compiled-engine.tar"
    with tarfile.open(archive_path, "w") as tf:
        for name, data in (
            ("manifest.json", ce_manifest_bytes),
            ("bin/llama-server", bin_bytes),
            ("bin/libggml.so", lib_bytes),
        ):
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    archive_bytes = archive_path.read_bytes()
    archive_sha = hashlib.sha256(archive_bytes).hexdigest()

    builder_receipt_path = tmp_path / "builder-receipt.json"
    builder_receipt_bytes = json.dumps({
        "schema": "factory.builder-receipt/1",
        "archive_sha256": archive_sha,
        "target_platform": "linux/arm64",
    }).encode("utf-8")
    builder_receipt_path.write_bytes(builder_receipt_bytes)
    br_sha = hashlib.sha256(builder_receipt_bytes).hexdigest()

    # Build two model packs: (A) pre-staged hit pack, (B) non-pre-staged miss pack with 2 shards
    staged_manifest_path = tmp_path / "staged-pack-manifest.json"
    staged_shard_bytes = b"STAGED-SHARD-BYTES" * 64
    staged_shard_path = tmp_path / "mimo-iq2-xs.gguf"
    staged_shard_path.write_bytes(staged_shard_bytes)
    staged_shard_sha = hashlib.sha256(staged_shard_bytes).hexdigest()
    target_mb.blobs.put_file(staged_shard_path, staged_shard_sha)
    staged_manifest_bytes = json.dumps({
        "format": "factory.pack-manifest/1",
        "model_id": "mimo-iq2-xs",
        "files": [{"name": staged_shard_path.name, "sha256": staged_shard_sha, "bytes": len(staged_shard_bytes), "role": "shard"}],
    }).encode("utf-8")
    staged_manifest_path.write_bytes(staged_manifest_bytes)
    staged_manifest_sha = hashlib.sha256(staged_manifest_bytes).hexdigest()

    miss_shard1 = tmp_path / "new-pack-00001-of-00002.gguf"
    miss_shard2 = tmp_path / "new-pack-00002-of-00002.gguf"
    miss_shard1.write_bytes(b"MISS-PACK-SHARD-1" * 128)
    miss_shard2.write_bytes(b"MISS-PACK-SHARD-2" * 128)
    miss_s1_sha = hashlib.sha256(miss_shard1.read_bytes()).hexdigest()
    miss_s2_sha = hashlib.sha256(miss_shard2.read_bytes()).hexdigest()
    tokenizer_name = "assets/tokenizer.json"
    tokenizer_path = tmp_path / "new-pack-tokenizer.json"
    tokenizer_bytes = b'{"model":"lab-tokenizer"}'
    tokenizer_path.write_bytes(tokenizer_bytes)
    tokenizer_sha = hashlib.sha256(tokenizer_bytes).hexdigest()
    miss_manifest_path = tmp_path / "miss-pack-manifest.json"
    miss_manifest_bytes = json.dumps({
        "format": "factory.pack-manifest/1",
        "model_id": "mimo-bpw25-new",
        "files": [
            {"name": miss_shard1.name, "sha256": miss_s1_sha, "bytes": miss_shard1.stat().st_size, "role": "shard"},
            {"name": miss_shard2.name, "sha256": miss_s2_sha, "bytes": miss_shard2.stat().st_size, "role": "shard"},
            {"name": tokenizer_name, "sha256": tokenizer_sha, "bytes": len(tokenizer_bytes), "role": "tokenizer"},
        ],
    }).encode("utf-8")
    miss_manifest_path.write_bytes(miss_manifest_bytes)
    miss_manifest_sha = hashlib.sha256(miss_manifest_bytes).hexdigest()

    recipe_def = assembly_recipe_definition("llama-spark-runtime")

    gw_mgr, gw_srv, gw_url, _ = _start_gateway(
        tmp_path,
        [
            {
                "target_id": target_id,
                "team_id": "team-a",
                "profile": profile,
                "enabled": True,
                "mailbox_url": mailbox_url,
                "capabilities": {
                    "recipes": ["llama-spark-runtime", "llama-server-cuda-sm121"],
                    "build_cache_ready": True,
                    "disk_free_bytes": 200 * (1 << 30),
                    "models": {
                        "mimo-iq2-xs": {
                            "ready": True,
                            "readable": True,
                            "pack_manifest_sha256": manifest_sha,
                        }
                    },
                },
            }
            for target_id, profile, mailbox_url, manifest_sha in (
                ("spark-other-pack", "spark-gb10", other_url, miss_manifest_sha),
                ("other-profile", "rtx4090-x86", profile_url, staged_manifest_sha),
                ("spark-v2", "spark-gb10", target_url, staged_manifest_sha),
            )
        ],
    )
    try:
        def make_v2_pkg(
            manifest_sha: str,
            manifest_size: int,
            *,
            include_role: bool = True,
            source_ref: str | None = None,
            recipe_sha: str | None = None,
            contract_profile: str = "spark-gb10",
            contract_model: dict | None = None,
        ):
            arm_obj = {"id": "cand-arm", "args": ["--ctx-size", "4096"], "env": {}}
            if include_role:
                arm_obj["role"] = "candidate"
            model_obj = {"pack_manifest_sha256": manifest_sha, "pack_manifest_size": manifest_size}
            if source_ref:
                model_obj["source_ref"] = source_ref
            contract_doc = {
                "arms": [{"id": "cand-arm", "role": "candidate"}],
                "subject": {"model": {"name": "mimo-iq2-xs"}},
                "target": {"profile": contract_profile},
                "extensions": {"factory.compiled-lab-task": {"model": contract_model or model_obj}},
            }
            contract_sha = hashlib.sha256(canonical(contract_doc).encode("utf-8")).hexdigest()
            return seal_lab_package_v2({
                "schema": "factory.lab-package/2",
                "origin": {
                    "run_id": "run-v2-001",
                    "task_id": "task-v2-001",
                    "node_id": "deliver-1",
                    "candidate_id": "cand-v2-1",
                },
                "contract": {
                    "id": "mimo-iq2-xs-v1",
                    "sha256": contract_sha,
                    "document": contract_doc,
                },
                "compiled_engine": {
                    "archive": {"sha256": archive_sha, "size": len(archive_bytes)},
                    "builder_receipt": {"sha256": br_sha, "size": len(builder_receipt_bytes)},
                },
                "lab_task": {
                    "lab_task_id": "lt-v2-1",
                    "purpose": "acceptance",
                    "lab_profile": "spark-gb10",
                    "assembly_recipe": {"ref": "llama-spark-runtime", "sha256": recipe_sha or recipe_def["sha256"]},
                    "model": model_obj,
                    "arm": arm_obj,
                    "tests": [
                        {
                            "id": "speed_pp512_tg32",
                            "profiled": False,
                            "workload": {"ref": "mimo-pp512-tg32", "sha256": "d" * 64},
                            "benchmark": {"ref": "ifbench-compact", "sha256": "e" * 64},
                            "repeats": 3,
                        }
                    ],
                    "extensions": {},
                },
            })

        intake_url = f"{gw_url}/v1/packages/v2"
        for expected_code, contract_overrides in (
            ("target_profile_mismatch", {"contract_profile": "rtx4090-x86"}),
            ("model_pack_mismatch", {"contract_model": {
                "pack_manifest_sha256": miss_manifest_sha,
                "pack_manifest_size": len(staged_manifest_bytes),
            }}),
        ):
            conflict = make_v2_pkg(staged_manifest_sha, len(staged_manifest_bytes), **contract_overrides)
            status, body = _http_json("POST", intake_url, {"package": conflict}, token=FACTORY_TOKEN)
            assert status == 412, body
            assert body["code"] == expected_code
            assert gw_mgr.deliveries.list_deliveries() == []
            assert target_mb.requests() == other_mb.requests() == profile_mb.requests() == []

        # Case 1: Agent ALREADY holds staged_manifest_sha -> complete hit => ZERO weight bytes transferred!
        # Also test arm.role omitted -> falls back cleanly to contract.document.arms role="candidate".
        pkg_hit = make_v2_pkg(staged_manifest_sha, len(staged_manifest_bytes), include_role=False)
        hit_submission = {"package": pkg_hit, "delivery_key": "v2-hit-key"}
        status, initial = _http_json("POST", intake_url, hit_submission, token=FACTORY_TOKEN)
        assert status == 200, initial
        assert initial["target_id"] == "spark-v2"
        request_id = initial["request_id"]
        assert target_mb.package(request_id) == pkg_hit
        assert other_mb.requests() == profile_mb.requests() == []

        status, retry = _http_json(
            "POST", intake_url, dict(hit_submission, target_id="spark-other-pack"), token=FACTORY_TOKEN,
        )
        assert status == 200, retry
        assert retry["target_id"] == "spark-v2"
        assert retry["request_id"] == request_id
        assert retry["custody_receipt"] == initial["custody_receipt"]
        assert other_mb.requests() == profile_mb.requests() == []

        st_hit, res_hit = _http_json(
            "POST",
            intake_url,
            {
                **hit_submission,
                "auto_prepare": True,
                "archive_path": str(archive_path),
                "builder_receipt_path": str(builder_receipt_path),
                "pack_manifest_path": str(staged_manifest_path),
            },
            token=FACTORY_TOKEN,
        )
        assert st_hit == 200, res_hit
        assert res_hit["engine_id"] == archive_sha
        assert res_hit["custody_receipt"]["role"] == "candidate"
        assert res_hit["assembly_receipt"]["executable"] == {"path": "bin/llama-server", "sha256": bin_sha, "size": len(bin_bytes)}
        assert res_hit["assembly_receipt"]["container_entrypoint"] == "/opt/llamacpp/llama-server"
        assert res_hit["assembly_receipt"]["image_digest"].startswith("sha256:")
        assert res_hit["assembly_receipt"]["admission_decision"] == "admitted"
        _, exports = offline_oci_export
        assert res_hit["assembly_receipt"]["oci_layer_digests"] == exports[0]
        assert Path(res_hit["assembly_receipt"]["oci_layout_dir"], "oci-layout").is_file()
        assert Path(res_hit["assembly_receipt"]["oci_layout_dir"], "index.json").is_file()
        assert res_hit["model_readiness"]["mode"] == "staged"
        assert res_hit["model_readiness"]["transferred_bytes"] == 0

        dispatch_url = f"{intake_url}/{request_id}/dispatch"
        agent_request_id = res_hit["agent_request_id"]
        with monkeypatch.context() as patch:
            patch.setitem(gw_mgr.targets_cfg["spark-v2"], "profile", "rtx4090-x86")
            blocked, failure = _http_json("POST", dispatch_url, {}, token=FACTORY_TOKEN)
        assert blocked == 412, failure
        assert failure["code"] == "target_profile_mismatch"
        assert target_mb.latest(agent_request_id, "request") is None
        assert gw_mgr.deliveries.get(request_id)["stages"]["runtime_evaluation"]["status"] == "pending"
        status, dispatched = _http_json("POST", dispatch_url, {}, token=FACTORY_TOKEN)
        assert status == 200 and dispatched["published"], dispatched
        assert target_mb.latest(agent_request_id, "request") is not None

        # Case 2: The Agent already holds the first shard. Transfer the second shard and tokenizer before publication.
        target_mb.blobs.put_file(miss_shard1, miss_s1_sha)
        pkg_miss = make_v2_pkg(
            miss_manifest_sha,
            len(miss_manifest_bytes),
            source_ref="oci://registry.local/packs/mimo-bpw25",
        )
        st_miss, res_miss = _http_json(
            "POST",
            f"{gw_url}/v1/packages/v2",
            {
                "package": pkg_miss,
                "delivery_key": "v2-miss-key",
                "target_id": "spark-v2",
                "auto_prepare": True,
                "publish": True,
                "archive_path": str(archive_path),
                "builder_receipt_path": str(builder_receipt_path),
                "pack_manifest_path": str(miss_manifest_path),
                "local_shard_paths": {miss_s2_sha: str(miss_shard2), tokenizer_sha: str(tokenizer_path)},
            },
            token=FACTORY_TOKEN,
        )
        assert st_miss == 200, res_miss
        assert res_miss["model_readiness"]["mode"] == "transferred_blobs"
        assert res_miss["model_readiness"]["reused_shards"] == 1
        assert res_miss["model_readiness"]["transferred_bytes"] == miss_shard2.stat().st_size + len(tokenizer_bytes)
        assert target_mb.blobs.has(miss_s2_sha)
        assert target_mb.blobs.has(tokenizer_sha)
        assert res_miss["target_bundle"]["model_pack"]["source_ref"] == "oci://registry.local/packs/mimo-bpw25"
        assert res_miss["target_bundle"]["model_pack"]["mount"] == {"role": "pack", "target": "/pack", "readonly": True}
        assert res_miss["dispatch"]["published"]
        admission = LabAgent(target_mb, profile="spark-gb10").admit(res_miss["agent_request_id"])
        assert admission["decision"] == "admitted", admission["problems"]
        assert (Path(admission["pack"]["view"]) / tokenizer_name).read_bytes() == tokenizer_bytes

        # Case 3: Assembly recipe digest mismatch -> explicit 422 stage failure at image_assembly!
        pkg_bad_recipe = make_v2_pkg(staged_manifest_sha, len(staged_manifest_bytes), recipe_sha="0" * 64)
        st_bad, bad_body = _http_json(
            "POST",
            f"{gw_url}/v1/packages/v2",
            {
                "package": pkg_bad_recipe,
                "delivery_key": "v2-bad-recipe",
                "auto_prepare": True,
                "archive_path": str(archive_path),
                "builder_receipt_path": str(builder_receipt_path),
            },
            token=FACTORY_TOKEN,
        )
        assert st_bad == 422
        assert bad_body["stage"] == "image_assembly"
        assert bad_body["code"] == "assembly_recipe_digest_mismatch"
    finally:
        gw_srv.shutdown()
        gw_srv.server_close()
        for server in (target_srv, other_srv, profile_srv):
            server.shutdown()
            server.server_close()


# ---------------------------------------------------------------------------
# 7. Full v2 Acceptance E2E: Auth -> Custody -> Blob Upload -> Real OCI Assembly ->
#    Gateway Restart -> Conflicting Retry (409) -> Agent Admit/Run/Report ->
#    Manager Report Validation & Separate Correlated Runtime Receipt
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("contract_encoding", ["canonical_object", "raw_snapshot"])
@pytest.mark.parametrize("discord_status", [200, 500])
def test_v2_full_e2e_auth_blobs_oci_restart_conflict_agent_and_report(tmp_path, offline_oci_export, monkeypatch,
                                                                    contract_encoding, discord_status):
    from jiuwenswarm.factory.lab_packaging import assembly_recipe_definition

    target_srv, target_url, target_mb = _start_target_mailbox(tmp_path, "spark-e2e-v2")
    other_srv, other_url, other_mb = _start_target_mailbox(tmp_path, "spark-e2e-second")

    # 1. Prepare realistic compiled_engine.archive, builder_receipt, contract, and model pack.
    bin_bytes = _fixture_arm64_elf(b"LLAMA-SERVER-V2-E2E" * 128)
    lib_bytes = _fixture_arm64_elf(b"LIBLLAMA-V2-E2E" * 64)
    bin_sha = hashlib.sha256(bin_bytes).hexdigest()
    lib_sha = hashlib.sha256(lib_bytes).hexdigest()
    ce_manifest = {
        "schema": "factory.compiled-engine/1",
        "executable": "./bin/llama-server",
        "files": [
            {"path": "bin/llama-server", "sha256": bin_sha, "size": len(bin_bytes)},
            {"path": "lib/libllama.so", "sha256": lib_sha, "size": len(lib_bytes)},
        ],
    }
    ce_manifest_bytes = json.dumps(ce_manifest, sort_keys=True).encode("utf-8")
    archive_path = tmp_path / "cand-a-engine.tar"
    with tarfile.open(archive_path, "w") as tf:
        for name, data in (
            ("manifest.json", ce_manifest_bytes),
            ("bin/llama-server", bin_bytes),
            ("lib/libllama.so", lib_bytes),
        ):
            info = tarfile.TarInfo(name=f"./{name}")
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    archive_bytes = archive_path.read_bytes()
    archive_sha = hashlib.sha256(archive_bytes).hexdigest()

    br_path = tmp_path / "cand-a-builder-receipt.json"
    br_bytes = json.dumps({
        "schema": "factory.builder-receipt/1",
        "archive_sha256": archive_sha,
        "target_platform": "linux/arm64",
    }).encode("utf-8")
    br_path.write_bytes(br_bytes)
    br_sha = hashlib.sha256(br_bytes).hexdigest()

    shard1 = tmp_path / "mimo-v2-00001-of-00002.gguf"
    shard2 = tmp_path / "mimo-v2-00002-of-00002.gguf"
    shard1.write_bytes(b"SHARD-1-WEIGHTS-V2" * 256)
    shard2.write_bytes(b"SHARD-2-WEIGHTS-V2" * 256)
    s1_sha = hashlib.sha256(shard1.read_bytes()).hexdigest()
    s2_sha = hashlib.sha256(shard2.read_bytes()).hexdigest()
    tokenizer = tmp_path / "tokenizer.json"
    tokenizer.write_text('{"fixture": true}')
    tokenizer_sha = hashlib.sha256(tokenizer.read_bytes()).hexdigest()
    pm_path = tmp_path / "pack-manifest.json"
    pm_bytes = json.dumps({
        "format": "factory.pack-manifest/1",
        "model_id": "mimo-v2-iq2-xs",
        "files": [
            {"name": shard1.name, "sha256": s1_sha, "bytes": shard1.stat().st_size, "role": "shard"},
            {"name": shard2.name, "sha256": s2_sha, "bytes": shard2.stat().st_size, "role": "shard"},
            {"name": tokenizer.name, "sha256": tokenizer_sha, "bytes": tokenizer.stat().st_size, "role": "tokenizer"},
        ],
    }).encode("utf-8")
    pm_path.write_bytes(pm_bytes)
    pm_sha = hashlib.sha256(pm_bytes).hexdigest()

    cpath, cpath_sha = _write_contract(tmp_path / "v2-contract.json", contract_id="mimo-v2-acceptance")
    contract_doc = cpath.read_bytes().decode("utf-8")
    # The sender binds the original contract bytes even after canonical transport.
    contract_sha = cpath_sha
    recipe_def = assembly_recipe_definition("llama-spark-runtime")
    expected_contract = json.loads(contract_doc)
    if contract_encoding == "canonical_object":
        expected_contract["workload"]["requests"].append({"id": "unrelated", "input": "another-prompt"})
        contract_doc = expected_contract
        contract_sha = hashlib.sha256(canonical(contract_doc).encode()).hexdigest()

    pkg_a_unsigned = {
        "schema": "factory.lab-package/2",
        "origin": {
            "run_id": "run-e2e-v2-01",
            "task_id": "task-e2e-v2-01",
            "node_id": "deliver-cand-a",
            "candidate_id": "cand-alpha",
        },
        "contract": {
            "id": "mimo-v2-acceptance",
            "sha256": contract_sha,
            "document": contract_doc,
        },
        "compiled_engine": {
            "archive": {"sha256": archive_sha, "size": len(archive_bytes)},
            "builder_receipt": {"sha256": br_sha, "size": len(br_bytes)},
        },
        "lab_task": {
            "lab_task_id": "lt-e2e-v2-01",
            "purpose": "acceptance",
            "lab_profile": "spark-gb10",
            "assembly_recipe": {"ref": "llama-spark-runtime", "sha256": recipe_def["sha256"]},
            "model": {"pack_manifest_sha256": pm_sha, "pack_manifest_size": len(pm_bytes)},
            "arm": {"id": "candidate", "args": ["--ctx-size", "2048"], "env": {"LLAMA_LOG_COLORS": "0"}},
            "tests": [
                {
                    "id": "measure",
                    "profiled": False,
                    "workload": {"ref": "pp512_tg32", "sha256": "d" * 64},
                    "benchmark": {"ref": "llama-bench", "sha256": "e" * 64},
                    "repeats": 3,
                }
            ],
            "extensions": {},
        },
    }
    # Use PR #171's exact full 64-hex `labpkg-<sha256>` package_id convention!
    wire = canonical(pkg_a_unsigned)
    pkg_a = dict(json.loads(wire), package_id="labpkg-" + hashlib.sha256(wire.encode("utf-8")).hexdigest())

    # Pre-seed shard1 on target mailbox to prove missing-only upload negotiates ONLY shard2!
    target_mb.blobs.put_file(shard1, s1_sha)
    target_mb.blobs.put_file(tokenizer, tokenizer_sha)

    gw_mgr, gw_srv, gw_url, cfg_path = _start_gateway(
        tmp_path,
        [
            {
                "target_id": "spark-e2e-v2",
                "team_id": "team-a",
                "profile": "spark-gb10",
                "enabled": True,
                "mailbox_url": target_url,
                "capabilities": {
                    "recipes": ["llama-spark-runtime"],
                    "build_cache_ready": True,
                    "disk_free_bytes": 0,
                    "models": {},
                },
            },
            {"target_id": "spark-e2e-second", "team_id": "team-a", "profile": "spark-gb10",
             "enabled": True, "mailbox_url": other_url},
            {"target_id": "wrong-profile", "team_id": "team-a", "profile": "cpu-linux",
             "enabled": True, "mailbox_url": other_url},
        ],
    )
    discord_url, discord_srv, discord_state = _start_mock_discord({'statuses': [discord_status]})
    hook_file = tmp_path / "discord-webhook.url"
    hook_file.write_text(discord_url, encoding="utf-8")
    config = json.loads(cfg_path.read_text(encoding="utf-8"))
    config["discord"] = {"webhook_url_file": hook_file.name, "allow_local": True}
    cfg_path.write_text(json.dumps(config), encoding="utf-8")
    restarted_srv = None
    try:
        # Step A: Auth enforcement BEFORE any custody write (#4).
        st_noauth, _ = _http_json("POST", f"{gw_url}/v1/packages/v2", {"package": pkg_a, "delivery_key": "k-alpha"})
        assert st_noauth == 401
        st_rsi, _ = _http_json("POST", f"{gw_url}/v1/packages/v2", {"package": pkg_a, "delivery_key": "k-alpha"}, token=RSI_TOKEN)
        assert st_rsi == 403
        assert gw_mgr.deliveries.list_deliveries() == []

        # Step B: Package seal verification (#5) — reject bad package_id, mismatched contract.sha256, missing pack_manifest_size.
        bad_id_pkg = json.loads(json.dumps(pkg_a))
        bad_id_pkg["package_id"] = "labpkg-" + "0" * 32
        assert _http_json("POST", f"{gw_url}/v1/packages/v2", {"package": bad_id_pkg}, token=FACTORY_TOKEN)[0] == 400

        bad_contract_pkg = json.loads(json.dumps(pkg_a))
        bad_contract_pkg["contract"]["sha256"] = "1" * 64
        bad_contract_pkg = seal_lab_package_v2(bad_contract_pkg)
        assert _http_json("POST", f"{gw_url}/v1/packages/v2", {"package": bad_contract_pkg}, token=FACTORY_TOKEN)[0] == 400

        missing_size_pkg = json.loads(json.dumps(pkg_a))
        del missing_size_pkg["lab_task"]["model"]["pack_manifest_size"]
        missing_size_pkg = seal_lab_package_v2(missing_size_pkg)
        assert _http_json("POST", f"{gw_url}/v1/packages/v2", {"package": missing_size_pkg}, token=FACTORY_TOKEN)[0] == 400
        duplicate_tests_pkg = json.loads(json.dumps(pkg_a))
        duplicate_tests_pkg["lab_task"]["tests"] *= 2
        duplicate_tests_pkg = seal_lab_package_v2(duplicate_tests_pkg)
        assert _http_json("POST", f"{gw_url}/v1/packages/v2", {"package": duplicate_tests_pkg}, token=FACTORY_TOKEN)[0] == 400
        status, rejected = _http_json("POST", f"{gw_url}/v1/packages/v2",
                                      {"package": pkg_a, "target_id": "wrong-profile"}, token=FACTORY_TOKEN)
        assert status == 412 and rejected["code"] == "target_profile_mismatch"
        assert gw_mgr.deliveries.list_deliveries() == []

        # Bind the intended target before a retry can arrive during remote staging.
        first_open = threading.Event()
        allow_open = threading.Event()
        original_open = RemoteMailbox.open_request

        def pause_first_open(mailbox, request_id, package):
            if package["package_id"] == pkg_a["package_id"] and not first_open.is_set():
                first_open.set()
                assert allow_open.wait(timeout=10)
            return original_open(mailbox, request_id, package)

        intake_url = f"{gw_url}/v1/packages/v2"
        intake = {"package": pkg_a, "delivery_key": "k-alpha"}
        with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=1) as workers:
            patch.setattr(RemoteMailbox, "open_request", pause_first_open)
            first = workers.submit(_http_json, "POST", intake_url, dict(intake, target_id="spark-e2e-v2"),
                                   token=FACTORY_TOKEN)
            try:
                assert first_open.wait(timeout=10)
                retry_status, retry_custody = _http_json("POST", intake_url, dict(intake, target_id="spark-e2e-second"),
                                                         token=FACTORY_TOKEN)
                assert retry_status == 200 and retry_custody["target_id"] == "spark-e2e-v2"
            finally:
                allow_open.set()
            st_cust, cust = first.result()
        assert st_cust == 200
        req_id = cust["request_id"]
        assert retry_custody["custody_receipt"] == cust["custody_receipt"]
        with pytest.raises(ValueError, match="Unknown lab request"):
            other_mb.package(req_id)
        assert cust["target_id"] == "spark-e2e-v2"
        assert cust["engine_id"] == archive_sha
        # Stages must NOT claim completion before blobs arrive!
        assert cust["delivery"]["stages"]["source_materialization"]["status"] == "awaiting_blobs"
        assert cust["delivery"]["stages"]["compilation"]["status"] == "pending"
        assert cust["delivery"]["stages"]["image_assembly"]["status"] == "pending"

        # Step D: Factory immediately negotiates & uploads declared blobs through the Gateway (#1) — 200, NOT 404!
        factory_mb = RemoteMailbox(gw_url, token=FACTORY_TOKEN, cache=tmp_path / "factory-sender-cache")
        initial_descs = [
            {"name": "compiled-engine.tar", "sha256": archive_sha, "size": len(archive_bytes)},
            {"name": "builder-receipt.json", "sha256": br_sha, "size": len(br_bytes)},
            {"name": "pack-manifest.json", "sha256": pm_sha, "size": len(pm_bytes)},
        ]
        missing_initial = factory_mb.blobs_missing(req_id, initial_descs)
        assert {m["sha256"] for m in missing_initial} == {archive_sha, br_sha, pm_sha}
        factory_mb.blob_upload(req_id, initial_descs[0], archive_path)
        factory_mb.blob_upload(req_id, initial_descs[1], br_path)
        factory_mb.blob_upload(req_id, initial_descs[2], pm_path)

        # Once pack-manifest.json is uploaded, its shards are dynamically authorized on /blobs!
        shard_descs = [
            {"name": shard1.name, "sha256": s1_sha, "size": shard1.stat().st_size},
            {"name": shard2.name, "sha256": s2_sha, "size": shard2.stat().st_size},
        ]
        missing_shards = factory_mb.blobs_missing(req_id, shard_descs)
        # shard1 was pre-seeded on target, so ONLY shard2 is missing!
        assert [m["sha256"] for m in missing_shards] == [s2_sha]
        factory_mb.blob_upload(req_id, shard_descs[1], shard2)
        assert factory_mb.blobs_missing(req_id, shard_descs) == []

        # Concurrent retries share one completed assembly receipt.
        assert _http_json("POST", f"{gw_url}/v1/packages/v2/{req_id}/assemble", {})[0] == 401
        assembly_url = f"{gw_url}/v1/packages/v2/{req_id}/assemble"
        with ThreadPoolExecutor(max_workers=2) as workers:
            sends = [workers.submit(_http_json, "POST", assembly_url, {}, token=FACTORY_TOKEN) for _ in range(2)]
            responses = [send.result() for send in sends]
        assert [status for status, _ in responses] == [200, 200], responses
        asm, replay = sorted((body for _, body in responses), key=lambda body: body["reused"])
        assert (asm["reused"], replay["reused"]) == (False, True)
        asm_receipt = asm["assembly_receipt"]
        assert replay["assembly_receipt"] == asm_receipt
        agent_req_id = asm["agent_request_id"]
        assert agent_req_id and agent_req_id != req_id
        assert asm_receipt["image_digest"].startswith("sha256:")
        assert asm_receipt["oci_config_digest"].startswith("sha256:")
        assert asm_receipt["runtime_base"] == recipe_def["spec"]["runtime_base"]
        base_digest, exports = offline_oci_export
        assert len(exports) == 1
        assert asm_receipt["oci_layer_digests"] == exports[0]
        assert asm_receipt["oci_layer_digests"][0] == base_digest
        assert target_mb.blobs.has(base_digest.removeprefix("sha256:"))
        assert asm_receipt["admission_decision"] == "admitted"
        assert asm["model_readiness"]["mode"] == "staged"
        assert asm["model_readiness"]["transferred_bytes"] == 0
        manager_blobs = gw_mgr.factory_home / "lab-blobs" / "sha256"
        assert not (manager_blobs / s1_sha).exists()
        assert not (manager_blobs / s2_sha).exists()
        assert Path(asm_receipt["oci_layout_dir"], "oci-layout").is_file()
        assert Path(asm_receipt["oci_layout_dir"], "index.json").is_file()
        # Now source_materialization, compilation, image_assembly, and model_readiness are completed!
        for stage_name in ("source_materialization", "compilation", "image_assembly", "model_readiness"):
            assert asm["delivery"]["stages"][stage_name]["status"] == "completed"
        assert asm["delivery"]["stages"]["runtime_evaluation"]["status"] == "pending"

        # Step F: Restart Gateway and test conflicting retry (same request_id + new delivery_key + changed candidate -> 409) (#3).
        gw_srv.shutdown()
        gw_srv.server_close()

        restarted_mgr = llm.NSparkLabManager(cfg_path)
        restarted_srv = ThreadingHTTPServer(("127.0.0.1", 0), llm.make_handler(restarted_mgr))
        restarted_url = f"http://127.0.0.1:{restarted_srv.server_address[1]}"
        threading.Thread(target=restarted_srv.serve_forever, daemon=True).start()

        pkg_b = json.loads(json.dumps(pkg_a))
        pkg_b["origin"]["candidate_id"] = "cand-beta-conflict"
        pkg_b = seal_lab_package_v2(pkg_b)

        # New delivery_key + existing request_id + different candidate -> MUST return 409 and preserve original!
        st_409_a, body_409_a = _http_json(
            "POST",
            f"{restarted_url}/v1/packages/v2",
            {"package": pkg_b, "delivery_key": "k-beta-new-key", "request_id": req_id},
            token=FACTORY_TOKEN,
        )
        assert st_409_a == 409
        assert body_409_a["code"] == "delivery_payload_conflict"

        # Same delivery_key + different candidate -> ALSO 409!
        st_409_b, body_409_b = _http_json(
            "POST",
            f"{restarted_url}/v1/packages/v2",
            {"package": pkg_b, "delivery_key": "k-alpha"},
            token=FACTORY_TOKEN,
        )
        assert st_409_b == 409

        # Identical retry after restart -> 200 with original custody receipt preserved!
        st_idem, idem = _http_json(
            "POST",
            f"{restarted_url}/v1/packages/v2",
            {"package": pkg_a, "delivery_key": "k-alpha", "request_id": req_id},
            token=FACTORY_TOKEN,
        )
        assert st_idem == 200
        assert idem["reused"] is True
        assert idem["custody_receipt"] == cust["custody_receipt"]
        st_get, preserved = _http_json("GET", f"{restarted_url}/v1/deliveries/{req_id}")
        assert st_get == 200
        assert preserved["candidate_id"] == "cand-alpha"
        assert preserved["assembly_receipt"]["image_digest"] == asm_receipt["image_digest"]
        st_reasm, reasm = _http_json(
            "POST", f"{restarted_url}/v1/packages/v2/{req_id}/assemble", {}, token=FACTORY_TOKEN,
        )
        assert st_reasm == 200, reasm
        assert reasm["reused"] is True
        assert reasm["agent_request_id"] == agent_req_id
        assert reasm["assembly_receipt"] == asm_receipt
        assert len(exports) == 1

        # A previously ready pack must still be complete before the Agent request is published.
        dispatch_url = f"{restarted_url}/v1/packages/v2/{req_id}/dispatch"
        missing = target_mb.blobs.path(s2_sha)
        saved = tmp_path / "temporarily-unavailable-shard"
        missing.rename(saved)
        try:
            blocked, failure = _http_json("POST", dispatch_url, {}, token=FACTORY_TOKEN)
            assert blocked == 422 and failure["code"] == "target_release_blobs_missing"
            assert target_mb.latest(agent_req_id, "request") is None
        finally:
            saved.rename(missing)

        # A lost publication response must reconcile with the exact committed request.
        original_post = RemoteMailbox.post

        def post_then_disconnect(mailbox, request_id, sender, kind, body=None, files=()):
            result = original_post(mailbox, request_id, sender, kind, body, files)
            if request_id == agent_req_id and sender == "factory" and kind == "request":
                raise RemoteError("simulated lost publication response")
            return result

        with monkeypatch.context() as patch:
            patch.setattr(RemoteMailbox, "post", post_then_disconnect)
            st_disp, disp = _http_json("POST", dispatch_url, {}, token=FACTORY_TOKEN)
        assert st_disp == 200
        assert disp["published"] is True
        assert disp["delivery"]["stages"]["runtime_evaluation"]["status"] == "running"

        agent_cache = tmp_path / "agent-blob-cache"
        agent_state = tmp_path / "agent-state" if hasattr(os, "O_DIRECTORY") else None
        agent = LabAgent(target_mb, name="spark-e2e-v2", kind="operator", profile="spark-gb10", cache=agent_cache, state=agent_state)
        inbox_ids = [row["request_id"] for row in agent.inbox()]
        assert agent_req_id in inbox_ids
        assert req_id not in inbox_ids  # Raw unassembled intake request is never exposed to Agent inbox.

        admission = agent.admit(agent_req_id, verify=True)
        assert admission["decision"] == "admitted"
        assert admission["image"]["manifest_digest"] == asm_receipt["image_digest"]
        assert admission["executable_sha256"] == bin_sha
        assert Path(admission["pack"]["view"], shard1.name).is_file()
        assert Path(admission["pack"]["view"], shard2.name).is_file()
        assert Path(admission["pack"]["view"], tokenizer.name).is_file()

        # Verify Agent can materialize a real loadable OCI Image Layout view for `docker load`!
        exec_pkg = target_mb.package(agent_req_id)
        assert exec_pkg["contract"]["document"] == expected_contract
        assert exec_pkg["contract"]["sha256"] == contract_sha
        handed_off = exec_pkg["lab_task"]
        assert handed_off["tests"][0]["requests"] == ["pp512_tg32"]
        assert handed_off["tests"][0]["measure"] == ["decode_rate", "ttft"]
        assert handed_off["extensions"]["factory.lab-package-v2"]["tests"] == pkg_a["lab_task"]["tests"]
        agent_oci_view = release_mod.oci_view(agent.blob_store(), exec_pkg["release"]["document"]["engine"], "agent-load-check")
        assert (agent_oci_view / "oci-layout").is_file()
        assert (agent_oci_view / "index.json").is_file()
        assert (agent_oci_view / "blobs" / "sha256" / base_digest.removeprefix("sha256:")).is_file()

        supporting = tmp_path / "measurement-notes.txt"
        supporting.write_text("A sealed measurement attachment.\n", encoding="utf-8")
        agent.accept(agent_req_id, note="admitted real OCI v2 image")
        agent.report(agent_req_id, {
            "outcome": "completed",
            "summary": "v2 OCI candidate evaluated cleanly",
            "sections": {"setup": "spark-gb10 oci", "results": "decode 52.4 tok/s", "deviations": "none"},
            "results": [
                {"test_id": "measure", "arm": "candidate", "metric": "decode_rate", "unit": "tokens/s", "value": 52.4, "samples": [52.1, 52.4, 52.7]},
                {"test_id": "measure", "arm": "candidate", "metric": "ttft", "unit": "ms", "value": 84.2, "samples": [83.9, 84.2, 84.5]},
            ],
            "checks": [],
        }, files={supporting.name: supporting})

        reader = runpy.run_path(str(
            REPO_ROOT / "packages/software-factory-rsi/integrations/m2/trace.py"
        ))
        factory_home = restarted_mgr.factory_home.resolve()
        factory_task = pkg_a["origin"]["task_id"]
        prior = reader["observe_reports"](factory_home, None, 0, 0, [])
        assert all(row["observation_id"] != agent_req_id + ":report" for row in prior["rows"])

        # Step H: Manager collects, validates report, indexes SQLite measurements, and emits separate correlated runtime_receipt!
        st_col, col = _http_json("POST", f"{restarted_url}/v1/packages/v2/{req_id}/collect", {}, token=FACTORY_TOKEN)
        assert st_col == 200
        assert col["reported"] is True
        assert col["valid"] is True
        assert col["problems"] == []
        assert col["verdict"] == "pass"
        assert col["indexed_measurements"] == 2

        rt_receipt = col["runtime_receipt"]
        assert rt_receipt["schema"] == "factory.lab-runtime-receipt/1"
        assert rt_receipt["request_id"] == req_id
        assert rt_receipt["agent_request_id"] == agent_req_id
        assert rt_receipt["build_image_digest"] == asm_receipt["image_digest"]
        assert rt_receipt["release_digest"] == asm_receipt["release_digest"]
        assert rt_receipt["report_sha256"] == col["report_sha256"]
        assert rt_receipt["valid"] is True

        # The observer reads the real Manager artifacts without inventing a
        # scheduler request or using a Lab stage as a Factory terminal decision.
        observed = reader["observe_reports"](
            factory_home, None, prior["task_cursor"], prior["report_cursor"], [],
        )
        [packet] = [row["packet"] for row in observed["rows"]
                    if row["observation_id"] == agent_req_id + ":report"]
        assert packet["artifact"]["sha256"] == rt_receipt["report_sha256"]
        assert packet["release_digest"] == packet["admitted_release_digest"] == rt_receipt["release_digest"]
        assert packet["request_id"] == agent_req_id
        assert packet["package_id"] == exec_pkg["package_id"]
        assert packet["contract_sha256"] == contract_sha and packet["report_status"] == "valid"
        replay = reader["observe_reports"](
            factory_home, None, observed["task_cursor"], observed["report_cursor"], [],
        )
        assert replay["rows"] == []
        retry = reader["observe_reports"](
            factory_home, None, replay["task_cursor"], replay["report_cursor"],
            [(factory_task, agent_req_id + ":report")],
        )
        assert [row["packet"] for row in retry["rows"]] == [packet]
        trace = reader["trace_run"](factory_home, packet["run_id"], verify_files=True)
        assert trace["finished"] is False
        [delivery] = trace["requests"]
        assert packet["attachment_count"] == 1
        assert delivery["compiled_delivery"] is True and delivery["v2_request_id"] == req_id
        assert delivery["engine_id"] == archive_sha
        [attachment] = delivery["report"]["files"]
        assert attachment["name"] == supporting.name and attachment["verification"] == "sha256"
        assert attachment["sha256"] == hashlib.sha256(supporting.read_bytes()).hexdigest()
        assert delivery["request_id"] == agent_req_id
        assert delivery["report"]["artifact"]["sha256"] == rt_receipt["report_sha256"]
        assert [row["value"] for row in delivery["report"]["results"]] == [52.4, 84.2]

        from jiuwenswarm.factory.cockpit_adapters import FactoryLoopAdapter, LabBridgeAdapter

        factory = FactoryLoopAdapter(extra_store_dirs=[factory_home])
        detail = LabBridgeAdapter(manager_url="").get_request_detail(agent_req_id, factory_adapter=factory)
        assert detail["custody_available"] is True and detail["valid"] is True
        assert detail["report_sha256"] == packet["artifact"]["sha256"]
        assert detail["report"]["results"][0]["value"] == 52.4
        assert detail["package"]["lab_task"]["extensions"]["factory.lab-package-v2"]["engine_id"] == archive_sha
        with reader["snapshot_db"](factory_home, "rsi-compiled-verification-") as db:
            rows = db.execute(
                'SELECT kind, obs_id, "values", source_artifacts FROM observations WHERE task_id=?', (factory_task,),
            )
            for row in rows:
                assert row["kind"] != "lab_request"
                if row["obs_id"] != agent_req_id + ":report":
                    continue
                values = json.loads(row["values"])
                reader_trace = reader["Trace"](db, factory_home, factory_task, True)
                altered = dict(row, values=json.dumps(dict(values, report_sha256="0" * 64)))
                with pytest.raises(ValueError, match="differs from the Manager validation"):
                    reader_trace.compiled_request(altered)
                altered = dict(row, values=json.dumps(dict(values, v2_request_id=agent_req_id)))
                with pytest.raises(ValueError, match="compiled delivery identity"):
                    reader_trace.compiled_request(altered)

        from jiuwenswarm.factory import final_binding, lab_compiled_delivery

        task_id, node_id = pkg_a["origin"]["task_id"], pkg_a["origin"]["node_id"]
        binding = dict(node_id=node_id, digest="dispatch", final_digest="final")
        monkeypatch.setattr(final_binding, "frozen_binding", lambda *_: binding)
        monkeypatch.setattr(final_binding, "require_binding_current", lambda *_: None)
        custody = dict(kind="lab_compiled_custody", obs_id=req_id + ":request",
                       values=dict(request_id=req_id, delivery=dict(node_id=node_id, dispatch="dispatch",
                                                                   final_digest="final", custody=True)),
                       source_artifacts=["lab-package:" + pkg_a["package_id"]])
        with Store(restarted_mgr.factory_home) as store:
            task = store.get_task(task_id)
            node = {"node_id": node_id}
            report_id = agent_req_id + ":report"
            checked = lab_compiled_delivery.checked_report(store, task, node, custody, pkg_a, report_id)
            assert checked["agent_request_id"] == agent_req_id
            assert checked["evidence_ids"] == [report_id]
            assert checked["release_digest"] == rt_receipt["release_digest"]
            assert checked["report_sha256"] == col["report_sha256"]
            other_custody = dict(custody, obs_id="other:request", values=dict(custody["values"], request_id="other"))
            with pytest.raises(ValueError, match="current request and engine"):
                lab_compiled_delivery.checked_report(store, task, node, other_custody, pkg_a, report_id)

        repeat_status, repeat = _http_json("POST", dispatch_url, {}, token=FACTORY_TOKEN)
        assert repeat_status == 200 and repeat["agent_request_id"] == agent_req_id
        missing.rename(saved)
        try:
            retry_asm_status, retry_asm = _http_json(
                "POST", f"{restarted_url}/v1/packages/v2/{req_id}/assemble", {}, token=FACTORY_TOKEN,
            )
        finally:
            saved.rename(missing)
        assert retry_asm_status == 200 and retry_asm["assembly_receipt"] == asm_receipt
        assert retry_asm["delivery"]["current_stage"] == "runtime_evaluation"
        publications = [message for message in target_mb.thread(agent_req_id)["messages"] if message["type"] == "request"]
        assert len(publications) == 1
        st_final, final_deliv = _http_json("GET", f"{restarted_url}/v1/deliveries/{req_id}")
        assert st_final == 200
        for stage_name in ("source_materialization", "compilation", "image_assembly", "model_readiness", "runtime_evaluation"):
            assert final_deliv["stages"][stage_name]["status"] == "completed"
        assert final_deliv["assembly_receipt"]["image_digest"] == rt_receipt["build_image_digest"]
        assert final_deliv["runtime_receipt"] == rt_receipt

        # Verify SQLite MeasurementIndex carries v2 engine_id, candidate_id, role, and pack_manifest_sha256!
        st_meas, meas = _http_json("GET", f"{restarted_url}/v1/measurements?task_id=task-e2e-v2-01")
        assert st_meas == 200
        assert meas["count"] == 2
        assert all(r["engine_id"] == archive_sha for r in meas["measurements"])
        assert all(r["candidate_id"] == "cand-alpha" for r in meas["measurements"])
        assert all(r["role"] == "candidate" for r in meas["measurements"])
        assert all(r["pack_manifest_sha256"] == pm_sha for r in meas["measurements"])

        # Collection persists notification intent; only the independent worker sends it.
        notification = col["discord_notification"]
        assert notification["status"] == "pending"
        assert notification["request_id"] == agent_req_id
        assert notification["report_sha256"] == col["report_sha256"]
        assert "SUPER_SECRET_TOKEN_XYZ" not in json.dumps(col)
        assert discord_state["received"] == []
        sent = restarted_mgr.discord_outbox.process_pending()
        assert sent[0]["status"] == ("sent" if discord_status == 200 else "failed")
        assert len(discord_state["received"]) == 1
        posted = discord_state["received"][0]
        payload, attachment = _parse_multipart(posted["content_type"], posted["body"])
        embed = payload["embeds"][0]
        assert "PASS" in embed["title"]
        fields = {f["name"]: f["value"] for f in embed["fields"]}
        assert fields["Report Valid"] == "true"
        assert fields["Contract"] == "`mimo-v2-acceptance`"
        assert agent_req_id in fields["Request ID"]
        assert "52.4" in fields["Key Metrics"]
        assert "run-e2e-v2-01" in fields["Lineage"]
        assert attachment and b"decode_rate" in attachment[1]

        # A failed webhook can be retried; a successful one is not duplicated.
        st_again, again = _http_json("POST", f"{restarted_url}/v1/packages/v2/{req_id}/collect", {}, token=FACTORY_TOKEN)
        assert st_again == 200
        assert again["discord_notification"]["status"] == ("sent" if discord_status == 200 else "pending")
        recovered_mgr = llm.NSparkLabManager(cfg_path)
        recovered_mgr.discord_outbox.process_pending(now=time.time() + 10)
        expected_posts = 1 if discord_status == 200 else 2
        assert len(discord_state["received"]) == expected_posts
        recovered = recovered_mgr.collect_v2_delivery(req_id)
        assert recovered["discord_notification"]["status"] == "sent"
        assert recovered["valid"] and recovered["indexed_measurements"] == 2

        # The operator CLI shares the Manager ledger, including after a restart.
        from jiuwenswarm.factory.lab_discord import main as discord_cli_main
        assert discord_cli_main([
            "--home", str(recovered_mgr.factory_home), "--task-id", "task-e2e-v2-01",
            "--request-id", agent_req_id, "--webhook-file", str(hook_file), "--allow-local",
        ]) == 0
        assert len(discord_state["received"]) == expected_posts
    finally:
        other_srv.shutdown()
        other_srv.server_close()
        discord_srv.shutdown()
        discord_srv.server_close()
        if restarted_srv is not None:
            restarted_srv.shutdown()
            restarted_srv.server_close()
        else:
            gw_srv.shutdown()
            gw_srv.server_close()
        target_srv.shutdown()
        target_srv.server_close()


def test_profile_route_is_factory_only_and_rejects_packet_overrides(tmp_path):
    target, target_url, _ = _start_target_mailbox(tmp_path, "profile-lab")
    _, gateway, url, _ = _start_gateway(tmp_path, [
        dict(target_id="profile-lab", team_id="team-a", profile="bluezone-sm89",
             enabled=True, mailbox_url=target_url)])
    try:
        route = url + "/v1/kernel-profiles"
        assert _http_json("POST", route, {})[0] == 401
        assert _http_json("POST", route, {}, token=RSI_TOKEN)[0] == 403
        assert _http_json("POST", route, {"rank": ["a"]}, token=FACTORY_TOKEN)[0] == 400
        pkg = {"lab_task": {"extensions": {"factory.kernel-profile": {}}}}
        rid = "labreq-" + "0" * 24
        assert _http_json("PUT", f"{url}/v1/requests/{rid}/package", pkg, token=FACTORY_TOKEN)[0] == 400
    finally:
        for server in (gateway, target):
            server.shutdown()
            server.server_close()
