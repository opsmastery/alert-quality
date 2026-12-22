"""Ingest: read every configured source (read-only) into one analysis store.

If any source fails, ingest fails and the store is left without a window, so a later
``aqa report`` refuses to run on half the data.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

from ..config import Config, ConfigError
from ..store import Store
from ..timeutil import UTC, iso, parse_duration, parse_time
from .alertmanager import ingest_silences, read_webhook_archive, receivers_by_integration
from .dynatrace import DynatraceClient, read_detectors, read_problems
from .files import read_evidence, read_incidents_csv
from .grafana_oncall import GrafanaOnCallClient, ingest_grafana_oncall
from .http import SourceError
from .incident_io import IncidentIoClient, ingest_incident_io
from .opsgenie import OpsgenieClient, ingest_opsgenie
from .pagerduty import PagerDutyClient, ingest_pagerduty
from .prometheus import PrometheusClient, ingest_alerts, ingest_delivery_failures

__all__ = ["IngestSummary", "SourceError", "resolve_window", "run_ingest"]


@dataclass
class IngestSummary:
    window_start: datetime
    window_end: datetime
    counts: dict[str, int] = field(default_factory=dict)
    sources: list[str] = field(default_factory=list)


def resolve_window(
    cfg: Config,
    since: str | None = None,
    until: str | None = None,
    days: float | None = None,
    now: datetime | None = None,
) -> tuple[datetime, datetime]:
    """Work out the analysis window from flags, then config. ``now`` is only the last resort."""
    win = cfg.get("window") or {}
    end = parse_time(until or win.get("until"))
    if end is None:
        now = now or datetime.now(tz=UTC)
        end = now.replace(second=0, microsecond=0)
    start = parse_time(since or win.get("since"))
    if start is None:
        span = days if days is not None else win.get("days", 30)
        start = end - timedelta(days=float(span))
    if start >= end:
        raise ConfigError("window start must be before its end")
    return start, end


def run_ingest(
    cfg: Config,
    store: Store,
    window_start: datetime,
    window_end: datetime,
    prometheus: PrometheusClient | None = None,
    pagerduty: PagerDutyClient | None = None,
    alertmanager_transport=None,
    opsgenie: OpsgenieClient | None = None,
    grafana_oncall: GrafanaOnCallClient | None = None,
    incident_io: IncidentIoClient | None = None,
    dynatrace: DynatraceClient | None = None,
) -> IngestSummary:
    sources_conf = cfg.get("sources") or {}
    summary = IngestSummary(window_start, window_end)
    store.reset()

    prom_conf = sources_conf.get("prometheus")
    if prometheus is None and prom_conf:
        prometheus = PrometheusClient.from_config(
            prom_conf, max_points=int(cfg.get("backtest", "max_points_per_query"))
        )
    step = parse_duration((prom_conf or {}).get("step", "60s"))

    # Firings: the webhook archive when there is one, else the Prometheus ALERTS series.
    if sources_conf.get("alertmanager_archive"):
        firings = read_webhook_archive(
            cfg.paths(sources_conf["alertmanager_archive"]), window_start, window_end
        )
        summary.sources.append("alertmanager_archive")
    elif prometheus is not None:
        firings = ingest_alerts(
            prometheus, window_start, window_end, step, (prom_conf or {}).get("alerts_query")
        )
        summary.sources.append("prometheus_alerts")
    else:
        firings = []
    store.add_firings(firings)
    summary.counts["firings"] = len(firings)

    if prometheus is not None:
        receivers = None
        if sources_conf.get("alertmanager"):
            receivers = receivers_by_integration(
                sources_conf["alertmanager"], transport=alertmanager_transport
            )
        failures = ingest_delivery_failures(prometheus, window_start, window_end, receivers)
        store.set_delivery_failures(failures)
        summary.sources.append("prometheus_delivery")
        summary.counts["delivery_failures"] = len(failures)

    if sources_conf.get("pagerduty") is not None or pagerduty is not None:
        pages = ingest_pagerduty(
            sources_conf.get("pagerduty") or {}, window_start, window_end, client=pagerduty
        )
        store.add_pages(pages)
        summary.sources.append("pagerduty")
        summary.counts["pages"] = len(pages)
    if sources_conf.get("opsgenie") is not None or opsgenie is not None:
        pages = ingest_opsgenie(
            sources_conf.get("opsgenie") or {}, window_start, window_end, client=opsgenie
        )
        store.add_pages(pages)
        summary.sources.append("opsgenie")
        summary.counts["pages"] = summary.counts.get("pages", 0) + len(pages)
    if sources_conf.get("grafana_oncall") is not None or grafana_oncall is not None:
        pages = ingest_grafana_oncall(
            sources_conf.get("grafana_oncall") or {},
            window_start,
            window_end,
            client=grafana_oncall,
        )
        store.add_pages(pages)
        summary.sources.append("grafana_oncall")
        summary.counts["pages"] = summary.counts.get("pages", 0) + len(pages)

    evidence = []
    if sources_conf.get("alertmanager"):
        silences = ingest_silences(
            sources_conf["alertmanager"], window_start, window_end, transport=alertmanager_transport
        )
        evidence.extend(silences)
        summary.sources.append("alertmanager_silences")
        summary.counts["silences"] = len(silences)
    if sources_conf.get("evidence"):
        feed = read_evidence(cfg.paths(sources_conf["evidence"]))
        evidence.extend(feed)
        summary.sources.append("evidence")
        summary.counts["evidence"] = len(feed)
    evidence.sort(key=lambda e: (e.time, e.kind, e.ref))
    store.add_evidence(evidence)

    if sources_conf.get("incidents_csv"):
        incidents = read_incidents_csv(cfg.path(sources_conf["incidents_csv"]))
        incidents = [
            i
            for i in incidents
            if i.start < window_end and (i.end is None or i.end >= window_start)
        ]
        store.add_incidents(incidents)
        summary.sources.append("incidents_csv")
        summary.counts["incidents"] = len(incidents)
    if sources_conf.get("incident_io") is not None or incident_io is not None:
        incidents = ingest_incident_io(
            sources_conf.get("incident_io") or {}, window_start, window_end, client=incident_io
        )
        store.add_incidents(incidents)
        summary.sources.append("incident_io")
        summary.counts["incidents"] = summary.counts.get("incidents", 0) + len(incidents)

    dt_conf = sources_conf.get("dynatrace")
    if dt_conf is not None or dynatrace is not None:
        dt_conf = dt_conf or {}
        dynatrace = dynatrace or DynatraceClient.from_config(dt_conf)
        detectors = read_detectors(dt_conf, client=dynatrace)
        store.add_remote_rules(detectors)
        summary.sources.append("dynatrace_detectors")
        summary.counts["remote_rules"] = len(detectors)
        if dt_conf.get("problems", True):
            problems = read_problems(dt_conf, window_start, window_end, detectors, client=dynatrace)
            store.add_firings(problems)
            summary.sources.append("dynatrace_problems")
            summary.counts["firings"] = summary.counts.get("firings", 0) + len(problems)
            summary.counts["dynatrace_queries"] = dynatrace.log.queries
            summary.counts["dynatrace_scanned_bytes"] = dynatrace.log.scanned_bytes

    if not summary.sources:
        raise ConfigError("no sources configured: set at least one under `sources:` in aqa.yaml")

    # The window is written last: a store without it is an unfinished ingest.
    store.set_meta("sources", summary.sources)
    store.set_meta("counts", summary.counts)
    store.set_meta("window", {"start": window_start.isoformat(), "end": window_end.isoformat()})
    store.set_meta("window_iso", {"start": iso(window_start), "end": iso(window_end)})
    return summary
