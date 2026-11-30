"""Backtest the GO rule on a past season with Open-Meteo's previous-runs archive.

For an issue day T and lead L (arrival D = T + L), each target day t in the scoring window is
filled with the forecast that was available on T: `snowfall_previous_day{t-T}`. Open-Meteo keeps
lead days 1..7, so the window core [D-3, D+1] is only fully covered for L <= 6; days beyond
lead 7 count as 0 (as in live scoring). "Truth" is the mean of the models' lead-0 snowfall
(the most recent run for each hour) — model snow, not station data, but consistent with what
the alerts are built on.

Ensembles are not archived, so WATCH cannot be backtested this way; only GO is evaluated.
"""

from __future__ import annotations

import argparse
import statistics
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta

from powder.config import Config, Resort, load_config, load_resorts
from powder.forecast import ModelSeries, ResortForecast, _get, _hourly_to_daily
from powder.score import score_date

PREVIOUS_RUNS_URL = "https://previous-runs-api.open-meteo.com/v1/forecast"
MAX_LEAD = 7
BACKTEST_MODELS = ["ecmwf_ifs", "icon_seamless", "gfs_seamless"]  # ecmwf_ifs025 has no archived runs


@dataclass
class Archive:
    dates: list[date]
    # model -> lead -> daily snowfall series aligned to dates (lead 0 = latest run)
    snow: dict[str, dict[int, list[float | None]]]


def fetch_archive(resort: Resort, start: date, end: date, models: list[str]) -> Archive:
    vars_ = ["snowfall"] + [f"snowfall_previous_day{k}" for k in range(1, MAX_LEAD + 1)]
    data = _get(
        PREVIOUS_RUNS_URL,
        {
            "latitude": resort.lat,
            "longitude": resort.lon,
            "elevation": resort.mid,
            "hourly": ",".join(vars_),
            "models": ",".join(models),
            "start_date": start.isoformat(),
            "end_date": end.isoformat(),
            "timezone": "auto",
        },
        ttl_minutes=60 * 24 * 365,  # the past doesn't change
    )
    h = data["hourly"]
    day_strs = sorted({t[:10] for t in h["time"]})
    single = len(models) == 1
    snow: dict[str, dict[int, list[float | None]]] = {}
    for m in models:
        snow[m] = {}
        for k, var in enumerate(vars_):
            key = var if single else f"{var}_{m}"
            values = h.get(key) or [None] * len(h["time"])
            # daily sum; a day only counts if it has >= 20 of 24 hourly values
            by_day: dict[str, list[float]] = defaultdict(list)
            for t, v in zip(h["time"], values):
                if v is not None:
                    by_day[t[:10]].append(v)
            snow[m][k] = [round(sum(by_day[d]), 2) if len(by_day[d]) >= 20 else None for d in day_strs]
    return Archive([date.fromisoformat(d) for d in day_strs], snow)


def as_of(arch: Archive, issue: date, resort_id: str) -> ResortForecast:
    """Reconstruct the deterministic forecast as it looked on `issue` (no penalty variables)."""
    idx = {d: i for i, d in enumerate(arch.dates)}
    days = [issue + timedelta(days=n) for n in range(0, 16)]
    rf = ResortForecast(resort_id, days)
    for m, by_lead in arch.snow.items():
        series: list[float | None] = []
        for d in days:
            k = (d - issue).days
            i = idx.get(d)
            series.append(by_lead[k][i] if (i is not None and k <= MAX_LEAD) else None)
        empty = [None] * len(days)
        rf.det[m] = ModelSeries(series, empty, empty, empty, empty, empty, empty)
    return rf


def truth_window(arch: Archive, arrival: date, cfg: Config) -> float | None:
    idx = {d: i for i, d in enumerate(arch.dates)}
    total = 0.0
    for k in range(cfg.score.days_before + cfg.score.stay_days):
        i = idx.get(arrival + timedelta(days=k - cfg.score.days_before))
        if i is None:
            return None
        vals = [s[0][i] for s in arch.snow.values() if s[0][i] is not None]
        if not vals:
            return None
        total += statistics.mean(vals)
    return total


def cmd_backtest(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    resorts = load_resorts(args.resorts)
    if args.only:
        resorts = [r for r in resorts if r.id in set(args.only.split(","))]
    start, end = date.fromisoformat(args.start), date.fromisoformat(args.end)
    leads = args.lead or list(range(cfg.alerts.go.lead_min, 7))
    if args.go_cm:  # try a threshold without editing config.yaml
        cfg.alerts.go.cm = args.go_cm
    truth_cm = args.truth_cm or cfg.alerts.go.cm
    go = cfg.alerts.go

    print(
        f"GO backtest {start}..{end}, {len(resorts)} resorts, leads {leads}; "
        f"GO at >= {go.cm:.0f} cm forecast; big storm = window fresh >= {truth_cm:.0f} cm (lead-0 model mean)\n"
    )
    totals = {L: {"hit": 0, "miss": 0, "fa": 0} for L in leads}
    events_out: list[str] = []

    for r in resorts:
        arch = fetch_archive(
            r, start - timedelta(days=cfg.score.days_before + MAX_LEAD), end + timedelta(days=cfg.score.stay_days), BACKTEST_MODELS
        )
        fired: dict[int, set[date]] = {L: set() for L in leads}
        truth: dict[date, float] = {}
        d = start
        while d <= end:
            tw = truth_window(arch, d, cfg)
            if tw is not None:
                truth[d] = tw
                for L in leads:
                    issue = d - timedelta(days=L)
                    ds = score_date(as_of(arch, issue, r.id), r, d, issue, cfg)
                    if ds.stage == "GO":
                        fired[L].add(d)
            d += timedelta(days=1)

        positives = {d for d, v in truth.items() if v >= truth_cm}
        for L in leads:
            totals[L]["hit"] += len(positives & fired[L])
            totals[L]["miss"] += len(positives - fired[L])
            totals[L]["fa"] += len(fired[L] - positives)

        # group consecutive positive arrival days into storm events
        for ev in _events(sorted(positives)):
            peak = max(ev, key=lambda x: truth[x])
            det = " ".join(f"L{L}:{'✓' if fired[L] & set(ev) else '·'}" for L in leads)
            events_out.append(f"{r.name[:28]:<28} {ev[0]:%d %b}–{ev[-1]:%d %b}  peak {truth[peak]:>4.0f} cm   {det}")
        false_events = _events(sorted(fired[min(leads)] - positives))
        if false_events:
            events_out.append(
                f"{'':<28} false alarms at L{min(leads)}: "
                + ", ".join(f"{e[0]:%d %b}" for e in false_events)
            )

    print("Storm events (arrival-date ranges where the window got >= threshold):")
    print("\n".join(events_out) or "  none")
    print("\nPer lead (arrival-days):  POD = hits/(hits+misses), FAR = false/(hits+false)")
    for L in leads:
        t = totals[L]
        pod = t["hit"] / (t["hit"] + t["miss"]) if t["hit"] + t["miss"] else float("nan")
        far = t["fa"] / (t["hit"] + t["fa"]) if t["hit"] + t["fa"] else float("nan")
        print(f"  lead {L}d: hits {t['hit']:>4}  misses {t['miss']:>4}  false {t['fa']:>4}   POD {pod:5.0%}  FAR {far:5.0%}")
    return 0


def _events(days: list[date]) -> list[list[date]]:
    events: list[list[date]] = []
    for d in days:
        if events and (d - events[-1][-1]).days <= 1:
            events[-1].append(d)
        else:
            events.append([d])
    return events
