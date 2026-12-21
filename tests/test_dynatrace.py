"""The Dynatrace source, from the scrubbed responses in tests/fixtures/dynatrace/."""

import copy
import json
from datetime import timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from conftest import T0, FakeTransport, make_config

from aqa.config import ConfigError, load_config
from aqa.ingest import run_ingest
from aqa.ingest.dynatrace import (
    DETECTOR_SCHEMA,
    SETTINGS_OBJECTS,
    DynatraceClient,
    base_url,
    detector_rule,
    read_detectors,
)
from aqa.ingest.http import SourceError
from aqa.store import Store
from aqa.timeutil import UTC

FIXTURES = Path(__file__).parent / "fixtures" / "dynatrace"
END = T0 + timedelta(days=7)
BASE = "https://abc12345.apps.dynatrace.com"


def fixture(rel: str):
    return json.loads((FIXTURES / rel).read_text())


def _q(url):
    return parse_qs(urlparse(url).query)


def _client(routes):
    transport = FakeTransport(routes)
    return DynatraceClient(BASE, "token-for-tests", transport=transport), transport


DETECTORS = fixture("platform/settings_davis_anomaly_detectors.json")


# ---- definitions (AQA-219) ------------------------------------------------------------------
def test_detectors_from_the_captured_response():
    client, transport = _client([(SETTINGS_OBJECTS, DETECTORS)])
    rules = read_detectors({}, client=client)
    assert len(rules) == 1
    r = rules[0]
    assert r.rule == "tvt seed: checkout errors high"
    assert r.source == "dynatrace" and r.schema_id == DETECTOR_SCHEMA
    assert r.object_id == DETECTORS["items"][0]["objectId"]
    assert r.enabled is True
    assert r.query == "timeseries sum(tvt.seed.checkout.errors), by: {region}"
    assert r.query_language == "dql"
    assert r.analyzer.endswith("StaticThresholdAnomalyDetectionAnalyzer")
    assert r.threshold == 1000.0 and r.condition == "ABOVE"
    assert (r.violating_samples, r.sliding_window, r.dealerting_samples) == (3, 5, 5)
    assert r.alert_on_missing_data is False
    assert "query" not in r.inputs and r.inputs["threshold"] == "1000"
    # The tenant returned no owner. The author is kept as the author, never as an owner.
    assert r.owner == "" and r.author == "user-1@example.com"
    assert r.event_name == "tvt seed: checkout errors high" and r.event_type == "CUSTOM_ALERT"
    assert r.created is not None and r.created.tzinfo == UTC and r.created.year == 2026

    url, headers = transport.calls[0]
    assert url.startswith(BASE + SETTINGS_OBJECTS + "?")
    q = _q(url)
    assert q["schemaIds"] == [DETECTOR_SCHEMA] and q["pageSize"] == ["500"]
    assert "owner" in q["fields"][0] and "value" in q["fields"][0]
    assert headers["Authorization"] == "Bearer token-for-tests"
    assert headers["X-Source"] == "aqa"


def _detector(
    i,
    analyzer="dt.statistics.ui.anomaly_detection.AutoAdaptiveAnomalyDetectionAnalyzer",
    inputs=None,
    **value,
):
    item = copy.deepcopy(DETECTORS["items"][0])
    item["objectId"] = f"object-{i}"
    item["value"]["title"] = f"detector {i:03d}"
    item["value"]["analyzer"] = {
        "name": analyzer,
        "input": [{"key": k, "value": v} for k, v in (inputs or {}).items()],
    }
    item["value"].update(value)
    return item


def test_detector_without_a_threshold_keeps_its_query_and_inputs():
    """An analyzer aqa has not seen (hand-written, unverified shape): nothing is guessed."""
    item = _detector(
        1,
        inputs={
            "query": "timeseries avg(dt.host.cpu.usage)",
            "numberOfSignalFluctuations": "1.5",
            "alertCondition": "ABOVE",
            "violatingSamples": "three",
        },
        enabled=False,
    )
    item["owner"] = {"type": "group", "id": "group-payments"}
    r = detector_rule(item)
    assert r.threshold is None and r.violating_samples is None
    assert r.query == "timeseries avg(dt.host.cpu.usage)" and r.enabled is False
    assert r.inputs == {
        "alertCondition": "ABOVE",
        "numberOfSignalFluctuations": "1.5",
        "violatingSamples": "three",
    }
    assert r.owner == "group-payments"


