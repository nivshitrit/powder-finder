"""Scoring tests on a recorded Open-Meteo forecast (Chamonix, 2026-11-30) plus injected storms."""

import statistics
from datetime import date, timedelta

from conftest import TODAY, with_storm

from powder.score import FRESH_SETTLE, best, candidate_dates, score_date, score_resort
from powder import snowreport
from powder.snowreport import SnowReport

LEAD5 = TODAY + timedelta(days=5)  # D; window = days 2..10, core = days 2..6 (ICON covers 0..6)
STORM = {3: 30.0, 4: 30.0}  # D-2, D-1: ~60 cm dump right before arrival


def test_quiet_week_has_no_alerts(quiet, chamonix, cfg):
    scores = score_resort(quiet, chamonix, TODAY, cfg)
    assert [s.arrival for s in scores] == candidate_dates(TODAY, cfg)
    assert all(s.stage is None for s in scores)
    assert best(scores).score < cfg.alerts.go.min_score


def test_storm_triggers_go(quiet, chamonix, cfg):
    ds = score_date(with_storm(quiet, STORM, ensemble=True), chamonix, LEAD5, TODAY, cfg)
    assert ds.lead == 5
    assert all(v is not None and v >= cfg.alerts.go.cm for v in ds.det_cm.values()), ds.det_cm
    assert ds.models_over == 3
    assert ds.rain_days == 0 and ds.wind_days == 0
    assert ds.stage == "GO"


def test_go_needs_two_models(quiet, chamonix, cfg):
    rf = with_storm(quiet, STORM, ensemble=True)
    for m in ("icon_seamless", "gfs_seamless"):  # only ECMWF sees the storm
        for i in STORM:
            rf.det[m].snow_mid[i] = 0.0
    ds = score_date(rf, chamonix, LEAD5, TODAY, cfg)
    assert ds.models_over == 1
    assert ds.stage is None


def test_go_needs_ensemble_to_agree(quiet, chamonix, cfg):
    ds = score_date(with_storm(quiet, STORM), chamonix, LEAD5, TODAY, cfg)  # ensemble stays quiet
    assert ds.models_over == 3 and ds.ens_median < cfg.alerts.go.min_ens_ratio * cfg.alerts.go.cm
    assert ds.stage is None
    ds = score_date(with_storm(quiet, STORM, ensemble=True), chamonix, LEAD5, TODAY, cfg)
    assert ds.stage == "GO"


def test_model_not_covering_core_is_ignored(quiet, chamonix, cfg):
    # D = today+8: core = days 5..9; ICON stops after day 6 -> excluded, not counted as 0 cm
    ds = score_date(with_storm(quiet, {6: 25, 7: 25}, ensemble=True), chamonix, TODAY + timedelta(days=8), TODAY, cfg)
    assert ds.det_cm["icon_seamless"] is None
    assert ds.models_over == 2
    assert ds.stage == "GO"


def test_rain_at_mid_blocks_go(quiet, chamonix, cfg):
    rf = with_storm(quiet, STORM)
    for s in rf.det.values():
        for i in (3, 4, 5, 6):  # warm storm: freezing level 3000 m, well above mid (2000 m)
            s.precip_mid[i] = 30.0
            s.freezing_max[i] = 3000.0
            s.rain_mid[i] = 0.0  # rain detected via freezing level even if the model calls it snow
    ds = score_date(rf, chamonix, LEAD5, TODAY, cfg)
    assert ds.rain_days == 3  # day 3 is before any snow fell, so it doesn't count; 4, 5, 6 rain on fresh snow
    assert ds.rain_factor == 1 - 3 * cfg.score.rain_day_penalty
    assert ds.models_over == 3  # raw snow still looks great…
    assert ds.stage is None  # …but the penalised score doesn't pass


def test_wind_hold_penalises(quiet, chamonix, cfg):
    calm = score_date(with_storm(quiet, STORM), chamonix, LEAD5, TODAY, cfg)
    rf = with_storm(quiet, STORM)
    for s in rf.det.values():
        for i in range(5, 11):  # all six ski days
            s.gust_summit[i] = 110.0
    windy = score_date(rf, chamonix, LEAD5, TODAY, cfg)
    assert windy.wind_days == 6
    assert windy.score < calm.score * 0.6


