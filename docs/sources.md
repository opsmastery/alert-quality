# Alert, paging and incident sources

aqa reads every source read-only. Every request carries the aqa source tag (`X-Source` and the aqa user agent). If a source fails, the whole ingest fails: aqa never analyzes half the data.

| Source | Gives | Config key |
| --- | --- | --- |
| PagerDuty | Pages, acks, resolves, notes | `pagerduty` (see [configuration.md](configuration.md)) |
| Opsgenie | Pages, acks, closes, optional notes | `opsgenie` |
| Grafana OnCall / Grafana IRM | Pages (alert groups), acks, resolves, optional resolution notes | `grafana_oncall` |
| incident.io | Incident records for coverage and missed incidents | `incident_io` |
| CSV | Incident records | `incidents_csv` |
| Dynatrace | Alert definitions (anomaly detectors) and firings (problems) | `dynatrace` |

You can configure several paging sources at once, for example during a migration. Pages from all of them are joined to firings the same way.

## Opsgenie

```yaml
sources:
  opsgenie:
    token_env: OPSGENIE_API_KEY     # an API integration key with read access
    # url: https://api.eu.opsgenie.com  for the EU instance
    # query: "tag: prod"            # narrows the alert search (Opsgenie search syntax)
    # notes: true                   # one extra request per alert
```

- `GET /v2/alerts`, 100 at a time, sorted by `createdAt`, with a `createdAt` range in the search query. Opsgenie returns at most 20,000 alerts per search: past that, aqa stops and asks you to narrow the window or the query.
- Ack and close times come from each alert's `report.ackTime` and `report.closeTime`, read as milliseconds after the alert was created.
- The team is the first team responder, named through `GET /v2/teams`. The service comes from a tag starting `service:` (`service_tag_prefix` changes the prefix). The rule name comes from the message, using the same `rule_pattern` as PagerDuty.
- Opsgenie shuts down on April 5, 2027. Running aqa before the move shows which alerts are worth moving.

## Grafana OnCall and Grafana IRM

```yaml
sources:
  grafana_oncall:
    url: https://oncall-prod-us-central-0.grafana.net/oncall   # from OnCall > Settings
    token_env: GRAFANA_ONCALL_TOKEN
    # grafana_url: https://yourstack.grafana.net   # needed with a service account token
    # integration_ids: [CFRPV98RPR1U8]
    # notes: true                                  # resolution notes, one request per group
```

- `GET /api/v1/alert_groups/` filtered with `started_at`, following each response's `next` link. aqa only follows links on the configured URL, because the token goes with them.
- The rule, team and service come from the last alert's Alertmanager labels (`alertname`, `team`, `service`) when the payload has them, else the rule comes from the group title.
- The token is sent as `Authorization: <token>`. A service account token also needs `grafana_url`, sent as `X-Grafana-URL`.

## incident.io

```yaml
sources:
  incident_io:
    token_env: INCIDENT_IO_API_KEY      # a key with the incidents.view scope
    # start_timestamps: [Impact started]
    # end_timestamps: [Resolved at, Closed at]
    # detected_timestamps: [Reported at]
    # service_field: Affected services
    # team_field: Teams
```

- `GET /v2/incidents`, 250 at a time, following `pagination_meta.after`, limited to incidents created from 30 days before the window to its end.
- Test and tutorial incidents are skipped, and so are declined, merged and canceled ones.
- Timestamp and custom field names are set per account in incident.io. Set them to your names. The start falls back to `created_at` and `detected` falls back to `created_at`. With no end timestamp, the incident has no end.
- Incidents from incident.io and the CSV are combined.

## Dynatrace

```yaml
sources:
  dynatrace:
    # environment: abc12345             # or the DT_ENVIRONMENT variable
    token_env: DT_PLATFORM_TOKEN        # a platform token, read from the environment
    # problems: false                   # detectors only: sends no DQL query
    # record_limit: 1000                # records per DQL request
    # scan_limit_gib: 1                 # Grail scan limit per DQL request
```

