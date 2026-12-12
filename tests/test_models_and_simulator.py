"""Tests for domain models and stochastic workload simulator."""

from datetime import datetime, timezone

import pytest

from queuepulse.collectors.simulator import PRESET_SCENARIOS, ScenarioConfig, WorkloadSimulator
from queuepulse.models import QueueSnapshot


def test_queue_snapshot_derived_properties():
    snap = QueueSnapshot(
        timestamp=datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc),
        queue_name="orders",
        messages_ready=600,
        messages_unacked=40,
        publish_rate=50.0,
        deliver_rate=30.0,
        ack_rate=30.0,
        consumers=2,
        prefetch_count=20,
    )
    assert snap.total_backlog == 640
    assert snap.net_inflow_rate == pytest.approx(20.0)
    assert snap.estimated_drain_seconds == pytest.approx(20.0)


def test_queue_snapshot_zero_ack_drain_infinite():
    snap = QueueSnapshot(
        timestamp=datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc),
        queue_name="stalled",
        messages_ready=100,
        messages_unacked=0,
        publish_rate=10.0,
        deliver_rate=0.0,
        ack_rate=0.0,
        consumers=0,
    )
    assert snap.estimated_drain_seconds == float("inf")


def test_simulator_determinism():
    cfg = PRESET_SCENARIOS["traffic_burst_stall"]
    run_a = WorkloadSimulator(cfg).simulate()
    run_b = WorkloadSimulator(cfg).simulate()
    assert len(run_a) == cfg.steps
    assert [s.messages_ready for s in run_a] == [s.messages_ready for s in run_b]
    assert [s.dlq_messages for s in run_a] == [s.dlq_messages for s in run_b]


def test_simulator_presets_exhibit_expected_dynamics():
    healthy = WorkloadSimulator(PRESET_SCENARIOS["diurnal_healthy"]).simulate()
    burst = WorkloadSimulator(PRESET_SCENARIOS["traffic_burst_stall"]).simulate()
    poison = WorkloadSimulator(PRESET_SCENARIOS["dlq_poison_pill"]).simulate()
    prefetch = WorkloadSimulator(PRESET_SCENARIOS["prefetch_starvation"]).simulate()

    assert max(s.messages_ready for s in healthy) < 500
    assert max(s.messages_ready for s in burst) > 5000
    assert poison[-1].dlq_messages > 1000
    assert poison[-1].dlq_reason_rejected > poison[-1].dlq_reason_expired
    assert prefetch[-1].prefetch_count == 250
    assert max(s.messages_unacked for s in prefetch) >= 500


def test_simulator_intervention_reduces_peak_backlog():
    cfg = PRESET_SCENARIOS["traffic_burst_stall"]
    baseline = WorkloadSimulator(cfg).simulate()
    mitigated = WorkloadSimulator(
        cfg,
        intervention_step=105,
        intervention_consumers=9,
        intervention_prefetch=8,
    ).simulate()
    assert max(s.messages_ready for s in mitigated) < max(s.messages_ready for s in baseline) * 0.45
    assert mitigated[-1].messages_ready < baseline[-1].messages_ready
