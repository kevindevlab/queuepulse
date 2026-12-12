"""Live RabbitMQ + Celery consumer-stall case study for QueuePulse.

Runs a real end-to-end live telemetry experiment against a RabbitMQ broker with
the Management HTTP API enabled and real Celery worker/producer processes:
  1. Phase 1 (0-60s):   Healthy steady state (2 Celery workers, ~10 tasks/s ingress).
  2. Phase 2 (60-120s): Consumer stall/outage (workers stopped; backlog grows past
                        alert_threshold=400 messages while RabbitMQCollector polls
                        http://127.0.0.1:15672/api/queues every 5s).
  3. Phase 3 (120-210s): Guided recovery (workers restarted & scaled per QueuePulse
                        advice; backlog drains back to 0 and health recovers to 100).

Outputs:
  - data/scenarios/live_rabbitmq_celery_stall.csv (reproducible real broker trace)
  - benchmarks/live_case_study.json (timestamps, lead time, findings, recovery metrics)
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

import requests
from celery import Celery
from kombu import Exchange, Queue

ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from queuepulse.collectors.rabbitmq import RabbitMQCollector
from queuepulse.collectors.replay import save_snapshots_csv
from queuepulse.models import QueueSnapshot
from queuepulse.reporting.engine import QueuePulseEngine

BROKER_URL = os.environ.get("QP_BROKER_URL", "amqp://guest:guest@127.0.0.1:5672//")
MGMT_URL = os.environ.get("QP_MGMT_URL", "http://127.0.0.1:15672")
QUEUE_NAME = "celery.live_demo"
DLQ_NAME = "celery.live_demo.dlq"
POLL_INTERVAL_S = 5.0
ALERT_THRESHOLD = 400.0
HORIZON_STEPS = 15  # 15 * 5s = 75s lookahead
TARGET_PUBLISH_RATE = 10.0  # msg/s
TASK_SLEEP_S = 0.08  # 12.5 msg/s per single-concurrency worker

app = Celery("qp_live_demo", broker=BROKER_URL)
default_exchange = Exchange("qp_live_ex", type="direct")
dlx_exchange = Exchange("qp_live_dlx", type="direct")

app.conf.update(
    task_default_queue=QUEUE_NAME,
    task_default_exchange="qp_live_ex",
    task_default_routing_key=QUEUE_NAME,
    task_queues=(
        Queue(
            QUEUE_NAME,
            exchange=default_exchange,
            routing_key=QUEUE_NAME,
            queue_arguments={
                "x-dead-letter-exchange": "qp_live_dlx",
                "x-dead-letter-routing-key": DLQ_NAME,
            },
        ),
        Queue(DLQ_NAME, exchange=dlx_exchange, routing_key=DLQ_NAME),
    ),
    task_acks_late=True,
    worker_prefetch_multiplier=2,
    broker_connection_retry_on_startup=True,
)


@app.task(name="qp_live_demo.process_work_item")
def process_work_item(item_id: int) -> int:
    """Simulate a ~80ms Celery task (e.g., webhook / light inference)."""
    time.sleep(TASK_SLEEP_S)
    return item_id


def _spawn_workers(count: int, prefix: str) -> List[subprocess.Popen]:
    procs: List[subprocess.Popen] = []
    env = os.environ.copy()
    env["PYTHONPATH"] = f"{ROOT / 'benchmarks'}{os.pathsep}{SRC_DIR}{os.pathsep}{env.get('PYTHONPATH', '')}"
    for idx in range(1, count + 1):
        cmd = [
            sys.executable,
            "-m",
            "celery",
            "-A",
            "run_live_rabbitmq_case_study:app",
            "worker",
            "-Q",
            QUEUE_NAME,
            "--concurrency=1",
            "--prefetch-multiplier=2",
            "--pool=solo",
            "--without-gossip",
            "--without-mingle",
            "--without-heartbeat",
            "-n",
            f"{prefix}_{idx}@localhost",
            "--loglevel=WARNING",
        ]
        p = subprocess.Popen(cmd, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        procs.append(p)
    return procs


def _stop_workers(procs: List[subprocess.Popen]) -> None:
    for p in procs:
        if p.poll() is None:
            p.terminate()
    deadline = time.time() + 5.0
    for p in procs:
        rem = max(0.1, deadline - time.time())
        try:
            p.wait(timeout=rem)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait(timeout=2.0)


def _purge_demo_queues() -> None:
    """Ensure clean queues before experiment start via RabbitMQ Management API."""
    for q in (QUEUE_NAME, DLQ_NAME):
        try:
            requests.delete(
                f"{MGMT_URL}/api/queues/%2F/{q}/contents",
                auth=("guest", "guest"),
                timeout=3.0,
            )
        except Exception:
            pass


def _producer_loop(stop_evt: threading.Event, counter: Dict[str, int]) -> None:
    """Publish Celery tasks steadily at TARGET_PUBLISH_RATE msg/s."""
    interval = 1.0 / TARGET_PUBLISH_RATE
    next_t = time.monotonic()
    item_id = 0
    while not stop_evt.is_set():
        item_id += 1
        try:
            process_work_item.apply_async(args=(item_id,), queue=QUEUE_NAME)
            counter["published"] = item_id
        except Exception:
            pass
        next_t += interval
        sleep_s = next_t - time.monotonic()
        if sleep_s > 0:
            time.sleep(sleep_s)
        else:
            next_t = time.monotonic()


def run_case_study() -> Dict[str, Any]:
    """Execute the live RabbitMQ + Celery consumer-stall experiment."""
    # Verify broker Management API is reachable
    resp = requests.get(f"{MGMT_URL}/api/overview", auth=("guest", "guest"), timeout=5.0)
    resp.raise_for_status()
    rmq_version = resp.json().get("rabbitmq_version", "unknown")
    erlang_version = resp.json().get("erlang_version", "unknown")
    print(f"Connected to live RabbitMQ {rmq_version} (Erlang {erlang_version}) at {MGMT_URL}")

    # Declare queues cleanly by opening a quick connection & purging old contents
    with app.connection_or_acquire() as conn:
        chan = conn.channel()
        for q in app.conf.task_queues:
            q(chan).declare()
    _purge_demo_queues()

    # Start Phase 1: 2 live Celery workers
    print("Starting 2 Celery workers (Phase 1: healthy steady state)...")
    workers = _spawn_workers(2, prefix="phase1")
    # Wait until RabbitMQ Management API reports 2 consumers attached
    collector = RabbitMQCollector(base_url=MGMT_URL, username="guest", password="guest")
    engine = QueuePulseEngine(
        forecaster_name="adaptive_ensemble",
        horizon_steps=HORIZON_STEPS,
        alert_threshold=ALERT_THRESHOLD,
    )

    for _ in range(30):
        snaps = collector.poll_once()
        if QUEUE_NAME in snaps and snaps[QUEUE_NAME].consumers >= 2:
            break
        time.sleep(1.0)
    # Reset collector history so trace starts cleanly with traffic flowing
    collector._history.clear()

    stop_evt = threading.Event()
    prod_counter = {"published": 0}
    prod_thread = threading.Thread(target=_producer_loop, args=(stop_evt, prod_counter), daemon=True)
    prod_thread.start()

    # Let producer warm up for 5s so RabbitMQ 5s rate window is populated from sample 0
    time.sleep(5.0)

    stall_at_s = 60.0
    recover_at_s = 120.0
    total_duration_s = 205.0

    stall_triggered = False
    recovery_triggered = False
    stall_wall_s: float | None = None
    first_finding_wall_s: float | None = None
    first_finding_codes: List[str] = []
    first_alert_wall_s: float | None = None
    first_alert_ready: int | None = None
    first_alert_eta_s: float | None = None
    first_alert_findings: List[str] = []
    first_alert_rec_consumers: int | None = None
    actual_breach_wall_s: float | None = None
    actual_breach_ready: int | None = None
    recovery_wall_s: float | None = None
    drained_wall_s: float | None = None
    healthy_recovered_wall_s: float | None = None
    poll_timeline: List[Dict[str, Any]] = []

    t_start = time.monotonic()
    try:
        step_idx = 0
        while True:
            elapsed = time.monotonic() - t_start
            if elapsed > total_duration_s:
                break

            if not stall_triggered and elapsed >= stall_at_s:
                print(f"[t={elapsed:5.1f}s] Injecting consumer stall: stopping Celery workers...")
                _stop_workers(workers)
                workers = []
                stall_triggered = True
                stall_wall_s = round(elapsed, 1)

            if not recovery_triggered and elapsed >= recover_at_s:
                scale_target = max(4, min(6, first_alert_rec_consumers or 4))
                print(f"[t={elapsed:5.1f}s] Applying QueuePulse-guided recovery: starting {scale_target} Celery workers...")
                workers = _spawn_workers(scale_target, prefix="phase3")
                recovery_triggered = True
                recovery_wall_s = round(elapsed, 1)

            now_utc = datetime.now(timezone.utc)
            snaps = collector.poll_once(now=now_utc)
            if QUEUE_NAME in snaps:
                hist = list(collector._history[QUEUE_NAME])
                s = hist[-1]
                rep = engine.analyze_queue(hist)
                codes = [f.code for f in rep.findings]
                rec_cons = None
                for adv in rep.advice:
                    if adv.action_type == "scale_consumers":
                        rec_cons = int(adv.parameters["recommended_consumers"])
                        break

                if stall_triggered and first_finding_wall_s is None and codes:
                    first_finding_wall_s = round(elapsed, 1)
                    first_finding_codes = codes

                if stall_triggered and first_alert_wall_s is None and rep.forecast.threshold_breach_step is not None:
                    first_alert_wall_s = round(elapsed, 1)
                    first_alert_ready = s.messages_ready
                    first_alert_eta_s = rep.forecast.threshold_breach_eta_seconds
                    first_alert_findings = codes
                    first_alert_rec_consumers = rec_cons

                if stall_triggered and actual_breach_wall_s is None and s.messages_ready >= ALERT_THRESHOLD:
                    actual_breach_wall_s = round(elapsed, 1)
                    actual_breach_ready = s.messages_ready

                if recovery_triggered and drained_wall_s is None and s.messages_ready <= 5:
                    drained_wall_s = round(elapsed, 1)

                if recovery_triggered and healthy_recovered_wall_s is None and rep.health_score >= 80.0 and s.messages_ready <= 5:
                    healthy_recovered_wall_s = round(elapsed, 1)

                row = {
                    "step": step_idx,
                    "elapsed_s": round(elapsed, 1),
                    "timestamp": s.timestamp.isoformat(),
                    "messages_ready": s.messages_ready,
                    "messages_unacked": s.messages_unacked,
                    "publish_rate": round(s.publish_rate, 2),
                    "deliver_rate": round(s.deliver_rate, 2),
                    "ack_rate": round(s.ack_rate, 2),
                    "consumers": s.consumers,
                    "prefetch_count": s.prefetch_count,
                    "dlq_messages": s.dlq_messages,
                    "health_score": rep.health_score,
                    "status": rep.status.value,
                    "peak_pred_backlog": round(rep.forecast.peak_predicted_backlog, 1),
                    "breach_eta_s": rep.forecast.threshold_breach_eta_seconds,
                    "findings": codes,
                    "recommended_consumers": rec_cons,
                }
                poll_timeline.append(row)
                print(
                    f"[t={elapsed:5.1f}s] ready={s.messages_ready:4d} unacked={s.messages_unacked:2d} "
                    f"pub={s.publish_rate:4.1f}/s ack={s.ack_rate:4.1f}/s cons={s.consumers} "
                    f"peak_fc={rep.forecast.peak_predicted_backlog:5.0f} eta={rep.forecast.threshold_breach_eta_seconds} "
                    f"score={rep.health_score:5.1f} findings={codes}"
                )
                step_idx += 1

            # Sleep until next 5s tick
            next_tick = t_start + (step_idx) * POLL_INTERVAL_S
            sleep_s = next_tick - time.monotonic()
            if sleep_s > 0:
                time.sleep(sleep_s)
    finally:
        stop_evt.set()
        prod_thread.join(timeout=3.0)
        _stop_workers(workers)

    recorded_snaps: List[QueueSnapshot] = list(collector._history.get(QUEUE_NAME, []))
    csv_out = ROOT / "data" / "scenarios" / "live_rabbitmq_celery_stall.csv"
    save_snapshots_csv(recorded_snaps, csv_out)

    lead_time_s = (
        round(actual_breach_wall_s - first_alert_wall_s, 1)
        if (actual_breach_wall_s is not None and first_alert_wall_s is not None)
        else None
    )
    drain_time_s = (
        round(drained_wall_s - recovery_wall_s, 1)
        if (drained_wall_s is not None and recovery_wall_s is not None)
        else None
    )
    peak_backlog = max((s.messages_ready for s in recorded_snaps), default=0)

    summary = {
        "rabbitmq_version": rmq_version,
        "erlang_version": erlang_version,
        "queue_name": QUEUE_NAME,
        "dlq_name": DLQ_NAME,
        "poll_interval_s": POLL_INTERVAL_S,
        "alert_threshold": ALERT_THRESHOLD,
        "horizon_steps": HORIZON_STEPS,
        "total_snapshots": len(recorded_snaps),
        "total_tasks_published": prod_counter["published"],
        "stall_injected_at_s": stall_wall_s,
        "first_finding_at_s": first_finding_wall_s,
        "first_finding_codes": first_finding_codes,
        "first_forecast_alert_at_s": first_alert_wall_s,
        "first_forecast_alert_ready": first_alert_ready,
        "first_forecast_alert_eta_s": first_alert_eta_s,
        "first_forecast_alert_findings": first_alert_findings,
        "first_forecast_alert_recommended_consumers": first_alert_rec_consumers,
        "actual_breach_at_s": actual_breach_wall_s,
        "actual_breach_ready": actual_breach_ready,
        "empirical_lead_time_s": lead_time_s,
        "peak_backlog": peak_backlog,
        "recovery_started_at_s": recovery_wall_s,
        "backlog_drained_at_s": drained_wall_s,
        "drain_duration_s": drain_time_s,
        "healthy_recovered_at_s": healthy_recovered_wall_s,
        "timeline": poll_timeline,
    }
    json_out = ROOT / "benchmarks" / "live_case_study.json"
    json_out.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print("\n=== LIVE CASE STUDY SUMMARY ===")
    print(json.dumps({k: v for k, v in summary.items() if k != "timeline"}, indent=2))
    return summary


if __name__ == "__main__":
    run_case_study()
