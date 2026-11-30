"""Group lodging: SerpApi Google Hotels (vacation rentals) + prefilled Airbnb / Booking deep links."""

from __future__ import annotations

import logging
import math
import os
import re
from dataclasses import asdict, dataclass
from datetime import date, datetime
from typing import Any
from urllib.parse import quote, urlencode

import httpx

from powder.config import Config, Resort

log = logging.getLogger(__name__)


@dataclass
class Stay:
    name: str
    price_per_night_eur: float  # whole property
    km_from_lifts: float | None
    rating: float | None
    reviews: int | None
    sleeps: int | None
    kind: str
    link: str


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def _bounds(resort: Resort) -> tuple[float, float, float, float]:
    """(ne_lat, ne_lng, sw_lat, sw_lng) around the resort, lodging_radius_km wide."""
    dlat = resort.lodging_radius_km / 111.0
    dlon = resort.lodging_radius_km / (111.0 * math.cos(math.radians(resort.lat)))
    return resort.lat + dlat, resort.lon + dlon, resort.lat - dlat, resort.lon - dlon


def airbnb_link(resort: Resort, check_in: date, check_out: date, guests: int) -> str:
    ne_lat, ne_lng, sw_lat, sw_lng = _bounds(resort)
    q = {
        "checkin": check_in.isoformat(),
        "checkout": check_out.isoformat(),
        "adults": guests,
        "min_bedrooms": max(1, math.ceil(guests / 2)),
        "ne_lat": f"{ne_lat:.4f}",
        "ne_lng": f"{ne_lng:.4f}",
        "sw_lat": f"{sw_lat:.4f}",
        "sw_lng": f"{sw_lng:.4f}",
        "search_by_map": "true",
    }
    return f"https://www.airbnb.com/s/{quote(resort.lodging_query)}/homes?" + urlencode(q)


def booking_link(resort: Resort, check_in: date, check_out: date, guests: int) -> str:
    q = {
        "ss": resort.lodging_query,
        "checkin": check_in.isoformat(),
        "checkout": check_out.isoformat(),
        "group_adults": guests,
        "group_children": 0,
        "no_rooms": 1,
        "order": "price",
    }
    return "https://www.booking.com/searchresults.html?" + urlencode(q)


_SLEEPS = re.compile(r"(?:sleeps|up to)\s*(\d+)|(\d+)\s*(?:guests|people)", re.I)


def _sleeps(prop: dict) -> int | None:
    for s in prop.get("essential_info") or []:
        if m := _SLEEPS.search(str(s)):
            return int(m.group(1) or m.group(2))
    return None


class SerpApiLodging:
    URL = "https://serpapi.com/search.json"

    def __init__(self, api_key: str, cfg: Config, client: httpx.Client | None = None):
        self.key = api_key
        self.cfg = cfg
        self.client = client or httpx.Client(timeout=60)

    def search(self, resort: Resort, check_in: date, check_out: date, guests: int) -> list[Stay]:
        lc = self.cfg.pricing.lodging
        params = {
            "engine": "google_hotels",
            "api_key": self.key,
            "q": resort.lodging_query,
            "check_in_date": check_in.isoformat(),
            "check_out_date": check_out.isoformat(),
            "adults": guests,
            "vacation_rentals": "true",
            "bedrooms": max(1, math.ceil(guests / 2)),
            "currency": "EUR",
            "hl": "en",
            "sort_by": 3,  # lowest price
        }
        r = self.client.get(self.URL, params=params)
        r.raise_for_status()
        data = r.json()
        if data.get("error"):
            log.info("serpapi hotels %s: %s", resort.id, data["error"])
            return []

        stays: list[Stay] = []
        for p in data.get("properties") or []:
            nightly = (p.get("rate_per_night") or {}).get("extracted_lowest")
            if nightly is None:
                total = (p.get("total_rate") or {}).get("extracted_lowest")
                nights = (check_out - check_in).days
                nightly = total / nights if total else None
            if nightly is None:
                continue
            gps = p.get("gps_coordinates") or {}
            km = (
                round(haversine_km(resort.lat, resort.lon, gps["latitude"], gps["longitude"]), 1)
                if "latitude" in gps
                else None
            )
            sleeps = _sleeps(p)
            rating = p.get("overall_rating")
            if km is not None and km > lc.max_km_from_lifts:
                continue
            if sleeps is not None and sleeps < guests:
                continue
            if rating is not None and rating < lc.min_rating:
                continue
            link = p.get("link") or (
                "https://www.google.com/travel/search?q=" + quote(f"{p.get('name', '')} {resort.lodging_query}")
            )
            stays.append(
                Stay(
                    name=p.get("name", "?"),
                    price_per_night_eur=round(float(nightly), 0),
                    km_from_lifts=km,
                    rating=rating,
                    reviews=p.get("reviews"),
                    sleeps=sleeps,
                    kind=p.get("type", "vacation rental"),
                    link=link,
                )
            )
        stays.sort(key=lambda s: s.price_per_night_eur)
        return stays[: lc.results]


def make_lodging(cfg: Config) -> SerpApiLodging | None:
    if not cfg.pricing.lodging.enabled:
        return None
    if key := os.environ.get("SERPAPI_KEY"):
        return SerpApiLodging(key, cfg)
    log.warning("lodging: SERPAPI_KEY not set; only deep links will be included")
    return None


def stays_for_resort(
    provider: SerpApiLodging,
    resort: Resort,
    check_in: date,
    check_out: date,
    cfg: Config,
    cache: dict[str, Any],
    now: datetime,
) -> list[Stay]:
    key = f"lodging|{resort.id}|{check_in}|{check_out}|{cfg.group.size}"
    if key in cache:
        return [Stay(**s) for s in cache[key]["data"]]
    try:
        stays = provider.search(resort, check_in, check_out, cfg.group.size)
    except httpx.HTTPError as exc:
        log.warning("lodging search failed for %s: %s", resort.id, exc)
        return []
    cache[key] = {"at": now.isoformat(), "data": [asdict(s) for s in stays]}
    return stays
