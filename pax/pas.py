"""Da Vinci PAS (Prior Authorization Support) and the shared submission pipeline.

    provider EHR --Claim/$submit (FHIR Bundle)--> parse_pas_bundle --> Submission
    clearinghouse --X12 278--> pax.x12.parse_278 ------------------> Submission
                                                                         |
                                       process_submission (engine + CaseStore)
                                                                         |
                    claim_response_bundle (FHIR)  /  pax.x12.build_278_response

Guardrails carried through from the engine:
  * PAx never issues a denial. Its outcomes are certify (only when the payer
    enables auto-certification and the policy allows it), pend, or route to a
    human reviewer. Denials come only from `CaseStore.record_determination`.
  * A resubmission with the same Claim identifier while the case is open is
    re-evaluated (this is how the provider answers a request for information).

Review action codes follow X12 306 as used by PAS. Align profile URLs with
the PAS IG version your trading partners certify against.
"""
from __future__ import annotations

import copy
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from . import cases as C
from .dtr import attestations_from_response, davinci_version
from .engine import Engine
from .models import ActionCode, Attestation, Decision, PARequest, Perspective, Requirement
from .sources import InMemorySource

X12_306 = "https://codesystem.x12.org/005010/306"
PAS = "http://hl7.org/fhir/us/davinci-pas/StructureDefinition"
PROFILE_RESPONSE_BUNDLE = f"{PAS}/profile-pas-response-bundle"
PROFILE_CLAIMRESPONSE = f"{PAS}/profile-claimresponse"
PROFILE_INQUIRY_BUNDLE = f"{PAS}/profile-pas-inquiry-response-bundle"
PROFILE_INQUIRY_CLAIMRESPONSE = f"{PAS}/profile-claiminquiryresponse"
PROFILE_COMMREQ = f"{PAS}/profile-communicationrequest"
SERVICE_LINE_NUMBER = f"{PAS}/extension-serviceLineNumber"
# Default LOINC attachment type requested per criterion check type (a policy leaf can set "loinc").
DEFAULT_LOINC = {"document": "11506-3", "condition": "11506-3", "medication_trial": "11506-3",
                 "observation": "11502-2", "no_procedure": "18748-4", "age": "11506-3"}


def _narrative(paragraphs: list[str]) -> dict[str, str]:
    """Minimal generated XHTML narrative so EHR users see a readable summary."""
    from html import escape
    body = "".join(f"<p>{escape(p)}</p>" for p in paragraphs if p)
    return {"status": "generated", "div": f'<div xmlns="http://www.w3.org/1999/xhtml">{body}</div>'}


def fhir_base() -> str:
    """Base for RESTful fullUrls in PAx response bundles (PAX_PUBLIC_BASE_URL + /fhir)."""
    import os
    return (os.environ.get("PAX_PUBLIC_BASE_URL") or "http://pax.local").rstrip("/") + "/fhir"


def _full_url(resource: dict[str, Any]) -> str:
    return f"{fhir_base()}/{resource['resourceType']}/{resource['id']}"


def _leaf_nodes(node: dict[str, Any], out: dict[str, dict]) -> dict[str, dict]:
    if "check" in node:
        out[node["id"]] = node
    for k in node.get("all_of", []) + node.get("any_of", []) + ([node["not"]] if "not" in node else []):
        _leaf_nodes(k, out)
    return out


def _document_requests(engine: Engine, d: Decision) -> list[dict[str, str]]:
    """What to ask the provider for: one entry per criterion that lacks evidence."""
    from .evaluator import open_items
    from .models import Status
    if d.criteria is None:
        return []
    pack = engine.policies.lookup(d.request.payer_id, d.request.service_code)
    nodes = _leaf_nodes(pack.criteria, {}) if pack else {}
    out = []
    for c in open_items(d.criteria, Status.UNKNOWN):
        if c.children:
            continue
        node = nodes.get(c.id, {})
        loinc = node.get("loinc") or node.get("check", {}).get("loinc") or \
            DEFAULT_LOINC.get(node.get("check", {}).get("type"), "11506-3")
        hint = f" ({c.requirement_hint})" if c.requirement_hint else ""
        out.append({"criterion": c.id, "loinc": loinc, "text": f"{c.description}{hint} [{c.citation}]"})
    return out
