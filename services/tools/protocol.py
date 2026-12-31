"""本机跨工具协议。形状由已安装包声明，传输只在宿主进程内。

职责：提供方经 ``library.protocol_ops`` 提供四项能力。调用方经 ``protocol.calls`` 调用。
合并后的 ``scene_video`` 可以自己提供这些能力（``protocol.provider`` 等于自己的名字）。
``tela_video`` 经 ``library.protocol_ops`` 提供三个生成调用。场景视频经授权记录里的 ``handoff_calls`` 交给宿主，
由宿主在本进程转给 tela，沙箱之间不直接调用。
运行时白名单只读授权记录。``get_referable_image`` 的 ``host_resolution`` 只给宿主定位 PNG。
交给调用方沙箱之前去掉 ``host_resolution``、文案正文、像素、data URL 和 blob 键。
参数：无。本模块没有进程入口。
返回值：无。
副作用：可能读提供方数据目录里的 ``library.json`` 和 blob，并写回已授权的文案段。不打开网络。
"""

from __future__ import annotations

import base64
import copy
import hashlib
import importlib.util
import json
import os
import re
import threading
import time
import uuid

from services.tools import director, output_grant
from services.tools.video_host import VideoError, ink, known_rating

PROVIDER_OPS = (
    "list_referable_images",
    "get_referable_image",
    "list_video_copy_scenes",
    "get_scene_video_copy",
)
HOST_OPS = (
    "run_director_pack",
    "write_video_output",
    "set_scene_video_copy",
    "create_video_task",
    "get_video_task",
    "update_video_task",
    "list_video_tasks",
    "enqueue_video_task",
    "enqueue_video_task_batch",
    "execute_video_task",
    "execute_video_task_batch",
    "get_video_task_prefs",
)
# 已授权的预览、文案和任务包不再逐次确认。真正提交到本机 Comfy、选目录和跑参考包仍要确认。
CONFIRM_OPS = frozenset({
    "run_director_pack",
    "write_video_output",
    "execute_video_task",
    "execute_video_task_batch",
})
RESOURCE_KINDS = (
    "referable_image_preview",
    "scene_video_copy_text",
    "scene_video_copy_write",
    "video_task_pack",
    "tela_video_task",
    "tela_video_result",
)
TELA_OPS = (
    "create_tela_video_task",
    "get_tela_video_task",
    "get_tela_video_result",
)
TASK_OPS = frozenset({
    "create_video_task",
    "get_video_task",
    "update_video_task",
    "list_video_tasks",
    "enqueue_video_task",
    "enqueue_video_task_batch",
    "execute_video_task",
    "execute_video_task_batch",
    "get_video_task_prefs",
})
IMPLEMENTED = frozenset(PROVIDER_OPS + HOST_OPS)
VIDEO_COPY_SECTIONS = (
    "subject_definitions",
    "summary",
    "retention_analysis",
    "detailed_description",
    "overall_soundscape",
    "non_diegetic_music",
)
LIBRARY_SCHEMA = "keyframe_manager.library/1"
IMAGE_RATING = "general"
_VERSION_ID = re.compile(r"^ver_[0-9a-f]{32}$")
_LOCAL_REF_ID = re.compile(r"^ri_[0-9a-f]{32}$")
_SCENE_ID = re.compile(r"^sc_[0-9a-f]{32}$")
_SCRIPT_ID = re.compile(r"^sp_[0-9a-f]{32}$")
_SEGMENT_ID = re.compile(r"^(?:vs|sg|sc)_[0-9a-f]{32}$")
_BLOB = re.compile(r"^blobs/[0-9a-f]{64}\.png$")
_GRANT = re.compile(r"^od_[0-9a-f]{32}$")
_PICTURE_UNSAFE = re.compile(r"[\x00-\x1f/\\:]")

_OP_TEXT = {
    "list_referable_images": "列出可引用的关键帧图。含 Picture 名称，没有像素。",
    "get_referable_image": "按句柄让宿主读取关键帧图。调用方看不到像素。",
    "list_video_copy_scenes": "按段列出有正文的视频文案。没有正文。",
    "get_scene_video_copy": "按段句柄读取视频文案。沙箱只看句柄、分级和是否有字。",
    "run_director_pack": "在宿主队列里核对 Director 参考包。字段未验证时不写入。",
    "write_video_output": "把成片写入已授权的输出目录。",
    "set_scene_video_copy": "把段写回关键帧场景。正文仍归关键帧库。",
    "create_video_task": "新建宿主持有的出视频任务。",
    "get_video_task": "读取一个出视频任务。",
    "update_video_task": "更新一个出视频任务的意图。",
    "list_video_tasks": "列出这个工具的出视频任务。",
    "enqueue_video_task": "把一个任务标成排队。不提交 Comfy。",
    "enqueue_video_task_batch": "把一批任务标成排队。不提交 Comfy。",
    "execute_video_task": "把一个已排队的任务提交到本机 Comfy。",
    "execute_video_task_batch": "把当前所有已排队的任务提交到本机 Comfy。",
    "get_video_task_prefs": "读取上次选过的输出目录和 API 图。只有句柄和显示名。",
    "create_tela_video_task": "请宿主为 tela 记下或启动一次视频任务。沙箱不运行 tela。",
    "get_tela_video_task": "读取一条 tela 视频任务的状态。没有路径和像素。",
    "get_tela_video_result": "读取一条 tela 视频任务的分级、失败原因，以及成品能否预览。",
}
_QUANT_KEYS = frozenset({"quant", "quantization", "quant_mode"})

# 宿主已经读到的像素和文案。不进入交给沙箱的结果。
_pixels: dict[tuple[str, str], bytes] = {}
_pixel_meta: dict[tuple[str, str], tuple[str, int, int]] = {}
_copies: dict[tuple[str, str], str] = {}
# 解析后的 library.json。键是真实路径，值含 mtime、大小、revision 和库对象。
_library_cache: dict[str, dict] = {}
# 已校验的 blob 字节。键是 (数据目录, sha256)。
_blob_cache: dict[tuple[str, str], dict] = {}
# 缩略图 data URL。键是 blob sha256；宿主现做的小图用 ``gen:`` 加全图 sha256。
_thumb_urls: dict[str, dict] = {}
_cache_lock = threading.Lock()
_timing_local = threading.local()
_png_thumb_mod = None
_THUMB_MAX_BYTES = 32 * 1024
_TIMING_KEYS = (
    "library_load_ms", "library_cache_hit", "library_loads", "library_cache_hits",
    "blob_read_ms", "blob_hash_ms", "blob_bytes", "blob_cache_hits",
    "thumb_ms", "thumb_cache_hits", "base64_ms", "sandbox_ms", "sandbox_calls",
    "response_bytes", "preview_count",
)

_STRIP_KEYS = frozenset({
    "host_resolution", "blob", "sha256", "data_url", "pixels", "png", "png_base64",
    "base64", "image_bytes", "blob_bytes", "path", "output_dir", "directory",
    "prompt", "video_copy", "simple_prompt", "copy", "text", "body", "sections",
    *VIDEO_COPY_SECTIONS,
})


def begin_timing() -> None:
    """开始记这一次面板库调用的分段耗时。

    职责：只累计毫秒、字节数和是否命中缓存。不记路径、像素和文案。
    参数：无。
    返回值：无。
    副作用：重置当前线程的计时。
    """
    _timing_local.data = {
        "library_load_ms": 0.0,
        "library_cache_hit": False,
        "library_loads": 0,
        "library_cache_hits": 0,
        "blob_read_ms": 0.0,
        "blob_hash_ms": 0.0,
        "blob_bytes": 0,
        "blob_cache_hits": 0,
        "thumb_ms": 0.0,
        "thumb_cache_hits": 0,
        "base64_ms": 0.0,
        "sandbox_ms": 0.0,
        "sandbox_calls": 0,
        "response_bytes": 0,
        "preview_count": 0,
    }


def note_sandbox_ms(elapsed_ms: float, *, sandboxed: bool) -> None:
    """记下一次 library() 的沙箱或内置调用耗时。

    职责：把进程启动算进 ``sandbox_ms``。内置工具 ``sandbox_calls`` 仍加一，便于对照。
    参数：``elapsed_ms`` 是这次调用的毫秒；``sandboxed`` 为真表示起了子进程。
    返回值：无。
    副作用：写入当前线程计时。
    """
    data = getattr(_timing_local, "data", None)
    if not isinstance(data, dict):
        return
    data["sandbox_ms"] = float(data.get("sandbox_ms") or 0) + max(0.0, float(elapsed_ms))
    data["sandbox_calls"] = int(data.get("sandbox_calls") or 0) + 1
    data["sandboxed"] = bool(sandboxed)


