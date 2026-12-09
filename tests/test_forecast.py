"""Hourly -> daily helpers for the snow-temperature and sunshine series."""

from powder.forecast import _ratio, _snow_temp_daily


def _hours(*days: str) -> list[str]:
    return [f"{d}T{h:02d}:00" for d in days for h in range(24)]


def test_snow_temp_is_weighted_by_snowfall():
    times = _hours("2026-12-10")
    snow = [0.0] * 24
    temp = [5.0] * 24  # warm, dry hours must not count
    snow[3], temp[3] = 3.0, -10.0
    snow[4], temp[4] = 1.0, -2.0
    out = _snow_temp_daily(times, snow, temp)
    assert out["2026-12-10"] == (3 * -10 + 1 * -2) / 4


def test_snow_temp_none_when_barely_snowing():
    times = _hours("2026-12-10")
    assert _snow_temp_daily(times, [0.01] * 24, [-5.0] * 24)["2026-12-10"] is None


def test_sun_ratio():
    assert _ratio([3600.0, None, 0.0], [7200.0, 7200.0, None]) == [0.5, None, None]
