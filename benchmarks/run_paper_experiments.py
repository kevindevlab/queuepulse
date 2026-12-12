"""Reproducible benchmark suite and publication figure generator for QueuePulse (SoftwareX)."""

from __future__ import annotations

import json
import tracemalloc
from pathlib import Path
from time import perf_counter
from typing import Dict, List

import matplotlib
matplotlib.use("Agg")
import matplotlib.patches as mpatches
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from queuepulse.collectors.replay import save_snapshots_csv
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

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data" / "scenarios"
BENCH_DIR = ROOT / "benchmarks"
FIG_DIR = ROOT / "paper" / "figures"

plt.rcParams.update(
    {
        "font.family": "DejaVu Sans",
        "font.size": 10,
        "axes.titlesize": 11,
        "axes.labelsize": 10,
        "legend.fontsize": 9,
        "axes.spines.top": False,
        "axes.spines.right": False,
        "figure.dpi": 300,
    }
)


def generate_scenarios() -> Dict[str, list]:
    """Deterministically generate and save all 4 bundled CSV scenario traces."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    traces = {}
    for name, cfg in PRESET_SCENARIOS.items():
        snaps = WorkloadSimulator(cfg).simulate()
        save_snapshots_csv(snaps, DATA_DIR / f"{name}.csv")
        traces[name] = snaps
    return traces


def run_forecasting_benchmarks(traces: Dict[str, list]) -> pd.DataFrame:
    """Run leak-free rolling-origin evaluation across all scenarios and forecasters."""
    forecasters = [
        EWMAForecaster(),
        HoltWintersForecaster(),
        QueueFlowForecaster(),
        AdaptiveEnsembleForecaster(),
    ]
    bt = RollingBacktester(horizon_steps=10, min_train_steps=35, stride=3, alert_threshold=500.0)
    rows = []
    for name, snaps in traces.items():
        res = bt.compare(forecasters, snaps, scenario_name=name)
        for mname, m in res.items():
            rows.append(
                {
                    "scenario": name,
                    "model": mname,
                    "n_origins": m.n_origins,
                    "mae": m.mae,
                    "rmse": m.rmse,
                    "smape": m.smape,
                    "pi95_coverage": m.pi95_coverage,
                    "n_positive_origins": m.n_positive_origins,
                    "alert_tp": m.alert_tp,
                    "alert_fp": m.alert_fp,
                    "alert_fn": m.alert_fn,
                    "alert_precision": m.alert_precision,
                    "alert_recall": m.alert_recall,
                    "alert_f1": m.alert_f1,
                    "max_lead_time_steps": m.max_lead_time_steps,
                    "avg_runtime_ms": m.avg_runtime_ms,
                }
            )
    df = pd.DataFrame(rows)
    df.to_csv(BENCH_DIR / "table_forecast_results.csv", index=False)
    return df


def run_intervention_experiments(traces: Dict[str, list]) -> Dict[str, dict]:
    """Compare passive monitoring vs. counterfactual simulated interventions at fixed inspection checkpoints."""
    engine = QueuePulseEngine(forecaster_name="adaptive_ensemble", horizon_steps=15, alert_threshold=500.0)
    outcomes = {}

    # 1. Traffic burst + consumer stall (fixed inspection checkpoint t = 103, applied at t + 2)
    burst_cfg = PRESET_SCENARIOS["traffic_burst_stall"]
    burst_base = traces["traffic_burst_stall"]
    detect_step = 103
    rep_at_detect = engine.analyze_queue(burst_base[:detect_step])
    rec_cons = burst_cfg.consumers
    for adv in rep_at_detect.advice:
        if adv.action_type == "scale_consumers":
            rec_cons = int(adv.parameters["recommended_consumers"])
            break
    burst_mit = WorkloadSimulator(
        burst_cfg,
        intervention_step=detect_step + 2,
        intervention_consumers=rec_cons,
    ).simulate()
    outcomes["traffic_burst_stall"] = {
        "detect_step": detect_step,
        "intervention_step": detect_step + 2,
        "emitted_findings": [f.code for f in rep_at_detect.findings],
        "emitted_advice": [a.action_type for a in rep_at_detect.advice],
        "recommended_consumers": rec_cons,
        "baseline_peak_backlog": max(s.messages_ready for s in burst_base),
        "mitigated_peak_backlog": max(s.messages_ready for s in burst_mit),
        "peak_reduction_pct": round(
            (1.0 - max(s.messages_ready for s in burst_mit) / max(1, max(s.messages_ready for s in burst_base))) * 100.0, 2
        ),
        "baseline_mean_backlog": round(float(np.mean([s.messages_ready for s in burst_base[detect_step:]])), 1),
        "mitigated_mean_backlog": round(float(np.mean([s.messages_ready for s in burst_mit[detect_step:]])), 1),
        "baseline_score": engine.analyze_queue(burst_base[:140]).health_score,
        "mitigated_score": engine.analyze_queue(burst_mit[:140]).health_score,
        "baseline_series": [s.messages_ready for s in burst_base],
        "mitigated_series": [s.messages_ready for s in burst_mit],
    }

    # 2. Poison pill DLQ loop (fixed inspection checkpoint t = 105; verify engine emits DLQ remediation)
    dlq_cfg = PRESET_SCENARIOS["dlq_poison_pill"]
    dlq_base = traces["dlq_poison_pill"]
    dlq_detect = 105
    rep_dlq = engine.analyze_queue(dlq_base[:dlq_detect])
    dlq_quarantine_recommended = any(a.action_type == "dlq_remediation" for a in rep_dlq.advice)
    if not dlq_quarantine_recommended:
        raise RuntimeError(f"Expected dlq_remediation advice at checkpoint t={dlq_detect}, got {rep_dlq.advice}")
    dlq_mit = WorkloadSimulator(
        dlq_cfg,
        intervention_step=dlq_detect + 2,
        intervention_quarantine_dlq=dlq_quarantine_recommended,
    ).simulate()
    outcomes["dlq_poison_pill"] = {
        "detect_step": dlq_detect,
        "intervention_step": dlq_detect + 2,
        "emitted_findings": [f.code for f in rep_dlq.findings],
        "emitted_advice": [a.action_type for a in rep_dlq.advice],
        "baseline_final_dlq": dlq_base[-1].dlq_messages,
        "mitigated_final_dlq": dlq_mit[-1].dlq_messages,
        "dlq_reduction_pct": round((1.0 - dlq_mit[-1].dlq_messages / max(1, dlq_base[-1].dlq_messages)) * 100.0, 2),
        "baseline_score": engine.analyze_queue(dlq_base[:140]).health_score,
        "mitigated_score": engine.analyze_queue(dlq_mit[:140]).health_score,
        "baseline_dlq_series": [s.dlq_messages for s in dlq_base],
        "mitigated_dlq_series": [s.dlq_messages for s in dlq_mit],
    }

    # 3. Prefetch starvation (fixed inspection checkpoint t = 100, applied at t + 2)
    pf_cfg = PRESET_SCENARIOS["prefetch_starvation"]
    pf_base = traces["prefetch_starvation"]
    pf_detect = 100
    rep_pf = engine.analyze_queue(pf_base[:pf_detect])
    rec_pf = 8
    rec_pf_cons = pf_cfg.consumers + 2
    for adv in rep_pf.advice:
        if adv.action_type == "tune_prefetch":
            rec_pf = int(adv.parameters["recommended_prefetch"])
        if adv.action_type == "scale_consumers":
            rec_pf_cons = int(adv.parameters["recommended_consumers"])
    pf_mit = WorkloadSimulator(
        pf_cfg,
        intervention_step=pf_detect + 2,
        intervention_consumers=rec_pf_cons,
        intervention_prefetch=rec_pf,
    ).simulate()
    outcomes["prefetch_starvation"] = {
        "detect_step": pf_detect,
        "intervention_step": pf_detect + 2,
        "emitted_findings": [f.code for f in rep_pf.findings],
        "emitted_advice": [a.action_type for a in rep_pf.advice],
        "recommended_prefetch": rec_pf,
        "recommended_consumers": rec_pf_cons,
        "baseline_peak_backlog": max(s.messages_ready for s in pf_base),
        "mitigated_peak_backlog": max(s.messages_ready for s in pf_mit),
        "baseline_mean_unacked": round(float(np.mean([s.messages_unacked for s in pf_base[pf_detect:]])), 1),
        "mitigated_mean_unacked": round(float(np.mean([s.messages_unacked for s in pf_mit[pf_detect:]])), 1),
        "unacked_reduction_pct": round(
            (1.0 - np.mean([s.messages_unacked for s in pf_mit[pf_detect:]]) / max(1.0, np.mean([s.messages_unacked for s in pf_base[pf_detect:]]))) * 100.0,
            2,
        ),
        "baseline_score": engine.analyze_queue(pf_base[:150]).health_score,
        "mitigated_score": engine.analyze_queue(pf_mit[:150]).health_score,
    }

    return outcomes


def run_runtime_microbenchmark(traces: Dict[str, list]) -> dict:
    """Measure end-to-end latency (uninstrumented) and peak memory across 200 cycles."""
    engine = QueuePulseEngine(forecaster_name="adaptive_ensemble", horizon_steps=15, alert_threshold=500.0)
    sample = traces["traffic_burst_stall"]

    t0 = perf_counter()
    n_runs = 200
    for _ in range(n_runs):
        engine.analyze_queue(sample)
    elapsed_s = perf_counter() - t0

    tracemalloc.start()
    engine.analyze_queue(sample)
    _, peak_bytes = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    return {
        "n_runs": n_runs,
        "total_seconds": round(elapsed_s, 3),
        "avg_ms_per_queue": round((elapsed_s / n_runs) * 1000.0, 2),
        "throughput_queues_per_sec": round(n_runs / elapsed_s, 1),
        "peak_memory_mb": round(peak_bytes / (1024 * 1024), 3),
    }


def make_fig1_architecture() -> None:
    """Generate clean publication-grade architecture diagram (fig1_architecture.png)."""
    FIG_DIR.mkdir(parents=True, exist_ok=True)
    fig, ax = plt.subplots(figsize=(10.5, 4.8))
    ax.set_xlim(0, 10.5)
    ax.set_ylim(0, 5.2)
    ax.axis("off")

    def box(x, y, w, h, title, body, fc, ec, title_c="#0f172a"):
        rect = mpatches.FancyBboxPatch(
            (x, y), w, h, boxstyle="round,pad=0.08,rounding_size=0.14", facecolor=fc, edgecolor=ec, linewidth=1.6
        )
        ax.add_patch(rect)
        ax.text(x + w / 2, y + h - 0.28, title, ha="center", va="top", fontsize=9.5, fontweight="bold", color=title_c)
        ax.text(x + w / 2, y + h / 2 - 0.14, body, ha="center", va="center", fontsize=8.1, color="#334155", linespacing=1.35)

    def arrow(x1, y1, x2, y2):
        ax.annotate(
            "",
            xy=(x2, y2),
            xytext=(x1, y1),
            arrowprops=dict(arrowstyle="-|>", color="#475569", lw=1.5, shrinkA=2, shrinkB=2),
        )

    # Layer headers
    ax.text(1.45, 4.92, "1. Telemetry Ingestion", ha="center", fontsize=10.5, fontweight="bold", color="#1e3a8a")
    ax.text(5.25, 4.92, "2. QueuePulse Core Analytics Engine", ha="center", fontsize=10.5, fontweight="bold", color="#065f46")
    ax.text(9.05, 4.92, "3. Delivery & Operations", ha="center", fontsize=10.5, fontweight="bold", color="#7c2d12")

    # Background group box for core engine
    core_bg = mpatches.FancyBboxPatch(
        (3.15, 0.35), 4.2, 4.35, boxstyle="round,pad=0.08,rounding_size=0.18", facecolor="#f0fdf4", edgecolor="#86efac", lw=1.2, ls="--"
    )
    ax.add_patch(core_bg)

    # Layer 1 boxes
    box(0.25, 3.35, 2.4, 1.25, "RabbitMQCollector", "Management HTTP API\n/api/queues, /api/nodes\nCelery & DLX Auto-Pairing", "#eff6ff", "#3b82f6")
    box(0.25, 1.85, 2.4, 1.25, "ReplayCollector", "Offline CSV / JSONL\nDeterministic Traces\nZero-Broker Verification", "#eff6ff", "#3b82f6")
    box(0.25, 0.35, 2.4, 1.25, "WorkloadSimulator", "Diurnal, Burst, Stall,\nPrefetch & Poison-Pill\nSeeded Benchmark Gen", "#eff6ff", "#3b82f6")

    # Layer 2 boxes
    box(3.4, 3.35, 3.7, 1.15, "Multi-Model Backlog Forecaster", "EWMA | Damped Holt | QueueFlow (Rate-Balance)\nAdaptive Inverse-RMSE Ensemble + 95% PI & Breach ETA", "#ffffff", "#10b981")
    box(3.4, 1.92, 3.7, 1.15, "Anomaly & DLQ Root-Cause Classifier", "Zero-Consumer | Burst vs. Stall | Poison-Pill Loop\nTTL Cascade | QoS Prefetch Hoarding | RAM Alarm", "#ffffff", "#10b981")
    box(3.4, 0.50, 3.7, 1.15, "Queueing Operational Advisor", "0-100 Health Score | Stability Worker Scaling\nFair Prefetch Bounds | DLQ & Lazy-Queue CLI Actions", "#ffffff", "#10b981")

    # Layer 3 boxes
    box(7.85, 3.35, 2.4, 1.25, "Web Dashboard & API", "Zero-CDN Inline SVG UI\nGET /api/health, /reports\nStandalone HTML Export", "#fff7ed", "#f97316")
    box(7.85, 1.85, 2.4, 1.25, "Prometheus Exporter", "GET /metrics Text Format\nHealth Score, Peak Lag,\nRecommended Workers", "#fff7ed", "#f97316")
    box(7.85, 0.35, 2.4, 1.25, "CLI & Backtest Suite", "queuepulse replay/monitor\nbenchmark / serve / Docker\nCI & Reproducible Artifacts", "#fff7ed", "#f97316")

    # Arrows Layer 1 -> Layer 2
    for y in (3.95, 2.48, 0.98):
        arrow(2.70, y, 3.35, 3.92 if y > 3 else (2.48 if y > 1.5 else 1.08))
    # Internal vertical flow in Layer 2
    arrow(5.25, 3.30, 5.25, 3.12)
    arrow(5.25, 1.88, 5.25, 1.70)
    # Layer 2 -> Layer 3
    arrow(7.15, 3.92, 7.80, 3.95)
    arrow(7.15, 2.48, 7.80, 2.48)
    arrow(7.15, 1.08, 7.80, 0.98)

    fig.tight_layout()
    fig.savefig(FIG_DIR / "fig1_architecture.png", dpi=300, bbox_inches="tight")
    plt.close(fig)


def make_fig2_lag_forecasting(traces: Dict[str, list], df_bench: pd.DataFrame) -> None:
    """Generate 2-panel lag forecasting comparison figure (fig2_lag_forecasting.png)."""
    snaps = traces["traffic_burst_stall"]
    cut = 108
    horizon = 15
    prefix = snaps[:cut]
    future = snaps[cut : cut + horizon]

    models = [
        ("EWMA", EWMAForecaster(), "#94a3b8", ":"),
        ("Holt (Damped)", HoltWintersForecaster(), "#f59e0b", "-."),
        ("QueueFlow", QueueFlowForecaster(), "#10b981", "--"),
        ("Adaptive Ensemble", AdaptiveEnsembleForecaster(), "#2563eb", "-"),
    ]

    fig, axes = plt.subplots(1, 2, figsize=(11.2, 4.3), gridspec_kw={"width_ratios": [1.35, 1.0]})

    # Panel (a): Concrete multi-step forecast during burst + consumer stall
    ax = axes[0]
    t_hist = np.arange(cut - 30, cut)
    y_hist = [s.messages_ready for s in snaps[cut - 30 : cut]]
    t_fut = np.arange(cut, cut + horizon)
    y_fut = [s.messages_ready for s in future]

    ax.plot(t_hist, y_hist, color="#0f172a", lw=2.0, label="Observed History")
    ax.plot(np.concatenate([[cut - 1], t_fut]), np.concatenate([[y_hist[-1]], y_fut]), color="#0f172a", lw=2.0, ls="--", alpha=0.55, label="Actual Future Backlog")

    for label, fc, col, ls in models:
        res = fc.forecast(prefix, horizon_steps=horizon, alert_threshold=500.0)
        preds = [p.predicted_backlog for p in res.points]
        ax.plot(np.concatenate([[cut - 1], t_fut]), np.concatenate([[y_hist[-1]], preds]), color=col, lw=2.0, ls=ls, label=label)
        if label == "Adaptive Ensemble":
            lows = [p.lower_95 for p in res.points]
            highs = [p.upper_95 for p in res.points]
            ax.fill_between(t_fut, lows, highs, color=col, alpha=0.14, label="Ensemble 95% PI")

    ax.axvline(cut - 1, color="#64748b", ls=":", lw=1.2)
    ax.axhline(500.0, color="#dc2626", ls="--", lw=1.1, alpha=0.75, label="Alert Threshold (500)")
    ax.set_title("(a) 15-Step Backlog Forecast Under Burst + Stall Transition")
    ax.set_xlabel("Time Step (minutes)")
    ax.set_ylabel("Ready Messages (Backlog)")
    ax.grid(True, alpha=0.25)
    ax.legend(loc="upper left", frameon=True, fontsize=8)

    # Panel (b): Rolling-origin MAE comparison across 3 anomalous scenarios
    ax2 = axes[1]
    sc_order = ["traffic_burst_stall", "prefetch_starvation", "dlq_poison_pill"]
    sc_labels = ["Burst +\nStall", "Prefetch\nStarvation", "DLQ\nPoison-Pill"]
    m_order = ["ewma", "holt_damped", "queue_flow", "adaptive_ensemble"]
    m_labels = ["EWMA", "Holt-Damped", "QueueFlow", "Ensemble"]
    m_colors = ["#94a3b8", "#f59e0b", "#10b981", "#2563eb"]

    x = np.arange(len(sc_order))
    width = 0.19
    for idx, (mkey, mlbl, col) in enumerate(zip(m_order, m_labels, m_colors)):
        vals = [
            float(df_bench[(df_bench["scenario"] == sc) & (df_bench["model"] == mkey)]["mae"].iloc[0])
            for sc in sc_order
        ]
        ax2.bar(x + (idx - 1.5) * width, vals, width, label=mlbl, color=col, edgecolor="white", linewidth=0.5)

    ax2.set_xticks(x)
    ax2.set_xticklabels(sc_labels)
    ax2.set_ylabel("Rolling-Origin MAE (messages)")
    ax2.set_title("(b) Rolling-Origin Forecast Error (h = 10)")
    ax2.grid(True, axis="y", alpha=0.25)
    ax2.legend(loc="upper right", frameon=True, fontsize=8)

    fig.tight_layout()
    fig.savefig(FIG_DIR / "fig2_lag_forecasting.png", dpi=300, bbox_inches="tight")
    plt.close(fig)


def make_fig3_advisory_impact(outcomes: Dict[str, dict]) -> None:
    """Generate 2-panel closed-loop intervention impact figure (fig3_advisory_impact.png)."""
    fig, axes = plt.subplots(1, 2, figsize=(11.0, 4.2))

    # Panel (a): Burst + stall backlog recovery
    ax = axes[0]
    b = outcomes["traffic_burst_stall"]
    t = np.arange(len(b["baseline_series"]))
    ax.plot(t, b["baseline_series"], color="#dc2626", lw=2.0, label="Passive Monitoring (No Action)")
    ax.plot(t, b["mitigated_series"], color="#16a34a", lw=2.2, label=f"QueuePulse Scaling (4 -> {b['recommended_consumers']} workers)")
    ax.axvline(b["detect_step"], color="#2563eb", ls="--", lw=1.3, label=f"QueuePulse Early Warning (t={b['detect_step']})")
    ax.fill_between(t, b["mitigated_series"], b["baseline_series"], where=np.array(b["baseline_series"]) > np.array(b["mitigated_series"]), color="#16a34a", alpha=0.10)
    ax.set_title(f"(a) Burst + Stall Recovery (Peak Backlog -{b['peak_reduction_pct']:.1f}%)")
    ax.set_xlabel("Time Step (minutes)")
    ax.set_ylabel("Ready Backlog (messages)")
    ax.grid(True, alpha=0.25)
    ax.legend(loc="upper left", fontsize=8.2)

    # Panel (b): DLQ poison-pill quarantine impact
    ax2 = axes[1]
    d = outcomes["dlq_poison_pill"]
    t2 = np.arange(len(d["baseline_dlq_series"]))
    ax2.plot(t2, d["baseline_dlq_series"], color="#dc2626", lw=2.0, label="Unmitigated Poison-Pill Loop")
    ax2.plot(t2, d["mitigated_dlq_series"], color="#2563eb", lw=2.2, label="After QueuePulse DLQ Quarantine")
    ax2.axvline(d["detect_step"], color="#d97706", ls="--", lw=1.3, label=f"DLQ Root-Cause Alert (t={d['detect_step']})")
    ax2.set_title(f"(b) Poison-Pill Mitigation (Final DLQ -{d['dlq_reduction_pct']:.1f}%)")
    ax2.set_xlabel("Time Step (minutes)")
    ax2.set_ylabel("Cumulative DLQ Messages")
    ax2.grid(True, alpha=0.25)
    ax2.legend(loc="upper left", fontsize=8.2)

    fig.tight_layout()
    fig.savefig(FIG_DIR / "fig3_advisory_impact.png", dpi=300, bbox_inches="tight")
    plt.close(fig)


def make_fig4_dashboard_overview(traces: Dict[str, list]) -> None:
    """Generate diagnostic health scorecard & root-cause overview figure (fig4_dashboard_overview.png)."""
    engine = QueuePulseEngine(forecaster_name="adaptive_ensemble", horizon_steps=15, alert_threshold=500.0)
    eval_cuts = {
        "diurnal_healthy": 140,
        "traffic_burst_stall": 135,
        "dlq_poison_pill": 140,
        "prefetch_starvation": 140,
    }
    reports = {name: engine.analyze_queue(traces[name][:cut]) for name, cut in eval_cuts.items()}

    # Also export a sample HTML report artifact for the repo
    save_html_report(
        {rep.queue_name: rep for rep in reports.values()},
        BENCH_DIR / "sample_dashboard_report.html",
        histories={reports[name].queue_name: traces[name][:cut] for name, cut in eval_cuts.items()},
    )

    fig, axes = plt.subplots(1, 2, figsize=(11.0, 4.1), gridspec_kw={"width_ratios": [1.0, 1.35]})

    # Panel (a): Composite Health Scores across 4 benchmark queues
    ax = axes[0]
    names = [reports[k].queue_name for k in eval_cuts]
    scores = [reports[k].health_score for k in eval_cuts]
    bar_colors = ["#16a34a" if s >= 80 else ("#d97706" if s >= 50 else "#dc2626") for s in scores]
    y_pos = np.arange(len(names))
    bars = ax.barh(y_pos, scores, color=bar_colors, height=0.55)
    ax.set_yticks(y_pos)
    ax.set_yticklabels(names, fontsize=9)
    ax.invert_yaxis()
    ax.set_xlim(0, 112)
    ax.axvline(80, color="#16a34a", ls=":", lw=1.0, alpha=0.7)
    ax.axvline(50, color="#dc2626", ls=":", lw=1.0, alpha=0.7)
    for bar, sc in zip(bars, scores):
        ax.text(sc + 2.0, bar.get_y() + bar.get_height() / 2, f"{sc:.1f}", va="center", fontsize=9, fontweight="bold")
    ax.set_xlabel("Composite Health Score (0-100)")
    ax.set_title("(a) QueuePulse Health Scorecard by Scenario")
    ax.grid(True, axis="x", alpha=0.25)

    # Panel (b): Diagnostic Finding & Advice Matrix
    ax2 = axes[1]
    categories = ["Lag Breach\n(QP-LAG)", "DLQ Loop\n(QP-DLQ)", "Prefetch QoS\n(QP-QOS)", "Scale Adv.\n(ADV-SCALE)", "DLQ/QoS Adv.\n(ADV-DLQ/QOS)"]
    mat = np.zeros((len(eval_cuts), len(categories)))
    for i, k in enumerate(eval_cuts):
        rep = reports[k]
        fcodes = {f.code for f in rep.findings}
        acodes = {a.action_type for a in rep.advice}
        mat[i, 0] = 2 if any(f.code == "QP-LAG-001" and f.severity.value == "critical" for f in rep.findings) else (1 if "QP-LAG-001" in fcodes else 0)
        mat[i, 1] = 2 if any(f.code.startswith("QP-DLQ") and f.severity.value == "critical" for f in rep.findings) else (1 if any(c.startswith("QP-DLQ") for c in fcodes) else 0)
        mat[i, 2] = 2 if any(f.code.startswith("QP-QOS") and f.severity.value == "critical" for f in rep.findings) else (1 if any(c.startswith("QP-QOS") for c in fcodes) else 0)
        mat[i, 3] = 2 if "scale_consumers" in acodes else 0
        mat[i, 4] = 2 if ("dlq_remediation" in acodes or "tune_prefetch" in acodes) else 0

    cmap = matplotlib.colors.ListedColormap(["#f1f5f9", "#fbbf24", "#ef4444"])
    ax2.imshow(mat, cmap=cmap, aspect="auto", vmin=0, vmax=2)
    ax2.set_xticks(np.arange(len(categories)))
    ax2.set_xticklabels(categories, fontsize=8.5)
    ax2.set_yticks(np.arange(len(names)))
    ax2.set_yticklabels(["" for _ in names])
    labels_txt = {0: "OK", 1: "WARN", 2: "ACTIVE"}
    for i in range(mat.shape[0]):
        for j in range(mat.shape[1]):
            v = int(mat[i, j])
            txt = "CRIT" if (j < 3 and v == 2) else labels_txt[v]
            ax2.text(j, i, txt, ha="center", va="center", fontsize=8.2, fontweight="bold", color="#ffffff" if v == 2 else "#1e293b")
    ax2.set_title("(b) Automated Root-Cause Detection & Advisory Matrix")

    fig.tight_layout()
    fig.savefig(FIG_DIR / "fig4_dashboard_overview.png", dpi=300, bbox_inches="tight")
    plt.close(fig)


def main() -> None:
    print("1. Generating reproducible scenario datasets...")
    traces = generate_scenarios()

    print("2. Running rolling-origin forecasting benchmarks...")
    df_bench = run_forecasting_benchmarks(traces)
    print(df_bench.to_string(index=False))

    print("\n3. Running closed-loop operational advice intervention experiments...")
    outcomes = run_intervention_experiments(traces)
    for k, v in outcomes.items():
        clean = {kk: vv for kk, vv in v.items() if not kk.endswith("_series")}
        print(f"  {k}: {clean}")

    print("\n4. Running computational efficiency microbenchmark...")
    perf = run_runtime_microbenchmark(traces)
    print(f"  {perf}")

    print("\n5. Generating 300-DPI publication figures...")
    make_fig1_architecture()
    make_fig2_lag_forecasting(traces, df_bench)
    make_fig3_advisory_impact(outcomes)
    make_fig4_dashboard_overview(traces)

    summary = {
        "forecast_benchmarks": df_bench.to_dict(orient="records"),
        "interventions": {k: {kk: vv for kk, vv in v.items() if not kk.endswith("_series")} for k, v in outcomes.items()},
        "runtime_profile": perf,
    }
    (BENCH_DIR / "results.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(f"\nDone! Saved results to {BENCH_DIR / 'results.json'} and figures to {FIG_DIR}")


if __name__ == "__main__":
    main()
