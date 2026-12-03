"""Payer-side data connectors: claims history and member eligibility.

Claims history
    Payers know about prior services from claims long before (or instead of) an
    EHR record reaching them. `ClaimsHistorySource` turns paid claim lines into
    FHIR `Procedure` resources, so existing criteria such as "no duplicate MRI
    in 6 months" see them automatically. Feed it from a claims extract (CSV) or
    from FHIR `ExplanationOfBenefit` resources (CARIN Blue Button) on any
    `DataSource`, e.g. the payer's FHIR server.

Eligibility
    An eligibility checker answers "is this member covered by this payer on the
    service date?". PAx never auto-approves when coverage is unverified, and
    sends inactive coverage back for eligibility verification. Feed it from FHIR
    `Coverage` resources or an eligibility extract (CSV).

Standard library only.
"""
from __future__ import annotations

import csv
from dataclasses import asdict, dataclass
from datetime import date
from enum import Enum
from pathlib import Path
from typing import Any, Iterable, Protocol

from .sources import DataSource, InMemorySource

CPT_SYSTEM = "http://www.ama-assn.org/go/cpt"


def _norm(row: dict[str, Any]) -> dict[str, str]:
    return {str(k).strip().lower(): str(v).strip() for k, v in row.items() if k is not None and v is not None}


def _first(row: dict[str, str], *names: str) -> str:
    for n in names:
        if row.get(n):
            return row[n]
    return ""


def _date(s: str | None) -> date | None:
    try:
        return date.fromisoformat(str(s)[:10]) if s else None
    except ValueError:
        return None


# ===================================================================== claims
# Claim line statuses that mean the service did not (or may not) happen.
_SKIP_CLAIM_STATUS = {"void", "voided", "reversed", "cancelled", "canceled", "entered-in-error", "rejected"}


def _procedure(patient_id: str, code: str, when: str, rid: str, display: str = "", claim_ref: str = "") -> dict:
    res = {
        "resourceType": "Procedure",
        "id": rid,
        "status": "completed",
        "subject": {"reference": f"Patient/{patient_id}"},
        "code": {"coding": [{"system": CPT_SYSTEM, "code": code, **({"display": display} if display else {})}]},
        "performedDateTime": when,
        "meta": {"source": "pax:claims-history", "tag": [{"code": "derived-from-claim"}]},
    }
    if claim_ref:
        res["basedOn"] = [{"display": claim_ref}]
    return res


def procedures_from_eob(eob: dict[str, Any]) -> list[dict[str, Any]]:
    """Convert one ExplanationOfBenefit into Procedure resources (one per item)."""
    if eob.get("resourceType") != "ExplanationOfBenefit" or eob.get("status") in _SKIP_CLAIM_STATUS:
        return []
    patient = ((eob.get("patient") or {}).get("reference") or "").split("/")[-1]
    default_when = (eob.get("billablePeriod") or {}).get("start")
    out = []
    for i, item in enumerate(eob.get("item") or [], 1):
        when = item.get("servicedDate") or (item.get("servicedPeriod") or {}).get("start") or default_when
        for coding in (item.get("productOrService") or {}).get("coding", []):
            if coding.get("code") and when and patient:
                out.append(_procedure(patient, coding["code"], when[:10], f"eob-{eob.get('id')}-{i}",
                                      coding.get("display", ""), f"ExplanationOfBenefit/{eob.get('id')}"))
    return out


class ClaimsHistorySource:
    """Exposes claims history as `Procedure` resources to the engine.

    ClaimsHistorySource.from_csv("claims.csv")          # payer claims extract
    ClaimsHistorySource(eob_source=FhirServerSource(...))  # CARIN BB EOBs
    """

    def __init__(self, lines: Iterable[dict[str, Any]] = (), eob_source: DataSource | None = None,
                 name: str = "claims-history"):
        self.name = name
        self._eob_source = eob_source
        self._by_patient: dict[str, list[dict[str, Any]]] = {}
        for p in lines:
            pid = p["subject"]["reference"].split("/")[-1]
            self._by_patient.setdefault(pid, []).append(p)

    @classmethod
    def from_csv(cls, path: str | Path) -> "ClaimsHistorySource":
        """Columns (aliases accepted): member_id, procedure_code, service_date, claim_id, status, description."""
        rows = csv.DictReader(Path(path).read_text(encoding="utf-8-sig").splitlines())
        procs = []
        for n, raw in enumerate(rows, 1):
            r = _norm(raw)
            pid = _first(r, "member_id", "patient_id", "patient", "member")
            code = _first(r, "procedure_code", "cpt", "hcpcs", "service_code", "code")
            when = _first(r, "service_date", "date_of_service", "dos", "from_date")
            status = _first(r, "status", "claim_status", "line_status").lower()
            if not (pid and code and _date(when)) or status in _SKIP_CLAIM_STATUS:
                continue
            claim = _first(r, "claim_id", "claim", "icn") or f"line{n}"
            line = _first(r, "line", "line_number") or str(n)
            procs.append(_procedure(pid, code, when[:10], f"claim-{claim}-{line}",
                                    _first(r, "description", "procedure_description"), f"Claim/{claim}"))
        return cls(procs, name=f"claims-csv:{Path(path).name}")

    def resources(self, patient_id: str, resource_type: str) -> list[dict[str, Any]]:
        if resource_type != "Procedure":
            return []
        out = list(self._by_patient.get(patient_id, []))
        if self._eob_source is not None:
            for eob in self._eob_source.resources(patient_id, "ExplanationOfBenefit"):
                out.extend(procedures_from_eob(eob))
        return out


