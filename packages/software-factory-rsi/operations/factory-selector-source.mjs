import {digest} from '../rsi/records/index.js';

export const selectorSourceVersion='rsi.factory-selector-source/1';

export function selectorSourceRequested(proposal) {
  const strategy=proposal?.strategy;
  if (strategy?.action!=='retrieve_evidence' || strategy.inquiry) return false;
  const text=[strategy.rationale,strategy.validation,proposal.change,proposal.evaluation].join(' ');
  return /\b(selector|rank(?:ing|er)?|policy|predicate|promotion|folds?)\b/i.test(text) &&
    /\b(source|implementation|code|predicate|threshold|_rank_methods|forecast errors?|gain test)\b/i.test(text);
}

export const selectorSourceKey=(factoryId,pin,caseId,reportSha,selectionRef,decisionSha)=>
  digest([selectorSourceVersion,factoryId,pin,caseId,reportSha,selectionRef.sha256,decisionSha]);

export function checkSelectorSource(result,selection,route) {
  const sha=value=>typeof value==='string' && /^[a-f0-9]{64}$/.test(value);
  const same=(a,b)=>digest(a)===digest(b);
  if (result.status!=='verified' || result.schema!==selectorSourceVersion || result.case_id!==route.case_id ||
      result.decision_sha256!==selection.decision_sha256 || result.boundary_number!==selection.boundary_number ||
      !same(result.controller,route.prediction_context.expected_policy) ||
      !same(result.controller,selection.ranking_diagnostics.controller) ||
      !same(result.approved_policies,selection.ranking_diagnostics.approved_policies) ||
      !same(result.effective_policy,selection.ranking_diagnostics.policy) || !Array.isArray(result.sources) ||
      result.sources.length!==3 || !result.sources.every(source=>sha(source.sha256) &&
        /^jiuwenswarm\/factory\/[a-z_]+\.py$/.test(source.path) &&
        Array.isArray(source.excerpts) && source.excerpts.every(excerpt=>
          Number.isSafeInteger(excerpt.line) && typeof excerpt.source==='string' && excerpt.source.length<=8000)) ||
      !Array.isArray(result.trace?.prior_rows) || result.trace.prior_rows.length!==selection.history_count)
    throw Error('Selector source evidence differs from the authenticated Factory decision');
  return result;
}

export function selectorSourceBrief(result,selection,source_ref) {
  const {controller,approved_policies,effective_policy,trace}=result;
  const adaptive=result.sources.find(source=>source.path.endsWith('/prediction_adaptive.py'));
  const predicate=adaptive.excerpts.find(excerpt=>excerpt.symbol==='_rank_methods');
  const error_formula=adaptive.excerpts.find(excerpt=>excerpt.symbol==='_relative_error');
  return {status:'verified',schema:selectorSourceVersion,case_id:result.case_id,
    report_sha256:selection.report_sha256,decision_sha256:result.decision_sha256,
    selection_ref:selection.selection_ref,source_ref,controller,approved_policies,effective_policy,
    source_fingerprints:result.sources.map(({path,sha256,excerpts})=>
      ({path,sha256,symbols:excerpts.map(({symbol,line})=>({symbol,line}))})),
    rank:{rule:trace.rule,comparisons:trace.comparisons,folds:trace.folds,reason:trace.reason,
      predicate,error_formula,
      evidence_scope:trace.replay_scope},
    training_summary:{prior_receipts:trace.prior_rows.length,passing_training_rows:trace.passing_count},
    next_step:'Use the verified predicate and arithmetic to select the next eligible acquisition. The scoped artifact contains the exact source excerpts and chronological receipts.'};
}
