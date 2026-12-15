# Defining "actioned"

Teams mean different things by "someone acted on this page", so the definition is a policy in `aqa.yaml`, not code. One evaluator reads the evidence, applies each team's policy, and reports a confidence with every grade.

## Evidence signals

| Condition | Where the evidence comes from | Default meaning |
| --- | --- | --- |
| `incident_linked` | evidence feed (`kind: incident_linked`) | Action |
| `change_on_service` | evidence feed: deploys, rollbacks, config or scaling changes | Action |
| `runbook_executed` | evidence feed: Rundeck, Ansible, PagerDuty automation | Action |
| `ticket_created` (`within`, `project`) | evidence feed | Action (deferred) |
| `note_contains: [words]` | PagerDuty notes, or `kind: note` events | Action, when a team opts in |
| `note_added` | any PagerDuty note | Weak action, off by default |
| `silenced` | Alertmanager silences, or `kind: silenced` events | Negative |
| `maintenance` | evidence feed: a planned change window (`time` to `end`) | Not a policy condition: read by the fires-during-maintenance detector |
| `resolved_before_ack` | paging tool | Negative |
| acknowledged only | paging tool | Not actioned |

Evidence counts when it falls in the team's window after the page starts (default 60 minutes; `ticket_created` can set its own `within`). An event matches a page by `fingerprint`, by label `matchers` (silences), by `rule` (and `service` when both have one), or by `service` alone.

If any action condition matches, the page is actioned. Otherwise a matching negative condition explains why it wasn't, and failing that the reason is "acknowledged only" or "no action evidence".

## Evidence feed format

One JSON object per line (or a CSV with the same columns):

```json
{"time": "2026-11-04T14:30:00Z", "kind": "change_on_service", "service": "checkout", "ref": "rollback v412", "source": "argo"}
{"time": "2026-11-04T14:28:00Z", "kind": "incident_linked", "rule": "HighErrorRate", "ref": "INC-101"}
{"time": "2026-11-05T09:00:00Z", "kind": "ticket_created", "service": "payments", "project": "PAY", "ref": "PAY-881"}
{"time": "2026-11-10T00:00:00Z", "end": "2026-11-12T00:00:00Z", "kind": "silenced", "matchers": {"alertname": "CPUHigh"}}
{"time": "2026-11-11T09:00:00Z", "end": "2026-11-11T09:40:00Z", "kind": "maintenance", "service": "orders", "ref": "orders nightly reindex"}
```

A matcher value is either a plain string (equal) or `{"op": "!=" | "=~" | "!~", "value": "..."}`, the same operators as an Alertmanager silence. Regexes are anchored, and a missing label matches as an empty string. Silences read from Alertmanager keep every matcher, so a silence covers exactly the alerts Alertmanager would mute. A regex Python can't compile matches nothing.

`time` and `kind` are required, plus at least one of `rule`, `service` or `fingerprint` (or `matchers`). Unknown kinds are an error.

## Teams and rules

```yaml
defaults:
  window: 60m
  actioned_if_any: [incident_linked, change_on_service, runbook_executed, {ticket_created: {within: 24h}}]
  not_actioned_if_any: [silenced, resolved_before_ack]

teams:
  database:
    window: 4h
    actioned_if_any:
      - note_contains: ["vacuum", "failover", "query killed"]
  payments:
    actioned_if_any:
      - ticket_created: { within: 2h, project: PAY }

rules:
  HeartbeatMissing:
    expected: rare_and_actioned    # never flagged as never-actioned, never demoted
```

A team is taken from the alert's `team` label (or the PagerDuty team). A team's conditions replace the default conditions with the same name and add the rest. In the example, `payments` keeps `incident_linked` and the others, but its `ticket_created` needs project `PAY` within 2 hours.

## Confidence

| Confidence | When |
| --- | --- |
| high | A paging source and an evidence feed with action events (incidents, changes, runbooks or tickets) are both connected |
| low | Only one of them |
| unknown | Neither: only firings. No actionable rate is computed and the never-actioned detector does not run |

aqa never proposes deleting a rule. On high confidence the never-actioned finding says deletion is an option for the team to take by hand; on low confidence it proposes a demotion and asks for labels.

## Calibration

The report lists a fixed sample of pages per team (the same sample for the same window). Label them in a CSV:

```csv
event_id,label
PD00012,noise
PD00031,useful
PD00044,ticket
```

`aqa report --labels labels.csv` reports agreement per team and lists every disagreement with the policy's reasons, so you can see which condition to change. Labels only inform edits to the policy file; nothing is trained.

### Suggested edits

The report also suggests policy edits where the labels and the policy disagree. Each one names the labelled pages it fixes and the agreeing labels it would change, and is only made when it fixes more than it changes:

| Disagreement | What aqa looks for | Suggestion |
| --- | --- | --- |
| Labelled useful, policy says not actioned | Evidence for an action condition that came after the window (up to `calibration.max_within`) | Extend that condition's `within` to cover it, rounded up (for example 24h to 48h) |
| Labelled useful, policy says not actioned | Evidence of a kind the team's policy doesn't use | Add the condition with a `within` that covers it |
| Labelled noise or ticket, policy says actioned | The only reason was a condition whose evidence came later than on every page labelled useful | Shorten that condition's `within` below the late evidence |
| Labelled noise or ticket, policy says actioned | The only reason was a condition no page labelled useful relied on | Remove it for that team |

Suggestions need `calibration.min_support` pages (default 2) and cover the timed conditions: `incident_linked`, `change_on_service`, `runbook_executed` and `ticket_created`. Each comes with the YAML to paste into the team's section, for example:

```yaml
teams:
  payments:
    actioned_if_any:
      - ticket_created: {within: 48h}
```

A team list adds to the default and replaces conditions of the same name, so it can't remove a default condition. For that case the suggestion says so, and you can set a very short `within` for the team instead.
