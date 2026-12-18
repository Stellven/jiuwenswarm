import assert from 'node:assert/strict';
import {createHash} from 'node:crypto';
import test from 'node:test';
import {nativeAuditEvent,parseSubscriptionReceipt,readOnlyCodex} from '../integrations/m2/subscription.js';

test('diagnosis uses a ChatGPT login and accepts only a complete measured receipt',async()=>{
  const transcript = [
    {type:'item.completed',item:{type:'agent_message',text:'{"finding":"Observed evidence"}'}},
    {type:'turn.completed',usage:{input_tokens:70,cached_input_tokens:28,output_tokens:9}},
  ];
  const input = 'Reviewed development evidence';
  let calls = 0;
  const probe = async(args,stdin)=>{
    calls++;
    if (args[0]==='login') return {out:'',stderr:'Logged in using ChatGPT'};
    assert.equal(stdin,input);
    for (const flag of ['--json','read-only','--ephemeral','--ignore-user-config','features.shell_tool=false','features.plugins=false']) {
      assert.ok(args.includes(flag));
    }
    return {out:transcript.map(event=>JSON.stringify(event)).join('\n')};
  };
  const args = {cwd:'.',input,timeout:1000,maxBuffer:8192,probe};
  assert.deepEqual(await readOnlyCodex(args),{usage:transcript[1].usage,text:transcript[0].item.text});
  assert.equal(calls,2);
  const logged=await readOnlyCodex({...args,strictText:true,captureNativeCompletion:true});
  assert.deepEqual(logged.nativeCompletion.event,transcript[1]);
  assert.equal(logged.nativeCompletion.native_event_sha256,
    createHash('sha256').update(JSON.stringify(transcript[1])).digest('hex'));
  assert.doesNotMatch(JSON.stringify(logged.nativeCompletion),/Observed evidence|agent_message/);
  transcript[1].usage.cached_input_tokens=100;
  await assert.rejects(readOnlyCodex(args),/Incomplete Codex usage/);
  await assert.rejects(readOnlyCodex({...args,probe:async command=>{
    assert.equal(command[0],'login');
    return {out:'Logged in using an API key',stderr:''};
  }}),/ChatGPT subscription login required/);
});

test('terminal usage survives other output errors and PC audit excludes native error text',()=>{
  const failed={type:'turn.failed',error:{message:'status 403 with sentinel credential, request id: req_fixturePermanent'},usage:{
    input_tokens:76,cached_input_tokens:25,output_tokens:4}};
  const line=JSON.stringify(failed);
  const audit=nativeAuditEvent(line);
  assert.deepEqual(audit.event,{type:'turn.failed',diagnostic_class:'provider_auth_rejected',provider_status:403,provider_request_id:'req_fixturePermanent',usage:failed.usage});
  assert.equal(audit.native_event_sha256,createHash('sha256').update(line).digest('hex'));
  assert.doesNotMatch(JSON.stringify(audit),/sentinel credential/);
  const receipt=parseSubscriptionReceipt(['unparseable data',line].join(String.fromCharCode(10)),{strictText:true,captureNativeCompletion:true});
  assert.equal(receipt.text,'');
  assert.deepEqual(receipt.usage,failed.usage);
  assert.deepEqual(receipt.nativeCompletion,audit);
  assert.throws(()=>parseSubscriptionReceipt('',{strictText:true,stderr:'error: unexpected argument'}),
    error=>error.diagnosticClass==='cli_arguments_rejected');
});
