"""pi agent session 扫描 / 解析 / 过滤 / 删除库。

Session 文件位于 <sessions_dir>/<cwd-slug>/<timestamp>_<session-id>.jsonl，
第一行是 SessionHeader（含 cwd、id、创建时间），后续每行是一个树状 entry
（message / compaction / model_change / branch_summary / ...），通过
id/parentId 组成树。格式详见 pi 文档 docs/session-format.md。
"""
from __future__ import annotations

import json
import os
import shutil
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_SESSIONS_DIR = Path.home() / ".pi" / "agent" / "sessions"
TRASH_DIRNAME = ".trash"


def resolve_sessions_dir(cli_dir: str | None = None) -> Path:
    """确定 sessions 根目录：CLI 参数 > 环境变量 > 默认位置。"""
    if cli_dir:
        return Path(cli_dir).expanduser().resolve()
    env = os.environ.get("PI_CODING_AGENT_SESSION_DIR")
    if env:
        return Path(env).expanduser().resolve()
    return DEFAULT_SESSIONS_DIR


def _iso_to_dt(iso: str | None) -> datetime | None:
    if not iso:
        return None
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return None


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


@dataclass
class SessionMeta:
    id: str
    path: str                 # 绝对路径
    rel_path: str             # 相对 sessions 根目录
    cwd: str
    created: str | None       # ISO 时间
    updated: str | None       # ISO 时间（最后一条 entry）
    version: int | None
    name: str | None          # /name 设置的会话名
    parent_session: str | None  # fork/clone 来源
    size_bytes: int
    mtime: float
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


def parse_session_file(path: Path, root: Path) -> tuple[SessionMeta, list[dict], str]:
    """解析一个 session 文件，返回 (meta, entries, 全文小写文本)。

    entries 为除 header 外的全部树状 entry（原始 dict，按文件顺序）。
    """
    stat = path.stat()
    raw_text = path.read_text(encoding="utf-8", errors="replace")

    header: dict = {}
    entries: list[dict] = []
    broken_lines = 0
    for line in raw_text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            broken_lines += 1
            continue
        if obj.get("type") == "session" and not entries and not header:
            header = obj
        else:
            entries.append(obj)

    active_path = os.environ.get("PI_SESSION_FILE", "")
    rel_path = path.relative_to(root).as_posix()
    is_active = False
    if active_path:
        try:
            is_active = os.path.samefile(path, active_path)
        except OSError:
            is_active = False

    meta = SessionMeta(
        id=header.get("id", path.stem),
        path=str(path),
        rel_path=rel_path,
        cwd=header.get("cwd", ""),
        created=header.get("timestamp"),
        updated=header.get("timestamp"),
        version=header.get("version"),
        name=None,
        parent_session=header.get("parentSession"),
        size_bytes=stat.st_size,
        mtime=stat.st_mtime,
        is_active=is_active,
    )

    # 统计
    children: dict[str, list[str]] = defaultdict(list)
    ids: set[str] = set()
    last_ts = meta.created
    for e in entries:
        eid = e.get("id")
        pid = e.get("parentId")
        if eid:
            ids.add(eid)
            if pid:
                children[pid].append(eid)
        ts = e.get("timestamp")
        if ts:
            last_ts = ts
        etype = e.get("type")
        if etype == "message":
            msg = e.get("message") or {}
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
                cost = usage.get("cost") or {}
                meta.total_cost += cost.get("total", 0) or 0
            elif role == "toolResult":
                meta.n_tool_results += 1
            elif role == "system":
                meta.n_system += 1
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
            usage = e.get("usage") or {}
            meta.total_tokens += usage.get("totalTokens", 0) or 0
            cost = usage.get("cost") or {}
            meta.total_cost += cost.get("total", 0) or 0

    meta.updated = last_ts
    meta.n_entries = len(entries)
    meta.n_roots = sum(1 for e in entries if e.get("parentId") is None and e.get("id"))
    meta.n_branch_points = sum(1 for kids in children.values() if len(kids) > 1)

    return meta, entries, raw_text.lower()


