"""PagerDuty REST API v2: incidents (pages) and log entries (acks, notes, resolves). Read-only."""

from __future__ import annotations

import os
import re
from datetime import datetime, timedelta

from ..models import Page
from ..timeutil import iso, parse_time
from .http import HttpClient, SourceError, Transport

# Alertmanager's default PagerDuty description: "[FIRING:2] AlertName (label values ...)"
DEFAULT_RULE_PATTERN = r"^\[(?:FIRING|RESOLVED)(?::\d+)?\]\s+([^\s(]+)"
PAGE_SIZE = 100
MAX_OFFSET = 10000  # PagerDuty's classic pagination stops here


class PagerDutyClient:
    def __init__(
        self, token: str, url: str = "https://api.pagerduty.com", transport: Transport | None = None
    ):
        self.http = HttpClient(
            url,
            headers={
                "Authorization": f"Token token={token}",
                "Accept": "application/vnd.pagerduty+json;version=2",
            },
            transport=transport,
        )

    @classmethod
    def from_config(cls, conf: dict, transport: Transport | None = None) -> PagerDutyClient:
        env = conf.get("token_env", "PAGERDUTY_API_TOKEN")
        token = os.environ.get(env)
        if not token:
            raise SourceError(f"environment variable {env} is not set (a read-only PagerDuty key)")
        return cls(token, conf.get("url", "https://api.pagerduty.com"), transport=transport)

    def paginate(self, path: str, key: str, params: list[tuple[str, object]]) -> list[dict]:
        out: list[dict] = []
        offset = 0
        while True:
            body = self.http.get_json(
                path, params + [("limit", PAGE_SIZE), ("offset", offset), ("total", "false")]
            )
            out.extend(body.get(key, []))
            if not body.get("more"):
                return out
            offset += PAGE_SIZE
            if offset >= MAX_OFFSET:
                raise SourceError(
                    f"PagerDuty {path}: more than {MAX_OFFSET} results; narrow the window "
                    "or set sources.pagerduty.service_ids"
                )


def rule_from_title(title: str, pattern: str = DEFAULT_RULE_PATTERN) -> str:
    match = re.search(pattern, title or "")
    if match:
        return match.group(1)
    return (title or "").strip()


def ingest_pagerduty(
    conf: dict,
    window_start: datetime,
    window_end: datetime,
    client: PagerDutyClient | None = None,
) -> list[Page]:
    if (window_end - window_start) > timedelta(days=180):
        raise SourceError("PagerDuty allows at most 180 days per request; shorten the window")
    client = client or PagerDutyClient.from_config(conf)
    pattern = conf.get("rule_pattern", DEFAULT_RULE_PATTERN)
    params: list[tuple[str, object]] = [
        ("since", iso(window_start)),
        ("until", iso(window_end)),
        ("time_zone", "UTC"),
    ]
    for service_id in conf.get("service_ids", []) or []:
        params.append(("service_ids[]", service_id))
    incidents = client.paginate("/incidents", "incidents", params)

    # Acks and notes can land after the window closes; read a day past it.
    log_params: list[tuple[str, object]] = [
        ("since", iso(window_start)),
        ("until", iso(window_end + timedelta(days=1))),
        ("time_zone", "UTC"),
        ("is_overview", "false"),
    ]
    entries = client.paginate("/log_entries", "log_entries", log_params)
    acks: dict[str, datetime] = {}
    resolves: dict[str, datetime] = {}
    notes: dict[str, list[str]] = {}
    for entry in entries:
        incident_id = (entry.get("incident") or {}).get("id")
        created = parse_time(entry.get("created_at"))
        if not incident_id or created is None:
            continue
        kind = entry.get("type", "")
        if kind == "acknowledge_log_entry":
            if incident_id not in acks or created < acks[incident_id]:
                acks[incident_id] = created
        elif kind == "resolve_log_entry":
            if incident_id not in resolves or created < resolves[incident_id]:
                resolves[incident_id] = created
        elif kind == "annotate_log_entry":
            summary = (entry.get("channel") or {}).get("summary") or entry.get("summary") or ""
            notes.setdefault(incident_id, []).append(summary)

    pages = []
    for inc in incidents:
        created = parse_time(inc.get("created_at"))
        if created is None:
            continue
        teams = inc.get("teams") or []
        pages.append(
            Page(
                page_id=inc["id"],
                rule=rule_from_title(inc.get("title", ""), pattern),
                title=inc.get("title", ""),
                service=(inc.get("service") or {}).get("summary", ""),
                team=teams[0].get("summary", "") if teams else "",
                created=created,
                acknowledged=acks.get(inc["id"]),
                resolved=resolves.get(inc["id"]) or parse_time(inc.get("resolved_at")),
                urgency=inc.get("urgency", ""),
                notes=notes.get(inc["id"], []),
            )
        )
    pages.sort(key=lambda p: (p.created, p.page_id))
    return pages
