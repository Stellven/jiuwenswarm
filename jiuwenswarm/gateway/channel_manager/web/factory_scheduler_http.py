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
from fastapi.responses import Response

from jiuwenswarm.factory import (
    ai_planner,
    node_contract,
    release as release_mod,
    run_pause,
    run_record as run_record_mod,
    scheduler,
    scheduler_actions,
    scheduler_handoff,
    taskgraph,
)
from jiuwenswarm.factory.controller import Controller
from jiuwenswarm.factory.redact import sanitize
from jiuwenswarm.factory.store import NotFound
from jiuwenswarm.gateway.channel_manager.web.factory_planner_http import read_json_body
from jiuwenswarm.gateway.channel_manager.web.factory_run_activity import activity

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
    controller_facade = None  # optional worker facade for deterministic test / local-lab E2E runs
    controller_jobs = None  # optional job runner for deterministic test / local-lab E2E runs

    def environment(self) -> dict[str, Any]:
        return sanitize(
            scheduler_handoff.scheduler_environment(
                self.root,
                has_custom_runner=self.scheduler_runner is not None,
            )
        )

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
        prepare_checkout = payload.get('prepare_checkout')
        if prepare_checkout is not None and not isinstance(prepare_checkout, bool):
            raise HTTPException(400, '`prepare_checkout` must be a boolean')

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
                prepare_checkout=prepare_checkout,
            )
        except ValueError as exc:
            import shutil
            shutil.rmtree(home_dir, ignore_errors=True)  # a refused hand-off leaves nothing behind
            raise HTTPException(422, str(exc)) from None

        if self.factory_service is not None:
            self.bind_factory_service(self.factory_service)
        return sanitize(result)

    def _controller_running(self, run_id: str, ctrl: Controller) -> bool:
        if run_id in self.active_controllers:
            return True
        if not (ctrl.home / 'controller.lock').is_file():
            return False
        try:
            with ctrl._lock():
                return False
        except ValueError:
            return True

    def listing(self) -> dict[str, Any]:
        rows = []
        for rid, folder, tid, meta in self._homes():
            ctrl = Controller(folder)
            try:
                nw = scheduler.next_work(ctrl.store, tid)
                paused = run_pause.current(ctrl.store, tid)
                finals = scheduler.recorded_finals(ctrl.store, tid)
                running = self._controller_running(rid, ctrl)
                created = ctrl.store.get_task(tid)['created']
            finally:
                ctrl.store.close()
            rows.append({
                'run_id': rid,
                'task_id': tid,
                'home_name': folder.name,
                'mode': meta.get('mode', 'rehearse'),
                'created_at': meta.get('created_at') or created,
                'source_plan_id': meta.get('source_plan_id'),
                'source_intent_id': meta.get('source_intent_id'),
                'controller_running': running,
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

    @staticmethod
    def _reference_lab_report(store, task_id):
        rows = store._db.execute(
            'SELECT "values", source_artifacts FROM observations WHERE task_id=? AND kind=? '
            'ORDER BY rowid DESC', (task_id, 'lab_reference_report'),
        )
        for raw, sources in rows:
            ref = json.loads(raw)
            for artifact in json.loads(sources):
                try:
                    result = json.loads(store.artifact_bytes(task_id, artifact))
                    report = result.get('report') or {}
                    if (not result.get('valid') or result.get('state') != 'reported'
                            or result.get('request_id') != ref.get('request_id')):
                        continue
                    return dict(request_id=ref['request_id'], verdict=report.get('verdict'),
                                results=report.get('results') or [])
                except (NotFound, ValueError, AttributeError):
                    continue
        return None

    def _extract_final_outputs(
        self,
        ctrl: Controller,
        folder: Path,
        tid: str,
        run_id: str,
        meta: dict[str, Any],
        nw: dict[str, Any],
        paused: Any,
        is_running: bool,
    ) -> dict[str, Any]:
        store = ctrl.store
        # 1. Sealed Release (`factory.release/1`)
        release_view: dict[str, Any] | None = None
        rel_row = store._db.execute(
            "SELECT artifact_id, sha256, media_type, created FROM artifacts "
            "WHERE task_id=? AND (artifact_id LIKE 'release:%' OR media_type='application/vnd.factory.release+json') "
            "ORDER BY rowid DESC LIMIT 1",
            (tid,),
        ).fetchone()
        if rel_row is not None:
            try:
                rel_bytes = store.artifact_bytes(tid, rel_row[0])
                rel_doc = json.loads(rel_bytes.decode('utf-8'))
                if isinstance(rel_doc, dict) and rel_doc.get('schema') == release_mod.SCHEMA:
                    raw_id = str(rel_row[0])
                    rel_digest = (
                        raw_id.split(':', 1)[1]
                        if raw_id.startswith('release:') and len(raw_id.split(':', 1)[1]) == 64
                        else release_mod.digest_of(rel_doc)
                    )
                    src = rel_doc.get('source') or {}
                    src_bundle = src.get('bundle') or {}
                    eng = rel_doc.get('engine') or {}
                    pack = rel_doc.get('pack')
                    pack_ident = release_mod.pack_identity(pack) if isinstance(pack, dict) and pack.get('members') else None
                    launch = rel_doc.get('launch') or {}
                    release_view = {
                        'schema': rel_doc.get('schema'),
                        'artifact_id': raw_id,
                        'release_digest': rel_digest,
                        'created': rel_row[3],
                        'source_bundle': {
                            'name': src_bundle.get('name'),
                            'sha256': src_bundle.get('sha256'),
                            'bytes': src_bundle.get('size'),
                            'base_commit': src.get('base_commit'),
                            'head_tree': src.get('head_tree'),
                            'patch_sha256': (src.get('patch') or {}).get('sha256'),
                            'recipe': (src.get('recipe') or {}).get('name'),
                            'target_platform': src.get('target_platform'),
                            'repository': src.get('repository'),
                        } if src else None,
                        'image': {
                            'manifest_digest': (eng.get('manifest') or {}).get('digest'),
                            'config_digest': (eng.get('config') or {}).get('digest'),
                            'index_digest': eng.get('index_digest'),
                            'platform': eng.get('platform'),
                            'profile': (eng.get('requires') or {}).get('profile'),
                            'requires': eng.get('requires'),
                            'executable_path': (eng.get('executable') or {}).get('path'),
                            'executable_sha256': (eng.get('executable') or {}).get('sha256'),
                            'entrypoint': eng.get('entrypoint'),
                            'repository': eng.get('repository'),
                        } if eng else None,
                        'pack': pack_ident,
                        'launch': {
                            'digest': launch.get('digest'),
                            'arms': launch.get('arms') or {},
                        } if launch else None,
                        'contract': rel_doc.get('contract'),
                        'run_record_blob': rel_doc.get('run_record'),
                    }
            except Exception:  # noqa: BLE001
                release_view = None

        # 2. Lab Measurement (`factory.lab-report/1`)
        lab_view: dict[str, Any] | None = None
        lab_row = store._db.execute(
            'SELECT obs_id, "values", created FROM observations WHERE task_id=? AND kind=? ORDER BY rowid DESC LIMIT 1',
            (tid, 'lab_report'),
        ).fetchone()
        if lab_row is not None:
            try:
                lval = json.loads(lab_row[1])
                raw_results = lval.get('results') or []
                raw_checks = lval.get('checks') or []
                arm_order: list[str] = []
                metric_order: list[str] = []
                by_arm: dict[str, dict[str, Any]] = {}
                request_groups: dict[str | None, dict[str, dict[str, Any]]] = {}
                for ritem in raw_results:
                    if not isinstance(ritem, dict):
                        continue
                    arm = str(ritem.get('arm') or 'default')
                    metric = str(ritem.get('metric') or '')
                    if not metric:
                        continue
                    if arm not in arm_order:
                        arm_order.append(arm)
                    if metric not in metric_order:
                        metric_order.append(metric)
                    val_num = ritem.get('value')
                    samples = ritem.get('samples')
                    if val_num is None and isinstance(samples, list) and samples:
                        nums = [float(x) for x in samples if isinstance(x, (int, float))]
                        if nums:
                            nums.sort()
                            val_num = nums[len(nums) // 2]
                    cell = {
                        'value': val_num,
                        'unit': ritem.get('unit') or '',
                        'test_id': ritem.get('test_id'),
                        'samples_count': len(samples) if isinstance(samples, list) else None,
                    }
                    by_arm.setdefault(arm, {})[metric] = cell
                    request_groups.setdefault(ritem.get('request'), {}).setdefault(arm, {})[metric] = cell
                lab_view = {
                    'schema': 'factory.lab-report/1',
                    'evidence_id': lab_row[0],
                    'created': lab_row[2],
                    'request_id': lval.get('request_id'),
                    'package_id': lval.get('package_id'),
                    'lab_task_id': lval.get('lab_task_id'),
                    'valid': bool(lval.get('valid')),
                    'verdict': lval.get('verdict'),
                    'outcome': lval.get('outcome'),
                    'summary': lval.get('summary'),
                    'lab': lval.get('lab'),
                    'release_digest': lval.get('release_digest'),
                    'admission_id': lval.get('admission_id'),
                    'admitted_image': lval.get('admitted_image'),
                    'admitted_executable_sha256': lval.get('admitted_executable_sha256'),
                    'admitted_launch_digest': lval.get('admitted_launch_digest'),
                    'arms': arm_order,
                    'metrics': metric_order,
                    'per_arm_metrics': by_arm,
                    'request_metrics': [
                        {'request': request, 'per_arm_metrics': cells}
                        for request, cells in request_groups.items()
                    ],
                    'results': raw_results,
                    'checks': raw_checks,
                    'not_run': lval.get('not_run') or [],
                    'problems': lval.get('problems') or [],
                }
            except Exception:  # noqa: BLE001
                lab_view = None

        # 3. Terminal Decision (`accepted` / `rejected` / `paused` / `partial` / `running` / `pending`)
        dec_rows = store._db.execute(
            "SELECT record, created FROM evidence WHERE task_id=? AND type='decision' ORDER BY cursor DESC LIMIT 20",
            (tid,),
        ).fetchall()
        terminal_dec: dict[str, Any] | None = None
        for raw_rec, dec_created in dec_rows:
            try:
                drec = json.loads(raw_rec)
            except ValueError:
                continue
            act = drec.get('action') if isinstance(drec.get('action'), dict) else {}
            atype = str(act.get('type') or '').lower()
            if atype in {'accept', 'reject', 'abandon', 'complete', 'report_inconclusive', 'stop_missing_prerequisite'}:
                terminal_dec = {
                    'action_type': atype,
                    'summary': drec.get('summary') or drec.get('hypothesis') or act.get('rationale') or act.get('reason'),
                    'decision_rev': drec.get('rev'),
                    'evidence_refs': drec.get('evidence_ids') or drec.get('evidence_refs') or [],
                    'decided_at': dec_created,
                }
                break

        ended = scheduler_actions.run_end(store, tid)
        state_doc = _read_json(folder / 'sessions' / f'{tid}.state.json') or {}
        err_log_path = folder / 'sessions' / f'{tid}.controller.error.log'
        ctrl_err = err_log_path.read_text(encoding='utf-8').strip() if err_log_path.is_file() else None
        ctrl_outcome = state_doc.get('outcome')
        stop_reason = state_doc.get('stop_reason') or ctrl_err

        if ctrl_outcome == 'accept' or (terminal_dec and terminal_dec['action_type'] == 'accept'):
            term_status = 'accepted'
        elif ctrl_outcome == 'reject' or (terminal_dec and terminal_dec['action_type'] in {'reject', 'abandon'}):
            term_status = 'rejected'
        elif ended:
            term_status = 'rejected' if ended.get('outcome') in {'rejected', 'failed'} else 'partial'
        elif ctrl_err and not is_running:
            term_status = 'paused'
        elif paused or ctrl_outcome == 'paused':
            term_status = 'paused'
        elif ctrl_outcome == 'partial':
            term_status = 'partial'
        elif terminal_dec and terminal_dec['action_type'] == 'complete':
            term_status = 'accepted' if (not lab_view or lab_view.get('verdict') == 'pass') else 'partial'
        elif is_running:
            term_status = 'running'
        elif nw.get('delivered') and lab_view and lab_view.get('verdict') == 'pass':
            term_status = 'accepted'
        else:
            term_status = 'pending'

        if term_status == 'running':
            # The activity ledger retains earlier stops. The current run is active.
            terminal_dec = None
            stop_reason = None

        terminal_decision = {
            'status': term_status,
            'controller_outcome': ctrl_outcome,
            'stop_reason': stop_reason or (ended or {}).get('reason') or (paused or {}).get('reason'),
            'summary': (terminal_dec or {}).get('summary') or (lab_view or {}).get('summary'),
            'action_type': (terminal_dec or {}).get('action_type'),
            'decision_rev': (terminal_dec or {}).get('decision_rev'),
            'evidence_refs': (terminal_dec or {}).get('evidence_refs') or [],
            'decided_at': (terminal_dec or {}).get('decided_at'),
        }

        # 4. Audit Ledger & Causal Footage (`factory.run-record/2` + Stage 1-2 links)
        run_record_summary: dict[str, Any]
        if is_running and not nw.get('delivered') and release_view is None:
            run_record_summary = {
                'available': True,
                'schema': run_record_mod.SCHEMA,
                'contract_id': tid,
                'contract_sha256': meta.get('contract_sha256'),
                'release_digest': None,
                'nodes_count': len(nw.get('done') or []),
                'checks_count': 0,
                'planner_handoff': {
                    'source_plan_id': meta.get('source_plan_id'),
                    'source_intent_id': meta.get('source_intent_id'),
                },
            }
        else:
            try:
                rr = run_record_mod.run_record(store, tid)
                rr_task = rr.get('task') if isinstance(rr.get('task'), dict) else {}
                rr_contract = rr_task.get('contract') or rr.get('contract') or {}
                checks_total = sum(
                    len(n.get('node_verdicts') or []) + len(n.get('cc_signoffs') or [])
                    for n in (rr.get('nodes') or [])
                )
                run_record_summary = {
                    'available': True,
                    'schema': rr.get('schema'),
                    'contract_id': rr_contract.get('id'),
                    'contract_sha256': rr_contract.get('sha256'),
                    'release_digest': (release_view or {}).get('release_digest'),
                    'nodes_count': len(rr.get('nodes') or []),
                    'checks_count': checks_total,
                    'planner_handoff': rr_task.get('planner_handoff'),
                }
            except Exception as exc:  # noqa: BLE001
                run_record_summary = {
                    'available': False,
                    'error': str(exc)[:240],
                }

        source_plan_id = meta.get('source_plan_id')
        source_intent_id = meta.get('source_intent_id')
        audit_links = {
            'graph_json_url': f'/api/factory/planner/runs/{source_plan_id}/graph.json' if source_plan_id else None,
            'planner_bundle_url': f'/api/factory/planner/runs/{source_plan_id}/bundle.json' if source_plan_id else None,
            'planner_footage_url': (
                f'/api/factory/planner/runs/{source_plan_id}/footage?include_upstream=true&format=jsonl'
                if source_plan_id
                else None
            ),
            'intent_footage_url': (
                f'/api/factory/intent/runs/{source_intent_id}/footage?format=jsonl'
                if source_intent_id
                else None
            ),
            'run_record_url': f'{PREFIX}/runs/{run_id}/run-record',
        }

        request_row = store._db.execute(
            'SELECT "values" FROM observations WHERE task_id=? AND kind=? ORDER BY rowid DESC LIMIT 1',
            (tid, 'lab_request'),
        ).fetchone()
        lab_delivery = None
        if request_row:
            request = json.loads(request_row[0])
            request_id = request.get('request_id')
            if request_id:
                lab_delivery = dict(request_id=request_id, package_id=request.get('package_id'), state='requested')
                state_row = store._db.execute(
                    'SELECT "values" FROM observations WHERE task_id=? AND kind=? AND obs_id LIKE ? '
                    'ORDER BY rowid DESC LIMIT 1',
                    (tid, 'lab_status', request_id + ':state:%'),
                ).fetchone()
                if state_row:
                    lab_delivery['state'] = json.loads(state_row[0])['state']
                if lab_view and lab_view.get('request_id') == request_id:
                    lab_delivery['state'] = 'reported'
        lab_comparison = None
        if lab_view and lab_view.get('valid') and lab_view.get('request_id'):
            try:
                comparison = json.loads(store.artifact_bytes(tid, 'lab-comparison:' + lab_view['request_id']))
                if (comparison.get('schema') == 'factory.lab-comparison/1'
                        and comparison.get('candidate', {}).get('lab_request') == lab_view['request_id']
                        and isinstance(comparison.get('metrics'), list)):
                    lab_comparison = comparison
            except (NotFound, ValueError, AttributeError):
                pass
        return {
            'release': release_view,
            'lab_delivery': lab_delivery,
            'lab_report': lab_view,
            'lab_comparison': lab_comparison,
            'lab_reference': self._reference_lab_report(store, tid),
            'terminal_decision': terminal_decision,
            'run_record': run_record_summary,
            'audit_links': audit_links,
        }

    def run_record(self, run_id: str) -> dict[str, Any]:
        folder, tid, _ = self._resolve(run_id)
        ctrl = Controller(folder)
        try:
            doc = run_record_mod.run_record(ctrl.store, tid)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        finally:
            ctrl.store.close()
        return sanitize(doc)

    def input_plan(self, run_id: str) -> dict[str, Any]:
        folder, tid, meta = self._resolve(run_id)
        ctrl = Controller(folder)
        try:
            graph = taskgraph.plan_get(ctrl.store, tid)
            history = graph.get('history') or []
            if not history:
                raise HTTPException(404, 'This run has no recorded input plan')
            handoff = run_record_mod.planner_handoff_receipt(ctrl.store, tid)
            task = ctrl.store.get_task(tid)
            first_revision = ctrl.store._db.execute(
                'SELECT "values" FROM observations WHERE task_id=? AND kind=? ORDER BY rowid LIMIT 1',
                (tid, 'operator_contract_revision'),
            ).fetchone()
            pin = (handoff or {}).get('contract_sha256')
            if pin is None:
                pin = (json.loads(first_revision[0]).get('previous_sha256') if first_revision else
                       (task.get('constraints') or {}).get('contract_sha256'))
            contract = run_record_mod._stored_contract(ctrl.store, tid, pin) if pin else None
            current_pin = (task.get('constraints') or {}).get('contract_sha256')
            revised = current_pin and current_pin != pin
            return sanitize({
                'task_id': tid,
                'source_plan_id': meta.get('source_plan_id'),
                'seed': history[0],
                'contract_sha256': pin,
                'contract': contract,
                **({
                    'current_contract_sha256': current_pin,
                    'current_contract': run_record_mod._stored_contract(ctrl.store, tid, current_pin),
                } if revised else {}),
            })
        finally:
            ctrl.store.close()

    def run_activity(self, run_id: str) -> dict[str, Any]:
        folder, tid, _ = self._resolve(run_id)
        ctrl = Controller(folder)
        try:
            node_ids = {node['node_id'] for node in taskgraph.plan_get(ctrl.store, tid).get('nodes', [])}
            return sanitize(activity(ctrl.store, tid, node_ids))
        finally:
            ctrl.store.close()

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
            running = self._controller_running(run_id, ctrl)
            final_outputs = self._extract_final_outputs(ctrl, folder, tid, run_id, meta, nw, paused, running)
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
            'controller_running': running,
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
            'checkout': meta.get('checkout'),
            'final_outputs': final_outputs,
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
        ctrl_probe = Controller(folder)
        try:
            if self._controller_running(run_id, ctrl_probe):
                raise HTTPException(409, 'Controller is already running for this scheduled task')
            task = ctrl_probe.store.get_task(tid)
            if not ctrl_probe.has_session(tid):
                if self.scheduler_runner is None:
                    from jiuwenswarm.factory.scheduler_agent import unavailable
                    if missing := unavailable(folder, tid):
                        raise HTTPException(503, {'message': 'The scheduler agent is not available on this machine; the '
                                                  'run needs it to finalize its nodes', 'problems': missing})
                if self.controller_facade is None:
                    from jiuwenswarm.factory.node_worker import worker_start_problem
                    from jiuwenswarm.factory.scheduler import next_work
                    if problem := worker_start_problem(folder, next_work(ctrl_probe.store, tid)):
                        raise HTTPException(503, {'message': 'The Factory worker is not ready for this run',
                                                  'problems': [problem]})
            grants = list(task.get('allowed_effects') or ['workspace.read', 'workspace.write', 'process.exec'])
        finally:
            ctrl_probe.store.close()

        async def go():
            ctrl = Controller(
                folder,
                grants=grants,
                facade=self.controller_facade,
                jobs=self.controller_jobs,
            )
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

    @app.get(PREFIX + '/environment')
    async def environment():
        return await call(service.environment)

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

    @app.get(PREFIX + '/runs/{run_id}/input-plan')
    async def input_plan(run_id: str):
        return await call(service.input_plan, run_id)

    @app.get(PREFIX + '/runs/{run_id}/activity')
    async def run_activity(run_id: str):
        return await call(service.run_activity, run_id)

    @app.get(PREFIX + '/runs/{run_id}/run-record')
    async def run_record_route(run_id: str, download: bool = False):
        doc = await call(service.run_record, run_id)
        if download:
            body = json.dumps(doc, indent=2, ensure_ascii=False) + '\n'
            return Response(
                content=body,
                media_type='application/vnd.factory.run-record+json; charset=utf-8',
                headers={'Content-Disposition': f'attachment; filename="{run_id}-run-record.json"'},
            )
        return doc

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
