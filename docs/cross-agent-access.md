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
  -> SessionIndex：内存索引；持久化改为 <bridge>/database/<agent>/meta.json
  -> 本地数据库：按 agent 分类的文件夹 + 归一化正文缓存
       · 访问优先走库，miss 时读源并立即回写（访问时可以更新）
       · 批量新增只在「任意 agent 启动时」触发（替代空闲时段）
       · agent 退出时最后一次收尾入库并结束更新线程，访问可唤醒
  -> Bridge：/v2/sessions、/resolve(agent)、/request(read, agent)、/v2/database/*
```

数据库细节见 [本地数据库](local-database.md)。原来单个 `session-index.json` 快照在首次入库时可无损迁移。

关键契约：

- **身份**：主键 `(agent, canonicalId)`；`aliases` 覆盖 DSH 的 `session-<uuid>`/裸 uuid 两种拼写；标题永不作键。
- **fidelity**：`full | turn-summary | metadata | none`，**按会话**计算；配 `supportedScopes` 能力矩阵。不支持的 scope 返回 `unsupported_scope` + `supportedScopes`，**绝不静默降级**。
- **会话 ≠ 单文件**：`primaryLocation` + `parts[]`（TRAE 日快照、WB 子代理、DSH trash）。
- **增量**：`(size, mtime_ns, ctime_ns, path)` 四元组 + `prefix_hash` 防 touch 不变；消失的会话留 tombstone；0 字节/无日志标 `unreadable`。
- **索引只存元数据**：adapter 暴露 `enumerate()`，索引只消费/落盘/失效，不二次解析格式。
- **扫描期禁止解压 DSH 日志**：标题走 projection（避免每次解压 8MB）。
- **分类是目录级的**：`database/<agent>/` 一一对应 `agents[]` 与 `agent=` 参数。
- **库命中是纯读**：不 stat/不读源文件；不完整正文绝不入缓存，避免静默降级。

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
- `FUNCTION_BRIDGE_AGENT_TOKENS`（2026-12-18）：`agent=token,agent=token`，每把 token 只读唯一一个 agent；对其它 agent 的 read/search/resolve/sessions 均返回 403 `agent_not_allowed`，作用域内响应字段也按该 agent 过滤。token 比较用 `hmac.compare_digest`。
- **脱敏**（2026-12-18）：非 full token 的 read/search 默认脱敏（Bearer、`sk-`、`ghp_`、`github_pat_`、`xox*`、`api_key=`/`password:` 等），full token 可传 `redact: true`；响应 `redacted` 为替换次数，read 额外加 `warnings: ["redacted"]`。见 `function_bridge/redact.py`。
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
- 后续本地数据库上线：68 条按 agent 分类落盘、21 个正文缓存；库命中 / 访问时回写 / 启动触发入库 / 退出收尾并停 watcher 均实测通过；单测增至 91/91。

## 未做 / 下一步

- **Orca adapter（2026-12-18 已实现，metadata-only）**：`enumerate_orca` 只读 `%APPDATA%/Orca/agent-session-domain.db`（`mode=ro`）的 `agent_session_records`，取标题（conversationName）、workspace（location.workspaceId 去掉前缀）、时间、provider；消息正文由 provider（Claude/CodeBuddy）持有，未暴露，因此 fidelity=metadata。本机已可索引 12 条 Orca 会话。
- **TRAE 正文**：本地只有逐日摘要，无逐条消息；`summary-only` 是能力上界，除非找到导出接口。
- **声明式 profile 的更多 agent**：NDJSON + 字段映射的表已就位，加新 agent 优先加 profile 而非新模块。
- **真实调用模式**：持久增量索引已按需求落地（分类文件夹数据库 + 访问优先 + agent 启动触发），继续观察谁在查、按什么查、查多深，以调整 `cacheMaxEvents` 与防抖间隔。
- **DSH 文本缓存（2026-12-18）**：读仍由 v1 `read_driver`；为全文检索单独缓存文本事件（`kind=dsh-text-events`，默认每会话 8000 条、解压上限 64MB）。
- **全文检索（2026-12-18）**：`POST /v2/search`（`{"query":"...","agent":"dsh"|"agents":[...],"limit":20,"redact":true}`）+ `client search`；扫描已缓存正文（消息文本、Trae summary 字段、DSH 文本事件），多词 AND、标题/workspace 加权、返回 snippets 与 `sessionsWithoutBody`。未缓存会话不会被当作「无匹配」隐瞒。
