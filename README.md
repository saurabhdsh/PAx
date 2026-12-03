# PAx — Prior Authorization Intelligence Runtime

**One engine. A simpler path to care.**

PAx is not another PA application with AI on a frontend and backend. It is the
**inference layer itself**, packaged so payer and provider applications or
agents call it **inside their own runtime**: connect your data and policy
sources, call PAx from code, a CLI, a workflow or an agent, and use the PA
intelligence where you need it. There is no PAx UI, and no new application layer.

```
 Understand policy  →  Assemble evidence  →  Infer next action  →  Explain every decision
   (policy packs)      (your FHIR data)       (provider | payer)     (cited decision trace)
```

## Quick start

```bash
cd PAx
python3 -m pax          # interactive mode: pick patient, procedure and view from menus
python3 -m pax check --patient 12345 --procedure 70553 --payer ACME --date 2026-12-03
python3 -m pax check --patient 12345 --procedure 70553 --payer ACME --date 2026-12-03 --perspective payer --format json
python3 -m pax requires --procedure 70553 --payer ACME
python3 -m pax pilot --cases examples/pilot/historical-cases.csv --review-minutes 20
python3 -m unittest discover -s tests        # 94 tests (server tests need .[test])
```

## Shadow pilot: prove it on historical cases first

Before PAx touches a live case, replay 6–12 months of a payer's past PA decisions
through it and measure agreement with what reviewers actually decided. Nothing is
written to any system.

```bash
pax pilot --cases historical.csv --data /path/to/fhir --review-minutes 20 --out pilot-results
```

Input: one row per case, `case_id, patient_id, service_code, payer_id, service_date, outcome`
(CSV or JSONL; common aliases such as `member_id`, `procedure_code`, `final_decision` work;
extra columns are carried through). Outcomes like approved / certified, denied / not certified,
pended / RFI, withdrawn are recognised.

| Metric | Question it answers |
|---|---|
| **Approval precision** | When PAx found every criterion met, how often did a human approve? (safety) |
| **PAx met / human denied** | The cases a clinician must review before anything is automated |
| **Automation recall** | What share of human approvals PAx could have cleared |
| **Missing evidence / unmet criteria** | Where PAx lacked data the reviewer had, or where policy and practice diverge |

Outputs `report.txt`, `summary.json` and `cases.csv` (per-case label, PAx action, missing
items, fingerprint). Also available from the interactive menu.

The core runtime has **no dependencies** (Python ≥ 3.10, standard library only).
`pip install -e .` adds the `pax`, `paxi` and `pax-mcp` commands.

> **macOS note:** macOS ships its own `/bin/pax` (an archiver). If the virtualenv
> isn't active, typing `pax` runs that instead and just sits on a blank screen
> (press Ctrl-C). Use `paxi`, activate the venv (`source .venv/bin/activate`),
> or run `python3 -m pax`.

## Run as a service

```bash
pip install -e ".[server]"
pax serve --dev                       # http://127.0.0.1:8080/docs — auth off, sample data, local audit DB
```

Production: give every system and person its own API key (only SHA-256 hashes are stored),
then run the container inside your network.

```bash
pax keys create --name ehr-gateway --roles pa:check        --file keys.json
pax keys create --name amy-policy  --roles policy:author   --file keys.json
pax keys create --name dr-lee      --roles policy:approve  --file keys.json
pax keys create --name compliance  --roles audit:read      --file keys.json
pax keys create --name ehr-pas     --roles pa:submit       --file keys.json
pax keys create --name um-platform --roles um:decide       --file keys.json

docker build -t pax .
docker run -p 8080:8080 -v $PWD/keys.json:/run/secrets/keys.json:ro -v pax-data:/data \
  -e PAX_API_KEYS_FILE=/run/secrets/keys.json \
  -e PAX_FHIR_URL=https://cdr.payer.internal/fhir/r4 -e PAX_FHIR_TOKEN=... \
  -e PAX_CLAIMS_FHIR=1 -e PAX_ELIGIBILITY_FHIR=1 pax
```

