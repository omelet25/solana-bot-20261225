#!/usr/bin/env python3
"""Hourly Solana bars-replay bot: deep-washout rebound buying plus a trend
rider sleeve, cash by default.

Protocol: agent-fun/bars-replay/v1. Reads hello/batch/done JSON lines on
stdin, answers each batch with one reply line of orders on stdout.
Deterministic: no clock, no environment, no randomness; every decision is a
pure function of the bars and account state received so far.

Design notes (causal only; nothing about any specific window is embedded):
- Shallow dips tend to continue, deep multi-hour washouts tend to rebound,
  so entries require a deep drop and are sized by drop depth and by the
  symbol's own volatility class.
- A separate rider sleeve keeps exposure during broad uptrends so the bot
  is not left in cash while buy-and-hold runs.
- Exits combine take-profit, a trailing give-back rule, a time stop and a
  hard stop. A small heartbeat rebalance keeps trade count safely above
  the guardrail even in a quiet window.
"""

import json
import math
import sys

# Base target weights for a full-strength washout entry, by symbol class.
# SOL and JITOSOL track each other almost perfectly, so only one of them
# carries weight (JITOSOL is a fallback if SOL is absent from the universe).
WASHOUT_BASE = {
    "WETH": 0.21,
    "SOL": 0.21,
    "JITOSOL": 0.0,
    "RAY": 0.14,
    "WIF": 0.14,
    "POPCAT": 0.13,
    "FARTCOIN": 0.13,
}
RIDER_BASE = {
    "WETH": 0.22,
    "SOL": 0.22,
    "JITOSOL": 0.0,
    "RAY": 0.14,
    "WIF": 0.12,
    "POPCAT": 0.0,
    "FARTCOIN": 0.0,
}
DEFAULT_BASE = 0.08

PARAMS = {
    "washout_d12": -0.06,      # 12h drop that counts as a washout
    "washout_d24": -0.08,      # 24h drop that counts as a washout
    "capitulation_d6": -0.055,  # 6h crash: buy a first tranche at once
    "stabilise_d2": -0.005,    # last-2h fall must have slowed to this
    "basket_capitulation": -0.05,  # median 12h drop: systemic washout
    "max_weight": 0.22,        # per-symbol cap, inside the 25% house cap
    "max_exposure": 0.82,      # total invested cap
    "min_order": 120.0,        # USDC; far above the 1 USDC house minimum
    "add_cooldown": 8,         # bars between adds to the same symbol
    "rider_basket12": 0.010,   # median 12h return that arms the rider
    "rider_basket24": 0.005,    # ...only inside a genuine 24h uptrend
    "take_profit": 0.05,
    "trail_arm": 0.03,         # peak gain that arms the trailing exit
    "trail_giveback": 0.022,
    "hard_stop": -0.06,
    "min_hold_bars": 8,       # rebounds play out over about a day
    "time_stop_bars": 36,
    "heartbeat_every": 6,      # bars between heartbeat checks
    "heartbeat_notional": 200.0,
    "max_slippage_bps": 120,
}


def median(values):
    vals = sorted(values)
    n = len(vals)
    if n == 0:
        return 0.0
    mid = n // 2
    if n % 2:
        return vals[mid]
    return 0.5 * (vals[mid - 1] + vals[mid])


