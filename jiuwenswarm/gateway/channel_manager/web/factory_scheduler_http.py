"""HTTP routes for Stage 3 — ``m2-muk-2`` Scheduler (``/api/factory/scheduler``).

Ingests verified ``graph.json`` deliverables from Stage 2 Planner via
``jiuwenswarm.factory.scheduler_handoff``, initializes real ``Controller`` + SQLite ``Store``
homes registered seamlessly with ``FactoryHttpService`` (so ``/api/factory/runs/{run_id}/*``
works identically), and exposes live ``next_work``, ``finalize_brief``, preliminary->final
node contract admission (`diff`, lossless `edits`, `bound_ccs`, `cc_versions`, `refusals`),
background ``Controller.run`` execution, and operator controls.
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import time
from typing import Any
import uuid

from fastapi import FastAPI, HTTPException, Request

from jiuwenswarm.factory import ai_planner, node_contract, run_pause, scheduler, scheduler_handoff, taskgraph
from jiuwenswarm.factory.controller import Controller
from jiuwenswarm.factory.redact import sanitize
from jiuwenswarm.gateway.channel_manager.web.factory_planner_http import read_json_body

DEV_PROXY_PORT = '5175'  # the local web port: the dev proxy forwards from it to a loopback backend


def _listed(name: str) -> set[str]:
    return {item.strip().rstrip('/').lower() for item in os.environ.get(name, '').split(',') if item.strip()}


def _loopback(address: str) -> bool:
    import ipaddress
    try:
        ip = ipaddress.ip_address((address or '').strip('[]'))
    except ValueError:
        return (address or '').lower() == 'localhost'
    return ip.is_loopback or bool(getattr(ip, 'ipv4_mapped', None) and ip.ipv4_mapped.is_loopback)


def check_origin(request: Request) -> None:
    """Guard for the run-changing scheduler routes (init, finalize, start, operator).

    A browser request must come from the page's own origin. Behind a reverse proxy the page's host reaches us as
    X-Forwarded-Host, honoured only from a trusted proxy (this machine, or an address in FACTORY_TRUSTED_PROXIES),
    since any client can set it; FACTORY_TRUSTED_ORIGINS lists further origins. A request without an Origin is not
    a browser's: it is accepted only from this machine or a trusted proxy."""
    from urllib.parse import urlsplit
    origin = request.headers.get('origin')
    client = request.client.host if request.client else ''
    trusted = _loopback(client) or client.lower() in _listed('FACTORY_TRUSTED_PROXIES')
    if not origin:
        if trusted:
            return
        raise HTTPException(403, 'Scheduler actions without an Origin are accepted only from this machine or a '
                                 'trusted proxy (FACTORY_TRUSTED_PROXIES)')
    parsed = urlsplit(origin)
    host = (request.headers.get('host') or '').lower()
    netloc = parsed.netloc.lower()
    hosts = {host}
    if trusted:
        hosts |= {h.strip().lower() for h in (request.headers.get('x-forwarded-host') or '').split(',') if h.strip()}
    if netloc and netloc in hosts or origin.rstrip('/').lower() in _listed('FACTORY_TRUSTED_ORIGINS'):
        return
    server = host.rsplit(':', 1)[0] if not host.endswith(']') else host
    if _loopback(parsed.hostname or '') and str(parsed.port or '') == DEV_PROXY_PORT and _loopback(server):
        return  # the local dev proxy (5175) forwarding to a loopback backend
    raise HTTPException(403, 'Scheduler actions need a same-origin request')

PREFIX = '/api/factory/scheduler'


def default_root() -> Path:
    if os.environ.get('FACTORY_SCHEDULER_ROOT'):
        return Path(os.environ['FACTORY_SCHEDULER_ROOT']).expanduser().resolve()
    from jiuwenswarm.common.utils import get_user_workspace_dir
    return Path(get_user_workspace_dir()).resolve() / 'factory-scheduler'


