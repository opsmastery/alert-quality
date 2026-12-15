"""The aqa-lab noisemaker: a deterministic schedule and ground truth that aqa can read."""

from __future__ import annotations

import csv
import importlib.util
import json
import math
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from aqa.timeutil import UTC

APP = Path(__file__).resolve().parents[1] / "lab" / "noisemaker" / "app.py"


@pytest.fixture()
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("AQA_LAB_DATA", str(tmp_path))
    spec = importlib.util.spec_from_file_location("aqa_lab_noisemaker", APP)
    module = importlib.util.module_from_spec(spec)
    sys.modules["aqa_lab_noisemaker"] = module
    spec.loader.exec_module(module)
    (tmp_path / "sd").mkdir()
    yield module
    sys.modules.pop("aqa_lab_noisemaker", None)


def _ts(s: str) -> float:
    return datetime.fromisoformat(s).replace(tzinfo=UTC).timestamp()


def test_schedule_is_deterministic_and_inside_the_day(app):
    d = date(2026, 12, 14)
    first, second = app.day_schedule(d), app.day_schedule(d)
    assert [(e.id, e.start, e.end, e.params) for e in first] == [
        (e.id, e.start, e.end, e.params) for e in second
    ]
    t0 = _ts("2026-12-14T00:00:00")
    assert all(t0 <= e.start < e.end <= t0 + app.DAY for e in first)
    assert app.day_schedule(date(2026, 12, 15)) != first


def test_a_week_has_every_lab_case(app):
    kinds = {e.kind for i in range(7) for e in app.day_schedule(date(2026, 12, 14 + i))}
    assert {"checkout_incident", "checkout_blip", "disk_bad", "crashloop", "orders_spike"} <= kinds


def test_exposition_has_every_series_the_rules_read(app):
    world = app.World(app.Schedule())
    text = world.exposition()
    for name in [
        "http_requests_total",
        "http_requests_errors_total",
        "http_request_duration_seconds_bucket",
        "node_cpu_seconds_total",
        "node_disk_io_latency_seconds",
        "kube_pod_container_status_restarts_total",
        "kafka_consumergroup_lag",
    ]:
        assert f"\n{name}{{" in "\n" + text, name
    rules = (APP.parents[1] / "prometheus" / "rules" / "aqa-lab.yml").read_text()
    for metric in [
        "http_requests_errors_total",
        "node_disk_io_latency_seconds",
        "kafka_consumergroup_lag",
    ]:
        assert metric in rules


def test_checkout_incident_raises_errors_and_latency(app):
    s = app.Schedule()
    world = app.World(s)
    inc = next(
        e
        for i in range(30)
        for e in app.day_schedule(date(2026, 12, 1 + i))
        if e.kind == "checkout_incident" and e.params["latency"]
    )
    _, err, median = world.checkout_state(inc.start + 60)
    assert err > 0.05 and median > 0.2
    assert median * math.exp(2.326 * 0.5) > 0.5  # p99 of the lognormal, above the rule's 0.5 s


def test_ground_truth_is_written_once_and_survives_a_restart(app, tmp_path):
    days = (date(2026, 12, 1) + timedelta(days=i) for i in range(30))
    d = next(d for d in days if any(e.kind == "checkout_incident" for e in app.day_schedule(d)))
    end_of_next_day = datetime(d.year, d.month, d.day, tzinfo=UTC).timestamp() + 2 * app.DAY - 1
    truth = app.GroundTruth(app.Schedule(), now=end_of_next_day - 3 * app.DAY)
    truth.tick(end_of_next_day)
    truth.tick(end_of_next_day)
    app.GroundTruth(app.Schedule()).tick(end_of_next_day)

    rows = list(csv.DictReader((tmp_path / "incidents.csv").open()))
    ids = [r["id"] for r in rows]
    assert len(ids) == len(set(ids)) and any(i.endswith("-checkout") for i in ids)
    assert set(rows[0]) == {"id", "start", "end", "name", "service", "team"}

    events = [json.loads(line) for line in (tmp_path / "evidence.jsonl").read_text().splitlines()]
    assert len({e["id"] for e in events}) == len(events)
    assert all({"time", "kind"} <= set(e) and ({"rule", "service"} & set(e)) for e in events)


def test_billing_target_disappears_during_an_outage(app, tmp_path):
    days = (date(2026, 11, 1) + timedelta(days=i) for i in range(90))
    outage = next(e for d in days for e in app.day_schedule(d) if e.kind == "billing_outage")
    truth = app.GroundTruth(app.Schedule())
    truth.billing_sd(outage.start + 60)
    assert json.loads((tmp_path / "sd" / "billing.json").read_text()) == []
    truth.billing_sd(outage.end + 60)
    assert json.loads((tmp_path / "sd" / "billing.json").read_text())[0]["targets"] == [
        app.BILLING_TARGET
    ]


def test_events_before_the_lab_started_are_not_ground_truth(app, tmp_path):
    days = (date(2026, 12, 1) + timedelta(days=i) for i in range(30))
    d = next(d for d in days if any(e.kind == "checkout_incident" for e in app.day_schedule(d)))
    midnight_after = datetime(d.year, d.month, d.day, tzinfo=UTC).timestamp() + app.DAY
    truth = app.GroundTruth(app.Schedule(), now=midnight_after)
    truth.tick(midnight_after + 60)
    assert not (tmp_path / "incidents.csv").exists()
    assert not (tmp_path / "evidence.jsonl").exists()
    assert (tmp_path / "lab-start").read_text().strip() == f"{midnight_after:.0f}"


def test_nightly_reindex_is_a_maintenance_window_with_lag_inside(app, tmp_path):
    d = date(2026, 12, 14)
    events = app.day_schedule(d)
    window = next(e for e in events if e.kind == "orders_reindex")
    spikes = [e for e in events if e.id.startswith(f"{d:%Y%m%d}-orders-reindex-lag")]
    assert len(spikes) == 2 and all(window.start <= s.start and s.end <= window.end for s in spikes)
    truth = app.GroundTruth(app.Schedule(), now=window.start - 60)
    truth.tick(window.end + 60)
    rows = [json.loads(x) for x in (tmp_path / "evidence.jsonl").read_text().splitlines()]
    (m,) = [r for r in rows if r["kind"] == "maintenance"]
    assert m["service"] == "orders" and m["end"] == app._iso(window.end)
