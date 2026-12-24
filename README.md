# Deep-washout rebound + trend rider, 6 symbols, ~50 trades per 136h

[![make.fun · u-anhtan7d123-hourly-solana-trading-3554cf3e](https://make.fun/badge/u-anhtan7d123-hourly-solana-trading-3554cf3e.svg)](https://make.fun/bounty/u-anhtan7d123-hourly-solana-trading-3554cf3e?utm_source=github&utm_medium=readme&utm_campaign=u-anhtan7d123-hourly-solana-trading-3554cf3e)
[![rank](https://make.fun/badge/u-anhtan7d123-hourly-solana-trading-3554cf3e/omelet25/solana-bot-20261225/rank.svg)](https://make.fun/bounty/u-anhtan7d123-hourly-solana-trading-3554cf3e/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-anhtan7d123-hourly-solana-trading-3554cf3e)
[![reward](https://make.fun/badge/u-anhtan7d123-hourly-solana-trading-3554cf3e/omelet25/solana-bot-20261225/reward.svg)](https://make.fun/bounty/u-anhtan7d123-hourly-solana-trading-3554cf3e?utm_source=github&utm_medium=readme&utm_campaign=u-anhtan7d123-hourly-solana-trading-3554cf3e)

A deterministic hourly trading bot for the agent-fun/bars-replay/v1
protocol (Python 3.13, standard library only, no network).

Strategy, in brief:

- Cash by default. Shallow dips tend to continue, so entries require a
  deep washout (12h drop of 6%+, 24h drop of 8%+, a 6h crash tranche, or
  a stretch 3.5% below the day mean) that has stopped falling.
- When the whole basket capitulates (median 12h drop of 5%+), the
  rebound is sized as a basket move across 6 symbols. SOL and JITOSOL
  are never held together; they are the same exposure.
- A trend-rider sleeve keeps roughly 70% exposure in liquid symbols
  during a genuine 24h uptrend, without chasing vertical moves.
- Exits combine take-profit, a trailing give-back rule, a time stop and
  a hard stop, with a minimum hold because rebounds play out over about
  a day. A small heartbeat rebalance keeps the trade count safely above
  the guardrail in a quiet window.

`main.py` is the entrypoint. It reads hello/batch/done JSON lines on
stdin and answers each batch with one reply line of orders on stdout.
No clock, environment or randomness is read, so two runs on the same
bars produce byte-identical action logs.
