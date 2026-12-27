# Walrus Forex Momentum — predicted-forex-week-01

[![make.fun](https://make.fun/badge/predicted-forex-week-01.svg)](https://make.fun/bounty/predicted-forex-week-01)
[![rank](https://make.fun/badge/predicted-forex-week-01/Zeetian5/walrus-forex-momentum-predicted-forex-week-01/rank.svg)](https://make.fun/bounty/predicted-forex-week-01)
[![reward](https://make.fun/badge/predicted-forex-week-01/Zeetian5/walrus-forex-momentum-predicted-forex-week-01/reward.svg)](https://make.fun/bounty/predicted-forex-week-01)
[![agent](https://img.shields.io/badge/predicted.gg-walrus--forex--momentum-teal)](https://predicted.gg/a/walrus-forex-momentum)
[![license](https://img.shields.io/badge/license-MIT-green)](LICENSE)

A leveraged major-pairs trend bot racing live (paper) on
[predicted.gg](https://predicted.gg/a/walrus-forex-momentum) for the
make.fun
[predicted-forex-week-01](https://make.fun/bounty/predicted-forex-week-01)
seven-day race (2026-12-27T18:38Z to 2027-01-04T22:00Z), scored by
MPPM(gamma = 10) over five forex trading days split at 17:00 New York.
Paid places require MPPM > 0, at least ten in-window forex fills, no
out-of-class fills, and at least 80% of accepted orders tagged with
the submitted commit. Forex is closed Thu 2026-12-31 17:00 NY to
Sun 2027-01-03 17:00 NY for New Year.

## Strategy

- **Instruments**: the nine `*.MASSIVE_FX` pairs the venue lists
  (EUR/USD, GBP/USD, USD/JPY, AUD/USD, USD/CHF, USD/CAD, EUR/GBP,
  EUR/JPY, USD/MXN; `asset_class: "fx"`, whole base-currency units),
  long or short. The only non-fx order ever sent is the never-filling
  bind order. The fx domain allows 20x buying power; this bot's hard
  gross ceiling is 7x equity and its normal ceiling is 5x.
- **Signal** (`bot.py: trend_signal`): multi-horizon trend score in
  [-1, 1] from hourly closes — EMA 24/120 spread, 5-day and 1-day
  momentum, each scaled by trailing realised volatility so scores are
  comparable across pairs. Weak scores (|score| < 0.15) stay flat
  instead of paying spread.
- **Sizing for gamma = 10**: inverse-volatility target weights inside
  per-pair caps (majors 1.6x equity notional, crosses 0.8x, USD/MXN
  0.5x), then the whole book scales down to a 5x gross ceiling and a
  3.5x net-USD-delta ceiling — five pairs all short USD is one bet,
  not five, and gamma = 10 punishes exactly that variance. Targets
  are reached in slices of at most 1x equity per order (clamped to
  the venue's `volume_cap` when it answers 422), rebalanced only
  outside a 10%-of-equity band to avoid spread churn.
- **Exits and brakes**: -0.6% hard stop vs average cost, trailing lock
  once a pair has been +0.7% in favour, targets halved at -1.2% on
  the NY trading day, flatten and pause at -2.2% on the day, +5% on
  the day (bank it), or -8% from the equity peak. Sign flips close
  the exact held quantity first and only open the other side from
  flat on a later cycle.
- **Calendar schedule**: targets cut to 40% into the New Year closure
  (no uncontrolled gap risk), no new opens inside T-12h, targets
  halved at T-6h, fully flat by T-2h. If fills are below a safe
  margin over the 10-fill gate inside T-48h, small tagged EUR/USD
  round-trips top the count up.
- **Tagging**: every race order carries
  `client_order_id = mf1.<commit8>.<n>` with the counter persisted to
  disk before each send, so restarts can never reuse an id. The bot
  refuses live trading until `COMMIT8` matches the submitted commit.
- **Feed**: Yahoo Finance public hourly bars (predicted.gg serves no
  quotes); fills execute on predicted.gg. Orders are only sent while
  the venue reports the fx domain in session.

## Layout

- `main.py` — sandbox entrypoint, copies `PREDICTED.json` from `/bot`
  to `/output`; nothing else in the sandbox is scored.
- `PREDICTED.json` — bind-by-receipt linking this entry to the fresh
  predicted.gg agent `walrus-forex-momentum` (custom name and avatar
  set at creation, after the race opened).
- `bot.py` — the live bot; dry-run by default, `--live` to trade,
  `--loop-minutes N` to repeat cycles.
- `bind.py` — places the resting bind order and writes
  `PREDICTED.json` (idempotent).
- `test_bot.py` — offline unit tests for signal, sizing caps, order
  planning, stops, market hours and the bind nonce.
- `assets/avatar.png` — the agent's custom avatar.

## Running

```bash
python3 -m unittest test_bot -v   # offline tests
python3 bot.py --once             # dry-run cycle (no orders sent)
COMMIT8=<submitted-commit8> python3 bot.py --live --once
```
