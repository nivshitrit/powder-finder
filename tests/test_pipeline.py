"""State dedupe, ranking, adapters (mocked HTTP), message formatting."""

import json
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import yaml
from conftest import TODAY

from powder.config import ROOT, Config, load_config
from powder.flights import SerpApiFlights, cheapest_for_resort, single_passenger_link
from powder.lodging import SerpApiLodging, airbnb_link, booking_link
from powder.notify import format_messages
from powder.rank import build_trip, by_flight, by_total
from powder.score import DateScore
from powder.state import load_state, mark_alerted, prune, update_storms

NOW = datetime(2026, 11, 30, 6, 0, tzinfo=ZoneInfo("Asia/Jerusalem"))


def ds(rid="chamonix", lead=5, stage="GO", score=50.0, **kw) -> DateScore:
    return DateScore(rid, TODAY + timedelta(days=lead), lead, stage=stage, score=score, snow_cm=score, **kw)


def test_config_yaml_matches_defaults():
    assert load_config() == Config(), "config.yaml and code defaults drifted"


# ---------------------------------------------------------------- state / dedupe


def test_dedupe_lifecycle(tmp_path, cfg):
    st = load_state(tmp_path / "missing.json")
    run = lambda *bests: update_storms(st, list(bests), NOW, cfg)  # noqa: E731

    a = run(ds(lead=6, score=45))
    assert [r for _, r in a] == ["new"]
    mark_alerted(st, a, NOW, cfg)

    assert run(ds(lead=8, score=48)) == []  # 2 days shift = same storm, small change
    assert run(ds(stage="GO", lead=8, score=55)) == []  # +22 %: below the 25 % re-alert jump
    a = run(ds(stage="GO", lead=8, score=57))
    assert a and a[0][1].startswith("score")
    mark_alerted(st, a, NOW, cfg)

    a = run(ds(stage="GO", lead=3, score=57))  # 5 days earlier -> a different storm
    assert [r for _, r in a] == ["new"]
    assert len(st["storms"]["chamonix"]["history"]) == 1


def test_unsent_alert_retries_next_run(cfg):
    st = load_state(ROOT / "nonexistent.json")
    assert update_storms(st, [ds()], NOW, cfg)  # Telegram failed -> mark_alerted not called
    assert update_storms(st, [ds()], NOW, cfg)  # so it alerts again


def test_prune(cfg):
    st = load_state(ROOT / "nonexistent.json")
    update_storms(st, [ds(lead=3)], NOW, cfg)
    st["price_cache"]["k"] = {"at": (NOW - timedelta(hours=13)).isoformat(), "data": []}
    prune(st, TODAY + timedelta(days=10), NOW, cfg)
    assert st["storms"] == {} and st["price_cache"] == {}


# ---------------------------------------------------------------- adapters (mock HTTP)

SERP_FLIGHTS = {
    "best_flights": [
        {
            "flights": [
                {"departure_airport": {"id": "TLV"}, "arrival_airport": {"id": "GVA"}, "airline": "EasyJet"}
            ],
            "total_duration": 290,
            "price": 1200,
        }
    ],
    "other_flights": [
        {
            "flights": [
                {"departure_airport": {"id": "TLV"}, "arrival_airport": {"id": "ATH"}, "airline": "Aegean"},
                {"departure_airport": {"id": "ATH"}, "arrival_airport": {"id": "GVA"}, "airline": "Aegean"},
            ],
            "total_duration": 420,
            "price": 1000,
        }
    ],
}


def _client(payload, seen):
    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(dict(req.url.params))
        return httpx.Response(200, json=payload)

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_serpapi_flights_parse_and_cache(chamonix, cfg):
    seen: list[dict] = []
    p = SerpApiFlights("k", cfg, client=_client(SERP_FLIGHTS, seen))
    cache: dict = {}
    offers = cheapest_for_resort(p, chamonix, TODAY + timedelta(days=5), cfg, cache, NOW)
    assert len(seen) == len(cfg.pricing.flights.date_pairs)
    assert seen[0]["arrival_id"] == "GVA" and seen[0]["adults"] == "4" and seen[0]["type"] == "1"
    assert seen[0]["stops"] == "1", "SerpApi stops=1 means nonstop only"
    # the cheaper 1-stop offer (via ATH) is dropped: direct flights only
    assert [o.stops for o in offers] == [0, 0] and offers[0].price_pp_eur == 300
    cheapest_for_resort(p, chamonix, TODAY + timedelta(days=5), cfg, cache, NOW)
    assert len(seen) == 2, "second call must come from the price cache"


