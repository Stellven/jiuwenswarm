import test from 'node:test';
import assert from 'node:assert/strict';
import {mkdtempSync,mkdirSync,readFileSync,writeFileSync,rmSync} from 'node:fs';
import {tmpdir} from 'node:os';
import path from 'node:path';
import {Store} from '../rsi/store/index.js';
import {createRecord,digest} from '../rsi/records/index.js';
import {prepareStudyOptimization} from './prepare-study-optimization.mjs';

test('read-only optimization derives a sealed Q2 parent and preserves the approved predictor and released chronology',t=>{
  const directory=mkdtempSync(path.join(tmpdir(),'rsi-q2-follow-through-'));
  const store=new Store(path.join(directory,'controller')), evidenceRoot=path.join(directory,'managed-evidence');
  mkdirSync(evidenceRoot);
  t.after(()=>{store.close();rmSync(directory,{recursive:true,force:true});});
  const factory_id='factory', case_id=digest('case'), study_id='study', model=digest('Q2'), other=digest('Q4');
  const pin=digest('confirmation enrollment'), prior=digest('search enrollment'), factoryHome=path.join(directory,'factory');
  const scope={factory_id,case_id,study_id};
  const workloads_sha256=digest('workloads'), comparison_digest=digest('comparison'), candidateRevision=digest('generated');
  const armChoices={control:{compute:'level10',data:'q2',runtime:'stock'},
    candidate:{compute:'level10',data:'q2',runtime:'faster'}};
  const recipe={flash_attention:true,speculation:{mode:'ngram-mod',batch:8,lookup:32,exact:false}};
  const runtime_options=[{name:'stock',recipe},{name:'faster',recipe:{...recipe,speculation:{...recipe.speculation,lookup:30}}}];
  const worker=path.join(directory,'worker.json'), config=JSON.stringify({switches:{LLAMA_MOE_FUSE_V2:'1'}});
  writeFileSync(worker,config);
  const order=['control','candidate','candidate','control'], approvedPolicy={method:'matrix_adaptive',revision:digest('policy')};
  const incumbent={method:'rsi_generated',revision:candidateRevision};
  const oldAmendment={model_sha256:model,order,approval_id:'ABBA operator'};
  const qualification_ref={id:'qualified',sha256:digest('qualified')};
  const authorization={model_sha256:model,max_jobs:4,approval_id:'optimization approval',operator_id:'operator',
    decision_ref:'Exact Q2 follow-through decision',source_confirmation_enrollment_sha256:pin};
  const budget={id:'budget',expires_at:'2026-12-31T00:00:00Z',tokens:2000000,spent:{tokens:900000},
    study_scope:{id:study_id,case_id,enrollment_sha256:pin}};
  const route={...scope,performance_phase:'confirmation',factory_home:factoryHome,workloads_sha256,
    confirmation_amendment:oldAmendment,performance_confirmation:{order,policy:incumbent},max_jobs:4,
    performance_study:{max_lab_jobs:16,search_job_limit:12,confirmation_jobs:4,default_waves:2},
    bindings:['stock','level10'].flatMap(compute=>[model,other].map(pack=>
      ({choices:{compute,data:pack===model?'q2':'stock'},subject:{model_sha256:pack},config:worker,config_sha256:digest(config)}))),
    runtime_options,runtime_slot:'runtime',
    selection:{slots:[{dimension:'D',options:[]},{name:'runtime',dimension:'R',options:runtime_options.map(row=>
      ({name:row.name,matrix_identity:{recipe:row.recipe},launch_flags:{'-fa':'on'}}))}],dimension_shape:{C:2,D:2,R:6}},
    prediction_context:{database:path.join(directory,'prior.sqlite'),scope:'prior',campaign_id:'prior',
      methods:['additive','rsi_generated','stock'],expected_policy:approvedPolicy,generated_candidate:{revision:candidateRevision},
      history:[{candidate:{id:digest('earlier observed candidate')}}]},
    capabilities:{source:{directory:path.join(directory,'source'),autonomous:true,ranked_cuda:true}},allowed_actions:['predict']};
  store.appendEvent('controller_state',{factoryId:factory_id,budget});
  store.appendEvent('qualification_study_scope_transferred',{...scope,budget_id:budget.id,phase:'confirmation',
    successor:{id:study_id,case_id,enrollment_sha256:pin},expires_at:budget.expires_at,qualification_ref,
    confirmation_amendment:oldAmendment,candidate_revision:candidateRevision});
  const artifact=(id,type,content,refs=[])=>store.put(createRecord({id,refs,factory_id,kind:'artifact',
    payload:{artifact_type:type,content}}));
  function build(name,phase,model_sha256,choices,speed,extra={}) {
    const job_id=digest(name), candidate={id:digest(name+' candidate'),digest:digest(name+' seal')};
    const decision_sha256=digest(name+' decision'), enrollment=extra.enrollment??(phase==='search'?prior:pin);
    const common={...scope,enrollment,performance_phase:phase};
    const job={job_id,recipe:runtime_options.find(row=>row.name===choices.runtime).recipe,
      subject:{model_sha256,executable_sha256:digest('engine')},
      matrix:{choices,candidate_id:candidate.id,decision_sha256}};
    if (extra.reference) {
      store.appendEvent('engine_qualification_reserved',{...common,performance_stage:'reference',job});
      store.appendEvent('engine_qualification_released',{...common,job_id});
      return;
    }
    const decision={decision_digest:decision_sha256,selected_candidate_ids:[candidate.id]};
    const selection_ref=artifact(name+' selection','rsi_matrix_selection',{cdr_report:{prediction:decision}});
    store.appendEvent('engine_qualification_reserved',{...common,performance_stage:phase,comparison_digest,
      ...(phase==='confirmation' && {confirmation:{arm:extra.arm,ordinal:extra.ordinal}}),job,candidate,selection_ref});
    const request_id=name+' request', report_sha256=digest(name+' report'), package_id=name+' package';
    const delivery={job_id,request_id,report_sha256,package_id,release_digest:digest(name+' release'),
      engine_id:job.subject.executable_sha256,factory_home:factoryHome};
    const report_json=JSON.stringify({parity:true,stable:true,tok_s:speed,model_sha256,workloads_sha256,
      timing:'client_stream',gpu_uuid:'gpu',samples_sha256:digest(name+' samples'),
      cpu_profile:{status:'measured',window_sample_count:12,hotspots:[{module:'llama',samples:6,share:.5}]},
      cuda_op_probe:{status:'measured',phase:'decode',top_ops:[{op:'MUL_MAT',shape:[256],gpu_us_per_token:100}]}});
    const response_ref=artifact(name+' response','rsi_engine_experiment_receipt',
      {request:job,managed:delivery,report_json,report_sha256:digest(report_json)},[selection_ref]);
    store.appendEvent('engine_qualification_delivery',{...common,job_id,delivery,response_ref,speed,parity:true});
    const proposal_ref=artifact(name+' proposal','rsi_diagnosis_advisory',{});
    const junit=name+'.xml', xml='<testsuite name="'+name+'" />';
    writeFileSync(path.join(evidenceRoot,junit),xml);
    store.appendEvent('engine_qualification_released',{...common,job_id,request_id,proposal_ref,selection_ref,
      observation:{status:'measured',parity:true,speed,candidate,comparison_digest,receipt_digest:report_sha256},
      uc6:{test:'test_uc6_rsi_ingests_lab_receipt_and_surfaces_fresh_telemetry',result:'passed',junit,junit_sha256:digest(xml),
        evidence:{case_id,request_id,report_sha256,engine_id:delivery.engine_id,package_id,
          release_digest:delivery.release_digest,improvement_ref:proposal_ref.sha256}}});
  }
  for (let i=0;i<12;i++) build('prior-'+i,'search',i<2?other:model,armChoices.control,880+i,{reference:i<2});
  for (let i=0;i<order.length;i++) build('verify-'+i,'confirmation',model,armChoices[order[i]],
    [950,981,984,952][i],{arm:order[i],ordinal:i+1});
  const known=store.events().length, factoryTaskHome=path.join(directory,'next','matrix-factory');
  let passedRequest;
  const prepareMatrix=request=>{
    passedRequest=request;
    return {verification:{done:true},policy:approvedPolicy,subject_sha256:digest('new approval subject'),
      snapshot_sha256:digest('Q2 snapshot'),cdr_report:{prediction:{boundary:{menu:[{choices:armChoices.candidate,
        candidate:{id:digest('news')},sealed_options:[{dimension:'D',identity:{pack_sha256:model}}]}]}}}};
  };
  const prepare=(auth=authorization,preflight=prepareMatrix)=>
    prepareStudyOptimization(store,{route,pin},factoryTaskHome,auth,{operations:directory,prepareMatrix:preflight});
  const {optimization,evidence,budget:retained}=prepare();
  assert.equal(passedRequest.action,'prepare');
  assert.deepEqual(optimization.prediction_context.expected_policy,approvedPolicy);
  assert.deepEqual(optimization.prediction_context.generated_candidate,route.prediction_context.generated_candidate);
  assert.equal(optimization.prediction_context.history.length,11);
  assert.deepEqual(optimization.prediction_context.history.slice(0,1),route.prediction_context.history);
  assert.equal(optimization.prediction_context.approval_end_boundary,4);
  assert.ok(optimization.bindings.every(binding=>binding.subject.model_sha256===model));
  assert.equal(optimization.selection.dimension_shape.D,1);
  assert.deepEqual(optimization.selection.parent_winner,armChoices.candidate);
  assert.equal(optimization.seed.request_id,'verify-2 request');
  assert.equal(evidence.baseline.request_id,'verify-2 request');
  assert.equal(evidence.baseline.cuda.top_ops[0].gpu_us_per_token,100);
  assert.equal(evidence.arms[1].mean,982.5);
  assert.notEqual(optimization.capabilities.source.directory,route.capabilities.source.directory);
  assert.equal(optimization.capabilities.source.ranked_cuda,true);
  assert.ok(optimization.allowed_actions.includes('source'));
  assert.deepEqual(retained,budget);
  assert.equal(store.events().length,known);
  assert.equal(digest(optimization),digest(JSON.parse(JSON.stringify(optimization))));
  assert.throws(()=>prepare({...authorization,max_jobs:5}),/bounded human authorization/);
  assert.throws(()=>prepare(authorization,request=>{
    const native=prepareMatrix(request);
    native.cdr_report.prediction.boundary.menu[0].choices={...armChoices.candidate,data:'stock'};
    return native;
  }),/only untried eligible Q2 subjects/);
  const proof=path.join(evidenceRoot,'verify-0.xml'), bytes=readFileSync(proof);
  writeFileSync(proof,'changed');
  assert.throws(()=>prepare(),/UC6 evidence bytes changed/);
  writeFileSync(proof,bytes);

  const predecessor=digest('completed optimization enrollment');
  const previousRoute=optimization;
  store.appendEvent('controller_state',{factoryId:factory_id,budget:{...budget,
    study_scope:{id:study_id,case_id,enrollment_sha256:predecessor}}});
  store.appendEvent('qualification_study_scope_transferred',{factory_id,budget_id:budget.id,expires_at:budget.expires_at,
    phase:'optimization',previous:{enrollment_sha256:pin},successor:{id:study_id,case_id,enrollment_sha256:predecessor},
    qualification_ref,candidate_revision:candidateRevision,approval_id:authorization.approval_id,
    decision_ref:authorization.decision_ref,matrix_approval_subject:previousRoute.approval_subject,
    performance_optimization:previousRoute.performance_optimization});
  for (const [i,speed] of [963,972,954].entries()) build('attempt-'+i,'optimization',model,armChoices.control,speed,
    {enrollment:predecessor});
  const follow={...authorization,max_jobs:3,approval_id:'next operator decision',decision_ref:'new study menu authority',
    continuation:{source_enrollment_sha256:predecessor,previous_jobs:3,axes:['batch','draft_min'],target_tok_s:1000}};
  const expanded={name:'runtime-generation-1',recipe:{...recipe,speculation:{...recipe.speculation,batch:7}}};
  const options={operations:directory,
    generateMenu:input=>{
      assert.deepEqual(input,{parent:runtime_options[1].recipe,axes:['batch','draft_min'],runtime_options,
        pinned_switches:['LLAMA_MOE_FUSE_V2']});
      return {runtime_options:[...runtime_options,expanded]};
    },
    prepareMatrix:input=>{
      assert.equal(input.selection.dimension_shape.D,1);
      assert.equal(input.selection.dimension_shape.R,3);
      assert.deepEqual(input.selection.parent_winner,armChoices.candidate);
      const preview=prepareMatrix(input);
      preview.subject_sha256=digest('distinct approved native subject');
      preview.cdr_report.prediction.boundary.menu[0].choices={...armChoices.candidate,runtime:expanded.name};
      return preview;
    }};
  const followup=(authority=follow,preflight=options)=>prepareStudyOptimization(store,{route:previousRoute,pin:predecessor},
    path.join(directory,'follow','matrix-factory'),authority,preflight);
  const continuation=followup();
  assert.equal(continuation.optimization.seed.request_id,'attempt-1 request');
  assert.equal(continuation.evidence.baseline.request_id,'verify-2 request');
  assert.deepEqual(continuation.evidence.prior_optimization.map(row=>row.request_id),
    ['attempt-0 request','attempt-1 request','attempt-2 request']);
  assert.deepEqual(continuation.optimization.runtime_options,[...runtime_options,expanded]);
  assert.deepEqual(continuation.optimization.bindings,previousRoute.bindings);
  assert.deepEqual(continuation.optimization.capabilities,previousRoute.capabilities);
  assert.deepEqual(continuation.optimization.prediction_context.history.slice(0,11),previousRoute.prediction_context.history);
  assert.equal(continuation.optimization.prediction_context.history.length,14);
  assert.equal(continuation.optimization.prediction_context.approval_end_boundary,3);
  assert.equal(continuation.budget.expires_at,budget.expires_at);
  assert.match(continuation.optimization.objective,/strictly above 1000/);
  assert.notEqual(continuation.optimization.prediction_context.scope,previousRoute.prediction_context.scope);
  assert.throws(()=>followup({...follow,continuation:{...follow.continuation,previous_jobs:2}}),/reservations to be settled/);
  assert.throws(()=>followup({...follow,approval_id:authorization.approval_id}),/retain the exact active/);
  assert.throws(()=>followup(follow,{...options,generateMenu:()=>({runtime_options:[...runtime_options,
    {name:'duplicate-with-new-label',recipe}]})}),/distinct valid recipe identities/);

  const thresholdPin=digest('prior threshold enrollment');
  const threshold=continuation.optimization;
  store.appendEvent('controller_state',{factoryId:factory_id,budget:{...budget,
    study_scope:{id:study_id,case_id,enrollment_sha256:thresholdPin}}});
  store.appendEvent('qualification_study_scope_transferred',{factory_id,budget_id:budget.id,expires_at:budget.expires_at,
    phase:'optimization',previous:{enrollment_sha256:predecessor},successor:{id:study_id,case_id,enrollment_sha256:thresholdPin},
    qualification_ref,candidate_revision:candidateRevision,approval_id:follow.approval_id,
    decision_ref:follow.decision_ref,matrix_approval_subject:threshold.approval_subject,
    performance_optimization:threshold.performance_optimization});
  for (const [i,speed] of [963,951,943].entries()) build('threshold-'+i,'optimization',model,armChoices.control,speed,
    {enrollment:thresholdPin});
  const reuse={...follow,max_jobs:6,approval_id:'new approved tranche',decision_ref:'reuse already sealed candidates',
    continuation:{source_enrollment_sha256:thresholdPin,previous_jobs:6,axes:[],target_tok_s:1000}};
  const reused=(authority=reuse,route=threshold,inspect=prepareMatrix)=>prepareStudyOptimization(store,{route,pin:thresholdPin},
    path.join(directory,'reuse','matrix-factory'),authority,{operations:directory,
      generateMenu:()=>assert.fail('Reusing the exact menu must never call the generator'),
      prepareMatrix:request=>{
        const selected=inspect(request);
        selected.subject_sha256=digest('new matrix subject for reused menu');
        return selected;
      }});
  const third=reused();
  assert.deepEqual(third.optimization.selection,threshold.selection);
  assert.deepEqual(third.optimization.runtime_options,threshold.runtime_options);
  assert.equal(third.optimization.seed.request_id,'threshold-0 request');
  assert.deepEqual(third.evidence.added_runtimes,[]);
  assert.equal(third.evidence.prior_optimization.length,6);
  assert.deepEqual(third.optimization.prediction_context.history.slice(0,14),threshold.prediction_context.history);
  assert.equal(third.optimization.prediction_context.history.length,17);
  assert.equal(third.optimization.prediction_context.max_new_dispatch,6);
  assert.equal(third.optimization.performance_optimization.source_confirmation_enrollment_sha256,pin);
  assert.throws(()=>reused({...reuse,continuation:{...reuse.continuation,previous_jobs:3}}),/reservations to be settled/);
  assert.throws(()=>reused({...reuse,max_jobs:7}),/bounded human authorization/);
  assert.throws(()=>reused(reuse,{...threshold,selection:{...threshold.selection,parent_winner:armChoices.control}}),
    /original verified Q2 confirmation anchor/);
  assert.throws(()=>reused(reuse,threshold,request=>{
    const preview=prepareMatrix(request);
    preview.cdr_report.prediction.boundary.menu[0].candidate=request.prediction_context.history.at(-1).candidate;
    return preview;
  }),/only untried eligible Q2 subjects/);
});
