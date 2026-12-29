"""Solstice MPPM(gamma=10) perp-only funding-spread & mean-reversion engine (stdlib).

Empirical fee measurement on predicted.gg (/v1/fills) showed:
- HYPERLIQUID perpetuals: 4.50 bps/leg taker fee, deep liquidity, zero spot volume_cap issues
- KRAKEN spot coins:      10.00 bps/leg taker fee and tight per-minute volume_cap

Accordingly, v2 executes strictly on dollar-neutral HYPERLIQUID perpetual baskets:
1. Primary Sleeve (Inverse-Vol Cross-Sectional Funding-Spread RV):
   Long the k lowest 3-venue-consensus-funding perps vs short the k highest-funding perps
   (inverse-volatility weighted, zero net dollar beta, rank-hysteresis 36h rebalance).
   Captures both hourly funding differentials and crowded-positioning mean reversion.
2. Secondary Sleeve (Opportunistic 24h Mean-Reversion Overlay):
   Tiny zero-beta perp pair opened only when vol-normalized 24h dispersion >= 2.6 sigma.

Daily UTC profit-lock and drawdown throttles shape returns for MPPM(gamma=10)'s convex
left-tail penalty ((1 + r)^-9).
"""

from __future__ import annotations

from dataclasses import dataclass, field
import math

from bot.config import PAIRED_BASES, StrategyConfig, perp_symbol
from bot.feeds import AssetMarketData, MarketSnapshot


def compute_mppm(daily_returns: list[float], rf_daily: float = 0.00001, gamma: float = 10.0) -> float:
    """Compute annualized MPPM(gamma) matching make.fun's sealed scorer definition."""
    if not daily_returns:
        return 0.0
    if any(1.0 + r <= 0.0 for r in daily_returns):
        return -100.0
    one_minus_g = 1.0 - gamma
    g_sum = sum(((1.0 + r) / (1.0 + rf_daily)) ** one_minus_g for r in daily_returns)
    return (365.0 / one_minus_g) * math.log(g_sum / len(daily_returns))


def realized_daily_vol(closes_1h: list[float], lookback: int = 72) -> float:
    """Annualize hourly log-return standard deviation to daily units."""
    tail = closes_1h[-(lookback + 1) :] if len(closes_1h) > lookback + 1 else closes_1h
    if len(tail) < 12:
        return 0.035
    rets: list[float] = []
    for i in range(1, len(tail)):
        p0, p1 = tail[i - 1], tail[i]
        if p0 > 0.0 and p1 > 0.0:
            rets.append(math.log(p1 / p0))
    if len(rets) < 6:
        return 0.035
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return max(0.015, math.sqrt(var) * math.sqrt(24.0))


def return_over_bars(closes_1h: list[float], bars: int) -> float:
    if len(closes_1h) <= bars or closes_1h[-bars - 1] <= 0.0:
        return 0.0
    return closes_1h[-1] / closes_1h[-bars - 1] - 1.0


@dataclass
class PortfolioMemory:
    active_funding_longs: list[str] = field(default_factory=list)
    active_funding_shorts: list[str] = field(default_factory=list)
    active_mr: dict[str, float] = field(default_factory=dict)  # base -> signed USD notional (perp)
    mr_entered_at: float = 0.0
    last_funding_eval_ts: float = 0.0
    last_mr_eval_ts: float = 0.0
    funding_ema: dict[str, float] = field(default_factory=dict)  # base -> smoothed annualized funding


@dataclass(frozen=True)
class TargetDecision:
    targets_usd: dict[str, float]        # symbol -> target signed USD notional
    funding_longs: list[str]
    funding_shorts: list[str]
    mr_positions: dict[str, float]
    risk_scale: float
    regime: str
    day_return: float
    peak_drawdown: float
    diagnostics: dict[str, float]


def update_funding_ema(memory: PortfolioMemory, snapshot: MarketSnapshot, alpha: float = 0.25) -> None:
    for base, data in snapshot.assets.items():
        if not data.funding_venues:
            continue
        cur = data.funding_median_ann
        prev = memory.funding_ema.get(base)
        if prev is None or not math.isfinite(prev):
            memory.funding_ema[base] = cur
        else:
            memory.funding_ema[base] = (1.0 - alpha) * prev + alpha * cur


def compute_risk_scale(day_return: float, peak_drawdown: float, cfg: StrategyConfig) -> tuple[float, str]:
    """Shape risk budget specifically for MPPM(gamma=10) asymmetric left-tail penalty."""
    if peak_drawdown <= cfg.peak_dd_brake:
        return 0.0, "peak_dd_brake"
    if day_return <= cfg.day_dd_flatten:
        return 0.0, "day_dd_flatten"
    if day_return <= cfg.day_dd_throttle:
        return 0.50, "day_dd_throttle"
    if day_return >= cfg.day_profit_lock_2:
        return 0.30, "profit_lock_tight"
    if day_return >= cfg.day_profit_lock_1:
        return 0.55, "profit_lock"
    return 1.0, "normal"


