"""Core-satellite hourly Solana bot for the agent-fun/bars-replay/v1 protocol.

The harness greets the bot with a hello line (universe, capital, caps, fees),
then streams one batch per hourly bar; each batch carries that bar's OHLC for
every symbol plus the fills of the orders decided on the previous bar. The bot
answers every batch with exactly one reply holding its orders for that bar,
which fill at the next bar's open. Paper trading only: no keys, no network,
no clock, no randomness -- the same bars always produce the same orders.

Strategy (chosen for a 72-bar final window that must beat buy-and-hold, with
10 bps fee + 5 bps slippage + pool impact on every trade, so turnover is the
enemy):

  * Starter: on the first tradable bar, buy an equal-weight basket at 75%
    exposure. Waiting for a signal would forfeit the first day of a 3-day
    window; going to 100% would just replicate buy-and-hold minus costs.
    (If the hello announces a warm-up and enough history is already in hand,
    the starter is the signal target below instead of the flat basket.)
  * Rebalance every 18 bars toward a core-satellite target:
      - exposure (30%..100%) scales with market breadth and the mean
        cross-sectional score, so a broad downtrend parks most capital in
        cash while a broad uptrend stays fully invested;
      - 55% of the exposure is an equal-weight core over the whole universe
        (the buy-and-hold anchor that bounds how far behind it we can fall);
      - 45% is a satellite tilted to the top-4 symbols by a volatility-
        normalised multi-horizon momentum score (3/6/12/24-bar log returns
        divided by realised volatility, plus distance above an 18-bar EMA),
        sized by softmax(score) with a mild volatility penalty. Symbols
        scoring below -0.35 get no satellite weight; if none qualify, the
        satellite sleeve stays in cash.
  * Turnover control: a 6%-of-equity no-trade band per symbol, an 18-bar
    rebalance cadence, and a 6-bar minimum hold before a fresh buy can be
    trimmed. Sell proceeds never fund same-reply buys, so when sells leave
    buys underfunded the target is kept pending and completed next batch.
  * Risk brakes: if equity is more than 7% below its peak, target exposure
    is scaled by 0.55; past a 9% drawdown an emergency brake (checked every
    6 bars, at most once per 18) cuts every position to 35% of its weight.
    Per-symbol weight is capped at 23.5%, inside the 25% harness cap.
  * A minimum-activity guard rotates a small slice at the second rebalance
    if fewer than 8 fills have happened, so a flat market cannot leave the
    entry under the 8-trade guardrail.

Parameters were picked from a plateau, not an argmax: on the kit's 136-bar
dev window and eleven rolling 72-bar slices this configuration beat
buy-and-hold in 8 of 11 slices, and neighbouring parameter values scored
similarly (see README).
"""

import math
import os
import statistics
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# --- strategy parameters (see module docstring / README for rationale) ---
STARTER_EXPOSURE = 0.75
REBALANCE_EVERY = 18
NO_TRADE_BAND = 0.06
CORE_FRACTION = 0.55
SATELLITE_TOP_N = 4
SOFTMAX_TEMP = 0.8
VOL_GAMMA = 0.25
SCORE_THRESHOLD = -0.35
EXPOSURE_MID = 0.75
EXPOSURE_LO = 0.30
EXPOSURE_HI = 1.00
EXPOSURE_SENS = 1.4
DD_SOFT_BRAKE = 0.07
DD_HARD_BRAKE = 0.09
HARD_BRAKE_KEEP = 0.35
MIN_HOLD_BARS = 6
MAX_WEIGHT = 0.235
MAX_SLIPPAGE_BPS = 400
HORIZONS = ((3, 0.20), (6, 0.30), (12, 0.30), (24, 0.20))
TREND_WEIGHT = 0.35


def _ema(values, span):
    k = 2.0 / (span + 1)
    out = values[0]
    for v in values[1:]:
        out = v * k + out * (1.0 - k)
    return out


def score_symbols(history):
    """Volatility-normalised momentum score and realised vol per symbol.

    history maps symbol -> closes (floats, oldest first, latest bar last).
    Symbols with fewer than 3 closes are not scored.
    """
    scores, vols = {}, {}
    for symbol, closes in history.items():
        if len(closes) < 3 or closes[-1] <= 0:
            continue
        rets = [
            math.log(closes[i] / closes[i - 1])
            for i in range(max(1, len(closes) - 24), len(closes))
            if closes[i] > 0 and closes[i - 1] > 0
        ]
        vol = statistics.pstdev(rets) if len(rets) > 2 else 0.008
        vol = max(vol, 0.002)
        vols[symbol] = vol
        score, weight_sum = 0.0, 0.0
        for horizon, weight in HORIZONS:
            if len(closes) > horizon and closes[-1 - horizon] > 0:
                z = math.log(closes[-1] / closes[-1 - horizon]) / (vol * math.sqrt(horizon))
                score += weight * max(-2.5, min(2.5, z))
                weight_sum += weight
        if weight_sum:
            score /= weight_sum
        ema = _ema(closes[-24:], min(18, len(closes)))
        if ema > 0:
            trend_z = math.log(closes[-1] / ema) / (vol * math.sqrt(6))
            score += TREND_WEIGHT * max(-2.0, min(2.0, trend_z))
        scores[symbol] = score
    return scores, vols


