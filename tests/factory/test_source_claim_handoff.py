"""Exercise the native Workbench handoff with an offline reviewer and scratch Git source."""
import asyncio
from copy import deepcopy
from datetime import timedelta
from hashlib import sha256
import json
import shlex
import sys
import tomllib
from uuid import uuid4

from mcp.server.fastmcp.exceptions import ToolError
from mcp.shared.memory import create_connected_server_and_client_session
import pytest

from jiuwenswarm.ccv2.agent_mcp import build
from jiuwenswarm.ccv2.ccv2 import Host
from jiuwenswarm.factory import (actor_source_tools, cc_selection, node_check, node_worker, scheduler,
                                scheduler_actions, source_claim, taskgraph)
from jiuwenswarm.factory.controller import configure_agent
from jiuwenswarm.factory.deep_agent_runtime import compact_text_payload
from jiuwenswarm.factory.node_finalize import draft_final
from jiuwenswarm.factory.source_workbench import Workbench
from test_node_check import git
from test_node_contracts import tiny_nodes, write_contract
from test_node_kit_fixtures import source_rule_replies

TASK, NODE, OUTPUT = 'scratch-claim', 'inspect_engine', 'engine_map'
CC = source_claim.CC
FILE = ':(glob)fixture.cpp'
SOURCE = 'é\nsource α\nspare\n'.encode()
ANCHOR = 'source α'.encode()
OFFSET = len('é\n'.encode())


@pytest.fixture
def workbench_claim(store, tmp_path, monkeypatch):
    return setup_workbench(store, tmp_path, monkeypatch)


def setup_workbench(store, tmp_path, monkeypatch, *, shared=False):
    workspace = store.home / 'agent-workspace'
    subpath = 'repos/source' if shared else 'source'
    root = workspace / subpath
    root.mkdir(parents=True)
    (root / FILE).write_bytes(SOURCE)
    git(root, 'init', '-q')
    git(root, '--literal-pathspecs', 'add', '--', FILE)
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
    constraints = dict(local_commits=True)
    if shared:
        constraints['parallel'] = dict(max_nodes=2, worktrees=False)
    task = store.create_task(dict(task_id=TASK, objective='Inspect scratch source',
                                  source=dict(subpath=subpath, pre_integration_commit=head),
                                  constraints=constraints, allowed_effects=grants,
                                  contract_id=write_contract(tmp_path, document)))
    taskgraph.seed_plan(store, task)
    archive = store.home / 'ccstore'
    capsule = node_check.capsule_folder(CC)
    if shared:
        host = Host(archive)
        release = host.prepare(capsule)
        declaration, folder = host.release(release)
        pin = dict(cc=CC, version=declaration['version'], release=release, folder=str(folder),
                   capabilities=['inspect', 'read'])
        registration = scheduler.host_record(store, TASK, cc_selection.KIND, dict(pin, qualification={}),
                                             **cc_selection.PROVENANCE, limitations='Scratch registration fixture')
        scheduler.host_record(store, TASK, scheduler_actions.CC_RESOLVED_KIND,
                              dict(node_id=NODE, request_id='fixture', selected=dict(pin, registration=registration['obs_id'])),
                              by='controller', module='scheduler_actions', limitations='Scratch selection fixture')
    final = scheduler.finalize(store, TASK, NODE, draft_final(node), 'Bind the Workbench role')
    assert final['admitted'], final
    active = next(n for n in taskgraph.plan_get(store, TASK)['nodes'] if n['node_id'] == NODE)
    binding = scheduler.bind_dispatch(store, TASK, active)
    assigned = workspace if shared else root
    for key, value in dict(FACTORY_HOME=store.home, FACTORY_TASK_ID=TASK, FACTORY_NODE_ID=NODE,
                           FACTORY_WORKSPACE=assigned, FACTORY_ACTOR_DISPATCH_DIGEST=binding['digest'],
                           FACTORY_PYTHON=sys.executable).items():
        monkeypatch.setenv(key, str(value))
    catalog = node_worker.actor_catalog([capsule.parent], archive, grants, assigned, store.home, TASK, NODE)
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


def publish_claim(store, claim, **fields):
    return store.append_observation(TASK, dict(kind=OUTPUT, values=dict(
        node_id=NODE, output=OUTPUT, workbench=claim, **fields)))['obs_id']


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
    retained = {'refs': dict(refs, source_claims=[claim])}
    expected = node_check._sha(dict(kind='evidence', refs=retained['refs'], records=[store.read(TASK, obs_id)]))
    assert node_check._subject(store, TASK, 'evidence', retained)[0] == expected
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
    refuse('contradictory binding', claim, binding='b' * 64)
    refuse('contradictory generation', claim, generation={'final_generation': 99})

    untracked = root / 'unclaimed.cpp'
    untracked.write_text('Outside the certified extents.')
    refuse('untracked checkout change', claim, dirty=False)
    untracked.unlink()

    replacement = root / 'replacement.cpp'
    replacement.write_bytes(SOURCE)
    replacement.replace(root / FILE)
    stale = submit(obs_id)
    assert stale['evidence_diagnostic'] == 'source_evidence_unresolved', stale
    assert not stale.get('cached') and len(packets) == 1
    assert path.read_bytes() == data


