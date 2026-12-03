"""PA case store: the payer-side record of each submission until a final decision.

PAx stays stateless for *decisions*; this store tracks the *case* around them,
which CMS-0057-F needs:

* due dates      expedited 72 hours, standard 7 calendar days from receipt
* final outcome  recorded by a human reviewer from the UM platform. Denials need
                 a specific reason and an authorised clinical reviewer (PAx itself
                 never denies)
* reporting      approval / denial rates and decision times, standard vs expedited
* outbox         every change queues an event for the UM platform webhook

SQLite (standard library). The request and response bodies are PHI: keep the file
on encrypted storage. Swap for PostgreSQL behind the same interface to scale out.
"""
from __future__ import annotations

import json
import secrets
import sqlite3
import statistics
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

# Case statuses
PENDED_INFO = "PENDED_INFO"          # waiting for documentation from the provider
IN_REVIEW = "IN_REVIEW"              # waiting for a reviewer in the UM platform
PENDED_ELIGIBILITY = "PENDED_ELIGIBILITY"
APPROVED, PARTIAL, DENIED, CANCELLED, NOT_REQUIRED = "APPROVED", "PARTIAL", "DENIED", "CANCELLED", "NOT_REQUIRED"
OPEN = {PENDED_INFO, IN_REVIEW, PENDED_ELIGIBILITY}
FINAL = {APPROVED, PARTIAL, DENIED, CANCELLED, NOT_REQUIRED}

EXPEDITED, STANDARD = "expedited", "standard"
DEADLINES = {EXPEDITED: timedelta(hours=72), STANDARD: timedelta(days=7)}

