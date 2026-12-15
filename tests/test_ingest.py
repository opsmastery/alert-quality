import json
from datetime import timedelta

import pytest
from conftest import T0, FakeTransport, at, make_config

from aqa import USER_AGENT
from aqa.ingest import run_ingest
from aqa.ingest.alertmanager import ingest_silences, read_webhook_archive
from aqa.ingest.files import read_evidence, read_incidents_csv
from aqa.ingest.http import HttpClient, SourceError
from aqa.ingest.pagerduty import PagerDutyClient, ingest_pagerduty, rule_from_title
from aqa.ingest.prometheus import PrometheusClient, Series, firings_from_alerts_series
from aqa.store import Store
from aqa.timeutil import iso, parse_time


def test_webhook_archive_pairs_firing_and_resolved(tmp_path):
    labels = {"alertname": "A", "team": "t", "instance": "i1"}
    lines = [
        {
            "receiver": "pager",
            "alerts": [
                {
                    "status": "firing",
                    "labels": labels,
                    "startsAt": iso(at(0)),
                    "endsAt": "0001-01-01T00:00:00Z",
                    "fingerprint": "f1",
                }
            ],
        },
        {
            "receiver": "pager",
            "alerts": [
                {
                    "status": "resolved",
                    "labels": labels,
                    "startsAt": iso(at(0)),
                    "endsAt": iso(at(7)),
                    "fingerprint": "f1",
                }
            ],
        },
        {
            "receiver": "pager",
            "alerts": [
                {
                    "status": "firing",
                    "labels": labels,
                    "startsAt": iso(at(60)),
                    "endsAt": "0001-01-01T00:00:00Z",
                    "fingerprint": "f1",
                }
            ],
        },
    ]
    p = tmp_path / "a.jsonl"
    p.write_text("\n".join(json.dumps(x) for x in lines))
    firings = read_webhook_archive([p], T0, at(120))
    assert [(f.start, f.end) for f in firings] == [(at(0), at(7)), (at(60), None)]
    assert firings[0].receiver == "pager" and firings[0].team == "t"
    # A JSON array works too.
    p2 = tmp_path / "b.json"
    p2.write_text(json.dumps(lines))
    assert len(read_webhook_archive([p2], T0, at(120))) == 2


def test_alerts_series_gaps_split_intervals():
    step = 60
    s = Series(
        {"__name__": "ALERTS", "alertname": "A", "alertstate": "firing", "job": "x"},
        [(T0.timestamp() + i * step, 1.0) for i in (0, 1, 2, 10, 11)],
    )
    f = firings_from_alerts_series([s], step)
    assert [(x.start, x.end) for x in f] == [(at(0), at(3)), (at(10), at(12))]
    assert "alertstate" not in f[0].labels and f[0].rule == "A"


