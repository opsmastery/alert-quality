# Backtest engine

The backtest searches for a better setting for a rule and shows the evidence. It runs for rules a detector flagged for tuning (or every rule with `backtest.rules: all`).

## Fetch once, simulate in memory

1. The rule's expression is split into set operations (`and`, `or`, `unless`, with `on` and `ignoring`) and leaves. A leaf that compares a vector with a number (`<vector> > 0.05`, or `0.05 < <vector>`) is a threshold leaf. Anything else is an opaque leaf. See [ADR 0002](adr/0002-promql-splitting.md).
2. One range query per leaf over the window, at the rule group's `interval` (or `prometheus.step`). The client splits it into chunks under `max_points_per_query`. Every candidate setting is then evaluated in memory, so a sweep adds no load on Prometheus.
3. For every candidate, the full expression is evaluated at each step: threshold leaves are compared with the candidate threshold, opaque leaves are true where they return a sample, and set operations combine series by their match labels.
4. Each series' condition runs through Prometheus' alert states: pending until `for` has passed, firing until the first false evaluation, or `keep_firing_for` after it. A condition that comes back while the alert is still kept firing continues the same alert. Timing is accurate to one evaluation interval.

## The grid

- Thresholds: the current one, the current one times `threshold_factors`, median plus 3 and 5 times MAD of the swept leaf's values (minus, for `<` rules), and the 90th and 99th percentiles. On compound rules, the first threshold leaf is swept and the others keep their values.
- `for`: `for_grid` plus the current value.
- `keep_firing_for`: the current value, or `keep_firing_for_grid` for flapping rules.

## Scoring

Per setting: alerts, alerts per week, firing hours, incidents caught, unrelated alerts and median detection delay.

An alert catches an incident when it **starts** between `lead_time` (15 minutes) before the incident and the incident's end, and its service matches when both have one. An alert that was already firing doesn't catch anything. That stops a setting that fires all the time from looking good.

## Choosing

- Only settings that catch every incident the current setting caught are eligible.
- A setting may send more unrelated alerts than the current one only while it stays inside the noise budget. Catching more incidents never buys more noise: a threshold inside the normal range fires so often that some of its alerts overlap incidents by chance, most of all incidents with no service, which count for every rule.
- **Incidents mode** (relevant incidents exist): most incidents caught, then fewest unrelated alerts, then fastest detection, then closest to the current setting.
- **Noise-budget mode** (no incidents): if the current setting is within the budget (2 alerts per week), keep it. Otherwise pick the most sensitive setting within the budget, among settings that are **no more sensitive** than the current one (same or higher threshold for `>`, same or longer `for`) and that still fire at least once. Without incident evidence aqa never makes a rule more sensitive, and never "tunes" a rule into silence.

The report shows the whole grid with the current setting and the recommendation marked, plus `observed_firings` next to `simulated_current_alerts`. If those two differ a lot, the simulation doesn't match how the rule really fired (for example, recording rules changed during the window), and the recommendation deserves less trust.

On the lab stack (Prometheus 3.5, 7 days) the simulation reproduced 444 of 445 observed firings of a flapping rule.
