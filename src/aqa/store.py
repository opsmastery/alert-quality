"""The analysis store: one DuckDB file per analysis."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

import duckdb

from .models import DeliveryFailure, Evidence, Firing, Incident, Page, RemoteRule
from .timeutil import UTC

SCHEMA_VERSION = 1

_DDL = """
CREATE TABLE IF NOT EXISTS meta (key VARCHAR PRIMARY KEY, value VARCHAR);
CREATE TABLE IF NOT EXISTS firings (
    rule VARCHAR, fingerprint VARCHAR, labels VARCHAR, start_ts TIMESTAMP, end_ts TIMESTAMP,
    source VARCHAR, receiver VARCHAR);
CREATE TABLE IF NOT EXISTS pages (
    page_id VARCHAR, rule VARCHAR, title VARCHAR, service VARCHAR, team VARCHAR,
    created_ts TIMESTAMP, ack_ts TIMESTAMP, resolved_ts TIMESTAMP, urgency VARCHAR,
    notes VARCHAR, source VARCHAR);
CREATE TABLE IF NOT EXISTS incidents (
    incident_id VARCHAR, name VARCHAR, start_ts TIMESTAMP, end_ts TIMESTAMP, service VARCHAR,
    team VARCHAR, source VARCHAR);
ALTER TABLE incidents ADD COLUMN IF NOT EXISTS detected_ts TIMESTAMP;
CREATE TABLE IF NOT EXISTS evidence (
    ts TIMESTAMP, kind VARCHAR, service VARCHAR, team VARCHAR, rule VARCHAR,
    fingerprint VARCHAR, ref VARCHAR, text VARCHAR, project VARCHAR, end_ts TIMESTAMP,
    matchers VARCHAR, source VARCHAR);
CREATE TABLE IF NOT EXISTS delivery_failures (
    integration VARCHAR, receiver VARCHAR, failed DOUBLE, total DOUBLE);
CREATE TABLE IF NOT EXISTS remote_rules (
    rule VARCHAR, source VARCHAR, object_id VARCHAR, created_ts TIMESTAMP, modified_ts TIMESTAMP,
    body VARCHAR);
