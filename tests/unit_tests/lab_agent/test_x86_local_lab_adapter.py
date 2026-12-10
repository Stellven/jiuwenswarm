"""Native x86 Lab custody and subprocess tests with a mock llama-server protocol."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from deploy.lab_agent import activation_parity_prefix as paired
from deploy.lab_agent import spark_command_adapter as adapter
from jiuwenswarm.factory import release
from jiuwenswarm.factory.blobstore import BlobStore
from jiuwenswarm.factory.lab_agent import LabAgent
from jiuwenswarm.factory.lab_mailbox import Mailbox, canonical
from jiuwenswarm.factory.lab_manager import LabManager, return_problems, verdict_of
from jiuwenswarm.factory.lab_packaging import SourceDeliveryPipeline, assembly_recipe_definition
from jiuwenswarm.factory.native_cpu_engine import bundle
from jiuwenswarm.factory.store import Store
from tests.unit_tests.lab_agent.test_activation_parity_prefix_141 import GATE, MARKER, REQUEST, campaign
from tests.unit_tests.lab_agent.test_warmed_promotion_206 import promotion


MOCK_SERVER = """
import json
import os
from pathlib import Path
import signal
import sys
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

args = sys.argv[1:]
gate = os.environ.get({gate!r})
assert Path(args[args.index('-m') + 1]).read_bytes().startswith(b'GGUF')
assert args[args.index('--host') + 1] == '127.0.0.1'
assert args.count('-lv') == 1 and not any(arg.startswith('--verbosity') for arg in args)
assert args[args.index('-lv') + 1] == '3'
port = int(args[args.index('--port') + 1])
assert port not in (5175, 19220)
print('started', os.getpid(), 'gate', gate, flush=True)
if gate == '1' and os.environ.get('TEST_NATIVE_STARTUP_MARKER'):
    print({marker!r}, file=sys.stderr, flush=True)
def stop(*_args):
    print('terminated', os.getpid(), file=sys.stderr, flush=True)
    sys.exit(0)

signal.signal(signal.SIGTERM, stop)

class Handler(BaseHTTPRequestHandler):
    cached = 0

    def reply(self, obj):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps(obj).encode())

    def do_GET(self):
        self.reply({{'status': 'ok'}})

    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        if self.path == '/tokenize':
            self.reply({{'tokens': list(range(1, len(payload['content'].split()) + 1))}})
        elif self.path == '/slots/0?action=erase':
            assert Path(args[args.index('--slot-save-path') + 1]).is_dir()
            self.reply({{'id_slot': 0, 'n_erased': Handler.cached}})
            Handler.cached = 0
        elif self.path == '/completion':
            assert payload['cache_prompt'] is True
            if '--warmup' in args:
                assert payload['n_predict'] >= 128
                assert args[args.index('-c') + 1] == '4096'
            if gate == '1' and not os.environ.get('TEST_NATIVE_STARTUP_MARKER'):
                print({marker!r}, file=sys.stderr, flush=True)
                if os.environ.get('TEST_NATIVE_HTTP_FAILURE'):
                    self.send_error(500)
                    return
            count = len(payload['prompt'])
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.end_headers()
            for token in (40, 41):
                self.emit(tokens=[token], content='t')
                time.sleep(0.001)
            self.emit(stop=True, id_slot=0, tokens_predicted=2, tokens_evaluated=count,
                      timings={{'cache_n': Handler.cached, 'prompt_per_second': 100}})
            Handler.cached = count
        else:
            self.send_error(404)

    def emit(self, **obj):
        self.wfile.write(('data: ' + json.dumps(obj) + '\\n\\n').encode())
        self.wfile.flush()

