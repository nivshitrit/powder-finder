"""Alert chart + snow-forecast.com depth scraper (no network)."""

from datetime import timedelta

import httpx
from conftest import TODAY, with_storm

from powder import chart, snowreport
from powder.score import DateScore
from powder.snowreport import SnowReport

# trimmed from the real St Anton page (2026-12-07)
PAGE = """
<div><h2>St. Anton Snow Conditions</h2>
<span>Top snow depth:</span><span class="snowht"><b>100</b>&thinsp;<span>cm</span></span>
<span>Bottom snow depth:</span><span class="snowht"><b>20</b>&thinsp;<span>cm</span></span>
<span>Fresh snowfall depth:</span><span>—</span>
</div>
"""


def test_parse_top_and_bottom():
    assert snowreport.parse(PAGE) == SnowReport(100, 20)


def test_parse_missing_and_unreported():
    assert snowreport.parse("<span>Top snow depth:</span> — <span>Bottom snow depth:</span> —") == SnowReport()
    assert snowreport.parse(PAGE.replace(">100<", ">0<").replace(">20<", ">0<")) == SnowReport()
    assert snowreport.parse("<html>layout changed</html>") == SnowReport()


def test_fetch_never_raises(chamonix, tmp_path, monkeypatch):
    monkeypatch.setattr(snowreport, "CACHE_DIR", tmp_path)
    ok = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, text=PAGE)))
    assert snowreport.fetch(chamonix, ok) == SnowReport(100, 20)
    assert (tmp_path / f"{chamonix.snowforecast}.json").exists()

    monkeypatch.setattr(snowreport, "CACHE_DIR", tmp_path / "empty")
    down = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(503)))
    assert snowreport.fetch(chamonix, down) is None
    assert snowreport.fetch(chamonix.model_copy(update={"snowforecast": None})) is None


def test_depth_line():
    assert chart.depth_line(SnowReport(100, 20)) == "Snow depth now   Top: 100 cm   Bottom: 20 cm"
    assert chart.depth_line(None) == "Snow depth now   Top: n/a   Bottom: n/a"


def test_render_png(quiet):
    rf = with_storm(quiet, {2: 20, 3: 30})
    ds = DateScore("chamonix", TODAY + timedelta(days=5), 5, stage="GO", snow_cm=50)
    png = chart.render([("Chamonix", ds, rf, SnowReport(100, 20)), ("Chamonix 2", ds, rf, None)], 3, 6)
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    assert round(chart.daily_snow(rf)[3]) >= 30


def test_render_all_splits_into_images(quiet):
    rf = with_storm(quiet, {2: 20, 3: 30})
    ds = DateScore("chamonix", TODAY + timedelta(days=5), 5, stage="GO", snow_cm=50)
    items = [(f"Resort {i}", ds, rf, None) for i in range(6)]
    pngs = chart.render_all(items, 3, 6, per_image=4)
    assert len(pngs) == 2
    assert all(p[:8] == b"\x89PNG\r\n\x1a\n" for p in pngs)


def test_daily_gust(quiet):
    gusts = chart.daily_gust(quiet)
    assert len(gusts) == len(quiet.dates)
    assert gusts[0] is not None and gusts[0] > 0
