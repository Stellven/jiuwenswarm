import {spawn} from 'node:child_process';
import {mkdirSync, readFileSync} from 'node:fs';
import path from 'node:path';
import {DatabaseSync} from 'node:sqlite';
import {fileURLToPath} from 'node:url';
import {digest} from '../rsi/records/index.js';
import {decideReport, reportDecisionSignature} from './report-decision.mjs';
import {engineImprovementStatus, matrixReportBinding, retainEngineImprovement, retainMatrixReport} from './engine-improvement.mjs';

const reader = fileURLToPath(new URL('./report_receipts.py', import.meta.url));
const recheckMs = 60_000;
const pageLimit = 8;
const states = new Set(['waiting_report','needs_evidence','observed','assessed','resumed','rejected']);

function readPage(request) {
  return new Promise((resolve, reject) => {
    const child = spawn(process.env.RSI_REPORT_PYTHON || 'python3', ['-B', reader], {
      stdio:['pipe','pipe','ignore'], windowsHide:true, timeout:45_000, killSignal:'SIGKILL',
    });
    const chunks = [];
    let bytes = 0;
    child.stdout.on('data', chunk => {
      bytes += chunk.length;
      if (bytes > 4 * 1024 * 1024) child.kill('SIGKILL');
      else chunks.push(chunk);
    });
    child.stdin.on('error', () => {}); // Exit status below also covers an early close.
    child.once('error', reject);
    child.once('close', code => {
      if (code !== 0 || bytes > 4 * 1024 * 1024) return reject(Error('Factory report reader did not complete.'));
      try { resolve(JSON.parse(Buffer.concat(chunks).toString('utf8'))); }
      catch { reject(Error('Factory report reader returned an invalid page.')); }
    });
    child.stdin.end(JSON.stringify(request));
  });
}

function loadSources(directory, start, now) {
  const load = name => JSON.parse(readFileSync(path.join(directory,'view',name),'utf8'));
  const manifest = load('report-sources.json');
  const topology = load('status.json');
  const age = now - Date.parse(manifest.discovered);
  if (topology.topology_epoch !== start || manifest.epoch !== start || manifest.discovered !== topology.at ||
      !(age >= -5000 && age <= 75_000) || !Array.isArray(manifest.sources)) {
    throw Error('Waiting for fresh report sources from this warmup.');
  }
  return manifest.sources.map(source => {
    const matches = row => row.root === source.root && row.origin_root === source.origin_root;
    const authorized = source.standalone_observer
      ? topology.observers.some(o => matches(o) && o.service === source.standalone_observer &&
          o.read_only && o.running && !o.error && o.standalone_run && o.runs.some(run => run.id === o.standalone_run))
      : topology.studios.some(s => s.active && matches(s));
    if (!path.isAbsolute(source.root) || !path.isAbsolute(source.journal) ||
        path.dirname(source.journal) !== source.observerWorkspace ||
        !authorized || !topology.observers.some(o => o.read_only && matches(o))) {
      throw Error('Report source differs from the discovered store and read-only observer.');
    }
    return source;
  });
}

// The checkpoint and operator-facing projections are local to RSI. A writer lock on this
// separate DB serializes reconcilers without blocking cockpit controls in the controller DB.
export class ReportHandoff {
  constructor(directory) {
    this.directory = directory;
    const home = path.join(directory,'orchestrator');
    mkdirSync(home,{recursive:true,mode:0o700});
    this.db = new DatabaseSync(path.join(home,'report-handoff.sqlite'));
    this.db.exec(`
      PRAGMA journal_mode=WAL;
      PRAGMA synchronous=FULL;
      CREATE TABLE IF NOT EXISTS streams(stream TEXT PRIMARY KEY, cursor INTEGER NOT NULL, anchor TEXT, generation TEXT);
      CREATE TABLE IF NOT EXISTS rechecks(stream TEXT, seq INTEGER, due INTEGER NOT NULL, gap_id TEXT, PRIMARY KEY(stream,seq));
      CREATE INDEX IF NOT EXISTS rechecks_due ON rechecks(stream,due,seq);
      CREATE TABLE IF NOT EXISTS items(id TEXT PRIMARY KEY, request_key TEXT NOT NULL, state TEXT NOT NULL,
        signature TEXT, details TEXT NOT NULL, changed INTEGER NOT NULL);
      CREATE INDEX IF NOT EXISTS items_request ON items(request_key);
      CREATE INDEX IF NOT EXISTS items_recent ON items(changed DESC);
      CREATE INDEX IF NOT EXISTS items_investigation_case ON items(json_extract(details,'$.case_id'))
        WHERE json_extract(details,'$.case_id') IS NOT NULL;
    `);
    this.error = null;
    this.nextPoll = new Map();
    this.snapshot = this.readStatus();
  }

  close() { this.db.close(); }

  status() { return this.snapshot; }

  diagnosisReports(after,limit) {
    return this.db.prepare("SELECT id,details FROM items WHERE id GLOB 'report/*' AND id>? AND state IN ('observed','assessed','needs_evidence') ORDER BY id LIMIT ?").all(after,limit);
  }

