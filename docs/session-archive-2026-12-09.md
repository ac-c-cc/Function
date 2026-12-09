# 2026-12-09 会话归档（仅限此次搭建）

> 范围声明：本文只归档 2026-12-09 与 `ac-c-cc/Function` 跨 Agent bridge 搭建
> 直接相关的会话内容。Orca / dsh 环境配置修复仅在其影响本次搭建的范围内记录；
> 其他无关操作、临时报错与中间重试不逐条收录。

## 1. 摘要

| 项目 | 内容 |
| --- | --- |
| 日期 | 2026-12-09 |
| 目标 | 通过 Orca 与 DeepSeek Harness 确认规则，搭建并推送跨 Agent 命令交换最小实现，整理 Orca 沟通方式 |
| 主通道结论 | `localhost HTTP > fs.watch inbox > Named Pipe` |
| 路由结论 | `sessionId` 为唯一投递键；模糊名仅解析候选，不自动发送 |
| 本次追加 | 屏幕模糊搜索实测不可行 → 改为后台多字段加权索引 |
| 仓库 | `https://github.com/ac-c-cc/Function`（本地 `E:\workbuddyW\2026-12-01-15-52-39\Function`） |
| 首建提交 | `36abdf5 Add cross-agent function bridge and Orca communication guide` |
| 当前状态 | bridge v1 可用；`submit` / 真删 / purge 仍未实现，明确拒绝 |

## 2. 时间线

1. **初始讨论**：跨 Agent 快速命令交换，最初建议 Named Pipe 事件通道；约定路由优先级
   `精确 sessionId > 精确 sessionName > 前缀/包含/模糊`，模糊不得直接发送；
   无命中时新建会话须先告知并确认。
2. **第一次 Orca 咨询（删除机制）**：runtime 未就绪、`sc.exe`/`wsl.exe` 被拦截，
   `agent launch` 返回 `agent_session_operation_unknown`；用户截图显示 Orca 已打开后，
   改用 `terminal list` 找到 dsh 终端，用 `terminal send` 成功送达。
3. **reasoning effort 修复**：本地代理模型不支持 `high`，咨询一度失败；修复后咨询成功。
4. **第二次 Orca 咨询（跨 Agent 交换设计）**：拿到通道排序、路由、JSON 信封、
   ack、权限边界、防误删等完整结论。
5. **搭建并推送 Function 仓库**：实现最小 bridge、客户端、测试、两份文档；
   创建公开仓库并推送；同时把 `reasoning: high` 修复推送到 `orca-harness-repo`。
6. **本次：屏幕模糊搜索实测**：读取真实 Orca 终端屏幕，跑 20 条查询，判定不可行。
7. **本次：后台优化**：重写 `/resolve`，补 13 个回归测试，全部通过。
8. **本次：归档**：生成本文并随仓库提交。

## 3. Orca 咨询结论（供后续复用）

### 3.1 会话删除

- `dsh-tui 0.20.2` **没有**内置删除命令，没有 `/delete`；DSH 内核仅有
  workspace / `archiveSession` 归档。
- 30 天回收站来自第三方插件 `@agentmax/dsh-plugin-session-delete@0.7.0`，
  装在 `~/.dsh/profiles/desktop`，**不在 dsh-tui profile**。
- 工具名：`workbench_session_list` / `workbench_session_delete` / `workbench_session_restore`。
- HTTP 端点：`POST /__chameleon/session/delete|restore`、
  `GET /__chameleon/session/list`、`GET /__chameleon/trash/list`。
- 删除把 session log 移入 `~/.dsh/trash/<sessionId>-<timestamp>/` 并写 `manifest.json`，
  `TRASH_RETENTION_DAYS = 30`，启动时 prune。
- 纯 dsh-tui 不支持跨会话删除指令；装插件后可让接收会话调用
  `workbench_session_delete`，但本质是第三方工具，不是内置通道，且当前权限偏松
  （缺当前会话保护、活跃 writer 保护、parent/fork 链保护、跨会话授权、审批）。
- 推荐删除请求信封含：`version / kind / requestId / from / target / intent /
  dryRun / reason / expiresAt / confirm{token, humanApproved}`；默认 `dryRun`，
  `purge` 必须人工确认，`/__chameleon/*` 不得暴露到远程。

