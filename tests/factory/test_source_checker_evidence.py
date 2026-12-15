"""Source Workbench sign-offs use complete, bounded evidence before model spend."""
import hashlib
import json
from uuid import UUID

import pytest

from jiuwenswarm.factory import source_check_evidence as evidence


PATH = 'src/file.c'
PIN = '1' * 64
BEFORE = '2' * 64
AFTER = '3' * 64


def backend(index, capability='read', *, path=PATH, outcome='ok'):
    return dict(call_id=str(UUID(int=index)), seq=index, ts=float(index), capsule=evidence.CC,
                capability=f'source_workbench.{capability}', outcome=outcome,
                error_code=None if outcome == 'ok' else 'PERSISTENCE_FAILED',
                source_inputs={'path': path})


def source(index, capability='read', *, path=PATH, digest=AFTER, before=BEFORE):
    result = dict(path=path, sha256=digest, bytes=12, next_offset=None)
    inputs = dict(path=path)
    if capability in ('write', 'edit'):
        result['before_sha256'] = before
        inputs['expected_sha256'] = before
    return dict(call_id=str(UUID(int=index)), producer=evidence.CC, release=PIN, capability=capability,
                started=float(index), finished=float(index),
                request_sha256='4' * 64, receipt_sha256='5' * 64, inputs=inputs, outputs={'result': result})


def packet(*, claimed=AFTER, calls=()):
    file = dict(path=PATH, sha256=claimed)
    if calls:
        file['bounded_read_call_ids'] = list(calls)
    return dict(reviewing_release=PIN, step_claim='Read source', artifact_sources={},
                outputs={'source': dict(kind='evidence', records=[{'values': {'source_files': [file]}}])})


def trace(calls=(), results=()):
    return dict(node_id='source', since=0, calls=list(calls), tool_results=list(results))


def project(packet, trace, receipts):
    return evidence.project(packet, trace, receipts.__getitem__)


def test_repeated_success_is_counted_and_cited_receipt_is_authenticated():
    calls = [backend(i) for i in range(1, 2501)]
    receipts = {row['call_id']: source(i) for i, row in enumerate(calls, 1)}
    submission = packet(calls=[calls[0]['call_id']])
    small, problems = project(submission, trace(calls[:5]), receipts)
    large, large_problems = project(submission, trace(calls), receipts)
    assert not problems and not large_problems
    assert large['history_counts']['calls'] == 2500
    assert large['read_versions'][0]['observations'] == 2500
    assert calls[0]['call_id'] in {r['call'] for r in large['receipts']}
    assert len(json.dumps(large)) < len(json.dumps(small)) + 100


def test_early_failure_and_unknown_observation_are_never_hidden_by_read_selection():
    calls = [backend(1, path='elsewhere', outcome='error'), *[backend(i) for i in range(2, 40)]]
    receipts = {row['call_id']: source(i) for i, row in enumerate(calls[1:], 2)}
    calls.append(backend(40, outcome='unknown'))
    shown, problems = project(packet(), trace(calls), receipts)
    assert {row['call_id'] for row in shown['incidents']} == {calls[0]['call_id'], calls[-1]['call_id']}
    assert problems


def test_stale_cited_read_cannot_authenticate_current_file_version():
    calls = [backend(1), backend(2)]
    receipts = {calls[0]['call_id']: source(1, digest=BEFORE), calls[1]['call_id']: source(2)}
    shown, problems = project(packet(claimed=BEFORE, calls=[calls[0]['call_id']]), trace(calls), receipts)
    assert problems
    assert {row['file']['sha256'] for row in shown['read_versions']} == {BEFORE, AFTER}
    assert shown['read_versions'][-1]['latest']['call'] == calls[-1]['call_id']


def test_nonzero_read_page_requires_an_authenticated_prefix_and_the_exact_lines():
    content = 'héllo\nsecond\nthird\n'.encode()
    digest = hashlib.sha256(content).hexdigest()
    offset = len('héllo\n'.encode())
    calls = [backend(1), backend(2)]
    receipts = {}
    for i, (start, end) in enumerate(((0, offset), (offset, len(content))), 1):
        receipt = source(i, digest=digest)
        receipt['inputs'].update(offset=start, limit=end - start)
        receipt['outputs']['result'].update(bytes=len(content), text=content[start:end].decode(),
                                           next_offset=end if end < len(content) else None)
        receipts[receipt['call_id']] = receipt
    candidate = packet(claimed=digest)
    file = candidate['outputs']['source']['records'][0]['values']['source_files'][0]
    file['bounded_reads'] = [dict(receipt_id=calls[1]['call_id'], start_line=2, end_line=3)]

    shown, problems = project(candidate, trace(calls), receipts)
    assert not problems
    assert shown['read_versions'][0]['latest']['verified_lines'] == {'2': 'second', '3': 'third'}
    assert project(candidate, trace(calls[1:]), receipts)[1]
    file['bounded_reads'][0]['start_line'] = 1
    assert project(candidate, trace(calls), receipts)[1]


def test_distinct_writes_are_retained_once_even_when_the_same_transition_repeats():
    calls = [backend(i, 'write') for i in range(1, 4)]
    receipts = {row['call_id']: source(i, 'write', digest=digest, before=before)
                for i, (row, before, digest) in enumerate(zip(calls, (BEFORE, AFTER, BEFORE),
                                                               (AFTER, BEFORE, AFTER)), 1)}
    alias = dict(call_id='actor-call', cc=evidence.CC, capability='write', time=.9)
    result = dict(call_id='actor-call', call=calls[0]['call_id'], status='success', state='succeeded')
    submission = packet()
    submission['outputs']['source'] = {'kind': 'diff', 'diff_sha256': AFTER, 'head': BEFORE,
        'file_versions': {PATH: {'base_sha256': BEFORE, 'candidate_sha256': AFTER}}}
    submission['tool_rows'] = [dict(tool=f'{evidence.CC}.verify_change', output='source', status='pass',
        verified_diff=dict(sha256=AFTER, head=BEFORE, observation='measurement'))]
    shown, problems = project(submission, trace([alias, *calls], [result]), receipts)
    assert not problems
    assert [row['call'] for row in shown['receipts']] == [row['call_id'] for row in calls]
    assert shown['receipts'][0]['transcript_call_ids'] == ['actor-call']


def test_missing_citation_is_not_replaced_by_a_successful_read_of_same_path():
    call = backend(1)
    _, problems = project(packet(calls=['missing']), trace([call]), {call['call_id']: source(1)})
    assert problems


def test_cited_source_find_is_linked_to_inline_host_evidence():
    from jiuwenswarm.factory.node_check import _tool_trace

    read = backend(1)
    find = dict(call_id='find-call', cc=evidence.CC, capability='find', time=2,
                source_inputs={'path': PATH, 'start_line': 7})
    payload = dict(path=PATH, sha256=AFTER, lines=[dict(line=7, text='int a;')], next_line=None)
    observed = _tool_trace('find-call', dict(status='success', result=dict(isError=False, content=[
        dict(type='text', text=json.dumps(payload))])), source_audit=True, source_find=True)
    shown, problems = project(packet(calls=['find-call']), trace([read, find], [observed]),
                              {read['call_id']: source(1)})
    assert not problems
    receipt, = shown['source_finds']
    assert receipt['corroborating_read'] == read['call_id']
    assert receipt['evidence']['lines'] == payload['lines']


