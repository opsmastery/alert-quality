"""File sources: the incident CSV and evidence files (JSON lines or CSV)."""

from __future__ import annotations

import csv
import json
from pathlib import Path

from ..models import EVIDENCE_KINDS, Evidence, Incident
from ..timeutil import parse_time
from .http import SourceError


def read_incidents_csv(path: Path) -> list[Incident]:
    """Read ``start,end,name`` rows (plus optional ``service``, ``team``, ``id``, ``detected``).

    This is the way in when there is no paging tool access yet: an export from postmortems or a
    tracker is enough.
    """
    out = []
    with path.open(newline="") as fh:
        reader = csv.DictReader(fh)
        missing = {"start", "end", "name"} - set(reader.fieldnames or [])
        if missing:
            raise SourceError(f"{path}: missing column(s): {', '.join(sorted(missing))}")
        for n, row in enumerate(reader, 2):
            try:
                start = parse_time(row["start"])
                end = parse_time(row["end"])
                detected = parse_time(row.get("detected") or None)
            except ValueError as exc:
                raise SourceError(f"{path}:{n}: {exc}") from exc
            if start is None:
                raise SourceError(f"{path}:{n}: empty start")
            if end is not None and end < start:
                raise SourceError(f"{path}:{n}: end is before start")
            out.append(
                Incident(
                    incident_id=(row.get("id") or f"csv-{n - 1}").strip(),
                    name=row["name"].strip(),
                    start=start,
                    end=end,
                    service=(row.get("service") or "").strip(),
                    team=(row.get("team") or "").strip(),
                    source="csv",
                    detected=detected,
                )
            )
    out.sort(key=lambda i: (i.start, i.incident_id))
    return out


def _evidence_rows(path: Path):
    if path.suffix == ".csv":
        with path.open(newline="") as fh:
            yield from csv.DictReader(fh)
        return
    for lineno, line in enumerate(path.read_text().splitlines(), 1):
        if line.strip():
            try:
                yield json.loads(line)
            except ValueError as exc:
                raise SourceError(f"{path}:{lineno}: not valid JSON") from exc


def read_evidence(paths: list[Path]) -> list[Evidence]:
    """Read evidence events: deploys, tickets, runbook runs, linked incidents, notes, silences.

    Each row needs ``time`` and ``kind`` and at least one of ``rule``, ``service`` or
    ``fingerprint`` so it can be matched to a page. See docs/policy.md.
    """
    out = []
    for path in paths:
        for n, row in enumerate(_evidence_rows(path), 1):
            kind = (row.get("kind") or "").strip()
            if kind not in EVIDENCE_KINDS:
                raise SourceError(
                    f"{path}:{n}: unknown kind {kind!r} (known: {', '.join(EVIDENCE_KINDS)})"
                )
            time = parse_time(row.get("time"))
            if time is None:
                raise SourceError(f"{path}:{n}: missing time")
            matchers = row.get("matchers") or {}
            if isinstance(matchers, str):
                matchers = json.loads(matchers) if matchers else {}
            if not (row.get("rule") or row.get("service") or row.get("fingerprint") or matchers):
                raise SourceError(
                    f"{path}:{n}: needs a rule, service, fingerprint or matchers to match"
                )
            out.append(
                Evidence(
                    time=time,
                    kind=kind,
                    service=row.get("service") or "",
                    team=row.get("team") or "",
                    rule=row.get("rule") or "",
                    fingerprint=row.get("fingerprint") or "",
                    ref=str(row.get("ref") or ""),
                    text=row.get("text") or "",
                    project=row.get("project") or "",
                    end=parse_time(row.get("end")),
                    matchers=matchers,
                    source=row.get("source") or path.name,
                )
            )
    out.sort(key=lambda e: (e.time, e.kind, e.ref))
    return out
