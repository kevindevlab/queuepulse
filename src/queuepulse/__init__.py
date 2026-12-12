"""QueuePulse: Lightweight backlog forecasting, DLQ diagnostics, and operational advice for RabbitMQ and Celery."""

from queuepulse.models import (
    DiagnosticFinding,
    ForecastPoint,
    ForecastResult,
    HealthReport,
    HealthStatus,
    OperationalAdvice,
    QueueSnapshot,
    Severity,
)
from queuepulse.reporting.engine import QueuePulseEngine

__version__ = "1.0.0"

__all__ = [
    "__version__",
    "DiagnosticFinding",
    "ForecastPoint",
    "ForecastResult",
    "HealthReport",
    "HealthStatus",
    "OperationalAdvice",
    "QueuePulseEngine",
    "QueueSnapshot",
    "Severity",
]
