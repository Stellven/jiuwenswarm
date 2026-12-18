import test from 'node:test';
import assert from 'node:assert/strict';
import {createHash} from 'node:crypto';
import {createRecord,digest} from '../rsi/records/index.js';
import {fixture} from '../integrations/m2/test-support/iteration.mjs';
import {control,diagnosisHostFailure,tick} from './orchestrator.mjs';
import {retainEngineImprovement} from './engine-improvement.mjs';
import {providerJournal,reconcileProviderReceipts,settleUnusableProviderTurn} from './provider-journal.mjs';
import {recoverSettledInvestigation} from './qualification-wave.mjs';
import {pendingCaseQA} from './case-thread.mjs';
import {InvestigationFeed} from './cockpit/investigations.mjs';
import {dirname} from 'node:path';

test('near-ceiling engine diagnosis resumes both QA owners and corrects one rejected strategy with settled usage',async t=>{
  const previousRuntime=process.env.RSI_DIAGNOSIS_RUNTIME, previousModel=process.env.RSI_DIAGNOSIS_MODEL;
  process.env.RSI_DIAGNOSIS_RUNTIME='deepagent';
  process.env.RSI_DIAGNOSIS_MODEL='fixture';
  t.after(()=>{
    if(previousRuntime===undefined) delete process.env.RSI_DIAGNOSIS_RUNTIME; else process.env.RSI_DIAGNOSIS_RUNTIME=previousRuntime;
    if(previousModel===undefined) delete process.env.RSI_DIAGNOSIS_MODEL; else process.env.RSI_DIAGNOSIS_MODEL=previousModel;
  });
  const f=await fixture(t,{storeName:'controller'});
  let c=f.controller;
  c.store.appendEvent('workspace_config',{factoryId:c.factoryId});
  const route={run_id:'slow',task_id:'fixture-task',node_id:'build',finding_id:'target',
    direct:{cc:'engine.test',parent_release:digest('parent')}};
  const hash=value=>createHash('sha256').update(value).digest('hex');
  const request_id='labreq-'+digest('report').slice(0,24);
  const summary=JSON.stringify({timing:'client_stream',workloads:{p512:{tok_s:10}},
    first_seen:{tok_s:9,by_workload:{p512:9}},cpu_profile:{status:'unavailable'},
    env:{secret:'omitted from QA context'}});
  const report=JSON.stringify({type:'report',sender:'lab',request_id,
    files:[{name:'engine-experiment-measurement.json',sha256:hash(summary),size:Buffer.byteLength(summary)}],
    body:{request_id,results:[{metric:'decode_tokens_per_second',unit:'tokens/s',samples:[9,10,11],statistic:'median'}]}});
  const linked=c.store.put(createRecord({kind:'artifact',factory_id:c.factoryId,
    payload:{artifact_type:'rsi_engine_experiment_receipt',content:{report_sha256:hash(report),
      build_receipt_sha256:digest('build'),measurements:'x'.repeat(42000),setup:{selected_source:'digest-verified source excerpt'}}}}));
  const enrollment=digest('study enrollment');
  const qaAnswer='Catalog contains engine.test. '+ 'Measured inventory evidence. '.repeat(120);
  c.store.transaction(()=>retainEngineImprovement(c,{source_id:'test',run_id:route.run_id,
    request_id,report_sha256:hash(report),receipt_sha256:digest('receipt')},
    {profile:'spark-gb10',engine_id:digest('engine'),release_digest:digest('release'),checks:[],evidence_refs:[linked],
      experiment:{current_recipe:{batch:16},prior_report_sha256:digest('prior Lab report'),wave_history:['y'.repeat(82400)]},
      qualification:{enrollment,eligible_actions:['profile'],fixed_control:{count:2}},
      results:[{metric:'decode_tokens_per_second',unit:'tokens/s',value:10,workload:'p512',
        test_id:'timing',arm:'candidate',pointer:'/body/results/0'}]}));
  control(c,{action:'start',mode:'Autonomous',modeVersion:'initial',tokens:1000000,days:1,expected:c.status().budget.id});
  const [event]=c.store.events({type:'engine_improvement_requested'});
  const request=event.payload;
  const qualificationRoute={case_id:request.case_id};
  c.store.appendEvent('engine_qualification_started',{factory_id:c.factoryId,case_id:request.case_id,
    enrollment,source_ref:request.source_ref},{id:'matrix-qualification-start/'+enrollment});
  const invalidReply=JSON.stringify({observation_pointer:'/body/results/0',change:'Keep the original observation.',
    evaluation:'Measure decode and parity.',strategy:{action:'unsupported',validation:'Check measured output.'}});
  const qaUsage={input_tokens:221,cached_input_tokens:20,output_tokens:12};
  const diagnosisUsage={input_tokens:160,cached_input_tokens:30,output_tokens:40};
  let qaCalls=0,diagnosisCalls=0;
  const services={
    refresh:async()=>({stores:1}),ccRoutes:[route],diagnosisAuthenticate:async()=>{},
    labArtifacts:{report:async sha=>{assert.equal(sha,hash(report));return {report,summary};}},
    ccLookup:async(run,query)=>{
      assert.equal(run,route.run_id);
      const body={route_pin:digest(route),run_id:run,task_id:route.task_id,node_id:route.node_id,
        finding_id:route.finding_id,query,total:1,truncated:false,
        candidates:[{cc:'engine.test',release:route.direct.parent_release,evidence_id:'verified'}]};
      return {...body,inventory_sha256:digest(body)};
    },
    factoryQA:async({question,caseId,readInventory,onProviderUsage})=>{
      qaCalls++;assert.match(caseId,new RegExp('^'+request.case_id+'/qa/'));assert.match(question,/catalog/);
      const inventory=await readInventory({cc:'engine.test'});assert.equal(inventory.candidates[0].release,route.direct.parent_release);
      onProviderUsage(1,qaUsage);
      return {text:qaAnswer,status:'answered',evidence:[inventory],usage:qaUsage,providerCalls:[qaUsage]};
    },
    diagnosisModel:async(action,read,options)=>{
      if (options?.role==='report_qa') {
        const evidence=JSON.parse(action.input).evidence;
        assert.equal(evidence.sha256,hash(summary));
        assert.deepEqual(evidence.measurements[0].samples,[9,10,11]);
        assert.equal(evidence.measurements[0].boundary,null);
        assert.equal(evidence.native_metadata.timing,'client_stream');
        assert.equal(evidence.native_metadata.first_seen.tok_s,9);
        assert.equal(evidence.native_metadata.profiling.cpu.status,'unavailable');
        assert.doesNotMatch(action.input,/omitted from QA context/);
        return {text:'Server measured decode tokens only.',usage:qaUsage};
      }
      diagnosisCalls++;assert.equal(action.active(),true);
      const wire=digest('diagnosis wire '+diagnosisCalls).slice(0,32);
      action.onProviderIntent(1,wire);
      const entered=()=>action.onProviderUsage(1,diagnosisUsage,{wire_id:wire,outcome:'completed'});
      if (diagnosisCalls===4) {
        assert.deepEqual(options,{tools:false,webSearch:false,factoryQA:false});
        const corrected=JSON.parse(action.input);
        assert.deepEqual(corrected.engine_proposal_schema.properties.strategy.properties.action.enum,['profile']);
        assert.equal(corrected.strategy_correction.original_reply,'retained privately');
        assert.ok(corrected.strategy_correction.issues.some(item=>item.field==='strategy.action'));
        assert.ok(corrected.strategy_correction.issues.some(item=>item.field==='strategy.rationale'));
        assert.ok(corrected.case_thread.some(turn=>turn.role==='Factory QA' && turn.text===qaAnswer.trim()));
        assert.ok(corrected.case_thread.some(turn=>turn.role==='QA' && turn.text==='Server measured decode tokens only.'));
        assert.ok(corrected.case_thread.some(turn=>turn.tool==='read_case_evidence' && turn.text.includes('digest-verified source excerpt')));
        assert.doesNotMatch(action.input,/"action":"unsupported"/);
        await assert.rejects(()=>read('read_case_evidence',linked.sha256),/without tools/);
        entered();
        return {text:JSON.stringify({observation_pointer:'/body/results/0',change:'Tune the measured engine.',
          evaluation:'Measure decode and exact output.',strategy:{action:'profile',rationale:'The verified workload supplies a target.',
            validation:'Capture the enrolled kernel profile.'}}),usage:diagnosisUsage,providerCalls:[diagnosisUsage]};
      }
      assert.equal((await read('read_case_evidence',digest('unrelated'))).data.status,'not_in_case');
      if (diagnosisCalls===1) {
        assert.equal(action.factoryQA,true);
        assert.equal(action.projectedContextRef,undefined);
        const result=await read('ask_factory_qa','What does the catalog confirm?');
        assert.equal(result.status,'qa_handoff');
        entered();
        return {text:result.question,usage:diagnosisUsage,providerCalls:[diagnosisUsage]};
      }
      assert.equal(action.factoryQA,false);
      const prompt=JSON.parse(action.input);
      assert.equal(prompt.case_id,request.case_id);
      assert.ok(prompt.case_thread.some(turn=>turn.role==='Factory QA' && turn.text===qaAnswer.trim()));
      const projection=c.store.resolve(action.projectedContextRef);
      assert.equal(projection.payload.artifact_type,'rsi_diagnosis_context');
      assert.ok(projection.refs.some(ref=>ref.sha256===request.source_ref.sha256));
      assert.ok(projection.refs.some(ref=>ref.sha256===linked.sha256));
      const source=prompt.evidence.find(item=>item.artifact_type==='rsi_engine_observation').content;
      assert.equal(source.report_sha256,hash(report));
      assert.equal(source.results[0].pointer,'/body/results/0');
      assert.equal(source.qualification.enrollment,enrollment);
      assert.equal(source.qualification.fixed_control.count,2);
      assert.equal(source.experiment.current_recipe.batch,16);
      const excerpt=await read('read_case_evidence',linked.sha256+' /payload/content/setup/selected_source');
      assert.equal(excerpt.data.value,'digest-verified source excerpt');
      assert.ok(Buffer.byteLength(JSON.stringify(action.input))+12288<=action.maxContext);
      if (diagnosisCalls===2) {
        const result=await read('request_lab_qa','Did the report include prefill timing?');
        assert.equal(result.status,'qa_handoff');
        entered();
        return {text:result.question,usage:diagnosisUsage,providerCalls:[diagnosisUsage]};
      }
      assert.ok(prompt.case_thread.some(turn=>turn.role==='QA' && turn.text==='Server measured decode tokens only.'));
      assert.equal(prompt.case_summary.proven.find(item=>item.kind==='Recorded investigation input').receipt.lab_report_sha256,hash(report));
      entered();
      return {text:invalidReply,usage:diagnosisUsage,providerCalls:[diagnosisUsage]};
    }
  };
  assert.equal((await tick(c,'3',services)).state,'Waiting for QA.');
  assert.equal(pendingCaseQA(c)[0].case_id,request.case_id);
  c=f.open();
  assert.equal((await tick(c,'3',services)).state,'QA receipt recorded. Diagnosis queued.');
  assert.equal((await tick(c,'3',services)).state,'Waiting for QA.');
  c=f.open();
  assert.equal((await tick(c,'3',services)).state,'QA receipt recorded. Diagnosis queued.');
  assert.equal((await tick(c,'3',services)).state,'Diagnosis response needs review. Usage recorded.');
  const invalid=c.store.events({type:'orchestration_invalid'}).at(-1).payload;
  assert.equal(invalid.reason,'invalid-strategy');
  const retained=c.store.resolve(invalid.rejected_reply_ref);
  assert.equal(retained.visibility,'restricted');
  assert.equal(retained.payload.content.reply,invalidReply);
  assert.deepEqual(c.status().modelInvocations['diagnosis/'+invalid.key].completion.usage,diagnosisUsage);
  const revision=digest('corrected adapter');
  recoverSettledInvestigation(c,qualificationRoute,revision,enrollment);
  recoverSettledInvestigation(c,qualificationRoute,revision,enrollment);
  assert.equal(c.store.events({type:'engine_investigation_retried'}).length,1);
  assert.equal((await tick(c,'3',services)).state,'Diagnosis recorded.');
  assert.equal(qaCalls,1);assert.equal(diagnosisCalls,4);
  assert.deepEqual(c.status().modelInvocations['diagnosis/'+request.key].completion.usage,diagnosisUsage);
  assert.deepEqual(c.status().modelInvocations['case-qa/'+request.key].completion.usage,qaUsage);
  assert.equal(c.store.events({type:'diagnosis_provider_receipt'}).length,5);
  const projected=c.store.events({type:'orchestration_dispatch'}).map(e=>e.payload).filter(p=>p.projected_context_ref);
  assert.equal(projected.length,3);
  for (const dispatch of projected) {
    const invocation=c.status().modelInvocations['diagnosis/'+dispatch.key];
    assert.equal(invocation.contextRefs[0].sha256,dispatch.projected_context_ref.sha256);
    assert.ok(invocation.context_bytes<=c.status().budget.post_call.max_context_bytes);
  }
  assert.equal(c.status().budget.post_call.max_context_bytes,131072);
  const feed=new InvestigationFeed(dirname(c.store.directory));
  try {
    const investigation=feed.read(request.case_id);
    assert.match(JSON.stringify(investigation),/Catalog contains engine.test/);
    assert.equal(investigation.status,'Improvement proposed');
    assert.equal(c.store.events({type:'engine_improvement_proposed'})[0].payload.case_id,request.case_id);
  } finally {feed.close();}
  for (const type of ['orchestration_fix','rsi_cc_submitted','iteration_session_opened'])
    assert.equal(c.store.events({type}).length,0);

  // Feed a separately verified physical delivery to the already-running case.
  // The fixture seeds the known study grant pin to isolate the model decision.
  const studyScope={id:'fixture-study',case_id:request.case_id,enrollment_sha256:enrollment};
  const state=c.status();
  c.store.appendEvent('controller_state',{...state,budget:{...state.budget,study_scope:studyScope}});
  c.refresh();
  const newReport=digest('next native report');
  const newReceipt=c.store.put(createRecord({kind:'artifact',factory_id:c.factoryId,
    payload:{artifact_type:'rsi_engine_experiment_receipt',content:{report_sha256:newReport}}}));
  const original=c.store.resolve(request.source_ref).payload.content;
  const freshSource=c.store.put(createRecord({kind:'artifact',factory_id:c.factoryId,refs:[newReceipt],
    payload:{artifact_type:'rsi_engine_observation',content:{...original,
      report_sha256:newReport,evidence_refs:[newReceipt],results:original.results.map(row=>({...row,value:11})),
      qualification:{...original.qualification,wave:1,receipt:newReceipt,eligible_actions:['profile','retrieve_evidence']}}}}));
  const crossing=digest('physical release');
  c.store.appendEvent('engine_improvement_requested',{...request,key:crossing,report_sha256:newReport,source_ref:freshSource});
  let routineTurns=0;
  const routineServices={...services,studyScope,
    recoverEngineInvestigation:controller=>recoverSettledInvestigation(controller,
      {...qualificationRoute,study_id:studyScope.id},revision,enrollment,{schemaOnly:true}),
    diagnosisModel:async(action,read,options)=>{
    routineTurns++;
    const wire_id=digest('routine provider '+routineTurns).slice(0,32);
    await action.onProviderIntent(1,wire_id);
    await action.onProviderUsage(1,diagnosisUsage,{wire_id,outcome:'completed'});
    assert.equal(action.maxProviderRounds,1);
    assert.deepEqual(options,{tools:false,webSearch:false,factoryQA:false});
    await assert.rejects(()=>read('request_lab_qa','Already settled'),/without tools/);
    const prompt=JSON.parse(action.input);
    const observation=prompt.evidence.find(item=>item.artifact_type==='rsi_engine_observation').content;
    assert.equal(observation.report_sha256,newReport);
    assert.equal(observation.results.rows[0][observation.results.columns.indexOf('value')],11);
    assert.deepEqual(prompt.engine_proposal_schema.properties.observation_pointer.enum,['/body/results/0']);
    assert.ok(prompt.scoped_qa.some(row=>row.owner==='factory_qa' && row.report_sha256===hash(report) && !row.current_report));
    assert.ok(prompt.scoped_qa.some(row=>row.owner==='lab_qa' && row.report_sha256===hash(report) && !row.current_report));
    assert.ok(action.projectedContextRef);
    const requestQuestion={action:'retrieve_evidence',rationale:'Resolve a new capability question.',validation:'Check scope.',
      inquiry:{owner:'factory_qa',question:'Does the catalog qualify the distinct selected source?'}};
    if (routineTurns===1)
      assert.ok(prompt.engine_proposal_schema.properties.strategy.properties.inquiry.properties.owner.enum.includes('factory_qa'));
    else {
      assert.ok(prompt.scoped_qa.some(row=>row.owner==='factory_qa' && row.report_sha256===newReport && row.current_report));
      assert.ok(!prompt.engine_proposal_schema.properties.strategy.properties.inquiry?.properties.owner.enum.includes('factory_qa'));
    }
    const done={action:'profile',rationale:'The verified report establishes decode.',validation:'Attach an enrolled profile.'};
    const pointer=routineTurns===2?'Lab report '+newReport+', /body/results/0: decode_tokens_per_second = 11 tokens/s.':'/body/results/0';
    if (routineTurns===3) assert.equal(prompt.strategy_correction.issues[0].example,pointer);
    return {text:JSON.stringify({observation_pointer:pointer,change:'Continue the case.',evaluation:'Verify matching results.',
      strategy:routineTurns===1?requestQuestion:done}),usage:diagnosisUsage,providerCalls:[diagnosisUsage]};
  }};
  assert.equal((await tick(c,'3',routineServices)).state,'Waiting for QA.');
  const [freshWait]=pendingCaseQA(c);
  assert.equal(freshWait.report_sha256,newReport);
  assert.equal(freshWait.factory_route_pin,digest(route));
  assert.equal((await tick(c,'3',routineServices)).state,'QA receipt recorded. Diagnosis queued.');
  assert.equal((await tick(c,'3',routineServices)).state,'Diagnosis response needs review. Usage recorded.');
  const wrong=c.store.events({type:'orchestration_invalid'}).at(-1).payload;
  assert.equal(wrong.reason,'invalid-observation');
  assert.match(JSON.parse(c.store.resolve(wrong.rejected_reply_ref).payload.content.reply).observation_pointer,/^Lab report /);
  const afterInvalid=c.status().budget.spent.tokens;
  assert.equal((await tick(c,'3',routineServices)).state,'Diagnosis recorded.');
  const retry=c.store.events({type:'engine_investigation_retried'}).at(-1).payload;
  assert.equal(retry.retry_key,digest([wrong.key,revision]));
  assert.equal(c.status().budget.spent.tokens,afterInvalid+diagnosisUsage.input_tokens+diagnosisUsage.output_tokens);
  await tick(c,'3',routineServices);
  assert.equal(routineTurns,3);
});

