"""Evidence-driven factory host. Only the agent chooses the next action.

The injectable stream callable and clock are for offline unit tests, not a
simulation mode exposed to operators. Host progress is separate from evidence.
"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
import json
import math
import os
from pathlib import Path
import re
import sys
import subprocess
import time
from typing import Literal
import uuid

from .run_pause import unworked_turns
from .jobs import Jobs
from .store import ScopeDenied, Store, TASK_INPUTS
from .transport import TRANSIENT_TRANSPORT

# Controller-owned optional inputs use Store's existing additive schema boundary.
TASK_INPUTS.update(resources="JSON NOT NULL DEFAULT '{}'", capability_cc="TEXT NOT NULL DEFAULT ''")

try:
    from .taskgraph import seed_plan
except ImportError:
    seed_plan = None

ROOT = Path(__file__).resolve().parents[2]
ACTIVE = {'queued', 'running', 'cancel_requested'}
TERMINAL = {'reject', 'accept', 'report_inconclusive', 'stop_missing_prerequisite', 'delivered'}


@dataclass(frozen=True)
class LoopAction:
    kind: Literal['finish', 'sleep', 'continue_tick', 'run_direct', 'dispatch_node', 'dispatch_task_turn']
    outcome: str | None = None
    seconds: float = 0
    untick: bool = False
    reconcile_jobs: bool = False
    node: dict | None = None
    work_item: dict | None = None
    wall_clock_s: float = 0


EVOLVE_ACTIONS = {'investigate', 'tune', 'integrate', 'build', 'measure', 'keep_component', 'keep_dormant', 'revert_component'}
COMPONENT_ACTIONS = {'keep_component', 'keep_dormant', 'revert_component'}


def validate_action(action, *, sealed_component=False):
    if not isinstance(action, dict) or not isinstance(action.get('type'), str):
        raise ValueError('Decision action requires type')
    kind = action['type']
    if kind not in EVOLVE_ACTIONS | TERMINAL:
        raise ValueError('Unsupported evolve action type')
    if kind in COMPONENT_ACTIONS:
        from .components import load, dependents
        if not sealed_component:
            load(action.get('component'))
        elif not isinstance(action.get('component'),str) or not action['component'].strip():
            raise ValueError('Sealed component identifier required')
        if kind == 'keep_dormant':
            # A rejected component may keep its default-off source only as a prerequisite
            # of components still to be measured; its switch stays off in every arm.
            needed = set(action.get('needed_by') or [])
            if (not needed or not needed <= dependents(action['component'])
                    or not isinstance(action.get('reason'), str) or not action['reason'].strip()):
                raise ValueError('keep_dormant requires reason and needed_by naming dependent components')
        if kind == 'keep_component':
            ratio = action.get('ratio')
            if (not isinstance(action.get('image'), (str, dict)) or not action['image']
                    or type(ratio) not in (int, float) or not math.isfinite(ratio) or ratio <= 0):
                raise ValueError('keep_component requires image and finite ratio > 0')
        elif not isinstance(action.get('reason'), str) or not action['reason'].strip():
            raise ValueError('revert_component requires reason')


def validate_keep_evidence(store, task_id, record):
    action = record['action']
    if store.get_task(task_id).get('constraints',{}).get('factory_loop',{}).get('comparison_templates'):
        from .construction_comparison import validate_acceptance
        accepted = validate_acceptance(store,task_id,record.get('evidence_ids',[]))
        image = action.get('image')
        image = image.get('id') if isinstance(image,dict) else image
        from jiuwenswarm.ccv2.ccv2 import Host
        host = Host(getattr(store,'_store',store).home/'ccstore')
        component = accepted['lineage']['component']
        _,bundle = host.release(component['release'])
        material = host.material(component['release'],component['material'])
        identifier = json.loads((bundle/material['path']).read_text()).get('id')
        if identifier != action['component']:
            raise ValueError('Keep component differs from evaluated source release')
        if action.get('ratio') != accepted['ratio']:
            raise ValueError('Keep ratio differs from independently evaluated result')
        if image != accepted['lineage']['image_id']:
            raise ValueError('Keep image differs from independently evaluated candidate')
        return
    for ref in record.get('evidence_ids', []):
        evidence = store.read(task_id, ref)
        if (evidence.get('kind') == 'ab_result'
                and evidence.get('values', {}).get('component', '').removeprefix('factory.components.')
                    == action['component'].removeprefix('factory.components.')
                and evidence['values'].get('acceptance', {}).get('verdict') == 'accept'):
            return
        if (evidence.get('inputs', {}).get('ab_result', {}).get('component', '').removeprefix('factory.components.')
                == action['component'].removeprefix('factory.components.')
                and evidence.get('inputs', {}).get('acceptance', {}).get('verdict') == 'accept'):
            return
    raise ValueError('keep_component requires a cited ab_result with acceptance.verdict == accept')


def read_tasks(task):
    constraints = task.get('constraints')
    reads = constraints.get('read_tasks', []) if isinstance(constraints, dict) else []
    if not isinstance(reads, list) or not all(isinstance(t, str) and t for t in reads):
        raise ValueError('constraints.read_tasks must be a list of task ids')
    return reads
from .redact import sanitize as scrub
from .config import DOCKER_PREFIX, expand_sources


def factory_home():
    return Path(os.environ.get('FACTORY_HOME', '~/.jiuwenswarm-factory')).expanduser().resolve()


def configure_agent(task, grants=(), home=None, node_id=None, cwd=None):
    """Write the actor's task- or node-bound CC tool configuration."""
    home = Path(home or factory_home()).resolve()
    workspace = home / 'agent-workspace'
    if node_id is not None and cwd is not None:
        workspace = Path(cwd).resolve()
        if not workspace.is_dir():
            raise ScopeDenied(f'Assigned node workspace must be an existing directory: {workspace}')
    for directory in (home, workspace, home / 'sessions', home / 'ccstore'):
        directory.mkdir(parents=True, exist_ok=True)
    effective = sorted(set(task.get('allowed_effects', [])) & set(grants))
    args = ['-m', 'jiuwenswarm.factory.node_worker', 'mcp', '--ccs', str(ROOT / 'jiuwenswarm/factory/ccs'),
            '--store', str(home / 'ccstore'), '--workspace', str(workspace)]
    for grant in effective:
        args += ['--grant', grant]
    env = {'FACTORY_HOME': str(home), 'FACTORY_TASK_ID': task['task_id'],
           'FACTORY_WORKSPACE': str(workspace), 'FACTORY_AGENT_ROLE': 'actor', 'DOCKER_CMD_PREFIX': DOCKER_PREFIX,
           'PYTHONPATH': os.pathsep.join(dict.fromkeys([str(ROOT), *filter(None, os.environ.get('PYTHONPATH', '').split(os.pathsep))])),
           # Bind native {python} to the controller's admitted environment.
           'CCV2_PYTHON': sys.executable, 'FACTORY_PYTHON': sys.executable,
           'PATH': os.pathsep.join(('/usr/local/cuda/bin', os.environ.get('PATH', '')))}
    # FACTORY_LAB_STATE picks the jobq queue (config.LAB_STATE): without it a job the agent submits lands in the
    # default queue, which the operator's worker does not read.
    for key in ('FACTORY_BRIDGE_DIR', 'FACTORY_HOST_PYTHON', 'FACTORY_JOBQ_BIN', 'JOBQ_DIR', 'FACTORY_LAB_STATE',
                'FACTORY_YIELD_ON_JOBS', 'FACTORY_BUILD_RECIPE', 'FACTORY_NATIVE_BUILDER_IMAGE',
                'FACTORY_CAPPED_REPLAY_REGISTRY', 'FACTORY_LAB_ROUTE', 'FACTORY_LAB_MAILBOX',
                'FACTORY_LAB_MANAGER_URL', 'FACTORY_MUSE_DEMO',
                'FACTORY_REVIEW_MODEL', 'FACTORY_REVIEW_TIMEOUT', 'FACTORY_REVIEW_MAX_DIFF',
                'FACTORY_CHECKER_MEMORY_BYTES', 'FACTORY_VERIFY_TIMEOUT',
                'FACTORY_FAST_INSPECT_ENGINE', 'FACTORY_PARALLEL_TOOL_CALLS'):
        if key in os.environ:
            env[key] = os.environ[key]
    if 'FACTORY_BRIDGE_DIR' not in env:
        for key in ('FACTORY_LLAMA_CROSS_ROOT', 'FACTORY_SHARED_CMAKE_CACHE_DIR'):
            if key in os.environ:
                env[key] = os.environ[key]
    # The user's runtime dir and session bus, so systemd-run --user (the memory cap of capped runs and of capsule
    # verifiers that load tiny models) works from the agent's tools and the node checks they start.
    from .capped_run import user_bus_env
    for key in ('XDG_RUNTIME_DIR', 'DBUS_SESSION_BUS_ADDRESS'):
        if os.environ.get(key):
            env[key] = os.environ[key]
    env.update({k: v for k, v in user_bus_env(env).items() if k not in env})
    # Cross-task reads only when the operator lists prior tasks in constraints.read_tasks.
    reads = read_tasks(task)
    if reads:
        env['FACTORY_READ_TASKS'] = ','.join(reads)
    mcp = home / 'agent-mcp.toml'
    if node_id is not None:
        env['FACTORY_NODE_ID'] = node_id
        mcp = home / 'agent-mcp-nodes' / f'{task["task_id"]}-{node_id}.toml'
        mcp.parent.mkdir(parents=True, exist_ok=True)
    # Trusted CC tool processes inherit the reviewer configuration without serializing credentials.
    inherited = ['FACTORY_TURN', 'HOME', 'DOCKER_HOST', 'DOCKER_CONTEXT', 'TMP', 'TEMP',
                 'FACTORY_REVIEW_CMD', 'FACTORY_REVIEW_OPENAI_BASE_URL', 'FACTORY_REVIEW_API_KEY',
                 'FACTORY_REVIEW_API_KEY_FILE', 'FACTORY_LAB_TOKEN_FILE']
    quote = json.dumps
    mcp.write_text('[mcp_servers.cc]\n' + f'command = {quote(sys.executable)}\n'
                   + 'args = ' + json.dumps(args) + '\n'
                   + 'env_vars = ' + json.dumps(inherited) + '\n'
                   + 'startup_timeout_sec = 60\ntool_timeout_sec = 300\n'
                   + '[mcp_servers.cc.env]\n'
                   + ''.join(f'{k} = {quote(v)}\n' for k, v in env.items()), encoding='utf-8')
    return mcp


