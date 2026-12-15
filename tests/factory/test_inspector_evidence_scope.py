"""Native inspector receipts through the node actor MCP and the host evidence check."""
import hashlib
from pathlib import Path
import subprocess
from types import SimpleNamespace

from jiuwenswarm.ccv2 import agent_mcp
from jiuwenswarm.ccv2.ccv2 import Host
from jiuwenswarm.factory import node_contract, node_finalize, node_worker, scheduler
from jiuwenswarm.factory.node_check import NodeChecks
from jiuwenswarm.factory.store import Store
from jiuwenswarm.factory.taskgraph import seed_plan

from test_capsules import CCS, setup
from test_node_contracts import write_contract
from test_node_kit_fixtures import RoleReviewer
from test_scheduler_runtime_v2 import graph_node, proposal


def test_direct_citation_of_native_inspector_observation(setup, monkeypatch, tmp_path):
    home, _ = setup
    task_id = 'inspect-task'
    cc = 'factory.engine_inspector'
    grants = ['workspace.read', 'process.exec']
    workspace = tmp_path / 'checkout'
    subprocess.run(['git', 'init', '-q', str(workspace)], check=True)
    subprocess.run(['git', '-C', str(workspace), '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
                    'commit', '--allow-empty', '-qm', 'Fixture checkout'], check=True)
    monkeypatch.setenv('FACTORY_TASK_ID', task_id)
    monkeypatch.setenv('FACTORY_AGENT_ROLE', 'actor')
    monkeypatch.setenv('FACTORY_NODE_ID', 'inspect_engine')
    monkeypatch.setenv('FACTORY_ACTOR_DISPATCH_DIGEST', '')

    def inspect(host, release):
        result = host.call(release, 'inspect', {'source': 'workspace'})
        assert result['state'] == 'succeeded', result
        return result

    with Store(home) as store:
        node_ids = ('inspect_engine', 'inspect_peer')
        inspect_nodes = [proposal(node_id) for node_id in node_ids]
        for node in inspect_nodes:
            node['ccs'][0]['cc'] = cc
        deliver = dict(node_id='deliver', stage='preliminary', kind='deliver', objective='Deliver the evidence',
                       predecessors=list(node_ids), hands_to='lab_manager', verifier=dict(review=True),
                       outputs=[dict(name='request', kind='lab_request')],
                       ccs=[dict(cc='factory.evidence', outputs=['request'], checker=dict(tools=[]))])
        contract_id = write_contract(tmp_path, dict(format=node_contract.FORMAT, nodes=[*inspect_nodes, deliver]))
        data = Path(contract_id).read_bytes()
        task = store.create_task(dict(task_id=task_id, objective='Capture source evidence', allowed_effects=grants,
                                      contract_id=contract_id, target='spark-gb10',
                                      constraints=dict(contract_sha256=hashlib.sha256(data).hexdigest())))
        store.put_artifact(task_id, 'contract', data, 'application/json', None)
        seed_plan(store, task)
        store.advance_decision(task_id, 0, {'hypothesis': 'Collect source observations'})

        host = Host(home / 'ccstore', resources={'workspace': {'kind': 'workspace', 'path': str(workspace)}},
                    session_grants=grants)
        unscoped = inspect(host, host.prepare(CCS / 'engine_inspector'))
        historical_ref = unscoped['outputs']['evidence']['observation_id']
        historical = store.read(task_id, historical_ref)
        assert 'node_id' not in historical['values']
        assert not historical['host_run']

        refs, nodes = {}, {}
        for node_id in node_ids:
            final = node_finalize.draft_final(next(spec for spec in inspect_nodes if spec['node_id'] == node_id))
            outcome = scheduler.finalize(store, task_id, node_id, final, 'Bind the inspector')
            assert outcome['admitted'], outcome
            node = graph_node(store, task_id, node_id)
            binding = scheduler.bind_dispatch(store, task_id, node)
            nodes[node_id] = node
            captured = []
            monkeypatch.setenv('FACTORY_NODE_ID', node_id)
            monkeypatch.setattr(agent_mcp, 'build', lambda catalog: SimpleNamespace(
                run=lambda: captured.append(inspect(catalog.host, catalog.release_for(cc)))))
            node_worker.mcp(['--ccs', str(CCS), '--store', str(home / 'ccstore'), '--workspace', str(workspace),
                             '--grant', 'workspace.read', '--grant', 'process.exec'])
            result, = captured
            refs[node_id] = result['outputs']['evidence']['observation_id']
            observation = store.read(task_id, refs[node_id])
            assert observation['values']['node_id'] == node_id
            assert 'attempt_id' not in observation['values']
            assert observation['host_run'] == dict(node_id=node_id, dispatch_digest=binding['digest'],
                                                   call_id=result['call'], cc_attempt=result['attempt'])
            artifact_id = result['outputs']['evidence']['artifact_id']
            assert observation['source_artifacts'] == [artifact_id]
            assert store.artifact_bytes(task_id, artifact_id)

        assert store.read(task_id, historical_ref) == historical
        unowned = store.put_artifact(task_id, None, b'unowned', 'text/plain', None)
        assert unowned['producer_attempt'] is None
        checks = NodeChecks(store, reviewer=RoleReviewer())
        node = nodes['inspect_engine']
        entry = inspect_nodes[0]['outputs'][0]
        own_ref = refs['inspect_engine']
        assert checks.host_check(task, node, entry, {'evidence_ids': [own_ref]})['passed']
        for foreign_ref in (refs['inspect_peer'], historical_ref, unowned['artifact_id']):
            verdict = checks.host_check(task, node, entry, {'evidence_ids': [own_ref, foreign_ref]})
            assert not verdict['passed']
            assert f'evidence {foreign_ref} is not linked to node inspect_engine' in verdict['reason']

        # The native inspector's call ID is not a Factory attempt. Find the parent even if it was omitted.
        own_artifact, = store.read(task_id, own_ref)['source_artifacts']
        other_artifact, = store.read(task_id, refs['inspect_peer'])['source_artifacts']
        submitted = {entry['name']: dict(refs=dict(evidence_ids=[own_artifact, other_artifact]))}
        result = checks.start(task_id, 'inspect_engine', 'cc:' + cc, candidates=submitted,
                              step_claim='Inspect workspace', background=False)
        assert not result['passed'] and not checks.reviewer.packets
        assert result['evidence_rejection']['unlinked_ids'] == [own_artifact, other_artifact]
        assert result['evidence_rejection']['parent_observations'] == {own_artifact: own_ref}

        # A different node's dispatch digest cannot be reused to claim ownership.
        monkeypatch.setenv('FACTORY_NODE_ID', 'inspect_engine')
        refused = host.call(host.prepare(CCS / 'engine_inspector'), 'inspect', {'source': 'workspace'})
        assert refused['state'] == 'failed' and refused['reason'] == 'SCOPE_DENIED', refused
        assert 'evidence' not in refused['outputs']
