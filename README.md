# Function

跨 Agent 命令交换的最小本地桥接实现。

本仓库按 DeepSeek Harness 的评审结论设计：

```text
localhost HTTP（主通道）
  → inbox journal（at-least-once）
  → 202 accepted
  → 处理
  → 终态 ack
  → audit.jsonl
```

## 范围

当前版本是一个安全的 v1 骨架：

- 只监听 `127.0.0.1`；
- 所有请求需要 bearer token；
- 会话索引来自后台持久化数据（会话目录 + `~/.dsh/storages/session_projcache/sessions/<id>.json` 投影行），**不使用 TUI 屏幕作为检索源**；
- 支持会话扫描、模糊解析、状态查询、文本查询，以及 `read`（只读、有界的会话日志事件读取）；
- `prompt` 以 `draft` / `queue` 模式写入本地队列文件；
- `submit` 模式通过 dsh-tui 自带 inject channel 投递到**已绑定**会话的
  输入框（无需修改 dsh-tui）；停放会话先入队，绑定后由 drain 补投；
- `delete_session` 目前只支持 `dryRun`，真实 trash / purge 全部拒绝；
- 所有请求写入 inbox/outbox/audit，可按幂等键查询终态。

> 2026-12-09 更新：屏幕模糊搜索实测不可行（滚动尾部，历史召回 1/10），
> `/resolve` 已改为后台多字段加权索引。第二轮优化后，标题改从 DSH
> sessions 投影行读取（真实 DSH 会话目录里并没有 `meta.json`），并支持
> 中文省略词与英文错字召回。
> 18:30 追加：通过 Orca 交付的 submit driver 已落地，绑定会话可真投递。
> 12-13 更正：会话数据全局共享、不带 profile 标签，「桌面版会话」与
> 「绑定会话」是两个正交维度；`submit` 只取决于此刻是否被 dsh-tui 绑定。
> 详见 [会话归档](docs/session-archive-2026-12-09.md)、
> [submit driver 说明](docs/submit-driver.md) 与
> [read action / 概念更正](docs/read-action.md)。

这不是完整 dsh-tui 插件，也不会直接修改 Orca 安装目录。

## 启动

```bash
export FUNCTION_BRIDGE_TOKEN='replace-with-random-token'
python -m function_bridge.server --port 8765
```

Windows PowerShell：

```powershell
$env:FUNCTION_BRIDGE_TOKEN='replace-with-random-token'
python -m function_bridge.server --port 8765
```

可选参数：

```text
--root                  bridge 数据目录，默认 ~/.function-bridge
--dsh-home              DSH 主目录，默认 ~/.dsh
--host                  默认 127.0.0.1
--port                  默认 8765
--allow-agents          启用跨 agent 索引与本地数据库（缺省仅 DSH，v1 行为不变）
--database              文件夹数据库根目录，默认 <bridge>/database
--ingest-min-interval   agent 启动触发入库的防抖秒数，默认 60
--ingest-tick           启动信号轮询间隔，默认 5
--cache-max-events      超过该事件数则不缓存正文，默认 2000
--dsh-cache-max-events  DSH 搜索缓存每会话最大文本事件数，默认 8000
--stale-after-hours     库过期提示阈值（小时），默认 6
--log-max-mb            append-only 日志轮转阈值（MB），默认 5（保留 .1/.2）
--no-launch-watch       关闭 agent 启动监听
--launch-rearm-grace    watcher 被访问唤醒后的观察窗口秒数，默认 30
--exit-ingest-timeout   SIGINT/SIGTERM 退出收尾的总预算秒数，默认 5；0 关闭
--ingest-now            只跑一次入库后退出（不启服务、不需 token）
--trae-cloud-import     入库前同步 Trae CN 云端会话到 <database>/trae/cloud
--workbuddy-cloud-import 入库前同步 WorkBuddy 云端会话到 <database>/workbuddy/cloud
DSH_TUI_INJECT_DIR      覆盖 inject/servers.json 所在目录，默认 ~/.dsh-tui/inject
FUNCTION_BRIDGE_DATABASE        同 --database
FUNCTION_BRIDGE_AGENT_PROCESSES 覆盖 agent 进程名提示，格式 "agent=name,name;..."
FUNCTION_BRIDGE_TRAE_CLOUD      设为 1/true/yes 时同 --trae-cloud-import
FUNCTION_BRIDGE_TRAE_STORAGE    覆盖 Trae CN storage.json 路径
FUNCTION_BRIDGE_WORKBUDDY_CLOUD 设为 1/true/yes 时同 --workbuddy-cloud-import
FUNCTION_BRIDGE_WORKBUDDY_HOME  覆盖 WorkBuddy 主目录，默认 ~/.workbuddy
FUNCTION_BRIDGE_WORKBUDDY_EXE   覆盖 WorkBuddy-app.exe 路径（默认自动发现运行进程/注册表）
FUNCTION_BRIDGE_ORCA_DB         覆盖 Orca agent-session-domain.db 路径
FUNCTION_BRIDGE_AGENT_TOKENS    per-agent 只读 token，格式 "trae=tokenA,orca=tokenB"
```

