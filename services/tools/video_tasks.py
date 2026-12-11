"""宿主持有的出视频任务包。

职责：任务是普通宿主资源，不进关键帧库，也不进调用方沙箱的库文件。
工具经本机协议创建、读取、更新、列出、删除和入队。
入队核对通过后立刻标成 queued，上传和提交在后台进行。参考包不能入队。
参数：无。本模块没有进程入口。
返回值：无。
副作用：在宿主数据目录写入任务记录，并可能启动后台跑图。
"""

from __future__ import annotations

import json
import os
import re
import secrets
import threading
import uuid

from services.tools.video_host import VideoError

_SCHEMA = "mas.video_task/1"
_ID = "vt_"
_IMAGE = re.compile(r"^ver_[0-9a-f]{32}$")
_SEGMENT = re.compile(r"^(?:vs|sg|sc)_[0-9a-f]{32}$")
_GRANT = re.compile(r"^od_[0-9a-f]{32}$")
_GRAPH = re.compile(r"^ag_[0-9a-f]{32}$")
_lock = threading.Lock()
_tasks: dict[str, dict] = {}
_loaded = False


def _store_path() -> str | None:
    """任务文件的位置。

    职责：放在宿主数据目录，不放进工具包目录。
    参数：无。
    返回值：路径。数据目录未知时为 None。
    副作用：无。
    """
    from services.tools import sandbox

    base = sandbox.DATA_DIR or os.environ.get("MAS_DATA_DIR")
    if not base:
        return None
    return os.path.join(os.path.realpath(base), "video_tasks.json")


def _load() -> None:
    """读入任务记录。

    职责：文件不在或坏了就从空表开始。
    参数：无。
    返回值：无。
    副作用：填内存表。
    """
    global _loaded
    if _loaded:
        return
    path = _store_path()
    _loaded = True
    if not path or not os.path.isfile(path):
        return
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return
    if not isinstance(data, dict) or data.get("schema") != _SCHEMA:
        return
    for item in data.get("tasks") or []:
        if isinstance(item, dict) and isinstance(item.get("id"), str):
            _tasks[item["id"]] = item


def _save() -> None:
    """原子替换任务文件。

    职责：只写任务字段，不写路径和文案正文。
    参数：无。
    返回值：无。
    副作用：替换 ``video_tasks.json``。没有数据目录时只留在内存。
    """
    path = _store_path()
    if not path:
        return
    os.makedirs(os.path.dirname(path), exist_ok=True)
    payload = {"schema": _SCHEMA, "tasks": list(_tasks.values())}
    temporary = path + ".tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def _plain_number(value) -> str:
    """把帧率或时长收成展示用的数字。

    职责：整数不带小数点。不把句柄写进展示名。
    参数：``value`` 是已经核对过的数字。
    返回值：十进制文本。
    副作用：无。
    """
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _display_name(task: dict) -> str:
    """在展示时派生任务名称。

    职责：前半段是文案段的 ``label``。后面接时长和帧率。没有时长就省略时长。
    解析不到标签时用「文案」，不用 ``vs_`` 句柄。不写入任务记录，也不写入 API 图。
    参数：``task`` 是内存里的任务。
    返回值：展示名。
    副作用：可能读取关键帧库来解析段标签。不改库。
    """
    from services.tools.protocol import segment_display_label

    label = segment_display_label(task.get("segment_handle"))
    if not isinstance(label, str) or not label or task.get("segment_handle") in label:
        label = "文案"
    fps = _plain_number(task.get("fps"))
    duration = task.get("duration_sec")
    if duration is None:
        return f"{label} {fps}帧"
    return f"{label} {_plain_number(duration)}秒 {fps}帧"


def _public(task: dict) -> dict:
    """交给调用方的任务视图。

    职责：只有句柄、意图和派生的 ``display_name``。没有路径、像素和文案正文。
    参数：``task`` 是内存里的任务。
    返回值：新的 dict。展示名不在这份返回值之外另存。
    副作用：可能读取关键帧库。不改任务记录。
    """
    return {
        "id": task["id"],
        "image_handles": list(task["image_handles"]),
        "segment_handle": task["segment_handle"],
        "fps": task["fps"],
        "duration_sec": task.get("duration_sec"),
        "output_grant": task.get("output_grant"),
        "output_display_name": _grant_label(task.get("output_grant")),
        "graph_grant": task.get("graph_grant"),
        "graph_display_name": _grant_label(task.get("graph_grant")),
        "status": task["status"],
        "progress_percent": task.get("progress_percent") if task.get("status") == "running" else None,
        "error_code": task.get("error_code") if task.get("status") == "failed" else None,
        "display_name": _display_name(task),
    }


