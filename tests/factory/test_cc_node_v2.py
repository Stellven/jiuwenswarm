import copy
import json
import pytest
import yaml

from jiuwenswarm.factory import node_contract, node_finalize
from jiuwenswarm.ccv2.roles import read_audience_roles


@pytest.fixture
def capsule(tmp_path, monkeypatch):
    from test_node_check_binding import THING, VERIFY
    from jiuwenswarm.factory import node_check
    folder = tmp_path / 'capsules' / 'thing'
    folder.mkdir(parents=True)
    decl = yaml.safe_load(THING)
    decl['materials'].update(validation={'path': 'CHECKER.md'}, roles={'path': 'roles.json'})
    (folder / 'cc.yaml').write_text(yaml.safe_dump(decl))
    (folder / 'METHOD.md').write_text('actor method')
    (folder / 'CHECKER.md').write_text('private planted fault; halt on BAD')
    (folder / 'run.py').write_text(VERIFY)
    roles = {'format': 'factory-roles/2', 'materials': {
        'validation': {'kind': 'reference', 'for': 'checker'}, 'method': {'kind': 'method', 'for': 'actor'},
        'roles': {'kind': 'reference', 'for': 'checker'}},
        'capabilities': {'verify': {'kind': 'tool', 'for': 'checker'}}}
    (folder / 'roles.json').write_text(json.dumps(roles))
    monkeypatch.setenv('FACTORY_HOME', str(tmp_path / 'factory'))
    original = node_check.capsule_folder
    monkeypatch.setattr(node_check, 'capsule_folder', lambda cc, roots=None: original(cc, roots or [folder.parent]))
    return folder


def contract():
    return dict(node_id='build', kind='build', objective='build the change', hands_to='deliver',
                outputs=[dict(name='change', kind='diff', criteria=['builds'])],
                ccs=[dict(cc='test.build_thing', outputs=['change'], checker={'tools': [
                    dict(tool='test.build_thing.verify', outputs=['change'], stage='native CC execution')]})], verifier={'review': True})


def test_refuse_v1():
    assert node_contract.problems({'format': 'factory.node-contracts/1'}) == [
        'node contract format 1 uses per-output verifiers; convert it with scripts/factory/convert_node_contracts.py']


def test_kits_are_sealed_and_role_scoped(capsule):
    from jiuwenswarm.factory.cc_roles import actor_kit, checker_kit
    actor = actor_kit('test.build_thing')
    checker = checker_kit('test.build_thing')
    assert set(actor['materials']) == {'method'} and actor['capabilities'] == []
    assert checker['rules'] == 'validation' and checker['capabilities'] == ['verify']
    from pathlib import Path
    rules = Path(checker['materials']['validation'])
    (capsule / 'CHECKER.md').write_text('later')
    assert 'private planted fault' in rules.read_text()


def test_v1_roles_name_capsule(capsule):
    (capsule / 'roles.json').write_text('{"format":"factory-roles/1","capabilities":{},"materials":{}}')
    with pytest.raises(ValueError, match='test.build_thing.*factory-roles/1'):
        read_audience_roles(yaml.safe_load((capsule / 'cc.yaml').read_text()), capsule)


@pytest.mark.parametrize(('mutation', 'reason'), [
    (lambda n: n['ccs'].append(n['ccs'][0]), 'duplicate'),
    (lambda n: n['ccs'][0].update(outputs=['absent']), 'no output'),
    (lambda n: n['ccs'][0]['checker']['tools'][0].update(tool='test.other.verify'), 'of test.build_thing'),
    (lambda n: n['ccs'][0]['checker']['tools'][0].pop('tool'), 'tool'),
    (lambda n: n.pop('verifier'), 'verifier'),
])
def test_node_validation(capsule, mutation, reason):
    n = contract()
    assert not node_finalize.shape_problems(n)
    mutation(n)
    assert reason in ' '.join(node_finalize.shape_problems(n))


@pytest.mark.parametrize(('mutation', 'reason'), [
    (lambda n: n['ccs'].clear(), 'ccs'),
    (lambda n: n['ccs'][0].update(checker={'tools': []}), 'tool'),
    (lambda n: n['ccs'][0]['checker']['tools'][0].update(stage='fixture'), 'stage'),
    (lambda n: n['verifier'].update(review=False), 'review'),
])
def test_revision_floor(capsule, mutation, reason):
    n = dict(contract(), stage='preliminary')
    final = dict(copy.deepcopy(n), stage='final')
    assert not node_finalize.check_final(n, final)
    mutation(final)
    assert reason in ' '.join(node_finalize.check_final(n, final))