def test_opaque_workbench_reference_is_refused_even_with_native_calls(store, workbench_claim):
    _, _, _, _, tool, _, submit, packets, args = workbench_claim
    result = tool('cc_source_recheck_ranges', args)
    claim = dict(native_recheck_receipt=uuid4().hex, inspection_call_ids=result['inspection_call_ids'],
                 file_sha256={FILE: sha256(SOURCE).hexdigest()})
    obs = store.append_observation(TASK, dict(kind=OUTPUT, values=dict(node_id=NODE, output=OUTPUT,
        checkout=result['checkout']['root'], commit=result['checkout']['head'], tree=result['checkout']['tree'],
        workbench=claim)))
    verdict = submit(obs['obs_id'])
    assert verdict['evidence_diagnostic'] == 'source_evidence_unresolved', verdict
    assert 'Run cc_source_recheck_ranges under this dispatch' in verdict['reason']
    assert not packets


def seal_native_claim(workbench, host, binding, extent, *, read_host=None):
    """Recreate a retained claim independently of the current issuance checks."""
    release = binding['releases'][CC]['release']
    start = host.call(release, 'inspect', {'limit': 1})
    page = (read_host or host).call(release, 'read', dict(path=extent['path'], offset=extent['offset'],
                                                        limit=extent['end_offset'] - extent['offset']))
    end = host.call(release, 'inspect', {'limit': 1})
    assert all(call['state'] == 'succeeded' for call in (start, page, end)), (start, page, end)
    checkout = {key: start['outputs']['result'][key] for key in ('root', 'head', 'tree')}
    info = workbench.root.stat()
    stamps = {extent['path']: workbench.source_stamp(extent['path'])}
    result = dict(dispatch=binding['digest'], checkout=checkout, inspection_call_ids=[start['call'], end['call']],
                  ranges=[dict(extent, bounded_read_call_ids=[page['call']])])
    return source_claim.seal(workbench.store.home, host.consumer_scope(release), release,
                             dict(checkout, device=info.st_dev, inode=info.st_ino), stamps, result)


def test_shared_checkout_recertifies_and_submits_through_native_mcp(store, tmp_path, monkeypatch):
    root, archive, binding, catalog, _, _, submit, packets, args = setup_workbench(store, tmp_path, monkeypatch,
                                                                                shared=True)
    task = store.get_task(TASK)
    workspace = store.home / 'agent-workspace'
    assert root.parent != workspace
    reviewer = tmp_path / 'offline_source_reviewer.py'
    reviewer.write_text('''import json, os, sys
assert os.environ['FACTORY_REVIEW_ROLE'] == 'checker'
packet = json.loads(sys.stdin.read().splitlines()[-1])
proof, = packet['traces']['source_claims']
assert proof['consumer']['registration']
keys = ('path', 'sha256', 'offset', 'end_offset', 'span_sha256')
fact = dict(kind='source_claim', **proof['checkout'], ranges=[
    {key: row[key] for key in keys} for row in proof['ranges']])
rules = [dict(rule=number, status='pass', evidence='Reviewed the exact scratch source', citations=[proof['ref']],
              judgment=dict(scope={name: item['scope'] for name, item in scopes.items()}, facts={proof['ref']: fact}))
         for number, scopes in packet['traces']['rule_evidence'].items()]
print(json.dumps(dict(verdict='pass', rules=rules, findings=[])))
''')
    config_path = configure_agent(task, task['allowed_effects'], store.home, node_id=NODE, cwd=None)
    config = tomllib.loads(config_path.read_text())['mcp_servers']['cc']
    assert config['env']['FACTORY_WORKSPACE'] == str(workspace)
    monkeypatch.setenv('PYTHONPATH', config['env']['PYTHONPATH'])
    monkeypatch.setenv('FACTORY_REVIEW_CMD', shlex.join([sys.executable, str(reviewer)]))
    server = build(catalog)
    actor_source_tools.register(server, catalog)

    async def submit_over_mcp():
        async with create_connected_server_and_client_session(server, timedelta(seconds=25)) as session:
            async def call(name, arguments):
                reply = await session.call_tool(name, arguments)
                assert not reply.isError, reply
                return reply.structuredContent or json.loads(reply.content[0].text)

            async def native(cc, capability, **inputs):
                receipt = await call('cc_call', dict(cc=cc, capability=capability, inputs=inputs))
                assert receipt['state'] == 'succeeded', receipt
                return receipt['outputs']

            certified = await call('cc_source_recheck_ranges', args)
            assert certified['checkout']['root'] == str(root)
            published = await native('factory.evidence', 'publish', type='observation', record=dict(kind=OUTPUT,
                                     values=dict(node_id=NODE, output=OUTPUT, workbench=certified['workbench'])))
            refs = {'evidence_ids': [published['record']['obs_id']]}
            await native('factory.node_check', 'start', node_id=NODE, output='cc:' + CC,
                         candidates={OUTPUT: {'refs': refs}}, step_claim='Review native shared checkout')
            async with asyncio.timeout(30):
                while True:
                    status = await native('factory.node_check', 'status', node_id=NODE)
                    if row := status['result']['signoffs'].get(CC):
                        if row['state'] == 'finished':
                            assert row['passed'], row.get('reason')
                            break
                    await asyncio.sleep(.1)
            return certified

    certified = asyncio.run(submit_over_mcp())
    release = binding['releases'][CC]['release']
    with Host.archived_calls(archive, include_resources=True) as read:
        call_ids = [*certified['inspection_call_ids'], *certified['ranges'][0]['bounded_read_call_ids']]
        for call_id in call_ids:
            receipt = read(call_id)
            assert receipt['resources'] == dict(workspace=dict(kind='workspace', path=str(workspace)))
            assert receipt['consumer_scope'] == catalog.host.consumer_scope(release)
            assert receipt['consumer_scope']['registration'] and receipt['release'] == release

    # Native read still succeeds when started from the checkout, but the mixed
    # receipt must fail even with the exact release and registered consumer.
    wrong = type(catalog.host)(archive, resources=dict(workspace=dict(kind='workspace', path=str(root))),
                               session_grants=task['allowed_effects'])
    workbench = Workbench(store, TASK, checkout=root, bound_node=NODE)
    mixed = seal_native_claim(workbench, catalog.host, binding, args['ranges'][0], read_host=wrong)
    verdict = submit(publish_claim(store, mixed), 'Reject mixed shared checkout resources')
    assert verdict['evidence_diagnostic'] == 'source_evidence_unresolved', verdict
    assert 'outside the exact consumer, release or request' in verdict['reason']
    assert not packets


