import {readFileSync, writeFileSync, renameSync, openSync, closeSync, constants, fstatSync, mkdirSync, rmSync, lstatSync} from 'node:fs';
import {fileURLToPath, pathToFileURL} from 'node:url';
import {randomUUID} from 'node:crypto';
import path from 'node:path';
import {Store} from '../rsi/store/index.js';
import {Controller} from '../rsi/core/index.js';
import {loadSkills} from '../rsi/skills/index.js';
import {digest} from '../rsi/records/index.js';
import {evaluateOpportunity, rankOpportunities} from '../rsi/workflow/evidence.js';

import {factoryContext} from '../rsi/skills/factory-context.js';

const source = fileURLToPath(new URL('../',import.meta.url));
// Retrieve a few source citations from the immutable map produced by init/refresh.
// These describe the checkout; live process and run facts come from the collector.
export function warmupMemory(controller) {
  const ref=controller.store.events({type:'map_published'}).at(-1)?.payload.ref;
  if (!ref) return null;
  const record=controller.store.resolve(ref);
  if(record.kind!=='factory_map_snapshot' || record.visibility!=='development' ||
     record.factory_id!==controller.factoryId || record.producer.role!=='orchestrator') return null;
  const map=record.payload;
  const conflicts=new Set((map.conflicts??[]).flatMap(c=>c.finding_ids));
  const byId=new Map(map.findings.filter(f=>f.status==='current' && f.basis==='document' &&
    !conflicts.has(f.id) && !/redacted|credential|password|token.file|secret/i.test(f.source.quote))
    .map(f=>[f.id,f]));
  const used=new Set(), excerpts=[];
  for(const q of (map.question_reports??[]).slice(0,4)) {
    const evidence=q.finding_ids.map(id=>byId.get(id)).filter(f=>f && !used.has(f.id));
    const relevance=f=>new Set(f.source.quote.toLowerCase().match(/\b(planner|scheduler|worker|workflow|studio|verifier|release|build|lab|report|capsule|cc)\b/g)).size;
    evidence.sort((a,b)=>relevance(b)-relevance(a));
    const f=evidence.find(f=>relevance(f)>0);
    if(!f) continue;
    used.add(f.id);
    excerpts.push({question:q.question,document:f.source.path,line:f.source.line,quote:f.source.quote.slice(0,240)});
  }
  return {ref,created:map.created_at,partial:map.partial,document_excerpts:excerpts};
}
function excerpt(text,begin,end) {
  const a=text.indexOf(begin), b=text.indexOf(end,a+begin.length);
  if(a<0||b<a) throw Error('Policy section changed; review the excerpt binding');
  return text.slice(a,b).trim();
}
export async function guidance(controller,release) {
  const skills=controller.activeSkills(await loadSkills({version:release}));
  const rules=readFileSync(path.join(source,'02-evidence-and-triggers.md'),'utf8');
  const diagnosis=readFileSync(path.join(source,'03-diagnosis.md'),'utf8');
  const packet={factory:factoryContext,policies:[
    {name:'02-evidence-and-triggers',sha256:digest(rules),text:excerpt(rules,'## Two ways a case opens','## Cases that open from RSI memory')},
    {name:'03-diagnosis',sha256:digest(diagnosis),text:excerpt(diagnosis,'1. **State the symptom','3. **Locate the layer')}],
    skills:skills.filter(s=>['observe','diagnose'].includes(s.name)),
    thresholds:controller.profile.opportunity,active_skill_pins:controller.status().activeSkillRefs??{}};
  return {...packet,pin:digest(packet)};
}

export function reviewedCandidates(controller) {
  const {store,factoryId}=controller;
  const latest=new Map();
  for(const event of store.events({type:'observer_assessment_reviewed'})){
    if(event.payload.factory_id===factoryId) latest.set(event.payload.candidate_id,event.payload.ref);
  }
  // Includes PR06 openings and opportunities retained before the assessment index existed.
  for(const [candidate,opening] of Object.entries(controller.status().opportunityOpenings??{}))
    if(!latest.has(candidate)) latest.set(candidate,opening.ref);
  const diagnosed=new Set(store.events({type:'observed_opportunity_diagnosed'}).filter(e=>e.payload.factory_id===factoryId)
    .map(e=>{const c=store.resolve(e.payload.decision_ref).payload;return digest([factoryId,c.id,c.runs,c.evidence_refs]);}));
  const candidates=[];
  for(const [id,ref] of latest){
    const record=store.resolve(ref);
    if(record.producer.role!=='controller'||record.factory_id!==factoryId||record.visibility!=='development') continue;
    const c=record.kind==='opportunity'?record.payload:record.payload.artifact_type==='m2_opportunity_assessment'?record.payload.content:null;
    if(!c || c.id!==id || c.decision==='NO_ATTEMPT' || c.trigger!=='rsi_selected' ||
        c.opening?.recurrence?.status!=='passed' || !c.evidence_refs?.length ||
        evaluateOpportunity(c,{},controller.profile).opening.recurrence.status!=='passed') continue;
    const target=store.resolve(c.target_ref);
    if(target.factory_id!==factoryId || target.kind!=='target' || target.visibility!=='development' ||
       !['planner','cc'].includes(target.payload.target_kind)) continue;
    if(!c.evidence_refs.every(r=>{const v=store.resolve(r);return v.visibility==='development'&&v.factory_id===factoryId;})) continue;
    if(diagnosed.has(digest([factoryId,c.id,c.runs,c.evidence_refs]))) continue;
    candidates.push({...c,ref});
  }
  return rankOpportunities(candidates,store.ledger()).map(c=>({
    key:digest([factoryId,c.id,c.runs,c.evidence_refs]),candidate_id:c.id,source_ref:c.ref,
    symptom:c.symptom,quantity:c.metric.quantity,measured:c.metric.value,baseline:c.baseline.value,
    unit:c.metric.unit,conditions:c.metric.conditions,checks:Object.fromEntries(Object.entries(c.opening).map(([name,check])=>[name,check.status])),
    runs:c.runs.length,tasks:c.tasks.length,run_id:c.runs[0]}));
}

