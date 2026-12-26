[![CI](https://github.com/piaoyumin123-droid/otc-fund-cloud-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/piaoyumin123-droid/otc-fund-cloud-mcp/actions/workflows/ci.yml)

# OTC Fund Cloud MCP · 场外基金量化分析云端远程 MCP 服务端

> **English**: A containerized Python Model Context Protocol (MCP) server for OTC mutual fund quantitative analysis, designed for cloud deployment (e.g., GCP Cloud Run).  
> **中文**：可容器化部署至云端（如 GCP Cloud Run）的场外基金量化分析远程 MCP 服务端，提供基金持仓穿透、净值过滤与量化体检能力。

---

## 📂 Project Structure / 目录结构

- `server.py` — Remote MCP server entrypoint / 远程 MCP 服务端主入口
- `quant_core.py` — Quantitative fund analytics & filtering engine / 场外基金量化核心引擎
- `Dockerfile` — Container build definition for Cloud Run / 云端容器化部署配置
- `requirements.txt` — Python dependencies / Python 依赖清单
- `SKILL.cloud.md` — Cloud skill usage notes / 云端技能说明文档

## 🚀 Quick Start / 快速启动

```bash
pip install -r requirements.txt
python3 server.py
```

Or build with Docker / 或使用 Docker 构建：

```bash
docker build -t otc-fund-cloud-mcp .
docker run -p 8080:8080 otc-fund-cloud-mcp
```


---

## Engineering Trade-offs & 踩坑复盘

### 1. 首尔云机房东财接口 502 / 限流 → 多源降级与 `/tmp` 原子缓存
- **现象**：部署至海外 Cloud Run（首尔区域）后，直接调用东方财富全量行情接口频繁触发 `HTTP 502` 与连接重置，导致 MCP 工具调用超时。
- **排查与权衡**：对比了代理池（维护成本高）与切换低风控行情源，最终采用 **新浪 ETF 实时源优先 + 天天基金轻量估值 + yfinance 跨境（3033.HK）** 三级源路由，并增加 10 分钟 `/tmp` 原子写入缓存（先写 `.pkl.tmp` 再 `os.replace`，避免并发读到半截文件）。
- **验证**：可通过 `pytest -v` 离线验证缓存 TTL 与 GCS 无凭证降级，通过 `python scripts/benchmark_cache_and_filter.py` 复现 10,000 条基金正则过滤与缓存命中耗时（详见 GitHub Actions CI 实时日志）。

### 2. 巨额赎回异常净值污染动量排序 → 规则硬过滤
- **现象**：部分冷门 C 类基发生大额赎回导致单日净值暴涨 >22%，在短周期动量排名中霸榜，误导筛选结果。
- **修复**：在 `quant_core.py` 中内置正则硬过滤债基/货基（`BOND_OR_MMF_ETF_RE`）、剔除单日异常涨幅 >22% 的巨额赎回基，并叠加 7 天 1.5% 惩罚性赎回费风控红线。
