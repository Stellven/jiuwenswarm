import test from 'node:test';
import assert from 'node:assert/strict';
import {createServer} from 'node:http';
import {once} from 'node:events';
import {join} from 'node:path';
import {readFile,writeFile} from 'node:fs/promises';
import {main} from '../../rsi/cli/index.js';
import {approveIteration,runIteration,screeningFeedback} from './iteration-host.js';
import {checkProposal,invokeIterationModel} from './iteration-services.js';
import {fixture,mutable} from './test-support/iteration.mjs';

const patch = ['diff --git a/' + mutable + ' b/' + mutable,'--- a/' + mutable,'+++ b/' + mutable,
  '@@ -1,2 +1,2 @@',' #!/bin/sh','-printf body','+printf candidate',''].join('\n');
const proposal = {hypothesis:'reduce build overhead',prediction:'lower latency',disproved_if:'unchanged median',patch};

test('one approval funds two reviewed private iterations and a lost publication reply resumes the same engine',async t => {
  const {controller,config,approval,open} = await fixture(t);
  const scope = await approveIteration({controller,config,approval});
  const key = scope.session_id;
  let proposals = 0, reviews = 0, builds = 0, submissions = 0, issued = null, reported = false;
  const model = async ({role,context,skill}) => {
    assert.match(context.sources[mutable],/printf body/);
    if (role === 'proposer') {
      assert.equal(skill.name,'make-change');
      if (++proposals === 2) assert.equal(context.prior_attempts[0].feedback,'Missing a prediction for longer inputs');
      return proposal;
    }
    assert.equal(skill.name,'critic');
    assert.equal(context.proposal.patch,patch);
    return ++reviews === 1 ? {verdict:'reject',reason:'Missing a prediction for longer inputs'} : {verdict:'pass',reason:'Scoped change'};
  };
  const bridge = async (name,input) => {
    if (input.operation === 'preflight') return {status:'ready',state:'ready'};
    if (name === 'private_build') {
      if (input.operation === 'lookup') return {status:'not_found'};
      builds++;
      assert.equal(await readFile(input.patch,'utf8'),patch);
      assert.deepEqual(input.allowed_paths,[mutable]);
      return {status:'succeeded',base_revision:input.base_revision,result_revision:'c'.repeat(40),target_arch:'arm64',
        patch_sha256:input.patch_sha256,engine:{sha256:'e'.repeat(64)}};
    }
    assert.equal(input.expected_lab.name,'fixture-lab');
    assert.equal(input.identity.patch_sha256,input.build.patch_sha256);
    if (input.operation === 'submit') {
      submissions++;
      issued = input.idem_key;
      throw new Error('connection lost after Lab accepted request');
    }
    if (!issued) return {state:'not_found',request_id:null};
    assert.equal(input.idem_key,issued);
    if (!reported) return {state:'requested',request_id:'request-one',release_digest:'r',report:null};
    return {state:'reported',request_id:'request-one',report:{valid:true,verdict:'pass',outcome:'completed',
      checks:[{test_id:'test',check:'output',arm:'B',verdict:'pass'}],
      setup:{profile:'spark-gb10',runner:'fixture'},results:[
        {test_id:'test',arm:'B',request:null,metric:input.target.metric,unit:'tokens/s',samples:[10,11,12]}]}};
  };
  const run = c => runIteration({controller:c,config,sessionId:key,once:true,model,bridge});
  assert.equal((await run(controller)).status,'rejected');
  await assert.rejects(run(controller),/connection lost/);
  const resumed = open();
  assert.equal((await run(resumed)).status,'awaiting_lab');
  reported=true;
  const candidate = await run(resumed);
  assert.equal(candidate.status,'candidate');
  const record = resumed.store.resolve(candidate.report_ref);
  assert.equal(record.payload.content.request_id,'request-one');
  assert.equal(record.refs.length,1);
  assert.equal((await run(resumed)).status,'UNEVALUATED_CANDIDATE');
  assert.deepEqual([proposals,reviews,builds,submissions],[2,2,1,1]);
  assert.equal(resumed.status().sessions[key].standing,null);
  const feedback = resumed.status().sessions[key].attempts.at(-1).history.at(-1).result.feedback;
  assert.equal(feedback.metric,'decode_tokens_per_second');
  assert.deepEqual([feedback.parent_value,feedback.value],[10,11]);
});

test('the CLI reopens an approved session, reports its budget and stops it',async t => {
  const {controller,config,approval} = await fixture(t);
  const directory = controller.store.directory;
  controller.store.appendEvent('workspace_config',{...config,factoryId:controller.factoryId,skillRelease:'3'});
  const file = join(directory,'approval.json');
  await writeFile(file,JSON.stringify(approval));
  async function cli(command,...args) {
    let result;
    await main([command,'--workspace',directory,...args],{now:controller.now,write:value=>{result=value;}});
    return result;
  }
  const first = await cli('iterate','--approve',file);
  assert.equal((await cli('iterate','--approve',file)).session_id,first.session_id);
  const before = (await cli('status')).sessions[first.session_id];
  assert.deepEqual([before.status,before.spent.model_calls],['iterating',0]);
  assert.equal((await cli('iterate','--session',first.session_id,'--stop','Operator stopped screening')).status,'CANCELLED');
});

