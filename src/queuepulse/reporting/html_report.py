"""Self-contained zero-CDN HTML diagnostic dashboard and report renderer with inline SVG charts."""

from __future__ import annotations

import html
from pathlib import Path
from typing import Dict, List, Optional, Union

from queuepulse.models import HealthReport, HealthStatus, QueueSnapshot, Severity


def _svg_forecast_chart(
    history: Optional[List[QueueSnapshot]],
    report: HealthReport,
    width: int = 760,
    height: int = 240,
) -> str:
    """Render an inline SVG chart combining recent backlog history and multi-step forecast + 95% PI."""
    pad_l, pad_r, pad_t, pad_b = 58, 20, 18, 34
    plot_w = width - pad_l - pad_r
    plot_h = height - pad_t - pad_b

    hist_vals = [float(s.messages_ready) for s in (history[-40:] if history else [report.latest_snapshot])]
    fc_pts = report.forecast.points
    fc_vals = [p.predicted_backlog for p in fc_pts]
    fc_low = [p.lower_95 for p in fc_pts]
    fc_high = [p.upper_95 for p in fc_pts]

    n_hist = len(hist_vals)
    n_tot = max(2, n_hist + len(fc_vals))
    y_max = max(100.0, max(hist_vals + fc_high + [500.0]) * 1.12)

    def sx(idx: float) -> float:
        return pad_l + (idx / (n_tot - 1)) * plot_w

    def sy(val: float) -> float:
        return pad_t + plot_h - (min(max(val, 0.0), y_max) / y_max) * plot_h

    # Grid lines
    grid_lines = []
    for k in range(5):
        yv = y_max * k / 4.0
        yy = sy(yv)
        grid_lines.append(
            f'<line x1="{pad_l}" y1="{yy:.1f}" x2="{width - pad_r}" y2="{yy:.1f}" '
            f'stroke="#e2e8f0" stroke-dasharray="3,3" />'
            f'<text x="{pad_l - 8}" y="{yy + 4:.1f}" text-anchor="end" font-size="11" fill="#64748b">{int(yv)}</text>'
        )

    # Historical polyline
    hist_coords = " ".join(f"{sx(i):.1f},{sy(v):.1f}" for i, v in enumerate(hist_vals))

    # Confidence polygon & forecast polyline anchored at last observed point
    anchor_x = sx(n_hist - 1)
    anchor_y = sy(hist_vals[-1])
    upper_pts = [(anchor_x, anchor_y)] + [(sx(n_hist + i), sy(v)) for i, v in enumerate(fc_high)]
    lower_pts = [(sx(n_hist + i), sy(v)) for i, v in reversed(list(enumerate(fc_low)))] + [(anchor_x, anchor_y)]
    poly_coords = " ".join(f"{x:.1f},{y:.1f}" for x, y in (upper_pts + lower_pts))
    fc_coords = f"{anchor_x:.1f},{anchor_y:.1f} " + " ".join(
        f"{sx(n_hist + i):.1f},{sy(v):.1f}" for i, v in enumerate(fc_vals)
    )

    # Now divider line
    divider = (
        f'<line x1="{anchor_x:.1f}" y1="{pad_t}" x2="{anchor_x:.1f}" y2="{pad_t + plot_h}" '
        f'stroke="#94a3b8" stroke-dasharray="4,3" />'
        f'<text x="{anchor_x + 4:.1f}" y="{pad_t + 12}" font-size="10" fill="#475569">Forecast Horizon</text>'
    )

    return (
        f'<svg viewBox="0 0 {width} {height}" width="100%" height="{height}" xmlns="http://www.w3.org/2000/svg">'
        f'<rect x="0" y="0" width="{width}" height="{height}" rx="8" fill="#ffffff" />'
        + "".join(grid_lines)
        + divider
        + f'<polygon points="{poly_coords}" fill="#3b82f6" fill-opacity="0.16" />'
        + f'<polyline points="{hist_coords}" fill="none" stroke="#0f172a" stroke-width="2.2" />'
        + f'<polyline points="{fc_coords}" fill="none" stroke="#2563eb" stroke-width="2.4" stroke-dasharray="6,4" />'
        + f'<text x="{pad_l}" y="{height - 8}" font-size="11" fill="#475569">Historical Backlog (solid) vs. {html.escape(report.forecast.model_name)} Forecast + 95% PI (dashed)</text>'
        + "</svg>"
    )


