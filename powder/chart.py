"""Snowfall chart (PNG) for the Telegram alert: one small-multiple panel per resort.

Bars = ensemble median daily snowfall at mid-mountain, whiskers = P10–P90 across members,
dots = deterministic-model mean (what GO is based on), shaded span = the scoring window [D-3, D+5] with the ski days darker.
"""

from __future__ import annotations

import io
import statistics
from datetime import timedelta

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates  # noqa: E402
import matplotlib.pyplot as plt  # noqa: E402

from powder.forecast import ResortForecast  # noqa: E402
from powder.score import DateScore, _quantile  # noqa: E402

SURFACE = "#fcfcfb"
TEXT = "#0b0b0b"
TEXT_2 = "#52514e"
GRID = "#e4e3df"
SERIES = "#2a78d6"  # ensemble (categorical slot 1)
SERIES_2 = "#eb6834"  # deterministic models (categorical slot 2)
WINDOW_PRE = "#eef4fc"
WINDOW_STAY = "#dce9f9"


def _daily_stats(rf: ResortForecast) -> tuple[list[float], list[float], list[float]]:
    med, lo, hi = [], [], []
    for i in range(len(rf.dates)):
        vals = [m[i] for m in rf.ens if m[i] is not None]
        if not vals:
            med.append(0.0), lo.append(0.0), hi.append(0.0)
            continue
        med.append(statistics.median(vals))
        lo.append(_quantile(vals, 0.1))
        hi.append(_quantile(vals, 0.9))
    return med, lo, hi


def _det_mean(rf: ResortForecast) -> list[float | None]:
    out: list[float | None] = []
    for i in range(len(rf.dates)):
        vals = [s.snow_mid[i] for s in rf.det.values() if s.snow_mid[i] is not None]
        out.append(statistics.mean(vals) if vals else None)
    return out


def render(items: list[tuple[str, DateScore, ResortForecast]], days_before: int, stay_days: int) -> bytes:
    n = len(items)
    fig, axes = plt.subplots(n, 1, figsize=(8, 2.1 * n + 0.6), sharex=True, squeeze=False)
    fig.patch.set_facecolor(SURFACE)
    ymax = 1.0
    stats = [_daily_stats(rf) for _, _, rf in items]
    dets = [_det_mean(rf) for _, _, rf in items]
    for (med, lo, hi), det in zip(stats, dets):
        ymax = max(ymax, max(hi or [0]), max((d for d in det if d is not None), default=0))

    for ax, (name, ds, rf), (med, lo, hi), det in zip(axes[:, 0], items, stats, dets):
        ax.set_facecolor(SURFACE)
        start = ds.arrival - timedelta(days=days_before)
        ax.axvspan(start - timedelta(hours=12), ds.arrival - timedelta(hours=12), color=WINDOW_PRE, lw=0, zorder=0)
        ax.axvspan(
            ds.arrival - timedelta(hours=12),
            ds.arrival + timedelta(days=stay_days - 1, hours=12),
            color=WINDOW_STAY,
            lw=0,
            zorder=0,
        )
        ax.bar(rf.dates, med, width=0.7, color=SERIES, zorder=2, label="Ensemble median (P10–P90)")
        err = [[m - l for m, l in zip(med, lo)], [h - m for m, h in zip(med, hi)]]
        ax.errorbar(rf.dates, med, yerr=err, fmt="none", ecolor=TEXT_2, elinewidth=1, capsize=0, zorder=3)
        dd = [(d, v) for d, v in zip(rf.dates, det) if v is not None]
        ax.plot(
            [d for d, _ in dd],
            [v for _, v in dd],
            ls="none",
            marker="o",
            ms=6,
            mfc=SERIES_2,
            mec=SURFACE,
            mew=1.5,
            zorder=4,
            label="Deterministic models (mean)",
        )
        # selective direct labels: only the two biggest days (by the larger of the two estimates)
        peak = [max(m, d or 0) for m, d in zip(med, det)]
        for i in sorted(range(len(peak)), key=lambda i: -peak[i])[:2]:
            if peak[i] >= 5:
                ax.annotate(
                    f"{peak[i]:.0f}",
                    (rf.dates[i], max(hi[i], det[i] or 0)),
                    xytext=(0, 3),
                    textcoords="offset points",
                    ha="center",
                    fontsize=8,
                    color=TEXT,
                )
        stage = f"{ds.stage}  " if ds.stage else ""
        ax.set_title(
            f"{stage}{name} — arrive {ds.arrival:%a %d %b} · ~{ds.snow_cm:.0f} cm in window",
            loc="left",
            fontsize=10,
            color=TEXT,
        )
        ax.set_ylim(0, ymax * 1.15)
        ax.set_ylabel("cm / day", fontsize=8, color=TEXT_2)
        ax.grid(axis="y", color=GRID, lw=0.6, zorder=1)
        ax.tick_params(colors=TEXT_2, labelsize=8, length=0)
        for side in ("top", "right", "left"):
            ax.spines[side].set_visible(False)
        ax.spines["bottom"].set_color(GRID)

    axes[-1, 0].set_xlim(items[0][2].dates[0] - timedelta(hours=20), items[0][2].dates[-1] + timedelta(hours=20))
    handles, labels = axes[0, 0].get_legend_handles_labels()
    fig.legend(handles, labels, loc="upper right", ncol=2, fontsize=8, frameon=False, labelcolor=TEXT_2)
    axes[-1, 0].xaxis.set_major_locator(mdates.DayLocator(interval=2))
    axes[-1, 0].xaxis.set_major_formatter(mdates.DateFormatter("%a %d"))
    fig.text(
        0.01,
        0.005,
        "Daily snowfall at mid-mountain (cm). Shaded: 3 days before arrival (light) + 6 ski days.",
        fontsize=7,
        color=TEXT_2,
    )
    fig.tight_layout(rect=(0, 0.02, 1, 0.97))
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=150, facecolor=SURFACE)
    plt.close(fig)
    return buf.getvalue()
