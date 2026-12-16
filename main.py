"""Mean-reversion bot for the solana-bars-1h replay (paper trading only).

Idea: hourly crypto bars over-react. A name that has fallen well below its
18-hour average, without being in a longer freefall, tends to snap back
toward that average within the 72-hour window; buy-and-hold instead sits
through the whole slide. This bot buys those dips and sells the snap-back.

Rules (all deterministic, no network, no clock, no randomness):
  - Keep the close history of every symbol (warm-up bars included).
  - Every 12 tradable bars, starting once 18 closes exist, score each
    symbol by how far its close sits below its 18-bar simple average.
    Candidates must be at least 0.4% below the average, no worse than
    -10% over the last 36 bars (trend filter: no catching a collapse),
    and not still falling hard over the last 3 bars (> -2.5%).
    The three deepest qualifying dips become targets at 22% of equity.
  - Hourly exits: sell when the close recovers to 0.5% above the 18-bar
    average (the reversion is done), when a position is down 6% from
    cost (the dip was a breakdown), or after holding 36 bars.
  - If no dip qualifies late in the window (bar 42 onward) and nothing
    is held, take a small 10% + 10% core in WETH and SOL so the entry
    still participates (and trades) instead of sitting in pure cash.
  - Orders only move a position when the gap to target exceeds 2% of
    equity (fees + slippage + pool impact make churn expensive), sells
    go before buys, and every order caps slippage at 250 bps.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SMA_BARS = 18            # average the price is expected to revert to
REBALANCE_EVERY = 12     # tradable bars between dip scans
TOP_K = 3                # deepest qualifying dips held at once
WEIGHT = 0.22            # per-symbol target weight (cap is 25%)
MIN_DIP = -0.004         # close at least 0.4% below the average
MAX_LONG_DROP = -0.10    # trend filter: 36-bar return no worse than -10%
MAX_RECENT_DROP = -0.025  # not still falling: 3-bar return above -2.5%
EXIT_ABOVE_SMA = 1.005   # sell once close is 0.5% above the average
STOP_FROM_COST = 0.94    # sell if worth <= 94% of cost
MAX_HOLD_BARS = 30       # time stop
# Revision: dev replay's late bounces mostly completed by bar 24;
# holding to 36 tied up capital in dead positions, so the time
# stop now frees it sooner for the next dip.
LATE_CORE = {"WETH": 0.10, "SOL": 0.10}
LATE_FROM_BAR = 42
CHURN_BAND = 0.02        # ignore target gaps smaller than 2% of equity
MAX_SLIPPAGE_BPS = 250

closes = {}        # symbol -> list of closes (floats, ratios only)
tradable = 0       # batches we were allowed to trade on
targets = {}       # symbol -> target weight of equity
held_since = {}    # symbol -> tradable bar count when first seen held


def sma(history, bars):
    window = history[-bars:]
    return sum(window) / len(window)


def pick_targets(symbols):
    """Deepest qualifying dips below the 18-bar average, trend-filtered."""
    dips = {}
    for symbol in symbols:
        history = closes.get(symbol, [])
        if len(history) < SMA_BARS:
            continue
        dip = history[-1] / sma(history, SMA_BARS) - 1.0
        long_ref = history[max(0, len(history) - 37)]
        long_return = history[-1] / long_ref - 1.0
        recent_return = history[-1] / history[-4] - 1.0
        if dip < MIN_DIP and long_return > MAX_LONG_DROP and recent_return > MAX_RECENT_DROP:
            dips[symbol] = dip
    ranked = sorted(dips, key=lambda s: (dips[s], s))
    return {symbol: WEIGHT for symbol in ranked[:TOP_K]}


def orders_toward_targets(state):
    """Sells first, then buys, moving positions toward target weights."""
    equity = state.equity
    if equity <= 0:
        return []
    min_notional = int(state.hello["fees"]["min_notional_quote_units"])
    max_orders = state.hello["caps"]["max_orders_per_bar"]
    orders = []
    cash = state.cash

    for symbol in sorted(state.positions):
        held = state.positions[symbol]
        value = state.value(symbol, held.qty)
        if value <= 0:
            continue
        target_value = int(targets.get(symbol, 0.0) * equity)
        if value - target_value <= CHURN_BAND * equity and target_value > 0:
            continue
        if target_value <= 0:
            qty = held.qty
        else:
            qty = held.qty * (value - target_value) // value
        if qty > 0:
            orders.append({"side": "sell", "symbol": symbol, "qty": qty,
                           "max_slippage_bps": MAX_SLIPPAGE_BPS})

    for symbol in sorted(targets):
        if len(orders) >= max_orders:
            break
        held = state.positions.get(symbol)
        value = state.value(symbol, held.qty) if held else 0
        gap = int(targets[symbol] * equity) - value
        if gap <= CHURN_BAND * equity:
            continue
        spend = min(gap, cash, state.weight_room(symbol))
        if spend < min_notional:
            continue
        orders.append({"side": "buy", "symbol": symbol,
                       "notional_quote_units": spend,
                       "max_slippage_bps": MAX_SLIPPAGE_BPS})
        cash -= spend
    return orders[:max_orders]


def on_batch(state, batch):
    global tradable, targets
    for bar in batch["bars"]:
        closes.setdefault(bar["symbol"], []).append(float(bar["c"]))
    if state.warming_up:
        return []

    symbols = [s["symbol"] for s in state.hello["symbols"]]

    for symbol in state.positions:
        held_since.setdefault(symbol, tradable)
    for symbol in list(held_since):
        if symbol not in state.positions:
            del held_since[symbol]

    # Hourly exits: reversion complete, breakdown stop, or time stop.
    for symbol, held in list(state.positions.items()):
        history = closes.get(symbol, [])
        value = state.value(symbol, held.qty)
        reverted = len(history) >= SMA_BARS and history[-1] >= EXIT_ABOVE_SMA * sma(history, SMA_BARS)
        broken = value > 0 and value <= STOP_FROM_COST * held.cost
        stale = tradable - held_since.get(symbol, tradable) >= MAX_HOLD_BARS
        if reverted or broken or stale:
            targets.pop(symbol, None)

    if tradable >= SMA_BARS - 1 and (tradable - (SMA_BARS - 1)) % REBALANCE_EVERY == 0:
        targets = pick_targets(symbols)
        if not targets and not state.positions and tradable >= LATE_FROM_BAR:
            targets = {s: w for s, w in LATE_CORE.items() if s in symbols}
    tradable += 1

    return orders_toward_targets(state)


if __name__ == "__main__":
    makefun_bars.run(on_batch)
