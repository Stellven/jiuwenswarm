import {execFileSync} from 'node:child_process';
import {digest} from '../rsi/records/index.js';
import {checkAdmission,summarizeWave,wavePolicy} from './engine-waves.mjs';

const sha=x=>typeof x==='string' && /^[a-f0-9]{64}$/.test(x);
const exact=(obj,keys)=>obj && typeof obj==='object' && !Array.isArray(obj) &&
  Object.keys(obj).length===keys.length && keys.every(k=>Object.hasOwn(obj,k));

const units={tok_s:'tokens/s',ttft_ms:'ms',itl_p50_ms:'ms',itl_p95_ms:'ms',itl_p99_ms:'ms',peak_vram_mib:'MiB'};
export function verifyExperiment(route,request,response) {
  if (response?.schema!=='factory.engine-experiment/1' || !response.request || digest(response.request)!==digest(request) ||
      !sha(response.build_receipt_sha256) || !sha(response.build?.executable_sha256) ||
      !/^[a-f0-9]{40}(?:[a-f0-9]{24})?$/.test(response.build?.head_tree) || !sha(response.build?.build_key) ||
      typeof response.report_json!=='string' || digest(response.report_json)!==response.report_sha256)
    throw Error('Factory receipt does not match the dispatched job or report');
  const report=JSON.parse(response.report_json);
  if (request.cross_run_decision) {
    checkAdmission(request,response.scheduler);
    if (![report.model_sha256,report.workloads_sha256,report.reference_sha256].every(sha) ||
        route.gpu_uuid!==report.gpu_uuid || route.head_tree!==response.build.head_tree ||
        route.executable_sha256!==response.build.executable_sha256)
      throw Error('Missing or mismatched wave input or GPU identity');
  }
  if (!exact(report?.workloads,route.workloads) || !exact(report.parity_by_workload,route.workloads) ||
      typeof report.stable!=='boolean' || !sha(report.samples_sha256))
    throw Error('Incomplete Lab workload evidence');
  if (report.first_seen) {
    const {by_workload,parity_by_workload,tok_s,drafted,accepted}=report.first_seen;
    if (!exact(by_workload,route.workloads) || !exact(parity_by_workload,route.workloads) ||
        !route.workloads.every(k=>Number.isFinite(by_workload[k]) && by_workload[k]>0 &&
          typeof parity_by_workload[k]==='boolean' && (parity_by_workload[k] || report.parity_by_workload[k]===false)) ||
        !Number.isFinite(tok_s) || Math.abs(route.workloads.reduce((a,k)=>a+by_workload[k],0)/route.workloads.length-tok_s)>1e-6 ||
        !Number.isSafeInteger(drafted) || !Number.isSafeInteger(accepted) || accepted<0 || accepted>drafted)
      throw Error('Invalid unprimed Lab measurement');
  }
  const results=[],checks=[];
  function add(metric,value,workload,pointer) {
    if (!Number.isFinite(value) || value<0 || (['tok_s','peak_vram_mib'].includes(metric) && value===0))
      throw Error('Invalid Lab measurement: '+metric);
    results.push({test_id:'engine-experiment',metric,value,unit:units[metric],workload,pointer});
  }
  add('tok_s',report.tok_s,'mean','/tok_s');
  add('peak_vram_mib',report.peak_vram_mib,'aggregate','/peak_vram_mib');
  for (const name of route.workloads) {
    const row=report.workloads[name], pass=report.parity_by_workload[name];
    if (typeof pass!=='boolean') throw Error('Missing exact output check');
    checks.push({test_id:'engine-experiment',check:'exact_greedy_tokens_text_stop',workload:name,
      verdict:pass?'pass':'fail',pointer:'/parity_by_workload/'+name});
    for (const metric of ['tok_s','ttft_ms','itl_p95_ms','itl_p50_ms','itl_p99_ms']) {
      if (['itl_p50_ms','itl_p99_ms'].includes(metric) && !Object.hasOwn(row,metric)) continue;
      add(metric,row[metric],name,'/workloads/'+name+'/'+metric);
    }
  }
  const mean=route.workloads.reduce((n,k)=>n+report.workloads[k].tok_s,0)/route.workloads.length;
  if (Math.abs(mean-report.tok_s)>1e-6*Math.max(mean,1)) throw Error('Inconsistent Lab throughput');
  checks.push({test_id:'engine-experiment',check:'stable',verdict:report.stable?'pass':'fail',pointer:'/stable'});
  return {results,checks,report,correct:checks.every(check=>check.verdict==='pass')};
}

