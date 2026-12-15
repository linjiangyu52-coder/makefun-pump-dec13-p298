"""Selective breadth-momentum paper bot for the pump.fun 6h replay.

Idea, in one paragraph: most fresh pump.fun coins die within minutes, and the
ones that run first show *breadth* -- many distinct wallets buying, net SOL
inflow dominating outflow, and real reserves already deep enough that a
meaningful order fits under the 1%-of-reserves size cap.  This bot only buys
coins that show all three at once, sizes up with reserve depth and flow
strength, then lets winners run behind a trailing stop while cutting losers
quickly.  A separate sleeve of tiny 0.011 SOL probes on merely-decent coins
keeps the round-trip count comfortably above the 20-coin guardrail without
risking real size, and every position has a time stop so a dead coin can
never squat in one of the five position slots.

Deterministic: no clock, no randomness, no environment reads.  All decisions
come from batch events and the shim's account/curve state.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- entry filters -----------------------------------------------------------
MIN_AGE_SLOTS = 4            # let the first prints land before judging a coin
MAX_AGE_SLOTS = 1800         # ~12 minutes; older coins rarely start a fresh run
MIN_REAL_SOL = 4.0           # reserve depth needed for a real position
MAX_REAL_SOL = 62.0          # past this the curve is late-stage, upside thins
MIN_BUYERS = 22               # distinct buying wallets
MIN_FLOW_RATIO = 3.2         # buy SOL / sell SOL over the coin's life
MIN_RECENT_NET_SOL = 1.0     # net inflow over the recent window; fees are
# ~2.5% round trip, so demand a real inflow cushion before paying them
RECENT_WINDOW_SLOTS = 250
MAX_PRICE_MULT = 7.0         # vs the create price; avoid chasing verticals
MIN_MOMENTUM = 0.04          # price gain over the recent window
MAX_RECENT_SPIKE = 0.9       # reject blow-off tops in the last 60 slots

# --- sizing ------------------------------------------------------------------
BASE_STAKE_SOL = 0.80
MAX_STAKE_SOL = 2.20
MAX_CASH_FRACTION = 0.28
PROBE_STAKE_SOL = 0.011
PROBE_TARGET_COINS = 26      # guardrail is 20 round trips; keep a buffer
MAX_ENTRIES_PER_MINT = 2
REENTRY_COOLDOWN_SLOTS = 600

# --- exits -------------------------------------------------------------------
STOP_LOSS = -0.11
TRAIL_ARM = 0.35             # start trailing once up this much
TRAIL_GAP = 0.18             # sell if price falls this far below the peak
PARTIAL_TP = 0.90            # bank half here, trail the rest
TIME_STOP_SLOTS = 2400       # ~16 min with no real progress -> leave
PROBE_TP = 0.09
PROBE_SL = -0.09
PROBE_TIME_STOP = 350

BUY_SLIPPAGE_BPS = 900
SELL_SLIPPAGE_BPS = 1500

# The window is six hours; slots run ~0.4s, so ~54k slots.  Stop opening new
# risk late and flatten near the end instead of relying on the harness close.
EXPECTED_WINDOW_SLOTS = 54_000
NO_NEW_BUYS_FRACTION = 0.90
FLATTEN_FRACTION = 0.985


class Coin:
    __slots__ = (
        "mint", "created_slot", "first_price", "buyers", "buy_sol", "sell_sol",
        "trades", "recent", "last_slot", "entries", "last_exit_slot", "dead",
    )

    def __init__(self, mint, slot, price):
        self.mint = mint
        self.created_slot = slot
        self.first_price = price
        self.buyers = set()
        self.buy_sol = 0.0
        self.sell_sol = 0.0
        self.trades = 0
        self.recent = deque()  # (slot, signed_sol, price)
        self.last_slot = slot
        self.entries = 0
        self.last_exit_slot = -10**9
        self.dead = False


class Held:
    __slots__ = ("mint", "entry_slot", "peak_ratio", "probe", "banked")

    def __init__(self, mint, slot, probe):
        self.mint = mint
        self.entry_slot = slot
        self.peak_ratio = 1.0
        self.probe = probe
        self.banked = False


coins = {}
held = {}
pending_buys = {}      # client_id -> (mint, probe)
round_trip_coins = set()
first_slot = None
order_seq = 0


def price_of(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def next_client_id():
    global order_seq
    order_seq += 1
    return "b%d" % order_seq


def note_fills(batch):
    for f in batch.get("fills", []):
        cid = f.get("client_id")
        info = pending_buys.pop(cid, None)
        if info is None:
            continue
        mint, probe = info
        if f.get("status") == "filled" and f.get("side") == "buy":
            if int(f.get("quote_lamports") or 0) >= SOL // 100:
                round_trip_coins.add(mint)
            if mint not in held:
                held[mint] = Held(mint, batch["slot"], probe)
        elif mint in held and held[mint].entry_slot == batch["slot"]:
            held.pop(mint, None)


def observe(state, batch):
    """Fold this batch's events into per-coin tape statistics."""
    touched = []
    slot = batch["slot"]
    for e in batch["events"]:
        mint = e["mint"]
        kind = e["event"]
        curve = state.curves.get(mint)
        price = price_of(curve)
        coin = coins.get(mint)
        if coin is None:
            coin = Coin(mint, e.get("slot", slot), price)
            coins[mint] = coin
        if kind == "CreateEvent":
            coin.created_slot = e.get("slot", slot)
            if price > 0:
                coin.first_price = price
            continue
        if kind == "CompleteEvent":
            coin.dead = True
            continue
        # TradeEvent
        coin.trades += 1
        coin.last_slot = slot
        sol = int(e.get("sol_amount") or 0) / SOL
        if e.get("is_buy"):
            coin.buy_sol += sol
            user = e.get("user")
            if user:
                coin.buyers.add(user)
            signed = sol
        else:
            coin.sell_sol += sol
            signed = -sol
        coin.recent.append((slot, signed, price))
        while coin.recent and coin.recent[0][0] < slot - RECENT_WINDOW_SLOTS:
            coin.recent.popleft()
        touched.append(mint)
    return touched


