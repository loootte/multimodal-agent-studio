"""把已排队的 tela 视频任务交给本机 ``tela render``。

职责：每个任务启动一个进程，用完即退出。不启动常驻 ``tela serve``，也不打开端口。
量化固定为 Phase 1。参考图像素和文案正文只在这个进程里使用，不交回沙箱。
``--preview on`` 让采样 HUD 在标准错误不是终端时也写出来。宿主只从中取出 ``step N/M``。
可执行文件、主模型、文本编码器和 ffmpeg 由宿主配置，不写死安装目录。
参数：无。本模块没有进程入口。
返回值：无。
副作用：可能读取关键帧图和文案，并在已授权的输出目录写成品。
"""

from __future__ import annotations

import os
import queue
import re
import subprocess
import tempfile
import threading

from services.tools.output_grant import audit, grants
from services.tools.video_host import TELA_QUANT, VideoError

_ENV_KEYS = {
    "executable": "MAS_TELA_BIN",
    "checkpoint": "MAS_TELA_CHECKPOINT",
    "text_encoder": "MAS_TELA_TEXT_ENCODER",
    "ffmpeg": "MAS_TELA_FFMPEG",
}
_LOCATION_KEYS = ("executable", "checkpoint", "text_encoder", "ffmpeg")
_QUANT_KEYS = frozenset({"quant", "quantization", "quant_mode"})
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_STEP = re.compile(r"\bstep\s+(\d+)\s*/\s*(\d+)", re.IGNORECASE)
_STEP_MAX = 10000
_lock = threading.Lock()
_render_lock = threading.Lock()
_threads: list[threading.Thread] = []
_override: dict | None = None
_progress_seen: list[tuple[str, int]] = []
_active_proc = None
_active_task_id = None
_CANCEL_GRACE = 1.0


def set_locations_for_tests(locations) -> None:
    """检查时替换 tela 的四个位置。

    职责：传入四个路径，或 None 恢复按环境和配置文件读取。不写安装目录。
    参数：``locations`` 是含 executable、checkpoint、text_encoder、ffmpeg 的字典，或 None。
    返回值：无。
    副作用：替换进程内的位置覆盖。
    """
    global _override
    _override = dict(locations) if isinstance(locations, dict) else None


def reset_for_tests() -> None:
    """清掉检查用的替换，并等后台进程结束。

    职责：避免一条检查的可执行文件漏到下一条。
    参数：无。
    返回值：无。
    副作用：等待已经启动的后台线程，最多几秒，并清空进度记录。
    """
    global _override
    wait_background()
    _override = None
    _progress_seen.clear()