def _new_home_name() -> str:
    return time.strftime('sched-%Y%m%dT%H%M%SZ-', time.gmtime()) + uuid.uuid4().hex[:6]


def _read_json(path: Path) -> Any:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except ValueError:
        return None


class FactorySchedulerService:
    """Manage Stage 3 ``m2-muk-2`` Scheduler homes initialized from Planner ``graph.json``."""

    def __init__(
        self,
        root: str | Path | None = None,
        *,
        planner_root: str | Path | None = None,
        factory_service=None,
    ):
        self.root = Path(root).expanduser().resolve() if root else default_root()
        self.root.mkdir(parents=True, exist_ok=True)
        self.planner_root = Path(planner_root).expanduser().resolve() if planner_root else ai_planner.default_root()
        self.factory_service = None
        self.active_controllers: dict[str, asyncio.Task] = {}
        if factory_service is not None:
            self.bind_factory_service(factory_service)

    scheduler_runner = None  # one scheduler agent turn (finalize and the run); tests inject a stand-in

    def bind_factory_service(self, factory_service) -> None:
        self.factory_service = factory_service
        if factory_service is not None and hasattr(factory_service, 'roots'):
            if self.root not in factory_service.roots:
                factory_service.roots = tuple(dict.fromkeys((*factory_service.roots, self.root)))

    def _homes(self) -> list[tuple[str, Path, str, dict[str, Any]]]:
        """Return ``[(run_id, home_path, task_id, handoff_meta)]``, newest first."""
        items: list[tuple[float, str, Path, str, dict[str, Any]]] = []
        if not self.root.is_dir():
            return []
        for folder in self.root.iterdir():
            if not folder.is_dir() or folder.is_symlink() or not (folder / 'factory.sqlite').is_file():
                continue
            meta = _read_json(folder / 'planner_handoff' / 'metadata.json') or {}
            tid = meta.get('task_id')
            if not tid:
                ctrl = Controller(folder)
                try:
                    rows = ctrl.store._db.execute('SELECT task_id FROM tasks ORDER BY created DESC LIMIT 1').fetchall()
                    tid = rows[0][0] if rows else None
                finally:
                    ctrl.store.close()
            if not tid:
                continue
            rid = scheduler_handoff.compute_run_id(folder, tid)
            created = float(meta.get('created_at') or folder.stat().st_mtime)
            items.append((created, rid, folder, tid, meta))
        items.sort(key=lambda t: -t[0])
        return [(rid, folder, tid, meta) for _, rid, folder, tid, meta in items]

    def _resolve(self, run_id: str) -> tuple[Path, str, dict[str, Any]]:
        for rid, folder, tid, meta in self._homes():
            if rid == run_id:
                return folder, tid, meta
        raise HTTPException(404, f'Unknown scheduled run: {run_id}')

    def init_from_payload(self, payload: Any) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise HTTPException(400, 'Expected JSON object')
        plan_id = payload.get('plan_id')
        graph_json = payload.get('graph_json')
        mode = str(payload.get('mode') or 'rehearse')
        req_task_id = payload.get('task_id')
        intent_id = payload.get('intent_run_id')

        if not plan_id and not isinstance(graph_json, dict):
            raise HTTPException(400, 'Expected `plan_id` or `graph_json`')

        if plan_id:
            pid = str(plan_id).strip()
            if not ai_planner.PLAN_ID.fullmatch(pid):
                raise HTTPException(404, f'Unknown planning run: {pid}')
            plan_dir = (self.planner_root / pid).resolve()
            gpath = plan_dir / 'graph.json'
            if plan_dir.parent != self.planner_root or not gpath.is_file():
                raise HTTPException(404, f'Verified graph.json not found for planning run {pid}')
            source: Path | dict[str, Any] = gpath
        else:
            pid = None
            source = graph_json

        home_dir = self.root / _new_home_name()
        try:
            result = scheduler_handoff.ingest_graph_for_scheduler(
                source,
                home_dir,
                mode=mode,
                task_id=str(req_task_id) if req_task_id else None,
                source_plan_id=pid,
                source_intent_id=str(intent_id) if intent_id else None,
            )
        except ValueError as exc:
            import shutil
            shutil.rmtree(home_dir, ignore_errors=True)  # a refused hand-off leaves nothing behind
            raise HTTPException(422, str(exc)) from None

        if self.factory_service is not None:
            self.bind_factory_service(self.factory_service)
        return sanitize(result)

    def listing(self) -> dict[str, Any]:
        rows = []
        for rid, folder, tid, meta in self._homes():
            ctrl = Controller(folder)
            try:
                nw = scheduler.next_work(ctrl.store, tid)
                paused = run_pause.current(ctrl.store, tid)
                finals = scheduler.recorded_finals(ctrl.store, tid)
            finally:
                ctrl.store.close()
            rows.append({
                'run_id': rid,
                'task_id': tid,
                'home_name': folder.name,
                'mode': meta.get('mode', 'rehearse'),
                'created_at': meta.get('created_at'),
                'source_plan_id': meta.get('source_plan_id'),
                'source_intent_id': meta.get('source_intent_id'),
                'controller_running': rid in self.active_controllers,
                'paused': paused,
                'finalized_count': len({r['node_id'] for r in finals}),
                'counts': {
                    'runnable': len(nw.get('runnable') or []),
                    'to_finalize': len(nw.get('to_finalize') or []),
                    'waiting': len(nw.get('waiting') or {}),
                    'done': len(nw.get('done') or []),
                    'held': len(nw.get('held') or []),
                    'delivered': bool(nw.get('delivered')),
                },
            })
        return sanitize({'runs': rows, 'active_controllers': sorted(self.active_controllers)})

    def detail(self, run_id: str) -> dict[str, Any]:
        folder, tid, meta = self._resolve(run_id)
        handoff_graph = _read_json(folder / 'planner_handoff' / 'graph.json') or {}
        handoff_contract = _read_json(folder / 'planner_handoff' / 'contract.json') or {}
        prelim_nodes = {
            n['node_id']: n
            for n in ((node_contract.from_contract(handoff_contract) or {}).get('nodes') or [])
        }

        ctrl = Controller(folder)
        try:
            task = ctrl.store.get_task(tid)
            nw = scheduler.next_work(ctrl.store, tid)
            live_graph = taskgraph.plan_get(ctrl.store, tid)
            paused = run_pause.current(ctrl.store, tid)
            finals = scheduler.recorded_finals(ctrl.store, tid)
            turns = scheduler.turn_outcomes(ctrl.store, tid)
            refusal_rows = ctrl.store._db.execute(
                'SELECT obs_id, "values", created FROM observations WHERE task_id=? AND kind=? ORDER BY created, rowid',
                (tid, scheduler.REFUSAL_KIND),
            ).fetchall()
            attempts_rows = ctrl.store._db.execute(
                'SELECT attempt_id, kind, state, started FROM attempts WHERE task_id=? ORDER BY rowid DESC LIMIT 25',
                (tid,),
            ).fetchall()
        finally:
            ctrl.store.close()

        latest_final_by_node: dict[str, dict[str, Any]] = {}
        for rec in finals:
            latest_final_by_node[rec['node_id']] = rec

        refusals_by_node: dict[str, list[dict[str, Any]]] = {}
        for obs_id, raw_val, created in refusal_rows:
            val = json.loads(raw_val)
            nid = str(val.get('node_id') or '')
            refusals_by_node.setdefault(nid, []).append({
                'id': obs_id,
                'created': created,
                'outcome': val.get('outcome'),
                'problems': val.get('problems') or [],
                'rationale': val.get('rationale'),
                'by': val.get('by'),
            })

        node_contracts_view = []
        for gnode in live_graph.get('nodes') or []:
            nid = gnode['node_id']
            cname = gnode.get('node_contract') or nid
            prelim = prelim_nodes.get(cname)
            frec = latest_final_by_node.get(nid)
            node_contracts_view.append({
                'node_id': nid,
                'kind': gnode.get('kind'),
                'title': gnode.get('title'),
                'state': gnode.get('state'),
                'depends_on': gnode.get('depends_on') or [],
                'hold': gnode.get('hold'),
                'finalized': bool(gnode.get('final_contract') and frec),
                'final_digest': gnode.get('final_contract'),
                'preliminary': prelim,
                'final': frec['final'] if frec else None,
                'diff': frec['diff'] if frec else [],
                'edits': frec['edits'] if frec else None,
                'bound_ccs': (frec['final'].get('work') or {}).get('bound_ccs', []) if frec else [],
                'cc_versions': frec.get('cc_versions', {}) if frec else {},
                'rationale': frec.get('rationale') if frec else None,
                'refusals': refusals_by_node.get(nid, []),
            })

        return sanitize({
            'run_id': run_id,
            'task_id': tid,
            'factory_home': str(folder),
            'mode': meta.get('mode', 'rehearse'),
            'source_plan_id': meta.get('source_plan_id'),
            'source_intent_id': meta.get('source_intent_id'),
            'controller_running': run_id in self.active_controllers,
            'paused': paused,
            'task': task,
            'next_work': nw,
            'graph': live_graph,
            'nodes': node_contracts_view,
            'turns': turns,
            'attempts': [
                {'attempt_id': a[0], 'kind': a[1], 'state': a[2], 'created': a[3]}
                for a in attempts_rows
            ],
            'tlc_provenance': meta.get('tlc_provenance') or {
                'execution_model': handoff_graph.get('execution_model'),
                'verification': handoff_graph.get('verification'),
            },
        })

    def node_brief(self, run_id: str, node_id: str) -> dict[str, Any]:
        folder, tid, _ = self._resolve(run_id)
        ctrl = Controller(folder)
        try:
            brief = scheduler.finalize_brief(ctrl.store, tid, node_id)
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from None
        finally:
            ctrl.store.close()
        return sanitize(brief)

    def finalize(self, run_id: str, payload: Any) -> dict[str, Any]:
        folder, tid, _ = self._resolve(run_id)
        body = payload if isinstance(payload, dict) else {}
        node_id = body.get('node_id')
        final = body.get('final')
        rationale = body.get('rationale')
        preview_only = bool(body.get('preview_only', False))
        try:
            res = scheduler_handoff.finalize_node(
                folder,
                tid,
                node_id=str(node_id) if node_id else None,
                final=final if isinstance(final, dict) else None,
                rationale=str(rationale) if rationale is not None else None,
                preview_only=preview_only,
                runner=self.scheduler_runner,  # None: the scheduler agent (scheduler_agent.run_subprocess)
            )
        except scheduler_handoff.SchedulerUnavailable as exc:
            raise HTTPException(503, {'message': 'The scheduler agent is not available on this machine; finalizing '
                                      'needs it (Preview and an operator-written final do not)',
                                      'problems': exc.problems}) from None
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        return sanitize(res)

    def start_controller(self, run_id: str) -> dict[str, Any]:
        folder, tid, _ = self._resolve(run_id)
        if run_id in self.active_controllers:
            raise HTTPException(409, 'Controller is already running for this scheduled task')
        if self.scheduler_runner is None:  # the run's scheduler agent turns need Codex: refuse now, not mid-run
            from jiuwenswarm.factory.scheduler_agent import unavailable
            if missing := unavailable(folder, tid):
                raise HTTPException(503, {'message': 'The scheduler agent is not available on this machine; the '
                                          'run needs it to finalize its nodes', 'problems': missing})

        ctrl_probe = Controller(folder)
        try:
            task = ctrl_probe.store.get_task(tid)
            grants = list(task.get('allowed_effects') or ['workspace.read', 'workspace.write', 'process.exec'])
        finally:
            ctrl_probe.store.close()

        async def go():
            ctrl = Controller(folder, grants=grants)
            ctrl.scheduler = self.scheduler_runner  # None: the scheduler agent, as for finalize
            try:
                await ctrl.run(tid)
            except Exception as exc:
                log_p = folder / 'sessions' / f'{tid}.controller.error.log'
                log_p.parent.mkdir(parents=True, exist_ok=True)
                log_p.write_text(sanitize(str(exc)) + '\n', encoding='utf-8')
            finally:
                ctrl.store.close()
                self.active_controllers.pop(run_id, None)

        self.active_controllers[run_id] = asyncio.get_running_loop().create_task(go())
        return {'run_id': run_id, 'task_id': tid, 'started': True}

    def operator_action(self, run_id: str, payload: Any) -> dict[str, Any]:
        folder, tid, _ = self._resolve(run_id)
        if not isinstance(payload, dict):
            raise HTTPException(400, 'Expected JSON object')
        action = str(payload.get('action') or '').strip()
        reason = str(payload.get('reason') or 'Operator control from Software Factory UI').strip()[:500]
        node_id = payload.get('node_id')
        ctrl = Controller(folder)
        try:
            if action == 'pause':
                out = ctrl.pause(tid, reason, cancel_jobs=bool(payload.get('cancel_jobs', False)))
            elif action == 'resume':
                out = ctrl.lift_pause(tid, reason) or {'resumed': True}
            elif action in {'hold', 'release', 'reopen'}:
                if not node_id:
                    raise HTTPException(400, f'`node_id` is required for operator action {action!r}')
                out = ctrl.operator(tid, action, str(node_id), reason)
            else:
                raise HTTPException(400, f'Unsupported operator action {action!r}')
            nw = scheduler.next_work(ctrl.store, tid)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        finally:
            ctrl.store.close()
        return sanitize({'action': action, 'result': out, 'next_work': nw})


