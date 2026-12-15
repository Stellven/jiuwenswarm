"""Exercise the native Workbench handoff with an offline reviewer and scratch Git source."""
import asyncio
from copy import deepcopy
from hashlib import sha256
import json
import sys
import time
from uuid import uuid4

import pytest

from jiuwenswarm.ccv2.agent_mcp import build
from jiuwenswarm.ccv2.ccv2 import Host
from jiuwenswarm.factory import actor_source_tools, node_check, node_worker, scheduler, source_claim, taskgraph
from jiuwenswarm.factory.deep_agent_runtime import compact_text_payload
from jiuwenswarm.factory.node_finalize import draft_final
from test_node_check import git
from test_node_contracts import tiny_nodes, write_contract
from test_node_kit_fixtures import source_rule_replies

TASK, NODE, OUTPUT = 'scratch-claim', 'inspect_engine', 'engine_map'
CC = source_claim.CC
FILE = 'fixture.cpp'
SOURCE = 'é\nsource α\nspare\n'.encode()
ANCHOR = 'source α'.encode()
OFFSET = len('é\n'.encode())


@pytest.fixture
def workbench_claim(store, tmp_path, monkeypatch):
    root = store.home / 'agent-workspace' / 'source'
    root.mkdir(parents=True)
    (root / FILE).write_bytes(SOURCE)
    git(root, 'init', '-q')
    git(root, 'add', FILE)
    git(root, 'commit', '-qm', 'Fixture source')
    head = git(root, 'rev-parse', 'HEAD')
    grants = ['workspace.read', 'workspace.write', 'process.exec']
    document = tiny_nodes()
    node, dependent, deliver = document['nodes']
    node.update(node_id=NODE, kind='inspect', stage='preliminary', verifier={'review': True},
                outputs=[dict(name=OUTPUT, kind='evidence', criteria=['Inspect the fixture source.'])],
                ccs=[dict(cc=CC, outputs=[OUTPUT], checker={'tools': []})], work={'helpful_ccs': [CC]})
    dependent.update(predecessors=[NODE], inputs=[{'name': 'change', 'from': f'{NODE}.{OUTPUT}'}])
    for successor in (dependent, deliver):
        successor['ccs'][0]['cc'] = CC
    task = store.create_task(dict(task_id=TASK, objective='Inspect scratch source',
                                  source=dict(subpath=root.name, pre_integration_commit=head),
                                  constraints=dict(local_commits=True), allowed_effects=grants,
                                  contract_id=write_contract(tmp_path, document)))
    taskgraph.seed_plan(store, task)
    final = scheduler.finalize(store, TASK, NODE, draft_final(node), 'Bind the Workbench role')
    assert final['admitted'], final
    active = next(n for n in taskgraph.plan_get(store, TASK)['nodes'] if n['node_id'] == NODE)
    binding = scheduler.bind_dispatch(store, TASK, active)
    for key, value in dict(FACTORY_HOME=store.home, FACTORY_TASK_ID=TASK, FACTORY_NODE_ID=NODE,
                           FACTORY_WORKSPACE=root, FACTORY_ACTOR_DISPATCH_DIGEST=binding['digest'],
                           FACTORY_PYTHON=sys.executable).items():
        monkeypatch.setenv(key, str(value))
    archive = store.home / 'ccstore'
    ccs = node_check.capsule_folder(CC).parent
    catalog = node_worker.actor_catalog([ccs], archive, grants, root, store.home, TASK, NODE)
    actor = build(catalog)
    actor_source_tools.register(actor, catalog)

    def tool(name, arguments):
        raw = asyncio.run(actor.call_tool(name, arguments))
        return raw[1] if isinstance(raw, tuple) else json.loads(raw[0].text)

    packets = []

    class Reviewer:
        identity = 'fixture:offline-workbench-source-claim'

        def __call__(self, prompt, *, role, workspace):
            assert role == 'checker'
            packet = json.loads(prompt.splitlines()[-1])
            packets.append(packet)
            return json.dumps(dict(verdict='pass', rules=source_rule_replies(packet), findings=[]))

    checks = node_check.NodeChecks(store, reviewer=Reviewer())

    def submit(obs_id, step='Review the source bytes'):
        return checks.start(TASK, NODE, 'cc:' + CC, candidates={OUTPUT: {'refs': {'evidence_ids': [obs_id]}}},
                            step_claim=step, background=False)

    extent = dict(path=FILE, sha256=sha256(SOURCE).hexdigest(), offset=OFFSET, end_offset=OFFSET + len(ANCHOR))
    args = dict(expected_head=head, ranges=[extent])
    return root, archive, binding, catalog, tool, checks, submit, packets, args


