#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
GCP Cloud Run 远程 Streamable HTTP MCP Server + 14:35 定时存档入口 (server.py)

路由与鉴权设计：
- GET  /health               : 无鉴权健康检查（供 Cloud Run 探活，零数据暴露）
- POST /cron/daily           : 供 Cloud Scheduler 每日 14:35 触发（需 X-Trigger-Token 或 Bearer）
- ANY  /s/<TOKEN>/mcp        : Streamable HTTP MCP 入口（单 URL 免 Header，兼容全平台远程 MCP）
- ANY  /mcp                  : Streamable HTTP MCP 入口（需 Authorization: Bearer <TOKEN>）
"""

from __future__ import annotations

import hmac
import json
import os
from typing import Literal

from fastmcp import FastMCP
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route
from starlette.types import ASGIApp, Receive, Scope, Send

import quant_core as core

mcp = FastMCP(
    name="otc-fund-cloud",
    instructions=(
        "场外公募基金短周期(7~30天)C类高弹性动量轮动、14:30尾盘读盘、重仓穿透体检、真实费率回测与云端GCS台账服务。"
        "所有净值与行情均实时拉取，严禁编造数据；严守C类0申购费与持有满7自然日免1.5%罚息红线。"
    ),
)


@mcp.tool()
def fund_pulse(top: int = 8, min_amount_yi: float = 1.0, include_global: bool = True) -> dict:
    """全市场读盘：拉取A股涨跌家数与情绪温度(0~100)、高弹性领涨/领跌/活跃ETF(新浪源)，及纳指/标普/黄金/恒生科技风向。"""
    return core.do_pulse(top=top, min_amount_yi=min_amount_yi, include_global=include_global)


@mcp.tool()
def fund_quote(codes: str = "") -> dict:
    """14:30尾盘估值与持仓7天红线：查询指定逗号分隔基金代码（留空则自动读云端台账全部持仓+自选）的实时估值、MA20乖离、15:00截单倒计时及7天免1.5%罚息倒计时。"""
    return core.do_quote(codes=codes)


@mcp.tool()
def fund_screen(
    category: Literal["全部", "指数型", "股票型", "混合型", "QDII"] = "指数型",
    min_limit: float = 10000.0,
    top: int = 8,
    pool_size: int = 16,
    keyword: str = "",
) -> dict:
    """1个月短周期C类高弹性选基：强制过滤C类(0申购费)、开放申购、日限额>=min_limit，自动剔除债基与>22%异常跳变基，输出5日/20日动量+夏普+回撤打分及防追高标签。"""
    return core.do_screen(category=category, min_limit=min_limit, top=top, pool_size=pool_size, keyword=keyword)


@mcp.tool()
def fund_diagnose(codes: str = "") -> dict:
    """持仓前十大重仓股穿透体检：传入逗号分隔基金代码（留空则读云端台账），计算两两重合度(>30%告警)与组合穿透单股暴露。"""
    return core.do_diagnose(codes=codes)


@mcp.tool()
def fund_backtest(
    code: str,
    days: int = 180,
    strategy: Literal["ma_momentum", "dip_bounce"] = "ma_momentum",
    stop_loss_pct: float = -6.0,
    take_profit_pct: float = 15.0,
    min_hold_days: int = 7,
    force_stop_under_7d: bool = False,
) -> dict:
    """场外C类真实规则回测：严格模拟T+1确认、持有<7天强卖扣1.5%惩罚费及C类0.4%/年日计提销售服务费，输出收益/回撤/夏普/滚动1月胜率。"""
    return core.do_backtest(
        code=code, days=days, strategy=strategy, stop_loss_pct=stop_loss_pct,
        take_profit_pct=take_profit_pct, min_hold_days=min_hold_days, force_stop_under_7d=force_stop_under_7d,
    )


@mcp.tool()
def fund_ledger(
    action: Literal["list", "add", "sell", "watch", "unwatch"] = "list",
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
) -> dict:
    """云端GCS持仓与自选台账管理：直接读写云端portfolio.json（电脑关机后14:35定时任务自动同步监控你的7天免罚红线与止盈止损）。"""
    return core.do_ledger(
        action=action, code=code, name=name, buy_date=buy_date, cost_nav=cost_nav,
        amount=amount, stop_loss_pct=stop_loss_pct, take_profit_pct=take_profit_pct,
        lot_id=lot_id, proxy_etf=proxy_etf, market=market,
    )


@mcp.tool()
def fund_cloud_brief(mode: Literal["latest", "history", "run"] = "latest", days: int = 5) -> dict:
    """读取云端14:35自动存档快照：latest秒读最近一次尾盘简报、history查看近N天历史、run立即在云端现跑并刷新存档。"""
    return core.read_cloud_brief(mode=mode, days=days)


# 无状态 Streamable HTTP ASGI 应用（完美兼容 Cloud Run 缩容至 0 的冷启动）
mcp_app = mcp.http_app(path="/mcp", stateless_http=True, json_response=True)


async def health_endpoint(request: Request) -> JSONResponse:
    return JSONResponse({"status": "ok", "service": "otc-fund-cloud-mcp"})


async def cron_daily_endpoint(request: Request) -> JSONResponse:
    force = str(request.query_params.get("force", "")).lower() in ("1", "true", "yes")
    res = core.run_and_save_daily_brief(force=force)
    return JSONResponse(res)


class TokenAuthRewriteMiddleware:
    """支持 /s/<TOKEN>/mcp 单URL鉴权 与 Authorization/X-Trigger-Token Header 双模式鉴权"""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        if path == "/health":
            await self.app(scope, receive, send)
            return

        expected = os.environ.get("MCP_AUTH_TOKEN", "").strip()
        if not expected:
            resp = JSONResponse({"status": "error", "message": "server auth token not configured"}, status_code=500)
            await resp(scope, receive, send)
            return

        # 1. 支持路径内嵌 Token：/s/<TOKEN>/mcp（兼容仅支持单 URL 字段的远程 MCP 客户端）
        if path.startswith("/s/"):
            parts = path.split("/", 3)  # ['', 's', '<token>', 'rest...']
            if len(parts) >= 4 and hmac.compare_digest(parts[2], expected):
                new_path = "/" + parts[3]
                new_scope = dict(scope)
                new_scope["path"] = new_path
                new_scope["raw_path"] = new_path.encode("utf-8")
                await self.app(new_scope, receive, send)
                return
            resp = JSONResponse({"status": "unauthorized"}, status_code=401)
            await resp(scope, receive, send)
            return

        # 2. 支持 Header 鉴权：Authorization: Bearer <TOKEN> 或 X-Trigger-Token: <TOKEN>
        headers = {k.decode("latin1").lower(): v.decode("latin1").strip() for k, v in scope.get("headers", [])}
        auth_h = headers.get("authorization", "")
        bearer = auth_h[7:].strip() if auth_h.lower().startswith("bearer ") else ""
        x_tok = headers.get("x-trigger-token", "")
        if (bearer and hmac.compare_digest(bearer, expected)) or (x_tok and hmac.compare_digest(x_tok, expected)):
            await self.app(scope, receive, send)
            return

        resp = JSONResponse({"status": "unauthorized"}, status_code=401)
        await resp(scope, receive, send)


base_app = Starlette(
    routes=[
        Route("/health", health_endpoint, methods=["GET"]),
        Route("/cron/daily", cron_daily_endpoint, methods=["GET", "POST"]),
        Mount("/", app=mcp_app),
    ],
    lifespan=mcp_app.lifespan,
)

app = TokenAuthRewriteMiddleware(base_app)