本地数据库按 agent 分类建文件夹，访问时优先读库、miss 时回写，批量更新在任何 agent 启动时触发；agent 退出时做最后一次收尾入库并结束更新线程；bridge 自身收到 SIGINT/SIGTERM 时做一次有界收尾入库。详见[本地数据库](docs/local-database.md)。

### 运行方式：按需启动、退出即收尾（不设后台常驻）

**不会安装任何后台常驻服务**（不写 Run 键、不建计划任务、不注册 Windows 服务）。需要时启动，用完退出；完整规则见[按需启停规则](docs/on-demand-ops.md)。

| 场景 | 命令 | 行为 |
|---|---|---|
| 前台启动服务 | `run-bridge.cmd`（等价于上面的 `python -m ...`） | 监听 127.0.0.1:8765；`Ctrl+C` 或 `stop-bridge.cmd` 时有界收尾入库后退出 |
| 只刷新一次库 | `ingest-now.cmd` | `--ingest-now --trae-cloud-import`：约 1–2 秒灌完即退出，不起服务、不需要 token |
| 让运行中的服务退出 | `stop-bridge.cmd` | 调 `POST /v2/shutdown`（需 full token）→ 收尾入库后退出 |

**过期提示**：`/health` 只返回全局 `database.enabled` / `database.stale`；详细新鲜度（`lastIngestAt`、`staleHint`、索引体积）在已鉴权的 `/v2/database/status`。`/v2/search` 和 cross-agent `read` 带 `databaseStale` / `staleHint`；`client health` 与 `client db-status` 在库超过 `--stale-after-hours`（默认 6h）未刷新时向 stderr 打 WARNING。看到提示按需跑 `ingest-now.cmd` 或 `client ingest`，不引入后台轮询。

**建库内容**：DB 现在缓存 NDJSON agents 的正文、**DSH 的文本事件**（仅用于全文检索，`kind=dsh-text-events`，读仍走 v1 `read_driver`）、以及 **Orca 元数据**（`agent-session-domain.db` 只读；Orca 消息正文由 provider 持有，未暴露，故 fidelity=metadata）。

**读取与检索**：`read` 响应带 `snapshotId`、`cacheVersion` 与 `nextCursor`（绑定快照身份；`head`/`tail` 分页可用 `cursor` 续读，快照变化时返回 `cursor_stale` 警告并重新从起点读）。DSH zstd 日志使用 `<bridge>/dsh-frame-cache` 中的派生帧索引（按路径/大小/mtime 失效；summary 不解压，事件窗口只解压所需帧；索引不含正文）。`/v2/search` 使用多通道 RRF 排序与派生 FTS5 索引（`searchBackend=sqlite-fts5|json-scan`，旧 `terms`/`matches`/`score` 语义不变），离线评测用 `python scripts/eval_search.py --mode both`，FTS5 体积/延迟对比用 `python scripts/fts5_spike.py`。

