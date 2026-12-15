"""Exercise sealed Bluezone deliveries, screening campaigns, and RSI comparisons."""

from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sys

import pytest

from deploy.lab_agent import spark_command_adapter as adapter
from jiuwenswarm.factory import contract_v2, lab_packaging, release
from jiuwenswarm.factory.lab_mailbox import canonical
from jiuwenswarm.factory.lab_manager import PAIRED_VERIFICATION_EXTENSION, report_problems
from jiuwenswarm.factory.lab_packaging import PACKAGE_V2_SCHEMA, WAVE_COMPARISON_EXTENSION, seal_lab_package_v2, validate_lab_package_v2
from jiuwenswarm.factory.lab_screening import PERFORMANCE_METRICS, PERFORMANCE_STAGES, performance_panel
from jiuwenswarm.factory.lab_screening_wave import STAGES, LabScreenings, performance_packages
from jiuwenswarm.factory.release import digest_of
from jiuwenswarm.factory.variant_matrix import (
    SlotOption, SlotSpec, VariantCombo, export_screening_handoff, export_sealed_wave_bundle, plan_dimensional_wave,
)


def sha(data):
    return hashlib.sha256(data).hexdigest()


@pytest.mark.parametrize(("policy", "candidate_tokens", "outcome", "named_worker", "screening_stage"), [
    (*case, named, None)
    for case in (
        ("bit_exact", [1, 2], "completed"),
        ("bit_exact", [1, 3], "failed"),
        ("quality_non_inferiority", [1, 3], "completed"),
    )
    for named in (False, True)
] + [
    ("bit_exact", [1, 2], "completed", True, "stage2a"),
    ("quality_non_inferiority", [1, 3], "completed", True, "stage2b"),
])
def test_compiled_bluezone_launches_distinct_arms(policy, candidate_tokens, outcome, tmp_path, monkeypatch,
                                                 named_worker, screening_stage):
    from jiuwenswarm.factory.gui_wave_isolation import gpu_locks
    from jiuwenswarm.factory.lab_screening import PERFORMANCE_METRICS, PERFORMANCE_STAGES
    from jiuwenswarm.factory.lab_screening_wave import _measure

    stock, candidate = (tmp_path / name for name in ("stock-server", "llama-server"))
    for binary in (stock, candidate):
        binary.write_bytes(binary.name.encode())
        binary.chmod(0o700)
    stock_sha = sha(stock.read_bytes())
    lib = tmp_path / "cuda" / "lib64"
    lib.mkdir(parents=True)
    monkeypatch.setattr(adapter, "BLUEZONE_CUDA_LIB", lib)
    monkeypatch.setenv("FACTORY_LAB_NATIVE_BINARY", str(candidate))
    monkeypatch.setenv("FACTORY_LAB_STOCK_BINARY", str(stock))
    first_gpu = "GPU-8541770f-4028-4dfb-ae75-2bfa8452646f"
    second_gpu = "GPU-8541770f-4028-4dfb-ae75-2bfa84526470"
    for gpu in (first_gpu, second_gpu):
        (tmp_path / f"{gpu}.lock").touch()
    monkeypatch.setenv("FACTORY_GPU_LOCK_DIR", str(tmp_path))
    monkeypatch.delenv("FACTORY_LAB_NATIVE_GPU_DEVICE", raising=False)
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "1")
    monkeypatch.setenv("LD_LIBRARY_PATH", "/inherited")
    if named_worker:
        monkeypatch.setenv("FACTORY_LAB_NATIVE_GPU_DEVICE", first_gpu)
        monkeypatch.setenv("FACTORY_LAB_EXECUTION_MODE", "native_x86_64")
        monkeypatch.setattr(adapter, "_native_bluezone_gpu", lambda: {
            "device_uuid": first_gpu, "library_dir": str(lib), "cuda_series": "13.2",
        })
    else:
        monkeypatch.setattr(adapter.subprocess, "check_output", lambda *_a, **_kw:
                            f"{first_gpu}, 00000000:10:00.0, 8.9\n{second_gpu}, 00000000:20:00.0, 8.9\n")
    monkeypatch.delenv("FACTORY_LAB_PROFILE", raising=False)
    monkeypatch.delenv("FACTORY_LAB_ADMISSION", raising=False)

    pack_dir = tmp_path / "pack"
    pack_dir.mkdir()
    (pack_dir / "granite.gguf").write_bytes(b"GGUF")
    monkeypatch.setenv("FACTORY_LAB_PACK_DIR", str(pack_dir))
    inputs = tmp_path / "inputs"
    (inputs / "workload").mkdir(parents=True)
    prompt = b"Use the shared pinned prompt"
    (inputs / "workload/prompt").write_bytes(prompt)
    monkeypatch.setenv("FACTORY_LAB_INPUTS", str(inputs))
    view = {
        "schema": "factory.contract/2", "target": {"profile": "bluezone-sm89"},
        "arms": [{"id": name, "role": name} for name in ("baseline", "candidate")],
        "inputs": {"prompt": {"sha256": sha(prompt)}},
        "workload": {"requests": [{"id": "decode", "input": "prompt",
                                   "params": {"temperature": 0, "seed": 7, "n_predict": 2}}]},
        "measurement": {"metrics": {"decode_tokens_per_second": {"unit": "tokens/s"}}},
    }
    baseline = {"id": "baseline", "args": [], "env": {}, "executable_sha256": stock_sha}
    rec = {
        "task_id": "wave", "request_id": "wave-request", "package_id": "compiled-package",
        "contract": {"id": "contract", "sha256": "a" * 64, "document": view},
        "target_profile": "bluezone-sm89", "engine_id": "b" * 64, "role": "candidate",
        "arm": {"id": "candidate", "args": ["-ngl=4", "-ctk", "q8_0", "--tensor-split", "1,1"],
                "env": {"CUDA_VISIBLE_DEVICES": "0", "CANDIDATE_ENABLED": "1"}},
        "extensions": {lab_packaging.WAVE_COMPARISON_EXTENSION: {"baseline": baseline, "gate_policy": policy}},
        "tests": [{"id": "measure", "profiled": False, "repeats": 2,
                   "workload": {"ref": "prompt", "sha256": sha(prompt)},
                   "benchmark": {"ref": "llama-server", "sha256": sha(Path(adapter.__file__).read_bytes())}}],
    }
    mounts = [{"role": "pack", "target": "/pack"}]
    release_doc = {
        "engine": {"platform": {"os": "linux", "architecture": "amd64"}, "requires": {"cuda": "12.8"},
                   "manifest": {"digest": "sha256:" + "f" * 64},
                   "executable": {"path": "/opt/llamacpp/llama-server", "sha256": sha(candidate.read_bytes())}},
        "pack": {"first": "granite.gguf", "members": [{"name": "granite.gguf", "size": 4}]},
        "workload": {"assets": [{"name": "prompt", "sha256": sha(prompt), "size": len(prompt)}]},
        "launch": release.launch_section({
            row["id"]: {"argv": row["args"], "env": row["env"], "mounts": mounts}
            for row in (baseline, rec["arm"])
        }),
    }
    if screening_stage:
        generation, repeats = PERFORMANCE_STAGES[screening_stage]
        lengths = (512, 2048, 8192) if screening_stage == "stage2b" else (70, 92, 128)
        prompts = {f"Pinned performance prompt {number}": length for number, length in enumerate(lengths)}
        workload_sha = release.digest_of(list(prompts))
        view["inputs"] = {"panel": {"sha256": workload_sha}}
        view["workload"] = {"tool": "llama-server", "requests": [
            {"id": f"decode-{index}", "input": "panel", "expect": {"rendered_prompt_tokens": length},
             "params": {"prompt": text, "n_predict": generation, "temperature": 0,
                        "cache_prompt": False, "ignore_eos": True, "stream": True}}
            for index, (text, length) in enumerate(prompts.items())
        ]}
        view["measurement"]["metrics"] = {metric: {"unit": unit} for metric, unit in PERFORMANCE_METRICS.items()}
        rec["tests"][0].update(workload={"ref": "panel", "sha256": workload_sha}, repeats=repeats)
        rec["extensions"][lab_packaging.WAVE_COMPARISON_EXTENSION]["screening_stage"] = screening_stage
        release_doc["engine"]["requires"]["native_cuda_series"] = "13.2"
        release_doc.pop("workload")
    package = lab_packaging.build_v2_execution_package(
        rec=rec, release_doc=release_doc, release_digest=release.digest_of(release_doc),
        container_entrypoint="/opt/llamacpp/llama-server", image_digest="sha256:" + "f" * 64,
    )
    package_path, release_path, output = (tmp_path / name for name in ("package.json", "release.json", "out"))
    package_path.write_text(json.dumps(package))
    release_path.write_text(json.dumps(package["release"]))
    monkeypatch.setenv("FACTORY_LAB_RELEASE", str(release_path))
    monkeypatch.setattr(sys, "argv", [adapter.__file__, str(package_path), str(output)])
    monkeypatch.setattr(adapter, "gpu_telemetry", lambda: {})
    monkeypatch.setattr(adapter, "_wait_for_server", lambda *_: None)
    monkeypatch.setattr(adapter, "await_server", lambda *_: None)

    calls = []
    payloads = []

    def run_process(argv, port, log, env, benchmark, *, cuda):
        selected = first_gpu if named_worker else second_gpu
        assert cuda and env["CUDA_VISIBLE_DEVICES"] == selected
        with pytest.raises(RuntimeError, match="already reserved"), gpu_locks([selected]):
            pytest.fail("The paired evaluation lost its GPU lease")
        expected_libraries = [str(lib), str(tmp_path)] if named_worker else [str(tmp_path), str(lib), "/inherited"]
        assert env["LD_LIBRARY_PATH"].split(":") == expected_libraries
        if screening_stage:
            assert argv[argv.index("--ctx-size") + 1] == str(max(lengths) + generation + 32)
            assert argv[argv.index("--parallel") + 1] == "1"
            assert "--warmup" in argv
        else:
            assert argv.count("-ngl") == 1 and argv[argv.index("-ngl") + 1] == "99"
            assert not any(arg.startswith("-ngl=") for arg in argv)
        assert argv[argv.index("-m") + 1] == str(pack_dir / "granite.gguf")
        calls.append((argv, env, log))
        return benchmark(port, lambda: None, lambda: ("offloaded 18/23 layers to GPU",), None), 23, 7 * 2**20

    def complete(_port, payload):
        payloads.append(dict(payload))
        treatment = calls[-1][0][0] == str(candidate)
        speed = 11.11119 if treatment else 8.12341
        tokens = candidate_tokens if treatment else [1, 2]
        if screening_stage:
            assert payload["stream"] and payload["return_tokens"] and not payload["cache_prompt"]
            count = payload["n_predict"]
            return {
                "content": "text", "token_ids": (tokens * count)[:count], "tokens_predicted": count,
                "tokens_evaluated": prompts[payload["prompt"]], "stop_type": "limit", "truncated": False,
                "first_token_id_ms": 15, "last_token_id_ms": 515 if treatment else 1015,
                "timings": {"prompt_n": prompts[payload["prompt"]], "cache_n": 0, "predicted_per_second": speed},
            }, 15, 1020
        return {"content": "text", "token_ids": tokens, "tokens_predicted": 2,
                "timings": {"predicted_per_second": speed}}, None, 1.0

    monkeypatch.setattr(adapter, "_run_llama_process", run_process)
    monkeypatch.setattr(adapter, "_pinned_completion", complete)
    assert adapter.main() == 0
    assert [argv[0] for argv, _, _ in calls] == [str(stock), str(candidate)]
    assert calls[0][2] != calls[1][2]
    assert calls[1][1]["CANDIDATE_ENABLED"] == "1"
    assert "--tensor-split" in calls[1][0] and "-ctk" in calls[1][0]
    if screening_stage:
        count_per_arm = 1 + len(prompts) * repeats
        assert len(payloads) == 2 * count_per_arm
        assert payloads[:count_per_arm] == payloads[count_per_arm:]
        assert payloads[0]["n_predict"] == 1
    else:
        assert payloads == [payloads[0]] * 4
        assert payloads[0]["prompt"] == prompt.decode()
        assert payloads[0].get("return_tokens", False) == (policy == "bit_exact")
    report = json.loads((output / "report.json").read_text())
    assert report["outcome"] == outcome
    assert report["not_run"] == []
    if screening_stage:
        assert {row["value"] for row in report["results"] if row["metric"] == "decode_tokens_per_second"} == {
            generation - 1, 2 * (generation - 1),
        }
    else:
        assert [(row["test_id"], row["arm"], row["request"], row["value"]) for row in report["results"]] == [
            ("measure", "baseline", "decode", 8.1234), ("measure", "candidate", "decode", 11.1112),
        ]
        assert all(row["statistic"] == "median" for row in report["results"])
    report_body = dict(report, schema="factory.lab-report/1", request_id="test-request",
                       package_id=package["package_id"], lab_task_id=package["lab_task"]["lab_task_id"],
                       contract={"id": "contract", "sha256": "a" * 64},
                       lab={"name": "bluezone-test", "kind": "command"}, files=[])
    assert report_problems(report_body, package) == []
    comparison, = package["lab_task"]["tests"]
    assert comparison["compare"] == {"base": "baseline", "candidate": "candidate"}
    telemetry = json.loads((output / "files/spark-telemetry.json").read_text())
    observed = telemetry["execution"]["compiled_tests"]["measure"]
    assert observed["gate_policy"] == policy
    assert {row["peak_memory_boundary"] for row in observed["arms"].values()} == {"nvidia_smi_sampled_process_vram"}
    if screening_stage:
        raw = json.loads((output / "files/summary.json").read_text())
        metrics = _measure(screening_stage, {
            "test": "measure", "stock_arm": "baseline", "candidate_arm": "candidate",
            "requests": comparison["requests"], "input_tokens": lengths,
        }, raw)
        assert metrics["gpu_uuid"] == first_gpu
        assert metrics["peak_memory_bytes"] == 7 * 2**20
        assert metrics["ttft_ms"] == 15
        assert metrics["useful_decode_tok_s"] == 2 * (generation - 1)
        assert metrics["paired_bootstrap_ci"]["point_ratio"] == 2


