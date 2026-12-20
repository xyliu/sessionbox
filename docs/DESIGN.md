# Design Document — SessionBox 会话浏览管理工具

> 面向开发者/维护 agent 的设计说明。阅读顺序：先 §1-§2 了解全貌，
> 改代码前必读 §7（设计决策）和 §8（实现要点），扩展数据源看 §11。

## 1. 项目目标

**SessionBox**（命令行 **`sbox`**）：列出、过滤、回顾、删除、改名多种
AI 编码 agent 的会话记录，提供 Web GUI 与 CLI。
**只读原则**：工具不修改会话数据本体，删除 = 移动文件到回收站目录。

当前支持的数据源：

| source key | 工具 | 数据位置 |
|---|---|---|
| `pi` | pi coding agent | `~/.pi/agent/sessions/`（可被 `PI_CODING_AGENT_SESSION_DIR` / `--session-dir` 覆盖） |
| `antigravity-cli` | antigravity CLI（agy） | `~/.gemini/antigravity-cli/conversations/*.db` |
| `antigravity-ide` | antigravity IDE | `~/.gemini/antigravity/conversations/*.db` |
| `claude-code` | Claude Code | `~/.claude/projects/**/*.jsonl`（可被 `CLAUDE_CONFIG_DIR` / `--claude-dir` 覆盖） |
| `codex` | OpenAI Codex CLI | `~/.codex/sessions/**/*.jsonl` + `archived_sessions/`（可被 `CODEX_HOME` / `--codex-dir` 覆盖） |
| `opencode` | opencode | `~/.local/share/opencode/opencode.db`（`--opencode-dir` 覆盖数据目录） |
| `hermes` | hermes | `~/.hermes/state.db`（`--hermes-dir` 覆盖数据目录） |

能力矩阵：删除——pi/claude-code/codex/agy 支持（移入回收站）；
opencode/hermes 的会话在共享 SQLite 内，按只读原则拒绝删除。
改名——仅 pi（追加 session_info entry）；其余来源的名称由各自数据管理。

未接入：独立 gemini-cli（`~/.gemini/tmp/`）。数据层是适配器结构，
接入方法见 §11。

## 2. 架构总览

```
┌─────────────────────────────────────────────────────────────┐
│  web/index.html（单文件 SPA，vanilla JS，无外部依赖）        │
│  左侧：过滤器 + (来源,cwd) 分组会话树   右侧：会话内容渲染    │
└──────────────────────────┬──────────────────────────────────┘
                           │ fetch /api/*（同源）
┌──────────────────────────▼──────────────────────────────────┐
│  sbox.py                                                    │
│  ├─ HTTP 服务器（http.server.ThreadingHTTPServer）          │
│  │    GET  /                → web/index.html（每次从磁盘读） │
│  │    GET  /api/dirs        → 按(来源,cwd)汇总+总数         │
│  │    GET  /api/sessions    → 过滤查询（元数据列表）         │
│  │    GET  /api/session     → 单个会话 meta + entries       │
│  │    POST /api/delete      → 删除（默认回收站）            │
│  │    POST /api/rename      → 改名（pi：追加 session_info） │
│  ├─ CLI 子命令 serve/list/show/delete/rename/dirs/agentview │
│  └─ tui.py（agentview：curses 终端 TUI，对标 agy agentview）│
└──────────────────────────┬──────────────────────────────────┘
                           │
┌──────────────────────────▼──────────────────────────────────┐
│  sessions_lib.py（数据层，唯一知道存储细节的地方）            │
│  MultiStore（统一门面：路由 + 合并查询）                      │
│   ├─ PiStore（pi：JSONL 树状 entry，改名）                   │
│   │  · pi / ClaudeCodeStore / CodexStore 共用                │
│   │    _JsonlFileStore 骨架（扫描/缓存/查询/删除）           │
│   ├─ AgYStore（agy：SQLite 元数据 + transcript 内容）        │
│   └─ OpenCodeStore / HermesStore（共享 SQLite，只读，        │
│      共用 _ReadonlySqliteStore 骨架；拒绝删除/改名）         │
└─────────────────────────────────────────────────────────────┘
```

分层纪律：
- **GUI 只认两种东西**：`SessionMeta` 的 JSON（`to_dict()`）和 pi 风格
  entry 数组。任何新数据源都必须把内容归一化成 pi 风格 entry（§4），
  渲染层才能零改动复用。
- **服务器不碰文件系统细节**，只调 MultiStore 的接口。
- **存储格式知识全部封装在 sessions_lib.py**。

## 3. 文件清单

```
sessionbox/
├── sbox.py           # CLI 入口 + HTTP 服务器（~590 行）
├── sessions_lib.py   # 数据层（~1900 行）：MultiStore / 各 store / protobuf 工具
├── tui.py            # 终端 TUI（agentview，~430 行，curses）
├── web/index.html    # GUI 前端（~1030 行，HTML+CSS+JS 单文件）
├── dev/duipai.py     # 对拍验证脚本（重建假数据 + 新旧行为对比，§10.1）
├── assets/gui.png    # GUI 界面截图
├── docs/
│   └── DESIGN.md     # 本文件
├── README.md         # 用户文档
└── .gitignore        # __pycache__/, *.pyc
```

## 4. 数据源格式详解

### 4.1 pi session（JSONL）

文件：`<sessions_dir>/<cwd-slug>/<时间戳>_<session-id>.jsonl`
- `cwd-slug`：cwd 去掉前导 `/` 后把 `/ \ :` 替换为 `-`，如
  `/home/xinyunliu/workspace` → `--home-xinyunliu-workspace--`
- 第 1 行是 SessionHeader：`{"type":"session","version":3,"id":<uuid>,"timestamp":<ISO>,"cwd":<路径>}`，
  fork/clone 的会话另有 `parentSession` 字段
- 后续每行一个 entry，通过 `id`/`parentId` 组成**树**（支持分支）。
  entry type：`message`（role: user/assistant/toolResult/system/custom）、
  `compaction`、`branch_summary`、`model_change`、`thinking_level_change`、
  `usage`、`label`、`session_info`（/name 命名）、`custom`、`custom_message`、`context_edit`
