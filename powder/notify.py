"""Telegram message formatting + sending (sendPhoto + sendMessage, HTML parse mode)."""

from __future__ import annotations

import html
import json
import logging
import os
import re

import httpx

from powder.config import Config
from powder.rank import Trip, budget_price, by_flight, by_total, under_budget
from powder.score import DateScore

log = logging.getLogger(__name__)
API = "https://api.telegram.org/bot{token}/{method}"
MAX_LEN = 4096
# Booking links (flights / Airbnb / Booking / stay). Their URLs don't count toward Telegram's limit.
SHOW_LINKS = True


def _e(s: object) -> str:
    return html.escape(str(s), quote=False)


def _a(url: str, text: str) -> str:
    if not SHOW_LINKS:
        return _e(text)
    return f'<a href="{html.escape(url)}">{_e(text)}</a>'


def _snow_line(ds: DateScore, cfg: Config) -> str:
    parts = [f"❄️ {ds.snow_cm:.0f} cm", f"score {ds.score:.0f}"]
    if ds.quality == "cold":
        parts.append(f"🥶 dry powder ({ds.snow_temp_c:.0f}°C)")
    elif ds.quality == "heavy":
        parts.append(f"💧 heavy snow ({ds.snow_temp_c:.0f}°C)")
    return " · ".join(parts)


def _confidence_line(ds: DateScore, cfg: Config) -> str:
    """Ensemble agreement: chance of >= go.cm and the likely (p10-p90) range."""
    if ds.ens_p_go is None:
        return ""
    p = ds.ens_p_go
    dot = "🟢" if p >= 0.7 else "🟡" if p >= 0.4 else "🔴"
    return f"{dot} {p:.0%} chance of ≥{cfg.alerts.go.cm:.0f} cm · likely {ds.ens_p10:.0f}–{ds.ens_p90:.0f} cm"


def _bluebird_line(ds: DateScore) -> str:
    """Powder + clear-sky ski days, each with its fresh snow."""
    if not ds.bluebird_days:
        return ""
    fresh = ds.bluebird_fresh_cm if len(ds.bluebird_fresh_cm) == len(ds.bluebird_days) else [None] * len(ds.bluebird_days)
    days = [f"{d:%a %d}" + (f" ({cm:.0f} cm fresh)" if cm is not None else "") for d, cm in zip(ds.bluebird_days, fresh)]
    return "☀️ Bluebird days: " + " · ".join(days)


def _ds_lines(ds: DateScore, cfg: Config) -> list[str]:
    lines = [_snow_line(ds, cfg), _confidence_line(ds, cfg), _bluebird_line(ds), _warnings(ds)]
    return ["   " + x for x in lines if x]


def _warnings(ds: DateScore) -> str:
    warn = []
    if ds.rain_days:
        warn.append(f"🌧 {ds.rain_days} day(s) of rain on fresh snow")
    if ds.wind_days:
        warn.append(f"💨 {ds.wind_days} windy day(s)")
    if ds.whiteout_days:
        warn.append("🌫 whiteout " + ", ".join(f"{d:%a %d}" for d in ds.whiteout_days))
    if ds.base_factor > 1:
        warn.append(f"🏔 deep base ~{ds.base_cm} cm")
    if ds.base_factor < 1:
        warn.append(f"🪨 thin base ~{ds.base_cm} cm" + (" (resort report)" if ds.base_src == "resort" else ""))
    return " · ".join(warn)


def _title(t: Trip) -> str:
    return f"<b>{_e(t.resort.display_name)}</b>"


def _trend(t: Trip) -> str:
    """Score of this storm over the last runs: a forecast that keeps strengthening is more trustworthy."""
    if len(t.trend) < 2:
        return ""
    first, last = t.trend[0], t.trend[-1]
    arrow = "📈" if last >= first * 1.1 else "📉" if last <= first * 0.9 else "➡️"
    return f"{arrow} " + " → ".join(f"{v:.0f}" for v in t.trend)


def _reason_line(t: Trip) -> list[str]:
    parts = [x for x in (_trend(t), _e(t.reason)) if x]
    return ["   " + " · ".join(parts)] if parts else []


def _dm(iso: str) -> str:
    """'2026-12-12' -> '12/12'"""
    return f"{iso[8:10]}/{iso[5:7]}"


def _flight_line(t: Trip, cfg: Config) -> str:
    f = t.flight
    assert f is not None
    return f"✈️ {cfg.group.origin}→{f.destination} {_dm(f.out_date)}-{_dm(f.ret_date)}"


