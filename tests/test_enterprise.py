"""Payer data connectors, audit log and governed policy store (standard library only)."""
import copy
import json
import sqlite3
import tempfile
import unittest
from datetime import date
from pathlib import Path

from pax import ActionCode, Engine, PARequest, Perspective, Status
from pax.audit import SqliteAuditLog
from pax.config import Settings, build_runtime
from pax.payer_data import (ClaimsHistorySource, CoverageStatus, CsvEligibility, EligibilityResult,
                            FhirCoverageEligibility, procedures_from_eob)
from pax.policy import PolicyRegistry
from pax.policy_store import ACTIVE, DRAFT, REJECTED, SUPERSEDED, PolicyStore, WorkflowError, build_registry
from pax.sources import FhirBundleSource, InMemorySource

ROOT = Path(__file__).resolve().parent.parent
EX = ROOT / "examples"
DRAFT_PACK = json.loads((EX / "policy-drafts" / "acme-adx-204-v6.3-draft.json").read_text())


def engine(**kw):
    return Engine(PolicyRegistry.from_path(EX / "policies"), [FhirBundleSource(EX / "fhir")] + kw.pop("extra", []), **kw)


def payer_check(e, patient, code="70553"):
    return e.check(PARequest(patient, code, "ACME", Perspective.PAYER, service_date="2026-12-03"))


class ClaimsHistoryTests(unittest.TestCase):
    def test_claims_csv_catches_duplicate_mri_the_ehr_missed(self):
        self.assertEqual(payer_check(engine(), "12345").criteria.children[3].status, Status.MET)
        d = payer_check(engine(extra=[ClaimsHistorySource.from_csv(EX / "payer/claims.csv")]), "12345")
        dup = next(c for c in d.criteria.children if c.id == "no-duplicate")
        self.assertEqual(dup.status, Status.NOT_MET)
        self.assertEqual(dup.evidence[0].resource_id, "claim-CLM-88120-1")
        self.assertEqual(d.next_action.code, ActionCode.ROUTE_TO_CLINICAL_REVIEW)  # never a denial

    def test_void_claims_ignored(self):
        src = ClaimsHistorySource.from_csv(EX / "payer/claims.csv")
        codes = [p["code"]["coding"][0]["code"] for p in src.resources("67890", "Procedure")]
        self.assertNotIn("70551", codes)
        self.assertEqual(src.resources("67890", "Condition"), [])

    def test_eob_conversion_and_source(self):
        eob = {"resourceType": "ExplanationOfBenefit", "id": "e1", "status": "active",
               "patient": {"reference": "Patient/67890"}, "billablePeriod": {"start": "2026-10-01"},
               "item": [{"productOrService": {"coding": [{"code": "70553"}]}}]}
        procs = procedures_from_eob(eob)
        self.assertEqual(procs[0]["performedDateTime"], "2026-10-01")
        self.assertEqual(procedures_from_eob(dict(eob, status="entered-in-error")), [])
        d = payer_check(engine(extra=[ClaimsHistorySource(eob_source=InMemorySource([eob]))]), "67890")
        self.assertEqual(d.determination, Status.NOT_MET)


