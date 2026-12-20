#!/usr/bin/env python3
"""Session Box（Agent Session Box）— 多 agent 会话浏览与管理工具（CLI + 本地 Web GUI）。

命令行：sbox（本文件即入口；可用 `ln -sf sbox.py ~/.local/bin/sbox` 接入）。

用法示例:
  python3 sbox.py serve                 # 启动 Web GUI（自动打开浏览器）
  python3 sbox.py list                  # 列出所有 session
  python3 sbox.py list --cwd ~/workspace/rocm_devel --since 2026-12-01
  python3 sbox.py show <id前缀或路径>    # 查看会话内容摘要
  python3 sbox.py delete <id>           # 删除（移入回收站）
  python3 sbox.py delete <id> --permanent --yes
"""
from __future__ import annotations

import argparse
import ctypes
import ctypes.util
import json
import secrets
import socket
import sys
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from sessions_lib import MultiStore, extract_text

WEB_DIR = Path(__file__).parent / "web"
DEFAULT_PORT = 8765

SOURCE_LABELS = {
    "pi": "pi",
    "antigravity-cli": "agy-cli",
    "antigravity-ide": "agy-ide",
    "claude-code": "claude",
    "codex": "codex",
    "opencode": "opencode",
    "hermes": "hermes",
}
SOURCE_KEYS = {v: k for k, v in SOURCE_LABELS.items()}


def _get_ifaddrs_ipv4() -> dict[str, list[str]]:
    """通过 libc getifaddrs() 枚举所有网卡的 IPv4 地址（Linux/macOS 通用）。

    返回 {网卡名: [ip, ...]}。比“UDP connect 探测出口”可靠：不会被代理/蜜网卡
    劫持，也不会漏掉默认路由之外的网卡。
    """
    class SockAddr(ctypes.Structure):
        _fields_ = [("sa_family", ctypes.c_ushort),
                    ("sa_data", ctypes.c_ubyte * 14)]

    class IfAddrs(ctypes.Structure):
        pass
    IfAddrs._fields_ = [
        ("ifa_next", ctypes.POINTER(IfAddrs)),
        ("ifa_name", ctypes.c_char_p),
        ("ifa_flags", ctypes.c_uint),
        ("ifa_addr", ctypes.POINTER(SockAddr)),
        ("ifa_netmask", ctypes.POINTER(SockAddr)),
        ("ifa_ifu", ctypes.c_void_p),
        ("ifa_data", ctypes.c_void_p),
    ]

    libc = ctypes.CDLL(ctypes.util.find_library("c") or "libc.so.6")
    libc.getifaddrs.argtypes = [ctypes.POINTER(ctypes.POINTER(IfAddrs))]
    libc.getifaddrs.restype = ctypes.c_int
    libc.freeifaddrs.argtypes = [ctypes.POINTER(IfAddrs)]

    head = ctypes.POINTER(IfAddrs)()
    if libc.getifaddrs(ctypes.byref(head)) != 0:
        return {}
    out: dict[str, list[str]] = {}
    try:
        cur = head
        while cur:
            ifa = cur.contents
            addr = ifa.ifa_addr
            if addr and addr.contents.sa_family == socket.AF_INET:
                raw = ctypes.string_at(addr, 8)  # family(2) + port(2) + addr(4)
                ip = socket.inet_ntoa(raw[4:8])
                out.setdefault(ifa.ifa_name.decode("utf-8", "replace"), []).append(ip)
            cur = ifa.ifa_next
    finally:
        if head:
            libc.freeifaddrs(head)
    return out


def _default_route_iface() -> str | None:
    """读取 Linux /proc/net/route，返回默认路由（0.0.0.0/0）所在网卡名。"""
    try:
        with open("/proc/net/route", encoding="ascii") as f:
            next(f)  # 表头
            for line in f:
                parts = line.split()
                if len(parts) >= 4 and parts[1] == "00000000":  # 目的 0.0.0.0
                    return parts[0]
    except (OSError, StopIteration):
        pass
    return None


