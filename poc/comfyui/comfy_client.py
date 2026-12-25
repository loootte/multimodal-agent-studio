"""ComfyUI 客户端：提交、进度、下载和取消。

`submit` 在 `POST /prompt` 返回 `prompt_id` 后立即返回，不等到出图结束。
进度按 `prompt_id` 分开。WebSocket 断开时用 `/history/{prompt_id}` 补状态。
错误里保留 ComfyUI 的原文，这里不做翻译。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

try:  # 网页和运行时里有统一遥测；单独跑 PoC 时没有也不影响
    from services import telemetry as _telemetry
except ImportError:  # pragma: no cover
    _telemetry = None

try:  # 出站审计（#57）：提交工作流也算一次出站，渠道 comfyui_local；单独跑 PoC 时没有也不影响
    from services.gateway import egress as _egress
except ImportError:  # pragma: no cover
    _egress = None


def _egress_ticket(base: str, payload: dict | None, body: bytes | None = None):
    if _egress is None:
        return None
    try:
        if payload is None:  # 上传参考图：只有字节，按图片度量，算本地派生内容（策略 raw_upload，#59）
            return _egress.guard("comfyui_local", base, None, body=body, exempt=(), raw_upload=True,
                                 local_derived=True, modality=("image",))
        return _egress.guard("comfyui_local", base, payload, exempt=())
    except Exception:
        return None


def _egress_refused(ticket) -> None:
    """出站策略拦下（#59）：已记 egress.blocked，不打开连接。"""
    if ticket is not None and getattr(ticket, "hit", False):
        code = getattr(ticket, "reason_code", None) or "egress_policy_denied"
        raise ComfyFailure(f"出站策略拦下了这次 ComfyUI 请求（{code}），没有打开连接。", {"error": {"type": code}})


def _egress_done(ticket, ok: bool, reason: str = "") -> None:
    if ticket is None:
        return
    try:
        if ok:
            ticket.sent(http_status=200)
        else:
            ticket.failed(reason or "rejected")
    except Exception:
        pass


def _note(kind: str, **fields) -> None:
    if _telemetry is not None:
        try:
            _telemetry.record(kind, **fields)
        except Exception:
            pass


DEFAULT_BASE = "http://127.0.0.1:8188"

# /object_info 在本机可能有数 MB，冷读要留足时间。成功结果按 (地址, 令牌) 短时共用。
OBJECT_INFO_TTL_SEC = 60.0
OBJECT_INFO_TIMEOUT_SEC = 45
_object_info_guard = threading.Lock()
_object_info_cache: dict[tuple[str, str], tuple[float, dict]] = {}
_object_info_waiters: dict[tuple[str, str], threading.Event] = {}


def clear_object_info_cache() -> None:
    """丢掉内存里的 /object_info。测试在假 ComfyUI 改节点列表后调用。失败结果本来就不进缓存。"""
    with _object_info_guard:
        _object_info_cache.clear()


def _object_info_key(base: str, token: str | None) -> tuple[str, str]:
    return (str(base or "").rstrip("/"), str(token or ""))


class JobLanes:
    """图片和视频分开排队。视频同时只跑一个，提交视频不会取消正在跑的图片。"""

    def __init__(self) -> None:
        self._video = threading.BoundedSemaphore(1)
        self._guard = threading.Lock()
        self._images: set[str] = set()
        self._videos: set[str] = set()

    def acquire(self, lane: str) -> None:
        if lane == "video":
            self._video.acquire()

    def release(self, lane: str) -> None:
        if lane == "video":
            self._video.release()

    def remember(self, lane: str, prompt_id: str) -> None:
        with self._guard:
            (self._videos if lane == "video" else self._images).add(prompt_id)

    def forget(self, lane: str, prompt_id: str) -> None:
        with self._guard:
            (self._videos if lane == "video" else self._images).discard(prompt_id)


LANES = JobLanes()


class ComfyFailure(Exception):
    def __init__(self, message: str, payload=None, prompt_id: str | None = None):
        super().__init__(message)
        self.message = message
        self.payload = payload
        self.prompt_id = prompt_id


def ws_url(base: str, client_id: str) -> str:
    parsed = urllib.parse.urlparse(base)
    scheme = "wss" if parsed.scheme == "https" else "ws"
    return urllib.parse.urlunparse(
        (scheme, parsed.netloc, "/ws", "", urllib.parse.urlencode({"clientId": client_id}), "")
    )


def original_error_text(payload) -> str:
    """抽出 ComfyUI 自己的错误句子。不收录 traceback，也不改写原文。"""
    parts: list[str] = []

    def add(value) -> None:
        if not isinstance(value, str):
            return
        text = value.strip()
        if text and text not in parts:
            parts.append(text)

    if isinstance(payload, str):
        add(payload)
        return "\n".join(parts)
    if not isinstance(payload, dict):
        return ""
    add(payload.get("exception_message"))
    error = payload.get("error")
    if isinstance(error, dict):
        add(error.get("message"))
        add(error.get("details"))
        add(error.get("exception_message"))
    elif isinstance(error, str):
        add(error)
    node_errors = payload.get("node_errors")
    if isinstance(node_errors, dict):
        for info in node_errors.values():
            if not isinstance(info, dict):
                continue
            for item in info.get("errors") or []:
                if isinstance(item, dict):
                    message = str(item.get("message") or "").strip()
                    details = str(item.get("details") or "").strip()
                    if message and details:
                        add(f"{message}: {details}")
                    else:
                        add(message or details)
                else:
                    add(str(item) if item is not None else "")
    status = payload.get("status") if isinstance(payload.get("status"), dict) else payload
    messages = status.get("messages") if isinstance(status, dict) else None
    if isinstance(messages, list):
        for item in messages:
            data = None
            if isinstance(item, (list, tuple)) and len(item) >= 2:
                data = item[1]
            elif isinstance(item, dict):
                data = item
            if isinstance(data, dict):
                add(data.get("exception_message"))
    return "\n".join(parts)


def _progress_fields(value, maximum) -> dict:
    fields = {"value": value, "max": maximum, "percent": None}
    if isinstance(value, bool) or isinstance(maximum, bool):
        return fields
    if isinstance(value, (int, float)) and isinstance(maximum, (int, float)) and maximum:
        fields["percent"] = int(round(100 * float(value) / float(maximum)))
    return fields


def parse_ws_events(raw) -> list[dict]:
    if isinstance(raw, (bytes, bytearray)) or not isinstance(raw, str):
        return []
    try:
        message = json.loads(raw)
    except json.JSONDecodeError:
        return []
    if not isinstance(message, dict):
        return []
    kind = message.get("type")
    data = message.get("data") or {}
    if not isinstance(data, dict):
        return []
    if kind == "progress_state":
        events = []
        nodes = data.get("nodes") or {}
        if not isinstance(nodes, dict):
            return []
        for node_id, state in nodes.items():
            if not isinstance(state, dict) or state.get("state") == "finished":
                continue
            event = {
                "type": "progress",
                "prompt_id": data.get("prompt_id") or state.get("prompt_id") or None,
                "node": str(node_id),
                "raw": data,
            }
            event.update(_progress_fields(state.get("value"), state.get("max")))
            if event["percent"] is None and not event["max"]:
                continue
            events.append(event)
        return events
    if kind not in {
        "progress",
        "executing",
        "executed",
        "execution_error",
        "execution_success",
        "execution_interrupted",
    }:
        return []
    event = {
        "type": kind,
        "prompt_id": data.get("prompt_id") or None,
        "node": data.get("node") if "node" in data else data.get("node_id"),
        "raw": data,
    }
    if kind == "progress":
        event.update(_progress_fields(data.get("value"), data.get("max")))
    return [event]


