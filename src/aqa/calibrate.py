"""Suggested policy edits from label disagreements (calibration).

Labels never train anything. This module only looks for a readable edit to the policy file that
would turn disagreements into agreements without breaking labels that already agree:

- **Pages labelled useful that the policy called not actioned.** For each action condition, look
  for matching evidence later than the team's window allows (up to ``calibration.max_within``).
  If enough of them have it, suggest the condition with a longer ``within``. Evidence kinds the
  team's policy doesn't use at all are suggested as new conditions the same way.
- **Pages labelled noise or ticket that the policy called actioned.** If the condition that made
  them actioned only matched late (after every useful page it matched), suggest a shorter
  ``within``. If no page labelled useful relied on it, suggest dropping it for that team.

Every suggestion lists the labels it fixes and the agreeing labels it would break, and is only
made when it fixes more than it breaks. See docs/policy.md.
"""

from __future__ import annotations

import math
from datetime import timedelta

from .analyze import Analysis, PageEvent
from .config import Config
from .policy import Condition, EvidenceIndex, Policy, evidence_matches, parse_condition
from .timeutil import parse_duration

# Conditions whose evidence is a timed record that a longer or shorter window can reach.
TIMED = ("incident_linked", "change_on_service", "runbook_executed", "ticket_created")
NICE = [m * 60 for m in (5, 10, 15, 30, 45)] + [h * 3600 for h in (1, 2, 4, 6, 8, 12, 24, 48, 72)]
NICE += [d * 86400 for d in (4, 5, 7, 14)]


def _human(seconds: float) -> str:
    if seconds % 86400 == 0 and seconds >= 4 * 86400:
        return f"{int(seconds // 86400)}d"
    if seconds % 3600 == 0:
        return f"{int(seconds // 3600)}h"
    return f"{int(seconds // 60)}m"


def _round_up(seconds: float) -> float:
    return next((n for n in NICE if n >= seconds), math.ceil(seconds / 86400) * 86400)


def _round_down(seconds: float) -> float | None:
    below = [n for n in NICE if n < seconds]
    return below[-1] if below else None


def _delay(cond: Condition, e: PageEvent, index: EvidenceIndex, horizon: float) -> float | None:
    """Seconds from the page to the first evidence this condition would accept, within horizon."""
    for ev in index.between(cond.name, e.start, e.start + timedelta(seconds=horizon)):
        if cond.project and ev.project != cond.project:
            continue
        if evidence_matches(ev, e):
            return (ev.time - e.start).total_seconds()
    return None


def _scope(team: str) -> str:
    return "defaults" if team == "unassigned" else f"teams.{team}"


def _snippet(team: str, cond: Condition, within: float | None) -> dict:
    params: dict = {}
    if within is not None:
        params["within"] = _human(within)
    if cond.project:
        params["project"] = cond.project
    item = {cond.name: params} if params else cond.name
    body = {"actioned_if_any": [item]}
    return {"defaults": body} if team == "unassigned" else {"teams": {team: body}}