- 消息 content：user 可能是纯字符串或 block 数组（text/image）；
  assistant 是 block 数组（thinking/text/toolCall/image）；
  toolResult 带 `toolName`、`isError`
- 时间：entry 级 `timestamp` 是 ISO 8601；message 内嵌 `timestamp` 是 unix 毫秒

权威参考：pi 仓库 `docs/session-format.md`。

### 4.2 antigravity 会话（SQLite + JSONL transcript）

每个会话三层存储，**缺一不可**（本工具三者都用）：

1. **会话本体** `<gemini>/<cli|ide>/conversations/<uuid>.db`（SQLite）
   - 表：`trajectory_meta`、`steps`（protobuf blob，常为空或难解析）、
     `trajectory_metadata_blob`（protobuf，**workspace 与创建时间的兜底来源**）
   - 注意 WAL 模式：可能伴随 `<uuid>.db-wal` / `.db-shm` 文件，
     删除时必须一起移动（AgYStore.delete_session 已处理）
   - 读取一律用 `file:...?mode=ro` URI 只读连接
2. **元数据** `~/.gemini/antigravity/conversation_summaries.db`
   表 `conversation_summaries`：conversation_id, title, preview, step_count,
   last_modified_time, workspace_uris（JSON 数组，元素形如 `file:///workspace`）,
   last_user_input_time 等。**同时覆盖 CLI 和 IDE 两种会话**。
   并非所有会话都有行，必须有 fallback（§5.2）。
   时间格式是 SQLite 风格 `2026-11-25 05:44:09.381764548+00:00`
   （纳秒精度），需经 `_norm_agy_time()` 规范化；零值时间 `0001-01-01` 表示无效。
3. **会话内容** `<gemini>/<cli|ide>/brain/<uuid>/.system_generated/logs/`
   - `transcript_full.jsonl` 与 `transcript.jsonl` 是**同一批记录**，但 full 不截断：
     jsonl 会把长内容压到约 4KB 并插入 `<truncated N lines>` 标记
     （bash 命令输出、文件视图、代码 diff 都会被截），full 保留完整内容。
     加载时按字节数**取更大那份**（个别会话 full 可能是旧/退化文件、更小，
     此时回退 jsonl）；再兜底 `chunks/transcript/*.jsonl`（多文件按序拼接）
   - 每行：`{"step_index":int,"source":str,"type":str,"status":str,
     "created_at":ISO8601,"content":str}`
   - type 实测：`USER_INPUT`、`SYSTEM_MESSAGE`、`RUN_COMMAND`（agent 的 Bash
     工具执行，含完整输出）、`VIEW_FILE`、`LIST_DIRECTORY`、`GREP_SEARCH`、
     `SEARCH_WEB`、`CODE_ACTION`、`ERROR_MESSAGE`、`AGENCY_TOOL_CALL`、
     `GENERIC`（旧会话的 catch-all：bash 输出/文件视图/代码 diff 都可能包在里面）等
   - content 带伪 XML 包装：`<USER_REQUEST>…</USER_REQUEST>` 是用户正文，
     `<ADDITIONAL_METADATA>…` 是系统注入的噪音（时间、打开的文档等），展示时丢弃

### 4.3 agy entry 归一化规则（`_normalize_agy_entries`）

transcript 记录 → pi 风格 entry，使 GUI/CLI 渲染器零改动复用：

| transcript type | 归一化为 | 说明 |
|---|---|---|
| 含 `USER` | `message` role=user | content 提取 `<USER_REQUEST>` 正文 |
| 含 `SYSTEM` | `message` role=system | GUI 默认折叠渲染 |
| 含 `MODEL`/`OUTPUT`/`AGENT`/`RESPONSE` | `message` role=assistant（text block） | |
| `RUN_COMMAND` | `message` role=toolResult（toolName=`bash`） | content 取 `Output:` 之后的完整输出；`exited with code ≠0` 时置 `isError` |
| `VIEW_FILE`/`LIST_DIRECTORY`/`GREP_SEARCH`/`SEARCH_WEB`/`CODE_ACTION`/`CODE_ACKNOWLEDGEMENT`/`READ_URL_CONTENT`/`AGENCY_TOOL_CALL` | `message` role=toolResult（toolName=`view_file`/`list_dir`/`grep`…） | 去 Created/Completed 头，保留正文 |
| `ERROR_MESSAGE` | `message` role=toolResult（toolName=`error`，`isError=true`） | 红色报错卡片 |
| `GENERIC` 且内容含 `exited with code` | `message` role=toolResult（toolName=`bash`） | 旧会话的 bash 执行结果；转录自带的 `<truncated N lines>` 标记行会被剥掉 |
| 其他（含 `GENERIC` 文件视图/差异、`CHECKPOINT`、`EPHEMERAL_MESSAGE` 等） | `custom_message`（customType=`agy:<type>`） | GUI 以紫色扩展消息卡片显示原文 |

判断顺序重要：SYSTEM_MESSAGE 同时含 "SYSTEM" 和 "MESSAGE"，先判 SYSTEM；
工具类先于 assistant 判断（AGENCY_TOOL_CALL 含 "AGENT" 但它是工具记录）。
entry id 形如 `agy<step_index>-<序号>`，无 parentId（线性展示）。

工具类记录在 `transcript_full.jsonl` 里都是未截断的完整输出，归一化为
toolResult 后由 GUI/CLI 的既有 toolResult 渲染器展示：长内容默认折叠，
点击 summary 展开全文。

### 4.4 claude-code 会话（JSONL）

文件：`~/.claude/projects/<cwd-slug>/<uuid>.jsonl`，每行一个 JSON：
- `type=user/assistant`：`message{role, content}` + `uuid`/`parentUuid`（树）+
  `cwd`/`sessionId`/`timestamp`。assistant content 是 block 数组
  （`text`/`thinking`/`tool_use`），`message.usage` 带 token 统计；
  **工具结果包在后续 user 消息的 `tool_result` block 里**
  （`tool_use_id` 关联，`is_error` 标记错误）
- `type=summary`（分支摘要）、`system`、`file-history-snapshot`、
  `queue-operation` 等

