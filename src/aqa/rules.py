"""Prometheus rule files: load, index by alert name, and edit while keeping comments and layout."""

from __future__ import annotations

import io
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ruamel.yaml import YAML
from ruamel.yaml.scalarstring import FoldedScalarString, LiteralScalarString

from .timeutil import format_duration, parse_duration


def _yaml() -> YAML:
    y = YAML(typ="rt")
    y.preserve_quotes = True
    y.width = 4096
    y.indent(mapping=2, sequence=4, offset=2)
    return y


@dataclass
class AlertRule:
    alert: str
    expr: str
    for_s: float
    keep_firing_for_s: float
    labels: dict[str, str]
    annotations: dict[str, str]
    file: Path
    group: str
    interval_s: float | None
    index: int  # position inside the group's rules list


@dataclass
class RuleFile:
    path: Path
    doc: Any
    text: str
    rules: list[AlertRule] = field(default_factory=list)


class RuleSet:
    def __init__(self, files: list[RuleFile]):
        self.files = files
        self.by_name: dict[str, AlertRule] = {}
        self.duplicates: list[str] = []
        for f in files:
            for r in f.rules:
                if r.alert in self.by_name:
                    self.duplicates.append(r.alert)
                    continue
                self.by_name[r.alert] = r

    def get(self, name: str) -> AlertRule | None:
        return self.by_name.get(name)

    def file_for(self, path: Path) -> RuleFile:
        for f in self.files:
            if f.path == path:
                return f
        raise KeyError(path)


class RuleFileError(ValueError):
    pass


def load_rule_file(path: Path) -> RuleFile:
    text = path.read_text()
    try:
        doc = _yaml().load(text)
    except Exception as exc:  # ruamel raises several error types
        raise RuleFileError(f"{path}: {exc}") from exc
    rf = RuleFile(path=path, doc=doc, text=text)
    if not doc or "groups" not in doc:
        raise RuleFileError(f"{path}: not a Prometheus rule file (no `groups:`)")
    for group in doc["groups"] or []:
        interval = parse_duration(group["interval"]) if group.get("interval") else None
        for idx, rule in enumerate(group.get("rules") or []):
            if "alert" not in rule:
                continue  # recording rule
            rf.rules.append(
                AlertRule(
                    alert=str(rule["alert"]),
                    expr=str(rule["expr"]),
                    for_s=parse_duration(rule.get("for")),
                    keep_firing_for_s=parse_duration(rule.get("keep_firing_for")),
                    labels={str(k): str(v) for k, v in (rule.get("labels") or {}).items()},
                    annotations={
                        str(k): str(v) for k, v in (rule.get("annotations") or {}).items()
                    },
                    file=path,
                    group=str(group.get("name", "")),
                    interval_s=interval,
                    index=idx,
                )
            )
    return rf


def load_rules(paths: list[Path]) -> RuleSet:
    return RuleSet([load_rule_file(p) for p in sorted(paths)])


def _node(rf: RuleFile, rule: AlertRule):
    for group in rf.doc["groups"]:
        if str(group.get("name", "")) == rule.group:
            return group["rules"][rule.index]
    raise KeyError(rule.alert)


def _insert_after(node, key: str, value, after: tuple[str, ...]) -> None:
    if key in node:
        node[key] = value
        return
    keys = list(node.keys())
    pos = len(keys)
    for k in after:
        if k in keys:
            pos = keys.index(k) + 1
    node.insert(pos, key, value)


def edit_rule(
    rf: RuleFile,
    rule: AlertRule,
    *,
    expr: str | None = None,
    for_s: float | None = None,
    keep_firing_for_s: float | None = None,
    labels: dict[str, str] | None = None,
) -> None:
    node = _node(rf, rule)
    if expr is not None and expr != rule.expr:
        old = node["expr"]
        if isinstance(old, LiteralScalarString):
            node["expr"] = LiteralScalarString(expr if expr.endswith("\n") else expr + "\n")
        elif isinstance(old, FoldedScalarString):
            node["expr"] = FoldedScalarString(expr)
        else:
            node["expr"] = expr
    if for_s is not None:
        if for_s <= 0:
            node.pop("for", None)
        else:
            _insert_after(node, "for", format_duration(for_s), ("expr",))
    if keep_firing_for_s is not None:
        if keep_firing_for_s <= 0:
            node.pop("keep_firing_for", None)
        else:
            _insert_after(
                node, "keep_firing_for", format_duration(keep_firing_for_s), ("expr", "for")
            )
    if labels:
        if "labels" not in node:
            _insert_after(node, "labels", {}, ("expr", "for", "keep_firing_for"))
        for k, v in labels.items():
            node["labels"][k] = v


def dump(rf: RuleFile) -> str:
    buf = io.StringIO()
    _yaml().dump(rf.doc, buf)
    return buf.getvalue()
