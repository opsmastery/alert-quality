"""Join firings, pages, evidence and incidents into one timeline per rule, then measure it."""

from __future__ import annotations

import bisect
import hashlib
import statistics
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from .config import Config
from .models import AUTHORLESS, STRONG_EVIDENCE_KINDS, Incident
from .policy import EvidenceIndex, Policy
from .store import Dataset
from .timeutil import iso, minutes, parse_duration

PAGING_SOURCES = ("pagerduty", "opsgenie", "grafana_oncall")


@dataclass
class PageEvent:
    """One firing, joined to its page (if any), its ack, notes and the policy verdict."""

    event_id: str
    rule: str
    team: str
    service: str
    fingerprint: str
    labels: dict[str, str]
    start: datetime
    end: datetime | None
    ack: datetime | None = None
    notes: list[str] = field(default_factory=list)
    paged: bool = True
    page_id: str = ""
    actioned: bool | None = None
    reasons: list[str] = field(default_factory=list)

    @property
    def duration_s(self) -> float | None:
        return (self.end - self.start).total_seconds() if self.end else None


@dataclass
class RuleStats:
    rule: str
    teams: list[str]
    services: list[str]
    instances: int
    firings: int
    pages: int
    actioned: int
    actionable_rate: float | None
    self_resolve_rate: float | None
    short_lived_rate: float | None
    flap_episodes: int
    median_tta_min: float | None
    after_hours_pages: int
    incidents_first: int
    incidents_late: int
    confidence: str
    expected: str | None
    score: int = 0
    grade: str = ""
    evidence: list[str] = field(default_factory=list)
    detection_class: str = ""  # "authorless": no person wrote a rule for it


@dataclass
class CoverageRow:
    incident: Incident
    first_rule: str | None
    first_alert: datetime | None
    rules: list[str]
    alerts: int = 0  # firings that matched the incident, across all rules

    @property
    def late(self) -> bool:
        """People noticed before the first alert (needs the incident's ``detected`` time)."""
        d = self.incident.detected
        return d is not None and self.first_alert is not None and self.first_alert > d

    @property
    def delay_min(self) -> float | None:
        if self.first_alert is None:
            return None
        return round(minutes(self.first_alert - self.incident.start), 1)


@dataclass
class TeamStats:
    team: str
    rules: int
    pages: int
    actioned: int
    noise_ratio: float | None
    after_hours_pages: int
    pages_per_shift: float
    missed_incidents: int
    incidents: int = 0
    alerts_per_incident: float | None = None  # mean alerts over this team's alerted incidents


@dataclass
class Analysis:
    dataset: Dataset
    events: list[PageEvent]
    rules: dict[str, RuleStats]
    teams: list[TeamStats]
    coverage: list[CoverageRow]
    paging_connected: bool
    evidence_connected: bool
    notes: list[str]

    def events_by_rule(self) -> dict[str, list[PageEvent]]:
        out: dict[str, list[PageEvent]] = defaultdict(list)
        for e in self.events:
            out[e.rule].append(e)
        return out


def _event_id(fingerprint: str, start: datetime) -> str:
    return f"{fingerprint}@{iso(start)}"