def wait_background(timeout: float = 5) -> None:
    """等后台 ``tela render`` 结束。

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


def progress_events() -> list[tuple[str, int]]:
    """后台已经写入过的进度。

    职责：给检查看这次有没有把百分比写进任务。不交给沙箱。
    参数：无。
    返回值：``(任务句柄, 百分比)`` 列表的副本。
    副作用：无。
    """
    with _lock:
        return list(_progress_seen)


def locations() -> dict:
    """解析本机 tela 的四个路径。

    职责：检查覆盖优先，其次是环境变量，再次是数据目录里的 ``tela.json``。
    四项缺一就失败。不猜测、不写入任何预装目录。
    参数：无。
    返回值：``executable``、``checkpoint``、``text_encoder``、``ffmpeg`` 四个字符串。
    副作用：可能读取配置文件。缺配置时抛 ``VideoError(tela_unavailable)``。
    """
    if isinstance(_override, dict):
        found = _take(_override)
    else:
        found = {}
        stored = _file_locations()
        for key, env_name in _ENV_KEYS.items():
            env_value = os.environ.get(env_name)
            if isinstance(env_value, str) and env_value.strip():
                found[key] = env_value.strip()
            elif isinstance(stored.get(key), str) and stored[key].strip():
                found[key] = stored[key].strip()
    return _require_locations(found)


def build_argv(spec: dict, places: dict, *, prompt_file: str, ref_files: list[str], output_path: str) -> list[str]:
    """拼一次 ``tela render`` 的参数。

    职责：子命令固定为 render。量化固定为 Phase 1，不从规格里读。
    ``--preview on`` 让 HUD 在标准错误不是终端时也输出 ``step N/M``。
    参考图和文案用宿主临时文件注入。不包含 ``serve``。
    参数：``spec`` 是已经核对过的规格；``places`` 是四个路径；``prompt_file`` 是文案文件；
    ``ref_files`` 是参考图文件；``output_path`` 是授权目录里的成品路径。
    返回值：传给子进程的参数列表。
    副作用：规格里夹带量化开关时抛 ``VideoError(request_invalid)``。
    """
    if not isinstance(spec, dict) or set(spec) & _QUANT_KEYS:
        raise VideoError("request_invalid", "量化由宿主固定，请求不能改。")
    argv = [
        places["executable"],
        "render",
        "--checkpoint", places["checkpoint"],
        "--text-encoder", places["text_encoder"],
        "--quant", TELA_QUANT,
        "--preview", "on",
        "--size", str(spec["size"]),
        "--frames", str(spec["frame_count"]),
        "--steps", str(spec["steps"]),
        "--seed", str(spec["seed"]),
        "--prompt", "@" + prompt_file,
    ]
    for ref in ref_files:
        argv.extend(["--ref", ref])
    for flag in _lora_flags(spec, places):
        argv.extend(["--lora", flag])
    argv.extend(["-o", output_path])
    if "serve" in argv:
        raise VideoError("request_invalid", "tela 不常驻服务。")
    return argv


def prepare(owner: str, task: dict, *, display_name: str) -> dict:
    """在启动进程前备好这一次渲染。

    职责：按句柄向关键帧管理器取像素和文案，写进宿主临时文件。核对输出授权和四个路径。
    不把像素、正文或路径放进返回给面板的对象。这里只返回后台线程用的快照。
    参数：``owner`` 是调用方；``task`` 是宿主任务记录；``display_name`` 是派生的展示名。
    返回值：后台快照。
    副作用：读关键帧库和配置。失败时删掉已经写下的临时文件，并抛 ``VideoError``。
    """
    from services.tools import protocol
    from services.tools.video_run import allocate_output_path, product_filename

    if task.get("backend") != "tela_video":
        raise VideoError("backend_invalid", "这不是 tela 视频任务。")
    if task.get("status") != "queued":
        raise VideoError("request_invalid", "只有排队中的任务可以提交。")
    if set(task) & _QUANT_KEYS:
        raise VideoError("request_invalid", "量化由宿主固定，请求不能改。")
    output = task.get("output_grant")
    if not isinstance(output, str) or not output:
        raise VideoError("output_dir_not_granted", "输出目录还没有授权。")
    directory = grants().directory(output)
    places = _existing(locations())
    handles = task.get("image_handles")
    if not isinstance(handles, list) or not handles:
        raise VideoError("images_not_ready", "所选图片尚未全部就绪。")
    preferred = product_filename(display_name, "clip.mp4")
    stem, ext = os.path.splitext(preferred)
    filename = allocate_output_path(directory, stem, ext)
    output_path = os.path.join(directory, filename)
    folder = tempfile.mkdtemp(prefix="mas-tela-")
    try:
        ref_files = []
        for index, handle in enumerate(handles):
            raw, _width, _height = protocol.load_referable_png(handle)
            if not isinstance(raw, bytes) or not raw:
                raise VideoError("images_not_ready", "所选图片尚未全部就绪。")
            ref_path = os.path.join(folder, f"ref-{index}.png")
            with open(ref_path, "wb") as handle_io:
                handle_io.write(raw)
            ref_files.append(ref_path)
        text = protocol.load_segment_text(task.get("segment_handle"))
        if not isinstance(text, str) or not text.strip():
            raise VideoError("request_invalid", "没有可用的视频文案。")
        prompt_file = os.path.join(folder, "prompt.txt")
        with open(prompt_file, "w", encoding="utf-8") as handle_io:
            handle_io.write(text)
        argv = build_argv(
            task, places, prompt_file=prompt_file, ref_files=ref_files, output_path=output_path,
        )
    except Exception:
        _remove_tree(folder)
        raise
    env = dict(os.environ)
    env["TELA_FFMPEG"] = places["ffmpeg"]
    probe_name = "ffprobe.exe" if os.name == "nt" else "ffprobe"
    probe = os.path.join(os.path.dirname(places["ffmpeg"]), probe_name)
    if os.path.isfile(probe):
        env["TELA_FFPROBE"] = probe
    env.pop("TELA_OVERWRITE", None)
    return {
        "owner": owner,
        "id": task["id"],
        "argv": argv,
        "env": env,
        "folder": folder,
        "output_path": output_path,
        "output_name": filename,
    }


def start(snapshot: dict) -> None:
    """在后台跑这一次 ``tela render``。

    职责：调用方立刻返回。一个任务一个进程，不留下常驻服务。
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
    """在当前线程跑完这一次 ``tela render``。

    职责：给宿主串行调度用。返回时任务已经是 ``done`` 或 ``failed``。
    参数：``snapshot`` 是 ``prepare`` 的返回值。
    返回值：无。
    副作用：可能启动一次 render，并改任务状态。
    """
    _guarded(snapshot)