`aqa ingest --source dynatrace` runs this source alone, from `DT_ENVIRONMENT` and `DT_PLATFORM_TOKEN`, with or without an `aqa.yaml`. A full example is in [`examples/aqa-dynatrace.yaml`](../examples/aqa-dynatrace.yaml).

Dynatrace is an alert source, not a paging source: it gives aqa rules and firings. Add PagerDuty, Opsgenie or Grafana OnCall to know whether anyone acted. Without one, every problem counts as a page and actioned counts are unknown.

### Two reads

| Read | Request | Token scopes |
| --- | --- | --- |
| Definitions | `GET /platform/classic/environment-api/v2/settings/objects` for schema `builtin:davis.anomaly-detectors`, 500 at a time, following `nextPageKey` | `settings:objects:read`, `settings:schemas:read` |
| Firing history | `POST /platform/storage/query/v1/query:execute` with `fetch dt.davis.problems`, then `fetch dt.davis.events` for the detector behind each problem | `storage:events:read`, `storage:buckets:read` (from Dynatrace's docs, see below) |

- **Read-only.** The one POST starts a query. aqa has no request that writes a settings object, closes a problem or adds a comment. The token is sent only to `https://<environment>.apps.dynatrace.com`, and a redirect is refused.
- **Cost.** Reading settings is free. Dynatrace lists Davis problems and events as included events, with queries included. The two queries scanned 0 bytes on the test tenant while it had no problems, and 36,201 bytes each once it held one (72,402 bytes for a run). Every DQL request still sets a scan limit and a record limit, and `aqa ingest` prints the number of queries and the bytes they scanned.
- **Fail closed.** A query that does not finish as `SUCCEEDED`, a Grail notification (a scan limit means a partial answer), a missing scope or any HTTP error fails the whole ingest. A request that fills its record limit is split into two half windows and read again.
- **What a detector gives:** the title as the rule name, the DQL query, the analyzer, and for a static threshold detector the threshold, the condition and the violating, sliding window and de-alerting sample counts. Other analyzers keep their inputs as text and get no threshold.
- **Owner.** aqa records an owner only if Dynatrace returns one on the settings object. The `author` is who created the detector and is kept as that. Neither is used as a team: set teams in your paging tool or policy.
- **What a problem gives:** start, end (none while it is active), `severity` (`event.severity`, 1 to 5, when Dynatrace sets one), `category`, the affected entity (`entity`, `entity_type`, and `service` for a service entity), the display ID, and how the detector was found (`detector_link`: `event`, `name`, `settings` or `none`). A problem is labelled `muted` only when `dt.davis.mute.status` is `MUTED`, and `maintenance` when Dynatrace flags it as under a maintenance window. On the test tenant a window flagged a problem and left it `NOT_MUTED`, and events raised under the window opened no problem until it ended. Duplicate problems are skipped.
- **Other settings.** A problem raised by a settings object that is not an anomaly detector, such as an OS services monitoring policy, has `detector_link` `settings` and carries the object ID and schema (`dynatrace_settings_object_id`, `dynatrace_settings_schema`). A person configured it, so it is not authorless. aqa reads no definition for it and reports it as analysed for noise only. The event is the evidence: a detector that sets the same event name is not tied to such a problem. Only `builtin:os-services-monitoring` has been captured. A problem from any other schema is read the same way, on the assumption that a settings object means somebody configured it, and the report says that schema is unseen. If built-in detection raises problems under the same name as a policy, the authorless list counts only the firings with nothing behind them, and says how many more the name has.
- **Authorless detection.** A problem that no settings object raised comes from Dynatrace's built-in detection. Nobody wrote a rule for it. It is listed in its own section of the report with firings, pages and actioned counts, and no owner. See [metrics.md](metrics.md).
- **Analysed for noise only.** aqa cannot fetch the data behind a DQL query, so Dynatrace rules get no backtest and no threshold proposal, and `aqa propose` writes nothing for them. The report lists each one with the reason. See [limits.md](limits.md).

### What is verified and what is not

Recorded from a platform-only SaaS trial tenant on Dec 20, 2026 ([ADR 0003](adr/0003-dynatrace-on-a-platform-token.md)), with scrubbed responses in `tests/fixtures/dynatrace/`:

- Verified: the detector read, its fields for a static threshold detector, that a platform token gets a 403 from the classic Problems API, and that both DQL requests are accepted and run.
- Captured on Dec 24, 2026: one problem, raised by the seeded detector and closed 13 minutes later, and the Davis event behind it (`query/davis_*_closed_result.json`). It confirms the field names, timestamps as RFC 3339 text, `event.end` absent while the problem was active, the link from `dt.davis.event_ids` to an event that carries `dt.settings.object_id` and `dt.settings.schema_id`, and that the documented scopes are enough. `aqa ingest --source dynatrace` read it as one firing tied to its rule.
- Read again on Dec 28, 2026, the day after a OneAgent host joined the tenant: still one problem, the custom alert. Dynatrace's own detection had raised seven Davis events for the host (process restarts, category `WARNING`) and no problem, so there is no built-in problem to check the reader against yet. The two queries scanned 21,503 and 53,134 bytes.
- Contradicted by the captured record, and fixed: `dt.davis.mute.status` is not absent on a problem nobody muted. It is `NOT_MUTED`. The reader took any value as muted, so it labelled the captured problem `muted`. Only `MUTED` counts now. That value was from Dynatrace's docs until Dec 29, 2026, when a problem closed by hand was captured with it (see below). Before that no muted problem had been captured.
- Captured on Dec 29, 2026: a problem OneAgent raised for a failed systemd unit, through an OS services monitoring policy, read with a maintenance window on, then active, then closed (`query/davis_*_builtin_*_result.json`). It confirms the affected entity field on a problem, an active problem with no `event.end`, and the maintenance flag. It carries no severity and no root cause entity. The reader had listed it as authorless, and that is fixed. The two queries scanned 350,008 and 460,706 bytes with four problems and 30 events in the window.
- Captured on Dec 29, 2026: a problem closed by hand in the Problems app (`query/davis_*_manual_close*_result.json`). It is the first with `dt.davis.mute.status` `MUTED`, and it carries `dt.davis.mute.user`, which aqa does not keep. Its `event.end` is the time of the close. The event behind it stayed `ACTIVE` until the unit recovered, and no new problem opened for it. The Problems app wrote two Davis events of its own, a `PROBLEM_UPDATE` and a `CUSTOM_ANNOTATION`, which no problem lists. A monitored host suspended for about 15 minutes on the same day raised no Davis event and no problem, so there is still no built-in problem to read.
- Not verified: Davis built-in problems with no settings object behind them (the authorless list), severity, a root cause entity and a duplicate are still read from Dynatrace's documented fields, and their tests run on hand-written records (`tests/fixtures/dynatrace/unverified/`). Check the authorless list on a first real run.
- Not covered: tenants that still use classic metric events (`builtin:anomaly-detection.metric-events`), Dynatrace Managed, and classic access tokens.

### What aqa does not read

Which signals a detector depends on, who else reads them and what they cost is tvt's evidence (`tvt scan --source dynatrace`). aqa does not collect it from the tenant. It will read it from `tvt export` when tvt ships that file. `tvt usage --source dynatrace` holds dashboard views only, which say nothing about alerts.

## How these were tested

Opsgenie, Grafana OnCall and incident.io are tested against fake transports built from the response samples in the vendor's API reference. As of this release, none of the three has been run against a live account. Dynatrace is tested from recorded responses, as described above. Two details aren't spelled out in the vendor docs and are worth checking on a first real run:

- Opsgenie: the docs list `>=` and `<` for search fields and epoch milliseconds for `createdAt`, but give no `createdAt` range example. The docs also don't define the unit of `report.ackTime`. aqa reads it as milliseconds after creation, and reads a value that looks like an epoch timestamp as one.
- Grafana OnCall: alert group labels aren't part of the documented response, so aqa reads them from the last alert's payload.
