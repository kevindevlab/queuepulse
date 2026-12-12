"""Tests for backlog forecasting models and rolling-origin backtester."""

import pytest

from queuepulse.collectors.simulator import PRESET_SCENARIOS, WorkloadSimulator
from queuepulse.forecasting.evaluator import RollingBacktester
from queuepulse.forecasting.models import (
    AdaptiveEnsembleForecaster,
    EWMAForecaster,
    HoltWintersForecaster,
    QueueFlowForecaster,
    get_forecaster,
)


@pytest.mark.parametrize("name", ["ewma", "holt_damped", "queue_flow", "adaptive_ensemble"])
def test_forecaster_outputs_valid_horizon_and_intervals(name):
    snaps = WorkloadSimulator(PRESET_SCENARIOS["traffic_burst_stall"]).simulate()[:115]
    fc = get_forecaster(name)
    res = fc.forecast(snaps, horizon_steps=12, alert_threshold=500.0)

    assert res.queue_name == "celery.ml_inference"
    assert res.horizon_steps == 12
    assert len(res.points) == 12
    assert res.step_seconds == 60
    for pt in res.points:
        assert 0.0 <= pt.lower_95 <= pt.predicted_backlog <= pt.upper_95


def test_queue_flow_outperforms_ewma_on_burst_stall():
    snaps = WorkloadSimulator(PRESET_SCENARIOS["traffic_burst_stall"]).simulate()
    bt = RollingBacktester(horizon_steps=10, min_train_steps=40, stride=5, alert_threshold=500.0)
    results = bt.compare(
        [EWMAForecaster(), HoltWintersForecaster(), QueueFlowForecaster(), AdaptiveEnsembleForecaster()],
        snaps,
        scenario_name="traffic_burst_stall",
    )
    assert results["queue_flow"].mae < results["ewma"].mae
    assert results["adaptive_ensemble"].mae < results["ewma"].mae
    assert results["adaptive_ensemble"].n_positive_origins > 0
    assert results["adaptive_ensemble"].alert_f1 is not None
    assert results["adaptive_ensemble"].alert_f1 >= 0.85


def test_zero_breach_scenarios_report_undefined_f1_and_zero_fp_for_ensemble():
    bt = RollingBacktester(horizon_steps=10, min_train_steps=35, stride=3, alert_threshold=500.0)
    for scenario in ("diurnal_healthy", "dlq_poison_pill"):
        snaps = WorkloadSimulator(PRESET_SCENARIOS[scenario]).simulate()
        m = bt.evaluate(AdaptiveEnsembleForecaster(), snaps, scenario_name=scenario)
        assert m.n_positive_origins == 0
        assert m.alert_f1 is None
        assert m.alert_recall is None
        assert m.alert_fp == 0


def test_ensemble_weights_sum_to_one():
    snaps = WorkloadSimulator(PRESET_SCENARIOS["diurnal_healthy"]).simulate()[:80]
    res = AdaptiveEnsembleForecaster().forecast(snaps, horizon_steps=10)
    assert res.weights
    assert sum(res.weights.values()) == pytest.approx(1.0, abs=1e-3)


def test_invalid_forecaster_raises():
    with pytest.raises(ValueError):
        get_forecaster("nonexistent_model")


def test_empty_history_raises():
    with pytest.raises(ValueError):
        QueueFlowForecaster().forecast([])
