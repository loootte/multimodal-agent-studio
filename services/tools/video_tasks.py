"""宿主持有的出视频任务包。

职责：任务是普通宿主资源，不进关键帧库，也不进调用方沙箱的库文件。
工具经本机协议创建、读取、更新、列出、删除和入队。
入队核对通过后立刻标成 queued，并记下 ``queue_order``。ComfyUI 任务在确认执行后走原来的后台提交。
``backend`` 为 ``tela_video`` 的创建、更新和入队只保存任务和交接，不启动 tela。
确认执行时，排队任务按 ``queue_order`` 进入同一条串行调度。同一时刻只跑一条，
ComfyUI 和 tela 都等上一条 ``done`` 或 ``failed`` 之后才开始。确认后的 ``cancel``
可以中止正在跑的任务，或把还在调度队列里等待的任务移回草稿。参考包不能入队。
生成真正开始和结束时记下墙钟时间。公开视图再给出耗时秒数，不把片长当成耗时。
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
import time
import uuid

from services.tools.video_host import VideoError

_SCHEMA = "mas.video_task/1"
_TELA = "tela_video"
_COMFY = "comfyui"
_FAILURE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_TELA_FPS = 24
_H3_STRIDE = 17
_H3_OFFSET = 5
_SIZE_MAX = 4096
_STEP_MAX = 100
_SEED_MAX = 2**32 - 1
_QUANT_KEYS = frozenset({"quant", "quantization", "quant_mode"})
_PIXEL_KEYS = frozenset({
    "data_url", "pixels", "png", "png_base64", "base64", "image_bytes", "blob_bytes",
})
_PATH_KEYS = frozenset({
    "path", "output_dir", "output_path", "directory", "folder", "output_directory",
})
_COPY_KEYS = frozenset({
    "subject_definitions", "summary", "retention_analysis", "detailed_description",
    "overall_soundscape", "non_diegetic_music", "video_copy", "video_segments",
    "simple_prompt", "prompt", "copy", "text", "sections",
})
_TELA_FIELDS = (
    "image_handles", "image_ratings", "segment_handle", "segment_rating", "output_grant",
    "frame_count", "duration_sec", "fps", "size", "steps", "seed", "rating", "lora_stack",
)
_TELA_ONLY = (
    "image_ratings", "segment_rating", "frame_count", "size", "steps", "seed", "handoff", "rating",
)
_ID = "vt_"
_IMAGE = re.compile(r"^(?:ver|ri)_[0-9a-f]{32}$")
_SEGMENT = re.compile(r"^(?:vs|sg|sc)_[0-9a-f]{32}$")
_GRANT = re.compile(r"^od_[0-9a-f]{32}$")
_GRAPH = re.compile(r"^ag_[0-9a-f]{32}$")
_lock = threading.Lock()
_tasks: dict[str, dict] = {}
_loaded = False
_clock = time.time
_dispatch_cv = threading.Condition()
_dispatch_jobs: list[dict] = []
_dispatch_submitted: set[str] = set()
_dispatch_busy = False
_dispatch_thread: threading.Thread | None = None
_dispatch_current: dict | None = None
_CANCEL_MESSAGE = "任务已被用户中止"
_CANCEL_CODE = "user_cancelled"
_EPOCH_MAX = 10**11
_TIMING_STORED = ("generation_started_at", "generation_finished_at")
_TIMING_EXTRA = ("generation_elapsed_sec", "generation_timing")
_SAMPLING_KEYS = ("generation_step", "generation_steps")
_STEP_CAP = 10000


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

    职责：文件不在或坏了就从空表开始。新进程里不可能还有正在跑的任务，
    所以读到 ``running`` 就改成 ``failed``，避免重启后永远停在生成中。
    参数：无。
    返回值：无。
    副作用：填内存表。有过期的 running 时写回任务文件。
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
    stale = False
    for item in data.get("tasks") or []:
        if isinstance(item, dict) and isinstance(item.get("id"), str):
            if item.get("status") == "running":
                _reconcile_interrupted(item)
                stale = True
            _tasks[item["id"]] = item
    if stale:
        _save()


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


def set_clock_for_tests(clock) -> None:
    """检查时替换记生成耗时的钟。

    职责：传入返回 Unix 秒的可调用对象。传 None 恢复 ``time.time``。
    参数：``clock`` 是可调用对象或 None。
    返回值：无。
    副作用：替换进程内的钟。不改已经写下的时间。
    """
    global _clock
    _clock = clock if callable(clock) else time.time


def _now() -> int:
    """当前 Unix 秒。

    职责：生成开始和结束都用同一只钟。检查可以换掉它。
    参数：无。
    返回值：非负整数秒。钟坏了时退回 ``time.time``。
    副作用：无。
    """
    stamped = _epoch(_clock())
    if stamped is None:
        stamped = _epoch(time.time())
    return 0 if stamped is None else stamped


def _epoch(value) -> int | None:
    """收下已经记下的 Unix 秒。

    职责：只接受有限的非负数字。布尔值不算。缺了或坏了就当没记过，不另造一个时间。
    参数：``value`` 是任务记录里的时间。
    返回值：整数秒。不能用时为 None。
    副作用：无。
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value < 0 or value != value or value > _EPOCH_MAX:
        return None
    return int(value)


def _sampling_pair(step, steps) -> tuple[int, int] | None:
    """收下正在采样的当前步和总步数。

    职责：只接受正整数，当前步不超过总步数。布尔值不算。用来给面板显示 ``step N/M``。
    参数：``step`` 是当前步；``steps`` 是总步数。
    返回值：两个整数。不合格时为 None。
    副作用：无。
    """
    if isinstance(step, bool) or isinstance(steps, bool):
        return None
    if not isinstance(step, int) or not isinstance(steps, int):
        return None
    if step < 1 or steps < 1 or step > steps or steps > _STEP_CAP:
        return None
    return step, steps


def _clear_sampling(task: dict) -> None:
    """去掉进度条和采样步数。

    职责：任务不再处于生成中时，面板不该继续看到上一次的步数。
    参数：``task`` 是内存里的任务。
    返回值：无。
    副作用：从这条记录上删掉进度和两个步数字段。
    """
    task.pop("progress_percent", None)
    task.pop("generation_step", None)
    task.pop("generation_steps", None)


def _clear_generation_times(task: dict) -> None:
    """去掉这一次生成的开始和结束时间。

    职责：任务回到还没开始的状态时，旧的耗时不能留下来。
    参数：``task`` 是内存里的任务。
    返回值：无。
    副作用：从这条记录上删掉两个时间字段。
    """
    for key in _TIMING_STORED:
        task.pop(key, None)


def _reconcile_interrupted(task: dict) -> None:
    """把重启前留下的 running 收成失败。

    职责：新进程接不住上一次的渲染。标 ``host_restarted``，清掉进度，已有成品不动。
    参数：``task`` 是刚读进来的任务。
    返回值：无。
    副作用：改这条内存记录。
    """
    task["status"] = "failed"
    task["error_code"] = "host_restarted"
    task["failure_reason"] = "host_restarted"
    task.pop("queue_order", None)
    task.pop("cancelled", None)
    task.pop("error_message", None)
    _stamp_generation_end(task)
    _clear_sampling(task)