def parse_ws_message(raw) -> dict | None:
    events = parse_ws_events(raw)
    return events[0] if events else None


def bind_prompt_id(event: dict, active_ids: set[str]) -> dict | None:
    """有 prompt_id 就留在自己的桶里。没有 id 时，只有一个在跟踪的任务才能认领。"""
    bound = dict(event)
    prompt_id = bound.get("prompt_id")
    if prompt_id:
        return bound
    if len(active_ids) == 1:
        bound["prompt_id"] = next(iter(active_ids))
        return bound
    return None


# 先保持原来的四类，再补自定义节点常用的桶。不读磁盘路径。
_OUTPUT_BUCKETS = ("images", "gifs", "videos", "audio", "video", "gif", "animated", "files")


def _output_basename(value: str) -> str:
    """从 history 里的文件名取出给 /view 用的最后一段。

    职责：绝对路径和 ``..`` 都丢掉目录，只留文件名。不打开那个路径。
    参数：``value`` 是 history 里的 filename。
    返回值：文件名。不能用时是空字符串。
    副作用：无。
    """
    text = value.replace("\\", "/").strip()
    if not text or ".." in text.split("/"):
        return ""
    name = os.path.basename(text)
    if not name or name in (".", "..") or "/" in name or "\\" in name or len(name) > 180:
        return ""
    return name


def _output_subfolder(filename: str, declared) -> str:
    """给 /view 用的子目录。

    职责：只接受相对子目录。绝对路径和 ``..`` 都不用。
    参数：``filename`` 是原始文件名；``declared`` 是条目里的 subfolder。
    返回值：子目录。没有时是空字符串。
    副作用：无。
    """
    if isinstance(declared, str) and declared.strip():
        sub = declared.replace("\\", "/").strip().strip("/")
    else:
        text = filename.replace("\\", "/")
        sub = text.rsplit("/", 1)[0].strip("/") if "/" in text else ""
    if not sub or sub.startswith("/") or (len(sub) >= 2 and sub[1] == ":"):
        return ""
    parts = [part for part in sub.split("/") if part and part != "."]
    if not parts or any(part == ".." for part in parts):
        return ""
    return "/".join(parts)[:180]


def normalize_output_item(item) -> dict | None:
    """收成 ``/view`` 能下载的文件描述。

    职责：只要文件名、子目录和类型。目录部分不留下来打开。
    参数：``item`` 是 history 里的一条，或一个文件名字符串。
    返回值：描述。不能下载时为 None。
    副作用：无。
    """
    if isinstance(item, str):
        name = _output_basename(item)
        if not name or "." not in name:
            return None
        return {"filename": name, "subfolder": _output_subfolder(item, ""), "type": "output"}
    if not isinstance(item, dict):
        return None
    raw_name = item.get("filename")
    if not isinstance(raw_name, str) or not raw_name.strip():
        return None
    name = _output_basename(raw_name)
    if not name:
        return None
    folder_type = item.get("type") if item.get("type") in ("output", "temp", "input") else "output"
    return {
        "filename": name,
        "subfolder": _output_subfolder(raw_name, item.get("subfolder")),
        "type": folder_type,
    }


def _collect_output_items(node_out, found: list, seen: set) -> None:
    """从一个节点输出里收集可下载文件。

    职责：标准四类之外，也认 ``video`` / ``animated`` / ``files``，以及包在 ``ui`` 里的同一份结构。
    参数：``node_out`` 是一个节点的输出；``found`` 和 ``seen`` 是收集用的。
    返回值：无。
    副作用：往 ``found`` 里追加。
    """
    if not isinstance(node_out, dict):
        return
    sources = [node_out]
    nested = node_out.get("ui")
    if isinstance(nested, dict):
        sources.append(nested)
    for source in sources:
        for key in _OUTPUT_BUCKETS:
            items = source.get(key)
            if isinstance(items, dict):
                items = [items]
            elif isinstance(items, str):
                items = [items]
            elif not isinstance(items, list):
                continue
            for item in items:
                norm = normalize_output_item(item)
                if not norm:
                    continue
                identity = (norm["filename"], norm["subfolder"], norm["type"])
                if identity in seen:
                    continue
                seen.add(identity)
                found.append(norm)


def output_files(entry: dict) -> list[dict]:
    found = []
    seen = set()
    if not isinstance(entry, dict):
        return found
    outputs = entry.get("outputs") or {}
    if isinstance(outputs, dict):
        for node_out in outputs.values():
            _collect_output_items(node_out, found, seen)
    status = entry.get("status") if isinstance(entry.get("status"), dict) else {}
    for message in status.get("messages") or []:
        payload = None
        kind = ""
        if isinstance(message, (list, tuple)) and message:
            kind = str(message[0])
            payload = message[1] if len(message) > 1 else None
        elif isinstance(message, dict):
            kind = str(message.get("type") or "")
            payload = message.get("data") if isinstance(message.get("data"), dict) else message
        if kind != "executed" or not isinstance(payload, dict):
            continue
        output = payload.get("output") if isinstance(payload.get("output"), dict) else payload
        _collect_output_items(output, found, seen)
    return found


def status_of(entry: dict) -> tuple[str, bool]:
    status = entry.get("status") or {}
    return str(status.get("status_str") or ""), bool(status.get("completed"))


def message_types(entry: dict) -> list[str]:
    status = entry.get("status") or {}
    found = []
    for item in status.get("messages") or []:
        if isinstance(item, (list, tuple)) and item:
            found.append(str(item[0]))
        elif isinstance(item, dict) and item.get("type"):
            found.append(str(item["type"]))
    return found


def job_state(entry: dict | None) -> str:
    if not isinstance(entry, dict):
        return "missing"
    if "execution_interrupted" in message_types(entry):
        return "interrupted"
    status_str, completed = status_of(entry)
    if status_str == "error":
        return "error"
    if output_files(entry) and (status_str == "success" or completed):
        return "success"
    if status_str == "success":
        return "success_without_files"
    return "running"


# 网页工具配置可以装一个取令牌的函数；没装时读环境变量 COMFY_AUTH_TOKEN。
TOKEN_SOURCE = None


def current_token() -> str:
    if TOKEN_SOURCE is not None:
        try:
            value = TOKEN_SOURCE()
        except Exception:
            value = None
        if value:
            return str(value)
    return os.environ.get("COMFY_AUTH_TOKEN", "")


