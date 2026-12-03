"""FHIR CapabilityStatement for the PAx FHIR endpoints (GET /fhir/metadata).

Canonical URLs for the Da Vinci implementation guides and their operations
are listed here in one place. Check them against the exact IG versions your
trading partners certify against (CRD, DTR and PAS publish new STU versions
regularly) and adjust before conformance testing.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from .. import __version__

IG = {
    "crd": "http://hl7.org/fhir/us/davinci-crd/ImplementationGuide/hl7.fhir.us.davinci-crd",
    "dtr": "http://hl7.org/fhir/us/davinci-dtr/ImplementationGuide/hl7.fhir.us.davinci-dtr",
    "pas": "http://hl7.org/fhir/us/davinci-pas/ImplementationGuide/hl7.fhir.us.davinci-pas",
}
OPERATIONS = {
    "submit": "http://hl7.org/fhir/us/davinci-pas/OperationDefinition/Claim-submit",
    "inquire": "http://hl7.org/fhir/us/davinci-pas/OperationDefinition/Claim-inquiry",
    "questionnaire-package": "http://hl7.org/fhir/us/davinci-dtr/OperationDefinition/questionnaire-package",
}
# Server capability statements PAx implements (PAS: payer-side intermediary/endpoint; DTR: payer service)
INSTANTIATES = [
    "http://hl7.org/fhir/us/davinci-pas/CapabilityStatement/IntermediaryCapabilities",
    "http://hl7.org/fhir/us/davinci-dtr/CapabilityStatement/dtr-payer-service",
]
OAUTH_URIS = "http://fhir-registry.smarthealthit.org/StructureDefinition/oauth-uris"


def capability_statement(base_url: str, token_url: str | None, authorize_url: str | None,
                         smart_enabled: bool) -> dict[str, Any]:
    security: dict[str, Any] = {"cors": True, "description": "SMART on FHIR (OAuth 2.0) bearer tokens. "
                                "System-to-system clients use SMART Backend Services (private_key_jwt)."}
    if smart_enabled:
        security["service"] = [{"coding": [{"system": "http://terminology.hl7.org/CodeSystem/restful-security-service",
                                            "code": "SMART-on-FHIR"}], "text": "OAuth2 using SMART-on-FHIR profile"}]
        # The SMART oauth-uris extension requires both endpoints; backend-services-only
        # servers advertise the token endpoint through /.well-known/smart-configuration instead.
        if token_url and authorize_url:
            security["extension"] = [{"url": OAUTH_URIS, "extension": [{"url": "token", "valueUri": token_url},
                                                                      {"url": "authorize", "valueUri": authorize_url}]}]
    return {
        "resourceType": "CapabilityStatement",
        "status": "active",
        "date": datetime.now(timezone.utc).date().isoformat(),
        "kind": "instance",
        "instantiates": INSTANTIATES,
        "software": {"name": "PAx Prior Authorization Intelligence Runtime", "version": __version__},
        "implementation": {"description": "PAx prior authorization FHIR endpoints", "url": f"{base_url}/fhir"},
        "fhirVersion": "4.0.1",
        "format": ["application/fhir+json", "json"],
        "implementationGuide": list(IG.values()),
        "rest": [{
            "mode": "server",
            "security": security,
            "resource": [
                {"type": "Claim", "operation": [
                    {"name": "submit", "definition": OPERATIONS["submit"]},
                    {"name": "inquire", "definition": OPERATIONS["inquire"]}]},
                {"type": "Questionnaire", "operation": [
                    {"name": "questionnaire-package", "definition": OPERATIONS["questionnaire-package"]}]},
            ],
        }],
    }
