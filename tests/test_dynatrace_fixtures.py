"""The Dynatrace fixtures: nothing from a real tenant, and the facts ADR 0003 records."""

import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
FIXTURES = Path(__file__).parent / "fixtures" / "dynatrace"

_spec = importlib.util.spec_from_file_location("dtscrub", ROOT / "scripts" / "dtscrub.py")
dtscrub = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(dtscrub)


def _json(rel: str):
    return json.loads((FIXTURES / rel).read_text())


def test_fixtures_exist():
    assert len(dtscrub.fixture_files(FIXTURES)) >= 10


@pytest.mark.parametrize(
    "path", dtscrub.fixture_files(FIXTURES), ids=lambda p: str(p.relative_to(FIXTURES))
)
def test_fixture_holds_nothing_from_a_tenant(path):
    assert dtscrub.check(path.read_text()) == []


def test_check_finds_what_a_raw_capture_holds():
    token = "dt0s16." + "ABCDEFGH" + "." + "A1B2C3D4E5F6G7H8"
    raw = json.dumps(
        {
            "url": "https://xyz98765.apps.dynatrace.com/platform/x",
            "author": "someone@corp.test",
            "Authorization": f"Bearer {token}",
        }
    )
    leaks = dtscrub.check(raw)
    assert [leak.split(":")[0] for leak in leaks] == ["email", "environment", "token"]
    assert token not in " ".join(leaks)  # the check never echoes a whole token
    assert dtscrub.check(raw.replace("xyz98765", "abc12345"), env="abc12345", account="") != []
    assert "environment: the captured tenant's ID" in dtscrub.check("id qwe55555 here", "qwe55555")


def test_scrub_is_stable_and_leaves_nothing():
    token = "dt0s16." + "ABCDEFGH" + "." + "A1B2C3D4E5F6G7H8"
    account = "9d2c1b7e-1111-4222-8333-444455556666"
    raw = json.dumps(
        {
            "url": "https://xyz98765.apps.dynatrace.com/platform/x",
            "author": "Someone@corp.test",
            "createdBy": "7a0b9c1d-aaaa-4bbb-8ccc-ddddeeeeffff",
            "modifiedBy": "7a0b9c1d-aaaa-4bbb-8ccc-ddddeeeeffff",
            "account": account,
            "entity": "HOST-0123456789ABCDEF",
            "ip": "10.1.2.3",
            "host.name": "prod-web-01",
            "note": f"seen on prod-web-01 with {token}",
        }
    )
    s = dtscrub.Scrubber("xyz98765", account)
    out = json.loads(s.scrub(raw))
    assert out == {
        "url": "https://abc12345.apps.dynatrace.com/platform/x",
        "author": "user-1@example.com",
        "createdBy": "00000000-0000-4000-8000-000000000001",
        "modifiedBy": "00000000-0000-4000-8000-000000000001",
        "account": "00000000-0000-4000-8000-000000000000",
        "entity": "HOST-0000000000000001",
        "ip": "192.0.2.1",
        "host.name": "host-1",
        "note": "seen on host-1 with dt0x00.SCRUBBED",
    }
    assert dtscrub.check(json.dumps(out), "xyz98765", account) == []
    assert s.scrub(json.dumps(out)) == json.dumps(out)  # scrubbing a fixture changes nothing


