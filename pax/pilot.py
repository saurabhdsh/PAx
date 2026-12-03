"""Shadow pilot: replay historical PA cases through PAx and measure agreement
with the decisions human reviewers actually made.

Nothing is written back to any system of record. Every case is evaluated from
the payer perspective with the policy pack and evidence available, and the
result is compared with the recorded outcome.

Input (CSV or JSONL), one row per historical case:

    case_id, patient_id, service_code, payer_id, service_date, outcome

`outcome` is the final human decision (approved / denied / pended / withdrawn
and common synonyms). Extra columns are carried through to the per-case output.

The headline questions a payer asks before turning anything on:
  1. Safety     – when PAx says "criteria met", how often did a human deny?
  2. Automation – what share of human approvals could PAx have cleared?
  3. Gaps       – where did PAx lack evidence the reviewer had?
"""
from __future__ import annotations

import csv
import json
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable

from .engine import Engine
from .evaluator import open_items
from .models import PARequest, Perspective, Requirement, Status

# ------------------------------------------------------------------ outcomes
APPROVED, DENIED, PENDED, EXCLUDED = "APPROVED", "DENIED", "PENDED", "EXCLUDED"

_OUTCOME_SYNONYMS = {
    APPROVED: {"approved", "approve", "a", "certified", "authorized", "auth", "partially approved",
               "partial approval", "modified", "approved-modified"},
    DENIED: {"denied", "deny", "d", "adverse", "not certified", "non-certified", "noncertified", "rejected"},
    PENDED: {"pended", "pend", "p", "pending", "info requested", "information requested", "incomplete",
             "rfi", "request for information"},
    EXCLUDED: {"withdrawn", "cancelled", "canceled", "voided", "void", "duplicate", "administrative",
               "not required", "no pa required", ""},
}
_OUTCOME_LOOKUP = {s: k for k, syns in _OUTCOME_SYNONYMS.items() for s in syns}

# Column aliases so payer extracts can be used without reshaping
_COLUMNS = {
    "case_id": ("case_id", "case", "auth_id", "authorization_id", "request_id", "id"),
    "patient_id": ("patient_id", "patient", "member_id", "member"),
    "service_code": ("service_code", "procedure", "procedure_code", "cpt", "hcpcs", "code"),
    "payer_id": ("payer_id", "payer"),
    "service_date": ("service_date", "date", "date_of_service", "dos", "request_date"),
    "outcome": ("outcome", "decision", "final_decision", "status", "determination"),
}

# Agreement labels (ordered by how urgently a clinician should look at them)
PAX_APPROVE_HUMAN_DENY = "PAX_MET_HUMAN_DENIED"          # safety: must be reviewed
PAX_APPROVE_HUMAN_PEND = "PAX_MET_HUMAN_PENDED"
MISSED_EVIDENCE_GAP = "HUMAN_APPROVED_PAX_MISSING_EVIDENCE"
MISSED_CRITERIA = "HUMAN_APPROVED_PAX_CRITERIA_NOT_MET"
AGREE_APPROVE = "AGREE_APPROVE"
AGREE_NOT_CLEAR = "AGREE_NOT_CLEARED"
OUT_OF_SCOPE = "OUT_OF_SCOPE"
EXCLUDED_LABEL = "EXCLUDED"
ERROR = "ERROR"

LABEL_ORDER = [PAX_APPROVE_HUMAN_DENY, PAX_APPROVE_HUMAN_PEND, MISSED_CRITERIA, MISSED_EVIDENCE_GAP,
               AGREE_APPROVE, AGREE_NOT_CLEAR, OUT_OF_SCOPE, EXCLUDED_LABEL, ERROR]


def normalize_outcome(raw: Any) -> str | None:
    """Map a free-text outcome to APPROVED/DENIED/PENDED/EXCLUDED; None if unrecognised."""
    return _OUTCOME_LOOKUP.get(str(raw or "").strip().lower())


# ------------------------------------------------------------------ loading
class CaseFileError(ValueError):
    pass


def _pick(row: dict[str, Any], field_name: str) -> str:
    lower = {str(k).strip().lower(): v for k, v in row.items()}
    for alias in _COLUMNS[field_name]:
        if alias in lower and lower[alias] not in (None, ""):
            return str(lower[alias]).strip()
    return ""


def load_cases(path: str | Path) -> list[dict[str, Any]]:
    path = Path(path)
    if not path.exists():
        raise CaseFileError(f"case file not found: {path}")
    text = path.read_text(encoding="utf-8-sig")
    if path.suffix.lower() in (".jsonl", ".ndjson"):
        rows = [json.loads(line) for line in text.splitlines() if line.strip()]
    elif path.suffix.lower() == ".json":
        data = json.loads(text)
        rows = data if isinstance(data, list) else data.get("cases", [])
    else:
        rows = list(csv.DictReader(text.splitlines()))
    if not rows:
        raise CaseFileError(f"no cases in {path}")
    missing = [f for f in ("patient_id", "service_code", "payer_id", "outcome")
               if not any(_pick(r, f) for r in rows)]
    if missing:
        raise CaseFileError(f"{path.name} is missing required column(s): {', '.join(missing)}. "
                            f"Expected: case_id, patient_id, service_code, payer_id, service_date, outcome")
    return rows


