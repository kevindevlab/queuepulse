"""Deterministic offline replay collector for CSV and JSONL telemetry datasets."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, List, Union

import pandas as pd

from queuepulse.collectors.base import BaseCollector
from queuepulse.models import QueueSnapshot


class ReplayCollector(BaseCollector):
    """Load recorded RabbitMQ/Celery queue telemetry from CSV or JSONL for offline verification."""

    def __init__(self, source_path: Union[str, Path]) -> None:
        self.source_path = Path(source_path)
        if not self.source_path.exists():
            raise FileNotFoundError(f"Telemetry file not found: {self.source_path}")

    def collect(self) -> Dict[str, List[QueueSnapshot]]:
        suffix = self.source_path.suffix.lower()
        records: List[dict] = []

        if suffix == ".csv":
            df = pd.read_csv(self.source_path)
            records = df.to_dict(orient="records")
        elif suffix in {".jsonl", ".ndjson"}:
            with self.source_path.open("r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if line:
                        records.append(json.loads(line))
        elif suffix == ".json":
            with self.source_path.open("r", encoding="utf-8") as fh:
                payload = json.load(fh)
            records = payload if isinstance(payload, list) else payload.get("snapshots", [])
        else:
            raise ValueError(f"Unsupported telemetry file format: {suffix}")

        grouped: Dict[str, List[QueueSnapshot]] = {}
        for rec in records:
            snap = QueueSnapshot.model_validate(rec)
            grouped.setdefault(snap.queue_name, []).append(snap)

        for qname in grouped:
            grouped[qname].sort(key=lambda s: s.timestamp)
        return grouped


def save_snapshots_csv(snapshots: List[QueueSnapshot], output_path: Union[str, Path]) -> Path:
    """Persist a sequence of QueueSnapshot records to a clean CSV artifact."""
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    rows = [s.model_dump(mode="json") for s in snapshots]
    pd.DataFrame(rows).to_csv(out, index=False)
    return out