| Endpoint | Role | Purpose |
|---|---|---|
| `POST /v1/requires` | `pa:check` | Is PA required? (no patient data) |
| `POST /v1/check`, `/v1/check/batch` | `pa:check` | Full decision + cited trace; optional inline FHIR `bundle` |
| `GET/POST /cds-services…` | `pa:check` | CDS Hooks `order-sign` / Da Vinci CRD |
| `POST /v1/policies` | `policy:author` | Submit a draft policy pack |
| `POST /v1/policies/{id}/versions/{v}/approve·reject·retire` | `policy:approve` | Governance; goes live without restart |
| `GET /v1/decisions[/{id}]`, `/v1/audit/verify` | `audit:read` | Audit log and hash-chain verification |
| `POST /fhir/Questionnaire/$questionnaire-package` | `pa:check` | Da Vinci DTR: Questionnaire + PAx-prefilled response |
| `POST /fhir/Claim/$submit`, `/fhir/Claim/$inquire` | `pa:submit` | Da Vinci PAS submission and status |
| `POST /x12/278` | `pa:submit` | X12 278 request in, 278 response out |
| `GET /v1/cases[/{id}]` | `um:decide` / `audit:read` | Case queue (filter `status`, `overdue`) and detail |
| `POST /v1/cases/{id}/determination` | `um:decide` | Reviewer's decision from the UM platform |
| `GET /v1/reports/cms-prior-auth` | `audit:read` | CMS-0057-F metrics, standard vs expedited |
| `GET /health`, `/ready`, `/metrics`, `/version` | none | Probes and Prometheus metrics (no PHI) |

Configuration is environment variables (`PAX_POLICIES`, `PAX_DATA`, `PAX_FHIR_URL`, `PAX_FHIR_TOKEN`,
`PAX_CLAIMS_CSV`, `PAX_CLAIMS_FHIR`, `PAX_ELIGIBILITY_CSV`, `PAX_ELIGIBILITY_FHIR`, `PAX_DB`,
`PAX_API_KEYS_FILE`, `PAX_REQUIRE_POLICY_TESTS`, `PAX_CDS_PAYER_ID`, `PAX_AUTO_CERTIFY`,
`PAX_UM_WEBHOOK_URL`, `PAX_UM_WEBHOOK_SECRET`); see `pax/config.py`.
The same flags work on the CLI: `pax --claims … --eligibility … --db … check …`.

## Authentication: SMART on FHIR / OAuth 2.0

PAx is an OAuth 2.0 **resource server**: it validates SMART access tokens (JWT) from the
payer's authorization server (signature via JWKS with key rotation, `iss`, `aud`, expiry,
algorithm allow-list). The same mechanism gives staff single sign-on.

```bash
PAX_PUBLIC_BASE_URL=https://pax.payer.example \
PAX_OAUTH_ISSUER=https://login.payer.example/ PAX_OAUTH_JWKS_URL=https://login.payer.example/keys \
PAX_OAUTH_AUDIENCE=api://pax PAX_OAUTH_ROLES_CLAIM=roles   pax serve --host 0.0.0.0
```

| Token carries | PAx role |
|---|---|
| `system/Claim.c` (v1 `Claim.write`) | `pa:submit` — PAS `$submit`, X12 278 |
| `system/Claim.r`, `ClaimResponse.r` | `pa:inquire` — PAS `$inquire` |
| `system/Questionnaire.r` | `pa:check` — DTR, CRD, checks |
| a role name as scope, or in the roles claim (`um:decide`, `policy:approve`, …) | that role |

`patient/` scopes grant nothing: these are system-to-system payer APIs. API keys still work
alongside tokens (e.g. for the UM platform) and resolve to the same roles.

**Built-in token endpoint for pilots** (SMART Backend Services: `client_credentials` +
`private_key_jwt`, RS384/ES384 assertions, jti replay protection, 5-minute tokens):

```bash
pax smart keygen   --out pax-issuer.pem --type ec256                       # PAx signing key
pax smart keygen   --out ehr.pem --jwks-out ehr.jwks                        # the EHR's key pair
pax smart register --clients clients.json --client-id riverside-ehr \
                   --jwks-file ehr.jwks --scopes "system/Claim.c system/Claim.r system/Questionnaire.r"
PAX_SMART_BUILTIN=1 PAX_SMART_SIGNING_KEY=pax-issuer.pem PAX_SMART_CLIENTS=clients.json pax serve
pax smart token --token-url http://127.0.0.1:8080/oauth/token --client-id riverside-ehr --key ehr.pem
```

Discovery: `GET /.well-known/smart-configuration` (also under `/fhir/`) and
`GET /fhir/metadata` (CapabilityStatement with the SMART security service and oauth-uris).
`PAX_CORS_ORIGINS` enables CORS for browser-based SMART apps.

## CMS-0057-F prior authorization API

