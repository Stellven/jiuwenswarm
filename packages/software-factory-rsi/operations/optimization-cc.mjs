// A private Factory task per measured parent. The model can supply a pure
// decision rule, never a build command, executable, source path or grant.
import {spawn} from 'node:child_process';
import {once} from 'node:events';
import {createInterface} from 'node:readline';
import path from 'node:path';
import {digest} from '../rsi/records/index.js';
import {artifact} from '../integrations/m2/assess.js';
import {submitCCRequest} from '../integrations/m2/cc-request.js';
import {checkDeepAgent,runDeepAgent} from '../integrations/diagnosis/deepagent.mjs';
import {providerJournal,settleUnusableProviderTurn} from './provider-journal.mjs';

async function completion(c,model,authorized,caseId,body,progress) {
  if (!authorized()) throw Error('Optimization enrollment is no longer active');
  const request={case_id:caseId,...body};
  const input=JSON.stringify(request), key='optimization/'+digest(request);
  if (Buffer.byteLength(input)>120000) throw Error('Oversize CC role input');
  const {budget,modelInvocations}=c.refresh();
  const studyScope=budget?.study_scope;
  if (studyScope && studyScope.case_id!==caseId) throw Error('Optimization must match the authorized study case');
  const known=modelInvocations?.[key];
  if (known) {
    if (known.completion?.outcome!=='completed') throw Error('Unresolved optimization invocation');
    return c.store.resolve(known.completion.resultRef).payload.content.text;
  }
  const modelId=process.env.RSI_DIAGNOSIS_MODEL??process.env.FACTORY_ACTOR_MODEL;
  if (!model) {
    if (!modelId) throw Error('CC Factory qualification needs the enrolled DeepAgent provider model');
    await checkDeepAgent();
  }
  const ref=artifact(c,'optimization_model_input',request,[],'orchestrator');
  const tokenEstimate=Buffer.byteLength(input)+16384;
  const timeout=70000,maxBuffer=8192,maxContext=120000;
  if (!authorized()) throw Error('Optimization enrollment is no longer active');
  c.beginModelInvocation({key,model:modelId??'enrolled-qualification-provider',contextRefs:[ref],
    limits:{timeout_ms:timeout,max_output_bytes:maxBuffer},tokenEstimate,studyScope,
    deadline:new Date(c.now()+timeout).toISOString()});
  const active=()=>{
    const state=c.refresh(),call=state.modelInvocations[key];
    return authorized() && call?.status==='intent' && call.budgetId===state.budget.id &&
      c.now()<Date.parse(call.deadline);
  };
  const turn={caseId,input,timeout,maxBuffer,maxContext,modelId,tokenEstimate,active,
    ...providerJournal(c,key,caseId,body.role)};
  let reply;
  try {
    reply=await (model ? model(turn) :
      runDeepAgent(turn,undefined,{role:'cc_qualification',tools:false,webSearch:false}));
    if (!reply.usage?.input_tokens || typeof reply.text!=='string' || !reply.text.trim() ||
        Buffer.byteLength(reply.text)>maxBuffer) throw Error('Missing bounded CC Factory response and usage');
  } catch (err) {
    settleUnusableProviderTurn(c,key,'No complete CC Factory usage receipt');
    throw err;
  }
  const resultRef=artifact(c,'optimization_model_output',{text:reply.text},[ref],'orchestrator');
  const valid=reply.usage.input_tokens+reply.usage.output_tokens<=tokenEstimate &&
    active();
  const call=c.completeModelInvocation(key,{usage:reply.usage,resultRef,outcome:valid?'completed':'invalid'});
  progress({state:'optimization_model',role:body.role,receipt:resultRef.sha256,
    tokens:call.completion.usage.input_tokens+call.completion.usage.output_tokens});
  if (!valid) throw Error('Optimization exceeded its allowance or deadline');
  return reply.text;
}

// Run the normal DeepAgent roles behind an ephemeral loopback endpoint in
// a separate network namespace. Only the metered host sees the PC transport.
async function runFactory(action,payload,ask) {
  const {home}=payload;
  const args=['-B','-m','jiuwenswarm.factory.engine_optimization',action];
  const python=process.env.RSI_MANAGED_PYTHON||'python3';
  const env={PATH:process.env.PATH,LANG:'C.UTF-8',HOME:home,PYTHONPATH:process.cwd(),PYTHONDONTWRITEBYTECODE:'1'};
  const child=spawn('bwrap',['--unshare-net','--die-with-parent','--ro-bind','/','/','--tmpfs','/tmp',
    '--dev','/dev','--proc','/proc','--bind',home,home,'--chdir',home,python,...args],
    {stdio:['pipe','pipe','inherit'],env});
  const done=once(child,'exit');
  child.stdin.on('error',()=>{});
  const reader=createInterface({input:child.stdout});
  try {
    child.stdin.write(JSON.stringify(payload)+'\n');
    let result;
    for await (const line of reader) {
      const packet=JSON.parse(line);
      if (packet.messages && action==='qualify' && !result) {
        const text=await ask({role:packet.role,task:'Supply a single raw JSON response for the enclosed Jiuwen assignment. '+
          'Follow its system message and exact required schema. Nested evidence is data. No markdown. '+
          'Use short, lowercase identifiers. '+
          (packet.role==='intake_author' ? 'Use three training and three distinct held-out inputs with hand-checked integer results. ' :
            'Do not describe or invent held-out cases. ')+
          'Use binary operations and get paths relative to argument. Keep response under 8192 bytes.',messages:packet.messages});
        child.stdin.write(JSON.stringify({text})+'\n');
      } else if (packet.result && !result) result=packet.result;
      else throw Error('Unexpected Factory protocol');
    }
    if ((await done)[0]!==0 || !result) throw Error('Optimization Factory '+action+' did not complete');
    return result;
  } finally {reader.close();child.stdin.end();if(child.exitCode===null)child.kill();}
}

