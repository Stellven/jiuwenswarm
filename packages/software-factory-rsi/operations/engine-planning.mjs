import {spawnSync} from 'node:child_process';
import {wavePolicy} from './engine-waves.mjs';
import {digest} from '../rsi/records/index.js';

const SCHEMA='rsi.engine-plan-policy/1';
const MIN_BATCHES=2;

// Changing any field except the batch opens a new activation question.
function condition({flash_attention,speculation}) {
  if (!speculation) return null;
  const {mode,lookup,exact}=speculation;
  return {mode,lookup,exact,flash_attention,...(speculation.tuning && {tuning:speculation.tuning})};
}

function groups(history) {
  const observations=new Map();
  const replay={would_defer:0,inactive:0,contradictions:0};
  for (const row of history) {
    const when=condition(row.recipe);
    if (!when || !row.correct || typeof row.engaged!=='boolean') continue;
    const id=digest(when);
    let state=observations.get(id);
    if (!state) {
      state={when,batches:new Map(),active:[]};
      observations.set(id,state);
    }
    const batch=row.recipe.speculation.batch;
    // Evaluate the rule before revealing this observation. Any positive
    // activation, even from older telemetry, vetoes this generalization.
    if (row.instrumented && state.batches.size>=MIN_BATCHES && !state.active.length &&
        !state.batches.has(batch)) {
      replay.would_defer++;
      if (row.engaged) replay.contradictions++;
      else replay.inactive++;
    }
    if (row.engaged) state.active.push(row.report_sha256);
    else if (row.instrumented && !state.batches.has(batch)) state.batches.set(batch,row.report_sha256);
  }
  return {observations,replay};
}

// A prior cannot borrow another device's diagnosis, even on the same model.
// Only the enrolled Lab report can supply the failed build list and Tier 3 coverage.
export function verifyLabPriors(enrollment,priors) {
  const feedback=enrollment.autonomous.lab_feedback;
  const ctx=feedback?.profile?.context;
  const prior=feedback?.prior;
  if (!ctx || !prior || priors.case_id!==enrollment.case_id || priors.report_sha256!==prior.report_sha256 ||
      ctx.parent_sha256!==(prior.gui_profile_parent??prior.report_sha256) ||
      ctx.candidate_id!==prior.winner?.id || ctx.gpu_uuid!==enrollment.gpu_uuid ||
      ctx.executable_sha256!==enrollment.executable_sha256 ||
      priors.nsys!==feedback.profile.tier3a?.status || priors.ncu!==feedback.profile.tier3b?.status ||
      !Array.isArray(priors.build_failed) || digest(priors.build_failed)!==digest(prior.build_failed) ||
      !Array.isArray(priors.receipts) || !priors.receipts.length ||
      priors.receipts.some(row=>row.model_id!==ctx.model_sha256 || row.target_profile!==ctx.target_profile ||
        row.base_commit!==prior.winner?.base_commit || row.evidence_ids?.[5]!==feedback.profile_sha256 ||
        row.evidence_ids?.[6]!==prior.report_sha256))
    throw Error('Prior tactics do not match the enrolled Lab report, build and device profile');
}

export function compilePlan(enrollment,history,proposal) {
  const grant=enrollment.autonomous.planning;
  if (grant?.schema!==SCHEMA || !grant.approval_id ||
      grant.approval_id!==enrollment.prediction.grant.approval_id)
    throw Error('Missing campaign-bound planning approval');
  const generation=grant.generation;
  if (!generation) return derivePlan(enrollment,history);
  if (generation.schema!=='factory.runtime-generator/1' || enrollment.autonomous.ranked_cuda ||
      !enrollment.autonomous.unattended || !proposal?.ref?.sha256)
    throw Error('Factory generation requires a bound proposal and a locked engine');
  const {parent}=wavePolicy(history);
  const {axes,priors}=generation;
  if (priors) verifyLabPriors(enrollment,priors);
  const requested=proposal.proposal.factory_axes??[];
  const compiled=spawnSync(process.env.RSI_MANAGED_PYTHON||'python3',
    ['-B','-m','jiuwenswarm.factory.engine_generation'],{
      cwd:new URL('../../../',import.meta.url),input:JSON.stringify({history,parent,axes,requested,priors,exploration:generation.exploration,
        preference:proposal.proposal.objective??'first_seen'}),encoding:'utf8',timeout:15000,maxBuffer:1048576});
  if (compiled.status!==0) throw Error('Factory generator rejected the rule: '+(compiled.stderr??compiled.error).toString().slice(-450));
  const {recipes,program}=JSON.parse(compiled.stdout);
  const plan=derivePlan({...enrollment,prediction:{...enrollment.prediction,recipes}},history);
  const generator={...program,axes,proposal_sha256:proposal.ref.sha256,revision:digest(program),
    menu_sha256:digest(recipes),parent_tok_s:parent.tok_s};
  plan.policy.generator=generator;
  plan.policy.revision=digest([plan.policy.program,generator.revision]);
  plan.summary={...plan.summary,generator,revision:plan.policy.revision,policy_sha256:digest(plan.policy)};
  return plan;
}

