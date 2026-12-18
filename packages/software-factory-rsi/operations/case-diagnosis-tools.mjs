import {createRecord,digest} from '../rsi/records/index.js';
import {lookupSymptom} from '../integrations/diagnosis/index.js';
import {searchWeb,webSearchEnabled} from '../integrations/diagnosis/web-search.mjs';
import {scopedInventory} from './cc-lookup-qa.mjs';
import {factorySelectionBrief} from './factory-selection-evidence.mjs';
import {clarifyCase} from './case-evidence-brief.mjs';
import {providerJournal} from './provider-journal.mjs';
import {repairHistory} from './repair-cases.mjs';
import {engineCaseMemory,engineMemoryBrief} from './engine-case-memory.mjs';

// Prefer recent entries when two records match the same number of query terms.
function matchingRows(entries,query,limit) {
  if (!query) return entries.slice(-limit);
  const terms=[...new Set(query.toLowerCase().match(/[a-z0-9_-]{3,}/g)??[])];
  return entries.toReversed().map(row=>{
    const body=JSON.stringify(row).toLowerCase();
    return {row,score:terms.filter(term=>body.includes(term)).length};
  }).sort((a,b)=>b.score-a.score).slice(0,limit).map(item=>item.row);
}

export function targetMemory(c,target,query) {
  return target?matchingRows(c.readMemory('orchestrator',{targetName:target}),query,3).map(entry=>({
    id:entry.id,rootCause:entry.rootCause.slice(0,500),status:entry.status,target:entry.target,
    attempts:entry.attempts.slice(-2).map(a=>({id:a.id,change:a.change.slice(0,300),current:a.current,
      outcomes:a.outcomes.slice(-1).map(o=>({verdict:o.verdict,current:o.current,refs:o.source_refs}))}))})):undefined;
}

function readEvidencePointer(record,pointer) {
  if (!pointer) return record;
  if (!pointer.startsWith('/') || /~(?![01])/.test(pointer)) return {status:'invalid_pointer'};
  let node=record;
  for (const segment of pointer.slice(1).split('/')) {
    const key=segment.replaceAll('~1','/').replaceAll('~0','~');
    if (!node || typeof node!=='object' || !Object.hasOwn(node,key)) return {status:'pointer_not_found'};
    node=node[key];
  }
  return {status:'found',pointer,value:node};
}

