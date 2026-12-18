<!-- agent-autopush:begin -->
## 会话结束前：提交并推送

本工作区已绑定 GitHub 仓库 `ac-c-cc/Function`（分支 `main`，remote `origin`）。

每次会话结束前，如 `git status` 有未提交变更：

1. `git add -A && git commit -m "<简述本次变更>"`
2. `git push`（首次或无 upstream 时 `git push -u origin main`）
3. push 被拒（落后远端 / 冲突）时不要 force push，报告用户处理。

标识文件：`.agent-autopush.json`（本机标识，已排除出 git）。
<!-- agent-autopush:end -->