STALL_TURNS = 3
# Agent turn errors after which the session cannot continue: the controller starts a new session at once.
SESSION_ERRORS = {'NEW_SESSION_REQUIRED', 'RUNTIME_TIMEOUT', 'TURN_FAILED'}
SCHEDULER_TRIES = 3  # scheduler agent proposals per node before the run pauses on it
SCHEDULER_MIN_TURN_S = 60  # remaining wall-clock seconds below which no scheduler turn starts


def _call_runner(runner, *args, **extra):
    """Call a scheduler runner with the keyword arguments it accepts (offline fakes may take fewer)."""
    import inspect
    try:
        params = inspect.signature(runner).parameters
    except (TypeError, ValueError):
        params = {}
    if not any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        extra = {k: v for k, v in extra.items() if k in params}
    return runner(*args, **extra)
ENGINE_CONTRACTS = {'qwen36-bare-greedy-v1', 'qwen36-quick-v1'}

class Controller:
    def __init__(self, home=None, *, store=None, jobs=None, grants=(), facade=None,
                 sleep=asyncio.sleep, clock=time.time, scheduler=None, manager=None):
        self.home = Path(home or (store.home if store else factory_home())).resolve()
        self.store = store or Store(self.home)
        self.last_turn_error = None
        if store is not None:
            # An injected Store may have been opened before importing Controller.
            columns = {row['name'] for row in store._db.execute('PRAGMA table_info(tasks)')}
            with store._transaction(inject=False):
                for name in ('resources', 'capability_cc'):
                    if name not in columns:
                        store._db.execute(f'ALTER TABLE tasks ADD COLUMN {name} {TASK_INPUTS[name]}')
                        if name == 'resources':
                            store._json_columns['tasks'].add(name)
        self.jobs = jobs or Jobs(self.store)
        self.grants = list(grants)
        self.facade = facade
        self.scheduler = scheduler  # injectable for offline tests; default: the scheduler agent subprocess
        # The run manager (run_manager.py): called once per durable halt, reject and step checkpoint with the
        # checkpoint's brief; returns proposed actions (fix notes and questions). None: no manager turns.
        self.manager = manager
        self.sleep, self.clock = sleep, clock
        (self.home / 'sessions').mkdir(parents=True, exist_ok=True)

    def init_task(self, task_file):
        # External checkouts, caches and models are written as ${FACTORY_...}; see config.py.
        task = expand_sources(json.loads(Path(task_file).read_text(encoding='utf-8')))
        required = {'objective', 'constraints', 'allowed_effects', 'target', 'budget',
                    'contract_id', 'initial_run_config', 'component_cc', 'source'}
        if not isinstance(task, dict) or required - task.keys() or task.keys() - required - {'operator_labels', 'task_id', 'resources', 'capability_cc', 'plan'}:
            raise ValueError('Invalid task fields')
        # A planner's output (factory.plan/1), inline or as a file next to the task file; see planner.py.
        plan = task.pop('plan', None)
        if isinstance(plan, str):
            plan = json.loads((Path(task_file).parent / plan).read_text(encoding='utf-8'))
        if not isinstance(task['objective'], str) or not task['objective'].strip():
            raise ValueError('objective must be nonempty text')
        for key in ('contract_id', 'component_cc'):
            if not isinstance(task[key], str) or not task[key].strip():
                raise ValueError(f'{key} must be nonempty text')
        if not isinstance(task['constraints'], (dict, list)) or not isinstance(task['target'], (str, dict)):
            raise ValueError('constraints must be object/list and target must be text/object')
        from .targets import profile
        profile(task['target'])
        if not isinstance(task['allowed_effects'], list) or not all(isinstance(g, str) for g in task['allowed_effects']):
            raise ValueError('allowed_effects must be a list of grants')
        for key in ('budget', 'source', 'initial_run_config', 'operator_labels', 'resources'):
            if not isinstance(task.get(key, {}), dict):
                raise ValueError(f'{key} must be an object')
        for prior in read_tasks(task):
            self.store.get_task(prior)  # must exist; raises NotFound otherwise
        budget = task['budget']
        if (type(budget.get('max_turns')) is not int or budget['max_turns'] < 1
                or type(budget.get('wall_clock_s')) not in (int, float)
                or not math.isfinite(budget['wall_clock_s']) or budget['wall_clock_s'] <= 0):
            raise ValueError('budget requires positive max_turns and wall_clock_s')
        source = task['source']
        if not isinstance(source.get('subpath'), str) or not isinstance(source.get('pre_integration_commit'), str):
            raise ValueError('source requires a workspace subpath and pre_integration_commit')
        subpath = Path(source['subpath'])
        if (not source.get('subpath') or subpath.is_absolute() or '..' in subpath.parts
                or not source.get('pre_integration_commit')):
            raise ValueError('source requires a workspace subpath and pre_integration_commit')
        task.setdefault('task_id', 'factory-' + uuid.uuid4().hex)
        # Paths use task IDs; prohibit traversal even for operator-supplied IDs.
        self._state_path(task['task_id'])
        raw_cid = task.get('contract_id')
        if isinstance(raw_cid, str) and ('/' in raw_cid or '\\' in raw_cid or raw_cid.endswith('.json')) and not Path(raw_cid).is_absolute():
            sibling = (Path(task_file).parent / raw_cid).resolve()
            if sibling.is_file():
                home_resolved = self.home.resolve()
                if sibling.is_relative_to(home_resolved):
                    task['contract_id'] = sibling.relative_to(home_resolved).as_posix()
                else:
                    dest = self.home / 'contracts' / f"{task['task_id']}.json"
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(sibling.read_bytes())
                    task['contract_id'] = f"contracts/{task['task_id']}.json"
        from .contract import register_task_base
        register_task_base(task['task_id'], self.home, task.get('contract_id'))
        if plan is not None or seed_plan is not None:
            from .planner import plan_for_task
            plan_for_task(task, plan)  # refuse a bad plan before creating the task
        else:
            from .node_contract import for_task
            try:
                for_task(task)
            except FileNotFoundError:
                pass  # Other loaders report missing contracts when they are needed.
        if task['contract_id'] in ENGINE_CONTRACTS:
            self._init_evolve(source)
        elif isinstance(task.get('constraints'), dict) and task['constraints'].get('local_commits'):
            self._init_owned_source(source)
        task = self.store.create_task(task)
        if seed_plan is not None:
            seed_plan(self.store, task, plan)
        return task['task_id']

    def _init_owned_source(self, source):
        workspace = (self.home / 'agent-workspace').resolve()
        checkout = (workspace / source['subpath']).resolve()
        if not checkout.is_relative_to(workspace) or not checkout.is_dir():
            raise ValueError('Existing isolated source checkout required')
        result = subprocess.run(['git','-C',str(checkout),'rev-parse','HEAD'],capture_output=True,text=True,check=True)
        # The task may name the commit by a unique prefix: it is pinned as the full commit it resolves to here.
        pinned = subprocess.run(['git', '-C', str(checkout), 'rev-parse', '--verify', '--quiet',
                                 str(source['pre_integration_commit']) + '^{commit}'], capture_output=True, text=True)
        if (pinned.returncode or not re.fullmatch(r'[0-9a-f]{7,40}', str(source['pre_integration_commit']))
                or result.stdout.strip() != pinned.stdout.strip()):
            raise ValueError('Owned source revision differs from task')
        source['pre_integration_commit'] = pinned.stdout.strip()
        if subprocess.run(['git','-C',str(checkout),'status','--porcelain','--untracked-files=all'],capture_output=True,text=True,check=True).stdout:
            raise ValueError('Initial source must be clean')

    def _init_evolve(self, source):
        workspace = (self.home / 'agent-workspace').resolve()
        checkout = (workspace / source['subpath']).resolve()
        if not checkout.is_relative_to(workspace):
            raise ValueError('Owned checkout escapes workspace')
        if not isinstance(source.get('branch'), str) or not re.fullmatch(r'[a-z][a-z0-9_-]*', source['branch']) or source['pre_integration_commit'] != 'cf34d3113':
            raise ValueError('Engine capability task requires a valid source.branch at cf34d3113')
        def git(*args, check=True):
            return subprocess.run(['git', '-C', str(checkout), *args], check=check,
                                  capture_output=True, text=True)
        if not checkout.is_dir() or git('rev-parse', '--show-toplevel').stdout.strip() != str(checkout):
            raise ValueError('Evolution requires an existing owned git checkout')
        if git('show-ref', '--verify', '--quiet', 'refs/heads/' + source['branch'], check=False).returncode:
            # Create only the named ref: never switch/reset the current branch or worktree.
            git('branch', source['branch'], 'cf34d3113')

    def _state_path(self, task_id):
        if not isinstance(task_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]+', task_id):
            raise ValueError('task_id must contain only letters, digits, underscore or hyphen')
        return self.home / 'sessions' / (task_id + '.state.json')

    def has_session(self, task_id):
        return self._state_path(task_id).is_file()

    def _load(self, task_id):
        path = self._state_path(task_id)
        if path.exists():
            return json.loads(path.read_text())
        return dict(turns=0, started=None, outcome=None, seen_attempts={}, missing_decision=False)

    def _active(self, state):
        """Seconds this task has actually been running; host downtime between runs is not counted."""
        if 'active_s' not in state:  # state written before active-time accounting
            return max(0, self.clock() - state['started']) if state.get('started') is not None else 0
        return state['active_s'] + (self.clock() - state['tick'] if state.get('tick') is not None else 0)

    def _save(self, task_id, state):
        if state.get('tick') is not None:  # fold elapsed running time in, so a crash loses at most a few seconds
            now = self.clock()
            state['active_s'] = state.get('active_s', 0) + now - state['tick']
            state['tick'] = now
        path = self._state_path(task_id)
        temp = path.with_suffix('.tmp')
        with temp.open('w') as out:
            json.dump(state, out)
            out.flush()
            os.fsync(out.fileno())
        temp.replace(path)

    @contextmanager
    def _lock(self):
        # Reconciliation and the task-level tool profile share FACTORY_HOME.
        # Cancellation remains independently available.
        with (self.home / 'controller.lock').open('a') as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError('A controller is already running in FACTORY_HOME') from None
            yield

    def _snapshot(self, task_id):
        snapshot = self.store.dump(task_id)
        from .loop import owned_attempts
        snapshot['attempts'] = owned_attempts(self.store, task_id)
        return snapshot

    def _reconcile(self, task_id):
        for attempt in self._snapshot(task_id)['attempts']:
            if attempt['state'] in ACTIVE | {'unknown'}:
                if attempt['kind'] == 'lab':
                    from .manager import Manager
                    Manager(self.store, self.home / 'lab-spool').status(attempt['attempt_id'])
                else:
                    self.jobs.status(attempt['attempt_id'])

    def _remaining(self, task, state):
        charged = state['turns'] - len(unworked_turns(self.store, task['task_id']))
        remaining = {'turns': max(0, task['budget']['max_turns'] - charged),
                     'wall_clock_s': max(0, task['budget']['wall_clock_s'] - self._active(state))}
        owner_id = task.get('constraints', {}).get('campaign_budget_owner')
        if owner_id:
            owner = self.store.get_task(owner_id)
            turns = charged
            for row in self.store._db.execute('SELECT task_id,constraints FROM tasks'):
                if row['task_id'] == task['task_id']:
                    continue
                constraints = json.loads(row['constraints'])
                if row['task_id'] == owner_id or constraints.get('campaign_budget_owner') == owner_id:
                    path = self._state_path(row['task_id'])
                    if path.exists():
                        turns += json.loads(path.read_text()).get('turns', 0) - len(unworked_turns(self.store, row['task_id']))
            remaining['turns'] = min(remaining['turns'],max(0,owner['budget']['max_turns']-turns))
            remaining['wall_clock_s'] = min(remaining['wall_clock_s'],
                max(0,owner['budget']['wall_clock_s']-(self.clock()-owner['created'])))
        return remaining

    def _message(self, task, state):
        current = self.store.get_task(task['task_id'])
        attempts = self._snapshot(task['task_id'])['attempts']
        changed = [{'attempt_id': a['attempt_id'], 'state': a['state']} for a in attempts
                   if state['seen_attempts'].get(a['attempt_id']) != a['state']]
        state['seen_attempts'] = {a['attempt_id']: a['state'] for a in attempts}
        message = dict(task_id=task['task_id'], decision_rev=current['current_decision_rev'],
                       evidence_cursor=current['evidence_cursor'], changed_attempts=changed,
                       remaining_budget=self._remaining(task, state))
        from .operator_notes import pending
        notes = pending(self.home, task['task_id'], state)
        if notes or state.get('operator_notes'):
            message['operator_notes'] = state.pop('operator_notes', []) + [n['text'] for n in notes]
            state['pending_operator_note_ids'] = [n['note_id'] for n in notes]
        if state['missing_decision']:
            message['host_observation'] = 'Previous turn ended without publishing a new decision revision.'
        from .scheduler import brief, next_work
        work = next_work(self.store, task['task_id'])
        if work['graph_rev']:
            message['next_work'] = brief(dict(work, runnable=[]))
            message['scope'] = ('Task coordination. Capsule work for a planned node runs in its scheduler-bound actor '
                                'session. Use factory.evidence.plan_next to inspect node readiness and '
                                'factory.node_check.status with the node ID to inspect checks. '
                                'Treat capsule access errors in this session as session-scope information.')
        needs_context = state.pop('needs_context', False)
        if state['turns'] == 0 or needs_context or self.facade is None:
            if state['turns'] and needs_context:
                message['host_observation'] = ('Controller restarted (host reboot or crash): this is a NEW agent session with no memory. '
                    'Durable evidence and decisions in the store are authoritative; read them before acting. '
                    + message.get('host_observation', ''))
            # Only operator inputs and standing instructions; never producer prose.
            message['objective'] = task['objective']
            message['operator_labels'] = task.get('operator_labels', {})
            message['resources'] = task.get('resources', {})
            if read_tasks(task):
                message['readable_prior_tasks'] = read_tasks(task)  # ids only; query their evidence
            message['instructions'] = Path(__file__).with_name('AGENT.md').read_text()
        return json.dumps(message, ensure_ascii=False)

    def _terminal_ready(self, task_id):
        data = self._snapshot(task_id)
        latest = max(data['decisions'], key=lambda d: d['rev'], default={})
        if latest.get('action', {}).get('type') not in TERMINAL or not latest.get('evidence_ids'):
            return False
        if any(a['state'] in ACTIVE | {'unknown'} for a in data['attempts']):
            return False
        from . import scheduler_actions as actions
        if (actions.pending_decisions(self.store, task_id) or actions.failures(self.store, task_id, include_running=True)
                or actions.repair_turn_after(self.store, task_id, latest['decision_id'])):
            return False
        task = self.store.get_task(task_id)
        if latest['action']['type'] == 'delivered':
            return self._custody_complete(task)
        if latest['action']['type'] == 'accept':
            from .node_check import _staged_document, accepted_output, CheckError
            _, staged = _staged_document(task)
            if staged:
                from .taskgraph import plan_get
                release = next((n for n in plan_get(self.store, task_id)['nodes']
                                if n.get('node_contract') == staged['release_gate'] and n['state'] == 'done'), None)
                if release is None:
                    return False
                try:
                    outputs = [entry for entry in release['check']['outputs']
                               if entry['kind'] == 'release' and entry.get('required', True)]
                    if not all(accepted_output(self.store, task_id, release, output['name'])['obs_id']
                               in latest['evidence_ids'] for output in outputs):
                        return False
                except CheckError:
                    return False
        exists = self.store._db.execute("SELECT 1 FROM sqlite_master WHERE name='factory_loop_cycles'").fetchone()
        if exists and any(json.loads(row['record'])['state'] != 'collected' for row in self.store._db.execute(
                'SELECT record FROM factory_loop_cycles WHERE task_id=?', (task_id,))):
            return False
        self.store.validate_evidence(task_id, latest['evidence_ids'], read_tasks(task))
        return True

    async def _bounded_turn(self, task_id, query, turn, session_id, timeout):
        return await self._await_turn(task_id, self._turn(task_id, query, turn, session_id), timeout)

    async def _await_turn(self, task_id, worker, timeout):
        """A persisted terminal decision can end a streaming transport promptly."""
        initial_rev = self.store.get_task(task_id)['current_decision_rev']
        running = asyncio.create_task(worker)
        deadline = asyncio.get_running_loop().time() + timeout
        try:
            while True:
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    raise asyncio.TimeoutError()
                done, _ = await asyncio.wait({running}, timeout=min(.2, remaining))
                if done:
                    return await running
                if self.store.get_task(task_id)['current_decision_rev'] > initial_rev and self._terminal_ready(task_id):
                    return
        finally:
            if not running.done():
                running.cancel()
                try:
                    await running
                except asyncio.CancelledError:
                    pass

    async def _turn(self, task_id, query, turn, session_id=None, *, node_id=None, mcp_path=None):
        from jiuwenswarm.common.schema.agent import AgentRequest
        from jiuwenswarm.common.schema.message import ReqMethod
        params = {'query': query, 'mode': 'agent.work.normal', 'factory_turn': turn}
        if model := os.environ.get('FACTORY_ACTOR_MODEL'):
            params['model_name'] = model
        request = AgentRequest(request_id=f'{task_id}-{turn}-{uuid.uuid4().hex}', channel_id='web',
            session_id=session_id or task_id, req_method=ReqMethod.CHAT_SEND, params=params)
        if self.facade is None:
            from .agent_runtime import runtime_stream
            if mcp_path is None:
                task = self.store.get_task(task_id)
                mcp_path = configure_agent(task, self.grants, self.home, node_id=node_id)
            stream = runtime_stream(request, mcp_path, role='actor')
        else:
            stream = self.facade(request)
        log = self.home / 'sessions' / f'{task_id}.jsonl'
        from .telemetry import emit as telemetry_emit
        started = self.clock()
        calls, tokens, pending_tools = {}, None, {}
        outcome, turn_error = 'error', None
        produced_work, error_detail = False, ''
        from .parallel import node_signature

        def evidence_signature():
            if node_id is not None:
                return node_signature(self.store, task_id, node_id)
            return self.store.get_task(task_id)['evidence_cursor']

        initial_signature = evidence_signature()
        try:
            with log.open('a', encoding='utf-8') as out:
                def emit(payload):
                    out.write(json.dumps(scrub({'t': self.clock(), **payload}), ensure_ascii=False, default=str) + '\n')
                    out.flush()
                emit({'event': 'turn.start', 'turn': turn, 'session_id': session_id or task_id, 'query': query})
                async for chunk in stream:
                    payload = getattr(chunk, 'payload', chunk)
                    payload = payload if isinstance(payload, dict) else {'raw': str(payload)}
                    emit(payload)
                    kind = payload.get('event_type', payload.get('event'))
                    if kind and kind not in {'chat.error', 'error'}:
                        produced_work = True
                    if kind == 'chat.tool_call':
                        tool = payload.get('tool_call', {})
                        name = tool.get('name', 'unknown')
                        calls[name] = calls.get(name, 0) + 1
                        pending_tools[tool.get('tool_call_id')] = tool.get('arguments', {})
                    if kind == 'chat.tool_result' and payload.get('tool_name', '').split('.')[-1] in {'cc_material', 'cc_list'}:
                        result = payload.get('result')
                        def unpack(value):
                            if isinstance(value, str):
                                try:
                                    return unpack(json.loads(value))
                                except ValueError:
                                    return None
                            if isinstance(value, dict):
                                if any(k in value for k in ('cc', 'ccs', 'material')):
                                    return value
                                for child in value.values():
                                    found = unpack(child)
                                    if found is not None:
                                        return found
                            if isinstance(value, list):
                                for child in value:
                                    found = unpack(child)
                                    if found is not None:
                                        return found
                            return None
                        material = unpack(result) or {}
                        args = pending_tools.get(payload.get('tool_call_id'), {})
                        if isinstance(args, str):
                            try:
                                args = json.loads(args)
                            except ValueError:
                                args = {}
                        args = args if isinstance(args, dict) else {}
                        telemetry_emit(self.home, 'cc.material', task_id, turn=turn,
                            tool_name=payload['tool_name'], capsule=material.get('cc', args.get('cc')),
                            material=material.get('material', args.get('material')),
                            path=material.get('path'), bytes=len(material['text'].encode()) if isinstance(material.get('text'), str) else None,
                            truncated=material.get('truncated'),
                            observed=bool(material), bytes_scope='returned UTF-8 text; null for listings')
                    def usage(value):
                        if isinstance(value, dict):
                            if isinstance(value.get('usage'), dict):
                                return value['usage']
                            for child in value.values():
                                found = usage(child)
                                if found is not None:
                                    return found
                        return None
                    observed = usage(payload)
                    if observed is not None:
                        tokens = {key: observed.get(key) for key in ('input_tokens', 'output_tokens')}
                        tokens.update({key: observed[key] for key in ('input_tokens_details', 'output_tokens_details', 'cached_input_tokens') if key in observed})
                    if kind in {'chat.error', 'error'}:
                        self.last_turn_error = turn_error = payload.get('code') or payload.get('error')
                        outcome = TRANSIENT_TRANSPORT if turn_error == TRANSIENT_TRANSPORT else 'stream_error'
                        error_detail = str(scrub(payload.get('detail') or payload.get('message') or payload.get('error') or turn_error))[:500]
                emit({'event': 'turn.end', 'turn': turn})
                outcome = {TRANSIENT_TRANSPORT: TRANSIENT_TRANSPORT, 'stream_error': 'error'}.get(outcome, 'ok')
        finally:
            telemetry_emit(self.home, 'agent.turn', task_id, turn=turn, start=started,
                           duration_ms=(self.clock() - started) * 1000, tool_calls=calls,
                           tokens=tokens, outcome=outcome)
        if turn_error == TRANSIENT_TRANSPORT or (
                turn_error in {'TURN_FAILED', 'SIGN_IN_REQUIRED', 'SUBSCRIPTION_REQUIRED'}
                and not produced_work and not (tokens or {}).get('output_tokens')
                and evidence_signature() == initial_signature):
            from .run_pause import pause
            reason = (f'Actor model bridge retries exhausted on turn {turn}: {error_detail}'
                      if turn_error == TRANSIENT_TRANSPORT else
                      f'Actor service failed before work on turn {turn}: {turn_error} ({error_detail})')
            pause(self.store, task_id, reason, by='controller',
                  unworked=dict(node_id=node_id, turn=turn, session=session_id or task_id,
                                code=turn_error, detail=error_detail))
            return 'ACTOR_UNAVAILABLE'
        return turn_error  # this turn's own error (parallel turns share last_turn_error)

    def _finish(self, task_id, state, outcome):
        data = self._snapshot(task_id)
        state['outcome'] = outcome
        state['pending_attempts'] = [a['attempt_id'] for a in data['attempts'] if a['state'] in ACTIVE | {'unknown'}]
        latest = max(data['decisions'], key=lambda d: d['rev'], default={})
        state['pending_questions'] = [latest.get('uncertainty') or 'No terminal decision with supporting evidence.'] if outcome == 'partial' else []
        self._save(task_id, state)
        state['tick'] = None
        state['finished'] = self.clock()
        self._save(task_id, state)
        return self.status(task_id)

    def _custody_complete(self, task):
        """SC-01: Close delivery-only runs as 'delivered' (strictly distinct from performance 'accept')."""
        from .lab_manager import custody_receipt, requires_lab_report
        from .scheduler import next_work
        from .taskgraph import plan_get

        task_id = task['task_id']
        if not next_work(self.store, task_id)['delivered']:
            return False
        graph = plan_get(self.store, task_id)
        deliveries = [node for node in graph['nodes']
                      if node['kind'] == 'deliver' and node['state'] not in {'cancelled', 'superseded'}]
        if not deliveries or any(node['state'] != 'done' for node in deliveries):
            return False
        is_custody_mode = (task.get('constraints') or {}).get('lab_delivery') == 'custody'
        if not is_custody_mode and any(requires_lab_report(node) for node in deliveries):
            return False
        return bool(all(custody_receipt(self.store, task, node, node['evidence_ids']) for node in deliveries)
                    and not any(a['state'] in ACTIVE | {'unknown'} for a in self._snapshot(task_id)['attempts']))

    async def run(self, task_id):
        from .parallel import settings
        from .parallel_run import run_parallel, serial_node_turn
        from .scheduler_direct import execute_direct_node

        with self._lock():
            task, state, ended = self._prepare_run(task_id)
            if ended is not None:
                return ended
            cap, per_node, worktrees = settings(task)
            if cap > 1:
                return await run_parallel(self, task_id, task, state, cap, per_node, worktrees)

            action = LoopAction('continue_tick')
            while True:
                match action:
                    case LoopAction('continue_tick'):
                        action = self._next_loop_action(task_id, task, state)
                    case LoopAction('finish', outcome='waiting'):
                        state['outcome'] = 'waiting'
                        self._save(task_id, state)
                        return self.status(task_id)
                    case LoopAction('finish', outcome=outcome):
                        return self._finish(task_id, state, outcome)
                    case LoopAction('sleep'):
                        action = await self._sleep_tick(task_id, state, action)
                    case LoopAction('run_direct', node=node, work_item=item, wall_clock_s=budget):
                        if execute_direct_node(self.store, task_id, node):
                            state['idle_turns'] = 0
                            self._save(task_id, state)
                            action = LoopAction('continue_tick')
                        else:
                            action = LoopAction('dispatch_node', work_item=item, wall_clock_s=budget)
                    case LoopAction('dispatch_node', work_item=item, wall_clock_s=budget):
                        await serial_node_turn(self, task, state, item, budget)
                        action = self._stall_action(state, 'node progress') or LoopAction('continue_tick')
                    case LoopAction('dispatch_task_turn', wall_clock_s=budget):
                        action = await self._dispatch_task_turn(task_id, task, state, budget)
                    case _:
                        raise RuntimeError(f'Unhandled loop action: {action!r}')

    def _prepare_run(self, task_id):
        task = self.store.get_task(task_id)
        state = self._load(task_id)
        self._restore_source_preflight_reservations(task_id, state)
        if 'pending_turn_rev' in state:
            state['missing_decision'] = task['current_decision_rev'] == state['pending_turn_rev']
        # An operator fix (e.g. baseline-import) reopens an inconclusive task; accept/reject stay final.
        from .operator_notes import pending
        reopen = bool(state.get('operator_notes') or pending(self.home, task_id, state)) and state['outcome'] in {'report_inconclusive', 'partial', 'stop_missing_prerequisite'}
        if ended := self._scheduler_end(task_id, state):
            return None, None, ended
        if state['outcome'] == 'partial' and not reopen:
            from .parallel_run import resumable_retained_work
            reopen = resumable_retained_work(self, task, state)
        if state['outcome'] in TERMINAL and not reopen:
            return None, None, self.status(task_id)
        missing = sorted(set(task.get('allowed_effects', [])) - set(self.grants))
        if missing and not self.grants:
            # A retained preflight can expose the missing grant as an actionable hold.
            self._recover_source_preflights(task, state)
            if self._paused(task_id, state):
                return None, None, self._finish(task_id, state, 'paused')
            raise ValueError('Task allows effects with no operator grant: ' + ', '.join(missing)
                             + '. Re-run with ' + ' '.join('--grant ' + m for m in missing))
        state['started'] = state['started'] if state['started'] is not None else self.clock()
        if 'active_s' not in state:
            state['active_s'] = max(0, self.clock() - state['started'])
        state['tick'] = self.clock()
        if state['turns']:
            # Resumed after an exit/crash: the old agent session cannot be continued (NEW_SESSION_REQUIRED).
            state['session_gen'] = state.get('session_gen', 0) + 1
            state['needs_context'] = True
        state['outcome'] = None
        state.pop('finished', None)
        self._save(task_id, state)
        # Also reconciles on ordinary run, making restart safe by default.
        self._reconcile(task_id)
        from . import scheduler as _sched
        _sched.reconcile_turns(self.store, task_id)
        while (not self._paused(task_id, state)
               and (state.get('operator_notes') or pending(self.home, task_id, state)
                    or not self._terminal_ready(task_id))):
            advance = self._advance_verified_frontier(task_id, state)
            if advance:
                if advance.kind == 'finish':
                    return None, None, self._finish(task_id, state, advance.outcome)
                continue
            work = _sched.next_work(self.store, task_id)
            if (task.get('constraints') or {}).get('auto_finalize', True) and _sched.auto_finalize_ready(
                    self.store, task_id, stuck=state.get('parallel_stuck', ()), work=work):
                work = _sched.next_work(self.store, task_id)
            if self.facade is None:
                from .node_worker import worker_start_problem
                if problem := worker_start_problem(self.home, work):
                    state['stop_reason'] = problem
                    return None, None, self._finish(task_id, state, 'paused')
            if self.scheduler is None and work.get('to_finalize'):
                from .scheduler_agent import unavailable
                if missing := unavailable(self.home, task_id):
                    state['stop_reason'] = 'paused: the scheduler agent is not available: ' + '; '.join(missing)
                    return None, None, self._finish(task_id, state, 'paused')
            break
        return task, state, None

    def _advance_verified_frontier(self, task_id, state):
        from .scheduler_actions import complete_verified_node

        # Record capped-run halts before completion can close the failure streak.
        if self._halt_failed_runs(task_id, state):
            return LoopAction('finish', outcome='paused')
        if complete_verified_node(self.store, task_id, stepped=state.get('stepped', ())):
            state['idle_turns'] = 0
            return LoopAction('continue_tick')
        return None

    def _budget_stop(self, task, state):
        self._recover_source_preflights(task, state)
        return LoopAction('finish', outcome='paused' if self._paused(task['task_id'], state) else 'partial')

    def _stuck_frontier(self, task_id, state):
        from .scheduler import next_work

        stuck = state.get('parallel_stuck', {})
        if stuck and not any(item['node_id'] not in stuck for item in next_work(self.store, task_id)['runnable']):
            state['stop_reason'] = self._stuck_reason(state)
            return LoopAction('finish', outcome='paused')
        return None

    def _next_loop_action(self, task_id, task, state):
        from .operator_notes import pending

        if ended := self._scheduler_end_action(task_id, state):
            return ended
        self._scheduler_requests(task_id, state)
        if self._paused(task_id, state):
            return LoopAction('finish', outcome='paused')
        if self._custody_complete(task):
            return LoopAction('finish', outcome='delivered')

        remaining = self._remaining(task, state)
        budget = remaining['wall_clock_s']
        if budget <= 0:
            return self._budget_stop(task, state)
        if self._terminal_ready(task_id) and not (state.get('operator_notes') or pending(self.home, task_id, state)):
            latest = max(self._snapshot(task_id)['decisions'], key=lambda decision: decision['rev'])
            self.store.validate_evidence(task_id, latest['evidence_ids'], read_tasks(task))
            return LoopAction('finish', outcome=latest['action']['type'])
        if advance := self._advance_verified_frontier(task_id, state):
            return advance
        if remaining['turns'] <= 0:
            return self._budget_stop(task, state)

        if any(attempt['state'] in ACTIVE for attempt in self._snapshot(task_id)['attempts']):
            if os.environ.get('FACTORY_YIELD_ON_JOBS') == '1':
                return LoopAction('finish', outcome='waiting')
            return LoopAction('sleep', seconds=min(1, budget), reconcile_jobs=True)

        if action := self._settle_serial_frontier(task_id, state, budget):
            return action
        external, waiting = self._external_wait(task)
        if waiting:
            reason, deadline_reached = waiting
            state['stop_reason'] = reason
            self._save(task_id, state)
            if deadline_reached:
                return LoopAction('finish', outcome='partial')
            return LoopAction('sleep', seconds=15, untick=True)
        if external:
            state.pop('stop_reason', None)
        return self._next_dispatch(task_id, state, budget)

    def _settle_serial_frontier(self, task_id, state, budget):
        from .scheduler_actions import retry_check_errors

        if self._paused(task_id, state):
            return LoopAction('finish', outcome='paused')
        checking, _ = retry_check_errors(self.store, task_id)
        if checking:
            if self._paused(task_id, state):
                return LoopAction('continue_tick')
            return LoopAction('sleep', seconds=min(1, budget))

        stuck = self._finalize_pending(task_id, state)
        if self._paused(task_id, state):
            return LoopAction('finish', outcome='paused')
        if stuck:
            self._manage(task_id, state, [dict(checkpoint=f'stuck:{node}:{self._last_turn(task_id, node)}',
                                               kind='reject', node_id=node) for node in stuck])
            if action := self._stuck_frontier(task_id, state):
                return action

        self._revise_failed(task_id, state)
        if self._paused(task_id, state):
            return LoopAction('finish', outcome='paused')
        if ended := self._scheduler_end_action(task_id, state):
            return ended

        halted = self._halt(task_id, state)
        self._manage(task_id, state)
        if halted:
            state['stop_reason'] = ('paused at a ' + halted[0]['reason'] if halted[0].get('step') else
                                    'halted for an operator: ' + '; '.join(h['reason'] for h in halted) + ' (HALT.md)')
            return LoopAction('finish', outcome='paused')
        if (seconds := self._cc_wait_seconds(task_id, state, budget)) is not None:
            return LoopAction('sleep', seconds=seconds)
        if action := self._stuck_frontier(task_id, state):
            return action
        if held := self._paused_at(task_id):
            state['stop_reason'] = 'paused at ' + '; '.join(f'{key} ({reason})' for key, reason in held.items())
            return LoopAction('finish', outcome='paused')
        if self._paused(task_id, state):
            return LoopAction('finish', outcome='paused')
        return None

    def _next_dispatch(self, task_id, state, budget):
        from .lab_manager import pending_reports
        from .scheduler import next_work
        from .scheduler_actions import failures, pending_decisions
        from .taskgraph import plan_get

        runnable = next_work(self.store, task_id)['runnable']
        pending_checks = pending_decisions(self.store, task_id)
        pending_lab = pending_reports(self.store, task_id, runnable)
        blocked = pending_checks | pending_lab
        runnable = [item for item in runnable if item['node_id'] not in blocked]
        if blocked and not runnable:
            return LoopAction('sleep', seconds=min(1 if pending_checks else 5, budget))

        stuck = set(state.get('parallel_stuck', ()))
        failed = {failure['node_id'] for failure in failures(self.store, task_id, include_running=True)
                  if failure['node_id'] not in stuck}
        runnable = [item for item in runnable if item['node_id'] not in failed | stuck]
        if not runnable:
            # A check can settle after the scheduler scan and remove work from the frontier.
            if failed:
                return LoopAction('continue_tick')
            return LoopAction('dispatch_task_turn', wall_clock_s=budget)

        item = runnable[0]
        node = next((node for node in plan_get(self.store, task_id)['nodes'] if node['node_id'] == item['node_id']), None)
        repairs = item.get('capsule_repairs', {})
        if node and not (repairs.get('scheduler_exhaustion') or repairs.get('host_preflight')):
            return LoopAction('run_direct', node=node, work_item=item, wall_clock_s=budget)
        return LoopAction('dispatch_node', work_item=item, wall_clock_s=budget)

    async def _sleep_tick(self, task_id, state, action):
        if action.untick:
            state['tick'] = None
        await self.sleep(action.seconds)
        if action.untick:
            state['tick'] = self.clock()
        if action.reconcile_jobs:
            self._reconcile(task_id)
            self._save(task_id, state)
            if self._paused(task_id, state):
                return LoopAction('finish', outcome='paused')
        return LoopAction('continue_tick')

    @staticmethod
    def _stall_action(state, progress):
        if state.get('idle_turns', 0) >= STALL_TURNS:
            state['stop_reason'] = f'stalled: {STALL_TURNS} consecutive turns without {progress}'
            return LoopAction('finish', outcome='partial')
        return None

    async def _dispatch_task_turn(self, task_id, task, state, wall_clock_s):
        query = self._message(task, state)
        before = self.store.get_task(task_id)['current_decision_rev']
        state['turns'] += 1
        # Reserve the turn durably before invoking the model. On
        # interruption the next message reports the unconfirmed turn.
        state['missing_decision'] = True
        state['pending_turn_rev'] = before
        self._save(task_id, state)
        self.last_turn_error = None
        try:
            error = await self._bounded_turn(task_id, query, state['turns'],
                f"{task_id}-s{state['session_gen']}" if state.get('session_gen') else None,
                wall_clock_s)
        except asyncio.TimeoutError:
            return LoopAction('finish', outcome='partial')
        if error == 'ACTOR_UNAVAILABLE':
            return LoopAction('continue_tick')
        if self.last_turn_error in SESSION_ERRORS:
            # The agent session cannot continue (an interrupted or timed-out turn marks it so); every
            # further turn in it fails at once. Start a new session with the full context, as a restart
            # does, instead of spending turns until the stall rule stops the run.
            state['session_gen'] = state.get('session_gen', 0) + 1
            state['needs_context'] = True
            state['session_restarts'] = state.get('session_restarts', 0) + 1
        state['operator_notes_delivered'] = sorted(set(state.get('operator_notes_delivered', [])) | set(state.pop('pending_operator_note_ids', [])))
        state['missing_decision'] = self.store.get_task(task_id)['current_decision_rev'] == before
        state.pop('pending_turn_rev', None)
        # A turn that neither advanced the decision nor started a job made no progress.
        started = any(a['state'] in ACTIVE for a in self._snapshot(task_id)['attempts'])
        state['idle_turns'] = state.get('idle_turns', 0) + 1 if state['missing_decision'] and not started else 0
        if stalled := self._stall_action(state, 'a decision or job'):
            return stalled
        self._save(task_id, state)
        return LoopAction('continue_tick')


    def _halt_failed_runs(self, task_id, state):
        """Record capped-run halts before automatic closure can end the failure streak."""
        from . import halt_policy
        from .taskgraph import plan_get
        task = self.store.get_task(task_id)
        nodes = plan_get(self.store, task_id)['nodes']
        failed = halt_policy.run_halts(self.store, task_id, nodes, halt_policy.policy(task))
        halted = halt_policy.halt(self.store, task_id, state, failed)
        if halted:
            state['stop_reason'] = 'halted for an operator: ' + '; '.join(h['reason'] for h in halted) + ' (HALT.md)'
            self._save(task_id, state)
            self._manage(task_id, state)
        return bool(halted)

    def _halt(self, task_id, state):
        """Halt policy and step checkpoints (halt_policy.py): new halts, or nodes held at their step checkpoint."""
        from . import halt_policy
        from .scheduler import next_work
        task = self.store.get_task(task_id)
        from .taskgraph import plan_get
        nodes = plan_get(self.store, task_id)['nodes']
        new = halt_policy.halt(self.store, task_id, state, halt_policy.find(self.store, task_id, nodes, task))
        self._save(task_id, state)
        if new:
            return new
        policy = halt_policy.policy(task)
        if policy['step'] or policy.get('step_nodes'):
            only = None if policy['step'] else policy['step_nodes']
            held = halt_policy.step_holds(self.store, task_id, state, next_work(self.store, task_id)['runnable'], only)
            self._save(task_id, state)
            if held:
                return [dict(reason='step checkpoint before ' + ', '.join(held) + ' (STEP.md)', step=True)]
        return []

    def _external_wait(self, task):
        """(extensions active, first wait) from controller_wait extension hooks (extensions.py)."""
        from .extensions import task_hooks
        active = task_hooks('controller_wait', task)
        for hook, config in active:
            waiting = hook(self.store, task, config)
            if waiting:
                return True, waiting
        return bool(active), None

    def _paused_at(self, task_id):
        from .scheduler import next_work
        work = next_work(self.store, task_id)
        stops = {k: v for k, v in work['waiting'].items() if v.startswith(('held by operator', 'failed:'))}
        return stops if stops and not work['runnable'] and not work.get('to_finalize') and not work['delivered'] else {}

    async def _wait_for_cc(self, task_id, state, budget, work=None):
        seconds = self._cc_wait_seconds(task_id, state, budget, work)
        if seconds is None:
            return False
        await self.sleep(seconds)
        return True

    def _cc_wait_seconds(self, task_id, state, budget, work=None):
        from .scheduler import next_work
        from .scheduler_actions import pending_cc_wait

        previous = state.pop('cc_wait_reason', None)
        if previous and state.get('stop_reason') == previous:
            state.pop('stop_reason')
        wait = pending_cc_wait(self.store, task_id)
        if wait:
            work = work if work is not None else next_work(self.store, task_id)
            reason, deadline = wait
            if not work['runnable'] and not work.get('to_finalize') and not work['delivered'] and budget > 0:
                state['cc_wait_reason'] = state['stop_reason'] = reason
                self._save(task_id, state)
                return min(1, budget, max(0, deadline - time.time()))
        return None

    def _scheduler_runner_result(self, runner, task_id, node_id, **kwargs):
        """Preserve a transport exception even when the runner already submitted a proposal."""
        try:
            return _call_runner(runner, self.home, task_id, node_id, **kwargs), None
        except Exception as exc:
            return None, f'{type(exc).__name__}: {exc}'

    @staticmethod
    def _clear_scheduler_stuck(state, key):
        state.get('parallel_stuck', {}).pop(key, None)
        state.get('finalize_tries', {}).pop(key, None)
        stopped = state.get('scheduler_stuck_at', {}).pop(key, None)
        if stopped and stopped['check_id']:
            state.get('revise_tries', {}).pop(f"{key}:{stopped['check_id']}", None)

    def _scheduler_end(self, task_id, state):
        if action := self._scheduler_end_action(task_id, state):
            if state.get('outcome') == action.outcome:
                return self.status(task_id)
            return self._finish(task_id, state, action.outcome)
        return None

    def _scheduler_end_action(self, task_id, state):
        from .scheduler_actions import run_end

        if record := run_end(self.store, task_id):
            state['stop_reason'] = record['reason']
            state['scheduler_end_record'] = record['obs_id']
            return LoopAction('finish', outcome='end_run')
        return None

    def _scheduler_requests(self, task_id, state):
        """Process requests and retire give-ups whose node generation changed since the decision."""
        from . import scheduler as sched
        from . import scheduler_actions as actions
        from .parallel import open_conflict
        replans = actions.run_replans(self.store, task_id)
        resolved = actions.poll_cc_requests(self.store, task_id)
        for record in resolved:
            self._clear_scheduler_stuck(state, record['node_id'])
        stuck = state.get('parallel_stuck', {})
        if stuck:
            graph = sched._graph(self.store, task_id)
            nodes = {n['node_id']: n for n in graph['nodes']}
            contracts = sched._contracts(self.store, self.store.get_task(task_id))
            stopped = state.get('scheduler_stuck_at', {})
            for key in list(stuck):
                node, record = nodes.get(key), stopped.get(key)
                if not record:
                    # Older controllers kept only a reason. Re-evaluate against the existing try counters.
                    del stuck[key]
                elif (not node or node['state'] in {'done', 'cancelled', 'superseded'}
                      or self._scheduler_generation(graph, node, contracts) != record['generation']):
                    self._clear_scheduler_stuck(state, key)
                elif record['check_id']:
                    decisive = open_conflict(self.store, task_id, key, node) or actions.latest_failure(self.store, task_id, node)
                    preflight = actions.current_source_preflight(self.store, task_id, node)
                    if (not preflight or preflight['obs_id'] != record['check_id']) and (
                            decisive is None or decisive['obs_id'] != record['check_id']):
                        self._clear_scheduler_stuck(state, key)
        return replans, resolved

    @staticmethod
    def _scheduler_generation(graph, node, contracts):
        from .node_finalize import digest
        from .scheduler import preliminary_for
        contract = preliminary_for({}, node, contracts)
        # An operator may revise an unfinalized node. Its final and reopen marker alone cannot distinguish that.
        revision = next((event['rev'] for event in reversed(graph['history'])
                         if any(change['node_id'] == node['node_id'] for op in ('revise', 'finalize')
                                for change in event['patch'].get(op, []))), None)
        return dict(final=node.get('final_contract'), reopen=node.get('checks_after'), revision=revision,
                    contract=digest(contract) if contract is not None else None)

    def _scheduler_gave_up(self, task_id, state, key, mode, reason, check):
        from . import scheduler as sched
        graph = sched._graph(self.store, task_id)
        node = next(n for n in graph['nodes'] if n['node_id'] == key)
        generation = self._scheduler_generation(graph, node, sched._contracts(self.store, self.store.get_task(task_id)))
        if reason in {'tries', 'cap', 'budget', sched.MISSING_FINAL_REASON}:
            ended = sched.turn_outcomes(self.store, task_id, key)
            record = dict(node_id=key, mode=mode, reason=reason, check_id=check, generation=generation,
                          last_turn_outcome=ended[-1]['outcome'] if ended else None,
                          last_turn_record=ended[-1]['obs_id'] if ended else None)
            previous = next((v for _, v, _ in reversed(sched._host_records(self.store, task_id, 'scheduler_gave_up'))
                             if v['node_id'] == key), None)
            if previous != record:  # the controller can stop between recording the decision and saving its state
                sched.host_record(self.store, task_id, 'scheduler_gave_up', record, by='controller', module=__name__,
                                  limitations='Why scheduler dispatch stopped for this node generation.')
        # An owner decision or unavailable agent already has its own durable turn outcome.
        state.setdefault('parallel_stuck', {})[key] = reason
        state.setdefault('scheduler_stuck_at', {})[key] = dict(generation=generation, check_id=check)
        self._save(task_id, state)

    def _scheduler_turns(self, task_id, state, key, check=None):
        """Issue bounded turns while the same node still needs this action, in either dispatch loop."""
        from . import scheduler as sched
        from . import scheduler_actions as actions
        from .run_pause import current, pause
        from .scheduler_agent import turn_seconds
        mode = 'revise' if check else 'finalize'
        tries = state.setdefault(mode + '_tries', {})
        tag = f'{key}:{check}' if check else key
        task = self.store.get_task(task_id)
        while not actions.run_end(self.store, task_id) and not current(self.store, task_id) and key not in state.get('parallel_stuck', {}):
            reason = None
            if check:
                item = next((f for f in actions.failures(self.store, task_id) if f['check_id'] == check), None)
                if item is None:
                    return
                if item['attempts'] >= item['max_attempts']:
                    reason = 'cap'
            elif not any(i['node_id'] == key for i in sched.next_work(self.store, task_id)['to_finalize']):
                tries.pop(key, None)
                return
            elif actions.attempts_used(self.store, task_id, key) >= actions.max_attempts(task):
                reason = 'cap'
            if exhausted := sched.exhausted_turn(self.store, task_id, key, check):
                sched.hold_exhausted_turn(self.store, task_id, exhausted)
                return
            budget = self._turn_budget(task, state)
            if reason is None:
                if tries.get(tag, 0) >= SCHEDULER_TRIES:
                    reason = 'tries'
                elif budget is not None and budget < SCHEDULER_MIN_TURN_S:
                    reason = 'budget'
            if reason:
                self._scheduler_gave_up(task_id, state, key, mode, reason, check)
                if reason == 'budget' and check:
                    pause(self.store, task_id, f'Insufficient time for a revise turn on node {key}', by='scheduler')
                return
            attempt = tries[tag] = tries.get(tag, 0) + 1
            self._save(task_id, state)
            args = dict(mode=mode, check_id=check) if check else {}
            turn = sched.issue_turn(self.store, task_id, key, attempt, deadline_s=turn_seconds(budget)[1], **args)
            yield turn['turn_id'], dict(turn=turn['token'], attempt=attempt, timeout=budget, **args)
            outcome = state['scheduler_outcomes'][key]
            if outcome == TRANSIENT_TRANSPORT:
                if attempt == 1:
                    tries.pop(tag, None)
                else:
                    tries[tag] = attempt - 1
                self._save(task_id, state)
                pause(self.store, task_id, f'Scheduler model bridge retries exhausted on node {key}', by='scheduler')
                return
            # Only a completed finalize on the still-current brief owes this exact final.
            if (not check and outcome in {'missing_final', 'admitted', 'revised'}
                    and sched.brief_view(sched._graph(self.store, task_id), key) == turn['brief_sha256']
                    and any(i['node_id'] == key for i in sched.next_work(self.store, task_id)['to_finalize'])):
                self._scheduler_gave_up(task_id, state, key, mode, sched.MISSING_FINAL_REASON, check)
                return
            if outcome in {'admitted', 'revised'}:
                self._clear_scheduler_stuck(state, key)
                tries.pop(tag, None)
                return
            if outcome in {'cc_requested', 'replan_requested', 'ended', sched.SCHEDULER_ITERATION_EXHAUSTED}:
                return
            if current(self.store, task_id):
                return
            if outcome in {'owner_decision_needed', 'unavailable'}:
                self._scheduler_gave_up(task_id, state, key, mode, outcome, check)
                return

    def _end_scheduler_turn(self, task_id, state, key, turn_id, code, error):
        from . import scheduler as sched
        from .scheduler_agent import ITERATION_EXHAUSTED
        blocked = None
        if code == ITERATION_EXHAUSTED:
            task = self.store.get_task(task_id)

            def blocked(*scope):
                return self._source_preflight_blocker(task, {'turns': 0, **state}, *scope)
        ended = sched.close_turn(self.store, task_id, turn_id, code, error=error, preflight_blocked=blocked)
        state.setdefault('scheduler_outcomes', {})[key] = ended['outcome']
        if ended['outcome'] == 'cc_requested':
            self._scheduler_requests(task_id, state)

    def _run_scheduler_node(self, task_id, state, key, check=None):
        runner = self.scheduler
        if runner is None:
            from .scheduler_agent import run_subprocess as runner
        ran = False
        for turn_id, kwargs in self._scheduler_turns(task_id, state, key, check):
            ran = True
            code, error = self._scheduler_runner_result(runner, task_id, key, **kwargs)
            self._end_scheduler_turn(task_id, state, key, turn_id, code, error)
        if state.get('scheduler_outcomes', {}).get(key) == 'replan_requested':
            self._scheduler_requests(task_id, state)
        self._save(task_id, state)
        return ran

    def _finalize_pending(self, task_id, state):
        """Finalize pending nodes and return the ones the scheduler could not finalize."""
        from concurrent.futures import ThreadPoolExecutor
        from . import parallel, scheduler as sched
        sched.reconcile_turns(self.store, task_id)
        task = self.store.get_task(task_id)
        work = sched.next_work(self.store, task_id)
        if (task.get('constraints') or {}).get('auto_finalize', True) and sched.auto_finalize_ready(
                self.store, task_id, stuck=state.get('parallel_stuck', ()), work=work):
            work = sched.next_work(self.store, task_id)
        all_pending = work['to_finalize']
        pending = [i for i in all_pending if i['node_id'] not in state.get('parallel_stuck', {})]
        max_nodes, _, _ = parallel.settings(self.store.get_task(task_id))
        if len(pending) > 1 and max_nodes > 1 and self.scheduler is None:
            with ThreadPoolExecutor(max_workers=min(len(pending), max_nodes)) as pool:
                list(pool.map(lambda item: self._run_scheduler_node(task_id, state, item['node_id']), pending))
        else:
            for item in pending:
                self._run_scheduler_node(task_id, state, item['node_id'])
        return [i['node_id'] for i in all_pending if i['node_id'] in state.get('parallel_stuck', {})]

    def _source_preflight_blocker(self, task, state, node, binding, final):
        from jiuwenswarm.ccv2.ccv2 import Host

        from .parallel import settings
        from .scheduler import actor_kits, check_ceiling
        from .source_check_evidence import CC, READS

        key = node['node_id']
        task = self.store.get_task(task['task_id'])
        if key in state.get('parallel_stuck', {}) and state['parallel_stuck'][key] != 'cap':
            return 'the node already requires operator action: ' + state['parallel_stuck'][key]
        if not task.get('budget'):
            return 'the run has no Actor budget'
        if (task.get('constraints', {}).get('local_commits') is not True
                or 'workspace.write' not in task.get('allowed_effects', ())):
            return 'Source Workbench requires the existing task local_commits and workspace.write settings'
        remaining = self._remaining(task, state)
        if remaining['turns'] <= 0 or remaining['wall_clock_s'] <= 0:
            return 'the run or its campaign budget has no Actor turn or wall-clock time left'
        _, per_node, _ = settings(task)
        used = state.get('nodes', {}).get(key, {}).get('turns', 0) - len(unworked_turns(self.store, task['task_id'], key))
        if per_node is not None and used >= per_node:
            return f'the node has used its {per_node} Actor turns'
        granted = set(task.get('allowed_effects', ())) & set(self.grants)
        kit = actor_kits(self.store, binding).get(CC)
        if kit and READS.issubset(kit['capabilities']):
            declaration, _ = Host(self.home / 'ccstore').release(kit['release'])
            for capability in READS:
                effects = set(declaration['capabilities'][capability].get('changes', ()))
                if not effects <= granted:
                    break
                try:
                    check_ceiling(final, CC, capability, effects=effects)
                except ValueError:
                    break
            else:
                return None
        return 'the Actor lacks a granted Source Workbench capability within the final authority ceiling'

    def _recover_source_preflights(self, task, state, busy=()):
        from .scheduler_actions import recover_source_preflights

        task_id = task['task_id']
        recover_source_preflights(self.store, task_id,
                                  lambda *scope: self._source_preflight_blocker(task, state, *scope), busy=busy)
        # A prior cap disposition remains in the store. An authorized evidence correction can use the same final.
        from .scheduler import next_work
        if any(reason == 'cap' for reason in state.get('parallel_stuck', {}).values()):
            for item in next_work(self.store, task_id)['runnable']:
                if item.get('capsule_repairs', {}).get('host_preflight') and state['parallel_stuck'].get(item['node_id']) == 'cap':
                    state['parallel_stuck'].pop(item['node_id'])
                    self._save(task_id, state)

    def _restore_source_preflight_reservations(self, task_id, state):
        from .scheduler_actions import FIX_TURN_KIND, _records

        # The fix reservation is committed before starting the Actor. Recover its charge if the
        # Controller stopped between that commit and the session state write.
        for _, fix, _ in _records(self.store, task_id, FIX_TURN_KIND):
            if fix.get('preflight_authorization') and fix['turn'] > state['turns']:
                info = state.setdefault('nodes', {}).setdefault(fix['node_id'], dict(turns=0, gen=0))
                info['turns'] += 1
                state['turns'] = fix['turn']

    def _reserve_source_preflight(self, task, state, item):
        from .scheduler_actions import record_fix_turn

        return record_fix_turn(self.store, task['task_id'], item, state['turns'] + 1,
                               preflight_blocked=lambda *scope: self._source_preflight_blocker(task, state, *scope))

    def _revise_failed(self, task_id, state):
        """Return the nodes that received a revise turn after a failed check."""
        from . import scheduler_actions as actions
        from .run_pause import current

        actions.close_failed_attempts(self.store, task_id)
        task = self.store.get_task(task_id)
        self._recover_source_preflights(task, state)
        if current(self.store, task_id):
            return []
        failures = actions.failures(self.store, task_id)
        if not failures:
            return []
        from . import halt_policy
        from .taskgraph import plan_get
        limit = halt_policy.policy(self.store.get_task(task_id))['failed_checks_in_a_row']
        halts = halt_policy.check_streaks(self.store, task_id, plan_get(self.store, task_id)['nodes'], limit)
        if any(h['key'] not in state.get('halts_seen', []) for h in halts):
            # Leave the failure in place for the next halt check. Still record an exhausted scheduler budget.
            failures = [f for f in failures if f['attempts'] >= f['max_attempts']]
        return [f['node_id'] for f in failures
                if self._run_scheduler_node(task_id, state, f['node_id'], f['check_id'])]

    def _stuck_reason(self, state):
        return ('paused: scheduler stopped on ' + ', '.join(f'{k} ({v})' for k, v in state['parallel_stuck'].items())
                + ' (see scheduler turn and give-up records)')

    def _turn_budget(self, task, state):
        """Wall-clock seconds left for a scheduler turn; None when the run has no budget to cap it."""
        if 'budget' not in task or task['budget'] == {}:
            return None
        budget = task['budget']
        if (not isinstance(budget, dict) or type(budget.get('max_turns')) is not int or budget['max_turns'] < 1
                or type(budget.get('wall_clock_s')) not in (int, float)
                or not math.isfinite(budget['wall_clock_s']) or budget['wall_clock_s'] <= 0):
            raise ValueError('budget requires positive max_turns and wall_clock_s')
        return self._remaining(task, {'turns': 0, **state})['wall_clock_s']

    def _last_turn(self, task_id, node_id):
        from .scheduler import turn_outcomes
        ended = turn_outcomes(self.store, task_id, node_id)
        return ended[-1]['obs_id'] if ended else 'none'

    def _manage(self, task_id, state, extra=()):
        """Run manager turns (run_manager.py) for durable checkpoints without one; idempotent across restarts."""
        if self.manager is None:
            return []
        from .run_manager import manage
        done = manage(self.store, task_id, self.manager, extra)
        if done:
            state['manager_turns'] = state.get('manager_turns', 0) + len(done)
            self._save(task_id, state)
        return done

    def _paused(self, task_id, state):
        """True (with stop_reason set) when an operator paused this run (run_pause.py)."""
        from .run_pause import current, describe
        record = current(self.store, task_id)
        if not record:
            return False
        state['stop_reason'] = (describe(record) + f' (PAUSE.md; fix the run, then: jiuwenswarm-factory resume {task_id} '
                                '"<reason>")')
        return True

    def pause(self, task_id, reason, cancel_jobs=False):
        """Operator: pause the run. A running controller stops at its next check; jobs finish unless cancel_jobs."""
        from .run_pause import pause
        record = pause(self.store, task_id, reason, cancel_jobs=cancel_jobs)
        if cancel_jobs and not record.get('already'):
            record['cancelled'] = self.cancel(task_id)
        return record

    def lift_pause(self, task_id, reason=''):
        """Operator: end the pause in force (None when the run is not paused); resume() then runs the controller."""
        from .run_pause import resume
        record = resume(self.store, task_id, reason)
        if record:
            from .operator_notes import publish
            publish(self.home, task_id, f'The operator paused this run and resumed it: {record["reason"]}. The graph '
                    'and the task contract may have changed while it was paused; read next_work before acting.')
        return record

    def operator(self, task_id, op, node_id, reason):
        """Operator hold/release/reopen of one plan node (taskgraph.operator_patch), noted for the agent."""
        from .taskgraph import operator_patch
        graph = operator_patch(self.store, task_id, op, node_id, reason)
        from .operator_notes import publish
        publish(self.home, task_id, f'Operator {op} on plan node {node_id}: {reason}. Graph revision {graph["rev"]}.'
                + (' Earlier attempts and checks of the reopened nodes no longer count; start fresh ones.' if op == 'reopen' else ''),
                node_id=node_id)
        return graph

    def revise(self, task_id, reason, dry_run=False, contract_revision=None):
        """Operator: apply the task contract's current revision to the graph (taskgraph.operator_revise).

        Refused while a controller runs this home (the run caches per-node state). After a recorded revise the
        controller state forgets what it knew about the changed nodes: scheduler tries and step checkpoints of
        added, cancelled and unfinalized nodes, so a new or re-finalized node stops at its step checkpoint again.
        """
        from .taskgraph import operator_revise
        if dry_run:
            return operator_revise(self.store, task_id, reason, dry_run=True, contract_revision=contract_revision)
        try:
            lock = self._lock()
            lock.__enter__()
        except ValueError:
            raise ValueError(f'A controller is running in this FACTORY_HOME: pause it first (jiuwenswarm-factory pause '
                             f'{task_id} "<reason>"), wait until it stops, then revise') from None
        try:
            result = operator_revise(self.store, task_id, reason, contract_revision=contract_revision)
            if not result['applied']:
                return result
            touched = {c['node_id'] for c in result['changes'] if c['action'] in {'add', 'cancel'} or c.get('unfinalize')}
            state = self._load(task_id)
            for change in result['changes']:
                self._clear_scheduler_stuck(state, change['node_id'])
            if 'stepped' in state:
                preview = result.get('contract_pin', {}).get('preview')
                score_only = {preview['measurement']['node_id']} if preview else set()
                state['stepped'] = sorted(set(state['stepped']) - (touched - score_only))
            self._save(task_id, state)
            from .operator_notes import publish
            names = lambda action: [c['node_id'] for c in result['changes'] if c['action'] == action]
            rewired = [c['node_id'] for c in result['changes'] if c['action'] == 'update']
            parts = [f'{label} {", ".join(keys)}' for label, keys in (('cancelled', names('cancel')), ('added', names('add')),
                                                                      ('rewired', rewired)) if keys]
            publish(self.home, task_id,
                    f'Operator revise of the task graph to contract {result["contract_id"]} version {result["contract_version"]}: '
                    f'{reason}. ' + '; '.join(parts) + f'. Graph revision {result["graph_rev"]}. '
                    'Read next_work again: cancelled nodes no longer run, added nodes are finalized by the scheduler before they run.')
            return result
        finally:
            lock.__exit__(None, None, None)

    def import_baseline(self, task_id, source_task='operator-bare-build', source_attempt=None):
        """Link the existing plain-engine build receipt into a task and tell the agent on its next turn."""
        from .manager import Manager, import_baseline_build
        info = import_baseline_build(Manager(self.store, self.home / 'lab-spool'), task_id, source_task, source_attempt)
        state = self._load(task_id)
        state.setdefault('operator_notes', []).append(
            'Operator imported the existing plain baseline build (no rebuild) so it can be admitted for the A/B: '
            + json.dumps(dict(tag=info['tag'], id=info['id'], build_attempt_id=info['build_attempt_id']))
            + f" (from {info['imported_from']}). Use it as the base image of the fill ABBA.")
        self._save(task_id, state)
        return info

    def add_note(self, task_id, text, node_id=None):
        """Operator instruction delivered with the agent's next turn (reopens inconclusive/partial tasks on resume).
        With node_id (parallel execution) only that node's worker gets it, or the task-level turn when the node
        does not run again."""
        self._state_path(task_id)
        self.store.get_task(task_id)
        if node_id is not None:
            from .taskgraph import plan_get
            if node_id not in {n['node_id'] for n in plan_get(self.store, task_id)['nodes']}:
                raise ValueError('Unknown plan node: ' + str(node_id))
        from .operator_notes import publish
        return publish(self.home, task_id, text, node_id=node_id)

    async def resume(self, task_id):
        return await self.run(task_id)

    def cancel(self, task_id):
        from .manager import Manager
        results = []
        for attempt in self._snapshot(task_id)['attempts']:
            if attempt['state'] in ACTIVE | {'unknown'}:
                owner = Manager(self.store, self.home / 'lab-spool') if attempt['kind'] == 'lab' else self.jobs
                results.append(owner.cancel(attempt['attempt_id']))
        return results

    def status(self, task_id):
        data = self._snapshot(task_id)
        task = data['tasks'][0]
        state = self._load(task_id)
        latest = max(data['decisions'], key=lambda d: d['rev'], default=None)
        return dict(task_id=task_id, objective=task['objective'], outcome=state['outcome'],
                    latest_decision=latest, active_jobs=[a for a in data['attempts'] if a['state'] in ACTIVE | {'unknown'}],
                    artifacts=[{k: a[k] for k in ('artifact_id', 'media_type', 'size')} for a in data['artifacts']],
                    evaluations=data['evaluations'], readiness={'decision_published': latest is not None,
                        'jobs_idle': not any(a['state'] in ACTIVE | {'unknown'} for a in data['attempts']),
                        'evaluations_present': bool(data['evaluations'])},
                    budget_used={'turns': state['turns'] - len(unworked_turns(self.store, task_id)), 'wall_clock_s': self._active(state)},
                    pending_attempts=state.get('pending_attempts', []), pending_questions=state.get('pending_questions', []),
                    stop_reason=state.get('stop_reason'),
                    **({'scheduler_end_record': state['scheduler_end_record']} if state.get('scheduler_end_record') else {}),
                    **self._operator_status(task_id, state))

    def _operator_status(self, task_id, state):
        """Operator view: the pause in force (reason, who, when), held nodes and operator records not yet acted on."""
        from .operator_notes import pending_summary
        from .run_pause import current, records
        pause = current(self.store, task_id)
        try:
            from .taskgraph import plan_get
            held = {n['node_id']: n['hold'] for n in plan_get(self.store, task_id)['nodes'] if n.get('hold')}
        except Exception:  # noqa: BLE001 - a task without a plan holds nothing
            held = {}
        pause_keys = ('reason', 'by', 'at', 'cancel_jobs', 'obs_id', 'failure_classification', 'scheduler_turn')
        return dict(paused=None if pause is None else {k: pause[k] for k in pause_keys if k in pause},
                    held_nodes=held, pause_records=len(records(self.store, task_id)),
                    pending_operator_notes=pending_summary(self.home, task_id, state))


def status(task_id):
    controller = Controller()
    try:
        return controller.status(task_id)
    finally:
        controller.store.close()
