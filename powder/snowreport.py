"""Resort-reported snow depth (top / bottom) scraped from snow-forecast.com.

Used for the thin-base check in the score (and shown on the alert chart). Fetched once a day for
every resort, cached on disk, and never fails the run: any problem (network, layout change, no
report) just yields None, and scoring falls back to the model snow depth.
"""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import asdict, dataclass
from datetime import date, datetime

import httpx

from powder.config import ROOT, Resort

URL = "https://www.snow-forecast.com/resorts/{slug}/6day/mid"
CACHE_DIR = ROOT / ".cache" / "snowforecast"
CACHE_TTL_S = 6 * 3600  # resorts update their reports about once a day
USER_AGENT = "powder-chaser/0.1 (personal ski-trip alerts)"

log = logging.getLogger(__name__)

_TAGS = re.compile(r"<[^>]+>")
_DEPTH = re.compile(r"(Top|Bottom|Fresh) snow(?:fall)? depth:\s*([0-9]+|—|-)?")
_LAST = re.compile(r"Last snowfall:\s*(\d{1,2} [A-Z][a-z]{2} \d{4})")


@dataclass
class SnowReport:
    top_cm: int | None = None
    bottom_cm: int | None = None
    fresh_cm: int | None = None  # resort-reported fresh snow from the last snowfall
    last_snow: str | None = None  # ISO date of the last snowfall the resort reported
    # Model snowfall after the report's last snowfall and before today, i.e. snow that has fallen
    # but isn't in the resort's numbers yet. None = unknown (no last-snowfall date / no data).
    since_top_cm: float | None = None
    since_bottom_cm: float | None = None

    @property
    def last_snow_date(self) -> date | None:
        return date.fromisoformat(self.last_snow) if self.last_snow else None


def catch_up(report: SnowReport | None, past: dict[str, dict[date, float]] | None, today: date) -> None:
    """Fill since_top_cm / since_bottom_cm from past model snowfall (see forecast.fetch_past_snow).

    Counts days strictly after the report's last snowfall (the resort has measured that one) and
    strictly before today (today's snow is already in the forecast the score adds on top)."""
    last = report.last_snow_date if report else None
    if report is None or last is None or not past:
        return
    for level in ("top", "bottom"):
        days = past.get(level)
        if days:
            total = sum(cm for d, cm in days.items() if last < d < today)
            setattr(report, f"since_{level}_cm", round(total, 1))


def parse(html: str) -> SnowReport:
    text = re.sub(r"\s+", " ", _TAGS.sub(" ", html).replace("&thinsp;", " "))
    found: dict[str, int | None] = {}
    for level, value in _DEPTH.findall(text):
        found.setdefault(level, int(value) if value.isdigit() else None)
    last_iso = None
    if m := _LAST.search(text):
        try:
            last_iso = datetime.strptime(m.group(1), "%d %b %Y").date().isoformat()
        except ValueError:
            pass
    rep = SnowReport(found.get("Top"), found.get("Bottom"), found.get("Fresh"), last_iso)
    # resorts that haven't opened / reported yet show 0 / 0 — that's "no report", not bare ground
    if rep.top_cm == 0 and not rep.bottom_cm:
        rep = SnowReport()
    return rep


def fetch(resort: Resort, client: httpx.Client | None = None) -> SnowReport | None:
    if not resort.snowforecast:
        return None
    path = CACHE_DIR / f"{resort.snowforecast}.json"
    if path.exists() and time.time() - path.stat().st_mtime < CACHE_TTL_S:
        return SnowReport(**json.loads(path.read_text()))
    try:
        if client is None:
            with httpx.Client(timeout=30, follow_redirects=True, headers={"User-Agent": USER_AGENT}) as c:
                r = c.get(URL.format(slug=resort.snowforecast))
        else:
            r = client.get(URL.format(slug=resort.snowforecast))
        r.raise_for_status()
        rep = parse(r.text)
    except Exception as exc:  # noqa: BLE001 — chart extra, never fail the run over it (score falls back to model depth)
        log.warning("snow report for %s unavailable: %s", resort.id, exc)
        return None
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(asdict(rep)))
    return rep


def fetch_all(resorts: list[Resort]) -> dict[str, SnowReport | None]:
    with httpx.Client(timeout=30, follow_redirects=True, headers={"User-Agent": USER_AGENT}) as c:
        return {r.id: fetch(r, c) for r in resorts}