REVIEW_ACTION = "http://hl7.org/fhir/us/davinci-pas/StructureDefinition/extension-reviewAction"
REVIEW_ACTION_CODE = "http://hl7.org/fhir/us/davinci-pas/StructureDefinition/extension-reviewActionCode"
X12_TEXT = {"A1": "Certified in total", "A2": "Certified - partial", "A3": "Not certified", "A4": "Pended",
            "A6": "Modified", "C": "Cancelled", "CT": "Contact payer", "NA": "No action required"}
FINAL_CODE = {C.APPROVED: "A1", C.PARTIAL: "A2", C.DENIED: "A3", C.CANCELLED: "C", C.NOT_REQUIRED: "NA"}
_STATUS_RANK = [C.PENDED_ELIGIBILITY, C.PENDED_INFO, C.IN_REVIEW, C.APPROVED, C.NOT_REQUIRED]


class PasError(ValueError):
    pass


@dataclass
class ServiceLine:
    sequence: int
    code: str
    service_date: str | None = None
    description: str = ""
    cancelled: bool = False  # certificationType 3 on this line


@dataclass
class Submission:
    source: str                    # pas | x12 | api
    external_id: str | None
    patient_id: str                # payer member id
    payer_id: str
    priority: str = C.STANDARD
    items: list[ServiceLine] = field(default_factory=list)
    diagnosis_codes: list[str] = field(default_factory=list)
    evidence: InMemorySource | None = None
    attestations: list[Attestation] = field(default_factory=list)
    raw: Any = None
    meta: dict[str, Any] = field(default_factory=dict)  # echo-back data for responses
    related: list[str] = field(default_factory=list)    # identifiers / claim ids of prior requests (updates)
    cancel: bool = False                                 # every line cancelled (certificationType 3)


CERT_TYPE = "http://hl7.org/fhir/us/davinci-pas/StructureDefinition/extension-certificationType"


def apply_payer_aliases(sub: Submission, aliases: dict[str, str] | None) -> Submission:
    """Map the insurer identifier on the wire (e.g. an NPI or payer id) to the PAx payer id."""
    if aliases:
        sub.payer_id = aliases.get(sub.payer_id, aliases.get(sub.payer_id.upper(), sub.payer_id)).upper()
    return sub

# ===================================================================== parsing
def _index_bundle(bundle: dict[str, Any]) -> tuple[list[dict], dict[str, dict]]:
    if bundle.get("resourceType") != "Bundle":
        raise PasError("expected a FHIR Bundle")
    resources, idx = [], {}
    for e in bundle.get("entry") or []:
        r = e.get("resource")
        if not isinstance(r, dict):
            continue
        resources.append(r)
        if e.get("fullUrl"):
            idx[e["fullUrl"]] = r
        if r.get("id"):
            idx[f"{r.get('resourceType')}/{r['id']}"] = r
    return resources, idx


def _resolve(idx: dict[str, dict], ref: dict | None) -> dict | None:
    if not ref or not ref.get("reference"):
        return None
    ref_s = ref["reference"]
    return idx.get(ref_s) or idx.get("/".join(ref_s.split("/")[-2:]))


def _first_code(concept: dict | None) -> str:
    return next((c.get("code") for c in (concept or {}).get("coding", []) if c.get("code")), "")


def _rekey(resources: list[dict], old_ids: set[str], member_id: str) -> InMemorySource:
    """Point the bundle's evidence at the payer member id so it joins the payer's own data."""
    src = InMemorySource()
    for r in resources:
        if r.get("resourceType") == "Claim":
            continue
        r = copy.deepcopy(r)
        if r.get("resourceType") == "Patient" and r.get("id") in old_ids:
            r["id"] = member_id
        for key in ("subject", "patient", "beneficiary"):
            ref = (r.get(key) or {}).get("reference", "")
            if ref and ref.split("/")[-1] in old_ids:
                r[key] = dict(r[key], reference=f"Patient/{member_id}")
        src._res.append(r)
    return src


