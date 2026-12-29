"""Open-Meteo client: deterministic models + ensembles, batched across all resorts, with a disk cache."""

from __future__ import annotations

import hashlib
import json
import statistics
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Sequence

import httpx

from powder.config import ROOT, ForecastCfg, Resort

FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
ENSEMBLE_URL = "https://ensemble-api.open-meteo.com/v1/ensemble"
CACHE_DIR = ROOT / ".cache" / "openmeteo"

Series = list[float | None]


@dataclass
class ModelSeries:
    """One deterministic model's daily series for a resort, aligned to ResortForecast.dates."""

    snow_mid: Series  # cm
    rain_mid: Series  # mm
    precip_mid: Series  # mm
    freezing_max: Series  # m, daily max freezing level (from hourly)
    depth_mid_cm: Series  # cm, end-of-day snow depth (from hourly)
    gust_summit: Series  # km/h
    snow_summit: Series  # cm
    # Optional extras (empty in backtests / old fixtures; scoring treats a missing value as unknown)
    snow_temp_c: Series = field(default_factory=list)  # snow-weighted air temp at mid while it snowed (°C)
    sun_frac: Series = field(default_factory=list)  # sunshine / daylight duration, 0..1
    snow_overnight: Series = field(default_factory=list)  # cm, snowfall 00-09 local (lands before the lifts open)
    snow_lifts: Series = field(default_factory=list)  # cm, snowfall 09-16 local (falls while you ski)
    vis_lifts: Series = field(default_factory=list)  # m, median visibility 09-16 local (None if the model has none)


@dataclass
class ResortForecast:
    resort_id: str
    dates: list[date]
    det: dict[str, ModelSeries] = field(default_factory=dict)
    ens: list[Series] = field(default_factory=list)  # members x days, snowfall at mid (cm)
    ens_counts: dict[str, int] = field(default_factory=dict)  # members per ensemble model


# ------------------------------------------------------------------- HTTP


def _get(url: str, params: dict[str, Any], ttl_minutes: int, client: httpx.Client | None = None) -> Any:
    key = hashlib.sha256((url + json.dumps(params, sort_keys=True)).encode()).hexdigest()[:24]
    path = CACHE_DIR / f"{key}.json"
    if ttl_minutes > 0 and path.exists() and time.time() - path.stat().st_mtime < ttl_minutes * 60:
        return json.loads(path.read_text())

    own = client is None
    client = client or httpx.Client(timeout=90)
    try:
        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                r = client.get(url, params=params)
                if r.status_code == 429 or r.status_code >= 500:
                    raise httpx.HTTPStatusError(f"{r.status_code}", request=r.request, response=r)
                data = r.json()
                if isinstance(data, dict) and data.get("error"):
                    raise RuntimeError(f"Open-Meteo error: {data.get('reason')}")
                r.raise_for_status()
                break
            except (httpx.TransportError, httpx.HTTPStatusError) as exc:
                last_exc = exc
                time.sleep(2 * (attempt + 1))
        else:
            raise RuntimeError(f"Open-Meteo request failed: {last_exc}")
    finally:
        if own:
            client.close()

    if ttl_minutes > 0:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data))
    return data


def _as_list(data: Any) -> list[dict]:
    return data if isinstance(data, list) else [data]


def _coords(resorts: Sequence[Resort], elev: str) -> dict[str, str]:
    elevations = [{"mid": r.mid, "summit": r.summit_m, "base": r.base_m}[elev] for r in resorts]
    return {
        "latitude": ",".join(f"{r.lat:.4f}" for r in resorts),
        "longitude": ",".join(f"{r.lon:.4f}" for r in resorts),
        "elevation": ",".join(str(e) for e in elevations),
    }


def _var(block: dict, var: str, model: str, single: bool) -> Series:
    """Open-Meteo suffixes variables with _<model> when several models are requested."""
    key = var if single else f"{var}_{model}"
    return list(block.get(key) or [None] * len(block["time"]))


def _hourly_to_daily(times: list[str], values: Series, how: str) -> dict[str, float | None]:
    by_day: dict[str, list[float]] = defaultdict(list)
    for t, v in zip(times, values):
        if v is not None:
            by_day[t[:10]].append(v)
    out: dict[str, float | None] = {}
    for d, vs in by_day.items():
        out[d] = max(vs) if how == "max" else vs[-1]
    return out


MIN_SNOW_FOR_TEMP_CM = 0.5


