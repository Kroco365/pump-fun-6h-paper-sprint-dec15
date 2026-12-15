#!/usr/bin/env python3
"""Deterministic pump.fun paper-trading bot (agent-fun/replay/v2).

Protocol: the harness sends a hello line, then one batch per slot with
events, marks, fills and the account; the bot answers each batch with a
reply echoing its seq and carrying orders. Orders decided in one batch
fill two slots later, so every size below keeps a margin under the
1%-of-real-reserves order cap.

Strategy shape: hot, liquid coins only. A coin must have traded a lot
while still young, reached at least twice its launch price, pulled back
12-45% from that peak, and started bouncing off the trough with buyers
dominating recent flow. One buy per coin, no averaging down. Exits are
a take-profit, a stop-loss, a trailing stop once in profit, and a time
stop. Everything is a pure function of the input stream: no clock, no
randomness, no network.
"""
import sys
import json
from collections import deque

LAMPORTS = 1_000_000_000
LAUNCH_PRICE = 30_000_000_000 / 1_073_000_000_000_000  # virtual SOL / virtual tokens at create

# Entry filters
MIN_TRADES = 55
MAX_AGE_SLOTS = 350
MIN_REAL_SOL = 10.0
MAX_REAL_SOL = 40.0
MIN_MULT = 1.2
MAX_MULT = 12.0
MIN_PEAK_MULT = 2.0
DD_MIN = 0.12
DD_MAX = 0.45
MIN_BOUNCE = 0.08
RECENT_WINDOW = 600
MIN_RECENT = 5
MIN_BUYERS = 3
MIN_BUY_SHARE = 0.55
# Sizing / exits
SIZE_MAX_SOL = 0.40
SIZE_FRAC_OF_REAL = 0.008
SELL_FRAC_OF_REAL = 0.008
MIN_BUY_SOL = 0.015
SELL_RETRY_SLOTS = 20
# Equity guard: a prize needs net PnL above zero, so once enough round
# trips are banked for the guardrails, a deep drawdown stops new
# entries instead of digging further.
EQUITY_STOP_SOL = 9.55
EQUITY_HALVE_SOL = 0.0
EQUITY_GUARD_MIN_TRADED = 25
TAKE_PROFIT = 0.35
STOP_LOSS = 0.18
TRAIL_ACTIVATE = 0.08
TRAIL_DROP = 0.08
HOLD_SLOTS = 500
SLIPPAGE_BPS = 1000


class Coin:
    __slots__ = ("create_slot", "vs", "vt", "real", "peak", "trough",
                 "trades", "recent", "complete", "last_slot")

    def __init__(self, slot):
        self.create_slot = slot
        self.vs = 30_000_000_000
        self.vt = 1_073_000_000_000_000
        self.real = 0
        self.peak = LAUNCH_PRICE
        self.trough = LAUNCH_PRICE
        self.trades = 0
        self.recent = deque()
        self.complete = False
        self.last_slot = slot

    def price(self):
        return self.vs / self.vt if self.vt else 0.0