def request_cancel(task_id: str) -> None:
    """请求停下当前这条 tela 渲染。

    职责：只打断句柄对得上的进程。进程已经不在时什么都不做。
    参数：``task_id`` 是任务句柄。
    返回值：无。
    副作用：可能结束子进程。
    """
    with _lock:
        process = _active_proc
        active_id = _active_task_id
    if process is None or active_id != task_id:
        return
    _stop_process(process)


def _guarded(snapshot: dict) -> None:
    """跑完或失败后改任务状态。

    职责：成功标成 ``done``。失败标成 ``failed`` 并留下短错误码。临时文件在结束后删除。
    参数：``snapshot`` 是后台快照。
    返回值：无。
    副作用：可能改任务状态，并记审计。审计不带文案和路径。
    """
    from services.tools import video_tasks

    cancelled = _cancel_requested(snapshot)
    try:
        _execute(snapshot)
        cancelled = cancelled or _cancel_requested(snapshot)
        if cancelled:
            raise VideoError("user_cancelled", "任务已被用户中止")
    except VideoError as exc:
        code = "user_cancelled" if cancelled or exc.code == "user_cancelled" else exc.code
        if code == "user_cancelled":
            _discard_partial_output(snapshot)
        video_tasks.mark_status(snapshot["owner"], snapshot["id"], "failed", error_code=code)
        audit("tela.run", op="tela_render", caller=snapshot["owner"], ok=False, error_code=code)
        return
    except Exception:
        if cancelled or _cancel_requested(snapshot):
            _discard_partial_output(snapshot)
            video_tasks.mark_status(snapshot["owner"], snapshot["id"], "failed", error_code="user_cancelled")
            audit("tela.run", op="tela_render", caller=snapshot["owner"], ok=False, error_code="user_cancelled")
            return
        video_tasks.mark_status(snapshot["owner"], snapshot["id"], "failed", error_code="tela_failed")
        audit("tela.run", op="tela_render", caller=snapshot["owner"], ok=False, error_code="tela_failed")
        return
    finally:
        _remove_tree(snapshot.get("folder"))
        _clear_active(snapshot.get("id"))
    video_tasks.note_output_name(snapshot["owner"], snapshot["id"], snapshot["output_name"])
    video_tasks.mark_status(snapshot["owner"], snapshot["id"], "done")
    audit("tela.run", op="tela_render", caller=snapshot["owner"], ok=True)