def test_typed_claim_is_bound_to_linked_candidate_and_exact_native_bytes(store, workbench_claim):
    root, archive, binding, _, tool, checks, submit, packets, args = workbench_claim
    certified = tool('cc_source_recheck_ranges', args)
    claim = certified['workbench']
    reread, = certified['ranges'][0]['bounded_read_call_ids']
    compacted = compact_text_payload(dict(certified, ranges=certified['ranges'] * 150), receipt_ref='fixture')
    assert len(compacted.encode()) <= 8192 and json.loads(compacted)['workbench'] == claim
    observation = tool('cc_call', dict(cc='factory.evidence', capability='publish', inputs=dict(type='observation',
        record=dict(kind=OUTPUT, values=dict(node_id=NODE, output=OUTPUT, workbench=claim)))))
    assert observation['state'] == 'succeeded', observation
    obs_id = observation['outputs']['record']['obs_id']
    refs = dict(evidence_ids=[obs_id])
    for wrong in ({'refs': refs, 'source_claims': [claim]}, {'refs': dict(refs, source_claims=[claim])}):
        with pytest.raises(node_check.CheckError, match='values.workbench of the linked observation'):
            checks.start(TASK, NODE, 'cc:' + CC, candidates={OUTPUT: wrong}, step_claim='Misplaced proof', background=False)
    assert not packets
    result = submit(obs_id)
    assert result['passed'], result
    assert not node_check.checks_for(store, TASK, NODE, 'node')
    assert submit(obs_id)['cached']
    packet, = packets
    assert packet['traces']['required_citations'] == {OUTPUT: [claim['ref']]}
    proof, = packet['traces']['source_claims']
    receipt, = proof['ranges']
    assert len(proof['inspections']) == 2 and proof['observation'] == obs_id
    assert proof['consumer'] == dict(task_id=TASK, node_id=NODE, cc=CC, binding=binding['digest'])
    assert proof['release'] == binding['releases'][CC]['release']
    assert proof['candidate_sha256'] == packet['outputs'][OUTPUT]['sha256']
    assert {key: receipt[key] for key in args['ranges'][0]} == args['ranges'][0]
    assert receipt['call_id'] == reread and receipt['span_sha256'] == sha256(ANCHOR).hexdigest()
    with Host.archived_calls(archive, include_resources=True) as read:
        native = read(reread)
        assert native['consumer_scope'] == proof['consumer']
        assert native['resources']['workspace'] == dict(kind='workspace', path=str(root))
        assert native['inputs'] == dict(path=FILE, offset=OFFSET, limit=len(ANCHOR))
        assert native['outputs']['result']['text'].encode() == ANCHOR
        assert native['receipt_sha256'] == receipt['receipt_sha256']
    assert 'consumer_scope' not in Host.archived_call(archive, reread)

    path = store.home / 'source-claims' / claim['ref']
    data = path.read_bytes()
    assert sha256(data).hexdigest() == claim['ref']
    sealed = json.loads(data)

    def refuse(label, value, **fields):
        obs = store.append_observation(TASK, dict(kind=OUTPUT, values=dict(node_id=NODE, workbench=value, **fields)))
        rejected = submit(obs['obs_id'], label)
        assert rejected.get('evidence_diagnostic') == 'source_evidence_unresolved', rejected
        assert len(packets) == 1

    def reseal(proof):
        return source_claim.seal(store.home, proof['consumer'], proof['release'], proof['identity'],
                                 proof['stamps'], proof['result'])

    for key, value in [('task_id', 'foreign-task'), ('node_id', 'foreign-node'), ('binding', 'a' * 64)]:
        changed = deepcopy(sealed)
        changed['consumer'][key] = value
        refuse(key, reseal(changed))
    changed = deepcopy(sealed)
    changed['release'] = 'a' * 64
    refuse('release', reseal(changed))
    changed = deepcopy(sealed)
    changed['result']['checkout']['root'] = str(root.parent)
    refuse('worktree', reseal(changed))
    for key, value in [('end_offset', OFFSET + len(ANCHOR) - 1), ('path', 'other.cpp'), ('sha256', 'a' * 64),
                       ('bounded_read_call_ids', [str(uuid4())])]:
        changed = deepcopy(sealed)
        changed['result']['ranges'][0][key] = value
        refuse(key, reseal(changed))
    refuse('unknown claim', dict(claim, ref='0' * 64))
    refuse('wrong type', dict(claim, claim_type='fixture.other/1'))
    refuse('malformed claim', [claim])
    refuse('contradictory candidate', claim, commit='b' * 40)

    replacement = root / 'replacement.cpp'
    replacement.write_bytes(SOURCE)
    replacement.replace(root / FILE)
    stale = submit(obs_id)
    assert stale['evidence_diagnostic'] == 'source_evidence_unresolved', stale
    assert not stale.get('cached') and len(packets) == 1
    assert path.read_bytes() == data