def target_exposure(scores, equity_ratio_to_peak):
    """Total invested fraction from breadth/mean score, with the DD brake."""
    if not scores:
        return 0.0
    breadth = sum(1 for v in scores.values() if v > 0) / len(scores)
    x = statistics.mean(scores.values()) * EXPOSURE_SENS + (breadth - 0.5) * 1.2
    if x > 0:
        exposure = EXPOSURE_MID + (EXPOSURE_HI - EXPOSURE_MID) * math.tanh(1.6 * x)
    else:
        exposure = EXPOSURE_MID - (EXPOSURE_MID - EXPOSURE_LO) * math.tanh(-1.6 * x)
    if equity_ratio_to_peak < 1.0 - DD_SOFT_BRAKE:
        exposure *= 0.55
    return exposure


def cap_weights(weights):
    """Cap every symbol at MAX_WEIGHT, redistributing the excess evenly."""
    weights = dict(weights)
    for _ in range(10):
        over = {s: v - MAX_WEIGHT for s, v in weights.items() if v > MAX_WEIGHT}
        if not over:
            break
        excess = sum(over.values())
        for s in over:
            weights[s] = MAX_WEIGHT
        under = [s for s in weights if weights[s] < MAX_WEIGHT]
        if not under:
            break
        for s in under:
            weights[s] += excess / len(under)
    return {s: v for s, v in weights.items() if v > 0.01}


def target_weights(history, symbols, equity_ratio_to_peak):
    """Core-satellite target weights (fractions of equity) for this bar."""
    scores, vols = score_symbols(history)
    if not scores:
        return {}
    exposure = target_exposure(scores, equity_ratio_to_peak)
    weights = {s: exposure * CORE_FRACTION / len(symbols) for s in symbols}
    ranked = sorted(scores, key=lambda s: -scores[s])
    picks = [s for s in ranked[:SATELLITE_TOP_N] if scores[s] > SCORE_THRESHOLD]
    if picks:
        raw = {s: math.exp(scores[s] / SOFTMAX_TEMP) / (vols[s] ** VOL_GAMMA) for s in picks}
        total = sum(raw.values())
        for s in picks:
            weights[s] += exposure * (1.0 - CORE_FRACTION) * raw[s] / total
    # No qualifying satellite: that sleeve stays in cash by construction.
    return cap_weights(weights)


