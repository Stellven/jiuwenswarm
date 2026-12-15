#!/usr/bin/env python3
"""Smoke test of the factory scheduler, end to end, in a scratch FACTORY_HOME.

No model calls (fake scheduler runners and a scripted worker), no model loaded, no GPU, no network. Prints a short
step log and exits 0 only when every step behaved as expected.

  1. finalize -> dispatch -> pass   a preliminary node waits; a weaker final is refused; the stricter one is admitted;
                                    the node dispatches and is checked only after that; a passing check closes it
  2. fix -> revise -> pass          two bound capsules sign off after an actor fix, then a failed node verdict
                                    triggers a revised final; the rerun closes
  3. seams                          a cc_request holds the node (no CC factory: recorded); a replan_request pauses
                                    the run (no replanner: recorded)
  4. check retry                    a reviewer outage recovers under the same final
  5. operator capsule dispatch      the run pauses on the requested capsule id
  6. pinned settings                resize the actor's buffer to fit the admitted capsule checker setting
  7. parallel                       max_nodes=2: two independent nodes overlap; a cross-node submission is refused
  8. parallel + preliminary         max_nodes=2: the scheduler finalizes two preliminary nodes in overlapping turns;
                                    each worker starts only under its own admitted final
  (+) the real example contract muse-2bit-demo-r8 initializes and briefs the scheduler

Usage (from the repo root): python scripts/factory/smoke_scheduler.py [--keep]
"""
import asyncio
import contextlib
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from unittest.mock import patch
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

STAR = REPO / 'jiuwenswarm/factory/contracts/star-deepseek-v2.json'
MUSE_TASK = REPO / 'jiuwenswarm/factory/tasks/muse-2bit-demo-r8.json'
CC = 'factory.evidence'
THING_CC = 'test.build_thing'
THING_TOOL = THING_CC + '.verify'
THING_INPUT = f'ccs.{THING_CC}.checker.tools.change.verify.inputs.'


# ---- fixtures (copied from tests/factory: test_node_contracts, test_node_finalize, test_node_check*) ------------
VERIFY = '''import json, re, subprocess, sys
packet = json.load(sys.stdin)
inputs = packet["inputs"]
diff = open(inputs["diff_path"]).read() if inputs.get("diff_path") else subprocess.run(
    ["git", "-C", inputs["checkout"], "diff", "HEAD"], check=True, capture_output=True, text=True).stdout
ok = "BAD" not in diff
checks = [dict(name="no_bad_marker", status="pass" if ok else "fail", stage="native CC execution", detail="")]
if "block_bytes" in inputs:
    match = re.search(r"^\\+int buffer_bytes = (\\d+);", diff, re.MULTILINE)
    if not match:
        raise ValueError("The candidate diff must declare buffer_bytes")
    size = int(match.group(1))
    aligned = size % inputs["block_bytes"] == 0
    checks.append(dict(name="whole_blocks", status="pass" if aligned else "fail", stage="native CC execution",
                       detail=f'{size} bytes with {inputs["block_bytes"]}-byte blocks'))
    ok = ok and aligned
print(json.dumps(dict(outcome="ok", outputs=dict(done=ok, checks=checks))))
'''
THING = '''cc: '2'
id: test.build_thing
version: 1.0.0
materials:
  method:
    path: METHOD.md
  validation:
    path: CHECKER.md
  roles:
    path: roles.json
bindings:
  default:
    kind: native
    command: ['{python}', '{bundle}/run.py']
capabilities:
  verify:
    does: Check a thing diff.
    takes:
      checkout: text
      diff_path: {kind: text, optional: true}
      expect_range: {kind: json, optional: true}
      tolerance: {kind: json, optional: true}
      block_bytes: {kind: json, optional: true}
    gives:
      done: json
      checks: json
    needs: [python]
    changes: [workspace.read, process.exec]
'''


def review_reply(prompt, role, *, fail_node=False):
    packet = json.loads(prompt.splitlines()[-1])
    if role == 'checker':
        return dict(verdict='pass', rules=[dict(rule='fixture', status='pass', evidence='candidate diff')],
                    findings=[])
    outputs = [dict(output=key, status='pass', evidence='candidate diff') for key in packet['artifacts']]
    issues = ([dict(severity='blocker', output='change', what='The node still needs a guard comment',
                    evidence='candidate diff', likely_cause='work')] if fail_node else [])
    return dict(verdict='fail' if fail_node else 'pass', outputs=outputs, issues=issues)


class Reviewer:
    """A scripted checker and node verifier (no model)."""
    identity = 'fake-reviewer'

    def __init__(self, fail_node=False):
        self.fail_node = fail_node

    def __call__(self, prompt, *, role, workspace):
        return json.dumps(review_reply(prompt, role, fail_node=self.fail_node))


def capsule(cc, output, tools=()):
    return dict(cc=cc, outputs=[output], checker=dict(tools=list(tools)))


def tool_inputs(node):
    return node['ccs'][0]['checker']['tools'][0]['inputs']


def check_diff(checks, task, node, checkout, selector):
    return checks.start(task, node, output=selector, candidates={'change': dict(checkout=str(checkout))},
                        step_claim='Updated the candidate diff' if selector != 'node' else None,
                        background=False)


def pass_diff(checks, task, node, checkout):
    signoffs = [check_diff(checks, task, node, checkout, 'cc:' + cc) for cc in (THING_CC, CC)]
    for result in signoffs:
        expect(result['passed'], result['reason'])
    return check_diff(checks, task, node, checkout, 'node')


def git(repo, *args):
    return subprocess.run(['git', '-C', str(repo), '-c', 'user.name=t', '-c', 'user.email=t@example.invalid', *args],
                          check=True, capture_output=True, text=True).stdout.strip()