def test_thin_base_penalises(quiet, chamonix, cfg):
    rf = with_storm(quiet, STORM)
    for s in rf.det.values():
        s.depth_mid_cm = [20.0 if v is not None else None for v in s.depth_mid_cm]
    ds = score_date(rf, chamonix, LEAD5, TODAY, cfg)
    assert ds.base_cm == 20 and ds.base_src == "model"
    assert ds.base_factor == cfg.score.thin_base_factor


def test_resort_report_overrides_model_depth(quiet, chamonix, cfg):
    rf = with_storm(quiet, STORM)
    for s in rf.det.values():  # models say bare ground
        s.depth_mid_cm = [0.0 if v is not None else None for v in s.depth_mid_cm]
    fresh = sum(
        statistics.mean(v for s in rf.det.values() if (v := s.snow_mid[i]) is not None) for i in range(6)
    )  # today .. D
    ds = score_date(rf, chamonix, LEAD5, TODAY, cfg, SnowReport(top_cm=120, bottom_cm=40))
    assert ds.base_src == "resort"
    assert ds.base_cm == round(80 + FRESH_SETTLE * fresh)
    assert ds.base_factor == 1.0


def test_thin_resort_report_penalises(quiet, chamonix, cfg):
    for s in quiet.det.values():  # models say deep base
        s.depth_mid_cm = [200.0 if v is not None else None for v in s.depth_mid_cm]
    ds = score_date(quiet, chamonix, LEAD5, TODAY, cfg, SnowReport(top_cm=30, bottom_cm=None))
    assert ds.base_src == "resort" and ds.base_cm < cfg.score.thin_base_cm
    assert ds.base_factor == cfg.score.thin_base_factor


def test_empty_resort_report_falls_back_to_model(quiet, chamonix, cfg):
    for s in quiet.det.values():
        s.depth_mid_cm = [20.0 if v is not None else None for v in s.depth_mid_cm]
    ds = score_date(quiet, chamonix, LEAD5, TODAY, cfg, SnowReport())
    assert ds.base_src == "model" and ds.base_cm == 20


def test_only_go_window_is_scored(quiet, chamonix, cfg):
    scores = score_resort(quiet, chamonix, TODAY, cfg)
    assert [s.lead for s in scores] == list(range(cfg.alerts.go.lead_min, cfg.alerts.go.lead_max + 1))


def test_best_prefers_go(quiet, chamonix, cfg):
    rf = with_storm(quiet, {**STORM, 9: 40, 10: 40}, ensemble=True)
    scores = score_resort(rf, chamonix, TODAY, cfg)
    b = best(scores)
    assert b.stage == "GO"


def test_deep_base_bonus(quiet, chamonix, cfg):
    rf = with_storm(quiet, STORM, ensemble=True)
    normal = score_date(rf, chamonix, LEAD5, TODAY, cfg, SnowReport(top_cm=100, bottom_cm=60))
    deep = score_date(rf, chamonix, LEAD5, TODAY, cfg, SnowReport(top_cm=220, bottom_cm=120))
    assert normal.base_factor == 1.0
    assert deep.base_cm >= cfg.score.deep_base_cm and deep.base_factor == cfg.score.deep_base_factor
    assert abs(deep.score - normal.score * cfg.score.deep_base_factor) < 0.2


def _set(rf, attr, values: dict[int, float | None]):
    """Set a per-day series (day index -> value) on every deterministic model, creating it if missing."""
    for s in rf.det.values():
        series = getattr(s, attr)
        if not series:
            series.extend([None] * len(rf.dates))
        for i, v in values.items():
            series[i] = v


def test_rain_before_the_storm_is_harmless(quiet, chamonix, cfg):
    rf = with_storm(quiet, {5: 30.0, 6: 30.0}, ensemble=True)  # dump on D, D+1
    for s in rf.det.values():
        s.rain_mid[2] = s.rain_mid[3] = 12.0  # rain on D-3, D-2: before any snow
    before = score_date(rf, chamonix, LEAD5, TODAY, cfg)
    assert before.rain_days == 0 and before.rain_factor == 1.0
    for s in rf.det.values():
        s.rain_mid[8] = 12.0  # rain on D+3, after the dump
    after = score_date(rf, chamonix, LEAD5, TODAY, cfg)
    assert after.rain_days == 1 and after.score < before.score


def test_ensemble_chance_of_go(quiet, chamonix, cfg):
    ds = score_date(with_storm(quiet, STORM, ensemble=True), chamonix, LEAD5, TODAY, cfg)
    assert ds.ens_p_go is not None and 0.9 <= ds.ens_p_go <= 1.0
    quiet_ds = score_date(quiet, chamonix, LEAD5, TODAY, cfg)
    assert quiet_ds.ens_p_go is not None and quiet_ds.ens_p_go < 0.1


