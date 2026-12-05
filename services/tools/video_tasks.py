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
        "graph_grant": task.get("graph_grant"),
        "status": task["status"],
        "display_name": _display_name(task),
    }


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

    职责：字段只收句柄和意图。状态从 ``draft`` 开始。
    参数：``owner`` 是调用方工具名；``body`` 含图片句柄、段句柄和 fps。
    返回值：任务视图。
    副作用：写入宿主任务表。
    """
    if not isinstance(body, dict):
        raise VideoError("request_invalid", "任务必须是对象。")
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


def delete(owner: str, task_id) -> dict:
    """删除一条草稿任务。

    职责：只删这个调用方自己的、状态为 ``draft`` 的记录。排队中的任务拒绝删除，也不当成取消。
    参数：``owner`` 是调用方；``task_id`` 是 ``vt_`` 句柄。
    返回值：``{"id", "deleted": True}``。
    副作用：从任务表去掉这一条。找不到时抛 ``VideoError(handle_invalid)``。
    """
    with _lock:
        _load()
        task = _tasks.get(task_id) if isinstance(task_id, str) else None
        if not isinstance(task_id, str) or not task or task.get("owner") != owner:
            raise VideoError("handle_invalid", "没有这个任务。")
        if task.get("status") != "draft":
            raise VideoError("request_invalid", "只有草稿可以删除。排队中的任务不能删除，取消还没有实现。")
        _tasks.pop(task_id, None)
        _save()
    return {"id": task_id, "deleted": True}


def mark_status(owner: str, task_id: str, status: str) -> None:
    """后台改一条任务的状态。

    职责：只接受 ``draft``、``queued``、``done``。不实现取消。
    参数：``owner`` 是调用方；``task_id`` 是任务；``status`` 是新状态。
    返回值：无。
    副作用：写任务表。任务已经不在时什么都不做。
    """
    if status not in ("draft", "queued", "done"):
        return
    with _lock:
        _load()
        task = _tasks.get(task_id)
        if not task or task.get("owner") != owner:
            return
        task["status"] = status
        _save()


def _mark_queued(owner: str, ids: list[str]) -> list[dict]:
    """把已经核对过的草稿标成 queued。

    职责：全部都能标才写。有一条不是草稿就整批不动。
    参数：``owner`` 是调用方；``ids`` 是任务句柄。
    返回值：公开视图列表。
    副作用：写任务表。
    """
    with _lock:
        _load()
        chosen = []
        for task_id in ids:
            task = _tasks.get(task_id)
            if not task or task.get("owner") != owner:
                raise VideoError("handle_invalid", "没有这个任务。")
            if task.get("status") != "draft":
                raise VideoError("request_invalid", "任务已经在队列里。")
            chosen.append(task)
        for task in chosen:
            task["status"] = "queued"
        _save()
        return [_public(task) for task in chosen]


def enqueue(owner: str, task_id, *, batch: bool = False) -> dict:
    """把任务放上共用队列。

    职责：先核对 API 图、输出目录和参考图。通过后立刻标成 ``queued`` 并返回。
    上传、提交和拷贝在后台进行，不堵住这次请求。参考包不能入队。
    参数：``owner`` 是调用方；``task_id`` 是任务或任务列表；``batch`` 表示批量。
    返回值：``{"tasks": [...]}``，状态已是 ``queued``。
    副作用：可能启动后台线程。核对失败时不改状态，也不提交 Comfy。
    """
    from services.tools import video_run

    ids = task_id if isinstance(task_id, list) else [task_id]
    if batch and not isinstance(task_id, list):
        raise VideoError("request_invalid", "批量入队要给任务列表。")
    if not ids:
        raise VideoError("request_invalid", "批量入队要给任务列表。")
    raws = []
    for item in ids:
        with _lock:
            _load()
            task = _tasks.get(item) if isinstance(item, str) else None
            if not isinstance(item, str) or not task or task.get("owner") != owner:
                raise VideoError("handle_invalid", "没有这个任务。")
            raws.append(dict(task))
    for raw in raws:
        if raw.get("pack_grant") and not raw.get("graph_grant"):
            raise VideoError("pack_not_director", "这份草稿仍绑着旧的参考包授权，请重新选择 API 图。")
    seed = secrets.randbits(64) or 1
    prepared = [video_run.prepare(owner, _public(raw), seed=seed) for raw in raws]
    queued = _mark_queued(owner, [item["id"] for item in prepared])
    for snapshot in prepared:
        video_run.start(snapshot)
    return {"ok": True, "queued": True, "tasks": queued}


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