def finish_timing(*, response_bytes: int = 0) -> dict:
    """结束这一次计时并留下可检查的副本。

    职责：补上响应字节数。字段里没有路径、像素和文案。
    参数：``response_bytes`` 是准备返回的 JSON 字节数。
    返回值：计时 dict。没有开始过则为空 dict。
    副作用：写入 ``_timing_local.last``。遥测已配置时记一条 ``protocol.library``。
    """
    data = getattr(_timing_local, "data", None)
    if not isinstance(data, dict):
        return {}
    data["response_bytes"] = int(response_bytes or 0)
    snapshot = {key: data.get(key) for key in _TIMING_KEYS}
    if "sandboxed" in data:
        snapshot["sandboxed"] = data.get("sandboxed") is True
    _timing_local.last = snapshot
    _timing_local.data = None
    try:
        from services import telemetry

        telemetry.record(
            "protocol.library",
            trace_id=telemetry.current() or "host-library",
            **{key: snapshot[key] for key in snapshot if snapshot[key] is not None},
        )
    except Exception:
        pass
    if os.environ.get("MAS_HOST_TIMING") == "1":
        print("protocol.library " + json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")), file=__import__("sys").stderr)
    return dict(snapshot)


def last_timing() -> dict:
    """最近一次结束的分段耗时。

    职责：给检查和对照测量用。
    参数：无。
    返回值：计时 dict 的副本。
    副作用：无。
    """
    last = getattr(_timing_local, "last", None)
    return dict(last) if isinstance(last, dict) else {}


def _note_add(key: str, amount: float) -> None:
    data = getattr(_timing_local, "data", None)
    if isinstance(data, dict) and key in data:
        data[key] = (data.get(key) or 0) + amount


def _note_set(key: str, value) -> None:
    data = getattr(_timing_local, "data", None)
    if isinstance(data, dict):
        data[key] = value


def host_pixels(provider: str, handle: str) -> bytes | None:
    """宿主侧已经解析的图。

    职责：供以后注入参考图。不交给沙箱。库或 blob 已变时丢掉旧字节。
    参数：``provider`` 是提供方工具名；``handle`` 是版本句柄。
    返回值：PNG 字节。还没读或已经过期时为 None。
    副作用：过期时清掉这一条缓存。
    """
    key = (provider, handle)
    raw = _pixels.get(key)
    if not isinstance(raw, bytes):
        return None
    meta = _pixel_meta.get(key)
    if not isinstance(meta, tuple) or len(meta) != 3:
        return raw
    digest, mtime_ns, size = meta
    try:
        from services.tools import sandbox

        root = sandbox.pack_data_dir(provider)
        if not root:
            return raw
        path = os.path.join(root, "blobs", digest + ".png")
        if not os.path.isfile(path):
            _pixels.pop(key, None)
            _pixel_meta.pop(key, None)
            if provider != "keyframe_manager":
                return host_pixels("keyframe_manager", handle)
            return None
        stat = os.stat(path)
        if stat.st_mtime_ns != mtime_ns or stat.st_size != size:
            _pixels.pop(key, None)
            _pixel_meta.pop(key, None)
            return None
    except OSError:
        _pixels.pop(key, None)
        _pixel_meta.pop(key, None)
        if provider != "keyframe_manager":
            return host_pixels("keyframe_manager", handle)
        return None
    return raw


def host_segment_text(provider: str, handle: str) -> str | None:
    """宿主已经读到的一整段视频文案。

    职责：留给以后整段注入。不交给沙箱，也不在这里按六节拆开。
    参数：``provider`` 是提供方工具名；``handle`` 是段句柄。
    返回值：整段文字。还没读时为 None。
    副作用：无。
    """
    value = _copies.get((provider, handle))
    return value if isinstance(value, str) else None


def load_referable_png(handle: str) -> tuple[bytes, int, int]:
    """按句柄读取一张可引用图的字节和实际像素。

    职责：``ver_`` 从提供方的 blob 读 PNG。``ri_`` 从宿主本地参考图库读取并核对 sha256。
    不交给沙箱。找不到或坏了都走 ``images_not_ready``。
    参数：``handle`` 是 ``ver_`` 或 ``ri_`` 句柄。
    返回值：``(字节, 宽, 高)`` 三个独立的值。宽和高不是再套一层元组。
    副作用：读提供方数据目录或本地参考图库。读不到时抛 ``VideoError``。
    """
    if isinstance(handle, str) and _LOCAL_REF_ID.fullmatch(handle):
        from services.tools import local_refs

        try:
            return local_refs.load_png(handle)
        except VideoError as exc:
            if exc.code == "images_not_ready":
                raise
            raise VideoError("images_not_ready", "所选图片尚未全部就绪。") from exc
    pack = _provider("get_referable_image")
    loaded = _png_from_library(pack.name, handle)
    if loaded is not None:
        return loaded
    if pack.name != "keyframe_manager":
        loaded = _png_from_library("keyframe_manager", handle)
        if loaded is not None:
            return loaded
    raise VideoError("images_not_ready", "所选图片尚未全部就绪。")


def _png_from_library(name: str, handle: str) -> tuple[bytes, int, int] | None:
    """从指定工具的库里按 ``ver_`` 句柄读 PNG。

    职责：库不存在或句柄不在这份库里时返回 None，不抛错，留给回退。
    参数：``name`` 是工具数据目录名；``handle`` 是版本句柄。
    返回值：``(字节, 宽, 高)``，或 None。
    副作用：可能读该目录的 library.json 和 blob。
    """
    try:
        root, library = _load_library_named(name)
    except VideoError:
        return None
    for _scene, _frame, version, row in _iter_images(library, None):
        if row.get("handle") != handle or not isinstance(version, dict):
            continue
        image = version.get("image") if isinstance(version.get("image"), dict) else {}
        raw = _read_blob(root, image.get("blob"), image.get("sha256"))
        width, height = _png_size(raw)
        return raw, width, height
    return None


def _png_size(raw: bytes) -> tuple[int, int]:
    """从 PNG 文件头取出宽高。

    职责：只认 IHDR。尺寸无效就失败，不猜。
    参数：``raw`` 是文件字节。
    返回值：``(宽, 高)``。
    副作用：不合格时抛 ``VideoError``。
    """
    if not isinstance(raw, bytes) or len(raw) < 24 or raw[:8] != b"\x89PNG\r\n\x1a\n" or raw[12:16] != b"IHDR":
        raise VideoError("blob_unreadable", "关键帧图读不出来。")
    width = int.from_bytes(raw[16:20], "big")
    height = int.from_bytes(raw[20:24], "big")
    if width <= 0 or height <= 0:
        raise VideoError("inject_field_unknown", "参考图尺寸无效，无法计算 768P。")
    return width, height


def load_segment_text(handle: str) -> str:
    """按段句柄读取要注入的整段文案。

    职责：正文只留在宿主这次调用里。找不到就失败。
    参数：``handle`` 是段句柄。
    返回值：整段文字。
    副作用：读提供方库。不改库。
    """
    pack = _provider("get_scene_video_copy")
    text = _segment_from_library(pack.name, handle)
    if text is not None:
        return text
    if pack.name != "keyframe_manager":
        text = _segment_from_library("keyframe_manager", handle)
        if text is not None:
            return text
    raise VideoError("request_invalid", "没有可用的视频文案。")


def _segment_from_library(name: str, handle: str) -> str | None:
    """从指定工具的库里按段句柄读正文。找不到返回 None。"""
    try:
        _root, library = _load_library_named(name)
    except VideoError:
        return None
    for row in _segments(library, with_text=True):
        if row.get("handle") == handle and isinstance(row.get("text"), str) and row["text"].strip():
            return row["text"]
    return None


def whole_segment_prompt(text: str) -> str:
    """以后注入提示词时使用的正文。

    职责：整段原样返回。不按六个小节头拆开再拼。包内字段仍未验证，这里不写进参考包。
    参数：``text`` 是一段视频文案。
    返回值：同一段文字。
    副作用：不是字符串时抛 ``VideoError(request_invalid)``。
    """
    if not isinstance(text, str) or not text.strip():
        raise VideoError("request_invalid", "文案必须是一整段文字。")
    return text


def clear_pixels() -> None:
    """丢掉宿主暂存的像素和文案。

    职责：检查之间清状态。库、blob 和缩略图缓存一并丢掉。
    参数：无。
    返回值：无。
    副作用：清空进程内缓存。
    """
    _pixels.clear()
    _pixel_meta.clear()
    _copies.clear()
    with _cache_lock:
        _library_cache.clear()
        _blob_cache.clear()
        _thumb_urls.clear()


def sandbox_result(op: str, result: dict) -> dict:
    """收成调用方沙箱可以看见的协议结果。

    职责：去掉 ``host_resolution``、段正文、旧的六节字段、``simple_prompt``、像素、data URL 和 blob 键。
    文案视图只留句柄、分级和 ``has_text``。
    参数：``op`` 是四个提供方操作之一；``result`` 是宿主读到的对象。
    返回值：新的 dict。
    副作用：不修改 ``result``。
    """
    if not isinstance(result, dict):
        result = {}
    if op == "list_referable_images":
        rows = result.get("images") if isinstance(result.get("images"), list) else []
        viewed = {"images": [_sandbox_image(row) for row in rows if isinstance(row, dict)]}
        local_rows = result.get("local_images") if isinstance(result.get("local_images"), list) else None
        if local_rows is not None:
            viewed["local_images"] = [_sandbox_local_image(row) for row in local_rows if isinstance(row, dict)]
        return viewed
    if op == "get_referable_image":
        return _sandbox_image(result)
    if op == "list_video_copy_scenes":
        rows = result.get("segments") if isinstance(result.get("segments"), list) else None
        if rows is None:
            rows = result.get("scenes") if isinstance(result.get("scenes"), list) else []
        return {"segments": [_sandbox_segment(row, with_label=True) for row in rows if isinstance(row, dict)]}
    return _sandbox_segment(result)


def fulfill_library_result(
    caller: str, result, *, confirm=None, host_path=None, host_choice=None, grants_root: str | None = None,
):
    """把沙箱交回的信封做成面板能读的结果。

    职责：``protocol`` 信封在本进程执行。``resource`` 信封写入或读出宿主持有的任务包。
    ``host_request`` 用宿主已经选好的目录或包文件记授权，回句柄和显示名。
    ``read_task_prefs`` 只读上次的句柄和显示名，不确认，也不打开选择器。
    已授权的资源种类会补上预览或整段文字。不回路径和包正文。
    列表、已授权的读取、写回和任务草稿不逐次确认。沙箱没有交回信封时原样返回。
    参数：``caller`` 是调用方工具名；``result`` 是 ``library()`` 的返回值；``confirm`` 是宿主已经确认的标记；
    ``host_path`` 或 ``host_choice`` 只由宿主页面提交，不进沙箱；``grants_root`` 是授权记录目录。
    返回值：面板读取的对象，或原来的结果。
    副作用：可能读提供方库、写任务表、记授权。不把路径写进返回值。
    """
    if not isinstance(result, dict):
        return result
    envelope = result.get("protocol")
    if isinstance(envelope, dict) and "op" in envelope:
        op_name = envelope.get("op")
        allowed = confirm if op_name in CONFIRM_OPS else None
        parsed = _panel_payload(handle(caller, result, confirm=allowed, grants_root=grants_root))
        return _apply_resource_view(caller, op_name if isinstance(op_name, str) else "", parsed)
    resource = result.get("resource")
    if isinstance(resource, dict) and resource.get("kind"):
        return _fulfill_resource(caller, resource, confirm=confirm)
    request = result.get("host_request")
    if isinstance(request, dict) and request.get("kind"):
        return _fulfill_host_request(
            request, confirm=confirm, host_path=host_path, host_choice=host_choice, grants_root=grants_root,
        )
    return result


def _panel_payload(rpc: dict):
    """去掉 JSON-RPC 包装。

    职责：成功时解析 ``content`` 里的文本。失败时只留错误码和说明。
    参数：``rpc`` 是 ``handle`` 的返回值。
    返回值：面板对象。
    副作用：无。
    """
    if not isinstance(rpc, dict):
        return {"error": {"code": "request_invalid", "message": "协议结果不正确。"}}
    error = rpc.get("error")
    if isinstance(error, dict):
        data = error.get("data") if isinstance(error.get("data"), dict) else {}
        code = data.get("code") if isinstance(data.get("code"), str) else "request_invalid"
        message = error.get("message") if isinstance(error.get("message"), str) else "协议结果不正确。"
        return {"error": {"code": code, "message": message}}
    content = ((rpc.get("result") or {}) if isinstance(rpc.get("result"), dict) else {}).get("content")
    if isinstance(content, list) and content and isinstance(content[0], dict) and content[0].get("type") == "text":
        try:
            parsed = json.loads(content[0].get("text") or "")
        except (TypeError, ValueError):
            parsed = None
        if isinstance(parsed, dict):
            return parsed
    return {"error": {"code": "request_invalid", "message": "协议结果不正确。"}}


def _fulfill_host_request(
    request: dict, *, confirm, host_path, host_choice, grants_root: str | None,
) -> dict:
    """完成一次宿主选择。

    职责：输出目录回 ``output_grant``。API 图回 ``graph_grant``（``ag_``）和 ``display_name``。
    本地参考图回 ``ri_`` 句柄、无路径文件名和缩略图。``read_task_prefs`` 回上次的四个字段，不选文件。
    不回路径，也不回图正文。
    参数：``request`` 是沙箱的 ``host_request``；选目录、API 图或参考图时 ``confirm`` 必须已确认；
    ``host_path`` 或 ``host_choice`` 是宿主页面已经拿到的选择，不来自沙箱。读偏好不用这两项。
    返回值：句柄和显示名，或参考图列表。没有路径。
    副作用：确认通过后的选择会写入授权记录或本地参考图库并审计。读偏好不写授权。选择号用过即丢。
    """
    from services.tools import host_choice as choices

    kind = request.get("kind")
    if kind == "read_task_prefs":
        from services.tools import video_tasks

        prefs = video_tasks.read_prefs()
        return {
            "output_grant": prefs.get("output_grant"),
            "output_display_name": prefs.get("output_display_name"),
            "graph_grant": prefs.get("graph_grant"),
            "graph_display_name": prefs.get("graph_display_name"),
        }
    if kind == "pick_reference_images":
        return _fulfill_reference_images(
            confirm=confirm, host_path=host_path, host_choice=host_choice,
        )
    if kind not in ("pick_output_directory", "pick_comfy_api_graph"):
        return {"error": {"code": "request_invalid", "message": "未知的宿主请求。"}}
    path = choices.take(host_choice) if host_choice else None
    if path is None and isinstance(host_path, str) and host_path.strip():
        path = host_path.strip()
    if confirm is not True:
        output_grant.audit("output.grant", op=str(kind), ok=False, error_code="confirm_required")
        return {"error": {"code": "confirm_required", "message": "这次选择需要确认。"}}
    if not isinstance(path, str) or not path.strip():
        code = "output_dir_not_granted" if kind == "pick_output_directory" else "pack_not_director"
        output_grant.audit("output.grant", op=str(kind), ok=False, error_code=code)
        return {"error": {"code": code, "message": "还没有选择。"}}
    name = choices.display_name(path)
    if not name:
        code = "path_forbidden"
        output_grant.audit("output.grant", op=str(kind), ok=False, error_code=code)
        return {"error": {"code": code, "message": "选择结果没有可以显示的名字。"}}
    try:
        store = output_grant.grants(grants_root)
        if kind == "pick_output_directory":
            grant = store.grant_directory(path.strip())
            from services.tools import video_tasks

            video_tasks.remember_pref("output", grant, name)
            return {"output_grant": grant, "display_name": name}
        try:
            with open(path.strip(), encoding="utf-8") as handle_io:
                selected = json.load(handle_io)
        except (OSError, ValueError) as exc:
            raise VideoError("pack_not_director", "API 图读不出来。") from exc
        from services.tools.director_inject import validate_api_graph

        validate_api_graph(selected)
        grant = store.grant_api_graph(path.strip())
        from services.tools import video_tasks

        video_tasks.remember_pref("graph", grant, name)
    except VideoError as exc:
        output_grant.audit("output.grant", op=str(kind), ok=False, error_code=exc.code)
        return {"error": {"code": exc.code, "message": exc.message}}
    return {"graph_grant": grant, "display_name": name}


def _fulfill_reference_images(*, confirm, host_path, host_choice) -> dict:
    """确认后导入本地参考图。

    职责：路径只从一次性选择号或测试用的宿主路径取出。返回句柄、文件名和缩略图。
    参数：``confirm`` 必须为真；``host_choice`` 或 ``host_path`` 由宿主页面提交。
    返回值：``images`` 和可选 ``skipped``。没有路径。
    副作用：写入本地参考图库。审计不记路径。
    """
    from services.tools import host_choice as choices
    from services.tools import local_refs

    paths = choices.take_many(host_choice) if host_choice else None
    if not paths and isinstance(host_path, str) and host_path.strip():
        paths = [host_path.strip()]
    if confirm is not True:
        output_grant.audit("output.grant", op="pick_reference_images", ok=False, error_code="confirm_required")
        return {"error": {"code": "confirm_required", "message": "这次选择需要确认。"}}
    if not paths:
        output_grant.audit("output.grant", op="pick_reference_images", ok=False, error_code="request_invalid")
        return {"error": {"code": "request_invalid", "message": "还没有选择。"}}
    try:
        imported = local_refs.import_paths(paths)
    except VideoError as exc:
        output_grant.audit("output.grant", op="pick_reference_images", ok=False, error_code=exc.code)
        return {"error": {"code": exc.code, "message": exc.message}}
    images = []
    for row in imported.get("images") or []:
        if not isinstance(row, dict):
            continue
        item = _panel_local_image(row)
        images.append(item)
        handle = item.get("handle")
        size = 0
        if isinstance(handle, str):
            try:
                raw, _width, _height = local_refs.load_png(handle)
                size = len(raw)
            except VideoError:
                size = 0
        output_grant.audit(
            "output.grant", op="pick_reference_images", ok=True,
            handle_kind=handle if isinstance(handle, str) else None,
            bytes=size,
        )
    if not images:
        output_grant.audit("output.grant", op="pick_reference_images", ok=False, error_code="request_invalid")
    result = {"images": images}
    skipped = imported.get("skipped")
    if isinstance(skipped, list) and skipped:
        result["skipped"] = [
            {"display_name": item.get("display_name"), "reason": item.get("reason")}
            for item in skipped if isinstance(item, dict)
        ]
    return result


def segment_display_labels() -> dict[str, str]:
    """一次读出全部段句柄对应的展示标签。

    职责：提供方和 ``library.json`` 只解析一次。标签规则与文案列表相同。不返回正文。
    参数：无。
    返回值：段句柄到 ``<{场景标题} {两位序号}>`` 的映射。没有提供方或库读不出时为空 dict。
    副作用：可能读取提供方的库。不改库。
    """
    try:
        pack = _provider("list_video_copy_scenes", required=False)
        if pack is None:
            return {}
        _root, library = _load_library(pack)
    except Exception:
        return {}
    labels = {}
    for row in _segments(library, with_text=False):
        handle = row.get("handle")
        label = row.get("label")
        if isinstance(handle, str) and handle and isinstance(label, str) and handle not in label:
            labels[handle] = label
    return labels


def segment_display_label(handle) -> str | None:
    """按段句柄取出已经派生的展示标签。

    职责：和文案列表用同一套 ``<{场景标题} {两位序号}>``。找不到就返回 None。
    参数：``handle`` 是段句柄。
    返回值：标签，或 None。
    副作用：可能读取提供方的库。不改库，不把正文交出去。
    """
    if not isinstance(handle, str) or not handle:
        return None
    label = segment_display_labels().get(handle)
    return label if isinstance(label, str) else None


def _fulfill_resource(caller: str, resource: dict, *, confirm=None) -> dict:
    """履行一项宿主持有的资源。

    职责：``video_task_pack`` 的创建、读取、更新和列表写入任务表并回带 ``display_name`` 的 ``vt_`` 视图。
    ``delete`` 和 ``cancel`` 必须已经由宿主确认。``dequeue`` 和 ``reorder`` 与 ``enqueue`` 一样不确认。
    ``backend`` 为 ``tela_video`` 时只保存交接，不启动 tela。
    确认后的执行才按 ``queue_order`` 进入串行调度：同一时刻只跑一条，Comfy 和 tela 都等上一条结束。
    参数：``caller`` 是调用方；``resource`` 是沙箱的 ``resource`` 信封；``confirm`` 为真表示宿主页面已确认。
    返回值：任务视图，或错误对象。没有路径和包正文。
    副作用：可能写任务文件。创建、更新和入队不启动 tela。每次都记审计。
    """
    from services.tools import video_tasks

    kind = resource.get("kind")
    op_name = resource.get("op") if isinstance(resource.get("op"), str) else ""
    body = resource.get("body") if isinstance(resource.get("body"), dict) else {}
    if kind != "video_task_pack" or op_name not in (
        "create", "read", "update", "list", "delete", "enqueue", "enqueue_batch",
        "dequeue", "reorder", "cancel", "execute", "execute_batch", "prefs", "preview",
    ):
        return {"error": {"code": "request_invalid", "message": "未知的资源请求。"}}
    if not _has_resource(caller, "video_task_pack"):
        output_grant.audit("resource.call", op=op_name, caller=str(caller or ""), ok=False, error_code="protocol_not_granted")
        return {"error": {"code": "protocol_not_granted", "message": "没有任务包授权。重新安装并勾选之后才会生效。"}}
    if op_name == "delete" and confirm is not True:
        output_grant.audit("resource.call", op=op_name, caller=str(caller or ""), ok=False, error_code="confirm_required")
        return {"error": {"code": "confirm_required", "message": "这次删除需要确认。"}}
    if op_name in ("execute", "execute_batch") and confirm is not True:
        output_grant.audit("resource.call", op=op_name, caller=str(caller or ""), ok=False, error_code="confirm_required")
        return {"error": {"code": "confirm_required", "message": "提交到本机 Comfy 需要确认。"}}
    if op_name == "cancel" and confirm is not True:
        output_grant.audit("resource.call", op=op_name, caller=str(caller or ""), ok=False, error_code="confirm_required")
        return {"error": {"code": "confirm_required", "message": "这次中止需要确认。"}}
    if op_name in ("execute", "execute_batch") and resource.get("submit_prompt") is not True:
        output_grant.audit("resource.call", op=op_name, caller=str(caller or ""), ok=True)
        return {"ok": False, "queued": False}
    handoff = resource.get("handoff") if isinstance(resource.get("handoff"), dict) else None
    tela_store = op_name in ("create", "update", "enqueue", "enqueue_batch") and _resource_targets_tela(body, handoff, resource)
    preview_bytes = None
    preview_handle = body.get("id") if op_name == "preview" else None
    try:
        _apply_task_fields(caller, body, handoff=handoff)
        if op_name == "create":
            result = {"task": video_tasks.create(caller, body, handoff=handoff)}
        elif op_name == "read":
            result = {"task": video_tasks.get(caller, body.get("id"))}
        elif op_name == "update":
            result = {"task": video_tasks.update(caller, body, handoff=handoff)}
        elif op_name == "list":
            result = video_tasks.list_tasks(caller)
        elif op_name == "delete":
            result = video_tasks.delete(caller, body.get("id"))
        elif op_name == "prefs":
            result = video_tasks.read_prefs()
        elif op_name == "preview":
            result = video_tasks.task_preview(caller, body.get("id"))
            if isinstance(result, dict) and isinstance(result.get("bytes"), int):
                preview_bytes = result["bytes"]
        elif op_name == "enqueue":
            queued = video_tasks.enqueue(caller, body.get("id"), batch=False)
            result = {"ok": True, "queued": True, "task": queued["tasks"][0]}
        elif op_name == "enqueue_batch":
            tasks = body.get("tasks") if isinstance(body.get("tasks"), list) else None
            if not isinstance(tasks, list):
                raise VideoError("request_invalid", "批量入队要给任务列表。")
            queued = video_tasks.enqueue(
                caller, [item.get("id") if isinstance(item, dict) else item for item in tasks], batch=True,
            )
            result = {"ok": True, "queued": True, "tasks": queued["tasks"]}
        elif op_name == "dequeue":
            removed = video_tasks.dequeue(caller, body.get("task_id") or body.get("id"))
            result = {"ok": True, "queued": False, "task": removed["tasks"][0]}
        elif op_name == "reorder":
            result = video_tasks.reorder(caller, body.get("task_ids"))
        elif op_name == "cancel":
            result = video_tasks.cancel(caller, body.get("task_id") or body.get("id"))
        elif op_name == "execute":
            started = video_tasks.execute(caller, body.get("id"), batch=False)
            result = {"ok": True, "queued": True, "task": started["tasks"][0] if started["tasks"] else None}
        elif op_name == "execute_batch":
            started = video_tasks.execute(caller, None, batch=True)
            result = {"ok": True, "queued": True, "tasks": started["tasks"]}
        else:
            raise VideoError("request_invalid", "未知的资源请求。")
    except VideoError as exc:
        output_grant.audit("resource.call", op=op_name, caller=str(caller or ""), ok=False, error_code=exc.code)
        if tela_store:
            output_grant.audit(
                "protocol.call", op="create_tela_video_task", caller=str(caller or ""), provider="tela_video",
                ok=False, error_code=exc.code,
            )
        return {"error": {"code": exc.code, "message": exc.message}}
    if tela_store:
        rating = None
        task = result.get("task") if isinstance(result, dict) else None
        if isinstance(task, dict) and task.get("rating") in ("general", "adult"):
            rating = task["rating"]
        output_grant.audit(
            "protocol.call", op="create_tela_video_task", caller=str(caller or ""), provider="tela_video",
            ok=True, rating=rating,
        )
    audit_fields = {"op": op_name, "caller": str(caller or ""), "ok": True}
    if op_name == "preview":
        if isinstance(preview_handle, str) and preview_handle:
            audit_fields["handle_kind"] = preview_handle[:80]
        if isinstance(preview_bytes, int) and not isinstance(preview_bytes, bool):
            audit_fields["bytes"] = preview_bytes
    output_grant.audit("resource.call", **audit_fields)
    return result


def handle(caller: str, message: dict, *, confirm=None, grants_root: str | None = None) -> dict:
    """处理一条本机协议调用。

    职责：接受 JSON-RPC ``tools/list`` / ``tools/call``，也接受包返回的 ``protocol`` 信封。
    调用方能调哪些名字，只看授权记录里的 ``calls`` 或 ``handoff_calls``。提供方只看授权记录里的 ``protocol_ops``。
    参数：``caller`` 是调用方工具名；``message`` 是请求；``confirm`` 是确认；``grants_root`` 是授权目录。
    返回值：JSON-RPC 响应。``content`` 只有去掉宿主字段之后的文本。
    副作用：可能读提供方库、占队列、写已授权目录。tela 的创建在 ``starts_generation`` 为真且已确认时才启动进程。
    """
    message_id = message.get("id") if isinstance(message, dict) else None
    op_name = ""
    try:
        if not isinstance(message, dict):
            raise VideoError("request_invalid", "协议消息必须是对象。")
        op_name, arguments = _unpack(message)
        if op_name == "tools/list":
            return _ok(message_id, {"tools": _listed(caller)})
        if op_name not in IMPLEMENTED and op_name not in TELA_OPS:
            raise VideoError("protocol_not_implemented", "这项协议能力没有实现。")
        if op_name in TELA_OPS:
            kind = "tela_video_result" if op_name == "get_tela_video_result" else "tela_video_task"
            require_tela_grant(caller, op_name, kind)
            starts = _tela_starts(message, op_name)
            if starts and not output_grant.confirmed(confirm, op_name):
                raise VideoError("confirm_required", "这次协议调用需要确认。")
        else:
            _require_call(caller, op_name)
        if _forbidden_argument(arguments):
            raise VideoError("path_forbidden", "协议参数里不能带路径、像素或文案。")
        if op_name in CONFIRM_OPS and not output_grant.confirmed(confirm, op_name):
            raise VideoError("confirm_required", "这次协议调用需要确认。")
        if op_name in TELA_OPS:
            payload = _tela_call(caller, op_name, arguments, message)
        else:
            payload = _dispatch(caller, op_name, arguments, grants_root)
        if op_name in PROVIDER_OPS:
            payload = sandbox_result(op_name, payload)
        text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        if _leaks(text):
            raise VideoError("pixels_forbidden", "协议结果不能带像素或文案正文。")
        output_grant.audit(
            "protocol.call", op=op_name, caller=caller, ok=True,
            rating=payload.get("rating") if isinstance(payload.get("rating"), str) else None,
        )
        return _ok(message_id, {"content": [{"type": "text", "text": text}], "isError": False})
    except VideoError as exc:
        output_grant.audit(
            "protocol.call", op=op_name or "protocol", caller=str(caller or ""),
            ok=False, error_code=exc.code,
        )
        return _fail(message_id, exc)


def _unpack(message: dict) -> tuple[str, dict]:
    """从 JSON-RPC 或协议信封取出操作名和参数。

    职责：信封里的 provider 固定为关键帧工具，不接受路径。
    参数：``message`` 是请求对象。
    返回值：操作名和参数对象。列表操作的名字是 ``tools/list``。
    副作用：形状不对时抛 ``VideoError``。
    """
    envelope = message.get("protocol")
    if isinstance(envelope, dict) and "op" in envelope:
        op_name = envelope.get("op")
        arguments = envelope.get("body") if isinstance(envelope.get("body"), dict) else {}
        if not isinstance(op_name, str):
            raise VideoError("request_invalid", "协议操作名不正确。")
        return op_name, arguments
    method = message.get("method")
    if method == "tools/list":
        return "tools/list", {}
    if method != "tools/call":
        raise VideoError("protocol_not_implemented", "这个协议方法没有实现。")
    params = message.get("params") if isinstance(message.get("params"), dict) else {}
    op_name = params.get("name")
    arguments = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
    if not isinstance(op_name, str):
        raise VideoError("request_invalid", "协议操作名不正确。")
    return op_name, arguments


def _ok(message_id, result: dict) -> dict:
    """成功的 JSON-RPC。

    职责：保持请求的 id。
    参数：``message_id`` 是请求 id；``result`` 是结果。
    返回值：响应对象。
    副作用：无。
    """
    return {"jsonrpc": "2.0", "id": message_id, "result": result}


def _fail(message_id, exc: VideoError) -> dict:
    """失败的 JSON-RPC。

    职责：视频错误码放在 ``error.data``。说明里没有路径和像素。
    参数：``message_id`` 是请求 id；``exc`` 是视频错误。
    返回值：响应对象。
    副作用：无。
    """
    return {
        "jsonrpc": "2.0",
        "id": message_id,
        "error": {"code": -32000, "message": exc.message, "data": exc.payload()},
    }


def _listed(caller: str) -> list[dict]:
    """调用方现在能看见的工具列表。

    职责：名字必须同时在授权记录和本期实现里。没有提供方的关键帧能力不列出来。
    参数：``caller`` 是调用方工具名。
    返回值：MCP 工具描述列表。
    副作用：可能读授权记录。
    """
    allowed = set(_call_names(caller))
    handoff = set(_handoff_names(caller))
    resources = set(_resource_names(caller))
    out = []
    for name in PROVIDER_OPS + HOST_OPS:
        if name in TASK_OPS:
            if "video_task_pack" not in resources:
                continue
        elif name not in allowed:
            continue
        elif name == "set_scene_video_copy" and "scene_video_copy_write" not in resources:
            continue
        if name in PROVIDER_OPS and _provider(name, required=False, caller=caller) is None:
            continue
        out.append({
            "name": name,
            "description": _OP_TEXT[name],
            "inputSchema": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "handle": {"type": "string"},
                    "scene_id": {"type": "string"},
                },
            },
        })
    for name in TELA_OPS:
        if name not in allowed and name not in handoff:
            continue
        if _provider(name, required=False, caller=caller) is None:
            continue
        out.append({
            "name": name,
            "description": _OP_TEXT[name],
            "inputSchema": {"type": "object", "additionalProperties": False, "properties": {"id": {"type": "string"}}},
        })
    return out


