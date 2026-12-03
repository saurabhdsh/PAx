"""CMS-0057-F path: DTR, attestations, PAS, case store, X12 278, UM webhooks, reporting."""
import copy
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from pax import ActionCode, Attestation, Engine, PARequest, Perspective, Status
from pax import cases as C
from pax.config import Settings, build_runtime
from pax.dtr import ORIGIN_URL, attestations_from_response, prefill, questionnaire_from_pack
from pax.pas import (PasError, claim_response_bundle, inquire_claim_identifier, parse_pas_bundle,
                     process_submission, questionnaire_package)
from pax.policy import PolicyPack, PolicyRegistry
from pax.sources import FhirBundleSource
from pax.um import deliver_pending, sign, verify
from pax.x12 import X12Error, build_278_response, parse_278

ROOT = Path(__file__).resolve().parent.parent
EX = ROOT / "examples"
PAS_INITIAL = json.loads((EX / "pas/submit-12345-initial.json").read_text())
PAS_WITH_NOTE = json.loads((EX / "pas/submit-12345-with-neuro-exam.json").read_text())
X12_REQ = (EX / "x12/278-request-67890.x12").read_text()


def runtime():
    return build_runtime(Settings(policies=str(EX / "policies"), data=str(EX / "fhir"),
                                  eligibility_csv=str(EX / "payer/eligibility.csv")))


def review_codes(bundle):
    cr = bundle["entry"][0]["resource"]
    out = []
    for it in cr["item"]:
        ext = it["adjudication"][0]["extension"][0]["extension"]
        out.append(next(e["valueCodeableConcept"]["coding"][0]["code"] for e in ext if "valueCodeableConcept" in e))
    return out


class DtrTests(unittest.TestCase):
    def setUp(self):
        self.engine = Engine.from_paths(EX / "policies", EX / "fhir")
        self.pack = self.engine.policies.lookup("ACME", "70553")
        self.q = questionnaire_from_pack(self.pack)

    def test_questionnaire_mirrors_policy(self):
        self.assertEqual(self.q["resourceType"], "Questionnaire")
        self.assertEqual(self.q["version"], "6.2")
        top = self.q["item"][0]
        self.assertIn("All of the following", top["text"])
        leaf = top["item"][1]
        self.assertEqual([i["linkId"] for i in leaf["item"]], ["neuro-exam.met", "neuro-exam.evidence"])
        self.assertIn("ADX-204 §3.2", leaf["text"])

    def test_prefill_answers_known_and_leaves_unknown_blank(self):
        d = self.engine.check(PARequest("12345", "70553", "ACME", service_date="2026-12-03"))
        qr = prefill(d, self.q)
        items = {i["linkId"]: i for i in qr["item"][0]["item"]}
        dx_met = items["diagnosis"]["item"][0]["answer"][0]
        self.assertTrue(dx_met["valueBoolean"])
        self.assertEqual(dx_met["extension"][0]["url"], ORIGIN_URL)
        self.assertNotIn("answer", items["neuro-exam"]["item"][0])
        self.assertEqual(attestations_from_response(qr), [])  # auto answers are not attestations

    def test_provider_answers_become_attestations(self):
        d = self.engine.check(PARequest("12345", "70553", "ACME", service_date="2026-12-03"))
        qr = prefill(d, self.q)
        qr["id"] = "qr-9"
        neuro = qr["item"][0]["item"][1]
        neuro["item"][0]["answer"] = [{"valueBoolean": True}]
        neuro["item"][1]["answer"] = [{"valueString": "Exam 12/02: CN II-XII intact"}]
        atts = attestations_from_response(qr)
        self.assertEqual(atts, [Attestation("neuro-exam", True, "Exam 12/02: CN II-XII intact",
                                            "QuestionnaireResponse/qr-9", "0")])

    def test_questionnaire_package_operation(self):
        params = {"resourceType": "Parameters", "parameter": [
            {"name": "coverage", "resource": {"resourceType": "Coverage", "subscriberId": "12345",
                                              "payor": [{"identifier": {"value": "ACME"}}]}},
            {"name": "order", "resource": {"resourceType": "ServiceRequest", "occurrenceDateTime": "2026-12-03",
                                           "code": {"coding": [{"code": "70553"}]}}},
            {"name": "order", "resource": {"resourceType": "ServiceRequest", "code": {"coding": [{"code": "99213"}]}}}]}
        out = questionnaire_package(self.engine, params)
        self.assertEqual(len(out["parameter"]), 1)  # only the order that needs PA
        types = [e["resource"]["resourceType"] for e in out["parameter"][0]["resource"]["entry"]]
        self.assertEqual(types, ["Questionnaire", "QuestionnaireResponse"])
        with self.assertRaises(PasError):
            questionnaire_package(self.engine, {"resourceType": "Parameters", "parameter": []})


