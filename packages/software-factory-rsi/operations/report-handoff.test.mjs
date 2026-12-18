import assert from 'node:assert/strict';
import {mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync} from 'node:fs';
import {tmpdir} from 'node:os';
import path from 'node:path';
import test from 'node:test';
import {Controller} from '../rsi/core/index.js';
import {Store} from '../rsi/store/index.js';
import {ReportHandoff} from './report-handoff.mjs';
import {digest} from '../rsi/records/index.js';

const epoch = 'test-start';
const profile = JSON.parse(readFileSync(new URL('../rsi/profiles/runtime-profile.json',import.meta.url)));

function workspace(t) {
  const directory = mkdtempSync(path.join(tmpdir(),'rsi-report-handoff-'));
  const observerWorkspace = path.join(directory,'observer');
  const source = {root:path.join(directory,'scheduler'),origin_root:'/studio/scheduler',observerWorkspace,
    mount:'/read-only-runs',journal:path.join(observerWorkspace,'observer.sqlite')};
  const view = path.join(directory,'view');
  mkdirSync(view);
  let now = Date.now();
  const fixture = {
    attest(readOnly = true) {
      const at = new Date(now).toISOString();
      const binding = {root:source.root,origin_root:source.origin_root};
      writeFileSync(path.join(view,'status.json'),JSON.stringify({at,topology_epoch:epoch,
        studios:[{...binding,active:true}],observers:[{...binding,read_only:readOnly}]}));
      writeFileSync(path.join(view,'report-sources.json'),JSON.stringify({discovered:at,epoch,sources:[source]}));
    },
    restart() {
      fixture.handoff?.close();
      fixture.controller?.store.close();
      fixture.handoff = new ReportHandoff(directory);
      fixture.controller = new Controller({store:new Store(path.join(directory,'controller')),
        profile,factoryId:'test-factory',now:()=>now});
    },
    advance(ms) { now+=ms; },
    poll(overrides) { return fixture.handoff.poll(fixture.controller,{profile},epoch,overrides); },
    events(type) { return fixture.controller.store.events({type}); },
  };
  fixture.attest();
  fixture.restart();
  t.after(()=>{
    fixture.handoff.close();
    fixture.controller.store.close();
    rmSync(directory,{recursive:true,force:true});
  });
  return fixture;
}

function receipt(seq) {
  const tag = String(seq);
  return {seq,status:'verified',ref:{id:'m2-report/'+tag,sha256:tag.repeat(64)},packet:{
    run_id:'demo-run',request_id:'demo-request-'+tag,task_id:'task',package_id:'package',
    release_digest:'a'.repeat(64),artifact:{sha256:'b'.repeat(64)}}};
}

const page = (cursor, receipts, requests = []) => ({cursor,receipts,requests,anchor:'m2-report/'+cursor,
  generation:'generation',more:false});

test('receipt and decision survive a failed page commit and catch up with the next report after restart', async t=>{
  const f = workspace(t);
  const first = receipt(1), second = receipt(2);
  const pending = {run_id:first.packet.run_id,request_id:first.packet.request_id,status:'waiting_report'};
  const decisions = [];
  let response = page(0,[],[pending]);
  const checkpoints = [];
  const dependencies = {read:async request=>{ checkpoints.push(request.after); return response; },
    signature:async()=> 'approved-review',decide:async({report})=>{
      decisions.push(report.seq);
      return {status:'assessed',assessment_refs:[{id:'assessment-'+report.seq}]};
    }};
  await f.poll(dependencies);
  assert.deepEqual(f.handoff.status().counts,{waiting_report:1});

  // A failure later in the page rolls back its cursor after the controller journal commits.
  response = page(2,[first,{seq:0}]);
  f.restart();
  await f.poll(dependencies);
  assert.match(f.handoff.status().error,/sequence/);
  assert.equal(f.events('factory_report_received').length,1);
  assert.equal(f.events('factory_report_decision').length,1);

  response = page(2,[first,second],[pending]);
  f.restart();
  await f.poll(dependencies);
  assert.equal(f.handoff.status().error,null);
  assert.deepEqual(f.handoff.status().counts,{assessed:2});
  assert.deepEqual(decisions,[1,2]);
  f.restart();
  response = page(2,[],[pending]);
  await f.poll(dependencies);
  assert.deepEqual(checkpoints,[0,0,0,2]);
  assert.deepEqual(f.handoff.status().counts,{assessed:2});
  assert.equal(f.events('factory_report_received').length,2);
  assert.equal(f.events('factory_report_decision').length,2);
});

test('a missing receipt and an unfinished run recover while new reports keep flowing', async t=>{
  const f = workspace(t);
  const first = receipt(1), second = receipt(2);
  let response = page(2,[{...first,status:'pending'},second]);
  let finished = false;
  let pending;
  const deps = {read:async request=>{ pending=request.pending; return response; },
    signature:async()=> 'same-input',decide:async({report})=>({
      status:report.seq===2 && !finished ? 'waiting_report' : 'observed'})};
  await f.poll(deps);
  assert.deepEqual(f.handoff.status().counts,{needs_evidence:1,waiting_report:1});
  finished = true;
  f.advance(61_000);
  f.attest();
  response = page(2,[first,second]);
  await f.poll(deps);
  assert.deepEqual(pending,[1,2]);
  assert.deepEqual(f.handoff.status().counts,{observed:2});
  assert.equal(f.events('factory_report_received').length,2);
  assert.equal(f.events('factory_report_decision').length,3);
});

test('a stale warmup or writable observer cannot authorize report reads', async t=>{
  const f = workspace(t);
  let reads = 0;
  const deps = {read:async()=>{ reads++; return page(0,[]); }};
  f.advance(90_000);
  await f.poll(deps);
  assert.match(f.handoff.status().error,/fresh/);
  f.attest(false);
  await f.poll(deps);
  assert.match(f.handoff.status().error,/read-only/);
  assert.equal(reads,0);
  f.attest();
  await f.poll(deps);
  assert.equal(reads,1);
  assert.equal(f.handoff.status().error,null);
});

test('one verified engine receipt opens a durable case before any model allowance', async t=>{
  const f=workspace(t);
  const observed=receipt(1);
  const engine_id=digest('delivered engine');
  const deps={read:async()=>page(1,[observed]),signature:async()=> 'engine/fixture',decide:async()=>({
    status:'observed',verified_report:true,engine_evidence:{engine_id,contract_sha256:digest('contract'),
      profile:'spark',release_digest:digest('release'),results:[{metric:'decode',value:42,unit:'tokens/s',pointer:'/body/results/0'}],
      checks:[]},
  })};
  await f.poll(deps);
  const [before]=f.handoff.status().items;
  assert.equal(before.engine_id,engine_id);
  assert.equal(before.improvement_status,'queued');
  assert.equal(f.events('engine_improvement_requested').length,1);
  f.restart();
  assert.deepEqual(f.handoff.status().items,[before]);
  f.advance(30_001);
  f.attest();
  await f.poll(deps);
  assert.equal(f.events('engine_improvement_requested').length,1);
  assert.equal(f.handoff.status().items[0].case_id,before.case_id);
  assert.equal(f.handoff.status().items[0].updated_at,before.updated_at);
  assert.equal(f.events('orchestration_dispatch').length,0);
});
