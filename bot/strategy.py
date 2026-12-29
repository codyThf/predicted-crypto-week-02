"""Solstice MPPM(gamma=10) multi-sleeve crypto portfolio engine (pure stdlib math).

Sleeves:
1. Sticky delta-neutral funding carry: long XXX-USD spot + short XXX-PERP.HYPERLIQUID
   selected strictly by 3-venue funding consensus (Binance, Bybit, OKX).
2. Beta-neutral cross-sectional 24h mean-reversion RV: long oversold perp vs short
   overextended perp only when cross-sectional dispersion is wide and daily risk is calm.
3. Defensive spot gold stabilizer (PAXG-USD) during high-volatility crypto selloffs.

Daily UTC profit-lock and drawdown throttles shape the return distribution specifically
for MPPM(gamma=10), which penalizes left-tail losses exponentially via (1+r)^(-9).
"""

from __future__ import annotations

from dataclasses import dataclass, field
import math

from bot.config import GOLD_SPOT_SYMBOL, PAIRED_BASES, StrategyConfig, perp_symbol, spot_symbol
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


def realized_daily_vol(closes_1h: list[float], lookback: int = 96) -> float:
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
    return max(0.008, math.sqrt(var) * math.sqrt(24.0))


def return_over_bars(closes_1h: list[float], bars: int) -> float:
    if len(closes_1h) <= bars or closes_1h[-bars - 1] <= 0.0:
        return 0.0
    return closes_1h[-1] / closes_1h[-bars - 1] - 1.0


@dataclass
class PortfolioMemory:
    active_carry: dict[str, float] = field(default_factory=dict)  # base -> matched USD notional
    active_rv: dict[str, float] = field(default_factory=dict)     # base -> signed USD notional (perp)
    rv_entered_at: float = 0.0
    last_carry_eval_ts: float = 0.0
    last_rv_eval_ts: float = 0.0
    funding_ema: dict[str, float] = field(default_factory=dict)   # base -> smoothed annualized funding


@dataclass(frozen=True)
class TargetDecision:
    targets_usd: dict[str, float]       # symbol -> target signed USD notional
    carry_pairs: dict[str, float]       # base -> matched carry USD notional
    rv_positions: dict[str, float]      # base -> signed perp RV USD notional
    gold_usd: float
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


def _carry_score(
    data: AssetMarketData,
    smoothed_ann: float,
    cfg: StrategyConfig,
    fee_bps_per_leg: float | None = None,
) -> tuple[float, float, float]:
    """Return (net_score_ann, median_ann, min_venue_ann).

    Round-trip crossing of a quoted bid-ask spread costs two half-spreads (= 1.0 * spread_bps),
    plus 4 leg executions (spot entry/exit + perp entry/exit) at fee_bps_per_leg, amortized over
    the 7-day race horizon.
    """
    med = smoothed_ann if math.isfinite(smoothed_ann) else data.funding_median_ann
    min_v = data.funding_min_ann
    fee_bps = cfg.estimated_fee_bps_per_leg if fee_bps_per_leg is None else max(0.0, min(15.0, fee_bps_per_leg))
    adverse_basis_frac = max(0.0, -data.basis_bps) / 10_000.0
    rt_cost_frac = (data.spot_spread_bps + fee_bps * 4.0) / 10_000.0
    ann_drag = (adverse_basis_frac + rt_cost_frac) * (365.0 / 7.0)
    return med - ann_drag, med, min_v


def compute_risk_scale(day_return: float, peak_drawdown: float, cfg: StrategyConfig) -> tuple[float, str]:
    """Shape risk budget specifically for MPPM(gamma=10) asymmetric left-tail penalty."""
    if peak_drawdown <= cfg.peak_dd_brake:
        return 0.0, "peak_dd_brake"
    if day_return <= cfg.day_dd_flatten:
        return 0.0, "day_dd_flatten"
    if day_return <= cfg.day_dd_throttle:
        return 0.50, "day_dd_throttle"
    if day_return >= cfg.day_profit_lock_2:
        return 0.25, "profit_lock_tight"
    if day_return >= cfg.day_profit_lock_1:
        return 0.50, "profit_lock"
    return 1.0, "normal"


