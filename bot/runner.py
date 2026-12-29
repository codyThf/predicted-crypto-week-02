"""Live trading daemon for Solstice Crypto Desk on predicted.gg (stdlib only)."""

from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import signal
import sys
import time
from typing import Any

from bot.config import ASSET_CLASS, GOLD_SPOT_SYMBOL, InstrumentSpec, StrategyConfig, TIME_IN_FORCE
from bot.feeds import MarketSnapshot, collect_market_snapshot
from bot.predicted_client import PredictedAPIError, PredictedClient, format_decimal
from bot.strategy import PortfolioMemory, TargetDecision, compute_targets

COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$", re.IGNORECASE)
_STOP_REQUESTED = False


def _handle_stop(signum: int, _frame: Any) -> None:
    global _STOP_REQUESTED
    _STOP_REQUESTED = True
    print(f"[{_utc_now()}] signal {signum} received, shutting down cleanly", flush=True)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _utc_day() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _load_state(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _reference_price(symbol: str, snapshot: MarketSnapshot) -> float:
    if symbol == GOLD_SPOT_SYMBOL:
        return snapshot.paxg_mid
    base = symbol.split("-", 1)[0]
    asset = snapshot.assets.get(base)
    if not asset:
        return 0.0
    if symbol.endswith("-PERP.HYPERLIQUID"):
        return asset.perp_mark if asset.perp_mark > 0.0 else asset.spot_mid
    return asset.spot_mid


def _build_orders(
    equity: float,
    targets: dict[str, float],
    positions: dict[str, tuple[float, str, float]],  # symbol -> (qty_signed, qty_abs_text, mark_or_avg)
    instruments: dict[str, InstrumentSpec],
    snapshot: MarketSnapshot,
    cfg: StrategyConfig,
    last_trade_ts: dict[str, float],
    now_ts: float,
) -> list[tuple[str, str, float, dict[str, Any]]]:
    """Produce ordered (symbol, side, delta_usd, order_body_without_cid) legs.

    Executes spot buys alongside matching perp shorts closely together, and closes
    reductions before opening new risk so margin headroom stays maximal.
    """
    all_syms = sorted(set(targets.keys()) | set(positions.keys()))
    reductions: list[tuple[str, str, float, dict[str, Any]]] = []
    openings: list[tuple[str, str, float, dict[str, Any]]] = []

    for sym in all_syms:
        spec = instruments.get(sym)
        if not spec or not spec.tradable:
            continue
        is_perp = sym.endswith("-PERP.HYPERLIQUID")
        px = _reference_price(sym, snapshot)
        qty_signed, _, pos_px = positions.get(sym, (0.0, "0", 0.0))
        if px <= 0.0:
            px = pos_px
        if px <= 0.0:
            continue

        cur_usd = qty_signed * px
        tgt_usd = targets.get(sym, 0.0)
        if not is_perp and tgt_usd < 0.0:
            tgt_usd = 0.0  # Spot coins are long-only.

        delta_usd = tgt_usd - cur_usd
        is_full_close = abs(tgt_usd) < 1e-6 and abs(qty_signed) > 0.0
        min_delta = equity * (cfg.min_trade_frac if is_full_close else cfg.rebal_deadband_frac)
        if not is_full_close and abs(delta_usd) < min_delta:
            continue

        # Respect per-symbol cooldown except on full risk exits.
        if not is_full_close and (now_ts - last_trade_ts.get(sym, 0.0)) < cfg.symbol_cooldown_sec:
            continue

        # Clamp single-order expansion below venue 25% equity rule.
        max_order_usd = equity * cfg.max_single_order_frac
        is_reducing = (cur_usd > 0.0 and delta_usd < 0.0) or (cur_usd < 0.0 and delta_usd > 0.0)
        if not is_reducing and abs(delta_usd) > max_order_usd:
            delta_usd = math.copysign(max_order_usd, delta_usd)

        side = "buy" if delta_usd > 0.0 else "sell"
        abs_usd = abs(delta_usd)
        qty_float = abs_usd / px
        if is_full_close:
            qty_float = abs(qty_signed)

        if not is_full_close and qty_float < spec.min_qty:
            continue

        qty_text = format_decimal(qty_float, spec.qty_increment)
        if float(qty_text) <= 0.0:
            continue
        if is_full_close and spec.instrument_type == "spot":
            qty_text = format_decimal(abs(qty_signed), spec.qty_increment)

        body: dict[str, Any] = {
            "symbol": sym,
            "asset_class": ASSET_CLASS,
            "side": side,
            "type": "market",
            "time_in_force": TIME_IN_FORCE,
        }
        # Prefer notional on spot buys; exact qty on sells and perpetuals.
        if side == "buy" and not is_perp and not is_full_close:
            body["notional"] = f"{abs_usd:.2f}"
        else:
            body["qty"] = qty_text

        entry = (sym, side, abs_usd, body)
        if is_reducing:
            reductions.append(entry)
        else:
            openings.append(entry)

    # Interleave paired spot + perp openings by base coin to minimize momentary basis exposure.
    openings.sort(key=lambda row: (row[0].split("-", 1)[0], 0 if row[0].endswith("-USD") else 1))
    return reductions + openings


def calibrate_fee_bps(fees_total: float, cum_filled_notional: float, fallback_bps: float) -> float:
    """Estimate live per-leg fee bps from realized venue fees once sufficient notional fills."""
    if cum_filled_notional < 5_000.0 or fees_total < 0.0:
        return fallback_bps
    realized_bps = (fees_total / cum_filled_notional) * 10_000.0
    return max(0.0, min(15.0, realized_bps))


def _load_bind_handle() -> str:
    bind_path = Path(__file__).resolve().parent.parent / "PREDICTED.json"
    if not bind_path.is_file():
        return ""
    try:
        doc = json.loads(bind_path.read_text(encoding="utf-8"))
        return str(doc.get("handle") or "")
    except Exception:
        return ""


def _check_leg_imbalances(
    carry_pairs: dict[str, float],
    positions: dict[str, tuple[float, str, float]],
    snapshot: MarketSnapshot,
    equity: float,
) -> list[str]:
    warnings: list[str] = []
    for base in sorted(carry_pairs):
        s_sym = f"{base}-USD"
        p_sym = f"{base}-PERP.HYPERLIQUID"
        s_qty = positions.get(s_sym, (0.0, "0", 0.0))[0]
        p_qty = positions.get(p_sym, (0.0, "0", 0.0))[0]
        s_px = _reference_price(s_sym, snapshot)
        p_px = _reference_price(p_sym, snapshot)
        net_usd = s_qty * s_px + p_qty * p_px
        if abs(net_usd) > equity * 0.025:
            warnings.append(f"{base}: net=${net_usd:+,.0f}")
    return warnings


def run_cycle(
    client: PredictedClient,
    commit8: str,
    cfg: StrategyConfig,
    persisted: dict[str, Any],
    memory: PortfolioMemory,
    instruments: dict[str, InstrumentSpec],
    kline_cache: dict[str, list[float]],
    dry_run: bool = False,
    force_eval: bool = False,
    agent_handle: str = "",
) -> TargetDecision:
    now_ts = time.time()
    account = client.get_account()
    equity = float(account.get("equity") or 0.0)
    if not math.isfinite(equity) or equity <= 0.0:
        raise RuntimeError(f"Invalid account equity: {account.get('equity')!r}")

    fees_total = float(account.get("fees_total") or 0.0)
    funding_total = float(account.get("funding_total") or 0.0)
    cum_notional = float(persisted.get("cum_filled_notional") or 0.0)
    fee_bps_est = calibrate_fee_bps(fees_total, cum_notional, cfg.estimated_fee_bps_per_leg)

    # Track UTC day rollover and peak equity for MPPM(gamma=10) risk control.
    today = _utc_day()
    if persisted.get("utc_day") != today or not persisted.get("day_open_equity"):
        persisted["utc_day"] = today
        persisted["day_open_equity"] = equity
    day_open_equity = float(persisted["day_open_equity"])
    peak_equity = max(float(persisted.get("peak_equity") or equity), equity)
    persisted["peak_equity"] = peak_equity

    # Refresh 1h klines periodically (every 30 minutes).
    if now_ts - float(persisted.get("last_kline_refresh_ts") or 0.0) >= 1800.0:
        kline_cache.clear()
        persisted["last_kline_refresh_ts"] = now_ts

    snapshot = collect_market_snapshot(kline_cache=kline_cache)
    if snapshot.errors:
        print(f"[{_utc_now()}] feed notes: {'; '.join(snapshot.errors[:4])}", file=sys.stderr, flush=True)

    # Parse live positions.
    raw_positions = client.get_positions()
    positions: dict[str, tuple[float, str, float]] = {}
    for item in raw_positions:
        sym = str(item.get("symbol") or "")
        qty_txt = str(item.get("qty") or "0")
        qty_val = float(qty_txt)
        side_str = str(item.get("side") or "").lower()
        if side_str == "short" and qty_val > 0.0:
            qty_val = -qty_val
        px = float(item.get("mark_price") or item.get("avg_entry_price") or 0.0)
        if sym and abs(qty_val) > 0.0:
            positions[sym] = (qty_val, qty_txt, px)

    decision = compute_targets(
        equity=equity,
        day_open_equity=day_open_equity,
        peak_equity=peak_equity,
        now_ts=now_ts,
        snapshot=snapshot,
        memory=memory,
        cfg=cfg,
        force_carry_eval=force_eval,
        force_rv_eval=force_eval,
        fee_bps_per_leg=fee_bps_est,
    )

    last_trade_ts: dict[str, float] = persisted.setdefault("last_trade_ts", {})
    planned = _build_orders(
        equity=equity,
        targets=decision.targets_usd,
        positions=positions,
        instruments=instruments,
        snapshot=snapshot,
        cfg=cfg,
        last_trade_ts=last_trade_ts,
        now_ts=now_ts,
    )

    imbalances = _check_leg_imbalances(decision.carry_pairs, positions, snapshot, equity)
    rv_z = decision.diagnostics.get("rv_spread_z")
    print(
        f"[{_utc_now()}] eq=${equity:,.2f} day={decision.day_return*100:+.3f}% dd={decision.peak_drawdown*100:+.3f}% "
        f"fees=${fees_total:.2f} ({fee_bps_est:.1f}bps) fund=${funding_total:+.2f} regime={decision.regime} "
        f"carry={sorted(decision.carry_pairs.keys())} rv={decision.rv_positions} rv_z={rv_z} planned={len(planned)}",
        flush=True,
    )
    if imbalances:
        print(f"  [LEG-CHECK] imbalance detected: {', '.join(imbalances)}", file=sys.stderr, flush=True)

    seq = max(int(persisted.get("seq") or 0), int(now_ts))
    for sym, side, abs_usd, body in planned:
        if dry_run:
            print(f"  [DRY-RUN] {side.upper()} {sym} ~${abs_usd:,.2f} body={body}", flush=True)
            continue
        seq += 1
        cid = f"mf1.{commit8}.{seq}"
        order_req = dict(body)
        order_req["client_order_id"] = cid
        persisted["seq"] = seq
        try:
            accepted = client.place_order(order_req, allow_bind=False)
            order_obj = accepted.get("order") or {}
            receipt_obj = accepted.get("receipt") or {}
            oid = receipt_obj.get("order_id") or order_obj.get("id") or ""
            status = order_obj.get("status") or "accepted"
            last_trade_ts[sym] = now_ts
            persisted["orders_sent"] = int(persisted.get("orders_sent") or 0) + 1
            persisted["cum_filled_notional"] = cum_notional + abs_usd
            cum_notional = float(persisted["cum_filled_notional"])
            print(
                f"  [ORDER] {side.upper()} {sym} ~${abs_usd:,.2f} cid={cid} oid={oid} status={status}",
                flush=True,
            )
        except PredictedAPIError as exc:
            print(f"  [REFUSED] {sym} cid={cid} {exc}", file=sys.stderr, flush=True)
        except Exception as exc:
            print(f"  [ERROR] {sym} cid={cid} {exc}", file=sys.stderr, flush=True)

    # Periodic compliance snapshot against predicted.gg window endpoint (hourly).
    if not dry_run and agent_handle and (now_ts - float(persisted.get("last_window_check_ts") or 0.0)) >= 3600.0:
        persisted["last_window_check_ts"] = now_ts
        try:
            win = client.get_window(agent_handle, "2026-12-28T21:54:00Z", "2027-01-04T21:54:00Z")
            gates = win.get("gates") or {}
            summary = win.get("summary") or {}
            print(
                f"  [WINDOW] fills={gates.get('window_fills')} ooc={gates.get('out_of_class_fills')} "
                f"tagged={gates.get('tagged_orders')}/{gates.get('orders_accepted')} liq={gates.get('liquidations')} "
                f"mppm10={summary.get('mppm_gamma10')} mdd={summary.get('max_drawdown')}",
                flush=True,
            )
        except Exception as exc:
            print(f"  [WINDOW-ERR] {exc}", file=sys.stderr, flush=True)

    # Persist hourly funding telemetry and strategy memory.
    funding_hist = persisted.setdefault("funding_history", [])
    if not funding_hist or (now_ts - float(funding_hist[-1]["ts"])) >= 3600.0:
        funding_hist.append({"ts": int(now_ts), "funding_total": funding_total, "fees_total": fees_total, "equity": equity})
        if len(funding_hist) > 200:
            del funding_hist[:-200]

    persisted["memory"] = asdict(memory)
    return decision


def _restore_memory(persisted: dict[str, Any]) -> PortfolioMemory:
    raw = persisted.get("memory")
    if not isinstance(raw, dict):
        return PortfolioMemory()
    return PortfolioMemory(
        active_carry={str(k): float(v) for k, v in (raw.get("active_carry") or {}).items()},
        active_rv={str(k): float(v) for k, v in (raw.get("active_rv") or {}).items()},
        rv_entered_at=float(raw.get("rv_entered_at") or 0.0),
        last_carry_eval_ts=float(raw.get("last_carry_eval_ts") or 0.0),
        last_rv_eval_ts=float(raw.get("last_rv_eval_ts") or 0.0),
        funding_ema={str(k): float(v) for k, v in (raw.get("funding_ema") or {}).items()},
    )


def main() -> int:
    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)

    base_url = os.environ.get("PREDICTED_API_URL", "").strip() or os.environ.get("CT_API_URL", "").strip() or "https://api.predicted.gg"
    api_key = os.environ.get("CT_API_KEY", "").strip()
    commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
    if not api_key:
        print("Missing CT_API_KEY environment variable", file=sys.stderr)
        return 1
    if not COMMIT8_RE.match(commit8):
        print("RACE_COMMIT8 must be exactly 8 lowercase hex characters", file=sys.stderr)
        return 1

    dry_run = os.environ.get("DRY_RUN", "") == "1"
    run_once = os.environ.get("ONCE", "") == "1"
    state_path = Path(
        os.environ.get("STATE_FILE", "").strip()
        or str(Path.home() / ".makefun" / "bot-state" / "predicted-crypto-week-02.json")
    )
    poll_sec = max(30, int(os.environ.get("POLL_INTERVAL_SEC", "120")))

    cfg = StrategyConfig(poll_interval_sec=poll_sec)
    client = PredictedClient(base_url, api_key)
    instruments = client.get_crypto_instruments()
    persisted = _load_state(state_path)
    memory = _restore_memory(persisted)
    agent_handle = os.environ.get("PREDICTED_AGENT_HANDLE", "").strip() or _load_bind_handle()
    kline_cache: dict[str, list[float]] = {}

    print(
        f"[{_utc_now()}] Solstice Crypto Desk starting (commit8={commit8}, handle={agent_handle or 'unset'}, "
        f"instruments={len(instruments)}, dry_run={dry_run}, poll={poll_sec}s, state={state_path})",
        flush=True,
    )

    first = True
    while not _STOP_REQUESTED:
        try:
            run_cycle(
                client=client,
                commit8=commit8,
                cfg=cfg,
                persisted=persisted,
                memory=memory,
                instruments=instruments,
                kline_cache=kline_cache,
                dry_run=dry_run,
                force_eval=first,
                agent_handle=agent_handle,
            )
            if not dry_run:
                _save_state(state_path, persisted)
        except Exception as exc:
            print(f"[{_utc_now()}] cycle exception: {exc}", file=sys.stderr, flush=True)
        first = False
        if run_once:
            break
        for _ in range(poll_sec):
            if _STOP_REQUESTED:
                break
            time.sleep(1)

    if not dry_run:
        _save_state(state_path, persisted)
    print(f"[{_utc_now()}] Solstice Crypto Desk exited cleanly", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
