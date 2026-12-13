# read action / delivery driver 概念说明

## delivery driver 指什么

在这个仓库里，**bridge 只负责「命令交换」**：鉴权、路由（`/resolve`）、幂等、
inbox/outbox 日志、两段式 ack、审计。它自己不接触任何应用的输入框或消息总线。

**driver = 把桥的一条 action 接到某个具体宿主（host）的传输实现上的适配层。**

```
agent --HTTP 信封--> function-bridge --driver--> 具体宿主的通道 --> 会话
                           |
                           +-- submit_driver.py: prompt -> dsh-tui inject named pipe
                           +-- read_driver.py:    read   -> ~/.dsh 会话日志文件
```

- `submit_driver.py` 是**投递**（delivery）driver：发现
  `~/.dsh-tui/inject/servers.json` → 精确匹配 sessionId → 写
  `\\.\pipe\dsh-tui-inject-<id>` 两行 NDJSON（`prompt.append` +
  `command.execute/prompt.submit`）。它是「送进去」的那一层。
- `read_driver.py` 是**读取** driver：定位 `session.v4.jsonl.zstd` → 流式解压
  → 解析 NDJSON 事件 → 有界返回。它是「拿出来」的那一层。

### 「桌面版会话」与「绑定会话」是两个正交维度（2026-12-13 更正）

之前说「缺桌面版 delivery driver」不够精确，容易让人以为会话自带
「桌面版 / dsh-tui」归属标签。实测否定了这一点：

- `session_projcache/sessions/<id>.json` 的 `record.identity` 只有
  `formatVersion / createdAt / cwd / isSeeded / inheritedEventCount`；
- 会话目录 `~/.dsh/sessions/<slug>/<id>/` 里只有 `session.v4.jsonl.zstd`，
  没有 manifest、没有 profile 标记。

**会话数据是全局共享的，不记录是哪个 profile 创建的。** 因此：

| 维度 | 取值 | 由什么决定 | 影响 read | 影响 submit |
|---|---|---|---|---|
| 宿主 / profile | desktop / dsh-tui / headless | 用哪个应用启动、装哪些插件 | 无 | 无（间接：决定谁可能创建 inject 端点） |
| 绑定状态 | 已绑定 / 停放 | 此刻有没有 dsh-tui 进程把该会话接在界面上 | 无 | **决定性**：只有已绑定才有 inject 端点 |

准确表述是：**当前没有 dsh-tui 绑定的会话 `submit` 只能排队**，
与它最初在哪个 profile 创建无关。`「插件」`会话之所以发不进去，不是因为
它是「桌面版会话」，而是因为此刻没有任何 dsh-tui 进程绑定它——同一个会话
只要用 dsh-tui `/resume` 打开并绑定，就有了 inject 端点，`submit` 即可
`submitted`。

桌面版侧的具体障碍（为什么当前这个会话没被绑定）：
`DeepSeek Harness.exe` 走 `dsh-desktop-host`，不创建 `dsh-tui-inject-*`
命名管道；`63738` 是 `dsh-remote-web` 配对页（`dsh-remote-web` 在
`cordis.patch.yml` 里 `disabled: true`，需 43 字符 token）；chameleon 插件
只有 `list/delete/restore`，**没有可写消息的宿主通道**。所以桥即便有
delivery driver，也没有可对接的端点——缺口在「绑定/端点」，不在「driver 代码」。

注意「delivery driver」和「read」是两件事：加 read 让桥能**读**所有会话，
但并没有让桥能**发**消息给桌面版会话。

## read 的边界