# ------------------------------------------------------------------ evaluation
@dataclass
class CaseResult:
    case_id: str
    patient_id: str
    service_code: str
    payer_id: str
    service_date: str
    human_outcome_raw: str
    human_outcome: str
    pax_requirement: str = ""
    pax_determination: str = ""
    pax_action: str = ""
    label: str = ""
    policy: str = ""
    missing: list[str] = field(default_factory=list)
    unmet: list[str] = field(default_factory=list)
    decision_id: str = ""
    fingerprint: str = ""
    error: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


def _label(human: str, requirement: Requirement, determination: Status) -> str:
    if human == EXCLUDED:
        return EXCLUDED_LABEL
    if requirement != Requirement.REQUIRED:
        return OUT_OF_SCOPE
    if determination == Status.MET:
        return {APPROVED: AGREE_APPROVE, DENIED: PAX_APPROVE_HUMAN_DENY, PENDED: PAX_APPROVE_HUMAN_PEND}[human]
    if human == APPROVED:
        return MISSED_EVIDENCE_GAP if determination == Status.UNKNOWN else MISSED_CRITERIA
    return AGREE_NOT_CLEAR


def evaluate_case(engine: Engine, row: dict[str, Any], index: int) -> CaseResult:
    known = {a for aliases in _COLUMNS.values() for a in aliases}
    raw_outcome = _pick(row, "outcome")
    human = normalize_outcome(raw_outcome)
    res = CaseResult(
        case_id=_pick(row, "case_id") or f"row-{index}",
        patient_id=_pick(row, "patient_id"),
        service_code=_pick(row, "service_code"),
        payer_id=_pick(row, "payer_id").upper(),
        service_date=_pick(row, "service_date"),
        human_outcome_raw=raw_outcome,
        human_outcome=human or EXCLUDED,
        extra={k: v for k, v in row.items() if str(k).strip().lower() not in known},
    )
    if human is None:
        res.label = EXCLUDED_LABEL
        res.error = f"unrecognised outcome '{raw_outcome}'"
        return res
    if not (res.patient_id and res.service_code and res.payer_id):
        res.label = ERROR
        res.error = "missing patient_id, service_code or payer_id"
        return res
    try:
        d = engine.check(PARequest(res.patient_id, res.service_code, res.payer_id, Perspective.PAYER,
                                   service_date=res.service_date or None))
    except Exception as e:  # one bad row must not stop the pilot
        res.label = ERROR
        res.error = f"{type(e).__name__}: {e}"
        return res
    res.pax_requirement = d.requirement.value
    res.pax_determination = d.determination.value if d.criteria else ""
    res.pax_action = d.next_action.code.value
    res.policy = f"{d.policy_id} v{d.policy_version}" if d.policy_id else ""
    res.missing = list(d.missing)
    res.unmet = [c.description for c in open_items(d.criteria, Status.NOT_MET)] if d.criteria else []
    res.decision_id, res.fingerprint = d.decision_id, d.fingerprint
    res.label = _label(res.human_outcome, d.requirement, d.determination)
    return res


# ------------------------------------------------------------------ metrics
def _pct(n: int, d: int) -> float | None:
    return round(100.0 * n / d, 1) if d else None


def summarize(results: list[CaseResult], review_minutes: float | None = None) -> dict[str, Any]:
    labels = Counter(r.label for r in results)
    scored = [r for r in results if r.label not in (EXCLUDED_LABEL, ERROR)]
    in_scope = [r for r in scored if r.label != OUT_OF_SCOPE]
    met = [r for r in in_scope if r.pax_determination == Status.MET.value]
    met_decided = [r for r in met if r.human_outcome in (APPROVED, DENIED)]
    human_approved = [r for r in in_scope if r.human_outcome == APPROVED]
    cleared = labels[AGREE_APPROVE]

    by_policy: dict[str, Counter] = {}
    for r in in_scope:
        by_policy.setdefault(r.policy or "(none)", Counter())[r.label] += 1

    summary = {
        "cases_total": len(results),
        "cases_scored": len(scored),
        "cases_in_scope": len(in_scope),
        "cases_out_of_scope": labels[OUT_OF_SCOPE],
        "cases_excluded": labels[EXCLUDED_LABEL],
        "cases_error": labels[ERROR],
        "human_outcomes": dict(Counter(r.human_outcome for r in in_scope)),
        "pax_determinations": dict(Counter(r.pax_determination for r in in_scope)),
        "labels": {k: labels[k] for k in LABEL_ORDER if labels[k]},
        # Safety: of cases PAx found fully met (and a human decided), share humans approved.
        "approval_precision_pct": _pct(sum(r.human_outcome == APPROVED for r in met_decided), len(met_decided)),
        "pax_met_human_denied": labels[PAX_APPROVE_HUMAN_DENY],
        # Automation: share of human approvals PAx could have cleared.
        "automation_recall_pct": _pct(cleared, len(human_approved)),
        # Share of all in-scope volume PAx could clear without a reviewer touching it.
        "clearable_share_pct": _pct(cleared, len(in_scope)),
        "top_missing_evidence": Counter(m for r in in_scope for m in r.missing).most_common(10),
        "top_unmet_criteria": Counter(m for r in in_scope for m in r.unmet).most_common(10),
        "by_policy": {k: dict(v) for k, v in sorted(by_policy.items())},
    }
    if review_minutes:
        summary["review_minutes_per_case"] = review_minutes
        summary["reviewer_hours_saved"] = round(cleared * review_minutes / 60.0, 1)
    return summary


