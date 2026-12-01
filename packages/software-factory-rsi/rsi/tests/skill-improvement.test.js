import test from 'node:test';
import assert from 'node:assert/strict';
import { digest } from '../records/index.js';
import { loadSkills, resolveActiveSkills, resolveSessionSkills, resolveSkillRef, skillContext, validateSkillRevision, validateSkillVersion } from '../skills/index.js';
import { selectImproverCampaign, validateImproverProbation, validatePairedConfirmation } from '../workflow/improver.js';

const ref = id => ({id,sha256:digest(id)});
const parentSkillRef = ref('diagnose.1');
const childSkillRef = ref('diagnose.2');

test('only controller-selected skill artifacts overlay baseline and frozen session refs preserve the old version', async () => {
  const baseline = await loadSkills();
  const parent = baseline.find(s => s.name === 'diagnose');
  const text = parent.text.replace('Version: 1','Version: 2') + '\nCheck the current memory provenance.\n';
  const child = {name:'diagnose',version:'2',sha256:digest(text),text};
  const artifact = content => ({kind:'artifact',factory_id:'factory',visibility:'development',payload:{artifact_type:'rsi_skill',content}});
  const entries = new Map([[parentSkillRef.id,artifact(parent)],[childSkillRef.id,artifact(child)]]);
  const store = {resolve: key => entries.get(key.id)};

  assert.equal(resolveActiveSkills(store,{baseline,factoryId:'factory'}).find(s => s.name === 'diagnose').version,'1');
  const active = resolveActiveSkills(store,{baseline,activeRefs:{diagnose:childSkillRef},factoryId:'factory'});
  assert.deepEqual(active.find(s => s.name === 'diagnose'),child);
  const frozen = resolveSessionSkills(store,[parentSkillRef],'factory');
  assert.equal(frozen.diagnose.version,'1');
  assert(Object.isFrozen(frozen) && Object.isFrozen(frozen.diagnose));
  const controller = {store,factoryId:'factory',status:() => ({sessions:{session:{improverRefs:[parentSkillRef]}}}),buildContext:() => []};
  const context = {controller,sessionId:'session',role:'orchestrator',recordRefs:[]};
  assert.equal(skillContext({...context,skill:parent}).skill.version,'1');
  assert.throws(() => skillContext({...context,skill:child}),{code:'UNFROZEN_SESSION'});
  assert.throws(() => resolveSessionSkills(store,[parentSkillRef,childSkillRef],'factory'),{code:'UNFROZEN_SESSION'});
  assert.throws(() => resolveActiveSkills(store,{baseline,activeRefs:{critic:childSkillRef},factoryId:'factory'}),{code:'PROTECTED_SKILL'});
  assert.throws(() => resolveActiveSkills(store,{baseline,activeRefs:{observe:childSkillRef},factoryId:'factory'}),{code:'INVALID_SKILL_VERSION'});
  assert.throws(() => resolveSkillRef(store,childSkillRef,{factoryId:'other-factory'}),{code:'INVALID_SKILL_REF'});
  assert.throws(() => validateSkillVersion({...child,text:`${text}tampered`}),{code:'INVALID_SKILL_VERSION'});
  const relabelled = text.replace('diagnose','observe');
  assert.throws(() => validateSkillVersion({...child,text:relabelled,sha256:digest(relabelled)}),{code:'INVALID_SKILL_VERSION'});
  assert.deepEqual(validateSkillRevision(parent,child),child);
  const versionOnly = parent.text.replace('Version: 1','Version: 2');
  assert.throws(() => validateSkillRevision(parent,{...child,text:versionOnly,sha256:digest(versionOnly)}),{code:'UNCHANGED_CHILD'});
  const critic = baseline.find(skill => skill.name === 'critic');
  const criticText = critic.text.replace('Version: 1','Version: 2') + '\nDescribe the rejection.\n';
  assert.throws(() => validateSkillRevision(critic,{...critic,version:'2',text:criticText,sha256:digest(criticText)}),{code:'PROTECTED_SKILL'});
});

