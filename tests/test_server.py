"""HTTP service tests. Skipped when the server extras are not installed."""
import copy
import json
import tempfile
import unittest
from pathlib import Path

try:
    from fastapi.testclient import TestClient
    HAVE_SERVER = True
except ImportError:  # pragma: no cover
    HAVE_SERVER = False

ROOT = Path(__file__).resolve().parent.parent
EX = ROOT / "examples"


@unittest.skipUnless(HAVE_SERVER, 'pip install -e ".[test]" to run server tests')
class ServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from pax.config import Settings, build_runtime
        from pax.server import create_app
        from pax.server.auth import KeyStore, generate_key

        cls.tmp = tempfile.TemporaryDirectory()
        cls.rt = build_runtime(Settings(policies=str(EX / "policies"), data=str(EX / "fhir"),
                                        claims_csv=str(EX / "payer/claims.csv"),
                                        eligibility_csv=str(EX / "payer/eligibility.csv"),
                                        db=f"{cls.tmp.name}/pax.db"))
        cls.keys, entries = {}, []
        for name, roles in [("ehr", ["pa:check"]), ("amy", ["policy:author"]), ("lee", ["policy:approve"]),
                            ("auditor", ["audit:read"]), ("both", ["policy:author", "policy:approve"])]:
            key, entry = generate_key(name, roles)
            cls.keys[name] = key
            entries.append(entry)
        cls.client = TestClient(create_app(cls.rt, KeyStore(entries), dev=False))

    @classmethod
    def tearDownClass(cls):
        cls.rt.audit.close()
        cls.rt.policy_store.close()
        cls.tmp.cleanup()

    def h(self, who):
        return {"Authorization": f"Bearer {self.keys[who]}"}

    def check(self, who="ehr", **body):
        base = {"patient_id": "67890", "service_code": "70553", "payer_id": "ACME", "perspective": "payer",
                "service_date": "2026-12-03"}
        return self.client.post("/v1/check", json={**base, **body}, headers=self.h(who))

    # ---------------------------------------------------------------- auth
    def test_auth_required_and_roles_enforced(self):
        self.assertEqual(self.client.post("/v1/requires", json={"payer_id": "ACME", "service_code": "70553"}).status_code, 401)
        bad = {"Authorization": "Bearer pax_nope"}
        self.assertEqual(self.client.post("/v1/requires", json={"payer_id": "ACME", "service_code": "1"},
                                          headers=bad).status_code, 401)
        self.assertEqual(self.check(who="auditor").status_code, 403)
        self.assertEqual(self.client.get("/v1/decisions", headers=self.h("ehr")).status_code, 403)
        r = self.client.post("/v1/requires", json={"payer_id": "ACME", "service_code": "70553"},
                             headers={"X-API-Key": self.keys["ehr"]})
        self.assertEqual(r.json()["requirement"], "REQUIRED")

    def test_refuses_to_start_without_keys(self):
        from pax.server import create_app
        from pax.server.auth import KeyStore
        with self.assertRaises(RuntimeError):
            create_app(self.rt, KeyStore([]), dev=False)

    # ---------------------------------------------------------------- PA
    def test_check_configured_sources_with_eligibility_and_claims(self):
        r = self.check(include_text=True)
        self.assertEqual(r.status_code, 200)
        d = r.json()
        self.assertEqual(d["next_action"]["code"], "APPROVE_ELIGIBLE")
        self.assertEqual(d["eligibility"]["status"], "ACTIVE")
        self.assertIn("Decision trace", d["text"])
        self.assertEqual(d["request"]["context"]["principal"], "ehr")
        self.assertTrue(r.headers["X-Request-ID"])
        dup = self.check(patient_id="12345").json()  # claims history shows an MRI in August
        self.assertEqual(dup["next_action"]["code"], "ROUTE_TO_CLINICAL_REVIEW")

    def test_check_inline_bundle_only(self):
        bundle = json.loads((EX / "fhir/patient-67890.json").read_text())
        d = self.check(patient_id="67890", bundle=bundle, evidence="inline").json()
        self.assertEqual(d["determination"], "MET")
        self.assertEqual(self.check(evidence="inline").status_code, 422)

    def test_validation_and_batch(self):
        self.assertEqual(self.check(perspective="member").status_code, 422)
        self.assertEqual(self.check(service_date="12/03/2026").status_code, 422)
        r = self.client.post("/v1/check/batch", headers=self.h("ehr"), json={"requests": [
            {"patient_id": "67890", "service_code": "70553", "payer_id": "ACME", "perspective": "payer"},
            {"patient_id": "24680", "service_code": "70553", "payer_id": "ACME", "perspective": "payer",
             "service_date": "2026-12-03"},
            {"patient_id": "x", "service_code": "70553", "payer_id": "ACME", "evidence": "inline"}]})
        res = r.json()["results"]
        self.assertEqual([x["ok"] for x in res], [True, True, False])
        self.assertEqual(res[1]["decision"]["next_action"]["code"], "VERIFY_ELIGIBILITY")

    # ---------------------------------------------------------------- audit
    def test_audit_endpoints(self):
        did = self.check().json()["decision_id"]
        r = self.client.get(f"/v1/decisions/{did}", headers=self.h("auditor"))
        self.assertEqual(r.json()["decision_id"], did)
        idx = self.client.get("/v1/decisions?limit=5&payer_id=ACME", headers=self.h("auditor")).json()
        self.assertTrue(idx["total"] >= 1 and "body" not in idx["decisions"][0])
        self.assertTrue(self.client.get("/v1/audit/verify", headers=self.h("auditor")).json()["ok"])
        self.assertEqual(self.client.get("/v1/decisions/nope", headers=self.h("auditor")).status_code, 404)

    # ---------------------------------------------------------------- policy workflow
    def test_policy_workflow_over_http(self):
        pack = json.loads((EX / "policy-drafts/acme-adx-204-v6.3-draft.json").read_text())
        pack = copy.deepcopy(pack)
        pack["version"] = "6.3.1"
        self.assertEqual(self.client.post("/v1/policies", json={"pack": pack}, headers=self.h("lee")).status_code, 403)
        r = self.client.post("/v1/policies", json={"pack": pack, "note": "draft"}, headers=self.h("both"))
        self.assertEqual(r.status_code, 201, r.text)
        self.assertEqual(self.client.post("/v1/policies", json={"pack": pack}, headers=self.h("both")).status_code, 409)
        url = "/v1/policies/ADX-204/versions/6.3.1"
        self.assertEqual(self.client.post(url + "/approve", headers=self.h("both")).status_code, 409)  # four-eyes
        self.assertEqual(self.client.post(url + "/approve", headers=self.h("amy")).status_code, 403)
        r = self.client.post(url + "/approve", json={"note": "committee"}, headers=self.h("lee"))
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["status"], "ACTIVE")
        req = self.client.post("/v1/requires", json={"payer_id": "ACME", "service_code": "70553"},
                               headers=self.h("ehr")).json()
        self.assertEqual(req["policy_version"], "6.3.1")  # live without restart
        detail = self.client.get(url, headers=self.h("amy")).json()
        self.assertEqual([e["event"] for e in detail["history"]], ["SUBMITTED", "APPROVED"])
        self.client.post(url + "/retire", json={"note": "rollback"}, headers=self.h("lee"))
        req = self.client.post("/v1/requires", json={"payer_id": "ACME", "service_code": "70553"},
                               headers=self.h("ehr")).json()
        self.assertEqual(req["policy_version"], "6.2")  # back to the source-controlled baseline

    def test_policy_failing_tests_returns_results(self):
        pack = json.loads((EX / "policy-drafts/acme-adx-204-v6.3-draft.json").read_text())
        pack["version"] = "6.3.9"
        pack["tests"][1]["expect"]["action"] = "APPROVE_ELIGIBLE"
        self.client.post("/v1/policies", json={"pack": pack}, headers=self.h("amy"))
        r = self.client.post("/v1/policies/ADX-204/versions/6.3.9/approve", headers=self.h("lee"))
        self.assertEqual(r.status_code, 409)
        self.assertEqual(sum(not t["passed"] for t in r.json()["detail"]["tests"]), 1)

    # ---------------------------------------------------------------- CDS Hooks + ops
    def test_cds_hooks(self):
        disc = self.client.get("/cds-services").json()
        self.assertEqual(disc["services"][0]["id"], "pax-order-sign")
        bundle = json.loads((EX / "fhir/patient-12345.json").read_text())
        hook = {"hook": "order-sign", "context": {"patientId": "12345", "draftOrders": {"entry": [{"resource": {
            "resourceType": "ServiceRequest", "id": "sr1",
            "code": {"coding": [{"system": "http://www.ama-assn.org/go/cpt", "code": "70553"}]}}}]}},
            "prefetch": {"bundle": bundle}}
        r = self.client.post("/cds-services/pax-order-sign?payer_id=ACME", json=hook, headers=self.h("ehr"))
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(len(r.json()["cards"]), 1)

    def test_ops_endpoints_need_no_auth_and_leak_nothing(self):
        self.assertEqual(self.client.get("/health").json(), {"status": "ok"})
        ready = self.client.get("/ready").json()
        self.assertTrue(ready["ready"] and ready["audit"] and ready["eligibility"])
        self.check()
        m = self.client.get("/metrics").text
        self.assertIn("pax_decisions_total", m)
        self.assertNotIn("67890", m)


if __name__ == "__main__":
    unittest.main()
