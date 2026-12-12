"""Tests for RabbitMQ Management API collector and offline replay collector."""

import json
from unittest.mock import MagicMock

import pytest

from queuepulse.collectors.rabbitmq import RabbitMQCollector
from queuepulse.collectors.replay import ReplayCollector, save_snapshots_csv
from queuepulse.collectors.simulator import PRESET_SCENARIOS, WorkloadSimulator


def test_replay_collector_csv_roundtrip(tmp_path):
    snaps = WorkloadSimulator(PRESET_SCENARIOS["diurnal_healthy"]).simulate()[:30]
    csv_path = save_snapshots_csv(snaps, tmp_path / "trace.csv")

    loaded = ReplayCollector(csv_path).collect()
    assert "orders.ingest" in loaded
    assert len(loaded["orders.ingest"]) == 30
    assert loaded["orders.ingest"][0].messages_ready == snaps[0].messages_ready


def test_replay_collector_jsonl(tmp_path):
    snaps = WorkloadSimulator(PRESET_SCENARIOS["dlq_poison_pill"]).simulate()[:10]
    jsonl_path = tmp_path / "trace.jsonl"
    with jsonl_path.open("w", encoding="utf-8") as fh:
        for s in snaps:
            fh.write(json.dumps(s.model_dump(mode="json")) + "\n")

    loaded = ReplayCollector(jsonl_path).collect()
    assert len(loaded["celery.payment_webhooks"]) == 10


def test_replay_collector_missing_file_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        ReplayCollector(tmp_path / "does_not_exist.csv")


def test_replay_collector_unsupported_ext_raises(tmp_path):
    bad = tmp_path / "trace.txt"
    bad.write_text("hello", encoding="utf-8")
    with pytest.raises(ValueError):
        ReplayCollector(bad).collect()


def test_rabbitmq_collector_parses_queues_dlq_and_celery():
    mock_session = MagicMock()

    def fake_get(url, timeout=5.0):
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        if url.endswith("/api/nodes"):
            resp.json.return_value = [{"name": "rabbit@node1", "mem_alarm": True}]
        elif url.endswith("/api/queues"):
            resp.json.return_value = [
                {
                    "name": "celery.ml",
                    "vhost": "/",
                    "node": "rabbit@node1",
                    "messages_ready": 850,
                    "messages_unacknowledged": 32,
                    "consumers": 2,
                    "memory": 12_000_000,
                    "arguments": {"x-dead-letter-routing-key": "celery.ml.dlq"},
                    "consumer_details": [{"prefetch_count": 16}, {"prefetch_count": 16}],
                    "message_stats": {
                        "publish_details": {"rate": 60.0},
                        "deliver_get_details": {"rate": 40.0},
                        "ack_details": {"rate": 38.0},
                        "redeliver_details": {"rate": 2.0},
                    },
                },
                {
                    "name": "celery.ml.dlq",
                    "vhost": "/",
                    "node": "rabbit@node1",
                    "messages": 240,
                    "messages_ready": 240,
                    "message_stats": {"publish_details": {"rate": 1.5}},
                },
            ]
        else:
            raise AssertionError(f"Unexpected URL: {url}")
        return resp

    mock_session.get.side_effect = fake_get
    collector = RabbitMQCollector(base_url="http://mock-rmq:15672", session=mock_session)
    grouped = collector.collect()

    assert list(grouped.keys()) == ["celery.ml"]
    snap = grouped["celery.ml"][0]
    assert snap.messages_ready == 850
    assert snap.messages_unacked == 32
    assert snap.dlq_messages == 240
    assert snap.dlq_ingress_rate == pytest.approx(1.5)
    assert snap.is_celery_queue is True
    assert snap.node_mem_alarm is True
    assert snap.prefetch_count == 16