async function campaignFixture() {
  const skillRefs = await loadSkills();
  const skill = skillRefs.find(candidate => candidate.name === 'diagnose');
  const closedSessions = Array.from({length:5},(_,i) => ({id:`session-${i}`,status:'NO_IMPROVEMENT',scope:'factory',improverRefs:[parentSkillRef]}));
  const ledger = closedSessions.map(s => ({id:`ledger/${s.id}`,type:'ledger',payload:{session_id:s.id,
    change:{child_ref:ref(`child/${s.id}`)},outcome:'memory_evidence',qualification_digest:digest(`qualification/${s.id}`),
    skill_name:'diagnose',symptom:'Attribution overturned',skill_ref:parentSkillRef,skill_content_sha256:skill.sha256}}));
  const memory = {id:'memory/diagnose',status:'referee_confirmed',target:{kind:'rsi_skill',name:'diagnose'},rootCause:'Ignored contrary trace',attempts:ledger.map(({id,payload}) => ({
    sessionId:payload.session_id,current:true,childRef:payload.change.child_ref,lifecycle:[{ledgerEventId:id}],
    outcomes:[{cause_consistent:true,current:true,qualificationDigest:payload.qualification_digest}]
  }))};
  const opportunities = Array.from({length:10},(_,i) => ({id:`opp/${i}`,closed_at:'2026-11-15T00:00:00Z'}));
  return {ledger,opportunities,profile:{improver:{min_recurring_sessions:5,min_closed_opportunities:10}},level:'A2',memoryEntries:[memory],closedSessions,skillRefs};
}

test('campaign requires confirmed memory, exact ledger links and five distinct closed factory sessions', async () => {
  const source = await campaignFixture();
  const [memory] = source.memoryEntries;
  const campaign = selectImproverCampaign(source);
  assert.equal(campaign.status,'open');
  assert.equal(campaign.skill_ref.name,'diagnose');
  assert.equal(campaign.memory_entry_id,memory.id);
  assert.deepEqual(campaign.evidence_sessions,source.closedSessions.map(s => s.id));
  assert.deepEqual(campaign.supporting_policy_clauses,['8','9']);
  assert.equal(selectImproverCampaign({...source,memoryEntries:[]}).status,'unavailable');
  assert.equal(selectImproverCampaign({...source,memoryEntries:[{...memory,status:'advisory'}]}).status,'unavailable');
  assert.equal(selectImproverCampaign({...source,opportunities:[...source.opportunities.slice(0,9),source.opportunities[0]]}).status,'unavailable');
  assert.equal(selectImproverCampaign({...source,ledger:source.ledger.map(row => row.payload)}).status,'unavailable');
  assert.equal(selectImproverCampaign({...source,closedSessions:[...source.closedSessions.slice(0,4),{...source.closedSessions[4],status:'evaluating'}]}).status,'unavailable');
  assert.equal(selectImproverCampaign({...source,closedSessions:[...source.closedSessions.slice(0,4),{...source.closedSessions[4],diagnostic:true}]}).status,'unavailable');
  const attempts = [...memory.attempts.slice(0,4),memory.attempts[0]];
  assert.equal(selectImproverCampaign({...source,memoryEntries:[{...memory,attempts}]}).status,'unavailable');
  const stale = [...memory.attempts.slice(0,4),{...memory.attempts.at(-1),current:false}];
  assert.equal(selectImproverCampaign({...source,memoryEntries:[{...memory,attempts:stale}]}).status,'unavailable');
  assert.equal(selectImproverCampaign({...source,memoryEntries:[{...memory,target:{kind:'rsi_skill',name:'critic'}}]}).status,'unavailable');
});

test('separately recorded closure updates for one opportunity count once', async () => {
  const source = await campaignFixture();
  const firstNine = source.opportunities.slice(0,9).map((payload,index) => ({id:`record/${index}`,payload}));
  const duplicate = {id:'record/duplicate',payload:{...firstNine[0].payload,closed_at:'2026-11-16T00:00:00Z'}};
  assert.equal(selectImproverCampaign({...source,opportunities:[...firstNine,duplicate]}).status,'unavailable');
  const tenth = {id:'record/tenth',payload:source.opportunities.at(-1)};
  assert.equal(selectImproverCampaign({...source,opportunities:[...firstNine,duplicate,tenth]}).status,'open');
});

test('factory memory links the exact signed current qualification and pinned skill to the campaign', async () => {
  const source = await campaignFixture();
  const memory = {...source.memoryEntries[0],target:{kind:'cc',name:'compiler'}};
  assert.equal(selectImproverCampaign({...source,memoryEntries:[memory]}).status,'open');
  const ledger = source.ledger.map(row => ({...row,payload:{...row.payload,skill_name:undefined,outcome:'critic_rejected'}}));
  assert.equal(selectImproverCampaign({...source,memoryEntries:[memory],ledger}).status,'unavailable');
  const attempts = memory.attempts.map(attempt => ({...attempt,outcomes:[]}));
  assert.equal(selectImproverCampaign({...source,memoryEntries:[{...memory,attempts}]}).status,'unavailable');
  const stale = memory.attempts.map(attempt => ({...attempt,outcomes:attempt.outcomes.map(outcome=>({...outcome,current:false}))}));
  assert.equal(selectImproverCampaign({...source,memoryEntries:[{...memory,attempts:stale}]}).status,'unavailable');
  for (const fields of [{qualification_digest:digest('different-qualification')},
    {skill_content_sha256:digest('different-skill-content')},{skill_ref:childSkillRef}]) {
    const badLedger = [...source.ledger];
    badLedger[0] = {...badLedger[0],payload:{...badLedger[0].payload,...fields}};
    assert.equal(selectImproverCampaign({...source,memoryEntries:[memory],ledger:badLedger}).status,'unavailable');
  }
});

