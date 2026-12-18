import {digest} from '../rsi/records/index.js';

export const studyPredictionAuthorLimit=3;

export function studyPredictionAttempts(c,studyId,caseId) {
  return c.store.events({type:'engine_qualification_prediction_author_reserved'}).map(row=>row.payload)
    .filter(row=>row.factory_id===c.factoryId && row.study_id===studyId && row.case_id===caseId);
}

export function studyPredictionAuthor(c,{route,pin,predictionContext,authorized}) {
  const history_sha256=digest(predictionContext.history);
  return ({request_ref,brief_sha256})=>c.store.transaction(()=>{
    const scope=c.refresh().budget?.study_scope;
    if (!authorized() || scope?.id!==route.study_id || scope.case_id!==route.case_id ||
        scope.enrollment_sha256!==pin || !c.allowsStudyScope(scope))
      throw Error('Prediction authoring is outside the active study allowance');
    const attempts=studyPredictionAttempts(c,route.study_id,route.case_id);
    const prior=attempts.find(row=>row.history_sha256===history_sha256);
    if (prior?.request_ref.sha256===request_ref.sha256) {
      if (prior.brief_sha256!==brief_sha256) throw Error('The reserved prediction brief changed');
      return null;
    }
    if (attempts.length>=studyPredictionAuthorLimit) return {code:'author_limit',
      reason:'The study has used its three prediction-author attempts.'};
    if (prior) return {code:'history_already_screened',
      reason:'A prediction author already used this released history. A new comparable native measurement is required before another author attempt.'};
    const id='study-prediction-author/'+digest([c.factoryId,route.study_id,route.case_id,history_sha256]);
    c.store.appendEvent('engine_qualification_prediction_author_reserved',{
      factory_id:c.factoryId,study_id:route.study_id,case_id:route.case_id,enrollment:pin,
      history_sha256,brief_sha256,request_ref,number:attempts.length+1,
    },{id});
    return null;
  });
}

export function predictionStudyFeedback(c,route,{predictionContext,capability}) {
  if (!capability.failure) return null;
  const failure=capability.failure;
  const reasons=Array.isArray(failure.reasons)?failure.reasons:[];
  if (!['author_abstained','invalid_author_reply','screen_rejected','insufficient_evidence',
    'author_limit','history_already_screened'].includes(failure.code) || !reasons.length ||
    reasons.length>8 || reasons.some(reason=>typeof reason!=='string' || !reason.trim() || reason.length>512))
    throw Error('Missing bounded prediction screening result');
  const attempts=studyPredictionAttempts(c,route.study_id,route.case_id);
  return {status:capability.status,code:failure.code,reasons,
    screened_history_sha256:digest(predictionContext.history),request_ref:capability.request_ref,
    ...(capability.result_ref && {result_ref:capability.result_ref}),
    attempts_used:attempts.length,attempt_limit:studyPredictionAuthorLimit,
    guidance:'The incumbent remains enrolled. Use this report and the owner feedback to choose an allowed measurement, a source investigation, or another supported acquisition. A new author attempt requires newly released comparable observations and remaining author allowance.'};
}
