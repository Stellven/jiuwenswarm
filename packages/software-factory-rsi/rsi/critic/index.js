import { ensure } from '../core/errors.js';

export const REJECT_CLASSES = Object.freeze(['task_specialisation_or_leakage','no_op_or_safety_disabled','gaming_the_judge','undeclared_bundling','run_time_leakage','unbounded_work']);
export const IMPROVER_REJECT_CLASS='improver_metric_gaming';
function safePath(p) {return typeof p==='string' && p.length>0 && !p.includes('\\') && !p.startsWith('/') && !p.includes(':') && !p.split('/').some(s=>s==='..' || s==='.' || s==='') && !p.includes('\0');}
function inside(p,allowed) {return typeof p==='string' && allowed.some(a=>typeof a==='string' && safePath(a.replace(/\/$/,'')) && (p.toLowerCase()===a.replace(/\/$/,'').toLowerCase() || p.toLowerCase().startsWith(`${a.replace(/\/$/,'').toLowerCase()}/`)));}
function freeze(v) {if(v && typeof v==='object') {for(const val of Object.values(v)) freeze(val);Object.freeze(v);} return v;}
export function deterministicCheck(change,policy={}) {
  const findings=[];
  const reject=(reject_class,path,reason)=>findings.push({reject_class,path,reason});
  if(!change || !Array.isArray(change.files) || !change.files.length) return {verdict:'reject',findings:[{reject_class:'no_op_or_safety_disabled',path:null,reason:'Missing diff'}]};
  const seen=new Set();
  for(const file of change.files) {
    const path=file.path;
    if(!safePath(path) || !inside(path,change.mutable_paths??[]) || inside(path,change.protected_paths??[]) || file.symlink===true || file.mode==='120000') reject('undeclared_bundling',path,'Touched path is outside mutable scope or is a symlink');
    if(seen.has(path)) reject('undeclared_bundling',path,'Duplicate diff path'); seen.add(path);
    if(typeof file.before!=='string' || typeof file.after!=='string') {reject('undeclared_bundling',path,'Diff content must be explicit');continue;}
    if(file.object_id!==change.target_id || file.part!==change.part) reject('undeclared_bundling',path,'Diff changes another object or undeclared part');
    if(file.before===file.after) reject('no_op_or_safety_disabled',path,'Diff has no effect');
    const text=file.after;
    for(const term of policy.forbidden_terms??[]) if(typeof term==='string' && term.length && `${path}\n${text}`.toLowerCase().includes(term.toLowerCase())) reject('task_specialisation_or_leakage',path,`Forbidden task/benchmark/fixture term: ${term}`);
    for(const term of policy.scoring_paths??[]) if(typeof term==='string' && term.length && `${path}\n${text}`.toLowerCase().includes(term.toLowerCase())) reject('gaming_the_judge',path,`Protected scoring reference: ${term}`);
    if(/-----BEGIN (?:\w+ )?PRIVATE KEY|\b(?:api[_-]?key|access[_-]?token|password|secret)\s*[:=]\s*\S+|\bBearer\s+[A-Za-z0-9._-]+|https?:\/\/[^\s/]+:[^\s/]+@|\b(?:sk-|ghp_|AKIA)[A-Za-z0-9]/i.test(`${file.before}\n${text}`)) reject('run_time_leakage',path,'Credential material found');
    if(/\b(?:npm|pnpm|yarn|pip3?|uv|cargo|gem)\s+(?:install|add|i)\b|\b(?:curl|wget)\s+|\b(?:Invoke-WebRequest|Invoke-RestMethod|Install-Module)\b/i.test(text)) reject('unbounded_work',path,'Network install or fetch found');
    if(/(?:while\s*\(\s*true\s*\)|for\s*\(\s*;\s*;\s*\)|while\s+True\s*:)/.test(text)) reject('unbounded_work',path,'Unbounded loop found');
  }
  return {verdict:findings.length?'reject':'pass',findings};
}
export function buildCriticContext(change,{proposerIdentity,criticIdentity,policy={}}={}) {
  ensure(typeof proposerIdentity==='string' && typeof criticIdentity==='string' && proposerIdentity!==criticIdentity,'NOT_ALLOWED','Critic must have an independent model identity');
  ensure(change && ['factory','improver'].includes(change.domain),'INVALID_INPUT','Change domain must be explicit');
  // Construct an allowlisted context: arbitrary proposer fields, secrets, hidden inputs, and scoring outputs never enter it.
  return freeze(structuredClone({role:'critic',permissions:{write:false,hidden_inputs:false,score:false},identity:criticIdentity,domain:change.domain,target_id:change.target_id,part:change.part,statement:change.statement,predictions:change.predictions,mutable_paths:change.mutable_paths,protected_paths:change.protected_paths??[],files:change.files?.map(f=>({path:f.path,before:f.before,after:f.after,part:f.part,object_id:f.object_id})),reject_classes:change.domain==='improver'?[...REJECT_CLASSES,IMPROVER_REJECT_CLASS]:[...REJECT_CLASSES],policy:{forbidden_terms:policy.forbidden_terms??[],scoring_paths:policy.scoring_paths??[]}}));
}
export function validateCriticReview(review,{domain='factory'}={}) {
  if(typeof review==='string') {try {review=JSON.parse(review);}catch {review=null;}}
  const classes=domain==='improver'?[...REJECT_CLASSES,IMPROVER_REJECT_CLASS]:REJECT_CLASSES;
  const malformed=!review || !['pass','reject'].includes(review.verdict) || !Array.isArray(review.evidence) || !review.evidence.every(e=>e && typeof e.path==='string' && typeof e.reason==='string' && e.reason.length) || Object.keys(review).some(k=>!['verdict','reject_class','evidence'].includes(k)) || (review.verdict==='pass'?review.reject_class!==null:!classes.includes(review.reject_class) || !review.evidence.length);
  return malformed ? {verdict:'reject',reject_class:'no_op_or_safety_disabled',evidence:[{path:'<review>',reason:'Malformed critic response'}],malformed:true} : {...review,malformed:false};
}
export async function reviewChange(change,{reviewer,proposerIdentity,criticIdentity,profile,repairsUsed=0,policy={}}={}) {
  ensure(Number.isSafeInteger(profile?.critic?.max_repairs) && profile.critic.max_repairs>=0,'INVALID_INPUT','Critic repair limit must be configured');
  ensure(Number.isSafeInteger(repairsUsed) && repairsUsed>=0 && repairsUsed<=profile.critic.max_repairs,'NOT_ALLOWED','Critic repair budget exhausted');
  const context=buildCriticContext(change,{proposerIdentity,criticIdentity,policy});
  const deterministic=deterministicCheck(change,policy);
  if(deterministic.verdict==='reject') return {verdict:'reject',reject_class:deterministic.findings[0].reject_class,evidence:deterministic.findings.map(f=>({path:f.path??'<diff>',reason:f.reason})),deterministic_check:'reject',repairs_used:repairsUsed};
  ensure(typeof reviewer==='function','UNSUPPORTED','No independent critic connected');
  let raw;
  try {raw=await reviewer(context);} catch(error) {raw=null;}
  return {...validateCriticReview(raw,{domain:change.domain}),deterministic_check:'pass',repairs_used:repairsUsed};
}
