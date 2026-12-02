"""CPU regressions for Muse capsule evidence and immutable contract revisions."""

import hashlib
import json
import struct
import subprocess
from pathlib import Path

import pytest

from jiuwenswarm.factory import node_check, node_contract, taskgraph
from jiuwenswarm.factory.store import Store
from jiuwenswarm.factory.ccs.muse_nvfp4_reader.tests import muse_pack_fixture as muse
from jiuwenswarm.factory.ccs.weight_pack_compiler.tests import wpc_gguf_fixture as wpc
from test_muse_node_verifiers import call, factory, CCS

ROOT = CCS.parents[2]
FIX = CCS / "prefill_batch_sizing/tests/fixtures"


def contract(name="muse-2bit-demo-r8"):
    from jiuwenswarm.factory.contract import load_for_task

    task = json.loads((CCS.parent / "tasks" / (name.removesuffix("-v2") + ".json")).read_bytes())
    return load_for_task(task, task["contract_id"])


def spec(node_id):
    node = next(n for n in contract()["extensions"][node_contract.EXTENSION]["nodes"] if n["node_id"] == node_id)
    # Exercise individual mechanical checks through the per-output host API.
    # The companion integration tests exercise the whole v2 sign-off and verdict.
    check = node_contract.check_spec(node)
    tools = {entry['name']: entry for entry in node_check.tool_entries(check)}
    outputs = []
    for output in check['outputs']:
        entry = tools.get(output['name'], output)
        if entry.get('verifier') and not entry.get('stage'):
            entry = dict(entry, stage='native CC execution')
        outputs.append(entry)
    return dict(outputs=outputs)


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_HOME", str(tmp_path))
    monkeypatch.setenv("FACTORY_TASK_ID", "task")
    monkeypatch.setenv("PYTHONPATH", str(ROOT))
    with Store(tmp_path) as store:
        store.create_task(dict(task_id="task", objective="review", source=dict(subpath="src")))
        store.advance_decision("task", 0, dict(hypothesis="review"))
        yield store


def new_node(store, node, spec):
    taskgraph.plan_patch(
        store, "task", {"add": [dict(node_id=node, kind="inspect", title=node, check=spec)]}, 0, 1
    )
    from test_node_check import Reviewer, PASS

    return node_check.NodeChecks(store, reviewer=Reviewer(PASS))


def obs(store, values):
    return store.append_observation("task", dict(values=values))["obs_id"]


def close(store, node, verdicts):
    graph = taskgraph.plan_patch(
        store,
        "task",
        {"update": [dict(node_id=node, state="done", evidence_ids=[v["obs_id"] for v in verdicts])]},
        1,
        1,
    )
    return graph["nodes"][0]["state"]


def serve(store, node, key, args, log, prompt_sizes, *, model="mixed.gguf", build="e0"):
    prompts = [dict(id=f"p{size}", prompt=f"prompt {size}", n_predict=1) for size in prompt_sizes]
    request = dict(
        recipe="serve",
        node_id=node,
        model=model,
        build=build,
        server=f"/engine/{build}",
        env={},
        server_args=args,
        repeat=2,
        prompts=prompts,
    )
    aid = store.create_attempt("task", dict(kind="model_run", idem_key=key, fingerprint=key, request=request))[
        "attempt_id"
    ]
    store.transition_attempt("task", aid, "running")
    store.transition_attempt("task", aid, "succeeded")
    rows = [
        dict(
            request=p["id"],
            rep=rep,
            text="offline",
            output_sha256=hashlib.sha256(b"offline").hexdigest(),
            prompt_n=size,
        )
        for rep in range(2)
        for p, size in zip(prompts, prompt_sizes)
    ]
    refs = []
    for name, data in [("rows.json", json.dumps(rows)), ("server.log", log)]:
        aid_ref = f"run-{aid[:12]}-{name}"
        store.put_artifact("task", aid_ref, data.encode(), "text/plain", None)
        refs.append(aid_ref)
    result = dict(build=build, model=model, server_args=args, available_gib_before=100, rows=len(rows))
    doc = dict(
        request=request,
        recipe="serve",
        node_id=node,
        attempt_id=aid,
        format="factory.capped-run/1",
        outcome="ok",
        error=None,
        result=result,
        memory_cap="96G",
        peak_memory_bytes=2**30,
        min_available_bytes=2**30,
    )
    return store.append_observation(
        "task",
        dict(
            kind="capped_run",
            values=doc,
            source_artifacts=refs,
            host_run=dict(module="jiuwenswarm.factory.capped_run", attempt_id=aid),
        ),
    )["obs_id"]