def _links(t: Trip, *keys: str) -> list[str]:
    """Indented 🔗 line as a one-item list, or [] while links are disabled."""
    if not SHOW_LINKS:
        return []
    names = {"flights": "flights", "stay": "stay", "airbnb": "Airbnb", "booking": "Booking"}
    return ["   🔗 " + " · ".join(_a(t.links[k], names[k]) for k in keys if k in t.links)]


def flight_entry(i: int, t: Trip, cfg: Config) -> str:
    lines = [f"<b>{i}.</b> {_title(t)} · <b>€{t.flight_pp:.0f}</b>/pp", "   " + _flight_line(t, cfg)]
    lines += _ds_lines(t.ds, cfg)
    lines += _reason_line(t)
    lines += _links(t, "flights", "airbnb", "booking")
    return "\n".join(lines)


def total_entry(i: int, t: Trip, cfg: Config) -> str:
    s = t.stay
    assert s is not None
    km = f" · {s.km_from_lifts} km" if s.km_from_lifts is not None else ""
    rating = f" · ★{s.rating}" if s.rating else ""
    return "\n".join(
        [
            f"<b>{i}. €{t.total_pp:.0f}</b>/pp {_title(t)}",
            f"   = ✈️ €{t.flight_pp:.0f} + 🏠 €{t.stay_pp:.0f} ({t.nights} nights)",
            f"   🏠 {_a(s.link, s.name)} · €{s.price_per_night_eur:.0f}/night{km}{rating}",
            *_reason_line(t),
            *_links(t, "flights", "airbnb", "booking"),
        ]
    )


def unpriced_entry(t: Trip, cfg: Config) -> str:
    lines = [f"• {_title(t)}", *_ds_lines(t.ds, cfg), *_reason_line(t)]
    return "\n".join(lines + _links(t, "flights", "airbnb", "booking"))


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
    names = " · ".join(f"{_e(t.resort.display_name)} €{budget_price(t, cfg):.0f}" for t in hits)
    return (
        f"💰 {tag + ' ' if tag else ''}<b>{len(hits)} trip(s) under your €{cfg.budget.max_eur_pp:.0f} budget</b> "
        f"<i>({what}, per person)</i>: {names}"
    )


def bluebird_message(trips: list[Trip], cfg: Config) -> str:
    """Standalone, tagged message for storms with >= alerts.bluebird_days bluebird days (trips already filtered to the
    storms due a bluebird alert). Empty when there are none."""
    if not trips:
        return ""
    tag = _mention(cfg)
    n = len(trips)
    lines = [
        f"☀️☀️☀️ {tag + ' ' if tag else ''}<b>Bluebird alert: {n} storm{'s' if n > 1 else ''} with "
        f"{cfg.alerts.bluebird_days}+ sunny powder days</b>"
    ]
    for t in trips:
        ds = t.ds
        price = f" · ✈️ €{t.flight_pp:.0f}/pp" if t.flight_pp is not None else ""
        lines += [
            "",
            f"{_title(t)} · arrive {ds.arrival:%a %d %b}{price}",
            f"   ❄️ {ds.snow_cm:.0f} cm · score {ds.score:.0f}",
            "   " + _bluebird_line(ds),
            *_links(t, "flights", "airbnb", "booking"),
        ]
    sc = cfg.score
    models = " + ".join(m.split("_")[0].upper() for m in sc.bluebird_sun_models)
    lines += [
        "",
        f"<i>Bluebird = ≥{sc.bluebird_fresh_cm:.0f} cm fresh by morning, then ≥{sc.bluebird_sun_frac:.0%} sunshine "
        f"({models} agree), no lift-closing wind.</i>",
    ]
    return "\n".join(lines)


def visible_len(text: str) -> int:
    """Length as Telegram counts it: text after HTML parsing (tags and href URLs don't count)."""
    return len(html.unescape(re.sub(r"<[^>]+>", "", text)))


