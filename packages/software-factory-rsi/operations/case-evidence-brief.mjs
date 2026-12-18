import {artifact} from '../integrations/m2/assess.js';

const roles=['control','candidate'];
const content=(c,ref)=>c.buildContext('orchestrator',[ref])[0].payload.content;

// Join on the owning factory as well as the immutable wait key. The QA answer
// is commentary; observations and citation labels come from the linked records.
function evidenceRows(c,caseId) {
  const rows=c.store.db.prepare(`SELECT w.payload AS w,a.payload AS a,q.payload AS q,p.payload AS p FROM events w
    LEFT JOIN events a ON a.id='case-qa-input/'||json_extract(w.payload,'$.key')
    LEFT JOIN events q ON q.id='case-qa-reply/'||json_extract(w.payload,'$.key')
    LEFT JOIN events p ON p.id='case-lab-protocol/'||json_extract(w.payload,'$.key')
    WHERE w.type='case_qa_wait' AND json_extract(w.payload,'$.factory_id')=? AND json_extract(w.payload,'$.case_id')=?
    ORDER BY w.seq DESC`).all(c.factoryId,caseId);
  return rows.map(row=>{
    const [wait,attachment,reply,protocol]=['w','a','q','p'].map(k=>row[k] && JSON.parse(row[k]));
    for(const e of [attachment,reply,protocol].filter(Boolean)) {
      if(e.factory_id!==c.factoryId || e.case_id!==caseId || e.key!==wait.key) throw Error('Case receipt ownership mismatch');
    }
    return {wait,attachment,reply,protocol};
  });
}

// Older terminal receipts intentionally have no report. Add a separate proof
// of the requested workload without rewriting the receipt or its replay digest.
export async function recoverCaseProtocols(c,caseId,source) {
  if (!source?.failedProtocol) return;
  for (const {wait,attachment,protocol} of evidenceRows(c,caseId)) {
    if (!wait.lab_pair || !attachment || protocol) continue;
    const evidence=content(c,attachment.ref);
    const failed=roles.filter(role=>evidence[role]?.status==='failed');
    if (!failed.length) continue;
    let contracts;
    try {
      contracts=Object.fromEntries(await Promise.all(failed.map(async role=>
        [role,await source.failedProtocol(wait.lab_pair,role,evidence[role])])));
    } catch {continue;} // An unavailable or mismatched contract leaves the requested mode unknown.
    c.store.transaction(()=>{
      const id='case-lab-protocol/'+wait.key;
      if (c.store.db.prepare('SELECT 1 FROM events WHERE id=?').get(id)) return;
      const ref=artifact(c,'case_lab_protocol',{contracts,workload_sha256:wait.lab_pair.workload_sha256},[attachment.ref]);
      c.store.appendEvent('case_lab_protocol',{factory_id:c.factoryId,case_id:caseId,key:wait.key,ref},{id});
    });
  }
}

function pairFact(c,record) {
  const {attachment,protocol}=record, e=content(c,attachment.ref);
  const contracts=protocol?content(c,protocol.ref).contracts:{};
  const arms=roles.map(role=>{
    const a=e[role],mode=a.stream??contracts[role]?.stream;
    const requested=typeof mode==='boolean'?(mode?'streaming':'non-streaming'):'unknown';
    if (a.status==='failed') return {role,run_id:a.run_id,requested,status:a.state,valid_measurements:false,
      reason:String(a.problems?.[0]??a.error??a.summary??'Reason unrecorded').slice(0,240)};
    return {role,run_id:a.run_id,requested,status:a.status,metrics:(a.metrics??[]).slice(0,6).map(m=>
      ({metric:m.metric,value:m.value,unit:m.unit,boundary:m.boundary??null}))};
  });
  return {kind:'Lab comparison',receipt:{comparison_attachment_sha256:attachment.ref.sha256},arms,
    subjects:{model_pack_sha256:e.pack_sha256},...(protocol && {protocol_receipt_sha256:protocol.ref.sha256}),
    open:arms.filter(a=>a.valid_measurements===false).map(a=>a.requested+' '+a.role+' ('+a.run_id+'): no accepted performance measurements.')};
}

function fact(c,row) {
  const {wait,reply,attachment}=row;
  if (attachment && wait.lab_pair) return pairFact(c,row);
  if (attachment) {
    const e=content(c,attachment.ref);
    const native=Boolean(e.native_metadata);
    return {kind:native?'Native Lab measurements':'Lab report definitions',
      receipt:{attachment_sha256:attachment.ref.sha256,[native?'lab_measurement_sha256':'lab_summary_sha256']:e.sha256},
      ...(native && {native_metadata:e.native_metadata}),
      definitions:(e.measurements??[]).slice(0,6).map(m=>({metric:m.metric,source:m.timing_source,boundary:m.boundary})),
      open:(e.measurements??[]).filter(m=>!m.boundary || !m.timing_source).slice(0,4).map(m=>'Definition of '+m.metric+' is incomplete.')};
  }
  if (reply) {
    const r=content(c,reply.ref);
    return {kind:'Factory QA',receipt:{qa_receipt_sha256:reply.ref.sha256},finding:r.answer.slice(0,540),
      open:r.evidence?.status==='answered'?[]:['Factory QA has no verified answer to the outstanding question.']};
  }
  return {kind:'Pending QA request',open:[wait.question.slice(0,350)]};
}

