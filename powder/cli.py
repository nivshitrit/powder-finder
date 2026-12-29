"""Entry point: python -m powder {run,forecast-only,backtest} [--dry-run]."""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from powder import chart, snowreport
from powder.config import ROOT, Config, Resort, load_config, load_resorts
from powder.flights import cheapest_for_resort, make_provider
from powder.forecast import fetch_all, fetch_past_snow, save_fixture
from powder.lodging import make_lodging, stays_for_resort
from powder.notify import Telegram, bluebird_message, format_messages
from powder.rank import Trip, build_trip, by_flight
from powder.score import STAGE_RANK, DateScore, best, score_resort
from powder.state import load_state, mark_alerted, new_bluebird, prune, save_state, score_trend, update_storms

log = logging.getLogger("powder")


def _now(cfg: Config) -> datetime:
    return datetime.now(ZoneInfo(cfg.group.timezone))


def compute_bests(
    resorts: list[Resort], cfg: Config, today: date
) -> tuple[list[DateScore], dict[str, list[DateScore]], dict, dict]:
    forecasts = fetch_all(resorts, cfg.forecast)
    reports = snowreport.fetch_all(resorts)
    try:
        past = fetch_past_snow(resorts, cfg.forecast)
    except Exception as exc:  # noqa: BLE001 — a catch-up extra, never fail the run over it
        log.warning("past snowfall unavailable, using resort reports as-is: %s", exc)
        past = {}
    for r in resorts:
        snowreport.catch_up(reports.get(r.id), past.get(r.id), today)
    all_scores = {r.id: score_resort(forecasts[r.id], r, today, cfg, reports.get(r.id)) for r in resorts}
    bests = [best(all_scores[r.id]) for r in resorts]
    return bests, all_scores, forecasts, reports


def format_table(bests: list[DateScore], resorts: list[Resort], cfg: Config) -> str:
    names = {r.id: r.name for r in resorts}
    models = cfg.forecast.deterministic_models
    short = {m: m.split("_")[0][:5] for m in models}
    head = (
        f"{'resort':<30} {'arrive':<10} {'lead':>4}  {'alert':<5} {'score':>5}  {'fresh':>5}  "
        + " ".join(f"{short[m]:>5}" for m in models)
        + f"  {'ens50':>5} {'p10-p90':>9}  {'summit':>6}"
        + f"  {'rain':>4} {'wind':>4} {'base':>5}"
        + f"  {'snowC':>5} {'sun':>3} {'wo':>2}"
    )
    lines = [head, "-" * len(head)]

    def f(v, w, nd=0):
        return f"{'—':>{w}}" if v is None else f"{v:>{w}.{nd}f}"

    for ds in sorted(bests, key=lambda s: (-STAGE_RANK[s.stage], -s.score)):
        spread = "—" if ds.ens_p10 is None else f"{ds.ens_p10:.0f}-{ds.ens_p90:.0f}"
        lines.append(
            f"{names[ds.resort_id][:30]:<30} {ds.arrival.strftime('%a %d %b'):<10} {ds.lead:>4}  "
            f"{'yes' if ds.stage else '':<5} {ds.score:>5.0f}  {ds.snow_cm:>5.0f}  "
            + " ".join(f(ds.det_cm.get(m), 5) for m in models)
            + f"  {f(ds.ens_median, 5)} {spread:>9}"
            + f"  {f(ds.summit_cm, 6)}  {ds.rain_days:>4} {ds.wind_days:>4} {f(ds.base_cm, 5)}{'r' if ds.base_src == 'resort' else ' '}"
            + f" {f(ds.snow_temp_c, 5)} {len(ds.bluebird_days):>3} {len(ds.whiteout_days):>2}"
        )
    return "\n".join(lines)


def _load(args: argparse.Namespace) -> tuple[Config, list[Resort]]:
    cfg, resorts = load_config(args.config), load_resorts(args.resorts)
    if getattr(args, "only", None):
        wanted = set(args.only.split(","))
        resorts = [r for r in resorts if r.id in wanted]
    if f := getattr(args, "lower_thresholds", None):
        # manual end-to-end testing: scale every snow threshold down, e.g. 0.1
        g = cfg.alerts.go
        g.cm, g.min_score = g.cm * f, g.min_score * f
        log.warning("thresholds scaled by %s for testing", f)
    if (b := getattr(args, "budget", None)) is not None:
        cfg.budget.max_eur_pp = b
    return cfg, resorts


