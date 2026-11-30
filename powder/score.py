"""Storm scoring per resort x candidate arrival date, and WATCH / GO staging.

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

CORE_DAYS_AFTER = 1  # core window = [D - days_before, D + 1]
SNOWLINE_BELOW_FREEZING_M = 300  # snow usually turns to rain ~300 m below the 0 °C level

STAGE_RANK = {"GO": 2, "WATCH": 1, None: 0}


@dataclass
class DateScore:
    resort_id: str
    arrival: date
    lead: int
    det_cm: dict[str, float | None] = field(default_factory=dict)  # None = model doesn't cover core
    ens_median: float | None = None
    ens_p10: float | None = None
    ens_p90: float | None = None
    ens_prob: float | None = None  # P(fresh >= watch.prob_cm)
    ens_members: int = 0
    summit_cm: float | None = None
    snow_cm: float = 0.0  # best estimate of fresh snow in window (det mean close in, ens median far out)
    weighted_cm: float = 0.0
    rain_days: int = 0
    wind_days: int = 0
    base_cm: float | None = None
    rain_factor: float = 1.0
    wind_factor: float = 1.0
    base_factor: float = 1.0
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
    return [v for s in rf.det.values() if (v := getattr(s, attr)[i]) is not None]


def _quantile(xs: list[float], q: float) -> float:
    xs = sorted(xs)
    if len(xs) == 1:
        return xs[0]
    pos = q * (len(xs) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(xs) - 1)
    return xs[lo] + (xs[hi] - xs[lo]) * (pos - lo)


def score_date(rf: ResortForecast, resort: Resort, arrival: date, today: date, cfg: Config) -> DateScore:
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
        ds.ens_prob = round(sum(1 for x in ens_raw if x >= al.watch.prob_cm) / len(ens_raw), 2)

    # best estimate: deterministic consensus close in, ensemble median further out
    if ds.lead <= al.go.lead_max and det_raw:
        ds.snow_cm = statistics.mean(det_raw)
        ds.weighted_cm = statistics.mean(det_weighted)
    elif ens_raw:
        ds.snow_cm = statistics.median(ens_raw)
        ds.weighted_cm = statistics.median(ens_wtd)
    elif det_raw:
        ds.snow_cm = statistics.mean(det_raw)
        ds.weighted_cm = statistics.mean(det_weighted)

    # penalties (deterministic consensus per day)
    for k in range(sc.days_before + sc.stay_days):
        day = start + timedelta(days=k)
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
        if rainy or warm_wet:
            ds.rain_days += 1
        if k >= sc.days_before:  # stay days only
            gust = _day_values(rf, "gust_summit", day)
            if gust and statistics.mean(gust) > sc.gust_kmh:
                ds.wind_days += 1

    depth = _day_values(rf, "depth_mid_cm", arrival)
    # model snow depth is on the model grid (often below mid-mountain) -> take the most generous model
    ds.base_cm = round(max(depth)) if depth else None

    ds.rain_factor = max(sc.rain_floor, 1 - sc.rain_day_penalty * ds.rain_days)
    ds.wind_factor = max(0.0, 1 - sc.wind_day_penalty * ds.wind_days)
    ds.base_factor = sc.thin_base_factor if ds.base_cm is not None and ds.base_cm < sc.thin_base_cm else 1.0
    ds.score = round(ds.weighted_cm * ds.rain_factor * ds.wind_factor * ds.base_factor, 1)
    ds.snow_cm = round(ds.snow_cm, 1)
    ds.weighted_cm = round(ds.weighted_cm, 1)

    ds.stage = stage_for(ds, cfg)
    return ds


def stage_for(ds: DateScore, cfg: Config) -> str | None:
    go, watch = cfg.alerts.go, cfg.alerts.watch
    ens_agrees = ds.ens_median is None or ds.ens_median >= go.min_ens_ratio * go.cm
    if (
        go.lead_min <= ds.lead <= go.lead_max
        and ds.models_over >= go.min_models
        and ds.score >= go.min_score
        and ens_agrees
    ):
        return "GO"
    if (
        watch.lead_min <= ds.lead <= watch.lead_max
        and ds.ens_median is not None
        and ds.ens_prob is not None
        and ds.ens_median >= watch.median_cm
        and ds.ens_prob >= watch.prob_min
        and ds.score >= watch.min_score
    ):
        return "WATCH"
    return None


def candidate_dates(today: date, cfg: Config) -> list[date]:
    lo = min(cfg.alerts.go.lead_min, cfg.alerts.watch.lead_min)
    hi = max(cfg.alerts.go.lead_max, cfg.alerts.watch.lead_max)
    return [today + timedelta(days=n) for n in range(lo, hi + 1)]


def score_resort(rf: ResortForecast, resort: Resort, today: date, cfg: Config) -> list[DateScore]:
    return [score_date(rf, resort, d, today, cfg) for d in candidate_dates(today, cfg)]


def best(scores: list[DateScore]) -> DateScore:
    """Highest stage first, then highest score."""
    return max(scores, key=lambda s: (STAGE_RANK[s.stage], s.score))
