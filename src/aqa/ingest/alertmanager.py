"""Alertmanager: the webhook archive (firings) and the silences API (evidence)."""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

from ..models import Evidence, Firing, label_fingerprint, service_of
from ..timeutil import parse_time
from .http import HttpClient, SourceError, Transport


def _payloads(path: Path):
    text = path.read_text()
    stripped = text.lstrip()
    if stripped.startswith("["):
        yield from json.loads(stripped)
        return
    for lineno, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        try:
            yield json.loads(line)
        except ValueError as exc:
            raise SourceError(f"{path}:{lineno}: not valid JSON") from exc


def read_webhook_archive(
    paths: list[Path], window_start: datetime, window_end: datetime
) -> list[Firing]:
    """Read archived Alertmanager webhook payloads (JSON lines or a JSON array).

    Each alert is keyed by fingerprint and ``startsAt``; a later ``resolved`` notification sets
    the end. Alerts still firing at the end of the archive keep ``end = None``.
    """
    by_key: dict[tuple[str, str], Firing] = {}
    for path in paths:
        for payload in _payloads(path):
            receiver = payload.get("receiver", "")
            for alert in payload.get("alerts", []):
                labels = {str(k): str(v) for k, v in (alert.get("labels") or {}).items()}
                start = parse_time(alert.get("startsAt"))
                if start is None:
                    raise SourceError(f"{path}: alert without startsAt: {labels}")
                fp = alert.get("fingerprint") or label_fingerprint(labels)
                key = (fp, start.isoformat())
                firing = by_key.get(key)
                if firing is None:
                    firing = Firing(
                        rule=labels.get("alertname", ""),
                        fingerprint=fp,
                        labels=labels,
                        start=start,
                        end=None,
                        source="alertmanager",
                        receiver=receiver,
                    )
                    by_key[key] = firing
                if alert.get("status") == "resolved":
                    end = parse_time(alert.get("endsAt"))
                    if end and (firing.end is None or end > firing.end):
                        firing.end = end
    out = [
        f
        for f in by_key.values()
        if f.start < window_end and (f.end is None or f.end >= window_start)
    ]
    out.sort(key=lambda f: (f.start, f.rule, f.fingerprint))
    return out


def _matchers(items: list[dict]) -> dict:
    """Every matcher of a silence. Equal matchers stay plain values; regex and negative ones
    keep their operator. Dropping them would widen the silence to alerts it never covered."""
    out: dict = {}
    for m in items:
        name, value = str(m.get("name", "")), str(m.get("value", ""))
        regex, equal = bool(m.get("isRegex", False)), m.get("isEqual", True) is not False
        op = ("=~" if equal else "!~") if regex else ("=" if equal else "!=")
        spec = value if op == "=" else {"op": op, "value": value}
        if name not in out:
            out[name] = spec
        else:
            prev = out[name]
            out[name] = (prev if isinstance(prev, list) else [prev]) + [spec]
    return out


def _client(conf: dict, transport: Transport | None) -> HttpClient:
    headers = {}
    if conf.get("token_env"):
        token = os.environ.get(conf["token_env"])
        if not token:
            raise SourceError(f"environment variable {conf['token_env']} is not set")
        headers["Authorization"] = f"Bearer {token}"
    return HttpClient(conf["url"], headers=headers, transport=transport)


def receivers_by_integration(
    conf: dict, transport: Transport | None = None
) -> dict[str, list[str]]:
    """Which receivers use each integration, from the running config (``GET /api/v2/status``).

    Alertmanager labels notification metrics with ``receiver_name`` only when it runs with
    ``--enable-feature=receiver-name-in-metrics``. Without it, a failure names just the
    integration, and this map is how aqa names the receiver. The integration label is the
    receiver's ``<integration>_configs`` key without ``_configs``.
    """
    status = _client(conf, transport).get_json("/api/v2/status")
    text = ((status or {}).get("config") or {}).get("original") or ""
    try:
        parsed = YAML(typ="safe").load(text) or {}
    except YAMLError as exc:
        raise SourceError(f"Alertmanager /api/v2/status: config is not YAML: {exc}") from exc
    out: dict[str, list[str]] = {}
    for receiver in parsed.get("receivers") or []:
        name = (receiver or {}).get("name")
        if not name:
            continue
        for key, value in receiver.items():
            if key.endswith("_configs") and value:
                out.setdefault(key[: -len("_configs")], []).append(name)
    return {k: sorted(set(v)) for k, v in sorted(out.items())}


def ingest_silences(
    conf: dict, window_start: datetime, window_end: datetime, transport: Transport | None = None
) -> list[Evidence]:
    """Read silences from the Alertmanager v2 API. A silence over a page is negative evidence."""
    client = _client(conf, transport)
    out = []
    for silence in client.get_json("/api/v2/silences"):
        start = parse_time(silence.get("startsAt"))
        end = parse_time(silence.get("endsAt"))
        if start is None or start > window_end or (end and end < window_start):
            continue
        matchers = _matchers(silence.get("matchers", []))
        equal = {k: v for k, v in matchers.items() if isinstance(v, str)}
        out.append(
            Evidence(
                time=start,
                end=end,
                kind="silenced",
                rule=equal.get("alertname", ""),
                service=service_of(equal),
                team=equal.get("team", ""),
                ref=silence.get("id", ""),
                text=silence.get("comment", ""),
                matchers=matchers,
                source="alertmanager",
            )
        )
    out.sort(key=lambda e: (e.time, e.ref))
    return out
