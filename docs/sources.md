# Paging and incident sources

aqa reads every source read-only. Every request carries the aqa source tag (`X-Source` and the aqa user agent). If a source fails, the whole ingest fails: aqa never analyzes half the data.

| Source | Gives | Config key |
| --- | --- | --- |
| PagerDuty | Pages, acks, resolves, notes | `pagerduty` (see [configuration.md](configuration.md)) |
| Opsgenie | Pages, acks, closes, optional notes | `opsgenie` |
| Grafana OnCall / Grafana IRM | Pages (alert groups), acks, resolves, optional resolution notes | `grafana_oncall` |
| incident.io | Incident records for coverage and missed incidents | `incident_io` |
| CSV | Incident records | `incidents_csv` |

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

## How these were tested

Each source is tested against fake transports built from the response samples in the vendor's API reference. As of this release, none has been run against a live account. Two details aren't spelled out in the vendor docs and are worth checking on a first real run:

- Opsgenie: the docs list `>=` and `<` for search fields and epoch milliseconds for `createdAt`, but give no `createdAt` range example. The docs also don't define the unit of `report.ackTime`. aqa reads it as milliseconds after creation, and reads a value that looks like an epoch timestamp as one.
- Grafana OnCall: alert group labels aren't part of the documented response, so aqa reads them from the last alert's payload.
