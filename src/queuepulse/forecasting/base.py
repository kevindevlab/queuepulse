"""Abstract base class for QueuePulse backlog forecasters."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import List, Optional

from queuepulse.models import ForecastResult, QueueSnapshot


class BaseForecaster(ABC):
    """Interface for multi-step RabbitMQ/Celery queue backlog forecasters."""

    name: str = "base"

    @abstractmethod
    def forecast(
        self,
        history: List[QueueSnapshot],
        horizon_steps: int = 15,
        alert_threshold: Optional[float] = None,
    ) -> ForecastResult:
        """Forecast queue ready-message backlog ``horizon_steps`` ahead."""
        raise NotImplementedError