def suggest_policy_edits(analysis: Analysis, cfg: Config, labels: dict[str, str]) -> list[dict]:
    conf = cfg.get("calibration") or {}
    min_support = int(conf.get("min_support", 2))
    horizon = parse_duration(conf.get("max_within", "7d"))
    policy = Policy(cfg)
    index = EvidenceIndex(analysis.dataset.evidence)
    by_id = {e.event_id: e for e in analysis.events}

    labelled: dict[str, list[tuple[PageEvent, str]]] = {}
    for event_id, label in sorted(labels.items()):
        e = by_id.get(event_id)
        label = label.strip().lower()
        if e is None or e.actioned is None or label not in ("useful", "ticket", "noise"):
            continue
        labelled.setdefault(e.team or "unassigned", []).append((e, label))

    out: list[dict] = []
    for team, rows in sorted(labelled.items()):
        tp = policy.for_team("" if team == "unassigned" else team)
        window = tp.window
        useful_missed = [e for e, lab in rows if lab == "useful" and not e.actioned]
        useful_ok = [e for e, lab in rows if lab == "useful" and e.actioned]
        not_useful = [e for e, lab in rows if lab != "useful"]
        conds = {c.name: c for c in tp.actioned}

        # 1. Useful pages the policy missed: a longer window, or a condition the team lacks.
        for name in TIMED:
            cond = conds.get(name) or parse_condition(name)
            current = cond.within if cond.within is not None else window
            delays = {}
            for e in useful_missed:
                d = _delay(cond, e, index, horizon)
                if d is not None and (name not in conds or d > current):
                    delays[e.event_id] = d
            if len(delays) < min_support:
                continue
            within = _round_up(max(delays.values()))
            if name in conds and within <= current:
                continue
            breaks = [
                e.event_id
                for e in not_useful
                if not e.actioned
                and (d := _delay(cond, e, index, within)) is not None
                and (name not in conds or d > current)
            ]
            if len(breaks) >= len(delays):
                continue
            new = name not in conds
            what = (
                f"add `{name}` within {_human(within)}"
                if new
                else f"extend `{name}` from {_human(current)} to {_human(within)}"
            )
            out.append(
                {
                    "team": team,
                    "scope": _scope(team),
                    "condition": name,
                    "kind": "add" if new else "extend",
                    "text": (
                        f"{team}: {len(delays)} page(s) labelled useful had {name.replace('_', ' ')} "
                        f"evidence {'that the policy does not use' if new else 'after the window'}"
                        f" (latest {_human(_round_up(max(delays.values())))} after the page). "
                        f"Suggest: {what}."
                    ),
                    "policy_edit": _snippet(team, cond, within),
                    "fixes": sorted(delays),
                    "breaks": breaks,
                }
            )

        # 2. Pages labelled noise or ticket that a condition called actioned.
        for name in TIMED:
            cond = conds.get(name)
            if cond is None:
                continue
            current = cond.within if cond.within is not None else window
            wrong = {}
            for e in not_useful:
                if not e.actioned:
                    continue
                d = _delay(cond, e, index, current)
                if d is not None and not any(
                    r for r in e.reasons if not r.startswith(name.replace("_", " "))
                ):
                    wrong[e.event_id] = d
            if len(wrong) < min_support:
                continue
            right = [d for e in useful_ok if (d := _delay(cond, e, index, current)) is not None]
            if not right:
                out.append(
                    {
                        "team": team,
                        "scope": _scope(team),
                        "condition": name,
                        "kind": "remove",
                        "text": (
                            f"{team}: {len(wrong)} page(s) labelled noise or ticket counted as "
                            f"actioned only because of {name.replace('_', ' ')}, and no page "
                            f"labelled useful relied on it. Suggest: remove `{name}` for {team} "
                            "(a team list can't remove a default condition yet: set its `within` "
                            "very short, or give the team its own list)."
                        ),
                        "policy_edit": None,
                        "fixes": sorted(wrong),
                        "breaks": [],
                    }
                )
                continue
            cut = _round_down(min(wrong.values()))
            if cut is None or cut < max(right):
                continue  # late and early evidence overlap: no window separates them
            out.append(
                {
                    "team": team,
                    "scope": _scope(team),
                    "condition": name,
                    "kind": "shorten",
                    "text": (
                        f"{team}: {len(wrong)} page(s) labelled noise or ticket counted as actioned "
                        f"by {name.replace('_', ' ')} at least {_human(_round_up(min(wrong.values())))} "
                        f"after the page, later than every useful one. Suggest: shorten `{name}` "
                        f"from {_human(current)} to {_human(cut)}."
                    ),
                    "policy_edit": _snippet(team, cond, cut),
                    "fixes": sorted(wrong),
                    "breaks": [],
                }
            )
    return out
