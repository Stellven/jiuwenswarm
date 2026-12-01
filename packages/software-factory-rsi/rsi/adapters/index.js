import { ensure } from '../core/errors.js';

export const OPERATIONS = Object.freeze(['describe_factory','snapshot_sources','list_targets','read_target','read_runs','read_trace','read_budget','check_mapping','create_child','submit_factory_attempt','submit_lab_experiment','read_operation','cancel_operation','collect_artifacts','request_qualification','verify_attestation','admit_child','promote','roll_back','read_events']);
export const MUTATING_OPERATIONS = Object.freeze(['create_child','submit_factory_attempt','submit_lab_experiment','cancel_operation','request_qualification','admit_child','promote','roll_back']);
const own = (o,k) => o !== null && typeof o === 'object' && Object.hasOwn(o,k);
export function exactRef(ref) { return !!ref && typeof ref.id === 'string' && ref.id.length > 0 && /^[a-f0-9]{64}$/.test(ref.sha256); }
export function sameRef(a,b) { return exactRef(a) && exactRef(b) && a.id === b.id && a.sha256 === b.sha256; }
export function validateManifest(m) {
  ensure(m && typeof m.factory_id === 'string' && typeof m.version === 'string' && Array.isArray(m.schema_versions) && m.schema_versions.length, 'INVALID_INPUT', 'Adapter identity and supported schema versions are required');
  ensure(m.operations && typeof m.operations === 'object', 'INVALID_INPUT', 'Operation capabilities are required');
  for (const [name,op] of Object.entries(m.operations)) {
    ensure(OPERATIONS.includes(name), 'INVALID_INPUT', `Unknown operation ${name}`);
    ensure(['available','unavailable','unauthorized'].includes(op.availability), 'INVALID_INPUT', `Explicit availability required for ${name}`);
    ensure(['unavailable','found','verified','stale','blocked'].includes(op.readiness), 'INVALID_INPUT', `Readiness required for ${name}`);
    ensure(typeof op.reason === 'string', 'INVALID_INPUT', `Reason required for ${name}`);
    if(op.readiness === 'verified') ensure(Array.isArray(op.evidence_refs) && op.evidence_refs.length && op.evidence_refs.every(exactRef) && exactRef(op.environment_ref) && op.adapter_version === m.version, 'INVALID_INPUT', 'Verification must identify exact adapter and environment');
  }
  return m;
}
export function assertOperationReady(manifest, operation, {environment_ref, adapter_version = manifest.version} = {}) {
  validateManifest(manifest);
  ensure(OPERATIONS.includes(operation),'UNSUPPORTED',`Unknown operation ${operation}`);
  const op = manifest.operations[operation];
  ensure(op && op.availability !== 'unavailable','UNSUPPORTED',`${operation} is unavailable`);
  ensure(op.availability !== 'unauthorized','NOT_ALLOWED',`${operation} is unauthorized`);
  ensure(op.readiness === 'verified','STALE_MAPPING',`${operation} is not verified`,{readiness:op.readiness});
  ensure(adapter_version === manifest.version && sameRef(op.environment_ref,environment_ref),'STALE_MAPPING','Operation verification does not cover this adapter/environment');
  return op;
}
function noSecrets(value) {
  if(Array.isArray(value)) return value.every(noSecrets);
  if(value && typeof value === 'object') return Object.entries(value).every(([k,v]) => !/(password|secret|credential|access_token|api_key|private_key|authorization)/i.test(k) && noSecrets(v));
  return typeof value !== 'string' || !/(-----BEGIN (?:\w+ )?PRIVATE KEY|Bearer\s+[\w.-]+|(?:https?:\/\/)[^\s/]+:[^\s/]+@)/i.test(value);
}
export function validateMutationRequest(request, {now=Date.now(), expectedFactoryId} = {}) {
  ensure(request && MUTATING_OPERATIONS.includes(request.operation),'INVALID_INPUT','A recognized mutation operation is required');
  for (const key of ['factory_id','session_id','idempotency_key']) ensure(typeof request[key] === 'string' && request[key].length,'INVALID_INPUT',`${key} is required`);
  if(expectedFactoryId !== undefined) ensure(request.factory_id === expectedFactoryId,'INVALID_INPUT','Wrong factory');
  ensure(exactRef(request.budget_ref),'INVALID_INPUT','Exact budget reference required');
  ensure(request.input_refs && !Array.isArray(request.input_refs) && Object.keys(request.input_refs).length && Object.values(request.input_refs).every(exactRef),'INVALID_INPUT','Exact input references required');
  ensure(Number.isFinite(Date.parse(request.deadline)) && Date.parse(request.deadline)>now,'DEADLINE_EXCEEDED','Mutation deadline has elapsed or is invalid');
  ensure(noSecrets(request),'INVALID_INPUT','Credentials cannot enter requests or receipts');
  return request;
}
export function validateReceipt(receipt, request, {adapterVersion}={}) {
  ensure(receipt && noSecrets(receipt),'INVALID_INPUT','Missing receipt or credential disclosure');
  for(const key of ['factory_id','operation','session_id','idempotency_key']) ensure(receipt[key] === request[key],'INVALID_INPUT',`Receipt ${key} mismatch`);
  ensure(typeof receipt.adapter_version === 'string' && (!adapterVersion || receipt.adapter_version===adapterVersion),'INVALID_INPUT','Receipt adapter version mismatch');
  ensure(typeof receipt.job_id === 'string' && receipt.job_id.length,'INVALID_INPUT','Receipt job identity required');
  ensure(own(receipt,'arguments_used') && JSON.stringify(sort(receipt.arguments_used)) === JSON.stringify(sort(request)),'INVALID_INPUT','Receipt must report exactly the requested arguments');
  ensure(['pending','running','completed','failed','cancelled','outcome_unknown'].includes(receipt.status),'INVALID_INPUT','Unknown receipt status');
  return receipt;
}
function sort(v) { return Array.isArray(v)?v.map(sort):v && typeof v==='object'?Object.fromEntries(Object.keys(v).sort().map(k=>[k,sort(v[k])])):v; }
export function reconcileOutcome(intent, result) {
  ensure(result && result.idempotency_key===intent.idempotency_key,'OUTCOME_UNKNOWN','Reconciliation must identify the original idempotency key');
  ensure(['found','not_found','unknown'].includes(result.state),'INVALID_INPUT','Unknown reconciliation state');
  if(result.state==='found') {validateReceipt(result.receipt,intent); return {action:'record',receipt:result.receipt};}
  if(result.state==='not_found' && result.authoritative===true && result.deduplication_supported===true) return {action:'retry_same_key',idempotency_key:intent.idempotency_key};
  return {action:'hold',reason:'Outcome remains unknown; unattended retry forbidden'};
}
export function validateExposureReceipt(receipt, childRef) {
  ensure(receipt && ['installed','loaded','invoked','useful'].every(k=>typeof receipt[k]==='boolean'),'INVALID_INPUT','Exposure stages must be explicit');
  ensure(sameRef(receipt.child_ref,childRef),'INVALID_INPUT','Exposure receipt identifies another child');
  ensure((!receipt.useful || receipt.invoked) && (!receipt.invoked || receipt.loaded) && (!receipt.loaded || receipt.installed),'INVALID_INPUT','Contradictory exposure stages');
  ensure(Array.isArray(receipt.loaded_refs) && receipt.loaded_refs.every(exactRef) && Array.isArray(receipt.invocation_refs) && receipt.invocation_refs.every(exactRef),'INVALID_INPUT','Exact load and invocation evidence required');
  ensure(!receipt.loaded || receipt.loaded_refs.some(r=>sameRef(r,childRef)),'INVALID_INPUT','Loaded child must be identified');
  ensure(!receipt.invoked || receipt.invocation_refs.length,'INVALID_INPUT','Invocation evidence required');
  return receipt;
}