@pytest.mark.parametrize("fault", [None, "disjoint", "swapped", "launch", "model", "build", "baseline log"])
def test_batch_plan_uses_retained_attempts(store, fault):
    node = "size_prefill_batch"
    checks = new_node(store, node, spec(node))
    entries = list(node_check.selectable_entries(spec(node)).items())
    sizing = entries[0][1]["inputs"]
    reference = dict(
        baseline_log=str(FIX / "measured-q2-default.server.log"),
        candidate_log=str(FIX / "measured-q2-candidate.server.log"),
    )
    base_log = (FIX / "measured-mixed-default.server.log").read_text()
    doc = call(
        "prefill_batch_sizing",
        "plan",
        baseline_log=base_log,
        measured_reference=reference,
        **{k: sizing[k] for k in ("device_budget_mib", "prompt_tokens", "fill_moe_cache_headroom_mib")},
    )["plan"]
    candidate_log = (
        (FIX / "Bub.server.log").read_text().replace("61425.00 MiB", f"{doc['moe_cache_mib'] - 15}.00 MiB")
    )
    path = store.home / "batch-plan.json"
    path.write_text(json.dumps(doc))
    keys = sizing["attempt_keys"]
    prompts = [1] if fault == "disjoint" else sizing["prompt_tokens"]
    base = serve(
        store, node, keys["baseline"], [], candidate_log if fault == "baseline log" else base_log, prompts
    )
    candidate = serve(
        store,
        node,
        keys["candidate"],
        ["-ub", "512"] if fault in ("launch", "disjoint") else doc["args"],
        base_log if fault == "disjoint" else candidate_log,
        prompts,
        model="other.gguf" if fault == "model" else "mixed.gguf",
        build="other" if fault == "build" else "e0",
    )
    ids = [candidate, base] if fault == "swapped" else [base, candidate]
    rows = json.loads((FIX / "rows.json").read_text())
    # Independently passing rows/log are cited with the real runs. They must never supply runtime measurements.
    detached = dict(server_log=candidate_log, baseline_rows=rows["baseline"], candidate_rows=rows["candidate"])
    refs = dict(evidence_ids=[*ids, obs(store, dict(plan=str(path), observations=ids, **detached))])
    packets = [dict(plan=str(path), evidence_ids=ids), dict(evidence_ids=ids)]
    if fault == "disjoint":
        with pytest.raises(node_check.CheckError, match="not an input"):
            checks.start(
                "task",
                node,
                output=entries[0][0],
                refs=refs,
                verifier_inputs=dict(plan=str(path), **detached),
                background=False,
            )
    verdicts = [
        checks.start("task", node, output=sel, refs=refs, verifier_inputs=ports, background=False)
        for (sel, _), ports in zip(entries, packets)
    ]
    if fault:
        assert not verdicts[0]["passed"], verdicts
        assert verdicts[1]["passed"] == (fault != "swapped"), verdicts
    else:
        assert all(v["passed"] for v in verdicts), verdicts
        assert close(store, node, verdicts) == "done"


def test_missing_repetitions():
    rows = json.loads((FIX / "rows.json").read_bytes())
    p = call(
        "prefill_batch_sizing",
        "plan",
        baseline_log=str(FIX / "B.server.log"),
        device_budget_mib=110000,
        prompt_tokens=[511, 2047],
    )["plan"]
    candidate = [r for r in rows["candidate"] if r["state"] == "cold"]
    out = call(
        "prefill_batch_sizing",
        "verify",
        plan=p,
        server_log=str(FIX / "Bub.server.log"),
        device_budget_mib=110000,
        baseline_rows=rows["baseline"],
        candidate_rows=candidate,
    )
    assert not out["done"]


def test_reader_missing_per_layer_weight(tmp_path):
    path = muse.make_checkpoint(tmp_path)
    index = json.loads(path.read_bytes())
    key = next(k for k in index["weight_map"] if k.endswith("layers.1.mlp.experts.gate_up_proj"))
    shard = path.parent / index["weight_map"][key]
    raw = shard.read_bytes()
    n = struct.unpack("<Q", raw[:8])[0]
    header = json.loads(raw[8 : 8 + n])
    blob = raw[8 + n :]
    tensors = [(k, v["dtype"], v["shape"], blob[slice(*v["data_offsets"])]) for k, v in header.items() if k != key]
    muse.write_safetensors(shard, tensors)
    del index["weight_map"][key]
    path.write_text(json.dumps(index))
    out = call("muse_nvfp4_reader", "inspect_scale_layout", index=str(path))
    assert not out["done"]


