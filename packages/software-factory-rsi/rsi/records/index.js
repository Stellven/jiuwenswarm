import { createHash, randomUUID } from 'node:crypto';
import { ensure } from '../core/errors.js';
export const KINDS = Object.freeze(['budget','autonomy_level','factory_map_snapshot','finding','readiness','target','target_profile','opportunity','experiment_request','evidence_bundle','session','change','operation','qualification','admission','promotion','ledger_entry','artifact']);
export function canonicalJSON(value) {
  function visit(v) {
    ensure(v !== undefined && typeof v !== 'function' && typeof v !== 'symbol' && typeof v !== 'bigint', 'INVALID_RECORD', 'Non-JSON value');
    if (v === null || typeof v !== 'object') { ensure(typeof v !== 'number' || Number.isFinite(v), 'INVALID_RECORD', 'Non-finite number'); return v; }
    if (Array.isArray(v)) { for(let index=0;index<v.length;index++) ensure(Object.hasOwn(v,index),'INVALID_RECORD','Sparse arrays cannot become null measurements'); return v.map(visit); }
    ensure(Object.getPrototypeOf(v) === Object.prototype || Object.getPrototypeOf(v) === null, 'INVALID_RECORD', 'Only plain objects are records');
    return Object.fromEntries(Object.keys(v).sort().map(k => [k, visit(v[k])]));
  }
  return JSON.stringify(visit(value));
}
export const digest = value => createHash('sha256').update(typeof value === 'string' || Buffer.isBuffer(value) ? value : canonicalJSON(value)).digest('hex');
export function validateReference(ref) { ensure(ref && typeof ref.id === 'string' && ref.id.length > 0 && /^[a-f0-9]{64}$/.test(ref.sha256), 'INVALID_REFERENCE', 'Reference requires id and SHA-256'); return ref; }
export function deepFreeze(v) { if (v && typeof v === 'object') { Object.values(v).forEach(deepFreeze); Object.freeze(v); } return v; }
export function validateMetric(m) {
  ensure(m && typeof m==='object' && !Array.isArray(m),'INVALID_METRIC','Metric must be an object');
  for (const k of ['quantity','unit','boundary','aggregation','direction','status','value','samples','conditions']) ensure(Object.hasOwn(m,k),'INVALID_METRIC',`Metric lacks ${k}`);
  ensure(['measured','unavailable','invalid','not_applicable'].includes(m.status),'INVALID_METRIC','Unknown metric status');
  ensure(m.status === 'measured' ? typeof m.value === 'number' && Number.isFinite(m.value) : m.value === null,'INVALID_METRIC','Only measured values are numbers');
  ensure(['higher','lower','neutral'].includes(m.direction) && Array.isArray(m.samples) && m.conditions && typeof m.conditions==='object','INVALID_METRIC','Direction, samples and conditions must be explicit');
  for(const key of ['quantity','unit','boundary','aggregation']) ensure(typeof m[key]==='string' && m[key].length,'INVALID_METRIC',`${key} must be named`);
  if (m.aggregation === 'rate') ensure(Number.isSafeInteger(m.denominator) && m.denominator > 0,'INVALID_METRIC','Rate requires denominator');
  return m;
}

