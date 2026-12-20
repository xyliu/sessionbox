"""SessionBox 终端 TUI —— 对标 antigravity CLI 的 `agy agentview`。

在终端里交互式浏览 / 过滤 / 查看 / 管理多 agent 会话（pi / agy /
claude-code / codex / opencode / hermes），与 Web GUI 共享同一数据层
（sessions_lib.MultiStore），entry 渲染归一化为 pi 风格后展示。

零第三方依赖：只用 Python 标准库 curses。

入口：sbox agentview（见 sbox.py 的 cmd_agentview）。
"""
from __future__ import annotations

import curses
import time

from sessions_lib import MultiStore, SessionMeta, extract_text

# 与 sbox.py / index.html 保持一致的来源短标签映射
SOURCE_LABELS = {
    "pi": "pi",
    "antigravity-cli": "agy-cli",
    "antigravity-ide": "agy-ide",
    "claude-code": "claude",
    "codex": "codex",
    "opencode": "opencode",
    "hermes": "hermes",
}
SOURCE_ORDER = ["pi", "antigravity-cli", "antigravity-ide", "claude-code",
                "codex", "opencode", "hermes"]

# ---------------------------------------------------------------- 语义颜色
# 颜色对编号语义（对标 agy agentview 的友善配色：前景色区分语义，
# 背景仅用于选中行高亮，避免刺眼）。
# 来源色：每个来源一个专属前景色，一眼区分 pi/agy/claude/codex/...
COLOR_PAIR_BASE = 1          # 来源色从 1 开始（7 个来源占 1..7）
PAIR_SELECTED = 20           # 选中行：亮背景 + 黑字（柔和高亮）
PAIR_STATUSBAR = 21          # 状态栏：暗背景
PAIR_TITLE = 22              # 标题/强调：亮黄
PAIR_ROLE_USER = 23          # user 消息：亮青（用户的话，醒目）
PAIR_ROLE_ASSISTANT = 24     # assistant 消息：亮绿（AI 回复）
PAIR_ROLE_TOOL = 25          # toolResult：暗黄（工具输出，次要）
PAIR_ROLE_THINKING = 26      # thinking：暗品红（内部思考）
PAIR_ROLE_SYSTEM = 27        # 系统事件（compaction/model_change 等）：暗灰
PAIR_DIM = 28                # 次要信息（统计数字/cwd/表头）：暗灰
PAIR_ACTIVE = 29             # 活动会话标记：亮绿

# 来源 -> 颜色对编号（前景色）
SOURCE_PAIR = {
    "pi": 1,                 # 蓝
    "antigravity-cli": 3,    # 黄
    "antigravity-ide": 5,    # 品红
    "claude-code": 2,        # 绿
    "codex": 6,              # 青
    "opencode": 4,           # 红
    "hermes": 7,             # 白
}


def _safe(s: str) -> str:
    """把任意文本压成可渲染字符串：去除控制符（防终端错乱），但保留换行/制表。

    注意：\n 必须保留——_wrap 依赖它分行；去掉会导致多行内容挤成一行。
    """
    out = []
    for ch in (s or ""):
        if ch == "\n" or ch == "\t":
            out.append(ch)
        elif ch >= " ":
            out.append(ch)
        else:
            out.append(" ")  # 其它控制符替换为空格
    return "".join(out)


def _clip(s: str, width: int) -> str:
    s = _safe(s)
    if len(s) <= width:
        return s
    return s[: max(0, width - 1)] + "…"