def test_detached_headers(tmp_path):
    index = muse.make_checkpoint(tmp_path / "production")
    other = muse.make_checkpoint(tmp_path / "other")
    headers = sorted(other.parent.glob("*.safetensors"))
    for p in index.parent.glob("*.safetensors"):
        p.unlink()
    out = call("muse_nvfp4_reader", "inspect_scale_layout", index=str(index), headers=list(map(str, headers)))
    assert not out["done"]


def recipe_fixture(tmp_path):
    parts = wpc.make_source(tmp_path)
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            dict(
                files=[
                    dict(name=p.name, bytes=p.stat().st_size, sha256=hashlib.sha256(p.read_bytes()).hexdigest())
                    for p in parts
                ]
            )
        )
    )
    matrix = tmp_path / "imatrix"
    matrix.write_bytes(b"importance")
    recipe = tmp_path / "recipe.json"
    args = dict(pack_manifest=str(manifest), target="q2_k")
    assert call("weight_pack_compiler", "plan_recipe", **args, recipe_out=str(recipe), imatrix=str(matrix))["done"]
    return parts, args, recipe


def test_manifest_payload(tmp_path):
    parts, args, recipe = recipe_fixture(tmp_path)
    data = bytearray(parts[-1].read_bytes())
    data[-64] ^= 255
    parts[-1].write_bytes(data)
    actual = hashlib.sha256(data).hexdigest()
    pinned = json.loads(recipe.read_text())["source"]["files"][-1]["sha256"]
    assert actual != pinned
    out = call("weight_pack_compiler", "verify_recipe", **args, recipe=str(recipe))
    assert not out["done"]


def test_recipe_program(tmp_path):
    _, args, recipe = recipe_fixture(tmp_path)
    doc = json.loads(recipe.read_text())
    doc["argv"][0] = "/bin/true"
    recipe.write_text(json.dumps(doc))
    out = call("weight_pack_compiler", "verify_recipe", **args, recipe=str(recipe))
    assert not out["done"]


def build_fixture(store, tag, with_probe, build_target="llama-server", flags=None):
    node = "build_image"
    source = tag * 40
    digest = tag * 64
    image = "sha256:" + digest
    req = dict(
        node_id=node,
        target="spark-gb10",
        build_target=build_target,
        source=dict(commit=source),
        verify_image=with_probe,
    )
    aid = store.create_attempt("task", dict(kind="build", request=req, fingerprint=digest, idem_key=tag))[
        "attempt_id"
    ]
    refs = []

    def put(name, value):
        key = aid + ":" + name
        row = store.put_artifact("task", key, json.dumps(value).encode(), "application/json", aid)
        refs.append(key)
        return dict(artifact_id=key, sha256=row["sha256"])

    record = dict(
        status="success",
        target=req["target"],
        build_target=req["build_target"],
        source=req["source"],
        flags=flags or ["-DGGML_CUDA=ON", "-DCMAKE_CUDA_ARCHITECTURES=121-real"],
        image=dict(Id=image),
        executable_sha256=digest,
    )
    receipt = dict(target=req["target"], request_fingerprint=digest, image_id=image)
    if with_probe:
        exe = "/opt/llamacpp/llama-server"
        probe = dict(
            format="factory.image-check/1",
            status="passed",
            executable=exe,
            source_commit=source,
            version="test",
            build_number=2,
            network="none",
            argv=[exe, "--version"],
            model_mounts=[],
            gpu_devices=[],
            image_id=image,
            executable_sha256=digest,
            output=f"{digest}  {exe}\nversion: test (build 2, commit {source})",
        )
        receipt.update(image_check=put("image-check", probe), executable_sha256=digest)
        record.update(image_check=probe)
    receipt["build_record"] = put("build-record", record)
    put("receipt", receipt)
    store.transition_attempt("task", aid, "running")
    store.transition_attempt("task", aid, "succeeded", result_refs=refs)
    return aid, image