# ================================================================ eligibility
class CoverageStatus(str, Enum):
    ACTIVE = "ACTIVE"
    INACTIVE = "INACTIVE"
    UNKNOWN = "UNKNOWN"


@dataclass
class EligibilityResult:
    status: CoverageStatus
    reason: str
    payer_id: str | None = None
    plan_id: str | None = None
    period_start: str | None = None
    period_end: str | None = None
    reference: str | None = None  # e.g. Coverage/cov-1 or eligibility-csv:row 3

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["status"] = self.status.value
        return d


class EligibilityChecker(Protocol):
    name: str

    def check(self, patient_id: str, payer_id: str, as_of: date) -> EligibilityResult: ...


def _in_period(as_of: date, start: date | None, end: date | None) -> bool:
    return (start is None or start <= as_of) and (end is None or as_of <= end)


def _decide(spans: list[tuple[str, date | None, date | None, str, str | None]], payer_id: str,
            as_of: date) -> EligibilityResult:
    """spans: (status, start, end, reference, plan_id) already filtered to the payer."""
    if not spans:
        return EligibilityResult(CoverageStatus.UNKNOWN, f"No coverage record for payer {payer_id}.", payer_id)
    for status, start, end, ref, plan in spans:
        if status in ("active", "") and _in_period(as_of, start, end):
            return EligibilityResult(CoverageStatus.ACTIVE, f"Coverage active on {as_of.isoformat()}.", payer_id,
                                     plan, start and start.isoformat(), end and end.isoformat(), ref)
    status, start, end, ref, plan = max(spans, key=lambda s: s[2] or date.max)
    why = (f"Coverage status is '{status}'." if status not in ("active", "")
           else f"Service date {as_of.isoformat()} is outside the coverage period "
                f"{start.isoformat() if start else '…'} to {end.isoformat() if end else '…'}.")
    return EligibilityResult(CoverageStatus.INACTIVE, why, payer_id, plan,
                             start and start.isoformat(), end and end.isoformat(), ref)


class FhirCoverageEligibility:
    """Reads FHIR `Coverage` resources (beneficiary = patient) from any DataSource."""

    def __init__(self, source: DataSource):
        self.source = source
        self.name = f"coverage:{getattr(source, 'name', 'fhir')}"

    @staticmethod
    def _payer_ids(cov: dict[str, Any]) -> set[str]:
        ids = set()
        for p in cov.get("payor") or []:
            for v in (p.get("identifier", {}).get("value"), p.get("display"), (p.get("reference") or "").split("/")[-1]):
                if v:
                    ids.add(str(v).upper())
        return ids

    def check(self, patient_id: str, payer_id: str, as_of: date) -> EligibilityResult:
        spans = []
        for cov in self.source.resources(patient_id, "Coverage"):
            if payer_id.upper() not in self._payer_ids(cov):
                continue
            period = cov.get("period") or {}
            plan = next((c.get("value") for c in cov.get("class") or []
                         if any(cd.get("code") == "plan" for cd in (c.get("type") or {}).get("coding", []))), None)
            spans.append((str(cov.get("status", "")).lower(), _date(period.get("start")), _date(period.get("end")),
                          f"Coverage/{cov.get('id')}", plan))
        return _decide(spans, payer_id, as_of)


class CsvEligibility:
    """Eligibility extract. Columns (aliases accepted):
    member_id, payer_id, plan_id, coverage_start, coverage_end, status."""

    def __init__(self, path: str | Path):
        self.name = f"eligibility-csv:{Path(path).name}"
        self._rows: dict[str, list[tuple[str, dict[str, str]]]] = {}
        for n, raw in enumerate(csv.DictReader(Path(path).read_text(encoding="utf-8-sig").splitlines()), 2):
            r = _norm(raw)
            pid = _first(r, "member_id", "patient_id", "member", "patient")
            if pid:
                self._rows.setdefault(pid, []).append((f"{self.name} row {n}", r))

    def check(self, patient_id: str, payer_id: str, as_of: date) -> EligibilityResult:
        spans = []
        for ref, r in self._rows.get(patient_id, []):
            if _first(r, "payer_id", "payer").upper() != payer_id.upper():
                continue
            spans.append((_first(r, "status", "eligibility_status").lower(),
                          _date(_first(r, "coverage_start", "start", "effective_date", "start_date")),
                          _date(_first(r, "coverage_end", "end", "termination_date", "end_date")),
                          ref, _first(r, "plan_id", "plan") or None))
        return _decide(spans, payer_id, as_of)


__all__ = ["ClaimsHistorySource", "procedures_from_eob", "CoverageStatus", "EligibilityResult",
           "EligibilityChecker", "FhirCoverageEligibility", "CsvEligibility", "InMemorySource"]
