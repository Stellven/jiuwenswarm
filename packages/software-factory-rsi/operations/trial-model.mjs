import {createRecord,digest} from '../rsi/records/index.js';
import {artifact} from '../integrations/m2/assess.js';
import {checkDeepAgent,runDeepAgent} from '../integrations/diagnosis/deepagent.mjs';
import {providerJournal,settleUnusableProviderTurn,verifyProviderUsage} from './provider-journal.mjs';

// Authoring cannot issue tools, approve a revision, or consume a Lab job.
// One durable request has one provider turn even across daemon restarts.
export function trialModel(c,model) {
  return async ({role,case_id,request_ref,finding_ref,input,timeout,maxBuffer,maxContext,authorized})=>{
    const request=c.store.resolve(request_ref), finding=c.store.resolve(finding_ref);
    const body=request.payload.content;
    if (!authorized() || !['prediction_cc','planner_change'].includes(role) ||
        request.factory_id!==c.factoryId || finding.factory_id!==c.factoryId ||
        request.payload.artifact_type!=='rsi_capability_requested' ||
        body.action!==role || body.case_id!==case_id || JSON.parse(input).role!==role)
      throw Error('Trial needs a matching enrolled request, case and owner');
    const key='trial-author/'+digest([c.factoryId,case_id,role,request_ref]);
    const {budget,modelInvocations}=c.refresh();
    const studyScope=budget?.study_scope;
    if (studyScope && (studyScope.case_id!==case_id ||
        c.store.resolve(body.evidence_ref).payload.content.qualification?.enrollment!==studyScope.enrollment_sha256))
      throw Error('Trial request must cite the authorized study enrollment');
    const known=modelInvocations?.[key];
    // Keep source bytes out of development-visible controller records.
    const inputRef=artifact(c,'rsi_trial_model_input',
      {role,case_id,input_sha256:digest(input),bytes:Buffer.byteLength(input)},[request_ref,finding_ref],'orchestrator');
    if (known) {
      if (known.status!=='completed' || known.contextRefs[0]?.sha256!==inputRef.sha256)
        throw Error('Unresolved or changed trial invocation');
      const result_ref=known.completion.resultRef;
      const result=c.store.resolve(result_ref);
      if (result.factory_id!==c.factoryId || result.payload.artifact_type!=='rsi_trial_model_output' ||
          result.refs[2]?.sha256!==inputRef.sha256) throw Error('Trial receipt mismatch');
      return {text:result.payload.content.text,result_ref};
    }
    if (budget?.model_calls_unit!=='agent_invocations' || !budget.post_call)
      throw Error('Trial author needs an agent invocation allowance');
    maxContext=Math.min(maxContext,budget.post_call.max_context_bytes);
    maxBuffer=Math.min(maxBuffer,budget.post_call.max_output_bytes);
    if (Buffer.byteLength(input)>maxContext) throw Error('Trial assignment exceeds its context allowance');
    const modelId=process.env.RSI_DIAGNOSIS_MODEL??process.env.FACTORY_ACTOR_MODEL;
    if (!model) {
      if (!modelId) throw Error('No enrolled DeepAgent provider for trial author');
      await checkDeepAgent();
    }
    if (!authorized() || c.refresh().budget.id!==budget.id) throw Error('Trial authority changed');
    const now=c.now();
    timeout=Math.min(timeout,budget.post_call.max_invocation_seconds*1000,Date.parse(budget.expires_at)-now);
    const tokenEstimate=Buffer.byteLength(input)+maxBuffer+8192;
    c.beginModelInvocation({key,model:modelId??'injected-trial-provider',contextRefs:[inputRef],
      limits:{timeout_ms:timeout,max_output_bytes:maxBuffer},tokenEstimate,studyScope,deadline:new Date(now+timeout).toISOString()});
    const active=()=>{
      const state=c.refresh(),call=state.modelInvocations[key];
      return authorized() && call?.status==='intent' && call.budgetId===state.budget.id &&
        c.now()<Date.parse(call.deadline);
    };
    const turn={caseId:case_id,input,timeout,maxBuffer,maxContext,modelId,tokenEstimate,active,
      ...providerJournal(c,key,case_id,role)};
    try {
      const reply=await (model ? model(turn) :
        runDeepAgent(turn,undefined,{role:'trial_author',tools:false,webSearch:false}));
      if (!model && reply.noDispatchReason && !reply.providerCalls.length) {
        c.completeModelInvocation(key,{usage:reply.usage,outcome:'invalid'});
        throw Error('Trial provider was not dispatched');
      }
      verifyProviderUsage(c,key,reply.usage);
      if (!active() || !reply.usage.input_tokens || reply.usage.input_tokens+reply.usage.output_tokens>tokenEstimate ||
          typeof reply.text!=='string' || !reply.text.trim() || Buffer.byteLength(reply.text)>maxBuffer)
        throw Error('Trial response exceeds enrolled limits or authority');
      const result_ref=c.store.put(createRecord({kind:'artifact',factory_id:c.factoryId,visibility:'restricted',
        payload:{artifact_type:'rsi_trial_model_output',content:{role,text:reply.text}},
        refs:[request_ref,finding_ref,inputRef]}));
      c.completeModelInvocation(key,{usage:reply.usage,resultRef:result_ref,outcome:'completed'});
      return {text:reply.text,result_ref};
    } catch (error) {
      settleUnusableProviderTurn(c,key,'No complete trial author provider receipt');
      throw error;
    }
  };
}
