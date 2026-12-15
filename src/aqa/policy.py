"""The "actioned" policy: an org default, per-team overrides and per-rule overrides.

One generic evaluator reads the evidence and applies each team's policy. See docs/policy.md.
"""

from __future__ import annotations

import bisect
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from .config import Config, ConfigError
from .models import Evidence
from .timeutil import parse_duration

POSITIVE = (
    "incident_linked",
    "change_on_service",
    "runbook_executed",
    "ticket_created",
    "note_contains",
    "note_added",
)
NEGATIVE = ("silenced", "resolved_before_ack")


@dataclass(frozen=True)
class Condition:
    name: str
    within: float | None = None  # seconds; None means the team window
    project: str = ""
    words: tuple[str, ...] = ()

    def describe(self) -> str:
        if self.name == "note_contains":
            return f"note contains {', '.join(self.words)}"
        extra = []
        if self.within is not None:
            extra.append(f"within {_human(self.within)}")
        if self.project:
            extra.append(f"project {self.project}")
        return self.name + (f" ({', '.join(extra)})" if extra else "")


def _human(seconds: float) -> str:
    if seconds % 3600 == 0:
        return f"{int(seconds // 3600)}h"
    return f"{int(seconds // 60)}m"


def parse_condition(item: Any) -> Condition:
    if isinstance(item, str):
        name, params = item, {}
    elif isinstance(item, dict) and len(item) == 1:
        name, params = next(iter(item.items()))
    else:
        raise ConfigError(f"policy condition must be a name or a one-key mapping: {item!r}")
    if name not in POSITIVE + NEGATIVE:
        raise ConfigError(f"unknown policy condition {name!r}")
    if name == "note_contains":
        words = params if isinstance(params, list) else [params]
        return Condition(name, words=tuple(str(w).lower() for w in words))
    params = params or {}
    if not isinstance(params, dict):
        raise ConfigError(f"{name}: parameters must be a mapping")
    within = parse_duration(params["within"]) if "within" in params else None
    return Condition(name, within=within, project=str(params.get("project", "")))


def _merge_conditions(base: list[Condition], override: list[Condition]) -> list[Condition]:
    """A team's conditions replace the default's of the same name and add the rest."""
    names = {c.name for c in override}
    return [c for c in base if c.name not in names] + list(override)


@dataclass
class TeamPolicy:
    window: float
    actioned: list[Condition]
    not_actioned: list[Condition]


@dataclass
class Verdict:
    actioned: bool
    reasons: list[str] = field(default_factory=list)


class Policy:
    def __init__(self, cfg: Config):
        defaults = cfg.get("defaults") or {}
        self.default = TeamPolicy(
            window=parse_duration(defaults.get("window", "60m")),
            actioned=[parse_condition(i) for i in defaults.get("actioned_if_any", [])],
            not_actioned=[parse_condition(i) for i in defaults.get("not_actioned_if_any", [])],
        )
        self.teams: dict[str, TeamPolicy] = {}
        for team, conf in (cfg.get("teams") or {}).items():
            self.teams[team] = TeamPolicy(
                window=parse_duration(conf["window"]) if "window" in conf else self.default.window,
                actioned=_merge_conditions(
                    self.default.actioned,
                    [parse_condition(i) for i in conf.get("actioned_if_any", [])],
                ),
                not_actioned=_merge_conditions(
                    self.default.not_actioned,
                    [parse_condition(i) for i in conf.get("not_actioned_if_any", [])],
                ),
            )
        self.rules: dict[str, dict] = dict(cfg.get("rules") or {})

    def for_team(self, team: str) -> TeamPolicy:
        return self.teams.get(team, self.default)

    def expected(self, rule: str) -> str | None:
        return (self.rules.get(rule) or {}).get("expected")

    def evaluate(self, event, evidence: EvidenceIndex) -> Verdict:
        """Apply the team's policy to one page. Action evidence wins over negative evidence."""
        team_policy = self.for_team(event.team)
        positive = []
        for cond in team_policy.actioned:
            hit = _check(cond, event, evidence, team_policy.window)
            if hit:
                positive.append(hit)
        if positive:
            return Verdict(True, positive)
        negative = []
        for cond in team_policy.not_actioned:
            hit = _check(cond, event, evidence, team_policy.window)
            if hit:
                negative.append(hit)
        if negative:
            return Verdict(False, negative)
        if event.ack is not None:
            return Verdict(False, ["acknowledged only, nothing else"])
        return Verdict(False, ["no action evidence"])


