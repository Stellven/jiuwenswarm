"""Exercise a real Scheduler frontier with one isolated fault at a time (#122)."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys

import pytest

from jiuwenswarm.ccv2.ccv2 import Host
from jiuwenswarm.factory import api, rsi_cc_requests, scheduler, scheduler_change
from jiuwenswarm.factory.final_binding import release_digest
from test_node_finalize import planned
from test_rsi_blind_owners import BATCHES, CAPSULE, SCHEDULER, command, deploy, evidence, read, write


ROOT = Path(__file__).resolve().parents[2]
CC = "logistics.dispatch_math"
ACTION = """
import {main} from './packages/software-factory-rsi/rsi/cli/index.js';
import {Store} from './packages/software-factory-rsi/rsi/store/index.js';
import {artifact} from './packages/software-factory-rsi/integrations/m2/assess.js';
import {ccRouteForFinding} from './packages/software-factory-rsi/operations/component-action.mjs';
import {parseDiagnosisResponse} from './packages/software-factory-rsi/operations/orchestrator.mjs';
import {routeSchedulerChange,finalizationReplay} from './packages/software-factory-rsi/operations/scheduler-change.mjs';
import {readFileSync,writeFileSync} from 'node:fs';
import assert from 'node:assert/strict';
const {packet,binding,python}=JSON.parse(readFileSync(0,'utf8'));
await main(['init','--factory',process.cwd(),'--workspace','../ops/controller'],{write(){}});
const store=new Store('../ops/controller');
const {factoryId}=store.events({type:'workspace_config'})[0].payload;
const c={store,factoryId,now:Date.now};
const call=packet.run.find(r=>r.kind==='capsule_call_output');
const {records,capacity}=call.inputs.argument;
const owner=finalizationReplay(packet)?'scheduler':
  call.outputs.result!==Math.ceil(records/capacity)?'cc':'unknown';
const diagnosis={owner,citations:packet.run.map(r=>r.id),finding:'Missing final batch'};
const finding=artifact(c,'scheduler_component_diagnosis',{run_id:packet.run_id,
  plan_record_sha256:packet.plan_record_sha256,correction_id:packet.correction_id,
  revision:binding.revision,diagnosis},[]);
const route=()=>routeSchedulerChange(c,{python,scheduler_trial:true},packet,binding,diagnosis,finding);
const change=await route();
assert.deepEqual(await route(),change);
if(change) {
  // Granite also serves retries from the case journal, above the owner route.
  const {dispatchCapabilityStrategy}=await import('./packages/software-factory-rsi/operations/capability-strategy.mjs');
  const case_id='a'.repeat(64), report_sha256='b'.repeat(64);
  const proposal={strategy:{action:'scheduler_change',rationale:'Missing frontier',validation:'Replay'}};
  const evidence_ref=artifact(c,'rsi_engine_observation',{report_sha256});
  const ref=artifact(c,'rsi_diagnosis_advisory',{improvement:proposal},[evidence_ref]);
  const event={factory_id:factoryId,case_id,run_id:'engine-test',native_factory_run_id:packet.run_id,
    report_sha256,proposal,ref,evidence_ref};
  const schedulerOwner={binding,finding_ref:finding,evidence_ref:artifact(c,'scheduler_evidence',packet),
    settings:{python,scheduler_trial:true}};
  const enrollment={factory_id:factoryId,case_id,allowed_actions:['scheduler_change'],
    capabilities:{component:{scheduler:schedulerOwner}}};
  const dispatch=(input=event)=>dispatchCapabilityStrategy({...c,status:()=>({})},input,
    {enrollment,authorized:()=>true});
  const saved=await dispatch();
  assert.equal(saved.status,'verified');
  assert.deepEqual(saved.owner_result,change.result);
  assert.deepEqual(await dispatch(),saved);
  await assert.rejects(dispatch({...event,native_factory_run_id:'0'.repeat(24)}),/native run/);
  // A retry must revalidate both the revision and the retained plan.
  const path='../ops/planner-scope.json';
  const scope=JSON.parse(readFileSync(path));
  const changed=structuredClone(scope);
  changed.component_sources[packet.run_id].revision='0'.repeat(40);
  writeFileSync(path,JSON.stringify(changed));
  await assert.rejects(route,/Different Scheduler revision or source/);
  await assert.rejects(dispatch,/Different Scheduler revision or source/);
  writeFileSync(path,JSON.stringify(scope));
  const scheduler='jiuwenswarm/factory/scheduler.py';
  const source=readFileSync(scheduler);
  writeFileSync(scheduler,source.toString()+'\\n# changed after diagnosis');
  await assert.rejects(route,/Different Scheduler revision or source/);
  await assert.rejects(dispatch,/Different Scheduler revision or source/);
  writeFileSync(scheduler,source);
  const graph='../home/planner_handoff/graph.json';
  const original=readFileSync(graph);
  writeFileSync(graph,'{}');
  await assert.rejects(route);
  await assert.rejects(dispatch);
  writeFileSync(graph,original);
}
const target=ccRouteForFinding([{run_id:packet.run_id}],packet,'Autonomous',diagnosis);
const action=parseDiagnosisResponse(JSON.stringify({finding:diagnosis.finding,next_check:'Check the final batch',
  cc_request:{mode:'indirect',cc:call.producer,why:diagnosis.finding}}),{labRequested:false,route:target});
