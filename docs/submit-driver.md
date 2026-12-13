# Submit driver：把 prompt 真正送进 dsh-tui 输入框

> 适用：bridge v1（127.0.0.1 HTTP + Bearer token）在 `mode=submit` 时的投递实现。
> 结论先行：**dsh-tui 0.20.2 已经内置了这条通道**，不需要模拟按键，也不需要改 React。
> 绑定会话（前台）走 dsh-tui 的 injection socket；停放会话先入队，等它被 `/resume` 绑定后再投。

## 1. 已核对的真实 API（dsh-tui 0.20.2）

| 事实 | 位置 |
|---|---|
| 外部注入通道：Windows `\\.\pipe\dsh-tui-inject-<sessionId>`，POSIX `<DATA_DIR>/inject/<id>.sock` | `lib/types/dsh-adapter/inject-channel.js`（`socketPathFor`） |
| 发现文件：`<DATA_DIR>/inject/servers.json`，元素 `{pid, sessionId, cwd, socketPath, startedAt}` | 同上（`INJECT_DIR` / `SERVERS_FILE`） |
| 线协议：逐行 JSON；`{"type":"prompt.append","text":"..."}`、`{"type":"command.execute","command":"prompt.submit"}` | 同上（`parseInjectMessage`） |
| 通道只对**当前绑定会话**开启，切换会话时重绑并关闭旧 socket | `lib/types/dsh-adapter/plugin.js:3323-3351`（`bindInjectChannel`） |
| `prompt.append` → `promptController.append(text)`；`prompt.submit` → `channel.submit(text)` 然后清空输入框 | `lib/types/screens/Chat.js:2164-2190`（`injectControllerRef`） |
| `channel.submit(text, images?)`：与按 Enter 同一条路，忙时经 DSH inbox 排队 | `lib/types/adapter/ports/channel-ui.d.ts:528` |
| 输入框控制器实际暴露：`hasText/text/previewImages/clear/append/consumeSelectionCopy/consumeEscape/toggleVim/vimActive`；**没有 setInput** | `lib/types/components/PromptInput.js:749-823` |
| 进程内投递（不跨进程）：`channel.replyToAgent(sessionId, text)` → `agent.followup(userMessage)` | `agent-view-projection.js:251-267`；`channel-ui.d.ts:890` |
| 就绪标志：`channel.ready`；Chat 提交前还会查 `refusedAtStartup(undefined)` | `channel-ui.d.ts:76`；`Chat.js:2180` |
| 数据目录：`DATA_DIR = <home>/.dsh-tui` | `lib/types/utils/paths.js` |

因此本仓库的 `submit_driver.py` 不是"另起一套协议"，而是这份 socket 协议的 Python 客户端。

## 2. 状态机

```text
gate（TTL / requireConfirm）
  └─ probe（投影：turnBoundary.openTurnStartSeq busy；userQuestions.questions.active needs_input）
       ├─ needs_input ──────────────► withheld（不发送）
       ├─ 无 endpoint ──────────────► queued（写 queue/submit/<sid>.jsonl）
       └─ endpoint ──────────────────► deliver
             ├─ append + submit 成功 ─► submitted（busy 时 inboxQueued=true）
             ├─ 写失败 + 允许排队 ────► queued
             └─ 写失败 + 禁止排队 ────► failed / delivery_failed
```

- `submitState`：`submitted | queued | needs_input | expired | unavailable | failed`。
- 只有 `submitted` 才返回 `status=done`；其余为 `failed`，并在 `result.error` 给原因。
- **兼容约束**：无 endpoint 时 `error` 固定为 `not_implemented`。bridge v1 的 E2E 第 7 项断言了这个错误码（`tests/e2e_communication.py`，不改测试），同时 `queued: true` 表明它已进队列、会在绑定后补投（`drain` 会把对应 outbox 改成 `done`）。
- TTL：`policy.ttlMs`，默认 30s，钳制 1s–600s；超过即 `expired`，队列中过期的条目在 `drain` 时丢弃并审计。
- 幂等：沿用 server 的 outbox 短路；driver 本身不重复写队列（同 id 覆盖语义由 server 保证）。

## 3. 已知边界（必须写进调用方预期）

