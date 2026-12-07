import assert from 'node:assert/strict';
import {DatabaseSync} from 'node:sqlite';
import {test} from 'node:test';
import {plannerActivity} from './planner-activity.mjs';
import {projectStatus} from './cockpit/status.mjs';

test('replays a rejected edit and a reviewed admission in the reader and operator feeds',()=>{
  const db = new DatabaseSync(':memory:');
  try {
    db.exec('CREATE TABLE events(seq INTEGER PRIMARY KEY, type TEXT, id TEXT UNIQUE, payload TEXT)');
    const factory='factory/test', version='2'.repeat(64), receipt='3'.repeat(64), run='4'.repeat(24);
    const start=Date.UTC(2026,11,7,20,40), completed=start+88000;
    const add=(type,id,payload)=>db.prepare('INSERT INTO events(type,id,payload) VALUES(?,?,?)')
      .run(type,id,JSON.stringify({factory,...payload}));
    const identity={cases:{trigger:{run}}};
    add('planner_trial_reserved','one',{at:start});
    add('planner_change_proposed','one/proposal',{attempt:'one',identity,candidate_sha256:'1'.repeat(64),hypothesis:'Internal proposal'});
    add('planner_trial_finished','one/finished',{attempt:'one',status:'rejected',reason:'resolve input need demo before dispatch. PRIVATE detail'});
    add('planner_trial_reserved','two',{at:start+60000});
    add('planner_change_proposed','two/proposal',{attempt:'two',identity,candidate_sha256:version});
    add('planner_trial_finished','two/finished',{attempt:'two',status:'admitted',receipt});
    add('planner_factory_activation','activation',{version,receipt,action:'admit',evidence:{attempt_id:'two',identity,
      cases:{trigger:{task_input:{contract:{id:'example-workshop'}}}},review:{cause:'Independent graph benefit'}}});
    add('planner_factory_activation','other',{factory:'elsewhere',version,receipt});
    const rows=plannerActivity(db,factory,()=>new Map([[receipt,completed]]));
    const worker={mode:'Autonomous',logs:[],plannerActivity:rows};
    const reader=projectStatus({},worker,{},false).orchestration.logs;
    assert.deepEqual(reader.map(e=>e.level),['ADMITTED','PROPOSAL','REJECTED','PROPOSAL']);
    assert.equal(reader[0].at,new Date(completed).toISOString());
    assert.match(reader[0].message,/New planner admitted.*example-workshop.*222222222222/);
    assert.match(reader[2].message,/unresolved input.*trial start time/);
    assert.equal(reader[2].at,new Date(start).toISOString());
    assert.doesNotMatch(JSON.stringify(reader),/PRIVATE|Internal proposal|Independent graph benefit/);
    const operator=projectStatus({},worker,{},true).operatorEvents;
    assert.ok(operator.find(e=>e.level==='REJECTED').comments[0].text.includes('PRIVATE detail'));
    assert.equal(operator.find(e=>e.level==='ADMITTED').refs[0].value,receipt);
    assert.equal(plannerActivity(db,factory,()=>new Map())[0].trialStart,true);
  } finally {db.close();}
});
