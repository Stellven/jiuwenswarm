import assert from 'node:assert/strict';
import test from 'node:test';
import {diagnosisReader} from './deepagent.mjs';
import {runFactoryQA} from './factory-qa.mjs';

test('delegated QA restricts selectors and accepts only inventory it read',async()=>{
  const inventory={inventory_sha256:'a'.repeat(64),run_id:'r',task_id:'t',node_id:'n',total:0,truncated:false,candidates:[]};
  let cite=inventory.inventory_sha256;
  const selectors=[];
  const invoke=async(action,read,options)=>{
    assert.equal(options.role,'factory_qa');
    const dispatch=diagnosisReader({...options,tools:true,active:()=>true},read);
    const call=(name,argument)=>dispatch({type:'tool',name,argument});
    await assert.rejects(call('ask_factory_qa','delegate again'));
    await assert.rejects(call('search_web','lookup'));
    for (const selector of ['null','[]','{"home":"/tmp"}','{"cc":"a","operation":"b"}']) {
      assert.equal((await call('read_factory_inventory',selector)).status,'invalid_selector');
    }
    await call('read_factory_inventory','{"cc":"engine.test"}');
    return {text:JSON.stringify({finding:'No registered release.',inventory_sha256:[cite]}),providerCalls:[{}]};
  };
  const args={question:'Which release?',caseId:'case',readInventory:async q=>{selectors.push(q);return inventory;}};
  const good=await runFactoryQA(args,invoke);
  assert.deepEqual(selectors,[{cc:'engine.test'}]);
  assert.equal(JSON.parse(good.text).inventory_sha256[0],cite);
  assert.equal(good.evidence[0].node_id,'n');
  cite='b'.repeat(64);
  const bad=await runFactoryQA(args,invoke);
  assert.match(bad.text,/no finding supported/);
  assert.equal(bad.providerCalls.length,1);
});

test('prefetched Factory QA cites the verified page and requests details only for a partial page',async()=>{
  const row={cc:'engine.test',release:'1',evidence_id:'abc'};
  const inventory={inventory_sha256:'c'.repeat(64),run_id:'r',task_id:'t',node_id:'n',total:1,truncated:false,candidates:[row]};
  for (const partial of [false,true]) {
    const queries=[];
    const result=await runFactoryQA({question:'Which capsule?',caseId:'lab',prefetch:true,readInventory:async query=>{
      queries.push(query);
      return {...inventory,truncated:partial};
    }},async(grant,read,options)=>{
      assert.equal(options.tools,partial);
      assert.equal(options.prefetchedInventory,true);
      const page=JSON.parse(grant.input).inventory;
      assert.equal(page.candidates[0].cc,row.cc);
      return {text:JSON.stringify({finding:'Found engine.test.',inventory_sha256:[page.inventory_sha256]})};
    });
    assert.deepEqual(queries,[{}]);
    assert.equal(result.status,'answered');
  }
});


test('independent Factory QA can cite the prefetched frozen case selection in one turn',async()=>{
  const ref='d'.repeat(64), other='e'.repeat(64);
  const caseSelection={selection_ref:{sha256:ref},ranking_diagnostics:{
    calculation_from_recorded_folds:[{method:'candidate',mean_gain:0.01889,min_mean_gain:0.02,winning_folds:3,folds:3}]}};
  const inventory={inventory_sha256:'f'.repeat(64),run_id:'r',task_id:'t',node_id:'n',total:0,truncated:false,candidates:[]};
  let citation=ref, calls=0;
  const ask=()=>runFactoryQA({question:'Why did this frozen selection keep the incumbent?',caseId:'case',
    caseSelection,prefetch:true,readInventory:async()=>inventory},async (action,_read,options)=>{
    calls++;
    assert.equal(options.tools,false);
    assert.deepEqual(JSON.parse(action.input).verified_factory_selection,caseSelection);
    return {text:JSON.stringify({finding:'The recorded improvement fell below the threshold.',
      selection_sha256:[citation]})};
  });
  const answer=await ask();
  assert.equal(answer.status,'answered');
  assert.deepEqual(JSON.parse(answer.text).selection_sha256,[ref]);
  assert.equal(calls,1);
  citation=other;
  assert.equal((await ask()).status,'unresolved');
});