def test_wrong_image_start(store):
    node = "build_image"
    # Keep all shipped entries; the final uses a blocking review on run_config.
    gates = spec(node)
    next(o for o in gates["outputs"] if o["name"] == "run_config")["review"] = True
    checks = new_node(store, node, gates)
    a, image_a = build_fixture(store, "a", False)
    b, image_b = build_fixture(store, "b", True)
    image = checks.start(
        "task", node, output="image", refs=dict(build_attempt_id=a, image_id=image_a), background=False
    )
    probe = checks.start(
        "task",
        node,
        output="image_check",
        refs=dict(evidence_ids=[b]),
        verifier_inputs=dict(attempt_id=b),
        background=False,
    )
    cfg = checks.start(
        "task",
        node,
        output="run_config",
        refs=dict(evidence_ids=[obs(store, dict(image_id=image_a))]),
        background=False,
    )
    assert cfg["passed"], cfg
    assert image["passed"] and not probe["passed"]
    assert "differs from the checked image" in probe["reason"] or "differs from the checked image" in str(
        probe["verifier"]
    )
    same_image = checks.start(
        "task", node, output="image", refs=dict(build_attempt_id=b, image_id=image_b), background=False
    )
    # Submit a fresh probe request for B after selecting B's image.
    same_probe = checks.start(
        "task",
        node,
        output="image_check",
        refs=dict(evidence_ids=[b, obs(store, dict(image_id=image_b))]),
        verifier_inputs=dict(attempt_id=b),
        background=False,
    )
    assert same_image["passed"] and same_probe["passed"], same_probe


def test_inplace_r8_contract_is_refused_before_seeding(store):
    name = 'muse-2bit-demo-r8'
    task = store.create_task(dict(task_id=name, objective='resume', contract_id=name))
    original_plan = json.loads((CCS.parent / 'tasks' / f'{name}.plan.json').read_bytes())
    with pytest.raises(ValueError, match='node contract format 1 uses per-output verifiers'):
        taskgraph.seed_plan(store, task, original_plan)
    assert taskgraph.plan_get(store, name)['nodes'] == []


def test_partial_inventory(tmp_path):
    path = muse.make_checkpoint(tmp_path)
    excluded = sorted(tmp_path.glob("*.safetensors"))[0]
    out = call("muse_nvfp4_reader", "scale_inventory", index=str(path), headers=[str(excluded)])
    assert out["done"]


@pytest.mark.parametrize("target", ["strata-dsv41", "strata-custom"])
def test_strata_build(store, target):
    from jiuwenswarm.factory.spark_engine import build_flags

    flags = build_flags(target, "/local/dep")
    attempt, _ = build_fixture(store, "c", False, target, flags)
    inputs = dict(node_id="build_image", target="spark-gb10", build_target=target)
    assert call("builder", "verify_build", attempt_id=attempt, **inputs)["done"]
    wrong = ["-DGGML_CUDA=ON" if f == "-DSTRATA_ENABLE_CUDA=ON" else f for f in flags]
    other, _ = build_fixture(store, "d", False, target, wrong)
    assert not call("builder", "verify_build", attempt_id=other, **inputs)["done"]


def test_workbench_private_excludes(factory, tmp_path):
    root = tmp_path / "agent-workspace/src"
    root.parent.mkdir()
    subprocess.run(["git", "clone", "--shared", "-q", str(ROOT), str(root)], check=True)
    excluded = "ignored-local-output.tmp"
    with (root / ".git/info/exclude").open("a") as f:
        f.write("\n" + excluded + "\n")
    (root / excluded).write_bytes(bytes([255]))
    with (root / "AGENTS.md").open("a") as f:
        f.write("\nOne ordinary source edit.\n")
    patch = node_check.working_diff(root)
    assert b"AGENTS.md" in patch and excluded.encode() not in patch
    only = tmp_path / "host.diff"
    only.write_bytes(patch)
    actual = call("source_workbench", "verify_change", checkout=str(root))
    exact = call("source_workbench", "verify_change", checkout=str(root), diff_path=str(only))
    assert actual["done"] and exact["done"]


def test_prefill_missing_repetition():
    fix = CCS / "prefill_batch_sizing/tests/fixtures"
    rows = json.loads((fix / "rows.json").read_text())
    rows["candidate"] = [r for r in rows["candidate"] if not (r["request"] == "p512" and r["repeat"] == 1)]
    p = call(
        "prefill_batch_sizing",
        "plan",
        baseline_log=str(fix / "B.server.log"),
        device_budget_mib=110000,
        prompt_tokens=[511, 2047],
    )["plan"]
    verdict = call(
        "prefill_batch_sizing",
        "verify",
        plan=p,
        server_log=str(fix / "Bub.server.log"),
        device_budget_mib=110000,
        baseline_rows=rows["baseline"],
        candidate_rows=rows["candidate"],
    )
    assert verdict["done"] is False


