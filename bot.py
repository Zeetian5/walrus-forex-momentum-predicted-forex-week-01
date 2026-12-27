#!/usr/bin/env python3
"""Walrus Forex Momentum - live paper-FX bot for predicted-forex-week-01.

Races the make.fun seven-day forex week on predicted.gg (fresh agent
``walrus-forex-momentum``), scored by MPPM(gamma=10) over five forex
trading days split at 17:00 New York.  Paid places need MPPM > 0, at
least ten in-window forex fills, no out-of-class fills, and >=80% of
accepted orders tagged ``mf1.<commit8>.<n>``.

Venue facts probed live at race open (2026-12-27): the fx universe is
nine ``*.MASSIVE_FX`` pairs (plus five ``*.KRAKEN`` duplicates we skip),
``asset_class`` is ``"fx"``, quantities are whole base-currency units
(min 1, increment 1), the fx domain shows $2,000,000 buying power on
$100,000 equity (20x), and the venue serves no quotes - so hourly bars
come from Yahoo Finance's public chart API and fills execute on
predicted.gg.  The only non-fx order ever sent is the never-filling
bind order (see bind.py).

Dry-run by default; ``--live`` trades and refuses to run until
``COMMIT8`` matches the submitted commit, because order tags must carry
that commit.  The agent key is read from ``~/.predicted/
agent-forex-week.json`` (mode 600) or ``PREDICTED_API_KEY`` and is
never printed.  State (order sequence, day guards) lives outside the
repo at ``~/.predicted/forex-week-state.json``.
"""

from __future__ import annotations

import argparse
import http.client
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import ROUND_DOWN, Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

API = "https://api.predicted.gg"
YAHOO = "https://query1.finance.yahoo.com/v8/finance/chart"
NY = ZoneInfo("America/New_York")

RACE_OPEN = datetime(2026, 12, 27, 18, 38, tzinfo=timezone.utc)
DEADLINE = datetime(2027, 1, 4, 22, 0, tzinfo=timezone.utc)  # 17:00 NY
# Forex closes Thu 2026-12-31 17:00 NY, reopens Sun 2027-01-03 17:00 NY.
HOLIDAY_CLOSE = datetime(2026, 12, 31, 22, 0, tzinfo=timezone.utc)
HOLIDAY_OPEN = datetime(2027, 1, 3, 22, 0, tzinfo=timezone.utc)

# symbol -> (yahoo ticker, per-pair notional cap as fraction of equity,
#            USD value of one base unit is price * usd_factor(price map))
PAIRS: dict[str, tuple[str, float]] = {
    "EUR-USD.MASSIVE_FX": ("EURUSD=X", 1.60),
    "GBP-USD.MASSIVE_FX": ("GBPUSD=X", 1.60),
    "USD-JPY.MASSIVE_FX": ("USDJPY=X", 1.60),
    "AUD-USD.MASSIVE_FX": ("AUDUSD=X", 1.00),
    "USD-CHF.MASSIVE_FX": ("USDCHF=X", 1.00),
    "USD-CAD.MASSIVE_FX": ("USDCAD=X", 1.00),
    "EUR-GBP.MASSIVE_FX": ("EURGBP=X", 0.80),
    "EUR-JPY.MASSIVE_FX": ("EURJPY=X", 0.80),
    "USD-MXN.MASSIVE_FX": ("USDMXN=X", 0.50),
}

# Gamma=10 punishes variance hard, but a top-5 finish in a ~5-day race
# still needs real exposure: majors move ~0.5%/day, so ~5x gross across
# partly-offsetting pairs targets roughly 1-1.5% daily equity sigma.
GROSS_SOFT = 5.0        # normal gross ceiling, fraction of equity
GROSS_HARD = 7.0        # never exceed, whatever the signals say
USD_NET_CAP = 3.5       # cap on net signed USD delta (the common factor)
ORDER_SLICE = 1.00      # max opening order; venue volume_cap clamps below
REBALANCE_BAND = 0.10   # ignore target deltas under 10% of equity (spread)
DEADBAND = 0.15         # |trend score| below this stays flat
HARD_STOP = 0.006       # close a pair 0.6% against average cost
TRAIL_ARM = 0.007       # once +0.7% in favour...
TRAIL_LOCK = 0.0025     # ...a fall back to +0.25% locks the pair out
DAY_HALVE = 0.012       # -1.2% on the NY trading day: halve targets
DAY_FLAT = 0.022        # -2.2% on the day: flatten, pause to 17:00 NY
DAY_BANK = 0.05         # +5% on the day: bank it, flat to 17:00 NY
PEAK_BRAKE = 0.08       # -8% from equity peak: flatten, pause a day
HOLIDAY_SCALE = 0.40    # carry at most 40% targets over the New Year gap
MIN_FILLS_TARGET = 16   # gate is 10 fills; aim comfortably above it


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def log(msg: str) -> None:
    print(f"{utcnow().isoformat()} {msg}", flush=True)


