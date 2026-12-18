// Verify the RSI journal from the activation service's configured operations directory.
import {readFileSync} from 'node:fs';
import {join} from 'node:path';
import {pathToFileURL} from 'node:url';
import {canonicalJSON,digest} from '../../rsi/records/index.js';
import {Store} from '../../rsi/store/index.js';
import {operationsDirectory} from '../../operations/workspace.mjs';

const same=(a,b)=>canonicalJSON(a)===canonicalJSON(b);
const requireProof=(condition,reason)=>{if (!condition) throw Error(reason);};
function artifact(store,factory,ref,type) {
  const record=store.resolve(ref);
  requireProof(record.kind==='artifact' && record.factory_id===factory && record.payload.artifact_type===type,
    'Wrong Factory or artifact type for '+type);
  return record;
}

function measured(store,factory,ref,type) {
  const record=artifact(store,factory,ref,type);
  requireProof(store.events({type:'model_invocation_receipt'}).some(e=>e.payload.outcome==='completed' &&
    e.payload.resultRef && same(e.payload.resultRef,ref)), 'Missing completed model receipt for '+type);
  return record;
}

export function plannerFinding(store,factory,identity,diagnosis_ref,binding) {
  const diagnosis=artifact(store,factory,diagnosis_ref,'scheduler_component_diagnosis');
  const content=diagnosis.payload.content, run=identity.cases[0];
  requireProof(content.diagnosis.owner==='planner' && content.run_id===run.run &&
    content.plan_record_sha256===run.plan_record && content.correction_id===identity.correction.result_id,
    'Attribution does not cover this planner correction');
  const stages=[];
  for (const ref of diagnosis.refs) {
    const result=measured(store,factory,ref,'component_investigation_result');
    const input=artifact(store,factory,result.refs[0],'component_investigation_input').payload.content;
    requireProof(input.run_id===run.run,'Unrelated investigator result');
    stages.push(input.role);
    if (input.role==='lead') {
      requireProof(same(result.payload.content,content.diagnosis),'Lead verdict differs');
      if (binding) {
        const cited=input.evidence.filter(row=>content.diagnosis.citations.includes(row.id));
        requireProof(binding.run_id===run.run && binding.revision===content.revision &&
          cited.some(row=>row.revision===binding.revision && row.id.startsWith('jiuwenswarm/factory/plan_compile.py#L') &&
            row.sha256===binding.files['jiuwenswarm/factory/plan_compile.py']) &&
          cited.some(row=>!row.id.startsWith('jiuwenswarm/')), 'Missing cited run or enrolled Planner source');
      }
    }
  }
  requireProof(['run,repo,lead','run,repo,repo,lead'].includes(stages.join(',')), 'Incomplete investigation');
  return content.diagnosis;
}

export function plannerModelOutput(store,factory,ref,request_ref,diagnosis_ref,input_sha256) {
  const output=measured(store,factory,ref,'rsi_trial_model_output');
  const input=artifact(store,factory,output.refs[2],'rsi_trial_model_input');
  requireProof(output.visibility==='restricted' && output.payload.content.role==='planner_change' &&
    input.payload.content.input_sha256===input_sha256 && input.payload.content.role==='planner_change' &&
    same(input.refs[0],request_ref) && same(input.refs[1],diagnosis_ref) &&
    same(output.refs[0],request_ref) && same(output.refs[1],diagnosis_ref),
    'Planner response differs from the enrolled request or diagnosis');
  return output.payload.content.text;
}

export function verifyProposal(store,{attempt_id,identity,candidate_sha256,diagnosis_ref,trial_only}) {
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
  requireProof((reservation.trial_only??false)===trial_only && (proposal.trial_only??false)===trial_only,
    'Trial and admission authority differ');
  const candidate=artifact(store,factory,proposal.source_ref,'planner_candidate_source');
  requireProof(digest(candidate.payload.content)===candidate_sha256,'Candidate bytes differ from proposal');
  plannerFinding(store,factory,identity,diagnosis_ref);
  if (trial_only) {
    const {request_ref,model_ref}=proposal;
    requireProof(same(request_ref,reservation.request_ref) && same(model_ref,candidate.refs[0]),
      'Trial candidate lacks its case and model receipt');
    plannerModelOutput(store,factory,model_ref,request_ref,diagnosis_ref,proposal.input_sha256);
  }
  return {attempt_id,proposal_id:attempt_id+'/proposal',diagnosis_ref,
    candidate_sha256,parent:identity.head,trial_key:key};
}

if (process.argv[1] && import.meta.url===pathToFileURL(process.argv[1]).href) {
  const store=new Store(join(operationsDirectory(),'controller'),{readOnly:true});
  try { console.log(JSON.stringify(verifyProposal(store,JSON.parse(readFileSync(0,'utf8'))))); }
  finally {store.close();}
}
