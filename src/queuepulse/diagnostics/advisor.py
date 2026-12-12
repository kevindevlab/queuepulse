"""Queueing-theory and rule-based operational advice engine for RabbitMQ & Celery."""

from __future__ import annotations

import math
from typing import List, Tuple

import numpy as np

from queuepulse.models import (
    DiagnosticFinding,
    ForecastResult,
    HealthStatus,
    OperationalAdvice,
    QueueSnapshot,
    Severity,
)


class OperationalAdvisor:
    """Translate telemetry, forecasts, and diagnostic findings into concrete operator actions."""

    def __init__(
        self,
        target_utilization: float = 0.75,
        drain_window_seconds: float = 300.0,
    ) -> None:
        self.target_utilization = target_utilization
        self.drain_window_seconds = drain_window_seconds

    @staticmethod
    def compute_health_score(
        latest: QueueSnapshot,
        forecast: ForecastResult,
        findings: List[DiagnosticFinding],
    ) -> Tuple[float, HealthStatus]:
        """Compute composite 0–100 queue health score and status bucket."""
        score = 100.0

        # Penalty from diagnostic findings
        for f in findings:
            if f.severity == Severity.CRITICAL:
                score -= 26.0
            elif f.severity == Severity.WARNING:
                score -= 13.0
            else:
                score -= 4.0

        # Continuous backlog & forecast growth penalty
        backlog_pen = min(20.0, (latest.messages_ready / 2500.0) * 20.0)
        forecast_pen = min(15.0, (forecast.peak_predicted_backlog / 3500.0) * 15.0)
        dlq_pen = min(15.0, (latest.dlq_messages / 1000.0) * 15.0)
        score -= 0.4 * backlog_pen + 0.35 * forecast_pen + 0.25 * dlq_pen

        score = round(max(0.0, min(100.0, score)), 1)
        if score >= 80.0:
            status = HealthStatus.HEALTHY
        elif score >= 50.0:
            status = HealthStatus.DEGRADED
        else:
            status = HealthStatus.CRITICAL
        return score, status

    def recommend(
        self,
        history: List[QueueSnapshot],
        forecast: ForecastResult,
        findings: List[DiagnosticFinding],
    ) -> List[OperationalAdvice]:
        if not history:
            return []

        advice_list: List[OperationalAdvice] = []
        latest = history[-1]
        window = history[-min(10, len(history)) :]
        peak_pub = max(float(np.percentile([s.publish_rate for s in window], 90)), latest.publish_rate)
        avg_ack = float(np.mean([s.ack_rate for s in window]))

        # Per-worker sustainable capacity (msg/s)
        if latest.consumers > 0 and avg_ack > 0.2:
            per_worker_rate = avg_ack / latest.consumers
        else:
            per_worker_rate = 1000.0 / max(5.0, latest.avg_processing_ms)

        finding_codes = {f.code for f in findings}

        # 1. Consumer scaling recommendation (Queueing stability + backlog drain)
        if "QP-CONS-001" in finding_codes or "QP-LAG-001" in finding_codes:
            drain_rate_needed = max(latest.messages_ready, forecast.peak_predicted_backlog) / self.drain_window_seconds
            required_total_rate = (peak_pub + drain_rate_needed) / self.target_utilization
            recommended_consumers = max(
                latest.consumers + 1,
                int(math.ceil(required_total_rate / max(0.5, per_worker_rate))),
            )
            recommended_consumers = min(recommended_consumers, max(64, latest.consumers * 4))
            delta = recommended_consumers - latest.consumers

            cmds = []
            if latest.is_celery_queue:
                cmds.append(
                    f"celery -A app worker -Q {latest.queue_name} --concurrency={recommended_consumers} --prefetch-multiplier=4"
                )
            cmds.append(
                f"rabbitmqctl list_queues -p {latest.vhost} name messages_ready messages_unacknowledged consumers"
            )

            advice_list.append(
                OperationalAdvice(
                    advice_id="ADV-SCALE-001",
                    priority=1,
                    severity=Severity.CRITICAL if "QP-CONS-001" in finding_codes else Severity.WARNING,
                    action_type="scale_consumers",
                    summary=f"Scale consumers on '{latest.queue_name}' from {latest.consumers} to {recommended_consumers} (+{delta})",
                    rationale=(
                        f"Peak ingress ({peak_pub:.1f} msg/s) plus {self.drain_window_seconds:.0f}s drain demand "
                        f"({drain_rate_needed:.1f} msg/s) exceeds current pool capacity ({latest.consumers} x "
                        f"{per_worker_rate:.1f} msg/s) at target utilization {self.target_utilization:.0%}."
                    ),
                    expected_impact=(
                        f"Restores net drain rate to ~{recommended_consumers * per_worker_rate - peak_pub:+.1f} msg/s "
                        f"and clears backlog within ~{self.drain_window_seconds / 60.0:.1f} min."
                    ),
                    parameters={
                        "current_consumers": latest.consumers,
                        "recommended_consumers": recommended_consumers,
                        "estimated_per_worker_rate": round(per_worker_rate, 2),
                        "target_utilization": self.target_utilization,
                    },
                    cli_commands=cmds,
                )
            )

        # 2. QoS prefetch_count tuning recommendation
        if "QP-QOS-001" in finding_codes or "QP-QOS-002" in finding_codes:
            # Rule of thumb: keep in-flight buffer around ~0.5–1.0s of work per worker, clamped to [1, 32]
            optimal_prefetch = int(max(1, min(32, round(max(1.0, 500.0 / max(10.0, latest.avg_processing_ms))))))
            if latest.avg_processing_ms >= 100.0:
                optimal_prefetch = min(optimal_prefetch, 4)

            cmds = []
            if latest.is_celery_queue:
                cmds.append(
                    f"celery -A app worker -Q {latest.queue_name} --prefetch-multiplier={optimal_prefetch} -Ofair"
                )
            else:
                cmds.append(f"# Set AMQP channel.basic_qos(prefetch_count={optimal_prefetch}) in consumer client")

            advice_list.append(
                OperationalAdvice(
                    advice_id="ADV-QOS-001",
                    priority=2,
                    severity=Severity.WARNING,
                    action_type="tune_prefetch",
                    summary=f"Adjust QoS prefetch_count from {latest.prefetch_count} to {optimal_prefetch} (fair dispatch)",
                    rationale=(
                        f"With average task latency {latest.avg_processing_ms:.0f} ms, prefetch={latest.prefetch_count} "
                        f"causes worker hoarding ({latest.messages_unacked} unacked) and poor load fairness."
                    ),
                    expected_impact=(
                        "Reduces unacked RAM overhead, eliminates head-of-line starvation, and improves effective throughput by 15–25%."
                    ),
                    parameters={
                        "current_prefetch": latest.prefetch_count,
                        "recommended_prefetch": optimal_prefetch,
                    },
                    cli_commands=cmds,
                )
            )

        # 3. Dead-Letter Queue (DLQ) quarantine / backoff / TTL remediation
        if any(code.startswith("QP-DLQ") for code in finding_codes):
            dlq_name = f"{latest.queue_name}.dlq"
            if "QP-DLQ-001" in finding_codes:
                summary = f"Quarantine poison-pill payloads in '{dlq_name}' and enforce bounded retry backoff"
                rationale = (
                    f"Reject/redeliver loop ({latest.redeliver_rate:.1f} msg/s) wastes worker CPU cycles "
                    f"and has accumulated {latest.dlq_messages} dead-lettered messages."
                )
                expected_impact = "Stops retry amplification storm and recovers wasted consumer throughput immediately."
                cmds = [
                    f"rabbitmqadmin get queue={dlq_name} count=10 ackmode=ack_requeue_true",
                    f"rabbitmqctl set_policy -p {latest.vhost} dlx-cap '^{dlq_name}$' '{{\"max-length\":50000,\"message-ttl\":604800000}}' --apply-to queues",
                ]
            elif "QP-DLQ-004" in finding_codes:
                summary = f"Inspect x-death headers in '{dlq_name}' to confirm root cause before replay"
                rationale = (
                    f"Dead-letter queue '{dlq_name}' holds {latest.dlq_messages} messages, but read-only "
                    "/api/queues polling does not expose per-message x-death reason counts (rejected/expired/maxlen)."
                )
                expected_impact = "Distinguishes rejection, TTL expiry, and max-length overflow without mutating queue state."
                cmds = [
                    f"rabbitmqadmin get queue={dlq_name} count=5 ackmode=ack_requeue_true",
                    f"rabbitmqctl list_queues -p {latest.vhost} name arguments messages_ready",
                ]
            else:
                summary = f"Review x-message-ttl/x-max-length policies and attach DLQ draining worker on '{dlq_name}'"
                rationale = f"Dead-letter queue '{dlq_name}' holds {latest.dlq_messages} messages from expiry/overflow."
                expected_impact = "Prevents recurring TTL/max-length drops and drains dead-lettered backlog safely."
                cmds = [
                    f"rabbitmqctl list_policies -p {latest.vhost}",
                    f"rabbitmqadmin get queue={dlq_name} count=10 ackmode=ack_requeue_true",
                ]

            advice_list.append(
                OperationalAdvice(
                    advice_id="ADV-DLQ-001",
                    priority=1 if "QP-DLQ-001" in finding_codes else 2,
                    severity=Severity.CRITICAL if latest.dlq_messages >= 500 else Severity.WARNING,
                    action_type="dlq_remediation",
                    summary=summary,
                    rationale=rationale,
                    expected_impact=expected_impact,
                    parameters={"dlq_name": dlq_name, "dlq_messages": latest.dlq_messages},
                    cli_commands=cmds,
                )
            )

        # 4. Broker memory protection / lazy queue or quorum queue policy
        if "QP-MEM-001" in finding_codes:
            advice_list.append(
                OperationalAdvice(
                    advice_id="ADV-MEM-001",
                    priority=1,
                    severity=Severity.CRITICAL,
                    action_type="memory_protection",
                    summary=f"Enable lazy queue mode / overflow drop-head policy on '{latest.queue_name}'",
                    rationale=(
                        f"Queue memory ({latest.memory_bytes / 1_000_000:.1f} MB) threatens broker watermark; "
                        "paging ready messages to disk prevents cluster-wide publisher blocking."
                    ),
                    expected_impact="Reduces broker resident RAM footprint by 60–85% during burst recovery.",
                    parameters={"memory_mb": round(latest.memory_bytes / 1_000_000, 2)},
                    cli_commands=[
                        f"rabbitmqctl set_policy -p {latest.vhost} lazy-{latest.queue_name} '^{latest.queue_name}$' '{{\"queue-mode\":\"lazy\"}}' --apply-to queues"
                    ],
                )
            )

        # 5. Healthy state confirmation
        if not advice_list:
            advice_list.append(
                OperationalAdvice(
                    advice_id="ADV-OK-001",
                    priority=5,
                    severity=Severity.INFO,
                    action_type="maintain",
                    summary=f"Queue '{latest.queue_name}' is operating within healthy stability bounds",
                    rationale=(
                        f"Backlog ({latest.messages_ready}) and forecasted peak ({forecast.peak_predicted_backlog:.0f}) "
                        f"remain well below alert thresholds with balanced consumer utilization."
                    ),
                    expected_impact="No immediate operator intervention required; continue routine polling.",
                    parameters={"consumers": latest.consumers, "prefetch_count": latest.prefetch_count},
                    cli_commands=[],
                )
            )

        advice_list.sort(key=lambda a: a.priority)
        return advice_list
