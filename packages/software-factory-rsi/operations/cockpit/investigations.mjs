import {existsSync} from 'node:fs';
import {join} from 'node:path';
import {DatabaseSync} from 'node:sqlite';
import {resolveRecord} from '../../rsi/store/index.js';
import {digest} from '../../rsi/records/index.js';
import {safeMessage} from './status.mjs';

const text = value => safeMessage(value, []) ?? '';
const sha = ref => /^[a-f0-9]{64}$/.test(ref?.sha256) ? ref.sha256 : null;
const types = [
  'observer_diagnosis_requested','lab_diagnosis_requested','orchestration_proposal','orchestration_dispatch',
  'engine_improvement_requested','engine_case_linked','engine_input_requested','engine_input_posted',
  'engine_input_received','engine_improvement_proposed','engine_experiment_dispatched','engine_experiment_received',
  'signal_diagnosis_requested','signal_baseline_requested','signal_baseline_posted','signal_evidence_received','signal_evidence_blocked','signal_completed',
  'orchestration_result','orchestration_fix','orchestration_fix_decision','orchestration_reply','orchestration_diagnosis_lookup',
  'case_qa_wait','case_qa_source_pending','case_qa_attachment','case_qa_reply','orchestration_invalid','orchestration_reconcile','orchestration_repair_case','rsi_cc_lookup_result',
  'iteration_session_opened','iteration_attempt_phase','iteration_session_terminal','investigation_iteration_report'
];
const nextLabel = {
  markdown:'Awaiting handoff',handoff:'Awaiting submission',qa:'Awaiting QA',scheduler:'Awaiting Scheduler',
  factory:'Awaiting Factory',node:'Awaiting node',lab:'Awaiting Lab',diagnosis:'Diagnosis requested',
  closed:'Closed',stopped:'Stopped',evidence:'Awaiting evidence'
};
function sourceLink(raw) {
  try {
    const url = new URL(raw);
    if (url.protocol==='https:' && !url.username && !url.password && !url.search) return url.href;
  } catch {}
  return null;
}

