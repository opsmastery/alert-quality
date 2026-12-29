"""The Dynatrace source, from the scrubbed responses in tests/fixtures/dynatrace/."""

import copy
import dataclasses
import json
import re
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from conftest import T0, FakeTransport, make_config

from aqa.config import ConfigError, load_config
from aqa.ingest import run_ingest
from aqa.ingest.dynatrace import (
    DETECTOR_SCHEMA,
    EVENTS_QUERY,
    PROBLEMS_QUERY,
    QUERY_EXECUTE,
    QUERY_POLL,
    SEEN_SETTINGS_SCHEMAS,
    SETTINGS_OBJECTS,
    DynatraceClient,
    _entities,
    base_url,
    detector_rule,
    event_detectors,
    event_settings,
    problem_firing,
    read_detectors,
    read_problems,
)
from aqa.ingest.http import SourceError
from aqa.models import Firing, Page
from aqa.pipeline import run
from aqa.report import render_html
from aqa.store import Dataset, Store
from aqa.timeutil import UTC

FIXTURES = Path(__file__).parent / "fixtures" / "dynatrace"
END = T0 + timedelta(days=7)
BASE = "https://abc12345.apps.dynatrace.com"


def fixture(rel: str):
    return json.loads((FIXTURES / rel).read_text())


def _q(url):
    return parse_qs(urlparse(url).query)


class DtTransport(FakeTransport):
    """FakeTransport that also takes a POST body, and records method and body per call."""

    def __init__(self, routes):
        super().__init__(routes)
        self.requests: list[tuple[str, str, dict | None]] = []

    def __call__(self, url, headers, timeout, body=None):
        payload = json.loads(body) if body is not None else None
        self.requests.append(("GET" if body is None else "POST", urlparse(url).path, payload))
        for prefix, handler in self.routes:
            if prefix in url:
                result = handler(url, payload) if callable(handler) else handler
                self.calls.append((url, headers))
                if isinstance(result, tuple):
                    return result
                return 200, json.dumps(result).encode()
        return 404, b"not found"


def _client(routes):
    routes = [
        (prefix, (lambda url, payload, h=handler: h(url)) if callable(handler) else handler)
        for prefix, handler in routes
    ]
    transport = DtTransport(routes)
    client = DynatraceClient(BASE, "token-for-tests", transport=transport, sleep=lambda s: None)
    return client, transport


def _query_client(answer, extra=()):
    """A client whose ``query:execute`` is answered by ``answer(payload)``."""
    transport = DtTransport([(QUERY_EXECUTE, lambda url, payload: answer(payload)), *extra])
    client = DynatraceClient(BASE, "token-for-tests", transport=transport, sleep=lambda s: None)
    return client, transport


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


def test_a_captured_built_in_event_names_its_host_and_no_detector():
    """Real records: two CPU Saturation warnings from OneAgent on Dec 28, 2026. They opened no
    problem, so they prove the entity field of a built-in event, not a built-in problem."""
    records = fixture("query/davis_events_builtin_warning_result.json")["result"]["records"]
    assert len(records) == 2
    for record in records:
        assert _entities(record) == [
            {"id": "HOST-0000000000000001", "type": "HOST", "name": "host-1"}
        ]
    # No settings object raised them: they tie no problem to a detector.
    assert event_detectors(records) == {}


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
    client, _ = _client(
        [
            (SETTINGS_OBJECTS, DETECTORS),
            (QUERY_EXECUTE, fixture("query/davis_problems_result.json")),
        ]
    )
    cfg = make_config({"sources": {"dynatrace": {"environment": "abc12345"}}})
    with Store(tmp_path / "a.duckdb") as store:
        summary = run_ingest(cfg, store, T0, END, dynatrace=client)
        ds = store.load()
        assert summary.sources == ["dynatrace_detectors", "dynatrace_problems"]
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


# ---- problems (AQA-220) ---------------------------------------------------------------------
# Hand-written records for what no capture shows yet: severity, a service entity, a duplicate
# and built-in detection with no settings object behind it. An active problem, one under
# maintenance (AQA-230) and a muted one (AQA-233) are tested on captured records further down.
# See tests/fixtures/dynatrace/unverified/README.md.
PROBLEMS = fixture("unverified/davis_problems_result.json")
EVENTS = fixture("unverified/davis_events_result.json")
EMPTY = fixture("query/davis_problems_result.json")  # captured: a real answer with no records
SEED = "tvt seed: checkout errors high"


def _by_table(payload):
    return PROBLEMS if "dt.davis.problems" in payload["query"] else EVENTS


def _rules():
    client, _ = _client([(SETTINGS_OBJECTS, DETECTORS)])
    return read_detectors({}, client=client)


