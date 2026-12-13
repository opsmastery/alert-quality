# Task list

Task IDs use the `AQA-` prefix. The MVP acceptance criteria come from the spec.

## v0.1.0 (MVP)

- [x] AQA-101 Package layout (`src/aqa`), pyproject, ruff, pytest, CI
- [x] AQA-102 Ingest: Alertmanager webhook archive and Prometheus `ALERTS`, read-only, fail on any source error
- [x] AQA-103 Ingest: PagerDuty incidents and log entries (acks, notes, resolves), paginated
- [x] AQA-104 Ingest: Alertmanager silences, incident CSV, evidence feed
- [x] AQA-105 DuckDB store, one file per analysis
- [x] AQA-106 Join pages to firings; per-rule metrics; team roll-ups; incident coverage and missed incidents
- [x] AQA-107 Policy file for "actioned" with team and rule overrides, confidence per grade, label sample and calibration
- [x] AQA-108 Detectors: never actioned, self-resolving, flapping, duplicate, delivery failures; findings per rule with instance counts
- [x] AQA-109 Backtest engine: fetch once, chunked range queries, compound rules, `keep_firing_for`, threshold × `for` sweep, lead-time credit, noise budget, baseline (median, MAD) thresholds
- [x] AQA-110 HTML and JSON report
- [x] AQA-111 `aqa propose`: rule edits that keep comments, validation, PR.md, inhibitions; `--apply` on a new branch, draft PR via gh or glab
- [x] AQA-112 `aqa demo` on synthetic lab cases
- [x] AQA-113 Docs, ADRs 0001 and 0002
- [x] AQA-114 Read-only run against the tvt lab Prometheus (7 days, 13 rules)
- [ ] AQA-115 Run on the lab stack with the OTel demo app and chaos-injected noise, with PagerDuty connected
- [ ] AQA-116 Run on an external team's history; gate: they merge at least one proposed change

## Next (months 2 to 4)

- [ ] AQA-201 Missed-incident detector that drafts a rule from the incident's leading signal (SLO burn rate preferred)
- [x] AQA-202 Wrong-severity and cause-based paging detectors
- [ ] AQA-203 Opsgenie, Grafana OnCall and incident.io sources
- [x] AQA-204 Fires during maintenance and silent-for-90-days detectors
- [ ] AQA-205 Read rule signals and cost from tvt's export file
- [ ] AQA-206 Calibration: suggested policy edits from label disagreements
- [x] AQA-207 Alerts per incident in the team roll-up
