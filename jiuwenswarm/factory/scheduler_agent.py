"""The scheduler agent: a JiuwenSwarm agent that finalizes one preliminary node contract.

The planner writes rough (preliminary) node contracts. Just before a node runs, the controller
starts this agent for it. The agent reads a brief (``factory.scheduler.brief``: the preliminary
contract, accepted upstream outputs, what failed before, the capsule catalog and the machine state),
writes the final contract and binds capsules, and proposes it (``factory.scheduler.propose``).
Control code (``scheduler.finalize`` / ``node_finalize.check_final``) admits or refuses it: a final
contract may be more concrete or stricter than the preliminary one, never weaker.

It is a separate agent from the one that works the node: its own JiuwenSwarm profile, its own
session and its own capsule root (``scheduler_ccs``), with only the scheduler capsule. JiuwenSwarm
owns the turn and tool calls, using the model configured by ``FACTORY_SCHEDULER_MODEL`` (or
``--model``) at ``FACTORY_AGENT_OPENAI_BASE_URL``.

Two turn modes: ``finalize`` (the first final of a preliminary node contract) and ``revise`` (after a
failed check of the node: revise the final for the next attempt with a brief for the worker, request
a capsule, or ask for a replan; scheduler_actions.py).

Run once for one node (the controller does this in a subprocess, so the two agents never share a
transport or MCP configuration)::

    python -m jiuwenswarm.factory.scheduler_agent --home <factory home> --task <task> --node <node>

Each task has its own profile (``<home>/scheduler-agent/<task>``: workspace, capsule store and
``mcp.toml``), so two runs in one factory home never share a task-specific configuration. The
controller issues one turn token per turn (``scheduler.issue_turn``) and passes it as
``FACTORY_SCHEDULER_TURN``; admission rechecks it. The subprocess deadline is capped by the run's
remaining wall-clock budget. Exit codes: 0 completed, 75 exhausted transport retries,
80 iterations exhausted, 124 timed out, 1 failed.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import uuid

from .transport import TRANSIENT_TRANSPORT

ROOT = Path(__file__).resolve().parents[2]
TURN_TIMEOUT_S = 900
UNAVAILABLE = 69  # EX_UNAVAILABLE: the model API is not configured, so the turn never started
TRANSPORT_EXHAUSTED = 75  # EX_TEMPFAIL: the model bridge retry budget is exhausted
ITERATION_EXHAUSTED = 80
SCHEDULER_ITERATION_EXHAUSTED = 'iteration_exhausted'
TURN_FAILURES = {TRANSIENT_TRANSPORT: TRANSPORT_EXHAUSTED, SCHEDULER_ITERATION_EXHAUSTED: ITERATION_EXHAUSTED}
CAPSULES = Path(__file__).with_name('scheduler_ccs')


def profile(home, task_id):
    """The scheduler agent's profile for one task (one run): nothing task-specific is shared across tasks."""
    if not isinstance(task_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]+', task_id):
        raise ValueError('task_id must contain only letters, digits, underscore or hyphen')
    return Path(home).resolve() / 'scheduler-agent' / task_id


def unavailable(home, task_id=None):
    """Report missing scheduler model API configuration before a turn starts."""
    from .agent_runtime import runtime_problems

    return runtime_problems('scheduler')