  readStatus() {
    const counts = Object.fromEntries(this.db.prepare('SELECT state,count(*) AS n FROM items GROUP BY state')
      .all().map(({state,n})=>[state,n]));
    const items = this.db.prepare('SELECT details,changed FROM items ORDER BY changed DESC,id LIMIT 40').all()
      .map(row=>{
        const item=JSON.parse(row.details);
        const updated_at=row.changed;
        return {...item,updated_at,updated_at_iso:new Date(updated_at).toISOString()};
      });
    return {items,counts,total:Object.values(counts).reduce((a,b)=>a+b,0),error:this.error};
  }

  save(id, request, details, signature, now) {
    const encoded = JSON.stringify(details);
    this.db.prepare(`INSERT INTO items(id,request_key,state,signature,details,changed) VALUES(?,?,?,?,?,?)
      ON CONFLICT(id) DO UPDATE SET state=excluded.state,signature=excluded.signature,details=excluded.details,
        changed=excluded.changed WHERE details!=excluded.details OR signature IS NOT excluded.signature`)
      .run(id,request,details.status,signature,encoded,now);
  }

  async poll(controller, config, start, {read=readPage, decide=decideReport, signature=reportDecisionSignature,consume}={}) {
    const errors = [];
    try {
      const sources = loadSources(this.directory,start,controller.now());
      if (!sources.length) throw Error('Waiting for a verified Studio report source.');
      for (const source of sources) {
        if ((this.nextPoll.get(source.journal)??0)>controller.now()) continue;
        try {
          this.db.exec('BEGIN IMMEDIATE');
          try {
            const more = await this.sourcePage(controller,config,source,read,decide,signature,consume);
            this.db.exec('COMMIT');
            this.nextPoll.set(source.journal,controller.now()+(more ? 0 : 30_000));
          } catch (error) {
            this.db.exec('ROLLBACK');
            throw error;
          }
        } catch (error) { errors.push(error.message); }
      }
    } catch (error) { errors.push(error.code==='ENOENT' ? 'Waiting for discovery of report sources.' : error.message); }
    this.error = errors.length ? errors.join(' ').slice(0,500) : null;
    this.reconcileImprovements(controller, null);
  }

  reconcileImprovements(controller, authority) {
    let locked=false;
    try {
      this.db.exec('BEGIN IMMEDIATE');
      locked=true;
      const active=this.db.prepare(`SELECT id,request_key,signature,details FROM items
        WHERE json_extract(details,'$.case_id') IS NOT NULL
        AND coalesce(json_extract(details,'$.improvement_status'),'') NOT IN ('declined','closed','stopped')`).all();
      for (const row of active) {
        const item=JSON.parse(row.details);
        const next=engineImprovementStatus(controller,item.case_id,authority,item.managed_wave?item.report_sha256:null);
        if (!authority && next.improvement_status===item.improvement_status &&
            !next.improvement_proposal) continue;
        if (!authority && next.improvement_status==='queued' && item.improvement_status) continue;
        this.save(row.id,row.request_key,{...item,...next},row.signature,controller.now());
      }
      this.db.exec('COMMIT');
    } catch (error) {
      if (locked) this.db.exec('ROLLBACK');
      this.error=[this.error,error.message].filter(Boolean).join(' ').slice(0,500);
    }
    this.snapshot=this.readStatus();
  }