def test_sampled_vram_sums_only_the_requested_process(monkeypatch):
    monkeypatch.setattr(adapter.subprocess, "check_output", lambda *_, **__: "23, 1024\n12, 640\n23, 2048\n")
    assert adapter._gpu_process_memory(23) == 3072 * 2**20
    assert adapter._gpu_process_memory(42) is None


def test_sealed_wave_bundle_keeps_paired_workloads_and_gate_policies(tmp_path):
    shape = {"C": 1, "D": 3, "R": 1}
    slots = (SlotSpec("D_quant", (), (
        SlotOption("stock"), SlotOption("Q4_K_M", prediction_inputs={"pack": {"id": "Q4_K_M"}}),
        SlotOption("Q2_K", prediction_inputs={"pack": {"id": "Q2_K"}},
                   cdr_traits=("D:D5.quantization",), gate_policy="quality_non_inferiority",
                   env_flags={"LLAMA_TEST": "1"}, launch_flags={"-ctk": "q8_0"}),
    )),)
    kwargs = {
        "campaign_id": "granite-wave", "target_profile": "bluezone-sm89", "dimension_shape": shape,
        "parent_winner": None, "combos": plan_dimensional_wave(slots, dimension_shape=shape),
        "model_packs": {name: {"sha256": sha(name.encode())} for name in ("stock", "Q2_K", "Q4_K_M")},
        "compiled_receipts": {"Q2_K": {"sha256": "f" * 64}},
    }
    bundle = export_sealed_wave_bundle(tmp_path / "first", **kwargs)
    export_sealed_wave_bundle(tmp_path / "second", **{**kwargs, "combos": list(reversed(kwargs["combos"]))})
    for filename in ("wave-handoff.json", "comparison-plan.json"):
        assert (tmp_path / "first" / filename).read_bytes() == (tmp_path / "second" / filename).read_bytes()
    unsigned = {key: value for key, value in bundle.items() if key != "sha256"}
    assert bundle["sha256"] == sha(canonical(unsigned).encode())
    plan_bytes = (tmp_path / "first/comparison-plan.json").read_bytes()
    assert bundle["comparison_plan_sha256"] == sha(plan_bytes)
    assert bundle["schema"] == "factory.wave-handoff/1"
    plan = json.loads(plan_bytes)
    assert plan == bundle["comparison_plan"]
    roles = {arm["id"]: arm["role"] for arm in plan["arms"]}
    assert len(plan["tests"]) == 2
    for test in plan["tests"]:
        base, candidate = test["arms"]
        assert test["compare"] == {"base": base, "candidate": candidate}
        assert (base, roles[base], roles[candidate], test["requests"]) == ("stock", "baseline", "candidate", ["decode"])
    rows = {row["combo_id"]: dict(row) for row in bundle["deliveries"]}
    for row in rows.values():
        digest = row.pop("sha256")
        assert digest == sha(canonical(row).encode())
    assert rows["Q2_K"]["gate_policy"] == "quality_non_inferiority"
    assert rows["Q4_K_M"]["gate_policy"] == "bit_exact"
    assert rows["Q2_K"]["cdr_traits"] == ["D:D5.quantization"]
    assert rows["Q2_K"]["env_flags"] == {"LLAMA_TEST": "1"}
    assert rows["Q2_K"]["launch_flags"] == {"-ctk": "q8_0"}
    assert rows["Q2_K"]["compiled_receipt"] == {"sha256": "f" * 64}
    assert rows["Q2_K"]["model_pack"] == kwargs["model_packs"]["Q2_K"]

    parent = {"D_quant": "Q4_K_M"}
    followup = export_sealed_wave_bundle(tmp_path / "followup", **{
        **kwargs, "parent_winner": parent,
        "combos": plan_dimensional_wave(slots, dimension_shape=shape, parent_winner=parent),
    })
    assert followup["parent_winner"] == parent
    control = followup["deliveries"][0]
    assert (control["combo_id"], control["choices"]) == ("stock", parent)
    assert control["model_pack"] == kwargs["model_packs"]["Q4_K_M"]