class AttestationTests(unittest.TestCase):
    def setUp(self):
        self.engine = Engine.from_paths(EX / "policies", EX / "fhir")

    def check(self, patient, atts, engine=None):
        return (engine or self.engine).check(PARequest(patient, "70553", "ACME", Perspective.PAYER,
                                                       service_date="2026-12-03"), attestations=atts)

    def test_attested_only_criterion_routes_to_clinician(self):
        d = self.check("12345", [Attestation("neuro-exam", True, "exam done", "QuestionnaireResponse/q1")])
        self.assertEqual(d.determination, Status.MET)
        self.assertEqual(d.next_action.code, ActionCode.ROUTE_TO_CLINICAL_REVIEW)
        self.assertIn("(attested)", d.next_action.items[0])
        leaf = d.criteria.children[1]
        self.assertEqual(leaf.evidence[-1].extractor, "attestation")

    def test_policy_can_accept_attestation_for_auto_approval(self):
        raw = json.loads((EX / "policies/acme-adx-204-mri-brain.json").read_text())
        raw["auto_approve_on_attestation"] = True
        eng = Engine(PolicyRegistry([PolicyPack.from_dict(raw)]), [FhirBundleSource(EX / "fhir")])
        d = self.check("12345", [Attestation("neuro-exam", True)], eng)
        self.assertEqual(d.next_action.code, ActionCode.APPROVE_ELIGIBLE)

    def test_negative_attestation_and_data_wins(self):
        d = self.check("12345", [Attestation("neuro-exam", False)])
        self.assertEqual(d.criteria.children[1].status, Status.NOT_MET)
        self.assertEqual(d.next_action.code, ActionCode.ROUTE_TO_CLINICAL_REVIEW)  # never a denial
        d2 = self.check("67890", [Attestation("neuro-exam", False)])
        self.assertEqual(d2.criteria.children[1].status, Status.MET)  # documented data is not overridden