```
 EHR ──CRD (CDS Hooks)──▶ is PA needed? what's missing?
 EHR ──DTR $questionnaire-package──▶ Questionnaire from the policy pack, prefilled by PAx
 EHR ──PAS Claim/$submit──▶ PAx evaluates ──▶ case (due 72 h expedited / 7 days standard)
 clearinghouse ──X12 278──▶ same pipeline ──▶ 278 response (HCR per service)
                                 │ signed webhook                      ▲ Claim/$inquire
                                 ▼                                     │
                     UM platform ──determination──▶ PAx case ──▶ ClaimResponse / 278
```

- **DTR** (`pax.dtr`): the Questionnaire is generated from the same approved policy pack
  the engine decides against, so the form and the decision never drift. PAx prefills the
  answers it has evidence for (marked `information-origin: auto`) and leaves the rest
  for the provider. Provider answers come back as **attestations**: evidence labelled
  as such. An item met only by attestation goes to a clinician unless the policy sets
  `"auto_approve_on_attestation": true`.
- **PAS** (`pax.pas`): `Claim/$submit` parses the bundle, maps the EHR patient to the payer
  member (Coverage.subscriberId), evaluates each item and opens a case. A pend returns a
  `CommunicationRequest` listing exactly what is missing. Resubmitting the same Claim
  identifier re-evaluates the open case. Review actions use X12 306 codes. **PAx never
  returns A3 (not certified)**: only a human determination can.
- **Auto-certification is off by default.** `PAX_AUTO_CERTIFY=1` certifies submissions
  whose criteria are all met by evidence under a policy marked `auto_approve_eligible`.
  Otherwise they wait for clinician sign-off with PAx's evidence summary.
- **X12 278** (`pax.x12`): a pragmatic bridge for pilots. In production put a certified
  EDI translator (TA1/999, full loop validation) in front.
- **Cases** (`pax.cases`): deadlines, an append-only case history, and reviewer
  determinations. Denials must come from a physician or medical director (configurable) with a
  specific reason of 20+ characters; approvals get an authorization number.
- **UM platform** (`pax.um`): every case change goes to an outbox and is delivered to
  `PAX_UM_WEBHOOK_URL`, signed with HMAC-SHA256 (`X-PAx-Signature` over
  `"<timestamp>.<body>"`), retried in order. Receivers can use `pax.um.verify`.
- **Reporting**: `GET /v1/reports/cms-prior-auth` gives approval/denial rates, decision
  times and on-time percentages for standard and expedited requests.

