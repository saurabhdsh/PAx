import contextlib
import csv
import io
import json
import tempfile
import unittest
from pathlib import Path

from pax import Engine
from pax import pilot
from pax.cli import main as cli_main

ROOT = Path(__file__).resolve().parent.parent
CASES = ROOT / "examples" / "pilot" / "historical-cases.csv"


def engine():
    return Engine.from_paths(ROOT / "examples" / "policies", ROOT / "examples" / "fhir")


class PilotTests(unittest.TestCase):
    def setUp(self):
        self.results, self.summary = pilot.run_pilot(engine(), pilot.load_cases(CASES), review_minutes=20)
        self.by_id = {r.case_id: r for r in self.results}

    def test_outcome_synonyms(self):
        self.assertEqual(pilot.normalize_outcome("Certified"), pilot.APPROVED)
        self.assertEqual(pilot.normalize_outcome(" not certified "), pilot.DENIED)
        self.assertEqual(pilot.normalize_outcome("RFI"), pilot.PENDED)
        self.assertEqual(pilot.normalize_outcome("withdrawn"), pilot.EXCLUDED)
        self.assertIsNone(pilot.normalize_outcome("escalated?"))

    def test_column_aliases_and_payer_case(self):
        r = self.by_id["C-1005"]  # payer written as "acme", member_id/procedure_code headers
        self.assertEqual((r.patient_id, r.service_code, r.payer_id), ("67890", "70552", "ACME"))
        self.assertEqual(r.extra["reviewer_level"], "medical director")

    def test_labels(self):
        self.assertEqual(self.by_id["C-1002"].label, pilot.AGREE_APPROVE)
        self.assertEqual(self.by_id["C-1001"].label, pilot.AGREE_NOT_CLEAR)
        self.assertEqual(self.by_id["C-1005"].label, pilot.PAX_APPROVE_HUMAN_DENY)
        self.assertEqual(self.by_id["C-1006"].label, pilot.MISSED_EVIDENCE_GAP)
        self.assertEqual(self.by_id["C-1008"].label, pilot.MISSED_CRITERIA)
        self.assertEqual(self.by_id["C-1009"].label, pilot.OUT_OF_SCOPE)
        self.assertEqual(self.by_id["C-1010"].label, pilot.EXCLUDED_LABEL)
        self.assertIn("unrecognised outcome", self.by_id["C-1011"].error)

    def test_headline_metrics(self):
        s = self.summary
        self.assertEqual(s["cases_in_scope"], 8)
        self.assertEqual(s["pax_met_human_denied"], 1)
        self.assertEqual(s["approval_precision_pct"], 66.7)   # 2 approved of 3 PAx-met decided
        self.assertEqual(s["automation_recall_pct"], 50.0)    # 2 cleared of 4 human approvals
        self.assertEqual(s["reviewer_hours_saved"], 0.7)

    def test_shadow_mode_is_reproducible(self):
        again, _ = pilot.run_pilot(engine(), pilot.load_cases(CASES))
        self.assertEqual([r.fingerprint for r in again], [r.fingerprint for r in self.results])

    def test_bad_row_does_not_stop_pilot(self):
        rows = [{"patient_id": "", "service_code": "70553", "payer_id": "ACME", "outcome": "approved"},
                {"patient_id": "67890", "service_code": "70553", "payer_id": "ACME", "outcome": "approved",
                 "service_date": "not-a-date"},
                {"patient_id": "67890", "service_code": "70553", "payer_id": "ACME", "outcome": "approved",
                 "service_date": "2026-12-03"}]
        results, summary = pilot.run_pilot(engine(), rows)
        self.assertEqual([r.label for r in results], [pilot.ERROR, pilot.ERROR, pilot.AGREE_APPROVE])
        self.assertEqual(summary["cases_error"], 2)

    def test_missing_columns_rejected(self):
        with tempfile.NamedTemporaryFile("w", suffix=".csv", delete=False) as f:
            f.write("case_id,patient_id\n1,2\n")
        with self.assertRaises(pilot.CaseFileError):
            pilot.load_cases(f.name)

    def test_jsonl_and_outputs(self):
        with tempfile.TemporaryDirectory() as d:
            src = Path(d) / "cases.jsonl"
            src.write_text(json.dumps({"case_id": "J1", "patient_id": "67890", "service_code": "70553",
                                       "payer_id": "ACME", "service_date": "2026-12-03",
                                       "outcome": "approved"}) + "\n")
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                rc = cli_main(["--policies", str(ROOT / "examples/policies"), "--data", str(ROOT / "examples/fhir"),
                               "pilot", "--cases", str(src), "--out", str(Path(d) / "out"), "--format", "json"])
            self.assertEqual(rc, 0)
            rows = list(csv.DictReader(open(Path(d) / "out" / "cases.csv")))
            self.assertEqual(rows[0]["label"], pilot.AGREE_APPROVE)
            self.assertTrue((Path(d) / "out" / "report.txt").read_text().startswith("PAx shadow pilot report"))
            self.assertEqual(json.loads((Path(d) / "out" / "summary.json").read_text())["cases_total"], 1)


if __name__ == "__main__":
    unittest.main()
