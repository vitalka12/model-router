"""Persistent owner-controlled learning proposals.

A separate SQLite database stores only profiles and integer metrics; raw
learning records are never persisted. Activation is owner-only and reversible.
"""

from __future__ import annotations

from contextlib import closing
from pathlib import Path
import json
import sqlite3
import time

from src.learning import LearningError, validate_profile

STORE_DB = "model-router-learning.sqlite3"
MAX_HISTORY = 100


class LearningStoreError(ValueError):
    pass


class LearningStore:
    def __init__(self, directory, clock=None):
        self.path = Path(directory) / STORE_DB
        self._clock = clock if callable(clock) else lambda: int(time.time())

    def initialize(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """CREATE TABLE IF NOT EXISTS proposals (
                    proposal_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    baseline TEXT NOT NULL CHECK(json_valid(baseline)),
                    candidate TEXT NOT NULL CHECK(json_valid(candidate)),
                    improvement_ppm INTEGER NOT NULL,
                    created_at INTEGER NOT NULL CHECK(created_at >= 0),
                    active INTEGER NOT NULL DEFAULT 0 CHECK(active IN (0,1))
                ) STRICT"""
            )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS active_profile (
                    id INTEGER PRIMARY KEY CHECK(id=1),
                    proposal_id INTEGER NOT NULL REFERENCES proposals(proposal_id),
                    profile TEXT NOT NULL CHECK(json_valid(profile)),
                    activated_at INTEGER NOT NULL CHECK(activated_at >= 0)
                ) STRICT"""
            )

    def _connect(self):
        if not self.path.is_file():
            raise LearningStoreError("learning store not initialized")
        return sqlite3.connect(self.path)

    def record(self, proposal):
        if not isinstance(proposal, dict):
            raise LearningStoreError("invalid proposal")
        baseline = proposal.get("baseline")
        candidate = proposal.get("candidate")
        if not isinstance(baseline, dict) or not isinstance(candidate, dict):
            raise LearningStoreError("invalid proposal")
        try:
            baseline_profile = validate_profile(baseline.get("profile"))
            candidate_profile = validate_profile(candidate.get("profile"))
        except LearningError as error:
            raise LearningStoreError("invalid profile") from error
        improvement = proposal.get("improvement_ppm")
        if type(improvement) is not int or not -(2**63) < improvement < 2**63:
            raise LearningStoreError("invalid improvement")
        if proposal.get("recommended") is not (improvement > 0):
            raise LearningStoreError("inconsistent recommendation")
        if proposal.get("applied") is not False or proposal.get("active") is not False:
            raise LearningStoreError("proposal must be inactive")
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                """INSERT INTO proposals(baseline, candidate, improvement_ppm, created_at)
                   VALUES (?,?,?,?)""",
                (json.dumps(baseline_profile, sort_keys=True),
                 json.dumps(candidate_profile, sort_keys=True),
                 improvement, self._clock()),
            )
            return int(cursor.lastrowid)

    def activate(self, proposal_id, *, owner=False):
        if owner is not True:
            raise PermissionError("Owner activation required")
        if type(proposal_id) is not int or proposal_id < 1:
            raise LearningStoreError("invalid proposal id")
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT candidate, improvement_ppm FROM proposals WHERE proposal_id=?",
                (proposal_id,),
            ).fetchone()
            if row is None:
                raise LearningStoreError("proposal not found")
            profile = json.loads(row[0])
            if row[1] <= 0:
                raise LearningStoreError("proposal without improvement")
            profile = validate_profile(profile)
            connection.execute("UPDATE proposals SET active=0 WHERE active=1")
            connection.execute("UPDATE proposals SET active=1 WHERE proposal_id=?", (proposal_id,))
            connection.execute(
                """INSERT INTO active_profile(id, proposal_id, profile, activated_at)
                   VALUES (1,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET
                   proposal_id=excluded.proposal_id,
                   profile=excluded.profile,
                   activated_at=excluded.activated_at""",
                (proposal_id, json.dumps(profile, sort_keys=True), self._clock()),
            )
        return {"active": True, "proposal_id": proposal_id, "profile": profile}

    def active_profile(self):
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT proposal_id, profile, activated_at FROM active_profile WHERE id=1"
            ).fetchone()
        if row is None:
            return None
        profile = validate_profile(json.loads(row[1]))
        return {"proposal_id": row[0], "profile": profile, "activated_at": row[2]}

    def history(self, *, limit=20):
        if type(limit) is not int or not 1 <= limit <= MAX_HISTORY:
            raise LearningStoreError("invalid history limit")
        with closing(self._connect()) as connection:
            rows = connection.execute(
                """SELECT proposal_id, baseline, candidate, improvement_ppm, created_at, active
                   FROM proposals ORDER BY proposal_id DESC LIMIT ?""", (limit,),
            ).fetchall()
        return [{
            "proposal_id": row[0], "baseline": json.loads(row[1]),
            "candidate": json.loads(row[2]), "improvement_ppm": row[3],
            "created_at": row[4], "active": bool(row[5]),
        } for row in rows]
