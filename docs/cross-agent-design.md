# 跨 Agent 命令交换设计结论

来源：通过 Orca 向 DeepSeek Harness 的只读咨询，以及对本机 DSH 插件源码的交叉核对。

## 通道排序

```text
localhost HTTP > fs.watch inbox > Named Pipe
```

- HTTP：跨语言、有鉴权、有状态码，与 DSH 现有 `/__chameleon/*` 端点同构，适合作主通道。
- fs.watch inbox：事件可能合并或丢失，但适合持久化 journal 和降级通道。
- Named Pipe：受限模式可能 `EPERM`，缺少鉴权分帧，排除。

处理流程：

```text
HTTP 收令 → inbox journal → 202 accepted → 处理 → 终态 ack
```

## 路由

- `sessionId` 是唯一投递键。
- 模糊会话名只用于解析，不能直接投递。
- `POST /resolve` 返回候选，调用方选定后再发。
- 投递前校验：
  - `sessionId`
  - `expectedTitle`
  - `workspaceSlug`
- 0 命中走创建会话流程。
- 多命中或分数接近返回 `ambiguous: true`。
- 被占用、归档中的会话不投递。

### 后台索引（2026-12-09 实测后确定，第二轮优化见归档第 12 节）

TUI 屏幕是**滚动尾部窗口**，不能作为会话检索索引；检索必须走后台持久化数据。
`/resolve` 的实现约定：

- 精确/前缀 `sessionId` 唯一命中即单独返回，是唯一可自动投递的路径；
- 其余按 `sessionId / title / slugDecoded / slug / workspace` 多字段**独立**加权打分
  （权重 1.00 / 0.95 / 0.82 / 0.80 / 0.70）；
- 归一化 NFKC、全半角、路径分隔符、TUI 框线与折行；slug 的 `~<hex4>`
  中文转义解码成 `slugDecoded`；
- 只有**单个字段内**出现字面子串、token 覆盖、英文错字 token 或中文字符覆盖
  才给分，禁止跨字段拼接（屏幕实测中 `session.delete.request` 曾因此产生假阳性）；
- 五层证据：字面子串 > token 覆盖 ≈ 错字/中文覆盖（封顶 0.72）> 纯相似度
  （封顶 0.54，低于 `MIN_SCORE`，只能打破平局，不能凭空制造候选）；
- `MIN_SCORE = 0.55`、`AMBIGUITY_GAP = 0.08`，噪声与歧义一律交人工确认；
- 每次解析写入 `audit.jsonl`，含 query / count / ambiguous / topScore /
  topMatch / topTitleSource / reason；
- `expectedTitle` 做真实校验，不匹配返回 `conflict`（不再是占位放行）。

**标题来源（v2）**：真实 DSH 会话目录里**没有 `meta.json`**，标题必须读
`<dsh-home>/storages/session_projcache/sessions/<sessionId>.json` 的
`record.rows.title.val`；为空取 `record.rows.titleInput.val.first.text`（截断）；
再回退 `meta.json` 缓存、zstd 日志（需 `zstandard`）、`untitled-<id前8>` 展示名。
`record.identity.cwd` 是真实 `workspace`，返回 `titleSource` 供审计。

## 新建会话前必须展示

- 原始查询与 0 命中事实；
- 工作区绝对路径与 slug；
- 后端、preset、模型、effort；
- 权限三元组；
- `danger-full-access + never` 红字提示；
- 首条 prompt 完整预览；
- 新会话不继承上下文；
- 前台/后台；
- 发起方与 requestId；
- 创建/取消，默认不自动创建。

## 统一请求信封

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
    "workspace": "E:\\...",
    "expectedTitle": "..."
  },
  "action": {},
  "policy": {
    "dryRun": false,
    "requireConfirm": false,
    "ttlMs": 30000,
    "idempotencyKey": "req-..."
  },
  "reply": {"mode": "sync"}
}
```

## 回执

两段式：

```text
202 accepted → GET /ack?id=... → done/failed/denied/conflict/expired
```

按 `idempotencyKey` 幂等。审计写入 `bridge-audit.jsonl`。

## dsh-tui 最小改动点

- host 侧 bridge 插件；
- 入口：`node:http` 或等价本地 HTTP，只绑 `127.0.0.1`；
- 解析与投递：复用现有 session list/resume/new 能力；
- 回执与审计；
- 不改 React 组件。

`PromptInput.controller.append/setInput` 可用于 draft，但组件外可达性待核。  
右键粘贴补丁只作降级，不作为主通道。

## 权限边界

自动允许：

- `query`
- `status`
- 已存在且空闲会话的 prompt draft/queue
- delete dryRun

必须人工确认：

- 真删会话；
- 改权限或模型；
- 新建会话；
- 跨 workspace；
- 批量广播；
- 打断忙碌会话。

一律拒绝：

- 删除当前或执行会话；
- 删除有活跃 writer 的会话；
- 无 token；
- 跨 profile；
- 请求体带路径字段。

## 删除安全

- stop/flush 前后各校验一次；
- 禁止删当前/绑定会话；
- 查 owner ledger；
- 检查 parent/fork 祖先链；
- 超时即失败；
- 移入 trash 后复核；
- 跨会话请求只能 `intent:"trash"`；
- purge 只允许 UI 人工确认。
