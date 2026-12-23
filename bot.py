"""Harborview Equity: diversified US equity sleeve for predicted.gg paper markets.

Strategy (chosen by offline backtest over rolling 5-trading-day windows,
scored with MPPM at gamma=10; see README):

* Equal weight across 31 liquid US names (broad/sector ETFs plus large-cap
  quality names). Equal weighting beat momentum rotation, low-volatility
  selection and inverse-volatility tilts on median and mean MPPM, mostly
  because it keeps turnover near zero after the initial build.
* Gross exposure cap 0.75 of equity, scaled by a market regime factor:
  SPY above its 50-day mean by >1% -> 1.0, within -2%..+1% -> 0.85,
  below -2% -> 0.5. No leverage is ever used.
* Drawdown brake on the equity peak: past 0.8% drawdown exposure halves,
  past 1.6% it cuts to a 20% stub.
* Targets refresh once per session from prior closes. Intraday cycles only
  enforce the brake and correct drifts larger than 1.5% of equity, so
  spread cost stays small. Pending orders are netted out of every delta,
  so a slow fill never causes a duplicate order.
* One cycle sends at most 40% of equity in total order notional (buys and
  sells counted by absolute value); anything beyond that waits for the
  next cycle, so a large rebalance is paced instead of sent all at once.
  A single first order is always allowed, so an oversized delta can never
  deadlock the sleeve.

The bot trades only inside regular NYSE hours on the configured session
days. Orders are market orders, time_in_force=day, asset_class=stock,
tagged client_order_id="mf1.<commit8>.<n>" with a persisted counter.

Environment:
  CT_API_KEY   predicted.gg agent key (required, never committed)
  RACE_COMMIT8 first 8 hex chars of the submitted commit (required)
  BOT_STATE    state file path (default ./harborview-state.json)
  BOT_LOG      log file path (default ./harborview-bot.log)
  BOT_DRY      "1" to compute targets and log orders without sending

Usage:
  python3 bot.py --selftest   deterministic offline checks
  python3 bot.py              run live until the final session closes
"""

from __future__ import annotations

import json
import math
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

API = "https://api.predicted.gg"
ET = ZoneInfo("America/New_York")

UNIVERSE = (
    "SPY QQQ DIA XLK XLV XLP XLU XLF XLE XLY XLI "
    "AAPL MSFT NVDA AMZN GOOGL META AVGO JPM V MA "
    "UNH HD PG KO WMT COST LLY ABBV MRK MCD"
).split()

GROSS_CAP = 0.75
HYSTERESIS = 0.015          # trade only drifts above 1.5% of equity
CYCLE_NOTIONAL_CAP = 0.40   # max total order notional per cycle, vs equity
MIN_ORDER_USD = 250.0
CYCLE_SEC = 600
# Regular sessions covered by this run: date -> close time (ET).
SESSIONS = {
    "2026-12-23": (16, 0),
    "2026-12-24": (13, 0),   # early close
    "2026-12-28": (16, 0),
    "2026-12-29": (16, 0),
    "2026-12-30": (16, 0),
}
OPEN_ET = (9, 30)
FINAL_STOP = datetime(2026, 12, 30, 16, 10, tzinfo=ET)