class FakeManager:
    def __init__(self):
        self.deliveries = {}
        self.dispatched = {}
        self.dispatch_attempts = []
        self.reports = {}
        self.interrupt = None

    def dispatch_v2_delivery(self, request_id, *, screening_id):
        self.dispatch_attempts.append(request_id)
        previous = self.dispatched.setdefault(request_id, screening_id)
        assert previous == screening_id
        self.deliveries[request_id]['stages']['runtime_evaluation']['status'] = 'queued'
        if self.interrupt == request_id:
            self.interrupt = None
            raise RuntimeError('Interrupted after dispatch')

    def screening_report(self, request_id, stage):
        return self.reports.get(request_id, {'state': 'pending'})


def performance_contract(stage, prompts=None):
    tokens, repeats = PERFORMANCE_STAGES[stage]
    lengths = (35, 46, 64) if stage == 'stage2a' else (512, 2048, 8192)
    prompts = prompts or [f'{stage}-prompt-{length}' for length in lengths]
    panel_digest = digest_of(prompts)
    panel = [dict(id=f'{stage}-{i}', input='panel',
                  params=dict(prompt=prompt, n_predict=tokens, temperature=0, stream=True,
                              cache_prompt=False, ignore_eos=True),
                  expect=dict(rendered_prompt_tokens=length))
             for i, (prompt, length) in enumerate(zip(prompts, lengths, strict=True))]
    contract = dict(workload=dict(tool='llama-server', requests=panel), inputs={'panel': {'sha256': panel_digest}},
                    measurement={'metrics': {metric: {'unit': unit} for metric, unit in PERFORMANCE_METRICS.items()}})
    test = dict(id=stage, workload=dict(ref='panel', sha256=panel_digest), profiled=False, repeats=repeats)
    return contract, [test]


