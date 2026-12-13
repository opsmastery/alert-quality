# Demo mode

`aqa demo --out aqa-demo` runs ingest, report and propose on synthetic data. Everything comes from fixed seeds, so the report is identical on every machine. It writes its inputs to `aqa-demo/inputs/` (rule file, Alertmanager webhook archive, incident CSV, evidence feed) and goes through the same ingest path as a real run. The firing history is produced by simulating the demo rules on the synthetic metrics, so each backtest's current setting matches the observed history exactly.

The window is November 2026 (30 days at a 1-minute step).

| Rule | Lab case | What aqa finds |
| --- | --- | --- |
| `HighErrorRate` | Good rule, fires in checkout incidents, rollbacks follow | Grade A |
| `CheckoutLatencyHigh` | Compound rule (`and on (service)` with request rate) | Grade A; misses one incident with no latency signal |
| `CPUHigh` | Cause-based, threshold inside the normal range | Never actioned, self-resolving, flapping, threshold in normal range, cause-based paging: demote and a backtested threshold |
| `DiskLatencyHigh` | Hovers around the threshold during bad periods | Flapping: `keep_firing_for` from the sweep; cause-based paging |
| `KubePodCrashLooping`, `KubePodRestartsHigh` | Two views of the same restarts | Duplicate: inhibit RestartsHigh while CrashLooping fires |
| `OrdersQueueBacklog` | Lag spikes that clear in minutes, one real incident, and a nightly reindex declared as a change window | Self-resolving; fires during maintenance, with a daily `time_intervals` entry; wrong severity at night; caught an incident, so tuned and not demoted |
| `BillingHeartbeatMissing` | `absent()`, rare and actioned | Protected by `expected: rare_and_actioned` |
| (Slack receiver) | 37 of 412 notifications failed | Delivery failure at the top of the report |
| (search service) | Incident with no alert at all; its error ratio climbs 6 minutes before | Missed incident for the search team, with a drafted `SearchErrorBudgetBurn` burn-rate rule |

Paging history and delivery failures are written straight into the demo store in place of PagerDuty and Prometheus. Nothing in the demo is real data.