class ComfyClient:
    def __init__(self, base: str | None = None, client_id: str | None = None, urlopen=None, connect=None, token: str | None = None):
        self.base = (base or DEFAULT_BASE).rstrip("/")
        self.token = current_token() if token is None else token
        self.client_id = client_id or str(uuid.uuid4())
        self._urlopen = urlopen or urllib.request.urlopen
        self._connect = connect
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._start_lock = threading.Lock()
        self._events: dict[str, list[dict]] = {}
        self._inbox: dict[str, list[dict]] = {}
        self._tracked: set[str] = set()
        self._cancelled: set[str] = set()
        self._ws = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._ws_dead = threading.Event()
        self._ws_dead_reported = False

    def object_info(self) -> dict:
        """GET /object_info。和提交用同一个客户端，不另写一套 HTTP。

        同一 (地址, 令牌) 在 TTL 内共用成功结果。失败不缓存。并发冷读只打一次网。
        """
        key = _object_info_key(self.base, self.token)
        while True:
            with _object_info_guard:
                cached = _object_info_cache.get(key)
                if cached is not None and (time.monotonic() - cached[0]) < OBJECT_INFO_TTL_SEC:
                    return cached[1]
                waiter = _object_info_waiters.get(key)
                if waiter is None:
                    waiter = threading.Event()
                    _object_info_waiters[key] = waiter
                    break
            waiter.wait()
        try:
            result = self._request_json(self.base + "/object_info", None, timeout=OBJECT_INFO_TIMEOUT_SEC)
            if not isinstance(result, dict):
                raise ComfyFailure("ComfyUI 的节点列表不是对象。")
            with _object_info_guard:
                _object_info_cache[key] = (time.monotonic(), result)
            return result
        finally:
            with _object_info_guard:
                current = _object_info_waiters.get(key)
                if current is waiter:
                    _object_info_waiters.pop(key, None)
            waiter.set()

    def submit(self, prompt: dict) -> str:
        """提交工作流并立刻返回 prompt_id。不在这里等待采样结束。"""
        self._ensure_listener()
        outgoing = {"prompt": prompt, "client_id": self.client_id}
        ticket = _egress_ticket(self.base, outgoing)
        _egress_refused(ticket)
        try:
            result = self._request_json(self.base + "/prompt", outgoing)
        except ComfyFailure as exc:
            _egress_done(ticket, False, "connect_error" if getattr(exc, "payload", None) is None else "http_error")
            raise
        _egress_done(ticket, True)
        node_errors = result.get("node_errors") or {}
        prompt_id = result.get("prompt_id")
        if node_errors or not prompt_id:
            text = original_error_text(result) or "ComfyUI 拒绝了这张工作流。"
            _note("comfyui.submit", ok=False, error_code="comfy_rejected", base=self.base)
            raise ComfyFailure(text, result, prompt_id if isinstance(prompt_id, str) else None)
        self._track(str(prompt_id))
        _note("comfyui.submit", ok=True, prompt_id=str(prompt_id), base=self.base)
        return str(prompt_id)

    def events(self, prompt_id: str) -> list[dict]:
        with self._lock:
            return [dict(item) for item in self._events.get(prompt_id, [])]

    def history(self, prompt_id: str) -> dict | None:
        payload = self._request_json(f"{self.base}/history/{urllib.parse.quote(prompt_id)}")
        if not isinstance(payload, dict):
            return None
        entry = payload.get(prompt_id)
        if isinstance(entry, dict):
            return entry
        return None

    def queued(self, prompt_id: str) -> bool:
        try:
            payload = self._request_json(self.base + "/queue")
        except ComfyFailure:
            return True
        if not isinstance(payload, dict):
            return True
        for key in ("queue_running", "queue_pending"):
            for item in payload.get(key) or []:
                if isinstance(item, (list, tuple)) and len(item) > 1 and item[1] == prompt_id:
                    return True
        return False

    def running(self, prompt_id: str) -> bool:
        try:
            payload = self._request_json(self.base + "/queue")
        except ComfyFailure:
            return False
        if not isinstance(payload, dict):
            return False
        for item in payload.get("queue_running") or []:
            if isinstance(item, (list, tuple)) and len(item) > 1 and item[1] == prompt_id:
                return True
        return False

    def cancel(self, prompt_id: str, *, interrupt: bool = True) -> None:
        """取消这一次运行。先移出等待队列。只有这次自己正在跑时才 POST /interrupt。"""
        with self._cond:
            self._cancelled.add(prompt_id)
            self._tracked.add(prompt_id)
            self._cond.notify_all()
        self._request_json(self.base + "/queue", {"delete": [prompt_id]})
        if interrupt:
            self._request_json(self.base + "/interrupt", {"prompt_id": prompt_id})

    def wait(self, prompt_id: str, timeout: int, on_event=None) -> dict:
        deadline = time.monotonic() + timeout
        seen = 0
        last_poll = 0.0
        entry = None
        while time.monotonic() < deadline:
            with self._lock:
                events = list(self._events.get(prompt_id, []))
                cancelled = prompt_id in self._cancelled
                ws_dead = self._ws is None or self._ws_dead.is_set()
            new = events[seen:]
            seen = len(events)
            for event in new:
                if on_event is not None:
                    on_event(event)
                self._raise_if_terminal_event(event)
            now = time.monotonic()
            saw_done = any(event.get("type") in {"execution_success", "execution_interrupted"} for event in new)
            saw_finished_node = any(event.get("type") == "executing" and event.get("node") is None for event in new)
            gap = 0.0 if (saw_done or saw_finished_node or cancelled) else (0.5 if ws_dead else 2.0)
            if now - last_poll >= gap:
                last_poll = now
                entry = self.history(prompt_id)
                self._raise_if_terminal_history(prompt_id, entry, cancelled)
                if isinstance(entry, dict) and job_state(entry) == "success":
                    return entry
                if cancelled and not isinstance(entry, dict) and not self.queued(prompt_id):
                    raise ComfyFailure("这次运行已取消，不会记为成功。", None, prompt_id)
            time.sleep(0.05)
        raise ComfyFailure(
            f"等待超时（{timeout} 秒）。视频和图片使用各自的超时，这次没有拿到输出。",
            (entry or {}).get("status") if isinstance(entry, dict) else None,
            prompt_id,
        )

    def download(self, item: dict, output_dir: str) -> str:
        filename = item["filename"]
        subfolder = item.get("subfolder") or ""
        folder_type = item.get("type") or "output"
        query = urllib.parse.urlencode(
            {"filename": filename, "subfolder": subfolder, "type": folder_type}
        )
        url = f"{self.base}/view?{query}"
        relative = os.path.join(subfolder, filename) if subfolder else filename
        destination = os.path.join(output_dir, relative)
        os.makedirs(os.path.dirname(destination) or output_dir, exist_ok=True)
        req = urllib.request.Request(url, headers=self._auth(), method="GET")
        try:
            with self._urlopen(req, timeout=120) as response:
                data = response.read()
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            text = original_error_text(raw) or f"下载输出失败，HTTP {exc.code} {filename}"
            raise ComfyFailure(text, raw) from exc
        except urllib.error.URLError as exc:
            raise ComfyFailure(f"下载输出失败：{filename} ({exc.reason})") from exc
        if not data:
            raise ComfyFailure(f"下载到的文件是空的：{filename}")
        with open(destination, "wb") as handle:
            handle.write(data)
        return os.path.abspath(destination)

    def save_outputs(self, entry: dict, output_dir: str) -> list[str]:
        os.makedirs(output_dir, exist_ok=True)
        unique = []
        seen = set()
        for item in output_files(entry):
            key = (item.get("filename"), item.get("subfolder"), item.get("type"))
            if key in seen:
                continue
            seen.add(key)
            unique.append(item)
        chosen = [item for item in unique if item.get("type") in (None, "output")]
        if not chosen:
            chosen = [item for item in unique if item.get("type") == "temp"]
        saved = [self.download(item, output_dir) for item in chosen]
        if not saved:
            raise ComfyFailure("执行成功，但历史记录里没有可下载的文件。", entry.get("outputs"))
        return saved

    def upload_image(self, path: str) -> str:
        if not os.path.isfile(path):
            raise ComfyFailure(f"参考图不存在：{path}")
        filename = os.path.basename(path)
        ext = os.path.splitext(filename)[1].lower()
        mime = {
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".webp": "image/webp",
        }.get(ext, "application/octet-stream")
        boundary = "----ComfyClient" + uuid.uuid4().hex
        with open(path, "rb") as handle:
            file_bytes = handle.read()

        def field(name: str, value: str) -> bytes:
            return (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                f"{value}\r\n"
            ).encode("utf-8")

        file_head = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="image"; filename="{filename}"\r\n'
            f"Content-Type: {mime}\r\n\r\n"
        ).encode("utf-8")
        body = b"".join(
            [
                field("overwrite", "true"),
                field("type", "input"),
                file_head,
                file_bytes,
                f"\r\n--{boundary}--\r\n".encode("utf-8"),
            ]
        )
        req = urllib.request.Request(
            self.base + "/upload/image",
            data=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}", **self._auth()},
            method="POST",
        )
        ticket = _egress_ticket(self.base, None, body)
        _egress_refused(ticket)
        try:
            with self._urlopen(req, timeout=120) as response:
                _egress_done(ticket, True)
                payload = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            _egress_done(ticket, False, "http_error")
            raw = exc.read().decode("utf-8", errors="replace")
            text = original_error_text(raw) or f"上传参考图失败，HTTP {exc.code}"
            raise ComfyFailure(text, raw) from exc
        except urllib.error.URLError as exc:
            _egress_done(ticket, False, "connect_error")
            raise ComfyFailure(f"上传参考图失败：{exc.reason}") from exc
        name = payload.get("name")
        if not name:
            raise ComfyFailure("上传参考图后 ComfyUI 没有返回文件名。", payload)
        subfolder = payload.get("subfolder") or ""
        if subfolder:
            return subfolder.replace("\\", "/") + "/" + name
        return name

    def close(self) -> None:
        self._stop.set()
        ws = self._ws
        self._ws = None
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=3)
        self._thread = None

    def _track(self, prompt_id: str) -> None:
        with self._cond:
            self._tracked.add(prompt_id)
            buffered = self._inbox.pop(prompt_id, [])
            if buffered:
                self._events.setdefault(prompt_id, []).extend(buffered)
            self._cond.notify_all()

    def _ensure_listener(self) -> None:
        with self._start_lock:
            if self._thread is not None or self._ws_dead.is_set() or self._stop.is_set():
                return
            try:
                ws = self._open_ws()
            except Exception as exc:
                self._mark_ws_dead(f"WebSocket 连不上，改为轮询 /history：{exc}")
                return
            self._ws = ws
            self._thread = threading.Thread(target=self._listen, name="comfy-ws", daemon=True)
            self._thread.start()

    def _auth(self) -> dict:
        return {"Authorization": f"Bearer {self.token}"} if self.token else {}

    def _open_ws(self):
        if self._connect is not None:
            ws = self._connect(ws_url(self.base, self.client_id), self.client_id)
        else:
            from websocket import create_connection

            ws = create_connection(
                ws_url(self.base, self.client_id),
                timeout=10,
                header=[f"Origin: {self.base}"] + [f"{k}: {v}" for k, v in self._auth().items()],
            )
        if hasattr(ws, "settimeout"):
            ws.settimeout(1)
        return ws

    def _read_ws(self):
        recv_data = getattr(self._ws, "recv_data", None)
        if recv_data is None:
            return self._ws.recv()
        from websocket import ABNF

        opcode, data = recv_data()
        if opcode == ABNF.OPCODE_CLOSE:
            from websocket import WebSocketConnectionClosedException

            raise WebSocketConnectionClosedException("closed")
        if opcode == ABNF.OPCODE_BINARY or data is None:
            return None
        if isinstance(data, bytes):
            return data.decode("utf-8", "replace")
        if isinstance(data, str):
            return data
        return None

    def _listen(self) -> None:
        from websocket import WebSocketConnectionClosedException, WebSocketTimeoutException

        while not self._stop.is_set():
            try:
                raw = self._read_ws()
            except WebSocketTimeoutException:
                continue
            except WebSocketConnectionClosedException:
                if not self._stop.is_set():
                    self._mark_ws_dead("WebSocket 已断开，改为轮询 /history")
                return
            except Exception:
                if self._stop.is_set():
                    return
                self._mark_ws_dead("WebSocket 已断开，改为轮询 /history")
                return
            if not raw:
                continue
            for event in parse_ws_events(raw):
                self._accept(event)

    def _accept(self, event: dict) -> None:
        with self._cond:
            bound = bind_prompt_id(event, set(self._tracked))
            if bound is None:
                return
            prompt_id = bound.get("prompt_id")
            if not prompt_id:
                return
            if prompt_id in self._tracked:
                self._events.setdefault(prompt_id, []).append(bound)
            else:
                bucket = self._inbox.setdefault(prompt_id, [])
                if len(bucket) < 200:
                    bucket.append(bound)
            self._cond.notify_all()

    def _mark_ws_dead(self, message: str) -> None:
        with self._cond:
            self._ws_dead.set()
            first = not self._ws_dead_reported
            self._ws_dead_reported = True
            self._cond.notify_all()
        if first:
            print(message, file=sys.stderr, flush=True)

    def _raise_if_terminal_event(self, event: dict) -> None:
        kind = event.get("type")
        prompt_id = event.get("prompt_id")
        raw = event.get("raw")
        if kind == "execution_error":
            text = original_error_text(raw) or "ComfyUI 执行失败。"
            raise ComfyFailure(text, raw, prompt_id)
        if kind == "execution_interrupted":
            raise ComfyFailure("这次运行已中断，不会记为成功。", raw, prompt_id)

    def _raise_if_terminal_history(self, prompt_id: str, entry, cancelled: bool) -> None:
        state = job_state(entry)
        if state == "interrupted":
            raise ComfyFailure("这次运行已中断，不会记为成功。", entry.get("status"), prompt_id)
        if state == "error":
            text = original_error_text(entry) or "ComfyUI 执行失败。"
            raise ComfyFailure(text, entry.get("status"), prompt_id)
        if cancelled and state == "success":
            raise ComfyFailure("已取消的运行不能记为成功。", entry.get("status"), prompt_id)

    def _request_json(self, url: str, payload: dict | None = None, timeout: int = 120):
        data = None
        headers = self._auth()
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(
            url,
            data=data,
            headers=headers,
            method="POST" if payload is not None else "GET",
        )
        try:
            with self._urlopen(req, timeout=timeout) as response:
                body = response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                parsed = raw
            text = original_error_text(parsed) or f"ComfyUI HTTP {exc.code}"
            raise ComfyFailure(text, parsed) from exc
        except urllib.error.URLError as exc:
            raise ComfyFailure(f"连不上 ComfyUI：{url} ({exc.reason})") from exc
        if not body:
            return {}
        try:
            parsed = json.loads(body)
        except json.JSONDecodeError as exc:
            raise ComfyFailure(f"ComfyUI 返回的不是 JSON：{url}", body[:2000]) from exc
        return parsed