| 维度 | 行为 |
|---|---|
| 权限 | 只读，不写会话目录；HTTP 仍需 bearer token |
| 定位 | 按 sessionId 精确匹配，`session-<uuid>` / `<uuid>` 两种拼写；`includeTrash=true` 才搜 `~/.dsh/trash` |
| 解压 | `zstandard` 可选依赖；多帧拼接 zstd 必须 `stream_reader()`；解压上限 128 MiB |
| 返回 | `limit` 1–500、`maxBytes` 上限 2 MiB；`matchedEvents` 给匹配总数，`hasMore` / `truncatedBy` / `offset` 翻页 |
| 内容 | 默认只给 `text` 部分，过滤 reasoning；`includeReasoning=true` 显式打开 |
| 审计 | 只记 requestId/sessionId/scope/location/计数，绝不记事件正文 |

`scope=summary` 适合先探测规模（totalEvents / typeHistogram / turns /
firstTime / lastTime），再决定要不要分页拉正文。

## 读取最新 N 条：`offset` 是头锚定的

`limit` / `offset` 都从匹配结果的**头部**算起，没有 `tail` 参数。匹配事件多时，
`limit=500` 只会返回最旧的 500 条，永远够不到刚追加的回复。实测「插件」会话
`types=["assistant/message","user/message","turn/end"]` 有 1073 条匹配，
首窗只覆盖到 seq≈3010，而新回复在 seq 6814/6828 —— 这正是第一次端到端
检测脚本误报「无模型回复」的原因（不是投递失败，是读窗错了）。

正确姿势是两段式、纯只读、无副作用：

1. 发一次 `limit=1` 的 read，读回 `matchedEvents`（匹配总数）；
2. 再发 `limit=N, offset=max(0, matchedEvents-N)`，窗口正好落在尾部。

```json
{"type":"read","scope":"events","types":["assistant/message","user/message","turn/end"],"limit":20,"offset":1053,"maxBytes":2000000}
```

`offset` 上限 10,000,000，`maxBytes` 上限 2 MiB；窗口 N 取小值（10–20）即可，
既避开 `maxBytes` 截断，也能一次拿到 `user/message` → `assistant/message`
→ `turn/end` 的完整回合。

## 真实会话闭环实测（2026-12-13 16:41 起）

链路：`/resolve 插件` → ConPTY resume 绑定 → `/request prompt(mode=submit)`
→ `/request read` 轮询回复。全程不依赖 Orca、不做屏幕搜索。

- `/resolve 插件` score 0.95、`ambiguous=false`，定位到
  `session-182002e3-9a81-4ec8-a50d-825d0fab2af4`（写锁 FREE 才能 resume）。
- submit 返回 `submitState=submitted`、`delivery=inject_channel`。
- 日志 seq 6805 `agent/inbox/spliced` → 6806 `turn/start`（turn 50）→
  6811 `user/message` → 6813 `request/header` → 6814 `assistant/message`
  正文 `E2E-OK` → 6818 `turn/end reason=completed`。
- 复测 turn 51 同样回 `E2E-OK`（seq 6828），read 用上面的 tail 配方
  第一次轮询即命中。
- `request/header` 里 `reasoningEffort` 仍写 `auto`，但装上
  `dsh-think-effort@0.7.6` 并在 `cordis.patch.yml` 声明 `reasoningEfforts`
  之后，不再出现 `UNSUPPORTED_REASONING_EFFORT`。

结论：bridge 的 `resolve` / `submit` / `read` 三段在真实桌面版「插件」会话上
闭环可用。唯一前置条件是会话未被写锁占用、且已用 dsh-tui 绑定出 inject 端点
（见 `docs/submit-driver.md`）；`read` 不需要绑定，只要磁盘日志在。

## 已知事实（2026-12-13 实测）

- 活跃 21 份、回收站 8 份日志，共 29 份，全部流式解压成功。
- 「插件」会话：`session-182002e3-9a81-4ec8-a50d-825d0fab2af4`，
  6,348,004 压缩字节 → 21,697,057 文本字节，6767 事件，
  1015 条消息，46 turns，16 行帧边界碎片。
- `session_projcache/sessions` 有 35 个投影行，其中 14 个没有对应日志
  （只剩 title/cwd 元数据），`read` 对它们返回 `no_session_log`。
- 三个近乎空壳的日志只有 5–10 个事件。
