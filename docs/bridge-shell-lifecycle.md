# 起壳停桥（Shell-start / Bridge-stop）设计

> 状态：设计定稿（已并入独立评审修正）。**P0-1、P0-2、P1、P2 已实现**（`client.py` 的 `ensure`/`stop`/`service-status` 与退出码、pid 锁、桥侧进程级自退、DSH 插件首次调用前 ensure）。
> 基准提交：`d1c4641`（2026-12-24）；`HEAD=2cb4580` 只多 `client.py` 5 行，不影响下列行号。

## 1. 角色划分

| 角色 | 负责 | 不负责 |
|---|---|---|
| 壳（ensure/status/stop） | 按需拉起桥、幂等探测、显式停、状态查询 | 中途停止、健康巡检、定时器、ingest |
| 桥（运行时） | 接请求、按需入库、判定 agent 全退出并自退 | 自己启动、开机自启 |
| 客户端钩子（仅 DSH） | 会话开始做一次预热 ensure | 结束判定、停桥 |

一句话：**壳管“起”，桥管“停”，钩子最多管“预热”**；壳在整个 agent 运行期间不再发停止指令。

## 2. 修改前基线（当前代码 + 实测）

| 项 | 现状 |
|---|---|
| watcher 生命周期 | `should_finish()`（1543-1557）三条件 `_active/_deferred/_pids`，且有 30s rearm 宽限（1554-1555）；自尽在 1599-1606（`launch_watch=stopped-no-agents`，写 `launch_watch_stopped`），**之后不再 tick**；`note_activity → ensure_running`（1620-1632）只是进程内重建线程 |
| 退出路径 | `/v2/shutdown` 起线程调 `server.shutdown()`（1240）；`server_close()` 不在 `shutdown()` 里，而在 `_bounded_exit` 的 `finally`（1495-1496）；`serve_forever` 返回后 `main()` 走 `finally: _bounded_exit(...)`（1645-1653），最后 `return 0`（1654） |
| 在途请求 | 实测 `ThreadingHTTPServer.daemon_threads=True`：`shutdown()` 只退循环，不中断已派发线程；`server_close` 也不等；**真正截断发生在解释器退出** |
| `/health` | 免鉴权、早返回（`server.py:1142-1144`，payload 含 `service:"function-bridge"`）；不调用 `note_activity`，不续命 |
| 活动信号 | `db.last_activity`：字段声明 591、赋值 772（`note_activity`）、**调用点 1163（GET）/ 1232（POST），均在鉴权之后**；`/v2/database/ingest`、`/v2/shutdown` 也会刷新它 |
| 有界收尾 | 1480 `deadline = … if timeout > 0 else None`；1484 `db is not None and deadline is not None`；1488 `reason="bridge-exit"` 硬编码；`--exit-ingest-timeout 0` 时**根本不执行 ingest** |
| `lastExitIngestAt` | **两处写入**：1010-1011（`reason=="bridge-exit"`）与 1574（`agent-exit`），且 `tests/test_local_db.py:207` 断言 agent-exit 后会填 —— 不能直接改语义 |
| 写者忙 | `db._writer_busy`（590/887）：同一时刻只允许一个写者 |
| 端口互斥 | 实测 `HTTPServer.allow_reuse_address=1`；Windows 的 `SO_REUSEADDR` 允许同端口二次 bind，**端口占用不能当单实例锁** |
| client 退出码 | `client.main()` 恒 `return 0`（176），HTTP 401/500 只打印 JSON；`stop-bridge.cmd` 因此永远 exit 0 |
| 现有 ensure | **不存在**：`dsh-bridge-recall/index.js:76-98` 直接 `POST /v2/recall`，失败返回 `network`；`client.py` 无 ensure/start/status 子命令；`run-bridge.cmd` 是前台阻塞进程 |

## 3. 目标设计

### 3.1 进程级自退判定

- 新增 `should_exit_process()`，**独立于 watcher**（watcher 会自尽，不能作为依赖）。
- 输入：`process_snapshot()`/`agent_pids()`（153/173，Windows Toolhelp32，5s 一次成本可忽略）、`db.last_activity`、`active_requests`、`db._writer_busy`。
- 条件（全部按**秒**计，不按 tick，避免 `--ingest-tick` 改动后语义漂移）：
  1. 连续 `≥15s` 无任何 agent；
  2. 再过 `--no-agent-grace`（默认 20s）仍无 agent；
  3. 最近 `30s` 无已认证业务请求；
  4. 启动后已存活 `≥--auto-exit-min-uptime`（默认 60s）；
  5. `active_requests == 0` 且 `not db._writer_busy`。