const cc=action.cc_request??null;
console.log(JSON.stringify({owner,cc,requests:store.events({type:'scheduler_change_requested'}).length,
 trials:store.events({type:'scheduler_change_evaluated'}).length,
 request:change && store.resolve(change.ref).payload.content,
 receipt:change && store.resolve(change.result).payload.content}));
store.close();
"""


@pytest.mark.skipif(not shutil.which("bwrap"), reason="Accepted planner handoff and Scheduler require Linux bubblewrap")
@pytest.mark.parametrize("fault", ["cc", "scheduler"])
def test_missing_batch_routes_to_one_owner(tmp_path, planned, monkeypatch, fault):
    isolated = tmp_path / "src"
    for name in ("jiuwenswarm", "packages/software-factory-rsi"):
        shutil.copytree(ROOT/name, isolated/name, ignore=shutil.ignore_patterns("__pycache__", "node_modules", ".git"))
    path = isolated/SCHEDULER
    code = path.read_text().encode()  # deploy() writes the fixture in text mode.
    # A private, immutable deployment and a real accepted plan, handoff and Host call.
    command(["git", "init", "--quiet"], cwd=isolated)
    command(["git", "add", "--", "jiuwenswarm/factory/plan_compile.py", "jiuwenswarm/ccv2/ccv2.py"], cwd=isolated)
    deploy(isolated, fault)
    env = dict(os.environ, PYTHONPATH=os.pathsep.join([str(isolated), str(ROOT/"tests/factory")]),
               PYTHONDONTWRITEBYTECODE="1", JIUWENSWARM_DATA_DIR=str(tmp_path/"private"),
               RSI_OPERATIONS_DIR=str(tmp_path/"ops"), FACTORY_PLANNER_RELEASES=str(tmp_path/"registry"))
    command([sys.executable, ROOT/"tests/factory/test_rsi_blind_owners.py", fault], cwd=tmp_path, env=env)
    scope = read(tmp_path/"ops/planner-scope.json")
    write(tmp_path/"ops/planner-scope.json", dict(scope, scheduler_trial=True))
    packet = evidence(tmp_path, env)
    binding = scope["component_sources"][packet["run_id"]]
    source = binding["files"][SCHEDULER.as_posix()]
    assert read(tmp_path/"selection.json") == BATCHES[:2]
    result = json.loads(command(["node", "--input-type=module", "-e", ACTION], cwd=isolated, env=env,
                                packet=dict(packet=packet, python=sys.executable, binding=binding)))
    assert result["owner"] == fault
    assert result["requests"] == result["trials"] == int(fault == "scheduler")
    if fault == "scheduler":
        assert result["cc"] is None
        receipt = result["receipt"]
        assert receipt["status"] == "verified" and not receipt["activation"]
        assert receipt["candidate_sha256"] == hashlib.sha256(code).hexdigest()
        assert receipt["run_id"] == packet["run_id"] and receipt["revision"] == binding["revision"]
        assert receipt["plan_record_sha256"] == packet["plan_record_sha256"]
        assert receipt["replay"]["expected"] == BATCHES
        request = result["request"]
        fake = dict(request["replay"], expected=BATCHES[:2]+["unrecorded"], missing=["unrecorded"])
        for change in (dict(run_id="0"*24), dict(plan_record_sha256="0"*64), dict(revision="0"*40),
                       dict(source_sha256="0"*64), dict(replay=fake), dict(finding="another diagnosis")):
            rejected = json.loads(command([sys.executable, "-IB", isolated/"jiuwenswarm/factory/scheduler_change.py"],
                                          cwd=isolated, env=env, packet=dict(request, **change)))
            assert rejected["status"] == "rejected" and not rejected["activation"]
        host = Host(tmp_path/"home/ccstore", session_grants=["process.exec"])
        release = host.prepare(isolated/CAPSULE)
        for records in (9, 14, 12):
            expected = (BATCHES + ["extra_3"])[:(records+3)//4]
            replay = host.call(release, "delivery_batches", {"argument": {"records": records, "capacity": 4}},
                               key=f"verify-{records}", grants=["process.exec"])
            assert replay["outputs"]["result"] == len(expected)
            assert scheduler_change.probe(scheduler, expected) == expected
            assert any(test["expected"] == test["observed"] == expected for test in receipt["tests"])
        assert hashlib.sha256(path.read_bytes()).hexdigest() == source
        assert not planned._db.execute("SELECT 1 FROM observations WHERE kind IN "
               "('rsi_cc_proposal','cc_request','cc_factory_job')").fetchone()
    else:
        assert result["cc"]["cc"] == CC
        shutil.copytree(isolated/CAPSULE, tmp_path/"contract-capsules"/"dispatch")
        from jiuwenswarm.factory import node_check
        locate = node_check.capsule_folder
        monkeypatch.setattr(node_check, "capsule_folder", lambda cc, roots=None:
                            isolated/CAPSULE if cc == CC else locate(cc, roots))
        finding = planned.append_observation("pf", dict(kind="lab_finding", values={"reason":"missing batch"}))
        config = dict(component_map=["scope"], request_intakes={CC:dict(path="/intake.json", sha256="a"*64)})
        planned._db.execute("UPDATE tasks SET constraints=? WHERE task_id='pf'", (json.dumps({"cc_factory":config}),))
        change = dict(result["cc"], parent_release=release_digest(isolated/CAPSULE), finding_id=finding["obs_id"])
        rsi_cc_requests.submit(planned, "pf", "integrate", change)
        hint, = scheduler.finalize_brief(planned, "pf", "integrate")["rsi_cc_proposals"]["proposals"]
        turn = scheduler.issue_turn(planned, "pf", "integrate", 1, deadline_s=60)
        monkeypatch.setenv("FACTORY_AGENT_ROLE", "scheduler")
        monkeypatch.setenv("FACTORY_SCHEDULER_TURN", turn["token"])
        data = {"inputs":dict(hint["request"], node_id="integrate")}
        admitted = api.dispatch(planned.scoped("pf"), "pf", "scheduler.cc_request", data)["result"]
        assert admitted["admitted"] and admitted["sent"]["queued"], admitted
        assert api.dispatch(planned.scoped("pf"), "pf", "scheduler.cc_request", data)["result"]["reused"]


@pytest.mark.skipif(not shutil.which("bwrap"), reason="Scheduler candidate isolation requires Linux bubblewrap")
def test_scheduler_worker_confines_import_and_next_work(tmp_path, monkeypatch):
    secret = tmp_path/"outside"
    secret.write_text("local fixture")
    monkeypatch.setenv("FACTORY_TRIAL_CANARY", "must not reach the candidate")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    candidate = scheduler_change.SOURCE.read_bytes() + f"""
import resource, socket
def check_sandbox():
    assert 'FACTORY_TRIAL_CANARY' not in os.environ and 'PYTHONPATH' not in os.environ
    assert os.getcwd() == '/trial' and not os.path.exists({str(secret)!r})
    assert not os.path.exists('/proc') and not os.access(__file__, os.W_OK)
    assert os.environ['TMPDIR'] == '/trial/tmp'
    assert all(name == 'lo' for _, name in socket.if_nameindex())
    assert 0 < resource.getrlimit(resource.RLIMIT_CPU)[1] <= 10
    assert 0 < resource.getrlimit(resource.RLIMIT_AS)[1] <= 536870912
check_sandbox()
original = next_work
def next_work(host, task_id):
    check_sandbox()
    return original(host, task_id)
""".encode()
    assert scheduler_change._isolated_probe(candidate, [BATCHES]) == [BATCHES]
    assert secret.read_text() == "local fixture"


def test_scheduler_requires_sandbox(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda _: None)
    with pytest.raises(ValueError, match="bubblewrap"):
        scheduler_change._isolated_probe(b"raise AssertionError()", [BATCHES])