def test_overflow_and_audit_are_persisted_before_model_spend(store, monkeypatch):
    store.create_task({'task_id': 'source-review', 'objective': 'Review source evidence'})
    from jiuwenswarm.factory import node_check

    monkeypatch.setattr(evidence, 'MAX_TRACE_BYTES', 64)
    request = dict(task_id='source-review', node_id='source', key='6' * 64, request_seq=1,
                   binding='7' * 64, candidates={'source': '8' * 64})
    values = {}
    rows = [backend(i, outcome='error') for i in range(1, 8)]
    submission = packet()
    submission['outputs']['source'] = dict(kind='diff', diff_sha256=AFTER, head=BEFORE)
    submission['tool_rows'] = [dict(tool=f'{evidence.CC}.verify_change', output='source', status='pass',
        verified_diff=dict(sha256=AFTER, head=BEFORE, observation='measurement'))]
    with pytest.raises(evidence.CoverageError) as error:
        node_check.NodeChecks(store)._bound_source_checker(request, values, submission, trace(rows))
    assert error.value.code == 'source_evidence_budget'
    artifact = values['source_checker_audit']
    data = store.artifact_bytes('source-review', artifact['artifact_id'])
    assert hashlib.sha256(data).hexdigest() == artifact['sha256']
    saved = json.loads(data)
    assert saved['traces']['calls'] == rows
    assert len(saved['projection']['incidents']) == len(rows)


def test_source_checker_declines_same_unjudgeable_request_before_reviewer(store):
    from jiuwenswarm.factory.node_check import review_inconclusive
    from test_muse_evidence_bindings import contract
    from test_node_check_integration import isolated_node

    scope = dict(node_id='sources', kind='inspect', objective='Read engine source',
                 outputs=[dict(name='map', kind='evidence')],
                 ccs=[dict(cc=evidence.CC, outputs=['map'], checker={'tools': []})], verifier={'review': True})
    runner = isolated_node(store, contract(), scope)
    record = store.append_observation('task', dict(kind='source_map', values={
        'node_id': 'sources', 'source_files': [dict(path=PATH, sha256=AFTER, bounded_read_call_ids=['missing'])]}))
    args = dict(candidates={'map': {'refs': {'evidence_ids': [record['obs_id']]}}},
                step_claim='Read the exact source snapshot', background=False)
    result = runner.start('task', 'sources', 'cc:' + evidence.CC, **args)
    assert result['error_kind'] == 'missing_input' and result['evidence_diagnostic'] == 'source_evidence_unresolved'
    assert review_inconclusive(result)
    assert not result['passed'] and not runner.reviewer.packets
    again = runner.start('task', 'sources', 'cc:' + evidence.CC, **args)
    assert again['cached'] and again['request_seq'] == result['request_seq']
    assert not runner.reviewer.packets


def test_registered_source_checker_requires_inline_claim_receipts(store, monkeypatch):
    import sys
    from pathlib import Path

    from jiuwenswarm.ccv2.ccv2 import Host
    from jiuwenswarm.factory import node_check
    from jiuwenswarm.factory.api import dispatch
    from jiuwenswarm.factory.store import NotFound
    from test_muse_evidence_bindings import contract
    from test_node_check import git
    from test_node_check_integration import isolated_node

    node = 'sources'
    scope = dict(node_id=node, kind='inspect', objective='Read engine source',
                 outputs=[dict(name='map', kind='evidence')],
                 ccs=[dict(cc=evidence.CC, outputs=['map'], checker={'tools': []})], verifier={'review': True})
    runner = isolated_node(store, contract(), scope)
    repo = Path(node_check.__file__).resolve().parents[2]
    monkeypatch.setenv('FACTORY_HOME', str(store.home))
    monkeypatch.setenv('FACTORY_TASK_ID', 'task')
    monkeypatch.setenv('FACTORY_PYTHON', sys.executable)
    monkeypatch.setenv('PYTHONPATH', str(repo))
    checkout = store.home / 'agent-workspace' / 'src'
    checkout.mkdir(parents=True)
    git(checkout, 'init', '-q')
    path = checkout / PATH
    path.parent.mkdir()
    path.write_text('first\nsecond\n')
    git(checkout, 'add', '.')
    git(checkout, 'commit', '-qm', 'fixture')
    host = Host(store.home / 'ccstore', python=sys.executable, session_grants=['process.exec'])
    release = host.prepare(repo / 'jiuwenswarm/factory/ccs/source_workbench')
    native = host.call(release, 'read', dict(path=PATH))
    short = host.call(release, 'read', dict(path=PATH, limit=1))
    assert native['state'] == short['state'] == 'succeeded'
    latest = native['outputs']['result']
    digest = latest['sha256']
    log = store.home / 'sessions'
    log.mkdir(exist_ok=True)

    def transcript(task, receipts):
        events = [dict(event_type='turn.start', t=10**10, turn=1, query=json.dumps(dict(node_id=node)))]
        for idx, receipt in enumerate(receipts):
            alias = f'read-{idx}'
            events.extend([
                dict(event_type='chat.tool_call', turn=1, t=10**10 + idx + 1,
                     tool_call=dict(name='cc.cc_call', tool_call_id=alias, arguments=dict(
                         cc=evidence.CC, capability='read', inputs=dict(node_id=node, path=PATH)))),
                dict(event_type='chat.tool_result', turn=1, t=10**10 + idx + 2, tool_call_id=alias, result=receipt)])
        events.extend([
            dict(event_type='chat.tool_call', turn=1, t=10**10 + 30,
                 tool_call=dict(name='cc.cc_read_receipt', tool_call_id='missing-read', arguments={'receipt_id': 'absent'})),
            dict(event_type='chat.tool_result', turn=1, t=10**10 + 31, tool_call_id='missing-read',
                 result={'error': 'Receipt not found'})])
        (log / (task + '.jsonl')).write_text(''.join(json.dumps(event) + '\n' for event in events))

    transcript('task', [native, short])
    transcript('other-task', [host.call(release, 'read', dict(path=PATH, offset=1))])

    class Reviewer:
        identity = 'fixture:offline'
        calls = 0
        mode = 'counts'

        def __call__(self, prompt, *, role, workspace):
            self.calls += 1
            packet = json.loads(prompt.splitlines()[-1])
            assert role == 'checker' and packet['reviewing_release'] == release
            from test_node_kit_fixtures import source_rule_replies
            rows = source_rule_replies(packet)
            if self.mode == 'transport':
                # Model/bridge error strings may include private prompt bytes.
                raise node_check.TransientTransportError(prompt)
            if self.mode == 'failed':
                rows[0].update(status='fail', evidence='synthetic-private-text')
                return json.dumps(dict(verdict='fail', rules=rows,
                    findings=[dict(severity='blocker', what='synthetic-private-text', evidence='synthetic-private-text')]))
            if self.mode == 'digest':
                rows[0]['citations'] = [packet['traces']['audit']['sha256']]
            if self.mode == 'counts':
                rows[0]['citations'] = []
            if self.mode == 'other_rule':
                rows[1]['rule'] = 'Invented rule'
            return json.dumps(dict(verdict='pass', rules=rows, findings=[]))

    reviewer = Reviewer()
    runner._reviewer = reviewer

    def request(files, *, claim='Read lines 1–2'):
        record = store.append_observation('task', dict(kind='source_map', values={'node_id': node, 'source_files': files}))
        return dict(candidates={'map': {'refs': {'evidence_ids': [record['obs_id']]}}}, step_claim=claim, background=False)

    def submit(**kwargs):
        return runner.start('task', node, 'cc:' + evidence.CC, **kwargs)

    def entry(ref=None, *, sha256=digest):
        span = dict(start_line=1, end_line=2)
        if ref is not None:
            span['receipt_id'] = ref
        return dict(path=PATH, sha256=sha256, bounded_reads=[span])

    foreign = json.loads((log / 'other-task.jsonl').read_text().splitlines()[2])['result']['call']
    for candidate in (entry(), entry('unresolved'), entry(foreign), entry(short['call']),
                      entry(native['call'], sha256='0' * 64)):
        args = request([candidate])
        result = submit(**args)
        assert result['error_kind'] == 'missing_input' and result['evidence_diagnostic'] == 'source_evidence_unresolved'
        assert not result['passed'] and reviewer.calls == 0
        assert any(PATH in row['what'] and 'lines 1–2' in row['what'] for row in result['findings'])
        assert submit(**args)['cached']

    valid = [entry(native['call'])]
    result = submit(**request(valid))
    assert not result['passed'] and result['reviewer_diagnostic'] == 'source_verdict_unbound'
    reviewer.mode = 'digest'
    result = submit(**request(valid, claim='Check source audit'))
    assert not result['passed'] and result['reviewer_diagnostic'] == 'source_verdict_unbound'
    reviewer.mode = 'other_rule'
    result = submit(**request(valid, claim='Check an invented rule'))
    assert not result['passed'] and result['reviewer_diagnostic'] == 'source_rule_coverage'
    reviewer.mode = 'correct'
    result = submit(**request(valid, claim='Check cited range'))
    assert result['passed'] and reviewer.calls == 4
    scoped = store.scoped('task')
    audit = result['source_checker_audit']
    public = dispatch(scoped, 'task', 'evidence.read', {'inputs': {'id': audit['artifact_id']}})
    assert public['sha256'] == audit['sha256']
    data = scoped.artifact_bytes('task', audit['artifact_id'])
    assert hashlib.sha256(data).hexdigest() == audit['sha256']
    saved = json.loads(data)
    assert saved['projection']['required_citations'] == {'map': [native['call']]}
    assert saved['projection']['incidents'][0]['call_id'] == 'missing-read'
    assert all(key not in saved for key in ('materials', 'rules', 'prompt', 'agent_reply'))
    for key in ('source_checker_prompt', 'source_checker_reply'):
        private = result[key]
        assert (store.home / private['location']).stat().st_mode & 0o777 == 0o600
        with pytest.raises(NotFound):
            dispatch(scoped, 'task', 'evidence.read', {'inputs': {'id': private['sha256']}})
    reviewer.mode = 'failed'
    result = submit(**request(valid, claim='Classify review rejection'))
    assert result['outcome'] == 'fail'
    public = dispatch(scoped, 'task', 'evidence.read', {'inputs': {'id': result['obs_id']}})
    assert 'synthetic-private-text' not in json.dumps(public)
    reviewer.mode = 'transport'
    result = submit(**request(valid, claim='Classify transport'))
    assert result['outcome'] == 'error' and result['error_kind'] == 'transient_transport'
    assert result['reason'] == 'Source Workbench reviewer transport failed'


