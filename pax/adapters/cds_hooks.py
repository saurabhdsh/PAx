"""CDS Hooks / Da Vinci CRD adapter (pure functions, no web framework).

Host it inside whatever service the payer already runs for CRD. The adapter
turns an `order-select` / `order-sign` hook request into PAx requests, uses the
hook's prefetch as evidence, and returns CDS cards plus Da Vinci
coverage-information so the EHR can drive DTR/PAS next.
"""
from __future__ import annotations

from typing import Any

from ..engine import Engine
from ..models import ActionCode, Decision, PARequest, Perspective, Requirement
from ..sources import InMemorySource

COVERAGE_INFO_URL = "http://hl7.org/fhir/us/davinci-crd/StructureDefinition/ext-coverage-information"

ORDER_TYPES = {"ServiceRequest", "DeviceRequest", "MedicationRequest"}


def requests_from_hook(hook: dict[str, Any], payer_id: str) -> list[tuple[dict, PARequest]]:
    ctx = hook.get("context", {})
    patient_id = ctx.get("patientId", "")
    out = []
    for entry in (ctx.get("draftOrders") or {}).get("entry", []):
        order = entry.get("resource", {})
        if order.get("resourceType") not in ORDER_TYPES:
            continue
        for coding in (order.get("code") or {}).get("coding", []):
            out.append((order, PARequest(patient_id, coding.get("code", ""), payer_id, Perspective.PROVIDER)))
            break
    return out


def _card(d: Decision) -> dict[str, Any]:
    indicator = {ActionCode.PROCEED_NO_PA: "info", ActionCode.SUBMIT_REQUEST: "info",
                 ActionCode.GATHER_DOCUMENTATION: "warning", ActionCode.REVIEW_CLINICAL_FIT: "warning",
                 ActionCode.VERIFY_COVERAGE_RULES: "info", ActionCode.VERIFY_ELIGIBILITY: "warning"}.get(d.next_action.code, "info")
    detail = d.next_action.summary
    if d.next_action.items:
        detail += "\n\n" + "\n".join(f"- {i}" for i in d.next_action.items)
    return {
        "uuid": d.decision_id,
        "summary": f"PA {d.requirement.value.replace('_', ' ').lower()}: {d.policy_title or d.request.service_code}"[:140],
        "indicator": indicator,
        "detail": detail,
        "source": {"label": "PAx Prior Authorization Intelligence Runtime"},
    }


def _coverage_info(d: Decision) -> dict[str, Any]:
    pa_needed = {Requirement.REQUIRED: "auth-needed", Requirement.NOT_REQUIRED: "no-auth",
                 Requirement.UNKNOWN: "conditional"}[d.requirement]
    ext = [{"url": "covered", "valueCode": "covered" if d.requirement != Requirement.UNKNOWN else "conditional"},
           {"url": "pa-needed", "valueCode": pa_needed},
           {"url": "coverage-assertion-id", "valueString": d.fingerprint[:32]}]
    if d.missing:
        ext.append({"url": "doc-needed", "valueCode": "clinical"})
    return {"url": COVERAGE_INFO_URL, "extension": ext}


def handle_hook(engine: Engine, hook: dict[str, Any], payer_id: str) -> dict[str, Any]:
    evidence = InMemorySource()
    for res in (hook.get("prefetch") or {}).values():
        if isinstance(res, dict):
            evidence.add_bundle(res)
    sources = [evidence] + engine.sources

    cards, actions = [], []
    for order, req in requests_from_hook(hook, payer_id):
        d = engine.check(req, sources=sources)
        cards.append(_card(d))
        annotated = dict(order)
        annotated["extension"] = list(order.get("extension", [])) + [_coverage_info(d)]
        actions.append({"type": "update", "description": "Annotate order with coverage information",
                        "resource": annotated})
    return {"cards": cards, "systemActions": actions}
