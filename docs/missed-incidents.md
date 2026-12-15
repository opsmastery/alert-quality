# Missed incidents

An incident with no alert, or one where people noticed before the first alert, is a gap in coverage. For each service with gaps, aqa looks for the signal that moved first and drafts a rule on it. The draft goes into its own rule file, `aqa-drafted-rules.yml`, next to your rules. aqa never adds it to an existing file.

## Which incidents count

| Case | How aqa knows |
| --- | --- |
| Missed | No firing matched the incident (see coverage in [metrics.md](metrics.md)) |
| Late | The first matching alert came after the incident's `detected` time. Add a `detected` column to the incidents CSV (an ISO 8601 time, when a person noticed). Without it, late detection can't be checked |

Incidents with no `service` get a finding that asks you to record it: without a service there is nothing to query.

## Finding the leading signal

For each service, aqa runs one range query per signal template in `missed_incident.signals`, with `$service` replaced. The defaults:

| Name | Kind | Query |
| --- | --- | --- |
| error ratio | ratio | `http_requests_errors_total` over `http_requests_total` |
| 5xx ratio | ratio | `http_requests_total{code=~"5.."}` over all requests |
| 5xx ratio (OpenTelemetry) | ratio | `http_server_request_duration_seconds_count` with `http_response_status_code=~"5.."` |
| p99 latency | latency | `histogram_quantile(0.99, ...)` on `http_request_duration_seconds_bucket` |

Replace them with your own metric names. Ratio templates should use a `[5m]` range: the burn-rate draft swaps it for `[1h]` in its long window.

The service name is escaped for a double-quoted PromQL string (backslashes, quotes and newlines), so put `$service` inside double quotes, as the defaults do. It is not escaped for regular expressions: use an equality matcher (`=`), not `=~`.

For every template that returns data, aqa:

1. takes a baseline (median and median absolute deviation) from the time outside that service's incidents and the lead window (`backtest.lead_time`);
2. records how many minutes before the incident start the signal first went above median + 5 x MAD (the lead);
3. drafts a rule and simulates it over the whole window.

The draft that catches the most incidents wins. Ties go to a burn-rate draft, then the longer lead, then fewer alerts outside incidents.

## The draft

- **Ratio signals become an SLO burn-rate rule** (preferred). The error budget is `1 - missed_incident.slo_target` (default 0.999). aqa tries burn factors 14.4, 6, 3 and 1 and keeps the largest one that catches the incidents within `backtest.noise_budget_per_week`. The rule requires both the 5m and the 1h ratio above the factor times the budget, the usual multiwindow form.
- **Other signals become a threshold rule**: median + 5 x MAD (or 3 x MAD if 5 catches nothing), rounded to three significant digits, `for: 5m`.

Each draft is labeled `severity: page` with the service and team, and carries an `aqa_drafted_from` annotation naming the incidents. `aqa propose` validates the drafted file like any edited file (re-parsed, and `promtool check rules` when it's on the PATH) and lists the drafts in the PR body with their simulation results. If a rule with the same name already exists, the draft is skipped and the skip is listed.

## Limits

- Drafts are evaluated on the same window they were fitted on. Treat them as a starting point for review, never as a tested rule.
- Signals come from templates. If your services expose other metrics, a missed incident gets a finding with no draft until you add a template.
- Several series from one template (a query that isn't fully aggregated) are combined by taking the maximum at each step.
