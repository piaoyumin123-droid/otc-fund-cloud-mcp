# 场外基金量化·GCP 首尔云端远程 MCP 服务端（核心运行中，勿删）

- **用途**：托管在 GCP `asia-northeast3` Cloud Run 的 7 合 1 远程量化引擎源码与 14:35 定时任务入口。
- **关键文件**：`server.py`（MCP 入口）、`quant_core.py`（量化引擎）、`Dockerfile`、`.mcp_endpoint.json`（0600 鉴权配置）、`SKILL.cloud.md`（纯文本云端技能说明）。