def test_bounded_source_checker_uses_lossless_compact_json_only_for_its_prompt():
    from jiuwenswarm.factory.node_check import _role_prompt
    from jiuwenswarm.factory.source_check_evidence import FORMAT

    candidate = {'traces': {'format': FORMAT, 'receipts': [{'path': 'a.cpp', 'excerpt': 'keep spaces and é'}]},
                 'outputs': {'engine_map': {'refs': {'evidence_ids': ['native-read']}}},
                 'artifact_sources': {'frozen-profile': {'content': '# Profile\n  spacing matters'}}}
    compact_payload = _role_prompt('checker', candidate).splitlines()[-1]
    assert json.loads(compact_payload) == candidate
    assert compact_payload == json.dumps(candidate, separators=(',', ':'))
    legacy = dict(candidate, traces={'calls': []})
    assert _role_prompt('checker', legacy).splitlines()[-1] == json.dumps(legacy)


@pytest.fixture
def native_source_review(store, monkeypatch, request):
    import sys
    import time
    from pathlib import Path
    from types import SimpleNamespace

    from jiuwenswarm.ccv2.ccv2 import Host
    from jiuwenswarm.factory import actor_source_tools, node_check
    from jiuwenswarm.factory.api import dispatch
    from test_muse_evidence_bindings import contract
    from test_node_check import git
    from test_node_check_integration import isolated_node

    node = 'sources'
    profile = b'# Retained profile\n'
    digest = hashlib.sha256(profile).hexdigest()
    document = contract()
    document.setdefault('inputs', {})['cuda-op-profile'] = dict(sha256=digest, size=len(profile),
                                                                media_type='text/markdown')
    locked = getattr(request, 'param', False)
    inputs = [dict(name='profile', **{'from': 'contract:cuda-op-profile'})] if locked else []
    checker = isolated_node(store, document, dict(node_id=node, kind='inspect', objective='Read engine source',
        outputs=[dict(name='map', kind='evidence')],
        ccs=[dict(cc=evidence.CC, outputs=['map'], checker={'tools': []})], verifier={'review': True}),
        contract_inputs=inputs, finalize=True)
    profile_artifact = store.put_artifact('task', 'retained-profile', profile, 'text/markdown', None)
    profile_record = store.append_observation('task', dict(kind='operator_input', host_run={'by': 'operator'},
        source_artifacts=[profile_artifact['artifact_id']], values=dict(node_id=node, key='cuda-op-profile',
            artifact_id=profile_artifact['artifact_id'], bytes=len(profile), sha256=digest)))
    repo = Path(node_check.__file__).resolve().parents[2]
    monkeypatch.setenv('FACTORY_HOME', str(store.home))
    monkeypatch.setenv('FACTORY_TASK_ID', 'task')
    monkeypatch.setenv('FACTORY_PYTHON', sys.executable)
    monkeypatch.setenv('PYTHONPATH', str(repo))
    checkout = store.home / 'agent-workspace' / 'src'
    target = checkout / PATH
    target.parent.mkdir(parents=True)
    target.write_text('first\nneedle ' + 'x' * 435 + '\n')
    git(checkout, 'init', '-q')
    git(checkout, 'add', '.')
    git(checkout, 'commit', '-qm', 'source fixture')
    host = Host(store.home / 'ccstore', python=sys.executable, session_grants=['process.exec', 'workspace.write'])
    release = host.prepare(repo / 'jiuwenswarm/factory/ccs/source_workbench')
    tools = {}
    server = SimpleNamespace(tool=lambda: lambda function: tools.setdefault(function.__name__, function))
    actor_source_tools.register(server, SimpleNamespace(dispatch_digest='fixture', host=host,
        release_for=lambda _: release))
    session = store.home / 'sessions' / 'task.jsonl'
    session.parent.mkdir(exist_ok=True)

    def log(event_type, *, turn=1, **values):
        with session.open('a') as stream:
            stream.write(json.dumps(dict(event_type=event_type, turn=turn, t=time.time(), **values)) + '\n')

    log('turn.start', query=json.dumps({'node_id': node}))

    def call(capability, *, key=None, legacy_find=False, on_node=None, log_call=True, **inputs):
        alias = f'{capability}-{time.time_ns()}'
        turn = time.time_ns() if on_node else 1
        helper = capability == 'find'
        arguments = inputs if helper else dict(cc=evidence.CC, capability=capability, inputs=inputs)
        with monkeypatch.context() as env:
            if on_node:
                env.setenv('FACTORY_NODE_ID', on_node)
                env.setenv('FACTORY_TURN', str(turn))
                log('turn.start', turn=turn, query=json.dumps({'node_id': on_node}))
            if log_call:
                log('chat.tool_call', turn=turn, tool_call=dict(name='cc.cc_source_find' if helper else 'cc.cc_call',
                                                               tool_call_id=alias, arguments=arguments))
            result = tools['cc_source_find'](**inputs) if helper else host.call(release, capability, inputs, key=key)
        if helper and legacy_find:
            for hit in result.get('matches', []):
                for line in hit['context']:
                    line.pop('truncated', None)
        if log_call:
            log('chat.tool_result', turn=turn, tool_call_id=alias, result=result)
        if on_node:
            log('turn.end', turn=turn)
        if helper:
            return alias, result
        assert result['state'] == 'succeeded', result
        return result['call'], result['outputs']['result']

    class Reviewer:
        identity = 'fixture:source-contract'
        mode = 'valid'
        calls = 0
        stale_inspection = None
        raw_reply = None

        def __call__(self, prompt, *, role, workspace):
            self.calls += 1
            if self.mode == 'transport':
                raise node_check.TransientTransportError('fixture disconnect')
            if self.mode == 'unavailable':
                raise node_check.CheckError('private reviewer setup failure')
            if self.mode == 'malformed':
                self.raw_reply = '  private raw reply é\r\n'
                return self.raw_reply
            packet = json.loads(prompt.splitlines()[-1])
            from test_node_kit_fixtures import source_rule_replies
            rows = source_rule_replies(packet)
            if self.mode == 'counts':
                rows = [{k: v for k, v in row.items() if k != 'judgment'} |
                        {'evidence': 'successful_reads count only'} for row in rows]
            elif self.mode == 'duplicate':
                rows[1] = dict(rows[0])
            elif self.mode == 'inconclusive':
                rows[0]['status'] = 'cant_tell'
            elif self.mode == 'wrong-scope':
                rows[1]['judgment']['scope']['map'] = 'verified_change'
            elif self.mode == 'stale-citation':
                current = packet['traces']['inspections'][0]['latest']['call']
                assert current != self.stale_inspection
                assert current in rows[0]['citations']
                rows[0]['citations'] = [self.stale_inspection if ref == current else ref
                                       for ref in rows[0]['citations']]
            self.raw_reply = json.dumps(dict(verdict='pass', rules=rows, findings=[]), indent=2) + '\n'
            return self.raw_reply

    reviewer = checker._reviewer = Reviewer()
    monkeypatch.setattr(node_check, 'default_reviewer', lambda: reviewer)

    def run_reserved_worker(argv, **_):
        # Run the scheduled worker inline while keeping the registered start/status
        # protocol and the worker's reservation checks.
        assert argv[-2] == 'decision'
        reservation = json.loads((Path(argv[-1]) / 'request.json').read_text())
        checker._reviewer = node_check.default_reviewer()
        checker._decide(reservation)

    monkeypatch.setattr(node_check, '_spawn', run_reserved_worker)
    scoped = store.scoped('task')

    def candidate(ref, read, *, extent=None, **extra):
        record = store.append_observation('task', dict(kind='source_map', values=dict(node_id=node,
            source_files=[dict(path=PATH, sha256=read['sha256'], receipt_id=ref,
                               **(extent or {'start_line': 2}))], **extra)))
        return dict(map=dict(refs=dict(evidence_ids=[record['obs_id']])))

    def submit(candidates, label='Review source'):
        response = dispatch(scoped, 'task', 'node_check.start', {'inputs': dict(
            node_id=node, output='cc:' + evidence.CC, candidates=candidates, step_claim=label)})
        if response['state'] == 'running':
            status = dispatch(scoped, 'task', 'node_check.status', {'inputs': {'node_id': node}})
            return status['signoffs'][evidence.CC]
        return response

    return call, candidate, submit, reviewer, profile_record['obs_id']


