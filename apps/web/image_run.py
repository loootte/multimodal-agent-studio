"""一次文生图。只调用 poc 里现成的 generate_image，不另写 Comfy 客户端。"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import threading

WEB_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(WEB_DIR, "..", ".."))
POC = os.path.join(ROOT, "poc", "comfyui")

_ENV_LOCK = threading.Lock()
# 写死在宿主里的降噪。区域要能改掉，姿势要能离开原来的动作。不进模型参数，也不进标记。
_REGION_DENOISE = 0.85
_POSE_DENOISE = 0.7


def _ensure_poc() -> None:
    if POC not in sys.path:
        sys.path.insert(0, POC)


def style_names() -> set[str]:
    _ensure_poc()
    import agent_tools

    return set(agent_tools.load_styles())


def image_tools(include=()) -> list[dict]:
    """发给第三方的契约。参数里没有正文、字节、路径或文件名。include：显式放进来的记忆工具（14.D）。"""
    _ensure_poc()
    from services.tools.registry import external_contracts

    return external_contracts(include)


def comfy_base() -> str | None:
    _ensure_poc()
    import comfy_poc

    try:
        config = comfy_poc.load_config()
    except comfy_poc.ComfyFailure:
        return None
    base = config.get("comfy_url")
    if not isinstance(base, str) or not base:
        return None
    return base


def default_aspect() -> str:
    """用户没说画幅时用工具配置里的默认尺寸。每次现读。"""
    _ensure_poc()
    import comfy_poc

    try:
        value = comfy_poc.run_defaults(comfy_poc.load_config()).get("aspect_ratio")
    except comfy_poc.ComfyFailure:
        return "1:1"
    return value if value in comfy_poc.ASPECTS else "1:1"


def generate(session_id: str, arguments: dict, on_event) -> dict:
    """把这一会话收成 COMFY_SESSION，避免和别的页面跑混工件。"""
    _ensure_poc()
    import agent_tools

    arguments = dict(arguments)
    backend = arguments.pop("backend", None) or "local"
    with _ENV_LOCK:
        previous = os.environ.get("COMFY_SESSION")
        os.environ["COMFY_SESSION"] = session_id
        try:
            if backend == "remote":
                return _remote(arguments)
            with agent_tools.listen_run(on_event):
                return agent_tools.call_tool("generate_image", arguments)
        finally:
            if previous is None:
                os.environ.pop("COMFY_SESSION", None)
            else:
                os.environ["COMFY_SESSION"] = previous


def redraw(session_id: str, arguments: dict, edit: dict, on_event) -> dict:
    """用会话里的上一张 PNG 做本机图生图。圈选时把重画结果贴回原图，圈外像素不动。

    不走 generate_image 的模型参数。成图不发给对话模型，也不发给第三方。
    """
    _ensure_poc()
    import region_edit

    prompt = str((arguments or {}).get("prompt") or "").strip()
    if not prompt:
        return _image_failure("invalid_parameter", "没有画面描述。")
    seed = (arguments or {}).get("seed")
    if isinstance(seed, bool) or not isinstance(seed, int) or not 0 <= seed <= 2**31 - 1:
        seed = 1
    aspect = (arguments or {}).get("aspect_ratio")
    if aspect not in ("1:1", "16:9", "9:16"):
        aspect = "1:1"
    artifact_id = str((edit or {}).get("artifact_id") or "")
    path, media = open_artifact(session_id, artifact_id)
    if not path or not _png_file(path, media):
        return _image_failure("invalid_parameter", "找不到要改的那张图。")
    try:
        if os.path.getsize(path) > 40 * 1024 * 1024:
            return _image_failure("invalid_parameter", "这张图太大了。")
        with open(path, "rb") as handle:
            source = handle.read()
        width, height, pixels = region_edit.decode_png(source)
    except region_edit.RegionError as exc:
        return _image_failure("invalid_parameter", exc.message)
    except OSError:
        return _image_failure("invalid_parameter", "这张图读不了。")

    folder = tempfile.mkdtemp(prefix="region-")
    paths: list[str] = []
    action = (edit or {}).get("action")
    try:
        if action == "redraw_region":
            box = region_edit.pixel_box(width, height, edit["region"])
            crop = region_edit.crop_rgb(pixels, width, box)
            reference = os.path.join(folder, "region.png")
            with open(reference, "wb") as handle:
                handle.write(region_edit.encode_png(box[2], box[3], crop))
            used_aspect = region_edit.nearest_aspect(box[2], box[3])
        elif action == "pose":
            box = None
            reference = os.path.join(folder, "pose.png")
            with open(reference, "wb") as handle:
                handle.write(source)
            used_aspect = aspect
        else:
            return _image_failure("invalid_parameter", "改图只能重画一块，或标姿势不对。")
        _write_mark(edit, seed)
        denoise = _REGION_DENOISE if action == "redraw_region" else _POSE_DENOISE
        paths, written = _submit_i2i(session_id, prompt, used_aspect, seed, reference, denoise, on_event)
        publish = paths[0]
        if box is not None:
            with open(paths[0], "rb") as handle:
                patch = handle.read()
            patch_w, patch_h, patch_px = region_edit.decode_png(patch)
            merged = region_edit.paste_rgb(pixels, width, height, patch_px, patch_w, patch_h, box)
            publish = os.path.join(folder, "merged.png")
            with open(publish, "wb") as handle:
                handle.write(region_edit.encode_png(width, height, merged))
        return _remember_image(session_id, publish, prompt, written, seed)
    except region_edit.RegionError as exc:
        return _image_failure("invalid_parameter", exc.message)
    except Exception as exc:
        name = type(exc).__name__
        if name in {"ComfyFailure", "TemplateError", "ArtifactError"}:
            print(f"region redraw failed {name}", file=sys.stderr)
            return _image_failure("comfyui_error", "本机重画失败。")
        raise
    finally:
        if action == "redraw_region":
            for item in paths:
                try:
                    os.remove(item)
                except OSError:
                    pass
        shutil.rmtree(folder, ignore_errors=True)


def _png_file(path: str, media) -> bool:
    if isinstance(media, str) and media.startswith("image/") and media not in ("image/png", "image/x-png"):
        return False
    return path.lower().endswith(".png") or media in ("image/png", "image/x-png")


def _image_failure(code: str, message: str) -> dict:
    return {"ok": False, "tool": "generate_image", "error": {"code": code, "message": message}}


def _write_mark(edit: dict, seed: int) -> None:
    import region_edit

    try:
        record = region_edit.mark_line(
            edit, seed,
            character_id=edit.get("character_id"),
            parent_seed=edit.get("parent_seed"),
        )
        folder = region_edit.mark_directory()
        if folder:
            region_edit.append_mark(folder, record)
    except Exception as exc:
        print(f"region mark skipped {type(exc).__name__}", file=sys.stderr)


def _submit_i2i(session_id: str, prompt: str, aspect: str, seed: int, image_path: str, denoise: float, on_event):
    import comfy_poc
    import template_fill

    config = comfy_poc.load_config()
    template, fields, timeout = template_fill.load_job(config, "image_i2i")
    if aspect not in (fields.get("aspects") or {}):
        aspect = "1:1"
    workflow = template_fill.copy_template(template)
    template_fill.fill_common(workflow, fields, prompt, aspect, int(seed), None)
    fields = dict(fields)
    sampler = _sampler_node(workflow)
    fields["denoise"] = {"node": sampler, "input": "denoise"}
    workflow[sampler]["inputs"]["denoise"] = float(denoise)
    uploaded = comfy_poc.upload_image(config["comfy_url"], image_path)
    template_fill.set_reference_name(workflow, fields, uploaded)
    with _ENV_LOCK:
        previous = os.environ.get("COMFY_SESSION")
        os.environ["COMFY_SESSION"] = session_id
        try:
            paths = comfy_poc.execute_workflow(
                config["comfy_url"],
                template,
                workflow,
                fields,
                timeout,
                config["output_dir"],
                on_event=on_event,
                kind="image_i2i",
                preview=False,
            )
        finally:
            if previous is None:
                os.environ.pop("COMFY_SESSION", None)
            else:
                os.environ["COMFY_SESSION"] = previous
    if not paths:
        raise comfy_poc.ComfyFailure("本机重画没有生成图片。")
    return paths, str(template_fill.read_back(workflow, fields, "positive_prompt"))


def _sampler_node(workflow: dict) -> str:
    for node_id, node in workflow.items():
        if not isinstance(node, dict) or node.get("class_type") != "KSampler":
            continue
        if "denoise" in (node.get("inputs") or {}):
            return str(node_id)
    import template_fill

    raise template_fill.TemplateError("图生图模板没有采样器。")


def _remember_image(session_id: str, path: str, prompt: str, workflow_prompt: str, seed: int) -> dict:
    import artifacts
    import comfy_poc
    from services.tools._support import published_result

    config = comfy_poc.load_config()
    with _ENV_LOCK:
        previous = os.environ.get("COMFY_SESSION")
        os.environ["COMFY_SESSION"] = session_id
        try:
            records = artifacts.remember_outputs(
                config,
                [path],
                kind="image_i2i",
                user_prompt=prompt,
                workflow_prompt=workflow_prompt,
                seed=int(seed),
                width=1,
                height=1,
            )
        finally:
            if previous is None:
                os.environ.pop("COMFY_SESSION", None)
            else:
                os.environ["COMFY_SESSION"] = previous
    return published_result("generate_image", records, {})


def _remote(arguments: dict) -> dict:
    import remote_image

    return remote_image.generate(str(arguments.get("prompt") or ""), str(arguments.get("aspect_ratio") or "1:1"))


def remote_settings() -> dict:
    _ensure_poc()
    import remote_image

    return remote_image.settings()


def cancel(base: str, prompt_id: str) -> None:
    """另开一个客户端去取消这一次 prompt_id。不碰正在读模型的那条连接。"""
    _ensure_poc()
    import comfy_client

    comfy_client.ComfyClient(base).cancel(prompt_id)


def artifact_store():
    """和打开工件用同一个库。没有 ComfyUI 配置时落到 poc 的 artifacts。"""
    _ensure_poc()
    import artifacts
    import comfy_poc

    try:
        config = comfy_poc.load_config()
    except comfy_poc.ComfyFailure:
        return artifacts.ArtifactStore(os.path.join(POC, "artifacts"))
    store, _session = artifacts.open_store(config)
    return store


def mark_rating(session_id: str, artifact_id: str, rating: str) -> dict | None:
    """#86：成人图在工件库里打 rating=adult，文件名加 adult_ 前缀。失败不影响已出的图。"""
    _ensure_poc()
    import artifacts

    if not artifacts.is_artifact_id(artifact_id):
        return None
    try:
        return artifact_store().mark_rating(session_id, artifact_id, rating)
    except (artifacts.ArtifactError, OSError) as exc:
        print(f"mark_rating failed {type(exc).__name__}", file=sys.stderr)
        return None


def open_artifact(session_id: str, artifact_id: str) -> tuple[str | None, str | None]:
    _ensure_poc()
    import artifacts

    store = artifact_store()
    try:
        path = store.file_for(session_id, artifact_id)
    except artifacts.ArtifactError:
        return None, None
    if not path:
        return None, None
    record = store.get(session_id, artifact_id) or {}
    media = record.get("media_type")
    if not isinstance(media, str) or not media:
        media = "application/octet-stream"
    return path, media