# Published contract pins at 751314e7d, before the additional verifier sets were introduced.
@pytest.mark.parametrize(
    ("name", "original_sha"),
    [
        ("muse-q2-ttft-v2", "49d5f4b31f802e92362094558016566a7abab98a11b71f5bb32b32b4682591dd"),
        ("muse-2bit-demo-r8", "a905c3bc7c002f696855a8a7b7260f09454d8621fcb67226b961afc5fc7c71db"),
    ],
)
def test_persisted_muse_plan(store, name, original_sha):
    from jiuwenswarm.factory.contract import load_for_task

    task = store.create_task(dict(task_id="old", objective="resume", contract_id=name))
    archived = CCS.parent / 'contracts' / f'{name}.json'
    assert hashlib.sha256(archived.read_bytes()).hexdigest() == original_sha
    with pytest.raises(ValueError, match='convert it with scripts/factory/convert_node_contracts.py'):
        load_for_task(task, name)
    with pytest.raises(ValueError, match='node contract format 1'):
        taskgraph.seed_plan(store, task)
    assert taskgraph.plan_get(store, 'old')['nodes'] == []


@pytest.mark.parametrize("fault", [None, "different build", "replaced binary"])
def test_smoke_compares_accepted_executable(store, fault):
    node = "build_base_engine"
    entries = spec(node)
    build_entry = next(v for v in entries["outputs"] if v["name"] == "build_receipt")
    smoke = next(v for v in entries["outputs"] if v["name"] == "smoke")
    checks = new_node(store, node, dict(outputs=[build_entry, smoke]))
    target = "llama-server"
    binary = store.home / "builds/e0/build/bin" / target
    binary.parent.mkdir(parents=True)
    binary.write_bytes(b"accepted executable fixture")
    req = dict(recipe="build", name="e0", node_id=node, targets=[target], cuda=True, commit="a" * 40)
    attempt = store.create_attempt("task", dict(kind="build", idem_key="build", fingerprint="e0", request=req))[
        "attempt_id"
    ]
    store.transition_attempt("task", attempt, "running")
    store.transition_attempt("task", attempt, "succeeded")
    result = dict(
        name="e0",
        commit=req["commit"],
        base_commit=build_entry["inputs"]["runs"][0]["base_commit"],
        binaries={target: dict(path=str(binary), sha256=hashlib.sha256(binary.read_bytes()).hexdigest())},
        cmake_flags=["-DGGML_CUDA=ON", "-DCMAKE_CUDA_ARCHITECTURES=121-real"],
    )
    obs = store.append_observation(
        "task",
        dict(
            kind="capped_run",
            values=dict(
                format="factory.capped-run/1",
                attempt_id=attempt,
                request=req,
                recipe="build",
                node_id=node,
                outcome="ok",
                error=None,
                result=result,
            ),
            host_run=dict(module="jiuwenswarm.factory.capped_run", attempt_id=attempt),
        ),
    )["obs_id"]
    build_refs = dict(evidence_ids=[obs])
    build_inputs = dict(binary=str(binary), evidence_ids=obs)
    built = checks.start(
        "task", node, output="build_receipt",
        refs=build_refs, verifier_inputs=build_inputs,
        background=False,
    )
    assert built["passed"], built
    engine = "other" if fault == "different build" else "e0"
    pack = str(store.home / "packs/nvfp4.gguf")
    if fault == "replaced binary":
        binary.write_bytes(b"different executable fixture")
    req = dict(
        recipe="serve",
        node_id=node,
        model=pack,
        build=engine,
        server=str(store.home / "builds" / engine / "build/bin" / target),
        repeat=1,
        prompts=[dict(id="cold")],
    )
    aid = store.create_attempt(
        "task", dict(kind="model_run", idem_key="different", fingerprint="other", request=req)
    )["attempt_id"]
    store.transition_attempt("task", aid, "running")
    store.transition_attempt("task", aid, "succeeded")
    txt = "Hello from the other model."
    rows = [dict(request="cold", rep=0, text=txt, output_sha256=hashlib.sha256(txt.encode()).hexdigest())]
    art = f"run-{aid[:12]}-rows.json"
    store.put_artifact("task", art, json.dumps(rows).encode(), "application/json", None)
    result = dict(rows=1, build=req["build"], model=req["model"], available_gib_before=100)
    receipt = dict(
        format="factory.capped-run/1",
        attempt_id=aid,
        recipe="serve",
        request=req,
        node_id=node,
        outcome="ok",
        error=None,
        memory_cap="96G",
        peak_memory_bytes=1024,
        min_available_bytes=1024,
        result=result,
    )
    obs = store.append_observation(
        "task",
        dict(
            kind="capped_run",
            values=receipt,
            source_artifacts=[art],
            host_run=dict(module="jiuwenswarm.factory.capped_run", attempt_id=aid),
        ),
    )
    v = call("capped_runner", "verify_run", **smoke["inputs"], evidence_ids=obs["obs_id"])
    assert v["done"] == (fault is None), v["checks"]
    if fault is None:
        args = dict(output="smoke", refs=dict(evidence_ids=[obs["obs_id"]]),
                    verifier_inputs=dict(evidence_ids=obs["obs_id"]), background=False)
        passed = checks.start("task", node, **args)
        assert passed["passed"], passed
        replacement = checks.start("task", node, output="build_receipt", refs=build_refs,
                                   verifier_inputs=build_inputs, background=False)
        assert replacement["passed"] and replacement["obs_id"] != built["obs_id"]
        with pytest.raises(ValueError, match="sibling.*build_receipt"):
            close(store, node, [replacement, passed])
        assert close(store, node, [replacement, checks.start("task", node, **args)]) == "done"