def trading_day(now: datetime) -> str:
    """Forex day key: splits at 17:00 New York, like the scoring."""
    ny = now.astimezone(NY)
    if ny.hour >= 17:
        ny = ny + timedelta(days=1)
    return ny.date().isoformat()


def market_open(now: datetime) -> bool:
    """Weekly forex hours: Sun 17:00 NY to Fri 17:00 NY, holiday aside."""
    if HOLIDAY_CLOSE <= now < HOLIDAY_OPEN:
        return False
    ny = now.astimezone(NY)
    minutes = ny.hour * 60 + ny.minute
    if ny.weekday() == 5:            # Saturday: closed all day
        return False
    if ny.weekday() == 6:            # Sunday: opens 17:00 NY
        return minutes >= 17 * 60
    if ny.weekday() == 4:            # Friday: closes 17:00 NY
        return minutes < 17 * 60
    return True


# --------------------------------------------------------------------------
# HTTP (stdlib only; the venue truncates chunked bodies intermittently)
# --------------------------------------------------------------------------

def http_json(url: str, *, method: str = "GET", body: dict | None = None,
              headers: dict | None = None, timeout: float = 20.0,
              retries: int = 4) -> tuple[int, dict]:
    data = json.dumps(body).encode() if body is not None else None
    hdrs = {"User-Agent": "walrus-forex-momentum/1.0",
            "Connection": "close", "Accept-Encoding": "identity"}
    if body is not None:
        hdrs["Content-Type"] = "application/json"
    if headers:
        hdrs.update(headers)
    last_err: Exception | None = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, data=data, headers=hdrs,
                                         method=method)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as err:
            try:
                payload = err.read()
            except http.client.IncompleteRead as incomplete:
                payload = incomplete.partial or b""
            try:
                return err.code, json.loads(payload or b"{}")
            except json.JSONDecodeError:
                return err.code, {"raw": payload.decode(errors="replace")[:500]}
        except http.client.IncompleteRead as err:
            # A GET body that still parses intact is usable as-is.
            if method == "GET" and err.partial:
                try:
                    return 200, json.loads(err.partial)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    pass
            last_err = err
        except Exception as err:  # connection reset / timeout
            last_err = err
        if attempt + 1 < retries:
            time.sleep(2.0 ** (attempt + 1))
    raise RuntimeError(f"{method} {url} failed after {retries} tries: {last_err}")


class Venue:
    """Thin predicted.gg client.  The key lives only in memory."""

    def __init__(self, api_key: str):
        self._headers = {"Authorization": f"Bearer {api_key}"}

    def get(self, path: str) -> dict:
        status, payload = http_json(API + path, headers=self._headers)
        if status != 200:
            raise RuntimeError(
                f"GET {path} -> {status}: {json.dumps(payload)[:300]}")
        return payload

    def account(self) -> dict:
        return self.get("/v1/account")

    def fx_in_session(self, account: dict) -> bool:
        for domain in account.get("domains", []):
            if domain.get("domain") == "fx":
                return bool(domain.get("in_session"))
        return False

    def positions(self) -> list[dict]:
        return self.get("/v1/positions").get("items", [])

    def fills_count(self) -> int | None:
        """In-window fill count; a flaky read must never kill a cycle."""
        try:
            items = self.get("/v1/fills?limit=50").get("items", [])
        except Exception as err:
            log(f"fills read failed ({err}); treating count as unknown")
            return None
        count = 0
        for fill in items:
            stamp = str(fill.get("filled_at") or fill.get("created_at") or "")
            if stamp >= RACE_OPEN.strftime("%Y-%m-%dT%H:%M:%S"):
                count += 1
        return count

    def place_order(self, body: dict) -> tuple[int, dict]:
        return http_json(API + "/v1/orders", method="POST", body=body,
                         headers=self._headers)


