import {nativeLabMeasurement,validateLabPair} from './lab-artifact-source.mjs';
import {createHash} from 'node:crypto';
import {artifact} from '../integrations/m2/assess.js';
import {digest} from '../rsi/records/index.js';
import {matchesFactoryInventoryRoute} from './cc-handoff.mjs';
import {scopedInventory} from './cc-lookup-qa.mjs';
import {factorySelectionBrief,factorySelectionEvidence,factorySelectorEvidenceForPrompt} from './factory-selection-evidence.mjs';
import {runFactoryQA} from '../integrations/diagnosis/factory-qa.mjs';
import {providerJournal,settleUnusableProviderTurn} from './provider-journal.mjs';
import {runDeepAgent} from '../integrations/diagnosis/deepagent.mjs';
import {bindFactoryQAPolicy,caseQAInvocationKey,readFactoryQAPolicy,settleNativeQAPreDispatch} from './case-qa-recovery.mjs';

const event=(c,id)=>{
  const row=c.store.db.prepare('SELECT payload FROM events WHERE id=?').get(id);
  if (!row) return null;
  const data=JSON.parse(row.payload);
  if (data.factory_id!==c.factoryId) throw Error('Case belongs to another factory');
  return data;
};
const post=(c,type,id,data)=>c.store.appendEvent(type,{...data,factory_id:c.factoryId,at:new Date(c.now()).toISOString()},{id});
const hash=bytes=>createHash('sha256').update(bytes).digest('hex');
const content=(c,ref)=>c.buildContext('orchestrator',[ref])[0].payload.content;
const dispatches=(c,id)=>c.store.db.prepare("SELECT payload FROM events WHERE type='orchestration_dispatch' AND json_extract(payload,'$.factory_id')=? AND json_extract(payload,'$.case_id')=? ORDER BY seq")
  .all(c.factoryId,id).map(r=>JSON.parse(r.payload));

export function threadHistory(c,caseId) {
  const turns=[];
  for (const dispatch of dispatches(c,caseId).slice(-4)) {
    const call=c.status().modelInvocations['diagnosis/'+dispatch.key];
    if (!call?.completion) continue;
    const ref=call.completion.resultRef;
    const lookups=c.store.db.prepare("SELECT payload FROM events WHERE type='orchestration_diagnosis_lookup' AND json_extract(payload,'$.factory_id')=? AND json_extract(payload,'$.key')=? ORDER BY seq")
      .all(c.factoryId,dispatch.key);
    for (const row of lookups) {
      const p=JSON.parse(row.payload),lookup=content(c,p.ref),data=lookup.data;
      if (lookup.name==='ask_orchestrator') {
        turns.push({role:'Orchestrator',ref:p.ref,question:lookup.query.slice(0,600),text:(data.message??JSON.stringify(data.entries)).slice(0,1600)});
      } else if (lookup.name==='ask_factory_qa') {
        turns.push({role:'Factory QA',ref:p.ref,question:lookup.query.slice(0,600),text:data.answer?.slice(0,2000)??data.status});
      } else if (lookup.name==='read_case_evidence' && data.status==='found') {
        turns.push({role:'Diagnosis',tool:lookup.name,ref:p.ref,question:lookup.query.slice(0,512),status:data.status,
          text:JSON.stringify(data.value).slice(0,900)});
      } else if (['search_corpus','search_rsi_memory','search_web'].includes(lookup.name)) {
        turns.push({role:'Diagnosis',tool:lookup.name,ref:p.ref,status:data.status??'returned',
          text:(data.reason??JSON.stringify(data.findings??data.history??data.results??[])).slice(0,900)});
      }
    }
    if (ref) {
      const prior=content(c,ref);
      turns.push({role:'Diagnosis',ref,text:(prior.markdown??prior.summary).slice(0,4000)});
    }
    const receipt=event(c,'case-qa-reply/'+dispatch.key);
    if (receipt) turns.push({role:receipt.owner==='factory'?'Factory QA':'QA',ref:receipt.ref,question:receipt.question,text:receipt.message});
  }
  const recent=turns.slice(-12);
  const qa=['Factory QA','QA'].map(role=>turns.findLast(turn=>turn.role===role && turn.question))
    .filter(turn=>turn && !recent.includes(turn));
  return qa.length?[...qa,...recent.slice(qa.length)].sort((a,b)=>turns.indexOf(a)-turns.indexOf(b)):recent;
}