@pytest.mark.parametrize('fault', [None, 'missing-transport', 'foreign-dispatch', 'unscoped-native'])
def test_historical_explicit_claim_needs_independent_native_scope(store, workbench_claim, fault):
    root, archive, binding, catalog, _, _, submit, packets, args = workbench_claim
    release = binding['releases'][CC]['release']
    native = (Host(archive, resources=catalog.host.resources, session_grants=['process.exec'])
              if fault == 'unscoped-native' else catalog.host)
    scope = binding['digest']
    start = time.time()
    call_time = time.time()
    result = actor_source_tools._recheck_ranges(native, release, scope, **args)
    done = time.time()
    ref = uuid4().hex
    transport = dict(status='success', result=dict(isError=False, structuredContent=result, content=[]))
    query = dict(task_id=TASK, node_id=NODE, checkout=str(root),
                 dispatch='a' * 64 if fault == 'foreign-dispatch' else scope,
                 node=dict(node_id=NODE, dispatch=scope, generation=dict(final=binding['final_digest'],
                           final_generation=binding['generation'], reopen=binding['reopen'])))
    journal = store.home / 'sessions' / (TASK + '.jsonl')
    journal.parent.mkdir(exist_ok=True)
    events = [
        dict(event='turn.start', query=json.dumps(query), t=start),
        dict(event='chat.tool_call', t=call_time, tool_call=dict(name=source_claim.RECHECK, arguments=args,
                                                               tool_call_id=ref)),
        dict(event='chat.tool_result', t=done, tool_call_id=ref, tool_name=source_claim.RECHECK, result=transport),
        dict(event='turn.end', t=time.time()),
    ]
    journal.write_text(''.join(json.dumps(dict(row, turn=1, session_id='offline-actor')) + '\n' for row in events))
    if fault != 'missing-transport':
        folder = store.home / 'tool-receipts' / sha256(TASK.encode()).hexdigest() / sha256(b'offline-actor').hexdigest()
        folder.mkdir(parents=True)
        (folder / (ref + '.json')).write_text(json.dumps(transport))
    claim = dict(native_recheck_receipt=ref, inspection_call_ids=result['inspection_call_ids'],
                 file_sha256={FILE: sha256(SOURCE).hexdigest()})
    obs = store.append_observation(TASK, dict(kind=OUTPUT, values=dict(node_id=NODE, output=OUTPUT,
        checkout=str(root), commit=result['checkout']['head'], tree=result['checkout']['tree'], workbench=claim)))
    verdict = submit(obs['obs_id'])
    if fault:
        assert verdict['evidence_diagnostic'] == 'source_evidence_unresolved', verdict
        assert not packets
    else:
        assert verdict['passed'], verdict
        proof, = packets[0]['traces']['source_claims']
        assert proof['ref'] == ref and proof['legacy_transport_sha256'] == sha256(source_claim.encode(transport)).hexdigest()
        assert proof['ranges'][0]['span_sha256'] == sha256(ANCHOR).hexdigest()
