import {spawn} from 'node:child_process';
import {createInterface} from 'node:readline';
import {mkdtempSync,rmdirSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {once} from 'node:events';
import {readOnlyCodex,checkSubscription} from '../integrations/m2/subscription.js';
import {digest} from '../rsi/records/index.js';

// The PC chooses the trusted transport. The remote end may send bounded review
// prompts for this case only. It cannot choose CLI flags, working directory or tools.
const [flag,caseId,program,...args]=process.argv.slice(2);
if (flag!=='--component' || !/^[a-f0-9]{24}$/.test(caseId) || !program)
  throw Error('Specify --component, the enrolled run ID and the managed component command');
// Empty temporary directories may be reclaimed during a long GPU build.
async function isolatedCall(invoke) {
  const cwd=mkdtempSync(join(tmpdir(),'managed-review-'));
  try {return await invoke(cwd);}
  finally {try {rmdirSync(cwd);} catch(error) {if(error.code!=='ENOENT') throw error;}}
}
{
  await isolatedCall(cwd=>checkSubscription({cwd,timeout:10000,maxBuffer:8192}));
  const child=spawn(program,args,{stdio:['pipe','pipe','inherit'],windowsHide:true});
  const exit=once(child,'exit');
  const reader=createInterface({input:child.stdout,crlfDelay:Infinity});
  try {
    for await (const line of reader) {
      if (Buffer.byteLength(line)>1048576) throw Error('Oversized review message');
      const packet=JSON.parse(line);
      if (packet.type!=='diagnosis') { console.log(line); continue; }
      const {id,input,timeout,maxBuffer}=packet;
      if (packet.caseId!==caseId || typeof input!=='string' || Buffer.byteLength(input)>131072 ||
          id!==digest(input) || JSON.parse(input).run_id!==caseId ||
          !Number.isSafeInteger(timeout) || timeout<=0 || timeout>120000 ||
          !Number.isSafeInteger(maxBuffer) || maxBuffer<=0 || maxBuffer>1048576)
        throw Error('Invalid managed case diagnosis request');
      const body=JSON.parse(input);
      if (!['run','repo','lead'].includes(body.role) || !Array.isArray(body.evidence) ||
          typeof body.task!=='string' || body.factory_experiment) throw Error('Invalid component investigation');
      const {text,usage}=await isolatedCall(cwd=>readOnlyCodex({cwd,input,timeout,maxBuffer,verifiedLogin:true}));
      child.stdin.write(JSON.stringify({id,text,usage})+'\n');
    }
  } finally {child.stdin.end();}
  const [code]=await exit;
  process.exitCode=code??1;
}