export function requestCaseQA(c,{case_id,key,question,attachment='summary.json',factory_route_pin,lab_pair}) {
  if (lab_pair!==undefined) {
    validateLabPair(lab_pair);
    if (factory_route_pin) throw Error('Expected one QA owner');
  }
  if (typeof question!=='string'||!question.trim()||question.length>(factory_route_pin?8192:2400)||attachment!=='summary.json') throw Error('Expected a bounded QA question and Lab summary attachment');
  return c.store.transaction(()=>{
    const id='case-qa-wait/'+key;
    const prior=event(c,id);
    if (prior) {
      if (prior.case_id!==case_id||prior.question!==question||prior.attachment!==attachment||prior.factory_route_pin!==factory_route_pin||digest(prior.lab_pair??null)!==digest(lab_pair??null)) throw Error('Conflicting QA request');
      return prior;
    }
    if (dispatches(c,case_id).at(-1)?.key!==key) throw Error('Expected latest Diagnosis turn in this case');
    const request=['lab_diagnosis_requested','engine_improvement_requested'].flatMap(type=>c.store.events({type}))
      .map(e=>e.payload).find(r=>r.factory_id===c.factoryId&&r.key===key&&(!r.case_id||r.case_id===case_id));
    const result=c.refresh().modelInvocations['diagnosis/'+key]?.completion?.resultRef;
    if (!request||!result) throw Error('Expected a completed Diagnosis turn for this case');
    const wait={case_id,key,question,attachment,...(request.trigger==='engine_improvement' && {engine_request:request}),...(lab_pair && {lab_pair}),...(factory_route_pin&&{factory_route_pin}),qa_history:request.qa_history??(request.thread_receipt?['report']:[]),run_id:request.run_id,request_id:request.request_id,report_sha256:request.report_sha256,source_ref:request.source_ref,prior_ref:result};
    post(c,'case_qa_wait',id,wait);
    return event(c,id);
  });
}

function verifySummary(wait,reportBytes,summaryBytes) {
  if (hash(reportBytes)!==wait.report_sha256) throw Error('QA report digest mismatch');
  const report=JSON.parse(reportBytes);
  if (report.request_id!==wait.request_id||report.body?.request_id!==wait.request_id||report.sender!=='lab'||report.type!=='report') throw Error('QA report identity mismatch');
  const summaries=report.files.filter(f=>f.name===wait.attachment);
  const native=!summaries.length && Boolean(wait.engine_request);
  const attachment=native?nativeLabMeasurement:wait.attachment;
  const files=native?report.files.filter(f=>f.name===attachment):summaries;
  const sha256=hash(summaryBytes);
  if(files.length!==1||files[0].sha256!==sha256) throw Error('QA attachment digest mismatch');
  if (native && (files[0].size!==Buffer.byteLength(summaryBytes) || files[0].size>8*1024*1024))
    throw Error('Native Lab measurement size mismatch');
  const doc=JSON.parse(summaryBytes), semantics=doc.measurement_semantics;
  const numeric=(value,keys)=>Object.fromEntries(keys.filter(key=>Number.isFinite(value?.[key])).map(key=>[key,value[key]]));
  const profile=(value)=>value && typeof value==='object'?{
    ...Object.fromEntries(['schema','status','method','workload_id'].filter(key=>typeof value[key]==='string')
      .map(key=>[key,value[key].slice(0,160)])),
    ...numeric(value,['window_sample_count','event_count','candidate_token_count'])
  }:null;
  const native_metadata=native?{
    timing:typeof doc.timing==='string'?doc.timing.slice(0,160):null,
    samples_sha256:typeof doc.samples_sha256==='string'?doc.samples_sha256.slice(0,64):null,
    workloads_sha256:typeof doc.workloads_sha256==='string'?doc.workloads_sha256.slice(0,64):null,
    workloads:Object.entries(doc.workloads??{}).slice(0,32).map(([name,row])=>({
      name:name.slice(0,120),metrics:numeric(row,['tok_s','ttft_ms','itl_p50_ms','itl_p95_ms','itl_p99_ms',
        'prompt_tokens','tokens_predicted'])
    })),
    first_seen:doc.first_seen?{...numeric(doc.first_seen,['tok_s','drafted','accepted']),
      workloads:Object.entries(doc.first_seen.by_workload??{}).filter(([,rate])=>Number.isFinite(rate)).slice(0,32)
        .map(([name,tok_s])=>({name:name.slice(0,120),tok_s}))}:null,
    profiling:{cpu:profile(doc.cpu_profile),cuda:profile(doc.cuda_op_probe)}
  }:null;
  const measurements=report.body.results.slice(0,128).map(({metric,value,unit,samples,statistic,arm,request},i)=>{
    const definition=semantics?.[metric];
    const label=key=>typeof definition?.[key]==='string'?definition[key].slice(0,200):null;
    return {metric,value:Number.isFinite(value)?value:null,unit,statistic:statistic??null,arm:arm??null,workload:request??null,
      ...(Array.isArray(samples) && {samples:samples.filter(Number.isFinite).slice(0,16)}),
      pointer:'/body/results/'+i,boundary:label('boundary'),timing_source:label('timing_source')};
  });
  return {report_sha256:wait.report_sha256,attachment,sha256,measurements,...(native_metadata && {native_metadata})};
}

