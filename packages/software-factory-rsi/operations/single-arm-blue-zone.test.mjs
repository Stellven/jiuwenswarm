import test from 'node:test';
import assert from 'node:assert/strict';
import {spawn} from 'node:child_process';
import {once} from 'node:events';
import {createInterface} from 'node:readline';
import {mkdirSync,writeFileSync,readFileSync} from 'node:fs';
import {join,dirname} from 'node:path';
import {fileURLToPath} from 'node:url';
import {setTimeout as delay} from 'node:timers/promises';
import {fixture} from '../integrations/m2/test-support/iteration.mjs';
import {writeRun} from '../integrations/m2/test-support/ttft-fixture.mjs';
import {observeFactory} from '../integrations/m2/observer.js';
import {digest} from '../rsi/records/index.js';
import {control,tick} from './orchestrator.mjs';
import {createCockpitServer} from './cockpit/server.mjs';

const proof=process.env.RSI_SINGLE_ARM_PROOF_DIR;
const root=fileURLToPath(new URL('../../../',import.meta.url));
const metric={quantity:'decode_tokens_per_second',unit:'tokens/s',aggregation:'median',direction:'higher'};
const save=(name,obj)=>writeFileSync(join(proof,name+'.json'),JSON.stringify(obj,null,2));
const json=(file,obj)=>writeFileSync(file,JSON.stringify(obj));