归一化（`_parse_claude_file`）：assistant block 直接映射
（`tool_use`→`toolCall`，`thinking`→`thinking`）；user 消息里的
`tool_result` block 拆成独立的 toolResult entry（toolName 由解析过程中
维护的 `tool_use_id→name` 表反查），剩余 text/image block 保留为 user
消息；`summary`→`custom_message`（claude:summary）；快照/队列噪音跳过；
其余未知类型→`custom_message`。meta：id 取 `sessionId`，cwd/时间取首末行。

### 4.5 codex 会话（JSONL rollout）

文件：`~/.codex/sessions/<yyyy>/<mm>/<dd>/rollout-<ts>-<uuid>.jsonl`
（`archived_sessions/` 同样扫描），每行一个 JSON：
- 首行 `type=session_meta`：payload 带 `id`/`cwd`/`git` 等
- `type=response_item`：payload.type ∈ `message`（role user/assistant，
  content 为 `input_text`/`output_text` block）、`reasoning`（summary 数组）、
  `function_call`（name + arguments JSON 字符串）、`function_call_output`
  （call_id/output）、`custom_tool_call(_output)`、`compacted`、
  `web_search_call` 等
- `type=event_msg`：`token_count`（info.total_token_usage 是**累计值**，
  取最后一个即会话总量）等；`agent_message`/`exec_*` 等事件与
  response_item 内容重复，跳过避免重复展示

归一化（`_parse_codex_file`）：message→user/assistant 文本 entry；
reasoning→assistant thinking block；function_call→assistant toolCall
block（arguments 尝试 json.loads 成对象，失败保留字符串）；
function_call_output→toolResult（toolName 由 `call_id→name` 表反查）；
compacted→compaction entry；未知→`custom_message`。meta：id/cwd 取
session_meta，token 取最后一个 token_count 事件的累计值。

### 4.6 opencode 会话（共享 SQLite）

`~/.local/share/opencode/opencode.db`：
- `session` 表：id/directory(cwd)/title/cost/tokens_*/model(JSON，键为
  `id`+`providerID`；message 表里对应的键是 `modelID`+`providerID`)/
  time_created/time_updated（**unix 毫秒**）
- `message` 表：data JSON 带 role(user/assistant)、tokens、modelID、
  parentID、time.created
- `part` 表：data JSON，type ∈ `text`/`reasoning`/`tool`/`step-start`/
  `step-finish`；**工具调用与结果一体存在 tool part 的 state 里**
  （input/output/status）

列表场景只查 session/message/part 三表的轻量聚合（消息计数、tool part
计数、每会话首条 user 消息文本，窗口函数一次查出），不碰详情。
详情（`_entries_for`）：assistant 消息的 part 映射为 thinking/text/
toolCall block，每个 tool part 额外拆出一个 toolResult entry（紧跟在
助手消息后）；step-start/step-finish 跳过。全文搜索按会话过滤
（`_session_parts`：每个会话的 part/message data 分片，逐片计数），避免
共享库下所有会话命中数相同。删除/改名拒绝（ValueError → 400）。

### 4.7 hermes 会话（共享 SQLite）

`~/.hermes/state.db`：
- `sessions` 表：id/display_name/title/cwd（**可能为 NULL**）/
  started_at/ended_at（**unix 秒**）/message_count/tool_call_count/
  input_tokens/output_tokens/model/estimated_cost_usd
- `messages` 表：role(user/assistant/tool)/content/`tool_calls`
  （OpenAI 风格 JSON 数组：function.name/arguments 字符串）/tool_name/
  timestamp（unix 秒）/reasoning/compacted

归一化：assistant 消息 = reasoning→thinking block + content→text block +
tool_calls 解析→toolCall block；tool 消息→toolResult；未知 role→
`custom_message`。compacted=1 的历史消息照常展示（不隐藏）。全文搜索
按会话过滤。删除/改名拒绝。

## 5. 数据层设计（sessions_lib.py）

### 5.1 SessionMeta（统一元数据模型）

所有来源的会话都投影为 `SessionMeta` dataclass，关键字段：

- 标识：`id`（pi=session uuid，agy=conversation uuid）、`path`（绝对）、
  `rel_path`（**跨来源寻址键**，见下）、`source`
- `rel_path` 约定：pi 为 `<sessions_dir 相对>`（以 `--<slug>--/` 开头）；
  agy 为 `<source>/conversations/<file>.db`；claude-code 为
  `claude-code/projects/<slug>/<file>.jsonl`；codex 为
  `codex/sessions/<yyyy>/<mm>/<dd>/<file>.jsonl`；opencode/hermes 为
  `<source>/session/<id>`（无文件，合成键）。各来源天然不冲突，
  MultiStore 按 rel_path 精确匹配即可跨来源路由。
- 展示：`cwd`、`created`/`updated`（ISO 字符串，字典序=时间序）、`name`、
  `first_user_text`（列表预览，agy 用 transcript 首条用户消息或 summary.preview）
- 统计：`n_messages/n_user/n_assistant/n_tool_calls/n_tool_results`、
  `total_tokens/total_cost`（agy 无此数据，恒 0）、`n_compactions`、
  `n_roots/n_branch_points`（pi 树结构）、`size_bytes`、`mtime`
- 运行时：`is_active`（解析时对照环境变量 `PI_SESSION_FILE`）、
  `q_hits`（查询时填充的搜索命中数）

`to_dict()` 是 GUI 的唯一数据契约——**改字段必须同步改 index.html**。

### 5.2 AgYStore 元数据 fallback 链

```
cwd:      summary.workspace_uris[0] 去掉 "file://"
          → 缺失: _parse_traj_blob() 从 protobuf 提取 file:/// 字符串
          → 仍缺失: ""
created:  _parse_traj_blob() 的首个合理 varint 时间戳（1.5e9~2.2e9 秒）
          → 缺失: st_birthtime（如平台支持）→ 再缺失: mtime
updated:  summary.last_modified_time（_norm_agy_time 规范化，跳过 0001 零值）
          → 缺失: mtime
name:     summary.title → None
预览:     有 transcript 时用首条 USER_INPUT 正文；否则 summary.preview
```

已知不完美：created 与 updated 来源不同（blob varint vs summary），
个别会话可能出现 created 略晚于 updated 的矛盾。属尽力而为，未强行掩盖。

