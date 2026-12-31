"""宿主把用户选中的本地图片导入成关键帧。

职责：路径和原图像素只留在宿主进程。确认后读取图片、抽出提示词和 workflow 参数，
再调用工具包授权的 ``import_keyframe``。返回值没有路径，也没有原图字节。
参数：无。本模块没有进程入口。
返回值：无。
副作用：可能读本地图片，并调用工具包 library。每次导入记审计。
"""

from __future__ import annotations

import base64
import os
import re

from services.tools.video_host import VideoError

_SCENE_ID = re.compile(r"^sc_[0-9a-f]{32}$")
_MAX_BATCH = 16


def fulfill(pack, app, request: dict, *, confirm, host_path, host_choice, request_body=None) -> dict:
    """完成一次关键帧图片导入。

    职责：必须已确认，且授权 ``host_ops`` 含 ``import_keyframe``。多张图按顺序导入并串联 revision。
    超过 ``_MAX_BATCH`` 张时整批拒绝，一张都不写入。
    参数：``pack`` / ``app`` 是当前工具和宿主；``request`` 是沙箱信封；``request_body`` 是面板原文。
    返回值：``revision`` 和 ``imported``。没有路径。
    副作用：取走一次性选择号，读图片，调用工具包。
    """
    from services.tools import host_choice as choices
    from services.tools import output_grant, packs

    body = request_body if isinstance(request_body, dict) else {}
    scene_id = request.get("scene_id") if isinstance(request, dict) else None
    if not isinstance(scene_id, str) or not scene_id:
        scene_id = body.get("scene_id")
    revision = request.get("revision") if isinstance(request, dict) and "revision" in request else body.get("revision")
    if confirm is not True:
        output_grant.audit("output.grant", op="pick_keyframe_images", ok=False, error_code="confirm_required")
        return {"error": {"code": "confirm_required", "message": "这次选择需要确认。"}}
    lists = packs.authorized_library(pack)
    if "import_keyframe" not in (lists.get("host_ops") or []):
        output_grant.audit("output.grant", op="pick_keyframe_images", ok=False, error_code="host_only")
        return {"error": {"code": "host_only", "message": "这个操作只能由宿主调用。"}}
    if not isinstance(scene_id, str) or _SCENE_ID.fullmatch(scene_id) is None:
        output_grant.audit("output.grant", op="pick_keyframe_images", ok=False, error_code="handle_invalid")
        return {"error": {"code": "handle_invalid", "message": "场景句柄不正确。"}}
    paths = choices.take_many(host_choice) if host_choice else None
    if not paths and isinstance(host_path, str) and host_path.strip():
        paths = [host_path.strip()]
    if not paths:
        output_grant.audit("output.grant", op="pick_keyframe_images", ok=False, error_code="request_invalid")
        return {"error": {"code": "request_invalid", "message": "还没有选择。"}}
    if len(paths) > _MAX_BATCH:
        output_grant.audit("output.grant", op="pick_keyframe_images", ok=False, error_code="request_invalid")
        return {"error": {"code": "request_invalid", "message": f"单次最多导入 {_MAX_BATCH} 张关键帧图片，你选择了 {len(paths)} 张，请分批导入。"}}
    imported = []
    latest = revision if isinstance(revision, int) and not isinstance(revision, bool) else None
    try:
        for path in paths:
            item, latest = _import_one(pack, app, path, scene_id, latest)
            imported.append(item)
    except VideoError as exc:
        output_grant.audit("output.grant", op="pick_keyframe_images", ok=False, error_code=exc.code)
        return {"error": {"code": exc.code, "message": exc.message}}
    if not imported:
        output_grant.audit("output.grant", op="pick_keyframe_images", ok=False, error_code="request_invalid")
        return {"error": {"code": "request_invalid", "message": "还没有选择。"}}
    output_grant.audit("output.grant", op="pick_keyframe_images", ok=True, bytes=len(imported))
    return {"revision": latest, "imported": imported}