def test_problems_become_firings_tied_to_their_detector():
    client, transport = _query_client(_by_table)
    firings = read_problems({}, T0, END, _rules(), client=client)
    assert [(f.rule, f.labels["problem"]) for f in firings] == [
        (SEED, "P-261101"),
        (SEED, "P-261102"),
        ("Response time degradation", "P-261103"),
        ("CPU saturation", "P-261105"),
        ("Response time degradation", "P-261107"),
    ]  # P-261104 is a duplicate merged into another problem
    assert all(f.source == "dynatrace" for f in firings)

    first = firings[0]
    assert first.start == T0 + timedelta(days=1, hours=10)
    assert first.end == first.start + timedelta(minutes=12)
    assert first.labels["detector_link"] == "event"
    assert first.labels["dynatrace_object_id"] == DETECTORS["items"][0]["objectId"]
    assert first.labels["category"] == "CUSTOM_ALERT" and first.severity == ""
    assert "entity" not in first.labels  # a detector on a split timeseries names no entity
    # The same detector with no entity is one instance: flapping is counted across problems.
    assert firings[1].fingerprint == first.fingerprint

    slow = firings[2]
    assert slow.labels["detector_link"] == "none" and "dynatrace_object_id" not in slow.labels
    assert slow.labels["detection_class"] == "authorless"
    assert "detection_class" not in first.labels
    assert slow.severity == "3" and slow.service == "checkout"
    assert slow.labels["entity"] == "SERVICE-0000000000000001"
    assert slow.labels["entity_type"] == "SERVICE"
    assert slow.fingerprint == firings[4].fingerprint != first.fingerprint

    cpu = firings[3]
    assert cpu.labels["entity"] == "HOST-0000000000000001"  # from the deprecated ID list
    assert cpu.labels["entity_type"] == "dt.entity.host"
    assert cpu.labels["muted"] == "true"
    # Every other record carries NOT_MUTED, as a real one does: only the muted one is labelled.
    assert [f.labels["problem"] for f in firings if "muted" in f.labels] == ["P-261105"]

    # Read only: two POSTs, both to query:execute, each with a time frame and both limits.
    assert [(m, p) for m, p, _ in transport.requests] == [("POST", QUERY_EXECUTE)] * 2
    for (_, _, payload), dql in zip(
        transport.requests, (PROBLEMS_QUERY, EVENTS_QUERY), strict=True
    ):
        assert payload["query"] == f"{dql} | limit 1000"
        assert payload["defaultTimeframeStart"] == "2026-11-01T00:00:00Z"
        assert payload["defaultTimeframeEnd"] == "2026-11-08T00:00:00Z"
        assert payload["maxResultRecords"] == 1000 and payload["defaultScanLimitGbytes"] == 1
    _, headers = transport.calls[0]
    assert headers["dt-client-context"] == "aqa" and headers["X-Source"] == "aqa"
    assert headers["Content-Type"] == "application/json"
    assert client.log.queries == 2 and client.log.scanned_bytes == 0


CAPTURED_PROBLEMS = fixture("query/davis_problems_closed_result.json")
CAPTURED_EVENTS = fixture("query/davis_events_closed_result.json")


def test_a_captured_problem_becomes_a_firing_tied_to_its_detector():
    """A real record: the seeded detector raised one problem on Dec 24, 2026, and it closed."""

    def answer(payload):
        return CAPTURED_PROBLEMS if "dt.davis.problems" in payload["query"] else CAPTURED_EVENTS

    client, transport = _query_client(answer)
    start = datetime(2026, 12, 24, tzinfo=UTC)
    firings = read_problems({}, start, start + timedelta(days=1), _rules(), client=client)

    assert len(firings) == 1
    firing = firings[0]
    assert firing.rule == SEED and firing.source == "dynatrace"
    assert firing.labels["problem"] == "P-2612241"
    assert firing.start == datetime(2026, 12, 24, 21, 23, tzinfo=UTC)
    assert firing.end == datetime(2026, 12, 24, 21, 36, tzinfo=UTC)
    # The link the docs promised: problem -> dt.davis.event_ids -> the event's settings object.
    assert firing.labels["detector_link"] == "event"
    assert firing.labels["dynatrace_object_id"] == DETECTORS["items"][0]["objectId"]
    assert firing.labels["category"] == "CUSTOM_ALERT" and firing.severity == ""
    assert "entity" not in firing.labels and "detection_class" not in firing.labels
    # Nobody muted it, and the record says so with a value: the field is not absent.
    record = CAPTURED_PROBLEMS["result"]["records"][0]
    assert record["dt.davis.mute.status"] == "NOT_MUTED"
    assert record["maintenance.is_under_maintenance"] is False
    assert record["dt.davis.is_duplicate"] is False
    assert "muted" not in firing.labels and "maintenance" not in firing.labels
    assert [(m, p) for m, p, _ in transport.requests] == [("POST", QUERY_EXECUTE)] * 2
    # Not free of scanning once a problem exists: the capture scanned 36,201 bytes a query.
    assert client.log.queries == 2 and client.log.scanned_bytes == 72402


# ---- a problem OneAgent raised, captured in three states (AQA-230) ---------------------------
# Dec 29, 2026: an OS services monitoring policy on the monitored host caught a failed systemd
# unit. Read while a maintenance window was on, then with a problem open, then closed.
OS_POLICY_SCHEMA = "builtin:os-services-monitoring"
UNDESIRABLE = "Service is in an undesirable state"
DEC_22 = datetime(2026, 12, 22, tzinfo=UTC)


def _captured(state, rules=None):
    problems = fixture(f"query/davis_problems_builtin_{state}_result.json")
    events = fixture(f"query/davis_events_builtin_{state}_result.json")

    def answer(payload):
        return problems if "dt.davis.problems" in payload["query"] else events

    client, _ = _query_client(answer)
    rules = _rules() if rules is None else rules
    firings = read_problems({}, DEC_22, DEC_22 + timedelta(days=8), rules, client=client)
    return {f.labels["problem"]: f for f in firings}, problems["result"]["records"], client


def test_a_captured_oneagent_problem_is_read_while_active():
    firings, records, _ = _captured("active")
    assert list(firings) == ["P-2612241", "P-2612281", "P-2612291", "P-2612292"]
    assert firings["P-2612241"].rule == SEED  # the custom alert is still tied to its detector

    record = records[-1]
    assert record["event.status"] == "ACTIVE" and "event.end" not in record
    active = firings["P-2612292"]
    assert active.rule == UNDESIRABLE and active.end is None
    assert active.start == datetime(2026, 12, 29, 15, 12, 40, 85000, tzinfo=UTC)
    assert active.labels["category"] == "AVAILABILITY"

    # Affected entity: the current field, a list of id, type and name. No deprecated ID list.
    assert record["smartscape.affected_entities"] == [
        {"id": "OS_SERVICE-0000000000000001", "type": "OS_SERVICE", "name": "aqa-davis-test"}
    ]
    assert "affected_entity_ids" not in record
    assert active.labels["entity"] == "OS_SERVICE-0000000000000001"
    assert active.labels["entity_type"] == "OS_SERVICE"
    assert "service" not in active.labels and "entities" not in active.labels
    # The host is a related entity, not an affected one, and is not taken as the entity.
    assert record["smartscape.related_entities"][0]["type"] == "HOST"

    # Severity and root cause: this problem carries neither field, and none is made up.
    assert "event.severity" not in record and "root_cause_entity_id" not in record
    assert active.severity == "" and active.labels["severity"] == ""
    assert not [k for k in active.labels if "root_cause" in k]

    # Mute status: nobody muted it, and the record says NOT_MUTED.
    assert record["dt.davis.mute.status"] == "NOT_MUTED"
    assert "muted" not in active.labels and "maintenance" not in active.labels
    assert record["dt.davis.is_duplicate"] is False


