"""宿主持有的本地参考图。

职责：把用户用系统对话框选中的 PNG / JPEG / WebP 收成 PNG，按内容 sha256 去重，
登记 ``ri_`` 句柄。路径和原始字节只留在宿主进程。面板只看见句柄、无路径文件名、
分级和不超过 32 KiB 的缩略图 data URL。
参数：无。本模块没有进程入口。
返回值：无。
副作用：在宿主数据目录写入索引、PNG blob 和缩略图。不打开网络。
"""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import os
import re
import threading
import time
import uuid

from services.tools.video_host import VideoError, known_rating

HANDLE_RE = re.compile(r"^ri_[0-9a-f]{32}$")
_SCHEMA = "mas.local_refs/1"
_MAX_FILE_BYTES = 16 * 1024 * 1024
_MAX_BATCH = 16
_MAX_EDGE_PX = 8192
_MAX_PIXELS = 4_000_000
_THUMB_MAX_BYTES = 32 * 1024
_ALLOWED_EXT = frozenset({".png", ".jpg", ".jpeg", ".webp"})
_PNG_SIG = b"\x89PNG\r\n\x1a\n"
_JPEG_SIG = b"\xff\xd8\xff"
_lock = threading.Lock()
_index: dict[str, dict] = {}
_by_sha: dict[str, str] = {}
_loaded_root: str | None = None
_thumb_urls: dict[str, str] = {}
_png_thumb_mod = None
_pillow = None
_pillow_checked = False


def max_batch() -> int:
    """一次导入最多几张。

    职责：给选择和导入共用同一个上限。
    参数：无。
    返回值：张数。
    副作用：无。
    """
    return _MAX_BATCH


def reset_for_tests() -> None:
    """丢掉内存里的索引和缩略图缓存。

    职责：检查之间使用。不删磁盘上的图，除非调用方自己换了数据目录。
    参数：无。
    返回值：无。
    副作用：清空进程内缓存，下次再从磁盘读。
    """
    global _loaded_root
    with _lock:
        _index.clear()
        _by_sha.clear()
        _thumb_urls.clear()
        _loaded_root = None


def list_meta() -> list[dict]:
    """列出已经保存的本地参考图，不含缩略图。

    职责：给协议列表和沙箱视图用。没有路径，没有像素。
    参数：无。
    返回值：按创建时间排列的元数据。
    副作用：可能读索引文件。
    """
    with _lock:
        _load_locked()
        items = list(_index.values())
    items.sort(key=lambda item: (item.get("created_at") or 0, item.get("handle") or ""))
    return [_public_meta(item) for item in items]


def list_panel() -> list[dict]:
    """列出给面板看的本地参考图，带宿主缩略图。

    职责：复用已经编好的 data URL。不在每次列表时重新解码全图。
    参数：无。
    返回值：含 ``data_url``、``preview``、``host_preview`` 的行。
    副作用：可能读缓存的缩略图文件。
    """
    rows = []
    for meta in list_meta():
        item = dict(meta)
        url = thumb_data_url(meta["handle"])
        if isinstance(url, str) and url.startswith("data:image/png;base64,"):
            item["preview"] = "thumb"
            item["host_preview"] = True
            item["data_url"] = url
        rows.append(item)
    return rows


def import_paths(paths) -> dict:
    """把宿主已经选中的文件导入本地参考图库。

    职责：逐个校验、转成 PNG、按 sha256 去重。失败的文件进入 ``skipped``。
    路径不写进返回值。
    参数：``paths`` 是宿主路径列表。
    返回值：``images`` 和可选 ``skipped``。
    副作用：可能写 blob、缩略图和索引。
    """
    if not isinstance(paths, (list, tuple)):
        raise VideoError("request_invalid", "还没有选择。")
    chosen = [item for item in paths if isinstance(item, str) and item.strip()]
    if not chosen:
        raise VideoError("request_invalid", "还没有选择。")
    images = []
    skipped = []
    seen_handles = set()
    extra = chosen[_MAX_BATCH:]
    for path in extra:
        skipped.append({"display_name": _safe_name(path), "reason": "too_many"})
    for path in chosen[:_MAX_BATCH]:
        name = _safe_name(path)
        try:
            row = _import_one(path, name)
        except VideoError as exc:
            skipped.append({"display_name": name, "reason": _skip_reason(exc)})
            continue
        handle = row["handle"]
        if handle in seen_handles:
            continue
        seen_handles.add(handle)
        images.append(row)
    result = {"images": images}
    if skipped:
        result["skipped"] = skipped
    return result


