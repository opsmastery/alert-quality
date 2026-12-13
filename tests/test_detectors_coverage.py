"""Detectors added after v0.1.0: fires during maintenance (AQA-204) and silent rules (AQA-204)."""

from datetime import timedelta

from conftest import T0, at, make_config

from aqa.analyze import analyze
from aqa.detectors import run_detectors
from aqa.models import Evidence, Firing
from aqa.pipeline import run
from aqa.rules import load_rules
from aqa.store import Dataset

RULES = """\
groups:
  - name: g
    rules:
      - alert: Busy
        expr: up == 0
        labels: {severity: page}
      - alert: Quiet
        expr: absent(up{job="backup"})
        labels: {severity: page}
"""


def firing(rule, start, end, **labels):
    labels = {"alertname": rule, "team": "db", "service": "pg", **labels}
    fp = "|".join(f"{k}={v}" for k, v in sorted(labels.items()))
    return Firing(rule, fp, labels, start, end, "alertmanager")


def weekly_window(week: int, service: str = "pg") -> Evidence:
    # Tuesdays 02:00 to 04:00 UTC (T0 is Sunday 2026-11-01).
    start = T0 + timedelta(days=2 + 7 * week, hours=2)
    return Evidence(
        start, "maintenance", service=service, end=start + timedelta(hours=2), ref=f"CHG-{week}"
    )


def _maintenance_dataset(windows):
    firings = [
        firing("VacuumSlow", T0 + timedelta(days=2 + 7 * w, hours=2, minutes=30), None)
        for w in range(4)
    ]
    firings += [
        firing("VacuumSlow", at(60 * 24 * 5 + 10 * i), at(60 * 24 * 5 + 10 * i + 5))
        for i in range(2)
    ]
    return Dataset(
        T0, T0 + timedelta(days=30), ["alertmanager_archive", "evidence"], firings, evidence=windows
    )


def test_firings_inside_recurring_change_windows_suggest_a_time_interval():
    ds = _maintenance_dataset([weekly_window(w) for w in range(4)])
    cfg = make_config({"timezone": "UTC"})
    (f,) = [
        x for x in run_detectors(analyze(ds, cfg), cfg) if x.detector == "fires_during_maintenance"
    ]
    assert f.rule == "VacuumSlow" and f.change is None
    assert f.evidence["firings_inside"] == 4 and f.evidence["firings"] == 6
    assert f.evidence["by_kind"] == {"maintenance": 4}
    assert f.evidence["time_interval"] == {
        "weekdays": ["tuesday"],
        "times": [{"start_time": "02:00", "end_time": "04:00"}],
        "location": "UTC",
    }
    assert "mute_time_intervals" in f.fix


def test_silences_count_and_unrelated_windows_do_not():
    silences = [
        Evidence(
            T0 + timedelta(days=2 + 7 * w, hours=2),
            "silenced",
            matchers={"alertname": "VacuumSlow"},
            end=T0 + timedelta(days=2 + 7 * w, hours=3),
            ref=f"s{w}",
        )
        for w in range(3)
    ]
    cfg = make_config()
    ds = _maintenance_dataset(silences)
    (f,) = [
        x for x in run_detectors(analyze(ds, cfg), cfg) if x.detector == "fires_during_maintenance"
    ]
    assert f.evidence["by_kind"] == {"silenced": 3}

    other = _maintenance_dataset([weekly_window(w, service="api") for w in range(4)])
    assert not [
        x
        for x in run_detectors(analyze(other, cfg), cfg)
        if x.detector == "fires_during_maintenance"
    ]


def test_maintenance_detector_needs_enough_firings_inside():
    cfg = make_config({"detectors": {"maintenance": {"min_firings": 5}}})
    ds = _maintenance_dataset([weekly_window(w) for w in range(4)])
    assert not [
        x for x in run_detectors(analyze(ds, cfg), cfg) if x.detector == "fires_during_maintenance"
    ]


def test_silent_rules_need_a_long_window_and_are_never_removed(tmp_path):
    (tmp_path / "rules.yml").write_text(RULES)
    rules = load_rules([tmp_path / "rules.yml"])
    firings = [firing("Busy", at(10), at(20))]
    cfg = make_config()

    long = Dataset(T0, T0 + timedelta(days=90), ["alertmanager_archive"], firings)
    found = [
        f for f in run_detectors(analyze(long, cfg), cfg, rules) if f.detector == "silent_rule"
    ]
    assert [f.rule for f in found] == ["Quiet"]
    assert found[0].change is None and found[0].evidence["severity"] == "page"
    assert "Don't remove it" in found[0].fix

    short = Dataset(T0, T0 + timedelta(days=30), ["alertmanager_archive"], firings)
    assert not [
        f for f in run_detectors(analyze(short, cfg), cfg, rules) if f.detector == "silent_rule"
    ]
    report = run(short, cfg, rules=rules)
    assert any("Silent rules not checked" in n for n in report["notes"])