def _execute(snapshot: dict) -> None:
    """启动一次 render 并等它退出。

    职责：标准输出里的 ``progress N`` 和标准错误 HUD 里的 ``step N/M`` 都写回任务。
    标准错误可以带路径和文件名，这里只留下步数，不保存原文。退出码不是 0 或成品没落地就失败。
    参数：``snapshot`` 是后台快照。
    返回值：无。
    副作用：创建子进程，并可能改进度。
    """
    from services.tools import video_tasks

    with _render_lock:
        video_tasks.mark_status(snapshot["owner"], snapshot["id"], "running", progress=0)
        _remember_progress(snapshot["id"], 0)
        if _cancel_requested(snapshot):
            raise VideoError("user_cancelled", "任务已被用户中止")
        try:
            process = subprocess.Popen(
                snapshot["argv"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=snapshot["env"],
                cwd=snapshot.get("folder") or None,
            )
        except OSError as exc:
            raise VideoError("tela_unavailable", "本机 tela 启动不了。") from exc
        _set_active(snapshot.get("id"), process)
        if _cancel_requested(snapshot):
            _stop_process(process)
            raise VideoError("user_cancelled", "任务已被用户中止")
        assert process.stderr is not None
        reader = threading.Thread(
            target=_read_stderr,
            args=(process.stderr, snapshot["owner"], snapshot["id"]),
            daemon=True,
        )
        reader.start()
        stdout_lines: queue.Queue = queue.Queue()

        def _pump_stdout():
            try:
                assert process.stdout is not None
                for raw_line in process.stdout:
                    stdout_lines.put(raw_line)
            except Exception:
                pass
            finally:
                stdout_lines.put(None)

        threading.Thread(target=_pump_stdout, daemon=True).start()
        try:
            while True:
                if _cancel_requested(snapshot):
                    _stop_process(process)
                    raise VideoError("user_cancelled", "任务已被用户中止")
                try:
                    raw_line = stdout_lines.get(timeout=0.2)
                except queue.Empty:
                    if process.poll() is not None:
                        break
                    continue
                if raw_line is None:
                    break
                percent = _progress_line(raw_line)
                if percent is None:
                    continue
                video_tasks.mark_status(snapshot["owner"], snapshot["id"], "running", progress=percent)
                _remember_progress(snapshot["id"], percent)
            while True:
                try:
                    raw_line = stdout_lines.get_nowait()
                except queue.Empty:
                    break
                if raw_line is None:
                    break
                percent = _progress_line(raw_line)
                if percent is None:
                    continue
                video_tasks.mark_status(snapshot["owner"], snapshot["id"], "running", progress=percent)
                _remember_progress(snapshot["id"], percent)
        finally:
            reader.join(timeout=2)
        if _cancel_requested(snapshot):
            _stop_process(process)
            raise VideoError("user_cancelled", "任务已被用户中止")
        process.wait()
        if _cancel_requested(snapshot):
            raise VideoError("user_cancelled", "任务已被用户中止")
        if process.returncode != 0 or not os.path.isfile(snapshot["output_path"]):
            raise VideoError("tela_failed", "tela 没有生成成品。")


def _read_stderr(pipe, owner: str, task_id: str) -> None:
    """读完标准错误，只把采样步数写回任务。

    职责：HUD 在管道上仍会写出 ``step N/M``。其它文字，包括路径和成品文件名，读过即丢。
    参数：``pipe`` 是子进程的标准错误；``owner`` 是调用方；``task_id`` 是任务句柄。
    返回值：无。
    副作用：可能把百分比和步数写进任务。不保存管道里的原文。
    """
    from services.tools import video_tasks

    try:
        for raw_line in pipe:
            found = _sampling_step(raw_line)
            if found is None:
                continue
            step, steps = found
            percent = (step * 100) // steps
            video_tasks.mark_status(
                owner, task_id, "running", progress=percent, step=step, steps=steps,
            )
            _remember_progress(task_id, percent)
    except Exception:
        return
    finally:
        try:
            pipe.close()
        except Exception:
            pass


def _sampling_step(raw_line: bytes) -> tuple[int, int] | None:
    """从 HUD 文本里取出当前步和总步数。

    职责：只认 ``step N/M``。去掉 ANSI 颜色。``done N/M``、``N/M blocks`` 和 ``s/step`` 都不是采样步。
    同一段里有多次时用最后一次。不返回原文。
    参数：``raw_line`` 是标准错误的一段字节。
    返回值：``(当前步, 总步数)``。认不出时为 None。当前步从 1 计，且不超过总步数。
    副作用：无。
    """
    try:
        text = raw_line.decode("utf-8", errors="replace")
    except Exception:
        return None
    text = _ANSI.sub("", text)
    found = None
    for match in _STEP.finditer(text):
        step = int(match.group(1))
        steps = int(match.group(2))
        if step < 1 or steps < 1 or step > steps or steps > _STEP_MAX:
            continue
        found = (step, steps)
    return found


def _progress_line(raw_line: bytes) -> int | None:
    """从一行输出里取出百分比。

    职责：只认 ``progress N`` 或单独一个整数。其它输出忽略，避免把文案当进度。
    参数：``raw_line`` 是子进程的一行标准输出。
    返回值：0 到 100 的整数。认不出时为 None。
    副作用：无。
    """
    try:
        text = raw_line.decode("utf-8", errors="replace").strip()
    except Exception:
        return None
    if text.lower().startswith("progress "):
        text = text.split(None, 1)[1].strip()
    if not text.isdigit():
        return None
    percent = int(text)
    if percent > 100:
        return None
    return percent


def _remember_progress(task_id: str, percent: int) -> None:
    """记下一次进度，供检查核对。

    职责：只留句柄和整数。不留路径和文案。
    参数：``task_id`` 是任务句柄；``percent`` 是百分比。
    返回值：无。
    副作用：追加进程内列表。
    """
    with _lock:
        _progress_seen.append((task_id, percent))
        if len(_progress_seen) > 200:
            del _progress_seen[:-200]


def lora_directory(places: dict | None = None) -> str | None:
    """宿主配置的 LoRA 目录。

    职责：优先 ``MAS_LORA_DIR``，其次 ``tela.json`` 的 ``lora_dir``，再次
    从 checkpoint 所在目录向上最多 4 层查找已有的 ``loras``。不猜测 ``D:\\tela`` 一类安装目录。
    参数：``places`` 是已经解析的 tela 路径，可省略。
    返回值：真实目录。没有时为 None。
    副作用：可能读配置文件。
    """
    env_value = os.environ.get("MAS_LORA_DIR")
    if isinstance(env_value, str) and env_value.strip() and os.path.isdir(env_value.strip()):
        return os.path.realpath(env_value.strip())
    stored = _file_locations()
    configured = stored.get("lora_dir") if isinstance(stored, dict) else None
    if isinstance(configured, str) and configured.strip() and os.path.isdir(configured.strip()):
        return os.path.realpath(configured.strip())
    checkpoint = None
    if isinstance(places, dict):
        checkpoint = places.get("checkpoint")
    if not isinstance(checkpoint, str) or not checkpoint:
        try:
            checkpoint = locations().get("checkpoint")
        except VideoError:
            checkpoint = None
    if isinstance(checkpoint, str) and checkpoint:
        current = os.path.dirname(os.path.realpath(checkpoint))
        for _ in range(5):
            candidate = os.path.join(current, "loras")
            if os.path.isdir(candidate):
                return os.path.realpath(candidate)
            parent = os.path.dirname(current)
            if not parent or parent == current:
                break
            current = parent
    return None


def _lora_flags(spec: dict, places: dict | None = None) -> list[str]:
    """把启用的 LoRA 收成 tela ``--lora`` 参数。

    职责：每条解析到宿主 LoRA 目录内的文件，格式 ``路径:强度:branch``。
    宿主固定 Phase 1 的 W4A8 量化，预量化 4-bit 模型不能用默认的 ``:fold``。
    公开视图和审计不带这些路径。
    参数：``spec`` 是任务规格。
    返回值：``--lora`` 后面的字符串列表。
    副作用：目录未配置或文件越界时抛 ``VideoError``。
    """
    from services.tools.lora_stack import enabled_entries, normalize_lora_stack, resolve_lora_file

    stack = normalize_lora_stack(spec.get("lora_stack") if isinstance(spec, dict) else None)
    enabled = enabled_entries(stack)
    if not enabled:
        return []
    directory = lora_directory(places)
    if not directory:
        raise VideoError("lora_not_listed", "宿主还没有配置 LoRA 目录。")
    flags = []
    for item in enabled:
        path = resolve_lora_file(directory, item["name"])
        flags.append(f"{path}:{item['strength']}:branch")
    return flags


def _take(source: dict) -> dict:
    """从一份字典里抄出非空路径。

    职责：只抄四个已知键。不接受其它键当成路径来源。
    参数：``source`` 是覆盖或配置对象。
    返回值：新的字典。
    副作用：无。
    """
    found = {}
    for key in _LOCATION_KEYS:
        value = source.get(key)
        if isinstance(value, str) and value.strip():
            found[key] = value.strip()
    return found


def _require_locations(found: dict) -> dict:
    """四个路径必须齐全。

    职责：少一项就失败，不补默认安装目录。
    参数：``found`` 是已经抄出的路径。
    返回值：四个键都在的新字典。
    副作用：缺项时抛 ``VideoError(tela_unavailable)``。
    """
    if any(key not in found for key in _LOCATION_KEYS):
        raise VideoError("tela_unavailable", "本机 tela 还没有配置可执行文件、主模型、文本编码器或 ffmpeg。")
    return {key: found[key] for key in _LOCATION_KEYS}


def _existing(places: dict) -> dict:
    """确认四个路径都指向文件，并且可执行文件可以运行。

    职责：在启动前失败。不搜索其它目录。
    参数：``places`` 是 ``locations`` 的返回值。
    返回值：同一份路径。
    副作用：文件不存在或不能执行时抛 ``VideoError(tela_unavailable)``。
    """
    for key in _LOCATION_KEYS:
        if not os.path.isfile(places[key]):
            raise VideoError("tela_unavailable", "本机 tela 还没有配置可执行文件、主模型、文本编码器或 ffmpeg。")
    if os.name != "nt" and not os.access(places["executable"], os.X_OK):
        raise VideoError("tela_unavailable", "本机 tela 还没有配置可执行文件、主模型、文本编码器或 ffmpeg。")
    return places


def _file_locations() -> dict:
    """读取数据目录里的 tela 配置。

    职责：文件不在或坏了就当没配置。只认四个路径字段。
    参数：无。
    返回值：可能不完整的路径字典。
    副作用：可能读 ``tela.json``。
    """
    import json

    from services.tools import sandbox

    base = sandbox.DATA_DIR or os.environ.get("MAS_DATA_DIR")
    if not base:
        return {}
    path = os.path.join(os.path.realpath(base), "tela.json")
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict) or data.get("schema") not in (None, "mas.tela/1"):
        return {}
    found = _take(data)
    lora_dir = data.get("lora_dir")
    if isinstance(lora_dir, str) and lora_dir.strip():
        found["lora_dir"] = lora_dir.strip()
    return found