// Archived qualification calls the pure compiler without a live activation.
export function derivePlan(enrollment,history) {
  const grant=enrollment.autonomous?.planning;
  const scope={case_id:enrollment.case_id,factory_id:enrollment.factory_id,
    source:enrollment.head_tree,executable:enrollment.executable_sha256,
    gpu:enrollment.gpu_uuid,config:enrollment.config_sha256,
    campaign:enrollment.prediction.campaign_id,approval:grant?.approval_id??null};
  const {observations,replay}=groups(history);
  const rules=[],revoked=[];
  for (const state of observations.values()) {
    if (state.batches.size<MIN_BATCHES) continue;
    const witnesses=[...state.batches].map(([batch,report_sha256])=>({batch,report_sha256}));
    if (state.active.length) revoked.push({when:state.when,witnesses,contradictions:state.active});
    else rules.push({op:'defer_batch_variants',when:state.when,witnesses});
  }
  // Keep the executable revision stable as corroborating receipts arrive.
  // Seal the exact derivation and effect separately at every planning boundary.
  const program={schema:SCHEMA,scope,clauses:rules.map(({op,when})=>({op,when}))};
  const revision=digest(program);
  const blocked=new Map(program.clauses.map(({when},index)=>[digest(when),index]));
  const attempted=new Set(history.map(row=>digest(row.recipe)));
  const remaining=enrollment.prediction.recipes.filter(recipe=>!attempted.has(digest(recipe)));
  const eligible=[],deferred=[];
  for (const recipe of remaining) {
    const index=blocked.get(digest(condition(recipe)));
    if (index===undefined) eligible.push(recipe);
    else deferred.push({recipe,clause:index});
  }
  const policy={program,revision,rules,revoked,replay,history_sha256:digest(history),
    remaining_sha256:digest(remaining),eligible_sha256:digest(eligible),deferred};
  const summary={revision,policy_sha256:digest(policy),eligible:eligible.length,untested:remaining.length,
    deferred:deferred.length,rule_count:rules.length,revoked:revoked.length,
    inactive_settings:rules.slice(0,8).map(r=>r.when),replay};
  return {eligible,policy,summary};
}

// Prepare a finite menu before enrollment. Never invent a new mode, build,
// precision, flash setting or batch size. Only interpolate lookup between two
// settings whose other fields are identical, and only when a plan is short.
export function proposeMenu(enrollment,history,jobs) {
  if (!Number.isSafeInteger(jobs) || jobs<1 || jobs>32) throw Error('Invalid planning budget');
  const recipes=enrollment.prediction.recipes;
  const {eligible,policy}=derivePlan(enrollment,history);
  const additions=[];
  if (eligible.length<jobs) {
    const families=new Map();
    for (const recipe of recipes) {
      if (!recipe.speculation) continue;
      const {lookup,...fixed}=recipe.speculation;
      const key=digest([recipe.flash_attention,fixed]);
      if (!families.has(key)) families.set(key,new Map());
      families.get(key).set(lookup,recipe);
    }
    const seen=new Set([...history.map(item=>digest(item.recipe)),...recipes.map(digest)]);
    const deferred=new Set(policy.rules.map(rule=>digest(rule.when)));
    for (const family of families.values()) {
      const sizes=[...family.keys()].sort((a,b)=>a-b);
      for (const [index,lower] of sizes.slice(0,-1).entries()) {
        const higher=sizes[index+1];
        const lookup=Math.floor((lower+higher)/2);
        const parent=family.get(lower);
        const trial={...parent,speculation:{...parent.speculation,lookup}};
        if (seen.has(digest(trial)) || deferred.has(digest(condition(trial)))) continue;
        seen.add(digest(trial));
        additions.push(trial);
      }
    }
  }
  return {recipes:[...recipes,...additions],evidence:{schema:'rsi.engine-search-menu/1',
    inputs:recipes.length,untested_eligible:eligible.length,jobs,history_sha256:policy.history_sha256,
    initial_menu_sha256:digest(recipes),additions_sha256:digest(additions),added:additions.length}};
}

export function verifyMenu(enrollment,history) {
  const expansion=enrollment.autonomous.planning?.expansion;
  if (!expansion) return;
  const {recipes}=enrollment.prediction;
  const initial={...enrollment,prediction:{...enrollment.prediction,recipes:recipes.slice(0,expansion.inputs)}};
  const proposal=proposeMenu(initial,history,enrollment.max_jobs);
  if (digest(proposal.evidence)!==digest(expansion) || digest(proposal.recipes)!==digest(recipes))
    throw Error('Search menu differs from the measured planning shortfall');
}