### 3.2 跨 Agent 命令交换

- 通道：`localhost HTTP` 主通道（跨语言、鉴权、状态码、与 DSH 端点同构）；
  `fs.watch inbox` 作持久化 journal / 降级；`Named Pipe` 排除（EPERM、无鉴权分帧）。
- 流程：`HTTP 收令 → 落 inbox journal（at-least-once）→ 202 → 异步处理 → 终态 ack`。
- 路由：`sessionId` 唯一投递键；模糊名只用于 `/resolve`；校验
  `sessionId + expectedTitle + workspaceSlug`，不一致 `409`；0 命中走新建；
  多命中/分数接近 `ambiguous: true`；占用或归档会话不投递。
- 新建会话前必须展示：原始查询与 0 命中、工作区绝对路径与 slug、后端/preset/模型/effort、
  权限三元组、首条 prompt 完整预览、前台/后台、发起方与 requestId、创建/取消，
  默认不自动创建。
- 统一信封：`version / id / ts / from / auth / target / action / policy / reply`；
  四类 action：`prompt` / `delete_session` / `query` / `status`。
- ack 两段式（202 + 终态），按 `idempotencyKey` 幂等，审计另落 `bridge-audit.jsonl`。
- 最小改动：host 侧 bridge 插件 + 入口 / 解析投递 / 回执审计三个适配点，不改 React 组件。
- 权限：query/status、空闲会话 prompt、delete dryRun 可自动；真删、改权限/模型、
  跨 workspace、新建会话、批量广播、打断忙碌会话须人工确认；删当前/执行会话、
  活跃 writer、无 token、跨 profile 一律拒绝。
- 防误删：stop/flush 前后各校验一次，查 owner ledger 与 parent/fork 祖先链，
  超时即失败，移入 trash 后复核，跨会话请求只能 `intent:"trash"`。

## 4. 交付物

| 路径 | 说明 |
| --- | --- |
| `function_bridge/server.py` | 127.0.0.1 HTTP 服务、token 鉴权、inbox/outbox journal、两段式 ack、审计 |
| `function_bridge/client.py` | health / sessions / resolve / status / query / prompt / delete-dry-run |
| `tests/test_server.py` | 基础 3 个测试 |
| `tests/test_resolve.py` | 本次新增 13 个后台模糊搜索回归测试 |
| `docs/cross-agent-design.md` | 设计结论（本次补充「后台索引」章节） |
| `docs/orca-communication.md` | Orca 正确沟通方式（本次补充「屏幕检索边界」） |
| `README.md` | 使用说明（本次修正 resolve 示例、补充索引说明） |
| `docs/session-archive-2026-12-09.md` | 本文 |

bridge v1 明确拒绝：`prompt submit`、真实删除、purge、新建会话自动执行、无 token 请求。

## 5. 配置修复（影响本次搭建）

本地代理 `deepseek-v4.1-flash-1017` 不支持 `reasoning: high`，导致咨询请求失败。

- 从 `~/.dsh/profiles/dsh-tui/cordis.patch.yml` **删除** `reasoning: high`，
  备份 `cordis.patch.yml.bak-before-remove-reasoning`；
- 移除 `~/.dsh-tui/effort.json`，备份 `effort.json.bak-after-consult`；
- 同步从 `orca-harness-repo/scripts/install_harness.py` 删除该行；
- `dsh-tui doctor` 验证通过；修复提交 `6070612e` 已推送远端 `main`。

**坑**：`reasoning: false` 不是合法关闭方式，会报
`no adapter registered for provider "local-proxy"`；正确做法是删除该行。

## 6. 本次：屏幕模糊搜索实测

方法：通过 `orca terminal read --screen` 读取咨询终端 `term_07459ba8-...` 的真实屏幕，
归一化（去框线 / 折行合并 / NFKC / 大小写折叠）后，用
「子串 → token 覆盖 → SequenceMatcher」三级匹配跑两组查询。

| 组别 | 查询数 | 命中 | 说明 |
| --- | --- | --- | --- |
| A 当前可见帧 | 10 | **10/10** | `localhost HTTP`、`fs.watch inbox`、`bridge-audit.jsonl` 等全部命中 |
| B 本次会话历史（已滚出屏幕） | 10 | **1/10** | `TRASH_RETENTION_DAYS`、`workbench_session_delete`、`@agentmax`、`30 天回收站` 等全部漏检 |

