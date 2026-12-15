# aqa-lab

A small, noisy Prometheus and Alertmanager stack for aqa's live test (AQA-115). It replays the lab cases from `aqa demo` ([docs/demo.md](../docs/demo.md)) as live metrics, pages a PagerDuty service, and writes its own ground truth. It runs beside any other lab and shares nothing with it.

| Service | What it does | Port on the lab host |
| --- | --- | --- |
| `noisemaker` | Serves the metrics with chaos on a schedule seeded per UTC day; archives Alertmanager webhooks; writes `data/incidents.csv` and `data/evidence.jsonl` | none |
| `prometheus` | v3.5.0, evaluates `prometheus/rules/aqa-lab.yml` | 127.0.0.1:19190 |
| `alertmanager` | v0.28.1: archive, a chat webhook that always fails, PagerDuty | 127.0.0.1:19193 |

`ground-truth.yaml` says what aqa should find. The noise app uses only the Python standard library.

## Run it

1. In PagerDuty, create a service for the lab with an Events API v2 integration and an escalation policy that notifies nobody. Put its routing key on the lab host, typed or pasted by hand, never committed:

   ```
   mkdir -p secrets && chmod 700 secrets
   (umask 077; cat > secrets/pd-routing-key)   # paste the key, Enter, Ctrl-D
   ```

2. `make up`. It runs `make check` (promtool and amtool) first, and starts Alertmanager only once `secrets/pd-routing-key` exists.
3. Wait about 7 days.
4. On a workstation with aqa installed:

   ```
   AQA_LAB_PD_SERVICE=PXXXXXX lab/run-analysis.sh
   ```

   It copies `data/` from the lab host (`AQA_LAB_HOST`, default `mini`), forwards ports 19190 and 19193, runs `aqa ingest`, `report` and `propose` over the window since the lab started, and scores the report with `score.py` against `ground-truth.yaml`. Output goes to `lab/out/`. It exits 1 if any check fails.

## Notes

- Disk bad periods flap every minute by design, so PagerDuty gets many short incidents from `DiskLatencyHigh`. That noise is the point.
- The lab host's Podman VM is shared with other labs. Check its memory before `make up`.
