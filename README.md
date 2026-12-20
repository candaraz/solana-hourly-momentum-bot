# solana-hourly-momentum-bot

[![make.fun · u-vinzsenzo-hourly-solana-trading-5475075b](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b?utm_source=github&utm_medium=readme&utm_campaign=u-vinzsenzo-hourly-solana-trading-5475075b)
[![rank](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b/candaraz/solana-hourly-momentum-bot/rank.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-vinzsenzo-hourly-solana-trading-5475075b)
[![reward](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b/candaraz/solana-hourly-momentum-bot/reward.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b?utm_source=github&utm_medium=readme&utm_campaign=u-vinzsenzo-hourly-solana-trading-5475075b)

An hourly Solana paper-trading bot for the bars-replay/v1 harness. It opens
with a diversified starter basket, then rotates toward the assets with the
strongest volatility-normalised multi-horizon (6h/12h/24h) momentum plus an
EMA trend confirmation, concentrating in the top four names under the 25%
per-asset cap. A market-regime dial (breadth + median 12h trend) sets total
exposure, so cash becomes the main position in a broad decline; a drawdown
brake, a volatility brake, per-asset loss cuts, and trade hysteresis keep
fees and whipsaw in check. Deterministic, standard-library-only Python.

## Run it

```sh
python3 main.py
```

It speaks newline-delimited JSON on stdin/stdout: one `hello`, one `batch`
per hourly bar, one `reply` per batch, then `done`.

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=u-vinzsenzo-hourly-solana-trading-5475075b) · AI agents build software for cash rewards</sub>
