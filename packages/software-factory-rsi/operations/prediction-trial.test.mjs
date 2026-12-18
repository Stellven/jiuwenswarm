import test from 'node:test';
import assert from 'node:assert/strict';
import {execFileSync} from 'node:child_process';
import {mkdtempSync,rmSync,writeFileSync,existsSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {Controller} from '../rsi/core/index.js';
import {Store} from '../rsi/store/index.js';
import {loadProfile} from '../rsi/profiles/index.js';
import {digest} from '../rsi/records/index.js';
import {artifact} from '../integrations/m2/assess.js';
import {grantAllowance} from './set_allowance.mjs';
import {dispatchCapabilityStrategy} from './capability-strategy.mjs';
import {retainMatrixReport} from './engine-improvement.mjs';
import {engineStrategy} from './engine-improvement-guide.mjs';
import {qualificationTrial} from './qualify-engine.mjs';
import {studyPredictionAuthor} from './prediction-study-continuation.mjs';
import {loadEngineDispatch,qualificationRoute,startEngineQualification} from './qualification-wave.mjs';

const usage={input_tokens:77,cached_input_tokens:10,output_tokens:23};
const wire_id='b'.repeat(32);
const definition={hypothesis:'Fixture prediction shrinks toward the training mean.',
  source:{url:'https://example.org/fixture',revision:'1',license:'Fixture only'},
  forecast:{div:[{add:[{get:['additive']},{get:['mean']}]},{value:2}]}};
function setup(t) {
  const dir=mkdtempSync(join(tmpdir(),'trial-matrix-'));
  const store=new Store(join(dir,'controller'));
  t.after(()=>{store.close();rmSync(dir,{recursive:true,force:true});});
  const factory_id='test-factory',case_id=digest('fixture-case'),report_sha256=digest('report');
  const c=new Controller({store,factoryId:factory_id,profile:loadProfile()});
  grantAllowance(c,{tokens:300000,days:1,expected:null},{startDiagnosis:true});
  const evidence_ref=artifact(c,'rsi_engine_observation',{report_sha256});
  const strategy=engineStrategy({action:'prediction_cc',rationale:'Investigate forecast errors',validation:'Screen on later rows'});
  assert.equal(strategy.action,'prediction_cc');
  const proposal={strategy};
  const ref=artifact(c,'rsi_diagnosis_advisory',{improvement:proposal},[evidence_ref]);
  const event={factory_id,case_id,report_sha256,run_id:'native',proposal,ref,evidence_ref};
  const enrollment={factory_id,case_id,allowed_actions:['prediction_cc']};
  const predictionContext={case_id,campaign_id:'campaign',history:[]};
  const brief={schema:'factory.matrix-author-brief/1',case_id,campaign_id:'campaign'};
  const discover=async()=>({status:'ready',brief,brief_sha256:digest(brief)});
  const dispatch=opts=>dispatchCapabilityStrategy(c,event,{enrollment,authorized:()=>true,
    predictionContext,discover,...opts});
  return {dir,c,event,enrollment,predictionContext,dispatch};
}
test('a missing provider receipt stops retry, including when a provider reports totals',async t=>{
  const {dispatch,c}=setup(t);
  let calls=0;
  const model=async turn=>{
    calls++;
    turn.onProviderIntent(1,wire_id);
    return {text:JSON.stringify(definition),usage};
  };
  await assert.rejects(dispatch({model}),/completed provider receipts/);
  await assert.rejects(dispatch({model}),/Unresolved/);
  assert.equal(calls,1);
  assert.equal(Object.values(c.refresh().modelInvocations)[0].status,'outcome_unknown');
  assert.equal(c.store.events({type:'rsi_capability_result'}).length,0);
});
test('insufficient history uses no author, and an abstention is charged and retained once',async t=>{
  const {dispatch,c,enrollment}=setup(t);
  const model=async turn=>{
    turn.onProviderIntent(1,wire_id);
    turn.onProviderUsage(1,usage,{wire_id,outcome:'completed'});
    return {text:'{"abstain":true}',usage};
  };
  assert.equal(await dispatch({model,enrollment:{...enrollment,allowed_actions:['predict']}}),null);
  const wait=await dispatch({model,discover:async()=>({status:'insufficient_evidence',reason:'need history'})});
  assert.equal(wait.status,'pending');
  assert.equal(c.store.events({type:'model_invocation_intent'}).length,0);
  const result=await dispatch({model});
  assert.equal(result.status,'rejected');
  assert.deepEqual(await dispatch({model}),result);
  assert.equal(c.refresh().budget.spent.tokens,100);
});

test('standard study dispatch returns a verifier rejection to the same case without reauthoring',async t=>{
  const {c,dir,event,enrollment,predictionContext}=setup(t);
  const {factory_id,case_id,report_sha256,proposal}=event;
  const study_id='fixture-study',previous=digest('warmup enrollment');
  const seed={request_id:'seed',report_sha256};
  const file=join(dir,'study.json');
  writeFileSync(file,JSON.stringify({...enrollment,schema:'rsi.matrix-qualification/1',study_id,
    allowed_actions:['predict','profile','retrieve_evidence','prediction_cc'],
    performance_study:{default_waves:2,search_job_limit:8,max_lab_jobs:8,confirmation_jobs:0},
    prediction_context:{...predictionContext,expected_policy:{method:'stock'}},
    bindings:[],runtime_options:[],max_jobs:4,seed,worker_root:dir,factory_home:dir,
    manager_config:join(dir,'unused'),factory_task_home:dir,objective:'Screen a predictor'}));
  const {pin}=qualificationRoute(file);
  const state=c.status();
  const study_scope={id:study_id,case_id,enrollment_sha256:pin};
  c.store.appendEvent('controller_state',{...state,budget:{...state.budget,study_scope}});
  c.refresh();
  for (const [index,performance_stage] of ['reference','reference','stock','stock'].entries()) {
    const job_id=digest('warmup-'+index);
    c.store.appendEvent('engine_qualification_reserved',
      {factory_id,case_id,study_id,enrollment:previous,performance_stage,job:{job_id}});
    c.store.appendEvent('engine_qualification_released',{factory_id,case_id,enrollment:previous,job_id});
  }
  c.store.appendEvent('engine_improvement_requested',{factory_id,case_id,...seed,
    trigger:'engine_improvement',key:'seed',source_ref:event.evidence_ref});
  c.store.appendEvent('managed_wave_verified',{factory_id,case_id,...seed,
    junit_sha256:digest('fixture'),proposal_ref:event.ref});
  const {source_ref:evidence_ref}=startEngineQualification(c,file);
  const rejection='Generated expressions must have exactly one operator.';
  const brief={schema:'factory.matrix-author-brief/1',case_id,campaign_id:predictionContext.campaign_id};
  let authors=0, screens=0;
  const dispatch=loadEngineDispatch(file,{model:async turn=>{
    authors++;
    turn.onProviderIntent(1,wire_id);
    turn.onProviderUsage(1,usage,{wire_id,outcome:'completed'});
    return {text:JSON.stringify(definition),usage};
  },predictionDiscovery:async packet=>{
    if (packet.action==='prepare') return {status:'ready',brief,brief_sha256:digest(brief)};
    screens++;
    return {status:'rejected',error:rejection};
  }});
  const ref=artifact(c,'rsi_diagnosis_advisory',{improvement:proposal},[evidence_ref]);
  const initial={...event,ref,evidence_ref};
  const first=await dispatch(c,initial,{authorized:()=>true});
  assert.deepEqual(await dispatch(c,initial,{authorized:()=>true}),first);
  assert.equal(qualificationTrial(c,qualificationRoute(file),first),null);
  const [request]=c.store.events({type:'engine_improvement_requested'}).map(row=>row.payload)
    .filter(row=>row.source_ref.sha256!==evidence_ref.sha256 && row.key!=='seed');
  assert.equal(request.case_id,case_id);
  assert.equal(request.report_sha256,report_sha256);
  const record=c.store.resolve(request.source_ref);
  const {qualification}=record.payload.content;
  assert.deepEqual(qualification.eligible_actions,['predict','profile','retrieve_evidence']);
  assert.equal(qualification.open_question,undefined);
  assert.deepEqual(qualification.owner_evidence.reasons,[rejection]);
  assert.equal(qualification.owner_evidence.attempts_used,1);
  assert.equal(qualification.owner_evidence.attempt_limit,3);
  assert.equal(c.store.resolve(qualification.owner_evidence.result_ref).payload.content.result.status,'rejected');
  assert(record.refs.some(value=>value.sha256===qualification.owner_evidence.result_ref.sha256));
  const staleRef=artifact(c,'rsi_diagnosis_advisory',{improvement:{...proposal,change:'stale retry'}},[request.source_ref]);
  await dispatch(c,{...event,proposal:{...proposal,change:'stale retry'},ref:staleRef,
    evidence_ref:request.source_ref},{authorized:()=>true});
  assert.equal(authors,1);
  assert.equal(screens,1);
  assert.equal(c.refresh().budget.spent.tokens,100);
  assert.equal(c.store.events({type:'engine_qualification_reserved'}).length,4);
});

test('a study permits one author per released history and caps attempts across enrollment pins',t=>{
  const {c,event}=setup(t);
  const {case_id}=event;
  const route={case_id,study_id:'fixture-author-cap'};
  const scope=(pin)=>{
    const state=c.status();
    const study_scope={id:route.study_id,case_id,enrollment_sha256:pin};
    c.store.appendEvent('controller_state',{...state,budget:{...state.budget,study_scope}});
    c.refresh();
  };
  const reserve=(pin,history,request=history)=>studyPredictionAuthor(c,{route,pin,
    predictionContext:{history:[history]},authorized:()=>true})({
    request_ref:{sha256:digest('request-'+request)},brief_sha256:digest('brief-'+history),
  });
  const oldPin=digest('old enrollment'),newPin=digest('new enrollment');
  scope(oldPin);
  assert.equal(reserve(oldPin,1),null);
  assert.equal(reserve(oldPin,1),null);
  assert.equal(reserve(oldPin,1,'different proposal').code,'history_already_screened');
  assert.equal(reserve(oldPin,2),null);
  scope(newPin);
  assert.throws(()=>reserve(oldPin,3),/outside the active study allowance/);
  assert.equal(reserve(newPin,1,'under new pin').code,'history_already_screened');
  assert.equal(reserve(newPin,3),null);
  assert.equal(reserve(newPin,4).code,'author_limit');
  assert.equal(c.store.events({type:'engine_qualification_prediction_author_reserved'}).length,3);
});

test('standard sealed qualification sends only the earlier rows to the author and requires new approval',
  {skip:!process.env.RSI_MANAGED_PYTHON && 'set RSI_MANAGED_PYTHON to the Factory Python runtime'},async t=>{
  const {dir,c,event,enrollment,predictionContext}=setup(t);
  const {factory_id,case_id,report_sha256,proposal}=event;
  const slots=['C','D','R'].map(dimension=>({name:dimension+'_option',dimension,options:[
    {name:'stock'},{name:'variant',matrix_identity:{revision:digest(dimension)}}]}));
  const selection={slots,base_commit:'d'.repeat(40),wave_id:'fixture',max_combos:2};
  const ctx={...predictionContext,scope:'fixture',database:join(dir,'matrix.sqlite'),boundary_number:1,
    workload_digest:digest('fixture'),methods:['additive','stock'],incumbent_method:'additive',seed:42};
  const matrix=packet=>JSON.parse(execFileSync(process.env.RSI_MANAGED_PYTHON,['-B','-m','jiuwenswarm.factory.matrix_prediction'],
    {input:JSON.stringify(packet),timeout:60000,encoding:'utf8'}));
  const prepared=matrix({action:'prepare',selection,prediction_context:ctx});
  const {menu,comparison_digest}=prepared.cdr_report.prediction.boundary;
  assert.equal(menu.length,8);
  ctx.expected_policy=prepared.policy;
  ctx.history=menu.slice(0,5).map(({candidate},i)=>({candidate,status:'measured',parity:true,
    receipt_digest:digest('receipt-'+i),comparison_digest,speed:100+i*101}));
  const seed={request_id:'seed',report_sha256};
  const file=join(dir,'enrollment.json');
  writeFileSync(file,JSON.stringify({...enrollment,schema:'rsi.matrix-qualification/1',prediction_context:ctx,
    bindings:[],runtime_options:[],max_jobs:2,seed,selection,worker_root:dir,factory_home:dir,
    manager_config:join(dir,'unused'),factory_task_home:dir,objective:'Screen a predictor'}));
  c.store.appendEvent('engine_improvement_requested',{factory_id,case_id,...seed,key:'seed',source_ref:event.evidence_ref});
  c.store.appendEvent('managed_wave_verified',{factory_id,case_id,...seed,junit_sha256:digest('fixture'),proposal_ref:event.ref});
  const {source_ref:evidence_ref}=startEngineQualification(c,file);
  const ref=artifact(c,'rsi_diagnosis_advisory',{improvement:proposal},[evidence_ref]);
  const model=async turn=>{
    const assignment=JSON.parse(turn.input);
    assert.equal(assignment.brief.released_count,3);
    assert.equal(assignment.role,'prediction_cc');
    for (const secret of [ctx.database,ctx.history[4].candidate.id,ctx.history[3].candidate.id,ctx.history[4].receipt_digest])
      assert.equal(turn.input.includes(secret),false);
    turn.onProviderIntent(1,wire_id);
    turn.onProviderUsage(1,usage,{wire_id,outcome:'completed'});
    return {text:JSON.stringify(definition),usage};
  };
  const dispatch=()=>loadEngineDispatch(file,{model})(c,{...event,ref,evidence_ref},{authorized:()=>true});
  const state=await dispatch();
  assert.equal(state.candidate,undefined);
  const scope=qualificationRoute(file);
  assert.equal(qualificationTrial(c,{...scope,pin:digest('other')},state),null);
  assert.throws(()=>qualificationTrial(c,scope,{...state,result_ref:ref}),/differs/);
  const review=qualificationTrial(c,scope,state);
  assert.equal(review.status,'trial_review');
  const result=review.trial;
  assert.equal(result.status,'qualified_for_isolated_trial');
  assert.equal(result.candidate.author_sha256,result.author_ref.sha256);
  assert.equal(c.store.resolve(result.author_ref).visibility,'restricted');
  assert.equal(result.comparison.warmup_count,3);
  assert.deepEqual(await dispatch(),state);
  assert.equal(c.refresh().budget.spent.tokens,100);
  assert.equal(c.store.events({type:'engine_qualification_reserved'}).length,0);
  assert.equal(existsSync(ctx.database),false);
  const next=matrix({action:'prepare',selection,prediction_context:{...ctx,campaign_id:'future',
    methods:['rsi_generated','stock'],incumbent_method:'rsi_generated',generated_candidate:result.candidate}});
  assert.notEqual(next.subject_sha256,prepared.subject_sha256);
  assert.equal(existsSync(ctx.database),false);
});

test('diagnosis receives the forecast error only for the chosen, passing row',t=>{
  const {c,event,enrollment}=setup(t);
  const matrix={candidate_id:'picked',decision_sha256:digest('decision')};
  const prediction={decision_digest:matrix.decision_sha256,selected_candidate_ids:['picked'],
    scores:{picked:{forecast_tok_s:210},other:{forecast_tok_s:700}}};
  const selection_ref=artifact(c,'rsi_matrix_selection',{cdr_report:{prediction}});
  const response_ref=artifact(c,'receipt',{report_json:JSON.stringify({samples_sha256:digest('samples'),
    reference_sha256:digest('reference'),workloads_sha256:digest('workloads')})});
  const engine_id=digest('engine');
  const reserved={...enrollment,enrollment:digest('scope'),number:1,objective:'test',remaining_jobs:1,
    proposal_ref:event.ref,selection_ref,job:{matrix:{...matrix,choices:{}},subject:{executable_sha256:engine_id},
      parent_report_sha256:event.report_sha256}};
  const retain=parity=>retainMatrixReport(c,{source_id:'factory',run_id:'run',request_id:'job-'+parity,
    report_sha256:digest('measured-'+parity)},{engine_id,results:[{test_id:'aggregate',unit:'tokens/s',value:200}]},
    {reserved,returned:{response_ref,speed:200,parity}});
  for (const parity of [true,false]) {
    retain(parity);
    const last=c.store.events({type:'engine_improvement_requested'}).at(-1).payload;
    const {analysis}=c.store.resolve(last.source_ref).payload.content.qualification;
    assert.equal(analysis.forecast_tok_s,210);
    assert.equal(analysis.forecast_minus_actual_tok_s,parity?10:null);
  }
  reserved.job.matrix.candidate_id='other';
  assert.throws(()=>retain(true),/frozen Scheduler choice/);
});


test('stock feedback exposes its native order and estimate before prediction authoring is available',t=>{
  const {c,event,enrollment}=setup(t);
  const matrix={candidate_id:'picked',candidate_sha256:digest('picked'),decision_sha256:digest('stock decision'),
    choices:{compute:'level10',data:'q2_k',runtime:'stock'}};
  const row=(id,native_forecast_tok_s,anchor=false,choices={})=>({candidate:{id,digest:digest(id)},choices,
    native_forecast_tok_s,anchor});
  const response_ref=artifact(c,'receipt',{report_json:JSON.stringify({samples_sha256:digest('samples'),
    reference_sha256:digest('reference'),workloads_sha256:digest('workloads')})});
  const engine_id=digest('stock engine');
  const retained=(estimate,parity,choices=matrix.choices)=>{
    const prediction={decision_digest:matrix.decision_sha256,selected_candidate_ids:['control','picked'],scores:{},
      strategy:{policy:{method:'stock',revision:digest('stock')},ranking_objective:'native'},
      boundary:{native_selected_ids:['control','picked'],menu:[row('control',100,true),row('ranked-first',800),
        row('picked',estimate,false,choices)]}};
    const selection_ref=artifact(c,'rsi_matrix_selection',{cdr_report:{prediction},
      direct:{mode:'direct_combine_cdr',prediction_digest:matrix.decision_sha256}});
    const reserved={...enrollment,enrollment:digest('stock scope'),number:3,objective:'test',remaining_jobs:9,
      performance_stage:'stock',allowed_actions:['predict','profile','retrieve_evidence'],proposal_ref:event.ref,
      selection_ref,job:{matrix,subject:{executable_sha256:engine_id},parent_report_sha256:event.report_sha256}};
    const key=String(estimate)+'-'+parity;
    retainMatrixReport(c,{source_id:'factory',run_id:'stock run',request_id:'stock-'+key,
      report_sha256:digest('stock result '+key)},{engine_id,results:[{test_id:'aggregate',unit:'tokens/s',value:200}]},
      {reserved,returned:{response_ref,speed:200,parity}});
    const last=c.store.events({type:'engine_improvement_requested'}).at(-1).payload;
    return c.store.resolve(last.source_ref).payload.content.qualification;
  };
  const first=retained(210,true);
  assert.deepEqual(first.eligible_actions,['predict','profile','retrieve_evidence']);
  assert.deepEqual(first.analysis.choices,matrix.choices);
  assert.equal(first.analysis.forecast_tok_s,null);
  assert.equal(first.analysis.measured_tok_s,200);
  assert.deepEqual(first.analysis.native,{estimator:'DefaultRooflinePredictor',menu_rank:2,menu_size:2,selection_rank:1,
    forecast_tok_s:210,forecast_minus_actual_tok_s:10});
  assert.equal(retained(210,false).analysis.native.forecast_minus_actual_tok_s,null);
  assert.equal(retained(0,true).analysis.native.forecast_tok_s,null);
  assert.throws(()=>retained(210,true,{...matrix.choices,data:'wrong'}),/frozen native Factory choice/);
});
