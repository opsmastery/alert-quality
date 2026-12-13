"""AQA-206: suggested policy edits from label disagreements."""

from datetime import timedelta

from conftest import T0, at, make_config

from aqa.analyze import analyze
from aqa.calibrate import suggest_policy_edits
from aqa.models import Evidence, Firing, Page
from aqa.pipeline import run
from aqa.report import render_html
from aqa.store import Dataset

DAY = 1440


def _dataset(evidence_after: dict[int, tuple[str, float]], n=8):
    """n pages of rule R, three days apart; evidence_after maps page index to (kind, hours)."""
    firings, pages, evidence = [], [], []
    labels = {"alertname": "R", "team": "t", "service": "svc"}
    for i in range(n):
        start = at(i * 3 * DAY)
        firings.append(Firing("R", f"fp{i}", labels, start, start + timedelta(minutes=30), "am"))
        pages.append(
            Page(f"P{i}", "R", "", "svc", "t", start, start + timedelta(minutes=5), None, "high")
        )
        if i in evidence_after:
            kind, hours = evidence_after[i]
            evidence.append(
                Evidence(start + timedelta(hours=hours), kind, rule="R", ref=f"{kind}-{i}")
            )
    return Dataset(
        T0,
        T0 + timedelta(days=30),
        ["alertmanager_archive", "pagerduty", "evidence"],
        firings,
        pages=pages,
        evidence=evidence,
    )


def _suggest(ds, labels, overrides=None):
    cfg = make_config(overrides)
    return suggest_policy_edits(analyze(ds, cfg), cfg, labels)


def test_late_tickets_on_useful_pages_suggest_a_longer_window():
    ev = {i: ("ticket_created", 30) for i in range(4)}
    ev[4] = ("ticket_created", 40)  # labelled noise: a longer window would flip it too
    labels = {f"P{i}": "useful" for i in range(4)} | {"P4": "noise", "P5": "noise"}
    (s,) = _suggest(_dataset(ev), labels)
    assert s["kind"] == "extend" and s["condition"] == "ticket_created"
    assert s["fixes"] == ["P0", "P1", "P2", "P3"] and s["breaks"] == ["P4"]
    assert s["policy_edit"] == {
        "teams": {"t": {"actioned_if_any": [{"ticket_created": {"within": "48h"}}]}}
    }
    assert "from 24h to 48h" in s["text"]


def test_no_suggestion_when_it_breaks_as_much_as_it_fixes():
    ev = {0: ("ticket_created", 30), 1: ("ticket_created", 30)}
    ev |= {2: ("ticket_created", 30), 3: ("ticket_created", 30)}
    labels = {"P0": "useful", "P1": "useful", "P2": "noise", "P3": "noise"}
    assert _suggest(_dataset(ev), labels) == []


def test_evidence_kind_the_policy_ignores_is_suggested_as_a_new_condition():
    ev = {i: ("runbook_executed", 0.5) for i in range(3)}
    labels = {f"P{i}": "useful" for i in range(3)}
    overrides = {"defaults": {"actioned_if_any": ["incident_linked"]}}
    (s,) = _suggest(_dataset(ev), labels, overrides)
    assert s["kind"] == "add" and s["condition"] == "runbook_executed"
    assert s["policy_edit"]["teams"]["t"]["actioned_if_any"] == [
        {"runbook_executed": {"within": "30m"}}
    ]


def test_late_incident_links_on_noise_pages_suggest_a_shorter_window():
    ev = {0: ("incident_linked", 0.2), 1: ("incident_linked", 0.3)}
    ev |= {2: ("incident_linked", 3), 3: ("incident_linked", 3.5)}
    labels = {"P0": "useful", "P1": "useful", "P2": "noise", "P3": "ticket"}
    overrides = {"teams": {"t": {"window": "4h"}}}
    (s,) = _suggest(_dataset(ev), labels, overrides)
    assert s["kind"] == "shorten" and s["fixes"] == ["P2", "P3"]
    assert s["policy_edit"] == {
        "teams": {"t": {"actioned_if_any": [{"incident_linked": {"within": "2h"}}]}}
    }


def test_condition_no_useful_page_relies_on_is_suggested_for_removal():
    ev = {2: ("change_on_service", 0.2), 3: ("change_on_service", 0.4)}
    labels = {"P0": "useful", "P2": "noise", "P3": "noise"}
    (s,) = _suggest(_dataset(ev), labels)
    assert s["kind"] == "remove" and s["condition"] == "change_on_service"
    assert s["policy_edit"] is None


def test_suggestions_reach_the_report_and_html():
    ev = {i: ("ticket_created", 30) for i in range(3)}
    labels = {f"P{i}": "useful" for i in range(3)}
    report = run(_dataset(ev), make_config(), labels=labels)
    (s,) = report["calibration"]["suggestions"]
    assert s["condition"] == "ticket_created"
    html = render_html(report)
    assert "Suggested policy edits" in html and "within: 48h" in html
