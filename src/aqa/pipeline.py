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
    backtests = _backtests(analysis, findings, cfg, rules, source, step_s)
    findings += draft_missed(analysis, cfg, source, step_s)
    findings.sort(key=Finding.sort_key)
    return build_report(analysis, findings, backtests, cfg, rules, source, labels)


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
