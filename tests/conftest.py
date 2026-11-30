import copy
from datetime import date
from pathlib import Path

import pytest

from powder.config import Config, load_resorts
from powder.forecast import ResortForecast, load_fixture

FIXTURES = Path(__file__).parent / "fixtures"
TODAY = date(2026, 11, 30)  # day the Chamonix fixture was recorded


@pytest.fixture
def cfg() -> Config:
    return Config()  # code defaults == config.yaml defaults (checked in test_config)


@pytest.fixture
def chamonix():
    return next(r for r in load_resorts() if r.id == "chamonix")


@pytest.fixture
def quiet() -> ResortForecast:
    """Real Open-Meteo forecast for Chamonix recorded 2026-11-30: a quiet week."""
    return load_fixture(FIXTURES / "chamonix_2026-11-30.json")


def with_storm(rf: ResortForecast, days: dict[int, float], *, ensemble: bool = False) -> ResortForecast:
    """Copy of rf with `cm` of extra snow at mid on day index -> cm, for every deterministic model
    that covers that day (and every ensemble member if ensemble=True). A cold storm: the freezing
    level drops to 1200 m on storm days."""
    rf = copy.deepcopy(rf)
    for s in rf.det.values():
        for i, cm in days.items():
            if s.snow_mid[i] is not None:
                s.snow_mid[i] += cm
                s.precip_mid[i] = (s.precip_mid[i] or 0) + cm  # ~1 mm water per cm snow
                s.freezing_max[i] = 1200.0 if s.freezing_max[i] is not None else None
    if ensemble:
        for m in rf.ens:
            for i, cm in days.items():
                if m[i] is not None:
                    m[i] += cm
    return rf