function citations(row) {
  return [row.attachment?.ref,row.protocol?.ref,row.reply?.ref].filter(Boolean);
}

function investigationInput(c,ref,request) {
  const source=c.buildContext('orchestrator',[ref])[0],input=source.payload.content??source.payload;
  const entry={kind:'Recorded investigation input',receipt:{source_record_sha256:ref.sha256}};
  if (input.report_sha256) entry.receipt.lab_report_sha256=input.report_sha256;
  if (input.outcome) entry.report_outcome=input.outcome;
  if (Array.isArray(input.results)) entry.reported_metrics=input.results.slice(0,6).map(m=>({metric:m.metric??null,value:m.value??null,unit:m.unit??null}));
  if (request?.quantity) entry.observation={metric:request.quantity,value:request.measured??null,unit:request.unit??null};
  return entry;
}

export function caseBrief(c,caseId,request) {
  const rows=evidenceRows(c,caseId);
  const proven=[],still_open=[];
  for (const row of rows.slice(0,4)) {
    const {open,...entry}=fact(c,row);
    still_open.push(...open);
    if (entry.receipt) proven.push(entry);
    if (!row.reply && row.attachment) still_open.push('Awaiting QA review of the received attachment.');
  }
  if (request?.source_ref && (!proven.length || request.trigger==='engine_improvement')) {
    proven.push(investigationInput(c,request.source_ref,request));
    if (request.question || request.symptom) still_open.push(String(request.question??request.symptom).slice(0,350));
  }
  if (request?.criterion) still_open.push(String(request.criterion).slice(0,220));
  return {summary:{proven,still_open:[...new Set(still_open)],older_entries:Math.max(0,rows.length-4)},
    refs:rows.slice(0,4).flatMap(citations)};
}

export function recentScopedQA(c,request,factoryRoutePin) {
  const seen=new Set();
  return evidenceRows(c,request.case_id).flatMap(({wait,reply})=>{
    if (!reply) return [];
    const reportMatches=wait.report_sha256===request.report_sha256;
    const owner=wait.factory_route_pin?'factory_qa':'lab_qa';
    if (owner==='factory_qa' && wait.factory_route_pin!==factoryRoutePin) return [];
    const group=owner+(reportMatches?'/current':'/prior');
    if (seen.has(group)) return [];
    seen.add(group);
    const receipt=content(c,reply.ref);
    let selectionCited=false;
    if (owner==='factory_qa' && receipt.evidence?.selection_receipt) {
      try { selectionCited=JSON.parse(receipt.answer).selection_sha256?.length>0; } catch {}
    }
    return [{owner,receipt:reply.ref,scope:selectionCited?'specific_frozen_factory_selection':
      owner==='factory_qa'?'enrolled_catalog_inventory':'specific_lab_report',
      report_sha256:wait.report_sha256,current_report:reportMatches,question:wait.question.slice(0,450),
      answer:receipt.answer.slice(0,1000),...(wait.factory_route_pin && {factory_route_pin:wait.factory_route_pin})}];
  });
}

const uninformative=new Set(['the','case','was','are','what','which','does','did','please','have','this','can','you','with','about','for','and','from']);
export function clarifyCase(c,caseId,question,request) {
  const terms=[...new Set(question.toLowerCase().match(/[a-z0-9_-]{3,}/g)??[])].filter(t=>!uninformative.has(t));
  const broad=/\b(overview|history|recap|tried|summari[sz]e)\b/i.test(question);
  const entries=evidenceRows(c,caseId).map(row=>{
    const entry=fact(c,row);
    if (row.attachment && row.wait.lab_pair) {
      const pair=content(c,row.attachment.ref);
      const contracts=row.protocol?content(c,row.protocol.ref).contracts:{};
      entry.underlying_receipts=roles.map(role=>({role,run_id:pair[role].run_id,request_id:pair[role].request_id,
        contract_sha256:contracts[role]?.contract_sha256??pair[role].contract_sha256??null,
        lab_report_sha256:pair[role].report_sha256,lab_summary_sha256:pair[role].summary_sha256??null}));
    }
    if(row.reply) entry.qa_receipt_sha256=row.reply.ref.sha256;
    return {entry,refs:citations(row)};
  });
  if (request?.source_ref) entries.push({entry:investigationInput(c,request.source_ref,request),refs:[request.source_ref]});
  const ranked=entries.map(({entry,refs})=>{
    const details=JSON.stringify(entry).toLowerCase();
    const score=terms.reduce((n,t)=>n+(details.includes(t)?1:0),0);
    return {entry,score,refs};
  }).filter(x=>x.score>0 || broad).sort((a,b)=>b.score-a.score).slice(0,2);
  return {data:ranked.length?{status:'related_case_evidence',entries:ranked.map(x=>x.entry)}:
    {status:'not_established',message:'The case journal has no matching receipt. Identify the missing observation and its owner.'},
    refs:ranked.flatMap(x=>x.refs)};
}