def _stamp_generation_end(task: dict) -> None:
    """在生成结束时记下时间。

    职责：只有这次已经有开始时间、还没有结束时间时才记。没开始过的失败不补时间。
    参数：``task`` 是内存里的任务。
    返回值：无。
    副作用：可能写入 ``generation_finished_at``。
    """
    if _epoch(task.get("generation_started_at")) is None:
        return
    if _epoch(task.get("generation_finished_at")) is not None:
        return
    task["generation_finished_at"] = _now()


def _generation_view(task: dict) -> dict:
    """给面板的生成耗时。

    职责：耗时是开始生成到结束的墙钟秒数，不是片长 ``duration_sec``。
    生成中用当前时间减开始时间。还没开始不给耗时。
    已经结束但没有记下时间的，标成 ``unrecorded``，不补时间。
    参数：``task`` 是内存里的任务。
    返回值：要并进公开视图的字段。``generation_timing`` 一定有。
    ``none`` 是还没开始；``running`` 是生成中；``recorded`` 是记下了开始和结束；
    ``unrecorded`` 是已结束但没有时间。耗时和两个时间只在用得上时出现。
    副作用：无。不改任务记录。
    """
    status = task.get("status")
    started = _epoch(task.get("generation_started_at"))
    finished = _epoch(task.get("generation_finished_at"))
    if status == "running" and started is not None:
        return {
            "generation_timing": "running",
            "generation_started_at": started,
            "generation_elapsed_sec": max(0, _now() - started),
        }
    if status in ("done", "failed") and started is not None and finished is not None:
        return {
            "generation_timing": "recorded",
            "generation_started_at": started,
            "generation_finished_at": finished,
            "generation_elapsed_sec": max(0, finished - started),
        }
    if status in ("done", "failed"):
        return {"generation_timing": "unrecorded"}
    return {"generation_timing": "none"}


def _display_name(task: dict, labels: dict | None = None) -> str:
    """在展示时派生任务名称。

    职责：前半段是文案段的 ``label``。后面接时长和帧率。没有时长就省略时长。
    解析不到标签时用「文案」，不用 ``vs_`` 句柄。不写入任务记录，也不写入 API 图。
    参数：``task`` 是内存里的任务；``labels`` 是这一次列表已经解析好的段标签。没有这份映射时再读一次库。
    返回值：展示名。
    副作用：没有现成映射时可能读取关键帧库。不改库。
    """
    handle = task.get("segment_handle")
    if isinstance(labels, dict):
        label = labels.get(handle) if isinstance(handle, str) else None
    else:
        from services.tools.protocol import segment_display_label

        label = segment_display_label(handle)
    if not isinstance(label, str) or not label or handle in label:
        label = "文案"
    fps = _plain_number(task.get("fps"))
    duration = task.get("duration_sec")
    if duration is None:
        return f"{label} {fps}帧"
    return f"{label} {_plain_number(duration)}秒 {fps}帧"


def _public(task: dict, labels: dict | None = None) -> dict:
    """交给调用方的任务视图。

    职责：只有句柄、意图、派生的 ``display_name`` 和生成耗时。没有路径、像素和文案正文。
    耗时来自开始和结束的墙钟时间，不是 ``duration_sec``。
    参数：``task`` 是内存里的任务；``labels`` 是这一次已经解析好的段标签。
    返回值：新的 dict。展示名和耗时不在这份返回值之外另存。
    副作用：没有现成映射时可能读取关键帧库。不改任务记录。
    """
    view = {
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
        "display_name": _display_name(task, labels),
        "queue_order": _public_queue_order(task),
        "lora_stack": _public_lora_stack(task),
        "model_name": _public_model_name(task),
    }
    if task.get("status") == "running":
        pair = _sampling_pair(task.get("generation_step"), task.get("generation_steps"))
        if pair is not None:
            view["generation_step"], view["generation_steps"] = pair
    backend = task.get("backend")
    if backend in (_COMFY, _TELA):
        view["backend"] = backend
    if task.get("rating") in ("general", "adult"):
        view["rating"] = task["rating"]
    if task.get("status") == "failed":
        reason = task.get("failure_reason") or task.get("error_code")
        if isinstance(reason, str) and _FAILURE.fullmatch(reason):
            view["failure_reason"] = reason
        if task.get("cancelled") is True or reason == _CANCEL_CODE or task.get("error_code") == _CANCEL_CODE:
            view["cancelled"] = True
            view["error_message"] = _CANCEL_MESSAGE
    if backend == _TELA:
        view.pop("graph_grant", None)
        view.pop("graph_display_name", None)
        for key in ("image_ratings", "segment_rating", "frame_count", "size", "steps", "seed"):
            if key not in task:
                continue
            value = task[key]
            view[key] = list(value) if isinstance(value, list) else value
    view.update(_generation_view(task))
    return view


def _task_lora_stack(value) -> list[dict]:
    """收下任务上的 LoRA stack。

    职责：缺省为空列表。最多 10 条，只留文件名。
    参数：``value`` 是请求里的 stack。
    返回值：规范化列表。
    副作用：不合格时抛 ``VideoError``。
    """
    from services.tools.lora_stack import normalize_lora_stack

    return normalize_lora_stack(value)


def _task_model_name(value) -> str | None:
    """收下任务指定的底模文件名。

    职责：只留不含路径的文件名。空值当作没指定。
    参数：``value`` 是请求里的 ``model_name``。
    返回值：文件名或 None。
    副作用：带路径时抛 ``VideoError(path_forbidden)``。
    """
    from services.tools.lora_stack import safe_basename

    if value in (None, ""):
        return None
    name = safe_basename(value)
    if not name or (isinstance(value, str) and ("/" in value or "\\" in value)):
        raise VideoError("path_forbidden", "底模只接受不含路径的文件名。")
    return name


def _public_lora_stack(task: dict) -> list[dict]:
    from services.tools.lora_stack import public_lora_stack

    return public_lora_stack(task.get("lora_stack"))


def _public_model_name(task: dict) -> str | None:
    """公开视图里的底模文件名。

    职责：tela 取 ``MAS_TELA_CHECKPOINT`` 的文件名。Comfy 优先用任务指定值，
    否则从绑定的 API 图提取 unet / checkpoint 文件名。不返回路径。
    参数：``task`` 是内存里的任务。
    返回值：文件名或 None。
    副作用：可能读授权图或 tela 配置。
    """
    from services.tools.lora_stack import graph_model_name, safe_basename

    stored = safe_basename(task.get("model_name"))
    if stored:
        return stored
    if task.get("backend") == _TELA:
        try:
            from services.tools import tela_run

            places = tela_run.locations()
            return safe_basename(places.get("checkpoint"))
        except Exception:
            return None
    handle = task.get("graph_grant")
    if not isinstance(handle, str) or not handle:
        return None
    try:
        from services.tools.output_grant import grants

        return graph_model_name(grants().read_graph(handle))
    except Exception:
        return None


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


