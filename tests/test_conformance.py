"""Conformance behaviour that does not need the HL7 validator (Java): official PAS examples,
updates and cancellations, payer aliases, inquiry profiles, Da Vinci 2.0 / 2.2 output shapes.
The full profile validation runs with conformance/validate.sh."""
import json
import os
import unittest
from pathlib import Path
from unittest import mock

from pax import cases as C
from pax.config import Settings, build_runtime
from pax.dtr import attestations_from_response, prefill, questionnaire_from_pack
from pax.pas import (PROFILE_INQUIRY_BUNDLE, PROFILE_RESPONSE_BUNDLE, apply_payer_aliases, claim_response_bundle,
                     parse_pas_bundle, process_submission)
from pax.models import PARequest

ROOT = Path(__file__).resolve().parent.parent
EX = ROOT / "examples"
OFFICIAL = EX / "pas/hl7-official"


def official(name):
    return json.loads((OFFICIAL / f"Bundle-{name}.json").read_text())


def runtime():
    return build_runtime(Settings(policies=str(EX / "policies"), data=str(EX / "fhir")))


class OfficialExampleTests(unittest.TestCase):
    def test_all_official_requests_parse(self):
        for name in ("ReferralAuthorizationBundleExample", "HomecareAuthorizationBundleExample",
                     "MedicalServicesAuthorizationBundleExample", "SurgicalRequestBundleExample",
                     "HomecareAuthorizationUpdateBundleExample"):
            with self.subTest(name):
                sub = parse_pas_bundle(official(name))
                self.assertEqual((sub.patient_id, sub.payer_id), ("1122334455", "1234567893"))
                self.assertTrue(sub.items)

    def test_update_links_to_original_and_cancels_one_line(self):
        rt, store = runtime(), C.CaseStore(":memory:")
        first, _ = process_submission(rt.engine, store, parse_pas_bundle(official("HomecareAuthorizationBundleExample")))
        upd = parse_pas_bundle(official("HomecareAuthorizationUpdateBundleExample"))
        self.assertEqual(upd.external_id, "111099-UPDATE")
        self.assertIn("HomecareAuthorizationExample", upd.related)
        self.assertEqual([i.cancelled for i in upd.items], [False, True, False])
        second, _ = process_submission(rt.engine, store, upd)
        self.assertEqual(second["case_id"], first["case_id"])  # same request, not a new case
        lines = {l["sequence"]: l for l in second["response_body"]["lines"]}
        self.assertEqual((lines[2]["x12"], lines[2]["status"]), ("C", C.CANCELLED))
        self.assertEqual(second["status"], C.IN_REVIEW)  # remaining lines still need review

    def test_cancelling_every_line_cancels_the_case(self):
        rt, store = runtime(), C.CaseStore(":memory:")
        first, _ = process_submission(rt.engine, store, parse_pas_bundle(official("HomecareAuthorizationBundleExample")))
        b = official("HomecareAuthorizationUpdateBundleExample")
        for it in b["entry"][0]["resource"]["item"]:
            for e in it["extension"]:
                if e["url"].endswith("certificationType"):
                    e["valueCodeableConcept"]["coding"][0]["code"] = "3"
        case, _ = process_submission(rt.engine, store, parse_pas_bundle(b))
        self.assertEqual((case["case_id"], case["status"]), (first["case_id"], C.CANCELLED))
        self.assertEqual(store.history(case["case_id"])[-1]["event"], "CANCELLED_BY_REQUESTER")

    def test_cancel_without_prior_request_is_rejected(self):
        b = official("HomecareAuthorizationUpdateBundleExample")
        for it in b["entry"][0]["resource"]["item"]:
            for e in it["extension"]:
                if e["url"].endswith("certificationType"):
                    e["valueCodeableConcept"]["coding"][0]["code"] = "3"
        with self.assertRaises(C.CaseError):
            process_submission(runtime().engine, C.CaseStore(":memory:"), parse_pas_bundle(b))

    def test_payer_alias_routes_to_policy(self):
        sub = apply_payer_aliases(parse_pas_bundle(official("MedicalServicesAuthorizationBundleExample")),
                                  {"1234567893": "ACME"})
        self.assertEqual(sub.payer_id, "ACME")

    def test_inquiry_uses_inquiry_profiles_and_responses_declare_profiles(self):
        case, _ = process_submission(runtime().engine, C.CaseStore(":memory:"),
                                     parse_pas_bundle(official("SurgicalRequestBundleExample")))
        normal, inquiry = claim_response_bundle(case), claim_response_bundle(case, inquiry=True)
        self.assertEqual(normal["meta"]["profile"], [PROFILE_RESPONSE_BUNDLE])
        self.assertEqual(inquiry["meta"]["profile"], [PROFILE_INQUIRY_BUNDLE])
        self.assertTrue(inquiry["entry"][0]["resource"]["meta"]["profile"][0].endswith("claiminquiryresponse"))
        for e in normal["entry"]:
            self.assertTrue(e["fullUrl"].endswith(f"{e['resource']['resourceType']}/{e['resource']['id']}"))
        cr = normal["entry"][0]["resource"]
        self.assertEqual(cr["outcome"], "complete")  # pended items use A4, never 'queued'
        self.assertIn("xhtml", cr["text"]["div"])


class DaVinciVersionTests(unittest.TestCase):
    def setUp(self):
        self.engine = runtime().engine
        self.pack = self.engine.policies.lookup("ACME", "70553")
        self.d = self.engine.check(PARequest("12345", "70553", "ACME", service_date="2026-12-03"))

    def qr(self, version):
        with mock.patch.dict(os.environ, {"PAX_DAVINCI_VERSION": version}):
            return prefill(self.d, questionnaire_from_pack(self.pack), {"reference": "Coverage/c1"},
                           {"reference": "ServiceRequest/sr1"})

    def origin(self, qr):
        ans = qr["item"][0]["item"][0]["item"][0]["answer"][0]
        return ans["extension"][0]["extension"][0]["valueCode"]

    def test_22_shape(self):
        qr = self.qr("2.2")
        urls = [e["url"].rsplit("/", 1)[-1] for e in qr["extension"]]
        self.assertEqual(urls, ["qr-coverage", "intendedUse"])
        self.assertEqual(self.origin(qr), "auto-server")

    def test_20_shape(self):
        qr = self.qr("2.0")
        urls = [e["url"].rsplit("/", 1)[-1] for e in qr["extension"]]
        self.assertEqual(urls, ["qr-context", "qr-context", "intendedUse"])
        self.assertEqual(self.origin(qr), "auto")

    def test_prefilled_answers_never_become_attestations_in_either_version(self):
        for v in ("2.0", "2.2"):
            self.assertEqual(attestations_from_response(self.qr(v)), [])

    def test_service_line_number_placement(self):
        initial = json.loads((EX / "pas/submit-12345-initial.json").read_text())
        for version, where in (("2.2", "root"), ("2.0", "payload")):
            with mock.patch.dict(os.environ, {"PAX_DAVINCI_VERSION": version}):
                case, _ = process_submission(self.engine, C.CaseStore(":memory:"), parse_pas_bundle(initial))
                comm = next(e["resource"] for e in claim_response_bundle(case)["entry"]
                            if e["resource"]["resourceType"] == "CommunicationRequest")
            with self.subTest(version):
                self.assertEqual("extension" in comm, where == "root")
                self.assertEqual("extension" in comm["payload"][0], where == "payload")
                self.assertEqual(comm["payload"][0]["contentString"], "11506-3")  # LOINC attachment code


if __name__ == "__main__":
    unittest.main()
