"""Backtest: fetch a rule's history once, then simulate many settings in memory.

For each rule the engine

1. splits the expression into set operations and threshold leaves (``promql.parse``);
2. runs one range query per leaf (chunked under the point limit by the client);
3. for every candidate (threshold, ``for``, ``keep_firing_for``) evaluates the full expression
   at each step, simulates Prometheus' pending/firing/keep-firing states, and scores the
   resulting alerts against past incidents (with lead-time credit) or a noise budget.

Only a setting that still catches every incident the current setting caught can be
recommended. See docs/backtest.md.
"""

from __future__ import annotations

import math
import statistics
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Protocol

from .config import Config
from .ingest.prometheus import Series
from .models import Incident, service_of
from .promql import Leaf, Node, PromQLSplitError, SetOp, format_number, leaves, parse
from .rules import AlertRule
from .timeutil import format_duration, parse_duration

Runs = list[tuple[int, int]]  # half-open index ranges where the condition holds
LabelKey = tuple[tuple[str, str], ...]


class RangeSource(Protocol):
    def query_range(
        self, expr: str, start: datetime, end: datetime, step: float
    ) -> list[Series]: ...


@dataclass(frozen=True)
class Setting:
    threshold: float | None
    for_s: float
    keep_firing_for_s: float

    def describe(self) -> str:
        parts = []
        if self.threshold is not None:
            parts.append(f"threshold {format_number(self.threshold)}")
        parts.append(f"for {format_duration(self.for_s)}")
        if self.keep_firing_for_s:
            parts.append(f"keep_firing_for {format_duration(self.keep_firing_for_s)}")
        return ", ".join(parts)


@dataclass
class Alert:
    labels: dict[str, str]
    start: datetime
    end: datetime


@dataclass
class SettingResult:
    setting: Setting
    alerts: int
    alerts_per_week: float
    firing_hours: float
    caught: list[str]
    unrelated: int
    median_delay_min: float | None
    current: bool = False
    recommended: bool = False

    def as_dict(self) -> dict:
        return {
            "threshold": self.setting.threshold,
            "for": format_duration(self.setting.for_s),
            "keep_firing_for": format_duration(self.setting.keep_firing_for_s),
            "alerts": self.alerts,
            "alerts_per_week": self.alerts_per_week,
            "firing_hours": self.firing_hours,
            "incidents_caught": len(self.caught),
            "unrelated_alerts": self.unrelated,
            "median_detection_delay_min": self.median_delay_min,
            "current": self.current,
            "recommended": self.recommended,
        }


@dataclass
class BacktestResult:
    rule: str
    mode: str  # incidents | noise_budget
    step_s: float
    swept_leaf: str | None
    op: str | None
    incidents_considered: int
    current: SettingResult
    grid: list[SettingResult]
    recommended: SettingResult | None
    reason: str
    observed_firings: int
    baseline: dict | None = None
    threshold_in_normal_range: bool = False
    compound: bool = False
    queries: list[str] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return self.recommended is not None and self.recommended.setting != self.current.setting

    def as_dict(self) -> dict:
        return {
            "rule": self.rule,
            "mode": self.mode,
            "step": format_duration(self.step_s),
            "swept_leaf": self.swept_leaf,
            "operator": self.op,
            "compound": self.compound,
            "queries": self.queries,
            "incidents_considered": self.incidents_considered,
            "observed_firings": self.observed_firings,
            "simulated_current_alerts": self.current.alerts,
            "baseline": self.baseline,
            "threshold_in_normal_range": self.threshold_in_normal_range,
            "current": self.current.as_dict(),
            "recommended": self.recommended.as_dict() if self.recommended else None,
            "changed": self.changed,
            "reason": self.reason,
            "grid": [r.as_dict() for r in self.grid],
        }


# ---- condition evaluation -------------------------------------------------------------------


@dataclass
class LeafData:
    series: list[tuple[LabelKey, dict[str, str], list[float | None]]]


def _key(labels: dict[str, str]) -> LabelKey:
    return tuple(sorted((k, v) for k, v in labels.items() if k != "__name__"))


