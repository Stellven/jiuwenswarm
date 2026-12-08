"""Factory planner over HTTP: plan task requirements into a checked task graph.

Mounted beside the factory runs routes (``/api/factory/planner/*``) and shown on the
web Factory runs page. Planning runs live under FACTORY_PLANNER_ROOT (default
<user workspace>/factory-planner). The model is the web instance's Codex
subscription, the same sign-in its chat uses; reads never call it.
"""
from __future__ import annotations

import asyncio
import copy
import hashlib
import ipaddress
import json
import os
import re
import sqlite3
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Query, Request, Response
from starlette.concurrency import run_in_threadpool

from jiuwenswarm.factory import ai_planner, footage, requirements as req, tla_graph
from jiuwenswarm.factory.redact import sanitize

PREFIX = '/api/factory/planner'
MAX_BODY = 64 * 1024
MAX_TEXT = 256 * 1024
ROUND_FILES = {'prompt': 'prompt.txt', 'reply': 'reply.txt', 'tla': 'tla/Graph.tla'}
CODEX_AUTH_HOSTS = frozenset({'auth.openai.com', 'auth0.openai.com', 'auth.chatgpt.com'})


def _safe_codex_auth_url(url: object) -> str | None:
    if not isinstance(url, str) or not url:
        return None
    parsed = urlsplit(url)
    if parsed.scheme != 'https' or (parsed.hostname or '').lower() not in CODEX_AUTH_HOSTS:
        return None
    return url


def _sanitize_codex_payload(payload: dict) -> dict:
    """Keep error/meta strings sanitized while preserving OAuth query params (`state`, `code_challenge`)."""
    auth_url = _safe_codex_auth_url(payload.get('auth_url'))
    cleaned = sanitize(payload)
    if isinstance(cleaned, dict) and auth_url is not None:
        cleaned['auth_url'] = auth_url
    return cleaned


LOCAL_DEV_PROXY_PORTS = frozenset({5175, 5173})


def _env_set(var_name: str) -> set[str]:
    raw = os.environ.get(var_name) or ''
    return {item.strip().lower().rstrip('/') for item in raw.split(',') if item.strip()}


def _is_loopback_host(host: str | None) -> bool:
    if not host:
        return False
    cleaned = host.strip().strip('[]').lower()
    if cleaned in {'localhost', 'testclient', 'testserver'}:
        return True
    try:
        addr = ipaddress.ip_address(cleaned)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped.is_loopback
    return addr.is_loopback


def _extract_hostname(netloc: str) -> str:
    if not netloc:
        return ''
    try:
        return (urlsplit(f'http://{netloc}').hostname or '').lower()
    except ValueError:
        return ''


def check_origin(request: Request):
    """Shared cross-site guard for Stage 1 (Intent), Stage 2 (Planner), and Stage 3 (Scheduler)."""
    origin = request.headers.get('origin')
    client_host = (request.client.host if request.client else '') or ''
    trusted_proxies = _env_set('FACTORY_TRUSTED_PROXIES')
    peer_is_trusted = (not client_host) or _is_loopback_host(client_host) or client_host.strip('[]').lower() in trusted_proxies

    if not origin:
        if peer_is_trusted:
            return
        raise HTTPException(403, 'Requests without an Origin header are accepted only from loopback or FACTORY_TRUSTED_PROXIES')

    try:
        parsed = urlsplit(origin)
        origin_host = (parsed.hostname or '').lower()
        origin_port = parsed.port
    except ValueError:
        raise HTTPException(403, 'Factory action requires a valid same-origin request') from None

    if parsed.scheme not in {'http', 'https'} or not parsed.netloc or not origin_host:
        raise HTTPException(403, 'Factory action requires a valid same-origin request')

    raw_host_header = request.headers.get('host') or ''
    allowed_netlocs = {h.strip().lower() for h in raw_host_header.split(',') if h.strip()}
    if peer_is_trusted:
        raw_xfh = request.headers.get('x-forwarded-host') or ''
        allowed_netlocs |= {h.strip().lower() for h in raw_xfh.split(',') if h.strip()}

    trusted_origins = _env_set('FACTORY_TRUSTED_ORIGINS')
    if parsed.netloc.lower() in allowed_netlocs or origin.strip().lower().rstrip('/') in trusted_origins:
        return

    primary_host = next((h.strip() for h in (raw_host_header or '').split(',') if h.strip()), '')
    server_host = _extract_hostname(primary_host)
    configured_dev_port = os.environ.get('FRONTEND_PORT', '').strip()
    allowed_ports = set(LOCAL_DEV_PROXY_PORTS)
    if configured_dev_port.isdigit():
        allowed_ports.add(int(configured_dev_port))
    if _is_loopback_host(origin_host) and (not primary_host or _is_loopback_host(server_host)):
        if origin_port is None or origin_port in allowed_ports:
            return
    raise HTTPException(403, 'Factory action requires a same-origin request')


