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
import {retainEngineImprovement} from './engine-improvement.mjs';
import {InvestigationFeed} from './cockpit/investigations.mjs';

const proof=process.env.RSI_DEEPAGENT_PROOF_DIR;
async function seedArm(t) {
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
  c.store.transaction(()=>retainEngineImprovement(c,{source_id:'test-store',run_id:run,request_id:'labreq-'+digest(run).slice(0,24),
    receipt_sha256:digest('receipt'),report_sha256:digest('report'),release_digest:digest('release')},
    {profile:'spark-gb10',engine_id:digest('engine'),release_digest:digest('release'),checks:[],
      results:[{metric:'decode_tokens_per_second',unit:'tokens/s',value:10,workload:'p512',
        test_id:'timing',arm:'candidate',pointer:'/body/results/0'}]}));
  control(c,{action:'start',mode:'Autonomous',modeVersion:'initial',tokens:210000,days:1,expected:c.status().budget.id});
  const request=c.store.events({type:'engine_improvement_requested'})[0].payload;
  const enrolled={...route,run_id:run,direct:{cc,parent_release:digest('release')}};
  const lookup=async (runId,query)=>{
    assert.equal(runId,enrolled.run_id);
    const candidate={cc,release:enrolled.direct.parent_release,evidence_id:'fixture-catalog-entry',
      operations:['build'],operations_truncated:false};
    const matches=(!query.cc || query.cc===cc) && (!query.operation || candidate.operations.includes(query.operation));
    const body={route_pin:digest(enrolled),run_id:runId,task_id:enrolled.task_id,node_id:enrolled.node_id,
      finding_id:enrolled.finding_id,query,candidates:matches?[candidate]:[],total:matches?1:0,truncated:false};
    return {...body,inventory_sha256:digest(body)};
  };
  return {c,factory_id,request,proposalId,options:{refresh:async()=>({stores:1}),ccRoutes:[enrolled],ccLookup:lookup}};
}

test('single-engine fixture serves its exact prior attempt, corpus leads and scoped inventory',async t=>{
  const runtime=process.env.RSI_DIAGNOSIS_RUNTIME,model=process.env.RSI_DIAGNOSIS_MODEL;
  process.env.RSI_DIAGNOSIS_RUNTIME='deepagent';process.env.RSI_DIAGNOSIS_MODEL='fixture';
  t.after(()=>{
    if (runtime===undefined) delete process.env.RSI_DIAGNOSIS_RUNTIME; else process.env.RSI_DIAGNOSIS_RUNTIME=runtime;
    if (model===undefined) delete process.env.RSI_DIAGNOSIS_MODEL; else process.env.RSI_DIAGNOSIS_MODEL=model;
  });
  const {c,request,options,proposalId}=await seedArm(t);
  const receipt={input_tokens:150,output_tokens:10,cached_input_tokens:0};
  options.diagnosisAuthenticate=async()=>{};
  options.factoryQA=async({readInventory})=>{
    const inventory=await readInventory({cc:'spark-llama-cross-build'});
    assert.equal(inventory.total,1);
    return {text:'Verified catalog entry',evidence:[inventory],providerCalls:[receipt],usage:receipt};
  };
  options.diagnosisModel=async(action,read)=>{
    const prompt=JSON.parse(action.input);
    assert.equal(prompt.case_id,request.case_id);
    const measured=prompt.case_summary.proven.find(entry=>entry.receipt.lab_report_sha256===request.report_sha256 && entry.reported_metrics);
    assert.deepEqual(measured.reported_metrics,[{metric:'decode_tokens_per_second',value:10,unit:'tokens/s'}]);
    assert.ok(action.tokenEstimate>Buffer.byteLength(action.input)+2048);
    const memory=(await read('search_rsi_memory','decode')).data;
    assert.ok(memory.memory.length);
    const attempt=memory.history.find(entry=>entry.proposal_id===proposalId);
    assert.ok(attempt);
    assert.equal((await read('read_case_evidence',attempt.evidence_ref.sha256)).data.factory_id,c.factoryId);
    assert.ok((await read('search_corpus','decode throughput benchmark')).data.status);
    if (action.factoryQA) {
      const handoff=await read('ask_factory_qa','Which build capsule is present?');
      assert.equal(handoff.status,'qa_handoff');
      return {text:handoff.question,usage:receipt,providerCalls:[receipt]};
    }
    assert.ok(prompt.case_thread.some(turn=>turn.role==='Factory QA' && turn.text==='Verified catalog entry'));
    return {text:JSON.stringify({observation_pointer:'/body/results/0',change:'Qualify the build against the correct parent release.',evaluation:'Measure decode throughput with the sealed workload.',
      strategy:{action:'cc_repair',rationale:'The prior attempt used the wrong parent.',validation:'Compare verified releases under the sealed workload.'}}),
      usage:receipt,providerCalls:[receipt]};
  };
  assert.equal((await tick(c,'3',options)).state,'Waiting for QA.');
  assert.equal((await tick(c,'3',options)).state,'QA receipt recorded. Diagnosis queued.');
  assert.equal((await tick(c,'3',options)).state,'Diagnosis recorded.');
});

