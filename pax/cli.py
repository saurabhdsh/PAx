"""`pax` command line: the same engine, callable from scripts and pipelines.

  pax check --patient 12345 --procedure 70553 --payer ACME
  pax requires --procedure 70553 --payer ACME
  pax policies
  pax pilot --cases historical.csv --out pilot-results
  pax serve --dev                       # HTTP service (pip install "pax[server]")
  pax keys create --name ehr-gateway --roles pa:check
"""
from __future__ import annotations

import argparse
import os
import sys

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
    p.add_argument("--fhir-url", default=os.environ.get("PAX_FHIR_URL"),
                   help="read evidence from a FHIR R4 server instead of --data ($PAX_FHIR_URL, token: $PAX_FHIR_TOKEN)")
    p.add_argument("--claims", default=os.environ.get("PAX_CLAIMS_CSV"),
                   help="claims-history CSV used for duplicate-service checks ($PAX_CLAIMS_CSV)")
    p.add_argument("--eligibility", default=os.environ.get("PAX_ELIGIBILITY_CSV"),
                   help="eligibility CSV; coverage is verified on the service date ($PAX_ELIGIBILITY_CSV)")
    p.add_argument("--db", default=os.environ.get("PAX_DB"),
                   help="SQLite file for the audit log and governed policy store ($PAX_DB)")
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

    sv = sub.add_parser("serve", help="run the HTTP service (needs: pip install \"pax[server]\")")
    sv.add_argument("--host", default="127.0.0.1")
    sv.add_argument("--port", type=int, default=8080)
    sv.add_argument("--workers", type=int, default=1)
    sv.add_argument("--dev", action="store_true", help="disable authentication (local development only)")

    k = sub.add_parser("keys", help="manage API keys for the HTTP service")
    ksub = k.add_subparsers(dest="keys_cmd", required=True)
    kc = ksub.add_parser("create", help="generate a key; prints the secret once and a hashed entry for the key file")
    kc.add_argument("--name", required=True, help="identity recorded in audit and policy history")
    kc.add_argument("--roles", required=True, help="comma-separated: pa:check, pa:submit, pa:inquire, um:decide, "
                    "policy:author, policy:approve, audit:read, admin")
    kc.add_argument("--file", help="append the hashed entry to this key file (created if missing)")

    sm = sub.add_parser("smart", help="SMART on FHIR helpers: keys, client registration, test tokens")
    smsub = sm.add_subparsers(dest="smart_cmd", required=True)
    kg = smsub.add_parser("keygen", help="generate a signing key (PAx built-in issuer, or a client's key)")
    kg.add_argument("--out", required=True, help="private key PEM (written with 0600)")
    kg.add_argument("--type", choices=["ec256", "ec384", "rsa"], default="ec384")
    kg.add_argument("--jwks-out", help="also write the public JWKS (give this to the authorization server)")
    rg = smsub.add_parser("register", help="register a Backend Services client with the built-in token endpoint")
    rg.add_argument("--clients", required=True, help="clients JSON file ($PAX_SMART_CLIENTS)")
    rg.add_argument("--client-id", required=True)
    g = rg.add_mutually_exclusive_group(required=True)
    g.add_argument("--jwks-file", help="client's public JWKS")
    g.add_argument("--jwks-uri", help="URL where the client publishes its JWKS")
    rg.add_argument("--scopes", required=True, help='space-separated, e.g. "system/Claim.c system/Claim.r"')
    tk = smsub.add_parser("token", help="get an access token as a Backend Services client (for testing)")
    tk.add_argument("--token-url", required=True)
    tk.add_argument("--client-id", required=True)
    tk.add_argument("--key", required=True, help="client private key PEM")
    tk.add_argument("--scope", default="")

    a = p.parse_args(argv)

    if a.cmd == "smart":
        return _smart(a)
    if a.cmd == "keys":
        return _keys(a)
    if a.cmd == "serve":
        return _serve(a)

    from .config import Settings, build_runtime
    uses_patient_data = a.cmd in ("check", "pilot")
    settings = Settings.from_env(
        policies=a.policies,
        data=a.data if uses_patient_data and not a.fhir_url else "",
        fhir_url=a.fhir_url if uses_patient_data else None,
        claims_csv=a.claims if uses_patient_data else None,
        eligibility_csv=a.eligibility if uses_patient_data else None,
        db=a.db)
    if not uses_patient_data:
        settings.data = settings.fhir_url = settings.claims_csv = settings.eligibility_csv = None
    engine = build_runtime(settings).engine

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