def _resource_names(caller: str) -> list[str]:
    """调用方授权记录里的资源种类。

    职责：只读授权记录。没有 ``resources`` 就是空名单，不表示可以拿任何宿主资源。
    参数：``caller`` 是工具名。
    返回值：资源名列表。
    副作用：可能读授权记录。
    """
    from services.tools import packs

    pack = packs.find(caller) if isinstance(caller, str) else None
    if pack is None:
        return []
    return list(packs.authorized_protocol(pack).get("resources") or [])


def _has_resource(caller: str, kind: str) -> bool:
    """这个调用方有没有勾选这一类资源。

    职责：按种类判断，不因为勾了别的资源就放行。
    参数：``caller`` 是工具名；``kind`` 是资源种类。
    返回值：有授权时为 True。
    副作用：可能读授权记录。
    """
    return kind in _resource_names(caller)


def _apply_resource_view(caller: str, op: str, parsed: dict) -> dict:
    """按资源授权补上预览或整段文字。

    职责：没有对应授权时保持句柄视图。有授权时预览走 data URL，文案放进 ``text``。
    参数：``caller`` 是调用方；``op`` 是协议操作；``parsed`` 是已经剥过的面板对象。
    返回值：可能多了预览或正文的新对象。失败对象原样返回。
    副作用：无。像素来自宿主已经读过的缓存。
    """
    if not isinstance(parsed, dict) or isinstance(parsed.get("error"), dict):
        return parsed
    if op == "list_referable_images":
        viewed = _attach_local_images(parsed)
        if _has_resource(caller, "referable_image_preview"):
            return _attach_list_thumbs(viewed)
        return viewed
    if op == "get_referable_image" and _has_resource(caller, "referable_image_preview"):
        provider = _provider(op, required=False, caller=caller)
        raw = host_pixels(provider.name, parsed.get("handle")) if provider is not None else None
        if not raw and provider is not None and provider.name != "keyframe_manager":
            raw = host_pixels("keyframe_manager", parsed.get("handle"))
        if raw:
            viewed = dict(parsed)
            viewed["preview"] = "full"
            viewed["host_preview"] = True
            viewed["data_url"] = _png_data_url(raw)
            _note_add("preview_count", 1)
            return viewed
    if op == "get_scene_video_copy" and _has_resource(caller, "scene_video_copy_text"):
        provider = _provider(op, required=False, caller=caller)
        text = host_segment_text(provider.name, parsed.get("handle")) if provider is not None else None
        if not isinstance(text, str) and provider is not None and provider.name != "keyframe_manager":
            text = host_segment_text("keyframe_manager", parsed.get("handle"))
        if isinstance(text, str):
            viewed = dict(parsed)
            viewed["text"] = text
            return viewed
    return parsed