async def read_json_body(request: Request, max_bytes: int = MAX_BODY):
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > max_bytes:
            raise HTTPException(413, 'Planning request exceeds limit')
    try:
        return json.loads(body)
    except ValueError:
        raise HTTPException(400, 'Expected a JSON planning request') from None


def default_ablation_dir() -> Path:
    return Path(__file__).resolve().parents[4] / 'benchmarks' / 'planner_tlc_ablation'


def _inspect_graph_tla(tla_path: Path, text: str) -> tuple[dict, dict | None]:
    t0 = time.perf_counter()
    parsed_tla = tla_graph.parse_taskgraph_tla(text)
    parse_ms = round((time.perf_counter() - t0) * 1000, 3)
    lines = text.splitlines()
    contract_nodes = (parsed_tla.get('node_contracts') or {}).get('nodes') or []
    plan_nodes = (parsed_tla.get('plan') or {}).get('nodes') or []
    contract_ids = [n.get('node_id') for n in contract_nodes]
    plan_ids = [n.get('node_id') for n in plan_nodes]
    roundtrip_consistent = bool(
        parsed_tla.get('task_id')
        and contract_nodes
        and len(contract_ids) == len(plan_ids)
        and set(contract_ids) == set(plan_ids)
    )
    sections = []
    markers = (
        ('constants', '1. Execution topology & locks', '-- 1.'),
        ('nodespec', '2. NodeSpec contracts', '-- 2.'),
        ('assume', '3. Static ASSUME invariants', '-- 3.'),
        ('spec', '4. Inlined state machine & properties', '-- 4.'),
    )
    for sid, label, token in markers:
        line_no = next((idx + 1 for idx, line in enumerate(lines) if token in line), None)
        if line_no is not None:
            sections.append({'id': sid, 'label': label, 'line': line_no})
    info = {
        'present': True,
        'path': str(tla_path),
        'bytes': len(text.encode('utf-8')),
        'lines': len(lines),
        'sha256': hashlib.sha256(text.encode('utf-8')).hexdigest(),
        'parse_ms': parse_ms,
        'roundtrip_consistent': roundtrip_consistent,
        'parsed_nodes': len(contract_nodes),
        'preview': '\n'.join(lines[:200]),
        'truncated': len(lines) > 200,
        'sections': sections,
    }
    return info, parsed_tla


def _read_json(path):
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None


