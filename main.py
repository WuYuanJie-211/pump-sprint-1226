"""Cooldown-dip ladder bot for the pump.fun paper replay.

Written against the vendored agent-fun/replay/v2 shim, standard library
only, fully deterministic: nothing here reads a clock, a random source,
the network, or the filesystem.

Thesis in one paragraph: a fresh bonding curve that has already ripped
hard over roughly the last two hundred slots, then eased eight to
twenty-five percent off its high while buyers still dominate the
decayed trade flow, is a better bet than either chasing the vertical
or bottom-fishing a dead coin. Entries are built as a ladder of small
capped chunks toward a fixed SOL budget, winners are skimmed at fixed
multiples and then trailed, losers are cut on a hard value stop, and
the whole book de-risks as equity drawdown deepens. When the book has
spare position slots and too few distinct coins have round-tripped, a
cheaper second lane with a stricter flow bar tops up the coin count.
"""

import sys
from os.path import abspath, dirname, join

sys.path.insert(0, join(dirname(abspath(__file__)), "vendor"))
import makefun_bot  # noqa: E402

LAMPORTS = makefun_bot.LAMPORTS_PER_SOL

# Every tunable lives in one table so the strategy reads as data.
TUNING = {
    # which curves are even eligible to probe
    "reserve_floor_sol": 15.0,     # thinner than this and fills are dust
    "reserve_ceiling_sol": 72.0,   # close to graduation, upside is spent
    "max_coin_age_slots": 1400,    # the run has to still be young
    "min_trades_seen": 8,
    "run_gain_needed": 0.65,       # vs price ~200 slots back, main lane
    "run_gain_needed_topup": 0.65,  # same bar on the coin-count lane
    "recent_gain_floor": 0.15,     # vs ~40 slots back: no free fall
    "dip_min": 0.08,               # cooled at least this far off the high
    "dip_max": 0.25,               # deeper than this reads as collapse
    "buy_share_needed": 0.58,      # decayed buy fraction of flow
    "buy_share_needed_topup": 0.62,
    "flow_floor_sol": 0.8,         # decayed flow must be real money
    "topup_until_coins": 30,       # keep topping up below this many coins
    # position building and portfolio-level brakes
    "probe_budget_sol": 2.0,       # main-lane target, laddered in chunks
    "topup_budget_sol": 0.25,
    "batch_cap_headroom": 0.92,    # stay inside 1% of real reserves
    "ladder_gap_slots": 10,        # minimum spacing between chunks
    "ladder_price_band": 0.14,     # chunks only near the anchor price
    "max_tries_per_coin": 2,
    "rest_slots_after_exit": 800,  # cooldown before re-probing a coin
    "drawdown_halve": 0.16,        # equity drawdown: halve new budgets
    "drawdown_halt": 0.26,         # equity drawdown: stop probing
    "lock_in_equity_sol": 13.0,    # rich book: halve to protect the lead
    # how positions end
    "hard_stop_ratio": 0.78,       # mark/cost at or under: dump it all
    "trail_arm_ratio": 1.25,       # peak ratio that arms the trail
    "trail_giveback": 0.18,        # fall this far under peak: exit
    "skim_steps": ((1.4, 0.40), (2.0, 0.40), (3.0, 0.50)),
    "flow_flip_share": 0.32,       # buy share under this: flow flipped
    "max_hold_slots": 3200,
    "quiet_slots_exit": 900,       # no trades this long: walk away
    # wire-level knobs
    "buy_slippage_bps": 2500,
    "sell_slippage_bps": 3000,
    "flow_half_life_slots": 140.0,
}

# Mutable run state, kept in one dict instead of scattered globals:
# per-mint records, the set of coins ever probed, peak equity seen.
BOOK = {"records": {}, "probed": set(), "equity_high_water": 0.0}

def blank_record(slot):
    """Fresh per-mint memory: samples, flow, probe and position state."""
    return {
        "born_slot": slot,
        "high_px": 0.0,
        "px_hist": [],               # thinned (slot, price) samples
        "buy_sol_decayed": 0.0,
        "sell_sol_decayed": 0.0,
        "flow_clock": slot,          # slot the decayed flow is current to
        "trade_count": 0,
        "last_trade_slot": slot,
        "tries": 0,
        "rest_until": -1,
        "opened_slot": None,         # when the live position started
        "best_mark_ratio": 0.0,
        "skim_idx": 0,               # skim steps already taken
        "last_chunk_slot": -10 ** 9,
        "anchor_px": 0.0,            # price of the first chunk
        "goal_lamports": 0,          # ladder budget for the live position
    }


