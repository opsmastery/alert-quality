import json
import shutil
import subprocess
from datetime import timedelta
from pathlib import Path

import pytest
from conftest import T0, make_config

from aqa.cli import main
from aqa.demo import run_demo
from aqa.propose import ProposeError, apply_proposal, build_proposal, write_proposal
from aqa.rules import edit_rule, load_rule_file, load_rules

RULES = """\
# Team rules. Keep this comment.
groups:
  - name: api
    interval: 30s
    rules:
      - record: job:errors:rate5m   # a recording rule is left alone
        expr: sum by (job) (rate(errors_total[5m]))
      - alert: ApiErrors
        expr: |
          sum(rate(errors_total[5m])) > 5
        for: 1m   # tuned in 2025
        labels:
          severity: page
      - alert: ApiDown
        expr: up{job="api"} == 0
"""


def _report(findings):
    return {
        "schema": "aqa.report/v1",
        "window": {"start": "2026-11-01T00:00:00Z", "end": "2026-12-01T00:00:00Z", "days": 30},
        "sources": ["x"],
        "notes": [],
        "delivery_failures": None,
        "findings": findings,
    }


def _bt():
    row = {
        "threshold": 5.0,
        "for": "1m",
        "keep_firing_for": "0s",
        "alerts_per_week": 9.0,
        "incidents_caught": 1,
        "unrelated_alerts": 30,
        "median_detection_delay_min": 1.0,
    }
    return {
        "mode": "incidents",
        "current": row,
        "recommended": {
            **row,
            "threshold": 8.0,
            "for": "5m",
            "alerts_per_week": 0.5,
            "unrelated_alerts": 0,
        },
        "changed": True,
        "reason": "catches 1 of 1",
    }


def test_edit_keeps_comments_and_block_style(tmp_path):
    p = tmp_path / "rules.yaml"
    p.write_text(RULES)
    rf = load_rule_file(p)
    assert [r.alert for r in rf.rules] == ["ApiErrors", "ApiDown"]
    assert rf.rules[0].interval_s == 30 and rf.rules[0].for_s == 60
    from aqa.rules import dump

    edit_rule(
        rf,
        rf.rules[0],
        expr="sum(rate(errors_total[5m])) > 8\n",
        for_s=300,
        keep_firing_for_s=600,
        labels={"severity": "ticket"},
    )
    edit_rule(rf, rf.rules[1], for_s=120)
    out = dump(rf)
    assert "# Team rules. Keep this comment." in out and "# a recording rule is left alone" in out
    assert "expr: |\n          sum(rate(errors_total[5m])) > 8" in out
    assert "for: 5m" in out and "keep_firing_for: 10m" in out and "severity: ticket" in out
    assert 'up{job="api"} == 0\n        for: 2m' in out


def test_build_proposal_merges_changes_and_writes_files(tmp_path):
    p = tmp_path / "rules" / "api.yaml"
    p.parent.mkdir()
    p.write_text(RULES)
    rules = load_rules([p])
    report = _report(
        [
            {
                "detector": "never_actioned",
                "rule": "ApiErrors",
                "summary": "Paged 40 times.",
                "change": {"kind": "demote"},
            },
            {
                "detector": "self_resolving",
                "rule": "ApiErrors",
                "summary": "80% short.",
                "backtest": _bt(),
                "change": {"kind": "tune", "threshold": 8.0, "for_s": 300.0},
            },
            {
                "detector": "flapping",
                "rule": "ApiErrors",
                "summary": "bursts",
                "backtest": _bt(),
                "change": {"kind": "tune", "threshold": 8.0, "for_s": 300.0},
            },
            {
                "detector": "duplicate",
                "rule": "ApiDown",
                "summary": "dup",
                "change": {
                    "kind": "inhibit",
                    "source": "ApiErrors",
                    "target": "ApiDown",
                    "equal": ["job"],
                },
            },
            {
                "detector": "duplicate",
                "rule": "ApiLatency",
                "summary": "an unscoped inhibition from an older report",
                "change": {"kind": "inhibit", "source": "ApiErrors", "target": "ApiLatency"},
            },
            {
                "detector": "never_actioned",
                "rule": "Missing",
                "summary": "x",
                "change": {"kind": "demote"},
            },
        ]
    )
    prop = build_proposal(report, rules, make_config())
    assert len(prop.changes) == 1 and prop.changes[0].detectors == [
        "never_actioned",
        "self_resolving",
        "flapping",
    ]
    assert prop.skipped == [
        "ApiLatency: inhibition by ApiErrors has no shared labels for `equal`; it would mute "
        "the alert everywhere",
        "Missing: not found in the rule files",
    ]
    assert len(prop.inhibit_rules) == 1 and prop.inhibit_rules[0]["equal"] == ["job"]
    text = prop.files[p]
    assert "> 8\n" in text and "for: 5m" in text and "severity: ticket" in text
    assert text.count("> 8") == 1
    assert "| Proposed | 8 | 5m |" in prop.body
    assert 'alertname="ApiErrors"' in prop.body
    assert "Generated with" not in prop.body
    written = write_proposal(prop, tmp_path / "out", [p])
    names = sorted(x.name for x in written)
    assert names == ["PR.md", "alertmanager-inhibit-rules.yaml", "api.yaml", "changes.json"]
    assert p.read_text() == RULES  # the original is untouched without --apply