def test_detectors_follow_the_page_key_and_sort_by_name():
    items = [_detector(i, inputs={"query": "timeseries avg(x)"}) for i in (3, 1, 2)]

    def page(url):
        q = _q(url)
        if "nextPageKey" in q:
            assert set(q) == {"nextPageKey"}  # the API refuses other parameters with a key
            return {"items": items[2:], "totalCount": 3, "pageSize": 2}
        return {"items": items[:2], "totalCount": 3, "pageSize": 2, "nextPageKey": "k2"}

    client, transport = _client([(SETTINGS_OBJECTS, page)])
    rules = read_detectors({}, client=client)
    assert [r.rule for r in rules] == ["detector 001", "detector 002", "detector 003"]
    assert len(transport.calls) == 2


def test_detector_count_mismatch_fails_the_read():
    body = {"items": DETECTORS["items"], "totalCount": 2, "pageSize": 500}
    client, _ = _client([(SETTINGS_OBJECTS, body)])
    with pytest.raises(SourceError, match="read 1 anomaly detectors but the tenant reports 2"):
        read_detectors({}, client=client)


@pytest.mark.parametrize("body", [{"error": {"code": 500}}, [], {"items": None}])
def test_detector_response_without_items_fails(body):
    client, _ = _client([(SETTINGS_OBJECTS, body)])
    with pytest.raises(SourceError, match="no items list"):
        read_detectors({}, client=client)


def test_detector_without_a_title_fails():
    item = copy.deepcopy(DETECTORS["items"][0])
    item["value"]["title"] = " "
    with pytest.raises(SourceError, match="without an objectId or a title"):
        detector_rule(item)


def test_missing_scope_fails_the_run_and_names_no_token():
    denied = (403, b'{"error":{"code":403,"message":"OAuth token is missing required scope."}}')
    client, _ = _client([(SETTINGS_OBJECTS, denied)])
    with pytest.raises(SourceError) as exc:
        read_detectors({}, client=client)
    assert "HTTP 403" in str(exc.value) and "token-for-tests" not in str(exc.value)


def test_base_url_and_credentials_come_from_the_environment(monkeypatch):
    monkeypatch.delenv("DT_ENVIRONMENT", raising=False)
    monkeypatch.delenv("DT_PLATFORM_TOKEN", raising=False)
    with pytest.raises(SourceError, match="DT_ENVIRONMENT"):
        base_url({})
    assert base_url({"environment": "abc12345"}) == BASE
    monkeypatch.setenv("MY_DT_ENV", "xyz00001")
    assert base_url({"environment_env": "MY_DT_ENV"}) == "https://xyz00001.apps.dynatrace.com"
    with pytest.raises(SourceError, match="bare ID"):
        base_url({"environment": "https://abc12345.apps.dynatrace.com"})
    with pytest.raises(SourceError, match="https://"):
        base_url({"url": "http://proxy.internal"})
    assert base_url({"url": "https://dt-proxy.example.com/"}) == "https://dt-proxy.example.com"
    with pytest.raises(SourceError, match="DT_PLATFORM_TOKEN is not set"):
        DynatraceClient.from_config({"environment": "abc12345"})
    monkeypatch.setenv("DT_PLATFORM_TOKEN", "t")
    assert DynatraceClient.from_config({"environment": "abc12345"}).http.base_url == BASE


def test_ingest_stores_detectors_and_loads_them_back(tmp_path):
    client, _ = _client([(SETTINGS_OBJECTS, DETECTORS)])
    cfg = make_config({"sources": {"dynatrace": {"environment": "abc12345"}}})
    with Store(tmp_path / "a.duckdb") as store:
        summary = run_ingest(cfg, store, T0, END, dynatrace=client)
        ds = store.load()
        assert summary.sources == ["dynatrace_detectors"]
        assert summary.counts["remote_rules"] == 1
        assert ds.remote_rules == read_detectors({}, client=client)
        # A second ingest replaces the first: no duplicates.
        run_ingest(cfg, store, T0, END, dynatrace=client)
        assert len(store.load().remote_rules) == 1


def test_ingest_fails_whole_when_dynatrace_fails(tmp_path):
    client, _ = _client([(SETTINGS_OBJECTS, (503, b"unavailable"))])
    client.http.sleep = lambda s: None
    cfg = make_config({"sources": {"dynatrace": {"environment": "abc12345"}}})
    with Store(tmp_path / "a.duckdb") as store:
        with pytest.raises(SourceError):
            run_ingest(cfg, store, T0, END, dynatrace=client)
        with pytest.raises(ValueError, match="no ingest found"):
            store.load()


def test_config_knows_the_dynatrace_source(tmp_path):
    path = tmp_path / "aqa.yaml"
    path.write_text("sources:\n  dynatrace:\n    environment: abc12345\n")
    assert load_config(path).get("sources", "dynatrace", "environment") == "abc12345"
    path.write_text("sources:\n  dynatrase: {}\n")
    with pytest.raises(ConfigError, match="unknown source"):
        load_config(path)
