"""Detectors: each reads the per-rule timeline and proposes one specific kind of fix.

Findings are rolled up by template: one finding per rule, with the number of instances
(label sets) it covers.
"""

from __future__ import annotations

import bisect
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import timedelta
from zoneinfo import ZoneInfo

from .analyze import Analysis
from .config import Config
from .models import Evidence
from .policy import evidence_matches
from .rules import RuleSet
from .timeutil import parse_duration

WINDOW_KINDS = ("silenced", "maintenance")
WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")

EQUAL_LABEL_CANDIDATES = ("cluster", "namespace", "service", "job", "instance", "pod")


@dataclass
class Finding:
    detector: str
    rule: str
    instances: int
    summary: str
    fix: str
    confidence: str
    evidence: dict = field(default_factory=dict)
    change: dict | None = None  # what `aqa propose` would write
    backtest: dict | None = None

    def sort_key(self) -> tuple:
        order = {
            "delivery_failure": 0,
            "never_actioned": 1,
            "self_resolving": 2,
            "flapping": 3,
            "duplicate": 4,
            "threshold_in_normal_range": 5,
            "fires_during_maintenance": 6,
            "silent_rule": 7,
        }
        return (order.get(self.detector, 9), self.rule)

    def as_dict(self) -> dict:
        return {
            "detector": self.detector,
            "rule": self.rule,
            "instances": self.instances,
            "summary": self.summary,
            "fix": self.fix,
            "confidence": self.confidence,
            "evidence": self.evidence,
            "change": self.change,
            "backtest": self.backtest,
        }


def run_detectors(analysis: Analysis, cfg: Config, rules: RuleSet | None = None) -> list[Finding]:
    det = cfg.get("detectors")
    tz = ZoneInfo(cfg.get("timezone") or "UTC")
    findings: list[Finding] = []
    findings += delivery_failures(analysis)
    findings += never_actioned(analysis, det["never_actioned"])
    findings += self_resolving(analysis, det["self_resolving"])
    findings += flapping(analysis, det["flapping"])
    findings += duplicates(analysis, det["duplicate"])
    findings += fires_during_maintenance(analysis, det["maintenance"], tz)
    findings += silent_rules(analysis, rules, det["silent_rule"])
    findings.sort(key=Finding.sort_key)
    return findings


def delivery_failures(analysis: Analysis) -> list[Finding]:
    out = []
    for d in analysis.dataset.delivery_failures or []:
        target = d.receiver or d.integration
        share = f" of {int(d.total)} sent" if d.total else ""
        out.append(
            Finding(
                detector="delivery_failure",
                rule="",
                instances=0,
                summary=(
                    f"{int(d.failed)} notifications to {d.integration}"
                    f"{f' (receiver {d.receiver})' if d.receiver else ''} failed{share}: "
                    "alerts routed there were silent."
                ),
                fix=f"Fix the {target} integration (credentials, URL, rate limits) before tuning rules.",
                confidence="high",
                evidence={
                    "integration": d.integration,
                    "receiver": d.receiver,
                    "failed": d.failed,
                    "total": d.total,
                },
            )
        )
    return out


def never_actioned(analysis: Analysis, conf: dict) -> list[Finding]:
    out = []
    scale = 30.0 / max(analysis.dataset.days, 1e-9)
    for stats in analysis.rules.values():
        if stats.actionable_rate is None or stats.expected == "rare_and_actioned":
            continue
        per_30d = stats.pages * scale
        if per_30d < float(conf["min_firings_per_30d"]):
            continue
        if stats.actionable_rate >= float(conf["max_actionable_rate"]):
            continue
        caught = stats.incidents_first + stats.incidents_late
        change: dict | None = {"kind": "demote"}
        if caught:
            # Noisy but useful: it caught real incidents, so tune it instead of demoting it.
            change = None
            fix = (
                f"Keep it paging: it caught {caught} incident(s). Tune it instead (see the "
                "self-resolving, flapping or threshold findings for the backtested setting)."
            )
        elif stats.confidence == "high":
            fix = (
                "Delete the rule, or demote it from a page to a ticket. aqa proposes the demotion; "
                "delete it by hand if the team agrees."
            )
        else:
            fix = (
                f"Demote from page to ticket. Confidence is {stats.confidence}: connect action "
                "evidence (incidents, deploys, tickets) and label a sample before any deletion."
            )
        out.append(
            Finding(
                detector="never_actioned",
                rule=stats.rule,
                instances=stats.instances,
                summary=(
                    f"Paged {stats.pages} times ({per_30d:.0f} per 30 days); "
                    f"{stats.actioned} actioned ({stats.actionable_rate:.0%})."
                ),
                fix=fix,
                confidence=stats.confidence,
                evidence={
                    "pages": stats.pages,
                    "actioned": stats.actioned,
                    "actionable_rate": stats.actionable_rate,
                    "after_hours_pages": stats.after_hours_pages,
                    "median_tta_min": stats.median_tta_min,
                    "incidents_caught": stats.incidents_first + stats.incidents_late,
                    "top_reasons": stats.evidence,
                },
                change=change,
            )
        )
    return out


