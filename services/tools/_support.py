"""本机生成工具共用的校验、监听和结果形状。内置 generate_image / generate_video 的 tool.py 导入它。"""

from __future__ import annotations

import json
import math
import os
import random
import sys
from contextlib import contextmanager

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
COMFY_DIR = os.path.join(REPO_ROOT, "poc", "comfyui")
SCRIPT_DIR = COMFY_DIR


def ensure_comfy_path() -> None:
    if COMFY_DIR not in sys.path:
        sys.path.append(COMFY_DIR)


ensure_comfy_path()

import comfy_client
import comfy_poc
import template_fill
FORBIDDEN_IN_SCHEMA = (
    "LoadImage",
    "KSampler",
    "CLIPTextEncode",
    "class_type",
    "UnetLoader",
    "SaveImage",
    "SaveVideo",
    "WanImageToVideo",
)
_run_listener = None


def load_styles() -> dict[str, str]:
    path = os.path.join(SCRIPT_DIR, "styles.json")
    with open(path, encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict) or not data:
        comfy_poc.fail(f"风格表不可用：{path}")
    styles = {}
    for key, value in data.items():
        if not isinstance(key, str) or not isinstance(value, str) or not key or not value.strip():
            comfy_poc.fail(f"风格表里的 {key!r} 不是一句可用的风格句。")
        styles[key] = value
    return styles


def tool_error(tool: str, code: str, message: str, parameter: str | None = None) -> dict:
    error = {"code": code, "message": message}
    if parameter:
        error["parameter"] = parameter
    return {"ok": False, "tool": tool, "error": error}


def public_comfy_message(exc: comfy_poc.ComfyFailure) -> str:
    text = comfy_client.original_error_text(exc.payload)
    if text:
        return text
    return exc.message


# 版本种子上限是 JavaScript 安全整数。不要用角色表单的 2**31-1。
GENERATION_SEED_MAX = 2**53 - 1
# 与 keyframe library 的画布、LoRA 强度同一范围。不要放宽。
_LATENT_MIN = 256
_LATENT_MAX = 2048
_LATENT_MULTIPLE = 8
_LATENT_PIXELS = 1_572_864
_STRENGTH_MAX = 2
_GENERATION_KEYS = {"version_id", "model", "lora", "lora_stack", "steps", "latent", "seed"}


def _blank_extra(value: dict, key: str) -> bool:
    return key not in value or value[key] is None


