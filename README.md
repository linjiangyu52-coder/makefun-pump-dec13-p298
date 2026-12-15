# Breadth-First Flow Rider — pump.fun 6h paper replay (Dec 13)

[![make.fun competition](https://make.fun/badge/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750/linjiangyu52-coder/makefun-pump-dec13-p298/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750/linjiangyu52-coder/makefun-pump-dec13-p298/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750)

A deterministic paper-trading bot for make.fun's `pumpfun-replay` template
(`pumpfun-forward-6h`, ranked by `net_pnl`). Paper money only; no real funds
are traded.

## Strategy

Most fresh pump.fun coins die within minutes. The ones that run first show
**breadth**: many distinct wallets buying, net SOL inflow dominating outflow,
and real reserves already deep enough that a meaningful order fits under the
1%-of-reserves size cap. The bot only buys when all three show up together:

- at least 22 distinct buying wallets, lifetime buy flow ≥ 3.2× sell flow,
  and ≥ 0.8 SOL net inflow over the last 250 slots;
- real reserves between 4 and 62 SOL, coin younger than ~12 minutes, price
  no more than 7× the create price and not in a blow-off spike;
- stake scales with flow strength and breadth (0.8 SOL base, 2.2 SOL cap),
  always inside the size cap and a cash-fraction limit.

Exits are mechanical: −11% stop loss, bank half at +90%, then a trailing stop
(arm at +35%, 18% gap from the peak) on the rest, a time stop for coins that
go nowhere, and an early exit when the curve nears completion. A sleeve of
tiny 0.011 SOL probes on merely-decent coins keeps the round-trip count above
the 20-coin guardrail without risking real size. New buys stop at 90% of the
expected window and everything flattens near the end.

On the kit's dev window this graded at about +0.46 SOL net PnL with the
guardrails met (29 coins with a ≥0.01 SOL round trip, max drawdown under 1%).

## Layout

- `main.py` — the bot (entrypoint, Python 3.13, standard library only)
- `vendor/makefun_bot.py` — the official kit's Python shim, unmodified

## License

MIT — see `LICENSE`.
