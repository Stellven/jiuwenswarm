"""The scheduler agent: a JiuwenSwarm agent that finalizes one preliminary node contract.

The planner writes rough (preliminary) node contracts. Just before a node runs, the controller
starts this agent for it. The agent reads a brief (``factory.scheduler.brief``: the preliminary
contract, accepted upstream outputs, what failed before, the capsule catalog and the machine state),
writes the final contract and binds capsules, and proposes it (``factory.scheduler.propose``).
Control code (``scheduler.finalize`` / ``node_finalize.check_final``) admits or refuses it: a final
contract may be more concrete or stricter than the preliminary one, never weaker.

It is a separate agent from the one that works the node: its own JiuwenSwarm profile, its own
session and its own capsule root (``scheduler_ccs``), with only the scheduler capsule. The model is
Codex through the JiuwenSwarm ``codex_subscription`` transport.

Model: the scheduler decides what every node runs under, so it gets the STRONGEST model available.
``FACTORY_SCHEDULER_MODEL`` (or ``--model``) picks it; the default ``DEFAULT_MODEL`` is the strongest
model this setup is known to have (Codex 0.171 on the Spark lists it; pick a newer binary with
``FACTORY_SCHEDULER_CODEX_BIN``). To choose: list the models the configured Codex binary offers
(``codex models``) and set the most capable one. The worker and the reviewer keep their own models
(``FACTORY_REVIEW_*`` and the controller's agent settings); this setting never changes them.

Two turn modes: ``finalize`` (the first final of a preliminary node contract) and ``revise`` (after a
failed check of the node: revise the final for the next attempt with a brief for the worker, request
a capsule, or ask for a replan; scheduler_actions.py).

Run once for one node (the controller does this in a subprocess, so the two agents never share a
transport or MCP configuration)::

    python -m jiuwenswarm.factory.scheduler_agent --home <factory home> --task <task> --node <node>

Each task has its own profile (``<home>/scheduler-agent/<task>``: workspace, data, capsule store and
``mcp.toml``), so two runs in one factory home never share a task-specific configuration. The
controller issues one turn token per turn (``scheduler.issue_turn``) and passes it as
``FACTORY_SCHEDULER_TURN``; admission rechecks it. The subprocess deadline is capped by the run's
remaining wall-clock budget. Exit codes: 0 the turn completed, 124 it timed out, 1 it failed
(transport or stream error).
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
import uuid

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_MODEL = 'gpt-6.2-astra'  # the strongest model this setup has (Codex 0.171 on the Spark); override with
# FACTORY_SCHEDULER_MODEL when a stronger one is available.
TURN_TIMEOUT_S = 900
UNAVAILABLE = 69  # EX_UNAVAILABLE: no Codex binary or sign-in; the turn never started
CAPSULES = Path(__file__).with_name('scheduler_ccs')


def profile(home, task_id):
    """The scheduler agent's profile for one task (one run): nothing task-specific is shared across tasks."""
    if not isinstance(task_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]+', task_id):
        raise ValueError('task_id must contain only letters, digits, underscore or hyphen')
    return Path(home).resolve() / 'scheduler-agent' / task_id


LOGIN_ENV = 'FACTORY_SCHEDULER_LOGIN'  # the sign-in file the host resolved, handed to the agent process


def login_sources(home, task_id=None):
    """Where the operator's Codex sign-in may be, in order: this task's agent profile (copied before), the file the
    host handed over (FACTORY_SCHEDULER_LOGIN), the factory home's agent data, the Codex CLI's own (``~/.codex``),
    and the JiuwenSwarm app's (the web UI's sign-in, ``<data dir>/subscription/codex-home``) last."""
    found = []
    if task_id:
        found.append(profile(home, task_id) / 'data/subscription/codex-home/auth.json')
    if os.environ.get(LOGIN_ENV):
        found.append(Path(os.environ[LOGIN_ENV]).expanduser())
    data = Path(os.environ.get('JIUWENSWARM_DATA_DIR') or Path.home() / '.jiuwenswarm').expanduser()
    found += [Path(home).resolve() / 'agent-data/subscription/codex-home/auth.json', Path.home() / '.codex/auth.json',
              data / 'subscription/codex-home/auth.json']
    return found


def operator_login():
    """The operator's Codex sign-in outside any factory home: the Codex CLI's own, else the app's; or None."""
    data = Path(os.environ.get('JIUWENSWARM_DATA_DIR') or Path.home() / '.jiuwenswarm').expanduser()
    return next((path for path in (Path.home() / '.codex/auth.json', data / 'subscription/codex-home/auth.json')
                 if path.is_file()), None)


