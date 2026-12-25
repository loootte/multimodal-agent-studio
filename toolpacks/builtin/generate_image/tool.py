"""本机用途：文生图。参数里有画面描述，校验通过后才提交。"""

from __future__ import annotations

import sys

import artifacts
import comfy_client
import comfy_poc
import template_fill

import services.tools._support as common



def spec(aspects: list[str], styles: list[str]) -> dict:
    return {
        "name": "generate_image",
        "description": "根据画面描述生成一张图片。",
        "parameters": {
            "type": "object",
            "additionalProperties": False,
            "required": ["prompt", "aspect_ratio"],
            "properties": {
                "prompt": {"type": "string", "minLength": 1, "description": "画面描述。"},
                "aspect_ratio": {"type": "string", "enum": aspects, "description": "画幅，只能是白名单里的值。"},
                "seed": {"type": "integer", "minimum": 0, "description": "可选。不传则由运行时生成。"},
                "style": {"type": "string", "enum": styles, "description": "可选。只映射到固定的风格句。"},
            },
        },
    }


def validate(arguments: dict) -> dict | None:
    tool = "generate_image"
    problem = common.unexpected(tool, arguments) or common.require_prompt(tool, arguments)
    if problem:
        return problem
    styles = common.load_styles()
    aspect, problem = common.parse_aspect(tool, arguments, set(comfy_poc.ASPECTS))
    if problem:
        return problem
    if "seed" in arguments and arguments["seed"] is not None:
        _seed, problem = common.parse_seed(tool, arguments)
        if problem:
            return problem
    _style, problem = common.parse_style(tool, arguments, styles)
    if problem:
        return problem
    config = comfy_poc.load_config()
    _template, fields, _timeout = template_fill.load_job(config, "image")
    if aspect not in (fields.get("aspects") or {}):
        return common.tool_error(tool, "invalid_aspect_ratio", "这张文生图模板没有这个画幅。", "aspect_ratio")
    return None


def _with_reason(result: dict, reason: str) -> dict:
    error = result.get("error")
    if isinstance(error, dict):
        error["reason"] = reason
    return result


def _generation_error(tool: str, message: str, reason: str, code: str = "template_error") -> dict:
    return _with_reason(common.tool_error(tool, code, message), reason)


def _object_info(config: dict) -> dict:
    client = comfy_client.ComfyClient(config["comfy_url"])
    try:
        return client.object_info()
    finally:
        client.close()


