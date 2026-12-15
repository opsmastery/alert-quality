"""``aqa demo``: the full pipeline on synthetic data built from the lab cases. No Prometheus needed.

Every number is generated from a fixed seed, so the demo report is the same on every machine.
The firing history is produced by simulating the demo rules on the synthetic metrics, so the
backtest's "current setting" matches the observed history exactly.
"""

from __future__ import annotations

import csv
import json
import math
import random
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from .backtest import Backtester, _eval, _to_grid, simulate_alerts
from .config import DEFAULTS, Config, _merge
from .ingest import run_ingest
from .ingest.prometheus import Series
from .models import DeliveryFailure, Page, label_fingerprint
from .promql import leaves, parse
from .rules import load_rules
from .store import Store
from .timeutil import UTC, iso

WINDOW_START = datetime(2026, 11, 1, tzinfo=UTC)
WINDOW_END = datetime(2026, 12, 1, tzinfo=UTC)
STEP = 60.0
N = int((WINDOW_END - WINDOW_START).total_seconds() // STEP) + 1

RULES_YAML = """\
# Demo rules for aqa. Each one is a lab case: see docs/demo.md.
groups:
  - name: checkout
    rules:
      # Good rule: fires during real incidents and people act on it.
      - alert: HighErrorRate
        expr: sum by (service) (rate(http_requests_errors_total{service="checkout"}[5m])) / sum by (service) (rate(http_requests_total{service="checkout"}[5m])) > 0.05
        for: 5m
        labels:
          severity: page
          team: checkout
        annotations:
          summary: Checkout error ratio above 5%
      # Compound rule: latency only matters when there is traffic.
      - alert: CheckoutLatencyHigh
        expr: |
          histogram_quantile(0.99, sum by (le, service) (rate(http_request_duration_seconds_bucket{service="checkout"}[5m]))) > 0.5
          and on (service)
          sum by (service) (rate(http_requests_total{service="checkout"}[5m])) > 10
        for: 5m
        labels:
          severity: page
          team: checkout
  - name: infra
    rules:
      # Cause-based and its threshold sits inside the normal range: pages all the time.
      - alert: CPUHigh
        expr: avg by (instance) (rate(node_cpu_seconds_total{mode!="idle"}[5m])) > 0.7
        for: 1m
        labels:
          severity: page
          team: infra
      # Flapping: the value hovers around the threshold during bad periods.
      - alert: DiskLatencyHigh
        expr: node_disk_io_latency_seconds{device="nvme0n1"} > 0.2
        labels:
          severity: page
          team: storage
  - name: platform
    rules:
      # These two always fire together.
      - alert: KubePodCrashLooping
        expr: max by (namespace, pod) (rate(kube_pod_container_status_restarts_total[10m]) * 600) > 1
        for: 2m
        labels:
          severity: page
          team: platform
      - alert: KubePodRestartsHigh
        expr: max by (namespace, pod) (increase(kube_pod_container_status_restarts_total[15m])) > 2
        labels:
          severity: page
          team: platform
  - name: orders
    rules:
      # Self-resolving: short lag spikes clear on their own within minutes.
      - alert: OrdersQueueBacklog
        expr: sum by (service) (kafka_consumergroup_lag{service="orders"}) > 5000
        for: 1m
        labels:
          severity: page
          team: orders
      # Rare and important: never recommend removing it.
      - alert: BillingHeartbeatMissing
        expr: absent(up{job="billing-cron"})
        for: 10m
        labels:
          severity: page
          team: billing
"""


@dataclass
class DemoIncident:
    id: str
    name: str
    start: datetime
    minutes: int
    service: str
    team: str


INCIDENTS = [
    DemoIncident(
        "INC-101",
        "Checkout errors after deploy",
        datetime(2026, 11, 4, 14, 20, tzinfo=UTC),
        45,
        "checkout",
        "checkout",
    ),
    DemoIncident(
        "INC-102",
        "Payment provider timeouts",
        datetime(2026, 11, 9, 2, 10, tzinfo=UTC),
        35,
        "checkout",
        "checkout",
    ),
    DemoIncident(
        "INC-103",
        "Orders consumer stuck",
        datetime(2026, 11, 13, 9, 0, tzinfo=UTC),
        50,
        "orders",
        "orders",
    ),
    DemoIncident(
        "INC-104",
        "Checkout DB failover",
        datetime(2026, 11, 17, 16, 5, tzinfo=UTC),
        30,
        "checkout",
        "checkout",
    ),
    DemoIncident(
        "INC-105",
        "Search results empty",
        datetime(2026, 11, 21, 11, 30, tzinfo=UTC),
        40,
        "search",
        "search",
    ),
    DemoIncident(
        "INC-106",
        "Billing cron not running",
        datetime(2026, 11, 24, 3, 0, tzinfo=UTC),
        60,
        "billing-cron",
        "billing",
    ),
    DemoIncident(
        "INC-107",
        "Checkout cache stampede",
        datetime(2026, 11, 27, 19, 40, tzinfo=UTC),
        40,
        "checkout",
        "checkout",
    ),
]


def _idx(ts: datetime) -> int:
    return int((ts - WINDOW_START).total_seconds() // STEP)


def _incident_mask(service: str) -> list[bool]:
    mask = [False] * N
    for inc in INCIDENTS:
        if inc.service == service:
            a = _idx(inc.start)
            for i in range(a, min(N, a + inc.minutes)):
                mask[i] = True
    return mask


def _series(labels: dict[str, str], values: list[float | None]) -> Series:
    t0 = WINDOW_START.timestamp()
    return Series(labels, [(t0 + i * STEP, v) for i, v in enumerate(values) if v is not None])


def build_metrics() -> dict[str, list[Series]]:
    """Synthetic series for every query the demo rules make, keyed by the exact query text."""
    rng = random.Random(20261201)
    tree = {r: parse(e) for r, e in _rule_exprs().items()}
    q = {r: [lf.query() for lf in leaves(t)] for r, t in tree.items()}
    out: dict[str, list[Series]] = {}

    # Checkout error ratio: low, with incident spikes and a few short blips.
    inc = _incident_mask("checkout")
    err = []
    for i in range(N):
        base = 0.004 + rng.random() * 0.004
        err.append(0.18 + rng.random() * 0.05 if inc[i] else base)
    for _ in range(25):  # blips under 5 minutes: the `for: 5m` keeps them quiet
        a = rng.randrange(N - 5)
        for i in range(a, a + rng.randint(1, 3)):
            err[i] = 0.07
    out[q["HighErrorRate"][0]] = [_series({"service": "checkout"}, err)]

    # Checkout latency p99 and request rate (compound rule).
    lat, rps = [], []
    for i in range(N):
        hour = ((i * STEP) / 3600) % 24
        traffic = 40 + 30 * math.sin((hour - 9) / 24 * 2 * math.pi)
        night = hour < 6
        rps.append(max(2.0, (6 if night else traffic) + rng.gauss(0, 2)))
        value = 0.18 + rng.random() * 0.06
        if inc[i]:
            value = 0.9 + rng.random() * 0.3
        elif night and rng.random() < 0.05:
            value = 0.7  # noisy p99 on almost no traffic
        lat.append(value)
    # One incident without a latency signal: the error rule catches it, this one does not.
    a = _idx(INCIDENTS[1].start)
    for i in range(a, a + INCIDENTS[1].minutes):
        lat[i] = 0.25
    out[q["CheckoutLatencyHigh"][0]] = [_series({"service": "checkout"}, lat)]
    out[q["CheckoutLatencyHigh"][1]] = [_series({"service": "checkout"}, rps)]

    # CPU: an AR(1) process whose normal range straddles the 0.7 threshold.
    cpu = []
    for n, inst in enumerate(("node-a:9100", "node-b:9100", "node-c:9100")):
        x = 0.62
        vals = []
        for i in range(N):
            hour = ((i * STEP) / 3600) % 24
            mean = 0.60 + 0.04 * math.sin((hour - 14) / 24 * 2 * math.pi) + 0.01 * n
            x = mean + 0.97 * (x - mean) + rng.gauss(0, 0.009)
            vals.append(round(x, 4))
        cpu.append(_series({"instance": inst}, vals))
    out[q["CPUHigh"][0]] = cpu

    # Disk latency: calm, except bad periods where it hovers around 0.2 and flaps.
    disk = [0.04 + rng.random() * 0.02 for _ in range(N)]
    for _ in range(9):
        a = rng.randrange(N - 120)
        for k, i in enumerate(range(a, a + 75)):
            disk[i] = 0.2 + 0.025 * math.sin(k / 2.2) + rng.gauss(0, 0.004)
    out[q["DiskLatencyHigh"][0]] = [_series({"instance": "db-1:9100", "device": "nvme0n1"}, disk)]

    # Crash loops: two views of the same restarts, so the two rules co-fire.
    crash = [0.0] * N
    restarts = [0.0] * N
    pods = [("shop", "cart-7d9f"), ("shop", "worker-55c1")]
    crash_series, restart_series = [], []
    for ns, pod in pods:
        c = [0.0] * N
        r = [0.0] * N
        for _ in range(7):
            a = rng.randrange(N - 60)
            length = rng.randint(12, 30)
            for i in range(a, a + length):
                c[i] = 2.5
                r[i] = 4.0
            for i in range(a + length, min(N, a + length + 3)):
                r[i] = 3.0  # the increase() window trails a little
        crash_series.append(_series({"namespace": ns, "pod": pod}, c))
        restart_series.append(_series({"namespace": ns, "pod": pod}, r))
    del crash, restarts
    out[q["KubePodCrashLooping"][0]] = crash_series
    out[q["KubePodRestartsHigh"][0]] = restart_series

    # Orders lag: short spikes that clear in 2 to 4 minutes, and one real incident.
    lag = [800 + rng.random() * 600 for _ in range(N)]
    for _ in range(45):
        a = rng.randrange(N - 10)
        for i in range(a, a + rng.randint(3, 5)):
            lag[i] = 7000 + rng.random() * 2000
    # Nightly reindex, a declared change window 09:00 to 09:40 UTC: one 5-minute lag burst.
    for day in range(N // 1440):
        start = day * 1440 + 9 * 60 + 10
        for i in range(start, start + 5):
            lag[i] = 7000.0
    inc_orders = _incident_mask("orders")
    for i in range(N):
        if inc_orders[i]:
            lag[i] = 25000
    out[q["OrdersQueueBacklog"][0]] = [_series({"service": "orders"}, lag)]

    # Heartbeat: absent() returns a sample only while the cron is down.
    hb: list[float | None] = [None] * N
    a = _idx(INCIDENTS[5].start)
    for i in range(a, a + INCIDENTS[5].minutes):
        hb[i] = 1.0
    out[q["BillingHeartbeatMissing"][0]] = [_series({"job": "billing-cron"}, hb)]

    # Search error ratio: no rule reads it, so INC-105 is a missed incident. The ratio starts
    # climbing 6 minutes before the incident: the leading signal aqa drafts a rule from.
    # Its own seed, so adding it left every other series unchanged.
    srng = random.Random(20261121)
    ratio = [0.0004 + srng.random() * 0.0004 for _ in range(N)]
    s_inc = INCIDENTS[4]
    a = _idx(s_inc.start) - 6
    for i in range(a, _idx(s_inc.start) + s_inc.minutes):
        ratio[i] = 0.06 + srng.random() * 0.02
    search = DEFAULTS["missed_incident"]["signals"][0]["expr"].replace("$service", "search")
    out[search] = [_series({"service": "search"}, ratio)]
    return out


def _template_queries() -> set[str]:
    """Missed-incident signal templates: a real Prometheus answers these with no data."""
    services = {i.service for i in INCIDENTS}
    return {
        s["expr"].replace("$service", svc)
        for s in DEFAULTS["missed_incident"]["signals"]
        for svc in services
    }


def _rule_exprs() -> dict[str, str]:
    from ruamel.yaml import YAML

    doc = YAML(typ="safe").load(RULES_YAML)
    return {r["alert"]: r["expr"] for g in doc["groups"] for r in g["rules"]}


class SyntheticSource:
    def __init__(self, metrics: dict[str, list[Series]]):
        self.metrics = metrics
        self.queries: list[str] = []

    def query_range(self, expr, start, end, step):
        self.queries.append(expr)
        if expr not in self.metrics:
            if expr in _template_queries():
                return []
            raise KeyError(f"demo has no synthetic data for {expr!r}")
        lo, hi = start.timestamp(), end.timestamp()
        return [
            Series(s.labels, [(t, v) for t, v in s.samples if lo <= t <= hi])
            for s in self.metrics[expr]
        ]


def _simulate_firings(rules_path: Path, metrics: dict[str, list[Series]]):
    """Fire the demo rules on the synthetic metrics, exactly as the backtest would."""
    rules = load_rules([rules_path])
    out = []
    for rule in sorted(rules.by_name.values(), key=lambda r: r.alert):
        tree = parse(rule.expr)
        data = {id(lf): _to_grid(metrics[lf.query()], WINDOW_START, STEP, N) for lf in leaves(tree)}
        vector = _eval(tree, data, {id(lf): lf.threshold for lf in leaves(tree)})
        for_steps = math.ceil(rule.for_s / STEP)
        kff = math.ceil(rule.keep_firing_for_s / STEP)
        for _, (labels, runs) in sorted(vector.items()):
            full = {"alertname": rule.alert, **rule.labels, **labels}
            for a, b in simulate_alerts(runs, for_steps, kff):
                out.append(
                    (
                        rule,
                        full,
                        WINDOW_START + timedelta(seconds=a * STEP),
                        WINDOW_START + timedelta(seconds=min(b, N) * STEP),
                    )
                )
    out.sort(key=lambda x: (x[2], x[1]["alertname"]))
    return rules, out


def run_demo(out_dir: Path) -> dict:
    """Write synthetic inputs, ingest them, and produce the report and proposal."""
    from . import pipeline
    from .propose import build_proposal, write_proposal
    from .report import write_html, write_json

    out_dir.mkdir(parents=True, exist_ok=True)
    inputs = out_dir / "inputs"
    inputs.mkdir(exist_ok=True)
    rules_path = inputs / "rules" / "demo-rules.yaml"
    rules_path.parent.mkdir(exist_ok=True)
    rules_path.write_text(RULES_YAML)

    metrics = build_metrics()
    _, firings = _simulate_firings(rules_path, metrics)
    rng = random.Random(7)

    # Alertmanager webhook archive: a firing and a resolved notification per alert.
    with (inputs / "alertmanager-archive.jsonl").open("w") as fh:
        for _rule, labels, start, end in firings:
            alert = {
                "labels": labels,
                "annotations": {},
                "startsAt": iso(start),
                "fingerprint": label_fingerprint(labels),
            }
            receiver = f"{labels.get('team', 'default')}-pager"
            fh.write(
                json.dumps(
                    {
                        "receiver": receiver,
                        "status": "firing",
                        "alerts": [{**alert, "status": "firing", "endsAt": "0001-01-01T00:00:00Z"}],
                    }
                )
                + "\n"
            )
            fh.write(
                json.dumps(
                    {
                        "receiver": receiver,
                        "status": "resolved",
                        "alerts": [{**alert, "status": "resolved", "endsAt": iso(end)}],
                    }
                )
                + "\n"
            )

    with (inputs / "incidents.csv").open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["id", "start", "end", "name", "service", "team"])
        for inc in INCIDENTS:
            w.writerow(
                [
                    inc.id,
                    iso(inc.start),
                    iso(inc.start + timedelta(minutes=inc.minutes)),
                    inc.name,
                    inc.service,
                    inc.team,
                ]
            )

    # Pages (as PagerDuty would record them) and action evidence.
    pages = []
    evidence = []
    for n, (rule, labels, start, end) in enumerate(firings):
        ack_after = timedelta(minutes=rng.randint(2, 18))
        acked = start + ack_after if start + ack_after < end else None
        notes = []
        page_id = f"PD{n:05d}"
        during = next(
            (
                i
                for i in INCIDENTS
                if i.service == labels.get("service", labels.get("job"))
                and i.start - timedelta(minutes=15)
                <= start
                <= i.start + timedelta(minutes=i.minutes)
            ),
            None,
        )
        if during is not None:
            acked = acked or start + timedelta(minutes=3)
            evidence.append(
                {
                    "time": iso(start + timedelta(minutes=8)),
                    "kind": "incident_linked",
                    "rule": rule.alert,
                    "ref": during.id,
                    "source": "demo-incidents",
                }
            )
            if rule.alert == "HighErrorRate":
                evidence.append(
                    {
                        "time": iso(start + timedelta(minutes=20)),
                        "kind": "change_on_service",
                        "service": "checkout",
                        "ref": "rollback checkout@v412",
                        "source": "demo-cd",
                    }
                )
        if rule.alert == "KubePodCrashLooping" and n % 2 == 0:
            evidence.append(
                {
                    "time": iso(start + timedelta(minutes=6)),
                    "kind": "runbook_executed",
                    "rule": rule.alert,
                    "ref": "runbook/restart-backoff",
                    "source": "demo-rundeck",
                }
            )
        if rule.alert == "DiskLatencyHigh" and acked:
            notes.append("known noisy disk, ignoring")
        pages.append(
            Page(
                page_id=page_id,
                rule=rule.alert,
                title=f"[FIRING:1] {rule.alert}",
                service=labels.get("service", ""),
                team=labels.get("team", ""),
                created=start,
                acknowledged=acked,
                resolved=end,
                urgency="high",
                notes=notes,
                source="pagerduty",
            )
        )
    # The infra team silenced one CPU instance for two days.
    evidence.append(
        {
            "time": "2026-11-10T00:00:00Z",
            "end": "2026-11-12T00:00:00Z",
            "kind": "silenced",
            "rule": "CPUHigh",
            "matchers": {"alertname": "CPUHigh", "instance": "node-c:9100"},
            "ref": "silence-42",
            "source": "demo-alertmanager",
        }
    )
    # The orders team declares its nightly reindex as a change window.
    for day in range(N // 1440):
        start = WINDOW_START + timedelta(days=day, hours=9)
        evidence.append(
            {
                "time": iso(start),
                "end": iso(start + timedelta(minutes=40)),
                "kind": "maintenance",
                "service": "orders",
                "ref": f"orders-reindex-{day + 1:02d}",
                "source": "demo-change-calendar",
            }
        )
    evidence.sort(key=lambda e: (e["time"], e["kind"], e["ref"]))
    with (inputs / "evidence.jsonl").open("w") as fh:
        for e in evidence:
            fh.write(json.dumps(e, sort_keys=True) + "\n")

    cfg = Config(
        _merge(
            DEFAULTS,
            {
                "sources": {
                    "alertmanager_archive": "inputs/alertmanager-archive.jsonl",
                    "incidents_csv": "inputs/incidents.csv",
                    "evidence": "inputs/evidence.jsonl",
                },
                "rule_files": ["inputs/rules/*.yaml"],
                "rules": {"BillingHeartbeatMissing": {"expected": "rare_and_actioned"}},
                "backtest": {"rules": "all"},
            },
        ),
        base_dir=out_dir,
    )
    db = out_dir / "aqa-demo.duckdb"
    with Store(db) as store:  # run_ingest clears any earlier demo run first
        run_ingest(cfg, store, WINDOW_START, WINDOW_END)
        # Paging history and delivery failures stand in for PagerDuty and Prometheus here.
        store.add_pages(pages)
        store.set_delivery_failures(
            [
                DeliveryFailure(
                    integration="slack", receiver="storage-slack", failed=37.0, total=412.0
                )
            ]
        )
        store.set_meta("sources", store.get_meta("sources") + ["pagerduty", "prometheus_delivery"])
        ds = store.load()

    rules = load_rules(cfg.rule_files())
    source = SyntheticSource(metrics)
    report = pipeline.run(ds, cfg, rules=rules, source=source, step_s=STEP)
    report["notes"].insert(
        0, "Demo mode: synthetic data from the aqa lab cases. Nothing here is real."
    )
    write_json(report, out_dir / "report.json")
    write_html(report, out_dir / "report.html")
    proposal = build_proposal(report, rules, cfg)
    write_proposal(proposal, out_dir / "proposals", cfg.rule_files())
    return report


__all__ = ["Backtester", "SyntheticSource", "build_metrics", "run_demo"]