def test_checker_rules_and_tool_ownership(capsule):
    roles_path = capsule / 'roles.json'
    roles = json.loads(roles_path.read_text())
    roles['capabilities']['verify']['for'] = 'both'
    roles_path.write_text(json.dumps(roles))
    assert 'checker-only' in ' '.join(node_finalize.shape_problems(contract()))
    roles['materials']['validation']['for'] = 'actor'
    roles_path.write_text(json.dumps(roles))
    assert 'CHECKER.md' in ' '.join(node_finalize.shape_problems(contract()))


class Judge:
    identity = 'fixture reviewer'

    def __init__(self):
        self.calls = []
        self.verdict = 'pass'
        self.issues = []
        self.output_status = 'pass'
        self.rules = [dict(rule='good', status='pass', evidence='a.c')]

    def __call__(self, prompt, *, role, workspace):
        packet = json.loads(prompt.split('\n')[-1])
        self.calls.append((role, packet))
        if role == 'checker':
            if 'change' in packet['outputs']:
                source = workspace / 'candidates/change/a.c'
                assert source.read_text() == 'int good;\n'
                source.write_text('private helper edit')
            return json.dumps(dict(verdict=self.verdict, rules=self.rules,
                                   findings=[] if self.verdict != 'fail' else [
                                       dict(severity='blocker', what='Fix the candidate source', evidence='a.c')]))
        return json.dumps(dict(verdict='pass', outputs=[
            dict(output=k, status=self.output_status, evidence='candidate') for k in packet['artifacts']], issues=self.issues))


@pytest.fixture
def run_node(capsule, store, tmp_path):
    from jiuwenswarm.factory.node_check import NodeChecks
    from test_node_check_binding import new_task
    from test_node_check import git
    checkout = tmp_path / 'repo'
    checkout.mkdir()
    git(checkout, 'init', '-q')
    (checkout / 'a.c').write_text('int base;\n')
    git(checkout, 'add', '-A')
    git(checkout, 'commit', '-q', '-m', 'base')
    (checkout / 'a.c').write_text('int good;\n')
    node = contract()
    delivery = dict(node_id='deliver', kind='deliver', objective='deliver', hands_to='lab_manager',
                    predecessors=['build'], outputs=[dict(name='request', kind='lab_request')],
                    ccs=[dict(cc='test.build_thing', outputs=['request'], checker={'tools': []})], verifier={'review': False})
    new_task(store, tmp_path, 'parts', dict(format=node_contract.FORMAT, nodes=[node, delivery]))
    judge = Judge()
    return NodeChecks(store, reviewer=judge, ccs_roots=[capsule.parent]), judge, checkout


def check(rig, selector):
    checks, _, repo = rig
    return checks.start('parts', 'build', output=selector, candidates={'change': dict(checkout=str(repo))},
                        step_claim='source updated' if selector != 'node' else None, background=False)


