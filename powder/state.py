"""state.json: alert dedupe, storm evolution history and a small price cache.

Committed back to the repo by the GitHub Actions workflow, so keep it small.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from powder.config import ROOT, Config
from powder.score import DateScore

STATE_PATH = ROOT / "state.json"
HISTORY_MAX = 40


def load_state(path: Path = STATE_PATH) -> dict[str, Any]:
    if path.exists() and path.read_text().strip():
        st = json.loads(path.read_text())
    else:
        st = {}
    st.setdefault("version", 1)
    st.setdefault("storms", {})
    st.setdefault("price_cache", {})
    st.setdefault("last_run", None)
    return st


def save_state(st: dict[str, Any], path: Path = STATE_PATH) -> None:
    path.write_text(json.dumps(st, indent=1, sort_keys=True, ensure_ascii=False) + "\n")


def prune(st: dict[str, Any], today: date, now: datetime, cfg: Config) -> None:
    """Drop storms whose trip is over and expired price-cache entries."""
    stay = cfg.score.stay_days
    for rid in list(st["storms"]):
        if date.fromisoformat(st["storms"][rid]["arrival"]) + timedelta(days=stay) < today:
            del st["storms"][rid]
    ttl = timedelta(hours=cfg.pricing.cache_hours)
    for key in list(st["price_cache"]):
        if now - datetime.fromisoformat(st["price_cache"][key]["at"]) > ttl:
            del st["price_cache"][key]


def new_bluebird(st: dict[str, Any], ds: DateScore, cfg: Config) -> bool:
    """GO storm with >= alerts.bluebird_days bluebird days whose bluebird alert hasn't been sent yet.
    Call after update_storms (which tracks the storm); mark_alerted records the send."""
    n = cfg.alerts.bluebird_days
    if not n or ds.stage is None or len(ds.bluebird_days) < n:
        return False
    rec = st["storms"].get(ds.resort_id)
    return not (rec and rec.get("bluebird_alerted"))


def update_storms(
    st: dict[str, Any], bests: list[DateScore], now: datetime, cfg: Config
) -> list[tuple[DateScore, str]]:
    """Track each resort's storm; return [(score, reason)] for those that should alert now.

    A resort's best date within +-same_storm_days of the stored arrival is the same storm.
    Alert on: new storm, storm newly passing the gate, or score up >= realert_score_jump since the last alert.
    """
    al = cfg.alerts
    alerts: list[tuple[DateScore, str]] = []
    stamp = now.isoformat(timespec="minutes")
    for ds in bests:
        rec = st["storms"].get(ds.resort_id)
        same = rec is not None and abs((date.fromisoformat(rec["arrival"]) - ds.arrival).days) <= al.same_storm_days

        if ds.stage is None:
            if same:  # storm still tracked but faded below thresholds: record evolution only
                rec["history"].append({"at": stamp, "arrival": ds.arrival.isoformat(), "stage": None, "score": ds.score})
                rec["history"] = rec["history"][-HISTORY_MAX:]
            continue

        if not same:
            rec = {
                "first_seen": stamp,
                "arrival": ds.arrival.isoformat(),
                "alerted_stage": None,
                "alerted_score": 0.0,
                "alerted_at": None,
                "history": [],
            }
            st["storms"][ds.resort_id] = rec
            reason = "new"
        elif rec["alerted_stage"] is None:
            reason = "new"
        elif rec["alerted_score"] and ds.score >= rec["alerted_score"] * (1 + al.realert_score_jump):
            reason = f"score {rec['alerted_score']:.0f}→{ds.score:.0f}"
        elif new_bluebird(st, ds, cfg):  # already alerted, but the bluebird days only showed up now
            reason = f"{len(ds.bluebird_days)} bluebird days"
        else:
            reason = ""

        rec["arrival"] = ds.arrival.isoformat()
        rec["history"].append({"at": stamp, "arrival": ds.arrival.isoformat(), "stage": ds.stage, "score": ds.score})
        rec["history"] = rec["history"][-HISTORY_MAX:]
        if reason:
            alerts.append((ds, reason))
    return alerts


def mark_alerted(st: dict[str, Any], alerts: list[tuple[DateScore, str]], now: datetime, cfg: Config) -> None:
    for ds, _ in alerts:
        rec = st["storms"][ds.resort_id]
        if new_bluebird(st, ds, cfg):
            rec["bluebird_alerted"] = True
        rec["alerted_stage"] = ds.stage
        rec["alerted_score"] = ds.score
        rec["alerted_at"] = now.isoformat(timespec="minutes")


def score_trend(st: dict[str, Any], resort_id: str, n: int = 4) -> list[float]:
    """The tracked storm's score over the last n runs (oldest first), including the current one."""
    rec = st["storms"].get(resort_id)
    return [h["score"] for h in rec["history"][-n:]] if rec else []
