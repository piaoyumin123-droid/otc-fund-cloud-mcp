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