def test_registered_source_checker_uses_current_epoch(native_source_review):
    call, candidate, submit, reviewer, _ = native_source_review
    _, initial = call('inspect')
    ref, read = call('read', path=PATH)
    old = candidate(ref, read)
    assert submit(old)['passed']
    call('write', path=PATH, expected_sha256=read['sha256'], text='changed\nsecond\n')
    assert submit(old).get('evidence_diagnostic') == 'source_evidence_unresolved'
    assert reviewer.calls == 1
    _, commit = call('localcommit', expected_head=initial['head'], paths=[PATH], message='source fixture change')
    ref, read = call('read', path=PATH)
    stale = candidate(ref, read, checkout=initial['root'], head=initial['head'], tree=initial['tree'])
    assert submit(stale).get('evidence_diagnostic') == 'source_evidence_unresolved'
    assert reviewer.calls == 1
    _, inspection = call('inspect')
    current = candidate(ref, read, checkout=inspection['root'], head=commit['commit'], tree=commit['tree'])
    assert submit(current)['passed']


def test_registered_source_checker_rejects_prior_checkout_epoch(native_source_review):
    call, candidate, submit, reviewer, _ = native_source_review
    _, initial = call('inspect')
    _, written = call('write', path=PATH, expected_sha256=call('read', path=PATH)[1]['sha256'],
                      text='changed\nsecond\n')
    call('localcommit', expected_head=initial['head'], paths=[PATH], message='source fixture change')
    ref, read = call('read', path=PATH)
    assert read['sha256'] == written['sha256']
    result = submit(candidate(ref, read, checkout=initial['root'], head=initial['head'], tree=initial['tree']))
    assert result.get('evidence_diagnostic') == 'source_evidence_unresolved' and reviewer.calls == 0


def test_registered_source_checker_expires_shared_checkout_across_nodes(native_source_review, store):
    from jiuwenswarm.factory.api import dispatch

    call, candidate, submit, reviewer, _ = native_source_review
    _, initial = call('inspect')
    ref, read = call('read', path=PATH)
    file_only = candidate(ref, read)
    original = candidate(ref, read, checkout=initial['root'], head=initial['head'], tree=initial['tree'])
    assert submit(original)['passed']
    call('read', on_node='deliver', path=PATH)
    assert submit(original)['cached']

    call('write', on_node='deliver', path=PATH, expected_sha256=read['sha256'], text='changed\nsecond\n')
    status = dispatch(store.scoped('task'), 'task', 'node_check.status', {'inputs': {'node_id': 'sources'}})
    assert evidence.CC not in status['signoffs']
    replaced = submit(original)
    assert not replaced.get('cached') and replaced.get('evidence_diagnostic') == 'source_evidence_unresolved'
    assert submit(file_only).get('evidence_diagnostic') == 'source_evidence_unresolved'

    ref, read = call('read', path=PATH)
    _, commit = call('localcommit', on_node='deliver', log_call=False, expected_head=initial['head'], paths=[PATH],
                     message='Advance the task checkout')
    assert submit(candidate(ref, read)).get('evidence_diagnostic') == 'source_evidence_unresolved'
    ref, read = call('read', path=PATH)
    stale = candidate(ref, read, checkout=initial['root'], head=initial['head'], tree=initial['tree'])
    assert submit(stale).get('evidence_diagnostic') == 'source_evidence_unresolved'
    foreign_commit = candidate(ref, read, **{key: commit[key] for key in ('commit', 'parent', 'tree', 'paths')})
    assert submit(foreign_commit).get('evidence_diagnostic') == 'source_evidence_unresolved'
    assert reviewer.calls == 1

    _, current = call('inspect')
    assert current['head'] == commit['commit']
    assert submit(candidate(ref, read, checkout=current['root'], head=current['head'], tree=current['tree']))['passed']
    assert reviewer.calls == 2


