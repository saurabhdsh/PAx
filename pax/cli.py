"""`pax` command line: the same engine, callable from scripts and pipelines.

  pax check --patient 12345 --procedure 70553 --payer ACME
  pax requires --procedure 70553 --payer ACME
  pax policies
  pax pilot --cases historical.csv --out pilot-results
"""
from __future__ import annotations

import argparse
import os
import sys

from .engine import Engine
from .explain import to_json, to_text
from .models import PARequest, Perspective, Requirement

def _default(env: str, rel: str) -> str:
    """$ENV, else ./rel, else the bundled examples next to the package (so `pax` works from any folder)."""
    if os.environ.get(env):
        return os.environ[env]
    if os.path.exists(rel):
        return rel
    bundled = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), rel)
    return bundled if os.path.exists(bundled) else rel


DEFAULT_POLICIES = _default("PAX_POLICIES", "examples/policies")
DEFAULT_DATA = _default("PAX_DATA", "examples/fhir")


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if not argv or argv[0] in ("interactive", "-i", "--interactive"):
        from .interactive import run
        return run(DEFAULT_POLICIES, DEFAULT_DATA)

    p = argparse.ArgumentParser(prog="pax", description="PAx — Prior Authorization Intelligence Runtime. "
                                "Run `pax` with no arguments for the interactive mode.")
    p.add_argument("--policies", default=DEFAULT_POLICIES, help="policy pack file or directory ($PAX_POLICIES)")
    p.add_argument("--data", default=DEFAULT_DATA, help="FHIR bundle file or directory ($PAX_DATA)")
    p.add_argument("--fhir-url", help="read evidence from a FHIR R4 server instead of --data")
    sub = p.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("check", help="full inference: requirement, criteria, next action, trace")
    c.add_argument("--patient", required=True)
    c.add_argument("--procedure", required=True, help="CPT/HCPCS code")
    c.add_argument("--payer", required=True)
    c.add_argument("--perspective", choices=[x.value for x in Perspective], default="provider")
    c.add_argument("--date", help="service date (YYYY-MM-DD); default today")
    c.add_argument("--format", choices=["text", "json"], default="text")

    r = sub.add_parser("requires", help="is PA required? (no patient data touched)")
    r.add_argument("--procedure", required=True)
    r.add_argument("--payer", required=True)

    sub.add_parser("policies", help="list loaded policy packs")

    pl = sub.add_parser("pilot", help="shadow pilot: replay historical cases and measure agreement with reviewers")
    pl.add_argument("--cases", required=True, help="CSV / JSONL of historical cases "
                    "(case_id, patient_id, service_code, payer_id, service_date, outcome)")
    pl.add_argument("--out", help="folder for report.txt, summary.json and cases.csv")
    pl.add_argument("--review-minutes", type=float, help="average manual review minutes per case, to estimate time saved")
    pl.add_argument("--format", choices=["text", "json"], default="text")

    a = p.parse_args(argv)

    if a.cmd in ("check", "pilot") and a.fhir_url:
        from .policy import PolicyRegistry
        from .sources import FhirServerSource
        engine = Engine(PolicyRegistry.from_path(a.policies),
                        [FhirServerSource(a.fhir_url, os.environ.get("PAX_FHIR_TOKEN"))])
    else:
        engine = Engine.from_paths(a.policies, a.data if a.cmd in ("check", "pilot") else None)

    if a.cmd == "requires":
        req = engine.requires_pa(a.payer, a.procedure)
        pack = engine.policies.lookup(a.payer, a.procedure)
        print(req.value + (f"  ({pack.policy_id} v{pack.version})" if pack else ""))
        return 0 if req != Requirement.UNKNOWN else 2

    if a.cmd == "policies":
        seen = set()
        for (payer, code), pack in sorted(engine.policies._index.items()):
            key = (pack.policy_id, pack.version)
            if key in seen:
                continue
            seen.add(key)
            print(f"{pack.payer_id:<8} {pack.policy_id} v{pack.version:<6} {', '.join(pack.service_codes):<20} {pack.title}")
        return 0

    if a.cmd == "pilot":
        import json as _json
        from .pilot import CaseFileError, load_cases, render_report, run_pilot, write_outputs
        try:
            cases = load_cases(a.cases)
        except CaseFileError as e:
            print(f"pax pilot: {e}", file=sys.stderr)
            return 2
        results, summary = run_pilot(engine, cases, a.review_minutes)
        report = render_report(summary, results)
        print(_json.dumps(summary, indent=2) if a.format == "json" else report)
        if a.out:
            out = write_outputs(a.out, results, summary, report)
            print(f"\nWrote {out}/report.txt, summary.json, cases.csv", file=sys.stderr)
        return 0

    decision = engine.check(PARequest(a.patient, a.procedure, a.payer, Perspective(a.perspective),
                                      service_date=a.date))
    print(to_json(decision) if a.format == "json" else to_text(decision))
    return 0


if __name__ == "__main__":
    sys.exit(main())
