# Known limits (v0.1.0)

Listed so nobody has to find them the hard way.

- **PromQL is split, not parsed.** Thresholds are found at the top level of each `and`/`or`/`unless` leaf. Comparisons with `bool`, vector-to-vector comparisons and anything aqa can't split are opaque: only `for` and `keep_firing_for` are swept for them. `aqa check` shows how each rule will be treated.
- **One threshold per rule is swept.** On compound rules the first threshold leaf is swept; the others keep their values.
- **Simulation accuracy is one evaluation interval.** Range queries at the step approximate rule evaluation; series that appear and disappear between steps can differ slightly. Compare `observed_firings` with `simulated_current_alerts`.
- **Recording rules are queried as they are now.** If a recording rule a rule depends on changed during the window, the backtest replays today's data, not what the rule saw.
- **Calibration suggests timed conditions only.** It extends, adds, shortens or removes `incident_linked`, `change_on_service`, `runbook_executed` and `ticket_created`. It doesn't suggest `note_contains` words.
- **Drafted rules are fitted and checked on the same window.** See [missed-incidents.md](missed-incidents.md).
- **Incident coverage needs incident records.** Without them there is no coverage, no missed incidents, and backtests use the noise budget. "First alert after a human noticed" needs the CSV's `detected` column.
- **Pages are matched to rules by title.** PagerDuty incidents are matched to rules with `pagerduty.rule_pattern` (Alertmanager's default title format). Custom titles need a custom pattern.
- **PagerDuty classic pagination stops at 10,000 results.** aqa splits a window in half until each part fits, so large accounts cost more requests but never truncate. A single minute with more than 10,000 results still fails the run. Log entries (acks, notes, resolves) can't be filtered by service, so aqa reads them one incident at a time when that is fewer requests than the account-wide log, and keeps only entries for the incidents it read.
- **Opsgenie, Grafana OnCall and incident.io are tested against documented samples only.** See [sources.md](sources.md).
- **Not yet:** GitLab merge requests are opened with `glab` but only GitHub is tested end to end; 2026 detectors (renamed signal, unroutable alert, uncovered service); reading rule signals and cost from tvt's export file.
- **An alert name defined more than once is analyzed as one rule.** Firings, pages and grades pool every definition (for example `DiskFull` at a ticket and a page threshold), because history carries only the name. aqa reports the duplicate, but runs no backtest and proposes no edit for it: give each definition its own name to get those.
- **Maintenance windows come from silences and the evidence feed.** aqa doesn't read Alertmanager's `mute_time_intervals` or `time_intervals`, so firings already muted by them still count as firings inside no window. Declare change windows as `maintenance` evidence.
- **Dynatrace detectors are analysed for noise only.** aqa reads a detector's DQL query and threshold, and grades it on its problems. It cannot fetch the data behind a DQL query, so there is no backtest, no threshold sweep and no proposed change for these rules, and `aqa propose` never writes to a tenant. The report lists each such rule with the reason. Davis built-in detection has no query or threshold at all.
- **The Dynatrace problems reader is unverified.** It was written from Dynatrace's documented fields, because the tenant it was tested on has never raised a problem. Read the first report from a real tenant with that in mind. See [ADR 0003](adr/0003-dynatrace-on-a-platform-token.md).