@pytest.mark.parametrize('legacy', [False, True])
def test_registered_source_lookup_cannot_claim_a_clipped_line(native_source_review, legacy):
    call, candidate, submit, reviewer, _ = native_source_review
    call('read', path=PATH)
    ref, found = call('find', path=PATH, literal='needle', legacy_find=legacy)
    assert len(found['matches'][0]['context'][1]['text']) == 350
    assert submit(candidate(ref, found)).get('evidence_diagnostic') == 'source_evidence_unresolved'
    assert reviewer.calls == 0
    ref, found = call('find', path=PATH, literal='first', legacy_find=legacy)
    assert submit(candidate(ref, found, extent=dict(start_line=1)))['passed']
    ref, found = call('find', path=PATH, start_line=2)
    assert submit(candidate(ref, found))['passed']
    assert reviewer.calls == 2


@pytest.mark.parametrize('native_source_review', [True, False], indirect=True)
def test_registered_source_checker_requires_recorded_profile_only_for_bound_node(native_source_review, request):
    call, candidate, submit, reviewer, profile_record = native_source_review
    args = candidate(*call('read', path=PATH))
    locked = request.node.callspec.params['native_source_review']
    result = submit(args)
    assert result['passed'] == (not locked)
    if locked:
        assert result.get('evidence_diagnostic') == 'source_evidence_unresolved'
        assert reviewer.calls == 0
        args['map']['refs']['evidence_ids'].append(profile_record)
        assert submit(args)['passed']
    assert reviewer.calls == 1


@pytest.mark.parametrize(('mode', 'outcome', 'error_kind', 'calls'), [
    ('valid', 'pass', None, 1),
    ('counts', 'error', 'stable_defect', 1), ('duplicate', 'error', 'stable_defect', 1),
    ('malformed', 'error', 'stable_defect', 1), ('wrong-scope', 'error', 'stable_defect', 1),
    ('inconclusive', 'error', 'missing_input', 1), ('transport', 'error', 'transient_transport', 1),
])
def test_registered_source_reviewer_retry_contract(native_source_review, store, mode, outcome, error_kind, calls):
    from jiuwenswarm.factory.api import dispatch

    call, candidate, submit, reviewer, _ = native_source_review
    reviewer.mode = mode
    ref, read = call('read', path=PATH)
    args = candidate(ref, read)
    result = submit(args)
    assert (result['outcome'], result.get('error_kind'), reviewer.calls) == (outcome, error_kind, 1)
    again = submit(args)
    assert again['cached']
    assert reviewer.calls == calls
    first_record = store.read('task', result['obs_id'])
    if mode == 'transport':
        assert 'source_checker_reply' not in first_record['values']

    reviewer.mode = 'valid'
    intervening = submit(candidate(ref, read, extent={'start_line': 1}))
    assert intervening['passed'] and store.read('task', intervening['obs_id'])['values']['key'] != first_record['values']['key']
    reviewer.mode = mode
    back = submit(args)
    back_record = store.read('task', back['obs_id'])
    for field in ('key', 'source_evidence_stamp'):
        assert back_record['values'][field] == first_record['values'][field]
    assert (back['outcome'], back.get('error_kind')) == (outcome, error_kind)
    assert back['request_seq'] > intervening['request_seq']
    assert back.get('cached', False) == (mode != 'transport')
    assert reviewer.calls == calls + 1 + (mode == 'transport')
    if mode != 'transport':
        assert back_record['values']['reused_from'] == result['obs_id']
        assert back_record['values']['source_checker_reply'] == first_record['values']['source_checker_reply']
        assert back_record['source_artifacts'] == first_record['source_artifacts']
    status = dispatch(store.scoped('task'), 'task', 'node_check.status', {'inputs': {'node_id': 'sources'}})
    assert status['signoffs'][evidence.CC]['obs_id'] == back['obs_id']


@pytest.mark.parametrize('mode', ['stale-citation', 'legacy', 'omitted', 'unavailable', 'archive-io'])
def test_source_review_at_final_contract_limit(native_source_review, store, monkeypatch, mode):
    from jiuwenswarm.ccv2.ccv2 import Host
    from jiuwenswarm.factory import halt_policy, node_check, run_pause, scheduler_actions
    from jiuwenswarm.factory.taskgraph import plan_get

    call, candidate, submit, reviewer, _ = native_source_review
    reviewer.stale_inspection, first = call('inspect', key='first')
    _, current = call('inspect', key='current')
    assert all(current[field] == first[field] for field in ('root', 'head', 'tree'))
    ref, read = call('read', path=PATH)
    reviewer.mode = 'stale-citation' if mode == 'legacy' else mode
    if mode == 'archive-io':
        import errno

        def unreadable_archive(*args, **kwargs):
            raise OSError(errno.EAGAIN, 'fixture temporary archive I/O error')

        monkeypatch.setattr(Host, '_archived_call', unreadable_archive)
    if mode == 'legacy':
        record = node_check.NodeChecks._record

        def record_legacy(checks, task_id, node_id, values, artifacts):
            assert values.pop('reviewer_diagnostic') == 'source_verdict_unbound'
            values.update(error_kind='missing_input', evidence_diagnostic='source_verdict_unbound')
            return record(checks, task_id, node_id, values, artifacts)

        monkeypatch.setattr(node_check.NodeChecks, '_record', record_legacy)
    args = candidate('missing' if mode == 'omitted' else ref, read,
                     checkout=current['root'], head=current['head'], tree=current['tree'])
    result = submit(args)
    assert result['outcome'] == 'error' and not result['passed']
    monkeypatch.setattr(scheduler_actions, 'max_attempts', lambda _: 1)
    task = store.get_task('task')
    graph = plan_get(store, 'task')['nodes']
    node = next(node for node in graph if node['node_id'] == 'sources')
    assert scheduler_actions.attempts_used(store, 'task', 'sources') == 1
    latest = scheduler_actions.latest_failure(store, 'task', node)
    halts = halt_policy.find(store, 'task', graph, task)
    if mode == 'omitted':
        assert result['error_kind'] == 'missing_input'
        assert latest['obs_id'] == result['obs_id']
        assert [halt['evidence'] for halt in halts] == [[result['obs_id']]]
        assert scheduler_actions.retry_check_errors(store, 'task') == (set(), {result['obs_id']})
        assert run_pause.current(store, 'task') is None
        assert reviewer.calls == 0
    elif mode == 'archive-io':
        assert result['error_kind'] == 'transient_transport'
        assert latest is None and halts == [] and reviewer.calls == 0
    else:
        assert latest is None and halts == []
        assert scheduler_actions.retry_check_errors(store, 'task') == ({'sources'}, set())
        reason = run_pause.current(store, 'task')['reason']
        if mode != 'unavailable':
            assert 'reviewer response was rejected' in reason
        assert 'private reviewer setup failure' not in reason
        assert submit(args)['cached'] and reviewer.calls == 1