test('paired confirmation requires every named guard and the same parent and child refs as the controller', () => {
  const paired = {kind:'paired_sessions',equal_budgets:true,comparable_opportunities:true,parent_skill_ref:parentSkillRef,child_skill_ref:childSkillRef,
    guards:{rollbacks:true,security_halts:true,critic_rejects:true,confirmation_yield:true},parent_confirmed_per_budget:1,child_confirmed_per_budget:2};
  const expected = {parentSkillRef,childSkillRef};
  assert.equal(validatePairedConfirmation(paired,expected),true);
  assert.equal(validatePairedConfirmation({...paired,child_confirmed_per_budget:1},expected),false);
  assert.throws(() => validatePairedConfirmation({...paired,guards:{}},expected),{code:'INVALID_PAIRED_CONFIRMATION'});
  assert.throws(() => validatePairedConfirmation(paired,{...expected,childSkillRef:ref('another-version')}),{code:'INVALID_PAIRED_CONFIRMATION'});
  assert.throws(() => validatePairedConfirmation({...paired,parent_confirmed_per_budget:-1},expected),{code:'INVALID_PAIRED_CONFIRMATION'});
});

function probationFixture() {
  function sessions(prefix,skillRef,improvements,cost) {
    return Array.from({length:5},(_,index) => {
      const id = `${prefix}/${index}`;
      const base = {id,scope:'factory',improverRefs:[skillRef],spent:{...cost}};
      return index >= improvements ? {...base,status:'NO_IMPROVEMENT'} : {...base,status:'QUALIFIED',standing:'live_plans',
        confirmation:{verdict:'QUALIFIED'},watchCompleted:true,change:{child_ref:ref(`${id}/child`)}};
    });
  }
  const baselineSessions = sessions('baseline',parentSkillRef,2,{tokens:20,spark_time_h:2});
  const probationSessions = sessions('probation',childSkillRef,1,{tokens:8,spark_time_h:1});
  const payload = {kind:'improver_probation',parent_skill_ref:parentSkillRef,child_skill_ref:childSkillRef,
    baseline_session_ids:baselineSessions.map(s => s.id),probation_session_ids:probationSessions.map(s => s.id)};
  return {payload,input:{parentSkillRef,childSkillRef,baselineSessions,probationSessions}};
}

test('probation compares measured spend per distinct retained improvement and derives regression', () => {
  const {payload,input} = probationFixture();
  const result = validateImproverProbation(payload,input);
  assert.equal(result.status,'complete');
  assert.deepEqual(result.costs.baseline.tokens,{status:'measured',value:50,numerator:100,denominator:2});
  assert.deepEqual(result.costs.probation.tokens,{status:'measured',value:40,numerator:40,denominator:1});
  input.probationSessions.at(-1).spent.tokens = 30;
  assert.equal(validateImproverProbation({...payload,worse_cost_per_improvement:false},input).status,'regressed');
});

test('probation does not complete with early, misbound, open or unavailable results', () => {
  const {payload,input} = probationFixture();
  const four = input.probationSessions.slice(0,4);
  assert.equal(validateImproverProbation({...payload,probation_session_ids:four.map(s => s.id)},{...input,probationSessions:four}).status,'pending');
  assert.throws(() => validateImproverProbation({...payload,probation_session_ids:[...payload.probation_session_ids.slice(0,4),payload.probation_session_ids[0]]},input),{code:'INVALID_IMPROVER_PROBATION'});
  const last = input.probationSessions.at(-1);
  last.improverRefs = [parentSkillRef];
  assert.throws(() => validateImproverProbation(payload,input),{code:'INVALID_IMPROVER_PROBATION'});
  last.improverRefs = [childSkillRef];
  last.status = 'evaluating';
  assert.throws(() => validateImproverProbation(payload,input),{code:'INVALID_IMPROVER_PROBATION'});
  last.status = 'NO_IMPROVEMENT';
  last.spent.tokens = null;
  assert.equal(validateImproverProbation(payload,input).costs.probation.tokens.status,'unavailable');
  last.spent.tokens = 8;
  input.probationSessions[0].standing = 'suspended';
  const noConfirmation = validateImproverProbation(payload,input);
  assert.equal(noConfirmation.status,'pending');
  assert.deepEqual(noConfirmation.costs.probation.tokens,{status:'unavailable',value:null,numerator:40,denominator:0});
});