def _call_names(caller: str) -> list[str]:
    """调用方授权记录里的 calls。

    职责：找不到工具就是空名单。
    参数：``caller`` 是工具名。
    返回值：操作名列表。
    副作用：可能读授权记录。
    """
    from services.tools import packs

    pack = packs.find(caller) if isinstance(caller, str) else None
    if pack is None:
        return []
    return list(packs.authorized_protocol(pack)["calls"])


def _require_call(caller: str, name: str) -> None:
    """调用方有没有这项 call 授权。

    职责：没有就拒绝。
    参数：``caller`` 是工具名；``name`` 是操作名。
    返回值：无。
    副作用：可能读授权记录。
    """
    if name in TASK_OPS:
        if not _has_resource(caller, "video_task_pack"):
            raise VideoError("protocol_not_granted", "没有任务包授权。重新安装并勾选之后才会生效。")
        return
    if name not in _call_names(caller):
        raise VideoError("protocol_not_granted", "这项协议能力没有授权。重新安装并勾选之后才会生效。")
    if name == "set_scene_video_copy" and not _has_resource(caller, "scene_video_copy_write"):
        raise VideoError("protocol_not_granted", "没有文案写回授权。重新安装并勾选之后才会生效。")


def require_tela_grant(caller: str, op: str, kind: str) -> None:
    """核对一次 tela 协议调用的授权。

    职责：调用方要有 ``calls`` 或 ``handoff_calls``。提供方要有 ``protocol_ops`` 和对应资源种类。
    参数：``caller`` 是调用方工具名；``op`` 是三个 tela 操作之一；``kind`` 是资源种类。
    返回值：无。
    副作用：可能读授权记录。没有授权时抛 ``VideoError``。
    """
    if op not in TELA_OPS:
        raise VideoError("protocol_not_implemented", "这项协议能力没有实现。")
    expected = "tela_video_result" if op == "get_tela_video_result" else "tela_video_task"
    if kind != expected:
        raise VideoError("request_invalid", "资源种类不正确。")
    if op not in set(_call_names(caller)) | set(_handoff_names(caller)):
        raise VideoError("protocol_not_granted", "这项协议能力没有授权。重新安装并勾选之后才会生效。")
    provider = _provider(op, caller=caller)
    wanted = _handoff_provider_name(caller)
    if wanted and provider.name != wanted:
        raise VideoError("provider_unavailable", "交接的提供方没有这项能力。")
    if kind not in _resource_names(provider.name):
        raise VideoError("protocol_not_granted", "没有这项 tela 资源授权。重新安装并勾选之后才会生效。")


def _handoff_names(caller: str) -> list[str]:
    """调用方授权记录里的交接调用。

    职责：没有这条就当空名单，不回读 tool.json。
    参数：``caller`` 是工具名。
    返回值：操作名列表。
    副作用：可能读授权记录。
    """
    from services.tools import packs

    pack = packs.find(caller) if isinstance(caller, str) else None
    if pack is None:
        return []
    return list(packs.authorized_protocol(pack).get("handoff_calls") or [])


def _handoff_provider_name(caller: str) -> str | None:
    """调用方授权记录里的交接提供方。

    职责：没有这条就返回 None，改由实际提供这项操作的工具决定。
    参数：``caller`` 是工具名。
    返回值：工具名，或 None。
    副作用：可能读授权记录。
    """
    from services.tools import packs

    pack = packs.find(caller) if isinstance(caller, str) else None
    if pack is None:
        return None
    provider = packs.authorized_protocol(pack).get("handoff_provider")
    return provider if isinstance(provider, str) else None


def _resource_targets_tela(body, handoff, resource) -> bool:
    """这次资源请求是不是交给 tela。

    职责：看 ``target``、任务上的 ``backend`` 或交接提供方。不启动进程。
    参数：``body`` 是任务正文；``handoff`` 是交接信封；``resource`` 是资源信封。
    返回值：交给 tela 时为 True。
    副作用：无。
    """
    if isinstance(resource, dict) and resource.get("target") == "tela_video":
        return True
    if isinstance(handoff, dict) and handoff.get("provider") == "tela_video":
        return True
    if isinstance(body, dict) and body.get("backend") == "tela_video":
        return True
    tasks = body.get("tasks") if isinstance(body, dict) else None
    if isinstance(tasks, list):
        return any(isinstance(item, dict) and item.get("backend") == "tela_video" for item in tasks)
    return False


