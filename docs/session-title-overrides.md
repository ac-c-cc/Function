# 会话标题覆盖（title-overrides）设计

> 状态：设计定稿（已并入独立评审修正），未实施。本文只描述设计，不含代码改动。
> 基准提交：`d1c4641`（2026-12-24）。`HEAD=2cb4580` 仅多 `client.py` 5 行，下述行号对 `server.py` / `local_db.py` / `session_index.py` / `search_index.py` 均有效。

## 1. 问题与目标

DSH 会话在客户端改名后（例如改成「orca」），bridge 仍返回旧标题「查找短剧播放器自动更新位置」，于是：

- 用新名「orca」在 `/v2/sessions?query=`、v1 `/resolve`、`/v2/search` 都查不到；
- 即使按 sessionId 找到，列表/读元数据里显示的仍是旧名。

目标：本机标题覆盖，**新名可检索、展示也是新名、旧名仍可按标题检索、不回写任何 agent 事实源**。

## 2. 修改前基线（当前代码现状）

### 2.1 标题来源与展示（v1）

| 项 | 现状 |
|---|---|
| `Bridge._read_title()` | `server.py:398-434`，`@staticmethod`，五级来源：`L1` 投影 `rows.title`（406）→ `L2` `rows.titleInput.first`（408-413）→ `L3` 会话目录内 `meta.json`/`*.meta.json`（415-429）→ `L4` 解压日志标题（431-433，`_title_from_log` 436 起）→ `L5` 缺失（434） |
| `Bridge.sessions()` | `server.py:321-358`，**每次请求全量遍历**；`340-352` 组 `title`、`titleSource`、`displayTitle = title or f"untitled-{bare_id[:8]}"` |
| `Bridge.resolve()` | `server.py:465` 起；`FIELD_WEIGHTS`（89-95）：`sessionId 1.0 / title 0.95 / slugDecoded 0.82 / slug 0.80 / workspace 0.70`；`MIN_SCORE 0.55 / AMBIGUITY_GAP 0.08`（96-97）；打分用 `score_field(raw, str(value))`（514），`matchReason = f"{best_field}:{'literal' if ... else 'token'}"`（523） |
| 关键事实 | `_read_title` 不读 `SessionRecord.title`，只读投影/会话目录 → 仅改索引层不会让 v1 跟随 |

### 2.2 跨 agent 索引层

| 项 | 现状 |
|---|---|
| `SessionRecord` | `session_index.py:155-196`；`to_dict()`（176-196）输出 18 个字段，**无** `titleSource` / `originalTitle` / `titleAliases` |
| 身份约定 | `session_index.py:9`：「Identity is `(agent, canonicalId)` with aliases; **a title is never a key**」 |
| 指纹 | `_fingerprint(part)`（300）= `(size, mtime_ns, ctime_ns, location)`；不看标题、不看 override 文件 |
| 刷新 | `SessionIndex.refresh()`（714-756）：tombstone 恢复分支 736-741 无条件写；`old_fp == fp` 时 `742-744 continue`（保留旧记录）；否则 **745-748 用枚举记录整体替换**（override 会被冲掉） |
| 检索 | `SessionIndex.query()`（821-840）：只匹配 `title / canonical_id / workspace`（835-837），**不含别名** |
| 别名查找 | `SessionIndex.get()`（842-852）按 canonical + alias 精确查 |

### 2.3 数据库与派生索引

| 项 | 现状 |
|---|---|
| 载入 | `load_into_index()`（621-689）：`wire_to_field`（630-637）只映射 12 个键，未映射的 camelCase 键被 `if name in fields` 丢弃 |
| 元数据写回 | `save_meta()`（803-826）从 `self.index.records_snapshot()` 序列化；**唯一 3 个调用点**：928（ingest）、1128（on-access）、1191（refresh_agent） |
| 访问补写 | `update_on_access()`：1127 `refresh` → 1128 `save_meta` → 1129 写会话缓存 → 1146 `sync_search_index(only=[key])`（`force` 默认 False） |
| 新会话刷新 | `refresh_agent()`（1173-1197）：1190 `refresh` + 1191 `save_meta`，**不做 FTS 同步**；由 `server.py:721`（按 id 直读 miss）触发 |
| FTS5 | 版本位 `SEARCH_INDEX_VERSION = 1`（`search_index.py:33`），版本不符时 `search_candidates` 返回 None（335）→ 退化为 JSON 扫描；指纹 `_fingerprint(cache_path)` = `mtime_ns:size`（135-137），跳过判断在 198-206；`title` 来自 **`<agent>/meta.json`**（`_load_meta` 121-132、222-223）；tokens = `body + title + workspace`（230）；写列在 241-257 |
| 已知滞后 | `local_db.py:1304-1308` 注释明文：FTS 行只在正文文件变化时重写，title 会滞后于 meta.json；`sync_search_index` 异常被吞进 `searchIndex.error`（1002-1007），best-effort |
| 召回 | `search_bodies()`：`rec.title` 优先（1310-1311/1346），JSON 回退读 meta（1327-1335）；`recall.py:292` 输出 title |
| `/v2/sessions` | `server.py:1213/1216` 读内存 `bridge.index.query()`；`/v2/database/status` 读 meta 的 count |
| `--ingest-now` | `server.py:1589-1593` 独立进程：1585 `load_into_index()` + `ingest()`，**不影响常驻服务内存索引**，但会全量重写各 agent 的 `meta.json`（与常驻服务仅靠 `.write.lock` 串行） |
| 删除信号 | **`state="deleted"` 不可达**：全库只赋 `active`/`unreadable`（426/472/523/602），`server.py:725/1103` 与 `query()` 的 deleted 判断是死分支；真实信号是 `_tombstones`（750-755） |

