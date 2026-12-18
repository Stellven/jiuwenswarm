"""Host-owned qualification, human approval and future plan pins for prediction CCs."""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

from .prediction import PolicyPin, digest_of

_UNSPECIFIED = object()
_SCHEMA = """
CREATE TABLE IF NOT EXISTS prediction_admission_store (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    isolated INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS prediction_qualifications (
    method TEXT NOT NULL, revision TEXT NOT NULL, evidence TEXT NOT NULL,
    PRIMARY KEY (method, revision)
);
CREATE TABLE IF NOT EXISTS prediction_approvals (
    id TEXT PRIMARY KEY, document TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS prediction_admissions (
    scope TEXT NOT NULL, method TEXT NOT NULL, revision TEXT NOT NULL,
    recommendation TEXT, approval_id TEXT NOT NULL,
    PRIMARY KEY (scope, method, revision)
);
CREATE TABLE IF NOT EXISTS prediction_activations (
    scope TEXT NOT NULL, boundary INTEGER NOT NULL,
    method TEXT NOT NULL, revision TEXT NOT NULL,
    prior_method TEXT, prior_revision TEXT,
    approval_id TEXT NOT NULL UNIQUE,
    PRIMARY KEY (scope, boundary)
);
CREATE TABLE IF NOT EXISTS prediction_boundaries (
    scope TEXT PRIMARY KEY, latest INTEGER NOT NULL
);
"""


@dataclass(frozen=True)
class HumanApproval:
    """Approval issued through the trusted Factory operator boundary."""

    id: str
    operator_id: str
    action: str
    scope: str
    pin: PolicyPin
    evidence_sha256: str


def _text(value: str) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _sha256(value: str) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value) is not None


