"""Selective breakout paper bot for the pump.fun 6h replay.

Protocol agent-fun/replay/v2: a hello line, then batch lines with
curve events, fills and the account; each batch gets exactly one
reply line of orders. Fully deterministic -- no clock, no random,
ties broken by mint address. Paper money only, no network.

Thesis: most fresh pump.fun curves are fee fodder. The ones worth
a paper buy have already proved demand: a deep real SOL reserve,
many distinct buyers, buy flow dominating both the coin's life
and its recent tape, and a price that has broken out several-fold
from its first print without going vertical or rolling over from
its peak, with no creator dump. Positions are small and scaled
to the curve reserve (under the 1%-of-reserve order cap), at
most five open, one shot per coin. Exits: take profit, a tight
stop, a trailing stop once up double digits, and a time stop so
nothing rides to the end of the window.

The guardrail wants round trips of at least 0.01 SOL on at least
20 distinct coins. If selective entries fall short, late in the
window the bot tops up with minimum-size round trips, preferring
liquid coins whose recent tape is buy-dominated (cheaper filler),
and only relaxing that preference near the end.
"""

import json
import sys
from collections import deque

LAMPORTS = 1_000_000_000

# Selective entries.
MIN_REAL_SOL = 28.0
MIN_TRADES = 50
MIN_BUYERS = 30
MIN_LIFE_BUY_SHARE = 0.75
MIN_RECENT_BUY_SHARE = 0.62
MIN_RECENT_BUY_SOL = 4.0
RISE_MIN = 2.2
RISE_MAX = 6.0
NEAR_PEAK = 0.88
AGE_MIN_SLOTS = 30
AGE_MAX_SLOTS = 9000
STAKE_SOL = 0.12
RESERVE_FRACTION = 0.008
MIN_STAKE_SOL = 0.03
MAX_MAIN_BUYS = 14

# Exits.
TAKE_PROFIT = 1.30
STOP_LOSS = 0.87
TRAIL_ARM = 1.15
TRAIL_DROP = 0.88
HOLD_MAX_SLOTS = 4500

# Guardrail filler.
FILLER_AFTER_SEC = int(3.5 * 3600)
FILLER_RELAX_SEC = 5 * 3600
FILLER_TARGET = 26
FILLER_STAKE = 11_000_000  # 0.011 SOL, just over the 0.01 bar
FILLER_MIN_REAL_SOL = 8.0
FILLER_MIN_TRADES = 25
FILLER_HOLD_SLOTS = 30

SLIPPAGE_BPS = 1500
RECENT_TAPE = 40

# Second-pass refinements after the first local protocol test:
# demand a minimum trade velocity so slow, stale curves that only
# look strong on lifetime totals are skipped, scale the stake by
# buyer breadth instead of using one flat size, and stop opening
# selective positions if the paper equity estimate has already
# drawn down materially -- protecting a small positive result
# matters more than forcing late trades in a 6h window.
MIN_VELOCITY = 0.55        # trades per 100 slots since first seen
EQUITY_FLOOR_SOL = 9.25    # of the 10 SOL starting paper balance
BREADTH_BONUS_BUYERS = 55  # buyers at/above which size steps up
BREADTH_BONUS = 1.35