class PasAndCaseTests(unittest.TestCase):
    def setUp(self):
        self.rt = runtime()
        self.store = C.CaseStore(":memory:")

    def submit(self, bundle, auto=False):
        return process_submission(self.rt.engine, self.store, parse_pas_bundle(bundle), auto_certify=auto)[0]

    def test_parse_maps_ehr_patient_to_member(self):
        sub = parse_pas_bundle(PAS_INITIAL)
        self.assertEqual((sub.patient_id, sub.payer_id, sub.external_id), ("12345", "ACME", "RVS-PA-2026-0042"))
        self.assertEqual(sub.evidence.resources("12345", "Patient")[0]["id"], "12345")

    def test_pend_then_resubmit_certifies_same_case(self):
        case = self.submit(PAS_INITIAL, auto=True)
        self.assertEqual(case["status"], C.PENDED_INFO)
        resp = claim_response_bundle(case)
        self.assertEqual(review_codes(resp), ["A4"])
        self.assertEqual(resp["entry"][-1]["resource"]["resourceType"], "CommunicationRequest")
        again = self.submit(PAS_WITH_NOTE, auto=True)
        self.assertEqual(again["case_id"], case["case_id"])
        self.assertEqual(again["status"], C.APPROVED)
        resp = claim_response_bundle(again)["entry"][0]["resource"]
        self.assertEqual((resp["outcome"], resp["preAuthRef"]), ("complete", again["auth_number"]))
        self.assertEqual(len(again["decision_ids"]), 2)
        self.assertEqual([h["event"] for h in self.store.history(case["case_id"])], ["RECEIVED", "REEVALUATED"])

    def test_without_auto_certify_criteria_met_still_goes_to_reviewer(self):
        case = self.submit(PAS_WITH_NOTE, auto=False)
        self.assertEqual(case["status"], C.IN_REVIEW)
        self.assertEqual(review_codes(claim_response_bundle(case)), ["A4"])

    def test_human_determinations_and_guardrails(self):
        case = self.submit(PAS_INITIAL)
        cid = case["case_id"]
        with self.assertRaises(C.CaseError):  # nurse cannot deny
            self.store.record_determination(cid, outcome="denied", reviewer="rn1", reviewer_type="nurse",
                                            reason_text="Documentation does not support medical necessity.")
        with self.assertRaises(C.CaseError):  # denial needs a specific reason
            self.store.record_determination(cid, outcome="denied", reviewer="md1", reviewer_type="physician",
                                            reason_text="no")
        done = self.store.record_determination(
            cid, outcome="denied", reviewer="md1", reviewer_type="physician", reason_code="MN01",
            reason_text="No neurological examination documented within 30 days as required by ADX-204 §3.2.")
        self.assertEqual(done["status"], C.DENIED)
        resp = claim_response_bundle(done)
        self.assertEqual(review_codes(resp), ["A3"])
        self.assertIn("ADX-204 §3.2", json.dumps(resp, ensure_ascii=False))
        with self.assertRaises(C.CaseError):
            self.store.record_determination(cid, outcome="approved", reviewer="md2", reviewer_type="physician")
        self.assertEqual(self.submit(PAS_WITH_NOTE)["status"], C.DENIED)  # decided cases are not re-decided

    def test_expedited_deadline_and_inquire(self):
        b = copy.deepcopy(PAS_INITIAL)
        b["entry"][0]["resource"]["priority"]["coding"][0]["code"] = "stat"
        case = self.submit(b)
        received = datetime.fromisoformat(case["received_at"])
        self.assertEqual(datetime.fromisoformat(case["due_at"]) - received, timedelta(hours=72))
        self.assertEqual(inquire_claim_identifier(b), ("ACME", "RVS-PA-2026-0042"))

    def test_bad_bundles(self):
        for mutate in (lambda b: b["entry"].pop(0),                                   # no Claim
                       lambda b: b["entry"][0]["resource"].update(use="claim"),       # wrong use
                       lambda b: b["entry"][0]["resource"].update(item=[])):          # no items
            b = copy.deepcopy(PAS_INITIAL)
            mutate(b)
            with self.assertRaises(PasError):
                parse_pas_bundle(b)

    def test_cms_report(self):
        a = self.submit(PAS_WITH_NOTE, auto=True)                                   # auto-certified
        b = copy.deepcopy(PAS_INITIAL)
        b["entry"][0]["resource"]["identifier"][0]["value"] = "RVS-2"
        b["entry"][0]["resource"]["priority"]["coding"][0]["code"] = "stat"
        c2 = self.submit(b)
        self.store.record_determination(c2["case_id"], outcome="denied", reviewer="md", reviewer_type="physician",
                                        reason_text="Specific reason: no neurological exam documented in 30 days.")
        r = self.store.cms_report()
        self.assertEqual((r["standard"]["decided"], r["standard"]["approved_pct"], r["standard"]["auto_approved"]),
                         (1, 100.0, 1))
        self.assertEqual((r["expedited"]["decided"], r["expedited"]["denied_pct"]), (1, 100.0))
        self.assertEqual(r["expedited"]["within_deadline_pct"], 100.0)
        self.assertEqual(a["status"], C.APPROVED)

    def test_overdue_listing(self):
        past = datetime.now(timezone.utc) - timedelta(days=10)
        self.store.open_case(source="api", patient_id="1", payer_id="ACME", service_codes=["70553"],
                             priority=C.STANDARD, status=C.IN_REVIEW, pax_action="x", missing=[], decision_ids=[],
                             received_at=past)
        self.assertEqual(len(self.store.list(overdue=True)), 1)
        self.assertEqual(self.store.cms_report()["standard"]["open_overdue"], 1)


