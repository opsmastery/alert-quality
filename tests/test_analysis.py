from datetime import timedelta
from zoneinfo import ZoneInfo

import pytest
from conftest import T0, at, make_config

from aqa.analyze import PageEvent, analyze, calibrate, flap_episodes, is_after_hours, join
from aqa.config import ConfigError
from aqa.detectors import run_detectors
from aqa.models import Evidence, Firing, Incident, Page
from aqa.policy import EvidenceIndex, Policy
from aqa.store import Dataset


def firing(rule, start, end, labels=None):
    labels = {"alertname": rule, "team": "t", "service": "svc", **(labels or {})}
    fp = "|".join(f"{k}={v}" for k, v in sorted(labels.items()))
    return Firing(rule, fp, labels, start, end, "alertmanager")


def event(**kw):
    base = dict(
        event_id="e",
        rule="R",
        team="t",
        service="svc",
        fingerprint="f",
        labels={"alertname": "R"},
        start=at(0),
        end=at(30),
        ack=at(5),
    )
    base.update(kw)
    return PageEvent(**base)


def test_policy_team_override_merges_by_condition_name():
    cfg = make_config(
        {
            "teams": {
                "payments": {
                    "window": "2h",
                    "actioned_if_any": [
                        {"ticket_created": {"within": "2h", "project": "PAY"}},
                        {"note_contains": ["failover"]},
                    ],
                }
            }
        }
    )
    pol = Policy(cfg)
    team = pol.for_team("payments")
    names = [c.name for c in team.actioned]
    assert (
        names.count("ticket_created") == 1
        and "incident_linked" in names
        and "note_contains" in names
    )
    assert team.window == 7200
    assert pol.for_team("other").window == 3600


def test_policy_rejects_unknown_condition():
    with pytest.raises(ConfigError):
        Policy(make_config({"defaults": {"actioned_if_any": ["pager_pinged"]}}))


def test_policy_verdicts():
    cfg = make_config(
        {
            "teams": {
                "payments": {
                    "actioned_if_any": [{"ticket_created": {"within": "2h", "project": "PAY"}}]
                }
            }
        }
    )
    pol = Policy(cfg)
    linked = EvidenceIndex([Evidence(at(10), "incident_linked", rule="R", ref="INC-1")])
    v = pol.evaluate(event(), linked)
    assert v.actioned and "incident linked INC-1" in v.reasons[0]
    # Evidence outside the 60m window does not count.
    late = EvidenceIndex([Evidence(at(90), "incident_linked", rule="R")])
    assert not pol.evaluate(event(), late).actioned
    # Ticket needs the team's project and its own window.
    tickets = EvidenceIndex([Evidence(at(100), "ticket_created", service="svc", project="PAY")])
    assert pol.evaluate(event(team="payments"), tickets).actioned
    other = EvidenceIndex([Evidence(at(100), "ticket_created", service="svc", project="OPS")])
    assert not pol.evaluate(event(team="payments"), other).actioned
    # Negatives and the default.
    none = EvidenceIndex([])
    assert pol.evaluate(event(end=at(3), ack=None), none).reasons == [
        "resolved before anyone acknowledged"
    ]
    assert pol.evaluate(event(), none).reasons == ["acknowledged only, nothing else"]
    silence = EvidenceIndex([Evidence(at(-5), "silenced", end=at(20), matchers={"alertname": "R"})])
    assert pol.evaluate(event(), silence).reasons[0].startswith("silenced")


def test_note_contains():
    cfg = make_config({"teams": {"database": {"actioned_if_any": [{"note_contains": ["vacuum"]}]}}})
    pol = Policy(cfg)
    assert pol.evaluate(
        event(team="database", notes=["Ran VACUUM on orders"]), EvidenceIndex([])
    ).actioned
    assert not pol.evaluate(event(team="other", notes=["Ran VACUUM"]), EvidenceIndex([])).actioned


def test_flap_episodes_counts_separate_bursts():
    starts = [at(m) for m in (0, 10, 20, 30, 200, 210, 215, 500)]
    assert flap_episodes(starts, 3, timedelta(hours=1)) == 2


def test_after_hours_uses_the_configured_timezone():
    from datetime import time

    ny = ZoneInfo("America/New_York")
    # 03:00 UTC is 22:00 in New York (EST): after hours there.
    assert is_after_hours(at(180), ny, time(22), time(7))
    assert not is_after_hours(at(18 * 60), ny, time(22), time(7))