def _to_grid(series: list[Series], start: datetime, step: float, n: int) -> LeafData:
    t0 = start.timestamp()
    out = []
    for s in series:
        values: list[float | None] = [None] * n
        for ts, v in s.samples:
            i = int(round((ts - t0) / step))
            if 0 <= i < n and not math.isnan(v):
                values[i] = v
        out.append((_key(s.labels), {k: v for k, v in s.labels.items() if k != "__name__"}, values))
    out.sort(key=lambda x: x[0])
    return LeafData(out)


def _runs(flags: Iterable[bool]) -> Runs:
    """Half-open [start, end) index ranges where flags is true."""
    # bytes() turns each bool into 0 or 1, so the scan for the next change runs in C.
    b = bytes(flags)
    n = len(b)
    runs: Runs = []
    start = b.find(1)
    while start >= 0:
        end = b.find(0, start)
        if end < 0:
            runs.append((start, n))
            break
        runs.append((start, end))
        start = b.find(1, end)
    return runs


def _threshold_runs(values: list[float | None], op: str, threshold: float | None) -> Runs:
    """_runs over promql.compare(op, v, threshold) for the samples that exist.

    One comprehension per operator: a call per sample was most of a backtest's time.
    """
    if op == ">":
        flags = [v is not None and v > threshold for v in values]
    elif op == ">=":
        flags = [v is not None and v >= threshold for v in values]
    elif op == "<":
        flags = [v is not None and v < threshold for v in values]
    elif op == "<=":
        flags = [v is not None and v <= threshold for v in values]
    elif op == "==":
        flags = [v is not None and v == threshold for v in values]
    else:
        flags = [v is not None and v != threshold for v in values]
    return _runs(flags)


def _union(run_lists: Iterable[Runs]) -> Runs:
    allr = sorted(r for runs in run_lists for r in runs)
    out: Runs = []
    for a, b in allr:
        if out and a <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def _intersect(x: Runs, y: Runs) -> Runs:
    out: Runs = []
    i = j = 0
    while i < len(x) and j < len(y):
        a = max(x[i][0], y[j][0])
        b = min(x[i][1], y[j][1])
        if a < b:
            out.append((a, b))
        if x[i][1] < y[j][1]:
            i += 1
        else:
            j += 1
    return out


def _subtract(x: Runs, y: Runs) -> Runs:
    out: Runs = []
    j = 0
    for a, b in x:
        cur = a
        while j < len(y) and y[j][1] <= cur:
            j += 1
        k = j
        while k < len(y) and y[k][0] < b:
            if y[k][0] > cur:
                out.append((cur, y[k][0]))
            cur = max(cur, y[k][1])
            k += 1
        if cur < b:
            out.append((cur, b))
    return out


Vector = dict[LabelKey, tuple[dict[str, str], Runs]]


def _match_key(labels: dict[str, str], on, ignoring) -> LabelKey:
    if on is not None:
        return tuple(sorted((k, labels.get(k, "")) for k in on))
    drop = set(ignoring or ())
    return tuple(sorted((k, v) for k, v in labels.items() if k not in drop))


def _eval(node: Node, data: dict[int, LeafData], thresholds: dict[int, float | None]) -> Vector:
    if isinstance(node, Leaf):
        ld = data[id(node)]
        thr = thresholds.get(id(node))
        out: Vector = {}
        for key, labels, values in ld.series:
            if node.thresholded:
                runs = _threshold_runs(values, node.op, thr)
            else:
                runs = _runs([v is not None for v in values])
            if runs:
                out[key] = (labels, runs)
        return out
    left = _eval(node.left, data, thresholds)
    right = _eval(node.right, data, thresholds)
    groups: dict[LabelKey, list[Runs]] = {}
    for labels, runs in right.values():
        groups.setdefault(_match_key(labels, node.on, node.ignoring), []).append(runs)
    out = {}
    if node.op in ("and", "unless"):
        for key, (labels, runs) in left.items():
            other = _union(groups.get(_match_key(labels, node.on, node.ignoring), []))
            res = _intersect(runs, other) if node.op == "and" else _subtract(runs, other)
            if res:
                out[key] = (labels, res)
        return out
    # or: every left element, plus right elements when no left element with the same
    # match key is present at that step.
    lgroups: dict[LabelKey, list[Runs]] = {}
    for labels, runs in left.values():
        lgroups.setdefault(_match_key(labels, node.on, node.ignoring), []).append(runs)
    out = dict(left)
    for key, (labels, runs) in right.items():
        blocked = _union(lgroups.get(_match_key(labels, node.on, node.ignoring), []))
        res = _subtract(runs, blocked)
        if not res:
            continue
        if key in out:
            out[key] = (labels, _union([out[key][1], res]))
        else:
            out[key] = (labels, res)
    return out