def _is_usable_lan_ip(ip: str, ifname: str) -> bool:
    """该地址是否适合作为“局域网访问”地址。

    排除：回环、链路本地、代理工具（Clash/meta 等）的 fake-ip 保留段
    198.18.0.0/15，以及 docker/veth/tap/tun 等虚拟网卡——这些地址对
    局域网内其它机器不可达，打印出来只会误导。
    """
    if ip.startswith("127.") or ip.startswith("169.254."):
        return False
    octets = ip.split(".")
    if len(octets) == 4 and octets[0] == "198" and octets[1] == "18":
        return False
    low = ifname.lower()
    for prefix in ("lo", "docker", "veth", "br-", "virbr", "tap", "tun",
                   "vbox", "vmnet", "utun"):
        if low == prefix or low.startswith(prefix):
            return False
    return True


def _lan_ips() -> list[str]:
    """探测本机局域网 IPv4 地址，用于打印远程访问 URL。

    优先返回默认路由所在网卡的地址（这才是局域网内其它机器真正能连到的
    IP），再补充其它可达网卡；跳过回环/虚拟/代理 fake-ip 等不可达地址。
    """
    per_iface = _get_ifaddrs_ipv4()
    if not per_iface:
        # 兜底（如 Windows 无 getifaddrs）：UDP connect 探测出口路由 / 主机名解析
        found: list[str] = []
        for target in ("8.8.8.8", "192.168.1.1"):
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                    s.connect((target, 80))
                    ip = s.getsockname()[0]
                    if _is_usable_lan_ip(ip, ""):
                        found.append(ip)
            except OSError:
                continue
        if not found:
            try:
                for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
                    ip = info[4][0]
                    if _is_usable_lan_ip(ip, "?"):
                        found.append(ip)
            except OSError:
                pass
        return list(dict.fromkeys(found))

    default_if = _default_route_iface()
    ifaces = list(per_iface)
    if default_if in per_iface:
        ifaces.remove(default_if)
        ifaces.insert(0, default_if)

    out: list[str] = []
    seen: set[str] = set()
    for name in ifaces:
        for ip in per_iface[name]:
            if ip in seen or not _is_usable_lan_ip(ip, name):
                continue
            seen.add(ip)
            out.append(ip)
    return out


# ---------------------------------------------------------------- CLI 子命令

def _add_dir_opts(parser: argparse.ArgumentParser) -> None:
    """各子命令共有的目录覆盖选项。"""
    parser.add_argument("--session-dir", default=None,
                        help="pi 会话目录（默认 ~/.pi/agent/sessions）")
    parser.add_argument("--gemini-dir", default=None,
                        help="antigravity/gemini 数据目录（默认 ~/.gemini）")
    parser.add_argument("--claude-dir", default=None,
                        help="claude-code 配置目录（默认 $CLAUDE_CONFIG_DIR 或 ~/.claude，"
                             "会话在其 projects/ 下）")
    parser.add_argument("--codex-dir", default=None,
                        help="codex 数据目录（默认 $CODEX_HOME 或 ~/.codex）")
    parser.add_argument("--opencode-dir", default=None,
                        help="opencode 数据目录（默认 ~/.local/share/opencode）")
    parser.add_argument("--hermes-dir", default=None,
                        help="hermes 数据目录（默认 ~/.hermes）")


def _make_store(args) -> MultiStore:
    """从 CLI 参数构造 MultiStore（各子命令共用）。"""
    return MultiStore.create(
        args.session_dir, args.gemini_dir,
        claude_dir=args.claude_dir,
        codex_dir=args.codex_dir,
        opencode_dir=args.opencode_dir,
        hermes_dir=args.hermes_dir,
    )