def _snow_temp_daily(times: list[str], snow: Series, temp: Series) -> dict[str, float | None]:
    """Per day: air temperature weighted by hourly snowfall (None when < 0.5 cm fell)."""
    acc: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0])
    for t, s_, tc in zip(times, snow, temp):
        if s_ and tc is not None:
            acc[t[:10]][0] += s_
            acc[t[:10]][1] += s_ * tc
    return {d: (st / sn if sn >= MIN_SNOW_FOR_TEMP_CM else None) for d, (sn, st) in acc.items()}


def _snow_between(times: list[str], snow: Series, start_h: int, end_h: int) -> dict[str, float]:
    """Per day: snowfall in the hours ending in (start_h, end_h] local (Open-Meteo hourly snowfall is the preceding hour's sum)."""
    acc: dict[str, float] = defaultdict(float)
    for t, s_ in zip(times, snow):
        if s_ is not None and start_h < int(t[11:13]) <= end_h:
            acc[t[:10]] += s_
    return dict(acc)


def _median_between(times: list[str], values: Series, start_h: int, end_h: int) -> dict[str, float]:
    """Per day: median of the hourly values in the hours ending in (start_h, end_h] local (days with no values are left out)."""
    by_day: dict[str, list[float]] = defaultdict(list)
    for t, v in zip(times, values):
        if v is not None and start_h < int(t[11:13]) <= end_h:
            by_day[t[:10]].append(v)
    return {d: statistics.median(vs) for d, vs in by_day.items()}


def _ratio(num: Series, den: Series) -> Series:
    return [n / d if n is not None and d else None for n, d in zip(num, den)]


# ------------------------------------------------------------------- fetch


def fetch_deterministic(resorts: Sequence[Resort], cfg: ForecastCfg) -> dict[str, ResortForecast]:
    models = cfg.deterministic_models
    single = len(models) == 1
    common = {"models": ",".join(models), "forecast_days": cfg.forecast_days, "timezone": "auto"}

    mid = _as_list(
        _get(
            FORECAST_URL,
            {
                **_coords(resorts, "mid"),
                **common,
                "daily": "snowfall_sum,rain_sum,precipitation_sum,sunshine_duration,daylight_duration",
                "hourly": "freezing_level_height,snow_depth,snowfall,temperature_2m,visibility",
            },
            cfg.cache_ttl_minutes,
        )
    )
    summit = _as_list(
        _get(
            FORECAST_URL,
            {**_coords(resorts, "summit"), **common, "daily": "snowfall_sum,wind_gusts_10m_max"},
            cfg.cache_ttl_minutes,
        )
    )

    out: dict[str, ResortForecast] = {}
    for resort, m, s in zip(resorts, mid, summit):
        day_strs = m["daily"]["time"]
        rf = ResortForecast(resort.id, [date.fromisoformat(d) for d in day_strs])
        s_index = {d: i for i, d in enumerate(s["daily"]["time"])}
        h = m["hourly"]
        for model in models:
            frz = _hourly_to_daily(h["time"], _var(h, "freezing_level_height", model, single), "max")
            depth = _hourly_to_daily(h["time"], _var(h, "snow_depth", model, single), "last")
            gust = _var(s["daily"], "wind_gusts_10m_max", model, single)
            ssnow = _var(s["daily"], "snowfall_sum", model, single)
            hsnow = _var(h, "snowfall", model, single)
            stemp = _snow_temp_daily(h["time"], hsnow, _var(h, "temperature_2m", model, single))
            overnight = _snow_between(h["time"], hsnow, 0, 9)
            lifts = _snow_between(h["time"], hsnow, 9, 16)
            vis = _median_between(h["time"], _var(h, "visibility", model, single), 9, 16)
            rf.det[model] = ModelSeries(
                snow_mid=_var(m["daily"], "snowfall_sum", model, single),
                rain_mid=_var(m["daily"], "rain_sum", model, single),
                precip_mid=_var(m["daily"], "precipitation_sum", model, single),
                freezing_max=[frz.get(d) for d in day_strs],
                depth_mid_cm=[(depth[d] * 100 if depth.get(d) is not None else None) for d in day_strs],
                gust_summit=[gust[s_index[d]] if d in s_index else None for d in day_strs],
                snow_summit=[ssnow[s_index[d]] if d in s_index else None for d in day_strs],
                snow_temp_c=[stemp.get(d) for d in day_strs],
                sun_frac=_ratio(
                    _var(m["daily"], "sunshine_duration", model, single),
                    _var(m["daily"], "daylight_duration", model, single),
                ),
                snow_overnight=[overnight.get(d) for d in day_strs],
                snow_lifts=[lifts.get(d) for d in day_strs],
                vis_lifts=[vis.get(d) for d in day_strs],
            )
        out[resort.id] = rf
    return out