def _status_color(status: HealthStatus) -> str:
    return {
        HealthStatus.HEALTHY: "#16a34a",
        HealthStatus.DEGRADED: "#d97706",
        HealthStatus.CRITICAL: "#dc2626",
    }[status]


def _sev_badge(sev: Severity) -> str:
    colors = {
        Severity.INFO: ("#e0f2fe", "#0369a1"),
        Severity.WARNING: ("#fef3c7", "#b45309"),
        Severity.CRITICAL: ("#fee2e2", "#b91c1c"),
    }
    bg, fg = colors[sev]
    return (
        f'<span style="background:{bg};color:{fg};padding:2px 8px;border-radius:999px;'
        f'font-size:11px;font-weight:600;text-transform:uppercase;">{sev.value}</span>'
    )


def render_html_report(
    reports: Dict[str, HealthReport],
    histories: Optional[Dict[str, List[QueueSnapshot]]] = None,
    title: str = "QueuePulse Diagnostic & Lag Forecasting Report",
) -> str:
    """Render a standalone HTML report for one or more monitored queues."""
    cards_html = []
    for qname, rep in reports.items():
        snap = rep.latest_snapshot
        color = _status_color(rep.status)
        hist = histories.get(qname) if histories else None
        svg = _svg_forecast_chart(hist, rep)

        findings_rows = []
        for f in rep.findings:
            findings_rows.append(
                f"<tr><td><code>{html.escape(f.code)}</code></td>"
                f"<td>{_sev_badge(f.severity)}</td>"
                f"<td><strong>{html.escape(f.title)}</strong><br><small>{html.escape(f.evidence)}</small></td>"
                f"<td>{html.escape(f.root_cause)}</td></tr>"
            )
        if not findings_rows:
            findings_rows.append('<tr><td colspan="4" style="color:#16a34a;">No active anomalies detected.</td></tr>')

        advice_blocks = []
        for adv in rep.advice:
            cmds_html = "".join(
                f"<pre style='background:#0f172a;color:#e2e8f0;padding:8px 10px;border-radius:6px;overflow-x:auto;font-size:12px;'>"
                f"{html.escape(cmd)}</pre>"
                for cmd in adv.cli_commands
            )
            advice_blocks.append(
                f"<div style='border:1px solid #e2e8f0;border-left:4px solid {color};border-radius:8px;padding:12px 14px;margin-bottom:10px;'>"
                f"<div style='display:flex;justify-content:space-between;align-items:center;'>"
                f"<strong>P{adv.priority} · {html.escape(adv.summary)}</strong>{_sev_badge(adv.severity)}</div>"
                f"<p style='margin:6px 0;font-size:13px;color:#334155;'>{html.escape(adv.rationale)}</p>"
                f"<p style='margin:4px 0;font-size:12px;color:#0f766e;'><strong>Expected impact:</strong> {html.escape(adv.expected_impact)}</p>"
                f"{cmds_html}</div>"
            )

        cards_html.append(
            f"""
            <section style="background:#fff;border:1px solid #e2e8f0;border-radius:12px;padding:20px;margin-bottom:22px;box-shadow:0 1px 3px rgba(0,0,0,0.05);">
              <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:12px;border-bottom:1px solid #f1f5f9;padding-bottom:12px;">
                <div>
                  <h2 style="margin:0;font-size:20px;color:#0f172a;">Queue: <code>{html.escape(qname)}</code></h2>
                  <div style="font-size:12px;color:#64748b;margin-top:4px;">
                    vhost: {html.escape(rep.vhost)} | Forecaster: {html.escape(rep.forecast.model_name)} | Generated: {rep.generated_at.strftime('%Y-%m-%d %H:%M:%S UTC')}
                  </div>
                </div>
                <div style="text-align:right;">
                  <div style="font-size:28px;font-weight:700;color:{color};">{rep.health_score:.1f} / 100</div>
                  <div style="font-size:12px;font-weight:600;color:{color};text-transform:uppercase;">{rep.status.value}</div>
                </div>
              </div>

              <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:10px;margin:16px 0;">
                <div class="kpi"><span>Ready Backlog</span><strong>{snap.messages_ready:,}</strong></div>
                <div class="kpi"><span>Forecast Peak</span><strong>{rep.forecast.peak_predicted_backlog:,.0f}</strong></div>
                <div class="kpi"><span>Publish / Ack</span><strong>{snap.publish_rate:.1f} / {snap.ack_rate:.1f}/s</strong></div>
                <div class="kpi"><span>Consumers / QoS</span><strong>{snap.consumers} / {snap.prefetch_count}</strong></div>
                <div class="kpi"><span>Unacked</span><strong>{snap.messages_unacked:,}</strong></div>
                <div class="kpi"><span>DLQ Messages</span><strong>{snap.dlq_messages:,}</strong></div>
              </div>

              <div style="margin:14px 0;">{svg}</div>

              <h3 style="margin:16px 0 8px;font-size:15px;color:#0f172a;">Diagnostic & DLQ Root-Cause Findings</h3>
              <table style="width:100%;border-collapse:collapse;font-size:13px;">
                <thead><tr style="background:#f8fafc;text-align:left;">
                  <th style="padding:8px;">Code</th><th style="padding:8px;">Severity</th>
                  <th style="padding:8px;">Finding & Evidence</th><th style="padding:8px;">Root Cause</th>
                </tr></thead>
                <tbody>{''.join(findings_rows)}</tbody>
              </table>

              <h3 style="margin:18px 0 8px;font-size:15px;color:#0f172a;">Actionable Operational Advice</h3>
              {''.join(advice_blocks)}
            </section>
            """
        )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <title>{html.escape(title)}</title>
  <style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background:#f8fafc; color:#1e293b; margin:0; padding:24px; }}
    .container {{ max-width: 1040px; margin: 0 auto; }}
    .kpi {{ background:#f8fafc; border:1px solid #e2e8f0; border-radius:8px; padding:10px 12px; }}
    .kpi span {{ display:block; font-size:11px; color:#64748b; text-transform:uppercase; }}
    .kpi strong {{ display:block; font-size:18px; color:#0f172a; margin-top:4px; }}
    td, th {{ border-bottom:1px solid #e2e8f0; padding:8px; vertical-align:top; }}
  </style>
</head>
<body>
  <div class="container">
    <header style="margin-bottom:20px;">
      <h1 style="margin:0;font-size:24px;color:#0f172a;">{html.escape(title)}</h1>
      <p style="margin:4px 0 0;color:#64748b;font-size:13px;">QueuePulse v1.0.0 — Lightweight Backlog Forecasting, DLQ Diagnostics & Operational Advice for RabbitMQ/Celery</p>
    </header>
    {''.join(cards_html)}
  </div>
</body>
</html>"""


def save_html_report(
    reports: Dict[str, HealthReport],
    output_path: Union[str, Path],
    histories: Optional[Dict[str, List[QueueSnapshot]]] = None,
    title: str = "QueuePulse Diagnostic & Lag Forecasting Report",
) -> Path:
    """Write standalone HTML report to disk and return the saved path."""
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render_html_report(reports, histories=histories, title=title), encoding="utf-8")
    return out
