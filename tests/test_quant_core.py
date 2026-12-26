#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Unit tests for otc-fund-cloud-mcp core utilities, cache TTL, and risk filters.
Compatible with both `pytest` and `python3 -m unittest`, running completely offline.
"""

from __future__ import annotations

import math
import os
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

# Stub heavy optional cloud/market SDKs if not installed in minimal environments
for mod_name in (
    "akshare",
    "yfinance",
    "numpy",
    "pandas",
    "requests",
    "google",
    "google.cloud",
    "google.cloud.storage",
):
    if mod_name not in sys.modules:
        try:
            __import__(mod_name)
        except ImportError:
            sys.modules[mod_name] = types.ModuleType(mod_name)

if not hasattr(sys.modules["google.cloud"], "storage"):
    sys.modules["google.cloud"].storage = sys.modules["google.cloud.storage"]
if not hasattr(sys.modules["pandas"], "DataFrame"):
    sys.modules["pandas"].DataFrame = dict

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import quant_core  # noqa: E402


class TestSafeFloat(unittest.TestCase):
    def test_valid_numbers(self):
        cases = [
            ("12.34%", 12.34),
            ("1,234.56", 1234.56),
            (-3.5, -3.5),
            ("  0.00  ", 0.0),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertAlmostEqual(quant_core._safe_float(raw), expected, places=5)

    def test_invalid_returns_default(self):
        for raw in (None, "", "--", "---", "None", "nan", "NaN", "N/A", float("nan")):
            with self.subTest(raw=raw):
                self.assertEqual(quant_core._safe_float(raw, default=-1.0), -1.0)
                self.assertTrue(math.isnan(quant_core._safe_float(raw)))


class TestBondAndMoneyMarketFilter(unittest.TestCase):
    def test_filters_out_bond_and_mmf(self):
        for name in (
            "银华日利货币ETF",
            "国泰上证10年期国债ETF",
            "博时中证可转债及可交换债券ETF",
            "海富通中证短融ETF",
            "城投债ETF",
        ):
            with self.subTest(name=name):
                self.assertIsNotNone(quant_core.BOND_OR_MMF_ETF_RE.search(name))

    def test_keeps_equity_and_commodity_funds(self):
        for name in (
            "国联安中证全指半导体产品与设备ETF联接C",
            "华夏恒生科技ETF发起式联接(QDII)C",
            "国泰黄金ETF联接C",
            "招商中证白酒指数(LOF)C",
        ):
            with self.subTest(name=name):
                self.assertIsNone(quant_core.BOND_OR_MMF_ETF_RE.search(name))


class TestDiskCacheTTL(unittest.TestCase):
    def test_cache_hit_and_expiry(self):
        with tempfile.TemporaryDirectory() as tmp:
            orig_dir = quant_core.CACHE_DIR
            quant_core.CACHE_DIR = Path(tmp)
            try:
                calls = {"n": 0}

                def fetcher():
                    calls["n"] += 1
                    return {"code": "512480", "val": calls["n"]}

                r1 = quant_core._cached_df("unit_test_etf", fetcher, ttl=60)
                r2 = quant_core._cached_df("unit_test_etf", fetcher, ttl=60)
                self.assertEqual(calls["n"], 1)
                self.assertEqual(r1, r2)

                cache_file = Path(tmp) / "unit_test_etf.pkl"
                old = time.time() - 120
                os.utime(cache_file, (old, old))

                r3 = quant_core._cached_df("unit_test_etf", fetcher, ttl=60)
                self.assertEqual(calls["n"], 2)
                self.assertEqual(r3["val"], 2)
            finally:
                quant_core.CACHE_DIR = orig_dir


class TestPortfolioFallback(unittest.TestCase):
    def test_load_portfolio_without_gcs_returns_default(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("BRIEF_BUCKET", None)
            portfolio = quant_core.load_portfolio()
            self.assertEqual(portfolio["risk_rules"]["min_hold_days"], 7)
            self.assertEqual(portfolio["risk_rules"]["penalty_redemption_fee_pct"], 1.5)
            self.assertGreaterEqual(len(portfolio["watchlist"]), 4)


if __name__ == "__main__":
    unittest.main()
