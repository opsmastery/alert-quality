# Dynatrace fixtures

Scrubbed responses from a Dynatrace tenant, used to test the Dynatrace source offline. CI needs no tenant and no credentials.

- `scripts/capture-dynatrace-fixtures.sh` writes raw responses to `raw/`, which is gitignored.
- `python scripts/dtscrub.py scrub` turns them into the files here: the environment ID, account, emails, user and host names, entity IDs (also the one inside a settings object ID), the object's own UUID inside a settings object ID, Davis event IDs, event correlation IDs and tags, IP addresses and tokens are replaced with stable fake values, the same ones tvt's Dynatrace fixtures use.
- `python scripts/dtscrub.py check` fails if a file here holds a token, an email outside `example.com`, an environment ID other than `abc12345`, an entity ID, a Davis event ID, a correlation ID or tag, or a UUID inside a settings object ID that is not a fake one, or an IP address outside `192.0.2.0/24`. `tests/test_dynatrace_fixtures.py` runs the same check on every file, so an unscrubbed fixture fails the test suite.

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
| `query/davis_problems_builtin_suppressed_result.json`, `query/davis_events_builtin_suppressed_result.json` | Captured Dec 29, 2026, with a maintenance window on and a failed systemd unit on the monitored host: 2 problems and 29 events, 335,895 and 446,593 bytes scanned. The unit's event is active and no problem lists it |
| `query/davis_problems_builtin_active_result.json`, `query/davis_events_builtin_active_result.json` | Captured three minutes later, after the window ended: 4 problems and 30 events, 345,284 and 455,982 bytes scanned. `P-2612292` is active |
| `query/davis_problems_builtin_closed_result.json`, `query/davis_events_builtin_closed_result.json` | Captured three minutes after that, with the unit reset: the same 4 problems and 30 events, 350,008 and 460,706 bytes scanned. `P-2612292` is closed |
| `query/davis_problems_manual_close_result.json`, `query/davis_events_manual_close_result.json` | Captured Dec 29, 2026, two minutes after `P-2612293` was closed by hand in the Problems app, with the unit still failed: 5 problems and 33 events, 362,209 and 472,907 bytes scanned. The problem is closed and `MUTED`. Its event is still active |
| `query/davis_problems_manual_close_settled_result.json`, `query/davis_events_manual_close_settled_result.json` | Captured twenty minutes later, with the unit reset: the same 5 problems and 33 events, 364,945 and 475,643 bytes scanned. The event is closed and no new problem opened |

Hand edits after scrubbing: `platform/bucket_definitions.json` keeps the three Davis event buckets out of 32. `query/davis_events_builtin_warning_result.json` keeps the two CPU Saturation records and their type mapping out of 23 records, and its `event.id` and `dt.event.correlation_id` values are replaced with made-up ones. The six `builtin_suppressed`, `builtin_active` and `builtin_closed` files have no hand edits: they are whole answers, scrubbed with `--hide` for one process name. The four `manual_close` files are whole answers too, scrubbed with `--hide` for the same process name and for the comment typed when closing the problem. They were scrubbed in a run of their own, so a fake number in them (a Davis event ID, a UUID) is not the same value as that number in the older files.

On Dec 29, 2026 every file here was scrubbed again with the rules added that day. Ten files changed: each settings object ID now holds a fake UUID, `dt.event.correlation_tag` is a fake, and the Dec 24 capture lost its real Davis event ID and correlation ID, which predate those rules. Nothing else changed. `test_scrubbing_the_committed_fixtures_changes_nothing` keeps the files and the scrubber in step. The earlier values are still in the repo's history: they are opaque IDs from a trial tenant, not credentials.

Until Dec 29, 2026 the tenant had raised one problem, a custom alert from the seeded detector, and nothing captured showed a Davis built-in problem, a severity, an affected entity, a duplicate or a muted problem. The captured problem does show what a problem nobody muted carries: `dt.davis.mute.status` is `NOT_MUTED`, not absent. A second read on Dec 28, 2026, with a OneAgent host on the tenant, found the same one problem and added no file. A third read on Dec 28, after the host's CPU sat at 100% for about 25 minutes, found two built-in CPU Saturation events and still no built-in problem: the events have the category `WARNING`, and a warning opens no problem. They do show a built-in event's affected entity (`smartscape.affected_entities`, a list of `name`, `id` and `type`) and `NOT_MUTED` on an event nobody muted. The records in `unverified/` are hand-written from Dynatrace's documented field list to cover those. Its README lists what they assume.

On Dec 29, 2026 the tenant raised its first problems that are not custom alerts. An OS services monitoring policy on the monitored host caught a failed systemd unit, and OneAgent raised an availability event and a problem for it. The three pairs of `builtin_*` files hold that, read with the read-only token. They show, on a real problem:

- The affected entity: `smartscape.affected_entities`, one `{id, type, name}` of type `OS_SERVICE`, with the host under `smartscape.related_entities`.
- No `event.severity` and no `root_cause_entity_id` on any of the four problems.
- `dt.davis.mute.status` `NOT_MUTED` everywhere, also on the problem a maintenance window covered. That problem has `maintenance.is_under_maintenance` `true` and one ID in `dt.maintenance_window_ids`.
- Events raised while the window was on carry `dt.davis.is_problem_suppressed` `true`, and no problem lists them until the window ends.
- An active problem has no `event.end`.
- The event behind the problem names a settings object of schema `builtin:os-services-monitoring`. So this is a problem a person's policy raised, not built-in detection with nothing behind it.

Later on Dec 29, 2026 the unit was failed again and the problem, `P-2612293`, was closed by hand in the Problems app. The two pairs of `manual_close` files hold that. They show:

- `dt.davis.mute.status` `MUTED` on the problem closed by hand, with `dt.davis.mute.user`. Every other problem and every event is `NOT_MUTED`.
- The problem's `event.end` is the time of the close. The event behind it stayed `ACTIVE` until the unit was reset, and no new problem opened for it.
- Two Davis events from the Problems app (`event.provider` `PROBLEM_APP`): a `PROBLEM_UPDATE` with `problem.id` and `problem.status`, and a `CUSTOM_ANNOTATION` with `annotation.problem_ids`. No problem lists either.

The monitored host was then suspended for about 15 minutes. The tenant raised no Davis event and no problem for it, and no file was added.

Still unseen on a tenant: a severity, a root cause entity, a duplicate, and a built-in problem with no settings object behind it. The records in `unverified/` cover those.
