import {artifact} from '../integrations/m2/assess.js';
import {measuredMetric,opportunityMetric} from '../integrations/m2/ttft.js';
import {digest} from '../rsi/records/index.js';

const hash=value=>typeof value==='string' && /^[a-f0-9]{64}$/.test(value);
const scopeFor=(lineage,evidence)=>digest([lineage.source_id,evidence.engine_id??null,evidence.release_digest??null,
  evidence.contract_sha256??null,evidence.profile??null,evidence.setup?.profile??null,evidence.lab??null]);
const includesInput=(evidence,input)=>{
  const rows=input.metric?evidence.results:evidence.checks.filter(check=>['pass','fail'].includes(check.verdict));
  return rows.some(row=>row.test_id===input.test_id &&
    (input.arm==null || row.arm===input.arm || (!input.metric && row.arm==null)) &&
    (input.workload===undefined || (row.workload??null)===input.workload) &&
    (input.metric?row.metric===input.metric:row.check===input.check));
};
const requestKey=(c,lineage)=>digest(['engine-improvement/1',c.factoryId,lineage.source_id,lineage.run_id,lineage.request_id,lineage.report_sha256]);
const events=(c,type)=>c.store.events({type}).filter(event=>event.payload.factory_id===c.factoryId);
const read=(c,id)=>{
  const row=c.store.db.prepare('SELECT payload FROM events WHERE id=?').get(id);
  return row && JSON.parse(row.payload);
};

export const isEngineImprovement=request=>request.trigger==='engine_improvement';

export function inspectEngineReport(request,profiles=[]) {
  const {report,comparison_plan:plan}=request;
  if (!hash(request.admitted_release_digest)) return null;
  const engines=new Set(Object.values(request.arms).map(arm=>arm.identity?.engine_id).filter(hash));
  const engineId=request.engine_id??(engines.size===1?[...engines][0]:null);
  const subjects=Object.fromEntries(Object.entries(request.arms).filter(([,arm])=>!engineId || arm.identity?.engine_id===engineId));
  const relevantTests=plan.tests.filter(test=>test.arms.some(arm=>Object.hasOwn(subjects,arm)));
  const tests=new Map(relevantTests.map(test=>[test.id,test]));
  const nativeMetric=row=>{
    const samples=(row.samples??[]).filter(Number.isFinite);
    if (Number.isFinite(row.value)) return {value:row.value};
    if (samples.length===1) return {value:samples[0]};
    if (samples.length && row.statistic==='median') {
      samples.sort((a,b)=>a-b);
      const middle=Math.floor(samples.length/2);
      return {value:samples.length%2?samples[middle]:(samples[middle-1]+samples[middle])/2};
    }
    return samples.length?{value:null,samples:samples.slice(0,16)}:null;
  };
  const results=report.results.flatMap(row=>{
    const test=tests.get(row.test_id);
    const semantics=opportunityMetric(row.metric,row.unit);
    const declared=plan.metrics?.[row.metric];
    if (!test?.measure?.includes(row.metric) || !test.arms.includes(row.arm) || !Object.hasOwn(subjects,row.arm) ||
        (test.requests?.length && !test.requests.includes(row.request)) ||
        (declared && (declared.unit!==row.unit || (semantics && declared.better!==semantics.direction)))) return [];
    try {
      // A native mean is useful for diagnosis. Never label it as the median
      // required by the separate opportunity gate.
      const mean=semantics && row.statistic==='mean' && Number.isFinite(row.value) &&
        row.value>0 && !row.samples?.length;
      const measured=mean ? {value:row.value,direction:semantics.direction,aggregation:'mean'} :
        semantics ? {value:measuredMetric(row,semantics,{},row.metric).value,
        direction:semantics.direction,aggregation:semantics.aggregation} : nativeMetric(row);
      if (!measured) return [];
      return [{test_id:row.test_id,arm:row.arm,workload:row.request??null,metric:row.metric,unit:row.unit,
        pointer:row.report_pointer,...measured}];
    } catch { return []; }
  }).slice(0,48);
  const checks=report.checks.flatMap((row,index)=>{
    const test=tests.get(row.test_id);
    if (!test || test.check!==row.check || (row.arm!=null && (!test.arms.includes(row.arm) || !Object.hasOwn(subjects,row.arm)))) return [];
    return [{test_id:row.test_id,arm:row.arm??null,check:row.check,verdict:row.verdict,pointer:'/body/checks/'+index}];
  }).slice(0,32);
  const measuredChecks=checks.filter(row=>['pass','fail'].includes(row.verdict));
  const nextTest=results.length || measuredChecks.length ? null :
    relevantTests.find(test=>test.measure?.includes(plan.primary)) ??
      relevantTests.find(test=>test.measure?.length || test.check);
  const metric=nextTest?.measure?.includes(plan.primary)?plan.primary:nextTest?.measure?.[0];
  const missing_input=nextTest?{test_id:nextTest.id,arm:nextTest.arms.find(arm=>Object.hasOwn(subjects,arm)),
    ...(metric?{metric,...(nextTest.requests?.length && {workload:nextTest.requests[0]})}:{check:nextTest.check})}:null;
  if (!results.length && !measuredChecks.length && !missing_input) return null;
  const attached=profiles.filter(row=>row.context?.parent_sha256===report.artifact.sha256 &&
    row.context?.candidate_id===request.candidate_id).slice(0,3);
  return {engine_id:engineId,native_factory_run_id:request.native_factory_run_id??null,
    candidate_id:request.candidate_id??null,contract_sha256:request.contract_sha256,
    release_digest:request.admitted_release_digest,compiled_delivery:request.compiled_delivery??false,lab:report.lab,profile:request.lab_profile??null,
    setup:report.setup??null,subjects,outcome:report.outcome,verdict:request.report_verdict??null,
    results,checks,missing_input,not_run:report.not_run.slice(0,32),kernel_profiles:attached};
}

