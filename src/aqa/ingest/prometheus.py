"""Prometheus: the ALERTS series, Alertmanager delivery failures, and range queries."""

from __future__ import annotations

import math
import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from ..models import DeliveryFailure, Firing, label_fingerprint
from ..timeutil import UTC, format_duration
from .http import HttpClient, SourceError, Transport


@dataclass
class Series:
    labels: dict[str, str]
    samples: list[tuple[float, float]] = field(default_factory=list)  # (unix seconds, value)

    @property
    def key(self) -> tuple[tuple[str, str], ...]:
        return tuple(sorted((k, v) for k, v in self.labels.items() if k != "__name__"))


class PrometheusClient:
    """Read-only Prometheus HTTP API client. Range queries are chunked to the point limit."""

    def __init__(
        self,
        url: str,
        token: str | None = None,
        transport: Transport | None = None,
        max_points: int = 11000,
    ):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        self.http = HttpClient(url, headers=headers, transport=transport)
        self.max_points = max_points
        self.queries = 0

    @classmethod
    def from_config(cls, conf: dict, max_points: int = 11000, transport: Transport | None = None):
        token = None
        if conf.get("token_env"):
            token = os.environ.get(conf["token_env"])
            if not token:
                raise SourceError(f"environment variable {conf['token_env']} is not set")
        return cls(conf["url"], token=token, transport=transport, max_points=max_points)

    def _data(self, path: str, params: list[tuple[str, object]]) -> dict:
        self.queries += 1
        body = self.http.get_json(path, params)
        if body.get("status") != "success":
            raise SourceError(f"Prometheus {path}: {body.get('errorType')}: {body.get('error')}")
        return body["data"]

    def query(self, expr: str, at: datetime) -> list[Series]:
        data = self._data("/api/v1/query", [("query", expr), ("time", at.timestamp())])
        if data.get("resultType") != "vector":
            raise SourceError(
                f"expected an instant vector from {expr!r}, got {data.get('resultType')}"
            )
        return [
            Series(r["metric"], [(float(r["value"][0]), float(r["value"][1]))])
            for r in data["result"]
        ]

    def query_range(self, expr: str, start: datetime, end: datetime, step: float) -> list[Series]:
        """Run one logical range query, split into chunks under the server's point limit."""
        chunk = step * (self.max_points - 1)
        merged: dict[tuple, Series] = {}
        t = start.timestamp()
        stop = end.timestamp()
        while t <= stop:
            chunk_end = min(t + chunk, stop)
            data = self._data(
                "/api/v1/query_range",
                [("query", expr), ("start", t), ("end", chunk_end), ("step", f"{step:g}s")],
            )
            if data.get("resultType") != "matrix":
                raise SourceError(f"expected a range vector from {expr!r}")
            for r in data["result"]:
                s = Series(r["metric"])
                series = merged.setdefault(s.key, s)
                last = series.samples[-1][0] if series.samples else -math.inf
                for ts, val in r["values"]:
                    ts = float(ts)
                    if ts > last:
                        series.samples.append((ts, float(val)))
                        last = ts
            t = chunk_end + step
        return [merged[k] for k in sorted(merged)]


def firings_from_alerts_series(series: list[Series], step: float) -> list[Firing]:
    """Turn ``ALERTS{alertstate="firing"}`` samples into firing intervals.

    A gap longer than 1.5 steps ends an interval. The end is the first missing step.
    """
    out: list[Firing] = []
    for s in series:
        labels = {k: v for k, v in s.labels.items() if k not in ("__name__", "alertstate")}
        rule = labels.get("alertname", "")
        fp = label_fingerprint(labels)
        start = prev = None
        for ts, _ in s.samples:
            if start is None:
                start = prev = ts
                continue
            if ts - prev > step * 1.5:
                out.append(_firing(rule, fp, labels, start, prev + step))
                start = ts
            prev = ts
        if start is not None:
            out.append(_firing(rule, fp, labels, start, prev + step))
    out.sort(key=lambda f: (f.start, f.rule, f.fingerprint))
    return out


def _firing(rule, fp, labels, start, end) -> Firing:
    return Firing(
        rule=rule,
        fingerprint=fp,
        labels=dict(labels),
        start=datetime.fromtimestamp(start, tz=UTC),
        end=datetime.fromtimestamp(end, tz=UTC),
        source="prometheus",
    )


def ingest_alerts(
    client: PrometheusClient, start: datetime, end: datetime, step: float, query: str | None = None
) -> list[Firing]:
    expr = query or 'ALERTS{alertstate="firing"}'
    return firings_from_alerts_series(client.query_range(expr, start, end, step), step)


def ingest_delivery_failures(
    client: PrometheusClient,
    start: datetime,
    end: datetime,
    receivers: dict[str, list[str]] | None = None,
) -> list[DeliveryFailure]:
    """Failed Alertmanager notifications per integration over the window.

    An alert firing into a failing receiver is silent, so these go to the top of the report.
    When the metrics carry no ``receiver_name``, ``receivers`` (integration to receiver names,
    from the Alertmanager config) names it: one receiver on that integration is named outright,
    several are listed as ``one of: a, b``.
    """
    window = format_duration((end - start).total_seconds())
    failed = client.query(
        f"sum by (integration, receiver_name) "
        f"(increase(alertmanager_notifications_failed_total[{window}]))",
        end,
    )
    total = client.query(
        f"sum by (integration, receiver_name) (increase(alertmanager_notifications_total[{window}]))",
        end,
    )
    totals = {
        (s.labels.get("integration", ""), s.labels.get("receiver_name", "")): s.samples[0][1]
        for s in total
    }
    out = []
    for s in failed:
        value = s.samples[0][1]
        if value <= 0 or math.isnan(value):
            continue
        key = (s.labels.get("integration", ""), s.labels.get("receiver_name", ""))
        receiver = key[1] or _receiver_from_config(key[0], receivers)
        out.append(DeliveryFailure(key[0], receiver, round(value, 2), totals.get(key)))
    out.sort(key=lambda d: (-d.failed, d.integration, d.receiver))
    return out


UNNAMED_RECEIVER = "one of: "


def _receiver_from_config(integration: str, receivers: dict[str, list[str]] | None) -> str:
    names = (receivers or {}).get(integration) or []
    if len(names) == 1:
        return names[0]
    if names:
        return UNNAMED_RECEIVER + ", ".join(names)
    return ""


def window_steps(start: datetime, end: datetime, step: float) -> int:
    return int((end - start) / timedelta(seconds=step)) + 1
