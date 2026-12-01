"""HTTP routes for Stage 1 — Intent Compiler (``/api/factory/intent``).

Wraps ``jiuwenswarm.factory.intent_compiler`` (`system-ontology/compiler/intent_compile.py`)
with same-origin checks, background compilation runs, preset materialization, and direct
handoff readiness for the Formal TaskGraph Planner.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import time
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import Response
import yaml

from jiuwenswarm.factory import footage, intent_compiler, requirements as req
from jiuwenswarm.factory.redact import sanitize
from jiuwenswarm.gateway.channel_manager.web.factory_planner_http import check_origin, read_json_body

PREFIX = '/api/factory/intent'


def _read_json(path: Path) -> Any:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except ValueError:
        return None


def _read_text(path: Path) -> str | None:
    if not path.is_file():
        return None
    try:
        return path.read_text(encoding='utf-8')
    except OSError:
        return None


class FactoryIntentService:
    """Serve Stage 1 Intent Compiler runs under ``root``."""

    def __init__(self, root: str | Path | None = None, *, ontology_dir: str | Path | None = None, invoke=None):
        self.root = Path(root).resolve() if root else intent_compiler.default_root()
        self.ontology_dir = Path(ontology_dir).resolve() if ontology_dir else intent_compiler.ontology_root()
        self.invoke = invoke
        self.active: dict[str, asyncio.Task] = {}

    def _directory(self, intent_id: str) -> Path:
        if not intent_compiler.INTENT_ID.fullmatch(intent_id or ''):
            raise HTTPException(404, 'Unknown intent compilation run')
        directory = (self.root / intent_id).resolve()
        if directory.parent != self.root or not directory.is_dir():
            raise HTTPException(404, 'Unknown intent compilation run')
        return directory

    def _status(self, intent_id: str, status: dict[str, Any]) -> dict[str, Any]:
        if status.get('state') in {'pending', 'running'} and intent_id not in self.active:
            return dict(status, state='interrupted', error=status.get('error') or 'Server restarted during compilation')
        return status

    def environment(self) -> dict[str, Any]:
        doc = intent_compiler.doctor(ontology_dir=self.ontology_dir)
        return sanitize({
            'ready': doc['ready'],
            'ontology_dir': doc['ontology_dir'],
            'target': doc['target'],
            'summary': doc['summary'],
            'doctor_output': doc['output'],
            'error': doc.get('error') or doc.get('stderr') or None,
        })

    def presets(self) -> dict[str, Any]:
        return sanitize({'presets': intent_compiler.presets(ontology_dir=self.ontology_dir)})

    def listing(self) -> dict[str, Any]:
        return sanitize({
            'runs': [self._status(r['id'], r) | {'id': r['id']} for r in intent_compiler.runs(self.root)],
            'busy': sorted(self.active),
        })

    def detail(self, intent_id: str) -> dict[str, Any]:
        directory = self._directory(intent_id)
        status = self._status(intent_id, _read_json(directory / 'status.json') or {})
        rounds = []
        rounds_root = directory / 'rounds'
        round_dirs = sorted(
            (p for p in rounds_root.iterdir() if p.is_dir() and p.name.isdigit()),
            key=lambda p: int(p.name),
        ) if rounds_root.is_dir() else []
        for folder in round_dirs:
            res = _read_json(folder / 'result.json') or {}
            rounds.append({
                'round': int(folder.name),
                'finished': bool(res),
                'layer': res.get('layer'),
                'passed': res.get('passed'),
                'errors': res.get('errors') or res.get('error'),
            })
        contract_yaml = _read_text(directory / 'contract.yaml')
        contract_summary = None
        planner_problems: list[str] = []
        if contract_yaml:
            try:
                doc = yaml.safe_load(contract_yaml) or {}
                planner_problems = req.problems(doc)
                if not planner_problems:
                    contract_summary = req.summary_metadata(doc)
            except yaml.YAMLError as exc:
                planner_problems = [f'Invalid YAML: {exc}']

        return sanitize({
            'id': intent_id,
            'status': status,
            'rounds': rounds,
            'request': _read_json(directory / 'request.json'),
            'ground_yaml': _read_text(directory / 'ground.yaml'),
            'decision_yaml': _read_text(directory / 'decision.yaml'),
            'check_txt': _read_text(directory / 'check.txt'),
            'sheet_txt': _read_text(directory / 'sheet.txt'),
            'contract_yaml': contract_yaml,
            'contract_summary': contract_summary,
            'planner_problems': planner_problems,
            'planner_compatible': bool(contract_yaml) and len(planner_problems) == 0,
            'footage_available': (directory / 'footage.jsonl').is_file(),
            'record': _read_json(directory / 'intent-record.json'),
        })

    def footage(self, intent_id: str) -> dict[str, Any]:
        directory = self._directory(intent_id)
        return footage.load_run_footage(directory, include_upstream=False)

    def contract_yaml(self, intent_id: str) -> str:
        directory = self._directory(intent_id)
        con_p = directory / 'contract.yaml'
        if not con_p.is_file():
            raise HTTPException(404, 'Verified contract.yaml not available')
        return con_p.read_text(encoding='utf-8')

    def start(self, payload: Any) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise HTTPException(400, 'Expected JSON object')
        if self.active:
            raise HTTPException(409, 'An intent compilation run is already in progress')

        preset_id = payload.get('preset_id')
        text = payload.get('text')
        input_json = payload.get('input_json')
        slug = payload.get('id') or payload.get('slug')
        target = payload.get('target') or intent_compiler.DEFAULT_TARGET
        repo = payload.get('repo')
        revision = payload.get('revision')

        if not preset_id and not (isinstance(text, str) and text.strip()) and not isinstance(input_json, dict):
            raise HTTPException(400, 'Expected non-empty `text`, `input_json`, or `preset_id`')

        intent_id = intent_compiler.new_intent_id()
        directory = self.root / intent_id
        directory.mkdir(parents=True, exist_ok=False)
        intent_compiler.IntentRun(directory).update(state='pending', created=time.time())

        if preset_id:
            async def go_preset():
                try:
                    await asyncio.to_thread(
                        intent_compiler.materialize_preset,
                        str(preset_id),
                        directory,
                        ontology_dir=self.ontology_dir,
                    )
                except Exception as exc:
                    intent_compiler.IntentRun(directory).update(
                        state='failed', error=sanitize(str(exc))[:400], finished=time.time(),
                    )
                finally:
                    self.active.pop(intent_id, None)

            self.active[intent_id] = asyncio.get_running_loop().create_task(go_preset())
            return {'id': intent_id}

        source_input = input_json if isinstance(input_json, dict) else str(text)

        async def go_compile():
            try:
                await intent_compiler.compile_intent(
                    source_input,
                    directory,
                    slug=str(slug) if slug else None,
                    target=str(target),
                    repo=str(repo) if repo else None,
                    revision=str(revision) if revision else None,
                    ontology_dir=self.ontology_dir,
                    invoke=self.invoke,
                )
            except Exception as exc:
                intent_compiler.IntentRun(directory).update(
                    state='failed', error=sanitize(str(exc))[:400], finished=time.time(),
                )
            finally:
                self.active.pop(intent_id, None)

        self.active[intent_id] = asyncio.get_running_loop().create_task(go_compile())
        return {'id': intent_id}


def attach_intent_routes(app: FastAPI, service: FactoryIntentService | None = None) -> FactoryIntentService:
    service = service or FactoryIntentService()

    async def call(fn, *args):
        try:
            return await asyncio.to_thread(fn, *args)
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(500, sanitize(str(exc) or type(exc).__name__)[:400]) from None

    @app.get(PREFIX + '/environment')
    async def environment():
        return await call(service.environment)

    @app.get(PREFIX + '/presets')
    async def presets():
        return await call(service.presets)

    @app.get(PREFIX + '/runs')
    async def listing():
        return await call(service.listing)

    @app.get(PREFIX + '/runs/{intent_id}')
    async def detail(intent_id: str):
        return await call(service.detail, intent_id)

    @app.get(PREFIX + '/runs/{intent_id}/contract.yaml')
    async def contract_yaml(intent_id: str):
        text = await call(service.contract_yaml, intent_id)
        return Response(
            content=text,
            media_type='application/x-yaml; charset=utf-8',
            headers={'Content-Disposition': 'attachment; filename="contract.yaml"'},
        )

    @app.get(PREFIX + '/runs/{intent_id}/footage')
    async def intent_footage(intent_id: str, format: str = Query('json')):
        bundle = await call(service.footage, intent_id)
        if format == 'jsonl':
            return Response(
                content=footage.render_footage_jsonl(bundle),
                media_type='application/x-ndjson; charset=utf-8',
                headers={'Content-Disposition': f'attachment; filename="{intent_id}-footage.jsonl"'},
            )
        return bundle

    @app.post(PREFIX + '/runs', status_code=202)
    async def start(request: Request):
        check_origin(request)
        payload = await read_json_body(request)
        return service.start(payload)

    app.state.factory_intent_service = service
    return service