def tiny_nodes():
    return dict(format='factory.node-contracts/2', nodes=[
        dict(node_id='integrate', kind='integrate', objective='Add the thing to the checkout, off by default.',
             requirement_ids=['C3', 'gate_unset_parity'], inputs=[{'name': 'source', 'from': 'task:source'}],
             outputs=[dict(name='change', kind='diff', criteria=['Off by default.'])],
             work=dict(helpful_ccs=['test.build_thing']),
             ccs=[capsule(THING_CC, 'change', [dict(tool=THING_TOOL, outputs=['change'],
                                                     stage='native CC execution', inputs={})]),
                  capsule(CC, 'change')], verifier=dict(review=True),
             hands_to='build'),
        dict(node_id='build', kind='build', objective='Bundle the change for the lab.', predecessors=['integrate'],
             inputs=[{'name': 'change', 'from': 'integrate.change'}],
             outputs=[dict(name='sources', kind='source_bundle')], node_limits=dict(build_attempts=1),
             ccs=[capsule(CC, 'sources')], verifier=dict(review=False), hands_to='deliver'),
        dict(node_id='deliver', kind='deliver', objective='Send the build and the lab task to the lab manager.',
             requirement_ids=['A', 'C3', 'gate_unset_parity', 'client_ttft_ms'], predecessors=['build'],
             inputs=[{'name': 'sources', 'from': 'build.sources'}],
             outputs=[dict(name='lab_request', kind='lab_request')], ccs=[capsule(CC, 'lab_request')], verifier=dict(review=False),
             hands_to='lab_manager')])


def preliminary_nodes():
    nodes = tiny_nodes()
    integrate = nodes['nodes'][0]
    integrate.update(
        stage='preliminary',
        node_limits=dict(turns=20, build_attempts=3),
        authority_ceiling=dict(effects=['workspace.read', 'process.exec'], workspace='read'),
        evidence_obligations=['mandatory_checks'],
        work=dict(helpful_ccs=['test.build_thing'], eligible_ccs=[THING_CC, CC]),
        slots=[{'id': 'bind', 'at': 'ccs', 'kind': 'ccs', 'from': 'catalog'},
               {'id': 'tolerance', 'at': THING_INPUT + 'tolerance', 'kind': 'number', 'within': [0, 5],
                'from': 'the measured noise of the upstream run'},
               {'id': 'concrete', 'at': 'outputs.change.criteria', 'kind': 'criteria', 'from': 'the accepted inputs'}],
        bounds={THING_INPUT + 'expect_range': 'inside'})
    tool_inputs(integrate)['expect_range'] = [10, 100]
    return nodes


def good_final():
    from jiuwenswarm.factory.node_finalize import draft_final
    final = draft_final(preliminary_nodes()['nodes'][0])
    tool_inputs(final)['tolerance'] = 2
    final['outputs'][0]['criteria'].append('The gate reads FACTORY_THING; unset keeps stock outputs byte for byte.')
    return final


def weaker_final():
    final = good_final()
    tool_inputs(final)['expect_range'] = [1, 1000]  # wider than the preliminary [10, 100]
    return final


def revised_final():
    final = good_final()
    final['outputs'][0]['criteria'].append('Explain how the unset guard retains stock behavior.')
    final['briefing'] = {'summary': 'Gate the fill path, not the matmul.',
                         'pitfalls': ['The last attempt changed stock output with the gate unset.']}
    return final


def write_contract(folder, nodes):
    document = json.loads(STAR.read_text(encoding='utf-8'))
    document['extensions']['factory.node-contracts'] = nodes
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / 'contract.json'
    path.write_text(json.dumps(document), encoding='utf-8')
    return str(path)


# ---- step log ----------------------------------------------------------------------------------------------------
class Failed(Exception):
    pass


RESULTS = []


def step(text):
    print(f'  - {text}')


def expect(condition, text):
    if not condition:
        raise Failed(text)
    step(text)


def refused(call, needle, text):
    """Run ``call``; it must raise an error whose message contains ``needle``."""
    try:
        call()
    except Exception as exc:  # noqa: BLE001
        if needle in str(exc):
            step(f'{text} -> refused: {str(exc).splitlines()[0][:140]}')
            return
        raise Failed(f'{text}: refused for the wrong reason: {exc}') from None
    raise Failed(f'{text}: was not refused')


def scenario(title):
    def wrap(fn):
        def run(*args):
            print(f'\n[{len(RESULTS) + 1}] {title}')
            started = time.monotonic()
            try:
                fn(*args)
            except Failed as exc:
                print(f'  FAIL: {exc}')
                RESULTS.append((title, False))
                return
            except Exception:  # noqa: BLE001
                print('  FAIL (error):\n' + ''.join('    ' + line for line in traceback.format_exc().splitlines(True)))
                RESULTS.append((title, False))
                return
            print(f'  ok ({time.monotonic() - started:.1f}s)')
            RESULTS.append((title, True))
        return run
    return wrap


