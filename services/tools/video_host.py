"""出视频宿主接缝的错误码和分级。

职责：视频失败用自己的一套枚举，不复用出图失败码。分级只使用清单里已有的 ``general`` / ``adult``。
参数：无。本模块没有进程入口。
返回值：无。
副作用：无。
"""

from __future__ import annotations

# 出图写回库使用的 reason。视频枚举不得与它们重叠。
IMAGE_FAIL_REASONS = frozenset({
    "comfy_unreachable",
    "workflow_missing",
    "missing_nodes",
    "comfy_rejected",
    "comfy_timeout",
    "cancelled",
    "template_rejected",
    "model_not_listed",
    "lora_not_listed",
    "model_slot_mismatch",
    "lora_slot_missing",
    "blob_copy_failed",
    "seed_out_of_range",
    "hash_mismatch",
    "immutable_mismatch",
    "image_too_large",
    "missing_prompt",
    "invalid_aspect_ratio",
    "unknown_style",
    "invalid_seed",
    "unexpected_parameter",
    "duration_too_long",
    "invalid_duration",
    "image_not_found",
    "invalid_fps",
    "invalid_motion",
})

# 视频自己的失败码。字段未核对之前，跑包只会落到这里，不会落到出图码。
VIDEO_ERRORS = (
    "pack_not_director",
    "inject_field_unknown",
    "images_not_ready",
    "output_dir_not_granted",
    "duration_invalid",
    "rating_invalid",
    "scene_handle_required",
    "handle_invalid",
    "pixels_forbidden",
    "path_forbidden",
    "copy_refused",
    "network_forbidden",
    "request_invalid",
    "confirm_required",
    "protocol_not_granted",
    "provider_unavailable",
    "provider_ambiguous",
    "blob_unreadable",
    "library_unreadable",
    "protocol_not_implemented",
    "preview_unavailable",
    "backend_invalid",
    "size_invalid",
    "steps_invalid",
    "seed_invalid",
    "tela_unavailable",
    "tela_failed",
    "user_cancelled",
)

# 视频任务也会抛出的 LoRA 失败码。VideoError 必须原样保留，不能收成 request_invalid。
VIDEO_LORA_ERRORS = (
    "lora_not_listed",
    "lora_slot_missing",
)

# 宿主启动 tela 时固定的 Phase 1 量化。请求不能改写。
TELA_QUANT = "dit=asym_w4a8:int8"

RATINGS = ("general", "adult")


class VideoError(Exception):
    """出视频宿主接缝的失败。

    职责：带上视频枚举里的错误码和给用户看的中文说明。说明里不放路径、文案正文和像素。
    参数：``code`` 必须在 ``VIDEO_ERRORS`` 里；``message`` 是说明。
    返回值：无。
    副作用：无。
    """

    def __init__(self, code: str, message: str):
        if code not in VIDEO_ERRORS and code not in VIDEO_LORA_ERRORS:
            code = "request_invalid"
        self.code = code
        self.message = message
        super().__init__(message)

    def payload(self) -> dict:
        """给调用方的错误对象。

        职责：只含错误码和说明。
        参数：无。
        返回值：``{"code", "message"}``。
        副作用：无。
        """
        return {"code": self.code, "message": self.message}


def known_rating(value) -> str | None:
    """认出现有分级。

    职责：只接受 ``general`` 和 ``adult``。其它值不当作第三级。
    参数：``value`` 是待查的值。
    返回值：这两档之一，或 None。
    副作用：无。
    """
    if value in RATINGS:
        return value
    return None


def ink(*parts) -> str:
    """按墨水原则合并分级。

    职责：颜色深的盖过浅的。现有枚举里 ``adult`` 深于 ``general``。任一档是 adult，结果就是 adult。
    参数：``parts`` 是若干分级，不认识的略过。
    返回值：``adult`` 或 ``general``。
    副作用：无。
    """
    for item in parts:
        if known_rating(item) == "adult":
            return "adult"
    return "general"
