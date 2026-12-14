"""Native factory CLI. Service imports are lazy; help and status stay offline."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys

from .migration import check_legacy_config_or_exit


def _governed_worker_preflight(*, model=None):
    from .controller import WorkerPreflightFailed
    from .operator_preflight import CONTROLLER_ROLES, preflight_failures, worker_preflight

    env = dict(os.environ, FACTORY_ACTOR_MODEL=model) if model else os.environ
    if failures := preflight_failures(worker_preflight(CONTROLLER_ROLES, environ=env)):
        raise WorkerPreflightFailed(f'Factory worker preflight failed: {failures}')


def format_status(value, plain=False, evidence=None):
    from .story import duration, evaluation_summary, paint, replay_origin, wrap
    import time
    decision = value.get('latest_decision') or {}
    used = value.get('budget_used', {})
    task = (evidence or {}).get('tasks', [{}])[0]
    limit = task.get('budget', value.get('budget', {}))
    lines = wrap(f"Task: {value['task_id']} · {value.get('outcome') or 'in progress'} · rev {decision.get('rev', 0)}")
    lines += wrap(f"Budget: {used.get('turns', 0)}/{limit.get('max_turns', '?')} turns · "
                  f"{duration(used.get('wall_clock_s', 0))}/{duration(limit['wall_clock_s']) if 'wall_clock_s' in limit else '?'}")
    lines += _operator_lines(value)
    action = decision.get('action', {})
    def compact(text):
        parts = wrap(text, '  ')
        if len(parts) > 3:
            return parts[:2] + [parts[2][:98] + ' …']
        return parts
    lines += ['Now']
    lines += compact(f"{action.get('type', 'awaiting decision')}: " +
                  str(action.get('next_bounded_operation', '')))
    lines += compact(decision.get('reason_for_change', ''))
    lines += ['Jobs']
    jobs = value.get('active_jobs', [])
    for job in jobs[:5]:
        history = job.get('history', [])
        since = job.get('started') or (history[0].get('created') if history else time.time())
        origin = replay_origin((job.get('request') or {}).get('replayed_from'))
        kind = 'replay verification' if origin else job.get('kind', '?')
        source = f' · source {origin}' if origin else ''
        lines += wrap(f"{kind} · {job.get('state', '?')} · age {duration(time.time() - since)}{source}", '  ')
    if len(jobs) > 5:
        lines += [f'  +{len(jobs) - 5} more jobs']
    if not jobs:
        lines += ['  idle']
    artifacts = value.get('artifacts', [])
    lines += ['Evidence']
    if evidence:
        counts = ', '.join(f'{k} {len(v)}' for k, v in evidence.items()
                           if isinstance(v, list) and k != 'events')
    else:
        counts = f"artifacts {len(artifacts)}, evaluations {len(value.get('evaluations', []))}"
    lines += wrap(counts + f" · {sum(a.get('size', 0) for a in artifacts)} bytes", '  ')
    lines += ['Last evaluation']
    evaluations = value.get('evaluations', [])
    lines += wrap(evaluation_summary(max(evaluations, key=lambda e: e.get('created', 0)))
                  if evaluations else 'none', '  ')
    lines += wrap('Readiness: ' + ' · '.join(f"{'✓' if ready else '✗'} {key}"
                  for key, ready in value.get('readiness', {}).items()))
    return '\n'.join(paint(line, plain) for line in lines)


def readonly_status(data, *, home=None):
    """Build status from a snapshot, reading the operator inbox when a factory home is supplied."""
    from .story import ACTIVE
    from .run_pause import ACTOR_UNAVAILABLE
    import time
    task = data['tasks'][0]
    state = data['_meta'].get('controller_state', {})
    unworked = {row['values']['turn'] for row in data.get('observations', [])
                if row.get('kind') == ACTOR_UNAVAILABLE and row.get('host_run')}
    latest = max(data.get('decisions', []), key=lambda d: d['rev'], default=None)
    active = [a for a in data.get('attempts', []) if a['state'] in ACTIVE]
    return dict(task_id=task['task_id'], objective=task['objective'],
                outcome=state.get('outcome'), latest_decision=latest, active_jobs=active,
                artifacts=[{k: a[k] for k in ('artifact_id', 'media_type', 'size')}
                           for a in data.get('artifacts', [])], evaluations=data.get('evaluations', []),
                readiness=dict(decision_published=latest is not None, jobs_idle=not active,
                               evaluations_present=bool(data.get('evaluations'))),
                budget_used=dict(turns=state.get('turns', 0) - len(unworked), wall_clock_s=state['active_s'] if 'active_s' in state else max(0,
                    (state.get('finished') or time.time()) - state['started']) if state.get('started') is not None else 0),
                pending_attempts=state.get('pending_attempts', []), pending_questions=state.get('pending_questions', []),
                stop_reason=state.get('stop_reason'), **_operator_view(data, state, home))


def _operator_view(data, state, home):
    from .operator_notes import pending_summary
    from .run_pause import KIND, current_in
    task_id = data['tasks'][0]['task_id']
    pause = current_in(data)
    pause_count = sum(r.get('kind') == KIND and r.get('task_id', task_id) == task_id
                      for r in data.get('observations', []))
    held = {}
    try:
        from .taskgraph import from_records
        held = {n['node_id']: n['hold'] for n in from_records(data)['nodes'] if n.get('hold')}
    except Exception:  # noqa: BLE001 - a task without a plan holds nothing
        pass
    return dict(paused=None if pause is None else {k: pause.get(k) for k in ('reason', 'by', 'at', 'cancel_jobs', 'obs_id')},
                held_nodes=held, pause_records=pause_count,
                pending_operator_notes=pending_summary(home, task_id, state) if home is not None else [])


def _operator_lines(value):
    from .story import wrap
    lines = []
    pause = value.get('paused')
    if pause:
        import time
        lines += wrap(f"PAUSED by {pause['by']} at {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(pause['at']))}: "
                      f"{pause['reason']} (resume: jiuwenswarm-factory resume {value['task_id']} \"<reason>\")")
    elif value.get('outcome') == 'paused' and value.get('stop_reason'):
        lines += wrap('Stopped: ' + value['stop_reason'])
    for node_id, reason in (value.get('held_nodes') or {}).items():
        lines += wrap(f'Held: {node_id} ({reason})', '  ')
    notes = value.get('pending_operator_notes') or []
    if notes:
        lines += wrap(f'Operator notes waiting for the agent: {len(notes)}', '  ')
    return lines


async def auth(command, home):
    from pathlib import Path

    from .controller import scrub
    from jiuwenswarm.server.runtime.codex_subscription.service import SubscriptionService

    service = SubscriptionService(Path(home).expanduser() / 'agent-data' / 'subscription')
    try:
        if command == 'login':
            started = await service.login()
            # Sign-in URL is intentionally shown; no auth tokens are printed.
            print('Open this URL to sign in:\n' + started['auth_url'], flush=True)
            for _ in range(180):
                await asyncio.sleep(2)
                result = await service.status()
                if result.get('state') not in {'signing_in', 'signed_out'}:
                    break
            else:
                raise ValueError('Timed out waiting for sign-in')
        else:
            result = await service.status()
        print(json.dumps(scrub(result), indent=2))
    finally:
        await service.transport.close()


def ask_task(args, home):
    """Build an operator task from a template plus a plain-language instruction; save it under home/tasks."""
    from datetime import datetime, timezone
    from pathlib import Path
    template = Path(args.template) if args.template else Path(__file__).with_name('tasks') / 'direct.json'
    task = json.loads(template.read_text(encoding='utf-8'))
    stamp = datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')  # branch names must be lowercase
    task['objective'] = args.instruction.strip()
    if not task['objective']:
        raise ValueError('instruction must not be empty')
    task['source']['branch'] = args.branch or f'direct-{stamp}'
    if args.max_turns:
        task['budget']['max_turns'] = args.max_turns
    if args.wall_clock:
        task['budget']['wall_clock_s'] = args.wall_clock
    out = Path(home) / 'tasks' / f'ask-{stamp}.json'
    if not args.dry_run:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(task, indent=2) + '\n', encoding='utf-8')
    return out, task


def verify_plan_command(args):
    """Static checks (with --requirements) and the TLC proof of a graph.tla or format-2 contract."""
    import tempfile
    from pathlib import Path
    from .contract import load
    from .node_contract import from_contract
    from .tla_check import TlaUnavailable, check, check_graph_tla

    target_arg = Path(args.contract)
    out = Path(args.out) if args.out else Path(tempfile.mkdtemp(prefix='factory-tlc-'))
    report = {}

    if str(args.contract).endswith('.tla') and target_arg.is_file():
        from .tla_graph import parse_taskgraph_tla
        parsed = parse_taskgraph_tla(target_arg)
        if args.requirements:
            from . import plan_catalog, plan_checks, requirements as req
            requirements = req.load(args.requirements)
            problems, warnings = plan_checks.run(parsed['node_contracts'], parsed['plan'], requirements, plan_catalog.load())
            report['static'] = dict(problems=problems, warnings=warnings)
        try:
            result = check_graph_tla(target_arg, out, max_parallel=args.max_parallel, attempts=args.attempts)
        except TlaUnavailable as exc:
            print(f'Nothing proven: {exc}', file=sys.stderr)
            return 2
    else:
        contract = load(args.contract)
        document = from_contract(contract)
        if not document:
            print(f'Contract {args.contract} carries no node contracts', file=sys.stderr)
            return 2
        plan_doc = None
        requirements = None
        if args.requirements:
            from . import plan_catalog, plan_checks, requirements as req
            from .planner import contract_plan
            requirements = req.load(args.requirements)
            plan_path = target_arg.parent / 'plan.json'
            plan_doc = (
                json.loads(plan_path.read_text(encoding='utf-8'))
                if plan_path.is_file()
                else dict(contract_plan(None, None, document), planner='factory.ai_planner')
            )
            legacy_contract = (
                None if any(
                    str(note).startswith('Derived from intent.contract/2')
                    for note in ((contract.get('provenance') or {}).get('notes') or [])
                )
                else contract
            )
            problems, warnings = plan_checks.run(
                document, plan_doc, requirements, plan_catalog.load(), contract=legacy_contract,
            )
            report['static'] = dict(problems=problems, warnings=warnings)
        try:
            if requirements is not None:
                from .tla_graph import render_graph_tla
                tla_text = render_graph_tla(
                    document, requirements, plan_doc, max_parallel=args.max_parallel, attempts=args.attempts,
                )
                result = check_graph_tla(tla_text, out, max_parallel=args.max_parallel, attempts=args.attempts)
            else:
                result = check(document, out, max_parallel=args.max_parallel, attempts=args.attempts)
        except TlaUnavailable as exc:
            print(f'Nothing proven: {exc}', file=sys.stderr)
            return 2
    report['tla'] = dict(passed=result['passed'], problems=result['problems'], model=str(out),
                         runs=[{k: r.get(k) for k in ('run', 'passed', 'distinct_states', 'states_generated', 'depth', 'seconds', 'checked')}
                               for r in result['runs']],
                         execution_model={k: result['execution_model'][k] for k in ('max_parallel', 'limits', 'exclusive')})
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0 if result['passed'] and not (report.get('static') or {}).get('problems') else 1


def _lab_agent_args(argv):
    """(home, command, arguments) for `lab-agent`/`lab-server`, or None for other commands."""
    raw = list(sys.argv[1:] if argv is None else argv)
    home, index = None, 0
    while index < len(raw) and raw[index].startswith('--home'):
        if raw[index] == '--home' and index + 1 < len(raw):
            home, index = raw[index + 1], index + 2
        elif raw[index].startswith('--home='):
            home, index = raw[index].split('=', 1)[1], index + 1
        else:
            return None
    if index < len(raw) and raw[index] in {'lab-agent', 'lab-server', 'cleanup'}:
        return home, raw[index], raw[index + 1:]
    return None


def main(argv=None):
    check_legacy_config_or_exit()
    lab = _lab_agent_args(argv)
    if lab is not None:
        # The lab agent and server have their own options; argparse would swallow them as ours.
        if lab[1] == 'cleanup':
            from .cleanup import main as cleanup_main
            raise SystemExit(cleanup_main(lab[2], home=lab[0]))
        if lab[0]:
            os.environ['FACTORY_HOME'] = lab[0]
        if lab[1] == 'lab-server':
            from .lab_http import main as lab_main
        else:
            from .lab_agent import main as lab_main
        raise SystemExit(lab_main(lab[2]))
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--home', help='factory home (default FACTORY_HOME or ~/.jiuwenswarm-factory)')
    sub = parser.add_subparsers(dest='command', required=True)
    init = sub.add_parser('init', help='initialize an operator task or a stored planner run')
    init.add_argument('task_file')
    init.add_argument('--planner-run', action='store_true', help='admit the stored planner bundle at graph.json')
    for name in ('run', 'resume', 'status', 'show', 'cancel'):
        command = sub.add_parser(name)
        command.add_argument('task_id')
        if name in {'run', 'resume'}:
            command.add_argument('--grant', action='append', default=[], help='operator grant (repeatable; default none)')
        if name in {'status', 'show'}:
            command.add_argument('--json', action='store_true')
        command.add_argument('--plain', action='store_true')
        if name == 'show':
            command.add_argument('id', nargs='?', help='evidence record ID; omit to show all records')
        if name == 'resume':
            command.add_argument('reason', nargs='?', default='', help='why the run resumes (lifts an operator pause)')
            command.add_argument('--no-run', action='store_true', help='lift the pause only; do not run the controller')
    pause = sub.add_parser('pause', help='operator: pause the run; a running controller stops at its next check, jobs finish')
    pause.add_argument('task_id')
    pause.add_argument('reason')
    pause.add_argument('--cancel-jobs', action='store_true', help='also cancel the running jobs of the task')
    ask = sub.add_parser('ask', help='tell the agent what to do in plain words: create the task from a template and run it (no web frontend)')
    ask.add_argument('instruction', help='the objective, e.g. "integrate expert_fill ... build once ... screen once"')
    ask.add_argument('--template', help='task JSON supplying contract, source, resources (default: tasks/direct.json)')
    ask.add_argument('--branch', help='owned checkout branch for this task (default: direct-<UTC time>)')
    ask.add_argument('--max-turns', type=int)
    ask.add_argument('--wall-clock', type=int, help='seconds')
    ask.add_argument('--model', help='Factory actor model (overrides FACTORY_ACTOR_MODEL)')
    ask.add_argument('--grant', action='append', help='operator grant (repeatable; default: the template allowed_effects)')
    ask.add_argument('--dry-run', action='store_true', help='print the task JSON and exit')
    ask.add_argument('--plain', action='store_true')
    baseline = sub.add_parser('baseline-import', help='operator: link the existing plain-engine build into a task (no rebuild)')
    baseline.add_argument('task_id')
    baseline.add_argument('--from-task', default='operator-bare-build')
    baseline.add_argument('--attempt')
    note = sub.add_parser('note', help='operator: queue an instruction for the agent\'s next turn')
    note.add_argument('task_id')
    note.add_argument('text')
    note.add_argument('--node', help='the plan node the instruction is for (default: the whole task)')
    excuse = sub.add_parser('excuse', help='operator: an attempt failed for a host reason; it does not use its node limits')
    excuse.add_argument('task_id')
    excuse.add_argument('attempt_id')
    excuse.add_argument('reason')
    for op, text in (('hold', 'operator: pause the run at a plan node (it will not start or close until released)'),
                     ('release', 'operator: lift a hold'),
                     ('reopen', 'operator: rerun a failed or finished node and its descendants, keeping upstream outputs'),
                     ('retire', 'operator: cancel a node whose work a contract revision removed')):
        command = sub.add_parser(op, help=text)
        command.add_argument('task_id')
        command.add_argument('node_id')
        command.add_argument('reason')
    revise = sub.add_parser('revise', help='operator: apply the task contract\'s current revision to the graph in one revision '
                                           '(cancel removed nodes, add new ones, rewire pending ones)')
    revise.add_argument('task_id')
    revise.add_argument('reason')
    revise.add_argument('--contract-revision', help='activate a checked-in contract revision before changing the graph')
    revise.add_argument('--dry-run', action='store_true', help='print the planned changes and write nothing')
    revise.add_argument('--json', action='store_true')
    boundary = sub.add_parser('scheduler-boundary', help='retain the scheduler view consuming a scoped capsule call')
    boundary.add_argument('task_id')
    boundary.add_argument('node_id')
    boundary.add_argument('call_id')
    plan = sub.add_parser('plan', help='show revisable task graph and decision-linked history')
    plan.add_argument('task_id')
    plan.add_argument('--rev', type=int)
    plan.add_argument('--home', default=argparse.SUPPRESS)
    plan_format = plan.add_mutually_exclusive_group()
    plan_format.add_argument('--dot', action='store_true')
    plan_format.add_argument('--json', action='store_true')
    story = sub.add_parser('story', help='tell a task evidence story')
    story.add_argument('source')
    story.add_argument('--follow', action='store_true')
    story.add_argument('--plain', action='store_true')
    story.add_argument('--json', action='store_true')
    story.add_argument('--demo', action='store_true', help='presentation view: reasons shown, job/upload noise hidden, colour-coded claims')
    capsules = sub.add_parser('capsules', help='list factory Capability Capsules')
    capsules.add_argument('--plain', action='store_true')
    record = sub.add_parser('run-record', help='export the stored run record and its canonical SHA-256')
    record.add_argument('task_id')
    record.add_argument('--home', default=argparse.SUPPRESS)
    record.add_argument('--out', help='write the JSON to this file')
    export = sub.add_parser('export', help='export a read-only sanitized evidence bundle')
    export.add_argument('task_id')
    export.add_argument('--out', required=True)
    export.add_argument('--extra-file', action='append', default=[])
    synthesize = sub.add_parser('synthesize', help='plan an intent.contract/2 YAML task input into a checked task graph with the AI planner')
    synthesize.add_argument('requirements', help='intent.contract/2 YAML file (with --replay or --resume: a planning run directory)')
    synthesize.add_argument('--out', help='directory for planning runs (default <home>/planner)')
    synthesize.add_argument('--cc-root', help='optional extra CC Library directory containing dynamically built CCs')
    synthesize.add_argument('--replay', action='store_true', help='re-check the recorded replies of an existing run directory instead')
    synthesize.add_argument('--resume', action='store_true', help='resume an awaiting_cc planning run directory after reloading CC Library')
    resume_plan = sub.add_parser('resume-plan', help='resume an awaiting_cc planning run after the CC Library lands new capsules')
    resume_plan.add_argument('directory', help='planning run directory in awaiting_cc state')
    resume_plan.add_argument('--cc-root', help='optional extra CC Library directory containing dynamically built CCs')
    footage_cmd = sub.add_parser('footage', help='inspect or export Stage 1 + Stage 2 Decision Footage for RSI & Lab')
    footage_cmd.add_argument('target', help='planning or intent run directory (or run ID)')
    footage_cmd.add_argument('--intent-root', help='override Stage 1 intent root when stitching upstream lineage')
    footage_cmd.add_argument('--no-upstream', action='store_true', help='do not stitch linked upstream Stage 1 footage')
    footage_fmt = footage_cmd.add_mutually_exclusive_group()
    footage_fmt.add_argument('--json', action='store_true', help='print structured factory.footage-bundle/1 JSON')
    footage_fmt.add_argument('--jsonl', action='store_true', help='print newline-delimited factory.footage/1 JSONL')
    verify_plan = sub.add_parser('verify-plan', help='prove a contract\'s task graph with TLC against the factory execution model')
    verify_plan.add_argument('contract', help='contract id (jiuwenswarm/factory/contracts) or contract JSON path with node contracts')
    verify_plan.add_argument('--requirements', help='also run the static planner checks against an intent.contract/2 YAML file')
    verify_plan.add_argument('--max-parallel', type=int, help='nodes the scheduler runs at once (default FACTORY_PLANNER_MAX_PARALLEL or 4)')
    verify_plan.add_argument('--attempts', type=int, help='attempts per non-build node (default FACTORY_PLANNER_ATTEMPTS or 2)')
    verify_plan.add_argument('--out', help='directory for the TLC model and output (default: a temporary directory)')
    login = sub.add_parser('login', help='sign in under the factory data directory')
    auth_status = sub.add_parser('auth-status', help='show factory account status without tokens')
    telemetry = sub.add_parser('telemetry', help='summarize capsule and controller telemetry')
    telemetry.add_argument('task_id', nargs='?')
    telemetry.add_argument('--json', action='store_true')
    telemetry.add_argument('--since')
    lab_agent = sub.add_parser('lab-agent', help='work lab requests from the lab mailbox as a lab agent (see lab-agent --help)',
                               add_help=False)
    lab_agent.add_argument('lab_args', nargs=argparse.REMAINDER)
    lab_server = sub.add_parser('lab-server', help='serve the lab mailbox over HTTP for a lab on another machine (see lab-server --help)',
                                add_help=False)
    lab_server.add_argument('lab_args', nargs=argparse.REMAINDER)
    cleanup = sub.add_parser('cleanup', help='remove what finished factory work left behind; dry run unless --apply '
                                             '(see cleanup --help)', add_help=False)
    cleanup.add_argument('cleanup_args', nargs=argparse.REMAINDER)
    monitor = sub.add_parser('monitor', help='serve the read-only live factory monitor')
    monitor.add_argument('--port', type=int, default=8787)
    monitor.add_argument('--bind', default='127.0.0.1')
    for command in (login, auth_status, telemetry, monitor):
        command.add_argument('--home', default=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.command == 'telemetry':
        from .telemetry import show
        show(args.home, args.task_id, args.since, args.json)
        return
    if args.command == 'footage':
        from .ai_planner import main_footage
        try:
            raise SystemExit(main_footage(
                args.target,
                intent_root=args.intent_root,
                include_upstream=not args.no_upstream,
                as_json=args.json,
                as_jsonl=args.jsonl,
            ))
        except (ValueError, OSError) as exc:
            print(str(exc), file=sys.stderr)
            raise SystemExit(2) from None
    if args.command == 'monitor':
        from .monitor import serve
        serve(args.home, args.bind, args.port)
        return
    if args.command == 'export':
        from .export import main as export_main
        export_main([args.task_id, '--out', args.out] + (['--home', args.home] if args.home else [])
                    + [arg for path in args.extra_file for arg in ('--extra-file', path)])
        return
    if args.command in {'story', 'capsules', 'status', 'plan', 'run-record'}:
        from .store import FactoryError
        import sqlite3
        try:
            if args.command == 'run-record':
                from pathlib import Path
                from .controller import factory_home
                from .release import canonical, digest_of
                from .run_record import run_record
                from .store import Store
                home = Path(args.home or factory_home()).expanduser()
                if not (home / 'factory.sqlite').is_file():
                    raise ValueError(f'No factory.sqlite in {home}')
                with Store(home) as store:
                    document = run_record(store, args.task_id)
                output = canonical(dict(record=document, sha256=digest_of(document)))
                if args.out:
                    Path(args.out).write_text(output + '\n', encoding='utf-8')
                else:
                    print(output)
            elif args.command == 'plan':
                from .story import load_source
                from .taskgraph import from_records, render_text, to_dot, to_json
                from .redact import sanitize
                graph = sanitize(from_records(load_source(args.task_id, args.home), args.rev))
                print(json.dumps(to_json(graph), indent=2) if args.json else
                      to_dot(graph) if args.dot else render_text(graph))
            elif args.command == 'story':
                from .story import show_story
                show_story(args.source, args.home, args.plain, args.json, args.follow, demo=args.demo)
            elif args.command == 'capsules':
                from .capsules import capsule_rows, format_capsules
                print(format_capsules(capsule_rows(), args.plain))
            else:
                from pathlib import Path
                from .controller import factory_home, scrub
                from .story import load_source
                home = Path(args.home).expanduser() if args.home else factory_home()
                data = load_source(args.task_id, home)
                inbox_home = None if Path(args.task_id).expanduser().is_dir() else home
                result = scrub(readonly_status(data, home=inbox_home))
                print(json.dumps(result, indent=2) if args.json else format_status(result, args.plain, scrub(data)))
        except KeyboardInterrupt:
            raise SystemExit(130) from None
        except (FactoryError, ValueError, OSError, sqlite3.Error) as exc:
            print(str(exc), file=sys.stderr)
            raise SystemExit(2) from None
        return
    from .controller import Controller, WorkerPreflightFailed, factory_home, scrub
    from .store import FactoryError
    home = args.home or factory_home()
    controller = None
    try:
        if args.command in {'login', 'auth-status'}:
            asyncio.run(auth(args.command, home))
            return
        if args.command == 'verify-plan':
            raise SystemExit(verify_plan_command(args))
        if args.command == 'synthesize':
            from .ai_planner import main_resume, main_synthesize, replay
            if args.replay:
                verdicts = replay(args.requirements)
                print(json.dumps(verdicts, indent=2))
                raise SystemExit(0 if all(v['same'] and v.get('same_graph', True) for v in verdicts) else 1)
            if args.resume:
                directory, status = main_resume(args.requirements, home, cc_root=args.cc_root)
            else:
                directory, status = main_synthesize(args.requirements, args.out, home, cc_root=args.cc_root)
            print(json.dumps(dict(run=str(directory), **{k: status.get(k) for k in ('state', 'round', 'nodes', 'cc_request_id', 'missing_capabilities', 'error', 'warnings')}),
                             indent=2, ensure_ascii=False))
            if status['state'] == 'succeeded' and (directory / 'task.json').is_file():
                print(f'deliverable: {directory / "graph.json"} · seed it with: jiuwenswarm-factory init --planner-run {directory / "graph.json"}')
            raise SystemExit(0 if status['state'] in {'succeeded', 'awaiting_cc'} else 1)
        if args.command == 'resume-plan':
            from .ai_planner import main_resume
            directory, status = main_resume(args.directory, home, cc_root=args.cc_root)
            print(json.dumps(dict(run=str(directory), **{k: status.get(k) for k in ('state', 'round', 'nodes', 'cc_request_id', 'missing_capabilities', 'error', 'warnings')}),
                             indent=2, ensure_ascii=False))
            if status['state'] == 'succeeded' and (directory / 'task.json').is_file():
                print(f'deliverable: {directory / "graph.json"} · seed it with: jiuwenswarm-factory init --planner-run {directory / "graph.json"}')
            raise SystemExit(0 if status['state'] in {'succeeded', 'awaiting_cc'} else 1)
        if args.command == 'ask':
            from .operator_preflight import LAUNCH_ENVIRONMENT

            if not args.dry_run and os.environ.get(LAUNCH_ENVIRONMENT) == 'bluezone-worker':
                _governed_worker_preflight(model=args.model)
            task_file, task = ask_task(args, home)
            if args.dry_run:
                print(json.dumps(task, indent=2))
                return
            if args.model:
                os.environ['FACTORY_ACTOR_MODEL'] = args.model
            controller = Controller(home, grants=args.grant or task['allowed_effects'])
            task_id = controller.init_task(task_file)
            print(f'task {task_id} · branch {task["source"]["branch"]} · follow with: jiuwenswarm-factory story {task_id} --follow --demo',
                  flush=True)
            result = asyncio.run(controller.run(task_id))
            print(format_status(scrub(result), args.plain, controller._snapshot(task_id)))
            return
        if args.command == 'init':
            from pathlib import Path
            task_file = Path(args.task_file).expanduser()
            if args.planner_run or (task_file.name == 'task.json' and (task_file.parent / 'plan-record.json').is_file()):
                graph_file = task_file if args.planner_run else task_file.with_name('graph.json')
                from jiuwenswarm import production_studio_client
                policy = production_studio_client.settings()
                if policy is not None:
                    handoff = production_studio_client.request(policy['socket'], 'scheduler/init', {
                        'plan_graph_path': str(graph_file.resolve(strict=True)), 'mode': 'live',
                    })
                    print(f"Studio run {handoff['run_id']} in {handoff['factory_home']}", file=sys.stderr)
                    print(handoff['task_id'])
                    return
                from .scheduler_handoff import ingest_graph_for_scheduler
                print(ingest_graph_for_scheduler(graph_file, home, mode='live')['task_id'])
                return
        controller = Controller(home, grants=getattr(args, 'grant', []))
        if args.command == 'init':
            print(controller.init_task(args.task_file))
        elif args.command == 'scheduler-boundary':
            from .run_record import retain_component_boundary
            print(json.dumps(retain_component_boundary(controller.store, args.task_id, node_id=args.node_id,
                                                      call_id=args.call_id)))
        elif args.command == 'pause':
            print(json.dumps(scrub(controller.pause(args.task_id, args.reason, cancel_jobs=args.cancel_jobs)), indent=2))
        elif args.command == 'resume' and args.no_run:
            lifted = controller.lift_pause(args.task_id, args.reason)
            print(json.dumps(scrub(lifted), indent=2) if lifted else f'{args.task_id} is not paused')
        elif args.command in {'run', 'resume'}:
            from .operator_preflight import LAUNCH_ENVIRONMENT
            if os.environ.get(LAUNCH_ENVIRONMENT) == 'bluezone-worker':
                result = asyncio.run(controller.run(
                    args.task_id,
                    resume_reason=args.reason if args.command == 'resume' else None,
                    worker_preflight=_governed_worker_preflight,
                ))
            else:
                if args.command == 'resume':
                    controller.lift_pause(args.task_id, args.reason)
                result = asyncio.run(getattr(controller, args.command)(args.task_id))
            print(format_status(scrub(result), args.plain, controller._snapshot(args.task_id)))
        elif args.command == 'note':
            controller.add_note(args.task_id, args.text, node_id=args.node)
        elif args.command == 'excuse':
            from .scheduler import excuse
            print(json.dumps(excuse(controller.store, args.task_id, args.attempt_id, args.reason), indent=2))
        elif args.command in {'hold', 'release', 'reopen', 'retire'}:
            from .taskgraph import render_text
            print(render_text(controller.operator(args.task_id, args.command, args.node_id, args.reason)))
        elif args.command == 'revise':
            from .taskgraph import format_revise, render_text
            result = controller.revise(args.task_id, args.reason, dry_run=args.dry_run,
                                       contract_revision=args.contract_revision)
            if args.json:
                print(json.dumps(scrub({k: v for k, v in result.items() if k != 'graph'}), indent=2))
            else:
                print(format_revise(result))
                if result['changes']:
                    print(render_text(result['graph']))
        elif args.command == 'baseline-import':
            print(json.dumps(controller.import_baseline(args.task_id, args.from_task, args.attempt), indent=2))
        elif args.command == 'show':
            result = (controller.store.read(args.task_id, args.id) if args.id
                      else controller.store.dump(args.task_id))
            print(json.dumps(scrub(result), indent=2, ensure_ascii=False))
        elif args.command == 'cancel':
            print(json.dumps(scrub(controller.cancel(args.task_id)), indent=2))
    except KeyboardInterrupt:
        raise SystemExit(130) from None
    except WorkerPreflightFailed as exc:
        print(scrub(str(exc)), file=sys.stderr)
        raise SystemExit(69) from None
    except (FactoryError, ValueError, OSError) as exc:
        print(scrub(str(exc)), file=sys.stderr)
        raise SystemExit(2) from None
    finally:
        if controller:
            controller.store.close()


if __name__ == '__main__':
    main()
