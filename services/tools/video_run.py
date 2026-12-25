"""把已入队的场景视频任务交给本机 Comfy。

职责：在后台占用共用队列，上传参考图，注入 API 图，提交 ``{"prompt": 图}``，
再把 history 里能下载的成品拷到授权目录。不走 ``run_director_pack``，也不取消。
参数：无。本模块没有进程入口。
返回值：无。
副作用：可能上传图片、提交本机 Comfy，并在授权目录写文件。
"""

from __future__ import annotations

import os
import re
import shutil
import sys
import tempfile
import threading

from services.tools.director_inject import apply_director_inject, apply_enqueue_seed, validate_api_graph
from services.tools.output_grant import audit, grants
from services.tools.video_host import VideoError

_ILLEGAL = set('<>\\/:*?"|')
_EXT = re.compile(r"^\.[A-Za-z0-9]{1,8}$")
_lock = threading.Lock()
_threads: list[threading.Thread] = []
_client_factory = None
_base_override = None
_active_client = None
_active_prompt_id = None
_active_task_id = None


def set_client_factory(factory) -> None:
    """检查时换成不连网的客户端。

    职责：传入 ``base -> 客户端``。传 None 恢复真正的 Comfy 客户端。
    参数：``factory`` 是可调用对象或 None。
    返回值：无。
    副作用：替换进程内的客户端工厂。
    """
    global _client_factory
    _client_factory = factory


def set_base_override(base) -> None:
    """检查时指定本机 Comfy 地址。

    职责：不读用户配置。传 None 恢复按配置读取。
    参数：``base`` 是地址或 None。
    返回值：无。
    副作用：替换进程内的地址覆盖。
    """
    global _base_override
    _base_override = base


def reset_for_tests() -> None:
    """清掉检查用的替换，并等后台线程结束。

    职责：避免一条测试的客户端漏到下一条。
    参数：无。
    返回值：无。
    副作用：等待已经启动的后台线程，最多几秒。
    """
    global _client_factory, _base_override
    wait_background()
    _client_factory = None
    _base_override = None


def wait_background(timeout: float = 5) -> None:
    """等后台入队线程结束。

    职责：检查用来观察成品是否落地。正式页面不等这条。
    先等宿主串行调度把已经提交的视频任务跑完，再等本模块自己的后台线程。
    参数：``timeout`` 是每条线程最多等的秒数。
    返回值：无。
    副作用：阻塞到线程结束或超时。
    """
    from services.tools import video_tasks

    video_tasks.wait_for_idle(timeout)
    with _lock:
        pending = list(_threads)
        _threads.clear()
    for thread in pending:
        thread.join(timeout)


def product_stem(display_name: str) -> str:
    """从任务展示名得到可以落盘的文件名主干。

    职责：去掉 Windows 非法字符和控制字符，收起空白，去掉首尾空格和末尾点。
    展示名本身不改。空结果失败，不另起名字。
    参数：``display_name`` 是任务公开视图里的展示名。
    返回值：不含扩展名的文件名。
    副作用：空名时抛 ``VideoError(request_invalid)``。
    """
    if not isinstance(display_name, str):
        raise VideoError("request_invalid", "成品文件名是空的。")
    kept = []
    for char in display_name:
        if ord(char) < 32 or char in _ILLEGAL:
            continue
        kept.append(char)
    name = " ".join("".join(kept).split()).strip().rstrip(".")
    if not name:
        raise VideoError("request_invalid", "成品文件名是空的。")
    return name


def product_filename(display_name: str, source_name: str) -> str:
    """接上成品自己的扩展名。

    职责：扩展名跟 Comfy 返回的文件名，不写死成某一种容器。
    参数：``display_name`` 是展示名；``source_name`` 是 history 里的文件名。
    返回值：授权目录里使用的文件名。
    副作用：扩展名不能用时抛 ``VideoError(request_invalid)``。
    """
    stem = product_stem(display_name)
    ext = os.path.splitext(source_name if isinstance(source_name, str) else "")[1]
    if _EXT.fullmatch(ext or "") is None:
        raise VideoError("request_invalid", "成品没有可用的扩展名。")
    return stem + ext


