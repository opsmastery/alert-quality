"""lab/score.py: the demo replays the lab's cases, so it must pass the lab's ground truth."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

from ruamel.yaml import YAML

from aqa.demo import run_demo

LAB = Path(__file__).resolve().parents[1] / "lab"


def _score_module():
    spec = importlib.util.spec_from_file_location("aqa_lab_score", LAB / "score.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["aqa_lab_score"] = module
    spec.loader.exec_module(module)
    return module


def test_demo_report_passes_the_lab_ground_truth(tmp_path):
    run_demo(tmp_path)
    report = json.loads((tmp_path / "report.json").read_text())
    truth = YAML(typ="safe").load((LAB / "ground-truth.yaml").read_text())
    truth["delivery_failures"]["receivers"] = ["storage-slack"]  # the demo's broken receiver
    # The demo's CPU flaps; the live lab's does not (ground-truth.yaml explains).
    truth["rules"]["CPUHigh"]["findings"].append("flapping")
    checks = _score_module().score(report, truth)
    assert checks and all(c.ok for c in checks), [c for c in checks if not c.ok]


def test_score_fails_when_a_finding_is_missing(tmp_path):
    run_demo(tmp_path)
    report = json.loads((tmp_path / "report.json").read_text())
    report["findings"] = [f for f in report["findings"] if f["detector"] != "duplicate"]
    truth = {"rules": {"KubePodRestartsHigh": {"findings": ["duplicate"]}}}
    (check,) = _score_module().score(report, truth)
    assert not check.ok
