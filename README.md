# SessionBox — 多 agent 会话浏览与管理工具

**SessionBox**（命令行 **`sbox`**）：列出、过滤、回顾、删除、改名 pi、
antigravity（agy CLI / IDE）、claude-code、codex、opencode、hermes 的会话，
带 Web GUI。零第三方依赖，只用 Python 标准库，可离线使用。

## 支持的数据源

| 来源 | 存储位置 | 格式 |
|---|---|---|
| **pi** | `~/.pi/agent/sessions/<cwd-slug>/<时间戳>_<id>.jsonl` | JSONL 树状 entry |
| **antigravity CLI**（agy） | `~/.gemini/antigravity-cli/conversations/<uuid>.db` | SQLite + brain transcript |
| **antigravity IDE** | `~/.gemini/antigravity/conversations/<uuid>.db` | SQLite + brain transcript |
| **claude-code** | `~/.claude/projects/<cwd-slug>/<uuid>.jsonl` | JSONL（每行一个 JSON） |
| **codex** | `~/.codex/sessions/<年>/<月>/<日>/rollout-*.jsonl`（含 archived_sessions） | JSONL（session_meta + response_item） |
| **opencode** | `~/.local/share/opencode/opencode.db` | SQLite（session/message/part 表） |
| **hermes** | `~/.hermes/state.db` | SQLite（sessions/messages 表） |

**只读原则**：本工具不修改各 agent 自身数据；删除 = 移动文件到回收站。
各来源的会话内容都归一化为 pi 风格 entry，由同一套渲染器展示。

- **删除**：pi / agy / claude-code / codex 支持（默认移入回收站）；
  opencode / hermes 的会话在共享 SQLite 数据库内，拒绝删除（请在各自工具内管理）。
- **改名**：仅 pi 支持——向会话 JSONL 末尾追加一条 `session_info` entry
  （与 pi 的 `/name` 命令完全同构，不改动任何现有内容，不影响 pi 自身的
  会话管理）；其余来源的名称由各自数据管理。
- **目录覆盖**（各子命令通用的 CLI 选项）：`--session-dir`（pi，默认
  `~/.pi/agent/sessions`，也可用环境变量 `PI_CODING_AGENT_SESSION_DIR`）、
  `--gemini-dir`（默认 `~/.gemini`）、`--claude-dir`（默认
  `$CLAUDE_CONFIG_DIR` 或 `~/.claude`）、`--codex-dir`（默认 `$CODEX_HOME`
  或 `~/.codex`）、`--opencode-dir`（默认 `~/.local/share/opencode`）、
  `--hermes-dir`（默认 `~/.hermes`）。

### antigravity 会话说明

元数据（标题/预览/工作目录/步数）读自
`~/.gemini/antigravity/conversation_summaries.db`（缺失时从 .db 内的
trajectory protobuf blob 兜底解析）；会话内容读自
`brain/<conv-id>/.system_generated/logs/`——`transcript_full.jsonl`（不截断）
与 `transcript.jsonl`（长内容压缩到约 4KB）是同一批记录，按字节数取更大
那份，再兜底 `chunks/transcript/*.jsonl`。bash 命令、文件视图、代码 diff
等工具记录归一化为**可展开的工具结果卡片**，展开可见完整未截断内容。

## 快速开始

> **让 `sbox` 命令可用（可选，一次性）**：`sbox.py` 是自带 shebang 的可执行
> 脚本，软链到 PATH 后即可直接敲 `sbox`：
>
> ```bash
> mkdir -p ~/.local/bin && ln -sf "$PWD/sbox.py" ~/.local/bin/sbox
> ```
>
> 若 `~/.local/bin` 不在 PATH，可将下面这一行加入 `~/.bashrc` / `~/.zshrc`：
> `alias sbox='python3 /绝对路径/sbox.py'`

```bash
# 启动 Web GUI（自动打开浏览器，默认 http://127.0.0.1:8765，随机生成访问令牌）
python3 sbox.py serve
```

**访问令牌**：`serve` 每次启动随机生成令牌，打印出的访问地址已自动带
`?token=…`。所有请求都必须携带令牌（URL `?token=`、请求头 `X-Auth-Token`
或 `Authorization: Bearer`），缺失或错误返回 401。`--token <值>` 可指定
固定令牌，`--no-auth` 关闭鉴权（仅限本机）。

