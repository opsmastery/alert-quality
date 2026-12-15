"""Opsgenie Alert API v2: alerts (pages), with ack and close times from each alert's report.

Read-only. Opsgenie shuts down on April 5, 2027; this source is here so teams can analyze their
history before they move. See docs/sources.md.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta

from ..models import Page
from ..timeutil import parse_time
from .http import HttpClient, SourceError, Transport
from .pagerduty import DEFAULT_RULE_PATTERN, rule_from_title

PAGE_SIZE = 100
MAX_RESULTS = 20000  # Opsgenie: offset + limit must be lower than 20,000


class OpsgenieClient:
    def __init__(
        self, key: str, url: str = "https://api.opsgenie.com", transport: Transport | None = None
    ):
        self.http = HttpClient(
            url, headers={"Authorization": f"GenieKey {key}"}, transport=transport
        )

    @classmethod
    def from_config(cls, conf: dict, transport: Transport | None = None) -> OpsgenieClient:
        env = conf.get("token_env", "OPSGENIE_API_KEY")
        key = os.environ.get(env)
        if not key:
            raise SourceError(
                f"environment variable {env} is not set (an Opsgenie API key with read access)"
            )
        return cls(key, conf.get("url", "https://api.opsgenie.com"), transport=transport)


def _ms(ts: datetime) -> int:
    return int(ts.timestamp() * 1000)


def _after(created: datetime, value) -> datetime | None:
    """``report.ackTime`` / ``closeTime``: milliseconds after creation. An epoch value is accepted."""
    if not value:
        return None
    value = float(value)
    if value > 1e12:  # an epoch timestamp in ms, not a duration
        return datetime.fromtimestamp(value / 1000, tz=created.tzinfo)
    return created + timedelta(milliseconds=value)


def ingest_opsgenie(
    conf: dict,
    window_start: datetime,
    window_end: datetime,
    client: OpsgenieClient | None = None,
) -> list[Page]:
    client = client or OpsgenieClient.from_config(conf)
    pattern = conf.get("rule_pattern", DEFAULT_RULE_PATTERN)
    query = f"createdAt >= {_ms(window_start)} AND createdAt < {_ms(window_end)}"
    if conf.get("query"):
        query = f"({conf['query']}) AND {query}"

    teams = {
        t["id"]: t.get("name", t["id"]) for t in client.http.get_json("/v2/teams").get("data", [])
    }

    alerts: list[dict] = []
    offset = 0
    while True:
        body = client.http.get_json(
            "/v2/alerts",
            [
                ("query", query),
                ("offset", offset),
                ("limit", PAGE_SIZE),
                ("sort", "createdAt"),
                ("order", "asc"),
            ],
        )
        batch = body.get("data", [])
        alerts.extend(batch)
        if len(batch) < PAGE_SIZE:
            break
        offset += PAGE_SIZE
        if offset + PAGE_SIZE >= MAX_RESULTS:  # the sum must stay below 20,000
            raise SourceError(
                f"Opsgenie /v2/alerts: more than {MAX_RESULTS} alerts; narrow the window "
                "or set sources.opsgenie.query"
            )

    pages = []
    for alert in alerts:
        created = parse_time(alert.get("createdAt"))
        if created is None or not (window_start <= created < window_end):
            continue
        report = alert.get("report") or {}
        ack = _after(created, report.get("ackTime"))
        closed = _after(created, report.get("closeTime"))
        notes: list[str] = []
        if conf.get("notes"):
            body = client.http.get_json(
                f"/v2/alerts/{alert['id']}/notes", [("identifierType", "id"), ("limit", 100)]
            )
            notes = [n.get("note", "") for n in body.get("data", [])]
        team_ids = [t.get("id") for t in alert.get("teams") or [] if t.get("id")]
        team_ids += [
            r.get("id")
            for r in alert.get("responders") or []
            if r.get("type") == "team" and r.get("id")
        ]
        service = ""
        prefix = conf.get("service_tag_prefix", "service:")
        for tag in alert.get("tags") or []:
            if prefix and tag.startswith(prefix):
                service = tag[len(prefix) :]
                break
        message = alert.get("message", "")
        pages.append(
            Page(
                page_id=alert["id"],
                rule=rule_from_title(message, pattern),
                title=message,
                service=service,
                team=teams.get(team_ids[0], team_ids[0]) if team_ids else "",
                created=created,
                acknowledged=ack,
                resolved=closed,
                urgency=alert.get("priority", ""),
                notes=notes,
                source="opsgenie",
            )
        )
    pages.sort(key=lambda p: (p.created, p.page_id))
    return pages