**自动召回**：`POST /v2/recall` 接受 `sessionId`（读取当前会话尾部）、`messages` 或 `text`，三者都支持用 `excludeSession`/`excludeSessionId` 排除当前会话（session-tail 自动排除）。查询只取真实 user（剔除 `source.kind != user` 的运行时/时间/技能/摘要等合成消息，旧日志按前缀与协议标签兜底）、assistant 与 Trae summary 文本；最新 user 仅在非路径/URL 且≥20 字时独占，否则合并近期会话尾部；三个入口都受 `maxQueryChars` 截断，且仅当最终 query 确实被截断时才返回 `query_truncated`（未采用的长消息裁剪不会误报）。候选带 `updatedAt`、`confidence`、`matchedTokens`、`queryTokenCount`、`tokenCoverage` 与命中片段（summary 事件用其 id 作 `eventSeq`，role=summary）；低信号与低置信候选会被过滤，`warnings` 可含 `empty_query`/`low_signal_query`/`low_confidence`/`query_truncated`，并返回 `coverage`、`suppressedLowConfidence`。`redact` 默认 true（仅显式 `redact:false` 且 full token 可关闭）。空 `text:""` 返回 200 + `empty_query`；session 错误区分 `invalid_sessionId`（`reason=malformed|wrong_agent`）与 404 `session_not_found`。审计只记查询长度与 HMAC，不落原始对话文本；只读、不改会话或缓存，不调用 LLM。

**DSH 能力插件**：`dsh-bridge-recall/` 是 DSH host 插件，注册模型可按需调用的 `bridge_recall` 工具（参数 `query` 必填，可选 `agents`、`limit`、`maxSnippetChars`、`redact`）。模型在需要历史上下文时自行调用，插件请求 `/v2/recall`（默认 `agents: [dsh, workbuddy, trae]`、`limit: 3`、`timeoutMs: 8000`、`redact: true`），并把执行上下文里的当前 DSH session 作为 `excludeSession` 发送，避免自召回；工具结果带 `eventSeq`/role、`updatedAt`、置信度、截断标记与 warning/stale/coverage 提示，截断不会在行中间硬切无提示。不自动注入上下文，不阻塞对话。bridge 未启动、超时或缺少 token 时返回简短状态文本。配置在 DSH profile `cordis.patch.yml` 的 `bridge-recall` 条目（token 可用 `tokenEnv` 或 `tokenFile`）。

## 客户端示例

健康检查：

```bash
python -m function_bridge.client health
```

全文检索（按消息/摘要正文；只搜已缓存正文的会话，未缓存数量见 `sessionsWithoutBody`）：

```bash
python -m function_bridge.client search "dsh-model bridge" --limit 10
python -m function_bridge.client search "bridge" --agent dsh --limit 5 --redact
```

库新鲜度 / 手动刷新 / 优雅退出（均需对应 token）：

```bash
python -m function_bridge.client db-status
python -m function_bridge.client ingest
python -m function_bridge.client shutdown
```

列出会话：

```bash
python -m function_bridge.client sessions
```

解析会话名（`resolve` / `query` 支持 `--limit`）：

```bash
python -m function_bridge.client resolve "会话删除" --limit 5
python -m function_bridge.client resolve "下载" --workspace function --limit 5
```

查询状态、文本查询、放入队列、删除预览（`--wait` 只用于 `/request` 类命令）：

```bash
python -m function_bridge.client status <session-id> --wait
python -m function_bridge.client query "下载" --limit 5 --wait
python -m function_bridge.client prompt <session-id> "下载 xxx 到 yyy" --mode draft --wait
python -m function_bridge.client delete-dry-run <session-id> --wait
python -m function_bridge.client read <session-id> --limit 50 --wait
python -m function_bridge.client read <session-id> --scope summary --wait
python -m function_bridge.client read <session-id> --include-trash --limit 20 --wait
```

## 端点

```text
GET  /health
GET  /sessions
GET  /ack?id=<request-id>
GET  /v2/sessions?agent=&workspace=&query=&limit=
GET  /v2/database/status
POST /v2/search
POST /v2/shutdown
POST /resolve
POST /request
POST /v2/database/ingest
```

## 鉴权与脱敏