- agent PID 出现 → 取消倒计时；新请求只重置“静默计时”，不取消已累计的无 agent 时间。
- 载体（二选一，推荐前者）：
  - **独立 daemon 控制线程**：只调 `server.shutdown()`（与 1240 同路径），`serve_forever` 正常返回 → `finally: _bounded_exit(...)` 照常收尾；SIGINT 与自退并发时 `shutdown()` 幂等；线程必须 daemon，否则拖住退出。
  - 改造 `serve_forever` 轮询（`service_actions`）：**同线程严禁直接调 `server.shutdown()`**（它等 `__is_shut_down`，只由 `serve_forever` 退出时 set → 自锁死），只能置标志 + 另起线程。
- 收尾语义：
  - `_bounded_exit` 增加 `reason` 形参并透传到 1488；
  - **不改** `lastExitIngestAt` 旧语义，新增 `lastProcessExitIngestAt`（仅进程级退出写入），`status()` 一并返回；
  - `deadline=None`（`--exit-ingest-timeout 0`）时 ingest 不执行 → 用 `_touch_manifest()`（1085-1093）落盘 `lastExitReason` + `lastExitIngestSkipped=true`。

### 3.2 在途请求计数

- 位置：`Handler.do_GET/do_POST` 鉴权之后（1163/1232 旁），`try/finally` 减一；或 `setup()/finish()`。
- 排除 `/v2/shutdown` 自身请求线程（用 `threading.current_thread()` 或按路径跳过），否则判定永远看到 `>0`。
- `/health` **不计数**（否则探活永不自退）；`/v2/database/ingest`、`/v2/search` 应计数。
- 未设 `protocol_version`（默认 HTTP/1.0），每请求一线程、无 keep-alive 悬挂，计数不会泄漏。

### 3.3 默认值

| 参数 | 默认 | 说明 |
|---|---|---|
| `--exit-when-no-agents` | 关 | 开启后才启用 §3.1 |
| `--no-agent-grace` | 20（秒） | 无 agent 后的额外等待 |
| `--auto-exit-min-uptime` | 60（秒） | 启动后最短存活 |
| `--idle-exit-after` | 0（关） | 无请求超时自退，可与上者叠加 |

默认关闭 ⇒ 现有行为字节级不变。

已实现（P1）：

- 参数：`--exit-when-no-agents`（布尔）、`--no-agent-grace`（20s）、`--auto-exit-min-uptime`（60s）、`--idle-exit-after`（0=关）。
- 判定：`_auto_exit_decision()` 纯函数（单测覆盖）——min-uptime → 在途/写者 → 静默 30s → `15s+grace`（no-agent）或 `idle`。
- 载体：daemon 线程，只调 `server.shutdown()`（与 `/v2/shutdown` 同路径）；退出原因经 `reason_box` 传入 `_bounded_exit`，并在 `ingest-log.jsonl` 记 `auto_exit`。
- 记账：`manifest` 新增 `lastExitReason`、`lastExitIngestSkipped`、`lastProcessExitIngestAt`（仅实际收尾时写）；`lastExitIngestAt` 旧语义不变。
- 在途计数：包装 `Handler.do_GET/do_POST`，排除 `/health` 与 `/v2/shutdown`。
- E2E 实测：`--idle-exit-after 4 --auto-exit-min-uptime 2 --exit-ingest-timeout 0` → 2s 可用、11s 退出，`lastExitReason=idle-exit`、`lastExitIngestSkipped=true`。
- 测试隔离提醒：`--database` 默认解析到仓库级 `database/`，与常驻实例共享；做自退实验时应显式指定 `--database <临时目录>`（`FUNCTION_BRIDGE_DATABASE`），否则退出记账会写进生产 manifest。

已实现（P2，`dsh-bridge-recall`）：

- 新配置项：`ensureEnabled`（默认 true）、`autoExit`（默认 true）、`ensureTimeoutMs`（4000）、`ensureCooldownMs`（60000）、`bridgeRepo`/`bridgeRoot`/`pythonPath`（缺省读 `FUNCTION_BRIDGE_REPO`/`FUNCTION_BRIDGE_ROOT`/`FUNCTION_BRIDGE_PYTHON`）。
- 每次 `execute` 前调用 `ensureBridge()`（同一进程内受 cooldown 约束，实际等价于“首次调用前 ensure”），执行 `<venv python> -m function_bridge.client ensure`，`windowsHide=true`、超时即放弃。
- `autoExit=true` 时 ensure 透传 `--exit-when-no-agents`（显式 `autoExit:false` 可关闭）；ensure 还接受 `--no-agent-grace`、`--auto-exit-min-uptime`、`--idle-exit-after` 并逐项转发给 server。插件只对 DSH 桌面 profile 生效，故 no-agent 判定能看到 `DeepSeek Harness.exe`；从 TUI 手动 ensure 时默认不开启 no-agent 自退（node.exe 进程名无法被现有 hints 识别），需要时显式加 flag。
- ensure 子进程透传已解析的 `FUNCTION_BRIDGE_TOKEN`；client 的 `--timeout` 取 `ensureTimeoutMs/1000 - 0.2`，spawnSync 等待 `ensureTimeoutMs + 500`，两者不再互相截断。
- 召回因 `network`/`http_error` 失败时，强制再 ensure 一次并重试一次；成功则追加「已自动启动 Function bridge 并重试」，失败则提示检查仓库与 venv。
- 工具总超时调整为 `timeoutMs + ensureTimeoutMs + 1000`，避免 ensure 挤占召回预算。
- 行为约束：ensure 失败不影响工具返回格式，也不会重试轰炸（cooldown + 单次 force）。

