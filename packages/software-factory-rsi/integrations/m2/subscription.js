import {execFile} from 'node:child_process';
import {performance} from 'node:perf_hooks';
import {fileURLToPath} from 'node:url';

export function parseSubscriptionReceipt(lines) {
  const events = lines.split(/\r?\n/).filter(line=>line.trim()).map(line=>JSON.parse(line));
  const turns = events.filter(event=>event.type==='turn.completed');
  if (turns.length!==1) throw Error('Expected one completed Codex turn.');
  const usage = turns[0].usage;
  if (!['input_tokens','cached_input_tokens','output_tokens'].every(key=>Number.isSafeInteger(usage?.[key]) && usage[key]>=0) ||
      usage.cached_input_tokens>usage.input_tokens || !Number.isSafeInteger(usage.input_tokens+usage.output_tokens)) {
    throw Error('Incomplete Codex usage receipt.');
  }
  const messages = events.filter(event=>event.type==='item.completed' && event.item?.type==='agent_message');
  return {usage,text:messages.at(-1)?.item.text??''};
}

function executor({cwd,maxBuffer,probe}) {
  if (probe) return probe;
  const executable = process.env.RSI_CODEX_BIN || 'codex';
  const windows=process.platform==='win32'?['SystemRoot','USERPROFILE','APPDATA','LOCALAPPDATA','TEMP','TMP','USERNAME','COMSPEC','PATHEXT']:[];
  const env = Object.fromEntries([...windows,'HOME','CODEX_HOME','PATH','LANG','USER','XDG_RUNTIME_DIR','SSL_CERT_FILE']
    .filter(key=>process.env[key]).map(key=>[key,process.env[key]]));
  return (args,stdin,milliseconds)=>new Promise((resolve,reject)=>{
    const child = execFile(executable,args,{cwd,env,windowsHide:true,timeout:milliseconds,maxBuffer,killSignal:'SIGKILL'},(error,out,stderr)=>{
      if (error && (typeof error.code!=='number' || !out)) reject(Error('Codex subprocess failed.'));
      else resolve({out,stderr,failed:!!error});
    });
    child.stdin.on('error',()=>{});
    child.stdin.end(stdin);
  });
}

async function requireSubscription(execute,timeout) {
  const auth = await execute(['login','status'],'',timeout);
  if (auth.failed || !/\blogged in using chatgpt\b/i.test(auth.out+' '+auth.stderr)) {
    throw Error('ChatGPT subscription login required.');
  }
}

export async function checkSubscription(args) {
  await requireSubscription(executor(args),args.timeout);
}

export async function readOnlyCodex({cwd,input,timeout,maxBuffer,probe,model,verifiedLogin=false,signalDiagnosis=false}) {
  const deadline = performance.now()+timeout;
  const execute = executor({cwd,maxBuffer,probe});
  if (!verifiedLogin) await requireSubscription(execute,timeout);
  const remaining = Math.floor(deadline-performance.now());
  if (remaining<=0) throw Error('Codex diagnosis deadline reached.');
  const settings = ['web_search="disabled"','features.shell_tool=false','features.view_image=false',
    'features.apps=false','features.multi_agent=false','features.hooks=false','features.memories=false',
    'features.plugins=false','features.remote_plugin=false','project_doc_max_bytes=0','forced_login_method="chatgpt"'];
  const args = ['--ask-for-approval','never','exec','--json','--sandbox','read-only','--ephemeral',
    '--ignore-user-config','--ignore-rules','--skip-git-repo-check',
    ...(signalDiagnosis?['--output-schema',fileURLToPath(new URL('./signal-diagnosis.schema.json',import.meta.url))]:[]),
    ...(model?['--model',model]:[]),...settings.flatMap(value=>['-c',value]),'-'];
  const result = await execute(args,input,remaining);
  const receipt = parseSubscriptionReceipt(result.out);
  return {...receipt,text:result.failed?'':receipt.text};
}
