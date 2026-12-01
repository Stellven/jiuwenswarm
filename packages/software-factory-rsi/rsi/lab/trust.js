import { createPublicKey, verify, KeyObject } from 'node:crypto';
import { ensure } from '../core/errors.js';
import { sameRef } from '../adapters/index.js';

export function canonicalJSON(value) {
  function canonical(v) {
    ensure(v !== undefined && typeof v !== 'function' && typeof v !== 'symbol' && typeof v !== 'bigint','INVALID_INPUT','Non-JSON signature payload');
    if(v === null || typeof v !== 'object') {ensure(typeof v !== 'number' || Number.isFinite(v),'INVALID_INPUT','Non-finite signature payload'); return v;}
    if(Array.isArray(v)) return v.map(canonical);
    ensure(Object.getPrototypeOf(v)===Object.prototype || Object.getPrototypeOf(v)===null,'INVALID_INPUT','Signature payload must be plain JSON');
    return Object.fromEntries(Object.keys(v).sort().map(k=>[k,canonical(v[k])]));
  }
  return JSON.stringify(canonical(value));
}
export function attestationBytes(attestation) { const {signature,...payload}=attestation; return Buffer.from(canonicalJSON(payload)); }

/** Public-key verification only. The replay store must be protected, durable, and shared across restarts. */
export function createAttestationVerifier({publicKeys,replayStore,maxAgeMs,clockSkewMs,now=Date.now}) {
  ensure(publicKeys && replayStore && typeof replayStore.has==='function' && typeof replayStore.add==='function','INVALID_INPUT','Pinned keys and durable replay store required');
  ensure(Number.isFinite(maxAgeMs) && maxAgeMs>0 && Number.isFinite(clockSkewMs) && clockSkewMs>=0,'INVALID_INPUT','Freshness policy must be configured');
  const keys = new Map(Object.entries(publicKeys).map(([id,key])=>{
    ensure(key instanceof KeyObject || typeof key==='string' || Buffer.isBuffer(key),'INVALID_INPUT','Pinned keys must be public KeyObjects or public PEM bytes');
    ensure(key?.type!=='private' && !(typeof key==='string' && /PRIVATE KEY/.test(key)) && !(Buffer.isBuffer(key) && key.includes(Buffer.from('PRIVATE KEY'))),'INVALID_INPUT','Private keys are forbidden at the verifier boundary');
    const pk=key instanceof KeyObject?key:createPublicKey(key);
    ensure(pk.type==='public' && pk.asymmetricKeyType==='ed25519','INVALID_INPUT','Only Ed25519 public keys are accepted'); return [id,pk];
  }));
  function check(a,expected) {
    ensure(a && expected && typeof a.signer_id==='string' && keys.has(a.signer_id),'REFEREE_INTEGRITY','Untrusted signer');
    ensure(['component','factory_confirmation','improver_replay','improver_confirmation'].includes(a.stage),'REFEREE_INTEGRITY','Unknown attestation stage');
    for(const key of ['stage','factory_id','session_id']) ensure(typeof expected[key]==='string' && a[key]===expected[key],'REFEREE_INTEGRITY',`Attestation ${key} mismatch`);
    for(const key of ['child_ref','parent_ref','profile_ref','evidence_ref']) ensure(sameRef(a[key],expected[key]),'REFEREE_INTEGRITY',`Attestation ${key} mismatch`);
    ensure(typeof a.nonce==='string' && a.nonce.length && typeof a.signature==='string' && /^[A-Za-z0-9+/]+={0,2}$/.test(a.signature),'REFEREE_INTEGRITY','Malformed signature or nonce');
    const issued=Date.parse(a.issued_at),expires=Date.parse(a.expires_at),time=now();
    ensure(Number.isFinite(issued) && Number.isFinite(expires) && issued<=time+clockSkewMs && issued>=time-maxAgeMs && expires>time && expires>issued,'REFEREE_INTEGRITY','Stale or future attestation');
    ensure(['QUALIFIED','NO_IMPROVEMENT','INVALID','ERROR'].includes(a.verdict),'REFEREE_INTEGRITY','Unknown referee verdict');
    ensure(verify(null,attestationBytes(a),keys.get(a.signer_id),Buffer.from(a.signature,'base64')),'REFEREE_INTEGRITY','Invalid referee signature');
    return `${a.signer_id}:${a.nonce}`;
  }
  return Object.freeze({async verifyAttestation(a,expected) {
    const replayId=check(a,expected);
    ensure(!await replayStore.has(replayId),'REFEREE_INTEGRITY','Replayed referee attestation');
    ensure(await replayStore.add(replayId,a) === true,'REFEREE_INTEGRITY','Atomic durable replay reservation failed');
    return Object.freeze(structuredClone(a));
  },async resumeAttestation(a,expected) {
    // Only a controller with an exact durable pending intent uses this method.
    // It covers interruption both before and after nonce reservation.
    const replayId=check(a,expected);
    ensure(typeof replayStore.get==='function','REFEREE_INTEGRITY','Durable replay recovery is unavailable');
    const prior=await replayStore.get(replayId);
    if(prior)ensure(canonicalJSON(prior)===canonicalJSON(a),'REFEREE_INTEGRITY','Pending result conflicts with reserved attestation');
    else {
      const added=await replayStore.add(replayId,a);
      if(!added)ensure(canonicalJSON(await replayStore.get(replayId))===canonicalJSON(a),'REFEREE_INTEGRITY','Concurrent reservation differs');
    }
    return Object.freeze(structuredClone(a));
  },async recoverAttestation(a,expected) {
    // Controller-only recovery: caller must have persisted verification_started for
    // this exact operation. This cannot verify or consume an unreserved result.
    const replayId=check(a,expected);
    ensure(typeof replayStore.get==='function','REFEREE_INTEGRITY','Durable replay recovery is unavailable');
    const prior=await replayStore.get(replayId);
    ensure(prior && canonicalJSON(prior)===canonicalJSON(a),'REFEREE_INTEGRITY','Recovery does not match the previously verified attestation');
    return Object.freeze(structuredClone(a));
  }});
}
