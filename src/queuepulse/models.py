"""Typed domain models for QueuePulse telemetry, forecasting, diagnostics, and advice."""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field


class Severity(str, Enum):
    """Severity level for diagnostic findings and operational advice."""

    INFO = "info"
    WARNING = "warning"
    CRITICAL = "critical"


class HealthStatus(str, Enum):
    """Aggregate health status derived from composite queue health score."""

    HEALTHY = "healthy"
    DEGRADED = "degraded"
    CRITICAL = "critical"


class QueueSnapshot(BaseModel):
    """Single timestamped telemetry observation for a RabbitMQ / Celery queue."""

    timestamp: datetime
    queue_name: str
    vhost: str = "/"
    messages_ready: int = Field(ge=0, description="Messages waiting in queue (backlog/lag).")
    messages_unacked: int = Field(ge=0, description="Messages delivered to consumers awaiting ack.")
    publish_rate: float = Field(ge=0.0, description="Ingress publish rate (msg/s).")
    deliver_rate: float = Field(ge=0.0, description="Delivery rate to consumers (msg/s).")
    ack_rate: float = Field(ge=0.0, description="Consumer acknowledgement rate (msg/s).")
    redeliver_rate: float = Field(default=0.0, ge=0.0, description="Redelivery / requeue rate (msg/s).")
    consumers: int = Field(ge=0, description="Active consumer count attached to queue.")
    prefetch_count: int = Field(default=16, ge=0, description="Configured per-consumer QoS prefetch (0 = unlimited).")
    memory_bytes: int = Field(default=0, ge=0, description="Broker RAM consumed by this queue in bytes.")
    dlq_messages: int = Field(default=0, ge=0, description="Messages accumulated in paired dead-letter queue.")
    dlq_ingress_rate: float = Field(default=0.0, ge=0.0, description="Rate of messages entering DLQ (msg/s).")
    dlq_reason_rejected: int = Field(default=0, ge=0, description="Count of DLQ events caused by nack/reject.")
    dlq_reason_expired: int = Field(default=0, ge=0, description="Count of DLQ events caused by TTL expiry.")
    dlq_reason_maxlen: int = Field(default=0, ge=0, description="Count of DLQ events caused by max-length overflow.")
    avg_processing_ms: float = Field(default=50.0, ge=0.1, description="Estimated per-message consumer processing latency (ms).")
    is_celery_queue: bool = Field(default=False, description="Whether queue matches Celery task queue conventions.")
    node_mem_alarm: bool = Field(default=False, description="Whether broker node raised a memory high-watermark alarm.")

    @property
    def total_backlog(self) -> int:
        """Total pending messages (ready + unacknowledged)."""
        return self.messages_ready + self.messages_unacked

    @property
    def net_inflow_rate(self) -> float:
        """Instantaneous backlog accumulation rate (publish - ack) in msg/s."""
        return self.publish_rate - self.ack_rate

    @property
    def estimated_drain_seconds(self) -> float:
        """Estimated time in seconds to drain current ready backlog at current ack rate."""
        if self.messages_ready == 0:
            return 0.0
        if self.ack_rate <= 1e-6:
            return float("inf")
        return self.messages_ready / self.ack_rate


class ForecastPoint(BaseModel):
    """Single future step in a queue backlog forecast."""

    step: int = Field(ge=1)
    timestamp: datetime
    predicted_backlog: float = Field(ge=0.0)
    lower_95: float = Field(ge=0.0)
    upper_95: float = Field(ge=0.0)


class ForecastResult(BaseModel):
    """Multi-step backlog forecast output with uncertainty bounds and warning signals."""

    queue_name: str
    model_name: str
    step_seconds: int = Field(ge=1)
    horizon_steps: int = Field(ge=1)
    points: List[ForecastPoint]
    in_sample_mae: float = Field(ge=0.0)
    in_sample_rmse: float = Field(ge=0.0)
    threshold_breach_step: Optional[int] = None
    threshold_breach_eta_seconds: Optional[float] = None
    weights: Dict[str, float] = Field(default_factory=dict)

    @property
    def peak_predicted_backlog(self) -> float:
        """Maximum forecasted backlog across the forecast horizon."""
        return max((p.predicted_backlog for p in self.points), default=0.0)


class DiagnosticFinding(BaseModel):
    """Structured anomaly or DLQ root-cause finding."""

    code: str
    category: str  # e.g., "dlq", "backlog", "prefetch", "consumer", "broker"
    severity: Severity
    title: str
    evidence: str
    root_cause: str
    metrics: Dict[str, Any] = Field(default_factory=dict)


class OperationalAdvice(BaseModel):
    """Concrete, quantified, operator-ready remediation recommendation."""

    advice_id: str
    priority: int = Field(ge=1, le=5, description="1 = highest urgency, 5 = informational.")
    severity: Severity
    action_type: str  # e.g., "scale_consumers", "tune_prefetch", "dlq_quarantine", "ttl_policy"
    summary: str
    rationale: str
    expected_impact: str
    parameters: Dict[str, Any] = Field(default_factory=dict)
    cli_commands: List[str] = Field(default_factory=list)


class HealthReport(BaseModel):
    """Complete QueuePulse diagnostic, forecasting, and advisory snapshot for a queue."""

    generated_at: datetime
    queue_name: str
    vhost: str = "/"
    health_score: float = Field(ge=0.0, le=100.0)
    status: HealthStatus
    latest_snapshot: QueueSnapshot
    forecast: ForecastResult
    findings: List[DiagnosticFinding] = Field(default_factory=list)
    advice: List[OperationalAdvice] = Field(default_factory=list)
    summary_metrics: Dict[str, Any] = Field(default_factory=dict)
