"""本机聊天。只监听 127.0.0.1。

页面和接口在同一个进程里。密钥留在数据目录，不进响应。
文生图走 poc 里现成的工具。图片按 artifact_id 从本机会话里取。
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import socket
import sys
import time
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

WEB_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(WEB_DIR, "..", ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
if WEB_DIR not in sys.path:
    sys.path.insert(0, WEB_DIR)

import content_guard
import module_tools
import chat_run
import desktop_notify
import image_run
import memory_api
import schedule_api
import resources
import tool_panels
import store
import tool_config
from packages.artifacts import ArtifactStore
from packages.artifacts import crypto as storage_crypto
from packages.artifacts.memory import MemoryStore
from services import telemetry
from services.gateway import egress

_SESSION_MESSAGES = re.compile(r"^/api/sessions/(s_[0-9a-f]{32})/messages$")
_SESSION_CHARACTER = re.compile(r"^/api/sessions/(s_[0-9a-f]{32})/character$")
_SESSION_TOOL_RUN = re.compile(r"^/api/sessions/(s_[0-9a-f]{32})/tools/([a-z][a-z0-9_]{1,47})/run$")
# #101：内置工具面板的本地草稿（ui.panel.local_draft）。GET 读正文、POST 保存、/generate 出图（SSE）。
_SESSION_TOOL_DRAFT = re.compile(
    r"^/api/sessions/(s_[0-9a-f]{32})/tools/([a-z][a-z0-9_]{1,47})/drafts/(c_[0-9a-f]{32})(/generate)?$")
_SESSION_STOP = re.compile(r"^/api/sessions/(s_[0-9a-f]{32})/stop$")
_SESSION_ATTACHMENTS = re.compile(r"^/api/sessions/(s_[0-9a-f]{32})/attachments$")
_SESSION_ATTACHMENT = re.compile(r"^/api/sessions/(s_[0-9a-f]{32})/attachments/(a_[0-9a-f]{32})$")
_SESSION_CONTENT = re.compile(r"^/api/sessions/(s_[0-9a-f]{32})/contents/(c_[0-9a-f]{32})$")
_SESSION_DELETE = re.compile(r"^/api/sessions/(s_[0-9a-f]{32})/delete$")
_SESSION = re.compile(r"^/api/sessions/(s_[0-9a-f]{32})$")
_RUN_EVENTS = re.compile(r"^/api/runs/(r_[0-9a-f]{32})/events$")
_RUN_CONTENT = re.compile(r"^/api/runs/(r_[0-9a-f]{32})/content$")
_RUN_CONFIRM = re.compile(r"^/api/runs/(r_[0-9a-f]{32})/confirm$")
_ARTIFACT = re.compile(r"^/sessions/(s_[0-9a-f]{32})/artifacts/(art_[0-9a-f]{32})$")
_STATIC = {
    "panels.js": "text/javascript; charset=utf-8",
    "app.js": "text/javascript; charset=utf-8",
    "markdown.js": "text/javascript; charset=utf-8",
    "resources.js": "text/javascript; charset=utf-8",
    "memory.js": "text/javascript; charset=utf-8",
    "schedule.js": "text/javascript; charset=utf-8",
    "app.css": "text/css; charset=utf-8",
}
_MAX_BODY = 1_000_000
# 面板 library：请求 256 KiB。没有宿主贴上的预览时响应 1 MiB。
# 12 MiB 只在宿主确实贴了预览之后才用。全图文件不超过 8 MiB，小图每张不超过 32 KiB。
_LIBRARY_BODY_MAX = 256 * 1024
_LIBRARY_RESPONSE_MAX = 1024 * 1024
_LIBRARY_DATA_URL_MAX = 12 * 1024 * 1024
# 宿主直接回答的库操作。在授权的 panel_ops 里才回答，不起沙箱。
_HOST_DIRECT_OPS = frozenset({"assets"})
_BLOB_NAME = re.compile(r"^blobs/[0-9a-f]{64}\.png$")
_PNG_MAX = 8 * 1024 * 1024
_PREVIEW_KINDS = frozenset({"full", "thumb", "video"})
_VIDEO_PREVIEW_MAX = 256 * 1024 * 1024
_TASK_PREVIEW = re.compile(r"^vt_[0-9a-f]{32}$")
_RANGE = re.compile(r"^bytes=(\d*)-(\d*)$")
_VIDEO_DATA_MIMES = frozenset({
    "video/mp4", "video/webm", "video/x-matroska", "video/quicktime", "video/x-msvideo",
})


def _static_build() -> str:
    """#101：本次服务启动时网页静态文件（含内置工具面板）的指纹。

    每个 JSON 回应都带 X-MAS-Build；页面记下第一次看到的值，之后变了就提示刷新。
    这样服务换了新代码、浏览器标签还跑着旧 app.js 时（旧页面不认识新事件，比如 tool.panel），
    用户会看到「请刷新」，而不是悄悄少了功能。
    """
    import hashlib

    digest = hashlib.sha256()
    names = sorted(_STATIC) + ["index.html"]
    for name in names:
        try:
            with open(os.path.join(WEB_DIR, "static", name), "rb") as handle:
                digest.update(name.encode("utf-8") + b"\0" + handle.read().replace(b"\r\n", b"\n"))
        except OSError:
            digest.update(name.encode("utf-8") + b"\0missing")
    ui_root = os.path.join(os.path.dirname(os.path.dirname(WEB_DIR)), "toolpacks", "builtin")
    for folder, _dirs, files in sorted(os.walk(ui_root)):
        if os.path.basename(folder) != "ui":
            continue
        for name in sorted(files):
            try:
                with open(os.path.join(folder, name), "rb") as handle:
                    rel = os.path.relpath(os.path.join(folder, name), ui_root).replace(os.sep, "/")
                    digest.update(rel.encode("utf-8") + b"\0" + handle.read().replace(b"\r\n", b"\n"))
            except OSError:
                continue
    return digest.hexdigest()[:16]


STATIC_BUILD = _static_build()
_MAX_ATTACHMENT_BODY = 12_000_000


def _bind_tool_data_dir(data_dir: str) -> str:
    """把场景视频的任务和偏好绑到宿主数据目录。

    职责：重启后仍能读到 ``video_tasks.json`` 和 ``scene_video_prefs.json``。
    沙箱仍然不能读这个目录。面板只看句柄和显示名。
    参数：``data_dir`` 是 ``App`` 的数据目录。
    返回值：真实路径。
    副作用：设置 ``sandbox.DATA_DIR``。不新增环境变量，也不放宽写文件或联网。
    """
    from services.tools import sandbox

    real = os.path.realpath(data_dir)
    sandbox.DATA_DIR = real
    return real


class App:
    def __init__(self, data_dir: str, timeout_sec: float = 120.0, storage=None, desktop_token: str | None = None):
        os.makedirs(data_dir, exist_ok=True)
        self.data_dir = data_dir
        _bind_tool_data_dir(self.data_dir)
        # 13.A（#74）：桌面壳启动令牌。None / 空 = Web 模式，不校验；非空则无令牌请求 401。
        self.desktop_token = (desktop_token or "").strip() or None
        telemetry.configure(os.path.join(data_dir, "telemetry.jsonl"))
        egress.configure(os.path.join(data_dir, "egress.jsonl"))
        self.timeout_sec = timeout_sec
        self.provider = store.ProviderStore(os.path.join(data_dir, "provider.json"))
        self.tools = tool_config.ToolConfigStore(os.path.join(data_dir, "tools.json"))
        tool_config.install(self.tools)
        # install 会把沙箱数据目录设成 tools.json 所在目录；这里再绑一次真实路径，避免被非真实路径盖掉。
        _bind_tool_data_dir(self.data_dir)
        self.identity = store.IdentityStore(os.path.join(data_dir, "identity.json"))
        # 14.B（#79）：上下文压缩设置，非法项回退默认值。
        self.context = store.ContextSettingsStore(os.path.join(data_dir, "context.json"))
        # 14.C（#80）：规划设置（目标续跑、单 Agent 规划工具），默认最严。
        self.planning = store.ContextSettingsStore(os.path.join(data_dir, "planning.json"), module="planning")
        self.artifacts = ArtifactStore(os.path.join(data_dir, "artifacts"))
        # 12.F（#62）：本地存储加密。打不开（缺密钥、密钥不对、要先迁移）就抛 StorageError，不悄悄退回明文。
        self.storage = storage if storage is not None else storage_crypto.open_storage(data_dir)
        if self.storage.created_key:
            telemetry.record("security.storage_key_created", trace_id="sto_" + uuid.uuid4().hex,
                             key_id=self.storage.key_id, key_source=self.storage.key_source)
        self.sessions = store.SessionStore(os.path.join(data_dir, "sessions"), self.artifacts, storage=self.storage)
        # 14.D（#81）：本地长期记忆（mas.memory/1），跟随 12.F 的存储模式；功能默认关闭。
        self.memory = MemoryStore(data_dir, self.storage)
        self.memory_settings = store.ContextSettingsStore(os.path.join(data_dir, "memory_settings.json"), module="memory")
        # 14.E（#82）：定时任务（mas.schedule/1，跟随 12.F 存储模式）。总开关默认关；调度线程只在 main() 里启动。
        schedule_api.install(self, data_dir)
        self.runs = chat_run.RunHub()
        # 13.B（#75）：桌面通知只在桌面壳模式挂上；文本只来自宿主模板。
        self.notify = desktop_notify.NotifyHub() if self.desktop_token else None
        if self.notify is not None:
            self.runs.observer = self.notify.observe


def bind_host(host: str) -> str:
    if host != "127.0.0.1":
        raise SystemExit("聊天服务只监听 127.0.0.1。")
    return host


class QuietHTTPServer(ThreadingHTTPServer):
    def handle_error(self, request, client_address) -> None:
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, TimeoutError)):
            return
        print(f"chat http {type(exc).__name__}", file=sys.stderr)


def make_httpd(app: App, host: str = "127.0.0.1", port: int = 8766) -> ThreadingHTTPServer:
    bind_host(host)
    handler = _handler(app)
    httpd = QuietHTTPServer((host, port), handler)
    httpd.daemon_threads = True
    return httpd


def _resolve_desktop_token(cli_value: str | None = None) -> str | None:
    """桌面令牌只经环境变量 MAS_DESKTOP_TOKEN 传入（13.D）：命令行参数会出现在进程列表里，同机其他用户可见。
    空 = 不启用（Web 模式）。"""
    if cli_value is not None:
        raise SystemExit("--desktop-token 已停用：令牌请用环境变量 MAS_DESKTOP_TOKEN 传入（不出现在进程命令行里）。")
    raw = (os.environ.get("MAS_DESKTOP_TOKEN") or "").strip()
    return raw or None


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="本机文字聊天")
    parser.add_argument("--port", type=int, default=8766, help="监听端口；0 表示让系统挑空闲端口")
    parser.add_argument(
        "--data-dir",
        default=os.environ.get("CHAT_DATA_DIR") or os.path.join(WEB_DIR, "data"),
    )
    parser.add_argument("--timeout", type=float, default=120.0)
    parser.add_argument(
        "--desktop-token",
        default=None,
        help=argparse.SUPPRESS,  # 13.D 停用：令牌只走环境变量 MAS_DESKTOP_TOKEN
    )
    parser.add_argument(
        "--ready-file",
        default=None,
        help="服务就绪后写入 JSON（port/token/url），供桌面壳读取；不指定则只打印到 stdout",
    )
    args = parser.parse_args(argv)
    token = _resolve_desktop_token(args.desktop_token)
    try:
        app = App(args.data_dir, timeout_sec=args.timeout, desktop_token=token)
    except storage_crypto.StorageError as exc:
        raise SystemExit(f"本地存储打不开（{exc.code}）：{exc.message}\n见 docs/storage-encryption.md。")
    if app.storage.created_key:
        print("已生成本地存储主密钥：" + storage_crypto.default_key_path()
              + "\n请马上备份（python apps/web/storage_tool.py export-key），丢了密钥数据无法恢复。", flush=True)
    elif app.storage.mode == "memory":
        print("仅内存会话：会话和文件不落盘，停止服务就没了。", flush=True)
    httpd = make_httpd(app, "127.0.0.1", args.port)
    port = httpd.server_address[1]
    url = f"http://127.0.0.1:{port}/"
    if token:
        url = f"{url}?desktop_token={token}"
    ready = {"schema": "mas.desktop.ready/1", "host": "127.0.0.1", "port": port, "url": url,
             "token_required": bool(token)}
    if args.ready_file:
        raw = json.dumps(ready, ensure_ascii=False)
        with open(args.ready_file, "w", encoding="utf-8") as handle:
            handle.write(raw)
    print(f"聊天页面 {url.split('?', 1)[0]}", flush=True)
    if token:
        print("desktop_token_required=1", flush=True)
    print(f"MAS_READY {json.dumps(ready, ensure_ascii=False)}", flush=True)
    app.scheduler.start()  # 14.E：总开关关着时每一拍什么都不做
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("已停止。", flush=True)
    finally:
        try:
            chat_run.stop_all(app)
        except Exception as exc:
            print(f"chat stop_all {type(exc).__name__}", file=sys.stderr)
        httpd.server_close()


def _handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args) -> None:
            return

        def do_GET(self) -> None:
            _dispatch(self, app, "GET")

        def do_POST(self) -> None:
            _dispatch(self, app, "POST")

        def do_PUT(self) -> None:
            _dispatch(self, app, "PUT")

    return Handler


def _trajectories(handler, app, query) -> None:
    """只读、仅本机：先增量导出，再按工具、Agent、技能、结局、时间查询（ADR 0006）。"""
    host = (handler.client_address or ("",))[0]
    if host not in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
        _send_json(handler, 403, {"code": "forbidden", "message": "轨迹只给本机看。"})
        return
    from services.meta.export import Exporter

    def one(name):
        value = (query.get(name) or [""])[0].strip()
        return value[:80] or None

    for name in ("tool", "agent", "skill", "outcome", "mode", "session"):
        value = one(name)
        if value and not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", value):
            _send_json(handler, 400, {"code": "invalid_query", "message": f"{name} 不合法。"})
            return
    try:
        limit = max(1, min(1000, int(one("limit") or 100)))
    except ValueError:
        limit = 100
    exporter = Exporter(app.data_dir, sessions=app.sessions)
    stats = exporter.export()
    items = exporter.query(tool=one("tool"), agent=one("agent"), skill=one("skill"), outcome=one("outcome"),
                           mode=one("mode"), session=one("session"), since=one("since"), until=one("until"),
                           limit=limit, full=one("brief") is None)
    _send_json(handler, 200, {"schema": "mas.trajectory/1", "export": stats, "trajectories": items})


def _audit_policy_change(tool: str, change: dict) -> None:
    """12.E：受保护配置项（如 remote_local_prompt）每次变更记一条遥测安全事件。只有名字和前后取值。"""
    try:
        telemetry.record(
            "security.policy_changed", trace_id="cfg_" + uuid.uuid4().hex,
            tool=tool, field=str(change.get("field") or ""),
            from_value=str(change.get("from")), to_value=str(change.get("to")), via="web",
        )
    except Exception as exc:  # 审计失败不回滚配置，但要看得见
        print(f"警告：配置变更审计写入失败 {type(exc).__name__}", file=sys.stderr)


def _config_write_allowed(handler, target: str) -> bool:
    """12.G：配置只走设置 API + 本机界面。写配置的请求要来自本机，且不是别的网页跨站发来的
    （有 Origin 就必须和 Host 同源；有 Sec-Fetch-Site 就必须是 same-origin / none）。被拒记 security.config_write_denied。"""
    host = (handler.client_address or ("",))[0]
    reason = None
    if host not in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
        reason = "not_loopback"
    origin = handler.headers.get("Origin")
    if reason is None and origin is not None:
        parsed = urllib.parse.urlparse(origin)
        if parsed.scheme not in ("http", "https") or parsed.netloc != (handler.headers.get("Host") or ""):
            reason = "cross_origin"
    fetch_site = handler.headers.get("Sec-Fetch-Site")
    if reason is None and fetch_site is not None and fetch_site not in ("same-origin", "none"):
        reason = "cross_site"
    if reason is None:
        return True
    try:
        telemetry.record("security.config_write_denied", trace_id="sec_" + uuid.uuid4().hex,
                         target=target[:48], via=reason)
    except Exception:
        pass
    _send_json(handler, 403, {"code": "config_write_forbidden", "message": "配置只能在本机设置页里修改。"})
    return False


def _audit_config_write(target: str, fields) -> None:
    """12.G：设置 API 的每次配置写入记一条 security.config_changed（只有目标和字段名，不记取值和密钥）。"""
    try:
        names = sorted(str(item)[:48] for item in (fields or []))[:40]
        telemetry.record("security.config_changed", trace_id="cfg_" + uuid.uuid4().hex,
                         target=str(target)[:48], fields=names, via="settings_api")
    except Exception as exc:
        print(f"警告：配置写入审计失败 {type(exc).__name__}", file=sys.stderr)


def _tool_policy_http(handler, method: str) -> None:
    """#93：设置页读写 tool_policy.json。审计只记字段名。密钥字段由 policy.save 拒绝，不落盘。"""
    from services.tools import policy as tool_policy

    if method == "GET":
        _send_json(handler, 200, tool_policy.public_view())
        return
    if not _config_write_allowed(handler, "tool_policy"):
        return
    body = _read_json(handler)
    try:
        saved = tool_policy.save(body)
    except tool_policy.PolicyError as exc:
        _send_json(handler, 400, {"code": exc.code, "message": exc.message})
        return
    fields = list(saved["global"])
    for scope in ("packs", "tools"):
        for name, layer in saved[scope].items():
            for key in layer:
                fields.append(f"{scope}.{name}.{key}")
    _audit_config_write("tool_policy", fields)
    relaxed: list[str] = []
    scopes = [(None, None)]
    scopes.extend((name, None) for name in saved["packs"])
    scopes.extend((name.split("__", 1)[0], name) for name in saved["tools"])
    for pack, tool in scopes:
        for item in tool_policy.relaxations(pack, tool):
            if item["field"] not in relaxed:
                relaxed.append(item["field"])
    if relaxed:
        try:
            telemetry.record(
                "security.policy_relaxed", trace_id="cfg_" + uuid.uuid4().hex,
                tool="tool_policy", fields=",".join(relaxed)[:200], via="settings",
            )
        except Exception as exc:  # noqa: BLE001
            print(f"警告：策略放宽审计写入失败 {type(exc).__name__}", file=sys.stderr)
    _send_json(handler, 200, tool_policy.public_view())