### 3.4 壳（P0）

| 子命令 | 行为 | 退出码 |
|---|---|---|
| `ensure` | `/health` → 必要时 `Start-Process` → 就绪轮询（250ms，≤5s）；返回 `ready/conflict/no-token/timeout` | 0 / 3 / 2 / 4 |
| `status` | 读 `/health` + `/v2/database/status`，输出运行状态、linger 标记、上次退出原因 | 0 |
| `stop` | `POST /v2/shutdown`（full token）+ 等待 ≤8s | 0 / 5 |

P0-2 修复（并发安全）：`ensure` 在 `check → spawn → 写 pid lock → 等 ready` 全程持有 `<root>/ensure.lock` 跨进程文件锁（Windows `msvcrt.locking` / POSIX `flock`），同一时刻只有一个 ensure 能启动；其余 ensure 等锁后直接看到 `/health` ready 并复用同一 pid。wait 超时但子进程仍存活时保留 `bridge.pid`（不再清锁造成第二批实例）。`/health` 增加 `pid`；`service-status` 只认 `service=function-bridge` 的 health，非桥服务/非 JSON 响应分别返回未运行/冲突，不再抛异常。

已实现的调用方式（P0-1）：

```text
python -m function_bridge.client ensure [--root DIR] [--token-file F] [--timeout 5]
python -m function_bridge.client service-status   # 0=运行中 / 1=未运行（免 token）
python -m function_bridge.client stop   [--root DIR] [--timeout 8]
```

实测退出码：`0` ready/stopped、`1` 未运行、`2` 缺 token、`3` 端口被非桥进程占用、`5` 停止失败（端口上是非桥服务）；`4` 启动超时逻辑同 `3`，用 `--timeout` 触发。

实现约束：

- **单实例互斥以 pid 锁文件为权威**（P0-2 已实现）：`<root>/bridge.pid` 存 `{pid, port, startedAt}`，ensure 先查锁——pid 存活则只等就绪（`source=pid-lock`），pid 已死则清陈旧锁再启动；`stop` 成功后清锁。端口在 Windows 不互斥，不能当锁。
- 启动时用 `CREATE_BREAKAWAY_FROM_JOB` 尝试脱离调用方 job（失败则回退），并捕获 `ThreadingHTTPServer(...)`（1626）的 `OSError` 映射为退出码 3/4；就绪判定只用免鉴权 `/health`（1142）。
- `client.main()` 需按响应/网络错误返回非 0（176 现在恒 0），否则 `stop` 的退出码 5 拿不到。
- 壳内禁止：定时器、巡检循环、后台线程、Run 键、进程树绑定。

### 3.5 前置条件（当前只能保持关闭）

“仅当该 agent 的首次调用路径能触发 ensure 时才允许开启自退”这条目前**不成立**：ensure 尚不存在。落点：

1. 插件 `dsh-bridge-recall/index.js:76-98`：`/v2/recall` 前先 `ensure`（失败降级为一句“桥不可用”，不阻塞对话）；
2. `client.py` 增加 `ensure/status/stop` 子命令，供其他 agent 复用；
3. 未完成上述两条前，`--exit-when-no-agents` 必须保持默认关闭。

## 4. 验收标准

1. 冷启动：终止桥 → `ensure` → ≤5s `READY`，只有一个实例（pid 锁文件生效）。
2. 并发 10 次 `ensure`：只启动 1 个实例，其余直接 READY。
3. 已运行：`ensure`/`stop` 均为幂等；`stop` 后 5s 内进程消失、`manifest.lastExitIngestAt` 更新。
4. 自退（开关打开）：全部 agent 退出 → 15s + grace 20s + 静默 30s → `_bounded_exit(reason="no-agent-exit")`，`manifest` 记 `lastProcessExitIngestAt`；期间 agent 回来则取消。
5. 在途保护：`ingest`/`search` 进行中不触发自退；`/health` 探活不阻止自退。
6. `--exit-ingest-timeout 0`：退出时标 `lastExitIngestSkipped=true`，不写 `lastProcessExitIngestAt`。
7. 开关关闭：行为与修改前一致（含 `lastExitIngestAt` 仍由 bridge-exit/agent-exit 写）。

## 5. 不做的事

- 壳不巡检、不轮询、不起后台线程；不在 agent 运行期由壳停桥。
- 不注册自启动、不写 Run 键、不建计划任务、不注册服务；不绑进程树。
- 不用客户端钩子做结束判定（覆盖不全）。
- 不把“提醒”做成阻塞交互（会话已结束，无人接收）；只留 `lingering` 标记，下次 `ensure` 回显。