def normalize_generation(value):
    """检查宿主内部的 generation。合格返回规范化副本，否则 (None, 错误说明)。"""
    if not isinstance(value, dict):
        return None, "generation 要是对象。"
    if set(value) - _GENERATION_KEYS:
        return None, "generation 里有不能写的字段。"
    version_id = value.get("version_id")
    if not isinstance(version_id, str) or not version_id or len(version_id) > 80 or "/" in version_id or "\\" in version_id:
        return None, "version_id 不合格。"
    model = value.get("model")
    if not isinstance(model, dict) or set(model) - {"mode", "kind", "name"}:
        return None, "model 不合格。"
    mode = model.get("mode")
    if mode == "inherit":
        if not _blank_extra(model, "kind") or not _blank_extra(model, "name"):
            return None, "沿用模板时不要指定模型名。"
        model = {"mode": "inherit"}
    elif mode == "set":
        kind = model.get("kind")
        name = model.get("name")
        if kind not in ("unet", "checkpoint") or not isinstance(name, str) or not name or "/" in name or "\\" in name:
            return None, "模型名不合格。"
        model = {"mode": "set", "kind": kind, "name": name}
    else:
        return None, "model.mode 不合格。"
    lora_stack = None
    if "lora_stack" in value and value.get("lora_stack") is not None:
        from services.tools.lora_stack import normalize_lora_stack
        from services.tools.video_host import VideoError

        try:
            lora_stack = normalize_lora_stack(value.get("lora_stack"), missing_ok=False)
        except VideoError as exc:
            return None, exc.message
    lora = value.get("lora")
    if lora is None and lora_stack is not None:
        enabled = [item for item in lora_stack if item.get("enabled") is not False]
        if not enabled:
            lora = {"mode": "off"}
        elif len(enabled) == 1:
            lora = {"mode": "set", "name": enabled[0]["name"], "strength": enabled[0]["strength"]}
        else:
            lora = {"mode": "inherit"}
    if not isinstance(lora, dict) or set(lora) - {"mode", "name", "strength"}:
        return None, "lora 不合格。"
    lora_mode = lora.get("mode")
    if lora_mode == "inherit":
        if not _blank_extra(lora, "name") or not _blank_extra(lora, "strength"):
            return None, "沿用模板时不要指定 LoRA。"
        lora = {"mode": "inherit"}
    elif lora_mode == "off":
        if not _blank_extra(lora, "name") or not _blank_extra(lora, "strength"):
            return None, "关闭 LoRA 时不要带名字。"
        lora = {"mode": "off"}
    elif lora_mode == "set":
        name = lora.get("name")
        strength = lora.get("strength")
        if not isinstance(name, str) or not name:
            return None, "LoRA 名不合格。"
        name = name.replace("\\", "/")
        if not comfy_client._relative_lora_name(name):
            return None, "LoRA 名不合格。"
        # 保留原来的 int 或 float。不要 float()：1 和 1.0 在库里不是同一个值。
        if isinstance(strength, bool) or not isinstance(strength, (int, float)):
            return None, "LoRA 强度不合格。"
        if isinstance(strength, float) and not math.isfinite(strength):
            return None, "LoRA 强度不合格。"
        if strength < 0 or strength > _STRENGTH_MAX:
            return None, "LoRA 强度不合格。"
        lora = {"mode": "set", "name": name, "strength": strength}
    else:
        return None, "lora.mode 不合格。"
    steps = value.get("steps", None)
    if "steps" not in value:
        steps = None
    if steps is not None and (isinstance(steps, bool) or not isinstance(steps, int) or not 1 <= steps <= 200):
        return None, "steps 要是 1 到 200 的整数，或空。"
    latent = value.get("latent")
    if not isinstance(latent, dict) or set(latent) != {"width", "height"}:
        return None, "latent 不合格。"
    width, height = latent.get("width"), latent.get("height")
    if isinstance(width, bool) or isinstance(height, bool) or not isinstance(width, int) or not isinstance(height, int):
        return None, "latent 的宽高要是整数。"
    if (
        width < _LATENT_MIN or width > _LATENT_MAX or width % _LATENT_MULTIPLE != 0
        or height < _LATENT_MIN or height > _LATENT_MAX or height % _LATENT_MULTIPLE != 0
        or width * height > _LATENT_PIXELS
    ):
        return None, "latent 的宽高超出范围。"
    seed = value.get("seed", None)
    if "seed" not in value:
        seed = None
    if seed is not None and (
        isinstance(seed, bool) or not isinstance(seed, int) or seed < 0 or seed > GENERATION_SEED_MAX
    ):
        return None, "种子超出范围。"
    kept = {
        "version_id": version_id,
        "model": model,
        "lora": lora,
        "steps": steps,
        "latent": {"width": width, "height": height},
        "seed": seed,
    }
    if lora_stack is not None:
        kept["lora_stack"] = lora_stack
    return kept, None


def unexpected(tool: str, arguments: dict) -> dict | None:
    allowed = {
        # generation 只给宿主内部的关键帧覆盖，不进模型契约（tool.json 不加这个键）。
        "generate_image": {"prompt", "aspect_ratio", "seed", "style", "generation"},
        "generate_video": {"prompt", "duration_sec", "aspect_ratio", "image_ref", "fps", "motion"},
    }[tool]
    extra = sorted(set(arguments) - allowed)
    if extra:
        return tool_error(tool, "unexpected_parameter", f"不能传这些参数：{', '.join(extra)}。", extra[0])
    return None