def _import_one(pack, app, path: str, scene_id: str, revision):
    prepared = _prepare_image(path)
    payload = {
        "scene_id": scene_id,
        "title": prepared["title"],
        "prompt": prepared["prompt"],
        "model": prepared["model"],
        "lora": prepared["lora"],
        "lora_stack": prepared["lora_stack"],
        "steps": prepared["steps"],
        "latent": prepared["latent"],
        "seed": prepared["seed"],
        "image_b64": prepared["image_b64"],
        "thumb_b64": prepared["thumb_b64"],
        "image_width": prepared["image_width"],
        "image_height": prepared["image_height"],
        "thumb_width": prepared["thumb_width"],
        "thumb_height": prepared["thumb_height"],
        "metadata_found": prepared["metadata_found"],
    }
    if isinstance(revision, int) and not isinstance(revision, bool):
        payload["revision"] = revision
    import chat_run

    result = chat_run._library_call(pack, app, "import_keyframe", payload, revision=payload.get("revision"))
    if not isinstance(result, dict) or result.get("ok") is False or isinstance(result.get("error"), dict):
        error = result.get("error") if isinstance(result, dict) and isinstance(result.get("error"), dict) else {}
        raise VideoError(str(error.get("code") or "tool_error"), str(error.get("message") or "关键帧没有导入。"))
    latest = result.get("revision")
    if not isinstance(latest, int) or isinstance(latest, bool):
        latest = revision
    item = {
        "keyframe": _pathless(result.get("keyframe")),
        "version": _pathless(result.get("version")),
        "metadata_found": prepared["metadata_found"] is True,
    }
    return item, latest


def _prepare_image(path: str) -> dict:
    from services.tools import host_choice, image_meta, local_refs

    if not isinstance(path, str) or not path.strip() or not os.path.isfile(path):
        raise VideoError("request_invalid", "选定的图片不存在。")
    name = host_choice.display_name(path)
    if not name:
        raise VideoError("path_forbidden", "选择结果没有可以显示的名字。")
    ext = os.path.splitext(path)[1].lower()
    if ext not in local_refs._ALLOWED_EXT:
        raise VideoError("request_invalid", "只接受 PNG、JPEG 和 WebP。")
    try:
        size = os.path.getsize(path)
    except OSError as exc:
        raise VideoError("request_invalid", "图片读不出来。") from exc
    if size <= 0 or size > local_refs._MAX_FILE_BYTES:
        raise VideoError("image_too_large", "图片太大。")
    try:
        with open(path, "rb") as handle:
            raw = handle.read(local_refs._MAX_FILE_BYTES + 1)
    except OSError as exc:
        raise VideoError("request_invalid", "图片读不出来。") from exc
    if len(raw) > local_refs._MAX_FILE_BYTES:
        raise VideoError("image_too_large", "图片太大。")
    png, width, height = local_refs._to_png(raw, ext)
    thumb = local_refs._make_thumb(png)
    if thumb is None:
        raise VideoError("request_invalid", "图片无法做成缩略图。")
    thumb_w, thumb_h = local_refs._png_size(thumb)
    meta = image_meta.extract_generation(raw, width=width, height=height)
    title = os.path.splitext(name)[0].strip() or name
    if "/" in title or "\\" in title or ".." in title:
        title = "keyframe"
    latent = meta.get("latent") if isinstance(meta.get("latent"), dict) else None
    if not isinstance(latent, dict) or not isinstance(latent.get("width"), int) or not isinstance(latent.get("height"), int):
        latent = {"width": width, "height": height}
    return {
        "title": title[:80],
        "prompt": meta.get("prompt") if isinstance(meta.get("prompt"), str) else "",
        "model": meta.get("model") if isinstance(meta.get("model"), dict) else {"mode": "inherit"},
        "lora": meta.get("lora") if isinstance(meta.get("lora"), dict) else {"mode": "off"},
        "lora_stack": meta.get("lora_stack") if isinstance(meta.get("lora_stack"), list) else [],
        "steps": meta.get("steps") if isinstance(meta.get("steps"), int) and not isinstance(meta.get("steps"), bool) else None,
        "latent": {"width": int(latent["width"]), "height": int(latent["height"])},
        "seed": meta.get("seed") if isinstance(meta.get("seed"), int) and not isinstance(meta.get("seed"), bool) else None,
        "image_b64": base64.b64encode(png).decode("ascii"),
        "thumb_b64": base64.b64encode(thumb).decode("ascii"),
        "image_width": width,
        "image_height": height,
        "thumb_width": thumb_w,
        "thumb_height": thumb_h,
        "metadata_found": meta.get("metadata_found") is True,
    }


def _pathless(value):
    """去掉结果里的路径、像素和 base64。"""
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            if key in {
                "path", "host_path", "image_b64", "thumb_b64", "png", "pixels", "data_url",
                "blob_bytes", "directory",
            }:
                continue
            if isinstance(item, str) and ("/" in item or "\\" in item or item.startswith("data:")):
                continue
            out[key] = _pathless(item)
        return out
    if isinstance(value, list):
        return [_pathless(item) for item in value]
    return value
