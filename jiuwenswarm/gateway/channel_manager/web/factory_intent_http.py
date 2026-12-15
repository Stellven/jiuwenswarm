"""HTTP routes for Stage 1 — Intent Compiler (``/api/factory/intent``).

Wraps ``jiuwenswarm.factory.intent_compiler`` (`system-ontology/compiler/intent_compile.py`)
with same-origin checks, background compilation runs, preset materialization, and direct
handoff readiness for the Formal TaskGraph Planner.
"""
from __future__ import annotations

import asyncio
import base64
from collections.abc import Awaitable, Callable
import contextlib
from dataclasses import dataclass
import inspect
import json
from pathlib import Path, PureWindowsPath
import re
import shutil
import threading
import time
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import Response
import yaml

from jiuwenswarm.factory import footage, intent_compiler, requirements as req, stage0
from jiuwenswarm.gateway.channel_manager.web.factory_planner_http import check_origin, read_json_body

PREFIX = '/api/factory/intent'


FILE_LIMIT = 10 * 1024 * 1024
TOTAL_LIMIT = 25 * 1024 * 1024
UPLOAD_TYPES = {'docs': ('doc', {'.md', '.txt', '.pdf'}), 'datasets': ('dataset', {'.jsonl', '.json', '.csv', '.txt'})}


@dataclass
class Upload:
    group: str
    filename: str
    data: bytes
    spec: dict[str, str]


def _optional(value):
    return None if isinstance(value, str) and not value.strip() else value


def _metadata(item: dict, kind: str, default_id: str) -> dict[str, str]:
    rid = _optional(item.get('id'))
    if rid is None:
        rid = default_id
    role = _optional(item.get('role'))
    if role is None:
        role = intent_compiler.RESOURCE_ROLES[kind][0]
    if not isinstance(rid, str) or not intent_compiler.RESOURCE_ID.fullmatch(rid):
        raise HTTPException(400, f'Invalid {kind} ID')
    if role not in intent_compiler.RESOURCE_ROLES[kind]:
        raise HTTPException(400, f'Invalid {kind} role')
    spec = {'id': rid, 'role': role}
    need = _optional(item.get('satisfies_need'))
    if need is not None:
        if kind != 'dataset' or not isinstance(need, str) or not re.fullmatch(r'N-[a-z0-9-]+', need):
            raise HTTPException(400, 'Invalid dataset need ID (expected N-[a-z0-9-]+)')
        spec['satisfies_need'] = need
    if _optional(item.get('note')) is not None:
        if not isinstance(item['note'], str):
            raise HTTPException(400, 'Invalid resource note')
        spec['note'] = item['note']
    return spec


