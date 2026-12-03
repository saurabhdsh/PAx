"""Next-action inference: one determination, two perspectives.

The same criteria outcome is translated into the action that matters to the
caller. Guardrail: the engine never emits a denial. Anything short of
"all criteria met" goes back to the provider for documentation or to a
licensed clinical reviewer on the payer side.
"""
from __future__ import annotations

from .evaluator import open_items
from .models import ActionCode, CriterionResult, NextAction, Perspective, Requirement, Status
from .policy import PolicyPack


def _item(c: CriterionResult) -> str:
    hint = f" ({c.requirement_hint})" if c.requirement_hint else ""
    return f"{c.description}{hint} [{c.citation}]"


def infer(perspective: Perspective, requirement: Requirement, criteria: CriterionResult | None,
          pack: PolicyPack | None) -> NextAction:
    provider = perspective == Perspective.PROVIDER

    if requirement == Requirement.UNKNOWN:
        return (NextAction(ActionCode.VERIFY_COVERAGE_RULES,
                           "No policy pack covers this payer and service. Check the payer's coverage requirements (CRD).")
                if provider else
                NextAction(ActionCode.NO_PA_ON_FILE, "No PA policy loaded for this service; follow standard intake."))

    if requirement == Requirement.NOT_REQUIRED:
        return (NextAction(ActionCode.PROCEED_NO_PA, "Prior authorization is not required for this service.")
                if provider else
                NextAction(ActionCode.NO_PA_ON_FILE, "Service does not require prior authorization under this plan."))

    assert criteria is not None
    missing = [_item(c) for c in open_items(criteria, Status.UNKNOWN)]
    unmet = [_item(c) for c in open_items(criteria, Status.NOT_MET)]

    if criteria.status == Status.MET:
        if provider:
            return NextAction(ActionCode.SUBMIT_REQUEST,
                              "All criteria are supported by evidence. Submit the request with the assembled evidence package.")
        if pack and pack.auto_approve_eligible:
            return NextAction(ActionCode.APPROVE_ELIGIBLE,
                              "All criteria met with cited evidence. Eligible for approval under the auto-approval policy.")
        return NextAction(ActionCode.ROUTE_TO_CLINICAL_REVIEW,
                          "All criteria met, but this policy requires clinician sign-off. Route with the evidence summary.")

    if criteria.status == Status.UNKNOWN:
        return (NextAction(ActionCode.GATHER_DOCUMENTATION,
                           "Prior authorization is required. Add the missing documentation before submitting.", missing)
                if provider else
                NextAction(ActionCode.PEND_FOR_INFORMATION,
                           "Request is incomplete. Pend and request the missing information from the provider.", missing))

    # NOT_MET: evidence contradicts at least one criterion
    return (NextAction(ActionCode.REVIEW_CLINICAL_FIT,
                       "Available evidence does not meet one or more criteria. Review alternatives or document medical necessity.",
                       unmet + missing)
            if provider else
            NextAction(ActionCode.ROUTE_TO_CLINICAL_REVIEW,
                       "Criteria not met on current evidence. Route to a licensed clinical reviewer; PAx does not issue denials.",
                       unmet + missing))