export function diagnosisRequestKey(evidenceKey,sourceRef,policyPin) {
  return digest([evidenceKey,sourceRef,policyPin]);
}

// The observer supplies only a vote. Scope, evidence, policy and the request itself are rebuilt here.
export function triage(controller,guide,readVote) {
  const store=controller.store, factory=controller.factoryId;
  return store.transaction(()=>{
    controller.refresh();
    if(digest(controller.status().activeSkillRefs??{})!==digest(guide.active_skill_pins))
      throw Error('Active skills changed during review; refresh context');
    const eligible=reviewedCandidates(controller).map(candidate=>({
      ...candidate,evidence_key:candidate.key,key:diagnosisRequestKey(candidate.key,candidate.source_ref,guide.pin),
    }));
    const queued=store.events({type:'observer_diagnosis_requested'}).filter(e=>e.payload.factory_id===factory);
    const seen=new Set(queued.map(e=>e.payload.key));
    const handledKeys=new Set(store.events({type:'observer_diagnosis_handled'})
      .filter(e=>e.payload.factory_id===factory).map(e=>e.payload.key));
    const diagnosed=new Set(queued.filter(e=>handledKeys.has(e.payload.key)).map(e=>e.payload.evidence_key??e.payload.key));
    const canNominate=candidate=>!seen.has(candidate.key)&&!diagnosed.has(candidate.evidence_key);
    for(const candidate of eligible) {
      if(!canNominate(candidate)) continue;
      const vote=readVote(candidate.key);
      if(vote?.key!==candidate.key || vote.pin!==guide.pin || vote.source_sha!==candidate.source_ref.sha256) continue;
      const payload={...candidate, factory_id:factory,trigger:'rsi_selected',policy_pin:guide.pin,
        skills:guide.skills.map(({name,version,sha256})=>({name,version,sha256})),requested_at:new Date().toISOString()};
      store.appendEvent('observer_diagnosis_requested',payload,{id:'observer-diagnosis/'+candidate.key});
      queued.push({payload});
      seen.add(candidate.key);
    }
    const last=queued.at(-1)?.payload;
    return {published:new Date().toISOString(),guidance:guide,
      candidates:eligible.filter(canNominate).slice(0,8),
      requested:seen.size,last:last?{key:last.key,run:last.run_id,at:last.requested_at,
        state:handledKeys.has(last.key)?'handled':'queued'}:null};
  });
}

function readVote(ops,key) {
  const file=path.join(ops,'observer-state','requests',key+'.json');
  let fd;
  try {
    const candidate=lstatSync(file);
    if(!candidate.isFile()||candidate.size>1024)return null;
    fd=openSync(file,constants.O_RDONLY|constants.O_NOFOLLOW|constants.O_NONBLOCK);
    const info=fstatSync(fd);
    if(!info.isFile()||info.size>1024||info.ino!==candidate.ino||info.dev!==candidate.dev)return null;
    return JSON.parse(readFileSync(fd,'utf8'));
  } catch(e) {if(e.code==='ENOENT'||e.code==='ELOOP'||e instanceof SyntaxError)return null;throw e;}
  finally {if(fd!==undefined)closeSync(fd);}
}
if(process.argv[1] && pathToFileURL(path.resolve(process.argv[1])).href===import.meta.url){
  if(!process.env.RSI_OPERATIONS_DIR)throw Error('Set RSI_OPERATIONS_DIR to the RSI state directory.');
  const ops=path.resolve(process.env.RSI_OPERATIONS_DIR);
  const store=new Store(path.join(ops,'controller'));
  try {
    const config=store.events({type:'workspace_config'}).at(-1)?.payload;
    if(!config)throw Error('Initialize the RSI controller before publishing diagnosis guidance.');
    const controller=new Controller({store,profile:config.profile,factoryId:config.factoryId});
    const guide=await guidance(controller,config.skillRelease??'1');
    const snapshot=triage(controller,guide,key=>readVote(ops,key));
    snapshot.warmup=warmupMemory(controller);
    const file=path.join(ops,'triage/context.json');
    mkdirSync(path.dirname(file),{recursive:true,mode:0o700});
    const temp=file+'.'+randomUUID()+'.tmp';
    try {
      writeFileSync(temp,JSON.stringify(snapshot),{flag:'wx',mode:0o600,flush:true});
      renameSync(temp,file);
    } finally {rmSync(temp,{force:true});}
  } finally {store.close();}
}
