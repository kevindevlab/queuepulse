"""Tests for DLQ/anomaly diagnostics and operational advice engine."""

from datetime import datetime, timedelta, timezone

from queuepulse.collectors.simulator import PRESET_SCENARIOS, WorkloadSimulator
from queuepulse.diagnostics.advisor import OperationalAdvisor
from queuepulse.diagnostics.anomaly import AnomalyDetector
from queuepulse.forecasting.models import AdaptiveEnsembleForecaster
from queuepulse.models import HealthStatus, QueueSnapshot, Severity


def test_healthy_scenario_scores_high_and_no_critical_findings():
    snaps = WorkloadSimulator(PRESET_SCENARIOS["diurnal_healthy"]).simulate()
    fc = AdaptiveEnsembleForecaster().forecast(snaps, horizon_steps=10, alert_threshold=500)
    detector = AnomalyDetector(backlog_warn_threshold=500)
    advisor = OperationalAdvisor()

    findings = detector.analyze(snaps, fc)
    advice = advisor.recommend(snaps, fc, findings)
    score, status = advisor.compute_health_score(snaps[-1], fc, findings)

    assert not any(f.severity == Severity.CRITICAL for f in findings)
    assert score >= 80.0
    assert status == HealthStatus.HEALTHY
    assert advice[0].action_type == "maintain"


def test_burst_stall_recommends_consumer_scaling():
    snaps = WorkloadSimulator(PRESET_SCENARIOS["traffic_burst_stall"]).simulate()[:135]
    fc = AdaptiveEnsembleForecaster().forecast(snaps, horizon_steps=10, alert_threshold=500)
    detector = AnomalyDetector(backlog_warn_threshold=500)
    advisor = OperationalAdvisor()

    findings = detector.analyze(snaps, fc)
    advice = advisor.recommend(snaps, fc, findings)
    score, status = advisor.compute_health_score(snaps[-1], fc, findings)

    codes = {f.code for f in findings}
    assert "QP-LAG-001" in codes
    scale_adv = [a for a in advice if a.action_type == "scale_consumers"]
    assert scale_adv
    assert scale_adv[0].parameters["recommended_consumers"] > snaps[-1].consumers
    assert any("celery" in cmd for cmd in scale_adv[0].cli_commands)
    assert score < 75.0
    assert status in (HealthStatus.DEGRADED, HealthStatus.CRITICAL)


def test_poison_pill_detects_dlq_rejection_loop():
    snaps = WorkloadSimulator(PRESET_SCENARIOS["dlq_poison_pill"]).simulate()[:140]
    fc = AdaptiveEnsembleForecaster().forecast(snaps, horizon_steps=10, alert_threshold=500)
    detector = AnomalyDetector()
    advisor = OperationalAdvisor()

    findings = detector.analyze(snaps, fc)
    advice = advisor.recommend(snaps, fc, findings)

    assert "QP-DLQ-001" in {f.code for f in findings}
    dlq_adv = [a for a in advice if a.action_type == "dlq_remediation"]
    assert dlq_adv
    assert any("rabbitmqadmin" in cmd for cmd in dlq_adv[0].cli_commands)


def test_prefetch_starvation_recommends_lower_prefetch():
    snaps = WorkloadSimulator(PRESET_SCENARIOS["prefetch_starvation"]).simulate()[:140]
    fc = AdaptiveEnsembleForecaster().forecast(snaps, horizon_steps=10, alert_threshold=500)
    detector = AnomalyDetector()
    advisor = OperationalAdvisor()

    findings = detector.analyze(snaps, fc)
    advice = advisor.recommend(snaps, fc, findings)

    assert "QP-QOS-001" in {f.code for f in findings}
    qos_adv = [a for a in advice if a.action_type == "tune_prefetch"]
    assert qos_adv
    assert qos_adv[0].parameters["recommended_prefetch"] < snaps[-1].prefetch_count


def test_zero_consumer_orphan_and_memory_alarm_detected():
    t0 = datetime(2026, 11, 1, 0, 0, tzinfo=timezone.utc)
    snaps = [
        QueueSnapshot(
            timestamp=t0 + timedelta(seconds=60 * i),
            queue_name="critical.jobs",
            messages_ready=200 + 150 * i,
            messages_unacked=0,
            publish_rate=25.0,
            deliver_rate=0.0,
            ack_rate=0.0,
            consumers=0,
            memory_bytes=260_000_000,
            node_mem_alarm=True,
        )
        for i in range(12)
    ]
    fc = AdaptiveEnsembleForecaster().forecast(snaps, horizon_steps=10, alert_threshold=500)
    findings = AnomalyDetector().analyze(snaps, fc)
    codes = {f.code for f in findings}
    assert "QP-CONS-001" in codes
    assert "QP-MEM-001" in codes