HTTPServer(('127.0.0.1', port), Handler).serve_forever()
"""


def sha(data):
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def native_delivery(promotion, tmp_path, monkeypatch):
    package, _, work = promotion
    contract = package["contract"]["document"]
    contract["target"]["profile"] = "x86-64-cpu"
    contract["limits"]["gpu_launches"] = 5
    contract["correctness"]["reference"] = {"arm": "stock"}
    contract["correctness"]["checks"].append(
        dict(id="source_prepared", does="Prepare candidate source in the scheduler.", applies_to=["variant"])
    )
    source = dict(commit="a" * 40, tree="b" * 40)
    binaries = tmp_path / "build"
    binaries.mkdir()
    script = f"#!{sys.executable}\n" + MOCK_SERVER.format(gate=GATE, marker=MARKER)
    stock = tmp_path / "stock-llama-server"
    candidate = binaries / "llama-server"
    library = binaries / "libfixture.so"
    library.write_bytes(b"mock runtime companion")
    stock.write_text(script)
    candidate.write_text(script.replace("args = sys.argv[1:]",
                                        "assert Path(__file__).with_name('libfixture.so').is_file()\nargs = sys.argv[1:]"))
    stock.chmod(0o700)
    candidate.chmod(0o700)
    stock_sha, candidate_sha = (sha(path.read_bytes()) for path in (stock, candidate))
    extension = contract["extensions"][paired.EXTENSION]
    extension["baseline_image_id"] = "sha256:" + stock_sha
    pack_manifest = tmp_path / "pack-manifest.json"
    model = tmp_path / "model.gguf"
    pack_manifest.write_text(canonical(dict(format="factory.pack-manifest/1", files=[
        dict(name=model.name, bytes=model.stat().st_size, sha256=sha(model.read_bytes())),
    ])))
    pack, _ = release.pack_section(manifest=pack_manifest, parts=False)
    extension["pack_sha256"] = release.pack_identity(pack)["sha256"]
    contract_path = tmp_path / "contract.json"
    contract_path.write_text(json.dumps(contract))
    digest = sha(contract_path.read_bytes())
    recipe = assembly_recipe_definition("llama-cpu-runtime")
    task = dict(
        lab_task_id="native-eval", purpose=contract["purpose"], lab_profile="x86-64-cpu",
        assembly_recipe={key: recipe[key] for key in ("ref", "sha256")},
        model=dict(pack_manifest_sha256=sha(pack_manifest.read_bytes()), pack_manifest_size=pack_manifest.stat().st_size),
        arm=dict(id="variant", args=["-m", "{pack}/model.gguf", "-np", "1", "-c", "2048",
                                     "--no-warmup", "--no-slots", "--n-cpu-moe=4", "-ngl", "99", "--verbosity=4"],
                 env={GATE: "1"}),
        tests=[dict(id=test, profiled=False, repeats=1, workload=dict(ref="prompt", sha256="c" * 64),
                    benchmark=dict(ref="paired", sha256="d" * 64))
               for test in (*sorted(paired.CHECKS), "paired")],
    )
    record = dict(status="success", source=source, target="x86-64-cpu", platform="linux/amd64", flags=[],
                  toolchain={}, executable=dict(path=str(candidate), sha256=candidate_sha),
                  runtime_files={"llama-server": candidate_sha, library.name: sha(library.read_bytes())})
    archive = bundle(record, binaries)
    with Store(tmp_path / "factory") as store:
        store.create_task(dict(task_id="native", objective=contract["purpose"], contract_id=str(contract_path)))
        attempt = store.create_attempt("native", dict(kind="build", idem_key="native", fingerprint="native",
                                                      request=dict(target="x86-64-cpu", build_target="llama-server",
                                                                   source=source)))
        attempt_id = attempt["attempt_id"]
        archive_id, receipt_id = attempt_id + ":compiled-engine", attempt_id + ":receipt"
        blob = store.put_artifact("native", archive_id, archive, "application/vnd.factory.compiled-engine+tar", attempt_id)
        receipt = dict(delivery="native", target="x86-64-cpu", request_fingerprint="native",
                       compiled_engine=dict(artifact_id=archive_id, sha256=blob["sha256"]), executable=record["executable"])
        receipt_path = binaries / "builder-receipt.json"
        receipt_path.write_text(canonical(receipt))
        store.put_artifact("native", receipt_id, receipt_path, "application/json", attempt_id)
        store.transition_attempt("native", attempt_id, "running")
        store.transition_attempt("native", attempt_id, "succeeded", result_refs=[archive_id, receipt_id])
        manager = LabManager(store, mailbox=Mailbox(tmp_path / "mailbox"), route="mailbox")
        summary = manager.compose("native", task, node_id="delivery", compiled_engine=dict(build_attempt_id=attempt_id))
        sealed = json.loads(store.artifact_bytes("native", summary["artifact_id"]))
    assert sealed["schema"] == "factory.lab-package/2"
    assert sealed["compiled_engine"]["archive"]["sha256"] == sha(archive.read_bytes())
    manifest = json.loads((binaries / "compiled-engine.json").read_text())
    assert manifest["platform"] == "linux/amd64"
    assert manifest["files"]["bin/llama-server"] == candidate_sha

    receiver = SourceDeliveryPipeline(tmp_path / "deliveries.json")
    receiver.accept_v2_compiled_package(sealed, request_id=REQUEST, delivery_key="native")
    executable_package = {}

    def bind_release(**built):
        executable_package.update(built["exec_package"])
        for digest, path in built["oci_sources"].items():
            store_blobs.put_file(path, digest)
        return {"agent_request_id": REQUEST}

    store_blobs = BlobStore(tmp_path / "blobs")
    store_blobs.put_file(pack_manifest, sha(pack_manifest.read_bytes()))
    store_blobs.put_file(model, sha(model.read_bytes()))
    assembled = receiver.assemble_v2_package(
        REQUEST, archive_path=archive, builder_receipt_path=receipt_path, pack_manifest_path=pack_manifest,
        on_release_built=bind_release,
    )
    engine = executable_package["release"]["document"]["engine"]
    assert {test["check"] for test in executable_package["lab_task"]["tests"] if "check" in test} == paired.CHECKS
    assert engine["platform"] == {"os": "linux", "architecture": "amd64"}
    assert engine["executable"]["sha256"] == assembled["assembly_receipt"]["executable"]["sha256"] == candidate_sha
    monkeypatch.setenv("FACTORY_LAB_STOCK_BINARY", str(stock))
    monkeypatch.setenv("FACTORY_LAB_BLOB_CACHE", str(store_blobs.root))
    monkeypatch.delenv("FACTORY_LAB_PROFILE", raising=False)
    monkeypatch.delenv("FACTORY_LAB_EXECUTION_MODE", raising=False)
    monkeypatch.delenv("FACTORY_LAB_NATIVE_BINARY", raising=False)
    return executable_package, work, candidate, stock


@pytest.mark.parametrize("delivery", ["sealed", "direct", "reference", "mismatched", "http_error", "startup_marker"])
def test_native_compiled_package_and_paired_execution(native_delivery, monkeypatch, delivery):
    package, work, candidate, stock = native_delivery

    def no_docker(*_args, **_kwargs):
        pytest.fail("Native execution called a Docker or GPU command")

    monkeypatch.setattr(subprocess, "run", no_docker)
    monkeypatch.setattr(adapter, "gpu_telemetry", no_docker)
    monkeypatch.setattr(release, "_docker_image", no_docker)
    if delivery in ("direct", "reference"):
        # Exercise the executable-only amd64 route without an x86 profile override.
        monkeypatch.setenv("FACTORY_LAB_NATIVE_BINARY", str(candidate))
        monkeypatch.setenv("FACTORY_LAB_PROFILE", "operator")
    if delivery == "reference":
        wrapper = package["release"]
        del wrapper["document"]["engine"]["layers"]
        wrapper["digest"] = release.digest_of(wrapper["document"])
    if delivery == "mismatched":
        monkeypatch.setenv("FACTORY_LAB_NATIVE_BINARY", str(stock))
    if delivery == "http_error":
        monkeypatch.setenv("TEST_NATIVE_HTTP_FAILURE", "1")
    if delivery == "startup_marker":
        monkeypatch.setenv("TEST_NATIVE_STARTUP_MARKER", "1")
    lab = LabAgent(SimpleNamespace(package=lambda _: package, latest=lambda *_: {}),
                   name="local-mock", kind="command", cache=Path(os.environ["FACTORY_LAB_BLOB_CACHE"]))
    admission = lab.admit(REQUEST, verify=True)
    assert admission["decision"] == "admitted", admission["problems"]
    if delivery == "reference":
        assert admission["image"]["delivery"] == "native_binary"
    (work / "admission.json").write_text(json.dumps(admission))
    (work / "release.json").write_text(json.dumps(package["release"]))
    monkeypatch.setenv("FACTORY_LAB_PACK_DIR", admission["pack"]["view"])
    path = work / "package.json"
    path.write_text(json.dumps(package))
    output = work / "out"
    monkeypatch.setattr(sys, "argv", [str(adapter.__file__), str(path), str(output)])
    assert adapter.main() == 0

    files = {path.name: path for path in (output / "files").iterdir()}
    draft = json.loads((output / "report.json").read_text())
    report, refs, problems = lab._report_parts(REQUEST, draft, files)
    assert problems == []
    assert return_problems(report, package, REQUEST, refs) == []
    evidence = json.loads(files[paired.ARTIFACT].read_text())
    assert evidence["execution_mode"] == "native_x86_64"
    warmed = evidence["warmed_benchmark"]
    if delivery == "mismatched":
        assert "SHA-256 mismatch" in evidence["diagnostic"]["message"]
        assert evidence["arms"] == {}
        assert warmed == {"status": "not_run"}
        assert verdict_of(report) == "fail"
        return
    elif delivery == "http_error":
        assert verdict_of(report) == "fail"
        assert evidence["smoke"]["status"] == "failed"
        assert warmed == {"status": "not_run"}
    else:
        assert verdict_of(report) == "pass"
        assert evidence["smoke"]["status"] == "passed"
        assert all(proof["verdict"] == "pass" for proof in evidence["checks"].values())
        if delivery == "startup_marker":
            observed = evidence["arms"]["candidate"]
            assert len(observed["startup_marker_lines"]) == 1
            assert not any(row["activation_marker"] for row in observed["requests"].values())
        assert warmed["status"] == "completed"
        assert warmed["peak_memory_boundary"] == "process_rss_hwm"
        assert warmed["peak_memory_bytes"] > 0
        assert "Peak process RSS" in report["sections"]["warmed_benchmark"]
        assert warmed["elapsed_ns"] >= warmed["candidate_elapsed_ns"] > 0
        assert evidence["smoke"]["elapsed_ns"] > 0
        for arm, binary in ((warmed, candidate), (warmed["stock"], stock)):
            assert arm["status"] == "completed"
            assert arm["peak_memory_boundary"] == "process_rss_hwm"
            launch = arm["launch"]
            assert "--warmup" in launch["effective_argv"] and "--no-warmup" not in launch["effective_argv"]
            slot_path = Path(launch["effective_argv"][launch["effective_argv"].index("--slot-save-path") + 1])
            assert slot_path.parent == output / "files" and not slot_path.exists()
            assert launch["executable_sha256"] == sha(binary.read_bytes())
            assert len(arm["samples"]) == 3
            for pair in arm["samples"]:
                assert all(row["wire_request"]["cache_prompt"] is True and row["wire_request"]["n_predict"] >= 128
                           for row in pair["requests"].values())

    logs = sorted(name for name in files if name.endswith(".log"))
    assert len(logs) == (3 if delivery == "http_error" else 5)
    for name in logs:
        log = files[name].read_text()
        pid = int(log.splitlines()[0].split()[1])
        assert f"terminated {pid}" in log
        assert not Path(f"/proc/{pid}").exists()
    for role, record in evidence["arms"].items():
        if "launch" in record:
            assert record["launch"]["peak_memory_bytes"] > 0
            assert record["launch"]["peak_memory_boundary"] == "process_rss_hwm"
            assert not any(arg.startswith(("--n-cpu-moe", "-ngl")) for arg in record["launch"]["effective_argv"])
        assert record["marker_in_full_log"] is (role == "candidate")