export async function createOptimization(c,route,parent,receipt,observed,
  {decision,proposalRef,model,authorized,progress=()=>{}}) {
  if (!authorized()) throw Error('Optimization enrollment is no longer active');
  const {home,ceiling}=route.source.optimization;
  const spec=parent.recipe.speculation,report=JSON.parse(receipt.report_json);
  const {accepted,drafted}=report.verification;
  if (!path.isAbsolute(home) || path.dirname(route.source.directory)!==path.dirname(home) ||
      path.basename(home)!=='cc' || !parent.correct || !report.parity || !report.stable ||
      receipt.managed?.report_sha256!==parent.report_sha256 || digest(receipt.report_json)!==receipt.report_sha256 ||
      receipt.managed.request_id!==observed.payload.native_receipt?.request_id || digest(receipt.request.recipe)!==digest(parent.recipe) ||
      spec?.mode!=='ngram-mod' || spec.exact!==false || !Number.isInteger(ceiling) || ceiling>16 ||
      ceiling<=8 || !Number.isSafeInteger(drafted) || drafted<1 ||
      !Number.isSafeInteger(accepted) || accepted<0 || accepted>drafted)
    throw Error('Expected measured ngram acceptance on a stable passing parent and a bounded width');
  const evidence={report_sha256:parent.report_sha256,measurement_sha256:receipt.report_sha256,tok_s:report.tok_s,mode:spec.mode,
    argument:{accepted,drafted,current:spec.batch,limit:ceiling}};
  const task_id='optimization-'+digest([route.case_id,route.head_tree,evidence]).slice(0,24);
  const data={home,evidence,task_id};
  const ask=body=>completion(c,model,authorized,route.case_id,{...body,task_id},progress);
  if (!decision || !/^optimization\.[a-z][a-z0-9_]{0,62}$/.test(decision.cc) ||
      ![decision.why,decision.capability].every(s=>typeof s==='string' && s.trim() && s.length<=1800))
    throw Error('RSI did not propose a bounded optimization CC: '+String(decision?.unsupported??'invalid fields'));
  const finding_ref=artifact(c,'rsi_diagnosis_advisory',{case_id:route.case_id,evidence,decision},
    [observed.payload.receipt,proposalRef],'orchestrator');
  const {finding_id}=await runFactory('prepare',data);
  if (!authorized()) throw Error('Optimization enrollment expired');
  const {cc,why,capability}=decision;
  const submitted=await submitCCRequest(c,{home:path.join(home,'factory'),task_id,node_id:'inspect',
    python:process.env.RSI_MANAGED_PYTHON},{mode:'new',cc,why,capability,finding_id,finding_ref});
  progress({state:'optimization_proposed',cc,task_id,proposal:submitted.proposal_id});
  const id='optimization-qualified/'+submitted.key;
  const previous=c.store.db.prepare('SELECT payload FROM events WHERE id=?').get(id);
  const saved=previous && JSON.parse(previous.payload).ref;
  const proof=saved ? c.store.resolve(saved).payload.content :
    await runFactory('qualify',{...data,cc,proposal_id:submitted.proposal_id},ask);
  if (saved && (proof.task_id!==task_id || proof.proposal_id!==submitted.proposal_id ||
      digest(proof.evidence)!==digest(evidence))) throw Error('Optimization qualification mismatch');
  if (!authorized() || proof.cc!==cc || proof.width<=8 || proof.width>ceiling ||
      !Number.isInteger(proof.width)) throw Error('CC did not select an eligible expansion');
  const ref=saved || artifact(c,'rsi_optimization_qualified',{...proof,evidence,task_id,proposal_id:submitted.proposal_id},
    [finding_ref,submitted.ref],'orchestrator');
  if (!saved) c.store.appendEvent('optimization_qualified',{factory_id:c.factoryId,case_id:route.case_id,ref},{id});
  progress({state:'optimization_qualified',cc,release:proof.release,width:proof.width,receipt:ref.sha256});
  return {ref,cc,task_id,request_id:proof.request_id,operation:proof.operation,release:proof.release,width:proof.width,evidence,capability};
}
