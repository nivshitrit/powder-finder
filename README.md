# Powder Chaser

Storm-triggered snowboard trip finder, TLV → Europe. Once a day it checks forecasts for 24 resorts.
Only when a real storm is coming does it price flights and group lodging. It then sends the options to
Telegram as two lists:

1. **Sorted by flight price**: round trip, per person.
2. **Sorted by flight + stay**: flight plus the cheapest group rental found via Google Hotels, per person.

Snow decides which resorts appear. Price decides the order. A budget never hides a resort, but it can ping you:
set `budget.max_eur_pp` in `config.yaml` (per person, flight + stay by default; `null` = off) and `budget.mention`
(`@username` or numeric user id, or the `TELEGRAM_MENTION` secret). When any priced trip is at or under the budget,
the report opens with a 💰 line that tags you and lists those trips. Otherwise the report goes out as usual, with no tag.
`run --budget 600` overrides it for one run.

**Bluebird alert**: when a storm that passes GO has ≥ 3 bluebird days (`alerts.bluebird_days`, `0` = off), it gets
its own ☀️☀️☀️ message, sent before the charts. The message tags the same person as the budget ping and is pinned in
the chat, so it's still at the top if you haven't checked for days. It goes out once per storm. A storm that already
alerted and only later turns sunny alerts again at that point. Each day shows its fresh snow, e.g. `Sun 03 (32 cm fresh)`. Because the sun has to be confirmed by ICON (~7 days), 3 bluebird days usually
show up 3–4 days before arrival.

A resort alerts only when at least 2 of 3 deterministic models agree on ≥ 50 cm and the ensemble median is ≥ 20 cm,
3–8 days out. That's the only alert level: if it fires, book.

```
GitHub Actions cron (06:00 Israel, Nov–Apr)
  └─ python -m powder run
       forecast → score → gate → flights → lodging → sort by price → Telegram
  └─ state.json committed back (dedupe + storm history + 12 h price cache)
```

## Quick start

```bash
python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"
.venv/bin/python -m powder forecast-only                 # storm table for all resorts, no API keys needed
.venv/bin/python -m powder run --dry-run --no-pricing    # full pipeline, writes out/message.html + out/chart-*.png
.venv/bin/python -m powder run --dry-run --lower-thresholds 0.25   # force alerts to preview the message
.venv/bin/python -m powder backtest --start 2025-12-01 --end 2026-04-15
.venv/bin/pytest -q
```

`--only chamonix,st-anton` limits any command to some resorts. `-v` shows the HTTP calls.

## Setup (one time)

1. **Telegram**: ask @BotFather for `/newbot` and copy the token. Add the bot to the group chat and send a
   message. `https://api.telegram.org/bot<TOKEN>/getUpdates` then shows the `chat.id`. Group ids are negative.