def allocate_output_path(directory: str, stem: str, ext: str) -> str:
    """在授权目录里挑一个还不存在的成品文件名。

    职责：``<stem><ext>`` 空着就用它。已被占用时依次试 ``<stem>_02<ext>``、``_03``，
    两位补零，和现有 ``02d`` 风格一致。不覆盖、不删除已有文件。
    参数：``directory`` 是授权目录；``stem`` 是不含扩展名的主干；``ext`` 是带点的扩展名。
    返回值：目录里还不存在的文件名，不含路径。
    副作用：只查看目录里的文件名。名字或目录不合格时抛 ``VideoError``。
    """
    if not isinstance(directory, str) or not directory:
        raise VideoError("output_dir_not_granted", "输出目录还没有授权。")
    if not isinstance(stem, str) or not stem or "/" in stem or "\\" in stem or stem in (".", "..") or ".." in stem:
        raise VideoError("request_invalid", "成品文件名是空的。")
    if not isinstance(ext, str) or _EXT.fullmatch(ext or "") is None:
        raise VideoError("request_invalid", "成品没有可用的扩展名。")
    real_dir = os.path.realpath(directory)
    if not os.path.isdir(real_dir):
        raise VideoError("output_dir_not_granted", "输出目录还没有授权。")
    candidate = stem + ext
    if not os.path.lexists(os.path.join(real_dir, candidate)):
        return candidate
    index = 2
    while index < 10000:
        candidate = f"{stem}_{index:02d}{ext}"
        if not os.path.lexists(os.path.join(real_dir, candidate)):
            return candidate
        index += 1
    raise VideoError("request_invalid", "授权目录里没有可用的成品文件名。")


def comfy_base() -> str:
    """本机 Comfy 的地址。

    职责：沿用出图同一份配置。检查可以覆盖。没有地址就失败，不猜安装目录。
    参数：无。
    返回值：基址。
    副作用：可能读取配置。失败时抛 ``VideoError(request_invalid)``。
    """
    if isinstance(_base_override, str) and _base_override:
        return _base_override
    _ensure_poc()
    import comfy_poc

    try:
        config = comfy_poc.load_config()
    except Exception as exc:
        raise VideoError("request_invalid", "本机 Comfy 还没有配置。") from exc
    base = config.get("comfy_url") if isinstance(config, dict) else None
    if not isinstance(base, str) or not base:
        raise VideoError("request_invalid", "本机 Comfy 还没有配置。")
    return base


def prepare(owner: str, task: dict, *, seed: int) -> dict:
    """在标成 queued 之前核对这一次能不能跑。

    职责：输出目录、API 图、文案、参考图、种子节点和成品文件名都要先过。
    任务必须已经是排队中。参考包身份失败关闭。这里不上传，也不提交。
    参数：``owner`` 是调用方；``task`` 是公开任务视图；``seed`` 是这次的非 0 种子。
    返回值：后台线程使用的快照。不含路径给面板。
    副作用：读授权文件、关键帧图和 API 图。失败时抛 ``VideoError``。
    """
    from services.tools import protocol

    if task.get("status") != "queued":
        raise VideoError("request_invalid", "只有排队中的任务可以提交。")
    output = task.get("output_grant")
    pack_handle = task.get("graph_grant")
    if not isinstance(output, str) or not output:
        raise VideoError("output_dir_not_granted", "输出目录还没有授权。")
    if isinstance(task.get("pack_grant"), str) and str(task.get("pack_grant")).startswith("pk_"):
        raise VideoError("pack_not_director", "这份草稿仍绑着旧的参考包授权，请重新选择 API 图。")
    if not isinstance(pack_handle, str) or not pack_handle.startswith("ag_"):
        raise VideoError("pack_not_director", "还没有 Comfy API 图授权。")
    directory = grants().directory(output)
    graph = grants().read_graph(pack_handle)
    validate_api_graph(graph)
    handles = task.get("image_handles")
    if not isinstance(handles, list) or not handles:
        raise VideoError("images_not_ready", "所选图片尚未全部就绪。")
    images = []
    for handle in handles:
        raw, width, height = protocol.load_referable_png(handle)
        images.append({"bytes": raw, "width": width, "height": height})
    text = protocol.load_segment_text(task.get("segment_handle"))
    duration = task.get("duration_sec")
    if duration is None:
        raise VideoError("duration_invalid", "时长还不是一个正数。")
    product_stem(task.get("display_name"))
    apply_enqueue_seed(graph, seed)
    base = comfy_base()
    return {
        "owner": owner,
        "id": task["id"],
        "graph": graph,
        "images": images,
        "prompt": text,
        "duration": duration,
        "frame_rate": task.get("fps"),
        "display_name": task.get("display_name"),
        "output_dir": directory,
        "seed": seed,
        "base": base,
        "lora_stack": list(task.get("lora_stack") or []),
    }


