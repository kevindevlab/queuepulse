"""Statistical and queueing-informed backlog forecasters for RabbitMQ and Celery."""

from __future__ import annotations

from datetime import timedelta
from typing import Dict, List, Optional, Tuple

import numpy as np

from queuepulse.forecasting.base import BaseForecaster
from queuepulse.models import ForecastPoint, ForecastResult, QueueSnapshot


def _infer_step_seconds(history: List[QueueSnapshot]) -> int:
    if len(history) < 2:
        return 60
    diffs = [
        (history[i].timestamp - history[i - 1].timestamp).total_seconds()
        for i in range(1, len(history))
        if (history[i].timestamp - history[i - 1].timestamp).total_seconds() > 0
    ]
    if not diffs:
        return 60
    return max(1, int(round(float(np.median(diffs)))))


def _detect_breach(
    points: List[ForecastPoint],
    alert_threshold: Optional[float],
    step_seconds: int,
) -> Tuple[Optional[int], Optional[float]]:
    if alert_threshold is None:
        return None, None
    for pt in points:
        if pt.predicted_backlog >= alert_threshold:
            return pt.step, float(pt.step * step_seconds)
    return None, None


def _build_forecast_points(
    last_ts,
    step_seconds: int,
    preds: np.ndarray,
    sigma_step: float,
) -> List[ForecastPoint]:
    points: List[ForecastPoint] = []
    for idx, val in enumerate(preds, start=1):
        pred = max(0.0, float(val))
        # Uncertainty grows with sqrt(h) for random-walk-like backlog innovations
        half_width = 1.96 * sigma_step * np.sqrt(idx)
        points.append(
            ForecastPoint(
                step=idx,
                timestamp=last_ts + timedelta(seconds=idx * step_seconds),
                predicted_backlog=round(pred, 2),
                lower_95=round(max(0.0, pred - half_width), 2),
                upper_95=round(max(0.0, pred + half_width), 2),
            )
        )
    return points


class EWMAForecaster(BaseForecaster):
    """Exponentially Weighted Moving Average level forecaster (lightweight baseline)."""

    name = "ewma"

    def __init__(self, alpha: float = 0.45) -> None:
        if not 0.0 < alpha <= 1.0:
            raise ValueError("alpha must be in (0, 1].")
        self.alpha = alpha

    def forecast(
        self,
        history: List[QueueSnapshot],
        horizon_steps: int = 15,
        alert_threshold: Optional[float] = None,
    ) -> ForecastResult:
        if not history:
            raise ValueError("history must contain at least one QueueSnapshot.")

        y = np.array([float(s.messages_ready) for s in history], dtype=float)
        step_s = _infer_step_seconds(history)

        level = y[0]
        fitted = np.zeros_like(y)
        fitted[0] = level
        for i in range(1, len(y)):
            fitted[i] = level
            level = self.alpha * y[i] + (1.0 - self.alpha) * level

        residuals = y[1:] - fitted[1:] if len(y) > 1 else np.array([0.0])
        mae = float(np.mean(np.abs(residuals)))
        rmse = float(np.sqrt(np.mean(residuals**2)))
        sigma = max(rmse, 5.0)

        preds = np.full(horizon_steps, max(0.0, level), dtype=float)
        points = _build_forecast_points(history[-1].timestamp, step_s, preds, sigma)
        breach_step, breach_eta = _detect_breach(points, alert_threshold, step_s)

        return ForecastResult(
            queue_name=history[-1].queue_name,
            model_name=self.name,
            step_seconds=step_s,
            horizon_steps=horizon_steps,
            points=points,
            in_sample_mae=round(mae, 3),
            in_sample_rmse=round(rmse, 3),
            threshold_breach_step=breach_step,
            threshold_breach_eta_seconds=breach_eta,
        )


