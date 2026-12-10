import { DatabaseSync } from 'node:sqlite';
import { mkdirSync, readFileSync, writeFileSync, renameSync, existsSync, unlinkSync, openSync, fsyncSync, closeSync } from 'node:fs';
import { join } from 'node:path';
import { randomUUID } from 'node:crypto';
import { canonicalJSON, digest, validateRecord, validateReference, deepFreeze } from '../records/index.js';
import { ensure, RSIError } from '../core/errors.js';
// Shared by the controller and read-only journal projections.
export function resolveRecord(db,artifacts,ref) {
  validateReference(ref); const row=db.prepare('SELECT sha256 FROM records WHERE id=?').get(ref.id);
  ensure(row && row.sha256 === ref.sha256,'FORGED_REFERENCE','Reference not bound in immutable store',{ref});
  let bytes; try { bytes=readFileSync(join(artifacts,ref.sha256+'.json'),'utf8'); } catch { throw new RSIError('MISSING_ARTIFACT','Artifact unavailable',{ref}); }
  ensure(digest(bytes)===ref.sha256,'FORGED_REFERENCE','Artifact bytes do not match hash');
  const record=validateRecord(JSON.parse(bytes)); ensure(record.id===ref.id,'FORGED_REFERENCE','Artifact id mismatch'); return deepFreeze(record);
}
export class Store {
  constructor(directory,{readOnly=false}={}) {
    this.directory = directory; this.artifacts = join(directory,'artifacts');
    if (!readOnly) mkdirSync(this.artifacts,{recursive:true});
    this.db = new DatabaseSync(join(directory,'journal.sqlite'),{timeout:5000,readOnly});
    if (!readOnly) this.db.exec(`PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL;
      CREATE TABLE IF NOT EXISTS records(id TEXT PRIMARY KEY, sha256 TEXT NOT NULL);
      CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY AUTOINCREMENT,id TEXT UNIQUE NOT NULL,type TEXT NOT NULL,payload TEXT NOT NULL,previous_hash TEXT,event_hash TEXT NOT NULL);
      CREATE TRIGGER IF NOT EXISTS immutable_events_update BEFORE UPDATE ON events BEGIN SELECT RAISE(ABORT,'append-only'); END;
      CREATE TRIGGER IF NOT EXISTS immutable_events_delete BEFORE DELETE ON events BEGIN SELECT RAISE(ABORT,'append-only'); END;
      CREATE TRIGGER IF NOT EXISTS immutable_records_update BEFORE UPDATE ON records BEGIN SELECT RAISE(ABORT,'immutable'); END;
      CREATE TRIGGER IF NOT EXISTS immutable_records_delete BEFORE DELETE ON records BEGIN SELECT RAISE(ABORT,'immutable'); END;`);
    this.verifyJournal();
  }
  transaction(fn) {
    const nested = this.db.isTransaction;
    this.db.exec(nested ? 'SAVEPOINT rsi_nested' : 'BEGIN IMMEDIATE');
    try {
      const result = fn();
      ensure(!result?.then,'INVALID_TRANSACTION','Transactions must be synchronous');
      this.db.exec(nested ? 'RELEASE rsi_nested' : 'COMMIT');
      return result;
    } catch (error) {
      this.db.exec(nested ? 'ROLLBACK TO rsi_nested; RELEASE rsi_nested' : 'ROLLBACK');
      throw error;
    }
  }
  put(record) {
    validateRecord(record); const bytes=canonicalJSON(record), sha256=digest(bytes), ref={id:record.id,sha256};
    for(const dependency of [...record.refs,...(record.supersedes?[record.supersedes]:[])]) this.resolve(dependency);
    const old=this.db.prepare('SELECT sha256 FROM records WHERE id=?').get(record.id);
    ensure(!old || old.sha256 === sha256,'IMMUTABLE_RECORD','Record id already bound to different bytes');
    const path=join(this.artifacts,sha256+'.json');
    if (!existsSync(path)) {
      const temp=path+'.'+randomUUID()+'.tmp'; writeFileSync(temp,bytes,{flag:'wx',flush:true});
      try {
        renameSync(temp,path);
        // Directory fsync is supported on Unix; Windows provides atomic rename
        // but does not expose fsync of directories through this runtime.
        if(process.platform!=='win32') { const fd=openSync(this.artifacts,'r'); try { fsyncSync(fd); } finally { closeSync(fd); } }
      } finally { if(existsSync(temp)) unlinkSync(temp); }
    } else ensure(digest(readFileSync(path))===sha256,'FORGED_REFERENCE','Existing artifact is corrupt');
    this.db.prepare('INSERT OR IGNORE INTO records(id,sha256) VALUES(?,?)').run(ref.id,sha256); return deepFreeze(ref);
  }
  resolve(ref) {
    return resolveRecord(this.db,this.artifacts,ref);
  }
  appendEvent(type,payload,{id=randomUUID()}={}) {
    // Bind standalone appends to the current chain head under the same writer lock.
    if (!this.db.isTransaction) return this.transaction(()=>this.appendEvent(type,payload,{id}));
    ensure(typeof type==='string'&&type.length&&typeof id==='string'&&id.length,'INVALID_EVENT','Event type and identity required');
    const json=canonicalJSON(payload), old=this.db.prepare('SELECT * FROM events WHERE id=?').get(id);
    ensure(!old,'REPEATED_EVENT','Event id already exists',{id});
    const previous=this.db.prepare('SELECT event_hash FROM events ORDER BY seq DESC LIMIT 1').get()?.event_hash ?? null;
    const hash=digest(canonicalJSON({id,type,payload,previous}));
    this.db.prepare('INSERT INTO events(id,type,payload,previous_hash,event_hash) VALUES(?,?,?,?,?)').run(id,type,json,previous,hash);
    return id;
  }
  events({ type } = {}) {
    const rows = type === undefined
      ? this.db.prepare('SELECT * FROM events ORDER BY seq').all()
      : this.db.prepare('SELECT * FROM events WHERE type=? ORDER BY seq').all(type);
    return rows.map(row => deepFreeze({ ...row, payload: JSON.parse(row.payload) }));
  }
  verifyJournal() { let previous=null; for(const e of this.events()) { ensure(e.previous_hash===previous && digest(canonicalJSON({id:e.id,type:e.type,payload:e.payload,previous}))===e.event_hash,'JOURNAL_CORRUPT','Event journal hash chain invalid'); previous=e.event_hash; } }
  ledger() { return this.events().filter(e=>e.type==='ledger').map(e=>e.payload); }
  /** Atomic persistent replay reservation. Private signing keys are never stored. */
  replayStore() {
    const store=this;
    const key=id=>`attestation:${id}`;
    return Object.freeze({
      has(id) { return Boolean(store.db.prepare('SELECT id FROM events WHERE id=?').get(key(id))); },
      get(id) {
        const row=store.db.prepare('SELECT payload FROM events WHERE id=? AND type=?').get(key(id),'attestation_verified');
        return row?deepFreeze(JSON.parse(row.payload).attestation):null;
      },
      add(id,attestation) {
        return store.transaction(()=>{
          if(store.db.prepare('SELECT id FROM events WHERE id=?').get(key(id))) return false;
          store.appendEvent('attestation_verified',{replay_id:id,attestation},{id:key(id)});
          return true;
        });
      }
    });
  }
  close() { this.db.close(); }
}
