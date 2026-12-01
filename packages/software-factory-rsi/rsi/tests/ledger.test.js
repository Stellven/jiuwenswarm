import test from 'node:test';
import assert from 'node:assert/strict';
import { proposerHistory, scoreVisiblePredictions, validateAggregatePredictions, retirementCandidates } from '../store/ledger.js';

test('prediction scoring deduplicates visible cases and hidden exports reject identities',()=>{
  assert.deepEqual(scoreVisiblePredictions(['a','a','b'],['b','c'],['c','c']),{affected_predicted:2,affected_hit:1,unpredicted_regressions:1,hit_rate:.5,status:'measured'});
  assert.equal(scoreVisiblePredictions([],[],[]).hit_rate,null);
  assert.throws(()=>validateAggregatePredictions({affected_predicted:1,affected_hit:1,unpredicted_regressions:0,hidden_ids:['case']}),{code:'HIDDEN_IDENTITY_LEAK'});
});

test('proposer gets bounded unmeasured history while measured negatives remain and original events survive',()=>{
  const entries=Array.from({length:7},(_,i)=>({id:`e${i}`,session_id:`s${i}`,target_ref:'target',outcome:'INVALID',hypothesis:'mechanism',reason:'collector failed',measured:null,costs:{tokens:1}}));
  entries.unshift({id:'measured',session_id:'old',target_ref:'target',outcome:'NO_IMPROVEMENT',reason:'no gain',measured:{gain:0},costs:{tokens:2}});
  const result=proposerHistory(entries,{targetRef:'target',profile:{ledger:{unmeasured_failures_shown:4}}});
  assert.equal(result.length,5);assert.equal(entries.length,8);assert.equal(result[0].measured.gain,0);
});

test('retirement needs distinct measured sessions and only proposes a guarded new change',()=>{
  const profile={ledger:{retirement_window_sessions:4}};
  const entries=Array.from({length:4},(_,i)=>({session_id:`s${i}`,target_ref:'target',outcome:'NO_IMPROVEMENT',gain_beyond_noise:false,measured:{gain:0}}));
  assert.equal(retirementCandidates(entries,profile).length,1);
  assert.equal(retirementCandidates(entries.map(e=>({...e,measured:null})),profile).length,0);
  assert.equal(retirementCandidates([...entries.slice(0,3),entries[2]],profile).length,0);
  assert.ok(retirementCandidates(entries,profile)[0].requires.includes('independent_qualification'));
});