export function priorWaves(c,route,request) {
  const pins=request.experiment?.input_pins;
  if (!pins || !['model_sha256','workloads_sha256','reference_sha256'].every(key=>sha(pins[key])))
    throw Error('Cross-run enrollment needs a measured case with pinned inputs');
  const rows=c.store.db.prepare("SELECT payload FROM events WHERE type IN ('engine_experiment_received','engine_lab_seeded') AND json_extract(payload,'$.case_id')=? AND json_extract(payload,'$.factory_id')=? ORDER BY seq")
    .all(route.case_id,c.factoryId);
  const history=[], panels={};
  const receipt=c.store.db.prepare("SELECT payload FROM events WHERE id=?");
  const policy=route.standard_learning;
  let wave=0;
  const source=c.store.resolve(request.source_ref).payload.content;
  // After a source trial the operator can re-enroll the unchanged parent.
  const parentBuild=request.experiment.source_candidate?.build;
  const selectedBinary=parentBuild && parentBuild.parent_head_tree===route.head_tree &&
    parentBuild.parent_executable_sha256===route.executable_sha256 ?
    parentBuild.parent_executable_sha256:source.setup.executable_sha256;
  for (const row of rows) {
    const event=JSON.parse(row.payload);
    const response=c.store.resolve(event.receipt).payload.content;
    const job=response.request;
    wave=Math.max(wave,job.cross_run_decision?.wave??0);
    if (job.case_id!==route.case_id || job.factory_id!==c.factoryId || job.job_id!==event.job_id ||
        (response.managed?.report_sha256??response.report_sha256)!==event.report_sha256)
      throw Error('Unbound historical wave receipt');
    const report=JSON.parse(response.report_json);
    if (response.build.head_tree!==route.head_tree || response.build.executable_sha256!==selectedBinary ||
        Object.entries(pins).some(([key,value])=>report[key]!==value) ||
        (job.cross_run_decision && (route.executable_sha256!==response.build.executable_sha256 ||
          route.gpu_uuid!==report.gpu_uuid))) continue;
    const {correct}=verifyExperiment(route,job,response);
    if (job.cross_run_decision?.prediction) {
      const prior=receipt.get('engine-prediction-recorded/'+job.job_id);
      const released=prior && JSON.parse(prior.payload);
      if (!released || released.factory_id!==c.factoryId || released.case_id!==route.case_id ||
          released.decision_digest!==job.cross_run_decision.prediction.decision_digest ||
          released.report_sha256!==event.report_sha256 || released.correct!==correct)
        throw Error('Prediction history contains an unreleased or mismatched Lab outcome');
    }
    const item={...summarizeWave(response,report,correct),report_sha256:event.report_sha256};
    if (policy && (item.wave>policy.after_wave || item.report_sha256===policy.anchor))
      panels[item.report_sha256]=Object.fromEntries(Object.entries(report.workloads).map(([k,v])=>[k,v.tok_s]));
    history.push(item);
  }
  const comparable=history.filter(row=>row.wave>0);
  const hasParent=comparable.some(row=>row.correct);
  let selected=hasParent?comparable:history;
  if (policy) selected=JSON.parse(execFileSync(process.env.RSI_MANAGED_PYTHON||'python3',
    ['-B','-m','jiuwenswarm.factory.engine_learning'],{
      cwd:new URL('../../../',import.meta.url),input:JSON.stringify({history:selected,policy,panels}),encoding:'utf8',timeout:15000,maxBuffer:1048576}));
  wavePolicy(selected);
  return {wave_history:selected,wave,seed_only:!hasParent};
}