def test_a_captured_oneagent_problem_names_the_policy_that_raised_it():
    """A settings object raised it, of a schema aqa does not read: a person wrote that policy."""
    firings, records, _ = _captured("active")
    events = fixture("query/davis_events_builtin_active_result.json")["result"]["records"]
    (event_id,) = records[-1]["dt.davis.event_ids"]
    object_id, schema = event_settings(events)[event_id]
    assert schema == OS_POLICY_SCHEMA and event_id not in event_detectors(events)

    for problem in ("P-2612281", "P-2612291", "P-2612292"):
        labels = firings[problem].labels
        assert labels["detector_link"] == "settings"
        assert labels["dynatrace_settings_object_id"] == object_id
        assert labels["dynatrace_settings_schema"] == OS_POLICY_SCHEMA
        assert "detection_class" not in labels  # not authorless: the policy has an author
        assert "dynatrace_object_id" not in labels  # and not a detector that was deleted
    # One policy on one entity is one instance, whatever the problem.
    assert len({firings[p].fingerprint for p in ("P-2612281", "P-2612291", "P-2612292")}) == 1
    assert firings["P-2612241"].labels["detector_link"] == "event"


def test_a_captured_oneagent_problem_is_read_closed_and_the_scan_is_counted():
    firings, records, client = _captured("closed")
    record = records[-1]
    assert record["event.status"] == "CLOSED" and record["event.status_transition"] == "RESOLVED"
    closed = firings["P-2612292"]
    assert closed.end == datetime(2026, 12, 29, 15, 15, 42, 970000, tzinfo=UTC)
    assert closed.end - closed.start == timedelta(seconds=182, microseconds=885000)
    assert record["resolved_problem_duration"] == "182885000000"  # nanoseconds, as text
    assert "muted" not in closed.labels and "maintenance" not in closed.labels
    # The same problem, active and closed, is the same instance.
    assert closed.fingerprint == _captured("active")[0]["P-2612292"].fingerprint
    assert client.log.queries == 2 and client.log.scanned_bytes == 350008 + 460706


def test_a_maintenance_window_flags_a_captured_problem_and_does_not_mute_it():
    """The window was "detect problems and don't alert". It set the flag and left the mute status."""
    for state in ("suppressed", "active", "closed"):
        firings, records, _ = _captured(state)
        record = next(r for r in records if r["display_id"] == "P-2612281")
        assert record["maintenance.is_under_maintenance"] is True
        assert len(record["dt.maintenance_window_ids"]) == 1
        assert record["dt.davis.mute.status"] == "NOT_MUTED"
        assert firings["P-2612281"].labels["maintenance"] == "true"
        assert "muted" not in firings["P-2612281"].labels
        assert [p for p, f in firings.items() if "maintenance" in f.labels] == ["P-2612281"]
        assert not any(r["dt.davis.mute.status"] == "MUTED" for r in records)  # still unseen


def test_events_under_a_maintenance_window_open_no_problem_until_it_ends():
    firings, records, _ = _captured("suppressed")
    assert list(firings) == ["P-2612241", "P-2612281"]
    events = fixture("query/davis_events_builtin_suppressed_result.json")["result"]["records"]
    held = [e for e in events if e.get("dt.davis.is_problem_suppressed")]
    assert len(held) == 5 and {e["dt.settings.schema_id"] for e in held} == {OS_POLICY_SCHEMA}
    assert all(e["maintenance.is_under_maintenance"] is True for e in held)
    assert all(e["dt.davis.mute.status"] == "NOT_MUTED" for e in held)
    # Four fired after the window began. None of them is behind a problem while it is on.
    listed = {i for r in records for i in r["dt.davis.event_ids"]}
    waiting = [e for e in held if e["event.id"] not in listed]
    assert len(waiting) == 4 and waiting[-1]["event.status"] == "ACTIVE"

    # Once the window ended, the event that was still active opened a problem.
    after = fixture("query/davis_problems_builtin_active_result.json")["result"]["records"]
    late = next(r for r in after if r["display_id"] == "P-2612291")
    assert late["dt.davis.event_ids"] == [waiting[-1]["event.id"]]
    assert late["event.start"] == waiting[-1]["event.start"]
    assert late["maintenance.is_under_maintenance"] is False


def test_a_policy_raised_problem_is_noise_only_and_not_authorless():
    firings, _, _ = _captured("closed")
    ds = Dataset(
        DEC_22,
        DEC_22 + timedelta(days=8),
        ["dynatrace_detectors", "dynatrace_problems"],
        firings=list(firings.values()),
        remote_rules=_rules(),
    )
    report = run(ds, make_config())
    assert report["authorless_detection"] == [] and report["summary"]["authorless_rules"] == 0
    listed = {n["rule"]: n for n in report["noise_only"]}
    assert OS_POLICY_SCHEMA in listed[UNDESIRABLE]["reason"]
    assert "does not read" in listed[UNDESIRABLE]["reason"]
    assert listed[UNDESIRABLE]["definition"] is None and listed[UNDESIRABLE]["firings"] == 3


# ---- a problem closed by hand, captured (AQA-233) --------------------------------------------
# Dec 29, 2026: the test unit was failed again and the problem closed in the Problems app.
def _closed_by_hand(state):
    problems = fixture(f"query/davis_problems_{state}_result.json")
    events = fixture(f"query/davis_events_{state}_result.json")

    def answer(payload):
        return problems if "dt.davis.problems" in payload["query"] else events

    client, _ = _query_client(answer)
    firings = read_problems({}, DEC_22, DEC_22 + timedelta(days=8), _rules(), client=client)
    by_problem = {f.labels["problem"]: f for f in firings}
    return by_problem, problems["result"]["records"], events["result"]["records"]


