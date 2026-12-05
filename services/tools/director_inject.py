"""按节点类型写入 MiniMaxH3 API 图。

职责：只改 ``class_type`` 为 ``MiniMaxH3Director`` 的那一个节点。
768P 锁定短边 768，另一边按第一张参考图的像素比例计算。
参考图只写不含路径的 PNG 文件名。不写文件，不提交 Comfy。
参数：无。本模块没有进程入口。
返回值：无。
副作用：无。函数返回新的图，不修改调用方传入的对象。
"""

from __future__ import annotations

import copy
import json
import math
import re
import time

from services.tools.video_host import VideoError

DIRECTOR_CLASS = "MiniMaxH3Director"
_SHORT = 768
_PNG = re.compile(r"^[^/\\]+\.png$", re.IGNORECASE)


def resolution_768(width, height) -> tuple[int, int]:
    """按参考图比例算出 768P 的宽高。

    职责：短边固定 768。竖图宽为 768，横图高为 768，方图两边都是 768。
    长边四舍五入到 8 的倍数。短边不另作取整。不猜缺失的一边。
    参数：``width`` 与 ``height`` 是第一张参考图的实际像素。
    返回值：``(宽, 高)``。
    副作用：尺寸无效时抛 ``VideoError(inject_field_unknown)``。
    """
    if isinstance(width, bool) or isinstance(height, bool) or not isinstance(width, (int, float)) \
            or not isinstance(height, (int, float)) or not math.isfinite(width) or not math.isfinite(height) \
            or width <= 0 or height <= 0:
        raise VideoError("inject_field_unknown", "参考图尺寸无效，无法计算 768P。")
    if width == height:
        return _SHORT, _SHORT
    if height > width:
        return _SHORT, _nearest8(_SHORT * (height / width))
    return _nearest8(_SHORT * (width / height)), _SHORT


def _nearest8(value: float) -> int:
    """把长边收到最近的 8 的倍数。

    职责：只用于长边。0.5 向上进。
    参数：``value`` 是按比例算出的像素。
    返回值：正整数。
    副作用：无。
    """
    return int(value / 8 + 0.5) * 8


def _basename(name) -> str:
    """核对一个参考图文件名。

    职责：只接受当前这一段的 PNG 文件名。不补目录，不接受分隔符。
    参数：``name`` 是调用方给出的文件名。
    返回值：原样的文件名。
    副作用：不合格时抛 ``VideoError(path_forbidden)``。
    """
    if not isinstance(name, str) or _PNG.fullmatch(name) is None or ".." in name or name.lower() == ".png":
        raise VideoError("path_forbidden", "参考图只接受不含路径的 PNG 文件名。")
    return name