- `FUNCTION_BRIDGE_TOKEN`：full token；唯一可 prompt/submit/ingest/shutdown 的凭证。
- `FUNCTION_BRIDGE_READONLY_TOKEN`：只读 allowlist 内全部 agent（read/query/status/search）。
- `FUNCTION_BRIDGE_AGENT_TOKENS`：`agent=token,agent=token`，每个 token **只读指定一个 agent**；访问其它 agent 返回 403 `agent_not_allowed`，`/v2/sessions`、`/v2/database/status` 也只展示该 agent。
- `--allow-agents ...`：最外层 allowlist（缺省仅 DSH 且不建索引）。
- **脱敏**：非 full token 调用 `read` / `search` 时默认对正文保守脱敏（Bearer、`sk-`、`ghp_`、`github_pat_`、`xox*`、`api_key=`/`password:`，含 JSON 形式 `"password": "..."`）；full token 可显式传 `redact: true`。响应带 `redacted`（替换次数），read 另带 warning `redacted`。审计不记正文；`search` 审计只记 `queryLength` 与带密钥的 `queryHmac`，不落原始查询。`/health` 仅返回全局 `database.stale`，详细统计走已鉴权的 `/v2/database/status`。

`/resolve` 请求体：

```json
{"query":"下载","workspace":null,"limit":10}
```

响应关键字段：

```text
query, candidates[], ambiguous, count, returned, topGap,
minScore, source, reason
candidates[]: sessionId, slug, slugDecoded, workspace, cwd,
              title, titleSource, displayTitle, score,
              matchReason, scoreBreakdown
```

`reason` 取值：`empty_query` / `session_id_exact` / `weighted_fields`。
只有 `session_id_exact` 返回单一候选，可用于自动投递；其余为候选列表，
必须由调用方人工选定后再发。

`/request` 使用统一信封：

```json
{
  "version": 1,
  "id": "req-...",
  "ts": "...Z",
  "from": {"agent": "workbuddy"},
  "auth": {"token": "..."},
  "target": {
    "kind": "session",
    "sessionId": "...",
    "workspaceSlug": "...",
    "expectedTitle": "..."
  },
  "action": {
    "type": "prompt",
    "text": "下载 xxx 到 yyy",
    "mode": "draft"
  },
  "policy": {
    "dryRun": false,
    "requireConfirm": false,
    "ttlMs": 30000,
    "idempotencyKey": "req-..."
  },
  "reply": {"mode": "sync"}
}
```

支持的 action：

```json
{"type":"prompt","text":"...","mode":"draft|queue|submit","waitForIdle":true}
{"type":"prompt","text":"...","mode":"submit","confirm":{"humanApproved":true}}
{"type":"delete_session","sessionId":"...","intent":"trash","dryRun":true}
{"type":"query","query":{"text":"...","scope":"workspace|all","limit":10}}
{"type":"status","sessionId":"...","fields":["state","workspace","title"]}
{"type":"read","scope":"messages|events|summary","limit":50,"offset":0,"maxBytes":262144,"types":["user/message"],"includeReasoning":false,"includeTrash":false}
```

### `read`：只读会话日志

`read` 是 `submit driver` 的反方向，由 `function_bridge/read_driver.py` 实现：

- 按 `sessionId` **精确**定位日志，绝不按 cwd/title 猜；
- `session.v4.jsonl.zstd` 是**多帧拼接 zstd**，`decompress()` 只出第一帧，
  必须用 `stream_reader()` 流式解压（依赖可选的 `zstandard`）；
- `scope=messages`（默认）只回 `user/message` + `assistant/message`，
  从 `data.content[]` / `data.message.content[]` 提取 `text`，默认过滤 reasoning；
  `scope=events` 回所有事件类型，`scope=summary` 只回计数/直方图/时间范围；
- 有界返回：`limit` 1–500、`maxBytes` 上限 2 MiB、解压上限 128 MiB，
  `hasMore` / `truncatedBy` / `offset` 用于翻页；审计行只记 id 与计数，**不记正文**；
- `includeTrash=true` 可读取 `~/.dsh/trash/<id>-<ts>/` 下已删除会话
  （它们不在 `/sessions` 索引里）。

实测（2026-12-13，真实 `~/.dsh`）：「插件」会话 6.35 MB 压缩日志 →
21.7 MB 文本 / 6767 事件 / 1015 条消息 / 46 turns；29 份活跃+回收站日志
全部解压成功。

## 后台模糊搜索（v2）

真实 DSH 布局里，会话目录只有 `session.v4.jsonl.zstd`，**没有 `meta.json`**。
标题改从 sessions 投影行读取，并按优先级回退：