def load_png(handle: str) -> tuple[bytes, int, int]:
    """按 ``ri_`` 句柄读取已经保存的 PNG。

    职责：核对 sha256。找不到或坏了就失败。
    参数：``handle`` 是 ``ri_`` 句柄。
    返回值：``(字节, 宽, 高)``。
    副作用：可能读 blob。
    """
    if not isinstance(handle, str) or HANDLE_RE.fullmatch(handle) is None:
        raise VideoError("images_not_ready", "所选图片尚未全部就绪。")
    with _lock:
        _load_locked()
        meta = _index.get(handle)
        root = _root_locked()
    if not isinstance(meta, dict) or not root:
        raise VideoError("images_not_ready", "所选图片尚未全部就绪。")
    digest = meta.get("sha256")
    if not isinstance(digest, str) or len(digest) != 64:
        raise VideoError("images_not_ready", "所选图片尚未全部就绪。")
    path = os.path.join(root, "blobs", digest + ".png")
    try:
        with open(path, "rb") as handle_io:
            raw = handle_io.read()
    except OSError as exc:
        raise VideoError("images_not_ready", "所选图片尚未全部就绪。") from exc
    if hashlib.sha256(raw).hexdigest() != digest or not raw.startswith(_PNG_SIG):
        raise VideoError("images_not_ready", "所选图片尚未全部就绪。")
    width = meta.get("width")
    height = meta.get("height")
    if not isinstance(width, int) or not isinstance(height, int) or width < 1 or height < 1:
        width, height = _png_size(raw)
    return raw, width, height


def thumb_data_url(handle: str) -> str | None:
    """取出一张本地参考图的缩略图 data URL。

    职责：先看内存缓存，再读已经写好的小图。没有小图时才从全图现做并写回。
    参数：``handle`` 是 ``ri_`` 句柄。
    返回值：data URL，或 None。
    副作用：可能读文件；缺缩略图时写一张。
    """
    if not isinstance(handle, str) or HANDLE_RE.fullmatch(handle) is None:
        return None
    with _lock:
        cached = _thumb_urls.get(handle)
        if isinstance(cached, str):
            return cached
        _load_locked()
        meta = dict(_index.get(handle) or {})
        root = _root_locked()
    if not meta or not root:
        return None
    digest = meta.get("sha256")
    if not isinstance(digest, str):
        return None
    thumb_path = os.path.join(root, "thumbs", digest + ".png")
    raw = _read_thumb(thumb_path)
    if raw is None:
        try:
            full, _width, _height = load_png(handle)
        except VideoError:
            return None
        made = _make_thumb(full)
        if made is None:
            return None
        raw = made
        _write_bytes(thumb_path, raw)
    url = "data:image/png;base64," + base64.b64encode(raw).decode("ascii")
    with _lock:
        _thumb_urls[handle] = url
    return url


def referenced_handles() -> set[str]:
    """当前任务表里还在引用的 ``ri_`` 句柄。

    职责：清理前核对。不改任务。
    参数：无。
    返回值：句柄集合。
    副作用：可能读任务文件。
    """
    from services.tools import video_tasks

    return video_tasks.referenced_image_handles(prefix="ri_")