def test_scrub_replaces_davis_ids_and_the_entity_inside_a_settings_object_id():
    """Event IDs, correlation IDs and host name lists: replaced by hand before AQA-230."""
    import base64

    def settings_id(entity: bytes) -> str:
        raw = b"\xbe\xefT\xde\x15\xda\xde\xad\x00\x00\x00\x01\x00\x04HOST\x00\x10" + entity
        return (
            base64.urlsafe_b64encode(raw + b"\x00\x01x\xbe\xefT\xde\x15\xda\xde\xad")
            .decode()
            .rstrip("=")
        )

    real = settings_id(b"0123456789ABCDEF")
    assert real.startswith("vu9U3hXa3q0")
    raw = json.dumps(
        {
            "events": [
                {
                    "event.id": "-2924951649880283247_1798557160085",
                    "dt.event.correlation_id": "574da4306e19f7fa81f2dd33d3ce19f1",
                    "dt.settings.object_id": real,
                    "dt.smartscape.host": "HOST-0123456789ABCDEF",
                    "host.name": "prod-web-01",
                },
                {
                    "event.id": "5551649880283247001_1798557160999V2",
                    "dt.event.correlation_id": "574da4306e19f7fa81f2dd33d3ce19f1",
                },
            ],
            "problem": {
                "event.id": "P-2612292",
                "dt.davis.event_ids": ["-2924951649880283247_1798557160085"],
                "host.name": ["prod-web-01", "prod-db-02"],
                "event.description": "prod-db-02 is down",
            },
        }
    )
    assert dtscrub.check(raw) == [
        "entity: an entity ID inside a settings object ID",
        "entity: an entity ID other than a fake one",
        "event: a Davis event ID other than a fake one",
        "event: a correlation ID other than a fake one",
    ]
    s = dtscrub.Scrubber()
    text = s.scrub(raw)
    out = json.loads(text)
    first, second = out["events"]
    assert first["event.id"] == "-0000000000000000001_1798557160085"
    assert second["event.id"] == "-0000000000000000002_1798557160999V2"
    assert first["dt.event.correlation_id"] == second["dt.event.correlation_id"] == "0" * 31 + "1"
    # The entity in the settings object's scope gets the same fake as the entity itself.
    assert first["dt.smartscape.host"] == "HOST-0000000000000001"
    assert first["dt.settings.object_id"] == settings_id(b"0000000000000001")
    assert first["host.name"] == "host-1"
    assert out["problem"] == {
        "event.id": "P-2612292",  # a problem's ID is its display ID and stays
        "dt.davis.event_ids": [first["event.id"]],  # the link to the event survives
        "host.name": ["host-1", "host-2"],
        "event.description": "host-2 is down",
    }
    assert dtscrub.check(text) == []
    assert s.scrub(text) == text  # scrubbing a fixture changes nothing


def test_scrub_replaces_the_uuid_inside_a_settings_object_id_and_the_correlation_tag():
    """Kept as captured until AQA-237: opaque, but they are a tenant's own values."""
    import base64

    def settings_id(uuid: str) -> str:
        frame = b"\xbe\xefT\xde\x15\xda\xde\xad"
        raw = frame + b"\x00\x00\x00\x01\x00\x06tenant\x00\x06tenant\x00$" + uuid.encode() + frame
        return base64.urlsafe_b64encode(raw).decode().rstrip("=")

    real = "0123abcd-4567-3def-8901-23456789abcd"
    raw = json.dumps(
        {
            "objectId": settings_id(real),
            "plain": real,
            "window": settings_id("9a8b7c6d-5e4f-3a2b-9c1d-0e9f8a7b6c5d"),
            "dt.event.correlation_tag": "0xabcdef0123456789abcdef0123456789",
            "event.id": "1234567890123456789_1700000000000",
            "dt.event.correlation_id": "abcdef0123456789abcdef0123456789",
        }
    )
    assert dtscrub.check(raw) == [
        "event: a Davis event ID other than a fake one",
        "event: a correlation ID other than a fake one",
        "event: a correlation tag other than a fake one",
        "settings: an object UUID inside a settings object ID",
    ]
    s = dtscrub.Scrubber()
    text = s.scrub(raw)
    out = json.loads(text)
    # The same UUID gets the same fake in plain text and inside the object ID.
    assert out["plain"] == "00000000-0000-4000-8000-000000000001"
    assert out["objectId"] == settings_id("00000000-0000-4000-8000-000000000001")
    assert out["window"] == settings_id("00000000-0000-4000-8000-000000000002")
    assert out["objectId"].startswith("vu9U3hXa3q0")
    assert out["dt.event.correlation_tag"] == "0x" + "0" * 31 + "1"
    assert dtscrub.check(text) == []
    assert s.scrub(text) == text  # scrubbing a fixture changes nothing


def test_scrubbing_the_committed_fixtures_changes_nothing():
    """Every committed file is what the scrubber writes today, new rules included."""
    s = dtscrub.Scrubber()
    for path in dtscrub.fixture_files(FIXTURES):
        text = path.read_text()
        assert s.scrub(text) == text, path.name


