"""Exercise a real Scheduler frontier with one isolated fault at a time (#122)."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from jiuwenswarm.ccv2.ccv2 import Host
from jiuwenswarm.factory import api, rsi_cc_requests, scheduler, scheduler_change
from jiuwenswarm.factory.final_binding import release_digest
from test_node_finalize import planned
from test_rsi_blind_owners import CAPSULE, SCHEDULER, install_batch_capsule


ROOT = Path(__file__).resolve().parents[2]
CC = "logistics.dispatch_math"
ACTION = """
import {main} from './packages/software-factory-rsi/rsi/cli/index.js';
import {Store} from './packages/software-factory-rsi/rsi/store/index.js';
import {artifact} from './packages/software-factory-rsi/integrations/m2/assess.js';
import {ccRouteForFinding} from './packages/software-factory-rsi/operations/component-action.mjs';
import {parseDiagnosisResponse} from './packages/software-factory-rsi/operations/orchestrator.mjs';
import {routeSchedulerChange,finalizationReplay} from './packages/software-factory-rsi/operations/scheduler-change.mjs';
import {readFileSync} from 'node:fs';
const {packet,binding,python}=JSON.parse(readFileSync(0,'utf8'));
await main(['init','--factory',process.cwd(),'--workspace','../controller'],{write(){}});
const store=new Store('../controller');
const {factoryId}=store.events({type:'workspace_config'})[0].payload;
const c={store,factoryId,now:Date.now};
const call=packet.run.find(r=>r.kind==='capsule_call_output');
const {records,capacity}=call.inputs.argument;
const owner=finalizationReplay(packet)?'scheduler':
  call.outputs.result!==Math.ceil(records/capacity)?'cc':'unknown';
const diagnosis={owner,citations:packet.run.map(r=>r.id),finding:'Missing final batch'};
const finding=artifact(c,'scheduler_component_diagnosis',diagnosis,[]);
const route=()=>routeSchedulerChange(c,{python,scheduler_trial:true},packet,binding,diagnosis,finding);
const change=await route();
await route();
const target=ccRouteForFinding([{run_id:packet.run_id}],packet,'Autonomous',diagnosis);
const action=parseDiagnosisResponse(JSON.stringify({finding:diagnosis.finding,next_check:'Check the final batch',
  cc_request:{mode:'indirect',cc:call.cc,why:diagnosis.finding}}),{labRequested:false,route:target});
const cc=action.cc_request??null;
console.log(JSON.stringify({owner,cc,requests:store.events({type:'scheduler_change_requested'}).length,
 trials:store.events({type:'scheduler_change_evaluated'}).length,
 receipt:change && store.resolve(change.result).payload.content}));
store.close();
"""


@pytest.mark.parametrize("fault", ["cc", "scheduler"])
def test_missing_batch_routes_to_one_owner(tmp_path, planned, monkeypatch, fault):
    isolated = tmp_path / "isolated"
    isolated.mkdir()
    for name in ("jiuwenswarm", "packages/software-factory-rsi"):
        shutil.copytree(ROOT/name, isolated/name, ignore=shutil.ignore_patterns("__pycache__", "node_modules", ".git"))
    install_batch_capsule(isolated, fault)
    path = isolated/SCHEDULER
    code = path.read_text()
    if fault == "scheduler":
        assert code.count("to_finalize=to_finalize,") == 1
        path.write_text(code.replace("to_finalize=to_finalize,", "to_finalize=to_finalize[:2],"))
    env = dict(os.environ, PYTHONPATH=str(isolated), PYTHONDONTWRITEBYTECODE="1",
               JIUWENSWARM_DATA_DIR=str(tmp_path/"private"))
    host = Host(tmp_path/"ccstore", session_grants=["process.exec"])
    release = host.prepare(isolated/CAPSULE)
    args = {"records": 9, "capacity": 4}
    response = host.call(release, "delivery_batches", {"argument": args}, key="delivery-batches", grants=["process.exec"])
    assert response["state"] == "succeeded"
    ids = ["batch-1", "batch-2", "batch-3"]
    out = subprocess.check_output([sys.executable, "-B", "-c",
        "from jiuwenswarm.factory import scheduler_change as s; import json,sys; "
        "print(json.dumps(s.probe(s.scheduler,json.loads(sys.argv[1]))))", json.dumps(ids)],
        cwd=isolated, env=env, text=True)
    offered = json.loads(out)
    assert offered[:response["outputs"]["result"]] == ids[:2]
    nodes = [{"node_id": key, "depends_on": [], "state": "proposed"} for key in ids]
    rows = [dict(id="graph", kind="accepted_graph", nodes=nodes),
            dict(id="call", kind="capsule_call_output", inputs={"argument": args}, outputs=response["outputs"],
                 cc=CC, node_id=ids[0], call_id=response["call"]),
            dict(id="boundary", kind="scheduler_component_boundary", node_id=ids[0], call_id=response["call"],
                 graph=dict(rev=1, nodes=nodes), next_work=dict(to_finalize=offered, waiting={
                     k:"waiting for the scheduler to finalize its node contract" for k in ids}))]
    source = hashlib.sha256(path.read_bytes()).hexdigest()
    packet = dict(packet=dict(run_id="blind", run=rows), python=sys.executable,
                  binding=dict(run_id="blind", revision="private-test", files={SCHEDULER.as_posix():source}))
    result = json.loads(subprocess.check_output(["node", "--input-type=module", "-e", ACTION], text=True,
                        cwd=isolated, env=env, input=json.dumps(packet)))
    assert result["owner"] == fault
    assert result["requests"] == result["trials"] == int(fault == "scheduler")
    if fault == "scheduler":
        assert result["cc"] is None
        receipt = result["receipt"]
        assert receipt["status"] == "verified" and not receipt["activation"]
        assert receipt["candidate_sha256"] == hashlib.sha256(code.encode()).hexdigest()
        for records in (9, 14, 12):
            expected = [f"batch-{i+1}" for i in range((records+3)//4)]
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