class OutboxTests(unittest.TestCase):
    def test_delivery_order_retry_and_signature(self):
        store = C.CaseStore(":memory:")
        rt = runtime()
        process_submission(rt.engine, store, parse_pas_bundle(PAS_INITIAL))
        process_submission(rt.engine, store, parse_pas_bundle(PAS_WITH_NOTE))
        got, fail = [], {"on": True}

        def send(seq, event, body):
            if fail["on"]:
                raise ConnectionError("UM down")
            got.append((event, json.loads(body)["case"]["status"]))
        self.assertEqual(deliver_pending(store, send), {"sent": 0, "failed": 1})
        fail["on"] = False
        self.assertEqual(deliver_pending(store, send), {"sent": 2, "failed": 0})
        self.assertEqual(got, [("case.created", "PENDED_INFO"), ("case.updated", "IN_REVIEW")])
        self.assertEqual(deliver_pending(store, send)["sent"], 0)
        import time
        ts = str(int(time.time()))
        sig = sign("s3cret", ts, b"{}")
        self.assertTrue(verify("s3cret", ts, b"{}", sig))
        self.assertFalse(verify("other", ts, b"{}", sig))
        self.assertFalse(verify("s3cret", str(int(time.time()) - 3600), b"{}", sign("s3cret", str(int(time.time()) - 3600), b"{}")))


class X12Tests(unittest.TestCase):
    def test_parse(self):
        sub = parse_278(X12_REQ)
        self.assertEqual((sub.patient_id, sub.payer_id, sub.external_id, sub.priority),
                         ("67890", "ACME", "TRC-67890-01", C.STANDARD))
        self.assertEqual([(i.code, i.service_date) for i in sub.items], [("70553", "2026-12-03")])
        self.assertEqual(sub.diagnosis_codes, ["G43.109"])

    def test_round_trip(self):
        rt, store = runtime(), C.CaseStore(":memory:")
        case, _ = process_submission(rt.engine, store, parse_278(X12_REQ), auto_certify=True)
        out = build_278_response(case)
        segs = out.split("~")
        self.assertTrue(segs[0].startswith("ISA*00*") and "*ZZ*ACMEHEALTH     *ZZ*CLEARHOUSE01   *" in segs[0])
        self.assertIn(f"HCR*A1*{case['auth_number']}", out)
        self.assertIn("BHT*0007*11*REQ-4711", out)
        st = next(i for i, s in enumerate(segs) if s.startswith("ST*"))
        se = next(s for s in segs if s.startswith("SE*"))
        self.assertEqual(int(se.split("*")[1]), segs.index(se) - st + 1)
        case2, _ = process_submission(rt.engine, C.CaseStore(":memory:"), parse_278(X12_REQ), auto_certify=False)
        self.assertIn("HCR*A4", build_278_response(case2))

    def test_expedited_and_errors(self):
        self.assertEqual(parse_278(X12_REQ.replace("UM*HS*I*2*11:B~", "UM*HS*I*2*11:B**U~")).priority, C.EXPEDITED)
        with self.assertRaises(X12Error):
            parse_278("hello")
        with self.assertRaises(X12Error):
            parse_278(X12_REQ.replace("NM1*X3*2*ACME HEALTH PLAN*****PI*ACME~", ""))


try:
    from fastapi.testclient import TestClient
    HAVE_SERVER = True
except ImportError:  # pragma: no cover
    HAVE_SERVER = False


