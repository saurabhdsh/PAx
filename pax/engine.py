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
from .evaluator import EvalContext, evaluate, open_items
from .extractors import KeywordExtractor, NoteExtractor
from .inference import infer
from .models import Decision, PARequest, Perspective, Requirement, Status
from .policy import PolicyRegistry
from .sources import DataSource, FhirBundleSource


class Engine:
    def __init__(self, policies: PolicyRegistry, sources: Iterable[DataSource] = (),
                 extractors: Iterable[NoteExtractor] | None = None,
                 audit_sink=None):
        self.policies = policies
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

    def check(self, request: PARequest, sources: Iterable[DataSource] | None = None) -> Decision:
        if isinstance(request.perspective, str):
            request.perspective = Perspective(request.perspective)
        as_of = date.fromisoformat(request.service_date) if request.service_date else date.today()
        pack = self.policies.lookup(request.payer_id, request.service_code)
        requirement = self.requires_pa(request.payer_id, request.service_code)

        criteria = None
        ctx = EvalContext(request.patient_id, as_of, list(sources) if sources is not None else self.sources,
                          self.extractors)
        if pack and requirement == Requirement.REQUIRED:
            criteria = evaluate(pack.criteria, ctx)
            determination = criteria.status
        else:
            determination = Status.MET  # nothing to satisfy

        action = infer(request.perspective, requirement, criteria, pack)
        missing = [c.description for c in open_items(criteria, Status.UNKNOWN)] if criteria else []

        fp_src = {
            "patient": request.patient_id, "service": request.service_code, "payer": request.payer_id.upper(),
            "as_of": as_of.isoformat(), "policy": f"{pack.policy_id}@{pack.version}#{pack.digest}" if pack else None,
            "evidence": sorted(ctx.touched), "engine": __version__,
        }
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
        )
        if self.audit_sink:
            self.audit_sink(decision.to_dict())
        return decision