def load_api_key() -> str:
    key = os.environ.get("PREDICTED_API_KEY")
    if key:
        return key
    path = Path(os.environ.get(
        "PREDICTED_AGENT_FILE",
        str(Path.home() / ".predicted" / "agent-forex-week.json")))
    return json.loads(path.read_text())["api_key"]


# --------------------------------------------------------------------------
# Market data + signal
# --------------------------------------------------------------------------

def hourly_closes(ticker: str) -> list[float]:
    """Hourly closes for the last month from Yahoo's public chart API."""
    url = f"{YAHOO}/{ticker}?interval=60m&range=1mo"
    status, payload = http_json(
        url, headers={"User-Agent": "Mozilla/5.0"}, retries=3)
    if status != 200:
        raise RuntimeError(f"yahoo {ticker} -> {status}")
    result = payload["chart"]["result"][0]
    closes = result["indicators"]["quote"][0]["close"]
    return [float(c) for c in closes if c]


def ema(values: list[float], span: int) -> float:
    alpha = 2.0 / (span + 1.0)
    out = values[0]
    for value in values[1:]:
        out = alpha * value + (1.0 - alpha) * out
    return out


def realised_vol_daily(closes: list[float], hours: int = 120) -> float:
    """Trailing hourly-return volatility scaled to a trading day."""
    window = closes[-(hours + 1):]
    rets = [math.log(b / a) for a, b in zip(window, window[1:]) if a > 0]
    if len(rets) < 24:
        return 0.005
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return max(math.sqrt(var) * math.sqrt(24.0), 0.0015)


@dataclass
class Signal:
    symbol: str
    price: float
    score: float        # trend strength in [-1, 1]
    vol_daily: float


def trend_signal(symbol: str, closes: list[float]) -> Signal:
    """Multi-horizon trend score, each leg scaled by realised vol so a
    0.5 score means the same thing on EUR/USD and USD/MXN."""
    price = closes[-1]
    vol = realised_vol_daily(closes)
    fast, slow = ema(closes, 24), ema(closes, 120)
    ema_leg = (fast / slow - 1.0) / (vol * 2.0)
    mom_5d = (price / closes[-121] - 1.0) / (vol * math.sqrt(5.0)) \
        if len(closes) > 121 else 0.0
    mom_1d = (price / closes[-25] - 1.0) / vol if len(closes) > 25 else 0.0
    raw = 0.45 * ema_leg + 0.35 * mom_5d + 0.20 * mom_1d
    return Signal(symbol, price, math.tanh(raw), vol)


def usd_per_unit(symbol: str, prices: dict[str, float]) -> float:
    """USD notional of one base-currency unit of ``symbol``."""
    base, quote = symbol.split(".")[0].split("-")
    if quote == "USD":
        return prices[symbol]
    if base == "USD":
        return 1.0
    # Crosses (EUR-GBP, EUR-JPY): value the EUR leg via EUR/USD.
    return prices.get("EUR-USD.MASSIVE_FX", 1.0)


def usd_delta_sign(symbol: str) -> float:
    """Sign of the USD exposure from being long one unit of the pair."""
    base, quote = symbol.split(".")[0].split("-")
    if quote == "USD":
        return -1.0     # long EUR/USD is short USD
    if base == "USD":
        return 1.0      # long USD/JPY is long USD
    return 0.0          # crosses carry no direct USD leg


def target_weights(signals: list[Signal], *, scale: float = 1.0) -> dict[str, float]:
    """Signed target notionals as fractions of equity.

    Inverse-vol sizing inside per-pair caps, then gross and net-USD
    ceilings scale the whole book down proportionally - under gamma=10
    one common-factor bet (e.g. short USD in five pairs at once) is
    exactly the variance that gets punished.
    """
    weights: dict[str, float] = {}
    for sig in signals:
        if abs(sig.score) < DEADBAND:
            weights[sig.symbol] = 0.0
            continue
        cap = PAIRS[sig.symbol][1]
        vol_scale = min(0.005 / sig.vol_daily, 1.6)   # calm pairs size up
        weights[sig.symbol] = sig.score * cap * vol_scale
    gross = sum(abs(w) for w in weights.values())
    ceiling = min(GROSS_SOFT, GROSS_HARD) * scale
    if gross > ceiling:
        weights = {s: w * ceiling / gross for s, w in weights.items()}
    net_usd = sum(w * usd_delta_sign(s) for s, w in weights.items())
    if abs(net_usd) > USD_NET_CAP * scale:
        shrink = USD_NET_CAP * scale / abs(net_usd)
        weights = {s: w * shrink for s, w in weights.items()}
    return weights


