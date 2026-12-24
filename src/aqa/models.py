"""Internal data models. Ingest adapters produce these; the store persists them."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime

# ``detection_class`` label value for an alert no person wrote a rule for: a vendor's built-in
# or AI detection raised it. See docs/metrics.md.
AUTHORLESS = "authorless"

# Labels that name the service an alert or event is about, in order of preference.
SERVICE_LABELS = ("service", "service_name", "service.name", "app", "job")


def label_fingerprint(labels: dict[str, str]) -> str:
    """Stable fingerprint of a label set (ignores Prometheus' alertstate label)."""
    items = sorted((k, v) for k, v in labels.items() if k not in ("alertstate", "__name__"))
    return hashlib.sha256(json.dumps(items).encode()).hexdigest()[:16]


def service_of(labels: dict[str, str]) -> str:
    for key in SERVICE_LABELS:
        if labels.get(key):
            return labels[key]
    return ""


@dataclass
class Firing:
    """One firing interval of one alert instance (one label set)."""

    rule: str
    fingerprint: str
    labels: dict[str, str]
    start: datetime
    end: datetime | None
    source: str
    receiver: str = ""

    @property
    def team(self) -> str:
        return self.labels.get("team", "")

    @property
    def service(self) -> str:
        return service_of(self.labels)

    @property
    def severity(self) -> str:
        return self.labels.get("severity", "")


@dataclass
class Page:
    """One page from a paging tool (a PagerDuty incident, for example)."""

    page_id: str
    rule: str
    title: str
    service: str
    team: str
    created: datetime
    acknowledged: datetime | None
    resolved: datetime | None
    urgency: str
    notes: list[str] = field(default_factory=list)
    source: str = "pagerduty"


@dataclass
class Incident:
    """A real incident: ground truth for coverage and backtests."""

    incident_id: str
    name: str
    start: datetime
    end: datetime | None
    service: str = ""
    team: str = ""
    source: str = "csv"
    detected: datetime | None = None  # when people noticed; an alert after this was late


# Evidence kinds the policy understands. See docs/policy.md.
EVIDENCE_KINDS = (
    "incident_linked",
    "change_on_service",
    "runbook_executed",
    "ticket_created",
    "note",
    "silenced",
    "maintenance",  # a planned change window: time to end, matched by rule, service or matchers
)
STRONG_EVIDENCE_KINDS = (
    "incident_linked",
    "change_on_service",
    "runbook_executed",
    "ticket_created",
)


@dataclass
class Evidence:
    """Something that happened after a page and says whether anyone acted on it."""

    time: datetime
    kind: str
    service: str = ""
    team: str = ""
    rule: str = ""
    fingerprint: str = ""
    ref: str = ""
    text: str = ""
    project: str = ""
    end: datetime | None = None  # silences have a window
    # Silences match labels: a value (equal) or {"op", "value"} for !=, =~ and !~.
    matchers: dict = field(default_factory=dict)
    source: str = "evidence"


@dataclass
class DeliveryFailure:
    """Failed notifications from Alertmanager to one integration over the window."""

    integration: str
    receiver: str
    failed: float
    total: float | None


@dataclass
class RemoteRule:
    """An alert definition read from a vendor's API, not from a rule file aqa can edit.

    A Dynatrace anomaly detector, for example. ``threshold`` and the sample counts are set only
    where the definition has them. ``owner`` is empty unless the vendor names one: the author is
    who created the definition, not who answers its pages.
    """

    rule: str
    source: str
    object_id: str
    schema_id: str = ""
    enabled: bool = True
    description: str = ""
    query: str = ""
    query_language: str = ""
    analyzer: str = ""
    threshold: float | None = None
    condition: str = ""
    violating_samples: int | None = None
    sliding_window: int | None = None
    dealerting_samples: int | None = None
    alert_on_missing_data: bool = False
    inputs: dict[str, str] = field(default_factory=dict)
    owner: str = ""
    author: str = ""
    event_name: str = ""
    event_type: str = ""
    created: datetime | None = None
    modified: datetime | None = None
