"""AQA-226: name the failing receiver when Alertmanager's metrics leave it out."""

import json

from conftest import T0, FakeTransport, at

from aqa.analyze import analyze
from aqa.detectors import delivery_failures
from aqa.ingest.alertmanager import receivers_by_integration
from aqa.ingest.prometheus import PrometheusClient, ingest_delivery_failures
from aqa.models import DeliveryFailure
from aqa.store import Dataset

AM_CONFIG = """
route: {receiver: archive}
receivers:
  - name: archive
    webhook_configs: [{url: "http://sink/webhook"}]
  - name: chat-infra
    webhook_configs: [{url: "http://chat.invalid/hook"}]
  - name: storage-slack
    slack_configs: [{channel: "#storage"}]
  - name: blackhole
"""


def _am():
    return FakeTransport([("/api/v2/status", {"config": {"original": AM_CONFIG}})])


def _prom(labels):
    def handler(url):
        value = "16" if "failed_total" in url else "412"
        return {
            "status": "success",
            "data": {
                "resultType": "vector",
                "result": [{"metric": m, "value": [0, value]} for m in labels],
            },
        }

    return PrometheusClient("http://prom", transport=FakeTransport([("/api/v1/query", handler)]))


def test_receivers_by_integration_reads_the_running_config():
    got = receivers_by_integration({"url": "http://am"}, transport=_am())
    assert got == {"slack": ["storage-slack"], "webhook": ["archive", "chat-infra"]}


def test_one_receiver_on_the_integration_is_named():
    receivers = receivers_by_integration({"url": "http://am"}, transport=_am())
    (d,) = ingest_delivery_failures(_prom([{"integration": "slack"}]), T0, at(60), receivers)
    assert (d.integration, d.receiver, d.failed, d.total) == ("slack", "storage-slack", 16, 412)


def test_several_receivers_are_listed_not_guessed():
    receivers = receivers_by_integration({"url": "http://am"}, transport=_am())
    (d,) = ingest_delivery_failures(_prom([{"integration": "webhook"}]), T0, at(60), receivers)
    assert d.receiver == "one of: archive, chat-infra"


def test_receiver_name_label_wins_over_the_config():
    receivers = receivers_by_integration({"url": "http://am"}, transport=_am())
    labels = [{"integration": "webhook", "receiver_name": "chat-infra"}]
    (d,) = ingest_delivery_failures(_prom(labels), T0, at(60), receivers)
    assert d.receiver == "chat-infra"


def test_fix_text_asks_for_the_feature_flag_only_when_the_receiver_is_unknown():
    from conftest import make_config

    cfg = make_config()
    for receiver, asks in [("chat-infra", False), ("one of: a, b", True), ("", True)]:
        ds = Dataset(T0, at(60), ["alertmanager_archive"], [])
        ds.delivery_failures = [DeliveryFailure("webhook", receiver, 16.0, 412.0)]
        (f,) = delivery_failures(analyze(ds, cfg))
        assert ("receiver-name-in-metrics" in f.fix) is asks, (receiver, f.fix)
    assert json.dumps(f.evidence)  # stays serializable
