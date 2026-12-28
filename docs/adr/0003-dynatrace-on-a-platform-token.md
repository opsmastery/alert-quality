# ADR 0003: Dynatrace: what a read-only platform token gives an alert source

Status: accepted for the Dynatrace source (2026-12-20)

## Context

The Dynatrace source (AQA-218 to AQA-224) needs two reads: alert definitions and firing history. Its first design came from public docs. This ADR records what a SaaS trial tenant returned on Dec 20, 2026 to a read-only platform token, so no later task depends on a field, scope or endpoint without a recorded response. The scrubbed responses are in `tests/fixtures/dynatrace/`, and `index.tsv` there lists each request with its HTTP status. `tests/test_dynatrace_fixtures.py` asserts every fact marked "captured" below.

The tenant is the one tvt's ADR 0015 describes: latest Dynatrace, no classic apps, and an account that cannot create classic access tokens. It holds one anomaly detector, seeded by tvt-lab.

| Question | Answer | Evidence |
| --- | --- | --- |
| Where are alert definitions? | Settings objects of schema `builtin:davis.anomaly-detectors`, read with `GET /platform/classic/environment-api/v2/settings/objects`. The scopes are `settings:objects:read` and `settings:schemas:read`. `builtin:anomaly-detection.metric-events` has no objects on a latest tenant (tvt ADR 0015). | Captured: `platform/settings_davis_anomaly_detectors.json` |
| What does a detector hold? | `value.title`, `value.description`, `value.enabled`, `value.source`, `value.analyzer.name`, and `value.analyzer.input`, a list of `{key, value}` pairs with every value a string. The query is DQL under the key `query`. A static threshold detector also has `threshold`, `alertCondition`, `violatingSamples`, `slidingWindow`, `dealertingSamples` and `alertOnMissingData`. `value.eventTemplate.properties` sets `event.type`, `event.name` and `event.description` on the events it raises. | Captured: same file |
| Are the input keys fixed by the schema? | No. The schema types an input as free-form `key` and `value` text. The keys depend on the analyzer, and only the static threshold analyzer has been seen. | Captured: `platform/schema_davis_anomaly_detectors.json` |
| Who owns a detector? | The object has `author` (an email), `createdBy` and `modifiedBy` (user IDs), and `value.executionSettings.actor` (the user the query runs as). `owner` was asked for and not returned. None of these names a team. | Captured: same settings file |
| Does a platform token reach the classic Problems API? | No. `GET /platform/classic/environment-api/v2/problems` is 403 and asks for `environment-api:problems:read`. The classic Events API asks for `environment-api:events:read`. The platform token form does not offer `environment-api:*` scopes (tvt ADR 0015). | Captured: `platform/classic_problems.json`, `platform/classic_events.json` |
| Where is firing history then? | DQL: `fetch dt.davis.problems`, sent with `POST /platform/storage/query/v1/query:execute`. The request succeeded. | Captured: `query/davis_problems_*.json` |
| What does a problem record look like? | Not seen. The tenant has never raised a problem or a Davis event: the query returned no records, and the three Davis event buckets hold 0 records. | Captured: `query/davis_problems_result.json`, `platform/bucket_definitions.json` |
| Which scopes does the DQL read need? | Dynatrace documents `storage:events:read` with `storage:buckets:read`, since problems are stored as events. Not proven here: an empty answer with no notification looks the same whether the token may read the table or the table is empty. | Docs only |
| Is the DQL read billed? | It scanned 0 bytes here, on empty buckets. Dynatrace's licensing page lists Davis problems and events as included events, with query "included". Not measured on a tenant that has problems. | Captured (0 bytes); docs for the rest |
| Which detector raised a problem? | Documented, not seen: a problem lists its events in `dt.davis.event_ids`, and a Davis event raised by a detector carries `dt.settings.object_id` and `dt.settings.schema_id`. The problem record has no documented settings field, so the link takes a second read, of `dt.davis.events`. | Docs only |
| Problem fields | Documented, not seen: `event.id`, `display_id`, `event.name`, `event.category`, `event.status` (`ACTIVE`, `CLOSED`), `event.start`, `event.end`, `event.severity` (1 to 5, optional), `dt.davis.is_duplicate`, `dt.davis.mute.status`, `maintenance.is_under_maintenance`, `affected_entity_ids` (deprecated in favour of `smartscape.affected_entities`), `root_cause_entity_id`. `dt.davis.problems` is a view of each problem's current state, so it needs no dedup. | Docs only |

Sources for the "docs only" rows: Dynatrace's Semantic Dictionary (Davis model), the Problems app page, the Grail permissions page and the Events licensing page, read Dec 20, 2026.

## Decision

1. **Definitions come from Settings**, through the classic passthrough, with a platform token. The reader takes the DQL text and whatever threshold inputs exist, as strings it parses itself. An analyzer it does not know keeps its query and gets no threshold.
2. **Firing history comes from DQL on `dt.davis.problems`**, joined to `dt.davis.events` for the detector link. The classic Problems API is not a path on a platform-only tenant. `ingest/http.py` gains a POST for `query:execute` only: it starts a read and writes nothing.
3. **Problem records were unverified until Dec 24, 2026**, when the seeded detector was made to fire once and the result was captured (see "Update, Dec 24, 2026" below). What one custom alert cannot show stays unverified: the reader follows the documented fields there, those fixtures are hand-written and labelled as such, and the docs say so. A problem whose events carry no settings object is not guessed at: it has no rule a person wrote.
4. **No owner is invented.** `author` is recorded as who created the detector. A team comes only from config.
5. **Every DQL request sets a scan limit and a record limit**, and a Grail answer with a notification (a partial result) fails the run. The scanned bytes of each query are reported.
6. **aqa cannot fetch the data behind a DQL detector** the way it fetches a Prometheus range: there is no backtest for these rules until that exists. They are graded on firing history only.