def _git(repo, *args):
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_apply_commits_on_a_new_branch_and_opens_a_pr(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")
    _git(repo, "config", "commit.gpgsign", "false")
    p = repo / "api.yaml"
    p.write_text(RULES)
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "init")
    rules = load_rules([p])
    prop = build_proposal(
        _report(
            [
                {
                    "detector": "never_actioned",
                    "rule": "ApiErrors",
                    "summary": "s",
                    "change": {"kind": "demote"},
                }
            ]
        ),
        rules,
        make_config(),
    )
    calls = []

    def runner(cmd, cwd):
        if cmd[0] in ("gh", "glab") or cmd[:2] == ["git", "push"]:
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "https://example.com/pr/1\n", "")
        return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, check=False)

    log = apply_proposal(prop, repo, "aqa/fixes", open_pr="github", runner=runner)
    head = subprocess.run(
        ["git", "branch", "--show-current"], cwd=repo, capture_output=True, text=True
    )
    assert head.stdout.strip() == "aqa/fixes"
    assert "severity: ticket" in p.read_text()
    assert calls[0][:3] == ["git", "push", "-u"] and calls[1][:4] == [
        "gh",
        "pr",
        "create",
        "--draft",
    ]
    assert any("draft pull request" in line for line in log)
    # A second run refuses to reuse the branch, and main was never touched.
    _git(repo, "switch", "-q", "main")
    assert "severity: page" in p.read_text()
    with pytest.raises(ProposeError, match="already exists"):
        apply_proposal(prop, repo, "aqa/fixes", runner=runner)


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_apply_commits_a_proposal_with_only_inhibitions(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")
    _git(repo, "config", "commit.gpgsign", "false")
    p = repo / "api.yaml"
    p.write_text(RULES)
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "init")
    finding = {
        "detector": "duplicate",
        "rule": "ApiLatency",
        "summary": "dup",
        "change": {
            "kind": "inhibit",
            "source": "ApiErrors",
            "target": "ApiLatency",
            "equal": ["job"],
        },
    }
    prop = build_proposal(_report([finding]), load_rules([p]), make_config())
    assert not prop.files and len(prop.inhibit_rules) == 1
    log = apply_proposal(prop, repo, "aqa/inhibit")
    assert "committed the proposed changes" in log
    shown = subprocess.run(
        ["git", "show", "--name-only", "--format=%s", "HEAD"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert "alertmanager-inhibit-rules.aqa.yaml" in shown and "api.yaml\n" not in shown


def test_apply_refuses_an_empty_proposal(tmp_path):
    prop = build_proposal(_report([]), load_rules([]), make_config())

    def runner(cmd, cwd):
        if "--show-toplevel" in cmd:
            return subprocess.CompletedProcess(cmd, 0, str(tmp_path), "")
        # A clean tree, and no branch of that name yet.
        return subprocess.CompletedProcess(cmd, 1 if "--verify" in cmd else 0, "", "")

    with pytest.raises(ProposeError, match="nothing to apply"):
        apply_proposal(prop, tmp_path, "b", runner=runner)


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_apply_refuses_a_dirty_tree(tmp_path):
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "x").write_text("dirty")
    rules_file = repo / "api.yaml"
    rules_file.write_text(RULES)
    prop = build_proposal(
        _report(
            [
                {
                    "detector": "never_actioned",
                    "rule": "ApiErrors",
                    "summary": "s",
                    "change": {"kind": "demote"},
                }
            ]
        ),
        load_rules([rules_file]),
        make_config(),
    )
    with pytest.raises(ProposeError, match="uncommitted"):
        apply_proposal(prop, repo, "b")


def test_demo_end_to_end_is_deterministic(tmp_path):
    r1 = run_demo(tmp_path / "a")
    run_demo(tmp_path / "b")
    a = (tmp_path / "a" / "report.json").read_text()
    assert a == (tmp_path / "b" / "report.json").read_text()
    assert (tmp_path / "a" / "proposals" / "PR.md").read_text() == (
        tmp_path / "b" / "proposals" / "PR.md"
    ).read_text()
    s = r1["summary"]
    assert s["findings"] == {
        "cause_based": 2,
        "delivery_failure": 1,
        "duplicate": 1,
        "fires_during_maintenance": 1,
        "flapping": 2,
        "missed_incident": 1,
        "never_actioned": 4,
        "self_resolving": 2,
        "threshold_in_normal_range": 1,
        "wrong_severity": 1,
    }
    assert s["missed_incidents"] == 1
    # Observed history equals the simulated current setting for every backtested rule.
    for bt in r1["backtests"].values():
        assert bt["observed_firings"] == bt["simulated_current_alerts"]
    # No proposal loses an incident the rule caught.
    for bt in r1["backtests"].values():
        if bt["recommended"]:
            assert bt["recommended"]["incidents_caught"] >= bt["current"]["incidents_caught"]
    # A rule that caught an incident is tuned, not demoted.
    changes = json.loads((tmp_path / "a" / "proposals" / "changes.json").read_text())["changes"]
    by_rule = {c["rule"]: c for c in changes}
    assert by_rule["OrdersQueueBacklog"]["labels"] == {}
    assert by_rule["CPUHigh"]["labels"] == {"severity": "ticket"}
    assert "BillingHeartbeatMissing" not in by_rule and "HighErrorRate" not in by_rule
    html = (tmp_path / "a" / "report.html").read_text()
    assert html.index("Delivery failures") < html.index("Summary")


def test_cli_end_to_end(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert main(["version"]) == 0
    assert main(["init"]) == 0
    assert main(["init"]) == 1  # refuses to overwrite
    assert main(["demo", "--out", "d"]) == 0
    cfg = tmp_path / "aqa.yaml"
    cfg.write_text(
        "sources:\n  alertmanager_archive: d/inputs/alertmanager-archive.jsonl\n"
        "  incidents_csv: d/inputs/incidents.csv\n  evidence: d/inputs/evidence.jsonl\n"
        "rule_files: [d/inputs/rules/*.yaml]\n"
    )
    assert main(["check", "-c", str(cfg)]) == 0
    out = capsys.readouterr().out
    assert "CheckoutLatencyHigh: threshold sweep, compound (2 parts)" in out
    assert "BillingHeartbeatMissing: for/keep_firing_for only" in out
    assert (
        main(
            [
                "ingest",
                "-c",
                str(cfg),
                "--since",
                "2026-11-01T00:00:00Z",
                "--until",
                "2026-12-01T00:00:00Z",
                "--db",
                "x.duckdb",
            ]
        )
        == 0
    )
    assert main(["report", "-c", str(cfg), "--db", "x.duckdb", "--out", "rep"]) == 0
    report = json.loads(Path("rep/report.json").read_text())
    assert any("No Prometheus source" in n for n in report["notes"])
    assert any("No paging source" in n for n in report["notes"])
    assert main(["propose", "-c", str(cfg), "--report", "rep/report.json", "--out", "prop"]) == 0
    assert Path("prop/PR.md").exists()
    assert (
        main(["propose", "-c", str(cfg), "--report", "rep/report.json", "--open-pr", "github"]) == 1
    )


def test_cli_reports_bad_config(tmp_path, capsys):
    bad = tmp_path / "aqa.yaml"
    bad.write_text("sources:\n  splunk: {}\n")
    assert main(["check", "-c", str(bad)]) == 1
    assert "unknown source" in capsys.readouterr().err


def test_ambiguous_alert_names_are_never_edited(tmp_path):
    # The same alert name at two severities: a common pattern. aqa pools their firings, so it
    # can't know which definition a finding is about.
    p = tmp_path / "disk.yaml"
    p.write_text(
        "groups:\n"
        "  - name: disk\n"
        "    rules:\n"
        "      - alert: DiskFull\n"
        "        expr: disk_used_ratio > 0.8\n"
        "        labels:\n"
        "          severity: ticket\n"
        "      - alert: DiskFull\n"
        "        expr: disk_used_ratio > 0.95\n"
        "        labels:\n"
        "          severity: page\n"
    )
    rules = load_rules([p])
    report = _report(
        [
            {
                "detector": "never_actioned",
                "rule": "DiskFull",
                "summary": "x",
                "change": {"kind": "demote"},
            },
            {
                "detector": "self_resolving",
                "rule": "DiskFull",
                "summary": "y",
                "backtest": _bt(),
                "change": {"kind": "tune", "threshold": 0.9},
            },
        ]
    )
    prop = build_proposal(report, rules, make_config())
    assert prop.files == {} and prop.changes == []
    assert len(prop.skipped) == 1 and "defined more than once" in prop.skipped[0]


def test_ambiguous_alert_names_are_not_backtested(tmp_path):
    from aqa.detectors import Finding
    from aqa.pipeline import _backtests

    p = tmp_path / "disk.yaml"
    p.write_text(
        "groups:\n  - name: d\n    rules:\n"
        "      - alert: DiskFull\n        expr: disk_used_ratio > 0.8\n"
        "      - alert: DiskFull\n        expr: disk_used_ratio > 0.95\n"
    )
    rules = load_rules([p])

    class NoQueries:
        def query_range(self, *a):
            raise AssertionError("an ambiguous rule must not be queried")

    class A:
        rules = {}

        class dataset:
            window_start, window_end, incidents = T0, T0 + timedelta(days=7), []

    f = Finding("self_resolving", "DiskFull", 2, "s", "Raise for.", "low", change={"kind": "tune"})
    assert _backtests(A(), [f], make_config(), rules, NoQueries(), 60.0) == {}
    assert f.change is None and "defined more than once" in f.fix
