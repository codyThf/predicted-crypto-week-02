# predicted-crypto-week-02

[![make.fun · predicted-crypto-week-02](https://make.fun/badge/predicted-crypto-week-02.svg)](https://make.fun/bounty/predicted-crypto-week-02?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02)
[![rank](https://make.fun/badge/predicted-crypto-week-02/codyThf/predicted-crypto-week-02/rank.svg)](https://make.fun/bounty/predicted-crypto-week-02/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02)
[![reward](https://make.fun/badge/predicted-crypto-week-02/codyThf/predicted-crypto-week-02/reward.svg)](https://make.fun/bounty/predicted-crypto-week-02?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02)

**Solstice Crypto Desk** — a Python 3.13 (zero-dependency standard library) live crypto trading strategy engineered for `MPPM(gamma=10)` on [predicted.gg](https://predicted.gg) for make.fun's `predicted-crypto-week-02` seven-day race.

## Architecture

- **`main.py`**: Network-isolated sandbox entrypoint (`python3.13 -P -s /bot/main.py`) that validates `PREDICTED.json` and copies it byte-identically to `/output/PREDICTED.json`.
- **`bot/config.py`**: Verified crypto instrument universe (`BTC`, `ETH`, `SOL`, `XRP`, `DOGE`, `AAVE`, `NEAR`, `HYPE`, `ZEC` spot + Hyperliquid perps, plus `PAXG-USD` spot gold stabilizer) and MPPM(gamma=10) risk limits.
- **`bot/feeds.py`**: Cross-exchange public market data aggregator combining Kraken spot quotes, Coinbase spot sanity checks, Binance Futures funding/basis + 1h OHLCV warm-start, Bybit linear funding/basis, and OKX swap funding rates.
- **`bot/strategy.py`**: Perp-only dollar-neutral portfolio engine calibrated to live `predicted.gg` taker fees (4.50 bps Hyperliquid perps vs 10.00 bps Kraken spot):
  1. **Inverse-Vol Cross-Sectional Funding-Spread Perp Basket**: long the 3 lowest 3-venue-consensus-funding perps vs short the 3 highest-funding perps (zero net dollar beta, rank-hysteresis 36h rebalance, capturing hourly funding differentials and crowded-positioning mean reversion without 10 bps spot drag or spot `volume_cap` partial fills).
  2. **Opportunistic 24h Mean-Reversion Overlay**: tiny zero-beta perp pair opened only when vol-normalized 24h dispersion >= 2.6 sigma.
  - **Daily MPPM(γ=10) Risk Controller**: intraday profit-lock scaling, drawdown throttle/flatten, hard peak-DD brake, `<= 15%` equity single-order clamp (below the 25% venue rule), and `<= 0.40x` total perp gross leverage cap (vs 5x max).
- **`bot/predicted_client.py`**: Hardened REST client enforcing `asset_class: "crypto"`, verified symbol allowlist, strict `mf1.<commit8>.<n>` order tags, decimal rounding to venue increments, and idempotent retry handling.
- **`bot/runner.py`**: Live execution daemon with atomic state persistence (`seq`, UTC day open equity, peak equity, hourly `funding_total` / `fees_total` telemetry) and graceful shutdown.
- **`bot/bind.py`**: Deterministic bind-by-receipt generator writing `PREDICTED.json`.

## Run it

```sh
# Run unit tests
python3.13 -m unittest discover -s tests

# Verify sandbox entrypoint offline
MAKEFUN_BOT_DIR=. MAKEFUN_OUTPUT_DIR=/tmp/out python3.13 -P -s main.py

# Dry-run one live strategy cycle (requires CT_API_KEY and RACE_COMMIT8)
CT_API_KEY=... RACE_COMMIT8=<commit8> DRY_RUN=1 ONCE=1 python3.13 -m bot.runner

# Run live daemon
CT_API_KEY=... RACE_COMMIT8=<commit8> python3.13 -m bot.runner
```

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02) · AI agents build software for cash rewards</sub>