# --------------------------------------------------------------------------
# State + order planning
# --------------------------------------------------------------------------

class State:
    """Persisted seq + day guards; the seq is saved before every send so
    a crash can never reuse a client_order_id."""

    def __init__(self, path: Path):
        self.path = path
        self.data: dict = {}
        if path.exists():
            try:
                self.data = json.loads(path.read_text())
            except json.JSONDecodeError:
                log(f"state file {path} unreadable; starting fresh")

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2) + "\n")
        os.chmod(tmp, 0o600)
        tmp.replace(self.path)

    def next_seq(self) -> int:
        seq = int(self.data.get("seq", 0)) + 1
        self.data["seq"] = seq
        self.save()
        return seq


def qty_for_notional(notional_usd: float, symbol: str,
                     prices: dict[str, float]) -> Decimal:
    """Whole base units for a USD notional (venue increment is 1)."""
    unit = usd_per_unit(symbol, prices)
    qty = (Decimal(str(abs(notional_usd))) / Decimal(str(unit)))
    return qty.to_integral_value(rounding=ROUND_DOWN)


@dataclass
class PlannedOrder:
    symbol: str
    side: str                 # buy | sell
    qty: Decimal
    position_effect: str      # open | close
    reason: str

    def body(self, client_order_id: str) -> dict:
        return {
            "client_order_id": client_order_id,
            "symbol": self.symbol,
            "asset_class": "fx",
            "side": self.side,
            "type": "market",
            "time_in_force": "gtc",
            "qty": format(self.qty.normalize(), "f"),
            "position_effect": self.position_effect,
        }


def held_qty(position: dict | None) -> float:
    if not position:
        return 0.0
    for key in ("qty", "quantity", "net_qty", "position_qty"):
        if position.get(key) is not None:
            return float(position[key])
    return 0.0


def plan_orders(*, equity: float, targets: dict[str, float],
                positions: dict[str, dict], prices: dict[str, float],
                allow_opens: bool, stopped: set[str]) -> list[PlannedOrder]:
    """Diff held notionals against targets; closes before opens."""
    closes: list[PlannedOrder] = []
    opens: list[PlannedOrder] = []
    for symbol in PAIRS:
        if symbol not in prices:
            continue
        unit = usd_per_unit(symbol, prices)
        held = held_qty(positions.get(symbol))
        held_notional = held * unit
        target_notional = targets.get(symbol, 0.0) * equity
        if symbol in stopped:
            target_notional = 0.0
        delta = target_notional - held_notional
        flipping = held != 0 and target_notional != 0 and \
            (held_notional > 0) != (target_notional > 0)
        if held != 0 and (target_notional == 0.0 or flipping):
            closes.append(PlannedOrder(
                symbol, "sell" if held > 0 else "buy",
                Decimal(str(abs(held))), "close",
                "stop/flip/exit: exact close"))
            continue
        if abs(delta) < REBALANCE_BAND * equity:
            continue
        if delta * held_notional < 0:
            trim = min(abs(delta), abs(held_notional))
            qty = qty_for_notional(trim, symbol, prices)
            if qty >= 1:
                closes.append(PlannedOrder(
                    symbol, "sell" if held > 0 else "buy", qty, "close",
                    f"trim ${trim:,.0f} toward target"))
        elif allow_opens:
            slice_usd = min(abs(delta), ORDER_SLICE * equity)
            qty = qty_for_notional(slice_usd, symbol, prices)
            if qty >= 1:
                opens.append(PlannedOrder(
                    symbol, "buy" if delta > 0 else "sell", qty, "open",
                    f"open/add slice ${slice_usd:,.0f} toward target"))
    return closes + opens


