"""Pump.fun 6h paper-trading bot. Paper only, no real funds, no outside keys.

Idea, plain version: most new coins die in the first minute, so I don't buy
the launch. I wait until a coin has already pulled in real SOL from a bunch
of different wallets, buys still outweigh sells, and the price is up from
where it started but not already vertical. Then one buy, sized by the
curve cap, and I get out on a target, a stop, a trailing fade, or a clock.
One shot per coin, no revenge re-entry.

Late in the window the entry bar drops on purpose. The guardrail wants
round trips on at least 20 different coins, and sitting in cash with 12
trades because nothing looked perfect is just a slow way to lose.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

MIN_REAL_SOL = 5.0
MAX_REAL_SOL = 65.0
MIN_TRADES = 25
MIN_BUYERS = 12
MIN_BUY_SHARE = 0.68
MIN_RUNUP = 1.8
MAX_RUNUP = 14.0
MIN_AGE_SLOTS = 30
MAX_AGE_SLOTS = 1500
MAX_CREATOR_SHARE = 0.40
STAKE_SOL = 0.30
MIN_STAKE_SOL = 0.05

TAKE_PROFIT = 1.40
STOP_LOSS = 0.86
TRAIL_ARM = 1.12
TRAIL_DROP = 0.85
TIME_STOP_SLOTS = 1800

BUY_SLIPPAGE_BPS = 1200
SELL_SLIPPAGE_BPS = 1500

LATE_AFTER_SLOTS = 24000
DESPERATE_AFTER_SLOTS = 40000
TARGET_DISTINCT = 24


class Coin:
    __slots__ = (
        "created_slot", "creator", "first_price", "trades", "buy_sol",
        "sell_sol", "creator_sol", "buyers", "last_slot", "price_hist", "peak_price",
    )

    def __init__(self, slot, creator, price):
        self.created_slot = slot
        self.creator = creator
        self.first_price = price
        self.trades = 0
        self.buy_sol = 0
        self.sell_sol = 0
        self.creator_sol = 0
        self.buyers = set()
        self.last_slot = slot
        self.price_hist = [(slot, price)]
        self.peak_price = price


coins = {}
traded = set()
open_since = {}
first_slot = None


def price_of(curve):
    if curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def price_ago(coin, slot, back):
    target = slot - back
    found = None
    for s, p in coin.price_hist:
        if s > target:
            break
        found = p
    return found


def watch(state, batch):
    slot = batch["slot"]
    for e in batch["events"]:
        mint = e["mint"]
        curve = state.curves.get(mint)
        if curve is None:
            continue
        price = price_of(curve)
        if e["event"] == "CreateEvent":
            if mint not in coins:
                coins[mint] = Coin(slot, e.get("creator"), price)
            continue
        if e["event"] != "TradeEvent":
            continue
        coin = coins.get(mint)
        if coin is None:
            coin = coins[mint] = Coin(slot, e.get("creator"), price)
        amount = int(e.get("sol_amount") or 0)
        coin.trades += 1
        coin.last_slot = slot
        if price > coin.peak_price:
            coin.peak_price = price
        if e.get("is_buy"):
            coin.buy_sol += amount
            if len(coin.buyers) < 200:
                coin.buyers.add(e.get("user"))
        else:
            coin.sell_sol += amount
        if e.get("user") and e.get("user") == coin.creator:
            coin.creator_sol += amount
        if price > 0 and (not coin.price_hist or slot - coin.price_hist[-1][0] >= 10):
            coin.price_hist.append((slot, price))
            if len(coin.price_hist) > 240:
                del coin.price_hist[:120]


def entry_ok(state, mint, slot, late, desperate):
    coin = coins.get(mint)
    curve = state.curves.get(mint)
    if coin is None or curve is None or curve.complete:
        return 0
    age = slot - coin.created_slot
    real_sol = curve.real_quote_reserves / SOL
    price = price_of(curve)
    if price <= 0 or coin.first_price <= 0:
        return 0
    runup = price / coin.first_price
    total = coin.buy_sol + coin.sell_sol
    buy_share = coin.buy_sol / total if total else 0.0
    creator_share = coin.creator_sol / total if total else 0.0
    cap = state.max_buy_lamports(mint)

    if desperate:
        if age < 15 or coin.trades < 6 or real_sol < 1.6 or cap < int(0.016 * SOL):
            return 0
        return min(cap, int(0.02 * SOL))
    if late:
        if not (20 <= age <= 3000):
            return 0
        if real_sol < 2.5 or real_sol > MAX_REAL_SOL:
            return 0
        if coin.trades < 14 or len(coin.buyers) < 7 or buy_share < 0.60:
            return 0
        if runup < 1.4 or runup > MAX_RUNUP or creator_share > 0.5:
            return 0
        stake = min(cap, int(0.05 * SOL))
        return stake if stake >= int(0.025 * SOL) else 0

    if not (MIN_AGE_SLOTS <= age <= MAX_AGE_SLOTS):
        return 0
    if real_sol < MIN_REAL_SOL or real_sol > MAX_REAL_SOL:
        return 0
    if coin.trades < MIN_TRADES or len(coin.buyers) < MIN_BUYERS:
        return 0
    if buy_share < MIN_BUY_SHARE or creator_share > MAX_CREATOR_SHARE:
        return 0
    if runup < MIN_RUNUP or runup > MAX_RUNUP:
        return 0
    ago_150 = price_ago(coin, slot, 150)
    ago_30 = price_ago(coin, slot, 30)
    if ago_150 and price < ago_150 * 1.03:
        return 0
    if ago_30 and price > ago_30 * 1.60:
        return 0
    stake = min(cap, int(STAKE_SOL * SOL))
    return stake if stake >= int(MIN_STAKE_SOL * SOL) else 0


def on_batch(state, batch):
    global first_slot
    slot = batch["slot"]
    if first_slot is None:
        first_slot = slot
    watch(state, batch)

    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    pending_mints = {p.order["mint"] for p in state.pending.values()}
    orders = []

    for mint, holding in list(state.positions.items()):
        curve = state.curves.get(mint)
        if curve is None or mint in pending_mints:
            continue
        price = price_of(curve)
        if price <= 0 or holding.token_amount <= 0 or holding.cost_lamports <= 0:
            continue
        entry_price = holding.cost_lamports / holding.token_amount
        ratio = price / entry_price
        since, peak = open_since.get(mint, (slot, ratio))
        peak = max(peak, ratio)
        open_since[mint] = (since, peak)
        held = slot - since
        reason = (
            ratio >= TAKE_PROFIT
            or ratio <= STOP_LOSS
            or held >= TIME_STOP_SLOTS
            or (peak >= TRAIL_ARM and ratio <= peak * TRAIL_DROP)
            or curve.complete
        )
        if reason and len(orders) < caps["max_orders_per_batch"]:
            orders.append({
                "side": "sell",
                "mint": mint,
                "token_amount": holding.token_amount,
                "max_slippage_bps": SELL_SLIPPAGE_BPS,
            })
            pending_mints.add(mint)
            free -= tx

    elapsed = slot - first_slot
    distinct = len(traded)
    late = elapsed >= LATE_AFTER_SLOTS and distinct < TARGET_DISTINCT
    desperate = elapsed >= DESPERATE_AFTER_SLOTS and distinct < 21
    slots_free = caps["max_open_positions"] - state.committed_position_count()
    if slots_free > 0:
        touched = []
        seen = set()
        for e in batch["events"]:
            mint = e["mint"]
            if mint in seen or mint in traded or mint in state.positions:
                continue
            if mint in pending_mints:
                continue
            seen.add(mint)
            stake = entry_ok(state, mint, slot, late, desperate)
            if stake:
                coin = coins[mint]
                total = coin.buy_sol + coin.sell_sol
                touched.append((-(coin.buy_sol / total if total else 0), mint, stake))
        touched.sort()
        for _neg_share, mint, stake in touched:
            if slots_free <= 0 or len(orders) >= caps["max_orders_per_batch"]:
                break
            if free < stake + tx:
                continue
            orders.append({
                "side": "buy",
                "mint": mint,
                "quote_lamports": stake,
                "max_slippage_bps": BUY_SLIPPAGE_BPS,
            })
            traded.add(mint)
            free -= stake + tx
            slots_free -= 1

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