def split_message(text: str, limit: int = MAX_LEN) -> list[str]:
    """Split a long message into Telegram-sized chunks (by visible length) at entry boundaries (blank lines), never inside an
    entry or an HTML tag. An entry longer than the limit on its own is split at line breaks."""
    chunks: list[str] = []
    cur = ""
    for block in text.split("\n\n"):
        pieces = [block] if visible_len(block) <= limit else block.split("\n")
        sep = "\n\n"
        for piece in pieces:
            if visible_len(piece) > limit:  # last resort for a single absurdly long line
                piece = _e(html.unescape(re.sub(r"<[^>]+>", "", piece))[:limit])
            if cur and visible_len(cur) + len(sep) + visible_len(piece) > limit:
                chunks.append(cur)
                cur = ""
            cur = f"{cur}{sep}{piece}" if cur else piece
            sep = "\n"  # pieces of one oversized entry stay on adjacent lines
        sep = "\n\n"
    if cur:
        chunks.append(cur)
    return chunks


def format_messages(trips: list[Trip], cfg: Config, dry_run: bool = False) -> list[str]:
    """Two messages, lists only (no header): (1) trips by flight price, (2) trips by flight + stay. (2) only when anything is priced."""
    n_max = cfg.rank.top_n

    flights = [t for t in by_flight(trips) if t.flight_pp is not None][:n_max]
    no_direct = [t for t in by_flight(trips) if t.flight_pp is None and t.searched]
    unpriced = [t for t in by_flight(trips) if t.flight_pp is None and not t.searched][
        : cfg.alerts.max_resorts_in_message
    ]

    one = []
    if ping := budget_line(trips, cfg):
        one.append(ping)
    one += [flight_entry(i, t, cfg) for i, t in enumerate(flights, 1)]
    if no_direct:
        one.append(
            "<b>No direct flight found</b>: "
            + " · ".join(
                f"{_e(t.resort.display_name)} ({_a(t.links['flights'], 'search')})" if SHOW_LINKS else _e(t.resort.display_name)
                for t in no_direct
            )
        )
    if unpriced:
        why = "beyond pricing.max_resorts_per_run" if flights or no_direct else "set SERPAPI_KEY to get prices"
        one.append(f"<b>Not priced</b> <i>({why})</i>")
        one += [unpriced_entry(t, cfg) for t in unpriced]
    messages = ["\n\n".join(one)]

    if flights:
        totals = [t for t in by_total(trips) if t.total_pp is not None][:n_max]
        two = ["🏠 <b>Flight + stay</b>"]
        two += [total_entry(i, t, cfg) for i, t in enumerate(totals, 1)]
        no_stay = [t for t in flights if t.total_pp is None]
        if no_stay:
            two.append(
                "<b>No stay priced</b>: "
                + " · ".join(
                    f"{_e(t.resort.display_name)} ({_a(t.links['airbnb'], 'Airbnb')}, {_a(t.links['booking'], 'Booking')})"
                    if SHOW_LINKS
                    else _e(t.resort.display_name)
                    for t in no_stay
                )
            )
        messages.append("\n\n".join(two))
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

    def send_photos(self, pngs: list[bytes], caption: str = "") -> None:
        """One photo -> sendPhoto; several -> albums (sendMediaGroup, 2-10 photos each). Caption on the first."""
        if len(pngs) == 1:
            self.send_photo(pngs[0], caption)
            return
        for start in range(0, len(pngs), 10):
            group = pngs[start : start + 10]
            if len(group) == 1:  # an album needs >= 2 photos
                self.send_photo(group[0])
                continue
            media = []
            for i, _ in enumerate(group):
                m = {"type": "photo", "media": f"attach://photo{i}"}
                if start == 0 and i == 0 and caption:
                    m |= {"caption": caption[:1024], "parse_mode": "HTML"}
                media.append(m)
            self._call(
                "sendMediaGroup",
                data={"chat_id": self.chat_id, "media": json.dumps(media)},
                files={f"photo{i}": (f"snow{start + i + 1}.png", png, "image/png") for i, png in enumerate(group)},
            )

    def pin(self, message_id: int) -> None:
        """Pin a message so it stays at the top of the chat. Best effort: in a group the bot needs pin rights."""
        try:
            self._call("pinChatMessage", data={"chat_id": self.chat_id, "message_id": message_id})
        except Exception as exc:  # noqa: BLE001 — the message itself already went out
            log.warning("could not pin message %s: %s", message_id, exc)

    def send_message(self, text: str) -> list[int]:
        """Long messages go out as several messages, split between entries (Telegram caps at 4096 chars).
        Returns the sent message ids."""
        ids = []
        for chunk in split_message(text):
            data = self._call(
                "sendMessage",
                data={
                    "chat_id": self.chat_id,
                    "text": chunk,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": "true",
                },
            )
            ids.append(data["result"]["message_id"])
        return ids
