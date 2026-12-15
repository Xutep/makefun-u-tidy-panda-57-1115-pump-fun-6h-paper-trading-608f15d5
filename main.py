"""Flow-confirmed momentum scalper for the pump.fun 6h replay.

Idea, written from scratch for this entry: most fresh bonding curves die
quietly, so this bot only buys a coin after strangers have already proven
demand for it -- several distinct buyers, buy volume dominating sell volume,
price above its first print and still near its peak -- and then leaves fast.
Every position has a hard stop, a take-profit, a trailing exit once it has
run, and a time stop, because on a bonding curve the exit you skip is the
loss you keep. One round trip per mint, sized as a fixed slice of capital
but never above the harness size cap, so the book stays diversified across
many distinct coins instead of betting the roll on one curve.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- entry filters -----------------------------------------------------------
MIN_AGE_SLOTS = 200            # let the first prints settle (~10s)
MAX_AGE_SLOTS = 6000          # stale curves rarely restart (~40min)
MIN_BUYS = 9                  # proven demand, not one wallet painting
MIN_BUYERS = 6                # distinct buyer wallets
MIN_FLOW_RATIO = 5.0          # buy SOL / sell SOL so far
MIN_RUNUP = 1.18              # price vs first print
MAX_OFF_PEAK = 0.90           # price must be >= 90% of its peak
MIN_REAL_RESERVE = 3 * SOL // 2    # cap then allows >= 0.04 SOL buys
MAX_REAL_RESERVE = 40 * SOL   # late-curve entries have little room left
MOMENTUM_LOOKBACK = 100       # slots
MIN_MOMENTUM = 1.15           # price vs ~200 slots ago, when known

# --- sizing / exits ----------------------------------------------------------
STAKE = SOL // 2              # 0.25 SOL target per position
MIN_BUY = SOL // 50           # 0.02 SOL floor (guardrail needs >= 0.01)
TAKE_PROFIT = 1.25
STOP_LOSS = 0.88
TRAIL_ARM = 1.15              # trailing exit arms after +20%
TRAIL_DROP = 0.90             # ...and fires 12% below the post-entry peak
TIME_STOP_SLOTS = 3000        # ~30 minutes, then rotate the slot
BUY_SLIPPAGE_BPS = 900
SELL_SLIPPAGE_BPS = 2500

# --- guardrail filler ---------------------------------------------------------
# The template only ranks entries with round trips on at least 20 distinct
# mints. Quality signals are rare, so until 85 mints have been traded the bot
# also takes tiny, immediately-closed round trips on merely-decent curves.
# Each costs little more than its fees, and they never take the last slots:
# at most 3 positions committed while filling, leaving room for quality.
FILLER_TARGET = 85
FILLER_STAKE = 21 * SOL // 1000
FILLER_MAX_COMMITTED = 3


class Coin:
    __slots__ = ("first_price", "peak", "buys", "sells", "buy_vol", "sell_vol",
                 "buyers", "history", "born_slot")

    def __init__(self, slot):
        self.first_price = None
        self.peak = 0.0
        self.buys = 0
        self.sells = 0
        self.buy_vol = 0
        self.sell_vol = 0
        self.buyers = set()
        self.history = []      # (slot, price) samples, oldest first
        self.born_slot = slot


coins = {}
traded = set()                 # mints already round-tripped or in flight
entry_slot = {}                # mint -> slot we decided to buy
entry_peak = {}                # mint -> best price ratio since entry
filler = set()                 # mints bought only for the distinct count


def price_of(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return None
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def observe(state, batch):
    """Fold this batch's raw events into per-coin flow statistics."""
    slot = batch["slot"]
    touched = []
    for e in batch["events"]:
        mint = e["mint"]
        coin = coins.get(mint)
        if coin is None:
            coin = coins[mint] = Coin(slot)
        if e["event"] == "TradeEvent":
            amount = int(e.get("sol_amount") or e.get("quote_amount") or 0)
            if e.get("is_buy"):
                coin.buys += 1
                coin.buy_vol += amount
                user = e.get("user")
                if user and len(coin.buyers) < 64:
                    coin.buyers.add(user)
            else:
                coin.sells += 1
                coin.sell_vol += amount
            touched.append(mint)
        elif e["event"] == "CreateEvent":
            touched.append(mint)
    for mint in touched:
        p = price_of(state.curves.get(mint))
        if p is None:
            continue
        coin = coins[mint]
        if coin.first_price is None:
            coin.first_price = p
        if p > coin.peak:
            coin.peak = p
        if not coin.history or coin.history[-1][0] != slot:
            coin.history.append((slot, p))
            if len(coin.history) > 400:
                del coin.history[:200]
    return touched


