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
python3 -m unittest discover -s tests        # 48 tests (server tests need .[test])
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
| `GET /health`, `/ready`, `/metrics`, `/version` | none | Probes and Prometheus metrics (no PHI) |

Configuration is environment variables (`PAX_POLICIES`, `PAX_DATA`, `PAX_FHIR_URL`, `PAX_FHIR_TOKEN`,
`PAX_CLAIMS_CSV`, `PAX_CLAIMS_FHIR`, `PAX_ELIGIBILITY_CSV`, `PAX_ELIGIBILITY_FHIR`, `PAX_DB`,
`PAX_API_KEYS_FILE`, `PAX_REQUIRE_POLICY_TESTS`, `PAX_CDS_PAYER_ID`); see `pax/config.py`.
The same flags work on the CLI: `pax --claims … --eligibility … --db … check …`.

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
examples/
  policies/        ACME ADX-204 MRI Brain (illustrative sample), ACME IMG-110 CT Head
  pilot/           sample historical cases for the shadow pilot
  payer/           sample claims and eligibility extracts
  policy-drafts/   ADX-204 v6.3 draft with embedded regression cases
  fhir/            patients 12345 (missing neuro exam), 67890 (complete), 24680 (contradicting evidence)
tests/
```

> The example payer (ACME), policy ADX-204 and patients are illustrative samples, not real policy or PHI.
