#!/usr/bin/env python3
"""对拍工具：两版 sessions_lib 的读/写行为一致性验证（零依赖，纯 stdlib）。

用法：
  python3 dev/duipai.py snapshot <libdir> <tag>   # 重建假数据 + 生成快照
  python3 dev/duipai.py diff <tagA> <tagB>        # 比较两份快照（仅允许 q_hits 差异）
  python3 dev/duipai.py smoke  <libdir>           # 只跑一次冒烟（打印关键结果）

每次修改数据层后跑一遍：`snapshot <旧lib> old && snapshot <新lib> new && diff old new`。
快照落在 /tmp/sessionbox_baseline/，假数据落在 /tmp/sessionbox_fixdata/（不会碰真实目录）。

设计要点：
- 覆盖全部 6 个来源（pi / agy / claude-code / codex / opencode / hermes）的
  读路径（query / get_session / 全文搜索）与写路径（delete→回收站）。
- 快照字段做归一化：文件 mtime、agy 的 birthtime 派生时间每次重建都会变，
  统一替换成占位符后再比较，其余字段必须逐字节一致。
- diff 对 q_hits 字段放行（搜索命中数依赖缓存状态），其余字段必须一致。
"""
from __future__ import annotations

import json
import re
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

ROOT = Path("/tmp/sessionbox_fixdata")          # 假数据
BASELINE = Path("/tmp/sessionbox_baseline")     # 快照

WORKSPACE = Path(__file__).resolve().parent.parent  # sessionbox 根目录


# ---------------------------------------------------------------- 假数据

