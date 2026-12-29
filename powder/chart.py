"""Snowfall chart (PNG) for the Telegram alert: one panel per resort.

Each panel: one bar per day = forecast new snow at mid-mountain (deterministic-model mean where the models
cover the day, ensemble median beyond), with its value on top. Ski days [D, D+5] are shaded,
with dark bold bars; the rest are light. Under the day labels: max summit wind gust per day (km/h, deterministic-model mean),
red and bold above the lift-hold threshold. "WO" over a ski day marks a whiteout (no visibility, or heavy snow + wind). Under the title: snow depth now at top/bottom,
as reported by the resort (snow-forecast.com).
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
from powder.score import DateScore  # noqa: E402
from powder.snowreport import SnowReport  # noqa: E402

SURFACE = "#fcfcfb"
TEXT = "#0b0b0b"
TEXT_2 = "#52514e"
MUTED = "#8a8985"
GRID = "#e4e3df"
BAR = "#2a78d6"  # new snow on a ski day
BAR_OUT = "#a9c8ef"  # new snow outside the ski days (same hue, lighter)
WINDOW_STAY = "#dce9f9"
WINDY = "#c8442f"  # gusts above the lift-hold threshold


def daily_snow(rf: ResortForecast) -> list[float]:
    """Best estimate per day: deterministic-model mean where models cover the day, ensemble median beyond."""
    out = []
    for i in range(len(rf.dates)):
        det = [s.snow_mid[i] for s in rf.det.values() if s.snow_mid[i] is not None]
        if det:
            out.append(statistics.mean(det))
            continue
        ens = [m[i] for m in rf.ens if m[i] is not None]
        out.append(statistics.median(ens) if ens else 0.0)
    return out


def daily_gust(rf: ResortForecast) -> list[float | None]:
    """Max summit wind gust per day (km/h): deterministic-model mean; None beyond the models' range."""
    out: list[float | None] = []
    for i in range(len(rf.dates)):
        g = [s.gust_summit[i] for s in rf.det.values() if s.gust_summit[i] is not None]
        out.append(statistics.mean(g) if g else None)
    return out


def depth_line(report: SnowReport | None, ds: DateScore | None = None) -> str:
    """Resort-reported depth (with when it last snowed, so a stale report is visible) and the
    projected mid-mountain depth on arrival, which adds the forecast snow shown in the bars."""

    def cm(v: float | None) -> str:
        return "n/a" if v is None else f"{v:.0f} cm"

    def level(v: int | None, since: float | None) -> str:
        # "(+N new)" = model snow that fell after the report's last snowfall, not in its numbers yet
        extra = f" (+{since:.0f} new)" if v is not None and since is not None and since >= 1 else ""
        return cm(v) + extra

    top = level(report.top_cm, report.since_top_cm) if report else cm(None)
    bottom = level(report.bottom_cm, report.since_bottom_cm) if report else cm(None)
    line = f"Resort report   Top: {top}   Bottom: {bottom}"
    last = report.last_snow_date if report else None
    if last:
        line += f"   (last snow {last:%d %b}" + (f", {report.fresh_cm} cm" if report.fresh_cm else "") + ")"
    if ds is not None and ds.base_cm is not None:
        src = "" if ds.base_src == "resort" else " (model)"
        line += f"   →   ~{ds.base_cm:.0f} cm mid on {ds.arrival:%a %d}{src}"
    return line


Item = tuple[str, DateScore, ResortForecast, SnowReport | None]
PANELS_PER_IMAGE = 4


def _ymax(items: list[Item]) -> float:
    return max(5.0, *(max(daily_snow(rf), default=0) for _, _, rf, _ in items)) * 1.22


def render_all(
    items: list[Item],
    stay_days: int,
    per_image: int = PANELS_PER_IMAGE,
    gust_kmh: float = 70.0,
) -> list[bytes]:
    """Every resort gets a panel; split across several PNGs of up to `per_image` panels each.
    All images share one y-scale so resorts compare across images too."""
    ymax = _ymax(items)
    return [
        render(items[i : i + per_image], stay_days, ymax=ymax, gust_kmh=gust_kmh) for i in range(0, len(items), per_image)
    ]


