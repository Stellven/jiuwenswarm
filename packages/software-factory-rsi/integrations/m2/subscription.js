import {execFile} from 'node:child_process';
import {createHash} from 'node:crypto';
import {createInterface} from 'node:readline';
import {performance} from 'node:perf_hooks';
import {fileURLToPath} from 'node:url';

const providerSettings=['model_provider="openai"','forced_login_method="chatgpt"'];
const settingsArgs=settings=>settings.flatMap(value=>['-c',value]);

function codexFailure(message,diagnosticClass) {
  return Object.assign(Error(message),{diagnosticClass});
}

function nativeFailureClass(events,stderr) {
  const errors=events.filter(event=>['error','turn.failed'].includes(event?.type))
    .map(event=>event.error?.message??event.message).filter(value=>typeof value==='string');
  const diagnostic=[stderr??'',...errors].join('\n');
  if (/unexpected argument|unrecognized subcommand|invalid value for/.test(diagnostic)) return 'cli_arguments_rejected';
  if (/windows sandbox.*(?:failed|requires)|failed to .*windows sandbox/i.test(diagnostic)) return 'windows_sandbox_initialization';
  if (/rate.limit|quota|status 429/i.test(diagnostic)) return 'provider_rate_limited';
  if (/status (?:401|403)|unauthorized|authentication required/i.test(diagnostic)) return 'provider_auth_rejected';
  if (/model .*not (?:available|supported)|model_not_found/i.test(diagnostic)) return 'provider_model_unavailable';
  return events.some(event=>event?.type==='turn.started')?'native_turn_unconfirmed':'native_terminal_event_missing';
}