def spot_px(curve_state):
    """Curve price in lamports per token unit; 0 when undefined."""
    token_side = curve_state.virtual_token_reserves
    if token_side <= 0:
        return 0.0
    return curve_state.virtual_quote_reserves / token_side


def age_flow(rec, slot):
    """Roll the decayed buy/sell flow forward to the given slot."""
    elapsed = slot - rec["flow_clock"]
    if elapsed > 0:
        shrink = 0.5 ** (elapsed / TUNING["flow_half_life_slots"])
        rec["buy_sol_decayed"] *= shrink
        rec["sell_sol_decayed"] *= shrink
        rec["flow_clock"] = slot


def buy_share(rec):
    """Buy fraction of decayed flow; neutral 0.5 when nothing flowed."""
    both = rec["buy_sol_decayed"] + rec["sell_sol_decayed"]
    return rec["buy_sol_decayed"] / both if both > 0 else 0.5

def px_at_least(rec, slot, lookback):
    """Newest sampled price at or before slot-lookback, else None."""
    cutoff = slot - lookback
    chosen = None
    for sample_slot, sample_px in rec["px_hist"]:
        if sample_slot > cutoff:
            break
        chosen = sample_px
    return chosen


def ingest(state, batch):
    """Fold one batch of events into the per-mint records."""
    slot = batch["slot"]
    records = BOOK["records"]
    for event in batch["events"]:
        mint = event["mint"]
        rec = records.get(mint)
        if rec is None:
            rec = records[mint] = blank_record(slot)
        live_curve = state.curves.get(mint)
        if live_curve is not None:
            px = spot_px(live_curve)
            if px > 0:
                rec["high_px"] = max(rec["high_px"], px)
                hist = rec["px_hist"]
                if not hist or slot - hist[-1][0] >= 8:
                    hist.append((slot, px))
                    if len(hist) > 160:
                        del hist[:40]
        if event["event"] == "TradeEvent":
            age_flow(rec, slot)
            raw = event.get("sol_amount") or event.get("quote_amount") or 0
            moved_sol = int(raw) / LAMPORTS
            side_key = "buy_sol_decayed" if event.get("is_buy") else "sell_sol_decayed"
            rec[side_key] += moved_sol
            rec["trade_count"] += 1
            rec["last_trade_slot"] = slot

def mark_ratio(state, mint):
    """Rough realizable value over cost for a held mint.

    Haircuts the spot mark for the price impact of dumping the whole
    holding into the curve and for trading fees.
    """
    held = state.positions[mint]
    live_curve = state.curves.get(mint)
    if live_curve is None or held.cost_lamports <= 0:
        return 1.0
    impact_haircut = 1.0 - min(
        0.5, held.token_amount / max(1, live_curve.virtual_token_reserves))
    marked = held.token_amount * spot_px(live_curve) * impact_haircut * 0.987
    return marked / held.cost_lamports


def book_value(state):
    """Cash plus every holding marked at spot, in lamports (float)."""
    equity_lamports = state.cash
    for held_mint, held in state.positions.items():
        live_curve = state.curves.get(held_mint)
        if live_curve is not None:
            equity_lamports += held.token_amount * spot_px(live_curve)
    return equity_lamports

