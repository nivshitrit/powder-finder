"""Storm scoring per resort x candidate arrival date, and the GO gate.

Window for arrival date D (first ski day) with a 6-day stay: [D-3, D+5].
A model / ensemble member only counts for a date if it covers the *core* of the window,
[D-3, D+1] (the snow you arrive to). Days beyond a model's horizon count as 0 cm,
which keeps the estimate conservative.
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass, field
from datetime import date, timedelta

from powder.config import Config, Resort
from powder.forecast import ResortForecast, Series
from powder.snowreport import SnowReport

CORE_DAYS_AFTER = 1  # core window = [D - days_before, D + 1]
SNOWLINE_BELOW_FREEZING_M = 300  # snow usually turns to rain ~300 m below the 0 °C level
FRESH_SETTLE = 0.5  # fresh snow settles to roughly half its depth within a few days

STAGE_RANK = {"GO": 1, None: 0}


@dataclass
class DateScore:
    resort_id: str
    arrival: date
    lead: int
    det_cm: dict[str, float | None] = field(default_factory=dict)  # None = model doesn't cover core
    ens_median: float | None = None
    ens_p10: float | None = None
    ens_p90: float | None = None
    ens_members: int = 0
    ens_p_go: float | None = None  # share of ensemble members with >= go.cm in the window
    summit_cm: float | None = None
    snow_cm: float = 0.0  # best estimate of fresh snow in window (deterministic mean)
    weighted_cm: float = 0.0
    rain_days: int = 0
    wind_days: int = 0
    base_cm: float | None = None
    base_src: str | None = None  # "resort" = resort report + forecast snow, "model" = model snow depth
    rain_factor: float = 1.0
    wind_factor: float = 1.0
    base_factor: float = 1.0
    snow_temp_c: float | None = None  # snow-weighted air temperature at mid while it snowed in the window
    quality: str | None = None  # "cold" (light powder) | "heavy" (dense, wet) | None
    quality_factor: float = 1.0
    bluebird_days: list[date] = field(default_factory=list)  # powder + clear-sky ski days
    bluebird_fresh_cm: list[float] = field(default_factory=list)  # fresh snow on each bluebird day (same order)
    bluebird_factor: float = 1.0
    whiteout_days: list[date] = field(default_factory=list)  # heavy snow or no visibility while the lifts run
    score: float = 0.0
    stage: str | None = None
    models_over: int = 0  # deterministic models with >= go.cm


def _window_sum(
    series: Series, dates: list[date], start: date, weights: list[float], core_len: int
) -> tuple[float, float, bool]:
    """Returns (raw sum, weighted sum, covers_core)."""
    idx = {d: i for i, d in enumerate(dates)}
    raw = weighted = 0.0
    covered_core = True
    for k, w in enumerate(weights):
        i = idx.get(start + timedelta(days=k))
        v = series[i] if i is not None else None
        if v is None:
            if k < core_len:
                covered_core = False
            continue
        raw += v
        weighted += v * w
    return raw, weighted, covered_core


def _day_values(rf: ResortForecast, attr: str, day: date) -> list[float]:
    try:
        i = rf.dates.index(day)
    except ValueError:
        return []
    out = []
    for s in rf.det.values():
        series = getattr(s, attr)
        if i < len(series) and (v := series[i]) is not None:
            out.append(v)
    return out


def _day_mean(rf: ResortForecast, attr: str, day: date) -> float | None:
    vals = _day_values(rf, attr, day)
    return statistics.mean(vals) if vals else None


def bluebird_fresh(rf: ResortForecast, day: date, cfg: Config) -> float | None:
    """Fresh snow on `day` if it's a bluebird day (powder + clear skies), else None.

    Powder: >= bluebird_fresh_cm in the 2 days before plus overnight (00-09), with < bluebird_lift_snow_cm falling
    09-16. Clear: sunshine >= bluebird_sun_frac in every trusted model covering the day, and at least
    bluebird_min_models of them must cover it (GFS sunshine is ignored: it forecasts sun on heavy-snow days).
    """
    sc = cfg.score
    try:
        i = rf.dates.index(day)
    except ValueError:
        return None
    trusted = [rf.det[m] for m in sc.bluebird_sun_models if m in rf.det]
    sun = [s.sun_frac[i] for s in trusted if i < len(s.sun_frac) and s.sun_frac[i] is not None]
    if not sun or len(sun) < min(sc.bluebird_min_models, len(trusted)) or min(sun) < sc.bluebird_sun_frac:
        return None
    lifts = _day_mean(rf, "snow_lifts", day)
    if lifts is None:  # no hourly split (backtests, old fixtures): assume the day's snow fell while skiing
        lifts = _day_mean(rf, "snow_mid", day) or 0.0
    if lifts >= sc.bluebird_lift_snow_cm:
        return None
    fresh = sum(_day_mean(rf, "snow_mid", day - timedelta(days=k)) or 0.0 for k in (1, 2))
    fresh += _day_mean(rf, "snow_overnight", day) or 0.0
    return round(fresh, 1) if fresh >= sc.bluebird_fresh_cm else None


def is_whiteout(rf: ResortForecast, day: date, cfg: Config) -> bool:
    """Poor visibility while the lifts run (median 09-16 below whiteout_vis_m, mean of the models that report it), or a
    blizzard: >= whiteout_lift_snow_cm falling 09-16 with summit gusts above whiteout_gust_kmh. Heavy snow in calm air
    isn't a whiteout. Unknown without hourly data (backtests, old fixtures)."""
    sc = cfg.score
    vis = _day_mean(rf, "vis_lifts", day)
    if vis is not None and vis < sc.whiteout_vis_m:
        return True
    lifts = _day_mean(rf, "snow_lifts", day)
    gust = _day_mean(rf, "gust_summit", day)
    return lifts is not None and gust is not None and lifts >= sc.whiteout_lift_snow_cm and gust > sc.whiteout_gust_kmh