def test_snow_quality_from_temperature(quiet, chamonix, cfg):
    rf = with_storm(quiet, STORM, ensemble=True)
    plain = score_date(rf, chamonix, LEAD5, TODAY, cfg)
    assert plain.quality is None and plain.snow_temp_c is None  # no temperature data -> no judgement

    _set(rf, "snow_temp_c", {3: -11.0, 4: -9.0})
    cold = score_date(rf, chamonix, LEAD5, TODAY, cfg)
    assert cold.quality == "cold" and cold.snow_temp_c <= cfg.score.cold_snow_c
    assert abs(cold.score - plain.score * cfg.score.cold_snow_factor) < 0.2

    _set(rf, "snow_temp_c", {3: -1.0, 4: -0.5})
    heavy = score_date(rf, chamonix, LEAD5, TODAY, cfg)
    assert heavy.quality == "heavy" and heavy.score < plain.score


def _sun(rf, values: dict[int, float], models=None):
    """Set sun_frac (day index -> value) on the given models (default all); other days stay overcast."""
    for m, s in rf.det.items():
        if models is None or m in models:
            s.sun_frac[:] = [values.get(i, 0.0) if v is not None else None for i, v in enumerate(s.snow_mid)]


def test_bluebird_days_are_powder_plus_sun(quiet, chamonix, cfg):
    rf = with_storm(quiet, STORM, ensemble=True)  # 30 + 30 cm on days 3, 4; arrival day 5
    _set(rf, "sun_frac", {})
    base = score_date(rf, chamonix, LEAD5, TODAY, cfg)
    assert base.bluebird_days == []
    _sun(rf, {2: 0.9, 5: 0.9, 6: 0.8})
    ds = score_date(rf, chamonix, LEAD5, TODAY, cfg)
    # day 2 is before arrival; days 5 and 6 have the dump within the 2 days before
    assert [(d - TODAY).days for d in ds.bluebird_days] == [5, 6]
    assert ds.bluebird_fresh_cm == [60.0, 30.0]
    assert ds.bluebird_factor == 1 + 2 * cfg.score.bluebird_day_bonus
    assert ds.score > base.score


def test_sunny_day_with_old_snow_is_not_bluebird(quiet, chamonix, cfg):
    rf = with_storm(quiet, {2: 30.0, 3: 30.0}, ensemble=True)
    _set(rf, "sun_frac", {})
    _sun(rf, {i: 0.9 for i in range(16)})
    ds = score_date(rf, chamonix, LEAD5, TODAY, cfg)
    # day 5 still has the day-3 snow within 2 days; day 6 onward the snow is 3+ days old: just a sunny day
    assert [(d - TODAY).days for d in ds.bluebird_days] == [5]


def test_overnight_snow_makes_a_powder_morning(quiet, chamonix, cfg):
    rf = with_storm(quiet, {4: 10.0, 5: 8.0}, ensemble=True)
    _set(rf, "sun_frac", {})
    _sun(rf, {5: 0.9})
    _set(rf, "snow_lifts", {i: 0.0 for i in range(len(rf.dates))})
    _set(rf, "snow_overnight", {i: 0.0 for i in range(len(rf.dates))})
    assert score_date(rf, chamonix, LEAD5, TODAY, cfg).bluebird_days == []  # 10 cm isn't a powder day
    _set(rf, "snow_overnight", {5: 8.0})  # the day-5 snow fell before 09:00, then it cleared
    ds = score_date(rf, chamonix, LEAD5, TODAY, cfg)
    assert ds.bluebird_days == [LEAD5] and ds.bluebird_fresh_cm == [18.0]
    _set(rf, "snow_overnight", {5: 0.0})
    _set(rf, "snow_lifts", {5: 8.0})  # same snow, but falling while you ski: not bluebird
    assert score_date(rf, chamonix, LEAD5, TODAY, cfg).bluebird_days == []


