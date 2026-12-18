import {runDeepAgent} from './deepagent.mjs';

function inventorySelector(argument) {
  let query;
  try {
    query=JSON.parse(argument);
  } catch {
    return null;
  }
  if (!query || typeof query!=='object' || Array.isArray(query)) return null;
  const keys=Object.keys(query);
  if (!keys.length) return {};
  if (keys.length!==1 || !['cc','operation'].includes(keys[0])) return null;
  const value=query[keys[0]];
  return typeof value==='string' && /^[a-z][a-z0-9._-]{0,159}$/.test(value) ? query : null;
}

export async function runFactoryQA({question,caseId,readInventory,prefetch=false,inventoryScope,caseSelection,...grant},run=runDeepAgent) {
  const evidence=new Map();
  const read=async (name,argument)=>{
    if (name!=='read_factory_inventory') throw Error('Unexpected Factory QA tool');
    const query=inventorySelector(argument);
    if (!query) return {status:'invalid_selector',allowed:[{}, {cc:'name'}, {operation:'name'}]};
    // readInventory verifies the route, query, finding and content digest before returning.
    const inventory=await readInventory(query);
    const {inventory_sha256,run_id,task_id,node_id,total,truncated,candidates}=inventory;
    const page={inventory_sha256,query,run_id,task_id,node_id,total,truncated,candidates:[]};
    for (const row of candidates.slice(0,8)) {
      // A capsule can expose many operations. Preserve identity when its details need a focused lookup.
      const full=Buffer.byteLength(JSON.stringify(row))<=2048;
      const item=full ? row : {cc:row.cc,release:row.release,evidence_id:row.evidence_id,details_truncated:true};
      if (Buffer.byteLength(JSON.stringify({...page,candidates:[...page.candidates,item]}))>7168) break;
      page.candidates.push(item);
    }
    page.truncated ||= page.candidates.length<candidates.length;
    evidence.set(inventory_sha256,page);
    return page;
  };
  const task={question,...(inventoryScope && {inventory_scope:inventoryScope}),
    ...(caseSelection && {verified_factory_selection:caseSelection})};
  if (prefetch) task.inventory=await read('read_factory_inventory','{}');
  const page=task.inventory;
  const complete=page && !page.truncated && page.candidates.length===page.total && page.candidates.every(row=>!row.details_truncated);
  const receipt=await run({...grant,caseId:caseId+'/qa',input:JSON.stringify(task)},read,
    {role:'factory_qa',tools:!complete,prefetchedInventory:prefetch,webSearch:false,factoryQA:false});
  if (receipt.noDispatchReason) return {...receipt,status:'unresolved',text:'',evidence:[...evidence.values()]};
  let answer;
  try {
    answer=JSON.parse(receipt.text);
  } catch {
    // Keep confirmed provider usage even when QA returns an unusable report.
  }
  const refs=answer?.inventory_sha256??[], selections=answer?.selection_sha256??[];
  const selectionRefs=new Set([caseSelection?.selection_ref.sha256,caseSelection?.selector_source?.source_ref?.sha256].filter(Boolean));
  const valid=typeof answer?.finding==='string' && answer.finding.trim() && Array.isArray(refs) &&
    Array.isArray(selections) && refs.length+selections.length>0 && refs.every(ref=>evidence.has(ref)) &&
    selections.every(ref=>selectionRefs.has(ref));
  const text=valid ? JSON.stringify({finding:answer.finding.trim(),inventory_sha256:[...new Set(refs)],
    ...(selections.length && {selection_sha256:[...new Set(selections)]})}) :
    'Factory QA returned no finding supported by a verified Factory citation.';
  return {...receipt,status:valid?'answered':'unresolved',text,evidence:[...evidence.values()]};
}