def build_fixtures() -> None:
    """在 /tmp/sessionbox_fixdata 下重建全 6 来源的假会话。"""
    shutil.rmtree(ROOT, ignore_errors=True)

    # ---- pi（JSONL 树）
    sd = ROOT / "sessions" / "--home-xinyunliu-workspace-proj--"
    sd.mkdir(parents=True)
    def dump(path, rows):
        with open(path, "w", encoding="utf-8") as fh:
            for r in rows:
                fh.write(json.dumps(r, ensure_ascii=False) + "\n")

    dump(sd / "2026-12-01T10-00-00-000Z_01f1aaaa-0000-4000-8000-000000000001.jsonl", [
        {"type": "session", "version": 3, "id": "01f1aaaa-0000-4000-8000-000000000001",
         "timestamp": "2026-12-01T10:00:00.000Z", "cwd": "/home/xinyunliu/workspace/proj"},
        {"type": "model_change", "id": "m01", "parentId": None, "timestamp": "2026-12-01T10:00:01.000Z",
         "provider": "openai", "modelId": "gpt-5"},
        {"type": "message", "id": "e01", "parentId": "m01", "timestamp": "2026-12-01T10:00:02.000Z",
         "message": {"role": "user", "content": [{"type": "text", "text": "帮我检查显存占用"}],
                     "timestamp": 1764300002000}},
        {"type": "message", "id": "e02", "parentId": "e01", "timestamp": "2026-12-01T10:00:05.000Z",
         "message": {"role": "assistant",
                     "content": [{"type": "thinking", "thinking": "要查显存"},
                                 {"type": "text", "text": "我来查一下"},
                                 {"type": "toolCall", "name": "bash", "arguments": {"cmd": "nvidia-smi"}}],
                     "usage": {"totalTokens": 123, "cost": {"total": 0.01}}}},
        {"type": "message", "id": "e03", "parentId": "e02", "timestamp": "2026-12-01T10:00:06.000Z",
         "message": {"role": "toolResult", "toolName": "bash", "content": "显存 24GB 可用\n<reviewed/>"}},
        {"type": "message", "id": "e04", "parentId": "e03", "timestamp": "2026-12-01T10:00:09.000Z",
         "message": {"role": "assistant", "content": [{"type": "text", "text": "共 24GB 可用"}],
                     "usage": {"totalTokens": 20}}},
        {"type": "compaction", "id": "c01", "parentId": "e04", "timestamp": "2026-12-01T10:05:00.000Z",
         "summary": "前情概要", "usage": {"totalTokens": 50}},
        {"type": "message", "id": "e05", "parentId": "c01", "timestamp": "2026-12-01T10:05:10.000Z",
         "message": {"role": "user", "content": "继续"}},
        {"type": "session_info", "id": "s01", "parentId": "e05",
         "timestamp": "2026-12-01T11:00:00.000Z", "name": "显存排查"},
    ])
    dump(sd / "2026-12-02T09-00-00-000Z_01f1bbbb-0000-4000-8000-000000000002.jsonl", [
        {"type": "session", "version": 3, "id": "01f1bbbb-0000-4000-8000-000000000002",
         "timestamp": "2026-12-02T09:00:00.000Z", "cwd": "/home/xinyunliu/workspace/proj"},
        {"type": "message", "id": "x01", "parentId": None, "timestamp": "2026-12-02T09:00:01.000Z",
         "message": {"role": "user", "content": "引言问题"}},
        {"type": "message", "id": "x02", "parentId": "x01", "timestamp": "2026-12-02T09:00:02.000Z",
         "message": {"role": "assistant", "content": "回答A"}},
        {"type": "message", "id": "x03", "parentId": "x01", "timestamp": "2026-12-02T09:00:03.000Z",
         "message": {"role": "assistant", "content": "回答B"}},
    ])

    # ---- claude-code（JSONL）
    cd = ROOT / "claude" / "projects" / "--home-xinyunliu-workspace-proj--"
    cd.mkdir(parents=True)
    dump(cd / "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee.jsonl", [
        {"type": "user", "uuid": "u1", "parentUuid": None, "sessionId": "sess-claude-1",
         "cwd": "/home/xinyunliu/workspace/proj", "timestamp": "2026-12-03T01:00:00.000Z",
         "message": {"role": "user", "content": "修复 CI 失败"}},
        {"type": "assistant", "uuid": "a1", "parentUuid": "u1", "sessionId": "sess-claude-1",
         "timestamp": "2026-12-03T01:00:01.000Z",
         "message": {"role": "assistant",
                     "content": [{"type": "thinking", "thinking": "看看 CI"},
                                 {"type": "text", "text": "我先看日志"},
                                 {"type": "tool_use", "id": "t1", "name": "Bash",
                                  "input": {"command": "make"}}],
                     "model": "claude-opus-4",
                     "usage": {"input_tokens": 100, "output_tokens": 50}}},
        {"type": "user", "uuid": "u2", "parentUuid": "a1", "sessionId": "sess-claude-1",
         "timestamp": "2026-12-03T01:00:02.000Z",
         "message": {"role": "user",
                     "content": [{"type": "tool_result", "tool_use_id": "t1",
                                  "content": [{"type": "text", "text": "make ok"}], "is_error": False},
                                 {"type": "text", "text": "继续"}]}},
        {"type": "summary", "uuid": "s1", "parentUuid": "u2", "timestamp": "2026-12-03T01:00:03.000Z",
         "summary": "已修复 CI"},
        {"type": "system", "uuid": "sy1", "parentUuid": "s1", "timestamp": "2026-12-03T01:00:04.000Z",
         "content": "检查点保存"},
    ])

    # ---- codex（JSONL rollout）
    cxdir = ROOT / "codex" / "sessions" / "2026" / "12" / "03"
    cxdir.mkdir(parents=True)
    dump(cxdir / "rollout-2026-12-03T02:00:00Z-01234567-89ab-cdef-0123-456789abcdef.jsonl", [
        {"type": "session_meta", "timestamp": "2026-12-03T02:00:00.000Z",
         "payload": {"id": "codex-sess-1", "cwd": "/home/xinyunliu/workspace/proj"}},
        {"type": "response_item", "timestamp": "2026-12-03T02:00:01.000Z",
         "payload": {"type": "message", "role": "user",
                     "content": [{"type": "input_text", "text": "这是什么"}]}},
        {"type": "response_item", "timestamp": "2026-12-03T02:00:02.000Z",
         "payload": {"type": "message", "role": "assistant",
                     "content": [{"type": "output_text", "text": "这是一个项目"}]}},
        {"type": "response_item", "timestamp": "2026-12-03T02:00:03.000Z",
         "payload": {"type": "reasoning", "summary": [{"text": "思考中"}]}},
        {"type": "response_item", "timestamp": "2026-12-03T02:00:04.000Z",
         "payload": {"type": "function_call", "name": "shell", "call_id": "call-1",
                     "arguments": '{"cmd":"ls"}'}},
        {"type": "response_item", "timestamp": "2026-12-03T02:00:05.000Z",
         "payload": {"type": "function_call_output", "call_id": "call-1",
                     "output": [{"type": "output_text", "text": "src\n"}]}},
        {"type": "event_msg", "timestamp": "2026-12-03T02:00:06.000Z",
         "payload": {"type": "token_count",
                     "info": {"total_token_usage": {"total_tokens": 999}}}},
        {"type": "event_msg", "timestamp": "2026-12-03T02:00:07.000Z",
         "payload": {"type": "agent_message", "content": []}},
    ])

    # ---- antigravity（SQLite .db + summaries + transcript）
    gh = ROOT / "gemini"
    (gh / "antigravity-cli" / "conversations").mkdir(parents=True)
    (gh / "antigravity").mkdir(parents=True)
    logs = gh / "antigravity-cli" / "brain" / "agy-user-1" / ".system_generated" / "logs"
    logs.mkdir(parents=True)
    con = sqlite3.connect(gh / "antigravity-cli" / "conversations" / "agy-user-1.db")
    con.execute("CREATE TABLE trajectory_metadata_blob (data BLOB)")
    con.execute("INSERT INTO trajectory_metadata_blob VALUES (?)", (b"\x08",))
    con.commit(); con.close()

    con = sqlite3.connect(gh / "antigravity" / "conversation_summaries.db")
    con.execute("""CREATE TABLE conversation_summaries (
        conversation_id TEXT, title TEXT, preview TEXT, step_count INTEGER,
        last_modified_time TEXT, workspace_uris TEXT, last_user_input_time TEXT)""")
    con.execute("INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?,?)",
                ("agy-user-1", "agy 会话", "agy 首条预览", 3,
                 "2026-12-04 01:02:03.123456789+00:00",
                 '["file:///home/xinyunliu/workspace/proj"]',
                 "2026-12-04 01:01:00+00:00"))
    con.commit(); con.close()

    transcript = [
        {"step_index": 0, "type": "USER_INPUT", "status": "completed",
         "created_at": "2026-12-04T01:00:00.000Z",
         "content": "<USER_REQUEST>你好</USER_REQUEST><ADDITIONAL_METADATA>噪音</ADDITIONAL_METADATA>"},
        {"step_index": 1, "type": "MODEL", "status": "completed",
         "created_at": "2026-12-04T01:00:01.000Z", "content": "你好！"},
        {"step_index": 2, "type": "RUN_COMMAND", "status": "completed",
         "created_at": "2026-12-04T01:00:02.000Z",
         "content": "Created At: ...\nCompleted At: ...\nOutput:\nnvidia-smi 输出\n<truncated 5 lines>"},
        {"step_index": 3, "type": "AGENCY_TOOL_CALL", "status": "failed",
         "created_at": "2026-12-04T01:00:03.000Z", "content": "exited with code 1\nerror"},
        {"step_index": 4, "type": "GENERIC", "status": "completed",
         "created_at": "2026-12-04T01:00:04.000Z", "content": "盲消息"},
    ]
    for name in ("transcript.jsonl", "transcript_full.jsonl"):
        dump(logs / name, transcript)

    # ---- opencode（共享 SQLite）
    od = ROOT / "opencode"; od.mkdir(parents=True)
    con = sqlite3.connect(od / "opencode.db")
    con.execute("""CREATE TABLE session (
        id TEXT PRIMARY KEY, parent_id TEXT, directory TEXT, title TEXT, cost REAL,
        tokens_input INTEGER, tokens_output INTEGER, tokens_cache_read INTEGER,
        tokens_cache_write INTEGER, model TEXT, time_created INTEGER, time_updated INTEGER)""")
    con.execute("CREATE TABLE message (id TEXT NOT NULL, session_id TEXT,"
                " time_created INTEGER NOT NULL, data TEXT)")
    con.execute("CREATE TABLE part (id TEXT NOT NULL, session_id TEXT, message_id TEXT,"
                " time_created INTEGER NOT NULL, data TEXT)")
    con.execute("INSERT INTO session VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                ("op-sess-1", None, "/home/xinyunliu/workspace/proj", "opend 会话", 0.5,
                 100, 50, 10, 5, '{"providerID":"openai","id":"gpt-5"}',
                 1733000000000, 1733000100000))
    con.execute("INSERT INTO message VALUES (?,?,?,?)",
                ("op-m1", "op-sess-1", 1733000000000,
                 json.dumps({"role": "user", "parentID": None,
                             "time": {"created": 1733000000000}})))
    con.execute("INSERT INTO part VALUES (?,?,?,?,?)",
                ("p1", "op-sess-1", "op-m1", 1733000000000,
                 json.dumps({"type": "text", "text": "查一下"})))
    con.execute("INSERT INTO message VALUES (?,?,?,?)",
                ("op-m2", "op-sess-1", 1733000010000,
                 json.dumps({"role": "assistant", "parentID": "op-m1",
                             "time": {"created": 1733000010000},
                             "modelID": "gpt-5", "providerID": "openai",
                             "tokens": {"total": 3}})))
    con.execute("INSERT INTO part VALUES (?,?,?,?,?)",
                ("p2", "op-sess-1", "op-m2", 1733000010000,
                 json.dumps({"type": "tool", "tool": "bash", "callID": "c1",
                             "state": {"input": {"cmd": "pwd"}, "output": "/proj",
                                       "status": "completed"}})))
    con.execute("INSERT INTO part VALUES (?,?,?,?,?)",
                ("p3", "op-sess-1", "op-m2", 1733000010001,
                 json.dumps({"type": "text", "text": "结果是 /proj"})))
    con.commit(); con.close()

    # ---- hermes（共享 SQLite）
    hd = ROOT / "hermes"; hd.mkdir(parents=True)
    con = sqlite3.connect(hd / "state.db")
    con.execute("""CREATE TABLE sessions (
        id TEXT, display_name TEXT, title TEXT, cwd TEXT, started_at REAL, ended_at REAL,
        message_count INTEGER, tool_call_count INTEGER, input_tokens INTEGER,
        output_tokens INTEGER, model TEXT, estimated_cost_usd REAL)""")
    con.execute("""CREATE TABLE messages (
        id INTEGER, session_id TEXT, role TEXT, content TEXT, tool_calls TEXT,
        tool_name TEXT, timestamp REAL, reasoning TEXT)""")
    con.execute("INSERT INTO sessions VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                ("herm-sess-1", None, "hermes 会话", "/home/xinyunliu/workspace/proj",
                 1733000000, 1733000100, 2, 0, 30, 20, "gemini-2.5", 0.1))
    con.execute("INSERT INTO messages VALUES (?,?,?,?,?,?,?,?)",
                (1, "herm-sess-1", "user", "第一问", None, None, 1733000000, None))
    con.execute("INSERT INTO messages VALUES (?,?,?,?,?,?,?,?)",
                (2, "herm-sess-1", "assistant", "第一答", None, None, 1733000050, "推理过程"))
    con.commit(); con.close()


