"""Summarize an HL7 validator JSON report (Bundle of OperationOutcome) per file.

    python conformance/summarize.py .conformance/results/<run>.json [--warnings]
Exit code 1 if any file has errors.
"""
import json
import sys
from collections import defaultdict

FILE_EXT = "http://hl7.org/fhir/StructureDefinition/operationoutcome-file"


def outcomes(report):
    if report.get("resourceType") == "OperationOutcome":
        return [report]
    return [e["resource"] for e in report.get("entry", [])]


def main(path, show_warnings=False):
    report = json.load(open(path))
    total_err = 0
    for oo in outcomes(report):
        name = next((e.get("valueString") for e in oo.get("extension", []) if e.get("url") == FILE_EXT), "?")
        by = defaultdict(list)
        for i in oo.get("issue", []):
            by[i["severity"]].append(i)
        errs = by["error"] + by["fatal"]
        total_err += len(errs)
        print(f"{'FAIL' if errs else 'PASS'}  {name.split('/')[-1]:<45} errors={len(errs)} warnings={len(by['warning'])}")
        for i in errs + (by["warning"] if show_warnings else []):
            loc = (i.get("expression") or i.get("location") or ["?"])[0]
            print(f"      [{i['severity']}] {loc}: {i.get('details', {}).get('text', i.get('diagnostics', ''))[:300]}")
    return 1 if total_err else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], "--warnings" in sys.argv))