def cmd_forecast_only(args: argparse.Namespace) -> int:
    cfg, resorts = _load(args)
    today = _now(cfg).date()
    bests, _, forecasts, _ = compute_bests(resorts, cfg, today)
    print(f"Powder Chaser — best arrival per resort, {today.isoformat()} +{cfg.alerts.go.lead_min}..+{cfg.alerts.go.lead_max} days (cm at mid-mountain)\n")
    print(format_table(bests, resorts, cfg))
    if args.save_fixtures:
        out = Path(args.save_fixtures)
        out.mkdir(parents=True, exist_ok=True)
        for rid, rf in forecasts.items():
            save_fixture(rf, out / f"{rid}-{today.isoformat()}.json")
        print(f"\nsaved {len(forecasts)} fixtures to {out}")
    return 0


def _price_and_build(
    triggered: list[DateScore],
    reasons: dict[str, str],
    resorts: dict[str, Resort],
    cfg: Config,
    st: dict,
    now: datetime,
    pricing: bool,
) -> list[Trip]:
    pc = cfg.pricing
    flight_p = make_provider(cfg) if pricing else None
    # stays only matter for the flight + stay sheet or a total-price budget; otherwise don't spend searches on them
    need_stays = cfg.rank.flight_stay_message or (cfg.budget.max_eur_pp is not None and cfg.budget.price == "total")
    lodging_p = make_lodging(cfg) if pricing and need_stays else None
    to_price = triggered[: pc.max_resorts_per_run]
    priced = {ds.resort_id for ds in to_price}

    trips = []
    for ds in triggered:
        r = resorts[ds.resort_id]
        flights, stays = [], []
        if ds.resort_id in priced and flight_p:
            flights = cheapest_for_resort(flight_p, r, ds.arrival, cfg, st["price_cache"], now)
        probe = build_trip(r, ds, flights, [], cfg)  # dates follow the chosen flight
        if ds.resort_id in priced and lodging_p:
            stays = stays_for_resort(lodging_p, r, probe.check_in, probe.check_out, cfg, st["price_cache"], now)
        if ds.resort_id in priced and (flight_p or lodging_p):
            log.info(
                "priced %s: %d flight offers (cheapest €%s/pp), %d stays (cheapest €%s/night)",
                r.id,
                len(flights),
                min((f.price_pp_eur for f in flights), default="—"),
                len(stays),
                min((s.price_per_night_eur for s in stays), default="—"),
            )
        trip = build_trip(r, ds, flights, stays, cfg, reason=reasons.get(ds.resort_id, ""))
        trip.searched = ds.resort_id in priced and flight_p is not None
        trip.trend = score_trend(st, ds.resort_id)
        trips.append(trip)
    return trips