# Who may make an adverse determination (configurable per payer / state rules)
ADVERSE_REVIEWER_TYPES = {"physician", "medical_director"}
REVIEWER_TYPES = {"physician", "medical_director", "nurse", "pharmacist", "clinician", "coordinator"}
OUTCOMES = {"approved": APPROVED, "partial": PARTIAL, "denied": DENIED, "cancelled": CANCELLED,
            "pended": IN_REVIEW}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS pax_cases (
    case_id       TEXT PRIMARY KEY,
    external_id   TEXT,
    source        TEXT NOT NULL,
    patient_id    TEXT NOT NULL,
    payer_id      TEXT NOT NULL,
    service_codes TEXT NOT NULL,
    priority      TEXT NOT NULL,
    status        TEXT NOT NULL,
    pax_action    TEXT,
    missing       TEXT,
    decision_ids  TEXT NOT NULL,
    received_at   TEXT NOT NULL,
    due_at        TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    decided_at    TEXT,
    decided_by    TEXT,
    determination TEXT,
    auth_number   TEXT,
    request_body  TEXT,
    response_body TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS pax_cases_external ON pax_cases(payer_id, external_id);
CREATE INDEX IF NOT EXISTS pax_cases_status ON pax_cases(status, due_at);
CREATE TABLE IF NOT EXISTS pax_case_events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, case_id TEXT NOT NULL,
    event TEXT NOT NULL, actor TEXT NOT NULL, detail TEXT
);
CREATE TRIGGER IF NOT EXISTS pax_case_events_no_update BEFORE UPDATE ON pax_case_events
BEGIN SELECT RAISE(ABORT, 'case history is append-only'); END;
CREATE TRIGGER IF NOT EXISTS pax_case_events_no_delete BEFORE DELETE ON pax_case_events
BEGIN SELECT RAISE(ABORT, 'case history is append-only'); END;
CREATE TABLE IF NOT EXISTS pax_outbox (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL, event TEXT NOT NULL,
    payload TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, delivered_at TEXT, last_error TEXT
);
"""

_JSON_COLS = ("service_codes", "missing", "decision_ids", "determination", "request_body", "response_body")


class CaseError(ValueError):
    pass


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


class CaseStore:
    def __init__(self, path: str | Path, adverse_reviewer_types: set[str] | None = None):
        self.path = str(path)
        self.adverse_reviewer_types = adverse_reviewer_types or ADVERSE_REVIEWER_TYPES
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        if self.path != ":memory:":
            self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(_SCHEMA)

    # ------------------------------------------------------------ internals
    def _row(self, case_id: str) -> dict[str, Any]:
        row = self._db.execute("SELECT * FROM pax_cases WHERE case_id=?", (case_id,)).fetchone()
        if not row:
            raise KeyError(f"case {case_id} not found")
        return self._decode(row)

    @staticmethod
    def _decode(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        for k in _JSON_COLS:
            if d.get(k):
                d[k] = json.loads(d[k])
        d["overdue"] = d["status"] in OPEN and d["due_at"] < _iso(_now())
        return d

    @staticmethod
    def public(case: dict[str, Any]) -> dict[str, Any]:
        """Case without the raw request/response bodies."""
        return {k: v for k, v in case.items() if k not in ("request_body", "response_body")}

    def _log(self, case_id: str, event: str, actor: str, detail: Any = None) -> None:
        self._db.execute("INSERT INTO pax_case_events (at, case_id, event, actor, detail) VALUES (?,?,?,?,?)",
                         (_iso(_now()), case_id, event, actor, json.dumps(detail) if detail is not None else None))

    def _outbox(self, event: str, case: dict[str, Any]) -> None:
        payload = {"event": event, "at": _iso(_now()), "case": self.public(case)}
        self._db.execute("INSERT INTO pax_outbox (created_at, event, payload) VALUES (?,?,?)",
                         (_iso(_now()), event, json.dumps(payload)))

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

    # ------------------------------------------------------------ writes
    def find(self, payer_id: str, external_id: str | None) -> dict[str, Any] | None:
        if not external_id:
            return None
        with self._lock:
            row = self._db.execute("SELECT * FROM pax_cases WHERE payer_id=? AND external_id=?",
                                   (payer_id.upper(), external_id)).fetchone()
        return self._decode(row) if row else None

    def open_case(self, *, source: str, patient_id: str, payer_id: str, service_codes: list[str],
                  priority: str, status: str, pax_action: str, missing: list[str], decision_ids: list[str],
                  external_id: str | None = None, request_body: Any = None, actor: str = "pax",
                  received_at: datetime | None = None) -> dict[str, Any]:
        if priority not in DEADLINES:
            raise CaseError(f"priority must be one of {sorted(DEADLINES)}")
        received = received_at or _now()
        case_id = "case-" + secrets.token_hex(6)
        decided = status in FINAL
        with self._tx():
            self._db.execute(
                "INSERT INTO pax_cases (case_id, external_id, source, patient_id, payer_id, service_codes, priority,"
                " status, pax_action, missing, decision_ids, received_at, due_at, updated_at, decided_at, decided_by,"
                " request_body) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (case_id, external_id, source, patient_id, payer_id.upper(), json.dumps(service_codes), priority,
                 status, pax_action, json.dumps(missing), json.dumps(decision_ids), _iso(received),
                 _iso(received + DEADLINES[priority]), _iso(_now()), _iso(_now()) if decided else None,
                 actor if decided else None, json.dumps(request_body) if request_body is not None else None))
            self._log(case_id, "RECEIVED", actor, {"status": status, "pax_action": pax_action, "source": source})
            case = self._row(case_id)
            self._outbox("case.created", case)
            return case

    def find_by_claim_id(self, payer_id: str, claim_id: str | None) -> dict[str, Any] | None:
        """Match an update's Claim.related reference against the original Claim resource id."""
        if not claim_id:
            return None
        with self._lock:
            row = self._db.execute(
                "SELECT * FROM pax_cases WHERE payer_id=? AND json_extract(response_body, '$.meta.claim_id')=?"
                " ORDER BY received_at DESC LIMIT 1", (payer_id.upper(), claim_id)).fetchone()
        return self._decode(row) if row else None

    def cancel_by_requester(self, case_id: str, actor: str = "requester") -> dict[str, Any]:
        with self._tx():
            case = self._row(case_id)
            if case["status"] not in OPEN:
                raise CaseError(f"case {case_id} is already {case['status']}")
            self._db.execute("UPDATE pax_cases SET status=?, updated_at=?, decided_at=?, decided_by=? WHERE case_id=?",
                             (CANCELLED, _iso(_now()), _iso(_now()), actor, case_id))
            self._log(case_id, "CANCELLED_BY_REQUESTER", actor)
            case = self._row(case_id)
            self._outbox("case.updated", case)
            return case

    def reevaluated(self, case_id: str, *, status: str, pax_action: str, missing: list[str], decision_ids: list[str],
                    request_body: Any = None, actor: str = "pax") -> dict[str, Any]:
        """Provider sent more information; PAx re-ran. Only open cases change."""
        with self._tx():
            case = self._row(case_id)
            if case["status"] not in OPEN:
                raise CaseError(f"case {case_id} is already {case['status']}")
            ids = case["decision_ids"] + list(decision_ids)
            decided = status in FINAL
            self._db.execute(
                "UPDATE pax_cases SET status=?, pax_action=?, missing=?, decision_ids=?, updated_at=?,"
                " decided_at=COALESCE(?, decided_at), decided_by=COALESCE(?, decided_by),"
                " request_body=COALESCE(?, request_body) WHERE case_id=?",
                (status, pax_action, json.dumps(missing), json.dumps(ids), _iso(_now()),
                 _iso(_now()) if decided else None, actor if decided else None,
                 json.dumps(request_body) if request_body is not None else None, case_id))
            self._log(case_id, "REEVALUATED", actor, {"status": status, "pax_action": pax_action})
            case = self._row(case_id)
            self._outbox("case.updated", case)
            return case

    def set_response(self, case_id: str, response: Any) -> None:
        with self._tx():
            self._db.execute("UPDATE pax_cases SET response_body=? WHERE case_id=?", (json.dumps(response), case_id))

    def set_auth_number(self, case_id: str, number: str) -> None:
        with self._tx():
            self._db.execute("UPDATE pax_cases SET auth_number=? WHERE case_id=?", (number, case_id))

    def record_determination(self, case_id: str, *, outcome: str, reviewer: str, reviewer_type: str,
                             reason_code: str | None = None, reason_text: str | None = None,
                             auth_number: str | None = None, note: str | None = None,
                             actor: str = "um") -> dict[str, Any]:
        """Final (or interim 'pended') human determination from the UM platform."""
        status = OUTCOMES.get(outcome.lower())
        if status is None:
            raise CaseError(f"outcome must be one of {sorted(OUTCOMES)}")
        if reviewer_type not in REVIEWER_TYPES:
            raise CaseError(f"reviewer_type must be one of {sorted(REVIEWER_TYPES)}")
        if status in (DENIED, PARTIAL):
            if reviewer_type not in self.adverse_reviewer_types:
                raise CaseError(f"an adverse determination must be made by: {sorted(self.adverse_reviewer_types)}")
            if not (reason_text and len(reason_text.strip()) >= 20):
                raise CaseError("an adverse determination needs a specific reason (reason_text, 20+ characters)")
        with self._tx():
            case = self._row(case_id)
            if case["status"] in FINAL:
                raise CaseError(f"case {case_id} is already {case['status']}")
            if status in (APPROVED, PARTIAL) and not auth_number:
                auth_number = case["auth_number"] or "PA" + secrets.token_hex(5).upper()
            det = {"outcome": status, "reviewer": reviewer, "reviewer_type": reviewer_type, "reason_code": reason_code,
                   "reason_text": reason_text, "auth_number": auth_number, "note": note}
            final = status in FINAL
            self._db.execute(
                "UPDATE pax_cases SET status=?, determination=?, auth_number=COALESCE(?, auth_number), updated_at=?,"
                " decided_at=?, decided_by=? WHERE case_id=?",
                (status, json.dumps(det), auth_number, _iso(_now()), _iso(_now()) if final else None,
                 reviewer if final else None, case_id))
            self._log(case_id, "DETERMINED" if final else "PENDED_BY_REVIEWER", f"{actor}:{reviewer}", det)
            case = self._row(case_id)
            self._outbox("case.determined" if final else "case.updated", case)
            return case

    # ------------------------------------------------------------ reads
    def get(self, case_id: str) -> dict[str, Any]:
        with self._lock:
            return self._row(case_id)

    def history(self, case_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = [dict(r) for r in self._db.execute(
                "SELECT at, event, actor, detail FROM pax_case_events WHERE case_id=? ORDER BY seq", (case_id,))]
        for r in rows:
            r["detail"] = json.loads(r["detail"]) if r["detail"] else None
        return rows

    def list(self, status: str | None = None, overdue: bool = False, payer_id: str | None = None,
             limit: int = 100) -> list[dict[str, Any]]:
        q, args = "SELECT * FROM pax_cases WHERE 1=1", []
        if status:
            q += " AND status=?"
            args.append(status.upper())
        if payer_id:
            q += " AND payer_id=?"
            args.append(payer_id.upper())
        if overdue:
            q += f" AND status IN ({','.join('?' * len(OPEN))}) AND due_at < ?"
            args += sorted(OPEN) + [_iso(_now())]
        q += " ORDER BY due_at LIMIT ?"
        args.append(max(1, min(int(limit), 1000)))
        with self._lock:
            return [self.public(self._decode(r)) for r in self._db.execute(q, args)]

    def cms_report(self, since: str | None = None, until: str | None = None,
                   payer_id: str | None = None) -> dict[str, Any]:
        """Prior-authorization metrics in the shape CMS-0057-F asks payers to publish,
        split by standard and expedited. (Appeal outcomes live in the appeals system.)"""
        q, args = "SELECT * FROM pax_cases WHERE status != ?", [NOT_REQUIRED]
        if since:
            q += " AND received_at >= ?"
            args.append(since)
        if until:
            q += " AND received_at < ?"
            args.append(until)
        if payer_id:
            q += " AND payer_id = ?"
            args.append(payer_id.upper())
        with self._lock:
            rows = [self._decode(r) for r in self._db.execute(q, args)]
        report: dict[str, Any] = {"period": {"since": since, "until": until}, "payer_id": payer_id}
        for prio in (STANDARD, EXPEDITED):
            cases = [r for r in rows if r["priority"] == prio]
            decided = [r for r in cases if r["status"] in (APPROVED, PARTIAL, DENIED)]
            hours = [(datetime.fromisoformat(r["decided_at"]) - datetime.fromisoformat(r["received_at"]))
                     .total_seconds() / 3600 for r in decided]
            limit_h = DEADLINES[prio].total_seconds() / 3600
            n = len(decided)
            report[prio] = {
                "requests": len(cases),
                "decided": n,
                "open": sum(r["status"] in OPEN for r in cases),
                "open_overdue": sum(r["overdue"] for r in cases),
                "approved_pct": round(100 * sum(r["status"] == APPROVED for r in decided) / n, 1) if n else None,
                "partially_approved_pct": round(100 * sum(r["status"] == PARTIAL for r in decided) / n, 1) if n else None,
                "denied_pct": round(100 * sum(r["status"] == DENIED for r in decided) / n, 1) if n else None,
                "auto_approved": sum(r["status"] == APPROVED and (r["decided_by"] or "").startswith("pax")
                                     for r in decided),
                "avg_hours_to_decision": round(statistics.mean(hours), 1) if hours else None,
                "median_hours_to_decision": round(statistics.median(hours), 1) if hours else None,
                "within_deadline_pct": round(100 * sum(h <= limit_h for h in hours) / n, 1) if n else None,
                "deadline_hours": limit_h,
            }
        return report

    # ------------------------------------------------------------ outbox
    def pending_events(self, limit: int = 50, max_attempts: int = 10) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._db.execute(
                "SELECT seq, event, payload, attempts FROM pax_outbox WHERE delivered_at IS NULL AND attempts < ?"
                " ORDER BY seq LIMIT ?", (max_attempts, limit))]

    def mark_event(self, seq: int, ok: bool, error: str | None = None) -> None:
        with self._tx():
            self._db.execute("UPDATE pax_outbox SET attempts = attempts + 1, delivered_at=?, last_error=? WHERE seq=?",
                             (_iso(_now()) if ok else None, None if ok else (error or "")[:500], seq))

    def close(self) -> None:
        self._db.close()