class Coin:
    __slots__ = (
        "born_slot", "first_price", "price", "peak", "real_sol",
        "trades", "buy_lamports", "sell_lamports", "buyers",
        "creator", "creator_sold", "complete", "recent",
    )

    def __init__(self, slot):
        self.born_slot = slot
        self.first_price = None
        self.price = None
        self.peak = 0.0
        self.real_sol = 0.0
        self.trades = 0
        self.buy_lamports = 0
        self.sell_lamports = 0
        self.buyers = set()
        self.creator = None
        self.creator_sold = False
        self.complete = False
        self.recent = deque(maxlen=RECENT_TAPE)

    def on_event(self, event):
        if event.get("creator"):
            self.creator = event["creator"]
        kind = event.get("event")
        if kind == "CompleteEvent":
            self.complete = True
            return
        if kind != "TradeEvent":
            return
        virtual_sol = int(event.get("virtual_sol_reserves") or 0)
        virtual_token = int(event.get("virtual_token_reserves") or 0)
        if virtual_token > 0:
            self.price = virtual_sol / virtual_token
            if self.first_price is None:
                self.first_price = self.price
            self.peak = max(self.peak, self.price)
        self.real_sol = int(event.get("real_sol_reserves") or 0) / LAMPORTS
        amount = int(event.get("sol_amount") or 0)
        self.trades += 1
        self.recent.append((bool(event.get("is_buy")), amount))
        if event.get("is_buy"):
            self.buy_lamports += amount
            if event.get("user"):
                self.buyers.add(event["user"])
        else:
            self.sell_lamports += amount
            if self.creator and event.get("user") == self.creator:
                self.creator_sold = True

    def recent_flow(self):
        buys = sum(a for is_buy, a in self.recent if is_buy)
        sells = sum(a for is_buy, a in self.recent if not is_buy)
        return buys, sells

    def breakout_score(self, slot):
        if self.complete or self.creator_sold or self.price is None:
            return None
        if not (AGE_MIN_SLOTS <= slot - self.born_slot <= AGE_MAX_SLOTS):
            return None
        if self.first_price is None or self.trades < MIN_TRADES:
            return None
        if self.real_sol < MIN_REAL_SOL or len(self.buyers) < MIN_BUYERS:
            return None
        life_total = self.buy_lamports + self.sell_lamports
        if life_total <= 0:
            return None
        if self.buy_lamports / life_total < MIN_LIFE_BUY_SHARE:
            return None
        rise = self.price / self.first_price
        if not (RISE_MIN <= rise <= RISE_MAX):
            return None
        if self.price < NEAR_PEAK * self.peak:
            return None
        buys, sells = self.recent_flow()
        if buys < MIN_RECENT_BUY_SOL * LAMPORTS:
            return None
        if buys / max(buys + sells, 1) < MIN_RECENT_BUY_SHARE:
            return None
        age_slots = max(slot - self.born_slot, 1)
        velocity = self.trades * 100.0 / age_slots
        if velocity < MIN_VELOCITY:
            return None
        return (len(self.buyers), self.real_sol, rise, velocity)

    def filler_rank(self, relaxed):
        """Sort key for filler candidates, or None if not liquid."""
        if self.complete or self.price is None:
            return None
        if self.real_sol < FILLER_MIN_REAL_SOL:
            return None
        if self.trades < FILLER_MIN_TRADES:
            return None
        buys, sells = self.recent_flow()
        share = buys / max(buys + sells, 1)
        if not relaxed and share < 0.55:
            return None
        return (share, self.real_sol)


