"""Dynatrace: anomaly detectors as alert definitions, problems as firings. Read-only.

Two reads, both with a platform token:

- Detectors are settings objects of schema ``builtin:davis.anomaly-detectors``, read through the
  classic passthrough (``settings:objects:read``). The query is DQL, under the ``query`` key of
  ``value.analyzer.input``. Captured from a tenant.
- Problems come from DQL on ``dt.davis.problems``, joined to ``dt.davis.events`` for the
  detector that raised each one. The only POST is ``query:execute``, which starts a read.
  Checked against captured problems: a custom alert, and an availability problem OneAgent
  raised from an OS services monitoring policy, read while active, closed, flagged under
  maintenance and closed by hand, which mutes it. Severity, a root cause entity and a
  duplicate are still from Dynatrace's documented fields: no captured problem carries them.

See docs/adr/0003-dynatrace-on-a-platform-token.md and docs/sources.md.
"""

from __future__ import annotations

import os
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from ..models import AUTHORLESS, Firing, RemoteRule, label_fingerprint
from ..timeutil import UTC, iso, parse_time
from .http import HttpClient, SourceError, Transport, no_redirect_transport

DETECTOR_SCHEMA = "builtin:davis.anomaly-detectors"
SETTINGS_OBJECTS = "/platform/classic/environment-api/v2/settings/objects"
DETECTOR_FIELDS = (
    "objectId,value,scope,schemaId,schemaVersion,created,modified,createdBy,modifiedBy,author,owner"
)
PAGE_SIZE = 500
MAX_PAGES = 200
ENVIRONMENT_RE = re.compile(r"^[a-z0-9][a-z0-9-]{2,62}$")
SOURCE = "dynatrace"

QUERY_EXECUTE = "/platform/storage/query/v1/query:execute"
QUERY_POLL = "/platform/storage/query/v1/query:poll"
CLIENT_CONTEXT = "aqa"  # shows up in the tenant's query log as client.client_context
RECORD_LIMIT = 1000
SCAN_LIMIT_GIB = 1
MAX_POLLS = 60
MIN_SPLIT = timedelta(minutes=1)
PROBLEMS_QUERY = "fetch dt.davis.problems | sort event.start asc, event.id asc"
# Only events a settings object raised: they name the detector behind a problem.
EVENTS_QUERY = (
    "fetch dt.davis.events | filter isNotNull(dt.settings.object_id) "
    "| fields event.id, dt.settings.object_id, dt.settings.schema_id | sort event.id asc"
)


@dataclass
class QueryResult:
    records: list[dict]
    scanned_bytes: int


@dataclass
class QueryLog:
    """What the DQL reads cost: one entry per request, for the ingest summary."""

    queries: int = 0
    scanned_bytes: int = 0
    by_table: dict[str, int] = field(default_factory=dict)


