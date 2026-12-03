"""Tamper-evident decision audit log (SQLite, standard library).

Every decision is appended as one row whose hash covers the decision body and
the previous row's hash. Database triggers reject UPDATE and DELETE, and
`verify()` recomputes the chain, so any edit, insertion or deletion made
outside PAx is detectable.

    log = SqliteAuditLog("pax.db")
    engine = Engine(..., audit_sink=log)

The body is the full decision (it includes the patient identifier), so the
database file is PHI: keep it on encrypted storage inside the host's boundary.
For production at scale, the same interface can be backed by PostgreSQL or a
WORM object store.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from pathlib import Path
from typing import Any

GENESIS = "0" * 64

_SCHEMA = """
CREATE TABLE IF NOT EXISTS pax_decisions (
    seq            INTEGER PRIMARY KEY AUTOINCREMENT,
    decision_id    TEXT NOT NULL UNIQUE,
    evaluated_at   TEXT NOT NULL,
    payer_id       TEXT,
    service_code   TEXT,
    perspective    TEXT,
    policy_id      TEXT,
    policy_version TEXT,
    action         TEXT,
    fingerprint    TEXT,
    body           TEXT NOT NULL,
    prev_hash      TEXT NOT NULL,
    row_hash       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS pax_decisions_payer ON pax_decisions(payer_id, evaluated_at);
CREATE TRIGGER IF NOT EXISTS pax_decisions_no_update BEFORE UPDATE ON pax_decisions
BEGIN SELECT RAISE(ABORT, 'audit log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS pax_decisions_no_delete BEFORE DELETE ON pax_decisions
BEGIN SELECT RAISE(ABORT, 'audit log is append-only'); END;
"""


def _canonical(body: dict[str, Any]) -> str:
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _hash(prev: str, body_json: str) -> str:
    return hashlib.sha256((prev + body_json).encode()).hexdigest()


class AuditError(RuntimeError):
    pass


class SqliteAuditLog:
    def __init__(self, path: str | Path):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        if self.path != ":memory:":
            self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(_SCHEMA)

    # Engine calls the sink with decision.to_dict()
    def __call__(self, decision: dict[str, Any]) -> None:
        self.append(decision)

    def append(self, decision: dict[str, Any]) -> str:
        body_json = _canonical(decision)
        req = decision.get("request") or {}
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                row = self._db.execute("SELECT row_hash FROM pax_decisions ORDER BY seq DESC LIMIT 1").fetchone()
                prev = row["row_hash"] if row else GENESIS
                h = _hash(prev, body_json)
                self._db.execute(
                    "INSERT INTO pax_decisions (decision_id, evaluated_at, payer_id, service_code, perspective,"
                    " policy_id, policy_version, action, fingerprint, body, prev_hash, row_hash)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (decision["decision_id"], decision.get("evaluated_at", ""), req.get("payer_id"),
                     req.get("service_code"), req.get("perspective"), decision.get("policy_id"),
                     decision.get("policy_version"), (decision.get("next_action") or {}).get("code"),
                     decision.get("fingerprint"), body_json, prev, h))
                self._db.execute("COMMIT")
            except Exception:
                self._db.execute("ROLLBACK")
                raise
        return h

    def get(self, decision_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._db.execute("SELECT body FROM pax_decisions WHERE decision_id = ?", (decision_id,)).fetchone()
        return json.loads(row["body"]) if row else None

    def list(self, limit: int = 50, payer_id: str | None = None, since: str | None = None,
             action: str | None = None) -> list[dict[str, Any]]:
        """Index rows only (no body / patient data) for browsing."""
        q, args = ("SELECT seq, decision_id, evaluated_at, payer_id, service_code, perspective, policy_id,"
                   " policy_version, action, fingerprint FROM pax_decisions WHERE 1=1"), []
        if payer_id:
            q += " AND payer_id = ?"
            args.append(payer_id.upper())
        if since:
            q += " AND evaluated_at >= ?"
            args.append(since)
        if action:
            q += " AND action = ?"
            args.append(action)
        q += " ORDER BY seq DESC LIMIT ?"
        args.append(max(1, min(int(limit), 1000)))
        with self._lock:
            return [dict(r) for r in self._db.execute(q, args).fetchall()]

    def count(self) -> int:
        with self._lock:
            return self._db.execute("SELECT COUNT(*) FROM pax_decisions").fetchone()[0]

    def verify(self) -> dict[str, Any]:
        """Recompute the hash chain. Returns {ok, rows, first_bad_seq, reason}."""
        prev, n = GENESIS, 0
        with self._lock:
            rows = self._db.execute("SELECT seq, body, prev_hash, row_hash FROM pax_decisions ORDER BY seq").fetchall()
        for r in rows:
            n += 1
            if r["prev_hash"] != prev:
                return {"ok": False, "rows": n, "first_bad_seq": r["seq"], "reason": "chain broken (row missing or reordered)"}
            if _hash(prev, r["body"]) != r["row_hash"]:
                return {"ok": False, "rows": n, "first_bad_seq": r["seq"], "reason": "row content altered"}
            prev = r["row_hash"]
        return {"ok": True, "rows": n, "first_bad_seq": None, "reason": None, "head": prev}

    def close(self) -> None:
        self._db.close()