export async function runCaseDiagnosis(c,request,action,{model,qa,lookup,route,toolRefs,log}) {
  const allowedQA=Boolean(route) && !action.completionOnly;
  const qaBudget=allowedQA && !action.deferFactoryQA?Math.floor(action.tokenEstimate/3):0;
  const deadline=Date.now()+action.timeout;
  const qaUsage=[];
  const qaAnswers=new Map();
  const callKey='diagnosis/'+request.key;
  const qaJournal=providerJournal(c,callKey,action.caseId,'qa');
  async function askFactory(question) {
    if (qaAnswers.has(question)) return qaAnswers.get(question);
    const tokenEstimate=qaBudget-qaUsage.reduce((sum,r)=>sum+r.input_tokens+r.output_tokens,0);
    const timeout=Math.floor((deadline-Date.now())*0.65);
    if (tokenEstimate<4096 || timeout<1000) return {status:'allowance_reached'};
    const readInventory=async selector=>{
      if (!action.active()) throw Error('Diagnosis grant expired.');
      const inventory=await scopedInventory(route,selector,lookup);
      if (!action.active()) throw Error('Diagnosis grant expired.');
      return inventory;
    };
    const provider=qa??(await import('../integrations/diagnosis/factory-qa.mjs')).runFactoryQA;
    const result=await provider({question,caseId:action.caseId,modelId:action.modelId,
      timeout,tokenEstimate,maxBuffer:action.maxBuffer,maxContext:action.maxContext,
      active:action.active,readInventory,
      onProviderIntent:(index,wireId)=>qaJournal.onProviderIntent(qaUsage.length+index,wireId),
      onProviderUsage:(index,usage,metadata)=>qaJournal.onProviderUsage(qaUsage.length+index,usage,metadata)});
    qaUsage.push(...result.providerCalls);
    const answer={status:result.status??(result.text?'answered':'unresolved'),answer:result.text,evidence:result.evidence??[]};
    qaAnswers.set(question,answer);
    return answer;
  }
  const allowedRefs=new Map([...action.contextRefs,...(action.briefRefs??[])].map(ref=>[ref.sha256,ref]));
  const read=async(name,query)=>{
    if (action.completionOnly) throw Error('This decision uses the retained case evidence without tools.');
    let data,refs=[request.source_ref];
    if (!action.active()) throw Error('Diagnosis grant expired.');
    if (name==='ask_factory_qa' && allowedQA && action.deferFactoryQA) {
      if (!action.qaQuestion) {
        action.qaQuestion=query;
        action.factoryRoutePin=digest(route);
      }
      return {status:'qa_handoff',question:action.qaQuestion};
    }
    if (name==='request_lab_qa' && action.reportQA) {
      if (action.qaQuestion && action.qaQuestion!==query) return {status:'already_requested',question:action.qaQuestion};
      action.qaQuestion=query;
      return {status:'qa_handoff',question:query};
    }
    if (name==='ask_factory_qa' && allowedQA) {
      data=await askFactory(query);
    } else if (name==='search_web' && webSearchEnabled()) {
      data=await searchWeb(query,{privateTerms:[request.run_id,request.task_id,request.request_id,action.caseId]});
    } else if (name==='search_corpus') {
      data=await lookupSymptom({symptom:query,metrics:request.quantity??'',context:''});
    } else if (name==='search_rsi_memory') {
      const history=matchingRows(repairHistory(c,action.target,64),query,4);
      const memory=targetMemory(c,action.target,query)??[];
      const fallback=!history.length && !memory.length ? engineCaseMemory(c,request,{caseId:action.caseId}) : null;
      data=fallback?.data??(action.target?{target:action.target,history,memory}:
        {target:null,status:'target_unknown',reason:'No enrolled target or verified engine case history is available for this signal.'});
      if (fallback) refs=fallback.refs;
      for (const entry of history) refs.push(...[entry.proposal_ref,entry.evidence_ref].filter(Boolean));
      for (const entry of memory) for (const a of entry.attempts) for (const o of a.outcomes) refs.push(...(o.refs??[]));
    } else if (name==='ask_orchestrator') {
      const reply=clarifyCase(c,action.caseId,query,request);
      data=reply.data;
      refs.push(...reply.refs);
    } else if (name==='read_case_evidence') {
      const separator=query.indexOf(' ');
      const sha256=separator<0?query:query.slice(0,separator);
      const pointer=separator<0?null:query.slice(separator+1);
      const selection=action.factorySelection;
      if (selection && sha256===selection.selection_ref.sha256) {
        data=pointer?readEvidencePointer(selection,pointer):factorySelectionBrief(selection,{includeDecisionDetails:true});
        refs=[selection.selection_ref,selection.measurement_ref];
      } else {
        const ref=allowedRefs.get(sha256);
        data=ref?readEvidencePointer(c.buildContext('orchestrator',[ref])[0],pointer):{status:'not_in_case'};
        if (ref) refs=[ref];
      }
    } else throw Error('Unknown diagnosis tool');
    return c.store.transaction(()=>{
      if (!action.active()) throw Error('Diagnosis is no longer active');
      // A retrieved citation becomes readable only after the existing visibility checks.
      for (const r of refs) {
        if (c.buildContext('orchestrator',[r])[0].factory_id!==c.factoryId) throw Error('Evidence factory mismatch');
        allowedRefs.set(r.sha256,r);
      }
      const ref=c.store.put(createRecord({kind:'artifact',factory_id:c.factoryId,refs,
        payload:{artifact_type:'rsi_diagnosis_lookup',content:{name,query,data}}}));
      const limit=Math.min(7168,action.maxContext);
      if (Buffer.byteLength(JSON.stringify(data))>limit) {
        if (name==='ask_factory_qa') {
          data={status:data.status,answer:data.answer?.slice(0,Math.floor(limit/8)),
            inventory_sha256:data.evidence?.map(page=>page.inventory_sha256).slice(0,12)};
        } else if (data.status==='verified_engine_case_history') {
          data=engineMemoryBrief(data);
        } else {
          data={status:'excerpt',excerpt:JSON.stringify(data).slice(0,Math.floor(limit/8))};
        }
      }
      toolRefs.push(ref);
      log(c,'diagnosis_lookup',name+' Â· '+query,{key:request.key,case_id:action.caseId,ref});
      return {evidence_ref:ref,data};
    });
  };
  const result=await model({...action,factoryQA:allowedQA,tokenEstimate:action.tokenEstimate-qaBudget,
    ...providerJournal(c,callKey,action.caseId,'diagnosis')},read,
    action.completionOnly?{tools:false,webSearch:false,factoryQA:false}:undefined);
  if (!qaUsage.length) return result;
  const usage={...result.usage};
  for (const call of qaUsage) for (const key of ['input_tokens','cached_input_tokens','output_tokens']) usage[key]+=call[key];
  return {...result,usage,providerCalls:[...(result.providerCalls??[]),...qaUsage]};
}
