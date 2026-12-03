"""The PAx runtime: Understand policy -> Assemble evidence -> Infer next action -> Explain.

Embed it in-process:

    from pax import Engine, PARequest
    engine = Engine.from_paths(policies="policies/", data="fhir/")
    decision = engine.check(PARequest("12345", "70553", "ACME"))
"""
from __future__ import annotations

import hashlib
import json
import uuid
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Iterable

from . import __version__
from .evaluator import EvalContext, attested_only, evaluate, open_items
from .extractors import KeywordExtractor, NoteExtractor
from .inference import infer
from .models import ActionCode, Attestation, Decision, NextAction, PARequest, Perspective, Requirement, Status
from .policy import PolicyRegistry
from .sources import DataSource, FhirBundleSource


class Engine:
    def __init__(self, policies: PolicyRegistry, sources: Iterable[DataSource] = (),
                 extractors: Iterable[NoteExtractor] | None = None,
                 audit_sink=None, eligibility=None):
        self.policies = policies
        self.eligibility = eligibility  # EligibilityChecker | None (see pax.payer_data)
        self.sources = list(sources)
        self.extractors = list(extractors) if extractors is not None else [KeywordExtractor()]
        self.audit_sink = audit_sink  # callable(dict) -> None, e.g. append to an immutable log

    @classmethod
    def from_paths(cls, policies: str | Path, data: str | Path | None = None, **kw) -> "Engine":
        sources = [FhirBundleSource(data)] if data else []
        return cls(PolicyRegistry.from_path(policies), sources, **kw)

    # ------------------------------------------------------------------ API
    def requires_pa(self, payer_id: str, service_code: str) -> Requirement:
        """Cheap, data-free check (the CRD question). Safe to call on every order."""
        pack = self.policies.lookup(payer_id, service_code)
        if pack:
            return Requirement.REQUIRED if pack.pa_required else Requirement.NOT_REQUIRED
        return Requirement.NOT_REQUIRED if self.policies.knows_payer(payer_id) else Requirement.UNKNOWN

    def check(self, request: PARequest, sources: Iterable[DataSource] | None = None,
              attestations: Iterable[Attestation] | None = None) -> Decision:
        if isinstance(request.perspective, str):
            request.perspective = Perspective(request.perspective)
        as_of = date.fromisoformat(request.service_date) if request.service_date else date.today()
        pack = self.policies.lookup(request.payer_id, request.service_code)
        requirement = self.requires_pa(request.payer_id, request.service_code)

        criteria = None
        ctx = EvalContext(request.patient_id, as_of, list(sources) if sources is not None else self.sources,
                          self.extractors, attestations={a.criterion_id: a for a in attestations or []})
        if pack and requirement == Requirement.REQUIRED:
            criteria = evaluate(pack.criteria, ctx)
            determination = criteria.status
        else:
            determination = Status.MET  # nothing to satisfy

        action = infer(request.perspective, requirement, criteria, pack)
        if (criteria is not None and request.perspective == Perspective.PAYER
                and action.code == ActionCode.APPROVE_ELIGIBLE
                and not pack.raw.get("auto_approve_on_attestation", False)):
            attested = attested_only(criteria)
            if attested:
                action = NextAction(ActionCode.ROUTE_TO_CLINICAL_REVIEW,
                                    "All criteria met, some only by provider attestation. A clinician should "
                                    "verify the attested items before approval.",
                                    [f"{c.description} [{c.citation}] (attested)" for c in attested])

        elig = None
        if self.eligibility is not None and requirement != Requirement.UNKNOWN:
            elig = self.eligibility.check(request.patient_id, request.payer_id, as_of)
            action = _apply_eligibility(action, elig, request.perspective)
        missing = [c.description for c in open_items(criteria, Status.UNKNOWN)] if criteria else []

        fp_src = {
            "patient": request.patient_id, "service": request.service_code, "payer": request.payer_id.upper(),
            "as_of": as_of.isoformat(), "policy": f"{pack.policy_id}@{pack.version}#{pack.digest}" if pack else None,
            "evidence": sorted(ctx.touched), "engine": __version__,
        }
        if elig is not None:  # only when configured, so fingerprints without eligibility are unchanged
            fp_src["eligibility"] = [elig.status.value, elig.reference]
        fingerprint = hashlib.sha256(json.dumps(fp_src, sort_keys=True).encode()).hexdigest()

        decision = Decision(
            decision_id=f"pax-{uuid.uuid4().hex[:12]}",
            request=request,
            requirement=requirement,
            determination=determination,
            next_action=action,
            policy_id=pack.policy_id if pack else None,
            policy_version=pack.version if pack else None,
            policy_title=pack.title if pack else None,
            criteria=criteria,
            missing=missing,
            fingerprint=fingerprint,
            engine_version=__version__,
            evaluated_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            eligibility=elig.to_dict() if elig is not None else None,
        )
        if self.audit_sink:
            self.audit_sink(decision.to_dict())
        return decision


def _apply_eligibility(action: NextAction, elig, perspective: Perspective) -> NextAction:
    """Coverage gates the action; it never turns into a denial.

    INACTIVE  -> VERIFY_ELIGIBILITY on both sides.
    UNKNOWN   -> the payer side never auto-approves unverified coverage.
    """
    from .payer_data import CoverageStatus
    if elig.status == CoverageStatus.INACTIVE:
        return NextAction(ActionCode.VERIFY_ELIGIBILITY,
                          f"Member coverage is not active for the service date. {elig.reason} "
                          "Verify eligibility before proceeding.", list(action.items))
    if (elig.status == CoverageStatus.UNKNOWN and perspective == Perspective.PAYER
            and action.code == ActionCode.APPROVE_ELIGIBLE):
        return NextAction(ActionCode.VERIFY_ELIGIBILITY,
                          f"All criteria met, but coverage could not be verified ({elig.reason}). "
                          "Verify eligibility before approval.", list(action.items))
    return action
