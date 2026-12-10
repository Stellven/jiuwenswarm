import {createHash} from 'node:crypto';
import {readFileSync} from 'node:fs';
import {artifact} from '../integrations/m2/assess.js';
import {digest} from '../rsi/records/index.js';
import {pendingBaselinePosts,confirmBaselinePost} from './single-arm.mjs';

const eventId = key=>'lab-diagnosis/'+key;
// decideReport attaches comparison_refs (possibly empty) only after it has verified
// the ordinary Factory trace and excluded reproduction jobs and rejected reports.
const accepted = item=>item && !item.reproduction_key &&
  (['observed','assessed'].includes(item.status) || (item.status==='needs_evidence' && Array.isArray(item.comparison_refs)));
const text = value=>typeof value==='string' ? value.slice(0,160) : null;

export function currentLabRequest(c,request) {
  const source = c.store.resolve(request.source_ref);
  if (source.kind!=='artifact' || source.factory_id!==c.factoryId || source.visibility!=='development' ||
      source.payload.artifact_type!=='lab_diagnosis_request') return null;
  const content = source.payload.content;
  const decision = c.store.db.prepare(
    "SELECT payload FROM events WHERE type='factory_report_decision' AND json_extract(payload,'$.factory_id')=? AND json_extract(payload,'$.source_id')=? AND json_extract(payload,'$.run_id')=? AND json_extract(payload,'$.request_id')=? ORDER BY seq DESC LIMIT 1"
  ).get(c.factoryId,content.source_id,content.run_id,content.request_id);
  if (!decision) return null;
  const item = JSON.parse(decision.payload);
  if (!accepted({...item,...item.decision}) || item.report_sha256!==content.report_sha256 ||
      item.receipt_sha256!==content.receipt_sha256) return null;
  return request;
}

export function ingestLabQuestions(c,item,inbox) {
  if (!accepted(item) || !Array.isArray(inbox?.requests) || !inbox.requests.length) return;
  if (typeof inbox.report!=='string' || createHash('sha256').update(inbox.report).digest('hex')!==item.report_sha256)
    throw Error('Mailbox report differs from the recorded Factory digest');
  const envelope = JSON.parse(inbox.report), body = envelope.body;
  if (envelope.type!=='report' || envelope.sender!=='lab' || envelope.request_id!==item.request_id ||
      body?.request_id!==item.request_id || body.package_id!==item.package_id) throw Error('Mailbox report identity mismatch');
  for (const message of inbox.requests) {
    const question = typeof message?.question==='string' ? message.question.trim() : '';
    if (!/^lab-\d{6}$/.test(message?.message_id) || !question || [...question].length>600 ||
        message.run_id!==item.run_id || message.report_sha256!==item.report_sha256) continue;
    const key = digest(['lab_requested',c.factoryId,item.source_id,item.run_id,item.request_id,item.report_sha256,question]);
    c.store.transaction(()=>{
      if (c.store.db.prepare('SELECT 1 FROM events WHERE id=?').get(eventId(key))) return;
      const refs = item.comparison_refs??[];
      const results = (body.results??[]).slice(0,128).map((row,index)=>({
        pointer:'/body/results/'+index,metric:text(row.metric),arm:text(row.arm),unit:text(row.unit),workload:text(row.request),
        test:text(row.test_id),value:Number.isFinite(row.value)?row.value:null}));
      const checks=(body.checks??[]).slice(0,64).map((row,index)=>({pointer:'/body/checks/'+index,
        arm:text(row.arm),test:text(row.test_id),check:text(row.check),verdict:text(row.verdict)}));
      const source = artifact(c,'lab_diagnosis_request',{source_id:item.source_id,run_id:item.run_id,request_id:item.request_id,
        report_sha256:item.report_sha256,receipt_sha256:item.receipt_sha256,receipt_id:item.receipt_id,
        package_id:item.package_id,release_digest:item.release_digest??null,contract_sha256:text(body.contract?.sha256),
        lab:{name:text(body.lab?.name),kind:text(body.lab?.kind),version:text(body.lab?.version)},
        outcome:text(body.outcome),admission:text(body.admission?.decision),checks,
        patch_digests:(envelope.files??[]).filter(file=>/\.(diff|patch)$/i.test(file.name)).map(file=>file.sha256),
        message_id:message.message_id,question,result_count:body.results?.length??0,results,evidence_refs:refs},refs);
      c.store.appendEvent('lab_diagnosis_requested',{factory_id:c.factoryId,key,trigger:'lab_requested',source_ref:source,
        run_id:item.run_id,request_id:item.request_id,report_sha256:item.report_sha256,question},{id:eventId(key)});
      c.store.appendEvent('orchestration_lab_request',{factory_id:c.factoryId,at:new Date(c.now()).toISOString(),
        key,run_id:item.run_id,request_id:item.request_id,report_sha256:item.report_sha256,
        message:'Lab Manager requested diagnosis: '+question,ref:source});
    });
  }
}

