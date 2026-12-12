"""Deterministic stochastic RabbitMQ/Celery queue workload and fault simulator."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional

import numpy as np

from queuepulse.collectors.base import BaseCollector
from queuepulse.models import QueueSnapshot


@dataclass(frozen=True)
class ScenarioConfig:
    """Parameters defining a reproducible queue telemetry benchmark scenario."""

    name: str
    queue_name: str
    steps: int = 180
    step_seconds: int = 60
    base_publish_rate: float = 45.0
    diurnal_amplitude: float = 12.0
    consumers: int = 4
    per_consumer_capacity: float = 15.0  # msg/s per healthy worker
    prefetch_count: int = 16
    burst_start: Optional[int] = None
    burst_end: Optional[int] = None
    burst_multiplier: float = 1.0
    stall_start: Optional[int] = None
    stall_end: Optional[int] = None
    stall_capacity_factor: float = 1.0
    poison_start: Optional[int] = None
    poison_end: Optional[int] = None
    poison_fraction: float = 0.0
    ttl_expiry_fraction: float = 0.0
    is_celery_queue: bool = True
    seed: int = 42


PRESET_SCENARIOS: Dict[str, ScenarioConfig] = {
    "diurnal_healthy": ScenarioConfig(
        name="diurnal_healthy",
        queue_name="orders.ingest",
        steps=180,
        step_seconds=60,
        base_publish_rate=40.0,
        diurnal_amplitude=10.0,
        consumers=4,
        per_consumer_capacity=14.0,
        prefetch_count=16,
        is_celery_queue=False,
        seed=101,
    ),
    "traffic_burst_stall": ScenarioConfig(
        name="traffic_burst_stall",
        queue_name="celery.ml_inference",
        steps=180,
        step_seconds=60,
        base_publish_rate=42.0,
        diurnal_amplitude=8.0,
        consumers=4,
        per_consumer_capacity=13.0,
        prefetch_count=16,
        burst_start=85,
        burst_end=155,
        burst_multiplier=1.65,
        stall_start=100,
        stall_end=150,
        stall_capacity_factor=0.62,
        is_celery_queue=True,
        seed=202,
    ),
    "dlq_poison_pill": ScenarioConfig(
        name="dlq_poison_pill",
        queue_name="celery.payment_webhooks",
        steps=180,
        step_seconds=60,
        base_publish_rate=30.0,
        diurnal_amplitude=5.0,
        consumers=3,
        per_consumer_capacity=14.0,
        prefetch_count=8,
        poison_start=95,
        poison_end=165,
        poison_fraction=0.18,
        ttl_expiry_fraction=0.02,
        is_celery_queue=True,
        seed=303,
    ),
    "prefetch_starvation": ScenarioConfig(
        name="prefetch_starvation",
        queue_name="celery.pdf_ocr",
        steps=180,
        step_seconds=60,
        base_publish_rate=26.0,
        diurnal_amplitude=4.0,
        consumers=4,
        per_consumer_capacity=6.2,
        prefetch_count=250,
        burst_start=90,
        burst_end=170,
        burst_multiplier=1.25,
        is_celery_queue=True,
        seed=404,
    ),
}


class WorkloadSimulator(BaseCollector):
    """Discrete-time stochastic simulator for RabbitMQ/Celery queue dynamics.

    Supports reproducible generation of baseline diurnal traffic, sudden ingress
    bursts, consumer slowdowns/stalls, QoS prefetch saturation, poison-pill DLQ
    cascades, and closed-loop post-intervention recovery trajectories.
    """

    def __init__(
        self,
        config: ScenarioConfig,
        start_time: Optional[datetime] = None,
        intervention_step: Optional[int] = None,
        intervention_consumers: Optional[int] = None,
        intervention_prefetch: Optional[int] = None,
        intervention_quarantine_dlq: bool = False,
    ) -> None:
        self.config = config
        self.start_time = start_time or datetime(2026, 11, 1, 0, 0, tzinfo=timezone.utc)
        self.intervention_step = intervention_step
        self.intervention_consumers = intervention_consumers
        self.intervention_prefetch = intervention_prefetch
        self.intervention_quarantine_dlq = intervention_quarantine_dlq

    def simulate(self) -> List[QueueSnapshot]:
        cfg = self.config
        rng = np.random.default_rng(cfg.seed)
        snapshots: List[QueueSnapshot] = []

        ready = 0.0
        dlq_total = 0
        dlq_rej_total = 0
        dlq_exp_total = 0
        dlq_max_total = 0

        for t in range(cfg.steps):
            ts = self.start_time + timedelta(seconds=t * cfg.step_seconds)

            # Diurnal + stochastic ingress rate (msg/s)
            phase = 2.0 * np.pi * (t % 144) / 144.0
            pub_mean = cfg.base_publish_rate + cfg.diurnal_amplitude * np.sin(phase)
            if cfg.burst_start is not None and cfg.burst_end is not None and cfg.burst_start <= t <= cfg.burst_end:
                # Smooth ramp-in over 5 steps
                ramp = min(1.0, (t - cfg.burst_start + 1) / 5.0)
                pub_mean *= 1.0 + ramp * (cfg.burst_multiplier - 1.0)
            pub_rate = max(0.5, float(pub_mean + rng.normal(0.0, max(1.0, 0.06 * pub_mean))))

            # Active consumers & prefetch (with optional closed-loop intervention)
            consumers = cfg.consumers
            prefetch = cfg.prefetch_count
            if self.intervention_step is not None and t >= self.intervention_step:
                if self.intervention_consumers is not None:
                    consumers = self.intervention_consumers
                if self.intervention_prefetch is not None:
                    prefetch = self.intervention_prefetch

            # Effective per-worker service capacity (affected by stall or prefetch imbalance)
            cap_factor = 1.0
            if cfg.stall_start is not None and cfg.stall_end is not None and cfg.stall_start <= t <= cfg.stall_end:
                cap_factor *= cfg.stall_capacity_factor
            # Excessive prefetch (>64) causes head-of-line unfairness / worker memory contention
            if prefetch > 64:
                cap_factor *= 0.80
            elif prefetch == 1 and cfg.per_consumer_capacity > 10.0:
                cap_factor *= 0.85

            max_service_rate = max(0.0, consumers * cfg.per_consumer_capacity * cap_factor)
            # Small service-rate jitter
            service_cap = max(0.0, float(max_service_rate + rng.normal(0.0, max(0.3, 0.03 * max_service_rate))))

            # Messages arriving in this interval
            arrivals = pub_rate * cfg.step_seconds
            available = ready + arrivals

            # Poison pill / DLQ rejection mechanics
            poison_frac = 0.0
            if cfg.poison_start is not None and cfg.poison_end is not None and cfg.poison_start <= t <= cfg.poison_end:
                poison_frac = cfg.poison_fraction
                if self.intervention_step is not None and t >= self.intervention_step and self.intervention_quarantine_dlq:
                    poison_frac *= 0.05  # Poison schema quarantined at edge

            max_deliverable = service_cap * cfg.step_seconds
            delivered = min(available, max_deliverable)
            rejected_to_dlq = int(round(delivered * poison_frac))
            acked = max(0.0, delivered - rejected_to_dlq)

            # Redelivery storm during poison-pill episodes (retries before DLQ routing)
            redeliver_rate = (rejected_to_dlq * 2.5) / cfg.step_seconds if poison_frac > 0 else 0.0

            # TTL expiry when queue backlog is aged
            expired_to_dlq = 0
            if cfg.ttl_expiry_fraction > 0 and ready > 300:
                expired_to_dlq = int(round(ready * cfg.ttl_expiry_fraction))

            dlq_added = rejected_to_dlq + expired_to_dlq
            dlq_total += dlq_added
            dlq_rej_total += rejected_to_dlq
            dlq_exp_total += expired_to_dlq

            ready = max(0.0, available - acked - rejected_to_dlq - expired_to_dlq)

            # Unacked messages bounded by consumers * prefetch (or saturation when backlog > 0)
            if consumers == 0:
                unacked = 0
            else:
                effective_cap = consumers * (prefetch if prefetch > 0 else 100)
                if ready > 50 or prefetch > 64:
                    # Saturated workers hold near-prefetch unacked
                    fill_ratio = 0.92 if (ready > 50 or prefetch > 64) else 0.45
                    unacked = int(min(effective_cap, round(effective_cap * fill_ratio)))
                else:
                    # Little's Law in-flight messages during healthy regime
                    base_lat_s = 1.0 / max(1.0, cfg.per_consumer_capacity * cap_factor)
                    unacked = int(min(effective_cap, max(1, round((acked / cfg.step_seconds) * base_lat_s * 1.4))))

            ack_rate = acked / cfg.step_seconds
            deliver_rate = delivered / cfg.step_seconds
            dlq_ingress_rate = dlq_added / cfg.step_seconds
            avg_proc_ms = 1000.0 / max(0.2, cfg.per_consumer_capacity * cap_factor)
            mem_bytes = int(2_000_000 + (ready + unacked) * 1450 + dlq_total * 900)
            mem_alarm = mem_bytes > 250_000_000

            snapshots.append(
                QueueSnapshot(
                    timestamp=ts,
                    queue_name=cfg.queue_name,
                    vhost="/",
                    messages_ready=int(round(ready)),
                    messages_unacked=unacked,
                    publish_rate=round(pub_rate, 3),
                    deliver_rate=round(deliver_rate, 3),
                    ack_rate=round(ack_rate, 3),
                    redeliver_rate=round(redeliver_rate, 3),
                    consumers=consumers,
                    prefetch_count=prefetch,
                    memory_bytes=mem_bytes,
                    dlq_messages=dlq_total,
                    dlq_ingress_rate=round(dlq_ingress_rate, 4),
                    dlq_reason_rejected=dlq_rej_total,
                    dlq_reason_expired=dlq_exp_total,
                    dlq_reason_maxlen=dlq_max_total,
                    avg_processing_ms=round(avg_proc_ms, 2),
                    is_celery_queue=cfg.is_celery_queue,
                    node_mem_alarm=mem_alarm,
                )
            )
        return snapshots

    def collect(self) -> Dict[str, List[QueueSnapshot]]:
        return {self.config.queue_name: self.simulate()}