def test_separate_verdict_packets_and_closure(run_node, store):
    from jiuwenswarm.factory.node_check import node_verdict, signoffs
    from test_node_check_binding import node_of, update
    checks, judge, repo = run_node
    with pytest.raises(ValueError, match='passing sign-off'):
        check(run_node, 'node')
    part = check(run_node, 'cc:test.build_thing')
    assert part['passed'], part['reason']
    assert part['session_id'] and part['release'] and part['kit_version']['validation'] and part['tool_rows']
    assert 'private planted fault' in str(judge.calls[0]) and 'contract' not in judge.calls[0][1]
    assert judge.calls[0][1]['output_scope'] == {
        'change': dict(criteria=['builds'], tools=[
            dict(verifier='test.build_thing.verify', stage='native CC execution'),
        ]),
    }
    assert (repo / 'a.c').read_text() == 'int good;\n'
    with pytest.raises(ValueError, match='node verdict'):
        update(store, 'parts', node_id='build', state='done', evidence_ids=[part['obs_id']])
    verdict = check(run_node, 'node')
    assert verdict['passed'], verdict['reason']
    assert verdict['session_id'] != part['session_id']
    assert [r for r, p in judge.calls] == ['checker', 'node_verifier']
    packet = judge.calls[-1][1]
    assert {'artifacts', 'traces', 'result', 'contract'} <= packet.keys()
    assert 'private planted fault' not in str(packet) and 'tool_rows' not in str(packet)
    node = node_of(store, 'parts', 'build')
    assert signoffs(store, 'parts', node)['test.build_thing']['passed']
    assert node_verdict(store, 'parts', node)['issues'] == []
    assert check(run_node, 'node')['obs_id'] == verdict['obs_id'] and len(judge.calls) == 2
    (repo / 'a.c').write_text('int changed;\n')
    with pytest.raises(ValueError, match='changed|no longer'):
        update(store, 'parts', node_id='build', state='done', evidence_ids=[part['obs_id'], verdict['obs_id']])
    (repo / 'a.c').write_text('int good;\n')
    update(store, 'parts', node_id='build', state='done', evidence_ids=[part['obs_id'], verdict['obs_id']])


def test_model_api_runs_separate_jiuwen_review_agents(run_node, store, monkeypatch):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread
    from openjiuwen.harness.deep_agent import DeepAgent

    from jiuwenswarm.factory import node_check
    from test_node_check_binding import update

    requests, sessions = [], []
    invoke = DeepAgent.invoke

    async def record(agent, inputs, **kwargs):
        sessions.append((agent, inputs['conversation_id']))
        return await invoke(agent, inputs, **kwargs)

    class ModelEndpoint(BaseHTTPRequestHandler):
        def do_POST(self):
            data = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            requests.append((self.path, data))
            role = data['messages'][0]['content'].splitlines()[0]
            packet = json.loads(data['messages'][-1]['content'].splitlines()[-1])
            if role == 'checker':
                verdict = dict(verdict='pass', rules=[dict(rule='good', status='pass', evidence='a.c')], findings=[])
            else:
                verdict = dict(verdict='pass', outputs=[
                    dict(output=name, status='pass', evidence='a.c') for name in packet['artifacts']], issues=[])
            answer = dict(id='completion-fixture', object='chat.completion', created=1, model='review-fixture',
                          choices=[dict(index=0, finish_reason='stop',
                                        message=dict(role='assistant', content=json.dumps(verdict)))])
            body = json.dumps(answer).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    monkeypatch.setattr(DeepAgent, 'invoke', record)
    monkeypatch.delenv('FACTORY_REVIEW_CMD', raising=False)
    monkeypatch.setenv('FACTORY_REVIEW_MODEL', 'review-fixture')
    with ThreadingHTTPServer(('127.0.0.1', 0), ModelEndpoint) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            monkeypatch.setenv('FACTORY_REVIEW_OPENAI_BASE_URL', f'http://127.0.0.1:{server.server_port}/v1')
            checks, _, _ = run_node
            checks._reviewer = None
            part = check(run_node, 'cc:test.build_thing')
            assert part['passed'], part['reason']
            verdict = check(run_node, 'node')
            assert verdict['passed'], verdict['reason']
            assert part['reviewer'] == verdict['reviewer'] == node_check.default_reviewer().identity
            update(store, 'parts', node_id='build', state='done', evidence_ids=[part['obs_id'], verdict['obs_id']])
        finally:
            server.shutdown()
            thread.join()
    assert sessions[0][0] is not sessions[1][0]
    assert [(agent.card.id, session) for agent, session in sessions] == [
        ('factory-checker', part['session_id']), ('factory-node_verifier', verdict['session_id'])]
    assert part['session_id'] != verdict['session_id']
    assert [path for path, _ in requests] == ['/v1/chat/completions'] * 2
    prompts = [entry['messages'][0]['content'] for _, entry in requests]
    assert [prompt.splitlines()[0] for prompt in prompts] == ['checker', 'node_verifier']
    assert all(node_check.REVIEW_EVIDENCE_BOUNDARY in prompt for prompt in prompts)
    checker_query = requests[0][1]['messages'][-1]['content']
    assert 'The standalone node verifier judges the combined output.' in checker_query