def login(home, task_id=None):
    """The first sign-in file that exists, or None."""
    return next((path for path in login_sources(home, task_id) if path.is_file()), None)


def unavailable(home, task_id=None):
    """Why a scheduler turn cannot start on this machine right now ([] when it can): the Codex binary and the
    operator's Codex sign-in, as the agent process will find them. Checked before a turn so a missing setup fails
    at once, not after the deadline."""
    found = []
    override = os.environ.get('FACTORY_SCHEDULER_CODEX_BIN')
    if override:
        if not Path(override).expanduser().is_file():
            found.append(f'FACTORY_SCHEDULER_CODEX_BIN names no file ({override})')
    else:
        try:
            from importlib.metadata import version
            from codex_cli_bin import bundled_codex_path
            if version('openai-codex-cli-bin') != '0.163.0' or not Path(bundled_codex_path()).is_file():
                found.append('the bundled Codex binary is not the pinned 0.163.0; set FACTORY_SCHEDULER_CODEX_BIN')
        except Exception:  # noqa: BLE001 - not installed
            found.append('no Codex binary: install openai-codex-cli-bin or set FACTORY_SCHEDULER_CODEX_BIN')
    if login(home, task_id) is None:
        found.append('no Codex sign-in on this machine (run `codex login`)')
    return found