def campaign(tmp_path, count=10, *, delivery_offset=0):
    manager = FakeManager()
    options = (SlotOption('stock'), *(SlotOption(f'choice{i}') for i in range(count)))
    slot = SlotSpec('C_kernel', ('kernel.cpp',), options)
    pack_sha = '1' * 64
    stock_sha = '2' * 64
    manifest = export_screening_handoff(
        tmp_path / 'handoff.json', campaign_id='granite', model_id='test-pack', model_sha256=pack_sha,
        base_commit='fixture', slots=(slot,), tier1_combos=[VariantCombo(((slot, option),)) for option in options],
        model_fully_resident=True, target_profile='bluezone-sm89',
    )
    plan = dict(handoff_manifest=manifest, deliveries=[])
    for i, option in enumerate(options[1:]):
        choices = {'C_kernel': option.name}
        slot_index = i + delivery_offset
        request_ids = {stage: f'labreq-{3 * slot_index + j:016x}' for j, stage in enumerate(STAGES)}
        plan['deliveries'].append(dict(choices=choices, requests=request_ids))
        for stage, request_id in request_ids.items():
            record = dict(
                request_id=request_id, package_id='package-' + request_id, task_id='screening-fixture',
                package_schema=PACKAGE_V2_SCHEMA, target_profile='bluezone-sm89', target_id=f'gpu-slot-{slot_index % 2}',
                agent_request_id=request_id, candidate_id=option.name, engine_id=f'engine{i}', role='candidate',
                model={'pack_manifest_sha256': pack_sha},
                release={'document': {'pack': {'members': []}, 'launch': {'arms': {'candidate': {}, 'stock': {}}}},
                         'digest': '3' * 64},
                assembly_receipt={'executable': {'sha256': f'{i:064x}'}, 'image_digest': 'sha256:' + '3' * 64,
                                  'container_entrypoint': '/opt/llamacpp/llama-server'},
                arm={'id': 'candidate', 'args': ['--ctx-size', '9216'], 'env': {'LLAMA_ENABLE_KERNEL': '1'}},
                stages={name: {'status': status} for name, status in (
                    ('image_assembly', 'completed'), ('model_readiness', 'completed'), ('runtime_evaluation', 'pending'),
                )}, extensions={},
            )
            if stage == 'stage1':
                contract = dict(schema='factory.contract/2', contract_id='stage1', target=dict(profile='bluezone-sm89'),
                                arms=[dict(id='stock', role='baseline'), dict(id='candidate', role='candidate')],
                                correctness=dict(equivalence='bit_exact_tokens', reference=dict(arm='stock'), checks=[]),
                                measurement=dict(metrics={}), workload={'tool': 'llama-server', 'requests': [
                    {'id': f'probe-{index}', 'params': dict(prompt=prompt, n_predict=16, temperature=0, seed=42)}
                    for index, prompt in enumerate(('probe', 'probe extended'))
                ]}, extensions={PAIRED_VERIFICATION_EXTENSION: dict(
                    handoff_manifest=manifest, handoff_choices=choices, env_gate='LLAMA_ENABLE_KERNEL',
                    marker='fixture marker', pack_sha256=pack_sha,
                    baseline_image_id=f'sha256:{stock_sha}',
                )})
                record['tests'] = []
            else:
                contract, record['tests'] = performance_contract(stage)
                record['extensions'][WAVE_COMPARISON_EXTENSION] = dict(
                    screening_stage=stage, gate_policy='bit_exact',
                    baseline=dict(id='stock', executable_sha256=stock_sha, args=[], env={}),
                )
            record['contract'] = {'id': stage, 'document': contract, 'sha256': digest_of(contract)}
            manager.deliveries[request_id] = record
    return manager, plan


