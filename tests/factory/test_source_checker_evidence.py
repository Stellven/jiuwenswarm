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


def test_distinct_writes_are_retained_once_even_when_the_same_transition_repeats():
    calls = [backend(i, 'write') for i in range(1, 4)]
    receipts = {row['call_id']: source(i, 'write', digest=digest, before=before)
                for i, (row, before, digest) in enumerate(zip(calls, (BEFORE, AFTER, BEFORE),
                                                               (AFTER, BEFORE, AFTER)), 1)}
    alias = dict(call_id='actor-call', cc=evidence.CC, capability='write', time=.9)
    result = dict(call_id='actor-call', call=calls[0]['call_id'], status='success', state='succeeded')
    submission = packet()
    submission['outputs']['source'] = {'kind': 'diff', 'file_versions': {PATH: {
        'base_sha256': BEFORE, 'candidate_sha256': AFTER}}}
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
    with pytest.raises(evidence.CoverageError) as error:
        node_check.NodeChecks(store)._bound_source_checker(request, values, packet(), trace(rows))
    assert error.value.code == 'source_evidence_budget'
    artifact = values['source_checker_audit']
    path = store.home / artifact['location']
    assert path.stat().st_mode & 0o777 == 0o600
    data = path.read_bytes()
    assert hashlib.sha256(data).hexdigest() == artifact['sha256']
    saved = json.loads(data)
    assert saved['traces']['calls'] == rows
    assert len(saved['projection']['incidents']) == len(rows)


def test_source_checker_declines_same_unjudgeable_request_before_reviewer(store):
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
    assert not result['passed'] and not runner.reviewer.packets
    again = runner.start('task', 'sources', 'cc:' + evidence.CC, **args)
    assert again['cached'] and again['request_seq'] == result['request_seq']
    assert not runner.reviewer.packets