class DynatraceClient:
    def __init__(
        self,
        base_url: str,
        token: str,
        transport: Transport | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ):
        # A redirect is refused: the token goes to the configured host and nowhere else.
        self.http = HttpClient(
            base_url,
            headers={"Authorization": f"Bearer {token}", "dt-client-context": CLIENT_CONTEXT},
            transport=transport or no_redirect_transport,
            sleep=sleep,
            ok_status=(200, 202),
        )
        self.sleep = sleep
        self.log = QueryLog()

    def query(
        self,
        dql: str,
        start: datetime,
        end: datetime,
        record_limit: int = RECORD_LIMIT,
        scan_limit_gib: int = SCAN_LIMIT_GIB,
    ) -> QueryResult:
        """Run one DQL read. Anything short of a complete, clean answer fails."""
        body = self.http.post_json(
            QUERY_EXECUTE,
            {
                "query": f"{dql} | limit {record_limit}",
                "defaultTimeframeStart": iso(start),
                "defaultTimeframeEnd": iso(end),
                "maxResultRecords": record_limit,
                "defaultScanLimitGbytes": scan_limit_gib,
                "requestTimeoutMilliseconds": 30000,
                "fetchTimeoutSeconds": 120,
            },
        )
        for _ in range(MAX_POLLS):
            state = body.get("state") if isinstance(body, dict) else None
            if state not in ("RUNNING", "NOT_STARTED") or not body.get("requestToken"):
                break
            self.sleep(2)
            body = self.http.get_json(
                QUERY_POLL,
                [
                    ("request-token", body["requestToken"]),
                    ("request-timeout-milliseconds", 10000),
                ],
            )
        table = dql.split("|", 1)[0].replace("fetch", "").strip()
        state = body.get("state") if isinstance(body, dict) else None
        if state != "SUCCEEDED":
            raise SourceError(f"Dynatrace query on {table}: state {state or 'unknown'}")
        result = body.get("result") or {}
        records = result.get("records")
        grail = (result.get("metadata") or {}).get("grail") or {}
        if not isinstance(records, list):
            raise SourceError(f"Dynatrace query on {table}: the answer has no records list")
        notes = grail.get("notifications") or []
        if notes:
            # A scan limit or any other warning means the answer may be partial.
            kinds = sorted(
                {str(n.get("notificationType") or n.get("severity") or "?") for n in notes}
            )
            raise SourceError(
                f"Dynatrace query on {table}: Grail returned a notification "
                f"({', '.join(kinds)}), so the result may be partial"
            )
        scanned = int(grail.get("scannedBytes") or 0)
        self.log.queries += 1
        self.log.scanned_bytes += scanned
        self.log.by_table[table] = self.log.by_table.get(table, 0) + scanned
        return QueryResult(records, scanned)

    def query_all(self, dql: str, start: datetime, end: datetime, conf: dict) -> list[dict]:
        """Every record in the window. A full page splits the window in half and reads again."""
        limit = int(conf.get("record_limit", RECORD_LIMIT))
        result = self.query(dql, start, end, limit, int(conf.get("scan_limit_gib", SCAN_LIMIT_GIB)))
        if len(result.records) < limit:
            return result.records
        if end - start <= MIN_SPLIT:
            table = dql.split("|", 1)[0].replace("fetch", "").strip()
            raise SourceError(
                f"Dynatrace query on {table}: more than {limit} records in one minute; "
                "raise sources.dynatrace.record_limit"
            )
        middle = start + (end - start) / 2
        return self.query_all(dql, start, middle, conf) + self.query_all(dql, middle, end, conf)

    @classmethod
    def from_config(cls, conf: dict, transport: Transport | None = None) -> DynatraceClient:
        token_env = conf.get("token_env", "DT_PLATFORM_TOKEN")
        token = os.environ.get(token_env)
        if not token:
            raise SourceError(
                f"environment variable {token_env} is not set (a Dynatrace platform token with "
                "settings:objects:read, and storage:events:read with storage:buckets:read for "
                "problems)"
            )
        return cls(base_url(conf), token, transport=transport)


def base_url(conf: dict) -> str:
    """``https://<environment>.apps.dynatrace.com``, or ``url`` when the config gives one."""
    if conf.get("url"):
        url = str(conf["url"]).rstrip("/")
        if not url.startswith("https://"):
            raise SourceError("sources.dynatrace.url must start with https://")
        return url
    env_var = conf.get("environment_env", "DT_ENVIRONMENT")
    environment = conf.get("environment") or os.environ.get(env_var)
    if not environment:
        raise SourceError(
            f"set sources.dynatrace.environment or the environment variable {env_var} to the "
            "environment ID (the abc12345 in abc12345.apps.dynatrace.com)"
        )
    if not ENVIRONMENT_RE.match(str(environment)):
        raise SourceError("the Dynatrace environment must be the bare ID, not a URL")
    return f"https://{environment}.apps.dynatrace.com"


