"""Typed loaders for config.yaml and resorts.yaml."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, model_validator

# Project directory holding resorts.yaml / config.yaml / state.json. The current working directory
# (the repo checkout), not the package location, which is site-packages on a non-editable install.
ROOT = Path(os.environ.get("POWDER_ROOT") or Path.cwd()).resolve()


# ---------------------------------------------------------------- resorts.yaml


class Airport(BaseModel):
    iata: str
    transfer_hours: float
    transfer_eur_pp: float = Field(
        description="Estimated one-way transfer cost per person (shared shuttle / split rental car)."
    )


COUNTRY_NAMES = {
    "AD": "Andorra",
    "AT": "Austria",
    "BG": "Bulgaria",
    "CH": "Switzerland",
    "ES": "Spain",
    "FR": "France",
    "GE": "Georgia",
    "IT": "Italy",
}


class Resort(BaseModel):
    id: str
    name: str
    country: str
    lat: float
    lon: float
    base_m: int
    summit_m: int
    mid_m: int | None = None  # defaults to midpoint of base/summit
    airports: list[Airport]
    lift_pass_6d_eur: float
    lodging_query: str  # free-text area for Google Hotels / Booking / Airbnb
    lodging_radius_km: float = 6.0
    snowforecast: str | None = None  # snow-forecast.com page name, for resort-reported snow depth

    @model_validator(mode="after")
    def _default_mid(self) -> "Resort":
        if self.mid_m is None:
            self.mid_m = round((self.base_m + self.summit_m) / 2)
        return self

    @property
    def country_name(self) -> str:
        return COUNTRY_NAMES.get(self.country.upper(), self.country)

    @property
    def display_name(self) -> str:
        """Resort name with its country, e.g. "St. Anton am Arlberg, Austria"."""
        return f"{self.name}, {self.country_name}"

    @property
    def mid(self) -> int:
        assert self.mid_m is not None
        return self.mid_m


# ----------------------------------------------------------------- config.yaml


class GroupCfg(BaseModel):
    size: int = 4
    origin: str = "TLV"
    timezone: str = "Asia/Jerusalem"


class ForecastCfg(BaseModel):
    deterministic_models: list[str] = ["ecmwf_ifs", "icon_seamless", "gfs_seamless"]
    ensemble_models: list[str] = ["ecmwf_ifs025", "gfs05"]
    forecast_days: int = 16
    cache_ttl_minutes: int = 120


class ScoreCfg(BaseModel):
    days_before: int = 3  # window starts D - days_before
    stay_days: int = 6  # ski days D .. D + stay_days - 1
    # weight per window day, from D-days_before to D+stay_days-1 (len = days_before + stay_days)
    weights: list[float] = [1.0, 1.0, 1.0, 0.9, 0.8, 0.7, 0.6, 0.5, 0.3]
    rain_mm: float = 5.0  # a window day with >= this much rain at mid elevation is a rain day
    rain_day_penalty: float = 0.2
    rain_floor: float = 0.3
    gust_kmh: float = 70.0  # stay day with summit gusts above this = lift-hold day
    wind_day_penalty: float = 0.08
    thin_base_cm: float = 50.0
    thin_base_factor: float = 0.75
    deep_base_cm: float = 150.0  # projected mid-mountain depth on day D at or above this = bonus
    deep_base_factor: float = 1.1
    # rain only hurts once there's fresh snow to ruin: a rain day counts if >= this much fell earlier in the window
    rain_on_snow_cm: float = 10.0
    # snow quality from the snow-weighted air temperature at mid while it snowed
    cold_snow_c: float = -8.0  # at or below: light, dry powder
    cold_snow_factor: float = 1.1
    heavy_snow_c: float = -2.0  # above: dense, wet snow
    heavy_snow_factor: float = 0.85
    # bluebird day = powder day + clear skies: a ski day with >= bluebird_fresh_cm fresh (the 2 days before + overnight),
    # < bluebird_lift_snow_cm falling while the lifts run, and sunshine >= bluebird_sun_frac of daylight in every
    # bluebird_sun_models model (at least bluebird_min_models of them must cover the day)
    bluebird_sun_frac: float = 0.6
    bluebird_fresh_cm: float = 15.0
    bluebird_lift_snow_cm: float = 2.0
    # GFS sunshine is unreliable (forecasts ~90 % sun on days it also snows 30 cm), so only these count
    bluebird_sun_models: list[str] = ["ecmwf_ifs", "icon_seamless"]
    bluebird_min_models: int = 2
    bluebird_day_bonus: float = 0.03
    bluebird_max_factor: float = 1.12
    # whiteout day (reported only, doesn't change the score): a model-mean median visibility 09-16 below whiteout_vis_m
    # (cloud / fog on the hill), or a blizzard: >= whiteout_lift_snow_cm falling 09-16 with summit gusts above
    # whiteout_gust_kmh (blowing snow, which model visibility tends to miss). Heavy snow alone isn't a whiteout.
    whiteout_lift_snow_cm: float = 7.0
    whiteout_gust_kmh: float = 50.0
    whiteout_vis_m: float = 300.0

    @model_validator(mode="after")
    def _check_weights(self) -> "ScoreCfg":
        if len(self.weights) != self.days_before + self.stay_days:
            raise ValueError("score.weights must have days_before + stay_days entries")
        return self


class GoCfg(BaseModel):
    lead_min: int = 3
    lead_max: int = 8
    cm: float = 50
    min_models: int = 2
    min_score: float = 25
    min_ens_ratio: float = 0.4  # ensemble median must be >= this share of cm (skipped if no ensemble)


class AlertCfg(BaseModel):
    go: GoCfg = GoCfg()
    realert_score_jump: float = 0.25  # re-alert if score grows by >= 25 %
    same_storm_days: int = 3  # best arrival date within +-N days = same storm
    max_resorts_in_message: int = 8
    # a GO storm with >= this many bluebird days gets its own tagged + pinned Telegram message, once per storm (0 = off)
    bluebird_days: int = 3


class FlightsCfg(BaseModel):
    enabled: bool = True
    provider: str = "serpapi"  # serpapi | duffel
    # (outbound offset, return offset) relative to arrival date D
    date_pairs: list[tuple[int, int]] = [(-1, 6), (0, 6)]
    adults_in_search: int | None = None  # None -> group.size
    price_is_total: bool = True  # verified: SerpApi price covers all adults in the search
    max_stops: int = 0  # 0 = direct flights only
    currency: str = "EUR"


class LodgingCfg(BaseModel):
    enabled: bool = True
    max_km_from_lifts: float = 5.0
    min_rating: float = 3.8
    results: int = 3


class PricingCfg(BaseModel):
    max_resorts_per_run: int = 5
    cache_hours: int = 12
    flights: FlightsCfg = FlightsCfg()
    lodging: LodgingCfg = LodgingCfg()
    fx_to_eur: dict[str, float] = {"EUR": 1.0, "USD": 0.92, "GBP": 1.17, "CHF": 1.06, "ILS": 0.25}


class RankCfg(BaseModel):
    top_n: int = 5  # entries per sheet (by flight / by flight + stay)
    # Send the second "flight + stay" sheet. When off, lodging isn't searched either (saves SerpApi quota),
    # unless a total-price budget needs it.
    flight_stay_message: bool = False


class BudgetCfg(BaseModel):
    # Per-person ceiling in EUR. None = no budget: the report is sent as usual, nobody is tagged.
    max_eur_pp: float | None = None
    price: Literal["total", "flight"] = "total"  # compare flight + stay, or flight alone
    # Who to tag when a trip is under budget: "@username" or a numeric Telegram user id.
    # Env TELEGRAM_MENTION overrides it (handy as a repo secret).
    mention: str = ""


class Config(BaseModel):
    group: GroupCfg = GroupCfg()
    forecast: ForecastCfg = ForecastCfg()
    score: ScoreCfg = ScoreCfg()
    alerts: AlertCfg = AlertCfg()
    pricing: PricingCfg = PricingCfg()
    rank: RankCfg = RankCfg()
    budget: BudgetCfg = BudgetCfg()


def load_config(path: Path | str = ROOT / "config.yaml") -> Config:
    data = yaml.safe_load(Path(path).read_text()) or {}
    return Config.model_validate(data)


def load_resorts(path: Path | str = ROOT / "resorts.yaml") -> list[Resort]:
    data = yaml.safe_load(Path(path).read_text())
    resorts = [Resort.model_validate(r) for r in data["resorts"]]
    ids = [r.id for r in resorts]
    if len(ids) != len(set(ids)):
        raise ValueError("duplicate resort ids in resorts.yaml")
    return resorts