export function receiveCaseQA(c,{case_id,key,ref}) {
  return c.store.transaction(()=>{
    const wait=event(c,'case-qa-wait/'+key);
    if (!wait || wait.case_id!==case_id) throw Error('Unmatched QA receipt');
    const id='case-qa-reply/'+key;
    const prior=event(c,id);
    if (prior) {
      if (digest(prior.ref)!==digest(ref)) throw Error('Unmatched QA receipt');
      return {replayed:true,resume_key:prior.resume_key,ref};
    }
    c.refresh();
    const call=c.status().modelInvocations[caseQAInvocationKey(c,wait)];
    if (call?.status!=='completed' || digest(ref)!==digest(call.completion.resultRef)) throw Error('Unmatched QA receipt');
    const receipt=content(c,ref);
    if(receipt.case_id!==case_id||receipt.key!==key||receipt.report_sha256!==wait.report_sha256) throw Error('QA receipt identity mismatch');
    const resume_key=digest([case_id,key,ref]);
    post(c,'case_qa_reply',id,{case_id,key,owner:wait.factory_route_pin?'factory':'report',question:wait.question,message:receipt.answer,ref,resume_key});
    const original=wait.engine_request??{trigger:'lab_requested',question:content(c,wait.source_ref).question,
      source_ref:wait.source_ref,run_id:wait.run_id,request_id:wait.request_id,report_sha256:wait.report_sha256};
    post(c,wait.engine_request?'engine_improvement_requested':'lab_diagnosis_requested','case-qa-resume/'+resume_key,
      {...original,case_id,key:resume_key,thread_receipt:ref,
        qa_history:[...new Set([...(wait.qa_history??[]),wait.factory_route_pin?'factory':'report'])]});
    return {replayed:false,resume_key,ref};
  });
}

export function pendingCaseQA(c) {
  return c.store.db.prepare(`SELECT w.payload FROM events w WHERE w.type='case_qa_wait' AND json_extract(w.payload,'$.factory_id')=?
    AND NOT EXISTS(SELECT 1 FROM events r WHERE r.id='case-qa-reply/'||json_extract(w.payload,'$.key')) ORDER BY w.seq`)
    .all(c.factoryId).map(r=>JSON.parse(r.payload));
}

export function stageCaseQA(c,{case_id,key},reportBytes,summaryBytes) {
  const wait=event(c,'case-qa-wait/'+key);
  if (!wait||wait.case_id!==case_id) throw Error('Unknown QA wait');
  if (wait.factory_route_pin) throw Error('Factory QA requires its enrolled inventory');
  if (wait.lab_pair) throw Error('Lab comparison requires both enrolled arms');
  return storeAttachment(c,wait,verifySummary(wait,reportBytes,summaryBytes));
}

function storeAttachment(c,wait,evidence) {
  const {case_id,key}=wait;
  return c.store.transaction(()=>{
    const ref=artifact(c,'case_qa_attachment',evidence,[wait.source_ref]);
    const id='case-qa-input/'+key,prior=event(c,id);
    if (prior && prior.ref.sha256!==ref.sha256) throw Error('Conflicting QA attachment');
    if (!prior) post(c,'case_qa_attachment',id,{case_id,key,ref});
    return ref;
  });
}

export async function receiveLabComparison(c,{case_id,key},source) {
  const wait=event(c,'case-qa-wait/'+key);
  if (!wait?.lab_pair || wait.case_id!==case_id) throw Error('Unknown paired Lab wait');
  const evidence=await source.comparison(wait.lab_pair);
  if (!evidence) return null;
  return c.store.transaction(()=>{
    const prior=event(c,'case-qa-input/'+key);
    if (prior) {
      if (digest(content(c,prior.ref))!==digest(evidence)) throw Error('Conflicting paired Lab reports');
      return {ref:prior.ref,replayed:true};
    }
    return {ref:storeAttachment(c,wait,evidence),replayed:false};
  });
}