def configure(home, task_id):
    """This agent's own JiuwenSwarm profile and MCP configuration for one task; returns the MCP file."""
    home = Path(home).resolve()
    os.environ.pop('FACTORY_NODE_ID', None)
    base = profile(home, task_id)
    node_id = os.environ.get('FACTORY_SCHEDULER_NODE_ID')
    if node_id:
        base = base / 'nodes' / hashlib.sha256(node_id.encode()).hexdigest()[:24]
    workspace, data = base / 'workspace', base / 'data'
    for directory in (base, workspace, data, base / 'ccstore'):
        directory.mkdir(parents=True, exist_ok=True)
    auth = data / 'subscription' / 'codex-home' / 'auth.json'
    source = None if auth.is_file() else login(home)  # the operator's Codex login, shared read-only by copy
    if source is not None:
        auth.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Created private (0600) before any credential byte is written.
        fd = os.open(auth, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'wb') as out, open(source, 'rb') as src:
            shutil.copyfileobj(src, out)
        os.chmod(auth, 0o600)
    args = ['-m', 'jiuwenswarm.factory.node_worker', 'mcp', '--ccs', str(CAPSULES), '--store', str(base / 'ccstore'),
            '--workspace', str(workspace), '--grant', 'process.exec']
    env = {'FACTORY_HOME': str(home), 'FACTORY_TASK_ID': task_id, 'FACTORY_WORKSPACE': str(workspace),
           'FACTORY_AGENT_ROLE': 'scheduler',
           'PYTHONPATH': os.pathsep.join(dict.fromkeys([str(ROOT), *filter(None, os.environ.get('PYTHONPATH', '').split(os.pathsep))])),
           'CCV2_PYTHON': sys.executable, 'FACTORY_PYTHON': sys.executable, 'PATH': os.environ.get('PATH', '')}
    for key in ('FACTORY_MACHINE_STATE', 'FACTORY_READ_TASKS', 'JOBQ_DIR', 'FACTORY_SCHEDULER_PREVIEW',
                'FACTORY_SCHEDULER_TURN', 'FACTORY_SCHEDULER_NODE_ID'):  # the turn token binds this turn's proposals (scheduler.issue_turn)  # JOBQ_DIR: the brief lists the queue
        if key in os.environ:
            env[key] = os.environ[key]
    quote = json.dumps
    token = env.get('FACTORY_SCHEDULER_TURN')
    suffix = '-' + hashlib.sha256(token.encode()).hexdigest()[:24] if token else ''
    mcp = base / f'mcp{suffix}.toml'
    fd = os.open(mcp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as config:
        config.write('[mcp_servers.cc]\n' + f'command = {quote(sys.executable)}\n'
                   + 'args = ' + json.dumps(args) + '\n'
                   + 'env_vars = ["FACTORY_TURN", "HOME", "TMP", "TEMP"]\n'
                   + 'startup_timeout_sec = 60\ntool_timeout_sec = 120\n'
                   + 'default_tools_approval_mode = "approve"\n[mcp_servers.cc.env]\n'
                   + ''.join(f'{k} = {quote(v)}\n' for k, v in env.items()))
    os.environ.update(env | {'JIUWENSWARM_DATA_DIR': str(data), 'JIUWENSWARM_AGENT_SDK': 'codex_subscription',
                             'JIUWENSWARM_CODEX_AGENT': '1', 'JIUWENSWARM_CODEX_AGENT_MCP': str(mcp),
                             'JIUWENSWARM_CODEX_AGENT_CWD': str(workspace), 'JIUWENSWARM_SKIP_DOTENV': '1'})
    # The bundled Codex (0.163.0) may not list the configured scheduler model; FACTORY_SCHEDULER_CODEX_BIN names a
    # newer binary. This is the only setter of JIUWENSWARM_CODEX_BIN (codex_subscription/transport.py).
    if os.environ.get('FACTORY_SCHEDULER_CODEX_BIN'):
        os.environ['JIUWENSWARM_CODEX_BIN'] = os.environ['FACTORY_SCHEDULER_CODEX_BIN']
    return mcp


def query(task_id, node_id, attempt, mode='finalize', check_id=None):
    message = dict(role='scheduler', task_id=task_id, node_id=node_id, attempt=attempt, mode=mode,
                   instructions=Path(__file__).with_name('SCHEDULER.md').read_text(encoding='utf-8'))
    if mode == 'revise':
        message['failed_check'] = check_id
        message['host_observation'] = ('A check of this node failed. Read the brief (its failure section: the failed '
                                       'checks and evidence, the diff, the verifier output, the earlier finals, '
                                       'attempts and fix notes). Then revise the final for the next attempt with a '
                                       'brief for the worker, request a capsule, replan, or end the run, as SCHEDULER.md '
                                       'says. Never propose anything weaker than the preliminary contract.')
        return json.dumps(message, ensure_ascii=False)
    if os.environ.get('FACTORY_SCHEDULER_PREVIEW') == '1':
        message['rehearsal'] = ('This is a scheduler-only rehearsal. Read the real brief and use propose for a '
                                'schema-validated draft. Cite the historical evidence as historical. Describe pending '
                                'measurements as future obligations. A validated proposal ends this turn. '
                                'No predecessor completion or graph admission is expected in preview mode.')
    if attempt > 1:
        message['host_observation'] = ('Your earlier proposal for this node was refused or not made. '
                                       'Read the refusal reasons in the brief (earlier proposals) and fix them.')
    return json.dumps(message, ensure_ascii=False)


async def turn(home, task_id, node_id, attempt=1, *, stream=None, model=None, clock=time.time, mode='finalize',
               check_id=None):
    """One scheduler agent turn for one node. ``stream`` is injectable for offline tests."""
    from jiuwenswarm.common.schema.agent import AgentRequest
    from jiuwenswarm.common.schema.message import ReqMethod
    from .telemetry import emit as telemetry_emit
    live = None
    if stream is None:
        from jiuwenswarm.server.runtime.agent_adapter.interface import JiuWenSwarm
        live = JiuWenSwarm()
        live._sdk_name = 'codex_subscription'
        stream = live.process_message_stream
    params = {'query': query(task_id, node_id, attempt, mode, check_id), 'mode': 'agent.work.normal',
              'codex_model': model or os.environ.get('FACTORY_SCHEDULER_MODEL', DEFAULT_MODEL)}
    request = AgentRequest(request_id=f'{task_id}-scheduler-{node_id}-{attempt}-{uuid.uuid4().hex}', channel_id='web',
                           session_id=f'{task_id}-scheduler-{node_id}-{attempt}', req_method=ReqMethod.CHAT_SEND,
                           params=params)
    log = Path(home).resolve() / 'sessions' / f'{task_id}.scheduler.jsonl'
    log.parent.mkdir(parents=True, exist_ok=True)
    started, outcome, calls = clock(), 'error', {}
    try:
        with log.open('a', encoding='utf-8') as out:
            def emit(payload):
                out.write(json.dumps({'t': clock(), **payload}, ensure_ascii=False, default=str) + '\n')
                out.flush()
            emit({'event': 'turn.start', 'node_id': node_id, 'attempt': attempt, 'model': params['codex_model']})
            async for chunk in stream(request):
                payload = getattr(chunk, 'payload', chunk)
                payload = payload if isinstance(payload, dict) else {'raw': str(payload)}
                emit(payload)
                kind = payload.get('event_type', payload.get('event'))
                if kind == 'chat.tool_call':
                    name = payload.get('tool_call', {}).get('name', 'unknown')
                    calls[name] = calls.get(name, 0) + 1
                if kind in {'chat.error', 'error'}:
                    outcome = 'stream_error'
            emit({'event': 'turn.end', 'node_id': node_id})
            outcome = 'ok' if outcome != 'stream_error' else 'error'
    finally:
        telemetry_emit(Path(home).resolve(), 'scheduler.turn', task_id, node_id=node_id, attempt=attempt,
                       duration_ms=(clock() - started) * 1000, tool_calls=calls, outcome=outcome,
                       model=params['codex_model'])
        if live is not None:
            from jiuwenswarm.server.runtime.codex_subscription.service import get_service
            await get_service().transport.close()
    return outcome


GRACE_S = 60  # the process deadline beyond the turn deadline (start-up and transport shutdown)


def turn_seconds(budget_s=None):
    """(turn deadline, process deadline) in seconds, both inside ``budget_s`` when the run has a budget."""
    if budget_s is None:
        return TURN_TIMEOUT_S, TURN_TIMEOUT_S + GRACE_S
    budget_s = max(1.0, float(budget_s))
    grace = min(GRACE_S, budget_s / 4)
    turn_s = max(1.0, min(TURN_TIMEOUT_S, budget_s - grace))
    return turn_s, min(budget_s, turn_s + grace)


def _command(home, task_id, node_id, attempt, turn, timeout, mode, check_id):
    missing = unavailable(home, task_id)
    if missing:
        print('scheduler agent not available: ' + '; '.join(missing), file=sys.stderr)
        return None
    turn_s, process_s = turn_seconds(timeout)
    argv = [sys.executable, '-m', 'jiuwenswarm.factory.scheduler_agent', '--home', str(home), '--task', task_id,
            '--node', node_id, '--attempt', str(attempt), '--timeout', str(turn_s), '--mode', mode]
    if check_id:
        argv += ['--check', check_id]
    env = {k: v for k, v in os.environ.items() if not k.startswith('JIUWENSWARM_') and k != 'FACTORY_SCHEDULER_TURN'}
    if turn:
        env['FACTORY_SCHEDULER_TURN'] = turn
    # The child drops JIUWENSWARM_* (its own transport settings), so it gets the sign-in this check found by path.
    env[LOGIN_ENV] = str(login(home, task_id))
    env['PYTHONPATH'] = os.pathsep.join(dict.fromkeys([str(ROOT), *filter(None, os.environ.get('PYTHONPATH', '').split(os.pathsep))]))
    return argv, env, process_s


def run_subprocess(home, task_id, node_id, attempt=1, *, turn=None, timeout=None, mode='finalize', check_id=None):
    """Run one scheduler turn in its own process using the host-issued token and deadline."""
    command = _command(home, task_id, node_id, attempt, turn, timeout, mode, check_id)
    if command is None:
        return UNAVAILABLE
    argv, env, process_s = command
    try:
        return subprocess.run(argv, env=env, timeout=process_s).returncode
    except subprocess.TimeoutExpired:
        return 124


async def async_subprocess(home, task_id, node_id, attempt=1, *, turn=None, timeout=None, mode='finalize', check_id=None):
    """Schedule one subprocess and reap it when the parallel run ends."""
    command = _command(home, task_id, node_id, attempt, turn, timeout, mode, check_id)
    if command is None:
        return UNAVAILABLE
    argv, env, process_s = command
    process = await asyncio.create_subprocess_exec(*argv, env=env)
    try:
        return await asyncio.wait_for(process.wait(), timeout=process_s)
    except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
        if process.returncode is None:
            process.kill()
        await process.wait()
        if isinstance(exc, asyncio.CancelledError):
            raise
        return 124


def main(argv=None):
    parser = argparse.ArgumentParser(description='Finalize one preliminary node contract with the scheduler agent.')
    parser.add_argument('--home', required=True)
    parser.add_argument('--task', required=True)
    parser.add_argument('--node', required=True)
    parser.add_argument('--attempt', type=int, default=1)
    parser.add_argument('--mode', choices=('finalize', 'revise'), default='finalize')
    parser.add_argument('--check', help='the failed node check of a revise turn')
    parser.add_argument('--model', help=f'Codex model (default FACTORY_SCHEDULER_MODEL or {DEFAULT_MODEL})')
    parser.add_argument('--timeout', type=float, default=TURN_TIMEOUT_S, help='turn deadline in seconds')
    args = parser.parse_args(argv)
    os.environ['FACTORY_SCHEDULER_NODE_ID'] = args.node
    configure(args.home, args.task)

    async def bounded():
        return await asyncio.wait_for(turn(args.home, args.task, args.node, args.attempt, model=args.model,
                                           mode=args.mode, check_id=args.check),
                                      min(TURN_TIMEOUT_S, max(1.0, args.timeout)))
    try:
        outcome = asyncio.run(bounded())
    except asyncio.TimeoutError:
        outcome = 'timeout'
    print(json.dumps({'node_id': args.node, 'outcome': outcome}))
    return 0 if outcome == 'ok' else 124 if outcome == 'timeout' else 1


if __name__ == '__main__':
    raise SystemExit(main())