# ---- shared setup ------------------------------------------------------------------------------------------------
def make_ccs(root):
    folder = root / 'ccs' / 'thing'
    folder.mkdir(parents=True)
    (folder / 'cc.yaml').write_text(THING)
    (folder / 'run.py').write_text(VERIFY)
    (folder / 'METHOD.md').write_text('# Method\nKeep the feature off by default.\n')
    (folder / 'CHECKER.md').write_text('Require a diff with no BAD marker and apply the declared block size.')
    (folder / 'roles.json').write_text(json.dumps({
        'format': 'factory-roles/2',
        'capabilities': {'verify': {'kind': 'tool', 'for': 'checker'}},
        'materials': {'method': {'kind': 'method', 'for': 'actor'},
                      'validation': {'kind': 'reference', 'for': 'checker'},
                      'roles': {'kind': 'reference', 'for': 'checker'}}}))
    deployed = REPO / 'jiuwenswarm/factory/ccs/evidence'
    shutil.copytree(deployed, folder.parent / deployed.name, ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
    return root / 'ccs'


def check_roots(ccs):
    return [ccs]


def make_checkout(path):
    path.mkdir(parents=True)
    git(path.parent, 'init', '-q', str(path))
    (path / 'a.c').write_text('int a;\n')
    git(path, 'add', '-A')
    git(path, 'commit', '-q', '-m', 'base')
    return path


def new_task(store, scratch, task_id, nodes, constraints=None):
    from jiuwenswarm.factory.taskgraph import seed_plan
    store.create_task(dict(task_id=task_id, objective='smoke', constraints=constraints or {},
                           contract_id=write_contract(scratch / 'contracts' / task_id, nodes),
                           budget=dict(max_turns=20, wall_clock_s=600)))
    seed_plan(store, store.get_task(task_id))
    store.advance_decision(task_id, 0, {'hypothesis': 'work the planned nodes'})


def node_of(store, task_id, node_id):
    from jiuwenswarm.factory.taskgraph import plan_get
    return next(n for n in plan_get(store, task_id)['nodes'] if n['node_id'] == node_id)


def update(store, task_id, **change):
    from jiuwenswarm.factory.taskgraph import plan_get, plan_patch
    return plan_patch(store, task_id, {'update': [change]}, plan_get(store, task_id)['rev'], 1)


def close_node(store, task, node, verdict):
    update(store, task, node_id=node, state='done',
           evidence_ids=[*verdict['signoffs'].values(), verdict['obs_id']])


def outcomes(store, task_id):
    from jiuwenswarm.factory import scheduler
    return [o['outcome'] for o in scheduler.turn_outcomes(store, task_id)]


# ---- scenarios ---------------------------------------------------------------------------------------------------
@scenario('finalize -> dispatch -> pass')
def finalize_dispatch_pass(store, scratch, ccs):
    from jiuwenswarm.factory import final_binding, scheduler
    from jiuwenswarm.factory.controller import Controller
    from jiuwenswarm.factory.node_check import NodeChecks
    task = 's1'
    new_task(store, scratch, task, preliminary_nodes())
    checkout = make_checkout(scratch / 'checkout-s1')
    checks = NodeChecks(store, reviewer=Reviewer(), ccs_roots=check_roots(ccs))

    work = scheduler.next_work(store, task)
    expect([i['node_id'] for i in work['to_finalize']] == ['integrate'] and not work['runnable'],
           'preliminary node "integrate" waits for the scheduler (to_finalize, nothing runnable)')
    brief = scheduler.finalize_brief(store, task, 'integrate')
    expect(brief['preliminary']['stage'] == 'preliminary' and brief['draft_final']['stage'] == 'final',
           f'finalize_brief carries the preliminary and a draft final (slots: '
           f'{[s["id"] for s in brief["preliminary"]["slots"]]})')

    def dispatch_before():
        with scheduler.admitted(store, task, 'builder.submit', {'node_id': 'integrate', 'idem_key': 'early'}):
            pass
    refused(dispatch_before, 'preliminary node contract', 'builder.submit before the final')
    (checkout / 'a.c').write_text('int a = 1;\n')
    refused(lambda: check_diff(checks, task, 'integrate', checkout, 'cc:' + THING_CC), 'no current admitted final',
            'capsule check before the final')

    seen = {}

    def fake_scheduler(home, task_id, node_id, attempt=1, turn=None):
        """One turn: a weaker proposal first (refused), then the stricter final (admitted)."""
        seen['weak'] = scheduler.finalize(store, task_id, node_id, weaker_final(), 'try a looser range', turn=turn)
        seen['good'] = scheduler.finalize(store, task_id, node_id, good_final(), 'tolerance 2 from the noise',
                                          turn=turn)
        return 0
    controller = Controller(store=store, facade=object(), scheduler=fake_scheduler)
    held = controller._finalize_pending(task, controller._load(task))
    weak = seen['weak']
    expect(not weak['admitted'] and any('may only narrow' in p for p in weak['problems']),
           f'weaker proposal refused (never-weaker): {weak["problems"][0][:110]}')
    good = seen['good']
    expect(good['admitted'] and held == [],
           f'stricter final admitted, digest {good["digest"][:12]}; changes: '
           f'{sorted({c["path"] for c in good["diff"]})}')
    expect(outcomes(store, task) == ['admitted'], 'turn outcome recorded: admitted (1 refusal inside the turn)')

    item = next(i for i in scheduler.next_work(store, task)['runnable'] if i['node_id'] == 'integrate')
    expect(item['final_contract'] == good['digest'] and set(item['bound_ccs']) == {THING_CC, CC},
           f'node is runnable under its final, bound capsules {item["bound_ccs"]}')
    final_binding.freeze_binding(store, task, 'integrate', ccs_roots=checks.ccs_roots)
    with scheduler.admitted(store, task, 'builder.submit', {'node_id': 'integrate', 'idem_key': 'k'}):
        pass
    binding = final_binding.current_final(store, task, 'integrate')
    expect(binding['digest'] == good['digest'], 'builder.submit admitted after the final (dispatch binding frozen)')
    update(store, task, node_id='integrate', state='running')
    result = pass_diff(checks, task, 'integrate', checkout)
    expect(result['passed'] and result['generation']['final'] == good['digest'],
           f'node verdict {result["obs_id"]} passed under the admitted final')
    close_node(store, task, 'integrate', result)
    expect(node_of(store, task, 'integrate')['state'] == 'done', 'node "integrate" closed (done)')


@scenario('capsule fix -> node verifier fail -> scheduler revise -> pass')
def fail_revise_pass(store, scratch, ccs):
    from jiuwenswarm.factory import final_binding, scheduler, scheduler_actions
    from jiuwenswarm.factory.controller import Controller
    from jiuwenswarm.factory.node_check import NodeChecks
    task = 's2'
    new_task(store, scratch, task, preliminary_nodes(), constraints={'scheduler': {'max_node_attempts': 3}})
    checkout = make_checkout(scratch / 'checkout-s2')
    reviewer = Reviewer(fail_node=True)
    checks = NodeChecks(store, reviewer=reviewer, ccs_roots=check_roots(ccs))
    first = scheduler.finalize(store, task, 'integrate', good_final(), 'first final')
    expect(first['admitted'], f'first final admitted (revision 1, digest {first["digest"][:12]})')

    first_binding = final_binding.freeze_binding(store, task, 'integrate', ccs_roots=checks.ccs_roots)
    update(store, task, node_id='integrate', state='running')
    (checkout / 'a.c').write_text('int a = 1; /* BAD */\n')
    capsule_failure = check_diff(checks, task, 'integrate', checkout, 'cc:' + THING_CC)
    expect(capsule_failure['outcome'] == 'fail' and capsule_failure['findings'],
           'the first capsule checker refused the BAD marker')
    from jiuwenswarm.factory.node_check import part_failures
    expect(part_failures(store, task, node_of(store, task, 'integrate'))[0]['obs_id'] == capsule_failure['obs_id'],
           'the same node exposes the capsule findings for an actor fix turn')
    item, = scheduler.next_work(store, task)['runnable']
    scheduler_actions.record_fix_turn(store, task, item, 'scripted actor fix')
    progress = scheduler_actions.fix_progress(store, task, node_of(store, task, 'integrate'), good_final())
    expect(progress['used'] == 1, 'the capsule findings consume one actor fix turn')
    expect(not scheduler_actions.failures(store, task) and not scheduler_actions.revisions(store, task, 'integrate'),
           'the capsule failure consumes no scheduler revision')
    (checkout / 'a.c').write_text('int a = 1;\n')
    failed = pass_diff(checks, task, 'integrate', checkout)
    expect(failed['outcome'] == 'fail' and failed['generation']['final'] == first['digest']
           and failed['binding'] == first_binding['digest'] and failed['issues'],
           'both capsule sign-offs pass, then the node verifier fails under revision 1')
    update(store, task, node_id='integrate', state='failed', reason='node verdict failed')
    expect([f['node_id'] for f in scheduler_actions.failures(store, task)] == ['integrate'],
           'the failed node is a revise candidate')

    calls = []

    def fake_scheduler(home, task_id, node_id, attempt=1, turn=None, mode='finalize', check_id=None):
        calls.append((mode, check_id))
        brief = scheduler.finalize_brief(store, task_id, node_id)
        assert brief['failure']['failed_check'] == check_id
        weak = scheduler_actions.revise_final(store, task_id, node_id, weaker_final(), 'looser range', turn=turn)
        calls.append(('weak', weak['admitted'], weak['problems'][:1]))
        result = scheduler_actions.revise_final(
            store, task_id, node_id, revised_final(), 'add the guard explanation criterion',
            dict(what_failed='The node verifier found a missing guard comment',
                 what_to_change='explain the guard; keep the unset path byte for byte',
                 evidence_ids=[check_id]), turn=turn)
        calls.append(('revise', result['admitted'], result.get('revision')))
        if not result['admitted']:
            step(f'Revision refused: {result["problems"]}')
        return 0 if result['admitted'] else 1
    controller = Controller(store=store, facade=object(), scheduler=fake_scheduler)
    had = controller._revise_failed(task, controller._load(task))
    expect(had == ['integrate'] and calls[0] == ('revise', failed['obs_id']),
           'controller gave the scheduler one revise turn for the failed check')
    expect(calls[1][1] is False and 'may only narrow' in ' '.join(calls[1][2]),
           f'weaker revision refused (never-weaker): {calls[1][2][0][:100]}')
    expect(calls[2] == ('revise', True, 2), 'revision 2 admitted with a worker brief')
    expect(outcomes(store, task) == ['revised'], 'turn outcome recorded: revised')
    item = next(i for i in scheduler.next_work(store, task)['runnable'] if i['node_id'] == 'integrate')
    expect(item['worker_brief']['revision'] == 2 and 'explain the guard' in item['worker_brief']['what_to_change'],
           f'next_work hands the worker the brief: "{item["worker_brief"]["what_to_change"]}"')

    revised_binding = final_binding.freeze_binding(store, task, 'integrate', ccs_roots=checks.ccs_roots)
    update(store, task, node_id='integrate', state='running')
    (checkout / 'a.c').write_text('int a = 1;\n')
    reviewer.fail_node = False
    (checkout / 'a.c').write_text('int a = 1; /* Off unless configured. */\n')
    passed = pass_diff(checks, task, 'integrate', checkout)
    expect(passed['passed'] and passed['generation']['final'] == item['final_contract']
           and passed['binding'] == revised_binding['digest'] != first_binding['digest'],
           f'rerun check {passed["obs_id"]} passed under revision 2')
    close_node(store, task, 'integrate', passed)
    expect(node_of(store, task, 'integrate')['state'] == 'done', 'node "integrate" closed (done)')
    print('  revision chain:')
    print(f'    rev 1  {first["digest"][:12]}  first final')
    for rev in scheduler_actions.revisions(store, task, 'integrate'):
        print(f'    rev {rev["revision"]}  {rev["digest"][:12]}  after failed check {rev["failed_check"]}; '
              f'previous {rev["previous_digest"][:12]}; reason: {rev["reason"]}')


@scenario('seams: cc_request holds the node, replan_request pauses the run')
def seams(store, scratch, ccs):
    from jiuwenswarm.factory import run_pause, scheduler, scheduler_actions
    from jiuwenswarm.factory.node_check import NodeChecks
    from jiuwenswarm.factory.controller import Controller

    def failing(task):
        new_task(store, scratch, task, preliminary_nodes())
        assert scheduler.finalize(store, task, 'integrate', good_final(), 'first final')['admitted']
        checkout = make_checkout(scratch / ('checkout-' + task))
        (checkout / 'a.c').write_text('int a = 1;\n')
        checks = NodeChecks(store, reviewer=Reviewer(fail_node=True), ccs_roots=check_roots(ccs))
        update(store, task, node_id='integrate', state='running')
        verdict = pass_diff(checks, task, 'integrate', checkout)
        expect(verdict['outcome'] == 'fail', verdict['reason'])
        update(store, task, node_id='integrate', state='failed', reason='node verdict failed')
        return verdict['obs_id']


    failing('s3cc')

    def ask_cc(home, task_id, node_id, attempt=1, turn=None, mode='finalize', check_id=None):
        result = scheduler_actions.request_cc(store, task_id, node_id, dict(
            kind='fix', target=dict(cc=CC), evidence_ids=[check_id], why='its capsule checker cannot see the unset path'),
            turn=turn)
        return 0 if result['admitted'] else 1
    controller = Controller(store=store, facade=object(), scheduler=ask_cc)
    controller._revise_failed('s3cc', controller._load('s3cc'))
    held = node_of(store, 's3cc', 'integrate')
    expect(outcomes(store, 's3cc') == ['cc_requested'], 'revise turn outcome: cc_requested')
    expect((held.get('hold') or '').startswith(scheduler_actions.AWAITING_CC), f'node held: "{held.get("hold")}"')
    text = (store.home / 'CC_REQUESTS.md').read_text()
    expect('its capsule checker cannot see the unset path' in text,
           f'no CC factory configured -> request recorded in {store.home.name}/CC_REQUESTS.md '
           f'({len(scheduler_actions.open_cc_requests(store, "s3cc"))} open)')
    expect('integrate' not in [i['node_id'] for i in scheduler.next_work(store, 's3cc')['runnable']],
           'held node is not runnable')

    check = failing('s3rp')
    result = scheduler_actions.request_replan(store, 's3rp', 'integrate', 'the node mixes two changes; split it',
                                              [check])
    expect(result['admitted'] and run_pause.current(store, 's3rp')['by'] == 'scheduler-agent',
           'replan_request admitted; the run is paused by the scheduler agent')
    done = scheduler_actions.run_replans(store, 's3rp')
    expect(done and done[0]['outcome'] == 'surfaced' and 'split it' in (store.home / 'REPLAN.md').read_text(),
           'no replanner configured -> request surfaced to REPLAN.md')
    expect(scheduler_actions.run_replans(store, 's3rp') == [] and run_pause.current(store, 's3rp'),
           'surfaced once; the run stays paused for the operator')


@scenario('errored check -> retry under the same final -> pass')
def check_error_retry(store, scratch, ccs):
    from jiuwenswarm.factory import scheduler, scheduler_actions
    from jiuwenswarm.factory.node_check import NodeChecks, checks_for
    from unittest.mock import patch
    task, key = 'retry-check', 'integrate'
    new_task(store, scratch, task, preliminary_nodes())
    first = scheduler.finalize(store, task, key, good_final(), 'select capsule checker settings')
    checkout = make_checkout(scratch / 'retry-checkout')
    (checkout / 'a.c').write_text('int a = 1;\n')
    script = scratch / 'local_reviewer.py'
    script.write_text('raise SystemExit("fixture reviewer offline")\n')
    with patch.dict(os.environ, FACTORY_REVIEW_CMD=shlex.join([sys.executable, str(script)])):
        result = check_diff(NodeChecks(store, ccs_roots=check_roots(ccs)), task, key, checkout, 'cc:' + THING_CC)
        expect(result['outcome'] == 'error' and 'fixture reviewer offline' in result['reason'],
               'reviewer outage recorded on the original check')
        script.write_text('print(' + repr(json.dumps(dict(verdict='pass', rules=[
            dict(rule='fixture', status='pass', evidence='candidate diff')], findings=[]))) + ')\n')
        deadline = time.monotonic() + 30
        while scheduler_actions.retry_check_errors(store, task)[0]:
            if time.monotonic() >= deadline:
                raise Failed('timed out waiting for the retried capsule check')
            time.sleep(0.1)
    finished = [r for r in checks_for(store, task, key) if r['state'] == 'finished' and r['output'] == 'cc:' + THING_CC]
    expect([r['outcome'] for r in finished] == ['error', 'pass'] and len({r['key'] for r in finished}) == 1
           and {r['generation']['final'] for r in finished} == {first['digest']}
           and not scheduler_actions.revisions(store, task, key), f'same capsule check passed on retry: {[(r["outcome"], r["reason"]) for r in finished]}')


@scenario('capsule request -> operator dispatch -> run pauses')
def operator_capsule_pause(store, scratch, ccs):
    from jiuwenswarm.factory import scheduler, scheduler_actions
    from jiuwenswarm.factory.controller import Controller
    from jiuwenswarm.factory.final_binding import current_final
    task, key, target = 'operator-capsule', 'integrate', 'test.buffer_check'
    new_task(store, scratch, task, preliminary_nodes())
    first = scheduler.finalize(store, task, key, good_final(), 'bind capsule checker')
    request = scheduler_actions.request_cc(store, task, key, dict(
        kind='new', target=dict(cc=target), capability='check buffer sizes', why='need a size check',
        evidence_ids=[current_final(store, task, key)['record_id']]))
    expect(first['admitted'] and request['admitted'], 'named capsule request admitted')
    status = asyncio.run(Controller(store=store, facade=object(), scheduler=lambda *args: 0).run(task))
    dispatch, = scheduler._host_records(store, task, 'cc_request_dispatch')
    expect(status['outcome'] == 'paused' and f'awaiting capsule {target}' in status['stop_reason']
           and dispatch[1]['request_id'] == request['request_id'] and dispatch[1]['target'] == 'operator',
           'run paused immediately and recorded delivery to CC_REQUESTS.md')


@scenario('pinned block size -> actor repair -> pass under the same final')
def repair_buffer(store, scratch, ccs):
    from jiuwenswarm.factory import scheduler, scheduler_actions
    from jiuwenswarm.factory.node_check import NodeChecks
    task, key = 'revise-setting', 'integrate'
    document = preliminary_nodes()
    document['nodes'][0]['slots'].append(dict(id='block_size', at=THING_INPUT + 'block_bytes',
                                             kind='integer', within=[16, 64], **{'from': 'buffer alignment'}))
    new_task(store, scratch, task, document)
    checkout = make_checkout(scratch / 'buffer-checkout')
    (checkout / 'a.c').write_text('int buffer_bytes = 96;\n')
    final = good_final()
    tool_inputs(final)['block_bytes'] = 64
    first = scheduler.finalize(store, task, key, final, 'require 64-byte blocks')
    checks = NodeChecks(store, ccs_roots=check_roots(ccs), reviewer=Reviewer())
    failed = check_diff(checks, task, key, checkout, 'cc:' + THING_CC)
    expect(failed['outcome'] == 'fail' and failed['generation']['final'] == first['digest'],
           '96-byte buffer failed the whole-block capsule check at 64 bytes')
    (checkout / 'a.c').write_text('int buffer_bytes = 128;\n')
    passed = pass_diff(checks, task, key, checkout)
    expect(passed['passed'] and passed['binding'] == failed['binding']
           and not scheduler_actions.revisions(store, task, key),
           'actor resized the buffer and retained the capsule checker setting and final')
    close_node(store, task, key, passed)


@scenario('impossible node -> end run with the finding')
def end_impossible(store, scratch, ccs):
    from jiuwenswarm.factory import scheduler, scheduler_actions
    from jiuwenswarm.factory.controller import Controller
    from jiuwenswarm.factory.node_check import NodeChecks

    task, key = 'impossible', 'integrate'
    new_task(store, scratch, task, preliminary_nodes())
    expect(scheduler.finalize(store, task, key, good_final(), 'first final')['admitted'], 'first final admitted')
    checkout = make_checkout(scratch / 'impossible-checkout')
    (checkout / 'a.c').write_text('int a = 1;\n')
    checks = NodeChecks(store, reviewer=Reviewer(fail_node=True), ccs_roots=check_roots(ccs))
    verdict = pass_diff(checks, task, key, checkout)
    expect(verdict['outcome'] == 'fail', 'node verifier reported a blocker')
    update(store, task, node_id=key, state='failed', reason='node verifier failed')
    reason = 'The protected upstream guard cannot be changed with the current grant'

    def end(home, task_id, node_id, turn, check_id, **kwargs):
        decision = scheduler_actions.end_run(store, task_id, node_id, reason, [check_id], turn=turn)
        return 0 if decision['admitted'] else 1

    controller = Controller(store=store, facade=object(), scheduler=end)
    result = asyncio.run(controller.run(task))
    record = scheduler_actions.run_end(store, task)
    expect(result['outcome'] == 'end_run' and record['reason'] == reason
           and record['evidence_ids'] == [verdict['obs_id']]
           and not scheduler.next_work(store, task)['runnable'], 'scheduler ends execution before delivery')


@scenario('parallel: two independent nodes overlap; cross-node submission refused')
def parallel_nodes(scratch):
    from jiuwenswarm.factory.api import dispatch
    from jiuwenswarm.factory import scheduler
    from jiuwenswarm.factory.node_check import NodeChecks
    from jiuwenswarm.factory.store import Store
    from jiuwenswarm.factory.controller import Controller
    from jiuwenswarm.factory.store import ScopeDenied
    from jiuwenswarm.factory.taskgraph import plan_get, seed_plan

    def finalize(home, task_id, node_id, turn, **kwargs):
        with Store(home) as own:
            final = scheduler.finalize_brief(own, task_id, node_id)['draft_final']
            result = scheduler.finalize(own, task_id, node_id, final, 'evaluate the recorded node output', turn=turn)
            if not result['admitted']:
                raise Failed(result['problems'])
        return 0

    controller = Controller(scratch / 'factory-parallel', scheduler=finalize)
    store = controller.store
    nodes = [
        dict(node_id=key, kind='integrate', objective=f'Record the result for {key}', predecessors=depends_on,
             hands_to=next_node, outputs=[dict(name='result', kind='evidence', criteria=['Work was recorded'])],
             ccs=[capsule(CC, 'result')], verifier=dict(review=True))
        for key, depends_on, next_node in [('a', [], 'c'), ('b', [], 'c'), ('c', ['a', 'b'], 'deliver')]
    ]
    nodes.append(dict(node_id='deliver', kind='deliver', objective='Deliver the results',
                      predecessors=['c'], hands_to='lab_manager',
                      outputs=[dict(name='request', kind='lab_request')], ccs=[capsule(CC, 'request')],
                      verifier=dict(review=False)))
    document = dict(format='factory.node-contracts/2', nodes=nodes)
    store.create_task(dict(task_id='p', objective='parallel graph', constraints={'parallel': {'max_nodes': 2}},
                           budget={'max_turns': 3, 'wall_clock_s': 180}, allowed_effects=[],
                           contract_id=write_contract(scratch / 'contracts' / 'parallel', document)))
    seed_plan(store, store.get_task('p'))

    def bound(node, call):
        saved = os.environ.get('FACTORY_NODE_ID')
        os.environ['FACTORY_NODE_ID'] = node
        try:
            return call()
        finally:
            if saved is None:
                os.environ.pop('FACTORY_NODE_ID', None)
            else:
                os.environ['FACTORY_NODE_ID'] = saved

    def publish(node, expected_rev, graph_rev, action='inspect', evidence=()):
        record = dict(hypothesis=f'{node} work', action={'type': action}, evidence_ids=list(evidence))
        if node:
            proof = store.append_observation('p', dict(kind='measurement', values={'node_id': node}))['obs_id']
            candidates = {'result': dict(refs={'evidence_ids': [proof]})}
            checks = NodeChecks(store, reviewer=Reviewer())
            cc = checks.start('p', node, output='cc:' + CC, candidates=candidates,
                              step_claim='Recorded successful work', background=False)
            expect(cc['passed'], cc['reason'])
            verdict = checks.start('p', node, output='node', candidates=candidates, background=False)
            expect(verdict['passed'], verdict['reason'])
            record.update(plan_patch={'update': [dict(node_id=node, state='done',
                                                      evidence_ids=[cc['obs_id'], verdict['obs_id']])]},
                          expected_graph_rev=graph_rev)
        return dispatch(store.scoped('p'), 'p', 'evidence.publish',
                        {'inputs': dict(type='decision', expected_rev=expected_rev, record=record)})

    started = set()
    both_started = asyncio.Event()

    async def worker(request):
        """Complete nodes only after recording overlapping branch dispatch."""
        query = json.loads(request.params['query'])
        node = query.get('node_id')
        rev, graph_rev = query['decision_rev'], plan_get(store, 'p')['rev']
        if node in ('a', 'b'):
            started.add(node)
            if len(started) == 2:
                both_started.set()
            await asyncio.wait_for(both_started.wait(), timeout=30)
        if node:
            bound(node, lambda: publish(node, rev, graph_rev))
            if node == 'c':
                controller.pause('p', 'Parallel smoke finished at the join')
        else:
            obs = store.append_observation('p', dict(kind='measurement', values={'ok': 1}))
            publish(None, store.get_task('p')['current_decision_rev'], None, action='report_inconclusive',
                    evidence=[obs['obs_id']])
        yield {'event': 'chat.final'}
    controller.facade = worker
    result = asyncio.run(controller.run('p'))
    expect(result['outcome'] == 'paused' and 'Parallel smoke finished at the join' in result['stop_reason'],
           f'run paused at the joined result: {result.get("stop_reason")}')
    log = controller.home / 'sessions' / 'p.parallel.jsonl'
    evs = [json.loads(line) for line in log.read_text().splitlines()]
    start = {e['node']: e['t'] for e in evs if e['event'] == 'node.start'}
    end = {e['node']: e['t'] for e in evs if e['event'] == 'node.end'}
    for name in ('a', 'b', 'c'):
        step(f'node {name}: {start[name] - start["a"]:+.2f}s .. {end[name] - start["a"]:+.2f}s')
    expect(start['a'] < end['b'] and start['b'] < end['a'], 'a and b were in flight at the same time')
    expect(start['c'] >= max(end['a'], end['b']), 'c (joins a and b) started after both ended')
    states = {n['node_id']: n['state'] for n in plan_get(store, 'p')['nodes'] if n['node_id'] != 'deliver'}
    expect(states == dict(a='done', b='done', c='done'), f'both branches and their join closed: {states}')

    for capability in ('node_check.start', 'builder.submit'):
        refused(lambda: bound('a', lambda: dispatch(store.scoped('p'), 'p', capability, {'inputs': {'node_id': 'b'}})),
                'cannot submit work for node b', f'worker bound to a submits {capability} for b')
    try:
        bound('a', lambda: dispatch(store.scoped('p'), 'p', 'node_check.start', {'inputs': {'node_id': 'b'}}))
    except ScopeDenied:
        pass
    else:
        raise Failed('cross-node submission was not a ScopeDenied')


def parallel_preliminary_nodes():
    """Two independent preliminary nodes (a, b), each shaped like the integrate node above, joined by one build."""
    nodes = preliminary_nodes()
    integrate, build, deliver = nodes['nodes']
    pair = []
    for key in ('a', 'b'):
        node = json.loads(json.dumps(integrate))
        node['node_id'] = key
        pair.append(node)
    build['predecessors'] = ['a', 'b']
    build['inputs'] = [{'name': 'change_a', 'from': 'a.change'}, {'name': 'change_b', 'from': 'b.change'}]
    nodes['nodes'] = pair + [build, deliver]
    return nodes


def final_for(preliminary, tolerance):
    from jiuwenswarm.factory.node_finalize import draft_final
    final = draft_final(preliminary)
    tool_inputs(final)['tolerance'] = tolerance
    final['outputs'][0]['criteria'].append(f'Node {preliminary["node_id"]}: unset gate keeps stock outputs.')
    return final


@scenario('parallel + preliminary: two finals admitted in overlapping scheduler turns, each worker gets its own')
def parallel_preliminary(scratch):
    from jiuwenswarm.factory import scheduler
    from jiuwenswarm.factory.controller import Controller
    from jiuwenswarm.factory.store import Store
    from jiuwenswarm.factory.taskgraph import plan_get, seed_plan

    controller = Controller(scratch / 'factory-parallel-prelim')
    store = controller.store
    nodes = parallel_preliminary_nodes()
    store.create_task(dict(task_id='pp', objective='parallel preliminary', allowed_effects=[],
                           constraints={'parallel': {'max_nodes': 2}}, budget={'max_turns': 2, 'wall_clock_s': 180},
                           contract_id=write_contract(scratch / 'contracts' / 'pp', nodes)))
    seed_plan(store, store.get_task('pp'))
    store.advance_decision('pp', 0, {'hypothesis': 'work the planned nodes'})
    work = scheduler.next_work(store, 'pp')
    expect(sorted(i['node_id'] for i in work['to_finalize']) == ['a', 'b'] and not work['runnable'],
           'both preliminary nodes wait for the scheduler; nothing runnable')

    prelim = {n['node_id']: n for n in nodes['nodes']}
    admitted, spans = {}, {}
    overlap = threading.Barrier(2, timeout=30)

    def fake_scheduler(home, task_id, node_id, attempt=1, turn=None, timeout=None, mode='finalize', check_id=None):
        """A scheduler subprocess stand-in with its own connection for each parallel turn."""
        start = time.monotonic()
        overlap.wait()
        with Store(home) as own:
            admitted[node_id] = scheduler.finalize(own, task_id, node_id, final_for(prelim[node_id], 1 if node_id == 'a'
                                                                                    else 2), 'from the noise', turn=turn)
        spans[node_id] = (start, time.monotonic())
        return 0

    seen = {}

    async def worker(request):
        """Record what each node's first turn was given; the task turn ends the run."""
        query = json.loads(request.params['query'])
        node = query.get('node_id')
        if node and node not in seen:
            seen[node] = dict(final=(query.get('node') or {}).get('final_contract'), t=time.monotonic())
        await asyncio.sleep(0.2)
        yield {'event': 'chat.final'}
    controller.scheduler = fake_scheduler
    controller.facade = worker
    async def bounded_run():
        return await asyncio.wait_for(controller.run('pp'), timeout=120)

    asyncio.run(bounded_run())

    expect(all(admitted.get(key, {}).get('admitted') for key in ('a', 'b')),
           f'scheduler admitted a final for a and for b: {admitted}')
    (a0, a1), (b0, b1) = spans['a'], spans['b']
    expect(a0 < b1 and b0 < a1, 'the two finalize turns overlapped')
    for key in ('a', 'b'):
        expect(key in seen and seen[key]['final'] == admitted[key]['digest'],
               f'worker for {key} started under its own final {admitted[key]["digest"][:12]}')
        expect(seen[key]['t'] >= spans[key][1], f'worker for {key} started only after its final was admitted')
    states = {n['node_id']: n.get('stage') or ('final' if n.get('final_contract') else 'preliminary')
              for n in plan_get(store, 'pp')['nodes'] if n['node_id'] in ('a', 'b')}
    step(f'graph after the run: {states}')


@scenario('real example: muse-2bit-demo-r8 initializes and briefs the scheduler')
def muse_example(scratch):
    from jiuwenswarm.factory import scheduler
    from jiuwenswarm.factory.controller import Controller
    from jiuwenswarm.factory.store import Store
    home = scratch / 'factory-muse'
    original = Controller._init_owned_source
    Controller._init_owned_source = lambda self, source: None  # the real run needs a pinned llama.cpp checkout
    try:
        task_id = Controller(home).init_task(str(MUSE_TASK))
    finally:
        Controller._init_owned_source = original
    expect(task_id == 'muse-2bit-demo-r8', f'task {task_id} initialized from {MUSE_TASK.name}')
    with Store(home) as store:
        work = scheduler.next_work(store, task_id)
        expect([n['node_id'] for n in work['to_finalize']] == ['pin_inputs'] and not work['runnable'],
               'first node pin_inputs waits for its final; nothing runnable')
        brief = scheduler.finalize_brief(store, task_id, 'pin_inputs')
        expect(brief['node_id'] == 'pin_inputs' and brief['preliminary'] and brief['plan'],
               f'finalize_brief(pin_inputs) has the preliminary, a draft final and the plan '
               f'({len(brief["plan"]["nodes"]) if isinstance(brief["plan"], dict) and "nodes" in brief["plan"] else "?"} nodes)')


# ---- main --------------------------------------------------------------------------------------------------------
ENV_KEYS = ('FACTORY_HOME', 'JOBQ_DIR', 'FACTORY_LAB_STATE', 'FACTORY_BRIDGE_DIR', 'FACTORY_HOST_PYTHON',
            'FACTORY_CC_FACTORY', 'FACTORY_REPLANNER', 'FACTORY_NODE_ID', 'FACTORY_AGENT_ROLE', 'FACTORY_SCHEDULER_TURN',
            'FACTORY_TASK_ID')


@contextlib.contextmanager
def scratch_env(scratch):
    saved = dict(os.environ)
    for key in ENV_KEYS:
        os.environ.pop(key, None)
    os.environ['FACTORY_HOME'] = str(scratch / 'factory')
    os.environ['JOBQ_DIR'] = str(scratch / 'jobq')
    os.environ['FACTORY_LAB_STATE'] = str(scratch / 'lab-state')
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(saved)


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    keep = '--keep' in argv
    RESULTS.clear()
    started = time.monotonic()
    # SIGTERM/SIGHUP (docker stop, a closed terminal) unwind like Ctrl-C, so the scratch removal below runs.
    import signal

    def stop(signum, frame):
        raise KeyboardInterrupt(f'signal {signum}')
    for sig in (signal.SIGTERM, getattr(signal, 'SIGHUP', None)):
        if sig is not None:
            signal.signal(sig, stop)
    folder = tempfile.mkdtemp(prefix='factory-scratch-scheduler-')  # cleanup.py sweeps factory-scratch-* after a SIGKILL
    scratch = Path(folder).resolve()
    print(f'scheduler smoke: scratch FACTORY_HOME {scratch / "factory"} (fake runners, no model calls)')
    try:
        with scratch_env(scratch):
            from jiuwenswarm.factory.store import Store
            ccs = make_ccs(scratch)
            from jiuwenswarm.factory import node_check, scheduler_brief
            lookup = node_check.capsule_folder
            with (patch.object(scheduler_brief, 'ccs_root', return_value=ccs),
                  patch.object(node_check, 'capsule_folder', side_effect=lambda cc, roots=None: lookup(cc, roots or [ccs])),
                  Store(scratch / 'factory') as store):
                finalize_dispatch_pass(store, scratch, ccs)
                fail_revise_pass(store, scratch, ccs)
                seams(store, scratch, ccs)
                check_error_retry(store, scratch, ccs)
                operator_capsule_pause(store, scratch, ccs)
                repair_buffer(store, scratch, ccs)
                end_impossible(store, scratch, ccs)
            parallel_nodes(scratch)
            with (patch.object(scheduler_brief, 'ccs_root', return_value=ccs),
                  patch.object(node_check, 'capsule_folder', side_effect=lambda cc, roots=None: lookup(cc, roots or [ccs]))):
                parallel_preliminary(scratch)
            muse_example(scratch)
    finally:
        if keep:
            print(f'\nkept {scratch}')
        else:
            import shutil
            shutil.rmtree(scratch, ignore_errors=True)
    passed = sum(1 for _, ok in RESULTS if ok)
    print(f'\n{passed}/{len(RESULTS)} scenarios passed in {time.monotonic() - started:.1f}s')
    for title, ok in RESULTS:
        print(f'  {"PASS" if ok else "FAIL"}  {title}')
    return 0 if RESULTS and passed == len(RESULTS) else 1


if __name__ == '__main__':
    sys.exit(main())
