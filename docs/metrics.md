# Metrics, detectors and grades

## Joining the timeline

Each firing (one interval of one label set) is matched to the page of the same rule that started closest to it, within `detectors.page_match.within` (5 minutes). A page with no firing still counts, so a missing archive doesn't hide pages. With a paging source, firings without a page are counted as firings but not pages. Without one, every firing is treated as a page and the report says so.

## Per-rule metrics

| Metric | Definition |
| --- | --- |
| `firings` | Firing intervals in the window |
| `pages` | Firings that paged |
| `instances` | Distinct label sets: findings are one per rule, with this count |
| `actionable_rate` | Actioned pages divided by judged pages (see [policy.md](policy.md)); empty when confidence is unknown |
| `self_resolve_rate` | Pages that resolved before anyone acknowledged them (needs a paging source) |
| `short_lived_rate` | Firings that lasted no longer than `self_resolving.max_duration` |
| `flap_episodes` | Separate bursts of `cycles` or more starts of the same instance within `within` |
| `median_tta_min` | Median minutes from page to first acknowledgement |
| `after_hours_pages` | Pages starting between `after_hours.start` and `.end` in `timezone` |
| `incidents_first`, `incidents_late` | Incidents where this rule was the first alert, or fired later. An alert counts if it starts between `lead_time` before the incident and its end, and its service (and team) match when both sides have one |

Team roll-ups: rules, pages, pages per shift, noise ratio (pages not actioned), after-hours pages, incidents, missed incidents (incidents with no alert) and alerts per incident. An incident without a team is assigned to the team whose alerts cover its service.

`alerts_per_incident` is the mean number of firings that matched each of the team's incidents, over the incidents that had at least one alert (missed incidents are counted separately). One incident that sets off twelve alerts is twelve interruptions for one problem: a high number points at duplicates to inhibit or rules to merge.

## Grade

A score from 0 to 100, then a letter (A at 85+, B 70+, C 55+, D 40+, F below):

- start at 100
- subtract `(1 - actionable_rate) × 50` when the rate is known
- subtract `short_lived_rate × 25`
- subtract 15 if the rule flapped
- add 10 if it caught any incident, capped at 100

The grade sits next to its confidence and the evidence behind it. A grade on low or unknown confidence rests on less evidence; read it that way.

## Detectors

| Detector | Trigger (defaults) | Proposed change |
| --- | --- | --- |
| Delivery failure | `alertmanager_notifications_failed_total` increased over the window | None: fix the integration. Reported at the top |

The failed receiver comes from the metric's `receiver_name` label, which Alertmanager adds only with `--enable-feature=receiver-name-in-metrics` (v0.28 or later). Without it, and with `sources.alertmanager` set, aqa reads the running config (`GET /api/v2/status`): if one receiver uses the failing integration it is named, if several do they are listed as `one of: a, b`, and the fix text asks for the feature flag.
| Never actioned | 10+ pages per 30 days and under 10% actioned; not `expected: rare_and_actioned` | Demote to `severity: ticket`. If the rule caught an incident, no demotion: tune it instead |
| Self-resolving | Over 50% of 5+ firings cleared within 5 minutes | The backtested setting (usually a longer `for`) |
| Flapping | 2+ bursts of 3+ cycles within an hour | The backtested setting, with `keep_firing_for` swept |
| Duplicate | Fires within 2 minutes of another rule more than 80% of the time (5+ firings) | An Alertmanager inhibition: the rule people act on more inhibits the other, `equal` on shared labels (`cluster`, `namespace`, `service`, `job`, `instance`, `pod`). None when the two rules share none of them: an inhibition without `equal` would mute the alert everywhere |
| Threshold inside normal range | The current threshold is inside median plus 3×MAD of the metric (found by the backtest) | The backtested setting |
| Fires during maintenance | 3+ firings and 20%+ of the rule's firings start inside an Alertmanager silence or a `maintenance` window from the evidence feed that matches the alert | None written. When two or more windows share a local start and end time, the finding includes a ready `time_intervals` entry to reference with `mute_time_intervals` |
| Silent rule | A rule in the rule files with no firings over a window of 90+ days | None, ever: the owner confirms it still works. A rule that never fires may be the one you need at 3am |
| Wrong severity | 5+ pages after hours, and 80%+ of them got no acknowledgement until after hours ended (or none at all). Needs a paging source | Demote to `severity: ticket`, or route with `active_time_intervals`. If the rule caught an incident, nothing is demoted |
| Cause-based paging | 5+ pages from a rule whose expression reads a cause metric (`detectors.cause_based.metric_patterns`: CPU, memory, load, disk, filesystem, inodes, swap) and which matched none of the window's incidents. Needs incident records | None written: page on a symptom or SLO burn-rate alert for the same services instead, and keep this rule as a ticket or dashboard signal |
| Authorless detection | An alert raised by a vendor's built-in detection with no rule behind it. Today: a Dynatrace problem that no settings object raised (Davis built-in detection) | None, ever: there is no rule to edit. Listed with firings, pages and actioned counts so a team can adopt it, tune it or turn it off. The owner is always empty: aqa does not guess one from the service or the entity |
| Missed incident | An incident no alert caught, or whose first alert came after `detected` | A drafted rule on the signal that led the incident (burn rate preferred) in `aqa-drafted-rules.yml`. See [missed-incidents.md](missed-incidents.md) |