def _grant_label(handle) -> str | None:
    """授权句柄对应的显示名。

    职责：只取文件夹名或文件名。路径不离开这个函数。
    参数：``handle`` 是 ``od_`` 或 ``ag_``。
    返回值：显示名。没有时为 None。
    副作用：可能读授权记录。
    """
    from services.tools.output_grant import grants

    try:
        return grants().label_for(handle)
    except Exception:
        return None


def _required_images(value) -> list[str]:
    """取出新建任务时已选的参考图。

    职责：至少一张，顺序保留。输出目录和包授权不在这里要求。
    参数：``value`` 是图片句柄列表。
    返回值：句柄列表。
    副作用：空列表或句柄不合格时抛 ``VideoError``。
    """
    found = _handles(value if isinstance(value, list) else None, _IMAGE, "图片句柄不正确。")
    if not found:
        raise VideoError("request_invalid", "任务要按顺序选择参考图。")
    return found


def _handles(value, pattern, label: str) -> list[str]:
    """检查一串句柄。

    职责：顺序保留。空列表允许。不合格就拒绝。
    参数：``value`` 是列表；``pattern`` 是句柄形状；``label`` 写进错误说明。
    返回值：句柄列表。
    副作用：不合格时抛 ``VideoError(handle_invalid)``。
    """
    if not isinstance(value, list):
        raise VideoError("handle_invalid", label)
    out = []
    for item in value:
        if not isinstance(item, str) or pattern.fullmatch(item) is None:
            raise VideoError("handle_invalid", label)
        out.append(item)
    return out