def parse_pas_bundle(bundle: dict[str, Any]) -> Submission:
    resources, idx = _index_bundle(bundle)
    claim = next((r for r in resources if r.get("resourceType") == "Claim"), None)
    if claim is None:
        raise PasError("bundle has no Claim")
    if claim.get("use") not in (None, "preauthorization"):
        raise PasError("Claim.use must be 'preauthorization'")
    patient = _resolve(idx, claim.get("patient"))
    if patient is None:
        raise PasError("Claim.patient must reference a Patient in the bundle")
    coverage = _resolve(idx, ((claim.get("insurance") or [{}])[0]).get("coverage"))
    insurer = _resolve(idx, claim.get("insurer"))

    member = (coverage or {}).get("subscriberId") or next(
        (i.get("value") for i in patient.get("identifier", [])
         if _first_code(i.get("type")) == "MB" and i.get("value")), None) or patient.get("id")
    payer = None
    for org in [insurer] + [_resolve(idx, p) for p in (coverage or {}).get("payor", [])]:
        if org:
            payer = next((i.get("value") for i in org.get("identifier", []) if i.get("value")), None) or org.get("name")
            if payer:
                break
    payer = payer or (claim.get("insurer") or {}).get("display")
    if not payer:
        raise PasError("cannot determine the payer (Claim.insurer / Coverage.payor)")

    items = []
    for i, it in enumerate(claim.get("item") or [], 1):
        code = _first_code(it.get("productOrService"))
        if not code:
            raise PasError(f"Claim.item[{i}] has no productOrService code")
        when = it.get("servicedDate") or (it.get("servicedPeriod") or {}).get("start")
        items.append(ServiceLine(int(it.get("sequence", i)), code, when[:10] if when else None,
                                 next((c.get("display", "") for c in it["productOrService"].get("coding", [])), ""),
                                 cancelled=any(e.get("url") == CERT_TYPE and _first_code(e.get("valueCodeableConcept")) == "3"
                                               for e in it.get("extension") or [])))
    if not items:
        raise PasError("Claim has no items")

    attestations = [a for r in resources if r.get("resourceType") == "QuestionnaireResponse"
                    for a in attestations_from_response(r)]
    ident = next((i.get("value") for i in claim.get("identifier", []) if i.get("value")), None) or claim.get("id")
    return Submission(
        related=[v for rel in claim.get("related") or [] for v in (
            ((rel.get("claim") or {}).get("identifier") or {}).get("value"),
            ((rel.get("claim") or {}).get("reference") or "").split("/")[-1] or None) if v],
        cancel=all(i.cancelled for i in items),
        source="pas", external_id=ident, patient_id=str(member), payer_id=str(payer).upper(),
        priority=C.EXPEDITED if _first_code(claim.get("priority")) in ("stat", "urgent") else C.STANDARD,
        items=items,
        diagnosis_codes=[_first_code(d.get("diagnosisCodeableConcept")) for d in claim.get("diagnosis") or []
                         if _first_code(d.get("diagnosisCodeableConcept"))],
        evidence=_rekey(resources, {patient.get("id")}, str(member)), attestations=attestations, raw=bundle,
        meta={"claim_identifier": claim.get("identifier"), "claim_id": claim.get("id"), "type": claim.get("type"),
              "insurer": claim.get("insurer"), "provider": claim.get("provider"),
              "patient_ref": claim.get("patient"), "patient": patient, "insurer_resource": insurer})


# ===================================================================== processing
def _item_outcome(d: Decision, auto_certify: bool) -> tuple[str, str, str]:
    """PAx payer action -> (case status, X12 306 code, message). Never A3."""
    code = d.next_action.code
    if code == ActionCode.APPROVE_ELIGIBLE:
        if auto_certify:
            return C.APPROVED, "A1", "Certified: all policy criteria met with cited evidence."
        return C.IN_REVIEW, "A4", "Criteria met; pending clinician sign-off."
    if code == ActionCode.PEND_FOR_INFORMATION:
        return C.PENDED_INFO, "A4", "Additional documentation required."
    if code == ActionCode.VERIFY_ELIGIBILITY:
        return C.PENDED_ELIGIBILITY, "A4", "Member eligibility could not be verified for the service date."
    if code == ActionCode.NO_PA_ON_FILE and d.requirement == Requirement.NOT_REQUIRED:
        return C.NOT_REQUIRED, "NA", "Prior authorization is not required for this service."
    if code == ActionCode.NO_PA_ON_FILE:
        return C.IN_REVIEW, "A4", "No automated policy on file; routed for manual review."
    return C.IN_REVIEW, "A4", "Under clinical review."


