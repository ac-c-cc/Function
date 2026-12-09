# Orca 正确沟通方式

本文记录本机通过 Orca 与内部 Agent（尤其 DeepSeek Harness / dsh-tui）沟通的可靠方式。

## 1. 先判断运行时状态

```bash
orca status --json
```

关键字段：

- `app.running`
- `runtime.state`
- `runtime.reachable`
- `graph.state`

只有 `runtime.reachable=true` 且 `graph.state=ready` 时，worktree/terminal/agent 操作才稳定。

如果未运行：

```bash
orca open --json
```

但如果 `sc.exe` / `wsl.exe` 被安全策略阻止，graph 可能长时间不可用。此时不要反复重试，优先让用户从桌面启动 Orca，或在安全中心放行。

## 2. 找终端，而不是先 `agent launch`

对已有 dsh 会话做只读咨询时，优先：

```bash
orca terminal list --json
orca terminal read --terminal <handle> --screen --json
orca terminal send --terminal <handle> --text "..." --enter --wait-submit 15 --json
orca terminal wait --terminal <handle> --for tui-idle --timeout-ms 180000 --json
orca terminal read --terminal <handle> --screen --json
```

`agent launch` 更适合启动新会话，不适合临时给已有会话发一条咨询。

## 3. `agent launch` 的注意事项

如果必须启动新会话：

```bash
orca worktree ps --json
orca agent launch --agent dsh --worktree identity:<id> --prompt "..." --json
```

- 不要猜 `path:` 选择器，先从 `worktree ps --json` 取 `identity.key`。
- 若返回 `agent_session_operation_unknown`，使用返回里的 `operationId` 原样重放一次：

```bash
orca worktree create ... --retry-launch <operationId> --json
```

- 重放仍 unknown 时，先查 `worktree ps` / `terminal list` / `agent list`。三者为空就说明没启动成功，不要继续新建。

## 4. Git Bash 的斜杠命令陷阱

在 Git Bash 中传 `--text "/effort status"` 会被 MSYS 路径转换，变成类似：

```text
E:/workbuddy/versions/.../effort status
```

解决方式：

- 用 PowerShell 调 `orca.cmd`；
- 或设置 `MSYS_NO_PATHCONV=1`；
- 或避免以 `/` 开头的字符串。

推荐 PowerShell：

```powershell
& "C:/Users/16650/AppData/Local/Programs/orca/resources/bin/orca.cmd" `
  terminal send --terminal <handle> --text "/effort status" --enter --json
```

## 5. `terminal create` 的引号陷阱

`terminal create --command "\"path/to/cmd\""` 在 PowerShell 终端里可能只被打印成字符串，不执行。

可靠做法：

```bash
orca terminal create --worktree identity:<id> --title <name> --json
```

然后：

```powershell
& ".../orca.cmd" terminal send --terminal <handle> `
  --text '& "C:/Users/.../dsh-tui.cmd"' --enter --json
```

再按一次 Enter 选择 DSH 后端。

## 6. `terminal send` 的告警

Orca 可能返回：

```text
input was accepted, but this provider cannot report delivery
```

这不一定是失败。必须再用：

```bash
orca terminal read --terminal <handle> --screen --json
```

确认屏幕上确实出现了提交内容。

不要仅凭 warning 重复发送，否则可能提交两条相同请求。

## 7. 长回复读取与屏幕检索边界

`terminal read --screen` 只保留当前屏幕内容，长回答会被截断。

处理办法：

- 让 agent 输出“压缩到 35 行以内”的最终摘要；
- 或把关键问题拆成多轮；
- 不要依赖 `--limit` 拉取已经滚出屏幕的旧终端内容。

2026-12-09 实测（详见 `docs/session-archive-2026-12-09.md`）：

- 屏幕可读，但只有 42 行尾部、归一化后约 2057 字符；
- 对“当前可见帧”的 10 条查询命中 10/10；
- 对“本次会话历史里确实出现过、但已滚出屏幕”的 10 条查询只命中 1/10，
  且那 1 条还是 token 跨行拼接造成的假阳性；
- TUI 折行会把 `humanApproved` 拆成 `humanAp` + `proved`，精确匹配失效。

结论：**屏幕只能用来确认“刚才这条消息是否送达 / 当前模型是否在生成”，
不能作为会话列表、历史或路由的检索源**。需要检索时走后台持久化索引
（Function bridge 的 `/resolve`），不要拿屏幕文本做模糊匹配。

## 8. dsh 的 reasoning effort 配置

本地代理模型 `deepseek-v4.1-flash-1017` 不支持 `high` effort。

正确做法：

- 删除 `cordis.patch.yml` 中的 `reasoning: high`；
- 不要写 `reasoning: false`，这会导致：
  ```text
  no adapter registered for provider "local-proxy"
  ```
- 删除或备份 `~/.dsh-tui/effort.json`；
- 用 `dsh-tui doctor` 验证。

## 9. 给 dsh 发“只读咨询”的推荐提示词

```text
只读咨询，不要修改文件，也不要执行任何命令。请基于当前源码/配置回答：...
```

如果涉及删除：

```text
不要执行删除，只分析删除通道、权限边界和推荐格式。
```

## 10. 推荐顺序总结

```text
orca status
→ terminal list
→ terminal read
→ terminal send
→ terminal wait tui-idle
→ terminal read
→ 必要时要求压缩摘要
```

只有在没有可用终端时，才考虑 `agent launch` 或 `terminal create`。