def create(owner: str, body: dict, *, handoff=None) -> dict:
    """新建一个任务包。

    职责：字段只收句柄和意图。状态从 ``draft`` 开始。没带输出目录或 API 图时，用上次记下的句柄补上。
    ``backend`` 为 ``tela_video`` 时只保存规格和交接，不启动 tela，也不附带 API 图授权。
    参数：``owner`` 是调用方工具名；``body`` 含图片句柄、段句柄和 fps；``handoff`` 是 tela 交接信封。
    返回值：任务视图。
    副作用：写入宿主任务表。可能读偏好文件。tela 任务会先核对授权。
    """
    if not isinstance(body, dict):
        raise VideoError("request_invalid", "任务必须是对象。")
    if _wants_tela(body, handoff):
        return _create_tela(owner, body, handoff)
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
        "lora_stack": _task_lora_stack(body.get("lora_stack")),
    }
    model_name = _task_model_name(body.get("model_name"))
    if model_name:
        task["model_name"] = model_name
    if body.get("backend") == _COMFY:
        task["backend"] = _COMFY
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


def update(owner: str, body: dict, *, handoff=None) -> dict:
    """更新一个仍是草稿的任务包。

    职责：只改调用方传来的意图字段。不改状态为已入队。
    任务或请求是 ``tela_video`` 时改规格和交接，不启动 tela。显式改回 ``comfyui`` 时去掉 tela 规格。
    参数：``owner`` 是调用方；``body`` 含 ``id`` 和要改的字段；``handoff`` 是 tela 交接信封。
    返回值：任务视图。
    副作用：写回任务表。tela 任务会先核对授权。
    """
    if not isinstance(body, dict):
        raise VideoError("request_invalid", "任务必须是对象。")
    existing = _load_owned(owner, body.get("id"))
    if _wants_tela(body, handoff) or (existing.get("backend") == _TELA and body.get("backend") != _COMFY):
        return _update_tela(owner, existing, body, handoff)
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
        if "lora_stack" in body:
            task["lora_stack"] = _task_lora_stack(body.get("lora_stack"))
        if "model_name" in body:
            model_name = _task_model_name(body.get("model_name"))
            if model_name:
                task["model_name"] = model_name
            else:
                task.pop("model_name", None)
        if body.get("backend") == _COMFY:
            task["backend"] = _COMFY
            for key in _TELA_ONLY:
                task.pop(key, None)
        _save()
        return _public(task)


def list_tasks(owner: str) -> dict:
    """列出这个调用方的任务。

    职责：不返回别人的任务，也不返回路径。
    参数：``owner`` 是调用方工具名。
    返回值：``{"tasks": [...]}``。
    副作用：可能读任务文件。
    """
    from services.tools.protocol import segment_display_labels

    labels = segment_display_labels()
    with _lock:
        _load()
        rows = [_public(task, labels) for task in _tasks.values() if task.get("owner") == owner]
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


def preview_source(owner: str, task_id) -> dict:
    """核对成片预览并返回宿主内部定位。

    职责：只对 ``done`` 且文件已经在授权目录里的任务。路径不离开宿主。
    超过 256 MiB 才失败。不读 Comfy 的输出目录。
    参数：``owner`` 是调用方；``task_id`` 是 ``vt_`` 句柄。
    返回值：``id``、``path``、``media``、``bytes``。
    副作用：可能列出授权目录的第一层。
    """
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
    return {"id": raw["id"], "path": path, "media": media, "bytes": size}


def task_preview(owner: str, task_id) -> dict:
    """给面板的成片预览。

    职责：只对 ``done`` 且文件已经在授权目录里的任务。返回流式元数据，没有路径，
    也不把整段视频编成 base64。文件不在、还没完成、或超过 256 MiB 时失败关闭。
    参数：``owner`` 是调用方；``task_id`` 是 ``vt_`` 句柄。
    返回值：带 ``preview``、``media``、``bytes``、``stream``、``stream_url`` 的对象。
    副作用：可能列出授权目录的第一层。
    """
    source = preview_source(owner, task_id)
    return {
        "id": source["id"],
        "preview": "video",
        "host_preview": True,
        "media": source["media"],
        "bytes": source["bytes"],
        "stream": True,
        "stream_url": "/api/tools/" + owner + "/task-preview/" + source["id"],
    }


_PREVIEW_MAX = 256 * 1024 * 1024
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
    numbered = re.compile(r"^" + re.escape(stem) + r"(?:_\d{2,})?\.[A-Za-z0-9]{1,8}$")
    for name in names:
        if not isinstance(name, str) or numbered.fullmatch(name) is None:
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