def _tela_starts(message: dict, op: str) -> bool:
    """这次 tela 调用要不要启动生成。

    职责：信封写了 ``starts_generation`` 就以它为准。没有信封的创建调用视为要启动，因此需要确认。
    参数：``message`` 是协议消息；``op`` 是操作名。
    返回值：要启动时为 True。
    副作用：无。
    """
    envelope = message.get("protocol") if isinstance(message, dict) else None
    if isinstance(envelope, dict) and "starts_generation" in envelope:
        return envelope.get("starts_generation") is True
    return op == "create_tela_video_task"


def _tela_call(caller: str, op: str, arguments: dict, message: dict) -> dict:
    """执行一次已经授权的 tela 协议调用。

    职责：创建且 ``starts_generation`` 为 false 时只保存任务。为 true 时在已经确认之后启动一次 render。
    查询只返回沙箱视图。
    参数：``caller`` 是调用方；``op`` 是三个操作之一；``arguments`` 是参数；``message`` 是原始消息。
    返回值：沙箱视图。
    副作用：可能写任务并启动进程。
    """
    from services.tools import video_tasks

    if op == "create_tela_video_task":
        payload = dict(arguments) if isinstance(arguments, dict) else {}
        payload["backend"] = "tela_video"
        created = video_tasks.create(caller, payload)
        if _tela_starts(message, op):
            launched = video_tasks.launch_tela(caller, created["id"], audit_call=False)
            return _tela_spec_view(launched)
        return _tela_spec_view(created)
    if not isinstance(arguments, dict) or set(arguments) - {"id"}:
        raise VideoError("handle_invalid", "任务句柄不正确。")
    view = video_tasks.get(caller, arguments.get("id"))
    if view.get("backend") != "tela_video":
        raise VideoError("request_invalid", "这不是 tela 视频任务。")
    return _tela_status_view(caller, view, result=op == "get_tela_video_result")


def _tela_spec_view(view: dict) -> dict:
    """把任务视图收成创建调用可以留下的规格。

    职责：只留句柄和生成规格。不留状态、路径、像素和文案正文。
    参数：``view`` 是公开任务视图。
    返回值：新的 dict。
    副作用：无。
    """
    keys = (
        "id", "image_handles", "image_ratings", "segment_handle", "segment_rating",
        "output_grant", "frame_count", "duration_sec", "fps", "size", "steps", "seed", "rating",
    )
    spec = {}
    for key in keys:
        if key in view and view[key] is not None:
            value = view[key]
            spec[key] = list(value) if isinstance(value, list) else value
    return spec


def _tela_status_view(caller: str, view: dict, *, result: bool) -> dict:
    """把公开任务收成查询或读结果的沙箱视图。

    职责：只留句柄、后端、状态、进度、分级、显示名和失败原因。读结果再加 ``preview_ready``。
    不留 data URL 和路径。
    参数：``caller`` 是调用方；``view`` 是公开任务视图；``result`` 为真时是读结果。
    返回值：新的 dict。
    副作用：读结果时可能查看授权目录里有没有成品。
    """
    from services.tools import video_tasks

    status = view.get("status")
    if status not in ("draft", "queued", "running", "done", "failed"):
        raise VideoError("request_invalid", "任务状态不正确。")
    rating = view.get("rating")
    if rating not in ("general", "adult"):
        raise VideoError("rating_invalid", "分级只能是 general 或 adult。")
    out = {"id": view.get("id"), "backend": "tela_video", "status": status, "rating": rating}
    if status == "running":
        progress = view.get("progress_percent")
        out["progress_percent"] = progress if isinstance(progress, int) and not isinstance(progress, bool) else 0
    elif status in ("draft", "queued"):
        out["progress_percent"] = 0
    else:
        progress = view.get("progress_percent")
        out["progress_percent"] = progress if isinstance(progress, int) and not isinstance(progress, bool) else None
    name = view.get("display_name")
    if isinstance(name, str) and name.strip() and "/" not in name and "\\" not in name and ".." not in name and not name.startswith("vt_"):
        out["display_name"] = name.strip()
    reason = view.get("failure_reason")
    if isinstance(reason, str) and reason:
        out["failure_reason"] = reason
    if result:
        out["preview_ready"] = status == "done" and video_tasks.preview_file_ready(caller, view.get("id"))
    return out


def _declared_provider(pack) -> str | None:
    """调用方授权记录里声明的 protocol.provider。

    职责：只读授权记录。没有这条就返回 None，不回读 tool.json。
    参数：``pack`` 是工具包。
    返回值：工具名，或 None。
    副作用：可能读授权记录。
    """
    from services.tools import packs

    if pack is None:
        return None
    provider = packs.authorized_protocol(pack).get("provider")
    return provider if isinstance(provider, str) and provider else None


def _consumer_providers(discovered) -> list[str]:
    """已安装调用方声明的 protocol.provider，去重并保持发现顺序。"""
    names = []
    for pack in discovered:
        provider = _declared_provider(pack)
        if provider and provider not in names:
            names.append(provider)
    return names


def _provider(op: str, required: bool = True, caller: str | None = None):
    """哪个已安装工具的授权记录提供这项能力。

    职责：只看 ``library.protocol_ops``。优先调用方声明的 ``protocol.provider``，
    包括 ``protocol.provider == pack.name`` 的自提供。声明的提供方没有这项操作时
    （例如 tela 调用），再按其余提供方选择。旧的 keyframe_manager 仍可作为回退。
    参数：``op`` 是操作名；``required`` 为假时找不到就返回 None；``caller`` 是调用方工具名。
    返回值：工具包，或 None。
    副作用：可能读授权记录。找不到且 ``required`` 时抛 ``VideoError``。
    """
    from services.tools import packs

    discovered = packs.discover()
    found = []
    for pack in discovered:
        if op in packs.authorized_library(pack)["protocol_ops"]:
            found.append(pack)
    by_name = {pack.name: pack for pack in found}
    if isinstance(caller, str) and caller:
        caller_pack = next((pack for pack in discovered if pack.name == caller), None)
        wanted = _declared_provider(caller_pack)
        if wanted and wanted in by_name:
            return by_name[wanted]
    declared = [by_name[name] for name in _consumer_providers(discovered) if name in by_name]
    if len(declared) == 1:
        return declared[0]
    if len(declared) > 1:
        scene = [pack for pack in declared if pack.name == "scene_video"]
        if scene:
            return scene[0]
        return declared[0]
    scene = [pack for pack in found if pack.name == "scene_video"]
    if scene:
        return scene[0]
    named = [pack for pack in found if pack.name == "keyframe_manager"]
    if named:
        return named[0]
    if len(found) == 1:
        return found[0]
    if not required:
        return None
    if not found:
        raise VideoError("provider_unavailable", "没有提供这项能力的工具。")
    raise VideoError("provider_ambiguous", "有多个工具提供这项能力。")


def _forbidden_argument(arguments: dict) -> bool:
    """参数里有没有不该出现的键。

    职责：路径、像素、文案正文和 blob 都不能由调用方送进来。
    参数：``arguments`` 是调用参数。
    返回值：有则 True。
    副作用：无。
    """
    for key, value in arguments.items():
        if key in _STRIP_KEYS or key in _QUANT_KEYS or key == "host_resolution":
            return True
        if isinstance(value, str) and output_grant._looks_like_path(value):
            return True
    return False


def _leaks(text: str) -> bool:
    """这段 JSON 是否带上了像素或宿主定位字段。

    职责：沙箱可见文本里不能出现 data URL、PNG 魔数或 host_resolution。
    参数：``text`` 是准备返回的 JSON。
    返回值：泄漏时为 True。
    副作用：无。
    """
    return "data:image" in text or "data:video" in text or "iVBORw0KGgo" in text or "host_resolution" in text


def _dispatch(caller: str, name: str, arguments: dict, grants_root: str | None):
    """执行已经授权的一项。

    职责：四项关键帧能力由宿主读库。跑包和写目录走宿主队列和授权目录。
    参数：``caller`` 是调用方；``name`` 是操作名；``arguments`` 是参数；``grants_root`` 是授权目录。
    返回值：宿主侧对象。提供方结果随后还会再剥一层。
    副作用：见各项。
    """
    if name in PROVIDER_OPS:
        return _provider_op(_provider(name, caller=caller), name, arguments)
    if name == "set_scene_video_copy":
        return _write_scene_segments(_provider("get_scene_video_copy", caller=caller), arguments)
    if name in TASK_OPS:
        return _video_task(caller, name, arguments)
    if name == "run_director_pack":
        return _run_director(arguments, grants_root)
    if name == "write_video_output":
        return _write_output(arguments, grants_root)
    raise VideoError("protocol_not_implemented", "这项协议能力没有实现。")


def _apply_task_fields(caller: str, body, handoff=None) -> None:
    """信封里的授权和句柄先写回任务。

    职责：执行和入队以宿主任务表为准。信封里带了字段就先更新，不另用一份过期正文。
    tela 任务不写 API 图授权。交接只在单条任务上附带。
    参数：``caller`` 是调用方；``body`` 是任务或带 ``tasks`` 的对象；``handoff`` 是 tela 交接信封。
    返回值：无。
    副作用：可能写任务表。
    """
    from services.tools import video_tasks

    if not isinstance(body, dict):
        return
    rows = body.get("tasks") if isinstance(body.get("tasks"), list) else [body]
    for item in rows:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        if not video_tasks.contains(caller, item.get("id")):
            continue
        backend = item.get("backend") or video_tasks.stored_backend(caller, item.get("id"))
        if backend == "tela_video" or _resource_targets_tela(item, handoff, {}):
            video_tasks.update(caller, item, handoff=handoff if len(rows) == 1 else None)
            continue
        fields = {
            key: item[key] for key in (
                "output_grant", "graph_grant", "image_handles", "segment_handle", "fps", "duration_sec",
                "lora_stack", "model_name",
            ) if key in item
        }
        if not fields:
            continue
        fields["id"] = item["id"]
        video_tasks.update(caller, fields)


def _video_task(caller: str, name: str, arguments: dict) -> dict:
    """执行一项任务包操作。

    职责：入队在字段未验证时失败关闭。其它操作只改宿主任务表。
    参数：``caller`` 是调用方；``name`` 是操作名；``arguments`` 是参数。
    返回值：任务视图或列表。
    副作用：可能写任务文件。不提交 Comfy。
    """
    from services.tools import video_tasks

    if name == "create_video_task":
        return video_tasks.create(caller, arguments)
    if name == "get_video_task":
        return video_tasks.get(caller, arguments.get("id"))
    if name == "update_video_task":
        return video_tasks.update(caller, arguments)
    if name == "list_video_tasks":
        return video_tasks.list_tasks(caller)
    if name == "enqueue_video_task":
        _apply_task_fields(caller, arguments)
        return video_tasks.enqueue(caller, arguments.get("id"), batch=False)
    if name == "enqueue_video_task_batch":
        for item in arguments.get("ids") or []:
            if isinstance(item, dict):
                _apply_task_fields(caller, item)
        return video_tasks.enqueue(caller, arguments.get("ids"), batch=True)
    if name == "execute_video_task":
        _apply_task_fields(caller, arguments)
        return video_tasks.execute(caller, arguments.get("id"), batch=False)
    if name == "execute_video_task_batch":
        return video_tasks.execute(caller, None, batch=True)
    if name == "get_video_task_prefs":
        return video_tasks.read_prefs()
    raise VideoError("protocol_not_implemented", "这项协议能力没有实现。")


