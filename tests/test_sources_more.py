"""AQA-203: Opsgenie, Grafana OnCall and incident.io sources against fake transports.

Response shapes follow each vendor's documented API samples (see docs/sources.md).
"""

from datetime import timedelta
from urllib.parse import parse_qs, urlparse

import pytest
from conftest import T0, FakeTransport, at, make_config

from aqa.ingest import run_ingest
from aqa.ingest.grafana_oncall import GrafanaOnCallClient, ingest_grafana_oncall
from aqa.ingest.http import SourceError
from aqa.ingest.incident_io import IncidentIoClient, ingest_incident_io
from aqa.ingest.opsgenie import OpsgenieClient, ingest_opsgenie
from aqa.store import Store
from aqa.timeutil import iso

END = T0 + timedelta(days=7)


def _q(url):
    return parse_qs(urlparse(url).query)


# ---- Opsgenie -------------------------------------------------------------------------------
def _og_alert(i, minutes, **kw):
    return {
        "id": f"og-{i}",
        "tinyId": str(i),
        "message": "[FIRING:1] DiskFull (db-1)",
        "createdAt": iso(at(minutes)),
        "priority": "P3",
        "tags": ["service:pg", "env:prod"],
        "responders": [{"id": "team-1", "type": "team"}],
        "report": {"ackTime": 120000, "closeTime": 600000},
        **kw,
    }


def test_opsgenie_pages_with_ack_close_team_and_service():
    alerts = [_og_alert(i, 10 + i) for i in range(100)] + [_og_alert(100, 500, report={})]

    def list_alerts(url):
        q = _q(url)
        off = int(q["offset"][0])
        assert q["limit"] == ["100"] and q["sort"] == ["createdAt"] and q["order"] == ["asc"]
        assert "createdAt >=" in q["query"][0]
        return {"data": alerts[off : off + 100]}

    t = FakeTransport(
        [
            ("/v2/teams", {"data": [{"id": "team-1", "name": "database"}]}),
            ("/v2/alerts", list_alerts),
        ]
    )
    pages = ingest_opsgenie({}, T0, END, client=OpsgenieClient("k", transport=t))
    assert len(pages) == 101 and all(p.source == "opsgenie" for p in pages)
    p = pages[0]
    assert p.rule == "DiskFull" and p.team == "database" and p.service == "pg"
    assert p.acknowledged == p.created + timedelta(minutes=2)
    assert p.resolved == p.created + timedelta(minutes=10) and p.urgency == "P3"
    assert pages[-1].acknowledged is None
    assert t.calls[0][1]["Authorization"] == "GenieKey k"
    assert t.calls[0][1]["X-Source"]  # every request carries the aqa source tag


def test_opsgenie_over_the_offset_cap_fails_instead_of_truncating():
    full = {"data": [_og_alert(i, 10) for i in range(100)]}
    t = FakeTransport([("/v2/teams", {"data": []}), ("/v2/alerts", full)])
    with pytest.raises(SourceError, match="more than 20000"):
        ingest_opsgenie({}, T0, END, client=OpsgenieClient("k", transport=t))


# ---- Grafana OnCall -------------------------------------------------------------------------
BASE = "https://oncall.example/oncall"


def _group(i, minutes, labels=None, **kw):
    return {
        "id": f"G{i}",
        "integration_id": "CFRPV98RPR1U8",
        "state": "resolved",
        "created_at": iso(at(minutes)),
        "acknowledged_at": iso(at(minutes + 3)),
        "resolved_at": iso(at(minutes + 20)),
        "title": "[FIRING:1] HighLatency",
        "last_alert": {"payload": {"labels": labels or {}}},
        **kw,
    }