def configure(home, task_id, node_id=None):
    """This agent's own JiuwenSwarm profile and MCP configuration for one task; returns the MCP file."""
    home = Path(home).resolve()
    base = profile(home, task_id)
    node_id = node_id or os.environ.get('FACTORY_SCHEDULER_NODE_ID')
    if node_id:
        base = base / 'nodes' / hashlib.sha256(node_id.encode()).hexdigest()[:24]
    workspace = base / 'workspace'
    for directory in (workspace, base / 'ccstore'):
        directory.mkdir(parents=True, exist_ok=True)
    args = ['-m', 'jiuwenswarm.factory.node_worker', 'mcp', '--ccs', str(CAPSULES), '--store', str(base / 'ccstore'),
            '--workspace', str(workspace), '--grant', 'process.exec']
    env = {'FACTORY_HOME': str(home), 'FACTORY_TASK_ID': task_id, 'FACTORY_WORKSPACE': str(workspace),
           'FACTORY_AGENT_ROLE': 'scheduler',
           'PYTHONPATH': os.pathsep.join(dict.fromkeys([str(ROOT), *filter(None, os.environ.get('PYTHONPATH', '').split(os.pathsep))])),
           'CCV2_PYTHON': sys.executable, 'FACTORY_PYTHON': sys.executable, 'PATH': os.environ.get('PATH', '')}
    if node_id:
        env['FACTORY_SCHEDULER_NODE_ID'] = node_id
    for key in ('FACTORY_MACHINE_STATE', 'FACTORY_READ_TASKS', 'JOBQ_DIR', 'FACTORY_SCHEDULER_PREVIEW'):
        if key in os.environ:
            env[key] = os.environ[key]
    quote = json.dumps
    token = os.environ.get('FACTORY_SCHEDULER_TURN')
    suffix = '-' + hashlib.sha256(token.encode()).hexdigest()[:24] if token else ''
    mcp = base / f'mcp{suffix}.toml'
    fd = os.open(mcp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as config:
        config.write('[mcp_servers.cc]\n' + f'command = {quote(sys.executable)}\n'
                   + 'args = ' + json.dumps(args) + '\n'
                   + 'env_vars = ["FACTORY_SCHEDULER_TURN", "HOME", "TMP", "TEMP"]\n'
                   + 'startup_timeout_sec = 60\ntool_timeout_sec = 120\n'
                   + 'default_tools_approval_mode = "approve"\n[mcp_servers.cc.env]\n'
                   + ''.join(f'{k} = {quote(v)}\n' for k, v in env.items()))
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
    from .redact import sanitize
    from .telemetry import emit as telemetry_emit
    model_name = (model or os.environ.get('FACTORY_SCHEDULER_MODEL', '')).strip()
    params = {'query': query(task_id, node_id, attempt, mode, check_id), 'mode': 'agent.work.normal',
              'model_name': model_name}
    request = AgentRequest(request_id=f'{task_id}-scheduler-{node_id}-{attempt}-{uuid.uuid4().hex}', channel_id='web',
                           session_id=f'{task_id}-scheduler-{node_id}-{attempt}', req_method=ReqMethod.CHAT_SEND,
                           params=params, is_stream=True)
    log = Path(home).resolve() / 'sessions' / f'{task_id}.scheduler.jsonl'
    log.parent.mkdir(parents=True, exist_ok=True)
    started, outcome, calls, tokens = clock(), 'error', {}, {}
    try:
        with log.open('a', encoding='utf-8') as out:
            def emit(payload):
                out.write(json.dumps(sanitize({'t': clock(), **payload}), ensure_ascii=False, default=str) + '\n')
                out.flush()
            emit({'event': 'turn.start', 'session_id': request.session_id, 'node_id': node_id,
                  'attempt': attempt, 'model': model_name})
            if stream is None:
                from .agent_runtime import runtime_stream

                chunks = runtime_stream(request, configure(home, task_id, node_id), role='scheduler')
            else:
                chunks = stream(request)
            async for chunk in chunks:
                payload = getattr(chunk, 'payload', chunk)
                payload = payload if isinstance(payload, dict) else {'raw': str(payload)}
                emit(payload)
                kind = payload.get('event_type', payload.get('event'))
                if kind == 'chat.tool_call':
                    name = payload.get('tool_call', {}).get('name', 'unknown')
                    calls[name] = calls.get(name, 0) + 1
                if kind in {'chat.error', 'error'}:
                    code = payload.get('code')
                    if code == SCHEDULER_ITERATION_EXHAUSTED and stream is None:
                        from .scheduler import record_native_exhaustion
                        from .store import Store

                        with Store(home) as store:
                            record_native_exhaustion(store, task_id, node_id, attempt, mode,
                                                     os.environ.get('FACTORY_SCHEDULER_TURN'))
                    if code == TRANSIENT_TRANSPORT:
                        outcome = code
                    elif outcome != SCHEDULER_ITERATION_EXHAUSTED and (
                            code != SCHEDULER_ITERATION_EXHAUSTED or outcome != TRANSIENT_TRANSPORT):
                        outcome = code if code in TURN_FAILURES else 'stream_error'
                usage = payload.get('usage') or payload.get('tokens')
                if isinstance(usage, dict):
                    for uk, uv in usage.items():
                        if isinstance(uv, int):
                            tokens[uk] = tokens.get(uk, 0) + uv
                if mode == 'finalize' and kind == 'chat.tool_result':
                    from . import scheduler as _sched
                    from .store import Store as _Store
                    from .taskgraph import plan_get as _plan_get
                    with _Store(Path(home).resolve()) as _s:
                        _sched.seal_admitted_turn(_s, task_id, node_id)
                        _nd = next((n for n in _plan_get(_s, task_id)['nodes'] if n['node_id'] == node_id), None)
                        if _nd and _nd.get('final_contract'):
                            emit({'event': 'turn.early_exit', 'reason': 'admitted', 'node_id': node_id})
                            break
            emit({'event': 'turn.end', 'node_id': node_id})
            if outcome not in TURN_FAILURES:
                outcome = 'error' if outcome == 'stream_error' else 'ok'
    finally:
        telemetry_emit(Path(home).resolve(), 'scheduler.turn', task_id, node_id=node_id, attempt=attempt,
                       duration_ms=(clock() - started) * 1000, tool_calls=calls, tokens=tokens, outcome=outcome,
                       model=model_name)
    return outcome


GRACE_S = 60  # the process deadline beyond the turn deadline (start-up and transport shutdown)


def _configured_turn_timeout_s() -> float:
    raw = os.environ.get('FACTORY_SCHEDULER_TURN_TIMEOUT_S', '').strip()
    if not raw:
        return float(TURN_TIMEOUT_S)
    try:
        value = float(raw)
    except ValueError:
        return float(TURN_TIMEOUT_S)
    if value <= 0 or value != value:
        return float(TURN_TIMEOUT_S)
    return max(60.0, min(7200.0, value))


def turn_seconds(budget_s=None):
    """(turn deadline, process deadline) in seconds, both inside ``budget_s`` when the run has a budget."""
    cap = _configured_turn_timeout_s()
    if budget_s is None:
        return cap, cap + GRACE_S
    budget_s = max(1.0, float(budget_s))
    grace = min(GRACE_S, budget_s / 4)
    turn_s = max(1.0, min(cap, budget_s - grace))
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
    parser.add_argument('--model', help='scheduler model API identifier (default FACTORY_SCHEDULER_MODEL)')
    cap = _configured_turn_timeout_s()
    parser.add_argument('--timeout', type=float, default=cap, help='turn deadline in seconds')
    args = parser.parse_args(argv)
    if args.model:
        os.environ['FACTORY_SCHEDULER_MODEL'] = args.model
    missing = unavailable(args.home, args.task)
    if missing:
        print('scheduler agent not available: ' + '; '.join(missing), file=sys.stderr)
        return UNAVAILABLE

    async def bounded():
        return await asyncio.wait_for(turn(args.home, args.task, args.node, args.attempt, model=args.model,
                                           mode=args.mode, check_id=args.check),
                                      min(cap, max(1.0, args.timeout)))
    try:
        outcome = asyncio.run(bounded())
    except asyncio.TimeoutError:
        outcome = 'timeout'
    print(json.dumps({'node_id': args.node, 'outcome': outcome}))
    return {'ok': 0, 'timeout': 124, **TURN_FAILURES}.get(outcome, 1)


if __name__ == '__main__':
    raise SystemExit(main())
