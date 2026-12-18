import {createHash} from 'node:crypto';
import {open,realpath} from 'node:fs/promises';
import path from 'node:path';
import {digest} from '../rsi/records/index.js';

const sha=value=>typeof value==='string' && /^[a-f0-9]{64}$/.test(value);
const limit=8*1024*1024;
export const nativeLabMeasurement='engine-experiment-measurement.json';
function requireMatch(condition,message) {
  if (!condition) throw Error(message);
}

export function validateLabPair(pair) {
  requireMatch(typeof pair?.target==='string' && !!pair.target && sha(pair.workload_sha256) && sha(pair.pack_sha256),'Invalid Lab comparison scope');
  for (const arm of [pair.control,pair.candidate]) {
    requireMatch(/^labrun-[a-f0-9]{24}$/.test(arm?.run_id) && /^sha256:[a-f0-9]{64}$/.test(arm?.manifest_digest) &&
      sha(arm.launch_digest) && sha(arm.executable_sha256) && typeof arm.task_id==='string' && !!arm.task_id,'Invalid enrolled Lab arm');
  }
  requireMatch(pair.control.run_id!==pair.candidate.run_id,'Lab arms must have distinct run identities');
}

export class LabArtifactSource {
  constructor(directory,controlURL) {
    this.directory=path.resolve(directory);
    this.controlURL=controlURL && new URL(controlURL);
  }
  async document(hash) {
    requireMatch(sha(hash),'Invalid Lab document digest');
    const root=await realpath(this.directory), file=path.join(root,hash.slice(0,2),hash);
    requireMatch(await realpath(file)===file,'Lab document outside enrolled archive');
    const handle=await open(file,'r');
    try {
      const stat=await handle.stat();
      requireMatch(stat.isFile() && stat.size>0 && stat.size<=limit,'Lab document exceeds intake bounds');
      const bytes=Buffer.alloc(stat.size);
      let offset=0;
      while(offset<bytes.length) {
        const {bytesRead}=await handle.read(bytes,offset,bytes.length-offset,offset);
        if(!bytesRead) break;
        offset+=bytesRead;
      }
      requireMatch(offset===bytes.length && createHash('sha256').update(bytes).digest('hex')===hash,'Lab document digest mismatch');
      return bytes;
    } finally { await handle.close(); }
  }
  async report(hash,{nativeMeasurement=false}={}) {
    const report=await this.document(hash), envelope=JSON.parse(report);
    const summaries=envelope.files?.filter(f=>f.name==='summary.json')??[];
    const selected=!summaries.length && nativeMeasurement?
      envelope.files?.filter(f=>f.name===nativeLabMeasurement)??[]:summaries;
    requireMatch(envelope.type==='report' && envelope.sender==='lab' && selected.length===1,'Missing enrolled Lab evidence attachment');
    const summary=await this.document(selected[0].sha256);
    requireMatch(selected[0].size===summary.length,'Lab evidence attachment size mismatch');
    return {report,summary};
  }
  async run(pair,role) {
    requireMatch(this.controlURL,'Configure the Lab Control URL for paired comparisons');
    const arm=pair[role];
    const res=await fetch(new URL('/v1/runs/'+arm.run_id,this.controlURL),{redirect:'error',signal:AbortSignal.timeout(5000)});
    if(res.status===404) return null;
    requireMatch(res.ok,'Could not read enrolled Lab run');
    const chunks=[];let size=0;
    for await (const chunk of res.body) {
      size+=chunk.length;
      requireMatch(size<=limit,'Lab run record exceeds intake bounds');
      chunks.push(chunk);
    }
    const run=JSON.parse(Buffer.concat(chunks));
    requireMatch(run.run_id===arm.run_id && run.task_id===arm.task_id && run.target_id===pair.target,'Lab run identity mismatch');
    return run;
  }
  async workload(pair,run) {
    const contract=JSON.parse(await this.document(run.contract_sha256)), ext=contract.extensions?.['factory.lab-loop'];
    const workload={prompts:ext?.prompts,n_predict:ext?.n_predict,context:ext?.context,stream:ext?.stream??false};
    requireMatch(contract.contract_id===run.contract_id && Array.isArray(workload.prompts) && typeof workload.stream==='boolean' &&
      digest(workload)===pair.workload_sha256,'Lab workload contract mismatch');
    return workload;
  }
  async failedProtocol(pair,role,recorded) {
    const run=await this.run(pair,role);
    requireMatch(run && run.run_id===recorded.run_id && run.state===recorded.state && run.request_id===recorded.request_id &&
      run.package_id===recorded.package_id && run.release_digest===recorded.release_digest,'Terminal Lab receipt identity mismatch');
    const workload=await this.workload(pair,run);
    return {run_id:run.run_id,stream:workload.stream,contract_sha256:run.contract_sha256};
  }
  async arm(pair,role) {
    const run=await this.run(pair,role),arm=pair[role];
    if (!run) return null;
    if(run.state!=='reported'){
      if (!['failed','report_invalid','rejected','canceled','cancelled','superseded','publish_failed','timed_out'].includes(run.state)) return null;
      return {role,status:'failed',state:run.state,run_id:run.run_id,task_id:run.task_id,request_id:run.request_id??null,
        package_id:run.package_id??null,release_digest:run.release_digest??null,report_sha256:null,
        summary:run.summary??null,error:run.error??null,problems:run.problems??[]};
    }
    requireMatch(run.report_valid===true && run.outcome==='completed' && sha(run.release_digest) && typeof run.request_id==='string' && typeof run.package_id==='string','Lab run did not complete with a valid report');
    const {report,summary}=await this.report(run.report_sha256), env=JSON.parse(report), body=env.body, adm=body.admission;
    requireMatch(env.request_id===run.request_id && body.request_id===run.request_id && body.package_id===run.package_id &&
      body.contract?.sha256===run.contract_sha256 && body.outcome==='completed' && body.lab?.name===pair.target &&
      adm?.decision==='admitted' && adm.request_id===run.request_id && adm.package_id===run.package_id && adm.contract_sha256===run.contract_sha256 &&
      adm.release_digest===run.release_digest && adm.image?.manifest_digest===arm.manifest_digest && adm.executable_sha256===arm.executable_sha256 &&
      adm.launch_digest===arm.launch_digest && adm.pack?.sha256===pair.pack_sha256,'Lab receipt differs from enrolled arm');
    const workload=await this.workload(pair,run);
    const doc=JSON.parse(summary);
    requireMatch(doc.execution?.release_digest===run.release_digest && doc.execution.launch_digest===arm.launch_digest,'Lab worker execution identity mismatch');
    const summary_sha256=env.files.find(f=>f.name==='summary.json').sha256;
    const metrics=body.results.map((m,i)=>({metric:m.metric,value:m.value,unit:m.unit,workload:m.request??null,test:m.test_id??null,arm:m.arm??null,
      statistic:m.statistic??null,samples:m.samples??[],pointer:'/body/results/'+i,boundary:doc.measurement_semantics?.[m.metric]?.boundary??null,
      timing_source:doc.measurement_semantics?.[m.metric]?.timing_source??null}));
    return {role,status:'measured',run_id:run.run_id,request_id:run.request_id,package_id:run.package_id,release_digest:run.release_digest,manifest_digest:arm.manifest_digest,
      report_sha256:run.report_sha256,summary_sha256,contract_sha256:run.contract_sha256,setup:body.setup??null,checks:body.checks??[],not_run:body.not_run??[],execution_mode:doc.execution.execution_mode??null,
      workload_count:workload.prompts.length,n_predict:workload.n_predict,context:workload.context,stream:workload.stream,
      completion_evidence:(doc.live?.completions??[]).map(x=>({tokens_predicted:x.tokens_predicted??null,stream_sse_received:x.stream_sse_received??null,
        first_nonempty_chunk_index:x.first_nonempty_chunk_index??null})),metrics};
  }
  async comparison(pair) {
    validateLabPair(pair);
    const [control,candidate]=await Promise.all([this.arm(pair,'control'),this.arm(pair,'candidate')]);
    return control && candidate && {target:pair.target,workload_sha256:pair.workload_sha256,pack_sha256:pair.pack_sha256,control,candidate};
  }
}