def _storage_route(handler, app) -> None:
    """本地存储状态（12.F #62）：模式、算法、key_id、密钥来源、是否还有明文残留。
    不给密钥、不给完整路径；只给本机。导入 / 导出密钥只走命令行，不走 HTTP。"""
    host = (handler.client_address or ("",))[0]
    if host not in resources.LOOPBACK:
        _send_json(handler, 403, {"code": "forbidden", "message": "存储状态只给本机看。"})
        return
    body = app.storage.public()
    body["plaintext_left"] = (storage_crypto.plaintext_items(app.data_dir)
                              if app.storage.mode == "encrypted" else None)
    body["decrypt_failures"] = app.sessions.decrypt_failures
    body["crypto_available"] = storage_crypto.crypto_available()
    _send_json(handler, 200, body)


def _dataflow_route(handler, app, query) -> None:
    """会话级数据流图（12.E #61）：本地内容 → 句柄 → 工具 →（本机 ComfyUI | 第三方）。
    只读出站审计和句柄公开字段拼出来；和出站审计同一道回环检查。"""
    import dataflow

    host = (handler.client_address or ("",))[0]
    if host not in resources.LOOPBACK:
        _send_json(handler, 403, {"code": "forbidden", "message": "数据流图只给本机看。"})
        return
    session_id = ((query.get("session_id") or [""])[0]).strip()
    if not re.fullmatch(r"s_[0-9a-f]{32}", session_id):
        _send_json(handler, 400, {"code": "invalid_session_id", "message": "session_id 不合法。"})
        return
    try:
        contents = app.sessions.list_content(session_id)
    except store.StoreError:
        _send_json(handler, 404, {"code": "not_found", "message": "找不到这个会话。"})
        return
    _send_json(handler, 200, dataflow.build(session_id, egress.read(session_id, 5000), contents))


def _egress_route(handler, path, query) -> None:
    """出站审计（#57）：只读、仅本机，和本地资源面板同一道回环检查。记录里本来就没有正文、提示词、密钥和路径。"""
    host = (handler.client_address or ("",))[0]
    if host not in resources.LOOPBACK:
        _send_json(handler, 403, {"code": "forbidden", "message": "出站审计只给本机看。"})
        return
    session_id = ((query.get("session_id") or [""])[0]).strip()
    if session_id and not re.fullmatch(r"s_[0-9a-f]{32}", session_id):
        _send_json(handler, 400, {"code": "invalid_session_id", "message": "session_id 不合法。"})
        return
    try:
        limit = max(1, min(5000, int((query.get("limit") or ["2000"])[0])))
    except ValueError:
        limit = 2000
    items = egress.read(session_id or None, limit)
    payload = {
        "schema": "mas.egress.export/1",
        "session_id": session_id or None,
        "exported_at": round(time.time(), 3),
        "events": items,
        "summary": egress.summary(items),
        "write_failures": egress.failures().get("write", 0),
    }
    if path == "/api/egress":
        _send_json(handler, 200, payload)
        return
    raw = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    name = f"egress-{session_id or 'all'}.json"
    handler.send_response(200)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(raw)))
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.send_header("Content-Disposition", f'attachment; filename="{name}"')
    handler.end_headers()
    handler.wfile.write(raw)


