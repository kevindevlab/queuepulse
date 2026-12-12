"""Live RabbitMQ Management HTTP API collector with Celery & DLQ pairing support."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from urllib.parse import quote

import requests

from queuepulse.collectors.base import BaseCollector
from queuepulse.models import QueueSnapshot


class RabbitMQCollector(BaseCollector):
    """Collect queue telemetry from RabbitMQ's official Management HTTP API.

    Supports standard AMQP queues, Celery worker queues (e.g., ``celery``,
    ``*.celery``), paired dead-letter queues configured via
    ``x-dead-letter-exchange`` / ``x-dead-letter-routing-key`` or ``*.dlq``
    naming conventions, and broker node memory alarm inspection.
    """

    def __init__(
        self,
        base_url: str = "http://localhost:15672",
        username: str = "guest",
        password: str = "guest",
        vhost: Optional[str] = None,
        timeout_seconds: float = 5.0,
        dlq_suffixes: tuple[str, ...] = (".dlq", "_dlq", ".dead", "-dlq"),
        session: Optional[requests.Session] = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.username = username
        self.password = password
        self.vhost = vhost
        self.timeout_seconds = timeout_seconds
        self.dlq_suffixes = dlq_suffixes
        self._session = session or requests.Session()
        self._session.auth = (self.username, self.password)
        self._history: Dict[str, List[QueueSnapshot]] = {}

    def _get_json(self, path: str) -> Any:
        url = f"{self.base_url}{path}"
        resp = self._session.get(url, timeout=self.timeout_seconds)
        resp.raise_for_status()
        return resp.json()

    def _fetch_node_mem_alarms(self) -> Dict[str, bool]:
        try:
            nodes = self._get_json("/api/nodes")
        except Exception:
            return {}
        return {str(n.get("name", "")): bool(n.get("mem_alarm", False)) for n in nodes}

    def _fetch_raw_queues(self) -> List[Dict[str, Any]]:
        if self.vhost is not None:
            encoded = quote(self.vhost, safe="")
            return list(self._get_json(f"/api/queues/{encoded}"))
        return list(self._get_json("/api/queues"))

    def _is_dlq_name(self, name: str) -> bool:
        low = name.lower()
        return any(low.endswith(sfx) for sfx in self.dlq_suffixes) or "dead-letter" in low or "dead_letter" in low

    def _resolve_paired_dlq(
        self, raw_q: Dict[str, Any], queues_by_name: Dict[str, Dict[str, Any]]
    ) -> Optional[Dict[str, Any]]:
        args = raw_q.get("arguments") or {}
        dlx_rk = args.get("x-dead-letter-routing-key")
        if dlx_rk and dlx_rk in queues_by_name:
            return queues_by_name[dlx_rk]
        dlx = args.get("x-dead-letter-exchange")
        if dlx and dlx in queues_by_name:
            return queues_by_name[dlx]
        qname = str(raw_q.get("name", ""))
        for sfx in self.dlq_suffixes:
            cand = f"{qname}{sfx}"
            if cand in queues_by_name:
                return queues_by_name[cand]
        return None

    @staticmethod
    def _extract_rate(stats: Dict[str, Any], key: str) -> float:
        details = stats.get(f"{key}_details") or {}
        return max(0.0, float(details.get("rate", 0.0)))

    def poll_once(self, now: Optional[datetime] = None) -> Dict[str, QueueSnapshot]:
        """Poll RabbitMQ Management API once and append to internal history."""
        ts = now or datetime.now(timezone.utc)
        node_alarms = self._fetch_node_mem_alarms()
        raw_queues = self._fetch_raw_queues()
        queues_by_name = {str(q.get("name", "")): q for q in raw_queues}
        snapshots: Dict[str, QueueSnapshot] = {}

        for raw_q in raw_queues:
            qname = str(raw_q.get("name", ""))
            if not qname or self._is_dlq_name(qname):
                continue

            stats = raw_q.get("message_stats") or {}
            publish_rate = self._extract_rate(stats, "publish")
            deliver_rate = self._extract_rate(stats, "deliver_get") or self._extract_rate(stats, "deliver")
            ack_rate = self._extract_rate(stats, "ack")
            redeliver_rate = self._extract_rate(stats, "redeliver")

            consumers = int(raw_q.get("consumers") or 0)
            unacked = int(raw_q.get("messages_unacknowledged") or 0)
            ready = int(raw_q.get("messages_ready") or 0)

            # Infer effective prefetch from consumer details if available
            prefetch = 16
            consumer_details = raw_q.get("consumer_details") or []
            if consumer_details:
                prefetches = [int(c.get("prefetch_count", 0)) for c in consumer_details if "prefetch_count" in c]
                if prefetches:
                    prefetch = max(prefetches)

            paired_dlq = self._resolve_paired_dlq(raw_q, queues_by_name)
            dlq_messages = 0
            dlq_ingress = 0.0
            if paired_dlq is not None:
                dlq_messages = int(paired_dlq.get("messages") or paired_dlq.get("messages_ready") or 0)
                dlq_stats = paired_dlq.get("message_stats") or {}
                dlq_ingress = self._extract_rate(dlq_stats, "publish")

            # Estimate processing time from Little's Law on unacked messages when active
            if ack_rate > 0.1 and unacked > 0:
                est_proc_ms = max(1.0, min(60000.0, (unacked / ack_rate) * 1000.0))
            elif ack_rate > 0.1 and consumers > 0:
                est_proc_ms = max(1.0, min(60000.0, (consumers / ack_rate) * 1000.0))
            else:
                est_proc_ms = 50.0

            is_celery = "celery" in qname.lower() or str(raw_q.get("vhost", "")).lower().startswith("celery")
            node_name = str(raw_q.get("node", ""))

            snap = QueueSnapshot(
                timestamp=ts,
                queue_name=qname,
                vhost=str(raw_q.get("vhost", "/")),
                messages_ready=ready,
                messages_unacked=unacked,
                publish_rate=publish_rate,
                deliver_rate=deliver_rate,
                ack_rate=ack_rate,
                redeliver_rate=redeliver_rate,
                consumers=consumers,
                prefetch_count=prefetch,
                memory_bytes=int(raw_q.get("memory") or 0),
                dlq_messages=dlq_messages,
                dlq_ingress_rate=dlq_ingress,
                avg_processing_ms=est_proc_ms,
                is_celery_queue=is_celery,
                node_mem_alarm=node_alarms.get(node_name, False),
            )
            snapshots[qname] = snap
            self._history.setdefault(qname, []).append(snap)

        return snapshots

    def collect(self) -> Dict[str, List[QueueSnapshot]]:
        """Poll once and return accumulated chronological history per queue."""
        self.poll_once()
        return {k: list(v) for k, v in self._history.items()}