### 5.3 protobuf 兜底解析（无 schema）

agy 的 `trajectory_metadata_blob` 是 protobuf。没有 .proto 文件，
用通用 wire-format 遍历器 `_pb_walk()`：
- 解析 varint/64bit/length-delimited/32bit 四种 wire type
- length-delimited 字段经 `_pb_looks_like_message()` 启发式判断后递归
  （首字节能解析为合法 tag 且可打印字节占比 >70%；≤64 字节的小块直接
  遍历，避免漏掉二进制子消息）
- 提取规则：首个落在 [1.5e9, 2.2e9] 的 varint 视为创建时间戳（秒）；
  首个 `file:///` 开头且路径字符合法的 UTF-8 字符串视为 workspace；
  两者都拿到后立即终止遍历（blob 可达数百 KB）

这是启发式，不是协议解析。误报风险已被范围过滤压制；若 antigravity
升级格式导致提取失败，表现为 fallback 到空值/mtime，不会崩溃。

### 5.4 缓存策略

- `_JsonlFileStore._cache`（pi/claude-code/codex）：key=路径，
  value=(mtime, size, meta, entries, 全文小写文本)，文件未变则复用
- `AgYStore._cache`：key=路径，value=(mtime, size, meta, tag)，tag 为
  `"light"`（未做 transcript 统计，列表场景）或 `"full"`（详情场景）；
  需要完整统计而缓存是 light 时重新加载
- `AgYStore._summaries_cache`：summaries.db 按 mtime 缓存
- `AgYStore._text_cache`：transcript 全文（搜索用）按 mtime 缓存
- `_ReadonlySqliteStore._cache`（opencode/hermes）：共享库一次扫全表，
  按 mtime+size 缓存整份 SessionMeta 列表
- 缓存无主动失效，靠 mtime+size 校验；删除/改名时 pop 对应 key
- 会话枚举统一走 `_iter_metas()`（JSONL 基类与 AgYStore 各一份），
  `scan()` 即 `list(_iter_metas())`；单个文件解析失败只告警不中断

### 5.5 删除语义

```
delete_session(ident, permanent=False)
├─ pi:             <sessions_dir>/.trash/<时间戳>__<原文件名>
├─ claude-code:    <projects_dir>/.trash/<时间戳>__<uuid>.jsonl
├─ codex:          <codex_home>/.trash/<时间戳>__rollout-*.jsonl
├─ agy:            <conversations_dir>/.trash/<时间戳>__<uuid>.db(+ .db-wal + .db-shm)
└─ opencode/hermes: 拒绝（共享 SQLite，只读原则）→ ValueError → 400
permanent=True → 直接 unlink
```

各 store 删除成功后把回收站落点记在 `_last_trash`，MultiStore 透出为
`last_trash` 属性，CLI 据此打印准确路径。

- ident 解析顺序：rel_path/path 精确匹配 → id 前缀匹配（唯一命中才行，
  多义抛 ValueError）。删除确认只解析元数据（`MultiStore.get_meta`），
  不加载会话正文
- 扫描时排除 `.trash` 目录（`_iter_files`/`_iter_dbs` 检查 `path.parts`）
- **回收站里的文件不受工具管理**，恢复=手动移回，清空=手动 rm

### 5.6 查询过滤（各 store.query 签名一致）

`cwd`（精确或前缀+`/`边界）、`since/until`（对 updated 或 created，
`date_field` 参数选择；字符串经 `parse_date_arg` 解析，`until` 补到当日
23:59:59）、`q`（大小写不敏感；pi 搜全文+name/cwd/预览，agy 搜
name/cwd/预览+transcript 全文）、`named`（True 只看有名字的）、
`sort`（updated/created × desc/asc，或 cwd）、`limit`。
MultiStore.query 额外接受 `sources`（来源 key 列表），合并后重排序、后截断 limit。

实现上各 store 的 query 不重复写过滤/排序：公共流水线收敛到模块级
`_apply_query()`（时间归一化 → `_match_filters` → 全文搜索 → `_sort_metas`
→ limit），各 store 只需提供 `search(meta, q_lower) -> 命中次数` 闭包
（搜索源的优先级各 source 自定：pi/claude/codex 先数整文件文本再退
haystack；agy 先 haystack 再退 transcript 全文；opencode/hermes 先
haystack 再退 SQL 分片计数）。流水线每处理一个 meta 都会先重置
`q_hits = 0`（缓存复用的 meta 可能带上一轮的命中数）。

会话枚举统一走 `_iter_metas()`（见 §5.4）。JSONL 文件型 store 的
rel_path 在各子类的 `_parse_file` 内由「root 相对路径 + source 前缀」
计算，`_entries_for` 无需再做前缀剥离。

## 6. 服务器与 GUI

### 6.1 HTTP 服务器（sbox.py）

- `ThreadingHTTPServer`，每请求一线程；store 在多线程下共享——
  缓存字典操作受 GIL 保护，无锁（见 §8）
- 默认只监听 127.0.0.1；`serve --host 0.0.0.0` 可开放局域网访问
- 端口占用自动 +1（最多 20 次），偏移时打印提示
- **访问令牌**：`serve` 启动时调用 `secrets.token_urlsafe(24)` 生成随机令牌
  （`--token` 指定固定值，`--no-auth` 关闭鉴权）。Handler 对每个请求
  （含静态首页）先校验令牌：query 参数 `token`、请求头 `X-Auth-Token` 或
  `Authorization: Bearer` 三种途径之一，用 `secrets.compare_digest` 常量时间
  比较；缺失/错误返回 401 JSON。前端从自身 URL 的 `?token=` 读取令牌，
  所有 fetch 通过 `X-Auth-Token` 头携带（web/index.html 的 `api()`）。
- **CSRF 防护**：请求带 `Origin` 头且与 `Host` 不一致时直接拒绝（403），
  防止恶意网页跨站调用本机/局域网服务（如 `--no-auth` 模式下的
  `/api/delete`）；非浏览器请求无 `Origin`，不受影响
