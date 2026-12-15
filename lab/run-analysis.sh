#!/usr/bin/env bash
# Run aqa on the aqa-lab from a workstation and score the result against ground-truth.yaml.
#
#   AQA_LAB_PD_SERVICE=PXXXXXX lab/run-analysis.sh
#
# Copies data/ from the lab host, forwards its Prometheus and Alertmanager, runs ingest, report
# and propose over the window since the lab started, then runs score.py. Read-only on the lab.
# Needs aqa on PATH and PAGERDUTY_API_TOKEN in the environment (on macOS it falls back to the
# Keychain item "aqa-pagerduty").
set -euo pipefail

HOST="${AQA_LAB_HOST:-mini}"
REMOTE="${AQA_LAB_DIR:-/Volumes/Storage/Code/Alert Quality Analyzer/aqa-lab}"
SERVICE="${AQA_LAB_PD_SERVICE:?set AQA_LAB_PD_SERVICE to the PagerDuty service ID}"
OUT="${AQA_LAB_OUT:-out}"

cd "$(dirname "$0")"

if [ -z "${PAGERDUTY_API_TOKEN:-}" ] && command -v security >/dev/null; then
  PAGERDUTY_API_TOKEN="$(security find-generic-password -a "$USER" -s aqa-pagerduty -w)"
  export PAGERDUTY_API_TOKEN
fi
: "${PAGERDUTY_API_TOKEN:?set PAGERDUTY_API_TOKEN to a read-only PagerDuty REST key}"

echo "copying lab data from $HOST"
mkdir -p data
rsync -a "$HOST:$(printf '%q' "$REMOTE")/data/" data/
since="$(python3 -c 'import sys,datetime; print(datetime.datetime.fromtimestamp(float(open(sys.argv[1]).read()), datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"))' data/lab-start)"
until="$(date -u +%Y-%m-%dT%H:%M:00Z)"
echo "window: $since to $until"

ssh -N -o ExitOnForwardFailure=yes -L 19190:localhost:19190 -L 19193:localhost:19193 "$HOST" &
tunnel=$!
trap 'kill $tunnel 2>/dev/null || true' EXIT
for _ in $(seq 1 30); do
  curl -s -m 2 -o /dev/null http://localhost:19190/-/ready && break
  sleep 1
done

sed "s/AQA_LAB_SERVICE_ID/$SERVICE/" aqa.yaml > aqa.local.yaml
mkdir -p "$OUT"
aqa ingest -c aqa.local.yaml --db "$OUT/aqa.duckdb" --since "$since" --until "$until"
aqa report -c aqa.local.yaml --db "$OUT/aqa.duckdb" --out "$OUT"
aqa propose -c aqa.local.yaml --report "$OUT/report.json" --out "$OUT"
python3 score.py "$OUT/report.json" ground-truth.yaml