def _apply_generation(tool: str, workflow: dict, fields: dict, generation: dict, config: dict, seed: int):
    """在默认步数之后覆盖。返回 (seed, width, height, flags) 或错误结果。"""
    version_seed = generation["seed"]
    if version_seed is not None and not 0 <= version_seed <= common.GENERATION_SEED_MAX:
        return _generation_error(tool, "种子超出范围。", "seed_out_of_range", "comfyui_error")
    flags = {"unet": 0, "lora": 0, "steps": 0, "latent": 0}
    latent = generation["latent"]
    comfy_poc.set_inputs(workflow, fields["width"], int(latent["width"]))
    comfy_poc.set_inputs(workflow, fields["height"], int(latent["height"]))
    flags["latent"] = 1
    if version_seed is not None:
        seed = int(version_seed)
        comfy_poc.set_inputs(workflow, fields["seed"], seed)
    if generation["steps"] is not None:
        comfy_poc.apply_steps(workflow, fields, int(generation["steps"]))
        flags["steps"] = 1
    model = generation["model"]
    lora = generation["lora"]
    lora_stack = generation.get("lora_stack")
    stack_on_workflow = any(
        isinstance(node, dict) and node.get("class_type") == "Lora Loader Stack (rgthree)"
        for node in workflow.values()
    )
    needs_info = model["mode"] == "set" or lora["mode"] == "set" or (
        isinstance(lora_stack, list) and any(
            isinstance(item, dict) and item.get("enabled") is not False for item in lora_stack
        )
    )
    info = None
    if needs_info:
        try:
            info = _object_info(config)
        except comfy_poc.ComfyFailure:
            return _generation_error(tool, "连不上本机 ComfyUI。", "comfy_unreachable", "comfyui_error")
    if isinstance(lora_stack, list) and (stack_on_workflow or len([
        item for item in lora_stack if isinstance(item, dict) and item.get("enabled") is not False
    ]) > 1):
        from services.tools.lora_stack import apply_lora_stack
        from services.tools.video_host import VideoError

        try:
            injected = apply_lora_stack(
                workflow, lora_stack,
                workflow_name=lambda stored: comfy_client.lora_workflow_name(info or {}, stored),
                allow_chain=False,
            )
        except VideoError as exc:
            reason = exc.code if exc.code in ("lora_not_listed", "lora_slot_missing") else "template_rejected"
            code = "comfyui_error" if reason == "lora_not_listed" else "template_error"
            return _generation_error(tool, exc.message, reason, code)
        workflow.clear()
        workflow.update(injected)
        flags["lora"] = 1
    elif lora["mode"] == "off":
        if "lora_strength_model" not in fields:
            return _generation_error(tool, "当前工作流没有 LoRA 槽。", "lora_slot_missing")
        comfy_poc.set_inputs(workflow, fields["lora_strength_model"], 0)
        flags["lora"] = 1
    elif lora["mode"] == "set":
        if "lora_name" not in fields or "lora_strength_model" not in fields:
            return _generation_error(tool, "当前工作流没有 LoRA 槽。", "lora_slot_missing")
        lora_name = comfy_client.lora_workflow_name(info or {}, lora.get("name") if isinstance(lora.get("name"), str) else "")
        if not lora_name:
            return _generation_error(tool, "LoRA 不在本机列表里。", "lora_not_listed", "comfyui_error")
        comfy_poc.set_inputs(workflow, fields["lora_name"], lora_name)
        comfy_poc.set_inputs(workflow, fields["lora_strength_model"], lora["strength"])
        flags["lora"] = 1
    elif isinstance(lora_stack, list):
        enabled = [item for item in lora_stack if isinstance(item, dict) and item.get("enabled") is not False]
        if not enabled:
            if "lora_strength_model" not in fields:
                return _generation_error(tool, "当前工作流没有 LoRA 槽。", "lora_slot_missing")
            comfy_poc.set_inputs(workflow, fields["lora_strength_model"], 0)
            flags["lora"] = 1
        elif len(enabled) == 1:
            if "lora_name" not in fields or "lora_strength_model" not in fields:
                return _generation_error(tool, "当前工作流没有 LoRA 槽。", "lora_slot_missing")
            lora_name = comfy_client.lora_workflow_name(
                info or {}, enabled[0].get("name") if isinstance(enabled[0].get("name"), str) else "",
            )
            if not lora_name:
                return _generation_error(tool, "LoRA 不在本机列表里。", "lora_not_listed", "comfyui_error")
            comfy_poc.set_inputs(workflow, fields["lora_name"], lora_name)
            comfy_poc.set_inputs(workflow, fields["lora_strength_model"], enabled[0]["strength"])
            flags["lora"] = 1
    if model["mode"] == "set":
        slot = "unet" if "unet_name" in fields else "checkpoint" if "ckpt_name" in fields else ""
        if model["kind"] == "unet" and slot != "unet":
            return _generation_error(tool, "模型槽和当前工作流对不上。", "model_slot_mismatch")
        if model["kind"] == "checkpoint" and slot != "checkpoint":
            return _generation_error(tool, "模型槽和当前工作流对不上。", "model_slot_mismatch")
        class_type = "UNETLoader" if slot == "unet" else "CheckpointLoaderSimple"
        field = "unet_name" if slot == "unet" else "ckpt_name"
        names = comfy_client.listed_names(info or {}, class_type, field)
        if model["name"] not in names:
            return _generation_error(tool, "模型不在本机列表里。", "model_not_listed", "comfyui_error")
        comfy_poc.set_inputs(workflow, fields[field], model["name"])
        flags["unet"] = 1
    version_id = generation["version_id"]
    print(
        f"keyframe_override version_id={version_id} unet={flags['unet']} lora={flags['lora']} "
        f"steps={flags['steps']} latent={flags['latent']}",
        file=sys.stderr,
    )
    return seed, int(latent["width"]), int(latent["height"])