def _select_with_hysteresis(
    ranked_asc: list[str],
    prev_longs: list[str],
    prev_shorts: list[str],
    k: int,
    buffer: int,
) -> tuple[list[str], list[str]]:
    """Keep held legs inside rank buffer to avoid unnecessary 4.5 bps flips on tied funding."""
    rank_idx = {b: i for i, b in enumerate(ranked_asc)}
    n = len(ranked_asc)
    keep_long_cut = min(n, k + buffer)
    keep_short_cut = max(0, n - k - buffer)

    longs: list[str] = [b for b in prev_longs if b in rank_idx and rank_idx[b] < keep_long_cut][:k]
    for b in ranked_asc:
        if len(longs) >= k:
            break
        if b not in longs:
            longs.append(b)

    shorts: list[str] = [
        b for b in prev_shorts if b in rank_idx and rank_idx[b] >= keep_short_cut and b not in longs
    ][:k]
    for b in reversed(ranked_asc):
        if len(shorts) >= k:
            break
        if b not in shorts and b not in longs:
            shorts.append(b)

    return longs, shorts


def _inverse_vol_weights(bases: list[str], vols: dict[str, float], side_gross: float) -> dict[str, float]:
    if not bases or side_gross <= 0.0:
        return {}
    inv = [1.0 / max(0.015, vols.get(b, 0.035)) for b in bases]
    total = sum(inv)
    if total <= 0.0:
        eq_w = side_gross / len(bases)
        return {b: eq_w for b in bases}
    return {b: side_gross * (w / total) for b, w in zip(bases, inv)}


