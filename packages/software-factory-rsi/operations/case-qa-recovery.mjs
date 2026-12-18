import {execFileSync} from 'node:child_process';
import {readFileSync} from 'node:fs';
import {fileURLToPath} from 'node:url';
import {artifact} from '../integrations/m2/assess.js';
import {digest} from '../rsi/records/index.js';

const zero={input_tokens:0,cached_input_tokens:0,output_tokens:0};
const sha=value=>typeof value==='string' && /^[a-f0-9]{64}$/.test(value);
const wire=value=>typeof value==='string' && /^[a-f0-9]{32}$/.test(value);
const same=(a,b)=>a!=null && b!=null && digest(a)===digest(b);
const noWireReasons=new Set(['factory_inventory_prefetch_failed','provider_context_limit','provider_request_invalid',
  'provider_allowance_denied','provider_intent_unconfirmed','sdk_no_provider_request']);
const pcZeroReasons=new Set(['subscription_preflight_failed','pc_deadline_exhausted','cli_spawn_unavailable',
  'bridge_request_rejected','pc_node_spawn_unavailable']);
const adapterFiles={
  host:'../integrations/diagnosis/deepagent.mjs',
  worker:'../integrations/diagnosis/deepagent_worker.py',
  transport:'../integrations/diagnosis/provider_transport.py',
  factory_qa:'../integrations/diagnosis/factory-qa.mjs',
};

export const qaAdapterFingerprints=()=>Object.fromEntries(Object.entries(adapterFiles)
  .map(([name,file])=>[name,digest(readFileSync(new URL(file,import.meta.url)))]));
const read=(c,id,type)=>{
  const row=c.store.db.prepare('SELECT payload FROM events WHERE id=? AND type=?').get(id,type);
  return row && JSON.parse(row.payload);
};
const rows=(c,type)=>c.store.events({type}).map(event=>event.payload).filter(row=>row.factory_id===c.factoryId);
const recoveryId=key=>'qa-pre-provider-recovery/'+key;
const logicalKey=waitKey=>'case-qa/'+waitKey;
const policyBindingId=key=>'qa-native-policy/'+digest(key);
const repairedId=(key,sha256)=>recoveryId(key)+'/policy/'+sha256;
const workerPath=fileURLToPath(new URL(adapterFiles.worker,import.meta.url));
const policyUrl=new URL('../integrations/diagnosis/policies/factory-qa.md',import.meta.url);

export function readFactoryQAPolicy() {
  const bytes=readFileSync(policyUrl), sha256=digest(bytes);
  try {new TextDecoder('utf-8',{fatal:true}).decode(bytes);}
  catch (error) {
    if (error.code==='ERR_ENCODING_INVALID_ENCODED_DATA') return {status:'invalid_encoding',sha256};
    throw error;
  }
  return {status:'loaded',sha256};
}

// Run the exact stdlib-only policy function from the pinned worker. Loading it
// alone avoids SDK initialization, credentials, and any possible provider call.
const nativePolicyProbe=[
  'import ast, base64, hashlib, json, sys',
  'from pathlib import Path',
  'worker, location = map(Path, sys.argv[1:])',
  'data = json.load(sys.stdin)',
  'before = base64.b64decode(data["failed"]["bytes_base64"], validate=True)',
  'assert hashlib.sha256(before).hexdigest() == data["failed"]["sha256"]',
  'try:',
  '    before.decode("utf-8")',
  'except UnicodeDecodeError as error:',
  '    assert error.start == data["failed"]["offset"] and before[error.start] == data["failed"]["byte"]',
  'else:',
  '    raise ValueError("Old policy already loaded as UTF-8")',
  'body = [node for node in ast.parse(worker.read_bytes()).body if isinstance(node, ast.FunctionDef) and node.name == "policy"]',
  'assert len(body) == 1',
  'context = {"Path": Path, "__file__": str(location)}',
  'exec(compile(ast.Module(body=body, type_ignores=[]), str(worker), "exec"), context)',
  'path = location.with_name("policies") / "factory-qa.md"',
  'repaired = path.read_bytes()',
  'loaded = context["policy"]("factory-qa")',
  'assert loaded == before.decode("cp1252").replace("\\r\\n", "\\n").replace("\\r", "\\n")',
  'assert loaded == repaired.decode("utf-8").replace("\\r\\n", "\\n").replace("\\r", "\\n")',
  'assert hashlib.sha256(repaired).hexdigest() == data["repaired_sha256"]',
  'print(json.dumps({"status":"loaded","sha256":data["repaired_sha256"]}))',
].join('\n');