def test_scrub_replaces_a_problem_update_id():
    raw = json.dumps({"event.id": "PU_1234567890123456789", "problem.id": "P-2612293"})
    assert dtscrub.check(raw) == ["event: a problem update ID other than a fake one"]
    s = dtscrub.Scrubber()
    text = s.scrub(raw)
    assert json.loads(text) == {"event.id": "PU_0000000000000000001", "problem.id": "P-2612293"}
    assert dtscrub.check(text) == [] and s.scrub(text) == text


def test_check_finds_an_ip_address_outside_the_documentation_range():
    assert dtscrub.check('{"ip": "10.1.2.3"}') == ["ip: an address outside 192.0.2.0/24"]
    assert dtscrub.check('{"ip": "192.0.2.7", "bind": "0.0.0.0"}') == []


def test_cli_check_passes_on_the_committed_fixtures(capsys):
    assert dtscrub.main(["check", str(FIXTURES)]) == 0
    assert "nothing from a real tenant found" in capsys.readouterr().out


def test_cli_check_fails_on_a_leak(tmp_path, capsys):
    (tmp_path / "x.json").write_text('{"author": "someone@corp.test"}')
    (tmp_path / "raw").mkdir()
    (tmp_path / "raw" / "y.json").write_text('{"author": "raw@corp.test"}')  # raw is skipped
    assert dtscrub.main(["check", str(tmp_path)]) == 1
    err = capsys.readouterr().err
    assert "x.json" in err and "y.json" not in err


# What the capture showed. ADR 0003 cites each of these.


def test_detector_settings_shape():
    body = _json("platform/settings_davis_anomaly_detectors.json")
    assert body["totalCount"] == 1
    item = body["items"][0]
    assert item["schemaId"] == "builtin:davis.anomaly-detectors"
    assert "owner" not in item  # asked for, not returned: this object has no owner
    assert item["author"] == "user-1@example.com"
    value = item["value"]
    assert value["analyzer"]["name"].endswith("StaticThresholdAnomalyDetectionAnalyzer")
    inputs = {i["key"]: i["value"] for i in value["analyzer"]["input"]}
    assert inputs["query"].startswith("timeseries ")
    assert inputs["threshold"] == "1000" and inputs["alertCondition"] == "ABOVE"
    assert {"violatingSamples", "slidingWindow", "dealertingSamples"} <= set(inputs)
    assert {p["key"] for p in value["eventTemplate"]["properties"]} >= {"event.type", "event.name"}


def test_schema_says_inputs_are_free_form_key_value():
    schema = _json("platform/schema_davis_anomaly_detectors.json")
    assert schema["schemaId"] == "builtin:davis.anomaly-detectors"
    fields = schema["types"]["AnalyzerInputField"]["properties"]
    assert set(fields) == {"key", "value"} and fields["value"]["type"] == "text"


def test_classic_problems_and_events_are_closed_to_a_platform_token():
    for name, scope in (("problems", "problems"), ("events", "events")):
        error = _json(f"platform/classic_{name}.json")["error"]
        assert error["code"] == 403
        assert f"environment-api:{scope}:read" in error["message"]


def test_tenant_has_no_davis_records_and_the_queries_scanned_nothing():
    buckets = _json("platform/bucket_definitions.json")["buckets"]
    assert {b["bucketName"]: b["records"] for b in buckets}["default_davis_events"] == 0
    for name in ("davis_problems", "davis_events"):
        request = _json(f"query/{name}_request.json")
        assert request["query"].startswith(f"fetch dt.{name.replace('_', '.')}")
        result = _json(f"query/{name}_result.json")
        assert result["state"] == "SUCCEEDED"
        assert result["result"]["records"] == []
        grail = result["result"]["metadata"]["grail"]
        assert grail["scannedBytes"] == 0 and grail["notifications"] == []