def cmd_serve(args):
    store = _make_store(args)
    # 启动时生成随机访问令牌；局域网内其它机器凭 token 远程访问。
    # --no-auth 关闭鉴权（仅限本机），--token 可指定固定值。
    token = None if args.no_auth else (args.token or secrets.token_urlsafe(24))
    handler = make_handler(store, WEB_DIR, token)

    class Server(ThreadingHTTPServer):
        daemon_threads = True  # 请求线程随进程退出，不留悬挂连接

    port = args.port
    bind_host = args.host
    for _ in range(20):
        try:
            server = Server((bind_host, port), handler)
            break
        except OSError:
            port += 1
    else:
        print("错误: 找不到可用端口", file=sys.stderr)
        sys.exit(1)
    if port != args.port:
        print(f"提示: 端口 {args.port} 已被占用，改用 {port}", flush=True)

    url_suffix = f"?token={token}" if token else ""
    if bind_host in ("0.0.0.0", "::"):
        print(f"Session Box（局域网模式）: http://127.0.0.1:{port}{url_suffix}", flush=True)
        for ip in _lan_ips():
            print(f"  局域网访问: http://{ip}:{port}{url_suffix}", flush=True)
    else:
        print(f"Session Box: http://{bind_host}:{port}{url_suffix}", flush=True)
    if token:
        print(f"访问令牌: {token}（远程机器需在 URL 带 ?token= 或在请求头 X-Auth-Token 提供）", flush=True)
    print(f"数据源: {', '.join(store.stores.keys())}", flush=True)
    print("Ctrl+C 退出", flush=True)
    if not args.no_browser:
        open_host = "127.0.0.1" if bind_host in ("0.0.0.0", "::") else bind_host
        webbrowser.open(f"http://{open_host}:{port}{url_suffix}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n再见")


def _fmt_time(iso: str | None) -> str:
    return (iso or "-")[:16].replace("T", " ")


