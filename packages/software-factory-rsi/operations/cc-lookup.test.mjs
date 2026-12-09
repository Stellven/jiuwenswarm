import assert from 'node:assert/strict';
import test from 'node:test';
import {acceptPacket} from './cc-handoff.mjs';
import {digest} from '../rsi/records/index.js';

test('lookup binds the enrolled destination, filters and candidate evidence to its response',async()=>{
  const route={run_id:'run-a',home:'/private/factory',factoryPath:'/private/install',task_id:'a',node_id:'b',finding_id:'c'};
  const query={operation:'reserve'};
  const snapshot={task_id:'a',node_id:'b',finding_id:'c',query,total:1,truncated:false,
    candidates:[{cc:'reserve_tool',release:'a'.repeat(64),source:'catalog',evidence_id:'sha256:'+'a'.repeat(64)}]};
  const lookup=async(given,filter)=>{
    assert.equal(given,route);
    assert.deepEqual(filter,query);
    return snapshot;
  };
  const submit=()=>assert.fail('read-only lookup routed to submission');
  const request={run_id:'run-a',lookup:query};
  const {inventory_sha256,...result}=await acceptPacket([route],request,submit,lookup);
  assert.equal(result.route_pin,digest(route));
  assert.equal(inventory_sha256,digest(result));
  assert.ok(!JSON.stringify(result).includes('/private'));
  for(const packet of [{...request,run_id:'foreign'},{...request,home:'/tmp'},
    {...request,proposal:{}},{...request,lookup:{node_id:'b'}},{...request,lookup:{operation:'../folder'}}])
    await assert.rejects(acceptPacket([route],packet,submit,lookup));
  await assert.rejects(acceptPacket([route],request,submit,async()=>({...snapshot,finding_id:'other'})),/destination/);
});