  async sourcePage(controller, config, source, read, decide, signature, consume) {
    const now = controller.now();
    const sourceId = digest([controller.factoryId,source.root,source.origin_root]);
    const stream = digest([sourceId,source.journal]);
    const previous = this.db.prepare('SELECT * FROM streams WHERE stream=?').get(stream);
    const pending = this.db.prepare('SELECT seq FROM rechecks WHERE stream=? AND due<=? ORDER BY due,seq LIMIT ?')
      .all(stream,now,pageLimit).map(row=>row.seq);
    const page = await read({source,after:previous?.cursor??0,anchor:previous?.anchor??null,
      generation:previous?.generation??null,pending});
    if (!Number.isSafeInteger(page.cursor) || page.cursor<0 || (!page.rewound && page.cursor<(previous?.cursor??0)) ||
        !Array.isArray(page.receipts) || !Array.isArray(page.requests)) throw Error('Invalid report checkpoint page.');
    if (page.rewound) {
      this.db.prepare('DELETE FROM items WHERE id IN (SELECT gap_id FROM rechecks WHERE stream=?)').run(stream);
      this.db.prepare('DELETE FROM rechecks WHERE stream=?').run(stream);
    }

    for (const request of page.requests) {
      if (!['waiting_report','needs_evidence','rejected'].includes(request.status)) continue;
      const key = digest([sourceId,request.run_id,request.request_id]);
      // A mailbox request snapshot can be older than the receipt already recorded.
      if (this.db.prepare('SELECT 1 FROM items WHERE request_key=? AND id!=?').get(key,'request/'+key)) continue;
      this.save('request/'+key,key,{...request,source_id:sourceId},null,now);
    }
    const mapRef = controller.store.events({type:'map_published'}).at(-1)?.payload.ref??null;
    for (const receipt of page.receipts) {
      if (!Number.isSafeInteger(receipt.seq) || receipt.seq<=0) throw Error('Invalid report sequence.');
      const gap = 'gap/'+stream+'/'+receipt.seq;
      let gapId = null;
      if (receipt.status==='verified') {
        await this.handleVerified({controller,config,directory:this.directory,source,report:receipt,mapRef},sourceId,decide,signature,now,consume);
        this.db.prepare('DELETE FROM items WHERE id=?').run(gap);
      } else {
        gapId = gap;
        const status = receipt.status === 'unverified' ? 'rejected' : 'needs_evidence';
        const request = receipt.matched_request ? digest([sourceId,receipt.run_id,receipt.request_id]) : gap;
        if (receipt.matched_request) this.db.prepare('DELETE FROM items WHERE id=?').run('request/'+request);
        this.save(gap,request,{source_id:sourceId,run_id:receipt.run_id??null,request_id:receipt.request_id??null,
          status,reason:receipt.reason??'Receipt could not be verified against the Factory.'},null,now);
      }
      // Even a previously observed report may acquire an operator-approved mapping later.
      this.db.prepare(`INSERT INTO rechecks(stream,seq,due,gap_id) VALUES(?,?,?,?)
        ON CONFLICT(stream,seq) DO UPDATE SET due=excluded.due,gap_id=excluded.gap_id`).run(stream,receipt.seq,now+recheckMs,gapId);
    }
    this.db.prepare(`INSERT INTO streams(stream,cursor,anchor,generation) VALUES(?,?,?,?)
      ON CONFLICT(stream) DO UPDATE SET cursor=excluded.cursor,anchor=excluded.anchor,generation=excluded.generation`)
      .run(stream,page.cursor,page.anchor??null,page.generation??null);
    return page.more;
  }

  async handleVerified(args, sourceId, decide, signature, now, consume) {
    const {controller,report} = args;
    const {packet,ref} = report;
    const request = digest([sourceId,packet.run_id,packet.request_id]);
    const id = 'report/'+digest([request,ref]);
    this.db.prepare('DELETE FROM items WHERE id=?').run('request/'+request);
    const lineage = {source_id:sourceId,run_id:packet.run_id,request_id:packet.request_id,task_id:packet.task_id,
      package_id:packet.package_id,release_digest:packet.release_digest,report_sha256:packet.artifact.sha256,
      receipt_id:ref.id,receipt_sha256:ref.sha256};
    const store = controller.store;
    const once = (type,key,payload) => store.transaction(()=>{
      if (!store.db.prepare('SELECT 1 FROM events WHERE id=?').get(key)) store.appendEvent(type,payload,{id:key});
    });
    once('factory_report_received','received/'+id,{factory_id:controller.factoryId,...lineage,receipt_ref:ref});
    let pin = null, decision;
    try {
      controller.refresh();
      pin = digest(await signature(args));
      const prior = this.db.prepare('SELECT signature FROM items WHERE id=?').get(id);
      if (prior?.signature===pin) return;
      // A crash may have committed a decision to the controller journal just before
      // the separate inbox checkpoint committed. Restore that decision on replay.
      const key = 'decision/'+digest([id,pin]);
      const committed = store.db.prepare('SELECT payload FROM events WHERE id=?').get(key);
      decision = committed ? JSON.parse(committed.payload).decision : await decide(args);
      if (!states.has(decision?.status)) throw Error('Report decision returned an unknown status.');
      decision = JSON.parse(JSON.stringify(decision));
      if (decision.status==='waiting_report') pin = null; // Run completion can arrive without a new receipt.
    } catch (error) {
      pin = null; // retry after correction or transient read failure
      decision = {status:'needs_evidence',reason:String(error.message).slice(0,320)};
    }
    const decisionKey = 'decision/'+digest(pin===null ? [id,null,decision] : [id,pin]);
    const matrix=decision.status==='observed' && decision.engine_evidence &&
      matrixReportBinding(controller,lineage,args.source.root);
    const managed=Boolean(matrix) || consume?.request_id===lineage.request_id;
    const caseId=store.transaction(()=>{
      once('factory_report_decision',decisionKey,{factory_id:controller.factoryId,...lineage,receipt_ref:ref,decision});
      if (matrix) return retainMatrixReport(controller,lineage,decision.engine_evidence,matrix);
      if (managed && decision.status==='observed' && decision.engine_evidence)
        return consume.accept(lineage,decision.engine_evidence);
      return decision.engine_evidence && retainEngineImprovement(controller,lineage,decision.engine_evidence);
    });
    const {engine_evidence:engine,...disposition}=decision;
    const details={...lineage,...disposition,...(managed && {managed_wave:true}),...(caseId && {case_id:caseId,engine_id:engine.engine_id,
      candidate_id:engine.candidate_id})};
    this.save(id,request,details,pin,now);
  }
}
