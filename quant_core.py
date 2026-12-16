#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
云端场外公募基金短周期（7~30天）全套量化核心引擎 (quant_core.py)

纯云原生设计：
1. 台账 portfolio.json 与每日 14:35 快照（latest.json / history/YYYY-MM-DD.json）全量持久化至 GCS。
2. 优先新浪 ETF 实时源（首尔云机房 0 限流/0 502）+ 天天基金轻量估值 + yfinance 跨境（3033.HK 恒生科技）。
3. 内置 10 分钟 /tmp 缓存、7 天 1.5% 惩罚性赎回费硬红线、债基过滤、>22% 巨额赎回异常基过滤与防追高乖离警示。
"""

from __future__ import annotations

import datetime as dt
import json
import math
import os
import pickle
import re
import time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import akshare as ak
import numpy as np
import pandas as pd
import requests
import yfinance as yf
from google.cloud import storage

SH_TZ = ZoneInfo("Asia/Shanghai")
CACHE_DIR = Path("/tmp/cloud_fund_cache")
CACHE_TTL_SEC = 600

HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
    ),
    "Referer": "https://fund.eastmoney.com/",
}

BOND_OR_MMF_ETF_RE = re.compile(
    r"(?:货币|添益|银华日利|短融|政金|国债|地债|城投|可转债|公司债|国开|信用债|科创债|基准做市债|债ETF|30年|10年|5年债)"
)

DEFAULT_PORTFOLIO: dict[str, Any] = {
    "updated_at": "",
    "risk_rules": {
        "min_hold_days": 7,
        "penalty_redemption_fee_pct": 1.5,
        "default_stop_loss_pct": -6.0,
        "default_take_profit_pct": 12.0,
        "overheat_ma20_bias_pct": 8.0,
        "c_share_annual_service_fee_pct": 0.4,
    },
    "watchlist": [
        {"code": "007301", "name": "国联安中证全指半导体产品与设备ETF联接C", "proxy_etf": "512480", "market": "CN"},
        {"code": "012414", "name": "招商中证白酒指数(LOF)C", "proxy_etf": "512690", "market": "CN"},
        {"code": "013403", "name": "华夏恒生科技ETF发起式联接(QDII)C", "proxy_etf": "513180", "market": "HK"},
        {"code": "004253", "name": "国泰黄金ETF联接C", "proxy_etf": "518880", "market": "GOLD"},
    ],
    "holdings": [],
}


def _safe_float(val: Any, default: float = float("nan")) -> float:
    if val is None:
        return default
    if isinstance(val, (int, float)):
        return float(val) if not math.isnan(float(val)) else default
    s = str(val).strip().replace("%", "").replace(",", "")
    if not s or s in ("--", "---", "None", "nan", "NaN"):
        return default
    try:
        return float(s)
    except ValueError:
        return default


def _cached_df(cache_key: str, fetcher, ttl: int = CACHE_TTL_SEC) -> pd.DataFrame:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    p = CACHE_DIR / f"{cache_key}.pkl"
    if p.exists() and (time.time() - p.stat().st_mtime) < ttl:
        try:
            with p.open("rb") as f:
                return pickle.load(f)
        except Exception:
            pass
    df = fetcher()
    try:
        tmp = p.with_suffix(".pkl.tmp")
        with tmp.open("wb") as f:
            pickle.dump(df, f)
        os.replace(tmp, p)
    except Exception:
        pass
    return df


# ==============================================================================
# GCS 持久化读写（portfolio.json 与每日 14:35 快照）
# ==============================================================================

def _get_bucket():
    name = os.environ.get("BRIEF_BUCKET", "").strip()
    if not name:
        return None
    return storage.Client().bucket(name)


def load_portfolio() -> dict[str, Any]:
    bkt = _get_bucket()
    if bkt is not None:
        try:
            blob = bkt.blob("portfolio.json")
            if blob.exists():
                return json.loads(blob.download_as_text(encoding="utf-8"))
        except Exception:
            pass
    local_fb = Path("/tmp/cloud_portfolio_fallback.json")
    if local_fb.exists():
        return json.loads(local_fb.read_text(encoding="utf-8"))
    pf = json.loads(json.dumps(DEFAULT_PORTFOLIO))
    pf["updated_at"] = dt.datetime.now(SH_TZ).isoformat(timespec="seconds")
    return pf


def save_portfolio(data: dict[str, Any]) -> str:
    data["updated_at"] = dt.datetime.now(SH_TZ).isoformat(timespec="seconds")
    raw = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    bkt = _get_bucket()
    if bkt is not None:
        bkt.blob("portfolio.json").upload_from_string(raw, content_type="application/json")
        return f"gs://{bkt.name}/portfolio.json"
    local_fb = Path("/tmp/cloud_portfolio_fallback.json")
    local_fb.write_text(raw, encoding="utf-8")
    return str(local_fb)


# ==============================================================================
# 确定性核心指标与场外规则计算
# ==============================================================================

def is_cn_trading_day(target_date: dt.date) -> bool:
    if target_date.weekday() >= 5:
        return False
    try:
        cal = _cached_df("cn_trade_cal", lambda: ak.tool_trade_date_hist_sina(), ttl=43200)
        dates = set(cal["trade_date"].astype(str).str.slice(0, 10))
        return target_date.isoformat() in dates
    except Exception:
        return True


def get_cutoff_window_status(now_sh: dt.datetime | None = None) -> dict[str, Any]:
    now = now_sh or dt.datetime.now(SH_TZ)
    wd = now.weekday()
    hhmm = now.hour * 100 + now.minute
    if wd >= 5:
        phase, note = "WEEKEND_CLOSED", "周末休市，当前下单顺延至下一交易日 15:00 净值确认。"
    elif hhmm < 930:
        phase, note = "PRE_MARKET", "A 股盘前，建议 14:30~14:50 再做尾盘决策。"
    elif 930 <= hhmm < 1420:
        phase, note = "INTRADAY_OBSERVE", "盘中观察时段，离 15:00 截单尚早，避免早盘盲目追高。"
    elif 1420 <= hhmm < 1500:
        mins_left = (15 * 60) - (now.hour * 60 + now.minute)
        phase, note = "DECISION_WINDOW", f"黄金尾盘窗口！距 15:00 截单剩约 {mins_left} 分钟（A股 T+1 / QDII 通常 T+2）。"
    else:
        phase, note = "AFTER_CUTOFF", "已过今日 15:00 截单，此时下单按下一交易日净值确认。"
    return {"beijing_time": now.strftime("%Y-%m-%d %H:%M:%S"), "phase": phase, "note": note}


def calc_hold_status(buy_date_str: str, today: dt.date | None = None, min_hold_days: int = 7, penalty_fee_pct: float = 1.5) -> dict[str, Any]:
    ref_day = today or dt.datetime.now(SH_TZ).date()
    buy_day = dt.date.fromisoformat(buy_date_str[:10])
    days_held = (ref_day - buy_day).days
    is_locked = days_held < min_hold_days
    fee_pct = penalty_fee_pct if is_locked else 0.0
    return {
        "buy_date": buy_day.isoformat(),
        "days_held": days_held,
        "is_locked_7d": is_locked,
        "days_to_free": max(0, min_hold_days - days_held),
        "unlock_date": (buy_day + dt.timedelta(days=min_hold_days)).isoformat(),
        "redemption_fee_pct": fee_pct,
        "status_tag": f"LOCKED_7D_PENALTY({fee_pct}%)" if is_locked else "FREE_REDEMPTION(0%)",
    }


def calc_net_pnl(cost_nav: float, current_nav: float, amount: float, redemption_fee_pct: float) -> dict[str, float]:
    if cost_nav <= 0 or current_nav <= 0 or amount <= 0:
        return {"gross_return_pct": 0.0, "net_return_pct": 0.0, "gross_pnl": 0.0, "redemption_fee": 0.0, "net_pnl": 0.0}
    ratio = current_nav / cost_nav
    mv = amount * ratio
    fee = mv * (redemption_fee_pct / 100.0)
    net_mv = mv - fee
    return {
        "gross_return_pct": round((ratio - 1.0) * 100.0, 2),
        "net_return_pct": round(((net_mv / amount) - 1.0) * 100.0, 2),
        "gross_pnl": round(mv - amount, 2),
        "redemption_fee": round(fee, 2),
        "net_pnl": round(net_mv - amount, 2),
    }


def compute_fund_metrics(nav_df: pd.DataFrame, overheat_bias_pct: float = 8.0) -> dict[str, Any]:
    df = nav_df.copy()
    df["nav"] = pd.to_numeric(df["nav"], errors="coerce")
    df = df.dropna(subset=["nav"]).sort_values("date").reset_index(drop=True)
    n = len(df)
    if n < 22:
        raise ValueError(f"有效净值样本不足（仅 {n} 条）")

    navs = df["nav"].to_numpy(dtype=float)
    last_nav = float(navs[-1])

    def _ret(k: int) -> float:
        base = float(navs[max(0, n - 1 - k)])
        return ((last_nav / base) - 1.0) * 100.0 if base > 0 else 0.0

    ret_5d, ret_20d, ret_60d = _ret(5), _ret(20), _ret(min(60, n - 1))
    win = navs[-min(60, n):]
    daily_rets = np.diff(win) / win[:-1]
    std_d = float(np.std(daily_rets, ddof=1)) if len(daily_rets) > 1 else 0.0
    mean_d = float(np.mean(daily_rets)) if len(daily_rets) > 0 else 0.0
    ann_vol = std_d * math.sqrt(252) * 100.0
    sharpe = ((mean_d - 0.015 / 252.0) / std_d * math.sqrt(252)) if std_d > 1e-12 else 0.0
    max_dd_pct = float(np.min((win / np.maximum.accumulate(win)) - 1.0) * 100.0)
    ma5, ma20 = float(np.mean(navs[-5:])), float(np.mean(navs[-20:]))
    ma20_bias_pct = ((last_nav / ma20) - 1.0) * 100.0 if ma20 > 0 else 0.0

    flags: list[str] = []
    if len(daily_rets) > 0 and float(np.max(daily_rets) * 100.0) > 22.0:
        flags.append("REDEMPTION_SPIKE_ANOMALY")
    if ma20_bias_pct > overheat_bias_pct or ret_5d > 10.0:
        flags.append("OVERHEATED_CHASE_RISK")
    if last_nav < ma20 and ret_5d < -3.0:
        flags.append("TREND_BROKEN")
    if last_nav >= ma20 and ma5 >= ma20 and "OVERHEATED_CHASE_RISK" not in flags and "REDEMPTION_SPIKE_ANOMALY" not in flags:
        flags.append("RIGHT_SIDE_UPTREND")

    return {
        "last_date": str(df["date"].iloc[-1])[:10],
        "last_nav": round(last_nav, 4),
        "ret_5d_pct": round(ret_5d, 2),
        "ret_20d_pct": round(ret_20d, 2),
        "ret_60d_pct": round(ret_60d, 2),
        "ann_vol_60d_pct": round(ann_vol, 2),
        "sharpe_60d": round(sharpe, 2),
        "max_dd_60d_pct": round(max_dd_pct, 2),
        "ma20_bias_pct": round(ma20_bias_pct, 2),
        "flags": flags,
    }


def score_candidates(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not records:
        return []

    def _z(vals: list[float]) -> list[float]:
        arr = np.array(vals, dtype=float)
        sd = float(np.std(arr))
        return [0.0] * len(vals) if sd < 1e-9 else [float((v - float(np.mean(arr))) / sd) for v in arr]

    z_r20 = _z([r["ret_20d_pct"] for r in records])
    z_r5 = _z([r["ret_5d_pct"] for r in records])
    z_sh = _z([r["sharpe_60d"] for r in records])
    z_dd = _z([abs(r["max_dd_60d_pct"]) for r in records])

    scored = []
    for i, r in enumerate(records):
        item = dict(r)
        s = 0.35 * z_r20[i] + 0.25 * z_r5[i] + 0.25 * z_sh[i] - 0.15 * z_dd[i]
        if "OVERHEATED_CHASE_RISK" in item.get("flags", []):
            s -= 0.5
        item["composite_score"] = round(s, 3)
        scored.append(item)
    scored.sort(key=lambda x: x["composite_score"], reverse=True)
    return scored


def fetch_tiantian_gz(code: str, timeout: float = 5.0) -> dict[str, Any] | None:
    url = f"https://fundgz.1234567.com.cn/js/{code}.js?rt={int(time.time() * 1000)}"
    try:
        resp = requests.get(url, headers=HTTP_HEADERS, timeout=timeout)
        if resp.status_code != 200:
            return None
        m = re.search(r"jsonpgz\((\{.*\})\)", resp.text)
        if not m:
            return None
        d = json.loads(m.group(1))
        return {
            "code": str(d.get("fundcode") or code),
            "name": str(d.get("name") or ""),
            "official_nav": _safe_float(d.get("dwjz")),
            "est_nav": _safe_float(d.get("gsz")),
            "est_change_pct": _safe_float(d.get("gszzl")),
            "est_time": str(d.get("gztime") or ""),
        }
    except Exception:
        return None


def fetch_fund_nav_history(code: str) -> pd.DataFrame:
    def _fetch():
        df = ak.fund_open_fund_info_em(symbol=code, indicator="单位净值走势")
        if df is None or df.empty:
            return pd.DataFrame(columns=["date", "nav"])
        out = pd.DataFrame({
            "date": pd.to_datetime(df["净值日期"]).dt.strftime("%Y-%m-%d"),
            "nav": pd.to_numeric(df["单位净值"], errors="coerce"),
        })
        return out.dropna(subset=["nav"]).sort_values("date").reset_index(drop=True)

    return _cached_df(f"nav_{code}", _fetch, ttl=CACHE_TTL_SEC)


def fetch_etf_spot() -> pd.DataFrame:
    def _fetch_sina() -> pd.DataFrame:
        df = ak.fund_etf_category_sina(symbol="ETF基金").copy()
        df["代码"] = df["代码"].astype(str).str.replace(r"^(sh|sz|bj)", "", regex=True).str.zfill(6)
        return df

    return _cached_df("etf_spot_sina", _fetch_sina, ttl=180)


# ==============================================================================
# 7 大云端核心业务函数
# ==============================================================================

def do_pulse(top: int = 8, min_amount_yi: float = 1.0, include_global: bool = True) -> dict[str, Any]:
    warnings: list[str] = []
    breadth: dict[str, Any] = {}
    try:
        act = ak.stock_market_activity_legu()
        if act is not None and not act.empty:
            kv = dict(zip(act["item"].astype(str), act["value"]))
            breadth = {
                "up": int(_safe_float(kv.get("上涨"), 0)),
                "down": int(_safe_float(kv.get("下跌"), 0)),
                "limit_up": int(_safe_float(kv.get("涨停"), 0)),
                "limit_down": int(_safe_float(kv.get("跌停"), 0)),
                "money_effect": str(kv.get("活跃度") or kv.get("赚钱效应") or ""),
            }
    except Exception as e:
        warnings.append(f"A股赚钱效应暂不可用: {e}")

    top_gainers, top_active, top_losers = [], [], []
    etf_pos_ratio = float("nan")
    try:
        edf = fetch_etf_spot().copy()
        edf["涨跌幅"] = pd.to_numeric(edf.get("涨跌幅"), errors="coerce")
        edf["成交额"] = pd.to_numeric(edf.get("成交额"), errors="coerce")
        mask_eq = ~edf["名称"].astype(str).str.contains(BOND_OR_MMF_ETF_RE, na=False)
        liq = edf[mask_eq & (edf["成交额"] >= min_amount_yi * 1e8)].dropna(subset=["涨跌幅"])
        if not liq.empty:
            etf_pos_ratio = float((liq["涨跌幅"] > 0).mean() * 100.0)
            pack = lambda sub: [
                {"code": str(r["代码"]), "name": str(r["名称"]), "pct": round(_safe_float(r["涨跌幅"], 0.0), 2), "amount_yi": round(_safe_float(r["成交额"], 0.0) / 1e8, 2)}
                for _, r in sub.iterrows()
            ]
            top_gainers = pack(liq.sort_values("涨跌幅", ascending=False).head(top))
            top_active = pack(liq.sort_values("成交额", ascending=False).head(top))
            top_losers = pack(liq.sort_values("涨跌幅", ascending=True).head(top))
    except Exception as e:
        warnings.append(f"新浪 ETF 行情异常: {e}")

    parts = []
    if breadth.get("up", 0) + breadth.get("down", 0) > 0:
        parts.append(breadth["up"] / (breadth["up"] + breadth["down"]) * 100.0)
    if not math.isnan(etf_pos_ratio):
        parts.append(etf_pos_ratio)
    sentiment = round(float(np.mean(parts)), 1) if parts else None
    regime = (
        "HOT_STRONG（强势普涨，持盈防追高）" if (sentiment or 0) >= 70
        else "STRUCTURAL（结构分化，只打主线 C 类）" if (sentiment or 0) >= 45
        else "WEAK_CHOPPY（偏弱震荡，严控仓位与止损）" if (sentiment or 0) >= 25
        else "PANIC_ICE（冰点恐慌，轻仓观察）"
    )

    global_markets: list[dict[str, Any]] = []
    if include_global:
        tickers = {"^NDX": "纳斯达克100(QDII)", "^GSPC": "标普500(QDII)", "GC=F": "COMEX黄金", "3033.HK": "恒生科技(HK)"}
        try:
            hist = yf.download(list(tickers.keys()), period="10d", interval="1d", progress=False, auto_adjust=True)
            closes = hist["Close"] if isinstance(hist.columns, pd.MultiIndex) else hist
            for sym, label in tickers.items():
                if sym in closes.columns:
                    s = closes[sym].dropna()
                    if len(s) >= 2:
                        last_p = float(s.iloc[-1])
                        pct_1d = ((last_p / float(s.iloc[-2])) - 1.0) * 100.0
                        pct_5d = ((last_p / float(s.iloc[-min(6, len(s))])) - 1.0) * 100.0
                        global_markets.append({
                            "symbol": sym, "name": label, "last_date": str(s.index[-1])[:10],
                            "close": round(last_p, 2), "pct_1d": round(pct_1d, 2), "pct_5d": round(pct_5d, 2),
                        })
        except Exception as e:
            warnings.append(f"跨境行情失败: {e}")

    return {
        "cutoff": get_cutoff_window_status(),
        "sentiment_score": sentiment,
        "regime": regime,
        "market_breadth": breadth,
        "top_gainers_etf": top_gainers,
        "top_active_etf": top_active,
        "top_losers_etf": top_losers,
        "global_markets": global_markets,
        "warnings": warnings,
    }


def do_quote(codes: str = "") -> dict[str, Any]:
    pf = load_portfolio()
    rules = pf.get("risk_rules", {})
    min_hold = int(rules.get("min_hold_days", 7))
    penalty_fee = float(rules.get("penalty_redemption_fee_pct", 1.5))

    watch_map = {str(w["code"]).zfill(6): w for w in pf.get("watchlist", [])}
    if codes.strip():
        target_codes = [c.strip().zfill(6) for c in codes.split(",") if c.strip()]
    else:
        target_codes = list(dict.fromkeys(
            [str(h["code"]).zfill(6) for h in pf.get("holdings", [])]
            + [str(w["code"]).zfill(6) for w in pf.get("watchlist", [])]
        ))

    etf_map: dict[str, dict[str, Any]] = {}
    try:
        edf = fetch_etf_spot()
        for _, r in edf.iterrows():
            etf_map[str(r["代码"])] = {"name": str(r["名称"]), "pct": round(_safe_float(r["涨跌幅"], 0.0), 2)}
    except Exception:
        pass

    quotes: list[dict[str, Any]] = []
    for code in target_codes:
        wm = watch_map.get(code, {})
        q = fetch_tiantian_gz(code)
        if q is None:
            q = {"code": code, "name": wm.get("name", code), "official_nav": float("nan"), "est_nav": float("nan"), "est_change_pct": float("nan"), "est_time": ""}
        proxy = str(wm.get("proxy_etf") or "").strip()
        if math.isnan(q["est_change_pct"]) and proxy in etf_map:
            q["est_change_pct"] = etf_map[proxy]["pct"]

        extra: dict[str, Any] = {}
        try:
            ndf = fetch_fund_nav_history(code)
            if not ndf.empty and math.isnan(q["official_nav"]):
                q["official_nav"] = float(ndf["nav"].iloc[-1])
            if len(ndf) >= 22:
                m = compute_fund_metrics(ndf, overheat_bias_pct=float(rules.get("overheat_ma20_bias_pct", 8.0)))
                extra = {"ret_5d_pct": m["ret_5d_pct"], "ret_20d_pct": m["ret_20d_pct"], "ma20_bias_pct": m["ma20_bias_pct"], "flags": m["flags"]}
        except Exception:
            pass

        quotes.append({
            "code": q["code"],
            "name": q["name"],
            "official_nav": None if math.isnan(q["official_nav"]) else round(q["official_nav"], 4),
            "est_nav": None if math.isnan(q["est_nav"]) else round(q["est_nav"], 4),
            "est_change_pct": None if math.isnan(q["est_change_pct"]) else round(q["est_change_pct"], 2),
            "proxy_etf": proxy,
            **extra,
        })

    q_map = {q["code"]: q for q in quotes}
    holdings_status = []
    for h in pf.get("holdings", []):
        code = str(h["code"]).zfill(6)
        q = q_map.get(code, {})
        cost_nav = float(h["cost_nav"])
        cur_nav = q.get("est_nav") or q.get("official_nav")
        if cur_nav is None:
            est_c = q.get("est_change_pct")
            cur_nav = cost_nav * (1.0 + est_c / 100.0) if est_c is not None else cost_nav
        hs = calc_hold_status(h["buy_date"], min_hold_days=min_hold, penalty_fee_pct=penalty_fee)
        pnl = calc_net_pnl(cost_nav, float(cur_nav), float(h["amount"]), hs["redemption_fee_pct"])
        sl = float(h.get("stop_loss_pct", rules.get("default_stop_loss_pct", -6.0)))
        tp = float(h.get("take_profit_pct", rules.get("default_take_profit_pct", 12.0)))
        alerts = []
        if pnl["gross_return_pct"] <= sl:
            alerts.append(f"触及止损({sl}%)" + (f" [锁期内强卖扣{penalty_fee}%]" if hs["is_locked_7d"] else " [满7天免罚，建议执行]"))
        elif pnl["gross_return_pct"] >= tp:
            alerts.append(f"触及止盈(+{tp}%)" + (f" [差{hs['days_to_free']}天免罚]" if hs["is_locked_7d"] else " [满7天可落袋]"))
        holdings_status.append({
            "id": h.get("id", ""), "code": code, "name": h.get("name") or q.get("name") or code,
            "amount": float(h["amount"]), "cost_nav": cost_nav, "current_est_nav": round(float(cur_nav), 4),
            **hs, **pnl, "stop_loss_pct": sl, "take_profit_pct": tp, "alerts": alerts,
        })

    return {"cutoff": get_cutoff_window_status(), "quotes": quotes, "holdings_status": holdings_status}


def do_screen(category: str = "指数型", min_limit: float = 10000.0, top: int = 8, pool_size: int = 16, keyword: str = "") -> dict[str, Any]:
    rank_df = _cached_df(f"rank_{category}", lambda: ak.fund_open_fund_rank_em(symbol=category)).copy()
    purch_df = _cached_df("purchase_em", lambda: ak.fund_purchase_em()).copy()
    rank_df["基金代码"] = rank_df["基金代码"].astype(str).str.zfill(6)
    purch_df["基金代码"] = purch_df["基金代码"].astype(str).str.zfill(6)

    merged = rank_df.merge(
        purch_df[["基金代码", "申购状态", "赎回状态", "日累计限定金额", "手续费"]].rename(columns={"手续费": "申购费率_num"}),
        on="基金代码", how="inner",
    )
    merged["日累计限定金额"] = pd.to_numeric(merged["日累计限定金额"], errors="coerce").fillna(0.0)
    merged["申购费率_num"] = pd.to_numeric(merged["申购费率_num"], errors="coerce").fillna(99.0)
    merged["近1周"] = pd.to_numeric(merged["近1周"], errors="coerce")
    merged["近1月"] = pd.to_numeric(merged["近1月"], errors="coerce")

    filt = merged[
        merged["申购状态"].astype(str).str.contains("开放", na=False)
        & merged["赎回状态"].astype(str).str.contains("开放", na=False)
        & (merged["日累计限定金额"] >= min_limit)
        & (merged["申购费率_num"] <= 0.001)
        & merged["基金简称"].astype(str).str.contains(r"C(?:\b|$|\))", regex=True, na=False)
        & ~merged["基金简称"].astype(str).str.contains(r"持有|定开|滚动|封闭|债|存单|短融|利率|国开|政金", na=False)
    ].copy()
    if keyword.strip():
        filt = filt[filt["基金简称"].astype(str).str.contains(keyword.strip(), case=False, na=False)]
    filt = filt.dropna(subset=["近1周", "近1月"])

    total_passed = len(filt)
    if total_passed == 0:
        return {"category": category, "total_passed_prefilter": 0, "candidates": [], "warnings": ["无符合条件的 C 类开放基"]}

    filt["_pre"] = 0.6 * filt["近1月"] + 0.4 * filt["近1周"]
    filt["_dk"] = filt["基金简称"].astype(str).str.slice(0, 8)
    pool = filt.sort_values("_pre", ascending=False).drop_duplicates(subset=["_dk"]).head(pool_size)

    detailed, warnings = [], []
    for _, row in pool.iterrows():
        code = str(row["基金代码"])
        try:
            ndf = fetch_fund_nav_history(code)
            if len(ndf) < 25:
                continue
            m = compute_fund_metrics(ndf, overheat_bias_pct=8.0)
            if "REDEMPTION_SPIKE_ANOMALY" in m.get("flags", []):
                warnings.append(f"剔除异常跳变基 {code}")
                continue
            lv = float(row["日累计限定金额"])
            detailed.append({
                "code": code, "name": str(row["基金简称"]),
                "daily_limit_wan": "不限额" if lv >= 1e9 else round(lv / 1e4, 2),
                **m,
            })
        except Exception:
            continue

    return {
        "category": category, "min_limit_yuan": min_limit, "keyword": keyword,
        "total_passed_prefilter": total_passed, "deep_analyzed_count": len(detailed),
        "candidates": score_candidates(detailed)[:top], "warnings": warnings[:5],
    }


def do_diagnose(codes: str = "") -> dict[str, Any]:
    pf = load_portfolio()
    if codes.strip():
        code_list = [c.strip().zfill(6) for c in codes.split(",") if c.strip()]
    else:
        code_list = list(dict.fromkeys(str(h["code"]).zfill(6) for h in pf.get("holdings", []))) or list(dict.fromkeys(str(w["code"]).zfill(6) for w in pf.get("watchlist", [])))

    cur_year = dt.datetime.now(SH_TZ).year
    hmap: dict[str, list[dict[str, Any]]] = {}
    notes: list[str] = []
    for code in code_list:
        df_h = pd.DataFrame()
        for yr in (str(cur_year), str(cur_year - 1), str(cur_year - 2)):
            try:
                tmp = ak.fund_portfolio_hold_em(symbol=code, date=yr)
                if tmp is not None and not tmp.empty:
                    df_h = tmp
                    break
            except Exception:
                continue
        if df_h.empty:
            hmap[code] = []
            notes.append(f"{code}: NO_EQUITY_HOLDINGS（联接基/商品/债基）")
            continue
        if "季度" in df_h.columns:
            lq = sorted(df_h["季度"].astype(str).unique())[-1]
            df_h = df_h[df_h["季度"].astype(str) == lq]
        else:
            lq = "最新"
        items = [{"stock_code": str(r.get("股票代码", "")), "stock_name": str(r.get("股票名称", "")), "weight_pct": round(_safe_float(r.get("占净值比例"), 0.0), 2)} for _, r in df_h.head(10).iterrows()]
        hmap[code] = items
        notes.append(f"{code}: {lq} 前{len(items)}大重仓合计 {round(sum(x['weight_pct'] for x in items), 1)}%")

    # 计算两两重合度
    valid_codes = sorted(hmap.keys())
    wmaps = {c: {h["stock_code"]: h["weight_pct"] for h in hmap[c]} for c in valid_codes}
    pairs, warnings, stock_exp = [], [], {}
    for c in valid_codes:
        for h in hmap[c]:
            sc = h["stock_code"]
            if sc not in stock_exp:
                stock_exp[sc] = {"stock_code": sc, "stock_name": h["stock_name"], "held_by": [], "sum_weight_pct": 0.0}
            stock_exp[sc]["held_by"].append(c)
            stock_exp[sc]["sum_weight_pct"] = round(stock_exp[sc]["sum_weight_pct"] + h["weight_pct"], 2)
    for i in range(len(valid_codes)):
        for j in range(i + 1, len(valid_codes)):
            c1, c2 = valid_codes[i], valid_codes[j]
            m1, m2 = wmaps[c1], wmaps[c2]
            shared = set(m1) & set(m2)
            mw = round(sum(min(m1[s], m2[s]) for s in shared), 2)
            denom = min(sum(m1.values()), sum(m2.values()))
            ratio = round((mw / denom * 100.0) if denom > 0 else 0.0, 1)
            pairs.append({"pair": f"{c1}<->{c2}", "shared_stocks": len(shared), "overlap_ratio_pct": ratio})
            if ratio > 30.0:
                warnings.append(f"HIGH_OVERLAP_RISK: {c1} 与 {c2} 重仓重合度 {ratio}%")
    top_stocks = sorted(stock_exp.values(), key=lambda x: (len(x["held_by"]), x["sum_weight_pct"]), reverse=True)[:10]
    return {"meta_notes": notes, "pairwise_overlap": pairs, "top_penetrated_stocks": top_stocks, "warnings": warnings}


def do_backtest(code: str, days: int = 180, strategy: str = "ma_momentum", stop_loss_pct: float = -6.0, take_profit_pct: float = 15.0, min_hold_days: int = 7, force_stop_under_7d: bool = False) -> dict[str, Any]:
    code = code.strip().zfill(6)
    df = fetch_fund_nav_history(code)
    if len(df) > days:
        df = df.iloc[-days:].reset_index(drop=True)
    df["date"] = pd.to_datetime(df["date"]).dt.date
    n = len(df)
    if n < 40:
        raise ValueError(f"净值样本不足（仅 {n} 条，至少 40 条）")

    navs = df["nav"].to_numpy(dtype=float)
    dates = df["date"].tolist()
    ma5 = pd.Series(navs).rolling(5).mean().to_numpy()
    ma20 = pd.Series(navs).rolling(20).mean().to_numpy()

    cash, shares, in_pos = 1.0, 0.0, False
    buy_date: dt.date | None = None
    last_fee_date: dt.date | None = None
    entry_nav, total_fee_drag, penalty_trades = 0.0, 0.0, 0
    eq_curve, trades = [], []

    for i in range(n):
        cd, cn = dates[i], float(navs[i])
        if in_pos and last_fee_date is not None:
            cal_d = max(0, (cd - last_fee_date).days)
            if cal_d > 0:
                svc = (0.004) * (cal_d / 365.0)
                total_fee_drag += svc * 100.0
                shares *= (1.0 - svc)
                last_fee_date = cd
        if i >= 20:
            if not in_pos:
                bias = ((cn / ma20[i]) - 1.0) * 100.0 if ma20[i] > 0 else 0.0
                r5 = ((cn / navs[i - 5]) - 1.0) * 100.0 if navs[i - 5] > 0 else 0.0
                enter = (cn > ma20[i] and ma5[i] >= ma20[i] and bias <= 8.0) if strategy == "ma_momentum" else (r5 <= -3.5 and cn >= ma20[i] * 0.95)
                if enter:
                    shares, cash, in_pos, buy_date, entry_nav, last_fee_date = cash / cn, 0.0, True, cd, cn, cd
            else:
                assert buy_date is not None
                dh = (cd - buy_date).days
                gret = ((cn / entry_nav) - 1.0) * 100.0
                exit_r = ""
                if gret <= stop_loss_pct and (dh >= min_hold_days or force_stop_under_7d):
                    exit_r = "STOP_LOSS"
                elif dh >= min_hold_days:
                    if gret >= take_profit_pct:
                        exit_r = "TAKE_PROFIT"
                    elif strategy == "ma_momentum" and cn < ma20[i]:
                        exit_r = "TREND_BREAK"
                    elif strategy == "dip_bounce" and gret >= 6.0:
                        exit_r = "BOUNCE_TARGET"
                if exit_r:
                    rf = 1.5 if dh < min_hold_days else 0.0
                    if rf > 0:
                        penalty_trades += 1
                        total_fee_drag += rf
                    proceeds = shares * cn * (1.0 - rf / 100.0)
                    trades.append({
                        "buy_date": buy_date.isoformat(), "sell_date": cd.isoformat(), "days_held": dh,
                        "redemption_fee_pct": rf, "net_return_pct": round(((proceeds / (shares * entry_nav)) - 1.0) * 100.0, 2), "reason": exit_r,
                    })
                    cash, shares, in_pos, buy_date, last_fee_date = proceeds, 0.0, False, None, None
        eq_curve.append((shares * cn) if in_pos else cash)

    eq = np.array(eq_curve, dtype=float)
    tot_ret = (eq[-1] - 1.0) * 100.0
    bh_ret = ((navs[-1] / navs[20]) - 1.0) * 100.0
    max_dd = float(np.min((eq / np.maximum.accumulate(eq)) - 1.0) * 100.0)
    ed = np.diff(eq[20:]) / np.maximum(eq[20:-1], 1e-9)
    sharpe = (float(np.mean(ed)) / float(np.std(ed, ddof=1)) * math.sqrt(252)) if len(ed) > 1 and float(np.std(ed, ddof=1)) > 1e-12 else 0.0
    win_20d = float(np.mean(((eq[40:] / eq[20:-20]) - 1.0) > 0) * 100.0) if len(eq) > 40 else 0.0
    return {
        "code": code, "strategy": strategy, "start_date": dates[20].isoformat(), "end_date": dates[-1].isoformat(),
        "total_return_pct": round(tot_ret, 2), "buy_hold_return_pct": round(bh_ret, 2), "excess_return_pct": round(tot_ret - bh_ret, 2),
        "max_drawdown_pct": round(max_dd, 2), "sharpe_ratio": round(sharpe, 2), "rolling_1m_win_rate_pct": round(win_20d, 1),
        "trade_count": len(trades), "penalty_trades": penalty_trades, "total_fee_drag_pct": round(total_fee_drag, 2),
        "recent_trades": trades[-8:],
    }


def do_ledger(
    action: str,
    code: str = "",
    name: str = "",
    buy_date: str = "",
    cost_nav: float = 1.0,
    amount: float = 1000.0,
    stop_loss_pct: float = -6.0,
    take_profit_pct: float = 12.0,
    lot_id: str = "",
    proxy_etf: str = "",
    market: str = "CN",
) -> dict[str, Any]:
    pf = load_portfolio()
    if action == "list":
        return pf
    if action == "add":
        c = code.strip().zfill(6)
        bdate = buy_date.strip() or dt.datetime.now(SH_TZ).date().isoformat()
        nm = name.strip()
        if not nm:
            gz = fetch_tiantian_gz(c)
            nm = gz["name"] if gz and gz.get("name") else c
        lid = f"{c}_{bdate.replace('-', '')}_{int(time.time()) % 10000}"
        lot = {"id": lid, "code": c, "name": nm, "buy_date": bdate, "cost_nav": float(cost_nav), "amount": float(amount), "stop_loss_pct": float(stop_loss_pct), "take_profit_pct": float(take_profit_pct)}
        pf.setdefault("holdings", []).append(lot)
        dest = save_portfolio(pf)
        return {"action": "add", "saved_to": dest, "added": lot}
    if action == "sell":
        before = len(pf.get("holdings", []))
        if lot_id.strip():
            pf["holdings"] = [h for h in pf.get("holdings", []) if h.get("id") != lot_id.strip()]
        elif code.strip():
            c = code.strip().zfill(6)
            pf["holdings"] = [h for h in pf.get("holdings", []) if str(h.get("code")).zfill(6) != c]
        dest = save_portfolio(pf)
        return {"action": "sell", "saved_to": dest, "removed_count": before - len(pf["holdings"])}
    if action == "watch":
        c = code.strip().zfill(6)
        nm = name.strip()
        if not nm:
            gz = fetch_tiantian_gz(c)
            nm = gz["name"] if gz and gz.get("name") else c
        wl = [w for w in pf.get("watchlist", []) if str(w.get("code")).zfill(6) != c]
        entry = {"code": c, "name": nm, "proxy_etf": proxy_etf.strip(), "market": market}
        wl.append(entry)
        pf["watchlist"] = wl
        dest = save_portfolio(pf)
        return {"action": "watch", "saved_to": dest, "watched": entry}
    if action == "unwatch":
        c = code.strip().zfill(6)
        before = len(pf.get("watchlist", []))
        pf["watchlist"] = [w for w in pf.get("watchlist", []) if str(w.get("code")).zfill(6) != c]
        dest = save_portfolio(pf)
        return {"action": "unwatch", "saved_to": dest, "removed_count": before - len(pf["watchlist"])}
    raise ValueError(f"不支持的 ledger action: {action}")


def run_and_save_daily_brief(force: bool = False) -> dict[str, Any]:
    now_sh = dt.datetime.now(SH_TZ)
    today_sh = now_sh.date()
    if not force and not is_cn_trading_day(today_sh):
        return {"status": "skipped", "reason": f"{today_sh.isoformat()} 非 A 股交易日"}
    pulse_res = do_pulse(top=6, min_amount_yi=1.0, include_global=True)
    quote_res = do_quote(codes="")
    record = {
        "status": "ok",
        "date": today_sh.isoformat(),
        "generated_at": now_sh.strftime("%Y-%m-%d %H:%M:%S CST"),
        "pulse": pulse_res,
        "quote": quote_res,
    }
    bkt = _get_bucket()
    saved = False
    if bkt is not None:
        raw = json.dumps(record, ensure_ascii=False, indent=2)
        bkt.blob("latest.json").upload_from_string(raw, content_type="application/json")
        bkt.blob(f"history/{today_sh.isoformat()}.json").upload_from_string(raw, content_type="application/json")
        saved = True
    record["saved_to_gcs"] = saved
    return record


def read_cloud_brief(mode: str = "latest", days: int = 5) -> dict[str, Any]:
    bkt = _get_bucket()
    if bkt is None:
        return {"status": "error", "message": "未配置 BRIEF_BUCKET"}
    if mode == "latest":
        blob = bkt.blob("latest.json")
        if not blob.exists():
            return {"status": "empty", "message": "云端暂无快照，可调用 mode='run' 现跑一次"}
        return json.loads(blob.download_as_text(encoding="utf-8"))
    if mode == "history":
        n = max(1, min(30, int(days)))
        blobs = sorted([b for b in bkt.list_blobs(prefix="history/") if b.name.endswith(".json")], key=lambda x: x.name, reverse=True)[:n]
        items = []
        for b in blobs:
            try:
                d = json.loads(b.download_as_text(encoding="utf-8"))
                items.append({
                    "date": d.get("date"),
                    "generated_at": d.get("generated_at"),
                    "sentiment_score": d.get("pulse", {}).get("sentiment_score"),
                    "top_etf": (d.get("pulse", {}).get("top_gainers_etf") or [{}])[0],
                    "holdings_count": len(d.get("quote", {}).get("holdings_status") or []),
                })
            except Exception:
                continue
        return {"status": "ok", "count": len(items), "items": items}
    if mode == "run":
        return run_and_save_daily_brief(force=True)
    raise ValueError(f"不支持的 brief mode: {mode}")
