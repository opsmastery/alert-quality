"""Load and validate ``aqa.yaml``. See docs/configuration.md for every key."""

from __future__ import annotations

import copy
import glob
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ruamel.yaml import YAML

from .timeutil import parse_duration

DEFAULTS: dict[str, Any] = {
    "window": {"days": 30},
    "timezone": "UTC",
    "after_hours": {"start": "22:00", "end": "07:00"},
    "shift_hours": 168,
    "sources": {},
    "rule_files": [],
    "defaults": {
        "window": "60m",
        "actioned_if_any": [
            "incident_linked",
            "change_on_service",
            "runbook_executed",
            {"ticket_created": {"within": "24h"}},
        ],
        "not_actioned_if_any": ["silenced", "resolved_before_ack"],
    },
    "teams": {},
    "rules": {},
    "detectors": {
        "never_actioned": {"min_firings_per_30d": 10, "max_actionable_rate": 0.10},
        "self_resolving": {"max_duration": "5m", "min_share": 0.5},
        "flapping": {"cycles": 3, "within": "1h", "min_episodes": 2},
        "duplicate": {"within": "2m", "min_share": 0.8, "min_firings": 5},
        "page_match": {"within": "5m"},
        "maintenance": {"min_firings": 3, "min_share": 0.2},
        "silent_rule": {"min_days": 90},
        "wrong_severity": {"min_night_pages": 5, "min_share": 0.8},
        "cause_based": {
            "min_pages": 5,
            "metric_patterns": [
                "cpu",
                "memory",
                "node_load",
                "node_disk",
                "filesystem",
                "inode",
                "swap",
            ],
        },
    },
    "backtest": {
        "lead_time": "15m",
        "noise_budget_per_week": 2,
        "rules": "flagged",
        "for_grid": ["0s", "1m", "2m", "5m", "10m", "15m", "30m"],
        "keep_firing_for_grid": ["0s", "5m", "10m", "15m"],
        "threshold_factors": [0.8, 0.9, 1.1, 1.25, 1.5, 2.0],
        "baseline_k": [3, 5],
        "max_points_per_query": 11000,
    },
    "propose": {"demote_label": "severity", "demote_to": "ticket"},
    "calibration": {"min_support": 2, "max_within": "7d"},
    "missed_incident": {
        "slo_target": 0.999,
        # Tried per service with $service replaced; one range query each. Ratios use [5m]
        # (the burn-rate draft swaps in [1h] for its long window).
        "signals": [
            {
                "name": "error ratio",
                "kind": "ratio",
                "expr": 'sum(rate(http_requests_errors_total{service="$service"}[5m])) / '
                'sum(rate(http_requests_total{service="$service"}[5m]))',
            },
            {
                "name": "5xx ratio",
                "kind": "ratio",
                "expr": 'sum(rate(http_requests_total{service="$service",code=~"5.."}[5m])) / '
                'sum(rate(http_requests_total{service="$service"}[5m]))',
            },
            {
                "name": "5xx ratio (OpenTelemetry)",
                "kind": "ratio",
                "expr": "sum(rate(http_server_request_duration_seconds_count"
                '{service_name="$service",http_response_status_code=~"5.."}[5m])) / '
                "sum(rate(http_server_request_duration_seconds_count"
                '{service_name="$service"}[5m]))',
            },
            {
                "name": "p99 latency",
                "kind": "latency",
                "expr": "histogram_quantile(0.99, sum by (le) "
                '(rate(http_request_duration_seconds_bucket{service="$service"}[5m])))',
            },
        ],
    },
    "labels_sample_size": 15,
}

KNOWN_TOP_LEVEL = set(DEFAULTS) | {"labels"}
KNOWN_SOURCES = {
    "alertmanager_archive",
    "prometheus",
    "alertmanager",
    "pagerduty",
    "opsgenie",
    "grafana_oncall",
    "incident_io",
    "dynatrace",
    "incidents_csv",
    "evidence",
}


class ConfigError(ValueError):
    pass


def _merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if (
            isinstance(value, dict)
            and isinstance(out.get(key), dict)
            and key not in ("teams", "rules")
        ):
            out[key] = _merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def _plain(node: Any) -> Any:
    """Convert ruamel's commented containers into plain dicts and lists."""
    if isinstance(node, dict):
        return {str(k): _plain(v) for k, v in node.items()}
    if isinstance(node, list):
        return [_plain(v) for v in node]
    return node