**局域网远程访问**：`python3 sbox.py serve --host 0.0.0.0` 监听所有网卡，
启动时额外打印本机各网卡的局域网地址（含令牌）。把带令牌的地址发给同一
网络内的机器，浏览器直接打开即可。默认仍只监听 127.0.0.1（本机）。

GUI 界面：

![SessionBox GUI 截图](assets/gui.png)

- **左侧**：会话树，按（来源, 工作目录）分组，组头有来源徽章
  （pi / agy-cli / agy-ide / claude / codex / opencode / hermes）；过滤器：
  来源下拉、工作目下拉（含会话数）、时间范围、全文搜索（搜索会话内容/
  名称/路径；agy 会话搜 transcript 原文）、"仅命名"过滤。
- **右侧**：选定会话的完整内容——会话头部（来源徽章、名称、cwd、时间、
  模型、统计、token/费用）+ 消息流。用户/助手文本支持 markdown 渲染
  （标题、表格、代码块、嵌套/有序/任务列表、引用、链接与裸 URL 自动链接，
  零依赖实现）；thinking/工具调用参数/工具结果可折叠，超长内容截断
  （30000 字符）。
- **选中复制**：选中渲染内容 Ctrl+C 后，剪贴板同时携带两种格式——粘到
  富文本编辑器得到带样式的富文本；粘到纯文本编辑器得到 **markdown 原文**。
- **删除**：悬停会话点 🗑，或"选择"模式批量删除。默认移入回收站
  （pi: `sessions/.trash/`；agy: `conversations/.trash/`），不是直接永久
  删除。当前活动会话有绿色 ● 标记和删除警告。
- **改名**（pi 会话）：会话详情页点 ✏️ 改名，留空清除名称。

## CLI 用法

```bash
# 启动 Web GUI（随机令牌，自动打开浏览器）
python3 sbox.py serve
python3 sbox.py serve --host 0.0.0.0      # 局域网内其它机器凭令牌访问
python3 sbox.py serve --token mytoken     # 用固定令牌（URL 安全字符）
python3 sbox.py serve --no-auth           # 关闭令牌鉴权（仅限本机）
python3 sbox.py serve --no-browser        # 不自动打开浏览器

# 列出会话（支持过滤）
python3 sbox.py list
python3 sbox.py list --source agy-cli                 # 只看 antigravity CLI
python3 sbox.py list --cwd ~/workspace/rocm_devel     # 按工作目录（前缀匹配）
python3 sbox.py list --since 2026-12-01 --until 2026-12-15
python3 sbox.py list -q 显存                          # 全文搜索（跨来源）
python3 sbox.py list --named                          # 只看命名会话
python3 sbox.py list --sort created_desc              # 排序方式
python3 sbox.py list --json                           # JSON 输出

# 按目录汇总（带来源）
python3 sbox.py dirs

# 查看会话内容摘要（id 前缀或文件路径，跨来源查找）
python3 sbox.py show 01a282a3

# 删除会话（交互确认后移入回收站）
python3 sbox.py delete 01a282a3
python3 sbox.py delete 01a282a3 --yes
python3 sbox.py delete 01a282a3 --permanent --yes     # 永久删除

# 给会话改名（仅 pi；追加 session_info entry，与 pi 的 /name 同构）
python3 sbox.py rename 01a282a3 "新名称"              # 空字符串清除名称

# 交互式终端 TUI（对标 agy agentview）：浏览/过滤/查看/管理会话
python3 sbox.py agentview
```

## 终端 TUI（agentview）

`sbox agentview` 是一个**交互式终端界面**，对标 antigravity CLI 的
`agy agentview`——在终端里直接浏览、过滤、查看、管理多 agent 会话，
无需打开浏览器。与 Web GUI 共享同一数据层，零第三方依赖（只用 Python
标准库 curses）。

```
┌ SessionBox · agentview ──────────────────────────────────────┐
│ ID        来源       最后活动                消息    工具    tokens  名称 / 预览 │
│ 01a29199  pi       2026-12-20 04:07    47    24    725223  我今天发现 …  │
│ 369765d1  agy-cli  2026-12-19 07:24     0     0         0                      │
│ …                                                            │
│ 1/496                                                          │
│ j/k 移动 · Enter 打开 · / 搜索 · s 来源 · d 删除 · r 改名 · q 退出 │
└──────────────────────────────────────────────────────────────┘
```

**两个视图**：
- **列表视图**：按（来源, cwd）分组的会话列表，显示来源、ID、最后活动、
  消息/工具/tokens 统计、名称或首条消息预览；活动会话带 ● 标记。