class Tui:
    """交互式终端会话查看器。"""

    def __init__(self, store: MultiStore):
        self.store = store
        self.metas: list[SessionMeta] = []      # 当前过滤结果
        self.cursor = 0                          # 列表视图选中项
        self.scroll = 0                          # 列表视图滚动偏移
        self.view = "list"                       # list | detail
        # 详情视图状态（行级光标模型）
        self.detail_meta: SessionMeta | None = None
        self.entries: list[dict] = []
        self.line_cursor = 0                     # 详情视图高亮行号（行级）
        self.entry_scroll = 0                    # 详情视图行级滚动偏移（行号）
        self.expanded: set[int] = set()          # 展开的 entry 下标
        # 行映射缓存（宽度/展开状态/entries 变化时重建）
        self._line_map_cache: list[tuple[int, str]] | None = None
        self._line_map_width = 0
        self._line_map_expanded: frozenset = frozenset()
        self._line_map_entries: list = []
        # 过滤器
        self.filter_source: str | None = None    # None=全部
        self.filter_cwd: str | None = None
        self.filter_q: str | None = None
        self.filter_named: bool = False
        self.sort = "updated_desc"
        # 交互状态
        self.status = ""                         # 底部状态栏消息
        self.status_until = 0.0                  # 状态消息过期时间
        self.mode = "normal"                     # normal | search | confirm-del | rename
        self.input_buf = ""                      # 搜索/改名输入缓冲
        self.input_label = ""
        self.pending_delete: SessionMeta | None = None
        self.pending_permanent = False
        # 颜色对编号
        self._colors_ok = False
        self.h = 0
        self.w = 0

    # ---------------------------------------------------------------- 启动

    def run(self) -> None:
        self._reload()
        curses.wrapper(self._main_loop)

    def _main_loop(self, stdscr) -> None:
        global _stdscr
        _stdscr = stdscr
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        stdscr.nodelay(False)
        stdscr.keypad(True)
        self._init_colors(stdscr)
        while True:
            self._draw(stdscr)
            key = stdscr.getch()
            if key == -1:  # stdin EOF / 无输入（非交互环境兜底）
                break
            if not self._handle_key(key, stdscr):
                break
        # 不在这里调 endwin()：curses.wrapper 退出时会统一清理终端，
        # 重复调用 endwin() 在部分环境下会报 ERR。

    def _init_colors(self, stdscr) -> None:
        if not curses.has_colors():
            return
        try:
            curses.start_color()
            curses.use_default_colors()
            # 来源色（1..7）：各来源专属前景色
            curses.init_pair(1, curses.COLOR_BLUE, -1)      # pi
            curses.init_pair(2, curses.COLOR_GREEN, -1)     # claude
            curses.init_pair(3, curses.COLOR_YELLOW, -1)    # agy-cli
            curses.init_pair(4, curses.COLOR_RED, -1)       # opencode
            curses.init_pair(5, curses.COLOR_MAGENTA, -1)   # agy-ide
            curses.init_pair(6, curses.COLOR_CYAN, -1)      # codex
            curses.init_pair(7, curses.COLOR_WHITE, -1)     # hermes
            # 语义颜色对
            # 选中行：亮青前景 + 下划线 + 粗体（柔和高亮，不改变背景色，
            # 避免青底黑字在深色终端上刺眼；对标 agy 的亮蓝选中风格）
            curses.init_pair(PAIR_SELECTED, curses.COLOR_CYAN, -1)
            curses.init_pair(PAIR_STATUSBAR, curses.COLOR_BLACK, curses.COLOR_WHITE) # 状态栏
            curses.init_pair(PAIR_TITLE, curses.COLOR_YELLOW, -1)                   # 标题
            curses.init_pair(PAIR_ROLE_USER, curses.COLOR_CYAN, -1)                 # user
            curses.init_pair(PAIR_ROLE_ASSISTANT, curses.COLOR_GREEN, -1)           # assistant
            curses.init_pair(PAIR_ROLE_TOOL, curses.COLOR_YELLOW, -1)               # toolResult
            curses.init_pair(PAIR_ROLE_THINKING, curses.COLOR_MAGENTA, -1)          # thinking
            curses.init_pair(PAIR_ROLE_SYSTEM, curses.COLOR_WHITE, -1)              # 系统事件
            curses.init_pair(PAIR_DIM, curses.COLOR_WHITE, -1)                      # 次要（暗灰）
            curses.init_pair(PAIR_ACTIVE, curses.COLOR_GREEN, -1)                   # 活动标记
            self._colors_ok = True
        except curses.error:
            self._colors_ok = False

    def _pair(self, num: int, bold: bool = False, dim: bool = False,
              underline: bool = False) -> int:
        """构造属性：颜色对 + 可选粗体/暗体/下划线。无颜色时降级为相应体。"""
        if not self._colors_ok:
            a = curses.A_NORMAL
            if bold:
                a |= curses.A_BOLD
            if dim:
                a |= curses.A_DIM
            if underline:
                a |= curses.A_UNDERLINE
            return a
        a = curses.color_pair(num)
        if bold:
            a |= curses.A_BOLD
        if dim:
            a |= curses.A_DIM
        if underline:
            a |= curses.A_UNDERLINE
        return a

    def _sel_attr(self) -> int:
        """选中行属性：亮青前景 + 下划线 + 粗体（柔和高亮，不刺眼）。"""
        return self._pair(PAIR_SELECTED, bold=True, underline=True)

    # ---------------------------------------------------------------- 数据

    def _reload(self) -> None:
        sources = [self.filter_source] if self.filter_source else None
        self.metas = self.store.query(
            sources=sources,
            cwd=self.filter_cwd,
            q=self.filter_q,
            named=True if self.filter_named else None,
            sort=self.sort,
        )
        if self.cursor >= len(self.metas):
            self.cursor = max(0, len(self.metas) - 1)
        if self.scroll >= len(self.metas):
            self.scroll = max(0, len(self.metas) - 1)

    def _open_detail(self, meta: SessionMeta) -> None:
        try:
            self.detail_meta, self.entries = self.store.get_session(meta.rel_path)
        except (KeyError, ValueError) as exc:
            self._set_status(f"无法打开: {exc}")
            return
        self.view = "detail"
        self.line_cursor = 0
        self.entry_scroll = 0
        self.expanded = set()
        self._line_map_cache = None

    def _set_status(self, msg: str, ttl: float = 4.0) -> None:
        self.status = msg
        self.status_until = time.time() + ttl

    # ---------------------------------------------------------------- 渲染

    def _draw(self, stdscr) -> None:
        self.h, self.w = stdscr.getmaxyx()
        stdscr.erase()
        if self.view == "list":
            self._draw_list(stdscr)
        else:
            self._draw_detail(stdscr)
        self._draw_statusbar(stdscr)
        stdscr.refresh()

    def _draw_list(self, stdscr) -> None:
        # 标题行
        title = " SessionBox · agentview "
        if self.filter_source:
            title += f"[来源:{SOURCE_LABELS.get(self.filter_source, self.filter_source)}]"
        if self.filter_q:
            title += f"[搜索:{_clip(self.filter_q, 20)}]"
        if self.filter_named:
            title += "[仅命名]"
        if self.filter_cwd:
            title += f"[cwd:{_clip(self.filter_cwd, 24)}]"
        self._addstr(stdscr, 0, 0, _clip(title, self.w - 1),
                     self._pair(PAIR_TITLE, bold=True))

        # 表头
        header = f"{'ID':9} {'来源':8} {'最后活动':16} {'消息':>5} {'工具':>5} {'tokens':>9}  名称 / 预览"
        self._addstr(stdscr, 1, 0, _clip(header, self.w - 1), self._pair(PAIR_DIM, dim=True))

        # 列表区（第 2 行起到底部状态栏上方）
        list_top = 2
        list_bottom = self.h - 2  # 留一行给状态栏
        visible = max(0, list_bottom - list_top)
        if not self.metas:
            self._addstr(stdscr, list_top, 0, "（没有匹配的会话）", self._pair(PAIR_DIM, dim=True))
            return
        # 滚动窗口：保证 cursor 在可视区
        if self.cursor < self.scroll:
            self.scroll = self.cursor
        elif self.cursor >= self.scroll + visible:
            self.scroll = self.cursor - visible + 1
        for row in range(visible):
            idx = self.scroll + row
            if idx >= len(self.metas):
                break
            m = self.metas[idx]
            selected = (idx == self.cursor)
            self._draw_list_row(stdscr, list_top + row, m, selected)

        # 计数提示
        count = f"{self.cursor + 1}/{len(self.metas)}"
        self._addstr(stdscr, self.h - 2, self.w - len(count) - 1, count, self._pair(PAIR_DIM, dim=True))

    def _draw_list_row(self, stdscr, row: int, m: SessionMeta, selected: bool) -> None:
        label = m.name or (m.first_user_text.replace("\n", " ")[:48] if m.first_user_text else "")
        src = SOURCE_LABELS.get(m.source, m.source)
        src_pair = SOURCE_PAIR.get(m.source, 7)
        if selected:
            # 选中行：整行柔和高亮（青底黑字 + 粗体），片段不再单独着色
            sel_attr = self._sel_attr()
            line = (f"{m.id[:8]:9} {src:8} {(m.updated or '-')[:16].replace('T', ' '):16} "
                    f"{m.n_messages:>5} {m.n_tool_calls:>5} {m.total_tokens:>9}  "
                    f"{_clip(label, max(10, self.w - 60))}{ ' ●' if m.is_active else ''}")
            self._addstr(stdscr, row, 0, _clip(line, self.w - 1), sel_attr)
            return
        # 非选中行：分段着色
        dim = self._pair(PAIR_DIM, dim=True)
        active_attr = self._pair(PAIR_ACTIVE, bold=True)
        # 名称/预览：命名会话用亮色（默认前景+粗体），预览用暗灰
        if m.name:
            name_attr = self._pair(7, bold=True)  # 白色粗体：有名字的会话更醒目
        else:
            name_attr = dim
        left_w = 59  # ID(9)+来源(8)+时间(16)+统计(5+5+9)+分隔(2) 的固定宽度
        spans = [
            (f"{m.id[:8]:9} ", dim),
            (f"{src:8}", self._pair(src_pair, bold=True)),  # 来源徽章：来源色
            (f"{(m.updated or '-')[:16].replace('T', ' ')} ", dim),
            (f"{m.n_messages:>5} {m.n_tool_calls:>5} {m.total_tokens:>9}  ", dim),
            (_clip(label, max(10, self.w - left_w - 3)), name_attr),
        ]
        if m.is_active:
            spans.append((" ●", active_attr))  # 活动会话绿点
        self._addspans(stdscr, row, 0, spans, self.w - 1)
        # cwd 次要行（暗灰，仅在非选中且下方有空间时显示）
        if row + 1 < self.h - 2:
            cwd_line = f"{'':59}cwd: {_clip(m.cwd, max(10, self.w - 65))}"
            self._addstr(stdscr, row + 1, 0, _clip(cwd_line, self.w - 1), dim)

    def _draw_detail(self, stdscr) -> None:
        m = self.detail_meta
        if not m:
            return
        # 头部（前 3 行）
        title = f" {SOURCE_LABELS.get(m.source, m.source)} · {m.name or _clip(m.first_user_text, 60)} "
        self._addstr(stdscr, 0, 0, _clip(title, self.w - 1),
                     self._pair(PAIR_TITLE, bold=True))
        info1 = f"id={m.id[:12]}  cwd={_clip(m.cwd, self.w - 30)}"
        info2 = (f"创建={_fmt(m.created)}  活动={_fmt(m.updated)}  "
                 f"消息={m.n_messages} 工具={m.n_tool_calls} tokens={m.total_tokens}")
        dim = self._pair(PAIR_DIM, dim=True)
        self._addstr(stdscr, 1, 0, _clip(info1, self.w - 1), dim)
        self._addstr(stdscr, 2, 0, _clip(info2, self.w - 1), dim)

        # entry 区（行级光标 + 行级滚动 + 角色着色）
        top = 3
        bottom = self.h - 2
        visible = max(0, bottom - top)
        if not self.entries:
            self._addstr(stdscr, top, 0, "（空会话）", dim)
            return
        lines = self._build_line_map()
        if not lines:
            self._addstr(stdscr, top, 0, "（空会话）", dim)
            return
        # 行级滚动：保证高亮行在可视区
        self._ensure_line_visible(len(lines), visible)
        # 从 entry_scroll 行开始渲染 visible 行；高亮 line_cursor 所在行，
        # 非高亮行按角色着色
        for row_off in range(visible):
            line_idx = self.entry_scroll + row_off
            if line_idx >= len(lines):
                break
            _, text, role = lines[line_idx]
            selected = (line_idx == self.line_cursor)
            attr = self._role_attr(role, selected)
            self._addstr(stdscr, top + row_off, 0, _clip(text, self.w - 1), attr)
        # 进度：高亮行所在 entry 序号 / 总 entry 数
        cur_entry = self._line_entry_at(self.line_cursor)
        prog = f"{cur_entry + 1}/{len(self.entries)}"
        self._addstr(stdscr, self.h - 2, self.w - len(prog) - 1, prog, dim)

    def _build_line_map(self) -> list[tuple[int, str, str]]:
        """把每个 entry 按展开/折叠状态渲染为显示行，返回
        [(entry_index, 文本, 角色标识), ...]。

        行级光标/滚动的基础：展开的 entry 占多行，折叠的占 1 行。
        角色标识（user/assistant/tool/thinking/system/other）用于渲染时
        按角色着色；缓存里存轻量标识，颜色对编号变化不影响缓存。
        宽度/展开状态/entries 变化时重建。
        """
        width = self.w - 1
        if (self._line_map_cache is not None
                and self._line_map_width == width
                and self._line_map_expanded == frozenset(self.expanded)
                and len(self._line_map_entries) == len(self.entries)):
            return self._line_map_cache
        lines: list[tuple[int, str, str]] = []
        for idx, e in enumerate(self.entries):
            role = self._entry_role(e)
            if idx in self.expanded:
                elines = self._entry_lines_full(e, width)
            else:
                elines = self._entry_lines(e, False, width)
            for ln in elines:
                lines.append((idx, ln, role))
        self._line_map_cache = lines
        self._line_map_width = width
        self._line_map_expanded = frozenset(self.expanded)
        self._line_map_entries = list(self.entries)
        return lines

    def _entry_role(self, e: dict) -> str:
        """判定 entry 的角色标识，用于详情视图按角色着色。"""
        etype = e.get("type")
        if etype == "message":
            role = (e.get("message") or {}).get("role", "?")
            if role == "user":
                return "user"
            if role == "assistant":
                return "assistant"
            if role == "toolResult":
                return "tool"
            if role == "system":
                return "system"
            return "other"
        # compaction/branch_summary/model_change/session_info/label/usage/
        # thinking_level_change/context_edit/custom/custom_message 等
        return "system"

    def _role_attr(self, role: str, selected: bool) -> int:
        """角色标识 -> 渲染属性。选中行优先用高亮色。"""
        if selected:
            return self._sel_attr()
        pair = {
            "user": PAIR_ROLE_USER,
            "assistant": PAIR_ROLE_ASSISTANT,
            "tool": PAIR_ROLE_TOOL,
            "thinking": PAIR_ROLE_THINKING,
            "system": PAIR_ROLE_SYSTEM,
        }.get(role)
        if pair is None:
            return curses.A_NORMAL if self._colors_ok else curses.A_NORMAL
        # system/other 用暗灰降级，避免过亮刺眼
        dim = role in ("system",)
        return self._pair(pair, dim=dim)

    def _line_entry_at(self, line_idx: int) -> int:
        """返回行号 line_idx 所属的 entry 下标（越界夹取）。"""
        lines = self._build_line_map()
        if not lines:
            return 0
        line_idx = max(0, min(line_idx, len(lines) - 1))
        return lines[line_idx][0]

    def _ensure_line_visible(self, total_lines: int, visible: int) -> None:
        """保证高亮行 line_cursor 落在可视区 [entry_scroll, entry_scroll+visible)。

        行级滚动：光标在展开的大 entry 内部逐行移动时也能正确翻屏。
        """
        if total_lines <= 0 or visible <= 0:
            self.entry_scroll = 0
            return
        # 夹取光标到合法行范围
        self.line_cursor = max(0, min(self.line_cursor, total_lines - 1))
        cur = self.line_cursor
        # 光标在可视区上方：上滚
        if cur < self.entry_scroll:
            self.entry_scroll = cur
        # 光标在可视区下方：下滚，使光标行尽量靠下（保留上下文）
        elif cur >= self.entry_scroll + visible:
            self.entry_scroll = cur - visible + 1
        # 夹取滚动到合法范围
        self.entry_scroll = max(0, min(self.entry_scroll, max(0, total_lines - visible)))

    def _entry_lines(self, e: dict, selected: bool, width: int) -> list[str]:
        """单行摘要渲染（折叠态）。"""
        ts = (e.get("timestamp") or "")[11:19]
        etype = e.get("type")
        if etype == "message":
            msg = e.get("message") or {}
            role = msg.get("role", "?")
            content = msg.get("content")
            if role == "assistant":
                texts, calls = [], []
                if isinstance(content, list):
                    for b in content:
                        if isinstance(b, dict):
                            if b.get("type") == "text":
                                texts.append(b.get("text", ""))
                            elif b.get("type") == "toolCall":
                                calls.append(b.get("name", "?"))
                            elif b.get("type") == "thinking":
                                texts.append("(thinking)")
                line = " ".join(t.replace("\n", " ") for t in texts)
                suffix = f"  [tool: {', '.join(calls)}]" if calls else ""
                return [f"[{ts}] assistant: {_clip(line + suffix, width - 12)}"]
            if role == "toolResult":
                text = extract_text(content).replace("\n", " ")
                return [f"[{ts}] toolResult({msg.get('toolName')}): {_clip(text, width - 30)}"]
            text = extract_text(content).replace("\n", " ")
            return [f"[{ts}] {role}: {_clip(text, width - 12)}"]
        if etype == "compaction":
            return [f"[{ts}] === compaction: {_clip((e.get('summary') or ''), width - 22)}"]
        if etype == "branch_summary":
            return [f"[{ts}] === branch_summary: {_clip((e.get('summary') or ''), width - 26)}"]
        if etype == "model_change":
            return [f"[{ts}] === model: {e.get('provider')}/{e.get('modelId')}"]
        if etype == "session_info":
            return [f"[{ts}] === name: {_clip(e.get('name') or '', width - 15)}"]
        if etype == "label":
            return [f"[{ts}] === label: {_clip(e.get('label') or '', width - 16)}"]
        if etype == "usage":
            return [f"[{ts}] === usage"]
        if etype == "thinking_level_change":
            return [f"[{ts}] === thinking_level: {e.get('thinkingLevel') or e.get('level') or ''}"]
        if etype == "context_edit":
            return [f"[{ts}] === context_edit"]
        if etype == "custom":
            return [f"[{ts}] === custom: {_clip(_safe(str(e.get('content', ''))), width - 18)}"]
        if etype == "custom_message":
            ct = e.get("customType", "")
            return [f"[{ts}] <{ct}> {_clip(_safe(str(e.get('content', ''))), width - 12)}"]
        return [f"[{ts}] {etype}"]

    def _entry_lines_full(self, e: dict, width: int) -> list[str]:
        """展开态：完整内容（多行）。"""
        out = []
        ts = (e.get("timestamp") or "")[11:19]
        etype = e.get("type")
        if etype == "message":
            msg = e.get("message") or {}
            role = msg.get("role", "?")
            content = msg.get("content")
            out.append(f"[{ts}] {role} （展开）")
            if role == "toolResult":
                # toolResult：content 可能是字符串或 block 列表，统一用 extract_text
                out.extend(self._wrap(extract_text(content), width))
            elif isinstance(content, list):
                for b in content:
                    if not isinstance(b, dict):
                        continue
                    bt = b.get("type")
                    if bt == "text":
                        out.extend(self._wrap(b.get("text", ""), width))
                    elif bt == "thinking":
                        out.append("  -- thinking --")
                        out.extend(self._wrap(b.get("thinking", "") or b.get("text", ""), width))
                    elif bt == "toolCall":
                        out.append(f"  -- toolCall: {b.get('name')} --")
                        args = b.get("arguments")
                        if args is not None:
                            out.extend(self._wrap(str(args), width))
                    elif bt == "image":
                        out.append("  -- image --")
            elif isinstance(content, str):
                out.extend(self._wrap(content, width))
            return out
        # 非 message：展示原始 JSON 摘要
        out.append(f"[{ts}] {etype} （展开）")
        out.extend(self._wrap(str(e), width))
        return out

    def _wrap(self, text: str, width: int) -> list[str]:
        """把多行文本按 width 折行，保留原有换行。"""
        text = _safe(text)
        if not text:
            return []
        lines = []
        for raw in text.split("\n"):
            if not raw:
                lines.append("")
                continue
            while len(raw) > width:
                lines.append(raw[:width])
                raw = raw[width:]
            lines.append(raw)
        return lines

    def _draw_statusbar(self, stdscr) -> None:
        row = self.h - 1
        bar_attr = self._pair(PAIR_STATUSBAR)
        if self.mode in ("search", "rename"):
            prompt = f"{self.input_label}: {self.input_buf}"
            self._addstr(stdscr, row, 0, _clip(prompt, self.w - 1), bar_attr)
            return
        if self.mode == "confirm-del":
            m = self.pending_delete
            msg = f"删除会话 {m.id[:8] if m else ''}？  [y]确认删除  [p]永久删除  [n/Esc]取消"
            self._addstr(stdscr, row, 0, _clip(msg, self.w - 1), bar_attr | curses.A_BOLD)
            return
        # 普通模式：状态消息（醒目色）或快捷键提示（暗灰）
        if self.status and time.time() < self.status_until:
            self._addstr(stdscr, row, 0, _clip(self.status, self.w - 1),
                         self._pair(PAIR_TITLE, bold=True))
            return
        if self.view == "list":
            hint = " j/k 移动 · Enter 打开 · / 搜索 · s 来源 · c cwd · n 仅命名 · d 删除 · r 改名 · q 退出"
        else:
            hint = " j/k 移动 · Enter/空格 展开/折叠 · Esc 返回列表 · d 删除 · r 改名 · q 退出"
        self._addstr(stdscr, row, 0, _clip(hint, self.w - 1), self._pair(PAIR_DIM, dim=True))

    def _addstr(self, stdscr, y: int, x: int, text: str, attr: int = 0) -> None:
        try:
            stdscr.addstr(y, x, text, attr)
        except curses.error:
            pass  # 越界忽略（终端太小）

    def _addspans(self, stdscr, y: int, x: int, spans: list[tuple[str, int]],
                  max_width: int) -> None:
        """渲染一行多个带颜色的片段：spans = [(文本, attr), ...]。

        片段按顺序拼接，总宽不超过 max_width（超出截断并加 …）。
        这是分段着色的基础：来源色/统计暗灰/名称醒目各自独立。
        """
        cx = x
        total = 0
        for text, attr in spans:
            if total >= max_width:
                break
            # 截断到剩余宽度
            remain = max_width - total
            if len(text) > remain:
                text = text[: max(0, remain - 1)] + "…"
            try:
                stdscr.addstr(y, cx, text, attr)
            except curses.error:
                pass
            cx += len(text)
            total += len(text)

    # ---------------------------------------------------------------- 按键

    def _handle_key(self, key: int, stdscr) -> bool:
        """返回 False 表示退出。"""
        # 输入模式（搜索/改名）
        if self.mode in ("search", "rename"):
            return self._handle_input_key(key)
        # 确认删除模式
        if self.mode == "confirm-del":
            return self._handle_confirm_key(key)

        if key in (ord("q"), 27):  # q 或 Esc
            if self.view == "detail":
                self.view = "list"
                self.detail_meta = None
                return True
            return False
        if key == curses.KEY_RESIZE:
            self.h, self.w = stdscr.getmaxyx()
            return True

        if self.view == "list":
            return self._handle_list_key(key)
        return self._handle_detail_key(key)

    def _handle_list_key(self, key: int) -> bool:
        n = len(self.metas)
        if key in (ord("j"), curses.KEY_DOWN):
            self.cursor = min(n - 1, self.cursor + 1) if n else 0
        elif key in (ord("k"), curses.KEY_UP):
            self.cursor = max(0, self.cursor - 1) if n else 0
        elif key == curses.KEY_NPAGE:  # PgDn
            self.cursor = min(n - 1, self.cursor + (self.h - 4)) if n else 0
        elif key == curses.KEY_PPAGE:  # PgUp
            self.cursor = max(0, self.cursor - (self.h - 4)) if n else 0
        elif key == curses.KEY_HOME:
            self.cursor = 0
        elif key == curses.KEY_END:
            self.cursor = max(0, n - 1)
        elif key in (10, 13, curses.KEY_ENTER):  # Enter
            if self.metas:
                self._open_detail(self.metas[self.cursor])
        elif key == ord("/"):  # 搜索
            self._start_input("搜索", self.filter_q or "", "search")
        elif key == ord("s"):  # 来源过滤
            self._pick_source()
        elif key == ord("c"):  # cwd 过滤
            self._start_input("cwd 前缀", self.filter_cwd or "", "cwd")
        elif key == ord("n"):  # 仅命名
            self.filter_named = not self.filter_named
            self._reload()
            self._set_status("仅命名: 开" if self.filter_named else "仅命名: 关")
        elif key == ord("S"):  # 切换排序
            cycles = ["updated_desc", "updated_asc", "created_desc", "created_asc", "cwd"]
            self.sort = cycles[(cycles.index(self.sort) + 1) % len(cycles)]
            self._reload()
            self._set_status(f"排序: {self.sort}")
        elif key == ord("d"):  # 删除
            if self.metas:
                self.pending_delete = self.metas[self.cursor]
                self.pending_permanent = False
                self.mode = "confirm-del"
        elif key == ord("r"):  # 改名
            if self.metas:
                m = self.metas[self.cursor]
                if m.source != "pi":
                    self._set_status("仅 pi 会话支持改名")
                else:
                    self._start_input("新名称（空=清除）", m.name or "", "rename")
                    self._rename_target = m
        elif key == ord("g"):  # 清除所有过滤
            self.filter_source = self.filter_cwd = self.filter_q = None
            self.filter_named = False
            self._reload()
            self._set_status("已清除过滤")
        return True

    def _handle_detail_key(self, key: int) -> bool:
        lines = self._build_line_map()
        total = len(lines)
        if key in (ord("j"), curses.KEY_DOWN):
            # 行级移动：逐行下移（展开的大 entry 内部也能逐行浏览）
            self.line_cursor = min(total - 1, self.line_cursor + 1) if total else 0
        elif key in (ord("k"), curses.KEY_UP):
            self.line_cursor = max(0, self.line_cursor - 1) if total else 0
        elif key == curses.KEY_NPAGE:  # PgDn：按可视行数翻页
            self.line_cursor = min(total - 1, self.line_cursor + (self.h - 6)) if total else 0
        elif key == curses.KEY_PPAGE:  # PgUp
            self.line_cursor = max(0, self.line_cursor - (self.h - 6)) if total else 0
        elif key == curses.KEY_HOME:
            self.line_cursor = 0
            self.entry_scroll = 0
        elif key == curses.KEY_END:
            self.line_cursor = max(0, total - 1)
        elif key in (10, 13, curses.KEY_ENTER, ord(" ")):  # Enter/空格 展开/折叠当前 entry
            if total:
                eidx = self._line_entry_at(self.line_cursor)
                if eidx in self.expanded:
                    self.expanded.discard(eidx)
                else:
                    self.expanded.add(eidx)
                # 展开/折叠后行布局变化：把光标定位到该 entry 的首行，避免错位
                self._line_map_cache = None  # 强制重建行映射
                lines = self._build_line_map()
                self.line_cursor = self._entry_first_line_of(eidx, lines)
        elif key == ord("d"):
            if self.detail_meta:
                self.pending_delete = self.detail_meta
                self.pending_permanent = False
                self.mode = "confirm-del"
        elif key == ord("r"):
            if self.detail_meta:
                m = self.detail_meta
                if m.source != "pi":
                    self._set_status("仅 pi 会话支持改名")
                else:
                    self._start_input("新名称（空=清除）", m.name or "", "rename")
                    self._rename_target = m
        return True

    def _entry_first_line_of(self, eidx: int, lines: list) -> int:
        """返回 entry eidx 的首行行号（在给定行映射中查找）。

        行映射元素为 (entry_index, 文本, 角色) 三元组，只取首元素。
        """
        for i, item in enumerate(lines):
            if item[0] == eidx:
                return i
        return 0

    def _handle_input_key(self, key: int) -> bool:
        if key in (27,):  # Esc 取消
            self.mode = "normal"
            self.input_buf = ""
            return True
        if key in (10, 13, curses.KEY_ENTER):  # 确认
            self._commit_input()
            return True
        if key in (curses.KEY_BACKSPACE, 127, 8):
            self.input_buf = self.input_buf[:-1]
        elif key == curses.KEY_DC:  # Delete
            self.input_buf = ""
        elif 32 <= key <= 126:
            self.input_buf += chr(key)
        return True

    def _commit_input(self) -> None:
        mode = self.mode
        self.mode = "normal"
        if mode == "search":
            self.filter_q = self.input_buf.strip() or None
            self.cursor = 0
            self.scroll = 0
            self._reload()
        elif mode == "cwd":
            self.filter_cwd = self.input_buf.strip() or None
            self.cursor = 0
            self.scroll = 0
            self._reload()
        elif mode == "rename":
            target = getattr(self, "_rename_target", None)
            if target:
                try:
                    self.store.rename_session(target.rel_path, self.input_buf.strip())
                    self._set_status(f"已改名: {self.input_buf.strip() or '（清除）'}")
                    self._reload()
                except (KeyError, ValueError) as exc:
                    self._set_status(f"改名失败: {exc}")
        self.input_buf = ""

    def _handle_confirm_key(self, key: int) -> bool:
        # 只接受明确的 y/p/n/Esc——Enter 不触发删除（防误按）
        if key == ord("y"):
            self._do_delete(False)
            return True
        if key == ord("p"):
            self._do_delete(True)
            return True
        if key in (ord("n"), 27):
            self.mode = "normal"
            self.pending_delete = None
            self._set_status("已取消")
            return True
        return True

    def _do_delete(self, permanent: bool) -> None:
        m = self.pending_delete
        self.mode = "normal"
        self.pending_delete = None
        if not m:
            return
        try:
            self.store.delete_session(m.rel_path, permanent=permanent)
            trash = self.store.last_trash
            if permanent:
                self._set_status("已永久删除")
            else:
                self._set_status(f"已移入回收站: {trash}" if trash else "已移入回收站")
            # 从列表移除
            self.metas = [x for x in self.metas if x.rel_path != m.rel_path]
            if self.cursor >= len(self.metas):
                self.cursor = max(0, len(self.metas) - 1)
            # 若正在详情视图看这个会话，返回列表
            if self.view == "detail" and self.detail_meta and self.detail_meta.rel_path == m.rel_path:
                self.view = "list"
                self.detail_meta = None
        except (KeyError, ValueError) as exc:
            self._set_status(f"删除失败: {exc}")

    def _pick_source(self) -> None:
        """来源过滤：按 s 在「全部 → pi → agy-cli → … → 全部」间循环。"""
        cur = self.filter_source
        if cur is None:
            nxt = SOURCE_ORDER[0]
        else:
            try:
                i = SOURCE_ORDER.index(cur)
            except ValueError:
                i = -1
            # 循环到下一个；到末尾后回到 None（全部）
            nxt = SOURCE_ORDER[i + 1] if i + 1 < len(SOURCE_ORDER) else None
        self.filter_source = nxt
        self.cursor = 0
        self.scroll = 0
        self._reload()
        label = SOURCE_LABELS.get(nxt, nxt) if nxt else "全部"
        self._set_status(f"来源过滤: {label}")

    def _start_input(self, label: str, initial: str, mode: str) -> None:
        self.mode = mode
        self.input_label = label
        self.input_buf = initial


def _fmt(iso: str | None) -> str:
    return (iso or "-")[:16].replace("T", " ")


def run_agentview(store: MultiStore) -> None:
    """TUI 入口（供 sbox.py 调用）。"""
    Tui(store).run()


# 全局 stdscr 引用（curses.wrapper 回调内使用）
_stdscr = None