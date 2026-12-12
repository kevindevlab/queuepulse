"""End-to-end tests for QueuePulseEngine, HTML reports, CLI, and embedded HTTP server."""

import json
import threading
import urllib.request

from queuepulse.cli import main as cli_main
from queuepulse.collectors.replay import ReplayCollector, save_snapshots_csv
from queuepulse.collectors.simulator import PRESET_SCENARIOS, WorkloadSimulator
from queuepulse.reporting.engine import QueuePulseEngine
from queuepulse.reporting.html_report import save_html_report
from queuepulse.reporting.server import create_dashboard_server, render_prometheus_metrics


def test_engine_and_html_report_export(tmp_path):
    sim = WorkloadSimulator(PRESET_SCENARIOS["traffic_burst_stall"])
    engine = QueuePulseEngine(horizon_steps=12, alert_threshold=500.0)
    histories = sim.collect()
    reports = engine.analyze_collector(sim)

    assert "celery.ml_inference" in reports
    out_html = save_html_report(reports, tmp_path / "report.html", histories=histories)
    text = out_html.read_text(encoding="utf-8")
    assert "<svg" in text
    assert "celery.ml_inference" in text
    assert "Actionable Operational Advice" in text


def test_prometheus_metrics_exporter():
    sim = WorkloadSimulator(PRESET_SCENARIOS["dlq_poison_pill"])
    reports = QueuePulseEngine().analyze_collector(sim)
    prom = render_prometheus_metrics(reports)
    assert "queuepulse_health_score{" in prom
    assert "queuepulse_dlq_messages{" in prom
    assert "queuepulse_recommended_consumers{" in prom


def test_cli_simulate_replay_and_benchmark(tmp_path, capsys):
    csv_file = tmp_path / "burst.csv"
    html_file = tmp_path / "out.html"
    json_file = tmp_path / "out.json"

    rc = cli_main(["simulate", "--scenario", "traffic_burst_stall", "--out", str(csv_file)])
    assert rc == 0
    assert csv_file.exists()

    rc = cli_main(
        [
            "replay",
            str(csv_file),
            "--html-out",
            str(html_file),
            "--json-out",
            str(json_file),
        ]
    )
    assert rc == 0
    assert html_file.exists()
    assert json_file.exists()
    parsed = json.loads(json_file.read_text(encoding="utf-8"))
    assert "celery.ml_inference" in parsed

    rc = cli_main(["benchmark", "--input", str(csv_file), "--horizon", "8"])
    assert rc == 0
    captured = capsys.readouterr().out
    assert "adaptive_ensemble" in captured


def test_embedded_dashboard_http_server_endpoints(tmp_path):
    snaps = WorkloadSimulator(PRESET_SCENARIOS["traffic_burst_stall"]).simulate()[:130]
    csv_path = save_snapshots_csv(snaps, tmp_path / "srv.csv")
    collector = ReplayCollector(csv_path)

    server = create_dashboard_server(collector, host="127.0.0.1", port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        base = f"http://127.0.0.1:{port}"
        with urllib.request.urlopen(f"{base}/", timeout=5) as r:
            assert r.status == 200
            assert b"<svg" in r.read()

        with urllib.request.urlopen(f"{base}/api/health", timeout=5) as r:
            assert r.status == 200
            data = json.loads(r.read().decode("utf-8"))
            assert data["status"] == "ok"
            assert "celery.ml_inference" in data["queues"]

        with urllib.request.urlopen(f"{base}/api/reports", timeout=5) as r:
            assert r.status == 200
            reps = json.loads(r.read().decode("utf-8"))
            assert reps["celery.ml_inference"]["forecast"]["horizon_steps"] == 15

        with urllib.request.urlopen(f"{base}/metrics", timeout=5) as r:
            assert r.status == 200
            assert b"queuepulse_health_score" in r.read()
    finally:
        server.shutdown()
        server.server_close()