@pytest.mark.parametrize(('mode', 'diagnostic'), [
    ('malformed', 'source_reviewer_schema'), ('duplicate', 'source_rule_coverage'),
    ('command', 'source_reviewer_schema'),
])
def test_registered_source_reviewer_retains_invalid_reply_privately(native_source_review, store, monkeypatch,
                                                                    mode, diagnostic):
    import sys

    from jiuwenswarm.factory import node_check
    from jiuwenswarm.factory.api import dispatch
    from jiuwenswarm.factory.store import NotFound

    call, candidate, submit, reviewer, _ = native_source_review
    reviewer.mode = mode
    if mode == 'command':
        reply = b' private reply \xff\r\n'
        command = node_check.CommandReviewer([sys.executable, '-c',
                                              f'import sys; sys.stdout.buffer.write({reply!r})'])
        monkeypatch.setattr(node_check, 'default_reviewer', lambda: command)
    result = submit(candidate(*call('read', path=PATH)))
    assert result['error_kind'] == 'stable_defect' and result['reviewer_diagnostic'] == diagnostic
    scoped = store.scoped('task')
    record = dispatch(scoped, 'task', 'evidence.read', {'inputs': {'id': result['obs_id']}})
    assert record['values']['agent_reply'] is None
    if mode != 'command':
        reply = reviewer.raw_reply.encode()
    audit = record['values']['source_checker_audit']['artifact_id']
    assert dispatch(scoped, 'task', 'evidence.read', {'inputs': {'id': audit}})['artifact_id'] == audit
    assert reply not in scoped.artifact_bytes('task', audit)
    assert reply not in json.dumps(record).encode()
    for field in ('source_checker_prompt', 'source_checker_reply'):
        assert field not in result
        receipt = record['values'][field]
        assert set(receipt) == {'location', 'sha256', 'size'}
        path = store.home / receipt['location']
        assert path.stat().st_mode & 0o777 == 0o600
        data = path.read_bytes()
        assert (len(data), hashlib.sha256(data).hexdigest()) == (receipt['size'], receipt['sha256'])
        if field == 'source_checker_reply':
            assert data == reply
        for key in ('sha256', 'location'):
            with pytest.raises(NotFound):
                dispatch(scoped, 'task', 'evidence.read', {'inputs': {'id': receipt[key]}})


def test_registered_source_checker_uses_archive_time_for_reissued_native_calls(native_source_review):
    call, candidate, submit, reviewer, _ = native_source_review
    ref, read = call('read', path=PATH, key='pre-write-read')
    call('write', path=PATH, expected_sha256=read['sha256'], text=read['text'])
    replay, _ = call('read', path=PATH, key='pre-write-read')
    assert replay == ref
    assert submit(candidate(replay, read)).get('evidence_diagnostic') == 'source_evidence_unresolved'
    assert reviewer.calls == 0
    # A current native read establishes the unchanged digest. The old exact
    # page can still corroborate text from a new source lookup at that digest.
    call('read', path=PATH, limit=1)
    lookup = candidate(*call('find', path=PATH, literal='first'), extent=dict(start_line=1))
    assert submit(lookup)['passed']
    current = candidate(*call('read', path=PATH))
    assert submit(current)['passed']


def test_registered_source_checker_checks_exact_bytes_at_utf8_boundary(native_source_review):
    call, candidate, submit, reviewer, _ = native_source_review
    read = call('read', path=PATH)[1]
    call('write', path=PATH, expected_sha256=read['sha256'], text='é\r\nsecond\n')
    cut = candidate(*call('read', path=PATH, limit=1), extent=dict(offset=0, end_offset=1))
    assert submit(cut).get('evidence_diagnostic') == 'source_evidence_unresolved'
    complete = candidate(*call('read', path=PATH, limit=2), extent=dict(offset=0, end_offset=2))
    assert submit(complete)['passed']
    assert reviewer.calls == 1


def _final_source_attempt(store):
    from jiuwenswarm.factory import scheduler, scheduler_actions, taskgraph

    for index in (2, 3):
        taskgraph.operator_patch(store, 'task', 'reopen', 'sources', f'Prior attempt {index - 1}')
        final = next(row['final'] for row in reversed(scheduler.recorded_finals(store, 'task'))
                     if row['node_id'] == 'sources')
        final['outputs'][0]['criteria'].append(f'Preserve scoped evidence in attempt {index}')
        assert scheduler.finalize(store, 'task', 'sources', final, 'Rebind fixture')['admitted']
    assert scheduler_actions.attempts_used(store, 'task', 'sources') == scheduler_actions.max_attempts(
        store.get_task('task')) == 3
    return next(node for node in taskgraph.plan_get(store, 'task')['nodes'] if node['node_id'] == 'sources')


@pytest.mark.parametrize('when', ['before-resume', 'after-resume'])
def test_source_repair_rejects_changed_capsule(native_source_review, store, monkeypatch, when):
    import shutil
    from pathlib import Path

    from jiuwenswarm.factory import cli, final_binding, node_check, run_pause, scheduler_actions

    call, candidate, submit, reviewer, _ = native_source_review
    node = _final_source_attempt(store)
    selector = 'cc:' + evidence.CC
    resolve = node_check.capsule_folder
    capsule = store.home / 'fixture-catalog' / 'source_workbench'
    shutil.copytree(resolve(evidence.CC), capsule)
    monkeypatch.setattr(node_check, 'capsule_folder',
                        lambda cc, roots=None: capsule if cc == evidence.CC else resolve(cc, roots))
    reviewer.mode = 'malformed'
    rejected = submit(candidate(*call('read', path=PATH, on_node='sources')))
    assert rejected['reviewer_diagnostic'] == 'source_reviewer_schema'
    assert scheduler_actions.retry_check_errors(store, 'task') == ({'sources'}, set())
    resume = ['--home', str(store.home), 'resume', 'task', 'Reviewer repaired', '--no-run',
              '--retry-source-review', rejected['obs_id']]
    original = node_check.requests_for(store, 'task', node, selector)
    binding = final_binding.binding_record(store, 'task', 'sources', original[0]['binding'])
    assert Path(binding['releases'][evidence.CC]['folder']) == capsule
    pause_path = store.home / run_pause.FILE
    pause_file = pause_path.read_bytes()
    reviewer.mode = 'valid'
    if when == 'after-resume':
        cli.main(resume)
        assert run_pause.current(store, 'task') is None
    records = run_pause.records(store, 'task')
    method = capsule / 'METHOD.md'
    method.write_bytes(method.read_bytes() + b'\nLocal catalog drift.\n')

    if when == 'before-resume':
        with pytest.raises(SystemExit) as denied:
            cli.main(resume)
        assert denied.value.code != 0
        assert run_pause.current(store, 'task') == records[-1]
        assert pause_path.read_bytes() == pause_file
    else:
        with pytest.raises(ValueError, match='dispatch binding is no longer current'):
            scheduler_actions.retry_check_errors(store, 'task')
    assert run_pause.records(store, 'task') == records
    assert node_check.requests_for(store, 'task', node, selector) == original
    assert node_check.decisive(store, 'task', node, selector)[0]['obs_id'] == rejected['obs_id']
    assert reviewer.calls == 1
    assert scheduler_actions.attempts_used(store, 'task', 'sources') == 3