@pytest.mark.parametrize("state", ["manual_close", "manual_close_settled"])
def test_a_problem_closed_by_hand_is_muted_on_a_captured_record(state):
    """The first MUTED seen on a tenant. A manual close sets it, and names who closed it."""
    firings, records, _ = _closed_by_hand(state)
    assert list(firings) == ["P-2612241", "P-2612281", "P-2612291", "P-2612292", "P-2612293"]
    record = records[-1]
    assert record["display_id"] == "P-2612293" and record["event.status"] == "CLOSED"
    assert record["dt.davis.mute.status"] == "MUTED"
    assert record["dt.davis.mute.user"] == "user-1@example.com"  # scrubbed

    closed = firings["P-2612293"]
    assert closed.labels["muted"] == "true" and "maintenance" not in closed.labels
    assert closed.start == datetime(2026, 12, 29, 16, 25, 0, 123000, tzinfo=UTC)
    # The end is when it was closed by hand, not when the unit recovered.
    assert closed.end == datetime(2026, 12, 29, 16, 28, 17, 263552, tzinfo=UTC)
    # Who closed it stays out of the firing: aqa keeps no user name from a problem.
    assert not [v for v in closed.labels.values() if "@" in v]
    # Still the policy's problem, the same instance as the ones nobody closed by hand.
    assert closed.labels["detector_link"] == "settings"
    assert closed.fingerprint == firings["P-2612292"].fingerprint
    # Only the problem closed by hand is muted.
    assert [p for p, f in firings.items() if "muted" in f.labels] == ["P-2612293"]
    # Still unseen on this tenant.
    assert not any(r["dt.davis.is_duplicate"] for r in records)
    assert not any("event.severity" in r or "root_cause_entity_id" in r for r in records)


def test_a_manual_close_ends_the_problem_while_its_event_is_still_active():
    _, records, events = _closed_by_hand("manual_close")
    (event_id,) = records[-1]["dt.davis.event_ids"]
    event = next(e for e in events if e["event.id"] == event_id)
    # Read two minutes after the close, with the unit still failed.
    assert event["event.status"] == "ACTIVE" and "event.end" not in event
    assert event["dt.davis.mute.status"] == "NOT_MUTED"  # the mute is on the problem only
    # The Problems app wrote two events of its own. Neither opens a problem or names a setting.
    app = [e for e in events if e["event.provider"] == "PROBLEM_APP"]
    assert [e["event.type"] for e in app] == ["PROBLEM_UPDATE", "CUSTOM_ANNOTATION"]
    update, note = app
    assert update["problem.id"] == "P-2612293" and update["problem.status"] == "CLOSED"
    assert "event.start" not in update and "event.status" not in update
    assert note["annotation.problem_ids"] == ["P-2612293"]
    assert note["annotation.source"] == "Manual problem close"
    assert not event_detectors(app) and not event_settings(app)
    listed = {i for r in records for i in r["dt.davis.event_ids"]}
    assert not listed & {e["event.id"] for e in app}

    # After the unit was reset the event closed, and no new problem had opened for it.
    _, settled, later = _closed_by_hand("manual_close_settled")
    assert [r["display_id"] for r in settled] == [r["display_id"] for r in records]
    after = next(e for e in later if e["event.id"] == event_id)
    assert after["event.status"] == "CLOSED" and after["event.status_transition"] == "RECOVERED"


def test_the_settings_link_wins_over_a_detector_with_the_same_event_name():
    """A detector may set the event name a policy's problem has. The event says who raised it."""
    namesake = dataclasses.replace(_rules()[0], event_name=UNDESIRABLE)
    firings, _, _ = _captured("active", rules=[namesake])
    for problem in ("P-2612281", "P-2612291", "P-2612292"):
        f = firings[problem]
        assert f.rule == UNDESIRABLE and f.labels["detector_link"] == "settings"
        assert f.labels["dynatrace_settings_schema"] == OS_POLICY_SCHEMA
        assert "dynatrace_object_id" not in f.labels  # not tied to the namesake detector
    # The same fingerprint as with no namesake on the tenant.
    assert firings["P-2612292"].fingerprint == _captured("active")[0]["P-2612292"].fingerprint
    assert firings["P-2612241"].labels["detector_link"] == "event"  # the custom alert, as before


def _report_on(firings):
    ds = Dataset(
        DEC_22,
        DEC_22 + timedelta(days=8),
        ["dynatrace_detectors", "dynatrace_problems"],
        firings=firings,
        remote_rules=_rules(),
    )
    return run(ds, make_config())


def test_a_schema_no_capture_shows_is_named_as_unseen_in_the_reason():
    """Hand-written: no tenant has shown a problem from a schema other than the OS services one."""
    assert frozenset({OS_POLICY_SCHEMA}) == SEEN_SETTINGS_SCHEMAS
    record = {
        "event.id": "P-1",
        "event.name": "Disk nearly full",
        "event.status": "ACTIVE",
        "event.start": "2026-12-23T10:00:00.000000000Z",
        "dt.davis.event_ids": ["ev-9"],
    }
    events = [
        {
            "event.id": "ev-9",
            "dt.settings.object_id": "other-object",
            "dt.settings.schema_id": "builtin:anomaly-detection.infrastructure-disks",
        }
    ]
    firing = problem_firing(record, {}, {}, {}, event_settings(events))
    assert firing.labels["detector_link"] == "settings"
    assert "detection_class" not in firing.labels
    listed = {n["rule"]: n for n in _report_on([firing])["noise_only"]}
    reason = listed["Disk nearly full"]["reason"]
    assert "builtin:anomaly-detection.infrastructure-disks" in reason
    assert "has not been checked against a problem from" in reason
    assert "assumes somebody configured the setting" in reason

    # The captured schema gets no such note.
    captured = list(_captured("closed")[0].values())
    seen = {n["rule"]: n for n in _report_on(captured)["noise_only"]}[UNDESIRABLE]["reason"]
    assert "has not been checked" not in seen and "built-in detection" not in seen