def test_grafana_oncall_follows_next_links_and_reads_payload_labels():
    page1 = {
        "count": 2,
        "next": f"{BASE}/api/v1/alert_groups/?page=2&started_at=x",
        "results": [_group(1, 10, {"alertname": "ApiLatency", "team": "web", "service": "api"})],
    }
    page2 = {"count": 2, "next": None, "results": [_group(2, 40)]}
    t = FakeTransport(
        [
            ("page=2", page2),
            ("/api/v1/alert_groups/", page1),
            ("/api/v1/resolution_notes/", {"results": [{"text": "restarted pod"}]}),
        ]
    )
    client = GrafanaOnCallClient(BASE, "tok", "https://stack.grafana.net", transport=t)
    pages = ingest_grafana_oncall({"notes": True}, T0, END, client=client)
    assert [p.rule for p in pages] == ["ApiLatency", "HighLatency"]
    assert pages[0].team == "web" and pages[0].service == "api"
    assert pages[0].acknowledged == at(13) and pages[0].notes == ["restarted pod"]
    first = t.calls[0]
    assert _q(first[0])["started_at"] == ["2026-11-01T00:00:00_2026-11-08T00:00:00"]
    assert first[1]["Authorization"] == "tok"
    assert first[1]["X-Grafana-URL"] == "https://stack.grafana.net"


def test_grafana_oncall_refuses_a_next_link_to_another_host():
    body = {"next": "https://elsewhere.example/api/v1/alert_groups/?page=2", "results": []}
    t = FakeTransport([("/api/v1/alert_groups/", body)])
    with pytest.raises(SourceError, match="outside"):
        ingest_grafana_oncall({}, T0, END, client=GrafanaOnCallClient(BASE, "tok", transport=t))


# ---- incident.io ----------------------------------------------------------------------------
def _inc(i, minutes, **kw):
    return {
        "id": f"01H{i}",
        "reference": f"INC-{i}",
        "name": f"incident {i}",
        "created_at": iso(at(minutes + 5)),
        "mode": "standard",
        "incident_status": {"category": "closed"},
        "incident_timestamp_values": [
            {
                "incident_timestamp": {"name": "Impact started"},
                "value": {"value": iso(at(minutes))},
            },
            {
                "incident_timestamp": {"name": "Resolved at"},
                "value": {"value": iso(at(minutes + 60))},
            },
        ],
        "custom_field_entries": [
            {
                "custom_field": {"name": "Affected services"},
                "values": [{"value_catalog_entry": {"name": "checkout"}}],
            },
            {
                "custom_field": {"name": "Teams"},
                "values": [{"value_option": {"value": "payments"}}],
            },
        ],
        **kw,
    }


def test_incident_io_incidents_with_cursor_pages_and_skips():
    page1 = {
        "incidents": [_inc(1, 100), _inc(2, 200, mode="test")],
        "pagination_meta": {"after": "01H2", "page_size": 250},
    }
    page2 = {
        "incidents": [_inc(3, 300, incident_status={"category": "declined"}), _inc(4, 400)],
        "pagination_meta": {"page_size": 250},
    }
    t = FakeTransport([("after=01H2", page2), ("/v2/incidents", page1)])
    incs = ingest_incident_io({}, T0, END, client=IncidentIoClient("k", transport=t))
    assert [i.incident_id for i in incs] == ["INC-1", "INC-4"]
    i = incs[0]
    assert (i.start, i.end, i.service, i.team) == (at(100), at(160), "checkout", "payments")
    assert i.detected == at(105) and i.source == "incident_io"  # no "Reported at": created_at
    q = _q(t.calls[0][0])
    assert q["created_at[gte]"] == ["2026-10-02"] and q["page_size"] == ["250"]
    assert t.calls[0][1]["Authorization"] == "Bearer k"


# ---- ingest ---------------------------------------------------------------------------------
def test_run_ingest_counts_opsgenie_as_a_paging_source(tmp_path):
    from aqa.analyze import analyze

    t = FakeTransport([("/v2/teams", {"data": []}), ("/v2/alerts", {"data": [_og_alert(1, 10)]})])
    cfg = make_config({"sources": {"opsgenie": {}}})
    with Store(tmp_path / "a.duckdb") as store:
        s = run_ingest(cfg, store, T0, END, opsgenie=OpsgenieClient("k", transport=t))
        ds = store.load()
    assert s.sources == ["opsgenie"] and s.counts["pages"] == 1
    assert ds.pages[0].source == "opsgenie"
    assert analyze(ds, cfg).paging_connected