def start(snapshot: dict) -> None:
    """在后台跑这一份快照。

    职责：调用方立刻返回。共用队列会堵住后台线程，不会堵住面板请求。
    宿主串行调度也可以直接调用 ``run_now``，不再另开线程。
    参数：``snapshot`` 是 ``prepare`` 的返回值。
    返回值：无。
    副作用：启动一条后台线程。
    """
    thread = threading.Thread(target=_guarded, args=(snapshot,), daemon=True)
    with _lock:
        _threads.append(thread)
    thread.start()


def run_now(snapshot: dict) -> None:
    """在当前线程跑完这一份快照。

    职责：给宿主串行调度用。返回时任务已经是 ``done`` 或 ``failed``。
    参数：``snapshot`` 是 ``prepare`` 的返回值。
    返回值：无。
    副作用：可能上传、提交 Comfy，并改任务状态。
    """
    _guarded(snapshot)


def request_cancel(task_id: str) -> None:
    """请求停下当前这条 Comfy 视频任务。

    职责：尽力 ``POST /interrupt``，若还在排队再 ``POST /queue`` 删除。
    打断请求失败也不抛出，调用方仍把任务标成已中止。
    参数：``task_id`` 是任务句柄。
    返回值：无。
    副作用：可能向本机 Comfy 发中断。
    """
    with _lock:
        client = _active_client
        prompt_id = _active_prompt_id
        active_id = _active_task_id
    if active_id != task_id or not isinstance(prompt_id, str) or not prompt_id:
        return
    _interrupt_prompt(client, prompt_id)


def _guarded(snapshot: dict) -> None:
    """跑完或失败后改任务状态。

    职责：成功留在 ``done``。失败退回 ``draft``，方便再删或再入队。不实现取消。
    参数：``snapshot`` 是后台快照。
    返回值：无。
    副作用：可能改任务状态，并记审计。审计不带文案和路径。
    """
    from services.tools import video_tasks

    cancelled = _cancel_requested(snapshot)
    try:
        from services.tools.comfy_queue import shared_queue

        shared_queue.run("video", lambda: _execute(snapshot), cancel_event=snapshot.get("cancel_event"))
        cancelled = cancelled or _cancel_requested(snapshot)
        if cancelled:
            raise VideoError("user_cancelled", "任务已被用户中止")
    except VideoError as exc:
        code = "user_cancelled" if cancelled or exc.code == "user_cancelled" or _cancel_requested(snapshot) else exc.code
        video_tasks.mark_status(snapshot["owner"], snapshot["id"], "failed", error_code=code)
        audit("video.run", op="execute_video_task", caller=snapshot["owner"], ok=False, error_code=code)
        return
    except Exception:
        if cancelled or _cancel_requested(snapshot):
            video_tasks.mark_status(snapshot["owner"], snapshot["id"], "failed", error_code="user_cancelled")
            audit("video.run", op="execute_video_task", caller=snapshot["owner"], ok=False, error_code="user_cancelled")
            return
        video_tasks.mark_status(snapshot["owner"], snapshot["id"], "failed", error_code="request_invalid")
        audit("video.run", op="execute_video_task", caller=snapshot["owner"], ok=False, error_code="request_invalid")
        return
    finally:
        _clear_active(snapshot.get("id"))
    video_tasks.mark_status(snapshot["owner"], snapshot["id"], "done")
    audit("video.run", op="execute_video_task", caller=snapshot["owner"], ok=True)


