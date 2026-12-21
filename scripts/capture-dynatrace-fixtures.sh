#!/usr/bin/env bash
# Capture real Dynatrace API responses into tests/fixtures/dynatrace/raw/, so the
# Dynatrace source is written and tested against what a tenant returns (AQA-218).
# The raw directory is gitignored: responses hold tenant IDs and user emails.
# Scrub before anything is committed:
#
#   python scripts/dtscrub.py scrub
#
# Read-only. Every call is a GET, except POST query:execute, which starts a DQL
# read. No settings object, document or bucket is written.
#
# Cost: two DQL queries, on dt.davis.problems and dt.davis.events, each limited
# to 1 GiB scanned and 1,000 records. Dynatrace lists Davis problems and events
# as included events. The script prints the scannedBytes of each query.
#
#   DT_ENVIRONMENT       environment ID, the abc12345 in abc12345.apps.dynatrace.com
#   DT_PLATFORM_TOKEN    platform token with settings:objects:read, settings:schemas:read,
#                        storage:events:read and storage:buckets:read
#   WINDOW               default 30d
#   OUT                  default tests/fixtures/dynatrace/raw
#
#   scripts/capture-dynatrace-fixtures.sh check     print the plan, send nothing
#   scripts/capture-dynatrace-fixtures.sh           capture
set -euo pipefail

MODE="${1:-capture}"
OUT="${OUT:-tests/fixtures/dynatrace/raw}"
WINDOW="${WINDOW:-30d}"
: "${DT_ENVIRONMENT:?set DT_ENVIRONMENT to the environment ID}"
case "$DT_ENVIRONMENT" in
  *[!a-z0-9]*) echo "DT_ENVIRONMENT must be the bare ID (lower-case letters and digits), not a URL" >&2; exit 2 ;;
esac
APPS="https://${DT_ENVIRONMENT}.apps.dynatrace.com"
SETTINGS="$APPS/platform/classic/environment-api/v2"
SCHEMA="builtin:davis.anomaly-detectors"
SCAN_LIMIT_GIB=1
RECORD_LIMIT=1000

command -v curl >/dev/null || { echo "missing curl" >&2; exit 1; }
command -v jq   >/dev/null || { echo "missing jq" >&2; exit 1; }

if [ "$MODE" = check ]; then
  echo "output:       $OUT (gitignored)"
  if [ -n "${DT_PLATFORM_TOKEN:-}" ]; then echo "DT_PLATFORM_TOKEN: set"; else echo "DT_PLATFORM_TOKEN: not set"; fi
  echo "GET requests: 5 (detector settings and schema, classic problems and events, bucket definitions)"
  echo "DQL queries:  2 over the last ${WINDOW}, each limited to ${SCAN_LIMIT_GIB} GiB scanned and ${RECORD_LIMIT} records"
  echo "nothing was sent"
  exit 0
fi
[ "$MODE" = capture ] || { echo "usage: $0 [check]" >&2; exit 2; }
: "${DT_PLATFORM_TOKEN:?set DT_PLATFORM_TOKEN to a read-only platform token}"

mkdir -p "$OUT/platform" "$OUT/query"
INDEX="$OUT/index.tsv"
printf 'file\tstatus\tbytes\trequest\n' > "$INDEX"
FAILED=0

# get <out file> <url> [curl args...]
# Saves the body whatever the status, and records the status: a 403 is an
# answer the ADR needs, not a capture failure. Never prints the token.
get() {
  local out="$1" url="$2"; shift 2
  local status
  status="$(curl -sS --max-redirs 0 -o "$OUT/$out" -w '%{http_code}' \
    -H "Authorization: Bearer ${DT_PLATFORM_TOKEN}" -H 'Accept: application/json' \
    -H 'User-Agent: aqa-capture' -H 'X-Source: aqa' "$@" "$url" || echo 000)"
  printf '%s\t%s\t%s\tGET %s\n' "$out" "$status" "$(wc -c < "$OUT/$out" 2>/dev/null | tr -d ' ' || echo 0)" "${url%%\?*}" >> "$INDEX"
  printf '  %s  %s\n' "$status" "$out"
  [ "$status" != 000 ] || FAILED=$((FAILED+1))
}

echo "settings and classic passthrough"
get platform/settings_davis_anomaly_detectors.json "$SETTINGS/settings/objects" -G \
  --data-urlencode "schemaIds=$SCHEMA" --data-urlencode 'pageSize=500' \
  --data-urlencode 'fields=objectId,value,scope,schemaId,schemaVersion,summary,created,modified,createdBy,modifiedBy,author,owner'