def _number(value, label: str):
    """核对要写入的正数。

    职责：布尔值不算数字。不改成别的默认值。
    参数：``value`` 是时长或帧率；``label`` 写进错误说明。
    返回值：原来的数字。
    副作用：不合格时抛 ``VideoError(inject_field_unknown)``。
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise VideoError("inject_field_unknown", label)
    return value


def _object(value, label: str) -> dict:
    """取出一个对象。JSON 字符串会先解析。

    职责：解析后保留全部键。缺字段或不是对象就失败，不另造一份。
    参数：``value`` 是对象或 JSON 字符串；``label`` 写进错误说明。
    返回值：新的 dict。
    副作用：不合格时抛 ``VideoError(inject_field_unknown)``。
    """
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError as exc:
            raise VideoError("inject_field_unknown", label) from exc
    if not isinstance(value, dict):
        raise VideoError("inject_field_unknown", label)
    return dict(value)


def validate_api_graph(data) -> None:
    """核对场景视频要提交的 API 图。

    职责：顶层必须是节点号到节点对象的映射，且只有一个 ``MiniMaxH3Director``。
    ``dasiwa_minimax_h3_reference_pack`` 身份直接拒绝。
    参数：``data`` 是 JSON 值。
    返回值：无。
    副作用：不合格时抛 ``VideoError(pack_not_director)``。
    """
    if isinstance(data, dict) and data.get("dasiwa_minimax_h3_reference_pack") is True:
        raise VideoError("pack_not_director", "这是 Save/Load 参考包，场景视频要选 Comfy API 图。")
    if not isinstance(data, dict) or not data:
        raise VideoError("pack_not_director", "API 图需要有且仅有一个 MiniMaxH3Director。")
    found = 0
    for key, node in data.items():
        if not isinstance(key, str) or not isinstance(node, dict) or not isinstance(node.get("class_type"), str):
            raise VideoError("pack_not_director", "API 图需要有且仅有一个 MiniMaxH3Director。")
        if node.get("class_type") == DIRECTOR_CLASS:
            found += 1
    if found != 1:
        raise VideoError("pack_not_director", "API 图需要有且仅有一个 MiniMaxH3Director。")


def _media_kind(item: dict) -> str:
    """判断时间轴条目是图片、视频、音频，还是别的。

    职责：优先看 ``id`` 前缀，其次看 ``type`` / ``kind``。
    参数：``item`` 是时间轴条目。
    返回值：``image``、``video``、``audio`` 或 ``other``。
    副作用：无。
    """
    ident = item.get("id")
    if isinstance(ident, str):
        for kind in ("image", "video", "audio"):
            if ident.startswith(kind + "-"):
                return kind
    declared = item.get("type") if isinstance(item.get("type"), str) else item.get("kind")
    if declared in ("image", "video", "audio"):
        return declared
    return "other"


def _sync_image_items(items: list, names: list[str], sizes: list[tuple[int, int]], now_ms: int) -> list:
    """让图片条目和参考图按顺序一一对应。

    职责：换掉原有图片条目，保留视频、音频和其它条目。新图片条目的长度是 1，不是视频时长。
    超过 REF2VA 的 9 张图、3 个视频、3 个音频或合计 12 个文件就失败。
    参数：``items`` 是原时间轴；``names`` 是上传后的文件名；``sizes`` 是对应像素；``now_ms`` 是毫秒时间戳。
    返回值：新的条目列表。
    副作用：不合格时抛 ``VideoError``。
    """
    if len(names) != len(sizes) or not names or len(names) > 9:
        raise VideoError("request_invalid", "参考图超过 9 张，或数量对不上。")
    fresh = []
    for index, (name, size) in enumerate(zip(names, sizes)):
        width, height = size
        if isinstance(width, bool) or isinstance(height, bool) or not isinstance(width, int) \
                or not isinstance(height, int) or width <= 0 or height <= 0:
            raise VideoError("inject_field_unknown", "参考图尺寸无效，无法写入时间轴。")
        fresh.append({
            "id": f"image-{now_ms}-{index}",
            "type": "image",
            "enabled": True,
            "type":"image",
            "order": index,
            "slot": index,
            "start": index,
            "duration": 1,
            "thumbnail": None,
            "value": name,
            "source_width": width,
            "source_height": height,
        })
    result = []
    used = 0
    for item in items:
        if not isinstance(item, dict):
            raise VideoError("inject_field_unknown", "注入所需的字段不在这个节点上。")
        if _media_kind(item) == "image":
            if used < len(fresh):
                result.append(fresh[used])
                used += 1
        else:
            result.append(item)
    result.extend(fresh[used:])
    counts = {"image": 0, "video": 0, "audio": 0}
    for item in result:
        kind = _media_kind(item)
        if kind in counts:
            counts[kind] += 1
    total = counts["image"] + counts["video"] + counts["audio"]
    if counts["video"] > 3 or counts["audio"] > 3 or total > 12:
        raise VideoError("request_invalid", "参考文件超过 REF2VA 上限。")
    return result


def apply_enqueue_seed(graph, seed: int) -> dict:
    """给这一次入队写一个新种子。

    职责：找到唯一的 ``DaSiWa_SeedControl``。写入非 0 的 ``seed_value``，并同步
    ``seed_control_state.last_seed``。状态若是 JSON 字符串，仍写回字符串。
    参数：``graph`` 是 API 图；``seed`` 是非 0 的 uint64。
    返回值：新的图。
    副作用：不修改 ``graph``。找不到节点时抛 ``VideoError(inject_field_unknown)``。
    """
    if isinstance(seed, bool) or not isinstance(seed, int) or seed <= 0 or seed >= 2**64:
        raise VideoError("request_invalid", "种子必须是非 0 的整数。")
    if not isinstance(graph, dict):
        raise VideoError("request_invalid", "API 图必须是节点映射。")
    found = [
        node_id for node_id, node in graph.items()
        if isinstance(node, dict) and node.get("class_type") == "DaSiWa_SeedControl"
    ]
    if len(found) != 1:
        raise VideoError("inject_field_unknown", "找不到唯一的 DaSiWa_SeedControl。")
    edited = copy.deepcopy(graph)
    inputs = edited[found[0]].get("inputs")
    if not isinstance(inputs, dict):
        raise VideoError("inject_field_unknown", "找不到唯一的 DaSiWa_SeedControl。")
    state = _object(inputs.get("seed_control_state"), "找不到唯一的 DaSiWa_SeedControl。")
    inputs["seed_value"] = seed
    state["last_seed"] = seed
    inputs["seed_control_state"] = json.dumps(state, ensure_ascii=False)
    return edited


def apply_director_inject(
    graph, *, duration, frame_rate, prompt, image_names, image_sizes, width, height, now_ms=None,
) -> dict:
    """把已锁定的字段写入 API 图。

    职责：按 ``class_type`` 找到唯一的 ``MiniMaxH3Director``。写入宽高、时长、帧率、提示词和参考图文件名。
    时长同步 ``inputs.duration``、``inputs.builder_state`` 里的 ``duration``、``timeline_data.builder_state.duration``。
    提示词同步 ``inputs.prompt``、``resolved_prompt``、两处 ``simple_prompt`` 和 ``continuation_prompt``。
    帧率只写 ``inputs.frame_rate``。不改 ``timeline_data.resolution``，也不用条目的 ``duration`` 表示视频时长。
    图片条目按 ``image_names`` 增删，并写入实际像素。非图片条目保留。
    ``inputs.timeline_data`` 与 ``inputs.builder_state`` 一样，是 JSON 字符串。解析后改副本，再写回字符串。
    进来若已是对象，同样写回 JSON 字符串。
    参数：``graph`` 是节点号到 ``{class_type, inputs, _meta}`` 的映射；其余是要写入的值。
    ``image_sizes`` 与文件名一一对应。``width`` 与 ``height`` 是第一张参考图的实际像素，用来算 768P。
    ``now_ms`` 可指定毫秒时间戳，缺省用当前时间。
    返回值：写入后的新图。``timeline_data`` 一定是 JSON 字符串。
    副作用：不修改 ``graph``。不写磁盘，不提交 ``/prompt``。失败时抛 ``VideoError``。
    """
    if not isinstance(graph, dict):
        raise VideoError("request_invalid", "API 图必须是节点映射。")
    if not isinstance(prompt, str):
        raise VideoError("inject_field_unknown", "提示词不正确。")
    if not isinstance(image_names, list):
        raise VideoError("inject_field_unknown", "参考图文件名不正确。")
    duration = _number(duration, "时长不正确。")
    frame_rate = _number(frame_rate, "帧率不正确。")
    out_width, out_height = resolution_768(width, height)
    names = [_basename(item) for item in image_names]
    if not isinstance(image_sizes, list):
        raise VideoError("inject_field_unknown", "参考图尺寸无效，无法写入时间轴。")
    sizes = []
    for item in image_sizes:
        if not isinstance(item, (tuple, list)) or len(item) != 2:
            raise VideoError("inject_field_unknown", "参考图尺寸无效，无法写入时间轴。")
        sizes.append((item[0], item[1]))
    if not names:
        raise VideoError("inject_field_unknown", "参考图文件名不正确。")
    found = [
        (node_id, node) for node_id, node in graph.items()
        if isinstance(node, dict) and node.get("class_type") == DIRECTOR_CLASS
    ]
    if len(found) != 1:
        raise VideoError("inject_field_unknown", "找不到唯一的 MiniMaxH3Director 节点。")
    node_id, _node = found[0]
    edited = copy.deepcopy(graph)
    inputs = edited[node_id].get("inputs")
    if not isinstance(inputs, dict):
        raise VideoError("inject_field_unknown", "注入所需的字段不在这个节点上。")
    timeline = _object(inputs.get("timeline_data"), "注入所需的字段不在这个节点上。")
    items = timeline.get("items")
    continuity = timeline.get("continuity")
    if not isinstance(items, list) or not isinstance(continuity, dict) or "resolved_prompt" not in timeline:
        raise VideoError("inject_field_unknown", "注入所需的字段不在这个节点上。")
    items = _sync_image_items(items, names, sizes, now_ms if now_ms is not None else int(time.time() * 1000))
    builder = _object(inputs.get("builder_state"), "注入所需的字段不在这个节点上。")
    timeline_builder = _object(timeline.get("builder_state"), "注入所需的字段不在这个节点上。")
    inputs["width"] = out_width
    inputs["height"] = out_height
    inputs["duration"] = duration
    inputs["frame_rate"] = frame_rate
    inputs["prompt"] = prompt
    builder["duration"] = duration
    builder["simple_prompt"] = prompt
    inputs["builder_state"] = json.dumps(builder, ensure_ascii=False)
    timeline_builder["duration"] = duration
    timeline_builder["simple_prompt"] = prompt
    timeline["builder_state"] = timeline_builder
    timeline["resolved_prompt"] = prompt
    continuity["continuation_prompt"] = prompt
    timeline["items"] = items
    inputs["timeline_data"] = json.dumps(timeline, ensure_ascii=False)
    return edited