def _execute(snapshot: dict) -> None:
    """上传、注入、提交并拷贝成品。

    职责：只使用 history 里能下载的文件。发现不了就失败，不猜 Comfy 磁盘目录。
    不改 ``filename_prefix``。等待分段超时且 Comfy 仍在排队或运行时继续等，不把任务标成失败，也不取消。
    参数：``snapshot`` 是后台快照。
    返回值：无。
    副作用：上传图片，提交本机 Comfy，在授权目录写文件。
    """
    client = _open_client(snapshot["base"])
    names = []
    sizes = []
    for image in snapshot["images"]:
        uploaded = _upload_png(client, image["bytes"])
        names.append(uploaded)
        sizes.append((image["width"], image["height"]))
    first_w, first_h = sizes[0]
    graph = apply_director_inject(
        snapshot["graph"],
        duration=snapshot["duration"],
        frame_rate=snapshot["frame_rate"],
        prompt=snapshot["prompt"],
        image_names=names,
        image_sizes=sizes,
        width=first_w,
        height=first_h,
    )
    graph = apply_enqueue_seed(graph, snapshot["seed"])
    stack = snapshot.get("lora_stack")
    if isinstance(stack, list) and stack:
        from services.tools.lora_stack import apply_lora_stack, enabled_entries

        if enabled_entries(stack):
            mapper = None
            try:
                info = client.object_info() if hasattr(client, "object_info") else None
            except Exception:
                info = None
            if isinstance(info, dict):
                import comfy_client

                mapper = lambda stored, _info=info: comfy_client.lora_workflow_name(_info, stored)
            graph = apply_lora_stack(graph, stack, workflow_name=mapper)
    prompt_id = client.submit(graph)
    from services.tools import video_tasks

    _set_active(snapshot.get("id"), client, prompt_id)
    if _cancel_requested(snapshot):
        _interrupt_prompt(client, prompt_id)
        raise VideoError("user_cancelled", "任务已被用户中止")
    video_tasks.mark_status(snapshot["owner"], snapshot["id"], "running", progress=0)

    def _on_event(event):
        if not isinstance(event, dict) or event.get("type") != "progress":
            return
        percent = event.get("percent")
        if isinstance(percent, bool) or not isinstance(percent, (int, float)):
            return
        video_tasks.mark_status(
            snapshot["owner"], snapshot["id"], "running", progress=int(percent),
        )

    entry = _wait_for_finish(client, prompt_id, _on_event, snapshot.get("cancel_event"))
    if _cancel_requested(snapshot):
        raise VideoError("user_cancelled", "任务已被用户中止")
    filename = _copy_history_product(client, entry, snapshot["output_dir"], snapshot["display_name"])
    video_tasks.note_output_name(snapshot["owner"], snapshot["id"], filename)


def _upload_png(client, raw: bytes) -> str:
    """把 PNG 字节交给已有的上传接口。

    职责：临时文件只存在宿主侧，上传时不带目录。返回值必须是文件名。
    参数：``client`` 有 ``upload_image``；``raw`` 是 PNG 字节。
    返回值：不含分隔符的文件名。
    副作用：可能向本机 Comfy 上传。临时文件会删掉。
    """
    temporary = tempfile.NamedTemporaryFile(suffix=".png", delete=False)
    try:
        temporary.write(raw)
        temporary.close()
        uploaded = client.upload_image(temporary.name)
    finally:
        try:
            os.unlink(temporary.name)
        except OSError:
            pass
    if not isinstance(uploaded, str) or not uploaded or "/" in uploaded or "\\" in uploaded:
        raise VideoError("path_forbidden", "上传结果不是文件名。")
    return uploaded


_WAIT_SLICE = 600


