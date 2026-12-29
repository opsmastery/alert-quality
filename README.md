<p align="center"><img src="docs/brand/aqa-logo-dark.svg" alt="aqa" height="72"></p>

# Alert Quality Analyzer (aqa)

[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

aqa reads your alert and paging history, measures which alerts are worth waking someone for, and proposes fixes for the ones that aren't. Each fix is a rule change backed by a backtest, and it lands as a pull request a human reviews.

It judges and repairs alert *rules*. It doesn't group, route or silence alerts, and it never changes anything on its own.

- **Ingest** (read-only): the Alertmanager webhook archive or the Prometheus `ALERTS` series, PagerDuty incidents and log entries, Opsgenie alerts, Grafana OnCall alert groups, Alertmanager silences, incident.io incidents or an incident CSV, and an evidence feed (deploys, tickets, runbook runs). Dynatrace anomaly detectors and problems, analysed for noise only ([sources](docs/sources.md#dynatrace)).
- **Measure** every rule: pages, actionable rate, self-resolve rate, short-lived share, flap bursts, time to acknowledge, after-hours pages and incident coverage. Each rule gets a grade and a confidence.
- **Detect**: never actioned, self-resolving, flapping, duplicate, delivery failures and thresholds inside the metric's normal range. Findings are rolled up per rule, with the number of instances.
- **Backtest**: fetch each rule's history once, then simulate a grid of thresholds, `for` and `keep_firing_for` settings in memory. Compound rules (`and`, `or`, `unless`) are evaluated whole, with lead-time credit. A setting is only recommended if it still catches every incident the current one caught.
- **Propose**: write the changed rule files (comments and layout kept) and a PR description with the evidence. Optionally commit to a new branch and open a draft PR.

## Try it in one command

```bash
uv venv && source .venv/bin/activate && uv pip install -e .
aqa demo --out aqa-demo
open aqa-demo/report.html        # the report
cat aqa-demo/proposals/PR.md     # the pull request aqa would open
```

The demo runs the full pipeline on synthetic data built from the lab cases: a flapping disk alert, two crash-loop alerts that always co-fire, a CPU threshold inside its normal range, a queue alert that clears itself, a failing Slack receiver and a missed incident. No Prometheus needed. See [docs/demo.md](docs/demo.md).

## Use it on your own alerts

Install the release candidate from the files on its [release page](https://github.com/opsmastery/alert-quality/releases/tag/v0.1.0-rc.2) (Python 3.11 or later). Download the wheel and `checksums.txt`, check the wheel, then install it:

```bash
BASE=https://github.com/opsmastery/alert-quality/releases/download/v0.1.0-rc.2
curl -fsSLO "$BASE/alert_quality_analyzer-0.1.0rc2-py3-none-any.whl"
curl -fsSLO "$BASE/checksums.txt"
shasum -a 256 --ignore-missing -c checksums.txt    # on Linux: sha256sum --ignore-missing -c checksums.txt
uv tool install ./alert_quality_analyzer-0.1.0rc2-py3-none-any.whl    # or: pip install ./alert_quality_analyzer-0.1.0rc2-py3-none-any.whl
aqa version
aqa demo --out aqa-demo                                               # the full pipeline on synthetic data
```

The install fetches the wheel's two dependencies, `duckdb` and `ruamel.yaml`, from PyPI. For a machine with no network, fetch them first on a connected machine with the same OS and Python, then install from that folder:

```bash
pip download -d deps ./alert_quality_analyzer-0.1.0rc2-py3-none-any.whl
pip install --no-index --find-links deps ./alert_quality_analyzer-0.1.0rc2-py3-none-any.whl
```

`checksums.txt` is signed. [docs/releasing.md](docs/releasing.md) shows how to verify the signature with cosign.

Then:

```bash
aqa init                       # writes a commented aqa.yaml
$EDITOR aqa.yaml               # point it at Prometheus, PagerDuty, your rule files
aqa check                      # validates the config, the policy and the rule files
aqa ingest --days 30           # reads 30 days of history into aqa-out/aqa.duckdb
aqa report                     # aqa-out/report.html and report.json
aqa propose                    # aqa-out/proposals/: changed rules, PR.md, changes.json
aqa propose --apply --repo ../alert-rules --open-pr github   # a new branch and a draft PR
```

Credentials come from environment variables named in the config (`token_env`), never from files or flags. Every request carries `User-Agent: aqa/<version> (Source=aqa)` and `X-Source: aqa`. If any source fails, the run fails: aqa never fills gaps with partial or sample data.

## Commands

| Command | What it does |
| --- | --- |
| `aqa init` | Write a sample `aqa.yaml` |
| `aqa check` | Validate the config, the policy and the rule files; show how each rule will be backtested |
| `aqa ingest` | Read the history for a window into one DuckDB file |
| `aqa report` | Grade rules, run the detectors and backtests, write HTML and JSON |
| `aqa propose` | Write changed rule files and a PR description; `--apply` commits them on a new branch |
| `aqa demo` | Everything above, on synthetic lab data |
| `aqa version` | Print the version |

## Docs

- [Configuration](docs/configuration.md): every key in `aqa.yaml`
- [Defining "actioned"](docs/policy.md): the policy file, evidence signals and confidence
- [Metrics, detectors and grades](docs/metrics.md)
- [Backtest engine](docs/backtest.md)
- [Proposals and pull requests](docs/propose.md)
- [Report format](docs/report-format.md)
- [Known limits](docs/limits.md)
- ADRs: [0001 Python, DuckDB and a file-per-analysis store](docs/adr/0001-python-duckdb-store.md), [0002 Splitting PromQL instead of a Go parser helper](docs/adr/0002-promql-splitting.md)

## Requirements

Python 3.11 or later. Core dependencies: `duckdb` (MIT) and `ruamel.yaml` (MIT). `promtool` is used to check proposed rule files when it is on your PATH. `git` is needed by `aqa propose --apply`, and by the test suite.

## License

Apache-2.0. See [LICENSE](LICENSE).