test('single-arm report asks the Lab and resumes the same chat in a new orchestrator process',{skip:!proof,timeout:300000},async t=>{
  let daemon,mail,cockpit;
  const stop=async child=>{if(child && child.exitCode===null && child.signalCode===null) {const exit=once(child,'exit');child.kill();await exit;}};
  t.after(async()=>{await stop(daemon);await stop(mail);if(cockpit)await new Promise(resolve=>cockpit.close(resolve));});
  const f=await fixture(t,{storeName:'controller'});
  const c=f.controller,ops=dirname(c.store.directory);
  f.setNow(new Date().toISOString());
  c.store.appendEvent('workspace_config',{factoryId:c.factoryId,profile:c.profile,skillRelease:'3'});
  control(c,{action:'start',mode:'Autonomous',modeVersion:'initial',tokens:240000,days:1,expected:c.status().budget.id});
  await tick(c,'3',{refresh:async()=>({stores:1})});
  const epoch=c.store.events({type:'orchestration_start'}).at(-1).id;
  const home=join(ops,'single-arm-factory'),observer=join(ops,'single-arm-observer'),mailbox=join(ops,'mail');
  mkdirSync(home);mkdirSync(mailbox);mkdirSync(join(ops,'view'),{recursive:true});
  const python=process.env.RSI_REPORT_PYTHON??'python3';
  const observe=()=>observeFactory({factoryHome:home,workspace:observer,python,once:true});
  const candidateTimes={started_at:'2026-12-09T12:00:00Z',ended_at:'2026-12-09T12:01:00Z'};
  const referenceTimes={started_at:'2026-12-09T12:05:00Z',ended_at:'2026-12-09T12:06:00Z'};
  function measurement(baseline) {
    const arm=baseline?'A':'C3',task=baseline?'reference-task':'candidate-task';
    const dir=baseline?join(home,'sched-baseline'):home;
    const times=baseline?referenceTimes:candidateTimes;
    return writeRun(dir,dir,task,{baseline,metric,envelope:{id:'lab-000002',seq:2,at:times.ended_at},
      editPackage(pkg) {
        const {lab_task,contract}=pkg;
        lab_task.arms={[arm]:lab_task.arms[arm]};lab_task.tests=lab_task.tests.slice(0,2);
        contract.document={target:{profile:'spark-gb10'},subject:{engine:{name:'llama.cpp'},model:{name:'fixture',files:[{sha256:digest('fixture weights')}]}},
          workload:{tool:'llama-bench',argv:[],requests:[{id:'p512',params:{tokens:512}}]},
          arms:[{id:arm,role:baseline?'baseline':'candidate'}],measurement:{primary:metric.quantity,
            metrics:{[metric.quantity]:{unit:metric.unit,better:'higher',how:'server decode after first token',target:20}},protocol:{repeats:3}}};
        contract.sha256=digest(contract.document);
      },editReport(body){
        Object.assign(body.setup,times);
        body.checks=body.checks.slice(0,1);
      }
    });
  }
  const initial=measurement(false);
  await observe();
  const dir=join(mailbox,'requests',initial.request_id,'messages');mkdirSync(dir,{recursive:true});
  const raw=readFileSync(join(home,'artifacts',initial.report_sha256.slice(0,2),initial.report_sha256),'utf8');
  const report=JSON.parse(raw);
  json(join(dir,'../package.json'),{package_id:report.body.package_id,lab_task:{lab_task_id:report.body.lab_task_id}});
  for (const [sender,type] of [['factory','request'],['lab','accepted']]) {
    const id=sender+'-000001';
    json(join(dir,id+'.json'),{schema:'factory.lab-message/1',request_id:initial.request_id,id,seq:1,sender,type,at:report.at,body:{},files:[]});
  }
  writeFileSync(join(dir,report.id+'.json'),raw);
  for (const role of ['factory','lab','rsi']) writeFileSync(join(mailbox,role+'.token'),role+'-test',{mode:0o600});
  mail=spawn(python,['-B','-u','-m','jiuwenswarm.factory.lab_http','--mailbox',mailbox,'--port','0',
    ...['factory','lab','rsi'].flatMap(role=>['--'+role+'-token-file',join(mailbox,role+'.token')])],
    {env:{...process.env,PYTHONPATH:root},stdio:['ignore','pipe','inherit']});
  const [line]=await once(createInterface({input:mail.stdout}),'line');
  const url=JSON.parse(line).url,token=digest('disposable cockpit');
  cockpit=createCockpitServer({stateDir:ops,operatorToken:token});cockpit.listen(0,'127.0.0.1');await once(cockpit,'listening');
  const view=async suffix=>(await fetch('http://127.0.0.1:'+cockpit.address().port+'/operator/investigations'+suffix,{headers:{'X-RSI-Operator':token}})).json();
  const source={root:home,origin_root:home,mount:home,observerWorkspace:observer,journal:join(observer,'observer.sqlite'),python};
  function topology() {
    const at=new Date().toISOString(),binding={root:home,origin_root:home};
    json(join(ops,'view/status.json'),{at,topology_epoch:epoch,studios:[{...binding,active:true,runs:[initial.run_id]}],
      observers:[{...binding,running:true,read_only:true,runs:[{id:initial.run_id}]}]});
    json(join(ops,'view/report-sources.json'),{epoch,discovered:at,sources:[source]});
  }
  function start() {
    topology();
    return spawn(process.execPath,[fileURLToPath(new URL('./orchestrator.mjs',import.meta.url)),'daemon'],{
      env:{...process.env,RSI_OPERATIONS_DIR:ops,RSI_LAB_MANAGER_URL:url,RSI_LAB_TOKEN_FILE:join(mailbox,'rsi.token'),RSI_CC_ROUTES:''},
      stdio:['ignore','inherit','inherit']});
  }
  const count=type=>c.store.events({type}).length;
  async function until(fn) {
    for(let i=0;i<135;i++) {
      topology();
      if(daemon.exitCode!==null) throw Error('Daemon exited: '+daemon.exitCode);
      const result=await fn();if(result)return result;
      await delay(1000);
    }
    throw Error('Timed out: '+readFileSync(join(ops,'orchestrator/status.json'),'utf8').slice(-6000));
  }
  daemon=start();
  const waiting=await until(async()=>{const list=await view('');const item=list.find(x=>x.status==='Waiting for Lab');return item && view('/'+item.id);});
  save('01-waiting',waiting);
  assert.equal(count('signal_diagnosis_requested'),1);assert.equal(count('orchestration_dispatch'),1);
  const post=JSON.parse(readFileSync(join(dir,'rsi-000001.json'),'utf8'));
  assert.equal(post.body.diagnosis_key,waiting.id);assert.match(post.body.advisory,/baseline/i);
  save('lab-mailbox-receipt',post);
  const oldPid=daemon.pid;await stop(daemon);const restartAt=new Date().toISOString();daemon=start();
  await until(()=>{try{return JSON.parse(readFileSync(join(ops,'orchestrator/status.json'))).at>restartAt;}catch{return false;}});
  const after=await view('/'+waiting.id);assert.deepEqual(after,waiting);save('02-restarted',after);
  assert.equal(count('orchestration_dispatch'),1);
  const reference=measurement(true);
  assert.equal((await observe()).processed_reports,2,'Observer must see both disposable Factory receipts');
  const finished=await until(async()=>{const item=await view('/'+waiting.id);return item.status==='Diagnosis recorded' && count('signal_completed') && item;});
  save('03-resumed',finished);
  assert.equal(finished.id,waiting.id);assert.equal((await view('')).length,1);
  assert.equal(count('orchestration_dispatch'),2);assert.equal(count('signal_baseline_posted'),1);
  const response=c.store.events({type:'signal_diagnosis_requested'}).at(-1).payload;
  const evidence=c.store.resolve(response.source_ref).payload.content;
  for (const field of ['started_at','ended_at']) {
    assert.equal(evidence.original.setup[field],candidateTimes[field]);
    assert.equal(evidence.baseline.setup[field],referenceTimes[field]);
  }
  assert.equal(evidence.original.value,10);assert.equal(evidence.original.goal,20);assert.equal(evidence.baseline.value,20);
  assert.equal(evidence.baseline.report_sha256,reference.report_sha256);assert.ok(evidence.previous_finding);
  for(const type of ['orchestration_fix','rsi_cc_diagnosis_ready','rsi_cc_submitted','iteration_session_opened'])assert.equal(count(type),0);
  assert.equal(Object.keys(c.refresh().modelInvocations).length,2);
  save('verification',{case_id:waiting.id,first_pid:oldPid,restarted_pid:daemon.pid,original:initial,reference,
    candidate_setup:evidence.original.setup,reference_setup:evidence.baseline.setup,
    model_calls:Object.values(c.status().modelInvocations).map(m=>({key:m.key,usage:m.completion.usage})),patches:0});
});