def _resource_route(handler, app, method, path, query) -> None:
    """本地资源面板（issue #51）。只给本机；返回值只进浏览器，不进模型。"""
    host = (handler.client_address or ("",))[0]
    if host not in resources.LOOPBACK:
        _send_json(handler, 403, {"code": "forbidden", "message": "本地资源只给本机看。"})
        return

    def one(name):
        return ((query.get(name) or [""])[0]).strip()[:200]

    try:
        if path == "/api/resources" and method == "GET":
            kind, session = one("type") or None, one("session") or None
            if kind and kind not in resources.TYPES:
                raise resources.ResourceError(400, "invalid_query", "type 不合法。")
            if session and not re.fullmatch(r"s_[0-9a-f]{32}", session):
                raise resources.ResourceError(400, "invalid_query", "session 不合法。")
            rating = one("rating") or None
            if rating and rating not in resources.RATINGS:
                raise resources.ResourceError(400, "invalid_query", "rating 只能是 adult 或 general。")
            _send_json(handler, 200, resources.inventory(app, kind, session, one("q") or None, rating))
            return
        if path == "/api/resources/preview" and method == "GET":
            _send_json(handler, 200, resources.preview_text(app, one("id")))
            return
        if path == "/api/resources/raw" and method == "GET":
            data, media, name = resources.raw(app, one("id"))
            handler.send_response(200)
            handler.send_header("Content-Type", media)
            handler.send_header("Content-Length", str(len(data)))
            handler.send_header("Cache-Control", "no-store")
            handler.send_header("X-Content-Type-Options", "nosniff")
            handler.send_header("Content-Security-Policy", "sandbox")
            disposition = "attachment" if one("download") else "inline"
            handler.send_header("Content-Disposition", f'{disposition}; filename="{name}"')
            handler.end_headers()
            handler.wfile.write(data)
            return
        if path == "/api/resources/label" and method == "POST":
            body = _read_json(handler)
            _send_json(handler, 200, resources.set_label(app, body.get("id"), body.get("label") or ""))
            return
        if path == "/api/resources/delete" and method == "POST":
            body = _read_json(handler)
            _send_json(handler, 200, resources.delete(app, body.get("ids"), bool(body.get("confirm"))))
            return
        if path == "/api/resources/revoke" and method == "POST":
            body = _read_json(handler)
            _send_json(handler, 200, resources.revoke(app, body.get("id")))
            return
        if path == "/api/resources/reuse" and method == "POST":
            body = _read_json(handler)
            _send_json(handler, 200, resources.reuse(app, body.get("id"), body.get("session_id") or ""))
            return
    except resources.ResourceError as exc:
        payload = {"code": exc.code, "message": exc.message}
        payload.update(exc.extra)
        _send_json(handler, exc.status, payload)
        return
    _send_json(handler, 404, {"code": "not_found", "message": "找不到。"})


def _memory_route(handler, app, method, path) -> None:
    """14.D（#81）记忆面板。只给本机；写操作还要同源（12.G）并记审计。返回值只进浏览器，不进模型。"""
    host = (handler.client_address or ("",))[0]
    if host not in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
        _send_json(handler, 403, {"code": "forbidden", "message": "记忆只给本机看。"})
        return
    rest = path[len("/api/memory"):].strip("/")
    parts = [urllib.parse.unquote(part) for part in rest.split("/")] if rest else []
    try:
        if not parts and method == "GET":
            _send_json(handler, 200, memory_api.view(app))
            return
        if parts == ["export"] and method == "GET":
            raw = memory_api.export_bytes(app)
            handler.send_response(200)
            handler.send_header("Content-Type", "application/json; charset=utf-8")
            handler.send_header("Content-Length", str(len(raw)))
            handler.send_header("Cache-Control", "no-store")
            handler.send_header("X-Content-Type-Options", "nosniff")
            handler.send_header("Content-Disposition", 'attachment; filename="memory-export.json"')
            handler.end_headers()
            handler.wfile.write(raw)
            return
        if len(parts) == 2 and parts[1] == "preview" and method == "GET":
            _send_json(handler, 200, memory_api.preview(app, parts[0]))
            return
        if method not in ("POST", "PUT"):
            _send_json(handler, 405, {"code": "method_not_allowed", "message": "不支持这个方法。"})
            return
        if not _config_write_allowed(handler, "memory"):
            return
        body = _read_json(handler)
        if parts == ["settings"] and method == "PUT":
            values = body.get("values") if isinstance(body.get("values"), dict) else {}
            view = app.memory_settings.update(values, reset=bool(body.get("reset")))
            from services.runtime import memory as _memory
            fields = [key for key in values if key in _memory.DEFAULTS]  # 审计只记已知字段名，不记取值
            _audit_config_write("memory", fields + (["reset"] if body.get("reset") else []))
            out = memory_api.view(app)
            out["settings"]["warnings"] = view.get("warnings") or []
            _send_json(handler, 200, out)
            return
        if not parts and method == "POST":
            _send_json(handler, 200, memory_api.create(app, body))
            return
        if len(parts) == 1 and method == "PUT":
            _send_json(handler, 200, memory_api.update(app, parts[0], body))
            return
        if len(parts) == 2 and parts[1] == "delete" and method == "POST":
            _send_json(handler, 200, memory_api.delete(app, parts[0]))
            return
    except memory_api.PanelError as exc:
        _send_json(handler, exc.status, {"code": exc.code, "message": exc.message})
        return
    _send_json(handler, 404, {"code": "not_found", "message": "找不到。"})


def _schedule_route(handler, app, method, path) -> None:
    """14.E（#82）定时任务面板。只给本机；写操作还要同源（12.G）并记审计。返回值只进浏览器，不进模型。"""
    host = (handler.client_address or ("",))[0]
    if host not in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
        _send_json(handler, 403, {"code": "forbidden", "message": "定时任务只给本机看。"})
        return
    rest = path[len("/api/schedule"):].strip("/")
    parts = [urllib.parse.unquote(part) for part in rest.split("/")] if rest else []
    try:
        if not parts and method == "GET":
            _send_json(handler, 200, schedule_api.view(app))
            return
        if len(parts) == 3 and parts[0] == "jobs" and parts[2] == "preview" and method == "GET":
            _send_json(handler, 200, schedule_api.preview(app, parts[1]))
            return
        if method not in ("POST", "PUT"):
            _send_json(handler, 405, {"code": "method_not_allowed", "message": "不支持这个方法。"})
            return
        if not _config_write_allowed(handler, "schedule"):
            return
        body = _read_json(handler)
        if parts == ["settings"] and method == "PUT":
            values = body.get("values") if isinstance(body.get("values"), dict) else {}
            view = app.schedule_settings.update(values, reset=bool(body.get("reset")))
            from services.runtime import scheduler as _scheduler
            fields = [key for key in values if key in _scheduler.DEFAULTS]  # 审计只记已知字段名，不记取值
            _audit_config_write("schedule", fields + (["reset"] if body.get("reset") else []))
            out = schedule_api.view(app)
            out["settings"]["warnings"] = view.get("warnings") or []
            _send_json(handler, 200, out)
            return
        if parts == ["jobs"] and method == "POST":
            _send_json(handler, 200, schedule_api.create(app, body))
            return
        if len(parts) == 2 and parts[0] == "jobs" and method == "PUT":
            _send_json(handler, 200, schedule_api.update(app, parts[1], body))
            return
        if len(parts) == 3 and parts[0] == "jobs" and method == "POST":
            action = {
                "delete": schedule_api.delete, "reauthorize": schedule_api.reauthorize,
                "standing": schedule_api.standing_offer, "standing-revoke": schedule_api.standing_revoke,
                "cancel": schedule_api.cancel, "run-now": schedule_api.run_now,
            }.get(parts[2])
            if parts[2] == "standing-confirm":
                _send_json(handler, 200, schedule_api.standing_confirm(app, parts[1], body))
                return
            if action is not None:
                _send_json(handler, 200, action(app, parts[1]))
                return
        if len(parts) == 3 and parts[0] == "pending" and method == "POST":
            if parts[2] == "start":
                _send_json(handler, 200, schedule_api.start_pending(app, parts[1]))
                return
            if parts[2] == "dismiss":
                _send_json(handler, 200, schedule_api.dismiss_pending(app, parts[1]))
                return
    except schedule_api.PanelError as exc:
        _send_json(handler, exc.status, {"code": exc.code, "message": exc.message})
        return
    except schedule_api.JobError as exc:
        _send_json(handler, exc.status, {"code": exc.code, "message": exc.message})
        return
    _send_json(handler, 404, {"code": "not_found", "message": "找不到。"})


def _meta_loopback(handler) -> bool:
    host = (handler.client_address or ("",))[0]
    if host not in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
        _send_json(handler, 403, {"code": "forbidden", "message": "Meta 接口只给本机看。"})
        return False
    return True


def _meta_mine(handler, app, query) -> None:
    """本机：跑一次技能挖掘，覆盖写入 data/meta/skill-candidates.json（#40）。"""
    if not _meta_loopback(handler):
        return
    from services.meta.mine import Miner

    def one(name, default=""):
        return (query.get(name) or [default])[0].strip()

    try:
        min_count = max(1, min(100, int(one("min_count", "3") or 3)))
        min_sessions = max(1, min(100, int(one("min_sessions", "2") or 2)))
    except ValueError:
        _send_json(handler, 400, {"code": "invalid_query", "message": "min_count / min_sessions 应为整数。"})
        return
    use_model = one("model") in ("1", "true", "yes")
    miner = Miner(app.data_dir, sessions=app.sessions)
    result = miner.mine(min_count=min_count, min_sessions=min_sessions, use_model=use_model)
    result.pop("model_prompts", None)
    store = miner.load_store()
    _send_json(handler, 200, {"schema": "mas.skill-candidates/1", "result": result, "candidates": store.get("candidates") or []})


def _meta_candidates(handler, app, query, candidate_id: str | None = None) -> None:
    """本机：列出或查看技能候选。"""
    if not _meta_loopback(handler):
        return
    from services.meta.mine import Miner

    miner = Miner(app.data_dir, sessions=app.sessions)
    if candidate_id:
        if not re.fullmatch(r"sc_[0-9a-f]{8,64}", candidate_id):
            _send_json(handler, 400, {"code": "invalid_id", "message": "候选 id 不合法。"})
            return
        item = miner.get(candidate_id)
        if not item:
            _send_json(handler, 404, {"code": "not_found", "message": "找不到候选。"})
            return
        _send_json(handler, 200, item)
        return
    items = miner.list_candidates()
    store = miner.load_store()
    _send_json(handler, 200, {
        "schema": "mas.skill-candidates/1",
        "mined_at": store.get("mined_at"),
        "params": store.get("params") or {},
        "candidates": items,
        "insufficient": store.get("insufficient") or [],
    })