def self_resolving(analysis: Analysis, conf: dict) -> list[Finding]:
    out = []
    limit = parse_duration(conf["max_duration"])
    for stats in analysis.rules.values():
        if stats.short_lived_rate is None or stats.firings < 5:
            continue
        if stats.short_lived_rate <= float(conf["min_share"]):
            continue
        out.append(
            Finding(
                detector="self_resolving",
                rule=stats.rule,
                instances=stats.instances,
                summary=(
                    f"{stats.short_lived_rate:.0%} of {stats.firings} firings cleared within "
                    f"{int(limit // 60)} minutes."
                ),
                fix=(
                    "Raise the `for` duration (or the threshold) to the setting the backtest shows "
                    "keeps incident coverage."
                ),
                confidence=stats.confidence,
                evidence={
                    "firings": stats.firings,
                    "short_lived_rate": stats.short_lived_rate,
                    "self_resolve_rate": stats.self_resolve_rate,
                },
                change={"kind": "tune"},
            )
        )
    return out


def flapping(analysis: Analysis, conf: dict) -> list[Finding]:
    out = []
    for stats in analysis.rules.values():
        if stats.flap_episodes < int(conf["min_episodes"]):
            continue
        out.append(
            Finding(
                detector="flapping",
                rule=stats.rule,
                instances=stats.instances,
                summary=(
                    f"{stats.flap_episodes} bursts of {conf['cycles']}+ fire/resolve cycles within "
                    f"{conf['within']}."
                ),
                fix="Add hysteresis (`keep_firing_for`) or widen the threshold, as backtested.",
                confidence=stats.confidence,
                evidence={"flap_episodes": stats.flap_episodes, "firings": stats.firings},
                change={"kind": "tune", "sweep_keep_firing_for": True},
            )
        )
    return out


def duplicates(analysis: Analysis, conf: dict) -> list[Finding]:
    within = timedelta(seconds=parse_duration(conf["within"]))
    min_share = float(conf["min_share"])
    min_firings = int(conf["min_firings"])
    by_rule = analysis.events_by_rule()
    starts = {r: sorted(e.start for e in evs) for r, evs in by_rule.items()}
    label_keys: dict[str, set[str]] = defaultdict(set)
    for r, evs in by_rule.items():
        for e in evs:
            label_keys[r].update(e.labels)

    def share(a: str, b: str) -> float:
        sb = starts[b]
        hits = 0
        for t in starts[a]:
            i = bisect.bisect_left(sb, t - within)
            if i < len(sb) and sb[i] <= t + within:
                hits += 1
        return hits / len(starts[a])

    out = []
    seen: set[tuple[str, str]] = set()
    names = sorted(r for r in starts if len(starts[r]) >= min_firings)
    for a in names:
        for b in names:
            if a == b or (b, a) in seen:
                continue
            s_ab = share(a, b)
            if s_ab <= min_share:
                continue
            s_ba = share(b, a)
            seen.add((a, b))
            ra, rb = analysis.rules[a], analysis.rules[b]
            # Keep the rule people act on more; inhibit the other while it fires.
            source, target = (a, b)
            if (rb.actionable_rate or 0) > (ra.actionable_rate or 0):
                source, target = b, a
            equal = [k for k in EQUAL_LABEL_CANDIDATES if k in label_keys[a] and k in label_keys[b]]
            out.append(
                Finding(
                    detector="duplicate",
                    rule=target,
                    instances=analysis.rules[target].instances,
                    summary=(
                        f"{a} fires within {int(within.total_seconds())}s of {b} "
                        f"{s_ab:.0%} of the time ({b} with {a}: {s_ba:.0%})."
                    ),
                    fix=(
                        f"Merge the two rules, or inhibit {target} while {source} fires "
                        f"(Alertmanager inhibition, equal on {', '.join(equal) or 'no shared labels'})."
                    ),
                    confidence=analysis.rules[target].confidence,
                    evidence={
                        "pair": [a, b],
                        "share_a_with_b": round(s_ab, 3),
                        "share_b_with_a": round(s_ba, 3),
                    },
                    change={
                        "kind": "inhibit",
                        "source": source,
                        "target": target,
                        "equal": equal,
                    },
                )
            )
    return out