def test_daily_windows_become_a_time_interval_without_weekdays():
    windows = [
        Evidence(
            T0 + timedelta(days=d, hours=9),
            "maintenance",
            service="pg",
            end=T0 + timedelta(days=d, hours=9, minutes=40),
        )
        for d in range(7)
    ]
    firings = [
        firing("VacuumSlow", T0 + timedelta(days=d, hours=9, minutes=5), None) for d in range(7)
    ]
    ds = Dataset(
        T0, T0 + timedelta(days=7), ["alertmanager_archive", "evidence"], firings, evidence=windows
    )
    cfg = make_config()
    (f,) = [
        x for x in run_detectors(analyze(ds, cfg), cfg) if x.detector == "fires_during_maintenance"
    ]
    assert f.evidence["time_interval"] == {
        "times": [{"start_time": "09:00", "end_time": "09:40"}],
        "location": "UTC",
    }
    assert "every day" in f.fix


CAUSE_RULES = """\
groups:
  - name: g
    rules:
      - alert: MemHigh
        expr: node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes < 0.1
        labels: {severity: page}
      - alert: ErrorsHigh
        expr: sum(rate(http_requests_errors_total[5m])) > 1
        labels: {severity: page}
"""


def _paged(rule, start_min, ack_min, **labels):
    from aqa.models import Page

    f = firing(rule, at(start_min), at(start_min + 30), **labels)
    p = Page(
        f"P-{rule}-{start_min}",
        rule,
        f"[FIRING:1] {rule}",
        "pg",
        "db",
        at(start_min),
        at(ack_min) if ack_min is not None else None,
        at(start_min + 30),
        "high",
    )
    return f, p


def _night_dataset(ack_at_night: bool):
    from aqa.models import Incident

    firings, pages = [], []
    for day in range(6):
        start = day * 1440 + 2 * 60  # 02:00 UTC, after hours
        ack = start + 10 if ack_at_night else day * 1440 + 8 * 60 + 30  # 08:30, morning
        f, p = _paged("NightOwl", start, ack)
        firings.append(f)
        pages.append(p)
    incidents = [Incident("I1", "elsewhere", at(20000), at(20030), service="api")]
    return Dataset(
        T0,
        T0 + timedelta(days=30),
        ["alertmanager_archive", "pagerduty"],
        firings,
        pages=pages,
        incidents=incidents,
    )


def test_wrong_severity_when_night_pages_wait_for_morning():
    cfg = make_config({"timezone": "UTC"})
    found = [
        f
        for f in run_detectors(analyze(_night_dataset(False), cfg), cfg)
        if f.detector == "wrong_severity"
    ]
    assert [f.rule for f in found] == ["NightOwl"]
    assert found[0].change == {"kind": "demote"} and found[0].evidence["waited_until_morning"] == 6

    answered = [
        f
        for f in run_detectors(analyze(_night_dataset(True), cfg), cfg)
        if f.detector == "wrong_severity"
    ]
    assert answered == []


def test_cause_based_needs_cause_metrics_pages_and_incident_records(tmp_path):
    from aqa.models import Incident

    (tmp_path / "rules.yml").write_text(CAUSE_RULES)
    rules = load_rules([tmp_path / "rules.yml"])
    firings = [firing("MemHigh", at(100 * i), at(100 * i + 10)) for i in range(6)]
    firings += [firing("ErrorsHigh", at(100 * i + 50), at(100 * i + 60)) for i in range(6)]
    incidents = [Incident("I1", "api down", at(5000), at(5030), service="api")]
    ds = Dataset(T0, T0 + timedelta(days=7), ["alertmanager_archive"], firings, incidents=incidents)
    cfg = make_config()
    found = [f for f in run_detectors(analyze(ds, cfg), cfg, rules) if f.detector == "cause_based"]
    assert [f.rule for f in found] == ["MemHigh"]
    assert found[0].evidence["cause_metrics"] == [
        "node_memory_MemAvailable_bytes",
        "node_memory_MemTotal_bytes",
    ]
    assert found[0].change is None and "burn-rate" in found[0].fix

    ds.incidents = []
    assert not [
        f for f in run_detectors(analyze(ds, cfg), cfg, rules) if f.detector == "cause_based"
    ]


def test_metric_names_skip_functions_labels_keywords_and_numbers():
    from aqa.detectors import metric_names

    expr = (
        'histogram_quantile(0.99, sum by (le, service) (rate(http_request_duration_seconds_bucket{service="a"}[5m])))'
        " > 0.5 and on (service) sum by (service) (rate(http_requests_total[5m] offset 1h)) > 1e3"
    )
    assert metric_names(expr) == ["http_request_duration_seconds_bucket", "http_requests_total"]
    assert metric_names('absent(up{job="billing-cron"})') == ["up"]
