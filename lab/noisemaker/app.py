"""aqa-lab noisemaker: live metrics for the demo's lab cases, with chaos on a seeded schedule.

Standard library only. Serves:

- :8000/metrics   the lab's services (checkout, nodes, disk, pods, orders lag, search)
- :8000/webhook   Alertmanager webhook receiver; appends each payload to the archive
- :8001/metrics   the billing-cron heartbeat target (removed from service discovery during outages)

Every day (UTC) gets its own schedule from random.Random("aqa-lab:<date>"), so the same day always
has the same incidents and noise. As events finish, the app appends ground truth to /data:
incidents.csv (real incidents, including ones no rule covers) and evidence.jsonl (what responders did).
"""

from __future__ import annotations

import csv
import json
import math
import os
import random
import threading
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

UTC = timezone.utc  # datetime.UTC needs Python 3.11; tests run on 3.10

DATA = Path(os.environ.get("AQA_LAB_DATA", "/data"))
SD_FILE = DATA / "sd" / "billing.json"
ARCHIVE = DATA / "alertmanager-archive.jsonl"
INCIDENTS = DATA / "incidents.csv"
EVIDENCE = DATA / "evidence.jsonl"
LAB_START = DATA / "lab-start"
BILLING_TARGET = os.environ.get("AQA_LAB_BILLING_TARGET", "noisemaker:8001")

DAY = 86400
LATENCY_BUCKETS = [0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0]
NODES = ["node-a", "node-b"]
POD = {"namespace": "shop", "pod": "cart-7f9c4"}


@dataclass
class Event:
    id: str
    kind: str
    start: float
    end: float
    params: dict = field(default_factory=dict)

    def active(self, t: float) -> bool:
        return self.start <= t < self.end


