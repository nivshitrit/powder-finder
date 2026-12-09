"""Scoring tests on a recorded Open-Meteo forecast (Chamonix, 2026-11-30) plus injected storms."""

import statistics
from datetime import timedelta

from conftest import TODAY, with_storm

from powder.score import FRESH_SETTLE, best, candidate_dates, score_date, score_resort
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
    assert ds.rain_days == 4
    assert ds.rain_factor == cfg.score.rain_floor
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
