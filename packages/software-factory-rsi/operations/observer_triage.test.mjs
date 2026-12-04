import test from 'node:test';
import assert from 'node:assert/strict';
import {fixture} from '../integrations/m2/test-support/iteration.mjs';
import {retainReviewedAssessment} from '../integrations/m2/assess.js';
import {digest} from '../rsi/records/index.js';
import {diagnosisRequestKey,guidance,reviewedCandidates,triage,warmupMemory} from './observer_triage.mjs';

test('warmup retrieval uses the latest same-factory map and cites only current uncontested sources',()=>{
  const f=(id,status)=>({id,status,basis:'document',source:{path:'design.md',line:5,quote:'Studio scheduler runs a workflow.'}});
  const ref={id:'latest'}, map={factory_id:'demo',visibility:'development',kind:'factory_map_snapshot',producer:{role:'orchestrator'},
    payload:{findings:[f('a','stale'),f('b','current'),f('c','current')],conflicts:[{finding_ids:['b']}],
    created_at:'2026-12-03',partial:true,question_reports:[{question:'How?',finding_ids:['a','b','c']}] }};
  map.payload.findings[2].source.line=9;
  const controller={factoryId:'demo',store:{events:()=>[{payload:{ref:'old'}},{payload:{ref}}],resolve:r=>{assert.equal(r,ref);return map;}}};
  assert.deepEqual(warmupMemory(controller).document_excerpts,[{question:'How?',document:'design.md',line:9,quote:'Studio scheduler runs a workflow.'}]);
  map.factory_id='other';
  assert.equal(warmupMemory(controller),null);
});

test('policy-bound local votes reach the controller only for eligible evidence, once across restart',async t=>{
  const {controller,open}=await fixture(t);
  const guide=await guidance(controller,'3');
  assert.deepEqual(guide.skills.map(s=>[s.name,s.version]),[['observe','3'],['diagnose','2']]);
  assert.match(guide.policies[0].text,/distinct tasks/);
  const none=triage(controller,guide,()=>null);
  assert.equal(none.candidates.length,1);
  const [c]=none.candidates;
  const vote={key:c.key,source_sha:c.source_ref.sha256,pin:guide.pin};
  for(const bad of [{...vote,pin:'old'},{...vote,source_sha:'wrong'},{...vote,key:'untrusted'}])
    assert.equal(triage(controller,guide,()=>bad).requested,0);
  const good=triage(controller,guide,()=>vote);
  assert.equal(good.candidates.length,0);
  assert.equal(good.last.state,'queued');
  const reopened=open();
  assert.equal(triage(reopened,guide,()=>vote).requested,1);
  assert.equal(reopened.store.events({type:'observer_diagnosis_requested'}).length,1);
});

test('assessment revisions and policy changes can renew a vote until its evidence is diagnosed',async t=>{
  const {controller,open}=await fixture(t);
  const guide=await guidance(controller,'3');
  const changed={...guide,pin:digest([guide.pin,'new policy'])};
  const candidate=reviewedCandidates(controller)[0];
  const record=controller.store.resolve(candidate.source_ref);
  const first={...record.payload};
  const revised={...first,reason:'Reassessed opening checks'};
  const prior=retainReviewedAssessment(controller,first,record.refs);
  assert.deepEqual(retainReviewedAssessment(controller,first,record.refs),prior);
  const voteFor=(assessment,current)=>key=>({key,pin:current.pin,source_sha:assessment.sha256});
  let before=triage(controller,guide,voteFor(prior,guide));
  assert.equal(before.requested,1);
  const evidenceKey=candidate.key;
  assert.equal(before.last.key,diagnosisRequestKey(evidenceKey,prior,guide.pin));
  assert.equal(triage(controller,changed,voteFor(prior,guide)).requested,1);
  before=triage(controller,changed,voteFor(prior,changed));
  assert.equal(before.requested,2);
  const next=retainReviewedAssessment(controller,revised,record.refs);
  assert.notEqual(next.sha256,prior.sha256);
  const reopened=open();
  assert.deepEqual(reviewedCandidates(reopened)[0].source_ref,next);
  assert.equal(triage(reopened,changed,voteFor(prior,changed)).requested,2);
  const queued=triage(reopened,changed,voteFor(next,changed));
  assert.equal(queued.requested,3);
  reopened.store.appendEvent('observer_diagnosis_handled',{factory_id:reopened.factoryId,key:queued.last.key},{
    id:'observer-diagnosis-handled/'+queued.last.key,
  });
  retainReviewedAssessment(reopened,first,record.refs);
  const final=open();
  assert.deepEqual(reviewedCandidates(final)[0].source_ref,prior);
  assert.equal(final.store.events({type:'observer_assessment_reviewed'}).length,3);
  const another={...guide,pin:digest([guide.pin,'another policy'])};
  const noRequery=triage(final,another,voteFor(prior,another));
  assert.equal(noRequery.requested,3);
  assert.deepEqual(noRequery.candidates,[]);
});