def test_a_name_shared_by_a_policy_and_built_in_detection_says_so():
    """One rule name, firings of two kinds: the built-in ones are listed apart from the rest."""
    captured = [f for f in _captured("closed")[0].values() if f.rule == UNDESIRABLE]
    assert len(captured) == 3
    record = {
        "event.id": "P-2",
        "event.name": UNDESIRABLE,
        "event.status": "ACTIVE",
        "event.start": "2026-12-29T16:00:00.000000000Z",
        "dt.davis.event_ids": [],
    }
    built_in = problem_firing(record, {}, {}, {})  # hand-written: nothing behind it
    assert built_in.labels["detection_class"] == "authorless"
    report = _report_on(captured + [built_in])
    # The authorless list counts the one firing with nothing behind it, not the policy's three.
    (listed,) = report["authorless_detection"]
    assert listed["rule"] == UNDESIRABLE and listed["owner"] is None
    assert listed["firings"] == 1 and listed["instances"] == 1 and listed["other_firings"] == 3
    # No paging source: each firing counts as a page, and nothing can judge it.
    assert listed["entities"] == [] and listed["pages"] == 1 and listed["actioned"] is None
    assert report["summary"]["authorless_rules"] == 1
    (finding,) = [f for f in report["findings"] if f["detector"] == "authorless_detection"]
    assert "1 firing(s) in the window" in finding["summary"]
    assert "3 more firing(s) under this name have a rule or a setting" in finding["summary"]
    # The rule as a whole is not authorless: the policy has an author.
    (rule,) = [r for r in report["rules"] if r["rule"] == UNDESIRABLE]
    assert rule["detection_class"] == "" and rule["firings"] == 4
    row = {n["rule"]: n for n in report["noise_only"]}[UNDESIRABLE]
    assert row["firings"] == 4 and OS_POLICY_SCHEMA in row["reason"]
    assert "No setting is behind 1 of its 4 firings" in row["reason"]
    assert "listed on their own under authorless detection" in row["reason"]
    html = render_html(report)
    assert "3 more firing(s) under this name" in html

    # A name with only built-in firings is listed as before, with nothing left out.
    alone = _report_on([built_in])["authorless_detection"][0]
    assert alone["firings"] == 1 and alone["other_firings"] == 0
    # And a name with only policy firings is not listed at all.
    assert _report_on(captured)["authorless_detection"] == []


@pytest.mark.parametrize(
    ("status", "muted"),
    [
        ("NOT_MUTED", False),  # captured: what a tenant returns for a problem nobody muted
        ("MUTED", True),  # from Dynatrace's docs: no muted problem has been captured
        ("muted", True),
        ("", False),
        (None, False),
        ("SOMETHING_ELSE", False),  # a status aqa does not know is not read as muted
    ],
)
def test_only_a_muted_status_marks_a_problem_muted(status, muted):
    """``dt.davis.mute.status`` is a status, not a flag: having a value proves nothing."""
    body = copy.deepcopy(CAPTURED_PROBLEMS)
    body["result"]["records"][0]["dt.davis.mute.status"] = status

    def answer(payload):
        return body if "dt.davis.problems" in payload["query"] else CAPTURED_EVENTS

    client, _ = _query_client(answer)
    start = datetime(2026, 12, 24, tzinfo=UTC)
    (firing,) = read_problems({}, start, start + timedelta(days=1), _rules(), client=client)
    assert firing.labels.get("muted") == ("true" if muted else None)


def test_no_problems_on_the_tenant_sends_one_query():
    """The captured answer: an empty result is a result, and the events read is skipped."""
    client, transport = _query_client(lambda payload: EMPTY)
    assert read_problems({}, T0, END, _rules(), client=client) == []
    assert len(transport.requests) == 1
    assert client.log.by_table == {"dt.davis.problems": 0}


def test_problem_falls_back_to_the_event_name_when_no_event_names_a_detector():
    def answer(payload):
        if "dt.davis.problems" in payload["query"]:
            return PROBLEMS
        return {**EVENTS, "result": {**EVENTS["result"], "records": []}}

    client, _ = _query_client(answer)
    firings = read_problems({}, T0, END, _rules(), client=client)
    seed = [f for f in firings if f.rule == SEED]
    assert len(seed) == 2 and {f.labels["detector_link"] for f in seed} == {"name"}
    # Two detectors that set the same event name: the name proves nothing, so no link.
    twin = _rules() + [detector_rule({**copy.deepcopy(DETECTORS["items"][0]), "objectId": "twin"})]
    firings = read_problems({}, T0, END, twin, client=client)
    assert {f.labels["detector_link"] for f in firings} == {"none"}


def test_problem_from_a_deleted_detector_keeps_the_object_id_and_no_rule():
    client, _ = _query_client(_by_table)
    firings = read_problems({}, T0, END, [], client=client)
    first = firings[0]
    assert first.rule == SEED and first.labels["detector_link"] == "none"
    assert "detection_class" not in first.labels  # a person wrote it, then deleted it
    assert first.labels["dynatrace_object_id"] == DETECTORS["items"][0]["objectId"]


def test_problems_outside_the_window_are_dropped():
    client, _ = _query_client(_by_table)
    start = T0 + timedelta(days=2, hours=12)  # after P-261101 and P-261102 closed
    firings = read_problems({}, start, start + timedelta(days=2), _rules(), client=client)
    assert [f.labels["problem"] for f in firings] == ["P-261103", "P-261105", "P-261107"]


def test_a_full_page_splits_the_window_and_drops_repeats():
    records = PROBLEMS["result"]["records"]
    spans = []

    def answer(payload):
        if "dt.davis.events" in payload["query"]:
            return {
                **EVENTS,
                "result": {**EVENTS["result"], "records": EVENTS["result"]["records"][:2]},
            }
        start, end = payload["defaultTimeframeStart"], payload["defaultTimeframeEnd"]
        spans.append((start, end))
        if (start, end) == ("2026-11-01T00:00:00Z", "2026-11-08T00:00:00Z"):
            page = records[:3]  # exactly the limit: there may be more
        elif start == "2026-11-01T00:00:00Z":
            page = records[:2]
        else:
            page = records[1:2]  # a problem updated on both sides of the split
        return {**PROBLEMS, "result": {**PROBLEMS["result"], "records": page}}

    client, _ = _query_client(answer)
    firings = read_problems({"record_limit": 3}, T0, END, _rules(), client=client)
    assert [f.labels["problem"] for f in firings] == ["P-261101", "P-261102"]
    assert spans == [
        ("2026-11-01T00:00:00Z", "2026-11-08T00:00:00Z"),
        ("2026-11-01T00:00:00Z", "2026-11-04T12:00:00Z"),
        ("2026-11-04T12:00:00Z", "2026-11-08T00:00:00Z"),
    ]


