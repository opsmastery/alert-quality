"""The ``aqa`` command line: init, check, ingest, report, propose, demo, version."""

from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path

from . import __version__
from .config import SAMPLE_CONFIG, ConfigError, load_config
from .ingest import SourceError, resolve_window, run_ingest
from .timeutil import parse_duration

# Sources `aqa ingest --source` can set up from environment variables alone.
ENV_SOURCES = ("dynatrace",)
DEFAULT_DB = "aqa-out/aqa.duckdb"
DEFAULT_OUT = "aqa-out"


def _err(msg: str) -> int:
    print(f"aqa: error: {msg}", file=sys.stderr)
    return 1


def cmd_init(args) -> int:
    path = Path(args.path)
    if path.exists() and not args.force:
        return _err(f"{path} already exists (use --force to overwrite)")
    path.write_text(SAMPLE_CONFIG)
    print(f"wrote {path}; edit the sources, then run `aqa check -c {path}`")
    return 0


def cmd_check(args) -> int:
    from .policy import Policy
    from .promql import PromQLSplitError, leaves, parse
    from .rules import RuleFileError, load_rules

    cfg = load_config(args.config)
    Policy(cfg)  # raises on a bad policy
    print(f"config: ok ({args.config})")
    srcs = cfg.get("sources") or {}
    print(f"sources: {', '.join(sorted(srcs)) or 'none'}")
    try:
        rules = load_rules(cfg.rule_files())
    except RuleFileError as exc:
        return _err(str(exc))
    print(f"rule files: {len(rules.files)}, alert rules: {len(rules.by_name)}")
    for name in sorted(rules.by_name):
        rule = rules.by_name[name]
        try:
            tree = parse(rule.expr)
            lv = leaves(tree)
            kind = (
                "threshold sweep"
                if any(lf.thresholded for lf in lv)
                else "for/keep_firing_for only"
            )
            if len(lv) > 1:
                kind += f", compound ({len(lv)} parts)"
        except PromQLSplitError as exc:
            kind = f"opaque ({exc})"
        print(f"  {name}: {kind}")
    for name in sorted(set(rules.duplicates)):
        print(f"  warning: {name} is defined more than once; the first definition is used")
    return 0


def cmd_ingest(args) -> int:
    from .store import Store

    if args.source and not Path(args.config).exists():
        cfg = load_config(None)  # one source from the environment needs no file
    else:
        cfg = load_config(args.config)
    if args.source:
        # Only this source, with whatever the config says about it.
        cfg.data["sources"] = {args.source: (cfg.get("sources") or {}).get(args.source) or {}}
    start, end = resolve_window(cfg, args.since, args.until, args.days)
    with Store(args.db) as store:
        summary = run_ingest(cfg, store, start, end)
    counts = ", ".join(f"{k}: {v}" for k, v in sorted(summary.counts.items()))
    print(f"ingested {start.isoformat()} to {end.isoformat()} from {', '.join(summary.sources)}")
    print(f"  {counts}")
    if "dynatrace_scanned_bytes" in summary.counts:
        print(
            f"  Dynatrace: {summary.counts['dynatrace_queries']} DQL query(ies), "
            f"{summary.counts['dynatrace_scanned_bytes']} bytes scanned"
        )
    print(f"  store: {args.db}")
    return 0


def _read_labels(path: str) -> dict[str, str]:
    with open(path, newline="") as fh:
        return {row["event_id"]: row["label"] for row in csv.DictReader(fh)}


def cmd_report(args) -> int:
    from . import pipeline
    from .ingest.prometheus import PrometheusClient
    from .report import write_html, write_json
    from .rules import load_rules
    from .store import Store

    cfg = load_config(args.config)
    if not Path(args.db).exists():
        return _err(f"{args.db} not found; run `aqa ingest` first")
    with Store(args.db) as store:
        ds = store.load()
    files = cfg.rule_files()
    rules = load_rules(files) if files else None
    source = None
    step = 60.0
    prom = (cfg.get("sources") or {}).get("prometheus")
    if prom and not args.no_backtest:
        source = PrometheusClient.from_config(
            prom, max_points=int(cfg.get("backtest", "max_points_per_query"))
        )
        step = parse_duration(prom.get("step", "60s"))
    labels = _read_labels(args.labels) if args.labels else None
    report = pipeline.run(ds, cfg, rules=rules, source=source, labels=labels, step_s=step)
    out = Path(args.out)
    write_json(report, out / "report.json")
    write_html(report, out / "report.html")
    s = report["summary"]
    print(f"rules: {s['rules']}, pages: {s['pages']}, findings: {sum(s['findings'].values())}")
    for name, count in s["findings"].items():
        print(f"  {name}: {count}")
    if source is not None:
        print(f"  backtest range queries: {source.queries}")
    print(f"wrote {out / 'report.html'} and {out / 'report.json'}")
    return 0