function retain(c,lineage,evidence,case_id,previous) {
  const key=requestKey(c,lineage);
  const id='engine-improvement/'+key;
  const known=read(c,id);
  if (known) return known.case_id;
  const refs=previous?[previous]:[];
  const source_ref=artifact(c,'rsi_engine_observation',{...lineage,...evidence},refs);
  const missing_input=evidence.missing_input??null;
  const symptom=missing_input ? 'Obtain '+(missing_input.metric??missing_input.check)+' evidence from '+missing_input.test_id :
    'Investigate improvements to the measured inference engine';
  const scope=scopeFor(lineage,evidence);
  const request={...lineage,key,case_id:case_id??digest([c.factoryId,lineage.run_id,key]),factory_id:c.factoryId,scope,missing_input,
    at:new Date(c.now()).toISOString(),trigger:'engine_improvement',source_ref,symptom,
    engine_id:evidence.engine_id??null,native_factory_run_id:evidence.native_factory_run_id??null,
    compiled_delivery:evidence.compiled_delivery??false};
  c.store.appendEvent('engine_improvement_requested',request,{id});
  return request.case_id;
}

export function retainEngineImprovement(c,lineage,evidence) {
  const known=read(c,'engine-improvement/'+requestKey(c,lineage));
  if (known) return known.case_id;
  const legacy=events(c,'signal_diagnosis_requested').find(({payload})=>payload.trigger==='single_arm' &&
    payload.run_id===lineage.run_id && payload.request_id===lineage.request_id && payload.report_sha256===lineage.report_sha256);
  const scope=scopeFor(lineage,evidence);
  if (evidence.missing_input && !legacy) {
    const id='engine-case-linked/'+digest([c.factoryId,lineage.source_id,lineage.run_id,lineage.request_id,lineage.report_sha256]);
    const linked=read(c,id);
    if (linked) return linked.case_id;
    const cases=c.store.db.prepare(`SELECT payload FROM events AS e WHERE type='engine_improvement_requested'
      AND json_extract(payload,'$.factory_id')=? AND json_extract(payload,'$.scope')=?
      AND NOT EXISTS(SELECT 1 FROM events d WHERE d.id='orchestration-skip/'||json_extract(e.payload,'$.key'))
      ORDER BY seq DESC`).all(c.factoryId,scope).map(row=>JSON.parse(row.payload));
    const compatible=cases.find(item=>!item.missing_input && item.report_sha256!==lineage.report_sha256 &&
      includesInput(c.store.resolve(item.source_ref).payload.content,evidence.missing_input));
    const pending=cases.find(item=>item.missing_input &&
      digest(item.missing_input)===digest(evidence.missing_input) && !read(c,'engine-input-received/'+item.key));
    const related=compatible??pending;
    if (related) {
      c.store.appendEvent('engine_case_linked',{factory_id:c.factoryId,...lineage,case_id:related.case_id,
        at:new Date(c.now()).toISOString()},{id});
      return related.case_id;
    }
  }
  if (!evidence.missing_input) {
    const waits=c.store.db.prepare(`SELECT payload FROM events AS e WHERE type='engine_improvement_requested'
      AND json_extract(payload,'$.factory_id')=? AND json_extract(payload,'$.scope')=?
      AND json_type(payload,'$.missing_input')='object' AND NOT EXISTS(SELECT 1 FROM events d
        WHERE d.id IN ('engine-input-received/'||json_extract(e.payload,'$.key'),
          'orchestration-skip/'||json_extract(e.payload,'$.key'))) ORDER BY seq`).all(c.factoryId,scope);
    const waiting=waits.map(row=>JSON.parse(row.payload)).find(wait=>{
      return wait.report_sha256!==lineage.report_sha256 && wait.request_id!==lineage.request_id &&
        includesInput(evidence,wait.missing_input);
    });
    if (waiting) {
      const caseId=retain(c,lineage,evidence,waiting.case_id,waiting.source_ref);
      c.store.appendEvent('engine_input_received',{factory_id:c.factoryId,case_id:caseId,report_sha256:lineage.report_sha256,
        receipt_sha256:lineage.receipt_sha256,at:new Date(c.now()).toISOString()},{id:'engine-input-received/'+waiting.key});
      return caseId;
    }
  }
  return retain(c,lineage,evidence,legacy?.payload.case_id,legacy?.payload.source_ref);
}

