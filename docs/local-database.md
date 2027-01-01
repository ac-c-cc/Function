# 本地数据库（分类文件夹）

状态：**已实现并灌入本机数据**（2026-12-17）。位置：`E:/function/bridge/database`，即 bridge 容器下与 `repo/`、`tools/` 平级的一个真实文件夹。代码中默认由 `default_database_root()` 推导为仓库的上一级 `/database`，不写死盘符；可用 `--database` 或 `FUNCTION_BRIDGE_DATABASE` 覆盖。

需求口径：**访问时优先走数据库（依旧保持分类）**、**访问时可以更新**、**数据库新增数据的时机从「空闲时段」改为「任意 agent 启动时」**。

## 为什么是文件夹而不是单文件 / SQLite

- 分类是**结构性**的：一个 agent 一个目录，`agent=` 查询、`agents[]` 计数、per-agent allowlist 都直接对应真实路径，不需要在表里再做一次分组。
- 不与任何 agent 自己的存储格式耦合（设计评审明确否掉了直接读 Orca 的 `session-search.sqlite` 当后端）。
- 每个文件都是「整文件原子替换」，读者不会看到撕裂的记录，写者不需要事务日志。
- 数据库在 `repo/` **之外**，因此不会进 git、不会污染仓库，也与 `.venv` / 工具脚本隔离。

## 目录布局

```text
E:/function/bridge/database/
  manifest.json              version / 分类计数 / 触发配置 / 上次入库统计 / tombstones
  ingest-log.jsonl           每次入库一行（append-only 审计）
  watch-log.jsonl            watcher 生命周期事件（rearm / stopped / error）
  dsh/                       ← 每个 agent 一个目录（分类）
    meta.json                该 agent 的会话元数据清单
    skips.json               跳过标记（指纹未变的不可缓存正文不再重扫）
    sessions/                正文缓存（DSH 为 kind=dsh-text-events 的检索文本缓存）
  workbuddy/  meta.json + sessions/<canonicalId>.json
  codebuddy/  meta.json + sessions/<canonicalId>.json
  trae/       meta.json + sessions/<canonicalId>.json
    cloud/    云端会话快照：index.json + <sessionId>.jsonl（bridge 自有，非 agent 存储）
  orca/       meta.json（来自 Orca agent-session-domain.db，只读、metadata-only）
```

会话身份仍是 `(agent, canonicalId)`；缓存文件名就是 canonical id，标题永不作键。`meta.json` 内容是 `SessionRecord.to_dict()` 的数组，与 `/v2/sessions` 返回的字段完全一致，所以「库里是什么」和「接口给什么」不会有第二套格式。

## 三条写入策略

### 1. 访问时优先走数据库

`/v2/sessions`、`/resolve(agent)`、`/request(read/query, agent)` 的元数据来自 `SessionIndex`，而索引现在由**各 agent 的 `meta.json` 装载**（不再是单个 `session-index.json`）。非 DSH 的 `read` 先查 `sessions/<id>.json`：

- **命中**：直接返回库内归一化 events，`source=local-database`、`databaseHit=true`。不 stat 源文件、不读源文件、不写库，是最纯的一条路径。
- **未命中**：回退到 agent 的 NDJSON 事实源读取，并在响应里标 `source=agent-ndjson`。

v1 零改动的约束仍然成立：`GET /sessions`、缺省 `agent=dsh` 的 `/resolve` 与 DSH 的 `/request read` 形状逐字节不变（DSH 正文是 zstd，由 `read_driver` 解压，不走 NDJSON 缓存）。

### 2. 访问时可以更新

未命中时，读完源**立即把该会话写回数据库**，下一次访问就是命中：

- `update_on_access()` 写 `sessions/<id>.json`（`cachedBy=on-access`），并**只刷新该 agent 的 `meta.json`**，因此刚新建的会话在同一次访问里就能被 `/v2/sessions` 看到。
- 响应新增 `databaseUpdated`；`ingest-log.jsonl` 追加 `reason=on-access`。
- 绝不缓存不完整的正文：事件数超过 `cacheMaxEvents`、扫描触发 `scanCap`、或最后一行残缺时，不写缓存、标记 `pending`，等下一次批量入库重试；重试仍失败时保持 `pending`，并在 `<agent>/skips.json` 记录该指纹，指纹未变时下次入库直接跳过、不再重扫源文件。这样「库命中」永远不会伪装成完整答案（延续 P0 不静默降级的约束）。
- 命中时**不更新**——更新只发生在 miss。

### 3. 任意 agent 启动时批量更新（替代「空闲时段」）

原设计的「连续 N 秒无请求 = 空闲」被替换为 `AgentLaunchWatcher`：只有**任意 agent 启动**才触发全库增量入库。

启动信号（每次 `tick` 采集，默认 5 秒）：

| 信号 | 判定 | 强度 |
|---|---|---|
| 进程 | `Toolhelp32Snapshot` 枚举进程名（去扩展名、小写），与按 agent 归类的 PID 快照比较，出现**新 PID** | 强信号，触发入库 |
| 存储根 | 各 agent 已知的 `~/.dsh`、`~/.dsh-tui`、`~/.workbuddy`、`~/.codebuddy`、`~/.trae-cn`、`%APPDATA%/Orca` 等根目录 mtime 变化 | 弱信号，只标 `request_ingest()`，不单独触发 |

进程名提示（`AGENT_PROCESS_HINTS`）：dsh → `dsh-tui` / `DeepSeek Harness`；workbuddy → `WorkBuddy-app` / `workbuddy-cu` / `workbuddy-cua`；codebuddy → `CodeBuddy`；trae → `Trae CN`；orca → `Orca`。可用 `FUNCTION_BRIDGE_AGENT_PROCESSES="agent=name,name;agent2=name"` 覆盖/补充（进程名小写、不带扩展名）。

