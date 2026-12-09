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