def test_failed_tool_stops_checker_and_goes_to_actor(run_node, store):
    from jiuwenswarm.factory.node_check import part_failures
    from test_node_check_binding import node_of
    checks, judge, repo = run_node
    (repo / 'a.c').write_text('int BAD;\n')
    failed = check(run_node, 'cc:test.build_thing')
    assert failed['outcome'] == 'fail', failed['reason']
    assert judge.calls == [] and failed['findings']
    public, = part_failures(store, 'parts', node_of(store, 'parts', 'build'))
    assert public['obs_id'] == failed['obs_id'] and public['findings'] == failed['findings']
    finding, = public['findings']
    assert finding['tool'] == 'test.build_thing.verify'
    assert finding['evidence'] == failed['measurements'][0]['obs_id']
    assert finding['checks'][0]['name'] == 'no_bad_marker'
    assert finding['checks'][0]['status'] == 'fail'
    assert not {'agent_reply', 'kit_version', 'measurements'} & public.keys()
    with pytest.raises(ValueError, match='passing sign-off'):
        check(run_node, 'node')


def test_checker_cant_tell_is_infrastructure(run_node, store):
    from jiuwenswarm.factory.node_check import part_failures
    from test_node_check_binding import node_of
    run_node[1].verdict = 'cant_tell'
    result = check(run_node, 'cc:test.build_thing')
    assert result['outcome'] == 'error' and 'cant_tell' in result['reason']
    assert result.get('error_kind') == 'missing_input'
    assert len(run_node[1].calls) == 1
    assert not part_failures(store, 'parts', node_of(store, 'parts', 'build'))
    with pytest.raises(ValueError, match='passing sign-off'):
        check(run_node, 'node')


def test_checker_returns_confirmed_defect_alongside_missing_evidence(run_node, store):
    from jiuwenswarm.factory.node_check import part_failures
    from test_node_check_binding import node_of

    judge = run_node[1]
    judge.verdict = 'cant_tell'
    judge.rules = [
        dict(rule='disabled path', status='fail', evidence='a.c performs a lookup before the gate'),
        dict(rule='runtime evidence', status='cant_tell', evidence='Lab run pending'),
    ]

    result = check(run_node, 'cc:test.build_thing')

    assert result['outcome'] == 'fail' and not result['passed']
    assert result['agent_reply']['rules'] == judge.rules
    failure, = part_failures(store, 'parts', node_of(store, 'parts', 'build'))
    finding, = failure['findings']
    assert finding['what'] == 'Failed checker rule: disabled path'
    assert finding['evidence'] == judge.rules[0]['evidence']


@pytest.mark.parametrize('output_field', [{}, {'output': None}])
def test_blocker_and_output_status_decide_node(run_node, store, monkeypatch, output_field):
    from jiuwenswarm.factory.node_check import node_verdict
    from test_node_check_binding import node_of
    assert check(run_node, 'cc:test.build_thing')['passed']
    judge = run_node[1]
    issue = dict(severity='blocker', what='incorrect change', evidence='a.c', likely_cause='work')
    judge.issues = [issue | output_field]
    monkeypatch.setattr(run_node[0], '_call_verifier', lambda *args: pytest.fail('node verifier ran a CC tool'))
    result = check(run_node, 'node')
    assert result['outcome'] == 'fail' and result['issues'] == [issue]
    assert node_verdict(store, 'parts', node_of(store, 'parts', 'build'))['issues'] == [issue]


def test_command_role_cap_network_and_disposable_workspace(tmp_path):
    import sys
    from jiuwenswarm.factory.node_check import CommandReviewer
    reviewer = CommandReviewer([sys.executable, '-c',
        'import json, os, resource, socket\n'
        'try: socket.socket()\n'
        'except PermissionError: offline=True\n'
        'else: offline=False\n'
        'open("private", "w").write("helper ran")\n'
        'print(json.dumps([os.environ["FACTORY_REVIEW_ROLE"],offline,resource.getrlimit(resource.RLIMIT_AS)[0]]))'])
    role, offline, cap = json.loads(reviewer('fixture', role='checker', workspace=tmp_path))
    assert role == 'checker' and offline and cap > 0
    assert (tmp_path / 'private').read_text() == 'helper ran'
    read = CommandReviewer([sys.executable, '-c', 'import os;print(os.environ["FACTORY_REVIEW_ROLE"])'])
    assert read('fixture', role='node_verifier', workspace=tmp_path).strip() == 'node_verifier'