def _wait_timeout(exc: BaseException) -> bool:
    """这次失败是不是「等到时间还没结束」。

    职责：只认 Comfy 客户端的等待超时句子。真正的执行错误和中断不是超时。
    参数：``exc`` 是 ``wait`` 抛出的异常。
    返回值：超时为 True。
    副作用：无。
    """
    text = getattr(exc, "message", None)
    if not isinstance(text, str) or not text:
        text = str(exc)
    return "等待超时" in text


def _job_active(client, prompt_id: str) -> bool:
    """Comfy 里这次任务是不是还在排队或正在跑。

    职责：问客户端的 ``queued`` / ``running``。任一为真就继续等。问不到时也继续等，
    避免把还在跑的任务标成失败。不取消任务。
    参数：``client`` 是 Comfy 客户端；``prompt_id`` 是这次提交的 id。
    返回值：还没结束时为 True。
    副作用：可能查询本机 Comfy 的队列。
    """
    for name in ("queued", "running"):
        ask = getattr(client, name, None)
        if not callable(ask):
            continue
        try:
            if ask(prompt_id) is True:
                return True
        except Exception:
            return True
    return False


def _wait_for_finish(client, prompt_id: str, on_event, cancel_event=None):
    """等到 Comfy 真正结束。

    职责：每一段仍用现有的 ``wait``。段超时且任务还在排队或正在跑时再等一段，不标失败。
    取消事件一旦置位就中断这次等待。执行错误和中断原样抛出。
    段超时且队列里已经没有这次任务时，也原样抛出。
    参数：``client`` 有 ``wait``；``prompt_id`` 是这次提交；``on_event`` 继续转发进度；
    ``cancel_event`` 是可选的取消事件。
    返回值：成功的 history 条目。
    副作用：可能长时间占用调用方线程。取消时尽力打断 Comfy。
    """
    while True:
        if isinstance(cancel_event, threading.Event) and cancel_event.is_set():
            _interrupt_prompt(client, prompt_id)
            raise VideoError("user_cancelled", "任务已被用户中止")
        try:
            entry = client.wait(prompt_id, _WAIT_SLICE, on_event=on_event)
        except Exception as exc:
            if isinstance(cancel_event, threading.Event) and cancel_event.is_set():
                raise VideoError("user_cancelled", "任务已被用户中止") from exc
            if not _wait_timeout(exc) or not _job_active(client, prompt_id):
                raise
            continue
        if isinstance(cancel_event, threading.Event) and cancel_event.is_set():
            raise VideoError("user_cancelled", "任务已被用户中止")
        return entry


_VIDEO_EXT = {".mp4", ".webm", ".mkv", ".mov", ".m4v", ".avi"}
_AUDIO_EXT = {".mp3", ".wav", ".flac", ".aac", ".ogg"}
_IMAGE_EXT = {".gif", ".webp", ".png", ".jpg", ".jpeg", ".apng"}


def _product_rank(item: dict) -> int:
    """成品的优先顺序。

    职责：视频容器优先于音频和图片。同级里 history 原来的顺序不动。
    参数：``item`` 是可下载描述。
    返回值：越小越优先。
    副作用：无。
    """
    ext = os.path.splitext(item.get("filename") or "")[1].lower()
    if ext in _VIDEO_EXT:
        return 0
    if ext in _AUDIO_EXT:
        return 1
    if ext in _IMAGE_EXT:
        return 2
    return 9


def history_products(entry: dict) -> list[dict]:
    """从 history 里列出可以经 ``/view`` 下载的成品。

    职责：用现有的 ``output_files``（含标准桶、``ui``、``executed`` 消息）。
    不读 Comfy 的输出目录。没有可用扩展名的条目丢掉。
    参数：``entry`` 是 history 的一条记录。
    返回值：按视频、音频、图片排过的描述列表。
    副作用：可能把 PoC 目录放进导入路径。
    """
    _ensure_poc()
    import comfy_client

    ranked = []
    for index, item in enumerate(comfy_client.output_files(entry if isinstance(entry, dict) else {})):
        if _product_rank(item) > 2:
            continue
        ranked.append(( _product_rank(item), index, item))
    ranked.sort(key=lambda row: (row[0], row[1]))
    return [item for _rank, _index, item in ranked]