### 2.4 修改前结论（为什么必须这样改）

1. 只覆盖 v1 → 跨 agent 三处仍显示旧名；只覆盖索引层 → v1 仍显示旧名。
2. 覆盖 `title` 后新名自然命中（权重 0.95），但旧名的**标题通道**失效；`/v2/sessions?query=` 也搜不到旧名（`query()` 不查别名）。
3. `refresh()` 与 FTS 的指纹都不看 override，变更必须显式驱动内存、meta、FTS 三处，且 FTS 必须 `force`。
4. 默认关闭时现有行为字节级不变。

## 3. 目标设计

### 3.1 权威源与格式

`<database>/title-overrides.json`（本机数据、不进 git）：

```json
{
  "version": 1,
  "overrides": {
    "dsh": {
      "<canonicalSessionId>": {
        "display": "orca",
        "originalTitle": "查找短剧播放器自动更新位置",
        "titleAliases": [],
        "updatedAt": "2026-12-24T07:00:00Z"
      }
    }
  }
}
```

- 写入用 `_atomic_json` + `_database_write_lock`（214/232）。
- **权威源是该 JSON**，`meta.json` 只是派生缓存；重放点必须覆盖全部写入路径，不能只挂启动：
  1. 启动：`load_into_index()` 之后（含 `session_index.load()` 迁移分支 703/806 之后）；
  2. `ingest()`：插在 927 `refresh` 与 928 `save_meta` **之间**；
  3. `update_on_access()`：1127 之后、1128 之前；
  4. `refresh_agent()`：1190 之后、1191 之前；
  5. `--ingest-now` 进程：同一套（否则它会用枚举标题把 meta.json 写回旧名）。
- 持久化要求：
  - `to_dict()` 必须输出 `originalTitle/titleAliases`（若走 meta 路线，FTS 只认磁盘 meta）；
  - `wire_to_field` 扩展**非必需**（启动重放可重建），但若希望重启后 meta 里也带来源，可一并扩；
  - 若采用 §3.6(d) 的“override 映射”方案，则两者都可省，只需传映射。

### 3.2 三处生效面（同源）

| 面 | 改动 |
|---|---|
| 内存 `SessionRecord` / `/v2/sessions` | 重放时 `title = display`、`titleSource = "override"`、保留 `originalTitle`/`titleAliases`；`to_dict()` 增字段；`SessionIndex.query()` 的匹配串扩到 `title + originalTitle + titleAliases`（否则 `/v2/sessions?query=旧名` 仍不通） |
| v1 `Bridge.sessions()` / `resolve()` | `_read_title` 是 `@staticmethod`，**必须让 `Bridge` 持有 override 映射**（启动加载 + POST 后更新），在 406 之前查它并标 `titleSource="override"`。三个 v1 出口（`/sessions` 1176、`/resolve` 478、status/query action 572/978）都源自 `sessions()`，改一处即全覆盖 |
| FTS5 / `/v2/search` / `/v2/recall` | tokens 并入 `originalTitle + titleAliases`（230）；`sessions.title` 列写 display；变更后 `sync_search_index(force=True, only=[key], acquire_lock=False)`；**token 组成改变必须 bump `SEARCH_INDEX_VERSION`**（33），否则老行因指纹未变永不重建 |

两条实现约束：

- `titleAliases` **不能直接塞进 `FIELD_WEIGHTS` 打分**：`resolve()` 用 `str(value)`（514），列表会被打成 `"['a', 'b']"`。`sessions()` 行里给**拼接字符串**，或 `resolve()` 特判 list。
- `matchReason` 由 523 拼出，若要输出 `titleAlias`，需在该处特判。

