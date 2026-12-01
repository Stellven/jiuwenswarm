import test from 'node:test';
import assert from 'node:assert/strict';
import { generateKeyPairSync,sign } from 'node:crypto';
import { validateManifest,assertOperationReady,validateMutationRequest,validateReceipt,reconcileOutcome,validateExposureReceipt } from '../adapters/index.js';
import { validateMetric,validateExperimentRequest,validateEvidenceBundle,createLabBinding } from '../lab/index.js';
import { createAttestationVerifier,attestationBytes } from '../lab/trust.js';
import { deterministicCheck,buildCriticContext,reviewChange,validateCriticReview } from '../critic/index.js';
const ref=id=>({id,sha256:'a'.repeat(64)});
const profile={experiment:{missing_limit:0.1,speed_repeats:3,paired_blocks_min:3,run_size:{engine_experiment:'standard',qualify_or_promote:'full'}},critic:{max_repairs:2}};
const request=()=>({factory_id:'factory',operation:'create_child',session_id:'s',idempotency_key:'i',budget_ref:ref('budget'),input_refs:{parent:ref('parent')},deadline:'2099-01-01T00:00:00Z'});
const receipt=req=>({...Object.fromEntries(['factory_id','operation','session_id','idempotency_key'].map(k=>[k,req[k]])),adapter_version:'v1',job_id:'job',status:'pending',arguments_used:structuredClone(req)});
test('adapter distinguishes unavailable, unauthorized, stale and exact verification scope',()=>{
  const m={factory_id:'f',version:'v1',schema_versions:['1'],operations:{read_runs:{availability:'available',readiness:'verified',reason:'checked',adapter_version:'v1',environment_ref:ref('env'),evidence_refs:[ref('proof')]}}};
  validateManifest(m);assertOperationReady(m,'read_runs',{environment_ref:ref('env')});
  assert.throws(()=>assertOperationReady(m,'read_runs',{environment_ref:ref('other')}),{code:'STALE_MAPPING'});
  assert.throws(()=>assertOperationReady(m,'read_trace',{}),{code:'UNSUPPORTED'});
  m.operations.read_runs.availability='unauthorized'; assert.throws(()=>assertOperationReady(m,'read_runs',{}),{code:'NOT_ALLOWED'});
});
test('mutations bind exact inputs, receipt, idempotency and deadline; unknown outcome never blind retries',()=>{
  const req=request();validateMutationRequest(req);validateReceipt(receipt(req),req);
  assert.throws(()=>validateMutationRequest({...req,deadline:'2000-01-01'}),{code:'DEADLINE_EXCEEDED'});
  assert.throws(()=>validateMutationRequest({...req,input_refs:{parent:{id:'p'}}}),{code:'INVALID_INPUT'});
  assert.throws(()=>validateReceipt({...receipt(req),arguments_used:{...req,input_refs:{parent:ref('other')}}},req));
  assert.equal(reconcileOutcome(req,{idempotency_key:'i',state:'unknown'}).action,'hold');
  assert.equal(reconcileOutcome(req,{idempotency_key:'i',state:'not_found',authoritative:true,deduplication_supported:false}).action,'hold');
  assert.equal(reconcileOutcome(req,{idempotency_key:'i',state:'not_found',authoritative:true,deduplication_supported:true}).action,'retry_same_key');
  assert.throws(()=>validateReceipt({...receipt(req),api_key:'secret'},req));
});
test('installed, loaded, invoked and useful remain distinct',()=>{
  const e={child_ref:ref('child'),installed:true,loaded:false,invoked:false,useful:false,loaded_refs:[],invocation_refs:[]};validateExposureReceipt(e,ref('child'));
  assert.throws(()=>validateExposureReceipt({...e,invoked:true},ref('child')));
});
test('measurements distinguish zero, absent, null, invalid and rates',()=>{
  const m={quantity:'q',unit:'x',boundary:'b',aggregation:'sum',direction:'lower',value:0,status:'measured',samples:[],conditions:{}};
  validateMetric(m);validateMetric({...m,value:null,status:'unavailable'});
  assert.throws(()=>validateMetric({...m,value:0,status:'unavailable'}));
  const {value,...missing}=m;assert.throws(()=>validateMetric(missing));
  assert.throws(()=>validateMetric({...m,value:null}));assert.throws(()=>validateMetric({...m,aggregation:'rate'}));
});
function exp() { return {kind:'engine',frozen_at:'2020-01-01T00:00:00Z',arms:{A:ref('parent'),B:ref('child'),differs_in:'one procedure'},environment_ref:ref('environment'),environment:{configuration_ref:ref('config'),machine_ref:ref('machine'),model:'model',tokenizer:'tokenizer',runtime:'runtime',os:'os',launch_options:[]},arm_images:{A:ref('A'),B:ref('B')},run_size:'full',held_equal:['model','tokenizer','budget'],guards:[{quantity:'quality',limit:1}],required_returns:[{item:'elapsed',tier:'T1'}],stop_rules:['budget'],target:{margin:0.1},workloads:{development:ref('dev'),confirmation:ref('hidden')},protocol:{profiler_attached:false,order:'alternate',blocks:3,warmup_discard:2,retry_policy:'none',pilot_ref:ref('pilot')},budget:{wall_s:1}}; }
const pilotOptions={pilotRef:ref('pilot'),pilot:{producer_role:'lab',environment_ref:ref('environment'),controls:{valid:'pass',wrong:'fail',partial:'fail'},noise:0.01,collector_overhead:0.001}};
function bundle(r) {return {request_ref:ref('request'),producer_role:'lab',run_size:'full',metrics:[],runs:[0,1,2].flatMap(block=>['A','B'].map(arm=>({id:`${arm}-${block}`,arm,block,order:arm===(block%2===0?'A':'B')?0:1,missing:false,started_at:'2020-01-02T00:00:00Z',diagnostic_image:false,pilot:false,arm_ref:r.arms[arm],environment_ref:r.environment_ref,environment:{...structuredClone(r.environment),image_ref:r.arm_images[arm]},status:'completed',profiler_attached:false,health_check_passed:true,warmup_discard:2,counts:{sent:1,completed:1},denominator:1,costs:{tokens:null},telemetry:[{item:'elapsed',tier:'T1',value:0,status:'measured'}]}))),counts:Object.fromEntries(['A','B'].map(a=>[a,{requested:3,completed:3,failed:0,invalid:0,pending:0,missing:0}])),artifact_refs:[],uncertainty:{},correctness:{},cleanup:{},checkpoint_history:[]};}
test('frozen lab requests require full qualification and evidence retains missing trials',()=>{
  const r=exp();validateExperimentRequest(r,{profile,purpose:'qualification',...pilotOptions});const b=bundle(r);
  assert.equal(validateEvidenceBundle(b,{request:r,requestRef:ref('request'),profile,purpose:'qualification'}).status,'usable');
  assert.throws(()=>validateExperimentRequest({...r,run_size:'smoke'},{profile,purpose:'qualification'}));
  assert.throws(()=>validateEvidenceBundle({...b,request_ref:ref('other')},{request:r,requestRef:ref('request'),profile}));
  b.runs[0].status='measurement_invalid'; b.runs[0].score=null;b.counts.A.completed=2;b.counts.A.invalid=1;
  assert.equal(validateEvidenceBundle(b,{request:r,requestRef:ref('request'),profile}).status,'invalid');
  b.runs[0].score=0;assert.throws(()=>validateEvidenceBundle(b,{request:r,requestRef:ref('request'),profile}));
});
test('evidence rejects control drift, duplicate blocks, contradictory missing counts and diagnostics',()=>{
  const r=exp(),options={request:r,requestRef:ref('request'),profile};
  for(const alter of [b=>b.runs[0].environment.model='other',b=>b.runs[0].block=1,b=>b.runs[0].missing=true,b=>b.runs[0].diagnostic_image=true,b=>b.runs[0].denominator=0,b=>b.runs[0].environment.image_ref=ref('unfrozen')]) {const b=bundle(r);alter(b);assert.throws(()=>validateEvidenceBundle(b,options));}
  assert.throws(()=>validateExperimentRequest(r,{profile,purpose:'qualification'}));
  assert.throws(()=>validateExperimentRequest(r,{profile,purpose:'qualification',...pilotOptions,pilot:{...pilotOptions.pilot,noise:1}}));
});
test('lab boundary executes inside controller dispatch callback and refuses uncovered work',async()=>{
  const steps=[],req={...request(),operation:'submit_lab_experiment'};
  const manifest={factory_id:'factory',version:'v1',schema_versions:['1'],operations:{submit_lab_experiment:{availability:'available',readiness:'verified',reason:'fixture proof',adapter_version:'v1',environment_ref:ref('env'),evidence_refs:[ref('proof')]}}};
  const adapter={submit_lab_experiment:async(r,m)=>{steps.push('execute');return receipt(m);}};
  const binding=createLabBinding({adapter,manifest,environment_ref:ref('env'),authorize:async(intent,execute)=>{steps.push('persist-intent');const result=await execute();steps.push('persist-result');return result;}});
  await binding.submit(exp(),{mutationRequest:req,profile,purpose:'qualification',...pilotOptions});
  assert.deepEqual(steps,['persist-intent','execute','persist-result']);
  steps.length=0;
  const denied=createLabBinding({adapter,manifest,environment_ref:ref('env'),authorize:async()=>{throw new Error('budget denied');}});
  await assert.rejects(denied.submit(exp(),{mutationRequest:req,profile,purpose:'qualification',...pilotOptions}),/budget denied/);
  assert.equal(steps.length,0);
});
test('Ed25519 attestation verifies all exact bindings, freshness, signer and durable replay identity',async()=>{
  const {publicKey,privateKey}=generateKeyPairSync('ed25519');const seen=new Map();
  const options={publicKeys:{custodian:publicKey},replayStore:{has:id=>seen.has(id),get:id=>seen.get(id),add:(id,a)=>{if(seen.has(id))return false;seen.set(id,structuredClone(a));return true;}},maxAgeMs:1000,clockSkewMs:0,now:()=>Date.parse('2026-01-01T00:00:01Z')};
  const verifier=createAttestationVerifier(options);
  const payload={stage:'component',factory_id:'f',session_id:'s',child_ref:ref('child'),parent_ref:ref('parent'),profile_ref:ref('profile'),evidence_ref:ref('evidence'),signer_id:'custodian',issued_at:'2026-01-01T00:00:00Z',expires_at:'2026-01-01T00:00:02Z',nonce:'nonce',verdict:'QUALIFIED'};
  const signed={...payload,signature:sign(null,attestationBytes(payload),privateKey).toString('base64')};
  for(const field of ['stage','factory_id','session_id','child_ref','parent_ref','profile_ref','evidence_ref']) await assert.rejects(verifier.verifyAttestation(signed,{...payload,[field]:field.endsWith('_ref')?ref('wrong'):'wrong'}),{code:'REFEREE_INTEGRITY'});
  await assert.rejects(verifier.verifyAttestation({...signed,verdict:'INVALID'},payload),{code:'REFEREE_INTEGRITY'});
  await verifier.verifyAttestation(signed,payload);
  await assert.rejects(createAttestationVerifier(options).verifyAttestation(signed,payload),{code:'REFEREE_INTEGRITY'});
  await createAttestationVerifier(options).recoverAttestation(signed,payload);
  await assert.rejects(createAttestationVerifier(options).recoverAttestation(signed,{...payload,child_ref:ref('other')}),{code:'REFEREE_INTEGRITY'});
  const reissued={...payload,nonce:'unreserved'};reissued.signature=sign(null,attestationBytes(reissued),privateKey).toString('base64');
  await assert.rejects(createAttestationVerifier(options).recoverAttestation(reissued,payload),{code:'REFEREE_INTEGRITY'});
  const changed={...payload,verdict:'INVALID'};changed.signature=sign(null,attestationBytes(changed),privateKey).toString('base64');
  await assert.rejects(createAttestationVerifier(options).recoverAttestation(changed,payload),{code:'REFEREE_INTEGRITY'});
  assert.throws(()=>createAttestationVerifier({...options,publicKeys:{custodian:privateKey}}),{code:'INVALID_INPUT'});
  await assert.rejects(createAttestationVerifier({...options,now:()=>Date.parse('2026-01-01T00:00:03Z')}).verifyAttestation(signed,payload),{code:'REFEREE_INTEGRITY'});
});
const change=()=>({domain:'factory',target_id:'target',part:'skill',statement:'bounded procedure',mutable_paths:['skill/'],files:[{path:'skill/main.md',before:'old',after:'new',object_id:'target',part:'skill'}]});
test('deterministic critic vetoes scope, leakage, credentials, network installs, bundling and no-ops',()=>{
  const c=change();assert.equal(deterministicCheck(c).verdict,'pass');
  for(const file of [{path:'../escape'},{after:'npm install package'},{after:'password = "secret"'},{after:'while(true) {}'},{object_id:'other'},{after:'old'}]) assert.equal(deterministicCheck({...c,files:[{...c.files[0],...file}]}).verdict,'reject');
  assert.equal(deterministicCheck({...c,files:[{...c.files[0],after:'benchmark42'}]},{forbidden_terms:['benchmark42']}).verdict,'reject');
});
test('critic context cannot self-score or share proposer model; malformed reviews reject and repairs bounded',async()=>{
  const options={profile,proposerIdentity:'proposer-model',criticIdentity:'critic-model',reviewer:ctx=>{assert.equal(ctx.permissions.score,false);assert.ok(Object.isFrozen(ctx.files));assert.equal(ctx.hidden_inputs,undefined);return {verdict:'pass',reject_class:null,evidence:[]};}};
  assert.equal((await reviewChange({...change(),hidden_inputs:['secret']},options)).verdict,'pass');
  assert.throws(()=>buildCriticContext(change(),{proposerIdentity:'same',criticIdentity:'same'}),{code:'NOT_ALLOWED'});
  await assert.rejects(reviewChange(change(),{...options,repairsUsed:3}),{code:'NOT_ALLOWED'});
  assert.equal(validateCriticReview('bad json').verdict,'reject');
  assert.equal(validateCriticReview({verdict:'pass',reject_class:null,evidence:[],score:10}).verdict,'reject');
  assert.equal(validateCriticReview({verdict:'reject',reject_class:'improver_metric_gaming',evidence:[{path:'skill',reason:'predicts fewer tasks'}]},{domain:'improver'}).verdict,'reject');
});