def test_bluebird_ignores_gfs_sun_and_needs_models_to_agree(quiet, chamonix, cfg):
    rf = with_storm(quiet, STORM, ensemble=True)
    _set(rf, "sun_frac", {})
    _sun(rf, {})  # every model overcast
    _sun(rf, {5: 0.9, 6: 0.9}, models={"gfs_seamless"})  # only GFS says sunny
    assert score_date(rf, chamonix, LEAD5, TODAY, cfg).bluebird_days == []
    _sun(rf, {5: 0.9, 6: 0.9}, models={"ecmwf_ifs"})  # ECMWF agrees, ICON still overcast
    assert score_date(rf, chamonix, LEAD5, TODAY, cfg).bluebird_days == []
    _sun(rf, {5: 0.9, 6: 0.9}, models={"icon_seamless"})
    assert len(score_date(rf, chamonix, LEAD5, TODAY, cfg).bluebird_days) == 2


def test_no_bluebird_beyond_icon_horizon(quiet, chamonix, cfg):
    d8 = TODAY + timedelta(days=8)  # stay = days 8..13, ICON stops after day 6: ECMWF alone isn't trusted
    rf = with_storm(quiet, {6: 30.0, 7: 30.0}, ensemble=True)
    _set(rf, "sun_frac", {})
    _sun(rf, {i: 0.9 for i in range(16)})
    assert score_date(rf, chamonix, d8, TODAY, cfg).bluebird_days == []


def test_bluebird_bonus_is_capped(quiet, chamonix, cfg):
    rf = with_storm(quiet, STORM, ensemble=True)
    _set(rf, "sun_frac", {})
    _sun(rf, {5: 0.9, 6: 0.9})
    cfg.score.bluebird_day_bonus = 0.1
    assert score_date(rf, chamonix, LEAD5, TODAY, cfg).bluebird_factor == cfg.score.bluebird_max_factor


def test_snow_since_report_is_added_to_base(quiet, chamonix, cfg):
    rep = SnowReport(top_cm=120, bottom_cm=40, last_snow="2026-11-26")
    plain = score_date(quiet, chamonix, LEAD5, TODAY, cfg, rep)
    past = {
        "top": {date(2026, 11, d): v for d, v in ((26, 99.0), (27, 30.0), (28, 20.0), (30, 50.0))},
        "bottom": {date(2026, 11, 28): 10.0},
    }
    snowreport.catch_up(rep, past, TODAY)
    # the last-snowfall day (26th) is in the report, today (30th) is in the forecast: only 27th-29th count
    assert (rep.since_top_cm, rep.since_bottom_cm) == (50.0, 10.0)
    caught = score_date(quiet, chamonix, LEAD5, TODAY, cfg, rep)
    assert caught.base_cm == round(plain.base_cm + FRESH_SETTLE * (50 + 10) / 2)


def test_catch_up_needs_last_snowfall_date():
    rep = SnowReport(top_cm=120, bottom_cm=40)
    snowreport.catch_up(rep, {"top": {date(2026, 11, 29): 30.0}}, TODAY)
    assert rep.since_top_cm is None and rep.since_bottom_cm is None


def test_whiteout_days_from_lift_snow_or_visibility(quiet, chamonix, cfg):
    rf = with_storm(quiet, STORM, ensemble=True)
    assert score_date(rf, chamonix, LEAD5, TODAY, cfg).whiteout_days == []  # no hourly data -> unknown, not whiteout
    _set(rf, "snow_lifts", {i: 0.0 for i in range(len(rf.dates))})
    _set(rf, "snow_lifts", {4: 20.0, 5: 10.0, 6: 3.0, 9: 12.0})  # day 4 is before arrival
    _set(rf, "gust_summit", {i: 20.0 for i in range(len(rf.dates))})
    _set(rf, "gust_summit", {4: 80.0, 5: 60.0, 6: 65.0})  # under the lift-hold gust; day 6: windy but only light snow; day 9: heavy snow, calm
    _set(rf, "vis_lifts", {7: 150.0, 8: 5000.0})  # day 7: cloud on the hill
    ds = score_date(rf, chamonix, LEAD5, TODAY, cfg)
    assert [(d - TODAY).days for d in ds.whiteout_days] == [5, 7]
    plain = score_date(with_storm(quiet, STORM, ensemble=True), chamonix, LEAD5, TODAY, cfg)
    assert ds.score == plain.score  # reported only


def test_median_visibility_in_lift_hours():
    from powder.forecast import _median_between

    times = [f"2026-12-10T{h:02d}:00" for h in range(24)]
    vis = [20000.0] * 24
    for h in range(10, 15):  # 5 of the 7 lift hours (10..16) in cloud
        vis[h] = 100.0
    assert _median_between(times, vis, 9, 16) == {"2026-12-10": 100.0}
    assert _median_between(times, [None] * 24, 9, 16) == {}