@pytest.mark.parametrize('route', ['scheduler', 'cli-resubmit', 'legacy', 'missing-receipt'])
def test_source_reviewer_repair_replays_the_authorized_reservation(native_source_review, store, monkeypatch, route):
    from jiuwenswarm.ccv2.ccv2 import Host
    from jiuwenswarm.factory import halt_policy, node_check, run_pause, scheduler_actions

    call, candidate, submit, reviewer, _ = native_source_review
    node = _final_source_attempt(store)
    reviewer.stale_inspection, first = call('inspect', key='prior', on_node='sources')
    _, current = call('inspect', key='current', on_node='sources')
    assert all(current[field] == first[field] for field in ('root', 'head', 'tree'))
    ref, read = call('read', path=PATH, on_node='sources')
    args = candidate(ref, read, checkout=current['root'], head=current['head'], tree=current['tree'])
    reviewer.mode = 'stale-citation'
    with monkeypatch.context() as patch:
        if route == 'legacy':
            record = node_check.NodeChecks._record

            def record_legacy(self, task_id, node_id, values, artifacts):
                assert values.pop('reviewer_diagnostic') == 'source_verdict_unbound'
                values.update(error_kind='missing_input', evidence_diagnostic='source_verdict_unbound')
                return record(self, task_id, node_id, values, artifacts)

            patch.setattr(node_check.NodeChecks, '_record', record_legacy)
        denied = submit(args)
    assert node_check.source_reviewer_response_error(denied)
    assert scheduler_actions.retry_check_errors(store, 'task') == ({'sources'}, set())
    paused = run_pause.current(store, 'task')
    reviewer.mode = 'valid'

    with pytest.raises(ValueError):
        run_pause.resume(store, 'task', 'Wrong check', retry_source_review='unrelated-check')
    assert run_pause.current(store, 'task')['obs_id'] == paused['obs_id']
    run_pause.resume(store, 'task', 'Ordinary resume')
    assert submit(args)['obs_id'] == denied['obs_id'] and reviewer.calls == 1
    assert scheduler_actions.retry_check_errors(store, 'task') == ({'sources'}, set())
    if route == 'cli-resubmit':
        from jiuwenswarm.factory import cli

        cli.main(['--home', str(store.home), 'resume', 'task', 'Reviewer repaired',
                  '--no-run', '--retry-source-review', denied['obs_id']])
        approval = run_pause.records(store, 'task')[-1]
        assert approval['retry_source_review'] == denied['obs_id']
    else:
        approval = run_pause.resume(store, 'task', 'Reviewer repaired', retry_source_review=denied['obs_id'])
    if route == 'missing-receipt':
        archived_call = Host._archived_call

        def missing_read(home, db, declarations, call_id):
            if call_id == ref:
                raise FileNotFoundError('fixture receipt missing')
            return archived_call(home, db, declarations, call_id)

        monkeypatch.setattr(Host, '_archived_call', missing_read)
    if route != 'cli-resubmit':
        scheduler_actions.retry_check_errors(store, 'task')
    recovered = submit(args)
    missing = route == 'missing-receipt'
    assert recovered['passed'] == (not missing) and reviewer.calls == (1 if missing else 2)
    if missing:
        assert recovered['evidence_diagnostic'] == 'source_evidence_unresolved'
    assert recovered['request_seq'] == denied['request_seq'] + 1
    original = store.read('task', denied['obs_id'])['values']
    fresh = store.read('task', recovered['obs_id'])['values']
    assert fresh['session_id'] != original['session_id'] and fresh['reviewer_invoked'] == (not missing)
    assert fresh['recovery'] == dict(kind='reviewer_repair', check_id=denied['obs_id'],
                                     authorization=approval['obs_id'])
    reserved = node_check.requests_for(store, 'task', node, 'cc:' + evidence.CC)
    assert len(reserved) == 2 and reserved[0]['packet_sha256'] == reserved[1]['packet_sha256']
    assert submit(args)['cached'] and reviewer.calls == (1 if missing else 2)
    assert paused['automatic_retries'] == 0
    assert scheduler_actions.attempts_used(store, 'task', 'sources') == 3
    halts = halt_policy.find(store, 'task', [node], store.get_task('task'))
    assert [halt['evidence'] for halt in halts] == ([[recovered['obs_id']]] if missing else [])


def test_source_prompt_limit_preserves_boundary_and_classifies_host_overflow(native_source_review, store, monkeypatch):
    from jiuwenswarm.factory import halt_policy, node_check, run_pause, scheduler_actions

    call, _, submit, reviewer, _ = native_source_review
    node = _final_source_attempt(store)
    call('inspect', key='prior', on_node='sources')
    call('inspect', key='current', on_node='sources')
    ref, read = call('read', path=PATH, on_node='sources')

    def candidate(size):
        artifact = store.put_artifact('task', f'local-source-report-{size}', b'x' * size, 'text/plain', None)
        row = store.append_observation('task', dict(kind='source_map', source_artifacts=[artifact['artifact_id']],
            values=dict(node_id='sources', source_files=[dict(path=PATH, sha256=read['sha256'],
                        receipt_id=ref, start_line=2)])))
        return dict(map=dict(refs=dict(evidence_ids=[row['obs_id']])))

    sizes = []
    prompt = node_check._role_prompt

    def measure(role, packet):
        wire = prompt(role, packet)
        sizes.append(len(wire.encode()))
        return wire

    monkeypatch.setattr(node_check, '_role_prompt', measure)
    assert submit(candidate(100_000), 'Initial sizing')['passed']
    # Size against the parent wire format. The rejected patch adds 116 instruction bytes.
    extra = 116 if 'Cite exactly the IDs assigned to that rule for this packet' in (
        prompt('checker', {'traces': {'format': evidence.FORMAT}})) else 0
    args = candidate(100_000 + evidence.MAX_PROMPT_BYTES - (sizes[-1] - extra) - 30)
    passed = submit(args, 'Threshold case!')
    assert passed['passed'] and sizes[-1] == evidence.MAX_PROMPT_BYTES - 29

    monkeypatch.setattr(evidence, 'MAX_PROMPT_BYTES', sizes[-1] - 1)
    denied = submit(args, 'Threshold case?')
    assert denied['error_kind'] == 'stable_defect' and denied['host_diagnostic'] == 'source_prompt_budget'
    assert '196579 bytes' in denied['reason'] and reviewer.calls == 2
    assert scheduler_actions.latest_failure(store, 'task', node) is None
    assert halt_policy.find(store, 'task', [node], store.get_task('task')) == []
    assert scheduler_actions.retry_check_errors(store, 'task') == ({'sources'}, set())
    assert run_pause.current(store, 'task')['automatic_retries'] == 0


