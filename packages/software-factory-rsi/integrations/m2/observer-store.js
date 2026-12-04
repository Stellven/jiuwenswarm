import { DatabaseSync } from 'node:sqlite';
import { copyFile, mkdtemp, rm, stat } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { basename, join } from 'node:path';
import { canonicalJSON, digest } from '../../rsi/records/index.js';

const retryDelayMs = 60_000;

async function stamp(file) {
  try {
    const item = await stat(file, { bigint: true });
    return [item.dev, item.ino, item.size, item.mtimeNs, item.ctimeNs].join('/');
  } catch (error) {
    if (error.code !== 'ENOENT') throw error;
    return null;
  }
}

/** Read a stable journal and its committed WAL without creating source-side SQLite files. */
export async function withObserverSnapshot(file, read) {
  const scratch = await mkdtemp(join(tmpdir(), 'rsi-observer-read-'));
  const sourceWal = file + '-wal';
  const snapshot = join(scratch, basename(file));
  try {
    for (let attempt = 0; attempt < 5; attempt++) {
      const [databaseStamp, walStamp] = await Promise.all([stamp(file), stamp(sourceWal)]);
      if (!databaseStamp) throw new Error('PR04 observer journal is unavailable');
      try {
        await copyFile(file, snapshot);
        if (walStamp) await copyFile(sourceWal, snapshot + '-wal');
        else await rm(snapshot + '-wal', { force: true });
      } catch (error) {
        if (error.code === 'ENOENT') continue;
        throw error;
      }
      const [nextDatabase, nextWal] = await Promise.all([stamp(file), stamp(sourceWal)]);
      if (nextDatabase !== databaseStamp || nextWal !== walStamp) continue;
      const store = new ObserverStore(snapshot);
      try {
        return await read(store);
      } finally {
        store.close();
      }
    }
    throw new Error('PR04 observer journal changed while copying; retry the assessment');
  } finally {
    await rm(scratch, { recursive: true, force: true });
  }
}

export class ObserverStore {
  constructor(file, source) {
    this.db = new DatabaseSync(file, { readOnly: !source });
    try {
      this.db.exec('PRAGMA busy_timeout=5000');
      if (source) this.initialize(source);
    } catch (error) {
      this.db.close();
      throw error;
    }
  }

  initialize(source) {
    this.db.exec(`
      PRAGMA journal_mode=WAL;
      PRAGMA synchronous=FULL;
      CREATE TABLE IF NOT EXISTS observer_state (
        slot INTEGER PRIMARY KEY CHECK (slot=1), source TEXT NOT NULL, last_poll_at TEXT, last_error TEXT
      );
      CREATE TABLE IF NOT EXISTS feeds (
        home TEXT PRIMARY KEY, file_key TEXT NOT NULL, stamp TEXT NOT NULL,
        task_cursor INTEGER NOT NULL, report_cursor INTEGER NOT NULL, more INTEGER NOT NULL, revision INTEGER NOT NULL
      );
      CREATE TABLE IF NOT EXISTS retries (
        home TEXT NOT NULL, task_id TEXT NOT NULL, observation_id TEXT NOT NULL, retry_at INTEGER NOT NULL,
        PRIMARY KEY (home, task_id, observation_id)
      );
      CREATE INDEX IF NOT EXISTS retries_due ON retries(home, retry_at);
      CREATE TABLE IF NOT EXISTS runs (
        seq INTEGER PRIMARY KEY, run_id TEXT NOT NULL UNIQUE, task_id TEXT NOT NULL,
        source_home TEXT NOT NULL, discovered_at TEXT NOT NULL
      );
      CREATE TABLE IF NOT EXISTS reports (
        seq INTEGER PRIMARY KEY, id TEXT NOT NULL UNIQUE, run_id TEXT NOT NULL, request_id TEXT NOT NULL,
        sha256 TEXT NOT NULL, record_sha256 TEXT NOT NULL, packet TEXT NOT NULL, processed_at TEXT NOT NULL
      );
      CREATE TRIGGER IF NOT EXISTS observed_report_update BEFORE UPDATE ON reports BEGIN
        SELECT RAISE(ABORT,'immutable observed report');
      END;
      CREATE TRIGGER IF NOT EXISTS observed_report_delete BEFORE DELETE ON reports BEGIN
        SELECT RAISE(ABORT,'immutable observed report');
      END;
    `);
    this.db.prepare('INSERT INTO observer_state(slot, source) VALUES (1, ?) ON CONFLICT(slot) DO NOTHING')
      .run(canonicalJSON(source));
    const pinned = this.db.prepare('SELECT source FROM observer_state WHERE slot=1').get().source;
    if (pinned !== canonicalJSON(source)) throw new Error('Observer workspace is bound to a different Factory source');
  }

  feed(home) {
    return this.db.prepare('SELECT * FROM feeds WHERE home=?').get(home);
  }

  reportIdentities(runId) {
    return this.db.prepare('SELECT record_sha256 FROM reports WHERE run_id=? ORDER BY seq').all(runId)
      .map(row => row.record_sha256);
  }

  measuredRuns(taskId, contract) {
    return this.db.prepare(`SELECT DISTINCT r.run_id FROM runs r JOIN reports p ON p.run_id=r.run_id
      WHERE r.task_id=? AND json_extract(p.packet,'$.contract_sha256')=?
      AND json_extract(p.packet,'$.report_status')='valid' ORDER BY r.run_id`).all(taskId, contract)
      .map(row => row.run_id);
  }