```text
L1  <dsh-home>/storages/session_projcache/sessions/<sessionId>.json
      → record.rows.title.val
L2  同一文件的 record.rows.titleInput.val.first.text（截断 60 字）
L3  会话目录内的 meta.json / manifest.json 等（兼容旧 fixture，仅作缓存）
L4  解压 session.v4.jsonl.zstd 找 title 事件（需安装 zstandard，可选）
L5  title=null + displayTitle=untitled-<id前8>
```

`record.identity.cwd` 作为真实 `workspace`（优于从 slug 猜测）；slug 里的
`~<hex4>` 中文转义会解码成 `slugDecoded`（如 `~65B0~5EFA…` → `新建文件夹`）
并一并参与检索。返回值带 `titleSource`，审计里也记录 `topTitleSource`。

打分为**单字段独立**的五层证据，全部限制在单个字段内，禁止跨字段拼接：

```text
1 精确/字面子串        0.78 .. 1.00
2 token 覆盖           0.53 .. 0.65
3 英文错字 token       至 EVIDENCE_MAX=0.72
4 中文字符覆盖         至 0.72（≥3 个 CJK 字、单字段覆盖率 ≥0.85，
                       支持「删除咨询」→「会话删除机制咨询」这类省略词）
5 纯 SequenceMatcher   封顶 0.54，低于 MIN_SCORE，不能凭空造候选
```

字段权重 `sessionId 1.00 / title 0.95 / slugDecoded 0.82 / slug 0.80 /
workspace 0.70`。真实 `~/.dsh` 上可索引标题从 **0 个提升到 21 个**（共 25 个会话），
内容类查询由 0 命中变为命中；噪声查询仍全部拒绝。
`expectedTitle` 现在做真实校验，不匹配返回 `conflict`。

## 安全边界

允许自动：

- `query`
- `status`
- `read`（只读、有界；`includeTrash` 只扩大可搜索范围，不改动任何会话文件）
- 已存在会话的 `prompt` draft/queue
- `delete_session` dryRun
- 已绑定会话的 `prompt` submit（写入 dsh-tui inject channel；
  `policy.requireConfirm=true` 时需 `action.confirm.humanApproved=true`）

拒绝或需要人工确认：

- 停放/无 endpoint 会话的 `submit`（入队，不自动切换用户会话）；
- 新建会话；
- 真删会话；
- purge；
- 修改权限/模型；
- 跨 profile；
- 批量广播；
- 当前会话或活跃 writer 会话。

## 端到端测试（不依赖 Orca）

`tests/e2e_communication.py` 会启动一个真实的 bridge server 子进程，
只通过 `127.0.0.1` HTTP 驱动 `function_bridge.client`，全程不调用 `orca`：

```bash
python tests/e2e_communication.py
```

覆盖 health、会话索引、resolve 打分与审计、消息写入 queue 并读回、
两段式 ack、`--wait`、submit/真删被拒、鉴权、幂等重放、服务重启后
journal 重放、审计完整性，共 19 项检查。

E2E 使用专用测试会话，因此 `submit` 仍走「无 endpoint → 拒绝」分支以保持 v1
契约；真投递由 `tests/test_submit_driver.py` 与
[submit driver 说明](docs/submit-driver.md) 覆盖。真实环境是否存在可投递
endpoint 看 `GET /health` 的 `submitDriver.endpoints`。

## 数据目录

bridge 运行数据，默认：

```text
~/.function-bridge/
  inbox/<request-id>.json
  outbox/<request-id>.json
  queue/<session-id>.jsonl
  audit.jsonl
```

本地数据库（bridge 容器下，不进 git），默认 `E:/function/bridge/database`：

```text
database/
  manifest.json
  ingest-log.jsonl
  <agent>/meta.json
  <agent>/sessions/<canonicalId>.json
```

## 文档

- [按需启停规则（无后台常驻）](docs/on-demand-ops.md)
- [Orca 正确沟通方式](docs/orca-communication.md)
- [跨 Agent 交换设计结论](docs/cross-agent-design.md)
- [2026-12-09 会话归档（仅限此次搭建）](docs/session-archive-2026-12-09.md)
- [submit driver：把 prompt 送进 dsh-tui](docs/submit-driver.md)
- [read action 的设计取舍](docs/read-action.md)
- [跨 Agent 会话记录统一访问（P0）](docs/cross-agent-access.md)
- [本地数据库：分类文件夹与启动触发入库](docs/local-database.md)