export function proveFactoryQAPolicyRepair(repair,{loadedWorker=workerPath}={}) {
  const failed=repair?.failed;
  if (!sha(failed?.sha256) || !sha(repair.repaired_sha256) || failed.sha256===repair.repaired_sha256 ||
      typeof failed.bytes_base64!=='string' || failed.bytes_base64.length>65536 || !Number.isSafeInteger(failed.offset) ||
      failed.offset<0 || !Number.isSafeInteger(failed.byte) || failed.byte<128 || failed.byte>255)
    throw Error('Policy repair proof requires the old failing bytes and a distinct repaired digest');
  let result;
  try {
    result=JSON.parse(execFileSync(process.env.RSI_DEEPAGENT_PYTHON??(process.platform==='win32'?'python':'python3'),
      ['-IB','-c',nativePolicyProbe,workerPath,loadedWorker],
      {input:JSON.stringify(repair),encoding:'utf8',stdio:['pipe','pipe','pipe'],windowsHide:true,timeout:10000}));
  } catch {
    throw Error('Pinned native loader did not verify the declared UTF-8 policy repair');
  }
  if (result.status!=='loaded' || result.sha256!==repair.repaired_sha256)
    throw Error('Pinned native loader returned a different repaired policy digest');
  return {failed:{sha256:failed.sha256,offset:failed.offset,byte:failed.byte,error:'UnicodeDecodeError'},
    repaired_sha256:result.sha256,preflight:'native_factory_qa_policy_loaded'};
}

const usageValid=value=>value && Object.keys(zero).every(k=>Number.isSafeInteger(value[k]) && value[k]>=0) &&
  value.cached_input_tokens<=value.input_tokens && Number.isSafeInteger(value.input_tokens+value.output_tokens);
const receiptFields=(timing)=>({input_tokens:timing.tokens?.prompt_tokens,
  cached_input_tokens:timing.tokens?.prompt_tokens_details?.cached_tokens,output_tokens:timing.tokens?.completion_tokens});

function matchesNativeUsage(nativeUsage,billed) {
  if (!usageValid(nativeUsage) || Object.keys(zero).some(field=>nativeUsage[field]!==billed[field])) return false;
  if (!Object.hasOwn(nativeUsage,'reasoning_output_tokens')) return true;
  const reasoning=nativeUsage.reasoning_output_tokens;
  return Number.isSafeInteger(reasoning) && reasoning>=0 && reasoning<=nativeUsage.output_tokens;
}

function sameWire(a,b) {
  return a.role===b.role && a.index===b.index && a.wire_id===b.wire_id;
}

function checkWait(c,wait,key,{studyOnly=false}={}) {
  const retained=read(c,'case-qa-wait/'+wait.key,'case_qa_wait'), state=c.refresh(), call=state.modelInvocations[key];
  if (!retained || retained.factory_id!==c.factoryId || !same(retained,wait) || !call ||
      read(c,'case-qa-reply/'+wait.key,'case_qa_reply') || call.budgetId!==state.budget?.id ||
      c.now()>=Date.parse(state.budget.expires_at))
    throw Error('QA recovery must bind the active unresolved wait and original model grant');
  const source=c.store.resolve(wait.source_ref), evidence=source.payload.content;
  const scope=state.budget.study_scope;
  if (source.factory_id!==c.factoryId || (studyOnly && (!scope || !sha(wait.factory_route_pin))) ||
      (scope && (scope.case_id!==wait.case_id || !same(call.study_scope,scope) || !c.allowsStudyScope(scope) ||
        evidence.report_sha256!==wait.report_sha256 || evidence.qualification?.enrollment!==scope.enrollment_sha256)))
    throw Error('QA recovery differs from the exact enrolled case and report');
  if (Object.keys(call.completion??{}).length || ['diagnosis_provider_intent','diagnosis_provider_receipt'].some(type=>
    rows(c,type).some(row=>row.key===key)))
    throw Error('Any admitted QA wire must use exact provider reconciliation');
  return {state,call,scope};
}