def delete_if_unreferenced(handle: str) -> bool:
    """没有任务引用时才删掉一张本地参考图。

    职责：仍被任务引用就拒绝。没有界面入口。
    参数：``handle`` 是 ``ri_`` 句柄。
    返回值：删掉了为 True。还在引用或找不到为 False。
    副作用：可能删 blob、缩略图并写索引。同一 sha256 仍被别的句柄使用时保留文件。
    """
    if not isinstance(handle, str) or HANDLE_RE.fullmatch(handle) is None:
        return False
    if handle in referenced_handles():
        return False
    with _lock:
        _load_locked()
        meta = _index.pop(handle, None)
        if not isinstance(meta, dict):
            return False
        digest = meta.get("sha256")
        if isinstance(digest, str) and _by_sha.get(digest) == handle:
            _by_sha.pop(digest, None)
        _thumb_urls.pop(handle, None)
        still_used = isinstance(digest, str) and digest in _by_sha
        root = _root_locked()
        _save_locked()
    if root and isinstance(digest, str) and not still_used:
        _remove_file(os.path.join(root, "blobs", digest + ".png"))
        _remove_file(os.path.join(root, "thumbs", digest + ".png"))
    return True


def pillow_available() -> bool:
    """当前环境能不能用 Pillow 解码 JPEG / WebP。

    职责：给检查和说明用。
    参数：无。
    返回值：能导入 Pillow 时为 True。
    副作用：第一次调用时尝试导入。
    """
    return _pillow_mod() is not None


def _import_one(path: str, name: str) -> dict:
    real = os.path.realpath(path)
    if not os.path.isfile(real):
        raise VideoError("request_invalid", "选定的图片不存在。")
    ext = os.path.splitext(real)[1].lower()
    if ext not in _ALLOWED_EXT:
        raise VideoError("request_invalid", "只接受 PNG、JPEG 和 WebP。")
    try:
        size = os.path.getsize(real)
    except OSError as exc:
        raise VideoError("request_invalid", "图片读不出来。") from exc
    if size <= 0 or size > _MAX_FILE_BYTES:
        raise VideoError("image_too_large", "图片太大。")
    try:
        with open(real, "rb") as handle_io:
            raw = handle_io.read(_MAX_FILE_BYTES + 1)
    except OSError as exc:
        raise VideoError("request_invalid", "图片读不出来。") from exc
    if len(raw) > _MAX_FILE_BYTES:
        raise VideoError("image_too_large", "图片太大。")
    png, width, height = _to_png(raw, ext)
    digest = hashlib.sha256(png).hexdigest()
    thumb = _make_thumb(png)
    if thumb is None:
        raise VideoError("request_invalid", "图片无法做成缩略图。")
    with _lock:
        _load_locked()
        existing = _by_sha.get(digest)
        if isinstance(existing, str) and existing in _index:
            row = _panel_row_locked(existing)
            return row
        root = _root_locked()
        if not root:
            raise VideoError("request_invalid", "本地参考图还不能保存。")
        handle = "ri_" + uuid.uuid4().hex
        meta = {
            "handle": handle,
            "display_name": name,
            "rating": "general",
            "width": width,
            "height": height,
            "sha256": digest,
            "bytes": len(png),
            "created_at": int(time.time()),
        }
        _write_bytes(os.path.join(root, "blobs", digest + ".png"), png)
        _write_bytes(os.path.join(root, "thumbs", digest + ".png"), thumb)
        _index[handle] = meta
        _by_sha[digest] = handle
        _save_locked()
        url = "data:image/png;base64," + base64.b64encode(thumb).decode("ascii")
        _thumb_urls[handle] = url
        return _panel_row_locked(handle)


def _panel_row_locked(handle: str) -> dict:
    meta = _index[handle]
    row = _public_meta(meta)
    url = _thumb_urls.get(handle)
    if not isinstance(url, str):
        digest = meta.get("sha256")
        root = _root_locked()
        raw = _read_thumb(os.path.join(root, "thumbs", digest + ".png")) if root and isinstance(digest, str) else None
        if raw is not None:
            url = "data:image/png;base64," + base64.b64encode(raw).decode("ascii")
            _thumb_urls[handle] = url
    if isinstance(url, str):
        row["preview"] = "thumb"
        row["host_preview"] = True
        row["data_url"] = url
    return row


