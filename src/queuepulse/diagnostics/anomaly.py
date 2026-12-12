"""Rule-based and statistical anomaly / DLQ root-cause detector for RabbitMQ & Celery."""

from __future__ import annotations

from typing import List

import numpy as np

from queuepulse.models import DiagnosticFinding, ForecastResult, QueueSnapshot, Severity


class AnomalyDetector:
    """Classify queue backlog anomalies, DLQ root causes, and QoS misconfigurations."""

    def __init__(
        self,
        backlog_warn_threshold: int = 500,
        backlog_crit_threshold: int = 2000,
        dlq_warn_rate: float = 0.5,
        dlq_crit_rate: float = 2.0,
        prefetch_high_threshold: int = 64,
        utilization_warn_ratio: float = 0.85,
    ) -> None:
        self.backlog_warn_threshold = backlog_warn_threshold
        self.backlog_crit_threshold = backlog_crit_threshold
        self.dlq_warn_rate = dlq_warn_rate
        self.dlq_crit_rate = dlq_crit_rate
        self.prefetch_high_threshold = prefetch_high_threshold
        self.utilization_warn_ratio = utilization_warn_ratio

    def analyze(self, history: List[QueueSnapshot], forecast: ForecastResult) -> List[DiagnosticFinding]:
        if not history:
            return []

        findings: List[DiagnosticFinding] = []
        latest = history[-1]
        window = history[-min(10, len(history)) :]

        avg_pub = float(np.mean([s.publish_rate for s in window]))
        avg_ack = float(np.mean([s.ack_rate for s in window]))
        avg_redeliver = float(np.mean([s.redeliver_rate for s in window]))
        avg_dlq_rate = float(np.mean([s.dlq_ingress_rate for s in window]))

        # 1. Zero-consumer orphan queue
        if latest.consumers == 0 and (latest.messages_ready > 0 or avg_pub > 0.1):
            findings.append(
                DiagnosticFinding(
                    code="QP-CONS-001",
                    category="consumer",
                    severity=Severity.CRITICAL,
                    title="Orphaned queue with zero active consumers",
                    evidence=(
                        f"Queue '{latest.queue_name}' has {latest.messages_ready} ready messages "
                        f"and {avg_pub:.1f} msg/s ingress with 0 active consumers."
                    ),
                    root_cause="All consumer workers disconnected, crashed, or failed to subscribe to the queue.",
                    metrics={"consumers": 0, "messages_ready": latest.messages_ready, "avg_publish_rate": round(avg_pub, 2)},
                )
            )

        # 2. Sustained backlog buildup / forecasted threshold breach
        net_inflow = avg_pub - avg_ack
        peak_pred = forecast.peak_predicted_backlog
        if latest.messages_ready >= self.backlog_crit_threshold or peak_pred >= self.backlog_crit_threshold:
            sev = Severity.CRITICAL
        elif latest.messages_ready >= self.backlog_warn_threshold or peak_pred >= self.backlog_warn_threshold:
            sev = Severity.WARNING
        else:
            sev = None

        if sev is not None:
            # Distinguish ingress burst vs consumer slowdown
            baseline = history[: max(5, len(history) // 3)]
            base_pub = float(np.mean([s.publish_rate for s in baseline]))
            base_ack = float(np.mean([s.ack_rate for s in baseline]))
            pub_jump = avg_pub / max(0.5, base_pub)
            ack_drop = avg_ack / max(0.5, base_ack)

            if pub_jump > 1.3 and ack_drop < 0.85:
                cause = "Compound ingress traffic burst coupled with consumer throughput degradation."
            elif pub_jump > 1.3:
                cause = f"Ingress traffic surge ({pub_jump:.2f}x baseline publish rate) exceeding consumer capacity."
            elif ack_drop < 0.85:
                cause = f"Consumer throughput stall ({ack_drop:.2f}x baseline ack rate) due to downstream latency or resource contention."
            else:
                cause = "Sustained under-provisioned consumer pool relative to arrival rate."

            eta_str = (
                f"threshold breach projected in {forecast.threshold_breach_eta_seconds / 60.0:.1f} min"
                if forecast.threshold_breach_eta_seconds is not None
                else f"projected peak {peak_pred:.0f} msgs"
            )
            findings.append(
                DiagnosticFinding(
                    code="QP-LAG-001",
                    category="backlog",
                    severity=sev,
                    title="Sustained queue backlog accumulation detected",
                    evidence=(
                        f"Current ready={latest.messages_ready}, net inflow={net_inflow:+.2f} msg/s "
                        f"(publish={avg_pub:.1f}, ack={avg_ack:.1f}), {eta_str}."
                    ),
                    root_cause=cause,
                    metrics={
                        "messages_ready": latest.messages_ready,
                        "peak_predicted_backlog": round(peak_pred, 1),
                        "net_inflow_rate": round(net_inflow, 2),
                        "pub_vs_baseline": round(pub_jump, 2),
                        "ack_vs_baseline": round(ack_drop, 2),
                    },
                )
            )

        # 3. Dead-letter queue (DLQ) & poison-pill root-cause classification
        if avg_dlq_rate >= self.dlq_warn_rate or latest.dlq_messages >= 100:
            sev = Severity.CRITICAL if (avg_dlq_rate >= self.dlq_crit_rate or latest.dlq_messages >= 500) else Severity.WARNING
            rej = latest.dlq_reason_rejected
            exp = latest.dlq_reason_expired
            mxl = latest.dlq_reason_maxlen
            total_reasons = rej + exp + mxl

            if total_reasons > 0:
                basis = "x-death-counts"
                if rej >= exp and rej >= mxl and rej > 0:
                    code = "QP-DLQ-001"
                    title = "Poison-pill message rejection loop feeding DLQ"
                    cause = (
                        "Malformed payloads or unhandled downstream exceptions trigger repeated nack/reject "
                        f"redeliveries ({avg_redeliver:.1f} msg/s) before dead-letter routing."
                    )
                elif exp >= rej and exp >= mxl and exp > 0:
                    code = "QP-DLQ-002"
                    title = "Queue TTL expiration cascade into DLQ"
                    cause = "Backlog residence time exceeds configured x-message-ttl, causing stale tasks to expire into DLQ."
                else:
                    code = "QP-DLQ-003"
                    title = "Dead-letter queue max-length overflow"
                    cause = "Messages are overflowing configured x-max-length bounds into the paired dead-letter queue."
                evidence = (
                    f"DLQ holds {latest.dlq_messages} msgs (ingress={avg_dlq_rate:.2f} msg/s, "
                    f"redeliver={avg_redeliver:.2f} msg/s; x-death counts: rejected={rej / total_reasons:.0%}, "
                    f"expired={exp / total_reasons:.0%}, maxlen={mxl / total_reasons:.0%})."
                )
            elif avg_redeliver > 0.5:
                basis = "live-redelivery-heuristic"
                code = "QP-DLQ-001"
                title = "Likely poison-pill rejection loop feeding DLQ (redelivery-inferred)"
                cause = (
                    f"Elevated redelivery rate ({avg_redeliver:.1f} msg/s) concurrent with DLQ growth suggests "
                    "repeated nack/reject cycles (inferred without per-message x-death header counts)."
                )
                evidence = (
                    f"DLQ holds {latest.dlq_messages} msgs (ingress={avg_dlq_rate:.2f} msg/s, "
                    f"redeliver={avg_redeliver:.2f} msg/s; x-death reason counts unavailable in read-only /api/queues telemetry)."
                )
            else:
                basis = "undetermined"
                code = "QP-DLQ-004"
                title = "Dead-letter queue growth (root cause undetermined)"
                cause = (
                    "DLQ depth or ingress rate is elevated, but read-only /api/queues telemetry lacks per-message "
                    "x-death reason counts (rejected vs. expired vs. maxlen) and redelivery rate is low; "
                    "inspect DLQ x-death headers directly."
                )
                evidence = (
                    f"DLQ holds {latest.dlq_messages} msgs (ingress={avg_dlq_rate:.2f} msg/s, "
                    f"redeliver={avg_redeliver:.2f} msg/s; x-death reason counts unavailable in read-only /api/queues telemetry)."
                )

            findings.append(
                DiagnosticFinding(
                    code=code,
                    category="dlq",
                    severity=sev,
                    title=title,
                    evidence=evidence,
                    root_cause=cause,
                    metrics={
                        "dlq_messages": latest.dlq_messages,
                        "dlq_ingress_rate": round(avg_dlq_rate, 3),
                        "redeliver_rate": round(avg_redeliver, 3),
                        "rejected_count": rej,
                        "expired_count": exp,
                        "maxlen_count": mxl,
                        "classification_basis": basis,
                    },
                )
            )

        # 4. QoS Prefetch starvation / excessive unacked hoarding
        if latest.consumers > 0:
            cap = latest.consumers * latest.prefetch_count if latest.prefetch_count > 0 else max(1, latest.messages_unacked)
            unacked_ratio = latest.messages_unacked / max(1, cap)
            if latest.prefetch_count == 0 or latest.prefetch_count > self.prefetch_high_threshold:
                sev = Severity.CRITICAL if latest.messages_unacked > 300 else Severity.WARNING
                findings.append(
                    DiagnosticFinding(
                        code="QP-QOS-001",
                        category="prefetch",
                        severity=sev,
                        title="Excessive or unbounded QoS prefetch causing worker hoarding",
                        evidence=(
                            f"Configured prefetch_count={latest.prefetch_count} with {latest.messages_unacked} "
                            f"unacknowledged messages across {latest.consumers} consumers "
                            f"(avg task latency={latest.avg_processing_ms:.0f} ms)."
                        ),
                        root_cause=(
                            "High prefetch pushes long-running tasks onto busy workers (head-of-line blocking), "
                            "inflating unacked RAM footprint and causing uneven load distribution."
                        ),
                        metrics={
                            "prefetch_count": latest.prefetch_count,
                            "messages_unacked": latest.messages_unacked,
                            "avg_processing_ms": latest.avg_processing_ms,
                        },
                    )
                )
            elif unacked_ratio >= self.utilization_warn_ratio and latest.messages_ready > 100:
                findings.append(
                    DiagnosticFinding(
                        code="QP-QOS-002",
                        category="prefetch",
                        severity=Severity.WARNING,
                        title="Consumer prefetch window saturated under backlog",
                        evidence=(
                            f"Unacked ratio is {unacked_ratio:.0%} ({latest.messages_unacked}/{cap}) "
                            f"with {latest.messages_ready} messages waiting."
                        ),
                        root_cause="Workers are fully saturated at their prefetch ceiling; concurrency is the active bottleneck.",
                        metrics={"unacked_ratio": round(unacked_ratio, 3), "prefetch_count": latest.prefetch_count},
                    )
                )

        # 5. Broker memory pressure / high watermark alarm
        if latest.node_mem_alarm or latest.memory_bytes >= 150_000_000:
            findings.append(
                DiagnosticFinding(
                    code="QP-MEM-001",
                    category="broker",
                    severity=Severity.CRITICAL if latest.node_mem_alarm else Severity.WARNING,
                    title="Elevated broker queue RAM usage / memory alarm",
                    evidence=(
                        f"Queue RAM={latest.memory_bytes / 1_000_000:.1f} MB "
                        f"(node_mem_alarm={latest.node_mem_alarm})."
                    ),
                    root_cause="Unbounded ready/unacked backlog is pressuring RabbitMQ memory watermark, risking publisher throttling.",
                    metrics={"memory_mb": round(latest.memory_bytes / 1_000_000, 2), "node_mem_alarm": latest.node_mem_alarm},
                )
            )

        return findings