def cmd_list(args):
    store = _make_store(args)
    sources = [SOURCE_KEYS[args.source]] if args.source else None
    metas = store.query(
        sources=sources,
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
    print(f"{'ID':10} {'来源':8} {'创建':16} {'最后活动':16} {'消息':>5} {'工具':>5} {'tokens':>10}  CWD / 名称")
    for m in metas:
        label = m.name or m.first_user_text.replace("\n", " ")[:40]
        marker = " *" if m.is_active else ""
        print(
            f"{m.id[:8]:10} {SOURCE_LABELS.get(m.source, m.source):8} {_fmt_time(m.created):16} "
            f"{_fmt_time(m.updated):16} {m.n_messages:>5} {m.n_tool_calls:>5} {m.total_tokens:>10}  {m.cwd}{marker}"
        )
        if m.name or m.first_user_text:
            print(f"{'':90} └ {label[:70]}")
    print(f"\n共 {len(metas)} 个 session（* 为当前活动会话）")


def _format_entry(e: dict) -> str | None:
    """把单个 entry 格式化为单行摘要；忽略的类型返回 None。"""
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
            line = " ".join(t.replace("\n", " ")[:60] for t in texts)
            suffix = f"  [tool: {', '.join(calls)}]" if calls else ""
            return f"[{ts}] assistant: {line[:100]}{suffix}"
        if role == "toolResult":
            text = extract_text(content).replace("\n", " ")[:80]
            return f"[{ts}] toolResult({msg.get('toolName')}): {text}"
        text = extract_text(content).replace("\n", " ")[:100]
        return f"[{ts}] {role}: {text}"
    if etype == "compaction":
        return f"[{ts}] === compaction: {(e.get('summary') or '')[:80]}"
    if etype == "branch_summary":
        return f"[{ts}] === branch_summary: {(e.get('summary') or '')[:80]}"
    if etype == "model_change":
        return f"[{ts}] === model: {e.get('provider')}/{e.get('modelId')}"
    if etype == "session_info":
        return f"[{ts}] === name: {e.get('name')}"
    if etype == "label":
        return f"[{ts}] === label: {e.get('label')}"
    # 其余类型（usage/custom/thinking_level_change）忽略
    return None


def _store_call(fn):
    """执行可能以 KeyError / ValueError 报错的 store 调用；失败时统一报错退出。"""
    try:
        return fn()
    except (KeyError, ValueError) as exc:
        print(f"错误: {exc}", file=sys.stderr)
        sys.exit(1)


def cmd_show(args):
    store = _make_store(args)
    meta, entries = _store_call(lambda: store.get_session(args.session))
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
    for e in entries:
        line = _format_entry(e)
        if line:
            print(line)


def cmd_delete(args):
    store = _make_store(args)
    meta = _store_call(lambda: store.get_meta(args.session))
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
        store.delete_session(args.session)
        print(f"已移入回收站: {store.last_trash}" if store.last_trash else "已移入回收站")


def cmd_rename(args):
    store = _make_store(args)
    meta = _store_call(lambda: store.rename_session(args.session, args.name))
    print(f"session : {meta.id}")
    print(f"名称    : {meta.name or '（已清除）'}")


def cmd_dirs(args):
    store = _make_store(args)
    for d in store.dirs_summary():
        size_mb = d["total_bytes"] / 1024 / 1024
        src = SOURCE_LABELS.get(d["source"], d["source"])
        print(f"{d['count']:>4} 个  [{src:8}] 最近 {_fmt_time(d['latest'])}  {size_mb:7.1f} MB  {d['cwd']}")


def cmd_agentview(args):
    """交互式终端 TUI（对标 agy agentview）：浏览/过滤/查看/管理多 agent 会话。"""
    from tui import run_agentview
    store = _make_store(args)
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        print("错误: agentview 需要交互式终端（TTY）。请用非交互子命令（list/show/...）。",
              file=sys.stderr)
        sys.exit(1)
    run_agentview(store)


# ---------------------------------------------------------------- HTTP 服务

def make_handler(store, web_dir: Path, token: str | None = None):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *fmt_args):  # 静默访问日志
            pass

        def _authorized(self, params: dict) -> bool:
            """令牌校验：query 的 token、请求头 X-Auth-Token 或 Bearer 均可。"""
            if token is None:  # --no-auth 关闭鉴权
                return True
            supplied = params.get("token") or self.headers.get("X-Auth-Token", "")
            if not supplied:
                auth = self.headers.get("Authorization", "")
                if auth.startswith("Bearer "):
                    supplied = auth[len("Bearer "):].strip()
            return bool(supplied) and secrets.compare_digest(supplied, token)

        def _origin_ok(self) -> bool:
            """CSRF 防护：浏览器跨站请求会带 Origin 头；若 Origin 与 Host 不一致
            则拒绝（非浏览器请求无 Origin，直接放行）。"""
            origin = self.headers.get("Origin")
            if not origin:
                return True
            host = self.headers.get("Host", "")
            if not host:
                return False
            return origin.rstrip("/") in (f"http://{host}", f"https://{host}")

        def _send(self, code: int, body: bytes, ctype: str):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_json(self, obj, code=200):
            self._send(code, json.dumps(obj, ensure_ascii=False).encode(), "application/json; charset=utf-8")

        def _parse_path(self) -> tuple[str, dict]:
            # http.server 用 latin-1 解码路径；还原原始字节再按 utf-8 解码，
            # 以兼容未 percent-encode 的原始 UTF-8 请求（如某些 curl 用法）
            raw = self.path.encode("latin-1", errors="replace").decode("utf-8", errors="replace")
            parsed = urllib.parse.urlparse(raw)
            params = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}
            return parsed.path, params

        def _guard(self, params: dict) -> bool:
            """CSRF + 令牌校验；不通过时直接返回错误响应并返回 False。"""
            if not self._origin_ok():
                self._send_json({"error": "禁止跨站请求（Origin 不匹配）"}, 403)
                return False
            if not self._authorized(params):
                self._send_json({"error": "未授权：缺少或错误的访问令牌（token）"}, 401)
                return False
            return True

        def _run(self, fn, *args):
            """执行路径处理器；异常统一转为 JSON 错误响应。

            细节只进服务端日志，避免向客户端泄露路径/实现信息。
            """
            try:
                fn(*args)
            except KeyError as exc:
                self._send_json({"error": str(exc)}, 404)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, 400)
            except Exception as exc:  # noqa: BLE001
                print(f"[error] {type(exc).__name__}: {exc}", file=sys.stderr)
                self._send_json({"error": "内部错误（详见服务端输出）"}, 500)

        def do_GET(self):
            path, params = self._parse_path()
            if self._guard(params):
                self._run(self._route_get, path, params)

        def _route_get(self, path: str, params: dict):
            if path in ("/", "/index.html"):
                self._send(200, (web_dir / "index.html").read_bytes(), "text/html; charset=utf-8")
            elif path == "/api/dirs":
                self._send_json(store.stats_summary())
            elif path == "/api/sessions":
                src_param = params.get("source", "")
                sources = [s for s in src_param.split(",") if s] or None
                metas = store.query(
                    sources=sources,
                    cwd=params.get("cwd") or None,
                    since=params.get("since") or None,
                    until=params.get("until") or None,
                    q=params.get("q") or None,
                    named=True if params.get("named") == "1" else None,
                    sort=params.get("sort", "updated_desc"),
                )
                self._send_json({"sessions": [m.to_dict() for m in metas]})
            elif path == "/api/session":
                meta, entries = store.get_session(params.get("rel", ""))
                self._send_json({"meta": meta.to_dict(), "entries": entries})
            else:
                self._send_json({"error": "not found"}, 404)

        def do_POST(self):
            path, params = self._parse_path()
            if self._guard(params):
                self._run(self._handle_post, path)

        def _handle_post(self, path: str):
            length = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(length) or b"{}")
            if path == "/api/delete":
                meta = store.delete_session(body.get("rel", ""), permanent=bool(body.get("permanent")))
                self._send_json({"deleted": meta.to_dict()})
            elif path == "/api/rename":
                meta = store.rename_session(body.get("rel", ""), body.get("name", ""))
                self._send_json({"renamed": meta.to_dict()})
            else:
                self._send_json({"error": "not found"}, 404)

    return Handler