Samples: `examples/pas/` (initial submission and a resubmission with the missing note),
`examples/pas/hl7-official/` (the PAS IG's own example requests, CC0),
`examples/x12/278-request-67890.x12`.

PAS updates (`Claim.related`) re-evaluate the original case; `certificationType` 3 cancels a
line (all lines cancelled cancels the case). `PAX_PAYER_ALIASES` maps insurer identifiers on
the wire (e.g. `{"1234567893": "ACME"}`) to PAx payer ids.

**Conformance:** every FHIR artifact PAx emits passes the official HL7 validator with zero
errors against PAS 2.2.1 / DTR 2.2.0 and against the CMS-recommended 2.0.1 versions
(`PAX_DAVINCI_VERSION=2.0`). See [`conformance/`](conformance/README.md).

## Payer data

- **Claims history** (`ClaimsHistorySource`): paid claim lines from a CSV extract or FHIR
  `ExplanationOfBenefit` become `Procedure` evidence, so "no duplicate MRI in 6 months" sees
  services the EHR never sent. Void and reversed lines are ignored.
- **Eligibility** (`CsvEligibility`, `FhirCoverageEligibility`): coverage is checked on the
  service date. Inactive coverage → `VERIFY_ELIGIBILITY`; unverifiable coverage is never
  auto-approved. Still never a denial.

## Governance and audit

- **Policy store** (`PolicyStore`): draft → approve → active, with validation on submit,
  four-eyes approval (approver ≠ submitter), regression cases embedded in the pack
  (`"tests": [...]`, run on approval, failures block it), supersede/retire, and an
  append-only history. See `examples/policy-drafts/`.
- **Audit log** (`SqliteAuditLog`): every decision appended with a SHA-256 hash chain;
  UPDATE/DELETE blocked by triggers; `verify()` detects any tampering. The file holds PHI:
  keep it on encrypted storage.

## Ways to call the engine

| Surface | Use it from | Entry point |
|---|---|---|
| Python SDK (in-process) | payer adjudication, UM platforms, EHR integrations, batch jobs | `from pax import Engine, PARequest` |
| CLI | scripts, pipelines, ops | `pax check …` |
| MCP tools | payer and provider AI agents (Claude, Copilot Studio, custom agents) | `pax-mcp` → `pax_requires_pa`, `pax_check`, `pax_explain_policy` |
| CDS Hooks / Da Vinci CRD adapter | EHR order-sign workflow, inside the payer's existing CRD service | `pax.adapters.cds_hooks.handle_hook` |

```python
from pax import Engine, PARequest, Perspective, to_text

engine = Engine.from_paths(policies="examples/policies", data="examples/fhir")
d = engine.check(PARequest("12345", "70553", "ACME", Perspective.PROVIDER, service_date="2026-12-03"))
d.requirement          # Requirement.REQUIRED
d.next_action.code     # ActionCode.GATHER_DOCUMENTATION
d.missing              # ['Neurological examination']
print(to_text(d))      # cited decision trace
```

Bring your own data: `FhirServerSource(base_url, token)`, `FhirBundleSource(path)`,
`InMemorySource()` for bundles an agent or CDS prefetch already holds, or any
object with `resources(patient_id, resource_type)`.

Bring your own model: `LLMExtractor(complete=your_fn)` lets the host's model find
evidence in notes. The engine discards any excerpt that does not appear verbatim
in the note, and the model never makes the decision.

## Design guarantees

- **Deterministic decisions.** Criteria are evaluated by rules from a versioned,
  human-approved policy pack. AI drafts packs offline (`pax.compile`) and locates
  evidence in notes; it never decides.
- **Tri-state logic.** MET / NOT_MET / UNKNOWN. Missing evidence is UNKNOWN, never a denial.
- **No auto-denial.** The payer side can return APPROVE_ELIGIBLE, PEND_FOR_INFORMATION
  or ROUTE_TO_CLINICAL_REVIEW. Adverse outcomes always go to a licensed clinician.
- **Explainable.** Every leaf cites a policy section and the exact FHIR resource or
  note excerpt it relied on.
- **Reproducible.** A SHA-256 fingerprint over request, policy version and digest,
  evidence resource versions and engine version. The same inputs always give the same fingerprint.
- **PHI stays home.** PAx runs in the host's process and stores nothing. Use `audit_sink` to send decisions to your own immutable log.

## Layout

```
pax/
  models.py        data contracts (PARequest, Decision, CriterionResult, NextAction…)
  policy.py        policy pack grammar, validation, registry
  sources.py       FHIR data sources (server, bundle, in-memory)
  extractors.py    note evidence extractors (keyword, LLM with grounding guard)
  evaluator.py     evidence assembly + tri-state criteria evaluation
  inference.py     next action by perspective (provider | payer)
  explain.py       text / JSON / markdown decision traces
  engine.py        the runtime
  compile.py       offline LLM-assisted policy pack drafting (human approval required)
  cli.py           `pax` command
  mcp_server.py    agent tools over MCP
  pilot.py         shadow pilot: replay historical cases, measure agreement
  interactive.py   guided menu mode (`pax` / `paxi` with no arguments)
  adapters/cds_hooks.py   CDS Hooks / Da Vinci CRD cards + coverage-information
  payer_data.py    claims-history source, eligibility checkers (CSV, FHIR Coverage)
  audit.py         tamper-evident SQLite decision log
  policy_store.py  governed policy lifecycle with four-eyes and regression gate
  config.py        PAX_* settings -> configured engine (shared by CLI, server, MCP)
  server/          FastAPI service: auth (API keys + roles), endpoints, CDS Hooks
  dtr.py           Da Vinci DTR: Questionnaire from pack, prefill, attestations
  pas.py           Da Vinci PAS: parse, shared submission pipeline, ClaimResponse
  x12.py           X12 278 request/response bridge
  cases.py         case store: deadlines, determinations, outbox, CMS report
  um.py            signed UM webhooks with ordered retry
  server/smart.py  SMART/OAuth: token validation, scope->role mapping, built-in Backend Services
  server/capability.py  FHIR CapabilityStatement
conformance/       HL7 validator harness: generate.py, validate.sh, summarize.py, results
examples/
  policies/        ACME ADX-204 MRI Brain (illustrative sample), ACME IMG-110 CT Head
  pilot/           sample historical cases for the shadow pilot
  payer/           sample claims and eligibility extracts
  policy-drafts/   ADX-204 v6.3 draft with embedded regression cases
  pas/             PAS submission bundles (initial + resubmission with the missing note)
  x12/             sample X12 278 request
  fhir/            patients 12345 (missing neuro exam), 67890 (complete), 24680 (contradicting evidence)
tests/
```

> The example payer (ACME), policy ADX-204 and patients are illustrative samples, not real policy or PHI.
