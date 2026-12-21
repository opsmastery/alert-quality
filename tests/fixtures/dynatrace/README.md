# Dynatrace fixtures

Scrubbed responses from a Dynatrace tenant, used to test the Dynatrace source offline. CI needs no tenant and no credentials.

- `scripts/capture-dynatrace-fixtures.sh` writes raw responses to `raw/`, which is gitignored.
- `python scripts/dtscrub.py scrub` turns them into the files here: the environment ID, account, emails, user and host names, entity IDs, IP addresses and tokens are replaced with stable fake values, the same ones tvt's Dynatrace fixtures use.
- `python scripts/dtscrub.py check` fails if a file here holds a token, an email outside `example.com` or an environment ID other than `abc12345`. `tests/test_dynatrace_fixtures.py` runs the same check on every file, so an unscrubbed fixture fails the test suite.

The files come from a platform-only SaaS trial tenant, captured Dec 20, 2026 with a read-only platform token. `index.tsv` lists each request and its HTTP status: a 403 is an answer, kept on purpose. [ADR 0003](../../../docs/adr/0003-dynatrace-on-a-platform-token.md) says what each file shows.

| File | What it is |
| --- | --- |
| `platform/settings_davis_anomaly_detectors.json` | The one anomaly detector on the tenant, a static threshold on a seeded metric |
| `platform/schema_davis_anomaly_detectors.json` | The settings schema `builtin:davis.anomaly-detectors`, version 1.0.16 |
| `platform/classic_problems.json`, `platform/classic_events.json` | The 403 a platform token gets from the classic Problems and Events APIs |
| `platform/bucket_definitions.json` | Record counts of the Davis event buckets: all zero |
| `query/davis_problems_*.json`, `query/davis_events_*.json` | The DQL requests and their answers: no records, 0 bytes scanned |

One hand edit after scrubbing: `platform/bucket_definitions.json` keeps the three Davis event buckets out of 32.

The tenant has never raised a Davis problem or event, so no captured file shows what a problem record looks like. The problem and event records in `unverified/` are hand-written from Dynatrace's documented field list. Its README lists what they assume.
