"""宿主页面上的系统文件选择。

职责：输出目录用系统文件夹选择，Director 包用系统的单个 JSON 文件选择，
本地参考图用系统的多选图片对话框。路径只留在宿主进程。交给页面的是一次性选择号
和显示名，显示名只有文件夹名或文件名。
参数：无。本模块没有进程入口。
返回值：无。
副作用：在内存里暂存选中的路径，直到被取走或放弃。
"""

from __future__ import annotations

import os
import threading
import uuid

from services.tools.video_host import VideoError

_CHOICE = "hc_"
_KINDS = ("pick_output_directory", "pick_comfy_api_graph", "pick_reference_images", "pick_keyframe_images")
_IMAGE_KINDS = ("pick_reference_images", "pick_keyframe_images")
_IMAGE_TYPES = (
    ("Images", "*.png *.jpg *.jpeg *.webp"),
    ("PNG", "*.png"),
    ("JPEG", "*.jpg *.jpeg"),
    ("WebP", "*.webp"),
)
_lock = threading.Lock()
_pending: dict[str, str | list[str]] = {}
_opener = None


def set_opener(opener) -> None:
    """检查时换成不弹窗的选择函数。

    职责：测试传入 ``kind -> 路径或 None``。传 None 恢复系统对话框。
    参数：``opener`` 是可调用对象或 None。
    返回值：无。
    副作用：替换进程内的选择函数。
    """
    global _opener
    _opener = opener


def reset_for_tests() -> None:
    """清空还没取走的选择。

    职责：检查之间使用。不删已经写入的授权记录。
    参数：无。
    返回值：无。
    副作用：清空内存里的待选路径，并恢复系统对话框。
    """
    global _opener
    with _lock:
        _pending.clear()
        _opener = None


def display_name(path: str) -> str:
    """从路径取出给面板看的名字。

    职责：只留最后一段。没有分隔符、没有 ``..``、没有换行。
    参数：``path`` 是宿主自己的路径。
    返回值：文件夹名或文件名。取不出来时是空字符串。
    副作用：无。
    """
    if not isinstance(path, str) or not path.strip():
        return ""
    name = os.path.basename(path.rstrip("/\\"))
    if not name or name in (".", ".."):
        return ""
    if any(mark in name for mark in ("/", "\\", "\n", "\r", "..")):
        return ""
    return name[:80]


def choose(kind: str, *, reuse: bool = False) -> dict:
    """弹出一次系统选择并暂存路径。

    职责：目录必须已存在。包必须是一个已存在的 ``.json`` 文件。参考图必须是已存在的图片文件。
    取消时不暂存。``reuse`` 为真且已经有仍存在的输出目录授权时，不再弹文件夹框，沿用那次授权。
    参数：``kind`` 是 ``pick_output_directory``、``pick_comfy_api_graph``、``pick_reference_images`` 或 ``pick_keyframe_images``。
    返回值：``choice`` 和 ``display_name``。多选时另有 ``display_names``。没有路径。
    副作用：可能弹出系统对话框，并在内存里记下路径。复用时不弹窗。
    """
    if kind not in _KINDS:
        raise VideoError("request_invalid", "未知的宿主请求。")
    if reuse and kind == "pick_output_directory":
        remembered = _remembered_output()
        if remembered is not None:
            path, name = remembered
            token = _CHOICE + uuid.uuid4().hex
            with _lock:
                _pending[token] = path
            return {"choice": token, "display_name": name}
    if kind in _IMAGE_KINDS:
        return _choose_images(kind)
    path = _open(kind)
    if not isinstance(path, str) or not path.strip():
        code = "output_dir_not_granted" if kind == "pick_output_directory" else "pack_not_director"
        raise VideoError(code, "还没有选择。")
    chosen = path.strip()
    if kind == "pick_output_directory":
        if not os.path.isdir(chosen):
            raise VideoError("output_dir_not_granted", "选定的输出目录不存在。")
    elif not os.path.isfile(chosen) or not chosen.lower().endswith(".json"):
            raise VideoError("pack_not_director", "选定的 API 图不存在。")
    name = display_name(chosen)
    if not name:
        raise VideoError("path_forbidden", "选择结果没有可以显示的名字。")
    token = _CHOICE + uuid.uuid4().hex
    with _lock:
        _pending[token] = os.path.realpath(chosen)
    return {"choice": token, "display_name": name}


def take(choice) -> str | None:
    """取走一次选择的路径。

    职责：选择号只能用一次。没有这条选择就返回 None，不猜路径。
    多选参考图请用 ``take_many``。
    参数：``choice`` 是 ``hc_`` 选择号。
    返回值：宿主路径，或 None。
    副作用：从内存里删掉这条选择。
    """
    stored = _pop(choice)
    return stored if isinstance(stored, str) else None


