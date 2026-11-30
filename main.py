#!/usr/bin/env python3
"""Breakout trader for the make.fun BTC race (agent-fun/bars-replay/v1).

Strategy, in plain words: Bitcoin's 1-minute bars are mostly noise, and a
full-size round trip costs about 44 bps here (4 bps fee + 2 bps slippage +
~16 bps of price impact each way at this pool's depth), so the bot trades
rarely, in half size, and only when the market proves it is moving. It buys
60% of its cash when the latest close prints a new 120-minute high, then
rides the move until the close falls back to a new 120-minute low or gives
back 1.2% from its peak. It never buys in the last 60 bars (no time left to
exit cleanly) and it stops opening new trades after a 5% equity drawdown.

Only the standard library is used. The bot reads the bar time from each
batch, never the wall clock, and takes no randomness at all, so two runs on
the same window answer byte for byte. It speaks the line protocol directly:
one JSON line in per batch on stdin, exactly one reply line out on stdout.
"""

import json
import sys

PROTOCOL = "agent-fun/bars-replay/v1"
SYMBOL = "CBBTC"

# Strategy constants, tuned on the published dev window and checked on its
# two halves so the numbers are not fitted to one lucky swing.
LOOKBACK = 120          # minutes: a new high/low over this window is a breakout
SIZE_FRACTION = 0.60    # of cash committed per entry: halves the price impact
TRAIL_BPS = 120         # sell when the close falls this far below its peak
MAX_SLIPPAGE_BPS = 200  # reject a fill that moved this far past the close
NO_BUY_LAST_BARS = 60   # do not open a trade this close to the end
HALT_DRAWDOWN_BPS = 500  # stop opening trades after this equity drawdown
MIN_NOTIONAL = 1_000_000  # 1 USDC, in quote units


class Bot:
    """Holds the running state: closes seen, cash, position, peak equity."""

    def __init__(self, hello):
        self.hello = hello
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.peak_equity = self.cash
        self.position_qty = 0
        self.closes = []        # float closes, one per bar, in order
        self.peak_close = 0.0   # highest close since the current entry
        self.halted = False     # drawdown guard tripped: no new entries
        self.batches = 0        # batches answered so far
        self.next_id = 1
        self.warmup_bars = hello.get("warmup_bars", 0)
        sym = next(s for s in hello["symbols"] if s["symbol"] == SYMBOL)
        self.price_scale = sym["price_scale"]

    def price(self, raw):
        """A raw integer price at the symbol's scale, as a float in USDC."""
        return int(raw) / (10 ** self.price_scale)

    def fresh_id(self):
        cid = "o%d" % self.next_id
        self.next_id += 1
        return cid

    def apply_batch(self, batch):
        """Fold a batch in: the new bar, the account, the fills."""
        self.batches += 1
        for bar in batch["bars"]:
            if bar["symbol"] == SYMBOL:
                self.closes.append(self.price(bar["c"]))
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.position_qty = 0
        for pos in account["positions"]:
            if pos["symbol"] == SYMBOL:
                self.position_qty = int(pos["qty"])
        if self.equity > self.peak_equity:
            self.peak_equity = self.equity
        if self.position_qty > 0 and self.closes:
            if self.closes[-1] > self.peak_close:
                self.peak_close = self.closes[-1]
        if self.peak_equity > 0:
            drawdown_bps = (self.peak_equity - self.equity) * 10000 // self.peak_equity
            if drawdown_bps > HALT_DRAWDOWN_BPS:
                self.halted = True

    def decide(self, seq):
        """The orders for this batch: at most one buy or one sell."""
        if self.warmup_bars and seq < self.warmup_bars:
            return []
        if len(self.closes) < LOOKBACK + 1:
            return []
        close = self.closes[-1]
        window = self.closes[-(LOOKBACK + 1):-1]
        if self.position_qty == 0:
            if self.halted:
                return []
            if self.batches >= 1440 - NO_BUY_LAST_BARS:
                return []
            if close >= max(window):
                notional = int(self.cash * SIZE_FRACTION)
                if notional < MIN_NOTIONAL:
                    return []
                if notional > self.cash:
                    notional = self.cash
                self.peak_close = close
                return [{
                    "side": "buy",
                    "client_id": self.fresh_id(),
                    "symbol": SYMBOL,
                    "notional_quote_units": str(notional),
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                }]
            return []
        # Holding: exit on a new 120-minute low or a 1.2% pullback off the peak.
        trail_hit = (
            self.peak_close > 0
            and (self.peak_close - close) * 10000 > TRAIL_BPS * self.peak_close
        )
        if close <= min(window) or trail_hit:
            return [{
                "side": "sell",
                "client_id": self.fresh_id(),
                "symbol": SYMBOL,
                "qty": str(self.position_qty),
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            }]
        return []


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            if msg.get("protocol") != PROTOCOL:
                raise SystemExit("unexpected protocol: %r" % msg.get("protocol"))
            bot = Bot(msg)
        elif kind == "batch":
            bot.apply_batch(msg)
            orders = bot.decide(msg["seq"])
            reply = json.dumps(
                {"type": "reply", "seq": msg["seq"], "orders": orders},
                separators=(",", ":"),
            )
            out.write(reply + "\n")
            out.flush()
        elif kind == "done":
            return 0
        else:
            raise SystemExit("unknown message type: %r" % kind)
    raise SystemExit("input ended before done")


if __name__ == "__main__":
    sys.exit(main())
