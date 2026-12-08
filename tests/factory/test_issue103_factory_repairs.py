"""Issue #103 verification: deterministic finalization through async Controller.run(),
strict serialized tool payload bounds with full receipt retrieval, and stateful
boundary-fake integration tests (slow sibling, transient error, lost ack, out-of-order reports).

Zero live LLM/OpenAI calls; uses real Controller, Store, git worktrees, NodeChecks,
LabManager, Mailbox, LabAgent, and telemetry.
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

from jiuwenswarm.factory import (
    acceptance,
    parallel,
    scheduler,
    telemetry,
)
from jiuwenswarm.factory.agent_runtime import (
    MAX_TOOL_RESULT_CHARS,
    _bound_tool_payload,
    _receipt_reader_tool,
    _tool,
    read_tool_receipt,
)
from jiuwenswarm.factory.api import dispatch
from jiuwenswarm.factory.controller import Controller
from jiuwenswarm.factory.lab_agent import LabAgent
from jiuwenswarm.factory.lab_mailbox import Mailbox, request_id_for
from jiuwenswarm.factory.lab_manager import LabManager, custody_receipt
from jiuwenswarm.factory.node_check import NodeChecks
from jiuwenswarm.factory.node_finalize import draft_final
from jiuwenswarm.factory.store import Store
from jiuwenswarm.factory.taskgraph import _apply_patch, _node, plan_get
from test_lab_manager import good_report, lab_task
from test_node_kit_fixtures import RoleReviewer, judge_candidate

CC = 'factory.evidence'

ENV_KEYS = (
    'FACTORY_HOME',
    'FACTORY_TASK_ID',
    'FACTORY_WORKSPACE',
    'PYTHONPATH',
    'FACTORY_NODE_ID',
    'FACTORY_TURN',
)


@pytest.fixture
def factory_home(tmp_path, monkeypatch):
    for key in ENV_KEYS:
        monkeypatch.setenv(key, os.environ.get(key, ''))
    monkeypatch.delenv('FACTORY_NODE_ID', raising=False)
    return tmp_path / 'factory'


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ['git', '-C', str(root), '-c', 'user.name=Test', '-c', 'user.email=test@localhost', *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _init_repo(root: Path) -> str:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, 'init', '-q')
    (root / 'engine.cpp').write_text('int eval_step() { return 4; }\n', encoding='utf-8')
    _git(root, 'add', 'engine.cpp')
    _git(root, 'commit', '-qm', 'base engine')
    return _git(root, 'rev-parse', 'HEAD')


def _bound(node_id: str, fn):
    saved = os.environ.get('FACTORY_NODE_ID')
    os.environ['FACTORY_NODE_ID'] = node_id
    try:
        return fn()
    finally:
        if saved is None:
            os.environ.pop('FACTORY_NODE_ID', None)
        else:
            os.environ['FACTORY_NODE_ID'] = saved


def _publish_node_done(controller: Controller, task_id: str, node_id: str, expected_rev: int, graph_rev: int):
    obs = controller.store.append_observation(task_id, dict(kind='measurement', values={'node_id': node_id, 'ok': True}))
    checks = NodeChecks(controller.store, reviewer=RoleReviewer())
    evidence_ids, _ = judge_candidate(
        checks, task_id, node_id, {'result': {'refs': {'evidence_ids': [obs['obs_id']]}}}
    )
    record = dict(
        hypothesis=f'{node_id} completed',
        action={'type': 'inspect'},
        evidence_ids=[],
        plan_patch={'update': [dict(node_id=node_id, state='done', evidence_ids=evidence_ids)]},
        expected_graph_rev=graph_rev,
    )
    return dispatch(
        controller.store.scoped(task_id),
        task_id,
        'evidence.publish',
        {'inputs': dict(type='decision', expected_rev=expected_rev, record=record)},
    )


def _publish_terminal(controller: Controller, task_id: str, expected_rev: int):
    obs = controller.store.append_observation(task_id, dict(kind='measurement', values={'terminal': True}))
    record = dict(
        hypothesis='all branches complete',
        action={'type': 'accept', 'candidate_id': 'cand-1'},
        evidence_ids=[obs['obs_id']],
    )
    return dispatch(
        controller.store.scoped(task_id),
        task_id,
        'evidence.publish',
        {'inputs': dict(type='decision', expected_rev=expected_rev, record=record)},
    )


def _node_by_id(store: Store, task_id: str, node_id: str) -> dict:
    return next(n for n in plan_get(store, task_id)['nodes'] if n['node_id'] == node_id)


# ---------------------------------------------------------------------------
# 1. Deterministic finalization through actual async Controller.run()
# ---------------------------------------------------------------------------

def test_deterministic_finalization_async_controller_zero_scheduler_turns_and_ambiguous_fallback(factory_home):
    """Prove through real async Controller.run():
    - An eligible unambiguous node finalizes deterministically and dispatches with 0 Scheduler turns.
    - A genuinely ambiguous node (unfixed numeric bounds) still gets a Scheduler model turn.
    """
    scheduler_calls: list[str] = []
    actor_calls: list[str] = []

    def spy_scheduler(home, task_id, node_id, turn, **_kwargs):
        scheduler_calls.append(node_id)
        with Store(home) as s:
            node = _node_by_id(s, task_id, node_id)
            prelim = scheduler.preliminary_for(s.get_task(task_id), node, None)
            final = draft_final(prelim)
            final['ccs'] = [dict(cc=CC, outputs=['result'], checker=dict(tools=[]))]
            res = scheduler.finalize(s, task_id, node_id, final, 'Scheduler resolved ambiguous node', turn=turn)
            assert res['admitted'], res
        return 0

    with Store(factory_home) as store:
        controller = Controller(factory_home, store=store, scheduler=spy_scheduler)
        store.create_task(dict(
            task_id='t-det',
            objective='Verify deterministic finalization vs ambiguous scheduler fallback',
            constraints={'parallel': {'max_nodes': 2}, 'auto_finalize': True},
            budget={'max_turns': 12, 'wall_clock_s': 120},
            allowed_effects=[],
        ))

        unambiguous_check = dict(
            outputs=[dict(name='result', kind='evidence', criteria=['Produced evidence.'])],
            ccs=[dict(cc=CC, outputs=['result'], checker=dict(tools=[]))],
            verifier=dict(review=True),
        )
        # Genuinely ambiguous: empty ccs + non-deterministic kind ('integrate' has multiple defaults)
        ambiguous_check = dict(
            outputs=[dict(name='result', kind='evidence', criteria=['Produced evidence.'])],
            ccs=[],
            verifier=dict(review=True),
        )

        with store._transaction():
            _apply_patch(
                store,
                't-det',
                {
                    'add': [
                        _node(dict(node_id='eligible_node', kind='integrate', title='eligible',
                                   depends_on=[], check=unambiguous_check), 0),
                        _node(dict(node_id='ambiguous_node', kind='integrate', title='ambiguous',
                                   depends_on=[], check=ambiguous_check), 0),
                    ]
                },
                0,
                0,
                seed=True,
                planner='test',
            )

        async def facade(request):
            query = json.loads(request.params['query'])
            node_id = query.get('node_id')
            rev = query['decision_rev']
            graph_rev = plan_get(controller.store, 't-det')['rev']
            if node_id:
                actor_calls.append(node_id)
                _bound(node_id, lambda: _publish_node_done(controller, 't-det', node_id, rev, graph_rev))
            else:
                _publish_terminal(controller, 't-det', rev)
            yield dict(event_type='chat.final', content='done')

        controller.facade = facade
        result = asyncio.run(asyncio.wait_for(controller.run('t-det'), timeout=30))

        assert result['outcome'] == 'accept', result
        # Eligible node dispatched with ZERO Scheduler model turns; ambiguous node got a Scheduler turn.
        assert 'eligible_node' not in scheduler_calls
        assert scheduler_calls == ['ambiguous_node']
        assert set(actor_calls) == {'eligible_node', 'ambiguous_node'}

        # Confirm durable finalization provenance in store observations.
        finals = [o for o in store.dump('t-det')['observations'] if o.get('kind') == scheduler.FINAL_KIND]
        by_node = {o['values']['node_id']: o['values'] for o in finals}
        assert by_node['eligible_node']['by'] == 'scheduler-deterministic'
        assert by_node['ambiguous_node']['by'] != 'scheduler-deterministic'


def test_delayed_and_failed_siblings_do_not_block_ready_work(factory_home):
    """Prove both parallel (max_nodes=2) and serial (max_nodes=1) Controller.run() paths
    let ready work dispatch and finish even when a sibling is slow or stuck/failing.
    """
    # --- A. Parallel path: slow sibling + stuck failing sibling do not block ready sibling ---
    completion_order: list[str] = []
    scheduler_calls: list[str] = []

    def failing_for_stuck_only(home, task_id, node_id, turn, **_kwargs):
        scheduler_calls.append(node_id)
        # Deliberately fail to finalize stuck_sibling (exits 0 without admitting -> missing_final -> stuck).
        return 0

    with Store(factory_home / 'par') as store:
        controller = Controller(factory_home / 'par', store=store, scheduler=failing_for_stuck_only)
        store.create_task(dict(
            task_id='t-par',
            objective='Sibling isolation in parallel async controller',
            constraints={'parallel': {'max_nodes': 2}, 'auto_finalize': True},
            budget={'max_turns': 12, 'wall_clock_s': 120},
            allowed_effects=[],
        ))

        ready_check = dict(
            outputs=[dict(name='result', kind='evidence', criteria=['Produced evidence.'])],
            ccs=[dict(cc=CC, outputs=['result'], checker=dict(tools=[]))],
            verifier=dict(review=True),
        )
        ambiguous_check = dict(
            outputs=[dict(name='result', kind='evidence', criteria=['Produced evidence.'])],
            ccs=[],
            verifier=dict(review=True),
        )
        with store._transaction():
            _apply_patch(
                store,
                't-par',
                {
                    'add': [
                        _node(dict(node_id='slow_sibling', kind='integrate', title='slow',
                                   depends_on=[], check=ready_check), 0),
                        _node(dict(node_id='ready_fast', kind='integrate', title='fast',
                                   depends_on=[], check=ready_check), 0),
                        _node(dict(node_id='stuck_sibling', kind='integrate', title='stuck',
                                   depends_on=[], check=ambiguous_check), 0),
                    ]
                },
                0,
                0,
                seed=True,
                planner='test',
            )

        async def facade(request):
            query = json.loads(request.params['query'])
            node_id = query.get('node_id')
            rev = query['decision_rev']
            graph_rev = plan_get(controller.store, 't-par')['rev']
            if node_id == 'slow_sibling':
                await asyncio.sleep(0.35)
                _bound(node_id, lambda: _publish_node_done(controller, 't-par', node_id, rev, graph_rev))
                completion_order.append(node_id)
            elif node_id == 'ready_fast':
                await asyncio.sleep(0.02)
                _bound(node_id, lambda: _publish_node_done(controller, 't-par', node_id, rev, graph_rev))
                completion_order.append(node_id)
            yield dict(event_type='chat.final', content='done')

        controller.facade = facade
        result = asyncio.run(asyncio.wait_for(controller.run('t-par'), timeout=30))

        # Run eventually pauses on stuck_sibling, AFTER ready_fast and slow_sibling both completed!
        assert result['outcome'] == 'paused', result
        assert completion_order == ['ready_fast', 'slow_sibling']
        assert _node_by_id(store, 't-par', 'ready_fast')['state'] == 'done'
        assert _node_by_id(store, 't-par', 'slow_sibling')['state'] == 'done'
        # Neither eligible sibling spent a Scheduler model turn.
        assert 'ready_fast' not in scheduler_calls
        assert 'slow_sibling' not in scheduler_calls
        assert 'stuck_sibling' in scheduler_calls

        # Parallel timeline records phase timings for both nodes and scheduler.
        par_log = controller.home / 'sessions' / 't-par.parallel.jsonl'
        events = [json.loads(line) for line in par_log.read_text(encoding='utf-8').splitlines()]
        node_starts = {e.get('node') or e.get('node_id') for e in events if e.get('event') == 'node.start'}
        node_ends = {e.get('node') or e.get('node_id') for e in events if e.get('event') == 'node.end'}
        assert {'ready_fast', 'slow_sibling'} <= node_starts
        assert {'ready_fast', 'slow_sibling'} <= node_ends

    # --- B. Serial path: stuck sibling must not prevent ready sibling from running ---
    serial_done: list[str] = []
    with Store(factory_home / 'ser') as store:
        controller = Controller(factory_home / 'ser', store=store, scheduler=failing_for_stuck_only)
        store.create_task(dict(
            task_id='t-ser',
            objective='Stuck sibling must not block ready work in serial loop',
            constraints={'parallel': {'max_nodes': 1}, 'auto_finalize': True},
            budget={'max_turns': 10, 'wall_clock_s': 120},
            allowed_effects=[],
        ))
        with store._transaction():
            _apply_patch(
                store,
                't-ser',
                {
                    'add': [
                        _node(dict(node_id='stuck_a', kind='integrate', title='stuck',
                                   depends_on=[], check=ambiguous_check), 0),
                        _node(dict(node_id='ready_b', kind='integrate', title='ready',
                                   depends_on=[], check=ready_check), 0),
                    ]
                },
                0,
                0,
                seed=True,
                planner='test',
            )

        async def ser_facade(request):
            query = json.loads(request.params['query'])
            node_id = query.get('node_id')
            rev = query['decision_rev']
            graph_rev = plan_get(controller.store, 't-ser')['rev']
            if node_id:
                _bound(node_id, lambda: _publish_node_done(controller, 't-ser', node_id, rev, graph_rev))
                serial_done.append(node_id)
            yield dict(event_type='chat.final', content='done')

        controller.facade = ser_facade
        result = asyncio.run(asyncio.wait_for(controller.run('t-ser'), timeout=30))
        assert result['outcome'] == 'paused', result
        assert serial_done == ['ready_b']
        assert _node_by_id(store, 't-ser', 'ready_b')['state'] == 'done'


# ---------------------------------------------------------------------------
# 2. Strict final serialized payload cap + full receipt preservation
# ---------------------------------------------------------------------------

def test_payload_cap_strict_serialized_boundary_and_receipt_preservation(tmp_path):
    """Prove _bound_tool_payload enforces len(json.dumps(res, ensure_ascii=True)) <= limit
    under escaping expansion, multipart overhead, truncation notices, and huge copied error fields,
    while _tool preserves full untruncated receipt access via events and persisted receipt file.
    """
    limit = 1024

    # 1. Heavy JSON escaping + non-ASCII expansion (\n, \", \\, \x00, emoji -> 6x-12x in ensure_ascii=True)
    escape_bomb = ('"\\\n\t\x00\U0001f680' * 500)
    bounded_str = _bound_tool_payload(escape_bomb, limit=limit, receipt_id='rcpt-esc')
    assert len(json.dumps(bounded_str, ensure_ascii=True)) <= limit
    assert 'truncated' in bounded_str

    # 2. Multipart list with many small items (separator overhead) + huge text + huge extra key
    multipart = (
        [{'type': 'text', 'text': f'i{i}'} for i in range(40)]
        + [{'type': 'text', 'text': '"\\\n' * 800, 'annotations': {'blob': 'Z' * 5000}}]
        + [{'type': 'text', 'text': json.dumps({'call': 'call-mp-1', 'key': 'key-mp-1', 'state': 'succeeded'})}]
    )
    bounded_list = _bound_tool_payload(multipart, limit=limit, receipt_id='rcpt-mp')
    assert len(json.dumps(bounded_list, ensure_ascii=True)) <= limit
    assert len(json.dumps(bounded_list, ensure_ascii=False)) <= limit
    assert any('truncated' in str(item.get('text', '')) for item in bounded_list if isinstance(item, dict))

    # 3. Dict with massive copied error & reason fields + FastMCP {'result': <receipt>} wrapper
    huge_error_dict = {
        'error': 'E' * 40000 + '\\"\n' * 1000,
        'reason': 'R' * 20000,
        'result': {
            'call': 'call-nested-42',
            'key': 'key-nested-42',
            'state': 'failed',
            'outputs': {'log': 'L' * 50000},
        },
    }
    bounded_dict = _bound_tool_payload(huge_error_dict, limit=limit, receipt_path='/tmp/r42.json', receipt_id='r42')
    assert len(json.dumps(bounded_dict, ensure_ascii=True)) <= limit
    assert bounded_dict['truncated'] is True
    assert bounded_dict['call'] == 'call-nested-42'
    assert bounded_dict['key'] == 'key-nested-42'
    assert bounded_dict['state'] == 'failed'
    assert bounded_dict['receipt_path'] == '/tmp/r42.json'
    assert 'error' in bounded_dict

    # 4. Tight limit & non-str/list/dict fallback
    for tight in (64, 180):
        b_small = _bound_tool_payload({'error': 'X' * 5000, 'call': 'c1'}, limit=tight)
        assert len(json.dumps(b_small, ensure_ascii=True)) <= tight
        b_fallback = _bound_tool_payload(('A' * 500, 'B' * 500), limit=tight)
        assert len(json.dumps(b_fallback, ensure_ascii=True)) <= tight

    # 5. End-to-end _tool wrapper: model gets bounded payload, full receipt persisted & readable
    full_blob = 'DETAIL-' + ('"\\\n\U0001f680' * 12000)
    structured = {
        'result': {
            'call': 'cc-call-999',
            'key': 'idem-999',
            'state': 'succeeded',
            'outputs': {'stdout': full_blob},
        }
    }

    class FakeTextItem:
        type = 'text'
        text = json.dumps(structured)

        def model_dump(self, mode='json'):
            return {'type': 'text', 'text': self.text}

    class FakeMCPClient:
        async def call_tool(self, _name, _arguments):
            return SimpleNamespace(
                isError=False,
                content=[FakeTextItem()],
                structuredContent=structured,
            )

    events = asyncio.Queue()
    receipt_dir = tmp_path / 'tool-receipts'
    definition = SimpleNamespace(
        name='cc_call',
        description='run cc',
        inputSchema={
            'type': 'object',
            'properties': {
                'cc': {'type': 'string'},
                'capability': {'type': 'string'},
            },
        },
    )
    tool = _tool(FakeMCPClient(), definition, events, timeout=5, agent_id='actor-test', receipt_dir=receipt_dir)

    returned = asyncio.run(tool.invoke({'cc': 'factory.evidence', 'capability': 'publish'}))
    assert len(json.dumps(returned, ensure_ascii=True, default=str)) <= MAX_TOOL_RESULT_CHARS
    assert returned['truncated'] is True
    assert returned['call'] == 'cc-call-999'
    assert returned['key'] == 'idem-999'
    assert returned['receipt_path']

    # Exact full receipt is preserved on disk and recoverable via read_tool_receipt.
    persisted = read_tool_receipt(returned['receipt_path'], offset=0, limit=10_000_000)
    assert persisted['truncated'] is False
    recovered = json.loads(persisted['content'])
    assert recovered['status'] == 'success'
    assert json.loads(recovered['result']['content'][0]['text'])['result']['outputs']['stdout'] == full_blob

    # Exact full receipt was also emitted to the session event stream.
    emitted = []
    while not events.empty():
        emitted.append(events.get_nowait())
    tool_results = [e for e in emitted if e['event_type'] == 'chat.tool_result']
    assert len(tool_results) == 1
    assert json.loads(tool_results[0]['result']['result']['content'][0]['text'])['result']['outputs']['stdout'] == full_blob


# ---------------------------------------------------------------------------
# 3. Stateful boundary fakes: real Store + worktrees + LabManager + Mailbox
#    (slow sibling, transient error, lost ack, out-of-order reports, timings)
# ---------------------------------------------------------------------------

class FaultyMailbox:
    """Stateful boundary fake wrapping a real Mailbox to inject realistic delivery faults:
    - transient error before write (fails once, then succeeds)
    - lost acknowledgement AFTER write (writes durably to mailbox, then raises OSError)
    """

    def __init__(self, inner: Mailbox):
        self._inner = inner
        self.transient_open_failures: dict[str, int] = {}
        self.lost_ack_after_post: dict[str, int] = {}
        self.events: list[tuple[str, str]] = []

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def open_request(self, request_id, *args, **kwargs):
        if self.transient_open_failures.get(request_id, 0) > 0:
            self.transient_open_failures[request_id] -= 1
            self.events.append(('transient_open_error', request_id))
            raise OSError(f'transient network reset on open_request({request_id})')
        self.events.append(('open_request', request_id))
        return self._inner.open_request(request_id, *args, **kwargs)

    def post(self, request_id, *args, **kwargs):
        msg = self._inner.post(request_id, *args, **kwargs)
        is_request = ('request' in args) or (kwargs.get('kind') == 'request')
        if is_request and self.lost_ack_after_post.get(request_id, 0) > 0:
            self.lost_ack_after_post[request_id] -= 1
            self.events.append(('lost_ack_after_post', request_id))
            raise OSError(f'connection dropped after request write ({request_id})')
        self.events.append(('post', request_id))
        return msg


def test_stateful_delivery_boundary_fakes_lost_ack_transient_error_out_of_order_reports(tmp_path):
    """Real Store + real git worktrees + real LabManager + FaultyMailbox + LabAgent:
    - Transient transport failure + lost acknowledgement after write still yields ONE custody record per exact revision.
    - Out-of-order sealed reports (branch B before branch A) route strictly to their exact (task, delivery) nodes.
    - Run 2B (missing MoE cache copy link) and Run 2C (LOG_INFV compile) Lab-intake diagnostics stay distinct from accept.
    - Real telemetry events record phase timings.
    """
    home = tmp_path / 'factory'
    mailbox_root = tmp_path / 'mailbox'
    real_mb = Mailbox(mailbox_root)
    faulty_mb = FaultyMailbox(real_mb)

    with Store(home) as store:
        checkout = store.home / 'agent-workspace' / 'llama'
        base = _init_repo(checkout)
        store.create_task(dict(
            task_id='t-deliv',
            objective='Stateful delivery boundary recovery',
            source=dict(subpath='llama', pre_integration_commit=base),
            constraints={'parallel': {'max_nodes': 2, 'worktrees': True}, 'lab_delivery': 'custody'},
            allowed_effects=['process.exec', 'workspace.read', 'workspace.write'],
        ))
        deliver_check = dict(
            outputs=[dict(name='delivery', kind='evidence', criteria=['Delivered source bundle.'])],
            ccs=[dict(cc='factory.lab_manager', outputs=['delivery'], checker=dict(tools=[]))],
            verifier=dict(review=False),
        )
        with store._transaction():
            _apply_patch(
                store,
                't-deliv',
                {
                    'add': [
                        _node(dict(node_id='deliver_a', kind='integrate', title='deliver A',
                                   depends_on=[], check=deliver_check), 0),
                        _node(dict(node_id='deliver_b', kind='integrate', title='deliver B',
                                   depends_on=[], check=deliver_check), 0),
                    ]
                },
                0,
                0,
                seed=True,
                planner='test',
            )

        # Create two real isolated node worktrees with distinct exact revisions (branch A and branch B).
        wt_a, fail_a = parallel.node_worktree(store, 't-deliv', 'deliver_a', checkout, base)
        assert fail_a is None and wt_a is not None
        (wt_a / 'engine.cpp').write_text('int eval_step() { return 4; } // branch A (2B)\n', encoding='utf-8')
        _git(wt_a, 'add', 'engine.cpp')
        _git(wt_a, 'commit', '-qm', 'branch A change')
        rev_a = _git(wt_a, 'rev-parse', 'HEAD')

        wt_b, fail_b = parallel.node_worktree(store, 't-deliv', 'deliver_b', checkout, base)
        assert fail_b is None and wt_b is not None
        (wt_b / 'engine.cpp').write_text('int eval_step() { return 4; } // branch B (2C)\n', encoding='utf-8')
        _git(wt_b, 'add', 'engine.cpp')
        _git(wt_b, 'commit', '-qm', 'branch B change')
        rev_b = _git(wt_b, 'rev-parse', 'HEAD')
        assert rev_a != rev_b

        manager = LabManager(store, mailbox=faulty_mb, route='mailbox')
        bundle_a = manager.source_bundle('t-deliv', wt_a, base, include_base=True)
        bundle_b = manager.source_bundle('t-deliv', wt_b, base, include_base=True)

        stock_subj = dict(kind='stock', identity=dict(name='stock'))
        pkg_a = manager.compose(
            't-deliv',
            lab_task(dict(stock=stock_subj, cache=bundle_a['subject'])),
            contract_id='star-deepseek-v2',
            node_id='deliver_a',
        )['package_id']
        pkg_b = manager.compose(
            't-deliv',
            lab_task(dict(stock=stock_subj, cache=bundle_b['subject'])),
            contract_id='star-deepseek-v2',
            node_id='deliver_b',
        )['package_id']

        idem_a = f'deliver_a:{rev_a[:12]}'
        idem_b = f'deliver_b:{rev_b[:12]}'
        run_id = manager._factory_run_id('t-deliv')
        req_id_a = request_id_for('t-deliv', idem_key=idem_a, run_id=run_id)
        req_id_b = request_id_for('t-deliv', idem_key=idem_b, run_id=run_id)

        # Inject transient error on open_request AND lost acknowledgement after write for deliver_a!
        faulty_mb.transient_open_failures[req_id_a] = 1
        faulty_mb.lost_ack_after_post[req_id_a] = 1

        # 1st attempt: transient network error before open_request
        with pytest.raises(OSError, match='transient network reset'):
            manager.send('t-deliv', pkg_a, idem_key=idem_a, wait_for_report=False)

        # 2nd attempt: open_request succeeds, request is written to mailbox, then ACK is lost!
        # LabManager reconciles the committed POST via thread() without duplicating the request.
        sent_a = manager.send('t-deliv', pkg_a, idem_key=idem_a, wait_for_report=False)
        assert sent_a['request_id'] == req_id_a
        assert ('transient_open_error', req_id_a) in faulty_mb.events
        assert ('lost_ack_after_post', req_id_a) in faulty_mb.events

        # Repeat retry is also idempotent — still one custody record for exact revision A.
        sent_a_again = manager.send('t-deliv', pkg_a, idem_key=idem_a, wait_for_report=False)
        assert sent_a_again['request_id'] == req_id_a

        # Send branch B cleanly.
        sent_b = manager.send('t-deliv', pkg_b, idem_key=idem_b, wait_for_report=False)
        assert sent_b['request_id'] == req_id_b

        # Prove mailbox has strictly ONE request directory per exact revision (no duplicates after lost ack).
        queued = sorted(real_mb.queued_requests())
        assert queued == sorted([req_id_a, req_id_b])

        # LabAgent accepts both, but finishes & posts OUT-OF-ORDER (branch B before slow branch A),
        # carrying realistic Spark native build/link diagnostics (Run 2C and Run 2B).
        lab = LabAgent(real_mb, name='tpc-spark-001', kind='operator', profile='spark-gb10', state=tmp_path / 'lab-state')
        lab.accept(req_id_a)
        lab.accept(req_id_b)

        # Out-of-order: branch B reports FIRST (Run 2C compile diagnostic)
        rep_b_body = good_report()
        rep_b_body['outcome'] = 'failed'
        rep_b_body['summary'] = 'native compile rejected in tools/server/server-context.cpp:1084 (LOG_INFV missing verbosity)'
        lab.report(req_id_b, rep_b_body)

        # Slow branch A reports SECOND (Run 2B link diagnostic)
        rep_a_body = good_report()
        rep_a_body['outcome'] = 'failed'
        rep_a_body['summary'] = 'native link rejected: undefined reference to llama_moe_cache::copy(..., bool)'
        lab.report(req_id_a, rep_a_body)

        # Receipt matching rejects mismatched node_id routing!
        with pytest.raises(Exception):
            manager.report('t-deliv', req_id_b, expected_node_id='deliver_a')

        # Exact (task, delivery) routing succeeds for both out-of-order reports.
        rep_b = manager.report('t-deliv', req_id_b, expected_node_id='deliver_b')
        rep_a = manager.report('t-deliv', req_id_a, expected_node_id='deliver_a')
        assert rep_b['valid'] is True
        assert rep_a['valid'] is True
        assert 'LOG_INFV' in rep_b['report']['summary']
        assert 'llama_moe_cache::copy' in rep_a['report']['summary']

        # Strictly one lab_request custody observation per exact revision (no duplicates from transient error or lost ack).
        req_obs = [
            o for o in store.dump('t-deliv')['observations']
            if o.get('kind') == 'lab_request' and o.get('values', {}).get('request_id') in {req_id_a, req_id_b}
        ]
        assert sorted(o['values']['request_id'] for o in req_obs) == sorted([req_id_a, req_id_b])
        assert len({o['values']['package_sha256'] for o in req_obs}) == 2

        # Failed Lab reports stay strictly distinct from performance 'accept' promotion.
        with pytest.raises(Exception):
            acceptance.validate_promotion(store, 't-deliv', [rep_a['obs_id']])

        # Telemetry recorded real lab.report events with timestamps and exact request_id attribution.
        events = telemetry.read_events(home, task_id='t-deliv')
        lab_events = [e for e in events if e.get('event') == 'lab.report']
        assert len(lab_events) >= 2
        assert {e.get('request_id') for e in lab_events} == {req_id_a, req_id_b}
        assert all(
            isinstance(e.get('ts'), (int, float)) and e.get('valid') is True and e.get('passed') is False
            for e in lab_events
        )


# ---------------------------------------------------------------------------
# 4. Preventive safeguards: live agent receipt reader tool + auto-finalize error telemetry
# ---------------------------------------------------------------------------

def test_preventive_safeguards_receipt_reader_tool_and_auto_finalize_telemetry(tmp_path, monkeypatch):
    """Prove regressions cannot hide silently again:
    - Live agents can paginate persisted truncated receipts via cc_read_receipt (with traversal blocked).
    - Unexpected errors inside deterministic_final() emit scheduler.auto_finalize_error telemetry.
    """
    # A. cc_read_receipt paginates persisted receipt safely and blocks path traversal.
    receipt_dir = tmp_path / 'tool-receipts'
    receipt_dir.mkdir()
    secret = tmp_path / 'secret.json'
    secret.write_text('{"secret": "nope"}', encoding='utf-8')
    sample = {'call': 'call-read-1', 'outputs': {'log': 'ABCDEFGHIJ' * 200}}
    (receipt_dir / 'rcpt123.json').write_text(json.dumps(sample), encoding='utf-8')

    events = asyncio.Queue()
    reader = _receipt_reader_tool(receipt_dir, events, agent_id='actor-test')

    bad = asyncio.run(reader.invoke({'receipt_id': '../secret'}))
    assert 'error' in bad

    page1 = asyncio.run(reader.invoke({'receipt_id': 'rcpt123', 'offset': 0, 'limit': 120}))
    assert page1['truncated'] is True
    assert len(json.dumps(page1, ensure_ascii=True)) <= MAX_TOOL_RESULT_CHARS
    page2 = asyncio.run(reader.invoke({'receipt_id': 'rcpt123', 'offset': 120, 'limit': 5000}))
    assert page2['truncated'] is False
    assert json.loads(page1['content'] + page2['content']) == sample

    # B. Unexpected exception in deterministic_final emits scheduler.auto_finalize_error instead of silent swallow.
    from jiuwenswarm.factory import node_finalize

    with Store(tmp_path / 'factory-tel') as store:
        store.create_task(dict(
            task_id='t-tel',
            objective='Verify auto_finalize error telemetry',
            constraints={'auto_finalize': True},
            allowed_effects=[],
        ))
        check = dict(
            outputs=[dict(name='result', kind='evidence', criteria=['Produced evidence.'])],
            ccs=[dict(cc=CC, outputs=['result'], checker=dict(tools=[]))],
            verifier=dict(review=True),
        )
        with store._transaction():
            _apply_patch(
                store,
                't-tel',
                {'add': [_node(dict(node_id='n1', kind='integrate', title='n1', depends_on=[], check=check), 0)]},
                0,
                0,
                seed=True,
                planner='test',
            )

        def boom(*_args, **_kwargs):
            raise TypeError('simulated signature drift')

        monkeypatch.setattr(scheduler, 'proposal_problems', boom)
        assert scheduler.auto_finalize_ready(store, 't-tel') == []
        err_events = [
            e for e in telemetry.read_events(store.home, task_id='t-tel')
            if e.get('event') == 'scheduler.auto_finalize_error'
        ]
        assert len(err_events) == 1
        assert err_events[0]['node_id'] == 'n1'
        assert 'TypeError: simulated signature drift' in err_events[0]['error']