def rank_candidate(state, mint, slot, topup_lane):
    """Score a would-be probe, or None if any gate rejects it.

    Gates run cheapest-first in a fixed order: curve sanity, age and
    cooldown, reserve depth, dip depth, run strength, then flow.
    """
    t = TUNING
    rec = BOOK["records"][mint]
    live_curve = state.curves.get(mint)
    if live_curve is None or live_curve.complete:
        return None
    if rec["tries"] >= t["max_tries_per_coin"]:
        return None
    if slot < rec["rest_until"]:
        return None
    if slot - rec["born_slot"] > t["max_coin_age_slots"]:
        return None
    reserve_sol = live_curve.real_quote_reserves / LAMPORTS
    if not t["reserve_floor_sol"] <= reserve_sol <= t["reserve_ceiling_sol"]:
        return None
    if rec["trade_count"] < t["min_trades_seen"]:
        return None
    px = spot_px(live_curve)
    if px <= 0 or rec["high_px"] <= 0:
        return None
    dip = 1.0 - px / rec["high_px"]
    if dip < t["dip_min"] or dip > t["dip_max"]:
        return None
    px_long_ago = px_at_least(rec, slot, 200)
    px_recent = px_at_least(rec, slot, 40)
    if not px_long_ago or not px_recent:
        return None
    run_gain = px / px_long_ago - 1.0
    gain_bar = t["run_gain_needed_topup"] if topup_lane else t["run_gain_needed"]
    if run_gain < gain_bar:
        return None
    recent_bar = 0.0 if topup_lane else t["recent_gain_floor"]
    if px / px_recent - 1.0 < recent_bar:
        return None
    age_flow(rec, slot)
    if rec["buy_sol_decayed"] + rec["sell_sol_decayed"] < t["flow_floor_sol"]:
        return None
    share = buy_share(rec)
    share_bar = t["buy_share_needed_topup"] if topup_lane else t["buy_share_needed"]
    if share < share_bar:
        return None
    # Rank: bigger run, stronger buy dominance, deeper curve, shallower dip.
    return run_gain + 1.5 * (share - 0.5) + min(reserve_sol, 50.0) / 100.0 - dip

def exit_fraction(rec, slot, ratio):
    """Decide what fraction of a holding to sell this batch (0 = hold).

    Full exits outrank skims: hard stop, armed trail, stale/overlong
    hold, then a flipped flow on a position that never got going.
    """
    t = TUNING
    held_slots = slot - rec["opened_slot"]
    if ratio <= t["hard_stop_ratio"]:
        return 1.0
    trail_line = rec["best_mark_ratio"] * (1 - t["trail_giveback"])
    if rec["best_mark_ratio"] >= t["trail_arm_ratio"] and ratio <= trail_line:
        return 1.0
    if held_slots > t["max_hold_slots"]:
        return 1.0
    if slot - rec["last_trade_slot"] > t["quiet_slots_exit"]:
        return 1.0
    if held_slots > 300 and buy_share(rec) < t["flow_flip_share"] and ratio < 1.10:
        return 1.0
    for idx, (step_ratio, step_frac) in enumerate(t["skim_steps"]):
        if rec["skim_idx"] == idx and ratio >= step_ratio:
            rec["skim_idx"] = idx + 1
            return step_frac
    return 0.0


def service_positions(state, slot, orders, busy_mints, order_cap, tx_fee):
    """Exits and ladder chunks for everything already held.

    Runs before new probes so freed cash and slots count immediately.
    Appends into orders/busy_mints in place.
    """
    t = TUNING
    for mint in sorted(state.positions):
        if len(orders) >= order_cap or mint in busy_mints:
            continue
        rec = BOOK["records"].get(mint)
        if rec is None:
            rec = BOOK["records"][mint] = blank_record(slot)
        if rec["opened_slot"] is None:
            rec["opened_slot"] = slot
            rec["best_mark_ratio"] = 1.0
            rec["skim_idx"] = 0
        ratio = mark_ratio(state, mint)
        rec["best_mark_ratio"] = max(rec["best_mark_ratio"], ratio)
        held = state.positions[mint]
        age_flow(rec, slot)
        frac = exit_fraction(rec, slot, ratio)
        if frac > 0:
            sell_tokens = int(held.token_amount * frac)
            if sell_tokens > 0:
                orders.append({
                    "side": "sell", "mint": mint,
                    "token_amount": sell_tokens,
                    "max_slippage_bps": t["sell_slippage_bps"],
                })
                busy_mints.add(mint)
                if frac >= 1.0:
                    rec["opened_slot"] = None
                    rec["rest_until"] = slot + t["rest_slots_after_exit"]
                    rec["goal_lamports"] = 0
            continue
        # No exit: maybe press the ladder toward its budget while the
        # position is young, healthy, and still near the anchor price.
        if rec["goal_lamports"] <= held.cost_lamports:
            continue
        live_curve = state.curves.get(mint)
        px = spot_px(live_curve) if live_curve else 0.0
        near_anchor = (rec["anchor_px"] > 0
                       and px <= rec["anchor_px"] * (1 + t["ladder_price_band"]))
        young_enough = slot - rec["opened_slot"] < 600
        spaced = slot - rec["last_chunk_slot"] >= t["ladder_gap_slots"]
        if not (near_anchor and ratio > 0.92 and spaced and young_enough):
            continue
        if len(orders) >= order_cap:
            continue
        chunk_cap = int(state.max_buy_lamports(mint) * t["batch_cap_headroom"])
        chunk = min(chunk_cap, rec["goal_lamports"] - held.cost_lamports)
        if chunk >= LAMPORTS // 100 and state.free_cash_lamports() > chunk + tx_fee:
            orders.append({
                "side": "buy", "mint": mint, "quote_lamports": chunk,
                "max_slippage_bps": t["buy_slippage_bps"],
            })
            busy_mints.add(mint)
            rec["last_chunk_slot"] = slot

