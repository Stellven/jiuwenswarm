import test from 'node:test';
import assert from 'node:assert/strict';
import {mkdtempSync,rmSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {Store} from '../rsi/store/index.js';
import {Controller} from '../rsi/core/index.js';
import {loadProfile} from '../rsi/profiles/index.js';
import {createRecord} from '../rsi/records/index.js';
import {diagnoseComponent,repositoryEvidence} from './component-diagnosis.mjs';
import {grantAllowance} from './set_allowance.mjs';

const packet={run_id:'example',question:'Locate the first divergence.',run:[{id:'handoff',kind:'accepted_graph',inputs:[]}],
  repository:{rows:[{id:'compiler#L91',quote:'compile inputs'}],gap:''}};
function setup(t,tokens=100000) {
  const dir=mkdtempSync(join(tmpdir(),'component-diagnosis-'));
  let store;
  const open=()=>{
    store?.close(); store=new Store(dir);
    return new Controller({store,factoryId:'test',profile:loadProfile()});
  };
  const controller=open();
  grantAllowance(controller,{tokens,days:1,expected:null},{startDiagnosis:true});
  const mapRef=store.put(createRecord({kind:'factory_map_snapshot',factory_id:'test',
    payload:{sources:[],findings:[],readiness:[],mapping:[],gaps:[]}}));
  controller.setReadiness('read_runs','verified',{map_ref:mapRef});
  controller.advanceAutonomy('A1',{mapRef});
  t.after(()=>{store.close();rmSync(dir,{recursive:true,force:true});});
  return {controller,open};
}
function answer(role,extra={}) {
  return {text:JSON.stringify({finding:'Missing input in accepted graph',gap:'',
    citations:role==='run'?['handoff']:role==='repo'?['compiler#L91']:['handoff','compiler#L91'],
    ...(role==='lead' && {owner:'planner',alternative:'Dispatch followed graph.',next_check:'Replay parent.'}),...extra}),
    usage:{input_tokens:20,cached_input_tokens:1,output_tokens:8}};
}

test('restart consumes each role once and the two investigators have distinct evidence',async t=>{
  const {controller,open}=setup(t);
  const calls=[];
  const model=async ({input})=>{
    const body=JSON.parse(input);
    calls.push(body.role);
    if(body.role==='run') assert.deepEqual(body.evidence,packet.run);
    if(body.role==='repo') assert.deepEqual(body.evidence,packet.repository.rows);
    assert.ok(body.factory && !input.includes('expected_owner'));
    return answer(body.role);
  };
  assert.equal((await diagnoseComponent(controller,packet,model)).owner,'planner');
  const fresh=open();
  assert.equal((await diagnoseComponent(fresh,packet,model)).owner,'planner');
  assert.deepEqual(calls,['run','repo','lead']);
  assert.equal(fresh.status().budget.spent.tokens,84);
});

test('a later-stage budget stop resumes from the first completed investigator',async t=>{
  const {controller,open}=setup(t,18000);
  const roles=[];
  const model=async ({input})=>{
    const role=JSON.parse(input).role; roles.push(role);
    const result=answer(role);
    result.usage.input_tokens=3000;
    return result;
  };
  await assert.rejects(diagnoseComponent(controller,packet,model),/allowance/);
  const fresh=open();
  grantAllowance(fresh,{tokens:100000,days:1,expected:fresh.status().budget.id});
  assert.equal((await diagnoseComponent(fresh,packet,model)).owner,'planner');
  assert.deepEqual(roles,['run','repo','lead']);
});

test('missing records or source binding cause deferral before model use',async t=>{
  const {controller}=setup(t);
  const deny=()=>assert.fail('unexpected model call');
  assert.equal((await diagnoseComponent(controller,{...packet,run:[]},deny)).owner,'insufficient_evidence');
  const repository=await repositoryEvidence({},'example',{run_id:'example',files:{'jiuwenswarm/factory/plan_compile.py':'0'.repeat(64)}});
  assert.match(repository.gap,/Missing scheduler source boundary/);
  assert.equal((await diagnoseComponent(controller,{...packet,repository},deny)).owner,'insufficient_evidence');
  assert.equal(controller.status().budget.spent.tokens,0);
});

test('invalid or cross-role citations consume usage and cannot authorize a proposal',async t=>{
  const {controller}=setup(t);
  await assert.rejects(diagnoseComponent(controller,packet,async()=>answer('run',{citations:['compiler#L91']})),/Invalid run response/);
  assert.equal(controller.status().budget.spent.tokens,28);
  await assert.rejects(diagnoseComponent(controller,packet,()=>assert.fail()),/Invalid run response/);
  const next=await diagnoseComponent(controller,{...packet,run_id:'unrelated'},async ({input})=>answer(JSON.parse(input).role));
  assert.equal(next.owner,'planner');
});

test('repository investigator can request a cited line only from its approved source menu',async t=>{
  const {controller}=setup(t);
  const source={...packet.repository,files:[{id:'compiler.py',excerpts:[{id:'compiler#L98',quote:'verify digest'}]}]};
  const calls=[];
  const valid=async ({input})=>{
    const body=JSON.parse(input); calls.push(body.role);
    if(body.files) return {...answer('repo'),text:JSON.stringify({read:{file:'compiler.py',terms:'verify'}})};
    if(body.previous_read) {
      assert.ok(body.evidence.some(r=>r.id==='compiler#L98'));
      return answer('repo',{citations:['compiler#L98']});
    }
    return body.role==='lead' ? answer('lead',{citations:['handoff','compiler#L98']}) : answer('run');
  };
  assert.equal((await diagnoseComponent(controller,{...packet,repository:source},valid)).owner,'planner');
  assert.deepEqual(calls,['run','repo','repo','lead']);
  const outside=async ({input})=>JSON.parse(input).role==='run'?answer('run'):
    {...answer('repo'),text:JSON.stringify({read:{file:'../other.py',terms:'digest'}})};
  await assert.rejects(diagnoseComponent(controller,{...packet,run_id:'different',repository:source},outside),/Invalid repo response/);
});

test('uncertain invocation is never silently replayed',async t=>{
  const {controller,open}=setup(t);
  await assert.rejects(diagnoseComponent(controller,packet,async()=>{throw Error('lost receipt');}),/lost receipt/);
  await assert.rejects(diagnoseComponent(open(),packet,()=>assert.fail()),/outcome_unknown/);
});

test('an unresolved owner gets the bound return site once and reuses every receipt on restart',async t=>{
  const {controller,open}=setup(t);
  const site={id:'scheduler.py#L8',quote:'return dict(to_finalize=to_finalize[:2])'};
  const disputed={...packet,run:[...packet.run,{kind:'scheduler_component_boundary',id:'frontier'}],
    repository:{...packet.repository,files:[{id:'scheduler.py',excerpts:[site]}]}};
  let attempts=0;
  const model=async ({input})=>{
    attempts++;
    const body=JSON.parse(input);
    if (body.role!=='lead') return answer(body.role);
    if (!body.previous) return answer('lead',{owner:'insufficient_evidence'});
    assert.ok(body.evidence.some(row=>row.id===site.id));
    return answer('lead',{owner:'scheduler',citations:['frontier',site.id]});
  };
  assert.equal((await diagnoseComponent(controller,disputed,model)).owner,'scheduler');
  assert.equal(attempts,4);
  assert.equal((await diagnoseComponent(open(),disputed,()=>assert.fail())).owner,'scheduler');
});