class EligibilityTests(unittest.TestCase):
    def setUp(self):
        self.csv = CsvEligibility(EX / "payer/eligibility.csv")

    def test_csv_statuses(self):
        self.assertEqual(self.csv.check("12345", "acme", date(2026, 12, 3)).status, CoverageStatus.ACTIVE)
        self.assertEqual(self.csv.check("67890", "ACME", date(2030, 1, 1)).status, CoverageStatus.ACTIVE)  # open-ended
        r = self.csv.check("24680", "ACME", date(2026, 12, 3))
        self.assertEqual(r.status, CoverageStatus.INACTIVE)
        self.assertIn("outside the coverage period", r.reason)
        self.assertEqual(self.csv.check("12345", "OTHER", date(2026, 12, 3)).status, CoverageStatus.UNKNOWN)

    def test_inactive_coverage_gates_action_both_sides(self):
        e = engine(eligibility=self.csv)
        d = payer_check(e, "24680")
        self.assertEqual(d.next_action.code, ActionCode.VERIFY_ELIGIBILITY)
        self.assertEqual(d.eligibility["status"], "INACTIVE")
        prov = e.check(PARequest("24680", "70553", "ACME", Perspective.PROVIDER, service_date="2026-12-03"))
        self.assertEqual(prov.next_action.code, ActionCode.VERIFY_ELIGIBILITY)

    def test_unknown_coverage_never_auto_approves(self):
        class Nobody:  # eligibility source with no record for anyone
            name = "none"

            def check(self, patient_id, payer_id, as_of):
                return EligibilityResult(CoverageStatus.UNKNOWN, "No coverage record.", payer_id)
        self.assertEqual(payer_check(engine(), "67890").next_action.code, ActionCode.APPROVE_ELIGIBLE)
        self.assertEqual(payer_check(engine(eligibility=Nobody()), "67890").next_action.code,
                         ActionCode.VERIFY_ELIGIBILITY)

    def test_active_coverage_keeps_action_and_changes_fingerprint_only_when_configured(self):
        plain = payer_check(engine(), "67890")
        gated = payer_check(engine(eligibility=self.csv), "67890")
        self.assertEqual(gated.next_action.code, ActionCode.APPROVE_ELIGIBLE)
        self.assertIsNone(plain.eligibility)
        self.assertNotEqual(plain.fingerprint, gated.fingerprint)
        self.assertEqual(plain.fingerprint, payer_check(engine(), "67890").fingerprint)

    def test_fhir_coverage(self):
        cov = {"resourceType": "Coverage", "id": "cov1", "status": "active", "beneficiary": {"reference": "Patient/p1"},
               "payor": [{"identifier": {"value": "ACME"}}], "period": {"start": "2026-01-01", "end": "2026-06-30"},
               "class": [{"type": {"coding": [{"code": "plan"}]}, "value": "GOLD"}]}
        chk = FhirCoverageEligibility(InMemorySource([cov]))
        ok = chk.check("p1", "ACME", date(2026, 3, 1))
        self.assertEqual((ok.status, ok.plan_id, ok.reference), (CoverageStatus.ACTIVE, "GOLD", "Coverage/cov1"))
        self.assertEqual(chk.check("p1", "ACME", date(2026, 7, 1)).status, CoverageStatus.INACTIVE)


class AuditTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "audit.db"
        self.log = SqliteAuditLog(self.path)
        e = engine(audit_sink=self.log)
        self.ids = [payer_check(e, p).decision_id for p in ("12345", "67890", "24680")]

    def tearDown(self):
        self.log.close()
        self.tmp.cleanup()

    def test_append_get_list_verify(self):
        self.assertEqual(self.log.count(), 3)
        self.assertEqual(self.log.get(self.ids[1])["next_action"]["code"], "APPROVE_ELIGIBLE")
        rows = self.log.list(limit=10, payer_id="acme")
        self.assertEqual(len(rows), 3)
        self.assertNotIn("body", rows[0])  # index has no patient data
        self.assertTrue(self.log.verify()["ok"])

    def test_update_and_delete_are_blocked(self):
        with self.assertRaises(sqlite3.DatabaseError):
            self.log._db.execute("UPDATE pax_decisions SET action='X'")
        with self.assertRaises(sqlite3.DatabaseError):
            self.log._db.execute("DELETE FROM pax_decisions")

    def test_tampering_is_detected(self):
        raw = sqlite3.connect(self.path)
        raw.execute("DROP TRIGGER pax_decisions_no_update")
        raw.execute("UPDATE pax_decisions SET body = replace(body, 'APPROVE_ELIGIBLE', 'DENIED') WHERE seq = 2")
        raw.commit()
        raw.close()
        v = SqliteAuditLog(self.path).verify()
        self.assertFalse(v["ok"])
        self.assertEqual(v["first_bad_seq"], 2)


