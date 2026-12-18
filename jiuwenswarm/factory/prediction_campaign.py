"""Durable sequential Scheduler reservations for an enrolled prediction campaign."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from .prediction import (
    AdaptiveDecision,
    Decision,
    Observation,
    _decision_from_dict,
    _number,
    _observation_from_dict,
    decision_document,
    digest_of,
    snapshot_document,
    snapshot_from_dict,
    validate_observation,
    validate_snapshot,
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS prediction_campaign (
    campaign_id TEXT PRIMARY KEY,
    scope TEXT NOT NULL,
    boundary INTEGER NOT NULL,
    timeout_s REAL NOT NULL,
    snapshot TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS prediction_reservation (
    campaign_id TEXT NOT NULL REFERENCES prediction_campaign(campaign_id),
    request_id TEXT NOT NULL,
    ordinal INTEGER NOT NULL,
    candidate_id TEXT NOT NULL,
    snapshot TEXT NOT NULL,
    decision TEXT NOT NULL,
    decision_digest TEXT NOT NULL,
    observation TEXT,
    receipt_digest TEXT,
    PRIMARY KEY (campaign_id, request_id),
    UNIQUE (campaign_id, ordinal),
    UNIQUE (campaign_id, candidate_id),
    UNIQUE (campaign_id, receipt_digest)
);
CREATE UNIQUE INDEX IF NOT EXISTS prediction_single_pending
    ON prediction_reservation(campaign_id) WHERE observation IS NULL;
"""


@dataclass(frozen=True)
class Reservation:
    """Pass request_id to the Lab as its idempotency key on retries."""

    request_id: str
    decision: Decision
    decision_digest: str
    observation: Observation | None


