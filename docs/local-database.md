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
    sessions/                正文缓存（DSH 按策略为空）
  workbuddy/  meta.json + sessions/<canonicalId>.json
  codebuddy/  meta.json + sessions/<canonicalId>.json
  trae/       meta.json + sessions/<canonicalId>.json
  orca/       meta.json + sessions/<canonicalId>.json
```

会话身份仍是 `(agent, canonicalId)`；缓存文件名就是 canonical id，标题永不作键。`meta.json` 内容是 `SessionRecord.to_dict()` 的数组，与 `/v2/sessions` 返回的字段完全一致，所以「库里是什么」和「接口给什么」不会有第二套格式。

## 四条写入策略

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

## 写入安全：跨进程锁 + 唯一临时文件

「`ingest()` 是唯一的全量写者」只约束同一进程内的写路径，不排除另一个进程同时写同一个库：`--ingest-now`、第二个 bridge 实例、手动起的入库进程都可能与常驻服务并存。所有落盘因此共用一套写保护：

- **原子替换**：`_atomic_json()` 先写同目录下的唯一临时名 `.<文件名>.<pid>.<tid>.<uuid8>.tmp`，再 `os.replace()` 覆盖目标文件。临时名必须唯一——固定 `.tmp` 在「服务与 `--ingest-now` 同时写 `meta.json`」时会互相截断。
- **跨进程建议锁**：库根下的 `.write.lock`，Windows 用 `msvcrt.locking`、POSIX 用 `fcntl.flock`，非阻塞轮询、默认 10 秒超时，超时抛 `TimeoutError`。
- **持锁范围**：三个写入口 `ingest()`、`update_on_access()`、`refresh_agent()`，覆盖 `meta.json`、`manifest.json` 与 `sessions/*.json`。读路径不取锁：库命中是纯读，`os.replace` 保证读者只会看到完整旧文件或完整新文件，不会读到半截。
- **超时不阻塞请求**：批量入库超时返回 `{"skipped": "write_locked"}`；访问回写超时把会话留在 `pending`，交给下一次入库重试，不返回半截正文。进程内另有 `_writer_busy` 闸门，同一进程不并行两个写者。

## 端点与命令

| 入口 | 行为 |
|---|---|
| `GET /v2/database/status` | 库根、分类计数、缓存文件数、pending、`skipMarkers`、上次入库时间、触发配置、`launchWatch`、`lastExitIngestAt`；只读 token 可访问 |
| `POST /v2/database/ingest` | 手动触发一次全量入库；**需 full token**，只读 token 返回 403 |
| `--ingest-now` | 一次入库后退出；不启 HTTP 服务、不需要 token |
| `--no-launch-watch` | 关掉启动监听，只留访问更新与手动入库 |

新增 CLI 参数：`--database`、`--ingest-min-interval`（默认 60）、`--ingest-tick`（默认 5）、`--launch-rearm-grace`（默认 30）、`--cache-max-events`（默认 2000）；环境变量：`FUNCTION_BRIDGE_DATABASE`、`FUNCTION_BRIDGE_AGENT_PROCESSES`。`--allow-agents` 仍是启用跨 agent 层（含数据库）的总开关，不传时 v1 行为不变。

## 边界

- **DSH 正文不缓存**：zstd 多帧日志属于 v1 `read_driver`，把它当 NDJSON 缓存会静默损坏事件。DSH 仍有分类 `meta.json`，并完整参与 `/v2/sessions`。
- **Orca 0 条**：adapter 仍属 P2 未实现，目录保留为空分类。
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
