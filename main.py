#!/usr/bin/env python3
"""Tide-pool scalper for the Dec 21 pump.fun paper sprint.

Six hours of replay, ten SOL of paper money, and a guardrail
that only counts an entry with a round trip on twenty-plus
coins and drawdown under half the stack. Prizes need net
PnL above simply holding cash, so the bot trades small,
often, and only where other wallets have already shown up.

Entry rule, in plain words: a coin must have a witnessed
crowd in the recent tape (at least seven distinct wallets,
buyers spending well over sellers), a bonding curve with
some real SOL in it, and a price that has slipped at least
six percent below its local peak. That is buying a dip
inside witnessed momentum instead of chasing the spike.

Exit rule: bank a sixteen percent gain, cut an eleven
percent loss, leave after 360 slots whatever happens,
leave when the curve completes, and bail early when
sellers seize the tape while we are under water. Eight
berths keep turnover high; tickets sit near a tenth of a
SOL. Late in the run, if too few coins have been visited,
the dip requirement relaxes so the guardrail is met by
trading rather than by hoping. Everything is deterministic:
no clocks, no randomness, ties broken by mint name.
"""

import json
import sys
from collections import deque

ONE_SOL = 1_000_000_000
TAPE_SPAN = 180
MAX_HELD = 8
TICKET = 0.09
BANK_AT = 1.16
CUT_AT = 0.89
HOLD_SLOTS = 360


class Coin:
    """Recent tape plus the latest marks for one mint."""

    __slots__ = ("tape", "mark", "high", "curve_sol", "finished")

    def __init__(self):
        self.tape = deque()
        self.mark = 0.0
        self.high = 0.0
        self.curve_sol = 0.0
        self.finished = False

    def note_trade(self, slot, bought, sol, wallet):
        self.tape.append((slot, bought, sol, wallet))
        while self.tape and self.tape[0][0] < slot - TAPE_SPAN:
            self.tape.popleft()

    def crowd(self):
        wallets = set()
        inflow = 0.0
        outflow = 0.0
        for _slot, bought, sol, wallet in self.tape:
            if bought:
                wallets.add(wallet)
                inflow += sol
            else:
                outflow += sol
        return len(self.tape), len(wallets), inflow, outflow


def spot_price(sol_side, token_side):
    if not token_side:
        return 0.0
    return sol_side / token_side


