"""Factory-native export and live-home views; no model work during reads.

Every location is explicit configuration; nothing is read from a fixed home-relative path.
The operator supplies roots through FACTORY_RUN_ROOTS (os.pathsep separated); without it no runs are listed.
FACTORY_HISTORY_ROOTS (os.pathsep separated, beneath the run roots) marks read-only historical homes.
FACTORY_FEATURED_RUNS (comma separated task ids, or <home directory name>/<task id>) marks runs to open first.
FACTORY_LIVE_DEMOS is a JSON array of read-only native demo registrations.
Campaign measurements read FACTORY_MEASUREMENT_ROOT; without it the measurement listing is empty.
FACTORY_ENGINE_BENCH_ROOT is a directory holding a normalized engine-bench.jsonl dataset (and optional
engine-bench.meta.json, README.md, strict-history.md); FACTORY_ENGINE_BENCH_TASKS (comma separated task ids)
lists the runs that advertise it. Without the root the benchmark endpoints report the dataset as unavailable.
Launching is opt-in: FACTORY_LAUNCH_ROOT contains reviewed task JSON templates;
FACTORY_LAUNCH_HOME_ROOT is a dedicated directory for new session homes.
Operator controls act only on writable live homes.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from math import isfinite
import os
from pathlib import Path
import re
import shutil
import tempfile
import subprocess
import sys
import time
from typing import Literal
from urllib.parse import urlsplit
import uuid

from fastapi import FastAPI, HTTPException, Query, Request
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse, PlainTextResponse

from jiuwenswarm.factory import corrections, monitor, run_records, story, taskgraph, telemetry
from jiuwenswarm.factory.export import snapshot
from jiuwenswarm.factory.contract import CONTRACTS
from jiuwenswarm.factory.redact import sanitize, scrub_bytes
from jiuwenswarm.factory.run_pause import current_in
from jiuwenswarm.factory.store import FactoryError
from . import factory_cc_activity, factory_nodes, factory_planner, factory_planner_story
from .capsule_catalog import CapsuleCatalog, _parse as parse_material
from .capsule_evidence import capsule_usage, collect_capsule_evidence
from .engine_bench import read_engine_bench, read_engine_bench_document

from jiuwenswarm.gateway.channel_manager.web.factory_measurements import MeasurementEvidence
from jiuwenswarm.gateway.channel_manager.web.factory_session import controller_is_locked, session_snapshot
# The Spark demo walkthrough template (scripts/spark/recorder_live_demo.py); loaded only when launched.
RECORDER_WALKTHROUGH = 'recorder-evidence-walkthrough'

PREFIX = '/api/factory'
MAX_FILE = 16 * 1024 * 1024
SAFE_ID = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,199}$')
HEADLINE_ID = re.compile(r'^source:OPS/final-headlines\.json@sha256:([a-f0-9]{64})$')
OPERATOR_OPS = ('hold', 'release', 'reopen')
LEGACY_RESUMABLE = ('paused', 'partial')
MAX_CHECKS = 8  # node checks kept per output in the compact view, newest last
DEMO_REPORT_PATH = 'reports/lab-report.html'
TERMINAL_DEMO_STATES = {'finished', 'stopped'}


@dataclass(frozen=True)
class LiveDemo:
    home: Path
    task_id: str
    title: str
    order: int
    replay_root: Path | None = None


def live_demo_settings(registrations):
    if registrations is None:
        registrations = json.loads(os.environ.get('FACTORY_LIVE_DEMOS', '[]'))
    if not isinstance(registrations, list):
        raise ValueError('FACTORY_LIVE_DEMOS must be an array')
    demos = {}
    for row in registrations:
        if (not isinstance(row, dict)
                or not all(isinstance(row.get(key), str) and row[key].strip()
                           for key in ('home', 'task_id', 'title'))
                or not SAFE_ID.fullmatch(row['task_id'])
                or type(row.get('order')) is not int or row['order'] <= 0
                or ('replay_root' in row and (not isinstance(row['replay_root'], str) or not row['replay_root'].strip()))):
            raise ValueError('Invalid native demo registration')
        home = Path(row['home']).expanduser().resolve()
        replay_root = Path(row['replay_root']).expanduser().resolve() if 'replay_root' in row else None
        key = home, row['task_id']
        if key in demos or (replay_root is not None and
                            (home.is_relative_to(replay_root) or replay_root.is_relative_to(home))):
            raise ValueError('Duplicate demo or overlapping demo home and replay root')
        demos[key] = LiveDemo(home, row['task_id'], row['title'].strip(), row['order'], replay_root)
    return demos


def _id_list(value, env):
    """Explicit identifiers (a list, or a comma separated string; env when value is None)."""
    if value is None:
        value = os.environ.get(env, '')
    if isinstance(value, str):
        value = value.split(',')
    return [item.strip() for item in value if isinstance(item, str) and item.strip()]


def _hash(data):
    return hashlib.sha256(data).hexdigest()


def _file_text(content):
    text = scrub_bytes(content).decode(errors='replace')
    has_duplicate_keys = False

    def collect_pairs(pairs):
        nonlocal has_duplicate_keys
        value = dict(pairs)
        if len(value) != len(pairs):
            has_duplicate_keys = True
        return value

    try:
        parsed = json.loads(text, object_pairs_hook=collect_pairs)
    except ValueError:
        return text
    safe = sanitize(parsed)
    # An overwritten key can still carry sensitive data in the original text.
    if has_duplicate_keys or safe != parsed:
        return json.dumps(safe, ensure_ascii=False, indent=2)
    return text


def _inside(root, relative):
    path = root / relative
    if Path(relative).is_absolute() or '..' in Path(relative).parts:
        raise ValueError('Path must be relative to the run')
    for parent in (path, *path.parents):
        if parent == root.parent:
            break
        if parent.is_symlink():
            raise ValueError('Symlinks are not evidence files')
    resolved = path.resolve()
    if not resolved.is_relative_to(root):
        raise ValueError('Path escapes run')
    return resolved


CURATED_SCHEMA = 'factory.curated-replay/1'
SCRATCH_HOME = re.compile(r'^(?:web-\d{8}T\d{6}Z-[0-9a-f]{8}|synthetic-.*)$')


def curated_replay(path):
    """Step order of a curated replay bundle (built by scripts/spark/build_demo_replays.py on branch demo/cc-star-ui-20261120), else None."""
    replay = path / 'replay.json'
    if not replay.is_file() or replay.is_symlink():
        return None
    value = _json(replay)
    if not isinstance(value, dict) or value.get('schema') != CURATED_SCHEMA or not isinstance(value.get('steps'), list):
        return None
    for cursor, step in enumerate(value['steps'], 1):
        step['event_cursor'] = cursor
        step['recorded_plan_nodes'] = step.get('graph_nodes', [])
        if value.get('graph_mode') != 'recorded':
            step['graph_nodes'] = curated_graph_nodes(step)
    return value


def _record_title(ref):
    if ref.get('table') == 'file':
        return ref.get('source', ref['id']).removeprefix('OPS/') + (f" line {ref['line']}" if ref.get('line') else '')
    return f"{ref['table'].rstrip('s')} · {ref['id']}"


def curated_graph(replay, task_id):
    """The replay as a task graph: one node per step, chained in order, each with
    a child node per record it shows. Every node points at real record ids; the
    graph itself is a projection of the curated step order, labelled as such."""
    nodes = []
    previous = None
    for step in replay['steps']:
        key = f"step-{step['step']}"
        records = step.get('records') or []
        nodes.append(dict(
            node_id=key, title=f"{step['step']}. {step['presentation_title']}", kind=step['original_kind'],
            label_kind='Replay step', state='done', depends_on=[previous] if previous else [],
            evidence_ids=[r['id'] for r in records], attempt_ids=[], reason=step.get('say', ''),
            recorded=step.get('created_utc'), capability=None))
        for index, ref in enumerate(records, 1):
            nodes.append(dict(
                node_id=f'{key}-record-{index}', title=_record_title(ref), kind=ref['table'],
                label_kind='Record' if ref['table'] != 'file' else 'OPS record line', state='done',
                depends_on=[key], evidence_ids=[ref['id']], attempt_ids=[], reason='',
                source_home=ref.get('source_home') or 'OPS', task_id=ref.get('task_id'), capability=None))
        previous = key
    return dict(schema='factory.taskgraph/1', task_id=task_id, rev=len(replay['steps']), nodes=nodes, history=[],
                projection='curated replay steps; every node cites real record ids',
                ready_frontier=[], blocked_reasons={})


def curated_graph_nodes(step):
    key = f"step-{step['step']}"
    return [key] + [f'{key}-record-{i}' for i in range(1, len(step.get('records') or []) + 1)]


def curated_events(replay):
    """One story event per curated step, carrying the original record kind and summary."""
    events = []
    for cursor, step in enumerate(replay['steps'], 1):
        events.append(dict(
            cursor=cursor, id=(step.get('correction') or {}).get('id') or step['primary_record'],
            kind=step['original_kind'], summary=step['original_summary'],
            created=step['created'], step=step['step'], presentation_title=step['presentation_title'],
            say=step.get('say', ''), graph_nodes=step.get('graph_nodes') or curated_graph_nodes(step),
            node_id=step.get('node_id'), replayed_from=step.get('replayed_from'),
            replay_source=step.get('replay_source'), correction=step.get('correction'),
            mark='·', rev=step.get('graph_rev')))
    return events


def _json(path):
    if path.stat().st_size > MAX_FILE:
        raise ValueError('JSON evidence exceeds view limit')
    return json.loads(path.read_text())


def _identity(path):
    """File identity for caches: any content change moves mtime/ctime (ctime cannot be set back)."""
    s = path.stat()
    return (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)


def _contains_symlink(root):
    # os.scandir reuses directory entry types: one walk, no per-file stat.
    pending = [root]
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in entries:
                if entry.is_symlink():
                    return True
                if entry.is_dir(follow_symlinks=False):
                    pending.append(entry.path)
    return False


def _compact_verifier(value):
    if not isinstance(value, dict):
        return None
    keep = {k: value.get(k) for k in ('cc', 'capability', 'release', 'state', 'passed', 'stage_reached', 'reason')
            if value.get(k) is not None}
    keep['checks'] = [{k: c.get(k) for k in ('name', 'status', 'stage', 'detail')}
                      for c in value.get('checks') or [] if isinstance(c, dict)]
    return keep


def _compact_review(value):
    if not isinstance(value, dict):
        return None
    keep = {k: value.get(k) for k in ('verdict', 'summary', 'passed', 'reason', 'reviewer', 'packet_artifact', 'reply_artifact', 'advisory')
            if value.get(k) is not None}
    keep['findings'] = [{k: f.get(k) for k in ('severity', 'file', 'line', 'problem')}
                        for f in value.get('findings') or [] if isinstance(f, dict)]
    return keep


def _check_spec(task, node, contract_node):
    """The check declared on the graph node or its contract."""
    spec = node.get('check')
    if not spec:
        constraints = task.get('constraints')
        defaults = constraints.get('node_checks') if isinstance(constraints, dict) else None
        spec = defaults.get(node.get('kind')) if isinstance(defaults, dict) else None
    if spec:
        return spec
    if contract_node:
        from jiuwenswarm.factory.node_contract import check_spec
        return check_spec(contract_node)
    return None


def _reopened_at(graph):
    """Per node, when an operator last reopened it or an ancestor: only later attempts and checks count."""
    nodes = {n['node_id']: n for n in graph.get('nodes', [])}
    children = {}
    for key, node in nodes.items():
        for dep in node.get('depends_on', []):
            children.setdefault(dep, []).append(key)
    result = {}
    for entry in graph.get('history', []):
        if entry.get('origin') != 'operator':
            continue
        for change in (entry.get('patch') or {}).get('reopen', []):
            frontier = [change.get('node_id')]
            while frontier:
                key = frontier.pop()
                if key in nodes and result.get(key, -1) < entry.get('created', 0):
                    result[key] = entry.get('created', 0)
                    frontier.extend(children.get(key, []))
    return result


def node_check_view(data, graph, *, limit=MAX_CHECKS, only_node=None):
    """Compact per-node checking record: the node contract's work (CCs, capability), the verified
    outputs and their node_check observations, newest last. Only host records; nothing is inferred."""
    from jiuwenswarm.factory.node_contract import from_contract
    from jiuwenswarm.factory.node_check import outputs_of, tool_entries
    task = data['tasks'][0]
    tid = task['task_id']
    document = from_contract(data.get('_contract') or {}) or {}
    contract_nodes = {n.get('node_id'): n for n in document.get('nodes', []) if isinstance(n, dict)}
    rows = {}
    for row in data.get('observations', []):
        values = row.get('values') if isinstance(row.get('values'), dict) else {}
        if row.get('kind') == 'node_check' and row.get('task_id', tid) == tid and values.get('node_id'):
            rows.setdefault(values['node_id'], []).append(row)
    reopened = _reopened_at(graph)
    view = {}
    for node in graph.get('nodes', []):
        key = node['node_id']
        if only_node is not None and key != only_node:
            continue
        contract_node = contract_nodes.get(node.get('node_contract'))
        entries, tools, node_review = [], [], None
        try:
            spec = _check_spec(task, node, contract_node) or {}
            if spec:
                entries = outputs_of(spec)
            if 'ccs' in spec:
                tools = list(tool_entries(spec))
                node_review = spec['verifier']['review']
        except (ValueError, KeyError, TypeError):
            entries, tools = [], []
        if not entries and not contract_node and key not in rows:
            continue
        verifiers = {v.get('output'): v for v in (contract_node or {}).get('verifiers', []) if isinstance(v, dict)}
        names = [e['name'] for e in entries]
        for row in rows.get(key, []):
            name = row['values'].get('output', 'change')
            if name not in names:
                names.append(name)  # checked under settings the node no longer declares
        outputs = []
        for name in names:
            entry = next((e for e in entries if e['name'] == name), None)
            output_tools = [tool for tool in tools if tool['name'] == name]
            checks = []
            history = [r for r in rows.get(key, []) if r['values'].get('output', 'change') == name]
            for row in history[-limit:] if limit else history:
                values = row['values']
                checks.append(dict(
                    obs_id=row['obs_id'], created=row.get('created'), state=values.get('state'),
                    passed=bool(values.get('passed')), reason=values.get('reason'), kind=values.get('kind'),
                    same_settings=entry is not None and values.get('entry') in [entry, *output_tools],
                    superseded=key in reopened and (row.get('created') or 0) < reopened[key],
                    cited=row['obs_id'] in node.get('evidence_ids', []), reused_from=values.get('reused_from'),
                    seconds=(values.get('seconds') or {}).get('total'),
                    verifier=_compact_verifier(values.get('verifier')), review=_compact_review(values.get('review')),
                    found=sorted(values['found']) if isinstance(values.get('found'), dict) else None,
                    artifacts=row.get('source_artifacts') or []))
            declaration = output_tools[0] if len(output_tools) == 1 else entry or {}
            review = declaration.get('review')
            if node_review is not None and declaration.get('kind') in ('diff', 'evidence'):
                review = node_review
            pinned = declaration.get('inputs') or (verifiers.get(name) or {}).get('inputs')
            outputs.append(dict(
                name=name, kind=declaration.get('kind') or (checks[-1]['kind'] if checks else None),
                required=declaration.get('required', True) if entry else False, declared=entry is not None,
                verifier=declaration.get('verifier'), stage=declaration.get('stage'), review=bool(review),
                review_mode=('advisory' if review == 'advisory' else 'blocking' if review else None),
                inputs=pinned or None, criteria=list(declaration.get('criteria') or []), checks=checks))
        work = (contract_node or {}).get('work') or {}
        view[key] = dict(
            node_contract=node.get('node_contract'), objective=(contract_node or {}).get('objective'),
            helpful_ccs=list(work.get('helpful_ccs') or []), capability=work.get('capability') or node.get('capability'),
            requirement_ids=list((contract_node or {}).get('requirement_ids') or []),
            outputs=outputs, reopened_at=reopened.get(key))
    return view


class FactoryHttpService:
    def __init__(self, roots=None, launch_root=None, launch_home_root=None, measurement_root=None, *,
                 capsule_catalog=None, historical_roots=None, live_demos=None, featured_runs=None,
                 engine_bench_root=None, engine_bench_tasks=None):
        histories = historical_roots if historical_roots is not None else os.environ.get(
            'FACTORY_HISTORY_ROOTS', '').split(os.pathsep)
        self.historical_roots = tuple(Path(p).expanduser().resolve() for p in histories if p)
        self.live_demos = live_demo_settings(live_demos)
        configured_roots = roots if roots is not None else os.environ.get('FACTORY_RUN_ROOTS', '').split(os.pathsep)
        demo_roots = [path for demo in self.live_demos.values() for path in (demo.home, demo.replay_root) if path]
        self.roots = tuple(dict.fromkeys(Path(p).expanduser().resolve() for p in (*configured_roots, *demo_roots) if p))
        self.featured_runs = frozenset(_id_list(featured_runs, 'FACTORY_FEATURED_RUNS'))
        bench_root = engine_bench_root or os.environ.get('FACTORY_ENGINE_BENCH_ROOT')
        self.engine_bench_root = Path(bench_root).expanduser().resolve() if bench_root else None
        self.engine_bench_tasks = frozenset(_id_list(engine_bench_tasks, 'FACTORY_ENGINE_BENCH_TASKS'))
        self.measurements = MeasurementEvidence(measurement_root or os.environ.get('FACTORY_MEASUREMENT_ROOT') or None)
        if launch_root is None:
            launch_root = os.environ.get('FACTORY_LAUNCH_ROOT')
        self.launch_root = Path(launch_root).expanduser().resolve() if launch_root else None
        if launch_home_root is None:
            launch_home_root = os.environ.get('FACTORY_LAUNCH_HOME_ROOT')
        self.launch_home_root = Path(launch_home_root).expanduser().resolve() if launch_home_root else None
        self.capsule_catalog = capsule_catalog or CapsuleCatalog()
        # Per-file caches keyed by _identity: valid JSON verdicts and SHA256 digests.
        self._valid_json = {}
        self._digests = {}
        self._worker_calls = {}
        if self.launch_home_root and (self._historical(self.launch_home_root)
                                      or not any(self.launch_home_root.is_relative_to(r) for r in self.roots)):
            raise ValueError('Launch homes must be beneath a writable run root')

    @staticmethod
    def run_id(path, task_id=''):
        return _hash((str(path) + '\0' + task_id).encode())[:24]

    def directories(self):
        seen = set()
        def visit(path, depth):
            if path.is_symlink() or not path.is_dir() or path in seen:
                return
            seen.add(path)
            if (path / 'MANIFEST.json').is_file() or (path / 'factory.sqlite').is_file():
                yield path
            elif depth < 4:
                for child in sorted(path.iterdir()):
                    if not child.name.startswith('.'):
                        yield from visit(child, depth + 1)
        for root in self.roots:
            if root.is_dir():
                yield from visit(root, 0)

    def catalog(self):
        result = []
        native = {}
        replay_sources = []
        for path in self.directories():
            try:
                replay = None
                if (path / 'MANIFEST.json').is_file():
                    self.bundle_safe(path)
                    tasks = _json(_inside(path, 'records/tasks.json'))
                    kind = 'bundle'
                    replay = curated_replay(path)
                else:
                    for rel in ('factory.sqlite', 'factory.sqlite-wal'):
                        _inside(path, rel)
                    tasks = monitor.tasks(path)  # reads a stable copy of SQLite + WAL
                    kind = 'live'
                for task in tasks:
                    tid = task['task_id']
                    if not SAFE_ID.fullmatch(tid):
                        continue
                    item = dict(id=self.run_id(path, tid), name=tid, task_id=tid, kind=kind, source_name=path.name,
                                status='replay' if kind == 'bundle' else 'live',
                                updated=path.stat().st_mtime, objective=task.get('objective', ''))
                    # Task names can be reused by separate launches, so bind the original creation record too.
                    created = task.get('created')
                    task_identity = (tid, created)
                    has_creation_record = type(created) in (int, float) and isfinite(created) and created > 0
                    if has_creation_record:
                        item['created'] = created
                    if kind == 'live' and has_creation_record:
                        native.setdefault((path.name, task_identity), []).append(item)
                    if tid in self.featured_runs or f'{path.name}/{tid}' in self.featured_runs:
                        item['featured'] = True
                    if self.engine_bench_root is not None and tid in self.engine_bench_tasks:
                        item['engine_bench'] = True
                    if replay:
                        item.update(name=replay['title'], demo=True, demo_order=replay.get('order', 0),
                                    objective=replay.get('summary', ''))
                        if replay.get('presentation_header'):
                            item['contract_demo'] = True
                            if replay.get('graph_mode') == 'recorded' and replay.get('primary_task') == tid:
                                homes = replay.get('source_homes')
                                if isinstance(homes, list) and has_creation_record:
                                    replay_sources.append((item, task_identity, homes))
                    elif kind == 'live':
                        demo = self.live_demos.get((path, tid))
                        if demo:
                            item.update(name=demo.title, demo=True, demo_order=demo.order, contract_demo=True,
                                        live_demo=True, read_only=True)
                        elif self._historical(path):
                            item.update(read_only=True, status='replay')
                        elif SCRATCH_HOME.match(path.name):
                            item['scratch'] = True
                    result.append((item, path))
            except (OSError, ValueError, KeyError):
                continue
        # Older export snapshots of the same task are duplicates of the newest.
        newest = {}
        for item, _ in result:
            if item['kind'] == 'bundle' and not item.get('demo'):
                key = item['task_id']
                if key not in newest or item['updated'] > newest[key]['updated']:
                    newest[key] = item
        for item, _ in result:
            if item['kind'] == 'bundle' and not item.get('demo') and newest[item['task_id']] is not item:
                item['duplicate'] = True
        preferred = sorted(replay_sources, key=lambda source: (
            source[0]['demo_order'] if isinstance(source[0]['demo_order'], (int, float)) else 0,
            -source[0]['updated'], source[0]['id'],
        ))
        paths = {item['id']: path for item, path in result}
        for replay, identity, homes in preferred:
            matches = {origin['id']: origin for home in homes if isinstance(home, str)
                       for origin in native.get((home, identity), [])}
            if len(matches) == 1:
                run_id, origin = matches.popitem()
                if origin.get('live_demo'):
                    demo = self.live_demos[paths[run_id], origin['task_id']]
                    archive_path = paths[replay['id']]
                    if demo.replay_root is None or not archive_path.is_relative_to(demo.replay_root):
                        continue
                replay['original_run_id'] = run_id
                origin.setdefault('demo_replay_id', replay['id'])
                if origin.get('live_demo'):
                    origin['status'] = 'Stopped' if replay['name'].endswith(' · Stopped') else 'replay'
        return result

    def _historical(self, path):
        return any(path.is_relative_to(root) for root in self.historical_roots)

    def resolve(self, run_id):
        for item, path in self.catalog():
            if item['id'] == run_id:
                return item, path
        raise HTTPException(404, 'Factory run not found')

    def templates(self):
        if not self.launch_root or not self.launch_root.is_dir():
            return []
        templates = []
        for path in sorted(self.launch_root.glob('*.json')):
            if path.is_symlink() or not SAFE_ID.fullmatch(path.stem):
                continue
            try:
                task = _json(_inside(self.launch_root, path.name))
            except (OSError, ValueError):
                continue
            if not isinstance(task, dict):
                continue
            labels = task.get('operator_labels')
            name = labels.get('display_name') if isinstance(labels, dict) else None
            name = name if isinstance(name, str) and name else path.stem
            component = task.get('component_cc')
            capsules = [component] if isinstance(component, str) and component else []
            if path.stem == 'star-capsule-inspection':
                from scripts.spark.prepare_inspection_home import NAMES
                capsules = list(NAMES)
            template = dict(id=path.stem, name=name, capsules=capsules)
            for field in ('contract_id', 'objective'):
                if isinstance(task.get(field), str):
                    template[field] = task[field]
            templates.append(template)
        return templates

    def listing(self):
        from . import production_studio
        managed = production_studio.settings() is not None
        return sanitize(dict(runs=[item for item, _ in self.catalog()], launch_templates=[] if managed else self.templates(),
                             launch_enabled=bool(self.launch_root and self.launch_home_root) and not managed,
                             live_demos_enabled=bool(self.live_demos)))

    def capsules(self, usage):
        catalog = self.capsule_catalog.listing()
        if usage:
            summary = capsule_usage(self, {row['id'] for row in catalog['capsules']})
            for capsule in catalog['capsules']:
                capsule.update(summary[capsule['id']])
        return catalog

    def capsule_detail(self, name):
        detail = self.capsule_catalog.detail(name)
        detail['evidence'] = collect_capsule_evidence(
            self, detail['id'], release=detail['digest'] or detail['expected_digest'],
            starred=detail['starred'], analysis=detail['kind'] == 'analysis',
        )
        return detail

    def bundle_safe(self, path):
        # story.load_source reads records/contracts itself: validate those inputs
        # before calling the shared helper, including any nested symlink.
        if _contains_symlink(path):
            raise ValueError('Bundle contains a symlink')
        for folder in ('records', 'contracts'):
            for child in (path / folder).glob('*.json'):
                target = _inside(path, child.relative_to(path))
                key = (target, _identity(target))
                if key not in self._valid_json:
                    _json(target)
                    self._valid_json[key] = True

    def load(self, item, path, *, include_transcript=True):
        if item['kind'] == 'bundle':
            self.bundle_safe(path)
            return story.load_source(path)
        for relative in ('factory.sqlite', 'factory.sqlite-wal',
                         f"sessions/{item['task_id']}.jsonl", f"sessions/{item['task_id']}.state.json"):
            _inside(path, relative)
        # Read the database copy, never initialize SQLite inside a graph home.
        with tempfile.TemporaryDirectory(prefix='factory-http-') as directory:
            temporary = Path(directory)
            self.copy_store(path, temporary)
            data = snapshot(temporary, item['task_id'])
            cid = data['tasks'][0].get('contract_id')
            self.validate_contract(cid, home=path)
            from jiuwenswarm.factory.contract import register_task_base
            register_task_base(item['task_id'], path, cid)
            transcript = (_inside(path, f"sessions/{item['task_id']}.jsonl")
                          if include_transcript and not item.get('live_demo') else None)
            relative = f"sessions/{item['task_id']}.state.json"
            original = _inside(path, relative)
            if original.is_file():
                if original.stat().st_size > MAX_FILE:
                    raise ValueError('Session state exceeds view limit')
                target = temporary / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(original, target)
            inbox = _inside(path, f"operator-inbox/{item['task_id']}")
            return story.load_source(item['task_id'], temporary, records=data, transcript_path=transcript, notes_path=inbox)

    @staticmethod
    def copy_store(path, temporary):
        paths = [_inside(path, name) for name in ('factory.sqlite', 'factory.sqlite-wal')]

        def stamps():
            return [_identity(p) if p.is_file() else None for p in paths]

        for _ in range(5):
            try:
                before = stamps()
                for source, stamp in zip(paths, before):
                    target = temporary / source.name
                    if stamp is None:
                        target.unlink(missing_ok=True)
                    else:
                        shutil.copyfile(source, target)
                if before == stamps():
                    return
            except FileNotFoundError:
                continue  # SQLite can checkpoint and remove the WAL between the two reads.
        raise ValueError('Factory evidence changed during read; retry')

    def validate_contract(self, contract, home=None):
        if not contract:
            return
        contract_path = Path(contract)
        if '/' not in contract and not contract.endswith('.json'):
            contract_path = CONTRACTS / (contract + '.json')
        elif home is not None and not contract_path.is_absolute():
            contract_path = Path(home) / contract_path
        resolved = contract_path.resolve()
        permitted = (*self.roots, CONTRACTS.resolve())
        if not any(resolved.is_relative_to(root) for root in permitted):
            raise ValueError('Contract path is outside allowed evidence roots')
        root = next(root for root in permitted if resolved.is_relative_to(root))
        _inside(root, contract_path.absolute().relative_to(root))

    def expected(self, item, path, data):
        if item['kind'] == 'bundle':
            manifest = _json(_inside(path, 'MANIFEST.json'))
            if not isinstance(manifest, dict):
                raise ValueError('Invalid native manifest')
            return manifest
        result = {}
        for artifact in data.get('artifacts', []):
            relative = artifact['location']
            if not Path(relative).parts or Path(relative).parts[0] != 'artifacts':
                raise ValueError('Live artifact location is outside artifacts directory')
            result[relative] = artifact['sha256']
        return result

    def files(self, item, path, data):
        expected = self.expected(item, path, data)
        if item['kind'] == 'bundle':
            names = set(expected) | {p.relative_to(path).as_posix() for p in path.rglob('*') if p.is_file()}
        else:
            names = set(expected)
            local_files = () if item.get('live_demo') else (
                f"sessions/{item['task_id']}.jsonl", f"sessions/{item['task_id']}.state.json", 'launch.log',
            )
            for rel in local_files:
                if (path / rel).is_file():
                    names.add(rel)
        labels = {}
        identities = {}
        media_types = {}
        display_names = {}
        if item['kind'] == 'bundle' and (path / 'provenance.json').is_file():
            provenance = _json(_inside(path, 'provenance.json'))
            display_names = {k: v['display_name'] for k, v in (provenance.get('files') or {}).items()
                     if isinstance(v, dict) and v.get('display_name')}
        artifacts = data.get('artifacts', [])
        if item['kind'] == 'bundle' and (path / 'artifacts.json').is_file():
            artifacts = _json(_inside(path, 'artifacts.json'))
        for artifact in artifacts:
            relative = artifact.get('exported_path') if item['kind'] == 'bundle' else artifact.get('location')
            label = artifact.get('artifact_id', '')
            if label.startswith('source:') and '@sha256:' in label:
                label = label.removeprefix('source:').rsplit('@sha256:', 1)[0]
            if relative and artifact.get('media_type'):
                media_types[relative] = artifact['media_type']
            if relative and label:
                labels.setdefault(relative, []).append(label)
                identities.setdefault(relative, []).append(artifact['artifact_id'])
        rows = []
        for name in sorted(names):
            target = _inside(path, name)
            wanted = expected.get(name)
            file_type = {'media_type': media_types[name]} if name in media_types else {}
            if not target.is_file():
                rows.append(dict(path=name, display_path=display_names.get(name) or ' · '.join(labels.get(name, [name])), artifact_ids=identities.get(name, []), size=0, sha256=None, expected_sha256=wanted, integrity='missing', **file_type))
                continue
            size = target.stat().st_size
            digest = self.cached_hash(target)
            rows.append(dict(path=name, display_path=display_names.get(name) or ' · '.join(labels.get(name, [name])), artifact_ids=identities.get(name, []), size=size, sha256=digest, expected_sha256=wanted,
                             integrity=('verified' if digest == wanted else 'mismatch') if wanted else 'untracked', **file_type))
        return rows

    def cached_hash(self, path):
        key = (path, _identity(path))
        if key not in self._digests:
            if len(self._digests) > 100_000:
                self._digests.clear()
            self._digests[key] = self.file_hash(path)
        return self._digests[key]

    @staticmethod
    def file_hash(path):
        digest = hashlib.sha256()
        with path.open('rb') as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b''):
                digest.update(chunk)
        return digest.hexdigest()

    def _planner_story(self, item, data, planner, replay, trails):
        if not item.get('contract_demo'):
            planner = None
        home = item['source_name']
        replay = factory_planner_story.curated_with_plan(replay, planner, item['task_id'], home)
        if replay:
            return replay, curated_events(replay)
        native = self.events(data, trails=trails)
        if planner:
            native = factory_planner_story.native_with_plan(native, planner, data['tasks'][0], home)
        return replay, native

    def planner_plan(self, item, path, data, graph, files=None):
        if not any(entry.get('origin') == 'seed' for entry in graph.get('history', [])):
            return None
        task = data['tasks'][0]
        active = data.get('_contract')
        observation_path = None
        allow_run_contract = False
        candidates = []
        if item['kind'] == 'bundle':
            manifest = self.expected(item, path, data)
            if files is not None:
                observation_path = next((row['path'] for row in files
                                         if row['path'] == 'records/observations.json'
                                         and row['integrity'] == 'verified'), None)
            else:
                evidence = 'records/observations.json'
                target = _inside(path, evidence)
                if manifest.get(evidence) and target.is_file() and self.cached_hash(target) == manifest[evidence]:
                    observation_path = evidence
            for relative, expected in sorted(manifest.items()):
                if not re.fullmatch(r'(?:contracts|contract-versions)/[^/]+\.json', relative):
                    continue
                target = _inside(path, relative)
                if target.is_file() and self.cached_hash(target) == expected:
                    candidates.append((target, relative, expected))
        elif active and task.get('contract_id'):
            sources = self.live_contract_sources(data, home=path)
            candidates.extend((target, None, digest) for target, digest in sources)
            if sources:
                current, expected = sources[0]
                allow_run_contract = bool(expected and current.is_file() and self.cached_hash(current) == expected)
        contracts = []
        for target, relative, expected in dict.fromkeys(candidates):
            try:
                digest = self.cached_hash(target)
                if expected and digest != expected:
                    continue
                document = _json(target)
            except (OSError, ValueError):
                continue
            if not isinstance(document, dict) or document.get('contract_id') != (active or {}).get('contract_id'):
                continue
            contracts.append(dict(document=document, source=dict(kind='contract-file', id=document['contract_id'],
                                  path=relative, sha256=digest, version=document.get('version'))))
        return factory_planner.project(data, graph, contracts, observation_path, allow_run_contract=allow_run_contract)

    def live_contract_sources(self, data, home=None):
        task = data['tasks'][0]
        constraints = task.get('constraints') or {}
        reference = constraints.get('contract_revision') or task.get('contract_id')
        if not reference:
            return []
        self.validate_contract(reference, home=home)
        if '/' in reference or reference.endswith('.json'):
            current = (Path(home) / reference) if (home is not None and not Path(reference).is_absolute()) else Path(reference)
        else:
            current = CONTRACTS / (reference + '.json')
        candidates = [(current, constraints.get('contract_sha256'))]
        for row in factory_nodes.recent_rows(data, 'operator_contract_revision'):
            for filename, digest_key in (('previous_file', 'previous_sha256'), ('contract_file', 'contract_sha256')):
                name, expected = row['values'].get(filename), row['values'].get(digest_key)
                if expected and isinstance(name, str) and re.fullmatch(r'[A-Za-z0-9_-]+\.json', name):
                    for root in dict.fromkeys((current.parent, CONTRACTS)):
                        target = _inside(root, name)
                        if target.is_file():
                            candidates.append((target, expected))
        return list(dict.fromkeys(candidates))

    def live_contract_versions(self, item, data, home=None):
        if not item.get('live_demo') or not data.get('_contract'):
            return [], {}
        amendments = {row['values'].get('contract_sha256'): row['values']
                      for row in factory_nodes.recent_rows(data, 'operator_contract_revision')}
        versions, files = {}, {}
        for target, expected in self.live_contract_sources(data, home=home):
            if not expected or not target.is_file() or target.stat().st_size > MAX_FILE:
                continue
            raw = target.read_bytes()
            if len(raw) > MAX_FILE or _hash(raw) != expected:
                continue
            contract = json.loads(raw)
            version = contract.get('version')
            if contract.get('contract_id') != data['tasks'][0].get('contract_id') or type(version) is not int or version in versions:
                continue
            path = 'contract-versions/' + target.name
            source = amendments.get(expected) or {}
            marker = (contract.get('extensions') or {}).get('muse.r11-calibration-amendment') or {}
            amendment = str(source['amendment']).zfill(3) if source.get('amendment') else marker.get('amendment')
            versions[version] = dict(version=version, path=path, sha256=expected, amendment=amendment,
                                     reason=marker.get('method_note') or source.get('reason'))
            files[path] = dict(path=path, display_path=f'Owner contract · revision {version}',
                               size=len(raw), media_type='application/json', artifact_ids=[],
                               sha256=expected, expected_sha256=expected, integrity='verified',
                               content=_file_text(raw), truncated=False)
        return [versions[version] for version in sorted(versions)], files

    def detail(self, run_id):
        item, path = self.resolve(run_id)
        data = self.load(item, path)
        plan = taskgraph.from_records(data)
        state = self._state(item, path, data, plan)
        files = self.files(item, path, data)
        contract_versions, version_files = self.live_contract_versions(item, data, home=path)
        files.extend({key: value for key, value in row.items() if key not in {'content', 'truncated'}}
                     for row in version_files.values())
        planner_plan = self.planner_plan(item, path, data, plan, files)
        if planner_plan:
            planner_plan = {key: value for key, value in planner_plan.items() if key != '_file'}
            files = [row for row in files if row['path'] != factory_planner.ARTIFACT_PATH] + [planner_plan['artifact']]
        published_report = None
        if item.get('live_demo') and state['run_state']['state'] in TERMINAL_DEMO_STATES:
            item['status'] = 'Stopped' if state['run_state']['state'] == 'stopped' else 'replay'
            archive = self.demo_report(item)
            if archive:
                _, published_report, archived_files = archive
                native_paths = {file['path'] for file in files}
                files.extend(file for file in archived_files.values() if file['path'] not in native_paths)
        bundled = curated_replay(path) if item['kind'] == 'bundle' else None
        trails = corrections.project(data)
        # Live homes retain their Story when the graph finishes. Stepper views belong to exports.
        replay = bundled
        if item['kind'] == 'bundle' and replay is None:
            replay = factory_nodes.native_replay(data, plan, files, item['source_name'], trails=trails)
        replay, events = self._planner_story(item, data, planner_plan, replay, trails)
        if item['kind'] == 'live':
            _inside(path, 'telemetry/events.jsonl')
            trace = telemetry.read_events(path, item['task_id'])
        else:
            trace_path = _inside(path, 'telemetry.jsonl')
            trace = [json.loads(line) for line in trace_path.read_text().splitlines() if line.strip()] if trace_path.is_file() else []
        checks = node_check_view(data, plan)
        cc_activity, _, _ = self.capsule_activity(item, path, data, plan)
        return sanitize(dict(run=item, records=data, contract=data.get('_contract', {}),
                             contract_versions=contract_versions,
                             graph=curated_graph(bundled, item['task_id'])
                             if bundled and bundled.get('graph_mode') != 'recorded' else plan,
                             recorded_plan=plan if bundled else None, node_checks=checks, planner_plan=planner_plan,
                             cc_overview=factory_nodes.overview(data, plan, checks, self.capsule_catalog),
                             cc_activity=cc_activity,
                             scheduler_models=self._scheduler_models(path, item['task_id']),
                             correction_overview={n['node_id']: trails.get(n['node_id'], {}).get('counts',
                                 dict(findings=0, notes=0, repairs=0)) for n in plan['nodes']},
                             **state, stack=monitor.engine_stack(data),
                             telemetry=trace, files=files, events=events,
                             summary=dict(meta=data.get('_meta', {}), telemetry=telemetry.summary(trace)),
                             session=self._session(item, path, data)
                             if item['kind'] == 'live' and not item.get('live_demo') else None,
                             published_report=published_report,
                             curated=replay))

    def demo_report(self, item):
        archive_id = item.get('demo_replay_id') if item.get('live_demo') else None
        if not archive_id:
            return None
        archived, archive_path = self.resolve(archive_id)
        replay = curated_replay(archive_path)
        header = (replay or {}).get('presentation_header') or {}
        if header.get('report_kind') not in {'run', 'lab'}:
            return None
        data = self.load(archived, archive_path)
        verified = {file['path']: file for file in self.files(archived, archive_path, data)
                    if file['integrity'] == 'verified'}
        if DEMO_REPORT_PATH not in verified:
            return None
        return archive_path, header, verified

    @staticmethod
    def _scheduler_models(path, task_id):
        """Models the scheduler agent ran with, read from its session file; empty when there is none."""
        try:
            session = _inside(path, f'sessions/{task_id}.scheduler.jsonl')
        except Exception:  # noqa: BLE001 - a bundle or an unexpected task id has no scheduler session
            return []
        if not session.is_file():
            return []
        found = []
        for model in re.findall(r'"model":\s*"([^"]{1,80})"', session.read_text(errors='replace')):
            if model not in found:
                found.append(model)
        return found

    @staticmethod
    def _running(path):
        return controller_is_locked(_inside(path, 'controller.lock'))

    def _state(self, item, path, data, plan):
        live = item['kind'] == 'live'
        running = live and self._running(path)
        markers = {}
        if live:
            for name in ('PAUSE.md', 'HALT.md', 'STEP.md'):
                marker = _inside(path, name)
                try:
                    with marker.open('rb') as stream:
                        markers[name] = dict(text=stream.read(4096).decode(errors='replace'), mtime=marker.stat().st_mtime)
                except (FileNotFoundError, IsADirectoryError):
                    continue
        state = factory_nodes.run_state(data, plan, markers, running, time.time())
        controls = None
        if live and not item.get('read_only'):
            controller = data['_meta']['controller_state']
            active_pause = bool(current_in(data))
            resume_mode = self._resume_mode(item, data, running)
            controls = dict(operator=True, running=running, outcome=controller.get('outcome'),
                            stop_reason=controller.get('stop_reason'), pause=not active_pause, resume=bool(resume_mode),
                            resume_mode=resume_mode, revise=bool(data['tasks'][0].get('contract_id')), revise_apply=not running)
        return dict(run_state=state, controls=controls)

    def state(self, run_id):
        item, path = self.resolve(run_id)
        data = self.load(item, path, include_transcript=False)
        return sanitize(self._state(item, path, data, taskgraph.from_records(data)))

    def _node(self, run_id, node_id):
        if not SAFE_ID.fullmatch(node_id):
            raise HTTPException(400, 'Invalid plan node')
        item, path = self.resolve(run_id)
        data = self.load(item, path, include_transcript=False)
        plan = taskgraph.from_records(data)
        node = next((n for n in plan['nodes'] if n['node_id'] == node_id), None)
        if node is None:
            raise HTTPException(404, 'Factory node not found')
        return item, path, data, node, node_check_view(data, plan, limit=None, only_node=node_id).get(node_id, {})

    def _worker_transcript(self, path):
        if not path.is_file():
            return []
        key = _identity(path)
        cached = self._worker_calls.get(path)
        if cached is None or cached[0] != key:
            cached = key, factory_nodes.worker_calls(path)
            self._worker_calls[path] = cached
        return cached[1]

    def capsule_activity(self, item, path, data, plan, catalog=None):
        tid = item['task_id']
        releases = factory_nodes.sealed_releases(_inside(path, 'ccstore/releases'))
        paths = {}
        call_run_id = item['id']
        cutoff = None
        portable = None
        ccstore = None
        native_home = None
        receipt_run_id = item['id']
        if item['kind'] == 'live':
            native_home = path
            transcript = _inside(path, f'sessions/{tid}.jsonl')
            if not item.get('live_demo'):
                paths['transcript'] = f'sessions/{tid}.jsonl'
        else:
            def verified(relative):
                expected = manifest.get(relative)
                target = _inside(path, relative)
                return expected and target.is_file() and self.cached_hash(target) == expected

            manifest = self.expected(item, path, data)
            if verified(factory_cc_activity.PORTABLE_PATH):
                try:
                    portable = _json(_inside(path, factory_cc_activity.PORTABLE_PATH))
                except (OSError, ValueError):
                    pass
            paths.update({key: name for key, name in (('observations', 'records/observations.json'),
                                                       ('attempts', 'records/attempts.json'),
                                                       ('decisions', 'records/decisions.json'))
                          if verified(name)})
            if verified('ccstore/calls.sqlite'):
                ccstore = _inside(path, 'ccstore/calls.sqlite')
            archived = _inside(path, 'session.jsonl')
            transcript = archived if verified('session.jsonl') else None
            if transcript:
                paths['transcript'] = 'session.jsonl'
            if origin_id := item.get('original_run_id'):
                created = data['tasks'][0].get('created')
                if type(created) in (int, float) and isfinite(created) and created > 0:
                    origin = next(((native, root) for native, root in (catalog if catalog is not None else self.catalog())
                                   if native['id'] == origin_id and native['kind'] == 'live'
                                   and native['task_id'] == tid and native.get('created') == created), None)
                    if origin:
                        native, root = origin
                        native_home = root
                        retained = factory_nodes.sealed_releases(_inside(root, 'ccstore/releases'))
                        releases = retained | releases
                        if not archived.exists():
                            transcript = _inside(root, f'sessions/{tid}.jsonl')
                            call_run_id = native['id']
                            cutoff = factory_cc_activity.archive_cutoff(data)
        calls = self._worker_transcript(transcript) if transcript is not None else []
        if cutoff is not None:
            calls = factory_cc_activity.calls_as_of(calls, cutoff)
        if ccstore is None and native_home is not None:
            ccstore = _inside(native_home, 'ccstore/calls.sqlite')
            receipt_run_id = item.get('original_run_id') or item['id']
        receipts = factory_cc_activity.ccstore_calls(ccstore, releases) if ccstore is not None else None
        single_task = native_home is not None and len(monitor.tasks(native_home)) == 1
        boundary = factory_cc_activity.archive_cutoff(data) if item['kind'] == 'bundle' else float('inf')
        activity = factory_cc_activity.project(
            data, plan, calls, releases, paths, call_run_id,
            receipts=[row for row in receipts or [] if row['created'] <= boundary],
            receipt_run_id=receipt_run_id,
            allow_untagged=single_task,
            source_availability=dict(worker_transcript=transcript is not None and transcript.is_file(),
                                     ccstore=receipts is not None),
        )
        if portable is not None:
            activity = factory_cc_activity.merge_portable(activity, portable, data, plan, item.get('original_run_id'))
        return activity, calls, releases

    def node(self, run_id, node_id):
        item, path, data, node, checks = self._node(run_id, node_id)
        tid = item['task_id']
        briefs = []
        if item['kind'] == 'live':
            scheduler = _inside(path, f'sessions/{tid}.scheduler.jsonl')
            if scheduler.is_file():
                briefs = run_records.read_briefs(path, tid)
        activity, calls, releases = self.capsule_activity(item, path, data, taskgraph.from_records(data))
        node_activity = activity[node_id]
        call_ids = {source['id'] for capsule in node_activity['capsules'] for source in capsule['uses']
                    if source['kind'] == 'worker-call'}
        calls = [dict(call, node_id=node_id) for call in calls if call['id'] in call_ids]
        trail = corrections.project(data).get(node_id, dict(counts=dict(findings=0, notes=0, repairs=0), events=[]))
        return sanitize(factory_nodes.node_detail(data, node, checks, self.capsule_catalog, briefs, calls, releases,
                                                 lambda artifact: self.node_artifact(item, path, artifact))
                        | dict(corrections=trail, cc_activity=node_activity))

    def node_artifact(self, item, path, artifact):
        relative = artifact.get('location') if item['kind'] == 'live' else artifact.get('exported_path')
        if not relative or not Path(relative).parts or Path(relative).parts[0] != 'artifacts':
            return {}
        try:
            target = _inside(path, relative)
            with target.open('rb') as stream:
                raw = stream.read(1024 * 1024 + 1)
            if len(raw) <= 1024 * 1024 and _hash(raw) == artifact['sha256']:
                data = json.loads(raw)
                return data if isinstance(data, dict) else {}
        except (ValueError, OSError):
            pass
        return {}

    def node_material(self, run_id, node_id, cc, relative):
        row = next((c for c in self.node(run_id, node_id)['capsules'] if c['id'] == cc), None)
        if row is None or row.get('material_source') != 'sealed':
            raise HTTPException(404, 'No sealed material for this node capsule')
        file = next((f for f in row['files'] if f['path'] == relative), None)
        if file is None:
            raise HTTPException(404, 'The file is not part of the sealed capsule release')
        _, path = self.resolve(run_id)
        target = _inside(path, Path('ccstore/releases') / row['material_digest'] / 'bundle' / relative)
        with target.open('rb') as stream:
            raw = stream.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024 or _hash(raw) != file['expected_sha256']:
            raise HTTPException(422, 'The sealed capsule material failed integrity or size verification')
        content = scrub_bytes(raw).decode(errors='replace')
        parsed, _ = parse_material(relative, content)
        return sanitize(dict(file, content=content, parsed=parsed, integrity='verified', truncated=False))

    def node_diff(self, run_id, node_id, output):
        item, path, data, node, checks = self._node(run_id, node_id)
        row = next((o for o in factory_nodes.outputs_view(data, node, checks.get('outputs', [])) if o['id'] == output), None)
        aid = row['summary'].get('diff_artifact_id') if row else None
        if not aid:
            raise HTTPException(404, 'No recorded diff for this node output')
        file = next((f for f in self.files(item, path, data) if aid in f['artifact_ids']), None)
        if not file or file['integrity'] != 'verified':
            raise HTTPException(422, 'The recorded node diff could not be verified')
        target = _inside(path, file['path'])
        with target.open('rb') as stream:
            raw = stream.read(MAX_FILE + 1)
        if len(raw) > MAX_FILE or _hash(raw) != file['expected_sha256']:
            raise HTTPException(422, 'The recorded node diff failed integrity or size verification')
        return sanitize(dict(content=scrub_bytes(raw).decode(errors='replace'), path=file['path'],
                             source=row['summary'].get('diff_source') or row['source'], artifact_id=aid,
                             base=row['summary'].get('base'), head=None))

    def _live(self, run_id):
        item, path = self.resolve(run_id)
        if item['kind'] != 'live' or item.get('read_only') or self._historical(path):
            raise HTTPException(403, 'Operator controls require a writable live factory home')
        return item, path

    @staticmethod
    def _swarm_source(root, discovery_id, lane):
        from jiuwenswarm.factory.capsule_swarm import manufacturing_source

        try:
            return manufacturing_source(root, discovery_id, lane)
        except KeyError as exc:
            raise HTTPException(404, exc.args[0]) from None

    @staticmethod
    def _swarm_manufacture_status(store, link):
        from jiuwenswarm.factory import cc_factory, scheduler_actions
        from jiuwenswarm.factory.capsule_swarm import MANUFACTURE_LAUNCH_GRACE

        task, request = link['task_id'], link['request_id']
        terminal = cc_factory.result(store, task, request_id=request)
        if terminal:
            candidate = next(iter(terminal['candidates']), {})
            return dict(link, status=terminal['outcome'], job_id=terminal['job_id'],
                        record_id=terminal['obs_id'], release=candidate.get('release'),
                        registration_id=candidate.get('registration_id'),
                        reason=terminal.get('reason') or next(iter(candidate.get('reasons', [])), None))
        job = cc_factory.pending_job(store, task, request)
        if job:
            status = 'running' if job['deadline'] > time.time() else 'expired'
            return dict(link, status=status, job_id=job['job_id'], record_id=job['obs_id'])
        wait = cc_factory.pending_rsi_wait(store, task, request)
        if wait:
            return dict(link, status='awaiting_rsi', record_id=wait['obs_id'])
        open_request = next((row for row in scheduler_actions.open_cc_requests(store, task)
                             if row['obs_id'] == request), None)
        if open_request is None:
            status = 'closed'
        elif open_request.get('deadline', 0) <= time.time():
            status = 'expired'
        elif link.get('launch_started') and time.time() - link['launch_started'] < MANUFACTURE_LAUNCH_GRACE:
            status = 'queued'
        else:
            status = 'launch_unconfirmed'
        return dict(link, status=status, record_id=request)

    def swarm_manufactures(self, root, discovery_id, lane):
        from jiuwenswarm.factory import capsule_swarm
        from jiuwenswarm.factory.store import Store

        source = self._swarm_source(root, discovery_id, lane)
        links = capsule_swarm.manufacturing_links(root, discovery_id, lane)
        statuses = {(row['factory_run_id'], row['request_id']): dict(row, status='unavailable') for row in links}
        options = []
        for item, path in self.catalog():
            if item['kind'] != 'live' or item.get('read_only') or self._historical(path):
                continue
            try:
                with Store(path) as store:
                    for key, link in tuple(statuses.items()):
                        if key[0] == item['id'] and link['task_id'] == item['task_id']:
                            statuses[key] = self._swarm_manufacture_status(store, link)
                    for request, _ in capsule_swarm.manufacturing_requests(store, item['task_id'], source):
                        if (item['id'], request['obs_id']) not in statuses:
                            options.append(dict(factory_run_id=item['id'], task_id=item['task_id'],
                                                request_id=request['obs_id'], node_id=request['node_id'],
                                                cc=request['target']['cc']))
            except (FactoryError, KeyError, OSError, ValueError):
                continue
        return sanitize(dict(options=options, jobs=list(statuses.values())))

    def swarm_manufacture(self, root, discovery_id, lane, factory_run_id, request_id):
        from jiuwenswarm.factory import capsule_swarm, cc_factory
        from jiuwenswarm.factory.store import Store

        source = self._swarm_source(root, discovery_id, lane)
        item, path = self._live(factory_run_id)
        task_id = item['task_id']
        with Store(path) as store:
            links = capsule_swarm.manufacturing_links(root, discovery_id, lane)
            existing = next((row for row in links if row['factory_run_id'] == factory_run_id
                             and row['request_id'] == request_id and row['task_id'] == task_id), None)
            if existing:
                current = self._swarm_manufacture_status(store, existing)
                if current['status'] != 'launch_unconfirmed':
                    return sanitize(current)
            eligible = next((match for match in capsule_swarm.manufacturing_requests(store, task_id, source)
                             if match[0]['obs_id'] == request_id), None)
            if eligible is None:
                raise HTTPException(409, 'The open scheduler request does not enroll this discovery source and fixture intake')
            request, entry = eligible
            link = capsule_swarm.link_manufacture(root, discovery_id, lane, dict(
                factory_run_id=factory_run_id, request_id=request_id, task_id=task_id,
                node_id=request['node_id'], cc=request['target']['cc'], linked_at=time.time()))
            current = self._swarm_manufacture_status(store, link)
            if current['status'] != 'launch_unconfirmed':
                return sanitize(current)
            claim = capsule_swarm.claim_manufacture_dispatch(root, factory_run_id, request_id)
            if claim:
                try:
                    # Reconciliation can start, pause or resolve the request while Studio makes its claim.
                    if self._swarm_manufacture_status(store, link)['status'] == 'launch_unconfirmed':
                        cc_factory.launch_request(store, task_id, request_id, entry)
                except Exception:
                    capsule_swarm.release_manufacture_dispatch(root, factory_run_id, request_id, claim)
                    raise
            linked = capsule_swarm.manufacturing_links(root, discovery_id, lane)
            refreshed = next(row for row in linked if row['factory_run_id'] == factory_run_id
                             and row['request_id'] == request_id)
            return sanitize(self._swarm_manufacture_status(store, refreshed))

    def operator(self, run_id, op, node_id, reason):
        """Hold, release or reopen one plan node through the controller, which also notes it for the agent."""
        if op not in OPERATOR_OPS:
            raise HTTPException(404, 'Unknown operator action')
        if not SAFE_ID.fullmatch(node_id):
            raise HTTPException(400, 'Invalid plan node')
        item, path = self._live(run_id)
        graph = operator_controller(path).operator(item['task_id'], op, node_id, reason)
        return sanitize(dict(run_id=run_id, task_id=item['task_id'], op=op, node_id=node_id, graph_rev=graph.get('rev'),
                             held=[n['node_id'] for n in graph.get('nodes', []) if n.get('hold')]))

    @staticmethod
    def _externally_owned(data):
        """A task that names an execution owner (constraints.execution_owner) is not started by this gateway."""
        return bool((data['tasks'][0].get('constraints') or {}).get('execution_owner'))

    @classmethod
    def _resume_mode(cls, item, data, running):
        if current_in(data):
            return 'clear_pause'
        if cls._externally_owned(data):
            return None  # Its owner (for example a step launcher) starts the controller, not the gateway.
        outcome = data['_meta']['controller_state'].get('outcome')
        return 'start_controller' if not running and outcome in LEGACY_RESUMABLE else None

    def resume(self, run_id, reason=None):
        item, path = self._live(run_id)
        data = self.load(item, path, include_transcript=False)
        running = self._running(path)
        mode = self._resume_mode(item, data, running)
        if reason is None:
            if self._externally_owned(data):
                raise HTTPException(400, 'Confirm the action and supply a nonempty reason of at most 500 characters')
            # Keep the original no-body endpoint behavior for legacy callers.
            outcome = data['_meta']['controller_state'].get('outcome')
            mode = 'start_controller' if not running and outcome in LEGACY_RESUMABLE else None
        if mode == 'clear_pause':
            return self.run_operator(run_id, 'resume', reason)
        if mode != 'start_controller':
            raise HTTPException(409, 'There is no stopped controller or operator pause to resume')
        return self.resume_controller(run_id, item, path, data, reason)

    def resume_controller(self, run_id, item, path, data, reason):
        tid = item['task_id']
        command = [sys.executable, '-m', 'jiuwenswarm.factory.cli', '--home', str(path), 'resume']
        if reason is None:
            command.append(tid)
        command.append('--plain')
        for effect in data['tasks'][0].get('allowed_effects') or []:
            command.extend(('--grant', effect))
        if reason:
            command.extend(('--', tid, reason))
        if os.environ.get('FACTORY_LAUNCH_SYSTEMD') == '1':
            command = ['systemd-run', '--user', '--scope', f'--unit=factory-{tid}-resume-{uuid.uuid4().hex[:6]}', *command]
        with _inside(path, 'launch.log').open('ab') as log:
            process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                       start_new_session=True, close_fds=True)
        metadata = dict(id=run_id, task_id=tid, pid=process.pid,
                        resumed_from=data['_meta']['controller_state'].get('outcome'))
        _inside(path, 'resume.json').write_text(json.dumps(dict(metadata, command=command, started=time.time())) + '\n')
        return metadata

    def run_operator(self, run_id, action, reason, dry_run=False):
        item, path = self._live(run_id)
        tid = item['task_id']
        data = self.load(item, path, include_transcript=False)
        if action == 'resume' and not current_in(data):
            raise HTTPException(409, 'The operator pause has already been cleared or was never set')
        if action == 'revise' and not dry_run and self._running(path):
            raise HTTPException(409, 'Wait for the controller to stop before applying a revision')
        if action in {'pause', 'resume'}:
            _inside(path, 'PAUSE.md')
        with tempfile.TemporaryDirectory(prefix='factory-revise-') as scratch:
            home = path
            flags = ['--no-run'] if action == 'resume' else ['--json'] if action == 'revise' else []
            if dry_run:
                home = Path(scratch)
                self.copy_store(path, home)
                flags.append('--dry-run')
            command = [sys.executable, '-m', 'jiuwenswarm.factory.cli', '--home', str(home), action, *flags, '--', tid, reason]
            try:
                result = subprocess.run(command, capture_output=True, text=True, timeout=30, check=False)
            except subprocess.TimeoutExpired:
                raise HTTPException(504, 'Factory operator command timed out') from None
        if result.returncode:
            raise ValueError((result.stderr or result.stdout).strip()[-600:] or 'Factory operator command failed')
        try:
            record = json.loads(result.stdout)
        except ValueError:
            raise HTTPException(409, sanitize(result.stdout.strip()[:200] or 'No operator record returned')) from None
        return sanitize(dict(run_id=run_id, task_id=tid, action=action, **{k: v for k, v in record.items() if k not in {'task_id', 'action'}}))

    def _session(self, item, path, data):
        state = data['_meta']['controller_state']
        # The native lock is scoped to the home. It identifies a task only
        # when the home has a single task; stale state may survive a crash.
        running = (state.get('tick') is not None and not state.get('outcome')
                   and not state.get('finished') and controller_is_locked(_inside(path, 'controller.lock'))
                   and len(monitor.tasks(path)) == 1)
        transcript = _inside(path, f"sessions/{item['task_id']}.jsonl")
        return session_snapshot(data, transcript, running, time.time())

    def session(self, run_id):
        item, path = self.resolve(run_id)
        if item['kind'] != 'live' or item.get('live_demo'):
            raise HTTPException(404, 'This run has no public controller session')
        return sanitize(self._session(item, path, self.load(item, path, include_transcript=False)))

    @staticmethod
    def events(data, *, trails=None):
        # Story is a projection: later decisions can revise earlier summaries.
        # The cursor counts this snapshot; polling replaces the projection.
        return [dict(event, cursor=i + 1) for i, event in enumerate(story.build_events(data, trails=trails))]

    def event_page(self, run_id, since):
        item, path = self.resolve(run_id)
        data = self.load(item, path)
        replay = curated_replay(path) if item['kind'] == 'bundle' else None
        trails = corrections.project(data)
        plan = taskgraph.from_records(data)
        if item['kind'] == 'bundle' and not replay and data['tasks'][0].get('contract_id'):
            if plan['nodes'] and all(n['state'] in {'done', 'cancelled', 'superseded'} for n in plan['nodes']):
                replay = factory_nodes.native_replay(data, plan, self.files(item, path, data), item['source_name'], trails=trails)
        planner = self.planner_plan(item, path, data, plan) if item.get('contract_demo') else None
        replay, events = self._planner_story(item, data, planner, replay, trails)
        return sanitize(dict(events=events, cursor=len(events), total=len(events),
                             reset=bool(since)))

    def headlines(self):
        """Return one verified final snapshot without hashing the whole run."""
        matches = [(item, path) for item, path in self.catalog()
                   if item['kind'] == 'live' and item['task_id'] == 'spark-direct-benchmarks-20261120']
        if not matches:
            return None
        if len(matches) != 1:
            raise ValueError('Multiple live headline publication homes')
        item, path = matches[0]
        data = self.load(item, path)
        publications = sorted(
            (row for row in data['observations'] if row['kind'] == 'report_publication'),
            key=lambda row: row['created'], reverse=True,
        )
        artifacts = {row['artifact_id']: row for row in data['artifacts']}
        for publication in publications:
            linked = publication['source_artifacts'] or []
            for artifact_id in linked:
                match = HEADLINE_ID.fullmatch(artifact_id)
                if not match:
                    continue
                artifact = artifacts.get(artifact_id, {})
                sha256 = match[1]
                relative = artifact.get('location', '')
                if (artifact.get('sha256') != sha256 or
                        not relative.startswith('artifacts/')):
                    raise ValueError('Headline publication has an invalid artifact binding')
                target = _inside(path, relative)
                with target.open('rb') as stream:
                    raw = stream.read(256 * 1024 + 1)
                if len(raw) > 256 * 1024 or _hash(raw) != sha256:
                    raise ValueError('Headline artifact failed integrity verification')
                payload = json.loads(raw)
                if not isinstance(payload, dict) or payload.get('schema') != 'spark-final-headlines/1':
                    raise ValueError('Unsupported headline schema')
                return sanitize(dict(
                    run_id=item['id'], artifact_id=artifact_id, sha256=sha256, payload=payload,
                    source_artifacts=[source for source in linked if source in artifacts],
                ))
        return None

    def file(self, run_id, relative):
        item, path = self.resolve(run_id)
        data = self.load(item, path)
        if relative.startswith('contract-versions/') and item.get('live_demo'):
            _, versions = self.live_contract_versions(item, data, home=path)
            if relative in versions:
                return sanitize(versions[relative])
        if relative == factory_planner.ARTIFACT_PATH:
            plan = self.planner_plan(item, path, data, taskgraph.from_records(data))
            if plan:
                return sanitize(plan['_file'])
        rows = {row['path']: row for row in self.files(item, path, data)}
        if relative not in rows and item.get('live_demo'):
            state = self._state(item, path, data, taskgraph.from_records(data))['run_state']
            if state['state'] in TERMINAL_DEMO_STATES and (archive := self.demo_report(item)):
                archive_path, _, archived_files = archive
                if relative in archived_files:
                    path, rows = archive_path, archived_files
        if relative not in rows:
            raise HTTPException(404, 'File is not part of this run')
        target = _inside(path, relative)
        if not target.is_file():
            raise HTTPException(404, 'Evidence file is missing')
        with target.open('rb') as stream:
            content = stream.read(MAX_FILE)
        clean = _file_text(content)
        return sanitize(dict(rows[relative], content=clean, truncated=target.stat().st_size > MAX_FILE))

    def launch(self, template_id):
        from . import production_studio
        if production_studio.settings() is not None:
            raise HTTPException(409, 'Submit the campaign through the production planner with a TaskInput')
        if not self.launch_root or not self.launch_home_root:
            raise HTTPException(403, 'Factory launch is not configured by the operator')
        if template_id not in {t['id'] for t in self.templates()}:
            raise HTTPException(400, 'Select an operator-prepared task template')
        task = _json(_inside(self.launch_root, template_id + '.json'))
        native_walkthrough = template_id == RECORDER_WALKTHROUGH
        if native_walkthrough:
            from scripts.spark.recorder_live_demo import TEMPLATE, valid_template as valid_recorder_walkthrough
            assert TEMPLATE == RECORDER_WALKTHROUGH
        if native_walkthrough and not valid_recorder_walkthrough(task):
            raise HTTPException(422, 'Recorder walkthrough template does not match the reviewed read-only task')
        tid = 'web-' + time.strftime('%Y%m%dT%H%M%SZ', time.gmtime()) + '-' + uuid.uuid4().hex[:8]
        task['task_id'] = tid
        home = self.launch_home_root / tid
        home.mkdir(parents=True, exist_ok=False)
        task_file = home / 'task.json'
        task_file.write_text(json.dumps(task, indent=2) + '\n')
        cli = [sys.executable, '-m', 'jiuwenswarm.factory.cli', '--home', str(home)]
        init = subprocess.run([*cli, 'init', str(task_file)], capture_output=True, timeout=30, check=False)
        if init.returncode:
            (home / 'launch.log').write_bytes(scrub_bytes(init.stdout + init.stderr))
            raise HTTPException(422, 'Task initialization failed; preserved launch.log in the new home')
        if template_id == 'star-capsule-inspection':
            # One operator-reviewed CPU inspection template; never arbitrary
            # provisioning, source paths or credential files from HTTP input.
            from scripts.spark.prepare_inspection_home import prepare_inspection_home
            try:
                prepared = prepare_inspection_home(home, task)
                (home / 'preparation.json').write_text(json.dumps(prepared) + '\n')
            except (OSError, ValueError):
                (home / 'launch.log').write_text('Inspection preparation failed; operator login/template review required. No agent started.\n')
                raise HTTPException(422, 'Inspection preparation failed; operator login/template review required') from None
        if native_walkthrough:
            command = [sys.executable, '-m', 'scripts.spark.recorder_live_demo', str(home), tid]
        else:
            command = [*cli, 'run', tid, '--plain']
            for effect in task.get('allowed_effects', []):
                command.extend(('--grant', effect))
        if os.environ.get('FACTORY_LAUNCH_SYSTEMD') == '1':
            command = ['systemd-run', '--user', '--scope', '--unit=factory-' + tid, *command]
        with (home / 'launch.log').open('ab') as log:
            process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                       start_new_session=True, close_fds=True)
        metadata = dict(id=self.run_id(home.resolve(), tid), task_id=tid, pid=process.pid)
        (home / 'launch.json').write_text(json.dumps(dict(metadata, command=command)) + '\n')
        return metadata


def operator_controller(home):
    """The home's controller: imported lazily (Linux-only locking), replaceable in tests."""
    from jiuwenswarm.factory.controller import Controller
    return Controller(home)


