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

## Update, Dec 29, 2026: a problem OneAgent raised, in three states

An OS services monitoring policy (settings schema `builtin:os-services-monitoring`) was added to the monitored host in the tenant's settings, to alert on a systemd unit in the `failed` state. A test unit on the host was then failed and reset by hand. A maintenance window set to "Detect problems and don't alert" was on for part of the time. The policy and the window were made in the tenant's UI. Every read used the capture script with the read-only token and a 1 GiB scan limit.

Three reads are kept, each as a problems file and an events file under `tests/fixtures/dynatrace/query/`:

| Files | Read at (UTC) | What the tenant held |
|---|---|---|
| `davis_*_builtin_suppressed_result.json` | Dec 29, 15:11 | The window is on and the unit is failed. Its event is `ACTIVE`. No problem lists it |
| `davis_*_builtin_active_result.json` | Dec 29, 15:14 | The window has ended. `P-2612292` is `ACTIVE` |
| `davis_*_builtin_closed_result.json` | Dec 29, 15:17 | The unit is reset. `P-2612292` is `CLOSED` |

| Question | Answer | Evidence |
|---|---|---|
| What raises a problem for a failed OS service? | OneAgent raises a Davis event (`event.provider` `ONEAGENT`, `event.type` `AVAILABILITY_EVENT`), and a problem with `event.category` `AVAILABILITY` follows within two minutes. Problem and event are both named "Service is in an undesirable state". | Captured |
| Is that built-in detection with no settings object? | No. The event carries `dt.settings.object_id` and `dt.settings.schema_id` `builtin:os-services-monitoring`: the policy raised it, and a person wrote the policy. The reader looked only for anomaly detectors, found none and listed the problem as authorless. Fixed: see below. | Captured |
| Affected entities on a problem | `smartscape.affected_entities`, a list of `{id, type, name}`. Here one entity of type `OS_SERVICE`. The host is in `smartscape.related_entities`, not in the affected list. The record has no `affected_entity_ids`. The reader already read this field. | Captured |
| Severity | The record has no `event.severity`. | Captured (absent) |
| Root cause entity | The record has no `root_cause_entity_id`. The reader does not read that field. | Captured (absent) |
| Mute status | `NOT_MUTED` on every problem and every event, in all three reads. | Captured |
| Does a maintenance window mute a problem? | No. A problem that was open when the window began (`P-2612281`) got `maintenance.is_under_maintenance` `true` and one ID in `dt.maintenance_window_ids`. Its mute status stayed `NOT_MUTED`. | Captured |
| What happens to a new event under the window? | It is raised with `dt.davis.is_problem_suppressed` `true` and `maintenance.is_under_maintenance` `true`, and no problem lists it while the window is on. Four events fired that way. When the window ended, the one still active opened `P-2612291`, with the event's start time and no maintenance flag. | Captured |
| Is `event.end` absent while a problem is active? | Yes, now kept as a file: the active record of `P-2612292` has no `event.end`. | Captured |
| A duplicate | Not seen. `dt.davis.is_duplicate` is `false` on all four problems. | Docs only for `true` |
| Is the DQL read billed? | The two queries scanned 345,284 and 455,982 bytes with four problems and 30 events in a 7 day window, and 350,008 and 460,706 bytes three minutes later. The day before, the same queries scanned 27,584 and 86,754 bytes with two problems and 25 events. The reason for the jump is not known. | Captured (bytes) |

**Reader change.** A problem whose event names a settings object of a schema other than `builtin:davis.anomaly-detectors` is no longer authorless. Its firing carries `detector_link` `settings`, `dynatrace_settings_object_id` and `dynatrace_settings_schema`, and the report lists the rule as analysed for noise only, with the schema in the reason. aqa still reads no definition for it: there is one reader, for anomaly detectors.

**Scrubbing.** `scripts/dtscrub.py` now replaces Davis event IDs, `dt.event.correlation_id` values, the entity ID inside a settings object ID and host names given as a list. These were hand edits on Dec 28. The check also fails on an entity ID or an IP address that is not a fake one. In the six new files the counts of the host name, IP addresses, entity IDs, the environment ID and the account are all 0. One process name was hidden with `--hide`. Nothing else was edited by hand.