class PolicyStoreTests(unittest.TestCase):
    def setUp(self):
        self.store = PolicyStore(":memory:")

    def test_full_lifecycle_with_four_eyes_and_tests(self):
        s = self.store.submit(DRAFT_PACK, "author-amy", "v6.3 draft")
        self.assertEqual(s["status"], DRAFT)
        with self.assertRaises(WorkflowError) as ctx:
            self.store.approve("ADX-204", "6.3", "author-amy")
        self.assertIn("four-eyes", str(ctx.exception))
        out = self.store.approve("ADX-204", "6.3", "dr-lee", "committee 2026-12")
        self.assertEqual(out["status"], ACTIVE)
        self.assertTrue(all(t["passed"] for t in out["tests"]) and len(out["tests"]) == 3)
        reg = build_registry(EX / "policies", self.store)
        self.assertEqual(reg.lookup("ACME", "70553").version, "6.3")
        events = [h["event"] for h in self.store.history("ADX-204")]
        self.assertEqual(events, ["SUBMITTED", "APPROVED"])

    def test_newer_approval_supersedes(self):
        self.store.submit(DRAFT_PACK, "a", None)
        self.store.approve("ADX-204", "6.3", "b")
        v64 = copy.deepcopy(DRAFT_PACK)
        v64["version"] = "6.4"
        self.store.submit(v64, "a", None)
        self.store.approve("ADX-204", "6.4", "b")
        self.assertEqual(self.store.get("ADX-204", "6.3")["status"], SUPERSEDED)
        self.assertEqual([p.version for p in self.store.active_packs()], ["6.4"])

    def test_failing_regression_case_blocks_approval_and_is_recorded(self):
        bad = copy.deepcopy(DRAFT_PACK)
        bad["version"] = "9.9"
        bad["tests"][0]["expect"]["action"] = "PEND_FOR_INFORMATION"
        self.store.submit(bad, "a", None)
        with self.assertRaises(WorkflowError) as ctx:
            self.store.approve("ADX-204", "9.9", "b")
        self.assertEqual(sum(not t["passed"] for t in ctx.exception.detail), 1)
        self.assertEqual(self.store.get("ADX-204", "9.9")["status"], DRAFT)
        self.assertEqual(self.store.history("ADX-204", "9.9")[-1]["event"], "APPROVAL_BLOCKED")

    def test_validation_duplicates_reject_and_required_tests(self):
        with self.assertRaises(WorkflowError):
            self.store.submit({"policy_id": "X"}, "a")
        broken = copy.deepcopy(DRAFT_PACK)
        broken["version"] = "7.0"
        broken["criteria"]["all_of"][0].pop("citation")
        with self.assertRaises(WorkflowError):
            self.store.submit(broken, "a")
        self.store.submit(DRAFT_PACK, "a")
        with self.assertRaises(WorkflowError):
            self.store.submit(DRAFT_PACK, "a")
        self.assertEqual(self.store.reject("ADX-204", "6.3", "b", "needs citations")["status"], REJECTED)
        strict = PolicyStore(":memory:", require_tests=True)
        no_tests = {k: v for k, v in DRAFT_PACK.items() if k != "tests"}
        strict.submit(no_tests, "a")
        with self.assertRaises(WorkflowError):
            strict.approve("ADX-204", "6.3", "b")


class RuntimeTests(unittest.TestCase):
    def test_build_runtime_wires_everything(self):
        with tempfile.TemporaryDirectory() as d:
            rt = build_runtime(Settings(policies=str(EX / "policies"), data=str(EX / "fhir"),
                                        claims_csv=str(EX / "payer/claims.csv"),
                                        eligibility_csv=str(EX / "payer/eligibility.csv"), db=f"{d}/pax.db"))
            dec = payer_check(rt.engine, "24680")
            self.assertEqual(dec.next_action.code, ActionCode.VERIFY_ELIGIBILITY)
            self.assertEqual(rt.audit.get(dec.decision_id)["decision_id"], dec.decision_id)
            rt.policy_store.submit(DRAFT_PACK, "a")
            rt.policy_store.approve("ADX-204", "6.3", "b")
            rt.reload_policies()
            self.assertEqual(rt.engine.policies.lookup("ACME", "70553").version, "6.3")
            rt.audit.close()
            rt.policy_store.close()


if __name__ == "__main__":
    unittest.main()
