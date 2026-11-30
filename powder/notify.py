"""Telegram message formatting + sending (sendPhoto + sendMessage, HTML parse mode)."""

from __future__ import annotations

import html
import logging
import os

import httpx

from powder.config import Config
from powder.rank import Trip, budget_price, by_flight, by_total, under_budget
from powder.score import DateScore

log = logging.getLogger(__name__)
API = "https://api.telegram.org/bot{token}/{method}"
MAX_LEN = 4096


def _e(s: object) -> str:
    return html.escape(str(s), quote=False)


def _a(url: str, text: str) -> str:
    return f'<a href="{html.escape(url)}">{_e(text)}</a>'


def _snow_line(ds: DateScore, cfg: Config) -> str:
    models = " · ".join(f"{m.split('_')[0]} {v:.0f}" for m, v in ds.det_cm.items() if v is not None) or "—"
    ens = (
        f" · ens {ds.ens_median:.0f} (P≥{cfg.alerts.watch.prob_cm:.0f}cm {ds.ens_prob * 100:.0f}%)"
        if ds.ens_median is not None
        else ""
    )
    return f"❄️ ~{ds.snow_cm:.0f} cm @ mid · models {_e(models)}{ens}"


def _warnings(ds: DateScore) -> str:
    warn = []
    if ds.rain_days:
        warn.append(f"🌧 {ds.rain_days} rain day(s) at mid")
    if ds.wind_days:
        warn.append(f"💨 {ds.wind_days} windy day(s)")
    if ds.base_factor < 1:
        warn.append(f"🪨 thin base ~{ds.base_cm} cm")
    return " · ".join(warn)


def _title(t: Trip) -> str:
    ds = t.ds
    icon = "🟢" if ds.stage == "GO" else "👀"
    reason = f" · <i>{_e(t.reason)}</i>" if t.reason else ""
    return f"{icon} <b>{_e(t.resort.name)}</b> {_e(ds.stage)} · arrive {ds.arrival:%a %d %b} ({ds.lead}d){reason}"


def _flight_line(t: Trip, cfg: Config) -> str:
    f = t.flight
    assert f is not None
    stops = "direct" if f.stops == 0 else f"{f.stops} stop"
    dur = f" · {f.duration_min // 60}h{f.duration_min % 60:02d}" if f.duration_min else ""
    return (
        f"✈️ {cfg.group.origin}→{f.destination} {f.out_date[5:]}→{f.ret_date[5:]} · {_e(f.airlines)} · {stops}{dur}"
    )


def _links(t: Trip, *keys: str) -> str:
    names = {"flights": "flights", "stay": "stay", "airbnb": "Airbnb", "booking": "Booking"}
    return "🔗 " + " · ".join(_a(t.links[k], names[k]) for k in keys if k in t.links)


def flight_entry(i: int, t: Trip, cfg: Config) -> str:
    lines = [f"<b>{i}. €{t.flight_pp:.0f}</b> {_title(t)}", "   " + _flight_line(t, cfg)]
    lines.append("   " + _snow_line(t.ds, cfg))
    if w := _warnings(t.ds):
        lines.append("   " + w)
    x = t.extras_pp
    lines.append(
        f"   🚐 +{t.airport.transfer_hours:g}h transfer (~€{x['transfer']:.0f}) · pass €{x['lift_pass']:.0f} "
        f"· ~{t.travel_hours:g}h door-to-slope"
    )
    lines.append("   " + _links(t, "flights", "airbnb", "booking"))
    return "\n".join(lines)


def total_entry(i: int, t: Trip, cfg: Config) -> str:
    s = t.stay
    assert s is not None
    km = f" · {s.km_from_lifts} km" if s.km_from_lifts is not None else ""
    rating = f" · ★{s.rating}" if s.rating else ""
    return "\n".join(
        [
            f"<b>{i}. €{t.total_pp:.0f}</b> {_title(t)}",
            f"   = ✈️ €{t.flight_pp:.0f} + 🏠 €{t.stay_pp:.0f} ({t.nights} nights)",
            f"   🏠 {_a(s.link, s.name)} · €{s.price_per_night_eur:.0f}/night{km}{rating}",
            "   " + _links(t, "flights", "airbnb", "booking"),
        ]
    )


def unpriced_entry(t: Trip, cfg: Config) -> str:
    return f"• {_title(t)}\n   {_snow_line(t.ds, cfg)}\n   {_links(t, 'flights', 'airbnb', 'booking')}"


def _mention(cfg: Config) -> str:
    """Telegram tag that notifies the person: @username as text, numeric id as a tg:// link."""
    who = (os.environ.get("TELEGRAM_MENTION") or cfg.budget.mention).strip()
    if not who:
        return ""
    if who.lstrip("-").isdigit():
        return f'<a href="tg://user?id={who}">🔔</a>'
    return _e(who if who.startswith("@") else "@" + who)


