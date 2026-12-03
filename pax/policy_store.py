"""Governed policy-pack store: draft -> clinical approval -> active (SQLite, stdlib).

Lifecycle
    submit   author uploads a pack           -> DRAFT
    approve  a *different* user approves      -> ACTIVE   (earlier ACTIVE versions -> SUPERSEDED)
    reject   reviewer sends it back           -> REJECTED
    retire   take an ACTIVE version out       -> RETIRED

Guardrails
    * Packs are validated (grammar, citations) on submit.
    * Four-eyes: the approver must not be the submitter.
    * Regression gate: test cases embedded in the pack (`"tests": [...]`) are run
      on approval; any failure blocks it. `require_tests=True` makes them mandatory.
    * Every transition is written to an append-only event history.

Test case format (inside the pack JSON):

    "tests": [{"name": "complete case approves",
               "service_code": "70553", "as_of": "2026-12-03",
               "bundle": { FHIR Bundle for one patient },
               "expect": {"determination": "MET", "action": "APPROVE_ELIGIBLE"}}]
"""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .policy import PolicyError, PolicyPack, PolicyRegistry

DRAFT, ACTIVE, REJECTED, RETIRED, SUPERSEDED = "DRAFT", "ACTIVE", "REJECTED", "RETIRED", "SUPERSEDED"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS pax_policy_versions (
    policy_id    TEXT NOT NULL,
    version      TEXT NOT NULL,
    status       TEXT NOT NULL,
    payer_id     TEXT NOT NULL,
    title        TEXT NOT NULL,
    digest       TEXT NOT NULL,
    pack_json    TEXT NOT NULL,
    submitted_by TEXT NOT NULL,
    submitted_at TEXT NOT NULL,
    reviewed_by  TEXT,
    reviewed_at  TEXT,
    review_note  TEXT,
    PRIMARY KEY (policy_id, version)
);
CREATE TABLE IF NOT EXISTS pax_policy_events (
    seq        INTEGER PRIMARY KEY AUTOINCREMENT,
    at         TEXT NOT NULL,
    policy_id  TEXT NOT NULL,
    version    TEXT NOT NULL,
    event      TEXT NOT NULL,
    actor      TEXT NOT NULL,
    note       TEXT,
    detail     TEXT
);
CREATE TRIGGER IF NOT EXISTS pax_policy_events_no_update BEFORE UPDATE ON pax_policy_events
BEGIN SELECT RAISE(ABORT, 'policy history is append-only'); END;
CREATE TRIGGER IF NOT EXISTS pax_policy_events_no_delete BEFORE DELETE ON pax_policy_events
BEGIN SELECT RAISE(ABORT, 'policy history is append-only'); END;
"""


class WorkflowError(ValueError):
    """Raised for an invalid transition (wrong state, same approver, failed tests)."""

    def __init__(self, message: str, detail: Any = None):
        super().__init__(message)
        self.detail = detail


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def run_pack_tests(pack: PolicyPack) -> list[dict[str, Any]]:
    """Run the pack's embedded regression cases. Returns one result per case."""
    from .engine import Engine
    from .models import PARequest, Perspective
    from .sources import InMemorySource

    results = []
    for i, t in enumerate(pack.raw.get("tests") or [], 1):
        name = t.get("name") or f"case {i}"
        try:
            src = InMemorySource()
            src.add_bundle(t["bundle"])
            patient = t.get("patient_id") or next(
                (r.get("id") for r in src._res if r.get("resourceType") == "Patient"), None)
            if not patient:
                raise ValueError("bundle has no Patient and no patient_id given")
            persp = Perspective(t.get("perspective", "payer"))
            d = Engine(PolicyRegistry([pack]), [src]).check(
                PARequest(patient, t.get("service_code") or pack.service_codes[0], pack.payer_id, persp,
                          service_date=t.get("as_of")))
            got = {"determination": d.determination.value, "action": d.next_action.code.value,
                   "requirement": d.requirement.value}
            exp = t.get("expect") or {}
            diffs = {k: {"expected": v, "got": got.get(k)} for k, v in exp.items() if got.get(k) != v}
            results.append({"name": name, "passed": not diffs and bool(exp), "got": got,
                            "failures": diffs or ({} if exp else {"expect": "no expectations given"})})
        except Exception as e:  # a broken test case is a failed test case
            results.append({"name": name, "passed": False, "error": f"{type(e).__name__}: {e}"})
    return results