class SessionStore:
    """扫描并缓存 sessions 目录，提供查询与删除。"""

    def __init__(self, root: Path):
        self.root = root
        self._cache: dict[str, tuple[float, int, SessionMeta, list[dict], str]] = {}

    # ---------- 内部 ----------

    def _iter_files(self):
        if not self.root.is_dir():
            return
        for path in sorted(self.root.rglob("*.jsonl")):
            try:
                rel_parts = path.relative_to(self.root).parts
            except ValueError:
                continue
            if TRASH_DIRNAME in rel_parts:
                continue
            yield path

    def _load(self, path: Path):
        key = str(path)
        stat = path.stat()
        cached = self._cache.get(key)
        if cached and cached[0] == stat.st_mtime and cached[1] == stat.st_size:
            return cached[2], cached[3], cached[4]
        meta, entries, text_lower = parse_session_file(path, self.root)
        self._cache[key] = (stat.st_mtime, stat.st_size, meta, entries, text_lower)
        return meta, entries, text_lower

    def _resolve_safe(self, rel_path: str) -> Path:
        p = (self.root / rel_path).resolve()
        root_resolved = self.root.resolve()
        if not p.is_relative_to(root_resolved):
            raise ValueError(f"路径越界: {rel_path!r}")
        return p

    # ---------- 查询 ----------

    def scan(self) -> list[SessionMeta]:
        metas = []
        for path in self._iter_files():
            try:
                meta, _, _ = self._load(path)
            except (OSError, json.JSONDecodeError) as exc:
                print(f"[warn] 解析失败 {path}: {exc}")
                continue
            metas.append(meta)
        return metas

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
        if isinstance(since, str):
            since = parse_date_arg(since)
        if isinstance(until, str):
            until = parse_date_arg(until, end_of_day=True)
        q_lower = q.lower().strip() if q else None

        result = []
        for p in self._iter_files():
            meta, _, text_lower = self._load(p)
            if cwd:
                c = cwd.rstrip("/") or "/"
                if not (meta.cwd == c or meta.cwd.startswith(c + "/")):
                    continue
            dt = _iso_to_dt(meta.created if date_field == "created" else meta.updated)
            if since and (dt is None or dt < since):
                continue
            if until and (dt is None or dt > until):
                continue
            if named is True and not meta.name:
                continue
            if named is False and meta.name:
                continue
            if q_lower:
                hits = text_lower.count(q_lower)
                if not hits:
                    hay = f"{meta.name or ''}\n{meta.cwd}\n{meta.first_user_text}".lower()
                    hits = hay.count(q_lower)
                if not hits:
                    continue
                meta.q_hits = hits
            result.append(meta)

        key_funcs = {
            "updated_desc": lambda m: m.updated or "",
            "updated_asc": lambda m: m.updated or "",
            "created_desc": lambda m: m.created or "",
            "created_asc": lambda m: m.created or "",
        }
        reverse = sort.endswith("_desc")
        key_func = key_funcs.get(sort, key_funcs["updated_desc"])
        # 按 cwd 优先排序时单独处理
        if sort == "cwd":
            result.sort(key=lambda m: (m.cwd, key_func(m)), reverse=False)
        else:
            result.sort(key=key_func, reverse=reverse)
        if limit:
            result = result[:limit]
        return result

    def get_session(self, ident: str) -> tuple[SessionMeta, list[dict]]:
        """按 rel_path 或 session id（支持前缀）定位 session。"""
        metas = self.scan()
        # 精确路径
        for m in metas:
            if m.rel_path == ident or m.path == ident:
                _, entries, _ = self._load(Path(m.path))
                return m, entries
        # id 前缀
        matches = [m for m in metas if m.id.startswith(ident)]
        if len(matches) == 1:
            _, entries, _ = self._load(Path(matches[0].path))
            return matches[0], entries
        if len(matches) > 1:
            raise ValueError(f"id 前缀 {ident!r} 匹配到多个 session: {[m.id for m in matches]}")
        raise KeyError(f"未找到 session: {ident!r}")

    def delete_session(self, ident: str, permanent: bool = False) -> SessionMeta:
        meta, _ = self.get_session(ident)
        path = Path(meta.path)
        if permanent:
            path.unlink()
        else:
            trash_dir = self.root / TRASH_DIRNAME
            trash_dir.mkdir(parents=True, exist_ok=True)
            stamp = time.strftime("%Y%m%d-%H%M%S")
            dest = trash_dir / f"{stamp}__{path.name}"
            shutil.move(str(path), str(dest))
        self._cache.pop(str(path), None)
        return meta

    def dirs_summary(self) -> list[dict]:
        """按 cwd 汇总：会话数、最近活动时间、总大小。"""
        groups: dict[str, dict] = {}
        for m in self.scan():
            g = groups.setdefault(
                m.cwd, {"cwd": m.cwd, "count": 0, "latest": None, "total_bytes": 0}
            )
            g["count"] += 1
            g["total_bytes"] += m.size_bytes
            if m.updated and (g["latest"] is None or m.updated > g["latest"]):
                g["latest"] = m.updated
        return sorted(groups.values(), key=lambda g: g["latest"] or "", reverse=True)