def test_prometheus_range_query_is_chunked_and_tagged():
    step = 60.0

    def handler(url):
        from urllib.parse import parse_qs, urlparse

        q = parse_qs(urlparse(url).query)
        start, end = float(q["start"][0]), float(q["end"][0])
        values = [[start + i * step, "1"] for i in range(int((end - start) // step) + 1)]
        return {
            "status": "success",
            "data": {
                "resultType": "matrix",
                "result": [{"metric": {"job": "a"}, "values": values}],
            },
        }

    transport = FakeTransport([("/api/v1/query_range", handler)])
    client = PrometheusClient("http://prom:9090", transport=transport, max_points=100)
    out = client.query_range("up", T0, T0 + timedelta(minutes=250), step)
    assert len(transport.calls) == 3  # 251 points at 100 per query
    assert len(out) == 1 and len(out[0].samples) == 251
    assert transport.calls[0][1]["User-Agent"] == USER_AGENT
    assert transport.calls[0][1]["X-Source"] == "aqa"


def test_prometheus_error_fails_the_run():
    transport = FakeTransport(
        [("/api/v1/", {"status": "error", "errorType": "bad_data", "error": "parse"})]
    )
    client = PrometheusClient("http://prom:9090", transport=transport)
    with pytest.raises(SourceError, match="bad_data"):
        client.query("up", T0)


def test_http_retries_then_fails_without_echoing_query():
    calls = []

    def transport(url, headers, timeout):
        calls.append(url)
        return 503, b"busy"

    client = HttpClient("http://h", transport=transport, retries=2, sleep=lambda s: None)
    with pytest.raises(SourceError) as exc:
        client.get_json("/x", [("token", "secret")])
    assert len(calls) == 3
    assert "secret" not in str(exc.value)


def _pd_transport(pages=2):
    incidents = [
        {
            "id": f"P{i}",
            "title": f"[FIRING:1] Rule{i % 2} (x y)",
            "created_at": iso(at(i * 10)),
            "urgency": "high",
            "service": {"summary": "svc"},
            "teams": [{"summary": "team-a"}],
        }
        for i in range(150)
    ]

    def incidents_handler(url):
        offset = int(url.split("offset=")[1].split("&")[0])
        chunk = incidents[offset : offset + 100]
        return {"incidents": chunk, "more": offset + 100 < len(incidents)}

    entries = {
        "log_entries": [
            {"type": "acknowledge_log_entry", "created_at": iso(at(3)), "incident": {"id": "P0"}},
            {"type": "acknowledge_log_entry", "created_at": iso(at(2)), "incident": {"id": "P0"}},
            {
                "type": "annotate_log_entry",
                "created_at": iso(at(4)),
                "incident": {"id": "P0"},
                "channel": {"summary": "rolled back"},
            },
            {"type": "resolve_log_entry", "created_at": iso(at(9)), "incident": {"id": "P0"}},
        ],
        "more": False,
    }
    return FakeTransport([("/incidents", incidents_handler), ("/log_entries", entries)])


def test_pagerduty_paginates_and_reads_acks_and_notes():
    transport = _pd_transport()
    client = PagerDutyClient("tok", transport=transport)
    pages = ingest_pagerduty({}, T0, at(2000), client=client)
    assert len(pages) == 150
    p0 = pages[0]
    assert p0.rule == "Rule0" and p0.team == "team-a" and p0.service == "svc"
    assert p0.acknowledged == at(2) and p0.resolved == at(9) and p0.notes == ["rolled back"]
    assert transport.calls[0][1]["Authorization"] == "Token token=tok"


def _param(url, name):
    from urllib.parse import parse_qs, urlparse

    return parse_qs(urlparse(url).query).get(name, [None])[0]


def test_pagerduty_splits_windows_past_the_pagination_cap(monkeypatch):
    import aqa.ingest.pagerduty as pd

    monkeypatch.setattr(pd, "MAX_OFFSET", 200)
    incidents = [
        {"id": f"P{i}", "title": "[FIRING:1] Busy", "created_at": iso(at(i))} for i in range(500)
    ]

    def incidents_handler(url):
        lo, hi = parse_time(_param(url, "since")), parse_time(_param(url, "until"))
        inside = [x for x in incidents if lo <= parse_time(x["created_at"]) < hi]
        offset = int(_param(url, "offset"))
        return {"incidents": inside[offset : offset + 100], "more": offset + 100 < len(inside)}

    transport = FakeTransport(
        [("/incidents", incidents_handler), ("/log_entries", {"log_entries": [], "total": 0})]
    )
    pages = ingest_pagerduty({}, T0, at(500), client=PagerDutyClient("t", transport=transport))
    assert sorted(p.page_id for p in pages) == sorted(x["id"] for x in incidents)


def test_pagerduty_reads_log_entries_per_incident_when_cheaper():
    incident = {"id": "P1", "title": "[FIRING:1] A", "created_at": iso(at(1))}
    ack = {"type": "acknowledge_log_entry", "created_at": iso(at(2)), "incident": {"id": "P1"}}

    def global_log(url):
        if _param(url, "total") == "true":
            return {"log_entries": [], "total": 50000, "more": True}
        raise AssertionError("the account-wide log must not be paged for one incident")

    transport = FakeTransport(
        [
            ("/incidents/P1/log_entries", {"log_entries": [ack], "more": False}),
            ("/incidents?", {"incidents": [incident], "more": False}),
            ("/log_entries", global_log),
        ]
    )
    conf = {"service_ids": ["S1"]}
    pages = ingest_pagerduty(conf, T0, at(100), client=PagerDutyClient("t", transport=transport))
    assert [p.acknowledged for p in pages] == [at(2)]


def test_pagerduty_ignores_log_entries_for_other_incidents():
    incident = {"id": "P1", "title": "[FIRING:1] A", "created_at": iso(at(1))}
    entries = [
        {
            "type": "annotate_log_entry",
            "created_at": iso(at(2)),
            "incident": {"id": "P1"},
            "channel": {"summary": "mine"},
        },
        {
            "type": "annotate_log_entry",
            "created_at": iso(at(3)),
            "incident": {"id": "OTHER"},
            "channel": {"summary": "another team's note"},
        },
    ]
    transport = FakeTransport(
        [
            ("/incidents?", {"incidents": [incident], "more": False}),
            ("/log_entries", {"log_entries": entries, "total": 2, "more": False}),
        ]
    )
    pages = ingest_pagerduty({}, T0, at(100), client=PagerDutyClient("t", transport=transport))
    assert pages[0].notes == ["mine"]


def test_pagerduty_needs_a_token(monkeypatch):
    monkeypatch.delenv("PAGERDUTY_API_TOKEN", raising=False)
    with pytest.raises(SourceError, match="PAGERDUTY_API_TOKEN"):
        PagerDutyClient.from_config({})


def test_rule_from_title():
    assert rule_from_title("[FIRING:3] HighErrorRate (checkout page)") == "HighErrorRate"
    assert rule_from_title("Disk full on db-1") == "Disk full on db-1"


def test_incident_csv_and_validation(tmp_path):
    p = tmp_path / "inc.csv"
    p.write_text("start,end,name,service\n2026-11-02T10:00:00Z,2026-11-02T11:00:00Z,DB down,db\n")
    (inc,) = read_incidents_csv(p)
    assert inc.name == "DB down" and inc.service == "db" and inc.incident_id == "csv-1"
    bad = tmp_path / "bad.csv"
    bad.write_text("start,name\nx,y\n")
    with pytest.raises(SourceError, match="end"):
        read_incidents_csv(bad)
    back = tmp_path / "back.csv"
    back.write_text("start,end,name\n2026-11-02T10:00:00Z,2026-11-02T09:00:00Z,x\n")
    with pytest.raises(SourceError, match="before start"):
        read_incidents_csv(back)


def test_evidence_validation(tmp_path):
    p = tmp_path / "e.jsonl"
    p.write_text(json.dumps({"time": iso(at(1)), "kind": "deploy", "service": "a"}) + "\n")
    with pytest.raises(SourceError, match="unknown kind"):
        read_evidence([p])
    p.write_text(json.dumps({"time": iso(at(1)), "kind": "ticket_created"}) + "\n")
    with pytest.raises(SourceError, match="rule, service, fingerprint or matchers"):
        read_evidence([p])
    p.write_text(
        json.dumps({"time": iso(at(1)), "kind": "ticket_created", "service": "a", "project": "PAY"})
        + "\n"
    )
    assert read_evidence([p])[0].project == "PAY"


def test_silences_read_only(monkeypatch):
    transport = FakeTransport(
        [
            (
                "/api/v2/silences",
                [
                    {
                        "id": "s1",
                        "startsAt": iso(at(0)),
                        "endsAt": iso(at(60)),
                        "comment": "maint",
                        "matchers": [
                            {"name": "alertname", "value": "A", "isEqual": True, "isRegex": False},
                            {"name": "job", "value": "x.*", "isEqual": True, "isRegex": True},
                        ],
                    },
                ],
            )
        ]
    )
    (s,) = ingest_silences({"url": "http://am:9093"}, T0, at(100), transport=transport)
    assert s.kind == "silenced" and s.end == at(60) and s.rule == "A"
    # The regex matcher is kept: dropping it would widen the silence to every job.
    assert s.matchers == {"alertname": "A", "job": {"op": "=~", "value": "x.*"}}


def test_silence_matchers_never_widen():
    from aqa.ingest.alertmanager import _matchers
    from aqa.models import Evidence
    from aqa.policy import evidence_matches

    m = _matchers(
        [
            {"name": "alertname", "value": "Disk.*", "isRegex": True},
            {"name": "cluster", "value": "prod"},
            {"name": "severity", "value": "critical", "isEqual": False},
            {"name": "team", "value": "db", "isRegex": True, "isEqual": False},
            {"name": "team", "value": "", "isEqual": False},
        ]
    )
    ev = Evidence(at(0), "silenced", matchers=m)

    class E:
        def __init__(self, **labels):
            self.labels, self.fingerprint, self.rule, self.service = labels, "", "", ""

    base = {"cluster": "prod", "severity": "warning", "team": "web"}
    assert evidence_matches(ev, E(alertname="DiskFull", **base))
    assert not evidence_matches(ev, E(alertname="CPUHigh", **base))  # regex is anchored
    assert not evidence_matches(ev, E(alertname="MyDiskFull", **base))
    assert not evidence_matches(ev, E(alertname="DiskFull", **{**base, "severity": "critical"}))
    assert not evidence_matches(ev, E(alertname="DiskFull", **{**base, "team": "db"}))
    assert not evidence_matches(ev, E(alertname="DiskFull", **{**base, "team": ""}))
    assert not evidence_matches(ev, E(alertname="DiskFull", **{**base, "cluster": "dev"}))
    bad = Evidence(at(0), "silenced", matchers={"alertname": {"op": "=~", "value": "("}})
    assert not evidence_matches(bad, E(alertname="("))  # an unparsable regex matches nothing


def test_failed_source_leaves_no_window(tmp_path):
    cfg = make_config({"sources": {"prometheus": {"url": "http://prom"}}}, base_dir=tmp_path)
    transport = FakeTransport([("/api/v1/", (500, b"boom"))])
    client = PrometheusClient("http://prom", transport=transport)
    client.http.sleep = lambda s: None
    with Store(tmp_path / "a.duckdb") as store:
        with pytest.raises(SourceError):
            run_ingest(cfg, store, T0, at(60), prometheus=client)
        assert store.get_meta("window") is None
        with pytest.raises(ValueError, match="no ingest"):
            store.load()


def test_evidence_row_with_only_matchers(tmp_path):
    from aqa.ingest.files import read_evidence

    f = tmp_path / "ev.jsonl"
    f.write_text(
        '{"time": "2026-11-10T00:00:00Z", "end": "2026-11-12T00:00:00Z", "kind": "silenced", '
        '"matchers": {"alertname": "CPUHigh"}}\n'
    )
    (ev,) = read_evidence([f])
    assert ev.matchers == {"alertname": "CPUHigh"}
