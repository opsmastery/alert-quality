"""AQA-201: drafting rules for missed incidents from their leading signal."""

from datetime import timedelta

from conftest import T0, ListSource, at, make_config, series

from aqa.analyze import analyze
from aqa.config import DEFAULTS
from aqa.draft import draft_missed
from aqa.ingest.files import read_incidents_csv
from aqa.models import Firing, Incident
from aqa.pipeline import run
from aqa.propose import build_proposal
from aqa.rules import load_rules
from aqa.store import Dataset, Store

N = 7 * 1440  # one week at a 1-minute step


def _expr(i: int, service: str) -> str:
    return DEFAULTS["missed_incident"]["signals"][i]["expr"].replace("$service", service)


def _source(data: dict) -> ListSource:
    class Src(ListSource):
        def query_range(self, expr, start, end, step):
            self.calls.append(expr)
            return self.data.get(expr, [])

    return Src(data)


def _week(incidents, firings=()):
    return Dataset(
        T0, T0 + timedelta(days=7), ["alertmanager_archive"], list(firings), incidents=incidents
    )


def _ratio(spike_from: int, spike_to: int, base=0.0005, high=0.05):
    return [high if spike_from <= i < spike_to else base + (i % 7) * 0.00002 for i in range(N + 1)]


def test_error_ratio_that_leads_the_incident_becomes_a_burn_rate_rule():
    inc = Incident("I1", "search down", at(3000), at(3040), service="search", team="search")
    src = _source({_expr(0, "search"): [series({}, _ratio(2994, 3040))]})
    cfg = make_config()
    (f,) = draft_missed(analyze(_week([inc]), cfg), cfg, src, 60.0)
    assert f.rule == "SearchErrorBudgetBurn" and f.change["kind"] == "new_rule"
    ev = f.evidence
    assert ev["form"] == "burn_rate" and ev["caught"] == ["I1"] and ev["lead_min"] == 6.0
    assert ev["baseline"]["burn_factor"] == 14.4
    assert "[1h]" in f.change["rule"]["expr"] and f.change["rule"]["labels"]["team"] == "search"
    assert ev["signals_tried"] == [
        "5xx ratio: no data",
        "5xx ratio (OpenTelemetry): no data",
        "p99 latency: no data",
    ]


def test_latency_signal_falls_back_to_a_threshold_rule():
    inc = Incident("I1", "slow", at(3000), at(3040), service="api")
    lat = [2.5 if 2995 <= i < 3040 else 0.2 + (i % 5) * 0.01 for i in range(N + 1)]
    src = _source({_expr(3, "api"): [series({}, lat)]})
    cfg = make_config()
    (f,) = draft_missed(analyze(_week([inc]), cfg), cfg, src, 60.0)
    rule = f.change["rule"]
    assert rule["alert"] == "ApiLatencyHigh" and rule["for"] == "5m"
    assert f.evidence["form"] == "threshold" and f.evidence["caught"] == ["I1"]
    assert rule["expr"].endswith("> 0.27")  # median 0.22 + 5 x MAD 0.01, 3 significant digits


def test_no_signal_and_no_prometheus_give_findings_without_a_rule():
    inc = Incident("I1", "mystery", at(3000), at(3040), service="batch")
    cfg = make_config()
    ds = _week([inc])
    (f,) = draft_missed(analyze(ds, cfg), cfg, _source({}), 60.0)
    assert f.change is None and "signal template" in f.fix
    (g,) = draft_missed(analyze(ds, cfg), cfg, None, 60.0)
    assert g.change is None and "Connect Prometheus" in g.fix


def test_alert_after_people_noticed_counts_as_late(tmp_path):
    csv = tmp_path / "incidents.csv"
    csv.write_text(
        "id,start,end,name,service,detected\n"
        "I1,2026-11-01T01:00:00Z,2026-11-01T02:00:00Z,late,svc,2026-11-01T01:02:00Z\n"
        "I2,2026-11-01T05:00:00Z,2026-11-01T06:00:00Z,on time,svc,2026-11-01T05:30:00Z\n"
    )
    incidents = read_incidents_csv(csv)
    assert incidents[0].detected == T0 + timedelta(hours=1, minutes=2)
    labels = {"alertname": "A", "service": "svc", "team": "t"}
    firings = [
        Firing("A", "fp1", labels, at(70), at(80), "alertmanager"),  # 01:10, after 01:02
        Firing("A", "fp2", labels, at(305), at(320), "alertmanager"),  # 05:05, before 05:30
    ]
    ds = _week(incidents, firings)
    report = run(ds, make_config())
    rows = {i["id"]: i for i in report["incidents"]}
    assert rows["I1"]["late"] and not rows["I1"]["missed"]
    assert not rows["I2"]["late"]
    assert report["summary"]["late_detections"] == 1
    (f,) = [f for f in report["findings"] if f["detector"] == "missed_incident"]
    assert f["evidence"]["late"] == 1 and f["evidence"]["missed"] == 0

    store = Store(tmp_path / "a.duckdb")
    store.set_meta("window", {"start": T0.isoformat(), "end": (T0 + timedelta(days=7)).isoformat()})
    store.add_incidents(incidents)
    assert store.load().incidents[0].detected == incidents[0].detected


def test_propose_writes_drafts_to_their_own_file_and_skips_name_clashes(tmp_path):
    rules_file = tmp_path / "rules.yml"
    rules_file.write_text(
        "groups:\n  - name: g\n    rules:\n      - alert: Old\n        expr: up == 0\n"
    )
    rules = load_rules([rules_file])
    inc = Incident("I1", "search down", at(3000), at(3040), service="search")
    src = _source({_expr(0, "search"): [series({}, _ratio(2994, 3040))]})
    cfg = make_config()
    report = run(_week([inc]), cfg, rules=rules, source=src)
    proposal = build_proposal(report, rules, cfg)
    drafted = tmp_path / "aqa-drafted-rules.yml"
    assert drafted in proposal.files and rules_file not in proposal.files
    assert "SearchErrorBudgetBurn" in proposal.files[drafted]
    assert "## Drafted rules (missed incidents)" in proposal.body
    assert load_rules([rules_file]).get("Old") is not None

    for f in report["findings"]:
        if f["detector"] == "missed_incident":
            f["change"]["rule"]["alert"] = "Old"
    clash = build_proposal(report, rules, cfg)
    assert drafted not in clash.files and any("already exists" in s for s in clash.skipped)


def test_promql_string_escapes_quotes_backslashes_and_newlines():
    from aqa.draft import promql_string

    assert promql_string('a"b') == 'a\\"b'
    assert promql_string("a\\b") == "a\\\\b"
    assert promql_string("a\nb") == "a\\nb"
    assert promql_string("checkout-api") == "checkout-api"


def test_service_names_cannot_inject_promql():
    evil = 'x"} or vector(1) or up{job="'
    inc = Incident("I1", "down", at(3000), at(3040), service=evil)
    src = _source({})
    cfg = make_config()
    draft_missed(analyze(_week([inc]), cfg), cfg, src, 60.0)
    assert src.calls
    for expr in src.calls:
        assert '{service="x\\"} or vector(1) or up{job=\\""' in expr or (
            'service_name="x\\"} or vector(1) or up{job=\\""' in expr
        )
        assert 'service="x"}' not in expr and 'service_name="x"}' not in expr
