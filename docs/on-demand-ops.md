# 按需启停规则（无后台常驻）

本仓库**明确不设后台常驻**：不写 Run 键、不建计划任务、不注册 Windows 服务、默认不启动任何监听。需要时由人或 agent 手动拉起，用完退出。

## 三种操作

| 目的 | 命令（repo 根目录） | 等价 Python | 需要 token | 结束后 |
|---|---|---|---|---|
| 启动服务（前台） | `run-bridge.cmd` | `python -m function_bridge.server --port 8765 --allow-agents dsh trae workbuddy codebuddy orca` | 是（full，环境变量） | 留在前台，直到 Ctrl+C / `stop-bridge.cmd` / 硬杀 |
| 只刷新一次库 | `ingest-now.cmd` | `python -m function_bridge.server --ingest-now --trae-cloud-import` | 否 | 1–2 秒后自动退出，不起 HTTP、无 watcher、无残留 |
| 让运行中的服务退出 | `stop-bridge.cmd` | `python -m function_bridge.client shutdown` | 是（full） | 服务做有界收尾入库（`reason=bridge-exit`，默认预算 5s）后退出 |

> `run-bridge.cmd` / `ingest-now.cmd` / `stop-bridge.cmd` 使用 `repo/.venv/Scripts/python.exe`（不依赖系统 PATH 上的 python）。

## 退出路径

- **优雅退出**：`Ctrl+C`（SIGINT）/`SIGTERM`/`POST /v2/shutdown` → `watcher.stop()` → 有界收尾入库 → `server_close()`；退出码 0；`manifest.lastExitIngestAt` 更新。
- **硬杀**（任务管理器 / `Stop-Process` / `taskkill /F`）：不走收尾，直接结束；下次 `ingest-now` 或启动服务时补齐。
- 运行中 watcher 线程的规则不变（见 local-database.md）：agent 启动触发防抖入库、agent 退出立即收尾入库；全部 agent 退出后 watcher 线程自行结束（HTTP 服务仍在），下次 HTTP 活动懒唤醒。

## 库新鲜度（过期提示）

- 阈值 `--stale-after-hours`（默认 6 小时）；`/health` 的 `database.stale`、`/v2/database/status` 的 `stale/staleHint`、`/v2/search` 与 cross-agent read 的 `databaseStale`、以及 `client health` / `client db-status` 的 stderr WARNING 都会提示。
- 看到提示就按需刷新：`ingest-now.cmd`（推荐，无服务残留）或启动服务后 `client ingest`。**不引入后台定时轮询**。

## 安全边界

- 仅监听 `127.0.0.1:8765`；除 `/health` 外全部需要 bearer token。
- full token 才能 prompt/submit/ingest/shutdown；readonly token 与 per-agent token 只能 read/query/status/search，且 agent token 仅能访问指定 agent。
- 非 full token 的 read/search 默认脱敏（`redacted` 字段）；审计不记正文。
