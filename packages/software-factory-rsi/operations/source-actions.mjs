import {execFile} from 'node:child_process';

const actions=new Set(['context','profile','discover','seal','stage','optimize']);

// Invoke the enrolled Factory host after the standard case thread authorizes one action.
export function invokeSourceAction(action,{route,proposal=null,evidence=null,authorized}) {
  if (!actions.has(action) || !authorized() || !route?.source?.parent_config)
    throw Error('Missing authorized Factory source action or enrollment');
  const input=JSON.stringify({route,proposal,evidence});
  if (Buffer.byteLength(input)>1024*1024) throw Error('Source action evidence exceeds the worker input limit');
  return new Promise((resolve,reject)=>{
    const child=execFile(process.env.RSI_MANAGED_PYTHON || 'python3',
      ['-B','-m','jiuwenswarm.factory.engine_source_cycle',action],
      {timeout:5_500_000,maxBuffer:1024*1024},(error,stdout,stderr)=>{
        if (error) return reject(Error('Factory source action failed. '+stderr.trim().slice(-1200)));
        if (!authorized()) return reject(Error('Factory source action authority expired'));
        try { resolve(JSON.parse(stdout)); } catch { reject(Error('Invalid Factory source receipt')); }
      });
    child.stdin.on('error',()=>{});
    child.stdin.end(input);
  });
}