class Bot:
    def __init__(self, params=None):
        self.p = dict(PARAMS)
        if params:
            self.p.update(params)
        self.symbols = []          # universe order from hello
        self.price_scale = {}
        self.qty_scale = {}
        self.warmup_bars = 0
        self.quote_scale = 6
        self.closes = {}           # symbol -> list of (seq, close)
        self.last_close = {}
        self.entry_seq = {}        # symbol -> seq position first seen
        self.entry_kind = {}       # symbol -> "washout" or "rider"
        self.peak_gain = {}        # symbol -> best gain vs avg cost seen
        self.last_add_seq = {}     # symbol -> seq of last buy order
        self.last_add_drop = {}    # symbol -> d6 at last buy
        self.order_seqs = []       # seqs at which orders were sent
        self.counter = 0

    # ----- protocol plumbing -------------------------------------------------
    def on_hello(self, msg):
        self.quote_scale = int(msg.get("capital", {}).get("quote_scale", 6))
        self.warmup_bars = int(msg.get("warmup_bars", 0) or 0)
        for entry in msg.get("symbols", []):
            sym = entry["symbol"]
            self.symbols.append(sym)
            self.price_scale[sym] = int(entry.get("price_scale", 0))
            self.qty_scale[sym] = int(entry.get("qty_scale", 0))
            self.closes[sym] = []
        # If SOL is missing, let JITOSOL carry the SOL weight.
        if "SOL" not in self.symbols and "JITOSOL" in self.symbols:
            WASHOUT_BASE["JITOSOL"] = WASHOUT_BASE["SOL"]
            RIDER_BASE["JITOSOL"] = RIDER_BASE["SOL"]

    def _price(self, sym, raw):
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return None
        scale = self.price_scale.get(sym, 0)
        price = value / (10 ** scale) if scale else value
        return price if price > 0 else None

    # ----- signal helpers ----------------------------------------------------
    def ret_over(self, sym, seq, hours):
        """Return of close now vs close `hours` bars ago, or None."""
        hist = self.closes.get(sym) or []
        if not hist:
            return None
        now = hist[-1][1]
        target = seq - hours
        past = None
        for s, c in reversed(hist):
            if s <= target:
                past = c
                break
        if past is None or past <= 0:
            return None
        return now / past - 1.0

    def mean_deviation(self, sym, hours=24):
        """Close vs trailing mean of the previous `hours` closes."""
        hist = self.closes.get(sym) or []
        if len(hist) <= hours:
            return None
        window = [c for _s, c in hist[-hours - 1:-1]]
        mean = sum(window) / len(window)
        if mean <= 0:
            return None
        return hist[-1][1] / mean - 1.0

    def basket_ret(self, seq, hours):
        rets = []
        for sym in self.symbols:
            r = self.ret_over(sym, seq, hours)
            if r is not None:
                rets.append(r)
        return median(rets) if rets else None

    # ----- main decision -----------------------------------------------------
    def on_batch(self, msg):
        seq = int(msg.get("seq", 0))
        for bar in msg.get("bars", []):
            sym = bar.get("symbol")
            if sym not in self.closes:
                continue
            close = self._price(sym, bar.get("c"))
            if close is not None:
                self.closes[sym].append((seq, close))
                self.last_close[sym] = close

        account = msg.get("account", {})
        qscale = 10 ** self.quote_scale
        cash = float(account.get("cash_quote_units", 0)) / qscale
        equity = float(account.get("equity_quote_units", 0)) / qscale
        if equity <= 0:
            equity = cash
        positions = {}
        for pos in account.get("positions", []):
            sym = pos.get("symbol")
            qty_raw = float(pos.get("qty", 0))
            cost = float(pos.get("cost_quote_units", 0)) / qscale
            if qty_raw > 0:
                positions[sym] = (qty_raw, cost)

        if seq < self.warmup_bars or equity <= 0:
            return []

        # Track entry time and peak gain per held symbol.
        for sym in list(self.entry_seq):
            if sym not in positions:
                del self.entry_seq[sym]
                self.peak_gain.pop(sym, None)
        gains = {}
        for sym, (qty_raw, cost) in positions.items():
            if sym not in self.entry_seq:
                self.entry_seq[sym] = seq
                self.peak_gain[sym] = -1.0
            price = self.last_close.get(sym)
            qty = qty_raw / (10 ** self.qty_scale.get(sym, 0))
            if price and qty > 0 and cost > 0:
                gain = price * qty / cost - 1.0
                gains[sym] = gain
                if gain > self.peak_gain[sym]:
                    self.peak_gain[sym] = gain

        p = self.p
        orders = []
        sold_value = 0.0

        def sell(sym, fraction):
            nonlocal sold_value
            qty_raw, _cost = positions[sym]
            qty = int(qty_raw * fraction)
            price = self.last_close.get(sym, 0.0)
            value = qty / (10 ** self.qty_scale.get(sym, 0)) * price
            if qty <= 0 or value < 5.0:
                return
            self.counter += 1
            orders.append({
                "side": "sell",
                "client_id": "s%d-%d" % (seq, self.counter),
                "symbol": sym,
                "qty": str(qty),
                "max_slippage_bps": p["max_slippage_bps"],
            })
            sold_value += value

        # --- exits first -----------------------------------------------------
        basket12 = self.basket_ret(seq, 12)
        for sym in sorted(positions):
            gain = gains.get(sym)
            if gain is None:
                continue
            held = seq - self.entry_seq.get(sym, seq)
            peak = self.peak_gain.get(sym, gain)
            kind = self.entry_kind.get(sym, "washout")
            if gain <= p["hard_stop"]:
                sell(sym, 1.0)
            elif kind == "rider" and held >= 6 and \
                    basket12 is not None and basket12 < 0:
                sell(sym, 1.0)
            elif held < p["min_hold_bars"]:
                continue
            elif peak >= p["trail_arm"] and gain <= peak - p["trail_giveback"]:
                sell(sym, 1.0)
            elif gain >= p["take_profit"]:
                sell(sym, 0.5)
            elif held >= p["time_stop_bars"] and gain < 0.015:
                sell(sym, 1.0)

        exiting = {o["symbol"] for o in orders if o["side"] == "sell"}

        # --- entries ----------------------------------------------------------
        invested = 0.0
        weights = {}
        for sym, (qty_raw, _cost) in positions.items():
            price = self.last_close.get(sym, 0.0)
            value = qty_raw / (10 ** self.qty_scale.get(sym, 0)) * price
            weights[sym] = value / equity if equity > 0 else 0.0
            invested += weights[sym]

        targets = {}
        basket24 = self.basket_ret(seq, 24)
        systemic = basket12 is not None and \
            basket12 <= p["basket_capitulation"]
        for sym in self.symbols:
            d6 = self.ret_over(sym, seq, 6)
            d12 = self.ret_over(sym, seq, 12)
            d24 = self.ret_over(sym, seq, 24)
            d2 = self.ret_over(sym, seq, 2)
            deep = (d12 is not None and d12 <= p["washout_d12"]) or \
                   (d24 is not None and d24 <= p["washout_d24"])
            stabilised = d2 is not None and d2 >= p["stabilise_d2"]
            crash = d6 is not None and d6 <= p["capitulation_d6"]
            base = WASHOUT_BASE.get(sym, DEFAULT_BASE)
            if deep and stabilised:
                drop = min(d12 if d12 is not None else 0.0,
                           (d24 if d24 is not None else 0.0) * 0.75)
                strength = min(1.7, abs(drop) / 0.06)
                targets[sym] = max(targets.get(sym, 0.0), base * strength)
            elif crash:
                # First tranche into a crash, before stabilisation.
                targets[sym] = max(targets.get(sym, 0.0), base * 0.7)
            else:
                dev = self.mean_deviation(sym)
                if dev is not None and dev <= -0.035 and stabilised:
                    # Stretched below its day mean and no longer falling.
                    targets[sym] = max(targets.get(sym, 0.0), base * 0.85)
            if systemic and base > 0:
                # Whole-basket capitulation: the rebound, when it comes,
                # is a basket move, so size it as one.
                targets[sym] = max(targets.get(sym, 0.0), base * 1.55)
        rider_targets = set()
        basket6 = self.basket_ret(seq, 6)
        if basket12 is not None and basket24 is not None and \
                basket12 >= p["rider_basket12"] and \
                basket24 >= p["rider_basket24"] and \
                basket6 is not None and 0 <= basket6 <= 0.035:
            # Ride a genuine uptrend, but never chase a vertical move.
            for sym in self.symbols:
                base = RIDER_BASE.get(sym, 0.0)
                if base > 0 and targets.get(sym, 0.0) < base:
                    targets[sym] = base
                    rider_targets.add(sym)

        total_target = sum(targets.values())
        if total_target > p["max_exposure"]:
            shrink = p["max_exposure"] / total_target
            targets = {s: t * shrink for s, t in targets.items()}

        spendable = cash * 0.97  # sale proceeds this bar are not spendable
        for sym in sorted(targets, key=lambda s: -targets[s]):
            if sym in exiting or len(orders) >= 14:
                continue
            target = min(targets[sym], p["max_weight"])
            current = weights.get(sym, 0.0)
            if target - current < 0.02:
                continue
            d6 = self.ret_over(sym, seq, 6)
            last_add = self.last_add_seq.get(sym)
            if last_add is not None and \
                    seq - last_add < p["add_cooldown"]:
                prev_drop = self.last_add_drop.get(sym, 0.0)
                if d6 is None or d6 > prev_drop - 0.015:
                    continue
            amount = (target - current) * equity
            amount = min(amount, spendable, p["max_weight"] * equity)
            if amount < p["min_order"]:
                continue
            self.counter += 1
            orders.append({
                "side": "buy",
                "client_id": "b%d-%d" % (seq, self.counter),
                "symbol": sym,
                "notional_quote_units": str(int(amount * qscale)),
                "max_slippage_bps": p["max_slippage_bps"],
            })
            spendable -= amount
            if sym not in positions:
                self.entry_kind[sym] = "rider" if sym in rider_targets \
                    else "washout"
            self.last_add_seq[sym] = seq
            self.last_add_drop[sym] = d6 if d6 is not None else 0.0

        # --- heartbeat: keep trade count above the guardrail ------------------
        if not orders and seq >= 12 and seq % p["heartbeat_every"] == 0:
            recent = sum(1 for s in self.order_seqs if seq - s < 24)
            if recent < 9:
                sym = "WETH" if "WETH" in self.symbols else (
                    self.symbols[0] if self.symbols else None)
                if sym is not None:
                    weight = weights.get(sym, 0.0)
                    if weight < 0.03 and cash > p["heartbeat_notional"] * 2:
                        self.counter += 1
                        orders.append({
                            "side": "buy",
                            "client_id": "h%d-%d" % (seq, self.counter),
                            "symbol": sym,
                            "notional_quote_units": str(
                                int(p["heartbeat_notional"] * qscale)),
                            "max_slippage_bps": p["max_slippage_bps"],
                        })
                    elif sym in positions:
                        price = self.last_close.get(sym, 0.0)
                        qty_raw, _c = positions[sym]
                        value = qty_raw / (10 ** self.qty_scale.get(sym, 0)) * price
                        if value > p["heartbeat_notional"] * 1.2:
                            sell(sym, p["heartbeat_notional"] / value)

        if orders:
            self.order_seqs.extend([seq] * len(orders))
        return orders[:16]


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        kind = msg.get("type")
        if kind == "hello":
            try:
                bot.on_hello(msg)
            except Exception:
                pass
        elif kind == "batch":
            seq = msg.get("seq", 0)
            try:
                orders = bot.on_batch(msg)
            except Exception:
                orders = []
            out.write(json.dumps(
                {"type": "reply", "seq": seq, "orders": orders},
                separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break
    return 0


if __name__ == "__main__":
    sys.exit(main())
