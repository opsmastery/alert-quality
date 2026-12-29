"""Run the analysis end to end and build the report document (``aqa.report/v1``)."""

from __future__ import annotations

from dataclasses import asdict

from . import __version__
from .analyze import Analysis, analyze, calibrate, label_sample
from .backtest import Backtester, BacktestResult, RangeSource
from .calibrate import suggest_policy_edits
from .config import Config
from .detectors import Finding, authorless_rows, run_detectors
from .draft import draft_missed
from .ingest.dynatrace import SEEN_SETTINGS_SCHEMAS
from .models import AUTHORLESS, RemoteRule
from .rules import RuleSet
from .store import Dataset
from .timeutil import iso

SCHEMA = "aqa.report/v1"


def run(
    ds: Dataset,
    cfg: Config,
    rules: RuleSet | None = None,
    source: RangeSource | None = None,
    labels: dict[str, str] | None = None,
    step_s: float = 60.0,
) -> dict:
    analysis = analyze(ds, cfg)
    findings = run_detectors(analysis, cfg, rules)
    noise_only = noise_only_rules(analysis)
    _limit_to_noise(findings, noise_only)
    backtests = _backtests(analysis, findings, cfg, rules, source, step_s)
    findings += draft_missed(analysis, cfg, source, step_s)
    findings.sort(key=Finding.sort_key)
    report = build_report(analysis, findings, backtests, cfg, rules, source, labels)
    return _add_noise_only(report, noise_only)


NOISE_ONLY = "Analysed for noise only"
_NO_REPLAY = (
    "aqa cannot fetch the data behind a DQL query, so it cannot replay the detector against "
    "other settings: no backtest and no threshold proposal. Its firing history is measured."
)


def _definition(rule: RemoteRule) -> dict:
    return {
        "source": rule.source,
        "object_id": rule.object_id,
        "enabled": rule.enabled,
        "query": rule.query,
        "query_language": rule.query_language,
        "analyzer": rule.analyzer,
        "threshold": rule.threshold,
        "condition": rule.condition,
        "violating_samples": rule.violating_samples,
        "sliding_window": rule.sliding_window,
        "dealerting_samples": rule.dealerting_samples,
        "owner": rule.owner or None,
        "author": rule.author or None,
    }


def noise_only_rules(analysis: Analysis) -> dict[str, dict]:
    """Rules aqa can grade on firing history but cannot backtest, each with the reason.

    A rule defined in a vendor's API, not in a rule file: there is no data aqa can fetch to
    simulate another threshold, and no file to edit.
    """
    by_id = {r.object_id: r for r in analysis.dataset.remote_rules}
    by_name: dict[str, list[RemoteRule]] = {}
    for r in analysis.dataset.remote_rules:
        by_name.setdefault(r.rule, []).append(r)
    events = analysis.events_by_rule()
    out: dict[str, dict] = {}
    for name in sorted(set(analysis.rules) | set(by_name)):
        evs = events.get(name, [])
        object_ids = sorted(
            {e.labels["dynatrace_object_id"] for e in evs if e.labels.get("dynatrace_object_id")}
        )
        definitions = [by_id[i] for i in object_ids if i in by_id] or by_name.get(name, [])
        stats = analysis.rules.get(name)
        if definitions:
            d = definitions[0]
            reason = f"A {d.source.capitalize()} anomaly detector defined in {d.query_language.upper() or 'a query'}. {_NO_REPLAY}"
            if d.threshold is None:
                reason += " It also has no fixed threshold to move (the analyzer sets its own)."
            if len(definitions) > 1:
                reason += f" {len(definitions)} detectors share this name: their firings are graded together."
        elif object_ids:
            reason = (
                "Raised by a detector that is no longer on the tenant: there is no definition "
                "to read, so no backtest and no proposal. Its firing history is measured."
            )
        elif schemas := sorted(
            {
                e.labels["dynatrace_settings_schema"]
                for e in evs
                if e.labels.get("dynatrace_settings_schema")
            }
        ):
            reason = (
                f"Raised by a Dynatrace setting aqa does not read ({', '.join(schemas)}): "
                "there is no query and no threshold to read, so no backtest and no proposal. "
                "Its firing history is measured."
            )
            if unseen := [s for s in schemas if s not in SEEN_SETTINGS_SCHEMAS]:
                reason += (
                    f" aqa has not been checked against a problem from {', '.join(unseen)}: "
                    "it assumes somebody configured the setting. Check that before you "
                    "look for an owner."
                )
            built_in = sum(1 for e in evs if e.labels.get("detection_class") == AUTHORLESS)
            if built_in:
                reason += (
                    f" No setting is behind {built_in} of its {len(evs)} firings: built-in "
                    "detection raised them under the same name. They are counted here and "
                    "are not in the authorless list."
                )
        elif stats is not None and stats.detection_class == AUTHORLESS:
            reason = (
                "Built-in detection with no rule behind it: there is no query and no threshold "
                "to read, so no backtest and no proposal. Its firing history is measured."
            )
        else:
            continue
        out[name] = {
            "rule": name,
            "reason": reason,
            "firings": stats.firings if stats else 0,
            "definition": _definition(definitions[0]) if definitions else None,
        }
    return out