def _write_scene_segments(pack, arguments: dict) -> dict:
    """把段写回关键帧场景。

    职责：正文归关键帧库。空段和只有小节头的段丢掉。最多 32 段，每段 8000 字。
    写完去掉旧的 ``video_copy``。返回值不带正文。
    参数：``pack`` 是提供方；``arguments`` 含 ``scene_id`` 和 ``segments``。
    返回值：句柄、分级和是否有字。
    副作用：原子替换该工具的 ``library.json``。
    """
    scene_id = arguments.get("scene_id")
    if not isinstance(scene_id, str) or _SCENE_ID.fullmatch(scene_id) is None:
        raise VideoError("handle_invalid", "场景句柄不正确。")
    incoming = arguments.get("segments")
    if not isinstance(incoming, list):
        raise VideoError("request_invalid", "段列表不正确。")
    kept = []
    for item in incoming:
        if not isinstance(item, dict):
            raise VideoError("request_invalid", "段必须是对象。")
        rating = known_rating(item.get("rating"))
        if rating is None:
            raise VideoError("rating_invalid", "分级只能是 general 或 adult。")
        text = item.get("text") if isinstance(item.get("text"), str) else ""
        if len(text) > 8000:
            raise VideoError("request_invalid", "视频文案太长。")
        if not _segment_has_body(text):
            continue
        handle = item.get("id") if isinstance(item.get("id"), str) else item.get("handle")
        if handle is not None and (not isinstance(handle, str) or _SEGMENT_ID.fullmatch(handle) is None):
            raise VideoError("handle_invalid", "段句柄不正确。")
        if not isinstance(handle, str) or not handle.startswith("vs_"):
            handle = "vs_" + uuid.uuid4().hex
        kept.append({"id": handle, "rating": rating, "text": text})
    if len(kept) > 32:
        raise VideoError("request_invalid", "每个场景最多 32 段。")
    root, library = _load_library(pack)
    library = copy.deepcopy(library)
    scenes = library.get("scenes") if isinstance(library.get("scenes"), dict) else None
    if not isinstance(scenes, dict) or scene_id not in scenes or not isinstance(scenes[scene_id], dict):
        raise VideoError("handle_invalid", "找不到场景。")
    scene = scenes[scene_id]
    scene.pop("video_copy", None)
    scene["video_segments"] = kept
    if isinstance(library.get("revision"), int) and not isinstance(library.get("revision"), bool):
        library["revision"] = library["revision"] + 1
    path = os.path.join(root, "library.json")
    temporary = path + ".tmp"
    with open(temporary, "w", encoding="utf-8") as handle_io:
        json.dump(library, handle_io, ensure_ascii=False)
        handle_io.flush()
        os.fsync(handle_io.fileno())
    os.replace(temporary, path)
    _drop_library_cache(path)
    for item in kept:
        _copies[(pack.name, item["id"])] = item["text"]
    return {
        "scene_id": scene_id,
        "segments": [{"handle": item["id"], "rating": item["rating"], "has_text": True} for item in kept],
    }


def _drop_library_cache(path: str) -> None:
    """丢掉一份库文件的解析缓存。

    职责：写库之后立刻失效，避免下一次读到旧 revision。
    参数：``path`` 是 ``library.json`` 路径。
    返回值：无。
    副作用：改进程内缓存。
    """
    key = os.path.realpath(path)
    with _cache_lock:
        _library_cache.pop(key, None)


def _load_library(pack) -> tuple[str, dict]:
    """宿主读取提供方的 library.json。

    职责：不调用提供方沙箱，也不把文件交给调用方。路径、mtime、大小和 revision 都没变时用缓存。
    参数：``pack`` 是提供方。
    返回值：数据目录和库对象。
    副作用：读文件。不写回。
    """
    return _load_library_named(pack.name)


def _load_library_named(name: str) -> tuple[str, dict]:
    """按工具名读取 library.json。scene_video 会先做旧库非破坏性复制。"""
    from services.tools import sandbox

    root = sandbox.pack_data_dir(name)
    if not root:
        raise VideoError("library_unreadable", "提供方的库读不出来。")
    path = os.path.join(root, "library.json")
    try:
        stat = os.stat(path)
    except OSError as exc:
        _drop_library_cache(path)
        raise VideoError("library_unreadable", "提供方的库读不出来。") from exc
    key = os.path.realpath(path)
    with _cache_lock:
        hit = _library_cache.get(key)
        if (
            isinstance(hit, dict)
            and hit.get("mtime_ns") == stat.st_mtime_ns
            and hit.get("size") == stat.st_size
            and isinstance(hit.get("data"), dict)
        ):
            _note_set("library_cache_hit", True)
            _note_add("library_cache_hits", 1)
            return root, hit["data"]
    started = time.perf_counter()
    try:
        with open(path, encoding="utf-8") as handle_io:
            data = json.load(handle_io)
    except (OSError, ValueError) as exc:
        _drop_library_cache(path)
        raise VideoError("library_unreadable", "提供方的库读不出来。") from exc
    _note_add("library_load_ms", (time.perf_counter() - started) * 1000)
    _note_add("library_loads", 1)
    _note_set("library_cache_hit", False)
    if not isinstance(data, dict) or data.get("schema") != LIBRARY_SCHEMA:
        _drop_library_cache(path)
        raise VideoError("library_unreadable", "提供方的库读不出来。")
    revision = data.get("revision")
    with _cache_lock:
        previous = _library_cache.get(key)
        _library_cache[key] = {
            "mtime_ns": stat.st_mtime_ns,
            "size": stat.st_size,
            "revision": revision,
            "data": data,
        }
    if previous is not None:
        _drop_provider_media(name)
    return root, data


def _drop_provider_media(provider: str) -> None:
    """库变了之后丢掉这个提供方的像素和文案缓存。

    职责：句柄还在但版本内容换了时，不能继续交出旧字节。
    参数：``provider`` 是提供方工具名。
    返回值：无。
    副作用：改进程内缓存。
    """
    for key in [item for item in _pixels if item[0] == provider]:
        _pixels.pop(key, None)
        _pixel_meta.pop(key, None)
    for key in [item for item in _copies if item[0] == provider]:
        _copies.pop(key, None)


def _picture_name(keyframe: dict, index: int) -> str:
    """取出关键帧上的 Picture 名称。

    职责：只用 1–40 字、不含路径和换行的名称。没有合格名称时用场内顺序的 ``Picture N``。
    参数：``keyframe`` 是关键帧；``index`` 是场内从 1 开始的位置。
    返回值：可以给沙箱看的标识。
    副作用：无。
    """
    raw = keyframe.get("picture_name") if isinstance(keyframe, dict) else None
    if isinstance(raw, str):
        name = raw.strip()
        if 1 <= len(name) <= 40 and _PICTURE_UNSAFE.search(name) is None and ".." not in name:
            return name
    return f"Picture {index}"


def _image_row(scene_id: str, keyframe: dict, version: dict, picture_name: str) -> dict | None:
    """把关键帧的激活版本收成可引用图。

    职责：只接受当前激活且已生成的版本。分级按现有图报告为 general。带 ``picture_name``，不带 blob，不带提示词。
    参数：``scene_id``、``keyframe``、``version`` 来自库；``picture_name`` 是已检查的名称。
    返回值：可引用时为新 dict。否则 None。
    副作用：无。
    """
    if not isinstance(version, dict) or version.get("status") != "generated":
        return None
    if keyframe.get("active_version_id") != version.get("id"):
        return None
    image = version.get("image")
    if not isinstance(image, dict):
        return None
    blob = image.get("blob")
    if not isinstance(blob, str) or _BLOB.fullmatch(blob) is None:
        return None
    handle_id = version.get("id")
    if not isinstance(handle_id, str) or _VERSION_ID.fullmatch(handle_id) is None:
        return None
    return {
        "handle": handle_id,
        "picture_name": picture_name,
        "rating": IMAGE_RATING,
        "ready": True,
        "width": image.get("width"),
        "height": image.get("height"),
        "scene_id": scene_id,
        "keyframe_id": keyframe.get("id"),
        "artifact_id": image.get("artifact_id"),
        "active": True,
    }


def _iter_images(library: dict, scene_filter: str | None):
    """按库里的顺序产出可引用图。

    职责：可选只看一个场景。
    参数：``library`` 是库；``scene_filter`` 是场景 id 或 None。
    返回值：生成 (场景 id, 关键帧, 版本, 行)。
    副作用：场景不存在时抛 ``VideoError(handle_invalid)``。
    """
    scenes = library.get("scenes") if isinstance(library.get("scenes"), dict) else {}
    keyframes = library.get("keyframes") if isinstance(library.get("keyframes"), dict) else {}
    versions = library.get("versions") if isinstance(library.get("versions"), dict) else {}
    order = library.get("scene_ids") if isinstance(library.get("scene_ids"), list) else []
    groups = _scripts_by_scene(library)
    if scene_filter is not None:
        if scene_filter not in scenes:
            raise VideoError("handle_invalid", "找不到场景。")
        order = [scene_filter]
    for scene_id in order:
        scene = scenes.get(scene_id)
        if not isinstance(scene, dict):
            continue
        frame_ids = scene.get("keyframe_ids") if isinstance(scene.get("keyframe_ids"), list) else []
        for index, frame_id in enumerate(frame_ids, start=1):
            frame = keyframes.get(frame_id)
            if not isinstance(frame, dict):
                continue
            version = versions.get(frame.get("active_version_id"))
            row = _image_row(
                scene_id, frame, version if isinstance(version, dict) else {}, _picture_name(frame, index),
            )
            if row is not None and isinstance(version, dict):
                row["scene_title"] = _group_label(scene.get("title"))
                row["scripts"] = [dict(item) for item in groups.get(scene_id, [])]
                yield scene_id, frame, version, row


def _provider_op(pack, name: str, arguments: dict) -> dict:
    """执行一项提供方能力。

    职责：取图时宿主自己读 PNG，并在宿主结果上留下 ``host_resolution``。调用方稍后只能看到剥过的视图。
    参数：``pack`` 是提供方；``name`` 是操作名；``arguments`` 是参数。
    返回值：宿主侧对象。
    副作用：取图时读 blob。读文案时记在宿主缓存。不改库。
    """
    root, library = _load_library(pack)
    if name == "list_referable_images":
        scene_id = arguments.get("scene_id")
        if scene_id is not None and (not isinstance(scene_id, str) or _SCENE_ID.fullmatch(scene_id) is None):
            raise VideoError("handle_invalid", "场景句柄不正确。")
        images = [row for _scene, _frame, _version, row in _iter_images(library, scene_id)]
        from services.tools import local_refs

        return {"images": images, "local_images": local_refs.list_meta()}
    if name == "get_referable_image":
        handle_id = arguments.get("handle")
        if not isinstance(handle_id, str) or _VERSION_ID.fullmatch(handle_id) is None:
            raise VideoError("handle_invalid", "图片句柄不正确。")
        for _scene, _frame, version, row in _iter_images(library, None):
            if row["handle"] != handle_id:
                continue
            image = version.get("image") if isinstance(version.get("image"), dict) else {}
            digest = image.get("sha256")
            blob = image.get("blob")
            payload = _read_blob(root, blob, digest)
            _store_pixels(pack.name, handle_id, root, digest, payload)
            row["host_resolution"] = {"blob": blob, "sha256": digest}
            return row
        if pack.name != "keyframe_manager":
            try:
                legacy_root, legacy_library = _load_library_named("keyframe_manager")
            except VideoError:
                legacy_root, legacy_library = None, None
            if isinstance(legacy_library, dict) and isinstance(legacy_root, str):
                for _scene, _frame, version, row in _iter_images(legacy_library, None):
                    if row["handle"] != handle_id:
                        continue
                    image = version.get("image") if isinstance(version.get("image"), dict) else {}
                    digest = image.get("sha256")
                    blob = image.get("blob")
                    payload = _read_blob(legacy_root, blob, digest)
                    _store_pixels("keyframe_manager", handle_id, legacy_root, digest, payload)
                    _store_pixels(pack.name, handle_id, legacy_root, digest, payload)
                    row["host_resolution"] = {"blob": blob, "sha256": digest}
                    return row
        raise VideoError("handle_invalid", "这张图还不能引用。")
    if name == "list_video_copy_scenes":
        return {"segments": _segments(library, with_text=False)}
    handle_id = arguments.get("handle")
    if not isinstance(handle_id, str) or _SEGMENT_ID.fullmatch(handle_id) is None:
        raise VideoError("handle_invalid", "段句柄不正确。")
    for row in _segments(library, with_text=True):
        if row.get("handle") != handle_id:
            continue
        text = row.get("text")
        if isinstance(text, str):
            _copies[(pack.name, handle_id)] = text
        return row
    if pack.name != "keyframe_manager":
        try:
            _legacy_root, legacy_library = _load_library_named("keyframe_manager")
        except VideoError:
            legacy_library = None
        if isinstance(legacy_library, dict):
            for row in _segments(legacy_library, with_text=True):
                if row.get("handle") != handle_id:
                    continue
                text = row.get("text")
                if isinstance(text, str):
                    _copies[("keyframe_manager", handle_id)] = text
                    _copies[(pack.name, handle_id)] = text
                return row
    raise VideoError("handle_invalid", "没有这段视频文案。")