def test_a_minute_that_fills_the_page_fails():
    client, _ = _query_client(_by_table)
    with pytest.raises(SourceError, match="more than 6 records in one minute"):
        read_problems({"record_limit": 6}, T0, T0 + timedelta(minutes=1), _rules(), client=client)


def _with_grail(**grail):
    body = copy.deepcopy(PROBLEMS)
    body["result"]["metadata"]["grail"].update(grail)
    return body


def test_a_grail_notification_fails_the_read():
    note = {"severity": "WARNING", "notificationType": "SCAN_LIMIT_GBYTES", "message": "x"}
    client, _ = _query_client(lambda payload: _with_grail(notifications=[note]))
    with pytest.raises(SourceError, match="SCAN_LIMIT_GBYTES.*may be partial"):
        read_problems({}, T0, END, [], client=client)


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ({"state": "FAILED"}, "state FAILED"),
        ({"state": "RUNNING"}, "state RUNNING"),  # no request token to poll with
        ({"state": "SUCCEEDED", "result": {}}, "no records list"),
        ((403, b'{"error":{"code":403,"message":"missing permission"}}'), "HTTP 403"),
        ((302, b""), "HTTP 302"),
    ],
)
def test_anything_but_a_complete_answer_fails(body, message):
    client, _ = _query_client(lambda payload: body)
    with pytest.raises(SourceError, match=message) as exc:
        read_problems({}, T0, END, [], client=client)
    assert "token-for-tests" not in str(exc.value)


@pytest.mark.parametrize(
    "change",
    [
        {"event.id": None},
        {"event.start": None},
        {"event.name": ""},
        {"event.status": "CLOSED", "event.end": None},
    ],
)
def test_a_problem_missing_what_a_firing_needs_fails(change):
    body = copy.deepcopy(PROBLEMS)
    body["result"]["records"][0].update(change)
    client, _ = _query_client(lambda payload: body if "problems" in payload["query"] else EVENTS)
    with pytest.raises(SourceError, match="Dynatrace problem"):
        read_problems({}, T0, END, [], client=client)


def test_a_running_query_is_polled_until_it_finishes():
    polls = []

    def poll(url, payload):
        polls.append(_q(url))
        return {"state": "RUNNING", "requestToken": "tok"} if len(polls) < 2 else EMPTY

    running = {"state": "RUNNING", "progress": 10, "requestToken": "tok"}
    client, transport = _query_client(lambda payload: running, extra=[(QUERY_POLL, poll)])
    assert read_problems({}, T0, END, [], client=client) == []
    assert [m for m, _, _ in transport.requests] == ["POST", "GET", "GET"]
    assert polls[0]["request-token"] == ["tok"]


def test_ingest_stores_problems_and_reports_scanned_bytes(tmp_path):
    transport = DtTransport(
        [
            (SETTINGS_OBJECTS, lambda url, payload: DETECTORS),
            (
                QUERY_EXECUTE,
                lambda url, payload: (
                    _with_grail(scannedBytes=1200) if "problems" in payload["query"] else EVENTS
                ),
            ),
        ]
    )
    client = DynatraceClient(BASE, "token-for-tests", transport=transport, sleep=lambda s: None)
    cfg = make_config({"sources": {"dynatrace": {"environment": "abc12345"}}})
    with Store(tmp_path / "a.duckdb") as store:
        summary = run_ingest(cfg, store, T0, END, dynatrace=client)
        ds = store.load()
    assert summary.sources == ["dynatrace_detectors", "dynatrace_problems"]
    assert summary.counts["firings"] == 5 and summary.counts["dynatrace_queries"] == 2
    assert summary.counts["dynatrace_scanned_bytes"] == 1200
    assert len(ds.firings) == 5 and {f.source for f in ds.firings} == {"dynatrace"}
    assert ds.firings[0].labels["problem"] == "P-261101"


def test_problems_can_be_turned_off(tmp_path):
    client, transport = _client([(SETTINGS_OBJECTS, DETECTORS)])
    cfg = make_config({"sources": {"dynatrace": {"environment": "abc12345", "problems": False}}})
    with Store(tmp_path / "a.duckdb") as store:
        summary = run_ingest(cfg, store, T0, END, dynatrace=client)
    assert summary.sources == ["dynatrace_detectors"]
    assert all(method == "GET" for method, _, _ in transport.requests)


def test_the_only_post_path_in_the_source_is_query_execute():
    source = (Path(__file__).parent.parent / "src/aqa/ingest/dynatrace.py").read_text()
    assert source.count("post_json(") == 1 and "post_json(\n            QUERY_EXECUTE" in source


# ---- authorless detection (AQA-221) ---------------------------------------------------------
def _dataset(pages=(), sources=("dynatrace_detectors", "dynatrace_problems")):
    client, _ = _query_client(_by_table)
    firings = read_problems({}, T0, END, _rules(), client=client)
    return Dataset(
        T0, END, list(sources), firings=firings, pages=list(pages), remote_rules=_rules()
    )