get platform/schema_davis_anomaly_detectors.json "$SETTINGS/settings/schemas/$SCHEMA"
# Does the platform token reach the classic Problems and Events APIs?
get platform/classic_problems.json "$SETTINGS/problems" -G --data-urlencode 'pageSize=50' --data-urlencode "from=now-${WINDOW}"
get platform/classic_events.json "$SETTINGS/events" -G --data-urlencode 'pageSize=10' --data-urlencode 'from=now-2h'
# Record counts per bucket: says whether any Davis event exists without a query.
get platform/bucket_definitions.json "$APPS/platform/storage/management/v1/bucket-definitions" -G \
  --data-urlencode 'add-fields=estimatedUncompressedBytes,records'

# dql <name> <query>: execute, poll until done, save the request and the last answer.
dql() {
  local name="$1" query="$2" status token state i
  jq -n --arg q "$query" --argjson gib "$SCAN_LIMIT_GIB" --argjson n "$RECORD_LIMIT" \
    '{query: $q, maxResultRecords: $n, defaultScanLimitGbytes: $gib, requestTimeoutMilliseconds: 30000, fetchTimeoutSeconds: 120}' \
    > "$OUT/query/${name}_request.json"
  status="$(curl -sS --max-redirs 0 -o "$OUT/query/${name}_result.json" -w '%{http_code}' -X POST \
    -H "Authorization: Bearer ${DT_PLATFORM_TOKEN}" -H 'Accept: application/json' \
    -H 'Content-Type: application/json' -H 'User-Agent: aqa-capture' -H 'X-Source: aqa' \
    -H 'dt-client-context: aqa-capture' \
    --data-binary "@$OUT/query/${name}_request.json" "$APPS/platform/storage/query/v1/query:execute" || echo 000)"
  printf '%s\t%s\t-\tPOST %s\n' "query/${name}_result.json" "$status" "$APPS/platform/storage/query/v1/query:execute" >> "$INDEX"
  printf '  %s  query/%s_result.json\n' "$status" "$name"
  [ "$status" != 000 ] || { FAILED=$((FAILED+1)); return 0; }
  token="$(jq -r '.requestToken // empty' "$OUT/query/${name}_result.json" 2>/dev/null || true)"
  state="$(jq -r '.state // empty' "$OUT/query/${name}_result.json" 2>/dev/null || true)"
  i=0
  while [ -n "$token" ] && [ "$state" != SUCCEEDED ] && [ "$state" != FAILED ] && [ "$state" != CANCELLED ] && [ "$i" -lt 60 ]; do
    i=$((i+1)); sleep 2
    get "query/${name}_result.json" "$APPS/platform/storage/query/v1/query:poll" -G \
      --data-urlencode "request-token=$token" --data-urlencode 'request-timeout-milliseconds=10000' >/dev/null
    state="$(jq -r '.state // empty' "$OUT/query/${name}_result.json" 2>/dev/null || true)"
  done
  printf '        state=%s records=%s scannedBytes=%s notifications=%s\n' "${state:-none}" \
    "$(jq -r '.result.records | length' "$OUT/query/${name}_result.json" 2>/dev/null || echo '?')" \
    "$(jq -r '.result.metadata.grail.scannedBytes // "?"' "$OUT/query/${name}_result.json" 2>/dev/null || echo '?')" \
    "$(jq -r '.result.metadata.grail.notifications | length' "$OUT/query/${name}_result.json" 2>/dev/null || echo '?')"
}

echo "DQL, ${SCAN_LIMIT_GIB} GiB scan limit, ${RECORD_LIMIT} records each"
dql davis_problems "fetch dt.davis.problems, from: now()-${WINDOW} | sort timestamp asc | limit ${RECORD_LIMIT}"
dql davis_events "fetch dt.davis.events, from: now()-${WINDOW} | sort timestamp asc | limit ${RECORD_LIMIT}"

echo
echo "index: $INDEX"
awk -F'\t' 'NR > 1 { n[$2]++ } END { for (s in n) printf "  HTTP %s: %d\n", s, n[s] }' "$INDEX" | sort
if [ "$FAILED" -gt 0 ]; then echo "$FAILED request(s) got no answer"; exit 1; fi
echo "next: python scripts/dtscrub.py scrub --in $OUT --out $(dirname "$OUT")"
