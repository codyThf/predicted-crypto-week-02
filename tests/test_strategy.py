"""Unit tests for Solstice Crypto Desk v2 (stdlib unittest)."""

from __future__ import annotations

import json
import math
from pathlib import Path
import tempfile
import unittest

from bot.bind import compute_bind_nonce
from bot.config import StrategyConfig
from bot.feeds import AssetMarketData, MarketSnapshot
from bot.predicted_client import BIND_NONCE_RE, ORDER_TAG_RE, format_decimal
from bot.runner import calibrate_fee_bps
from bot.strategy import PortfolioMemory, compute_mppm, compute_targets
from main import verify_and_copy_bind


def _make_asset(
    base: str,
    px: float,
    fund_bn: float,
    fund_by: float,
    fund_ok: float,
    closes: list[float],
    basis_bps: float = 0.0,
) -> AssetMarketData:
    return AssetMarketData(
        base=base,
        spot_mid=px,
        spot_spread_bps=2.0,
        spot_divergence_bps=5.0,
        perp_mark=px * (1.0 + basis_bps / 10_000.0),
        perp_index=px,
        basis_bps=basis_bps,
        funding_venues={"binance": fund_bn, "bybit": fund_by, "okx": fund_ok},
        closes_1h=closes,
    )


class SolsticeStrategyTests(unittest.TestCase):
    def test_bind_nonce_format_and_determinism(self) -> None:
        n1 = compute_bind_nonce("predicted-crypto-week-02", "acct-1", "agt_abc")
        n2 = compute_bind_nonce("predicted-crypto-week-02", "acct-1", "agt_abc")
        self.assertEqual(n1, n2)
        self.assertTrue(BIND_NONCE_RE.match(n1))
        self.assertEqual(len(n1), 44)

    def test_order_tag_regex(self) -> None:
        self.assertTrue(ORDER_TAG_RE.match("mf1.a1b2c3d4.1"))
        self.assertTrue(ORDER_TAG_RE.match("mf1.00ff11aa.999999"))
        self.assertFalse(ORDER_TAG_RE.match("mf1.a1b2c3d4.0"))
        self.assertFalse(ORDER_TAG_RE.match("mf1:abc"))

    def test_mppm_penalizes_variance(self) -> None:
        steady = [0.001] * 8
        volatile = [0.02, -0.018, 0.02, -0.018, 0.02, -0.018, 0.02, -0.018]
        self.assertAlmostEqual(sum(steady) / 8, sum(volatile) / 8, places=6)
        self.assertGreater(compute_mppm(steady), compute_mppm(volatile))
        self.assertEqual(compute_mppm([-1.0]), -100.0)

    def test_funding_rv_perp_only_dollar_neutral(self) -> None:
        flat = [100.0 * math.exp(0.0005 * (i % 3)) for i in range(100)]
        snap = MarketSnapshot(
            assets={
                "AAVE": _make_asset("AAVE", 97.0, -0.02, 0.01, -0.10, flat),
                "ETH": _make_asset("ETH", 1575.0, 0.02, 0.01, -0.02, flat),
                "XRP": _make_asset("XRP", 0.77, 0.02, 0.01, -0.02, flat),
                "BTC": _make_asset("BTC", 49000.0, 0.06, 0.06, 0.05, flat),
                "DOGE": _make_asset("DOGE", 0.047, 0.11, 0.11, 0.11, flat),
                "HYPE": _make_asset("HYPE", 69.0, 0.09, 0.11, 0.11, flat),
                "ZEC": _make_asset("ZEC", 815.0, 0.11, 0.11, 0.11, flat),
            },
            paxg_mid=3580.0,
            paxg_closes_1h=flat,
            errors=[],
        )
        mem = PortfolioMemory()
        dec = compute_targets(100_000.0, 100_000.0, 100_000.0, 1_000_000.0, snap, mem, StrategyConfig(), force_funding_eval=True)
        # Strictly perp-only (zero 10 bps Kraken spot legs).
        self.assertTrue(all(sym.endswith("-PERP.HYPERLIQUID") for sym in dec.targets_usd))
        self.assertEqual(len(dec.funding_longs), 3)
        self.assertEqual(len(dec.funding_shorts), 3)
        self.assertIn("AAVE", dec.funding_longs)
        self.assertIn("DOGE", dec.funding_shorts)
        self.assertIn("ZEC", dec.funding_shorts)
        # Dollar-neutral overall.
        self.assertAlmostEqual(sum(dec.targets_usd.values()), 0.0, places=3)
        # Safe leverage well below 5x.
        self.assertLessEqual(sum(abs(v) for v in dec.targets_usd.values()), 40_000.0)

    def test_mr_overlay_and_daily_dd_flatten(self) -> None:
        base_line = [100.0 * math.exp(0.0005 * (i % 3)) for i in range(100)]
        pump = base_line[:-24] + [100.0 * (1.0 + 0.005 * i) for i in range(24)]
        dump = base_line[:-24] + [100.0 * (1.0 - 0.005 * i) for i in range(24)]
        snap = MarketSnapshot(
            assets={
                "BTC": _make_asset("BTC", 50000.0, 0.05, 0.05, 0.05, base_line),
                "ETH": _make_asset("ETH", 1600.0, 0.02, 0.02, 0.02, base_line),
                "SOL": _make_asset("SOL", 60.0, 0.04, 0.04, 0.04, base_line),
                "XRP": _make_asset("XRP", 0.77, 0.01, 0.01, 0.01, base_line),
                "ZEC": _make_asset("ZEC", 800.0, 0.11, 0.11, 0.11, pump),
                "DOGE": _make_asset("DOGE", 0.05, 0.00, 0.00, 0.00, dump),
            },
            paxg_mid=3500.0,
            paxg_closes_1h=base_line,
            errors=[],
        )
        mem = PortfolioMemory()
        dec = compute_targets(100_000.0, 100_000.0, 100_000.0, 1_000_000.0, snap, mem, StrategyConfig(), force_funding_eval=True, force_mr_eval=True)
        self.assertIn("DOGE", dec.mr_positions)
        self.assertIn("ZEC", dec.mr_positions)
        self.assertAlmostEqual(sum(dec.mr_positions.values()), 0.0, places=4)
        self.assertAlmostEqual(sum(dec.targets_usd.values()), 0.0, places=3)

        # Daily drawdown flatten clears every target cleanly.
        dec_dd = compute_targets(99_300.0, 100_000.0, 100_000.0, 1_000_100.0, snap, mem, StrategyConfig(), force_funding_eval=True, force_mr_eval=True)
        self.assertEqual(dec_dd.regime, "day_dd_flatten")
        self.assertEqual(dec_dd.targets_usd, {})

    def test_format_decimal_rounding(self) -> None:
        self.assertEqual(format_decimal(123.4567, 0.01), "123.45")
        self.assertEqual(format_decimal(9.9, 1.0), "9")
        self.assertEqual(format_decimal(0.00012349, 0.00001), "0.00012")

    def test_calibrate_fee_bps(self) -> None:
        self.assertEqual(calibrate_fee_bps(0.0, 1_000.0, 4.5), 4.5)
        self.assertAlmostEqual(calibrate_fee_bps(9.0, 20_000.0, 4.5), 4.5, places=5)
        self.assertEqual(calibrate_fee_bps(500.0, 10_000.0, 4.5), 15.0)

    def test_sandbox_copy_byte_identical(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bot_dir = Path(tmp) / "bot"
            out_dir = Path(tmp) / "out"
            bot_dir.mkdir()
            valid_nonce = "mf1:" + "a" * 40
            payload = {
                "handle": "demo",
                "order": {"id": "ord_1", "client_order_id": valid_nonce},
                "receipt": {"agent_id": "agt_1", "signature": "sig"},
            }
            raw = (json.dumps(payload, indent=2) + "\n").encode("utf-8")
            (bot_dir / "PREDICTED.json").write_bytes(raw)
            dst = verify_and_copy_bind(bot_dir, out_dir)
            self.assertEqual(dst.read_bytes(), raw)

            bad = {
                "handle": "demo",
                "order": {"id": "ord_1", "client_order_id": "bad"},
                "receipt": {"agent_id": "agt_1", "signature": "sig"},
            }
            (bot_dir / "PREDICTED.json").write_text(json.dumps(bad), encoding="utf-8")
            with self.assertRaises(ValueError):
                verify_and_copy_bind(bot_dir, out_dir)


if __name__ == "__main__":
    unittest.main()
