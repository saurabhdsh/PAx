"""Runtime configuration: one place that turns settings into a configured Engine.

Used by the CLI, the HTTP server and the MCP server. Every setting can come
from an environment variable so the same container runs in any environment.

  PAX_POLICIES            policy pack file or folder (baseline, source controlled)
  PAX_DATA                FHIR bundle file or folder (dev / batch)
  PAX_FHIR_URL            FHIR R4 server for clinical evidence (payer CDR, HIE, EHR)
  PAX_FHIR_TOKEN          bearer token for PAX_FHIR_URL (acquired by the host)
  PAX_CLAIMS_CSV          claims-history extract (member_id, procedure_code, service_date, claim_id, status)
  PAX_CLAIMS_FHIR         "1" to read ExplanationOfBenefit from PAX_FHIR_URL as claims history
  PAX_ELIGIBILITY_CSV     eligibility extract (member_id, payer_id, plan_id, coverage_start, coverage_end, status)
  PAX_ELIGIBILITY_FHIR    "1" to read Coverage from PAX_FHIR_URL / PAX_DATA
  PAX_DB                  SQLite file for the audit log and the governed policy store
  PAX_REQUIRE_POLICY_TESTS "1" to require regression cases in every submitted pack
  PAX_AUTO_CERTIFY        "1" lets PAS/X12 submissions that meet every criterion (in a policy marked
                          auto_approve_eligible) be certified without a reviewer. Default off.
  PAX_UM_WEBHOOK_URL      UM platform endpoint for case events (signed, retried)
  PAX_UM_WEBHOOK_SECRET   HMAC secret for those events
  PAX_PAYER_ALIASES       JSON (or file) mapping insurer identifiers on the wire to PAx payer ids
  PAX_DAVINCI_VERSION     "2.2" (default, CRD/DTR/PAS 2.2.x) or "2.0" (the 2.0.1 IGs CMS-0057-F recommends)
"""
from __future__ import annotations

import os
from dataclasses import dataclass, fields
from pathlib import Path

from .engine import Engine

_TRUE = {"1", "true", "yes", "on"}


def _bundled(rel: str) -> str:
    """./rel if present, else the examples shipped next to the package (dev convenience)."""
    if os.path.exists(rel):
        return rel
    p = Path(__file__).resolve().parent.parent / rel
    return str(p) if p.exists() else rel


def _aliases(raw: str | None) -> dict[str, str] | None:
    """PAX_PAYER_ALIASES: JSON object or path to one, e.g. {"1234567893": "ACME"}."""
    if not raw:
        return None
    import json
    text = Path(raw).read_text() if not raw.lstrip().startswith("{") else raw
    return {str(k).upper(): str(v).upper() for k, v in json.loads(text).items()}


@dataclass
class Settings:
    policies: str | None = None
    data: str | None = None
    fhir_url: str | None = None
    fhir_token: str | None = None
    claims_csv: str | None = None
    claims_fhir: bool = False
    eligibility_csv: str | None = None
    eligibility_fhir: bool = False
    db: str | None = None
    require_policy_tests: bool = False
    auto_certify: bool = False
    um_webhook_url: str | None = None
    um_webhook_secret: str | None = None
    payer_aliases: dict[str, str] | None = None

    @classmethod
    def from_env(cls, **overrides) -> "Settings":
        env = os.environ
        s = cls(
            policies=env.get("PAX_POLICIES") or _bundled("examples/policies"),
            data=env.get("PAX_DATA"),
            fhir_url=env.get("PAX_FHIR_URL"),
            fhir_token=env.get("PAX_FHIR_TOKEN"),
            claims_csv=env.get("PAX_CLAIMS_CSV"),
            claims_fhir=env.get("PAX_CLAIMS_FHIR", "").lower() in _TRUE,
            eligibility_csv=env.get("PAX_ELIGIBILITY_CSV"),
            eligibility_fhir=env.get("PAX_ELIGIBILITY_FHIR", "").lower() in _TRUE,
            db=env.get("PAX_DB"),
            require_policy_tests=env.get("PAX_REQUIRE_POLICY_TESTS", "").lower() in _TRUE,
            auto_certify=env.get("PAX_AUTO_CERTIFY", "").lower() in _TRUE,
            um_webhook_url=env.get("PAX_UM_WEBHOOK_URL"),
            um_webhook_secret=env.get("PAX_UM_WEBHOOK_SECRET"),
            payer_aliases=_aliases(env.get("PAX_PAYER_ALIASES")),
        )
        for k, v in overrides.items():
            if v is not None and k in {f.name for f in fields(cls)}:
                setattr(s, k, v)
        return s

    def describe(self) -> dict:
        """Safe-to-log view (no secrets)."""
        d = {f.name: getattr(self, f.name) for f in fields(self)}
        d["fhir_token"] = "***" if self.fhir_token else None
        d["um_webhook_secret"] = "***" if self.um_webhook_secret else None
        return d


@dataclass
class Runtime:
    engine: Engine
    settings: Settings
    audit: object | None = None         # SqliteAuditLog
    policy_store: object | None = None  # PolicyStore
    cases: object | None = None         # CaseStore

    def reload_policies(self) -> int:
        from .policy_store import build_registry
        self.engine.policies = build_registry(self.settings.policies, self.policy_store)
        return len(self.engine.policies)


def build_runtime(settings: Settings | None = None) -> Runtime:
    from .audit import SqliteAuditLog
    from .payer_data import ClaimsHistorySource, CsvEligibility, FhirCoverageEligibility
    from .policy_store import PolicyStore, build_registry
    from .sources import FhirBundleSource, FhirServerSource

    s = settings or Settings.from_env()
    sources: list = []
    fhir = FhirServerSource(s.fhir_url, s.fhir_token) if s.fhir_url else None
    if fhir:
        sources.append(fhir)
    if s.data:
        sources.append(FhirBundleSource(s.data))
    if s.claims_csv:
        sources.append(ClaimsHistorySource.from_csv(s.claims_csv))
    if s.claims_fhir and fhir:
        sources.append(ClaimsHistorySource(eob_source=fhir, name="claims-eob"))

    eligibility = None
    if s.eligibility_csv:
        eligibility = CsvEligibility(s.eligibility_csv)
    elif s.eligibility_fhir and sources:
        clinical = [src for src in sources if not isinstance(src, ClaimsHistorySource)]

        class _Coverage:  # Coverage lookups across the configured clinical sources
            name = "coverage"

            def resources(self, patient_id, resource_type):
                return [r for src in clinical for r in src.resources(patient_id, resource_type)]
        eligibility = FhirCoverageEligibility(_Coverage())

    audit = store = cases = None
    if s.db:
        from .cases import CaseStore
        audit = SqliteAuditLog(s.db)
        store = PolicyStore(s.db, require_tests=s.require_policy_tests)
        cases = CaseStore(s.db)
    engine = Engine(build_registry(s.policies, store), sources, audit_sink=audit, eligibility=eligibility)
    return Runtime(engine, s, audit, store, cases)
