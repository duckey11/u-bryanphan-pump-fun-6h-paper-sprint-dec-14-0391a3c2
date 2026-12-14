"""Mature-curve dip pyramid for the pumpfun-replay/v2 hello/batch/orders/slot protocol.

Compliance first, return second: every buy respects the 100 bps real-reserve
cap with headroom for the 2-slot latency, one of the five position slots is
kept in reserve for small guardrail round trips, and coins close to
graduation are avoided because a CompleteEvent during latency kills the
order. Entries are layered pullback buys on aged curves only, never fresh
breakouts, with a shock exit when the curve breaks down.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot

SOL = 1_000_000_000
MIN_LEG = 12_000_000          # above the 0.01 SOL round-trip guardrail floor
MAX_PER_COIN = 600_000_000    # 0.9 SOL total pyramid per coin
LEG = 190_000_000             # 0.26 SOL per layer
RESERVE_CASH = 1_200_000_000  # keep 1.2 SOL uncommitted
MAIN_SLOTS = 4                # fifth slot reserved for guardrail completion
TARGET_COINS = 26             # comfortably above the 20-coin guardrail


class Coin:
    __slots__ = ("first_slot", "trades", "users", "peak", "ema_fast", "ema_slow",
                 "buy_sol", "sell_sol", "last_trade_slot", "legs", "last_leg_slot",
                 "entry_slot", "pos_peak", "took_profit", "bought_filled",
                 "sold_filled", "creator", "creator_buys")

    def __init__(self, slot):
        self.first_slot = slot
        self.trades = 0
        self.users = set()
        self.peak = 0.0
        self.ema_fast = 0.0
        self.ema_slow = 0.0
        self.buy_sol = 0.0
        self.sell_sol = 0.0
        self.last_trade_slot = slot
        self.legs = 0
        self.last_leg_slot = -10**9
        self.entry_slot = None
        self.pos_peak = 0.0
        self.took_profit = False
        self.bought_filled = 0
        self.sold_filled = 0
        self.creator = None
        self.creator_buys = 0


coins = {}
start_slot = None
last_entry_slot = -10**9
last_eval_slot = -10**9
completed = 0
touched = set()


def price_of(curve):
    if curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def sell_value(curve, tokens):
    """Approximate SOL out for selling tokens into the virtual curve, after fees."""
    if tokens <= 0 or curve.virtual_token_reserves <= 0:
        return 0.0
    gross = curve.virtual_quote_reserves * tokens / (curve.virtual_token_reserves + tokens)
    return gross * 0.987


def observe(state, batch):
    global completed
    for e in batch["events"]:
        touched.add(e["mint"])
        mint = e["mint"]
        c = coins.get(mint)
        if c is None:
            c = coins[mint] = Coin(e["slot"])
        if e["event"] == "CreateEvent":
            c.creator = e.get("creator")
            continue
        if e["event"] != "TradeEvent":
            continue
        curve = state.curves.get(mint)
        p = price_of(curve) if curve else 0.0
        c.trades += 1
        c.last_trade_slot = e["slot"]
        if len(c.users) < 400:
            c.users.add(e["user"])
        sol = int(e["sol_amount"]) / SOL
        # decaying flow counters, roughly a few thousand slots of memory
        c.buy_sol *= 0.995
        c.sell_sol *= 0.995
        if e["is_buy"]:
            c.buy_sol += sol
            if c.creator and e["user"] == c.creator:
                c.creator_buys += 1
        else:
            c.sell_sol += sol
        if p > 0:
            if c.ema_fast == 0:
                c.ema_fast = c.ema_slow = c.peak = p
            else:
                c.ema_fast += 0.08 * (p - c.ema_fast)
                c.ema_slow += 0.012 * (p - c.ema_slow)
                # peak decays slowly so an old spike does not fake a dip forever
                c.peak = max(p, c.peak * 0.9995)
    for f in batch["fills"]:
        c = coins.get(f["mint"])
        if c is None:
            c = coins[f["mint"]] = Coin(batch["slot"])
        if f["status"] == "filled":
            if f["side"] == "buy":
                c.bought_filled += int(f["quote_lamports"])
                if c.entry_slot is None:
                    c.entry_slot = batch["slot"]
            else:
                if c.sold_filled == 0 and c.bought_filled >= 10_000_000:
                    completed += 1
                c.sold_filled += int(f["quote_lamports"])


def mature_dip(state, mint, curve, slot, relaxed):
    c = coins.get(mint)
    if c is None or curve.complete:
        return 0.0
    real_sol = curve.real_quote_reserves / SOL
    age = slot - c.first_slot
    p = price_of(curve)
    if p <= 0 or c.peak <= 0:
        return 0.0
    dip = 1.0 - p / c.peak
    min_age = 1200 if relaxed else 5200
    min_trades = 18 if relaxed else 75
    min_users = 8 if relaxed else 26
    lo_reserve = 3.0 if relaxed else 10.0
    # aged, liquid, but safely below graduation (~85 SOL real raised)
    if age < min_age or c.trades < min_trades or len(c.users) < min_users:
        return 0.0
    if real_sol < lo_reserve or real_sol > 55.0:
        return 0.0
    if slot - c.last_trade_slot > 2500:      # stale curve, no exit liquidity
        return 0.0
    if not (0.02 <= dip <= 0.13):            # a pullback, not a collapse
        return 0.0
    if c.ema_fast < c.ema_slow * (0.992 if relaxed else 1.004):      # still falling hard, wait
        return 0.0
    flow = c.buy_sol - c.sell_sol
    if flow < ( -0.6 if relaxed else 0.8):                          # net distribution into the dip
        return 0.0
    if c.creator_buys > 6:                   # creator-heavy, sybil-ish
        return 0.0
    # score: deeper healthy dip, stronger flow, deeper reserve, more users
    return dip * 2.0 + min(flow, 3.0) * 0.12 + min(real_sol, 50.0) * 0.004 \
        + min(len(c.users), 120) * 0.001


def on_batch(state, batch):
    global start_slot, last_entry_slot, last_eval_slot
    slot = batch["slot"]
    if start_slot is None:
        start_slot = slot
    observe(state, batch)
    orders = []
    pending_mints = {p.order["mint"] for p in state.pending.values()}

    # --- exits first: shock, stop, take-profit ladder, time stop ---
    for mint, holding in list(state.positions.items()):
        if mint in pending_mints:
            continue
        curve = state.curves.get(mint)
        c = coins.get(mint)
        if curve is None or c is None:
            continue
        p = price_of(curve)
        if p > c.pos_peak:
            c.pos_peak = p
        value = sell_value(curve, holding.token_amount)
        ratio = value / holding.cost_lamports if holding.cost_lamports else 1.0
        held = slot - (c.entry_slot or slot)
        shock = c.pos_peak > 0 and p < c.pos_peak * 0.90
        reason = None
        frac = 1.0
        if ratio >= 1.70:
            reason = "tp2"
        elif ratio >= 1.28 and not c.took_profit:
            reason, frac = "tp1", 0.5
        elif ratio <= 0.92:
            reason = "stop"
        elif shock and ratio < 1.02:
            reason = "shock"
        elif held > 14000 and ratio < 1.06:
            reason = "time"
        elif curve.real_quote_reserves / SOL > 74.0:
            reason = "graduation"   # leave before completion freezes the curve
        if reason:
            tokens = int(holding.token_amount * frac)
            if tokens > 0:
                orders.append({"side": "sell", "mint": mint,
                               "token_amount": tokens, "max_slippage_bps": 900})
                if reason == "tp1":
                    c.took_profit = True
                if frac == 1.0:
                    c.entry_slot = None
                    c.pos_peak = 0.0
                    c.took_profit = False
                    c.legs = 0

    if len(orders) >= 8:
        return orders[:16]

    # --- entries: pacing, slot reserve, cash reserve ---
    if slot - last_eval_slot < 20:
        return orders[:16]
    last_eval_slot = slot
    elapsed = slot - start_slot
    done = completed
    open_mints = set(state.positions) | pending_mints
    guardrail_need = done + len(open_mints) < TARGET_COINS
    # pace new coins: roughly one fresh coin per 3500 slots early on,
    # faster later if the 20-coin guardrail is still at risk
    pace = 3500 if elapsed < 60000 else 1200
    if guardrail_need and elapsed > 55000:
        pace = 500
    relaxed = guardrail_need and elapsed > 55000

    free_cash = state.free_cash_lamports()
    # pyramid adds on held coins first (dip layers), then fresh coins
    candidates = []
    scan = touched | set(state.positions)
    touched.clear()
    for mint in scan:
        curve = state.curves.get(mint)
        if curve is None:
            continue
        if mint in pending_mints:
            continue
        held = mint in state.positions
        if not held and len(open_mints) >= MAIN_SLOTS and not relaxed:
            continue
        if not held and len(open_mints) >= 5:
            continue
        c = coins.get(mint)
        if c is None:
            continue
        if held:
            if c.legs >= 3 or slot - c.last_leg_slot < 900:
                continue
            holding = state.positions[mint]
            if holding.cost_lamports >= MAX_PER_COIN:
                continue
            if sell_value(curve, holding.token_amount) < holding.cost_lamports * 0.97:
                continue  # never pyramid into a losing layer
        else:
            if c.bought_filled > 0 and c.sold_filled > 0:
                continue  # one round trip per coin, keep concentration honest
            if slot - last_entry_slot < pace:
                continue
        score = mature_dip(state, mint, curve, slot, relaxed and not held)
        if score > 0:
            candidates.append((score + (0.25 if held else 0.0), mint, held))
    candidates.sort(reverse=True)

    for score, mint, held in candidates[:2]:
        if len(orders) >= 10:
            break
        curve = state.curves[mint]
        cap = state.max_buy_lamports(mint)
        # stay at 80% of the reserve cap so 2-slot latency cannot breach it
        size = min(LEG, int(cap * 0.8))
        if held:
            size = min(size, MAX_PER_COIN - state.positions[mint].cost_lamports)
        if size < MIN_LEG:
            continue
        if free_cash - size < RESERVE_CASH and not relaxed:
            continue
        if free_cash - size < 300_000_000:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": int(size),
                       "max_slippage_bps": 800})
        c = coins[mint]
        c.legs += 1
        c.last_leg_slot = slot
        if c.entry_slot is None:
            c.entry_slot = slot
        if c.pos_peak == 0:
            c.pos_peak = price_of(curve)
        if not held:
            last_entry_slot = slot
            open_mints.add(mint)
        free_cash -= size
    return orders[:16]


if __name__ == "__main__":
    makefun_bot.run(on_batch)