function activeRecovery(c,wait) {
  const initial=read(c,recoveryId(wait.key),'case_qa_pre_provider_recovered');
  if (!initial) return null;
  const repaired=rows(c,'case_qa_policy_repaired').findLast(row=>row.wait_key===wait.key);
  const accepted=repaired??initial;
  const {budget}=c.status();
  if (accepted.factory_id!==c.factoryId || accepted.case_id!==wait.case_id ||
      accepted.report_sha256!==wait.report_sha256 || accepted.factory_route_pin!==(wait.factory_route_pin??null))
    throw Error('The recovered QA attempt differs from its original wait');
  if (accepted.budget_id!==budget?.id || accepted.enrollment_sha256!==(budget.study_scope?.enrollment_sha256??null))
    return null;
  return accepted;
}

export function caseQAInvocationKey(c,wait) {
  return activeRecovery(c,wait)?.retry_key??logicalKey(wait.key);
}

export function bindFactoryQAPolicy(c,wait,key,policy) {
  const expected=activeRecovery(c,wait)?.policy_sha256;
  if (policy.status!=='loaded' || (expected && expected!==policy.sha256)) {
    const id='qa-policy-blocked/'+digest([wait.key,key,policy.sha256,expected??null]);
    if (!read(c,id,'case_qa_policy_blocked'))
      c.store.appendEvent('case_qa_policy_blocked',{factory_id:c.factoryId,case_id:wait.case_id,wait_key:wait.key,
        logical_key:key,actual_sha256:policy.sha256,expected_sha256:expected??null,status:policy.status},{id});
    return false;
  }
  c.store.appendEvent('case_qa_policy_bound',{factory_id:c.factoryId,case_id:wait.case_id,
    wait_key:wait.key,logical_key:key,policy_sha256:policy.sha256},{id:policyBindingId(key)});
  return true;
}

function recordRecovery(c,wait,call,proof,scope) {
  const evidence_ref=artifact(c,'rsi_case_qa_pre_provider_proof',{...proof,case_id:wait.case_id,
    report_sha256:wait.report_sha256,wait_key:wait.key,logical_key:call.key,model:call.model,budget_id:call.budgetId,
    factory_route_pin:wait.factory_route_pin??null,enrollment_sha256:scope?.enrollment_sha256??null},
  [wait.source_ref,wait.prior_ref],'orchestrator');
  c.completeModelInvocation(call.key,{usage:zero,outcome:'invalid'});
  const id=recoveryId(wait.key);
  const first=call.key===logicalKey(wait.key);
  const repaired=proof.policy_repair;
  const retry_key=first || repaired?logicalKey(wait.key)+'/retry/'+evidence_ref.sha256:null;
  const data={factory_id:c.factoryId,case_id:wait.case_id,wait_key:wait.key,logical_key:call.key,
    enrollment_sha256:scope?.enrollment_sha256??null,report_sha256:wait.report_sha256,
    factory_route_pin:wait.factory_route_pin??null,budget_id:call.budgetId,evidence_ref,retry_key,
    ...(repaired && {policy_sha256:repaired.repaired_sha256})};
  if (repaired) c.store.appendEvent('case_qa_policy_repaired',data,{id:repairedId(wait.key,repaired.repaired_sha256)});
  else c.store.appendEvent(first?'case_qa_pre_provider_recovered':'case_qa_pre_provider_retry_stopped',data,
    {id:first?id:id+'/retry-stopped/'+digest(call.key)});
  return data;
}

export function settleNativeQAPreDispatch(c,wait,key,reason) {
  if (!noWireReasons.has(reason)) return false;
  return c.store.transaction(()=>{
    const current=c.refresh().modelInvocations[key];
    if (current?.status!=='intent' || key!==caseQAInvocationKey(c,wait)) return false;
    if (['diagnosis_provider_intent','diagnosis_provider_receipt'].some(type=>rows(c,type).some(row=>row.key===key)))
      return false;
    const {call,scope}=checkWait(c,wait,key);
    recordRecovery(c,wait,call,{kind:'native_adapter_pre_dispatch',reason,
      adapters:qaAdapterFingerprints()},scope);
    return true;
  });
}