def _quantile(xs: list[float], q: float) -> float:
    xs = sorted(xs)
    if len(xs) == 1:
        return xs[0]
    pos = q * (len(xs) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(xs) - 1)
    return xs[lo] + (xs[hi] - xs[lo]) * (pos - lo)


def projected_base(
    rf: ResortForecast, arrival: date, today: date, report: SnowReport | None
) -> tuple[float | None, str | None]:
    """Mid-mountain snow depth expected on the arrival day.

    Preferred: the resort's reported depth today (mean of top and bottom = ~mid-mountain) plus the
    settled forecast snowfall from today to arrival. Fallback (no report, e.g. backtests): the most
    generous model's snow depth, which sits on the model grid and is often below mid-mountain.
    """
    # resort numbers, caught up with snow that fell after the report's last snowfall (settled)
    reported = (
        [
            v + FRESH_SETTLE * (since or 0.0)
            for v, since in ((report.top_cm, report.since_top_cm), (report.bottom_cm, report.since_bottom_cm))
            if v is not None
        ]
        if report
        else []
    )
    if reported:
        fresh = 0.0
        for k in range((arrival - today).days + 1):
            day_snow = _day_values(rf, "snow_mid", today + timedelta(days=k))
            if day_snow:
                fresh += statistics.mean(day_snow)
        return round(statistics.mean(reported) + FRESH_SETTLE * fresh), "resort"
    depth = _day_values(rf, "depth_mid_cm", arrival)
    return (round(max(depth)), "model") if depth else (None, None)


