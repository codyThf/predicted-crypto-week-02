"""Multi-exchange public market data and funding consensus feeds (stdlib only).

Aggregates Kraken spot quotes, Coinbase spot quotes, Binance Futures funding/mark/index
and 1h OHLCV history, Bybit linear funding/basis, and OKX perpetual funding rates.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import math
import os
import ssl
from typing import Any
from urllib.request import Request, urlopen

from bot.config import GOLD_BINANCE_SYMBOL, MACOS_CA_BUNDLE, PAIRED_BASES, USER_AGENT


def build_ssl_context() -> ssl.SSLContext:
    """Create a verified TLS context using macOS cert bundle when present."""
    if os.path.isfile(MACOS_CA_BUNDLE):
        return ssl.create_default_context(cafile=MACOS_CA_BUNDLE)
    return ssl.create_default_context()


def http_get_json(url: str, timeout: float = 15.0) -> Any:
    ctx = build_ssl_context()
    req = Request(
        url,
        headers={
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        },
    )
    with urlopen(req, context=ctx, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


@dataclass(frozen=True)
class AssetMarketData:
    base: str
    spot_mid: float
    spot_spread_bps: float
    spot_divergence_bps: float
    perp_mark: float
    perp_index: float
    basis_bps: float
    funding_venues: dict[str, float]  # venue -> annualized funding rate
    closes_1h: list[float]

    @property
    def funding_median_ann(self) -> float:
        vals = sorted(self.funding_venues.values())
        if not vals:
            return 0.0
        mid = len(vals) // 2
        if len(vals) % 2 == 1:
            return vals[mid]
        return 0.5 * (vals[mid - 1] + vals[mid])

    @property
    def funding_min_ann(self) -> float:
        if not self.funding_venues:
            return 0.0
        return min(self.funding_venues.values())


@dataclass(frozen=True)
class MarketSnapshot:
    assets: dict[str, AssetMarketData]
    paxg_mid: float
    paxg_closes_1h: list[float]
    errors: list[str]


def _median(values: list[float]) -> float:
    ordered = sorted(values)
    n = len(ordered)
    if n == 0:
        return 0.0
    if n % 2 == 1:
        return ordered[n // 2]
    return 0.5 * (ordered[n // 2 - 1] + ordered[n // 2])


def fetch_kraken_tickers(bases: tuple[str, ...]) -> tuple[dict[str, tuple[float, float]], float]:
    """Return ({base: (mid, spread_bps)}, paxg_mid) from Kraken public ticker."""
    pairs = [f"{b}/USD" for b in bases] + ["PAXG/USD"]
    query = ",".join(pairs)
    doc = http_get_json(f"https://api.kraken.com/0/public/Ticker?assetVersion=1&pair={query}")
    result = doc.get("result") or {}
    out: dict[str, tuple[float, float]] = {}
    for base in bases:
        row = result.get(f"{base}/USD")
        if not isinstance(row, dict):
            continue
        ask = float(row["a"][0])
        bid = float(row["b"][0])
        if ask > 0.0 and bid > 0.0 and ask >= bid:
            mid = 0.5 * (ask + bid)
            spread_bps = (ask - bid) / mid * 10_000.0
            out[base] = (mid, spread_bps)
    paxg_mid = 0.0
    paxg_row = result.get("PAXG/USD")
    if isinstance(paxg_row, dict):
        ask = float(paxg_row["a"][0])
        bid = float(paxg_row["b"][0])
        if ask > 0.0 and bid > 0.0:
            paxg_mid = 0.5 * (ask + bid)
    return out, paxg_mid


def fetch_coinbase_mids(bases: tuple[str, ...]) -> dict[str, float]:
    """Fetch Coinbase spot mid prices for cross-exchange sanity checks."""
    mids: dict[str, float] = {}
    for base in bases:
        try:
            row = http_get_json(f"https://api.exchange.coinbase.com/products/{base}-USD/ticker", timeout=8.0)
            bid = float(row.get("bid") or 0.0)
            ask = float(row.get("ask") or 0.0)
            if bid > 0.0 and ask > 0.0 and ask >= bid:
                mids[base] = 0.5 * (bid + ask)
        except Exception:
            continue
    return mids


def fetch_binance_premium_index(bases: tuple[str, ...]) -> dict[str, tuple[float, float, float]]:
    """Return {base: (mark, index, annualized_funding)} from Binance Futures."""
    rows = http_get_json("https://fapi.binance.com/fapi/v1/premiumIndex", timeout=12.0)
    wanted = {f"{b}USDT": b for b in bases}
    out: dict[str, tuple[float, float, float]] = {}
    if isinstance(rows, list):
        for row in rows:
            sym = row.get("symbol", "")
            base = wanted.get(sym)
            if not base:
                continue
            mark = float(row.get("markPrice") or 0.0)
            idx = float(row.get("indexPrice") or 0.0)
            fr8h = float(row.get("lastFundingRate") or 0.0)
            if mark > 0.0 and idx > 0.0 and math.isfinite(fr8h):
                out[base] = (mark, idx, fr8h * 3.0 * 365.0)
    return out


def fetch_bybit_funding(bases: tuple[str, ...]) -> dict[str, tuple[float, float]]:
    """Return {base: (basis_bps, annualized_funding)} from Bybit Linear."""
    doc = http_get_json("https://api.bybit.com/v5/market/tickers?category=linear", timeout=12.0)
    wanted = {f"{b}USDT": b for b in bases}
    out: dict[str, tuple[float, float]] = {}
    items = (doc.get("result") or {}).get("list") or []
    for row in items:
        base = wanted.get(row.get("symbol", ""))
        if not base:
            continue
        mark = float(row.get("markPrice") or 0.0)
        idx = float(row.get("indexPrice") or 0.0)
        fr8h = float(row.get("fundingRate") or 0.0)
        if mark > 0.0 and idx > 0.0 and math.isfinite(fr8h):
            basis_bps = (mark - idx) / idx * 10_000.0
            out[base] = (basis_bps, fr8h * 3.0 * 365.0)
    return out


def fetch_okx_funding(bases: tuple[str, ...]) -> dict[str, float]:
    """Return {base: annualized_funding} from OKX USDT-SWAP."""
    out: dict[str, float] = {}
    for base in bases:
        try:
            doc = http_get_json(
                f"https://www.okx.com/api/v5/public/funding-rate?instId={base}-USDT-SWAP",
                timeout=8.0,
            )
            data = doc.get("data") or []
            if data:
                fr8h = float(data[0].get("fundingRate") or 0.0)
                if math.isfinite(fr8h):
                    out[base] = fr8h * 3.0 * 365.0
        except Exception:
            continue
    return out


def fetch_binance_klines_1h(base: str, limit: int = 128, spot: bool = False) -> list[float]:
    """Fetch trailing 1h close prices from Binance for warm-started vol/z-score features."""
    if spot:
        url = f"https://api.binance.com/api/v3/klines?symbol={base}&interval=1h&limit={limit}"
    else:
        url = f"https://fapi.binance.com/fapi/v1/klines?symbol={base}USDT&interval=1h&limit={limit}"
    rows = http_get_json(url, timeout=12.0)
    closes: list[float] = []
    if isinstance(rows, list):
        for row in rows:
            px = float(row[4])
            if math.isfinite(px) and px > 0.0:
                closes.append(px)
    return closes


def collect_market_snapshot(
    bases: tuple[str, ...] = PAIRED_BASES,
    kline_cache: dict[str, list[float]] | None = None,
) -> MarketSnapshot:
    """Gather synchronized multi-venue quotes, funding consensus, and 1h klines."""
    errors: list[str] = []
    kraken: dict[str, tuple[float, float]] = {}
    paxg_mid = 0.0
    try:
        kraken, paxg_mid = fetch_kraken_tickers(bases)
    except Exception as exc:
        errors.append(f"kraken: {exc}")

    coinbase: dict[str, float] = {}
    try:
        coinbase = fetch_coinbase_mids(bases)
    except Exception as exc:
        errors.append(f"coinbase: {exc}")

    binance_prem: dict[str, tuple[float, float, float]] = {}
    try:
        binance_prem = fetch_binance_premium_index(bases)
    except Exception as exc:
        errors.append(f"binance_prem: {exc}")

    bybit: dict[str, tuple[float, float]] = {}
    try:
        bybit = fetch_bybit_funding(bases)
    except Exception as exc:
        errors.append(f"bybit: {exc}")

    okx: dict[str, float] = {}
    try:
        okx = fetch_okx_funding(bases)
    except Exception as exc:
        errors.append(f"okx: {exc}")

    cache = kline_cache if kline_cache is not None else {}
    assets: dict[str, AssetMarketData] = {}
    for base in bases:
        refs: list[float] = []
        spread_bps = 15.0
        if base in kraken:
            refs.append(kraken[base][0])
            spread_bps = kraken[base][1]
        if base in coinbase:
            refs.append(coinbase[base])
        if base in binance_prem:
            refs.append(binance_prem[base][1])
        if not refs:
            errors.append(f"no spot ref for {base}")
            continue
        spot_mid = _median(refs)
        max_dev = max(abs(r - spot_mid) / spot_mid * 10_000.0 for r in refs) if len(refs) > 1 else 0.0

        perp_mark = spot_mid
        perp_index = spot_mid
        basis_vals: list[float] = []
        venues: dict[str, float] = {}
        if base in binance_prem:
            perp_mark, perp_index, bn_fund = binance_prem[base]
            venues["binance"] = bn_fund
            basis_vals.append((perp_mark - perp_index) / perp_index * 10_000.0)
        if base in bybit:
            by_basis, by_fund = bybit[base]
            venues["bybit"] = by_fund
            basis_vals.append(by_basis)
        if base in okx:
            venues["okx"] = okx[base]
        basis_bps = _median(basis_vals) if basis_vals else 0.0

        closes = cache.get(base)
        if not closes:
            try:
                closes = fetch_binance_klines_1h(base, limit=128, spot=False)
                cache[base] = closes
            except Exception as exc:
                errors.append(f"klines {base}: {exc}")
                closes = []

        assets[base] = AssetMarketData(
            base=base,
            spot_mid=spot_mid,
            spot_spread_bps=spread_bps,
            spot_divergence_bps=max_dev,
            perp_mark=perp_mark,
            perp_index=perp_index,
            basis_bps=basis_bps,
            funding_venues=venues,
            closes_1h=list(closes),
        )

    paxg_closes = cache.get("PAXG")
    if not paxg_closes:
        try:
            paxg_closes = fetch_binance_klines_1h(GOLD_BINANCE_SYMBOL, limit=96, spot=True)
            cache["PAXG"] = paxg_closes
        except Exception as exc:
            errors.append(f"klines PAXG: {exc}")
            paxg_closes = []

    return MarketSnapshot(
        assets=assets,
        paxg_mid=paxg_mid,
        paxg_closes_1h=list(paxg_closes),
        errors=errors,
    )
