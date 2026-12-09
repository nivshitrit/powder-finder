"""Turn triggered resorts into trips and order them by price.

Snow decides *which* resorts appear (snow gate); price decides the order:
  - sheet 1: by flight price per person
  - sheet 2: by flight + cheapest stay per person
Trips without a price go to the bottom of a sheet, best snow first.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta

from powder.config import Airport, Config, Resort
from powder.flights import FlightOffer, google_flights_link
from powder.lodging import Stay, airbnb_link, booking_link
from powder.score import DateScore

ASSUMED_FLIGHT_HOURS = 4.5  # TLV -> Alps incl. airport time, used when no flight was priced


@dataclass
class Trip:
    resort: Resort
    ds: DateScore
    airport: Airport
    flight: FlightOffer | None = None
    stay: Stay | None = None
    nights: int = 7
    check_in: date | None = None
    check_out: date | None = None
    flight_pp: float | None = None  # EUR per person, round trip
    stay_pp: float | None = None  # EUR per person for all nights
    total_pp: float | None = None  # flight + stay, only when both are priced
    extras_pp: dict[str, float] = field(default_factory=dict)  # transfer, lift pass (info only)
    travel_hours: float = 0.0
    links: dict[str, str] = field(default_factory=dict)
    reason: str = ""  # why this resort alerted (new / score jump)
    trend: list[float] = field(default_factory=list)  # this storm's score over the last runs, oldest first
    searched: bool = False  # flights were searched (so no flight_pp = no direct flight found)


def build_trip(
    resort: Resort,
    ds: DateScore,
    flights: list[FlightOffer],
    stays: list[Stay],
    cfg: Config,
    reason: str = "",
) -> Trip:
    n = cfg.group.size
    by_iata = {a.iata: a for a in resort.airports}

    flight = min((f for f in flights if f.destination in by_iata), key=lambda f: f.price_pp_eur, default=None)
    airport = by_iata[flight.destination] if flight else min(resort.airports, key=lambda a: a.transfer_hours)

    out_off, ret_off = cfg.pricing.flights.date_pairs[0]
    check_in = date.fromisoformat(flight.out_date) if flight else ds.arrival + timedelta(days=out_off)
    check_out = date.fromisoformat(flight.ret_date) if flight else ds.arrival + timedelta(days=ret_off)
    nights = (check_out - check_in).days

    stay = min(stays, key=lambda s: s.price_per_night_eur, default=None)
    t = Trip(resort, ds, airport, flight, stay, nights, check_in, check_out, reason=reason)
    if flight:
        t.flight_pp = flight.price_pp_eur
    if stay:
        t.stay_pp = round(stay.price_per_night_eur * nights / n, 0)
    if t.flight_pp is not None and t.stay_pp is not None:
        t.total_pp = t.flight_pp + t.stay_pp
    t.extras_pp = {"transfer": 2 * airport.transfer_eur_pp, "lift_pass": resort.lift_pass_6d_eur}

    flight_h = flight.duration_min / 60 if flight and flight.duration_min else ASSUMED_FLIGHT_HOURS
    t.travel_hours = round(flight_h + airport.transfer_hours, 1)

    t.links = {
        "flights": flight.link if flight else google_flights_link(cfg.group.origin, airport.iata, check_in, check_out),
        "airbnb": airbnb_link(resort, check_in, check_out, n),
        "booking": booking_link(resort, check_in, check_out, n),
    }
    if stay:
        t.links["stay"] = stay.link
    return t


def _by(price_of) -> callable:
    return lambda t: (price_of(t) is None, price_of(t) or 0, -t.ds.score)


def by_flight(trips: list[Trip]) -> list[Trip]:
    return sorted(trips, key=_by(lambda t: t.flight_pp))


def by_total(trips: list[Trip]) -> list[Trip]:
    return sorted(trips, key=_by(lambda t: t.total_pp))


def budget_price(t: Trip, cfg: Config) -> float | None:
    return t.flight_pp if cfg.budget.price == "flight" else t.total_pp


def under_budget(trips: list[Trip], cfg: Config) -> list[Trip]:
    """Priced trips at or below budget.max_eur_pp, cheapest first. Empty when no budget is set."""
    cap = cfg.budget.max_eur_pp
    if cap is None:
        return []
    hits = [t for t in trips if (p := budget_price(t, cfg)) is not None and p <= cap]
    return sorted(hits, key=lambda t: budget_price(t, cfg))