关键观察：

- 屏幕只有 42 行尾部、归一化后约 2057 字符，是**滚动窗口**，不是索引；
- B 组唯一「命中」是 `session.delete.request`，实际是屏幕上散落
  `session` / `delete` / `request` 三个词被 token 覆盖误判 —— **假阳性**；
- TUI 折行把 `humanApproved` 拆成 `humanAp` + `proved`，精确匹配失效，
  只能靠 0.667 相似度勉强捞回。

**判定：屏幕侧模糊搜索不行，不能作为会话路由的检索源。**
按约定转入后台优化。原始屏幕探针文件保留在工作区根目录
`E:\workbuddyW\2026-12-01-15-52-39\_screen_probe.json`，**未提交**
（含会话内容，已在 `.gitignore` 中排除 `_screen_probe*.json`）。

## 7. 本次：后台优化

重写 `Bridge.resolve()`，索引源改为后台持久化元数据：

- 精确 / 前缀 `sessionId` 唯一命中 → 单独返回 `count=1`、
  `reason=session_id_exact`，是唯一可自动投递的路径；
- 其余按 `sessionId(1.00) / title(0.95) / slug(0.80) / workspace(0.70)`
  **逐字段独立**加权打分，取最佳字段，不跨字段累加；
- `normalize()` 处理 NFKC、全半角、`\`→`/`、TUI 框线与折行；
- 单字段内字面子串或 token 覆盖（>=0.6）才给分，
  **禁止跨字段拼接 token**（修复屏幕假阳性）；
- 纯 SequenceMatcher 相似度封顶 `0.54`，低于 `MIN_SCORE=0.55`，
  只能打破平局，不能凭空造候选（修复噪声捞回）；
- `AMBIGUITY_GAP=0.08`，`topGap` 过小或多个 >=0.90 候选 → `ambiguous: true`；
- `title` 从 `meta.json` / `manifest.json` / `session.json` / `*.meta.json` 读取，
  缺失时为 `null` 但会话仍被索引；
- `limit` 控制返回条数（`returned`）而不影响 `count`；
- `/resolve` 每次写入 `audit.jsonl`（query / count / ambiguous / topScore / reason）；
- `client.py` 的 `resolve` / `query` 增加 `--limit`；
- 回归测试把「屏幕尾部不能检索历史」固化为断言。

## 8. 验证证据

```text
python -m py_compile server.py client.py            → OK
python -m unittest discover -s tests -v             → Ran 16 tests, OK
```

HTTP 冒烟（`/resolve`）：

```text
health                     200
unauth /resolve            401
exact sessionId prefix     200  count=1, score=1.0, session_id_exact
title fuzzy (中文)          200  count=1, title:literal 0.8194
literal Function bridge    200  count=1, title:literal 0.9191
noise TRASH_RETENTION_DAYS 200  count=0        ← 拒绝
fullwidth Ｆｕｎｃｔｉｏｎ        200  count=1        ← NFKC 生效
workspace filter+limit=1   200  count=1, returned 收敛
audit resolve rows         6
```

## 9. 未决与下一步

- `prompt submit` 仍需 dsh-tui delivery driver，才能把文本真正送进输入框；
- 真实删除 / purge 仍禁用，需要先补齐当前会话保护、活跃 writer、
  parent/fork 链与审批；
- 后台 `title` 目前依赖会话目录里的 `meta.json`；若 DSH 实际不写该文件，
  需补一个从 session log 抽取标题的 adapter；
- `expectedTitle` 校验在 `target.kind=session` 分支仍是占位逻辑
  （filesystem 回退拿不到 title 时直接放行），接入真实标题源后应补齐；
- 屏幕探针原始文件未入库，仅在工作区根目录留存。

## 10. 命令速查

```bash
# Orca 咨询
orca status --json
orca terminal list --json
orca terminal read --terminal <handle> --screen --json
orca terminal send --terminal <handle> --text "..." --enter --wait-submit 15 --json
orca terminal wait --terminal <handle> --for tui-idle --timeout-ms 180000 --json