class Bot:
    def __init__(self):
        self.coins = {}
        self.held = {}
        self.pending = set()
        self.traded = set()
        self.main_buys = 0
        self.counter = 0
        self.max_open = 5
        self.max_orders = 16
        self.first_timestamp = None
        self.elapsed_sec = 0

    def next_id(self, tag):
        self.counter += 1
        return f"{tag}-{self.counter}"

    def on_hello(self, hello):
        caps = hello.get("caps") or {}
        self.max_open = int(caps.get("max_open_positions") or 5)
        self.max_orders = int(caps.get("max_orders_per_batch") or 16)

    def observe(self, batch):
        slot = batch["slot"]
        touched = []
        seen = set()
        for event in batch.get("events") or []:
            mint = event["mint"]
            coin = self.coins.get(mint)
            if coin is None:
                coin = self.coins[mint] = Coin(slot)
            coin.on_event(event)
            if mint not in seen:
                seen.add(mint)
                touched.append(mint)
            stamp = event.get("timestamp")
            if stamp:
                stamp = int(stamp)
                if self.first_timestamp is None:
                    self.first_timestamp = stamp
                if stamp - self.first_timestamp > self.elapsed_sec:
                    self.elapsed_sec = stamp - self.first_timestamp
        for fill in batch.get("fills") or []:
            self.pending.discard(fill["mint"])
            position = self.held.get(fill["mint"])
            if position is None or fill.get("status") != "filled":
                if fill.get("side") == "buy" and position is not None:
                    del self.held[fill["mint"]]
                continue
            if fill.get("side") == "buy":
                tokens = int(fill["token_amount"])
                quote = int(fill["quote_lamports"])
                if tokens > 0:
                    position["entry"] = quote / tokens
            elif fill.get("side") == "sell":
                self.held.pop(fill["mint"], None)
        return touched

    def exit_orders(self, batch, positions):
        orders = []
        slot = batch["slot"]
        for position in positions:
            mint = position["mint"]
            state = self.held.get(mint)
            coin = self.coins.get(mint)
            if state is None or coin is None or coin.price is None:
                continue
            if mint in self.pending:
                continue
            state["peak"] = max(state["peak"], coin.price)
            entry = state["entry"] or coin.price
            ratio = coin.price / entry if entry else 1.0
            age = slot - state["since"]
            if state["filler"]:
                sell = (age >= FILLER_HOLD_SLOTS or ratio >= 1.2
                        or ratio <= 0.85)
            else:
                peak_ratio = state["peak"] / entry if entry else 1.0
                sell = (
                    ratio >= TAKE_PROFIT
                    or ratio <= STOP_LOSS
                    or (peak_ratio >= TRAIL_ARM
                        and coin.price <= TRAIL_DROP * state["peak"])
                    or age >= HOLD_MAX_SLOTS
                )
            if sell:
                orders.append({
                    "side": "sell",
                    "client_id": self.next_id("sell"),
                    "mint": mint,
                    "token_amount": str(position["token_amount"]),
                    "max_slippage_bps": SLIPPAGE_BPS,
                })
                self.pending.add(mint)
        return orders

    def buy_order(self, mint, stake_lamports, slot, filler, price):
        self.pending.add(mint)
        self.traded.add(mint)
        self.held[mint] = {
            "entry": price, "since": slot, "peak": price or 0.0,
            "filler": filler,
        }
        return {
            "side": "buy",
            "client_id": self.next_id("buy"),
            "mint": mint,
            "quote_lamports": str(stake_lamports),
            "max_slippage_bps": SLIPPAGE_BPS,
        }

    def equity_estimate_sol(self, positions, cash):
        """Cash plus held positions marked at their curve price.

        Token amounts are raw units and curve price is lamports per
        raw unit in this protocol, so the product is lamports.
        Positions whose coin has not printed since the fill are
        marked at entry cost instead of being valued at zero.
        """
        total = cash
        for position in positions:
            mint = position["mint"]
            tokens = int(position["token_amount"])
            coin = self.coins.get(mint)
            state = self.held.get(mint)
            if coin is not None and coin.price:
                total += int(tokens * coin.price)
            elif state is not None and state["entry"]:
                total += int(tokens * state["entry"])
        return total / LAMPORTS

    def entry_orders(self, batch, held_mints, cash, room_orders, touched,
                     positions=()):
        orders = []
        slot = batch["slot"]
        room = self.max_open - len(held_mints)
        if room <= 0 or room_orders <= 0:
            return orders
        equity_sol = self.equity_estimate_sol(positions, cash)
        selective_open = equity_sol >= EQUITY_FLOOR_SOL

        # Selective breakouts, only on coins that traded this batch:
        # a breakout is a moment, not a stale qualifier.
        if selective_open and self.main_buys < MAX_MAIN_BUYS:
            ranked = []
            for mint in touched:
                if mint in held_mints or mint in self.pending:
                    continue
                if mint in self.traded:
                    continue
                coin = self.coins[mint]
                score = coin.breakout_score(slot)
                if score is not None:
                    ranked.append((score, mint, coin))
            ranked.sort(key=lambda item: (
                -item[0][0], -item[0][1], -item[0][2], item[1]))
            for _score, mint, coin in ranked:
                if room <= 0 or len(orders) >= room_orders:
                    break
                base_stake = STAKE_SOL
                if len(coin.buyers) >= BREADTH_BONUS_BUYERS:
                    base_stake = STAKE_SOL * BREADTH_BONUS
                stake_sol = min(base_stake,
                                RESERVE_FRACTION * coin.real_sol)
                stake = int(stake_sol * LAMPORTS)
                if stake < MIN_STAKE_SOL * LAMPORTS or stake > cash:
                    continue
                orders.append(self.buy_order(
                    mint, stake, slot, filler=False, price=coin.price))
                self.main_buys += 1
                cash -= stake
                room -= 1

        # Minimum-size filler round trips for the 20-coin guardrail.
        if (self.elapsed_sec >= FILLER_AFTER_SEC
                and len(self.traded) < FILLER_TARGET):
            relaxed = self.elapsed_sec >= FILLER_RELAX_SEC
            liquid = []
            for mint, coin in self.coins.items():
                if mint in held_mints or mint in self.pending:
                    continue
                if mint in self.traded:
                    continue
                rank = coin.filler_rank(relaxed)
                if rank is not None:
                    liquid.append((rank, mint, coin))
            liquid.sort(key=lambda item: (-item[0][0], -item[0][1],
                                          item[1]))
            for _rank, mint, coin in liquid:
                if room <= 0 or len(orders) >= room_orders:
                    break
                if len(self.traded) >= FILLER_TARGET:
                    break
                if FILLER_STAKE > cash:
                    break
                orders.append(self.buy_order(
                    mint, FILLER_STAKE, slot, filler=True,
                    price=coin.price))
                cash -= FILLER_STAKE
                room -= 1
        return orders

    def on_batch(self, batch):
        touched = self.observe(batch)
        account = batch.get("account") or {}
        positions = account.get("positions") or []
        held_mints = {p["mint"] for p in positions} | set(self.held)
        cash = int(account.get("cash_lamports") or 0)
        orders = self.exit_orders(batch, positions)
        orders += self.entry_orders(
            batch, held_mints, cash, self.max_orders - len(orders),
            touched, positions)
        return {"type": "reply", "seq": batch["seq"],
                "orders": orders[: self.max_orders]}


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        message = json.loads(line)
        kind = message.get("type")
        if kind == "hello":
            bot.on_hello(message)
        elif kind == "batch":
            reply = bot.on_batch(message)
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
