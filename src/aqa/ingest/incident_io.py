"""incident.io API v2: incidents as incident records (coverage, missed incidents). Read-only.

See docs/sources.md.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta

from ..models import Incident
from ..timeutil import parse_time
from .http import HttpClient, SourceError, Transport

PAGE_SIZE = 250
MAX_PAGES = 400
SKIP_MODES = {"test", "tutorial"}
SKIP_STATUS = {"declined", "merged", "canceled"}


class IncidentIoClient:
    def __init__(
        self, key: str, url: str = "https://api.incident.io", transport: Transport | None = None
    ):
        self.http = HttpClient(url, headers={"Authorization": f"Bearer {key}"}, transport=transport)

    @classmethod
    def from_config(cls, conf: dict, transport: Transport | None = None) -> IncidentIoClient:
        env = conf.get("token_env", "INCIDENT_IO_API_KEY")
        key = os.environ.get(env)
        if not key:
            raise SourceError(
                f"environment variable {env} is not set (an incident.io read-only key)"
            )
        return cls(key, conf.get("url", "https://api.incident.io"), transport=transport)


def _timestamps(inc: dict) -> dict[str, datetime]:
    out = {}
    for item in inc.get("incident_timestamp_values") or []:
        name = ((item.get("incident_timestamp") or {}).get("name") or "").strip().lower()
        ts = parse_time((item.get("value") or {}).get("value"))
        if name and ts is not None:
            out[name] = ts
    return out


def _field(inc: dict, name: str) -> str:
    if not name:
        return ""
    for entry in inc.get("custom_field_entries") or []:
        if (entry.get("custom_field") or {}).get("name", "").lower() != name.lower():
            continue
        for value in entry.get("values") or []:
            for key in ("value_catalog_entry", "value_option"):
                obj = value.get(key) or {}
                text = obj.get("name") or obj.get("value")
                if text:
                    return str(text)
            if value.get("value_text"):
                return str(value["value_text"])
    return ""


def _first(stamps: dict[str, datetime], names: list[str]) -> datetime | None:
    for n in names:
        if n.lower() in stamps:
            return stamps[n.lower()]
    return None


def ingest_incident_io(
    conf: dict,
    window_start: datetime,
    window_end: datetime,
    client: IncidentIoClient | None = None,
) -> list[Incident]:
    client = client or IncidentIoClient.from_config(conf)
    start_names = conf.get("start_timestamps", ["Impact started"])
    end_names = conf.get("end_timestamps", ["Resolved at", "Closed at"])
    detected_names = conf.get("detected_timestamps", ["Reported at"])
    service_field = conf.get("service_field", "Affected services")
    team_field = conf.get("team_field", "Teams")

    raw: list[dict] = []
    after = None
    for _ in range(MAX_PAGES):
        params: list[tuple[str, object]] = [
            ("page_size", PAGE_SIZE),
            # Created up to 30 days before the window: incidents that began earlier still count.
            ("created_at[gte]", (window_start - timedelta(days=30)).date().isoformat()),
            ("created_at[lte]", (window_end + timedelta(days=1)).date().isoformat()),
        ]
        if after:
            params.append(("after", after))
        body = client.http.get_json("/v2/incidents", params)
        raw.extend(body.get("incidents", []))
        after = (body.get("pagination_meta") or {}).get("after")
        if not after or not body.get("incidents"):
            break
    else:
        raise SourceError(f"incident.io: more than {MAX_PAGES * PAGE_SIZE} incidents")

    out = []
    for inc in raw:
        if inc.get("mode") in SKIP_MODES:
            continue
        if ((inc.get("incident_status") or {}).get("category") or "") in SKIP_STATUS:
            continue
        stamps = _timestamps(inc)
        created = parse_time(inc.get("created_at"))
        start = _first(stamps, start_names) or created
        if start is None:
            continue
        end = _first(stamps, end_names)
        if not (start < window_end and (end is None or end >= window_start)):
            continue
        out.append(
            Incident(
                incident_id=inc.get("reference") or inc["id"],
                name=inc.get("name", ""),
                start=start,
                end=end,
                service=_field(inc, service_field),
                team=_field(inc, team_field),
                source="incident_io",
                detected=_first(stamps, detected_names) or created,
            )
        )
    out.sort(key=lambda i: (i.start, i.incident_id))
    return out