def _fps(value) -> int | float:
    """取出帧率意图。

    职责：只检查它是不是正的有限数字。不写进 Director 包。
    参数：``value`` 是调用方传入的 fps。
    返回值：数字。
    副作用：不合格时抛 ``VideoError(duration_invalid)``。
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise VideoError("duration_invalid", "帧率只是任务上的意图。")
    if value <= 0 or value > 240:
        raise VideoError("duration_invalid", "帧率只是任务上的意图。")
    return value


def _duration(value):
    """取出可选的时长意图。

    职责：缺省为 None。有值时必须是 1 到 600 的正数。
    参数：``value`` 可以缺省。
    返回值：数字或 None。
    副作用：不合格时抛 ``VideoError(duration_invalid)``。
    """
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0 or value > 600:
        raise VideoError("duration_invalid", "时长只是任务上的意图。")
    return value


def _grant(value, pattern, code: str):
    """取出可选授权句柄。

    职责：缺省为 None。有值时必须符合句柄形状。
    参数：``value`` 是句柄或 None；``pattern`` 是形状；``code`` 是失败码。
    返回值：句柄或 None。
    副作用：形状不对时抛 ``VideoError``。
    """
    if value is None or value == "":
        return None
    if not isinstance(value, str) or pattern.fullmatch(value) is None:
        raise VideoError(code, "授权句柄不正确。")
    return value


def create(owner: str, body: dict) -> dict:
    """新建一个任务包。

    职责：字段只收句柄和意图。状态从 ``draft`` 开始。没带输出目录或 API 图时，用上次记下的句柄补上。
    参数：``owner`` 是调用方工具名；``body`` 含图片句柄、段句柄和 fps。
    返回值：任务视图。
    副作用：写入宿主任务表。可能读偏好文件。
    """
    if not isinstance(body, dict):
        raise VideoError("request_invalid", "任务必须是对象。")
    body = _with_prefs(body)
    task = {
        "id": _ID + uuid.uuid4().hex,
        "owner": owner,
        "image_handles": _required_images(body.get("image_handles")),
        "segment_handle": _one(body.get("segment_handle"), _SEGMENT, "段句柄不正确。"),
        "fps": _fps(body.get("fps")),
        "duration_sec": _duration(body.get("duration_sec")),
        "output_grant": _grant(body.get("output_grant"), _GRANT, "output_dir_not_granted"),
        "graph_grant": _grant(body.get("graph_grant"), _GRAPH, "pack_not_director"),
        "status": "draft",
    }
    with _lock:
        _load()
        _tasks[task["id"]] = task
        _save()
    return _public(task)


def _one(value, pattern, message: str) -> str:
    """取出一个必填句柄。

    职责：形状必须完全符合。
    参数：``value`` 是句柄；``pattern`` 是形状；``message`` 是说明。
    返回值：句柄。
    副作用：不合格时抛 ``VideoError(handle_invalid)``。
    """
    if not isinstance(value, str) or pattern.fullmatch(value) is None:
        raise VideoError("handle_invalid", message)
    return value


def get(owner: str, task_id) -> dict:
    """读取一个任务包。

    职责：只返回这个调用方自己的任务。
    参数：``owner`` 是调用方；``task_id`` 是 ``vt_`` 句柄。
    返回值：任务视图。
    副作用：可能读任务文件。
    """
    with _lock:
        _load()
        task = _tasks.get(task_id)
    if not isinstance(task_id, str) or not task or task.get("owner") != owner:
        raise VideoError("handle_invalid", "没有这个任务。")
    return _public(task)


def update(owner: str, body: dict) -> dict:
    """更新一个仍是草稿的任务包。

    职责：只改调用方传来的意图字段。不改状态为已入队。
    参数：``owner`` 是调用方；``body`` 含 ``id`` 和要改的字段。
    返回值：任务视图。
    副作用：写回任务表。
    """
    if not isinstance(body, dict):
        raise VideoError("request_invalid", "任务必须是对象。")
    with _lock:
        _load()
        task = _tasks.get(body.get("id"))
        if not task or task.get("owner") != owner:
            raise VideoError("handle_invalid", "没有这个任务。")
        if "image_handles" in body:
            task["image_handles"] = _handles(body.get("image_handles"), _IMAGE, "图片句柄不正确。")
        if "segment_handle" in body:
            task["segment_handle"] = _one(body.get("segment_handle"), _SEGMENT, "段句柄不正确。")
        if "fps" in body:
            task["fps"] = _fps(body.get("fps"))
        if "duration_sec" in body:
            task["duration_sec"] = _duration(body.get("duration_sec"))
        if "output_grant" in body:
            task["output_grant"] = _grant(body.get("output_grant"), _GRANT, "output_dir_not_granted")
        if "graph_grant" in body:
            task["graph_grant"] = _grant(body.get("graph_grant"), _GRAPH, "pack_not_director")
        _save()
        return _public(task)


def list_tasks(owner: str) -> dict:
    """列出这个调用方的任务。

    职责：不返回别人的任务，也不返回路径。
    参数：``owner`` 是调用方工具名。
    返回值：``{"tasks": [...]}``。
    副作用：可能读任务文件。
    """
    with _lock:
        _load()
        rows = [_public(task) for task in _tasks.values() if task.get("owner") == owner]
    return {"tasks": rows}


def note_output_name(owner: str, task_id: str, name: str) -> None:
    """记下已经拷进授权目录的文件名。

    职责：只留文件名，不留目录。公开视图不带这个字段。删除任务时也不删文件。
    参数：``owner`` 是调用方；``task_id`` 是任务；``name`` 是文件名。
    返回值：无。
    副作用：写任务表。名字不合格或任务不在时什么都不做。
    """
    if not isinstance(name, str) or not name or "/" in name or "\\" in name or name in (".", "..") or ".." in name:
        return
    with _lock:
        _load()
        task = _tasks.get(task_id)
        if not task or task.get("owner") != owner:
            return
        task["output_name"] = name[:180]
        _save()


def task_preview(owner: str, task_id) -> dict:
    """给面板的成片预览。

    职责：只对 ``done`` 且文件已经在授权目录里的任务。返回 data URL，没有路径。
    文件不在、还没完成、或太大时失败关闭。不读 Comfy 的输出目录。
    参数：``owner`` 是调用方；``task_id`` 是 ``vt_`` 句柄。
    返回值：带 ``preview``、``host_preview``、``media``、``data_url`` 的对象。
    副作用：读取授权目录里的一个文件。
    """
    import base64

    from services.tools.output_grant import grants

    raw = _load_owned(owner, task_id)
    if raw.get("status") != "done":
        raise VideoError("preview_unavailable", "只有已经拷进授权目录的成片可以预览。")
    directory = grants().directory(raw.get("output_grant"))
    path = _locate_copied(directory, raw)
    if path is None:
        raise VideoError("preview_unavailable", "授权目录里还没有这组成片。")
    try:
        size = os.path.getsize(path)
    except OSError as exc:
        raise VideoError("preview_unavailable", "授权目录里还没有这组成片。") from exc
    if size <= 0 or size > _PREVIEW_MAX:
        raise VideoError("preview_unavailable", "这组成片太大，面板里放不下预览。")
    ext = os.path.splitext(path)[1].lower()
    media = _VIDEO_MIME.get(ext)
    if not media:
        raise VideoError("preview_unavailable", "这组成片不是可以在面板里播放的视频。")
    try:
        with open(path, "rb") as handle:
            payload = handle.read()
    except OSError as exc:
        raise VideoError("preview_unavailable", "授权目录里还没有这组成片。") from exc
    if len(payload) > _PREVIEW_MAX:
        raise VideoError("preview_unavailable", "这组成片太大，面板里放不下预览。")
    return {
        "id": raw["id"],
        "preview": "video",
        "host_preview": True,
        "media": media,
        "data_url": "data:" + media + ";base64," + base64.b64encode(payload).decode("ascii"),
    }


_PREVIEW_MAX = 6 * 1024 * 1024
_VIDEO_MIME = {
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".mkv": "video/x-matroska",
    ".mov": "video/quicktime",
    ".m4v": "video/mp4",
    ".avi": "video/x-msvideo",
}


def _locate_copied(directory: str, task: dict) -> str | None:
    """在授权目录里找到这次拷进去的成品。

    职责：先用记下的文件名。没有时只在这个目录的第一层按展示名主干对扩展名。
    不进入子目录，也不读 Comfy 的输出目录。
    参数：``directory`` 是授权目录；``task`` 是任务记录。
    返回值：文件的真实路径。没有时为 None。
    副作用：可能列出授权目录的第一层。
    """
    real_dir = os.path.realpath(directory)
    named = task.get("output_name")
    if isinstance(named, str):
        found = _file_in_dir(real_dir, named)
        if found:
            return found
    from services.tools.video_run import product_stem

    try:
        stem = product_stem(_display_name(task))
    except VideoError:
        return None
    try:
        names = os.listdir(real_dir)
    except OSError:
        return None
    matches = []
    for name in names:
        if not isinstance(name, str) or not name.startswith(stem + "."):
            continue
        path = _file_in_dir(real_dir, name)
        if path:
            matches.append(path)
    matches.sort(key=lambda path: (0 if os.path.splitext(path)[1].lower() in _VIDEO_MIME else 1, path))
    return matches[0] if matches else None


def _file_in_dir(real_dir: str, name: str) -> str | None:
    """确认文件名落在授权目录里面。

    职责：拒绝分隔符和 ``..``。符号链接解析后仍必须在这个目录。
    参数：``real_dir`` 是授权目录的真实路径；``name`` 是文件名。
    返回值：真实路径。不合格时为 None。
    副作用：无。
    """
    if not name or "/" in name or "\\" in name or name in (".", "..") or ".." in name:
        return None
    path = os.path.realpath(os.path.join(real_dir, name))
    if os.path.dirname(path) != real_dir or not os.path.isfile(path):
        return None
    return path


def delete(owner: str, task_id) -> dict:
    """删除一条任务记录。

    职责：可以删草稿、排队中、已完成和失败的记录。正在生成的不能删。
    排队中只是从队列里拿掉记录，不是取消已经提交的 Comfy 任务。不删除输出目录里的文件。
    参数：``owner`` 是调用方；``task_id`` 是 ``vt_`` 句柄。
    返回值：``{"id", "deleted": True}``。
    副作用：从任务表去掉这一条。找不到时抛 ``VideoError(handle_invalid)``。
    """
    with _lock:
        _load()
        task = _tasks.get(task_id) if isinstance(task_id, str) else None
        if not isinstance(task_id, str) or not task or task.get("owner") != owner:
            raise VideoError("handle_invalid", "没有这个任务。")
        if task.get("status") == "running":
            raise VideoError("request_invalid", "正在生成的任务不能删除。取消还没有实现。")
        if task.get("status") not in ("draft", "queued", "done", "failed"):
            raise VideoError("request_invalid", "这条任务不能删除。")
        _tasks.pop(task_id, None)
        _save()
    return {"id": task_id, "deleted": True}


def mark_status(owner: str, task_id: str, status: str, *, error_code=None, progress=None) -> None:
    """后台改一条任务的状态。

    职责：接受 ``queued``、``running``、``done``、``failed``。失败不再退回草稿。
    参数：``owner`` 是调用方；``task_id`` 是任务；``status`` 是新状态；
    ``error_code`` 只在失败时留下；``progress`` 是 0 到 100 的整数。
    返回值：无。
    副作用：写任务表。任务已经不在时什么都不做。
    """
    if status not in ("queued", "running", "done", "failed"):
        return
    with _lock:
        _load()
        task = _tasks.get(task_id)
        if not task or task.get("owner") != owner:
            return
        task["status"] = status
        if status == "running":
            if isinstance(progress, int) and not isinstance(progress, bool):
                task["progress_percent"] = max(0, min(100, progress))
            elif not isinstance(task.get("progress_percent"), int):
                task["progress_percent"] = 0
            task.pop("error_code", None)
        elif status == "failed":
            code = error_code if isinstance(error_code, str) and error_code else "request_invalid"
            task["error_code"] = code[:80]
            task.pop("progress_percent", None)
        else:
            task.pop("progress_percent", None)
            task.pop("error_code", None)
        _save()


def _load_owned(owner: str, task_id) -> dict:
    """取出调用方自己的任务副本。

    职责：找不到就拒绝。不改状态。
    参数：``owner`` 是调用方；``task_id`` 是句柄。
    返回值：任务字段的副本。
    副作用：可能读任务文件。找不到时抛 ``VideoError(handle_invalid)``。
    """
    with _lock:
        _load()
        task = _tasks.get(task_id) if isinstance(task_id, str) else None
        if not isinstance(task_id, str) or not task or task.get("owner") != owner:
            raise VideoError("handle_invalid", "没有这个任务。")
        return dict(task)


def enqueue(owner: str, task_id, *, batch: bool = False) -> dict:
    """只把任务标成排队。

    职责：``draft``、``done``、``failed`` 变成 ``queued``。不核对 Comfy，不上传，不提交。
    已经在排队的保持原样。正在生成的拒绝。
    参数：``owner`` 是调用方；``task_id`` 是任务或任务列表；``batch`` 表示批量。
    返回值：``{"ok", "queued", "tasks"}``。
    副作用：写任务表。不启动后台线程。
    """
    ids = task_id if isinstance(task_id, list) else [task_id]
    if batch and not isinstance(task_id, list):
        raise VideoError("request_invalid", "批量入队要给任务列表。")
    if not ids:
        raise VideoError("request_invalid", "批量入队要给任务列表。")
    raws = [_load_owned(owner, item) for item in ids]
    if any(item.get("status") == "running" for item in raws):
        raise VideoError("request_invalid", "正在生成的任务不能加入队列。")
    with _lock:
        _load()
        changed = []
        for item in raws:
            task = _tasks.get(item["id"])
            if not task or task.get("owner") != owner:
                raise VideoError("handle_invalid", "没有这个任务。")
            if task.get("status") in ("draft", "done", "failed"):
                task["status"] = "queued"
                task.pop("progress_percent", None)
                task.pop("error_code", None)
            changed.append(task)
        _save()
        views = [_public(task) for task in changed]
    return {"ok": True, "queued": True, "tasks": views}


def execute(owner: str, task_id=None, *, batch: bool = False) -> dict:
    """把已排队的任务提交到本机 Comfy。

    职责：单条必须已经是 ``queued``。批量提交这个调用方当前所有排队任务，不看选择子集。
    参数：``owner`` 是调用方；``task_id`` 是单条句柄；``batch`` 为真时忽略句柄。
    返回值：``{"ok", "queued", "tasks"}``。刚提交时状态仍可能是 ``queued``，轮到才变 ``running``。
    副作用：核对通过后启动后台线程。核对失败的任务标成 ``failed``。
    """
    from services.tools import video_run

    if batch:
        with _lock:
            _load()
            ids = [task["id"] for task in _tasks.values() if task.get("owner") == owner and task.get("status") == "queued"]
        if not ids:
            raise VideoError("request_invalid", "队列里没有任务。")
    else:
        if not isinstance(task_id, str):
            raise VideoError("handle_invalid", "没有这个任务。")
        ids = [task_id]
    seed = secrets.randbits(64) or 1
    started = []
    for item in ids:
        raw = _load_owned(owner, item)
        if raw.get("status") != "queued":
            raise VideoError("request_invalid", "只有排队中的任务可以提交。")
        if raw.get("pack_grant") and not raw.get("graph_grant"):
            mark_status(owner, item, "failed", error_code="pack_not_director")
            raise VideoError("pack_not_director", "这份草稿仍绑着旧的参考包授权，请重新选择 API 图。")
        try:
            snapshot = video_run.prepare(owner, _public(raw), seed=seed)
        except VideoError as exc:
            mark_status(owner, item, "failed", error_code=exc.code)
            raise
        view = _public(raw)
        video_run.start(snapshot)
        started.append(view)
    return {"ok": True, "queued": True, "tasks": started}


def _prefs_path() -> str | None:
    """偏好文件的位置。

    职责：放在宿主数据目录，不放进工具包。
    参数：无。
    返回值：路径。没有数据目录时为 None。
    副作用：无。
    """
    base = _data_dir()
    if not base:
        return None
    return os.path.join(base, "scene_video_prefs.json")


def _data_dir() -> str | None:
    """宿主数据目录。

    职责：和任务表用同一个目录。
    参数：无。
    返回值：真实路径。没有时为 None。
    副作用：无。
    """
    from services.tools import sandbox

    base = sandbox.DATA_DIR or os.environ.get("MAS_DATA_DIR")
    if not base:
        return None
    return os.path.realpath(base)


def read_prefs() -> dict:
    """读取上次选过的输出目录和 API 图。

    职责：只返回句柄和显示名。文件里若混进路径，不交给面板。
    参数：无。
    返回值：``output_grant``、``output_display_name``、``graph_grant``、``graph_display_name``。
    副作用：可能读偏好文件和授权记录。
    """
    empty = {
        "output_grant": None, "output_display_name": None,
        "graph_grant": None, "graph_display_name": None,
    }
    path = _prefs_path()
    if not path or not os.path.isfile(path):
        return empty
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return empty
    if not isinstance(data, dict):
        return empty
    result = dict(empty)
    output = data.get("output_grant")
    graph = data.get("graph_grant")
    if isinstance(output, str) and _GRANT.fullmatch(output):
        result["output_grant"] = output
        result["output_display_name"] = _safe_label(data.get("output_display_name")) or _grant_label(output)
    if isinstance(graph, str) and _GRAPH.fullmatch(graph):
        result["graph_grant"] = graph
        result["graph_display_name"] = _safe_label(data.get("graph_display_name")) or _grant_label(graph)
    return result


def remember_pref(kind: str, handle: str, label: str | None) -> None:
    """记下一次成功的选择。

    职责：只存句柄和显示名。路径留在授权记录里。
    参数：``kind`` 是 ``output`` 或 ``graph``；``handle`` 是句柄；``label`` 是显示名。
    返回值：无。
    副作用：写 ``scene_video_prefs.json``。
    """
    path = _prefs_path()
    if not path or not isinstance(handle, str):
        return
    current = read_prefs()
    shown = _safe_label(label)
    if kind == "output" and _GRANT.fullmatch(handle):
        current["output_grant"] = handle
        current["output_display_name"] = shown
    elif kind == "graph" and _GRAPH.fullmatch(handle):
        current["graph_grant"] = handle
        current["graph_display_name"] = shown
    else:
        return
    os.makedirs(os.path.dirname(path), exist_ok=True)
    payload = {"schema": "mas.scene_video_prefs/1", **current}
    temporary = path + ".tmp"
    with open(temporary, "w", encoding="utf-8") as handle_io:
        json.dump(payload, handle_io, ensure_ascii=False)
        handle_io.flush()
        os.fsync(handle_io.fileno())
    os.replace(temporary, path)


def _safe_label(value) -> str | None:
    """留下可以给面板看的显示名。

    职责：拒绝路径、分隔符和 ``..``。
    参数：``value`` 是候选显示名。
    返回值：短名字。不合格时为 None。
    副作用：无。
    """
    if not isinstance(value, str):
        return None
    name = value.strip()
    if not name or "/" in name or "\\" in name or name in (".", "..") or ".." in name:
        return None
    return name[:80]


def _with_prefs(body: dict) -> dict:
    """新建任务时补上上次的授权。

    职责：调用方已经给了句柄就不覆盖。
    参数：``body`` 是创建正文。
    返回值：可能多了授权句柄的新 dict。
    副作用：可能读偏好文件。
    """
    prefs = read_prefs()
    filled = dict(body)
    if not filled.get("output_grant") and prefs.get("output_grant"):
        filled["output_grant"] = prefs["output_grant"]
    if not filled.get("graph_grant") and prefs.get("graph_grant"):
        filled["graph_grant"] = prefs["graph_grant"]
    return filled


def reset_for_tests() -> None:
    """清空内存里的任务。

    职责：检查之间使用。不删别的工具的数据。
    参数：无。
    返回值：无。
    副作用：清空进程内任务表，并忘掉已加载标记。
    """
    global _loaded
    with _lock:
        _tasks.clear()
        _loaded = False