- 启动时打印含令牌的地址：`0.0.0.0` 时主动探测局域网 IP 并逐行打印
  远程 URL（`_lan_ips()`：libc getifaddrs() 枚举各网卡 IPv4，默认路由
  网卡（/proc/net/route）优先，排除回环/链路本地/代理 fake-ip
  198.18.0.0/15/docker/veth/tun 等虚拟网卡；getifaddrs 不可用时兜底
  UDP connect 选路 + getaddrinfo）
- **路径解码**：`do_GET/do_POST` 先把 `self.path` 经
  `encode("latin-1") → decode("utf-8")` 还原。原因：http.server 用 latin-1
  解码请求路径，curl 发送未 percent-encode 的原始 UTF-8 中文参数时会乱码
  （浏览器总是编码，不受影响）
- 静态文件：`/` 每次请求从磁盘读 `web/index.html`——改前端无需重启服务
- 错误处理：KeyError→404、ValueError→400、其余→500，JSON `{"error": ...}`；
  500 只返回通用提示，异常细节仅打印到服务端控制台（不向客户端泄露）。
  GET/POST 共用 `_guard`（CSRF+令牌）与 `_run`（异常→JSON）两个辅助方法，
  路径分发放在 `_route_get` / `_handle_post` 中

### 6.2 API 契约

所有接口（含静态首页 `/`）都需要访问令牌：URL 的 `?token=`、请求头
`X-Auth-Token` 或 `Authorization: Bearer <token>` 三选一；缺失/错误返回
`401 {"error": "未授权：缺少或错误的访问令牌（token）"}`。

```
GET /api/dirs
  → {"dirs": [{"source","cwd","count","latest","total_bytes"}, ...], "root": "<roots_desc>",
     "total_sessions": <会话总数>, "total_tokens": <token 总数>}
  dirs 按 latest 倒序；root 是各 store 根目录的描述字符串；total_* 为全局
  统计（侧边栏 stats 两行：工作目录数 / 会话总数 + 总 token），由
  MultiStore.stats_summary() 一次 scan 聚合

GET /api/sessions?source=&cwd=&since=&until=&q=&named=1&sort=
  source 为逗号分隔的来源 key 列表（完整 key，如 antigravity-cli）
  → {"sessions": [SessionMeta.to_dict(), ...]}

GET /api/session?rel=<rel_path 或 id 前缀，需 URL encode>
  → {"meta": SessionMeta.to_dict(), "entries": [pi 风格 entry, ...]}

POST /api/delete   body: {"rel": <rel_path>, "permanent": bool}
  → {"deleted": SessionMeta.to_dict()}

POST /api/rename   body: {"rel": <rel_path>, "name": <新名称，空串清除>}
  → {"renamed": SessionMeta.to_dict()}
  pi：向 JSONL 末尾追加 session_info entry（与 pi appendSessionInfo 同构：
  8 位 hex id、parentId 挂最后一个有 id 的 entry、名称去换行并 trim）；
  agy：拒绝（ValueError → 400，名称由其数据库管理）
```

### 6.3 GUI 结构（web/index.html）

单文件 SPA。全局状态：

```js
state = {
  sessions: [],          // 当前过滤结果（SessionMeta dict 数组）
  selectedRel: null,     // 选中会话的 rel_path（跨过滤保持高亮）
  selectMode: false,     // 批量选择模式
  checked: Set<rel>,     // 批量选择集合
  collapsedCwds: Set,    // 折叠的分组 key（"source\u0000cwd"）
}
```

数据流：
```
loadDirs()   → /api/dirs   → cwd 下拉（跨来源合并计数）+ stats 两行
                             （工作目录数 / 会话总数 + 总 token）
loadSessions()→ /api/sessions?（五个过滤器参数）→ state.sessions → renderTree()
renderTree() → 按 (source,cwd) 分组渲染；组头=徽章+路径+计数（可折叠）；
               条目=标题（name 或预览）+元信息行+悬停删除按钮
selectSession(rel, el) → /api/session?rel= → renderHeader(meta) + renderEntries(entries)
deleteSession(s) → confirm → POST /api/delete → 刷新 dirs+sessions
renameSession(s) → prompt → POST /api/rename → 刷新 dirs+sessions（选中时重拉详情）
```

关键交互细节（改 UI 时别弄丢）：
- **竞态保护**：`sessionReqSeq` 单调递增 + `AbortController`。新点击取消旧
  fetch 请求，且旧响应即使到达也因 seq 过期被丢弃。长会话渲染另有
  `renderToken`：点击即作废旧渲染（含分批渲染中途），新旧响应双层防御
- **选中高亮**：点击元素直接传入 `selectSession` 加 `selected` 类；
  `renderTree` 重渲染时按 `state.selectedRel` 恢复高亮（切过滤器不丢选中态）
- **选择模式**：`selectSession` 开头 `if (state.selectMode) return`——
  选择模式下点条目只切换 checkbox，不打开会话
- **分批渲染**：长会话 entries 按 BATCH=400 分批插入，每批之间让出主线程
  并更新进度，避免冻结 UI
- **截断**：`MAX_BLOCK=30000` 字符，超长的工具输出/参数/thinking 截断显示，
  防浏览器卡顿；`blockContent()` 统一处理
- **渲染安全**：所有动态文本经 `esc()`；markdown 渲染是先 esc 再替换的
  极简实现（标题/代码块/表格/列表/引用/链接/粗斜体/行内代码/自动链接），
  不引入外部库
- **选中复制**：copy 事件拦截选区内的 `.msg-body.md` 块，剪贴板同时写入
  `text/html`（内联样式的富文本）与 `text/plain`（markdown 原文，存于
  `mdSourceList`）
- 搜索框 300ms debounce；其余过滤器 change 即时生效
- 来源徽章样式类：`.src-badge.src-<source>`，`SOURCE_LABELS` 常量与后端
  source key 的映射要一致（sbox.py 中有一份同名常量，两处需同步）
- `?perf=1`：右下角悬浮显示 rAF 帧率 + longtask 统计，诊断滚动卡顿用

### 6.4 CLI

```
serve  [--host --port --token --no-auth --no-browser <dir-opts>]
list   [--cwd --since --until -q --named --source --sort --json <dir-opts>]
show   <session> <dir-opts>
delete <session> [--permanent --yes] <dir-opts>
rename <session> <name> <dir-opts>
dirs   <dir-opts>
agentview <dir-opts>          # 交互式终端 TUI（需 TTY）

dir-opts = --session-dir --gemini-dir --claude-dir --codex-dir
           --opencode-dir --hermes-dir
```