def process_submission(engine: Engine, store: C.CaseStore, sub: Submission, *, auto_certify: bool = False,
                       actor: str = "pax") -> tuple[dict[str, Any], list[Decision]]:
    existing = store.find(sub.payer_id, sub.external_id)
    for ref in ([] if existing else sub.related):  # an update points at the prior request
        existing = store.find(sub.payer_id, ref) or store.find_by_claim_id(sub.payer_id, ref)
        if existing:
            break
    if existing and existing["status"] in C.FINAL:
        return existing, []  # decided: return the standing answer, never re-decide
    if sub.cancel:
        if not existing:
            raise C.CaseError("cancellation does not match an open prior authorization request")
        return store.cancel_by_requester(existing["case_id"], actor), []

    sources = ([sub.evidence] + engine.sources) if sub.evidence is not None else None
    decisions, lines = [], []
    for line in sub.items:
        if line.cancelled:
            lines.append({"sequence": line.sequence, "code": line.code, "service_date": line.service_date,
                          "description": line.description, "status": C.CANCELLED, "x12": "C",
                          "message": "Cancelled by the requester.", "pax_action": "CANCELLED", "decision_id": None,
                          "missing": [], "items": [], "policy": None, "requests": []})
            continue
        d = engine.check(PARequest(sub.patient_id, line.code, sub.payer_id, Perspective.PAYER,
                                   diagnosis_codes=sub.diagnosis_codes, service_date=line.service_date,
                                   context={"source": sub.source, "external_id": sub.external_id,
                                            "item": line.sequence, "actor": actor}),
                         sources=sources, attestations=sub.attestations)
        status, x12, msg = _item_outcome(d, auto_certify)
        decisions.append(d)
        lines.append({"sequence": line.sequence, "code": line.code, "service_date": line.service_date,
                      "description": line.description, "status": status, "x12": x12, "message": msg,
                      "pax_action": d.next_action.code.value, "decision_id": d.decision_id,
                      "missing": d.missing, "items": d.next_action.items, "policy": d.policy_id,
                      "requests": _document_requests(engine, d) if status == C.PENDED_INFO else []})

    statuses = {l["status"] for l in lines if l["status"] != C.CANCELLED}
    case_status = next(s for s in _STATUS_RANK if s in statuses)
    if case_status == C.NOT_REQUIRED and C.APPROVED in statuses:
        case_status = C.APPROVED
    missing = sorted({m for l in lines for m in l["missing"]})
    pax_action = ",".join(sorted({l["pax_action"] for l in lines}))
    decided_by = f"{actor}:auto-certify" if case_status == C.APPROVED else actor

    if existing:
        case = store.reevaluated(existing["case_id"], status=case_status, pax_action=pax_action, missing=missing,
                                 decision_ids=[d.decision_id for d in decisions], request_body=sub.raw,
                                 actor=decided_by)
    else:
        case = store.open_case(source=sub.source, patient_id=sub.patient_id, payer_id=sub.payer_id,
                               service_codes=[l.code for l in sub.items], priority=sub.priority, status=case_status,
                               pax_action=pax_action, missing=missing, decision_ids=[d.decision_id for d in decisions],
                               external_id=sub.external_id, request_body=sub.raw, actor=decided_by)
    if case_status == C.APPROVED and not case.get("auth_number"):
        store.set_auth_number(case["case_id"], "PA" + secrets.token_hex(5).upper())
    store.set_response(case["case_id"], {"lines": lines, "meta": _jsonable_meta(sub.meta), "source": sub.source})
    return store.get(case["case_id"]), decisions


def _jsonable_meta(meta: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in meta.items() if isinstance(v, (str, int, float, bool, list, dict, type(None)))}


def line_codes(case: dict[str, Any]) -> list[dict[str, Any]]:
    """Current per-line review action: the human determination wins once recorded."""
    ctx = case.get("response_body") or {}
    lines = [dict(l) for l in ctx.get("lines", [])]
    det = case.get("determination")
    if det and case["status"] in FINAL_CODE:
        for l in lines:
            if l["x12"] in ("NA", "C"):  # not-required and cancelled lines keep their answer
                continue
            l["x12"] = FINAL_CODE[case["status"]]
            l["message"] = det.get("reason_text") or X12_TEXT[l["x12"]]
            l["reason_code"] = det.get("reason_code")
    elif det:  # reviewer pended
        for l in lines:
            if l["x12"] not in ("NA", "C"):
                l["x12"], l["message"] = "A4", det.get("note") or "Pended by reviewer."
    return lines


