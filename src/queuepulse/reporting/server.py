"""Zero-dependency HTTP dashboard, JSON REST API, and Prometheus /metrics exporter."""

from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Dict, List, Optional, Tuple

from queuepulse.collectors.base import BaseCollector
from queuepulse.models import HealthReport, QueueSnapshot
from queuepulse.reporting.engine import QueuePulseEngine
from queuepulse.reporting.html_report import render_html_report


def render_prometheus_metrics(reports: Dict[str, HealthReport]) -> str:
    """Export QueuePulse health scores, forecasts, and advice in Prometheus text format."""
    lines = [
        "# HELP queuepulse_health_score Composite queue health score (0-100)",
        "# TYPE queuepulse_health_score gauge",
        "# HELP queuepulse_messages_ready Current ready backlog messages",
        "# TYPE queuepulse_messages_ready gauge",
        "# HELP queuepulse_forecast_peak_backlog Maximum forecasted backlog over horizon",
        "# TYPE queuepulse_forecast_peak_backlog gauge",
        "# HELP queuepulse_dlq_messages Messages accumulated in paired dead-letter queue",
        "# TYPE queuepulse_dlq_messages gauge",
        "# HELP queuepulse_recommended_consumers Recommended target consumer count",
        "# TYPE queuepulse_recommended_consumers gauge",
    ]
    for qname, rep in reports.items():
        labels = f'queue="{qname}",vhost="{rep.vhost}"'
        lines.append(f"queuepulse_health_score{{{labels}}} {rep.health_score}")
        lines.append(f"queuepulse_messages_ready{{{labels}}} {rep.latest_snapshot.messages_ready}")
        lines.append(f"queuepulse_forecast_peak_backlog{{{labels}}} {rep.forecast.peak_predicted_backlog:.2f}")
        lines.append(f"queuepulse_dlq_messages{{{labels}}} {rep.latest_snapshot.dlq_messages}")

        rec_cons = rep.latest_snapshot.consumers
        for adv in rep.advice:
            if adv.action_type == "scale_consumers" and "recommended_consumers" in adv.parameters:
                rec_cons = int(adv.parameters["recommended_consumers"])
                break
        lines.append(f"queuepulse_recommended_consumers{{{labels}}} {rec_cons}")

    return "\n".join(lines) + "\n"


def create_dashboard_server(
    collector: BaseCollector,
    engine: Optional[QueuePulseEngine] = None,
    host: str = "127.0.0.1",
    port: int = 8080,
) -> ThreadingHTTPServer:
    """Create a lightweight embedded HTTP server exposing Dashboard, REST API, and /metrics."""
    qp_engine = engine or QueuePulseEngine()

    def _compute() -> Tuple[Dict[str, List[QueueSnapshot]], Dict[str, HealthReport]]:
        histories = collector.collect()
        reports = {q: qp_engine.analyze_queue(snaps) for q, snaps in histories.items() if snaps}
        return histories, reports

    class QueuePulseHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:  # noqa: A002
            return

        def _send(self, code: int, body: bytes, content_type: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            try:
                histories, reports = _compute()
            except Exception as exc:
                payload = json.dumps({"error": str(exc)}).encode("utf-8")
                self._send(500, payload, "application/json; charset=utf-8")
                return

            if self.path in ("/", "/index.html"):
                html_doc = render_html_report(reports, histories=histories).encode("utf-8")
                self._send(200, html_doc, "text/html; charset=utf-8")
            elif self.path == "/api/health":
                summary = {
                    "status": "ok",
                    "queues": {
                        q: {"health_score": r.health_score, "status": r.status.value}
                        for q, r in reports.items()
                    },
                }
                self._send(200, json.dumps(summary, indent=2).encode("utf-8"), "application/json; charset=utf-8")
            elif self.path == "/api/reports":
                payload = {q: r.model_dump(mode="json") for q, r in reports.items()}
                self._send(200, json.dumps(payload, indent=2).encode("utf-8"), "application/json; charset=utf-8")
            elif self.path == "/metrics":
                prom = render_prometheus_metrics(reports).encode("utf-8")
                self._send(200, prom, "text/plain; version=0.0.4; charset=utf-8")
            else:
                self._send(404, b'{"error":"not_found"}', "application/json; charset=utf-8")

    return ThreadingHTTPServer((host, port), QueuePulseHandler)
