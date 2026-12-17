# pi-sessions — pi agent 会话浏览与管理工具

列出、过滤、回顾、删除 pi agent 的 session，带 Web GUI。

pi 的 session 以 JSONL 格式保存在 `~/.pi/agent/sessions/<cwd-slug>/<时间戳>_<session-id>.jsonl`，
本工具直接读取这些文件，不修改 pi 本身。

## 快速开始

```bash
# 启动 Web GUI（自动打开浏览器，默认 http://127.0.0.1:8765）
python3 pi_sessions.py serve
```

GUI 界面：
- **左侧**：session 树，按工作目录（cwd）分组，可折叠；顶部有过滤器
  - 工作目录下拉框（含会话数）
  - 时间范围（起始/截止日期）
  - 全文搜索（搜索会话内容、名称、路径）
  - “仅命名”过滤（只显示 `/name` 命名过的会话）
- **右侧**：选定 session 的完整内容
  - 会话头部：名称、cwd、时间、模型、消息/工具调用统计、token/费用、分支/压缩信息
  - 消息流：用户消息、助手回复（thinking 可折叠、工具调用参数可折叠）、
    工具结果（可折叠、超长截断）、compaction 摘要、模型切换等事件
- **删除**：鼠标悬停会话点 🗑，或“选择”模式批量删除。
  默认移入回收站 `~/.pi/agent/sessions/.trash/`，不是直接永久删除。
  当前正在使用的活动会话会有绿色 ● 标记和删除警告。

无第三方依赖，只用 Python 标准库，可离线使用。

## CLI 用法

```bash
# 列出 session（支持过滤）
python3 pi_sessions.py list
python3 pi_sessions.py list --cwd ~/workspace/rocm_devel        # 按工作目录（前缀匹配）
python3 pi_sessions.py list --since 2026-12-01 --until 2026-12-15  # 按最后活动时间
python3 pi_sessions.py list -q 显存                              # 全文搜索
python3 pi_sessions.py list --named                             # 只看命名会话
python3 pi_sessions.py list --json                              # JSON 输出

# 按目录汇总
python3 pi_sessions.py dirs

# 查看会话内容摘要（id 前缀或文件路径）
python3 pi_sessions.py show 01a282a3

# 删除会话
python3 pi_sessions.py delete 01a282a3            # 交互确认后移入回收站
python3 pi_sessions.py delete 01a282a3 --yes      # 跳过确认
python3 pi_sessions.py delete 01a282a3 --permanent --yes  # 永久删除
```

所有子命令支持 `--session-dir` 覆盖 sessions 目录（也可以用环境变量
`PI_CODING_AGENT_SESSION_DIR`，与 pi 本身一致）。

## 文件结构

```
pi_tools/
├── pi_sessions.py    # CLI 入口 + 内置 HTTP 服务器
├── sessions_lib.py   # 数据层：扫描/解析/过滤/删除（含 mtime 缓存）
└── web/
    └── index.html    # GUI 前端（单文件，无外部依赖）
```

## 说明与限制

- 删除默认进回收站（`<sessions目录>/.trash/`），手动清空该目录才会真正释放空间。
- 会话内容按文件中的时间顺序展示（session 本质是树，分支点会在头部统计中显示）。
- 超长的工具输出/参数在 GUI 中截断显示（30000 字符），避免浏览器卡顿。
- `serve` 只监听 127.0.0.1，不对外暴露。
- 端口被占用时自动 +1 尝试（最多 20 次）。