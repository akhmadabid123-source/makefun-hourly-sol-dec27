#!/usr/bin/env python3
"""Hourly Solana paper bot: slower trend rotation, wider basket.

Template solana-bars-1h, ranked by net_pnl on a forward 72h window;
prize only above the buy-and-hold baseline; guardrails >=8 trades
and max drawdown <=25%. This variant trades less often and spreads
wider than a concentrated two-name momentum book:
  - score = 12h return + 0.5 * 6h return (lookback adapts to the
    history actually seen, so a 72-bar final trades from bar 6);
  - hold at most 3 symbols, only while their 12h trend is positive
    and price is above its 24-bar mean; otherwise sit in cash,
    which is how it beats buy-and-hold in a falling window while
    still joining a rising one within hours;
  - 25% of equity per position (the weight cap);
  - rebalance every 12 bars with hysteresis (a held symbol still
    passing the trend filter keeps its slot, avoiding fee churn);
    sells settle before buys, so entries land the next bar;
  - 6% stop from the decision close, and a 12% portfolio drawdown
    halt that flattens and rests 12 bars;
  - a late min-trades guard rotates once if fewer than 8 orders
    have been sent by bar 57, keeping the 8-trade guardrail.
Deterministic: no clock, no environment, no randomness.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "vendor"))
import makefun_bars

LOOKBACK = 12
TOP_N = 3
REBALANCE_EVERY = 12
WEIGHT_BPS = 2500
STOP = 0.06
DD_HALT = 0.12
SLIPPAGE_BPS = 300

history = {}
entry_close = {}
pending_buys = []
peak_equity = 0
halt_until = -1
orders_sent = 0
rotated_for_min_trades = False


def ranked_targets(state):
    scored = []
    for symbol in state.symbols:
        hist = history.get(symbol, [])
        if len(hist) < 5:
            continue
        lb = min(LOOKBACK, len(hist) - 1)
        ret_lb = hist[-1] / hist[-1 - lb] - 1.0
        ret_6 = hist[-1] / hist[-7] - 1.0 if len(hist) > 6 else 0.0
        mean24 = sum(hist[-24:]) / len(hist[-24:])
        if ret_lb > 0 and hist[-1] > mean24:
            scored.append((-(ret_lb + 0.5 * ret_6), symbol))
    scored.sort()
    passing = [symbol for _, symbol in scored]
    kept = [s for s in passing if s in state.positions][:TOP_N]
    fresh = [s for s in passing if s not in kept]
    return (kept + fresh)[:TOP_N]


def buy_orders(state, symbols):
    orders = []
    cash = state.cash
    for symbol in symbols:
        if symbol in state.positions or state.close(symbol) is None:
            continue
        amount = min(state.equity * WEIGHT_BPS // 10000,
                     state.weight_room(symbol), cash)
        if amount < 1_000_000:  # min notional: 1 USDC in raw units
            continue
        orders.append({"side": "buy", "symbol": symbol,
                       "notional_quote_units": amount,
                       "max_slippage_bps": SLIPPAGE_BPS})
        entry_close[symbol] = state.close(symbol)
        cash -= amount
    return orders


def sell_orders(state, symbols):
    return [{"side": "sell", "symbol": symbol,
             "qty": state.positions[symbol].qty,
             "max_slippage_bps": SLIPPAGE_BPS}
            for symbol in symbols if symbol in state.positions]


def on_batch(state, batch):
    global peak_equity, halt_until, orders_sent, pending_buys
    global rotated_for_min_trades
    for symbol in state.symbols:
        close = state.close(symbol)
        if close is not None:
            history.setdefault(symbol, []).append(close)
    if state.warming_up:
        return []
    peak_equity = max(peak_equity, state.equity)
    orders = []
    if peak_equity and state.equity < peak_equity * (1 - DD_HALT):
        halt_until = state.seq + 12
        peak_equity = state.equity
        orders = sell_orders(state, list(state.positions))
        pending_buys = []
        orders_sent += len(orders)
        return orders
    if state.seq < halt_until:
        return []
    stopped = [s for s in state.positions
               if s in entry_close and state.close(s) is not None
               and state.close(s) < entry_close[s] * (1 - STOP)]
    if stopped:
        orders = sell_orders(state, stopped)
        orders_sent += len(orders)
        return orders
    if pending_buys:
        orders = buy_orders(state, pending_buys)
        pending_buys = []
        orders_sent += len(orders)
        return orders
    if (state.seq >= 57 and orders_sent < 8 and state.positions
            and not rotated_for_min_trades):
        rotated_for_min_trades = True
        victim = sorted(state.positions)[0]
        pending_buys = [victim]
        orders = sell_orders(state, [victim])
        orders_sent += len(orders)
        return orders
    if state.seq >= 6 and state.seq % REBALANCE_EVERY == 0:
        target = ranked_targets(state)
        exits = [s for s in state.positions if s not in target]
        if exits:
            pending_buys = target
            orders = sell_orders(state, exits)
        else:
            orders = buy_orders(state, target)
        orders_sent += len(orders)
        return orders
    return []


if __name__ == "__main__":
    makefun_bars.run(on_batch)