def report(stage, *, gate_pass=True, rate=120, memory=1000, other_gpu=False):
    result = dict(state='reported', valid=True, verdict='pass', body={'outcome': 'completed'},
                  report_sha256=digest_of([stage, gate_pass, rate, memory]))
    if stage == 'stage1':
        result['evidence'] = dict(gate_policy='bit_exact', checks={
            'candidate_activation': {'verdict': 'pass' if gate_pass else 'fail'},
            'candidate_opt_out': {'verdict': 'pass'}, 'greedy_token_parity': {'verdict': 'pass'},
        })
        return result
    contract, _ = performance_contract(stage)
    output, repeats = PERFORMANCE_STAGES[stage]
    live = {}
    for arm, speed, peak in (('stock', 100, 1000), ('candidate', rate, memory)):
        live[arm] = dict(peak_memory_boundary='nvidia_smi_sampled_process_vram', peak_memory=[peak], requests={
            row['id']: dict(completions=[
                dict(repeat=repeat, tokens_predicted=output, tokens_evaluated=row['expect']['rendered_prompt_tokens'],
                     decode_tokens_per_second=speed, client_ttft_ms=4)
                for repeat in range(1, repeats + 1)
            ]) for row in contract['workload']['requests']
        })
    result['evidence'] = dict(
        live={'compiled_tests': {stage: {'arms': live}}},
        execution={'compiled_tests': {stage: {'arms': {
            'stock': {'native_gpu': {'device_uuid': 'GPU-a'}},
            'candidate': {'native_gpu': {'device_uuid': 'GPU-b' if other_gpu else 'GPU-a'}},
        }}}},
    )
    return result


