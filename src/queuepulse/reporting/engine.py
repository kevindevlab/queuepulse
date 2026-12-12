"""End-to-end orchestration engine connecting collectors, forecasters, and diagnostics."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Dict, List, Optional

from queuepulse.collectors.base import BaseCollector
from queuepulse.diagnostics.advisor import OperationalAdvisor
from queuepulse.diagnostics.anomaly import AnomalyDetector
from queuepulse.forecasting.base import BaseForecaster
from queuepulse.forecasting.models import AdaptiveEnsembleForecaster, get_forecaster
from queuepulse.models import HealthReport, QueueSnapshot


class QueuePulseEngine:
    """High-level facade orchestrating telemetry analysis, lag forecasting, and operational advice."""

    def __init__(
        self,
        forecaster: Optional[BaseForecaster] = None,
        forecaster_name: Optional[str] = None,
        detector: Optional[AnomalyDetector] = None,
        advisor: Optional[OperationalAdvisor] = None,
        horizon_steps: int = 15,
        alert_threshold: float = 500.0,
    ) -> None:
        if forecaster is not None:
            self.forecaster = forecaster
        elif forecaster_name is not None:
            self.forecaster = get_forecaster(forecaster_name)
        else:
            self.forecaster = AdaptiveEnsembleForecaster()

        self.detector = detector or AnomalyDetector(backlog_warn_threshold=int(alert_threshold))
        self.advisor = advisor or OperationalAdvisor()
        self.horizon_steps = horizon_steps
        self.alert_threshold = alert_threshold

    def analyze_queue(self, history: List[QueueSnapshot]) -> HealthReport:
        """Run forecasting, DLQ/anomaly classification, and operational advice on one queue."""
        if not history:
            raise ValueError("Cannot analyze an empty snapshot history.")

        ordered = sorted(history, key=lambda s: s.timestamp)
        latest = ordered[-1]

        forecast = self.forecaster.forecast(
            ordered,
            horizon_steps=self.horizon_steps,
            alert_threshold=self.alert_threshold,
        )
        findings = self.detector.analyze(ordered, forecast)
        advice = self.advisor.recommend(ordered, forecast, findings)
        score, status = self.advisor.compute_health_score(latest, forecast, findings)

        summary_metrics = {
            "observations": len(ordered),
            "messages_ready": latest.messages_ready,
            "messages_unacked": latest.messages_unacked,
            "publish_rate": latest.publish_rate,
            "ack_rate": latest.ack_rate,
            "net_inflow_rate": round(latest.net_inflow_rate, 3),
            "consumers": latest.consumers,
            "prefetch_count": latest.prefetch_count,
            "dlq_messages": latest.dlq_messages,
            "peak_predicted_backlog": round(forecast.peak_predicted_backlog, 1),
            "breach_eta_seconds": forecast.threshold_breach_eta_seconds,
            "finding_count": len(findings),
            "advice_count": len(advice),
        }

        return HealthReport(
            generated_at=datetime.now(timezone.utc),
            queue_name=latest.queue_name,
            vhost=latest.vhost,
            health_score=score,
            status=status,
            latest_snapshot=latest,
            forecast=forecast,
            findings=findings,
            advice=advice,
            summary_metrics=summary_metrics,
        )

    def analyze_collector(self, collector: BaseCollector) -> Dict[str, HealthReport]:
        """Collect telemetry across all queues from ``collector`` and return per-queue reports."""
        grouped = collector.collect()
        return {qname: self.analyze_queue(snaps) for qname, snaps in grouped.items() if snaps}