GROUP_LINK = (
    "https://www.google.com/travel/flights?hl=en&gl=us&curr=EUR&tfs=CBwQAhoyEgoyMDI2LTEyLTExKABqBwgBEgNUTFZy"
    "BwgBEgNJTk5yBwgBEgNNVUNyBwgBEgNaUkgaMhIKMjAyNi0xMi0xOCgAagcIARIDSU5OagcIARIDTVVDagcIARIDWlJIcgcIARIDVExW"
    "QAFAAUABQAFIAXABmAEB&tfu=EgIIAg"
)


def test_single_passenger_link():
    one = single_passenger_link(GROUP_LINK)
    # four adult entries (QAFAAUABQAF…) collapse to one; dates, airports and other params are kept
    assert "QAFAAUABQAF" not in one and "VExWQAFIAXABmAEB" in one
    assert one.startswith("https://www.google.com/travel/flights?hl=en&gl=us&curr=EUR&tfs=") and one.endswith("&tfu=EgIIAg")
    assert single_passenger_link(one) == one
    for url in ("https://www.google.com/travel/flights?q=Flights%20from%20TLV", "https://x.com/?tfs=%%%"):
        assert single_passenger_link(url) == url


def test_serpapi_flight_link_is_single_passenger(chamonix, cfg):
    payload = {**SERP_FLIGHTS, "search_metadata": {"google_flights_url": GROUP_LINK}}
    p = SerpApiFlights("k", cfg, client=_client(payload, []))
    cache: dict = {}
    offers = cheapest_for_resort(p, chamonix, TODAY + timedelta(days=5), cfg, cache, NOW)
    assert offers[0].price_pp_eur == 300, "search still runs for the group"
    assert offers[0].link == single_passenger_link(GROUP_LINK)
    # cache entries written before this change still carry group links: rewritten on read
    for entry in cache.values():
        for o in entry["data"]:
            o["link"] = GROUP_LINK
    again = cheapest_for_resort(p, chamonix, TODAY + timedelta(days=5), cfg, cache, NOW)
    assert all(o.link == single_passenger_link(GROUP_LINK) for o in again)


def test_serpapi_lodging_filters(chamonix, cfg):
    near = {"latitude": chamonix.lat + 0.01, "longitude": chamonix.lon}
    far = {"latitude": chamonix.lat + 0.5, "longitude": chamonix.lon}
    payload = {
        "properties": [
            {"name": "Chalet OK", "rate_per_night": {"extracted_lowest": 240}, "gps_coordinates": near,
             "overall_rating": 4.6, "essential_info": ["Entire chalet", "Sleeps 6"]},
            {"name": "Too far", "rate_per_night": {"extracted_lowest": 100}, "gps_coordinates": far},
            {"name": "Too small", "rate_per_night": {"extracted_lowest": 90}, "gps_coordinates": near,
             "essential_info": ["Sleeps 2"]},
            {"name": "Pricey but fine", "rate_per_night": {"extracted_lowest": 900}, "gps_coordinates": near},
        ]
    }
    seen: list[dict] = []
    stays = SerpApiLodging("k", cfg, client=_client(payload, seen)).search(
        chamonix, date(2026, 12, 4), date(2026, 12, 11), 4
    )
    assert [s.name for s in stays] == ["Chalet OK", "Pricey but fine"]  # no price cap, cheapest first
    assert seen[0]["vacation_rentals"] == "true" and seen[0]["bedrooms"] == "2"


def test_deep_links(chamonix):
    a = airbnb_link(chamonix, date(2026, 12, 4), date(2026, 12, 11), 5)
    b = booking_link(chamonix, date(2026, 12, 4), date(2026, 12, 11), 5)
    assert "checkin=2026-12-04" in a and "adults=5" in a and "ne_lat=" in a and "/s/Chamonix-Mont-Blanc/" in a
    assert "checkout=2026-12-11" in b and "group_adults=5" in b


# ---------------------------------------------------------------- rank / message


def _trip(cfg, rid, score, flight_pp=None, night=None, stage="GO"):
    from powder.config import load_resorts
    from powder.flights import FlightOffer
    from powder.lodging import Stay

    r = next(x for x in load_resorts() if x.id == rid)
    a = r.airports[0].iata
    flights = [FlightOffer("t", flight_pp, "2026-12-04", "2026-12-11", a, "X", 0, 270, "http://f")] if flight_pp else []
    stays = [Stay("S", night, 1.0, 4.5, 10, 6, "rental", "http://s")] if night else []
    return build_trip(r, ds(rid, score=score, stage=stage), flights, stays, cfg)


