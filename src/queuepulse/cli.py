"""Command-line interface for QueuePulse."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import List, Optional

from queuepulse.collectors.rabbitmq import RabbitMQCollector
from queuepulse.collectors.replay import ReplayCollector, save_snapshots_csv
from queuepulse.collectors.simulator import PRESET_SCENARIOS, WorkloadSimulator
from queuepulse.forecasting.evaluator import RollingBacktester
from queuepulse.forecasting.models import (
    AdaptiveEnsembleForecaster,
    EWMAForecaster,
    HoltWintersForecaster,
    QueueFlowForecaster,
)
from queuepulse.reporting.engine import QueuePulseEngine
from queuepulse.reporting.html_report import save_html_report
from queuepulse.reporting.server import create_dashboard_server


def _print_report_summary(reports) -> None:
    for qname, rep in reports.items():
        print(f"=== Queue: {qname} | Score: {rep.health_score:.1f}/100 ({rep.status.value.upper()}) ===")
        snap = rep.latest_snapshot
        print(
            f"  Ready={snap.messages_ready} | Unacked={snap.messages_unacked} | "
            f"Pub={snap.publish_rate:.1f}/s | Ack={snap.ack_rate:.1f}/s | "
            f"Consumers={snap.consumers} (prefetch={snap.prefetch_count}) | DLQ={snap.dlq_messages}"
        )
        print(
            f"  Forecast ({rep.forecast.model_name}, h={rep.forecast.horizon_steps}): "
            f"Peak={rep.forecast.peak_predicted_backlog:.1f} | "
            f"Breach ETA={rep.forecast.threshold_breach_eta_seconds}s"
        )
        for f in rep.findings:
            print(f"  [FINDING:{f.severity.value.upper()}] {f.code} - {f.title}")
        for adv in rep.advice:
            print(f"  [ADVICE:P{adv.priority}] {adv.summary}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="queuepulse",
        description="QueuePulse: Lightweight backlog forecasting, DLQ diagnostics, and operational advice for RabbitMQ & Celery.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # replay
    p_rep = sub.add_parser("replay", help="Analyze recorded CSV/JSONL queue telemetry offline.")
    p_rep.add_argument("input", type=str, help="Path to telemetry CSV/JSONL file.")
    p_rep.add_argument("--forecaster", default="adaptive_ensemble", help="Forecaster name.")
    p_rep.add_argument("--horizon", type=int, default=15, help="Forecast horizon steps.")
    p_rep.add_argument("--threshold", type=float, default=500.0, help="Alert backlog threshold.")
    p_rep.add_argument("--html-out", type=str, default=None, help="Optional HTML report output path.")
    p_rep.add_argument("--json-out", type=str, default=None, help="Optional JSON report output path.")

    # monitor
    p_mon = sub.add_parser("monitor", help="Poll a live RabbitMQ Management HTTP API.")
    p_mon.add_argument("--url", default="http://localhost:15672", help="RabbitMQ Management URL.")
    p_mon.add_argument("--username", default="guest")
    p_mon.add_argument("--password", default="guest")
    p_mon.add_argument("--vhost", default=None)
    p_mon.add_argument("--forecaster", default="adaptive_ensemble")
    p_mon.add_argument("--horizon", type=int, default=15)
    p_mon.add_argument("--threshold", type=float, default=500.0)
    p_mon.add_argument("--html-out", type=str, default=None)

    # simulate
    p_sim = sub.add_parser("simulate", help="Generate reproducible synthetic queue telemetry scenarios.")
    p_sim.add_argument("--scenario", choices=sorted(PRESET_SCENARIOS.keys()), default="traffic_burst_stall")
    p_sim.add_argument("--out", type=str, required=True, help="Output CSV path.")

    # benchmark
    p_bench = sub.add_parser("benchmark", help="Run rolling-origin forecasting benchmark on a CSV trace or preset.")
    p_bench.add_argument("--input", type=str, default=None, help="CSV trace path (if omitted, runs all presets).")
    p_bench.add_argument("--horizon", type=int, default=10)
    p_bench.add_argument("--threshold", type=float, default=500.0)

    # serve
    p_srv = sub.add_parser("serve", help="Start built-in web dashboard, JSON API, and Prometheus /metrics server.")
    p_srv.add_argument("--replay", type=str, default=None, help="Serve offline replay CSV instead of live RabbitMQ.")
    p_srv.add_argument("--url", default="http://localhost:15672")
    p_srv.add_argument("--username", default="guest")
    p_srv.add_argument("--password", default="guest")
    p_srv.add_argument("--host", default="127.0.0.1")
    p_srv.add_argument("--port", type=int, default=8080)
    p_srv.add_argument("--horizon", type=int, default=15)
    p_srv.add_argument("--threshold", type=float, default=500.0)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "simulate":
        cfg = PRESET_SCENARIOS[args.scenario]
        snaps = WorkloadSimulator(cfg).simulate()
        out = save_snapshots_csv(snaps, args.out)
        print(f"Generated {len(snaps)} snapshots for '{args.scenario}' -> {out}")
        return 0

    if args.command == "replay":
        collector = ReplayCollector(args.input)
        histories = collector.collect()
        engine = QueuePulseEngine(
            forecaster_name=args.forecaster,
            horizon_steps=args.horizon,
            alert_threshold=args.threshold,
        )
        reports = {q: engine.analyze_queue(s) for q, s in histories.items()}
        _print_report_summary(reports)
        if args.html_out:
            save_html_report(reports, args.html_out, histories=histories)
            print(f"Saved HTML report -> {args.html_out}")
        if args.json_out:
            p = Path(args.json_out)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(
                json.dumps({q: r.model_dump(mode="json") for q, r in reports.items()}, indent=2),
                encoding="utf-8",
            )
            print(f"Saved JSON report -> {p}")
        return 0

    if args.command == "monitor":
        collector = RabbitMQCollector(
            base_url=args.url,
            username=args.username,
            password=args.password,
            vhost=args.vhost,
        )
        histories = collector.collect()
        engine = QueuePulseEngine(
            forecaster_name=args.forecaster,
            horizon_steps=args.horizon,
            alert_threshold=args.threshold,
        )
        reports = {q: engine.analyze_queue(s) for q, s in histories.items()}
        _print_report_summary(reports)
        if args.html_out:
            save_html_report(reports, args.html_out, histories=histories)
        return 0

    if args.command == "benchmark":
        forecasters = [
            EWMAForecaster(),
            HoltWintersForecaster(),
            QueueFlowForecaster(),
            AdaptiveEnsembleForecaster(),
        ]
        bt = RollingBacktester(horizon_steps=args.horizon, alert_threshold=args.threshold)
        if args.input:
            grouped = ReplayCollector(args.input).collect()
            datasets = list(grouped.items())
        else:
            datasets = [(name, WorkloadSimulator(cfg).simulate()) for name, cfg in PRESET_SCENARIOS.items()]

        for name, snaps in datasets:
            res = bt.compare(forecasters, snaps, scenario_name=name)
            print(f"\n--- Scenario: {name} (n={len(snaps)}, h={args.horizon}) ---")
            for mname, m in res.items():
                f1_str = f"{m.alert_f1:4.2f}" if m.alert_f1 is not None else " N/A"
                print(
                    f"  {mname:18s} | MAE={m.mae:7.2f} | RMSE={m.rmse:7.2f} | "
                    f"sMAPE={m.smape:5.1f}% | PI95={m.pi95_coverage:5.1%} | "
                    f"AlertF1={f1_str} (P={m.n_positive_origins},FP={m.alert_fp}) | {m.avg_runtime_ms:5.2f} ms"
                )
        return 0

    if args.command == "serve":
        collector = (
            ReplayCollector(args.replay)
            if args.replay
            else RabbitMQCollector(base_url=args.url, username=args.username, password=args.password)
        )
        engine = QueuePulseEngine(horizon_steps=args.horizon, alert_threshold=args.threshold)
        server = create_dashboard_server(collector, engine=engine, host=args.host, port=args.port)
        print(f"QueuePulse dashboard listening on http://{args.host}:{args.port} (Ctrl+C to stop)")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            server.server_close()
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