def test_davis_built_in_problems_are_listed_as_authorless_with_no_owner():
    report = run(_dataset(), make_config())
    rows = report["authorless_detection"]
    assert [r["rule"] for r in rows] == ["Response time degradation", "CPU saturation"]
    slow, cpu = rows
    assert slow["owner"] is None and cpu["owner"] is None
    assert (slow["firings"], slow["pages"], slow["instances"]) == (2, 2, 1)
    assert slow["actioned"] is None and slow["actionable_rate"] is None  # nothing to judge with
    assert slow["sources"] == ["SLOWDOWN"] and slow["services"] == ["checkout"]
    assert slow["entities"] == ["SERVICE-0000000000000001"]
    assert cpu["entities"] == ["HOST-0000000000000001"] and cpu["firings"] == 1
    assert report["summary"]["authorless_rules"] == 2

    by_rule = {r["rule"]: r for r in report["rules"]}
    assert by_rule["Response time degradation"]["detection_class"] == "authorless"
    assert by_rule["Response time degradation"]["teams"] == []  # no invented team either
    assert by_rule[SEED]["detection_class"] == ""  # a person wrote this detector

    findings = [f for f in report["findings"] if f["detector"] == "authorless_detection"]
    assert [f["rule"] for f in findings] == ["CPU saturation", "Response time degradation"]
    assert all(f["change"] is None for f in findings)  # nothing to edit, nothing proposed
    assert "2 firing(s) on 1 entity(ies)" in findings[1]["summary"]
    assert "unknown" in findings[1]["summary"] and "no owner" in findings[1]["summary"]

    html = render_html(report)
    assert "<h2>Authorless detection</h2>" in html
    assert "<td class='dim'>none</td>" in html


def test_authorless_actioned_counts_come_from_pages():
    start = T0 + timedelta(days=2, hours=14)
    pages = [
        Page(
            "PD1",
            "Response time degradation",
            "Response time degradation",
            "checkout",
            "",
            start + timedelta(minutes=1),
            start + timedelta(minutes=3),
            start + timedelta(minutes=40),
            "high",
            notes=["rolled back the deploy"],
        ),
        Page(
            "PD2",
            "Response time degradation",
            "Response time degradation",
            "checkout",
            "",
            T0 + timedelta(days=4, hours=3, minutes=1),
            None,
            T0 + timedelta(days=4, hours=3, minutes=10),
            "high",
        ),
    ]
    ds = _dataset(pages, sources=("dynatrace_detectors", "dynatrace_problems", "pagerduty"))
    report = run(ds, make_config())
    slow = report["authorless_detection"][0]
    assert slow["rule"] == "Response time degradation"
    assert (slow["firings"], slow["pages"]) == (2, 2)
    assert slow["actioned"] is not None and slow["actionable_rate"] is not None
    assert slow["actioned"] == round(slow["actionable_rate"] * 2)
    assert slow["owner"] is None
    finding = next(
        f
        for f in report["findings"]
        if f["rule"] == slow["rule"] and f["detector"] == "authorless_detection"
    )
    assert f"{slow['actioned']} of 2 page(s) were actioned" in finding["summary"]


def test_no_authorless_section_without_authorless_alerts():
    ds = _dataset()
    ds.firings = [f for f in ds.firings if f.rule == SEED]
    report = run(ds, make_config())
    assert report["authorless_detection"] == [] and report["summary"]["authorless_rules"] == 0
    assert "Authorless detection" not in render_html(report)


# ---- shared evidence (AQA-222) --------------------------------------------------------------
def test_the_source_stays_at_two_reads(tmp_path):
    """Detector settings and problems, nothing else: aqa is not a second Dynatrace client.

    Usage evidence (who reads which signal, what it costs) is tvt's to collect. aqa takes it
    from tvt's export file when that exists, never from the tenant.
    """
    transport = DtTransport(
        [
            (SETTINGS_OBJECTS, lambda url, payload: DETECTORS),
            (QUERY_EXECUTE, lambda url, payload: _by_table(payload)),
        ]
    )
    client = DynatraceClient(BASE, "token-for-tests", transport=transport, sleep=lambda s: None)
    cfg = make_config({"sources": {"dynatrace": {"environment": "abc12345"}}})
    with Store(tmp_path / "a.duckdb") as store:
        run_ingest(cfg, store, T0, END, dynatrace=client)
    assert {(m, p) for m, p, _ in transport.requests} == {
        ("GET", SETTINGS_OBJECTS),
        ("POST", QUERY_EXECUTE),
    }
    tables = {
        payload["query"].split("|")[0].strip()
        for m, _, payload in transport.requests
        if m == "POST"
    }
    assert tables == {"fetch dt.davis.problems", "fetch dt.davis.events"}

    source = (Path(__file__).parent.parent / "src/aqa/ingest/dynatrace.py").read_text()
    paths = set(re.findall(r'"(/platform/[^"]+)"', source))
    assert paths == {SETTINGS_OBJECTS, QUERY_EXECUTE, QUERY_POLL}
    assert set(re.findall(r"fetch ([a-z_.]+)", source)) == {"dt.davis.problems", "dt.davis.events"}


# ---- honest limits (AQA-223) ----------------------------------------------------------------
def _short_firings(rule, n, offset_min=0, **labels):
    """``n`` firings two hours apart that each clear in two minutes: the self-resolving shape."""
    labels = {"alertname": rule, **labels}
    out = []
    for i in range(n):
        start = T0 + timedelta(hours=2 * i + 1, minutes=offset_min)
        out.append(
            Firing(rule, f"fp-{rule}", labels, start, start + timedelta(minutes=2), "dynatrace")
        )
    return out


