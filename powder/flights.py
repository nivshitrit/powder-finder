"""Flight search adapters (SerpApi Google Flights, Duffel) behind one interface."""

from __future__ import annotations

import base64
import logging
import os
import re
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, timedelta
from typing import Any, Protocol
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

import httpx

from powder.config import Config, Resort

log = logging.getLogger(__name__)


@dataclass
class FlightOffer:
    provider: str
    price_pp_eur: float
    out_date: str
    ret_date: str
    destination: str  # IATA of the arrival airport
    airlines: str
    stops: int
    duration_min: int | None  # outbound door-to-door flight time
    link: str


class FlightProvider(Protocol):
    name: str

    def search(self, origin: str, dests: list[str], out: date, ret: date, adults: int) -> list[FlightOffer]: ...


def google_flights_link(origin: str, dest: str, out: date, ret: date) -> str:
    q = f"Flights from {origin} to {dest} on {out.isoformat()} through {ret.isoformat()}"
    return "https://www.google.com/travel/flights?q=" + quote(q)


def _varint(b: bytes, i: int) -> tuple[int, int]:
    r = shift = 0
    while True:
        x = b[i]
        i += 1
        r |= (x & 0x7F) << shift
        shift += 7
        if x < 0x80:
            return r, i


_PASSENGER_FIELD = 8  # repeated varint in the tfs protobuf, one entry per traveller (1 = adult)


def single_passenger_link(url: str) -> str:
    """Rewrite a Google Flights `tfs=` link to one passenger (tickets are bought individually).

    The search still runs for the whole group, so the fare is one the group can actually get;
    only the link changes. Links that can't be parsed are returned unchanged.
    """
    parts = urlsplit(url)
    qs = parse_qsl(parts.query, keep_blank_values=True)
    tfs = next((v for k, v in qs if k == "tfs"), None)
    if not tfs:
        return url
    try:
        padded = (tfs + "=" * (-len(tfs) % 4)).replace("-", "+").replace("_", "/")
        b = base64.b64decode(padded, validate=True)
        out, i, seen_passenger, dropped = bytearray(), 0, False, False
        while i < len(b):
            start = i
            key, i = _varint(b, i)
            field, wire = key >> 3, key & 7
            if wire == 0:
                _, i = _varint(b, i)
            elif wire == 2:
                n, i = _varint(b, i)
                i += n
            else:  # fixed-width types don't appear in these links
                return url
            if i > len(b):
                return url
            if field == _PASSENGER_FIELD and wire == 0:
                if seen_passenger:
                    dropped = True
                    continue
                seen_passenger = True
            out += b[start:i]
    except (ValueError, IndexError):  # binascii.Error is a ValueError
        return url
    if not dropped:
        return url
    new_tfs = base64.urlsafe_b64encode(bytes(out)).decode().rstrip("=")
    query = urlencode([(k, new_tfs if k == "tfs" else v) for k, v in qs], safe="")
    return urlunsplit(parts._replace(query=query))


# --------------------------------------------------------------------------- SerpApi


class SerpApiFlights:
    name = "serpapi"
    URL = "https://serpapi.com/search.json"

    def __init__(self, api_key: str, cfg: Config, client: httpx.Client | None = None):
        self.key = api_key
        self.fc = cfg.pricing.flights
        self.client = client or httpx.Client(timeout=60)

    def search(self, origin: str, dests: list[str], out: date, ret: date, adults: int) -> list[FlightOffer]:
        params = {
            "engine": "google_flights",
            "api_key": self.key,
            "departure_id": origin,
            "arrival_id": ",".join(dests),  # SerpApi accepts comma-separated airports
            "outbound_date": out.isoformat(),
            "return_date": ret.isoformat(),
            "type": 1,  # round trip
            "adults": adults,
            "currency": self.fc.currency,
            "hl": "en",
            "stops": {0: 1, 1: 2, 2: 3}.get(self.fc.max_stops, 0),
            "sort_by": 2,  # price
        }
        r = self.client.get(self.URL, params=params)
        r.raise_for_status()
        data = r.json()
        if data.get("error"):
            # "no results" is reported as an error by SerpApi
            log.info("serpapi flights %s→%s %s: %s", origin, dests, out, data["error"])
            return []
        meta_url = (data.get("search_metadata") or {}).get("google_flights_url")
        offers = []
        for it in (data.get("best_flights") or []) + (data.get("other_flights") or []):
            legs = it.get("flights") or []
            if not legs or it.get("price") is None:
                continue
            dest = legs[-1]["arrival_airport"]["id"]
            price = float(it["price"])
            offers.append(
                FlightOffer(
                    provider=self.name,
                    price_pp_eur=round(price / adults if self.fc.price_is_total else price, 0),
                    out_date=out.isoformat(),
                    ret_date=ret.isoformat(),
                    destination=dest,
                    airlines=", ".join(dict.fromkeys(leg.get("airline", "?") for leg in legs)),
                    stops=len(legs) - 1,
                    duration_min=it.get("total_duration"),
                    link=single_passenger_link(meta_url) if meta_url else google_flights_link(origin, dest, out, ret),
                )
            )
        return offers