def _segment_has_body(text: str) -> bool:
    """这段文字算不算有正文。

    职责：空白，或每一非空行都只是六个默认小节头时，不算有正文。
    参数：``text`` 是一整段。
    返回值：有正文时为 True。
    副作用：无。
    """
    heads = {key + ":" for key in VIDEO_COPY_SECTIONS}
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return False
    return any(line not in heads for line in lines)


def _legacy_segment_text(copy: dict) -> str:
    """把旧的六节对象收成一整段。

    职责：按固定头序排成一段。有正文的节写在对应头下，空节只留头。不再按节分别保存。
    参数：``copy`` 是旧的六节对象。
    返回值：一整段文字。
    副作用：无。
    """
    parts = []
    for key in VIDEO_COPY_SECTIONS:
        raw = copy.get(key)
        body = raw.strip() if isinstance(raw, str) else ""
        parts.append(f"{key}:\n{body}" if body else f"{key}:")
    return "\n\n".join(parts)


def _segments(library: dict, *, with_text: bool) -> list[dict]:
    """按场景顺序、再按段顺序列出有正文的段。

    职责：优先读场景上的 ``video_segments``（句柄 ``vs_``）。没有这份列表时，才回退到旧的
    ``video_copy`` 数组或六节对象。空段和只有小节头的段不出现。正文只在宿主需要时附上。
    参数：``library`` 是库；``with_text`` 为真时行里带整段 ``text``，交给沙箱前会去掉。
    返回值：段的列表。
    副作用：无。
    """
    scenes = library.get("scenes") if isinstance(library.get("scenes"), dict) else {}
    order = library.get("scene_ids") if isinstance(library.get("scene_ids"), list) else []
    rows = []
    for scene_id in order:
        scene = scenes.get(scene_id)
        if not isinstance(scene, dict) or not isinstance(scene_id, str) or _SCENE_ID.fullmatch(scene_id) is None:
            continue
        title = _scene_title(scene)
        index = 0
        for item in _stored_segments(scene_id, scene):
            index += 1
            row = {"handle": item["handle"], "rating": item["rating"], "has_text": True}
            row["label"] = _segment_label(title, index)
            if with_text:
                row["text"] = item["text"]
            rows.append(row)
    return rows


def _stored_segments(scene_id: str, scene: dict) -> list[dict]:
    """读一个场景上已经保存的视频文案段。

    职责：有 ``video_segments`` 列表就只用它。否则把旧的 ``video_copy`` 收成段。
    参数：``scene_id`` 是场景 id；``scene`` 是场景对象。
    返回值：含 ``handle``、``rating``、``text`` 的列表。
    副作用：无。
    """
    stored = scene.get("video_segments")
    if isinstance(stored, list):
        return _segment_list(stored)
    return _scene_segments(scene_id, scene.get("video_copy"))


def _segment_list(items: list) -> list[dict]:
    """从一段列表里取出有正文的项。

    职责：句柄接受 ``vs_``、``sg_`` 和 ``sc_``。空段和只有小节头的段丢掉。
    参数：``items`` 是 ``video_segments`` 或旧的 ``video_copy`` 数组。
    返回值：含 ``handle``、``rating``、``text`` 的列表。
    副作用：无。
    """
    found = []
    for item in items:
        if not isinstance(item, dict):
            continue
        handle = item.get("id") if isinstance(item.get("id"), str) else item.get("handle")
        if not isinstance(handle, str) or _SEGMENT_ID.fullmatch(handle) is None:
            continue
        text = item.get("text")
        if not isinstance(text, str):
            text = item.get("body") if isinstance(item.get("body"), str) else ""
        if not _segment_has_body(text):
            continue
        found.append({
            "handle": handle,
            "rating": known_rating(item.get("rating")) or "general",
            "text": text,
        })
    return found


def _scene_segments(scene_id: str, copy) -> list[dict]:
    """从一个场景的旧 ``video_copy`` 取出有正文的段。

    职责：数组按原顺序。对象是旧的六节，合成一段，句柄仍用场景 id。
    参数：``scene_id`` 是场景 id；``copy`` 是库里的 ``video_copy``。
    返回值：含 ``handle``、``rating``、``text`` 的列表。
    副作用：无。
    """
    if isinstance(copy, list):
        return _segment_list(copy)
    if isinstance(copy, dict) and any(key in copy for key in VIDEO_COPY_SECTIONS):
        text = _legacy_segment_text(copy)
        if not _segment_has_body(text):
            return []
        return [{
            "handle": scene_id,
            "rating": known_rating(copy.get("rating")) or "general",
            "text": text,
        }]
    return []


def _read_blob(root: str, blob, digest) -> bytes:
    """从提供方数据目录读取 blob。

    职责：路径必须落在 ``blobs`` 里，哈希必须一致。字节不进入沙箱结果。
    参数：``root`` 是数据目录；``blob`` 是相对路径；``digest`` 是声明的 sha256。
    返回值：文件字节。
    副作用：读文件。
    """
    if not isinstance(blob, str) or not isinstance(digest, str) or blob != f"blobs/{digest}.png":
        raise VideoError("blob_unreadable", "关键帧图读不出来。")
    base = os.path.realpath(root)
    blob_root = os.path.realpath(os.path.join(base, "blobs"))
    path = os.path.realpath(os.path.join(base, blob))
    if not path.startswith(blob_root + os.sep):
        raise VideoError("blob_unreadable", "关键帧图读不出来。")
    try:
        stat = os.stat(path)
    except OSError as exc:
        raise VideoError("blob_unreadable", "关键帧图读不出来。") from exc
    cache_key = (base, digest)
    with _cache_lock:
        hit = _blob_cache.get(cache_key)
        if (
            isinstance(hit, dict)
            and hit.get("mtime_ns") == stat.st_mtime_ns
            and hit.get("size") == stat.st_size
            and isinstance(hit.get("payload"), bytes)
        ):
            _note_add("blob_cache_hits", 1)
            return hit["payload"]
    started = time.perf_counter()
    try:
        with open(path, "rb") as handle_io:
            payload = handle_io.read()
    except OSError as exc:
        raise VideoError("blob_unreadable", "关键帧图读不出来。") from exc
    _note_add("blob_read_ms", (time.perf_counter() - started) * 1000)
    _note_add("blob_bytes", len(payload))
    hashed = time.perf_counter()
    matched = hashlib.sha256(payload).hexdigest() == digest
    _note_add("blob_hash_ms", (time.perf_counter() - hashed) * 1000)
    if not matched:
        with _cache_lock:
            _blob_cache.pop(cache_key, None)
            _thumb_urls.pop(digest, None)
        raise VideoError("blob_unreadable", "关键帧图读不出来。")
    with _cache_lock:
        _blob_cache[cache_key] = {"mtime_ns": stat.st_mtime_ns, "size": stat.st_size, "payload": payload}
    return payload


def _sandbox_local_image(row: dict) -> dict:
    """沙箱可以留下的本地参考图元数据。

    职责：留下句柄、无路径文件名、分级和尺寸。不留缩略图和像素。
    参数：``row`` 是宿主侧的一行。
    返回值：新的 dict。
    副作用：无。
    """
    rating = known_rating(row.get("rating")) or IMAGE_RATING
    name = row.get("display_name")
    if not isinstance(name, str) or not name.strip() or "/" in name or "\\" in name or ".." in name:
        name = "image.png"
    handle = row.get("handle")
    return {
        "handle": handle if isinstance(handle, str) else "",
        "display_name": name.strip()[:80],
        "rating": rating,
        "width": row.get("width"),
        "height": row.get("height"),
    }


def _panel_local_image(row: dict) -> dict:
    """面板可以留下的本地参考图。

    职责：在沙箱字段上加上宿主缩略图标记。没有路径。
    参数：``row`` 是导入或列表里的一行。
    返回值：新的 dict。
    副作用：无。
    """
    item = _sandbox_local_image(row)
    url = row.get("data_url")
    if isinstance(url, str) and url.startswith("data:image/png;base64,"):
        item["preview"] = "thumb"
        item["host_preview"] = True
        item["data_url"] = url
    return item


def _attach_local_images(parsed: dict) -> dict:
    """给面板的参考图列表补上已保存的本地图和缩略图。

    职责：不改原来的 ``images`` 数组。缩略图走缓存，不在每次列表时重编码全图。
    参数：``parsed`` 是已经剥过的列表对象。
    返回值：带 ``local_images`` 的新对象。
    副作用：可能读本地参考图库的缩略图缓存。
    """
    from services.tools import local_refs

    viewed = dict(parsed)
    viewed["local_images"] = [_panel_local_image(row) for row in local_refs.list_panel()]
    return viewed


def _sandbox_image(row: dict) -> dict:
    """沙箱可以留下的图片元数据。

    职责：留下句柄、Picture 名称、分级、是否就绪、尺寸和所属 id。不留 blob 和像素。
    参数：``row`` 是宿主侧的一行。
    返回值：新的 dict。
    副作用：无。
    """
    rating = known_rating(row.get("rating")) or IMAGE_RATING
    name = row.get("picture_name")
    if not isinstance(name, str) or not name.strip():
        name = "Picture 1"
    return {
        "handle": row.get("handle"),
        "picture_name": name.strip()[:40],
        "rating": rating,
        "ready": row.get("ready") is True,
        "width": row.get("width"),
        "height": row.get("height"),
        "scene_id": row.get("scene_id"),
        "scene_title": _group_label(row.get("scene_title")),
        "scripts": _sandbox_scripts(row.get("scripts")),
        "keyframe_id": row.get("keyframe_id"),
        "artifact_id": row.get("artifact_id"),
        "active": row.get("active") is True,
    }


def _group_label(value) -> str:
    """分组标签。

    职责：场景标题和剧本标题都只留一行短文字。路径、分隔符和 ``..`` 丢掉。
    参数：``value`` 是库里的标题。
    返回值：可以给面板看的标签。没有时是空字符串。
    副作用：无。
    """
    if not isinstance(value, str):
        return ""
    text = " ".join(value.replace("<", " ").replace(">", " ").split())
    if not text or "/" in text or "\\" in text or ".." in text:
        return ""
    return text[:80]


def _scripts_by_scene(library: dict) -> dict[str, list[dict]]:
    """按场景收集剧本标签。

    职责：读库里的 ``scripts`` / ``script_ids``。一份剧本是标题和有序场景 id。
    同一场景可以属于多份剧本。描述不放进参考图。
    参数：``library`` 是关键帧库。
    返回值：场景 id 到 ``{id, title}`` 列表。
    副作用：无。
    """
    scripts = library.get("scripts") if isinstance(library.get("scripts"), dict) else {}
    order = library.get("script_ids") if isinstance(library.get("script_ids"), list) else []
    if not order:
        order = [key for key in scripts if isinstance(key, str)]
    grouped: dict[str, list[dict]] = {}
    for script_id in order:
        if not isinstance(script_id, str) or _SCRIPT_ID.fullmatch(script_id) is None:
            continue
        item = scripts.get(script_id)
        if not isinstance(item, dict):
            continue
        tag = {"id": script_id, "title": _group_label(item.get("title"))}
        scene_ids = item.get("scene_ids") if isinstance(item.get("scene_ids"), list) else []
        seen = set()
        for scene_id in scene_ids:
            if not isinstance(scene_id, str) or _SCENE_ID.fullmatch(scene_id) is None or scene_id in seen:
                continue
            seen.add(scene_id)
            grouped.setdefault(scene_id, []).append(dict(tag))
    return grouped