def _covers(window: Evidence, t) -> bool:
    return window.time <= t <= (window.end or window.time)


def _recurring(windows: list[Evidence], tz: ZoneInfo) -> dict | None:
    """A time slot shared by two or more windows, as an Alertmanager ``time_intervals`` entry.

    Windows with the same local start and end time form a slot; its weekdays are the days they
    fell on. A slot seen on every day of the week has no ``weekdays`` (it applies daily).
    """
    slots: dict[tuple[str, str], list[int]] = defaultdict(list)
    for w in windows:
        if w.end is None:
            continue
        start, end = w.time.astimezone(tz), w.end.astimezone(tz)
        if start.date() != end.date():
            continue  # a slot that crosses midnight isn't one time range
        slots[(start.strftime("%H:%M"), end.strftime("%H:%M"))].append(start.weekday())
    best = sorted(
        ((len(d), k) for k, d in slots.items() if len(d) >= 2), key=lambda x: (-x[0], x[1])
    )
    if not best:
        return None
    _, (start_hm, end_hm) = best[0]
    days = sorted(set(slots[(start_hm, end_hm)]))
    out: dict = {"times": [{"start_time": start_hm, "end_time": end_hm}], "location": str(tz)}
    if len(days) < 7:
        out["weekdays"] = [WEEKDAYS[d] for d in days]
    return out


def fires_during_maintenance(analysis: Analysis, conf: dict, tz: ZoneInfo) -> list[Finding]:
    """Rules that fire inside silences or declared change windows: noise during planned work."""
    windows = [e for e in analysis.dataset.evidence if e.kind in WINDOW_KINDS]
    if not windows:
        return []
    out = []
    for rule, evs in sorted(analysis.events_by_rule().items()):
        hits: dict[str, int] = defaultdict(int)
        used: dict[int, Evidence] = {}
        inside = 0
        for e in evs:
            matched = [w for w in windows if _covers(w, e.start) and evidence_matches(w, e)]
            if not matched:
                continue
            inside += 1
            for w in matched:
                hits[w.kind] += 1
                used[id(w)] = w
        if inside < int(conf["min_firings"]) or inside / len(evs) < float(conf["min_share"]):
            continue
        slot = _recurring(sorted(used.values(), key=lambda w: (w.time, w.ref)), tz)
        if slot:
            days = ", ".join(d.title() for d in slot.get("weekdays", [])) or "every day"
            t = slot["times"][0]
            fix = (
                f"The windows recur ({days} {t['start_time']} to {t['end_time']} {slot['location']}): "
                "add a time interval and reference it from this rule's route with "
                "`mute_time_intervals`."
            )
        else:
            fix = (
                "Silence the rule ahead of planned work, or inhibit it while a maintenance alert "
                "fires. Firings inside a planned window are not incidents."
            )
        stats = analysis.rules.get(rule)
        out.append(
            Finding(
                detector="fires_during_maintenance",
                rule=rule,
                instances=stats.instances if stats else 0,
                summary=(
                    f"{inside} of {len(evs)} firings started inside a silence or change window "
                    f"({len(used)} window(s))."
                ),
                fix=fix,
                confidence=stats.confidence if stats else "unknown",
                evidence={
                    "firings_inside": inside,
                    "firings": len(evs),
                    "by_kind": dict(sorted(hits.items())),
                    "windows": len(used),
                    "time_interval": slot,
                },
            )
        )
    return out


def silent_rules(analysis: Analysis, rules: RuleSet | None, conf: dict) -> list[Finding]:
    """Rules with no firings over a long window. Flagged to confirm, never proposed for removal."""
    min_days = float(conf["min_days"])
    if rules is None or analysis.dataset.days < min_days:
        return []
    out = []
    for name, rule in sorted(rules.by_name.items()):
        if name in analysis.rules:
            continue
        out.append(
            Finding(
                detector="silent_rule",
                rule=name,
                instances=0,
                summary=f"No firings in {analysis.dataset.days:.0f} days.",
                fix=(
                    "Ask the owner to confirm it still works: the expression returns data, its "
                    "metrics still exist, and its labels route somewhere. Don't remove it on this "
                    "evidence: it may be the alert you need at 3am."
                ),
                confidence="high",
                evidence={
                    "days": round(analysis.dataset.days, 1),
                    "severity": rule.labels.get("severity", ""),
                    "file": rule.file.name,
                },
            )
        )
    return out