def compute_targets(
    equity: float,
    day_open_equity: float,
    peak_equity: float,
    now_ts: float,
    snapshot: MarketSnapshot,
    memory: PortfolioMemory,
    cfg: StrategyConfig = StrategyConfig(),
    force_funding_eval: bool = False,
    force_mr_eval: bool = False,
    fee_bps_per_leg: float | None = None,
) -> TargetDecision:
    """Compute dollar-neutral perpetual target exposures across both Solstice v2 sleeves."""
    update_funding_ema(memory, snapshot)
    day_ret = (equity - day_open_equity) / day_open_equity if day_open_equity > 0.0 else 0.0
    peak_dd = (equity - peak_equity) / peak_equity if peak_equity > 0.0 else 0.0
    risk_scale, regime = compute_risk_scale(day_ret, peak_dd, cfg)

    eff_fee_bps = cfg.estimated_fee_bps_per_leg if fee_bps_per_leg is None else max(0.0, min(15.0, fee_bps_per_leg))
    diagnostics: dict[str, float] = {"fee_bps_est": round(eff_fee_bps, 2)}

    healthy: dict[str, AssetMarketData] = {
        b: d
        for b, d in snapshot.assets.items()
        if b in PAIRED_BASES
        and d.spot_mid > 0.0
        and d.spot_divergence_bps <= cfg.max_quote_divergence_bps
        and len(d.funding_venues) >= 2
    }

    vols: dict[str, float] = {b: realized_daily_vol(d.closes_1h, lookback=72) for b, d in healthy.items()}
    funding_longs = list(memory.active_funding_longs)
    funding_shorts = list(memory.active_funding_shorts)
    new_mr: dict[str, float] = dict(memory.active_mr)

    # Hard risk flatten: exit everything into cash until next UTC day or peak recovery.
    if risk_scale <= 0.0:
        funding_longs.clear()
        funding_shorts.clear()
        new_mr.clear()
        memory.mr_entered_at = 0.0
        memory.active_funding_longs = funding_longs
        memory.active_funding_shorts = funding_shorts
        memory.active_mr = new_mr
        return TargetDecision(
            targets_usd={},
            funding_longs=[],
            funding_shorts=[],
            mr_positions={},
            risk_scale=risk_scale,
            regime=regime,
            day_return=day_ret,
            peak_drawdown=peak_dd,
            diagnostics=diagnostics,
        )

    # --- Sleeve 1: Inverse-Vol Cross-Sectional Funding-Spread Perp Basket ---
    funding_due = (
        force_funding_eval
        or not (funding_longs and funding_shorts)
        or (now_ts - memory.last_funding_eval_ts) >= cfg.funding_rv_rebalance_sec
    )
    if funding_due and len(healthy) >= cfg.funding_rv_k * 2:
        memory.last_funding_eval_ts = now_ts
        ranked_asc = sorted(
            healthy.keys(),
            key=lambda b: (memory.funding_ema.get(b, healthy[b].funding_median_ann), -healthy[b].basis_bps),
        )
        cand_longs, cand_shorts = _select_with_hysteresis(
            ranked_asc,
            funding_longs,
            funding_shorts,
            cfg.funding_rv_k,
            cfg.funding_rv_rank_buffer,
        )
        avg_long_f = sum(memory.funding_ema.get(b, 0.0) for b in cand_longs) / len(cand_longs)
        avg_short_f = sum(memory.funding_ema.get(b, 0.0) for b in cand_shorts) / len(cand_shorts)
        spread_ann = avg_short_f - avg_long_f
        diagnostics["fund_spread_ann"] = round(spread_ann, 4)
        diagnostics["fund_long_ann"] = round(avg_long_f, 4)
        diagnostics["fund_short_ann"] = round(avg_short_f, 4)
        if spread_ann >= cfg.funding_min_spread_ann or (funding_longs and funding_shorts):
            funding_longs = cand_longs
            funding_shorts = cand_shorts

    # --- Sleeve 2: Opportunistic Wide-Dispersion 24h Mean-Reversion Overlay ---
    mr_due = force_mr_eval or (now_ts - memory.last_mr_eval_ts) >= cfg.mr_rebalance_sec
    if mr_due and len(healthy) >= 6:
        memory.last_mr_eval_ts = now_ts
        z_scores: dict[str, float] = {}
        for base, data in healthy.items():
            if len(data.closes_1h) < 30:
                continue
            vd = vols.get(base, 0.035)
            r24 = return_over_bars(data.closes_1h, 24)
            z24 = r24 / vd if vd > 0.0 else 0.0
            fund_adj = max(-0.20, min(0.20, memory.funding_ema.get(base, data.funding_median_ann) * 2.0))
            z_scores[base] = z24 + fund_adj

        if len(z_scores) >= 6:
            ranked_z = sorted(z_scores.keys(), key=lambda b: z_scores[b])
            lo_b, hi_b = ranked_z[0], ranked_z[-1]
            disp_z = z_scores[hi_b] - z_scores[lo_b]
            diagnostics["mr_spread_z"] = round(disp_z, 3)

            if new_mr:
                held_l = [b for b, v in new_mr.items() if v > 0.0]
                held_s = [b for b, v in new_mr.items() if v < 0.0]
                age_sec = now_ts - memory.mr_entered_at if memory.mr_entered_at > 0.0 else 0.0
                if held_l and held_s and held_l[0] in z_scores and held_s[0] in z_scores:
                    cur_spread = z_scores[held_s[0]] - z_scores[held_l[0]]
                    if cur_spread < cfg.mr_exit_spread_z or age_sec >= cfg.mr_max_hold_sec:
                        new_mr.clear()
                        memory.mr_entered_at = 0.0
                    else:
                        leg = equity * cfg.mr_leg_frac * risk_scale
                        new_mr = {held_l[0]: leg, held_s[0]: -leg}
                elif age_sec >= cfg.mr_max_hold_sec:
                    new_mr.clear()
                    memory.mr_entered_at = 0.0

            if not new_mr and disp_z >= cfg.mr_min_dispersion_z and risk_scale >= 0.50:
                leg = equity * cfg.mr_leg_frac * risk_scale
                new_mr = {lo_b: leg, hi_b: -leg}
                memory.mr_entered_at = now_ts

    # Combine both perp-only sleeves into symbol-level USD targets.
    targets: dict[str, float] = {}
    side_gross = equity * cfg.funding_rv_leg_frac * cfg.funding_rv_k * risk_scale
    for base, amt in _inverse_vol_weights(funding_longs, vols, side_gross).items():
        p_sym = perp_symbol(base)
        targets[p_sym] = targets.get(p_sym, 0.0) + amt
    for base, amt in _inverse_vol_weights(funding_shorts, vols, side_gross).items():
        p_sym = perp_symbol(base)
        targets[p_sym] = targets.get(p_sym, 0.0) - amt

    for base, signed_amt in new_mr.items():
        p_sym = perp_symbol(base)
        targets[p_sym] = targets.get(p_sym, 0.0) + signed_amt

    # Enforce hard perp gross leverage cap (<= 0.40x vs 5x venue limit).
    perp_gross = sum(abs(v) for v in targets.values())
    max_perp_gross = equity * cfg.max_perp_gross_frac
    if perp_gross > max_perp_gross and perp_gross > 0.0:
        factor = max_perp_gross / perp_gross
        targets = {s: v * factor for s, v in targets.items()}

    # Drop dust targets; any legacy spot holdings automatically map to $0 and close cleanly.
    targets = {s: v for s, v in targets.items() if abs(v) >= equity * cfg.min_trade_frac}

    memory.active_funding_longs = funding_longs
    memory.active_funding_shorts = funding_shorts
    memory.active_mr = new_mr

    return TargetDecision(
        targets_usd=targets,
        funding_longs=funding_longs,
        funding_shorts=funding_shorts,
        mr_positions=new_mr,
        risk_scale=risk_scale,
        regime=regime,
        day_return=day_ret,
        peak_drawdown=peak_dd,
        diagnostics=diagnostics,
    )