# ===================================================================== FHIR response
def claim_response_bundle(case: dict[str, Any], inquiry: bool = False) -> dict[str, Any]:
    """PAS response Bundle for a case. `inquiry=True` uses the $inquire response profiles."""
    ctx = case.get("response_body") or {}
    meta = ctx.get("meta") or {}
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    lines = line_codes(case)
    final = case["status"] in FINAL_CODE
    cr_id = f"pax-{case['case_id']}"
    comm_reqs, entries = [], []

    items = []
    for l in lines:
        sub_ext = [{"url": REVIEW_ACTION_CODE,
                    "valueCodeableConcept": {"coding": [{"system": X12_306, "code": l["x12"],
                                                         "display": X12_TEXT[l["x12"]]}], "text": l["message"]}}]
        if case.get("auth_number") and l["x12"] in ("A1", "A2", "A6"):
            sub_ext.append({"url": "number", "valueString": case["auth_number"]})
        if l.get("reason_code"):
            sub_ext.append({"url": "reasonCode", "valueCodeableConcept": {"coding": [{"code": l["reason_code"]}]}})
        items.append({"itemSequence": l["sequence"],
                      "adjudication": [{"category": {"coding": [{
                          "system": "http://terminology.hl7.org/CodeSystem/adjudication", "code": "submitted"}]},
                          "extension": [{"url": REVIEW_ACTION, "extension": sub_ext}]}]})
        if not final and l["status"] == C.PENDED_INFO:
            for n, req in enumerate(l.get("requests") or [], 1):
                cid = f"pax-rfi-{case['case_id']}-{l['sequence']}-{n}"
                comm = {
                    "resourceType": "CommunicationRequest", "id": cid, "meta": {"profile": [PROFILE_COMMREQ]},
                    "identifier": [{"system": "urn:pax:rfi", "value": cid}],
                    "status": "active",
                    "subject": meta.get("patient_ref") or {"reference": f"Patient/{case['patient_id']}"},
                    "about": [{"reference": f"ClaimResponse/{cr_id}"}],
                    "payload": [{"contentString": req["loinc"]}],
                    "note": [{"text": f"Item {l['sequence']} ({l['code']}): {req['text']}"}],
                    "authoredOn": now,
                }
                comm["text"] = _narrative([f"Documentation requested for item {l['sequence']} ({l['code']}):",
                                           req["text"], f"LOINC attachment type {req['loinc']}"])
                if meta.get("insurer", {}).get("reference"):
                    comm["requester"] = meta["insurer"]
                if meta.get("provider", {}).get("reference"):
                    comm["recipient"] = [meta["provider"]]
                line_ext = [{"url": SERVICE_LINE_NUMBER, "valuePositiveInt": int(l["sequence"])}]
                if davinci_version() == "2.0":   # PAS 2.0.1: on the payload
                    comm["payload"][0]["extension"] = line_ext
                else:                            # PAS 2.2: on the CommunicationRequest
                    comm["extension"] = line_ext
                comm_reqs.append({"reference": f"CommunicationRequest/{cid}"})
                entries.append({"fullUrl": _full_url(comm), "resource": comm})

    response = {
        "resourceType": "ClaimResponse", "id": cr_id,
        "meta": {"profile": [PROFILE_INQUIRY_CLAIMRESPONSE if inquiry else PROFILE_CLAIMRESPONSE]},
        "status": "active",
        "type": meta.get("type") or {"coding": [{"system": "http://terminology.hl7.org/CodeSystem/claim-type",
                                                 "code": "professional"}]},
        "use": "preauthorization",
        "patient": meta.get("patient_ref") or {"reference": f"Patient/{case['patient_id']}"},
        "created": now,
        "insurer": meta.get("insurer") or {"display": case["payer_id"]},
        "requestor": meta.get("provider"),
        "request": {"identifier": (meta.get("claim_identifier") or [{"value": case.get("external_id")}])[0]},
        # PAS: the response is complete; pended items are signalled per item with review action A4.
        "outcome": "complete",
        "disposition": _disposition(case),
        "identifier": [{"system": "urn:pax:case", "value": case["case_id"]}],
        "item": items,
    }
    if case.get("auth_number") and case["status"] in (C.APPROVED, C.PARTIAL):
        response["preAuthRef"] = case["auth_number"]
    if comm_reqs:
        response["communicationRequest"] = comm_reqs
    response["text"] = _narrative(
        [f"Prior authorization {case['case_id']}: {response['disposition']}"]
        + [f"Item {l['sequence']} ({l['code']}): {X12_TEXT[l['x12']]} — {l['message']}" for l in lines]
        + ([f"Authorization number: {case['auth_number']}"] if response.get("preAuthRef") else []))
    response = {k: v for k, v in response.items() if v is not None}
    head = [{"fullUrl": _full_url(response), "resource": response}]
    for res in (meta.get("patient"), meta.get("insurer_resource")):
        if res and res.get("id"):
            head.append({"fullUrl": _full_url(res), "resource": res})
    return {"resourceType": "Bundle", "meta": {"profile": [PROFILE_INQUIRY_BUNDLE if inquiry else PROFILE_RESPONSE_BUNDLE]},
            "identifier": {"system": "urn:pax:response", "value": f"{case['case_id']}-{secrets.token_hex(4)}"},
            "type": "collection", "timestamp": now, "entry": head + entries}


