"""Exercise the shipped native regression with the native qualifier from #176."""
import asyncio
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path

import socketserver
import subprocess
import sys
import tempfile
import threading
import time

import pytest

from jiuwenswarm.ccv2.ccv2 import Host, encoded
from jiuwenswarm.factory import api, cc_factory, cc_selection, node_contract, rsi_cc_requests, scheduler, scheduler_actions
from jiuwenswarm.factory.node_finalize import draft_final
from jiuwenswarm.factory.store import Store
from jiuwenswarm.factory.taskgraph import plan_get, seed_plan
import test_rsi_cc_flow as flow


@contextmanager
def handoff_socket(environ):
    reads = []

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            packet = self.rfile.read()
            proc = subprocess.run(['node', 'operations/cc-handoff.mjs'], cwd=flow.PACKAGE,
                                  input=packet, capture_output=True, env=environ, timeout=45)
            self.wfile.write(proc.stdout)
            if 'repair_proposal' in json.loads(packet):
                reads.append(json.loads(packet)['repair_proposal'])

    with tempfile.TemporaryDirectory(dir='/tmp') as tmp:
        path = str(Path(tmp) / 'cc.sock')
        with socketserver.UnixStreamServer(path, Handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                yield dict(environ, RSI_CC_SOCKET=path), reads
            finally:
                server.shutdown()
                thread.join()


async def invoke_node(home, workspace, inputs, key, *, cc='engine.precision_lab', operation='evaluate'):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    env = dict(os.environ, FACTORY_HOME=str(home), FACTORY_TASK_ID='task', FACTORY_NODE_ID='inspect',
               FACTORY_AGENT_ROLE='actor')
    worker = StdioServerParameters(command=sys.executable, env=env, args=[
        '-m', 'jiuwenswarm.factory.node_worker', 'mcp', '--ccs', str(flow.SOURCE.parent),
        '--store', str(home / 'ccstore'), '--workspace', str(workspace), '--grant', 'process.exec'])
    async with stdio_client(worker) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            result = await session.call_tool('cc_call', {'cc': cc, 'capability': operation,
                                                         'inputs': inputs, 'key': key})
            assert not result.isError, result.content


@pytest.mark.skipif(not os.getenv('FACTORY_CC_PATCH_TEST_IMAGE'), reason='Requires the enrolled native runner image')
@pytest.mark.parametrize('expected,terminal', [(1, 'closed'), (2, 'diagnosis')])
def test_precision_repair_case(tmp_path, monkeypatch, expected, terminal):
    if not hasattr(flow, 'precision_patch'):
        pytest.skip('The shipped native qualification fixture is in PR #176')
    monkeypatch.delenv('FACTORY_CC_FACTORY', raising=False)
    cc, operation = 'engine.precision_lab', 'evaluate'
    bundle = flow.ROOT / 'jiuwenswarm/factory/ccs/precision_lab'
    home, workspace = tmp_path / 'factory', tmp_path / 'controller'
    why = 'Fresh mixed integer and float inputs must report the expected maximum error'
    finding = flow.rsi_finding(workspace, why)
    patch = tmp_path / 'precision.diff'
    patch.write_bytes(flow.precision_patch(bundle))
    inputs = flow.precision_inputs(2**53 + 5, float(2**53 + 4))
    parent = Host(home / 'ccstore').prepare(bundle)
    profile = dict(cc=cc, operation=operation, parent_release=parent, route='ccv2-native-image',
                   runner_image=os.environ['FACTORY_CC_PATCH_TEST_IMAGE'],
                   regression=dict(inputs=flow.precision_inputs(2**53 + 1, float(2**53)),
                                   parent_outputs=flow.precision_outputs(0.0, False), expected_outputs=flow.precision_outputs(1.0, False)),
                   happy=dict(inputs=flow.precision_inputs(3, 3), expected_outputs=flow.precision_outputs(0, True)))
    with Store(home) as store:
        store.create_task(dict(task_id='task', objective=why, contract_id=str(flow.contract_file(tmp_path, why)),
                               constraints={'cc_factory': dict(component_map=[flow.TARGET], max_seconds=120,
                                                                patch_profiles={operation: profile})}, allowed_effects=['process.exec']))
        seed_plan(store, store.get_task('task'))
        obs = store.append_observation('task', dict(kind='operation_example', values=profile['regression']))
        route = dict(run_id=flow.TRACE['factory_run_id'](str(home), 'task'), task_id='task', node_id='inspect',
                     finding_id=obs['obs_id'], home=str(home), factoryPath=str(flow.ROOT), python=sys.executable,
                     direct=dict(cc=cc, parent_release=parent, check_profile=operation),
                     success=dict(kind='node', operation=operation, inputs_sha256=hashlib.sha256(encoded(inputs)).hexdigest(),
                                  output_path=['result', 'max_abs_error'], expected=expected))
        routes = tmp_path / 'routes.json'
        routes.write_text(json.dumps({'routes': [route]}))
        with handoff_socket(dict(os.environ, RSI_OPERATIONS_DIR=str(tmp_path), RSI_CC_ROUTES=str(routes))) as (env, reads):
            def node(*args):
                return json.loads(subprocess.check_output(['node', *map(str, args)], cwd=flow.PACKAGE, env=env, text=True))
            # Only the diagnosis text and patch are supplied. Delivery uses the actual host receiver.
            sent = node('--input-type=module', '-e', """
                import {readFileSync} from 'node:fs';
                import {openWorkspace} from './operations/workspace.mjs';
                import {createRecord,digest} from './rsi/records/index.js';
                import {routesFromFile,sendDiagnosisProposal} from './operations/cc-handoff.mjs';
                import {openRepair} from './operations/repair-cases.mjs';
                const {controller:c}=openWorkspace(process.env.RSI_OPERATIONS_DIR);
                const [route]=routesFromFile(process.env.RSI_CC_ROUTES);
                const [source,why,patch]=process.argv.slice(1);
                const source_ref=JSON.parse(source);
                const action={mode:'direct',cc:route.direct.cc,why,patch:readFileSync(patch,'utf8'),route_pin:digest(route)};
                const ref=c.store.put(createRecord({factory_id:c.factoryId,kind:'artifact',refs:[source_ref],
                  producer:{role:'orchestrator',skills:[],models:[]},payload:{artifact_type:'rsi_diagnosis_advisory',
                  content:{summary:why,cc_request:action}}}));
                c.store.transaction(()=>{
                  openRepair(c,route,ref,{key:source_ref.sha256,source_ref});
                  c.store.appendEvent('rsi_cc_diagnosis_ready',{factory_id:c.factoryId,run_id:route.run_id,ref});
                });
                console.log(JSON.stringify(await sendDiagnosisProposal(c,[route])));
                c.store.close();
            """, json.dumps(finding), why, patch)
            hint, = rsi_cc_requests.pending(store, 'task', 'inspect')
            turn = scheduler.issue_turn(store, 'task', 'inspect', 1, deadline_s=120)
            monkeypatch.setenv('FACTORY_AGENT_ROLE', 'scheduler')
            monkeypatch.setenv('FACTORY_SCHEDULER_TURN', turn['token'])
            admitted = api.dispatch(store, 'task', 'scheduler.cc_request',
                                    {'inputs': dict(node_id='inspect', **hint['request'])})['result']
            assert admitted['admitted'], admitted
            rid = admitted['request_id']
            until = time.monotonic() + 125
            while time.monotonic() < until:
                scheduler_actions.poll_cc_requests(store, 'task')
                if cc_selection.resolve(store, 'task', rid):
                    break
                result = cc_factory.result(store, 'task', request_id=rid)
                if result and result['outcome'] != 'experimental_admitted':
                    pytest.fail(str(result))
                time.sleep(0.1)
            child = cc_selection.resolve(store, 'task', rid)
            assert child and child['version'] == '1.0.4'
            def poll():
                state, = node('operations/orchestrator.mjs', 'repair-poll')
                return state
            def daemon_read():
                before = len(reads)
                daemon = subprocess.Popen(['node', 'operations/orchestrator.mjs', 'daemon'], cwd=flow.PACKAGE, env=env)
                try:
                    until = time.monotonic() + 15
                    while time.monotonic() < until:
                        assert daemon.poll() is None, 'Disposable orchestrator exited before receipt intake'
                        if len(reads) > before:
                            states = node('operations/orchestrator.mjs', 'repair-cases')
                            if states and states[0]['next'] == 'node':
                                assert reads[-1] == sent['proposal_id']
                                return states[0]
                        time.sleep(0.1)
                    pytest.fail('Disposable orchestrator did not recover its consumer wait')
                finally:
                    daemon.terminate()
                    daemon.wait(timeout=5)
            waiting = daemon_read()
            assert waiting['next'] == 'node' and waiting['release'] == child['release']
            assert daemon_read() == waiting
            task = store.get_task('task')
            current = next(n for n in plan_get(store, 'task')['nodes'] if n['node_id'] == 'inspect')
            final = draft_final(scheduler.preliminary_for(task, current, node_contract.for_task(task)))
            final['ccs'] = [dict(cc=cc, outputs=['result'], checker={'tools': []})]
            final['work'] = {'capability': cc + '.' + operation}
            assert scheduler.finalize(store, 'task', 'inspect', final, why)['admitted']
            current = next(n for n in plan_get(store, 'task')['nodes'] if n['node_id'] == 'inspect')
            scheduler.bind_dispatch(store, 'task', current)
            call = 'precision-fresh-' + terminal
            asyncio.run(invoke_node(home, tmp_path, inputs, call))
            receipt = Host(home / 'ccstore').status(call)
            assert receipt['outputs']['result']['max_abs_error'] == 1
            done = poll()
            assert done['case_id'] == waiting['case_id'] and done['next'] == terminal and poll() == done
            memory = node('--input-type=module', '-e', """
                import {openWorkspace} from './operations/workspace.mjs';
                import {repairHistory} from './operations/repair-cases.mjs';
                import {routesFromFile,sendDiagnosisProposal} from './operations/cc-handoff.mjs';
                const {controller:c}=openWorkspace(process.env.RSI_OPERATIONS_DIR);
                await sendDiagnosisProposal(c,routesFromFile(process.env.RSI_CC_ROUTES),()=>{throw Error('unexpected resubmission')});
                console.log(JSON.stringify({history:repairHistory(c,'engine.precision_lab'),
                  submissions:c.store.events({type:'rsi_cc_submitted'}).length,
                  proposals:c.store.events({type:'rsi_cc_proposed'}).length}));c.store.close();
            """)
            assert memory['submissions'] == memory['proposals'] == 1
            attempt, = memory['history']
            assert attempt['next'] == terminal and attempt['evidence_ref'] == done['evidence_ref']
            print(json.dumps(dict(case=done['case_id'], proposal=sent['proposal_id'], request=rid, waiting=waiting['next'],
                                  terminal=terminal, release=child['release'], qualification=done['qualification'],
                                  node=receipt['consumer_scope'], operation=receipt['capability'], call=call,
                                  result=receipt['outputs']['result']['max_abs_error'], expected=expected, submissions=1)))

