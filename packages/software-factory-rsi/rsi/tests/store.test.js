import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync, writeFileSync, existsSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { Store } from '../store/index.js';
import { createRecord, validateRecord, KINDS, PAYLOAD_SCHEMAS } from '../records/index.js';

function fixture(t) {
  const directory=mkdtempSync(join(tmpdir(),'rsi-store-'));
  const store=new Store(directory);
  t.after(()=>{try{store.close();}catch{} rmSync(directory,{recursive:true,force:true});});
  const artifact=(id,content,refs=[])=>createRecord({id,kind:'artifact',factory_id:'fixture',created_at:'2026-11-17T00:00:00Z',payload:{artifact_type:'test_data',content},refs});
  return {store,directory,artifact};
}

test('every record kind has an executable required-payload schema',()=>{
  for(const kind of KINDS) {
    assert.ok(PAYLOAD_SCHEMAS[kind].required.length);
    assert.throws(()=>createRecord({id:'empty',kind,factory_id:'fixture',payload:{}}),{code:'INVALID_PAYLOAD'});
  }
});

test('publication is immutable, hash checked, and dangling explicit references fail',t=>{
  const {store,artifact,directory}=fixture(t);
  const ref=store.put(artifact('parent',{value:1}));
  assert.deepEqual(store.put(artifact('parent',{value:1})),ref);
  assert.throws(()=>store.put(artifact('parent',{value:2})),{code:'IMMUTABLE_RECORD'});
  const child=store.put(artifact('child',{value:2},[ref]));
  assert.equal(store.resolve(child).refs[0].id,'parent');
  assert.throws(()=>store.put(artifact('dangling',{},[{id:'missing',sha256:'a'.repeat(64)}])),{code:'FORGED_REFERENCE'});
  writeFileSync(join(directory,'artifacts',ref.sha256+'.json'),'tampered');
  assert.throws(()=>store.resolve(ref),{code:'FORGED_REFERENCE'});
  assert.throws(()=>store.put(artifact('parent',{value:1})),{code:'FORGED_REFERENCE'});
});

test('a failed transaction publishes no reference or event and preserves prior history',t=>{
  const {store,artifact,directory}=fixture(t);
  store.appendEvent('before',{value:0}); let orphan;
  assert.throws(()=>store.transaction(()=>{
    orphan=store.put(artifact('uncommitted',{value:1}));
    store.appendEvent('uncommitted',{value:1});
    throw new Error('power loss simulation before commit');
  }));
  assert.deepEqual(store.events().map(e=>e.type),['before']);
  assert.throws(()=>store.resolve(orphan),{code:'FORGED_REFERENCE'});
  assert.ok(existsSync(join(directory,'artifacts',orphan.sha256+'.json')),'Unindexed immutable bytes remain safe to recover or inspect');
  assert.deepEqual(store.put(artifact('uncommitted',{value:1})),orphan);
});

test('SQLite protects append-only records and replay reservations survive reopen',t=>{
  const {store,directory}=fixture(t);
  store.appendEvent('cost_committed',{tokens:3},{id:'cost/one'});
  assert.throws(()=>store.db.exec('DELETE FROM events'));
  assert.throws(()=>store.db.exec("UPDATE events SET type='modified'"));
  assert.equal(store.replayStore().add('signer:nonce',{signature:'test fixture',stage:'component'}),true);
  assert.equal(store.replayStore().add('signer:nonce',{}),false);
  store.close();
  const reopened=new Store(directory);
  try {
    assert.equal(reopened.replayStore().has('signer:nonce'),true);
    assert.equal(reopened.replayStore().get('signer:nonce').stage,'component');
    assert.equal(reopened.events().filter(e=>e.type==='cost_committed').length,1);
  } finally {reopened.close();}
});

test('source inspection cannot label a finding measured; invalid payloads never publish',()=>{
  const record={id:'finding/one',kind:'finding',factory_id:'fixture',payload:{text:'Claim',knowledge_status:'measured',basis:'code',status:'current',source:{path:'source.txt',line:1,sha256:'a'.repeat(64)},dependencies:[]}};
  assert.throws(()=>createRecord(record),{code:'INVALID_PAYLOAD'});
  record.payload.knowledge_status='assumed';
  assert.equal(validateRecord(createRecord(record)).payload.knowledge_status,'assumed');
});