def _disposition(case: dict[str, Any]) -> str:
    s = case["status"]
    if s == C.PENDED_INFO:
        return "Pended: additional documentation required: " + "; ".join(case.get("missing") or [])
    return {C.IN_REVIEW: "Pended: under review.", C.PENDED_ELIGIBILITY: "Pended: eligibility verification.",
            C.APPROVED: "Certified.", C.PARTIAL: "Partially certified.", C.DENIED: "Not certified.",
            C.CANCELLED: "Cancelled.", C.NOT_REQUIRED: "Prior authorization not required."}[s]


def operation_outcome(message: str, code: str = "invalid") -> dict[str, Any]:
    return {"resourceType": "OperationOutcome",
            "issue": [{"severity": "error", "code": code, "diagnostics": message}]}


def inquire_claim_identifier(bundle: dict[str, Any]) -> tuple[str | None, str | None]:
    """Claim/$inquire: returns (payer_id, claim identifier) from the inquiry bundle."""
    resources, idx = _index_bundle(bundle)
    claim = next((r for r in resources if r.get("resourceType") == "Claim"), None)
    if claim is None:
        raise PasError("inquiry bundle has no Claim")
    ident = next((i.get("value") for i in claim.get("identifier", []) if i.get("value")), None) or claim.get("id")
    insurer = _resolve(idx, claim.get("insurer")) or {}
    payer = next((i.get("value") for i in insurer.get("identifier", []) if i.get("value")), None) \
        or insurer.get("name") or (claim.get("insurer") or {}).get("display")
    return (payer.upper() if payer else None), ident


# ===================================================================== DTR package
def questionnaire_package(engine: Engine, params: dict[str, Any]) -> dict[str, Any]:
    """DTR $questionnaire-package: Parameters(coverage, order...) -> Parameters(PackageBundle...).

    Each bundle holds the Questionnaire for the order's policy plus a
    QuestionnaireResponse PAx prefilled from the evidence it can already see.
    """
    from .dtr import prefill, questionnaire_from_pack

    if params.get("resourceType") != "Parameters":
        raise PasError("expected a FHIR Parameters resource")
    coverage, orders = None, []
    for p in params.get("parameter") or []:
        r = p.get("resource") or {}
        if p.get("name") == "coverage":
            coverage = r
        elif p.get("name") == "order":
            orders.append(r)
    if coverage is None or not orders:
        raise PasError("parameters 'coverage' and at least one 'order' are required")
    member = coverage.get("subscriberId") or ((coverage.get("beneficiary") or {}).get("reference") or "").split("/")[-1]
    payer = next((x for p in coverage.get("payor") or []
                  for x in [(p.get("identifier") or {}).get("value"), p.get("display")] if x), None)
    if not (member and payer):
        raise PasError("Coverage needs subscriberId (or beneficiary) and payor")

    out = []
    for order in orders:
        code = _first_code(order.get("code"))
        pack = engine.policies.lookup(payer, code)
        if pack is None or not pack.pa_required:
            continue
        q = questionnaire_from_pack(pack)
        when = order.get("occurrenceDateTime") or (order.get("occurrencePeriod") or {}).get("start")
        d = engine.check(PARequest(member, code, payer, Perspective.PROVIDER,
                                   service_date=when[:10] if when else None, context={"source": "dtr"}))
        qr = prefill(d, q, {"reference": f"Coverage/{coverage['id']}"} if coverage.get("id")
                     else {"identifier": {"value": str(member)}, "display": f"Coverage for member {member}"},
                     {"reference": f"{order['resourceType']}/{order['id']}"} if order.get("id")
                     else {"display": f"{order.get('resourceType', 'Order')} for {code}"})
        out.append({"name": "packagebundle", "resource": {
            "resourceType": "Bundle", "type": "collection",
            "entry": [{"fullUrl": _full_url(q), "resource": q},
                      {"fullUrl": _full_url(qr), "resource": qr}]}})
    if not out:
        out.append({"name": "outcome", "resource": {"resourceType": "OperationOutcome", "issue": [
            {"severity": "information", "code": "informational",
             "diagnostics": "No documentation is required by PAx policies for these orders."}]}})
    return {"resourceType": "Parameters", "parameter": out}