def test_two_sheets_sorted_by_price(cfg):
    a = _trip(cfg, "gudauri", 40, flight_pp=500, night=100)  # flight 500, total 500+175=675
    b = _trip(cfg, "la-plagne", 90, flight_pp=300, night=600)  # flight 300, total 300+1050=1350
    c = _trip(cfg, "chamonix", 70, flight_pp=400)  # no stay found
    d = _trip(cfg, "obertauern", 99)  # not priced
    trips = [a, b, c, d]
    assert a.total_pp == 500 + round(100 * 7 / 4)
    assert c.total_pp is None and d.flight_pp is None

    assert [t.resort.id for t in by_flight(trips)] == ["la-plagne", "chamonix", "gudauri", "obertauern"]
    assert [t.resort.id for t in by_total(trips)][:2] == ["gudauri", "la-plagne"]

    one, two = format_messages(trips, cfg)
    assert one.index("La Plagne") < one.index("Chamonix") < one.index("Gudauri") < one.index("Not priced")
    assert "Obertauern" in one.split("Not priced")[1]
    assert "GO" not in one + two and "WATCH" not in one + two
    assert "<b>€300</b>" in one
    assert two.index("Gudauri") < two.index("La Plagne")
    assert "<b>1. €675</b>" in two and "No stay priced" in two and "Chamonix" in two
    assert "budget" not in one + two
    assert len(one) <= 4096 and len(two) <= 4096


def test_no_prices_sends_one_message(cfg):
    msgs = format_messages([_trip(cfg, "gudauri", 40), _trip(cfg, "obertauern", 60)], cfg)
    assert len(msgs) == 1 and "set SERPAPI_KEY" in msgs[0]


def test_message_escapes_html(cfg, chamonix):
    t = build_trip(chamonix, ds(), [], [], cfg, reason="<new>")
    (msg,) = format_messages([t], cfg)
    assert "&lt;new&gt;" in msg and "Not priced" in msg


def test_resorts_yaml_sane():
    data = yaml.safe_load((ROOT / "resorts.yaml").read_text())["resorts"]
    assert len(data) >= 20
    for r in data:
        assert r["base_m"] < r["summit_m"]
        assert all(len(a["iata"]) == 3 for a in r["airports"])


def test_state_json_is_valid():
    json.loads((ROOT / "state.json").read_text())


def test_long_message_is_split_not_truncated(cfg):
    from powder.notify import split_message, visible_len

    trips = [_trip(cfg, r, 50) for r in ["obertauern", "st-anton", "lech-zurs", "mayrhofen", "la-plagne",
                                                        "chamonix", "avoriaz", "ischgl", "solden", "livigno"]]
    cfg.alerts.max_resorts_in_message = 10
    for t in trips:  # make every entry long (visible text; link URLs don't count)
        t.reason = "x" * 500
    (msg,) = format_messages(trips, cfg)
    assert visible_len(msg) > 4096 and "more" not in msg
    assert all(t.resort.name in msg for t in trips)  # every resort kept
    chunks = split_message(msg)
    assert len(chunks) > 1
    for c in chunks:
        assert visible_len(c) <= 4096 and c.count("<a ") == c.count("</a>")


def test_link_urls_do_not_count_toward_limit():
    from powder.notify import split_message, visible_len

    entry = '<b>1.</b> <a href="https://example.com/?q=' + "x" * 3000 + '">flights</a> &amp; more'
    assert visible_len(entry) == len("1. flights & more")
    text = "\n\n".join([entry] * 3)  # ~9000 raw chars, tiny visible text
    assert split_message(text) == [text]


def test_searched_without_direct_flight_is_labelled(cfg):
    a = _trip(cfg, "gudauri", 40, flight_pp=250)
    b = _trip(cfg, "obertauern", 60)
    b.searched = True  # searched, nothing direct to SZG/MUC
    (one, _two) = format_messages([a, b], cfg)
    assert "No direct flight found" in one and "Obertauern" in one.split("No direct flight found")[1]
    assert "Not priced" not in one


