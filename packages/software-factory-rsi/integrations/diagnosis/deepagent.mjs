import {spawn,execFile} from 'node:child_process';
import {createInterface} from 'node:readline';
import {fileURLToPath} from 'node:url';
import {publicSearchTerms,webSearchEnabled} from './web-search.mjs';

const worker=fileURLToPath(new URL('./deepagent_worker.py',import.meta.url));
const python=()=>process.env.RSI_DEEPAGENT_PYTHON || (process.platform==='win32'?'python':'python3');
export function diagnosisRuntime() {
  const mode=process.env.RSI_DIAGNOSIS_RUNTIME ?? 'codex';
  if (!['deepagent','codex'].includes(mode)) throw Error('Unknown RSI_DIAGNOSIS_RUNTIME');
  return mode;
}
export function checkDeepAgent() {
  return new Promise((resolve,reject)=>execFile(python(),[worker,'--check'],{timeout:20000,windowsHide:true},
    err=>err?reject(Error('DeepAgent needs its Python SDK and configured Factory model endpoint.')):resolve()));
}

export function diagnosisReader({tools,webSearch,factoryQA,reportQA,active,role='diagnosis'},read) {
  const limits=new Map();
  if (role==='factory_qa' && tools) {
    limits.set('read_factory_inventory',512);
  } else if (role==='diagnosis' && tools) {
    for(const name of ['search_corpus','search_rsi_memory','read_case_evidence']) limits.set(name,512);
    if (webSearch) limits.set('search_web',512);
    limits.set('ask_orchestrator',1024);
    if (reportQA) limits.set('request_lab_qa',2400);
    if (factoryQA) limits.set('ask_factory_qa',8192);
  }
  let reads=0;
  return async msg=>{
    if (msg.type!=='tool' || !limits.has(msg.name)) throw Error('Unauthorized or unknown Diagnosis tool.');
    if (!active()) throw Error('Diagnosis grant expired.');
    const query=typeof msg.argument==='string'?msg.argument.trim():'';
    const limit=limits.get(msg.name);
    if (!query || query.length>limit) return {status:'invalid_argument',error:'Supply a nonempty query of at most '+limit+' characters.'};
    if (msg.name!=='search_web' && ++reads>12) return {status:'read_limit',error:'Use the evidence already returned or request another turn.'};
    try {
      return await read(msg.name,query);
    } catch(error) {
      // A missing provider usage receipt or a permission/integrity error must still stop the turn.
      if (['EAGAIN','EBUSY','SQLITE_BUSY','ETIMEDOUT','ECONNRESET','EAI_AGAIN'].includes(error?.code) ||
          error?.errstr==='database is locked') {
        return {status:'temporarily_unavailable',retryable:true,error:'Evidence reader temporarily unavailable. Retry or report the evidence gap.'};
      }
      throw error;
    }
  };
}

// The host serves only case-scoped read operations. SDK diagnostics go to stderr;
// stdout is reserved for one request/response stream owned by the worker.
export function runDeepAgent(action,read,{tools=true,webSearch=webSearchEnabled(),factoryQA=Boolean(action.factoryQA),prefetchedInventory=false,role='diagnosis'}={}) {
  if (!['diagnosis','factory_qa','report_qa'].includes(role)) throw Error('Unknown RSI agent role');
  const useWeb=role==='diagnosis' && tools && webSearch;
  // A verified Factory page allows one focused lookup followed by a receipt-writing turn.
  const rounds=role==='factory_qa' && prefetchedInventory ? (tools?2:1) : useWeb?Math.max(5,Math.ceil(action.tokenEstimate/2048)):5;
  return new Promise((resolve,reject)=>{
    const child=spawn(python(),[worker],{stdio:['pipe','pipe','ignore'],windowsHide:true});
    const lines=createInterface({input:child.stdout});
    let result,error,bytes=0,chain=Promise.resolve(),closed=false;
    const partial=[];
    const dispatch=diagnosisReader({role,tools,webSearch:useWeb,factoryQA,reportQA:action.reportQA,active:action.active},read);
    function fail(message,cause) {
      error??=new Error(message,{cause});
      child.kill('SIGKILL');
    }
    const timer=setTimeout(()=>fail('DeepAgent diagnosis timed out.'),action.timeout);
    function send(data) {if (!closed && !error) child.stdin.write(JSON.stringify(data)+'\n');}
    child.stdout.on('data',chunk=>{bytes+=chunk.length;if(bytes>action.maxBuffer+32768) fail('DeepAgent response exceeded its limit.');});
    child.stdin.on('error',()=>fail('DeepAgent input interrupted.'));
    child.once('error',()=>fail('Could not start DeepAgent worker.'));
    lines.on('line',line=>{
      chain=chain.then(async()=>{
        if (error || closed) return;
        const msg=JSON.parse(line);
        if (result) throw Error('Unexpected message after DeepAgent receipt');
        if(msg.type==='provider_usage'){
          const m=msg.usage;
          if(msg.index!==partial.length+1 || !['input_tokens','cached_input_tokens','output_tokens'].every(k=>
            Number.isSafeInteger(m?.[k]) && m[k]>=0) || !m.input_tokens || m.cached_input_tokens>m.input_tokens)
            throw Error('Malformed partial receipt');
          partial.push(m);await action.onProviderUsage?.(msg.index,m);return;
        }
        if (msg.type==='result') {result=msg;return;}
        if (msg.type==='budget') {send({authorized:action.active()});return;}
        const response=await dispatch(msg);
        send({response});
      }).catch(err=>{
        const known=['Unauthorized or unknown Diagnosis tool.','Diagnosis grant expired.','Unexpected message after DeepAgent receipt'];
        fail(known.includes(err?.message)?err.message:'Diagnosis worker protocol or evidence integrity check failed.',err);
      });
    });
    child.once('close',async code=>{
      await chain;closed=true;clearTimeout(timer);
      if (error || code!==0 || !result || typeof result.text!=='string' || !Array.isArray(result.calls) ||
          (!result.calls.length && !(result.no_dispatch===true && !partial.length)) || result.calls.length>rounds || (partial.length && JSON.stringify(result.calls)!==JSON.stringify(partial)))
        return reject(Object.assign(error??Error('Missing complete DeepAgent receipt (exit '+code+', confirmed calls '+partial.length+').'),{confirmedProviderCalls:partial}));
      const usage={input_tokens:0,cached_input_tokens:0,output_tokens:0};
      for(const call of result.calls) {
        if (!Object.keys(usage).every(k=>Number.isSafeInteger(call[k]) && call[k]>=0) ||
            call.input_tokens<=0 || call.cached_input_tokens>call.input_tokens) return reject(Error('Invalid DeepAgent usage receipt.'));
        for(const key of Object.keys(usage)) usage[key]+=call[key];
      }
      resolve({text:result.text,usage,providerCalls:result.calls,...(action.captureFinalAnswer && {finalAnswer:result.final_answer})});
    });
    send({role,report_qa:role==='diagnosis' && Boolean(action.reportQA),input:action.input,case_id:action.caseId,signal_diagnosis:role==='diagnosis' && action.signalDiagnosis===true,
      capture_final:action.captureFinalAnswer===true,tools,web_search:useWeb,public_search_terms:useWeb?publicSearchTerms:[],factory_qa:tools && factoryQA,rounds,token_limit:action.tokenEstimate,context_limit:action.maxContext,
      timeout_ms:action.timeout,output_limit:action.maxBuffer,model:action.modelId});
  });
}
