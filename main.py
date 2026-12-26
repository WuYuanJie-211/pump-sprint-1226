"""Second-Wind Ladder: a deterministic pump.fun paper-trading bot.

Protocol agent-fun/replay/v2 via the vendored shim; standard library only;
no clock, no randomness, no network, no file writes.

Idea: most fresh pump.fun curves die, but the ones that print a real
vertical move often offer a second entry when the first wave of profit
taking cools price a little while buy flow still dominates. This bot
only probes coins that have already proven a strong run, are pulling
back moderately from their peak, and still show buy-side flow. It
builds each position as a ladder of capped chunks, banks fractions at
profit multiples, trails winners out, cuts losers fast, and throttles
new risk as equity drawdown grows. A smaller "fill lane" keeps enough
distinct coins round-tripped for the guardrail in quiet windows.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- entry filters -------------------------------------------------------
MIN_REAL_SOL = 15.0        # real reserve below this: orders are dust
MAX_REAL_SOL = 72.0        # near graduation the curve upside is thin
MAX_AGE_SLOTS = 1400       # breakouts must still be young
MIN_TRADES = 8
MOM_LONG = 0.65            # gain vs ~200 slots ago for a main probe
MOM_LONG_FILL = 0.65       # milder bar for the fill lane
MOM_SHORT_FLOOR = 0.15    # vs ~40 slots ago: not in free fall
PULLBACK_MIN = 0.08        # cooled at least this far off the peak
PULLBACK_MAX = 0.25        # but not a collapse
FLOW_RATIO_MIN = 0.58      # decayed buy share of flow
FLOW_RATIO_FILL = 0.62
FLOW_MIN_SOL = 0.8         # decayed flow must be real money
FILL_LANE_COINS = 30       # keep filling until this many coins traded

# --- sizing / risk -------------------------------------------------------
PROBE_SOL = 2.4           # main probe target, laddered in capped chunks
PROBE_FILL_SOL = 0.25
CAP_HEADROOM = 0.92        # stay under the 1%-of-real-reserve batch cap
ADD_GAP_SLOTS = 10          # minimum slots between ladder chunks
ADD_PRICE_BAND = 0.14      # adds only near the first entry price
MAX_ENTRIES_PER_MINT = 2
REENTRY_COOLDOWN = 800     # slots after a full exit before re-probing
DD_HALVE = 0.16            # drawdown from peak equity: halve probes
DD_STOP = 0.26             # drawdown: no new entries at all
LOCK_EQUITY_SOL = 13.0     # above this, probes halve to protect the lead

# --- exits ---------------------------------------------------------------
STOP_RATIO = 0.78          # value/cost at or below: cut everything
TRAIL_ARM = 1.20           # peak ratio that arms the trailing exit
TRAIL_GIVEBACK = 0.15      # exit if ratio falls this far under its peak
BANK_RUNGS = ((1.4, 0.40), (2.0, 0.40), (3.0, 0.50))  # (ratio, fraction)
FLOW_EXIT_RATIO = 0.38     # decayed buy share under this: flow has flipped
MAX_HOLD_SLOTS = 2000
STALE_SLOTS = 900          # no trades for this long: leave

BUY_SLIPPAGE_BPS = 2500
SELL_SLIPPAGE_BPS = 3000
FLOW_HALF_LIFE = 140.0     # slots


class Coin:
    """Per-mint memory: price samples, peak, decayed flow, entry state."""

    __slots__ = ("first_slot", "peak", "samples", "buy_flow", "sell_flow",
                 "flow_slot", "trades", "last_trade_slot", "entries",
                 "cooldown_until", "pos_since", "pos_peak_ratio",
                 "banked", "last_add_slot", "first_entry_price",
                 "target_lamports")

    def __init__(self, slot):
        self.first_slot = slot
        self.peak = 0.0
        self.samples = []          # (slot, price), thinned
        self.buy_flow = 0.0        # decayed SOL
        self.sell_flow = 0.0
        self.flow_slot = slot
        self.trades = 0
        self.last_trade_slot = slot
        self.entries = 0
        self.cooldown_until = -1
        self.pos_since = None      # slot the current position opened
        self.pos_peak_ratio = 0.0
        self.banked = 0            # banking rungs already taken
        self.last_add_slot = -10 ** 9
        self.first_entry_price = 0.0
        self.target_lamports = 0


coins = {}
traded_mints = set()
peak_equity = 0.0


def price_of(curve):
    if curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def decay(coin, slot):
    dt = slot - coin.flow_slot
    if dt > 0:
        factor = 0.5 ** (dt / FLOW_HALF_LIFE)
        coin.buy_flow *= factor
        coin.sell_flow *= factor
        coin.flow_slot = slot


def flow_ratio(coin):
    total = coin.buy_flow + coin.sell_flow
    if total <= 0:
        return 0.5
    return coin.buy_flow / total


def price_ago(coin, slot, back):
    """Latest sampled price at or before slot-back; None if too young."""
    target = slot - back
    found = None
    for s, p in coin.samples:
        if s > target:
            break
        found = p
    return found


def observe(state, batch):
    slot = batch["slot"]
    for e in batch["events"]:
        mint = e["mint"]
        coin = coins.get(mint)
        if coin is None:
            coin = coins[mint] = Coin(slot)
        curve = state.curves.get(mint)
        if curve is not None:
            p = price_of(curve)
            if p > 0:
                if p > coin.peak:
                    coin.peak = p
                if not coin.samples or slot - coin.samples[-1][0] >= 8:
                    coin.samples.append((slot, p))
                    if len(coin.samples) > 160:
                        del coin.samples[:40]
        if e["event"] == "TradeEvent":
            decay(coin, slot)
            amount = int(e.get("sol_amount") or e.get("quote_amount") or 0) / SOL
            if e.get("is_buy"):
                coin.buy_flow += amount
            else:
                coin.sell_flow += amount
            coin.trades += 1
            coin.last_trade_slot = slot


def position_ratio(state, mint):
    """Mark value over cost for a held mint (rough, fee-aware)."""
    holding = state.positions[mint]
    curve = state.curves.get(mint)
    if curve is None or holding.cost_lamports <= 0:
        return 1.0
    p = price_of(curve)
    impact = 1.0 - min(0.5, holding.token_amount / max(1, curve.virtual_token_reserves))
    return holding.token_amount * p * impact * 0.987 / holding.cost_lamports


def equity_lamports(state):
    total = state.cash
    for mint, holding in state.positions.items():
        curve = state.curves.get(mint)
        if curve is not None:
            total += holding.token_amount * price_of(curve)
    return total


def entry_score(state, mint, slot, fill_lane):
    """Score a fresh probe candidate; None when any filter fails."""
    coin = coins[mint]
    curve = state.curves.get(mint)
    if curve is None or curve.complete or coin.entries >= MAX_ENTRIES_PER_MINT:
        return None
    if slot < coin.cooldown_until or slot - coin.first_slot > MAX_AGE_SLOTS:
        return None
    real = curve.real_quote_reserves / SOL
    if real < MIN_REAL_SOL or real > MAX_REAL_SOL or coin.trades < MIN_TRADES:
        return None
    p = price_of(curve)
    if p <= 0 or coin.peak <= 0:
        return None
    pullback = 1.0 - p / coin.peak
    if pullback < PULLBACK_MIN or pullback > PULLBACK_MAX:
        return None
    old = price_ago(coin, slot, 200)
    recent = price_ago(coin, slot, 40)
    if not old or not recent:
        return None
    mom_long = p / old - 1.0
    if mom_long < (MOM_LONG_FILL if fill_lane else MOM_LONG):
        return None
    if p / recent - 1.0 < (0.0 if fill_lane else MOM_SHORT_FLOOR):
        return None
    decay(coin, slot)
    if coin.buy_flow + coin.sell_flow < FLOW_MIN_SOL:
        return None
    fr = flow_ratio(coin)
    if fr < (FLOW_RATIO_FILL if fill_lane else FLOW_RATIO_MIN):
        return None
    # Prefer strong runs, healthy pullbacks, dominant flow, deeper curves.
    return mom_long + 1.5 * (fr - 0.5) + min(real, 50.0) / 100.0 - pullback


def on_batch(state, batch):
    global peak_equity
    slot = batch["slot"]
    observe(state, batch)
    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    pending_mints = {p.order["mint"] for p in state.pending.values()}
    orders = []
    order_cap = caps["max_orders_per_batch"]

    equity = equity_lamports(state)
    peak_equity = max(peak_equity, equity)
    drawdown = 1.0 - equity / peak_equity if peak_equity > 0 else 0.0

    # --- exits first: they free slots and cash for this same batch -------
    for mint in sorted(state.positions):
        if len(orders) >= order_cap or mint in pending_mints:
            continue
        coin = coins.get(mint)
        if coin is None:
            coin = coins[mint] = Coin(slot)
        if coin.pos_since is None:
            coin.pos_since = slot
            coin.pos_peak_ratio = 1.0
            coin.banked = 0
        ratio = position_ratio(state, mint)
        coin.pos_peak_ratio = max(coin.pos_peak_ratio, ratio)
        holding = state.positions[mint]
        decay(coin, slot)
        age = slot - coin.pos_since
        sell_frac = 0.0
        if ratio <= STOP_RATIO:
            sell_frac = 1.0
        elif coin.pos_peak_ratio >= TRAIL_ARM and ratio <= coin.pos_peak_ratio * (1 - TRAIL_GIVEBACK):
            sell_frac = 1.0
        elif age > MAX_HOLD_SLOTS or slot - coin.last_trade_slot > STALE_SLOTS:
            sell_frac = 1.0
        elif age > 300 and flow_ratio(coin) < FLOW_EXIT_RATIO and ratio < 1.10:
            sell_frac = 1.0
        else:
            for i, (rung, frac) in enumerate(BANK_RUNGS):
                if coin.banked == i and ratio >= rung:
                    sell_frac = frac
                    coin.banked = i + 1
                    break
        if sell_frac > 0:
            amount = int(holding.token_amount * sell_frac)
            if amount > 0:
                orders.append({"side": "sell", "mint": mint,
                               "token_amount": amount,
                               "max_slippage_bps": SELL_SLIPPAGE_BPS})
                pending_mints.add(mint)
                if sell_frac >= 1.0:
                    coin.pos_since = None
                    coin.cooldown_until = slot + REENTRY_COOLDOWN
                    coin.target_lamports = 0
        elif coin.target_lamports > holding.cost_lamports:
            # Ladder add: press a young position still near its entry.
            curve = state.curves.get(mint)
            p = price_of(curve) if curve else 0.0
            near = coin.first_entry_price > 0 and p <= coin.first_entry_price * (1 + ADD_PRICE_BAND)
            if (near and ratio > 0.92 and slot - coin.last_add_slot >= ADD_GAP_SLOTS
                    and age < 600 and len(orders) < order_cap):
                cap = int(state.max_buy_lamports(mint) * CAP_HEADROOM)
                want = min(cap, coin.target_lamports - holding.cost_lamports)
                if want >= SOL // 100 and state.free_cash_lamports() > want + tx:
                    orders.append({"side": "buy", "mint": mint,
                                   "quote_lamports": want,
                                   "max_slippage_bps": BUY_SLIPPAGE_BPS})
                    pending_mints.add(mint)
                    coin.last_add_slot = slot

    # --- new probes -------------------------------------------------------
    if drawdown >= DD_STOP or len(orders) >= order_cap:
        return orders
    committed = state.committed_position_count()
    free_slots = caps["max_open_positions"] - committed
    if free_slots <= 0:
        return orders
    size_factor = 1.0
    if drawdown >= DD_HALVE or equity >= LOCK_EQUITY_SOL * SOL:
        size_factor = 0.5

    candidates = []
    for mint in coins:
        if mint in state.positions or mint in pending_mints:
            continue
        score = entry_score(state, mint, slot, fill_lane=False)
        lane = "main"
        if score is None and free_slots >= 3 and len(traded_mints) < FILL_LANE_COINS:
            score = entry_score(state, mint, slot, fill_lane=True)
            lane = "fill"
        if score is not None:
            candidates.append((-score, mint, lane))
    candidates.sort()

    free_cash = state.free_cash_lamports()
    for _neg, mint, lane in candidates:
        if free_slots <= 0 or len(orders) >= order_cap:
            break
        coin = coins[mint]
        curve = state.curves[mint]
        target = int((PROBE_SOL if lane == "main" else PROBE_FILL_SOL) * SOL * size_factor)
        cap = int(state.max_buy_lamports(mint) * CAP_HEADROOM)
        amount = min(cap, target)
        if amount < SOL // 100 or free_cash < amount + tx:  # >=0.01 SOL round trip
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": BUY_SLIPPAGE_BPS})
        free_cash -= amount + tx
        free_slots -= 1
        coin.entries += 1
        coin.target_lamports = target
        coin.first_entry_price = price_of(curve)
        coin.last_add_slot = slot
        coin.pos_since = slot
        coin.pos_peak_ratio = 1.0
        coin.banked = 0
        traded_mints.add(mint)
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