def compute_targets(
    equity: float,
    day_open_equity: float,
    peak_equity: float,
    now_ts: float,
    snapshot: MarketSnapshot,
    memory: PortfolioMemory,
    cfg: StrategyConfig = StrategyConfig(),
    force_carry_eval: bool = False,
    force_rv_eval: bool = False,
    fee_bps_per_leg: float | None = None,
) -> TargetDecision:
    """Compute desired symbol-level USD exposures across all three Solstice sleeves."""
    update_funding_ema(memory, snapshot)
    day_ret = (equity - day_open_equity) / day_open_equity if day_open_equity > 0.0 else 0.0
    peak_dd = (equity - peak_equity) / peak_equity if peak_equity > 0.0 else 0.0
    risk_scale, regime = compute_risk_scale(day_ret, peak_dd, cfg)

    # Filter healthy assets with tight cross-exchange quote agreement.
    healthy: dict[str, AssetMarketData] = {
        b: d
        for b, d in snapshot.assets.items()
        if b in PAIRED_BASES
        and d.spot_mid > 0.0
        and d.spot_divergence_bps <= cfg.max_quote_divergence_bps
        and len(d.funding_venues) >= 2
    }

    # --- Sleeve 1: Sticky Delta-Neutral Cross-Venue Funding Carry ---
    carry_due = force_carry_eval or not memory.active_carry or (now_ts - memory.last_carry_eval_ts) >= cfg.carry_rebalance_sec
    new_carry: dict[str, float] = dict(memory.active_carry)
    eff_fee_bps = cfg.estimated_fee_bps_per_leg if fee_bps_per_leg is None else max(0.0, min(15.0, fee_bps_per_leg))
    diagnostics: dict[str, float] = {"fee_bps_est": round(eff_fee_bps, 2)}
    if carry_due and healthy:
        memory.last_carry_eval_ts = now_ts
        scored: list[tuple[float, str, float, float]] = []
        for base, data in healthy.items():
            net_s, med_s, min_v = _carry_score(
                data,
                memory.funding_ema.get(base, data.funding_median_ann),
                cfg,
                fee_bps_per_leg=eff_fee_bps,
            )
            diagnostics[f"carry_net_{base}"] = round(net_s, 4)
            scored.append((net_s, base, med_s, min_v))

        # Apply exit hysteresis to existing positions to suppress fee churn.
        for base in list(new_carry.keys()):
            if base not in healthy:
                continue
            net_s, med_s, min_v = _carry_score(
                healthy[base],
                memory.funding_ema.get(base, healthy[base].funding_median_ann),
                cfg,
                fee_bps_per_leg=eff_fee_bps,
            )
            if med_s < cfg.carry_exit_min_ann or min_v < cfg.carry_exit_min_venue_ann:
                del new_carry[base]

        # Cap carry footprint during severe peak drawdown brake.
        max_pairs = 2 if peak_dd <= cfg.peak_dd_brake else cfg.carry_max_pairs
        while len(new_carry) > max_pairs:
            weakest = min(new_carry.keys(), key=lambda b: memory.funding_ema.get(b, 0.0))
            del new_carry[weakest]

        # Fill open slots with highest consensus carry pairs passing every gate.
        scored.sort(key=lambda row: row[0], reverse=True)
        pair_notional = min(equity * cfg.carry_pair_frac, equity * cfg.max_single_order_frac)
        for net_s, base, med_s, min_v in scored:
            if len(new_carry) >= max_pairs:
                break
            if base in new_carry:
                continue
            data = healthy[base]
            if (
                med_s >= cfg.carry_entry_min_ann
                and min_v >= cfg.carry_entry_min_venue_ann
                and net_s >= cfg.carry_entry_min_net_ann
                and data.basis_bps >= -cfg.carry_max_adverse_basis_bps
            ):
                new_carry[base] = pair_notional

        # Enforce total matched carry gross cap.
        max_carry_total = equity * cfg.carry_max_gross_pair_frac
        cur_carry_total = sum(new_carry.values())
        if cur_carry_total > max_carry_total and cur_carry_total > 0.0:
            shrink = max_carry_total / cur_carry_total
            new_carry = {b: v * shrink for b, v in new_carry.items()}

    # --- Sleeve 2: Beta-Neutral 24h Cross-Sectional Mean-Reversion RV ---
    new_rv: dict[str, float] = dict(memory.active_rv)
    rv_due = (
        force_rv_eval
        or (now_ts - memory.last_rv_eval_ts) >= cfg.rv_rebalance_sec
        or risk_scale <= 0.0
    )
    if risk_scale <= 0.0:
        new_rv.clear()
        memory.rv_entered_at = 0.0
        memory.last_rv_eval_ts = now_ts
    elif rv_due and len(healthy) >= 5:
        memory.last_rv_eval_ts = now_ts
        z_scores: dict[str, float] = {}
        vols: dict[str, float] = {}
        for base, data in healthy.items():
            if len(data.closes_1h) < 30:
                continue
            vol_d = realized_daily_vol(data.closes_1h, lookback=96)
            r24 = return_over_bars(data.closes_1h, 24)
            z24 = r24 / vol_d if vol_d > 0.0 else 0.0
            # Light funding awareness: lean short toward higher positive funding, long toward lower.
            fund_adj = max(-0.25, min(0.25, data.funding_median_ann * 2.0))
            z_scores[base] = z24 + fund_adj
            vols[base] = vol_d

        if len(z_scores) >= 5:
            ranked = sorted(z_scores.keys(), key=lambda b: z_scores[b])
            low_b, high_b = ranked[0], ranked[-1]
            spread_z = z_scores[high_b] - z_scores[low_b]
            diagnostics["rv_spread_z"] = round(spread_z, 3)

            if new_rv:
                held_longs = [b for b, v in new_rv.items() if v > 0.0]
                held_shorts = [b for b, v in new_rv.items() if v < 0.0]
                age_sec = now_ts - memory.rv_entered_at if memory.rv_entered_at > 0.0 else 0.0
                if held_longs and held_shorts and held_longs[0] in z_scores and held_shorts[0] in z_scores:
                    cur_spread = z_scores[held_shorts[0]] - z_scores[held_longs[0]]
                    if cur_spread < cfg.rv_exit_spread_z or age_sec >= cfg.rv_max_hold_sec:
                        new_rv.clear()
                        memory.rv_entered_at = 0.0
                    else:
                        leg = equity * cfg.rv_leg_frac * risk_scale
                        new_rv = {held_longs[0]: leg, held_shorts[0]: -leg}
                elif age_sec >= cfg.rv_max_hold_sec:
                    new_rv.clear()
                    memory.rv_entered_at = 0.0

            if not new_rv and spread_z >= cfg.rv_min_dispersion_z and risk_scale >= 0.50:
                leg = equity * cfg.rv_leg_frac * risk_scale
                new_rv = {low_b: leg, high_b: -leg}
                memory.rv_entered_at = now_ts

    # --- Sleeve 3: Defensive Gold Spot Stabilizer (PAXG-USD) ---
    gold_usd = 0.0
    btc_data = healthy.get("BTC")
    if btc_data and snapshot.paxg_mid > 0.0 and len(btc_data.closes_1h) >= 30 and risk_scale >= 0.0:
        btc_vol = realized_daily_vol(btc_data.closes_1h, lookback=72)
        btc_r24 = return_over_bars(btc_data.closes_1h, 24)
        paxg_r24 = return_over_bars(snapshot.paxg_closes_1h, 24) if len(snapshot.paxg_closes_1h) >= 26 else 0.0
        diagnostics["btc_vol_d"] = round(btc_vol, 4)
        diagnostics["btc_r24"] = round(btc_r24, 4)
        if (btc_vol >= cfg.stress_vol_threshold or btc_r24 <= cfg.stress_ret24_threshold) and paxg_r24 >= -0.004:
            gold_usd = equity * cfg.gold_hedge_frac

    # Combine sleeves into symbol-level target USD notionals.
    targets: dict[str, float] = {}
    for base, notional in new_carry.items():
        if notional > 0.0:
            s_sym = spot_symbol(base)
            p_sym = perp_symbol(base)
            targets[s_sym] = targets.get(s_sym, 0.0) + notional
            targets[p_sym] = targets.get(p_sym, 0.0) - notional

    for base, signed_notional in new_rv.items():
        if abs(signed_notional) > 0.0:
            p_sym = perp_symbol(base)
            targets[p_sym] = targets.get(p_sym, 0.0) + signed_notional

    if gold_usd > 0.0:
        targets[GOLD_SPOT_SYMBOL] = gold_usd

    # Enforce hard gross exposure caps (spot & perp) so leverage never approaches liquidation.
    perp_syms = [s for s in targets if s.endswith("-PERP.HYPERLIQUID")]
    perp_gross = sum(abs(targets[s]) for s in perp_syms)
    max_perp_gross = equity * cfg.max_perp_gross_frac
    if perp_gross > max_perp_gross and perp_gross > 0.0:
        factor = max_perp_gross / perp_gross
        for s in perp_syms:
            targets[s] *= factor

    spot_syms = [s for s in targets if s.endswith("-USD")]
    spot_gross = sum(max(0.0, targets[s]) for s in spot_syms)
    max_spot_gross = equity * cfg.max_spot_gross_frac
    if spot_gross > max_spot_gross and spot_gross > 0.0:
        factor = max_spot_gross / spot_gross
        for s in spot_syms:
            targets[s] *= factor

    # Drop near-zero dust targets.
    targets = {s: v for s, v in targets.items() if abs(v) >= equity * cfg.min_trade_frac}

    memory.active_carry = new_carry
    memory.active_rv = new_rv

    return TargetDecision(
        targets_usd=targets,
        carry_pairs=new_carry,
        rv_positions=new_rv,
        gold_usd=gold_usd,
        risk_scale=risk_scale,
        regime=regime,
        day_return=day_ret,
        peak_drawdown=peak_dd,
        diagnostics=diagnostics,
    )