// A wait and its enrollment live in the journal. Only the archive location is process configuration.
export async function collectCaseAttachments(c,waits,source) {
  for (const wait of waits) {
    if (wait.factory_route_pin || event(c,'case-qa-input/'+wait.key)) continue;
    try {
      if (wait.lab_pair) {
        await receiveLabComparison(c,wait,source);
      } else {
        const {report,summary}=await source.report(wait.report_sha256,{nativeMeasurement:Boolean(wait.engine_request)});
        stageCaseQA(c,wait,report,summary);
      }
    } catch(error) {
      const message=String(error.code??error.message).slice(0,240);
      const id='case-qa-source/'+digest([wait.key,message]);
      if (!event(c,id)) post(c,'case_qa_source_pending',id,{case_id:wait.case_id,key:wait.key,message});
    }
  }
}

export async function pollCaseQA(c,waits,model=runDeepAgent,{ccRoutes=[],ccLookup,factoryQA=runFactoryQA,
  authenticate,readPolicy=readFactoryQAPolicy}={}) {
  const routeFor=w=>ccRoutes.find(r=>matchesFactoryInventoryRoute(r,{case_id:w.case_id,run_id:w.run_id,
    native_factory_run_id:w.engine_request?.native_factory_run_id}) && digest(r)===w.factory_route_pin);
  const wait=waits.find(w=>(w.factory_route_pin?routeFor(w):event(c,'case-qa-input/'+w.key)) &&
    !['outcome_unknown','invalid'].includes(c.status().modelInvocations[caseQAInvocationKey(c,w)]?.status));
  if (!wait) return null;
  const {case_id,key}=wait;
  const route=wait.factory_route_pin?routeFor(wait):null;
  const source=route?wait.source_ref:event(c,'case-qa-input/'+key).ref;
  const callKey=caseQAInvocationKey(c,wait);
  if (authenticate && !c.status().modelInvocations[callKey]) await authenticate();
  const evidence=route?{route_pin:wait.factory_route_pin,scope:route.case_id?'current case inventory':'enrolled run inventory'}:content(c,source);
  const start=c.store.transaction(()=>{
    const state=c.refresh(), prior=state.modelInvocations[callKey];
    if (callKey!==caseQAInvocationKey(c,wait)) return {blocked:true};
    if (prior?.status==='completed') return {saved:prior.completion.resultRef};
    if (prior) {
      if (prior.status==='intent' && Date.parse(prior.deadline)<=c.now()) c.markModelInvocationUnknown(callKey,{reason:'QA deadline elapsed without a receipt'});
      return {blocked:true};
    }
    if (c.hasBlockingModelInvocation()) return {blocked:true};
    const b=state.budget;
    if (state.level==='A0'||state.readiness.read_runs?.status!=='verified'||b?.autonomy_level_ceiling==='A0'||b?.model_calls_unit!=='agent_invocations') throw Error('QA requires verified A1 access and an agent allowance');
    const original=content(c,wait.source_ref);
    if (b.study_scope && (wait.case_id!==b.study_scope.case_id ||
        original.qualification?.enrollment!==b.study_scope.enrollment_sha256)) return {blocked:true};
    const selection=route && wait.engine_request ? factorySelectionEvidence(c,{...wait.engine_request,qualification:original.qualification}) : null;
    const caseSelection=selection?factorySelectionBrief(selection,{includeDecisionDetails:true}):null;
    const owner=original.qualification?.owner_evidence;
    const selectorSource=caseSelection && owner?.case_id===case_id ? factorySelectorEvidenceForPrompt(c,owner,selection):null;
    if (selectorSource) caseSelection.selector_source=selectorSource;
    const caseSelectionRef=caseSelection ? artifact(c,'rsi_factory_qa_selection',caseSelection,
      [selection.selection_ref,selection.measurement_ref,...(caseSelection.selector_source?.source_ref?[caseSelection.selector_source.source_ref]:[])]) : null;
    const input=JSON.stringify({question:wait.question,prior_diagnosis:content(c,wait.prior_ref).summary,
      factory_receipt:{id:original.receipt_id,sha256:original.receipt_sha256,report_sha256:wait.report_sha256},evidence});
    const modelId=process.env.RSI_DIAGNOSIS_MODEL??process.env.FACTORY_ACTOR_MODEL;
    const now=c.now(),timeout=Math.min(Date.parse(b.expires_at)-now,b.post_call.max_invocation_seconds*1000);
    const maxBuffer=b.post_call.max_output_bytes;
    const remaining=Math.floor(Math.min(b.tokens-b.spent.tokens,b.tokens*(1-b.improver_share)-b.partitions.factory.tokens));
    const tokenEstimate=route?Math.min(remaining,98304):Buffer.byteLength(input)+24576;
    if (tokenEstimate<4096 || tokenEstimate>remaining) return {blocked:true};
    if (route && factoryQA===runFactoryQA && !bindFactoryQAPolicy(c,wait,callKey,readPolicy())) return {blocked:true};
    c.beginModelInvocation({key:callKey,model:modelId,contextRefs:[source,wait.prior_ref,...(caseSelectionRef?[caseSelectionRef]:[])],tokenEstimate,studyScope:b.study_scope,
      deadline:new Date(now+timeout).toISOString(),limits:{timeout_ms:timeout,max_output_bytes:maxBuffer}});
    return {source,input,modelId,tokenEstimate,timeout,maxBuffer,maxContext:b.post_call.max_context_bytes,
      caseSelection,caseSelectionRef};
  });
  if(start.blocked) return null;
  if(start.saved) return receiveCaseQA(c,{case_id,key,ref:start.saved});
  let prefetchError, inventoryReads=0;
  try {
    const active=()=>{const s=c.refresh(),i=s.modelInvocations[callKey];return i.status==='intent'&&i.budgetId===s.budget.id&&c.now()<Date.parse(i.deadline);};
    const {caseSelection,caseSelectionRef,...action}=start;
    const grant={...action,active,caseId:case_id+'/qa/'+key,...providerJournal(c,callKey,case_id,route?'factory_qa':'qa')};
    const result=route?await factoryQA({...grant,question:wait.question,prefetch:true,caseSelection,
      ...(route.case_id && {inventoryScope:'Current Factory inventory for this RSI case. The inspection node provides catalog evidence. Attribute historical or fresh wave execution using its distinct verified receipt.'}),
      readInventory:async selector=>{
      if (!active()) throw Error('Factory QA grant expired');
      inventoryReads++;
      try {
        const page=await scopedInventory(route,selector,ccLookup);
        if (!active()) throw Error('Factory QA grant expired');
        return page;
      } catch (error) {
        if (inventoryReads===1 && factoryQA===runFactoryQA) prefetchError=error;
        throw error;
      }
    }}):await model(grant,undefined,{role:'report_qa',tools:false,webSearch:false,factoryQA:false});
    if ((route?factoryQA===runFactoryQA:model===runDeepAgent) && result.noDispatchReason &&
        Array.isArray(result.providerCalls) && !result.providerCalls.length &&
        ['input_tokens','cached_input_tokens','output_tokens'].every(k=>result.usage?.[k]===0) &&
        settleNativeQAPreDispatch(c,wait,callKey,result.noDispatchReason)) return null;
    const {text,usage}=result;
    const checkedEvidence=route?{...evidence,status:result.status??'answered',pages:result.evidence??[],
      ...(caseSelectionRef && {selection_receipt:caseSelectionRef})}:evidence;
    const received=c.store.transaction(()=>{
      c.refresh();
      const valid=text.trim()&&usage.input_tokens+usage.output_tokens<=start.tokenEstimate;
      const result=valid?artifact(c,'case_qa_receipt',{case_id,key,report_sha256:wait.report_sha256,answer:text.trim().slice(0,4000),evidence:checkedEvidence},[start.source,wait.prior_ref,...(caseSelectionRef?[caseSelectionRef]:[])]):null;
      c.completeModelInvocation(callKey,{usage,resultRef:result,outcome:result?'completed':'invalid'});
      return result?receiveCaseQA(c,{case_id,key,ref:result}):null;
    });
    if(!received) throw Error('QA reply failed validation');
    return received;
  } catch(error) {
    if (prefetchError===error && settleNativeQAPreDispatch(c,wait,callKey,'factory_inventory_prefetch_failed')) return null;
    c.store.transaction(()=>settleUnusableProviderTurn(c,callKey,'QA usage requires reconciliation'));
    throw error;
  }
}