其它规则：

- 触发后只 `refresh` 有信号的 agent（`ingest(agents=detected)`），仍按分类写各自的 `meta.json`。
- `min_interval`（默认 60s）防抖；防抖窗口内的信号进 `_deferred`，**不丢失**，间隔满足后补一次 `reason=agent-launch` 入库。
- 数据库从未入库过（`lastIngestAt` 为空）时，首个 tick 做一次 `reason=bootstrap` 灌库。
- 目录 mtime 变化很频繁（agent 运行时一直写），所以弱信号只标 dirty，避免退化成定时轮询。
- 进程枚举用标准库 `ctypes`，无第三方依赖、无编码问题；非 Windows 退回 `/proc/*/comm`。

批量入库 `ingest()` 仍是**唯一的全量写者**：`SessionIndex.refresh()` 增量重枚举 → 写各 agent `meta.json` → 对新增/指纹变化的会话重缓存正文 → 删除消失会话的缓存 → 更新 `manifest.json` → 追加 `ingest-log.jsonl`。`partsFingerprint`（size/mtime/ctime/path）用于判断缓存是否过期。

### 4. 随 agent 退出结束更新会话记录进程

与「启动时更新」对称，`AgentLaunchWatcher` 现在自己管理生命周期（不需要 `--exit-with-agents`，bridge 服务本身不退出）：

- **退出收尾**：某 agent 的 PID 集合由非空变空 → 立即对该 agent 做一次 `reason=agent-exit` 入库（不受启动防抖限制，退出是稀疏事件），把退出前的会话记录补齐；随后从 `_deferred` 丢弃该 agent 的更新活动，`_active` 移除它。
- **线程自行结束**：当所有 agent 进程都不在、没有 deferred 信号时，`should_finish()` 为真（pending 的不可缓存正文不阻塞结束），watcher 线程跳出循环并结束，在 `watch-log.jsonl` 写一条 `launch_watch_stopped`。**不再有更新线程常驻**；`GET /v2/database/status` 的 `launchWatch` 显示 `stopped-no-agents`。
- **懒唤醒 + 观察窗口**：停止后任意 HTTP 访问会经 `note_activity()` → `ensure_running()` 重新拉起 watcher（`launch_watch_rearmed`）。唤醒后保留 `rearm_grace`（默认 30 秒）观察窗口，窗口内即使无 agent 也不立即停止——否则「刚唤醒、agent 随后启动」会被漏掉。窗口内检测到 launch 即回到正常生命周期；窗口到期仍无 agent 则再次自行结束。
- 停止/唤醒/收尾都在 `ingest-log.jsonl` 留痕：`launch_watch_stopped`、`launch_watch_rearmed`、`agent-exit`；`status()` 另给 `launchWatch` 与 `lastExitIngestAt`。

### 5. bridge 退出收尾（有界）

bridge 自身收到 `SIGINT`（Ctrl+C）/ `SIGTERM` 时，在退出前做一次**有界**收尾入库，总耗时有硬上限，任何失败都不阻塞退出：

| 项 | 规定 |
|---|---|
| 总预算 | `--exit-ingest-timeout`，默认 5 秒；`0` 关闭收尾 |
| 阶段 A（必做） | `index.refresh()` → 写各 `meta.json` + `manifest.json` + `ingest-log.jsonl`，不扫正文 |
| 阶段 B（有预算才做） | 逐条检查截止时间补缓存正文（`force_body=False`、尊重 `skips.json`）；超时后剩余会话留在 `pending` |
| 拿锁 | `timeout=min(2.0, 剩余时间)`；超时返回 `{"skipped": "write_locked"}` |
| 与 watcher 冲突 | `_writer_busy` 时最多等 1 秒（不抢写），仍忙则跳过 |
| 记录 | `ingest-log.jsonl` 追加 `reason=bridge-exit`（`durationMs`、`bodyCached`、`phase=complete|partial|metadata-only`）；`manifest.json` 持久化 `lastExitIngestAt`（重启后 `load_into_index` 读回） |
| 顺序 | `watcher.stop()`（join 收紧到 0.2s）→ 有界收尾入库 → `server_close()` |
| 失败/第二次信号 | 记 `bridge_exit_ingest_failed`，进程退出码仍为 0 |

边界：

- **Windows 硬杀不生效**：`Stop-Process` / `TerminateProcess` 不会执行任何清理；只有控制台 Ctrl+C 或可送达的信号走这条路径。
- 预算耗尽时库停在「元数据已刷新、正文未补全」，不承诺「退出即完整」；队列 drain 在退出时不做（没有在线 agent 可投递）。
- 最坏多等 5 秒；默认实际通常几百毫秒，可用 `--exit-ingest-timeout 0` 完全关闭。

### 6. Trae 云端会话导入

本地 Trae 只有 `~/.trae-cn/memory/.../session_memory_*.jsonl`（turn-summary）。启用 `--trae-cloud-import`（或 `FUNCTION_BRIDGE_TRAE_CLOUD=1`）后，入库前会先用本机 Trae CN 客户端的登录态（`storage.json` 里的 `iCubeAuthInfo://icube.cloudide`，本地解密）调用 Trae 云端 `chat_sessions` API，把完整会话消息归一化写入 bridge 自有的 `<database>/trae/cloud/<sessionId>.jsonl` + `index.json`：

- `SessionIndex` 的 trae adapter 同时枚举本地摘要与云端快照；同一 id 时云端 `fidelity=full` 覆盖本地 `turn-summary`。
- 快照文件是普通 NDJSON part，指纹/正文缓存/跳过标记沿用既有逻辑；云端会话被删除时快照会被清理并进入 tombstone。
- 增量：`updated_at` 未变且快照存在时不重复拉取消息；同步失败只记 `cloud.error`，不影响本地入库。
- 该导入只读 Trae 本机凭据、只写 bridge 数据库目录，不写任何 agent 自己的存储。