def score_date(
    rf: ResortForecast,
    resort: Resort,
    arrival: date,
    today: date,
    cfg: Config,
    report: SnowReport | None = None,
) -> DateScore:
    sc, al = cfg.score, cfg.alerts
    start = arrival - timedelta(days=sc.days_before)
    core_len = sc.days_before + CORE_DAYS_AFTER + 1
    ds = DateScore(resort.id, arrival, (arrival - today).days)

    # deterministic models
    det_weighted: list[float] = []
    det_raw: list[float] = []
    summit: list[float] = []
    for model, s in rf.det.items():
        raw, wtd, ok = _window_sum(s.snow_mid, rf.dates, start, sc.weights, core_len)
        ds.det_cm[model] = round(raw, 1) if ok else None
        if ok:
            det_raw.append(raw)
            det_weighted.append(wtd)
            sraw, _, sok = _window_sum(s.snow_summit, rf.dates, start, sc.weights, core_len)
            if sok:
                summit.append(sraw)
    ds.models_over = sum(1 for v in ds.det_cm.values() if v is not None and v >= al.go.cm)
    if summit:
        ds.summit_cm = round(statistics.mean(summit), 1)

    # ensemble (pooled members)
    ens_raw: list[float] = []
    ens_wtd: list[float] = []
    for member in rf.ens:
        raw, wtd, ok = _window_sum(member, rf.dates, start, sc.weights, core_len)
        if ok:
            ens_raw.append(raw)
            ens_wtd.append(wtd)
    ds.ens_members = len(ens_raw)
    if ens_raw:
        ds.ens_median = round(statistics.median(ens_raw), 1)
        ds.ens_p10 = round(_quantile(ens_raw, 0.1), 1)
        ds.ens_p90 = round(_quantile(ens_raw, 0.9), 1)
        ds.ens_p_go = round(sum(v >= al.go.cm for v in ens_raw) / len(ens_raw), 2)

    # best estimate: deterministic consensus, ensemble median as a fallback
    if det_raw:
        ds.snow_cm = statistics.mean(det_raw)
        ds.weighted_cm = statistics.mean(det_weighted)
    elif ens_raw:
        ds.snow_cm = statistics.median(ens_raw)
        ds.weighted_cm = statistics.median(ens_wtd)

    # per-day consensus (deterministic-model mean)
    fallen = 0.0  # window snow before the current day
    temp_w = temp_sum = 0.0
    for k in range(sc.days_before + sc.stay_days):
        day = start + timedelta(days=k)
        snow = _day_mean(rf, "snow_mid", day) or 0.0
        rain = _day_values(rf, "rain_mid", day)
        precip = _day_values(rf, "precip_mid", day)
        frz = _day_values(rf, "freezing_max", day)
        rainy = bool(rain) and statistics.mean(rain) >= sc.rain_mm
        warm_wet = (
            bool(precip)
            and bool(frz)
            and statistics.mean(precip) >= sc.rain_mm
            and statistics.mean(frz) - SNOWLINE_BELOW_FREEZING_M > resort.mid
        )
        # rain before the storm just firms up the base; rain on fresh snow ruins it
        if (rainy or warm_wet) and fallen >= sc.rain_on_snow_cm:
            ds.rain_days += 1
        if (t := _day_mean(rf, "snow_temp_c", day)) is not None and snow > 0:
            temp_w += snow
            temp_sum += snow * t
        if k >= sc.days_before:  # stay days only
            gust = _day_values(rf, "gust_summit", day)
            windy = bool(gust) and statistics.mean(gust) > sc.gust_kmh
            ds.wind_days += windy
            if is_whiteout(rf, day, cfg):
                ds.whiteout_days.append(day)
            if not windy and (fresh := bluebird_fresh(rf, day, cfg)) is not None:
                ds.bluebird_days.append(day)
                ds.bluebird_fresh_cm.append(fresh)
        fallen += snow

    if temp_w >= 5:  # enough snow to judge its quality
        ds.snow_temp_c = round(temp_sum / temp_w, 1)
        if ds.snow_temp_c <= sc.cold_snow_c:
            ds.quality, ds.quality_factor = "cold", sc.cold_snow_factor
        elif ds.snow_temp_c > sc.heavy_snow_c:
            ds.quality, ds.quality_factor = "heavy", sc.heavy_snow_factor
    ds.bluebird_factor = min(sc.bluebird_max_factor, 1 + sc.bluebird_day_bonus * len(ds.bluebird_days))

    ds.base_cm, ds.base_src = projected_base(rf, arrival, today, report)

    ds.rain_factor = max(sc.rain_floor, 1 - sc.rain_day_penalty * ds.rain_days)
    ds.wind_factor = max(0.0, 1 - sc.wind_day_penalty * ds.wind_days)
    if ds.base_cm is None:
        ds.base_factor = 1.0
    elif ds.base_cm < sc.thin_base_cm:
        ds.base_factor = sc.thin_base_factor
    elif ds.base_cm >= sc.deep_base_cm:
        ds.base_factor = sc.deep_base_factor
    else:
        ds.base_factor = 1.0
    ds.score = round(
        ds.weighted_cm * ds.rain_factor * ds.wind_factor * ds.base_factor * ds.quality_factor * ds.bluebird_factor, 1
    )
    ds.snow_cm = round(ds.snow_cm, 1)
    ds.weighted_cm = round(ds.weighted_cm, 1)

    ds.stage = stage_for(ds, cfg)
    return ds


def stage_for(ds: DateScore, cfg: Config) -> str | None:
    go = cfg.alerts.go
    ens_agrees = ds.ens_median is None or ds.ens_median >= go.min_ens_ratio * go.cm
    if (
        go.lead_min <= ds.lead <= go.lead_max
        and ds.models_over >= go.min_models
        and ds.score >= go.min_score
        and ens_agrees
    ):
        return "GO"
    return None


def candidate_dates(today: date, cfg: Config) -> list[date]:
    go = cfg.alerts.go
    return [today + timedelta(days=n) for n in range(go.lead_min, go.lead_max + 1)]


def score_resort(
    rf: ResortForecast, resort: Resort, today: date, cfg: Config, report: SnowReport | None = None
) -> list[DateScore]:
    return [score_date(rf, resort, d, today, cfg, report) for d in candidate_dates(today, cfg)]


def best(scores: list[DateScore]) -> DateScore:
    """Passing dates first, then highest score."""
    return max(scores, key=lambda s: (STAGE_RANK[s.stage], s.score))