def render(
    items: list[Item], stay_days: int, ymax: float | None = None, gust_kmh: float = 70.0
) -> bytes:
    n = len(items)
    fig, axes = plt.subplots(n, 1, figsize=(9, 3.3 * n + 0.3), sharex=True, squeeze=False)
    fig.patch.set_facecolor(SURFACE)
    snows = [daily_snow(rf) for _, _, rf, _ in items]
    ymax = ymax or _ymax(items)  # shared scale so panels compare
    h = timedelta(hours=12)

    for ax, (name, ds, rf, report), snow in zip(axes[:, 0], items, snows):
        ax.set_facecolor(SURFACE)
        end = ds.arrival + timedelta(days=stay_days - 1)
        ax.axvspan(ds.arrival - h, end + h, color=WINDOW_STAY, lw=0, zorder=0)
        ax.text(ds.arrival - h + timedelta(hours=3), ymax * 0.97, "ski days", fontsize=7, color=MUTED, va="top")

        inside = [ds.arrival <= d <= end for d in rf.dates]
        ax.bar(rf.dates, snow, width=0.72, color=[BAR if i else BAR_OUT for i in inside], zorder=2)
        for d, v, i in zip(rf.dates, snow, inside):
            if v >= 0.5:
                ax.annotate(
                    f"{v:.0f}",
                    (d, v),
                    xytext=(0, 2),
                    textcoords="offset points",
                    ha="center",
                    fontsize=8,
                    color=TEXT if i else TEXT_2,
                    fontweight="bold" if i else "normal",
                )

        # whiteout marker over ski days with poor visibility or a blizzard while the lifts run
        for d in ds.whiteout_days:
            ax.text(d, ymax * 0.86, "WO", ha="center", va="top", fontsize=7, color=TEXT_2, fontweight="bold", zorder=3)

        # wind row under the day labels: max summit gust, km/h
        wind_y = -0.22
        ax.text(-0.025, wind_y, "gust\nkm/h", transform=ax.transAxes, ha="right", va="center", fontsize=6.5, color=MUTED)
        for d, g in zip(rf.dates, daily_gust(rf)):
            if g is None:
                continue
            windy = g > gust_kmh
            ax.annotate(
                f"{g:.0f}",
                (d, wind_y),
                xycoords=("data", "axes fraction"),
                ha="center",
                va="center",
                fontsize=7.5,
                color=WINDY if windy else TEXT_2,
                fontweight="bold" if windy else "normal",
                annotation_clip=False,
            )

        ax.set_title(
            f"{name} — arrive {ds.arrival:%a %d %b} · ~{ds.snow_cm:.0f} cm in window",
            loc="left",
            fontsize=10,
            color=TEXT,
            pad=18,
        )
        ax.text(0, 1.03, depth_line(report, ds), transform=ax.transAxes, fontsize=8.5, color=TEXT_2)
        ax.set_ylim(0, ymax)
        ax.set_ylabel("new snow, cm", fontsize=8, color=TEXT_2)
        ax.grid(axis="y", color=GRID, lw=0.6, zorder=1)
        ax.tick_params(colors=TEXT_2, labelsize=7, length=0)
        for side in ("top", "right", "left"):
            ax.spines[side].set_visible(False)
        ax.spines["bottom"].set_color(GRID)

    dates = items[0][2].dates
    axes[-1, 0].set_xlim(dates[0] - timedelta(hours=14), dates[-1] + timedelta(hours=14))
    axes[-1, 0].xaxis.set_major_locator(mdates.DayLocator(interval=1))
    axes[-1, 0].xaxis.set_major_formatter(mdates.DateFormatter("%a\n%d"))
    for ax in axes[:-1, 0]:
        ax.tick_params(labelbottom=True)  # every panel gets its own day labels
    fig.text(
        0.01,
        0.005,
        "Bars: forecast new snow per day at mid-mountain (model mean; ensemble median beyond ~10 days).\n"
        f"Gust: max summit wind, red = above {gust_kmh:.0f} km/h (likely lift holds). WO = whiteout: no visibility or blizzard 09–16.\n"
        "Depth: resort report (snow-forecast.com); (+N new) = model snow since the report's last snowfall; "
        "→ = projected mid-mountain depth on arrival incl. new + forecast snow (settled).",
        fontsize=6.5,
        color=TEXT_2,
    )
    fig.tight_layout(rect=(0, 0.05, 1, 1), h_pad=1.6)
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=150, facecolor=SURFACE)
    plt.close(fig)
    return buf.getvalue()
