import test from 'node:test';
import assert from 'node:assert/strict';
import {backup} from 'node:sqlite';
import {cpSync,mkdirSync,writeFileSync} from 'node:fs';
import {dirname,join} from 'node:path';
import {Store} from '../rsi/store/index.js';
import {Controller} from '../rsi/core/index.js';
import {createRecord,digest} from '../rsi/records/index.js';
import {fixture} from '../integrations/m2/test-support/iteration.mjs';
import {runDeepAgent} from '../integrations/diagnosis/deepagent.mjs';
import {control,tick} from './orchestrator.mjs';
import {openRepair,attachSubmission,pollRepair} from './repair-cases.mjs';
import {retainSingleArm} from './single-arm.mjs';
import {InvestigationFeed} from './cockpit/investigations.mjs';

const proof=process.env.RSI_DEEPAGENT_PROOF_DIR;
test('paired DeepAgent diagnosis of a missing baseline from identical case stores',{skip:!proof,timeout:360000},async t=>{
  assert.equal(process.env.RSI_DIAGNOSIS_RUNTIME,'deepagent');
  const {controller:c}=await fixture(t,{storeName:'controller'});
  const factory_id=c.factoryId, cc='spark-llama-cross-build';
  c.store.appendEvent('workspace_config',{factoryId:factory_id});
  const route={run_id:'earlier-run',task_id:'fixture-task',node_id:'build',finding_id:'finding'};
  const artifact=(type,content)=>c.store.put(createRecord({factory_id,kind:'artifact',payload:{artifact_type:type,content}}));
  const why='Increasing batch size might recover the missing decode throughput.';
  const finding=artifact('rsi_diagnosis_advisory',{summary:why,cc_request:{cc,why}});
  const proposal=artifact('rsi_cc_proposal',{proposal:{cc,parent_release:digest('parent'),patch_sha256:digest('batch change')}});
  openRepair(c,route,finding);
  const proposalId='batch-'+proposal.sha256.slice(0,12);
  const state=attachSubmission(c,route,finding,{ref:proposal,proposal_id:proposalId});
  await pollRepair(c,state,route,async()=>({route_pin:digest(route),proposal_id:proposalId,rows:[
    {kind:'admitted',ref:'fixture-admission'},{kind:'failed',ref:'fixture-qualification',reason:'Parent release mismatch; the patch was never benchmarked.'}]}));
  const opp=Object.values(c.status().opportunityOpenings)[0].ref;
  c.recordMemoryDiagnosis(opp,{attribution:'implementation',mechanism:'An earlier run mixed prefill and generation timing. Verify decode separately.'});
  const run='single-arm-run';
  c.store.transaction(()=>retainSingleArm(c,{source_id:'test-store',run_id:run,request_id:'labreq-'+digest(run).slice(0,24),
    receipt_sha256:digest('receipt'),report_sha256:digest('report'),release_digest:digest('release')},
    {role:'observed',metric:'decode_tokens_per_second',unit:'tokens/s',goal:20,value:10,workload:'p512',
      profile:'spark-gb10',test_id:'timing',arm:'candidate',pointer:'/body/results/0',scope:digest('fixed protocol')}));
  control(c,{action:'start',mode:'Autonomous',modeVersion:'initial',tokens:210000,days:1,expected:c.status().budget.id});
  const request=c.store.events({type:'signal_diagnosis_requested'})[0].payload;
  const results=[];
  for (const arm of ['prompt-only','retrieval','previous-runner']) {
    const dir=join(dirname(c.store.directory),arm),stateDir=join(dir,'controller');
    mkdirSync(stateDir,{recursive:true});await backup(c.store.db,join(stateDir,'journal.sqlite'));cpSync(c.store.artifacts,join(stateDir,'artifacts'),{recursive:true});
    const store=new Store(stateDir),reader=new InvestigationFeed(dir);
    try {
      process.env.RSI_DIAGNOSIS_RUNTIME=arm==='previous-runner'?'codex':'deepagent';
      const controller=new Controller({store,factoryId:factory_id,profile:c.profile,now:c.now});
      const started=Date.now();
      const options={refresh:async()=>({stores:1}),ccRoutes:[{...route,run_id:run,direct:{cc,parent_release:digest('release')}}]};
      if(arm==='prompt-only') options.diagnosisModel=(action,read)=>{
        writeFileSync(join(proof,'initial-task.json'),action.input);
        return runDeepAgent(action,read,{tools:false});
      };
      const result=await tick(controller,'3',options);
      const transcript=reader.read(request.case_id);
      const lookup=store.events({type:'orchestration_diagnosis_lookup'}).map(e=>store.resolve(e.payload.ref).payload.content);
      const dispatch=store.events({type:'orchestration_dispatch'}).at(-1)?.payload;
      const preload=dispatch?.corpus_ref?store.resolve(dispatch.corpus_ref).payload.content:null;
      const usage=store.events({type:'diagnosis_provider_usage'}).at(-1)?.payload;
      const invocation=controller.status().modelInvocations['diagnosis/'+request.key];
      const body=invocation?.completion?.resultRef?store.resolve(invocation.completion.resultRef).payload.content:null;
      const summary=body?.summary??'';
      const row={arm,case_id:request.case_id,state:result.state,model:invocation?.model,seconds:(Date.now()-started)/1000,
        prompt_digest:dispatch?.input_sha256,preloaded_corpus:preload?.findings.map(f=>f.id),
        proposal_id:proposalId,transcript,lookup,usage,metered_tokens:invocation?.completion?.usage,answer:body,
        score:{cited_prior:summary.includes(proposalId),explained_failure:/parent/i.test(summary)&&/benchmark|measur|qualif/i.test(summary),
          cited_corpus:[...(preload?.findings??[]),...lookup.flatMap(r=>r.data.findings??[])].some(f=>summary.includes(f.id)),
          requested_baseline:/baseline|reference.arm/i.test(summary),changes:store.events({type:'orchestration_fix'}).length+store.events({type:'rsi_cc_submitted'}).length}};
      writeFileSync(join(proof,arm+'.json'),JSON.stringify(row,null,2));
      assert.equal(result.state,'Diagnosis recorded.');assert.equal(row.score.changes,0);
      assert.equal(row.transcript.status,'Awaiting Lab delivery');
      const count=store.events({type:'orchestration_dispatch'}).length;
      await tick(controller,'3',options);assert.equal(store.events({type:'orchestration_dispatch'}).length,count);
      assert.ok(invocation.completion.usage.input_tokens>0);
      if (arm!=='previous-runner') assert.ok(usage.calls.length>0);
      results.push(row);
    } finally {process.env.RSI_DIAGNOSIS_RUNTIME='deepagent';reader.close();store.close();}
  }
  assert.equal(results[0].prompt_digest,results[1].prompt_digest);
  assert.equal(results[0].lookup.length,0);
  assert.ok(results[1].lookup.some(x=>x.name==='search_rsi_memory' && x.data.memory?.length && x.data.history?.some(h=>h.proposal_id===proposalId)));
  assert.ok(results[1].lookup.some(x=>x.name==='search_corpus' && x.data.findings?.length));
});