def join(ds: Dataset, cfg: Config) -> tuple[list[PageEvent], bool]:
    """Match each page to the firing of the same rule that started closest to it.

    Returns the events and whether a paging source was connected. With no paging source,
    every firing is treated as a page and acks are unknown.
    """
    paging = any(s in PAGING_SOURCES for s in ds.sources)
    within = timedelta(seconds=cfg.seconds("detectors", "page_match", "within"))
    events: list[PageEvent] = []
    # Per rule, firings sorted by start (ties by input order), so each page looks only at
    # the firings that started within `within` of it instead of every firing of the rule.
    by_rule: dict[str, list] = defaultdict(list)
    for index, f in enumerate(ds.firings):
        by_rule[f.rule].append((f.start, index, f))
    starts: dict[str, list[datetime]] = {}
    for rule, items in by_rule.items():
        items.sort(key=lambda item: (item[0], item[1]))
        starts[rule] = [item[0] for item in items]
    matched: set[int] = set()
    for page in ds.pages:
        best = None
        items = by_rule.get(page.rule, [])
        if items:
            lo = bisect.bisect_left(starts[page.rule], page.created - within)
            hi = bisect.bisect_right(starts[page.rule], page.created + within)
            for start, index, f in items[lo:hi]:
                if id(f) in matched:
                    continue
                # Closest start wins; on a tie, the firing that came first in the input.
                key = (abs(start - page.created), index)
                if best is None or key < best[0]:
                    best = (key, f)
        if best:
            f = best[1]
            matched.add(id(f))
            events.append(
                PageEvent(
                    event_id=page.page_id,
                    rule=page.rule,
                    team=f.team or page.team,
                    service=f.service or page.service,
                    fingerprint=f.fingerprint,
                    labels=f.labels,
                    start=f.start,
                    end=f.end or page.resolved,
                    ack=page.acknowledged,
                    notes=list(page.notes),
                    paged=True,
                    page_id=page.page_id,
                )
            )
        else:
            events.append(
                PageEvent(
                    event_id=page.page_id,
                    rule=page.rule,
                    team=page.team,
                    service=page.service,
                    fingerprint=f"page:{page.page_id}",
                    labels={"alertname": page.rule},
                    start=page.created,
                    end=page.resolved,
                    ack=page.acknowledged,
                    notes=list(page.notes),
                    paged=True,
                    page_id=page.page_id,
                )
            )
    for f in ds.firings:
        if id(f) in matched:
            continue
        events.append(
            PageEvent(
                event_id=_event_id(f.fingerprint, f.start),
                rule=f.rule,
                team=f.team,
                service=f.service,
                fingerprint=f.fingerprint,
                labels=f.labels,
                start=f.start,
                end=f.end,
                paged=not paging,
            )
        )
    events.sort(key=lambda e: (e.start, e.rule, e.event_id))
    return events, paging


def is_after_hours(ts: datetime, tz: ZoneInfo, start: time, end: time) -> bool:
    local = ts.astimezone(tz).time()
    if start <= end:
        return start <= local < end
    return local >= start or local < end


def _parse_hhmm(text: str) -> time:
    hh, mm = str(text).split(":")
    return time(int(hh), int(mm))


def flap_episodes(starts: list[datetime], cycles: int, within: timedelta) -> int:
    """Count separate bursts of ``cycles`` or more fire/resolve cycles inside ``within``."""
    episodes = 0
    i = 0
    n = len(starts)
    while i + cycles - 1 < n:
        j = i + cycles - 1
        if starts[j] - starts[i] <= within:
            episodes += 1
            # Skip to the end of this burst.
            k = j
            while k + 1 < n and starts[k + 1] - starts[i] <= within:
                k += 1
            i = k + 1
        else:
            i += 1
    return episodes


def _incident_matches(inc: Incident, e: PageEvent, lead: timedelta) -> bool:
    end = inc.end or (inc.start + timedelta(hours=1))
    if not (inc.start - lead <= e.start <= end):
        return False
    if inc.service and e.service and inc.service != e.service:
        return False
    return not (inc.team and e.team and inc.team != e.team)


def coverage(
    incidents: list[Incident], events: list[PageEvent], lead: timedelta
) -> list[CoverageRow]:
    rows = []
    for inc in incidents:
        hits = sorted(
            (e for e in events if _incident_matches(inc, e, lead)), key=lambda e: (e.start, e.rule)
        )
        rules = sorted({e.rule for e in hits})
        rows.append(
            CoverageRow(
                incident=inc,
                first_rule=hits[0].rule if hits else None,
                first_alert=hits[0].start if hits else None,
                rules=rules,
                alerts=len(hits),
            )
        )
    return rows


def grade(stats: RuleStats) -> tuple[int, str]:
    """A 0-100 score and a letter. The formula is documented in docs/metrics.md."""
    score = 100.0
    if stats.actionable_rate is not None:
        score -= (1.0 - stats.actionable_rate) * 50
    if stats.short_lived_rate is not None:
        score -= stats.short_lived_rate * 25
    if stats.flap_episodes:
        score -= 15
    if stats.incidents_first or stats.incidents_late:
        score += 10
    score = max(0, min(100, round(score)))
    for floor, letter in ((85, "A"), (70, "B"), (55, "C"), (40, "D")):
        if score >= floor:
            return score, letter
    return score, "F"


