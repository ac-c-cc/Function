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
- 支持会话扫描、模糊解析、状态查询、文本查询；
- `prompt` 以 `draft` / `queue` 模式写入本地队列文件；
- `submit` 模式暂时拒绝，等待 dsh-tui delivery driver；
- `delete_session` 目前只支持 `dryRun`，真实 trash / purge 全部拒绝；
- 所有请求写入 inbox/outbox/audit，可按幂等键查询终态。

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
--root     bridge 数据目录，默认 ~/.function-bridge
--dsh-home DSH 主目录，默认 ~/.dsh
--host     默认 127.0.0.1
--port     默认 8765
```

## 客户端示例

健康检查：

```bash
python -m function_bridge.client health
```

列出会话：

```bash
python -m function_bridge.client sessions
```

解析会话名：

```bash
python -m function_bridge.client resolve "下载" --wait
```

查询状态：

```bash
python -m function_bridge.client status <session-id> --wait
```

文本查询：

```bash
python -m function_bridge.client query "下载" --wait
```

把提示词放入目标会话队列：

```bash
python -m function_bridge.client prompt <session-id> "下载 xxx 到 yyy" --mode draft --wait
```

删除预览：

```bash
python -m function_bridge.client delete-dry-run <session-id> --wait
```

## 端点

```text
GET  /health
GET  /sessions
GET  /ack?id=<request-id>
POST /resolve
POST /request
```

`/resolve` 请求体：

```json
{"query":"下载","workspace":null}
```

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
{"type":"prompt","text":"...","mode":"draft|queue","waitForIdle":true}
{"type":"delete_session","sessionId":"...","intent":"trash","dryRun":true}
{"type":"query","query":{"text":"...","scope":"workspace|all","limit":10}}
{"type":"status","sessionId":"...","fields":["state","workspace","title"]}
```

## 安全边界

允许自动：

- `query`
- `status`
- 已存在会话的 `prompt` draft/queue
- `delete_session` dryRun

拒绝或需要人工确认：

- `prompt` submit；
- 新建会话；
- 真删会话；
- purge；
- 修改权限/模型；
- 跨 profile；
- 批量广播；
- 当前会话或活跃 writer 会话。

## 数据目录

默认：

```text
~/.function-bridge/
  inbox/<request-id>.json
  outbox/<request-id>.json
  queue/<session-id>.jsonl
  audit.jsonl
```

## 文档

- [Orca 正确沟通方式](docs/orca-communication.md)
- [跨 Agent 交换设计结论](docs/cross-agent-design.md)