### 7. WorkBuddy 云端会话存档

本地 WorkBuddy 只保留 `~/.workbuddy/projects/*/*.jsonl`；`type=cloud` 的会话只存在账号侧（本机 SQLite 仅元数据）。启用 `--workbuddy-cloud-import`（或 `FUNCTION_BRIDGE_WORKBUDDY_CLOUD=1`）后，入库前由 `workbuddy_cloud.py` 归档到 bridge 自有的 `<database>/workbuddy/cloud/<conversationId>.jsonl` + `index.json`：

- **取数**：用 WorkBuddy 桌面端登录态（`auth/workbuddy-desktop.info` 的 `$wbEncrypted` 字段）调用 `GET /v2/as/conversations/` 列出云端会话；再取 `/console/as/conversations/{id}/session` 的沙箱令牌，向 ACP `/acp/bootstrap` 发送 `session/load`，从 SSE `session/update` 流重建历史。
- **解密**：`$wbEncrypted` 的主密钥来自 WorkBuddy 内置 Electron 的原生 `workbuddyStorage.loggerGet()`；通过 `WorkBuddy-app.exe` 的 `ELECTRON_RUN_AS_NODE=1` 执行内嵌 Node 脚本完成 AES-256-GCM 解包，令牌只经 stdout 返回、不落盘。可执行文件按「环境变量 `FUNCTION_BRIDGE_WORKBUDDY_EXE` → 运行中进程 → 注册表卸载项」自动发现。
- **内容**：保留 user / assistant 消息（按 `messageId` 合并分块）、每个工具调用一行 `[tool:kind]`（参数截断 2KB）；`agent_thought_chunk`、`tool_call_update`、`plan`、`usage_update` 不入库；会话元数据（标题、时间、状态、模式）进 `index.json`。
- **索引**：`SessionIndex.workbuddy_cloud_dir` 枚举云端快照，`ID_PATTERNS["workbuddy"]` 同时接受本地 UUID 与云端数字 id；与本地会话按 id 合并（云端 `fidelity=full` 优先）。快照是普通 NDJSON part，缓存/跳过/搜索逻辑完全复用。
- **增量与失败**：`updatedAt` 未变且快照存在时不重复拉取；单会话拉取失败保留旧快照并记 `errors[].code`（`network`/`http_error`/`api_error`/`bad_response`）；云端删除的会话会清理快照。同步失败不阻塞本地入库。
- **不干扰**：只读 WorkBuddy 本机凭据与云端，只写 `<database>/workbuddy/cloud/`；不改 WorkBuddy 自身存储。

## 端点与命令

| 入口 | 行为 |
|---|---|
| `GET /v2/database/status` | 库根、分类计数、缓存文件数、pending、`skipMarkers`、上次入库时间、触发配置、`launchWatch`、`lastExitIngestAt`；只读 token 可访问 |
| `POST /v2/database/ingest` | 手动触发一次全量入库；**需 full token**，只读 token 返回 403 |
| `--ingest-now` | 一次入库后退出；不启 HTTP 服务、不需要 token |
| `--no-launch-watch` | 关掉启动监听，只留访问更新与手动入库 |

新增 CLI 参数：`--database`、`--ingest-min-interval`（默认 60）、`--ingest-tick`（默认 5）、`--launch-rearm-grace`（默认 30）、`--cache-max-events`（默认 2000）、`--exit-ingest-timeout`（默认 5，0 关闭）、`--trae-cloud-import`、`--workbuddy-cloud-import`；环境变量：`FUNCTION_BRIDGE_DATABASE`、`FUNCTION_BRIDGE_AGENT_PROCESSES`、`FUNCTION_BRIDGE_TRAE_CLOUD`、`FUNCTION_BRIDGE_TRAE_STORAGE`、`FUNCTION_BRIDGE_WORKBUDDY_CLOUD`、`FUNCTION_BRIDGE_WORKBUDDY_HOME`、`FUNCTION_BRIDGE_WORKBUDDY_EXE`。`--allow-agents` 仍是启用跨 agent 层（含数据库）的总开关，不传时 v1 行为不变。

## 边界

- **DSH 读仍走 `read_driver`**：v1 读契约不变；2026-12-18 起只为**全文检索**缓存 DSH 的文本事件（`kind=dsh-text-events`，默认每会话最多 8000 条文本事件、解压上限 64MB；超过/残缺不缓存，走 `skips.json`）。缓存不被用作 read 响应。
- **Orca 现在为 metadata-only**：`enumerate_orca` 只读 `%APPDATA%/Orca/agent-session-domain.db` 的 `agent_session_records`，有标题/workspace/时间；消息正文由 provider（Claude/CodeBuddy）持有、未暴露，故 fidelity=metadata、bodyAvailable=false。
- **当前会话未缓存**：`24d103c2-...`（1961 events、触发 8MB scanCap）因超限被跳过，访问时回退源、标 pending。
- 数据库可能滞后于事实源一个启动周期，这是「只在 agent 启动时更新」的预期代价；访问 miss 会立即补上该会话，不会读到空结果。

## 本机实测（2026-12-17）

```text
分类计数：dsh 44 / workbuddy 14 / codebuddy 3 / trae 7 / orca 0 = 68
正文缓存：21 个文件（workbuddy 13 + codebuddy 1 + trae 7），dsh 0、跳过 1
```

端到端（临时 8766 端口，验证后已关闭，未设常驻）：

