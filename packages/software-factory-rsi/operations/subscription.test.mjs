import assert from 'node:assert/strict';
import test from 'node:test';
import {readOnlyCodex} from '../integrations/m2/subscription.js';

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
  transcript[1].usage.cached_input_tokens=100;
  await assert.rejects(readOnlyCodex(args),/Incomplete Codex usage/);
  await assert.rejects(readOnlyCodex({...args,probe:async command=>{
    assert.equal(command[0],'login');
    return {out:'Logged in using an API key',stderr:''};
  }}),/ChatGPT subscription login required/);
});