def analyze(ds: Dataset, cfg: Config) -> Analysis:
    policy = Policy(cfg)
    events, paging = join(ds, cfg)
    index = EvidenceIndex(ds.evidence)
    strong_feed = any(e.kind in STRONG_EVIDENCE_KINDS for e in ds.evidence)
    evidence_connected = "evidence" in ds.sources and strong_feed
    notes: list[str] = []
    if not paging:
        notes.append("No paging source connected: every firing is counted as a page; acks unknown.")
    if not evidence_connected:
        notes.append(
            "No action evidence feed (incidents, deploys, tickets, runbooks): actioned rates "
            "rest on acks and notes only, so no rule is recommended for deletion."
        )
    if not ds.incidents:
        notes.append(
            "No incident records: incident coverage and missed incidents are not measured."
        )

    for e in events:
        if not e.paged:
            continue
        if paging or evidence_connected:
            verdict = policy.evaluate(e, index)
            e.actioned, e.reasons = verdict.actioned, verdict.reasons
        else:
            e.actioned, e.reasons = None, ["no evidence sources connected"]

    tz = ZoneInfo(cfg.get("timezone") or "UTC")
    ah = cfg.get("after_hours") or {}
    ah_start, ah_end = _parse_hhmm(ah.get("start", "22:00")), _parse_hhmm(ah.get("end", "07:00"))
    det = cfg.get("detectors")
    short_max = parse_duration(det["self_resolving"]["max_duration"])
    flap_cycles = int(det["flapping"]["cycles"])
    flap_within = timedelta(seconds=parse_duration(det["flapping"]["within"]))
    lead = timedelta(seconds=cfg.seconds("backtest", "lead_time"))

    cov = coverage(ds.incidents, events, lead)
    first_count: dict[str, int] = defaultdict(int)
    late_count: dict[str, int] = defaultdict(int)
    for row in cov:
        for rule in row.rules:
            if rule == row.first_rule:
                first_count[rule] += 1
            else:
                late_count[rule] += 1

    if evidence_connected and paging:
        confidence = "high"
    elif evidence_connected or paging:
        confidence = "low"
    else:
        confidence = "unknown"

    by_rule: dict[str, list[PageEvent]] = defaultdict(list)
    for e in events:
        by_rule[e.rule].append(e)

    rules: dict[str, RuleStats] = {}
    for rule in sorted(by_rule):
        evs = by_rule[rule]
        pages = [e for e in evs if e.paged]
        actioned = sum(1 for e in pages if e.actioned)
        judged = [e for e in pages if e.actioned is not None]
        with_end = [e for e in evs if e.end is not None]
        short = sum(1 for e in with_end if e.duration_s <= short_max)
        acked = [e for e in pages if e.ack is not None]
        self_resolved = None
        if paging and pages:
            self_resolved = round(
                sum(1 for e in pages if e.end and (e.ack is None or e.end < e.ack)) / len(pages), 3
            )
        starts_by_fp: dict[str, list[datetime]] = defaultdict(list)
        for e in evs:
            starts_by_fp[e.fingerprint].append(e.start)
        flaps = sum(
            flap_episodes(sorted(s), flap_cycles, flap_within) for s in starts_by_fp.values()
        )
        stats = RuleStats(
            rule=rule,
            teams=sorted({e.team for e in evs if e.team}),
            services=sorted({e.service for e in evs if e.service}),
            instances=len(starts_by_fp),
            firings=len(evs),
            pages=len(pages),
            actioned=actioned,
            actionable_rate=round(actioned / len(judged), 3) if judged else None,
            self_resolve_rate=self_resolved,
            short_lived_rate=round(short / len(with_end), 3) if with_end else None,
            flap_episodes=flaps,
            median_tta_min=(
                round(statistics.median(minutes(e.ack - e.start) for e in acked), 1)
                if acked
                else None
            ),
            after_hours_pages=sum(
                1 for e in pages if is_after_hours(e.start, tz, ah_start, ah_end)
            ),
            incidents_first=first_count.get(rule, 0),
            incidents_late=late_count.get(rule, 0),
            confidence=confidence if pages else "unknown",
            expected=policy.expected(rule),
        )
        if all(e.labels.get("detection_class") == AUTHORLESS for e in evs):
            stats.detection_class = AUTHORLESS
        stats.score, stats.grade = grade(stats)
        stats.evidence = _evidence_lines(stats, evs)
        rules[rule] = stats

    teams = _team_rollups(events, cov, ds, cfg, tz, ah_start, ah_end)
    return Analysis(ds, events, rules, teams, cov, paging, evidence_connected, notes)


