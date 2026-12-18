import {appendFileSync,mkdtempSync,rmSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {checkSubscriptionModel,readOnlyCodex} from '../m2/subscription.js';

const cwd=mkdtempSync(join(tmpdir(),'rsi-pc-provider-'));
try {
  if (process.argv[2]==='check') {
    const model=process.argv[3];
    if (!model) throw Error('PC subscription preflight requires a pinned model');
    const receipt=await checkSubscriptionModel({model,cwd,timeout:20000,maxBuffer:2*1024*1024});
    process.stdout.write(JSON.stringify(receipt)+'\n');
  } else {
    const chunks=[];
    for await (const chunk of process.stdin) chunks.push(chunk);
    const {input,model,timeout,wire_id,native_receipts}=JSON.parse(Buffer.concat(chunks).toString('utf8'));
    if (native_receipts && !/^[a-f0-9]{32}$/.test(wire_id)) throw Error('Expected a provider invocation identity');
    const onNativeEvent=native_receipts?(row=>appendFileSync(native_receipts,JSON.stringify({wire_id,model,...row})+'\n',
      {mode:0o600,flush:true})):undefined;
    let receipt;
    try {
      receipt=await readOnlyCodex({input,model,timeout,cwd,maxBuffer:2*1024*1024,strictText:true,onNativeEvent});
    } catch (error) {
      if (['subscription_preflight_failed','pc_deadline_exhausted','cli_spawn_unavailable'].includes(error?.preDispatch)) {
        onNativeEvent?.({event:{type:'exec.not_dispatched',proof:error.preDispatch}});
        receipt={not_dispatched:error.preDispatch};
      } else {
        onNativeEvent?.({event:{type:'receipt.unavailable',diagnostic_class:error?.diagnosticClass??'pc_adapter_failed'}});
        throw error;
      }
    }
    process.stdout.write(JSON.stringify(receipt)+'\n');
  }
} catch (error) {
  const diagnostic=error?.diagnosticClass;
  if (typeof diagnostic==='string' && /^[a-z0-9_]{1,48}$/.test(diagnostic)) process.stderr.write('RSI_PC_FAILURE '+diagnostic+'\n');
  process.exitCode=1;
} finally {
  rmSync(cwd,{recursive:true,force:true});
}
