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
    # Sleeve 1: Sticky delta-neutral cross-venue funding carry (long spot + short perp).
    # Diversified across up to 6 matched pairs at 8% equity per leg to minimize volume_cap risk
    # and naturally achieve >= 10 clean crypto fills early in the window.
    carry_max_pairs: int = 6
    carry_pair_frac: float = 0.08
    carry_max_gross_pair_frac: float = 0.48
    carry_entry_min_ann: float = 0.045
    carry_entry_min_venue_ann: float = 0.0
    carry_entry_min_net_ann: float = 0.020
    carry_exit_min_ann: float = -0.005
    carry_exit_min_venue_ann: float = -0.06
    carry_rebalance_sec: int = 2 * 3600
    carry_max_adverse_basis_bps: float = 25.0

    # Sleeve 2: Beta-neutral cross-sectional 24h mean-reversion RV (perp only).
    rv_leg_frac: float = 0.030
    rv_min_dispersion_z: float = 2.2
    rv_exit_spread_z: float = 0.6
    rv_rebalance_sec: int = 2 * 3600
    rv_max_hold_sec: int = 48 * 3600

    # Sleeve 3: Defensive gold stabilizer (PAXG-USD) during crypto stress regimes.
    gold_hedge_frac: float = 0.06
    stress_vol_threshold: float = 0.052
    stress_ret24_threshold: float = -0.025

    # Hard risk and MPPM(gamma=10) optimal daily volatility/drawdown guards.
    max_single_order_frac: float = 0.18  # Safely below venue 0.25 cap.
    max_perp_gross_frac: float = 0.62    # Effective perp leverage <= 0.62x vs 5x max.
    max_spot_gross_frac: float = 0.60
    max_quote_divergence_bps: float = 65.0
    min_trade_frac: float = 0.010        # Suppress micro-dust churn.
    rebal_deadband_frac: float = 0.012

    # Daily profit-lock and drawdown throttles (convex penalty under gamma=10).
    day_profit_lock_1: float = 0.0040
    day_profit_lock_2: float = 0.0080
    day_dd_throttle: float = -0.0025
    day_dd_flatten: float = -0.0050
    peak_dd_brake: float = -0.0150

    # Execution pacing and cooldowns.
    poll_interval_sec: int = 120
    symbol_cooldown_sec: int = 1800
    estimated_fee_bps_per_leg: float = 2.0
