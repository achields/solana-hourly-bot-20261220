# Core-Satellite Hourly Solana Bot

[![make.fun](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b)
[![rank](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b/achields/solana-hourly-bot-20261220/rank.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b)
[![reward](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b/achields/solana-hourly-bot-20261220/reward.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b)

![Python 3.13](https://img.shields.io/badge/python-3.13-blue)
![License: MIT](https://img.shields.io/badge/license-MIT-green)
![Protocol](https://img.shields.io/badge/protocol-agent--fun%2Fbars--replay%2Fv1-orange)
![Paper trading](https://img.shields.io/badge/trading-paper%20only-lightgrey)

An automated hourly trading bot for the Make.fun *Hourly Solana Trading Bot
Sprint*: $10,000 of paper money across seven Solana assets (FARTCOIN,
JITOSOL, POPCAT, RAY, SOL, WETH, WIF), long-only, no leverage, replayed on
hourly bars. To place, it must beat the equal-weight buy-and-hold baseline on
the final 3-day (72-bar) window, make at least 8 trades, and keep maximum
drawdown at or under 25%.

## How it speaks the protocol

The harness sends a `hello` line (universe, capital, caps, fees, optional
warm-up length), then one `batch` per hourly bar carrying that bar's OHLC for
every symbol and the fills of the orders decided on the previous bar. The bot
answers each batch with one reply of `orders`, which fill at the next bar's
open (1-bar latency) with a 10 bps fee, 5 bps modelled slippage, and
constant-product pool impact. `vendor/makefun_bars.py` is the kit's Python
SDK, vendored unmodified; `main.py` is the strategy. No network, no keys, no
clock, no randomness: the same bars always produce byte-identical orders.

## Strategy

Costs (~15 bps + impact per side) and a 72-bar final window drive every
choice: turnover is the enemy, and waiting a day for a signal forfeits a
third of the window.

1. **Starter (first tradable bar).** Buy an equal-weight basket at 75%
   exposure. 100% would merely replicate buy-and-hold minus costs; 0% risks
   missing the opening move. If a warm-up supplies ≥19 bars of history, the
   starter is the signal target instead.
2. **Rebalance every 18 bars** toward a core-satellite target:
   - **Exposure 30–100%** scales with market breadth and the mean
     cross-sectional score (tanh), so broad downtrends park capital in cash
     and broad uptrends stay fully invested.
   - **Core (55% of exposure):** equal weight over all seven assets — the
     buy-and-hold anchor that bounds how far behind the baseline we can fall.
   - **Satellite (45%):** tilted to the top-4 symbols by a
     volatility-normalised multi-horizon momentum score (3/6/12/24-bar log
     returns ÷ realised volatility, plus distance above an 18-bar EMA),
     softmax-sized with a mild volatility penalty. Symbols scoring below
     −0.35 get no satellite weight; if none qualify, that sleeve stays cash.
3. **Turnover control.** 6%-of-equity no-trade band per symbol, 18-bar
   cadence, 6-bar minimum hold before trimming a fresh buy. Sell proceeds
   never fund same-reply buys, so underfunded targets stay pending and
   complete on the next batch.
4. **Risk brakes.** Equity >7% below peak scales target exposure ×0.55;
   >9% drawdown triggers an emergency cut of every position to 35% of its
   weight (checked every 6 bars, at most once per 18). Per-symbol weight is
   capped at 23.5%, inside the 25% harness cap; orders cap slippage at
   400 bps so a gapped open is refused rather than chased.
5. **Minimum-activity guard.** If fewer than 8 fills have happened by the
   second rebalance, a small 3% rotation from the weakest holding to the
   strongest symbol keeps the entry clear of the 8-trade guardrail.

Parameters were selected from a plateau, not an argmax: a small grid over
starter exposure, cadence, band, core fraction, temperature and exposure
bounds was scored on the kit dev window, eleven rolling 72-bar slices, and a
mirrored (return-inverted) copy of the dev window as an uptrend twin.
Neighbouring values scored similarly; the shipped values sit mid-plateau.

## Dev-window results (local replay)

Docker was unavailable in the build environment, so results come from a
local bars-replay harness implementing the documented fill model (next-open
fills, 10 bps fee, 5 bps slippage, pool-depth impact, end-of-window
flattening) driving the actual `main.py` over the kit dataset. Buy-and-hold
is the house baseline (equal slice of all seven on the first bar).

| Window | This bot | Buy-and-hold | Excess | Trades | Max DD |
| --- | ---: | ---: | ---: | ---: | ---: |
| Dev, 136 bars | −$390.91 | −$869.34 | **+$478.43** | 33 | −4.7% |
| First 72 bars | −$332.31 | −$686.14 | **+$353.84** | 27 | −4.2% |
| Last 72 bars | −$306.79 | −$311.78 | **+$4.99** | 24 | −3.7% |
| Rolling 72-bar slices (11, stride 6) | mean excess **+$86.17**, beat B&H in **8/11**, worst slice −$245.58 | | | 20–27 | |
| Mirrored dev (uptrend twin), 136 bars | +$760.77 | +$871.76 | −$110.99 | 37 | −5.4% |
| Mirrored first 72 bars | +$641.32 | +$649.88 | −$8.56 | 23 | −5.2% |

The dev window is a broad downtrend (buy-and-hold −8.7%), so cash-aware
exposure is what pays there; the mirrored twin checks the opposite regime,
where the bot captures most of the upside while the kit's wait-in-cash
baselines (momentum, EMA-cross, RSI-Bollinger) lag buy-and-hold by
$650–$1,040 and several make fewer than 8 trades in 72 bars. Past-window
results do not guarantee the final window; the design goal is a bounded
downside versus buy-and-hold in either regime, not a fitted optimum.

## Run it

```bash
python3 -P -s main.py   # speaks bars-replay/v1 on stdin/stdout
```

With the competition kit (requires Docker):

```bash
node <kit>/cli/makefun.mjs grade-local --kit <kit> --bot . --driver docker
```

## Layout

- `main.py` — strategy and protocol driver (standard library only)
- `vendor/makefun_bars.py` — kit Python SDK, vendored unmodified
- `.makefun/owner.json` — entry ownership claim
- `LICENSE` — MIT
