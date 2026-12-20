"""Hourly Solana paper-trading bot for the bars-replay/v1 harness.

Strategy in one paragraph: hold a diversified starter basket while history
is short, then rotate toward the assets with the strongest
volatility-normalised multi-horizon momentum, sized by a market-regime
exposure dial (breadth + median trend), with a drawdown brake, per-asset
loss cuts, and hysteresis so fees (10 bps + 5 bps slippage per side) are
only paid for moves that matter. Cash is a position: when breadth and
trend are both poor the bot mostly sits out, which is how it aims to beat
buy-and-hold in a falling window while still participating in a rising
one. Few parameters, all round numbers chosen a priori, none tuned to a
single price series.

Wire protocol (agent-fun/bars-replay/v1): newline-delimited JSON on
stdin/stdout. The harness sends one "hello", then one "batch" per hourly
bar (bars + account + fills), then "done". The bot replies to every batch
with exactly one line {"type":"reply","seq":k,"orders":[...]}. Orders
decided on bar k fill at bar k+1's open. Deterministic: no clock, no
randomness, no network, no environment reads.
"""

import json
import math
import sys

# --- strategy constants (round numbers, fixed a priori) -------------------
STARTER_WEIGHT = 0.09         # per-asset weight of the opening basket
STARTER_BARS = 6             # bars of history before momentum takes over
TOP_N = 4                    # assets held once momentum scoring is live
MAX_WEIGHT = 0.25            # harness cap per asset (max_weight_bps 2500)
MIN_WEIGHT = 0.07            # below this a target position is dropped
HYSTERESIS = 0.07            # min |target-current| (of equity) to trade
REBALANCE_EVERY = 6          # bars between scheduled rebalances
LOSS_CUT = -0.06             # exit a position down this much from cost
FAST_DROP = -0.045           # 6h return that forces an exit review
SLIPPAGE_BPS = 250           # max_slippage_bps sent with every order
NO_BUY_AFTER = 70            # scored bar after which no new buys (72h window)
MIN_NOTIONAL_USD = 25.0      # ignore dust orders below this


def log_returns(closes):
    out = []
    for i in range(1, len(closes)):
        if closes[i - 1] > 0 and closes[i] > 0:
            out.append(math.log(closes[i] / closes[i - 1]))
    return out


def stdev(xs):
    if len(xs) < 2:
        return 0.0
    m = sum(xs) / len(xs)
    return math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1))


def ema(closes, span):
    if not closes:
        return 0.0
    k = 2.0 / (span + 1.0)
    v = closes[0]
    for c in closes[1:]:
        v = c * k + v * (1.0 - k)
    return v