class HoltWintersForecaster(BaseForecaster):
    """Damped Holt linear-trend exponential smoothing forecaster with grid tuning."""

    name = "holt_damped"

    def __init__(self, phi: float = 0.92) -> None:
        self.phi = phi

    def _fit_params(self, y: np.ndarray) -> Tuple[float, float, float, float, float, float]:
        if len(y) < 4:
            level = float(y[-1])
            trend = float(y[-1] - y[0]) / max(1, len(y) - 1)
            return 0.5, 0.2, level, trend, 0.0, 10.0

        best = None
        for alpha in (0.25, 0.45, 0.65, 0.85):
            for beta in (0.05, 0.15, 0.30, 0.50):
                level = y[0]
                trend = y[1] - y[0]
                errs = []
                for i in range(1, len(y)):
                    pred = max(0.0, level + self.phi * trend)
                    errs.append(y[i] - pred)
                    prev_level = level
                    level = alpha * y[i] + (1.0 - alpha) * (level + self.phi * trend)
                    trend = beta * (level - prev_level) + (1.0 - beta) * self.phi * trend
                arr = np.array(errs, dtype=float)
                rmse = float(np.sqrt(np.mean(arr**2)))
                if best is None or rmse < best[5]:
                    mae = float(np.mean(np.abs(arr)))
                    best = (alpha, beta, level, trend, mae, rmse)
        assert best is not None
        return best

    def forecast(
        self,
        history: List[QueueSnapshot],
        horizon_steps: int = 15,
        alert_threshold: Optional[float] = None,
    ) -> ForecastResult:
        if not history:
            raise ValueError("history must contain at least one QueueSnapshot.")

        y = np.array([float(s.messages_ready) for s in history], dtype=float)
        step_s = _infer_step_seconds(history)
        _, _, level, trend, mae, rmse = self._fit_params(y)

        preds = np.zeros(horizon_steps, dtype=float)
        phi_sum = 0.0
        for h in range(1, horizon_steps + 1):
            phi_sum += self.phi**h
            preds[h - 1] = max(0.0, level + phi_sum * trend)

        sigma = max(rmse, 5.0)
        points = _build_forecast_points(history[-1].timestamp, step_s, preds, sigma)
        breach_step, breach_eta = _detect_breach(points, alert_threshold, step_s)

        return ForecastResult(
            queue_name=history[-1].queue_name,
            model_name=self.name,
            step_seconds=step_s,
            horizon_steps=horizon_steps,
            points=points,
            in_sample_mae=round(mae, 3),
            in_sample_rmse=round(rmse, 3),
            threshold_breach_step=breach_step,
            threshold_breach_eta_seconds=breach_eta,
        )


class QueueFlowForecaster(BaseForecaster):
    """Queueing-informed flow-balance forecaster using RabbitMQ ingress & ack rates.

    Models backlog evolution directly from smoothed publish rate ``lambda(t)``,
    acknowledgement rate ``mu(t)``, and dead-letter drain rate ``r_dlq(t)``:

        Q(t + h) = max(0, Q(t + h - 1) + dt * (lambda_hat - mu_hat - dlq_hat))

    incorporating EWMA rate smoothing with gentle rate-trend damping so that
    sudden bursts, consumer stalls, and recoveries are detected immediately from
    broker rate telemetry rather than waiting for backlog momentum to build.
    """

    name = "queue_flow"

    def __init__(self, rate_alpha: float = 0.50, rate_damping: float = 0.96) -> None:
        self.rate_alpha = rate_alpha
        self.rate_damping = rate_damping

    def _ewma_series(self, vals: np.ndarray) -> Tuple[np.ndarray, float, float]:
        level = float(vals[0])
        slope = 0.0
        out = np.zeros_like(vals)
        out[0] = level
        for i in range(1, len(vals)):
            out[i] = level
            prev = level
            level = self.rate_alpha * vals[i] + (1.0 - self.rate_alpha) * level
            slope = 0.25 * (level - prev) + 0.75 * slope
        return out, level, slope

    def forecast(
        self,
        history: List[QueueSnapshot],
        horizon_steps: int = 15,
        alert_threshold: Optional[float] = None,
    ) -> ForecastResult:
        if not history:
            raise ValueError("history must contain at least one QueueSnapshot.")

        step_s = _infer_step_seconds(history)
        y = np.array([float(s.messages_ready) for s in history], dtype=float)
        pub = np.array([float(s.publish_rate) for s in history], dtype=float)
        ack = np.array([float(s.ack_rate) for s in history], dtype=float)
        dlq = np.array([float(s.dlq_ingress_rate) for s in history], dtype=float)

        pub_fit, pub_lvl, pub_slope = self._ewma_series(pub)
        ack_fit, ack_lvl, ack_slope = self._ewma_series(ack)
        dlq_fit, dlq_lvl, _ = self._ewma_series(dlq)

        # Evaluate 1-step-ahead in-sample flow-balance residuals
        if len(y) > 1:
            one_step_preds = np.maximum(
                0.0, y[:-1] + step_s * (pub_fit[1:] - ack_fit[1:] - dlq_fit[1:])
            )
            residuals = y[1:] - one_step_preds
            mae = float(np.mean(np.abs(residuals)))
            rmse = float(np.sqrt(np.mean(residuals**2)))
        else:
            mae, rmse = 0.0, 10.0

        # Project backlog forward step by step using damped flow balance
        preds = np.zeros(horizon_steps, dtype=float)
        q_cur = float(y[-1])
        # Clamp rate slopes to prevent runaway divergence over longer horizons
        pub_slope_clamped = float(np.clip(pub_slope, -0.08 * max(1.0, pub_lvl), 0.08 * max(1.0, pub_lvl)))
        ack_slope_clamped = float(np.clip(ack_slope, -0.08 * max(1.0, ack_lvl), 0.08 * max(1.0, ack_lvl)))

        p_step = pub_lvl
        a_step = ack_lvl
        for h in range(1, horizon_steps + 1):
            decay = self.rate_damping**h
            p_step = max(0.0, pub_lvl + pub_slope_clamped * min(h, 4) * decay)
            a_step = max(0.0, ack_lvl + ack_slope_clamped * min(h, 4) * decay)
            net_rate = p_step - a_step - dlq_lvl
            q_cur = max(0.0, q_cur + step_s * net_rate)
            preds[h - 1] = q_cur

        sigma = max(rmse, 5.0)
        points = _build_forecast_points(history[-1].timestamp, step_s, preds, sigma)
        breach_step, breach_eta = _detect_breach(points, alert_threshold, step_s)

        return ForecastResult(
            queue_name=history[-1].queue_name,
            model_name=self.name,
            step_seconds=step_s,
            horizon_steps=horizon_steps,
            points=points,
            in_sample_mae=round(mae, 3),
            in_sample_rmse=round(rmse, 3),
            threshold_breach_step=breach_step,
            threshold_breach_eta_seconds=breach_eta,
        )


