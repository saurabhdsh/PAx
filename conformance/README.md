# Conformance

PAx's FHIR output is checked with the official **HL7 FHIR Validator** against the
published Da Vinci implementation guides.

```bash
conformance/validate.sh                         # PAS 2.2.1 + DTR 2.2.0 (latest published)
PAS=2.0.1 DTR=2.0.1 conformance/validate.sh     # the 2.0.1 versions CMS-0057-F recommends
WARNINGS=1 conformance/validate.sh              # also list warnings
TX=n/a conformance/validate.sh                  # offline: no terminology server
```

Needs Java 17+. The validator jar is downloaded once into `.conformance/` (gitignored);
reports land in `.conformance/results/`. The first run downloads the IG packages (~5 min).

## What is validated

`generate.py` produces every kind of FHIR output PAx emits, through the real code paths:

| Artifact | Profile |
|---|---|
| DTR Questionnaire generated from a policy pack | `dtr-std-questionnaire` |
| DTR QuestionnaireResponse prefilled by PAx | `dtr-questionnaireresponse` |
| DTR `$questionnaire-package` output | Parameters (with both of the above) |
| PAS response: pended with CommunicationRequest | `profile-pas-response-bundle`, `profile-claimresponse`, `profile-communicationrequest` |
| PAS response: auto-certified, and denied by a physician | `profile-pas-response-bundle` |
| PAS responses to the **official HL7 example requests** (referral, medical services, surgical, home care, home care update with a cancelled line) | `profile-pas-response-bundle` |
| PAS `$inquire` response | `profile-pas-inquiry-response-bundle`, `profile-claiminquiryresponse` |
| CapabilityStatement | base R4 + SMART security service |

## Results (2026-12-03, validator 7.0.9)

| IG versions | Artifacts | Errors |
|---|---|---|
| PAS 2.2.1 / DTR 2.2.0 (`PAX_DAVINCI_VERSION=2.2`, default) | 13 / 13 pass | 0 |
| PAS 2.0.1 / DTR 2.0.1 (`PAX_DAVINCI_VERSION=2.0`) | 13 / 13 pass | 0 |

Remaining warnings, all expected:

- **X12 code systems** (`codesystem.x12.org/...`): X12 code lists are licensed and not on
  the public terminology server, so the validator cannot check review-action codes. Every
  PAS implementation sees these.
- **Required questions unanswered** in the prefilled QuestionnaireResponse: by design, the
  criteria PAx found no evidence for are left for the provider.
- **Narrative** on echoed resources (Patient, Organization) that come from the requester.
- **sdc-3**: semver is preferred; policy pack versions such as `6.2` use `natural`.

## Fixed through this process

The first validator run found 79 errors. Fixes included: correct DTR operation and
output parameter names; `information-origin` codes (`auto-server` / `auto` by version);
required DTR extensions (`qr-coverage` or `qr-context`, `intendedUse`); version algorithm
on Questionnaires; PAS response Bundle `identifier`; ClaimResponse `outcome` (`complete`
with per-item A4 for pended, never `queued`); CommunicationRequest payload as a LOINC
attachment code with identifier, line number, requester and recipient; RESTful `fullUrl`s
so references resolve; inquiry-specific profiles; SMART `oauth-uris` only when both
endpoints exist; narratives on ClaimResponse, CommunicationRequest and Questionnaire.

Running the official PAS examples also exposed two behaviour bugs, now fixed: updates
(`Claim.related`) opened a new case instead of updating the original, and a cancelled
line (`certificationType` 3) must cancel only that line.

## Not covered yet

- **Inferno test kits** (Da Vinci PAS / DTR / CRD, SMART) exercise the live HTTP API; they
  need Docker. Run them against `pax serve` before certification.
- **CRD** CDS Hooks responses (cards, `coverage-information` on the order) are not yet
  profile-validated.
- **Requests** are validated only via the official examples; PAx's own samples under
  `examples/pas/` are simplified for readability.
