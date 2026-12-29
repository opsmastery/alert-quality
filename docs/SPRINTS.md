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

- [x] AQA-201 Missed-incident detector that drafts a rule from the incident's leading signal (SLO burn rate preferred)
- [x] AQA-202 Wrong-severity and cause-based paging detectors
- [x] AQA-203 Opsgenie, Grafana OnCall and incident.io sources
- [x] AQA-204 Fires during maintenance and silent-for-90-days detectors
- [ ] AQA-205 Read rule signals and cost from tvt's export file
- [x] AQA-206 Calibration: suggested policy edits from label disagreements
- [x] AQA-207 Alerts per incident in the team roll-up

## Dynatrace as an alert source

One branch and one pull request per task. Tests run from scrubbed recorded responses: CI needs no tenant and no credentials. Every read is read-only, and no task sends a billed query unless it says so.

- [x] AQA-218 Tenant spike and fixtures: record which read scopes a platform token needs for problems and for Davis anomaly detector settings (`builtin:davis.anomaly-detectors`, DQL in `analyzer.input`), capture and scrub the responses, and add a check that fails on an unscrubbed fixture. Anything the tenant cannot show is built from the documented shape and marked unverified
- [x] AQA-219 Definitions: `ingest/dynatrace.py` reads anomaly detectors into the rule model (name, owner if any, query text, thresholds where they exist)
- [x] AQA-220 Firing history: problems with start, end, severity, affected entity and the detector that raised them, as firings. Read-only, any source error fails the run
- [x] AQA-221 Authorless detection: Davis built-in problems, which no person wrote a rule for, listed as their own class with firing and actioned counts and no invented owner
- [ ] AQA-222 Shared evidence: read tvt's export file where tvt already exports what aqa needs, so `dynatrace.py` stays at the two reads above. Checked Dec 20, 2026: `tvt usage --source dynatrace` writes dashboard views only (no detector rows, by design), and `tvt export` is not released. Nothing to read yet. A test now holds `dynatrace.py` to the two reads. The reader itself waits on `tvt export`, with AQA-205
- [x] AQA-223 Honest limits: a detector whose metric data aqa cannot fetch (DQL-defined detectors) is reported as "analysed for noise only", with the reason, and gets no backtest or threshold proposal
- [x] AQA-224 Docs, CHANGELOG, an example config and a `--source dynatrace` line in the CLI help
- [x] AQA-229 Capture a real Dynatrace problem: the seeded detector fired once on the trial tenant, and the reader is tested against the scrubbed record
- [x] AQA-230 Capture a problem OneAgent raised: affected entities, mute status and maintenance, scrubbed, with the reader tested against it. Captured Dec 29, 2026 in three states: events held back under a maintenance window, a problem active, and the same problem closed. An OS services monitoring policy on the monitored host raised it, so it is not built-in detection with no settings object behind it. The reader listed it as authorless: fixed, it now names the policy's settings object. The problem carries no `event.severity` and no `root_cause_entity_id`. What is still unseen moved to AQA-233
- [x] AQA-231 Mute status: a problem nobody muted carries `dt.davis.mute.status` `NOT_MUTED`, and the reader labelled it `muted`. Only `MUTED` is read as muted
- [x] AQA-233 Capture what no problem on the trial tenant had shown. Captured Dec 29, 2026: a muted problem. A problem closed by hand in the Problems app carries `dt.davis.mute.status` `MUTED`, and the reader is tested against it with no code change. Tried and not raised: a built-in problem, with the monitored host suspended for about 15 minutes. The rest moved to AQA-238
- [ ] AQA-238 Capture what is still unseen on a tenant: `event.severity`, `root_cause_entity_id`, a duplicate (`dt.davis.is_duplicate` true) and a built-in problem with no settings object behind it. Their tests still run on hand-written records. One failing unit on one host cannot show them: a root cause and a duplicate need more than one monitored entity, and a suspended host raised nothing in about 15 minutes
- [x] AQA-236 Settings link, follow-ups from the AQA-230 review: the event's settings object wins over a detector with the same event name, a schema no capture has shown is named as unseen in the report, and under a rule name shared by a policy and built-in detection the authorless list counts only the firings with nothing behind them
- [x] AQA-237 Scrubber: replace the UUID inside a settings object ID and the event correlation tag, fail the check on a real one and on a real Davis event ID or correlation ID, and scrub the committed fixtures again

## Review fixes (Dec 2026)

- [x] AQA-208 Parse timestamps with any number of fraction digits on Python 3.10
- [x] AQA-209 Backtest: never recommend a noisier setting to catch incidents by chance
- [x] AQA-210 Silences: evaluate regex and negative matchers instead of dropping them
- [x] AQA-211 Duplicates: no inhibition without shared labels to scope it
- [x] AQA-212 Duplicate alert names: no backtest or proposal for an ambiguous name
- [x] AQA-213 PagerDuty: read log entries only for the incidents in scope, and split windows past the 10,000 cap
- [x] AQA-214 Join: match pages only against firings that started near them
- [x] AQA-215 Drafts: escape service names in signal queries
- [x] AQA-216 `propose --apply`: apply a proposal that has only inhibitions

## Release

- [x] AQA-217 Release candidate v0.1.0-rc.1: changelog section, install from the tag, local CI in CONTRIBUTING
- [x] AQA-228 Release candidate v0.1.0-rc.2: version, changelog section, install from the tag
- [x] AQA-227 Release workflow: signed checksums, SBOMs and a draft release from a tag, with an unsigned build on pull requests and a signed dry run by hand
- [x] AQA-234 Install from the release files: the README installs the wheel from the release page and names `git`, and the release guide has a clean install check, run on v0.1.0-rc.2

## Lab run fixes (Dec 2026)

- [x] AQA-225 Lab ground truth: CPUHigh is not expected to flap on the live lab
- [x] AQA-226 Delivery failures: name the receiver from the Alertmanager config when the metrics don't

## Maintenance

- [x] AQA-232 Raise the Python floor to 3.11 and run the local CI on 3.11 to 3.15
- [x] AQA-235 `test_apply_refuses_a_dirty_tree` is skipped when `git` is not installed, like the two tests next to it