2. **SerpApi** ([serpapi.com](https://serpapi.com)): the free plan currently gives 250 searches/month, and only
   successful searches count. Each priced resort costs about 3 searches: 2 date pairs for flights plus 1 for lodging.
   Up to `pricing.max_resorts_per_run` (5) alerting resorts are priced per alert, and results are cached for 12 h.
3. **Repo secrets**: `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `SERPAPI_KEY`. `DUFFEL_TOKEN` is optional,
   for `pricing.flights.provider: duffel`.
4. **End-to-end test**: Actions → *powder* → *Run workflow*, with `lower_thresholds = 0.2`. A Telegram
   message with the chart, prices and links should arrive. Runs with lowered thresholds never commit state.

## Files

| | |
|---|---|
| `resorts.yaml` | 24 resorts: coordinates, base/mid/summit elevation, airports with transfer time and cost, 6-day pass price. **Transfer costs and pass prices are estimates.** They are shown for information only and are not part of the sorting. |
| `config.yaml` | Everything the group might tune: group size, thresholds, penalties, pricing limits. **Group size (4) is a placeholder.** |
| `state.json` | Written by the workflow. Delete a resort's entry to make it alert again. |
| `powder/forecast.py` | Open-Meteo client. Three batched calls cover all resorts. Disk cache in `.cache/`. |
| `powder/score.py` | Window sums, penalties, the alert gate (`alerts.go`). |
| `powder/flights.py` · `lodging.py` | SerpApi / Duffel adapters, price cache, Airbnb / Booking / Google Flights deep links. |
| `powder/rank.py` · `notify.py` · `chart.py` | Trip prices and the two sort orders, Telegram messages, PNG chart. |
| `powder/backtest.py` | Replays the alert rule using Open-Meteo's previous-runs archive. |

## How scoring works

For arrival day D (first ski day) the window is **[D-3, D+5]**: the 3 days before you arrive plus 6 ski days.
All values are at **mid-mountain elevation**, so rain in the valley isn't mistaken for no snow.

- **fresh**: total snowfall in the window, per deterministic model and per ensemble member.
- **score**: weighted fresh snow (the 72 h before day 1 has weight 1.0, the last ski day 0.3) × rain factor × wind factor × base factor (×0.75 under 50 cm, ×1.1 at 150 cm or more) × snow quality × bluebird bonus.
  - rain day: ≥ 5 mm rain at mid, or ≥ 5 mm precipitation while the freezing level is more than 300 m above mid. It only counts once ≥ 10 cm has fallen earlier in the window: rain before the storm is harmless, rain on fresh powder ruins it.
  - snow quality: air temperature at mid while it snowed (weighted by hourly snowfall). ≤ −8 °C = dry powder ×1.1, above −2 °C = heavy, wet snow ×0.85.
  - bluebird day = powder day + clear skies: a ski day with ≥ 15 cm fresh (the 2 days before plus overnight, 00–09), < 2 cm falling 09–16, ≥ 60 % of daylight sunny in **both** ECMWF and ICON, and no wind hold. GFS sunshine is ignored: it forecasts ~90 % sun on days it also snows 30 cm. ICON reaches about 7 days, so bluebird days only show up within a week. +3 % each, at most +12 %.
  - whiteout day (reported only, no score change): a ski day with median model visibility 09–16 under 300 m (cloud sitting on the mountain), or a blizzard: ≥ 7 cm falling 09–16 with summit gusts above 50 km/h. Heavy snow in calm air doesn't count: storm days are often great in the trees. Shown as `🌫 whiteout Tue 08, Wed 09` in the alert, `WO` on the chart and the `wo` column in the table.
  - wind day: summit gusts > 70 km/h on a ski day, so lifts are likely closed.
  - thin base: projected snow depth at mid on day D < 50 cm. Projected = the resort-reported depth today (mean of top and bottom, from snow-forecast.com) + half of the forecast snowfall from today to D (fresh snow settles). If a resort has no report, it falls back to the model snow depth; models put it on their own grid, which is often lower than mid-mountain, so the code takes the most generous model. In the `forecast-only` table, a base ending in `r` came from the resort report.
- **alert** (`alerts.go` in the config): at least 2 models with ≥ 50 cm, ensemble median ≥ 40 % of that (20 cm), score ≥ 25, lead 3–8 days.
- A model or member counts for D only if it covers **[D-3, D+1]**. Days past its horizon count as 0.
  ICON only reaches about 7 days, so alerts at leads 6–8 effectively needs ECMWF and GFS to agree.

**Alert entry**: flight price, then snow + score + quality, the ensemble's chance of ≥ 50 cm with its likely
(p10–p90) range (🟢 ≥ 70 %, 🟡 ≥ 40 %, 🔴 below), ☀️ bluebird days, warnings, and the storm's
score over the last runs (📈 strengthening, ➡️ steady, 📉 fading). Lodging is only searched when
`rank.flight_stay_message` is on or a total-price budget is set.

**Dedupe**: each resort tracks one storm, and a best arrival date within ±3 days counts as the same storm. It
alerts on a new storm, when the score rises ≥ 25 %, or when it first reaches 3 bluebird days. If Telegram fails, the alert retries on the next run.

**Models** (all Open-Meteo, free, no key):
- Deterministic: `ecmwf_ifs` (HRES 9 km, 15 days), `icon_seamless` (~7 days), `gfs_seamless` (16 days).
- Ensembles: `ecmwf_ifs025` (51 members, 15 days) plus `gfs05` (31 members, 16 days), pooled. Used only as a sanity check on the deterministic models.

## Backtest

`backtest` rebuilds, for every issue day of a past season, the forecast that existed then
(`snowfall_previous_dayN`). It reports whether the alert fired before the storms that actually came. Caveats:

- Open-Meteo archives leads 1–7 only. Leads ≥ 7 can't be tested, and ICON's archive stops at about 5 days.
- No ensembles are archived, so the ensemble check isn't replayed.
- Truth is the models' own lead-0 snowfall, not station data.
- Rain, wind and base penalties aren't replayed.

Tuning on the 2025-26 season, all 24 resorts. A "big storm" means ≥ 60 cm actually fell in the window:

| Alert fires at (2 models forecast) | big storms caught 3 days ahead | alerts where < 60 cm fell |
|---|---|---|
| 40 cm | 69 % | 45 % |
| **50 cm (current)** | **54 %** | **29 %** |
| 60 cm | 34 % | 15 % |

The models underestimate the biggest dumps, so a 50 cm forecast is a better signal for 60 cm or more than a 60 cm forecast.
Catch rates fall quickly beyond 4 days out. To try other values without editing the config:

```bash
python -m powder backtest --go-cm 50 --truth-cm 60
```

## Open items

- Confirm the group size in `config.yaml`.
- **SerpApi flight price**: the docs don't say whether `price` is the total for all adults or per person.
  Run one search with `adults=1` and `adults=4` and set `pricing.flights.price_is_total`.
- **SerpApi hotels**: the `link` and `essential_info` "Sleeps N" fields aren't documented. The code falls back to a
  Google Travel search link and to no capacity filter when they're missing.
- **Cron timing**: it is fixed to IST (UTC+2). In late March and April (IDT) the runs fire at 07:00 / 19:00 Israel time.
- Telegram commands (`/status`, `/mute 3d`) are not built yet.