def listed_loras(info: dict) -> list[str]:
    """列出本机 LoRA 名。

    职责：先看 ``LoraLoader.lora_name``。没有时再看
    ``Lora Loader Stack (rgthree).lora_01``。规则与 ``listed_names`` 相同。
    参数：``info`` 是 object_info。
    返回值：规范化后的名字列表。
    副作用：无。
    """
    names = listed_names(info, "LoraLoader", "lora_name")
    if names:
        return names
    return listed_names(info, "Lora Loader Stack (rgthree)", "lora_01")


def listed_names(info: dict, class_type: str, field: str) -> list[str]:
    """从 /object_info 取出某个输入的文件名列表。格式是 [名字列表, 选项]。

    职责：模型名仍丢掉含 ``/`` 或 ``\\`` 的项。只有 ``LoraLoader`` 的 ``lora_name`` 保留
    Comfy 相对子目录，并把 ``\\`` 收成 ``/``。不扫磁盘，不收绝对路径。
    参数：``info`` 是 object_info；``class_type`` 与 ``field`` 是节点和输入名。
    返回值：按原顺序去重后的名字。列表不存在时为空。
    副作用：无。
    """
    names = _combo_names(info, class_type, field)
    if not names:
        return []
    if (class_type == "LoraLoader" and field == "lora_name") or (
        class_type == "Lora Loader Stack (rgthree)" and str(field).startswith("lora_")
    ):
        return _lora_listed_names(names)
    return [item for item in names if isinstance(item, str) and item and "/" not in item and "\\" not in item]