// Only the orchestrator receives the RSI mailbox credential. The mailbox enforces GET-only access.
export class LabDiagnosisInbox {
  constructor(url,tokenFile) {
    this.url=new URL(url);
    if (!['http:','https:'].includes(this.url.protocol) || this.url.username || this.url.password || !tokenFile)
      throw Error('Configure the Lab Manager URL and RSI read-only token file');
    this.tokenFile=tokenFile;
    this.cursor='';
    this.messages=new Map();
    this.postOffset=0;
    this.next=0;
    this.error=null;
  }
  async poll(c,handoff) {
    if (c.now()<this.next) return;
    this.next=c.now()+30_000;
    try {
      const rows=handoff.diagnosisReports(this.cursor,4);
      this.cursor=rows.length===4 ? rows.at(-1).id : '';
      const token=readFileSync(this.tokenFile,'utf8').trim();
      if (!token) throw Error('Empty RSI mailbox credential');
      const pending=pendingBaselinePosts(c);
      const start=this.postOffset%Math.max(1,pending.length);
      const batch=[...pending.slice(start),...pending.slice(0,start)].slice(0,4);
      this.postOffset=start+batch.length;
      const posts=await Promise.allSettled(batch.map(async wait=>{
        const body={diagnosis_key:wait.case_id,report_sha256:wait.report_sha256,run_id:wait.run_id,advisory:wait.advisory};
        const res=await fetch(new URL('/v1/requests/'+wait.request_id+'/messages',this.url),{method:'POST',
          headers:{Authorization:'Bearer '+token,'Content-Type':'application/json'},redirect:'error',signal:AbortSignal.timeout(5000),
          body:JSON.stringify({sender:'rsi',type:'diagnosis_advisory',body})});
        if (!res.ok) throw Error('Lab baseline advisory returned HTTP '+res.status);
        const m=await res.json();
        if (m.request_id!==wait.request_id || m.sender!=='rsi' || m.type!=='diagnosis_advisory' ||
            !/^rsi-\d{6}$/.test(m.id) || digest(m.body)!==digest(body)) throw Error('Lab baseline acknowledgement mismatch');
        confirmBaselinePost(c,wait,m.id);
      }));
      const results=await Promise.allSettled(rows.map(async row=>{
        const item=JSON.parse(row.details);
        if (!accepted(item) || !/^labreq-[a-f0-9]{24}$/.test(item.request_id)) return;
        const endpoint=new URL('/v1/requests/'+item.request_id+'/diagnoses',this.url);
        endpoint.searchParams.set('after',this.messages.get(row.id)??0);
        const response=await fetch(endpoint,{headers:{Authorization:'Bearer '+token},redirect:'error',signal:AbortSignal.timeout(5000)});
        if (!response.ok) throw Error('Lab Manager diagnosis inbox returned HTTP '+response.status);
        const chunks=[];
        let bytes=0;
        for await (const chunk of response.body) {
          bytes+=chunk.length;
          if (bytes>32*1024*1024) throw Error('Lab Manager diagnosis response exceeds the read limit');
          chunks.push(chunk);
        }
        const inbox=JSON.parse(Buffer.concat(chunks).toString('utf8'));
        if (!Array.isArray(inbox?.requests)) throw Error('Invalid Lab Manager diagnosis response');
        ingestLabQuestions(c,item,inbox);
        for (const message of inbox.requests) {
          if (/^lab-\d{6}$/.test(message?.message_id))
            this.messages.set(row.id,Math.max(this.messages.get(row.id)??0,Number(message.message_id.slice(4))));
        }
      }));
      if (results.some(r=>r.status==='rejected')) throw Error('Could not verify or read a Lab Manager diagnosis response');
      const failed=posts.find(r=>r.status==='rejected');
      if (failed) throw failed.reason;
      this.error=null;
    } catch (error) {
      this.error=error.code==='ENOENT'?'RSI mailbox credential unavailable':error.message;
    }
  }
}