# ---------------------------------------------------------------- 快照

def _store(libdir: str):
    sys.path.insert(0, libdir)
    from sessions_lib import MultiStore
    return MultiStore.create(
        session_dir=str(ROOT / "sessions"),
        gemini_dir=str(ROOT / "gemini"),
        claude_dir=str(ROOT / "claude"),
        codex_dir=str(ROOT / "codex"),
        opencode_dir=str(ROOT / "opencode"),
        hermes_dir=str(ROOT / "hermes"),
    )


def _norm(m):
    """mtime / agy 派生时间每次重建都变，归一化为占位符。"""
    return ("<mtime>", "<mtime>") if m.source.startswith("antigravity") else (m.created, m.updated)


def snapshot(libdir: str, tag: str):
    BASELINE.mkdir(parents=True, exist_ok=True)
    store = _store(libdir)
    print(f"libdir={libdir} tag={tag} sources={list(store.stores)}")
    from sessions_lib import MultiStore

    # 读路径：全量 query + 每来源详情 + 全文搜索
    def dump():
        out = []
        for m in store.query(sort="created_asc"):
            created, updated = _norm(m)
            out.append((m.id, m.source, m.rel_path, m.cwd, created, updated, m.name,
                        m.n_messages, m.n_user, m.n_assistant, m.n_tool_calls,
                        m.n_tool_results, m.n_roots, m.n_branch_points,
                        m.n_compactions, m.total_tokens, m.total_cost,
                        m.first_user_text[:10], m.models))
        return out

    query = dump()
    # 先跑一轮全文搜索，让缓存的 meta 带上 q_hits（diff 对 q_hits 放行，
    # 其余字段必须一致）
    store.query(q="显存")
    ids = ["01f1aaaa", "01f1bbbb", "sess-claude", "codex-sess", "agy-user",
           "op-sess", "herm-sess"]
    details = []
    for ident in ids:
        try:
            meta, entries = store.get_session(ident)
        except Exception as exc:  # noqa: BLE001
            raise SystemExit(f"get_session({ident}) FAILED: {exc!r}")
        dmeta = meta.to_dict()
        dmeta["created"], dmeta["updated"] = _norm(meta)
        dmeta["mtime"] = "<mtime>"
        details.append((meta.source, meta.id, json.dumps(
            {"meta": dmeta, "entries": [
                {k: v for k, v in e.items() if k not in ("id", "timestamp")}
                for e in entries]}, ensure_ascii=False, sort_keys=True)))

    # 写路径：删 pi → 回收站；再验证回收站文件不再被 scan
    trash_copy = ROOT / "sessions_delete_test"
    shutil.copytree(ROOT / "sessions", trash_copy)
    store2 = MultiStore.create(
        session_dir=str(trash_copy), gemini_dir=str(ROOT / "gemini"),
        claude_dir=str(ROOT / "claude"), codex_dir=str(ROOT / "codex"),
        opencode_dir=str(ROOT / "opencode"), hermes_dir=str(ROOT / "hermes"),
    )
    deleted = store2.delete_session("01f1bbbb")
    trash_files = sorted(p.name for p in trash_copy.rglob(".trash/*"))
    gone = not any(m.id.startswith("01f1bbbb") for m in store2.scan())

    payload = {
        "query": query,
        "details": details,
        "delete": {
            "deleted_id": deleted.id[:8],
            "trash_files": trash_files,
            "scan_excludes_trash": gone,
        },
    }
    out = BASELINE / f"snapshot.{tag}.json"
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=1))
    print(f"snapshot written: {out}  (sessions={len(query)})")