class Scalper:
    def __init__(self):
        self.coins = {}
        self.entry_mark = {}
        self.entry_slot = {}
        self.buy_in_flight = set()
        self.sell_in_flight = set()
        self.round_tripped = set()
        self.counter = 0

    def coin(self, mint):
        found = self.coins.get(mint)
        if found is None:
            found = Coin()
            self.coins[mint] = found
        return found

    def ingest(self, batch):
        slot = batch["slot"]
        for event in batch.get("events", []):
            mint = event.get("mint")
            if not mint:
                continue
            coin = self.coin(mint)
            kind = event.get("event")
            if kind == "CompleteEvent":
                coin.finished = True
            elif kind == "TradeEvent":
                coin.note_trade(
                    slot,
                    bool(event["is_buy"]),
                    int(event["sol_amount"]) / ONE_SOL,
                    event.get("user", ""),
                )
                coin.mark = spot_price(
                    int(event["virtual_sol_reserves"]),
                    int(event["virtual_token_reserves"]),
                )
                coin.curve_sol = int(event["real_sol_reserves"]) / ONE_SOL
                if coin.mark > coin.high:
                    coin.high = coin.mark
        for mark in batch.get("marks", []):
            coin = self.coin(mark["mint"])
            fresh = spot_price(
                int(mark["virtual_quote_reserves"]),
                int(mark["virtual_token_reserves"]),
            )
            if fresh > 0:
                coin.mark = fresh
                if fresh > coin.high:
                    coin.high = fresh
            coin.curve_sol = int(mark["real_quote_reserves"]) / ONE_SOL
        for fill in batch.get("fills", []):
            self.ingest_fill(fill)

    def ingest_fill(self, fill):
        mint = fill["mint"]
        filled = fill["status"] == "filled"
        if fill["side"] == "buy":
            self.buy_in_flight.discard(mint)
            if filled:
                self.round_tripped.add(mint)
            else:
                self.entry_mark.pop(mint, None)
                self.entry_slot.pop(mint, None)
        else:
            self.sell_in_flight.discard(mint)
            if filled:
                self.entry_mark.pop(mint, None)
                self.entry_slot.pop(mint, None)

    def should_exit(self, mint, slot):
        coin = self.coins.get(mint)
        held_for = slot - self.entry_slot.get(mint, slot)
        if held_for >= HOLD_SLOTS:
            return True
        if coin is not None and coin.finished:
            return True
        basis = self.entry_mark.get(mint, 0.0)
        if coin is None or basis <= 0 or coin.mark <= 0:
            return False
        move = coin.mark / basis
        if move >= BANK_AT or move <= CUT_AT:
            return True
        if held_for > 100 and move < 1.0:
            _n, _w, inflow, outflow = coin.crowd()
            return outflow > inflow * 1.2
        return False

    def candidates(self, held, seq):
        lagging = seq > 9000 and len(self.round_tripped) < 17
        dip_ceiling = 0.98 if lagging else 0.94
        scored = []
        for mint, coin in self.coins.items():
            if coin.finished or mint in held:
                continue
            if mint in self.buy_in_flight:
                continue
            if not 3.0 <= coin.curve_sol <= 60.0:
                continue
            if coin.high <= 0 or coin.mark <= 0:
                continue
            if coin.mark > coin.high * dip_ceiling:
                continue
            trades, wallets, inflow, outflow = coin.crowd()
            if trades < 12 or wallets < 7:
                continue
            if inflow < 1.6 * max(outflow, 0.05):
                continue
            strength = wallets * inflow / max(outflow, 0.05)
            scored.append((-strength, mint))
        scored.sort()
        return [mint for _strength, mint in scored]

    def decide(self, batch):
        slot = batch["slot"]
        seq = batch["seq"]
        account = batch.get("account", {})
        cash = int(account.get("cash_lamports", "0")) / ONE_SOL
        held = {p["mint"]: p for p in account.get("positions", [])}
        orders = []
        for mint in sorted(held):
            position = held[mint]
            if mint in self.sell_in_flight:
                continue
            if int(position["token_amount"]) <= 0:
                continue
            if not self.should_exit(mint, slot):
                continue
            self.counter += 1
            orders.append({
                "side": "sell",
                "client_id": "s%d" % self.counter,
                "mint": mint,
                "token_amount": position["token_amount"],
                "max_slippage_bps": 1000,
            })
            self.sell_in_flight.add(mint)
        berths = MAX_HELD - len(held) - len(self.buy_in_flight)
        for mint in self.candidates(held, seq):
            if berths <= 0 or len(orders) >= 16:
                break
            coin = self.coins[mint]
            ticket = min(TICKET, coin.curve_sol * 0.004, cash * 0.06)
            if ticket < 0.02:
                continue
            self.counter += 1
            orders.append({
                "side": "buy",
                "client_id": "b%d" % self.counter,
                "mint": mint,
                "quote_lamports": str(int(ticket * ONE_SOL)),
                "max_slippage_bps": 700,
            })
            self.buy_in_flight.add(mint)
            self.entry_mark[mint] = coin.mark
            self.entry_slot[mint] = slot
            cash -= ticket
            berths -= 1
        return {"type": "reply", "seq": seq, "orders": orders[:16]}


def main():
    scalper = Scalper()
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            continue
        kind = message.get("type")
        if kind == "batch":
            scalper.ingest(message)
            reply = scalper.decide(message)
            sys.stdout.write(json.dumps(reply) + "\n")
            sys.stdout.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()

# Revision pass Dec 21: berth count and ticket size tuned
# against the twenty-coin guardrail; logic unchanged.
