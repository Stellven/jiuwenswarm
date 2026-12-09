// Verify the RSI journal from the activation service's configured operations directory.
import {readFileSync} from 'node:fs';
import {join} from 'node:path';
import {canonicalJSON,digest} from '../../rsi/records/index.js';
import {Store} from '../../rsi/store/index.js';
import {operationsDirectory} from '../../operations/workspace.mjs';

const same=(a,b)=>canonicalJSON(a)===canonicalJSON(b);
const requireProof=(condition,reason)=>{if (!condition) throw Error(reason);};
const store=new Store(join(operationsDirectory(),'controller'),{readOnly:true});
try {
  const {attempt_id,identity,candidate_sha256,diagnosis_ref}=JSON.parse(readFileSync(0,'utf8'));
  const event=(id,type)=>{
    const row=store.db.prepare('SELECT type,payload FROM events WHERE id=?').get(id);
    requireProof(row?.type===type,'Missing '+type+' receipt');
    return JSON.parse(row.payload);
  };
  const proposal=event(attempt_id+'/proposal','planner_change_proposed');
  const reservation=event(attempt_id,'planner_trial_reserved');
  const key=digest(identity);
  const factory=store.events({type:'workspace_config'}).at(-1)?.payload.factoryId;
  requireProof(factory && proposal.factory===factory && reservation.factory===factory &&
    reservation.key===key && proposal.key===key && proposal.attempt===attempt_id &&
    same(proposal.identity,identity) && proposal.candidate_sha256===candidate_sha256 &&
    same(proposal.diagnosis_ref,diagnosis_ref),'Proposal differs from the reserved trial or candidate');
  const artifact=(ref,type)=>{
    const record=store.resolve(ref);
    requireProof(record.kind==='artifact' && record.factory_id===factory && record.payload.artifact_type===type,
      'Wrong Factory or artifact type for '+type);
    return record;
  };
  const candidate=artifact(proposal.source_ref,'planner_candidate_source');
  requireProof(digest(candidate.payload.content)===candidate_sha256,'Candidate bytes differ from proposal');
  const diagnosis=artifact(diagnosis_ref,'scheduler_component_diagnosis');
  const content=diagnosis.payload.content, run=identity.cases[0];
  requireProof(content.diagnosis.owner==='planner' && content.run_id===run.run &&
    content.plan_record_sha256===run.plan_record && content.correction_id===identity.correction.result_id,
    'Attribution does not cover this planner correction');
  const stages=[];
  const receipts=store.events({type:'model_invocation_receipt'});
  for (const ref of diagnosis.refs) {
    const result=artifact(ref,'component_investigation_result');
    const input=artifact(result.refs[0],'component_investigation_input').payload.content;
    requireProof(input.run_id===run.run && receipts.some(e=>e.payload.outcome==='completed' &&
      e.payload.resultRef && same(e.payload.resultRef,ref)), 'Unmeasured or unrelated investigator result');
    stages.push(input.role);
    if(input.role==='lead') requireProof(same(result.payload.content,content.diagnosis),'Lead verdict differs');
  }
  requireProof(['run,repo,lead','run,repo,repo,lead'].includes(stages.join(',')), 'Incomplete investigation');
  console.log(JSON.stringify({attempt_id,proposal_id:attempt_id+'/proposal',diagnosis_ref,
    candidate_sha256,parent:identity.head,trial_key:key}));
} finally {store.close();}
