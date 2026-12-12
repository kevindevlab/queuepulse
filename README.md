# QueuePulse

[![DOI](https://zenodo.org/badge/DOI/10.5281/zenodo.25110411.svg)](https://doi.org/10.5281/zenodo.25110411)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

**QueuePulse** is a lightweight, open-source Python tool for **queue backlog (lag) forecasting, dead-letter queue (DLQ) root-cause diagnostics, and actionable operational advice** in **RabbitMQ** and **Celery** messaging systems.

Unlike passive dashboards (such as RabbitMQ Management UI, Celery Flower, or static Prometheus/Grafana panels) that display instantaneous queue depth without forward projection or remediation guidance, QueuePulse combines broker rate telemetry with queueing-informed time-series forecasting and rule-based advisory logic—requiring zero external database or heavy streaming stack.

## Key Capabilities

- **Zero-Agent Telemetry Collection**: Polls RabbitMQ's native Management HTTP API (`/api/queues`, `/api/nodes`) with automatic Celery queue detection and paired DLQ discovery (`x-dead-letter-exchange` / `*.dlq`), plus deterministic **Offline Replay** (`CSV`/`JSONL`) and **Synthetic Workload Simulation** for reproducible experiments.
- **Queueing-Informed Backlog Forecasting**: Includes four lightweight forecasters—`EWMAForecaster`, `HoltWintersForecaster` (damped trend), `QueueFlowForecaster` (flow-balance integration of publish, ack, and DLQ rates), and `AdaptiveEnsembleForecaster` (inverse-RMSE rolling-weighted ensemble with 95% prediction intervals and threshold-breach ETA).
- **DLQ & Anomaly Root-Cause Diagnostics**: Classifies zero-consumer orphans (`QP-CONS-001`), traffic bursts vs. consumer stalls (`QP-LAG-001`), QoS `prefetch_count` hoarding/starvation (`QP-QOS-001/002`), and broker memory alarms (`QP-MEM-001`). For DLQs, three-way attribution into poison-pill rejections (`QP-DLQ-001`), TTL expiry (`QP-DLQ-002`), and max-length overflow (`QP-DLQ-003`) uses per-reason `x-death` counts in offline/enriched telemetry, while read-only live `/api/queues` polling infers redelivery-backed poison-pill loops (`QP-DLQ-001`) or emits `QP-DLQ-004` (undetermined root cause) with `x-death` inspection commands.
- **Quantified Operational Advice**: Translates forecasts and findings into prioritized actions—target consumer scaling counts, fair-dispatch `prefetch_count` bounds, DLQ quarantine policies, and lazy-queue memory rules—complete with copy-pasteable `rabbitmqctl`, `rabbitmqadmin`, and `celery` commands.
- **Embedded Dashboard, REST API & Prometheus `/metrics`**: Built-in zero-CDN web UI with inline SVG forecast charts, JSON endpoints (`/api/health`, `/api/reports`), standalone HTML report export, and Prometheus text-format scraping (`/metrics`).

## Quick Installation

```bash
git clone https://github.com/kevindevlab/queuepulse.git
cd queuepulse
pip install -e ".[dev]"
```

## 60-Second Offline Quickstart (No RabbitMQ Broker Required)

```bash
# 1. Run full unit & integration test suite
pytest -v

# 2. Run offline replay analysis + export standalone HTML diagnostic report
queuepulse replay data/scenarios/traffic_burst_stall.csv --html-out report.html

# 3. Run rolling-origin forecasting benchmark across all 4 preset scenarios
queuepulse benchmark --horizon 10

# 4. Launch embedded Web Dashboard + JSON API + Prometheus /metrics (offline mode)
queuepulse serve --replay data/scenarios/traffic_burst_stall.csv --port 8080
```

## Live RabbitMQ & Docker Deployment

```bash
# Monitor a live RabbitMQ Management endpoint
queuepulse monitor --url http://localhost:15672 --username guest --password guest

# Or launch RabbitMQ + QueuePulse together via Docker Compose
docker compose up --build
```

## Python Library Usage

```python
from queuepulse import QueuePulseEngine
from queuepulse.collectors import ReplayCollector

histories = ReplayCollector("data/scenarios/traffic_burst_stall.csv").collect()
engine = QueuePulseEngine(forecaster_name="adaptive_ensemble", horizon_steps=15, alert_threshold=500)
report = engine.analyze_queue(histories["celery.ml_inference"])

print(f"Health Score: {report.health_score}/100 ({report.status.value})")
print(f"Forecast Peak: {report.forecast.peak_predicted_backlog:.1f} msgs")
for adv in report.advice:
    print(f"[P{adv.priority}] {adv.summary}")
```

## Reproducing Paper Benchmarks, Live Case Study & Figures

```bash
# 1. Offline rolling-origin forecasting & counterfactual intervention benchmarks
python benchmarks/run_paper_experiments.py

# 2. Replay the recorded live RabbitMQ 3.12.1 + Celery consumer-stall trace offline
queuepulse replay data/scenarios/live_rabbitmq_celery_stall.csv --threshold 400 --horizon 15

# 3. (Optional) Re-run the live case study against a local RabbitMQ + Celery broker
python benchmarks/run_live_rabbitmq_case_study.py
```

`run_paper_experiments.py` deterministically generates all 4 synthetic scenario traces under `data/scenarios/`, computes rolling-origin accuracy (reporting positive counts, false positives, and `N/A` Alert F1 on zero-breach traces) and counterfactual simulated interventions at fixed checkpoints, and exports benchmark tables and figures. The recorded live RabbitMQ 3.12.1 + Celery trace is bundled at `data/scenarios/live_rabbitmq_celery_stall.csv`.

## License

Released under the [MIT License](LICENSE).
