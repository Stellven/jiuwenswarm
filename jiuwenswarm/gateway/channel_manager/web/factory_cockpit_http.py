"""Unified 3-Loop Software Factory Cockpit BFF HTTP routes (``/api/factory/cockpit/*``).

Aggregates Loop 1 (Factory), Loop 2 (Lab), Loop 3 (Software Factory RSI), and reserved
future extension slots behind the Studio FastAPI server without weakening process
isolation or exposing server-side Bearer / Operator tokens to browser clients.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse

from jiuwenswarm.factory.reviewer_preflight import ReviewerPreflightError
from jiuwenswarm.factory import lab_mailbox, tla_check
from jiuwenswarm.factory.cc_catalog import (
    build_cc_factory_catalog,
    ingest_external_repo_recipe,
)
from jiuwenswarm.factory.model_catalog import (
    build_model_catalog,
    default_registry_path,
    register_model_entry,
)
from jiuwenswarm.factory.cockpit_adapters import (
    BridgeHttpError,
    CockpitAggregator,
    ContinuousRunController,
    FactoryLoopAdapter,
    LabBridgeAdapter,
    RsiBridgeAdapter,
    public_cockpit_value,
)
from jiuwenswarm.factory.cockpit_slots import (
    SlotNotFoundError,
    SlotNotReadyError,
    SlotRegistry,
    default_slot_registry,
)
from jiuwenswarm.gateway.channel_manager.web.factory_planner_http import (
    MAX_BODY,
    check_origin,
)

PREFIX = '/api/factory/cockpit'
FRESH_BLUEZONE_ROUTE = PREFIX + '/continuous-runs/fresh-bluezone'


def _check_fresh_operator(request: Request):
    if not getattr(request.state, 'cockpit_operator_authenticated', False):
        raise HTTPException(403, 'Fresh Bluezone launch requires an authenticated writable operator Cockpit')
    check_origin(request)
    origin = request.headers.get('origin')
    if origin:
        try:
            parsed = urlsplit(origin)
            same = (parsed.scheme == request.url.scheme and parsed.hostname == request.url.hostname
                    and (parsed.port or (443 if parsed.scheme == 'https' else 80))
                    == (request.url.port or (443 if request.url.scheme == 'https' else 80))
                    and not (parsed.path or parsed.query or parsed.fragment or parsed.username or parsed.password))
        except ValueError:
            same = False
        if not same:
            raise HTTPException(403, 'Fresh Bluezone launch requires the Cockpit origin')


async def _read_optional_json(request: Request, *, max_bytes: int = MAX_BODY) -> dict[str, Any]:
    raw = await request.body()
    if len(raw) > max_bytes:
        raise HTTPException(413, 'Request body is too large')
    if not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        raise HTTPException(400, 'Expected a JSON object') from None
    if not isinstance(parsed, dict):
        raise HTTPException(400, 'Expected a JSON object')
    return parsed


class FactoryCockpitService:
    """Service facade backing ``/api/factory/cockpit/*`` endpoints."""

    def __init__(
        self,
        *,
        intent_service: Any = None,
        planner_service: Any = None,
        scheduler_service: Any = None,
        factory_service: Any = None,
        lab_adapter: LabBridgeAdapter | None = None,
        rsi_adapter: RsiBridgeAdapter | None = None,
        slot_registry: SlotRegistry | None = None,
        wave_executor: Any = None,
    ):
        self.factory_adapter = FactoryLoopAdapter(
            intent_service=intent_service,
            planner_service=planner_service,
            scheduler_service=scheduler_service,
            factory_service=factory_service,
            extra_store_dirs=[wave_executor.root] if wave_executor is not None else None,
        )
        self.lab_adapter = lab_adapter or LabBridgeAdapter()
        self.rsi_adapter = rsi_adapter or RsiBridgeAdapter()
        self.slot_registry = slot_registry or default_slot_registry()
        self.continuous_controller = ContinuousRunController(
            factory_adapter=self.factory_adapter, wave_executor=wave_executor,
        )
        self.aggregator = CockpitAggregator(
            factory_adapter=self.factory_adapter,
            lab_adapter=self.lab_adapter,
            rsi_adapter=self.rsi_adapter,
            slot_registry=self.slot_registry,
            continuous_controller=self.continuous_controller,
        )

    def _secrets(self) -> tuple[str, ...]:
        return (*self.lab_adapter.secrets(), *self.rsi_adapter.secrets())

    def snapshot(self) -> dict[str, Any]:
        return self.aggregator.snapshot()

    def lineage(self, ref_id: str) -> dict[str, Any]:
        try:
            chain = self.aggregator.lineage(ref_id)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        if chain is None:
            raise HTTPException(404, f'No cross-loop lineage found for {ref_id}')
        return chain

    def lab_requests(self) -> dict[str, Any]:
        factory_data = self.factory_adapter.collect()
        lab_data = self.lab_adapter.collect(stored_lab_requests=factory_data.get('stored_lab_requests'))
        return public_cockpit_value(lab_data, extra_secrets=self._secrets())

    def lab_request_detail(self, req_id: str) -> dict[str, Any]:
        try:
            detail = self.lab_adapter.get_request_detail(req_id, factory_adapter=self.factory_adapter)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        if detail is None:
            raise HTTPException(404, f'Unknown Lab request: {req_id}')
        return public_cockpit_value(detail, extra_secrets=self._secrets())

    def export_lab_custody(self, req_id: str) -> dict[str, Any]:
        try:
            result = self.lab_adapter.export_custody(req_id, factory_adapter=self.factory_adapter)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        except FileNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None
        return public_cockpit_value(result, extra_secrets=self._secrets())

    def custody_archive_path(self, export_id: str):
        try:
            return self.lab_adapter.resolve_custody_archive(export_id)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        except FileNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None

    def rsi_status(self) -> dict[str, Any]:
        return self.rsi_adapter.get_status()

    def rsi_run_evidence(self, run_id: str) -> dict[str, Any]:
        try:
            return self.rsi_adapter.get_run_evidence(run_id)
        except BridgeHttpError as exc:
            raise HTTPException(exc.status_code, public_cockpit_value(exc.message, extra_secrets=self._secrets())) from None

    def rsi_orchestration(self, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            return self.rsi_adapter.post_orchestration(payload)
        except BridgeHttpError as exc:
            detail = exc.payload if isinstance(exc.payload, dict) else {
                'error': public_cockpit_value(exc.message, extra_secrets=self._secrets()),
            }
            raise HTTPException(exc.status_code, detail) from None

    def slots(self) -> dict[str, Any]:
        return public_cockpit_value(self.slot_registry.list_envelope(), extra_secrets=self._secrets())

    def invoke_slot(self, slot_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            res = self.slot_registry.invoke_slot(
                slot_id,
                payload,
                context={
                    'factory_adapter': self.factory_adapter,
                    'lab_adapter': self.lab_adapter,
                    'rsi_adapter': self.rsi_adapter,
                },
            )
            return public_cockpit_value(res, extra_secrets=self._secrets())
        except SlotNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None
        except BridgeHttpError as exc:
            detail = exc.payload if isinstance(exc.payload, dict) else {
                'error': public_cockpit_value(exc.message, extra_secrets=self._secrets()),
            }
            raise HTTPException(exc.status_code, public_cockpit_value(detail, extra_secrets=self._secrets())) from None
        except (ValueError, lab_mailbox.MailboxError) as exc:
            raise HTTPException(400, public_cockpit_value(str(exc), extra_secrets=self._secrets())) from None

    def continuous_runs_status(self) -> dict[str, Any]:
        return public_cockpit_value(self.continuous_controller.status(), extra_secrets=self._secrets())

    def start_continuous_run(self, payload: dict[str, Any], release_gate=None) -> dict[str, Any]:
        try:
            res = (self.continuous_controller.start_campaign(payload, release_gate=release_gate)
                   if release_gate else self.continuous_controller.start_campaign(payload))
            return public_cockpit_value(res, extra_secrets=self._secrets())
        except ReviewerPreflightError as exc:
            raise HTTPException(400, exc.detail) from None
        except tla_check.PlannerRuntimeError as exc:
            raise HTTPException(400, {'code': exc.code, 'message': str(exc)}) from None
        except ValueError as exc:
            from jiuwenswarm.factory.release_gate.contract import GateError
            if isinstance(exc, GateError):
                raise HTTPException(409 if exc.state == 'pending' else 400,
                                    {'state': exc.state, 'reason': exc.reason}) from None
            raise HTTPException(400, public_cockpit_value(str(exc), extra_secrets=self._secrets())) from None

    def start_fresh_bluezone(self, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            return public_cockpit_value(self.continuous_controller.start_campaign(payload, fresh=True),
                                        extra_secrets=self._secrets())
        except ReviewerPreflightError as exc:
            raise HTTPException(400, exc.detail) from None
        except tla_check.PlannerRuntimeError as exc:
            raise HTTPException(400, {'code': exc.code, 'message': str(exc)}) from None
        except (OSError, ValueError) as exc:
            detail = str(exc) if isinstance(exc, ValueError) else 'Fresh Bluezone prerequisites are unavailable'
            raise HTTPException(400, public_cockpit_value(detail, extra_secrets=self._secrets())) from None

    def stop_continuous_run_after_current(self, campaign_id: str) -> dict[str, Any]:
        try:
            res = self.continuous_controller.stop_after_current(campaign_id)
            return public_cockpit_value(res, extra_secrets=self._secrets())
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from None

    def wave_artifact_path(self, wave_id: str, filename: str):
        try:
            return self.factory_adapter.resolve_wave_artifact(wave_id, filename)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        except FileNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None

    def wave_cdr_report(self, wave_id: str) -> dict[str, Any]:
        try:
            payload = self.factory_adapter.wave_cdr_report(wave_id)
            return public_cockpit_value(payload, extra_secrets=self._secrets())
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        except FileNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None

    def wave_benchmark_row(self, wave_id: str, filename: str, row: int):
        # Return the same public projection used by the charts. Raw results files
        # can contain runner environment and request content.
        waves = self.factory_adapter._scan_cdr_waves()['waves']
        for wave in waves:
            if wave['wave_id'] != wave_id:
                continue
            for candidate in wave['candidates']:
                provenance = candidate['benchmark_provenance']
                if provenance['receipt'] == filename and provenance['row'] == row:
                    return public_cockpit_value({
                        'wave_id': wave_id, 'receipt': filename, 'row': row, 'result': candidate,
                    }, extra_secrets=self._secrets())
        raise HTTPException(404, 'Benchmark receipt row is unavailable')

    def _cc_factory_store_home(self) -> Path:
        roots = self.factory_adapter._extra_store_roots()
        if roots:
            return roots[0] / '.cc-factory'
        return Path.home() / '.jiuwenswarm' / 'factory-cc-catalog'

    def cc_factory_catalog(self) -> dict[str, Any]:
        factory_data = self.factory_adapter.collect()
        cdr = factory_data.get('cdr_waves') if isinstance(factory_data.get('cdr_waves'), dict) else {}
        waves = cdr.get('waves') if isinstance(cdr.get('waves'), list) else []
        rsi_data = self.rsi_adapter.get_status()
        receipt_dirs = [self._cc_factory_store_home(), *self.factory_adapter._extra_store_roots()]
        payload = build_cc_factory_catalog(
            waves=waves,
            rsi_loop=rsi_data,
            receipt_dirs=receipt_dirs,
            operator_enabled=True,
        )
        return public_cockpit_value(payload, extra_secrets=self._secrets())

    def cc_factory_ingest(self, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            preview = ingest_external_repo_recipe(payload, store_home=self._cc_factory_store_home())
            return public_cockpit_value(preview, extra_secrets=self._secrets())
        except ValueError as exc:
            raise HTTPException(400, public_cockpit_value(str(exc), extra_secrets=self._secrets())) from None

    def _model_registry_path(self) -> Path:
        roots = self.factory_adapter._extra_store_roots()
        return default_registry_path(roots)

    def models_catalog(self) -> dict[str, Any]:
        payload = build_model_catalog(registry_path=self._model_registry_path())
        return public_cockpit_value(payload, extra_secrets=self._secrets())

    def register_model(self, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            entry = register_model_entry(payload, registry_path=self._model_registry_path())
            catalog = build_model_catalog(registry_path=self._model_registry_path())
            return public_cockpit_value({
                'ok': True,
                'entry': entry,
                'catalog': catalog,
            }, extra_secrets=self._secrets())
        except ValueError as exc:
            raise HTTPException(400, public_cockpit_value(str(exc), extra_secrets=self._secrets())) from None


def attach_cockpit_routes(
    app: FastAPI,
    service: FactoryCockpitService | None = None,
    *,
    intent_service: Any = None,
    planner_service: Any = None,
    scheduler_service: Any = None,
    factory_service: Any = None,
    lab_adapter: LabBridgeAdapter | None = None,
    rsi_adapter: RsiBridgeAdapter | None = None,
    slot_registry: SlotRegistry | None = None,
    wave_executor: Any = None,
) -> FactoryCockpitService:
    """Mount the 3-Loop Cockpit BFF routes under ``/api/factory/cockpit``."""
    resolved_service = service or FactoryCockpitService(
        intent_service=intent_service or getattr(app.state, 'factory_intent_service', None),
        planner_service=planner_service or getattr(app.state, 'factory_planner_service', None),
        scheduler_service=scheduler_service or getattr(app.state, 'factory_scheduler_service', None),
        factory_service=factory_service or getattr(app.state, 'factory_service', None),
        lab_adapter=lab_adapter,
        rsi_adapter=rsi_adapter,
        slot_registry=slot_registry,
        wave_executor=wave_executor,
    )

    async def call(fn, *args):
        try:
            return await asyncio.to_thread(fn, *args)
        except HTTPException:
            raise
        except SlotNotReadyError:
            raise
        except Exception as exc:  # noqa: BLE001
            msg = public_cockpit_value(str(exc) or type(exc).__name__, extra_secrets=resolved_service._secrets())
            raise HTTPException(500, str(msg)[:400]) from None

    @app.get(PREFIX + '/snapshot')
    async def cockpit_snapshot():
        return await call(resolved_service.snapshot)

    @app.get(PREFIX + '/lineage/{ref_id}')
    async def cockpit_lineage(ref_id: str):
        return await call(resolved_service.lineage, ref_id)

    @app.get(PREFIX + '/lab/requests')
    async def cockpit_lab_requests():
        return await call(resolved_service.lab_requests)

    @app.get(PREFIX + '/lab/requests/{req_id}')
    async def cockpit_lab_request_detail(req_id: str):
        return await call(resolved_service.lab_request_detail, req_id)

    @app.post(PREFIX + '/lab/requests/{req_id}/export-custody')
    async def cockpit_lab_export_custody(req_id: str, request: Request):
        check_origin(request)
        return await call(resolved_service.export_lab_custody, req_id)

    @app.get(PREFIX + '/lab/custody/{export_id}/download')
    async def cockpit_lab_custody_download(export_id: str):
        archive_path = await call(resolved_service.custody_archive_path, export_id)
        return FileResponse(
            path=archive_path,
            media_type='application/gzip',
            filename=f'{export_id}.tar.gz',
        )

    @app.get(PREFIX + '/rsi/status')
    async def cockpit_rsi_status():
        return await call(resolved_service.rsi_status)

    @app.get(PREFIX + '/rsi/run-evidence/{run_id}')
    async def cockpit_rsi_run_evidence(run_id: str):
        return await call(resolved_service.rsi_run_evidence, run_id)

    @app.post(PREFIX + '/rsi/orchestration')
    async def cockpit_rsi_orchestration(request: Request):
        check_origin(request)
        payload = await _read_optional_json(request, max_bytes=8192)
        return await call(resolved_service.rsi_orchestration, payload)

    @app.get(PREFIX + '/slots')
    async def cockpit_slots():
        return await call(resolved_service.slots)

    @app.post(PREFIX + '/slots/{slot_id}/invoke')
    async def cockpit_slot_invoke(slot_id: str, request: Request):
        check_origin(request)
        payload = await _read_optional_json(request)
        try:
            return await call(resolved_service.invoke_slot, slot_id, payload)
        except SlotNotReadyError as exc:
            return JSONResponse(
                status_code=501,
                content=public_cockpit_value(exc.to_payload(), extra_secrets=resolved_service._secrets()),
            )

    @app.get(PREFIX + '/continuous-runs')
    async def cockpit_continuous_runs_list():
        return await call(resolved_service.continuous_runs_status)

    @app.post(PREFIX + '/continuous-runs')
    async def cockpit_continuous_runs_start(request: Request):
        check_origin(request)
        payload = await _read_optional_json(request, max_bytes=16384)
        prepare = getattr(request.state, 'prepare_release', None)
        if prepare is not None:
            release = await call(prepare, payload)
            return await call(resolved_service.start_continuous_run, payload, release)
        if {'weight_quant', 'kv_cache'} & payload.keys():
            _check_fresh_operator(request)
            return await call(resolved_service.start_fresh_bluezone, payload)
        return await call(resolved_service.start_continuous_run, payload)

    @app.post(FRESH_BLUEZONE_ROUTE)
    async def cockpit_fresh_bluezone_start(request: Request):
        _check_fresh_operator(request)
        payload = await _read_optional_json(request, max_bytes=16384)
        return await call(resolved_service.start_fresh_bluezone, payload)

    @app.post(PREFIX + '/continuous-runs/{campaign_id}/stop-after-current')
    async def cockpit_continuous_runs_stop(campaign_id: str, request: Request):
        check_origin(request)
        return await call(resolved_service.stop_continuous_run_after_current, campaign_id)

    @app.get(PREFIX + '/waves/{wave_id}/cdr')
    async def cockpit_wave_cdr_report(wave_id: str):
        return await call(resolved_service.wave_cdr_report, wave_id)

    @app.get(PREFIX + '/waves/{wave_id}/artifact/{filename:path}')
    async def cockpit_wave_artifact(wave_id: str, filename: str, row: int | None = None):
        if row is not None:
            return await call(resolved_service.wave_benchmark_row, wave_id, filename, row)
        path = await call(resolved_service.wave_artifact_path, wave_id, filename)
        suffix = path.suffix.lower()
        media = (
            'text/html; charset=utf-8' if suffix == '.html'
            else 'application/json; charset=utf-8' if suffix == '.json'
            else 'text/markdown; charset=utf-8' if suffix == '.md'
            else 'text/plain; charset=utf-8'
        )
        headers = {'X-Content-Type-Options': 'nosniff'}
        if suffix == '.html':
            headers['Content-Security-Policy'] = "sandbox; default-src 'none'; style-src 'unsafe-inline'"
        return FileResponse(path=path, media_type=media, headers=headers)

    @app.get(PREFIX + '/cc-factory/catalog')
    async def cockpit_cc_factory_catalog():
        return await call(resolved_service.cc_factory_catalog)

    @app.post(PREFIX + '/cc-factory/ingest')
    async def cockpit_cc_factory_ingest(request: Request):
        check_origin(request)
        payload = await _read_optional_json(request, max_bytes=65536)
        return await call(resolved_service.cc_factory_ingest, payload)

    @app.get(PREFIX + '/models')
    async def cockpit_models_catalog():
        return await call(resolved_service.models_catalog)

    @app.post(PREFIX + '/models/register')
    async def cockpit_models_register(request: Request):
        check_origin(request)
        payload = await _read_optional_json(request, max_bytes=32768)
        return await call(resolved_service.register_model, payload)

    app.state.factory_cockpit_service = resolved_service
    return resolved_service
