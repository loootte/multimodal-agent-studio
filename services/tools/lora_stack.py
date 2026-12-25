"""LoRA stack 的规范化、公开视图和 Comfy 注入。

职责：只收文件名、单强度和启用开关。不存本机路径。Comfy 写入已有的
``Lora Loader Stack (rgthree)`` 节点；槽位不够时按模型链接顺序使用后续节点，
仍不够再安全串接。不改 ``MiniMaxH3Director`` 和 ``DaSiWa_SeedControl``。
参数：无。本模块没有进程入口。
返回值：无。
副作用：注入函数返回新图，不修改调用方传入的对象。
"""

from __future__ import annotations

import copy
import math
import os
import re

from services.tools.video_host import VideoError

STACK_CLASS = "Lora Loader Stack (rgthree)"
STACK_MAX = 10
STRENGTH_MAX = 2
_SLOT = re.compile(r"^lora_(\d+)$")
_DEFAULT_SLOTS = 4


def normalize_lora_stack(value, *, missing_ok: bool = True) -> list[dict]:
    """把调用方的 LoRA stack 收成最多 10 条。

    职责：每条只留 ``name``、``strength``、``enabled``。缺省 ``enabled`` 为真。
    名字只接受相对文件名，拒绝绝对路径和 ``..``。
    参数：``value`` 是列表或 None；``missing_ok`` 为真时缺省得到空列表。
    返回值：规范化后的新列表。
    副作用：不合格时抛 ``VideoError(request_invalid)``。
    """
    if value is None:
        if missing_ok:
            return []
        raise VideoError("request_invalid", "LoRA stack 不合格。")
    if not isinstance(value, list):
        raise VideoError("request_invalid", "LoRA stack 必须是列表。")
    if len(value) > STACK_MAX:
        raise VideoError("request_invalid", "LoRA stack 最多 10 条。")
    out = []
    for item in value:
        out.append(_normalize_entry(item))
    return out


def public_lora_stack(value) -> list[dict]:
    """公开视图里的 LoRA stack。

    职责：坏数据收成空列表，不把路径交出去。
    参数：``value`` 是任务上记下的 stack。
    返回值：规范化列表。不合格时为空。
    副作用：无。
    """
    try:
        return normalize_lora_stack(value if value is not None else [])
    except VideoError:
        return []


def enabled_entries(stack) -> list[dict]:
    """取出要注入的启用项，保持原顺序。

    职责：``enabled`` 为假的条目不写入工作流，也不传给 tela。
    参数：``stack`` 是已经规范化的列表。
    返回值：启用项列表。
    副作用：无。
    """
    rows = stack if isinstance(stack, list) else []
    return [item for item in rows if isinstance(item, dict) and item.get("enabled") is not False]


def safe_basename(value) -> str | None:
    """留下可以给面板看的文件名。

    职责：只取最后一段。拒绝分隔符残留、``..`` 和空名。
    参数：``value`` 是候选名字或路径。
    返回值：文件名。不合格时为 None。
    副作用：无。
    """
    if not isinstance(value, str):
        return None
    name = value.replace("\\", "/").strip()
    if not name or name.endswith("/"):
        return None
    base = name.rsplit("/", 1)[-1]
    if not base or base in (".", "..") or ".." in base or "/" in base or "\\" in base:
        return None
    if len(base) >= 2 and base[0].isalpha() and base[1] == ":":
        return None
    return base[:180]


def graph_model_name(graph) -> str | None:
    """从 API 图里取出底模文件名。

    职责：优先 ``UNETLoader.unet_name``，其次 checkpoint 的 ``ckpt_name``。
    只返回文件名，不返回路径。
    参数：``graph`` 是节点映射。
    返回值：文件名。找不到时为 None。
    副作用：无。
    """
    if not isinstance(graph, dict):
        return None
    unet = None
    checkpoint = None
    for node in graph.values():
        if not isinstance(node, dict):
            continue
        inputs = node.get("inputs") if isinstance(node.get("inputs"), dict) else {}
        class_type = node.get("class_type")
        if class_type == "UNETLoader" and unet is None:
            unet = safe_basename(inputs.get("unet_name"))
        if class_type in ("CheckpointLoaderSimple", "CheckpointLoader") and checkpoint is None:
            checkpoint = safe_basename(inputs.get("ckpt_name"))
    return unet or checkpoint