class EvidenceIndex:
    """Evidence grouped by kind and sorted by time, for window lookups."""

    def __init__(self, evidence: list[Evidence]):
        self.by_kind: dict[str, list[Evidence]] = {}
        for ev in sorted(evidence, key=lambda e: (e.time, e.kind, e.ref)):
            self.by_kind.setdefault(ev.kind, []).append(ev)
        self.times = {k: [e.time for e in v] for k, v in self.by_kind.items()}

    def between(self, kind: str, start: datetime, end: datetime) -> list[Evidence]:
        items = self.by_kind.get(kind, [])
        times = self.times.get(kind, [])
        return items[bisect.bisect_left(times, start) : bisect.bisect_right(times, end)]

    def all(self, kind: str) -> list[Evidence]:
        return self.by_kind.get(kind, [])

    def __bool__(self) -> bool:
        return bool(self.by_kind)


def label_matches(labels: dict[str, str], name: str, spec) -> bool:
    """One Alertmanager matcher against a label set. A missing label matches as "".

    ``spec`` is a plain value (equal), ``{"op": "=" | "!=" | "=~" | "!~", "value": ...}``, or a
    list of those when one label has several matchers. Regexes are anchored, as in Alertmanager.
    A regex Python can't compile matches nothing, so the silence never widens.
    """
    if isinstance(spec, list):
        return all(label_matches(labels, name, s) for s in spec)
    value = labels.get(name, "")
    if not isinstance(spec, dict):
        return value == str(spec)
    op, target = spec.get("op", "="), str(spec.get("value", ""))
    if op == "=":
        return value == target
    if op == "!=":
        return value != target
    if op in ("=~", "!~"):
        try:
            hit = re.fullmatch(target, value) is not None
        except re.error:
            return False
        return hit if op == "=~" else not hit
    return False


def evidence_matches(ev: Evidence, event) -> bool:
    if ev.fingerprint:
        return ev.fingerprint == event.fingerprint
    if ev.matchers:
        return all(label_matches(event.labels, k, spec) for k, spec in ev.matchers.items())
    if ev.rule:
        if ev.rule != event.rule:
            return False
        return not (ev.service and event.service and ev.service != event.service)
    return bool(ev.service) and ev.service == event.service


def _check(cond: Condition, event, evidence: EvidenceIndex, window: float) -> str | None:
    within = cond.within if cond.within is not None else window
    if cond.name == "resolved_before_ack":
        if event.end is not None and event.paged and (event.ack is None or event.end < event.ack):
            return "resolved before anyone acknowledged"
        return None
    if cond.name == "note_added":
        return "responder note" if event.notes else None
    if cond.name == "note_contains":
        for note in event.notes:
            low = note.lower()
            for word in cond.words:
                if word in low:
                    return f"note contains {word!r}"
        until = event.start + timedelta(seconds=within)
        for ev in evidence.between("note", event.start, until):
            if evidence_matches(ev, event):
                low = ev.text.lower()
                for word in cond.words:
                    if word in low:
                        return f"note contains {word!r}"
        return None
    if cond.name == "silenced":
        for ev in evidence.all("silenced"):
            if not evidence_matches(ev, event):
                continue
            ends = ev.end or ev.time
            if ev.time <= event.start + timedelta(seconds=within) and ends >= event.start:
                return f"silenced ({ev.ref or ev.source})"
        return None
    until = event.start + timedelta(seconds=within)
    for ev in evidence.between(cond.name, event.start, until):
        if cond.project and ev.project != cond.project:
            continue
        if evidence_matches(ev, event):
            label = cond.name.replace("_", " ")
            return f"{label}{f' {ev.ref}' if ev.ref else ''}"
    return None