def test_screening_advances_only_gated_candidates_and_confirms_three_finalists(tmp_path):
    manager, plan = campaign(tmp_path)
    screenings = LabScreenings(manager, tmp_path / 'campaigns')
    state = screenings.register(plan)
    screening_id = state['screening_id']
    assert screenings.register(plan) == state
    assert state['state'] == 'registered'
    assert state['matrix_applicability'] == {'expert_offload': 'inapplicable_fully_resident'}
    deliveries = [delivery['requests'] for delivery in plan['deliveries']]
    screenings.tick()
    assert set(manager.dispatched) == {delivery['stage1'] for delivery in deliveries}
    manager.reports.update({delivery['stage1']: report('stage1', gate_pass=i != 0) for i, delivery in enumerate(deliveries)})
    screenings.tick()
    assert {delivery['stage2a'] for delivery in deliveries if delivery['stage2a'] in manager.dispatched} == {
        delivery['stage2a'] for delivery in deliveries[1:]
    }
    for i, delivery in enumerate(deliveries[1:], start=1):
        speed = 90 if i == 1 else 111 if i == 9 else 110 + 5 * i
        manager.reports[delivery['stage2a']] = report('stage2a', rate=speed, memory=1000 + 64 * i)
    screenings.tick()
    midpoint = screenings.get(screening_id)
    assert midpoint['screening_timing'] | {'seconds': None} == dict(
        seconds=None, single_slot_candidates=10, complete=True, meets_target=True,
    )
    assert [midpoint['candidates'][key]['candidate_id'] for key in midpoint['finalists']] == ['choice8', 'choice7', 'choice6']
    assert [{key: row[key] for key in ('slot', 'option', 'reason')} for row in midpoint['screened_out']] == [
        {'slot': 'C_kernel', 'option': 'choice0', 'reason': 'stage1_gate_failed'},
        {'slot': 'C_kernel', 'option': 'choice1', 'reason': 'no_positive_main_effect'},
    ]
    assert {delivery['stage2b'] for delivery in deliveries if delivery['stage2b'] in manager.dispatched} == {
        deliveries[i]['stage2b'] for i in (6, 7, 8)
    }
    for i in (6, 7, 8):
        manager.reports[deliveries[i]['stage2b']] = report('stage2b', other_gpu=i == 7)
    screenings.tick()
    complete = screenings.get(screening_id)
    states = {row['candidate_id']: row['stages'] for row in complete['candidates'].values()}
    assert complete['state'] == 'completed_with_errors'
    assert states['choice0']['stage1']['reason'] == 'stage1_gate_failed'
    assert states['choice1']['stage2a']['reason'] == 'no_positive_main_effect'
    assert states['choice9']['stage2b']['status'] == 'skipped'
    assert states['choice8']['stage2b']['paired_bootstrap_ci']['point_ratio'] == pytest.approx(1.2)
    assert states['choice7']['stage2b']['reason'] == 'invalid_screening_evidence'