def _keys(a) -> int:
    import json
    from pathlib import Path
    from .server.auth import generate_key
    try:
        key, entry = generate_key(a.name, [r.strip() for r in a.roles.split(",") if r.strip()])
    except ValueError as e:
        print(f"pax keys: {e}", file=sys.stderr)
        return 2
    if a.file:
        path = Path(a.file)
        data = json.loads(path.read_text()) if path.exists() else {"keys": []}
        if any(e["name"] == a.name for e in data["keys"]):
            print(f"pax keys: a key named {a.name!r} already exists in {path}", file=sys.stderr)
            return 2
        data["keys"].append(entry)
        path.write_text(json.dumps(data, indent=2) + "\n")
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        print(f"Added {a.name} ({', '.join(entry['roles'])}) to {path}", file=sys.stderr)
    else:
        print(json.dumps(entry), file=sys.stderr)
    print(f"API key for {a.name} (shown once, store it in your secret manager):", file=sys.stderr)
    print(key)
    return 0


def _serve(a) -> int:
    try:
        import uvicorn  # noqa: F401
        import fastapi  # noqa: F401
    except ImportError:
        print('pax serve needs the server extras:  pip install -e ".[server]"', file=sys.stderr)
        return 2
    import uvicorn
    if a.dev:
        os.environ["PAX_DEV"] = "1"
        os.environ.setdefault("PAX_DATA", DEFAULT_DATA)
        os.environ.setdefault("PAX_POLICIES", DEFAULT_POLICIES)
        os.environ.setdefault("PAX_DB", "pax-dev.db")
        payer = os.path.join(os.path.dirname(DEFAULT_POLICIES), "payer")
        if os.path.isdir(payer):
            os.environ.setdefault("PAX_CLAIMS_CSV", os.path.join(payer, "claims.csv"))
            os.environ.setdefault("PAX_ELIGIBILITY_CSV", os.path.join(payer, "eligibility.csv"))
        print("DEV MODE: authentication disabled, sample data loaded, audit in ./pax-dev.db. "
              "Never use --dev in production.", file=sys.stderr)
    import logging
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    uvicorn.run("pax.server.app:app_from_env", factory=True, host=a.host, port=a.port, workers=a.workers,
                access_log=False, log_level="info")
    return 0


def _smart(a) -> int:
    import json
    from pathlib import Path
    try:
        from .server import smart as S
    except ImportError:
        print('pax smart needs the server extras:  pip install -e ".[server]"', file=sys.stderr)
        return 2
    if a.smart_cmd == "keygen":
        key = S.generate_private_key(a.type)
        out = Path(a.out)
        out.write_bytes(S.private_pem(key))
        os.chmod(out, 0o600)
        jwks = {"keys": [S.public_jwk(key)]}
        if a.jwks_out:
            Path(a.jwks_out).write_text(json.dumps(jwks, indent=2) + "\n")
        print(f"Wrote {out} (private, keep secret)" + (f" and {a.jwks_out} (public)" if a.jwks_out else ""),
              file=sys.stderr)
        print(json.dumps(jwks, indent=2))
        return 0
    if a.smart_cmd == "register":
        path = Path(a.clients)
        data = json.loads(path.read_text()) if path.exists() else {"clients": []}
        data["clients"] = [c for c in data["clients"] if c["client_id"] != a.client_id]
        entry = {"client_id": a.client_id, "scopes": a.scopes.split()}
        if a.jwks_file:
            entry["jwks"] = json.loads(Path(a.jwks_file).read_text())
        else:
            entry["jwks_uri"] = a.jwks_uri
        data["clients"].append(entry)
        path.write_text(json.dumps(data, indent=2) + "\n")
        print(f"Registered {a.client_id} with scopes: {a.scopes}", file=sys.stderr)
        return 0
    # token
    import urllib.error
    import urllib.parse
    import urllib.request
    key = S.load_private_key(a.key)
    form = {"grant_type": "client_credentials", "client_assertion_type": S.ASSERTION_TYPE,
            "client_assertion": S.client_assertion(a.client_id, key, a.token_url)}
    if a.scope:
        form["scope"] = a.scope
    req = urllib.request.Request(a.token_url, data=urllib.parse.urlencode(form).encode(), method="POST",
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            print(resp.read().decode())
        return 0
    except urllib.error.HTTPError as e:
        print(f"pax smart token: HTTP {e.code}: {e.read().decode()}", file=sys.stderr)
        return 1
