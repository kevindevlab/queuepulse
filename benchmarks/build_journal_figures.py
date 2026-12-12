"""Build 1:1 native editable PowerPoint (.pptx) figures, export vector PDFs, and upgrade data charts.

Workflow:
1. Generates upgraded Elsevier/Nature-grade vector PDFs (+ 300-DPI PNG previews) for Figs 2-4.
2. Builds `paper/QueuePulse_Journal_Figures.pptx` with 100% native editable vector shapes:
   - Slide 1: 1:1 vector recreation of Fig. 1 (QueuePulse System Architecture & Data Flow Pipeline)
   - Slide 2: 1:1 vector recreation of Graphical Abstract (Problem -> Engine -> Closed-Loop Impact)
   - Slides 3-5: Unified deck copies of Figs 2-4 for convenient presentation/editing
3. Uses PowerPoint/WPS COM automation to export lossless vector PDFs for Slide 1 (`fig1_architecture.pdf`)
   and Slide 2 (`graphical_abstract.pdf`), plus high-res PNG previews for visual QA.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Dict, List, Tuple

import matplotlib
matplotlib.use("Agg")
import matplotlib.colors as mcolors
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
import PyPDF2
import win32com.client
from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.enum.dml import MSO_LINE_DASH_STYLE
from pptx.enum.shapes import MSO_CONNECTOR, MSO_SHAPE
from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
from pptx.oxml.ns import qn
from pptx.oxml.xmlchemy import OxmlElement
from pptx.util import Inches, Pt

from queuepulse.collectors.replay import ReplayCollector
from queuepulse.collectors.simulator import PRESET_SCENARIOS, WorkloadSimulator
from queuepulse.forecasting.models import (
    AdaptiveEnsembleForecaster,
    EWMAForecaster,
    HoltWintersForecaster,
    QueueFlowForecaster,
)
from queuepulse.reporting.engine import QueuePulseEngine

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data" / "scenarios"
BENCH_DIR = ROOT / "benchmarks"
PAPER_DIR = ROOT / "paper"
FIG_DIR = PAPER_DIR / "figures"
PREVIEW_DIR = BENCH_DIR / "figure_previews"

# Unified Elsevier / Nature muted scientific palette
NAVY = RGBColor(0x1E, 0x3A, 0x8A)
BLUE = RGBColor(0x25, 0x63, 0xEB)
BLUE_LIGHT = RGBColor(0xEF, 0xF6, 0xFF)
BLUE_BORDER = RGBColor(0x3B, 0x82, 0xF6)
TEAL = RGBColor(0x0D, 0x94, 0x88)
TEAL_DARK = RGBColor(0x0E, 0x74, 0x90)
CYAN_DARK = RGBColor(0x15, 0x5E, 0x75)
MINT_LIGHT = RGBColor(0xF0, 0xFD, 0xF4)
TEAL_TINT = RGBColor(0xF0, 0xFD, 0xFA)
ORANGE = RGBColor(0xEA, 0x58, 0x0C)
ORANGE_LIGHT = RGBColor(0xFF, 0xF7, 0xED)
RED = RGBColor(0xDC, 0x26, 0x26)
RED_DARK = RGBColor(0xB9, 0x1C, 0x1C)
RED_LIGHT = RGBColor(0xFE, 0xE2, 0xE2)
GREEN = RGBColor(0x16, 0xA3, 0x4A)
GREEN_DARK = RGBColor(0x15, 0x80, 0x3D)
SLATE_900 = RGBColor(0x0F, 0x17, 0x2A)
SLATE_700 = RGBColor(0x33, 0x41, 0x55)
SLATE_600 = RGBColor(0x47, 0x55, 0x69)
SLATE_500 = RGBColor(0x64, 0x74, 0x8B)
SLATE_300 = RGBColor(0xCB, 0xD5, 0xE1)
SLATE_200 = RGBColor(0xE2, 0xE8, 0xF0)
SLATE_100 = RGBColor(0xF8, 0xFA, 0xFC)
WHITE = RGBColor(0xFF, 0xFF, 0xFF)

FONT_FAMILY = "Segoe UI"


# ---------------------------------------------------------------------------
# PPTX Helper Primitives
# ---------------------------------------------------------------------------
def _set_arrow_end(connector, head: bool = True, tail: bool = False) -> None:
    ln = connector.line._get_or_add_ln()
    if head:
        el = OxmlElement("a:tailEnd")
        el.set("type", "triangle")
        el.set("w", "med")
        el.set("len", "med")
        ln.append(el)
    if tail:
        el = OxmlElement("a:headEnd")
        el.set("type", "triangle")
        el.set("w", "med")
        el.set("len", "med")
        ln.append(el)


def _set_round_radius(shape, adj: float) -> None:
    if len(shape.adjustments) > 0:
        shape.adjustments[0] = adj


def _add_round_rect(
    slide,
    x: float,
    y: float,
    w: float,
    h: float,
    fill: RGBColor,
    border: RGBColor | None = None,
    border_pt: float = 1.25,
    radius: float = 0.08,
    dashed: bool = False,
):
    shp = slide.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE, Inches(x), Inches(y), Inches(w), Inches(h))
    _set_round_radius(shp, radius)
    shp.fill.solid()
    shp.fill.fore_color.rgb = fill
    if border is not None:
        shp.line.color.rgb = border
        shp.line.width = Pt(border_pt)
        if dashed:
            shp.line.dash_style = MSO_LINE_DASH_STYLE.DASH
    else:
        shp.line.fill.background()
    shp.shadow.inherit = False
    return shp


def _add_rect(slide, x: float, y: float, w: float, h: float, fill: RGBColor, border: RGBColor | None = None, border_pt: float = 1.0):
    shp = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, Inches(x), Inches(y), Inches(w), Inches(h))
    shp.fill.solid()
    shp.fill.fore_color.rgb = fill
    if border is not None:
        shp.line.color.rgb = border
        shp.line.width = Pt(border_pt)
    else:
        shp.line.fill.background()
    shp.shadow.inherit = False
    return shp


def _add_oval(slide, x: float, y: float, w: float, h: float, fill: RGBColor | None, border: RGBColor | None = None, border_pt: float = 1.2):
    shp = slide.shapes.add_shape(MSO_SHAPE.OVAL, Inches(x), Inches(y), Inches(w), Inches(h))
    if fill is not None:
        shp.fill.solid()
        shp.fill.fore_color.rgb = fill
    else:
        shp.fill.background()
    if border is not None:
        shp.line.color.rgb = border
        shp.line.width = Pt(border_pt)
    else:
        shp.line.fill.background()
    shp.shadow.inherit = False
    return shp


def _add_line(
    slide,
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    color: RGBColor,
    width_pt: float = 1.6,
    dashed: bool = False,
    arrow_end: bool = False,
):
    conn = slide.shapes.add_connector(MSO_CONNECTOR.STRAIGHT, Inches(x1), Inches(y1), Inches(x2), Inches(y2))
    conn.line.color.rgb = color
    conn.line.width = Pt(width_pt)
    if dashed:
        conn.line.dash_style = MSO_LINE_DASH_STYLE.DASH
    if arrow_end:
        _set_arrow_end(conn, head=True)
    return conn


def _add_text(
    slide,
    x: float,
    y: float,
    w: float,
    h: float,
    lines: List[Tuple[str, float, bool, RGBColor]],
    align=PP_ALIGN.LEFT,
    valign=MSO_ANCHOR.MIDDLE,
    margin_lr: float = 0.04,
    margin_tb: float = 0.02,
    line_spacing: float = 1.15,
):
    tb = slide.shapes.add_textbox(Inches(x), Inches(y), Inches(w), Inches(h))
    tf = tb.text_frame
    tf.word_wrap = True
    tf.vertical_anchor = valign
    tf.margin_left = Inches(margin_lr)
    tf.margin_right = Inches(margin_lr)
    tf.margin_top = Inches(margin_tb)
    tf.margin_bottom = Inches(margin_tb)
    for idx, (txt, size_pt, bold, color) in enumerate(lines):
        p = tf.paragraphs[0] if idx == 0 else tf.add_paragraph()
        p.alignment = align
        p.line_spacing = line_spacing
        if idx > 0:
            p.space_before = Pt(2)
        run = p.add_run()
        run.text = txt
        run.font.name = FONT_FAMILY
        run.font.size = Pt(size_pt)
        run.font.bold = bold
        run.font.color.rgb = color
    return tb


# ---------------------------------------------------------------------------
# Flat Academic Vector Icons (100% Native Editable PPTX Vector Shapes!)
# ---------------------------------------------------------------------------
def _icon_network_hub(slide, cx: float, cy: float, color: RGBColor) -> None:
    r_outer = 0.20
    angles = [0, 60, 120, 180, 240, 300]
    for deg in angles:
        rad = np.deg2rad(deg)
        nx = cx + r_outer * np.cos(rad)
        ny = cy + r_outer * np.sin(rad)
        _add_line(slide, cx, cy, nx, ny, color, width_pt=1.2)
        _add_oval(slide, nx - 0.045, ny - 0.045, 0.09, 0.09, WHITE, border=color, border_pt=1.3)
    _add_oval(slide, cx - 0.065, cy - 0.065, 0.13, 0.13, BLUE_LIGHT, border=color, border_pt=1.5)


def _icon_document(slide, cx: float, cy: float, color: RGBColor) -> None:
    w, h = 0.34, 0.42
    x0, y0 = cx - w / 2, cy - h / 2
    shp = slide.shapes.add_shape(MSO_SHAPE.FOLDED_CORNER, Inches(x0), Inches(y0), Inches(w), Inches(h))
    shp.fill.solid()
    shp.fill.fore_color.rgb = BLUE_LIGHT
    shp.line.color.rgb = color
    shp.line.width = Pt(1.4)
    shp.shadow.inherit = False
    for dy in (0.14, 0.22, 0.30):
        _add_line(slide, x0 + 0.07, y0 + dy, x0 + w - 0.07, y0 + dy, color, width_pt=1.2)


def _icon_waveform(slide, cx: float, cy: float, color: RGBColor) -> None:
    pts = [
        (cx - 0.24, cy),
        (cx - 0.13, cy),
        (cx - 0.08, cy - 0.16),
        (cx - 0.01, cy + 0.17),
        (cx + 0.06, cy - 0.11),
        (cx + 0.11, cy + 0.06),
        (cx + 0.15, cy),
        (cx + 0.24, cy),
    ]
    for i in range(len(pts) - 1):
        _add_line(slide, pts[i][0], pts[i][1], pts[i + 1][0], pts[i + 1][1], color, width_pt=1.7)


def _icon_trend_bars(slide, cx: float, cy: float, color: RGBColor, bg: RGBColor = WHITE) -> None:
    x0, y0 = cx - 0.22, cy + 0.20
    _add_line(slide, x0, y0, x0 + 0.44, y0, color, width_pt=1.3)
    _add_line(slide, x0, y0, x0, y0 - 0.38, color, width_pt=1.3)
    bars = [(0.05, 0.11), (0.15, 0.18), (0.25, 0.15), (0.35, 0.24)]
    for dx, bh in bars:
        _add_rect(slide, x0 + dx, y0 - bh, 0.065, bh, bg, border=color, border_pt=1.1)
    _add_line(slide, x0 + 0.05, y0 - 0.19, x0 + 0.20, y0 - 0.29, color, width_pt=1.4)
    _add_line(slide, x0 + 0.20, y0 - 0.29, x0 + 0.39, y0 - 0.37, color, width_pt=1.4, arrow_end=True)


def _icon_anomaly_search(slide, cx: float, cy: float, color: RGBColor) -> None:
    _add_oval(slide, cx - 0.16, cy - 0.18, 0.28, 0.28, MINT_LIGHT, border=color, border_pt=1.6)
    _add_line(slide, cx + 0.08, cy + 0.06, cx + 0.21, cy + 0.19, color, width_pt=2.1)
    _add_oval(slide, cx - 0.09, cy - 0.07, 0.06, 0.06, color)
    _add_oval(slide, cx + 0.00, cy - 0.12, 0.06, 0.06, color)
    _add_line(slide, cx - 0.06, cy - 0.04, cx + 0.03, cy - 0.09, color, width_pt=1.1)


def _icon_sliders(slide, cx: float, cy: float, color: RGBColor) -> None:
    offsets = [(-0.13, -0.07), (0.0, 0.08), (0.13, -0.02)]
    for dy, kx in offsets:
        _add_line(slide, cx - 0.22, cy + dy, cx + 0.22, cy + dy, color, width_pt=1.5)
        _add_oval(slide, cx + kx - 0.045, cy + dy - 0.045, 0.09, 0.09, WHITE, border=color, border_pt=1.5)


def _icon_dashboard(slide, cx: float, cy: float, color: RGBColor) -> None:
    w, h = 0.44, 0.36
    x0, y0 = cx - w / 2, cy - h / 2
    _add_round_rect(slide, x0, y0, w, h, ORANGE_LIGHT, border=color, border_pt=1.5, radius=0.14)
    _add_line(slide, x0, y0 + 0.10, x0 + w, y0 + 0.10, color, width_pt=1.2)
    _add_oval(slide, x0 + 0.05, y0 + 0.15, 0.14, 0.14, color)
    _add_line(slide, x0 + 0.24, y0 + 0.18, x0 + 0.38, y0 + 0.18, color, width_pt=1.3)
    _add_line(slide, x0 + 0.24, y0 + 0.25, x0 + 0.35, y0 + 0.25, color, width_pt=1.3)


def _icon_metrics_bars(slide, cx: float, cy: float, color: RGBColor) -> None:
    x0, y0 = cx - 0.20, cy + 0.19
    _add_line(slide, x0 - 0.03, y0, x0 + 0.43, y0, color, width_pt=1.4)
    for dx, bh in [(0.02, 0.14), (0.12, 0.24), (0.22, 0.18), (0.32, 0.32)]:
        _add_rect(slide, x0 + dx, y0 - bh, 0.075, bh, color)


def _icon_terminal(slide, cx: float, cy: float, color: RGBColor, bg: RGBColor = ORANGE_LIGHT, fg: RGBColor | None = None) -> None:
    w, h = 0.44, 0.36
    x0, y0 = cx - w / 2, cy - h / 2
    stroke = fg or color
    _add_round_rect(slide, x0, y0, w, h, bg, border=stroke, border_pt=1.5, radius=0.14)
    _add_line(slide, x0, y0 + 0.09, x0 + w, y0 + 0.09, stroke, width_pt=1.1)
    _add_text(slide, x0 + 0.03, y0 + 0.10, w - 0.06, h - 0.12, [(">_", 10.5, True, stroke)], align=PP_ALIGN.LEFT, margin_lr=0.02, margin_tb=0.0)


def _icon_triage_tree(slide, cx: float, cy: float, color: RGBColor) -> None:
    _add_rect(slide, cx - 0.055, cy - 0.17, 0.11, 0.09, color)
    _add_line(slide, cx, cy - 0.08, cx, cy, color, width_pt=1.3)
    _add_line(slide, cx - 0.14, cy, cx + 0.14, cy, color, width_pt=1.3)
    for dx in (-0.14, 0.0, 0.14):
        _add_line(slide, cx + dx, cy, cx + dx, cy + 0.09, color, width_pt=1.3)
        _add_oval(slide, cx + dx - 0.045, cy + 0.09, 0.09, 0.09, color)


# ---------------------------------------------------------------------------
# Slide 1: 1:1 Native Vector Recreation of Fig. 1 (Architecture)
# ---------------------------------------------------------------------------
def build_slide1_architecture(prs: Presentation) -> None:
    slide = prs.slides.add_slide(prs.slide_layouts[6])  # blank

    # Crisp white canvas background
    _add_rect(slide, 0, 0, 13.333, 7.5, WHITE)

    # Top Title & Subtitle
    _add_text(
        slide,
        0.5,
        0.28,
        12.333,
        0.55,
        [("QueuePulse: System Architecture and Data Flow Pipeline", 23, True, SLATE_900)],
        align=PP_ALIGN.CENTER,
    )
    _add_text(
        slide,
        0.5,
        0.84,
        12.333,
        0.36,
        [("Real-time Telemetry Ingestion, Analytics & Automated Remediation Loop", 13.5, False, SLATE_600)],
        align=PP_ALIGN.CENTER,
    )

    # --- Stage Containers ---
    y_top, h_box = 1.68, 4.58
    # Stage 1: Telemetry Ingestion
    _add_round_rect(slide, 0.48, y_top, 3.45, h_box, BLUE_LIGHT, border=BLUE, border_pt=1.6, radius=0.05)
    p1 = _add_round_rect(slide, 0.96, y_top - 0.21, 2.48, 0.42, BLUE, border=None, radius=0.45)
    _add_text(slide, 0.96, y_top - 0.21, 2.48, 0.42, [("1. Telemetry Ingestion", 12.5, True, WHITE)], align=PP_ALIGN.CENTER)

    # Stage 2: Core Analytics Engine (dashed mint/teal container)
    _add_round_rect(slide, 4.48, y_top, 4.37, h_box, MINT_LIGHT, border=TEAL, border_pt=1.7, radius=0.05, dashed=True)
    _add_round_rect(slide, 4.82, y_top - 0.21, 3.69, 0.42, TEAL, border=None, radius=0.45)
    _add_text(slide, 4.82, y_top - 0.21, 3.69, 0.42, [("2. QueuePulse Core Analytics Engine", 12.5, True, WHITE)], align=PP_ALIGN.CENTER)

    # Stage 3: Delivery & Operations
    _add_round_rect(slide, 9.40, y_top, 3.45, h_box, ORANGE_LIGHT, border=ORANGE, border_pt=1.6, radius=0.05)
    _add_round_rect(slide, 9.84, y_top - 0.21, 2.57, 0.42, ORANGE, border=None, radius=0.45)
    _add_text(slide, 9.84, y_top - 0.21, 2.57, 0.42, [("3. Delivery & Operations", 12.5, True, WHITE)], align=PP_ALIGN.CENTER)

    # --- Sub-cards helper ---
    def draw_subcard(x, y, w, h, border_col, icon_fn, title, desc):
        _add_round_rect(slide, x, y, w, h, WHITE, border=border_col, border_pt=1.15, radius=0.11)
        icon_fn(slide, x + 0.42, y + h / 2, border_col)
        _add_text(
            slide,
            x + 0.78,
            y + 0.08,
            w - 0.88,
            h - 0.16,
            [(title, 11.5, True, SLATE_900), (desc, 9.8, False, SLATE_700)],
            align=PP_ALIGN.LEFT,
            valign=MSO_ANCHOR.MIDDLE,
            line_spacing=1.18,
        )

    card_y = [2.06, 3.46, 4.86]
    card_h = 1.18

    # Stage 1 cards
    draw_subcard(0.68, card_y[0], 3.05, card_h, BLUE, _icon_network_hub, "RabbitMQCollector", "Management HTTP API,\nCelery & DLX Pairing")
    draw_subcard(0.68, card_y[1], 3.05, card_h, BLUE, _icon_document, "ReplayCollector", "Offline CSV / JSONL\nDeterministic Traces")
    draw_subcard(0.68, card_y[2], 3.05, card_h, BLUE, _icon_waveform, "WorkloadSimulator", "Seeded Burst, Stall &\nPoison-Pill Generator")

    # Stage 2 cards + vertical internal flow arrows
    draw_subcard(4.68, card_y[0], 3.97, card_h, TEAL, _icon_trend_bars, "Multi-Model Lag Forecaster", "EWMA, Damped Holt, QueueFlow Rate-\nBalance, Adaptive Ensemble + 95% PI")
    draw_subcard(4.68, card_y[1], 3.97, card_h, TEAL, _icon_anomaly_search, "Anomaly & DLQ Root-Cause Classifier", "Burst vs. Stall, Poison-Pill Loop, TTL\nCascade, Prefetch Hoarding")
    draw_subcard(4.68, card_y[2], 3.97, card_h, TEAL, _icon_sliders, "Queueing Operational Advisor", "0–100 Health Score, Worker Scaling\nFormula, QoS Tuning & CLI Actions")

    _add_line(slide, 6.665, card_y[0] + card_h + 0.02, 6.665, card_y[1] - 0.02, SLATE_600, width_pt=1.8, arrow_end=True)
    _add_line(slide, 6.665, card_y[1] + card_h + 0.02, 6.665, card_y[2] - 0.02, SLATE_600, width_pt=1.8, arrow_end=True)

    # Stage 3 cards
    draw_subcard(9.60, card_y[0], 3.05, card_h, ORANGE, _icon_dashboard, "Web Dashboard & API", "Zero-CDN Inline SVG UI,\nJSON & HTML Export")
    draw_subcard(9.60, card_y[1], 3.05, card_h, ORANGE, _icon_metrics_bars, "Prometheus /metrics Exporter", "Health Score, Peak Lag &\nScaling Gauges")
    draw_subcard(9.60, card_y[2], 3.05, card_h, ORANGE, _icon_terminal, "CLI & Reproducible Benchmarks", "Docker Compose, Pytest CI\n& Paper Artifacts")

    # Inter-stage horizontal arrows
    _add_line(slide, 3.95, 4.05, 4.46, 4.05, SLATE_600, width_pt=2.0, arrow_end=True)
    _add_line(slide, 8.87, 4.05, 9.38, 4.05, SLATE_600, width_pt=2.0, arrow_end=True)

    # Bottom Closed-Loop Remediation Feedback Dashed Path
    fb_y = 6.84
    x_right = 11.12
    x_left = 2.20
    _add_line(slide, x_right, y_top + h_box + 0.02, x_right, fb_y, SLATE_500, width_pt=1.6, dashed=True)
    _add_line(slide, x_right, fb_y, x_left, fb_y, SLATE_500, width_pt=1.6, dashed=True)
    _add_line(slide, x_left, fb_y, x_left, y_top + h_box + 0.03, SLATE_500, width_pt=1.6, dashed=True, arrow_end=True)

    # Pill badges along the feedback loop
    _add_round_rect(slide, 8.15, fb_y - 0.19, 2.55, 0.38, WHITE, border=SLATE_500, border_pt=1.1, radius=0.35)
    _add_text(slide, 8.15, fb_y - 0.19, 2.55, 0.38, [("Operator / Automated Remediation", 9.8, False, SLATE_700)], align=PP_ALIGN.CENTER)

    _add_round_rect(slide, 2.65, fb_y - 0.19, 2.15, 0.38, WHITE, border=SLATE_500, border_pt=1.1, radius=0.35)
    _add_text(slide, 2.65, fb_y - 0.19, 2.15, 0.38, [("RabbitMQ & Celery Cluster", 9.8, False, SLATE_700)], align=PP_ALIGN.CENTER)


# ---------------------------------------------------------------------------
# Slide 2: 1:1 Native Vector Recreation of Graphical Abstract
# ---------------------------------------------------------------------------
def build_slide2_graphical_abstract(prs: Presentation) -> None:
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    _add_rect(slide, 0, 0, 13.333, 7.5, WHITE)

    card_y, card_h, card_w = 0.56, 6.38, 3.60
    xs = [0.58, 4.865, 9.15]

    # --- Panel 1: The Problem (Passive Queue Monitoring) ---
    x1 = xs[0]
    _add_round_rect(slide, x1, card_y, card_w, card_h, SLATE_100, border=NAVY, border_pt=1.7, radius=0.05)
    _add_round_rect(slide, x1 + 0.02, card_y + 0.02, card_w - 0.04, 0.16, RED, border=None, radius=0.4)
    _add_text(
        slide, x1 + 0.15, card_y + 0.28, card_w - 0.30, 0.78,
        [("The Problem:", 14.5, True, RED_DARK), ("Passive Queue Monitoring", 15.0, True, SLATE_900)],
        align=PP_ALIGN.CENTER,
    )

    # Overflowing RabbitMQ / Celery Queue Tube Illustration (100% native vector)
    _add_text(slide, x1 + 0.30, card_y + 1.18, 2.40, 0.30, [("RabbitMQ / Celery", 11.0, True, SLATE_700)], align=PP_ALIGN.CENTER)
    tube_x, tube_y, tube_w, tube_h = x1 + 0.50, card_y + 1.56, 1.95, 0.76
    # Inlet nozzle
    _add_rect(slide, tube_x - 0.30, tube_y + 0.18, 0.32, 0.40, SLATE_300, border=SLATE_600, border_pt=1.1)
    # Main cylinder body
    _add_round_rect(slide, tube_x, tube_y, tube_w, tube_h, SLATE_200, border=SLATE_600, border_pt=1.5, radius=0.14)
    # Stacked red messages inside tube
    for i in range(4):
        _add_round_rect(slide, tube_x + 0.14 + i * 0.25, tube_y + 0.11, 0.20, 0.54, RED, border=RED_DARK, border_pt=0.9, radius=0.15)
    # Spilling tilted poison/overflow messages
    spills = [
        (tube_x + 1.18, tube_y + 0.08, 0.50, 0.18, -22),
        (tube_x + 1.50, tube_y + 0.22, 0.50, 0.18, 24),
        (tube_x + 1.72, tube_y + 0.42, 0.48, 0.18, 35),
        (tube_x + 1.55, tube_y + 0.76, 0.46, 0.18, 22),
    ]
    for sx, sy, sw, sh, rot in spills:
        r = _add_round_rect(slide, sx, sy, sw, sh, RED, border=RED_DARK, border_pt=0.9, radius=0.18)
        r.rotation = rot
    # DLQ Poison Pill Warning Triangle
    tri = slide.shapes.add_shape(MSO_SHAPE.ISOSCELES_TRIANGLE, Inches(x1 + 2.66), Inches(card_y + 1.95), Inches(0.62), Inches(0.56))
    tri.fill.solid()
    tri.fill.fore_color.rgb = RED
    tri.line.color.rgb = RED_DARK
    tri.line.width = Pt(1.2)
    tri.shadow.inherit = False
    _add_text(slide, x1 + 2.66, card_y + 2.08, 0.62, 0.40, [("!", 15, True, WHITE)], align=PP_ALIGN.CENTER)
    _add_text(slide, x1 + 2.38, card_y + 2.53, 1.12, 0.46, [("DLQ\nPoison Pill", 10.5, True, RED_DARK)], align=PP_ALIGN.CENTER, line_spacing=1.05)

    # Mini Rising Unmitigated Backlog Chart (native vector)
    gx, gy, gw, gh = x1 + 0.78, card_y + 3.22, 2.42, 1.85
    _add_line(slide, gx, gy + gh, gx + gw, gy + gh, SLATE_600, width_pt=1.5, arrow_end=True)
    _add_line(slide, gx, gy + gh, gx, gy, SLATE_600, width_pt=1.5, arrow_end=True)
    _add_text(slide, gx - 0.70, gy + 0.48, 0.64, 0.85, [("Backlog\nSize", 9.2, False, SLATE_700)], align=PP_ALIGN.RIGHT)
    _add_text(slide, gx + 0.60, gy + gh + 0.05, 1.20, 0.28, [("Time", 10.0, False, SLATE_700)], align=PP_ALIGN.CENTER)
    # Exponential rising segments
    cpts = [(gx + 0.02, gy + gh - 0.14), (gx + 0.80, gy + gh - 0.24), (gx + 1.54, gy + gh - 0.68), (gx + 2.22, gy + 0.14)]
    for i in range(len(cpts) - 1):
        _add_line(slide, cpts[i][0], cpts[i][1], cpts[i + 1][0], cpts[i + 1][1], RED, width_pt=2.5, arrow_end=(i == len(cpts) - 2))
    for px, py in cpts[1:-1]:
        _add_oval(slide, px - 0.06, py - 0.06, 0.12, 0.12, RED)
    _add_text(slide, gx + 0.45, gy + 0.22, 1.45, 0.52, [("Unmitigated\nBacklog", 10.5, True, RED_DARK)], align=PP_ALIGN.CENTER)

    _add_text(
        slide, x1 + 0.20, card_y + 5.56, card_w - 0.40, 0.64,
        [("Reactive failure & runaway\nmessage accumulation", 11.0, False, SLATE_700)],
        align=PP_ALIGN.CENTER,
    )

    # --- Panel 2: QueuePulse Engine ---
    x2 = xs[1]
    _add_round_rect(slide, x2, card_y, card_w, card_h, TEAL_TINT, border=TEAL_DARK, border_pt=1.7, radius=0.05)
    _add_round_rect(slide, x2 + 0.02, card_y + 0.02, card_w - 0.04, 0.16, TEAL_DARK, border=None, radius=0.4)
    _add_text(
        slide, x2 + 0.15, card_y + 0.34, card_w - 0.30, 0.46,
        [("QueuePulse Engine", 16.5, True, SLATE_900)],
        align=PP_ALIGN.CENTER,
    )

    # Layered Heraldic Shield + Pulse Emblem (100% native editable PPTX freeform polygon)
    sh_cx, sh_y = x2 + card_w / 2, card_y + 0.96

    def draw_shield(cx, top_y, w, h, fill_c):
        # Smooth symmetric heraldic shield contour (normalized coords)
        norm_pts = [
            (0.00, 0.00),
            (0.24, 0.10),
            (0.49, 0.14),
            (0.50, 0.46),
            (0.45, 0.66),
            (0.32, 0.82),
            (0.15, 0.93),
            (0.00, 1.00),
            (-0.15, 0.93),
            (-0.32, 0.82),
            (-0.45, 0.66),
            (-0.50, 0.46),
            (-0.49, 0.14),
            (-0.24, 0.10),
        ]
        x0 = Inches(cx + norm_pts[0][0] * w)
        y0 = Inches(top_y + norm_pts[0][1] * h)
        builder = slide.shapes.build_freeform(x0, y0)
        builder.add_line_segments(
            [(Inches(cx + nx * w), Inches(top_y + ny * h)) for nx, ny in norm_pts[1:]],
            close=True,
        )
        shp = builder.convert_to_shape()
        shp.fill.solid()
        shp.fill.fore_color.rgb = fill_c
        shp.line.fill.background()
        shp.shadow.inherit = False

    draw_shield(sh_cx, sh_y, 1.56, 1.84, NAVY)
    draw_shield(sh_cx, sh_y + 0.10, 1.38, 1.62, WHITE)
    draw_shield(sh_cx, sh_y + 0.17, 1.24, 1.46, TEAL)
    # White ECG pulse waveform inside shield
    py_mid = sh_y + 0.92
    ecg = [
        (sh_cx - 0.56, py_mid),
        (sh_cx - 0.28, py_mid),
        (sh_cx - 0.18, py_mid - 0.18),
        (sh_cx - 0.09, py_mid + 0.16),
        (sh_cx + 0.00, py_mid - 0.36),
        (sh_cx + 0.11, py_mid + 0.34),
        (sh_cx + 0.21, py_mid - 0.14),
        (sh_cx + 0.29, py_mid),
        (sh_cx + 0.56, py_mid),
    ]
    for i in range(len(ecg) - 1):
        _add_line(slide, ecg[i][0], ecg[i][1], ecg[i + 1][0], ecg[i + 1][1], WHITE, width_pt=2.8)

    # 3 Stacked Module Pills
    pill_specs = [
        (card_y + 3.05, NAVY, "QueueFlow + Ensemble\nForecasting (95% PI)", "bars"),
        (card_y + 3.88, TEAL, "DLQ & QoS\nRoot-Cause Triage", "tree"),
        (card_y + 4.71, CYAN_DARK, "Queueing-Theory\nCLI Advisor", "term"),
    ]
    for py, pcol, plbl, ic_kind in pill_specs:
        _add_round_rect(slide, x2 + 0.24, py, card_w - 0.48, 0.68, pcol, border=None, radius=0.22)
        if ic_kind == "bars":
            _icon_trend_bars(slide, x2 + 0.62, py + 0.34, WHITE, bg=pcol)
        elif ic_kind == "tree":
            _icon_triage_tree(slide, x2 + 0.62, py + 0.34, WHITE)
        else:
            _icon_terminal(slide, x2 + 0.62, py + 0.34, WHITE, bg=pcol, fg=WHITE)
        _add_text(slide, x2 + 0.94, py + 0.05, card_w - 1.24, 0.58, [(plbl, 11.2, True, WHITE)], align=PP_ALIGN.LEFT, line_spacing=1.12)

    _add_text(
        slide, x2 + 0.20, card_y + 5.56, card_w - 0.40, 0.64,
        [("Proactive, low-overhead\nautomated mitigation", 11.0, False, SLATE_700)],
        align=PP_ALIGN.CENTER,
    )

    # --- Panel 3: Verified Closed-Loop Impact ---
    x3 = xs[2]
    _add_round_rect(slide, x3, card_y, card_w, card_h, MINT_LIGHT, border=GREEN, border_pt=1.7, radius=0.05)
    _add_round_rect(slide, x3 + 0.02, card_y + 0.02, card_w - 0.04, 0.16, GREEN, border=None, radius=0.4)
    _add_text(
        slide, x3 + 0.15, card_y + 0.28, card_w - 0.30, 0.78,
        [("Simulated & Live\nOperational Impact", 15.5, True, GREEN_DARK)],
        align=PP_ALIGN.CENTER,
        line_spacing=1.1,
    )

    # Mini Recovery Chart (Passive dashed red vs QueuePulse solid green)
    rx, ry, rw, rh = x3 + 0.78, card_y + 1.24, 2.42, 1.72
    _add_line(slide, rx, ry + rh, rx + rw, ry + rh, SLATE_600, width_pt=1.5, arrow_end=True)
    _add_line(slide, rx, ry + rh, rx, ry, SLATE_600, width_pt=1.5, arrow_end=True)
    _add_text(slide, rx - 0.70, ry + 0.42, 0.64, 0.85, [("Queue\nDepth", 9.2, False, SLATE_700)], align=PP_ALIGN.RIGHT)
    _add_text(slide, rx + 0.60, ry + rh + 0.04, 1.20, 0.26, [("Time", 10.0, False, SLATE_700)], align=PP_ALIGN.CENTER)
    # Passive high dashed red line
    _add_line(slide, rx + 0.03, ry + 0.30, rx + 0.60, ry + 0.30, RED, width_pt=2.1, dashed=True)
    _add_line(slide, rx + 0.60, ry + 0.30, rx + 1.35, ry + 0.46, RED, width_pt=2.1, dashed=True)
    _add_line(slide, rx + 1.35, ry + 0.46, rx + 2.26, ry + 0.46, RED, width_pt=2.1, dashed=True)
    _add_text(slide, rx + 1.36, ry + 0.12, 0.95, 0.28, [("Passive", 10.0, True, RED_DARK)], align=PP_ALIGN.CENTER)
    # Mitigated sharp green drop
    _add_line(slide, rx + 0.03, ry + 0.30, rx + 0.50, ry + 0.30, GREEN, width_pt=2.6)
    _add_line(slide, rx + 0.50, ry + 0.30, rx + 1.00, ry + 1.44, GREEN, width_pt=2.6)
    _add_line(slide, rx + 1.00, ry + 1.44, rx + 2.26, ry + 1.48, GREEN, width_pt=2.6)
    _add_text(slide, rx + 1.08, ry + 0.86, 1.28, 0.50, [("QueuePulse\n(Mitigated)", 9.8, True, GREEN_DARK)], align=PP_ALIGN.CENTER, line_spacing=1.08)

    # 3 Bold Green KPI Pill Badges
    kpis = [
        (card_y + 3.48, "-88.8%", "Peak Backlog"),
        (card_y + 4.10, "-80.7%", "DLQ Volume"),
        (card_y + 4.72, "-96.5%", "Unacked Hoarding"),
    ]
    for ky, val, desc in kpis:
        _add_round_rect(slide, x3 + 0.24, ky, 1.18, 0.46, GREEN, border=None, radius=0.48)
        _add_text(slide, x3 + 0.24, ky, 1.18, 0.46, [(val, 13.5, True, WHITE)], align=PP_ALIGN.CENTER)
        _add_text(slide, x3 + 1.50, ky, 1.95, 0.46, [(desc, 11.8, True, SLATE_900)], align=PP_ALIGN.LEFT)

    # Subtle Footer Spec Pill
    _add_round_rect(slide, x3 + 0.22, card_y + 5.42, card_w - 0.44, 0.72, SLATE_200, border=None, radius=0.16)
    _add_text(
        slide, x3 + 0.22, card_y + 5.42, card_w - 0.44, 0.72,
        [("35 s Live Lead Time  |  Zero External DB\nMIT Open Source", 10.0, True, SLATE_700)],
        align=PP_ALIGN.CENTER,
        line_spacing=1.22,
    )

    # Bold Connecting Arrows between Panels
    for ax_x in (4.27, 8.555):
        arr = slide.shapes.add_shape(MSO_SHAPE.RIGHT_ARROW, Inches(ax_x), Inches(3.52), Inches(0.50), Inches(0.46))
        arr.fill.solid()
        arr.fill.fore_color.rgb = TEAL_DARK
        arr.line.color.rgb = NAVY
        arr.line.width = Pt(1.2)
        arr.shadow.inherit = False


# ---------------------------------------------------------------------------
# Upgraded Elsevier / Nature Journal-Grade True Vector PDF Data Charts (Figs 2-4)
# ---------------------------------------------------------------------------
def build_upgraded_data_pdfs() -> None:
    FIG_DIR.mkdir(parents=True, exist_ok=True)
    PREVIEW_DIR.mkdir(parents=True, exist_ok=True)

    plt.rcParams.update(
        {
            "pdf.fonttype": 42,  # TrueType vector text in PDF
            "ps.fonttype": 42,
            "font.family": "DejaVu Sans",
            "font.size": 9.5,
            "axes.titlesize": 10.5,
            "axes.titleweight": "bold",
            "axes.labelsize": 9.5,
            "legend.fontsize": 8.3,
            "axes.edgecolor": "#334155",
            "axes.linewidth": 0.9,
            "axes.spines.top": False,
            "axes.spines.right": False,
            "xtick.color": "#334155",
            "ytick.color": "#334155",
            "figure.facecolor": "white",
            "axes.facecolor": "white",
        }
    )

    traces = {
        name: ReplayCollector(DATA_DIR / f"{name}.csv").collect()[cfg.queue_name]
        for name, cfg in PRESET_SCENARIOS.items()
    }
    df_bench = pd.read_csv(BENCH_DIR / "table_forecast_results.csv")
    with (BENCH_DIR / "results.json").open("r", encoding="utf-8") as fh:
        summary = json.load(fh)

    # --- Fig 2: Lag Forecasting & Rolling-Origin Accuracy ---
    snaps = traces["traffic_burst_stall"]
    cut, horizon = 108, 15
    prefix, future = snaps[:cut], snaps[cut : cut + horizon]

    fig, axes = plt.subplots(1, 2, figsize=(11.2, 4.25), gridspec_kw={"width_ratios": [1.38, 1.0]})

    ax = axes[0]
    t_hist = np.arange(cut - 30, cut)
    y_hist = [s.messages_ready for s in snaps[cut - 30 : cut]]
    t_fut = np.arange(cut, cut + horizon)
    y_fut = [s.messages_ready for s in future]

    ax.plot(t_hist, y_hist, color="#0F172A", lw=2.1, label="Observed history")
    ax.plot(np.concatenate([[cut - 1], t_fut]), np.concatenate([[y_hist[-1]], y_fut]), color="#0F172A", lw=1.9, ls="--", alpha=0.55, label="Actual future backlog")

    model_styles = [
        ("EWMA", EWMAForecaster(), "#94A3B8", ":"),
        ("Holt (Damped)", HoltWintersForecaster(), "#D97706", "-."),
        ("QueueFlow", QueueFlowForecaster(), "#0D9488", "--"),
        ("Adaptive Ensemble", AdaptiveEnsembleForecaster(), "#1E3A8A", "-"),
    ]
    for label, fc, col, ls in model_styles:
        res = fc.forecast(prefix, horizon_steps=horizon, alert_threshold=500.0)
        preds = [p.predicted_backlog for p in res.points]
        ax.plot(np.concatenate([[cut - 1], t_fut]), np.concatenate([[y_hist[-1]], preds]), color=col, lw=2.1, ls=ls, label=label)
        if label == "Adaptive Ensemble":
            ax.fill_between(t_fut, [p.lower_95 for p in res.points], [p.upper_95 for p in res.points], color=col, alpha=0.13, label="Ensemble 95% PI")

    ax.axvspan(cut - 1, cut + horizon - 1, color="#F8FAFC", zorder=0)
    ax.axvline(cut - 1, color="#64748B", ls=":", lw=1.2)
    ax.axhline(500.0, color="#DC2626", ls="--", lw=1.1, alpha=0.8, label="Alert threshold (500)")
    ax.set_title("(a) 15-Step Backlog Forecast Under Burst + Stall")
    ax.set_xlabel("Time Step (minutes)")
    ax.set_ylabel("Ready Messages (Backlog)")
    ax.grid(True, alpha=0.25, ls="--")
    ax.legend(loc="upper left", frameon=True, facecolor="white", framealpha=0.92, edgecolor="#E2E8F0")

    ax2 = axes[1]
    sc_order = ["traffic_burst_stall", "prefetch_starvation", "dlq_poison_pill"]
    sc_labels = ["Burst +\nStall", "Prefetch\nStarvation", "DLQ\nPoison-Pill"]
    m_order = ["ewma", "holt_damped", "queue_flow", "adaptive_ensemble"]
    m_labels = ["EWMA", "Holt-Damped", "QueueFlow", "Ensemble"]
    m_colors = ["#94A3B8", "#D97706", "#0D9488", "#1E3A8A"]

    x = np.arange(len(sc_order))
    w = 0.19
    for idx, (mk, ml, col) in enumerate(zip(m_order, m_labels, m_colors)):
        vals = [float(df_bench[(df_bench["scenario"] == sc) & (df_bench["model"] == mk)]["mae"].iloc[0]) for sc in sc_order]
        ax2.bar(x + (idx - 1.5) * w, vals, w, label=ml, color=col, edgecolor="white", linewidth=0.6)

    # Journal-style reduction callouts
    ax2.annotate("-73.1%\nvs. EWMA", xy=(0 + 0.5 * w, 1340), xytext=(0.35, 3150),
                 arrowprops=dict(arrowstyle="->", color="#0D9488", lw=1.2), fontsize=8.0, fontweight="bold", color="#0F766E", ha="center")
    ax2.annotate("-82.1%\nvs. EWMA", xy=(1 + 0.5 * w, 720), xytext=(1.38, 2550),
                 arrowprops=dict(arrowstyle="->", color="#0D9488", lw=1.2), fontsize=8.0, fontweight="bold", color="#0F766E", ha="center")

    ax2.set_xticks(x)
    ax2.set_xticklabels(sc_labels)
    ax2.set_ylabel("Rolling-Origin MAE (messages)")
    ax2.set_title("(b) Rolling-Origin Forecast Error (h = 10)")
    ax2.grid(True, axis="y", alpha=0.25, ls="--")
    ax2.legend(loc="upper right", frameon=True, facecolor="white", edgecolor="#E2E8F0")

    fig.tight_layout()
    fig.savefig(FIG_DIR / "fig2_lag_forecasting.pdf", bbox_inches="tight")
    fig.savefig(PREVIEW_DIR / "fig2_lag_forecasting.png", dpi=300, bbox_inches="tight")
    plt.close(fig)

    # --- Fig 3: Closed-Loop Advisory Impact ---
    burst_cfg = PRESET_SCENARIOS["traffic_burst_stall"]
    burst_base = traces["traffic_burst_stall"]
    rec_cons = summary["interventions"]["traffic_burst_stall"]["recommended_consumers"]
    det_b = summary["interventions"]["traffic_burst_stall"]["detect_step"]
    burst_mit = WorkloadSimulator(burst_cfg, intervention_step=det_b + 2, intervention_consumers=rec_cons).simulate()

    dlq_cfg = PRESET_SCENARIOS["dlq_poison_pill"]
    dlq_base = traces["dlq_poison_pill"]
    det_d = summary["interventions"]["dlq_poison_pill"]["detect_step"]
    dlq_mit = WorkloadSimulator(dlq_cfg, intervention_step=det_d + 2, intervention_quarantine_dlq=True).simulate()

    fig, axes = plt.subplots(1, 2, figsize=(11.0, 4.15))

    ax = axes[0]
    t = np.arange(len(burst_base))
    yb = [s.messages_ready for s in burst_base]
    ym = [s.messages_ready for s in burst_mit]
    ax.plot(t, yb, color="#DC2626", lw=2.0, ls="--", label="Passive monitoring (no action)")
    ax.plot(t, ym, color="#16A34A", lw=2.3, label=f"QueuePulse scaling (4 → {rec_cons} workers)")
    ax.axvline(det_b, color="#1E3A8A", ls=":", lw=1.4, label=f"Checkpoint t = {det_b} min (act +2m)")
    ax.fill_between(t, ym, yb, where=np.array(yb) > np.array(ym), color="#16A34A", alpha=0.10)
    ax.annotate("Peak backlog\n-88.8%\n(97.3k → 10.9k)", xy=(155, 97286), xytext=(52, 54000),
                arrowprops=dict(arrowstyle="->", color="#B91C1C", lw=1.3, connectionstyle="arc3,rad=-0.12"),
                fontsize=8.3, fontweight="bold", color="#991B1B", ha="center",
                bbox=dict(boxstyle="round,pad=0.35", fc="#FEF2F2", ec="#FECACA"))
    ax.set_title("(a) Burst + Stall Recovery via Worker Scaling")
    ax.set_xlabel("Time Step (minutes)")
    ax.set_ylabel("Ready Backlog (messages)")
    ax.grid(True, alpha=0.25, ls="--")
    ax.legend(loc="upper left", frameon=True, facecolor="white", edgecolor="#E2E8F0")

    ax2 = axes[1]
    t2 = np.arange(len(dlq_base))
    db = [s.dlq_messages for s in dlq_base]
    dm = [s.dlq_messages for s in dlq_mit]
    ax2.plot(t2, db, color="#DC2626", lw=2.0, ls="--", label="Unmitigated poison-pill loop")
    ax2.plot(t2, dm, color="#1E3A8A", lw=2.3, label="After QueuePulse DLQ quarantine")
    ax2.axvline(det_d, color="#D97706", ls=":", lw=1.4, label=f"Checkpoint t = {det_d} min (act +2m)")
    ax2.fill_between(t2, dm, db, where=np.array(db) > np.array(dm), color="#2563EB", alpha=0.09)
    ax2.annotate("Final DLQ\n-80.7%\n(21.6k → 4.2k)", xy=(165, 21583), xytext=(52, 12800),
                 arrowprops=dict(arrowstyle="->", color="#1E3A8A", lw=1.3, connectionstyle="arc3,rad=-0.12"),
                 fontsize=8.3, fontweight="bold", color="#1E3A8A", ha="center",
                 bbox=dict(boxstyle="round,pad=0.35", fc="#EFF6FF", ec="#BFDBFE"))
    ax2.set_title("(b) Poison-Pill Mitigation via DLQ Quarantine")
    ax2.set_xlabel("Time Step (minutes)")
    ax2.set_ylabel("Cumulative DLQ Messages")
    ax2.grid(True, alpha=0.25, ls="--")
    ax2.legend(loc="upper left", frameon=True, facecolor="white", edgecolor="#E2E8F0")

    fig.tight_layout()
    fig.savefig(FIG_DIR / "fig3_advisory_impact.pdf", bbox_inches="tight")
    fig.savefig(PREVIEW_DIR / "fig3_advisory_impact.png", dpi=300, bbox_inches="tight")
    plt.close(fig)

    # --- Fig 4: Multi-Queue Health Scorecard & Root-Cause Matrix ---
    engine = QueuePulseEngine(forecaster_name="adaptive_ensemble", horizon_steps=15, alert_threshold=500.0)
    eval_cuts = {
        "diurnal_healthy": 140,
        "traffic_burst_stall": 135,
        "dlq_poison_pill": 140,
        "prefetch_starvation": 140,
    }
    reports = {name: engine.analyze_queue(traces[name][:c]) for name, c in eval_cuts.items()}

    fig, axes = plt.subplots(1, 2, figsize=(11.0, 3.95), gridspec_kw={"width_ratios": [1.0, 1.38]})
    ax = axes[0]
    names = [reports[k].queue_name for k in eval_cuts]
    scores = [reports[k].health_score for k in eval_cuts]
    cols = ["#16A34A" if s >= 80 else ("#D97706" if s >= 50 else "#DC2626") for s in scores]
    yp = np.arange(len(names))
    bars = ax.barh(yp, scores, color=cols, height=0.54, edgecolor="white", linewidth=0.8)
    ax.set_yticks(yp)
    ax.set_yticklabels(names, fontsize=9.0, fontweight="medium")
    ax.invert_yaxis()
    ax.set_xlim(0, 114)
    ax.axvline(80, color="#16A34A", ls="--", lw=1.0, alpha=0.7)
    ax.axvline(50, color="#DC2626", ls="--", lw=1.0, alpha=0.7)
    for bar, sc in zip(bars, scores):
        ax.text(sc + 2.2, bar.get_y() + bar.get_height() / 2, f"{sc:.1f}", va="center", fontsize=9.0, fontweight="bold", color="#0F172A")
    ax.set_xlabel("Composite Health Score (0–100)")
    ax.set_title("(a) QueuePulse Health Scorecard")
    ax.grid(True, axis="x", alpha=0.25, ls="--")

    ax2 = axes[1]
    cats = ["Lag Breach\n(QP-LAG)", "DLQ Loop\n(QP-DLQ)", "Prefetch QoS\n(QP-QOS)", "Scale Adv.\n(ADV-SCALE)", "DLQ/QoS Adv.\n(ADV-DLQ/QOS)"]
    mat = np.zeros((len(eval_cuts), len(cats)))
    for i, k in enumerate(eval_cuts):
        rep = reports[k]
        fcodes = {f.code for f in rep.findings}
        acodes = {a.action_type for a in rep.advice}
        mat[i, 0] = 2 if any(f.code == "QP-LAG-001" and f.severity.value == "critical" for f in rep.findings) else (1 if "QP-LAG-001" in fcodes else 0)
        mat[i, 1] = 2 if any(f.code.startswith("QP-DLQ") and f.severity.value == "critical" for f in rep.findings) else (1 if any(c.startswith("QP-DLQ") for c in fcodes) else 0)
        mat[i, 2] = 2 if any(f.code.startswith("QP-QOS") and f.severity.value == "critical" for f in rep.findings) else (1 if any(c.startswith("QP-QOS") for c in fcodes) else 0)
        mat[i, 3] = 2 if "scale_consumers" in acodes else 0
        mat[i, 4] = 2 if ("dlq_remediation" in acodes or "tune_prefetch" in acodes) else 0

    cmap = mcolors.ListedColormap(["#F1F5F9", "#F59E0B", "#DC2626"])
    ax2.imshow(mat, cmap=cmap, aspect="auto", vmin=0, vmax=2)
    # Crisp white cell gridlines
    ax2.set_xticks(np.arange(-0.5, len(cats), 1), minor=True)
    ax2.set_yticks(np.arange(-0.5, len(names), 1), minor=True)
    ax2.grid(which="minor", color="white", linestyle="-", linewidth=2.2)
    ax2.tick_params(which="minor", bottom=False, left=False)

    ax2.set_xticks(np.arange(len(cats)))
    ax2.set_xticklabels(cats, fontsize=8.4)
    ax2.set_yticks(np.arange(len(names)))
    ax2.set_yticklabels(["" for _ in names])
    for i in range(mat.shape[0]):
        for j in range(mat.shape[1]):
            v = int(mat[i, j])
            txt = "OK" if v == 0 else ("WARN" if v == 1 else ("CRIT" if j < 3 else "ACTIVE"))
            ax2.text(j, i, txt, ha="center", va="center", fontsize=8.3, fontweight="bold", color="white" if v == 2 else "#1E293B")
    ax2.set_title("(b) Automated Root-Cause & Advisory Matrix")

    fig.tight_layout()
    fig.savefig(FIG_DIR / "fig4_dashboard_overview.pdf", bbox_inches="tight")
    fig.savefig(PREVIEW_DIR / "fig4_dashboard_overview.png", dpi=300, bbox_inches="tight")
    plt.close(fig)

    # --- Fig 5: Live RabbitMQ 3.12 + Celery Consumer-Stall Case Study ---
    live_json = BENCH_DIR / "live_case_study.json"
    if live_json.exists():
        with live_json.open("r", encoding="utf-8") as fh:
            live = json.load(fh)
        tl = live["timeline"]
        ts = np.array([r["elapsed_s"] for r in tl], dtype=float)
        ready = np.array([r["messages_ready"] for r in tl], dtype=float)
        peak_fc = np.array([r["peak_pred_backlog"] for r in tl], dtype=float)
        pub_r = np.array([r["publish_rate"] for r in tl], dtype=float)
        ack_r = np.array([r["ack_rate"] for r in tl], dtype=float)
        h_score = np.array([r["health_score"] for r in tl], dtype=float)

        t_stall = float(live["stall_injected_at_s"])
        t_alert = float(live["first_forecast_alert_at_s"])
        t_breach = float(live["actual_breach_at_s"])
        t_rec = float(live["recovery_started_at_s"])
        t_drain = float(live["backlog_drained_at_s"])
        lead_s = float(live["empirical_lead_time_s"])
        drain_s = float(live["drain_duration_s"])
        thr = float(live["alert_threshold"])

        fig, axes = plt.subplots(1, 2, figsize=(11.2, 4.25), gridspec_kw={"width_ratios": [1.12, 1.0]})

        ax = axes[0]
        ax.axvspan(t_alert, t_breach, color="#FEF3C7", alpha=0.65, zorder=0, label=f"Advance warning ({lead_s:.0f} s lead)")
        ax.axvspan(t_rec, t_drain, color="#DCFCE7", alpha=0.55, zorder=0, label=f"Guided drain ({drain_s:.0f} s)")
        ax.plot(ts, ready, color="#0F172A", lw=2.3, marker="o", ms=3.2, label="Observed ready backlog")
        ax.plot(ts, peak_fc, color="#2563EB", lw=1.8, ls="--", label="Rolling 75 s peak forecast")
        ax.axhline(thr, color="#DC2626", ls="--", lw=1.2, alpha=0.85, label=f"Alert threshold ({int(thr)})")
        ax.axvline(t_stall, color="#64748B", ls=":", lw=1.2)
        ax.axvline(t_alert, color="#D97706", ls=":", lw=1.3)
        ax.axvline(t_breach, color="#DC2626", ls=":", lw=1.3)
        ax.axvline(t_rec, color="#16A34A", ls=":", lw=1.3)

        ax.annotate(
            f"1st forecast alert\nt = {t_alert:.0f} s (ready=56)\n{lead_s:.0f} s before breach",
            xy=(t_alert, 56),
            xytext=(6, 540),
            arrowprops=dict(arrowstyle="->", color="#B45309", lw=1.2, connectionstyle="arc3,rad=0.14"),
            fontsize=7.9,
            fontweight="bold",
            color="#92400E",
            bbox=dict(boxstyle="round,pad=0.3", fc="#FFFBEB", ec="#FCD34D"),
        )
        ax.annotate(
            f"Actual breach\nt = {t_breach:.0f} s (ready=412)",
            xy=(t_breach, 412),
            xytext=(164, 960),
            arrowprops=dict(arrowstyle="->", color="#B91C1C", lw=1.2, connectionstyle="arc3,rad=-0.10"),
            fontsize=7.9,
            fontweight="bold",
            color="#991B1B",
            ha="center",
            bbox=dict(boxstyle="round,pad=0.28", fc="#FEF2F2", ec="#FECACA"),
        )
        ax.annotate(
            f"4 workers restored\nt = {t_rec:.0f} s → 0 at {t_drain:.0f} s",
            xy=(t_drain, 8),
            xytext=(167, 250),
            arrowprops=dict(arrowstyle="->", color="#15803D", lw=1.2, connectionstyle="arc3,rad=0.14"),
            fontsize=7.9,
            fontweight="bold",
            color="#166534",
            ha="center",
            bbox=dict(boxstyle="round,pad=0.28", fc="#F0FDF4", ec="#86EFAC"),
        )
        ax.set_xlim(0, 204)
        ax.set_ylim(-25, 1250)
        ax.set_xlabel("Elapsed Time (seconds)")
        ax.set_ylabel("Messages (Backlog / Peak Forecast)")
        ax.set_title("(a) Live RabbitMQ Backlog, Forecast & Lead Time")
        ax.grid(True, alpha=0.25, ls="--")
        ax.legend(loc="upper left", fontsize=7.5, frameon=True, facecolor="white", framealpha=0.94, edgecolor="#E2E8F0")

        ax2 = axes[1]
        ax2.axvspan(0, t_stall, color="#F8FAFC", alpha=0.8, zorder=0)
        ax2.axvspan(t_stall, t_rec, color="#FEF2F2", alpha=0.45, zorder=0)
        ax2.axvspan(t_rec, 204, color="#F0FDF4", alpha=0.45, zorder=0)
        l1 = ax2.plot(ts, pub_r, color="#EA580C", lw=2.0, label="Publish rate (msg/s)")
        l2 = ax2.plot(ts, ack_r, color="#0D9488", lw=2.1, label="Ack rate (msg/s)")
        ax2.axvline(t_stall, color="#64748B", ls=":", lw=1.2)
        ax2.axvline(t_rec, color="#16A34A", ls=":", lw=1.2)
        ax2.set_xlim(0, 204)
        ax2.set_ylim(-2, 64)
        ax2.set_xlabel("Elapsed Time (seconds)")
        ax2.set_ylabel("Broker Message Rate (msg/s)")
        ax2.grid(True, alpha=0.25, ls="--")

        ax2r = ax2.twinx()
        ax2r.spines["top"].set_visible(False)
        ax2r.spines["right"].set_color("#1E3A8A")
        ax2r.tick_params(axis="y", colors="#1E3A8A")
        l3 = ax2r.plot(ts, h_score, color="#1E3A8A", lw=2.0, ls="-.", label="Health Score (0–100)")
        ax2r.set_ylabel("Composite Health Score", color="#1E3A8A")
        ax2r.set_ylim(40, 118)

        ax2.text(30, 62.0, "Healthy\n(2 workers)", ha="center", va="top", fontsize=7.8, fontweight="bold", color="#334155")
        ax2.text(90, 62.0, "Consumer Stall\n(0 workers)", ha="center", va="top", fontsize=7.8, fontweight="bold", color="#991B1B")
        ax2.text(165, 62.0, "Recovery\n(4 workers)", ha="center", va="top", fontsize=7.8, fontweight="bold", color="#166534")

        lines = l1 + l2 + l3
        ax2.legend(lines, [ln.get_label() for ln in lines], loc="center right", fontsize=7.8, frameon=True, facecolor="white", framealpha=0.92, edgecolor="#E2E8F0")
        ax2.set_title("(b) Live Rates & Composite Health Telemetry")

        fig.tight_layout()
        fig.savefig(FIG_DIR / "fig5_live_rabbitmq_case_study.pdf", bbox_inches="tight")
        fig.savefig(PREVIEW_DIR / "fig5_live_rabbitmq_case_study.png", dpi=300, bbox_inches="tight")
        plt.close(fig)


# ---------------------------------------------------------------------------
# Add Slides 3-5 (Data Charts Showcase) + Export Slides 1-2 via PowerPoint COM
# ---------------------------------------------------------------------------
def build_pptx_and_export_pdfs() -> None:
    prs = Presentation()
    prs.slide_width = Inches(13.333)
    prs.slide_height = Inches(7.5)

    # Slides 1 & 2: 100% Native Editable Vector Recreations
    build_slide1_architecture(prs)
    build_slide2_graphical_abstract(prs)

    # Slides 3-6: Data figures embedded into deck for unified author presentation
    data_slides = [
        ("Figure 2: Multi-Model Lag Forecasting & Rolling-Origin Accuracy", PREVIEW_DIR / "fig2_lag_forecasting.png"),
        ("Figure 3: Counterfactual Simulated Intervention Impact", PREVIEW_DIR / "fig3_advisory_impact.png"),
        ("Figure 4: Multi-Queue Health Scorecard & Root-Cause Matrix", PREVIEW_DIR / "fig4_dashboard_overview.png"),
    ]
    if (PREVIEW_DIR / "fig5_live_rabbitmq_case_study.png").exists():
        data_slides.append(
            ("Figure 5: Live RabbitMQ 3.12 + Celery Consumer-Stall Case Study", PREVIEW_DIR / "fig5_live_rabbitmq_case_study.png")
        )
    for title_txt, img_path in data_slides:
        sl = prs.slides.add_slide(prs.slide_layouts[6])
        _add_rect(sl, 0, 0, 13.333, 7.5, WHITE)
        _add_text(sl, 0.5, 0.25, 12.333, 0.50, [(title_txt, 18, True, SLATE_900)], align=PP_ALIGN.CENTER)
        sl.shapes.add_picture(str(img_path), Inches(0.55), Inches(1.05), width=Inches(12.23))

    pptx_path = PAPER_DIR / "QueuePulse_Journal_Figures.pptx"
    prs.save(str(pptx_path))
    print(f"Saved editable PPTX -> {pptx_path}")

    # Export full PPTX -> vector PDF and PNG previews via PowerPoint/WPS COM
    full_pdf = BENCH_DIR / "_tmp_all_slides.pdf"
    app = win32com.client.Dispatch("PowerPoint.Application")
    pres = None
    try:
        pres = app.Presentations.Open(str(pptx_path.resolve()), WithWindow=False)
        # ppSaveAsPDF = 32
        pres.SaveAs(str(full_pdf.resolve()), 32)
        # Export Slide 1 & Slide 2 as crisp 1920x1080 PNG previews for visual QA
        pres.Slides(1).Export(str((PREVIEW_DIR / "slide1_architecture_ppt.png").resolve()), "PNG", 1920, 1080)
        pres.Slides(2).Export(str((PREVIEW_DIR / "slide2_graphical_abstract_ppt.png").resolve()), "PNG", 1920, 1080)
    finally:
        if pres is not None:
            pres.Close()
        app.Quit()

    # Split vector PDF cleanly into fig1_architecture.pdf (Page 1) & graphical_abstract.pdf (Page 2)
    # and apply tight vector cropbox so zero excess margins appear in LaTeX!
    reader = PyPDF2.PdfReader(str(full_pdf))

    def save_cropped_page(page_idx: int, out_pdf: Path, margins_in: Tuple[float, float, float, float]) -> None:
        # margins_in = (left, bottom, right, top) in inches
        writer = PyPDF2.PdfWriter()
        page = reader.pages[page_idx]
        llx = float(page.mediabox.left) + margins_in[0] * 72.0
        lly = float(page.mediabox.bottom) + margins_in[1] * 72.0
        urx = float(page.mediabox.right) - margins_in[2] * 72.0
        ury = float(page.mediabox.top) - margins_in[3] * 72.0
        page.cropbox.lower_left = (llx, lly)
        page.cropbox.upper_right = (urx, ury)
        page.mediabox.lower_left = (llx, lly)
        page.mediabox.upper_right = (urx, ury)
        writer.add_page(page)
        try:
            with out_pdf.open("wb") as fh:
                writer.write(fh)
        except PermissionError:
            alt = out_pdf.with_name(out_pdf.stem + "_updated.pdf")
            with alt.open("wb") as fh:
                writer.write(fh)
            print(f"Warning: {out_pdf.name} locked; wrote updated copy to {alt.name}")

    save_cropped_page(0, FIG_DIR / "fig1_architecture.pdf", (0.35, 0.30, 0.35, 0.18))
    save_cropped_page(1, FIG_DIR / "graphical_abstract.pdf", (0.45, 0.42, 0.45, 0.42))
    full_pdf.unlink(missing_ok=True)

    for pdf_name in [
        "fig1_architecture.pdf",
        "graphical_abstract.pdf",
        "fig2_lag_forecasting.pdf",
        "fig3_advisory_impact.pdf",
        "fig4_dashboard_overview.pdf",
        "fig5_live_rabbitmq_case_study.pdf",
    ]:
        p = FIG_DIR / pdf_name
        if p.exists():
            print(f"Vector PDF ready: {p.name} ({p.stat().st_size:,} bytes)")


def main() -> None:
    print("Step 1: Generating upgraded Elsevier/Nature-grade vector PDF data charts...")
    build_upgraded_data_pdfs()
    print("Step 2: Building 1:1 editable PPTX and exporting vector PDFs via PowerPoint COM...")
    build_pptx_and_export_pdfs()
    print("All journal vector figures generated successfully!")


if __name__ == "__main__":
    main()