def test_registered_campaign_owns_requests_and_resumes_after_interrupted_dispatch(tmp_path):
    manager, plan = campaign(tmp_path, count=2)
    storage = tmp_path / 'campaigns'
    screenings = LabScreenings(manager, storage)
    state = screenings.register(plan)
    alternative = dict(plan, deliveries=list(reversed(plan['deliveries'])))
    with pytest.raises(ValueError, match='owned by a different screening campaign'):
        screenings.register(alternative)
    first = plan['deliveries'][0]['requests']['stage1']
    manager.interrupt = first
    screenings.tick()
    restarted = LabScreenings(manager, storage)
    assert restarted.owner(first) == state['screening_id']
    checkpoint = restarted.register(plan)
    assert sorted(row['stages']['stage1']['status'] for row in checkpoint['candidates'].values()) == ['queued', 'waiting']
    restarted.tick()
    assert len(manager.dispatched) == 2
    assert len(manager.dispatch_attempts) == 3
    assert manager.dispatch_attempts.count(first) == 2
    assert {row['stages']['stage1']['status'] for row in restarted.get(state['screening_id'])['candidates'].values()} == {'queued'}


@pytest.mark.parametrize(('count', 'eligible'), [(9, False), (10, True), (15, True), (16, False)])
def test_timing_target_only_covers_the_specified_cohort_sizes(tmp_path, count, eligible):
    manager, plan = campaign(tmp_path, count=count)
    screenings = LabScreenings(manager, tmp_path / 'campaigns')
    screening_id = screenings.register(plan)['screening_id']
    screenings.tick()
    for delivery in plan['deliveries']:
        manager.reports[delivery['requests']['stage1']] = report('stage1', gate_pass=False)
    screenings.tick()
    state = screenings.get(screening_id)
    assert state['state'] == 'completed'
    assert not state['finalists']
    assert state['screening_timing']['complete'] is True
    assert state['screening_timing']['meets_target'] is eligible
    assert len(manager.dispatch_attempts) == count


