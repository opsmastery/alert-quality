# Configuration (`aqa.yaml`)

`aqa init` writes a commented starting point. Every key is optional; missing keys take the defaults below. Relative paths are resolved from the folder holding `aqa.yaml`. Unknown top-level keys and unknown sources are errors, so typos fail early (`aqa check`).

## Window and time

| Key | Default | Meaning |
| --- | --- | --- |
| `window.days` | `30` | Window length when `--since` is not given |
| `window.since`, `window.until` | unset | RFC 3339 times. `--since`, `--until` and `--days` on `aqa ingest` win. Without an end, the window ends now (rounded to the minute) |
| `timezone` | `UTC` | IANA zone for after-hours pages |
| `after_hours.start`, `after_hours.end` | `22:00`, `07:00` | Local after-hours range |
| `shift_hours` | `168` | On-call shift length, for pages per shift |

## Sources

All sources are read-only. Configure the ones you have.

| Key | What aqa reads |
| --- | --- |
| `alertmanager_archive` | Path or glob of archived webhook payloads (JSON lines or a JSON array). Used for firings when present |
| `prometheus.url` | `ALERTS{alertstate="firing"}` for firings when there is no archive, `alertmanager_notifications_failed_total` for delivery failures, and range queries for backtests |
| `prometheus.step` | Evaluation step for history and backtests (default `60s`; a rule group's `interval` wins for its rules) |
| `prometheus.token_env` | Environment variable holding a bearer token |
| `prometheus.alerts_query` | Override the firings query |
| `alertmanager.url`, `alertmanager.token_env` | `GET /api/v2/silences`: silences are negative evidence |
| `pagerduty.token_env` | Environment variable with a read-only REST key (default `PAGERDUTY_API_TOKEN`) |
| `pagerduty.service_ids` | Limit to these services |
| `pagerduty.rule_pattern` | Regex whose first group is the rule name in an incident title. The default reads Alertmanager's `[FIRING:n] AlertName ...` |
| `opsgenie`, `grafana_oncall`, `incident_io` | Other paging and incident sources. See [sources.md](sources.md) |
| `dynatrace` | Anomaly detectors as alert definitions and problems as firings, with a platform token. Keys: `environment` (or `DT_ENVIRONMENT`), `token_env` (default `DT_PLATFORM_TOKEN`), `problems`, `record_limit`, `scan_limit_gib`, `url`. See [sources.md](sources.md#dynatrace) |
| `incidents_csv` | `start,end,name` rows, plus optional `id`, `service`, `team` and `detected` (when a person noticed) |
| `evidence` | Path or glob of evidence events (JSON lines or CSV). See [policy.md](policy.md) |

`aqa ingest --source dynatrace` reads that one source and nothing else. If `aqa.yaml` does not exist, it runs from the environment variables alone.

`rule_files` lists the Prometheus rule files (globs allowed) used for backtests and `aqa propose`.

## Policy

`defaults`, `teams` and `rules` define what "actioned" means. See [policy.md](policy.md).

## Detectors

| Key | Default |
| --- | --- |
| `detectors.never_actioned.min_firings_per_30d` | `10` |
| `detectors.never_actioned.max_actionable_rate` | `0.10` |
| `detectors.self_resolving.max_duration` | `5m` |
| `detectors.self_resolving.min_share` | `0.5` |
| `detectors.flapping.cycles`, `.within`, `.min_episodes` | `3`, `1h`, `2` |
| `detectors.duplicate.within`, `.min_share`, `.min_firings` | `2m`, `0.8`, `5` |
| `detectors.page_match.within` | `5m` (how far a page may be from its firing) |
| `detectors.maintenance.min_firings`, `.min_share` | `3`, `0.2` |
| `detectors.silent_rule.min_days` | `90`: shorter windows skip the detector and say so in the report |
| `detectors.wrong_severity.min_night_pages`, `.min_share` | `5`, `0.8` |
| `detectors.cause_based.min_pages`, `.metric_patterns` | `5`; regexes matched against the rule's metric names: `cpu`, `memory`, `node_load`, `node_disk`, `filesystem`, `inode`, `swap` |
| `missed_incident.slo_target` | `0.999`: the error budget for drafted burn-rate rules |
| `missed_incident.signals` | Signal templates tried for each service with missed incidents: `name`, `kind` (`ratio` or `latency`), `expr` with `$service` inside double quotes. See [missed-incidents.md](missed-incidents.md) |

## Backtest

| Key | Default |
| --- | --- |
| `backtest.lead_time` | `15m`: an alert starting this long before an incident still catches it |
| `backtest.noise_budget_per_week` | `2` alerts per rule per week, used when there are no incidents |
| `backtest.rules` | `flagged` (rules a detector flagged) or `all` |
| `backtest.for_grid` | `0s, 1m, 2m, 5m, 10m, 15m, 30m` (plus the current value) |
| `backtest.keep_firing_for_grid` | `0s, 5m, 10m, 15m`, swept for flapping rules |
| `backtest.threshold_factors` | `0.8, 0.9, 1.1, 1.25, 1.5, 2.0` times the current threshold |
| `backtest.baseline_k` | `3, 5`: median plus k times MAD as extra candidates |
| `backtest.max_points_per_query` | `11000`, Prometheus' per-series limit |

## Proposals and calibration

| Key | Default |
| --- | --- |
| `propose.demote_label`, `propose.demote_to` | `severity`, `ticket` |
| `labels_sample_size` | `15` pages per team in the labelling sample |
| `calibration.min_support` | `2`: labelled pages that must agree before a policy edit is suggested |
| `calibration.max_within` | `7d`: how far after a page to look for evidence a longer window would reach |