class FactoryPlannerService:
    def __init__(self, root=None, *, invoke=None, ablation_dir=None, intent_root=None):
        from jiuwenswarm.factory import intent_compiler
        self.root = Path(root).resolve() if root else ai_planner.default_root()
        self.invoke = invoke
        self.ablation_dir = Path(ablation_dir).resolve() if ablation_dir else default_ablation_dir()
        self.intent_root = Path(intent_root).resolve() if intent_root else intent_compiler.default_root()
        self.active: dict[str, asyncio.Task] = {}
        self._ablation_task: asyncio.Task | None = None
        self._ablation_status: dict = {'state': 'idle'}

    def environment(self):
        """Whether this server can prove graphs at all (TLC), shown before anyone starts a run."""
        from jiuwenswarm.factory import plan_catalog, tla_check
        caps_count = len(plan_catalog.load()['capsules'])
        try:
            java, jar = tla_check.tools()
            return dict(tlc=True, java=java, tla2tools=str(jar), capsules_count=caps_count)
        except tla_check.TlaUnavailable as exc:
            return dict(tlc=False, reason=str(exc), capsules_count=caps_count)

    def _available_requirements(self) -> dict[str, tuple[dict, str, str]]:
        """All shipped ``intent.contract/2`` contracts plus verified Intent Compiler example contracts."""
        from jiuwenswarm.factory import intent_compiler
        import yaml
        entries = dict(req.shipped_with_raw())
        official_ids = set(intent_compiler.OFFICIAL_TASK_ORDER)
        examples_root = intent_compiler.ontology_root() / 'compiler' / 'examples'
        if examples_root.is_dir():
            for folder in sorted(p for p in examples_root.iterdir() if p.is_dir()):
                con_p = folder / 'contract.yaml'
                if not con_p.is_file():
                    continue
                try:
                    raw_yaml = con_p.read_text(encoding='utf-8')
                    doc = yaml.safe_load(raw_yaml)
                except (OSError, yaml.YAMLError):
                    continue
                cid = req.input_id(doc)
                if isinstance(doc, dict) and cid in official_ids and cid not in entries:
                    entries[cid] = (doc, raw_yaml, f'{folder.name}/contract.yaml')
        return entries

    def requirements(self):
        result = []
        for rid, (document, raw_yaml, filename) in sorted(self._available_requirements().items()):
            found = req.problems(document)
            meta = req.summary_metadata(document)
            result.append(dict(
                **meta,
                filename=filename,
                raw_yaml=raw_yaml,
                document=document,
                problems=found,
            ))
        return dict(requirements=result, environment=self.environment())

    def _directory(self, plan_id):
        if not ai_planner.PLAN_ID.fullmatch(plan_id):
            raise HTTPException(404, 'Unknown planning run')
        directory = self.root / plan_id
        if not (directory / 'status.json').is_file():
            raise HTTPException(404, 'Unknown planning run')
        return directory

    def _status(self, plan_id, status):
        # A run that is not executing in this process was interrupted (server restart).
        if status.get('state') in {'pending', 'running'} and plan_id not in self.active:
            return dict(status, state='interrupted', error=status.get('error') or 'The server stopped during planning')
        return status

    def listing(self):
        active_ids = sorted(list(self.active))
        return sanitize(dict(
            runs=[self._status(r['id'], r) | {'id': r['id']} for r in ai_planner.runs(self.root)],
            busy=active_ids,
        ))

    def detail(self, plan_id):
        directory = self._directory(plan_id)
        status = self._status(plan_id, _read_json(directory / 'status.json') or {})
        rounds = []
        round_dirs = sorted(
            (p for p in (directory / 'rounds').glob('*') if p.is_dir() and p.name.isdigit()),
            key=lambda p: int(p.name),
        )
        for folder in round_dirs:
            result = _read_json(folder / 'result.json')
            reply = folder / 'reply.txt'
            round_tla = folder / 'tla' / 'Graph.tla'
            rounds.append(dict(round=int(folder.name), finished=result is not None, layer=(result or {}).get('layer'),
                               problems=(result or {}).get('problems', []), warnings=(result or {}).get('warnings', []),
                               verification=(result or {}).get('verification'),
                               error=(result or {}).get('error'), nodes=(result or {}).get('nodes'),
                               prompt_chars=(folder / 'prompt.txt').stat().st_size if (folder / 'prompt.txt').is_file() else 0,
                               reply_chars=reply.stat().st_size if reply.is_file() else 0,
                               tla_chars=round_tla.stat().st_size if round_tla.is_file() else 0))
        tla_path = directory / 'graph.tla'
        graph_tla_info = None
        parsed_tla = None
        if tla_path.is_file():
            try:
                tla_text = tla_path.read_text(encoding='utf-8')
                graph_tla_info, parsed_tla = _inspect_graph_tla(tla_path, tla_text)
            except (OSError, ValueError):
                graph_tla_info, parsed_tla = None, None
        contract = _read_json(directory / 'contract.json')
        verification = _read_json(directory / 'verification.json')
        graph = _read_json(directory / 'graph.json')
        plan = _read_json(directory / 'plan.json') or (parsed_tla['plan'] if parsed_tla else None)
        node_contracts = (
            ((contract or {}).get('extensions') or {}).get('factory.node-contracts')
            or (parsed_tla['node_contracts'] if parsed_tla else None)
        )
        outputs = {
            name: str(directory / name)
            for name in (
                'contract.json', 'plan.json', 'graph.json', 'verification.json',
                'task.json', 'ir.json', 'derivation.json', 'cc_resolution.json', 'cc_request.json', 'footage.jsonl',
            )
            if (directory / name).is_file()
        }
        if tla_path.is_file():
            outputs['graph.tla'] = str(tla_path)
        task_input_yaml_path = directory / 'task_input.yaml'
        task_input_raw = task_input_yaml_path.read_text(encoding='utf-8') if task_input_yaml_path.is_file() else None
        task_input_doc = None
        if task_input_raw is not None:
            try:
                task_input_doc = req.parse_text(task_input_raw)
            except ValueError:
                task_input_doc = None
        if task_input_doc is None:
            task_input_doc = _read_json(directory / 'requirements.json')
        return sanitize(dict(
            id=plan_id, status=status, requirements=task_input_doc, raw_yaml=task_input_raw, rounds=rounds,
            graph=graph, plan=plan,
            node_contracts=node_contracts,
            comparison=_read_json(directory / 'comparison.json'), record=_read_json(directory / 'plan-record.json'),
            verification=verification,
            selection=_read_json(directory / 'selection.json'),
            cc_request=_read_json(directory / 'cc_request.json'),
            cc_resolution=_read_json(directory / 'cc_resolution.json'),
            ir=_read_json(directory / 'ir.json') or next(
                (_read_json(f / 'ir.json') for f in reversed(round_dirs)
                 if (f / 'ir.json').is_file()), None),
            derivation=_read_json(directory / 'derivation.json'),
            graph_tla_info=graph_tla_info,
            footage_available=(directory / 'footage.jsonl').is_file(),
            outputs=outputs))

    def footage(self, plan_id: str, include_upstream: bool = True) -> dict:
        directory = self._directory(plan_id)
        return footage.load_run_footage(directory, intent_root=self.intent_root, include_upstream=include_upstream)

    def graph_tla(self, plan_id):
        tla_path = self._directory(plan_id) / 'graph.tla'
        if not tla_path.is_file():
            raise HTTPException(404, 'graph.tla not recorded')
        return tla_path.read_text(encoding='utf-8')

    def graph_json(self, plan_id):
        directory = self._directory(plan_id)
        status = _read_json(directory / 'status.json') or {}
        verification = _read_json(directory / 'verification.json') or {}
        graph_path = directory / 'graph.json'
        if status.get('state') != 'succeeded' or not verification.get('passed') or not graph_path.is_file():
            raise HTTPException(404, 'Verified graph.json not available')
        return graph_path.read_text(encoding='utf-8')

    def bundle_json(self, plan_id):
        directory = self._directory(plan_id)
        status = _read_json(directory / 'status.json') or {}
        verification = _read_json(directory / 'verification.json') or {}
        if status.get('state') != 'succeeded' or not verification.get('passed'):
            raise HTTPException(404, 'Verified 4-file deliverable bundle not available')
        try:
            bundle = ai_planner.deliverable_bundle(directory)
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from None
        return json.dumps(sanitize(bundle), indent=2, ensure_ascii=False) + '\n'

    def round_file(self, plan_id, number, name):
        if number < 1 or name not in ROUND_FILES:
            raise HTTPException(404, 'Unknown round file')
        path = self._directory(plan_id) / 'rounds' / str(number) / ROUND_FILES[name]
        if not path.is_file():
            raise HTTPException(404, 'Round file not recorded')
        text = path.read_text(encoding='utf-8', errors='replace')
        return dict(text=sanitize(text[:MAX_TEXT]), truncated=len(text) > MAX_TEXT, size=len(text))

    def ablation(self):
        results_path = self.ablation_dir / 'results.json'
        results = _read_json(results_path) if results_path.is_file() else None
        running = bool(self._ablation_task and not self._ablation_task.done())
        return sanitize({
            'available': results is not None,
            'report_available': (self.ablation_dir / 'report.html').is_file() or results is not None,
            'running': running,
            'run_state': dict(self._ablation_status),
            'environment': self.environment(),
            'results': results,
        })

    def ablation_report_html(self):
        report_path = self.ablation_dir / 'report.html'
        if report_path.is_file():
            return report_path.read_text(encoding='utf-8')
        results_path = self.ablation_dir / 'results.json'
        if results_path.is_file():
            results = _read_json(results_path)
            if isinstance(results, dict):
                repo_root = str(Path(__file__).resolve().parents[4])
                if repo_root not in sys.path:
                    sys.path.insert(0, repo_root)
                try:
                    from benchmarks.planner_tlc_ablation.report_gen import render_html
                except ImportError:
                    raise HTTPException(404, 'Ablation report renderer is not available in this installation') from None
                return render_html(results)
        raise HTTPException(404, 'Ablation HTML report not generated yet')

    def start_ablation(self):
        environment = self.environment()
        if not environment['tlc']:
            raise HTTPException(503, 'TLC is unavailable, so the ablation benchmark cannot run: ' + environment['reason'])
        if self._ablation_task and not self._ablation_task.done():
            raise HTTPException(409, 'An ablation benchmark run is already in progress')

        repo_root = str(Path(__file__).resolve().parents[4])
        if repo_root not in sys.path:
            sys.path.insert(0, repo_root)

        self._ablation_status = {
            'state': 'running',
            'started': time.time(),
            'finished': None,
            'error': None,
        }

        def _execute():
            from benchmarks.planner_tlc_ablation.report_gen import generate_html
            from benchmarks.planner_tlc_ablation.run_ablation import run_all
            self.ablation_dir.mkdir(parents=True, exist_ok=True)
            payload = run_all(self.ablation_dir)
            generate_html(payload, self.ablation_dir / 'report.html')
            return payload

        async def go():
            try:
                payload = await run_in_threadpool(_execute)
                self._ablation_status = {
                    'state': 'succeeded',
                    'started': self._ablation_status.get('started'),
                    'finished': time.time(),
                    'error': None,
                    'generated_at': payload.get('generated_at'),
                }
            except Exception as exc:
                self._ablation_status = {
                    'state': 'failed',
                    'started': self._ablation_status.get('started'),
                    'finished': time.time(),
                    'error': sanitize(str(exc))[:400],
                }
            finally:
                self._ablation_task = None

        self._ablation_task = asyncio.get_running_loop().create_task(go())
        return {'status': dict(self._ablation_status)}

    def start(self, payload):
        from jiuwenswarm.factory import intent_compiler
        content_keys = {'requirements_id', 'contract_yaml', 'yaml_text', 'requirements'}
        allowed_keys = content_keys | {'intent_run_id'}
        if not isinstance(payload, dict) or not payload or not (allowed_keys & set(payload)) or (set(payload) - allowed_keys - {'cc_root'}):
            raise HTTPException(400, 'Expected intent_run_id, requirements_id, contract_yaml, yaml_text, or requirements')
        explicit_content_keys = content_keys & set(payload)
        if len(explicit_content_keys) > 1:
            raise HTTPException(400, 'Provide exactly one TaskInput source')
        intent_run_id = None
        if 'intent_run_id' in payload and payload['intent_run_id'] is not None:
            intent_run_id = str(payload['intent_run_id']).strip()
            if not intent_compiler.INTENT_ID.fullmatch(intent_run_id):
                raise HTTPException(404, 'Unknown intent compilation run')
        cc_root = payload.get('cc_root')
        if cc_root is not None:
            if not isinstance(cc_root, str) or not cc_root.strip():
                raise HTTPException(400, 'cc_root must be a non-empty directory path string')
            cc_root_path = Path(cc_root).expanduser().resolve()
            if not cc_root_path.is_dir():
                raise HTTPException(422, f'cc_root directory not found: {cc_root}')
            cc_root = str(cc_root_path)
        if not explicit_content_keys:
            if not intent_run_id:
                raise HTTPException(400, 'Expected intent_run_id, requirements_id, contract_yaml, yaml_text, or requirements')
            intent_dir = (self.intent_root / intent_run_id).resolve()
            con_path = intent_dir / 'contract.yaml'
            intent_status = _read_json(intent_dir / 'status.json') or {}
            if intent_dir.parent != self.intent_root or not con_path.is_file():
                raise HTTPException(404, f'Verified contract.yaml not found for intent run {intent_run_id}')
            if intent_status.get('state') and intent_status.get('state') != 'succeeded':
                raise HTTPException(
                    409,
                    f"Intent run {intent_run_id} is in state {intent_status.get('state')!r}, not 'succeeded'",
                )
            try:
                document = req.load(con_path)
            except ValueError as exc:
                raise HTTPException(422, dict(message='Invalid intent.contract/2 YAML', problems=[str(exc)])) from None
        elif 'requirements_id' in payload:
            req_id = payload['requirements_id']
            if not isinstance(req_id, str) or not req_id.strip():
                raise HTTPException(400, 'requirements_id must be a non-empty string')
            entry = self._available_requirements().get(req_id)
            document = copy.deepcopy(entry[0]) if entry is not None else None
            if document is None:
                raise HTTPException(404, 'Unknown requirements')
        elif 'contract_yaml' in payload or 'yaml_text' in payload:
            raw_yaml = payload.get('contract_yaml') if 'contract_yaml' in payload else payload.get('yaml_text')
            try:
                document = req.parse_text(raw_yaml)
            except ValueError as exc:
                raise HTTPException(422, dict(message='Invalid intent.contract/2 YAML', problems=[str(exc)])) from None
        else:
            document = payload['requirements']
        found = req.problems(document)
        if found:
            raise HTTPException(422, dict(message='Invalid intent.contract/2 TaskInput', problems=found[:20]))
        if self.active:
            raise HTTPException(409, 'A planning run is already in progress')
        environment = self.environment()
        if not environment['tlc']:
            raise HTTPException(503, 'TLC is unavailable, so no graph can be proven: ' + environment['reason'])
        from . import production_studio
        policy = production_studio.settings()
        pin = {}
        if policy is not None:
            try:
                pin['compiler_version'] = production_studio.admitted_version(policy)
            except (OSError, ValueError, sqlite3.Error) as exc:
                raise HTTPException(503, 'Production planner admission is unavailable') from exc
        plan_id = ai_planner.new_plan_id()
        directory = self.root / plan_id
        directory.mkdir(parents=True, exist_ok=False)
        ai_planner.PlanningRun(directory).update(
            state='pending',
            requirements_id=req.input_id(document),
            **({'intent_run_id': intent_run_id} if intent_run_id else {}),
        )

        async def go():
            try:
                chosen_invoke = self.invoke or intent_compiler.default_model_invoke()
                await ai_planner.synthesize(
                    document,
                    directory,
                    invoke=chosen_invoke,
                    cc_root=cc_root,
                    intent_run_id=intent_run_id,
                    **pin,
                )
            except Exception as exc:  # never leave a run that claims to be running
                ai_planner.PlanningRun.load(directory).update(
                    state='failed', phase=None, error=sanitize(str(exc))[:400], finished=time.time(),
                )
            finally:
                self.active.pop(plan_id, None)
        self.active[plan_id] = asyncio.get_running_loop().create_task(go())
        return dict(id=plan_id, **pin)

    def resume(self, plan_id, payload=None):
        directory = self._directory(plan_id)
        if plan_id in self.active or self.active:
            raise HTTPException(409, 'A planning run is already in progress')
        current_status = self._status(plan_id, _read_json(directory / 'status.json') or {})
        if current_status.get('state') not in {'awaiting_cc', 'interrupted'}:
            raise HTTPException(
                409,
                f"Cannot resume planning run in state {current_status.get('state')!r}; expected 'awaiting_cc' or 'interrupted'",
            )
        environment = self.environment()
        if not environment['tlc']:
            raise HTTPException(503, 'TLC is unavailable, so no graph can be proven: ' + environment['reason'])
        cc_root = payload.get('cc_root') if isinstance(payload, dict) else None
        if cc_root is not None:
            if not isinstance(cc_root, str) or not cc_root.strip():
                raise HTTPException(400, 'cc_root must be a non-empty directory path string')
            cc_root_path = Path(cc_root).expanduser().resolve()
            if not cc_root_path.is_dir():
                raise HTTPException(422, f'cc_root directory not found: {cc_root}')
            cc_root = str(cc_root_path)
        ai_planner.PlanningRun.load(directory).update(state='pending', error=None)

        async def go():
            try:
                chosen_invoke = self.invoke or intent_compiler.default_model_invoke()
                await ai_planner.resume(directory, invoke=chosen_invoke, cc_root=cc_root)
            except Exception as exc:
                ai_planner.PlanningRun.load(directory).update(
                    state='failed', phase=None, error=sanitize(str(exc))[:400], finished=time.time(),
                )
            finally:
                self.active.pop(plan_id, None)

        self.active[plan_id] = asyncio.get_running_loop().create_task(go())
        return dict(id=plan_id)


