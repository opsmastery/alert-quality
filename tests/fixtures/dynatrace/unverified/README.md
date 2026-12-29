# Unverified fixtures

Hand-written. No tenant returned these records.

These files follow the field list in Dynatrace's Semantic Dictionary (Davis problems and Davis events) as read on Dec 20, 2026, inside the envelope that a real `query:execute` answer has.

Confirmed since by a capture (Dec 24, 2026, `../query/davis_problems_closed_result.json` and `../query/davis_events_closed_result.json`):

- The field names of a custom alert's problem record and their types, with timestamps as RFC 3339 text.
- `event.end` being absent while a problem is `ACTIVE`.
- That an event raised by an anomaly detector carries `dt.settings.object_id` and `dt.settings.schema_id`, and that `dt.davis.event_ids` on the problem lists it.
- The format of `event.id` and `display_id` (`P-2612241`, the same value in both).
- `dt.davis.mute.status` on a problem nobody muted: `NOT_MUTED`, not absent. The records here that are not muted now carry it, and the reader no longer takes any value as muted.
- On a Davis built-in event (Dec 28, 2026, `../query/davis_events_builtin_warning_result.json`): `smartscape.affected_entities` as a list of `name`, `id` and `type`, with no `affected_entity_ids` beside it. This is an event that opened no problem, so the same field on a problem record is still assumed.
- On a problem OneAgent raised (Dec 29, 2026, `../query/davis_*_builtin_active_result.json` and the `closed` and `suppressed` pairs): `smartscape.affected_entities` on a problem record, an active problem with no `event.end`, and a problem under maintenance (`maintenance.is_under_maintenance` `true`, mute status still `NOT_MUTED`). The hand-written active problem `P-261106` and its event are removed, and `P-261105` no longer claims to be under maintenance: the captured records cover both.
- `MUTED` as the value a muted problem carries (Dec 29, 2026, `../query/davis_problems_manual_close_result.json`): a problem closed by hand in the Problems app has it. The hand-written muted problem `P-261105` stays, because it is also the record with the deprecated entity ID list.

Still assumed and not yet seen on a tenant:

- Davis built-in problems, which no settings object raised. The problem captured on Dec 29 was raised by an OS services monitoring policy, which is a settings object.
- `event.severity` and `root_cause_entity_id`. The captured problems carry neither.
- A service as the affected entity, and the deprecated `affected_entity_ids` list.
- A duplicate problem.

These files stay because the tests for those cases need them. Replace them when a tenant with a monitored host or service is captured (`scripts/capture-dynatrace-fixtures.sh`).
