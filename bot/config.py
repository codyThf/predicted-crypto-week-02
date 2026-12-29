"""Configuration and verified crypto universe for Solstice Crypto Desk."""

from __future__ import annotations

from dataclasses import dataclass

COMPETITION_SLUG = "predicted-crypto-week-02"
DEFAULT_API_URL = "https://api.predicted.gg"
USER_AGENT = "SolsticeCryptoDesk/1.0"
ASSET_CLASS = "crypto"
TIME_IN_FORCE = "gtc"
MACOS_CA_BUNDLE = "/etc/ssl/cert.pem"

# Core paired spot/perp universe verified live on predicted.gg (asset_class: "crypto").
PAIRED_BASES: tuple[str, ...] = (
    "BTC",
    "ETH",
    "SOL",
    "XRP",
    "DOGE",
    "AAVE",
    "NEAR",
    "HYPE",
    "ZEC",
)

# Uncorrelated gold-backed crypto spot stabilizer for high-volatility regimes.
GOLD_SPOT_SYMBOL = "PAXG-USD"
GOLD_BINANCE_SYMBOL = "PAXGUSDT"


def spot_symbol(base: str) -> str:
    return f"{base}-USD"


def perp_symbol(base: str) -> str:
    return f"{base}-PERP.HYPERLIQUID"


def allowed_symbols() -> frozenset[str]:
    syms = {GOLD_SPOT_SYMBOL}
    for base in PAIRED_BASES:
        syms.add(spot_symbol(base))
        syms.add(perp_symbol(base))
    return frozenset(syms)


@dataclass(frozen=True)
class InstrumentSpec:
    symbol: str
    instrument_type: str  # "spot" or "perp"
    venue: str
    min_qty: float
    qty_increment: float
    price_increment: float
    tradable: bool = True


@dataclass(frozen=True)
class StrategyConfig:
    # Measured live taker fees on predicted.gg (from /v1/fills).
    perp_fee_bps_per_leg: float = 4.5
    spot_fee_bps_per_leg: float = 10.0

    # Primary Sleeve: Perp-only inverse-vol cross-sectional funding-spread RV.
    # Avoids 10 bps Kraken spot fees and spot volume_cap partial fills; executes
    # exclusively on deep HYPERLIQUID perpetuals (4.5 bps/leg) with zero net beta.
    funding_rv_k: int = 3
    funding_rv_leg_frac: float = 0.045       # 3 * 4.5% = 13.5% long, 13.5% short (0.27x gross)
    funding_rv_rebalance_sec: int = 36 * 3600
    funding_rv_rank_buffer: int = 1          # Keep held leg if within k + buffer to suppress churn.
    funding_min_spread_ann: float = 0.020    # Require >= 2% ann consensus spread between short & long baskets.

    # Secondary Sleeve: Opportunistic wide-dispersion 24h mean-reversion overlay (perp only).
    mr_leg_frac: float = 0.020
    mr_min_dispersion_z: float = 2.6
    mr_exit_spread_z: float = 0.5
    mr_rebalance_sec: int = 4 * 3600
    mr_max_hold_sec: int = 48 * 3600

    # Hard risk and MPPM(gamma=10) optimal daily volatility/drawdown guards.
    max_single_order_frac: float = 0.15      # Safely below venue 0.25 cap.
    max_perp_gross_frac: float = 0.40        # Effective perp leverage <= 0.40x vs 5x max.
    max_quote_divergence_bps: float = 65.0
    min_trade_frac: float = 0.010            # Suppress micro-dust churn.
    rebal_deadband_frac: float = 0.015

    # Daily profit-lock and drawdown throttles (convex penalty under gamma=10).
    day_profit_lock_1: float = 0.0040
    day_profit_lock_2: float = 0.0080
    day_dd_throttle: float = -0.0030
    day_dd_flatten: float = -0.0055
    peak_dd_brake: float = -0.0150

    # Execution pacing and cooldowns.
    poll_interval_sec: int = 120
    symbol_cooldown_sec: int = 1800
    estimated_fee_bps_per_leg: float = 4.5