def _choose_product(entry: dict) -> dict:
    """从 history 里挑一个可下载的成品。

    职责：先视频，再音频，再图片。都没有就失败。不猜磁盘目录。
    参数：``entry`` 是 history 的一条记录。
    返回值：带 ``filename`` 的对象。
    副作用：找不到时抛 ``VideoError(request_invalid)``。
    """
    products = history_products(entry)
    if not products:
        raise VideoError("request_invalid", "history 没有列出成品文件，没有拷到授权目录。")
    return products[0]


def _download_product(client, entry: dict, product: dict, temporary: str) -> str | None:
    """用现有的 ``save_outputs`` 或 ``/view`` 把这一份成品下载到临时目录。

    职责：``save_outputs`` 会把 history 里能下的文件都放进临时目录。对得上文件名就用它。
    对不上再按这一条描述调用 ``download``（``/view``）。两条都失败就返回 None，交给下一条。
    不打开 Comfy 输出目录。
    参数：``client`` 可能有 ``save_outputs`` 和 ``download``；``entry`` 是 history；
    ``product`` 是选中的描述；``temporary`` 是临时目录。
    返回值：下载到的文件路径，或 None。
    副作用：可能请求本机 Comfy 的 ``/view``。
    """
    wanted = product.get("filename")
    if hasattr(client, "save_outputs"):
        try:
            saved = client.save_outputs(entry, temporary)
        except Exception:
            saved = []
        if isinstance(saved, str):
            saved = [saved]
        if isinstance(saved, list):
            for path in saved:
                if isinstance(path, str) and os.path.isfile(path) and os.path.basename(path) == wanted:
                    return path
    if hasattr(client, "download"):
        try:
            saved = client.download(product, temporary)
        except Exception:
            return None
        if isinstance(saved, str) and os.path.isfile(saved) and os.path.getsize(saved) > 0:
            return saved
    return None


def _copy_history_product(client, entry: dict, directory: str, display_name: str) -> str:
    """把 history 里能下载的成品拷进授权目录。

    职责：按优先顺序试每一条。下载失败就试下一条。全部失败则失败关闭。
    参数：``client`` 是 Comfy 客户端；``entry`` 是 history；``directory`` 是授权目录；
    ``display_name`` 是展示名。
    返回值：授权目录里的文件名。
    副作用：在授权目录写一个文件。找不到时抛 ``VideoError(request_invalid)``。
    """
    products = history_products(entry)
    if not products:
        raise VideoError("request_invalid", "history 没有列出成品文件，没有拷到授权目录。")
    for product in products:
        try:
            preferred = product_filename(display_name, product.get("filename"))
            stem, ext = os.path.splitext(preferred)
            filename = allocate_output_path(directory, stem, ext)
        except VideoError:
            continue
        temporary = tempfile.mkdtemp(prefix="mas-video-")
        try:
            saved = _download_product(client, entry, product, temporary)
            if not isinstance(saved, str) or not os.path.isfile(saved) or os.path.getsize(saved) <= 0:
                continue
            target = os.path.join(directory, filename)
            real_dir = os.path.realpath(directory)
            real_target = os.path.realpath(os.path.join(real_dir, filename))
            if os.path.dirname(real_target) != real_dir:
                raise VideoError("output_dir_not_granted", "这个输出目录没有授权。")
            if os.path.lexists(real_target):
                filename = allocate_output_path(directory, stem, ext)
                target = os.path.join(directory, filename)
                real_target = os.path.realpath(os.path.join(real_dir, filename))
                if os.path.dirname(real_target) != real_dir or os.path.lexists(real_target):
                    raise VideoError("request_invalid", "授权目录里没有可用的成品文件名。")
            part = target + ".part"
            shutil.copyfile(saved, part)
            os.replace(part, target)
            return filename
        finally:
            shutil.rmtree(temporary, ignore_errors=True)
    raise VideoError("request_invalid", "history 没有列出成品文件，没有拷到授权目录。")


