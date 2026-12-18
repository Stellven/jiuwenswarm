import {digest} from '../rsi/records/index.js';
import {nativeLabMeasurement} from './lab-artifact-source.mjs';

export const nativeRetrievalPlaceholderKey=proposal=>digest([proposal.case_id,proposal.ref,'retrieve_evidence']);

const nativeFiles={measurement:nativeLabMeasurement,samples:'engine-experiment-samples.json',
  response:'engine-experiment-response.json',build:'engine-experiment-build.json'};
const sha=value=>typeof value==='string' && /^[a-f0-9]{64}$/.test(value);
const same=(a,b)=>digest(a)===digest(b);
const equalNumber=(a,b)=>Number.isFinite(a) && Number.isFinite(b) && Math.abs(a-b)<=1e-6;
const finite=value=>Number.isFinite(value) && value>=0;
const mean=values=>values.reduce((total,value)=>total+value,0)/values.length;
const pointer=name=>name.replaceAll('~','~0').replaceAll('/','~1');
const knownStatus=value=>['measured','unavailable','unsupported','insufficient_samples','partial'].includes(value)?value:'not_established';

function requireEvidence(check,reason) {
  if (!check) throw Error('Native Lab evidence mismatch: '+reason);
}

function sampleRate(sample) {
  const itl=sample?.itl_ms;
  requireEvidence(Array.isArray(sample?.tokens) && Array.isArray(itl) &&
    itl.length>0 && itl.length===sample.tokens.length-1 && itl.every(finite),'client inter-token intervals');
  const duration=itl.reduce((total,value)=>total+value,0);
  requireEvidence(duration>0 && finite(sample.ttft_ms),'positive client decode interval and TTFT');
  return 1000*itl.length/duration;
}

async function attachment(source,envelope,name) {
  const refs=envelope.files.filter(file=>file.name===name);
  const bodyRefs=envelope.body.files.filter(file=>file.name===name);
  requireEvidence(refs.length===1 && bodyRefs.length===1 && sha(refs[0].sha256) &&
    refs[0].sha256===bodyRefs[0].sha256 && refs[0].size===bodyRefs[0].size,name+' declaration');
  const bytes=await source.document(refs[0].sha256);
  requireEvidence(bytes.length===refs[0].size,name+' length');
  return {doc:JSON.parse(bytes),sha256:refs[0].sha256,attachment:name};
}

function projection(report,measurement,samples) {
  if (report.timing!=='client_stream') return {verified:false,reason:'Native report does not declare the client-stream protocol.'};
  const workloads=Object.keys(report.workloads).sort();
  requireEvidence(workloads.length>0 && same(workloads,Object.keys(samples).sort()),'sample workload panel');
  const repeated=workloads.map(name=>{
    const runs=samples[name];
    requireEvidence(Array.isArray(runs) && runs.length>=2 &&
      runs.every(row=>row.timing==='client_stream' && equalNumber(row.tok_s,sampleRate(row))),name+' repeated stream samples');
    const tok_s=mean(runs.map(row=>row.tok_s));
    requireEvidence(equalNumber(tok_s,report.workloads[name].tok_s),name+' repeated aggregate');
    return {name,samples:runs.length,tok_s,ttft_ms:report.workloads[name].ttft_ms};
  });
  requireEvidence(equalNumber(mean(repeated.map(row=>row.tok_s)),report.tok_s),'mean workload decode rate');
  let first_seen={available:false,reason:'No separate first-seen samples were declared in this native measurement.'};
  if (report.first_seen || measurement.first_seen_samples) {
    const panel=measurement.first_seen_samples;
    requireEvidence(report.first_seen && panel && same(Object.keys(panel).sort(),workloads),'first-seen panel');
    const rates=workloads.map(name=>{
      const runs=panel[name];
      requireEvidence(Array.isArray(runs) && runs.length===1 && !Object.hasOwn(runs[0],'completion'),name+' unprimed stream');
      const tok_s=sampleRate(runs[0]);
      requireEvidence(equalNumber(tok_s,report.first_seen.by_workload[name]),name+' first-seen rate');
      return {name,tok_s,parity:report.first_seen.parity_by_workload[name]===true};
    });
    requireEvidence(equalNumber(mean(rates.map(row=>row.tok_s)),report.first_seen.tok_s),'first-seen aggregate');
    first_seen={available:true,tok_s:report.first_seen.tok_s,workloads:rates,
      boundary:'Separate server process, no warm-up, one SSE stream per workload in panel order under the same lease.'};
  }
  return {verified:true,decode_tok_s:report.tok_s,workloads:repeated,first_seen,
    clock:'Client monotonic clock at token-bearing SSE frames. TTFT is request start to first token. Decode is token intervals from first to last, excluding request/prefill and stop frame.',
    aggregation:'Each stream uses 1000 × (token count − 1) ÷ sum of client inter-token milliseconds. Average repeats within each workload, then average workload means equally.',
    repeated_protocol:'Warm the separate repeated-pass server, then pair a completion with each measured stream. These samples do not establish GPU kernel latency.',
    producer:'jiuwenswarm/factory/engine_experiment_lab.py (_collect, _stream_sample, _run, _compare, first_seen_metrics)'};
}