def test_built_in_warning_events_open_no_problem_and_name_their_host():
    """Captured Dec 28, 2026: OneAgent raised CPU Saturation twice and no problem followed."""
    result = _json("query/davis_events_builtin_warning_result.json")
    assert result["state"] == "SUCCEEDED"
    assert result["result"]["metadata"]["grail"]["notifications"] == []
    records = result["result"]["records"]
    assert [r["event.name"] for r in records] == ["CPU Saturation"] * 2
    for record in records:
        assert record["event.kind"] == "DAVIS_EVENT" and record["event.provider"] == "ONEAGENT"
        # A warning, not a problem category: nothing in dt.davis.problems came of it.
        assert record["event.category"] == "WARNING" and record["event.type"] == "WARNING"
        assert record["event.status"] == "CLOSED" and record["event.end"] > record["event.start"]
        # No settings object raised it, so no event query of the reader returns it.
        assert "dt.settings.object_id" not in record
        assert "event.severity" not in record
        assert record["dt.davis.mute.status"] == "NOT_MUTED"
        assert record["maintenance.is_under_maintenance"] is False
        assert record["smartscape.affected_entities"] == [
            {"name": "host-1", "id": "HOST-0000000000000001", "type": "HOST"}
        ]
        assert "affected_entity_ids" not in record


def test_the_three_captured_states_hold_one_problem_from_active_to_closed():
    """Captured Dec 29, 2026. The reader is tested on these in tests/test_dynatrace.py."""
    scanned = {
        "suppressed": (335895, 446593),
        "active": (345284, 455982),
        "closed": (350008, 460706),
    }
    status = {}
    for state, (problem_bytes, event_bytes) in scanned.items():
        problems = _json(f"query/davis_problems_builtin_{state}_result.json")
        events = _json(f"query/davis_events_builtin_{state}_result.json")
        for body, expected in ((problems, problem_bytes), (events, event_bytes)):
            assert body["state"] == "SUCCEEDED"
            grail = body["result"]["metadata"]["grail"]
            assert grail["scannedBytes"] == expected and grail["notifications"] == []
        records = problems["result"]["records"]
        status[state] = {r["display_id"]: r["event.status"] for r in records}
        for record in records:
            assert record["event.kind"] == "DAVIS_PROBLEM"
            assert record["event.id"] == record["display_id"]
            assert record["dt.davis.is_duplicate"] is False  # no duplicate has been captured
            assert record["dt.davis.mute.status"] == "NOT_MUTED"  # nor a muted problem
            assert "event.severity" not in record and "root_cause_entity_id" not in record
    assert status["suppressed"] == {"P-2612241": "CLOSED", "P-2612281": "CLOSED"}
    assert status["active"]["P-2612292"] == "ACTIVE"
    assert status["closed"]["P-2612292"] == "CLOSED"
    assert status["active"]["P-2612291"] == status["closed"]["P-2612291"] == "CLOSED"


def test_the_manual_close_captures_hold_the_first_muted_problem():
    """Captured Dec 29, 2026. The reader is tested on these in tests/test_dynatrace.py."""
    scanned = {"manual_close": (362209, 472907), "manual_close_settled": (364945, 475643)}
    for state, (problem_bytes, event_bytes) in scanned.items():
        problems = _json(f"query/davis_problems_{state}_result.json")
        events = _json(f"query/davis_events_{state}_result.json")
        for body, expected in ((problems, problem_bytes), (events, event_bytes)):
            assert body["state"] == "SUCCEEDED"
            grail = body["result"]["metadata"]["grail"]
            assert grail["scannedBytes"] == expected and grail["notifications"] == []
        records = problems["result"]["records"]
        assert len(records) == 5 and len(events["result"]["records"]) == 33
        status = {r["display_id"]: r["dt.davis.mute.status"] for r in records}
        assert [p for p, s in status.items() if s == "MUTED"] == ["P-2612293"]
        assert set(status.values()) == {"MUTED", "NOT_MUTED"}
        assert [p for r in records if "dt.davis.mute.user" in r for p in [r["display_id"]]] == [
            "P-2612293"
        ]


def test_index_lists_every_request():
    lines = (FIXTURES / "index.tsv").read_text().splitlines()
    assert lines[0].split("\t") == ["file", "status", "bytes", "request"]
    status = {row.split("\t")[0]: row.split("\t")[1] for row in lines[1:]}
    assert status["platform/classic_problems.json"] == "403"
    assert status["query/davis_problems_result.json"] == "200"
    for rel in status:
        assert (FIXTURES / rel).exists()