`--source` 用短标签（pi/agy-cli/agy-ide/claude/codex/opencode/hermes），
经 `SOURCE_KEYS` 映射为完整 key。
show 的内容摘要循环只识别 pi 风格 entry 类型；归一化后的 message
能正常显示，`custom_message`（未知类型兜底）在 CLI 中静默跳过（GUI 会显示）。
CLI 各子命令对 store 调用的错误出口统一走 `_store_call()`（KeyError/ValueError
→ 打印错误并退出）；delete 用 `MultiStore.get_meta()` 只解析元数据做确认，
不加载会话正文。

### 6.5 终端 TUI（tui.py，agentview 子命令）

对标 antigravity CLI 的 `agy agentview`：在终端里交互式浏览/过滤/查看/
管理多 agent 会话，无需浏览器。与 Web GUI 共享同一数据层
（`MultiStore.query` / `get_session` / `delete_session` / `rename_session`），
entry 渲染复用归一化后的 pi 风格结构。**零第三方依赖**：只用 Python
标准库 `curses`。

结构：
```
tui.py
└── Tui 类
    ├─ run()                    # curses.wrapper 入口
    ├─ _main_loop(stdscr)       # 主循环：draw → getch → handle_key
    ├─ _reload()                # 按当前过滤器重查 MultiStore.query
    ├─ 列表视图 _draw_list / _draw_list_row
    ├─ 详情视图 _draw_detail / _build_line_map / _line_entry_at /
    │           _ensure_line_visible / _entry_lines / _entry_lines_full / _wrap
    ├─ _draw_statusbar          # 底部状态栏（快捷键提示 / 输入 / 确认）
    └─ 按键处理 _handle_list_key / _handle_detail_key /
              _handle_input_key（搜索/改名）/ _handle_confirm_key（删除确认）
```

设计要点：
- **两个视图**：list（分组会话列表 + 过滤器）与 detail（会话内容浏览）。
  `Esc` 在 detail 返回列表，在 list 退出。
- **详情视图：行级光标 + 行级滚动**。这是本次升级的核心——展开一个长
  entry（如大段 toolResult / bash 输出）后，内容超出一屏时，j/k 可以
  **逐行**浏览其内部内容并自动翻屏，而不是只能跳到下一个 entry。
  实现：`_build_line_map()` 把每个 entry 按展开/折叠状态渲染为显示行
  数组 `[(entry_index, 文本), ...]`（展开的占多行、折叠的占 1 行，带缓存，
  宽度/展开态/entries 变化时重建）；`line_cursor` 是高亮**行号**（不是
  entry 下标），j/k/PgUp/PgDn/Home/End 都在行级移动；`_ensure_line_visible()`
  保证高亮行落在可视区 `[entry_scroll, entry_scroll+visible)` 并推进滚动。
  展开/折叠/删除/改名作用于 `line_cursor` 所在 entry（`_line_entry_at` 反查）；
  展开/折叠后强制重建行映射并把光标定位到该 entry 首行，避免错位。
  进度条显示高亮行所在 entry 序号 / 总 entry 数。
- **entry 渲染**：复用 `_format_entry` 的思路但适配终端——折叠态单行摘要
  （assistant 显示 text 摘要 + tool 标记，toolResult 显示工具名 + 内容预览），
  展开态（Enter/空格）多行完整内容（text/thinking/toolCall 参数/toolResult
  全文），用 `_wrap` 按终端宽度折行。pi 特有类型（compaction/branch_summary/
  model_change/session_info/label/usage/thinking_level_change/context_edit/
  custom/custom_message）都有对应渲染分支。
  注意：`_safe()` 必须保留 `\n`/`\t`（只替换其它控制符），否则 `_wrap`
  无法按换行分行，多行内容会挤成一行。
- **过滤器**：`/` 全文搜索、`s` 循环来源过滤（全部→pi→agy-cli→…→全部）、
  `c` cwd 前缀、`n` 仅命名、`S` 切换排序、`g` 清除全部。过滤状态存在 Tui
  实例字段，`_reload()` 调 `MultiStore.query` 重查。
- **删除/改名**：与 CLI 语义一致——删除默认移入回收站（确认弹窗只接受
  明确的 y/p/n/Esc，**Enter 不触发删除**防误按），改名仅 pi（追加
  session_info）。操作后 `_reload()` 刷新列表。
- **TTY 检测**：`cmd_agentview` 检查 `stdin/stdout.isatty()`，非交互环境
  （管道/重定向）提示改用非交互子命令，避免 curses 在伪终端下异常。
- **EOF 兜底**：`getch()` 返回 -1（stdin EOF）时退出主循环，`endwin()`
  包 try/except 防 `curses.error`。
- **颜色（对标 agy agentview 的友善配色）**：语义化颜色体系——前景色区分
  语义，背景仅用于状态栏，避免刺眼。来源徽章各用专属前景色（pi 蓝 /
  agy-cli 黄 / agy-ide 品红 / claude 绿 / codex 青 / opencode 红 / hermes 白），
  一眼区分来源；详情视图按角色着色（user 亮青 / assistant 绿 / toolResult
  黄 / thinking 品红 / 系统事件暗灰）；统计数字/cwd/表头用暗灰降级不抢戏；
  命名会话用亮色、预览用暗灰；活动会话绿点 ●。选中行用**亮青前景 +
  下划线 + 粗体**（柔和高亮，不改变背景色，避免青底黑字刺眼）。列表行
  用 `_addspans` 分段着色（ID/来源/时间/统计/名称各自独立颜色）。实现：
  `_init_colors` 定义语义颜色对（PAIR_* 常量），`_pair(num, bold, dim,
  underline)` 构造属性，`_sel_attr()` 统一选中行样式。`curses.has_colors()`
  不可用时 `_pair` 降级为粗体/暗体/下划线组合（单色终端仍可用）。

与 GUI 的关系：TUI 是 GUI 的终端补充，不替代。两者共享数据层与归一化
规则，渲染各自独立（GUI 用 HTML/markdown，TUI 用 curses 纯文本）。