export class InvestigationFeed {
  constructor(directory) {
    this.directory=join(directory,'controller');
    this.cursor=0;
    this.cases=new Map();
    this.keys=new Map();
    this.findings=new Map();
    this.sessions=new Map();
  }
  close() { this.db?.close(); }
  refresh() {
    if (!this.db) {
      if (!existsSync(join(this.directory,'journal.sqlite'))) return;
      this.db=new DatabaseSync(join(this.directory,'journal.sqlite'),{readOnly:true});
    }
    const db=this.db;
    const end=db.prepare('SELECT max(seq) AS seq FROM events').get().seq;
    if (this.cursor===end) return;
    const config=db.prepare("SELECT payload FROM events WHERE type='workspace_config' AND seq>? AND seq<=? ORDER BY seq DESC LIMIT 1").get(this.cursor,end);
    const factory=config?JSON.parse(config.payload).factoryId:this.factory;
    if (!factory) {this.cursor=end??0;return;}
    if (factory!==this.factory) {
      this.factory=factory;
      this.cursor=0;
      for (const index of [this.cases,this.keys,this.findings,this.sessions]) index.clear();
    }
    const query=db.prepare('SELECT seq,type,payload FROM events WHERE seq>? AND seq<=? AND type IN ('+
      types.map(()=>'?').join(',')+") AND json_extract(payload,'$.factory_id')=? ORDER BY seq");
    for (const row of query.iterate(this.cursor,end,...types,this.factory)) {
      this.apply(row.seq,row.type,JSON.parse(row.payload));
      this.cursor=row.seq;
    }
    this.cursor=end;
  }
  artifact(ref,type) {
    if (!sha(ref)) return null;
    const r=resolveRecord(this.db,join(this.directory,'artifacts'),ref);
    return r.factory_id===this.factory && r.visibility==='development' && r.kind==='artifact' &&
      r.payload.artifact_type===type ? r.payload.content : null;
  }
  thread(id,run,title) {
    if (!this.cases.has(id)) this.cases.set(id,{id,run:text(run),title:text(title)||'Repair investigation',
      status:'Queued',messages:[],opportunities:new Set()});
    return this.cases.get(id);
  }
  apply(seq,type,p) {
    const add=(thread,role,body,details=[],ref=null)=>{
      thread.messages.push({seq,at:p.at??p.requested_at??p.recorded_at??null,role,body:text(body),
        details,ref:sha(ref)});
    };
    if (type==='iteration_session_opened' || type==='investigation_iteration_report' || type==='iteration_attempt_phase' || type==='iteration_session_terminal') {
      let session=this.sessions.get(p.session_id);
      if (!session) {
        session={opportunity:sha(p.opportunity_ref),finding:sha(p.diagnosis_ref),messages:[]};
        this.sessions.set(p.session_id,session);
      }
      if (type==='iteration_session_opened') return;
      let role=p.role??'Iteration', body=p.message??p.reason??p.outcome??p.status, ref=p.result?.ref??p.ref;
      if (type==='iteration_attempt_phase') {
        role=['proposing','proposed'].includes(p.to)||p.from==='proposing'?'Change proposer':
          ['reviewing','approved'].includes(p.to)||p.from==='reviewing'?'Critic':'Iteration';
        const proposal=p.to==='proposed'?this.artifact(ref,'m2_iteration_proposal'):null;
        body=[p.to,proposal?.hypothesis,p.result?.feedback??p.result?.reason].filter(Boolean).join(' · ');
      }
      add(session,role,body,[],ref);
      return;
    }
    if (type==='rsi_cc_lookup_result') {
      const t=this.findings.get(sha(p.ref));
      if (t) add(t,'QA',p.reason??p.status,(p.evidence_ids??[]).map(id=>({label:'Factory evidence',body:text(id)})),p.resolution_ref);
      return;
    }
    let id=p.case_id??this.keys.get(p.key);
    if (!id && type.endsWith('_diagnosis_requested')) id=digest([this.factory,p.run_id,p.key]);
    if (!id) return;
    if (p.key) this.keys.set(p.key,id);
    const t=this.thread(id,p.run_id,p.question??p.symptom??p.claim);
    if (type==='engine_improvement_requested') {
      t.status='Queued';
      const details=[['Engine',p.engine_id],['Observer receipt',p.receipt_sha256],['Verified Lab report',p.report_sha256]]
        .filter(([,value])=>value).map(([label,value])=>({label,body:text(value)}));
      add(t,'Observer',p.symptom,details,p.source_ref);
    } else if (type==='engine_case_linked') {
      add(t,'Observer','Related engine receipt linked',[
        {label:'Observer receipt',body:text(p.receipt_sha256)},{label:'Lab report',body:text(p.report_sha256)},
      ]);
    } else if (type==='engine_input_requested') {
      t.status='Awaiting engine evidence';
      add(t,'RSI',p.advisory,[],p.source_ref);
    } else if (type==='engine_input_posted') {
      t.status='Waiting for Lab';
      add(t,'Lab mailbox','Engine evidence request received · '+p.receipt);
    } else if (type==='engine_input_received') {
      t.status='Queued';
      add(t,'Observer','Verified engine evidence received',[
        {label:'Observer receipt',body:text(p.receipt_sha256)},{label:'Lab report',body:text(p.report_sha256)},
      ]);
    } else if (type==='engine_experiment_dispatched') {
      t.status='Awaiting Factory and Lab';
      const decision=p.cross_run_decision;
      add(t,'Factory','Experiment requested',[{label:'Job',body:p.job_id},{label:'Recipe',body:JSON.stringify(p.recipe)},
        ...(decision?[{label:'Wave',body:String(decision.wave)},{label:'Strategy',body:decision.strategy},
          {label:'Selected parent report',body:decision.parent_report_sha256}]:[])],p.proposal_ref);
    } else if (type==='engine_experiment_received') {
      t.status='Measurement received';
      add(t,'Lab',p.correct?'Exact output checks passed':'Exact output checks failed',
        [{label:'Job',body:p.job_id},{label:'Report',body:p.report_sha256},
          ...(p.scheduler?[{label:'Scheduler decision',body:p.scheduler.decision_sha256},
            {label:'Decode',body:p.tok_s+' tokens/s'}]:[])],p.receipt);
    } else if (type==='engine_improvement_proposed') {
      t.status='Improvement proposed';
      const proposal=p.proposal, observation=proposal.observation;
      const observed=observation.metric?[observation.metric,observation.value??observation.samples?.join(', '),observation.unit].filter(value=>value!=null).join(' '):
        [observation.check,observation.verdict].join(' ');
      add(t,'RSI',proposal.change,[
        {label:'Verified observation',body:text(observed+' · '+observation.pointer)},
        {label:'Evaluation',body:text(proposal.evaluation)},
        {label:'Next actor',body:text(proposal.next_actor)},
      ],p.ref);
    } else if (type.endsWith('_diagnosis_requested')) {
      const resumed=p.trigger==='baseline_received';
      if (resumed) t.status='Diagnosis queued';
      const comparison=p.trigger==='single_arm' ? (p.goal==null?' (baseline missing)':' vs target '+p.goal+' '+p.unit+' (baseline missing)'):
        ' vs baseline '+p.baseline+' '+p.unit;
      if (p.thread_receipt) {add(t,'Orchestrator','QA receipt received. Resume the original question.',[],p.thread_receipt);return;}
      const details=p.quantity?[{label:text(p.quantity),body:text(p.measured+' '+p.unit+comparison)}]:[];
      if (!resumed && p.receipt_sha256) details.push({label:'Original observer receipt',body:text(p.receipt_sha256)});
      if (!resumed && p.evidence_kind && p.report_sha256) details.push({label:'Original Lab report',body:text(p.report_sha256)});
      add(t,resumed||type.startsWith('lab')?'Lab':'Observer',p.question??p.symptom,details,p.source_ref);
    } else if (type==='case_qa_wait') {
      t.status=p.lab_pair?'Waiting for paired Lab reports':'Waiting for QA';
      add(t,'Orchestrator',p.question,p.lab_pair?['control','candidate'].map(role=>({label:role,body:p.lab_pair[role].run_id})):[],p.prior_ref);
    } else if (type==='case_qa_source_pending') {
      add(t,'Orchestrator','Waiting for verified Lab evidence. '+p.message);
    } else if (type==='case_qa_attachment') {
      t.status='Waiting for QA';
      const e=this.artifact(p.ref,'case_qa_attachment');
      const arms=e?.control?[e.control,e.candidate]:[];
      const message=arms.length?(arms.every(a=>a.status==='measured')?'Paired Lab reports verified.':'Lab comparison returned an incomplete measurement.'):'Lab summary verified.';
      add(t,'Lab',message,arms.map(a=>({label:a.role,body:a.report_sha256??(a.state+' '+(a.problems??[]).join(' '))})),p.ref);
    } else if (type==='case_qa_reply') {
      t.status='Diagnosis queued';
      add(t,p.owner==='factory'?'Factory QA':'QA',p.message,[],p.ref);
    } else if (type==='signal_baseline_requested') {
      t.status='Awaiting Lab delivery';
      add(t,'Orchestrator',p.advisory,[],p.finding_ref);
    } else if (type==='signal_baseline_posted') {
      t.status='Waiting for Lab';
      add(t,'Lab mailbox','Baseline request received · '+p.receipt);
    } else if (type==='signal_completed') {
      t.status='Diagnosis recorded';
      add(t,'Orchestrator',p.message,[],p.ref);
    } else if (type==='orchestration_repair_case') {
      this.findings.set(sha(p.finding_ref),t);
      const details=[];
      if (p.proposal_id && t.proposal!==p.proposal_id) {
        for (const [label,value] of [['Proposal',p.proposal_id],['CC',p.cc],['Parent release',p.parent_release],['Patch',p.patch_sha256]])
          if (value) details.push({label,body:text(value)});
      }
      t.proposal=p.proposal_id;
      const changed=sha(p.evidence_ref) && t.lastEvidence!==sha(p.evidence_ref);
      const receipt=changed && this.artifact(p.evidence_ref,'rsi_repair_evidence')?.receipt;
      if (receipt) {
        for (const key of ['ref','node_id','release','operation','expected','actual','passed'])
          if (['string','number','boolean'].includes(typeof receipt[key])) details.push({label:key,body:text(String(receipt[key]))});
      }
      const role={registered:'CC Factory',admitted:'Scheduler',node:'Node',lab:'Lab'}[receipt?.kind] ??
        (receipt?.kind==='failed'?(t.status==='Awaiting node'?'Node':'CC Factory'):'Orchestrator');
      t.lastEvidence=sha(p.evidence_ref);
      t.repair=true;
      t.status=nextLabel[p.next]??text(p.next);
      add(t,role,p.message,details,changed?p.evidence_ref:p.lookup_ref??p.proposal_ref??p.finding_ref);
    } else if (type==='orchestration_diagnosis_lookup') {
      const lookup=this.artifact(p.ref,'rsi_diagnosis_lookup');
      if (!lookup) return;
      const {data}=lookup;
      if (lookup.name==='ask_orchestrator') {
        add(t,'Diagnosis',lookup.query,[],p.ref);
        add(t,'Orchestrator',data.message??'Related evidence from this case.',(data.entries??[]).map(e=>({label:e.kind,body:text(JSON.stringify(e))})),p.ref);
        return;
      }
      const details=[{label:'Query',body:text(lookup.query)}];
      for (const row of data.findings??[]) details.push({label:text(row.id),body:text(row.finding),
        url:sourceLink(row.source?.url),locator:text(row.source?.locator)});
      for (const row of data.history??[]) details.push({label:text(row.proposal_id),body:text(row.message),
        case_id:row.case_id,ref:sha(row.evidence_ref??row.proposal_ref)});
      for (const row of data.memory??[]) details.push({label:text(row.id),body:text(row.rootCause)});
      if (data.status) details.push({label:'Lookup result',body:text(data.status)});
      for (const row of data.results??[]) details.push({label:text(row.title),body:text(row.snippet),url:sourceLink(row.url)});
      if (lookup.name==='ask_factory_qa' && data.answer) details.push({label:'QA report',body:text(data.answer)});
      add(t,lookup.name==='ask_factory_qa'?'QA':'Diagnosis',lookup.name,details,p.ref);
    } else if (type==='orchestration_dispatch') {
      if (sha(p.opportunity_ref)) t.opportunities.add(sha(p.opportunity_ref));
      const details=[];
      const corpus=this.artifact(p.corpus_ref,'rsi_diagnosis_corpus');
      if (corpus) {
        details.push({label:'Corpus · '+text(corpus.status),body:text(corpus.query),ref:sha(p.corpus_ref)});
        for (const row of corpus.findings) details.push({label:text(row.id),body:text(row.finding),
          locator:text(row.source?.locator),url:sourceLink(row.source?.url)});
      }
      const memory=this.artifact(p.memory_ref,'rsi_diagnosis_memory');
      for (const item of memory?.history??[]) details.push({label:'Prior repair · '+text(item.proposal_id),
        body:text([item.hypothesis,item.message,item.parent_release && 'Parent release '+item.parent_release].filter(Boolean).join(' ')),
        case_id:item.case_id,ref:sha(item.evidence_ref??item.proposal_ref)});
      for (const item of memory?.memory??[]) details.push({label:'RSI memory · '+text(item.id),
        body:text([item.rootCause,...item.attempts.flatMap(a=>[a.change,...a.outcomes.map(o=>o.verdict)])].join(' ')),ref:sha(p.memory_ref)});
      t.status='Diagnosing';
      if (!corpus && p.runtime!=='deepagent' && Object.hasOwn(p,'corpus_ref')) details.push({label:'Corpus',body:'No corpus section fit the authorized context.'});
      add(t,'Orchestrator',p.message,details);
    } else {
      const result=type==='orchestration_result', fix=type==='orchestration_fix';
      if (result) {
        this.findings.set(sha(p.ref),t);
        if (!t.repair || t.status==='Diagnosing') t.status='Diagnosis recorded';
      }
      if (type==='orchestration_invalid'||type==='orchestration_reconcile') t.status='Needs review';
      if (type==='orchestration_proposal' && p.mode==='Manual') t.status='Awaiting operator';
      if (type==='orchestration_reply' && p.decision==='approve') t.status='Approved';
      if (type==='orchestration_reply' && p.decision==='reject') t.status='Rejected';
      add(t,result||fix?'Diagnosis':type==='orchestration_reply'?'Operator':'Orchestrator',p.message,[],p.ref);
    }
  }
  read(id) {
    this.refresh();
    const messages=t=>{
      const rows=[...t.messages];
      for (const session of this.sessions.values())
        if ((session.finding && this.findings.get(session.finding)===t) ||
            (!session.finding && session.opportunity && t.opportunities.has(session.opportunity) &&
              ![...this.cases.values()].some(other=>other!==t && other.opportunities.has(session.opportunity))))
          rows.push(...session.messages);
      return rows.sort((a,b)=>a.seq-b.seq);
    };
    const summary=t=>({id:t.id,run:t.run,title:t.title,status:t.status});
    if (id) {
      const t=this.cases.get(id);
      return t?{...summary(t),messages:messages(t)}:null;
    }
    return [...this.cases.values()].sort((a,b)=>b.messages.at(-1).seq-a.messages.at(-1).seq).map(summary);
  }
}