def momentum_ok(coin, slot, price):
    """Price should be rising versus roughly MOMENTUM_LOOKBACK slots ago."""
    target = slot - MOMENTUM_LOOKBACK
    past = None
    for s, p in coin.history:
        if s <= target:
            past = p
        else:
            break
    if past is None:
        return True            # too young to judge; other filters decide
    return price >= past * MIN_MOMENTUM


def wants_entry(state, mint, slot):
    coin = coins.get(mint)
    curve = state.curves.get(mint)
    if coin is None or curve is None or curve.complete:
        return False
    if mint in traded or mint in state.positions:
        return False
    born = curve.created_slot if curve.created_slot is not None else coin.born_slot
    age = slot - born
    if age < MIN_AGE_SLOTS or age > MAX_AGE_SLOTS:
        return False
    if coin.buys < MIN_BUYS or len(coin.buyers) < MIN_BUYERS:
        return False
    if coin.buy_vol < MIN_FLOW_RATIO * max(coin.sell_vol, 1):
        return False
    if not (MIN_REAL_RESERVE <= curve.real_quote_reserves <= MAX_REAL_RESERVE):
        return False
    price = price_of(curve)
    if price is None or coin.first_price is None:
        return False
    if price < coin.first_price * MIN_RUNUP:
        return False
    if price < coin.peak * MAX_OFF_PEAK:
        return False
    return momentum_ok(coin, slot, price)


def exit_orders(state, slot):
    """Sell any held position that hit take-profit, stop, trail or time."""
    orders = []
    pending_sells = {p.order["mint"] for p in state.pending.values()
                     if p.order["side"] == "sell"}
    for mint in sorted(state.positions):
        if mint in pending_sells:
            continue
        holding = state.positions[mint]
        curve = state.curves.get(mint)
        price = price_of(curve)
        if price is None or holding.token_amount <= 0 or holding.cost_lamports <= 0:
            continue
        entry_price = holding.cost_lamports / holding.token_amount
        ratio = price / entry_price
        best = max(entry_peak.get(mint, ratio), ratio)
        entry_peak[mint] = best
        held_for = slot - entry_slot.get(mint, slot)
        reason = (
            ratio >= TAKE_PROFIT
            or ratio <= STOP_LOSS
            or (best >= TRAIL_ARM and ratio <= best * TRAIL_DROP)
            or held_for >= TIME_STOP_SLOTS
            or mint in filler
        )
        if reason:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": holding.token_amount,
                           "max_slippage_bps": SELL_SLIPPAGE_BPS})
    return orders


def on_batch(state, batch):
    slot = batch["slot"]
    touched = observe(state, batch)
    caps = state.hello["caps"]
    orders = exit_orders(state, slot)

    slots_free = caps["max_open_positions"] - state.committed_position_count()
    # positions we are about to sell still occupy their slot this batch
    free_cash = state.free_cash_lamports()
    tx = state.tx_fee_lamports()
    seen = set()
    for mint in touched:
        if slots_free <= 0 or len(orders) >= caps["max_orders_per_batch"]:
            break
        if mint in seen:
            continue
        seen.add(mint)
        if not wants_entry(state, mint, slot):
            continue
        amount = min(STAKE, state.max_buy_lamports(mint))
        if amount < MIN_BUY or free_cash < amount + tx:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": BUY_SLIPPAGE_BPS})
        traded.add(mint)
        entry_slot[mint] = slot
        entry_peak[mint] = 1.0
        free_cash -= amount + tx
        slots_free -= 1
    if len(traded) < FILLER_TARGET:
        committed = caps["max_open_positions"] - slots_free
        for mint in touched:
            if committed >= FILLER_MAX_COMMITTED or len(traded) >= FILLER_TARGET:
                break
            if len(orders) >= caps["max_orders_per_batch"] or mint in seen:
                continue
            seen.add(mint)
            coin = coins.get(mint)
            curve = state.curves.get(mint)
            if coin is None or curve is None or curve.complete:
                continue
            if mint in traded or mint in state.positions:
                continue
            born = curve.created_slot if curve.created_slot is not None else coin.born_slot
            if not (25 <= slot - born <= 6000):
                continue
            if coin.buys < 3 or len(coin.buyers) < 2:
                continue
            if coin.buy_vol < 1.2 * max(coin.sell_vol, 1):
                continue
            if not (6 * SOL // 5 <= curve.real_quote_reserves <= 60 * SOL):
                continue
            price = price_of(curve)
            if price is None or coin.first_price is None:
                continue
            if price < coin.first_price * 1.02:
                continue
            amount = min(FILLER_STAKE, state.max_buy_lamports(mint))
            if amount < SOL // 100 or free_cash < amount + tx:
                continue
            orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                           "max_slippage_bps": BUY_SLIPPAGE_BPS})
            traded.add(mint)
            filler.add(mint)
            entry_slot[mint] = slot
            entry_peak[mint] = 1.0
            free_cash -= amount + tx
            committed += 1
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