test('expired session recovers a finished build without dispatching it or repeating the compiler',async t => {
  const {controller,config,approval,open,setNow} = await fixture(t);
  const {session_id:sessionId} = await approveIteration({controller,config,approval});
  let builds=0, receipt;
  const model = async ({role}) => role === 'proposer' ? proposal : {verdict:'pass',reason:'Scoped change'};
  const bridge = async (name,input) => {
    if (input.operation === 'preflight') return {status:'ready',state:'ready'};
    if (name === 'candidate_delivery') {
      assert.equal(input.operation,'lookup');
      return {state:'not_found'};
    }
    if (input.operation === 'lookup') return receipt ?? {status:'not_found'};
    builds++;
    receipt = {status:'succeeded',base_revision:input.base_revision,result_revision:'d'.repeat(40),
      target_arch:'arm64',patch_sha256:input.patch_sha256,engine:{sha256:'e'.repeat(64)}};
    throw Object.assign(new Error('Lost compiler acknowledgement'),{uncertain:true});
  };
  const run = controller => runIteration({controller,config,sessionId,model,bridge,once:true});
  assert.equal((await run(controller)).status,'awaiting_build_reconciliation');
  setNow(approval.deadline);
  const resumed=open();
  assert.equal((await run(resumed)).status,'NO_IMPROVEMENT');
  assert.equal(builds,1);
  assert.ok(resumed.status().sessions[sessionId].attempts[0].history.some(change=>change.to==='built'));
});

test('an unavailable PC cap or Lab route leaves the approved attempt budget untouched',async t => {
  const {controller,config,approval} = await fixture(t);
  const {session_id:sessionId} = await approveIteration({controller,config,approval});
  for (const missing of ['private_build','candidate_delivery']) {
    const bridge = async (name,input) => {
      assert.equal(input.operation,'preflight');
      if (name === missing) return {status:'unavailable',state:'unavailable'};
      return {status:'ready',state:'ready'};
    };
    await assert.rejects(runIteration({controller,config,sessionId,bridge,once:true,
      model:()=>assert.fail('Unexpected model invocation')}),/unavailable/);
    assert.equal(controller.status().sessions[sessionId].attempts.length,0);
  }
});

test('invalid guards, incomplete reports and path changes cannot pass screening',() => {
  const producer = {arm:'A',test_id:'t',metric:'speed',request:null,mandatory_checks:[],
    guards:[{arm:'A',test_id:'t',request:null,metric:'speed',unit:'t/s',aggregation:'median',minimum:20}]};
  const repro = {producer,selector:{unit:'t/s',aggregation:'median'}};
  const report = {outcome:'completed',valid:true,verdict:'pass',checks:[],results:[
    {arm:'A',test_id:'t',metric:'speed',unit:'t/s',samples:[10]}]};
  assert.match(screeningFeedback(report,repro).reason,/Guard crossed/);
  assert.equal(screeningFeedback({...report,verdict:'incomplete'},repro).passed,false);
  assert.equal(screeningFeedback({...report,results:[...report.results,...report.results]},repro).passed,false);
  const metric = {quantity:'speed',unit:'t/s',direction:'higher',value:11};
  const unguarded = {...repro,producer:{...producer,guards:[]}};
  assert.equal(screeningFeedback(report,unguarded,metric).passed,false);
  assert.equal(screeningFeedback(report,unguarded,{...metric,direction:'lower'}).passed,true);
  assert.equal(screeningFeedback(report,{...unguarded,selector:{aggregation:'median'}},{...metric,direction:'lower'}).passed,true);
  assert.match(screeningFeedback(report,unguarded,{...metric,conditions:{report_setup:{runner:'another Spark'}}}).reason,/setup differs/);
  assert.throws(() => checkProposal({...proposal,patch:patch.replaceAll(mutable,'elsewhere')},[mutable]));
});

test('model bridge sends only the pinned model and bounded prompt and enforces the reserved token share',async t => {
  let calls=0;
  const server=createServer(async (req,res) => {
    let body='';for await (const chunk of req) body+=chunk;
    const data=JSON.parse(body);
    assert.equal(data.model,'fixture-actor');assert.equal(data.max_tokens,64);
    calls++;res.end(JSON.stringify({choices:[{finish_reason:'stop',message:{content:'{"verdict":"pass","reason":"ok"}'}}],usage:{total_tokens:20}}));
  });
  server.listen(0,'127.0.0.1');await once(server,'listening');t.after(()=>server.close());
  const input = {role:'critic',host:{critic:{url:'http://127.0.0.1:'+server.address().port,model:'fixture-actor',max_output_tokens:64}},
    skill:{text:'Critique one candidate'},context:{},attemptCost:{tokens:4000},deadline:new Date(Date.now()+10000).toISOString()};
  assert.equal((await invokeIterationModel(input)).verdict,'pass');
  await assert.rejects(invokeIterationModel({...input,attemptCost:{tokens:2}}),/reservation/);
  assert.equal(calls,1);
});