def _public_meta(meta: dict) -> dict:
    rating = known_rating(meta.get("rating")) or "general"
    name = meta.get("display_name")
    if not isinstance(name, str) or not name or "/" in name or "\\" in name or ".." in name:
        name = "image.png"
    return {
        "handle": meta.get("handle"),
        "display_name": name[:80],
        "rating": rating,
        "width": meta.get("width"),
        "height": meta.get("height"),
    }


def _to_png(raw: bytes, ext: str) -> tuple[bytes, int, int]:
    if raw.startswith(_PNG_SIG) or ext == ".png":
        decoded = _decode_png(raw)
        if decoded is not None:
            return decoded
        converted = _decode_with_pillow(raw)
        if converted is not None:
            return converted
        raise VideoError("request_invalid", "PNG 读不出来。")
    if raw.startswith(_JPEG_SIG) or ext in (".jpg", ".jpeg") or ext == ".webp" or raw[:4] == b"RIFF":
        converted = _decode_with_pillow(raw)
        if converted is not None:
            return converted
        if _pillow_mod() is None:
            raise VideoError("decoder_unavailable", "当前环境不能解码 JPEG 或 WebP。")
        raise VideoError("request_invalid", "图片读不出来。")
    raise VideoError("request_invalid", "只接受 PNG、JPEG 和 WebP。")


def _decode_png(raw: bytes) -> tuple[bytes, int, int] | None:
    thumb = _png_thumb()
    decoded = thumb.decode_rgb(raw)
    if decoded is None:
        if raw.startswith(_PNG_SIG) and len(raw) >= 24:
            try:
                width, height = _png_size(raw)
            except VideoError:
                return None
            if not _size_ok(width, height):
                raise VideoError("image_too_large", "图片尺寸太大。")
        return None
    rgb, width, height = decoded
    if not _size_ok(width, height):
        raise VideoError("image_too_large", "图片尺寸太大。")
    encoded = thumb._encode_rgb(rgb, width, height)
    return encoded, width, height


def _decode_with_pillow(raw: bytes) -> tuple[bytes, int, int] | None:
    image_mod = _pillow_mod()
    if image_mod is None:
        return None
    from io import BytesIO

    try:
        with image_mod.open(BytesIO(raw)) as picture:
            picture.load()
            width, height = picture.size
            if not _size_ok(width, height):
                raise VideoError("image_too_large", "图片尺寸太大。")
            converted = picture.convert("RGB")
            rgb = converted.tobytes()
    except VideoError:
        raise
    except Exception:
        return None
    encoded = _png_thumb()._encode_rgb(rgb, width, height)
    return encoded, width, height


def _make_thumb(png: bytes) -> bytes | None:
    try:
        made = _png_thumb().thumbnail_png(png)
    except Exception:
        return None
    if not isinstance(made, tuple) or not made:
        return None
    raw = made[0]
    if not isinstance(raw, bytes) or not raw.startswith(_PNG_SIG) or len(raw) > _thumb_limit():
        return None
    return raw


def _size_ok(width, height) -> bool:
    if not isinstance(width, int) or not isinstance(height, int):
        return False
    if width < 1 or height < 1 or width > _MAX_EDGE_PX or height > _MAX_EDGE_PX:
        return False
    return width * height <= _MAX_PIXELS


def _png_size(raw: bytes) -> tuple[int, int]:
    if not isinstance(raw, bytes) or len(raw) < 24 or raw[:8] != _PNG_SIG or raw[12:16] != b"IHDR":
        raise VideoError("request_invalid", "PNG 读不出来。")
    width = int.from_bytes(raw[16:20], "big")
    height = int.from_bytes(raw[20:24], "big")
    if width <= 0 or height <= 0:
        raise VideoError("request_invalid", "图片尺寸无效。")
    return width, height


def _safe_name(path: str) -> str:
    from services.tools.host_choice import display_name

    name = display_name(path) if isinstance(path, str) else ""
    return name or "image"


def _skip_reason(exc: VideoError) -> str:
    code = exc.code if isinstance(exc.code, str) else "request_invalid"
    if code in ("image_too_large", "decoder_unavailable", "request_invalid"):
        return code
    return "request_invalid"


