"""Detectors: each reads the per-rule timeline and proposes one specific kind of fix.

Findings are rolled up by template: one finding per rule, with the number of instances
(label sets) it covers.
"""

from __future__ import annotations

import bisect
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import timedelta
from zoneinfo import ZoneInfo

from .analyze import Analysis, _parse_hhmm, is_after_hours
from .config import Config
from .models import AUTHORLESS, Evidence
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
            "missed_incident": 0.5,
            "never_actioned": 1,
            "self_resolving": 2,
            "flapping": 3,
            "duplicate": 4,
            "threshold_in_normal_range": 5,
            "wrong_severity": 6,
            "cause_based": 7,
            "fires_during_maintenance": 8,
            "silent_rule": 9,
            "authorless_detection": 9.5,
        }
        return (order.get(self.detector, 10), self.rule)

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
    ah = cfg.get("after_hours") or {}
    hours = (_parse_hhmm(ah.get("start", "22:00")), _parse_hhmm(ah.get("end", "07:00")))
    findings += wrong_severity(analysis, det["wrong_severity"], tz, hours)
    findings += cause_based(analysis, rules, det["cause_based"])
    findings += silent_rules(analysis, rules, det["silent_rule"])
    findings += authorless_detection(analysis)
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
                fix=(
                    f"Fix the {target} integration (credentials, URL, rate limits) before tuning rules."
                    + (
                        ""
                        if d.receiver and not d.receiver.startswith("one of: ")
                        else " Alertmanager did not say which receiver failed: run it with"
                        " --enable-feature=receiver-name-in-metrics (v0.28 or later) so it does."
                    )
                ),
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
            if equal:
                fix = (
                    f"Merge the two rules, or inhibit {target} while {source} fires "
                    f"(Alertmanager inhibition, equal on {', '.join(equal)})."
                )
                change: dict | None = {
                    "kind": "inhibit",
                    "source": source,
                    "target": target,
                    "equal": equal,
                }
            else:
                # An inhibition without `equal` mutes the target everywhere whenever the source
                # fires anywhere: in every cluster and namespace. Don't propose one.
                fix = (
                    f"Merge the two rules, or inhibit {target} while {source} fires. They share "
                    f"none of {', '.join(EQUAL_LABEL_CANDIDATES)}, so aqa can't scope an "
                    "inhibition: add a shared label to both rules first, then inhibit with "
                    "`equal` on it."
                )
                change = None
            out.append(
                Finding(
                    detector="duplicate",
                    rule=target,
                    instances=analysis.rules[target].instances,
                    summary=(
                        f"{a} fires within {int(within.total_seconds())}s of {b} "
                        f"{s_ab:.0%} of the time ({b} with {a}: {s_ba:.0%})."
                    ),
                    fix=fix,
                    confidence=analysis.rules[target].confidence,
                    evidence={
                        "pair": [a, b],
                        "share_a_with_b": round(s_ab, 3),
                        "share_b_with_a": round(s_ba, 3),
                    },
                    change=change,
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


def wrong_severity(analysis: Analysis, conf: dict, tz: ZoneInfo, hours: tuple) -> list[Finding]:
    """Pages at night that nobody answers until morning: the page could have been a ticket."""
    if not analysis.paging_connected:
        return []  # without acks, "answered at night" is unknown
    start, end = hours
    out = []
    for rule, evs in sorted(analysis.events_by_rule().items()):
        stats = analysis.rules[rule]
        if stats.expected == "rare_and_actioned":
            continue
        night = [e for e in evs if e.paged and is_after_hours(e.start, tz, start, end)]
        if len(night) < int(conf["min_night_pages"]):
            continue
        waited = [
            e
            for e in night
            if e.ack is None
            or not is_after_hours(e.ack, tz, start, end)
            or e.ack - e.start > timedelta(hours=12)
        ]
        share = len(waited) / len(night)
        if share < float(conf["min_share"]):
            continue
        caught = stats.incidents_first + stats.incidents_late
        if caught:
            change = None
            fix = (
                f"It caught {caught} incident(s), so keep it, but route its night pages to business "
                "hours (`active_time_intervals` on its route) or raise the threshold so only urgent "
                "cases page at night."
            )
        else:
            change = {"kind": "demote"}
            fix = (
                "Lower its severity so it opens a ticket for the morning, or route it with "
                "`active_time_intervals` so it only pages in business hours."
            )
        out.append(
            Finding(
                detector="wrong_severity",
                rule=rule,
                instances=stats.instances,
                summary=(
                    f"{len(night)} pages after hours; {len(waited)} ({share:.0%}) waited until "
                    "morning for an acknowledgement or got none."
                ),
                fix=fix,
                confidence=stats.confidence,
                evidence={
                    "night_pages": len(night),
                    "waited_until_morning": len(waited),
                    "share": round(share, 3),
                    "incidents_caught": caught,
                },
                change=change,
            )
        )
    return out


PROMQL_KEYWORDS = {"and", "or", "unless", "bool", "offset", "by", "without", "on", "ignoring"}
PROMQL_KEYWORDS |= {"group_left", "group_right", "inf", "nan"}


def metric_names(expr: str) -> list[str]:
    """Metric names in a PromQL expression: identifiers that aren't functions, labels or keywords."""
    text = re.sub(r'"(?:[^"\\]|\\.)*"', "", expr)  # strings
    text = re.sub(r"\{[^}]*\}", "", text)  # label matchers
    text = re.sub(r"\[[^\]]*\]", "", text)  # range selectors
    text = re.sub(
        r"\b(by|without|on|ignoring|group_left|group_right)\s*\([^)]*\)", "", text
    )  # label lists
    names = set()
    for m in re.finditer(r"(?<![\w.])([a-zA-Z_:][a-zA-Z0-9_:]*)(\s*\()?", text):
        word, call = m.group(1), m.group(2)
        if call or word.lower() in PROMQL_KEYWORDS:
            continue
        names.add(word)
    return sorted(names)


def cause_based(analysis: Analysis, rules: RuleSet | None, conf: dict) -> list[Finding]:
    """Paging on a cause (CPU, memory, disk) that never lined up with a user-facing incident."""
    if rules is None or not analysis.dataset.incidents:
        return []  # "no user-facing impact" needs incident records to mean anything
    patterns = [re.compile(p, re.IGNORECASE) for p in conf["metric_patterns"]]
    out = []
    for name, stats in sorted(analysis.rules.items()):
        rule = rules.get(name)
        if rule is None or stats.pages < int(conf["min_pages"]):
            continue
        if stats.incidents_first or stats.incidents_late:
            continue
        names = metric_names(rule.expr)
        causes = [n for n in names if any(p.search(n) for p in patterns)]
        if not causes:
            continue
        services = ", ".join(stats.services) or "the services behind it"
        out.append(
            Finding(
                detector="cause_based",
                rule=name,
                instances=stats.instances,
                summary=(
                    f"Pages on {', '.join(causes)} ({stats.pages} pages) and matched none of the "
                    f"{len(analysis.dataset.incidents)} incidents in the window."
                ),
                fix=(
                    f"Page on what users feel instead: an SLO burn-rate alert on the error ratio or "
                    f"latency of {services}. Keep this rule as a ticket or a dashboard signal for "
                    "diagnosis."
                ),
                confidence=stats.confidence,
                evidence={
                    "cause_metrics": causes,
                    "pages": stats.pages,
                    "incidents_in_window": len(analysis.dataset.incidents),
                },
            )
        )
    return out


def authorless_rows(analysis: Analysis) -> list[dict]:
    """Alerts no person wrote a rule for, with what the window shows about each.

    ``owner`` is always ``None``: there is no rule, so there is no author, and aqa does not
    make one up from the service or the entity.
    """
    by_rule = analysis.events_by_rule()
    rows = []
    for stats in analysis.rules.values():
        every = by_rule.get(stats.rule, [])
        # Counted per firing: a name can also hold firings a rule or a setting raised, and
        # those are left out of the row and counted in ``other_firings``.
        evs = [e for e in every if e.labels.get("detection_class") == AUTHORLESS]
        if not evs:
            continue
        pages = [e for e in evs if e.paged]
        judged = [e for e in pages if e.actioned is not None]
        actioned = sum(1 for e in pages if e.actioned)
        rows.append(
            {
                "rule": stats.rule,
                "owner": None,
                "sources": sorted({e.labels.get("category", "") for e in evs} - {""}),
                "entities": sorted({e.labels["entity"] for e in evs if e.labels.get("entity")}),
                "services": sorted({e.service for e in evs if e.service}),
                "instances": len({e.fingerprint for e in evs}),
                "firings": len(evs),
                "pages": len(pages),
                "actioned": actioned if judged else None,
                "actionable_rate": round(actioned / len(judged), 3) if judged else None,
                "confidence": stats.confidence if pages else "unknown",
                "other_firings": len(every) - len(evs),
            }
        )
    rows.sort(key=lambda r: (-r["firings"], r["rule"]))
    return rows


def authorless_detection(analysis: Analysis) -> list[Finding]:
    """One finding per alert that a vendor's built-in detection raised with no rule behind it."""
    out = []
    for row in authorless_rows(analysis):
        if row["actionable_rate"] is None:
            acted = "whether anyone acted on them is unknown (no paging or evidence source)"
        else:
            acted = f"{row['actioned']} of {row['pages']} page(s) were actioned"
        where = f" on {len(row['entities'])} entity(ies)" if row["entities"] else ""
        shared = ""
        if row["other_firings"]:
            shared = (
                f" {row['other_firings']} more firing(s) under this name have a rule or a "
                "setting behind them and are not counted here."
            )
        out.append(
            Finding(
                detector="authorless_detection",
                rule=row["rule"],
                instances=row["instances"],
                summary=(
                    f"Raised by built-in detection, not by a rule a person wrote: "
                    f"{row['firings']} firing(s){where} in the window, and {acted}. "
                    f"It has no rule file and no owner.{shared}"
                ),
                fix=(
                    "Nothing to edit. Ask the team that runs the affected service to adopt it "
                    "as an alert they own, tune the built-in detection for these entities, or "
                    "turn it off there."
                ),
                confidence=row["confidence"],
                evidence=row,
            )
        )
    return out