function jsonl(text,hash) {
  if (typeof text!=='string' || Buffer.byteLength(text)>1024*1024 || !sha(hash) || digest(text)!==hash)
    throw Error('PC capture bytes differ from the authenticated snapshot');
  return text.trim().split(/\r?\n/).filter(Boolean).map(line=>JSON.parse(line));
}

function captureEvidence(c,state,call,pc) {
  const until=Date.parse(pc?.through_utc);
  if (!Number.isFinite(until) || until<Date.parse(call.deadline) || until>c.now())
    throw Error('PC capture must cover the original expired QA deadline');
  const snap={timings_sha256:pc.source_sha256,native_sha256:pc.native_sha256};
  if (!same(pc.before,snap) || !same(pc.after,snap))
    throw Error('The isolated PC logs changed while their coverage snapshot was captured');
  const timings=jsonl(pc.timings_jsonl,pc.source_sha256), native=jsonl(pc.native_jsonl,pc.native_sha256);
  const calls=new Map(Object.values(state.modelInvocations).filter(row=>row.budgetId===call.budgetId)
    .map(row=>[row.key,row]));
  if ([...calls.values()].some(row=>row.study_scope?.id!==call.study_scope.id ||
      row.study_scope?.case_id!==call.study_scope.case_id))
    throw Error('The PC capture cannot establish coverage for a mixed-scope budget');
  const [intents,receipts]=['diagnosis_provider_intent','diagnosis_provider_receipt']
    .map(type=>rows(c,type).filter(row=>calls.has(row.key)));
  const timingByWire=new Map(timings.map(row=>[row.request_id,row]));
  const registered=new Set(intents.map(row=>row.wire_id));
  if (intents.length!==registered.size || intents.length!==receipts.length ||
      timingByWire.size!==timings.length || timingByWire.size!==registered.size ||
      native.some(row=>!registered.has(row.wire_id) || !wire(row.wire_id)))
    throw Error('Private PC capture and the complete current study wire journal differ');
  for (const intent of intents) {
    const timing=timingByWire.get(intent.wire_id);
    const receipt=receipts.find(row=>sameWire(row,intent) && row.key===intent.key);
    const model=calls.get(intent.key).model, observed=receiptFields(timing??{});
    const fromPC=native.filter(row=>row.wire_id===intent.wire_id);
    const terminals=fromPC.filter(row=>['turn.completed','turn.failed','exec.not_dispatched'].includes(row.event?.type));
    const terminal=terminals[0];
    const starts=fromPC.filter(row=>row.event?.type==='exec.started');
    const exits=fromPC.filter(row=>row.event?.type==='exec.exited');
    const processBound=starts.length===1 && exits.length===1 &&
      fromPC.indexOf(starts[0])<fromPC.indexOf(terminal) && fromPC.indexOf(terminal)<fromPC.indexOf(exits[0]);
    const before=receipt?.outcome==='not_dispatched';
    const expectedTiming=before?'not_dispatched:'+receipt.proof:
      receipt?.outcome==='completed'?['stop','tool_calls'].find(item=>item===timing?.outcome):timing?.outcome;
    if (intent.case_id!==call.study_scope.case_id || !wire(intent.wire_id) || !timing || timing.model!==model || !receipt || receipt.case_id!==intent.case_id ||
        !usageValid(observed) || !same(receipt.usage,observed) || timing.outcome!==expectedTiming ||
        (receipt.outcome==='failed' && ['stop','tool_calls'].includes(timing.outcome)) ||
        fromPC.some(row=>row.model!==model) || terminals.length!==1 ||
        (before
          ? terminal.event.type!=='exec.not_dispatched' || !pcZeroReasons.has(receipt.proof) ||
            terminal.event.proof!==receipt.proof || !same(observed,zero)
          : !processBound || !sha(terminal.native_event_sha256) || (receipt.outcome==='completed' && terminal.event.type!=='turn.completed') ||
            (receipt.outcome==='failed' && terminal.event.type!=='turn.failed') || !matchesNativeUsage(terminal.event.usage,observed)))
      throw Error('A current study wire lacks matching authenticated PC usage and terminal evidence');
  }
  return {through_utc:pc.through_utc,timings_sha256:pc.source_sha256,native_sha256:pc.native_sha256,
    wires:intents.length};
}