def test_a_dql_detector_is_analysed_for_noise_only_and_gets_no_proposal():
    seed = _rules()[0]
    adaptive = detector_rule(
        _detector(
            7,
            inputs={
                "query": "timeseries avg(dt.host.cpu.usage)",
                "numberOfSignalFluctuations": "1",
            },
        )
    )
    firings = _short_firings(SEED, 8, dynatrace_object_id=seed.object_id)
    firings += _short_firings("PromRule", 8, offset_min=37, team="db")
    ds = Dataset(
        T0,
        END,
        ["dynatrace_detectors", "dynatrace_problems"],
        firings=firings,
        remote_rules=[seed, adaptive],
    )
    report = run(ds, make_config())

    by_rule = {r["rule"]: r for r in report["rules"]}
    assert by_rule[SEED]["analysis"] == "noise_only"
    assert by_rule[SEED]["definition"]["threshold"] == 1000.0
    assert by_rule[SEED]["definition"]["query"].startswith("timeseries sum(")
    assert by_rule[SEED]["definition"]["owner"] is None
    assert by_rule["PromRule"]["analysis"] == "full" and by_rule["PromRule"]["definition"] is None

    listed = {n["rule"]: n for n in report["noise_only"]}
    assert set(listed) == {SEED, "detector 007"}
    assert "defined in DQL" in listed[SEED]["reason"]
    assert "cannot fetch the data behind a DQL query" in listed[SEED]["reason"]
    assert "no backtest and no threshold proposal" in listed[SEED]["reason"]
    assert listed[SEED]["firings"] == 8
    # A detector that never fired is still listed, with what aqa could read of it.
    assert listed["detector 007"]["firings"] == 0
    assert "no fixed threshold" in listed["detector 007"]["reason"]
    assert report["summary"]["noise_only_rules"] == 2
    assert any("2 rule(s) analysed for noise only" in note for note in report["notes"])

    # The noise is still measured and reported: only the proposal is withheld.
    findings = [f for f in report["findings"] if f["rule"] == SEED]
    assert [f["detector"] for f in findings] == ["self_resolving"]
    assert findings[0]["change"] is None and findings[0]["backtest"] is None
    assert "Analysed for noise only: no change is proposed." in findings[0]["fix"]
    assert "cannot fetch the data behind a DQL query" in findings[0]["fix"]
    assert "Not backtested" not in findings[0]["fix"]  # one reason, the true one
    prom = next(f for f in report["findings"] if f["rule"] == "PromRule")
    assert "Analysed for noise only" not in prom["fix"]
    assert report["backtests"] == {}

    html = render_html(report)
    assert "<h2>Analysed for noise only</h2>" in html and "ABOVE 1000" in html


def test_authorless_and_deleted_detectors_are_noise_only_with_their_own_reason():
    client, _ = _query_client(_by_table)
    firings = read_problems({}, T0, END, [], client=client)  # no detector on the tenant
    ds = Dataset(T0, END, ["dynatrace_detectors", "dynatrace_problems"], firings=firings)
    report = run(ds, make_config())
    listed = {n["rule"]: n for n in report["noise_only"]}
    assert "no longer on the tenant" in listed[SEED]["reason"]
    assert listed[SEED]["definition"] is None
    assert "Built-in detection with no rule behind it" in listed["CPU saturation"]["reason"]
    # The authorless finding keeps its own fix text.
    authorless = [f for f in report["findings"] if f["detector"] == "authorless_detection"]
    assert authorless and all("Analysed for noise only" not in f["fix"] for f in authorless)


def test_a_report_without_vendor_rules_lists_none():
    ds = Dataset(
        T0, END, ["alertmanager_archive"], firings=_short_firings("PromRule", 8, team="db")
    )
    report = run(ds, make_config())
    assert report["noise_only"] == [] and report["summary"]["noise_only_rules"] == 0
    assert all(r["analysis"] == "full" for r in report["rules"])
    assert "Analysed for noise only" not in render_html(report)


# ---- docs, example config and CLI (AQA-224) -------------------------------------------------
def test_ingest_help_has_a_source_dynatrace_line(capsys):
    from aqa.cli import build_parser

    with pytest.raises(SystemExit):
        build_parser().parse_args(["ingest", "-h"])
    text = " ".join(capsys.readouterr().out.split())
    assert "--source {dynatrace}" in text
    assert "--source dynatrace reads anomaly detectors and problems" in text
    assert "DT_ENVIRONMENT and DT_PLATFORM_TOKEN" in text


def test_source_flag_runs_dynatrace_alone_without_a_config_file(tmp_path, monkeypatch, capsys):
    from aqa import cli
    from aqa.ingest import dynatrace as dt

    transport = DtTransport(
        [
            (SETTINGS_OBJECTS, lambda url, payload: DETECTORS),
            (QUERY_EXECUTE, lambda url, payload: _by_table(payload)),
        ]
    )
    monkeypatch.setattr(dt, "no_redirect_transport", transport)
    monkeypatch.setenv("DT_ENVIRONMENT", "abc12345")
    monkeypatch.setenv("DT_PLATFORM_TOKEN", "token-for-tests")
    monkeypatch.chdir(tmp_path)  # no aqa.yaml here
    args = ["ingest", "--source", "dynatrace", "--db", "a.duckdb"]
    args += ["--since", "2026-11-01T00:00:00Z", "--until", "2026-11-08T00:00:00Z"]
    assert cli.main(args) == 0
    out = capsys.readouterr().out
    assert "from dynatrace_detectors, dynatrace_problems" in out
    assert "Dynatrace: 2 DQL query(ies), 0 bytes scanned" in out
    assert "token-for-tests" not in out
    assert transport.calls[0][0].startswith(BASE)

    # With a config, --source keeps that source's block and drops the others.
    (tmp_path / "aqa.yaml").write_text(
        "sources:\n  dynatrace: {problems: false}\n  pagerduty: {token_env: NOT_SET}\n"
    )
    assert cli.main(args) == 0
    assert "from dynatrace_detectors\n" in capsys.readouterr().out

    monkeypatch.delenv("DT_PLATFORM_TOKEN")
    assert cli.main(args) == 1
    assert "DT_PLATFORM_TOKEN is not set" in capsys.readouterr().err


def test_the_example_config_and_init_sample_load(tmp_path):
    example = Path(__file__).parent.parent / "examples" / "aqa-dynatrace.yaml"
    cfg = load_config(example)
    assert cfg.get("sources", "dynatrace", "token_env") == "DT_PLATFORM_TOKEN"
    assert cfg.rule_files() == []
    text = example.read_text()
    assert "dt0" not in text  # no token, not even a fake one

    from aqa.config import SAMPLE_CONFIG

    assert "# dynatrace:" in SAMPLE_CONFIG
    (tmp_path / "aqa.yaml").write_text(
        SAMPLE_CONFIG.replace("  # dynatrace:", "  dynatrace:").replace(
            "  #   token_env: DT_PLATFORM_TOKEN", "    token_env: DT_PLATFORM_TOKEN"
        )
    )
    assert (
        load_config(tmp_path / "aqa.yaml").get("sources", "dynatrace", "token_env")
        == "DT_PLATFORM_TOKEN"
    )
