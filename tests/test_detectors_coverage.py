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
