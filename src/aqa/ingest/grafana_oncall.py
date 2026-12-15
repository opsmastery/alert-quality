"""Grafana OnCall / Grafana IRM public API v1: alert groups (pages). Read-only.

Works with Grafana Cloud IRM and self-hosted OnCall. See docs/sources.md.
"""

from __future__ import annotations

import os
from datetime import datetime

from ..models import Page
from ..timeutil import parse_time
from .http import HttpClient, SourceError, Transport
from .pagerduty import DEFAULT_RULE_PATTERN, rule_from_title

MAX_PAGES = 1000


class GrafanaOnCallClient:
    def __init__(
        self,
        url: str,
        token: str,
        grafana_url: str = "",
        transport: Transport | None = None,
    ):
        headers = {"Authorization": token}
        if grafana_url:
            # Service account tokens also need the Grafana stack URL.
            headers["X-Grafana-URL"] = grafana_url
        self.http = HttpClient(url, headers=headers, transport=transport)
        self.base = url.rstrip("/")

    def follow(self, next_url: str):
        """GET a ``next`` link, only if it points at the configured API (the token goes with it)."""
        if not next_url.startswith(self.base + "/"):
            raise SourceError("Grafana OnCall: a `next` link points outside the configured url")
        return self.http.get_json(next_url[len(self.base) :])

    @classmethod
    def from_config(cls, conf: dict, transport: Transport | None = None) -> GrafanaOnCallClient:
        if not conf.get("url"):
            raise SourceError(
                "sources.grafana_oncall.url is required (the OnCall API URL from its settings page)"
            )
        env = conf.get("token_env", "GRAFANA_ONCALL_TOKEN")
        token = os.environ.get(env)
        if not token:
            raise SourceError(f"environment variable {env} is not set (a read-only OnCall token)")
        return cls(conf["url"], token, conf.get("grafana_url", ""), transport=transport)


def _label(group: dict, name: str) -> str:
    """A label from the last alert's payload (Alertmanager sends ``labels``), else group labels."""
    payload = (group.get("last_alert") or {}).get("payload") or {}
    for key in ("labels", "commonLabels", "groupLabels"):
        labels = payload.get(key)
        if isinstance(labels, dict) and labels.get(name):
            return str(labels[name])
    for item in group.get("labels") or []:
        if (item.get("key") or {}).get("name") == name:
            return (item.get("value") or {}).get("name", "")
    return ""


def _fmt(ts: datetime) -> str:
    return ts.strftime("%Y-%m-%dT%H:%M:%S")


def ingest_grafana_oncall(
    conf: dict,
    window_start: datetime,
    window_end: datetime,
    client: GrafanaOnCallClient | None = None,
) -> list[Page]:
    client = client or GrafanaOnCallClient.from_config(conf)
    pattern = conf.get("rule_pattern", DEFAULT_RULE_PATTERN)
    params: list[tuple[str, object]] = [("started_at", f"{_fmt(window_start)}_{_fmt(window_end)}")]
    for integration in conf.get("integration_ids", []) or []:
        params.append(("integration_id", integration))
    groups: list[dict] = []
    body = client.http.get_json("/api/v1/alert_groups/", params)
    for _ in range(MAX_PAGES):
        groups.extend(body.get("results", []))
        if not body.get("next"):
            break
        body = client.follow(body["next"])
    else:
        raise SourceError("Grafana OnCall: too many alert groups; narrow the window")

    pages = []
    for group in groups:
        created = parse_time(group.get("created_at"))
        if created is None or not (window_start <= created < window_end):
            continue
        notes: list[str] = []
        if conf.get("notes"):
            body = client.http.get_json(
                "/api/v1/resolution_notes/", [("alert_group_id", group["id"])]
            )
            notes = [n.get("text", "") for n in body.get("results", [])]
        title = group.get("title") or ""
        rule = _label(group, "alertname") or rule_from_title(title, pattern)
        pages.append(
            Page(
                page_id=group["id"],
                rule=rule,
                title=title,
                service=_label(group, "service") or _label(group, "service_name"),
                team=_label(group, "team"),
                created=created,
                acknowledged=parse_time(group.get("acknowledged_at")),
                resolved=parse_time(group.get("resolved_at")),
                urgency="",
                notes=notes,
                source="grafana_oncall",
            )
        )
    pages.sort(key=lambda p: (p.created, p.page_id))
    return pages