# ------------------------------------------------------------------ outputs
def run_pilot(engine: Engine, cases: Iterable[dict[str, Any]], review_minutes: float | None = None):
    results = [evaluate_case(engine, row, i) for i, row in enumerate(cases, 1)]
    return results, summarize(results, review_minutes)


def _fmt_pct(v: float | None) -> str:
    return "n/a" if v is None else f"{v:.1f}%"


def render_report(summary: dict[str, Any], results: list[CaseResult]) -> str:
    s = summary
    L = [
        "PAx shadow pilot report",
        "=======================",
        "Shadow mode: PAx decisions were NOT written to any system. Payer perspective.",
        "",
        f"Cases: {s['cases_total']} total · {s['cases_in_scope']} in scope · "
        f"{s['cases_out_of_scope']} out of scope (no PA policy) · {s['cases_excluded']} excluded · "
        f"{s['cases_error']} errors",
        "",
        "Headline",
        "--------",
        f"  Approval precision (safety) : {_fmt_pct(s['approval_precision_pct'])}"
        "   of cases PAx found fully met, share humans approved",
        f"  PAx met / human denied      : {s['pax_met_human_denied']}"
        "   ← each one needs clinical review before go-live",
        f"  Automation recall           : {_fmt_pct(s['automation_recall_pct'])}"
        "   of human approvals PAx could have cleared",
        f"  Clearable share of volume   : {_fmt_pct(s['clearable_share_pct'])}",
    ]
    if "reviewer_hours_saved" in s:
        L.append(f"  Reviewer time saved         : ~{s['reviewer_hours_saved']} h "
                 f"(at {s['review_minutes_per_case']:g} min/case)")
    L += ["", "Agreement breakdown", "-------------------"]
    for k, v in s["labels"].items():
        L.append(f"  {k:<38} {v:>5}")
    if s["top_missing_evidence"]:
        L += ["", "Most common missing evidence (PAx would pend)", "---------------------------------------------"]
        L += [f"  {n:>4} × {m}" for m, n in s["top_missing_evidence"]]
    if s["top_unmet_criteria"]:
        L += ["", "Most common unmet criteria", "--------------------------"]
        L += [f"  {n:>4} × {m}" for m, n in s["top_unmet_criteria"]]
    if len(s["by_policy"]) > 1 or "(none)" not in s["by_policy"]:
        L += ["", "By policy", "---------"]
        for pol, counts in s["by_policy"].items():
            L.append(f"  {pol}: " + ", ".join(f"{k}={v}" for k, v in counts.items()))
    review = [r for r in results if r.label in (PAX_APPROVE_HUMAN_DENY, PAX_APPROVE_HUMAN_PEND, MISSED_CRITERIA)]
    if review:
        L += ["", "Cases for clinical review (disagreements)", "-----------------------------------------"]
        for r in review:
            why = "; ".join(r.unmet or r.missing) or "all criteria met on PAx evidence"
            L.append(f"  {r.case_id:<10} {r.label:<38} {r.service_code} {r.policy}  — {why}")
    errs = [r for r in results if r.error]
    if errs:
        L += ["", "Rows not scored", "---------------"]
        L += [f"  {r.case_id:<10} {r.error}" for r in errs[:20]]
        if len(errs) > 20:
            L.append(f"  … and {len(errs) - 20} more (see cases.csv)")
    return "\n".join(L)


CSV_FIELDS = ["case_id", "patient_id", "service_code", "payer_id", "service_date", "human_outcome_raw",
              "human_outcome", "pax_requirement", "pax_determination", "pax_action", "label", "policy",
              "missing", "unmet", "decision_id", "fingerprint", "error"]


def write_outputs(out_dir: str | Path, results: list[CaseResult], summary: dict[str, Any], report: str) -> Path:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / "report.txt").write_text(report + "\n")
    (out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    extra_keys = sorted({k for r in results for k in r.extra})
    with open(out / "cases.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=CSV_FIELDS + extra_keys)
        w.writeheader()
        for r in results:
            row = asdict(r)
            row["missing"] = "; ".join(r.missing)
            row["unmet"] = "; ".join(r.unmet)
            row.update(row.pop("extra"))
            w.writerow({k: row.get(k, "") for k in CSV_FIELDS + extra_keys})
    return out
