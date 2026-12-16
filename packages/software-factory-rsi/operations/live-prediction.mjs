import {execFile} from 'node:child_process';
import {digest} from '../rsi/records/index.js';

export function predictionCall(input) {
  return new Promise((resolve,reject)=>{
    const child=execFile(process.env.RSI_MANAGED_PYTHON||'python3',
      ['-B','-m','jiuwenswarm.factory.engine_prediction'],{cwd:new URL('../../../',import.meta.url),timeout:60000,maxBuffer:1048576},(error,out,stderr)=>{
        let value;
        try { value=JSON.parse(out); } catch { /* include the subprocess error below */ }
        if (error || value?.error || value?.campaign_id!==input.campaign_id || value.action!==input.action)
          return reject(Error('Scheduler prediction '+input.action+' failed. '+(value?.error||stderr.slice(-500)||error?.message||'Invalid response')));
        resolve(value);
      });
    child.stdin.on('error',()=>{});
    child.stdin.end(JSON.stringify(input));
  });
}

const event=(c,id)=>{
  const row=c.store.db.prepare('SELECT payload FROM events WHERE id=?').get(id);
  return row && JSON.parse(row.payload);
};

export async function openPrediction(c,route,pin,opening,invoke=predictionCall) {
  const {database,campaign_id,recipes,grant}=route.prediction;
  const id='engine-prediction-enrollment/'+pin;
  let plan=event(c,id);
  if (!plan) {
    const {history,proposal}=opening();
    if (!proposal || proposal.ref.sha256!==route.proposal_sha256) throw Error('Stale prediction campaign proposal');
    const seen=new Set(history.map(row=>digest(row.recipe)));
    const eligible=recipes.filter(recipe=>!seen.has(digest(recipe)));
    const objective=route.adaptive?.planning?.generator?.selection?.objective;
    const samples=objective==='first_seen'
      ?history.filter(r=>Number.isFinite(r.first_seen_tok_s) && r.first_seen_tok_s>0)
        .map(r=>({...r,standard_tok_s:r.tok_s,tok_s:r.first_seen_tok_s})):history;
    if (objective && (!['standard','first_seen'].includes(objective) || !samples.some(r=>r.correct)))
      throw Error('Selected objective lacks passing observations');
    const frozen={campaign_id,case_id:route.case_id,budget:route.max_jobs,executable_sha256:route.executable_sha256,
      recipes:eligible,history:samples};
    const plan_digest=digest({pin,...frozen});
    const adaptive=grant.methods && {methods:grant.methods,incumbent_method:route.prediction.incumbent_method};
    const data={database,...frozen,plan_digest,...adaptive};
    const enrolled=await invoke({...data,action:'enroll',grant:{...grant,campaign_id,case_id:route.case_id,
      budget:route.max_jobs,plan_digest}});
    if (enrolled.plan_digest!==plan_digest || (adaptive
        ? !route.prediction.policies || !enrolled.policies || digest(enrolled.policies)!==digest(route.prediction.policies)
        : enrolled.policy.method!==grant.method)) throw Error('Prediction enrollment changed');
    plan={data,policy:enrolled.policy,...(adaptive && {policies:enrolled.policies}),factory_id:c.factoryId,case_id:route.case_id};
    c.store.transaction(()=>{
      if (!event(c,id)) c.store.appendEvent('engine_prediction_enrolled',plan,{id});
      else if (digest(event(c,id))!==digest(plan)) throw Error('Conflicting concurrent enrollment');
    });
  }
  const call=(action,fields)=>invoke({...plan.data,action,...fields});
  return {
    async reserve(index) {
      const request_id=digest([pin,index]);
      const review=plan.policies && await call('recommend',{request_id});
      const decision=await call('reserve',{request_id,...(review && {strategy_digest:review.strategy_digest})});
      if (review && (!review.strategy_digest || decision.strategy_digest!==review.strategy_digest ||
          digest(review.strategy)!==digest(decision.strategy) || digest(review.recipe)!==digest(decision.recipe) ||
          !plan.policies.some(p=>digest(p)===digest(review.policy))))
        throw Error('Policy review differs from the frozen approved choices');
      if (decision.request_id!==request_id || decision.observation || decision.fallback_reason ||
          digest(decision.policy)!==digest(review?.policy??plan.policy) ||
          !plan.data.recipes.some(r=>digest(r)===digest(decision.recipe)))
        throw Error('Invalid or already completed prediction reservation');
      return decision;
    },
    async release(delivery) {
      const key='engine-prediction-recorded/'+delivery.job_id;
      const completed=event(c,key);
      if (completed) {
        if (completed.case_id!==route.case_id || completed.factory_id!==c.factoryId ||
            (delivery.report_sha256 && delivery.report_sha256!==completed.report_sha256))
          throw Error('Replayed delivery differs from the recorded observation');
        return;
      }
      const reserved=event(c,'engine-prediction-reserved/'+delivery.job_id);
      const received=event(c,'engine-experiment-received/'+delivery.job_id);
      const verified=event(c,'managed-wave-verified/'+delivery.job_id);
      if (!reserved || reserved.pin!==pin || !received || !verified || received.report_sha256!==verified.report_sha256 ||
          (delivery.report_sha256 && delivery.report_sha256!==verified.report_sha256) ||
          (delivery.request_id && delivery.request_id!==verified.request_id) ||
          (verified.factory_id && verified.factory_id!==c.factoryId) ||
          (verified.case_id && verified.case_id!==route.case_id) ||
          received.native_receipt?.request_id!==verified.request_id || received.case_id!==route.case_id)
        throw Error('Prediction needs its exact verified UC6 receipt');
      const {request_id,decision_digest,recipe}=reserved.decision;
      if (digest(received.scheduler.recipe)!==digest(recipe) || received.decision.prediction?.decision_digest!==decision_digest)
        throw Error('Scheduler receipt does not match the reserved recipe');
      const {report_sha256,correct}=received;
      const objective=route.adaptive?.planning?.generator?.selection?.objective;
      const tok_s=objective==='first_seen'?received.first_seen_tok_s:received.tok_s;
      if (!Number.isFinite(tok_s) || tok_s<=0) throw Error('Missing verified prediction objective');
      await call('record',{request_id,decision_digest,recipe,report_sha256,tok_s,correct});
      const replay=await call('verify',{request_id,decision_digest});
      if (!replay.verified || replay.decision_digest!==decision_digest ||
          (plan.policies && replay.strategy_digest!==reserved.decision.strategy_digest) ||
          replay.observation?.report_sha256!==report_sha256 ||
          replay.observation?.correct!==correct || replay.observation?.tok_s!==tok_s ||
          digest(replay.recipe)!==digest(recipe)) throw Error('Independent prediction replay mismatch');
      c.store.transaction(()=>{
        if (!event(c,key)) c.store.appendEvent('engine_prediction_recorded',{factory_id:c.factoryId,
          case_id:route.case_id,job_id:delivery.job_id,request_id,decision_digest,report_sha256,tok_s,correct,
          ...(objective && {objective})},{id:key});
      });
    }
  };
}