- 连续两次 `read agent=trae` → `source=local-database`、`databaseHit=true`、`cachedAt` 不变（纯库命中）。
- 删掉该缓存后读取 → `source=agent-ndjson`、`databaseUpdated=true`，缓存文件被重建且 events 一致；再读 → 重新库命中。
- 只读 token 调 `/v2/database/ingest` → 403 `readonly_token`；v1 `/sessions` 仍返回 23 个 DSH 会话。
- **启停闭环**（用 `FUNCTION_BRIDGE_AGENT_PROCESSES` 把一个短命进程映射成某个 agent 来模拟）：`agent-exit` 收尾入库 → `launch_watch_stopped` → HTTP 访问 `launch_watch_rearmed` → 新 PID 触发 `agent-launch` → 再次 `agent-exit` → `launch_watch_stopped`；入库记录在 `ingest-log.jsonl`，watcher 生命周期记录在 `watch-log.jsonl`；`/v2/database/status` 的 `trigger.exitPolicy=final-ingest-then-stop`。验证后临时 bridge 已关闭，未设常驻。
- 单测 91/91（v1 56 + session_index 13 + server 3 + local_db 19）。

## 本机实测（2026-12-18）

- **Trae 云端导入**：`--ingest-now --trae-cloud-import` 拉取 20 个云端会话、3504 条事件，写入 `trae/cloud/` 快照并缓存正文；`trae` 分类由 8 → 28，总记录 69 → 89。目标会话 `6b2409d3a94b1fdacd277925`（查询进程退出相关说明）`fidelity=full`、30 条消息、85 条 events，方案正文可从库直接读出。
- **有界退出**：新增 `--exit-ingest-timeout`（默认 5s）、`deadline` 感知的 `ingest`、`lastExitIngestAt` 持久化、`watcher.stop()` join 0.2s；`SIGINT`/`SIGTERM` 走 `watcher.stop() → 有界入库 → server_close()`。
- 单测 111/111（新增 trae_cloud 5 项 + 有界退出 8 项）。

## 2026-12-18 增强（按需刷新 / 检索 / 观测 / 权限）