def test_required_cap_missing(monkeypatch, tmp_path):
    import shutil
    from jiuwenswarm.factory.node_check import CommandReviewer, ExecutionError
    which = shutil.which
    monkeypatch.setattr(shutil, 'which', lambda name: None if name == 'prlimit' else which(name))
    with pytest.raises(ExecutionError, match='prlimit'):
        CommandReviewer(['false'])('fixture', role='checker', workspace=tmp_path)


def test_conversion_preserves_policy_and_rejects_loss():
    from scripts.factory.convert_node_contracts import convert
    n = contract()
    n.pop('ccs')
    n.pop('verifier')
    n['outputs'].append(dict(name='other', kind='diff'))
    n['verifiers'] = [dict(output=name, verifier='test.build_thing.verify', stage='compile', review='advisory')
                      for name in ['change', 'other']]
    doc = dict(format='factory.node-contracts/1', nodes=[n])
    new = convert(doc)['nodes'][0]
    assert new['verifier'] == {'review': True}
    assert new['ccs'] == [dict(cc='test.build_thing', outputs=['change', 'other'],
                               checker={'tools': [
                                   dict(tool='test.build_thing.verify', stage='compile', outputs=[name])
                                   for name in ['change', 'other']]})]
    n['verifiers'].append(n['verifiers'][0])
    with pytest.raises(ValueError, match='duplicate checker tool'):
        convert(doc)


def test_trace_packet_reads_only_the_current_attempt(run_node, store):
    import hashlib
    import time
    checks, judge, repo = run_node
    now = time.time()
    events = []
    for turn, node, when in [(1, 'build', 0), (2, 'deliver', now), (3, 'build', now)]:
        events.extend([dict(event='turn.start', t=when, turn=turn, query=json.dumps({'node_id': node})),
                       dict(event_type='chat.tool_call', t=when, tool_call={
                           'name': 'fixture.inspect', 'arguments': {}, 'tool_call_id': str(turn)}),
                       dict(event_type='chat.tool_result', t=when, tool_call_id=str(turn), result=f'result-{turn}'),
                       dict(event='turn.end', t=when, turn=turn)])
    folder = store.home / 'sessions'
    folder.mkdir(exist_ok=True)
    (folder / 'parts.jsonl').write_text(''.join(json.dumps(e) + '\n' for e in events))
    store.create_attempt('parts', dict(kind='build', idem_key='fixture', fingerprint='xx', request={'node_id': 'build'},
                                      history=[dict(state='queued', created=now)]))
    part = check(run_node, 'cc:test.build_thing')
    assert part['passed']
    assert check(run_node, 'node')['passed']
    traces = judge.calls[-1][1]['traces']
    assert traces['turns'] == [3]
    assert [e['event'] for e in traces['events']] == ['turn.start', 'turn.end']
    history, = traces['step_history']
    assert history['step_claim'] == 'source updated'
    assert history['receipt'] == part['obs_id']
    assert traces['tool_results'] == [dict(call_id='3', result_sha256=hashlib.sha256(b'result-3').hexdigest())]
    assert traces['jobs'][0]['kind'] == 'build'
    assert traces['step_claims'] == {'test.build_thing': 'source updated'}


def test_host_rejects_a_failed_evidence_link_before_any_review(capsule, store, tmp_path):
    from jiuwenswarm.factory.node_check import CheckError, NodeChecks
    from test_node_check_binding import new_task
    n = contract()
    n['outputs'] = [dict(name='records', kind='evidence', criteria=['From this node'])]
    n['ccs'][0].update(outputs=['records'], checker={'tools': []})
    delivery = dict(node_id='deliver', kind='deliver', objective='deliver', hands_to='lab_manager',
                    predecessors=['build'], outputs=[dict(name='request', kind='lab_request')],
                    ccs=[dict(cc='test.build_thing', outputs=['request'], checker={'tools': []})], verifier={'review': False})
    new_task(store, tmp_path, 'links', dict(format=node_contract.FORMAT, nodes=[n, delivery]))
    foreign = store.append_observation('links', dict(kind='fixture', values=dict(node_id='deliver')))
    candidate = {'records': {'refs': {'evidence_ids': [foreign['obs_id']]}}}
    judge = Judge()
    checks = NodeChecks(store, reviewer=judge, ccs_roots=[capsule.parent])
    part = checks.start('links', 'build', 'cc:test.build_thing', candidates=candidate, step_claim='part ready',
                        background=False)
    assert part['outcome'] == 'fail' and 'not linked' in part['findings'][0]['what']
    assert part['agent_reply'] is None and not judge.calls
    assert part['evidence_rejection']['unlinked_ids'] == [foreign['obs_id']]
    with pytest.raises(CheckError, match='needs a passing sign-off'):
        checks.start('links', 'build', 'node', candidates=candidate, background=False)
    assert not judge.calls