def _copy_product(client, product: dict, directory: str, display_name: str) -> None:
    """把下载到的成品换成授权目录里的文件名。

    职责：同名已存在时改用带序号的新文件名，不覆盖。扩展名跟实际文件。
    不把 Comfy 的相对前缀当成输出目录。
    参数：``client`` 有 ``download``；``product`` 是 history 条目；``directory`` 是授权目录；
    ``display_name`` 是展示名。
    返回值：无。
    副作用：在授权目录写一个文件。
    """
    filename = _copy_history_product(client, {"outputs": {"0": {"videos": [product]}}}, directory, display_name)
    if not filename:
        raise VideoError("request_invalid", "history 没有列出成品文件，没有拷到授权目录。")


def _cancel_requested(snapshot: dict) -> bool:
    """这次 Comfy 任务是不是已经被要求停下。

    职责：只看快照里的 ``cancel_event``。
    参数：``snapshot`` 是后台快照。
    返回值：已取消为 True。
    副作用：无。
    """
    event = snapshot.get("cancel_event") if isinstance(snapshot, dict) else None
    return isinstance(event, threading.Event) and event.is_set()


def _set_active(task_id, client, prompt_id) -> None:
    """记下当前 Comfy 提示，供取消入口使用。

    职责：只留客户端和 prompt id，不把它们交给面板。
    参数：``task_id`` 是任务句柄；``client`` 是 Comfy 客户端；``prompt_id`` 是这次提交。
    返回值：无。
    副作用：替换进程内的当前提示引用。
    """
    global _active_client, _active_prompt_id, _active_task_id
    with _lock:
        _active_client = client
        _active_prompt_id = prompt_id if isinstance(prompt_id, str) else None
        _active_task_id = task_id if isinstance(task_id, str) else None


def _clear_active(task_id) -> None:
    """清掉当前 Comfy 提示引用。

    职责：只清这一条任务留下的引用。
    参数：``task_id`` 是任务句柄。
    返回值：无。
    副作用：可能清空进程内引用。
    """
    global _active_client, _active_prompt_id, _active_task_id
    with _lock:
        if _active_task_id == task_id or task_id is None:
            _active_client = None
            _active_prompt_id = None
            _active_task_id = None


def _interrupt_prompt(client, prompt_id: str) -> None:
    """尽力打断本机 Comfy 上的这一次提示。

    职责：先删排队，再 interrupt。客户端自己的 ``cancel`` 优先。任何失败都吞掉。
    参数：``client`` 是 Comfy 客户端；``prompt_id`` 是这次提交。
    返回值：无。
    副作用：可能请求本机 Comfy。失败时不抛出。
    """
    if client is None or not isinstance(prompt_id, str) or not prompt_id:
        return
    cancel = getattr(client, "cancel", None)
    if callable(cancel):
        try:
            cancel(prompt_id, interrupt=True)
            return
        except TypeError:
            try:
                cancel(prompt_id)
                return
            except Exception:
                pass
        except Exception:
            pass
    for path, payload in (("/queue", {"delete": [prompt_id]}), ("/interrupt", {"prompt_id": prompt_id})):
        poster = getattr(client, "_request_json", None)
        base = getattr(client, "base", None)
        if callable(poster) and isinstance(base, str) and base:
            try:
                poster(base + path, payload)
            except Exception:
                pass


def _open_client(base: str):
    """打开本机 Comfy 客户端。

    职责：检查工厂优先。否则用现成的 ``ComfyClient``。
    参数：``base`` 是基址。
    返回值：客户端。
    副作用：可能把 PoC 目录放进导入路径。
    """
    if _client_factory is not None:
        return _client_factory(base)
    _ensure_poc()
    import comfy_client

    return comfy_client.ComfyClient(base)


def _ensure_poc() -> None:
    """让本机 Comfy 客户端可以被导入。

    职责：只加入仓库里的 PoC 目录。
    参数：无。
    返回值：无。
    副作用：可能修改 ``sys.path``。
    """
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    poc = os.path.join(root, "poc", "comfyui")
    if poc not in sys.path:
        sys.path.insert(0, poc)