- **DSH 文本缓存 + 全文检索**：`POST /v2/search`（`{"query":"...","agent":["dsh"],"limit":20,"redact":true}`）与 `client search`；只搜已缓存正文（NDJSON 正文、Trae 摘要/云端正文、DSH 文本事件），未缓存数量在 `sessionsWithoutBody`；DSH 缓存新增 `--dsh-cache-max-events`（默认 8000）与 64MB 解压上限。
- **过期提示（不引入后台轮询）**：`staleness()` / `status()` 增加 `lastIngestAgeSec`、`stale`、`staleAfterSec`（`--stale-after-hours`，默认 6h）、`staleHint`；`/health` 带 `database.stale`；`/v2/search` 与 cross-agent read 带 `databaseStale`/`staleHint`；`client health`/`client db-status` 向 stderr 打 WARNING。过期时按需执行 `ingest-now.cmd`（`--ingest-now`，1–2 秒、无服务、无 token）或 `client ingest`。
- **优雅退出**：`POST /v2/shutdown`（full token）+ `client shutdown` / `stop-bridge.cmd`：返回 202 后触发 `server.shutdown()`，走有界退出入库（实测 `lastExitIngestAt` 写入、`reason=bridge-exit`）；只读/agent token 被 403 拒绝。**不安装任何常驻服务**（见 [on-demand-ops.md](on-demand-ops.md)）。
- **Orca adapter**：`enumerate_orca` 只读 SQLite（`mode=ro`），环境变量 `FUNCTION_BRIDGE_ORCA_DB` 可覆盖；仅当传入 home 等于真实用户 home 时才回退到进程 `APPDATA`（测试用临时 home 不会读到本机库）。
- **日志轮转**：`ingest-log.jsonl` / `watch-log.jsonl` / `audit.jsonl` 超过 `--log-max-mb`（默认 5MB）时自动轮转为 `.1` / `.2`（保留 2 份）。
- **Trae 云端错误分类**：`CloudError.code` 取值 `token_missing | token_expired | network | http_error | api_error | bad_response`；`sync_trae_cloud` 返回 `ok`/`tokenExpired`、单个 session 错误带 `code`，遇到 token 过期提前停止；`LocalDatabase.ingest` 将失败写入 `manifest.json` 的 `lastCloudSync`（含 `errorKind`/`at`），`/v2/database/status` 可见；本地入库不会因云端失败而中断。
- **per-agent token + 脱敏**：`FUNCTION_BRIDGE_AGENT_TOKENS` 每 agent 一把只读 token；非 full token 的 read/search 默认脱敏。详见 [cross-agent-access.md](cross-agent-access.md#鉴权) 与 README「鉴权与脱敏」。
- **实测（2026-12-18 临时库 + 临时端口 8796–8799，验证后已关闭并清理）**：全量入库 `scanned 82 / bodyCached 46`（dsh 23、workbuddy 13、trae 9、codebuddy 1；orca 12 条 metadata）；DSH 搜索命中 `19006a93`（dsh-model 相关 1408 分）；trae-token 只能搜 trae、读 dsh 返回 403；只读 token 搜索默认 redacted；`/v2/shutdown` 后有界退出把 `lastExitIngestAt` 写入 manifest；单测 126/126。
- **WorkBuddy 云端存档（2026-12-18 生产库 `E:\function\bridge\database`）**：`--ingest-now --workbuddy-cloud-import` 拉取 5 个云端会话、498 条事件（`2127790646503534592` 最大：165 条消息 / 390 events），写入 `workbuddy/cloud/` 并缓存正文；`workbuddy` 分类 14 → 19，总记录 102 → 107；`id_matches("workbuddy", "2127816849247547392")` 可直接读取。单测新增 `tests/test_workbuddy_cloud.py` 7 项，全量 133/133。

## 2026-12-18 检索质量、派生索引与安全收尾

### 云端同步防误删（优先修复）

- `fetch_cloud_sessions` / `fetch_cloud_conversations` 达到 `CLOUD_MAX_PAGES`、分页 token 重复/不前进或空页带下一页时，抛 `CloudError(code="list_incomplete")`，不再静默返回不完整列表。
- 列表获取失败/不完整时 `sync_*_cloud` 保留全部旧快照与旧 `index.json`，返回 `ok=false`、`listComplete=false`、`pruned=0` 与 `errors[].code`；只有完整成功的列表才允许 prune。
- Trae 历史拉取中途 `token_expired` 时保留所有未遍历旧快照并跳过 prune；WorkBuddy 单会话失败仍保留该会话旧快照。

### 阶段 0：评测基线与覆盖报告

- `function_bridge/search_eval.py` + `scripts/eval_search.py`：
  - 固定合成 fixture（`tests/fixtures/search_eval.json`，12 文档、14 条中英查询、8 条无答案查询，按 train/holdout 分组），不依赖本机隐私会话。
  - 对比旧空格分词 AND（`legacy`）与新多通道排序（`new`），输出 `recall@5`、`MRR@5`、无答案误报率、延迟中位数/P95。
  - `--database <path>` 只读输出覆盖缺口报告（records / cachedFiles / eventsCached / searchableBodies / metadataOnly）。
  - `--snapshot <path>` 输出搜索响应结构快照（旧字段 + 新字段）。
- 当前 fixture 结果：legacy `recall@5=0.2857`、`MRR@5=0.2857`；new 全部 `recall@5=1.0`、`MRR@5=1.0`，无答案误报率 `0.0`（train/holdout 均为 0）。
- 生产库实测（72 个有正文会话）：旧 JSON 全量扫描约 256–432ms/次；新实现阶段 1（JSON 扫描）约 276–432ms；阶段 2 走 FTS5 候选池后：选择性中文查询约 52–62ms，宽泛查询（候选多、需回读候选 JSON 重排）约 180–350ms。索引只减少候选集，不缓存正文，宽泛查询仍受候选 JSON 读取限制。

### 阶段 1：多通道检索（旧字段语义不变）

- 新增 `function_bridge/retrieval.py`：拉丁词 + CJK 2-gram 分词、停用词过滤；6 个独立通道 `strict` / `relaxed` / `like` / `single` / `title` / `ngram`，RRF（K=60，权重 1.0/0.8/1.0/0.6/1.0/0.7）；长度归一化（下限 0.4）与 30 天半衰期时间衰减（下限 0.5）。拉丁词按词边界计数，避免 `term` 命中 `deterministic`。
- `search_bodies()` 保留旧字段旧语义：`terms` 仍为空格切分、`matches`/`score` 仍按旧公式；新增 `queryTokens`、`searchVersion`、`searchBackend`、`searchDegraded`，每条结果新增 `rankScore`、`channels`、`ranking`；排序使用 `rankScore`，snippet 按新 token 定位。
- 无答案查询不再被单字/子串噪声制造结果；长中文省略查询可命中（如“我下午想喝点冰的咖啡”命中冰美式咖啡会话）。

### 阶段 2：SQLite FTS5 派生索引

- `scripts/fts5_spike.py` 实测（生产库 72 个有正文会话、17.25MB 文本、245 万 token）：

  | 配置 | 体积 | 查询中位数 | snippet/原位删除 |
  |---|---|---|---|
  | default FTS5 | 21.91 MB | 0.22 ms | 支持 |
  | contentless | 6.27 MB | 0.23 ms | snippet 为 NULL；DELETE 不支持 |
  | contentless + detail=none | 2.02 MB | 0.09 ms | snippet 为 NULL；DELETE 不支持 |

  选择 default FTS5：可原位更新/删除并保留 snippet；contentless 需保存旧 token 或整库重建，暂不采用（体积差异已在脚本中可复测）。
- `function_bridge/search_index.py` 维护派生文件 `<database>/search.db`（WAL、单写锁、schema/分词器版本 `SEARCH_INDEX_VERSION`，版本不匹配自动重建）：
  - `sessions` 表保存 agent/sessionId/title/workspace/updatedAt/缓存指纹/body 长度/searchable/eventsCached；`docs` FTS5 表存正文 + 标题/workspace 的拉丁词与 CJK 2-gram。
  - 增量同步：文件指纹未变跳过；变化则重建该行；缓存被删除、清空或 prune/tombstone/云记录消失后下次 ingest 同步删除索引行；`update_on_access` 只更新该会话一行。
  - 钩子：`ingest()` 末尾（含 prune/tombstone/云快照合并结果，受 `deadline` 约束，失败只记 `searchIndex.error` 不影响入库）与 `update_on_access()`（单行）；`status()` 增加 `searchIndex`（体积、行数、meta）。
  - 查询：`search_bodies(..., backend="auto"|"json"|"index")`；`auto` 优先走 FTS5（AND + OR 候选池 ≤400，再用同一 `retrieval.rank_documents` 重排），索引缺失/损坏/版本不符/纯单字 CJK 查询自动回退 JSON 扫描并标记 `searchDegraded`（强制 `index` 时）；`searchBackend` 标明 `sqlite-fts5` 或 `json-scan`。
  - 等价性：固定 fixture 上 `json` 与 `index` 两个后端 top-k 完全一致（含中文省略、英文、无答案查询），单测覆盖。

### 事件正文提取修复（覆盖缺口）

- `normalise_event` 原先只识别 content part 的 `type == "text"`，WorkBuddy / CodeBuddy 使用 `input_text` / `output_text`，导致其本地缓存事件 `text` 为空、正文不可检索；现同时识别 `text | input_text | output_text` 及纯字符串 content。
- 对生产库执行一次 `force_body=True` 重缓存后，可检索正文由 58 → 72（workbuddy 5→18、codebuddy 0→1）。

### 安全与审计收紧

- `redact.py` 新增 JSON 键值模式，覆盖 `{"password": "..."}` 等 WorkBuddy `rawInput` 合并文本。
- `/v2/search` 审计不再落原始查询，只记 `queryLength` + 以 full token 为密钥的 `queryHmac`（16 hex）。
- `/health` 只保留 `database.enabled`/`database.stale` 全局状态；详细计数、时间戳、索引体积在已鉴权并按 token 作用域过滤的 `/v2/database/status`。

### 阶段 3：快照绑定游标、DSH 帧索引与适配器契约

- **快照绑定游标**（`server.py`）：
  - `read`（DSH v1 与 cross-agent）响应新增 `snapshotId`、`cacheVersion`、`nextCursor`；`nextCursor` 仅在 `hasMore` 时非空，编码 `{v, snapshot, offset, order}`（base64url）。
  - 请求 `action.cursor` 可续读；`head`/`tail` 均按游标记录的 `offset/order` 继续（tail 用于向更旧事件翻页）。
  - 快照身份：DSH 用 `log 路径 + size + mtime_ns`；cross-agent 用 `agent + canonicalId + partsFingerprint`（源读与缓存写一致，缓存更新后旧游标失效）。
  - 游标损坏 → `warnings` 含 `invalid_cursor`；快照已变 → `cursor_stale`，忽略游标并从起点/调用方 offset 重读；详细数据仍可由调用方决定是否重试。
- **DSH zstd 帧索引**（`read_driver.py`）：
  - 实测确认帧与事件并非 1:1（生产会话 210 帧 / 440 事件），原“一帧一事件”注释已更正。
  - `read_session_log(..., cache_dir=...)` 构建派生帧索引（每帧 offset/compressedLen/decompressedLen/是否行首边界/事件类型计数），缓存在 `<bridge>/dsh-frame-cache/<hash>.json`（仅偏移、计数、时间戳，不含事件正文；路径/大小/mtime 变化自动重建；内存 LRU 32 条）。
  - `scope=summary` 直接用索引元数据，不解压任何帧；`events/messages` 按匹配事件范围定位起始帧并只解压所需帧（含跨帧拆行处理：起始帧回溯到行边界），尾部读取只触及尾部帧。
  - 生产会话实测：首次构建索引约 26ms（210 帧）；之后 summary 0 帧解压；读取最后一条消息仅解压 2 帧、约 2ms。
  - 响应新增 `frameIndex: {total, decompressed, cached}`。
- **适配器契约测试**（`tests/test_adapter_contracts.py`，5 项）：WorkBuddy/CodeBuddy 本地 NDJSON（`input_text`/`output_text`）、Trae 本地日摘要（turn-summary）、DSH zstd 多帧（跨帧拆行 + 投影元数据）、Orca metadata-only、Trae/WorkBuddy 云端快照（`index.json` + `.jsonl`）均用脱敏最小 fixture 覆盖。

### 阶段 4 剩余：云端重试

- Trae / WorkBuddy 的 `_get_json` 对 HTTP `429/500/502/503/504` 重试 3 次，退避 0.5s/1s（优先遵守 `Retry-After`，单次上限 2s）；401/403 仍直接归类 `token_expired`，网络异常仍立即归类 `network`。
- 云端同步保持顺序执行（并发度为 1），不会并发压测云端接口。

### 阶段 5：`/v2/recall` 自动召回

- 新增 `POST /v2/recall`（`function_bridge/recall.py` + `server.py`），输入三种来源：
  - `sessionId` + `agent`：读取当前会话尾部最近消息（DSH 用 summary 的类型直方图计算 messages 偏移后只读尾部；其他 agent 优先读缓存，未命中直接扫描源但不写缓存），响应 `querySource=session-tail`，并自动从候选中排除当前会话。
  - `messages`：`[{role, text}]`，仅保留 `user`/`assistant`，响应 `querySource=messages`。
  - `text`：显式文本，响应 `querySource=text`。
- 查询构造（`build_recall_query` / `clean_recall_text`）：只取末尾 `maxEvents`（默认 8）条人类/助手文本，截取末尾 `maxQueryChars`（默认 1200）字符；剔除 `<system-reminder>`/`environment_context`/`recall`/`memory` 块，以及 `# AGENTS.md`、`reconstructed-memory`、`Previous conversation summary`、`[tool:` 等注入/工具标记行，避免工具输出和上一轮 recall 结果自我强化。
- 检索与返回（`recall()`）：复用 `db.search_bodies` 的多通道 RRF + FTS5 候选池（按 `limit*3` 扩大后过滤当前会话、按首个 snippet 内容去重、截断到 `limit`，默认 5、上限 20）；每个候选返回 `agent/sessionId/title/workspace/fidelity/cachedAt/rankScore/channels/snippets/source`；snippet 通过 `db.read_cached` 定位到命中事件并带 `eventSeq`/`role`，长度受 `maxSnippetChars`（默认 400）限制。
- 权限与隐私：沿用 token scope 的 agent allowlist（`agents` 只能取 scope 内 agent，越权 403）；非 full token 或 `redact=true` 时对 snippet 走 `redact_text`；`empty_query` 返回空候选并带 `warnings`；`/v2/recall` 审计事件只记录 `queryLength`、`queryHmac`、`agents`、`querySource`、`returned`、`redacted`，不记录原始文本；全程只读，不写会话/缓存/数据库，不调用 LLM。
- 实测（真实 DSH 会话尾部）：正确剔除注入文本，生成查询并召回相关历史会话（含“查询进程退出相关说明”）；单元测试 `tests/test_recall.py` 6 项覆盖查询清洗、尾部来源、当前会话排除、messages/text/脱敏、参数校验与只读 token。

### 实测（2026-12-18 生产库）

- 重新 `--ingest-now` + `force_body=True`：108 条记录（dsh 45、workbuddy 19、codebuddy 3、trae 29、orca 12）；覆盖报告（`scripts/eval_search.py --database E:\function\bridge\database`）：72 个可检索正文（66.7%）、36 个 metadata-only——dsh 24/45、workbuddy 18/19、codebuddy 1/3、trae 29/29、orca 0/12。
- 生产 `search.db` 已生成（约 27MB，72 行），`/v2/database/status` 的 `searchIndex` 可见；`eval_search.py` fixture 指标与无答案误报保持通过。
- 新增单测：`tests/test_retrieval.py` 10 项、`tests/test_search_index.py` 5 项、`tests/test_adapter_contracts.py` 5 项、`tests/test_cursor.py` 2 项、`tests/test_recall.py` 6 项；read_driver 新增帧索引 2 项；云端防误删新增 5 项、429 重试 1 项；全量单测 172 项通过。

### 2026-12-18 修复：排序证据门槛、后端等价与召回定位

- **排序需要至少一个 token 证据**：`retrieval.rank_documents` 先要求文档命中至少一个 query token（拉丁词或 CJK 2-gram，标题/workspace 命中也算），`like`/`single` 字符覆盖通道只作为补充证据，不能单独让一篇文档成为命中。否则只靠共享常见汉字的噪声文档会占位，且 token 化 FTS5 候选池必然与全量 JSON 扫描不一致。
- **FTS5 候选池完整性与新鲜元数据**：`search_candidates` 以 `limit+1` 探测截断并返回 `truncated`；`search_bodies` 用完整预算 `CANDIDATE_LIMIT=400`，仍截断时自动退回 JSON 全量扫描，不再重排残缺候选池。索引路径优先使用内存中的 `meta.json`（title/workspace/updatedAt）而不是 `sessions` 表里可能滞后的副本，消除时间衰减造成的排序差异。生产库 14 条宽/窄查询在 `backend=json` 与 `backend=index` 下 top-10 顺序完全一致。
- **召回片段锚定真实命中事件**：`recall._matched_event_snippets` 只在缓存里的 user/assistant 事件中选片段，按命中的不同 query token 数排序，snippet 带该事件自己的 `eventSeq`（DSH 为 seq，NDJSON 为 id）与 `role`；优先 `user`/`assistant`，不再让 system prompt/tool 结果当第一命中。没有人类/助手事件命中（如仅标题命中）时保留搜索 snippet，但 `eventSeq`/`role` 明确为 null，不伪造定位。
- **注入清洗**：`clean_recall_text` 的块级正则增加 `<reconstructed-memory>...</reconstructed-memory>`（DSH 记忆注入的真实标签）。
- 新增回归测试：无 token 字符噪声不是命中、两后端对噪声文档结果一致、候选截断回退、`reconstructed-memory` 块清洗、召回片段落在正确的 user/assistant 事件。全量单测 177 项通过。

### 2026-12-18 DSH 能力插件（`dsh-bridge-recall`）

- 新增依赖无关的 DSH host 插件 `dsh-bridge-recall/`（不 import `@deepseek-ai/*`，避免 link 插件解析不到宿主模块）：通过 `ctx.tools.register` 注册 `bridge_recall` 工具，由模型按需调用；不再监听 `agent/pre-step`，不自动注入上下文。
- 工具参数：`query`（必填自然语言查询）、`agents`（可选覆盖默认 agent 列表）、`limit`（1–10）、`maxSnippetChars`（80–2000）、`redact`（可选）。默认配置：`agents: ["workbuddy", "trae"]`、`limit: 3`、`maxSnippetChars: 240`、`maxQueryChars: 1200`、`maxChars: 1600`、`timeoutMs: 5000`、`redact: false`。
- 工具执行调用 `POST /v2/recall`，把候选片段格式化为带 `[agent] 标题 (sessionId)` 与 snippet 的文本返回；无命中返回“未找到相关的历史会话片段。”；缺 token / HTTP 错误 / 超时 / 网络失败返回简短状态文本，不抛异常。
- Token 解析顺序：插件配置 `token` → 环境变量 `tokenEnv`（默认 `FUNCTION_BRIDGE_TOKEN`）→ `tokenFile`（文件内首尾空白裁掉）。profile `cordis.patch.yml` 中 `id: bridge-recall` 可覆盖默认配置。
- 本地 profile 接线：`package.json` 的 `dependencies` 增加 `"dsh-bridge-recall": "link:E:/function/bridge/repo/dsh-bridge-recall"`，`dsh.profile.bundles` 增加 `"dsh-bridge-recall"`；`node_modules/dsh-bridge-recall` 为指向仓库目录的 junction；`cordis.patch.yml` 追加 `bridge-recall` 配置（当前 `tokenFile: E:/function/bridge/tmp/bridge-root/token.txt`）。DSH 需重启/重载 profile 后生效。
- 验证：`dsh-bridge-recall/test.mjs` 用 DSH 自带 Node 运行通过（token 解析、请求体/响应格式、HTTP/网络/缺 token 状态、工具注册且无 pre-step hook、参数覆盖、空 query）；真实 bridge 联调 `requestRecall` 成功返回 WorkBuddy/Trae 片段并生成工具结果文本。


### 2027-01-01 修复：召回查询质量、相关性门槛、自召回与字段契约

- **DSH 合成消息不再当用户查询**：`read_driver.compact_event` 保留 `data.source.kind`（`sourceKind`）；`recall._event_role` 排除 `sourceKind != user` 的 user-role 事件（runtime-context、time-context、skill-catalog、compact-checkpoint、model-selection、plugin:* 等），`clean_recall_text` 同时按旧日志前缀/协议 wrapper 标签兜底（`Current runtime context`、`Time sampled…`、`<user_query>`、`⏵` 等）。25 个 DSH session-tail 的探针从 injection 10 + ok 14 + short 1 → ok 24 + short 1。
- **最新 user 只在真正有信息时独占**：`build_recall_query` 对 path/URL-only、短确认语不再只取它，回退到近期 user/assistant/summary 上下文；Trae `type=summary` 的 intent/outcome/actions/learnings 也参与查询构造并在 `_matched_event_snippets` 中可用 `summary` 事件 id 作为 `eventSeq`（17/17 summary session-tail 不再为空）。
- **相关性与置信度门槛**：`retrieval.rank_documents` 输出 `matchedTokens`/`informativeMatchedTokens`/`queryTokenCount`；FTS 分支用 `search_index.token_document_frequency` 计算全局 DF（避免候选池内 DF 偏差）。`recall._relevance_confidence` 过滤 low 证据（单 token 必须 informative；多 token 至少 2 个命中；有 informative 时按覆盖率给 high/medium，**无 informative 但 coverage≥0.999 且 matched≥2 时降级为 medium 兜底**，避免语料增长后主题词全部越过 35% DF 线而再次被整体抑制）。泛词 `好的`/`继续`/`依据` 命中停用 token → `low_signal_query` 或降为单 token；`memory 依据`/`量子纠缠 光合作用`（排除当前会话）→ `low_confidence`，返回 0 条。候选带 `confidence`/`matchedTokens`/`queryTokenCount`/`tokenCoverage`。
- **text 截断与空输入**：`/v2/recall` 的 text 分支也按 `maxQueryChars` 截断并加 `query_truncated` warning；`text:""` 改为 200 + `empty_query`。`build_recall_query` 优先最新 user 独占时只以该消息自身是否被裁剪决定 `truncated`；未采用的早期长 assistant 消息被裁剪不再误报 `query_truncated`。
- **自召回与默认源**：`/v2/recall` 对 text/messages 支持 `excludeSession`/`excludeSessionId`；DSH 插件从 `exec.agent.id` 取当前 session 以 `excludeSession:{agent:'dsh',sessionId}` 发送。插件默认 `agents` 改为 `[dsh, workbuddy, trae]`，live `cordis.patch.yml` 同步。
- **字段与安全**：`/v2/sessions` 每条记录加 `sessionId` 别名（=canonicalSessionId）；搜索结果/召回候选加 `updatedAt`；`/v2/recall` 返回 `coverage`（records/searchableSessions/withoutBody/unreadable）与 `suppressedLowConfidence`。session 错误区分 `invalid_sessionId`（`reason=malformed|wrong_agent`，附 actualAgent）和 404 `session_not_found`。`/v2/recall`/`/v2/search` 与插件 `redact` 默认改为 true（仅显式 false 且 full token 可关闭）。
- **插件输出**：`formatCandidates` 显示 `eventSeq`/role、`updatedAt`、`confidence`、`rankScore`，snippet 逐条标注且截断带 `…`/`[truncated]`；`formatToolResult` 显式输出 warnings、searchDegraded、databaseStale、redacted 与 coverage；工具描述补上“何时调用/不调用”的规则，query 参数说明要求具体实体。
- **空 DSH 草稿修复（同日之前）**：`enumerate_dsh` 跳过 `sessionListMetadata.blank=true` 的 projection；重入库后 dsh 75→25（unreadable 49→0），总记录 149→100，searchable cache 85/100。
- 测试：Python 213 项、插件 `test.mjs` 通过；真实库+临时端口 8798 的 HTTP 探针覆盖低信号、长短 query、自排除、summary 候选、默认脱敏、错误粒度与 `/v2/sessions` 别名。
- **复核后修正**：全局 DF 的 informative 阈值由 25% 调为 35%（`bridge recall plugin` 等三个词都较常见但主题凝聚的查询不再被整体抑制；`memory 依据`/`量子纠缠 光合作用` 仍 low_confidence）；text 截断改为 `clip_query_text` 边界截断（不再切出 `br`/`pl` 半 token）；空查询的 `coverage.searchableSessions` 从搜索索引行数补齐，不再返回 null；`suppressedCandidates` 返回最多 10 条被过滤候选的元数据（agent/title/sessionId/score/matchedTokens），不再只给计数。
- **session-tail 尾读优化（联测发现）**：`read_session_log(..., tail=True)` 一次加载/构建 frame index 后直接取最后 `limit` 条匹配事件；`/v2/recall` 的 DSH session-tail 不再先 summary 再 offset 读两次（活跃会话持续增长时会被迫重建两次索引）。frame index 构建按日志路径加锁，同路径并发读不会各自全量解压；实测 4 个 dsh-tail 并发约 4.1s，14 路混合并发（含 2 个 dsh-tail）最慢约 4.0s，低于插件 8000ms 预算；当前 6.4MB/8800+ 事件会话单次尾读约 3.3–5.7s。
- **全局审查后收尾**：`/v2/recall` 通过 spawn 进程池（默认 min(8, CPU)，`FUNCTION_BRIDGE_NO_RECALL_POOL=1` 可关闭；启动时后台预热，worker initializer 复用 DB/index 并按 meta/manifest mtime+size 失效，同时预加载按文件 mtime+size 失效的 session body 缓存，约 32 MB/worker）做真并发。探针中 8 并发由最初 7.7–7.8s → 无预热复用前约 1.5–1.8s → 现约 0.94s，单路约 0.54s；冷启动预热约 0.9s。`search_bodies` 的 legacy terms 去重，长重复 query 由约 4.05s 降到约 0.86s；`search_bodies` 的 legacy terms 去重，长重复 query 由约 4.05s 降到约 0.86s；FTS 索引 version=2 收录单个 CJK 字，单字查询 `桥` 走 `sqlite-fts5`（约 0.73s）而非 json-scan；`build_recall_query` 的 messages/session-tail 首尾截断也改边界裁剪；仅命中 tool/system 文本、无 user/assistant/summary 定位器的候选 `confidence` 降为 medium 并返回 `locatorKind=snippet`（有定位为 event）；插件默认 `timeoutMs` 改 8000 并在失败时回显 HTTP 状态/网络原因，候选头输出 `fidelity`。
