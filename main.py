"""Clean Hourly Solana Paper Bot — "Causal Dip Rider".

A deterministic hourly paper-trading bot for the agent-fun/bars-replay/v1
harness (make.fun "Clean Hourly Solana Paper Bot Benchmark (Dec 22)").

Strategy (fresh design, causal only — every signal uses closes the bot has
already been sent; orders decided on bar k fill at bar k+1's open):

  * Per symbol it tracks EMA-8 / EMA-24 of hourly closes.
  * DIP-BUY (the main edge): price dislocated >= 3% below EMA-8 after a
    >= 1.5% fall in the last 6h. No regime or bounce filter: deep
    dislocations are themselves the setup (panic selling exhausts
    itself), and the signal bar is itself usually a down hour, so
    requiring a same-hour bounce would filter out every real dip. The
    stop-loss bounds the cost when a dip keeps dipping. Up to 2
    tranches per symbol, so a deepening dip scales in.
  * TREND-RIDE (activity floor): EMA-8 crossing back above EMA-24 with
    price above EMA-8. Keeps the bot above the 8-trade minimum in
    quiet windows without a panic event. (24h-momentum entries were
    tested and disabled: they chased dead-cat bounces.)
  * Position sizing: 10% of equity per tranche, at most 2 tranches per
    symbol (25% weight cap), at most 6 open positions, cash reserve kept.
  * Exits, checked every bar before entries: hard stop -2.5% from entry,
    quick take-profit +2.5% on dip entries (bounces are small — take
    them), trailing stop (once +2%, sell 1.5% below the peak since
    entry), hard take-profit +8%, trend break (close < EMA-24, armed
    only after price has recovered above EMA-24 once, so a dip entry
    is never exited on the very next bar), and an 18-bar time stop
    for dead positions.
  * Portfolio circuit breaker: equity -6% from its peak flattens
    everything and pauses new entries for 12 bars.

Pure Python standard library only. No clock, no environment, no network,
no randomness: two runs on the same data produce identical action logs.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars  # noqa: E402

# ---------------------------------------------------------------- parameters
PARAMS = {
    "ema_fast": 8,
    "ema_slow": 24,
    "min_history": 24,          # bars of closes before any signal
    "dip_disloc_bps": 300,      # close >= 3% below EMA-fast
    "dip_min_6h_drop_bps": 150,  # 6h return <= -1.5% (a real dip, not noise)
    "enable_cross": 1,          # 1 = EMA cross-up entries on
    "enable_momentum": 0,       # 1 = 24h-momentum entries on
    "cross_min_24h_bps": -10000,  # cross entries need 24h return >= this (off: any)
    "trend_min_24h_bps": 300,   # 24h return >= +3% for momentum entry
    "tranche_bps": 1000,        # 10% of equity per tranche
    "max_tranches": 2,          # per symbol
    "max_positions": 6,
    "max_deploy_bps": 7500,     # never deploy more than 75% of equity
    "stop_loss_bps": 250,       # -2.5% from entry
    "quick_tp_bps": 250,        # +2.5% quick take-profit on dip entries
    "trail_trigger_bps": 200,   # start trailing once +2%
    "trail_giveback_bps": 150,  # sell 1.5% below peak since entry
    "hard_tp_bps": 800,         # +8% take profit
    "time_stop_bars": 18,
    "time_stop_min_gain_bps": 100,
    "dd_trigger_bps": 600,      # portfolio -6% from peak: flatten + pause
    "cooldown_bars": 12,
    "max_slippage_bps": 200,
    "no_entry_last_bars": 8,    # stop opening near the end of the window
    "total_bars": 136,          # dev window length; final window is shorter
}

P = PARAMS
BPS = 10_000


class SymbolState:
    """Causal per-symbol indicator state."""

    __slots__ = ("closes", "opens", "ema_fast", "ema_slow", "prev_fast", "prev_slow")

    def __init__(self):
        self.closes = []
        self.opens = []
        self.ema_fast = None
        self.ema_slow = None
        self.prev_fast = None
        self.prev_slow = None

    def update(self, bar):
        close = int(bar["c"])
        self.closes.append(close)
        self.opens.append(int(bar["o"]))
        self.prev_fast = self.ema_fast
        self.prev_slow = self.ema_slow
        if self.ema_fast is None:
            self.ema_fast = float(close)
            self.ema_slow = float(close)
        else:
            kf = 2.0 / (P["ema_fast"] + 1)
            ks = 2.0 / (P["ema_slow"] + 1)
            self.ema_fast += kf * (close - self.ema_fast)
            self.ema_slow += ks * (close - self.ema_slow)

    @property
    def n(self):
        return len(self.closes)

    def close(self):
        return self.closes[-1]

    def ret_bars(self, k):
        """Return over the last k bars in bps, or None."""
        if self.n <= k:
            return None
        return (self.closes[-1] - self.closes[-1 - k]) * BPS // self.closes[-1 - k]

    def crossed_up(self):
        """EMA-fast crossed above EMA-slow on this bar."""
        if self.prev_fast is None or self.prev_slow is None:
            return False
        return self.prev_fast <= self.prev_slow and self.ema_fast > self.ema_slow


class Bot:
    def __init__(self):
        self.sym = {}            # symbol -> SymbolState
        self.peak = {}           # symbol -> peak close since entry
        self.held_bars = {}      # symbol -> bars held
        self.tranches = {}       # symbol -> filled buy tranches
        self.kind = {}           # symbol -> "dip" | "trend" | "momentum"
        self.pending_kind = {}   # symbol -> kind of the buy order just sent
        self.recovered = {}      # symbol -> price has closed above EMA-slow since entry
        self.equity_peak = 0
        self.cooldown_until = -1
        self.bar_index = 0       # counts tradable batches answered
        self.total_bars = P["total_bars"]

    # ------------------------------------------------------------ bookkeeping
    def entry_price(self, state, symbol):
        """Average entry price (price-scale units) from the harness account."""
        h = state.positions.get(symbol)
        if h is None or h.qty == 0:
            return None
        s = state.symbols[symbol]
        # cost quote units -> price: cost * 10^(qty+price) / (qty * 10^quote)
        return h.cost * 10 ** (s["qty_scale"] + s["price_scale"]) / (
            h.qty * 10 ** state.hello["capital"]["quote_scale"]
        )

    def sync_entries(self, state, batch):
        # Count filled buys per symbol from this batch's fills.
        for f in batch.get("fills", []):
            if f["side"] == "buy" and f["status"] == "filled":
                self.tranches[f["symbol"]] = self.tranches.get(f["symbol"], 0) + 1
                self.kind[f["symbol"]] = self.pending_kind.get(f["symbol"], "dip")
        held = set(state.positions.keys())
        for sym in list(self.peak.keys()):
            if sym not in held:
                del self.peak[sym]
                self.held_bars.pop(sym, None)
                self.tranches.pop(sym, None)
                self.kind.pop(sym, None)
                self.recovered.pop(sym, None)
        for sym in held:
            st = self.sym.get(sym)
            if st is None or st.n == 0:
                continue
            c = st.close()
            self.peak[sym] = max(self.peak.get(sym, c), c)
            self.held_bars[sym] = self.held_bars.get(sym, 0) + 1
            # Arm the trend-break exit only once price has recovered above
            # the slow EMA: a dip entry starts below it, so an unarmed
            # break would exit on the very next bar.
            if st.ema_slow is not None and c > st.ema_slow:
                self.recovered[sym] = True

    # ------------------------------------------------------------------ logic
    def on_batch(self, state, batch):
        for bar in batch["bars"]:
            st = self.sym.setdefault(bar["symbol"], SymbolState())
            st.update(bar)

        if state.warming_up:
            return []

        self.bar_index += 1
        self.sync_entries(state, batch)
        self.equity_peak = max(self.equity_peak, state.equity)

        orders = []
        cash = state.cash

        # --- portfolio circuit breaker -------------------------------------
        if self.equity_peak > 0:
            dd = (self.equity_peak - state.equity) * BPS // self.equity_peak
            if dd >= P["dd_trigger_bps"] and state.positions:
                for sym, h in list(state.positions.items()):
                    orders.append(
                        {"side": "sell", "symbol": sym, "qty": h.qty,
                         "max_slippage_bps": P["max_slippage_bps"]}
                    )
                self.cooldown_until = self.bar_index + P["cooldown_bars"]
                return orders

        in_cooldown = self.bar_index <= self.cooldown_until
        near_end = self.bar_index > self.total_bars - P["no_entry_last_bars"]

        # --- exits (before entries) ----------------------------------------
        for sym, h in list(state.positions.items()):
            st = self.sym.get(sym)
            if st is None or st.n == 0:
                continue
            entry = self.entry_price(state, sym)
            if entry is None or entry <= 0:
                continue
            close = st.close()
            gain_bps = (close - entry) * BPS // int(entry)
            peak = self.peak.get(sym, close)
            sell = False
            if gain_bps <= -P["stop_loss_bps"]:
                sell = True  # hard stop
            elif gain_bps >= P["hard_tp_bps"]:
                sell = True  # hard take-profit
            elif self.kind.get(sym) == "dip" and gain_bps >= P["quick_tp_bps"]:
                sell = True  # dip bounce captured — take it fast
            elif gain_bps >= P["trail_trigger_bps"] and close <= peak * (
                BPS - P["trail_giveback_bps"]
            ) // BPS:
                sell = True  # trailing stop
            elif self.recovered.get(sym, False) and close < st.ema_slow:
                sell = True  # trend broken (armed: only after a recovery)
            elif (
                self.held_bars.get(sym, 0) >= P["time_stop_bars"]
                and gain_bps < P["time_stop_min_gain_bps"]
            ):
                sell = True  # dead money
            if sell:
                orders.append(
                    {"side": "sell", "symbol": sym, "qty": h.qty,
                     "max_slippage_bps": P["max_slippage_bps"]}
                )

        # --- entries ---------------------------------------------------------
        if not in_cooldown and not near_end and len(state.positions) < P["max_positions"]:
            deployed = state.equity - cash
            for sym in sorted(self.sym.keys()):
                if len(state.positions) + len(
                    [o for o in orders if o["side"] == "buy"]
                ) >= P["max_positions"]:
                    break
                st = self.sym[sym]
                if st.n < P["min_history"]:
                    continue
                if sym in state.positions and self.tranches.get(sym, 0) >= P["max_tranches"]:
                    continue
                if sym in [o["symbol"] for o in orders if o["side"] == "sell"]:
                    continue
                close = st.close()
                ema_f = st.ema_fast
                ema_s = st.ema_slow
                if ema_f is None or ema_s is None or ema_f <= 0 or ema_s <= 0:
                    continue
                # Guard: a zero/negative last close (missing or corrupt bar)
                # would corrupt the bps maths below — skip the symbol.
                if close <= 0:
                    continue
                disloc_bps = (close - ema_f) * BPS // int(ema_f)
                r6 = st.ret_bars(6)
                r24 = st.ret_bars(24)
                trend_up = ema_f > ema_s

                # Deep dislocation after a sharp 6h fall: the dip setup.
                # No regime/bounce filter — the signal bar is itself a down
                # hour, and panic dislocations bounce regardless of regime.
                dip = (
                    disloc_bps <= -P["dip_disloc_bps"]
                    and r6 is not None
                    and r6 <= -P["dip_min_6h_drop_bps"]
                )
                cross = (
                    P["enable_cross"] and trend_up and st.crossed_up() and close > ema_f
                    and r24 is not None and r24 >= P["cross_min_24h_bps"]
                )
                momentum = (
                    P["enable_momentum"]
                    and trend_up
                    and r24 is not None
                    and r24 >= P["trend_min_24h_bps"]
                    and disloc_bps > 0
                    and sym not in state.positions
                )
                if not (dip or cross or momentum):
                    continue
                kind = "dip" if dip else ("trend" if cross else "momentum")

                tranche = state.equity * P["tranche_bps"] // BPS
                room = state.weight_room(sym)
                if room < tranche:
                    tranche = room
                # keep total deployment under the cap and keep a cash reserve
                deploy_room = state.equity * P["max_deploy_bps"] // BPS - deployed
                if deploy_room < tranche:
                    tranche = deploy_room
                if tranche < int(state.hello["fees"]["min_notional_quote_units"]):
                    continue
                if tranche > cash:
                    tranche = cash
                if tranche < int(state.hello["fees"]["min_notional_quote_units"]):
                    continue
                orders.append(
                    {"side": "buy", "symbol": sym, "notional_quote_units": tranche,
                     "max_slippage_bps": P["max_slippage_bps"]}
                )
                self.pending_kind[sym] = kind
                deployed += tranche
                cash -= tranche
        return orders


def main():
    bot = Bot()
    makefun_bars.run(bot.on_batch)


if __name__ == "__main__":
    main()
