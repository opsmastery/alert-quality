"""Draft a new rule for incidents no alert caught (or that people noticed before any alert).

For each service with missed incidents:

1. query each configured signal template (error ratio, latency) for the service over the window,
   one range query each;
2. take a robust baseline (median and MAD) from the time outside that service's incidents;
3. find the signal that left its baseline earliest around the incidents: the leading signal;
4. draft a rule on it and simulate it in memory over the whole window. An error ratio becomes a
   multiwindow SLO burn-rate rule (preferred): the largest burn factor that still catches the
   incidents within the noise budget. Otherwise a threshold at median + k x MAD with ``for: 5m``.

A draft is a proposal for review: aqa writes it to its own rule file and never merges it into
existing files. See docs/missed-incidents.md.
"""

from __future__ import annotations

import math
import re
import statistics
from dataclasses import dataclass
from datetime import datetime, timedelta

from .analyze import Analysis, CoverageRow
from .backtest import RangeSource, _runs, _to_grid, simulate_alerts
from .config import Config
from .detectors import Finding
from .models import Incident
from .timeutil import format_duration, iso

BURN_FACTORS = (14.4, 6.0, 3.0, 1.0)  # fast to slow burn; the long window is 12x the short one
FOR_S = 300.0


@dataclass
class Signal:
    name: str
    kind: str  # ratio | latency
    expr: str


@dataclass
class Draft:
    alert: str
    expr: str
    for_s: float
    form: str  # burn_rate | threshold
    signal: Signal
    threshold: float
    caught: list[str]
    alerts_per_week: float
    lead_min: float | None
    baseline: dict

    def rule(self, service: str, team: str, incident_ids: list[str]) -> dict:
        labels = {"severity": "page", "service": service}
        if team:
            labels["team"] = team
        return {
            "alert": self.alert,
            "expr": self.expr,
            "for": format_duration(self.for_s),
            "labels": labels,
            "annotations": {
                "summary": f"{self.signal.name} for {service} ({self.form.replace('_', ' ')})",
                "aqa_drafted_from": ", ".join(incident_ids),
            },
        }


def _camel(text: str) -> str:
    return "".join(p[:1].upper() + p[1:] for p in re.split(r"[^a-zA-Z0-9]+", text) if p)


def promql_string(value: str) -> str:
    """Escape a value for use inside a double-quoted PromQL string, such as a label matcher.

    Service names come from incident records. Unescaped, a quote in one would end the
    matcher and the rest of the name would be read as PromQL.
    """
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _signals(cfg: Config) -> list[Signal]:
    return [Signal(s["name"], s["kind"], s["expr"]) for s in cfg.get("missed_incident", "signals")]