def _desktop_shell_guard():
    """apps/desktop/shell_guard.py（事件白名单）；惰性按文件路径加载，不改 sys.path（apps/desktop 里有同名 check.py）。"""
    cached = sys.modules.get("shell_guard")
    if cached is not None:
        return cached
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "shell_guard", os.path.join(os.path.dirname(WEB_DIR), "desktop", "shell_guard.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    sys.modules["shell_guard"] = module
    return module


def _desktop_token_ok(handler: BaseHTTPRequestHandler, app: App, query: dict) -> bool:
    """桌面令牌校验。Web 模式（无令牌）直接通过。"""
    expected = app.desktop_token
    if not expected:
        return True
    header = (handler.headers.get("X-MAS-Desktop-Token") or "").strip()
    if header and header == expected:
        return True
    cookie_header = handler.headers.get("Cookie") or ""
    for part in cookie_header.split(";"):
        name, _, value = part.strip().partition("=")
        if name == "mas_desktop_token" and value == expected:
            return True
    supplied = ((query.get("desktop_token") or [""])[0] or "").strip()
    if supplied and supplied == expected:
        return True
    return False


def _reject_desktop_token(handler: BaseHTTPRequestHandler) -> None:
    _send_json(handler, 401, {"code": "desktop_token_required", "message": "需要桌面壳启动令牌。"})


def _set_desktop_cookie(handler: BaseHTTPRequestHandler, token: str) -> None:
    handler.send_header(
        "Set-Cookie",
        f"mas_desktop_token={token}; Path=/; HttpOnly; SameSite=Strict",
    )


_DRAIN_LIMIT = 1 << 20


def _discard_unread_body(handler: BaseHTTPRequestHandler) -> None:
    """路由在读请求体之前就回了错误（404/401/403/415…）时，把没读的请求体读掉。

    不读的话：HTTP/1.1 长连接上剩下的字节会被当成下一个请求行；Windows 上带着未读数据关 socket
    会发 RST，客户端常在读响应时报 ConnectionAbortedError（WinError 10053）。太大的就不读，直接断开。
    """
    if getattr(handler, "_mas_body_read", False):
        return
    handler._mas_body_read = True
    try:
        length = int(handler.headers.get("Content-Length") or 0)
    except (AttributeError, TypeError, ValueError):
        length = 0
    if length <= 0:
        return
    if length > _DRAIN_LIMIT:
        handler.close_connection = True
        return
    try:
        handler.rfile.read(length)
    except OSError:
        handler.close_connection = True


def _dispatch(handler: BaseHTTPRequestHandler, app: App, method: str) -> None:
    handler._mas_body_read = False
    try:
        _dispatch_inner(handler, app, method)
    finally:
        _discard_unread_body(handler)


def _dispatch_inner(handler: BaseHTTPRequestHandler, app: App, method: str) -> None:
    try:
        parsed = urllib.parse.urlparse(handler.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        # 13.A：桌面壳模式先过令牌。GET /?desktop_token=… 通过后写 Cookie 并重定向到 /。
        if app.desktop_token:
            if method == "GET" and path == "/" and _desktop_token_ok(handler, app, query) \
                    and ((query.get("desktop_token") or [""])[0] or "").strip() == app.desktop_token:
                handler.send_response(302)
                _set_desktop_cookie(handler, app.desktop_token)
                handler.send_header("Location", "/")
                handler.send_header("Cache-Control", "no-store")
                handler.end_headers()
                return
            if not _desktop_token_ok(handler, app, query):
                _reject_desktop_token(handler)
                return
            if method == "POST" and path == "/api/desktop/stop":
                stopped = chat_run.stop_all(app)
                _send_json(handler, 200, {"ok": True, "stopped": stopped})
                return
            if method == "POST" and path == "/api/desktop/security_event":
                # 13.D：桌面壳安全审计。只认请求头令牌（壳进程才有），不认 Cookie / 查询串，
                # 所以 WebView 里的脚本伪造不了；事件名和字段走白名单。
                header = (handler.headers.get("X-MAS-Desktop-Token") or "").strip()
                if header != app.desktop_token:
                    _send_json(handler, 403, {"code": "shell_only", "message": "只有桌面壳进程能写安全审计。"})
                    return
                cleaned = _desktop_shell_guard().clean_event(_read_json(handler))
                if cleaned is None:
                    _send_json(handler, 400, {"code": "invalid_event", "message": "不认识的桌面安全事件。"})
                    return
                event, fields = cleaned
                telemetry.record(event, trace_id="desk_" + uuid.uuid4().hex, via="desktop_shell", **fields)
                _send_json(handler, 200, {"ok": True})
                return
            if method == "GET" and path == "/api/desktop/notifications":
                # 13.B：托盘通知轮询。只有模板文本（工具名 + 状态 + 张数），没有正文和文件名。
                try:
                    after = max(0, int((query.get("after") or ["0"])[0]))
                except ValueError:
                    after = 0
                _send_json(handler, 200, app.notify.since(after) if app.notify else {"items": [], "last": 0})
                return
        if method == "GET" and path == "/":
            _send_file(handler, os.path.join(WEB_DIR, "static", "index.html"), "text/html; charset=utf-8")
            return
        if method == "GET" and path == "/favicon.ico":
            handler.send_response(204)  # 没有图标；204 免得浏览器控制台每次报 404
            handler.send_header("Cache-Control", "max-age=86400")
            handler.send_header("Content-Length", "0")
            handler.end_headers()
            return
        if method == "GET" and path.startswith("/static/"):
            name = path[len("/static/"):]
            if name not in _STATIC:
                _send_json(handler, 404, {"code": "not_found", "message": "找不到。"})
                return
            _send_file(handler, os.path.join(WEB_DIR, "static", name), _STATIC[name])
            return
        if method == "GET" and path == "/api/trajectories":
            _trajectories(handler, app, urllib.parse.parse_qs(parsed.query))
            return
        if path == "/api/resources" or path.startswith("/api/resources/"):
            _resource_route(handler, app, method, path, urllib.parse.parse_qs(parsed.query))
            return
        if method == "POST" and path == "/api/meta/mine":
            _meta_mine(handler, app, urllib.parse.parse_qs(parsed.query))
            return
        if method == "GET" and path == "/api/meta/candidates":
            _meta_candidates(handler, app, urllib.parse.parse_qs(parsed.query))
            return
        if method == "GET" and path.startswith("/api/meta/candidates/"):
            _meta_candidates(handler, app, urllib.parse.parse_qs(parsed.query), path[len("/api/meta/candidates/"):])
            return
        if method == "GET" and path in ("/api/egress", "/api/egress/export"):
            _egress_route(handler, path, urllib.parse.parse_qs(parsed.query))
            return
        if method == "GET" and path == "/api/storage":
            _storage_route(handler, app)
            return
        if method == "GET" and path == "/api/dataflow":
            _dataflow_route(handler, app, urllib.parse.parse_qs(parsed.query))
            return
        if method == "GET" and (path == "/api/telemetry" or path.startswith("/api/telemetry/")):
            query = urllib.parse.parse_qs(parsed.query)
            trace_id = path[len("/api/telemetry/"):] if path.startswith("/api/telemetry/") else query.get("trace_id", [""])[0]
            if trace_id and not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", trace_id):
                _send_json(handler, 400, {"code": "invalid_trace_id", "message": "trace_id 不合法。"})
                return
            try:
                limit = max(1, min(5000, int(query.get("limit", ["500"])[0])))
            except ValueError:
                limit = 500
            events = telemetry.read(trace_id or None, limit)
            _send_json(handler, 200, {"trace_id": trace_id or None, "events": events, "summary": telemetry.summary(events)})
            return
        if path == "/api/identity" and method == "GET":
            _send_json(handler, 200, app.identity.current())
            return
        if path == "/api/provider" and method == "GET":
            _send_json(handler, 200, app.provider.public())
            return
        if path == "/api/provider" and method == "PUT":
            if not _config_write_allowed(handler, "provider"):
                return
            body = _read_json(handler)
            try:
                view = app.provider.update(
                    base_url=body.get("base_url", ""),
                    model=body.get("model", ""),
                    api_key=body.get("api_key"),
                    clear_key=bool(body.get("clear_key")),
                )
            except ValueError as exc:
                raise chat_run.RequestError(400, "invalid_provider", str(exc)) from exc
            _audit_config_write("provider", [key for key in ("base_url", "model", "api_key", "clear_key")
                                             if body.get(key) not in (None, "", False)])
            _send_json(handler, 200, view)
            return
        if path == "/api/context" and method == "GET":
            _send_json(handler, 200, app.context.public())
            return
        if path == "/api/context" and method == "PUT":
            if not _config_write_allowed(handler, "context"):
                return
            body = _read_json(handler)
            values = body.get("values") if isinstance(body.get("values"), dict) else {}
            view = app.context.update(values, reset=bool(body.get("reset")))
            from services.runtime import compaction as _compaction
            fields = [key for key in values if key in _compaction.DEFAULTS]  # 审计只记已知字段名，不记取值
            _audit_config_write("context", fields + (["reset"] if body.get("reset") else []))
            _send_json(handler, 200, view)
            return
        if path == "/api/planning" and method == "GET":
            _send_json(handler, 200, app.planning.public())
            return
        if path == "/api/planning" and method == "PUT":
            if not _config_write_allowed(handler, "planning"):
                return
            body = _read_json(handler)
            values = body.get("values") if isinstance(body.get("values"), dict) else {}
            view = app.planning.update(values, reset=bool(body.get("reset")))
            from services.runtime import planning as _planning
            fields = [key for key in values if key in _planning.DEFAULTS]  # 审计只记已知字段名，不记取值
            _audit_config_write("planning", fields + (["reset"] if body.get("reset") else []))
            _send_json(handler, 200, view)
            return
        if path == "/api/memory" or path.startswith("/api/memory/"):
            _memory_route(handler, app, method, path)
            return
        if path == "/api/schedule" or path.startswith("/api/schedule/"):
            _schedule_route(handler, app, method, path)
            return
        if path == "/api/tool-policy" and method in ("GET", "PUT"):
            _tool_policy_http(handler, method)
            return
        if path == "/api/tools" and method == "GET":
            view = app.tools.listing()
            view["form_tools"] = module_tools.form_tools()  # #86：表单工具（entry.kind=module）
            _send_json(handler, 200, view)
            return
        if path.startswith("/api/toolpacks"):
            _toolpack_route(handler, app, method, path)
            return
        if path == "/api/agents" or path.startswith("/api/agents/"):
            _agent_route(handler, method, path)
            return
        if path == "/api/host/choose" and method == "POST":
            _host_choose_route(handler)
            return
        if path == "/api/host/choose/cancel" and method == "POST":
            _host_choose_cancel_route(handler)
            return
        if path in ("/api/host/grants/directory", "/api/host/grants/pack") and method == "POST":
            _host_grant_route(handler, path.rsplit("/", 1)[-1])
            return
        if path.startswith("/api/tools/"):
            parts = path[len("/api/tools/"):].split("/")
            name = urllib.parse.unquote(parts[0]) if parts else ""
            if parts[1:] in (["catalog"], ["preview"]):
                _form_tool_route(handler, app, method, name, parts[1])
                return
            if len(parts) > 1 and parts[1] == "ui":  # 工具自带的网页面板（ui.panel）
                _tool_panel_route(handler, method, name, parts[2:])
                return
            if len(parts) > 1 and parts[1] == "task-status" and parts[2:] == [] and method == "GET":
                _video_task_status_route(handler, name)
                return
            if len(parts) == 3 and parts[1] == "task-preview" and method == "GET":
                _video_task_preview_route(handler, name, urllib.parse.unquote(parts[2]))
                return
            if len(parts) > 1 and parts[1] == "library" and parts[2:] == []:
                _tool_library_route(handler, app, method, name)
                return
            if len(parts) > 1 and parts[1] == "protocol" and parts[2:] == []:
                _tool_protocol_route(handler, method, name)
                return
            if name not in tool_config.declarations():  # 工具名或后端名
                _send_json(handler, 404, {"code": "not_found", "message": "没有这个工具。"})
                return
            if parts[1:] == ["config"] and method == "GET":
                _send_json(handler, 200, app.tools.public(name))
                return
            if parts[1:] == ["config"] and method == "PUT":
                if not _config_write_allowed(handler, "tool_config:" + name):
                    return
                body = _read_json(handler)
                try:
                    view = app.tools.update(
                        name,
                        body.get("values") or {},
                        reset=bool(body.get("reset")),
                        clear=body.get("clear") if isinstance(body.get("clear"), list) else None,
                        acknowledge=body.get("acknowledge") if isinstance(body.get("acknowledge"), list) else None,
                    )
                except tool_config.AckRequired as exc:
                    # 12.E：放宽隐私默认值要先在界面上看到后果并勾选确认。
                    _send_json(handler, 409, {"code": "acknowledge_required", "message": str(exc),
                                              "errors": exc.errors, "warnings": exc.warnings})
                    return
                except tool_config.ConfigError as exc:
                    _send_json(handler, 400, {"code": "invalid_tool_config", "message": str(exc), "errors": exc.errors})
                    return
                for change in view.get("changed_guarded") or []:
                    _audit_policy_change(name, change)
                values = body.get("values") if isinstance(body.get("values"), dict) else {}
                _audit_config_write("tool_config:" + name, list(values) + (["reset"] if body.get("reset") else []))
                _send_json(handler, 200, view)
                return
            if parts[1:] == ["test"] and method == "POST":
                _send_json(handler, 200, tool_config.test_connection(app.tools, name))
                return
            _send_json(handler, 404, {"code": "not_found", "message": "找不到。"})
            return
        if path == "/api/character" and method == "GET":  # 旧接口 = /api/tools/character_image/catalog
            _form_tool_route(handler, app, "GET", "character_image", "catalog")
            return
        if path == "/api/character/preview" and method == "POST":  # 旧接口 = /api/tools/character_image/preview
            _form_tool_route(handler, app, "POST", "character_image", "preview")
            return
        matched = _SESSION_CHARACTER.fullmatch(path)
        if matched and method == "POST":  # 旧接口 = /api/sessions/<id>/tools/character_image/run
            session = _owned_session(app, matched.group(1))
            run = chat_run.start_character(app, session["session_id"], _read_json(handler))
            _send_sse(handler, run, 0)
            return
        matched = _SESSION_TOOL_RUN.fullmatch(path)
        if matched and method == "POST":
            session = _owned_session(app, matched.group(1))
            run = chat_run.start_form_tool(app, session["session_id"], matched.group(2), _read_json(handler))
            _send_sse(handler, run, 0)
            return
        matched = _SESSION_TOOL_DRAFT.fullmatch(path)
        if matched and method in ("GET", "POST"):
            session = _owned_session(app, matched.group(1))
            sid, name, handle = session["session_id"], matched.group(2), matched.group(3)
            if matched.group(4):
                if method != "POST":
                    _send_json(handler, 405, {"code": "method_not_allowed", "message": "只能 POST。"})
                    return
                run = chat_run.start_tool_draft(app, sid, name, handle, _read_json(handler))
                _send_sse(handler, run, 0)
                return
            if method == "GET":
                _send_json(handler, 200, chat_run.draft_read(app, sid, name, handle))
            else:
                _send_json(handler, 200, chat_run.draft_save(app, sid, name, handle, _read_json(handler)))
            return
        if path == "/api/sessions" and method == "GET":
            user = app.identity.current()
            _send_json(handler, 200, {"sessions": app.sessions.list_sessions(user["user_id"])})
            return
        if path == "/api/sessions" and method == "POST":
            _read_json(handler)
            user = app.identity.current()
            _send_json(handler, 200, app.sessions.create(user["user_id"]))
            return
        matched = _SESSION_MESSAGES.fullmatch(path)
        if matched and method == "POST":
            session = _owned_session(app, matched.group(1))
            body = _read_json(handler)
            run = chat_run.start(app, session["session_id"], body.get("text"), body.get("attachments"), body.get("mode"),
                                 plan=body.get("plan") is True, approve_plan=body.get("approve_plan"))
            _send_sse(handler, run, 0)
            return
        matched = _SESSION_STOP.fullmatch(path)
        if matched and method == "POST":
            session = _owned_session(app, matched.group(1))
            _read_json(handler)
            _send_json(handler, 200, chat_run.stop(app, session["session_id"]))
            return
        matched = _SESSION_DELETE.fullmatch(path)
        if matched and method == "POST":
            session = _owned_session(app, matched.group(1))
            _read_json(handler)
            _send_json(handler, 200, chat_run.delete_session(app, session["session_id"]))
            return
        matched = _SESSION_ATTACHMENTS.fullmatch(path)
        if matched and method == "POST":
            session = _owned_session(app, matched.group(1))
            body = _read_json(handler, _MAX_ATTACHMENT_BODY)
            record = chat_run.add_attachment(
                app, session["session_id"], body.get("file"), body.get("media_type"), body.get("name") or "",
            )
            _send_json(handler, 200, record)
            return
        matched = _SESSION_ATTACHMENT.fullmatch(path)
        if matched and method == "GET":
            session = _owned_session(app, matched.group(1))
            info = app.sessions.attachment_info(session["session_id"], matched.group(2))
            data = app.sessions.attachment_bytes(session["session_id"], matched.group(2))
            if info is None or data is None:
                _send_json(handler, 404, {"code": "not_found", "message": "找不到这个附件。"})
                return
            _send_bytes(handler, data, info.get("media_type") or "application/octet-stream")
            return
        matched = _SESSION_CONTENT.fullmatch(path)
        if matched and method == "GET":
            session = _owned_session(app, matched.group(1))
            info = app.sessions.content_info(session["session_id"], matched.group(2))
            data = app.sessions.content_bytes(session["session_id"], matched.group(2))
            if info is None or data is None:
                _send_json(handler, 404, {"code": "not_found", "message": "找不到这个内容。"})
                return
            _send_bytes(handler, data, info.get("media_type") or "application/octet-stream")
            return
        matched = _SESSION.fullmatch(path)
        if matched and method == "GET":
            session = _owned_session(app, matched.group(1))
            _send_json(handler, 200, app.sessions.view(session))
            return
        matched = _RUN_CONTENT.fullmatch(path)
        if matched and method == "POST":
            body = _read_json(handler, _MAX_ATTACHMENT_BODY)
            if body.get("skip"):
                result = chat_run.skip_content(app, matched.group(1))
            elif body.get("file") is not None:
                result = chat_run.submit_file(
                    app, matched.group(1), body.get("file"), body.get("media_type"),
                )
            else:
                result = chat_run.submit_content(app, matched.group(1), body.get("text"))
            _send_json(handler, 200, result)
            return
        matched = _RUN_CONFIRM.fullmatch(path)
        if matched and method == "POST":
            body = _read_json(handler)
            _send_json(handler, 200, chat_run.submit_confirm(app, matched.group(1), body.get("allowed"),
                                                              body.get("acknowledge")))
            return
        matched = _RUN_EVENTS.fullmatch(path)
        if matched and method == "GET":
            run = app.runs.get(matched.group(1))
            if run is None:
                _send_json(handler, 404, {"code": "not_found", "message": "找不到这次运行。"})
                return
            query = urllib.parse.parse_qs(parsed.query)
            after = _after(query.get("after", ["0"])[0])
            _send_sse(handler, run, after)
            return
        matched = _ARTIFACT.fullmatch(path)
        if matched and method == "GET":
            _send_artifact(handler, matched.group(1), matched.group(2))
            return
        _send_json(handler, 404, {"code": "not_found", "message": "找不到。"})
    except chat_run.RequestError as exc:
        _send_json(handler, exc.status, {"code": exc.code, "message": exc.message})
    except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
        return
    except Exception as exc:
        print(f"chat http {type(exc).__name__}", file=sys.stderr)
        try:
            _send_json(handler, 500, {"code": "provider_error", "message": "本机服务出错了。"})
        except OSError:
            return


def _after(value: str) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return 0
    return parsed if parsed > 0 else 0


def _owned_session(app: App, session_id: str) -> dict:
    try:
        session = app.sessions.get(session_id)
    except store.StoreError as exc:
        raise chat_run.RequestError(404, "not_found", "找不到这个会话。") from exc
    user = app.identity.current()
    if not app.sessions.belongs_to(session, user["user_id"]):
        raise chat_run.RequestError(404, "not_found", "找不到这个会话。")
    return session


def _tool_panel_route(handler: BaseHTTPRequestHandler, method: str, name: str, rest: list) -> None:
    """GET /api/tools/<name>/ui/<file>：只给清单声明的面板文件，规则见 apps/web/tool_panels.py。"""
    if method != "GET":
        _send_json(handler, 405, {"code": "method_not_allowed", "message": "不支持这个方法。"})
        return
    try:
        raw, headers = tool_panels.resolve(name, list(rest))
    except tool_panels.PanelError as exc:
        _send_json(handler, exc.status, {"code": exc.code, "message": exc.message})
        return
    handler.send_response(200)
    for key, value in headers.items():
        handler.send_header(key, value)
    handler.send_header("Content-Length", str(len(raw)))
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.end_headers()
    handler.wfile.write(raw)


def _library_pack(name: str):
    """有面板、且授权记录里有库操作的 module 工具。

    职责：打开 ``POST /api/tools/<name>/library`` 只看生效的 ``ui``，以及授权记录里的
    ``panel_ops`` / ``host_ops``。不要求 ``write_files``。往工具数据目录写文件仍要
    ``write_files``，由沙箱在调用时单独放行。没有这些操作的工具仍是 404。
    不 import 已安装的 tool.py。
    参数：``name`` 是工具名。
    返回值：工具包。不能走这条路由时为 None。
    副作用：无。
    """
    pack = module_tools.get(name)
    if pack is None:
        return None
    if "ui" not in pack.effective():
        return None
    from services.tools import packs as tool_packs

    lists = tool_packs.authorized_library(pack)
    if not lists["panel_ops"] and not lists["host_ops"]:
        return None
    if not pack.builtin:
        from services.tools import sandbox

        if "library" not in sandbox.FUNCTIONS:
            return None
    return pack


def _content_length(handler: BaseHTTPRequestHandler) -> int:
    try:
        return int(handler.headers.get("Content-Length") or 0)
    except (TypeError, ValueError):
        return -1


def _library_http_result(result: dict) -> tuple[int, dict]:
    """沙箱结果变成 HTTP。没有 library() 时当作路由不存在。不把工具名和正文写进日志。

    职责：没有宿主贴上的预览时整段不超过 1 MiB。沙箱自己的 ``data_url`` 不能把上限放到 12 MiB。
    12 MiB 只在结果里确实有宿主贴上的预览标记时使用。小图每张解码后不超过 32 KiB，全图不超过 8 MiB。
    参数：``result`` 是准备返回的对象。预览由对象上的 ``preview`` 和 ``blob`` 标记认出来。
    返回值：HTTP 状态和响应体。过大时是 400 ``response_too_large``。
    副作用：无。
    """
    if not isinstance(result, dict):
        return 400, {"code": "tool_error", "message": "工具没有返回对象。"}
    error = result.get("error") if result.get("ok") is False and isinstance(result.get("error"), dict) else None
    if error is None and isinstance(result.get("error"), dict) and result.get("ok") is not True:
        error = result.get("error")
    if isinstance(error, dict) and error.get("code"):
        code = str(error.get("code") or "tool_error")
        message = str(error.get("message") or "工具运行出错。")
        if code == "tool_error" and "没有 library()" in message:
            return 404, {"code": "not_found", "message": "没有这个接口。"}
        status = 403 if code == "permission_denied" else 400
        return status, {"code": code, "message": message[:500]}
    bare, attached, problem = _library_preview_budget(result)
    if problem:
        return 400, {"code": "response_too_large", "message": "结果太大。"}
    if len(json.dumps(bare, ensure_ascii=False).encode("utf-8")) > _LIBRARY_RESPONSE_MAX:
        return 400, {"code": "response_too_large", "message": "结果太大。"}
    raw = json.dumps(result, ensure_ascii=False).encode("utf-8")
    limit = _LIBRARY_DATA_URL_MAX if attached else _LIBRARY_RESPONSE_MAX
    if len(raw) > limit:
        return 400, {"code": "response_too_large", "message": "结果太大。"}
    return 200, result


def _data_url_size(url) -> int | None:
    """量一张 ``data:image/png;base64,`` 解码后的字节数。

    职责：判断宿主贴的预览有没有超过全图或小图上限。非法编码不算预览。
    参数：``url`` 是候选 data URL。
    返回值：字节数。不是这种 URL 或解码失败时为 None。
    副作用：无。
    """
    prefix = "data:image/png;base64,"
    if not isinstance(url, str) or not url.startswith(prefix):
        return None
    try:
        return len(base64.b64decode(url[len(prefix):], validate=True))
    except (ValueError, TypeError):
        return None


def _video_data_url_size(url) -> int | None:
    """量一条成片 data URL 解码后的字节数。

    职责：只认 ``data:video/...;base64,``。其它媒体不算成片预览。
    参数：``url`` 是候选 data URL。
    返回值：字节数。不合格时为 None。
    副作用：无。
    """
    if not isinstance(url, str) or ";base64," not in url:
        return None
    head, _, payload = url.partition(";base64,")
    if not head.startswith("data:"):
        return None
    if head[len("data:"):] not in _VIDEO_DATA_MIMES:
        return None
    try:
        return len(base64.b64decode(payload, validate=True))
    except (ValueError, TypeError):
        return None


def _is_preview_marker(value) -> bool:
    """这个对象是不是「请宿主贴预览」的标记。

    职责：只认同时带合法 blob 路径和 preview 为 full 或 thumb 的对象。不认操作名，也不认固定的 JSON 路径。
    参数：``value`` 是结果树里的一个值。
    返回值：是标记时为 True。
    副作用：无。
    """
    if not isinstance(value, dict):
        return False
    blob = value.get("blob")
    return value.get("preview") in _PREVIEW_KINDS and isinstance(blob, str) and bool(_BLOB_NAME.fullmatch(blob))


def _library_preview_budget(result: dict) -> tuple[dict, bool, bool]:
    """算出去掉宿主预览后的 JSON，并核对预览大小。

    职责：只有标记上由宿主贴的 ``data_url`` 能离开 1 MiB。其它 ``data_url`` 留在裸 JSON 里。
    全图最多算一张；再多的 full 标记上的 ``data_url`` 仍算裸正文。小图每张不超过 32 KiB，全图不超过 8 MiB。
    参数：``result`` 是响应对象。
    返回值：``(裸对象, 是否真有宿主预览, 预览本身是否已经太大)``。
    副作用：无。
    """
    state = {"fulls": 0, "attached": False, "problem": False}

    def walk(value):
        if isinstance(value, dict):
            marker = _is_preview_marker(value) or (
                value.get("host_preview") is True and value.get("preview") in _PREVIEW_KINDS
            )
            url = value.get("data_url") if marker else None
            exempt = False
            if isinstance(url, str) and url:
                kind = value.get("preview")
                if kind == "video":
                    size = _video_data_url_size(url)
                    limit = _VIDEO_PREVIEW_MAX
                else:
                    size = _data_url_size(url)
                    limit = _PNG_MAX if kind == "full" else _thumb_limit()
                if kind == "full" and state["fulls"] >= 1:
                    exempt = False
                else:
                    if kind == "full":
                        state["fulls"] += 1
                    if size is None or size > limit:
                        state["problem"] = True
                    else:
                        state["attached"] = True
                        exempt = True
            out = {}
            for key, item in value.items():
                if key == "data_url" and exempt:
                    continue
                out[key] = walk(item)
            return out
        if isinstance(value, list):
            return [walk(item) for item in value]
        return value

    bare = walk(result)
    return bare, state["attached"], state["problem"]


def _without_data_urls(value, *, keep_host_preview: bool = False):
    """去掉对象和数组里每一层的 data_url。

    职责：沙箱自己带的预览在宿主贴图之前丢掉。已经由宿主按资源授权贴上的预览
    （``host_preview`` 为真，且 ``preview`` 为 full 或 thumb）可以留下。
    参数：``value`` 是 JSON 值；``keep_host_preview`` 为真时保留已授权的宿主预览。
    返回值：去掉未授权 data_url 的副本。
    副作用：无。
    """
    if isinstance(value, dict):
        keep = keep_host_preview and value.get("host_preview") is True and value.get("preview") in _PREVIEW_KINDS
        out = {}
        for key, item in value.items():
            if key == "data_url" and not keep:
                continue
            out[key] = _without_data_urls(item, keep_host_preview=keep_host_preview)
        return out
    if isinstance(value, list):
        return [_without_data_urls(item, keep_host_preview=keep_host_preview) for item in value]
    return value


def _host_choose_route(handler: BaseHTTPRequestHandler) -> None:
    """宿主页面弹出系统文件选择，只回选择号和显示名。

    职责：目录用文件夹对话框，Director 包用单个 JSON 文件对话框，本地参考图和关键帧图片用多选图片对话框。路径留在宿主进程。
    参数：``handler`` 是 HTTP 请求，正文只有 ``kind``。
    返回值：无。
    副作用：可能弹出系统对话框，并暂存路径。响应里没有路径。
    """
    from services.tools.host_choice import choose
    from services.tools.video_host import VideoError

    body = _read_json(handler)
    kind = body.get("kind") if isinstance(body, dict) else None
    replace = isinstance(body, dict) and body.get("replace") is True
    try:
        chosen = choose(kind, reuse=kind == "pick_output_directory" and not replace)
    except VideoError as exc:
        _send_json(handler, 400, {"code": exc.code, "message": exc.message})
        return
    _send_json(handler, 200, chosen)


def _host_choose_cancel_route(handler: BaseHTTPRequestHandler) -> None:
    """放弃一次还没确认的系统选择。

    职责：删掉暂存的路径。响应里没有路径。
    参数：``handler`` 的正文带 ``choice``。
    返回值：无。
    副作用：丢掉这条选择。
    """
    from services.tools.host_choice import drop

    body = _read_json(handler)
    drop(body.get("choice") if isinstance(body, dict) else None)
    _send_json(handler, 200, {"ok": True})


def _host_grant_route(handler: BaseHTTPRequestHandler, kind: str) -> None:
    """宿主收下用户选定的目录或参考包，只回句柄。

    职责：路径留在授权记录里。响应、审计都不带路径。不扫盘。
    参数：``handler`` 是 HTTP 请求；``kind`` 是 directory 或 pack。
    返回值：无。
    副作用：可能更新授权记录。
    """
    body = _read_json(handler)
    chosen = body.get("path")
    from services.tools.output_grant import grants
    from services.tools.video_host import VideoError

    try:
        if kind == "directory":
            handle = grants().grant_directory(chosen if isinstance(chosen, str) else "")
        else:
            handle = grants().grant_pack_file(chosen if isinstance(chosen, str) else "")
    except VideoError as exc:
        _send_json(handler, 400, exc.payload())
        return
    telemetry.record("web.request", trace_id="grant_" + uuid.uuid4().hex, method="POST",
                     path=f"/api/host/grants/{kind}", op=kind)
    _send_json(handler, 200, {"handle": handle})


def _tool_protocol_route(handler: BaseHTTPRequestHandler, method: str, name: str) -> None:
    """POST /api/tools/<name>/protocol。本机 JSON-RPC，不是网络 MCP。

    职责：调用方是这个工具。确认标记只认宿主页面加上的 confirmed。结果里不带路径和像素。
    参数：``handler`` 是 HTTP 请求；``method`` 是 HTTP 方法；``name`` 是调用方工具名。
    返回值：无。
    副作用：可能读提供方库、占队列或写已授权目录。
    """
    from services.tools import packs as tool_packs
    from services.tools import protocol as host_protocol

    pack = tool_packs.find(name)
    if pack is None:
        _send_json(handler, 404, {"code": "not_found", "message": "没有这个接口。"})
        return
    if method != "POST":
        _send_json(handler, 405, {"code": "method_not_allowed", "message": "只能 POST。"})
        return
    length = _content_length(handler)
    if length < 0 or length > _LIBRARY_BODY_MAX:
        raise chat_run.RequestError(400, "payload_too_large", "协议请求太大。")
    body = _read_json(handler, max_body=_LIBRARY_BODY_MAX)
    confirmed = body.get("confirmed") is True
    message = {key: value for key, value in body.items() if key != "confirmed"}
    op = ""
    params = message.get("params") if isinstance(message.get("params"), dict) else {}
    if isinstance(params.get("name"), str):
        op = params["name"]
    elif message.get("method") == "tools/list":
        op = "tools/list"
    telemetry.record(
        "web.request", trace_id="proto_" + uuid.uuid4().hex, method="POST",
        path=f"/api/tools/{name}/protocol", op=op[:80],
    )
    problem = tool_packs.gate(pack)
    if problem:
        error = problem.get("error") if isinstance(problem.get("error"), dict) else {}
        _send_json(handler, 403, {
            "code": str(error.get("code") or "permission_denied"),
            "message": str(error.get("message") or "工具不可用。"),
        })
        return
    result = host_protocol.handle(name, message, confirm=True if confirmed else None)
    if isinstance(result, dict) and isinstance(result.get("error"), dict):
        data = result["error"].get("data") if isinstance(result["error"].get("data"), dict) else {}
        _send_json(handler, 400, {
            "code": str(data.get("code") or "invalid_parameter"),
            "message": str(result["error"].get("message") or "协议调用失败。"),
        })
        return
    _send_json(handler, 200, result)


def _video_task_preview_route(handler: BaseHTTPRequestHandler, name: str, task_id: str) -> None:
    """GET /api/tools/<name>/task-preview/<task_id>。同源鉴权后按 Range 送成片。

    职责：走桌面令牌、工具权限、owner、``done`` 和授权输出目录。单文件不超过 256 MiB。
    审计只记句柄和字节数，不记路径。
    参数：``handler`` 是 HTTP 请求；``name`` 是工具名；``task_id`` 是 ``vt_`` 句柄。
    返回值：无。
    副作用：读取授权目录里的一个文件，并记 ``resource.call``。
    """
    from services.tools import protocol, video_tasks
    from services.tools.output_grant import audit
    from services.tools.video_host import VideoError

    if not isinstance(name, str) or not name or _TASK_PREVIEW.fullmatch(task_id or "") is None:
        _send_json(handler, 404, {"code": "not_found", "message": "没有这个成片。"})
        return
    pack = _library_pack(name)
    if pack is None or "ui" not in pack.effective():
        audit("resource.call", op="preview", caller=name, ok=False, error_code="permission_denied")
        _send_json(handler, 403, {"code": "permission_denied", "message": "这个工具不能预览成片。"})
        return
    if not protocol._has_resource(name, "video_task_pack"):
        audit("resource.call", op="preview", caller=name, ok=False, error_code="protocol_not_granted")
        _send_json(handler, 403, {"code": "protocol_not_granted", "message": "没有任务包授权。"})
        return
    try:
        source = video_tasks.preview_source(name, task_id)
    except VideoError as exc:
        audit("resource.call", op="preview", caller=name, ok=False, error_code=exc.code, handle_kind=task_id)
        status = 404 if exc.code in ("handle_invalid", "preview_unavailable") else 400
        _send_json(handler, status, {"code": exc.code, "message": exc.message})
        return
    size = source["bytes"]
    start, end, partial = _parse_range(handler.headers.get("Range"), size)
    if start is None:
        handler.send_response(416)
        handler.send_header("Content-Range", f"bytes */{size}")
        handler.send_header("Accept-Ranges", "bytes")
        handler.send_header("Content-Length", "0")
        handler.send_header("Cache-Control", "no-store")
        handler.end_headers()
        audit("resource.call", op="preview", caller=name, ok=False, error_code="invalid_parameter",
              handle_kind=task_id, bytes=size)
        return
    length = end - start + 1
    handler.send_response(206 if partial else 200)
    handler.send_header("Content-Type", source["media"])
    handler.send_header("Accept-Ranges", "bytes")
    handler.send_header("Content-Length", str(length))
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("X-Content-Type-Options", "nosniff")
    if partial:
        handler.send_header("Content-Range", f"bytes {start}-{end}/{size}")
    handler.end_headers()
    try:
        with open(source["path"], "rb") as handle:
            handle.seek(start)
            remaining = length
            while remaining > 0:
                chunk = handle.read(min(64 * 1024, remaining))
                if not chunk:
                    break
                handler.wfile.write(chunk)
                remaining -= len(chunk)
    except OSError:
        audit("resource.call", op="preview", caller=name, ok=False, error_code="preview_unavailable",
              handle_kind=task_id, bytes=size)
        return
    audit("resource.call", op="preview", caller=name, ok=True, handle_kind=task_id, bytes=length)


def _parse_range(header, size: int) -> tuple[int | None, int | None, bool]:
    """解析 ``Range: bytes=``。没有 Range 时返回整文件。"""
    if not header:
        return 0, size - 1, False
    if not isinstance(header, str):
        return None, None, False
    matched = _RANGE.fullmatch(header.strip())
    if matched is None or size <= 0:
        return None, None, False
    left, right = matched.group(1), matched.group(2)
    if left == "" and right == "":
        return None, None, False
    if left == "":
        suffix = int(right)
        if suffix <= 0:
            return None, None, False
        start = max(0, size - suffix)
        return start, size - 1, True
    start = int(left)
    end = int(right) if right != "" else size - 1
    if start >= size or end < start:
        return None, None, False
    return start, min(end, size - 1), True


def _video_task_status_route(handler: BaseHTTPRequestHandler, name: str) -> None:
    """把这个工具的任务状态交给宿主页面。

    职责：只返回公开视图。没有路径、像素、文案和图正文。面板不直接请求这条接口。
    参数：``handler`` 是 HTTP 请求；``name`` 是工具名。
    返回值：无。
    副作用：可能读任务表。
    """
    from services.tools import video_tasks

    _send_json(handler, 200, video_tasks.list_tasks(name))


def _tool_library_route(handler: BaseHTTPRequestHandler, app, method: str, name: str) -> None:
    """POST /api/tools/<name>/library。写在 _dispatch 里，桌面令牌仍只在进路由前检查一次。
    自己记 web.request，只带 op，不带 body。宿主不 import 已安装的 tool.py。"""
    pack = _library_pack(name)
    if pack is None:
        _send_json(handler, 404, {"code": "not_found", "message": "没有这个接口。"})
        return
    if method != "POST":
        _send_json(handler, 405, {"code": "method_not_allowed", "message": "只能 POST。"})
        return
    length = _content_length(handler)
    if length < 0 or length > _LIBRARY_BODY_MAX:
        raise chat_run.RequestError(400, "payload_too_large", "library 请求太大。")
    body = _read_json(handler, max_body=_LIBRARY_BODY_MAX)
    op = body.get("op")
    op_field = op if isinstance(op, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,40}", op) else ""
    telemetry.record(
        "web.request", trace_id="lib_" + uuid.uuid4().hex, method="POST",
        path=f"/api/tools/{name}/library", op=op_field,
    )
    from services.tools import packs as tool_packs

    lists = tool_packs.authorized_library(pack)
    host_ops = set(lists["host_ops"])
    panel_ops = set(lists["panel_ops"])
    if isinstance(op, str) and op in host_ops:
        _send_json(handler, 400, {"code": "host_only", "message": "这个操作只能由宿主调用。"})
        return
    if not isinstance(op, str) or op not in panel_ops:
        _send_json(handler, 400, {"code": "invalid_parameter", "message": "不认识的操作。"})
        return
    if op in _HOST_DIRECT_OPS:
        _send_json(handler, *_library_assets(app))
        return
    raw_body = body.get("body", {})
    if not isinstance(raw_body, dict):
        _send_json(handler, 400, {"code": "invalid_parameter", "message": "body 要是对象。"})
        return
    if "revision" in body:
        revision = body.get("revision")
    elif "revision" in raw_body:
        revision = raw_body.get("revision")
    else:
        revision = None
    problem = tool_packs.gate(pack)
    if problem:
        error = problem.get("error") if isinstance(problem.get("error"), dict) else {}
        _send_json(handler, 403, {
            "code": str(error.get("code") or "permission_denied"),
            "message": str(error.get("message") or "工具不可用。"),
        })
        return
    from services.tools import protocol as host_protocol

    host_protocol.begin_timing()
    try:
        result = chat_run._library_call(pack, app, op, raw_body, revision=revision)
        envelope = isinstance(result, dict) and (
            isinstance(result.get("protocol"), dict)
            or isinstance(result.get("host_request"), dict)
            or isinstance(result.get("resource"), dict)
        )
        if envelope:
            result = _without_data_urls(result)
            host_req = result.get("host_request") if isinstance(result, dict) else None
            if isinstance(host_req, dict) and host_req.get("kind") == "pick_keyframe_images":
                from services.tools import keyframe_import

                result = keyframe_import.fulfill(
                    pack, app, host_req,
                    confirm=True if body.get("confirmed") is True else None,
                    host_path=body.get("host_path") if isinstance(body.get("host_path"), str) else None,
                    host_choice=body.get("host_choice") if isinstance(body.get("host_choice"), str) else None,
                    request_body=raw_body,
                )
            else:
                result = host_protocol.fulfill_library_result(
                    pack.name, result,
                    confirm=True if body.get("confirmed") is True else None,
                    host_path=body.get("host_path") if isinstance(body.get("host_path"), str) else None,
                    host_choice=body.get("host_choice") if isinstance(body.get("host_choice"), str) else None,
                )
            if isinstance(result, dict):
                result = _without_data_urls(result, keep_host_preview=True)
        elif isinstance(result, dict):
            # 沙箱自带的 data_url 一律丢掉，再由宿主按标记贴预览。
            result = _without_data_urls(result)
        if _library_result_ok(result):
            result = _attach_library_previews(pack.name, result)
        status, view = _library_http_result(result)
        try:
            raw_view = json.dumps(view, ensure_ascii=False).encode("utf-8")
            host_protocol.finish_timing(response_bytes=len(raw_view))
        except Exception:
            host_protocol.finish_timing()
        _send_json(handler, status, view)
    except Exception:
        host_protocol.finish_timing()
        raise


def _library_assets(app) -> tuple[int, dict]:
    """宿主直接回答模型/LoRA 文件名。不进沙箱，响应里没有地址、令牌和工作流路径。"""
    import comfy_client

    try:
        values = app.tools.effective("comfyui")
        base = str(values.get("base_url") or "").rstrip("/")
        token = str(values.get("auth_token") or "")
        info = tool_config.read_object_info(base, token)
        fields_path = values.get("image_fields")
        slot = "unet"
        if fields_path:
            with open(tool_config._resolve(str(fields_path)), encoding="utf-8") as handle:
                fields = json.load(handle)
            if isinstance(fields, dict) and "unet_name" not in fields and "ckpt_name" in fields:
                slot = "checkpoint"
    except Exception:
        return 400, {"code": "comfy_unreachable", "message": "列不出模型，生成时将无法覆盖模型或 LoRA。"}
    if slot == "checkpoint":
        models = comfy_client.listed_names(info, "CheckpointLoaderSimple", "ckpt_name")
    else:
        models = comfy_client.listed_names(info, "UNETLoader", "unet_name")
    loras = comfy_client.listed_loras(info)
    truncated = len(models) > 2000 or len(loras) > 2000
    return 200, {"slot": slot, "models": models[:2000], "loras": loras[:2000], "truncated": truncated}


def _blob_path(name: str, rel) -> str | None:
    """只接受 blobs/<64 位小写 hex>.png，realpath 之后仍在这个工具的数据目录里。"""
    from services.tools import sandbox

    if not isinstance(rel, str) or not _BLOB_NAME.fullmatch(rel):
        return None
    root = sandbox.pack_data_dir(name)
    if not root:
        return None
    root_real = os.path.realpath(root)
    path = os.path.realpath(os.path.join(root_real, rel))
    if path != root_real and not path.startswith(root_real + os.sep):
        return None
    return path


def _library_result_ok(result) -> bool:
    """沙箱结果是不是可以贴预览的成功对象。

    职责：``error`` 对象和 ``ok: false`` 都不贴图。
    参数：``result`` 是 ``library()`` 的返回值。
    返回值：可以贴预览时为 True。
    副作用：无。
    """
    return isinstance(result, dict) and result.get("ok") is not False and not (
        isinstance(result.get("error"), dict) and result.get("error")
    )


def _thumb_limit() -> int:
    """小图文件上限，和生成时写入的上限是同一个数。

    职责：列表路径拒绝把超过这个大小的文件当成缩略图编码。
    参数：无。
    返回值：字节数。
    副作用：无。
    """
    import png_thumb

    return png_thumb.THUMB_MAX_BYTES


def _data_url_for_blob(name: str, rel: str, limit: int) -> tuple[str | None, str | None]:
    """把一个 blob 读成 data URL。

    职责：超过 ``limit`` 不读进内存。路径必须落在这个工具的数据目录里。
    参数：``name`` 是工具名；``rel`` 是 ``blobs/<sha>.png``；``limit`` 是文件字节上限。
    返回值：``(image_state, data_url)``。成功时 state 为 None。
    副作用：读取该文件。
    """
    path = _blob_path(name, rel)
    if path is None or not os.path.isfile(path):
        return "missing", None
    try:
        size = os.path.getsize(path)
    except OSError:
        return "missing", None
    if size > limit:
        return "too_large", None
    try:
        with open(path, "rb") as handle:
            raw = handle.read()
    except OSError:
        return "missing", None
    if len(raw) > limit:
        return "too_large", None
    return None, "data:image/png;base64," + base64.b64encode(raw).decode("ascii")


def _attach_library_previews(name: str, result: dict) -> dict:
    """按预览标记把 blob 贴成 data_url。

    职责：先序遍历结果。对象同时有 ``blobs/<64 位十六进制>.png`` 的 blob，且 preview 为 full 或 thumb，
    就是标记。data_url 贴在这个对象上。全图最多一张（文件不超过 8 MiB）；小图可以多张，每张不超过 32 KiB。
    文件不在标 image_state=missing，超过上限标 too_large，都不编码。多出来的 full 标记不再贴。
    参数：``name`` 是工具名；``result`` 是已经去掉沙箱 data_url 的结果。
    返回值：同一棵树。贴上的对象多了 data_url，或 image_state 为 missing / too_large。
    副作用：读取这个工具数据目录里不超过上限的 PNG。像素不进沙箱标准输出。
    """
    state = {"full_used": False}

    def visit(node) -> None:
        if isinstance(node, dict):
            _attach_one_preview(name, node, state)
            for item in node.values():
                visit(item)
        elif isinstance(node, list):
            for item in node:
                visit(item)

    visit(result)
    return result


def _attach_one_preview(name: str, obj: dict, state: dict) -> None:
    """给一个标记对象贴预览。

    职责：不是标记就什么都不做。第一张 full 用全图上限，thumb 用小图上限。
    参数：``name`` 是工具名；``obj`` 是结果里的对象；``state`` 记下全图名额用过没有。
    返回值：无。
    副作用：可能读取一张 PNG，并改 ``obj`` 的 data_url 或 image_state。
    """
    if obj.get("host_preview") is True and obj.get("preview") in _PREVIEW_KINDS:
        size = _data_url_size(obj.get("data_url"))
        limit = _PNG_MAX if obj.get("preview") == "full" else _thumb_limit()
        if isinstance(size, int) and size <= limit:
            if obj.get("preview") == "full":
                if state["full_used"]:
                    obj.pop("data_url", None)
                    return
                state["full_used"] = True
            return
    if not _is_preview_marker(obj):
        return
    kind = obj.get("preview")
    if kind == "full":
        if state["full_used"]:
            return
        state["full_used"] = True
        limit = _PNG_MAX
    else:
        limit = _thumb_limit()
    image_state, data_url = _data_url_for_blob(name, obj.get("blob"), limit)
    if image_state or not data_url:
        obj["image_state"] = image_state or "missing"
        obj.pop("data_url", None)
        return
    obj.pop("image_state", None)
    obj["data_url"] = data_url


def _form_tool_route(handler: BaseHTTPRequestHandler, app, method: str, name: str, action: str) -> None:
    """#86：表单工具（entry.kind=module）的目录和预览。都过宿主守卫（content_guard）。"""
    pack = module_tools.get(name)
    if pack is None:
        _send_json(handler, 404, {"code": "not_found", "message": "没有这个表单工具。"})
        return
    config = chat_run._tool_config(app, name)
    try:
        if action == "catalog" and method == "GET":
            _send_json(handler, 200, module_tools.catalog(pack, config))
            return
        if action == "preview" and method == "POST":
            body = _read_json(handler)
            _send_json(handler, 200, module_tools.compose(pack, body.get("fields") or {}, config, phase="preview"))
            return
    except content_guard.GuardError as exc:
        _send_json(handler, 400, exc.public())
        return
    _send_json(handler, 405, {"code": "method_not_allowed", "message": "不支持这个方法。"})


def _toolpack_route(handler: BaseHTTPRequestHandler, app, method: str, path: str) -> None:
    """工具包：检查 / 安装 / 卸载 / 导出。source 是本机目录或 .zip 路径（服务只听 127.0.0.1）。
    安装 = 复制到仓库的 toolpacks/installed/<name>（不进 git）。accept_permissions 要和检查结果的 accept 完全一致：
    声明的权限 + "code"（包里有代码）+ "rating_adult"（rating=adult）。旧的 pack.json 预设包不再支持。"""
    packs = tool_config._packs()
    try:
        if path == "/api/toolpacks/inspect" and method == "POST":
            body = _read_json(handler)
            info = packs.inspect(str(body.get("source") or ""))
            info["type"] = "tool"
            _send_json(handler, 200, info)
            return
        if path == "/api/toolpacks/install" and method == "POST":
            if not _config_write_allowed(handler, "toolpack_install"):
                return
            body = _read_json(handler)
            summary = packs.install(str(body.get("source") or ""), body.get("accept_permissions"))
            fields = ["permissions"] + (["code"] if summary.get("code") else []) + (
                ["rating"] if summary.get("rating") == "adult" else [])
            _audit_config_write("toolpack_install", fields)
            _send_json(handler, 200, {"ok": True, "installed": summary})
            return
        parts = path[len("/api/toolpacks/"):].split("/")
        name = urllib.parse.unquote(parts[0]) if parts and parts[0] else ""
        if name and parts[1:] == ["uninstall"] and method == "POST":
            if not _config_write_allowed(handler, "toolpack_uninstall"):
                return
            packs.uninstall(name)
            _audit_config_write("toolpack_uninstall", ["pack"])
            _send_json(handler, 200, {"ok": True, "removed": name})
            return
        if name and parts[1:2] == ["mcp"]:
            _mcp_route(handler, packs, name, method, parts[2:])
            return
        if name and parts[1:] == ["export"] and method == "GET":
            raw = packs.export(name)
            handler.send_response(200)
            handler.send_header("Content-Type", "application/zip")
            handler.send_header("Content-Disposition", f'attachment; filename="{name}.zip"')
            handler.send_header("Content-Length", str(len(raw)))
            handler.send_header("X-Content-Type-Options", "nosniff")
            handler.end_headers()
            handler.wfile.write(raw)
            return
    except packs.PackError as exc:
        status = 404 if exc.code == "not_found" else 400
        _send_json(handler, status, exc.payload())
        return
    _send_json(handler, 404, {"code": "not_found", "message": "找不到。"})


def _mcp_route(handler, packs, name: str, method: str, rest: list) -> None:
    """14.A（#78）MCP 工具包的远端工具：看列表 / 刷新（连 server 拿 tools/list）/ 逐个启用（带摘要）/ 停用。
    刷新、启用、停用都算配置写入：只给本机同源请求，记 security.config_changed。"""
    from services.tools import mcp_client

    pack = packs.find(name)
    if not packs.is_mcp(pack):
        _send_json(handler, 404, {"code": "not_found", "message": "没有这个 MCP 工具包。"})
        return
    try:
        if rest == [] and method == "GET":
            _send_json(handler, 200, {"ok": True, "mcp": mcp_client.view(pack)})
            return
        if rest in (["refresh"], ["enable"], ["disable"]) and method == "POST":
            if not _config_write_allowed(handler, "toolpack_mcp"):
                return
            body = _read_json(handler) if rest != ["refresh"] else {}
            if rest == ["refresh"]:
                view = mcp_client.refresh(pack)
            elif rest == ["enable"]:
                view = mcp_client.enable(pack, str(body.get("tool") or ""), body.get("digest"),
                                         acknowledge=body.get("acknowledge"))
            else:
                view = mcp_client.disable(pack, str(body.get("tool") or ""))
            _audit_config_write("toolpack_mcp", ["mcp_" + rest[0]])
            _send_json(handler, 200, {"ok": True, "mcp": view})
            return
    except mcp_client.McpError as exc:
        status = 404 if exc.code == "not_found" else 400
        _send_json(handler, status, {"code": exc.code, "message": exc.message})
        return
    _send_json(handler, 404, {"code": "not_found", "message": "找不到。"})


def _agent_route(handler: BaseHTTPRequestHandler, method: str, path: str) -> None:
    """Agent（ADR 0005）：列出 / 检查 / 安装 / 卸载 / 导出，和工具包同一套路。"""
    from services.runtime import agents

    try:
        if path == "/api/agents" and method == "GET":
            _send_json(handler, 200, {"agents": [agents.summary(a) for a in agents.discover()]})
            return
        if path == "/api/agents/inspect" and method == "POST":
            body = _read_json(handler)
            _send_json(handler, 200, agents.inspect(str(body.get("source") or "")))
            return
        if path == "/api/agents/install" and method == "POST":
            body = _read_json(handler)
            _send_json(handler, 200, {"ok": True, "installed": agents.install(str(body.get("source") or ""))})
            return
        parts = path[len("/api/agents/"):].split("/")
        name = urllib.parse.unquote(parts[0]) if parts and parts[0] else ""
        if name and parts[1:] == ["uninstall"] and method == "POST":
            agents.uninstall(name)
            _send_json(handler, 200, {"ok": True, "removed": name})
            return
        if name and parts[1:] == ["export"] and method == "GET":
            raw = agents.export(name)
            handler.send_response(200)
            handler.send_header("Content-Type", "application/zip")
            handler.send_header("Content-Disposition", f'attachment; filename="{name}.zip"')
            handler.send_header("Content-Length", str(len(raw)))
            handler.send_header("X-Content-Type-Options", "nosniff")
            handler.end_headers()
            handler.wfile.write(raw)
            return
    except agents.AgentError as exc:
        _send_json(handler, 404 if exc.code == "not_found" else 400, exc.payload())
        return
    _send_json(handler, 404, {"code": "not_found", "message": "找不到。"})


def _read_json(handler: BaseHTTPRequestHandler, max_body: int = _MAX_BODY) -> dict:
    content_type = handler.headers.get("Content-Type", "")
    if "application/json" not in content_type:
        raise chat_run.RequestError(415, "invalid_json", "请求需要 JSON。")
    try:
        length = int(handler.headers.get("Content-Length") or 0)
    except ValueError as exc:
        raise chat_run.RequestError(400, "invalid_json", "请求不是 JSON。") from exc
    if length < 0 or length > max_body:
        raise chat_run.RequestError(413, "payload_too_large", "这条请求太长了。")
    raw = handler.rfile.read(length) if length else b""
    handler._mas_body_read = True
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise chat_run.RequestError(400, "invalid_json", "请求不是 JSON。") from exc
    if not isinstance(data, dict):
        raise chat_run.RequestError(400, "invalid_json", "请求不是 JSON 对象。")
    return data


def _send_json(handler: BaseHTTPRequestHandler, status: int, payload: dict) -> None:
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(raw)))
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.send_header("X-MAS-Build", STATIC_BUILD)
    handler.end_headers()
    handler.wfile.write(raw)