# bridge
export FUNCTION_BRIDGE_TOKEN='...'
python -m function_bridge.server --port 8765
python -m function_bridge.client resolve "会话删除" --limit 5

# 测试
python -m unittest discover -s tests -v
```

斜杠命令（如 `/effort`）在 Git Bash 会被 MSYS 路径转换，须用 PowerShell 发送。

## 11. 追加：Orca 状态任务与不依赖 Orca 的端到端测试（18:00）

### 11.1 通过 Orca 发送「当前状态 + 任务」

向 dsh 会话 `term_07459ba8-ce27-4546-8acd-d74f2f294017` 发送 1576 字节任务，
内容为本归档第 1～9 节的状态摘要，并要求只读、压缩到 30 行内回答三个问题。
Orca 返回 `input_accepted`（`pastedAt`/`enteredAt` 均存在），
`terminal wait --for tui-idle` 满足后读屏拿到完整回复（12s 思考，ctx 144k/1.0M）。

dsh 结论：

1. **submit driver 必须运行在 dsh-tui 进程内**（host 插件）；独立 sidecar
   只能写文件，无法触及输入框。两处投递入口：
   - 后台/停放会话用 `channel.replyToAgent(sessionId, text)`（已有，等价投递 user message）；
   - 当前 `resumeTo` 附着的会话走 Chat 提交函数；若
     `PromptInput.controller.append/setInput` 未导出，最小改动是在 Chat 挂载时
     注册模块级 `registerSubmitTarget(fn)`（约 10 行），由 bridge 调用。
   - 顺序：`resolve → 判 idle/busy → append/setInput(draft) → 同一 tick submit`，
     **禁止模拟按键**（焦点/IME 不可靠）。
   - 端点：扩展 `POST /request`，`action.type=prompt, mode=submit`；
     新增 `GET /submit/:ackId` 或复用 `/ack`；busy 进 queue journal，等 idle 再投。
   - 需要 channel action：`cachedSessions/listSessions`、`replyToAgent`、
     可选 `attachToAgent`、就绪标志（`startup-not-ready` 时拒绝）；
     `newSession` 按现行策略拒绝。
   - ack 增加 `submitted` / `needs_input` 两态，**不要把 accepted 当成功**。
2. **title 来源优先级**（`meta.json` 只能当缓存，不能当唯一源）：
   - 首选 sessions 服务的 header / 投影行（`listSessions` 返回的 title），零解析成本；
   - 次选解压 `session.v4.jsonl.zstd` 帧取最后一条 `session/title` 事件，
     无则取 `titleInput.first` 首条用户输入截断，并记 `titleSource`；
   - 再次是 sqlite 索引（`dsh-session-query-sqlite`）的标题字段；
   - 空标题回退 `untitled-<id前8>`，避免 resolve 空标题失配或误配。
3. **不依赖 Orca 的验收**：单脚本黑盒，读 `bridge.json` → health 200 →
   resolve 唯一命中且 score>=0.55、审计 +1 → prompt draft 可读回 →
   prompt submit 到一次性测试会话得 202 + ack done 且日志 seq 增加 →
   delete dryRun 返 plan 且磁盘不变 → 真删 403 → 错 token 401 →
   未知字段 400 → 同幂等键重放同 ack、不重复执行；韧性要求杀 TUI 重启后
   journal 重放不丢不重、loopback p95 < 2s、审计覆盖每条请求；
   全程只碰专用测试 session。

### 11.2 不依赖 Orca 的端到端沟通测试

新增 `tests/e2e_communication.py`：启动**真实 bridge server 子进程**，
只用 `function_bridge.client` CLI 与 raw urllib 走 `127.0.0.1` HTTP，
脚本内 `ORCA_COMMANDS = 0`，**一次 orca 命令都没有调用**。

```text
py_compile                        OK
unittest discover -s tests -q     16 tests, OK
python tests/e2e_communication.py 19/19 checks passed
```

19 项覆盖：health 200、loopback 1 ms、只列出 2 个专用测试会话、
resolve 唯一命中 score 0.8046 且审计 +1、sessionId 精确路由、
**消息写入 queue 并原样读回（不依赖 Orca 的一次往返）**、
`GET /ack` 终态、client `--wait`、submit 被拒、delete dryRun 不改磁盘、
真删被拒、错 token 401、未知 action 400、幂等重放同 ackId 且不重复处理、
服务重启后 journal 重放、审计覆盖 accepted/resolve/terminal。

发现的真实 bug 并修复：`client.py` 的 `--wait` 放在子命令之后会被 argparse
判为未知参数（README 示例正是这个顺序）。现给每个子解析器注册
`--wait`，用 `default=argparse.SUPPRESS` 避免覆盖根解析器已设的值，
前后位置都可用。

### 11.3 与 dsh 目标验收的差距（v1 设计使然，非测试失败）

| dsh 目标 | v1 现状 |
| --- | --- |
| `prompt submit` → 202 + ack done + 日志 seq 增长 | 明确拒绝 `not_implemented`，需进程内 submit driver |
| 真删 → HTTP 403 | 返回 202 + `failed/needs_human_confirm`，语义拒绝但状态码未对齐 |
| 未知额外字段 → 400 | v1 忽略额外字段，仅未知 `action.type` 返回 400 |
| 杀 TUI 后 journal 重放不丢不重 | 已用 server 重启 + 同幂等键验证；未触碰 TUI 进程 |

**关键边界**：这次跑通的是 bridge 通道层（请求 / journal / ack / 幂等 / 审计 /
鉴权 / 消息往返），文本**还没有真正进入 dsh-tui 输入框**。
按 dsh 结论，这必须在 dsh-tui 进程内实现 submit driver，属于下一阶段。

## 12. 第二轮后台模糊搜索优化（仅限此次搭建）

### 12.1 触发与诊断

承接第 11 节 dsh 给出的 title 来源指导，对后台 `/resolve` 做第二轮尝试。
先探测真实 `~/.dsh`：

- `sessions/<slug>/<sessionId>/` 里**只有** `session.v4.jsonl.zstd`，没有 `meta.json`
  → 第 9 节列为未决的「若 DSH 实际不写 meta.json」被证实为真：v1 的 `title`
  恒为 `null`，模糊检索实际只靠 id/slug/workspace。
- 找到 `~/.dsh/storages/session_projcache/sessions/<sessionId>.json`（39 个），
  含 `record.rows.title.val`、`record.rows.titleInput.val.first.text`、
  `record.identity.cwd`；与 25 个会话目录一一对应（带 `session-` 前缀的目录
  对应同名投影文件，不带前缀的也同名）。
- Python 环境无 `zstandard`、无 zstd CLI，日志解压路径只能做成可选降级。

### 12.2 改动（均在 `Function/function_bridge/server.py`）

1. **title 多级来源**：L1 投影 `rows.title` → L2 `rows.titleInput.first`
   （截断 60 字）→ L3 `meta.json` 等缓存（兼容旧 fixture）→ L4 zstd 日志
   （可选，需 `zstandard`）→ L5 `title=null` + `displayTitle=untitled-<id前8>`。
   返回 `titleSource` 供审计。
2. **真实工作区**：`workspace` 改用 `identity.cwd`；slug 的 `~<hex4>` 中文转义
   解码为 `slugDecoded`（`~65B0~5EFA…` → `新建文件夹`）并参与检索。
3. **证据分层**（仍严格单字段）：字面子串 / token 覆盖 / 英文错字 token /
   中文字符覆盖（≥3 个 CJK 字、单字段覆盖率 ≥0.85）/ 纯相似度封顶 0.54。
   模糊证据上限 `EVIDENCE_MAX=0.72`，永不高于字面命中。
4. **`expectedTitle` 真校验**：不再占位放行，不匹配返回 `conflict`。
5. 权重加入 `slugDecoded 0.82`；审计增加 `topMatch` / `topTitleSource`。

### 12.3 修掉的真实 bug

真实数据上试 `Stage 1 plan creaton` 未命中：旧逻辑在「部分 token 覆盖」
（2/3 → 0.55 未加权）时提前 `return`，乘 `title` 权重 0.95 后变成 0.5225，
低于 `MIN_SCORE=0.55` 被丢弃，同时挡住了更强的错字层。
改为 token 层与错字层取 `max` 后再返回。

### 12.4 量化验证

真实 `~/.dsh`（25 个会话），控制变量对比（v1 模拟 = 移除投影索引，
保留其余 v2 改动，因此差异纯粹来自「是否有真实标题索引」）：

| 查询 | v1 模拟命中 | v2 命中 | v2 top title |
| --- | --- | --- | --- |
| 删除机制咨询 | 0 | 1 | dsh-tui 会话删除机制咨询 |
| 删除咨询（省略词） | 0 | 1 | dsh-tui 会话删除机制咨询 |
| FA507UV 切屏屏幕偏黄排查 | 0 | 1 | FA507UV 切屏屏幕偏黄排查 |
| sys-analyst | 0 | 1 | 你是团队成员 sys-analyst，任务 |
| Stage 1 plan creation | 0 | 1 | Stage 1 plan creation |
| 会话删除机制咨询 | 0 | 1 | dsh-tui 会话删除机制咨询 |
| 新建文件夹（工作区名） | 8 | 8 | 两者都靠 slug/cwd，不依赖 title |

**可索引标题：v1 模拟 0 个 → v2 21 个**（`titleSource`: `projection_title` 21、
`missing` 4；25 个全有真实 `cwd`）。噪声 `TRASH_RETENTION_DAYS`、
`完全没有关系的中文词语` 仍 `count=0`。错字 `Resume Orca Agent Repositry Task`
与修复后的 `Stage 1 plan creaton` 均命中。

测试：`py_compile` OK、`unittest discover` **34 tests OK**（新增 18 个
`tests/test_resolve_v2.py` 回归）、`e2e_communication.py` **19/19** 不变。

### 12.5 仍未决（未扩大改动范围）

- 4 个 `missing` 会话在投影里 `title` 与 `titleInput.first` 均为 `null`，
  需 `pip install zstandard` 才能走 L4 日志解压；当前保持 `title=null`。
  本轮刻意不引入该外部依赖，保持 bridge 零依赖可运行。
- 工作区名类查询（如「新建文件夹」）返回 8 个候选且 `ambiguous=true`，
  因为多个会话共享同一 `cwd`；这是正确的歧义，交由人工选定。
- `prompt submit`、真删 403、未知额外字段 400、TUI 进程重启仍属第 11.3 节差距。

## 13. 追加：通过 Orca 交付 submit driver 实现（18:30）

### 13.1 派发方式

向 dsh 会话 `term_07459ba8-ce27-4546-8acd-d74f2f294017` 发送 2853 字节任务，
内容为第 1～12 节状态摘要 + 明确的实现要求（**实际写代码落盘，不要只给方案**）：
新增 `submit_driver.py`、最小改 `server.py`、新增 `docs/submit-driver.md`，
禁止改现有测试、禁止 commit/push、禁止改 `~/.dsh` 生产文件与真实删除。
Orca 返回 `input_accepted`；dsh 自行列出 6 步任务清单并逐项执行，
`terminal wait --for tui-idle` 满足后读屏拿到结论。

### 13.2 重要修正：dsh-tui 已内置注入通道

上一轮（第 11.1 节）的假设是「必须在 dsh-tui 进程内新增
`registerSubmitTarget(fn)` 约 10 行」。dsh 核对源码后修正：

- **绑定会话 0 补丁**。`dsh-tui 0.20.2` 自带 inject channel：
  Windows `\\.\pipe\dsh-tui-inject-<sessionId>`，POSIX `<DATA_DIR>/inject/<id>.sock`，
  发现文件 `<DATA_DIR>/inject/servers.json`（`[{pid,sessionId,cwd,socketPath,startedAt}]`），
  NDJSON 两行：`prompt.append` + `command.execute/prompt.submit`。
- 已核对的真实 API：`inject-channel.js`（`socketPathFor` / `SERVERS_FILE` /
  `parseInjectMessage`）、`plugin.js:3323-3351 bindInjectChannel`、
  `Chat.js:2164-2190 injectControllerRef{append,submit}`、
  `channel-ui.d.ts:528 channel.submit(text,images?)`、`:890 replyToAgent`、`:76 channel.ready`、
  `PromptInput.js:749-823`。**控制器实际有 `append`、没有 `setInput`**。
  原提案的 `registerSubmitTarget` 挂载点其实就是已有的 `injectControllerRef`，不必新增。
- **停放会话**无 endpoint，只能入 `queue/submit/`；若要直投，唯一补丁点是
  `plugin.js:3332-3344 bindInjectChannel` 的绑定范围（需把单会话扩成每个 live agent 一个通道），
  但 `agentViewRows()` 不含 live 句柄，**live id 来源待核，本轮未注入、未改任何 `node_modules`**。

### 13.3 交付物

| 文件 | 作用 |
| --- | --- |
| `function_bridge/submit_driver.py`（新增） | 发现 / 状态探测 / 投递 / 排队 / TTL / 幂等 / 审计 |
| `function_bridge/server.py`（改，+78/−2） | `mode=submit` 走 `_submit_prompt`；`accept()` 末尾 `_drain_pending()`；`/health` 暴露 endpoint 数 |
| `docs/submit-driver.md`（新增） | 真实 API 对照、状态机、边界、停放会话可选补丁片段 |
| `tests/test_submit_driver.py`（新增） | 10 个新单测（旧测试文件未动） |

状态值：`submitted` / `queued` / `needs_input` / `expired` / `unavailable` / `failed`。
顺序 `gate → probe → deliver → submitted`；`needsInput` 或 `requireConfirm` 未批准时 withhold；
无 endpoint 时入队并返回旧错误码 `not_implemented` + `queued:true`（保持 E2E 第 7 项断言不改），
该会话被 `/resume` 绑定后，下一次任意 `/request` 触发 `drain`，原 ack 从 `failed` 变 `done`。

兼容与安全细节：精确 `sessionId` 匹配（含 `session-` 前缀变体），**禁止按 cwd 猜会话**；
Windows 不用 `os.kill(pid,0)` 探活（CPython 会走 `TerminateProcess` 等于杀进程）；
队列文件名消毒；审计不记 prompt 正文；`DSH_TUI_INJECT_DIR` 可覆盖目录供测试隔离。

### 13.4 独立验证（未采信 dsh 自报）

```text
py_compile                         OK
unittest discover -s tests -v      44 tests OK（34 旧 + 10 新）
tests/e2e_communication.py         19/19 checks passed
真实 ~/.dsh-tui/inject/servers.json 发现 2 个 endpoint（pid 25644 / 10260）
```

另做一次**安全的 HTTP 全链路验证**：真实 discover 文件 + 真实投影 home，
但把 `submit_driver.transport` 替换为捕获器（**未向真实 dsh-tui 写入任何字节**）：

```text
POST /request mode=submit -> 202 done
  submitState=submitted  delivery=inject_channel
  phases=[gate, probe, deliver, submitted]
  sessionState={busy:false, needsInput:false, lastSeq:643, source:projection}
  捕获两行 NDJSON：
    {"type":"prompt.append","text":"..."}
    {"type":"command.execute","command":"prompt.submit"}
