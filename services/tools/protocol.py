"""本机跨工具协议。形状由已安装包声明，传输只在宿主进程内。

职责：关键帧工具经 ``library.protocol_ops`` 提供四项能力。场景视频工具经 ``protocol.calls`` 调用。
运行时白名单只读授权记录。``get_referable_image`` 的 ``host_resolution`` 只给宿主定位 PNG。
交给调用方沙箱之前去掉 ``host_resolution``、文案正文、像素、data URL 和 blob 键。
参数：无。本模块没有进程入口。
返回值：无。
副作用：可能读提供方数据目录里的 ``library.json`` 和 blob。不打开网络，不改库文件。
"""

from __future__ import annotations

import hashlib
import json
import os
import re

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
)
CONFIRM_OPS = frozenset({
    "get_referable_image",
    "get_scene_video_copy",
    "run_director_pack",
    "write_video_output",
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
_SCENE_ID = re.compile(r"^sc_[0-9a-f]{32}$")
_BLOB = re.compile(r"^blobs/[0-9a-f]{64}\.png$")
_GRANT = re.compile(r"^od_[0-9a-f]{32}$")

_OP_TEXT = {
    "list_referable_images": "列出可引用的关键帧图。只有句柄、分级和尺寸。",
    "get_referable_image": "按句柄让宿主读取关键帧图。调用方看不到像素。",
    "list_video_copy_scenes": "列出有视频文案的场景。没有文案正文。",
    "get_scene_video_copy": "按句柄读取场景视频文案的分级和各节是否有字。",
    "run_director_pack": "在宿主队列里核对 Director 参考包。字段未验证时不写入。",
    "write_video_output": "把成片写入已授权的输出目录。",
}

# 宿主已经读到的像素和文案。不进入交给沙箱的结果。
_pixels: dict[tuple[str, str], bytes] = {}
_copies: dict[tuple[str, str], dict] = {}

_STRIP_KEYS = frozenset({
    "host_resolution", "blob", "sha256", "data_url", "pixels", "png", "png_base64",
    "base64", "image_bytes", "blob_bytes", "path", "output_dir", "directory",
    "prompt", "video_copy", "simple_prompt", "copy", *VIDEO_COPY_SECTIONS,
})


def host_pixels(provider: str, handle: str) -> bytes | None:
    """宿主侧已经解析的图。

    职责：供以后注入参考图。不交给沙箱。
    参数：``provider`` 是提供方工具名；``handle`` 是版本句柄。
    返回值：PNG 字节。还没读时为 None。
    副作用：无。
    """
    return _pixels.get((provider, handle))


def clear_pixels() -> None:
    """丢掉宿主暂存的像素和文案。

    职责：检查之间清状态。
    参数：无。
    返回值：无。
    副作用：清空进程内缓存。
    """
    _pixels.clear()
    _copies.clear()


def sandbox_result(op: str, result: dict) -> dict:
    """收成调用方沙箱可以看见的协议结果。

    职责：去掉 ``host_resolution``、文案正文、像素、data URL 和 blob 键。
    参数：``op`` 是四个提供方操作之一；``result`` 是宿主读到的对象。
    返回值：新的 dict。
    副作用：不修改 ``result``。
    """
    if op == "list_referable_images":
        rows = result.get("images") if isinstance(result, dict) else None
        return {"images": [_sandbox_image(row) for row in rows or [] if isinstance(row, dict)]}
    if op == "get_referable_image":
        return _sandbox_image(result if isinstance(result, dict) else {})
    if op == "list_video_copy_scenes":
        rows = result.get("scenes") if isinstance(result, dict) else None
        return {"scenes": [_sandbox_scene(row) for row in rows or [] if isinstance(row, dict)]}
    return _sandbox_scene(result if isinstance(result, dict) else {})


def handle(caller: str, message: dict, *, confirm=None, grants_root: str | None = None) -> dict:
    """处理一条本机协议调用。

    职责：接受 JSON-RPC ``tools/list`` / ``tools/call``，也接受包返回的 ``protocol`` 信封。
    调用方能调哪些名字，只看授权记录里的 ``calls``。提供方只看授权记录里的 ``protocol_ops``。
    参数：``caller`` 是调用方工具名；``message`` 是请求；``confirm`` 是确认；``grants_root`` 是授权目录。
    返回值：JSON-RPC 响应。``content`` 只有去掉宿主字段之后的文本。
    副作用：可能读提供方库、占队列、写已授权目录。
    """
    message_id = message.get("id") if isinstance(message, dict) else None
    op_name = ""
    try:
        if not isinstance(message, dict):
            raise VideoError("request_invalid", "协议消息必须是对象。")
        op_name, arguments = _unpack(message)
        if op_name == "tools/list":
            return _ok(message_id, {"tools": _listed(caller)})
        if op_name not in IMPLEMENTED:
            raise VideoError("protocol_not_implemented", "这项协议能力没有实现。")
        _require_call(caller, op_name)
        if _forbidden_argument(arguments):
            raise VideoError("path_forbidden", "协议参数里不能带路径、像素或文案。")
        if op_name in CONFIRM_OPS and not output_grant.confirmed(confirm, op_name):
            raise VideoError("confirm_required", "这次协议调用需要确认。")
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
    out = []
    for name in PROVIDER_OPS + HOST_OPS:
        if name not in allowed:
            continue
        if name in PROVIDER_OPS and _provider(name, required=False) is None:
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
    return out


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
    if name not in _call_names(caller):
        raise VideoError("protocol_not_granted", "这项协议能力没有授权。重新安装并勾选之后才会生效。")


def _provider(op: str, required: bool = True):
    """哪个已安装工具的授权记录提供这项能力。

    职责：只看 ``library.protocol_ops``。名为 keyframe_manager 的提供方优先。
    参数：``op`` 是操作名；``required`` 为假时找不到就返回 None。
    返回值：工具包，或 None。
    副作用：可能读授权记录。找不到且 ``required`` 时抛 ``VideoError``。
    """
    from services.tools import packs

    found = []
    for pack in packs.discover():
        if op in packs.authorized_library(pack)["protocol_ops"]:
            found.append(pack)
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
        if key in _STRIP_KEYS or key == "host_resolution":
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
    return "data:image" in text or "iVBORw0KGgo" in text or "host_resolution" in text


def _dispatch(caller: str, name: str, arguments: dict, grants_root: str | None):
    """执行已经授权的一项。

    职责：四项关键帧能力由宿主读库。跑包和写目录走宿主队列和授权目录。
    参数：``caller`` 是调用方；``name`` 是操作名；``arguments`` 是参数；``grants_root`` 是授权目录。
    返回值：宿主侧对象。提供方结果随后还会再剥一层。
    副作用：见各项。
    """
    del caller
    if name in PROVIDER_OPS:
        return _provider_op(_provider(name), name, arguments)
    if name == "run_director_pack":
        return _run_director(arguments, grants_root)
    if name == "write_video_output":
        return _write_output(arguments, grants_root)
    raise VideoError("protocol_not_implemented", "这项协议能力没有实现。")


def _load_library(pack) -> tuple[str, dict]:
    """宿主读取提供方的 library.json。

    职责：不调用提供方沙箱，也不把文件交给调用方。
    参数：``pack`` 是提供方。
    返回值：数据目录和库对象。
    副作用：读文件。不写回。
    """
    from services.tools import sandbox

    root = sandbox.pack_data_dir(pack.name)
    if not root:
        raise VideoError("library_unreadable", "提供方的库读不出来。")
    path = os.path.join(root, "library.json")
    try:
        with open(path, encoding="utf-8") as handle_io:
            data = json.load(handle_io)
    except (OSError, ValueError) as exc:
        raise VideoError("library_unreadable", "提供方的库读不出来。") from exc
    if not isinstance(data, dict) or data.get("schema") != LIBRARY_SCHEMA:
        raise VideoError("library_unreadable", "提供方的库读不出来。")
    return root, data


def _image_row(scene_id: str, keyframe: dict, version: dict) -> dict | None:
    """已生成的版本收成可引用图。

    职责：分级按现有图报告为 general。不带 blob，不带提示词。
    参数：``scene_id``、``keyframe``、``version`` 来自库。
    返回值：可引用时为新 dict。否则 None。
    副作用：无。
    """
    if not isinstance(version, dict) or version.get("status") != "generated":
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
        "rating": IMAGE_RATING,
        "ready": True,
        "width": image.get("width"),
        "height": image.get("height"),
        "scene_id": scene_id,
        "keyframe_id": keyframe.get("id"),
        "artifact_id": image.get("artifact_id"),
        "active": keyframe.get("active_version_id") == handle_id,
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
    if scene_filter is not None:
        if scene_filter not in scenes:
            raise VideoError("handle_invalid", "找不到场景。")
        order = [scene_filter]
    for scene_id in order:
        scene = scenes.get(scene_id)
        if not isinstance(scene, dict):
            continue
        for frame_id in scene.get("keyframe_ids") or []:
            frame = keyframes.get(frame_id)
            if not isinstance(frame, dict):
                continue
            for version_id in frame.get("version_ids") or []:
                version = versions.get(version_id)
                row = _image_row(scene_id, frame, version if isinstance(version, dict) else {})
                if row is not None and isinstance(version, dict):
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
        return {"images": images}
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
            _pixels[(pack.name, handle_id)] = payload
            row["host_resolution"] = {"blob": blob, "sha256": digest}
            return row
        raise VideoError("handle_invalid", "这张图还不能引用。")
    if name == "list_video_copy_scenes":
        return {"scenes": _copy_scenes(library)}
    handle_id = arguments.get("handle")
    if not isinstance(handle_id, str) or _SCENE_ID.fullmatch(handle_id) is None:
        raise VideoError("handle_invalid", "场景句柄不正确。")
    for row in _copy_scenes(library, include_text=True):
        if row.get("handle") != handle_id:
            continue
        _copies[(pack.name, handle_id)] = {
            key: row.get(key) for key in VIDEO_COPY_SECTIONS if isinstance(row.get(key), str)
        }
        return row
    raise VideoError("handle_invalid", "这个场景没有视频文案。")


def _copy_scenes(library: dict, include_text: bool = False) -> list[dict]:
    """有视频文案的场景。

    职责：文案是场景上的对象，含分级和六节。列表默认只有各节是否有字。
    参数：``library`` 是库；``include_text`` 为真时宿主结果带六节正文。
    返回值：场景行。
    副作用：无。
    """
    scenes = library.get("scenes") if isinstance(library.get("scenes"), dict) else {}
    order = library.get("scene_ids") if isinstance(library.get("scene_ids"), list) else []
    rows = []
    for scene_id in order:
        scene = scenes.get(scene_id)
        if not isinstance(scene, dict) or not isinstance(scene_id, str):
            continue
        copy = scene.get("video_copy")
        if not isinstance(copy, dict):
            continue
        rating = known_rating(copy.get("rating")) or "general"
        flags = {}
        texts = {}
        for key in VIDEO_COPY_SECTIONS:
            text = copy.get(key)
            present = isinstance(text, str) and bool(text.strip())
            flags[key] = present
            if isinstance(text, str):
                texts[key] = text
        if not any(flags.values()):
            continue
        row = {"handle": scene_id, "rating": rating, "sections": flags}
        if include_text:
            row.update(texts)
        rows.append(row)
    return rows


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
        with open(path, "rb") as handle_io:
            payload = handle_io.read()
    except OSError as exc:
        raise VideoError("blob_unreadable", "关键帧图读不出来。") from exc
    if hashlib.sha256(payload).hexdigest() != digest:
        raise VideoError("blob_unreadable", "关键帧图读不出来。")
    return payload


def _sandbox_image(row: dict) -> dict:
    """沙箱可以留下的图片元数据。

    职责：只留句柄、分级、是否就绪、尺寸和所属 id。
    参数：``row`` 是宿主侧的一行。
    返回值：新的 dict。
    副作用：无。
    """
    rating = known_rating(row.get("rating")) or IMAGE_RATING
    return {
        "handle": row.get("handle"),
        "rating": rating,
        "ready": row.get("ready") is True,
        "width": row.get("width"),
        "height": row.get("height"),
        "scene_id": row.get("scene_id"),
        "keyframe_id": row.get("keyframe_id"),
        "artifact_id": row.get("artifact_id"),
        "active": row.get("active") is True,
    }


def _sandbox_scene(row: dict) -> dict:
    """沙箱可以留下的场景元数据。

    职责：只留句柄、分级和六节是否有字。
    参数：``row`` 是宿主侧的一行，可能带六节正文。
    返回值：新的 dict。
    副作用：无。
    """
    rating = known_rating(row.get("rating")) or "general"
    sections = row.get("sections") if isinstance(row.get("sections"), dict) else {}
    if not sections:
        sections = {
            key: bool(isinstance(row.get(key), str) and row.get(key).strip())
            for key in VIDEO_COPY_SECTIONS
        }
    return {
        "handle": row.get("handle"),
        "rating": ink(rating),
        "sections": {key: bool(sections.get(key)) for key in VIDEO_COPY_SECTIONS},
    }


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
