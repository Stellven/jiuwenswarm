"""Tests for Stage 1 + Stage 2 Decision Footage (`factory.footage/1`) causal provenance."""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from jiuwenswarm.ccv2 import ccv2
from jiuwenswarm.factory import ai_planner, cli, footage, intent_compiler, plan_catalog, requirements as req
from jiuwenswarm.gateway.channel_manager.web.factory_intent_http import FactoryIntentService, attach_intent_routes
from jiuwenswarm.gateway.channel_manager.web.factory_planner_http import FactoryPlannerService, attach_planner_routes

REPO = Path(__file__).resolve().parents[2]
ONTOLOGY_EXAMPLE = REPO / 'system-ontology' / 'compiler' / 'examples' / 'muse-nvfp4-preload'


def _write_preloader_cc(cc_root: Path) -> Path:
    bundle = cc_root / 'residency_preloader'
    (bundle / 'components' / 'residency_preloader').mkdir(parents=True, exist_ok=True)
    (bundle / 'GUIDE.md').write_text(
        '# Residency Preloader\n\nPreloads top-K ranked experts from offline N-ranking into expert-cache '
        'before generation under residency-policy with a default-off switch and byte-identical fallback.\n',
        encoding='utf-8',
    )
    (bundle / 'METHOD.md').write_text(
        '# Residency Preloader Method\n\nPre-generation preloading of N-ranking experts with slot arbitration.\n',
        encoding='utf-8',
    )
    (bundle / 'ONTOLOGY.yaml').write_text(
        "id: satay.residency-preloader-ontology\nversion: '0.1'\n"
        'slices:\n  expert_weight_readiness:\n'
        '    purpose: Pre-generation preloading of ranked experts from offline N-ranking into bounded expert-cache.\n',
        encoding='utf-8',
    )
    (bundle / 'components' / 'residency_preloader' / 'component.yaml').write_text(
        'kind: builder_spec\nbase:\n  repo: https://github.com/ggml-org/llama.cpp\n'
        '  commit: 9048bad8d6e3a0f9f1726e238e451181c7e02613\n'
        'change:\n  kind: observability\n  touches: [src/llama-context.cpp, src/llama-moe-cache.cpp]\n'
        'supported:\n  host:\n    name: dgx-spark-gb10\n    arch: aarch64\n    cuda_arch: sm_121\n'
        'acceptance:\n  type: performance\n'
        'modifies_region: [M.expert_weight_range, M.readiness, M.memory_budget]\n'
        'correctness_obligations:\n  - Default-off byte-identical output; offline N-ranking preloading when enabled.\n',
        encoding='utf-8',
    )
    manifest = bundle / 'cc.yaml'
    manifest.write_text(
        "cc: '2'\nid: engine.residency_preloader\nversion: 1.0.0\n"
        'materials:\n  guide:\n    path: GUIDE.md\n  method:\n    path: METHOD.md\n'
        '  ontology:\n    path: ONTOLOGY.yaml\n  spec:\n    path: components/residency_preloader/component.yaml\n'
        "bindings:\n  default:\n    kind: native\n    command: ['{python}', '-c', 'print(1)']\n"
        'capabilities:\n  verify:\n    does: Verify offline-ranked residency-policy expert preloader diff.\n'
        '    takes:\n      checkout: text\n    gives:\n      done: json\n    needs: [python]\n    changes: [workspace.read, process.exec]\n',
        encoding='utf-8',
    )
    ccv2.load(manifest)
    return bundle


