"""Score an aqa report against the lab's ground truth.

    python3 score.py out/report.json ground-truth.yaml

Prints one line per check and exits 1 if any check fails. Needs ruamel.yaml (an aqa dependency).
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from pathlib import Path

from ruamel.yaml import YAML

GRADES = "ABCDF"


@dataclass
class Check:
    name: str
    ok: bool
    detail: str


def _detectors_for(report: dict, rule: str) -> set[str]:
    out = set()
    for f in report["findings"]:
        if f["rule"] == rule or rule in (f.get("evidence") or {}).get("pair", []):
            out.add(f["detector"])
    return out


def _demoted(report: dict, rule: str) -> bool:
    return any(
        f["rule"] == rule and (f.get("change") or {}).get("kind") == "demote"
        for f in report["findings"]
    )


def score(report: dict, truth: dict) -> list[Check]:
    checks: list[Check] = []
    rules = {r["rule"]: r for r in report["rules"]}
    for name, want in (truth.get("rules") or {}).items():
        got = _detectors_for(report, name)
        if name not in rules:
            checks.append(Check(f"{name}: seen", False, "no firings in the window"))
            continue
        for det in want.get("findings") or []:
            checks.append(Check(f"{name}: {det}", det in got, f"found {sorted(got) or 'nothing'}"))
        for det in want.get("not_findings") or []:
            checks.append(
                Check(f"{name}: no {det}", det not in got, f"found {sorted(got) or 'nothing'}")
            )
        if want.get("any_of"):
            hit = sorted(set(want["any_of"]) & got)
            checks.append(
                Check(
                    f"{name}: any of {', '.join(want['any_of'])}",
                    bool(hit),
                    f"found {hit or 'none'}",
                )
            )
        if want.get("min_grade"):
            g = rules[name]["grade"]
            ok = GRADES.index(g) <= GRADES.index(want["min_grade"])
            checks.append(Check(f"{name}: grade {want['min_grade']} or better", ok, f"grade {g}"))
        if want.get("never_demoted"):
            checks.append(Check(f"{name}: not demoted", not _demoted(report, name), ""))
    for receiver in (truth.get("delivery_failures") or {}).get("receivers") or []:
        failures = report.get("delivery_failures") or []
        ok = any(d["receiver"] == receiver and d["failed"] > 0 for d in failures)
        checks.append(Check(f"delivery failure: {receiver}", ok, f"{len(failures)} reported"))
    for service in (truth.get("drafted_rules") or {}).get("services") or []:
        drafts = [
            f
            for f in report["findings"]
            if f["detector"] == "missed_incident"
            and (f.get("change") or {}).get("rule", {}).get("labels", {}).get("service") == service
        ]
        checks.append(Check(f"drafted rule: {service}", bool(drafts), "no draft"))
    for service in (truth.get("missed_incidents") or {}).get("services") or []:
        missed = [i for i in report["incidents"] if i["service"] == service and i["missed"]]
        checks.append(Check(f"missed incident: {service}", bool(missed), f"{len(missed)} missed"))
    return checks


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print(__doc__.strip())
        return 2
    report = json.loads(Path(argv[1]).read_text())
    truth = YAML(typ="safe").load(Path(argv[2]).read_text())
    checks = score(report, truth)
    for c in checks:
        print(
            f"{'PASS' if c.ok else 'FAIL'}  {c.name}{f'  ({c.detail})' if c.detail and not c.ok else ''}"
        )
    failed = sum(1 for c in checks if not c.ok)
    print(f"\n{len(checks) - failed} of {len(checks)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