def cmd_run(args: argparse.Namespace) -> int:
    cfg, resorts = _load(args)
    by_id = {r.id: r for r in resorts}
    now = _now(cfg)
    today = now.date()
    st = load_state()
    prune(st, today, now, cfg)

    # 1–3 forecast, score, gate
    bests, _, forecasts, reports = compute_bests(resorts, cfg, today)
    print(format_table(bests, resorts, cfg))
    triggered = sorted((b for b in bests if b.stage), key=lambda b: -b.score)
    alerts = update_storms(st, bests, now, cfg)
    if args.force:
        alerts = [(ds, "forced") for ds in triggered]
    st["last_run"] = now.isoformat(timespec="minutes")

    if not triggered:
        print("\nno storm passes the snow thresholds — done, no API spend")
    elif not alerts:
        print(f"\n{len(triggered)} resort(s) above threshold, nothing new since last alert — no message")
    else:
        # 4–6 flights, lodging, rank (only for triggered resorts, capped by pricing.max_resorts_per_run)
        reasons = {ds.resort_id: reason for ds, reason in alerts}
        trips = _price_and_build(triggered, reasons, by_id, cfg, st, now, pricing=not args.no_pricing)
        messages = format_messages(trips, cfg, dry_run=args.dry_run)
        if not cfg.rank.flight_stay_message:
            messages = messages[:1]
        # storms with >= alerts.bluebird_days bluebird days: their own tagged message, sent first and pinned
        bluebird = bluebird_message([t for t in by_flight(trips) if new_bluebird(st, t.ds, cfg)], cfg)
        # charts: every triggered (GO) resort, cheapest flight first, up to 4 panels per image
        pngs = chart.render_all(
            [
                (t.resort.display_name, t.ds, forecasts[t.resort.id], reports.get(t.resort.id))
                for t in by_flight(trips)
            ],
            cfg.score.stay_days,
            gust_kmh=cfg.score.gust_kmh,
        )

        # 7 notify — always keep a copy of what was (or would have been) sent
        out = ROOT / "out"
        out.mkdir(exist_ok=True)
        for old in out.glob("chart*.png"):
            old.unlink()
        for i, png in enumerate(pngs, 1):
            (out / f"chart-{i}.png").write_bytes(png)
        (out / "message.html").write_text("\n\n<hr>\n\n".join(([bluebird] if bluebird else []) + messages))
        if bluebird:
            print(f"\n——— bluebird alert ———\n{bluebird}")
        for i, msg in enumerate(messages, 1):
            print(f"\n——— message {i} ———\n{msg}")

        tg = None if args.dry_run else Telegram.from_env()
        if tg:
            if bluebird:
                ids = tg.send_message(bluebird)
                tg.pin(ids[0])
            tg.send_photos(pngs)
            for msg in messages:
                tg.send_message(msg)
            mark_alerted(st, alerts, now, cfg)
            print(f"\nsent Telegram alert ({len(messages)} messages) for {len(alerts)} resort(s)")
        else:
            why = "dry run" if args.dry_run else "TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID not set"
            print(f"\n[{why}] not sent — messages in out/message.html, charts in out/chart-*.png")
            if not args.dry_run:
                return 1  # a real run that can't notify should fail loudly in CI

    if args.dry_run or args.lower_thresholds:
        print("\n[dry run / test thresholds] state.json not written")
    else:
        save_state(st)
    return 0


def _cmd_backtest(args: argparse.Namespace) -> int:
    from powder.backtest import cmd_backtest

    return cmd_backtest(args)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="powder")
    p.add_argument("--config", default="config.yaml")
    p.add_argument("--resorts", default="resorts.yaml")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)

    def common(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--dry-run", action="store_true", help="never send Telegram or write state.json")
        sp.add_argument("--only", help="comma-separated resort ids")
        sp.add_argument("--lower-thresholds", type=float, metavar="F", help="scale snow thresholds by F (testing)")

    fo = sub.add_parser("forecast-only", help="print the storm table, no pricing, no Telegram")
    common(fo)
    fo.add_argument("--save-fixtures", metavar="DIR", help="dump parsed forecasts as JSON fixtures")
    fo.set_defaults(func=cmd_forecast_only)

    rn = sub.add_parser("run", help="full pipeline: forecast → score → gate → price → rank → Telegram")
    common(rn)
    rn.add_argument("--no-pricing", action="store_true", help="skip SerpApi/Duffel calls")
    rn.add_argument(
        "--budget", type=float, metavar="EUR", help="override budget.max_eur_pp (per person) for this run"
    )
    rn.add_argument("--force", action="store_true", help="alert every triggered resort, ignoring dedupe")
    rn.set_defaults(func=cmd_run)

    bt = sub.add_parser("backtest", help="replay past forecasts (Open-Meteo previous runs) against what fell")
    bt.add_argument("--start", default="2025-12-01")
    bt.add_argument("--end", default="2026-04-15")
    bt.add_argument("--only", help="comma-separated resort ids")
    bt.add_argument("--lead", type=int, nargs="*", help="issue leads (days) to evaluate, default 3..6")
    bt.add_argument("--go-cm", type=float, help="override alerts.go.cm")
    bt.add_argument("--truth-cm", type=float, help="what counts as a real big storm (default: same as GO cm)")
    bt.set_defaults(func=_cmd_backtest)

    args = p.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format="%(levelname)s %(message)s")
    if not args.verbose:
        logging.getLogger("httpx").setLevel(logging.WARNING)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