class PredictionCampaign:
    def __init__(self, database, snapshot, registry, *, admissions, scope, boundary_number, timeout_s, selector):
        validate_snapshot(snapshot)
        if snapshot.context is None or snapshot.decision_id is not None:
            raise ValueError("Enrollment requires a case and plan context without a decision ID")
        if (not isinstance(scope, str) or not scope.strip()
                or type(boundary_number) is not int or not 0 <= boundary_number < 2**63
                or not _number(timeout_s) or timeout_s <= 0):
            raise ValueError("A campaign needs an admission scope, planning boundary and finite worker timeout")
        if not {row.id for row in snapshot.candidates}.issubset(snapshot.stock_order):
            raise ValueError("Approved Stock needs an order for every campaign candidate")
        self._path = Path(database).resolve()
        self._registry = registry
        self._selector = selector
        self._timeout_s = timeout_s
        self._campaign_id = snapshot.campaign_id
        self._state = self._enroll(snapshot, admissions, scope, boundary_number)

    @contextmanager
    def _transaction(self, *, write=False):
        with closing(sqlite3.connect(self._path)) as connection, connection:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield connection

    def _prior(self, connection, snapshot, scope, boundary_number):
        prior = connection.execute(
            "SELECT * FROM prediction_campaign WHERE campaign_id = ?", (self._campaign_id,)
        ).fetchone()
        if prior is None:
            return False
        if ((scope, boundary_number, self._timeout_s) != (prior["scope"], prior["boundary"], prior["timeout_s"])
                or digest_of(snapshot_document(snapshot)) != digest_of(json.loads(prior["snapshot"]))):
            raise ValueError("Prediction campaign already has different frozen inputs")
        return True

    def _enroll(self, snapshot, admissions, scope, boundary_number):
        with closing(sqlite3.connect(self._path)) as connection:
            connection.executescript(_SCHEMA)
        with self._transaction() as connection:
            if self._prior(connection, snapshot, scope, boundary_number):
                return snapshot
        stock = self._registry.pin("stock")
        if snapshot.fallback not in (None, stock):
            raise ValueError("Prediction fallback must be the approved Stock revision")
        admissions.pin_for_boundary(scope, boundary_number, expected=snapshot.policy, default=stock)
        # The admission lookup commits separately so it can use this same database.
        with self._transaction(write=True) as connection:
            if not self._prior(connection, snapshot, scope, boundary_number):
                connection.execute(
                    "INSERT INTO prediction_campaign VALUES (?, ?, ?, ?, ?)",
                    (self._campaign_id, scope, boundary_number, self._timeout_s, json.dumps(snapshot_document(snapshot))),
                )
        return snapshot

    @staticmethod
    def _reservation(row):
        observation = json.loads(row["observation"]) if row["observation"] is not None else None
        return Reservation(
            row["request_id"], _decision_from_dict(json.loads(row["decision"])), row["decision_digest"],
            _observation_from_dict(observation) if observation is not None else None,
        )

    def _read_rows(self, connection):
        return connection.execute(
            "SELECT * FROM prediction_reservation WHERE campaign_id = ? ORDER BY ordinal", (self._campaign_id,)
        ).fetchall()

    def _dispatch_state(self, rows, request_id):
        for row in rows:
            if row["request_id"] == request_id:
                return self._reservation(row)
        if rows and rows[-1]["observation"] is None:
            raise ValueError("A previous prediction still awaits its Lab receipt")
        return None

    def _snapshot_for(self, rows, request_id):
        observations = self._state.observations + tuple(
            _observation_from_dict(json.loads(row["observation"])) for row in rows
        )
        return replace(self._state, observations=observations, decision_id=request_id)

    def preview(self, request_id):
        """Evaluate the next recommendation against a stable prefix without reserving a slot."""
        if not isinstance(request_id, str) or not request_id.strip():
            raise ValueError("Prediction request needs a stable idempotency key")
        with self._transaction() as connection:
            rows = self._read_rows(connection)
            existing = self._dispatch_state(rows, request_id)
            if existing:
                return existing
        snapshot = self._snapshot_for(rows, request_id)
        decision = self._selector(snapshot, self._registry, timeout_s=self._timeout_s)
        return Reservation(request_id, decision, digest_of(decision_document(decision)), None)

    @staticmethod
    def _require_strategy(decision, expected):
        if expected is not None and (not isinstance(decision, AdaptiveDecision) or digest_of(decision.strategy) != expected):
            raise ValueError("Stale or mismatched prediction strategy")

    def reserve(self, request_id, *, strategy_digest=None):
        """Reserve one choice against the latest completed observations and charge its slot."""
        if not isinstance(request_id, str) or not request_id.strip():
            raise ValueError("Prediction request needs a stable idempotency key")
        while True:
            with self._transaction() as connection:
                rows = self._read_rows(connection)
                existing = self._dispatch_state(rows, request_id)
                if existing:
                    self._require_strategy(existing.decision, strategy_digest)
                    return existing
            snapshot = self._snapshot_for(rows, request_id)
            decision = self._selector(snapshot, self._registry, timeout_s=self._timeout_s)
            self._require_strategy(decision, strategy_digest)
            decision_body = decision_document(decision)
            decision_digest = digest_of(decision_body)
            with self._transaction(write=True) as connection:
                current = self._read_rows(connection)
                existing = self._dispatch_state(current, request_id)
                if existing:
                    self._require_strategy(existing.decision, strategy_digest)
                    return existing
                if len(current) != len(rows):
                    continue
                connection.execute(
                    """INSERT INTO prediction_reservation
                    (campaign_id, request_id, ordinal, candidate_id, snapshot, decision, decision_digest)
                    VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (self._campaign_id, request_id, len(rows), decision.candidate.id,
                     json.dumps(snapshot_document(snapshot)), json.dumps(decision_body), decision_digest),
                )
                return Reservation(request_id, decision, decision_digest, None)

    def decision_snapshot(self, request_id):
        """Return the exact persisted inputs behind a Scheduler reservation."""
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT snapshot FROM prediction_reservation WHERE campaign_id = ? AND request_id = ?",
                (self._campaign_id, request_id),
            ).fetchone()
        if row is None:
            raise KeyError(request_id)
        return snapshot_from_dict(json.loads(row["snapshot"]))

    def record(self, request_id, decision_digest, observation):
        """Release a terminal Lab receipt exactly once against its reserved decision."""
        validate_observation(observation)
        with self._transaction(write=True) as connection:
            row = connection.execute(
                "SELECT * FROM prediction_reservation WHERE campaign_id = ? AND request_id = ?",
                (self._campaign_id, request_id),
            ).fetchone()
            if row is None:
                raise ValueError("No matching prediction reservation")
            existing = self._reservation(row)
            if decision_digest != existing.decision_digest or observation.candidate != existing.decision.candidate:
                raise ValueError("Lab receipt disagrees with the reserved decision or candidate")
            if existing.observation is not None:
                if observation != existing.observation:
                    raise ValueError("Prediction decision already has a different terminal receipt")
                return existing
            if any(row.receipt_digest == observation.receipt_digest for row in self._state.observations):
                raise ValueError("Lab receipt already exists in the campaign prefix")
            try:
                connection.execute(
                    """UPDATE prediction_reservation SET observation = ?, receipt_digest = ?
                    WHERE campaign_id = ? AND request_id = ?""",
                    (json.dumps(asdict(observation)), observation.receipt_digest, self._campaign_id, request_id),
                )
            except sqlite3.IntegrityError as exc:
                raise ValueError("Lab receipt already belongs to a different prediction decision") from exc
            return replace(existing, observation=observation)