def mark_status(owner: str, task_id: str, status: str, *, error_code=None, progress=None, step=None, steps=None) -> None:
    """后台改一条任务的状态。

    职责：接受 ``queued``、``running``、``done``、``failed``。失败不再退回草稿。
    第一次离开非运行状态、进入 ``running`` 时记下生成开始。之后的进度更新不改这个开始时间。
    进入 ``done`` 或 ``failed`` 时，若这次已经开始且还没有结束时间，记下结束。
    还没开始就失败，或回到排队，都不补时间。
    生成中可以记下采样的当前步和总步数。离开生成中就去掉它们。
    参数：``owner`` 是调用方；``task_id`` 是任务；``status`` 是新状态；
    ``error_code`` 只在失败时留下；``progress`` 是 0 到 100 的整数；
    ``step`` 和 ``steps`` 是 HUD 里的 ``step N/M``。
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
        previous = task.get("status")
        task["status"] = status
        if status != "queued":
            task.pop("queue_order", None)
        elif not _queue_order_value(task.get("queue_order")):
            task["queue_order"] = _next_queue_order(task.get("owner"))
        if status == "running":
            if previous != "running":
                task["generation_started_at"] = _now()
                task.pop("generation_finished_at", None)
                task.pop("generation_step", None)
                task.pop("generation_steps", None)
            if isinstance(progress, int) and not isinstance(progress, bool):
                task["progress_percent"] = max(0, min(100, progress))
            elif not isinstance(task.get("progress_percent"), int):
                task["progress_percent"] = 0
            pair = _sampling_pair(step, steps)
            if pair is not None:
                task["generation_step"], task["generation_steps"] = pair
            task.pop("error_code", None)
            task.pop("cancelled", None)
            task.pop("error_message", None)
        elif status == "failed":
            _stamp_generation_end(task)
            code = error_code if isinstance(error_code, str) and error_code else "request_invalid"
            code = code[:80]
            task["error_code"] = code
            if _FAILURE.fullmatch(code):
                task["failure_reason"] = code
            if code == _CANCEL_CODE:
                task["cancelled"] = True
                task["error_message"] = _CANCEL_MESSAGE
            else:
                task.pop("cancelled", None)
                task.pop("error_message", None)
            _clear_sampling(task)
        else:
            if status == "done":
                _stamp_generation_end(task)
            else:
                _clear_generation_times(task)
            _clear_sampling(task)
            task.pop("error_code", None)
            task.pop("failure_reason", None)
            task.pop("cancelled", None)
            task.pop("error_message", None)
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
    已经在排队的保持原样。正在生成的拒绝。回到排队时清掉上一次的生成时间。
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
                task["queue_order"] = _next_queue_order(owner)
                _clear_sampling(task)
                task.pop("error_code", None)
                task.pop("failure_reason", None)
                task.pop("cancelled", None)
                task.pop("error_message", None)
                _clear_generation_times(task)
            elif task.get("status") == "queued" and not _queue_order_value(task.get("queue_order")):
                task["queue_order"] = _next_queue_order(owner)
            changed.append(task)
        _save()
        views = [_public(task) for task in changed]
    return {"ok": True, "queued": True, "tasks": views}


def execute(owner: str, task_id=None, *, batch: bool = False) -> dict:
    """把已排队的任务提交到本机执行。

    职责：单条必须已经是 ``queued``。批量提交这个调用方当前所有排队任务，不看选择子集，
    并按 ``queue_order`` 从小到大进入串行调度。``comfyui`` 和没有后端的任务仍走 Comfy。
    ``tela_video`` 不再要求 API 图。同一时刻整台宿主只跑一条视频任务。
    参数：``owner`` 是调用方；``task_id`` 是单条句柄；``batch`` 为真时忽略句柄。
    返回值：``{"ok", "queued", "tasks"}``。刚提交时状态仍是 ``queued``，轮到才变 ``running``。
    副作用：核对通过后交给串行调度。核对失败的任务标成 ``failed``。
    """
    from services.tools import video_run

    if batch:
        with _lock:
            _load()
            queued = [
                task for task in _tasks.values()
                if task.get("owner") == owner and task.get("status") == "queued"
            ]
            queued.sort(key=_queue_sort_key)
            ids = [task["id"] for task in queued]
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
        if raw.get("backend") == _TELA:
            view = _public(raw)
            try:
                _validate_tela(owner, raw)
            except VideoError as exc:
                mark_status(owner, item, "failed", error_code=exc.code)
                raise
            _submit_dispatch(owner, item, backend=_TELA)
            started.append(view)
            continue
        if raw.get("pack_grant") and not raw.get("graph_grant"):
            mark_status(owner, item, "failed", error_code="pack_not_director")
            raise VideoError("pack_not_director", "这份草稿仍绑着旧的参考包授权，请重新选择 API 图。")
        try:
            snapshot = video_run.prepare(owner, _public(raw), seed=seed)
        except VideoError as exc:
            mark_status(owner, item, "failed", error_code=exc.code)
            raise
        view = _public(raw)
        _submit_dispatch(owner, item, backend=_COMFY, snapshot=snapshot)
        started.append(view)
    return {"ok": True, "queued": True, "tasks": started}


def dequeue(owner: str, task_id) -> dict:
    """把一条排队任务移回草稿。

    职责：只改 ``queued`` 任务。清掉 ``queue_order``，不删除记录，也不取消已经开始的生成。
    参数：``owner`` 是调用方；``task_id`` 是 ``vt_`` 句柄。
    返回值：``{"ok", "queued", "tasks"}``，风格和 ``enqueue`` 相同。
    副作用：写任务表。不是排队中时抛 ``VideoError(request_invalid)``。
    """
    raw = _load_owned(owner, task_id)
    if raw.get("status") != "queued":
        raise VideoError("request_invalid", "只有排队中的任务可以移出队列。")
    with _lock:
        _load()
        task = _tasks.get(raw["id"])
        if not task or task.get("owner") != owner:
            raise VideoError("handle_invalid", "没有这个任务。")
        if task.get("status") != "queued":
            raise VideoError("request_invalid", "只有排队中的任务可以移出队列。")
        task["status"] = "draft"
        task.pop("queue_order", None)
        _clear_sampling(task)
        _save()
        view = _public(task)
    return {"ok": True, "queued": False, "tasks": [view]}


def reorder(owner: str, task_ids) -> dict:
    """重写这个调用方排队任务的顺序。

    职责：按传入的 ``vt_`` 列表把 ``queue_order`` 写成 1、2、3。没点到的排队任务留在后面，
    并保持原来的相对顺序。未知句柄、别人的任务和不是排队中的句柄忽略。
    参数：``owner`` 是调用方；``task_ids`` 是句柄列表。
    返回值：``{"ok", "tasks"}``。``tasks`` 是重排后的排队任务公开视图。
    副作用：写任务表。列表不合格时抛 ``VideoError(request_invalid)``。
    """
    if not isinstance(task_ids, list):
        raise VideoError("request_invalid", "重排队列要给任务列表。")
    with _lock:
        _load()
        queued = [
            task for task in _tasks.values()
            if task.get("owner") == owner and task.get("status") == "queued"
        ]
        queued.sort(key=_queue_sort_key)
        chosen = []
        seen = set()
        by_id = {task["id"]: task for task in queued}
        for item in task_ids:
            if not isinstance(item, str) or item in seen:
                continue
            task = by_id.get(item)
            if task is None:
                continue
            chosen.append(task)
            seen.add(item)
        rest = [task for task in queued if task["id"] not in seen]
        ordered = chosen + rest
        for index, task in enumerate(ordered, start=1):
            task["queue_order"] = index
        _save()
        views = [_public(task) for task in ordered]
    return {"ok": True, "tasks": views}


def cancel(owner: str, task_id) -> dict:
    """中止一条正在执行或仍在调度队列里等待的任务。

    职责：``running`` 的任务通知 Comfy 或 tela 停下，并标成 ``failed``。
    还在调度队列里等待的 ``queued`` 任务移回 ``draft``，不会再跑。
    草稿、已完成、失败，以及只入队还没提交执行的任务，返回 ``任务未在执行中``。
    参数：``owner`` 是调用方；``task_id`` 是 ``vt_`` 句柄。
    返回值：``{"ok", "cancelled", "task"}``。
    副作用：可能打断本机渲染。找不到任务时抛 ``VideoError(handle_invalid)``。
    """
    raw = _load_owned(owner, task_id)
    task_key = raw["id"]
    pending = False
    current = False
    event = None
    with _dispatch_cv:
        if isinstance(_dispatch_current, dict) and _dispatch_current.get("id") == task_key:
            current = True
            event = _dispatch_current.get("cancel_event")
        kept = []
        for job in _dispatch_jobs:
            if job.get("id") == task_key and job.get("owner") == owner:
                pending = True
                event = job.get("cancel_event")
                continue
            kept.append(job)
        if pending:
            _dispatch_jobs[:] = kept
            _dispatch_submitted.discard(task_key)
            _dispatch_cv.notify_all()
    if pending and not current and raw.get("status") == "queued":
        with _lock:
            _load()
            task = _tasks.get(task_key)
            if not task or task.get("owner") != owner:
                raise VideoError("handle_invalid", "没有这个任务。")
            if task.get("status") == "queued":
                task["status"] = "draft"
                task.pop("queue_order", None)
                _clear_sampling(task)
                _save()
                view = _public(task)
                view["cancelled"] = True
                return {"ok": True, "cancelled": True, "task": view}
        raw = _load_owned(owner, task_key)
    if raw.get("status") != "running" and not current:
        raise VideoError("request_invalid", "任务未在执行中")
    if raw.get("status") == "running" and not current:
        mark_status(owner, task_key, "failed", error_code=_CANCEL_CODE)
        view = _public(_load_owned(owner, task_key))
        view["cancelled"] = True
        view["error_message"] = _CANCEL_MESSAGE
        return {"ok": True, "cancelled": True, "task": view}
    if isinstance(event, threading.Event):
        event.set()
    from services.tools import tela_run, video_run

    tela_run.request_cancel(task_key)
    video_run.request_cancel(task_key)
    deadline = time.time() + 5
    while time.time() < deadline:
        latest = _load_owned(owner, task_key)
        if latest.get("status") != "running" and latest.get("status") != "queued":
            break
        time.sleep(0.05)
    latest = _load_owned(owner, task_key)
    if latest.get("status") == "running":
        mark_status(owner, task_key, "failed", error_code=_CANCEL_CODE)
        latest = _load_owned(owner, task_key)
    view = _public(latest)
    if latest.get("status") == "failed" and (
        latest.get("cancelled") is True or latest.get("error_code") == _CANCEL_CODE
    ):
        view["cancelled"] = True
        view["error_message"] = _CANCEL_MESSAGE
        return {"ok": True, "cancelled": True, "task": view}
    if latest.get("status") in ("done", "failed"):
        raise VideoError("request_invalid", "任务未在执行中")
    view["cancelled"] = True
    return {"ok": True, "cancelled": True, "task": view}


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


def stored_backend(owner: str, task_id) -> str | None:
    """读取一条任务已经记下的后端。

    职责：没有任务，或后端不是两个已知值时，返回 None。不改状态。
    参数：``owner`` 是调用方；``task_id`` 是句柄。
    返回值：``comfyui``、``tela_video`` 或 None。
    副作用：可能读任务文件。
    """
    with _lock:
        _load()
        task = _tasks.get(task_id) if isinstance(task_id, str) else None
        if not task or task.get("owner") != owner:
            return None
        backend = task.get("backend")
    return backend if backend in (_COMFY, _TELA) else None


def referenced_image_handles(*, prefix: str | None = None) -> set[str]:
    """当前任务表里出现过的参考图句柄。

    职责：给本地参考图清理核对引用。不改任务。
    参数：``prefix`` 为 ``ri_`` 或 ``ver_`` 时只收这类句柄。
    返回值：句柄集合。
    副作用：可能读任务文件。
    """
    found = set()
    with _lock:
        _load()
        for task in _tasks.values():
            handles = task.get("image_handles")
            if not isinstance(handles, list):
                continue
            for handle in handles:
                if not isinstance(handle, str) or _IMAGE.fullmatch(handle) is None:
                    continue
                if prefix and not handle.startswith(prefix):
                    continue
                found.add(handle)
    return found


def contains(owner: str, task_id) -> bool:
    """这个调用方是否已经有这条任务。

    职责：给协议层判断要不要先更新。不改状态。
    参数：``owner`` 是调用方；``task_id`` 是句柄。
    返回值：有则为 True。
    副作用：可能读任务文件。
    """
    return stored_backend(owner, task_id) is not None or _owned_any(owner, task_id)


def preview_file_ready(owner: str, task_id) -> bool:
    """成品是否已经在授权目录里。

    职责：只回答是或否。不读文件字节，也不把路径交出去。
    参数：``owner`` 是调用方；``task_id`` 是句柄。
    返回值：任务已是 ``done`` 且文件在授权目录里时为 True。
    副作用：可能列出授权目录的第一层。
    """
    from services.tools.output_grant import grants

    try:
        raw = _load_owned(owner, task_id)
        directory = grants().directory(raw.get("output_grant"))
    except VideoError:
        return False
    if raw.get("status") != "done":
        return False
    return _locate_copied(directory, raw) is not None


def launch_tela(owner: str, task_id: str, *, audit_call: bool = True) -> dict:
    """启动一条已经确认的 tela 任务。

    职责：草稿先标成排队，然后启动一次 ``tela render``。已经在排队的直接启动。
    参数：``owner`` 是调用方；``task_id`` 是句柄；``audit_call`` 为真时记一条协议审计。
    返回值：启动前的任务视图。状态可能仍是 ``queued``。
    副作用：核对授权后启动后台进程。失败时把任务标成 ``failed``。
    """
    raw = _load_owned(owner, task_id)
    if raw.get("backend") != _TELA:
        raise VideoError("backend_invalid", "这不是 tela 视频任务。")
    if raw.get("status") == "draft":
        enqueue(owner, task_id)
        raw = _load_owned(owner, task_id)
    view = _public(raw)
    try:
        _validate_tela(owner, raw)
    except VideoError as exc:
        mark_status(owner, task_id, "failed", error_code=exc.code)
        raise
    _submit_dispatch(owner, task_id, backend=_TELA, audit_call=audit_call)
    return view


def _owned_any(owner: str, task_id) -> bool:
    """任务是否属于这个调用方，不管有没有后端字段。

    职责：旧的 Comfy 任务没有 backend。``contains`` 仍要认出它们。
    参数：``owner`` 是调用方；``task_id`` 是句柄。
    返回值：属于则为 True。
    副作用：可能读任务文件。
    """
    with _lock:
        _load()
        task = _tasks.get(task_id) if isinstance(task_id, str) else None
    return bool(task and task.get("owner") == owner)


def _wants_tela(body: dict, handoff) -> bool:
    """这次请求是不是要走 tela。

    职责：后端和交接必须一致。缺省后端不是 tela。
    参数：``body`` 是任务对象；``handoff`` 是交接信封或 None。
    返回值：要走 tela 时为 True。
    副作用：两边冲突或写出第三种后端时抛 ``VideoError(backend_invalid)``。
    """
    backend = body.get("backend")
    handoff_tela = isinstance(handoff, dict) and (
        handoff.get("provider") == _TELA or handoff.get("op") == "create_tela_video_task"
    )
    if backend == _TELA or handoff_tela:
        if backend not in (None, "", _TELA):
            raise VideoError("backend_invalid", "后端只能是 comfyui 或 tela_video。")
        return True
    if backend not in (None, "", _COMFY):
        raise VideoError("backend_invalid", "后端只能是 comfyui 或 tela_video。")
    return False


def _create_tela(owner: str, body: dict, handoff) -> dict:
    """新建一条 tela 任务。

    职责：核对授权和规格，状态固定为 ``draft``。不启动进程。
    参数：``owner`` 是调用方；``body`` 是任务对象；``handoff`` 是交接信封。
    返回值：任务视图。
    副作用：写入任务表。
    """
    from services.tools.output_grant import grants
    from services.tools.protocol import require_tela_grant

    require_tela_grant(owner, "create_tela_video_task", "tela_video_task")
    spec = _agreed_spec(body, handoff)
    grants().directory(spec["output_grant"])
    task_id = spec.pop("id", None)
    if isinstance(task_id, str) and contains(owner, task_id):
        return _update_tela(owner, _load_owned(owner, task_id), body, handoff)
    if not isinstance(task_id, str):
        task_id = _ID + uuid.uuid4().hex
    task = {
        "id": task_id,
        "owner": owner,
        "backend": _TELA,
        "status": "draft",
        "handoff": _stored_handoff(spec, task_id),
    }
    task.update(spec)
    with _lock:
        _load()
        if task_id in _tasks:
            raise VideoError("handle_invalid", "任务句柄不正确。")
        _tasks[task_id] = task
        _save()
        return _public(task)


def _update_tela(owner: str, existing: dict, body: dict, handoff) -> dict:
    """改一条 tela 任务的规格。

    职责：不改状态，不启动进程，不留下 API 图授权。
    参数：``owner`` 是调用方；``existing`` 是当前记录；``body`` 是新字段；``handoff`` 是交接信封。
    返回值：任务视图。
    副作用：写回任务表。
    """
    from services.tools.output_grant import grants
    from services.tools.protocol import require_tela_grant

    require_tela_grant(owner, "create_tela_video_task", "tela_video_task")
    merged = dict(existing)
    merged.update({key: body[key] for key in body if key != "status"})
    merged["backend"] = _TELA
    spec = _agreed_spec(merged, handoff)
    spec.pop("id", None)
    grants().directory(spec["output_grant"])
    with _lock:
        _load()
        task = _tasks.get(existing["id"])
        if not task or task.get("owner") != owner:
            raise VideoError("handle_invalid", "没有这个任务。")
        for key in _TELA_ONLY:
            task.pop(key, None)
        task.pop("graph_grant", None)
        task.update(spec)
        task["backend"] = _TELA
        task["handoff"] = _stored_handoff(spec, existing["id"])
        _save()
        return _public(task)


def _validate_tela(owner: str, raw: dict) -> None:
    """提交前核对 tela 授权和本机路径。

    职责：不取像素，不写临时文件，也不分配成品文件名。真正准备留到串行调度轮到这一条。
    参数：``owner`` 是调用方；``raw`` 是排队中的任务。
    返回值：无。
    副作用：可能读授权和 tela 配置。失败时抛 ``VideoError``。
    """
    from services.tools import tela_run
    from services.tools.output_grant import grants
    from services.tools.protocol import require_tela_grant

    require_tela_grant(owner, "create_tela_video_task", "tela_video_task")
    output = raw.get("output_grant")
    if not isinstance(output, str) or not output:
        raise VideoError("output_dir_not_granted", "输出目录还没有授权。")
    grants().directory(output)
    tela_run._existing(tela_run.locations())


def _launch_tela(owner: str, raw: dict, *, display_name: str, audit_call: bool = True, cancel_event=None) -> None:
    """核对之后在当前线程跑完一次 render。

    职责：授权失败或规格失败时记协议审计。成功启动后也记一条。等到这次 render 结束。
    参数：``owner`` 是调用方；``raw`` 是排队中的任务；``display_name`` 是展示名；``audit_call`` 控制协议审计。
    返回值：无。
    副作用：可能启动一次 render，并记审计。审计不带文案和路径。
    """
    from services.tools import tela_run
    from services.tools.output_grant import audit
    from services.tools.protocol import require_tela_grant

    try:
        require_tela_grant(owner, "create_tela_video_task", "tela_video_task")
        snapshot = tela_run.prepare(owner, raw, display_name=display_name)
    except VideoError as exc:
        if audit_call:
            audit(
                "protocol.call", op="create_tela_video_task", caller=owner, provider=_TELA,
                ok=False, error_code=exc.code,
            )
        raise
    if audit_call:
        rating = raw.get("rating") if raw.get("rating") in ("general", "adult") else None
        audit(
            "protocol.call", op="create_tela_video_task", caller=owner, provider=_TELA,
            ok=True, rating=rating,
        )
    if isinstance(cancel_event, threading.Event):
        snapshot["cancel_event"] = cancel_event
        if cancel_event.is_set():
            tela_run._remove_tree(snapshot.get("folder"))
            raise VideoError(_CANCEL_CODE, _CANCEL_MESSAGE)
    tela_run.run_now(snapshot)


def _agreed_spec(body: dict, handoff) -> dict:
    """让任务正文和交接正文变成同一份规格。

    职责：两边都给时，对齐后的规格必须相同。交接缺失时只信任务正文。
    参数：``body`` 是任务对象；``handoff`` 是交接信封或 None。
    返回值：规范化规格。可能含 ``id``。
    副作用：不一致时抛 ``VideoError(request_invalid)``。
    """
    spec = _normalize_tela(body, task=True)
    if not isinstance(handoff, dict) or not isinstance(handoff.get("body"), dict):
        return spec
    other = _normalize_tela(handoff["body"], task=False)
    left = {key: spec[key] for key in spec if key != "id"}
    right = {key: other[key] for key in other if key != "id"}
    if left != right:
        raise VideoError("request_invalid", "交接规格和任务不一致。")
    if "id" not in spec and "id" in other:
        spec["id"] = other["id"]
    return spec


def _stored_handoff(spec: dict, task_id: str) -> dict:
    """留下可以写进任务表的交接。

    职责：只留句柄和规格。``starts_generation`` 固定为 false，避免把保存这一步当成启动。
    参数：``spec`` 是规范化规格；``task_id`` 是任务句柄。
    返回值：新的交接对象。
    副作用：无。
    """
    body = {key: spec[key] for key in _TELA_FIELDS if key in spec}
    body["id"] = task_id
    return {
        "transport": "in_process",
        "network": False,
        "provider": _TELA,
        "op": "create_tela_video_task",
        "body": body,
        "confirm": False,
        "audit": True,
        "grant": "grant_record_only",
        "resource_kind": "tela_video_task",
        "starts_generation": False,
    }


def _normalize_tela(body: dict, *, task: bool) -> dict:
    """把 tela 请求收成句柄和规格。

    职责：对齐 ``17k+5``，帧率固定 24，分级按墨水原则。拒绝量化、路径、像素、文案正文和 API 图。
    参数：``body`` 是请求对象；``task`` 为真时允许带 ``backend`` 和 ``status``，但它们不进入规格。
    返回值：新的规格。有合法 ``id`` 时带上。
    副作用：不修改 ``body``。不合法时抛 ``VideoError``。
    """
    import math

    if not isinstance(body, dict):
        raise VideoError("request_invalid", "任务必须是对象。")
    keys: set[str] = set()
    _collect_keys(body, keys)
    if "__bytes__" in keys or keys & _PIXEL_KEYS:
        raise VideoError("pixels_forbidden", "像素不能进入 tela 视频任务。")
    if keys & _PATH_KEYS:
        raise VideoError("path_forbidden", "路径不能进入 tela 视频任务。")
    if keys & _COPY_KEYS:
        raise VideoError("copy_refused", "视频文案不保存在 tela 视频任务里。")
    if keys & _QUANT_KEYS or "graph_grant" in keys:
        raise VideoError("request_invalid", "量化由宿主固定，请求不能改。" if keys & _QUANT_KEYS else "tela 生成不使用 API 图授权。")
    allowed = set(_TELA_FIELDS) | {"id"}
    if task:
        allowed |= {
            "backend", "status", "owner", "handoff", "progress_percent", "error_code",
            "failure_reason", "output_name", "queue_order", "cancelled", "error_message",
            *_TIMING_STORED, *_TIMING_EXTRA, *_SAMPLING_KEYS, "lora_stack", "model_name",
        }
    if set(body) - allowed:
        raise VideoError("request_invalid", "任务含有无法识别的字段。")
    if "fps" in body and body.get("fps") not in (None, _TELA_FPS):
        raise VideoError("request_invalid", "tela 生成的帧率是 24。")
    images = body.get("image_handles")
    ratings = body.get("image_ratings")
    if not isinstance(images, list) or not images or not isinstance(ratings, list) or len(ratings) != len(images):
        raise VideoError("handle_invalid", "图片句柄不正确。")
    seen = []
    checked = []
    for handle, rating in zip(images, ratings):
        if not isinstance(handle, str) or _IMAGE.fullmatch(handle) is None or handle in seen:
            raise VideoError("handle_invalid", "图片句柄不正确。")
        if rating not in ("general", "adult"):
            raise VideoError("rating_invalid", "分级只能是 general 或 adult。")
        seen.append(handle)
        checked.append(rating)
    segment = body.get("segment_handle")
    segment_rating = body.get("segment_rating")
    if not isinstance(segment, str) or _SEGMENT.fullmatch(segment) is None or not segment.startswith("vs_"):
        raise VideoError("handle_invalid", "段句柄不正确。")
    if segment_rating not in ("general", "adult"):
        raise VideoError("rating_invalid", "分级只能是 general 或 adult。")
    rating = "adult" if "adult" in checked or segment_rating == "adult" else "general"
    if "rating" in body and body.get("rating") != rating:
        raise VideoError("rating_invalid", "分级必须跟墨水原则一致。")
    frames = _snap_request(body, math)
    if frames % _TELA_FPS == 0:
        duration = frames // _TELA_FPS
    else:
        duration = frames / _TELA_FPS
    spec = {
        "image_handles": seen,
        "image_ratings": checked,
        "segment_handle": segment,
        "segment_rating": segment_rating,
        "output_grant": _grant(body.get("output_grant"), _GRANT, "output_dir_not_granted"),
        "frame_count": frames,
        "duration_sec": duration,
        "fps": _TELA_FPS,
        "size": _tela_size(body.get("size")),
        "steps": _tela_steps(body.get("steps")),
        "seed": _tela_seed(body.get("seed")),
        "rating": rating,
        "lora_stack": _task_lora_stack(body.get("lora_stack")),
    }
    if spec["output_grant"] is None:
        raise VideoError("output_dir_not_granted", "输出目录还没有按目录授权。")
    if "id" in body and body.get("id") not in (None, ""):
        if not isinstance(body.get("id"), str) or not body["id"].startswith(_ID) or len(body["id"]) != len(_ID) + 32:
            raise VideoError("handle_invalid", "任务句柄不正确。")
        spec["id"] = body["id"]
    return spec


def _collect_keys(value, keys: set[str]) -> None:
    """收集嵌套对象的键。

    职责：用来拒绝像素、路径和量化开关。不把正文抄出去。
    参数：``value`` 是任意 JSON 值；``keys`` 是收集用的集合。
    返回值：无。
    副作用：往 ``keys`` 里加键名。发现字节时加入 ``__bytes__``。
    """
    if isinstance(value, dict):
        for key, child in value.items():
            if isinstance(key, str):
                keys.add(key)
            _collect_keys(child, keys)
        return
    if isinstance(value, list):
        for child in value:
            _collect_keys(child, keys)
        return
    if isinstance(value, (bytes, bytearray)):
        keys.add("__bytes__")


def _snap_request(body: dict, math) -> int:
    """从时长或帧数得到对齐后的帧数。

    职责：两者都缺则拒绝。只给一个就按那个对齐。两个都给时，对齐结果必须相同。
    参数：``body`` 是 tela 请求；``math`` 是 math 模块。
    返回值：``17k+5`` 上的帧数。
    副作用：对不齐时抛 ``VideoError(duration_invalid)``。
    """
    has_duration = "duration_sec" in body and body.get("duration_sec") is not None
    has_frames = "frame_count" in body and body.get("frame_count") is not None
    if not has_duration and not has_frames:
        raise VideoError("duration_invalid", "要指定时长或帧数。")
    snapped_duration = None
    snapped_frames = None
    if has_duration:
        duration = body.get("duration_sec")
        if isinstance(duration, bool) or not isinstance(duration, (int, float)) or not math.isfinite(duration):
            raise VideoError("duration_invalid", "时长还不是一个正数。")
        if duration <= 0 or duration > 600:
            raise VideoError("duration_invalid", "时长还不是一个正数。")
        snapped_duration = _snap_frames(duration * _TELA_FPS, math)
    if has_frames:
        raw = body.get("frame_count")
        if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
            raise VideoError("duration_invalid", "时长还不是一个正数。")
        snapped_frames = _snap_frames(raw, math)
    if snapped_duration is not None and snapped_frames is not None and snapped_duration != snapped_frames:
        raise VideoError("duration_invalid", "时长和帧数对不齐。")
    return snapped_frames if snapped_frames is not None else snapped_duration


def _snap_frames(raw_frames, math) -> int:
    """把帧数对齐到 H3 的 ``17k+5``。

    职责：不足 5 帧时抬到 5。半帧向上。对齐后超过 600 秒则拒绝。
    参数：``raw_frames`` 是按 24 fps 计的帧数；``math`` 是 math 模块。
    返回值：对齐后的整数帧数。
    副作用：不是正数或超过上限时抛 ``VideoError(duration_invalid)``。
    """
    if isinstance(raw_frames, bool) or not isinstance(raw_frames, (int, float)) or not math.isfinite(raw_frames) or raw_frames <= 0:
        raise VideoError("duration_invalid", "时长还不是一个正数。")
    if raw_frames < _H3_OFFSET:
        snapped = _H3_OFFSET
    else:
        slots = int(math.floor((raw_frames - _H3_OFFSET) / _H3_STRIDE + 0.5))
        if slots < 0:
            slots = 0
        snapped = _H3_STRIDE * slots + _H3_OFFSET
    if snapped / _TELA_FPS > 600:
        raise VideoError("duration_invalid", "时长还不是一个正数。")
    return snapped


def _tela_size(value) -> str:
    """取出宽高都是 32 的倍数的尺寸。

    职责：只接受 ``宽x高``。两边都不超过 4096。
    参数：``value`` 是请求里的 ``size``。
    返回值：规范化的 ``宽x高``。
    副作用：不合法时抛 ``VideoError(size_invalid)``。
    """
    if not isinstance(value, str):
        raise VideoError("size_invalid", "尺寸必须是 32 的倍数。")
    match = re.fullmatch(r"([1-9][0-9]*)x([1-9][0-9]*)", value)
    if match is None:
        raise VideoError("size_invalid", "尺寸必须是 32 的倍数。")
    width = int(match.group(1))
    height = int(match.group(2))
    if width > _SIZE_MAX or height > _SIZE_MAX or width % 32 or height % 32:
        raise VideoError("size_invalid", "尺寸必须是 32 的倍数。")
    return f"{width}x{height}"


def _tela_steps(value) -> int:
    """取出步数。

    职责：只接受 1 到 100 的整数。布尔值不算。
    参数：``value`` 是请求里的 ``steps``。
    返回值：步数。
    副作用：不合法时抛 ``VideoError(steps_invalid)``。
    """
    if isinstance(value, bool) or not isinstance(value, int) or value < 1 or value > _STEP_MAX:
        raise VideoError("steps_invalid", "步数必须是 1 到 100 的整数。")
    return value


def _tela_seed(value) -> int:
    """取出种子。

    职责：只接受 0 到 4294967295 的整数。布尔值不算。
    参数：``value`` 是请求里的 ``seed``。
    返回值：种子。
    副作用：不合法时抛 ``VideoError(seed_invalid)``。
    """
    if isinstance(value, bool) or not isinstance(value, int) or value < 0 or value > _SEED_MAX:
        raise VideoError("seed_invalid", "种子必须是 0 到 4294967295 的整数。")
    return value


def _queue_order_value(value) -> int | None:
    """收下已经记下的排队序号。

    职责：只接受正整数。布尔值不算。
    参数：``value`` 是任务上的 ``queue_order``。
    返回值：序号。不合格时为 None。
    副作用：无。
    """
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return None
    return value


def _public_queue_order(task: dict) -> int | None:
    """公开视图里的排队序号。

    职责：只有还在排队的任务带序号。开始、结束或移出队列后为 None。
    参数：``task`` 是内存里的任务。
    返回值：序号或 None。
    副作用：无。
    """
    if task.get("status") != "queued":
        return None
    return _queue_order_value(task.get("queue_order"))


def _next_queue_order(owner) -> int:
    """给这个调用方的队尾分配下一个序号。

    职责：取当前排队任务里最大的 ``queue_order`` 再加一。调用方需已持有 ``_lock``。
    参数：``owner`` 是调用方工具名。
    返回值：新的序号，从 1 起。
    副作用：无。
    """
    highest = 0
    if not isinstance(owner, str):
        return 1
    for task in _tasks.values():
        if task.get("owner") != owner or task.get("status") != "queued":
            continue
        order = _queue_order_value(task.get("queue_order"))
        if order is not None and order > highest:
            highest = order
    return highest + 1


def _queue_sort_key(task: dict) -> tuple:
    """排队任务的执行顺序。

    职责：有序号的按序号从小到大。没有序号的旧记录排在后面，并保持原来的相对位置。
    参数：``task`` 是内存里的任务。
    返回值：排序键。
    副作用：无。
    """
    order = _queue_order_value(task.get("queue_order"))
    if order is None:
        return (1, 0, task.get("id") or "")
    return (0, order, task.get("id") or "")


def _submit_dispatch(owner: str, task_id: str, *, backend: str, snapshot=None, audit_call: bool = True) -> None:
    """把一条已核对的排队任务交给串行调度。

    职责：同一条任务不会重复入调度。调用方立刻返回，任务仍是 ``queued``。
    参数：``owner`` 是调用方；``task_id`` 是句柄；``backend`` 是后端；
    ``snapshot`` 是 Comfy 快照；``audit_call`` 控制 tela 协议审计。
    返回值：无。
    副作用：可能启动调度线程。
    """
    job = {
        "owner": owner,
        "id": task_id,
        "backend": backend,
        "snapshot": snapshot,
        "audit_call": audit_call,
        "cancel_event": threading.Event(),
    }
    with _dispatch_cv:
        if task_id in _dispatch_submitted:
            return
        _dispatch_submitted.add(task_id)
        _dispatch_jobs.append(job)
        _ensure_dispatch_thread()
        _dispatch_cv.notify_all()


def _ensure_dispatch_thread() -> None:
    """保证串行调度线程在跑。

    职责：进程里只有一条视频调度线程。调用方需已持有 ``_dispatch_cv``。
    参数：无。
    返回值：无。
    副作用：必要时启动守护线程。
    """
    global _dispatch_thread
    if _dispatch_thread is not None and _dispatch_thread.is_alive():
        return
    thread = threading.Thread(target=_dispatch_loop, name="video-dispatch", daemon=True)
    _dispatch_thread = thread
    thread.start()


def _dispatch_loop() -> None:
    """按提交顺序一次跑一条视频任务。

    职责：上一条到 ``done`` 或 ``failed`` 之后才取下一条。一条失败不挡住后面的任务。
    参数：无。
    返回值：无。
    副作用：跑 Comfy 或 tela，并改任务状态。
    """
    global _dispatch_busy, _dispatch_current
    while True:
        with _dispatch_cv:
            while not _dispatch_jobs:
                _dispatch_cv.wait()
            job = _dispatch_jobs.pop(0)
            _dispatch_busy = True
            _dispatch_current = job
        try:
            _run_dispatch_job(job)
        except VideoError as exc:
            try:
                event = job.get("cancel_event")
                code = _CANCEL_CODE if isinstance(event, threading.Event) and event.is_set() else exc.code
                mark_status(job.get("owner"), job.get("id"), "failed", error_code=code)
            except Exception:
                pass
        except Exception:
            try:
                event = job.get("cancel_event")
                code = _CANCEL_CODE if isinstance(event, threading.Event) and event.is_set() else "request_invalid"
                mark_status(job.get("owner"), job.get("id"), "failed", error_code=code)
            except Exception:
                pass
        finally:
            with _dispatch_cv:
                _dispatch_submitted.discard(job.get("id"))
                _dispatch_current = None
                _dispatch_busy = False
                _dispatch_cv.notify_all()


def _run_dispatch_job(job: dict) -> None:
    """真正开始一条已经轮到的任务。

    职责：任务已经不在排队就跳过。tela 在这时才准备临时文件和成品文件名。
    参数：``job`` 是调度记录。
    返回值：无。
    副作用：可能跑生成。失败时把任务标成 ``failed``。
    """
    owner = job.get("owner")
    task_id = job.get("id")
    if not isinstance(owner, str) or not isinstance(task_id, str):
        return
    try:
        raw = _load_owned(owner, task_id)
    except VideoError:
        return
    if raw.get("status") != "queued":
        return
    event = job.get("cancel_event")
    if isinstance(event, threading.Event) and event.is_set():
        mark_status(owner, task_id, "failed", error_code=_CANCEL_CODE)
        return
    if job.get("backend") == _TELA or raw.get("backend") == _TELA:
        view = _public(raw)
        try:
            _launch_tela(
                owner, raw, display_name=view.get("display_name") or "",
                audit_call=job.get("audit_call") is not False,
                cancel_event=event if isinstance(event, threading.Event) else None,
            )
        except VideoError as exc:
            code = _CANCEL_CODE if isinstance(event, threading.Event) and event.is_set() else exc.code
            mark_status(owner, task_id, "failed", error_code=code)
        return
    snapshot = job.get("snapshot")
    if not isinstance(snapshot, dict):
        mark_status(owner, task_id, "failed", error_code="request_invalid")
        return
    snapshot = dict(snapshot)
    if isinstance(event, threading.Event):
        snapshot["cancel_event"] = event
    from services.tools import video_run

    video_run.run_now(snapshot)
    if isinstance(event, threading.Event) and event.is_set():
        latest = _load_owned(owner, task_id)
        if latest.get("status") == "running":
            mark_status(owner, task_id, "failed", error_code=_CANCEL_CODE)


def wait_for_idle(timeout: float = 5) -> None:
    """等串行调度把已经提交的视频任务跑完。

    职责：检查用来观察成品是否落地。正式页面不等这条。
    参数：``timeout`` 是最多等的秒数。
    返回值：无。
    副作用：阻塞到调度空闲或超时。
    """
    deadline = time.time() + max(0.0, float(timeout) if isinstance(timeout, (int, float)) else 5)
    with _dispatch_cv:
        while _dispatch_jobs or _dispatch_busy:
            remaining = deadline - time.time()
            if remaining <= 0:
                return
            _dispatch_cv.wait(remaining)


def reset_for_tests() -> None:
    """清空内存里的任务。

    职责：检查之间使用。不删别的工具的数据。
    参数：无。
    返回值：无。
    副作用：先等串行调度结束，再清空进程内任务表，忘掉已加载标记，并把记时的钟恢复成 ``time.time``。
    """
    global _loaded, _clock, _dispatch_current
    wait_for_idle()
    with _dispatch_cv:
        _dispatch_jobs.clear()
        _dispatch_submitted.clear()
        _dispatch_current = None
    with _lock:
        _tasks.clear()
        _loaded = False
        _clock = time.time