class AdaptiveEnsembleForecaster(BaseForecaster):
    """Inverse-RMSE adaptive ensemble combining QueueFlow and Damped Holt forecasters.

    Evaluates component forecasters over a recent validation slice and blends
    them via inverse-RMSE weights, yielding strong accuracy across both steady
    diurnal regimes and sudden traffic-burst / consumer-stall transitions.
    """

    name = "adaptive_ensemble"

    def __init__(self, validation_window: int = 12) -> None:
        self.validation_window = validation_window
        self.components: List[BaseForecaster] = [
            QueueFlowForecaster(),
            HoltWintersForecaster(),
            EWMAForecaster(),
        ]

    def _compute_weights(self, history: List[QueueSnapshot]) -> Dict[str, float]:
        n = len(history)
        if n < 16:
            return {"queue_flow": 0.60, "holt_damped": 0.30, "ewma": 0.10}

        val_h = min(5, max(2, n // 10))
        eval_starts = list(range(max(8, n - self.validation_window - val_h), n - val_h, 2))
        if not eval_starts:
            return {"queue_flow": 0.60, "holt_damped": 0.30, "ewma": 0.10}

        sq_errors: Dict[str, List[float]] = {c.name: [] for c in self.components}
        for cut in eval_starts:
            prefix = history[:cut]
            actual = np.array([float(s.messages_ready) for s in history[cut : cut + val_h]])
            for comp in self.components:
                fc = comp.forecast(prefix, horizon_steps=val_h)
                pred = np.array([p.predicted_backlog for p in fc.points])
                sq_errors[comp.name].extend(((actual - pred) ** 2).tolist())

        inv_scores: Dict[str, float] = {}
        for name, errs in sq_errors.items():
            rmse = float(np.sqrt(np.mean(errs))) if errs else 100.0
            inv_scores[name] = 1.0 / (rmse + 1.0) ** 1.5

        total = sum(inv_scores.values())
        return {k: round(v / total, 4) for k, v in inv_scores.items()}

    def forecast(
        self,
        history: List[QueueSnapshot],
        horizon_steps: int = 15,
        alert_threshold: Optional[float] = None,
    ) -> ForecastResult:
        if not history:
            raise ValueError("history must contain at least one QueueSnapshot.")

        step_s = _infer_step_seconds(history)
        weights = self._compute_weights(history)
        results = {c.name: c.forecast(history, horizon_steps=horizon_steps) for c in self.components}

        blended_preds = np.zeros(horizon_steps, dtype=float)
        blended_mae = 0.0
        blended_rmse = 0.0
        for name, w in weights.items():
            res = results[name]
            blended_preds += w * np.array([p.predicted_backlog for p in res.points])
            blended_mae += w * res.in_sample_mae
            blended_rmse += w * res.in_sample_rmse

        # Incorporate inter-model disagreement into interval uncertainty
        comp_matrix = np.vstack([[p.predicted_backlog for p in results[c.name].points] for c in self.components])
        inter_model_std = float(np.mean(np.std(comp_matrix, axis=0)))
        sigma = max(blended_rmse, 0.5 * inter_model_std, 5.0)

        points = _build_forecast_points(history[-1].timestamp, step_s, blended_preds, sigma)
        breach_step, breach_eta = _detect_breach(points, alert_threshold, step_s)

        return ForecastResult(
            queue_name=history[-1].queue_name,
            model_name=self.name,
            step_seconds=step_s,
            horizon_steps=horizon_steps,
            points=points,
            in_sample_mae=round(blended_mae, 3),
            in_sample_rmse=round(blended_rmse, 3),
            threshold_breach_step=breach_step,
            threshold_breach_eta_seconds=breach_eta,
            weights=weights,
        )


def get_forecaster(name: str) -> BaseForecaster:
    """Factory returning a forecaster instance by canonical string key."""
    key = name.strip().lower()
    mapping = {
        "ewma": EWMAForecaster,
        "holt": HoltWintersForecaster,
        "holt_damped": HoltWintersForecaster,
        "queue_flow": QueueFlowForecaster,
        "ensemble": AdaptiveEnsembleForecaster,
        "adaptive_ensemble": AdaptiveEnsembleForecaster,
    }
    if key not in mapping:
        raise ValueError(f"Unknown forecaster '{name}'. Choose from: {sorted(mapping.keys())}")
    return mapping[key]()
