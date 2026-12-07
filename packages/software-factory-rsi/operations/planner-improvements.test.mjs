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
  assert.match(admissions[0].tests[0].deltas[0],/none → check/);
  assert.equal(admissions[0].tests[1].graph,'Unchanged graph');
  const result=projectStatus({studios:[{planner_checks:[{version,run:'2'.repeat(24),revisions:0,outcome:'accept',finished:5},
    {run,version},{run:'3'.repeat(24),version:'other'}]}]},{plannerAdmissions:admissions},{},false);
  assert.equal(result.plannerAdmissions[0].future.length,1);
  assert.doesNotMatch(JSON.stringify(result),/privateBefore|privateAfter/);
  assert.equal(readPlannerDiff(root,receipt).diff,evidence.diff);
  assert.equal(readPlannerDiff(root,'c'.repeat(64)),null);
});
