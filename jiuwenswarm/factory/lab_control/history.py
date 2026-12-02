"""Replaceable control-plane history, with a small durable local default.

The factory owns the index and the verified-ingest acknowledgement. A Spark's
claim that it uploaded a file is deliberately insufficient for evidence eviction.
"""
from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from pathlib import Path
import re
import sqlite3
from typing import Any, Protocol, runtime_checkable


def canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False)


def digest(value: Any) -> str:
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def _sha(value: Any, name: str) -> None:
    if not isinstance(value, str) or not re.fullmatch('[0-9a-f]{64}', value):
        raise ValueError(f'{name}: expected SHA-256')


def validate_lineage(lineage: dict) -> None:
    """No missing compatibility fields can accidentally compare equal."""
    if not isinstance(lineage, dict):
        raise ValueError('lineage: expected object')
    for key in ('team_id', 'target_id', 'plan_version', 'test_graph_rev', 'knowledge_rev'):
        if not isinstance(lineage.get(key), str) or not lineage[key].strip():
            raise ValueError(f'lineage/{key}: required nonempty string')
    for key in ('release_digest', 'contract_sha256'):
        _sha(lineage.get(key), f'lineage/{key}')
    for key in ('engine', 'model', 'runtime', 'workload', 'tool_versions'):
        if not isinstance(lineage.get(key), dict) or not lineage[key]:
            raise ValueError(f'lineage/{key}: required nonempty object')
    model, runtime = lineage['model'], lineage['runtime']
    for key in ('checkpoint_revision', 'effective_compute_dtype'):
        if not isinstance(model.get(key), str) or not model[key]:
            raise ValueError(f'lineage/model/{key}: required')
    for key in ('chat_template_sha256', 'pack_members_sha256'):
        _sha(model.get(key), f'lineage/model/{key}')
    if runtime.get('cache_state') not in ('cold', 'warm_mmap', 'warm_pinned'):
        raise ValueError('lineage/runtime/cache_state: unknown cache class')
    if not isinstance(runtime.get('target_profile'), str) or not runtime['target_profile']:
        raise ValueError('lineage/runtime/target_profile: required')
    if runtime.get('target_id', lineage['target_id']) != lineage['target_id']:
        raise ValueError('lineage/runtime/target_id: disagrees with physical target')
    canonical(lineage)


def version_id(lineage: dict) -> str:
    identity = {key: value for key, value in lineage.items() if key != 'version_id'}
    validate_lineage(identity)
    result = 'ver-' + digest(identity)
    if lineage.get('version_id', result) != result:
        raise ValueError('version_id does not match canonical lineage')
    return result


def compatibility_problems(candidate: dict, baseline: dict, *, paired: bool = False) -> list[str]:
    validate_lineage(candidate)
    validate_lineage(baseline)
    found = []
    for field in ('team_id', 'model', 'contract_sha256', 'workload', 'tool_versions'):
        if candidate[field] != baseline[field]:
            found.append(f'baseline/{field}: incompatible')
    for field in ('target_profile', 'cache_state', 'driver_cuda_os'):
        if candidate['runtime'].get(field) != baseline['runtime'].get(field):
            found.append(f'baseline/runtime/{field}: incompatible')
    if paired and candidate['target_id'] != baseline['target_id']:
        found.append('baseline/target_id: paired A/B requires the same physical target')
    return found


@runtime_checkable
class HistoryStore(Protocol):
    """Control logic depends on this interface, never SQLite or Factory Store internals."""
    def put_version(self, lineage: dict) -> str: ...
    def get_version(self, version_id: str) -> dict: ...
    def put_feedback(self, version_id: str, proposal_id: str, feedback: dict,
                     measurements: list[dict] | None = None, *, request_id: str | None = None) -> None: ...
    def get_feedback(self, version_id: str, proposal_id: str | None = None) -> dict | None: ...
    def get_measurements(self, version_id: str) -> list[dict]: ...
    def pin_baseline(self, name: str, version_id: str) -> None: ...
    def get_baseline(self, name: str) -> dict: ...
    def is_pinned_baseline(self, version_id: str) -> bool: ...
    def record_image(self, version_id: str, image_digest: str) -> None: ...
    def get_image(self, version_id: str) -> str | None: ...
    def is_pinned_image(self, target_id: str, image_digest: str) -> bool: ...
    def record_artifact(self, version_id: str, reference: dict) -> None: ...
    def acknowledge_artifact(self, version_id: str, sha256: str, content: Path | bytes) -> dict: ...
    def artifacts(self, version_id: str) -> list[dict]: ...
    def can_evict_evidence(self, version_id: str, sha256: str) -> bool: ...
    def all_artifacts_synced(self, version_id: str) -> bool: ...
    def idempotency_get(self, namespace: str, key: str, payload: dict) -> dict | None: ...
    def idempotency_put(self, namespace: str, key: str, payload: dict, response: dict) -> dict: ...