1. **只对绑定会话有 socket**。停放的会话没有 endpoint，只能排队；桥不会为了投递去切换用户的会话。
2. **`prompt.append` 追加到实时 composer**。若用户已有草稿，提交的是"草稿+注入文本"，ack 里只能标 `mergedWithDraft: "unknown"`；不确定时用 `mode=draft`。
3. **socket 无回执帧**。写成功只代表"注入端接受"，不代表模型已看见；`channel.submit` 在忙时排队，故 `inboxQueued=true`。
4. **Windows 上不要用 `os.kill(pid, 0)` 探活**：CPython 会走 `TerminateProcess`，等于杀进程。驱动只用"连接失败"判活。
5. `drain` 是机会式的（每次 `/request` 顺手重试，最多 5 条），没有常驻线程；这是为了不引入后台调度与额外权限。

## 4. bridge 侧接线（本仓库已实现）

- `function_bridge/submit_driver.py`：发现、状态探测、投递、排队、TTL、幂等、审计。
- `function_bridge/server.py`：`Bridge.submit_driver`（`DSH_TUI_INJECT_DIR` 可覆盖目录，测试不碰真实 `~/.dsh-tui`）；`mode=submit` 走 `_submit_prompt`；`accept()` 末尾 `_drain_pending()`；`/health` 增加 `submitDriver.endpoints` 计数。

## 5. dsh-tui 侧最小补丁

### 5.1 绑定会话：0 行

无需补丁。流程就是文档开头的 socket + 两行 NDJSON。可粘贴的完整调用片段（Python，等价于 `submit_driver.send_over_socket`）：

```python
import json, os
def inject(socket_path: str, text: str) -> None:
    payload = (
        json.dumps({"type": "prompt.append", "text": text}, ensure_ascii=False) + "\n"
        + json.dumps({"type": "command.execute", "command": "prompt.submit"}) + "\n"
    ).encode("utf-8")
    if os.name == "nt":
        fd = os.open(socket_path, os.O_RDWR | getattr(os, "O_BINARY", 0))
        try:
            os.write(fd, payload)
        finally:
            os.close(fd)
    else:
        import socket
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.connect(socket_path)
            client.sendall(payload)
```

### 5.2 停放会话：可选补丁（未应用，需人工注入）

现状（`plugin.js:3332-3344`）只给 `channel.agentId` 开通道。若要让后台 agent 也被投递，最小改动是把"单会话"扩成"每个 live agent 一个通道"。**该补丁本仓库没有执行，也未改任何 `node_modules`**，因为 `agentView` 未暴露 live id 列表（`agentViewRows()` 只有投影行），需要先确认可用的 agent 枚举 API，属于"待核"：

```js
// 示意：dsh-adapter/plugin.js，替换 bindInjectChannel 的绑定范围
// 前提：能拿到 live agent 的 id 列表（agentViewRows() 目前不含 live 句柄）
const liveAgentIds = () => {
  const rows = channel.agentViewRows?.() ?? [];
  return [...new Set([channel.agentId, ...rows.filter(r => r.running).map(r => r.sessionId)])]
    .filter(id => typeof id === 'string' && id !== '');
};
```

给出这段是为了标明**唯一的补丁点**；在拿到可靠的 live id 来源之前，不建议落地。

### 5.3 `registerSubmitTarget` 挂载点：已存在，不必新增

原提案的"模块级 registerSubmitTarget(fn)"就是现有的 `injectControllerRef`：

```js
// dsh-adapter/plugin.js:3044
const injectControllerRef = React.createRef();
// ...:3114 传给 Chat；Chat.js:2168-2190 每帧填充 { append, submit }
// ...:3340-3343 交给 socket：
openInjectChannel(injectSessionId, channel.cwd, {
  append: (text) => injectControllerRef.current?.append(text),
  submit: () => injectControllerRef.current?.submit(),
}, (message) => ctx.logger.warn(`dsh-tui: ${message}`));
```

即：**宿主侧挂载点已经存在**，外部只需要 socket 客户端。

### 5.4 需要的 channel action / 状态