def _cancel_requested(snapshot: dict) -> bool:
    """这次渲染是不是已经被要求停下。

    职责：只看快照里的 ``cancel_event``。
    参数：``snapshot`` 是后台快照。
    返回值：已取消为 True。
    副作用：无。
    """
    event = snapshot.get("cancel_event") if isinstance(snapshot, dict) else None
    return isinstance(event, threading.Event) and event.is_set()


def _set_active(task_id, process) -> None:
    """记下当前 tela 子进程。

    职责：给取消入口找到要结束的进程。
    参数：``task_id`` 是任务句柄；``process`` 是 ``Popen``。
    返回值：无。
    副作用：替换进程内的当前进程引用。
    """
    global _active_proc, _active_task_id
    with _lock:
        _active_proc = process
        _active_task_id = task_id if isinstance(task_id, str) else None


def _clear_active(task_id) -> None:
    """清掉当前 tela 子进程引用。

    职责：只清这一条任务留下的引用。
    参数：``task_id`` 是任务句柄。
    返回值：无。
    副作用：可能清空进程内引用。
    """
    global _active_proc, _active_task_id
    with _lock:
        if _active_task_id == task_id or task_id is None:
            _active_proc = None
            _active_task_id = None


def _stop_process(process) -> None:
    """结束 tela 子进程，避免留下孤儿渲染。

    职责：POSIX 先 ``terminate``，宽限后再 ``kill``。Windows 再补一次进程树结束。
    参数：``process`` 是 ``Popen``。
    返回值：无。
    副作用：可能结束子进程及其子进程。
    """
    if process is None:
        return
    if process.poll() is not None:
        return
    try:
        process.terminate()
    except Exception:
        pass
    try:
        process.wait(timeout=_CANCEL_GRACE)
        return
    except Exception:
        pass
    if os.name == "nt":
        pid = getattr(process, "pid", None)
        if isinstance(pid, int) and pid > 0:
            try:
                subprocess.run(
                    ["taskkill", "/T", "/F", "/PID", str(pid)],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )
            except Exception:
                pass
    try:
        process.kill()
    except Exception:
        pass
    try:
        process.wait(timeout=_CANCEL_GRACE)
    except Exception:
        pass


def _discard_partial_output(snapshot: dict) -> None:
    """删掉这次中止时刚写下的未完成成品。

    职责：只删这一次分配到的目标文件。以前已经完成的同名成品不在这个路径上。
    参数：``snapshot`` 是后台快照。
    返回值：无。
    副作用：可能删除授权目录里这一次的目标文件。
    """
    path = snapshot.get("output_path") if isinstance(snapshot, dict) else None
    if not isinstance(path, str) or not path:
        return
    try:
        if os.path.isfile(path):
            os.remove(path)
    except OSError:
        pass


def _remove_tree(folder) -> None:
    """删掉一次渲染的临时目录。

    职责：只删宿主自己创建的临时目录。授权目录里的成品不在这里。
    参数：``folder`` 是临时目录。空值时什么都不做。
    返回值：无。
    副作用：删除该目录。删不掉就留下，不把错误交回沙箱。
    """
    import shutil

    if not isinstance(folder, str) or not folder:
        return
    shutil.rmtree(folder, ignore_errors=True)