def _evidence_lines(stats: RuleStats, evs: list[PageEvent]) -> list[str]:
    reasons: dict[str, int] = defaultdict(int)
    for e in evs:
        for r in e.reasons:
            reasons[r.split(" (")[0].split(" PD")[0]] += 1
    top = sorted(reasons.items(), key=lambda kv: (-kv[1], kv[0]))[:5]
    return [f"{count}x {reason}" for reason, count in top]


def _team_rollups(events, cov, ds, cfg, tz, ah_start, ah_end) -> list[TeamStats]:
    shift_hours = float(cfg.get("shift_hours") or 168)
    shifts = max(ds.days * 24 / shift_hours, 1e-9)
    per_team: dict[str, list[PageEvent]] = defaultdict(list)
    for e in events:
        per_team[e.team or "unassigned"].append(e)
    # An incident without a team belongs to the team whose alerts cover its service.
    service_team: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for e in events:
        if e.service and e.team:
            service_team[e.service][e.team] += 1
    missed: dict[str, int] = defaultdict(int)
    incidents: dict[str, int] = defaultdict(int)
    alert_counts: dict[str, list[int]] = defaultdict(list)
    for row in cov:
        team = row.incident.team
        if not team and row.incident.service in service_team:
            counts = service_team[row.incident.service]
            team = min(counts, key=lambda t: (-counts[t], t))
        team = team or "unassigned"
        incidents[team] += 1
        if row.first_rule is None:
            missed[team] += 1
        else:
            alert_counts[team].append(row.alerts)
    out = []
    for team in sorted(set(per_team) | set(incidents)):
        evs = per_team.get(team, [])
        pages = [e for e in evs if e.paged]
        judged = [e for e in pages if e.actioned is not None]
        actioned = sum(1 for e in judged if e.actioned)
        out.append(
            TeamStats(
                team=team,
                rules=len({e.rule for e in evs}),
                pages=len(pages),
                actioned=actioned,
                noise_ratio=round(1 - actioned / len(judged), 3) if judged else None,
                after_hours_pages=sum(
                    1 for e in pages if is_after_hours(e.start, tz, ah_start, ah_end)
                ),
                pages_per_shift=round(len(pages) / shifts, 1),
                missed_incidents=missed.get(team, 0),
                incidents=incidents.get(team, 0),
                alerts_per_incident=(
                    round(statistics.mean(alert_counts[team]), 1)
                    if alert_counts.get(team)
                    else None
                ),
            )
        )
    return out


def label_sample(analysis: Analysis, per_team: int) -> list[PageEvent]:
    """A deterministic sample of pages per team for humans to label (calibration)."""
    seed = analysis.dataset.window_start.isoformat()
    by_team: dict[str, list[PageEvent]] = defaultdict(list)
    for e in analysis.events:
        if e.paged:
            by_team[e.team or "unassigned"].append(e)
    out = []
    for team in sorted(by_team):
        ranked = sorted(
            by_team[team], key=lambda e: hashlib.sha256(f"{seed}|{e.event_id}".encode()).hexdigest()
        )
        out.extend(sorted(ranked[:per_team], key=lambda e: (e.start, e.event_id)))
    return out


def calibrate(analysis: Analysis, labels: dict[str, str]) -> dict:
    """Compare human labels (useful / ticket / noise) with what the policy concluded."""
    by_id = {e.event_id: e for e in analysis.events}
    per_team: dict[str, list[tuple[str, bool]]] = defaultdict(list)
    disagreements = []
    for event_id, label in sorted(labels.items()):
        e = by_id.get(event_id)
        if e is None or e.actioned is None:
            continue
        label = label.strip().lower()
        if label not in ("useful", "ticket", "noise"):
            continue
        agree = (label == "useful") == bool(e.actioned)
        if label == "ticket" and e.actioned and any("ticket" in r for r in e.reasons):
            agree = True
        per_team[e.team or "unassigned"].append((event_id, agree))
        if not agree:
            disagreements.append(
                {
                    "event_id": event_id,
                    "rule": e.rule,
                    "team": e.team or "unassigned",
                    "label": label,
                    "policy": "actioned" if e.actioned else "not actioned",
                    "reasons": e.reasons,
                }
            )
    teams = {
        team: {
            "labelled": len(rows),
            "agreement": round(sum(1 for _, a in rows if a) / len(rows), 3),
        }
        for team, rows in sorted(per_team.items())
    }
    return {"teams": teams, "disagreements": disagreements}