def budget_line(trips: list[Trip], cfg: Config) -> str:
    """Ping line when any trip is under budget; empty otherwise (or when no budget is set)."""
    hits = under_budget(trips, cfg)
    if not hits:
        return ""
    what = "flight" if cfg.budget.price == "flight" else "flight + stay"
    tag = _mention(cfg)
    names = " · ".join(f"{_e(t.resort.name)} €{budget_price(t, cfg):.0f}" for t in hits)
    return (
        f"💰 {tag + ' ' if tag else ''}<b>{len(hits)} trip(s) under your €{cfg.budget.max_eur_pp:.0f} budget</b> "
        f"<i>({what}, per person)</i>: {names}"
    )


def _fit(parts: list[str]) -> str:
    """Join parts; if too long, drop whole trailing entries (never cut inside an HTML tag)."""
    dropped = 0
    while len(parts) > 1:
        msg = "\n\n".join(parts) + (f"\n\n…and {dropped} more" if dropped else "")
        if len(msg) <= MAX_LEN:
            return msg
        parts = parts[:-1]
        dropped += 1
    return parts[0][:MAX_LEN]


def format_messages(trips: list[Trip], cfg: Config, dry_run: bool = False) -> list[str]:
    """Two messages: (1) trips by flight price, (2) trips by flight + stay. (2) only when anything is priced."""
    n_max = cfg.rank.top_n
    top_stage = "GO" if any(t.ds.stage == "GO" for t in trips) else "WATCH"
    head = (
        "🚨 <b>POWDER GO</b> — book now" if top_stage == "GO" else "👀 <b>POWDER WATCH</b> — storm on the horizon"
    )
    head += " <i>(dry run)</i>" if dry_run else ""

    flights = [t for t in by_flight(trips) if t.flight_pp is not None][:n_max]
    no_direct = [t for t in by_flight(trips) if t.flight_pp is None and t.searched]
    unpriced = [t for t in by_flight(trips) if t.flight_pp is None and not t.searched][
        : cfg.alerts.max_resorts_in_message
    ]

    one = [head]
    if ping := budget_line(trips, cfg):
        one.append(ping)
    one += [f"✈️ <b>Sorted by flight price</b> · direct, per person, round trip · group of {cfg.group.size}"]
    one += [flight_entry(i, t, cfg) for i, t in enumerate(flights, 1)]
    if no_direct:
        one.append(
            "<b>No direct flight found</b>: "
            + " · ".join(f"{_e(t.resort.name)} ({_a(t.links['flights'], 'search')})" for t in no_direct)
        )
    if unpriced:
        why = "WATCH, or beyond pricing.max_resorts_per_run" if flights or no_direct else "set SERPAPI_KEY to get prices"
        one.append(f"<b>Not priced</b> <i>({why})</i>")
        one += [unpriced_entry(t, cfg) for t in unpriced]
    if top_stage == "WATCH":
        one.append("<i>WATCH = 8–14 day ensemble trend. Clear leave; book on GO.</i>")
    messages = [_fit(one)]

    if flights:
        totals = [t for t in by_total(trips) if t.total_pp is not None][:n_max]
        two = [f"🏠 <b>Sorted by flight + stay</b> · per person · cheapest Google Hotels rental for {cfg.group.size}"]
        two += [total_entry(i, t, cfg) for i, t in enumerate(totals, 1)]
        no_stay = [t for t in flights if t.total_pp is None]
        if no_stay:
            two.append(
                "<b>No stay priced</b> — check the links: "
                + " · ".join(
                    f"{_e(t.resort.name)} ({_a(t.links['airbnb'], 'Airbnb')}, {_a(t.links['booking'], 'Booking')})"
                    for t in no_stay
                )
            )
        messages.append(_fit(two))
    return messages


class Telegram:
    def __init__(self, token: str, chat_id: str, client: httpx.Client | None = None):
        self.token = token
        self.chat_id = chat_id
        self.client = client or httpx.Client(timeout=30)

    @classmethod
    def from_env(cls) -> "Telegram | None":
        token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
        if not token or not chat:
            return None
        return cls(token, chat)

    def _call(self, method: str, **kwargs) -> dict:
        r = self.client.post(API.format(token=self.token, method=method), **kwargs)
        data = r.json()
        if not data.get("ok"):
            raise RuntimeError(f"Telegram {method} failed: {data.get('description')}")
        return data

    def send_photo(self, png: bytes, caption: str = "") -> None:
        self._call(
            "sendPhoto",
            data={"chat_id": self.chat_id, "caption": caption[:1024], "parse_mode": "HTML"},
            files={"photo": ("snow.png", png, "image/png")},
        )

    def send_message(self, text: str) -> None:
        self._call(
            "sendMessage",
            data={
                "chat_id": self.chat_id,
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": "true",
            },
        )