  retries(home, now, once) {
    const cutoff = once ? Number.MAX_SAFE_INTEGER : now;
    return this.db.prepare(`SELECT task_id, observation_id FROM retries WHERE home=? AND retry_at<=?
      ORDER BY retry_at, task_id, observation_id LIMIT 4`).all(home, cutoff)
      .map(({ task_id, observation_id }) => [task_id, observation_id]);
  }

  noteError(error, now) {
    this.db.prepare('UPDATE observer_state SET last_error=? WHERE slot=1')
      .run(canonicalJSON({ ...error, at: new Date(now).toISOString() }));
  }

  finishPoll(now) {
    this.db.prepare('UPDATE observer_state SET last_poll_at=? WHERE slot=1').run(new Date(now).toISOString());
  }

  commitPage(home, fingerprint, previous, page, now) {
    this.db.exec('BEGIN IMMEDIATE');
    try {
      const revision = this.feed(home)?.revision ?? 0;
      if (revision === (previous?.revision ?? 0)) {
        const discovered = this.db.prepare(`INSERT INTO runs(run_id, task_id, source_home, discovered_at)
          VALUES (?, ?, ?, ?) ON CONFLICT(run_id) DO NOTHING`);
        for (const run of page.runs) {
          discovered.run(run.run_id, run.task_id, run.source_home, new Date(now).toISOString());
        }
        for (const row of page.rows) {
          if (row.packet) {
            this.putReport(row.packet, now);
            this.db.prepare('DELETE FROM retries WHERE home=? AND task_id=? AND observation_id=?')
              .run(home, row.task_id, row.observation_id);
          } else {
            this.db.prepare(`INSERT INTO retries (home, task_id, observation_id, retry_at) VALUES (?, ?, ?, ?)
              ON CONFLICT(home, task_id, observation_id) DO UPDATE SET retry_at=excluded.retry_at`)
              .run(home, row.task_id, row.observation_id, now + retryDelayMs);
            this.noteError({ home, run_id: row.run_id, observation_id: row.observation_id, message: row.error }, now);
          }
        }
        this.db.prepare(`INSERT INTO feeds (home, file_key, stamp, task_cursor, report_cursor, more, revision)
          VALUES (?, ?, ?, ?, ?, ?, ?)
          ON CONFLICT(home) DO UPDATE SET file_key=excluded.file_key, stamp=excluded.stamp,
            task_cursor=excluded.task_cursor, report_cursor=excluded.report_cursor,
            more=excluded.more, revision=excluded.revision`)
          .run(home, fingerprint.fileKey, fingerprint.stamp, page.task_cursor, page.report_cursor,
            Number(page.more), revision + 1);
      }
      this.db.exec('COMMIT');
    } catch (error) {
      this.db.exec('ROLLBACK');
      throw error;
    }
  }

  putReport(packet, now) {
    const { run_id, request_id, artifact: { sha256 } } = packet;
    const id = 'm2-report/' + digest({ run_id, request_id, sha256 });
    const data = canonicalJSON(packet);
    this.db.prepare(`INSERT INTO reports(id, run_id, request_id, sha256, record_sha256, packet, processed_at)
      VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO NOTHING`)
      .run(id, run_id, request_id, sha256, digest(data), data, new Date(now).toISOString());
  }

  status() {
    const row = this.db.prepare(`SELECT state.source, state.last_poll_at, state.last_error, report.*,
        (SELECT count(*) FROM reports) AS processed_reports, (SELECT count(*) FROM retries) AS pending_reports,
        (SELECT count(*) FROM runs) AS discovered_runs,
        (SELECT run_id FROM runs ORDER BY seq DESC LIMIT 1) AS last_discovered_run
      FROM observer_state AS state LEFT JOIN reports AS report ON report.seq=(SELECT max(seq) FROM reports)
      WHERE state.slot=1`).get();
    let lastReport = null;
    if (row.id) {
      const packet = JSON.parse(row.packet);
      lastReport = {
        run_id: row.run_id, request_id: row.request_id, observation_id: packet.observation_id, sha256: row.sha256,
        record_ref: { id: row.id, sha256: row.record_sha256 }, report_status: packet.report_status,
        outcome: packet.outcome, processed_at: row.processed_at,
      };
    }
    return {
      source: JSON.parse(row.source), last_poll_at: row.last_poll_at,
      discovered_runs: row.discovered_runs, last_discovered_run: row.last_discovered_run,
      last_processed_run: lastReport?.run_id ?? null, last_processed_report: lastReport,
      last_error: JSON.parse(row.last_error), processed_reports: row.processed_reports, pending_reports: row.pending_reports,
    };
  }

  source() {
    return JSON.parse(this.db.prepare('SELECT source FROM observer_state WHERE slot=1').get().source);
  }

  run(id) {
    return this.db.prepare('SELECT run_id, task_id, source_home FROM runs WHERE run_id=?').get(id);
  }

  report(runId, requestId, sha256) {
    const id = 'm2-report/' + digest({ run_id: runId, request_id: requestId, sha256 });
    const receipt = this.db.prepare('SELECT * FROM reports WHERE id=?').get(id);
    if (!receipt) return null;
    if (receipt.run_id !== runId || receipt.request_id !== requestId || receipt.sha256 !== sha256 ||
        digest(receipt.packet) !== receipt.record_sha256) throw new Error('Observer receipt identity mismatch');
    return {
      packet: JSON.parse(receipt.packet),
      ref: { id, sha256: receipt.record_sha256 },
    };
  }

  close() {
    this.db.close();
  }
}