def _number(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _count(value) -> int | None:
    number = _number(value)
    return int(number) if number is not None and number == int(number) else None


def _epoch_ms(value) -> datetime | None:
    number = _number(value)
    return datetime.fromtimestamp(number / 1000, tz=UTC) if number else None


def _pairs(items) -> dict[str, str]:
    """``[{key, value}]`` as a dict. Every value is a string in the settings object."""
    out: dict[str, str] = {}
    for item in items or []:
        if isinstance(item, dict) and item.get("key") is not None:
            out[str(item["key"])] = "" if item.get("value") is None else str(item["value"])
    return out


def detector_rule(item: dict) -> RemoteRule:
    """One settings object as a rule. Unknown analyzer inputs are kept, never guessed at."""
    value = item.get("value") or {}
    object_id = item.get("objectId")
    title = str(value.get("title") or "").strip()
    if not object_id or not title:
        raise SourceError("Dynatrace anomaly detector without an objectId or a title")
    analyzer = value.get("analyzer") or {}
    inputs = _pairs(analyzer.get("input"))
    event = _pairs((value.get("eventTemplate") or {}).get("properties"))
    return RemoteRule(
        rule=title,
        source=SOURCE,
        object_id=str(object_id),
        schema_id=str(item.get("schemaId") or DETECTOR_SCHEMA),
        enabled=bool(value.get("enabled", True)),
        description=str(value.get("description") or ""),
        query=inputs.get("query", ""),
        query_language="dql",
        analyzer=str(analyzer.get("name") or ""),
        threshold=_number(inputs.get("threshold")),
        condition=inputs.get("alertCondition", ""),
        violating_samples=_count(inputs.get("violatingSamples")),
        sliding_window=_count(inputs.get("slidingWindow")),
        dealerting_samples=_count(inputs.get("dealertingSamples")),
        alert_on_missing_data=inputs.get("alertOnMissingData", "").lower() == "true",
        inputs={k: v for k, v in sorted(inputs.items()) if k != "query"},
        # Settings objects can have an owner. A detector without one has none: the author is
        # who created it, and is recorded as that.
        owner=_owner(item.get("owner")),
        author=str(item.get("author") or ""),
        event_name=event.get("event.name", ""),
        event_type=event.get("event.type", ""),
        created=_epoch_ms(item.get("created")),
        modified=_epoch_ms(item.get("modified")),
    )


def _owner(owner) -> str:
    if isinstance(owner, dict):
        return str(owner.get("id") or owner.get("name") or "")
    return str(owner or "")


def read_detectors(conf: dict, client: DynatraceClient | None = None) -> list[RemoteRule]:
    """Every anomaly detector on the tenant, enabled or not, sorted by name."""
    client = client or DynatraceClient.from_config(conf)
    items: list[dict] = []
    params: list[tuple[str, object]] = [
        ("schemaIds", DETECTOR_SCHEMA),
        ("pageSize", PAGE_SIZE),
        ("fields", DETECTOR_FIELDS),
    ]
    for _ in range(MAX_PAGES):
        body = client.http.get_json(SETTINGS_OBJECTS, params)
        if not isinstance(body, dict) or not isinstance(body.get("items"), list):
            raise SourceError(f"Dynatrace {SETTINGS_OBJECTS}: response has no items list")
        items.extend(body["items"])
        next_key = body.get("nextPageKey")
        if not next_key:
            break
        # With a page key, the API takes no other parameter.
        params = [("nextPageKey", next_key)]
    else:
        raise SourceError(f"Dynatrace: more than {MAX_PAGES} pages of anomaly detectors")
    total = body.get("totalCount")
    if isinstance(total, int) and total != len(items):
        raise SourceError(
            f"Dynatrace: read {len(items)} anomaly detectors but the tenant reports {total}"
        )
    rules = [
        detector_rule(i) for i in items if (i.get("schemaId") or DETECTOR_SCHEMA) == DETECTOR_SCHEMA
    ]
    rules.sort(key=lambda r: (r.rule, r.object_id))
    return rules


# ---- problems -------------------------------------------------------------------------------
def _truthy(value) -> bool:
    return value is True or str(value).lower() == "true"


def _muted(value) -> bool:
    """Whether ``dt.davis.mute.status`` says muted. The field is not a flag: a problem nobody
    muted carries ``NOT_MUTED``, and one closed by hand in the Problems app carries ``MUTED``
    (both captured)."""
    return str(value or "").strip().upper() == "MUTED"


def _strings(value) -> list[str]:
    if isinstance(value, list):
        return [str(v) for v in value if v not in (None, "")]
    return [str(value)] if value not in (None, "") else []


def _entities(record: dict) -> list[dict[str, str]]:
    """Affected entities as ``{id, type, name}``, from the current field or the deprecated ones."""
    out = []
    for item in record.get("smartscape.affected_entities") or []:
        if isinstance(item, dict) and item.get("id"):
            out.append({k: str(item.get(k) or "") for k in ("id", "type", "name")})
    if not out:
        ids = _strings(record.get("affected_entity_ids"))
        names = _strings(record.get("affected_entity_names"))
        types = _strings(record.get("affected_entity_types"))
        for i, entity_id in enumerate(ids):
            out.append(
                {
                    "id": entity_id,
                    # The deprecated type list is not per entity: fall back to the ID's prefix.
                    "type": types[i] if len(types) == len(ids) else entity_id.rsplit("-", 1)[0],
                    "name": names[i] if len(names) == len(ids) else "",
                }
            )
    out.sort(key=lambda e: (e["id"], e["type"], e["name"]))
    return out


# Settings schemas, other than the anomaly detector one, seen on a captured problem's event.
# A problem raised by any other schema is read the same way, and the report says it is unseen.
SEEN_SETTINGS_SCHEMAS = frozenset({"builtin:os-services-monitoring"})


def event_detectors(records: list[dict]) -> dict[str, str]:
    """Davis event ID to the anomaly detector object that raised it."""
    out: dict[str, str] = {}
    for record in records:
        event_id, object_id = record.get("event.id"), record.get("dt.settings.object_id")
        schema = record.get("dt.settings.schema_id") or DETECTOR_SCHEMA
        if event_id and object_id and schema == DETECTOR_SCHEMA:
            out[str(event_id)] = str(object_id)
    return out


def event_settings(records: list[dict]) -> dict[str, tuple[str, str]]:
    """Davis event ID to the settings object behind it, when that is not an anomaly detector.

    Captured: OneAgent raises an event for an OS services monitoring policy, and the event
    names the policy as ``dt.settings.object_id`` with its own schema. A person wrote that
    policy, so the problem is not built-in detection, and aqa has no reader for the schema.
    Any other schema is read the same way, on the assumption that a settings object means
    somebody configured it. Only the schemas in ``SEEN_SETTINGS_SCHEMAS`` have been captured.
    """
    out: dict[str, tuple[str, str]] = {}
    for record in records:
        event_id, object_id = record.get("event.id"), record.get("dt.settings.object_id")
        schema = record.get("dt.settings.schema_id") or DETECTOR_SCHEMA
        if event_id and object_id and schema != DETECTOR_SCHEMA:
            out[str(event_id)] = (str(object_id), str(schema))
    return out


def problem_firing(
    record: dict,
    detectors: dict[str, str],
    rules_by_id: dict[str, RemoteRule],
    rules_by_event_name: dict[str, RemoteRule],
    settings: dict[str, tuple[str, str]] | None = None,
) -> Firing | None:
    """One problem as a firing. ``None`` for a problem merged into another one."""
    if _truthy(record.get("dt.davis.is_duplicate")):
        return None
    problem_id = record.get("event.id")
    start = parse_time(record.get("event.start"))
    name = str(record.get("event.name") or "").strip()
    if not problem_id or start is None or not name:
        raise SourceError("Dynatrace problem without an event.id, an event.start or an event.name")
    status = str(record.get("event.status") or "").upper()
    end = parse_time(record.get("event.end")) if status == "CLOSED" else None
    if status == "CLOSED" and end is None:
        raise SourceError(f"Dynatrace problem {problem_id}: closed without an event.end")

    # Which detector raised it: through its events, else by the event name the detector sets.
    object_ids = sorted(
        {detectors[e] for e in _strings(record.get("dt.davis.event_ids")) if e in detectors}
    )
    rule, link = None, "none"
    for object_id in object_ids:
        if object_id in rules_by_id:
            rule, link = rules_by_id[object_id], "event"
            break
    other = sorted(
        {
            (settings or {})[e]
            for e in _strings(record.get("dt.davis.event_ids"))
            if e in (settings or {})
        }
    )
    if rule is None and not object_ids and other:
        # The event names the settings object that raised it. That is evidence, and a
        # detector that happens to set the same event name is not.
        link = "settings"
    elif rule is None and not object_ids and name in rules_by_event_name:
        rule, link = rules_by_event_name[name], "name"

    entities = _entities(record)
    labels = {"alertname": rule.rule if rule else name}
    if entities:
        labels["entity"] = entities[0]["id"]
        labels["entity_type"] = entities[0]["type"]
        if len(entities) > 1:
            labels["entities"] = ",".join(e["id"] for e in entities)
        services = [e["name"] or e["id"] for e in entities if e["type"].upper() == "SERVICE"]
        if services:
            labels["service"] = services[0]
    if rule:
        labels["dynatrace_object_id"] = rule.object_id
    elif object_ids:
        # Raised by a detector that is not on the tenant any more.
        labels["dynatrace_object_id"] = object_ids[0]
    elif other:
        # A settings object of a schema aqa does not read raised it: a person configured it.
        labels["dynatrace_settings_object_id"] = other[0][0]
        labels["dynatrace_settings_schema"] = other[0][1]
    else:
        # No settings object behind it: Dynatrace's built-in detection (Davis) raised it.
        # Nobody wrote a rule for it, and aqa does not make up an owner.
        labels["detection_class"] = AUTHORLESS
    fingerprint = label_fingerprint(labels)  # the instance: rule and entity, not the problem
    severity = record.get("event.severity")
    labels.update(
        {
            "severity": "" if severity in (None, "") else str(severity),
            "category": str(record.get("event.category") or ""),
            "problem": str(record.get("display_id") or problem_id),
            "detector_link": link,
        }
    )
    if _muted(record.get("dt.davis.mute.status")):
        labels["muted"] = "true"
    if _truthy(record.get("maintenance.is_under_maintenance")):
        labels["maintenance"] = "true"
    return Firing(
        rule=labels["alertname"],
        fingerprint=fingerprint,
        labels=labels,
        start=start,
        end=end,
        source=SOURCE,
    )


def read_problems(
    conf: dict,
    window_start: datetime,
    window_end: datetime,
    rules: list[RemoteRule],
    client: DynatraceClient | None = None,
) -> list[Firing]:
    """Problems that overlap the window, as firings, each tied to its detector when one is known."""
    client = client or DynatraceClient.from_config(conf)
    problems = client.query_all(PROBLEMS_QUERY, window_start, window_end, conf)
    events = client.query_all(EVENTS_QUERY, window_start, window_end, conf) if problems else []
    detectors = event_detectors(events)
    settings = event_settings(events)
    rules_by_id = {r.object_id: r for r in rules}
    rules_by_event_name: dict[str, RemoteRule] = {}
    ambiguous: set[str] = set()
    for r in rules:
        for name in {r.event_name, r.rule} - {""}:
            if name in rules_by_event_name and rules_by_event_name[name] is not r:
                ambiguous.add(name)
            rules_by_event_name[name] = r
    for name in ambiguous:  # two detectors with one name: the name proves nothing
        del rules_by_event_name[name]

    out: list[Firing] = []
    seen: set[str] = set()
    for record in problems:
        problem_id = str(record.get("event.id") or "")
        if problem_id in seen:  # a window split can return a problem on both sides
            continue
        seen.add(problem_id)
        firing = problem_firing(record, detectors, rules_by_id, rules_by_event_name, settings)
        if firing is None:
            continue
        if firing.start < window_end and (firing.end is None or firing.end >= window_start):
            out.append(firing)
    out.sort(key=lambda f: (f.start, f.rule, f.fingerprint, f.labels["problem"]))
    return out