def test_join_matches_pages_to_the_closest_firing():
    ds = Dataset(
        T0,
        at(1000),
        ["alertmanager_archive", "pagerduty"],
        firings=[firing("R", at(0), at(10)), firing("R", at(100), at(130))],
        pages=[
            Page("P1", "R", "t", "svc", "t", at(101), at(105), at(130), "high"),
            Page("P2", "Other", "t", "svc", "t", at(300), None, at(301), "low"),
        ],
    )
    events, paging = join(ds, make_config())
    assert paging
    by_id = {e.event_id: e for e in events}
    assert by_id["P1"].ack == at(105) and by_id["P1"].fingerprint != "page:P1"
    assert by_id["P2"].fingerprint == "page:P2"  # a page with no firing still counts
    unpaged = [e for e in events if not e.paged]
    assert len(unpaged) == 1 and unpaged[0].start == at(0)


def _naive_join_matches(ds, within):
    """The original O(pages x firings) matching, kept as the reference."""
    matched, out = set(), {}
    for page in ds.pages:
        best = None
        for f in ds.firings:
            if f.rule != page.rule or id(f) in matched:
                continue
            gap = abs(f.start - page.created)
            if gap <= within and (best is None or gap < best[0]):
                best = (gap, f)
        if best:
            matched.add(id(best[1]))
            out[page.page_id] = best[1].fingerprint
    return out


def test_join_matches_like_the_full_scan():
    import random

    rng = random.Random(7)
    firings = [
        firing(f"R{rng.randrange(3)}", at(m), at(m + 5), {"i": str(i)})
        for i, m in enumerate(rng.randrange(0, 600) for _ in range(400))
    ]
    pages = [
        Page(
            f"P{i}",
            f"R{rng.randrange(3)}",
            "t",
            "svc",
            "t",
            at(rng.randrange(0, 600)),
            None,
            None,
            "high",
        )
        for i in range(300)
    ]
    ds = Dataset(T0, at(700), ["alertmanager_archive", "pagerduty"], firings=firings, pages=pages)
    cfg = make_config()
    within = timedelta(seconds=cfg.seconds("detectors", "page_match", "within"))
    expected = _naive_join_matches(ds, within)
    assert 100 < len(expected) < len(pages)  # most pages match, some don't
    events, _ = join(ds, cfg)
    got = {e.page_id: e.fingerprint for e in events if e.page_id and e.page_id in expected}
    assert got == expected
    assert len(events) == len(pages) + len(firings) - len(expected)


def test_join_scales_past_quadratic():
    import time as clock

    n = 20000
    firings = [firing("R", at(i * 10), at(i * 10 + 5), {"i": str(i)}) for i in range(n)]
    pages = [
        Page(f"P{i}", "R", "t", "svc", "t", at(i * 10 + 1), None, None, "high") for i in range(n)
    ]
    ds = Dataset(T0, at(n * 10), ["pagerduty"], firings=firings, pages=pages)
    began = clock.perf_counter()
    events, _ = join(ds, make_config())
    # The full scan does 200 million comparisons here and takes minutes.
    assert clock.perf_counter() - began < 10
    assert len(events) == n and all(e.fingerprint != f"page:{e.page_id}" for e in events)


def _noisy_dataset(with_evidence=True):
    firings, pages, evidence = [], [], []
    for i in range(20):
        start = at(i * 120)
        firings.append(firing("Noisy", start, start + timedelta(minutes=2)))
        pages.append(
            Page(
                f"N{i}", "Noisy", "", "svc", "t", start, None, start + timedelta(minutes=2), "high"
            )
        )
    for i in range(4):
        start = at(5000 + i * 600)
        firings.append(firing("Good", start, start + timedelta(minutes=40)))
        pages.append(
            Page(
                f"G{i}",
                "Good",
                "",
                "svc",
                "t",
                start,
                start + timedelta(minutes=3),
                start + timedelta(minutes=40),
                "high",
            )
        )
        if with_evidence:
            evidence.append(
                Evidence(start + timedelta(minutes=10), "incident_linked", rule="Good", ref=f"I{i}")
            )
    sources = ["alertmanager_archive", "pagerduty"] + (["evidence"] if with_evidence else [])
    incidents = [
        Incident("I0", "real", at(5001), at(5030), service="svc"),
        Incident("M1", "missed", at(9000), at(9030), service="svc"),
    ]
    return Dataset(
        T0,
        T0 + timedelta(days=30),
        sources,
        firings=firings,
        pages=pages,
        incidents=incidents,
        evidence=evidence,
    )


def test_analyze_metrics_confidence_and_coverage():
    a = analyze(_noisy_dataset(), make_config())
    noisy, good = a.rules["Noisy"], a.rules["Good"]
    assert noisy.pages == 20 and noisy.actioned == 0 and noisy.actionable_rate == 0
    assert noisy.self_resolve_rate == 1.0 and noisy.short_lived_rate == 1.0
    assert good.actionable_rate == 1.0 and good.median_tta_min == 3.0
    assert noisy.confidence == "high" and good.incidents_first == 1
    assert good.grade == "A" and noisy.grade in ("D", "F")
    missed = [c for c in a.coverage if c.first_rule is None]
    assert [c.incident.incident_id for c in missed] == ["M1"]
    assert a.teams[0].missed_incidents == 1


