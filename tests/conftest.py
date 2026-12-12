from __future__ import annotations

import json
from datetime import datetime, timedelta

import pytest

from aqa.config import DEFAULTS, Config, _merge
from aqa.ingest.prometheus import Series
from aqa.timeutil import UTC

T0 = datetime(2026, 11, 1, tzinfo=UTC)


def make_config(overrides: dict | None = None, base_dir=None) -> Config:
    cfg = Config(_merge(DEFAULTS, overrides or {}))
    if base_dir is not None:
        cfg.base_dir = base_dir
    return cfg


@pytest.fixture
def cfg():
    return make_config()


def at(minutes: float) -> datetime:
    return T0 + timedelta(minutes=minutes)


class FakeTransport:
    """Routes GET requests by path prefix to canned JSON (or a status code)."""

    def __init__(self, routes):
        self.routes = routes
        self.calls: list[tuple[str, dict]] = []

    def __call__(self, url, headers, timeout):
        self.calls.append((url, headers))
        for prefix, handler in self.routes:
            if prefix in url:
                result = handler(url) if callable(handler) else handler
                if isinstance(result, tuple):
                    return result
                return 200, json.dumps(result).encode()
        return 404, b"not found"


class ListSource:
    """A RangeSource over fixed series, keyed by query text."""

    def __init__(self, data: dict[str, list[Series]]):
        self.data = data
        self.calls: list[str] = []

    def query_range(self, expr, start, end, step):
        self.calls.append(expr)
        return self.data[expr]


def series(
    labels: dict, values: list[float | None], step: float = 60.0, t0: datetime = T0
) -> Series:
    return Series(
        labels, [(t0.timestamp() + i * step, v) for i, v in enumerate(values) if v is not None]
    )
