# 跨 Agent 会话记录统一访问（P0）

状态：**P0 已实现**（2026-12-17）。范围：DSH / WorkBuddy / CodeBuddy / Orca / TRAE 五类；能力：索引 + 按需只读正文；形态：扩展现有 bridge；鉴权：统一 token（加可选只读 token 与 per-agent allowlist）。

## 设计来源

方案先由 WorkBuddy 起草，投递到 DSH 的「新会话」`54f586e0-0f25-44d4-b3c4-856c827a8f82` 做独立核查。对面 agent 实测本机五类存储，纠正了起草方案的 8 处事实偏差，并给出 P0 收敛清单。完整讨论回复存于 `tools/_discussion_reply.txt`（在配套工具目录，不随本仓库分发）。

### 起草方案被纠正的 8 处偏差（保留作为设计约束）

| # | 起草说法 | 实测 | 对设计的影响 |
|---|---|---|---|
| 1 | DSH 21 份 zstd、read_driver 完整支持 | 活跃 23 + trash 16；44 投影中 **21 条无日志** | DSH 自身就是 metadata-only 混合体，`fidelity` 必须按会话算 |
| 2 | WorkBuddy 17 份 jsonl | 父会话 14 + `subagents/agent-*.jsonl` 3 | 子代理是 part 不是独立会话 |
| 3 | jsonl「解析首末行提元数据」 | 14 份中 6 份首行非 `session-meta`（是 message/meta） | 必须扫描头部若干行挑信息最全的 seed |
| 4 | CodeBuddy `projects/` + `sessions/` 两种布局 | `projects` 3 个（2 个 0 字节），`sessions/` 空 | 0 字节文件 = metadata + unreadable |
| 5 | TRAE 12 份 session_memory | 12 文件仅 **7 唯一会话**（逐日快照递增） | 按文件建索引虚增 ~70%，`messageCount` 不能填摘要行数 |
| 6 | Orca 在 `~/.orca`/IndexedDB | 真实根 `%APPDATA%\Orca`；`~/.orca` 只有 agent-hooks | 定位点写偏了 |
| 7 | — | **`%APPDATA%\Orca\ai-vault\session-search.sqlite` 已是成熟跨 agent 索引** | 当参照，**不当后端**（避免吃它 `schema_version=8` 耦合） |
| 8 | — | WB/CB jsonl 同 schema 族；同一 workspace 被两 agent 打开 | 同名冲突的真实来源 |

## 架构

```
各 agent 事实源（只读，从不改写）
  -> adapter 层：声明式 NDJSON profile（WB/CB/TRAE）+ 定制 DSH adapter
  -> SessionIndex：内存索引 + 原子 JSON 快照（非 SQLite，68 条 < 100KB）
  -> Bridge：/v2/sessions、/resolve(agent)、/request(read, agent)
```

关键契约：

- **身份**：主键 `(agent, canonicalId)`；`aliases` 覆盖 DSH 的 `session-<uuid>`/裸 uuid 两种拼写；标题永不作键。
- **fidelity**：`full | turn-summary | metadata | none`，**按会话**计算；配 `supportedScopes` 能力矩阵。不支持的 scope 返回 `unsupported_scope` + `supportedScopes`，**绝不静默降级**。
- **会话 ≠ 单文件**：`primaryLocation` + `parts[]`（TRAE 日快照、WB 子代理、DSH trash）。
- **增量**：`(size, mtime_ns, ctime_ns, path)` 四元组 + `prefix_hash` 防 touch 不变；消失的会话留 tombstone；0 字节/无日志标 `unreadable`。
- **索引只存元数据**：adapter 暴露 `enumerate()`，索引只消费/落盘/失效，不二次解析格式。
- **扫描期禁止解压 DSH 日志**：标题走 projection（避免每次解压 8MB）。

## 端点（v1 零改动）

| 端点 | 行为 |
|---|---|
| `GET /sessions` | **完全不变**（v1：DSH 列表） |
| `GET /v2/sessions?agent=&workspace=&query=&limit=` | 跨 agent 元数据查询；响应含 `agents[{agent,sessions,allowed}]`；缺省全 agent |
| `POST /resolve` | 新增可选 `agent` 字段（缺省 dsh 走原逻辑）；非 dsh 走索引，返回 `reason=index_metadata` |
| `POST /request` read/query | action 加可选 `agent`（缺省 dsh）；非 dsh 走 `_read_cross_agent`，跳过 DSH 专用 `_session_rows` |
| read 新增参数 | `order=head|tail`、`maxScanBytes`、`maxScanBytes` 触发 `truncatedBy=scanCap` |
| read 响应新增字段 | `agent`、`canonicalSessionId`、`fidelity`、`bodyAvailable`、`supportedScopes`、`warnings`、`partialLastLine` |

弃用 `agent:标题` 冒号语法（Windows 盘符/标题冒号/既有 `TOKEN_SPLIT` 三分歧），改为结构化 `agent` 字段；字符串前缀只作人工输入糖且永不报错。

## 鉴权

- `FUNCTION_BRIDGE_TOKEN`：主凭证，权限不变。
- `FUNCTION_BRIDGE_READONLY_TOKEN`（可选）：只能 `read/query/status`；`prompt/delete_session` 等写操作返回 403 `readonly_token`。
- `--allow-agents dsh workbuddy ...`：per-agent allowlist，**默认仅 dsh 且不建索引**（不传该参数时 v1 行为逐字节相同）。
- 理由：统一 token 一旦能读五类历史，就从"能投递 prompt"升级为"通读全部 agent 历史"，故 P0 即带上 allowlist 与只读 token 分离。
- 审计 `_audit("read")` 补记 `agent`/`fidelity`；正文从不进审计。

## 实测（本机，2026-12-17）

- 索引：DSH 44（23 full / 21 metadata）+ WorkBuddy 14 + CodeBuddy 3 + TRAE 7 = 68 条；Orca 0（adapter 未实现，符合 P2 范围）。快照 84KB，加载后二次刷新全部 `unchanged`。
- `/resolve {"agent":"trae","query":"bridge"}` → 命中 1 条 `fidelity=turn-summary`。
- 跨 agent read（TRAE）→ 200，`fidelity=turn-summary`、`warnings=[summary_only_no_raw_messages]`、返回归一化的 `summary` 事件（intent/actions/outcome）。
- summary-only 会话请求 `scope=messages` → `unsupported_scope` + `supportedScopes=[summary,metadata]`（不静默降级）。
- 只读 token 写操作 → 403；只读 token read → 成功。
- v1 DSH read → `source=filesystem`、7103 事件、58 turns，形状不变。
- 单测 72/72（v1 56 + session_index 13 + server 3）。

## 未做 / 下一步

- **Orca adapter**（P2）：当前 `enumerate_dsh` 之外的 agent 中 Orca 为 0。参照 `ai-vault/session-search.sqlite` 的 `sessions.agent` + `files.byte_offset/prefix_hash/state/fail_count` 设计，但不直接读它。
- **TRAE 正文**：本地只有逐日摘要，无逐条消息；`summary-only` 是能力上界，除非找到导出接口。
- **声明式 profile 的更多 agent**：NDJSON + 字段映射的表已就位，加新 agent 优先加 profile 而非新模块。
- **真实调用模式**：先观察两周谁在查、按什么查、查多深，再决定是否上持久增量索引（当前 68 条无需）。