def diff(tag_a: str, tag_b: str) -> int:
    a = json.loads((BASELINE / f"snapshot.{tag_a}.json").read_text())
    b = json.loads((BASELINE / f"snapshot.{tag_b}.json").read_text())
    problems = []

    if a["query"] != b["query"]:
        problems.append("query 输出不一致")

    # 回收站文件名带 wall-clock 时间戳（YYYYMMDD-HHMMSS__ 前缀），两次运行必然不同，
    # 归一化后再比较（对应历史结论：写路径仅 wall-clock 时间戳差异）
    def norm_trash(d):
        files = sorted(re.sub(r"^\d{8}-\d{6}__", "", f) for f in d["trash_files"])
        return {**d, "trash_files": files}

    if norm_trash(a["delete"]) != norm_trash(b["delete"]):
        problems.append(f"delete 行为不一致: {a['delete']} vs {b['delete']}")

    wrap_a = {(d[0], d[1]): json.loads(d[2]) for d in a["details"]}
    wrap_b = {(d[0], d[1]): json.loads(d[2]) for d in b["details"]}
    if set(wrap_a) != set(wrap_b):
        problems.append("详情会话集合不一致")
    for key in wrap_a:
        if wrap_a[key]["entries"] != wrap_b[key]["entries"]:
            problems.append(f"{key} entries 不一致")
        for field in wrap_a[key]["meta"]:
            va = wrap_a[key]["meta"][field]
            vb = wrap_b[key]["meta"][field]
            if va != vb and not (field == "q_hits" and va >= 0 and vb >= 0):
                problems.append(f"{key} meta.{field}: {va!r} vs {vb!r}")

    if problems:
        print("差异：")
        for p in problems:
            print("  -", p)
        return 1
    print(f"对拍通过：{tag_a} ↔ {tag_b} 读/写路径完全一致（q_hits 差异可接受）")
    return 0


def smoke(libdir: str):
    store = _store(libdir)
    metas = store.query()
    print(f"smoke: {len(metas)} sessions from {list(store.stores)}")
    meta, entries = store.get_session(metas[0].id[:8])
    print(f"  get_session({meta.id[:8]}) -> {len(entries)} entries [{meta.source}]")
    hits = store.query(q="显存")
    print(f"  q=显存 -> {[m.id[:8] for m in hits]}")


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        return 1
    cmd = sys.argv[1]
    if cmd == "snapshot" and len(sys.argv) == 4:
        build_fixtures()
        snapshot(sys.argv[2], sys.argv[3])
    elif cmd == "diff" and len(sys.argv) == 4:
        return diff(sys.argv[2], sys.argv[3])
    elif cmd == "smoke" and len(sys.argv) == 3:
        build_fixtures()
        smoke(sys.argv[2])
    else:
        print(__doc__)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
