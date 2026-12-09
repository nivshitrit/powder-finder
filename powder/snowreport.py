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

import httpx

from powder.config import ROOT, Resort

URL = "https://www.snow-forecast.com/resorts/{slug}/6day/mid"
CACHE_DIR = ROOT / ".cache" / "snowforecast"
CACHE_TTL_S = 6 * 3600  # resorts update their reports about once a day
USER_AGENT = "powder-chaser/0.1 (personal ski-trip alerts)"

log = logging.getLogger(__name__)

_TAGS = re.compile(r"<[^>]+>")
_DEPTH = re.compile(r"(Top|Bottom) snow depth:\s*([0-9]+|—|-)?")


@dataclass
class SnowReport:
    top_cm: int | None = None
    bottom_cm: int | None = None


def parse(html: str) -> SnowReport:
    text = re.sub(r"\s+", " ", _TAGS.sub(" ", html).replace("&thinsp;", " "))
    found: dict[str, int | None] = {}
    for level, value in _DEPTH.findall(text):
        found.setdefault(level, int(value) if value.isdigit() else None)
    rep = SnowReport(found.get("Top"), found.get("Bottom"))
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