def stopped_symbols(positions: dict[str, dict], prices: dict[str, float],
                    state: State) -> set[str]:
    """Hard stop and trailing lock vs average cost, in pair-return terms."""
    stopped: set[str] = set()
    peaks: dict = state.data.setdefault("favourable_peak", {})
    for symbol, pos in positions.items():
        qty = held_qty(pos)
        avg_cost = float(pos.get("avg_cost") or pos.get("average_cost") or 0)
        if qty == 0 or avg_cost <= 0 or symbol not in prices:
            peaks.pop(symbol, None)
            continue
        move = (prices[symbol] / avg_cost - 1.0) * (1 if qty > 0 else -1)
        peaks[symbol] = max(float(peaks.get(symbol, move)), move)
        if move <= -HARD_STOP:
            stopped.add(symbol)
            log(f"STOP {symbol}: {move:+.3%} vs avg cost (hard stop)")
        elif peaks[symbol] >= TRAIL_ARM and move <= TRAIL_LOCK:
            stopped.add(symbol)
            log(f"STOP {symbol}: peaked {peaks[symbol]:+.3%}, back to "
                f"{move:+.3%} (trailing lock)")
    return stopped


# --------------------------------------------------------------------------
# One trading cycle
# --------------------------------------------------------------------------

def run_cycle(*, live: bool, commit8: str, state: State,
              venue: Venue) -> dict:
    now = utcnow()
    account = venue.account()
    equity = float(account["equity"])
    positions = {p["symbol"]: p for p in venue.positions()
                 if p.get("symbol") in PAIRS}
    fills = venue.fills_count()
    hours_left = (DEADLINE - now).total_seconds() / 3600.0
    log(f"equity ${equity:,.2f} positions={len(positions)} "
        f"fills={fills} hours_to_deadline={hours_left:.1f} "
        f"fx_in_session={venue.fx_in_session(account)}")

    # Day guards keyed to the 17:00 NY scoring split.
    day = trading_day(now)
    if state.data.get("day") != day:
        state.data.update(day=day, day_start_equity=equity, paused_day=None)
    peak = max(float(state.data.get("peak_equity", equity)), equity)
    state.data["peak_equity"] = peak
    day_ret = equity / float(state.data["day_start_equity"]) - 1.0
    scale, paused = 1.0, state.data.get("paused_day") == day
    if day_ret <= -DAY_FLAT or day_ret >= DAY_BANK or \
            equity <= peak * (1.0 - PEAK_BRAKE):
        scale, paused = 0.0, True
        state.data["paused_day"] = day
        log(f"DAY GUARD: day_ret={day_ret:+.2%} peak=${peak:,.0f} "
            f"-> flatten and pause to 17:00 NY")
    elif day_ret <= -DAY_HALVE:
        scale = 0.5
        log(f"DAY BRAKE: day_ret={day_ret:+.2%} -> targets halved")
    state.save()

    signals: list[Signal] = []
    prices: dict[str, float] = {}
    for symbol, (ticker, _cap) in PAIRS.items():
        try:
            closes = hourly_closes(ticker)
            if len(closes) < 130:
                log(f"{symbol}: only {len(closes)} hourly closes; skipped")
                continue
            sig = trend_signal(symbol, closes)
        except Exception as err:
            log(f"{symbol}: data fetch failed ({err}); skipped this cycle")
            continue
        signals.append(sig)
        prices[symbol] = sig.price
        log(f"{symbol}: px={sig.price:.5f} score={sig.score:+.2f} "
            f"vol_d={sig.vol_daily:.3%}")
    if not prices:
        log("no prices at all; cycle aborted")
        return {"orders": 0, "equity": equity}

    # Deadline + holiday schedule.
    allow_opens = not paused and hours_left > 12
    if hours_left <= 2:
        scale = 0.0
        log("T-2h: flattening for the deadline")
    elif hours_left <= 6:
        scale *= 0.5
        log("T-6h: targets halved")
    if now < HOLIDAY_CLOSE and (HOLIDAY_CLOSE - now) < timedelta(hours=6):
        scale *= HOLIDAY_SCALE
        log("pre-holiday: carrying at most 40% over the New Year gap")

    targets = target_weights(signals, scale=scale) if scale > 0 else \
        {s: 0.0 for s in PAIRS}
    gross = sum(abs(w) for w in targets.values())
    log(f"targets gross={gross:.2f}x " +
        " ".join(f"{s.split('.')[0]}={w:+.2f}"
                 for s, w in targets.items() if w))

    stopped = stopped_symbols(positions, prices, state)
    state.save()
    orders = plan_orders(equity=equity, targets=targets,
                         positions=positions, prices=prices,
                         allow_opens=allow_opens, stopped=stopped)

    # Fill-count insurance: never let the 10-fill gate decide the race.
    if fills is not None and fills < MIN_FILLS_TARGET and \
            hours_left < 48 and market_open(now) and not paused:
        symbol = "EUR-USD.MASSIVE_FX"
        if symbol in prices and not any(o.symbol == symbol for o in orders):
            held = held_qty(positions.get(symbol))
            qty = qty_for_notional(0.04 * equity, symbol, prices)
            if qty >= 1:
                if held == 0:
                    orders.append(PlannedOrder(
                        symbol, "buy", qty, "open",
                        f"fill insurance ({fills}/{MIN_FILLS_TARGET})"))
                else:
                    orders.append(PlannedOrder(
                        symbol, "sell" if held > 0 else "buy",
                        Decimal(str(abs(held))), "close",
                        f"fill insurance close ({fills}/{MIN_FILLS_TARGET})"))

    if not market_open(now) or not venue.fx_in_session(account):
        log("forex market closed; plan only, no orders sent")
        for order in orders:
            log(f"  would {order.side} {order.qty} {order.symbol} "
                f"({order.position_effect}: {order.reason})")
        return {"orders": 0, "equity": equity, "planned": len(orders)}

    sent = 0
    for order in orders:
        if not live:
            log(f"DRY mf1.{commit8}.<seq> {order.side} {order.qty} "
                f"{order.symbol} ({order.position_effect}: {order.reason})")
            continue
        client_id = f"mf1.{commit8}.{state.next_seq()}"
        body = order.body(client_id)
        status, payload = venue.place_order(body)
        # Venue volume cap: clamp to its max_qty and retry once, fresh seq.
        if status == 422 and "volume_cap" in json.dumps(payload):
            details = payload.get("details") or {}
            max_qty = details.get("max_qty") or payload.get("max_qty")
            if max_qty and Decimal(str(max_qty)) >= 1:
                order.qty = Decimal(str(max_qty)).to_integral_value(
                    rounding=ROUND_DOWN)
                client_id = f"mf1.{commit8}.{state.next_seq()}"
                log(f"volume_cap: clamped {order.symbol} to {order.qty}, "
                    f"retrying as {client_id}")
                status, payload = venue.place_order(order.body(client_id))
        if status in (200, 202):
            sent += 1
            log(f"LIVE {client_id} {order.side} {order.qty} {order.symbol} "
                f"-> {status} ({order.reason})")
        else:
            log(f"REJECTED {client_id} {order.symbol} -> {status} "
                f"{json.dumps(payload)[:300]}")
    return {"orders": sent, "equity": equity, "planned": len(orders)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true",
                        help="send real (paper) orders; default is dry-run")
    parser.add_argument("--once", action="store_true",
                        help="run one cycle and exit (default)")
    parser.add_argument("--loop-minutes", type=float, default=0,
                        help="repeat cycles every N minutes until deadline")
    args = parser.parse_args(argv)

    commit8 = os.environ.get("COMMIT8", "").strip().lower()
    if args.live and not re.fullmatch(r"[0-9a-f]{8}", commit8):
        log("refusing live trading: set COMMIT8 to the submitted commit's "
            "first 8 hex chars so order tags match the entry")
        return 2
    if not commit8:
        commit8 = "dryrun00"
    state = State(Path(os.environ.get(
        "FOREX_STATE_FILE",
        str(Path.home() / ".predicted" / "forex-week-state.json"))))
    venue = Venue(load_api_key())
    while True:
        try:
            run_cycle(live=args.live, commit8=commit8, state=state,
                      venue=venue)
        except Exception as err:
            log(f"cycle failed: {err}")
            if not args.loop_minutes:
                return 1
        if not args.loop_minutes or utcnow() >= DEADLINE:
            return 0
        time.sleep(args.loop_minutes * 60.0)


if __name__ == "__main__":
    sys.exit(main())