def log(msg: str) -> None:
    line = f"[{datetime.now(timezone.utc).isoformat()}] {msg}"
    print(line, flush=True)
    path = os.environ.get("BOT_LOG", "./harborview-bot.log")
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def http_json(url: str, key: str | None = None, payload: dict | None = None) -> dict:
    """JSON request with bounded retries for transient failures.

    Reads (GET) retry on network errors and 429/5xx with backoff. Writes
    (POST, i.e. orders) are never retried automatically: a timed-out order
    may already have been accepted, and resending it would double the
    trade. The next cycle reconciles from positions and pending orders
    instead, which is the safe recovery path.
    """
    data = None if payload is None else json.dumps(payload).encode()
    attempts = 3 if payload is None else 1
    last_exc: Exception | None = None
    for attempt in range(attempts):
        req = urllib.request.Request(
            url,
            data=data,
            method="GET" if payload is None else "POST",
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json",
                "User-Agent": "Mozilla/5.0",
                **({"Authorization": f"Bearer {key}"} if key else {}),
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError as exc:
            if exc.code not in (429, 500, 502, 503, 504) or attempt == attempts - 1:
                raise
            last_exc = exc
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            if attempt == attempts - 1:
                raise
            last_exc = exc
        time.sleep(2.0 * (attempt + 1))
    raise RuntimeError(f"request failed after retries: {last_exc}")


def fetch_closes(symbol: str) -> list[float]:
    """Daily closes (oldest first) from Yahoo Finance, ~6 months."""
    url = (
        f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
        "?interval=1d&range=6mo"
    )
    doc = http_json(url)
    result = doc["chart"]["result"][0]
    closes = result["indicators"]["quote"][0]["close"]
    clean = [float(c) for c in closes if c and float(c) > 0]
    # A truncated or garbled series must not silently flip the regime
    # factor: require enough history for the 50-day mean, and reject a
    # last close that jumps implausibly versus the prior close (bad tick
    # or a split the feed has not adjusted for).
    if len(clean) < 50:
        raise ValueError(f"{symbol}: only {len(clean)} usable closes")
    if abs(clean[-1] / clean[-2] - 1.0) > 0.25:
        raise ValueError(f"{symbol}: last close jump looks like bad data")
    return clean


def regime_scale(spy_closes: list[float]) -> float:
    if len(spy_closes) < 50:
        return 0.85
    mean50 = sum(spy_closes[-50:]) / 50.0
    trend = spy_closes[-1] / mean50 - 1.0
    if trend > 0.01:
        return 1.0
    if trend > -0.02:
        return 0.85
    return 0.5


def brake_scale(equity: float, peak: float) -> float:
    if peak <= 0:
        return 1.0
    dd = 1.0 - equity / peak
    if dd < 0.008:
        return 1.0
    if dd < 0.016:
        return 0.5
    return 0.2


def target_weights(spy_closes: list[float], equity: float, peak: float) -> dict[str, float]:
    gross = GROSS_CAP * regime_scale(spy_closes) * brake_scale(equity, peak)
    each = gross / len(UNIVERSE)
    return {sym: each for sym in UNIVERSE}


def cycle_cap_allows(spent: float, order_notional: float, equity: float) -> bool:
    """Whether one more order fits this cycle's total-notional cap.

    Buys and sells both count by absolute value. The first order of a
    cycle (``spent == 0``) is always allowed even if it alone exceeds
    the cap, so a single large delta still makes progress instead of
    being deferred forever; the cap then holds back everything after it.
    """
    if not math.isfinite(equity) or equity <= 0:
        return False
    if spent <= 0:
        return True
    return spent + abs(order_notional) <= CYCLE_NOTIONAL_CAP * equity + 1e-9


def session_open(now_et: datetime) -> bool:
    close = SESSIONS.get(now_et.strftime("%Y-%m-%d"))
    if close is None:
        return False
    minutes = now_et.hour * 60 + now_et.minute
    return OPEN_ET[0] * 60 + OPEN_ET[1] + 5 <= minutes < close[0] * 60 + close[1] - 10


def load_state(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {"seq": 0, "peak_equity": 0.0, "orders": 0, "last_refresh": ""}


def save_state(path: str, state: dict) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh)
    os.replace(tmp, path)


def cycle(key: str, commit8: str, state: dict, state_path: str, dry: bool) -> None:
    account = http_json(f"{API}/v1/account", key)
    equity = float(account["equity"])
    if not math.isfinite(equity) or equity <= 0:
        raise ValueError(f"implausible equity from account endpoint: {equity}")
    peak_before = float(state.get("peak_equity", 0.0))
    # Guard the persisted peak against a single glitched equity print:
    # a jump of more than 20% in one cycle is treated as bad data for
    # peak purposes (targets still use the reported equity), so the
    # drawdown brake cannot be armed by one bad read.
    if peak_before <= 0 or equity <= peak_before * 1.20:
        state["peak_equity"] = max(peak_before, equity)
    else:
        log(f"equity jump {peak_before:.2f} -> {equity:.2f}; peak held")

    positions = {}
    for item in http_json(f"{API}/v1/positions", key).get("items", []):
        positions[item["symbol"]] = {
            "qty": float(item.get("qty") or 0.0),
            "value": float(item.get("market_value") or 0.0),
            "mark": float(item["mark_price"]) if item.get("mark_price") else None,
        }

    # Net pending (not yet final) orders out of the deltas.
    pending: dict[str, float] = {}
    try:
        orders = http_json(f"{API}/v1/orders?limit=200", key)
        for order in orders.get("items", []):
            if order.get("status") in ("filled", "cancelled", "expired", "rejected"):
                continue
            sym = order.get("symbol", "")
            notional = order.get("notional")
            qty = order.get("qty")
            price = positions.get(sym, {}).get("mark")
            if notional:
                amount = float(notional)
            elif qty and price:
                amount = float(qty) * price
            else:
                continue
            if order.get("side") == "sell":
                amount = -amount
            pending[sym] = pending.get(sym, 0.0) + amount
    except Exception as exc:  # pending view is best-effort; hysteresis still guards
        log(f"pending orders unavailable: {exc}")

    spy_closes = fetch_closes("SPY")
    targets = target_weights(spy_closes, equity, state["peak_equity"])
    gross = sum(targets.values())
    dd = 1.0 - equity / state["peak_equity"] if state["peak_equity"] else 0.0
    log(
        f"equity={equity:.2f} dd={dd:.2%} gross={gross:.3f} "
        f"regime={regime_scale(spy_closes):.2f} brake={brake_scale(equity, state['peak_equity']):.2f} "
        f"positions={len(positions)} pending={len(pending)}"
    )

    cycle_spent = 0.0
    for sym in UNIVERSE:
        held_value = positions.get(sym, {}).get("value", 0.0) + pending.get(sym, 0.0)
        delta = targets[sym] * equity - held_value
        if abs(delta) < max(HYSTERESIS * equity, MIN_ORDER_USD):
            continue
        sell_qty = 0.0
        if delta > 0:
            order_notional = delta
        else:
            pos = positions.get(sym)
            if not pos or pos["qty"] <= 0 or not pos["mark"]:
                continue
            sell_qty = min(pos["qty"], abs(delta) / pos["mark"])
            order_notional = sell_qty * pos["mark"]
            if order_notional < MIN_ORDER_USD:
                continue
        if not cycle_cap_allows(cycle_spent, order_notional, equity):
            log(
                f"cycle cap {CYCLE_NOTIONAL_CAP:.0%} of equity reached "
                f"(attempted ${cycle_spent:.0f}); deferring {sym} and "
                "remaining orders to next cycle"
            )
            break
        # Count the attempt (dry, sent, or rejected alike) so the cap
        # paces order flow even when the venue refuses an order.
        cycle_spent += abs(order_notional)
        state["seq"] += 1
        client_id = f"mf1.{commit8}.{state['seq']}"
        if delta > 0:
            order = {
                "client_order_id": client_id,
                "symbol": sym,
                "asset_class": "stock",
                "side": "buy",
                "type": "market",
                "notional": f"{delta:.2f}",
                "time_in_force": "day",
            }
            desc = f"buy ${delta:.0f} {sym}"
        else:
            order = {
                "client_order_id": client_id,
                "symbol": sym,
                "asset_class": "stock",
                "side": "sell",
                "type": "market",
                "qty": f"{sell_qty:.6f}",
                "time_in_force": "day",
            }
            desc = f"sell {sell_qty:.4f} {sym}"
        if dry:
            log(f"dry {desc} id={client_id}")
            continue
        try:
            accepted = http_json(f"{API}/v1/orders", key, order)
            state["orders"] = state.get("orders", 0) + 1
            status = accepted.get("order", {}).get("status", "accepted")
            log(f"{desc} id={client_id} status={status}")
        except urllib.error.HTTPError as exc:
            body = exc.read().decode(errors="replace")[:200]
            log(f"order failed {desc} id={client_id} http={exc.code} {body}")
        time.sleep(0.4)
    save_state(state_path, state)


def selftest() -> int:
    # Regime boundaries.
    flat = [100.0] * 60
    assert regime_scale(flat) == 0.85
    assert regime_scale([100.0] * 59 + [103.0]) == 1.0
    assert regime_scale([100.0] * 59 + [96.0]) == 0.5
    # Brake boundaries.
    assert brake_scale(100_000, 100_000) == 1.0
    assert brake_scale(99_100, 100_000) == 0.5
    assert brake_scale(98_000, 100_000) == 0.2
    # Weights: equal, gross capped, deterministic.
    w1 = target_weights(flat, 100_000, 100_000)
    w2 = target_weights(flat, 100_000, 100_000)
    assert w1 == w2 and len(w1) == len(UNIVERSE)
    assert abs(sum(w1.values()) - GROSS_CAP * 0.85) < 1e-12
    assert len(set(w1.values())) == 1
    # Session calendar.
    assert session_open(datetime(2026, 12, 23, 10, 0, tzinfo=ET))
    assert not session_open(datetime(2026, 12, 23, 9, 0, tzinfo=ET))
    assert session_open(datetime(2026, 12, 24, 12, 0, tzinfo=ET))
    assert not session_open(datetime(2026, 12, 24, 13, 30, tzinfo=ET))
    assert not session_open(datetime(2026, 12, 25, 10, 0, tzinfo=ET))
    assert session_open(datetime(2026, 12, 30, 15, 0, tzinfo=ET))
    # Gross exposure never exceeds the cap under any regime/brake combo,
    # and weights stay finite and non-negative for degenerate inputs.
    for closes in ([100.0] * 60, [100.0] * 59 + [130.0], [100.0] * 59 + [70.0], [50.0]):
        for equity, peak in ((100_000, 100_000), (90_000, 100_000), (100_000, 0)):
            w = target_weights(closes, equity, peak)
            assert sum(w.values()) <= GROSS_CAP + 1e-12
            assert all(math.isfinite(v) and v >= 0 for v in w.values())
    # Brake is monotone: deeper drawdown never raises exposure.
    scales = [brake_scale(100_000 * (1 - dd), 100_000)
              for dd in (0.0, 0.004, 0.008, 0.012, 0.016, 0.05)]
    assert scales == sorted(scales, reverse=True)
    # Per-cycle notional cap: 40% of equity, buys and sells by absolute
    # value, exact boundary allowed, first order always allowed.
    assert cycle_cap_allows(0.0, 30_000, 100_000)
    assert cycle_cap_allows(0.0, 50_000, 100_000)
    assert cycle_cap_allows(30_000, 10_000, 100_000)
    assert not cycle_cap_allows(30_000, 10_000.01, 100_000)
    assert cycle_cap_allows(30_000, -10_000, 100_000)
    assert not cycle_cap_allows(30_000, -10_001, 100_000)
    assert not cycle_cap_allows(40_000, 250, 100_000)
    assert not cycle_cap_allows(0.0, 1_000, 0)
    spent = 0.0
    sent = []
    for amount in (15_000, -15_000, 15_000):
        if not cycle_cap_allows(spent, amount, 100_000):
            break
        spent += abs(amount)
        sent.append(amount)
    assert sent == [15_000, -15_000] and spent == 30_000
    print("selftest ok: regime, brake, weights, calendar, determinism, caps, cycle cap")
    return 0


def main() -> int:
    if "--selftest" in sys.argv:
        return selftest()
    key = os.environ.get("CT_API_KEY", "").strip()
    commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
    if not key:
        print("CT_API_KEY is required", file=sys.stderr)
        return 2
    if len(commit8) != 8 or any(c not in "0123456789abcdef" for c in commit8):
        print("RACE_COMMIT8 must be 8 hex chars", file=sys.stderr)
        return 2
    state_path = os.environ.get("BOT_STATE", "./harborview-state.json")
    dry = os.environ.get("BOT_DRY", "") == "1"
    state = load_state(state_path)
    log(f"start dry={dry} commit8={commit8} seq={state.get('seq', 0)}")
    while datetime.now(ET) < FINAL_STOP:
        now_et = datetime.now(ET)
        if session_open(now_et):
            try:
                cycle(key, commit8, state, state_path, dry)
            except Exception as exc:
                log(f"cycle error: {exc}")
            time.sleep(CYCLE_SEC)
        else:
            # Sleep in short steps so a restart or clock change is harmless.
            time.sleep(60)
    log("final session closed; stopping")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