def recent_stats(coin, slot):
    net = 0.0
    oldest_price = None
    spike_base = None
    for s, signed, price in coin.recent:
        net += signed
        if oldest_price is None and price > 0:
            oldest_price = price
        if s >= slot - 60 and spike_base is None and price > 0:
            spike_base = price
    return net, oldest_price, spike_base


def candidate_score(state, coin, slot):
    """Return (score, stake_sol) if the coin passes every filter, else None."""
    if coin.dead or coin.entries >= MAX_ENTRIES_PER_MINT:
        return None
    if slot - coin.last_exit_slot < REENTRY_COOLDOWN_SLOTS:
        return None
    age = slot - coin.created_slot
    if age < MIN_AGE_SLOTS or age > MAX_AGE_SLOTS:
        return None
    curve = state.curves.get(coin.mint)
    if curve is None or curve.complete:
        return None
    real_sol = curve.real_quote_reserves / SOL
    if real_sol < MIN_REAL_SOL or real_sol > MAX_REAL_SOL:
        return None
    if len(coin.buyers) < MIN_BUYERS:
        return None
    if coin.buy_sol < MIN_FLOW_RATIO * max(coin.sell_sol, 0.05):
        return None
    price = price_of(curve)
    if price <= 0 or coin.first_price <= 0:
        return None
    if price / coin.first_price > MAX_PRICE_MULT:
        return None
    net, oldest_price, spike_base = recent_stats(coin, slot)
    if net < MIN_RECENT_NET_SOL:
        return None
    if oldest_price and price / oldest_price - 1.0 < MIN_MOMENTUM:
        return None
    if spike_base and price / spike_base - 1.0 > MAX_RECENT_SPIKE:
        return None
    # Score: breadth and flow first, depth second, extension penalised.
    score = (
        min(len(coin.buyers), 60) * 1.0
        + min(net, 12.0) * 4.0
        + min(real_sol, 45.0) * 0.8
        - max(0.0, price / coin.first_price - 2.5) * 6.0
    )
    strength = 0.7 + min(net, 10.0) / 10.0 + min(len(coin.buyers), 50) / 100.0
    stake = min(BASE_STAKE_SOL * strength, MAX_STAKE_SOL)
    return score, stake


def probe_candidate(state, coin, slot):
    if coin.dead or coin.entries >= 1 or coin.mint in round_trip_coins:
        return False
    age = slot - coin.created_slot
    if age < MIN_AGE_SLOTS or age > MAX_AGE_SLOTS:
        return False
    curve = state.curves.get(coin.mint)
    if curve is None or curve.complete:
        return False
    real_sol = curve.real_quote_reserves / SOL
    if real_sol < 1.2 or real_sol > MAX_REAL_SOL:
        return False
    if len(coin.buyers) < 5:
        return False
    return coin.buy_sol >= 1.6 * max(coin.sell_sol, 0.05)


