# Report format (`aqa.report/v1`)

`aqa report` writes `report.json` (sorted keys, so two runs on the same data diff cleanly) and a self-contained `report.html`. The report carries no generation timestamp: the same window and inputs give the same bytes.

| Key | Contents |
| --- | --- |
| `schema`, `aqa_version` | `aqa.report/v1` and the tool version |
| `window` | `start`, `end` (RFC 3339 UTC) and `days` |
| `sources` | The sources ingested |
| `notes` | What wasn't measured and why (missing sources, unchecked delivery failures) |
| `summary` | Rules, firings, pages, actioned, noise ratio, after-hours pages, incidents, missed incidents, late detections, findings per detector |
| `delivery_failures` | Per integration and receiver, or `null` if not checked. `receiver` is empty or `one of: a, b` when Alertmanager didn't say which receiver failed (see [metrics.md](metrics.md)) |
| `teams` | Team roll-ups (see [metrics.md](metrics.md)) |
| `rules` | Per-rule metrics, `score`, `grade`, `confidence`, top evidence reasons, `rule_file`, `detection_class` (`authorless` or empty), `analysis` (`full` or `noise_only`), `definition` (as in `noise_only`, else `null`) |
| `noise_only` | Rules graded on firing history only: `rule`, `reason` (why there is no backtest and no proposal), `firings`, and `definition` (what was read from the vendor: `source`, `object_id`, `enabled`, `query`, `query_language`, `analyzer`, `threshold`, `condition`, sample counts, `owner`, `author`), or `null` when there is no definition to read |
| `authorless_detection` | Alerts no person wrote a rule for (see [metrics.md](metrics.md)): `rule`, `owner` (always `null`), `sources` (the vendor's categories), `entities`, `services`, `instances`, `firings`, `pages`, `actioned` and `actionable_rate` (`null` when nothing can judge them), `confidence`, `other_firings`. The counts are of the firings with no rule and no setting behind them. `other_firings` is how many more firings the same name has that do have one: `0` unless a name is shared |
| `findings` | `detector`, `rule`, `instances`, `summary`, `fix`, `confidence`, `evidence`, `change` (what `propose` writes, or `null`), `backtest` summary |
| `backtests` | Per rule: mode, step, queries, baseline, observed and simulated firings, current, recommended, reason and the full `grid` |
| `incidents` | Coverage per incident: first rule, first alert, detection delay, other rules, `alerts` (firings that matched), `detected`, `late` (first alert after `detected`), `missed` |
| `label_sample` | Pages to label for calibration |
| `calibration` | Agreement per team, disagreements and `suggestions` (policy edits with the labels each fixes and breaks), when `--labels` was given |