def _lora_listed_names(names) -> list[str]:
    """留下 LoRA 的相对子目录名。

    职责：``\\`` 收成 ``/``，与提交工作流时使用的名字一致。丢掉空串、``..``、
    绝对路径、盘符、开头或连续的分隔符、控制字符。
    参数：``names`` 是 object_info 里的名字列表。
    返回值：规范化后的名字，顺序不变，重复的只留第一次。
    副作用：无。
    """
    found = []
    seen = set()
    if not isinstance(names, list):
        return found
    for item in names:
        if not isinstance(item, str) or not item:
            continue
        name = item.replace("\\", "/")
        if not _relative_lora_name(name) or name in seen:
            continue
        seen.add(name)
        found.append(name)
    return found


def lora_workflow_name(info: dict, stored: str) -> str | None:
    """找出要写进工作流的 LoRA 原文字符串。

    职责：库和 ``listed_names`` 仍用 ``/``。提交时用 ``/object_info`` 里的原始项。
    优先与库存名（``\\`` 已收成 ``/``）完全相同的项，否则用第一条规范化后相等的原始项。
    参数：``info`` 是 object_info；``stored`` 是库或请求里的名字。
    返回值：Comfy 的原始字符串。找不到、或不是相对名时为 None。
    副作用：不扫磁盘，不改 ``info``。
    """
    if not isinstance(stored, str) or not stored:
        return None
    canonical = stored.replace("\\", "/")
    if not _relative_lora_name(canonical):
        return None
    exact = None
    folded = None
    pools = [_combo_names(info, "LoraLoader", "lora_name")]
    stack = info.get("Lora Loader Stack (rgthree)") if isinstance(info, dict) else None
    if isinstance(stack, dict):
        pools.append(_combo_names(info, "Lora Loader Stack (rgthree)", "lora_01"))
    for pool in pools:
        for item in pool:
            if not isinstance(item, str) or not item:
                continue
            if item.replace("\\", "/") != canonical:
                continue
            if item == canonical and exact is None:
                exact = item
            if folded is None:
                folded = item
        if exact or folded:
            return exact or folded
    return None


def _combo_names(info: dict, class_type: str, field: str) -> list:
    """取出 combo 的原始名字列表，不改写分隔符。

    职责：给 ``listed_names`` 和提交名查找共用同一次解析。
    参数：``info`` 是 object_info；``class_type`` 与 ``field`` 是节点和输入名。
    返回值：原始列表。没有时为空。
    副作用：无。
    """
    node = info.get(class_type) if isinstance(info, dict) else None
    if not isinstance(node, dict):
        return []
    required = node.get("input") if isinstance(node.get("input"), dict) else {}
    required = required.get("required") if isinstance(required.get("required"), dict) else {}
    spec = required.get(field)
    if isinstance(spec, list) and spec and isinstance(spec[0], list):
        return spec[0]
    return []


def _relative_lora_name(name: str) -> bool:
    """这个名字是不是 Comfy 模型目录下的相对路径。

    职责：允许 ``子目录/文件.safetensors``。调用前要把反斜杠换成正斜杠。
    参数：``name`` 是已经规范化的名字。
    返回值：可以放进列表时为 True。
    副作用：无。
    """
    if not name or name.startswith("/") or "//" in name:
        return False
    if len(name) >= 2 and name[0].isalpha() and name[1] == ":":
        return False
    for char in name:
        if ord(char) < 32 or ord(char) == 127:
            return False
    parts = name.split("/")
    if any(part in ("", ".", "..") or ":" in part for part in parts):
        return False
    return True


def upload(base: str, path: str) -> str:
    return ComfyClient(base).upload_image(path)


def lane_for(kind: str) -> str:
    return "video" if str(kind).startswith("video") else "image"


def run_isolated(lane: str, client: ComfyClient, workflow: dict, timeout: int, on_event=None, on_submitted=None) -> dict:
    """在图片或视频队列里提交并等待。视频队列同时只容纳一个任务。"""
    if lane not in {"image", "video"}:
        raise ComfyFailure("队列只分图片和视频。")
    LANES.acquire(lane)
    prompt_id = None
    started = time.monotonic()
    outcome = {"ok": False, "error_code": "comfy_failed"}
    try:
        prompt_id = client.submit(workflow)
        LANES.remember(lane, prompt_id)
        if on_submitted is not None:
            on_submitted(prompt_id)
        try:
            result = client.wait(prompt_id, timeout, on_event=on_event)
            outcome = {"ok": True}
            return result
        except ComfyFailure as exc:
            if "等待超时" in (exc.message or ""):
                outcome = {"ok": False, "error_code": "timeout"}
            if lane == "video" and prompt_id and "等待超时" in (exc.message or ""):
                client.cancel(prompt_id, interrupt=client.running(prompt_id))
            raise
    finally:
        _note(
            "comfyui.run",
            lane=lane,
            prompt_id=prompt_id,
            ms=int((time.monotonic() - started) * 1000),
            **outcome,
        )
        if prompt_id is not None:
            LANES.forget(lane, prompt_id)
        LANES.release(lane)


def run(
    base: str,
    template: dict,
    workflow: dict,
    fields: dict,
    timeout: int,
    output_dir: str,
    on_event=None,
    kind: str = "image",
    preview: bool = False,
) -> list[str]:
    import comfy_poc

    return comfy_poc.execute_workflow(
        base,
        template,
        workflow,
        fields,
        timeout,
        output_dir,
        on_event=on_event,
        kind=kind,
        preview=preview,
    )


def _check_fail(message: str) -> None:
    raise ComfyFailure(message)


def _check_routing() -> None:
    progress_a = parse_ws_message(json.dumps({
        "type": "progress",
        "data": {"value": 1, "max": 20, "prompt_id": "prompt-a", "node": "5"},
    }))
    progress_b = parse_ws_message(json.dumps({
        "type": "progress",
        "data": {"value": 9, "max": 4, "prompt_id": "prompt-b", "node": "12"},
    }))
    executed = parse_ws_message(json.dumps({
        "type": "executed",
        "data": {"node": "7", "prompt_id": "prompt-a"},
    }))
    anonymous = parse_ws_message(json.dumps({
        "type": "progress",
        "data": {"value": 3, "max": 10, "node": "5"},
    }))
    if not progress_a or progress_a["prompt_id"] != "prompt-a":
        _check_fail("进度事件没有留下 prompt_id。")
    if progress_a.get("value") != 1 or progress_a.get("max") != 20 or progress_a.get("percent") != 5:
        _check_fail(f"进度事件的步数不对：{progress_a}")
    if not executed or executed["type"] != "executed" or executed["prompt_id"] != "prompt-a":
        _check_fail("executed 事件没有按 prompt_id 解析。")
    if bind_prompt_id(anonymous, {"prompt-a", "prompt-b"}) is not None:
        _check_fail("两个任务同时在跟踪时，没有 prompt_id 的事件被认领了。")
    claimed = bind_prompt_id(anonymous, {"prompt-a"})
    if not claimed or claimed["prompt_id"] != "prompt-a":
        _check_fail("只有一个任务时，没有 prompt_id 的进度应该归到它。")
    if bind_prompt_id(progress_b, {"prompt-a"})["prompt_id"] != "prompt-b":
        _check_fail("别的 prompt_id 被并进了当前任务。")
    state = parse_ws_events(json.dumps({
        "type": "progress_state",
        "data": {"prompt_id": "prompt-a", "nodes": {"5": {"value": 1, "max": 20}}},
    }))
    if len(state) != 1 or state[0]["type"] != "progress" or state[0]["percent"] != 5 or state[0]["prompt_id"] != "prompt-a":
        _check_fail(f"progress_state 没有变成进度事件：{state}")
    finished = parse_ws_events(json.dumps({
        "type": "progress_state",
        "data": {"prompt_id": "prompt-a", "nodes": {"4": {"value": 1, "max": 1, "state": "finished"}}},
    }))
    if finished:
        _check_fail("已经结束的节点还在重复进度。")