@pytest.mark.parametrize('failure', ['recovers', 'locked', 'permanent', 'after-invocation'])
def test_source_archive_retry_requires_verified_pre_inference_failure(native_source_review, store, monkeypatch, failure):
    import sqlite3
    from jiuwenswarm.ccv2.ccv2 import Host
    from jiuwenswarm.factory import node_check, run_pause, scheduler_actions

    call, candidate, submit, reviewer, _ = native_source_review
    node = _final_source_attempt(store)
    args = candidate(*call('read', path=PATH, on_node='sources'))
    archive = Host._archived_call
    failures = 0

    def read_archive(*args):
        nonlocal failures
        if failure == 'recovers' and failures:
            return archive(*args)
        failures += 1
        raise sqlite3.OperationalError('no such table: calls' if failure == 'permanent' else 'database is locked')

    if failure == 'after-invocation':
        reviewer.mode = 'transport'
    else:
        monkeypatch.setattr(Host, '_archived_call', read_archive)
    denied = submit(args)
    transient = failure in {'recovers', 'locked'}
    assert denied['error_kind'] == ('transient_transport' if transient or failure == 'after-invocation'
                                    else 'stable_defect')
    assert reviewer.calls == (failure == 'after-invocation')
    for _ in range(scheduler_actions.ERROR_RETRIES + 1):
        scheduler_actions.retry_check_errors(store, 'task')
    reserved = node_check.requests_for(store, 'task', node, 'cc:' + evidence.CC)
    assert len({req['packet_sha256'] for req in reserved}) == 1
    signoff = node_check.signoffs(store, 'task', node)[evidence.CC]
    original = store.read('task', denied['obs_id'])['values']
    assert signoff['source_evidence_stamp'] == original['source_evidence_stamp']
    assert signoff['source_evidence_policy'] == original['source_evidence_policy']
    assert scheduler_actions.latest_failure(store, 'task', node) is None
    if failure == 'recovers':
        assert len(reserved) == 2 and failures == reviewer.calls == 1
        assert signoff['passed'] and signoff['automatic_retries'] == 1
        assert run_pause.current(store, 'task') is None
    else:
        actual = scheduler_actions.ERROR_RETRIES if failure == 'locked' else 0
        pause = run_pause.current(store, 'task')
        assert pause['automatic_retries'] == actual and f'after {actual} ' in pause['reason']
        assert len(reserved) == 1 + actual
        assert failures == (3 if failure == 'locked' else failure == 'permanent')
        if actual:
            assert signoff['automatic_retries'] == actual
        assert reviewer.calls == (failure == 'after-invocation')


@pytest.mark.parametrize('recover', [True, False], ids=['clears', 'persists'])
def test_source_catalog_archive_lock_in_subprocess(native_source_review, store, monkeypatch, tmp_path, recover):
    from contextlib import closing
    import os
    from pathlib import Path
    import shlex
    import sqlite3
    import subprocess
    import sys

    from jiuwenswarm.factory import node_check, run_pause, scheduler_actions

    call, candidate, _, _, _ = native_source_review
    node = _final_source_attempt(store)
    selector = 'cc:' + evidence.CC
    args = candidate(*call('read', path=PATH, on_node='sources'))
    archive = store.home / 'ccstore' / 'calls.sqlite'
    # Use the production worker and isolated command reviewer. The child lowers only the
    # fixture archive's busy timeout so SQLite returns its real error without a 30-second wait.
    (tmp_path / 'sitecustomize.py').write_text(
        'import sqlite3\n'
        'connect = sqlite3.connect\n'
        'def fixture_connect(db, *args, **kwargs):\n'
        f'    if str(db) in ({str(archive)!r}, {archive.as_uri() + "?mode=ro"!r}):\n'
        '        kwargs["timeout"] = 0\n'
        '    return connect(db, *args, **kwargs)\n'
        'sqlite3.connect = fixture_connect\n')
    script = tmp_path / 'offline_reviewer.py'
    script.write_text(
        'import json, runpy, sys\n'
        'packet = json.loads(sys.stdin.read().splitlines()[-1])\n'
        'facts = runpy.run_path(sys.argv[1])["review_facts"](packet)\n'
        'rules = []\n'
        'for number, rows in packet["traces"]["rule_evidence"].items():\n'
        '    citations = sorted({ref for row in rows.values() for ref in row["citations"]})\n'
        '    rules.append(dict(rule=number, status="pass", evidence="Offline receipt fixture", citations=citations,\n'
        '                      judgment=dict(scope={name: row["scope"] for name, row in rows.items()},\n'
        '                                    facts={ref: facts[ref] for ref in citations})))\n'
        'print(json.dumps(dict(verdict="pass", rules=rules, findings=[])))\n')
    command = [sys.executable, str(script), evidence.__file__]
    monkeypatch.setenv('FACTORY_REVIEW_CMD', shlex.join(command))
    workers = []

    def queue(argv, **options):
        workers.append((argv, options))

    def finish_worker():
        assert len(workers) == 1
        argv, options = workers.pop()
        assert argv[1:4] == ['-m', 'jiuwenswarm.factory.node_check', 'decision']
        env = options['env']
        env['PYTHONPATH'] = str(tmp_path) + os.pathsep + env['PYTHONPATH']
        with (Path(argv[-1]) / 'worker.log').open('ab') as log:
            finished = subprocess.run(argv, **dict(options, stdout=log, stderr=log), timeout=60)
        assert finished.returncode == 0, (Path(argv[-1]) / 'worker.log').read_text()
        row, _ = node_check.decisive(store, 'task', node, selector)
        assert row is not None
        return row

    monkeypatch.setattr(node_check, '_spawn', queue)
    checks = node_check.NodeChecks(store, reviewer=node_check.CommandReviewer(command))
    started = checks.start('task', 'sources', selector, candidates=args, step_claim='Review archived read')
    assert started['state'] == 'running'
    lock = sqlite3.connect(archive, timeout=0)
    try:
        assert lock.execute('PRAGMA journal_mode=DELETE').fetchone()[0] == 'delete'
        lock.execute('BEGIN EXCLUSIVE')
        with closing(sqlite3.connect(archive, timeout=0)) as competing, pytest.raises(sqlite3.OperationalError) as busy:
            competing.execute('CREATE TABLE IF NOT EXISTS calls (key TEXT PRIMARY KEY)')
        assert busy.value.sqlite_errorcode == sqlite3.SQLITE_BUSY

        rejected = finish_worker()
        assert node_check.source_archive_retryable(rejected)
        assert rejected['session_id'] is None and 'source_checker_reply' not in rejected
        retries = 1 if recover else 2
        for number in range(1, retries + 1):
            assert scheduler_actions.retry_check_errors(store, 'task') == ({'sources'}, set())
            if recover:
                lock.rollback()
            current = finish_worker()
            assert current['automatic_retries'] == number
            assert current['reviewer_invoked'] is recover
            assert current['passed'] is recover, current['reason']
            if not recover:
                assert node_check.source_archive_retryable(current)
                assert current['session_id'] is None and 'source_checker_reply' not in current

        history = node_check.requests_for(store, 'task', node, selector)
        assert len(history) == 1 + retries
        assert len({row['packet_sha256'] for row in history}) == 1
        assert {row['binding'] for row in history} == {rejected['binding']}
        assert scheduler_actions.latest_failure(store, 'task', node) is None
        assert scheduler_actions.attempts_used(store, 'task', 'sources') == 3
        if recover:
            assert current['source_checker_reply']['size'] > 0
            assert scheduler_actions.retry_check_errors(store, 'task') == (set(), set())
            assert run_pause.current(store, 'task') is None
        else:
            for _ in range(2):
                assert scheduler_actions.retry_check_errors(store, 'task') == ({'sources'}, set())
            assert run_pause.current(store, 'task')['automatic_retries'] == retries
            assert node_check.requests_for(store, 'task', node, selector) == history
            assert not workers
    finally:
        lock.close()