def cmd_propose(args) -> int:
    from .propose import apply_proposal, build_proposal, write_proposal
    from .rules import load_rules

    cfg = load_config(args.config)
    report = json.loads(Path(args.report).read_text())
    if report.get("schema") != "aqa.report/v1":
        return _err(f"{args.report} is not an aqa report")
    files = cfg.rule_files()
    if not files:
        return _err("no rule_files in the config: nothing to edit")
    rules = load_rules(files)
    proposal = build_proposal(report, rules, cfg)
    written = write_proposal(proposal, Path(args.out), files)
    print(f"{len(proposal.changes)} rule change(s), {len(proposal.inhibit_rules)} inhibition(s)")
    for p in written:
        print(f"  wrote {p}")
    for line in proposal.validation:
        print(f"  {line}")
    if args.apply:
        end = report["window"]["end"][:10]
        branch = args.branch or f"aqa/alert-fixes-{end}"
        for line in apply_proposal(proposal, Path(args.repo), branch, open_pr=args.open_pr):
            print(f"  {line}")
    return 0


def cmd_demo(args) -> int:
    from .demo import run_demo

    out = Path(args.out)
    report = run_demo(out)
    s = report["summary"]
    print("demo: synthetic data from the aqa lab cases")
    print(f"  rules: {s['rules']}, pages: {s['pages']}, noise ratio: {s['noise_ratio']:.0%}")
    for name, count in s["findings"].items():
        print(f"  {name}: {count}")
    print(f"  report: {out / 'report.html'}")
    print(f"  proposal: {out / 'proposals' / 'PR.md'}")
    return 0


def cmd_version(args) -> int:
    print(f"aqa {__version__}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="aqa",
        description="Alert Quality Analyzer: grade alert rules from paging history and propose "
        "backtested fixes. Reads history read-only; never changes anything on its own.",
    )
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("init", help="write a sample aqa.yaml")
    s.add_argument("--path", default="aqa.yaml")
    s.add_argument("--force", action="store_true", help="overwrite an existing file")
    s.set_defaults(func=cmd_init)

    s = sub.add_parser("check", help="validate aqa.yaml, the policy and the rule files")
    s.add_argument("-c", "--config", default="aqa.yaml")
    s.set_defaults(func=cmd_check)

    s = sub.add_parser(
        "ingest", help="read alert, paging, incident and evidence history (read-only)"
    )
    s.add_argument("-c", "--config", default="aqa.yaml")
    s.add_argument("--db", default=DEFAULT_DB, help=f"analysis store (default {DEFAULT_DB})")
    s.add_argument("--since", help="window start, RFC 3339")
    s.add_argument("--until", help="window end, RFC 3339 (default: now)")
    s.add_argument("--days", type=float, help="window length in days (default 30)")
    s.add_argument(
        "--source",
        choices=sorted(ENV_SOURCES),
        help="read this source only, set up from the environment when aqa.yaml has no block "
        "for it. --source dynatrace reads anomaly detectors and problems with DT_ENVIRONMENT "
        "and DT_PLATFORM_TOKEN (read-only; Dynatrace rules are analysed for noise only)",
    )
    s.set_defaults(func=cmd_ingest)

    s = sub.add_parser("report", help="grade rules, run detectors and backtests, write HTML + JSON")
    s.add_argument("-c", "--config", default="aqa.yaml")
    s.add_argument("--db", default=DEFAULT_DB)
    s.add_argument("--out", default=DEFAULT_OUT, help=f"output folder (default {DEFAULT_OUT})")
    s.add_argument("--labels", help="CSV of human labels (event_id,label) for calibration")
    s.add_argument("--no-backtest", action="store_true", help="skip range queries")
    s.set_defaults(func=cmd_report)

    s = sub.add_parser("propose", help="write changed rule files and a pull request description")
    s.add_argument("-c", "--config", default="aqa.yaml")
    s.add_argument("--report", default=f"{DEFAULT_OUT}/report.json")
    s.add_argument("--out", default=f"{DEFAULT_OUT}/proposals")
    s.add_argument(
        "--apply", action="store_true", help="commit the changes on a new branch of --repo"
    )
    s.add_argument("--repo", default=".", help="git repository holding the rule files")
    s.add_argument("--branch", help="branch name (default aqa/alert-fixes-<window end>)")
    s.add_argument(
        "--open-pr", choices=["github", "gitlab"], help="push the branch and open a draft PR"
    )
    s.set_defaults(func=cmd_propose)

    s = sub.add_parser("demo", help="run everything on synthetic lab data (no Prometheus needed)")
    s.add_argument("--out", default="aqa-demo")
    s.set_defaults(func=cmd_demo)

    s = sub.add_parser("version", help="print the version")
    s.set_defaults(func=cmd_version)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if getattr(args, "open_pr", None) and not args.apply:
        return _err("--open-pr needs --apply")
    try:
        return args.func(args)
    except (ConfigError, SourceError, ValueError, OSError) as exc:
        return _err(str(exc))
    except Exception as exc:  # the propose step raises its own error type
        if type(exc).__name__ in ("ProposeError", "RuleFileError"):
            return _err(str(exc))
        raise


if __name__ == "__main__":
    sys.exit(main())