## What comes from tvt, and what does not

tvt owns the Dynatrace usage evidence: which signals a detector reads, who else reads them and what they cost. aqa does not collect any of that from the tenant. Checked on Dec 20, 2026:

- `tvt usage --source dynatrace` writes one kind of row, a dashboard and when it was last opened. It writes no row for an anomaly detector, on purpose: the query log shows a detector's evaluations, and an evaluation is not a use. Nothing in that file helps grade an alert.
- `tvt export`, the usage graph as a versioned file, is on tvt's roadmap and not released.

So there is no tvt file for aqa to read yet. The reader comes with `tvt export` (AQA-205 and AQA-222). Until then a test (`test_the_source_stays_at_two_reads`) fails if `ingest/dynatrace.py` requests anything beyond detector settings and the two Davis tables.

## Consequences

- A tenant that still has classic apps and metric events (`builtin:anomaly-detection.metric-events`) is not covered. That needs a capture from such a tenant.
- The first run against a tenant with Davis built-in problems must be read before its numbers are trusted: severity, entities, duplicates and muting are from docs.
- `scripts/capture-dynatrace-fixtures.sh` repeats the capture, and `scripts/dtscrub.py` scrubs it and checks the result.

## Update, Dec 24, 2026: a captured problem

The seeded metric `tvt.seed.checkout.errors` was sent above the detector's threshold for ten minutes with the lab's seed token (a metric ingest, the only write), then at its normal level. The detector raised problem `P-2612241` and closed it. The capture script then read both tables with the read-only token. Scrubbed answers: `tests/fixtures/dynatrace/query/davis_problems_closed_result.json` and `davis_events_closed_result.json`.

| Question | Answer | Evidence |
|---|---|---|
| What does a problem record look like? | `event.kind` `DAVIS_PROBLEM`, `event.id` and `display_id` both `P-2612241`, `event.name` (the detector's title), `event.category` `CUSTOM_ALERT`, `event.status` `ACTIVE` then `CLOSED`, `event.start`, `dt.davis.event_ids`, `dt.davis.is_duplicate`, `dt.davis.mute.status`, `maintenance.is_under_maintenance`. Timestamps are RFC 3339 text with nanoseconds. | Captured |
| Is `event.end` absent while a problem is active? | Yes. The active record had no `event.end`. The closed one has it, plus `resolved_problem_duration`. | Active state seen on the same day and not kept as a file; closed state captured |
| Which detector raised a problem? | As documented: the problem lists one event in `dt.davis.event_ids`, and that event carries `dt.settings.object_id` (the detector's settings object ID) and `dt.settings.schema_id` `builtin:davis.anomaly-detectors`. The problem's own `dt.settings.references` names a correlation rule, not the detector, so the second read is needed. | Captured |
| Which scopes does the DQL read need? | The token's `storage:events:read` and `storage:buckets:read` returned the records. | Captured |
| Is the DQL read billed? | It is not free of scanning: each query scanned 36,201 bytes with one problem in the tables. Dynatrace's licensing page still lists these queries as included. | Captured (bytes); docs for the price |
| Severity, affected entities, duplicates, muting | Not seen. A custom alert on a split timeseries sets no `event.severity` and names no entity. | Docs only |

`aqa ingest --source dynatrace` on the tenant: 1 rule, 1 firing, 2 queries, 72,402 bytes scanned. `test_a_captured_problem_becomes_a_firing_tied_to_its_detector` pins the same reading offline.

## Update, Dec 28, 2026: mute status, and still no built-in problem

A OneAgent host joined the tenant on Dec 27. The reader's own two queries were sent again on Dec 28 with the read-only token, then one more query for every field of the Davis events in the window. Nothing was written, and no new fixture came out of it: the tenant has raised no Davis built-in problem.

| Question | Answer | Evidence |
|---|---|---|
| Has the tenant raised a Davis built-in problem? | No. `dt.davis.problems` still holds one problem, the custom alert of Dec 24. `dt.davis.events` holds 17 events: the custom alert's, nine `CUSTOM_INFO` events sent through the events API, and seven `WARNING` events from OneAgent (process restarts on the host). None of the seven opened a problem. | Read Dec 28, not kept as files |
| Is `dt.davis.mute.status` absent on a problem nobody muted? | No. The problem and its event both carry `NOT_MUTED`. Dynatrace's field list gives `MUTED` as the only example, and the reader took any value as muted, so it labelled the captured problem `muted`. Fixed: only `MUTED` is read as muted. | Captured Dec 24 (`query/davis_problems_closed_result.json`), read again Dec 28 |
| What do the OneAgent events show of the fields still read from docs? | On events, not on a problem: `smartscape.affected_entities` is a list of `{name, id, type}` records. The ID has the Grail type `smartscape_id` and is written like a classic entity ID (`PROCESS-` and 16 hex digits), and the type is upper case (`PROCESS`). No event has an `event.severity`, all are `NOT_MUTED` and none is under maintenance. | Read Dec 28, not kept as files |
| Is the DQL read billed? | The reader's two queries scanned 21,503 bytes (`dt.davis.problems`) and 53,134 bytes (`dt.davis.events`), 74,637 for the run. | Read Dec 28 |
| Severity, affected entities on a problem, a duplicate, a muted problem, maintenance | Still not seen. `dt.davis.is_duplicate` and `maintenance.is_under_maintenance` are booleans, `false` on the captured problem. | Docs only for the positive cases |

`test_only_a_muted_status_marks_a_problem_muted` pins the mute reading on the captured record. The hand-written records in `tests/fixtures/dynatrace/unverified/` now carry `NOT_MUTED` where they are not muted, as a real record does.