def apply_lora_stack(graph, stack, *, workflow_name=None, allow_chain: bool = True) -> dict:
    """把启用的 LoRA 写入图里的 Lora Loader Stack 节点。

    职责：按已有节点顺序填 ``lora_XX`` / ``strength_XX``。未用槽写成 ``None``。
    单个节点默认 4 槽；启用项更多时继续写后续已有节点。仍不够时，在最后
    一个 stack 节点后面串接新节点，并改接原来吃它输出的节点。
    没有启用项时把已有槽写成 ``None``，关掉模板里原来的 LoRA。
    参数：``graph`` 是 API 图；``stack`` 是规范化列表；``workflow_name`` 可把库存名换成 Comfy 原文。
    返回值：新的图。
    副作用：不修改 ``graph``。没有 stack 节点、槽位无法放下或名字不合格时抛 ``VideoError``。
    """
    enabled = enabled_entries(normalize_lora_stack(stack if stack is not None else []))
    if not isinstance(graph, dict):
        raise VideoError("request_invalid", "API 图必须是节点映射。")
    edited = copy.deepcopy(graph)
    nodes = _stack_nodes(edited)
    if not nodes:
        raise VideoError("lora_slot_missing", "当前工作流没有 Lora Loader Stack (rgthree) 节点。")
    if not enabled:
        for node_id, slot in _collect_slots(edited, nodes):
            edited[node_id]["inputs"][f"lora_{slot:02d}"] = "None"
        return edited
    names = []
    for item in enabled:
        raw = item["name"]
        mapped = workflow_name(raw) if callable(workflow_name) else raw
        if not isinstance(mapped, str) or not mapped:
            raise VideoError("lora_not_listed", "LoRA 不在本机列表里。")
        names.append((mapped, item["strength"]))
    slots = _collect_slots(edited, nodes)
    while len(slots) < len(names):
        if not allow_chain:
            raise VideoError("lora_slot_missing", "LoRA 槽位不够。")
        nodes.append(_chain_stack_node(edited, nodes[-1]))
        slots = _collect_slots(edited, nodes)
        if len(slots) >= len(names):
            break
        if len(nodes) > STACK_MAX:
            raise VideoError("lora_slot_missing", "LoRA 槽位不够，无法写入 10 条。")
    if len(slots) < len(names):
        raise VideoError("lora_slot_missing", "LoRA 槽位不够。")
    for index, (node_id, slot) in enumerate(slots):
        inputs = edited[node_id]["inputs"]
        key = f"{slot:02d}"
        if index < len(names):
            inputs[f"lora_{key}"] = names[index][0]
            inputs[f"strength_{key}"] = names[index][1]
        else:
            inputs[f"lora_{key}"] = "None"
    return edited


def workflow_has_stack(graph) -> bool:
    """图里有没有 Lora Loader Stack 节点。"""
    return bool(_stack_nodes(graph if isinstance(graph, dict) else {}))


def resolve_lora_file(directory: str, name: str) -> str:
    """在宿主 LoRA 目录里解析一个相对文件名。

    职责：拒绝绝对路径、盘符和 ``..``。realpath 之后必须仍在这个目录里。
    参数：``directory`` 是已配置的 LoRA 目录；``name`` 是相对文件名。
    返回值：文件的真实路径。
    副作用：不合格或文件不在时抛 ``VideoError``。
    """
    if not isinstance(directory, str) or not directory:
        raise VideoError("lora_not_listed", "宿主还没有配置 LoRA 目录。")
    if not isinstance(name, str) or not name:
        raise VideoError("request_invalid", "LoRA 名不合格。")
    canonical = name.replace("\\", "/")
    if not _relative_lora_name(canonical):
        raise VideoError("path_forbidden", "LoRA 只接受目录内的相对文件名。")
    root = os.path.realpath(directory)
    if not os.path.isdir(root):
        raise VideoError("lora_not_listed", "宿主还没有配置 LoRA 目录。")
    candidate = os.path.realpath(os.path.join(root, *canonical.split("/")))
    if candidate != root and not candidate.startswith(root + os.sep):
        raise VideoError("path_forbidden", "LoRA 只接受目录内的相对文件名。")
    if not os.path.isfile(candidate):
        raise VideoError("lora_not_listed", "LoRA 不在本机列表里。")
    return candidate


def _normalize_entry(item) -> dict:
    if not isinstance(item, dict) or set(item) - {"name", "strength", "enabled"}:
        raise VideoError("request_invalid", "LoRA stack 条目不合格。")
    name = item.get("name")
    if not isinstance(name, str) or not name:
        raise VideoError("request_invalid", "LoRA 名不合格。")
    name = name.replace("\\", "/")
    if not _relative_lora_name(name):
        raise VideoError("path_forbidden", "LoRA 只接受不含绝对路径的文件名。")
    strength = item.get("strength")
    if isinstance(strength, bool) or not isinstance(strength, (int, float)):
        raise VideoError("request_invalid", "LoRA 强度不合格。")
    if isinstance(strength, float) and not math.isfinite(strength):
        raise VideoError("request_invalid", "LoRA 强度不合格。")
    if strength < 0 or strength > STRENGTH_MAX:
        raise VideoError("request_invalid", "LoRA 强度不合格。")
    enabled = item.get("enabled", True)
    if not isinstance(enabled, bool):
        raise VideoError("request_invalid", "LoRA 启用开关不合格。")
    return {"name": name, "strength": strength, "enabled": enabled}


