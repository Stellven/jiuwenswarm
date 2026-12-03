import test from 'node:test';
import assert from 'node:assert/strict';
import { artifact, prepareAssessmentTarget } from './assess.js';
import { attemptCost, fixture, mutable, protectedFile, sessionCost } from './test-support/iteration.mjs';
import {
  approveIterationPlan, finishIterationSession, getIterationSession, listIterationSessions,
  loadIterationPlan, openIterationSession, recordIterationPhase, reserveIterationAttempt,
  verifyIterationAuthority, verifyIterationPaths,
} from './iteration-authority.js';

test('an approved private session reserves once and persists attempts and final traces across restart', async t => {
  const {controller,open,plan} = await fixture(t);
  const planRef = approveIterationPlan({controller,plan});
  assert.deepEqual(approveIterationPlan({controller,plan}),planRef);
  const {id:sessionId} = openIterationSession({controller,planRef});
  assert.equal(controller.status().level,'A1');
  assert.deepEqual(loadIterationPlan({controller,planRef}),plan);
  assert.doesNotThrow(() => verifyIterationPaths({controller,sessionId,paths:[mutable]}));
  assert.throws(() => verifyIterationPaths({controller,sessionId,paths:[protectedFile]}),{code:'PROTECTED_PATH'});
  assert.throws(() => controller.charge({sessionId,cost:attemptCost}),{code:'AUTONOMY_REQUIRED'});

  const reservation = reserveIterationAttempt({controller,sessionId,number:1});
  assert.equal(reservation.phase,'reserved');
  assert.throws(() => reserveIterationAttempt({controller,sessionId,number:2}),{code:'ITERATION_ATTEMPT_PENDING'});
  const proposal = {sessionId,number:1,from:'reserved',to:'proposing'};
  assert.equal(recordIterationPhase({controller,...proposal}).applied,true);
  const resumed = open();
  assert.equal(recordIterationPhase({controller:resumed,...proposal}).applied,false);
  assert.equal(reserveIterationAttempt({controller:resumed,sessionId,number:1}).phase,'proposing');
  const trace = artifact(resumed,'m2_test_trace',{result:'proposal retained'});
  const stages = ['proposing','proposed','reviewing','approved','built','submitted','candidate'];
  for (const [index,from] of stages.slice(0,-1).entries()) {
    recordIterationPhase({controller:resumed,sessionId,number:1,from,to:stages[index+1],refs:[trace],result:{ref:trace}});
  }
  reserveIterationAttempt({controller:resumed,sessionId,number:2});
  recordIterationPhase({controller:resumed,sessionId,number:2,from:'reserved',to:'failed',result:{reason:'bounded known failure'}});
  assert.throws(() => reserveIterationAttempt({controller:resumed,sessionId,number:3}),{code:'ITERATION_LIMIT'});
  const terminal = {controller:resumed,sessionId,outcome:'UNEVALUATED_CANDIDATE',refs:[trace]};
  assert.equal(finishIterationSession(terminal).status,'UNEVALUATED_CANDIDATE');
  assert.equal(finishIterationSession(terminal).standing,null);
  const restarted = open();
  const session = getIterationSession({controller:restarted,sessionId});
  assert.deepEqual(session.spent,sessionCost);
  assert.deepEqual(session.attempts[0].history.at(-1).refs,[trace]);
  assert.deepEqual(listIterationSessions(restarted),[session]);
  assert.equal(restarted.store.events({type:'iteration_attempt_reserved'}).length,2);
  assert.equal(restarted.store.events({type:'iteration_plan_approved'}).length,1);
  assert.equal(restarted.status().budget.spent.spark_time_h,3);
  assert.equal(openIterationSession({controller:restarted,planRef}).id,sessionId);
});

test('authority rejects a ceiling below A2, legacy source and an unauthorized reviewed path', async t => {
  const restricted = await fixture(t,{ceiling:'A1'});
  assert.throws(() => approveIterationPlan(restricted),{code:'AUTONOMY_REQUIRED'});
  const legacy = await fixture(t,{readOnly:true});
  assert.throws(() => approveIterationPlan(legacy),{code:'PROTECTED_PATH'});
  const {controller,plan,config,reviewedTarget} = await fixture(t);
  await assert.rejects(prepareAssessmentTarget({controller,config,target:{...reviewedTarget,mutable_paths:[protectedFile]}}),
    /Author declaration does not allow/);
  assert.throws(() => approveIterationPlan({controller,plan:{...plan,mutable_paths:[mutable.toUpperCase()]}}),{code:'PROTECTED_PATH'});
  assert.throws(() => approveIterationPlan({controller,plan:{...plan,reproduction_key:'wrong-key'}}),
    {code:'ITERATION_REPRODUCTION_REQUIRED'});
});

test('stale authority and an ambiguous model outcome cannot start another attempt', async t => {
  const {controller,plan,publishMap} = await fixture(t);
  const planRef = approveIterationPlan({controller,plan});
  const {id:sessionId} = openIterationSession({controller,planRef});
  reserveIterationAttempt({controller,sessionId,number:1});
  recordIterationPhase({controller,sessionId,number:1,from:'reserved',to:'proposing'});
  recordIterationPhase({controller,sessionId,number:1,from:'proposing',to:'outcome_unknown'});
  assert.throws(() => reserveIterationAttempt({controller,sessionId,number:2}),{code:'ITERATION_ATTEMPT_PENDING'});
  publishMap('replacement-map');
  assert.throws(() => verifyIterationAuthority({controller,sessionId}),{code:'OPERATION_UNVERIFIED'});
  assert.equal(finishIterationSession({controller,sessionId,outcome:'ERROR'}).status,'ERROR');
});

test('an expired attempt can close with its unacknowledged phase retained', async t => {
  const {controller,plan,setNow} = await fixture(t);
  const planRef = approveIterationPlan({controller,plan});
  const {id:sessionId} = openIterationSession({controller,planRef});
  reserveIterationAttempt({controller,sessionId,number:1});
  recordIterationPhase({controller,sessionId,number:1,from:'reserved',to:'proposing'});
  setNow(plan.deadline);
  assert.throws(() => verifyIterationAuthority({controller,sessionId}),{code:'BUDGET_EXPIRED'});
  assert.throws(() => finishIterationSession({controller,sessionId,outcome:'NO_IMPROVEMENT'}),
    {code:'ITERATION_TERMINAL_CONFLICT'});
  const stopped = finishIterationSession({controller,sessionId,outcome:'ERROR',result:{reason:'Approved deadline expired'}});
  assert.equal(stopped.attempts[0].phase,'outcome_unknown');
  assert.deepEqual(stopped.spent,attemptCost);
  assert.throws(() => reserveIterationAttempt({controller,sessionId,number:2}),{code:'ITERATION_STOPPED'});
});
