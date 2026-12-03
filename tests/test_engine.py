import json
import unittest
from pathlib import Path

from pax import Engine, LLMExtractor, PARequest, Perspective, Requirement, Status, ActionCode
from pax.adapters.cds_hooks import handle_hook
from pax.compile import draft_pack
from pax.policy import PolicyError, PolicyPack
from pax.sources import InMemorySource

ROOT = Path(__file__).resolve().parents[1]
DATE = "2026-12-03"


def engine(**kw):
    return Engine.from_paths(ROOT / "examples/policies", ROOT / "examples/fhir", **kw)


def req(pid, perspective="provider", code="70553"):
    return PARequest(pid, code, "ACME", Perspective(perspective), service_date=DATE)


class RequirementTests(unittest.TestCase):
    def test_required_not_required_unknown(self):
        e = engine()
        self.assertEqual(e.requires_pa("ACME", "70553"), Requirement.REQUIRED)
        self.assertEqual(e.requires_pa("acme", "70450"), Requirement.NOT_REQUIRED)
        self.assertEqual(e.requires_pa("ACME", "99999"), Requirement.NOT_REQUIRED)
        self.assertEqual(e.requires_pa("OTHER", "70553"), Requirement.UNKNOWN)


class ProviderTests(unittest.TestCase):
    def test_missing_neuro_exam_is_unknown_not_denial(self):
        d = engine().check(req("12345"))
        self.assertEqual(d.determination, Status.UNKNOWN)
        self.assertEqual(d.next_action.code, ActionCode.GATHER_DOCUMENTATION)
        self.assertEqual(d.missing, ["Neurological examination"])  # negated "deferred" mention ignored

    def test_complete_case_submits(self):
        d = engine().check(req("67890"))
        self.assertEqual(d.next_action.code, ActionCode.SUBMIT_REQUEST)
        exam = next(c for c in d.criteria.children if c.id == "neuro-exam")
        self.assertIn("cranial nerves", exam.evidence[0].excerpt)


class PayerTests(unittest.TestCase):
    def test_auto_approve_eligible(self):
        self.assertEqual(engine().check(req("67890", "payer")).next_action.code, ActionCode.APPROVE_ELIGIBLE)

    def test_pend_for_information(self):
        self.assertEqual(engine().check(req("12345", "payer")).next_action.code, ActionCode.PEND_FOR_INFORMATION)

    def test_contradicting_evidence_routes_to_clinician_never_denies(self):
        d = engine().check(req("24680", "payer"))
        self.assertEqual(d.determination, Status.NOT_MET)
        self.assertEqual(d.next_action.code, ActionCode.ROUTE_TO_CLINICAL_REVIEW)
        self.assertNotIn("DENY", {a.value for a in ActionCode})


class DeterminismTests(unittest.TestCase):
    def test_same_inputs_same_fingerprint(self):
        a, b = engine().check(req("12345")), engine().check(req("12345"))
        self.assertEqual(a.fingerprint, b.fingerprint)
        self.assertNotEqual(a.decision_id, b.decision_id)

    def test_audit_sink_receives_json(self):
        log = []
        engine(audit_sink=log.append).check(req("12345"))
        json.dumps(log[0])
        self.assertEqual(log[0]["next_action"]["code"], "GATHER_DOCUMENTATION")


class GroundingTests(unittest.TestCase):
    def test_llm_hallucinated_excerpt_is_rejected(self):
        fake = LLMExtractor(lambda p: json.dumps({"found": True, "excerpt": "Neuro exam normal."}), "fake")
        d = engine(extractors=[fake]).check(req("12345"))
        self.assertEqual(d.next_action.code, ActionCode.GATHER_DOCUMENTATION)

    def test_llm_grounded_excerpt_is_accepted(self):
        def complete(prompt):
            s = "Neurological exam: cranial nerves II-XII intact, strength 5/5, reflexes symmetric."
            return json.dumps({"found": s in prompt, "excerpt": s if s in prompt else ""})
        d = engine(extractors=[LLMExtractor(complete, "fake")]).check(req("67890"))
        exam = next(c for c in d.criteria.children if c.id == "neuro-exam")
        self.assertEqual(exam.evidence[0].extractor, "llm:fake")


class PolicyTests(unittest.TestCase):
    def test_leaf_without_citation_rejected(self):
        with self.assertRaises(PolicyError):
            PolicyPack.from_dict({"policy_id": "X", "version": "1", "title": "t", "payer_id": "P",
                                  "applies_to": {"service_codes": ["1"]},
                                  "criteria": {"id": "a", "check": {"type": "age", "min": 18}}})

    def test_compile_produces_draft(self):
        tree = {"id": "r", "all_of": [{"id": "age", "citation": "§1", "check": {"type": "age", "min": 18}}]}
        pack = draft_pack(lambda p: json.dumps({"criteria": tree}), text="Adults only.", policy_id="X",
                          version="1", title="t", payer_id="P", service_codes=["1"])
        self.assertEqual(pack["status"], "draft")
        self.assertFalse(pack["auto_approve_eligible"])


class CdsHooksTests(unittest.TestCase):
    def test_order_sign_returns_card_and_coverage_info(self):
        bundle = json.loads((ROOT / "examples/fhir/patient-12345.json").read_text())
        e = Engine.from_paths(ROOT / "examples/policies")  # evidence comes only from prefetch
        hook = {"hook": "order-sign", "context": {"patientId": "12345", "draftOrders": {
            "resourceType": "Bundle", "entry": [{"resource": {"resourceType": "ServiceRequest", "id": "sr1",
                "code": {"coding": [{"system": "http://www.ama-assn.org/go/cpt", "code": "70553"}]}}}]}},
            "prefetch": {"patientBundle": bundle}}
        # pin the service date for a deterministic test
        orig = e.check
        e.check = lambda r, sources=None: orig(PARequest(r.patient_id, r.service_code, r.payer_id,
                                                         service_date=DATE), sources)
        out = handle_hook(e, hook, "ACME")
        self.assertEqual(out["cards"][0]["indicator"], "warning")
        ext = out["systemActions"][0]["resource"]["extension"][0]["extension"]
        self.assertIn({"url": "pa-needed", "valueCode": "auth-needed"}, ext)


class InMemoryTests(unittest.TestCase):
    def test_agent_supplied_bundle(self):
        src = InMemorySource()
        src.add_bundle(json.loads((ROOT / "examples/fhir/patient-67890.json").read_text()))
        e = Engine.from_paths(ROOT / "examples/policies")
        self.assertEqual(e.check(req("67890"), sources=[src]).next_action.code, ActionCode.SUBMIT_REQUEST)


if __name__ == "__main__":
    unittest.main()