"""


def _naive(ts: datetime | None) -> datetime | None:
    # DuckDB TIMESTAMP is naive; everything stored is UTC.
    return ts.astimezone(UTC).replace(tzinfo=None) if ts else None


def _aware(ts: datetime | None) -> datetime | None:
    return ts.replace(tzinfo=UTC) if ts else None


@dataclass
class Dataset:
    """Everything one analysis reads, loaded from the store."""

    window_start: datetime
    window_end: datetime
    sources: list[str]
    firings: list[Firing] = field(default_factory=list)
    pages: list[Page] = field(default_factory=list)
    incidents: list[Incident] = field(default_factory=list)
    evidence: list[Evidence] = field(default_factory=list)
    delivery_failures: list[DeliveryFailure] | None = None
    remote_rules: list[RemoteRule] = field(default_factory=list)

    @property
    def days(self) -> float:
        return (self.window_end - self.window_start).total_seconds() / 86400.0


class Store:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = duckdb.connect(str(self.path))
        self.conn.execute(_DDL)

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> Store:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # ---- meta -----------------------------------------------------------------------------
    def set_meta(self, key: str, value) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO meta VALUES (?, ?)", [key, json.dumps(value, sort_keys=True)]
        )

    def get_meta(self, key: str, default=None):
        row = self.conn.execute("SELECT value FROM meta WHERE key = ?", [key]).fetchone()
        return json.loads(row[0]) if row else default

    def reset(self) -> None:
        """Clear a previous ingest so a re-run never mixes two windows."""
        for table in (
            "meta",
            "firings",
            "pages",
            "incidents",
            "evidence",
            "delivery_failures",
            "remote_rules",
        ):
            self.conn.execute(f"DELETE FROM {table}")

    # ---- writes ---------------------------------------------------------------------------
    def add_firings(self, firings: list[Firing]) -> None:
        if firings:
            self.conn.executemany(
                "INSERT INTO firings VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    [
                        f.rule,
                        f.fingerprint,
                        json.dumps(f.labels, sort_keys=True),
                        _naive(f.start),
                        _naive(f.end),
                        f.source,
                        f.receiver,
                    ]
                    for f in firings
                ],
            )

    def add_pages(self, pages: list[Page]) -> None:
        if pages:
            self.conn.executemany(
                "INSERT INTO pages VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    [
                        p.page_id,
                        p.rule,
                        p.title,
                        p.service,
                        p.team,
                        _naive(p.created),
                        _naive(p.acknowledged),
                        _naive(p.resolved),
                        p.urgency,
                        json.dumps(p.notes),
                        p.source,
                    ]
                    for p in pages
                ],
            )

    def add_incidents(self, incidents: list[Incident]) -> None:
        if incidents:
            self.conn.executemany(
                "INSERT INTO incidents (incident_id, name, start_ts, end_ts, service, team, source, "
                "detected_ts) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    [
                        i.incident_id,
                        i.name,
                        _naive(i.start),
                        _naive(i.end),
                        i.service,
                        i.team,
                        i.source,
                        _naive(i.detected),
                    ]
                    for i in incidents
                ],
            )

    def add_evidence(self, evidence: list[Evidence]) -> None:
        if evidence:
            self.conn.executemany(
                "INSERT INTO evidence VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    [
                        _naive(e.time),
                        e.kind,
                        e.service,
                        e.team,
                        e.rule,
                        e.fingerprint,
                        e.ref,
                        e.text,
                        e.project,
                        _naive(e.end),
                        json.dumps(e.matchers, sort_keys=True),
                        e.source,
                    ]
                    for e in evidence
                ],
            )

    def add_remote_rules(self, rules: list[RemoteRule]) -> None:
        if rules:
            skip = ("rule", "source", "object_id", "created", "modified")
            self.conn.executemany(
                "INSERT INTO remote_rules VALUES (?, ?, ?, ?, ?, ?)",
                [
                    [
                        r.rule,
                        r.source,
                        r.object_id,
                        _naive(r.created),
                        _naive(r.modified),
                        json.dumps(
                            {k: v for k, v in asdict(r).items() if k not in skip}, sort_keys=True
                        ),
                    ]
                    for r in rules
                ],
            )

    def set_delivery_failures(self, failures: list[DeliveryFailure]) -> None:
        self.conn.execute("DELETE FROM delivery_failures")
        if failures:
            self.conn.executemany(
                "INSERT INTO delivery_failures VALUES (?, ?, ?, ?)",
                [[d.integration, d.receiver, d.failed, d.total] for d in failures],
            )
        self.set_meta("delivery_failures_checked", True)

    # ---- reads ----------------------------------------------------------------------------
    def load(self) -> Dataset:
        window = self.get_meta("window")
        if not window:
            raise ValueError(f"{self.path}: no ingest found; run `aqa ingest` first")
        ds = Dataset(
            window_start=datetime.fromisoformat(window["start"]),
            window_end=datetime.fromisoformat(window["end"]),
            sources=self.get_meta("sources", []),
        )
        for row in self.conn.execute(
            "SELECT rule, fingerprint, labels, start_ts, end_ts, source, receiver FROM firings "
            "ORDER BY start_ts, rule, fingerprint"
        ).fetchall():
            ds.firings.append(
                Firing(
                    row[0],
                    row[1],
                    json.loads(row[2]),
                    _aware(row[3]),
                    _aware(row[4]),
                    row[5],
                    row[6],
                )
            )
        for row in self.conn.execute("SELECT * FROM pages ORDER BY created_ts, page_id").fetchall():
            ds.pages.append(
                Page(
                    page_id=row[0],
                    rule=row[1],
                    title=row[2],
                    service=row[3],
                    team=row[4],
                    created=_aware(row[5]),
                    acknowledged=_aware(row[6]),
                    resolved=_aware(row[7]),
                    urgency=row[8],
                    notes=json.loads(row[9]),
                    source=row[10],
                )
            )
        for row in self.conn.execute(
            "SELECT incident_id, name, start_ts, end_ts, service, team, source, detected_ts "
            "FROM incidents ORDER BY start_ts, incident_id"
        ).fetchall():
            ds.incidents.append(
                Incident(
                    row[0],
                    row[1],
                    _aware(row[2]),
                    _aware(row[3]),
                    row[4],
                    row[5],
                    row[6],
                    _aware(row[7]),
                )
            )
        for row in self.conn.execute("SELECT * FROM evidence ORDER BY ts, kind, ref").fetchall():
            ds.evidence.append(
                Evidence(
                    time=_aware(row[0]),
                    kind=row[1],
                    service=row[2],
                    team=row[3],
                    rule=row[4],
                    fingerprint=row[5],
                    ref=row[6],
                    text=row[7],
                    project=row[8],
                    end=_aware(row[9]),
                    matchers=json.loads(row[10]),
                    source=row[11],
                )
            )
        if self.get_meta("delivery_failures_checked", False):
            ds.delivery_failures = [
                DeliveryFailure(*row)
                for row in self.conn.execute(
                    "SELECT * FROM delivery_failures ORDER BY failed DESC, integration, receiver"
                ).fetchall()
            ]
        for row in self.conn.execute(
            "SELECT rule, source, object_id, created_ts, modified_ts, body FROM remote_rules "
            "ORDER BY source, rule, object_id"
        ).fetchall():
            ds.remote_rules.append(
                RemoteRule(
                    rule=row[0],
                    source=row[1],
                    object_id=row[2],
                    created=_aware(row[3]),
                    modified=_aware(row[4]),
                    **json.loads(row[5]),
                )
            )
        return ds