def open_probes(state, slot, orders, busy_mints, order_cap, tx_fee,
                drawdown, equity):
    """Spend remaining order/position slots on the best fresh probes."""
    t = TUNING
    if drawdown >= t["drawdown_halt"] or len(orders) >= order_cap:
        return
    spare_slots = state.hello["caps"]["max_open_positions"] \
        - state.committed_position_count()
    if spare_slots <= 0:
        return
    cautious = (drawdown >= t["drawdown_halve"]
                or equity >= t["lock_in_equity_sol"] * LAMPORTS)
    budget_scale = 0.5 if cautious else 1.0

    ranked = []
    for mint in BOOK["records"]:
        if mint in state.positions or mint in busy_mints:
            continue
        score = rank_candidate(state, mint, slot, topup_lane=False)
        lane = "primary"
        if score is None and spare_slots >= 3 \
                and len(BOOK["probed"]) < t["topup_until_coins"]:
            score = rank_candidate(state, mint, slot, topup_lane=True)
            lane = "topup"
        if score is not None:
            ranked.append((-score, mint, lane))
    ranked.sort()

    spendable = state.free_cash_lamports()
    for _neg_score, mint, lane in ranked:
        if spare_slots <= 0 or len(orders) >= order_cap:
            break
        rec = BOOK["records"][mint]
        budget_sol = t["probe_budget_sol"] if lane == "primary" \
            else t["topup_budget_sol"]
        goal = int(budget_sol * LAMPORTS * budget_scale)
        chunk_cap = int(state.max_buy_lamports(mint) * t["batch_cap_headroom"])
        first_chunk = min(chunk_cap, goal)
        # Dust chunks are not worth the round-trip fees.
        if first_chunk < LAMPORTS // 100 or spendable < first_chunk + tx_fee:
            continue
        orders.append({
            "side": "buy", "mint": mint, "quote_lamports": first_chunk,
            "max_slippage_bps": t["buy_slippage_bps"],
        })
        spendable -= first_chunk + tx_fee
        spare_slots -= 1
        rec["tries"] += 1
        rec["goal_lamports"] = goal
        rec["anchor_px"] = spot_px(state.curves[mint])
        rec["last_chunk_slot"] = slot
        rec["opened_slot"] = slot
        rec["best_mark_ratio"] = 1.0
        rec["skim_idx"] = 0
        BOOK["probed"].add(mint)


def decide(state, batch):
    """One batch in, one order list out: ingest, service, then probe."""
    now_slot = batch["slot"]
    ingest(state, batch)
    order_cap = state.hello["caps"]["max_orders_per_batch"]
    tx_fee = state.tx_fee_lamports()
    busy_mints = {p.order["mint"] for p in state.pending.values()}
    orders: list = []

    equity = book_value(state)
    BOOK["equity_high_water"] = max(BOOK["equity_high_water"], equity)
    peak = BOOK["equity_high_water"]
    drawdown = 1.0 - equity / peak if peak > 0 else 0.0

    service_positions(state, now_slot, orders, busy_mints, order_cap, tx_fee)
    open_probes(state, now_slot, orders, busy_mints, order_cap, tx_fee,
                drawdown, equity)
    return orders


if __name__ == "__main__":
    makefun_bot.run(decide)