def _uploads(payload: dict) -> list[Upload]:
    uploads = []
    ids = set()
    total = 0
    for group, (kind, extensions) in UPLOAD_TYPES.items():
        items = payload.get(group)
        if items is None:
            items = []
        if not isinstance(items, list):
            raise HTTPException(400, f'Expected a list of {group}')
        names = set()
        for item in items:
            name = item.get('filename') if isinstance(item, dict) else None
            if (not isinstance(name, str) or not name.strip() or name != Path(name).name
                    or name != PureWindowsPath(name).name or PureWindowsPath(name).is_reserved()
                    or ':' in name or Path(name).suffix.lower() not in extensions):
                raise HTTPException(400, f'Invalid {kind} filename or extension')
            filename = re.sub(r'[^\w.-]', '_', name)
            prefix = 'ds' if kind == 'dataset' else 'doc'
            rid = intent_compiler.resource_id(f'{prefix}-{Path(name).stem}', prefix)
            if _optional(item.get('id')) is None:
                base_id = rid
                suffix = 2
                while rid in ids:
                    rid = f'{base_id}-{suffix}'
                    suffix += 1
            spec = _metadata(item, kind, rid)
            if spec['id'] in ids:
                raise HTTPException(400, 'Duplicate resource ID')
            base = Path(filename)
            suffix = 2
            while filename.casefold() in names:
                filename = f'{base.stem}-{suffix}{base.suffix}'
                suffix += 1
            ids.add(spec['id'])
            names.add(filename.casefold())
            if ('content' in item) == ('content_base64' in item):
                raise HTTPException(400, 'Supply exactly one of content or content_base64')
            encoded = 'content_base64' in item
            content = item['content_base64' if encoded else 'content']
            if not isinstance(content, str):
                raise HTTPException(400, 'Expected string file content')
            if len(content) > (4 * ((FILE_LIMIT + 2) // 3) if encoded else FILE_LIMIT):
                raise HTTPException(400, 'File exceeds 10 MiB')
            try:
                data = base64.b64decode(content, validate=True) if encoded else content.encode('utf-8')
            except ValueError:
                raise HTTPException(400, 'Invalid file encoding') from None
            total += len(data)
            if len(data) > FILE_LIMIT or total > TOTAL_LIMIT:
                raise HTTPException(400, 'Upload exceeds file or total size limit')
            uploads.append(Upload(group, filename, data, spec))
    return uploads


def _local_directory(value: Any, field: str) -> Path:
    if isinstance(value, str) and value.strip():
        try:
            path = Path(value).expanduser().resolve()
            if path.is_dir():
                return path
        except (ValueError, OSError, RuntimeError):
            pass
    raise HTTPException(400, f'{field} must be an existing directory')


def _workspace_summary(resources: dict) -> dict:
    fields = {'id', 'role', 'format', 'size_bytes', 'record_count', 'sha256', 'page_count', 'char_count',
              'satisfies_need', 'is_smoke_fixture', 'usage_scope', 'scope_note', 'note', 'is_git', 'dirty',
              'tree_or_diff_sha256', 'manifest_sha256', 'head_commit', 'file_count', 'changed_files_count',
              'columns', 'top_level_type', 'keys_preview', 'branch', 'origin_url'}
    def logical(entry):
        return {k: v for k, v in entry.items() if k in fields}

    summary = {key: [logical(v) for v in resources[key] if isinstance(v, dict)]
               for key in ('documents', 'datasets') if isinstance(resources.get(key), list)}
    if isinstance(resources.get('code_dir'), dict):
        summary['code_dir'] = logical(resources['code_dir'])
    return summary


_read_text = intent_compiler.read_run_text


def _normalize_verification(status: dict[str, Any], record: Any) -> dict[str, Any]:
    if (
        status.get('state') == 'succeeded'
        and not status.get('verification')
        and isinstance(record, dict)
        and record.get('source') == 'shipped_contract'
    ):
        return dict(status, verification='schema_only')
    return status


def _read_json(path: Path) -> dict[str, Any] | None:
    text = _read_text(path)
    if text is None:
        return None
    try:
        doc = json.loads(text)
    except ValueError:
        return None
    return doc if isinstance(doc, dict) else None


def _stage0_guard(fn, scrub=None):
    clean = (lambda msg: str(scrub(msg))) if scrub is not None else str
    try:
        return fn()
    except stage0.Stage0NotFoundError as exc:
        raise HTTPException(404, clean(str(exc))) from None
    except stage0.Stage0GateError as exc:
        raise HTTPException(409, clean(str(exc))) from None
    except stage0.Stage0Error as exc:
        raise HTTPException(400, clean(str(exc))) from None


def _parse_code_dir_and_uploads(payload: dict[str, Any]) -> tuple[dict[str, Any] | None, list[Upload]]:
    code_dir = None
    raw = _optional(payload.get('code_dir'))
    if raw is not None:
        item = raw if isinstance(raw, dict) else {'path': raw}
        path = _local_directory(item.get('path'), 'code_dir')
        rid = intent_compiler.resource_id('code-' + path.name, 'code')
        code_dir = dict(path=str(path), **_metadata(item, 'code-dir', rid))
    uploads = _uploads(payload)
    if code_dir and any(u.spec['id'] == code_dir['id'] for u in uploads):
        raise HTTPException(400, 'Duplicate resource ID')
    return code_dir, uploads


def _write_uploads(directory: Path, uploads: list[Upload]) -> dict[str, list[dict[str, Any]]]:
    staged: dict[str, list[dict[str, Any]]] = {'docs': [], 'datasets': []}
    for upload in uploads:
        parent = directory / 'uploads' / upload.group
        parent.mkdir(parents=True, exist_ok=True)
        dest = (parent / upload.filename).resolve()
        if dest.parent != parent or not dest.is_relative_to(directory):
            raise HTTPException(400, 'Invalid upload destination')
        with dest.open('xb') as f:
            f.write(upload.data)
        staged[upload.group].append(dict(upload.spec, path=str(dest)))
    return staged


class _ActiveRun:
    """Binds a reserved intent run's lock, cooperative cancel signal, prep/run tasks, and worker futures."""

    def __init__(
        self,
        intent_id: str,
        directory: Path,
        prep_task: asyncio.Task[Any] | None,
        *,
        on_workers_drained: Callable[['_ActiveRun'], None] | None = None,
    ):
        self.intent_id = intent_id
        self.directory = directory
        self.lock = threading.Lock()
        self.cancel_event = threading.Event()
        self.prep_task = prep_task
        self.run_task: asyncio.Task[Any] | None = None
        self.phase = 'preparing'  # 'preparing' -> 'running' -> 'done'
        self.workers: list[asyncio.Future[Any]] = []
        self.cleanup_done = asyncio.Event()
        self.cancel_requested = False
        self.cancel_persisted = False
        self._deferred_release: tuple[asyncio.Future[Any] | None, Path | None] | None = None
        self._on_workers_drained = on_workers_drained

    def _pending_workers_locked(self) -> list[asyncio.Future[Any]]:
        self.workers = [w for w in self.workers if not w.done()]
        return list(self.workers)

    def _notify_worker_done(self, fut: asyncio.Future[Any]) -> None:
        should_drain = False
        with self.lock:
            self.workers = [w for w in self.workers if w is not fut and not w.done()]
            if self._deferred_release is not None and not self.workers:
                should_drain = True
        if should_drain and self._on_workers_drained is not None:
            self._on_workers_drained(self)

    def add_worker(self, fut: asyncio.Future[Any]) -> None:
        already_done = fut.done()
        if not already_done:
            with self.lock:
                self.workers = [w for w in self.workers if not w.done()]
                self.workers.append(fut)
            fut.add_done_callback(self._notify_worker_done)
        else:
            self._notify_worker_done(fut)

    def pending_workers(self) -> list[asyncio.Future[Any]]:
        with self.lock:
            return self._pending_workers_locked()


class FactoryIntentService:
    """Serve Stage 1 Intent Compiler runs under ``root``."""

    def __init__(self, root: str | Path | None = None, *, ontology_dir: str | Path | None = None, invoke=None,
                 advisor_invoke=None, llm_extractor=None):
        raw_root = Path(root).expanduser() if root else intent_compiler.default_root()
        raw_onto = Path(ontology_dir).expanduser() if ontology_dir else intent_compiler.ontology_root()
        self.root = raw_root.resolve()
        self.ontology_dir = raw_onto.resolve()
        self._roots = (self.root, raw_root, self.ontology_dir, raw_onto)
        self._scrub = intent_compiler.make_scrubber(self._roots, ontology_dir=self.ontology_dir)
        self.invoke = invoke
        self.active: dict[str, asyncio.Future[Any]] = {}
        self._entries: dict[str, _ActiveRun] = {}
        self._cancel_drain_timeout_s: float = 2.0
        self.stage0_store = stage0.Stage0SessionStore(
            self.root,
            ontology_dir=self.ontology_dir,
            roots=self._roots,
            advisor_invoke=advisor_invoke,
            llm_extractor=llm_extractor,
        )

    def public(self, value: Any) -> Any:
        return self._scrub(value)

    def _run(
        self,
        directory: Path,
        *extra_roots: str | Path | None,
        cancel_event: threading.Event | None = None,
    ) -> intent_compiler.IntentRun:
        return intent_compiler.IntentRun(
            directory,
            roots=(*self._roots, *extra_roots),
            ontology_dir=self.ontology_dir,
            cancel_event=cancel_event,
        )

    def _contract_view(self, directory: Path, status: dict) -> tuple[str | None, dict, list, list]:
        if status.get('state') != 'succeeded' or status.get('planner_compatible') is False:
            return None, {}, status.get('planner_problems') or [], status.get('grounding_problems') or []
        try:
            raw = (directory / 'contract.yaml').read_bytes()
            doc = yaml.safe_load(raw)
        except FileNotFoundError:
            return None, {}, [], []
        except (UnicodeError, yaml.YAMLError) as exc:
            return None, {}, [f'Invalid contract YAML: {exc}'], []
        problems = req.problems(doc)
        grounding = req.grounding_problems(doc, expected_digest=status.get('contract_sha256'), raw_yaml=raw)
        # Runs predating intake records retain their redacted artifact view for inspection.
        has_intake_record = 'planner_compatible' in status or bool(status.get('contract_sha256'))
        if has_intake_record and (problems or grounding):
            return None, {}, problems, grounding
        text = raw.decode('utf-8')
        if self.public(text) != text:
            text = yaml.safe_dump(self.public(doc), sort_keys=False, allow_unicode=True)
        return text, doc if isinstance(doc, dict) else {}, problems, grounding

    def _directory(self, intent_id: str) -> Path:
        if not intent_compiler.INTENT_ID.fullmatch(intent_id or ''):
            raise HTTPException(404, 'Unknown intent compilation run')
        directory = (self.root / intent_id).resolve()
        if directory.parent != self.root or not directory.is_dir():
            raise HTTPException(404, 'Unknown intent compilation run')
        return directory

    def _status(self, intent_id: str, status: dict[str, Any]) -> dict[str, Any]:
        if status.get('state') in {'pending', 'running'} and intent_id not in self.active:
            status = dict(status, state='interrupted', error=status.get('error') or 'Server restarted during compilation')
        if status.get('state') != 'succeeded' and status.get('planner_compatible'):
            return dict(status, planner_compatible=False)
        return status

    def environment(self, target: str | None = None) -> dict[str, Any]:
        doc = intent_compiler.doctor(ontology_dir=self.ontology_dir, target=target or intent_compiler.DEFAULT_TARGET)
        return self.public({
            'ready': doc['ready'],
            'ontology_dir': doc['ontology_dir'],
            'target': doc['target'],
            'summary': doc['summary'],
            'doctor_output': doc['output'],
            'error': doc.get('error') or doc.get('stderr') or None,
        })

    def presets(self) -> dict[str, Any]:
        return self.public({'presets': intent_compiler.presets(ontology_dir=self.ontology_dir)})

    def targets(self) -> dict[str, Any]:
        return stage0.list_targets(ontology_dir=self.ontology_dir, scrubber=self._scrub)

    def stage0_plan(self, payload: Any) -> dict[str, Any]:
        return _stage0_guard(lambda: self.stage0_store.create_plan(payload), self._scrub)

    def stage0_detail(self, session_id: str) -> dict[str, Any]:
        return _stage0_guard(lambda: self.stage0_store.get(session_id), self._scrub)

    def stage0_confirm(self, session_id: str, payload: Any) -> dict[str, Any]:
        return _stage0_guard(lambda: self.stage0_store.confirm(session_id, payload), self._scrub)

    async def _to_thread_http(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        try:
            return await asyncio.to_thread(fn, *args, **kwargs)
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(500, self.public(str(exc) or type(exc).__name__)[:400]) from None

    async def _to_thread_tracked(
        self,
        entry: _ActiveRun,
        fn: Callable[..., Any],
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        try:
            return await intent_compiler.run_tracked_in_thread(
                fn,
                *args,
                on_worker_future=entry.add_worker,
                on_worker_done=entry._notify_worker_done,
                to_thread_fn=asyncio.to_thread,
                on_loop_closed_cleanup=lambda: self._complete_deferred_release_loop_closed(entry),
                **kwargs,
            )
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(500, self.public(str(exc) or type(exc).__name__)[:400]) from None

    async def _drain_entry_workers(self, entry: _ActiveRun) -> None:
        pending = entry.pending_workers()
        while pending:
            try:
                await asyncio.shield(asyncio.gather(*pending, return_exceptions=True))
            except asyncio.CancelledError:
                pass
            pending = entry.pending_workers()

    def _release_entry(self, entry: _ActiveRun, expected_handle: asyncio.Future[Any] | None = None) -> None:
        with entry.lock:
            entry.phase = 'done'
            entry._deferred_release = None
        if self._entries.get(entry.intent_id) is entry:
            self._entries.pop(entry.intent_id, None)
        if expected_handle is None or self.active.get(entry.intent_id) is expected_handle:
            self.active.pop(entry.intent_id, None)
        entry.cleanup_done.set()

    def _try_complete_deferred_release(self, entry: _ActiveRun) -> None:
        with entry.lock:
            deferred = entry._deferred_release
            if deferred is None or entry.phase == 'done' or entry._pending_workers_locked():
                return
            entry._deferred_release = None
        expected_handle, cleanup_dir = deferred
        if cleanup_dir is not None:
            shutil.rmtree(cleanup_dir, ignore_errors=True)
        self._release_entry(entry, expected_handle=expected_handle)

    def _complete_deferred_release_loop_closed(self, entry: _ActiveRun) -> None:
        with entry.lock:
            deferred = entry._deferred_release
            if deferred is None or entry.phase == 'done':
                return
            entry._deferred_release = None
            entry.phase = 'done'
        expected_handle, cleanup_dir = deferred
        if cleanup_dir is not None:
            shutil.rmtree(cleanup_dir, ignore_errors=True)
        if self._entries.get(entry.intent_id) is entry:
            self._entries.pop(entry.intent_id, None)
        if expected_handle is None or self.active.get(entry.intent_id) is expected_handle:
            self.active.pop(entry.intent_id, None)

    def _persist_cancelled_once(
        self,
        entry: _ActiveRun,
        *extra_roots: str | Path | None,
    ) -> dict[str, Any] | None:
        if not entry.directory.is_dir():
            return None
        with entry.lock:
            already_persisted = entry.cancel_persisted
            entry.cancel_persisted = True
        if already_persisted:
            return _read_json(entry.directory / 'status.json') or {}
        run_obj = self._run(entry.directory, *extra_roots, cancel_event=entry.cancel_event)
        status, _ = run_obj.mark_cancelled()
        return status

    def _on_run_task_done(
        self,
        entry: _ActiveRun,
        task: asyncio.Task[Any],
        *extra_roots: str | Path | None,
    ) -> None:
        with entry.lock:
            if entry.phase == 'done':
                return
            pending_now = entry._pending_workers_locked()
            if pending_now:
                entry._deferred_release = (task, None)
            should_release_now = not pending_now
        if task.cancelled() and entry.directory.is_dir():
            self._persist_cancelled_once(entry, *extra_roots)
        if should_release_now:
            self._release_entry(entry, expected_handle=task)

    async def _run_reserved_async(
        self,
        prepare_fn: Callable[[Path, threading.Event, Callable[[], bool]], Any],
        launch_fn: Callable[[str, Path, Any, _ActiveRun], Awaitable[dict[str, Any]]],
    ) -> dict[str, Any]:
        if self.active:
            raise HTTPException(409, 'An intent compilation run is already in progress')
        intent_id = intent_compiler.new_intent_id()
        directory = self.root / intent_id
        loop = asyncio.get_running_loop()
        slot_fut: asyncio.Future[Any] = loop.create_future()
        entry = _ActiveRun(
            intent_id,
            directory,
            asyncio.current_task(),
            on_workers_drained=self._try_complete_deferred_release,
        )
        # Atomically bind reservation, cooperative cancellation signal, and active slot.
        self._entries[intent_id] = entry
        self.active[intent_id] = slot_fut
        prep_done = False
        launched = False

        def commit_prep() -> bool:
            nonlocal prep_done
            with entry.lock:
                if entry.cancel_event.is_set() or self._entries.get(intent_id) is not entry:
                    return False
                prep_done = True
                return True

        try:
            prepared = await self._to_thread_tracked(entry, prepare_fn, directory, entry.cancel_event, commit_prep)
            if prepared is None:
                raise asyncio.CancelledError()
            with entry.lock:
                if entry.cancel_event.is_set() or self._entries.get(intent_id) is not entry:
                    raise asyncio.CancelledError()
            result = await launch_fn(intent_id, directory, prepared, entry)
            launched = True
            return result
        finally:
            if not launched:
                with entry.lock:
                    entry.cancel_event.set()
                    should_rm = prep_done
                    pending_now = entry._pending_workers_locked()
                    if pending_now:
                        entry._deferred_release = (slot_fut, directory if should_rm else None)
                if not pending_now:
                    if should_rm:
                        shutil.rmtree(directory, ignore_errors=True)
                    self._release_entry(entry, expected_handle=slot_fut)
            elif intent_id not in self.active:
                self._release_entry(entry, expected_handle=slot_fut)

    def _compile_options(self, payload: dict) -> dict:
        try:
            return intent_compiler.compile_options(payload, self.ontology_dir)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None

    def _launch_compile(
        self,
        intent_id: str,
        directory: Path,
        source_input: Any,
        *,
        slug: str | None,
        target: str | None,
        repo: str | None,
        revision: str | None,
        ontology_dir: Path,
        task_dir: Path | None = None,
        code_dir: dict[str, Any] | None = None,
        staged: dict[str, list[dict[str, Any]]],
        options: dict[str, Any] | None = None,
        entry: _ActiveRun | None = None,
    ) -> asyncio.Task[Any]:
        active_entry = entry or self._entries.get(intent_id) or _ActiveRun(
            intent_id,
            directory,
            None,
            on_workers_drained=self._try_complete_deferred_release,
        )
        extra_roots = (task_dir, code_dir['path'] if code_dir else None, ontology_dir)

        async def _runner():
            current = asyncio.current_task()
            try:
                await intent_compiler.compile_intent(
                    source_input,
                    directory,
                    slug=slug,
                    target=target,
                    repo=repo,
                    revision=revision,
                    ontology_dir=ontology_dir,
                    invoke=self.invoke,
                    task_dir=task_dir,
                    code_dir=code_dir,
                    roots=self._roots,
                    cancel_event=active_entry.cancel_event,
                    _on_worker_future=active_entry.add_worker,
                    **staged, **(options or {}),
                )
            except asyncio.CancelledError:
                self._persist_cancelled_once(active_entry, *extra_roots)
                raise
            except Exception as exc:
                if not active_entry.cancel_event.is_set():
                    cur = _read_json(directory / 'status.json') or {}
                    if cur.get('state') not in intent_compiler.TERMINAL_STATES:
                        fallback_run = self._run(
                            directory, *extra_roots,
                            cancel_event=active_entry.cancel_event,
                        )
                        fallback_run.update(
                            state='failed', phase=None, error=fallback_run.scrub(str(exc))[:400], finished=time.time(),
                        )
            finally:
                await self._drain_entry_workers(active_entry)
                self._release_entry(active_entry, expected_handle=current)

        with active_entry.lock:
            if active_entry.cancel_event.is_set() or (entry is not None and self._entries.get(intent_id) is not active_entry):
                raise asyncio.CancelledError()
            task = asyncio.get_running_loop().create_task(_runner())
            active_entry.phase = 'running'
            active_entry.run_task = task
            self._entries[intent_id] = active_entry
            self.active[intent_id] = task
        task.add_done_callback(lambda t: self._on_run_task_done(active_entry, t, *extra_roots))
        return task

    async def stage0_compile(self, session_id: str, payload: Any) -> dict[str, Any]:
        if payload is None:
            payload = {}
        if not isinstance(payload, dict):
            raise HTTPException(400, 'Expected JSON object')

        def _prepare(
            directory: Path,
            cancelled: threading.Event,
            commit_prep: Callable[[], bool],
        ) -> tuple[dict[str, Any], dict[str, Any] | None, dict[str, list[dict[str, Any]]], dict[str, Any]] | None:
            if cancelled.is_set():
                return None
            payload_nested = payload.get('compile_options')
            if payload_nested is not None and not isinstance(payload_nested, dict):
                raise HTTPException(400, 'compile_options must be an object')
            raw_opts = {
                **(self._compile_options(payload_nested) if isinstance(payload_nested, dict) else {}),
                **self._compile_options(payload),
            }
            options = self._compile_options(raw_opts) if raw_opts else {}
            session = self.stage0_detail(session_id)
            locked_task = session.get('task_input') or {}
            locked_options = locked_task.get('compile_options') or {}
            if not isinstance(locked_options, dict):
                raise HTTPException(400, 'Locked Stage-0 compile_options must be an object')
            locked_ec = locked_task.get('execution_constraints')
            locked_effective = {
                **(self._compile_options(locked_ec) if isinstance(locked_ec, dict) else {}),
                **self._compile_options(locked_options),
            }
            if any(key in locked_effective and locked_effective[key] != value for key, value in options.items()):
                raise HTTPException(400, 'Compile options conflict with the locked Stage-0 task input')
            merged_options = {**locked_effective, **options}
            options = self._compile_options(merged_options) if merged_options else {}
            code_dir, uploads = _parse_code_dir_and_uploads(payload)
            if cancelled.is_set():
                return None
            directory.mkdir(parents=True, exist_ok=False)
            try:
                handoff = _stage0_guard(
                    lambda: self.stage0_store.prepare_compile_handoff(session_id, directory), self._scrub,
                )
                if cancelled.is_set():
                    shutil.rmtree(directory, ignore_errors=True)
                    return None
                staged = _write_uploads(directory, uploads)
                if cancelled.is_set():
                    shutil.rmtree(directory, ignore_errors=True)
                    return None
                self._run(directory).update(
                    state='pending', created=time.time(), stage0_session_id=session_id, **options,
                )
                if not commit_prep():
                    shutil.rmtree(directory, ignore_errors=True)
                    return None
                return handoff, code_dir, staged, options
            except BaseException:
                shutil.rmtree(directory, ignore_errors=True)
                raise

        async def _launch(intent_id: str, directory: Path, prepared: Any, entry: _ActiveRun) -> dict[str, Any]:
            handoff, code_dir, staged, options = prepared
            mark_lock = threading.Lock()
            mark_cancelled = False
            mark_committed = False
            prev_compiled_id: str | None = None

            def _commit_mark() -> bool:
                nonlocal mark_committed, prev_compiled_id
                with mark_lock:
                    if mark_cancelled or entry.cancel_event.is_set():
                        return False
                    prev = self.stage0_store.mark_compiled(session_id, intent_id)
                    mark_committed = True
                    prev_compiled_id = prev if isinstance(prev, str) else None
                    return True

            def _rollback_mark() -> None:
                nonlocal mark_cancelled
                with mark_lock:
                    mark_cancelled = True
                    did_commit, restore_id = mark_committed, prev_compiled_id
                if did_commit:
                    self.stage0_store.unmark_compiled(
                        session_id, intent_id, restore_intent_id=restore_id,
                    )

            try:
                if not await self._to_thread_tracked(entry, _commit_mark):
                    raise asyncio.CancelledError()
                response = self.public({
                    'id': intent_id,
                    'stage0_session_id': session_id,
                    'spec_id': handoff['target_id'],
                })
                compile_kwargs: dict[str, Any] = {
                    'slug': handoff['slug'],
                    'target': handoff['target_id'],
                    'repo': handoff['repo'],
                    'revision': handoff['revision'],
                    'ontology_dir': handoff['overlay_dir'],
                    'code_dir': code_dir,
                    'staged': staged,
                    'options': options,
                }
                launch_params = inspect.signature(self._launch_compile).parameters
                if 'entry' in launch_params or any(
                    p.kind is inspect.Parameter.VAR_KEYWORD for p in launch_params.values()
                ):
                    compile_kwargs['entry'] = entry
                self._launch_compile(
                    intent_id, directory, handoff['task_input'],
                    **compile_kwargs,
                )
            except BaseException:
                rollback_task = asyncio.ensure_future(self._to_thread_tracked(entry, _rollback_mark))
                rollback_task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
                with contextlib.suppress(BaseException):
                    await asyncio.shield(rollback_task)
                raise
            return response

        return await self._run_reserved_async(_prepare, _launch)

    def listing(self) -> dict[str, Any]:
        runs = []
        for r in intent_compiler.runs(self.root):
            st = self._status(r['id'], r)
            if st.get('state') == 'succeeded' and not st.get('verification'):
                st = _normalize_verification(st, _read_json(self.root / r['id'] / 'intent-record.json'))
            runs.append(st | {'id': r['id']})
        return self.public({'runs': runs, 'busy': sorted(self.active)})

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
            round_entry: dict[str, Any] = {
                'round': int(folder.name),
                'finished': bool(res),
                'tool_calls': res.get('tool_calls', []),
                'layer': res.get('layer') or res.get('phase'),
                'passed': res.get('passed'),
                'errors': res.get('errors') or res.get('error'),
            }
            for metric_key in ('duration_s', 'model_calls', 'model_duration_s', 'retries', 'model', 'usage'):
                if metric_key in res:
                    round_entry[metric_key] = res[metric_key]
            rounds.append(round_entry)
        contract_yaml, doc, planner_problems, grounding_problems = self._contract_view(directory, status)
        resources = doc.get('workspace_resources') or {}
        contract_summary = req.summary_metadata(doc) if contract_yaml and not (planner_problems or grounding_problems) else None

        record = _read_json(directory / 'intent-record.json') or {}
        status = _normalize_verification(status, record)
        ground_yaml = _read_text(directory / 'ground.yaml')
        if ground_yaml and not resources:
            try:
                packet = yaml.safe_load(ground_yaml) or {}
                resources = (packet.get('request') or {}).get('workspace_resources') or packet.get('user_resources') or {}
            except yaml.YAMLError:
                pass  # Grounding may still be writing its packet.
        summary = _workspace_summary(resources)
        notes = record.get('resource_notes')
        if not isinstance(notes, dict):
            notes = {}
        for entry in [*summary.get('documents', []), *summary.get('datasets', []), summary.get('code_dir', {})]:
            if entry.get('id') in notes:
                entry.setdefault('note', notes[entry['id']])
        return self.public({
            'workspace_resources': summary,
            'tool_calls': record.get('tool_calls', []),
            'id': intent_id,
            'status': status,
            'rounds': rounds,
            'request': _read_json(directory / 'request.json'),
            'ground_yaml': ground_yaml,
            'decision_yaml': _read_text(directory / 'decision.yaml'),
            'check_txt': _read_text(directory / 'check.txt'),
            'sheet_txt': _read_text(directory / 'sheet.txt'),
            'contract_summary': contract_summary,
            'planner_problems': planner_problems,
            'grounding_problems': grounding_problems,
            'planner_compatible': bool(contract_yaml) and not (planner_problems or grounding_problems),
            'clarification': _read_json(directory / 'clarification.json'),
            'footage_available': (directory / 'footage.jsonl').is_file(),
            'record': record or None,
            'stage0': _read_json(directory / 'stage0' / 'summary.json'),
        }) | {'contract_yaml': contract_yaml}

    def footage(self, intent_id: str) -> dict[str, Any]:
        directory = self._directory(intent_id)
        return self.public(footage.load_run_footage(directory, include_upstream=False))

    def contract_yaml(self, intent_id: str) -> str:
        directory = self._directory(intent_id)
        status = self._status(intent_id, _read_json(directory / 'status.json') or {})
        contract, _, _, _ = self._contract_view(directory, status)
        if contract is None:
            raise HTTPException(404, 'Verified contract.yaml not available')
        return contract

    def _prepare_start(
        self,
        payload: dict[str, Any],
        directory: Path,
        cancelled: threading.Event,
        commit_prep: Callable[[], bool],
    ) -> dict[str, Any] | None:
        if cancelled.is_set():
            return None
        preset_id = payload.get('preset_id')
        text = payload.get('text')
        input_json = payload.get('input_json')
        if input_json is not None and not isinstance(input_json, dict):
            raise HTTPException(400, 'input_json must be a JSON object')
        nested = (input_json or {}).get('compile_options', {})
        if not isinstance(nested, dict):
            raise HTTPException(400, 'compile_options must be an object')
        payload_nested = payload.get('compile_options')
        if payload_nested is not None and not isinstance(payload_nested, dict):
            raise HTTPException(400, 'compile_options must be an object')
        ec_nested = (input_json or {}).get('execution_constraints')
        ec_opts = self._compile_options(ec_nested) if isinstance(ec_nested, dict) else {}
        merged_options = {
            **self._compile_options(nested),
            **ec_opts,
            **self._compile_options(input_json or {}),
            **(self._compile_options(payload_nested) if isinstance(payload_nested, dict) else {}),
            **self._compile_options(payload),
        }
        options = self._compile_options(merged_options) if merged_options else {}
        if preset_id and options:
            raise HTTPException(400, 'Run options require custom compilation')
        slug = _optional(payload.get('id')) or _optional(payload.get('slug'))
        target = _optional(payload.get('target'))
        repo = _optional(payload.get('repo'))
        revision = _optional(payload.get('revision'))
        try:
            intent_compiler.validate_repositories(input_json, repo=repo, ontology_dir=self.ontology_dir)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None

        task_dir_value = _optional(payload.get('task_dir'))
        task_dir = _local_directory(task_dir_value, 'task_dir') if task_dir_value is not None else None
        code_dir, uploads = _parse_code_dir_and_uploads(payload)
        if preset_id and (uploads or code_dir or task_dir):
            raise HTTPException(400, 'Workspace resources require custom compilation')
        if preset_id and (not isinstance(preset_id, str) or not intent_compiler.RESOURCE_ID.fullmatch(preset_id)):
            raise HTTPException(400, 'Invalid intent preset ID')
        if not (preset_id or task_dir or isinstance(input_json, dict) or (isinstance(text, str) and text.strip())):
            raise HTTPException(400, 'Expected non-empty text, input_json, preset_id or task_dir')
        if cancelled.is_set():
            return None

        directory.mkdir(parents=True, exist_ok=False)
        try:
            staged = _write_uploads(directory, uploads)
            if cancelled.is_set():
                shutil.rmtree(directory, ignore_errors=True)
                return None
            self._run(directory).update(state='pending', created=time.time(), **options)
            if not commit_prep():
                shutil.rmtree(directory, ignore_errors=True)
                return None
            return {
                'preset_id': preset_id,
                'source_input': input_json if isinstance(input_json, dict) else text,
                'slug': str(slug) if slug else None,
                'target': str(target) if target else None,
                'repo': str(repo) if repo else None,
                'revision': str(revision) if revision else None,
                'task_dir': task_dir,
                'code_dir': code_dir,
                'staged': staged,
                'options': options,
            }
        except BaseException:
            shutil.rmtree(directory, ignore_errors=True)
            raise

    def _launch_start(
        self,
        intent_id: str,
        directory: Path,
        prep: dict[str, Any],
        *,
        entry: _ActiveRun | None = None,
    ) -> dict[str, Any]:
        active_entry = entry or self._entries.get(intent_id) or _ActiveRun(
            intent_id,
            directory,
            None,
            on_workers_drained=self._try_complete_deferred_release,
        )
        preset_id = prep['preset_id']
        if preset_id:
            async def go_preset():
                current = asyncio.current_task()
                try:
                    mat_fn = intent_compiler.materialize_preset
                    mat_kwargs: dict[str, Any] = {'ontology_dir': self.ontology_dir, 'roots': self._roots}
                    params = inspect.signature(mat_fn).parameters
                    if 'cancel_event' in params or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
                        mat_kwargs['cancel_event'] = active_entry.cancel_event
                    await self._to_thread_tracked(active_entry, mat_fn, str(preset_id), directory, **mat_kwargs)
                except asyncio.CancelledError:
                    self._persist_cancelled_once(active_entry)
                    raise
                except Exception as exc:
                    if not active_entry.cancel_event.is_set():
                        cur = _read_json(directory / 'status.json') or {}
                        if cur.get('state') not in intent_compiler.TERMINAL_STATES:
                            self._run(directory, cancel_event=active_entry.cancel_event).update(
                                state='failed', phase=None, error=self.public(str(exc))[:400], finished=time.time(),
                            )
                finally:
                    await self._drain_entry_workers(active_entry)
                    self._release_entry(active_entry, expected_handle=current)

            with active_entry.lock:
                if active_entry.cancel_event.is_set() or (
                    entry is not None and self._entries.get(intent_id) is not active_entry
                ):
                    raise asyncio.CancelledError()
                task = asyncio.get_running_loop().create_task(go_preset())
                active_entry.phase = 'running'
                active_entry.run_task = task
                self._entries[intent_id] = active_entry
                self.active[intent_id] = task
            task.add_done_callback(lambda t: self._on_run_task_done(active_entry, t))
            return {'id': intent_id}

        compile_kwargs: dict[str, Any] = {
            'slug': prep['slug'],
            'target': prep['target'],
            'repo': prep['repo'],
            'revision': prep['revision'],
            'ontology_dir': self.ontology_dir,
            'task_dir': prep['task_dir'],
            'code_dir': prep['code_dir'],
            'staged': prep['staged'],
            'options': prep.get('options') or {},
        }
        launch_params = inspect.signature(self._launch_compile).parameters
        if 'entry' in launch_params or any(
            p.kind is inspect.Parameter.VAR_KEYWORD for p in launch_params.values()
        ):
            compile_kwargs['entry'] = active_entry
        self._launch_compile(
            intent_id, directory, prep['source_input'],
            **compile_kwargs,
        )
        return {'id': intent_id}

    async def start_async(self, payload: Any) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise HTTPException(400, 'Expected JSON object')

        async def _launch(intent_id: str, directory: Path, prep: dict[str, Any], entry: _ActiveRun) -> dict[str, Any]:
            fn = self._launch_start
            params = inspect.signature(fn).parameters
            if 'entry' in params or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
                return fn(intent_id, directory, prep, entry=entry)
            return fn(intent_id, directory, prep)

        return await self._run_reserved_async(
            lambda directory, cancelled, commit_prep: self._prepare_start(
                payload, directory, cancelled, commit_prep,
            ),
            _launch,
        )

    async def cancel_async(self, intent_id: str) -> dict[str, Any]:
        if not intent_compiler.INTENT_ID.fullmatch(intent_id or ''):
            raise HTTPException(404, 'Unknown intent compilation run')
        directory = (self.root / intent_id).resolve()
        dir_exists = directory.parent == self.root and directory.is_dir()
        entry = self._entries.get(intent_id)
        active_handle = self.active.get(intent_id)
        if entry is None and active_handle is None and not dir_exists:
            raise HTTPException(404, 'Unknown intent compilation run')
        if entry is None and (active_handle is None or active_handle.done()):
            if active_handle is not None and self.active.get(intent_id) is active_handle:
                self.active.pop(intent_id, None)
            status = _read_json(directory / 'status.json') or {} if dir_exists else {}
            state = str(status.get('state') or 'finished')
            raise HTTPException(409, f'Intent compilation run is already {state}')

        was_running = True
        if entry is not None:
            with entry.lock:
                pending_now = entry._pending_workers_locked()
                if entry.phase == 'done' or entry.cancel_requested:
                    already_done = True
                    already_cancelling = entry.cancel_requested
                    target_task = None
                    was_running = False
                    needs_finalize_now = False
                elif entry.run_task is not None and entry.run_task.done() and not pending_now:
                    already_done = True
                    already_cancelling = False
                    target_task = entry.run_task
                    was_running = True
                    needs_finalize_now = True
                else:
                    entry.cancel_requested = True
                    entry.cancel_event.set()
                    already_done = False
                    already_cancelling = False
                    was_running = entry.phase == 'running'
                    target_task = entry.run_task if was_running else entry.prep_task
                    needs_finalize_now = False
            if needs_finalize_now and target_task is not None:
                self._on_run_task_done(entry, target_task)
            if already_done:
                status = _read_json(directory / 'status.json') or {} if dir_exists else {}
                state = str(status.get('state') or ('cancelled' if already_cancelling else 'finished'))
                if already_cancelling and state in {'pending', 'running'}:
                    state = 'cancelling'
                raise HTTPException(409, f'Intent compilation run is already {state}')
            if target_task is not None and not target_task.done():
                target_task.cancel()
            # When already running, persist cancelled status monotonically BEFORE waiting so late worker
            # threads cannot overwrite it; when still preparing, let prep cleanup remove the staging dir first.
            if was_running and directory.is_dir():
                cur = _read_json(directory / 'status.json') or {}
                if cur.get('state') in intent_compiler._NON_CANCELLED_TERMINAL_STATES:
                    raise HTTPException(409, f"Intent compilation run is already {cur['state']}")
                self._persist_cancelled_once(entry)
            # Wait cleanly for task + worker thread cleanup (never force-pop self.active while worker is still live!).
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(entry.cleanup_done.wait(), timeout=self._cancel_drain_timeout_s)
            pending = entry.pending_workers()
            if pending:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(
                        asyncio.shield(asyncio.gather(*pending, return_exceptions=True)),
                        timeout=self._cancel_drain_timeout_s,
                    )
        elif active_handle is not None:
            active_handle.cancel()
            if isinstance(active_handle, asyncio.Task):
                await asyncio.wait({active_handle}, timeout=self._cancel_drain_timeout_s)
            if self.active.get(intent_id) is active_handle and active_handle.done():
                self.active.pop(intent_id, None)

        terminal_other = intent_compiler._NON_CANCELLED_TERMINAL_STATES
        if was_running and directory.is_dir():
            status = _read_json(directory / 'status.json') or {}
            if status.get('state') in terminal_other:
                raise HTTPException(409, f"Intent compilation run is already {status['state']}")
            if status.get('state') != 'cancelled':
                if entry is not None:
                    status = self._persist_cancelled_once(entry) or status
                else:
                    status, _ = self._run(directory).mark_cancelled()
        else:
            status = {
                'state': 'cancelled',
                'phase': None,
                'error': 'Intent compilation cancelled',
                'finished': time.time(),
            }
        return self.public({'id': intent_id, 'state': 'cancelled', 'status': status})


def attach_intent_routes(app: FastAPI, service: FactoryIntentService | None = None) -> FactoryIntentService:
    from . import production_studio
    production_studio.attach(app)
    service = service or FactoryIntentService()
    call = service._to_thread_http

    @app.get(PREFIX + '/environment')
    async def environment(target: str | None = Query(None, max_length=250)):
        return await call(service.environment, target) if target else await call(service.environment)

    @app.get(PREFIX + '/presets')
    async def presets():
        return await call(service.presets)

    async def _read_upload_body(request: Request):
        try:
            return await read_json_body(request, max_bytes=TOTAL_LIMIT * 6 + 1024 * 1024)
        except HTTPException as exc:
            if exc.status_code == 413:
                raise HTTPException(400, 'Upload request exceeds size limit') from None
            raise

    @app.get(PREFIX + '/targets')
    async def targets():
        return await call(service.targets)

    @app.post(PREFIX + '/stage0/plan')
    async def stage0_plan(request: Request):
        check_origin(request)
        payload = await read_json_body(request, max_bytes=4 * 1024 * 1024)
        return await call(service.stage0_plan, payload)

    @app.get(PREFIX + '/stage0/{session_id}')
    async def stage0_detail(session_id: str):
        return await call(service.stage0_detail, session_id)

    @app.post(PREFIX + '/stage0/{session_id}/confirm')
    async def stage0_confirm(session_id: str, request: Request):
        check_origin(request)
        payload = await read_json_body(request, max_bytes=2 * 1024 * 1024)
        return await call(service.stage0_confirm, session_id, payload)

    @app.post(PREFIX + '/stage0/{session_id}/compile', status_code=202)
    async def stage0_compile(session_id: str, request: Request):
        check_origin(request)
        payload = await _read_upload_body(request)
        return await service.stage0_compile(session_id, payload)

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
        payload = await _read_upload_body(request)
        return await service.start_async(payload)

    @app.post(PREFIX + '/runs/{intent_id}/cancel')
    async def cancel_run(intent_id: str, request: Request):
        check_origin(request)
        return await service.cancel_async(intent_id)

    app.state.factory_intent_service = service
    return service