Still not seen on a tenant, and still read from Dynatrace's documented fields with hand-written records behind the tests: `event.severity`, `root_cause_entity_id`, a duplicate, `MUTED`, and a built-in problem with no settings object behind it (AQA-233).

## Update, Dec 29, 2026: three limits of the settings link

Found on a second read of the reader change above. None of the three has been seen on a tenant. The tests run on hand-written records.

| Case | Before | Now |
|---|---|---|
| A detector sets the same event name as a policy's problem | The name fallback ran first and tied the problem to the detector | The event's settings object wins. The name fallback runs only when no event names a settings object |
| A settings schema other than `builtin:os-services-monitoring` | Read as written by a person, with nothing said | Read the same way. The report's reason says aqa has not been checked against that schema and assumes somebody configured it |
| One rule name with policy-raised firings and firings with nothing behind them | The name left the authorless list, with nothing said | The authorless list counts firing by firing. It lists the firings with nothing behind them and says how many more the name has (`other_firings`). The noise only reason gives the same count |

The rule's own row, with its score and grade, still covers every firing under the name, and its `detection_class` is empty when the name is shared.

## Update, Dec 29, 2026: the last tenant values in the fixtures

Two kinds of value were kept as captured: the object's own UUID inside a settings object ID (the seeded detector, the OS services policy, the maintenance window, three event correlation rules) and `dt.event.correlation_tag`. The fixtures of Dec 24 also still held one real Davis event ID and one correlation ID, from before the scrubber had rules for them. All are opaque IDs and none is a credential, but they are a tenant's own values.

`scripts/dtscrub.py` now replaces them, with the same fake for a UUID in plain text and inside an object ID, and its check fails on a real one. Every committed fixture was scrubbed again: ten files changed, and only in those values. The links between files hold: a problem still names its event, and an event still names its detector or policy. The earlier values stay in the repo's history.

## Update, Dec 29, 2026: a problem closed by hand is muted

The test unit was failed again, and the problem it opened, `P-2612293`, was closed by hand in the Problems app three minutes later. Two reads are kept under `tests/fixtures/dynatrace/query/`, each as a problems file and an events file: `davis_*_manual_close_result.json`, read two minutes after the close with the unit still failed, and `davis_*_manual_close_settled_result.json`, read twenty minutes later with the unit reset.

| Question | Answer | Evidence |
|---|---|---|
| What sets `dt.davis.mute.status` to `MUTED`? | A manual close. The problem is `CLOSED` and `MUTED`, and carries `dt.davis.mute.user`. A maintenance window did not set it (above). | Captured |
| When does the problem end? | At the close: `event.end` is the time of the manual close, 197 seconds after the start. | Captured |
| What happens to the event behind it? | It stays `ACTIVE` and `NOT_MUTED` while the unit is failed, and closes as `RECOVERED` when the unit is reset. No new problem opened for it in the twenty minutes read. | Captured |
| Does the close leave other records? | Two Davis events from the Problems app (`event.provider` `PROBLEM_APP`): a `PROBLEM_UPDATE` named "Manual Close Problem Update", with `problem.id`, `problem.status` and `user.id` and no start or status, and a `CUSTOM_ANNOTATION` with `annotation.problem_ids` and the comment typed at the close. No problem lists them, and neither names a settings object. | Captured |
| How long did the view take to show it? | A read 8 seconds after the close still had the problem `ACTIVE` and `NOT_MUTED`. A read two minutes after had it `CLOSED` and `MUTED`. | Seen, first read not kept |

The reader needed no change: it already read only `MUTED` as muted, and it takes nothing from `dt.davis.mute.user`. `scripts/dtscrub.py` has one new rule, for the ID of the `PROBLEM_UPDATE` event (`PU_` and a number).

**A built-in problem, tried and not raised.** The monitored host, a virtual machine, was suspended for about 15 minutes on the same day. The tenant was read twice in that time, 4 and 10 minutes after the first check that it was suspended, and once after it was resumed: no Davis event and no problem for the host. So there is still no problem with no settings object behind it. Severity, a root cause entity and a duplicate are also still unseen, and their tests still run on hand-written records (AQA-238).
