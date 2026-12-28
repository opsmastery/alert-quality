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
| `query/davis_problems_request.json`, `query/davis_problems_result.json`, and the same for `davis_events` | The DQL requests and their answers on Dec 20: no records, 0 bytes scanned |
| `query/davis_problems_closed_result.json`, `query/davis_events_closed_result.json` | Captured Dec 24, 2026, after the seeded detector fired once: one closed problem and the Davis event behind it, 36,201 bytes scanned each |
| `query/davis_events_builtin_warning_result.json` | Captured Dec 28, 2026, after a CPU load on the monitored host: the two built-in CPU Saturation events OneAgent raised, out of 23 Davis events in the 3 day window, 45,919 bytes scanned. No problem followed |

Hand edits after scrubbing: `platform/bucket_definitions.json` keeps the three Davis event buckets out of 32. `query/davis_events_builtin_warning_result.json` keeps the two CPU Saturation records and their type mapping out of 23 records, and its `event.id` and `dt.event.correlation_id` values are replaced with made-up ones.

The tenant has raised one problem, a custom alert from the seeded detector. Nothing captured shows a Davis built-in problem, a severity, an affected entity, a duplicate or a muted problem. The captured problem does show what a problem nobody muted carries: `dt.davis.mute.status` is `NOT_MUTED`, not absent. A second read on Dec 28, 2026, with a OneAgent host on the tenant, found the same one problem and added no file. A third read on Dec 28, after the host's CPU sat at 100% for about 25 minutes, found two built-in CPU Saturation events and still no built-in problem: the events have the category `WARNING`, and a warning opens no problem. They do show a built-in event's affected entity (`smartscape.affected_entities`, a list of `name`, `id` and `type`) and `NOT_MUTED` on an event nobody muted. The records in `unverified/` are hand-written from Dynatrace's documented field list to cover those. Its README lists what they assume.