## 7. 设计决策记录（为什么这样做）

1. **零依赖单文件前端**：目标环境不保证有 npm/网络，浏览器兼容面最大化。
   代价是不能用组件框架，状态管理靠一个全局 state 对象——当前规模（<1100 行）够用。
2. **归一化到 pi entry 而非新建渲染分支**：agy transcript 在数据层转成
   pi 风格 entry，GUI/CLI show 完全复用。新数据源照此办理（§11）。
3. **删除默认回收站**：会话是不可再生数据（pi 文档也建议 trash）。
   `--permanent` 才真删；GUI confirm 弹窗明示。
4. **启发式 protobuf 解析而非引入 protobuf 库**：无 schema 文件，正规解析
   不可能；只需从中捞两个字段（时间戳、workspace），通用 wire-format
   遍历 + 范围过滤足够，且不为一个边缘 fallback 引入第三方依赖。
5. **元数据以 .db 文件存在性为准，而非 summaries 行**：summaries 可能缺行
   或残留孤儿行（本体已删）。以文件扫描为主、summaries 做 enrichment，
   孤儿行自然被忽略，删除也无需写回对方的数据库（避免破坏 agy 自身状态）。
6. **is_active 用 `PI_SESSION_FILE` 环境变量判断**：工具通常跑在 pi 会话内，
   该变量指向当前会话文件；GUI 对活动会话加绿点标记和删除警告，
   防止删掉正在使用的会话。
7. **时间统一 ISO 8601 UTC 字符串**：字典序=时间序（排序零成本），
   GUI `new Date(iso)` 直接解析。SQLite 纳秒格式在数据层就规范化掉。

## 8. 实现要点（改动前必读）

1. **ISO 日期比较用字符串比较**（`_sort_metas`、GUI `latestOf` 的 reduce）。
   不要用 `Math.max(...dates)`——Math.max 把参数强转数字得 NaN，后续
   `.localeCompare` 抛 TypeError，整个树渲染中断。
2. **会话详情请求必须防竞态**：先点大会话再快速点另一个，旧响应迟到会
   覆盖新内容。会话文件可以很大（MB 级），窗口真实存在。修复 =
   AbortController + seq 守卫 + renderToken（§6.3），三者缺一不可。
3. **http.server 路径是 latin-1**：直接 `urlparse(self.path)` 解析
   非 ASCII 查询参数会乱码。必须 `encode("latin-1")→decode("utf-8")`
   还原（§6.1）。
4. **stdout 缓冲**：serve 模式的 print 要 `flush=True`，否则管道/重定向
   下日志不可见，误以为服务没起来。
5. **删除测试只用假数据**：测试删除一律用
   `MultiStore.create(session_dir=…, gemini_dir=…)` 指向 /tmp 假目录
   （§10 有现成套路），绝不拿真实会话试删。
6. **多线程共享 store**：ThreadingHTTPServer 下多线程调 store 方法。
   当前安全的原因：缓存是 dict，CPython GIL 保证单操作原子性；
   没有"迭代缓存同时修改"的代码路径。**如果将来加缓存淘汰/后台刷新，
   必须加锁或改用不可变快照**。
7. **agy 的 -wal/-shm 文件**：SQLite WAL 模式的伴生文件可能非空。
   删除只搬 .db 会导致会话"复活"（agy 从 wal 恢复）。删除时必须一起
   移动（AgYStore.delete_session 已处理），新数据源注意同类问题。
8. **summaries.db 缺行是常态**：不要假设每个 .db 都有 summary；
   也不要反过来用 summaries 行驱动列表（会有孤儿）。
9. **GUI 数据契约**：`SessionMeta.to_dict()` 和 entry 结构是前后端唯一
   契约。增删字段时同步检查 index.html 的 renderHeader/renderSessionItem/
   renderTree/renderEntry；`SOURCE_LABELS` 在 sbox.py 与 index.html 各有一份，
   需同步。

## 9. 安全与边界

- **路径穿越防护**：`get_session`/`delete_session` 的 ident 只与 scan
  结果中的 rel_path/绝对路径/id 前缀做匹配，命中后使用 scan 得到的
  路径操作——用户输入永远不会被直接拼接成文件系统路径。
  新增 API 时保持这个原则。
- **只读外部数据**：对 agy 的 SQLite 一律 `mode=ro` URI 连接；
  永不写对方的任何文件（删除=移走自己的副本，回收站也在其目录内）。
- **仅监听 127.0.0.1（默认）**：数据含完整对话内容，不对外暴露。
  需要局域网访问时显式 `--host 0.0.0.0`，并用启动时生成的随机令牌
  保护（§6.1）：令牌每次启动更换、常量时间比较、不放盘。
  除非 `--no-auth`，否则静态首页与所有 API 都要令牌。
- **HTML 注入**：前端所有动态内容经 `esc()`；markdown 渲染先转义后替换。
- 删除活动会话只是弹警告不阻止（pi 可能仍在写该文件；移走文件后
  pi 的行为由其自身决定，工具不干预）。

## 10. 测试指南

无单元测试框架（保持零依赖）。三层验证套路。

### 10.1 对拍：`dev/duipai.py`（数据层改动必跑）

每次改 sessions_lib / 数据解析代码后，用对拍脚本验证新旧两版行为一致：

```bash
# 先留一份旧版 lib（git HEAD）
mkdir -p /tmp/sessionbox_old && git show HEAD:sessions_lib.py > /tmp/sessionbox_old/sessions_lib.py
python3 dev/duipai.py snapshot /tmp/sessionbox_old old    # 旧版快照
python3 dev/duipai.py snapshot . new                    # 新版快照（. = 当前目录）
python3 dev/duipai.py diff old new                      # 必须输出"对拍通过"
```

脚本在 `/tmp` 下重建全 6 来源的假数据（pi / agy / claude-code / codex /
opencode / hermes），覆盖读路径（query / get_session / 全文搜索）与写路径
（delete → 回收站、回收站不再被 scan），并做字段归一化（文件 mtime、agy
birthtime 派生时间每次重建都变，替换为占位符）。其余字段必须逐字节一致。
只读冒烟用 `python3 dev/duipai.py smoke .`。绝不拿真实目录做删除测试。