# --------------------------------------------------------------------------- Duffel


_ISO_DUR = re.compile(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?")


def _iso_minutes(s: str | None) -> int | None:
    if not s:
        return None
    m = _ISO_DUR.fullmatch(s)
    if not m:
        return None
    d, h, mi = (int(x or 0) for x in m.groups())
    return d * 1440 + h * 60 + mi


class DuffelFlights:
    name = "duffel"
    URL = "https://api.duffel.com/air/offer_requests"

    def __init__(self, token: str, cfg: Config, client: httpx.Client | None = None):
        self.token = token
        self.cfg = cfg
        self.client = client or httpx.Client(timeout=90)

    def search(self, origin: str, dests: list[str], out: date, ret: date, adults: int) -> list[FlightOffer]:
        offers: list[FlightOffer] = []
        fx = self.cfg.pricing.fx_to_eur
        for dest in dests:  # Duffel takes one destination per request
            body = {
                "data": {
                    "slices": [
                        {"origin": origin, "destination": dest, "departure_date": out.isoformat()},
                        {"origin": dest, "destination": origin, "departure_date": ret.isoformat()},
                    ],
                    "passengers": [{"type": "adult"} for _ in range(adults)],
                    "cabin_class": "economy",
                    "max_connections": self.cfg.pricing.flights.max_stops,
                }
            }
            r = self.client.post(
                self.URL,
                params={"return_offers": "true", "supplier_timeout": 20000},
                json=body,
                headers={
                    "Authorization": f"Bearer {self.token}",
                    "Duffel-Version": "v2",
                    "Accept": "application/json",
                },
            )
            if r.status_code >= 400:
                log.warning("duffel %s→%s: HTTP %s %s", origin, dest, r.status_code, r.text[:200])
                continue
            for o in r.json()["data"].get("offers", []):
                rate = fx.get(o["total_currency"])
                if rate is None:
                    log.warning("duffel: no FX rate for %s, skipping offer", o["total_currency"])
                    continue
                first = o["slices"][0]
                segs = first.get("segments") or []
                offers.append(
                    FlightOffer(
                        provider=self.name,
                        price_pp_eur=round(float(o["total_amount"]) * rate / adults, 0),
                        out_date=out.isoformat(),
                        ret_date=ret.isoformat(),
                        destination=dest,
                        airlines=(o.get("owner") or {}).get("name", "?"),
                        stops=max(0, len(segs) - 1),
                        duration_min=_iso_minutes(first.get("duration")),
                        link=google_flights_link(origin, dest, out, ret),
                    )
                )
        return offers


# --------------------------------------------------------------------------- orchestration


def make_provider(cfg: Config) -> FlightProvider | None:
    fc = cfg.pricing.flights
    if not fc.enabled:
        return None
    if fc.provider == "serpapi" and (key := os.environ.get("SERPAPI_KEY")):
        return SerpApiFlights(key, cfg)
    if fc.provider == "duffel" and (tok := os.environ.get("DUFFEL_TOKEN")):
        return DuffelFlights(tok, cfg)
    log.warning("flights: provider %s has no credentials in env; skipping flight pricing", fc.provider)
    return None


def cheapest_for_resort(
    provider: FlightProvider,
    resort: Resort,
    arrival: date,
    cfg: Config,
    cache: dict[str, Any],
    now: datetime,
) -> list[FlightOffer]:
    """All offers across the configured date pairs, cheapest first. Uses/updates the state price cache."""
    fc = cfg.pricing.flights
    adults = fc.adults_in_search or cfg.group.size
    dests = sorted({a.iata for a in resort.airports})
    results: list[FlightOffer] = []
    for out_off, ret_off in fc.date_pairs:
        out, ret = arrival + timedelta(days=out_off), arrival + timedelta(days=ret_off)
        key = f"flights|{provider.name}|{cfg.group.origin}|{','.join(dests)}|{out}|{ret}|{adults}"
        if key in cache:
            # older cache entries may still hold group-sized links
            cached = [FlightOffer(**o) for o in cache[key]["data"]]
            results += [replace(o, link=single_passenger_link(o.link)) for o in cached]
            continue
        try:
            offers = provider.search(cfg.group.origin, dests, out, ret, adults)
        except httpx.HTTPError as exc:
            log.warning("flight search failed for %s %s: %s", resort.id, out, exc)
            continue
        offers = [o for o in offers if o.stops <= fc.max_stops]
        offers.sort(key=lambda o: o.price_pp_eur)
        cache[key] = {"at": now.isoformat(), "data": [asdict(o) for o in offers[:5]]}
        results += offers[:5]
    results.sort(key=lambda o: o.price_pp_eur)
    return results
