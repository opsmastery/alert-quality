# Unverified fixtures

Hand-written. No tenant returned these records.

The trial tenant behind the captured fixtures has never raised a Davis problem or event, so there is nothing to record. These files follow the field list in Dynatrace's Semantic Dictionary (Davis problems and Davis events) as read on Dec 20, 2026, inside the envelope that a real `query:execute` answer has (`../query/davis_problems_result.json`).

What is assumed and not yet seen on a tenant:

- The field names of a problem record and their types, including timestamps as RFC 3339 text.
- `event.end` being absent or null while a problem is `ACTIVE`.
- That an event raised by an anomaly detector carries `dt.settings.object_id` and `dt.settings.schema_id`, and that `dt.davis.event_ids` on the problem lists it.
- The format of `event.id` and `display_id`. The values here are made up.

Replace these with a scrubbed capture as soon as a tenant with problems is available (`scripts/capture-dynatrace-fixtures.sh`).