def _relative_lora_name(name: str) -> bool:
    if not name or name.startswith("/") or "//" in name:
        return False
    if len(name) >= 2 and name[0].isalpha() and name[1] == ":":
        return False
    for char in name:
        if ord(char) < 32 or ord(char) == 127:
            return False
    parts = name.split("/")
    if any(part in ("", ".", "..") or ":" in part for part in parts):
        return False
    return True


def _stack_nodes(graph: dict) -> list[str]:
    found = [
        node_id for node_id, node in graph.items()
        if isinstance(node_id, str) and isinstance(node, dict) and node.get("class_type") == STACK_CLASS
    ]
    return _order_stack_nodes(graph, found)


def _order_stack_nodes(graph: dict, node_ids: list[str]) -> list[str]:
    remaining = set(node_ids)
    ordered = []
    progressed = True
    while remaining and progressed:
        progressed = False
        for node_id in list(remaining):
            inputs = graph.get(node_id, {}).get("inputs") if isinstance(graph.get(node_id), dict) else None
            source = None
            if isinstance(inputs, dict) and isinstance(inputs.get("model"), list) and inputs["model"]:
                source = str(inputs["model"][0])
            if source in remaining:
                continue
            ordered.append(node_id)
            remaining.remove(node_id)
            progressed = True
    leftover = sorted(remaining, key=_node_sort)
    return ordered + leftover


def _node_sort(node_id: str):
    if isinstance(node_id, str) and node_id.isdigit():
        return (0, int(node_id), node_id)
    return (1, 0, str(node_id))


def _collect_slots(graph: dict, node_ids: list[str]) -> list[tuple[str, int]]:
    slots = []
    for node_id in node_ids:
        node = graph.get(node_id)
        inputs = node.get("inputs") if isinstance(node, dict) else None
        if not isinstance(inputs, dict):
            raise VideoError("lora_slot_missing", "Lora Loader Stack 节点缺少输入。")
        found = sorted({
            int(match.group(1))
            for key in inputs
            if isinstance(key, str) and (match := _SLOT.fullmatch(key))
        })
        if not found:
            found = list(range(1, _DEFAULT_SLOTS + 1))
            for slot in found:
                inputs.setdefault(f"lora_{slot:02d}", "None")
                inputs.setdefault(f"strength_{slot:02d}", 1)
        slots.extend((node_id, slot) for slot in found)
    return slots


def _chain_stack_node(graph: dict, previous_id: str) -> str:
    previous = graph.get(previous_id)
    if not isinstance(previous, dict) or not isinstance(previous.get("inputs"), dict):
        raise VideoError("lora_slot_missing", "找不到可以串接的 Lora Loader Stack 节点。")
    new_id = _next_node_id(graph)
    consumers = []
    for node_id, node in graph.items():
        if node_id == previous_id or not isinstance(node, dict):
            continue
        inputs = node.get("inputs")
        if not isinstance(inputs, dict):
            continue
        for key, value in inputs.items():
            if isinstance(value, list) and value and str(value[0]) == str(previous_id):
                consumers.append((node_id, key, value[1] if len(value) > 1 else 0))
    if not consumers:
        raise VideoError("lora_slot_missing", "LoRA 槽位不够，无法安全串接。")
    graph[new_id] = {
        "class_type": STACK_CLASS,
        "inputs": {
            "model": [previous_id, 0],
            "clip": [previous_id, 1],
            "lora_01": "None",
            "strength_01": 1,
            "lora_02": "None",
            "strength_02": 1,
            "lora_03": "None",
            "strength_03": 1,
            "lora_04": "None",
            "strength_04": 1,
        },
        "_meta": {"title": STACK_CLASS},
    }
    for node_id, key, index in consumers:
        graph[node_id]["inputs"][key] = [new_id, index]
    return new_id


def _next_node_id(graph: dict) -> str:
    highest = 0
    for node_id in graph:
        if isinstance(node_id, str) and node_id.isdigit():
            highest = max(highest, int(node_id))
    candidate = highest + 1
    while str(candidate) in graph:
        candidate += 1
    return str(candidate)