| 名称 | 用途 |
|---|---|
| `channel.submit(text, images?)` | 与 Enter 等价，忙时入 DSH inbox |
| `channel.replyToAgent(sessionId, text)` | 进程内投递到 live agent（`agent.followup`） |
| `channel.resumeTo(sessionId)` / `attachToAgent(sessionId)` | 把目标会话带到前台（等于开启它的 socket） |
| `channel.listSessions()` / `cachedSessions()` | 解析候选（bridge 侧另有文件索引） |
| `channel.ready` / `channel.agentId` / `channel.cwd` | 就绪与绑定判定；空 id 表示尚未绑定，不开通道 |

### 5.5 安全边界

- 只有回环 socket，无网络面；`servers.json` 由 TUI 维护，客户端只读。
- 桥只接受 `sessionId` 精确匹配的 endpoint；**禁止按 cwd 猜会话**（错投比投不出去更糟）。
- `prompt.submit` 等于以目标会话现有权限执行一段自然语言，所以 `submit` 的发送方必须白名单；改权限/模型、新建会话、跨 workspace、广播仍走人工确认。
- 删除类动作不在此通道内：`delete_session` 仍只允许 dryRun（插件 `workbench_session_delete` 不在本桥调用范围）。
- 不记录 prompt 正文到审计（只记 id/session/长度），避免把对话内容落进 `audit.jsonl`。

## 6. 运行与自检

1. 起 bridge：`FUNCTION_BRIDGE_TOKEN=... python -m function_bridge.server --port 8765`。
2. `GET /health` 看 `submitDriver.endpoints > 0`；为 0 表示没有 TUI 绑定任何会话。
3. `POST /request`，`action={"type":"prompt","text":"...","mode":"submit"}`，`target.sessionId` 必须是 `GET /sessions` 里的 id。
4. `GET /ack?id=...`：`result.submitState=submitted` 即已写入 socket；`needs_input` 表示会话在等人回答，未发送。
5. 会话当时不在前台：ack 为 `failed/not_implemented` + `queued:true`；在该会话被 `/resume` 绑定后，下一次任意 `/request` 会触发 `drain`，原 ack 变为 `done`。

本地已验证：44 个单测（34 旧 + 10 新）全过；E2E 19/19 全过；另用 Node 起的临时命名管道服务做了一次真实传输自检，两行 NDJSON 原样到达（该临时目录已删除）。
## 7. 真实绑定验证（2026-12-13）

用 ConPTY（从桌面版 `app.asar` 提取 `node-pty` 的 JS + 复用其
`conpty.node`）启动 `dsh-tui --resume <id>`，给 TUI 一个真 TTY。结论：

1. **目标「插件」会话绑不上**，完整错误：
   ```
   cannot resume session "session-182002e3-...": session "..." is already
   owned by an active write handle
   ```
   原因不是 profile，而是 DSH 的**单写者内核锁**：Windows 用
   `Local\dsh-session-lock-<sha256(小写.session.lock 绝对路径)>` 命名信号量
   （`@deepseek-ai/dsh-session-persistence-jsonl/src/{lease,win32}.ts`），
   count=0 表示被持有。实测 21 个会话里只有「插件」和一个空壳会话
   `d0528ccf` 的锁是 HELD，其余 19 个信号量不存在（FREE）。桌面版
   `DeepSeek Harness.exe` 正持有「插件」会话的写句柄，因此任何 TUI
   `--resume` 都会拒绝——**这是防双写日志的保护，不能靠删锁文件或
   强杀绕过**（源码明确：live but wedged holder keeps the lock until
   its process exits）。要绑定它，必须由用户先在桌面版里关闭/切换该会话，
   让写句柄正常释放。
2. **绑定链路本身可用**：换一个锁空闲的会话
   `session-c273ab2c-...`（「下载安装两个 dsh 插件」）用同样方式
   `--resume`，TUI 正常进入界面，`~/.dsh-tui/inject/servers.json`
   立刻出现该 id 的 endpoint，`/health` 的 `submitDriver.endpoints=1`。
   经 bridge 发 `mode=submit`，ack 为：
   ```
   submitState=submitted · delivery=inject_channel · inboxQueued=false
   ```
   4 秒后 `read` 复查日志：`totalEvents 289→309`、`turns 2→3`，
   注入文本在 `seq=295 user/message` 命中，模型回复在 `seq=303`。
   **证明 send→inject→compose→submit→模型→落盘整条链路真实闭环**，
   不只是"注入端接受"。