def test_no_budget_means_no_ping(cfg):
    a = _trip(cfg, "gudauri", 40, flight_pp=100, night=50)
    assert cfg.budget.max_eur_pp is None
    one, _two = format_messages([a], cfg)
    assert "budget" not in one and "💰" not in one


def test_budget_pings_when_a_trip_is_under(cfg, monkeypatch):
    monkeypatch.delenv("TELEGRAM_MENTION", raising=False)
    a = _trip(cfg, "gudauri", 40, flight_pp=500, night=100)  # total 675
    b = _trip(cfg, "la-plagne", 90, flight_pp=300, night=600)  # total 1350
    cfg.budget.max_eur_pp = 700
    cfg.budget.mention = "niv"
    one, _two = format_messages([a, b], cfg)
    ping = one.split("\n\n")[0]
    assert "POWDER ALERT" not in one
    assert ping.startswith("💰 @niv") and "Gudauri, Georgia €675" in ping and "La Plagne" not in ping

    cfg.budget.price = "flight"  # both flights are under 700
    one, _ = format_messages([a, b], cfg)
    assert "2 trip(s)" in one and one.index("La Plagne (Paradiski), France €300") < one.index("Gudauri, Georgia €500")

    monkeypatch.setenv("TELEGRAM_MENTION", "12345")
    one, _ = format_messages([a, b], cfg)
    assert 'href="tg://user?id=12345"' in one


def test_budget_not_crossed_sends_report_without_tag(cfg):
    a = _trip(cfg, "gudauri", 40, flight_pp=500, night=100)  # total 675
    c = _trip(cfg, "chamonix", 70, flight_pp=200)  # no stay -> no total, can't be under a total budget
    cfg.budget.max_eur_pp = 600
    cfg.budget.mention = "@niv"
    one, _two = format_messages([a, c], cfg)
    assert "@niv" not in one and "budget" not in one and "Gudauri" in one


def test_split_message_keeps_every_entry():
    from powder.notify import split_message

    entries = [f"<b>{i}.</b> Resort {i}\n   " + "x" * 900 for i in range(12)]
    text = "\n\n".join(entries)
    chunks = split_message(text, limit=4096)
    assert len(chunks) > 1
    assert all(len(c) <= 4096 for c in chunks)
    assert "\n\n".join(chunks) == text  # nothing dropped, only split between entries
    assert split_message("short") == ["short"]


def test_entry_shows_score_confidence_bluebird_and_trend(cfg):
    from powder.notify import flight_entry

    t = _trip(cfg, "la-plagne", 80, flight_pp=300)
    t.ds.ens_p_go, t.ds.ens_p10, t.ds.ens_p90 = 0.85, 48, 112
    t.ds.quality, t.ds.snow_temp_c = "cold", -9.4
    t.ds.bluebird_days = [date(2026, 12, 6)]
    t.ds.whiteout_days = [date(2026, 12, 8), date(2026, 12, 9)]
    t.trend = [55.0, 68.0, 80.0]
    t.reason = "new"
    e = flight_entry(1, t, cfg)
    assert "score 80" in e and "🥶 dry powder (-9°C)" in e
    assert "🟢 85% chance of ≥50 cm · likely 48–112 cm" in e
    assert "☀️ Bluebird days: Sun 06" in e
    assert "🌫 whiteout Tue 08, Wed 09" in e
    assert "📈 55 → 68 → 80 · new" in e


def test_entry_without_ensemble_or_history_stays_short(cfg):
    from powder.notify import flight_entry

    e = flight_entry(1, _trip(cfg, "la-plagne", 80, flight_pp=300), cfg)
    assert "chance" not in e and "📈" not in e and "➡️" not in e and "☀️" not in e and "🌫" not in e


def test_score_trend(cfg):
    from powder.state import score_trend

    st = load_state(ROOT / "nonexistent.json")
    assert score_trend(st, "chamonix") == []
    for sc in (40, 50, 55, 60, 70):
        update_storms(st, [ds(score=sc)], NOW, cfg)
    assert score_trend(st, "chamonix") == [50, 55, 60, 70]


def test_lodging_not_searched_when_stay_sheet_is_off(cfg, monkeypatch):
    from powder import cli
    from powder.config import load_resorts

    calls = []
    monkeypatch.setattr(cli, "make_provider", lambda c: None)
    monkeypatch.setattr(cli, "make_lodging", lambda c: calls.append(1))
    resorts = {r.id: r for r in load_resorts()}
    st = load_state(ROOT / "nonexistent.json")
    assert not cfg.rank.flight_stay_message and cfg.budget.max_eur_pp is None
    cli._price_and_build([ds()], {}, resorts, cfg, st, NOW, pricing=True)
    assert calls == []
    cfg.rank.flight_stay_message = True
    cli._price_and_build([ds()], {}, resorts, cfg, st, NOW, pricing=True)
    assert calls == [1]