@pytest.mark.parametrize('error', ['target', 'engine_digest', 'handoff_digest', 'heldout_overlap'])
def test_screening_admission_rejects_unenrolled_or_mismatched_deliveries(tmp_path, error):
    manager, plan = campaign(tmp_path, count=2)
    request = plan['deliveries'][0]['requests']['stage2b']
    if error == 'target':
        del manager.deliveries[request]['target_id']
        expected = 'prepared Bluezone candidate delivery'
    elif error == 'engine_digest':
        manager.deliveries[request]['assembly_receipt']['executable']['sha256'] = 'f' * 64
        expected = 'same sealed candidate'
    elif error == 'handoff_digest':
        plan['handoff_manifest']['manifest_sha256'] = 'f' * 64
        expected = 'handoff manifest digest mismatch'
    else:
        for delivery in plan['deliveries']:
            record = manager.deliveries[delivery['requests']['stage2b']]
            contract, record['tests'] = performance_contract('stage2b', ['probe', 'held-out-mid', 'held-out-long'])
            record['contract']['document'] = contract
        expected = 'Held-out prompts overlap'
    screenings = LabScreenings(manager, tmp_path / 'campaigns')
    with pytest.raises(ValueError, match=expected):
        screenings.register(deepcopy(plan))
    assert not manager.dispatched


def test_performance_packages_seal_valid_stage_contracts_without_mutating_source(tmp_path):
    manager, plan = campaign(tmp_path, count=1)
    record = manager.deliveries[plan['deliveries'][0]['requests']['stage1']]
    document = record['contract']['document']
    document.update(schema='factory.contract/2', contract_id='stage1', version=1, title='Candidate gate',
                    purpose='Check that the candidate activates and preserves the stock result.',
                    scope=dict(covers=['Kernel activation'], excludes=[]), target=dict(profile='bluezone-sm89'),
                    subject=dict(engine=dict(name='llama-server', revision='fixture')), execution=dict(by='lab_agent'),
                    arms=[dict(id='stock', role='baseline', summary='Pinned stock'),
                          dict(id='candidate', role='candidate', summary='Screened candidate')],
                    correctness=dict(equivalence='bit_exact_tokens', reference=dict(arm='stock'), checks=[]),
                    measurement=dict(primary='client_ttft_ms', protocol=dict(repeats=1, order='sequential'),
                                     metrics={'client_ttft_ms': dict(unit='ms', better='lower', how='Client timing')}))
    document['workload'].update(tool='llama-server', argv=[])
    for index, request in enumerate(document['workload']['requests'], start=1):
        request['id'] = f'probe-{index}'
    contract_v2.validate(document)
    arm = deepcopy(record['arm'])
    arm['env']['LLAMA_ENABLE_KERNEL'] = '0'
    stage1 = seal_lab_package_v2(dict(
        schema=PACKAGE_V2_SCHEMA, origin=dict(run_id='run', task_id='task', node_id='node', candidate_id='choice0'),
        contract=dict(id='stage1', sha256=digest_of(document), document=document),
        compiled_engine=dict(archive=dict(sha256='a' * 64, size=1), builder_receipt=dict(sha256='b' * 64, size=1)),
        lab_task=dict(lab_task_id='candidate-gate', purpose='verify', lab_profile='bluezone-sm89',
                      assembly_recipe=dict(ref='llama-bluezone-native-runtime', sha256='c' * 64),
                      model=dict(pack_manifest_size=1, **record['model']), arm=arm, tests=[
                          dict(id='gate', profiled=False, repeats=1, workload=dict(ref='gate', sha256='d' * 64),
                               benchmark=dict(ref='llama-server', sha256='e' * 64)),
                      ]),
    ))
    stock = dict(id='stock', executable_sha256='2' * 64, args=['--ctx-size', '9216'], env={})
    panels = {stage: [dict(prompt=row['params']['prompt'], tokens=row['expect']['rendered_prompt_tokens'])
                      for row in performance_contract(stage)[0]['workload']['requests']]
              for stage in PERFORMANCE_STAGES}
    packages = performance_packages(stage1, stock, panels, 'f' * 64)
    assert set(packages) == set(PERFORMANCE_STAGES)
    assert validate_lab_package_v2(stage1)['arm']['env']['LLAMA_ENABLE_KERNEL'] == '0'
    assert len({stage1['package_id'], *(package['package_id'] for package in packages.values())}) == 3
    for stage, package in packages.items():
        receipt = validate_lab_package_v2(package)
        document = contract_v2.validate(receipt['contract']['document'])
        assert document['correctness']['reference']['arm'] == 'stock'
        assert receipt['model'] == stage1['lab_task']['model']
        assert receipt['arm']['env']['LLAMA_ENABLE_KERNEL'] == '1'
        assert receipt['extensions'][WAVE_COMPARISON_EXTENSION]['screening_stage'] == stage
        assert receipt['tests'][0]['benchmark']['sha256'] == 'f' * 64
        assert len(performance_panel(document, receipt['tests'], stage)) == 3