function profiles(measurement,report,receipt) {
  const cpu=report.cpu_profile, cuda=report.cuda_op_probe, trace=measurement.cuda_op_trace;
  const cpuStatus=knownStatus(cpu?.status), cudaStatus=knownStatus(cuda?.status);
  if (trace || cuda?.trace_sha256)
    requireEvidence(typeof trace==='string' && digest(trace)===cuda?.trace_sha256 &&
      cuda.gpu_uuid===report.gpu_uuid && cuda.executable_sha256===receipt.build.executable_sha256 &&
      cuda.model_sha256===report.model_sha256 && cuda.workloads_sha256===report.workloads_sha256,
    'CUDA diagnostic trace digest and subject');
  return {
    cpu:{status:cpuStatus,sampler_sha256:sha(cpu?.sampler_sha256)?cpu.sampler_sha256:null,
      code_gen_sampled:Boolean(cpu?.workloads?.code_gen),
      scope:cpuStatus==='measured'?'Repeated-pass Linux thread CPU clock sampling. It has no GPU timeline and grants no CPU/GPU synchronization evidence.':
        'No measured repeated-pass CPU sampling is established by the report.'},
    cuda:{status:cudaStatus,workload:typeof cuda?.workload_id==='string'?cuda.workload_id:null,
      graph_disabled:cuda?.cuda_graphs===false,trace_sha256:sha(cuda?.trace_sha256)?cuda.trace_sha256:null,
      scope:cudaStatus==='measured' && cuda?.cuda_graphs===false?'Separate graph-disabled single-token operator diagnostic. It cannot establish graph-enabled repeated-stream timing or a synchronized CPU/GPU timeline.':
        'No measured graph-disabled operator trace is established by the report.'},
    synchronized_normal_code_gen_trace:{available:false,
      reason:'The native engine report carries separate CPU sampling and CUDA diagnostic fields. It declares no synchronized production-mode CPU/GPU timeline.'},
  };
}

export async function retrieveNativeEvidence(source,scope) {
  if (!source) return {status:'unavailable',reason:'The enrolled Lab artifact archive is not configured.'};
  try {
    const envelope=JSON.parse(await source.document(scope.report_sha256));
    const body=envelope.body, admission=body?.admission;
    requireEvidence(envelope.type==='report' && envelope.sender==='lab' && envelope.request_id===scope.request_id &&
      body?.request_id===scope.request_id && body.package_id===scope.package_id && body.outcome==='completed' &&
      admission?.decision==='admitted' && admission.request_id===scope.request_id &&
      admission.package_id===scope.package_id && admission.release_digest===scope.release_digest &&
      admission.contract_sha256===body.contract?.sha256 && sha(body.contract?.sha256),'official envelope identity and release admission');
    const refs=Object.fromEntries(await Promise.all(Object.entries(nativeFiles).map(async ([key,name])=>
      [key,await attachment(source,envelope,name)])));
    const response=refs.response.doc, measurement=refs.measurement.doc, build=refs.build.doc;
    const report=JSON.parse(response.report_json), link=JSON.parse(body.sections.engine_experiment);
    requireEvidence(response.delivery.request_id===scope.request_id && response.delivery.package_id===scope.package_id &&
      response.delivery.release_digest===scope.release_digest && response.build_receipt_sha256===refs.build.sha256 &&
      digest(response.report_json)===response.report_sha256 && link.report_sha256===response.report_sha256 &&
      link.job_id===response.request.job_id && link.executable_sha256===scope.engine_id &&
      [measurement.executable_sha256,response.build.executable_sha256,build.executable_sha256].every(hash=>hash===scope.engine_id) &&
      build.head_tree===response.build.head_tree && build.build_key===response.build.build_key &&
      Object.entries(report).every(([key,value])=>Object.hasOwn(measurement,key) && same(measurement[key],value)) &&
      report.samples_sha256===refs.samples.sha256,'worker receipt, build, measurement and raw sample pins');
    const metric=body.results.findIndex(row=>row.test_id==='aggregate' && row.metric==='decode_tokens_per_second' &&
      row.unit==='tokens/s' && row.arm==='candidate');
    requireEvidence(metric>=0 && equalNumber(body.results[metric].value,report.tok_s),'official aggregate');
    const checks=Object.fromEntries(body.checks.map(row=>[row.test_id,row.verdict]));
    requireEvidence(checks.stable===(report.stable?'pass':'fail') &&
      Object.entries(report.parity_by_workload).every(([name,passed])=>
        checks['exact_greedy_tokens_text_stop.'+name]===(passed?'pass':'fail')) &&
      report.parity===Object.values(report.parity_by_workload).every(value=>value===true),'official parity and stability checks');
    const timing=projection(report,measurement,refs.samples.doc);
    const sources=Object.fromEntries(Object.entries(refs).map(([key,{sha256,attachment}])=>[key,{sha256,attachment}]));
    return {status:'verified',...scope,sources,
      citations:{official_decode:'/body/results/'+metric,repeated:'samples:/'+pointer(Object.keys(report.workloads)[0]),
        repeated_summary:'measurement:/workloads',first_seen:'measurement:/first_seen_samples',cpu:'measurement:/cpu_profile',
        cuda:'measurement:/cuda_op_probe',quality:'/body/checks'},
      device:{gpu_uuid:report.gpu_uuid,executable_sha256:scope.engine_id,model_sha256:report.model_sha256,
        workloads_sha256:report.workloads_sha256,reference_sha256:report.reference_sha256},
      quality:{parity:report.parity,stable:report.stable,workloads:report.parity_by_workload},
      timing,profiles:profiles(measurement,report,response),
      comparator_note:'The pre-enrolled fixed control measures the same client protocol on its pinned engine, workload and GPU. A synchronized CPU/GPU trace is a separate investigation.'};
  } catch(error) {
    if (error.code==='ENOENT') return {status:'unavailable',reason:'The exact official report or one of its declared native attachments is missing from the enrolled archive.'};
    throw error;
  }
}