class PolicyStore:
    def __init__(self, path: str | Path, require_tests: bool = False):
        self.path = str(path)
        self.require_tests = require_tests
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        if self.path != ":memory:":
            self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(_SCHEMA)

    # ------------------------------------------------------------ helpers
    def _event(self, pid: str, ver: str, event: str, actor: str, note: str | None, detail: Any = None) -> None:
        self._db.execute("INSERT INTO pax_policy_events (at, policy_id, version, event, actor, note, detail)"
                         " VALUES (?,?,?,?,?,?,?)",
                         (_now(), pid, ver, event, actor, note, json.dumps(detail) if detail is not None else None))

    def _row(self, pid: str, ver: str) -> sqlite3.Row:
        row = self._db.execute("SELECT * FROM pax_policy_versions WHERE policy_id=? AND version=?",
                               (pid, ver)).fetchone()
        if not row:
            raise KeyError(f"{pid} v{ver} not found")
        return row

    @staticmethod
    def _summary(row: sqlite3.Row, include_pack: bool = False) -> dict[str, Any]:
        d = {k: row[k] for k in row.keys() if k != "pack_json"}
        if include_pack:
            d["pack"] = json.loads(row["pack_json"])
        return d

    def _tx(self):
        store = self

        class _T:
            def __enter__(self):
                store._lock.acquire()
                store._db.execute("BEGIN IMMEDIATE")

            def __exit__(self, et, ev, tb):
                try:
                    store._db.execute("ROLLBACK" if et else "COMMIT")
                finally:
                    store._lock.release()
        return _T()

    # ------------------------------------------------------------ workflow
    def submit(self, pack_dict: dict[str, Any], actor: str, note: str | None = None) -> dict[str, Any]:
        try:
            pack = PolicyPack.from_dict(pack_dict)
        except PolicyError as e:
            raise WorkflowError(f"invalid policy pack: {e}") from e
        with self._tx():
            if self._db.execute("SELECT 1 FROM pax_policy_versions WHERE policy_id=? AND version=?",
                                (pack.policy_id, pack.version)).fetchone():
                raise WorkflowError(f"{pack.policy_id} v{pack.version} already exists; bump the version")
            self._db.execute(
                "INSERT INTO pax_policy_versions (policy_id, version, status, payer_id, title, digest, pack_json,"
                " submitted_by, submitted_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (pack.policy_id, pack.version, DRAFT, pack.payer_id.upper(), pack.title, pack.digest,
                 json.dumps(pack_dict, sort_keys=True), actor, _now()))
            self._event(pack.policy_id, pack.version, "SUBMITTED", actor, note)
            return self._summary(self._row(pack.policy_id, pack.version))

    def approve(self, policy_id: str, version: str, actor: str, note: str | None = None) -> dict[str, Any]:
        with self._tx():
            row = self._row(policy_id, version)
            if row["status"] != DRAFT:
                raise WorkflowError(f"{policy_id} v{version} is {row['status']}; only DRAFT can be approved")
            if row["submitted_by"] == actor:
                raise WorkflowError("four-eyes rule: the approver must be different from the submitter")
            pack = PolicyPack.from_dict(json.loads(row["pack_json"]))
            tests = run_pack_tests(pack)
            if self.require_tests and not tests:
                raise WorkflowError("this store requires regression test cases in every pack ('tests')")
            failed = [t for t in tests if not t["passed"]]
            if failed:
                self._event(policy_id, version, "APPROVAL_BLOCKED", actor, note, tests)
                # keep the blocked attempt in history even though the transition is refused
                self._db.execute("COMMIT")
                self._db.execute("BEGIN IMMEDIATE")
                raise WorkflowError(f"{len(failed)} of {len(tests)} regression test(s) failed", tests)
            self._db.execute("UPDATE pax_policy_versions SET status=? WHERE policy_id=? AND status=?",
                             (SUPERSEDED, policy_id, ACTIVE))
            self._db.execute("UPDATE pax_policy_versions SET status=?, reviewed_by=?, reviewed_at=?, review_note=?"
                             " WHERE policy_id=? AND version=?", (ACTIVE, actor, _now(), note, policy_id, version))
            self._event(policy_id, version, "APPROVED", actor, note, {"tests": tests})
            out = self._summary(self._row(policy_id, version))
            out["tests"] = tests
            return out

    def reject(self, policy_id: str, version: str, actor: str, note: str | None = None) -> dict[str, Any]:
        return self._transition(policy_id, version, actor, note, {DRAFT}, REJECTED, "REJECTED")

    def retire(self, policy_id: str, version: str, actor: str, note: str | None = None) -> dict[str, Any]:
        return self._transition(policy_id, version, actor, note, {ACTIVE}, RETIRED, "RETIRED")

    def _transition(self, pid, ver, actor, note, allowed, new, event) -> dict[str, Any]:
        with self._tx():
            row = self._row(pid, ver)
            if row["status"] not in allowed:
                raise WorkflowError(f"{pid} v{ver} is {row['status']}; cannot move to {new}")
            self._db.execute("UPDATE pax_policy_versions SET status=?, reviewed_by=?, reviewed_at=?, review_note=?"
                             " WHERE policy_id=? AND version=?", (new, actor, _now(), note, pid, ver))
            self._event(pid, ver, event, actor, note)
            return self._summary(self._row(pid, ver))

    # ------------------------------------------------------------ reads
    def get(self, policy_id: str, version: str) -> dict[str, Any]:
        with self._lock:
            return self._summary(self._row(policy_id, version), include_pack=True)

    def list(self, status: str | None = None, policy_id: str | None = None) -> list[dict[str, Any]]:
        q, args = "SELECT * FROM pax_policy_versions WHERE 1=1", []
        if status:
            q += " AND status=?"
            args.append(status.upper())
        if policy_id:
            q += " AND policy_id=?"
            args.append(policy_id)
        with self._lock:
            return [self._summary(r) for r in self._db.execute(q + " ORDER BY policy_id, submitted_at", args)]

    def history(self, policy_id: str, version: str | None = None) -> list[dict[str, Any]]:
        q, args = "SELECT * FROM pax_policy_events WHERE policy_id=?", [policy_id]
        if version:
            q += " AND version=?"
            args.append(version)
        with self._lock:
            rows = [dict(r) for r in self._db.execute(q + " ORDER BY seq", args)]
        for r in rows:
            r["detail"] = json.loads(r["detail"]) if r["detail"] else None
        return rows

    def active_packs(self) -> list[PolicyPack]:
        with self._lock:
            rows = self._db.execute("SELECT pack_json FROM pax_policy_versions WHERE status=?", (ACTIVE,)).fetchall()
        return [PolicyPack.from_dict(json.loads(r["pack_json"])) for r in rows]

    def close(self) -> None:
        self._db.close()


def build_registry(files: str | Path | None, store: PolicyStore | None) -> PolicyRegistry:
    """Baseline packs from files (reviewed in source control) plus ACTIVE packs from the store.
    For the same payer and service code, the highest version wins."""
    reg = PolicyRegistry.from_path(files) if files and Path(files).exists() else PolicyRegistry()
    if store is not None:
        for pack in store.active_packs():
            reg.add(pack)
    return reg
