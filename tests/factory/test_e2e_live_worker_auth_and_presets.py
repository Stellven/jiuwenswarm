"""Regression tests for Stage 1 strict 4-preset filtering and Stage 3 live worker login handoff."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import shutil

from fastapi import FastAPI
from fastapi.testclient import TestClient

from jiuwenswarm.factory import ai_planner, intent_compiler, node_worker, requirements as req, scheduler_handoff, tla_check
from jiuwenswarm.gateway.channel_manager.web.factory_intent_http import FactoryIntentService, attach_intent_routes
from jiuwenswarm.gateway.channel_manager.web.factory_planner_http import FactoryPlannerService, attach_planner_routes
from jiuwenswarm.gateway.channel_manager.web.factory_scheduler_http import (
    FactorySchedulerService,
    attach_scheduler_routes,
)


SIMPLE_IR = {
    'format': 'factory.plan-ir/1',
    'preflight': [],
    'steps': [
        {
            'id': 'inspect_engine',
            'kind': 'inspect',
            'objective': 'Inspect llama.cpp at pinned revision.',
            'depends_on': [],
        },
        {
            'id': 'integrate_residency',
            'kind': 'integrate',
            'parts': ['residency-policy'],
            'objective': 'Implement bounded offline-ranked NVFP4 expert preloader.',
            'depends_on': ['inspect_engine'],
        },
        {
            'id': 'build_candidate',
            'kind': 'build',
            'objective': 'Package DGX Spark candidate source bundle.',
            'depends_on': ['integrate_residency'],
        },
        {
            'id': 'deliver',
            'kind': 'deliver',
            'objective': 'Deliver sealed candidate release to lab manager.',
            'depends_on': ['build_candidate'],
        },
    ],
}


def test_presets_strictly_exposes_only_official_tasks_with_extra_examples(tmp_path: Path):
    """Extra demo folders under compiler/examples must not leak extra non-official UI buttons."""
    src_onto = intent_compiler.ontology_root()
    onto_copy = tmp_path / 'system-ontology'
    shutil.copytree(src_onto / 'compiler' / 'examples', onto_copy / 'compiler' / 'examples')

    for demo_id in ('muse-nvfp4-task-input-demo', 'extra-non-official-demo'):
        extra_demo = onto_copy / 'compiler' / 'examples' / demo_id
        if extra_demo.exists():
            continue
        shutil.copytree(onto_copy / 'compiler' / 'examples' / 'muse-nvfp4-preload', extra_demo)
        demo_contract = (extra_demo / 'contract.yaml').read_text(encoding='utf-8').replace(
            'id: muse-nvfp4-preload',
            f'id: {demo_id}',
            1,
        )
        (extra_demo / 'contract.yaml').write_text(demo_contract, encoding='utf-8')

    items = intent_compiler.presets(ontology_dir=onto_copy)
    assert [item['id'] for item in items] == list(intent_compiler.OFFICIAL_TASK_ORDER)
    assert len(items) == len(intent_compiler.OFFICIAL_TASK_ORDER) == 5

    app = FastAPI()
    attach_intent_routes(app, FactoryIntentService(root=tmp_path / 'intent', ontology_dir=onto_copy))
    with TestClient(app) as client:
        resp = client.get('/api/factory/intent/presets')
        assert resp.status_code == 200
        ids = [p['id'] for p in resp.json()['presets']]
        assert ids == list(intent_compiler.OFFICIAL_TASK_ORDER)


def test_live_handoff_stages_chatgpt_worker_login_while_rehearse_stays_isolated(tmp_path: Path, monkeypatch):
    """`mode='live'` links a valid ChatGPT sign-in into `<home>/agent-data/subscription/codex-home/auth.json`
    (skipping API-key-only files), whereas `mode='rehearse'` leaves worker auth untouched."""
    _java, tla_jar = tla_check.tools()
    monkeypatch.setenv('FACTORY_TLA2TOOLS', str(tla_jar))
    fake_home = tmp_path / 'operator-home'
    fake_home.mkdir()
    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: fake_home))
    monkeypatch.delenv('FACTORY_WORKER_LOGIN', raising=False)
    monkeypatch.delenv('FACTORY_SCHEDULER_LOGIN', raising=False)
    monkeypatch.delenv('CODEX_HOME', raising=False)

    # API-key-only CLI auth.json is ignored in favor of the valid Studio ChatGPT token login
    cli_auth = fake_home / '.codex' / 'auth.json'
    cli_auth.parent.mkdir(parents=True)
    cli_auth.write_text('{"auth_mode": "apikey", "OPENAI_API_KEY": "sk-test"}', encoding='utf-8')

    data_dir = tmp_path / 'studio-data'
    monkeypatch.setenv('JIUWENSWARM_DATA_DIR', str(data_dir))
    studio_auth = data_dir / 'subscription' / 'codex-home' / 'auth.json'
    studio_auth.parent.mkdir(parents=True)
    studio_auth.write_text(
        json.dumps({'auth_mode': 'chatgpt', 'tokens': {'access_token': 'tok-a', 'id_token': 'tok-i'}}),
        encoding='utf-8',
    )

    preset_yaml = next(p['contract_yaml'] for p in intent_compiler.presets() if p['id'] == 'muse-nvfp4-preload')
    yaml_file = tmp_path / 'muse-nvfp4-preload.contract.yaml'
    yaml_file.write_text(preset_yaml, encoding='utf-8')
    doc = req.load(yaml_file)

    async def invoke(_prompt: str, _system: str) -> dict:
        return {'text': json.dumps(SIMPLE_IR)}

    plan_dir = tmp_path / 'planner' / 'plan-20261202T120000Z-abcdef'
    pstat = asyncio.run(ai_planner.synthesize(doc, plan_dir, invoke=invoke))
    assert pstat['state'] == 'succeeded', pstat

    app = FastAPI()
    attach_planner_routes(app, service=FactoryPlannerService(root=tmp_path / 'planner', invoke=invoke))
    sched_svc = FactorySchedulerService(root=tmp_path / 'sched', planner_root=tmp_path / 'planner')
    attach_scheduler_routes(app, sched_svc)

    origin = {'Origin': 'http://testserver'}
    with TestClient(app) as client:
        # 1. Rehearse init must NOT stage worker login (preserves scheduler-only 503 preflight in rehearse)
        reh = client.post(
            '/api/factory/scheduler/init',
            json={'plan_id': plan_dir.name, 'mode': 'rehearse'},
            headers=origin,
        )
        assert reh.status_code == 201, reh.text
        reh_body = reh.json()
        assert reh_body['worker_login'] == {'prepared': False}
        reh_folder, _, _ = sched_svc._resolve(reh_body['run_id'])
        assert not (reh_folder / scheduler_handoff.WORKER_AUTH_REL).exists()

        # 2. Live init stages the valid Studio ChatGPT login into the fresh run's private worker profile
        live = client.post(
            '/api/factory/scheduler/init',
            json={'plan_id': plan_dir.name, 'mode': 'live'},
            headers=origin,
        )
        assert live.status_code == 201, live.text
        live_body = live.json()
        assert live_body['worker_login'] == {'prepared': True}
        live_folder, _, _ = sched_svc._resolve(live_body['run_id'])
        staged = live_folder / scheduler_handoff.WORKER_AUTH_REL
        assert staged.is_file()
        assert staged.resolve() == studio_auth.resolve()

        # Per-node Codex login sharing works when legacy `_share_login` is present
        if hasattr(node_worker, '_share_login'):
            node_profile = live_folder / 'agent-data-nodes' / 'inspect_engine'
            node_worker._share_login(live_folder / 'agent-data', node_profile)
            node_auth = node_profile / 'subscription' / 'codex-home' / 'auth.json'
            assert node_auth.is_file()
            assert json.loads(node_auth.read_text(encoding='utf-8'))['tokens']['access_token'] == 'tok-a'

        # Verify `POST /runs/{run_id}/start` with `controller_facade=None` passes preflight (202 Accepted)
        # under both legacy Codex worker preflight and PR #30's Jiuwen model API preflight
        from threading import Event
        from jiuwenswarm.factory import scheduler_agent
        from jiuwenswarm.factory.controller import Controller

        monkeypatch.setenv('FACTORY_AGENT_OPENAI_BASE_URL', 'http://127.0.0.1:18999/v1')
        monkeypatch.setenv('FACTORY_ACTOR_MODEL', 'test-actor-model')
        monkeypatch.setenv('FACTORY_SCHEDULER_MODEL', 'test-scheduler-model')
        monkeypatch.setenv('FACTORY_PLANNER_MODEL', 'test-planner-model')
        if hasattr(ai_planner, '_jiuwen_replan_invoke'):
            assert intent_compiler.default_model_invoke() is ai_planner._jiuwen_replan_invoke

        started_evt = Event()
        started_tasks: list[str] = []

        async def stub_run(_ctrl, task_id: str):
            started_tasks.append(task_id)
            started_evt.set()

        monkeypatch.setattr(scheduler_agent, 'unavailable', lambda _home, _tid=None: [])
        monkeypatch.setattr(Controller, 'run', stub_run)
        start_resp = client.post(f'/api/factory/scheduler/runs/{live_body["run_id"]}/start', headers=origin)
        assert start_resp.status_code == 202, start_resp.text
        assert started_evt.wait(2.0)
        assert started_tasks == [live_body['task_id']]
