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

## 11. 范围外说明

本文不归档：Orca 安装/升级过程、PS7 便携版调试、DSH 插件源码全量内容、
与本次 Function 搭建无关的仓库操作。这些内容仍可在
`.workbuddy/memory/2026-12-09.md` 与 Orca 会话历史中查到。