test('a stopped turn reconciles exactly once with the original missing native receipt',async t=>{
  const f=await fixture(t);
  let c=f.controller;
  control(c,{action:'start',mode:'Autonomous',modeVersion:'initial',tokens:220000,days:1,expected:c.status().budget.id});
  const key='diagnosis/missing-native-receipt';
  const first=digest('first').slice(0,32),second=digest('second').slice(0,32);
  c.beginModelInvocation({key,model:'fixture',contextRefs:[],tokenEstimate:1000,
    deadline:new Date(c.now()+30000).toISOString(),limits:{timeout_ms:30000,max_output_bytes:4096}});
  const journal=providerJournal(c,key,'case','diagnosis');
  journal.onProviderIntent(1,first);
  journal.onProviderUsage(1,{input_tokens:20,cached_input_tokens:5,output_tokens:4},{wire_id:first,outcome:'completed'});
  journal.onProviderIntent(2,second);
  assert.equal(c.store.transaction(()=>settleUnusableProviderTurn(c,key,'Connection interrupted')),false);
  c=f.open();
  assert.equal(c.status().modelInvocations[key].status,'outcome_unknown');
  const native={wire_id:second,model:'fixture',native_event_sha256:digest('original completion event'),
    event:{type:'turn.completed',usage:{input_tokens:50,output_tokens:7}}};
  assert.throws(()=>reconcileProviderReceipts(c,{key,timings:[native]}),/complete provider usage/);
  assert.equal(c.status().budget.spent.tokens,0);
  native.event.usage.cached_input_tokens=10;
  assert.throws(()=>reconcileProviderReceipts(c,{key,timings:[{...native,wire_id:first}]}),/conflicts/);
  assert.deepEqual(reconcileProviderReceipts(c,{key,timings:[native]}),{state:'invalid',pending:[]});
  assert.deepEqual(c.status().modelInvocations[key].completion.usage,{input_tokens:70,cached_input_tokens:15,output_tokens:11});
  assert.deepEqual(reconcileProviderReceipts(c,{key,timings:[native]}),{state:'invalid',pending:[]});
  assert.equal(c.status().budget.spent.tokens,81);
});


test('diagnosis host failure logging permits fixed diagnostics and omits arbitrary payloads',()=>{
  assert.equal(diagnosisHostFailure(Error('Missing complete DeepAgent receipt (exit 1, confirmed calls 2).')),
    'Missing complete DeepAgent receipt (exit 1, confirmed calls 2).');
  assert.equal(diagnosisHostFailure(Error('DeepAgent diagnosis timed out.')),'DeepAgent diagnosis timed out.');
  assert.equal(diagnosisHostFailure(Error('Diagnosis worker protocol or evidence integrity check failed.')),
    'Diagnosis worker protocol or evidence integrity check failed.');
  assert.equal(diagnosisHostFailure(Error('DeepAgent diagnosis timed out. NATIVE PAYLOAD')) ,null);
  assert.equal(diagnosisHostFailure(Error('Untrusted stdout or provider content')),null);
});
