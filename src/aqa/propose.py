"""Turn report findings into changed rule files and a pull request description.

Nothing is changed in place unless ``--apply`` is given, and even then only on a new branch.
Every changed file is re-parsed (and checked with ``promtool`` when it is on PATH) before it
is written out.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from ruamel.yaml import YAML

from .config import Config
from .promql import PromQLSplitError, leaves, parse, replace_threshold
from .rules import RuleFileError, RuleSet, dump, edit_rule, load_rule_file
from .timeutil import format_duration

Runner = Callable[[list[str], Path], subprocess.CompletedProcess]


def default_runner(cmd: list[str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, check=False)


class ProposeError(RuntimeError):
    pass


@dataclass
class RuleChange:
    rule: str
    file: Path
    detectors: list[str] = field(default_factory=list)
    expr: str | None = None
    for_s: float | None = None
    keep_firing_for_s: float | None = None
    labels: dict[str, str] = field(default_factory=dict)
    lines: list[str] = field(default_factory=list)
    backtest: dict | None = None


@dataclass
class Proposal:
    changes: list[RuleChange]
    inhibit_rules: list[dict]
    files: dict[Path, str]  # original path -> new content
    skipped: list[str]
    validation: list[str]
    body: str = ""
    title: str = ""
    drafted: list[dict] = field(default_factory=list)  # findings that carry a new rule


DRAFTED_FILE = "aqa-drafted-rules.yml"


def drafted_rules_yaml(rules: list[dict]) -> str:
    """A rule file holding the drafted rules, one group, multi-line expressions as blocks."""
    import io

    from ruamel.yaml.scalarstring import LiteralScalarString

    group = []
    for r in rules:
        r = dict(r)
        if "\n" in r["expr"]:
            r["expr"] = LiteralScalarString(r["expr"] + "\n")
        group.append(r)
    y = YAML()
    y.default_flow_style = False
    y.width = 4096
    buf = io.StringIO()
    buf.write(
        "# Drafted by aqa from incidents no alert caught. Review every rule before merging:\n"
        "# each one was simulated over the analysis window, but it is a draft.\n"
    )
    y.dump({"groups": [{"name": "aqa-drafted", "rules": group}]}, buf)
    return buf.getvalue()


def build_proposal(
    report: dict, rules: RuleSet, cfg: Config, runner: Runner = default_runner
) -> Proposal:
    changes: dict[str, RuleChange] = {}
    inhibit: list[dict] = []
    skipped: list[str] = []
    demote_label = cfg.get("propose", "demote_label")
    demote_to = cfg.get("propose", "demote_to")

    drafted: list[dict] = []
    ambiguous = set(rules.duplicates)
    for f in report["findings"]:
        change = f.get("change")
        if not change:
            continue
        kind = change["kind"]
        if kind == "new_rule":
            if rules.get(change["rule"]["alert"]) is not None:
                skipped.append(
                    f"{change['rule']['alert']}: a rule with this name already exists; draft not written"
                )
                continue
            drafted.append(f)
            continue
        if kind == "inhibit":
            if not change.get("equal"):
                # Reports from before AQA-211 may carry an unscoped inhibition: never write one.
                skipped.append(
                    f"{change['target']}: inhibition by {change['source']} has no shared labels "
                    "for `equal`; it would mute the alert everywhere"
                )
                continue
            entry = {
                "source_matchers": [f'alertname="{change["source"]}"'],
                "target_matchers": [f'alertname="{change["target"]}"'],
            }
            entry["equal"] = list(change["equal"])
            if entry not in inhibit:
                inhibit.append(entry)
            continue
        if f["rule"] in ambiguous:
            msg = (
                f"{f['rule']}: defined more than once in the rule files; aqa can't tell which "
                "definition fired, so it edits none"
            )
            if msg not in skipped:
                skipped.append(msg)
            continue
        rule = rules.get(f["rule"])
        if rule is None:
            skipped.append(f"{f['rule']}: not found in the rule files")
            continue
        rc = changes.setdefault(rule.alert, RuleChange(rule=rule.alert, file=rule.file))
        if f["detector"] not in rc.detectors:
            rc.detectors.append(f["detector"])
        if kind == "demote":
            if rc.labels.get(demote_label) == demote_to:
                rc.lines.append(f"Also: {f['summary']}")  # a second detector, same demotion
                continue
            if rule.labels.get(demote_label) == demote_to:
                skipped.append(f"{rule.alert}: already {demote_label}={demote_to}")
                continue
            rc.labels[demote_label] = demote_to
            rc.lines.append(
                f"Demote: `{demote_label}: {rule.labels.get(demote_label, '(unset)')}` to "
                f"`{demote_to}`. {f['summary']}"
            )
        elif kind == "tune":
            if rc.backtest is not None:
                continue  # one backtest per rule; a second tune finding adds nothing
            if "threshold" in change:
                try:
                    tree = parse(rule.expr)
                    primary = next(lf for lf in leaves(tree) if lf.thresholded)
                    rc.expr = replace_threshold(rule.expr, primary, change["threshold"])
                except (PromQLSplitError, StopIteration) as exc:
                    skipped.append(f"{rule.alert}: could not edit the threshold ({exc})")
                    continue
                rc.lines.append(f"Threshold: `{primary.threshold:g}` to `{change['threshold']:g}`.")
            if "for_s" in change:
                rc.for_s = change["for_s"]
                rc.lines.append(
                    f"`for`: `{format_duration(rule.for_s)}` to `{format_duration(change['for_s'])}`."
                )
            if "keep_firing_for_s" in change:
                rc.keep_firing_for_s = change["keep_firing_for_s"]
                rc.lines.append(
                    f"`keep_firing_for`: `{format_duration(rule.keep_firing_for_s)}` to "
                    f"`{format_duration(change['keep_firing_for_s'])}`."
                )
            rc.backtest = f.get("backtest")
            rc.lines.append(f.get("summary", ""))

    files: dict[Path, str] = {}
    validation: list[str] = []
    for rc in sorted(changes.values(), key=lambda c: (str(c.file), c.rule)):
        if not (rc.expr or rc.for_s is not None or rc.keep_firing_for_s is not None or rc.labels):
            continue
        rf = rules.file_for(rc.file)
        edit_rule(
            rf,
            rules.get(rc.rule),
            expr=rc.expr,
            for_s=rc.for_s,
            keep_firing_for_s=rc.keep_firing_for_s,
            labels=rc.labels or None,
        )
    for rf in rules.files:
        new = dump(rf)
        if new != rf.text:
            files[rf.path] = new
    if drafted:
        first = sorted(rf.path for rf in rules.files)
        folder = first[0].parent if first else Path.cwd()
        path = folder / DRAFTED_FILE
        if path.exists():
            raise ProposeError(f"{path} already exists: merge or remove it before drafting again")
        files[path] = drafted_rules_yaml([f["change"]["rule"] for f in drafted])
    validation += _validate(files, runner)
    proposal = Proposal(
        changes=[c for c in sorted(changes.values(), key=lambda c: c.rule) if c.lines],
        inhibit_rules=inhibit,
        files=files,
        skipped=skipped,
        validation=validation,
        drafted=drafted,
    )
    proposal.title, proposal.body = render_body(report, proposal)
    return proposal


def _validate(files: dict[Path, str], runner: Runner) -> list[str]:
    import tempfile

    results = []
    have_promtool = shutil.which("promtool") is not None
    with tempfile.TemporaryDirectory() as tmp:
        for path, text in sorted(files.items()):
            check = Path(tmp) / path.name
            check.write_text(text)
            try:
                load_rule_file(check)
                for rule in load_rule_file(check).rules:
                    parse(rule.expr)
            except (RuleFileError, PromQLSplitError) as exc:
                raise ProposeError(f"{path}: the edited file does not parse: {exc}") from exc
            if have_promtool:
                res = runner(["promtool", "check", "rules", str(check)], Path(tmp))
                if res.returncode != 0:
                    raise ProposeError(
                        f"{path}: promtool check rules failed:\n{res.stdout}{res.stderr}"
                    )
                results.append(f"{path.name}: promtool check rules passed")
            else:
                results.append(
                    f"{path.name}: YAML and expressions re-parsed (promtool not on PATH)"
                )
    return results


def _bt_table(bt: dict) -> list[str]:
    cur, rec = bt["current"], bt["recommended"]
    rows = [
        "| | Threshold | for | keep_firing_for | Alerts/week | Incidents caught | Unrelated | Median delay (min) |",
        "| --- | ---: | --- | --- | ---: | ---: | ---: | ---: |",
    ]
    for label, r in (("Current", cur), ("Proposed", rec)):
        thr = "" if r["threshold"] is None else f"{r['threshold']:g}"
        delay = "" if r["median_detection_delay_min"] is None else r["median_detection_delay_min"]
        rows.append(
            f"| {label} | {thr} | {r['for']} | {r['keep_firing_for']} | {r['alerts_per_week']} | "
            f"{r['incidents_caught']} | {r['unrelated_alerts']} | {delay} |"
        )
    return rows


def render_body(report: dict, proposal: Proposal) -> tuple[str, str]:
    w = report["window"]
    title = f"aqa: alert rule fixes from {w['start'][:10]} to {w['end'][:10]}"
    lines = [
        f"Alert Quality Analyzer read {w['days']:g} days of history ({w['start']} to {w['end']}) "
        f"from {', '.join(report['sources'])} and proposes the changes below.",
        "",
        "Nothing was applied automatically. Every threshold, `for` and `keep_firing_for` change was "
        "backtested against the same history: it still catches every incident the current setting "
        "caught.",
        "",
    ]
    for note in report["notes"]:
        lines.append(f"> {note}")
    if report["notes"]:
        lines.append("")
    if report.get("delivery_failures"):
        lines.append("## Fix first: delivery failures")
        lines.append("")
        for d in report["delivery_failures"]:
            lines.append(
                f"- `{d['integration']}` {d['receiver']}: {int(d['failed'])} notifications failed."
            )
        lines.append("")
    if proposal.changes:
        lines.append("## Rule changes")
        lines.append("")
        for c in proposal.changes:
            lines.append(f"### `{c.rule}` ({', '.join(c.detectors)})")
            lines.append("")
            lines.append(f"File: `{c.file.name}`")
            lines.append("")
            for line in c.lines:
                if line:
                    lines.append(f"- {line}")
            if c.backtest and c.backtest.get("recommended"):
                lines.append("")
                lines.extend(_bt_table(c.backtest))
                lines.append("")
                lines.append(f"Backtest: {c.backtest['reason']}.")
            lines.append("")
    if proposal.inhibit_rules:
        lines.append("## Alertmanager inhibitions (duplicates)")
        lines.append("")
        lines.append(
            "Add to `inhibit_rules` in alertmanager.yml (also written to `alertmanager-inhibit-rules.yaml`):"
        )
        lines.append("")
        lines.append("```yaml")
        lines.append(_inhibit_yaml(proposal.inhibit_rules).rstrip())
        lines.append("```")
        lines.append("")
    if proposal.drafted:
        lines.append("## Drafted rules (missed incidents)")
        lines.append("")
        lines.append(
            f"New rules in `{DRAFTED_FILE}`, drafted from the signal that led incidents no alert "
            "caught. Each was simulated over the window. Review them: they are drafts."
        )
        lines.append("")
        for f in proposal.drafted:
            ev = f["evidence"]
            rule = f["change"]["rule"]
            lines.append(f"### `{rule['alert']}` ({ev['signal']}, {ev['form'].replace('_', ' ')})")
            lines.append("")
            lines.append(f"- {f['summary']}")
            lines.append(f"- {f['fix']}")
            lines.append(f"- Incidents: {', '.join(ev['incidents'])}")
            lines.append("")
            lines.append("```yaml")
            lines.append(drafted_rules_yaml([rule]).split("rules:\n", 1)[1].rstrip())
            lines.append("```")
            lines.append("")
    if proposal.skipped:
        lines.append("## Not proposed")
        lines.append("")
        lines.extend(f"- {s}" for s in proposal.skipped)
        lines.append("")
    if proposal.validation:
        lines.append("## Validation")
        lines.append("")
        lines.extend(f"- {v}" for v in proposal.validation)
        lines.append("")
    lines.append(
        "The full evidence is in the aqa report (report.html / report.json) for this window."
    )
    return title, "\n".join(lines) + "\n"


def _inhibit_yaml(items: list[dict]) -> str:
    import io

    y = YAML()
    y.default_flow_style = False
    buf = io.StringIO()
    y.dump({"inhibit_rules": items}, buf)
    return buf.getvalue()


def common_root(paths: list[Path]) -> Path:
    if not paths:
        return Path.cwd()
    return Path(os.path.commonpath([str(p.resolve().parent) for p in paths]))


def write_proposal(proposal: Proposal, out_dir: Path, rule_files: list[Path]) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    root = common_root(rule_files)
    written = []
    for path, text in sorted(proposal.files.items()):
        target = out_dir / "rules" / path.resolve().relative_to(root)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
        written.append(target)
    if proposal.inhibit_rules:
        p = out_dir / "alertmanager-inhibit-rules.yaml"
        p.write_text(_inhibit_yaml(proposal.inhibit_rules))
        written.append(p)
    body = out_dir / "PR.md"
    body.write_text(f"# {proposal.title}\n\n{proposal.body}")
    written.append(body)
    summary = {
        "title": proposal.title,
        "changes": [
            {
                "rule": c.rule,
                "file": str(c.file),
                "detectors": c.detectors,
                "expr": c.expr,
                "for": None if c.for_s is None else format_duration(c.for_s),
                "keep_firing_for": None
                if c.keep_firing_for_s is None
                else format_duration(c.keep_firing_for_s),
                "labels": c.labels,
            }
            for c in proposal.changes
        ],
        "inhibit_rules": proposal.inhibit_rules,
        "drafted_rules": [f["change"]["rule"] for f in proposal.drafted],
        "skipped": proposal.skipped,
        "validation": proposal.validation,
    }
    p = out_dir / "changes.json"
    p.write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n")
    written.append(p)
    return written


def _git(runner: Runner, repo: Path, *args: str) -> str:
    res = runner(["git", *args], repo)
    if res.returncode != 0:
        raise ProposeError(
            f"git {' '.join(args)} failed: {res.stderr.strip() or res.stdout.strip()}"
        )
    return res.stdout.strip()


def apply_proposal(
    proposal: Proposal,
    repo: Path,
    branch: str,
    open_pr: str | None = None,
    runner: Runner = default_runner,
    body_file: Path | None = None,
) -> list[str]:
    """Write the changes on a new branch of ``repo``, commit, and optionally push and open a PR.

    Refuses to run on a dirty work tree or to reuse an existing branch name.
    """
    log = []
    repo = repo.resolve()
    top = Path(_git(runner, repo, "rev-parse", "--show-toplevel")).resolve()
    if _git(runner, top, "status", "--porcelain"):
        raise ProposeError(
            f"{top}: the work tree has uncommitted changes; commit or stash them first"
        )
    if (
        runner(["git", "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], top).returncode
        == 0
    ):
        raise ProposeError(f"branch {branch} already exists")
    if not proposal.files and not proposal.inhibit_rules:
        raise ProposeError("nothing to apply: no rule changes and no inhibitions")
    for path in proposal.files:
        try:
            path.resolve().relative_to(top)
        except ValueError as exc:
            raise ProposeError(f"{path} is not inside the repository {top}") from exc
    _git(runner, top, "switch", "-c", branch)
    log.append(f"created branch {branch}")
    for path, text in sorted(proposal.files.items()):
        path.write_text(text)
        _git(runner, top, "add", str(path.resolve().relative_to(top)))
    if proposal.inhibit_rules:
        p = top / "alertmanager-inhibit-rules.aqa.yaml"
        p.write_text(_inhibit_yaml(proposal.inhibit_rules))
        _git(runner, top, "add", p.name)
    rules = ", ".join(c.rule for c in proposal.changes) or "inhibitions"
    _git(runner, top, "commit", "-m", f"fix(alerts): {proposal.title}", "-m", f"Rules: {rules}")
    log.append("committed the proposed changes")
    if open_pr:
        _git(runner, top, "push", "-u", "origin", branch)
        log.append(f"pushed {branch} to origin")
        body_path = body_file or (top / ".git" / "aqa-pr-body.md")
        body_path.write_text(proposal.body)
        if open_pr == "github":
            cmd = [
                "gh",
                "pr",
                "create",
                "--draft",
                "--title",
                proposal.title,
                "--body-file",
                str(body_path),
            ]
        elif open_pr == "gitlab":
            cmd = [
                "glab",
                "mr",
                "create",
                "--draft",
                "--title",
                proposal.title,
                "--description",
                proposal.body,
                "--source-branch",
                branch,
                "--yes",
            ]
        else:
            raise ProposeError(f"unknown PR host {open_pr!r}: use github or gitlab")
        res = runner(cmd, top)
        if res.returncode != 0:
            raise ProposeError(f"{cmd[0]} failed: {res.stderr.strip() or res.stdout.strip()}")
        log.append(
            f"opened a draft {'pull' if open_pr == 'github' else 'merge'} request: {res.stdout.strip()}"
        )
    return log