def _limit_to_noise(findings: list[Finding], noise_only: dict[str, dict]) -> None:
    """Drop any proposed change for a noise-only rule, and say why in the fix."""
    for f in findings:
        if f.rule in noise_only and f.detector != "authorless_detection":
            f.change = None
            f.fix += f" {NOISE_ONLY}: no change is proposed. {noise_only[f.rule]['reason']}"


def _add_noise_only(report: dict, noise_only: dict[str, dict]) -> dict:
    report["noise_only"] = [noise_only[name] for name in sorted(noise_only)]
    for rule in report["rules"]:
        entry = noise_only.get(rule["rule"])
        rule["analysis"] = "noise_only" if entry else "full"
        rule["definition"] = entry["definition"] if entry else None
    if noise_only:
        report["notes"].append(
            f"{len(noise_only)} rule(s) analysed for noise only: no backtest and no threshold "
            "proposal, because aqa cannot fetch the data behind them. See the list in the report."
        )
        report["summary"]["noise_only_rules"] = len(noise_only)
    else:
        report["summary"]["noise_only_rules"] = 0
    return report


def _backtests(
    analysis: Analysis,
    findings: list[Finding],
    cfg: Config,
    rules: RuleSet | None,
    source: RangeSource | None,
    step_s: float,
) -> dict[str, BacktestResult]:
    tune_rules: dict[str, bool] = {}
    for f in findings:
        if f.change and f.change.get("kind") == "tune":
            tune_rules[f.rule] = tune_rules.get(f.rule, False) or bool(
                f.change.get("sweep_keep_firing_for")
            )
    if cfg.get("backtest", "rules") == "all" and rules is not None:
        for name in rules.by_name:
            tune_rules.setdefault(name, False)
    results: dict[str, BacktestResult] = {}
    if rules is None or source is None:
        why = (
            "no rule files configured"
            if rules is None
            else "no Prometheus source for range queries"
        )
        for f in findings:
            if f.change and f.change.get("kind") == "tune":
                f.change = None
                f.fix += f" Not backtested: {why}, so no change is proposed."
        return results
    engine = Backtester(
        source,
        cfg,
        analysis.dataset.window_start,
        analysis.dataset.window_end,
        analysis.dataset.incidents,
        step_s=step_s,
    )
    observed = {r: s.firings for r, s in analysis.rules.items()}
    # A name defined more than once pools the firings of every definition, and aqa can't tell
    # which one fired: a backtest of the first definition would score it on all of them.
    ambiguous = set(rules.duplicates)
    for name in sorted(tune_rules):
        rule = rules.get(name)
        if rule is None or name in ambiguous:
            continue
        results[name] = engine.run(rule, observed.get(name, 0), sweep_kff=tune_rules[name])

    extra: list[Finding] = []
    for f in findings:
        if not (f.change and f.change.get("kind") == "tune"):
            continue
        bt = results.get(f.rule)
        if bt is None:
            f.change = None
            if f.rule in ambiguous:
                f.fix += (
                    " Not backtested: this alert name is defined more than once, so its firings "
                    "can't be told apart. Give each definition its own name."
                )
            else:
                f.fix += " Not backtested: the rule is not in the configured rule files."
            continue
        f.backtest = _summary(bt)
        f.change = _tune_change(bt)
        if f.change is None:
            f.fix += f" Backtest: keep the current setting ({bt.reason})."
    flagged = {f.rule for f in findings}
    for name, bt in sorted(results.items()):
        if bt.threshold_in_normal_range and bt.baseline:
            stats = analysis.rules.get(name)
            extra.append(
                Finding(
                    detector="threshold_in_normal_range",
                    rule=name,
                    instances=stats.instances if stats else 0,
                    summary=(
                        f"Threshold {bt.current.setting.threshold:g} sits inside the metric's normal "
                        f"range (median {bt.baseline['median']:g}, median + 3×MAD "
                        f"{bt.baseline['k3']:g}): it fires routinely."
                    ),
                    fix="Move the threshold outside the normal range, as backtested.",
                    confidence=stats.confidence if stats else "unknown",
                    evidence={"baseline": bt.baseline},
                    change=None if name in flagged else _tune_change(bt),
                    backtest=_summary(bt),
                )
            )
    findings.extend(extra)
    findings.sort(key=Finding.sort_key)
    return results


def _tune_change(bt: BacktestResult) -> dict | None:
    if not bt.changed:
        return None
    rec, cur = bt.recommended.setting, bt.current.setting
    change = {"kind": "tune"}
    if rec.threshold != cur.threshold:
        change["threshold"] = rec.threshold
    if rec.for_s != cur.for_s:
        change["for_s"] = rec.for_s
    if rec.keep_firing_for_s != cur.keep_firing_for_s:
        change["keep_firing_for_s"] = rec.keep_firing_for_s
    return change


