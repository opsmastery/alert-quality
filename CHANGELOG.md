# Changelog

All notable changes are recorded here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses [semantic versioning](https://semver.org/).

## [Unreleased]

### Changed

- The README installs the release candidate from the wheel on the release page, with a checksum step and an offline variant, instead of from the git tag. It now names `git` as a requirement of `aqa propose --apply` and of the test suite (AQA-234).
- The release guide has a clean install check: before the tag on a local build, and on the draft release before it is published. A new container with no network and only the release files installs the wheel, runs the demo and runs the sdist's tests against the installed wheel (AQA-234).
- The oldest supported Python is now 3.11, up from 3.10. Python 3.10 can no longer install new versions: stay on v0.1.0-rc.2 or move to 3.11 or later. The local CI now runs on 3.11, 3.12, 3.13, 3.14 and 3.15. Timestamp parsing relies on `datetime.fromisoformat`, which reads a `Z` suffix and any number of fraction digits from 3.11 on, so the 3.10 workaround is gone. Results do not change (AQA-232).
- The Dynatrace problems reader is checked against a real record: one problem raised by an anomaly detector and closed, captured from a tenant on Dec 24, 2026, with the Davis event that links it to its detector. Field names, the detector link and the scopes are confirmed. Davis built-in problems, severity, entities, duplicates and muting are still from the documented fields. The docs no longer say the two queries scan 0 bytes: they scanned 36,201 bytes each on a tenant with one problem (AQA-229).
- Dynatrace fixtures: two Davis built-in CPU Saturation events, captured from a tenant on Dec 28, 2026 after a CPU load on a monitored host. They have the category `WARNING` and opened no problem. They confirm the affected entity field of a built-in event. A built-in problem, severity, a duplicate and a muted record are still from the documented fields. No reader code changes (AQA-230).
- Dynatrace fixtures: a problem OneAgent raised for a failed systemd unit, captured from a tenant on Dec 29, 2026 in three states: held back under a maintenance window, active, and closed. They confirm the affected entity field on a problem, an active problem with no `event.end` and the maintenance flag. A maintenance window did not set the mute status. Severity, a root cause entity, a duplicate, a muted problem and a built-in problem with no settings object are still from the documented fields (AQA-230).
- `scripts/dtscrub.py` replaces Davis event IDs, event correlation IDs, the entity ID inside a settings object ID and host names given as a list, and its check fails on a real entity ID or IP address (AQA-230).
- `scripts/dtscrub.py` also replaces the object's own UUID inside a settings object ID and `dt.event.correlation_tag`, and its check fails on a real one, and on a real Davis event ID or correlation ID. The committed Dynatrace fixtures were scrubbed again: ten files changed, in those values only. No reader code changes (AQA-237).
- Dynatrace fixtures: a problem closed by hand in the Problems app, captured from a tenant on Dec 29, 2026 in two reads. It is the first captured problem with `dt.davis.mute.status` `MUTED`, and the reader labels it `muted` with no code change. A manual close ends the problem while its event stays active, and a maintenance window does not mute. `scripts/dtscrub.py` replaces the ID of the event the Problems app writes for the close. Severity, a root cause entity, a duplicate and a built-in problem with no settings object are still from the documented fields (AQA-233, AQA-238).

### Fixed

- The test suite no longer fails on a machine without `git`: `test_apply_refuses_a_dirty_tree` is skipped there, like the two tests next to it (AQA-235).
- A Dynatrace problem raised by a settings object that is not an anomaly detector, such as an OS services monitoring policy, was listed as authorless detection. A person wrote that policy. The firing now has `detector_link` `settings` and carries the settings object ID and schema, and the report lists the rule as analysed for noise only instead of authorless. Found on the problem captured on Dec 29, 2026 (AQA-230).
- A Dynatrace problem whose event names a settings object was still tied to an anomaly detector that sets the same event name. The event wins now: the firing has `detector_link` `settings` and is not graded with that detector. The report also says when a problem comes from a settings schema no capture has shown (every schema but `builtin:os-services-monitoring`), and the authorless list now counts firing by firing: under a name that holds both policy-raised firings and firings with nothing behind them, it lists the second kind only and gives the number of the others as `other_firings`. A name with only built-in firings is listed as before. No captured record shows either case: the tests run on hand-written records (AQA-236).
- Dynatrace problems that nobody muted were labelled `muted`. A tenant returns `dt.davis.mute.status` as `NOT_MUTED` for them, and the reader took any value as muted. Only `MUTED` counts now. The label is stored with the firing and no detector reads it: a report changes only where an evidence matcher is written on `muted`. Found on the captured record of Dec 24, 2026 and on a second read of the tenant on Dec 28. The tenant has a monitored host and has raised no Davis built-in problem yet, so severity, affected entities, a duplicate and a muted problem are still from the documented fields (AQA-231).

## [0.1.0-rc.2] - 2026-12-23

### Release

- Release workflow (`.github/workflows/release.yml`): a `v*` tag builds the sdist and wheel, one SPDX SBOM per archive and `checksums.txt`, signs the checksums as one Sigstore bundle with keyless cosign and creates a draft release. A pull request that changes the release setup builds the same files unsigned, and a manual run signs and verifies without publishing. `scripts/release_build.sh` builds the files, and `docs/releasing.md` has the steps (AQA-227). `checksums.txt` no longer lists itself, which made the first manual run fail at verification.

### Fixed

- Delivery failures had an empty receiver when Alertmanager runs without `--enable-feature=receiver-name-in-metrics` (the default). With `sources.alertmanager` set, aqa now reads the running config and names the receiver when only one uses the failing integration, or lists the candidates, and the fix asks for the flag. The lab's Alertmanager now runs with the flag (AQA-226).
- Lab ground truth expected `CPUHigh` to flap, but the lab's CPU model never crosses its threshold 3 times in an hour. The 2026-12-22 lab run scored that check as a miss although aqa was right (AQA-225).

### Added

- Dynatrace source groundwork: recorded and scrubbed responses from a platform-only tenant, a capture script, a scrubber with a check the test suite runs, and ADR 0003 on what a read-only platform token can read (AQA-218).
- Dynatrace anomaly detectors (`builtin:davis.anomaly-detectors`) read as alert definitions with `sources.dynatrace`: name, DQL query text, threshold and sample counts where the detector has them, author, and an owner only when Dynatrace returns one. Read-only, with a platform token. They are stored with the analysis; the report does not use them yet (AQA-219).
- Dynatrace problems read as firings, with start, end, severity, category, affected entity and the anomaly detector that raised them. Read by DQL on `dt.davis.problems` and `dt.davis.events`, with a scan limit and a record limit on every request. A Grail notification, a failed query or any HTTP error fails the ingest, and the scanned bytes are printed. Unverified: written from the documented fields, since no tenant with problems has been captured (AQA-220).
- Authorless detection: Dynatrace problems that no settings object raised (Davis built-in detection) are listed as their own class in the report, with firings, pages and actioned counts, and as an `authorless_detection` finding per alert. No owner is shown and none is guessed, and no change is ever proposed for them (AQA-221).
- Honest limits for vendor-defined rules: a Dynatrace detector is reported as "analysed for noise only", with the reason. aqa cannot fetch the data behind a DQL query, so these rules get no backtest and no threshold proposal, and any change a detector would have proposed is withheld. The report lists them with the threshold and query that were read (AQA-223).
- `aqa ingest --source dynatrace` reads the Dynatrace source alone, from `DT_ENVIRONMENT` and `DT_PLATFORM_TOKEN`, with or without an `aqa.yaml`. Docs for the source, `examples/aqa-dynatrace.yaml`, and a Dynatrace block in the `aqa init` sample (AQA-224).

## [0.1.0-rc.1] - 2026-12-16

First release candidate.

### Added

- `aqa init`, `check`, `ingest`, `report`, `propose`, `demo` and `version`.
- Read-only ingest from the Alertmanager webhook archive, Prometheus `ALERTS`, Alertmanager silences and delivery-failure metrics, PagerDuty incidents and log entries, an incident CSV and an evidence feed. Any source failure fails the run.
- One DuckDB store per analysis.
- Per-rule metrics, grades and confidence; team roll-ups; incident coverage and missed incidents.
- A policy file for "actioned" with team and rule overrides, a labelling sample and calibration.
- Detectors: never actioned, self-resolving, flapping, duplicate, delivery failures, threshold inside the normal range.
- Backtest engine: one chunked range query per rule leaf, in-memory sweep of threshold, `for` and `keep_firing_for`, compound rules, lead-time credit and a noise budget.
- HTML and JSON reports (`aqa.report/v1`).
- Proposals: rule edits that keep comments, validation with `promtool` when available, PR description, Alertmanager inhibitions, and `--apply` to a new branch with a draft PR.
- `aqa demo` on synthetic lab cases.
- Alerts per incident in the team roll-up, and the number of alerts per incident in the coverage table (AQA-207).
- Fires-during-maintenance detector over silences and a new `maintenance` evidence kind, with a suggested `time_intervals` entry for recurring windows; silent-rule detector for 90+ day windows, never proposing removal (AQA-204).
- Wrong-severity detector (night pages answered only in the morning) and cause-based paging detector (CPU, memory, disk and similar rules that matched no incident), with metric names read from the rule expression (AQA-202).
- Missed-incident rule drafting: finds the signal that led each missed or late incident and drafts an SLO burn-rate or threshold rule, simulated over the window, into `aqa-drafted-rules.yml`. Incidents CSV gains a `detected` column, and the report marks alerts that came after people noticed (AQA-201).
- Calibration suggests policy edits from label disagreements: extend, add, shorten or remove an action condition, each with the YAML to paste and the labels it fixes and breaks (AQA-206).
- Opsgenie and Grafana OnCall (Grafana IRM) paging sources, and incident.io as an incident source, all read-only (AQA-203).

### Fixed

- Timestamps with 1, 2, 4 or 5 fraction digits (Go drops trailing zeros) failed to parse on Python 3.10 and stopped the ingest (AQA-208).
- A backtest could recommend a much noisier setting because its alerts overlapped incidents by chance (a rule that never fired was tuned to 895 alerts a week). Settings that add unrelated alerts are now eligible only inside the noise budget (AQA-209).
- Silences with regex or negative matchers had those matchers dropped, which widened them: `alertname=~"Disk.*", cluster="prod"` matched every prod alert, counting pages as silenced and flagging unrelated rules as firing during maintenance. Every matcher is now evaluated as Alertmanager does (AQA-210).
- The duplicate detector proposed an Alertmanager inhibition without `equal` when the two rules shared no labels, which would mute the target alert everywhere whenever the source fired anywhere. It now proposes none in that case, and `aqa propose` refuses unscoped inhibitions from older reports (AQA-211).
- An alert name defined more than once (the same name at two severities) was backtested and edited through its first definition only, scored on the firings of all of them. Those names now get no backtest and no proposed edit (AQA-212).
- PagerDuty log entries were read for the whole account, so setting `service_ids` did not help: a busy account failed at the 10,000 result cap even for one quiet service. aqa now reads log entries per incident when that is fewer requests, keeps only entries for incidents in scope, and splits a window in half instead of failing when it holds more than 10,000 results (AQA-213).
- Matching pages to firings compared every page with every firing of its rule, so a noisy rule with 20,000 pages and 20,000 firings took minutes. Each page now looks only at firings that started within `detectors.page_match.within` of it, with the same results (AQA-214).
- Service names were put into signal queries unescaped, so a name with a quote ended the label matcher and the rest was read as PromQL. They are now escaped for a double-quoted PromQL string (AQA-215).
- `aqa propose --apply` refused a proposal with inhibitions but no rule edits ("no rule file changes to apply"), although it writes inhibitions too. It now applies it, and refuses only a proposal with nothing in it (AQA-216).

[Unreleased]: https://github.com/opsmastery/alert-quality/compare/v0.1.0-rc.2...HEAD
[0.1.0-rc.2]: https://github.com/opsmastery/alert-quality/releases/tag/v0.1.0-rc.2
[0.1.0-rc.1]: https://github.com/opsmastery/alert-quality/releases/tag/v0.1.0-rc.1