@pytest.mark.parametrize("phase", ["plan", "verify"])
def test_split_output_alias(tmp_path, phase):
    parts, args, recipe = recipe_fixture(tmp_path)
    destination = str(parts[0]).rsplit("-00001-of-", 1)[0] + ".gguf"
    if phase == "plan":
        result = call(
            "weight_pack_compiler",
            "plan_recipe",
            **args,
            output=destination,
            imatrix=str(tmp_path / "imatrix"),
            recipe_out=str(recipe),
        )
    else:
        document = json.loads(recipe.read_bytes())
        document["argv"][document["argv"].index(document["output"]["path"])] = destination
        document["output"].update(path=destination, prefix=destination[:-5], files=list(map(str, parts)))
        recipe.write_text(json.dumps(document))
        result = call("weight_pack_compiler", "verify_recipe", **args, recipe=str(recipe))
    assert not result["done"], result["checks"]


@pytest.mark.parametrize("state", ["cold", "warm"])
def test_matching_rows_still_require_both_states(state):
    rows = json.loads((FIX / "rows.json").read_bytes())
    plan = call(
        "prefill_batch_sizing",
        "plan",
        baseline_log=str(FIX / "B.server.log"),
        device_budget_mib=110000,
        prompt_tokens=[511, 2047],
    )["plan"]

    def selected(arm):
        return [row for row in rows[arm] if row["state"] == state and row["repeat"] < 2]

    result = call(
        "prefill_batch_sizing",
        "verify",
        plan=plan,
        server_log=str(FIX / "Bub.server.log"),
        device_budget_mib=110000,
        baseline_rows=selected("baseline"),
        candidate_rows=selected("candidate"),
    )
    assert not result["done"] and "cold and warm" in str(result["checks"])


def test_generator_requires_a_new_key_for_changed_published_bytes(tmp_path, monkeypatch):
    from scripts.factory import make_muse_2bit_demo_r8 as generator

    task_path = tmp_path / "jiuwenswarm/factory/tasks" / f"{generator.TASK_ID}.json"
    contract_path = task_path.parent.parent / "contracts" / f"{generator.REVISION_KEY}.json"
    task_path.parent.mkdir(parents=True)
    contract_path.parent.mkdir()
    original = (CCS.parent / 'contracts' / contract_path.name).read_bytes()
    contract_path.write_bytes(original)
    task_path.write_bytes((CCS.parent / "tasks" / task_path.name).read_bytes())
    monkeypatch.setattr(generator, "outputs", lambda root: {contract_path: original.decode() + "\n"})
    with pytest.raises(ValueError, match="new revision"):
        generator.main([str(tmp_path)])
    assert contract_path.read_bytes() == original
