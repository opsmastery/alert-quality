"""PagerDuty REST API v2: incidents (pages) and log entries (acks, notes, resolves). Read-only."""

from __future__ import annotations

import math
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
MIN_SPLIT = timedelta(minutes=1)  # never split a window finer than this


class TooManyResults(SourceError):
    """A single request window holds more than PagerDuty's pagination can return."""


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
                raise TooManyResults(
                    f"PagerDuty {path}: more than {MAX_OFFSET} results; narrow the window "
                    "or set sources.pagerduty.service_ids"
                )

    def paginate_window(
        self,
        path: str,
        key: str,
        params: list[tuple[str, object]],
        start: datetime,
        end: datetime,
    ) -> list[dict]:
        """Read ``[start, end)``, halving the window whenever one holds too many results.

        Results are de-duplicated by id, since PagerDuty's window edges may overlap.
        """
        window = params + [("since", iso(start)), ("until", iso(end)), ("time_zone", "UTC")]
        try:
            return self.paginate(path, key, window)
        except TooManyResults:
            if end - start <= MIN_SPLIT:
                raise
        mid = start + (end - start) / 2
        seen: set[str] = set()
        out: list[dict] = []
        for item in self.paginate_window(path, key, params, start, mid) + self.paginate_window(
            path, key, params, mid, end
        ):
            item_id = item.get("id")
            if item_id is not None:
                if item_id in seen:
                    continue
                seen.add(item_id)
            out.append(item)
        return out

    def count(self, path: str, params: list[tuple[str, object]]) -> int:
        body = self.http.get_json(path, params + [("limit", 1), ("offset", 0), ("total", "true")])
        return int(body.get("total") or 0)


def rule_from_title(title: str, pattern: str = DEFAULT_RULE_PATTERN) -> str:
    match = re.search(pattern, title or "")
    if match:
        return match.group(1)
    return (title or "").strip()


def _log_entries(
    client: PagerDutyClient, incident_ids: list[str], start: datetime, end: datetime
) -> list[dict]:
    """Log entries (acks, notes, resolves) for these incidents only.

    The account-wide log can't be filtered by service, so aqa reads whichever is fewer
    requests: one per incident, or the whole log for the window. Either way only entries
    for ``incident_ids`` are kept.
    """
    if not incident_ids:
        return []
    wanted = set(incident_ids)
    detail: list[tuple[str, object]] = [("is_overview", "false")]
    # Acks and notes can land after the window closes; read a day past it.
    until = end + timedelta(days=1)
    window = detail + [("since", iso(start)), ("until", iso(until)), ("time_zone", "UTC")]
    total = client.count("/log_entries", window)
    if len(incident_ids) < math.ceil(total / PAGE_SIZE):
        entries: list[dict] = []
        for incident_id in incident_ids:
            for entry in client.paginate(
                f"/incidents/{incident_id}/log_entries", "log_entries", detail
            ):
                created = parse_time(entry.get("created_at"))
                if created is not None and created < until:
                    entries.append(entry)
    else:
        entries = client.paginate_window("/log_entries", "log_entries", detail, start, until)
    return [e for e in entries if (e.get("incident") or {}).get("id") in wanted]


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
        ("service_ids[]", service_id) for service_id in conf.get("service_ids", []) or []
    ]
    incidents = client.paginate_window("/incidents", "incidents", params, window_start, window_end)
    entries = _log_entries(client, [inc["id"] for inc in incidents], window_start, window_end)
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