def _document(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _boundary(scope: str, number: int) -> None:
    if not _text(scope) or type(number) is not int or number < 0:
        raise ValueError("Prediction activation requires a scope and a nonnegative planning boundary")


def activation_subject(
    scope: str,
    boundary: int,
    pin: PolicyPin,
    previous: PolicyPin | None,
) -> str:
    _boundary(scope, boundary)
    return digest_of({
        "scope": scope, "boundary": boundary, "pin": asdict(pin),
        "previous": asdict(previous) if previous is not None else None,
    })


class PredictionAdmissions:
    """Write to a Factory-controlled SQLite database from trusted host entry points only."""

    def __init__(self, path: str | Path, *, isolated: bool = False):
        if type(isolated) is not bool:
            raise ValueError("Prediction store mode must be declared")
        self.path = path
        self.isolated = isolated
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript(_SCHEMA)
        with self._transaction() as db:
            db.execute("INSERT OR IGNORE INTO prediction_admission_store VALUES (1, ?)", (int(isolated),))
            if db.execute("SELECT isolated FROM prediction_admission_store").fetchone() != (int(isolated),):
                raise ValueError("Prediction admission store mode differs from the existing store")

    @contextmanager
    def _transaction(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    def qualify(self, pin: PolicyPin, evidence_sha256: str) -> None:
        """Retain the digest of the independent source, environment and interface qualification."""
        if not isinstance(pin, PolicyPin) or not _sha256(evidence_sha256):
            raise ValueError("Prediction qualification requires an exact policy pin and evidence digest")
        with self._transaction() as db:
            found = db.execute(
                "SELECT evidence FROM prediction_qualifications WHERE method = ? AND revision = ?",
                (pin.method, pin.revision),
            ).fetchone()
            if found is None:
                db.execute("INSERT INTO prediction_qualifications VALUES (?, ?, ?)",
                           (pin.method, pin.revision, evidence_sha256))
            elif found != (evidence_sha256,):
                raise ValueError("Prediction policy already has a different qualification")

    @staticmethod
    def _record_approval(db, approval, action, scope, pin, evidence):
        if (
            not isinstance(approval, HumanApproval)
            or not _text(approval.id) or not _text(approval.operator_id)
            or (approval.action, approval.scope, approval.pin, approval.evidence_sha256)
               != (action, scope, pin, evidence)
        ):
            raise ValueError(f"Exact human {action} approval is required")
        payload = _document(asdict(approval))
        existing = db.execute("SELECT document FROM prediction_approvals WHERE id = ?", (approval.id,)).fetchone()
        if existing is None:
            db.execute("INSERT INTO prediction_approvals VALUES (?, ?)", (approval.id, payload))
        elif existing != (payload,):
            raise ValueError("Prediction approval ID is already bound to a different action")

    def admit(
        self,
        scope: str,
        pin: PolicyPin,
        approval: HumanApproval,
        *,
        recommendation: dict | None = None,
    ) -> None:
        """Store the approved revision inactive. Development replay grants eligibility only in an isolated store."""
        _boundary(scope, 0)
        if not isinstance(pin, PolicyPin):
            raise ValueError("Prediction admission requires an exact policy pin")
        with self._transaction() as db:
            qualified = db.execute(
                "SELECT evidence FROM prediction_qualifications WHERE method = ? AND revision = ?",
                (pin.method, pin.revision),
            ).fetchone()
            if qualified is None:
                raise ValueError("Prediction policy requires independent qualification")
            if recommendation is None:
                if not self.isolated:
                    raise ValueError("Production admission requires a held-out swap recommendation")
                evidence = qualified[0]
            else:
                manifest = recommendation.get("manifest", {})
                rule = manifest.get("rule", {})
                if (
                    recommendation.get("schema") != "factory.prediction-evaluation/1"
                    or recommendation.get("action") != "swap"
                    or manifest.get("challenger") != asdict(pin)
                    or recommendation.get("manifest_sha256") != digest_of(manifest)
                    or not 0 < rule.get("min_independent_campaigns", 0)
                    <= recommendation.get("independent_campaign_count", 0)
                ):
                    raise ValueError("Prediction admission requires a valid held-out recommendation")
                evidence = digest_of(recommendation)
            self._record_approval(db, approval, "admit", scope, pin, evidence)
            entry = (None if recommendation is None else _document(recommendation), approval.id)
            existing = db.execute(
                "SELECT recommendation, approval_id FROM prediction_admissions "
                "WHERE scope = ? AND method = ? AND revision = ?",
                (scope, pin.method, pin.revision),
            ).fetchone()
            if existing is None:
                db.execute("INSERT INTO prediction_admissions VALUES (?, ?, ?, ?, ?)",
                           (scope, pin.method, pin.revision, *entry))
            elif existing != entry:
                raise ValueError("Prediction policy already has a different admission")

    def activate(
        self,
        scope: str,
        boundary: int,
        pin: PolicyPin,
        *,
        expected_previous: PolicyPin | None,
        approval: HumanApproval,
    ) -> None:
        """Schedule activation or rollback. Rollback pins a previously admitted revision."""
        subject = activation_subject(scope, boundary, pin, expected_previous)
        with self._transaction() as db:
            admitted = db.execute(
                "SELECT 1 FROM prediction_admissions WHERE scope = ? AND method = ? AND revision = ?",
                (scope, pin.method, pin.revision),
            ).fetchone()
            if admitted is None:
                raise ValueError("Only admitted prediction policies can be activated")
            self._record_approval(db, approval, "activate", scope, pin, subject)
            existing = db.execute(
                "SELECT method, revision, approval_id FROM prediction_activations "
                "WHERE scope = ? AND boundary = ?", (scope, boundary),
            ).fetchone()
            if existing == (pin.method, pin.revision, approval.id):
                return

            latest = db.execute(
                "SELECT latest FROM prediction_boundaries WHERE scope = ?", (scope,),
            ).fetchone()
            scheduled = db.execute(
                "SELECT boundary, method, revision FROM prediction_activations "
                "WHERE scope = ? ORDER BY boundary DESC LIMIT 1", (scope,),
            ).fetchone()
            prior = None if scheduled is None else PolicyPin(*scheduled[1:])
            if latest is not None and boundary <= latest[0] or scheduled is not None and boundary <= scheduled[0]:
                raise ValueError("Prediction activation requires an unopened future planning boundary")
            if prior != expected_previous:
                raise ValueError("Prediction activation prior revision changed")
            db.execute("INSERT INTO prediction_activations VALUES (?, ?, ?, ?, ?, ?, ?)", (
                scope, boundary, pin.method, pin.revision,
                prior.method if prior else None, prior.revision if prior else None, approval.id,
            ))

    def pin_for_boundary(
        self,
        scope: str,
        boundary: int,
        *,
        expected: PolicyPin | None | object = _UNSPECIFIED,
        default: PolicyPin | None = None,
    ) -> PolicyPin | None:
        """Record the planning boundary and resolve its immutable revision after interruptions."""
        _boundary(scope, boundary)
        with self._transaction() as db:
            row = db.execute(
                "SELECT method, revision FROM prediction_activations "
                "WHERE scope = ? AND boundary <= ? ORDER BY boundary DESC LIMIT 1",
                (scope, boundary),
            ).fetchone()
            pin = PolicyPin(*row) if row is not None else default
            if expected is not _UNSPECIFIED and expected != pin:
                raise ValueError("Requested prediction policy differs from the active planning pin")
            db.execute(
                "INSERT INTO prediction_boundaries VALUES (?, ?) "
                "ON CONFLICT(scope) DO UPDATE SET latest = max(latest, excluded.latest)",
                (scope, boundary),
            )
        return pin