def take_many(choice) -> list[str] | None:
    """取走一次多选参考图的路径。

    职责：选择号只能用一次。没有这条选择就返回 None，不猜路径。
    参数：``choice`` 是 ``hc_`` 选择号。
    返回值：宿主路径列表，或 None。
    副作用：从内存里删掉这条选择。
    """
    stored = _pop(choice)
    if isinstance(stored, list):
        return [item for item in stored if isinstance(item, str) and item]
    if isinstance(stored, str) and stored:
        return [stored]
    return None


def _pop(choice):
    if not isinstance(choice, str) or not choice.startswith(_CHOICE):
        return None
    with _lock:
        return _pending.pop(choice, None)


def drop(choice) -> None:
    """放弃一次还没确认的选择。

    职责：用户取消确认时调用。不把路径交出去。
    参数：``choice`` 是选择号。
    返回值：无。
    副作用：从内存里删掉这条选择。
    """
    _pop(choice)


def _remembered_output():
    """已经记住、并且目录还在的输出授权。

    职责：给打开面板时复用。目录不在或句柄对不上就返回 None，不猜别的目录。
    参数：无。
    返回值：``(真实路径, 显示名)``，或 None。
    副作用：可能读偏好和授权记录。不弹窗。
    """
    from services.tools import output_grant, video_tasks

    prefs = video_tasks.read_prefs()
    handle = prefs.get("output_grant")
    if not isinstance(handle, str) or not handle:
        return None
    try:
        path = output_grant.grants().directory(handle)
    except VideoError:
        return None
    name = prefs.get("output_display_name") or output_grant.grants().label_for(handle) or ""
    if not isinstance(name, str) or not name or "/" in name or "\\" in name or ".." in name:
        name = display_name(path)
    if not name:
        return None
    return os.path.realpath(path), name


def _open(kind: str):
    """调用当前的选择函数。

    职责：测试替换过就用替换的。否则用系统对话框。
    参数：``kind`` 是选择种类。
    返回值：路径或 None。
    副作用：可能弹出对话框。
    """
    opener = _opener or _system_open
    try:
        return opener(kind)
    except VideoError:
        raise
    except Exception as exc:
        raise VideoError("request_invalid", "系统选择没有打开。") from exc


def _choose_images(kind: str = "pick_reference_images") -> dict:
    """弹出多选图片对话框并暂存路径。

    职责：只接受已经存在的文件。显示名只有文件名。
    参数：``kind`` 是 ``pick_reference_images`` 或 ``pick_keyframe_images``。
    返回值：``choice``、``display_name`` 和 ``display_names``。
    副作用：可能弹窗，并在内存里记下路径。
    """
    raw = _open(kind)
    paths = _as_paths(raw)
    if not paths:
        raise VideoError("request_invalid", "还没有选择。")
    stored = []
    names = []
    for path in paths:
        chosen = path.strip()
        if not os.path.isfile(chosen):
            raise VideoError("request_invalid", "选定的图片不存在。")
        name = display_name(chosen)
        if not name:
            raise VideoError("path_forbidden", "选择结果没有可以显示的名字。")
        stored.append(os.path.realpath(chosen))
        names.append(name)
    token = _CHOICE + uuid.uuid4().hex
    with _lock:
        _pending[token] = stored
    shown = names[0] if len(names) == 1 else f"{len(names)} 张图片"
    return {"choice": token, "display_name": shown, "display_names": names}


def _as_paths(raw) -> list[str]:
    """把选择函数的返回值收成路径列表。

    职责：多选对话框可能返回元组。测试也可以返回单个路径。
    参数：``raw`` 是选择结果。
    返回值：非空路径列表。
    副作用：无。
    """
    if isinstance(raw, str) and raw.strip():
        return [raw.strip()]
    if isinstance(raw, (list, tuple)):
        return [item.strip() for item in raw if isinstance(item, str) and item.strip()]
    return []


def _system_open(kind: str):
    """打开系统的文件夹、JSON 文件或参考图对话框。

    职责：对话框跑在宿主进程里。取消时返回 None。
    参数：``kind`` 是选择种类。
    返回值：选中的路径、路径元组，或 None。
    副作用：弹出系统文件选择窗口。
    """
    import tkinter as tk
    from tkinter import filedialog

    root = tk.Tk()
    root.withdraw()
    try:
        root.attributes("-topmost", True)
    except Exception:
        pass
    try:
        if kind == "pick_output_directory":
            chosen = filedialog.askdirectory(title="选择输出目录")
        elif kind in _IMAGE_KINDS:
            chosen = filedialog.askopenfilenames(
                title="选择关键帧图片" if kind == "pick_keyframe_images" else "选择本地参考图",
                filetypes=list(_IMAGE_TYPES),
            )
        else:
            chosen = filedialog.askopenfilename(
                title="选择 Comfy API 图",
                filetypes=[("JSON", "*.json")],
            )
    finally:
        root.destroy()
    return chosen or None