def _values(source: RangeSource, expr: str, start: datetime, end: datetime, step: float) -> list:
    n = int((end - start).total_seconds() // step) + 1
    grid = _to_grid(source.query_range(expr, start, end, step), start, step, n)
    if not grid.series:
        return []
    if len(grid.series) == 1:
        return grid.series[0][2]
    # Several series (a template without full aggregation): take the max at each step.
    return [
        max((s[2][i] for s in grid.series if s[2][i] is not None), default=None) for i in range(n)
    ]


def _mask(incidents: list[Incident], start: datetime, step: float, n: int, pad: timedelta) -> list:
    out = [False] * n
    for inc in incidents:
        end = inc.end or inc.start + timedelta(hours=1)
        a = max(0, int(((inc.start - pad) - start).total_seconds() // step))
        b = min(n, int(((end + pad) - start).total_seconds() // step) + 1)
        for i in range(a, b):
            out[i] = True
    return out


def _baseline(values: list, busy: list) -> dict | None:
    quiet = [v for v, b in zip(values, busy, strict=True) if v is not None and not b]
    if len(quiet) < 60:
        return None
    med = statistics.median(quiet)
    mad = statistics.median(abs(v - med) for v in quiet)
    return {"median": med, "mad": mad, "samples": len(quiet)}


def _alert_starts(flags: list[bool], for_steps: int) -> list[int]:
    return [a for a, _ in simulate_alerts(_runs(flags), for_steps, 0)]


class Drafter:
    def __init__(self, analysis: Analysis, cfg: Config, source: RangeSource, step_s: float):
        self.a = analysis
        self.cfg = cfg
        self.source = source
        self.step = step_s
        self.start = analysis.dataset.window_start
        self.end = analysis.dataset.window_end
        self.n = int((self.end - self.start).total_seconds() // step_s) + 1
        self.lead = timedelta(seconds=cfg.seconds("backtest", "lead_time"))
        self.budget = float(cfg.get("backtest", "noise_budget_per_week"))
        self.slo = float(cfg.get("missed_incident", "slo_target"))
        self.weeks = max(analysis.dataset.days / 7.0, 1e-9)

    def _idx(self, ts: datetime) -> int:
        return int((ts - self.start).total_seconds() // self.step)

    def _score(self, starts: list[int], targets: list[Incident], busy: list) -> tuple[list, int]:
        caught = []
        for inc in targets:
            a = self._idx(inc.start - self.lead)
            b = self._idx(inc.end or inc.start + timedelta(hours=1))
            if any(a <= s <= b for s in starts):
                caught.append(inc.incident_id)
        unrelated = sum(1 for s in starts if not busy[s])
        return caught, unrelated

    def _lead(self, values: list, base: dict, targets: list[Incident], k: float) -> float | None:
        """Minutes from the first departure (median + k x MAD) to the incident start, earliest."""
        limit = base["median"] + k * max(base["mad"], 1e-12)
        best = None
        for inc in targets:
            a = max(0, self._idx(inc.start - self.lead))
            b = min(self.n, self._idx(inc.end or inc.start + timedelta(hours=1)) + 1)
            for i in range(a, b):
                v = values[i]
                if v is not None and v > limit:
                    t = self.start + timedelta(seconds=i * self.step)
                    lead = round((inc.start - t).total_seconds() / 60.0, 1)
                    best = lead if best is None else max(best, lead)
                    break
        return best

    def draft(self, service: str, targets: list[Incident], all_incidents: list[Incident]):
        busy = _mask(
            [i for i in all_incidents if not i.service or i.service == service],
            self.start,
            self.step,
            self.n,
            self.lead,
        )
        tried: list[str] = []
        best: Draft | None = None
        for sig in _signals(self.cfg):
            expr = sig.expr.replace("$service", promql_string(service))
            values = _values(self.source, expr, self.start, self.end, self.step)
            if not any(v is not None for v in values):
                tried.append(f"{sig.name}: no data")
                continue
            base = _baseline(values, busy)
            if base is None:
                tried.append(f"{sig.name}: too little data outside incidents")
                continue
            lead = self._lead(values, base, targets, 5.0)
            if lead is None:
                tried.append(f"{sig.name}: did not move during the incidents")
                continue
            d = self._draft_on(sig, expr, values, base, targets, busy, service, lead)
            if d is None:
                tried.append(
                    f"{sig.name}: no setting catches the incidents within the noise budget"
                )
                continue
            key = (len(d.caught), d.form == "burn_rate", d.lead_min or -1e9, -d.alerts_per_week)
            if best is None or key > (
                len(best.caught),
                best.form == "burn_rate",
                best.lead_min or -1e9,
                -best.alerts_per_week,
            ):
                best = d
        return best, tried

    def _draft_on(self, sig, expr, values, base, targets, busy, service, lead) -> Draft | None:
        for_steps = int(FOR_S // self.step)
        if sig.kind == "ratio":
            budget = 1.0 - self.slo
            long_w = 12  # the long window is 12x the 5m short window: 1h
            win = max(1, int(long_w * 300 // self.step))
            longv = _rolling_mean(values, win)
            for f in BURN_FACTORS:
                thr = f * budget
                flags = [
                    s is not None and lv is not None and s > thr and lv > thr
                    for s, lv in zip(values, longv, strict=True)
                ]
                starts = _alert_starts(flags, 0)
                caught, unrelated = self._score(starts, targets, busy)
                if caught and unrelated / self.weeks <= self.budget:
                    long_expr = re.sub(r"\[5m\]", "[1h]", expr)
                    return Draft(
                        alert=f"{_camel(service)}ErrorBudgetBurn",
                        expr=f"(\n  {expr}\n) > {thr:g}\nand\n(\n  {long_expr}\n) > {thr:g}",
                        for_s=0.0,
                        form="burn_rate",
                        signal=sig,
                        threshold=thr,
                        caught=caught,
                        alerts_per_week=round(unrelated / self.weeks, 2),
                        lead_min=lead,
                        baseline={**base, "slo_target": self.slo, "burn_factor": f},
                    )
        for k in (5.0, 3.0):
            thr = base["median"] + k * max(base["mad"], 1e-12)
            flags = [v is not None and v > thr for v in values]
            starts = _alert_starts(flags, for_steps)
            caught, unrelated = self._score(starts, targets, busy)
            if caught and unrelated / self.weeks <= self.budget:
                suffix = "LatencyHigh" if sig.kind == "latency" else "ErrorsHigh"
                return Draft(
                    alert=f"{_camel(service)}{suffix}",
                    expr=f"{expr} > {_round_sig(thr)}",
                    for_s=FOR_S,
                    form="threshold",
                    signal=sig,
                    threshold=_round_sig(thr),
                    caught=caught,
                    alerts_per_week=round(unrelated / self.weeks, 2),
                    lead_min=lead,
                    baseline={**base, "k": k},
                )
        return None


def _rolling_mean(values: list, win: int) -> list:
    out: list = []
    total, count = 0.0, 0
    for i, v in enumerate(values):
        if v is not None:
            total, count = total + v, count + 1
        if i >= win and values[i - win] is not None:
            total, count = total - values[i - win], count - 1
        out.append(total / count if count and i >= win - 1 else None)
    return out


def _round_sig(x: float, digits: int = 3) -> float:
    if x == 0 or not math.isfinite(x):
        return x
    return round(x, digits - 1 - int(math.floor(math.log10(abs(x)))))


def needs_rule(row: CoverageRow) -> bool:
    return row.first_rule is None or row.late


def draft_missed(
    analysis: Analysis, cfg: Config, source: RangeSource | None, step_s: float
) -> list[Finding]:
    rows = [r for r in analysis.coverage if needs_rule(r)]
    if not rows:
        return []
    by_service: dict[str, list[CoverageRow]] = {}
    for r in rows:
        by_service.setdefault(r.incident.service, []).append(r)
    drafter = Drafter(analysis, cfg, source, step_s) if source is not None else None
    out = []
    for service in sorted(by_service):
        group = by_service[service]
        targets = [r.incident for r in group]
        ids = [i.incident_id for i in targets]
        team = next((i.team for i in targets if i.team), "")
        missed = sum(1 for r in group if r.first_rule is None)
        late = len(group) - missed
        what = []
        if missed:
            what.append(f"{missed} with no alert")
        if late:
            what.append(f"{late} where people noticed before the first alert")
        summary = (
            f"{len(group)} incident(s) on {service or 'an unnamed service'}: {', '.join(what)}."
        )
        evidence: dict = {"incidents": ids, "missed": missed, "late": late}
        if not service:
            out.append(
                Finding(
                    "missed_incident",
                    "",
                    0,
                    summary,
                    "Record the service on these incidents so aqa can look for a leading signal.",
                    "unknown",
                    evidence,
                )
            )
            continue
        if drafter is None:
            out.append(
                Finding(
                    "missed_incident",
                    "",
                    0,
                    summary,
                    "Connect Prometheus so aqa can find the leading signal and draft a rule.",
                    "unknown",
                    evidence,
                )
            )
            continue
        draft, tried = drafter.draft(service, targets, analysis.dataset.incidents)
        evidence["signals_tried"] = tried
        if draft is None:
            out.append(
                Finding(
                    "missed_incident",
                    "",
                    0,
                    summary,
                    "No configured signal led these incidents. Add a signal template for this "
                    "service (`missed_incident.signals`) or write the rule by hand.",
                    "low",
                    evidence,
                )
            )
            continue
        rule = draft.rule(service, team, ids)
        lead = (
            f"; it left its baseline {draft.lead_min:g} min before the incident start"
            if draft.lead_min and draft.lead_min > 0
            else ""
        )
        evidence.update(
            {
                "signal": draft.signal.name,
                "form": draft.form,
                "caught": draft.caught,
                "alerts_per_week_outside_incidents": draft.alerts_per_week,
                "lead_min": draft.lead_min,
                "baseline": {k: _round_sig(v) for k, v in draft.baseline.items()},
                "window": [iso(analysis.dataset.window_start), iso(analysis.dataset.window_end)],
            }
        )
        form = "an SLO burn-rate rule" if draft.form == "burn_rate" else "a threshold rule"
        out.append(
            Finding(
                detector="missed_incident",
                rule=draft.alert,
                instances=0,
                summary=summary,
                fix=(
                    f"Add {form} on {draft.signal.name}{lead}. Simulated over the window it catches "
                    f"{len(draft.caught)} of {len(targets)} and fires {draft.alerts_per_week:g} "
                    "times a week outside incidents. Review it before merging: it is a draft."
                ),
                confidence="low",
                evidence=evidence,
                change={"kind": "new_rule", "rule": rule},
            )
        )
    return out