class SQLiteHistoryStore:
    """SQLite WAL is a local adapter, not a deployment/storage commitment.

Each operation owns a connection and transaction, so callers may share this
adapter across threads. Immutable records reject conflicting retries.
"""
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.executescript('''
                CREATE TABLE IF NOT EXISTS versions (id TEXT PRIMARY KEY, document TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS feedback (
                    version TEXT NOT NULL REFERENCES versions(id), proposal TEXT NOT NULL,
                    request TEXT NOT NULL, document TEXT NOT NULL, measurements TEXT NOT NULL,
                    PRIMARY KEY(version, request));
                CREATE TABLE IF NOT EXISTS baselines (
                    name TEXT PRIMARY KEY, version TEXT NOT NULL REFERENCES versions(id));
                CREATE TABLE IF NOT EXISTS images (
                    version TEXT PRIMARY KEY NOT NULL REFERENCES versions(id), target TEXT NOT NULL,
                    digest TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS images_target_digest ON images(target, digest);
                -- Older files used a composite primary key. Preserve their rows while also
                -- preventing a second binding from an older writer on the migrated file.
                CREATE TRIGGER IF NOT EXISTS images_one_binding BEFORE INSERT ON images
                    WHEN EXISTS (SELECT 1 FROM images WHERE version=NEW.version
                                 AND (digest<>NEW.digest OR target<>NEW.target))
                    BEGIN SELECT RAISE(ABORT, 'conflicting image binding'); END;
                CREATE TRIGGER IF NOT EXISTS images_immutable BEFORE UPDATE ON images
                    WHEN OLD.version<>NEW.version OR OLD.target<>NEW.target OR OLD.digest<>NEW.digest
                    BEGIN SELECT RAISE(ABORT, 'immutable image binding'); END;
                CREATE TABLE IF NOT EXISTS artifacts (
                    version TEXT NOT NULL REFERENCES versions(id), sha256 TEXT NOT NULL,
                    document TEXT NOT NULL, ingest_ack INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY(version, sha256));
                CREATE TABLE IF NOT EXISTS idempotency (
                    namespace TEXT NOT NULL, key TEXT NOT NULL, fingerprint TEXT NOT NULL,
                    response TEXT NOT NULL, PRIMARY KEY(namespace, key));
            ''')

    @contextmanager
    def _connect(self):
        db = sqlite3.connect(self.path, timeout=30)
        try:
            db.execute('PRAGMA foreign_keys=ON')
            db.execute('PRAGMA synchronous=FULL')
            with db:
                yield db
        finally:
            db.close()

    def put_version(self, lineage: dict) -> str:
        identity = version_id(lineage)
        document = canonical(dict(lineage, version_id=identity))
        with self._connect() as db:
            db.execute('INSERT OR IGNORE INTO versions VALUES (?,?)', (identity, document))
            if db.execute('SELECT document FROM versions WHERE id=?', (identity,)).fetchone()[0] != document:
                raise ValueError('conflicting version identity')
        return identity

    def get_version(self, version_id: str) -> dict:
        with self._connect() as db:
            row = db.execute('SELECT document FROM versions WHERE id=?', (version_id,)).fetchone()
        if row is None:
            raise KeyError(f'unknown version: {version_id}')
        return json.loads(row[0])

    def put_feedback(self, version_id: str, proposal_id: str, feedback: dict,
                     measurements: list[dict] | None = None, *, request_id: str | None = None) -> None:
        document, measured = canonical(feedback), canonical(measurements or [])
        request_id = request_id or proposal_id + ':' + feedback.get('purpose', 'unspecified')
        with self._connect() as db:
            db.execute('INSERT OR IGNORE INTO feedback VALUES (?,?,?,?,?)',
                       (version_id, proposal_id, request_id, document, measured))
            old = db.execute('SELECT document, measurements FROM feedback WHERE version=? AND request=?',
                             (version_id, request_id)).fetchone()
            if old != (document, measured):
                raise ValueError('feedback for this request is immutable')

    def get_feedback(self, version_id: str, proposal_id: str | None = None) -> dict | None:
        with self._connect() as db:
            if proposal_id is None:
                row = db.execute('SELECT document FROM feedback WHERE version=? ORDER BY rowid DESC LIMIT 1',
                                 (version_id,)).fetchone()
            else:
                row = db.execute('SELECT document FROM feedback WHERE version=? AND proposal=? ORDER BY rowid DESC LIMIT 1',
                                 (version_id, proposal_id)).fetchone()
        return json.loads(row[0]) if row else None

    def get_measurements(self, version_id: str) -> list[dict]:
        with self._connect() as db:
            # Unfinished runs retain their feedback with an empty canonical sample list.
            rows = db.execute("SELECT document, measurements FROM feedback WHERE version=? "
                              "AND measurements != '[]' ORDER BY rowid DESC",
                              (version_id,)).fetchall()
        for document, measurements in rows:
            feedback = json.loads(document)
            if (feedback.get('report_validity') == 'valid'
                    and feedback.get('failure_class') == 'none'
                    and feedback.get('purpose') != 'diagnostic_profiling'
                    and feedback.get('acceptance_verdict') in {'pass', 'screening_pass', 'inconclusive'}):
                return json.loads(measurements)
        return []

    def pin_baseline(self, name: str, version_id: str) -> None:
        if not isinstance(name, str) or not name:
            raise ValueError('baseline name is required')
        self.get_version(version_id)
        with self._connect() as db:
            db.execute('INSERT INTO baselines VALUES (?,?) ON CONFLICT(name) DO UPDATE SET version=excluded.version',
                       (name, version_id))

    def get_baseline(self, name: str) -> dict:
        with self._connect() as db:
            row = db.execute('SELECT version FROM baselines WHERE name=?', (name,)).fetchone()
        return self.get_version(row[0] if row else name)

    def is_pinned_baseline(self, version_id: str) -> bool:
        with self._connect() as db:
            return bool(db.execute('SELECT 1 FROM baselines WHERE version=? LIMIT 1', (version_id,)).fetchone())

    def record_image(self, version_id: str, image_digest: str) -> None:
        """Bind the first verified image. An identical retry has no effect."""
        if not isinstance(image_digest, str) or not image_digest.startswith('sha256:'):
            raise ValueError('image requires a sha256: digest')
        _sha(image_digest[7:], 'image/digest')
        target_id = self.get_version(version_id)['target_id']
        with self._connect() as db:
            db.execute('INSERT INTO images(version,target,digest) SELECT ?,?,? '
                       'WHERE NOT EXISTS (SELECT 1 FROM images WHERE version=?)',
                       (version_id, target_id, image_digest, version_id))
            if self._bound_image(db, version_id) != image_digest:
                raise ValueError('image identity: differs from the image already recorded for this immutable version')

    @staticmethod
    def _bound_image(db, version_id):
        rows = db.execute('SELECT digest FROM images WHERE version=? LIMIT 2', (version_id,)).fetchall()
        if len(rows) > 1:
            raise ValueError(f'Conflicting stored image bindings for {version_id}; reconcile this version before use')
        return rows[0][0] if rows else None

    def get_image(self, version_id: str) -> str | None:
        with self._connect() as db:
            return self._bound_image(db, version_id)

    def is_pinned_image(self, target_id: str, image_digest: str) -> bool:
        if not isinstance(image_digest, str) or not image_digest.startswith('sha256:'):
            raise ValueError('image requires a sha256: digest')
        _sha(image_digest[7:], 'image/digest')
        with self._connect() as db:
            # Retain all images of a conflicting historical version until reconciliation.
            known = db.execute('''SELECT 1 FROM images i WHERE i.target=? AND i.digest=? AND
                                  (EXISTS (SELECT 1 FROM baselines b WHERE b.version=i.version) OR
                                   EXISTS (SELECT 1 FROM images j WHERE j.version=i.version AND j.digest<>i.digest))
                                  LIMIT 1''', (target_id, image_digest)).fetchone()
            if known:
                return True
            rows = db.execute('SELECT v.document FROM baselines b JOIN versions v ON b.version=v.id').fetchall()
        for row in rows:
            baseline = json.loads(row[0])
            expected = baseline['engine'].get('image_manifest_digest')
            if (baseline['target_id'] == target_id and isinstance(expected, str)
                    and expected.removeprefix('sha256:') == image_digest[7:]):
                return True
        return False

    def record_artifact(self, version_id: str, reference: dict) -> None:
        _sha(reference.get('sha256'), 'artifact/sha256')
        if (not isinstance(reference.get('name'), str) or not reference['name']
                or type(reference.get('size')) is not int or reference['size'] < 0):
            raise ValueError('artifact requires name and nonnegative byte size')
        clean = {key: value for key, value in reference.items() if key != 'ingest_ack'}
        with self._connect() as db:
            row = db.execute('SELECT document FROM artifacts WHERE version=? AND sha256=?',
                             (version_id, reference['sha256'])).fetchone()
            if row and json.loads(row[0])['size'] != reference['size']:
                raise ValueError('artifact digest has a conflicting size')
            db.execute('INSERT OR IGNORE INTO artifacts(version,sha256,document) VALUES (?,?,?)',
                       (version_id, reference['sha256'], canonical(clean)))

    def acknowledge_artifact(self, version_id: str, sha256: str, content: Path | bytes) -> dict:
        _sha(sha256, 'artifact/sha256')
        with self._connect() as db:
            row = db.execute('SELECT document FROM artifacts WHERE version=? AND sha256=?',
                             (version_id, sha256)).fetchone()
            if row is None:
                raise KeyError('artifact must be registered before ingest ACK')
            expected = json.loads(row[0])
            hasher, size = hashlib.sha256(), 0
            if isinstance(content, bytes):
                hasher.update(content)
                size = len(content)
            else:
                with Path(content).open('rb') as stream:
                    for block in iter(lambda: stream.read(1 << 20), b''):
                        hasher.update(block)
                        size += len(block)
            if hasher.hexdigest() != sha256 or size != expected['size']:
                raise ValueError('Factory ingest does not match SHA-256 and size; eviction is forbidden')
            db.execute('UPDATE artifacts SET ingest_ack=1 WHERE version=? AND sha256=?', (version_id, sha256))
        return dict(expected, ingest_ack=True)

    def artifacts(self, version_id: str) -> list[dict]:
        with self._connect() as db:
            rows = db.execute('SELECT document,ingest_ack FROM artifacts WHERE version=? ORDER BY sha256',
                              (version_id,)).fetchall()
        return [dict(json.loads(document), ingest_ack=bool(ack)) for document, ack in rows]

    def can_evict_evidence(self, version_id: str, sha256: str) -> bool:
        return any(row['sha256'] == sha256 and row['ingest_ack'] for row in self.artifacts(version_id))

    def all_artifacts_synced(self, version_id: str) -> bool:
        rows = self.artifacts(version_id)
        return bool(rows) and all(row['ingest_ack'] for row in rows)

    def idempotency_get(self, namespace: str, key: str, payload: dict) -> dict | None:
        with self._connect() as db:
            row = db.execute('SELECT fingerprint,response FROM idempotency WHERE namespace=? AND key=?',
                             (namespace, key)).fetchone()
        if row is None:
            return None
        if row[0] != digest(payload):
            raise ValueError('IDEMPOTENCY_CONFLICT: same key has different content')
        return json.loads(row[1])

    def idempotency_put(self, namespace: str, key: str, payload: dict, response: dict) -> dict:
        if not namespace or not key:
            raise ValueError('idempotency namespace and key are required')
        with self._connect() as db:
            db.execute('INSERT OR IGNORE INTO idempotency VALUES (?,?,?,?)',
                       (namespace, key, digest(payload), canonical(response)))
        return self.idempotency_get(namespace, key, payload)


def record_ingest(history: HistoryStore, manager, task_id: str, version_id: str,
                  files: list[dict]) -> list[dict]:
    """Only the actual Factory artifact bytes can grant a sync ACK."""
    for reference in files:
        history.record_artifact(version_id, reference)
        content = manager.store.artifact_bytes(task_id, reference['artifact_id'])
        history.acknowledge_artifact(version_id, reference['sha256'], content)
    return history.artifacts(version_id)