class Bot:
    def __init__(self):
        self.coins = {}
        self.positions = {}   # mint -> dict(entry_price, entry_slot, peak)
        self.pending = {}     # client_id -> (side, mint, decided_slot)
        self.pending_mints = {}  # mint -> side
        self.traded = set()
        self.counter = 0
        self.max_open = 5
        self.max_orders = 16

    def next_id(self, side):
        self.counter += 1
        return "%s%d" % (side[0], self.counter)

    def on_hello(self, msg):
        caps = msg.get("caps") or {}
        self.max_open = int(caps.get("max_open_positions", 5))
        self.max_orders = int(caps.get("max_orders_per_batch", 16))

    def coin(self, mint, slot):
        c = self.coins.get(mint)
        if c is None:
            c = Coin(slot)
            self.coins[mint] = c
        return c

    def apply_event(self, e, slot):
        mint = e.get("mint")
        if not mint:
            return None
        c = self.coin(mint, slot)
        kind = e.get("event")
        if kind == "CreateEvent":
            c.create_slot = slot
            c.vs = int(e["virtual_sol_reserves"])
            c.vt = int(e["virtual_token_reserves"])
            c.real = 0
        elif kind == "CompleteEvent":
            c.complete = True
        elif kind == "TradeEvent":
            c.vs = int(e["virtual_sol_reserves"])
            c.vt = int(e["virtual_token_reserves"])
            c.real = int(e["real_sol_reserves"])
            c.trades += 1
            c.last_slot = slot
            c.recent.append((slot, bool(e["is_buy"]),
                             int(e["sol_amount"]) / LAMPORTS, e.get("user", "")))
            while c.recent and c.recent[0][0] < slot - RECENT_WINDOW:
                c.recent.popleft()
            p = c.price()
            if p > c.peak:
                c.peak = p
                c.trough = p
            elif p < c.trough:
                c.trough = p
        return mint

    def apply_fills(self, fills):
        for f in fills or []:
            cid = f.get("client_id", "")
            mint = f.get("mint", "")
            pend = self.pending.pop(cid, None)
            if pend is not None and self.pending_mints.get(mint) == pend[0]:
                del self.pending_mints[mint]
            if f.get("status") != "filled":
                if f.get("side") == "sell" and mint in self.positions:
                    self.positions[mint]["sell_rejected"] = True
                continue
            c = self.coins.get(mint)
            price = c.price() if c else 0.0
            if f.get("side") == "buy":
                self.traded.add(mint)
                if mint not in self.positions:
                    # The fill itself prices the entry exactly:
                    # lamports paid into the curve per token unit.
                    toks = int(f.get("token_amount", 0))
                    quote = int(f.get("quote_lamports", 0))
                    entry = quote / toks if toks and quote else price
                    self.positions[mint] = {
                        "entry_price": entry,
                        "entry_slot": int(f.get("slot", 0)),
                        "peak": max(entry, price),
                    }
            elif f.get("side") == "sell":
                # Position removal is reconciled from the account below;
                # a partial sell keeps the original entry reference.
                pass

    def reconcile(self, account, slot):
        held = {}
        for p in (account or {}).get("positions") or []:
            held[p["mint"]] = int(p["token_amount"])
        for mint in list(self.positions):
            if mint not in held:
                del self.positions[mint]
        for mint in held:
            if mint not in self.positions:
                c = self.coins.get(mint)
                price = c.price() if c else 0.0
                self.positions[mint] = {"entry_price": price,
                                        "entry_slot": slot, "peak": price}
                self.traded.add(mint)
        return held

    def exit_orders(self, slot, held):
        orders = []
        for mint in sorted(self.positions):
            if mint in self.pending_mints:
                continue
            c = self.coins.get(mint)
            if c is None or c.complete:
                continue
            pos = self.positions[mint]
            if slot - pos.get("last_sell_slot", -10**9) < SELL_RETRY_SLOTS \
                    and pos.get("sell_rejected"):
                continue
            price = c.price()
            if price <= 0 or pos["entry_price"] <= 0:
                continue
            pos["peak"] = max(pos["peak"], price)
            ret = price / pos["entry_price"] - 1.0
            age = slot - pos["entry_slot"]
            sell = (
                ret >= TAKE_PROFIT
                or ret <= -STOP_LOSS
                or (pos["peak"] / pos["entry_price"] - 1.0 >= TRAIL_ACTIVATE
                    and price <= pos["peak"] * (1.0 - TRAIL_DROP))
                or age >= HOLD_SLOTS
            )
            if not sell:
                continue
            tokens = held.get(mint, 0)
            if tokens <= 0:
                continue
            # Keep the sell's SOL value under the real-reserve cap; a
            # partial sell is re-decided on a later batch.
            cap_sol = SELL_FRAC_OF_REAL * c.real / LAMPORTS
            value_sol = tokens * price / LAMPORTS
            if value_sol > cap_sol:
                tokens = int(tokens * cap_sol / value_sol) if cap_sol > 0 else 0
            if tokens <= 0:
                continue
            # A dust piece (real reserves have collapsed) cannot fill
            # usefully and only spams rejected orders; wait and retry
            # on the cooldown in case liquidity comes back.
            if tokens * price / LAMPORTS < 0.00005:
                pos["sell_rejected"] = True
                pos["last_sell_slot"] = slot
                continue
            pos["last_sell_slot"] = slot
            pos["sell_rejected"] = False
            cid = self.next_id("sell")
            orders.append({"side": "sell", "client_id": cid, "mint": mint,
                           "token_amount": str(tokens),
                           "max_slippage_bps": SLIPPAGE_BPS})
            self.pending[cid] = ("sell", mint, slot)
            self.pending_mints[mint] = "sell"
        return orders

    def equity_sol(self, account, held):
        cash = int((account or {}).get("cash_lamports", 10 * LAMPORTS))
        total = cash / LAMPORTS
        for mint, tokens in held.items():
            c = self.coins.get(mint)
            if c is None:
                continue
            total += tokens * c.price() / LAMPORTS
        return total

    def entry_orders(self, slot, touched, room, equity=10.0):
        if room <= 0:
            return []
        if equity < EQUITY_STOP_SOL and len(self.traded) >= EQUITY_GUARD_MIN_TRADED:
            return []
        size_scale = 0.5 if equity < EQUITY_HALVE_SOL else 1.0
        cands = []
        for mint in touched:
            if mint in self.positions or mint in self.pending_mints:
                continue
            if mint in self.traded:
                continue
            c = self.coins[mint]
            if c.complete or c.trades < MIN_TRADES:
                continue
            if slot - c.create_slot > MAX_AGE_SLOTS:
                continue
            real_sol = c.real / LAMPORTS
            if real_sol < MIN_REAL_SOL or real_sol > MAX_REAL_SOL:
                continue
            price = c.price()
            mult = price / LAUNCH_PRICE
            if mult < MIN_MULT or mult > MAX_MULT:
                continue
            if c.peak / LAUNCH_PRICE < MIN_PEAK_MULT:
                continue
            drawdown = 1.0 - price / c.peak if c.peak else 0.0
            if drawdown < DD_MIN or drawdown > DD_MAX:
                continue
            bounce = price / c.trough - 1.0 if c.trough else 0.0
            if bounce < MIN_BOUNCE:
                continue
            while c.recent and c.recent[0][0] < slot - RECENT_WINDOW:
                c.recent.popleft()
            if len(c.recent) < MIN_RECENT:
                continue
            buy_sol = 0.0
            sell_sol = 0.0
            buyers = set()
            for _, is_buy, sol, user in c.recent:
                if is_buy:
                    buy_sol += sol
                    buyers.add(user)
                else:
                    sell_sol += sol
            if len(buyers) < MIN_BUYERS:
                continue
            if buy_sol < MIN_BUY_SHARE * (buy_sol + sell_sol):
                continue
            cands.append((-(buy_sol - sell_sol), mint))
        cands.sort()
        orders = []
        for _, mint in cands[:room]:
            c = self.coins[mint]
            amt = size_scale * min(SIZE_MAX_SOL,
                                   SIZE_FRAC_OF_REAL * c.real / LAMPORTS)
            if amt < MIN_BUY_SOL:
                continue
            cid = self.next_id("buy")
            orders.append({"side": "buy", "client_id": cid, "mint": mint,
                           "quote_lamports": str(int(amt * LAMPORTS)),
                           "max_slippage_bps": SLIPPAGE_BPS})
            self.pending[cid] = ("buy", mint, slot)
            self.pending_mints[mint] = "buy"
        return orders

    def on_batch(self, msg):
        slot = int(msg.get("slot", 0))
        touched = []
        seen = set()
        for e in msg.get("events") or []:
            mint = self.apply_event(e, slot)
            if mint and mint not in seen:
                seen.add(mint)
                touched.append(mint)
        for mark in msg.get("marks") or []:
            c = self.coin(mark["mint"], slot)
            c.vs = int(mark["virtual_quote_reserves"])
            c.vt = int(mark["virtual_token_reserves"])
            c.real = int(mark["real_quote_reserves"])
        self.apply_fills(msg.get("fills"))
        held = self.reconcile(msg.get("account"), slot)
        # Drop stale pending orders whose fill report never arrived.
        for cid, (side, mint, decided) in list(self.pending.items()):
            if slot - decided > 60:
                del self.pending[cid]
                if self.pending_mints.get(mint) == side:
                    del self.pending_mints[mint]
        orders = self.exit_orders(slot, held)
        pending_buys = sum(1 for s in self.pending_mints.values() if s == "buy")
        room = self.max_open - len(self.positions) - pending_buys
        equity = self.equity_sol(msg.get("account"), held)
        orders += self.entry_orders(slot, touched, room, equity)
        return orders[: self.max_orders]


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot.on_hello(msg)
        elif kind == "batch":
            orders = bot.on_batch(msg)
            out.write(json.dumps({"type": "reply", "seq": msg.get("seq", 0),
                                  "orders": orders}) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