def _data_dir() -> str | None:
    from services.tools import sandbox

    base = sandbox.DATA_DIR or os.environ.get("MAS_DATA_DIR")
    if not base:
        return None
    return os.path.realpath(base)


def _root_locked() -> str | None:
    base = _data_dir()
    if not base:
        return None
    return os.path.join(base, "local_refs")


def _index_path(root: str) -> str:
    return os.path.join(root, "index.json")


def _load_locked() -> None:
    global _loaded_root
    root = _root_locked()
    if root and _loaded_root == root:
        return
    _index.clear()
    _by_sha.clear()
    _thumb_urls.clear()
    _loaded_root = root
    if not root:
        return
    path = _index_path(root)
    if not os.path.isfile(path):
        return
    try:
        with open(path, encoding="utf-8") as handle_io:
            data = json.load(handle_io)
    except (OSError, ValueError):
        return
    if not isinstance(data, dict) or data.get("schema") != _SCHEMA:
        return
    rows = data.get("images")
    if not isinstance(rows, list):
        return
    for item in rows:
        if not isinstance(item, dict):
            continue
        handle = item.get("handle")
        digest = item.get("sha256")
        if not isinstance(handle, str) or HANDLE_RE.fullmatch(handle) is None:
            continue
        if not isinstance(digest, str) or len(digest) != 64:
            continue
        _index[handle] = {
            "handle": handle,
            "display_name": item.get("display_name") if isinstance(item.get("display_name"), str) else "image.png",
            "rating": known_rating(item.get("rating")) or "general",
            "width": item.get("width") if isinstance(item.get("width"), int) else 0,
            "height": item.get("height") if isinstance(item.get("height"), int) else 0,
            "sha256": digest,
            "bytes": item.get("bytes") if isinstance(item.get("bytes"), int) else 0,
            "created_at": item.get("created_at") if isinstance(item.get("created_at"), int) else 0,
        }
        _by_sha[digest] = handle


def _save_locked() -> None:
    root = _root_locked()
    if not root:
        return
    os.makedirs(os.path.join(root, "blobs"), exist_ok=True)
    os.makedirs(os.path.join(root, "thumbs"), exist_ok=True)
    payload = {"schema": _SCHEMA, "images": list(_index.values())}
    path = _index_path(root)
    temporary = path + ".tmp"
    with open(temporary, "w", encoding="utf-8") as handle_io:
        json.dump(payload, handle_io, ensure_ascii=False)
        handle_io.flush()
        os.fsync(handle_io.fileno())
    os.replace(temporary, path)


def _write_bytes(path: str, raw: bytes) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temporary = path + ".tmp"
    with open(temporary, "wb") as handle_io:
        handle_io.write(raw)
        handle_io.flush()
        os.fsync(handle_io.fileno())
    os.replace(temporary, path)


def _read_thumb(path: str) -> bytes | None:
    try:
        size = os.path.getsize(path)
    except OSError:
        return None
    if size <= 0 or size > _thumb_limit():
        return None
    try:
        with open(path, "rb") as handle_io:
            raw = handle_io.read()
    except OSError:
        return None
    if not raw.startswith(_PNG_SIG) or len(raw) > _thumb_limit():
        return None
    return raw


def _remove_file(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        return


def _png_thumb():
    global _png_thumb_mod
    if _png_thumb_mod is not None:
        return _png_thumb_mod
    path = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "apps", "web", "png_thumb.py"))
    spec = importlib.util.spec_from_file_location("mas_png_thumb_local_refs", path)
    if spec is None or spec.loader is None:
        raise VideoError("request_invalid", "图片读不出来。")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    _png_thumb_mod = module
    return module


def _thumb_limit() -> int:
    try:
        return int(_png_thumb().THUMB_MAX_BYTES)
    except Exception:
        return _THUMB_MAX_BYTES


def _pillow_mod():
    global _pillow, _pillow_checked
    if _pillow_checked:
        return _pillow
    _pillow_checked = True
    try:
        from PIL import Image

        _pillow = Image
    except Exception:
        _pillow = None
    return _pillow