export function nativeAuditEvent(line) {
  let event;
  try {event=JSON.parse(line);} catch {return null;}
  if (!['thread.started','turn.started','turn.completed','turn.failed','error'].includes(event?.type)) return null;
  const clean={type:event.type};
  if (event.usage && typeof event.usage==='object') {
    clean.usage=Object.fromEntries(Object.entries(event.usage).filter(([key,value])=>
      ['input_tokens','cached_input_tokens','output_tokens','reasoning_output_tokens'].includes(key) &&
      Number.isSafeInteger(value) && value>=0));
  }
  if (event.type==='turn.failed' || event.type==='error') {
    clean.diagnostic_class=nativeFailureClass([event]);
    const diagnostic=event.error?.message??event.message;
    const rawStatus=event.error?.status??event.error?.status_code??(typeof diagnostic==='string'?
      Number(diagnostic.match(/\b(?:http(?: status)?|status(?: code)?)\s*[:=]?\s*([45][0-9]{2})\b/i)?.[1]):null);
    if (Number.isSafeInteger(rawStatus) && rawStatus>=400 && rawStatus<=599) clean.provider_status=rawStatus;
    if (['model_not_found','invalid_api_key','rate_limit_exceeded','insufficient_quota','invalid_request_error','server_error']
        .includes(event.error?.code)) clean.provider_code=event.error.code;
    const providerRequestId=event.error?.request_id??event.error?.headers?.['x-request-id']??
      (typeof diagnostic==='string'?diagnostic.match(/\b(?:x-request-id|request[ _-]id)\s*[:=]\s*["']?(req_[a-zA-Z0-9_-]{8,124})\b/i)?.[1]:null);
    if (typeof providerRequestId==='string' && /^req_[a-zA-Z0-9_-]{8,124}$/.test(providerRequestId))
      clean.provider_request_id=providerRequestId;
  }
  return {event:clean,native_event_sha256:createHash('sha256').update(line).digest('hex')};
}

export function parseSubscriptionReceipt(lines,{strictText=false,captureNativeCompletion=false,stderr}={}) {
  const rows = lines.split(/\r?\n/).filter(line=>line.trim());
  const parsed=rows.map(line=>{
    try {return {event:JSON.parse(line),line};}
    catch {return {malformed:true};}
  });
  const malformed=parsed.some(row=>row.malformed);
  if (malformed && !strictText) throw codexFailure('Malformed Codex event stream.','malformed_native_event');
  const events=parsed.filter(row=>!row.malformed).map(row=>row.event);
  const turns=events.filter(event=>event?.type==='turn.completed' || (event?.type==='turn.failed' && event.usage));
  if (turns.length!==1) throw codexFailure('Expected one completed Codex turn.',nativeFailureClass(events,stderr));
  const usage = turns[0].usage;
  if (!['input_tokens','cached_input_tokens','output_tokens'].every(key=>Number.isSafeInteger(usage?.[key]) && usage[key]>=0) ||
      usage.cached_input_tokens>usage.input_tokens || !Number.isSafeInteger(usage.input_tokens+usage.output_tokens)) {
    throw codexFailure('Incomplete Codex usage receipt.','incomplete_native_usage');
  }
  const messages = events.filter(event=>event?.type==='item.completed' && event.item?.type==='agent_message');
  const nativeAction=strictText && events.some(event=>typeof event?.type==='string' && event.type.startsWith('item.') &&
    !['reasoning','agent_message'].includes(event.item?.type));
  let nativeCompletion;
  if (captureNativeCompletion) {
    nativeCompletion=nativeAuditEvent(parsed.find(row=>row.event===turns[0]).line);
  }
  return {usage,text:malformed || turns[0].type==='turn.failed'?'':(messages.at(-1)?.item.text??''),...(nativeAction && {nativeAction:true}),
    ...(nativeCompletion && {nativeCompletion})};
}

function executor({cwd,maxBuffer,probe,onNativeEvent}) {
  if (probe) return probe;
  const executable = process.env.RSI_CODEX_BIN || 'codex';
  const windows=process.platform==='win32'?['SystemRoot','WINDIR','USERPROFILE','APPDATA','LOCALAPPDATA','TEMP','TMP','USERNAME','COMSPEC','PATHEXT']:[];
  const env = Object.fromEntries([...windows,'HOME','CODEX_HOME','PATH','LANG','USER','XDG_RUNTIME_DIR','SSL_CERT_FILE']
    .filter(key=>process.env[key]).map(key=>[key,process.env[key]]));
  return (args,stdin,milliseconds)=>new Promise((resolve,reject)=>{
    const nativeExec=args.includes('exec');
    const audit=nativeExec?onNativeEvent:null;
    let auditError,spawned=false,stage='before_process_start';
    const emit=row=>{
      if (!audit || auditError) return;
      try {audit(row);} catch (error) {auditError=error;child.kill('SIGKILL');}
    };
    const child = execFile(executable,args,{cwd,env,windowsHide:true,timeout:milliseconds,maxBuffer,killSignal:'SIGKILL'},(error,out,stderr)=>{
      if (error) {
        const failure=['ENOENT','EACCES','EPERM'].includes(error.code)?'cli_spawn_unavailable':nativeFailureClass([],stderr);
        const detail=typeof error.code==='number'?{exit_code:error.code}:
          ['ENOENT','EACCES','EPERM','ERR_CHILD_PROCESS_STDIO_MAXBUFFER','ETIMEDOUT'].includes(error.code)?{exec_error:error.code}:{};
        const original=typeof stderr==='string' && stderr ? {stderr_sha256:createHash('sha256').update(stderr).digest('hex')}:{};
        emit({event:{type:'exec.failed',spawned,stage,diagnostic_class:failure,...detail,...original}});
        if (auditError) return reject(codexFailure('Could not retain the native provider audit.','native_audit_write_failed'));
        if (!out) {
          const fault=codexFailure('Codex subprocess failed.',failure);
          if (nativeExec && !spawned && failure==='cli_spawn_unavailable') fault.preDispatch='cli_spawn_unavailable';
          return reject(fault);
        }
      } else {
        emit({event:{type:'exec.exited',stage,exit_code:0}});
        if (auditError) return reject(codexFailure('Could not retain the native provider audit.','native_audit_write_failed'));
      }
      resolve({out,stderr,failed:!!error});
    });
    if (nativeExec) child.once('spawn',()=>{
      spawned=true;
      stage='before_turn_started';
      emit({event:{type:'exec.started',stage}});
    });
    if (audit) {
      createInterface({input:child.stdout}).on('line',line=>{
        const receipt=nativeAuditEvent(line);
        if (!receipt) return;
        if (receipt.event.type==='turn.started') stage='turn_started';
        if (receipt.event.type==='turn.completed' || receipt.event.type==='turn.failed') stage='terminal_event_seen';
        emit(receipt);
      });
    }
    child.stdin.on('error',()=>{});
    child.stdin.end(stdin);
  });
}

async function requireSubscription(execute,timeout) {
  const auth = await execute(['login','status'],'',timeout);
  if (auth.failed || !/\blogged in using chatgpt\b/i.test(auth.out+' '+auth.stderr)) {
    throw codexFailure('ChatGPT subscription login required.','pc_subscription_login_required');
  }
}

export async function checkSubscription(args) {
  await requireSubscription(executor(args),args.timeout);
}

export async function checkSubscriptionModel({model,timeout,...args}) {
  const execute=executor(args);
  const deadline=performance.now()+timeout;
  await requireSubscription(execute,timeout);
  const remaining=Math.floor(deadline-performance.now());
  if (remaining<=0) throw codexFailure('PC model catalog deadline reached.','pc_deadline_exhausted');
  const result=await execute(['debug','models',...settingsArgs(providerSettings)],'',remaining);
  if (result.failed) throw codexFailure('PC model catalog unavailable.','pc_catalog_unavailable');
  const {models}=JSON.parse(result.out);
  if (!Array.isArray(models)) throw codexFailure('Unexpected PC model catalog format.','pc_catalog_unavailable');
  return {model,present:models.some(row=>row.slug===model && row.visibility==='list' && row.supported_in_api===true)};
}

export async function readOnlyCodex({cwd,input,timeout,maxBuffer,probe,model,verifiedLogin=false,signalDiagnosis=false,strictText=false,captureNativeCompletion=false,onNativeEvent}) {
  const deadline = performance.now()+timeout;
  const execute = executor({cwd,maxBuffer,probe,onNativeEvent});
  if (!verifiedLogin) {
    try {await requireSubscription(execute,timeout);}
    catch (error) {throw Object.assign(error,{preDispatch:'subscription_preflight_failed'});}
  }
  const remaining = Math.floor(deadline-performance.now());
  if (remaining<=0) throw Object.assign(codexFailure('Codex diagnosis deadline reached.','pc_deadline_exhausted'),
    {preDispatch:'pc_deadline_exhausted'});
  const settings = ['web_search="disabled"','features.shell_tool=false','features.view_image=false',
    'features.apps=false','features.multi_agent=false','features.hooks=false','features.memories=false',
    'features.plugins=false','features.remote_plugin=false','project_doc_max_bytes=0',...providerSettings];
  const args = ['--ask-for-approval','never','exec','--json','--sandbox','read-only','--ephemeral',
    '--ignore-user-config','--ignore-rules','--skip-git-repo-check',
    ...(signalDiagnosis?['--output-schema',fileURLToPath(new URL('./signal-diagnosis.schema.json',import.meta.url))]:[]),
    ...(model?['--model',model]:[]),...settingsArgs(settings),'-'];
  const result = await execute(args,input,remaining);
  const receipt = parseSubscriptionReceipt(result.out,{strictText,captureNativeCompletion,stderr:result.stderr});
  return {...receipt,text:result.failed || receipt.nativeAction?'':receipt.text};
}