3. 验证后已停掉 TUI 进程、确认写锁释放；dsh-tui 退出时会重写
   `servers.json`（不清理自己的旧记录），测试残留已移除，
   当前发现文件为 `[]`，与"无常驻 TUI"一致。

**结论**：profile 与绑定无关、写句柄归属才是关键。bridge 的 submit
driver 无需改动；只要目标会话的写句柄空闲且有 TUI 绑定，就能真实投递。

### 7.1 目标「插件」会话绑定成功（2026-12-13 16:17）

用户关闭桌面版会话释放写句柄后（探测确认所有会话写锁均为 `no-sem`），
用 `bind_and_submit.sh`（工作区根目录）一键完成：

- `FREE (no semaphore)` → ConPTY `dsh-tui --resume session-182002e3-...` →
  `servers.json` 出现端点 → `/health endpoints=1`；
- bridge `mode=submit` → `status=done / submitState=submitted /
  delivery=inject_channel`；
- **日志验证**：`session.v4.jsonl.zstd` 的 `seq=6768` 出现
  `agent/inbox/spliced`，`inserted[0].content[0].text` 就是注入文本；
  `seq=6769` 是 `turn/start`（turn 47）——**消息真的进入了目标会话并
  触发新一轮对话**。

注意验证脚本要用 `scope=events` 搜 `agent/inbox/spliced`；`scope=messages`
只含 `user/message` + `assistant/message`，看不到注入事件，会误判为 0。

遗留（与 bridge 无关）：turn 47 以
`UNSUPPORTED_REASONING_EFFORT: provider "local-proxy" model
"deepseek-v4.1-flash-1017" does not support reasoning effort "auto"` 结束——
resume 复用了该会话在桌面版记录的 model route（带 `effort: auto`），而
dsh-tui 的 local-proxy 不支持。消息投递本身已完成，要让模型正常回复需
在该会话里换 route 或清掉旧 request/header 的 effort 字段。

验证后 TUI 进程已停、端点清理为 `[]`。

### 7.2 effort:auto 拒绝的修复（2026-12-13）

resume 老会话后，模型请求以
`UNSUPPORTED_REASONING_EFFORT ... effort "auto"` 失败。根因与修复：

- 根因：桌面版 profile 装了 `dsh-think-effort@0.7.6`，该插件在适配层把
  `auto` 折叠为 model-default；dsh-tui profile 没装，且手工声明的
  `local-proxy / deepseek-v4.1-flash-1017` 在 pi-ai 目录里查不到
  `reasoningEfforts`，于是任何 effort 都被引擎在请求前拒绝。
  （见 `dsh-think-effort/README.md`「手工声明网关模型」一节。）
- 修复（3 处，均已备份原文件）：
  1. `~/.dsh/profiles/dsh-tui/cordis.patch.yml`：给模型加
     `reasoningEfforts: {low: low, high: high, max: max}`
     （**故意不写顶层 `reasoning: high`**，本地代理不接受）；
  2. `~/.dsh-tui/effort.json`：写入 `{"effort":"high"}`；
  3. 从桌面版 profile 复制 `dsh-think-effort@0.7.6` 到 dsh-tui 的
     `node_modules/`，并在 `package.json` 的 dependencies + bundles
     加入 `dsh-think-effort`（插件默认配置 `autoLevel: model-default`
     即够，无需改 patch）。
  `dsh-tui doctor` 通过。
- 验证：ConPTY 绑定原「插件」会话 → bridge submit →
  `seq=6786 agent/inbox/spliced` 注入、`seq=6793 user/message`、
  `seq=6797 request/header`（仍写 `reasoningEffort:auto`，但适配层已解析）、
  **`seq=6799 assistant/message` 内容为 `OK-fixed`**、
  `seq=6803 turn/end reason=completed`。**模型正常回复，闭环完成。**
- 验证后已停 TUI、端点清理为 `[]`；仓库代码未改动（纯配置修复）。