def simulate_alerts(runs: Runs, for_steps: int, kff_steps: int) -> Runs:
    """Firing intervals from condition runs, following Prometheus' alert state machine.

    An alert fires once the condition has held for ``for`` (evaluated each step) and resolves at
    the first false evaluation, or ``keep_firing_for`` later. A condition that comes back while
    the alert is still kept firing continues the same alert without a new ``for`` wait.
    Accuracy is one evaluation interval.
    """
    out: Runs = []
    for a, b in runs:
        if out and a <= out[-1][1]:
            # Still firing (kept firing): extend.
            out[-1] = (out[-1][0], max(out[-1][1], b + kff_steps))
            continue
        fire = a + for_steps
        if fire < b:
            out.append((fire, b + kff_steps))
    return out


# ---- the engine -----------------------------------------------------------------------------


class Backtester:
    def __init__(
        self,
        source: RangeSource,
        cfg: Config,
        window_start: datetime,
        window_end: datetime,
        incidents: list[Incident],
        step_s: float = 60.0,
    ):
        self.source = source
        self.cfg = cfg
        self.start = window_start
        self.end = window_end
        self.incidents = incidents
        self.default_step = step_s
        bt = cfg.get("backtest")
        self.lead = timedelta(seconds=parse_duration(bt["lead_time"]))
        self.budget = float(bt["noise_budget_per_week"])
        self.for_grid = [parse_duration(x) for x in bt["for_grid"]]
        self.kff_grid = [parse_duration(x) for x in bt["keep_firing_for_grid"]]
        self.factors = [float(x) for x in bt["threshold_factors"]]
        self.baseline_k = [float(x) for x in bt["baseline_k"]]
        self._cache: dict[tuple[str, float], list[Series]] = {}

    def _fetch(self, expr: str, step: float) -> list[Series]:
        key = (expr, step)
        if key not in self._cache:
            self._cache[key] = self.source.query_range(expr, self.start, self.end, step)
        return self._cache[key]

    def run(
        self, rule: AlertRule, observed_firings: int, sweep_kff: bool = False
    ) -> BacktestResult:
        step = rule.interval_s or self.default_step
        n = int((self.end - self.start).total_seconds() // step) + 1
        try:
            tree = parse(rule.expr)
        except PromQLSplitError:
            tree = Leaf(text=rule.expr.strip(), span=(0, len(rule.expr)))
        all_leaves = leaves(tree)
        data = {}
        queries = []
        for leaf in all_leaves:
            q = leaf.query()
            queries.append(q)
            data[id(leaf)] = _to_grid(self._fetch(q, step), self.start, step, n)
        current_thr = {id(lf): lf.threshold for lf in all_leaves}
        primary = next((lf for lf in all_leaves if lf.thresholded), None)

        relevant = [i for i in self.incidents if self._relevant(i, rule, data)]
        baseline = None
        in_normal = False
        thresholds: list[float | None] = [None]
        if primary is not None:
            values = [v for _, _, vals in data[id(primary)].series for v in vals if v is not None]
            baseline = self._baseline(values, primary.op)
            thresholds = self._threshold_grid(primary.threshold, primary.op, values, baseline)
            if baseline and primary.op in (">", ">=", "<", "<="):
                k3 = baseline.get("k3")
                if k3 is not None:
                    in_normal = (
                        primary.threshold < k3
                        if primary.op in (">", ">=")
                        else primary.threshold > k3
                    )
        for_grid = sorted(set(self.for_grid) | {rule.for_s})
        kff_grid = (
            sorted(set(self.kff_grid) | {rule.keep_firing_for_s})
            if sweep_kff
            else [rule.keep_firing_for_s]
        )

        current_setting = Setting(
            primary.threshold if primary else None, rule.for_s, rule.keep_firing_for_s
        )
        results: list[SettingResult] = []
        for thr in thresholds:
            thr_map = dict(current_thr)
            if primary is not None:
                thr_map[id(primary)] = thr
            vector = _eval(tree, data, thr_map)
            for for_s in for_grid:
                for kff in kff_grid:
                    setting = Setting(thr, for_s, kff)
                    alerts = self._alerts(vector, step, for_s, kff, n)
                    res = self._score(setting, alerts, relevant, rule)
                    res.current = setting == current_setting
                    results.append(res)
        current = next(r for r in results if r.current)
        recommended, mode, reason = self._choose(results, current, relevant, primary)
        if recommended is not None:
            recommended.recommended = True
        return BacktestResult(
            rule=rule.alert,
            mode=mode,
            step_s=step,
            swept_leaf=primary.lhs if primary else None,
            op=primary.op if primary else None,
            incidents_considered=len(relevant),
            current=current,
            grid=results,
            recommended=recommended,
            reason=reason,
            observed_firings=observed_firings,
            baseline=baseline,
            threshold_in_normal_range=in_normal,
            compound=isinstance(tree, SetOp),
            queries=queries,
        )

    # -- pieces --
    def _relevant(self, inc: Incident, rule: AlertRule, data: dict[int, LeafData]) -> bool:
        if not inc.service:
            return True
        services = {service_of(rule.labels)}
        for ld in data.values():
            for _, labels, _ in ld.series:
                services.add(service_of({**rule.labels, **labels}))
        return inc.service in services

    @staticmethod
    def _baseline(values: list[float], op: str | None) -> dict | None:
        if len(values) < 10:
            return None
        med = statistics.median(values)
        mad = statistics.median(abs(v - med) for v in values)
        sign = -1 if op in ("<", "<=") else 1
        return {
            "median": round(med, 6),
            "mad": round(mad, 6),
            "max": round(max(values), 6),
            "min": round(min(values), 6),
            **{f"k{int(k)}": round(med + sign * k * mad, 6) for k in (3, 5)},
        }

    def _threshold_grid(
        self, current: float, op: str, values: list[float], baseline: dict | None
    ) -> list[float]:
        grid = {current}
        if current != 0:
            grid.update(current * f for f in self.factors)
        if baseline:
            sign = -1 if op in ("<", "<=") else 1
            for k in self.baseline_k:
                grid.add(baseline["median"] + sign * k * baseline["mad"])
        if values:
            ordered = sorted(values)
            for q in (0.9, 0.99):
                grid.add(ordered[min(len(ordered) - 1, int(q * len(ordered)))])
        rounded = {float(format_number(g)) for g in grid}
        rounded.add(current)
        return sorted(rounded)

    def _alerts(
        self, vector: Vector, step: float, for_s: float, kff_s: float, n: int
    ) -> list[Alert]:
        for_steps = math.ceil(for_s / step) if for_s else 0
        kff_steps = math.ceil(kff_s / step) if kff_s else 0
        out = []
        t0 = self.start
        for _, (labels, runs) in sorted(vector.items()):
            for a, b in simulate_alerts(runs, for_steps, kff_steps):
                out.append(
                    Alert(
                        labels=labels,
                        start=t0 + timedelta(seconds=a * step),
                        end=t0 + timedelta(seconds=min(b, n) * step),
                    )
                )
        out.sort(key=lambda a: (a.start, sorted(a.labels.items())))
        return out

    def _score(
        self, setting: Setting, alerts: list[Alert], incidents: list[Incident], rule: AlertRule
    ) -> SettingResult:
        weeks = max((self.end - self.start).total_seconds() / (7 * 86400), 1e-9)
        caught = []
        delays = []
        related = set()
        for inc in incidents:
            lo = inc.start - self.lead
            hi = inc.end or (inc.start + timedelta(hours=1))
            first = None
            for idx, a in enumerate(alerts):
                if a.start > hi:
                    break
                # Only an alert that starts in the incident window (with lead-time credit)
                # catches it: one that was already firing says nothing new.
                if a.start < lo:
                    continue
                svc = service_of({**rule.labels, **a.labels})
                if inc.service and svc and svc != inc.service:
                    continue
                related.add(idx)
                if first is None or a.start < first:
                    first = a.start
            if first is not None:
                caught.append(inc.incident_id)
                delays.append((first - inc.start).total_seconds() / 60)
        return SettingResult(
            setting=setting,
            alerts=len(alerts),
            alerts_per_week=round(len(alerts) / weeks, 2),
            firing_hours=round(sum((a.end - a.start).total_seconds() for a in alerts) / 3600, 2),
            caught=sorted(caught),
            unrelated=len(alerts) - len(related),
            median_delay_min=round(statistics.median(delays), 1) if delays else None,
        )

    @staticmethod
    def _not_more_sensitive(s: Setting, c: Setting, primary) -> bool:
        if s.for_s < c.for_s:
            return False
        if primary is None or s.threshold is None or c.threshold is None:
            return True
        if primary.op in (">", ">="):
            return s.threshold >= c.threshold
        if primary.op in ("<", "<="):
            return s.threshold <= c.threshold
        return s.threshold == c.threshold

    def _choose(self, results, current, relevant, primary):
        must = set(current.caught)
        # Catching more incidents never buys more noise: a setting may send more unrelated
        # alerts than the current one only while it stays inside the noise budget. Without
        # this, a threshold inside the normal range fires so often that its alerts overlap
        # incidents by chance and "catch" them.
        weeks = max((self.end - self.start).total_seconds() / (7 * 86400), 1e-9)
        eligible = [
            r
            for r in results
            if must.issubset(r.caught)
            and (r.unrelated <= current.unrelated or r.unrelated / weeks <= self.budget)
        ]

        def distance(r: SettingResult) -> tuple:
            s, c = r.setting, current.setting
            dt = 0.0
            if s.threshold is not None and c.threshold:
                dt = abs(s.threshold - c.threshold) / abs(c.threshold)
            return (dt, abs(s.for_s - c.for_s), abs(s.keep_firing_for_s - c.keep_firing_for_s))

        if relevant and any(r.caught for r in results):
            best = min(
                eligible,
                key=lambda r: (
                    -len(r.caught),
                    r.unrelated,
                    r.median_delay_min if r.median_delay_min is not None else math.inf,
                    distance(r),
                ),
            )
            reason = (
                f"catches {len(best.caught)} of {len(relevant)} incidents "
                f"(current: {len(current.caught)}) with {best.unrelated} unrelated alerts "
                f"(current: {current.unrelated})"
            )
            return best, "incidents", reason
        # A setting that never fires is not a tuning, it is a deletion: it needs a human.
        floor = 1 if current.alerts else 0
        # Without incidents as evidence, a rule may only get quieter: never a more sensitive
        # threshold or a shorter `for`.
        quieter = [
            r for r in eligible if self._not_more_sensitive(r.setting, current.setting, primary)
        ]
        eligible = quieter or [current]
        within = [r for r in eligible if r.alerts_per_week <= self.budget and r.alerts >= floor]
        if current in within:
            reason = (
                f"no incidents to score against; the current setting is already within the noise "
                f"budget of {format_number(self.budget)} alerts/week ({current.alerts_per_week}/week)"
            )
            return current, "noise_budget", reason
        if within:
            best = min(within, key=lambda r: (-r.alerts_per_week, r.setting.for_s, distance(r)))
            reason = (
                f"no incidents to score against; most sensitive setting within the noise budget "
                f"of {format_number(self.budget)} alerts/week ({best.alerts_per_week}/week, "
                f"current {current.alerts_per_week}/week)"
            )
            return best, "noise_budget", reason
        firing = [r for r in eligible if r.alerts >= floor] or [current]
        best = min(firing, key=lambda r: (r.alerts_per_week, distance(r)))
        reason = (
            f"no setting in the grid stays within {format_number(self.budget)} alerts/week; "
            f"the quietest is {best.alerts_per_week}/week (current {current.alerts_per_week}/week)"
        )
        return best, "noise_budget", reason