class _FakeResponse:
    def __init__(self, data: bytes):
        self._data = data

    def read(self) -> bytes:
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class _FakeSocket:
    def __init__(self, messages=None, close_on_recv: bool = False):
        self.messages = list(messages or [])
        self.close_on_recv = close_on_recv
        self.timeout = 1
        self.closed = False

    def settimeout(self, value) -> None:
        self.timeout = value

    def recv(self):
        from websocket import WebSocketConnectionClosedException, WebSocketTimeoutException

        if self.close_on_recv or self.closed:
            raise WebSocketConnectionClosedException("closed")
        if self.messages:
            return self.messages.pop(0)
        time.sleep(0.01)
        raise WebSocketTimeoutException("timed out")

    def close(self) -> None:
        self.closed = True


def _http_error(payload: dict):
    import email.message
    import io

    raw = json.dumps(payload).encode("utf-8")
    return urllib.error.HTTPError(
        "http://127.0.0.1:8188/prompt",
        400,
        "Bad Request",
        email.message.Message(),
        io.BytesIO(raw),
    )


def _check_error_text() -> None:
    payload = {
        "error": {
            "type": "prompt_outputs_failed_validation",
            "message": "Prompt outputs failed validation",
            "details": "ckpt_name: 'missing-model-for-client-check.safetensors' not in list",
        },
        "node_errors": {
            "1": {
                "errors": [{
                    "message": "Value not in list",
                    "details": "ckpt_name: 'missing-model-for-client-check.safetensors' not in list",
                }],
                "class_type": "CheckpointLoaderSimple",
            }
        },
    }
    calls = {"prompt": 0}

    def urlopen(req, timeout=120):
        if req.get_method() == "POST" and req.full_url.endswith("/prompt"):
            calls["prompt"] += 1
            raise _http_error(payload)
        raise ComfyFailure(f"校验不该访问 {req.full_url}")

    client = ComfyClient("http://127.0.0.1:8188", urlopen=urlopen, connect=lambda *_args: _FakeSocket())
    try:
        try:
            client.submit({"1": {"class_type": "CheckpointLoaderSimple", "inputs": {}}})
        except ComfyFailure as exc:
            if "missing-model-for-client-check.safetensors" not in exc.message:
                _check_fail(f"错误没有保留模型名原文：{exc.message}")
            if "Prompt outputs failed validation" not in exc.message:
                _check_fail(f"错误没有保留 ComfyUI 原文：{exc.message}")
            if not isinstance(exc.payload, dict) or exc.payload.get("error", {}).get("message") != "Prompt outputs failed validation":
                _check_fail("错误载荷里的 ComfyUI 原文被改写了。")
            if calls["prompt"] != 1:
                _check_fail("拒绝提交时没有把原文错误留在这一次 POST 上。")
        else:
            _check_fail("缺模型时提交被当成了成功。")
    finally:
        client.close()


def _check_submit_and_cancel() -> None:
    state = {
        "phase": "running",
        "ids": [],
        "calls": [],
    }
    sockets = []

    def connect(_url, _client_id):
        socket = _FakeSocket()
        sockets.append(socket)
        return socket

    def urlopen(req, timeout=120):
        method = req.get_method()
        url = req.full_url
        body = {}
        if req.data:
            body = json.loads(req.data.decode("utf-8"))
        if method == "POST" and url.endswith("/prompt"):
            prompt_id = f"00000000-0000-0000-0000-{len(state['ids']) + 1:012d}"
            state["ids"].append(prompt_id)
            state["calls"].append(("prompt", prompt_id))
            return _FakeResponse(json.dumps({
                "prompt_id": prompt_id,
                "number": len(state["ids"]),
                "node_errors": {},
            }).encode("utf-8"))
        if method == "GET" and "/history/" in url:
            prompt_id = url.rstrip("/").rsplit("/", 1)[-1]
            state["calls"].append(("history", prompt_id))
            if state["phase"] == "interrupted" and prompt_id == state["ids"][0]:
                entry = {
                    "status": {
                        "status_str": "error",
                        "completed": False,
                        "messages": [["execution_interrupted", {"prompt_id": prompt_id}]],
                    },
                    "outputs": {},
                }
                return _FakeResponse(json.dumps({prompt_id: entry}).encode("utf-8"))
            if state["phase"] == "success" and prompt_id == state["ids"][0]:
                entry = {
                    "status": {"status_str": "success", "completed": True, "messages": [["execution_success", {}]]},
                    "outputs": {"7": {"images": [{"filename": "poc.png", "subfolder": "", "type": "output"}]}},
                }
                return _FakeResponse(json.dumps({prompt_id: entry}).encode("utf-8"))
            return _FakeResponse(b"{}")
        if method == "GET" and url.endswith("/queue"):
            if state["phase"] == "running" and state["ids"]:
                running = [[0, state["ids"][0]]]
            else:
                running = []
            return _FakeResponse(json.dumps({"queue_running": running, "queue_pending": []}).encode("utf-8"))
        if method == "POST" and url.endswith("/queue"):
            state["calls"].append(("delete", body.get("delete")))
            return _FakeResponse(b"")
        if method == "POST" and url.endswith("/interrupt"):
            state["calls"].append(("interrupt", body.get("prompt_id")))
            state["phase"] = "interrupted"
            return _FakeResponse(b"")
        raise ComfyFailure(f"校验不该访问 {method} {url}")

    client = ComfyClient("http://127.0.0.1:8188", urlopen=urlopen, connect=connect)
    try:
        started = time.monotonic()
        first = client.submit({"1": {"class_type": "SaveImage", "inputs": {}}})
        second = client.submit({"2": {"class_type": "SaveImage", "inputs": {}}})
        elapsed = time.monotonic() - started
        if elapsed > 2:
            _check_fail(f"提交没有立即返回，用了 {elapsed:.2f} 秒。")
        if state["phase"] != "running":
            _check_fail("提交返回时任务已经不在运行。")
        if not client.queued(first):
            _check_fail("提交返回时任务已经不在队列里。")
        if client.history(first) is not None:
            _check_fail("提交返回时历史里已经有结果。")
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and not sockets:
            time.sleep(0.01)
        if not sockets:
            _check_fail("提交前没有连上 WebSocket。")
        sockets[0].messages.append(json.dumps({
            "type": "progress",
            "data": {"value": 1, "max": 20, "prompt_id": first, "node": "5"},
        }))
        sockets[0].messages.append(json.dumps({
            "type": "progress",
            "data": {"value": 4, "max": 4, "prompt_id": second, "node": "12"},
        }))
        sockets[0].messages.append(json.dumps({
            "type": "progress",
            "data": {"value": 2, "max": 20, "prompt_id": first, "node": "5"},
        }))
        sockets[0].messages.append(json.dumps({
            "type": "executed",
            "data": {"node": "7", "prompt_id": first},
        }))
        seen = []
        limit = time.monotonic() + 2
        while time.monotonic() < limit:
            seen = client.events(first)
            other = client.events(second)
            if len(seen) >= 3 and len(other) >= 1:
                break
            time.sleep(0.02)
        else:
            _check_fail(f"没有在过程中收到进度：{len(client.events(first))} / {len(client.events(second))}")
        values = [item.get("value") for item in client.events(first) if item.get("type") == "progress"]
        other_values = [item.get("value") for item in client.events(second) if item.get("type") == "progress"]
        if values != [1, 2] or other_values != [4]:
            _check_fail(f"进度串到了别的 prompt_id：{values} / {other_values}")
        if any(item.get("prompt_id") != first for item in client.events(first)):
            _check_fail("事件桶里出现了别的 prompt_id。")
        client.cancel(first)
        if ("interrupt", first) not in state["calls"]:
            _check_fail(f"取消没有把 interrupt 发到这个 prompt_id：{state['calls']}")
        try:
            client.wait(first, timeout=3)
        except ComfyFailure as exc:
            if exc.prompt_id != first:
                _check_fail("取消错误没有带上这次的 prompt_id。")
            if "成功" not in exc.message and "中断" not in exc.message and "取消" not in exc.message:
                _check_fail(f"取消后的错误不像一次失败：{exc.message}")
            if job_state(client.history(first)) == "success":
                _check_fail("取消后的运行被记成了成功。")
        else:
            _check_fail("取消后的等待返回了结果。")
    finally:
        client.close()


