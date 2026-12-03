"""Assemble evidence and evaluate the criteria tree with tri-state logic.

Semantics: absence of evidence is UNKNOWN, never NOT_MET. NOT_MET is reserved
for evidence that positively contradicts a criterion (a lab out of range, a
trial that was too short, a duplicate study already performed).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from .extractors import KeywordExtractor, NoteExtractor, note_text
from .models import Attestation, CriterionResult, EvidenceRef, Status
from .sources import DataSource


def _d(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).date()
    except ValueError:
        try:
            return date.fromisoformat(value[:10])
        except ValueError:
            return None


def _codes(concept: dict | None) -> list[str]:
    return [c.get("code", "") for c in (concept or {}).get("coding", [])]


def _display(concept: dict | None) -> str:
    concept = concept or {}
    if concept.get("text"):
        return concept["text"]
    for c in concept.get("coding", []):
        if c.get("display"):
            return c["display"]
    return ", ".join(_codes(concept)) or "unknown"


@dataclass
class EvalContext:
    patient_id: str
    as_of: date
    sources: list[DataSource]
    extractors: list[NoteExtractor] = field(default_factory=lambda: [KeywordExtractor()])
    _cache: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    touched: set[str] = field(default_factory=set)  # resource ids used, for fingerprinting
    attestations: dict[str, Attestation] = field(default_factory=dict)  # criterion id -> provider answer

    def fetch(self, resource_type: str) -> list[dict[str, Any]]:
        if resource_type not in self._cache:
            out: list[dict[str, Any]] = []
            for s in self.sources:
                out.extend(s.resources(self.patient_id, resource_type))
            self._cache[resource_type] = out
        return self._cache[resource_type]

    def within(self, when: date | None, days: int | None) -> bool:
        if days is None:
            return True
        return when is not None and 0 <= (self.as_of - when).days <= days

    def ref(self, res: dict, summary: str, when: date | None, **kw) -> EvidenceRef:
        rid = f"{res.get('resourceType')}/{res.get('id')}"
        self.touched.add(f"{rid}@{(res.get('meta') or {}).get('versionId', '0')}")
        return EvidenceRef(res.get("resourceType", "?"), str(res.get("id")), summary,
                           when.isoformat() if when else None, **kw)


# ---------------------------------------------------------------- leaf checks

def _check_condition(ctx: EvalContext, chk: dict) -> tuple[Status, str, list[EvidenceRef]]:
    prefixes = [p.upper() for p in chk["codes"]]
    hits = []
    for c in ctx.fetch("Condition"):
        status = _codes(c.get("clinicalStatus"))
        if status and "active" not in status and "recurrence" not in status:
            continue
        for code in _codes(c.get("code")):
            if any(code.upper().replace(".", "").startswith(p.replace(".", "")) for p in prefixes):
                when = _d(c.get("onsetDateTime") or c.get("recordedDate"))
                hits.append(ctx.ref(c, f"{code} {_display(c.get('code'))}", when))
                break
    if hits:
        return Status.MET, f"Qualifying diagnosis on record ({hits[0].summary}).", hits
    return Status.UNKNOWN, "No qualifying active diagnosis found in available sources.", []


_CMP = {">=": lambda a, b: a >= b, "<=": lambda a, b: a <= b, ">": lambda a, b: a > b,
        "<": lambda a, b: a < b, "==": lambda a, b: a == b}


def _check_observation(ctx: EvalContext, chk: dict) -> tuple[Status, str, list[EvidenceRef]]:
    obs = [o for o in ctx.fetch("Observation") if chk["code"] in _codes(o.get("code"))]
    obs = [o for o in obs if ctx.within(_d(o.get("effectiveDateTime")), chk.get("within_days"))]
    obs.sort(key=lambda o: o.get("effectiveDateTime", ""), reverse=True)
    for o in obs:
        val = (o.get("valueQuantity") or {}).get("value")
        if val is None:
            continue
        when = _d(o.get("effectiveDateTime"))
        unit = (o.get("valueQuantity") or {}).get("unit", "")
        ref = ctx.ref(o, f"{_display(o.get('code'))} = {val} {unit}".strip(), when)
        ok = _CMP[chk["comparator"]](float(val), float(chk["value"]))
        verdict = "meets" if ok else "does not meet"
        return (Status.MET if ok else Status.NOT_MET,
                f"Most recent result {val} {unit} {verdict} threshold {chk['comparator']} {chk['value']}.", [ref])
    return Status.UNKNOWN, "No qualifying result in the required window.", []


def _med_days(m: dict) -> tuple[date | None, int | None]:
    period = m.get("effectivePeriod")
    if period:
        start, end = _d(period.get("start")), _d(period.get("end"))
        if start and end:
            return start, (end - start).days
    dr = m.get("dispenseRequest") or {}
    supply = (dr.get("expectedSupplyDuration") or {}).get("value")
    if supply:
        fills = 1 + int(dr.get("numberOfRepeatsAllowed", 0))
        return _d(m.get("authoredOn")), int(supply) * fills
    return _d(m.get("authoredOn") or (period or {}).get("start")), None


def _check_medication_trial(ctx: EvalContext, chk: dict) -> tuple[Status, str, list[EvidenceRef]]:
    codes = set(chk.get("codes", []))
    names = [n.lower() for n in chk.get("names", [])]
    best: tuple[int, EvidenceRef] | None = None
    unknown_duration: EvidenceRef | None = None
    for rtype in ("MedicationStatement", "MedicationRequest"):
        for m in ctx.fetch(rtype):
            concept = m.get("medicationCodeableConcept")
            label = _display(concept).lower()
            if not (codes & set(_codes(concept)) or any(n in label for n in names)):
                continue
            start, days = _med_days(m)
            if days is None:
                unknown_duration = ctx.ref(m, f"{_display(concept)} (duration not recorded)", start)
                continue
            ref = ctx.ref(m, f"{_display(concept)} for {days} days", start)
            if best is None or days > best[0]:
                best = (days, ref)
    need = int(chk["min_days"])
    if best and best[0] >= need:
        return Status.MET, f"Documented trial of {best[0]} days (minimum {need}).", [best[1]]
    if best:
        return Status.NOT_MET, f"Longest documented trial is {best[0]} days; policy requires {need}.", [best[1]]
    if unknown_duration:
        return Status.UNKNOWN, "Therapy found but trial duration is not documented.", [unknown_duration]
    return Status.UNKNOWN, "No documented trial of the required therapy.", []


def _check_document(ctx: EvalContext, chk: dict, description: str) -> tuple[Status, str, list[EvidenceRef]]:
    docs = [d for d in ctx.fetch("DocumentReference") if ctx.within(_d(d.get("date")), chk.get("within_days"))]
    docs.sort(key=lambda d: d.get("date", ""), reverse=True)
    for doc in docs:
        text = note_text(doc)
        if not text:
            continue
        for ex in ctx.extractors:
            f = ex.find(text, description, chk["keywords"])
            if f.found:
                ref = ctx.ref(doc, _display(doc.get("type")), _d(doc.get("date")),
                              excerpt=f.excerpt, extractor=f.extractor)
                return Status.MET, "Documented in clinical note.", [ref]
    window = f" within {chk['within_days']} days" if chk.get("within_days") else ""
    return Status.UNKNOWN, f"Not found in {len(docs)} clinical note(s){window}.", []


def _check_no_procedure(ctx: EvalContext, chk: dict) -> tuple[Status, str, list[EvidenceRef]]:
    codes = set(chk["codes"])
    for p in ctx.fetch("Procedure"):
        if not codes & set(_codes(p.get("code"))):
            continue
        when = _d(p.get("performedDateTime") or (p.get("performedPeriod") or {}).get("start"))
        if ctx.within(when, chk["within_days"]):
            ref = ctx.ref(p, f"{_display(p.get('code'))} performed", when)
            return Status.NOT_MET, f"Same study already performed within {chk['within_days']} days.", [ref]
    return Status.MET, f"No duplicate study within {chk['within_days']} days in available sources.", []


def _check_age(ctx: EvalContext, chk: dict) -> tuple[Status, str, list[EvidenceRef]]:
    pts = ctx.fetch("Patient")
    born = _d(pts[0].get("birthDate")) if pts else None
    if not born:
        return Status.UNKNOWN, "Date of birth unavailable.", []
    age = ctx.as_of.year - born.year - ((ctx.as_of.month, ctx.as_of.day) < (born.month, born.day))
    ok = chk.get("min", 0) <= age <= chk.get("max", 200)
    ref = ctx.ref(pts[0], f"Age {age}", born)
    return (Status.MET if ok else Status.NOT_MET), f"Patient age {age}.", [ref]


def _apply_attestation(ctx: EvalContext, att: Attestation, status: Status, reason: str,
                       ev: list[EvidenceRef]) -> tuple[Status, str, list[EvidenceRef]]:
    rtype, _, rid = att.reference.partition("/")
    res = {"resourceType": rtype or "QuestionnaireResponse", "id": rid or "unknown",
           "meta": {"versionId": att.version}}
    summary = "Provider attestation: " + ("criterion met" if att.value else "criterion not met")
    ref = ctx.ref(res, summary, ctx.as_of, excerpt=att.text or None, extractor="attestation")
    if att.value:
        return Status.MET, f"Met by provider attestation (data alone: {status.value}). {reason}", ev + [ref]
    if status == Status.UNKNOWN:
        return Status.NOT_MET, "Provider attested the criterion is not met.", ev + [ref]
    return status, reason, ev + [ref]


def attested_only(result: CriterionResult) -> list[CriterionResult]:
    """Leaves that are MET solely because of a provider attestation."""
    if not result.children:
        return [result] if result.status == Status.MET and any(
            e.extractor == "attestation" for e in result.evidence) else []
    return [x for k in result.children for x in attested_only(k)]


# ---------------------------------------------------------------- tree walk

def evaluate(node: dict[str, Any], ctx: EvalContext) -> CriterionResult:
    base = dict(id=node["id"], description=node.get("description", node["id"]),
                citation=node.get("citation", ""))
    if "check" in node:
        chk = node["check"]
        t = chk["type"]
        if t == "condition":
            status, reason, ev = _check_condition(ctx, chk)
        elif t == "observation":
            status, reason, ev = _check_observation(ctx, chk)
        elif t == "medication_trial":
            status, reason, ev = _check_medication_trial(ctx, chk)
        elif t == "document":
            status, reason, ev = _check_document(ctx, chk, base["description"])
        elif t == "no_procedure":
            status, reason, ev = _check_no_procedure(ctx, chk)
        elif t == "age":
            status, reason, ev = _check_age(ctx, chk)
        else:  # validated at load time
            raise ValueError(t)
        att = ctx.attestations.get(node["id"])
        if att is not None and status != Status.MET:
            status, reason, ev = _apply_attestation(ctx, att, status, reason, ev)
        hint = node.get("hint") if status != Status.MET else None
        return CriterionResult(**base, status=status, reason=reason, evidence=ev, requirement_hint=hint)

    if "not" in node:
        child = evaluate(node["not"], ctx)
        flip = {Status.MET: Status.NOT_MET, Status.NOT_MET: Status.MET, Status.UNKNOWN: Status.UNKNOWN}
        return CriterionResult(**base, status=flip[child.status], reason="Negation of child.", children=[child])

    mode = "all_of" if "all_of" in node else "any_of"
    kids = [evaluate(c, ctx) for c in node[mode]]
    states = {k.status for k in kids}
    if mode == "all_of":
        status = Status.NOT_MET if Status.NOT_MET in states else Status.UNKNOWN if Status.UNKNOWN in states else Status.MET
        reason = f"{sum(k.status == Status.MET for k in kids)} of {len(kids)} required criteria met."
    else:
        status = Status.MET if Status.MET in states else Status.UNKNOWN if Status.UNKNOWN in states else Status.NOT_MET
        reason = "At least one pathway met." if status == Status.MET else "No pathway met yet."
    return CriterionResult(**base, status=status, reason=reason, children=kids)


def open_items(result: CriterionResult, status: Status) -> list[CriterionResult]:
    """Leaves with `status` that actually block the overall outcome."""
    if result.status == Status.MET:
        return []
    if not result.children:
        return [result] if result.status == status else []
    out: list[CriterionResult] = []
    for c in result.children:
        out.extend(open_items(c, status))
    return out