// Schemas enforce authoring shapes; cross-record authorization remains in the
// controller, and domain-specific evidence checks remain at the adapter boundary.
export const PAYLOAD_SCHEMAS = Object.freeze({
  artifact: {required:['artifact_type','content']},
  budget: {required:['id','expires_at','spark_time_h','tokens','model_calls','hidden_loop_queries','concurrent_sessions','improver_share','autonomy_level_ceiling']},
  autonomy_level: {required:['level','evidence','counts']},
  factory_map_snapshot: {required:['sources','findings','readiness','mapping','gaps']},
  finding: {required:['text','knowledge_status','basis','status','source','dependencies']},
  readiness: {required:['operation','status','evidence','reason']},
  target: {required:['object_id','scope','mutable_paths','protected_paths','effect_class']},
  target_profile: {required:['mandatory_tests','objective','margins','guards','splits','limits','actor_identities']},
  opportunity: {required:['symptom','runs','tasks','trigger']},
  experiment_request: {required:['kind','arms','held_equal','workloads','target','guards','protocol','budget','stop_rules','required_returns','frozen_at']},
  evidence_bundle: {required:['request_ref','runs','metrics','counts']},
  session: {required:['status','scope','target_ref','profile_ref','map_ref','policy_ref','adapter_ref','improver_refs','budget_ref']},
  change: {required:['parent_ref','child_ref','diff_ref','predictions','disproved_if']},
  operation: {required:['idempotency_key','session_id','input_refs','status','costs']},
  qualification: {required:['stage','session_id','child_ref','parent_ref','profile_ref','evidence_ref','verdict','signature']},
  admission: {required:['child_ref','qualification_ref','critic_ref','standing']},
  promotion: {required:['child_ref','confirmation_ref','autonomy_level','standing','watch_window']},
  ledger_entry: {required:['target','outcome','reason','costs','measured','predictions']}
});
export function validatePayload(kind,p) {
  const schema=PAYLOAD_SCHEMAS[kind];
  ensure(schema && p && typeof p==='object' && !Array.isArray(p),'INVALID_PAYLOAD','Payload must be a known record mapping');
  for(const key of schema.required) ensure(Object.hasOwn(p,key) && p[key]!==undefined,'INVALID_PAYLOAD',`${kind} lacks ${key}`);
  const array=(key)=>ensure(Array.isArray(p[key]),'INVALID_PAYLOAD',`${kind}.${key} must be an array`);
  const member=(key,values)=>ensure(values.includes(p[key]),'INVALID_PAYLOAD',`${kind}.${key} is unknown`);
  const text=(key)=>ensure(typeof p[key]==='string' && p[key].length,'INVALID_PAYLOAD',`${kind}.${key} must be named`);
  for(const key of ['parent_ref','child_ref','diff_ref','target_ref','profile_ref','map_ref','policy_ref','adapter_ref','budget_ref','request_ref','evidence_ref','qualification_ref','critic_ref','confirmation_ref']) if(Object.hasOwn(p,key)) validateReference(p[key]);
  if(kind==='artifact') text('artifact_type');
  if(kind==='factory_map_snapshot') for(const key of schema.required) array(key);
  if(kind==='finding') {
    text('text'); member('knowledge_status',['assumed','reported','measured']); member('basis',['code','document','inferred','execution']);
    member('status',['current','stale','contradicted','retired']); array('dependencies');
    ensure(p.source && typeof p.source.path==='string' && Number.isSafeInteger(p.source.line) && p.source.line>0 && /^[a-f0-9]{64}$/.test(p.source.sha256),'INVALID_PAYLOAD','Finding source needs path, line and hash');
    ensure(p.knowledge_status!=='measured'||p.basis==='execution','INVALID_PAYLOAD','Inspection alone cannot produce measured findings');
  }
  if(kind==='readiness') { text('operation'); text('reason'); member('status',['unavailable','found','verified','stale','blocked']); array('evidence'); ensure(p.status!=='verified'||p.evidence.length,'INVALID_PAYLOAD','Verified readiness needs evidence'); }
  if(kind==='target') {
    text('object_id'); member('scope',['factory','improver']); array('mutable_paths'); array('protected_paths');
    text('effect_class');
    for(const key of ['mutable_paths','protected_paths']) ensure(p[key].every(x=>typeof x==='string'&&x.length),'INVALID_PAYLOAD','Target paths must be named');
  }
  if(kind==='target_profile') {
    array('mandatory_tests');
    for(const key of ['margins','guards','splits','limits']) ensure(p[key] && typeof p[key]==='object','INVALID_PAYLOAD',`Target profile ${key} must be explicit`);
    ensure(typeof p.actor_identities?.proposer==='string'&&p.actor_identities.proposer.length&&typeof p.actor_identities?.critic==='string'&&p.actor_identities.critic.length&&p.actor_identities.proposer!==p.actor_identities.critic,'INVALID_PAYLOAD','Frozen proposer and critic identities must be distinct');
  }
  if(kind==='opportunity') { array('runs'); array('tasks'); member('trigger',['rsi_selected']); }
  if(kind==='evidence_bundle') { array('runs'); array('metrics'); p.metrics.forEach(validateMetric); ensure(p.counts && typeof p.counts==='object','INVALID_PAYLOAD','Trial counts required'); }
  if(kind==='experiment_request') { member('kind',['engine','factory','improver']); for(const key of ['held_equal','guards','stop_rules','required_returns']) array(key); }
  if(kind==='session') { member('scope',['factory','improver']); array('improver_refs'); p.improver_refs.forEach(validateReference); }
  if(kind==='qualification') { member('stage',['component','factory_confirmation','improver_replay','improver_confirmation']); member('verdict',['QUALIFIED','NO_IMPROVEMENT','INVALID','ERROR']); text('signature'); }
  if(kind==='admission') member('standing',['rsi_sandbox']);
  if(kind==='promotion') member('standing',['factory-confirmed','live_plans','suspended','revoked','retired']);
  if(kind==='autonomy_level') member('level',['A0','A1','A2','A3','A4']);
  if(kind==='budget') {
    member('autonomy_level_ceiling',['A0','A1','A2','A3','A4']);
    for(const key of ['spark_time_h','tokens','model_calls','concurrent_sessions']) ensure(Number.isFinite(p[key])&&p[key]>=0,'INVALID_PAYLOAD',`Invalid budget ${key}`);
    ensure(Number.isFinite(Date.parse(p.expires_at)) && p.improver_share>=0 && p.improver_share<=1,'INVALID_PAYLOAD','Budget expiry and share required');
  }
  return p;
}
export function validateRecord(r) {
  ensure(r && typeof r === 'object','INVALID_RECORD','Record required');
  for (const k of ['schema_version','id','kind','factory_id','created_at','producer','visibility','refs','payload']) ensure(Object.hasOwn(r,k),'INVALID_RECORD',`Missing ${k}`);
  ensure(r.schema_version === '1.0' && KINDS.includes(r.kind),'INVALID_RECORD','Unknown kind or schema version');
  ensure([r.id,r.factory_id].every(x=>typeof x === 'string' && x.length),'INVALID_RECORD','Identity required');
  ensure(typeof r.created_at === 'string' && /Z$/.test(r.created_at) && Number.isFinite(Date.parse(r.created_at)),'INVALID_RECORD','UTC timestamp required');
  ensure(r.producer && ['orchestrator','proposer','critic','lab','referee','custodian','controller','human'].includes(r.producer.role) && Array.isArray(r.producer.skills) && Array.isArray(r.producer.models),'INVALID_RECORD','Producer role and versions required');
  ensure(['development','restricted','custodian_only'].includes(r.visibility),'INVALID_RECORD','Unknown visibility');
  ensure(Array.isArray(r.refs) && r.payload && typeof r.payload === 'object' && !Array.isArray(r.payload),'INVALID_RECORD','References and payload required');
  r.refs.forEach(validateReference); if (r.supersedes) validateReference(r.supersedes);
  validatePayload(r.kind,r.payload);
  canonicalJSON(r); return r;
}
export function createRecord({ id = randomUUID(), created_at = new Date().toISOString(), schema_version = '1.0', producer = {role:'controller',skills:[],models:[]}, visibility = 'development', refs = [], ...rest }) {
  return deepFreeze(validateRecord({schema_version,id,created_at,producer,visibility,refs,...rest}));
}