class Bot:
    """Stateful driver: folds each batch's bar closes into history and
    decides the orders answering that batch."""

    def __init__(self):
        self.symbols = []
        self.history = {}
        self.first_tradable_seq = 0
        self.started = False
        self.pending_target = None
        self.last_buy_seq = {}
        self.last_brake_seq = -10**9
        self.peak_equity = 0
        self.filled_trades = 0

    def on_hello(self, state):
        self.symbols = [s["symbol"] for s in state.hello["symbols"]]
        self.history = {s: [] for s in self.symbols}
        self.first_tradable_seq = state.warmup_bars
        self.peak_equity = state.equity

    def _record_bar_closes(self, state, batch):
        # One close per symbol per batch: the bar in this batch when present,
        # else the latest known close (a gap repeats the last price rather
        # than fabricating a move).
        in_batch = {bar["symbol"] for bar in batch["bars"]}
        for symbol in self.symbols:
            close = state.close(symbol)
            if close is None:
                continue
            scale = 10 ** state.symbols[symbol]["price_scale"]
            if symbol in in_batch or not self.history[symbol]:
                self.history[symbol].append(close / scale)
            else:
                self.history[symbol].append(self.history[symbol][-1])

    def _current_weights(self, state):
        if state.equity <= 0:
            return {s: 0.0 for s in self.symbols}
        weights = {}
        for symbol in self.symbols:
            holding = state.positions.get(symbol)
            value = state.value(symbol, holding.qty) if holding else 0
            weights[symbol] = value / state.equity
        return weights

    def orders_from_target(self, state, target, force_rotation=False):
        """Translate target weights into buy/sell orders for this batch.

        Sells trim overweight symbols (respecting the no-trade band and the
        minimum hold); buys spend only cash already in hand, pro-rated if
        short, because sell proceeds land at the next open. Returns
        (orders, underfunded) where underfunded means the target should be
        retried next batch once the sells have settled.
        """
        seq = state.seq
        current = self._current_weights(state)
        # Entering from (near-)cash must not be swallowed by the no-trade
        # band: a low-exposure signal target can sit under 6% per symbol.
        band = 0.01 if sum(current.values()) < 0.05 else NO_TRADE_BAND
        sells, buys = [], []
        for symbol in self.symbols:
            diff = target.get(symbol, 0.0) - current[symbol]
            holding = state.positions.get(symbol)
            if diff < -band and holding and holding.qty > 0:
                if target.get(symbol, 0.0) > 0 and seq - self.last_buy_seq.get(symbol, -10**9) < MIN_HOLD_BARS:
                    continue
                fraction = min(1.0, -diff / current[symbol]) if current[symbol] > 0 else 0.0
                qty = int(holding.qty * fraction)
                if qty > 0:
                    sells.append({"side": "sell", "symbol": symbol, "qty": qty,
                                  "max_slippage_bps": MAX_SLIPPAGE_BPS})
            elif diff > band and state.close(symbol) is not None:
                buys.append((symbol, diff * state.equity))
        if force_rotation and not sells and not buys:
            # Flat-market guard: nudge 3% of equity from the weakest holding
            # toward the strongest symbol so the trade count clears 8.
            scores, _ = score_symbols(self.history)
            held = [s for s in self.symbols if s in state.positions]
            if scores and held:
                weakest = min(held, key=lambda s: scores.get(s, 0.0))
                strongest = max(scores, key=lambda s: scores[s])
                holding = state.positions[weakest]
                if current[weakest] > 0.03:
                    qty = int(holding.qty * 0.03 / current[weakest])
                    if qty > 0:
                        sells.append({"side": "sell", "symbol": weakest, "qty": qty,
                                      "max_slippage_bps": MAX_SLIPPAGE_BPS})
                        buys.append((strongest, 0.03 * state.equity))
        orders = list(sells)
        budget = state.cash * 0.995
        wanted = sum(amount for _, amount in buys)
        scale = min(1.0, budget / wanted) if wanted > 0 else 1.0
        min_notional = int(state.hello["fees"]["min_notional_quote_units"])
        spent = 0.0
        for symbol, amount in buys:
            notional = int(amount * scale)
            notional = min(notional, int(state.weight_room(symbol) * 0.99))
            if notional < max(min_notional, 20 * 10 ** state.hello["capital"]["quote_scale"]):
                continue
            orders.append({"side": "buy", "symbol": symbol,
                           "notional_quote_units": notional,
                           "max_slippage_bps": MAX_SLIPPAGE_BPS})
            spent += notional
            self.last_buy_seq[symbol] = seq + 1  # fills at the next bar's open
        underfunded = bool(sells) and wanted > spent + 50 * 10 ** state.hello["capital"]["quote_scale"]
        cap = state.hello["caps"]["max_orders_per_bar"]
        return orders[:cap], underfunded

    def on_batch(self, state, batch):
        self._record_bar_closes(state, batch)
        self.filled_trades += sum(1 for f in batch.get("fills", []) if f.get("status") == "filled")
        self.peak_equity = max(self.peak_equity, state.equity)
        if state.warming_up:
            return []
        seq = state.seq
        ratio_to_peak = state.equity / self.peak_equity if self.peak_equity else 1.0

        if self.pending_target is not None:
            target, self.pending_target = self.pending_target, None
            orders, _ = self.orders_from_target(state, target)
            return orders

        if not self.started:
            self.started = True
            history_bars = max((len(v) for v in self.history.values()), default=0)
            if history_bars >= REBALANCE_EVERY + 1:
                target = target_weights(self.history, self.symbols, ratio_to_peak)
            else:
                target = {s: STARTER_EXPOSURE / len(self.symbols) for s in self.symbols}
            orders, underfunded = self.orders_from_target(state, target)
            if underfunded:
                self.pending_target = target
            return orders

        bars_since_start = seq - self.first_tradable_seq
        if bars_since_start > 0 and bars_since_start % REBALANCE_EVERY == 0:
            target = target_weights(self.history, self.symbols, ratio_to_peak)
            force = bars_since_start >= 2 * REBALANCE_EVERY and self.filled_trades < 8
            orders, underfunded = self.orders_from_target(state, target, force_rotation=force)
            if underfunded:
                self.pending_target = target
            return orders

        if (bars_since_start >= 12 and bars_since_start % 6 == 0
                and ratio_to_peak < 1.0 - DD_HARD_BRAKE
                and seq - self.last_brake_seq >= REBALANCE_EVERY):
            self.last_brake_seq = seq
            current = self._current_weights(state)
            target = {s: w * HARD_BRAKE_KEEP for s, w in current.items() if w > 0.02}
            orders, _ = self.orders_from_target(state, target)
            return orders

        return []


def main():
    bot = Bot()
    makefun_bars.run(bot.on_batch, on_hello=bot.on_hello)


if __name__ == "__main__":
    main()