def attach_planner_routes(app: FastAPI, *, service=None):
    from . import production_studio
    production_studio.attach(app)
    service = service or FactoryPlannerService()

    async def call(method, *args):
        try:
            return await run_in_threadpool(method, *args)
        except HTTPException:
            raise
        except (OSError, ValueError, KeyError) as exc:
            raise HTTPException(422, sanitize(str(exc))[:200]) from None

    @app.get(PREFIX + '/codex/status')
    async def codex_status():
        from jiuwenswarm.server.runtime.codex_subscription.service import get_service
        try:
            return _sanitize_codex_payload(await get_service().status())
        except Exception as exc:
            return sanitize({'enabled': False, 'state': 'unavailable', 'error': str(exc)[:300]})

    @app.post(PREFIX + '/codex/login')
    async def codex_login(request: Request):
        check_origin(request)
        payload = {}
        try:
            raw = await request.body()
            if len(raw) > MAX_BODY:
                raise HTTPException(413, 'Login request exceeds limit')
            if raw and raw.strip():
                payload = json.loads(raw)
        except ValueError:
            raise HTTPException(400, 'Expected a JSON login payload') from None
        if not isinstance(payload, dict):
            raise HTTPException(400, 'Expected a JSON login object')
        raw_device = payload.get('device_code')
        if raw_device is not None and not isinstance(raw_device, bool):
            raise HTTPException(400, 'device_code must be a boolean')
        device_arg = raw_device
        from jiuwenswarm.server.runtime.codex_subscription.service import get_service
        from jiuwenswarm.server.runtime.codex_subscription.transport import CodexError
        svc = get_service()
        try:
            return _sanitize_codex_payload(await svc.login(device_code=device_arg))
        except CodexError as exc:
            code = str(exc)
            if code == 'LOGIN_PENDING':
                try:
                    pending = await svc.status()
                    if (
                        device_arg is not None
                        and pending.get('login_attempt_id')
                        and bool(pending.get('user_code')) != device_arg
                    ):
                        await svc.cancel_login(pending['login_attempt_id'])
                        return _sanitize_codex_payload(await svc.login(device_code=device_arg))
                    return _sanitize_codex_payload(pending)
                except CodexError as retry_exc:
                    retry_code = str(retry_exc)
                    retry_status = 409 if retry_code in {'BUSY', 'PROFILE_IN_USE', 'STALE_OPERATION'} else 503 if 'CLI' in retry_code or 'START' in retry_code else 422
                    raise HTTPException(retry_status, sanitize(retry_code)[:300]) from None
                except OSError as retry_exc:
                    raise HTTPException(503, sanitize(str(retry_exc))[:300]) from None
            status_code = 409 if code in {'BUSY', 'PROFILE_IN_USE'} else 503 if 'CLI' in code or 'START' in code else 422
            raise HTTPException(status_code, sanitize(code)[:300]) from None
        except OSError as exc:
            raise HTTPException(503, sanitize(str(exc))[:300]) from None

    @app.post(PREFIX + '/codex/cancel')
    async def codex_cancel(request: Request):
        check_origin(request)
        payload = await read_json_body(request)
        if not isinstance(payload, dict):
            raise HTTPException(400, 'Expected a JSON object')
        from jiuwenswarm.server.runtime.codex_subscription.service import get_service
        from jiuwenswarm.server.runtime.codex_subscription.transport import CodexError
        try:
            return _sanitize_codex_payload(await get_service().cancel_login(payload.get('login_attempt_id')))
        except CodexError as exc:
            raise HTTPException(409, sanitize(str(exc))[:300]) from None
        except OSError as exc:
            raise HTTPException(503, sanitize(str(exc))[:300]) from None

    @app.post(PREFIX + '/codex/logout')
    async def codex_logout(request: Request):
        check_origin(request)
        from jiuwenswarm.server.runtime.codex_subscription.service import get_service
        from jiuwenswarm.server.runtime.codex_subscription.transport import CodexError
        try:
            return _sanitize_codex_payload(await get_service().logout())
        except CodexError as exc:
            raise HTTPException(409, sanitize(str(exc))[:300]) from None
        except OSError as exc:
            raise HTTPException(503, sanitize(str(exc))[:300]) from None

    @app.get(PREFIX + '/requirements')
    async def requirements():
        return await call(service.requirements)

    @app.get(PREFIX + '/ablation')
    async def ablation():
        return await call(service.ablation)

    @app.get(PREFIX + '/ablation/report.html')
    async def ablation_report_html():
        html = await call(service.ablation_report_html)
        return Response(content=html, media_type='text/html; charset=utf-8')

    @app.post(PREFIX + '/ablation/run', status_code=202)
    async def ablation_run(request: Request):
        check_origin(request)
        return service.start_ablation()

    @app.get(PREFIX + '/runs')
    async def runs():
        return await call(service.listing)

    @app.get(PREFIX + '/runs/{plan_id}')
    async def detail(plan_id: str):
        return await call(service.detail, plan_id)

    @app.get(PREFIX + '/runs/{plan_id}/graph.tla')
    async def graph_tla(plan_id: str):
        text = await call(service.graph_tla, plan_id)
        return Response(
            content=text,
            media_type='text/plain; charset=utf-8',
            headers={'Content-Disposition': 'attachment; filename="graph.tla"'},
        )

    @app.get(PREFIX + '/runs/{plan_id}/graph.json')
    async def graph_json(plan_id: str):
        text = await call(service.graph_json, plan_id)
        return Response(
            content=text,
            media_type='application/json; charset=utf-8',
            headers={'Content-Disposition': 'attachment; filename="graph.json"'},
        )

    @app.get(PREFIX + '/runs/{plan_id}/bundle.json')
    async def bundle_json(plan_id: str):
        text = await call(service.bundle_json, plan_id)
        return Response(
            content=text,
            media_type='application/json; charset=utf-8',
            headers={'Content-Disposition': f'attachment; filename="{plan_id}-bundle.json"'},
        )

    @app.get(PREFIX + '/runs/{plan_id}/rounds/{number}/{name}')
    async def round_file(plan_id: str, number: int, name: str):
        return await call(service.round_file, plan_id, number, name)

    @app.get(PREFIX + '/runs/{plan_id}/footage')
    async def plan_footage(
        plan_id: str,
        include_upstream: bool = Query(True),
        format: str = Query('json'),
    ):
        bundle = await call(service.footage, plan_id, include_upstream)
        if format == 'jsonl':
            return Response(
                content=footage.render_footage_jsonl(bundle),
                media_type='application/x-ndjson; charset=utf-8',
                headers={'Content-Disposition': f'attachment; filename="{plan_id}-footage.jsonl"'},
            )
        return bundle

    @app.post(PREFIX + '/runs', status_code=202)
    async def start(request: Request):
        check_origin(request)
        payload = await read_json_body(request)
        return service.start(payload)  # on the event loop: the run is an asyncio task

    @app.post(PREFIX + '/runs/{plan_id}/resume', status_code=202)
    async def resume(plan_id: str, request: Request):
        check_origin(request)
        raw = await request.body()
        if len(raw) > MAX_BODY:
            raise HTTPException(413, 'Request body is too large')
        if not raw.strip():
            payload = {}
        else:
            try:
                payload = json.loads(raw)
            except ValueError:
                raise HTTPException(400, 'Expected a JSON object') from None
            if not isinstance(payload, dict):
                raise HTTPException(400, 'Expected a JSON object')
        return service.resume(plan_id, payload)

    return service
