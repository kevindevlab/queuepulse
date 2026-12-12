"""Rolling-origin backtesting harness for queue backlog forecasting benchmarks."""

from __future__ import annotations

from dataclasses import dataclass
from time import perf_counter
from typing import Dict, List

import numpy as np

from queuepulse.forecasting.base import BaseForecaster
from queuepulse.models import QueueSnapshot


@dataclass(frozen=True)
class BacktestMetrics:
    """Summary accuracy, uncertainty calibration, and runtime metrics for a forecaster."""

    model_name: str
    scenario_name: str
    horizon_steps: int
    n_origins: int
    mae: float
    rmse: float
    smape: float
    pi95_coverage: float
    alert_precision: float
    alert_recall: float
    alert_f1: float
    avg_runtime_ms: float


class RollingBacktester:
    """Evaluate forecasters via leak-free rolling-origin cross-validation."""

    def __init__(
        self,
        horizon_steps: int = 10,
        min_train_steps: int = 30,
        stride: int = 3,
        alert_threshold: float = 500.0,
    ) -> None:
        self.horizon_steps = horizon_steps
        self.min_train_steps = min_train_steps
        self.stride = stride
        self.alert_threshold = alert_threshold

    def evaluate(
        self,
        forecaster: BaseForecaster,
        history: List[QueueSnapshot],
        scenario_name: str = "custom",
    ) -> BacktestMetrics:
        n = len(history)
        if n <= self.min_train_steps + self.horizon_steps:
            raise ValueError(
                f"History length ({n}) must exceed min_train_steps + horizon_steps "
                f"({self.min_train_steps + self.horizon_steps})."
            )

        abs_errs: List[float] = []
        sq_errs: List[float] = []
        smapes: List[float] = []
        covered: List[int] = []
        runtimes_ms: List[float] = []

        tp = fp = fn = 0
        origins = list(range(self.min_train_steps, n - self.horizon_steps + 1, self.stride))

        for cut in origins:
            train_slice = history[:cut]
            test_slice = history[cut : cut + self.horizon_steps]

            t0 = perf_counter()
            fc = forecaster.forecast(
                train_slice,
                horizon_steps=self.horizon_steps,
                alert_threshold=self.alert_threshold,
            )
            runtimes_ms.append((perf_counter() - t0) * 1000.0)

            actuals = np.array([float(s.messages_ready) for s in test_slice], dtype=float)
            preds = np.array([p.predicted_backlog for p in fc.points], dtype=float)
            lows = np.array([p.lower_95 for p in fc.points], dtype=float)
            highs = np.array([p.upper_95 for p in fc.points], dtype=float)

            diff = actuals - preds
            abs_errs.extend(np.abs(diff).tolist())
            sq_errs.extend((diff**2).tolist())
            denom = np.abs(actuals) + np.abs(preds) + 1.0
            smapes.extend((200.0 * np.abs(diff) / denom).tolist())
            covered.extend(((actuals >= lows) & (actuals <= highs)).astype(int).tolist())

            actual_breach = bool(np.any(actuals >= self.alert_threshold))
            pred_breach = fc.threshold_breach_step is not None
            if pred_breach and actual_breach:
                tp += 1
            elif pred_breach and not actual_breach:
                fp += 1
            elif not pred_breach and actual_breach:
                fn += 1

        prec = tp / (tp + fp) if (tp + fp) > 0 else 1.0
        rec = tp / (tp + fn) if (tp + fn) > 0 else 1.0
        f1 = (2 * prec * rec / (prec + rec)) if (prec + rec) > 0 else 0.0

        return BacktestMetrics(
            model_name=forecaster.name,
            scenario_name=scenario_name,
            horizon_steps=self.horizon_steps,
            n_origins=len(origins),
            mae=round(float(np.mean(abs_errs)), 2),
            rmse=round(float(np.sqrt(np.mean(sq_errs))), 2),
            smape=round(float(np.mean(smapes)), 2),
            pi95_coverage=round(float(np.mean(covered)), 4),
            alert_precision=round(prec, 4),
            alert_recall=round(rec, 4),
            alert_f1=round(f1, 4),
            avg_runtime_ms=round(float(np.mean(runtimes_ms)), 3),
        )

    def compare(
        self,
        forecasters: List[BaseForecaster],
        history: List[QueueSnapshot],
        scenario_name: str = "custom",
    ) -> Dict[str, BacktestMetrics]:
        """Run identical rolling-origin evaluation across multiple forecasters."""
        return {fc.name: self.evaluate(fc, history, scenario_name=scenario_name) for fc in forecasters}