def _send_file(handler: BaseHTTPRequestHandler, path: str, content_type: str) -> None:
    with open(path, "rb") as handle:
        raw = handle.read()
    handler.send_response(200)
    handler.send_header("Content-Type", content_type)
    handler.send_header("Content-Length", str(len(raw)))
    handler.send_header("Cache-Control", "no-cache")
    handler.send_header("X-Content-Type-Options", "nosniff")
    if content_type.startswith("text/html"):
        handler.send_header(
            "Content-Security-Policy",
            "default-src 'self'; style-src 'self'; script-src 'self'; connect-src 'self'; "
            "object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'self'",
        )
        handler.send_header("Referrer-Policy", "no-referrer")
    handler.end_headers()
    handler.wfile.write(raw)


def _send_bytes(handler: BaseHTTPRequestHandler, raw: bytes, content_type: str) -> None:
    handler.send_response(200)
    handler.send_header("Content-Type", content_type)
    handler.send_header("Content-Length", str(len(raw)))
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.end_headers()
    handler.wfile.write(raw)


def _send_artifact(handler: BaseHTTPRequestHandler, session_id: str, artifact_id: str) -> None:
    path, media = image_run.open_artifact(session_id, artifact_id)
    if not path:
        _send_json(handler, 404, {"code": "not_found", "message": "找不到这张图片。"})
        return
    with open(path, "rb") as handle:
        raw = handle.read()
    handler.send_response(200)
    handler.send_header("Content-Type", media)
    handler.send_header("Content-Length", str(len(raw)))
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.end_headers()
    handler.wfile.write(raw)


def _send_sse(handler: BaseHTTPRequestHandler, run: chat_run.Run, after: int) -> None:
    handler.send_response(200)
    handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
    handler.send_header("Cache-Control", "no-cache, no-transform")
    handler.send_header("Transfer-Encoding", "chunked")
    handler.send_header("X-Accel-Buffering", "no")
    handler.end_headers()
    try:
        handler.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except OSError:
        pass
    try:
        for event in run.listen(after):
            block = (
                f"event: {event['type']}\n"
                f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
            ).encode("utf-8")
            _chunk(handler, block)
        _chunk(handler, b"")
    except OSError:
        return


def _chunk(handler: BaseHTTPRequestHandler, block: bytes) -> None:
    handler.wfile.write(f"{len(block):x}\r\n".encode("ascii"))
    handler.wfile.write(block)
    handler.wfile.write(b"\r\n")
    handler.wfile.flush()


if __name__ == "__main__":
    main()