GET /ack?id=... -> 200 done，result.delivery=inject_channel
GET /health -> submitDriver.endpoints = 2
```

幂等复查：`accept()` 在 `outbox/<id>.json` 已存在时直接返回旧 ack，不会重复 `process()`，
因此重复请求不会二次投递。`_drain_pending()` 每次请求给队列一次有界机会，无常驻线程。

### 13.5 本轮之后仍未决

- **没有对真实活跃 dsh 会话写入 prompt**（避免打断用户工作），真投递只由
  单测注入 transport 与本次捕获器验证；真实命名管道写入由 dsh 用临时 Node 服务自检过。
- `submit` 默认 `requireConfirm=false`，即持 token 者可直接向绑定会话提交并触发模型生成；
  文档 5.5 要求「发送方白名单」，但代码目前只有 Bearer token 鉴权，**白名单尚未实现**。
- `prompt.append` 追加到实时 composer，若已有草稿会合并，ack 只能标 `mergedWithDraft: unknown`；
  socket 无回执帧，`submitted` 只代表注入端接受，不代表模型已看见。
- 停放会话直投补丁未应用（live id 来源待核）；真删 403、未知额外字段 400、
  TUI 进程重启仍是第 11.3 节差距。

## 14. 范围外说明

本文不归档：Orca 安装/升级过程、PS7 便携版调试、DSH 插件源码全量内容、
与本次 Function 搭建无关的仓库操作。这些内容仍可在
`.workbuddy/memory/2026-12-09.md` 与 Orca 会话历史中查到。
