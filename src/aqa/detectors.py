"""Detectors: each reads the per-rule timeline and proposes one specific kind of fix.

Findings are rolled up by template: one finding per rule, with the number of instances
(label sets) it covers.
"""

from __future__ import annotations

import bisect
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import timedelta

from .analyze import Analysis
from .config import Config
from .timeutil import parse_duration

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


def run_detectors(analysis: Analysis, cfg: Config) -> list[Finding]:
    det = cfg.get("detectors")
    findings: list[Finding] = []
    findings += delivery_failures(analysis)
    findings += never_actioned(analysis, det["never_actioned"])
    findings += self_resolving(analysis, det["self_resolving"])
    findings += flapping(analysis, det["flapping"])
    findings += duplicates(analysis, det["duplicate"])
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