# ---------------------------------------------------------------- 入口

def main():
    parser = argparse.ArgumentParser(prog="sbox", description="Session Box（Agent Session Box）— 多 agent 会话浏览与管理工具")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("serve", help="启动 Web GUI")
    p.add_argument("--host", default="127.0.0.1",
                   help="监听地址；0.0.0.0 允许局域网访问（需携带令牌）")
    p.add_argument("--port", type=int, default=DEFAULT_PORT)
    p.add_argument("--token", default=None,
                   help="固定访问令牌（默认每次启动随机生成；应使用 URL 安全字符）")
    p.add_argument("--no-auth", action="store_true",
                   help="关闭令牌鉴权（仅限本机使用，不建议用于局域网）")
    p.add_argument("--no-browser", action="store_true")
    _add_dir_opts(p)
    p.set_defaults(func=cmd_serve)

    p = sub.add_parser("list", help="列出 session")
    p.add_argument("--cwd", default=None, help="按工作目录过滤（前缀匹配）")
    p.add_argument("--since", default=None, help="起始时间，如 2026-12-01")
    p.add_argument("--until", default=None, help="截止时间")
    p.add_argument("--query", "-q", default=None, help="全文搜索")
    p.add_argument("--named", action="store_true", help="只看有名字的")
    p.add_argument("--source", default=None,
                   choices=["pi", "agy-cli", "agy-ide", "claude", "codex", "opencode", "hermes"],
                   help="只看某个来源")
    p.add_argument("--sort", default="updated_desc",
                   choices=["updated_desc", "updated_asc", "created_desc", "created_asc", "cwd"])
    p.add_argument("--json", action="store_true")
    _add_dir_opts(p)
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("show", help="查看 session 内容摘要")
    p.add_argument("session", help="session id 前缀或文件路径")
    _add_dir_opts(p)
    p.set_defaults(func=cmd_show)

    p = sub.add_parser("delete", help="删除 session（默认移入回收站）")
    p.add_argument("session")
    p.add_argument("--permanent", action="store_true", help="永久删除")
    p.add_argument("--yes", "-y", action="store_true", help="跳过确认")
    _add_dir_opts(p)
    p.set_defaults(func=cmd_delete)

    p = sub.add_parser("rename", help="给 session 改名（追加 session_info，兼容 pi 的 /name）")
    p.add_argument("session", help="session id 前缀或文件路径")
    p.add_argument("name", help="新名称（传空字符串清除名称；仅 pi 会话支持）")
    _add_dir_opts(p)
    p.set_defaults(func=cmd_rename)

    p = sub.add_parser("dirs", help="按工作目录汇总")
    _add_dir_opts(p)
    p.set_defaults(func=cmd_dirs)

    p = sub.add_parser("agentview", help="交互式终端 TUI（对标 agy agentview）：浏览/过滤/查看/管理会话")
    _add_dir_opts(p)
    p.set_defaults(func=cmd_agentview)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()