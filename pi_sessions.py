#!/usr/bin/env python3
"""pi session 管理工具：CLI + 本地 Web GUI。

用法示例:
  python3 pi_sessions.py serve                 # 启动 Web GUI（自动打开浏览器）
  python3 pi_sessions.py list                  # 列出所有 session
  python3 pi_sessions.py list --cwd ~/workspace/rocm_devel --since 2026-12-01
  python3 pi_sessions.py show <id前缀或路径>    # 查看会话内容摘要
  python3 pi_sessions.py delete <id>           # 删除（移入回收站）
  python3 pi_sessions.py delete <id> --permanent --yes
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from sessions_lib import SessionStore, resolve_sessions_dir

WEB_DIR = Path(__file__).parent / "web"
DEFAULT_PORT = 8765


# ---------------------------------------------------------------- CLI 子命令

def cmd_serve(args):
    store = SessionStore(resolve_sessions_dir(args.session_dir))
    handler = make_handler(store, WEB_DIR)

    port = args.port
    for attempt in range(20):
        try:
            server = ThreadingHTTPServer((args.host, port), handler)
            break
        except OSError:
            port += 1
    else:
        print("错误: 找不到可用端口", file=sys.stderr)
        sys.exit(1)
    if port != args.port:
        print(f"提示: 端口 {args.port} 已被占用，改用 {port}", flush=True)

    url = f"http://{args.host}:{port}"
    print(f"Pi Session Browser: {url}", flush=True)
    print(f"sessions 目录: {store.root}", flush=True)
    print("Ctrl+C 退出", flush=True)
    if not args.no_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n再见")


def _fmt_time(iso: str | None) -> str:
    return (iso or "-")[:16].replace("T", " ")


def cmd_list(args):
    store = SessionStore(resolve_sessions_dir(args.session_dir))
    metas = store.query(
        cwd=args.cwd,
        since=args.since,
        until=args.until,
        q=args.query,
        named=True if args.named else None,
        sort=args.sort,
    )
    if args.json:
        print(json.dumps([m.to_dict() for m in metas], ensure_ascii=False, indent=2))
        return
    if not metas:
        print("（没有匹配的 session）")
        return
    print(f"{'ID':10} {'创建':16} {'最后活动':16} {'消息':>5} {'工具':>5} {'tokens':>10}  CWD / 名称")
    for m in metas:
        label = m.name or m.first_user_text.replace("\n", " ")[:40]
        marker = " *" if m.is_active else ""
        print(
            f"{m.id[:8]:10} {_fmt_time(m.created):16} {_fmt_time(m.updated):16} "
            f"{m.n_messages:>5} {m.n_tool_calls:>5} {m.total_tokens:>10}  {m.cwd}{marker}"
        )
        if m.name or m.first_user_text:
            print(f"{'':78} └ {label[:70]}")
    print(f"\n共 {len(metas)} 个 session（* 为当前活动会话）")


def cmd_show(args):
    store = SessionStore(resolve_sessions_dir(args.session_dir))
    try:
        meta, entries = store.get_session(args.session)
    except (KeyError, ValueError) as exc:
        print(f"错误: {exc}", file=sys.stderr)
        sys.exit(1)
    print(f"session : {meta.id}")
    print(f"文件    : {meta.path}")
    print(f"cwd     : {meta.cwd}")
    print(f"创建    : {meta.created}")
    print(f"最后活动: {meta.updated}")
    if meta.name:
        print(f"名称    : {meta.name}")
    if meta.parent_session:
        print(f"fork 自 : {meta.parent_session}")
    print(f"模型    : {', '.join(meta.models) or '-'}")
    print(f"统计    : {meta.n_messages} 条消息, {meta.n_tool_calls} 次工具调用, "
          f"{meta.total_tokens} tokens, 分支点 {meta.n_branch_points}, 压缩 {meta.n_compactions} 次")
    print("=" * 78)
    from sessions_lib import extract_text

    for e in entries:
        ts = (e.get("timestamp") or "")[11:19]
        etype = e.get("type")
        if etype == "message":
            msg = e.get("message") or {}
            role = msg.get("role", "?")
            if role == "assistant":
                content = msg.get("content")
                texts = []
                calls = []
                if isinstance(content, list):
                    for b in content:
                        if isinstance(b, dict):
                            if b.get("type") == "text":
                                texts.append(b.get("text", ""))
                            elif b.get("type") == "toolCall":
                                calls.append(b.get("name", "?"))
                            elif b.get("type") == "thinking":
                                texts.append("(thinking)")
                line = " ".join(t.replace("\n", " ")[:60] for t in texts)
                suffix = f"  [tool: {', '.join(calls)}]" if calls else ""
                print(f"[{ts}] assistant: {line[:100]}{suffix}")
            elif role == "toolResult":
                text = extract_text(msg.get("content")).replace("\n", " ")[:80]
                print(f"[{ts}] toolResult({msg.get('toolName')}): {text}")
            else:
                text = extract_text(msg.get("content")).replace("\n", " ")[:100]
                print(f"[{ts}] {role}: {text}")
        elif etype == "compaction":
            print(f"[{ts}] === compaction: {(e.get('summary') or '')[:80]}")
        elif etype == "branch_summary":
            print(f"[{ts}] === branch_summary: {(e.get('summary') or '')[:80]}")
        elif etype == "model_change":
            print(f"[{ts}] === model: {e.get('provider')}/{e.get('modelId')}")
        elif etype == "session_info":
            print(f"[{ts}] === name: {e.get('name')}")
        elif etype == "label":
            print(f"[{ts}] === label: {e.get('label')}")
        # 其余类型（usage/custom/thinking_level_change）忽略


def cmd_delete(args):
    store = SessionStore(resolve_sessions_dir(args.session_dir))
    try:
        meta = store.get_session(args.session)[0]
    except (KeyError, ValueError) as exc:
        print(f"错误: {exc}", file=sys.stderr)
        sys.exit(1)
    print(f"session : {meta.id}")
    print(f"cwd     : {meta.cwd}")
    print(f"创建    : {meta.created}")
    print(f"消息数  : {meta.n_messages}")
    if meta.first_user_text:
        print(f"首条消息: {meta.first_user_text[:70]}")
    if not args.yes:
        answer = input("确认删除? [y/N] ").strip().lower()
        if answer not in ("y", "yes"):
            print("已取消")
            return
    if args.permanent:
        store.delete_session(args.session, permanent=True)
        print("已永久删除")
    else:
        m = store.delete_session(args.session, permanent=False)
        print(f"已移入回收站: {store.root / '.trash'}")


def cmd_dirs(args):
    store = SessionStore(resolve_sessions_dir(args.session_dir))
    for d in store.dirs_summary():
        size_mb = d["total_bytes"] / 1024 / 1024
        print(f"{d['count']:>4} 个  最近 {_fmt_time(d['latest'])}  {size_mb:7.1f} MB  {d['cwd']}")


# ---------------------------------------------------------------- HTTP 服务

def make_handler(store: SessionStore, web_dir: Path):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *fmt_args):  # 静默访问日志
            pass

        def _send(self, code: int, body: bytes, ctype: str):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_json(self, obj, code=200):
            self._send(code, json.dumps(obj, ensure_ascii=False).encode(), "application/json; charset=utf-8")

        def do_GET(self):
            # http.server 用 latin-1 解码路径；还原原始字节再按 utf-8 解码，
            # 以兼容未 percent-encode 的原始 UTF-8 请求（如某些 curl 用法）
            raw = self.path.encode("latin-1", errors="replace").decode("utf-8", errors="replace")
            parsed = urllib.parse.urlparse(raw)
            params = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}
            try:
                if parsed.path in ("/", "/index.html"):
                    index = (web_dir / "index.html").read_bytes()
                    self._send(200, index, "text/html; charset=utf-8")
                elif parsed.path == "/api/dirs":
                    self._send_json({"dirs": store.dirs_summary(), "root": str(store.root)})
                elif parsed.path == "/api/sessions":
                    metas = store.query(
                        cwd=params.get("cwd") or None,
                        since=params.get("since") or None,
                        until=params.get("until") or None,
                        q=params.get("q") or None,
                        named=True if params.get("named") == "1" else None,
                        sort=params.get("sort", "updated_desc"),
                    )
                    self._send_json({"sessions": [m.to_dict() for m in metas]})
                elif parsed.path == "/api/session":
                    rel = params.get("rel", "")
                    meta, entries = store.get_session(rel)
                    self._send_json({"meta": meta.to_dict(), "entries": entries})
                else:
                    self._send_json({"error": "not found"}, 404)
            except KeyError as exc:
                self._send_json({"error": str(exc)}, 404)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, 400)
            except Exception as exc:  # noqa: BLE001
                self._send_json({"error": f"内部错误: {exc}"}, 500)

        def do_POST(self):
            raw = self.path.encode("latin-1", errors="replace").decode("utf-8", errors="replace")
            parsed = urllib.parse.urlparse(raw)
            try:
                length = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(length) or b"{}")
                if parsed.path == "/api/delete":
                    meta = store.delete_session(body.get("rel", ""), permanent=bool(body.get("permanent")))
                    self._send_json({"deleted": meta.to_dict()})
                else:
                    self._send_json({"error": "not found"}, 404)
            except (KeyError, ValueError) as exc:
                self._send_json({"error": str(exc)}, 400)
            except Exception as exc:  # noqa: BLE001
                self._send_json({"error": f"内部错误: {exc}"}, 500)

    return Handler


# ---------------------------------------------------------------- 入口

def main():
    parser = argparse.ArgumentParser(prog="pi_sessions", description="pi agent session 管理工具")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("serve", help="启动 Web GUI")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=DEFAULT_PORT)
    p.add_argument("--session-dir", default=None)
    p.add_argument("--no-browser", action="store_true")
    p.set_defaults(func=cmd_serve)

    p = sub.add_parser("list", help="列出 session")
    p.add_argument("--cwd", default=None, help="按工作目录过滤（前缀匹配）")
    p.add_argument("--since", default=None, help="起始时间，如 2026-12-01")
    p.add_argument("--until", default=None, help="截止时间")
    p.add_argument("--query", "-q", default=None, help="全文搜索")
    p.add_argument("--named", action="store_true", help="只看有名字的")
    p.add_argument("--sort", default="updated_desc",
                   choices=["updated_desc", "updated_asc", "created_desc", "created_asc", "cwd"])
    p.add_argument("--json", action="store_true")
    p.add_argument("--session-dir", default=None)
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("show", help="查看 session 内容摘要")
    p.add_argument("session", help="session id 前缀或文件路径")
    p.add_argument("--session-dir", default=None)
    p.set_defaults(func=cmd_show)

    p = sub.add_parser("delete", help="删除 session（默认移入回收站）")
    p.add_argument("session")
    p.add_argument("--permanent", action="store_true", help="永久删除")
    p.add_argument("--yes", "-y", action="store_true", help="跳过确认")
    p.add_argument("--session-dir", default=None)
    p.set_defaults(func=cmd_delete)

    p = sub.add_parser("dirs", help="按工作目录汇总")
    p.add_argument("--session-dir", default=None)
    p.set_defaults(func=cmd_dirs)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()