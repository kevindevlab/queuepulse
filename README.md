# QueuePulse

**QueuePulse** is a lightweight, open-source Python tool for **queue backlog (lag) forecasting, dead-letter queue (DLQ) root-cause diagnostics, and actionable operational advice** in **RabbitMQ** and **Celery** messaging systems.

Unlike passive dashboards (such as RabbitMQ Management UI, Celery Flower, or static Prometheus/Grafana panels) that display instantaneous queue depth without forward projection or remediation guidance, QueuePulse combines broker rate telemetry with queueing-informed time-series forecasting and rule-based advisory logic—requiring zero external database or heavy streaming stack.

## Key Capabilities

- **Zero-Agent Telemetry Collection**: Polls RabbitMQ's native Management HTTP API (`/api/queues`, `/api/nodes`) with automatic Celery queue detection and paired DLQ discovery (`x-dead-letter-exchange` / `*.dlq`), plus deterministic **Offline Replay** (`CSV`/`JSONL`) and **Synthetic Workload Simulation** for reproducible experiments.
- **Queueing-Informed Backlog Forecasting**: Includes four lightweight forecasters—`EWMAForecaster`, `HoltWintersForecaster` (damped trend), `QueueFlowForecaster` (flow-balance integration of publish, ack, and DLQ rates), and `AdaptiveEnsembleForecaster` (inverse-RMSE rolling-weighted ensemble with 95% prediction intervals and threshold-breach ETA).
- **DLQ & Anomaly Root-Cause Diagnostics**: Automatically classifies zero-consumer orphans, traffic bursts vs. consumer stalls, poison-pill rejection loops, TTL expiration cascades, QoS `prefetch_count` hoarding/starvation, and broker memory watermark pressure.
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

## Reproducing Paper Benchmarks & Figures

```bash
python benchmarks/run_paper_experiments.py
```

This script deterministically generates all 4 bundled scenario traces under `data/scenarios/`, computes rolling-origin accuracy and closed-loop intervention results, and exports all publication figures to `paper/figures/`.

## License

Released under the [MIT License](LICENSE).