def test_observed_failed_output_blocks_agent_pass(run_node):
    assert check(run_node, 'cc:test.build_thing')['passed']
    run_node[1].output_status = 'fail'
    assert check(run_node, 'node')['outcome'] == 'fail'


def test_stale_candidate_queries_invalidate_affected_cc_only(capsule, store, tmp_path):
    import shutil
    from jiuwenswarm.factory.node_check import NodeChecks, signoffs, node_verdict
    from test_node_check_binding import new_task, node_of
    second = capsule.parent / 'other'
    shutil.copytree(capsule, second)
    declaration = second / 'cc.yaml'
    declaration.write_text(declaration.read_text().replace('test.build_thing', 'test.other'))
    n = contract()
    n['outputs'] = [dict(name=name, kind='evidence') for name in ('summary', 'receipt')]
    n['ccs'] = [dict(cc=cc, outputs=[name], checker={'tools': []})
                for cc, name in [('test.build_thing', 'summary'), ('test.other', 'receipt')]]
    delivery = dict(node_id='deliver', kind='deliver', objective='deliver', hands_to='lab_manager',
                    predecessors=['build'], outputs=[dict(name='request', kind='lab_request')],
                    ccs=[dict(cc='test.build_thing', outputs=['request'], checker={'tools': []})], verifier={'review': False})
    new_task(store, tmp_path, 'twoparts', dict(format=node_contract.FORMAT, nodes=[n, delivery]))
    checks = NodeChecks(store, reviewer=Judge(), ccs_roots=[capsule.parent])
    candidates = {}
    for cc in n['ccs']:
        name, = cc['outputs']
        obs = store.append_observation('twoparts', dict(values=dict(node_id='build', text=name)))
        inputs = dict(refs=dict(evidence_ids=[obs['obs_id']]))
        row = checks.start('twoparts', 'build', 'cc:' + cc['cc'], candidates={name: inputs},
                           step_claim=name, background=False)
        assert row['passed'], row['reason']
        candidates[name] = inputs
    result = checks.start('twoparts', 'build', 'node', candidates=candidates, background=False)
    assert result['passed'], result['reason']
    replacement = store.append_observation('twoparts', dict(values=dict(node_id='build', text='revised')))
    checks.reviewer.verdict = 'fail'
    row = checks.start('twoparts', 'build', 'cc:test.other',
                       candidates={'receipt': {'refs': {'evidence_ids': [replacement['obs_id']]}}},
                       step_claim='replaced receipt', background=False)
    assert row['outcome'] == 'fail'
    node = node_of(store, 'twoparts', 'build')
    parts = signoffs(store, 'twoparts', node)
    assert parts['test.build_thing']['passed'] and not parts['test.other']['passed']
    assert node_verdict(store, 'twoparts', node) is None


def test_actor_status_keeps_private_checker_rules_out(run_node):
    checks, judge, repo = run_node
    row = check(run_node, 'cc:test.build_thing')
    assert row['agent_reply']['rules']
    public = checks.status('parts', 'build')['signoffs']['test.build_thing']
    assert public['obs_id'] == row['obs_id'] and public['passed']
    assert not {'agent_reply', 'kit_version', 'subjects', 'measurements'} & public.keys()