def test_stage1_and_stage2_causal_footage_across_gap_tlc_repair_and_http_cli(tmp_path: Path, capsys, monkeypatch):
    """End-to-end footage trace: Intent reject->repair -> Planner gap->resume->TLC counterexample->repair->verified."""
    base_ccs = tmp_path / 'ccs_without_preloader'
    base_ccs.mkdir()
    for item in plan_catalog.CCS.iterdir():
        if item.name != 'expert_residency_preloader':
            (base_ccs / item.name).symlink_to(item.resolve())
    monkeypatch.setattr(plan_catalog, 'CCS', base_ccs)
    plan_catalog.reload(None)
    intent_root = tmp_path / 'intents'
    planner_root = tmp_path / 'plans'
    cc_root = tmp_path / 'cc_overlay'
    intent_id = 'intent-20261130T200000Z-f007a9'
    plan_id = 'plan-20261130T200100Z-f007b2'
    intent_dir = intent_root / intent_id
    plan_dir = planner_root / plan_id

    example_decision = (ONTOLOGY_EXAMPLE / 'decision.yaml').read_text(encoding='utf-8')
    example_request = json.loads((ONTOLOGY_EXAMPLE / 'request.json').read_text(encoding='utf-8'))

    # Stage 1: Round 1 fails parse (also includes a secret token to verify sanitization); Round 2 succeeds
    intent_replies = iter([
        {'text': 'not valid yaml fence; leaked Authorization: Bearer sk-12345678901234567890secret'},
        {'text': f'```yaml\n{example_decision}\n```'},
    ])

    async def mock_intent_llm(_prompt: str, _system: str) -> dict:
        return next(intent_replies)

    intent_status = asyncio.run(
        intent_compiler.compile_intent(
            example_request['description'],
            intent_dir,
            slug='preload-footage-e2e',
            repo=example_request['source']['repository'],
            revision=example_request['source']['revision'],
            invoke=mock_intent_llm,
        )
    )
    assert intent_status['state'] == 'succeeded'

    intent_events = footage.read_footage(intent_dir)
    assert [e['seq'] for e in intent_events] == list(range(1, len(intent_events) + 1))
    intent_event_names = [e['event'] for e in intent_events]
    assert 'intent.request' in intent_event_names
    assert 'intent.grounded' in intent_event_names
    assert 'intent.types_inspected' in intent_event_names
    assert intent_event_names.count('intent.round_evaluated') == 2
    assert intent_event_names[-1] == 'intent.completed'
    raw_intent_jsonl = (intent_dir / 'footage.jsonl').read_text(encoding='utf-8')
    assert 'sk-12345678901234567890secret' not in raw_intent_jsonl
    assert '<redacted>' in raw_intent_jsonl

    # Stage 2: Initial synthesis hits residency-policy capability gap -> parks in awaiting_cc
    starved_ir = {
        'format': 'factory.plan-ir/1',
        'preflight': [],
        'limits': {'build_candidate': {'build_attempts': 0}},
        'steps': [
            {'id': 'inspect_engine', 'kind': 'inspect', 'objective': 'Inspect pinned checkout.', 'depends_on': []},
            {'id': 'integrate_residency', 'kind': 'integrate', 'parts': ['residency-policy'],
             'objective': 'Implement offline-ranked preloader.', 'depends_on': ['inspect_engine']},
            {'id': 'build_candidate', 'kind': 'build', 'objective': 'Build candidate.', 'depends_on': ['integrate_residency']},
            {'id': 'deliver', 'kind': 'deliver', 'objective': 'Deliver bundle.', 'depends_on': ['build_candidate']},
        ],
    }
    repaired_ir = {
        'format': 'factory.plan-ir/1',
        'preflight': [],
        'steps': list(starved_ir['steps']),
    }
    planner_replies = iter([
        {'text': json.dumps(starved_ir), 'identity': 'planner-r1'},
        {'text': json.dumps(repaired_ir), 'identity': 'planner-r2'},
    ])

    async def mock_planner_llm(_prompt: str, _system: str) -> dict:
        return next(planner_replies)

    compiled_contract = req.load(intent_dir / 'contract.yaml')
    try:
        parked = asyncio.run(
            ai_planner.synthesize(
                compiled_contract,
                plan_dir,
                invoke=mock_planner_llm,
                intent_run_id=intent_id,
            )
        )
        assert parked['state'] == 'awaiting_cc'

        _write_preloader_cc(cc_root)
        resumed = asyncio.run(
            ai_planner.resume(
                plan_dir,
                invoke=mock_planner_llm,
                cc_root=cc_root,
            )
        )
        assert resumed['state'] == 'succeeded', resumed
    finally:
        plan_catalog.reload(None)

    plan_events = footage.read_footage(plan_dir)
    assert [e['seq'] for e in plan_events] == list(range(1, len(plan_events) + 1))
    plan_event_names = [e['event'] for e in plan_events]
    assert plan_event_names[:4] == [
        'planner.started',
        'planner.selection',
        'planner.capability_gap',
        'planner.parked_awaiting_cc',
    ]
    assert 'planner.resumed' in plan_event_names
    assert plan_event_names.count('planner.round_evaluated') == 2
    assert plan_event_names[-1] == 'planner.completed'

    round_evs = [e for e in plan_events if e['event'] == 'planner.round_evaluated']
    # Round 1 failed TLC NoStuck with full counterexample trace
    r1_payload = round_evs[0]['payload']
    assert r1_payload['layer'] == 'tla' and r1_payload['passed'] is False
    assert r1_payload['tlc']['passed'] is False
    assert any(run.get('violation') and run['violation'].get('trace') for run in r1_payload['tlc']['runs'])

    # Round 2 repaired limits and passed 2-pass TLC
    r2_payload = round_evs[1]['payload']
    assert r2_payload['passed'] is True
    assert r2_payload['repair_diff']['changed'] is True
    assert r2_payload['repair_diff']['top_level_changes']['limits'] == {
        'before': {'build_candidate': {'build_attempts': 0}},
        'after': None,
    }

    completed_payload = plan_events[-1]['payload']
    assert completed_payload['outcome'] == 'accepted'
    assert completed_payload['graph_tla_sha256']
    assert completed_payload['derivation']
    assert set(completed_payload['outputs']) == {'contract.json', 'plan.json', 'graph.json', 'verification.json', 'task.json'}

    # HTTP endpoints stitch Stage 1 + Stage 2 footage cleanly
    app = FastAPI()
    attach_intent_routes(app, service=FactoryIntentService(root=intent_root))
    attach_planner_routes(app, service=FactoryPlannerService(root=planner_root, intent_root=intent_root))
    client = TestClient(app)

    detail_resp = client.get(f'/api/factory/planner/runs/{plan_id}').json()
    assert detail_resp['footage_available'] is True
    assert 'footage.jsonl' in detail_resp['outputs']

    bundle_resp = client.get(f'/api/factory/planner/runs/{plan_id}/footage')
    assert bundle_resp.status_code == 200
    bundle = bundle_resp.json()
    assert bundle['schema'] == 'factory.footage-bundle/1'
    assert bundle['intent_run_id'] == intent_id
    assert bundle['planner_run_id'] == plan_id
    assert bundle['counts']['intent_events'] == len(intent_events)
    assert bundle['counts']['planner_events'] == len(plan_events)
    assert bundle['counts']['total_events'] == len(intent_events) + len(plan_events)

    no_up_resp = client.get(f'/api/factory/planner/runs/{plan_id}/footage?include_upstream=false').json()
    assert no_up_resp['counts']['intent_events'] == 0
    assert no_up_resp['counts']['total_events'] == len(plan_events)

    ndjson_resp = client.get(f'/api/factory/planner/runs/{plan_id}/footage?format=jsonl')
    assert ndjson_resp.status_code == 200
    ndjson_lines = [json.loads(line) for line in ndjson_resp.text.strip().splitlines()]
    assert len(ndjson_lines) == len(intent_events) + len(plan_events)

    intent_ft_resp = client.get(f'/api/factory/intent/runs/{intent_id}/footage')
    assert intent_ft_resp.status_code == 200
    assert intent_ft_resp.json()['counts']['intent_events'] == len(intent_events)

    # CLI entrypoints: both `python -m jiuwenswarm.factory.ai_planner footage` and `cli.main(['footage', ...])`
    proc = subprocess.run(
        [sys.executable, '-m', 'jiuwenswarm.factory.ai_planner', 'footage', str(plan_dir), '--intent-root', str(intent_root), '--json'],
        cwd=REPO,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    cli_bundle = json.loads(proc.stdout)
    assert cli_bundle['counts']['total_events'] == len(intent_events) + len(plan_events)

    monkeypatch.setattr(cli, 'check_legacy_config_or_exit', lambda: None)
    capsys.readouterr()
    with pytest.raises(SystemExit) as cli_exit:
        cli.main(['footage', str(plan_dir), '--intent-root', str(intent_root)])
    assert cli_exit.value.code == 0
    human_out = capsys.readouterr().out
    assert f'intent={intent_id} -> planner={plan_id}' in human_out
    assert 'repaired_ir=true' in human_out