export function reconcileCaseQAPreProvider(c,input,{verifyPolicyRepair=proveFactoryQAPolicyRepair}={}) {
  return c.store.transaction(()=>{
    c.store.verifyJournal();
    const waitKey=/^case-qa\/([a-f0-9]{64})(?:\/retry\/[a-f0-9]{64})?$/.exec(input.key??'')?.[1];
    const wait=waitKey && read(c,'case-qa-wait/'+waitKey,'case_qa_wait');
    if (!wait || input.case_id!==wait.case_id || input.report_sha256!==wait.report_sha256 ||
        input.factory_route_pin!==wait.factory_route_pin)
      throw Error('Operator proof does not name the exact native Factory QA wait');
    const proof=input.proof, retry=input.key!==logicalKey(waitKey);
    const repair=proof?.policy_repair;
    if (retry!==Boolean(repair)) throw Error('A stopped QA retry requires a verified native policy change');
    if (retry && (!sha(repair.repaired_sha256) || !sha(repair.failed?.sha256)))
      throw Error('Expected exact failing and repaired native policy digests');
    const accepted=retry?read(c,repairedId(waitKey,repair.repaired_sha256),'case_qa_policy_repaired'):
      read(c,recoveryId(waitKey),'case_qa_pre_provider_recovered');
    if (accepted) {
      const prior=c.store.resolve(accepted.evidence_ref).payload.content;
      if (accepted.logical_key!==input.key || accepted.enrollment_sha256!==input.enrollment_sha256 ||
          (retry && !same(prior.policy_repair?.failed,{sha256:repair.failed.sha256,offset:repair.failed.offset,
            byte:repair.failed.byte,error:'UnicodeDecodeError'})) || prior.operator_id!==proof?.operator_id ||
          prior.host_trace_ref!==input.proof?.host_trace_ref || prior.pc_capture?.timings_sha256!==input.proof?.pc_capture?.source_sha256 ||
          prior.pc_capture?.native_sha256!==input.proof?.pc_capture?.native_sha256 ||
          prior.pc_capture?.through_utc!==input.proof?.pc_capture?.through_utc ||
          !same(prior.adapter_sha256s,input.proof?.adapter_sha256s))
        throw Error('A different QA recovery proof was already accepted');
      return accepted;
    }
    if (input.key!==caseQAInvocationKey(c,wait))
      throw Error('The selected QA attempt differs from this wait’s current retry');
    const {state,call,scope}=checkWait(c,wait,input.key,{studyOnly:true});
    const unknown=c.store.events({type:'model_invocation_unknown'}).findLast(({payload})=>payload.key===input.key);
    if (call.status!=='outcome_unknown' || !unknown || c.now()<Date.parse(call.deadline) ||
        input.enrollment_sha256!==scope.enrollment_sha256)
      throw Error('Operator recovery requires the exact expired unknown QA invocation');
    if (typeof proof?.operator_id!=='string' || !proof.operator_id.trim() || proof.operator_id.length>128 ||
        typeof proof.host_trace_ref!=='string' || !proof.host_trace_ref.trim() || proof.host_trace_ref.length>512 ||
        !same(proof.adapter_sha256s,qaAdapterFingerprints()))
      throw Error('Exact stopped native ACK-before-send adapter provenance is required');
    const captured=captureEvidence(c,state,call,proof.pc_capture);
    const bound=read(c,policyBindingId(call.key),'case_qa_policy_bound');
    if (retry && bound && bound.policy_sha256!==repair.failed.sha256)
      throw Error('The failing policy digest differs from the QA attempt’s original policy');
    const policy_repair=retry?verifyPolicyRepair(repair):null;
    return recordRecovery(c,wait,call,{kind:'operator_native_qa_pre_provider_abort',operator_id:proof.operator_id,
      host_trace_ref:proof.host_trace_ref,adapter_sha256s:proof.adapter_sha256s,unknown_event_id:unknown.id,
      original_deadline:call.deadline,pc_capture:captured,...(policy_repair && {policy_repair})},scope);
  });
}