def test_frozen_kit_survives_source_removal(run_node, capsule, store):
    import shutil
    from jiuwenswarm.factory.final_binding import freeze_binding
    from test_node_check_binding import update
    checks, judge, repo = run_node
    freeze_binding(store, 'parts', 'build', ccs_roots=[capsule.parent])
    shutil.rmtree(capsule)
    part = check(run_node, 'cc:test.build_thing')
    assert part['passed'], part['reason']
    verdict = check(run_node, 'node')
    assert verdict['passed'], verdict['reason']
    graph = update(store, 'parts', node_id='build', state='done', evidence_ids=[part['obs_id'], verdict['obs_id']])
    assert next(n for n in graph['nodes'] if n['node_id'] == 'build')['state'] == 'done'


def test_queued_checkers_and_verifier_use_reserved_roots_and_request_home(run_node, store, capsule, monkeypatch):
    import shlex
    import sys
    import time
    from jiuwenswarm.factory.node_check import NodeChecks
    script = """import json, os, sys
packet = json.loads(sys.stdin.read().splitlines()[-1])
role = os.environ['FACTORY_REVIEW_ROLE']
assert role == packet['role']
if role == 'checker':
    rows = [dict(rule=packet['rules'], status='pass', evidence='read candidate')]
    result = dict(verdict='pass', rules=rows, findings=[])
else:
    rows = [dict(output=k, status='pass', evidence='read diff') for k in packet['artifacts']]
    result = dict(verdict='pass', outputs=rows, issues=[])
print(json.dumps(result))
"""
    monkeypatch.setenv('FACTORY_REVIEW_CMD', shlex.join([sys.executable, '-c', script]))
    monkeypatch.setenv('FACTORY_TASK_ID', 'foreign-task')
    checks = NodeChecks(store, ccs_roots=[capsule.parent])
    for selector in ['cc:test.build_thing', 'node']:
        queued = checks.start('parts', 'build', selector, candidates={'change':{'checkout':str(run_node[2])}},
                              step_claim='changed source' if selector != 'node' else None)
        assert queued['state'] == 'running'
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            status = checks.status('parts', 'build')
            if selector not in status['running']:
                break
            time.sleep(0.05)
        log = (checks._root() / queued['check_id'] / 'worker.log').read_text()
        row = status['signoffs'].get('test.build_thing') if selector != 'node' else status['node_verdict']
        assert row and row['passed'], (row, log)


def test_replaying_a_reserved_node_verdict_preserves_the_original_session(run_node, monkeypatch):
    from jiuwenswarm.factory import node_check
    checks, judge, repo = run_node
    assert check(run_node, 'cc:test.build_thing')['passed']
    monkeypatch.setattr(node_check, '_spawn', lambda *a, **kw: None)
    queued = checks.start('parts', 'build', 'node', candidates={'change':{'checkout':str(repo)}})
    req = json.loads((checks._root() / queued['check_id'] / 'request.json').read_text())
    one = checks._decide(req)
    two = checks._decide(req)
    assert one['passed'] and one['obs_id'] == two['obs_id'] and one['session_id'] == two['session_id']
    assert sum(role == 'node_verifier' for role, _ in judge.calls) == 1


def test_converted_semantic_evidence_gets_a_node_judge():
    from scripts.factory.convert_node_contracts import convert
    node = contract()
    del node['ccs'], node['verifier']
    node['outputs'][0]['kind'] = 'evidence'
    node['verifiers'] = [{'output':'change'}]
    migrated = convert(dict(format='factory.node-contracts/1', nodes=[node]), {'build':['test.build_thing']})
    assert migrated['nodes'][0]['verifier']['review']


def test_done_node_retains_accepted_as_written_final_after_revision(run_node, store):
    from pathlib import Path
    from jiuwenswarm.factory import taskgraph, node_check
    from test_node_check_binding import update, node_of
    part = check(run_node, 'cc:test.build_thing')
    verdict = check(run_node, 'node')
    update(store, 'parts', node_id='build', state='done', evidence_ids=[part['obs_id'], verdict['obs_id']])
    path = Path(store.get_task('parts')['contract_id'])
    doc = json.loads(path.read_bytes())
    doc['extensions'][node_contract.EXTENSION]['nodes'][0]['objective'] += ' Revised for future work.'
    path.write_text(json.dumps(doc))
    taskgraph.operator_revise(store, 'parts', 'update future objective')
    accepted = node_check.accepted_output(store, 'parts', node_of(store, 'parts', 'build'), 'change')
    assert accepted['node_verdict'] == verdict['obs_id']