@dataclass
class Config:
    data: dict[str, Any]
    base_dir: Path = field(default_factory=Path.cwd)

    def get(self, *keys: str, default: Any = None) -> Any:
        node: Any = self.data
        for key in keys:
            if not isinstance(node, dict) or key not in node:
                return default
            node = node[key]
        return node

    def path(self, value: str) -> Path:
        p = Path(os.path.expanduser(value))
        return p if p.is_absolute() else self.base_dir / p

    def paths(self, value: str | list[str] | None) -> list[Path]:
        if not value:
            return []
        items = [value] if isinstance(value, str) else list(value)
        out: list[Path] = []
        for item in items:
            pattern = str(self.path(item))
            matches = sorted(glob.glob(pattern, recursive=True))
            if not matches and not any(c in item for c in "*?["):
                raise ConfigError(f"file not found: {pattern}")
            out.extend(Path(m) for m in matches)
        return out

    def rule_files(self) -> list[Path]:
        return self.paths(self.get("rule_files"))

    def seconds(self, *keys: str) -> float:
        return parse_duration(self.get(*keys))


def load_config(path: str | Path | None) -> Config:
    """Load a config file merged over the defaults. ``None`` gives the defaults."""
    if path is None:
        return Config(copy.deepcopy(DEFAULTS))
    path = Path(path)
    if not path.exists():
        raise ConfigError(f"config file not found: {path}")
    yaml = YAML(typ="rt")
    with path.open() as fh:
        raw = _plain(yaml.load(fh)) or {}
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: top level must be a mapping")
    cfg = Config(_merge(DEFAULTS, raw), base_dir=path.resolve().parent)
    validate(cfg, user_keys=set(raw))
    return cfg


def validate(cfg: Config, user_keys: set[str] | None = None) -> list[str]:
    """Raise ConfigError on a broken config. Returns warnings for things that look odd."""
    warnings: list[str] = []
    for key in sorted(user_keys or ()):
        if key not in KNOWN_TOP_LEVEL:
            raise ConfigError(f"unknown top-level key: {key!r}")
    for key in sorted(cfg.get("sources", default={}) or {}):
        if key not in KNOWN_SOURCES:
            raise ConfigError(
                f"unknown source: {key!r} (known: {', '.join(sorted(KNOWN_SOURCES))})"
            )
    for keys in (("defaults", "window"), ("backtest", "lead_time")):
        try:
            cfg.seconds(*keys)
        except ValueError as exc:
            raise ConfigError(f"{'.'.join(keys)}: {exc}") from exc
    for team, policy in (cfg.get("teams") or {}).items():
        if not isinstance(policy, dict):
            raise ConfigError(f"teams.{team} must be a mapping")
        if "window" in policy:
            try:
                parse_duration(policy["window"])
            except ValueError as exc:
                raise ConfigError(f"teams.{team}.window: {exc}") from exc
    for rule, override in (cfg.get("rules") or {}).items():
        if not isinstance(override, dict):
            raise ConfigError(f"rules.{rule} must be a mapping")
        expected = override.get("expected")
        if expected not in (None, "rare_and_actioned"):
            raise ConfigError(f"rules.{rule}.expected: unknown value {expected!r}")
    mode = cfg.get("backtest", "rules")
    if mode not in ("flagged", "all"):
        raise ConfigError(f"backtest.rules must be 'flagged' or 'all', not {mode!r}")
    return warnings


SAMPLE_CONFIG = """\
# aqa.yaml: Alert Quality Analyzer configuration. See docs/configuration.md.
window:
  days: 30                       # or since: / until: as RFC 3339 times
timezone: UTC                    # used for after-hours pages (10pm to 7am)
shift_hours: 168                 # on-call shift length for pages per shift

sources:
  # Pick what you have. Every source is read-only.
  # alertmanager_archive: archive/*.jsonl   # webhook payloads, one per line
  prometheus:
    url: http://localhost:9090
    # token_env: PROMETHEUS_TOKEN          # bearer token, read from the environment
  # alertmanager:
  #   url: http://localhost:9093           # silences, read-only
  # pagerduty:
  #   token_env: PAGERDUTY_API_TOKEN       # a read-only REST API key
  #   service_ids: [PXXXXXX]
  # opsgenie:                             # or grafana_oncall: / incident_io: (docs/sources.md)
  #   token_env: OPSGENIE_API_KEY
  # dynatrace:                            # anomaly detectors and problems (docs/sources.md)
  #   token_env: DT_PLATFORM_TOKEN         # with DT_ENVIRONMENT set to the environment ID
  # incidents_csv: incidents.csv           # start,end,name[,service,team,detected]
  # evidence: evidence/*.jsonl             # deploys, tickets, runbooks: see docs/policy.md

rule_files:
  - rules/*.yaml                           # Prometheus rule files, for backtests and propose

# What counts as "actioned". Teams override only what differs.
defaults:
  window: 60m
  actioned_if_any:
    - incident_linked
    - change_on_service
    - runbook_executed
    - ticket_created: { within: 24h }
  not_actioned_if_any:
    - silenced
    - resolved_before_ack

teams: {}
rules: {}
"""