def _iso(t: float) -> str:
    return datetime.fromtimestamp(t, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def day_schedule(d: date) -> list[Event]:
    """All events of one UTC day. Deterministic for a given date."""
    rng = random.Random(f"aqa-lab:{d.isoformat()}")
    t0 = datetime(d.year, d.month, d.day, tzinfo=UTC).timestamp()
    tag = d.strftime("%Y%m%d")
    events: list[Event] = []

    def window(min_minutes: int, max_minutes: int) -> tuple[float, float]:
        start = t0 + rng.randrange(0, DAY - 3600, 60)
        return start, start + 60 * rng.randint(min_minutes, max_minutes)

    # Checkout: a real incident on about half the days (rollback follows), and short error blips
    # that a `for: 5m` keeps quiet.
    if rng.random() < 0.5:
        s, e = window(20, 40)
        events.append(
            Event(f"LAB-{tag}-checkout", "checkout_incident", s, e, {"latency": rng.random() < 0.7})
        )
    for i in range(rng.randint(3, 6)):
        s, e = window(2, 4)
        events.append(Event(f"{tag}-checkout-blip-{i}", "checkout_blip", s, e))

    # Disk: bad periods where latency hovers around the 0.2 s threshold. One in four gets a ticket.
    for i in range(rng.randint(2, 3)):
        s, e = window(30, 60)
        events.append(Event(f"{tag}-disk-{i}", "disk_bad", s, e, {"ticket": rng.random() < 0.25}))

    # Platform: crash loops; both pod rules fire. One in three gets the restart-backoff runbook.
    if rng.random() < 0.6:
        s, e = window(20, 40)
        events.append(
            Event(f"{tag}-crashloop", "crashloop", s, e, {"runbook": rng.random() < 1 / 3})
        )

    # Orders: lag spikes that clear in minutes, and now and then a real backlog.
    for i in range(rng.randint(4, 8)):
        s, e = window(2, 4)
        events.append(
            Event(f"{tag}-orders-spike-{i}", "orders_spike", s, e, {"lag": rng.randint(6000, 9000)})
        )
    if rng.random() < 0.2:
        s, e = window(30, 50)
        events.append(Event(f"LAB-{tag}-orders", "orders_incident", s, e))

    # Billing: the heartbeat job disappears now and then. Rare, real, always acted on.
    if rng.random() < 0.15:
        s, e = window(20, 30)
        events.append(Event(f"LAB-{tag}-billing", "billing_outage", s, e))

    # Search: real incidents that no rule covers (missed incidents).
    if rng.random() < 0.25:
        s, e = window(20, 45)
        events.append(Event(f"LAB-{tag}-search", "search_incident", s, e))

    # Orders: a nightly reindex, a declared change window 09:00 to 09:40 UTC. It pushes the lag
    # past the threshold twice, so the orders rule fires inside maintenance every night.
    # Fixed times and no random draws, so adding it left the rest of the schedule unchanged.
    events.append(
        Event(f"{tag}-orders-reindex", "orders_reindex", t0 + 9 * 3600, t0 + 9 * 3600 + 2400)
    )
    for i, minute in enumerate((5, 20)):
        s = t0 + 9 * 3600 + minute * 60
        events.append(
            Event(f"{tag}-orders-reindex-lag-{i}", "orders_spike", s, s + 300, {"lag": 7000})
        )

    return sorted(events, key=lambda ev: (ev.start, ev.id))


class Schedule:
    def __init__(self) -> None:
        self._cache: dict[date, list[Event]] = {}

    def around(self, t: float) -> list[Event]:
        d = datetime.fromtimestamp(t, UTC).date()
        out: list[Event] = []
        for day in (d - timedelta(days=1), d):
            if day not in self._cache:
                self._cache = {k: v for k, v in self._cache.items() if k >= d - timedelta(days=2)}
                self._cache[day] = day_schedule(day)
            out.extend(self._cache[day])
        return out

    def active(self, t: float, kind: str) -> Event | None:
        for ev in self.around(t):
            if ev.kind == kind and ev.active(t):
                return ev
        return None


def _noise(*key: object) -> float:
    """Uniform [0, 1) from a key, stable across restarts."""
    return random.Random(":".join(str(k) for k in key)).random()


def _lognormal_cdf(x: float, median: float, sigma: float = 0.5) -> float:
    return 0.5 * (1 + math.erf(math.log(x / median) / (sigma * math.sqrt(2))))


class World:
    """Counters integrate over time; gauges are pure functions of time."""

    def __init__(self, schedule: Schedule) -> None:
        self.s = schedule
        self.lock = threading.Lock()
        self.last = time.time()
        self.requests = 0.0
        self.errors = 0.0
        self.buckets = [0.0] * len(LATENCY_BUCKETS)
        self.latency_sum = 0.0
        self.search_requests = 0.0
        self.search_errors = 0.0
        self.cpu = {(n, m): 0.0 for n in NODES for m in ("user", "idle")}
        self.restarts = 0
        self.counted_restarts: set[tuple[str, int]] = set()

    def checkout_state(self, t: float) -> tuple[float, float, float]:
        hour = (t % DAY) / 3600
        rps = 40 + 25 * math.sin(2 * math.pi * (hour - 9) / 24)
        err, median = 0.004, 0.06
        inc = self.s.active(t, "checkout_incident")
        if inc:
            err = 0.08 + 0.07 * _noise(inc.id, int(t // 60))
            if inc.params.get("latency"):
                median = 0.25
        elif self.s.active(t, "checkout_blip"):
            err = 0.08
        return rps, err, median

    def cpu_util(self, node: str, t: float) -> float:
        hour = (t % DAY) / 3600
        phase = 9 if node == "node-a" else 13
        minute = int(t // 60)
        return min(
            0.98,
            0.54
            + 0.12 * math.sin(2 * math.pi * (hour - phase) / 24)
            + 0.16 * (_noise(node, minute) - 0.5),
        )

    def advance(self, now: float) -> None:
        with self.lock:
            dt = max(0.0, min(now - self.last, 300.0))
            self.last = now
            if dt == 0:
                return
            rps, err, median = self.checkout_state(now)
            n = rps * dt
            self.requests += n
            self.errors += n * err
            for i, le in enumerate(LATENCY_BUCKETS):
                self.buckets[i] += n * _lognormal_cdf(le, median)
            self.latency_sum += n * median * 1.13
            srps = 15.0
            self.search_requests += srps * dt
            # Search errors start climbing 5 minutes before the incident: the leading signal.
            serr = 0.25 if self.s.active(now + 300, "search_incident") else 0.003
            self.search_errors += srps * dt * serr
            for node in NODES:
                u = self.cpu_util(node, now)
                self.cpu[(node, "user")] += u * dt
                self.cpu[(node, "idle")] += (1 - u) * dt
            for ev in self.s.around(now):
                if ev.kind != "crashloop" or now < ev.start:
                    continue
                k = 0
                while ev.start + k * 150 < min(now, ev.end):
                    key = (ev.id, k)
                    if key not in self.counted_restarts:
                        self.counted_restarts.add(key)
                        self.restarts += 1
                    k += 1

    def gauges(self, now: float) -> tuple[dict[str, float], float]:
        disk: dict[str, float] = {}
        for node in NODES:
            v = 0.04 + 0.02 * _noise("disk", node, int(now // 60))
            bad = self.s.active(now, "disk_bad")
            if bad and node == "node-a":
                v = 0.2 + (0.03 if _noise(bad.id, int(now // 60)) < 0.5 else -0.03)
            disk[node] = v
        lag = 300 + 1200 * _noise("lag", int(now // 60))
        spike = self.s.active(now, "orders_spike")
        if spike:
            lag = spike.params["lag"]
        if self.s.active(now, "orders_incident"):
            lag = 12000 + 3000 * _noise("lag-inc", int(now // 60))
        return disk, lag

    def exposition(self) -> str:
        now = time.time()
        self.advance(now)
        disk, lag = self.gauges(now)
        out: list[str] = []
        a = out.append
        with self.lock:
            a("# TYPE http_requests_total counter")
            a(f'http_requests_total{{service="checkout"}} {self.requests:.3f}')
            a(f'http_requests_total{{service="search"}} {self.search_requests:.3f}')
            a("# TYPE http_requests_errors_total counter")
            a(f'http_requests_errors_total{{service="checkout"}} {self.errors:.3f}')
            a(f'http_requests_errors_total{{service="search"}} {self.search_errors:.3f}')
            a("# TYPE http_request_duration_seconds histogram")
            for le, v in zip(LATENCY_BUCKETS, self.buckets, strict=True):
                a(f'http_request_duration_seconds_bucket{{service="checkout",le="{le}"}} {v:.3f}')
            a(
                f'http_request_duration_seconds_bucket{{service="checkout",le="+Inf"}} {self.requests:.3f}'
            )
            a(f'http_request_duration_seconds_sum{{service="checkout"}} {self.latency_sum:.3f}')
            a(f'http_request_duration_seconds_count{{service="checkout"}} {self.requests:.3f}')
            a("# TYPE node_cpu_seconds_total counter")
            for (node, mode), v in sorted(self.cpu.items()):
                a(f'node_cpu_seconds_total{{instance="{node}",cpu="0",mode="{mode}"}} {v:.3f}')
            a("# TYPE kube_pod_container_status_restarts_total counter")
            a(
                f'kube_pod_container_status_restarts_total{{namespace="{POD["namespace"]}",pod="{POD["pod"]}",'
                f'container="cart"}} {self.restarts}'
            )
        a("# TYPE node_disk_io_latency_seconds gauge")
        for node, v in sorted(disk.items()):
            a(f'node_disk_io_latency_seconds{{instance="{node}",device="nvme0n1"}} {v:.4f}')
        a("# TYPE kafka_consumergroup_lag gauge")
        a(f'kafka_consumergroup_lag{{service="orders",consumergroup="orders-writer"}} {lag:.0f}')
        return "\n".join(out) + "\n"


class GroundTruth:
    """Appends incidents and evidence once each event is over. Safe across restarts."""

    def __init__(self, schedule: Schedule, now: float | None = None) -> None:
        self.s = schedule
        self.done: set[str] = set()
        # Ground truth starts with the lab: events that began before the first start had no metrics.
        if not LAB_START.exists():
            LAB_START.write_text(f"{time.time() if now is None else now:.0f}\n")
        self.lab_start = float(LAB_START.read_text())
        if EVIDENCE.exists():
            for line in EVIDENCE.read_text().splitlines():
                if line.strip():
                    self.done.add(json.loads(line)["id"])
        if INCIDENTS.exists():
            with INCIDENTS.open() as f:
                self.done.update(row["id"] for row in csv.DictReader(f))

    def _incident(self, ev: Event, name: str, service: str, team: str) -> None:
        if ev.id in self.done:
            return
        new = not INCIDENTS.exists()
        with INCIDENTS.open("a", newline="") as f:
            w = csv.writer(f)
            if new:
                w.writerow(["id", "start", "end", "name", "service", "team"])
            w.writerow([ev.id, _iso(ev.start), _iso(ev.end), name, service, team])
        self.done.add(ev.id)

    def _evidence(self, eid: str, t: float, kind: str, **fields: str) -> None:
        if eid in self.done:
            return
        with EVIDENCE.open("a") as f:
            f.write(
                json.dumps(
                    {"id": eid, "time": _iso(t), "kind": kind, "source": "aqa-lab", **fields}
                )
                + "\n"
            )
        self.done.add(eid)

    def tick(self, now: float) -> None:
        for ev in self.s.around(now):
            if ev.end > now or ev.start < self.lab_start:
                continue
            if ev.kind == "checkout_incident":
                self._evidence(
                    f"{ev.id}-rollback",
                    ev.end - 180,
                    "change_on_service",
                    service="checkout",
                    ref=f"rollback {ev.id}",
                )
                self._incident(ev, "Checkout errors", "checkout", "checkout")
            elif ev.kind == "orders_incident":
                self._evidence(
                    f"{ev.id}-runbook",
                    ev.end - 300,
                    "runbook_executed",
                    service="orders",
                    ref="runbook/orders-consumer-scale",
                )
                self._incident(ev, "Orders backlog", "orders", "orders")
            elif ev.kind == "billing_outage":
                self._evidence(
                    f"{ev.id}-linked",
                    ev.start + 900,
                    "incident_linked",
                    rule="BillingHeartbeatMissing",
                    ref=ev.id,
                )
                self._incident(ev, "Billing cron down", "billing", "billing")
            elif ev.kind == "search_incident":
                self._incident(ev, "Search errors", "search", "search")
            elif ev.kind == "crashloop" and ev.params.get("runbook"):
                self._evidence(
                    f"{ev.id}-runbook",
                    ev.end - 120,
                    "runbook_executed",
                    rule="KubePodCrashLooping",
                    ref="runbook/restart-backoff",
                )
            elif ev.kind == "orders_reindex":
                self._evidence(
                    ev.id,
                    ev.start,
                    "maintenance",
                    service="orders",
                    ref="orders nightly reindex",
                    end=_iso(ev.end),
                )
            elif ev.kind == "disk_bad" and ev.params.get("ticket"):
                self._evidence(
                    f"{ev.id}-ticket",
                    ev.end,
                    "ticket_created",
                    rule="DiskLatencyHigh",
                    project="STOR",
                    ref=f"STOR-{ev.id}",
                )

    def billing_sd(self, now: float) -> None:
        targets = (
            []
            if self.s.active(now, "billing_outage")
            else [{"targets": [BILLING_TARGET], "labels": {}}]
        )
        body = json.dumps(targets)
        if SD_FILE.exists() and SD_FILE.read_text() == body:
            return
        tmp = SD_FILE.with_suffix(".tmp")
        tmp.write_text(body)
        tmp.replace(SD_FILE)


archive_lock = threading.Lock()


def make_handler(world: World | None):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            if self.path != "/metrics":
                self.send_error(404)
                return
            body = (
                world.exposition()
                if world
                else "# billing-cron heartbeat\nbilling_cron_heartbeat 1\n"
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:  # noqa: N802
            if world is None or self.path != "/webhook":
                self.send_error(404)
                return
            raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            payload = json.loads(raw)
            with archive_lock, ARCHIVE.open("a") as f:
                f.write(json.dumps(payload, sort_keys=True) + "\n")
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args) -> None:
            pass

    return Handler


def main() -> None:
    (DATA / "sd").mkdir(parents=True, exist_ok=True)
    schedule = Schedule()
    world = World(schedule)
    truth = GroundTruth(schedule)

    def loop() -> None:
        while True:
            now = time.time()
            world.advance(now)
            truth.billing_sd(now)
            truth.tick(now)
            time.sleep(10)

    threading.Thread(target=loop, daemon=True).start()
    threading.Thread(
        target=ThreadingHTTPServer(("", 8001), make_handler(None)).serve_forever, daemon=True
    ).start()
    ThreadingHTTPServer(("", 8000), make_handler(world)).serve_forever()


if __name__ == "__main__":
    main()