def attach_scheduler_routes(
    app: FastAPI,
    service: FactorySchedulerService | None = None,
    *,
    factory_service=None,
) -> FactorySchedulerService:
    resolved_factory = factory_service or getattr(app.state, 'factory_service', None)
    service = service or FactorySchedulerService(factory_service=resolved_factory)
    if resolved_factory is not None:
        service.bind_factory_service(resolved_factory)

    async def call(fn, *args):
        try:
            return await asyncio.to_thread(fn, *args)
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(500, sanitize(str(exc) or type(exc).__name__)[:400]) from None

    @app.post(PREFIX + '/init', status_code=201)
    async def init_run(request: Request):
        check_origin(request)
        payload = await read_json_body(request, max_bytes=2 * 1024 * 1024)
        return await call(service.init_from_payload, payload)

    @app.get(PREFIX + '/runs')
    async def listing():
        return await call(service.listing)

    @app.get(PREFIX + '/runs/{run_id}')
    async def detail(run_id: str):
        return await call(service.detail, run_id)

    @app.get(PREFIX + '/runs/{run_id}/nodes/{node_id}/brief')
    async def brief(run_id: str, node_id: str):
        return await call(service.node_brief, run_id, node_id)

    @app.post(PREFIX + '/runs/{run_id}/finalize')
    async def finalize(run_id: str, request: Request):
        check_origin(request)
        try:
            payload = await read_json_body(request)
        except HTTPException:
            payload = {}
        return await call(service.finalize, run_id, payload)

    @app.post(PREFIX + '/runs/{run_id}/start', status_code=202)
    async def start(run_id: str, request: Request):
        check_origin(request)
        return service.start_controller(run_id)

    @app.post(PREFIX + '/runs/{run_id}/operator')
    async def operator(run_id: str, request: Request):
        check_origin(request)
        payload = await read_json_body(request)
        return await call(service.operator_action, run_id, payload)

    app.state.factory_scheduler_service = service
    return service
