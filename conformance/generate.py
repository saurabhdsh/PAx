"""Generate a representative set of PAx FHIR artifacts for validation.

    python conformance/generate.py            -> conformance/out/*.json

Every artifact comes from the real code paths (engine, DTR, PAS, case store,
CapabilityStatement) using the sample data in examples/. Run
`conformance/validate.sh` afterwards to check them with the HL7 validator.
"""
from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from pax import PARequest, Perspective  # noqa: E402
from pax import cases as C  # noqa: E402
from pax.config import Settings, build_runtime  # noqa: E402
from pax.dtr import prefill, questionnaire_from_pack  # noqa: E402
from pax.pas import claim_response_bundle, parse_pas_bundle, process_submission, questionnaire_package  # noqa: E402

EX = ROOT / "examples"
OUT = Path(__file__).resolve().parent / "out"


def write(name: str, resource: dict) -> None:
    (OUT / f"{name}.json").write_text(json.dumps(resource, indent=2, ensure_ascii=False) + "\n")
    print(f"  {name}.json  ({resource.get('resourceType')})")


def main() -> int:
    if OUT.exists():
        shutil.rmtree(OUT)
    OUT.mkdir(parents=True)
    rt = build_runtime(Settings(policies=str(EX / "policies"), data=str(EX / "fhir"),
                                eligibility_csv=str(EX / "payer/eligibility.csv")))
    engine = rt.engine
    pack = engine.policies.lookup("ACME", "70553")

    # DTR
    q = questionnaire_from_pack(pack)
    write("dtr-questionnaire", q)
    d = engine.check(PARequest("12345", "70553", "ACME", Perspective.PROVIDER, service_date="2026-12-03"))
    write("dtr-questionnaireresponse-prefill", prefill(d, q))
    params = {"resourceType": "Parameters", "parameter": [
        {"name": "coverage", "resource": {"resourceType": "Coverage", "status": "active", "subscriberId": "12345",
                                          "beneficiary": {"reference": "Patient/12345"},
                                          "payor": [{"identifier": {"value": "ACME"}}]}},
        {"name": "order", "resource": {"resourceType": "ServiceRequest", "status": "draft", "intent": "order",
                                       "subject": {"reference": "Patient/12345"},
                                       "code": {"coding": [{"system": "http://www.ama-assn.org/go/cpt",
                                                            "code": "70553"}]}}}]}
    write("dtr-questionnaire-package-output", questionnaire_package(engine, params))

    # PAS: pended (with CommunicationRequest), certified, denied by a physician
    initial = json.loads((EX / "pas/submit-12345-initial.json").read_text())
    with_note = json.loads((EX / "pas/submit-12345-with-neuro-exam.json").read_text())
    store = C.CaseStore(":memory:")
    case, _ = process_submission(engine, store, parse_pas_bundle(initial))
    write("pas-response-pended", claim_response_bundle(case))
    case, _ = process_submission(engine, C.CaseStore(":memory:"), parse_pas_bundle(with_note), auto_certify=True)
    write("pas-response-certified", claim_response_bundle(case))
    denied_store = C.CaseStore(":memory:")
    case, _ = process_submission(engine, denied_store, parse_pas_bundle(initial))
    case = denied_store.record_determination(
        case["case_id"], outcome="denied", reviewer="md-1", reviewer_type="physician",
        reason_text="No neurological examination documented within 30 days as required by ADX-204 section 3.2.")
    write("pas-response-denied", claim_response_bundle(case))

    # Official HL7 PAS example requests through the real pipeline (payer not configured -> manual review)
    official = EX / "pas/hl7-official"
    # The IG examples reuse the placeholder identifier 111099 for unrelated scenarios, so each gets
    # its own store; the Homecare original + update pair shares one (the update must find the original).
    homecare = C.CaseStore(":memory:")
    for name in ("ReferralAuthorizationBundleExample", "MedicalServicesAuthorizationBundleExample",
                 "SurgicalRequestBundleExample", "HomecareAuthorizationBundleExample",
                 "HomecareAuthorizationUpdateBundleExample"):
        bundle = json.loads((official / f"Bundle-{name}.json").read_text())
        store_for = homecare if name.startswith("Homecare") else C.CaseStore(":memory:")
        case, _ = process_submission(engine, store_for, parse_pas_bundle(bundle))
        write(f"pas-response-hl7-{name.replace('BundleExample', '')}", claim_response_bundle(case))
    write("pas-inquiry-response-hl7-Homecare", claim_response_bundle(case, inquiry=True))

    # CapabilityStatement
    from pax.server.capability import capability_statement
    write("capabilitystatement", capability_statement("https://pax.example", "https://pax.example/oauth/token",
                                                      None, True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
