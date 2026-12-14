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
            if self.mode == 'transport':
                # Model/bridge error strings may include private prompt bytes.
                raise node_check.TransientTransportError(prompt)
            if self.mode == 'failed':
                return json.dumps(dict(verdict='fail', rules=[
                    dict(rule='synthetic-private-text', status='fail', evidence='synthetic-private-text', citations=[])],
                    findings=[dict(severity='blocker', what='synthetic-private-text', evidence='synthetic-private-text')]))
            citations = {'correct': [native['call']], 'digest': [packet['traces']['audit']['sha256']],
                         'other_rule': [native['call']]}
            rule_ids = ('1', 'Invented rule') if self.mode == 'other_rule' else ('1', '2')
            rows = [dict(rule=rule, status='pass', evidence='Verified the submitted source range',
                         citations=citations.get(self.mode, [])) for rule in rule_ids]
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
    assert not result['passed'] and result['evidence_diagnostic'] == 'source_verdict_unbound'
    reviewer.mode = 'digest'
    result = submit(**request(valid, claim='Check source audit'))
    assert not result['passed'] and result['evidence_diagnostic'] == 'source_verdict_unbound'
    reviewer.mode = 'other_rule'
    result = submit(**request(valid, claim='Check an invented rule'))
    assert not result['passed'] and result['evidence_diagnostic'] == 'source_rule_coverage'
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