export function pendingEngineInputs(c) {
  return c.store.db.prepare(`SELECT payload FROM events AS e WHERE type='engine_input_requested'
    AND json_extract(payload,'$.factory_id')=? AND coalesce(json_extract(payload,'$.compiled_delivery'),0)=0
    AND NOT EXISTS(SELECT 1 FROM events d WHERE d.id IN ('engine-input-posted/'||json_extract(e.payload,'$.key'),
      'engine-input-received/'||json_extract(e.payload,'$.key'))) ORDER BY seq LIMIT 4`).all(c.factoryId)
    .map(row=>JSON.parse(row.payload));
}

export function requestEngineInput(c,request) {
  const {test_id,metric,check,arm,workload}=request.missing_input;
  const advisory='Please provide a verified Lab '+(metric?'measurement of '+metric:'result for '+check)+
    ' for test '+test_id+(arm?' on arm '+arm:'')+(workload?' for workload '+workload:'')+
    ' on the same sealed inference engine and Lab profile. Case '+request.case_id+'.';
  c.store.appendEvent('engine_input_requested',{...request,advisory,at:new Date(c.now()).toISOString()},
    {id:'engine-input-request/'+request.key});
}

export function confirmEngineInput(c,request,receipt) {
  const id='engine-input-posted/'+request.key;
  c.store.transaction(()=>{
    if (!read(c,id)) c.store.appendEvent('engine_input_posted',{factory_id:c.factoryId,case_id:request.case_id,
      receipt,at:new Date(c.now()).toISOString()},{id});
  });
}

