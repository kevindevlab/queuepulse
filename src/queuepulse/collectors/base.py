"""Abstract base interface for QueuePulse telemetry collectors."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Dict, List

from queuepulse.models import QueueSnapshot


class BaseCollector(ABC):
    """Base interface implemented by all telemetry collectors."""

    @abstractmethod
    def collect(self) -> Dict[str, List[QueueSnapshot]]:
        """Return chronological lists of QueueSnapshot objects keyed by queue name."""
        raise NotImplementedError