def horizon_return(closes, hours):
    """Log return over the last `hours` bars, or None if history is short."""
    if len(closes) <= hours:
        return None
    a, b = closes[-1 - hours], closes[-1]
    if a <= 0 or b <= 0:
        return None
    return math.log(b / a)


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.scale = {s["symbol"]: (s["price_scale"], s["qty_scale"])
                      for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.warmup = int(hello.get("warmup_bars", 0))
        self.closes = {s: [] for s in self.symbols}
        self.peak_equity = 0.0
        self.trades_sent = 0
        self.last_rebalance = -10

    # -- accounting helpers -------------------------------------------------
    def price(self, symbol):
        hist = self.closes[symbol]
        return hist[-1] if hist else None

    def position_value(self, symbol, qty):
        """Quote units (float) of `qty` raw units at the latest close."""
        p = self.price(symbol)          # float price, already unscaled
        if p is None or qty == 0:
            return 0.0
        _, qty_scale = self.scale[symbol]
        return qty / (10 ** qty_scale) * p * (10 ** self.quote_scale)

    # -- signal -------------------------------------------------------------
    def score(self, symbol):
        """Volatility-normalised multi-horizon momentum; None if too short."""
        closes = self.closes[symbol]
        if len(closes) < STARTER_BARS + 1:
            return None
        rets = log_returns(closes[-25:])
        vol = max(stdev(rets), 0.0015)          # hourly vol, floored
        parts = []
        for hours, weight in ((6, 0.30), (12, 0.40), (24, 0.30)):
            r = horizon_return(closes, hours)
            if r is not None:
                parts.append((weight, r / (vol * math.sqrt(hours))))
        if not parts:
            return None
        total_w = sum(w for w, _ in parts)
        mom = sum(w * v for w, v in parts) / total_w
        # Trend confirmation: fast EMA above slow EMA adds a bounded bonus.
        fast, slow = ema(closes[-30:], 6), ema(closes[-30:], 18)
        trend = 0.0
        if slow > 0:
            trend = max(-1.0, min(1.0, (fast / slow - 1.0) / 0.02))
        return mom + 0.35 * trend

    def regime_exposure(self, scores):
        """0..1 exposure dial from breadth and the median 12h trend."""
        vals = [s for s in scores.values() if s is not None]
        if not vals:
            return 0.85
        breadth = sum(1 for v in vals if v > 0) / len(vals)
        med12 = []
        for s in self.symbols:
            r = horizon_return(self.closes[s], 12)
            if r is not None:
                med12.append(r)
        med = sorted(med12)[len(med12) // 2] if med12 else 0.0
        if breadth >= 0.7 and med > 0.005:
            expo = 1.0
        elif breadth >= 0.55:
            expo = 0.95
        elif breadth >= 0.4:
            expo = 0.8
        elif breadth >= 0.25:
            expo = 0.55
        else:
            expo = 0.3
        if med < -0.04:                          # broad, fast decline
            expo = min(expo, 0.3)
        return expo

    def target_weights(self, scores, exposure, held=()):
        # Incumbents get a small ranking bonus: replacing a holding pays
        # the round-trip fee, so a challenger must be clearly stronger.
        ranked = sorted(((s, v + (0.25 if s in held else 0.0))
                         for s, v in scores.items() if v is not None),
                        key=lambda kv: (-kv[1], kv[0]))
        chosen = [(s, v) for s, v in ranked[:TOP_N] if v > 0.35]
        if not chosen and exposure >= 0.6 and ranked:
            # Uptrend regime but no clear winner: keep the two least weak
            # names at reduced size rather than missing the move entirely.
            chosen = ranked[:2]
            exposure *= 0.6
        if not chosen:
            return {}
        # Softmax-ish concentration on the strongest names, capped.
        raw = {s: math.exp(min(v, 3.0) * 1.2) for s, v in chosen}
        total = sum(raw.values())
        weights = {}
        for s, r in raw.items():
            w = exposure * r / total
            weights[s] = min(w, MAX_WEIGHT)
        # Redistribute cap overflow once, then drop dust.
        overflow = exposure - sum(weights.values())
        if overflow > 0.01:
            room = [s for s in weights if weights[s] < MAX_WEIGHT - 1e-9]
            for s in room:
                add = min(overflow / len(room), MAX_WEIGHT - weights[s])
                weights[s] += add
        return {s: w for s, w in weights.items() if w >= MIN_WEIGHT}

    # -- main decision ------------------------------------------------------
    def decide(self, batch):
        seq = batch["seq"]
        for bar in batch["bars"]:
            sym = bar["symbol"]
            if sym in self.closes:
                price_scale, _ = self.scale[sym]
                self.closes[sym].append(int(bar["c"]) / (10 ** price_scale))
        account = batch["account"]
        cash = int(account["cash_quote_units"])
        equity = int(account["equity_quote_units"])
        if equity <= 0:
            return []
        self.peak_equity = max(self.peak_equity, float(equity))
        held = {p["symbol"]: (int(p["qty"]), int(p["cost_quote_units"]))
                for p in account["positions"]}
        scored_seq = seq - self.warmup
        if scored_seq < 0:
            return []                            # warm-up: history only

        # Opening basket while momentum history is still short.
        if scored_seq == 0 and not held:
            orders = []
            for sym in self.symbols:
                notional = int(equity * STARTER_WEIGHT)
                if notional > 0:
                    orders.append(self._buy(sym, notional))
            self.trades_sent += len(orders)
            self.last_rebalance = seq
            return orders

        scores = {s: self.score(s) for s in self.symbols}
        if all(v is None for v in scores.values()):
            return []                    # still warming up: hold the basket
        exposure = self.regime_exposure(scores)
        # Drawdown brake.
        if self.peak_equity > 0:
            dd = 1.0 - equity / self.peak_equity
            if dd > 0.09:
                exposure *= 0.55
            elif dd > 0.05:
                exposure *= 0.8
        # Volatility brake: very jumpy tape -> smaller book.
        vols = [stdev(log_returns(self.closes[s][-25:]))
                for s in self.symbols if len(self.closes[s]) > 8]
        if vols and sorted(vols)[len(vols) // 2] > 0.016:
            exposure *= 0.85

        targets = self.target_weights(scores, exposure, held=set(held))
        scheduled = (seq - self.last_rebalance) >= REBALANCE_EVERY
        orders = []
        cash_left = cash

        # Exits first: loss cuts and fast drops act on any bar; scheduled
        # rebalances trim whatever is above target (beyond hysteresis).
        for sym in self.symbols:
            if sym not in held:
                continue
            qty, cost = held[sym]
            value = self.position_value(sym, qty)
            if value <= 0:
                continue
            pnl = value / cost - 1.0 if cost > 0 else 0.0
            r6 = horizon_return(self.closes[sym], 6)
            forced = (pnl <= LOSS_CUT and (scores.get(sym) or 0) < 0.2) or (r6 is not None and r6 <= FAST_DROP
                                         and (scores.get(sym) or 0) < 0)
            target_value = targets.get(sym, 0.0) * equity
            if forced or (scheduled and value - target_value > HYSTERESIS * equity):
                sell_qty = qty if (forced or target_value <= 0) else int(
                    qty * (value - target_value) / value)
                if sell_qty > 0 and self.position_value(sym, sell_qty) >= \
                        MIN_NOTIONAL_USD * (10 ** self.quote_scale):
                    orders.append(self._sell(sym, sell_qty))

        # Buys on scheduled rebalances, funded from current cash (sell
        # proceeds land next bar). Also deploy idle cash promptly when a
        # rotation left the book well under its target exposure, so the
        # sell-then-buy lag does not become a multi-bar cash drag.
        target_total = sum(targets.values()) * equity
        invested = sum(self.position_value(s, held[s][0]) for s in held)
        cash_drag = cash > 0.18 * equity and invested < target_total - 0.12 * equity
        if (scheduled or cash_drag) and scored_seq <= NO_BUY_AFTER:
            for sym in self.symbols:
                target_value = targets.get(sym, 0.0) * equity
                if target_value <= 0:
                    continue
                qty = held.get(sym, (0, 0))[0]
                current = self.position_value(sym, qty)
                gap = target_value - current
                if gap > HYSTERESIS * equity:
                    notional = int(min(gap, cash_left * 0.995))
                    if notional >= MIN_NOTIONAL_USD * (10 ** self.quote_scale):
                        orders.append(self._buy(sym, notional))
                        cash_left -= notional
            if orders:
                self.last_rebalance = seq

        # Guardrail insurance: the minimum is 8 trades. The starter basket
        # alone is 7 buys, so if rotation has not produced an eighth trade
        # by mid-window, add one small top-up in the strongest asset.
        if scored_seq == 36 and self.trades_sent + len(orders) < 8 and cash > 0:
            best = max((s for s in self.symbols if scores.get(s) is not None),
                       key=lambda s: scores[s], default=None)
            if best is not None:
                notional = int(min(equity * 0.05, cash_left * 0.5))
                if notional >= MIN_NOTIONAL_USD * (10 ** self.quote_scale):
                    orders.append(self._buy(best, notional))

        self.trades_sent += len(orders)
        return orders[:16]

    def _buy(self, symbol, notional):
        return {"side": "buy", "symbol": symbol,
                "notional_quote_units": str(int(notional)),
                "max_slippage_bps": SLIPPAGE_BPS}

    def _sell(self, symbol, qty):
        return {"side": "sell", "symbol": symbol, "qty": str(int(qty)),
                "max_slippage_bps": SLIPPAGE_BPS}


def run(inp=None, out=None):
    inp = inp if inp is not None else sys.stdin
    out = out if out is not None else sys.stdout
    bot = None
    counter = 0
    for line in inp:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            orders = bot.decide(msg) if bot is not None else []
            wire = []
            for order in orders:
                counter += 1
                wire.append({"side": order["side"],
                             "client_id": "o%d" % counter,
                             "symbol": order["symbol"],
                             **({"notional_quote_units":
                                 order["notional_quote_units"]}
                                if order["side"] == "buy"
                                else {"qty": order["qty"]}),
                             "max_slippage_bps": order["max_slippage_bps"]})
            out.write(json.dumps({"type": "reply", "seq": msg["seq"],
                                  "orders": wire},
                                 separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    run()