// Historical cases remain in the journal; revive outstanding waits using the already verified observation.
export function migrateLegacyEngineCases(c) {
  const legacy=c.store.db.prepare(`SELECT payload FROM events AS e WHERE type='signal_diagnosis_requested'
    AND json_extract(payload,'$.factory_id')=? AND json_extract(payload,'$.trigger')='single_arm'
    AND NOT EXISTS(SELECT 1 FROM events m WHERE m.id='engine-improvement-migrated/'||json_extract(e.payload,'$.case_id'))`)
    .all(c.factoryId).map(row=>({payload:JSON.parse(row.payload)}));
  for (const {payload:request} of legacy) {
    if (read(c,'signal-complete/'+request.case_id) || read(c,'orchestration-skip/'+request.key)) continue;
    const cell=c.store.resolve(request.source_ref).payload.content;
    if (!hash(cell.report_sha256) || !Number.isFinite(cell.value) || !cell.pointer) continue;
    const {source_id,run_id,request_id,report_sha256}=cell;
    retain(c,{source_id,run_id,request_id,report_sha256,receipt_sha256:cell.receipt_sha256??null,
      receipt_id:cell.receipt_id??null},{engine_id:cell.subject?.engine_id??null,release_digest:cell.release_digest??null,
      profile:cell.profile,setup:cell.setup??null,outcome:'completed',checks:[],results:[{
        test_id:cell.test_id,arm:cell.arm,workload:cell.workload,metric:cell.metric,unit:cell.unit,value:cell.value,pointer:cell.pointer
      }]},request.case_id,request.source_ref);
    c.store.appendEvent('engine_improvement_migrated',{factory_id:c.factoryId,case_id:request.case_id},
      {id:'engine-improvement-migrated/'+request.case_id});
  }
}

export function engineImprovementStatus(c,caseId,authority,reportSha=null) {
  const row=c.store.db.prepare(`SELECT payload FROM events WHERE type='engine_improvement_requested'
    AND json_extract(payload,'$.factory_id')=? AND json_extract(payload,'$.case_id')=?
    AND (? IS NULL OR json_extract(payload,'$.report_sha256')=?) ORDER BY seq DESC LIMIT 1`).get(c.factoryId,caseId,reportSha,reportSha);
  if (!row) return {};
  const request=JSON.parse(row.payload);
  const ready=read(c,'engine-improvement-result/'+request.key);
  const dispatched=c.status().modelInvocations?.['diagnosis/'+request.key];
  const skipped=read(c,'orchestration-skip/'+request.key);
  let improvement_status=skipped?'declined':'queued';
  const input=read(c,'engine-input-request/'+request.key);
  if (input) return {engine_id:request.engine_id,improvement_status:read(c,'engine-input-posted/'+request.key)?
    'awaiting_lab_evidence':'awaiting_engine_evidence',evidence_request:{...request.missing_input,request:input.advisory,
      next_actor:input.compiled_delivery || authority?.labConfigured===false?'Factory operator':'Lab Manager'}};
  if (ready) {
    const repair=c.store.db.prepare(`SELECT payload FROM events WHERE type='orchestration_repair_case'
      AND json_extract(payload,'$.factory_id')=? AND json_extract(payload,'$.case_id')=? ORDER BY seq DESC LIMIT 1`).get(c.factoryId,caseId);
    const next=repair?JSON.parse(repair.payload).next:null;
    return {engine_id:request.engine_id,improvement_status:next??'proposed',
      improvement_proposal:ready.proposal,improvement_ref:ready.ref};
  }
  if (dispatched?.status==='invalid' || dispatched?.status==='outcome_unknown') improvement_status='needs_review';
  else if (dispatched?.status==='intent') improvement_status='diagnosing';
  else if (!skipped && authority) {
    if (!authority.allowance) improvement_status='awaiting_allowance';
    else if (authority.manual) {
      const proposal=events(c,'orchestration_proposal').findLast(({payload})=>payload.key===request.key)?.payload;
      if (proposal?.mode==='Manual' && !read(c,'orchestration-approve/'+proposal.approval)) improvement_status='awaiting_operator';
    }
  }
  return {engine_id:request.engine_id,improvement_status,
    evidence_request:request.missing_input?{...request.missing_input,next_actor:'Factory operator'}:null};
}

export function recentEngineProposals(c,request) {
  if (!request.engine_id) return [];
  return c.store.db.prepare(`SELECT payload FROM events WHERE type='engine_improvement_proposed'
    AND json_extract(payload,'$.factory_id')=? AND json_extract(payload,'$.engine_id')=?
    AND json_extract(payload,'$.report_sha256')!=? ORDER BY seq DESC LIMIT 3`)
    .all(c.factoryId,request.engine_id,request.report_sha256).map(row=>{
      const {proposal}=JSON.parse(row.payload);
      return {report_sha256:proposal.report_sha256,change:proposal.change,evaluation:proposal.evaluation};
    });
}