def _summary(bt: BacktestResult) -> dict:
    return {
        "mode": bt.mode,
        "current": bt.current.as_dict(),
        "recommended": bt.recommended.as_dict() if bt.recommended else None,
        "changed": bt.changed,
        "reason": bt.reason,
    }


def build_report(
    analysis: Analysis,
    findings: list[Finding],
    backtests: dict[str, BacktestResult],
    cfg: Config,
    rules: RuleSet | None,
    source: RangeSource | None,
    labels: dict[str, str] | None,
) -> dict:
    ds = analysis.dataset
    pages = [e for e in analysis.events if e.paged]
    judged = [e for e in pages if e.actioned is not None]
    actioned = sum(1 for e in judged if e.actioned)
    by_detector: dict[str, int] = {}
    for f in findings:
        by_detector[f.detector] = by_detector.get(f.detector, 0) + 1
    notes = list(analysis.notes)
    if rules is None:
        notes.append("No rule files configured: no backtests and nothing to propose.")
    elif rules.duplicates:
        notes.append(
            f"Alert names defined more than once (first one used): {', '.join(sorted(set(rules.duplicates)))}"
        )
    if source is None:
        notes.append("No Prometheus source: rule changes are not backtested.")
    silent_days = float(cfg.get("detectors", "silent_rule", "min_days"))
    if rules is not None and ds.days < silent_days:
        notes.append(
            f"Silent rules not checked: the window is {ds.days:.0f} days and the detector needs "
            f"{silent_days:.0f}."
        )
    if ds.delivery_failures is None:
        notes.append("Alertmanager delivery failures not checked (needs a Prometheus source).")

    sample = label_sample(analysis, int(cfg.get("labels_sample_size") or 15))
    rules_out = []
    for s in sorted(analysis.rules.values(), key=lambda s: (s.score, s.rule)):
        d = asdict(s)
        rule = rules.get(s.rule) if rules else None
        d["rule_file"] = str(rule.file.name) if rule else None
        rules_out.append(d)
    return {
        "schema": SCHEMA,
        "aqa_version": __version__,
        "window": {
            "start": iso(ds.window_start),
            "end": iso(ds.window_end),
            "days": round(ds.days, 2),
        },
        "sources": ds.sources,
        "notes": notes,
        "summary": {
            "rules": len(analysis.rules),
            "firings": len(analysis.events),
            "pages": len(pages),
            "actioned": actioned if judged else None,
            "noise_ratio": round(1 - actioned / len(judged), 3) if judged else None,
            "after_hours_pages": sum(t.after_hours_pages for t in analysis.teams),
            "incidents": len(analysis.coverage),
            "missed_incidents": sum(1 for c in analysis.coverage if c.first_rule is None),
            "late_detections": sum(1 for c in analysis.coverage if c.late),
            "authorless_rules": sum(1 for s in analysis.rules.values() if s.detection_class),
            "findings": dict(sorted(by_detector.items())),
            "paging_connected": analysis.paging_connected,
            "evidence_connected": analysis.evidence_connected,
        },
        "delivery_failures": (
            None if ds.delivery_failures is None else [asdict(d) for d in ds.delivery_failures]
        ),
        "teams": [asdict(t) for t in analysis.teams],
        "rules": rules_out,
        "authorless_detection": authorless_rows(analysis),
        "findings": [f.as_dict() for f in findings],
        "backtests": {name: bt.as_dict() for name, bt in sorted(backtests.items())},
        "incidents": [
            {
                "id": c.incident.incident_id,
                "name": c.incident.name,
                "start": iso(c.incident.start),
                "end": iso(c.incident.end),
                "service": c.incident.service,
                "team": c.incident.team,
                "first_rule": c.first_rule,
                "first_alert": iso(c.first_alert),
                "detection_delay_min": c.delay_min,
                "rules": c.rules,
                "alerts": c.alerts,
                "detected": iso(c.incident.detected),
                "late": c.late,
                "missed": c.first_rule is None,
            }
            for c in analysis.coverage
        ],
        "label_sample": [
            {
                "event_id": e.event_id,
                "rule": e.rule,
                "team": e.team or "unassigned",
                "start": iso(e.start),
                "policy": "unknown"
                if e.actioned is None
                else ("actioned" if e.actioned else "not actioned"),
                "reasons": e.reasons,
            }
            for e in sample
        ],
        "calibration": _calibration(analysis, cfg, labels) if labels else None,
    }


def _calibration(analysis: Analysis, cfg: Config, labels: dict[str, str]) -> dict:
    cal = calibrate(analysis, labels)
    cal["suggestions"] = suggest_policy_edits(analysis, cfg, labels)
    return cal