- **详情视图**：选中会话后进入，浏览归一化后的 entry（用户/助手/
  工具调用/工具结果/thinking/compaction/model_change 等）。**行级光标 +
  行级滚动**：展开一个长 entry（如大段工具输出）后内容超出一屏时，
  `j`/`k` 可逐行浏览其内部内容并自动翻屏；Enter/空格 展开/折叠当前
  entry，Esc 返回列表。

**按键**：

| 键 | 列表视图 | 详情视图 |
|---|---|---|
| `j` / `↓` / `k` / `↑` | 移动选中 | 逐行移动（展开的长 entry 内可逐行浏览） |
| `Enter` | 打开会话 | 展开/折叠当前 entry |
| `空格` | — | 展开/折叠当前 entry |
| `PgUp` / `PgDn` | 翻页 | 按行翻页 |
| `Home` / `End` | 首/末条 | 首/末行 |
| `/` | 全文搜索（跨来源） | — |
| `s` | 循环来源过滤（全部→pi→agy-cli→…） | — |
| `c` | 按 cwd 前缀过滤 | — |
| `n` | 切换“仅命名” | — |
| `S` | 切换排序方式 | — |
| `g` | 清除所有过滤 | — |
| `d` | 删除（确认移入回收站 / `p` 永久） | 删除当前会话 |
| `r` | 改名（仅 pi） | 改名当前会话 |
| `Esc` | 退出 | 返回列表 |
| `q` | 退出 | 退出 |

> 需要交互式终端（TTY）。在管道/重定向下会提示改用 `list`/`show` 等非交互
> 子命令。删除默认移入回收站（与 CLI `delete` 一致），确认弹窗按 `y` 删除、
> `p` 永久删除、`n` 取消。

**配色**（对标 agy agentview 的友善风格）：语义化颜色——来源徽章各用专属
色（pi 蓝 / agy-cli 黄 / claude 绿 / codex 青 / opencode 红 / …），详情视图
按角色着色（user 亮青 / assistant 绿 / 工具结果黄 / 系统事件暗灰），统计
数字与 cwd 用暗灰不抢戏，选中行用亮青前景 + 下划线柔和高亮。单色终端
自动降级为粗体/暗体/下划线。

`--source` 取值：`pi` / `agy-cli` / `agy-ide` / `claude` / `codex` /
`opencode` / `hermes`。

## 文件结构

```
sessionbox/
├── sbox.py           # CLI 入口 + 内置 HTTP 服务器
├── sessions_lib.py   # 数据层：MultiStore 统一门面 + 各来源 store
│                     #   （PiStore / AgYStore / ClaudeCodeStore / CodexStore /
│                     #     OpenCodeStore / HermesStore）
├── tui.py            # 终端 TUI（agentview 子命令，curses 实现）
├── web/
│   └── index.html    # GUI 前端（单文件，无外部依赖）
├── docs/
│   └── DESIGN.md     # 设计文档（开发/维护用）
├── assets/
│   └── gui.png       # GUI 界面截图
└── dev/
    └── duipai.py     # 对拍验证脚本（开发者用，见 docs/DESIGN.md §10）
```

## 说明与限制

- 删除默认进回收站（pi/claude-code/codex/agy），手动清空对应 `.trash`
  目录才会真正释放空间；回收站里的文件不受本工具管理，恢复 = 手动移回。
- agy 会话的 token/费用统计不可得（存储中无此信息），显示为 0；
  opencode / hermes 有完整 token/费用统计；codex 从 token_count 事件取
  累计值；claude-code 从 assistant 消息的 usage 累加。
- hermes 部分会话无 cwd（存储中为 NULL），分组时显示为空。
- agy 的 transcript 归一化：USER→用户、SYSTEM→系统、
  MODEL/OUTPUT/AGENT/RESPONSE→助手；工具类记录（RUN_COMMAND、VIEW_FILE、
  GREP_SEARCH、ERROR_MESSAGE 等）→toolResult，长内容（超 500 字符）默认
  折叠、带内容预览；其余未知类型以扩展消息卡片展示。
- 会话内容按时间顺序展示；pi 会话的分支点数量在头部统计中显示。
- `serve` 默认只监听 127.0.0.1；端口被占用时自动 +1 尝试。
- 独立 gemini-cli（`~/.gemini/tmp/`）目前未接入；数据层为适配器结构，
  后续可新增 store 类接入（见 docs/DESIGN.md §11 扩展指南）。