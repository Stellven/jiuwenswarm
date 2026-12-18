import {digest} from '../rsi/records/index.js';

// History belongs to a case, immutable input set and build. Never use a failed
// parity check as a parent, even if it was the fastest observation.
export function summarizeWave(response,report,correct) {
  return {report_sha256:response.report_sha256,recipe:response.request.recipe,
    correct,tok_s:report.tok_s,peak_vram_mib:report.peak_vram_mib,
    engaged:report.verification?.engaged??null,
    ...(report.first_seen && {first_seen_tok_s:report.first_seen.tok_s,
      first_seen_drafted:report.first_seen.drafted,first_seen_accepted:report.first_seen.accepted}),
    ...(report.cpu_profile?.status==='measured' && {instrumented:true}),
    ...(report.cpu_profile?.status==='measured' && report.cuda_op_probe?.status==='measured' &&
      report.cuda_op_probe.top_ops?.length>0 && {gpu_profiled:true}),
    wave:response.request.cross_run_decision?.wave??0};
}

export function wavePolicy(history) {
  const passing=history.filter(row=>row.correct && row.promotion?.eligible!==false);
  // Throughput is the primary objective. Minimize memory on ties, then keep the incumbent.
  const best=rows=>rows.reduce((a,b)=>!a || b.tok_s>a.tok_s ||
    (b.tok_s===a.tok_s && b.peak_vram_mib<a.peak_vram_mib)?b:a,null);
  // Keep older observations for prediction and repeat exclusion, but ground a
  // source edit in comparable, instrumented measurements when available.
  const sampled=passing.filter(row=>row.instrumented);
  const profiled=sampled.filter(row=>row.gpu_profiled);
  const parent=best(profiled.length?profiled:sampled.length?sampled:passing);
  if (!parent) throw Error('No verified parity-passing parent for this wave');
  const previous=best(history.slice(0,-2).filter(row=>row.correct && row.promotion?.eligible!==false && (!sampled.length || row.instrumented) &&
    (!profiled.length || row.gpu_profiled)));
  const saturated=previous && parent.tok_s<previous.tok_s*1.02;
  const strategy=!history.at(-1).correct?'recover-parity':saturated?'shift-exploration':'refine-parent';
  return {parent,strategy};
}

const choices=recipe=>({flash_attention:recipe.flash_attention?'on':'off',
  speculation:recipe.speculation?digest(recipe.speculation):'disabled'});

export function waveDecision(history,wave,recipe) {
  const {parent,strategy}=wavePolicy(history);
  const base=parent.recipe;
  const parent_winner=choices(base);
  const dimension_shape={C:base.flash_attention===recipe.flash_attention?1:2,D:1,
    R:parent_winner.speculation===choices(recipe).speculation?1:2};
  return {wave,parent_recipe:base,parent_report_sha256:parent.report_sha256,
    execution_constraints:{parent_winner,dimension_shape},strategy,
    excluded_recipes:history.filter(row=>!row.correct || row.tok_s<parent.tok_s ||
      (row.recipe.speculation && row.engaged===false)).filter(row=>row!==parent).map(row=>row.recipe)};
}

function sourceDecision({build,parent,wave}) {
  const {head_tree,parent_head_tree,cc_sha256,bundle_sha256}=build;
  return {wave,parent_recipe:parent.recipe,parent_report_sha256:parent.report_sha256,
    source:{head_tree,parent_head_tree,cc_sha256,bundle_sha256},strategy:'source-candidate',excluded_recipes:[],
    execution_constraints:{parent_winner:{...choices(parent.recipe),source_tree:parent_head_tree},dimension_shape:{C:2,D:1,R:1}}};
}

export function sourceJob(selection) {
  const packet={schema:'rsi.engine-experiment/2',case_id:selection.case_id,factory_id:selection.factory_id,
    config_sha256:selection.build.config_sha256,proposal_sha256:selection.proposal_ref.sha256,
    parent_report_sha256:selection.report_sha256,recipe:selection.parent.recipe,
    cross_run_decision:sourceDecision(selection)};
  return {...packet,job_id:digest(packet)};
}

export function checkAdmission(job,ack) {
  const decision=job.cross_run_decision;
  const parent=choices(decision.parent_recipe),candidate=choices(job.recipe);
  if (decision.source) {
    parent.source_tree=decision.source.parent_head_tree;
    candidate.source_tree=decision.source.head_tree;
  }
  if (!ack || ack.job_id!==job.job_id || ack.wave!==decision.wave || ack.decision_sha256!==digest(decision) ||
      ack.parent_report_sha256!==decision.parent_report_sha256 ||
      digest(ack.selected??null)!==digest({parent,candidate}) ||
      digest(ack.recipe??null)!==digest(job.recipe) ||
      digest(ack.execution_constraints??null)!==digest(decision.execution_constraints))
    throw Error('Scheduler acknowledgement differs from the dispatched wave');
}