def test_confidence_drops_without_evidence_and_blocks_deletion():
    a = analyze(_noisy_dataset(with_evidence=False), make_config())
    assert a.rules["Noisy"].confidence == "low"
    finding = next(
        f
        for f in run_detectors(a, make_config())
        if f.detector == "never_actioned" and f.rule == "Noisy"
    )
    assert "Demote" in finding.fix and "Delete" not in finding.fix


def test_detectors_respect_overrides_and_incident_catches():
    cfg = make_config({"rules": {"Noisy": {"expected": "rare_and_actioned"}}})
    findings = run_detectors(analyze(_noisy_dataset(), cfg), cfg)
    assert not [f for f in findings if f.detector == "never_actioned" and f.rule == "Noisy"]
    assert [f for f in findings if f.detector == "self_resolving" and f.rule == "Noisy"]


def test_duplicate_detector_and_inhibition_direction():
    firings = []
    for i in range(10):
        start = at(i * 300)
        firings.append(firing("A", start, start + timedelta(minutes=10), {"pod": "p"}))
        firings.append(
            firing("B", start + timedelta(seconds=30), start + timedelta(minutes=10), {"pod": "p"})
        )
    firings.append(firing("A", at(9000), at(9010), {"pod": "p"}))
    ds = Dataset(T0, T0 + timedelta(days=30), ["alertmanager_archive"], firings=firings)
    cfg = make_config()
    dups = [f for f in run_detectors(analyze(ds, cfg), cfg) if f.detector == "duplicate"]
    assert len(dups) == 1
    assert dups[0].change["equal"] == ["service", "pod"]


def test_no_evidence_at_all_means_no_actionable_rate():
    ds = Dataset(
        T0,
        T0 + timedelta(days=30),
        ["alertmanager_archive"],
        firings=[firing("R", at(i * 60), at(i * 60 + 1)) for i in range(30)],
    )
    a = analyze(ds, make_config())
    assert a.rules["R"].actionable_rate is None and a.rules["R"].confidence == "unknown"
    assert not [f for f in run_detectors(a, make_config()) if f.detector == "never_actioned"]


def test_calibration_agreement():
    a = analyze(_noisy_dataset(), make_config())
    labels = {"N0": "noise", "N1": "useful", "G0": "useful"}
    cal = calibrate(a, labels)
    assert cal["teams"]["t"] == {"labelled": 3, "agreement": 0.667}
    assert cal["disagreements"][0]["event_id"] == "N1"


def test_alerts_per_incident_in_the_team_rollup():
    firings = [
        firing("A", at(1), at(20)),
        firing("B", at(2), at(20)),
        firing("B", at(3), at(20), {"pod": "p2"}),
        firing("A", at(101), at(120)),
    ]
    incidents = [
        Incident("I1", "three alerts", at(0), at(30), service="svc"),
        Incident("I2", "one alert", at(100), at(130), service="svc"),
        Incident("I3", "missed", at(500), at(530), service="svc"),
        Incident("I4", "other team", at(700), at(730), team="db"),
    ]
    ds = Dataset(T0, T0 + timedelta(days=7), ["alertmanager_archive"], firings, incidents=incidents)
    a = analyze(ds, make_config())
    assert [c.alerts for c in a.coverage] == [3, 1, 0, 0]
    teams = {t.team: t for t in a.teams}
    assert teams["t"].incidents == 3 and teams["t"].missed_incidents == 1
    assert teams["t"].alerts_per_incident == 2.0  # (3 + 1) / 2 alerted incidents
    assert teams["db"].incidents == 1 and teams["db"].alerts_per_incident is None


def test_duplicate_without_shared_labels_proposes_no_inhibition():
    # An inhibition without `equal` would mute B everywhere whenever A fires anywhere.
    firings = []
    for i in range(10):
        start = at(i * 300)
        a = Firing("A", f"a{i}", {"alertname": "A", "region": "eu"}, start, start, "am")
        b = Firing("B", f"b{i}", {"alertname": "B", "zone": "z1"}, start, start, "am")
        a.end = b.end = start + timedelta(minutes=10)
        firings += [a, b]
    ds = Dataset(T0, T0 + timedelta(days=30), ["alertmanager_archive"], firings=firings)
    cfg = make_config()
    (dup,) = [f for f in run_detectors(analyze(ds, cfg), cfg) if f.detector == "duplicate"]
    assert dup.change is None
    assert "add a shared label" in dup.fix