def _check_history_fallback() -> None:
    state = {"phase": "running", "prompt_id": None}

    def connect(_url, _client_id):
        return _FakeSocket(close_on_recv=True)

    def urlopen(req, timeout=120):
        method = req.get_method()
        url = req.full_url
        if method == "POST" and url.endswith("/prompt"):
            state["prompt_id"] = "00000000-0000-0000-0000-000000000099"
            return _FakeResponse(json.dumps({
                "prompt_id": state["prompt_id"],
                "number": 1,
                "node_errors": {},
            }).encode("utf-8"))
        if method == "GET" and "/history/" in url:
            prompt_id = state["prompt_id"]
            if state["phase"] != "success":
                return _FakeResponse(b"{}")
            entry = {
                "status": {
                    "status_str": "error",
                    "completed": False,
                    "messages": [[
                        "execution_error",
                        {"prompt_id": prompt_id, "exception_message": "Node 'MissingNodeForIssue4' not found."},
                    ]],
                },
                "outputs": {},
            }
            return _FakeResponse(json.dumps({prompt_id: entry}).encode("utf-8"))
        if method == "GET" and url.endswith("/queue"):
            return _FakeResponse(b'{"queue_running":[],"queue_pending":[]}')
        raise ComfyFailure(f"校验不该访问 {method} {url}")

    client = ComfyClient("http://127.0.0.1:8188", urlopen=urlopen, connect=connect)
    try:
        prompt_id = client.submit({"1": {"class_type": "MissingNodeForIssue4", "inputs": {}}})
        limit = time.monotonic() + 2
        while time.monotonic() < limit and not client._ws_dead.is_set():
            time.sleep(0.02)
        if not client._ws_dead.is_set():
            _check_fail("WebSocket 断开后没有改去查历史。")
        state["phase"] = "success"
        try:
            client.wait(prompt_id, timeout=3)
        except ComfyFailure as exc:
            if "MissingNodeForIssue4" not in exc.message:
                _check_fail(f"断线后的历史错误没有保留原文：{exc.message}")
        else:
            _check_fail("历史里的失败被当成了成功。")
    finally:
        client.close()


def _check_history_success_after_disconnect() -> None:
    state = {"ready": False}

    def connect(_url, _client_id):
        return _FakeSocket(close_on_recv=True)

    def urlopen(req, timeout=120):
        method = req.get_method()
        url = req.full_url
        if method == "POST" and url.endswith("/prompt"):
            return _FakeResponse(json.dumps({
                "prompt_id": "00000000-0000-0000-0000-000000000077",
                "number": 1,
                "node_errors": {},
            }).encode("utf-8"))
        if method == "GET" and "/history/" in url:
            if not state["ready"]:
                return _FakeResponse(b"{}")
            prompt_id = "00000000-0000-0000-0000-000000000077"
            entry = {
                "status": {"status_str": "success", "completed": True, "messages": [["execution_success", {}]]},
                "outputs": {"7": {"images": [{"filename": "poc.png", "subfolder": "", "type": "output"}]}},
            }
            return _FakeResponse(json.dumps({prompt_id: entry}).encode("utf-8"))
        if method == "GET" and url.endswith("/queue"):
            return _FakeResponse(b'{"queue_running":[],"queue_pending":[]}')
        raise ComfyFailure(f"校验不该访问 {method} {url}")

    client = ComfyClient("http://127.0.0.1:8188", urlopen=urlopen, connect=connect)
    try:
        prompt_id = client.submit({"7": {"class_type": "SaveImage", "inputs": {}}})
        limit = time.monotonic() + 2
        while time.monotonic() < limit and not client._ws_dead.is_set():
            time.sleep(0.02)
        if not client._ws_dead.is_set():
            _check_fail("成功路径里 WebSocket 断开后没有改去查历史。")
        state["ready"] = True
        entry = client.wait(prompt_id, timeout=3)
        if job_state(entry) != "success":
            _check_fail("断线后的成功历史没有被认出来。")
        names = [item.get("filename") for item in output_files(entry)]
        if names != ["poc.png"]:
            _check_fail(f"断线后没有从历史里拿到文件：{names}")
    finally:
        client.close()


def _success_entry() -> dict:
    return {
        "status": {"status_str": "success", "completed": True, "messages": [["execution_success", {}]]},
        "outputs": {"7": {"images": [{"filename": "poc.png", "subfolder": "", "type": "output"}]}},
    }


