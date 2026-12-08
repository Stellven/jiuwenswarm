import assert from 'node:assert/strict';
import {test} from 'node:test';
import {DatabaseSync} from 'node:sqlite';
import {mkdtempSync,mkdirSync,rmSync} from 'node:fs';
import {join} from 'node:path';
import {tmpdir} from 'node:os';
import {plannerAdmissions} from './planner-improvements.mjs';
import {projectStatus} from './cockpit/status.mjs';
import {readPlannerDiff} from './cockpit/planner-diff.mjs';

test('an admission stays discoverable beyond Activity and its patch and later runs stay tied to the receipt',t=>{
  const root=mkdtempSync(join(tmpdir(),'planner-improvement-'));
  mkdirSync(join(root,'controller'));
  const db=new DatabaseSync(join(root,'controller','journal.sqlite'));
  t.after(()=>{db.close();rmSync(root,{recursive:true,force:true});});
  db.exec('CREATE TABLE events(seq INTEGER PRIMARY KEY,type TEXT,payload TEXT)');
  const add=(type,p)=>db.prepare('INSERT INTO events(type,payload) VALUES(?,?)').run(type,JSON.stringify(p));
  add('workspace_config',{factoryId:'factory'});
  const version='a'.repeat(64), receipt='b'.repeat(64), run='1'.repeat(24);
  const parent={passed:true,graph_sha256:'0'.repeat(64)}, candidate={passed:true,graph_sha256:'1'.repeat(64)};
  const evidence={diff:'--- parent\n+++ child\n@@ -1,1 +1,1 @@\n-privateBefore\n+privateAfter',
    identity:{cases:{trigger:{run}}},cases:{trigger:{parent,candidate,changes:{inspect:{predecessors:{before:[],after:['check']}}}},
      control:{parent,candidate:parent,changes:{}}}};
  add('planner_factory_activation',{factory:'factory',action:'admit',receipt,version,seq:1,evidence});
  add('planner_factory_activation',{factory:'other',action:'admit',receipt:'c'.repeat(64),version,seq:1,evidence});
  for(let i=0;i<70;i++) add('planner_change_proposed',{factory:'factory'});
  const admissions=plannerAdmissions(db,'factory');
  assert.equal(admissions.length,1);
  assert.match(admissions[0].summary.tried,/no linked trial history/);
  assert.match(admissions[0].summary.tests,/2 of 2 workloads/);
  assert.match(admissions[0].tests[0].deltas[0],/none → check/);
  assert.equal(admissions[0].tests[1].graph,'Unchanged graph');
  const result=projectStatus({studios:[{planner_checks:[{version,run:'2'.repeat(24),revisions:0,outcome:'accept',finished:5},
    {run,version},{run:'3'.repeat(24),version:'other'}]}]},{plannerAdmissions:admissions},{},false);
  assert.equal(result.plannerAdmissions[0].future.length,1);
  assert.doesNotMatch(JSON.stringify(result),/privateBefore|privateAfter/);
  assert.equal(readPlannerDiff(root,receipt).diff,evidence.diff);
  assert.equal(readPlannerDiff(root,'c'.repeat(64)),null);
});

test('each admission summarizes only its own correction and attempts up to its receipt',t=>{
  const db=new DatabaseSync(':memory:');
  t.after(()=>db.close());
  db.exec('CREATE TABLE events(seq INTEGER PRIMARY KEY,id TEXT UNIQUE,type TEXT,payload TEXT)');
  const add=(id,type,p)=>db.prepare('INSERT INTO events(id,type,payload) VALUES(?,?,?)').run(id,type,JSON.stringify({factory:'F',key:'K',...p}));
  const reserve=(id,n,attrs={})=>add(id,'planner_trial_reserved',{attempt:n,...attrs});
  const fail=(id,reason)=>add(id+'/finished','planner_trial_finished',{status:'rejected',reason});
  const version='a'.repeat(64), prev='b'.repeat(64);
  reserve('unrelated',1,{key:'older policy'});
  fail('unrelated','unnecessary prerequisite');
  reserve('other',1,{factory:'other'});
  fail('other','material regression');
  reserve('first',1);
  fail('first','patch does not apply /tmp/private');
  reserve('second',2);
  add('second/proposal','planner_change_proposed',{candidate_sha256:prev,hypothesis:'private model text'});
  fail('second','resolve input need PRIVATE before dispatch');
  reserve('third',3);
  add('third/proposal','planner_change_proposed',{based_on:prev,candidate_sha256:version});
  const checks={passed:true,graph_sha256:prev};
  const evidence={attempt_id:'third',identity:{correction:{node:'stage_pack',expected:{outputs:[{criteria:['Before dispatch, admit verified private references as task inputs.']}]}}},
    cases:{trigger:{parent:checks,candidate:{...checks,graph_sha256:version},changes:{stage_pack:{
      predecessors:{before:[],after:['verify']},inputs:{after:[{from:'verify.input_admission',name:'input_admission'}]}}}}}};
  add('admission','planner_factory_activation',{action:'admit',version,receipt:version,seq:1,evidence});
  reserve('later',4);
  fail('later','hardcoded');
  const [item]=plannerAdmissions(db,'F');
  assert.match(item.summary.scheduler,/verified inputs before/);
  assert.match(item.summary.tried,/Attempt 1.*patch.*Attempt 2.*unresolved input/);
  assert.match(item.summary.retry,/attempt 3.*revised the rejected edit/);
  assert.match(item.summary.tests,/verification step before stage pack/);
  assert.match(item.summary.change,/wait for verified inputs/);
  assert.doesNotMatch(JSON.stringify(item),/PRIVATE|private|regression|unnecessary|Attempt 4|hardcoded/);
  reserve('fresh',1,{key:'next'});
  add('next','planner_factory_activation',{action:'admit',version:prev,receipt:prev,seq:2,evidence:{attempt_id:'fresh'}});
  const [fresh,old]=plannerAdmissions(db,'F');
  assert.match(fresh.summary.tried,/first recorded attempt/);
  assert.equal(fresh.summary.retry,undefined);
  assert.deepEqual(old.summary,item.summary);
});