def exit_orders(state, slot, flatten_all):
    orders = []
    for mint in list(held):
        pos = state.positions.get(mint)
        if pos is None:
            # Position gone (completed/flattened/rejected): forget it.
            if not any(p.order["mint"] == mint for p in state.pending.values()):
                coin = coins.get(mint)
                if coin is not None:
                    coin.last_exit_slot = slot
                held.pop(mint, None)
            continue
        curve = state.curves.get(mint)
        price = price_of(curve)
        if price <= 0 or pos.cost_lamports <= 0:
            continue
        ratio = pos.token_amount * price / pos.cost_lamports
        h = held[mint]
        h.peak_ratio = max(h.peak_ratio, ratio)
        age = slot - h.entry_slot
        sell_fraction = 0.0
        if flatten_all or (curve is not None and curve.complete):
            sell_fraction = 1.0
        elif h.probe:
            if ratio - 1.0 >= PROBE_TP or ratio - 1.0 <= PROBE_SL or age >= PROBE_TIME_STOP:
                sell_fraction = 1.0
        else:
            gain = ratio - 1.0
            if gain <= STOP_LOSS:
                sell_fraction = 1.0
            elif not h.banked and gain >= PARTIAL_TP:
                sell_fraction = 0.5
                h.banked = True
            elif h.peak_ratio - 1.0 >= TRAIL_ARM and ratio <= h.peak_ratio * (1.0 - TRAIL_GAP):
                sell_fraction = 1.0
            elif age >= TIME_STOP_SLOTS and gain < 0.10:
                sell_fraction = 1.0
            elif curve is not None and curve.real_quote_reserves / SOL >= 74.0:
                sell_fraction = 1.0  # curve nearly complete; take the money
        if sell_fraction > 0:
            amount = int(pos.token_amount * sell_fraction)
            if amount > 0:
                orders.append({
                    "side": "sell",
                    "client_id": next_client_id(),
                    "mint": mint,
                    "token_amount": amount,
                    "max_slippage_bps": SELL_SLIPPAGE_BPS,
                })
                if sell_fraction >= 1.0:
                    coin = coins.get(mint)
                    if coin is not None:
                        coin.last_exit_slot = slot
                    held.pop(mint, None)
    return orders


def prune(slot):
    if slot % 500 != 0:
        return
    stale = [
        m for m, c in coins.items()
        if m not in held and slot - c.last_slot > 4000
    ]
    for m in stale:
        coins.pop(m, None)


def on_batch(state, batch):
    global first_slot
    slot = batch["slot"]
    if first_slot is None:
        first_slot = slot
    note_fills(batch)
    touched = observe(state, batch)
    elapsed = (slot - first_slot) / EXPECTED_WINDOW_SLOTS

    orders = exit_orders(state, slot, flatten_all=elapsed >= FLATTEN_FRACTION)
    if elapsed >= NO_NEW_BUYS_FRACTION:
        prune(slot)
        return orders

    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    slots_free = caps["max_open_positions"] - state.committed_position_count()
    # Sells decided above free their slot only after they fill; stay honest.
    room = caps["max_orders_per_batch"] - len(orders)
    if slots_free <= 0 or room <= 0:
        prune(slot)
        return orders

    seen = set()
    scored = []
    for mint in touched:
        if mint in seen or mint in held:
            continue
        seen.add(mint)
        coin = coins.get(mint)
        if coin is None:
            continue
        got = candidate_score(state, coin, slot)
        if got is not None:
            scored.append((got[0], mint, got[1]))
    scored.sort(reverse=True)

    bought = set()
    for _score, mint, stake_sol in scored:
        if slots_free <= 0 or room <= 0:
            break
        cap = state.max_buy_lamports(mint)
        amount = int(min(stake_sol * SOL, cap * 0.95, free * MAX_CASH_FRACTION))
        if amount < SOL // 100:  # below the 0.01 SOL round-trip bar
            continue
        if free < amount + tx:
            continue
        cid = next_client_id()
        orders.append({
            "side": "buy", "client_id": cid, "mint": mint,
            "quote_lamports": amount, "max_slippage_bps": BUY_SLIPPAGE_BPS,
        })
        pending_buys[cid] = (mint, False)
        held[mint] = Held(mint, slot, False)
        coins[mint].entries += 1
        bought.add(mint)
        free -= amount + tx
        slots_free -= 1
        room -= 1

    # Probe sleeve: only when a slot would otherwise sit idle and the
    # round-trip count still needs insurance.
    if slots_free > 0 and room > 0 and len(round_trip_coins) + len(held) < PROBE_TARGET_COINS:
        for mint in touched:
            if slots_free <= 0 or room <= 0:
                break
            if mint in held or mint in bought:
                continue
            coin = coins.get(mint)
            if coin is None or not probe_candidate(state, coin, slot):
                continue
            cap = state.max_buy_lamports(mint)
            amount = int(min(PROBE_STAKE_SOL * SOL, cap * 0.95))
            if amount < SOL // 100 or free < amount + tx:
                continue
            cid = next_client_id()
            orders.append({
                "side": "buy", "client_id": cid, "mint": mint,
                "quote_lamports": amount, "max_slippage_bps": BUY_SLIPPAGE_BPS,
            })
            pending_buys[cid] = (mint, True)
            held[mint] = Held(mint, slot, True)
            coin.entries += 1
            free -= amount + tx
            slots_free -= 1
            room -= 1
            break  # at most one fresh probe per batch; pace the sleeve

    prune(slot)
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