test('DeepAgent and Codex propose engine improvements from identical case stores',{skip:!proof,timeout:360000},async t=>{
  assert.equal(process.env.RSI_DIAGNOSIS_RUNTIME,'deepagent');
  const {c,factory_id,request,proposalId,options:services}=await seedArm(t);
  const results=[];
  for (const arm of ['prompt-only','retrieval','previous-runner']) {
    const dir=join(dirname(c.store.directory),arm),stateDir=join(dir,'controller');
    mkdirSync(stateDir,{recursive:true});await backup(c.store.db,join(stateDir,'journal.sqlite'));cpSync(c.store.artifacts,join(stateDir,'artifacts'),{recursive:true});
    const store=new Store(stateDir),reader=new InvestigationFeed(dir);
    const toolAttempts=[];
    let grant,finalAnswer;
    try {
      process.env.RSI_DIAGNOSIS_RUNTIME=arm==='previous-runner'?'codex':'deepagent';
      const controller=new Controller({store,factoryId:factory_id,profile:c.profile,now:c.now});
      const started=Date.now();
      const options={...services};
      if(arm!=='previous-runner') options.diagnosisModel=async(action,read)=>{
        grant={token_limit:action.tokenEstimate,context_limit:action.maxContext,timeout_ms:action.timeout};
        if (arm==='prompt-only') writeFileSync(join(proof,'initial-task.json'),action.input);
        const observedRead=async(name,argument)=>{
          const attempt={name};
          toolAttempts.push(attempt);
          try {
            const result=await read(name,argument);
            attempt.ref=result.evidence_ref;
            attempt.status=result.data?.status??'returned';
            return result;
          } catch(error) {
            attempt.error=error.message;
            throw error;
          }
        };
        const result=await runDeepAgent({...action,captureFinalAnswer:true},observedRead,{tools:arm==='retrieval'});
        finalAnswer=result.finalAnswer;
        return result;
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
        proposal_id:proposalId,transcript,lookup,usage,finalAnswer,metered_tokens:invocation?.completion?.usage,answer:body,
        score:{cited_prior:summary.includes(proposalId),explained_failure:/parent/i.test(summary)&&/benchmark|measur|qualif/i.test(summary),
          cited_corpus:[...(preload?.findings??[]),...lookup.flatMap(r=>r.data.findings??[])].some(f=>summary.includes(f.id)),
          observation_pointer:body?.improvement?.observation?.pointer,changes:store.events({type:'orchestration_fix'}).length+store.events({type:'rsi_cc_submitted'}).length}};
      writeFileSync(join(proof,arm+'.json'),JSON.stringify(row,null,2));
      assert.equal(result.state,'Diagnosis recorded.');assert.equal(row.score.changes,0);
      assert.equal(row.transcript.status,'Improvement proposed');
      assert.equal(row.score.observation_pointer,'/body/results/0');
      const count=store.events({type:'orchestration_dispatch'}).length;
      await tick(controller,'3',options);assert.equal(store.events({type:'orchestration_dispatch'}).length,count);
      assert.ok(invocation.completion.usage.input_tokens>0);
      if (arm!=='previous-runner') assert.ok(usage.calls.length>0);
      results.push(row);
    } catch(error) {
      // Keep the original exception when a secondary artifact or the transcript cannot be read.
      try {
        const causes=[];
        for(let e=error;e && causes.length<5;e=e.cause) causes.push({name:e.name,message:e.message});
        const receipts=store.events({type:'diagnosis_provider_receipt'}).map(e=>e.payload);
        const lookups=store.events({type:'orchestration_diagnosis_lookup'}).map(e=>({
          name:e.payload.message,ref:e.payload.ref,case_id:e.payload.case_id
        }));
        const dispatch=store.events({type:'orchestration_dispatch'}).at(-1)?.payload;
        writeFileSync(join(proof,arm+'-failure.json'),JSON.stringify({arm,case_id:request.case_id,
          causes,receipts,lookups,toolAttempts,grant,dispatch,finalAnswer,confirmed_provider_calls:error.confirmedProviderCalls??[]},null,2));
      } catch (artifactError) {
        t.diagnostic('Could not save '+arm+' failure evidence: '+artifactError.message);
      }
      throw error;
    } finally {process.env.RSI_DIAGNOSIS_RUNTIME='deepagent';reader.close();store.close();}
  }
  assert.equal(results[0].prompt_digest,results[1].prompt_digest);
  assert.equal(results[0].lookup.length,0);
  assert.ok(results[1].lookup.some(x=>x.name==='search_rsi_memory' && x.data.memory?.length && x.data.history?.some(h=>h.proposal_id===proposalId)));
  assert.ok(results[1].lookup.some(x=>x.name==='search_corpus' && x.data.findings?.length));
});