def _sandbox_scripts(value) -> list[dict]:
    """沙箱可以留下的剧本标签。

    职责：只有 ``sp_`` 句柄和标题。不留描述。
    参数：``value`` 是宿主侧的剧本列表。
    返回值：新的列表。
    副作用：无。
    """
    if not isinstance(value, list):
        return []
    out = []
    for item in value[:40]:
        if not isinstance(item, dict):
            continue
        script_id = item.get("id")
        if not isinstance(script_id, str) or _SCRIPT_ID.fullmatch(script_id) is None:
            continue
        out.append({"id": script_id, "title": _group_label(item.get("title"))})
    return out


def _scene_title(scene: dict) -> str:
    """取出场景标题，供展示标签使用。

    职责：只用 ``scene.title``。不改用户文案，也不把标题写回库。
    参数：``scene`` 是场景对象。
    返回值：压成一行的标题。没有标题时是空字符串。
    副作用：无。
    """
    title = scene.get("title") if isinstance(scene, dict) else None
    if not isinstance(title, str):
        return ""
    return " ".join(title.replace("<", " ").replace(">", " ").split())[:80]


def _segment_label(title: str, index: int) -> str:
    """做成一段的展示标签。

    职责：形状是 ``<{场景标题} {两位序号}>``。序号从 01 起，只数本场有正文的段。
    这不是提示词标记，也不写入 ``video_segments``。
    参数：``title`` 是场景标题；``index`` 是本场序号，从 1 起。
    返回值：展示标签。
    副作用：无。
    """
    return f"<{title} {index:02d}>"


def _sandbox_segment(row: dict, *, with_label: bool = False) -> dict:
    """沙箱可以留下的一段视频文案。

    职责：留句柄、分级和是否有正文。列表再带宿主派生的 ``label``。
    不留六节标志，不留正文，不留 ``simple_prompt``。
    参数：``row`` 是宿主侧的一段；``with_label`` 为真时附上展示标签。
    返回值：新的 dict。
    副作用：无。
    """
    rating = known_rating(row.get("rating")) or "general"
    viewed = {"handle": row.get("handle"), "rating": ink(rating), "has_text": _row_has_text(row)}
    label = row.get("label")
    if with_label and isinstance(label, str) and label.startswith("<") and label.endswith(">") and "\n" not in label:
        viewed["label"] = label
    return viewed


def _row_has_text(row: dict) -> bool:
    """这一行算不算有正文。

    职责：认 ``has_text``、整段 ``text``，以及旧的六节标志或六节字符串。不把这些字符串返回出去。
    参数：``row`` 是一段或旧结果。
    返回值：有正文时为 True。
    副作用：无。
    """
    if row.get("has_text") is True:
        return True
    if isinstance(row.get("text"), str) and _segment_has_body(row["text"]):
        return True
    if isinstance(row.get("simple_prompt"), str) and row["simple_prompt"].strip():
        return True
    sections = row.get("sections")
    if isinstance(sections, dict) and any(bool(sections.get(key)) for key in VIDEO_COPY_SECTIONS):
        return True
    return any(isinstance(row.get(key), str) and row[key].strip() for key in VIDEO_COPY_SECTIONS)


def _run_director(arguments: dict, grants_root: str | None) -> dict:
    """跑已授权的参考包。

    职责：身份不符是 ``pack_not_director``。身份相符但字段未核对是 ``inject_field_unknown``。不提交 Comfy。
    参数：``arguments`` 含 ``pack_handle``，可选 ``inject`` 和 ``wait_for``；``grants_root`` 是授权目录。
    返回值：无。当前抛 ``VideoError``。
    副作用：占用共用队列。不修改包。
    """
    handle_id = arguments.get("pack_handle")
    if not isinstance(handle_id, str) or not handle_id.startswith("pk_"):
        raise VideoError("pack_not_director", "这个参考包没有授权。")
    store = output_grant.grants(grants_root)
    pack = store.read_pack(handle_id)
    fields = arguments.get("inject") if isinstance(arguments.get("inject"), dict) else {}
    wait_for = arguments.get("wait_for") if isinstance(arguments.get("wait_for"), list) else []
    try:
        director.run_pack(pack, fields, wait_for=wait_for)
    except VideoError as exc:
        output_grant.audit("director.run", op="run_director_pack", ok=False, error_code=exc.code)
        raise
    output_grant.audit("director.run", op="run_director_pack", ok=True)
    return {"ok": True}


def _write_output(arguments: dict, grants_root: str | None) -> dict:
    """写入已授权的输出目录。

    职责：授权句柄必须是 ``od_`` 加 32 位小写 hex。返回值没有路径。
    参数：``arguments`` 含 ``output_handle`` 或 ``output_grant``，以及可选 ``ratings``。
    返回值：写入结果。
    副作用：写文件。确认已经在外层做过。
    """
    handle_id = arguments.get("output_grant") or arguments.get("output_handle")
    if not isinstance(handle_id, str) or _GRANT.fullmatch(handle_id) is None:
        raise VideoError("output_dir_not_granted", "输出目录还没有按目录授权。")
    ratings = arguments.get("ratings") if isinstance(arguments.get("ratings"), list) else []
    store = output_grant.grants(grants_root)
    result = store.write_video(handle_id, confirm=True, ratings=ratings)
    return output_grant.sandbox_params(result)


def _store_pixels(provider: str, handle: str, root: str, digest: str, payload: bytes) -> None:
    """记下宿主刚读到的全图像素，并带上 blob 的 mtime 和大小。

    职责：之后 ``host_pixels`` 能发现文件被换过。字节不进沙箱。
    参数：提供方、句柄、数据目录、sha256 和 PNG 字节。
    返回值：无。
    副作用：写入进程内缓存。
    """
    key = (provider, handle)
    _pixels[key] = payload
    try:
        stat = os.stat(os.path.join(root, "blobs", digest + ".png"))
        _pixel_meta[key] = (digest, stat.st_mtime_ns, stat.st_size)
    except OSError:
        _pixel_meta.pop(key, None)


def _png_data_url(raw: bytes) -> str:
    """把 PNG 编成面板用的 data URL。

    职责：只在宿主贴预览时调用。结果不进沙箱。
    参数：``raw`` 是 PNG 字节。
    返回值：``data:image/png;base64,...``。
    副作用：累计 base64 耗时。
    """
    started = time.perf_counter()
    url = "data:image/png;base64," + base64.b64encode(raw).decode("ascii")
    _note_add("base64_ms", (time.perf_counter() - started) * 1000)
    return url


def _png_thumb():
    """加载 ``apps/web/png_thumb.py``。

    职责：协议模块不把 apps/web 永久加进 sys.path。
    参数：无。
    返回值：png_thumb 模块。
    副作用：第一次调用时读文件。
    """
    global _png_thumb_mod
    if _png_thumb_mod is not None:
        return _png_thumb_mod
    path = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "apps", "web", "png_thumb.py"))
    spec = importlib.util.spec_from_file_location("mas_png_thumb", path)
    if spec is None or spec.loader is None:
        raise VideoError("blob_unreadable", "关键帧图读不出来。")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    _png_thumb_mod = module
    return module


def _thumb_limit() -> int:
    try:
        return int(_png_thumb().THUMB_MAX_BYTES)
    except Exception:
        return _THUMB_MAX_BYTES


def _cached_data_url(cache_key: str, root: str, digest: str) -> str | None:
    """按 sha256 取已经编好的缩略图 data URL。文件变了就丢掉。"""
    try:
        stat = os.stat(os.path.join(root, "blobs", digest + ".png"))
    except OSError:
        with _cache_lock:
            _thumb_urls.pop(cache_key, None)
        return None
    with _cache_lock:
        hit = _thumb_urls.get(cache_key)
        if (
            isinstance(hit, dict)
            and hit.get("mtime_ns") == stat.st_mtime_ns
            and hit.get("size") == stat.st_size
            and isinstance(hit.get("url"), str)
        ):
            _note_add("thumb_cache_hits", 1)
            return hit["url"]
    return None


def _remember_data_url(cache_key: str, root: str, digest: str, url: str) -> None:
    try:
        stat = os.stat(os.path.join(root, "blobs", digest + ".png"))
    except OSError:
        return
    with _cache_lock:
        _thumb_urls[cache_key] = {"mtime_ns": stat.st_mtime_ns, "size": stat.st_size, "url": url}


def _thumb_bytes_ok(raw: bytes) -> bool:
    return isinstance(raw, bytes) and 0 < len(raw) <= _thumb_limit() and raw.startswith(b"\x89PNG\r\n\x1a\n")


def _version_thumb_url(root: str, version: dict) -> str | None:
    """取出一张激活版本的列表缩略图 data URL。

    职责：优先读库里已有的 ``image.thumb``。没有或读失败时，用全图在宿主里收成小图并按全图 sha256 缓存。
    不把小图写回 ``library.json``，也不改关键帧库格式。失败时返回 None，面板可以再调 ``get_referable_image``。
    参数：``root`` 是提供方数据目录；``version`` 是版本对象。
    返回值：data URL，或 None。
    副作用：可能读 blob、做缩略图。不写库。
    """
    started = time.perf_counter()
    image = version.get("image") if isinstance(version.get("image"), dict) else {}
    thumb = image.get("thumb") if isinstance(image.get("thumb"), dict) else None
    url = None
    if isinstance(thumb, dict):
        digest = thumb.get("sha256")
        blob = thumb.get("blob")
        if isinstance(digest, str) and isinstance(blob, str):
            cached = _cached_data_url(digest, root, digest)
            if cached:
                url = cached
            else:
                try:
                    raw = _read_blob(root, blob, digest)
                except VideoError:
                    raw = b""
                if _thumb_bytes_ok(raw):
                    url = _png_data_url(raw)
                    _remember_data_url(digest, root, digest, url)
    if url is None:
        digest = image.get("sha256")
        blob = image.get("blob")
        if isinstance(digest, str) and isinstance(blob, str):
            gen_key = "gen:" + digest
            cached = _cached_data_url(gen_key, root, digest)
            if cached:
                url = cached
            else:
                try:
                    full = _read_blob(root, blob, digest)
                except VideoError:
                    full = b""
                made = None
                if full:
                    try:
                        made = _png_thumb().thumbnail_png(full)
                    except Exception:
                        made = None
                if isinstance(made, tuple) and made and _thumb_bytes_ok(made[0]):
                    url = _png_data_url(made[0])
                    _remember_data_url(gen_key, root, digest, url)
    _note_add("thumb_ms", (time.perf_counter() - started) * 1000)
    return url


def _attach_list_thumbs(parsed: dict) -> dict:
    """给已授权面板的参考图列表贴上缩略图。

    职责：只在 ``referable_image_preview`` 之后调用。每行最多一张不超过 32 KiB 的小图。
    没有小图的行保持原样，面板可以再按句柄取图。不把 blob、路径或全图像素写进行里。
    参数：``parsed`` 是已经剥过的列表对象。
    返回值：可能带 ``preview: thumb`` 的新对象。
    副作用：读提供方库和缩略图 blob。
    """
    rows = parsed.get("images") if isinstance(parsed.get("images"), list) else None
    if not rows:
        return parsed
    provider = _provider("list_referable_images", required=False)
    if provider is None:
        return parsed
    try:
        root, library = _load_library(provider)
    except VideoError:
        return parsed
    by_handle = {}
    for _scene, _frame, version, row in _iter_images(library, None):
        handle_id = row.get("handle")
        if isinstance(handle_id, str) and isinstance(version, dict):
            by_handle[handle_id] = version
    viewed_rows = []
    attached = 0
    for row in rows:
        if not isinstance(row, dict):
            continue
        item = dict(row)
        version = by_handle.get(item.get("handle"))
        url = _version_thumb_url(root, version) if isinstance(version, dict) else None
        if isinstance(url, str) and url.startswith("data:image/png;base64,"):
            item["preview"] = "thumb"
            item["host_preview"] = True
            item["data_url"] = url
            attached += 1
        viewed_rows.append(item)
    if attached:
        _note_add("preview_count", attached)
    viewed = dict(parsed)
    viewed["images"] = viewed_rows
    return viewed
