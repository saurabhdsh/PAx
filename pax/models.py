"""Core data contracts for the PAx inference runtime.

Everything the engine accepts or returns is a plain dataclass that serialises to
JSON, so hosts (payer adjudication systems, EHR workflows, agents) can consume
results without depending on any PAx UI or service.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any


class Perspective(str, Enum):
    PROVIDER = "provider"
    PAYER = "payer"


class Requirement(str, Enum):
    REQUIRED = "REQUIRED"
    NOT_REQUIRED = "NOT_REQUIRED"
    UNKNOWN = "UNKNOWN"  # no policy covers this payer/service combination


class Status(str, Enum):
    """Tri-state (Kleene) result for every criterion."""

    MET = "MET"
    NOT_MET = "NOT_MET"
    UNKNOWN = "UNKNOWN"  # evidence missing or inconclusive


class ActionCode(str, Enum):
    # Provider-side actions
    PROCEED_NO_PA = "PROCEED_NO_PA"
    SUBMIT_REQUEST = "SUBMIT_REQUEST"
    GATHER_DOCUMENTATION = "GATHER_DOCUMENTATION"
    REVIEW_CLINICAL_FIT = "REVIEW_CLINICAL_FIT"
    VERIFY_COVERAGE_RULES = "VERIFY_COVERAGE_RULES"
    # Payer-side actions (PAx never auto-denies)
    APPROVE_ELIGIBLE = "APPROVE_ELIGIBLE"
    PEND_FOR_INFORMATION = "PEND_FOR_INFORMATION"
    ROUTE_TO_CLINICAL_REVIEW = "ROUTE_TO_CLINICAL_REVIEW"
    NO_PA_ON_FILE = "NO_PA_ON_FILE"
    # Either side: member coverage is not active / not verifiable on the service date
    VERIFY_ELIGIBILITY = "VERIFY_ELIGIBILITY"


@dataclass
class PARequest:
    patient_id: str
    service_code: str  # CPT / HCPCS
    payer_id: str
    perspective: Perspective = Perspective.PROVIDER
    plan_id: str | None = None
    diagnosis_codes: list[str] = field(default_factory=list)  # ICD-10-CM hints
    service_date: str | None = None  # ISO date; defaults to today
    context: dict[str, Any] = field(default_factory=dict)


@dataclass
class EvidenceRef:
    """A pointer to the exact source fact a criterion relied on."""

    resource_type: str
    resource_id: str
    summary: str
    date: str | None = None
    excerpt: str | None = None  # span of text when extracted from a note
    extractor: str = "structured"  # structured | keyword | llm:<model>


@dataclass
class Attestation:
    """A provider's answer to a criterion question (e.g. from a DTR QuestionnaireResponse).

    It is evidence, labelled as attestation; it never silently replaces data. Data
    that already MET a criterion wins, and an attested-only "met" is routed to a
    clinician on the payer side unless the policy accepts attestation for auto-approval.
    """
    criterion_id: str
    value: bool
    text: str = ""
    reference: str = "QuestionnaireResponse/unknown"  # ResourceType/id
    version: str = "0"


@dataclass
class CriterionResult:
    id: str
    description: str
    citation: str
    status: Status
    reason: str
    evidence: list[EvidenceRef] = field(default_factory=list)
    children: list["CriterionResult"] = field(default_factory=list)
    requirement_hint: str | None = None  # what would satisfy it, if not met


@dataclass
class NextAction:
    code: ActionCode
    summary: str
    items: list[str] = field(default_factory=list)


@dataclass
class Decision:
    decision_id: str
    request: PARequest
    requirement: Requirement
    determination: Status  # overall criteria outcome
    next_action: NextAction
    policy_id: str | None
    policy_version: str | None
    policy_title: str | None
    criteria: CriterionResult | None
    missing: list[str]
    fingerprint: str  # sha256 over request + policy version + evidence ids
    engine_version: str
    evaluated_at: str
    eligibility: dict[str, Any] | None = None  # set when the engine has an eligibility checker

    def to_dict(self) -> dict[str, Any]:
        return _jsonable(asdict(self))


def _jsonable(obj: Any) -> Any:
    if isinstance(obj, Enum):
        return obj.value
    if isinstance(obj, dict):
        return {k: _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_jsonable(v) for v in obj]
    return obj
