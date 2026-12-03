#!/usr/bin/env bash
# Validate PAx FHIR artifacts with the official HL7 FHIR validator.
#
#   conformance/validate.sh                 # PAS 2.2.1 + DTR 2.2.0 (latest published)
#   PAS=2.0.1 DTR=2.0.1 conformance/validate.sh   # CMS-0057-F recommended baseline
#   TX=n/a conformance/validate.sh          # offline: structure/profiles only, no terminology server
#
# Needs Java 17+. Downloads the validator once into .conformance/ (gitignored).
# -allow-example-urls: the official HL7 example requests use example.org identifier systems,
# which PAx echoes back in its responses; PAx's own output never uses example URLs.
set -euo pipefail
cd "$(dirname "$0")/.."

PAS="${PAS:-2.2.1}"
DTR="${DTR:-2.2.0}"
JAR=.conformance/validator_cli.jar
PY="${PYTHON:-python3}"

if [ ! -f "$JAR" ]; then
  mkdir -p .conformance
  echo "Downloading HL7 FHIR validator..."
  curl -sL -o "$JAR" https://github.com/hapifhir/org.hl7.fhir.core/releases/latest/download/validator_cli.jar
fi

# Emit the matching Da Vinci generation (DTR/PAS 2.0.x vs 2.2.x)
case "$DTR" in 2.0.*) export PAX_DAVINCI_VERSION=2.0 ;; *) export PAX_DAVINCI_VERSION=2.2 ;; esac
"$PY" conformance/generate.py
mkdir -p .conformance/results
REPORT=".conformance/results/pas-$PAS-dtr-$DTR.json"

LOG=.conformance/results/last-run.txt
for attempt in 1 2; do
  rm -f "$REPORT"
  java -jar "$JAR" conformance/out/*.json \
    -version 4.0.1 \
    -ig "hl7.fhir.us.davinci-pas#$PAS" \
    -ig "hl7.fhir.us.davinci-dtr#$DTR" \
    -allow-example-urls true \
    ${TX:+-tx "$TX"} \
    -output "$REPORT" > "$LOG" 2>&1 || true
  [ -s "$REPORT" ] && break
  echo "Validator run $attempt produced no report (often a tx.fhir.org timeout); see $LOG" >&2
  [ "$attempt" = 2 ] && { grep -m3 -E "Exception|Error" "$LOG" >&2; exit 2; }
  sleep 10
done

echo
"$PY" conformance/summarize.py "$REPORT" ${WARNINGS:+--warnings}