def _ensemble_model_of(key: str) -> str:
    # snowfall_sum | snowfall_sum_member07 | snowfall_sum_<suffix> | snowfall_sum_member07_<suffix>
    rest = key.removeprefix("snowfall_sum").lstrip("_")
    parts = rest.split("_", 1)
    if parts[0].startswith("member"):
        return parts[1] if len(parts) > 1 else "default"
    return rest or "default"


def fetch_ensemble(resorts: Sequence[Resort], cfg: ForecastCfg, forecasts: dict[str, ResortForecast]) -> None:
    """Adds pooled ensemble members (snowfall at mid elevation) to existing ResortForecasts."""
    data = _as_list(
        _get(
            ENSEMBLE_URL,
            {
                **_coords(resorts, "mid"),
                "daily": "snowfall_sum",
                "models": ",".join(cfg.ensemble_models),
                "forecast_days": cfg.forecast_days,
                "timezone": "auto",
            },
            cfg.cache_ttl_minutes,
        )
    )
    for resort, block in zip(resorts, data):
        rf = forecasts[resort.id]
        idx = {d: i for i, d in enumerate(block["daily"]["time"])}
        counts: dict[str, int] = defaultdict(int)
        for key, values in block["daily"].items():
            if not key.startswith("snowfall_sum"):
                continue
            if all(v is None for v in values):
                continue
            rf.ens.append(
                [values[idx[d.isoformat()]] if d.isoformat() in idx else None for d in rf.dates]
            )
            counts[_ensemble_model_of(key)] += 1
        rf.ens_counts = dict(counts)


PAST_DAYS = 7


def fetch_past_snow(
    resorts: Sequence[Resort], cfg: ForecastCfg, days: int = PAST_DAYS
) -> dict[str, dict[str, dict[date, float]]]:
    """Snow that already fell over the last `days` days (model analysis, mean of the deterministic
    models), at the summit ("top") and the base ("bottom"): {resort_id: {"top": {day: cm}, ...}}.
    Used to catch up resort snow reports that lag behind a storm."""
    models = cfg.deterministic_models
    single = len(models) == 1
    out: dict[str, dict[str, dict[date, float]]] = {r.id: {} for r in resorts}
    for level, elev in (("top", "summit"), ("bottom", "base")):
        data = _as_list(
            _get(
                FORECAST_URL,
                {
                    **_coords(resorts, elev),
                    "models": ",".join(models),
                    "daily": "snowfall_sum",
                    "past_days": days,
                    "forecast_days": 1,
                    "timezone": "auto",
                },
                cfg.cache_ttl_minutes,
            )
        )
        for resort, block in zip(resorts, data):
            daily = block["daily"]
            per_model = [_var(daily, "snowfall_sum", m, single) for m in models]
            by_day: dict[date, float] = {}
            for i, d in enumerate(daily["time"]):
                vals = [s[i] for s in per_model if s[i] is not None]
                if vals:
                    by_day[date.fromisoformat(d)] = sum(vals) / len(vals)
            out[resort.id][level] = by_day
    return out


def fetch_all(resorts: Sequence[Resort], cfg: ForecastCfg) -> dict[str, ResortForecast]:
    forecasts = fetch_deterministic(resorts, cfg)
    fetch_ensemble(resorts, cfg, forecasts)
    return forecasts


# ------------------------------------------------------------------- fixtures (tests / offline)


def to_jsonable(rf: ResortForecast) -> dict:
    return {
        "resort_id": rf.resort_id,
        "dates": [d.isoformat() for d in rf.dates],
        "det": {m: vars(s) for m, s in rf.det.items()},
        "ens": rf.ens,
        "ens_counts": rf.ens_counts,
    }


def from_jsonable(d: dict) -> ResortForecast:
    return ResortForecast(
        resort_id=d["resort_id"],
        dates=[date.fromisoformat(x) for x in d["dates"]],
        det={m: ModelSeries(**s) for m, s in d["det"].items()},
        ens=d["ens"],
        ens_counts=d.get("ens_counts", {}),
    )


def save_fixture(rf: ResortForecast, path: Path) -> None:
    path.write_text(json.dumps(to_jsonable(rf)))


def load_fixture(path: Path) -> ResortForecast:
    return from_jsonable(json.loads(path.read_text()))