def _check_lanes() -> None:
    state = {
        "lock": threading.Lock(),
        "ids": [],
        "interrupts": [],
        "running": set(),
        "pending": [],
        "ready": {},
    }
    graph = {"1": {"class_type": "SaveImage", "inputs": {}}}

    def connect(_url, _client_id):
        return _FakeSocket()

    def urlopen(req, timeout=120):
        method = req.get_method()
        url = req.full_url
        body = {}
        if req.data:
            body = json.loads(req.data.decode("utf-8"))
        with state["lock"]:
            if method == "POST" and url.endswith("/prompt"):
                prompt_id = f"00000000-0000-0000-0000-{len(state['ids']) + 1:012d}"
                state["ids"].append(prompt_id)
                if state["running"]:
                    state["pending"].append(prompt_id)
                else:
                    state["running"].add(prompt_id)
                payload = {"prompt_id": prompt_id, "number": len(state["ids"]), "node_errors": {}}
                return _FakeResponse(json.dumps(payload).encode("utf-8"))
            if method == "GET" and "/history/" in url:
                prompt_id = urllib.parse.unquote(url.rstrip("/").rsplit("/", 1)[-1])
                entry = state["ready"].get(prompt_id)
                if entry is None:
                    return _FakeResponse(b"{}")
                return _FakeResponse(json.dumps({prompt_id: entry}).encode("utf-8"))
            if method == "GET" and url.endswith("/queue"):
                running = [[0, item] for item in state["running"]]
                pending = [[0, item] for item in state["pending"]]
                return _FakeResponse(json.dumps({"queue_running": running, "queue_pending": pending}).encode("utf-8"))
            if method == "POST" and url.endswith("/queue"):
                for item in body.get("delete") or []:
                    state["running"].discard(item)
                    if item in state["pending"]:
                        state["pending"].remove(item)
                return _FakeResponse(b"{}")
            if method == "POST" and url.endswith("/interrupt"):
                prompt_id = body.get("prompt_id")
                state["interrupts"].append(prompt_id)
                state["running"].discard(prompt_id)
                state["ready"][prompt_id] = {
                    "status": {
                        "status_str": "error",
                        "completed": False,
                        "messages": [["execution_interrupted", {"prompt_id": prompt_id}]],
                    },
                    "outputs": {},
                }
                return _FakeResponse(b"{}")
        raise ComfyFailure(f"校验不该访问 {method} {url}")

    def new_client() -> ComfyClient:
        return ComfyClient("http://127.0.0.1:8188", urlopen=urlopen, connect=connect)

    def wait_ids(count: int, limit: float = 2) -> None:
        deadline = time.monotonic() + limit
        while time.monotonic() < deadline and len(state["ids"]) < count:
            time.sleep(0.02)
        if len(state["ids"]) < count:
            _check_fail(f"队列里只有 {len(state['ids'])} 次提交，期望至少 {count}。")

    def mark_ready(prompt_id: str) -> None:
        with state["lock"]:
            state["ready"][prompt_id] = _success_entry()

    image_box: dict = {}
    video_box: dict = {}

    def run_image() -> None:
        current = new_client()
        try:
            image_box["entry"] = run_isolated("image", current, graph, 5)
        except ComfyFailure as exc:
            image_box["error"] = exc
        finally:
            current.close()

    def run_video() -> None:
        current = new_client()
        try:
            video_box["entry"] = run_isolated("video", current, graph, 5)
        except ComfyFailure as exc:
            video_box["error"] = exc
        finally:
            current.close()

    image_thread = threading.Thread(target=run_image)
    image_thread.start()
    wait_ids(1)
    image_id = state["ids"][0]
    video_thread = threading.Thread(target=run_video)
    video_thread.start()
    wait_ids(2)
    if state["interrupts"]:
        _check_fail(f"提交视频时取消了正在跑的图片：{state['interrupts']}")
    mark_ready(image_id)
    image_thread.join(timeout=6)
    if image_thread.is_alive() or image_box.get("error") or job_state(image_box.get("entry")) != "success":
        _check_fail(f"图片没有在视频提交后完成：{image_box}")
    if image_id in state["interrupts"]:
        _check_fail("完成的图片被视频取消了。")
    mark_ready(state["ids"][1])
    video_thread.join(timeout=6)
    if video_thread.is_alive() or video_box.get("error"):
        _check_fail(f"图片完成后视频没有结束：{video_box}")

    with state["lock"]:
        state["ids"].clear()
        state["interrupts"].clear()
        state["running"].clear()
        state["pending"].clear()
        state["ready"].clear()
    timed: dict = {}

    def run_timeout() -> None:
        current = new_client()
        try:
            run_isolated("video", current, graph, 1)
        except ComfyFailure as exc:
            timed["error"] = exc
        finally:
            current.close()

    timeout_thread = threading.Thread(target=run_timeout)
    timeout_thread.start()
    wait_ids(1)
    video_id = state["ids"][0]
    timeout_thread.join(timeout=4)
    if timeout_thread.is_alive():
        _check_fail("视频超时没有返回。")
    err = timed.get("error")
    if err is None or "等待超时" not in err.message:
        _check_fail(f"视频超时没有按超时失败：{getattr(err, 'message', err)}")
    if state["interrupts"] != [video_id]:
        _check_fail(f"视频超时没有只结束这一次视频：{state['interrupts']}")

    image_after: dict = {}

    def run_after() -> None:
        current = new_client()
        try:
            image_after["entry"] = run_isolated("image", current, graph, 5)
        except ComfyFailure as exc:
            image_after["error"] = exc
        finally:
            current.close()

    def mark_fresh(known: set[str]) -> None:
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            fresh = [item for item in list(state["ids"]) if item not in known]
            if fresh:
                mark_ready(fresh[0])
                return
            time.sleep(0.02)

    known = set(state["ids"])
    marker = threading.Thread(target=mark_fresh, args=(known,))
    after = threading.Thread(target=run_after)
    marker.start()
    after.start()
    after.join(timeout=6)
    marker.join(timeout=1)
    if after.is_alive() or image_after.get("error") or job_state(image_after.get("entry")) != "success":
        _check_fail(f"视频超时后图片没有开始：{image_after}")
    if len(state["ids"]) < 2:
        _check_fail("视频超时后没有新的图片提交。")

    with state["lock"]:
        state["ids"].clear()
        state["interrupts"].clear()
        state["running"].clear()
        state["pending"].clear()
        state["ready"].clear()
    first: dict = {}
    second: dict = {}
    middle: dict = {}

    def run_held(box: dict) -> None:
        current = new_client()
        try:
            box["entry"] = run_isolated("video", current, graph, 5)
        except ComfyFailure as exc:
            box["error"] = exc
        finally:
            current.close()

    def run_middle() -> None:
        current = new_client()
        try:
            middle["entry"] = run_isolated("image", current, graph, 5)
        except ComfyFailure as exc:
            middle["error"] = exc
        finally:
            current.close()

    first_thread = threading.Thread(target=run_held, args=(first,))
    first_thread.start()
    wait_ids(1)
    second_thread = threading.Thread(target=run_held, args=(second,))
    second_thread.start()
    time.sleep(0.3)
    if len(state["ids"]) != 1:
        _check_fail(f"第二条视频没有等第一条结束：{state['ids']}")
    known = set(state["ids"])
    marker = threading.Thread(target=mark_fresh, args=(known,))
    middle_thread = threading.Thread(target=run_middle)
    marker.start()
    middle_thread.start()
    middle_thread.join(timeout=6)
    if middle_thread.is_alive() or middle.get("error") or job_state(middle.get("entry")) != "success":
        _check_fail(f"视频占用时图片队列被拖住了：{middle}")
    if len(state["ids"]) != 2:
        _check_fail(f"视频占用时图片没有提交：{state['ids']}")
    mark_ready(state["ids"][0])
    wait_ids(3, limit=4)
    mark_ready(state["ids"][2])
    first_thread.join(timeout=6)
    second_thread.join(timeout=6)
    marker.join(timeout=1)
    if first_thread.is_alive() or second_thread.is_alive() or first.get("error") or second.get("error"):
        _check_fail(f"视频队列没有按一次一个走完：{first.get('error')} {second.get('error')}")
    if state["interrupts"]:
        _check_fail(f"分开排队时不该取消别的任务：{state['interrupts']}")


def self_check() -> None:
    _check_routing()
    _check_error_text()
    _check_submit_and_cancel()
    _check_history_fallback()
    _check_history_success_after_disconnect()
    _check_lanes()
    print("client_check ok")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="ComfyUI 客户端。check 不连接本机 ComfyUI。")
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("check", help="校验提交、进度隔离、断线回退和取消。不连接 ComfyUI。")
    args = parser.parse_args(argv)
    try:
        if args.command == "check":
            self_check()
    except ComfyFailure as exc:
        print(exc.message, file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