def same_origin(request):
    origin = request.headers.get('origin')
    # Browser mutations require an exact same-origin host. CLI callers can
    # omit Origin; this is a trusted-operator service bound behind localhost.
    if origin and urlsplit(origin).netloc != request.headers.get('host'):
        raise HTTPException(403, 'Factory controls require a same-origin request')


async def json_body(request, limit=4096):
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > limit:
            raise HTTPException(413, 'Request exceeds limit')
    if not body:
        return None
    try:
        return json.loads(body)
    except ValueError:
        raise HTTPException(400, 'Expected a JSON request') from None


def attach_factory_routes(app: FastAPI, channel=None, *, service=None):
    from . import production_studio
    production_studio.attach(app)
    service = service or FactoryHttpService()

    async def call(method, *args):
        try:
            return await run_in_threadpool(method, *args)
        except HTTPException:
            raise
        except (OSError, ValueError, KeyError, FactoryError) as exc:
            raise HTTPException(422, sanitize(str(exc))[:200]) from None

    from jiuwenswarm.factory import capsule_swarm

    def swarm_root():
        value = os.environ.get('FACTORY_CAPSULE_SWARM_ROOT')
        return Path(value).expanduser() if value else None

    @app.get(PREFIX + '/capsule-swarm')
    async def swarm_runs():
        return {'runs': await call(capsule_swarm.runs, swarm_root())}

    @app.get(PREFIX + '/capsule-swarm/evidence/{digest}')
    async def swarm_evidence(digest: str):
        from starlette.responses import Response
        from urllib.parse import quote
        entry = await call(capsule_swarm.evidence_content, swarm_root(), digest)
        if entry is None:
            raise HTTPException(404, 'Unknown experiment artifact')
        return Response(entry[0], media_type='application/octet-stream',
                        headers={'Content-Disposition': "attachment; filename*=UTF-8''" + quote(entry[1], safe='')})

    @app.post(PREFIX + '/capsule-swarm/{run_id}/retry', status_code=202)
    async def swarm_retry(run_id: str, request: Request):
        same_origin(request)
        try:
            return capsule_swarm.retry(swarm_root(), run_id)
        except KeyError:
            raise HTTPException(404, 'Unknown swarm') from None
        except RuntimeError as exc:
            raise HTTPException(503, str(exc)) from None

    @app.get(PREFIX + '/capsule-swarm/{run_id}/manufacture')
    async def swarm_manufactures(run_id: str, lane: str):
        return await call(service.swarm_manufactures, swarm_root(), run_id, lane)

    @app.get(PREFIX + '/capsule-swarm/{run_id}/build')
    async def discovery_build_status(run_id: str, lane: str):
        from jiuwenswarm.factory import discovery_build
        return {'job': await call(discovery_build.status, swarm_root(), run_id, lane)}

    @app.post(PREFIX + '/capsule-swarm/{run_id}/build', status_code=202)
    async def build_discovery_candidate(run_id: str, request: Request):
        from jiuwenswarm.factory import discovery_build
        same_origin(request)
        payload = await json_body(request)
        if (not isinstance(payload, dict) or set(payload) != {'lane'} or
                not isinstance(payload['lane'], str) or not 0 < len(payload['lane']) <= 200):
            raise HTTPException(400, 'Choose a reviewed discovery lane')
        return await call(discovery_build.start, swarm_root(), run_id, payload['lane'])

    @app.get(PREFIX + '/capsule-swarm/{run_id}/build/artifacts/{name}')
    async def discovery_build_artifact(run_id: str, lane: str, name: str):
        from starlette.responses import Response
        from jiuwenswarm.factory import discovery_build
        if name not in ('bundle.zip', 'records.json'):
            raise HTTPException(404, 'Unknown build artifact')
        try:
            data, media = await run_in_threadpool(discovery_build.artifact, swarm_root(), run_id, lane, name)
        except (KeyError, FileNotFoundError):
            raise HTTPException(404, 'Build artifact is unavailable') from None
        return Response(data, media_type=media, headers={'Content-Disposition': f'attachment; filename="{name}"'})

    @app.post(PREFIX + '/capsule-swarm/{run_id}/manufacture', status_code=202)
    async def swarm_manufacture(run_id: str, request: Request):
        same_origin(request)
        payload = await json_body(request)
        if (not isinstance(payload, dict) or set(payload) != {'lane', 'factory_run_id', 'request_id'}
                or not all(isinstance(value, str) and 0 < len(value) <= 200 for value in payload.values())):
            raise HTTPException(400, 'Choose a discovery lane and an enrolled CC Factory request')
        return await call(service.swarm_manufacture, swarm_root(), run_id, payload['lane'],
                          payload['factory_run_id'], payload['request_id'])

    @app.post(PREFIX + '/capsule-swarm', status_code=202)
    async def swarm_submit(request: Request):
        same_origin(request)
        payload = await json_body(request)
        if not isinstance(payload, dict) or set(payload) != {'repo'}:
            raise HTTPException(400, 'Expected a public repository URL in repo')
        try:
            return capsule_swarm.submit(swarm_root(), payload['repo'])
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        except RuntimeError as exc:
            raise HTTPException(503, str(exc)) from None

    @app.get(PREFIX + '/runs')
    async def runs():
        return await call(service.listing)

    @app.get(PREFIX + '/runs/{run_id}')
    async def detail(run_id: str):
        return await call(service.detail, run_id)

    @app.get(PREFIX + '/runs/{run_id}/state')
    async def state(run_id: str):
        return await call(service.state, run_id)

    @app.get(PREFIX + '/runs/{run_id}/nodes/{node_id}')
    async def node(run_id: str, node_id: str):
        return await call(service.node, run_id, node_id)

    @app.get(PREFIX + '/runs/{run_id}/nodes/{node_id}/diff')
    async def diff(run_id: str, node_id: str, output: str = Query(..., max_length=200)):
        return await call(service.node_diff, run_id, node_id, output)

    @app.get(PREFIX + '/runs/{run_id}/nodes/{node_id}/material')
    async def material(run_id: str, node_id: str, cc: str = Query(..., max_length=200), path: str = Query(..., max_length=1024)):
        return await call(service.node_material, run_id, node_id, cc, path)

    @app.get(PREFIX + '/runs/{run_id}/session')
    async def session(run_id: str):
        return await call(service.session, run_id)

    @app.get(PREFIX + '/runs/{run_id}/story')
    async def events(run_id: str, since: int = Query(0, ge=0)):
        return await call(service.event_page, run_id, since)

    @app.get(PREFIX + '/runs/{run_id}/file')
    async def file(run_id: str, path: str = Query(..., max_length=1024)):
        return await call(service.file, run_id, path)

    @app.get(PREFIX + '/capsules')
    async def capsules(usage: bool = True):
        return await call(service.capsules, usage)

    @app.get(PREFIX + '/capsules/{name}')
    async def capsule(name: str):
        return await call(service.capsule_detail, name)

    @app.get(PREFIX + '/capsules/{name}/file')
    async def capsule_file(name: str, path: str = Query(..., max_length=1024)):
        return await call(service.capsule_catalog.file, name, path)

    @app.get(PREFIX + '/capsules/kv_reuse_lab/fixture')
    async def prefix_fixture():
        return await call(service.capsule_catalog.fixture_evidence)

    @app.get(PREFIX + '/capsules/kv_reuse_lab/fixture/{key}')
    async def prefix_fixture_file(key: str):
        return await call(service.capsule_catalog.fixture_file, key)

    @app.get(PREFIX + '/measurements')
    async def measurements():
        return await call(service.measurements.listing)

    @app.get(PREFIX + '/engine-bench')
    async def engine_bench(request: Request):
        if request.query_params:
            raise HTTPException(400, 'The engine benchmark endpoint accepts no query parameters')
        try:
            data = await run_in_threadpool(read_engine_bench, service.engine_bench_root)
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            raise HTTPException(422, 'The engine benchmark dataset could not be read') from None
        return JSONResponse(data, headers={'Cache-Control': 'no-store'})

    async def bench_document(request: Request, document: str):
        if request.query_params:
            raise HTTPException(400, 'The engine benchmark endpoint accepts no query parameters')
        try:
            data = await run_in_threadpool(read_engine_bench_document, service.engine_bench_root, document)
        except (OSError, ValueError):
            raise HTTPException(422, 'The engine benchmark document could not be read') from None
        if data is None:
            raise HTTPException(404, 'The engine benchmark document is unavailable')
        return PlainTextResponse(data, headers={
            'Cache-Control': 'no-store',
            'X-Content-Type-Options': 'nosniff',
        })

    @app.get(PREFIX + '/engine-bench/readme')
    async def engine_bench_readme(request: Request):
        return await bench_document(request, 'readme')

    @app.get(PREFIX + '/engine-bench/method-history')
    async def engine_bench_method_history(request: Request):
        return await bench_document(request, 'method-history')

    @app.get(PREFIX + '/headlines')
    async def headlines():
        return await call(service.headlines)

    @app.get(PREFIX + '/measurements/evidence/{line}')
    async def measurement_evidence(line: int, kind: Literal['ledger', 'result']):
        return await call(service.measurements.evidence, line, kind)

    @app.post(PREFIX + '/launch', status_code=202)
    async def launch(request: Request):
        same_origin(request)
        payload = await json_body(request)
        if not isinstance(payload, dict) or set(payload) != {'template_id'} or not isinstance(payload['template_id'], str):
            raise HTTPException(400, 'Expected template_id only')
        return await call(service.launch, payload['template_id'])

    @app.post(PREFIX + '/runs/{run_id}/nodes/{node_id}/{op}')
    async def operator(run_id: str, node_id: str, op: str, request: Request):
        same_origin(request)
        if op not in OPERATOR_OPS:
            raise HTTPException(404, 'Unknown operator action')
        payload = await json_body(request)
        if (not isinstance(payload, dict) or set(payload) != {'reason'} or not isinstance(payload['reason'], str)
                or not payload['reason'].strip() or len(payload['reason']) > 500):
            raise HTTPException(400, 'Expected {"reason": "..."} with a nonempty reason of at most 500 characters')
        return await call(service.operator, run_id, op, node_id, payload['reason'].strip())

    def confirmed(payload, *, revise=False):
        fields = {'reason', 'confirm', 'dry_run'} if revise else {'reason', 'confirm'}
        if (not isinstance(payload, dict) or set(payload) != fields or payload['confirm'] is not True
                or not isinstance(payload['reason'], str) or not payload['reason'].strip() or len(payload['reason']) > 500
                or (revise and not isinstance(payload['dry_run'], bool))):
            raise HTTPException(400, 'Confirm the action and supply a nonempty reason of at most 500 characters'
                                + (' and a dry_run boolean' if revise else ''))
        return payload['reason'].strip(), payload.get('dry_run', False)

    @app.post(PREFIX + '/runs/{run_id}/pause')
    async def pause(run_id: str, request: Request):
        same_origin(request)
        reason, _ = confirmed(await json_body(request))
        return await call(service.run_operator, run_id, 'pause', reason)

    @app.post(PREFIX + '/runs/{run_id}/resume')
    async def resume(run_id: str, request: Request):
        same_origin(request)
        payload = await json_body(request)
        reason = None if payload in (None, {}) else confirmed(payload)[0]
        result = await call(service.resume, run_id, reason)
        return JSONResponse(result, status_code=202) if 'pid' in result else result

    @app.post(PREFIX + '/runs/{run_id}/revise')
    async def revise(run_id: str, request: Request):
        same_origin(request)
        reason, dry_run = confirmed(await json_body(request), revise=True)
        return await call(service.run_operator, run_id, 'revise', reason, dry_run)