# ---------------------------------------------------------------- bluebird alert


def _sunny(n: int, lead: int = 5) -> list[date]:
    return [TODAY + timedelta(days=lead + k) for k in range(n)]


def test_bluebird_alert_fires_once_per_storm(cfg):
    from powder.state import new_bluebird

    st = load_state(ROOT / "nonexistent.json")
    run = lambda d: update_storms(st, [d], NOW, cfg)  # noqa: E731

    a = run(ds(score=50, bluebird_days=_sunny(1)))  # plain GO alert, 1 sunny day
    mark_alerted(st, a, NOW, cfg)
    assert not new_bluebird(st, ds(bluebird_days=_sunny(2)), cfg)
    assert run(ds(score=51, bluebird_days=_sunny(2))) == []

    d3 = ds(score=52, bluebird_days=_sunny(3))  # forecast turns sunny: alerts again despite a tiny score change
    a = run(d3)
    assert [r for _, r in a] == ["3 bluebird days"] and new_bluebird(st, d3, cfg)
    mark_alerted(st, a, NOW, cfg)
    assert not new_bluebird(st, ds(score=52, bluebird_days=_sunny(4)), cfg)
    assert run(ds(score=52, bluebird_days=_sunny(4))) == []  # never twice for the same storm

    later = ds(lead=1 + 5 + cfg.alerts.same_storm_days, score=52, bluebird_days=_sunny(3, lead=9))
    assert [r for _, r in run(later)] == ["new"] and new_bluebird(st, later, cfg)  # a different storm


def test_bluebird_alert_needs_go_and_can_be_off(cfg):
    from powder.state import new_bluebird

    st = load_state(ROOT / "nonexistent.json")
    assert not new_bluebird(st, ds(stage=None, bluebird_days=_sunny(4)), cfg)
    cfg.alerts.bluebird_days = 0
    assert not new_bluebird(st, ds(bluebird_days=_sunny(4)), cfg)


def test_bluebird_unsent_retries(cfg):
    from powder.state import new_bluebird

    st = load_state(ROOT / "nonexistent.json")
    d = ds(bluebird_days=_sunny(3))
    update_storms(st, [d], NOW, cfg)  # Telegram failed -> mark_alerted not called
    assert new_bluebird(st, d, cfg)


def test_bluebird_message(cfg, monkeypatch):
    from powder.notify import bluebird_message

    monkeypatch.delenv("TELEGRAM_MENTION", raising=False)
    assert bluebird_message([], cfg) == ""
    t = _trip(cfg, "la-plagne", 80, flight_pp=300)
    t.ds.bluebird_days = [date(2026, 12, 6), date(2026, 12, 7), date(2026, 12, 8)]
    cfg.budget.mention = "niv"
    m = bluebird_message([t], cfg)
    assert m.startswith("☀️☀️☀️ @niv <b>Bluebird alert: 1 storm with 3+ sunny powder days</b>")
    assert "La Plagne (Paradiski), France" in m and "€300/pp" in m and "Sun 06 · Mon 07 · Tue 08" in m
    assert "Bluebird = ≥15 cm fresh by morning" in m and "ECMWF + ICON agree" in m
    t.ds.bluebird_fresh_cm = [32.0, 25.4, 18.0]
    assert "Sun 06 (32 cm fresh) · Mon 07 (25 cm fresh) · Tue 08 (18 cm fresh)" in bluebird_message([t], cfg)


def test_telegram_send_returns_ids_and_pins():
    from powder.notify import Telegram

    calls = []

    def handler(req: httpx.Request) -> httpx.Response:
        method = req.url.path.rsplit("/", 1)[1]
        calls.append(method)
        if method == "pinChatMessage":
            return httpx.Response(200, json={"ok": False, "description": "not enough rights"})
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 41 + len(calls)}})

    tg = Telegram("t", "c", httpx.Client(transport=httpx.MockTransport(handler)))
    ids = tg.send_message("hi")
    assert ids == [42]
    tg.pin(ids[0])  # a failed pin only logs
    assert calls == ["sendMessage", "pinChatMessage"]