@pytest.mark.parametrize('source', ['ignored', 'assume-unchanged'])
def test_certification_requires_pinned_blob_at_issuance_and_review(store, workbench_claim, source):
    root, _, binding, catalog, tool, _, submit, packets, args = workbench_claim
    path = 'ignored.cpp' if source == 'ignored' else FILE
    data = b'working source outside the pinned blob\n'
    if source == 'ignored':
        (root / '.git' / 'info' / 'exclude').write_text(path + '\n')
    else:
        git(root, '--literal-pathspecs', 'update-index', '--assume-unchanged', '--', path)
    (root / path).write_bytes(data)
    assert git(root, 'status', '--porcelain', '--untracked-files=all') == ''
    extent = dict(path=path, offset=0, end_offset=len(data), sha256=sha256(data).hexdigest())
    reason = 'tracked regular file' if source == 'ignored' else 'differ from the pinned Git blob'
    with pytest.raises(ToolError, match=reason):
        tool('cc_source_recheck_ranges', dict(args, ranges=[extent]))
    assert not (store.home / 'source-claims').exists()

    workbench = Workbench(store, TASK, checkout=root, bound_node=NODE)
    retained = seal_native_claim(workbench, catalog.host, binding, extent)
    verdict = submit(publish_claim(store, retained))
    assert verdict['evidence_diagnostic'] == 'source_evidence_unresolved', verdict
    assert reason in verdict['reason']
    assert not packets


def test_source_witness_is_current_after_review(store, workbench_claim):
    root, _, _, _, tool, checks, submit, packets, args = workbench_claim
    ref = tool('cc_source_recheck_ranges', args)['workbench']
    reviewer = checks._reviewer

    def review_and_change(prompt, *, role, workspace):
        reply = reviewer(prompt, role=role, workspace=workspace)
        git(root, '--literal-pathspecs', 'update-index', '--assume-unchanged', '--', FILE)
        (root / FILE).write_bytes(SOURCE[:-1] + b' ')
        assert git(root, 'status', '--porcelain', '--untracked-files=all') == ''
        return reply

    review_and_change.identity = reviewer.identity
    checks._reviewer = review_and_change
    verdict = submit(publish_claim(store, ref))
    assert verdict['outcome'] == 'superseded' and not verdict['passed'], verdict
    assert 'changed during review' in verdict['reason'] and len(packets) == 1


def test_explicit_generation_matches_json_types(store, workbench_claim):
    _, _, binding, _, tool, _, submit, packets, args = workbench_claim
    claim = tool('cc_source_recheck_ranges', args)['workbench']
    generation = dict(final=binding['final_digest'], final_generation=binding['generation'], reopen=binding['reopen'])
    for invalid in (float(binding['generation']), True, False):
        verdict = submit(publish_claim(store, claim, generation=dict(generation, final_generation=invalid)))
        assert verdict['evidence_diagnostic'] == 'source_evidence_unresolved', verdict
        assert 'different task, dispatch or generation' in verdict['reason']
        assert not packets
    verdict = submit(publish_claim(store, claim, generation=generation))
    assert verdict['passed'] and len(packets) == 1, verdict