def require_prompt(tool: str, arguments: dict) -> dict | None:
    if "prompt" not in arguments:
        return tool_error(tool, "missing_prompt", "prompt 是必填项。", "prompt")
    prompt = arguments["prompt"]
    if not isinstance(prompt, str) or not prompt.strip():
        return tool_error(tool, "missing_prompt", "prompt 必须是非空字符串。", "prompt")
    return None


def parse_aspect(tool: str, arguments: dict, allowed: set[str]) -> tuple[str | None, dict | None]:
    if "aspect_ratio" not in arguments:
        return None, tool_error(tool, "invalid_aspect_ratio", "aspect_ratio 是必填项。", "aspect_ratio")
    aspect = arguments["aspect_ratio"]
    if not isinstance(aspect, str) or aspect not in allowed:
        names = "、".join(comfy_poc.ASPECTS)
        return None, tool_error(tool, "invalid_aspect_ratio", f"aspect_ratio 只能是 {names}。", "aspect_ratio")
    return aspect, None


def parse_seed(tool: str, arguments: dict) -> tuple[int | None, dict | None]:
    if "seed" not in arguments or arguments["seed"] is None:
        return random.randrange(0, 2**32), None
    seed = arguments["seed"]
    if isinstance(seed, bool) or not isinstance(seed, int) or seed < 0:
        return None, tool_error(tool, "invalid_seed", "seed 必须是大于等于 0 的整数。", "seed")
    return seed, None


def parse_style(tool: str, arguments: dict, styles: dict[str, str]) -> tuple[str | None, dict | None]:
    if "style" not in arguments or arguments["style"] is None:
        return None, None
    style = arguments["style"]
    if not isinstance(style, str) or style not in styles:
        names = "、".join(sorted(styles))
        return None, tool_error(tool, "unknown_style", f"style 只能是 {names}。", "style")
    return style, None


def values_match(
    tool: str,
    workflow: dict,
    fields: dict,
    prompt: str,
    aspect: str,
    seed: int,
    frames: int | None = None,
    *,
    width: int | None = None,
    height: int | None = None,
) -> dict | None:
    """width / height 为 None 时仍对照画幅桶。传入整数时期望值就是覆盖后的宽高。"""
    if template_fill.read_back(workflow, fields, "positive_prompt") != prompt:
        return tool_error(tool, "internal_error", "填进模板的提示词和参数不一致。")
    size = fields["aspects"][aspect]
    expect_width = int(size["width"]) if width is None else int(width)
    expect_height = int(size["height"]) if height is None else int(height)
    if template_fill.read_back(workflow, fields, "width") != expect_width:
        return tool_error(tool, "internal_error", "填进模板的宽度和画幅不一致。")
    if template_fill.read_back(workflow, fields, "height") != expect_height:
        return tool_error(tool, "internal_error", "填进模板的高度和画幅不一致。")
    if template_fill.read_back(workflow, fields, "seed") != seed:
        return tool_error(tool, "internal_error", "填进模板的 seed 和参数不一致。")
    if frames is not None and template_fill.read_back(workflow, fields, "frames") != frames:
        return tool_error(tool, "internal_error", "填进模板的帧数和时长不一致。")
    return None


def current_listener():
    return _run_listener


@contextmanager
def listen_run(callback):
    """生成过程中把提交和进度交给聊天记录。不改变工具参数。"""
    global _run_listener
    previous = _run_listener
    _run_listener = callback
    try:
        yield
    finally:
        _run_listener = previous


def published_result(tool: str, records: list[dict], extra: dict) -> dict:
    result = {"ok": True, "tool": tool}
    result.update(records[0])
    if len(records) > 1:
        result["artifact_ids"] = [item["artifact_id"] for item in records]
    result.update(extra)
    return result