def generate(arguments: dict) -> dict:
    tool = "generate_image"
    problem = common.unexpected(tool, arguments) or common.require_prompt(tool, arguments)
    if problem:
        return problem
    styles = common.load_styles()
    aspect, problem = common.parse_aspect(tool, arguments, set(comfy_poc.ASPECTS))
    if problem:
        return problem
    config = comfy_poc.load_config()
    defaults = comfy_poc.run_defaults(config)
    if arguments.get("seed") is None and defaults.get("seed_policy") == "fixed":
        arguments = {**arguments, "seed": int(defaults.get("seed") or 0)}
    seed, problem = common.parse_seed(tool, arguments)
    if problem:
        return problem
    style, problem = common.parse_style(tool, arguments, styles)
    if problem:
        return problem
    template, fields, timeout = template_fill.load_job(config, "image")
    if aspect not in (fields.get("aspects") or {}):
        return common.tool_error(tool, "invalid_aspect_ratio", "这张文生图模板没有这个画幅。", "aspect_ratio")
    negative = styles[style] if style else None
    workflow = template_fill.copy_template(template)
    template_fill.fill_common(workflow, fields, arguments["prompt"], aspect, seed, negative)
    steps = int(defaults.get("steps") or 0)
    if steps > 0 and "steps" in fields:
        comfy_poc.apply_steps(workflow, fields, steps)
    match_width = match_height = None
    generation = arguments.get("generation")
    if generation is not None:
        normalized, problem_text = common.normalize_generation(generation)
        if problem_text:
            reason = "seed_out_of_range" if "种子" in problem_text else "template_rejected"
            code = "comfyui_error" if reason == "seed_out_of_range" else "template_error"
            return _generation_error(tool, problem_text, reason, code)
        applied = _apply_generation(tool, workflow, fields, normalized, config, seed)
        if isinstance(applied, dict):
            return applied
        seed, match_width, match_height = applied
    problem = common.values_match(
        tool, workflow, fields, arguments["prompt"], aspect, seed, width=match_width, height=match_height,
    )
    if problem:
        problem["tool"] = tool
        return problem
    if style and template_fill.read_back(workflow, fields, "negative_prompt") != styles[style]:
        return common.tool_error(tool, "internal_error", "风格句没有写进模板。")
    template_fill.assert_template_edit(template, workflow, fields)
    files = comfy_client.run(
        config["comfy_url"], template, workflow, fields, timeout, config["output_dir"], on_event=common.current_listener(),
    )
    records = artifacts.remember_outputs(
        config,
        files,
        kind="image",
        user_prompt=arguments["prompt"],
        workflow_prompt=template_fill.read_back(workflow, fields, "positive_prompt"),
        seed=int(template_fill.read_back(workflow, fields, "seed")),
        width=int(template_fill.read_back(workflow, fields, "width")),
        height=int(template_fill.read_back(workflow, fields, "height")),
    )
    return common.published_result(tool, records, {"aspect_ratio": aspect, "style": style})


def tools():
    from services.tools.api import Tool

    styles = sorted(common.load_styles())
    aspects = list(comfy_poc.ASPECTS)
    spec_body = spec(aspects, styles)
    return [Tool(
        name=spec_body["name"],
        description=spec_body["description"],
        parameters=spec_body["parameters"],
        order=10,
        mutating=True,
        validate=validate,
        call=generate,
    )]
