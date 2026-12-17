"""pi / antigravity / claude-code / codex / opencode / hermes 会话库。

扫描 / 解析 / 过滤 / 删除，把各来源归一化为统一的 SessionMeta 与
pi 风格 entry（见 DESIGN.md §4.3 / §11）。

pi session 文件位于 <sessions_dir>/<cwd-slug>/<timestamp>_<session-id>.jsonl，
第一行是 SessionHeader（含 cwd、id、创建时间），后续每行是一个树状 entry
（message / compaction / model_change / branch_summary / ...），通过
id/parentId 组成树。格式详见 pi 文档 docs/session-format.md。

antigravity（agy CLI / IDE）会话位于 ~/.gemini/{antigravity-cli,antigravity}/
conversations/<uuid>.db（SQLite），元数据在 conversation_summaries.db，
会话内容从 brain/<conv-id>/.system_generated/logs/transcript.jsonl 读取。

性能约定：列表/汇总场景（scan/query/dirs_summary）只读轻量元数据——
pi 侧解析 JSONL 头部与统计，agy 侧只查 conversation_summaries.db，
不触碰 transcript（agy 全量 transcript 可达数百 MB）；transcript
仅在打开会话详情（get_session）或全文搜索（query q=...）时读取。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_SESSIONS_DIR = Path.home() / ".pi" / "agent" / "sessions"
DEFAULT_GEMINI_DIR = Path.home() / ".gemini"
TRASH_DIRNAME = ".trash"

# antigravity 会话来源：key -> (conversations 目录名, brain 目录名)
AGY_SOURCES = {
    "antigravity-cli": ("antigravity-cli", "antigravity-cli"),
    "antigravity-ide": ("antigravity", "antigravity"),
}


def resolve_sessions_dir(cli_dir: str | None = None) -> Path:
    """确定 sessions 根目录：CLI 参数 > 环境变量 > 默认位置。"""
    if cli_dir:
        return Path(cli_dir).expanduser().resolve()
    env = os.environ.get("PI_CODING_AGENT_SESSION_DIR")
    if env:
        return Path(env).expanduser().resolve()
    return DEFAULT_SESSIONS_DIR


# ---------------------------------------------------------------- 时间 / 文本工具

def _iso_to_dt(iso: str | None) -> datetime | None:
    if not iso:
        return None
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return None


def _as_dt(value: str | datetime | None, end_of_day: bool = False) -> datetime | None:
    """查询参数归一化：字符串日期 → datetime，其余原样返回。"""
    return parse_date_arg(value, end_of_day) if isinstance(value, str) else value


def parse_date_arg(value: str, end_of_day: bool = False) -> datetime | None:
    """把 '2026-08-01' 或完整 ISO 时间解析为带时区的 datetime。"""
    value = value.strip()
    if not value:
        return None
    if len(value) == 10:  # YYYY-MM-DD
        value += "T23:59:59" if end_of_day else "T00:00:00"
    dt = _iso_to_dt(value)
    if dt is None:
        raise ValueError(f"无法解析时间: {value!r}")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def extract_text(content: Any) -> str:
    """从消息 content（字符串或 block 列表）中提取纯文本。"""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict):
                if block.get("type") == "text":
                    parts.append(block.get("text", ""))
            elif isinstance(block, str):
                parts.append(block)
        return "\n".join(parts)
    return str(content)


# ---------------------------------------------------------------- 数据模型

@dataclass
class SessionMeta:
    id: str
    path: str                 # 绝对路径
    rel_path: str             # 相对根目录（agy: <source>/conversations/xx.db）
    cwd: str
    created: str | None       # ISO 时间
    updated: str | None       # ISO 时间（最后活动）
    version: int | None
    name: str | None          # /name 设置的会话名
    parent_session: str | None  # fork/clone 来源
    size_bytes: int
    mtime: float
    source: str = "pi"        # pi / antigravity-cli / antigravity-ide
    n_entries: int = 0
    n_messages: int = 0
    n_user: int = 0
    n_assistant: int = 0
    n_system: int = 0
    n_tool_calls: int = 0
    n_tool_results: int = 0
    first_user_text: str = ""
    models: list[str] = field(default_factory=list)
    total_tokens: int = 0
    total_cost: float = 0.0
    n_compactions: int = 0
    n_roots: int = 0
    n_branch_points: int = 0  # 拥有多个子节点的 entry 数
    is_active: bool = False   # 是否为当前 pi 进程正在使用的 session
    q_hits: int = 0           # 全文搜索命中次数（仅查询时填充）

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "rel_path": self.rel_path,
            "cwd": self.cwd,
            "source": self.source,
            "created": self.created,
            "updated": self.updated,
            "version": self.version,
            "name": self.name,
            "parent_session": self.parent_session,
            "size_bytes": self.size_bytes,
            "n_entries": self.n_entries,
            "n_messages": self.n_messages,
            "n_user": self.n_user,
            "n_assistant": self.n_assistant,
            "n_tool_calls": self.n_tool_calls,
            "n_tool_results": self.n_tool_results,
            "first_user_text": self.first_user_text,
            "models": self.models,
            "total_tokens": self.total_tokens,
            "total_cost": self.total_cost,
            "n_compactions": self.n_compactions,
            "n_roots": self.n_roots,
            "n_branch_points": self.n_branch_points,
            "is_active": self.is_active,
            "q_hits": self.q_hits,
        }


# ---------------------------------------------------------------- pi JSONL 解析

def _iter_json_records(raw: str):
    """逐行解析 JSONL 文本，yield 每行的 dict；空行与损坏行静默跳过。

    所有 JSONL 数据源（pi / claude-code / codex / agy transcript）共用。
    """
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            yield json.loads(line)
        except json.JSONDecodeError:
            continue


def _parse_jsonl_lines(raw: str) -> tuple[dict, list[dict]]:
    """JSONL 文本 → (header, entries)；首个 session 类型的行是 header。"""
    header: dict = {}
    entries: list[dict] = []
    for obj in _iter_json_records(raw):
        if obj.get("type") == "session" and not entries and not header:
            header = obj
        else:
            entries.append(obj)
    return header, entries


def _aggregate_message(meta: SessionMeta, msg: dict) -> None:
    """把一条 message entry 的统计累加进 meta。"""
    role = msg.get("role")
    meta.n_messages += 1
    if role == "user":
        meta.n_user += 1
        if not meta.first_user_text:
            meta.first_user_text = extract_text(msg.get("content"))[:300]
    elif role == "assistant":
        meta.n_assistant += 1
        content = msg.get("content")
        if isinstance(content, list):
            meta.n_tool_calls += sum(
                1 for b in content if isinstance(b, dict) and b.get("type") == "toolCall"
            )
        usage = msg.get("usage") or {}
        meta.total_tokens += usage.get("totalTokens", 0) or 0
        meta.total_cost += (usage.get("cost") or {}).get("total", 0) or 0
    elif role == "toolResult":
        meta.n_tool_results += 1
    elif role == "system":
        meta.n_system += 1


def _aggregate_stats(meta: SessionMeta, entries: list[dict]) -> None:
    """消息/工具/树结构统计累加进 meta（原地修改）。"""
    children: dict[str, list[str]] = defaultdict(list)
    last_ts = meta.created
    for e in entries:
        eid, pid = e.get("id"), e.get("parentId")
        if eid and pid:
            children[pid].append(eid)
        ts = e.get("timestamp")
        if ts:
            last_ts = ts
        etype = e.get("type")
        if etype == "message":
            _aggregate_message(meta, e.get("message") or {})
        elif etype == "session_info":
            name = e.get("name")
            if name:
                meta.name = name
        elif etype == "model_change":
            model_id = e.get("modelId", "")
            label = f"{e.get('provider', '')}/{model_id}" if e.get("provider") else model_id
            if label and label not in meta.models:
                meta.models.append(label)
        elif etype == "compaction":
            meta.n_compactions += 1
            meta.total_tokens += (e.get("usage") or {}).get("totalTokens", 0) or 0
            meta.total_cost += (e.get("cost") or {}).get("total", 0) or 0

    meta.updated = last_ts
    meta.n_entries = len(entries)
    meta.n_roots = sum(1 for e in entries if e.get("parentId") is None and e.get("id"))
    meta.n_branch_points = sum(1 for kids in children.values() if len(kids) > 1)


def _is_active_session(path: Path) -> bool:
    """是否为当前 pi 进程正在写入的 session 文件。"""
    active_path = os.environ.get("PI_SESSION_FILE", "")
    if not active_path:
        return False
    try:
        return os.path.samefile(path, active_path)
    except OSError:
        return False


def parse_session_file(path: Path, root: Path) -> tuple[SessionMeta, list[dict], str]:
    """解析一个 session 文件，返回 (meta, entries, 全文小写文本)。

    entries 为除 header 外的全部树状 entry（原始 dict，按文件顺序）。
    """
    stat = path.stat()
    raw_text = path.read_text(encoding="utf-8", errors="replace")
    header, entries = _parse_jsonl_lines(raw_text)

    meta = SessionMeta(
        id=header.get("id", path.stem),
        path=str(path),
        rel_path=path.relative_to(root).as_posix(),
        cwd=header.get("cwd", ""),
        created=header.get("timestamp"),
        updated=header.get("timestamp"),
        version=header.get("version"),
        name=None,
        parent_session=header.get("parentSession"),
        size_bytes=stat.st_size,
        mtime=stat.st_mtime,
        is_active=_is_active_session(path),
    )
    _aggregate_stats(meta, entries)
    return meta, entries, raw_text.lower()


# ---------------------------------------------------------------- 查询公共工具

def _match_filters(
    meta: SessionMeta,
    *,
    cwd: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    named: bool | None = None,
    date_field: str = "updated",
) -> bool:
    """cwd / 时间范围 / 命名过滤（pi 与 agy 查询共用）。"""
    if cwd:
        c = cwd.rstrip("/") or "/"
        if not (meta.cwd == c or meta.cwd.startswith(c + "/")):
            return False
    dt = _iso_to_dt(meta.created if date_field == "created" else meta.updated)
    if since is not None and (dt is None or dt < since):
        return False
    if until is not None and (dt is None or dt > until):
        return False
    if named is True and not meta.name:
        return False
    if named is False and meta.name:
        return False
    return True


def _meta_haystack(meta: SessionMeta) -> str:
    """全文搜索的轻量兜底文本：名称 + cwd + 首条用户消息。"""
    return f"{meta.name or ''}\n{meta.cwd}\n{meta.first_user_text}".lower()


def _group_dirs(metas: list[SessionMeta]) -> list[dict]:
    """按 (source, cwd) 汇总：会话数、最近活动时间、总大小。"""
    groups: dict[tuple, dict] = {}
    for m in metas:
        g = groups.setdefault(
            (m.source, m.cwd),
            {"source": m.source, "cwd": m.cwd, "count": 0, "latest": None, "total_bytes": 0},
        )
        g["count"] += 1
        g["total_bytes"] += m.size_bytes
        if m.updated and (g["latest"] is None or m.updated > g["latest"]):
            g["latest"] = m.updated
    return sorted(groups.values(), key=lambda g: g["latest"] or "", reverse=True)


def _sort_metas(metas: list[SessionMeta], sort: str) -> list[SessionMeta]:
    key_funcs = {
        "updated_desc": lambda m: m.updated or "",
        "updated_asc": lambda m: m.updated or "",
        "created_desc": lambda m: m.created or "",
        "created_asc": lambda m: m.created or "",
    }
    if sort == "cwd":
        return sorted(metas, key=lambda m: (m.cwd, m.updated or ""))
    reverse = sort.endswith("_desc")
    return sorted(metas, key=key_funcs.get(sort, key_funcs["updated_desc"]), reverse=reverse)


def _apply_query(
    metas: list[SessionMeta],
    *,
    cwd: str | None = None,
    since: str | datetime | None = None,
    until: str | datetime | None = None,
    q: str | None = None,
    named: bool | None = None,
    date_field: str = "updated",
    sort: str = "updated_desc",
    limit: int | None = None,
    search,
) -> list[SessionMeta]:
    """各 store 共用的查询流水线：时间归一化 → 过滤 → 全文搜索 → 排序 → limit。

    search(meta, q_lower) 返回该会话的全文命中次数（0 表示无命中），
    搜索源的优先级（缓存全文 vs 元数据 haystack）由各 store 决定。
    """
    since = _as_dt(since)
    until = _as_dt(until, end_of_day=True)
    q_lower = q.lower().strip() if q else None
    out = []
    for meta in metas:
        # 每次查询都重置命中数：缓存里复用的 meta 可能带上一轮的 q_hits
        meta.q_hits = 0
        if not _match_filters(meta, cwd=cwd, since=since, until=until,
                              named=named, date_field=date_field):
            continue
        if q_lower:
            hits = search(meta, q_lower)
            if not hits:
                continue
            meta.q_hits = hits
        out.append(meta)
    out = _sort_metas(out, sort)
    return out[:limit] if limit else out


def _note_ts(meta: SessionMeta, ts) -> None:
    """记录一条 JSONL entry 的时间戳：首个作 created，最新作 updated。"""
    if ts:
        if meta.created is None:
            meta.created = ts
        meta.updated = ts


def _find_ident(metas: list[SessionMeta], ident: str) -> SessionMeta:
    """按 rel_path / 绝对路径 / session id 前缀定位唯一 session。"""
    for m in metas:
        if m.rel_path == ident or m.path == ident:
            return m
    matches = [m for m in metas if m.id.startswith(ident)]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise ValueError(f"id 前缀 {ident!r} 匹配到多个 session: {[m.id for m in matches]}")
    raise KeyError(f"未找到 session: {ident!r}")


def _move_to_trash(path: Path, trash_root: Path) -> Path:
    """把文件移入回收站，返回落点路径。"""
    trash_root.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    dest = trash_root / f"{stamp}__{path.name}"
    shutil.move(str(path), str(dest))
    return dest


# ---------------------------------------------------------------- protobuf 工具
# antigravity 的 trajectory_metadata_blob 是 protobuf 编码。没有 schema，
# 用通用的 wire-format 遍历提取字符串和 varint（时间戳启发式）。

def _pb_varint(data: bytes, i: int) -> tuple[int, int]:
    result = 0
    shift = 0
    while True:
        if i >= len(data):
            raise ValueError("truncated varint")
        b = data[i]
        i += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return result, i
        shift += 7
        if shift > 70:
            raise ValueError("varint too long")


def _pb_looks_like_message(b: bytes) -> bool:
    if not b:
        return False
    # 小块直接遍历（开销可忽略）：可打印率启发式会漏掉二进制子消息
    # （如时间戳消息，可打印字符占比不足阈值导致创建时间提取不到）
    if len(b) <= 64:
        return True
    try:
        tag, _ = _pb_varint(b, 0)
    except ValueError:
        return False
    if tag >> 3 > 512 or (tag & 7) not in (0, 1, 2, 5):
        return False
    printable = sum(1 for x in b if 32 <= x < 127 or x >= 0x80)
    return printable / len(b) > 0.7


def _pb_walk(data: bytes):
    """遍历 protobuf wire format，yield ("varint", int) / ("bytes", bytes)。"""
    i, n = 0, len(data)
    while i < n:
        try:
            tag, i = _pb_varint(data, i)
        except ValueError:
            return
        wt = tag & 7
        if wt == 0:
            try:
                val, i = _pb_varint(data, i)
            except ValueError:
                return
            yield ("varint", val)
        elif wt == 1:
            i += 8
            if i > n:
                return
        elif wt == 2:
            try:
                ln, i = _pb_varint(data, i)
            except ValueError:
                return
            chunk = data[i:i + ln]
            if len(chunk) < ln:
                return
            i += ln
            yield ("bytes", chunk)
            if _pb_looks_like_message(chunk):
                yield from _pb_walk(chunk)
        elif wt == 5:
            i += 4
            if i > n:
                return
        else:
            return


def _parse_traj_blob(db_path: Path) -> tuple[int | None, str | None]:
    """从 trajectory_metadata_blob 提取 (创建时间戳秒, workspace 路径)。

    workspace 以 "file:///..." 字符串出现，创建时间是嵌套消息里的秒级
    varint；两者都拿到后立即终止遍历（blob 可达数百 KB，避免全量遍历）。
    """
    import sqlite3

    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        row = con.execute("SELECT data FROM trajectory_metadata_blob LIMIT 1").fetchone()
        con.close()
    except sqlite3.Error:
        return None, None
    if not row or not row[0]:
        return None, None

    created: int | None = None
    workspace: str | None = None
    for kind, val in _pb_walk(row[0]):
        if kind == "varint":
            if created is None and 1_500_000_000 <= val <= 2_200_000_000:
                created = val
        elif workspace is None and val.startswith(b"file:///"):
            try:
                s = val.decode("utf-8")
            except UnicodeDecodeError:
                continue
            p = s[7:]  # 去掉 "file://"，保留前导 "/"
            if re.fullmatch(r"/[A-Za-z0-9_./@+-]*", p or "/"):
                workspace = p
        if created is not None and workspace is not None:
            break
    return created, workspace


# ---------------------------------------------------------------- antigravity

def _dt_to_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def _unix_to_iso(ts: float | int | None) -> str | None:
    """unix 时间戳（秒）→ ISO 8601 UTC；无效值返回 None。"""
    if not ts:
        return None
    try:
        return _dt_to_iso(datetime.fromtimestamp(float(ts), tz=timezone.utc))
    except (OSError, ValueError, OverflowError):
        return None


def _ms_to_iso(ms: float | int | None) -> str | None:
    """unix 毫秒时间戳 → ISO 8601 UTC。"""
    return _unix_to_iso(ms / 1000) if ms else None


def _norm_agy_time(s: str | None) -> str | None:
    """把 SQLite datetime 字符串（如 '2026-11-25 05:44:09.381764548+00:00'）
    规范为 ISO 8601；零值时间或非法值返回 None。"""
    if not s:
        return None
    s = s.strip()
    m = re.match(
        r"^(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2}):(\d{2})(\.\d+)?\s*(Z|[+-]\d{2}:?\d{2})?$", s
    )
    if not m:
        return None
    y, mo, d, h, mi, sec = (int(m.group(i)) for i in range(1, 7))
    if (y, mo, d) == (1, 1, 1):
        return None
    frac = ("." + m.group(7)[1:7]) if m.group(7) else ""
    tz = m.group(8)
    if tz in (None, "", "Z"):
        tz = "+00:00"
    elif re.fullmatch(r"[+-]\d{4}", tz):
        tz = tz[:3] + ":" + tz[3:]
    iso = f"{y:04d}-{mo:02d}-{d:02d}T{h:02d}:{mi:02d}:{sec:02d}{frac}{tz}"
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


_USER_REQUEST_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.S)


def _agy_content_text(content: str) -> str:
    """提取 USER_INPUT 中 <USER_REQUEST> 包裹的正文。"""
    m = _USER_REQUEST_RE.search(content)
    return (m.group(1) if m else content).strip()


_AGY_ASSISTANT_KEYS = ("MODEL", "OUTPUT", "AGENT", "RESPONSE")

# agy 工具类记录 → pi toolResult 的 toolName 映射
_AGY_TOOL_NAMES = {
    "RUN_COMMAND": "bash",
    "VIEW_FILE": "view_file",
    "LIST_DIRECTORY": "list_dir",
    "GREP_SEARCH": "grep",
    "SEARCH_WEB": "search_web",
    "CODE_ACTION": "code_action",
    "CODE_ACKNOWLEDGEMENT": "code_ack",
    "READ_URL_CONTENT": "read_url",
    "AGENCY_TOOL_CALL": "tool_call",
    "ERROR_MESSAGE": "error",
}
_TRUNC_LINE_RE = re.compile(r"^\s*<truncated \d+ lines>\s*$")


def _agy_tool_result(t: str, content: str) -> dict | None:
    """把 agy 工具类记录归一化为 pi 风格 toolResult entry（无法识别返回 None）。

    transcript_full.jsonl 里这些记录包含完整未截断的工具输出/文件视图/代码 diff，
    归一化成 toolResult 后，GUI/CLI 复用既有的可折叠展示（点开看全文）。
    """
    tool = _AGY_TOOL_NAMES.get(t)
    if t == "GENERIC" and re.search(r"exited with code", content):
        tool = "bash"  # 旧会话把 bash 执行结果包在 GENERIC 里
    if not tool:
        return None
    # 退出码 / 是否出错
    mc = re.search(r"exited with code (-?\d+)", content)
    is_error = bool(mc and int(mc.group(1)) != 0) or t == "ERROR_MESSAGE"
    # 保留有效正文：优先取 "Output:" 之后的内容；否则去掉 Created/Completed 头
    m = re.search(r"Output:\s*(.*)", content, re.S)
    out = m.group(1) if m else "\n".join(
        ln for ln in content.splitlines()
        if not re.match(r"^\s*(Created At|Completed At):", ln)
    ).strip("\n ")
    # 丢弃 transcript 自带的截断标记行（如 <truncated 34 lines>）
    out = "\n".join(ln for ln in out.splitlines() if not _TRUNC_LINE_RE.match(ln)).strip()
    if not out:
        out = content
    return {"message": {"role": "toolResult", "toolName": tool,
                        "content": out, "isError": is_error}}


def _normalize_agy_entries(records: list[dict]) -> list[dict]:
    """把 antigravity transcript 记录归一化为 pi 风格的 entry，
    让 GUI 的渲染器无需改动即可展示。"""
    entries = []
    for i, r in enumerate(records):
        t = str(r.get("type", ""))
        ts = r.get("created_at")
        content = str(r.get("content", ""))
        eid = f"agy{r.get('step_index', i)}-{i}"
        if "USER" in t:
            entries.append({
                "type": "message", "id": eid, "parentId": None, "timestamp": ts,
                "message": {"role": "user", "content": _agy_content_text(content)},
            })
        elif "SYSTEM" in t:
            entries.append({
                "type": "message", "id": eid, "parentId": None, "timestamp": ts,
                "message": {"role": "system", "content": content},
            })
        else:
            # 工具类记录（bash/文件/搜索/代码 diff/报错等）→ toolResult，
            # 优先于 assistant 判断（如 AGENCY_TOOL_CALL 含 "AGENT" 但它是工具）
            tool = _agy_tool_result(t, content)
            if tool is not None:
                tool.update(type="message", id=eid, parentId=None, timestamp=ts)
                entries.append(tool)
                continue
            if any(k in t for k in _AGY_ASSISTANT_KEYS):
                entries.append({
                    "type": "message", "id": eid, "parentId": None, "timestamp": ts,
                    "message": {"role": "assistant", "content": [{"type": "text", "text": content}]},
                })
                continue
            entries.append({
                "type": "custom_message", "id": eid, "parentId": None, "timestamp": ts,
                "customType": f"agy:{t}", "content": content, "display": True,
            })
    return entries


class AgYStore:
    """antigravity（agy CLI / IDE）会话存储。

    元数据来自 conversation_summaries.db（可能缺行，需 fallback）；
    会话内容来自 brain/<conv-id>/.system_generated/logs/transcript*.jsonl；
    .db 文件本身是 protobuf，仅在需要 workspace/创建时间兜底时解析。
    """

    def __init__(self, gemini_home: Path):
        self.home = Path(gemini_home).expanduser()
        self._last_trash: Path | None = None
        # key -> (mtime, size, meta, "light"|"full")；light 表示未做 transcript 统计
        self._cache: dict[str, tuple[float, int, SessionMeta, str]] = {}
        self._summaries_cache: tuple[float, dict] | None = None
        self._text_cache: dict[str, tuple[float, str]] = {}

    # ---------- 内部 ----------

    @property
    def summaries_db(self) -> Path:
        return self.home / "antigravity" / "conversation_summaries.db"

    def _conv_dir(self, source_key: str) -> Path:
        return self.home / AGY_SOURCES[source_key][0] / "conversations"

    def _iter_dbs(self):
        for source_key in AGY_SOURCES:
            d = self._conv_dir(source_key)
            if not d.is_dir():
                continue
            for path in sorted(d.rglob("*.db")):
                if TRASH_DIRNAME in path.parts:
                    continue
                yield source_key, path

    def _summaries(self) -> dict[str, dict]:
        """conversation_id -> summary 行（dict）。按 mtime 缓存。"""
        db = self.summaries_db
        if not db.is_file():
            return {}
        mtime = db.stat().st_mtime
        if self._summaries_cache and self._summaries_cache[0] == mtime:
            return self._summaries_cache[1]
        import sqlite3

        result: dict[str, dict] = {}
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            con.row_factory = sqlite3.Row
            rows = con.execute(
                "SELECT conversation_id, title, preview, step_count, last_modified_time,"
                " workspace_uris, last_user_input_time FROM conversation_summaries"
            ).fetchall()
            con.close()
            for r in rows:
                result[r["conversation_id"]] = dict(r)
        except sqlite3.Error as exc:
            print(f"[warn] 读取 conversation_summaries.db 失败: {exc}")
        self._summaries_cache = (mtime, result)
        return result

    def _transcript_paths(self, source_key: str, conv_id: str) -> list[Path]:
        _, brain = AGY_SOURCES[source_key]
        logs = self.home / brain / "brain" / conv_id / ".system_generated" / "logs"
        cand = []
        for name in ("transcript.jsonl", "transcript_full.jsonl"):
            p = logs / name
            if p.is_file() and p.stat().st_size > 0:
                cand.append(p)
        if cand:
            # transcript_full.jsonl 是同一批记录但内容不截断的版本：bash 工具输出、
            # 文件视图、代码 diff 等在 transcript.jsonl 里被压到约 4KB（并带
            # "<truncated N lines>" 标记），而 full 保留完整内容。个别会话的 full
            # 可能是旧/退化文件（更小），按字节数取更大那份最稳。
            return [max(cand, key=lambda p: p.stat().st_size)]
        chunk_dir = logs / "chunks" / "transcript"
        if chunk_dir.is_dir():
            chunks = sorted(chunk_dir.glob("*.jsonl"))
            if chunks:
                return chunks
        return []

    def _transcript_records(self, source_key: str, conv_id: str) -> list[dict]:
        records = []
        for p in self._transcript_paths(source_key, conv_id):
            try:
                records.extend(_iter_json_records(
                    p.read_text(encoding="utf-8", errors="replace")))
            except OSError:
                continue
        return records

    def _build_meta(self, source_key: str, conv_id: str, path: Path, stat, summary: dict) -> SessionMeta:
        """轻量元数据：summaries.db 优先，trajectory blob / 文件时间兜底。"""
        # workspace：summary 优先，blob 兜底
        cwd = ""
        uris = summary.get("workspace_uris")
        if uris:
            try:
                arr = json.loads(uris)
                if arr and isinstance(arr[0], str) and arr[0].startswith("file://"):
                    cwd = arr[0][7:]
            except (json.JSONDecodeError, TypeError):
                pass
        blob_created, blob_ws = _parse_traj_blob(path)
        if not cwd:
            cwd = blob_ws or ""

        created = None
        if blob_created:
            created = _dt_to_iso(datetime.fromtimestamp(blob_created, tz=timezone.utc))
        if created is None:
            try:
                created = _dt_to_iso(datetime.fromtimestamp(stat.st_birthtime, tz=timezone.utc))
            except (AttributeError, OSError, ValueError):
                created = _dt_to_iso(datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc))

        updated = _norm_agy_time(summary.get("last_modified_time"))
        if not updated:
            updated = _dt_to_iso(datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc))

        return SessionMeta(
            id=conv_id,
            path=str(path),
            rel_path=f"{source_key}/conversations/{path.name}",
            cwd=cwd,
            created=created,
            updated=updated,
            version=None,
            name=summary.get("title") or None,
            parent_session=None,
            size_bytes=stat.st_size,
            mtime=stat.st_mtime,
            source=source_key,
            n_messages=summary.get("step_count", 0) or 0,
            first_user_text=(summary.get("preview") or "")[:300],
        )

    def _apply_transcript_stats(self, meta: SessionMeta, source_key: str, conv_id: str) -> None:
        """从 transcript 记录填充详细统计（仅打开会话详情时）。"""
        records = self._transcript_records(source_key, conv_id)
        if not records:
            return
        meta.n_messages = len(records)
        meta.n_user = sum(1 for r in records if "USER" in str(r.get("type", "")))
        meta.n_assistant = sum(
            1 for r in records if any(k in str(r.get("type", "")) for k in _AGY_ASSISTANT_KEYS)
        )
        meta.first_user_text = next(
            (
                _agy_content_text(str(r.get("content", "")))[:300]
                for r in records
                if "USER" in str(r.get("type", ""))
            ),
            "",
        )

    def _load(self, source_key: str, path: Path, with_transcript: bool = True) -> SessionMeta:
        """加载元数据（按 mtime+size 缓存）。

        with_transcript=False 时不读 transcript 内容（列表/汇总场景），
        统计退化为 summaries.db 的 step_count，避免启动时全量解析
        数百 MB transcript；缓存标记 light/full，需要完整统计时升级。
        """
        key = str(path)
        stat = path.stat()
        cached = self._cache.get(key)
        if cached and cached[0] == stat.st_mtime and cached[1] == stat.st_size:
            if with_transcript and cached[3] == "light":
                self._cache.pop(key)  # 有轻量缓存，但需要完整统计
            else:
                return cached[2]

        conv_id = path.stem
        meta = self._build_meta(source_key, conv_id, path, stat, self._summaries().get(conv_id, {}))
        tag = "light"
        if with_transcript:
            self._apply_transcript_stats(meta, source_key, conv_id)
            tag = "full"
        self._cache[key] = (stat.st_mtime, stat.st_size, meta, tag)
        return meta

    def _haystack(self, source_key: str, conv_id: str, path: Path) -> str:
        """全文搜索用文本（transcript 内容，按 mtime 缓存）。"""
        key = str(path)
        try:
            mtime = path.stat().st_mtime
        except OSError:
            return ""
        cached = self._text_cache.get(key)
        if cached and cached[0] == mtime:
            return cached[1]
        parts = []
        for p in self._transcript_paths(source_key, conv_id):
            try:
                parts.append(p.read_text(encoding="utf-8", errors="replace").lower())
            except OSError:
                continue
        text = "\n".join(parts)
        self._text_cache[key] = (mtime, text)
        return text

    # ---------- 对外接口（与各 store 对齐） ----------

    def _iter_metas(self, with_transcript: bool = False):
        """惰性枚举全部会话 meta（单个 .db 解析失败仅告警，不中断）。"""
        for source_key, path in self._iter_dbs():
            try:
                yield self._load(source_key, path, with_transcript=with_transcript)
            except Exception as exc:  # noqa: BLE001
                print(f"[warn] 解析失败 {path}: {exc}")

    def scan(self, with_transcript: bool = False) -> list[SessionMeta]:
        return list(self._iter_metas(with_transcript=with_transcript))

    def query(
        self,
        cwd: str | None = None,
        since: str | datetime | None = None,
        until: str | datetime | None = None,
        q: str | None = None,
        named: bool | None = None,
        date_field: str = "updated",
        sort: str = "updated_desc",
        limit: int | None = None,
    ) -> list[SessionMeta]:
        # 搜索需要 transcript 全文，此时才读（列表场景跳过，见 _load docstring）
        metas = list(self._iter_metas(with_transcript=bool(q)))
        return _apply_query(
            metas,
            cwd=cwd, since=since, until=until, q=q, named=named,
            date_field=date_field, sort=sort, limit=limit,
            search=lambda m, ql: _meta_haystack(m).count(ql)
            or self._haystack(m.source, m.id, Path(m.path)).count(ql),
        )

    def get_session(self, ident: str) -> tuple[SessionMeta, list[dict]]:
        meta = _find_ident(self.scan(), ident)
        return meta, self._entries_for(meta)

    def _entries_for(self, meta: SessionMeta) -> list[dict]:
        records = self._transcript_records(meta.source, meta.id)
        return _normalize_agy_entries(records)

    def delete_session(self, ident: str, permanent: bool = False) -> SessionMeta:
        meta = _find_ident(self.scan(), ident)
        path = Path(meta.path)
        siblings = [p for p in (path, *(Path(str(path) + suf) for suf in ("-wal", "-shm"))) if p.exists()]
        if permanent:
            for p in siblings:
                p.unlink()
            self._last_trash = None
        else:
            trash_dir = path.parent / TRASH_DIRNAME
            self._last_trash = None
            for p in siblings:
                self._last_trash = _move_to_trash(p, trash_dir)
        self._cache.pop(str(path), None)
        return meta

    def rename_session(self, ident: str, name: str) -> SessionMeta:
        raise ValueError("agy 会话的名称由 antigravity（summaries 数据库）管理，暂不支持改名")

    def dirs_summary(self) -> list[dict]:
        return _group_dirs(self.scan())


# ---------------------------------------------------------------- JSONL 文件型 store 骨架
# pi / claude-code / codex 的会话都是「每行一个 JSON」的文件树，扫描/缓存/
# 查询/删除逻辑完全一致，只有「枚举文件」和「解析单文件」不同，
# 用基类沉淀公共部分，子类实现 _iter_files / _parse_file。

class _JsonlFileStore:
    """JSONL 文件型会话 store 的公共骨架（pi / claude-code / codex 共用）。"""

    source = "jsonl"

    def __init__(self, root: Path):
        self.root = Path(root)
        # key -> (mtime, size, meta, entries, 全文小写文本)
        self._cache: dict[str, tuple[float, int, SessionMeta, list[dict], str]] = {}
        self._last_trash: Path | None = None

    @property
    def trash_root(self) -> Path:
        return self.root

    def _iter_files(self):
        """yield root 下全部 *.jsonl（排除 .trash）。

        root 不是整棵会话树的子类（如 codex）覆盖此方法限定子目录。
        """
        if not self.root.is_dir():
            return
        for path in sorted(self.root.rglob("*.jsonl")):
            if TRASH_DIRNAME in path.parts:
                continue
            yield path

    def _parse_file(self, path: Path) -> tuple[SessionMeta, list[dict], str]:
        raise NotImplementedError

    def _load(self, path: Path) -> tuple[SessionMeta, list[dict], str]:
        key = str(path)
        stat = path.stat()
        cached = self._cache.get(key)
        if cached and cached[0] == stat.st_mtime and cached[1] == stat.st_size:
            return cached[2], cached[3], cached[4]
        meta, entries, text_lower = self._parse_file(path)
        self._cache[key] = (stat.st_mtime, stat.st_size, meta, entries, text_lower)
        return meta, entries, text_lower

    # ---------- 对外接口（与各 store 对齐） ----------

    def _iter_metas(self):
        """惰性枚举全部会话 meta（单个文件解析失败仅告警，不中断）。"""
        for path in self._iter_files():
            try:
                yield self._load(path)[0]
            except (OSError, json.JSONDecodeError) as exc:
                print(f"[warn] 解析失败 {path}: {exc}")

    def scan(self) -> list[SessionMeta]:
        return list(self._iter_metas())

    def query(
        self,
        cwd: str | None = None,
        since: str | datetime | None = None,
        until: str | datetime | None = None,
        q: str | None = None,
        named: bool | None = None,
        date_field: str = "updated",
        sort: str = "updated_desc",
        limit: int | None = None,
    ) -> list[SessionMeta]:
        metas = list(self._iter_metas())

        def search_text(meta: SessionMeta, q_lower: str) -> int:
            # 优先数整文件小写文本（_load 已缓存，含名称/cwd/消息内容），
            # 无命中再退回元数据 haystack（与原行为一致）
            cached = self._cache.get(meta.path)
            text = cached[4] if cached else ""
            return text.count(q_lower) or _meta_haystack(meta).count(q_lower)

        return _apply_query(
            metas,
            cwd=cwd, since=since, until=until, q=q, named=named,
            date_field=date_field, sort=sort, limit=limit,
            search=search_text,
        )

    def get_session(self, ident: str) -> tuple[SessionMeta, list[dict]]:
        meta = _find_ident(self.scan(), ident)
        return meta, self._entries_for(meta)

    def _entries_for(self, meta: SessionMeta) -> list[dict]:
        _, entries, _ = self._load(Path(meta.path))
        return entries

    def delete_session(self, ident: str, permanent: bool = False) -> SessionMeta:
        meta = _find_ident(self.scan(), ident)
        path = Path(meta.path)
        if permanent:
            path.unlink()
            self._last_trash = None
        else:
            self._last_trash = _move_to_trash(path, self.trash_root / TRASH_DIRNAME)
        self._cache.pop(str(path), None)
        return meta

    def rename_session(self, ident: str, name: str) -> SessionMeta:
        raise ValueError(f"{self.source} 会话不支持改名（仅 pi 会话可改名）")

    def dirs_summary(self) -> list[dict]:
        return _group_dirs(self.scan())


# ---------------------------------------------------------------- claude-code
# ~/.claude/projects/<cwd-slug>/<uuid>.jsonl，每行一个 JSON：
# - type=user/assistant：{"message": {role, content}, "uuid", "parentUuid",
#   "cwd", "sessionId", "timestamp", ...}；assistant content 是 block 数组
#   （text / thinking / tool_use），工具结果包在后续 user 消息的
#   tool_result block 里；assistant message.usage 带 token 统计。
# - type=summary / system / file-history-snapshot / queue-operation 等。

def _claude_extract_blocks(content, tool_names: dict) -> tuple[list, list[dict]]:
    """claude content block 列表 → (pi 风格 blocks, toolResult 消息列表)。"""
    blocks: list = []
    results: list[dict] = []
    if isinstance(content, str):
        return [{"type": "text", "text": content}], results
    for b in content or []:
        if not isinstance(b, dict):
            continue
        bt = b.get("type")
        if bt == "text":
            blocks.append({"type": "text", "text": b.get("text", "")})
        elif bt == "thinking":
            blocks.append({"type": "thinking", "thinking": b.get("thinking", "")})
        elif bt == "tool_use":
            tool_names[b.get("id", "")] = b.get("name", "?")
            blocks.append({"type": "toolCall", "name": b.get("name", "?"),
                           "arguments": b.get("input") or {}})
        elif bt == "image":
            blocks.append({"type": "image"})
        elif bt == "tool_result":
            c = b.get("content")
            if isinstance(c, list):
                c = "\n".join(
                    x.get("text", "") for x in c
                    if isinstance(x, dict) and x.get("type") == "text"
                ) or json.dumps(c, ensure_ascii=False)
            results.append({"toolName": tool_names.get(b.get("tool_use_id", "")) or "tool",
                            "content": "" if c is None else str(c),
                            "isError": bool(b.get("is_error"))})
    return blocks, results


def _jsonl_base_meta(path: Path, rel: str, source: str) -> SessionMeta:
    """JSONL 文件型来源的 meta 骨架（id/时间/cwd 等字段解析中逐行回填）。"""
    stat = path.stat()
    return SessionMeta(
        id=path.stem,
        path=str(path),
        rel_path=rel,
        cwd="", created=None, updated=None, version=None, name=None,
        parent_session=None, size_bytes=stat.st_size, mtime=stat.st_mtime,
        source=source,
    )


def _parse_claude_file(path: Path, root: Path) -> tuple[SessionMeta, list[dict], str]:
    rel = f"claude-code/{path.relative_to(root).as_posix()}"
    raw = path.read_text(encoding="utf-8", errors="replace")
    meta = _jsonl_base_meta(path, rel, "claude-code")
    entries: list[dict] = []
    tool_names: dict[str, str] = {}
    for obj in _iter_json_records(raw):
        _note_ts(meta, obj.get("timestamp"))
        ts = obj.get("timestamp")
        t = obj.get("type")
        eid = obj.get("uuid")
        pid = obj.get("parentUuid")
        if t in ("user", "assistant"):
            if not meta.cwd:
                meta.cwd = obj.get("cwd") or ""
            if not obj.get("isSidechain", False) and obj.get("sessionId"):
                meta.id = obj["sessionId"]
            msg = obj.get("message") or {}
            content = msg.get("content")
            if (msg.get("role") or t) == "assistant":
                blocks, _ = _claude_extract_blocks(content, tool_names)
                usage = msg.get("usage") or {}
                total = (
                    usage.get("input_tokens", 0) + usage.get("output_tokens", 0)
                    + usage.get("cache_read_input_tokens", 0)
                    + usage.get("cache_creation_input_tokens", 0)
                )
                model = msg.get("model")
                if model and model not in meta.models:
                    meta.models.append(model)
                message = {"role": "assistant", "content": blocks}
                if model:
                    message["model"] = model
                if total:
                    message["usage"] = {"totalTokens": total}
                    meta.total_tokens += total
                entries.append({"type": "message", "id": eid, "parentId": pid,
                                "timestamp": ts, "message": message})
                meta.n_messages += 1
                meta.n_assistant += 1
                meta.n_tool_calls += sum(1 for b in blocks if b.get("type") == "toolCall")
            else:
                blocks, results = _claude_extract_blocks(content, tool_names)
                for i, r in enumerate(results):
                    entries.append({"type": "message",
                                    "id": f"{eid}-tr{i}" if eid else None,
                                    "parentId": pid, "timestamp": ts,
                                    "message": {"role": "toolResult",
                                                "toolName": r["toolName"],
                                                "content": r["content"],
                                                "isError": r["isError"]}})
                    meta.n_messages += 1
                    meta.n_tool_results += 1
                if blocks:
                    entries.append({"type": "message", "id": eid, "parentId": pid,
                                    "timestamp": ts,
                                    "message": {"role": "user",
                                                "content": content if isinstance(content, str) else blocks}})
                    meta.n_messages += 1
                    meta.n_user += 1
                    if not meta.first_user_text:
                        meta.first_user_text = extract_text(content)[:300]
        elif t == "system":
            entries.append({"type": "message", "id": eid, "parentId": pid, "timestamp": ts,
                            "message": {"role": "system",
                                        "content": obj.get("content") or f"[{obj.get('subtype', 'system')}]"}})
            meta.n_messages += 1
            meta.n_system += 1
        elif t == "summary":
            entries.append({"type": "custom_message", "id": eid, "parentId": pid,
                            "timestamp": ts, "customType": "claude:summary",
                            "content": obj.get("summary", ""), "display": True})
        elif t in ("file-history-snapshot", "queue-operation", "progress"):
            continue  # 快照/队列噪音，不展示
        else:
            entries.append({"type": "custom_message", "id": eid, "parentId": pid,
                            "timestamp": ts, "customType": f"claude:{t}",
                            "content": json.dumps(obj, ensure_ascii=False), "display": True})
    meta.n_entries = len(entries)
    return meta, entries, raw.lower()


class ClaudeCodeStore(_JsonlFileStore):
    """Claude Code 会话（~/.claude/projects/<cwd-slug>/*.jsonl）。"""

    source = "claude-code"

    def _parse_file(self, path: Path):
        return _parse_claude_file(path, self.root)


# ---------------------------------------------------------------- codex
# ~/.codex/sessions/<yyyy>/<mm>/<dd>/rollout-<ts>-<uuid>.jsonl：
# - 首行 type=session_meta，payload 带 id/cwd/git 等
# - type=response_item：payload.type ∈ message(user/assistant, content 为
#   input_text/output_text block)、reasoning（summary）、function_call
#   （name/arguments JSON 字符串）、function_call_output（call_id/output）、
#   custom_tool_call(_output)、compacted、web_search_call 等
# - type=event_msg：token_count（累计 token 用量）等；其余事件与
#   response_item 内容重复，跳过

def _codex_output_text(output) -> str:
    if output is None:
        return ""
    if isinstance(output, str):
        return output
    if isinstance(output, list):
        parts = []
        for x in output:
            if isinstance(x, dict) and x.get("type") in ("input_text", "output_text", "text"):
                parts.append(x.get("text", ""))
            elif isinstance(x, str):
                parts.append(x)
        return "\n".join(parts) or json.dumps(output, ensure_ascii=False)
    return json.dumps(output, ensure_ascii=False)


def _parse_codex_file(path: Path, root: Path) -> tuple[SessionMeta, list[dict], str]:
    rel = f"codex/{path.relative_to(root).as_posix()}"
    raw = path.read_text(encoding="utf-8", errors="replace")
    meta = _jsonl_base_meta(path, rel, "codex")
    entries: list[dict] = []
    call_names: dict[str, str] = {}  # call_id -> 工具名
    last_total_tokens = 0
    seq = 0

    def add(entry_type: str, ts, message: dict | None = None, **extra):
        nonlocal seq
        seq += 1
        e = {"type": entry_type, "id": f"codex-{seq}", "parentId": None, "timestamp": ts}
        if message is not None:
            e["message"] = message
        e.update(extra)
        entries.append(e)

    for obj in _iter_json_records(raw):
        _note_ts(meta, obj.get("timestamp"))
        ts = obj.get("timestamp")
        t = obj.get("type")
        p = obj.get("payload") or {}
        if t == "session_meta":
            if p.get("id"):
                meta.id = p["id"]
            meta.cwd = p.get("cwd") or meta.cwd
            if p.get("timestamp") and not meta.created:
                meta.created = p["timestamp"]
        elif t == "response_item":
            pt = p.get("type")
            if pt == "message":
                text = _codex_output_text(p.get("content"))
                role = p.get("role")
                if role == "user":
                    add("message", ts, {"role": "user", "content": text})
                    meta.n_messages += 1
                    meta.n_user += 1
                    if not meta.first_user_text:
                        meta.first_user_text = text[:300]
                else:
                    add("message", ts, {"role": "assistant",
                                        "content": [{"type": "text", "text": text}]})
                    meta.n_messages += 1
                    meta.n_assistant += 1
            elif pt == "reasoning":
                thinking = "\n\n".join(
                    s.get("text", "") for s in (p.get("summary") or [])
                    if isinstance(s, dict)
                )
                if thinking:
                    add("message", ts, {"role": "assistant",
                                        "content": [{"type": "thinking", "thinking": thinking}]})
            elif pt in ("function_call", "custom_tool_call"):
                name = p.get("name", "?")
                call_id = p.get("call_id") or p.get("id") or ""
                call_names[call_id] = name
                args = p.get("arguments", p.get("input"))
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except json.JSONDecodeError:
                        pass
                add("message", ts, {"role": "assistant",
                                    "content": [{"type": "toolCall", "name": name,
                                                 "arguments": args if args is not None else {}}]})
                meta.n_messages += 1
                meta.n_assistant += 1
                meta.n_tool_calls += 1
            elif pt in ("function_call_output", "custom_tool_call_output"):
                call_id = p.get("call_id") or ""
                add("message", ts, {"role": "toolResult",
                                    "toolName": call_names.get(call_id, "tool"),
                                    "content": _codex_output_text(p.get("output")),
                                    "isError": False})
                meta.n_messages += 1
                meta.n_tool_results += 1
            elif pt == "compacted":
                add("compaction", ts, summary=p.get("message") or "")
                meta.n_compactions += 1
            else:
                add("custom_message", ts, customType=f"codex:{pt}",
                    content=json.dumps(p, ensure_ascii=False), display=True)
        elif t == "event_msg":
            # agent_message / exec_* 等与 response_item 重复，跳过；
            # token_count 的 total_token_usage 是累计值，记最后一个即会话总量
            if p.get("type") == "token_count":
                total = (p.get("info") or {}).get("total_token_usage") or {}
                tt = total.get("total_tokens")
                if not tt:
                    tt = (total.get("input_tokens") or 0) + (total.get("output_tokens") or 0)
                if tt:
                    last_total_tokens = tt
        else:
            add("custom_message", ts, customType=f"codex:{t}",
                content=json.dumps(obj, ensure_ascii=False), display=True)
    if last_total_tokens:
        meta.total_tokens = last_total_tokens
    meta.n_entries = len(entries)
    return meta, entries, raw.lower()


class CodexStore(_JsonlFileStore):
    """OpenAI Codex CLI 会话（~/.codex/sessions/**/rollout-*.jsonl，
    含 archived_sessions）。root 为 codex 主目录。"""

    source = "codex"

    def _iter_files(self):
        for sub in ("sessions", "archived_sessions"):
            d = self.root / sub
            if not d.is_dir():
                continue
            for path in sorted(d.rglob("*.jsonl")):
                if TRASH_DIRNAME in path.parts:
                    continue
                yield path

    def _parse_file(self, path: Path):
        return _parse_codex_file(path, self.root)


# ---------------------------------------------------------------- opencode（SQLite）
# ~/.local/share/opencode/opencode.db：
# - session：id/directory(cwd)/title/cost/tokens_*/model(JSON)/agent/
#   time_created/time_updated（unix 毫秒）
# - message：data JSON 带 role(user/assistant)、tokens、modelID/providerID
# - part：data JSON，type ∈ text/reasoning/tool/step-start/step-finish；
#   tool part 的 state 带 input/output/status，工具调用与结果一体存储

class _ReadonlySqliteStore:
    """共享 SQLite（只读）store 的公共骨架（opencode / hermes 共用）。

    元数据一次扫全表并按 mtime+size 缓存；会话内容按需读取。
    删除/改名一律拒绝（数据库由各自工具管理，本工具保持只读）。
    """

    def __init__(self, db_path: Path):
        self.db = Path(db_path)
        self.root = self.db.parent  # roots_desc 展示用
        self._cache: tuple[float, int, list[SessionMeta]] | None = None
        self._last_trash: Path | None = None

    def _connect(self):
        import sqlite3
        con = sqlite3.connect(f"file:{self.db}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        return con

    # ---------- 子类实现 ----------

    def _scan_db(self) -> list[SessionMeta]:
        raise NotImplementedError

    def _session_parts(self, sid: str) -> list[str]:
        """单会话全文搜索的分片文本列表；每个分片单独计数。"""
        raise NotImplementedError

    def _entries_for(self, meta: SessionMeta) -> list[dict]:
        raise NotImplementedError

    # ---------- 对外接口 ----------

    def scan(self) -> list[SessionMeta]:
        try:
            return self._scan_db()
        except Exception as exc:  # noqa: BLE001
            print(f"[warn] 读取 {self.db.name} 失败: {exc}")
            return []

    def query(self, cwd=None, since=None, until=None, q=None, named=None,
              date_field="updated", sort="updated_desc", limit=None) -> list[SessionMeta]:
        return _apply_query(
            self.scan(),
            cwd=cwd, since=since, until=until, q=q, named=named,
            date_field=date_field, sort=sort, limit=limit,
            search=lambda m, ql: _meta_haystack(m).count(ql)
            or sum(p.lower().count(ql) for p in self._session_parts(m.id)),
        )

    def get_session(self, ident: str) -> tuple[SessionMeta, list[dict]]:
        meta = _find_ident(self.scan(), ident)
        return meta, self._entries_for(meta)

    def delete_session(self, ident: str, permanent: bool = False) -> SessionMeta:
        raise ValueError(f"{self.source} 会话存放在共享数据库 {self.db.name} 中，"
                         f"本工具保持只读，不支持删除（请在 {self.source} 内管理）")

    def rename_session(self, ident: str, name: str) -> SessionMeta:
        raise ValueError(f"{self.source} 会话名称由其数据库管理，暂不支持改名")

    def dirs_summary(self) -> list[dict]:
        return _group_dirs(self.scan())


class OpenCodeStore(_ReadonlySqliteStore):
    """opencode 会话存储（共享 SQLite，只读；不支持删除/改名）。"""

    source = "opencode"

    # ---------- 内部 ----------

    def _scan_db(self) -> list[SessionMeta]:
        stat = self.db.stat()
        if self._cache and self._cache[0] == stat.st_mtime and self._cache[1] == stat.st_size:
            return self._cache[2]
        con = self._connect()
        try:
            sessions = con.execute(
                "SELECT id, parent_id, directory, title, cost, tokens_input, tokens_output,"
                " tokens_cache_read, tokens_cache_write, model, time_created, time_updated"
                " FROM session"
            ).fetchall()
            stats: dict[str, dict] = defaultdict(dict)
            for r in con.execute(
                "SELECT session_id, COUNT(*) AS n,"
                " SUM(CASE WHEN data LIKE '%\"role\":\"user\"%' THEN 1 ELSE 0 END) AS n_user,"
                " SUM(CASE WHEN data LIKE '%\"role\":\"assistant\"%' THEN 1 ELSE 0 END) AS n_asst"
                " FROM message GROUP BY session_id"
            ):
                stats[r["session_id"]].update(n=r["n"], n_user=r["n_user"], n_asst=r["n_asst"])
            for r in con.execute(
                "SELECT session_id, COUNT(*) AS n FROM part"
                " WHERE data LIKE '%\"type\":\"tool\"%' GROUP BY session_id"
            ):
                stats[r["session_id"]]["n_tool"] = r["n"]
            first_user: dict[str, str] = {}
            try:
                rows = con.execute(
                    "SELECT m.session_id, p.data FROM"
                    " (SELECT session_id, id, ROW_NUMBER() OVER"
                    "  (PARTITION BY session_id ORDER BY time_created) AS rn"
                    "  FROM message WHERE data LIKE '%\"role\":\"user\"%') m"
                    " JOIN part p ON p.message_id = m.id AND p.session_id = m.session_id"
                    " WHERE m.rn = 1 AND p.data LIKE '%\"type\":\"text\"%'"
                )
                for r in rows:
                    if r["session_id"] in first_user:
                        continue
                    try:
                        first_user[r["session_id"]] = json.loads(r["data"]).get("text", "")[:300]
                    except (json.JSONDecodeError, AttributeError):
                        pass
            except Exception:  # noqa: BLE001 —— 预览是锦上添花，失败不影响列表
                pass
        finally:
            con.close()

        metas = []
        for s in sessions:
            sid = s["id"]
            model_id = ""
            try:
                mj = json.loads(s["model"]) if s["model"] else {}
                # session 表的 model JSON 用 "id"，message 表用 "modelID"，两者都兼容
                mid = mj.get("modelID") or mj.get("id") or ""
                model_id = f"{mj.get('providerID', '')}/{mid}".strip("/")
            except (json.JSONDecodeError, TypeError):
                pass
            st = stats.get(sid, {})
            metas.append(SessionMeta(
                id=sid,
                path=str(self.db),  # 存储本体是共享 db，path 仅用于展示
                rel_path=f"opencode/session/{sid}",
                cwd=s["directory"] or "",
                created=_ms_to_iso(s["time_created"]),
                updated=_ms_to_iso(s["time_updated"]),
                version=None,
                name=s["title"] or None,
                parent_session=s["parent_id"],
                size_bytes=0,
                mtime=stat.st_mtime,
                source=self.source,
                n_messages=st.get("n", 0) or 0,
                n_user=st.get("n_user", 0) or 0,
                n_assistant=st.get("n_asst", 0) or 0,
                n_tool_calls=st.get("n_tool", 0) or 0,
                first_user_text=first_user.get(sid, ""),
                models=[model_id] if model_id else [],
                total_tokens=(s["tokens_input"] or 0) + (s["tokens_output"] or 0)
                + (s["tokens_cache_read"] or 0) + (s["tokens_cache_write"] or 0),
                total_cost=s["cost"] or 0.0,
            ))
        self._cache = (stat.st_mtime, stat.st_size, metas)
        return metas


    def _session_parts(self, sid: str) -> list[str]:
        """该会话全部 part/message 的 data（全文搜索用）"""
        con = self._connect()
        parts: list[str] = []
        try:
            for (data,) in con.execute("SELECT data FROM part WHERE session_id = ?", (sid,)):
                parts.append(data)
            for (data,) in con.execute("SELECT data FROM message WHERE session_id = ?", (sid,)):
                parts.append(data)
        finally:
            con.close()
        return parts

    # ---------- 内容 ----------

    def _entries_for(self, meta: SessionMeta) -> list[dict]:
        sid = meta.rel_path.rsplit("/", 1)[-1]
        con = self._connect()
        try:
            messages = con.execute(
                "SELECT id, time_created, data FROM message WHERE session_id = ?"
                " ORDER BY time_created, id", (sid,)
            ).fetchall()
            parts: dict[str, list] = defaultdict(list)
            for r in con.execute(
                "SELECT message_id, data FROM part WHERE session_id = ?"
                " ORDER BY time_created, id", (sid,)
            ):
                parts[r["message_id"]].append(r["data"])
        finally:
            con.close()

        entries: list[dict] = []
        for m in messages:
            try:
                data = json.loads(m["data"])
            except (json.JSONDecodeError, TypeError):
                continue
            role = data.get("role")
            ts = _ms_to_iso((data.get("time") or {}).get("created") or m["time_created"])
            if role == "user":
                texts = []
                for pdata in parts.get(m["id"], []):
                    try:
                        p = json.loads(pdata)
                    except json.JSONDecodeError:
                        continue
                    if p.get("type") == "text" and p.get("text"):
                        texts.append(p["text"])
                entries.append({"type": "message", "id": m["id"], "parentId": data.get("parentID"),
                                "timestamp": ts,
                                "message": {"role": "user", "content": "\n".join(texts)}})
            elif role == "assistant":
                blocks: list = []
                tool_results: list[dict] = []
                for pdata in parts.get(m["id"], []):
                    try:
                        p = json.loads(pdata)
                    except json.JSONDecodeError:
                        continue
                    pt = p.get("type")
                    if pt in ("step-start", "step-finish"):
                        continue  # 内部记账，跳过
                    if pt == "text" and p.get("text"):
                        blocks.append({"type": "text", "text": p["text"]})
                    elif pt == "reasoning" and p.get("text"):
                        blocks.append({"type": "thinking", "thinking": p["text"]})
                    elif pt == "tool":
                        state = p.get("state") or {}
                        blocks.append({"type": "toolCall", "name": p.get("tool", "tool"),
                                       "arguments": state.get("input") or {}})
                        output = state.get("output")
                        tool_results.append({
                            "id": p.get("callID"),
                            "tool": p.get("tool", "tool"),
                            "content": output if isinstance(output, str)
                            else json.dumps(output, ensure_ascii=False) if output is not None else "",
                            "isError": state.get("status") == "error",
                        })
                model = "/".join(
                    p for p in (data.get("providerID"), data.get("modelID")) if p
                ) or None
                message: dict = {"role": "assistant", "content": blocks}
                if model:
                    message["model"] = model
                tokens = data.get("tokens") or {}
                if tokens.get("total"):
                    message["usage"] = {"totalTokens": tokens["total"]}
                entries.append({"type": "message", "id": m["id"],
                                "parentId": data.get("parentID"), "timestamp": ts,
                                "message": message})
                # 工具结果紧跟在助手消息后（opencode 把调用与结果存在同一 part）
                for tr in tool_results:
                    entries.append({"type": "message", "id": tr["id"], "parentId": m["id"],
                                    "timestamp": ts,
                                    "message": {"role": "toolResult", "toolName": tr["tool"],
                                                "content": tr["content"], "isError": tr["isError"]}})
        return entries


class HermesStore(_ReadonlySqliteStore):
    """hermes 会话存储（共享 SQLite，只读；不支持删除/改名）。"""

    source = "hermes"

    # ---------- 内部 ----------

    def _scan_db(self) -> list[SessionMeta]:
        stat = self.db.stat()
        if self._cache and self._cache[0] == stat.st_mtime and self._cache[1] == stat.st_size:
            return self._cache[2]
        con = self._connect()
        try:
            rows = con.execute(
                "SELECT id, display_name, title, cwd, started_at, ended_at, message_count,"
                " tool_call_count, input_tokens, output_tokens, model, estimated_cost_usd"
                " FROM sessions"
            ).fetchall()
            role_stats: dict[str, dict] = defaultdict(dict)
            for r in con.execute(
                "SELECT session_id,"
                " SUM(CASE WHEN role='user' THEN 1 ELSE 0 END) AS n_user,"
                " SUM(CASE WHEN role='assistant' THEN 1 ELSE 0 END) AS n_asst,"
                " SUM(CASE WHEN role='tool' THEN 1 ELSE 0 END) AS n_tool"
                " FROM messages GROUP BY session_id"
            ):
                role_stats[r["session_id"]] = dict(r)
            first_user: dict[str, str] = {}
            for r in con.execute(
                "SELECT session_id, content FROM"
                " (SELECT session_id, content, ROW_NUMBER() OVER"
                "  (PARTITION BY session_id ORDER BY id) AS rn"
                "  FROM messages WHERE role='user') WHERE rn = 1"
            ):
                first_user[r["session_id"]] = (r["content"] or "")[:300]
        finally:
            con.close()

        metas = []
        for s in rows:
            sid = s["id"]
            rs = role_stats.get(sid, {})
            metas.append(SessionMeta(
                id=sid,
                path=str(self.db),
                rel_path=f"hermes/session/{sid}",
                cwd=s["cwd"] or "",
                created=_unix_to_iso(s["started_at"]),
                updated=_unix_to_iso(s["ended_at"]) or _unix_to_iso(s["started_at"]),
                version=None,
                name=s["title"] or s["display_name"] or None,
                parent_session=None,
                size_bytes=0,
                mtime=stat.st_mtime,
                source=self.source,
                n_messages=s["message_count"] or 0,
                n_user=rs.get("n_user", 0) or 0,
                n_assistant=rs.get("n_asst", 0) or 0,
                n_tool_calls=s["tool_call_count"] or rs.get("n_tool", 0) or 0,
                first_user_text=first_user.get(sid, ""),
                models=[s["model"]] if s["model"] else [],
                total_tokens=(s["input_tokens"] or 0) + (s["output_tokens"] or 0),
                total_cost=s["estimated_cost_usd"] or 0.0,
            ))
        self._cache = (stat.st_mtime, stat.st_size, metas)
        return metas


    def _session_parts(self, sid: str) -> list[str]:
        """该会话 content / reasoning 分片列表（全文搜索用）"""
        con = self._connect()
        parts: list[str] = []
        try:
            for (content, reasoning) in con.execute(
                "SELECT content, reasoning FROM messages WHERE session_id = ?", (sid,)
            ):
                if content:
                    parts.append(content)
                if reasoning:
                    parts.append(reasoning)
        finally:
            con.close()
        return parts

    # ---------- 内容 ----------

    def _entries_for(self, meta: SessionMeta) -> list[dict]:
        sid = meta.rel_path.rsplit("/", 1)[-1]
        con = self._connect()
        try:
            rows = con.execute(
                "SELECT id, role, content, tool_calls, tool_name, timestamp, reasoning"
                " FROM messages WHERE session_id = ? ORDER BY id", (sid,)
            ).fetchall()
        finally:
            con.close()
        entries = []
        for r in rows:
            ts = _unix_to_iso(r["timestamp"])
            eid = f"hermes-{r['id']}"
            role = r["role"]
            if role == "user":
                entries.append({"type": "message", "id": eid, "parentId": None, "timestamp": ts,
                                "message": {"role": "user", "content": r["content"] or ""}})
            elif role == "assistant":
                blocks: list = []
                if r["reasoning"]:
                    blocks.append({"type": "thinking", "thinking": r["reasoning"]})
                if r["content"]:
                    blocks.append({"type": "text", "text": r["content"]})
                if r["tool_calls"]:
                    try:
                        for tc in json.loads(r["tool_calls"]):
                            fn = tc.get("function") or {}
                            name = fn.get("name") or tc.get("name", "tool")
                            args = fn.get("arguments", tc.get("arguments"))
                            if isinstance(args, str):
                                try:
                                    args = json.loads(args)
                                except json.JSONDecodeError:
                                    pass
                            blocks.append({"type": "toolCall", "name": name,
                                           "arguments": args if args is not None else {}})
                    except (json.JSONDecodeError, TypeError):
                        pass
                entries.append({"type": "message", "id": eid, "parentId": None, "timestamp": ts,
                                "message": {"role": "assistant", "content": blocks}})
            elif role == "tool":
                entries.append({"type": "message", "id": eid, "parentId": None, "timestamp": ts,
                                "message": {"role": "toolResult",
                                            "toolName": r["tool_name"] or "tool",
                                            "content": r["content"] or "", "isError": False}})
            else:
                entries.append({"type": "custom_message", "id": eid, "parentId": None,
                                "timestamp": ts, "customType": f"hermes:{role}",
                                "content": r["content"] or "", "display": True})
        return entries


class PiStore(_JsonlFileStore):
    """pi 会话（JSONL 树状 entry，支持改名）。

    文件枚举用基类默认实现（root 下递归 *.jsonl，带 rel_path），只需给出
    单文件解析（_parse_file）并实现 pi 特有的 rename（追加 session_info entry）。
    """

    source = "pi"

    def _parse_file(self, path: Path):
        return parse_session_file(path, self.root)

    def rename_session(self, ident: str, name: str) -> SessionMeta:
        """给 session 改名：向 JSONL 末尾追加一条 session_info entry。

        与 pi 自身 /name（session-manager.ts appendSessionInfo）完全同构：
        - 只追加不改写任何现有 entry，树结构（id/parentId）不受影响；
        - pi 读取名称时倒序扫描 session_info，最新的一条生效，
          空名称表示清除标题；
        - parentId 挂在最后一个有 id 的 entry 上（等价 pi 的 leafId）。
        因此不会破坏 pi 对 session 的管理。
        """
        meta = _find_ident(self.scan(), ident)
        _, entries, _ = self._load(Path(meta.path))
        clean = re.sub(r"[\r\n]+", " ", name).strip()
        parent_id = None
        existing_ids: set[str] = set()
        for e in entries:
            eid = e.get("id")
            if eid:
                parent_id = eid
                existing_ids.add(eid)
        new_id = os.urandom(4).hex()
        while new_id in existing_ids:  # 8 位 hex 碰撞概率极低，兼做保险
            new_id = os.urandom(4).hex()
        entry = {
            "type": "session_info",
            "id": new_id,
            "parentId": parent_id,
            "timestamp": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "name": clean,
        }
        path = Path(meta.path)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        self._cache.pop(str(path), None)
        meta.name = clean or None
        return meta


# ---------------------------------------------------------------- 统一门面

class MultiStore:
    """聚合各来源 store（pi / agy / claude-code / codex / opencode / hermes），
    提供统一的查询/删除接口。"""

    def __init__(self, stores: dict[str, Any]):
        self.stores = {name: s for name, s in stores.items() if s is not None}
        self._last_trash: Path | None = None

    @classmethod
    def create(
        cls,
        session_dir: str | None = None,
        gemini_dir: str | None = None,
        claude_dir: str | None = None,
        codex_dir: str | None = None,
        opencode_dir: str | None = None,
        hermes_dir: str | None = None,
    ) -> "MultiStore":
        stores: dict[str, Any] = {
            "pi": PiStore(resolve_sessions_dir(session_dir))
        }
        gh = Path(gemini_dir).expanduser() if gemini_dir else DEFAULT_GEMINI_DIR
        if any((gh / conv).is_dir() for conv, _ in AGY_SOURCES.values()):
            stores["agy"] = AgYStore(gh)
        # claude-code：~/.claude/projects（CLAUDE_CONFIG_DIR 可覆盖根目录）
        cdir = Path(claude_dir or os.environ.get("CLAUDE_CONFIG_DIR")
                    or Path.home() / ".claude").expanduser()
        if (cdir / "projects").is_dir():
            stores["claude"] = ClaudeCodeStore(cdir / "projects")
        # codex：~/.codex/sessions（CODEX_HOME 可覆盖根目录）
        xdir = Path(codex_dir or os.environ.get("CODEX_HOME")
                    or Path.home() / ".codex").expanduser()
        if (xdir / "sessions").is_dir():
            stores["codex"] = CodexStore(xdir)
        # opencode：~/.local/share/opencode/opencode.db
        odir = Path(opencode_dir).expanduser() if opencode_dir else Path.home() / ".local" / "share" / "opencode"
        if (odir / "opencode.db").is_file():
            stores["opencode"] = OpenCodeStore(odir / "opencode.db")
        # hermes：~/.hermes/state.db
        hdir = Path(hermes_dir).expanduser() if hermes_dir else Path.home() / ".hermes"
        if (hdir / "state.db").is_file():
            stores["hermes"] = HermesStore(hdir / "state.db")
        return cls(stores)

    def scan(self) -> list[SessionMeta]:
        metas = []
        for store in self.stores.values():
            metas.extend(store.scan())
        return metas

    def query(self, sources: list[str] | None = None, limit: int | None = None, **kwargs) -> list[SessionMeta]:
        result = []
        for store in self.stores.values():
            result.extend(store.query(limit=None, **kwargs))
        if sources:
            sset = set(sources)
            result = [m for m in result if m.source in sset]
        result = _sort_metas(result, kwargs.get("sort", "updated_desc"))
        return result[:limit] if limit else result

    def _route(self, ident: str) -> tuple[Any, SessionMeta]:
        """按 rel_path / id 前缀在各 store 中查找，返回 (store, meta)。"""
        for store in self.stores.values():
            try:
                return store, _find_ident(store.scan(), ident)
            except KeyError:
                continue
        raise KeyError(f"未找到 session: {ident!r}")

    def get_session(self, ident: str) -> tuple[SessionMeta, list[dict]]:
        store, meta = self._route(ident)
        return meta, store._entries_for(meta)

    def get_meta(self, ident: str) -> SessionMeta:
        """按标识解析会话元数据（不加载内容），用于删除确认等只读元信息场景。"""
        store, meta = self._route(ident)
        return meta

    def delete_session(self, ident: str, permanent: bool = False) -> SessionMeta:
        store, meta = self._route(ident)
        result = store.delete_session(meta.rel_path, permanent=permanent)
        self._last_trash = getattr(store, "_last_trash", None)
        return result

    @property
    def last_trash(self) -> Path | None:
        """最近一次非永久删除的回收站落点（删除后可查询）。"""
        return self._last_trash

    def rename_session(self, ident: str, name: str) -> SessionMeta:
        store, meta = self._route(ident)
        return store.rename_session(meta.rel_path, name)

    def dirs_summary(self) -> list[dict]:
        return _group_dirs(self.scan())

    def stats_summary(self) -> dict:
        """GUI 侧边栏聚合数据：目录分组 + 会话总数 + token 总数（一次 scan）。"""
        metas = self.scan()
        return {
            "dirs": _group_dirs(metas),
            "root": self.roots_desc,
            "total_sessions": len(metas),
            "total_tokens": sum(m.total_tokens for m in metas),
        }

    @property
    def roots_desc(self) -> str:
        parts = []
        for name, s in self.stores.items():
            root = getattr(s, "root", None) or getattr(s, "home", None)
            parts.append(f"{name}: {root}")
        return "; ".join(parts)