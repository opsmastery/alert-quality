"""Dynatrace: Davis anomaly detectors as alert definitions. Read-only.

Detectors are settings objects of schema ``builtin:davis.anomaly-detectors``, read through the
classic passthrough with a platform token (``settings:objects:read``). The query is DQL, under
the ``query`` key of ``value.analyzer.input``. See docs/adr/0003-dynatrace-on-a-platform-token.md
for what a tenant returned, and docs/sources.md.
"""

from __future__ import annotations

import os
import re
from datetime import datetime

from ..models import RemoteRule
from ..timeutil import UTC
from .http import HttpClient, SourceError, Transport

DETECTOR_SCHEMA = "builtin:davis.anomaly-detectors"
SETTINGS_OBJECTS = "/platform/classic/environment-api/v2/settings/objects"
DETECTOR_FIELDS = (
    "objectId,value,scope,schemaId,schemaVersion,created,modified,createdBy,modifiedBy,author,owner"
)
PAGE_SIZE = 500
MAX_PAGES = 200
ENVIRONMENT_RE = re.compile(r"^[a-z0-9][a-z0-9-]{2,62}$")
SOURCE = "dynatrace"


class DynatraceClient:
    def __init__(self, base_url: str, token: str, transport: Transport | None = None):
        self.http = HttpClient(
            base_url, headers={"Authorization": f"Bearer {token}"}, transport=transport
        )

    @classmethod
    def from_config(cls, conf: dict, transport: Transport | None = None) -> DynatraceClient:
        token_env = conf.get("token_env", "DT_PLATFORM_TOKEN")
        token = os.environ.get(token_env)
        if not token:
            raise SourceError(
                f"environment variable {token_env} is not set (a Dynatrace platform token with "
                "settings:objects:read)"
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