@unittest.skipUnless(HAVE_SERVER, 'pip install -e ".[test]" to run server tests')
class CmsServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from pax.server import create_app
        from pax.server.auth import KeyStore, generate_key
        cls.tmp = tempfile.TemporaryDirectory()
        cls.rt = build_runtime(Settings(policies=str(EX / "policies"), data=str(EX / "fhir"),
                                        eligibility_csv=str(EX / "payer/eligibility.csv"),
                                        db=f"{cls.tmp.name}/pax.db", auto_certify=False))
        cls.keys, entries = {}, []
        for name, roles in [("ehr", ["pa:check", "pa:submit"]), ("um", ["um:decide"]), ("cmp", ["audit:read"])]:
            k, e = generate_key(name, roles)
            cls.keys[name] = k
            entries.append(e)
        cls.client = TestClient(create_app(cls.rt, KeyStore(entries), dev=False))

    @classmethod
    def tearDownClass(cls):
        for s in (cls.rt.audit, cls.rt.policy_store, cls.rt.cases):
            s.close()
        cls.tmp.cleanup()

    def h(self, who, ctype="application/fhir+json"):
        return {"Authorization": f"Bearer {self.keys[who]}", "Content-Type": ctype}

    def test_pas_submit_inquire_determine_report(self):
        c = self.client
        r = c.post("/fhir/Claim/$submit", content=json.dumps(PAS_INITIAL), headers=self.h("ehr"))
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.headers["content-type"], "application/fhir+json")
        case_id = r.json()["entry"][0]["resource"]["identifier"][0]["value"]
        self.assertEqual(c.post("/fhir/Claim/$submit", content=json.dumps(PAS_INITIAL),
                                headers=self.h("um")).status_code, 403)
        r = c.post("/fhir/Claim/$submit", content=json.dumps(PAS_WITH_NOTE), headers=self.h("ehr"))
        self.assertEqual(r.json()["entry"][0]["resource"]["disposition"], "Pended: under review.")
        queue = c.get("/v1/cases?status=IN_REVIEW", headers=self.h("um")).json()["cases"]
        self.assertIn(case_id, [x["case_id"] for x in queue])
        detail = c.get(f"/v1/cases/{case_id}", headers=self.h("um")).json()
        self.assertEqual(detail["lines"][0]["pax_action"], "APPROVE_ELIGIBLE")
        bad = c.post(f"/v1/cases/{case_id}/determination", headers=self.h("um"),
                     json={"outcome": "denied", "reviewer": "rn", "reviewer_type": "nurse",
                           "reason_text": "Documentation does not support necessity."})
        self.assertEqual(bad.status_code, 422)
        ok = c.post(f"/v1/cases/{case_id}/determination", headers=self.h("um"),
                    json={"outcome": "approved", "reviewer": "rn-kim", "reviewer_type": "nurse"})
        self.assertEqual(ok.json()["status"], "APPROVED")
        inq = c.post("/fhir/Claim/$inquire", content=json.dumps(PAS_INITIAL), headers=self.h("ehr")).json()
        self.assertEqual(review_codes(inq), ["A1"])
        missing = copy.deepcopy(PAS_INITIAL)
        missing["entry"][0]["resource"]["identifier"][0]["value"] = "nope"
        self.assertEqual(c.post("/fhir/Claim/$inquire", content=json.dumps(missing),
                                headers=self.h("ehr")).status_code, 404)
        rep = c.get("/v1/reports/cms-prior-auth", headers=self.h("cmp")).json()
        self.assertGreaterEqual(rep["standard"]["decided"], 1)

    def test_x12_endpoint_and_bad_input(self):
        r = self.client.post("/x12/278", content=X12_REQ, headers=self.h("ehr", "application/edi-x12"))
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn("HCR*A4", r.text)
        self.assertEqual(self.client.post("/x12/278", content="junk", headers=self.h("ehr", "text/plain")).status_code, 400)
        r = self.client.post("/fhir/Claim/$submit", content="{}", headers=self.h("ehr"))
        self.assertEqual((r.status_code, r.json()["resourceType"]), (400, "OperationOutcome"))

    def test_dtr_endpoint(self):
        params = {"resourceType": "Parameters", "parameter": [
            {"name": "coverage", "resource": {"resourceType": "Coverage", "subscriberId": "12345",
                                              "payor": [{"display": "ACME"}]}},
            {"name": "order", "resource": {"resourceType": "ServiceRequest", "code": {"coding": [{"code": "70553"}]}}}]}
        r = self.client.post("/fhir/Questionnaire/$questionnaire-package", content=json.dumps(params),
                             headers=self.h("ehr"))
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["parameter"][0]["name"], "PackageBundle")


if __name__ == "__main__":
    unittest.main()