### 10.2 数据层冒烟（python3 -c / heredoc）

```python
from sessions_lib import MultiStore
store = MultiStore.create()                      # 真实数据（只读安全）
print(len(store.scan()))                         # 总数
print(store.query(sources=["antigravity-cli"]))  # 来源过滤
meta, entries = store.get_session("<id前缀>")     # 详情归一化
```

### 10.3 删除/写入类测试：假数据目录（dev/duipai.py 已覆盖）

```python
fake = Path("/tmp/fake-gemini")  # 构造假 conversations/ + brain/transcript
store = MultiStore.create(session_dir="/tmp/fake-sessions", gemini_dir=str(fake))
store.delete_session("<id>")     # 验证 .trash 内容；绝不拿真实会话试删
```

### 10.4 GUI 端到端：headless Chromium + CDP

系统有 chromium 时可用 Node 脚本驱动：

```
chromium --headless=new --no-sandbox --remote-debugging-port=9333 <url>
→ WebSocket 连 /json 返回的 webSocketDebuggerUrl
→ Runtime.enable + Log.enable 捕获 JS 异常/console 错误
→ Runtime.evaluate 模拟点击/改过滤器/断言 DOM
```

改 GUI 后建议重跑的关键场景：
- 列表渲染数量、分组徽章、来源过滤
- 点击会话 → header/entries 更新、selected 高亮=1
- 竞态：Fetch.enable 拦截第一个 /api/session 请求延迟返回假数据，
  断言最终显示仍是后点击的会话
- 删除按钮：先覆写 `window.confirm = () => false` 再点，验证弹窗内容且不误删
- JS 语法快速检查：抽出 `<script>` 内容 `node --check`

### 10.5 CLI 冒烟

```bash
python3 sbox.py list --source agy-cli
python3 sbox.py dirs
python3 sbox.py show <agy-id前缀>
```

### 10.6 TUI 冒烟（agentview）

TUI 需要真实 TTY，用 `script` 模拟终端驱动按键验证渲染与交互：

```bash
# 基本启动 + 退出（q）
timeout 5 script -qec "python3 sbox.py agentview" /dev/null <<< $'q'

# 导航 + 进入详情 + 返回 + 退出
timeout 5 script -qec "python3 sbox.py agentview" /dev/null <<< $'jj\n\n\x1bq'

# 搜索 / 来源过滤 / 删除确认（n 取消，不真删）
timeout 5 script -qec "python3 sbox.py agentview" /dev/null <<< $'/refactor\nq'
```

要点：
- 非 TTY（管道/重定向）下 `cmd_agentview` 应报错退出，不进入 curses。
- 删除确认按 `n` 取消，绝不拿真实会话试删；要测删除用假数据目录
  （`--session-dir /tmp/... --gemini-dir /tmp/...`）。
- `script` 模拟下 stdin 提前 EOF 会导致 `getch()` 返回 -1，主循环应
  安全退出（已处理），`endwin()` 包 try/except 防报错。
- 渲染验证：列表行含来源/时间/统计/名称，详情视图含 entry 摘要，
  状态栏含快捷键提示，计数（如 1/496）正确。

## 11. 扩展指南：接入新数据源

以新数据源（假设 key 为 `gemini-cli`）为例：

1. **sessions_lib.py 新增 `XxxStore` 类**，镜像现有 store 的公开接口：
   `scan() -> list[SessionMeta]`、`query(…)`（同签名）、
   `get_session(ident) -> (meta, entries)`、`_entries_for(meta)`、
   `delete_session(ident, permanent)`、`dirs_summary()`。
   若存储是「每行一个 JSON 的文件树」，直接继承 `_JsonlFileStore`：
   基类已默认递归扫描 root 下 *.jsonl（`_iter_files`），通常只需实现
   `_parse_file`（root 非整棵树的子类才覆盖 `_iter_files` 限定子目录，
   如 CodexStore）；JSONL 逐行解析统一用 `_iter_json_records()`，
   公共 meta 骨架用 `_jsonl_base_meta()`。`PiStore` 是最小子类的现成范本
   （还额外实现了 rename）；
   若是共享 SQLite（只读），参照 OpenCodeStore/HermesStore（继承
   `_ReadonlySqliteStore`，实现 `_scan_db`/`_session_parts`/`_entries_for`），
   delete/rename 抛 ValueError
2. **meta 投影**：填 SessionMeta 全字段；`source` 用新 key；
   `rel_path` 保证与其他来源不冲突（建议 `<source>/…` 前缀）
3. **内容归一化**：把原生格式转成 pi 风格 entry（§4 的规则），
   未知类型用 `custom_message` 兜底——GUI 无需改动
4. **MultiStore.create()** 注册新 store（按目录/文件存在性决定是否启用，
   支持 CLI 目录覆盖参数与环境变量兜底）
5. **前端**：`filter-source` 下拉加 option、`SOURCE_LABELS` 加映射、
   CSS 加 `.src-badge.src-<key>` 颜色；其余自动生效
6. **CLI**：`--source` choices 加短标签、`SOURCE_LABELS/SOURCE_KEYS` 同步；
   `_add_dir_opts` 加目录覆盖参数并在 `_make_store` 传递
7. **测试**：按 §10 三层套路各跑一遍；删除测试必须用假目录

## 12. 性能特征

- scan 全量：pi 96 会话/20MB ≈ 0.12s；agy 6 会话 ≈ +0.02s。首次请求
  （/api/sessions 或 /api/dirs）触发全量 scan，之后命中缓存
- agy 列表/汇总场景（`with_transcript=False`）只查 summaries.db，
  不触碰 transcript（agy 全量 transcript 可达数百 MB）；transcript
  仅在打开详情或全文搜索时读取
- 单会话详情：agy 读 transcript（KB~MB 级）现解析；pi 走缓存 entries
- 大响应风险：活动会话的 /api/session 可达 MB 级（含完整 system prompt）。
  GUI 已用竞态保护+分批渲染+截断兜底；若未来更慢，可考虑 entries 分页或
  按需剥离 system 消息（当前未做）
- 前端渲染：单会话数百 entries 无压力；极端大会话依赖 MAX_BLOCK 截断