### 3.3 写入顺序与容错（不变量）

```text
refresh / load_into_index
  → apply_title_overrides()      ← 三处 refresh + ingest-now 都必须过这一步
  → save_meta()                  ← 从内存序列化，必须先 apply
  → 写会话缓存（on-access）
  → sync_search_index(force=True, only=[key], acquire_lock=False)
  → audit.jsonl
```

- `refresh_agent()` 目前不调 FTS（1190-1191），包装里要补上，否则 read-miss 路径会让 meta/内存与 `search.db` 分叉。
- **写锁自死锁**：override 端点若先取 `_database_write_lock` 再调 `sync_search_index`（默认 `acquire_lock=True`）会二次取文件锁 → `TimeoutError`。必须效仿 1004-1005 传 `acquire_lock=False`，`save_meta` 留在同一把锁内。
- 手工编辑 JSON 后：重启服务或调用认证端点；**`--ingest-now` 不能热生效常驻服务**（但必须参与重放，见 §3.1）。

### 3.4 删除与生命周期

- `DELETE /v2/title-overrides?agent=&id=`（full token）：删条目并走同一刷新链。
- 清理条件改为：命中 `SessionIndex._tombstones`，或显式 DELETE / `--prune-overrides`；**不要用 `state="deleted"`**（不可达）。
- 查找回退：`key` 用 canonicalId，命中失败时按 `alias_ids` 再试（`SessionIndex.get()` 842-852 已是该语义，overrides 侧要复制这条规则）。
- 只读边界：不写 `session_projcache`、不写 **DSH 会话目录内的** `meta.json`（与 `<database>/<agent>/meta.json` 同名不同物，L3 读的就是前者）、不动 `canonical_id`/`alias_ids`。

### 3.5 歧义与取舍

`titleAliases` 进检索会放宽匹配面，存在“用旧名命中已改名会话”的歧义风险。建议：别名命中分数低于 title（如 0.85），按现有 `AMBIGUITY_GAP` 参与歧义判定，不加特殊豁免。

### 3.6 评审补充：实现前必改清单

1. `/v2/sessions?query=` 需把 `originalTitle/titleAliases` 纳入匹配（`query()` 835-837 现在只有三字段）。
2. 重启/手改 JSON 后 FTS 不会收敛：重放后必须对受影响 key `force=True`，或 bump `SEARCH_INDEX_VERSION`。
3. `refresh_agent()` 写 meta 不同步 FTS（1190-1191），包装要补。
4. `--ingest-now` 独立进程必须重放 override，否则把旧名写回 meta，再同步回 FTS。
5. 枚举期改写标题的路径（如 `rec.title = seed.get("intent")`，361；cloud 快照标题）会被 refresh 整体替换覆盖 → 必须“refresh 后重放”。
6. 审计复用 `_audit()`（290-297）写 `audit.jsonl`，注意 `rotate_log_if_needed` 会轮转；不另开文件。
7. 新增校验：`agent ∈ AGENT_IDS`、`id_matches` 形态、标题长度上限（当前无现成常量，建议 200）、DELETE 不存在条目返回 404。

## 4. 验收标准

1. 覆盖 `dsh/<id>.display="orca"` 后：v1 `/resolve?q=orca`、`/v2/sessions?query=orca`、`/v2/search?query=orca` 均命中；`/v2/sessions` 与 v1 `sessions()` 的 `title` 均为 `"orca"`、`titleSource="override"`。
2. 旧名在 `/v2/sessions?query=`、`/v2/search`、v1 `/resolve` 仍能命中（别名通道）。
3. 重启后表现不变（权威源重放）；`session_projcache` 与 DSH 会话目录 `meta.json` 未被修改。
4. `POST` 后无需重启即生效；只读 token 403；非法 agent/id/超长标题 400。
5. 会话被 tombstone 或显式 DELETE 后，override 条目被清理；`audit.jsonl` 有旧→新记录且不含正文。
6. 活跃会话被 `read` 触发 `update_on_access` 后，标题不回退（refresh 替换记录的场景）；`refresh_agent` 触发后 FTS 与 meta 一致。
7. 未配置 override 时，所有既有查询/展示结果与修改前一致。

## 5. 不做的事

- 不修改任何 agent 自己的存储（DSH 投影、NDJSON、SQLite、会话目录 `meta.json`）。
- 不改 `canonical_id` / `alias_ids`，不把标题当身份键。
- 不引入独立数据库；不把 override 提交进 git；不做跨设备同步。
- 不实现模糊/语义改名建议，仅精确 id 覆盖。
