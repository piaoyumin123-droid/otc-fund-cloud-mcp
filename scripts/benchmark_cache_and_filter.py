#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Micro-benchmark for otc-fund-cloud-mcp:
1. /tmp atomic pickle cache hit latency vs simulated network fetch.
2. Regex filtering throughput across 10,000 fund names.
"""

from __future__ import annotations

import sys
import tempfile
import time
import types
from pathlib import Path

import pandas as pd

for mod_name in ("akshare", "yfinance", "requests", "google", "google.cloud", "google.cloud.storage"):
    if mod_name not in sys.modules:
        sys.modules[mod_name] = types.ModuleType(mod_name)
if not hasattr(sys.modules["google.cloud"], "storage"):
    sys.modules["google.cloud"].storage = sys.modules["google.cloud.storage"]

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import quant_core  # noqa: E402


def main() -> None:
    # 1. Regex filter throughput on 10,000 fund names
    sample_names = [
        "国联安中证全指半导体产品与设备ETF联接C",
        "银华日利货币ETF",
        "华夏恒生科技ETF发起式联接(QDII)C",
        "国泰上证10年期国债ETF",
        "国泰黄金ETF联接C",
    ] * 2000

    t0 = time.perf_counter()
    kept = [n for n in sample_names if not quant_core.BOND_OR_MMF_ETF_RE.search(n)]
    regex_ms = (time.perf_counter() - t0) * 1000

    # 2. Cache hit latency on a 500-row ETF DataFrame
    df_sample = pd.DataFrame({
        "code": [f"51{i:04d}" for i in range(500)],
        "price": [1.0 + i * 0.001 for i in range(500)],
        "pct": [(i % 10) - 5.0 for i in range(500)],
    })

    with tempfile.TemporaryDirectory() as tmp:
        quant_core.CACHE_DIR = Path(tmp)
        quant_core._cached_df("bench_etf", lambda: df_sample, ttl=600)

        runs = 100
        t1 = time.perf_counter()
        for _ in range(runs):
            quant_core._cached_df("bench_etf", lambda: df_sample, ttl=600)
        avg_cache_ms = ((time.perf_counter() - t1) * 1000) / runs

    print(f"regex_filter_10k_ms={regex_ms:.2f} kept={len(kept)}/{len(sample_names)}")
    print(f"cache_hit_500rows_avg_ms={avg_cache_ms:.3f} (over {runs} runs)")


if __name__ == "__main__":
    main()
