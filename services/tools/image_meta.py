"""从本地图片字节里尽力抽出提示词和 workflow 参数。

职责：只在宿主进程内解析 PNG 文本块和 A1111 parameters。抽不到或格式异常时降级，
不阻断导入。不返回路径，也不把原图像素交给调用方以外的地方。
参数：无。本模块没有进程入口。
返回值：无。
副作用：无。
"""

from __future__ import annotations

import json
import re
import struct
import zlib

_PNG_SIG = b"\x89PNG\r\n\x1a\n"
_SEED_MAX = 2 ** 53 - 1
_SAMPLER_MARKERS = (
    "KSamplerAdvanced",
    "KSampler",
    "SamplerCustomAdvanced",
    "SamplerCustom",
    "Sampler",
)
_TEXT_NODES = ("CLIPTextEncodeFlux", "CLIPTextEncode")
_MODEL_NODES = (
    "CheckpointLoaderSimple",
    "CheckpointLoader",
    "UNETLoader",
    "DiffusionModelLoader",
)
_LORA_NODES = ("LoraLoaderModelOnly", "LoraLoader")
_LATENT_NODES = ("EmptySD3LatentImage", "EmptyLatentImage")
_LORA_TAG = re.compile(r"<lora:([^:>]+):([+-]?(?:\d+(?:\.\d*)?|\.\d+))>", re.I)
_UNSAFE_NAME = re.compile(r"[\x00-\x1f/\\:]")


def extract_generation(raw: bytes, *, width: int, height: int) -> dict:
    """抽出导入关键帧要用的生成参数。

    职责：优先 ComfyUI ``prompt`` API 图，其次 A1111 ``parameters``。失败时给 inherit/off 默认值。
    参数：``raw`` 是原始图片字节；``width`` / ``height`` 是解码后的实际像素。
    返回值：含 prompt、model、lora、lora_stack、steps、latent、seed、metadata_found。
    副作用：无。
    """
    found = {
        "prompt": "",
        "model": {"mode": "inherit"},
        "lora": {"mode": "off"},
        "lora_stack": [],
        "steps": None,
        "latent": {"width": int(width), "height": int(height)},
        "seed": None,
        "metadata_found": False,
    }
    try:
        texts = _png_text_chunks(raw) if isinstance(raw, bytes) and raw.startswith(_PNG_SIG) else {}
        parsed = _from_comfy(texts) or _from_a1111(texts)
        if parsed:
            found.update(parsed)
            found["metadata_found"] = True
        if not isinstance(found.get("latent"), dict) or not found["latent"].get("width"):
            found["latent"] = {"width": int(width), "height": int(height)}
    except Exception:
        found["metadata_found"] = False
    return found


def _png_text_chunks(data: bytes) -> dict[str, str]:
    out: dict[str, str] = {}
    if not data.startswith(_PNG_SIG):
        return out
    pos = 8
    length = len(data)
    while pos + 8 <= length:
        size = struct.unpack_from(">I", data, pos)[0]
        tag = data[pos + 4: pos + 8]
        start = pos + 8
        end = start + size
        if size < 0 or end + 4 > length:
            break
        payload = data[start:end]
        pos = end + 4
        if tag == b"IEND":
            break
        key, value = "", ""
        if tag == b"tEXt":
            key, value = _decode_text(payload)
        elif tag == b"zTXt":
            key, value = _decode_ztxt(payload)
        elif tag == b"iTXt":
            key, value = _decode_itxt(payload)
        if key and key not in out and isinstance(value, str):
            out[key] = value
    return out


def _decode_text(payload: bytes) -> tuple[str, str]:
    nul = payload.find(b"\x00")
    if nul <= 0:
        return "", ""
    return payload[:nul].decode("latin-1", errors="replace"), payload[nul + 1:].decode("latin-1", errors="replace")


def _decode_ztxt(payload: bytes) -> tuple[str, str]:
    nul = payload.find(b"\x00")
    if nul <= 0 or nul + 2 > len(payload) or payload[nul + 1] != 0:
        return "", ""
    key = payload[:nul].decode("latin-1", errors="replace")
    try:
        value = zlib.decompress(payload[nul + 2:]).decode("latin-1", errors="replace")
    except zlib.error:
        return key, ""
    return key, value


def _decode_itxt(payload: bytes) -> tuple[str, str]:
    nul = payload.find(b"\x00")
    if nul <= 0 or nul + 2 > len(payload):
        return "", ""
    key = payload[:nul].decode("latin-1", errors="replace")
    flag = payload[nul + 1]
    method = payload[nul + 2]
    rest = payload[nul + 3:]
    nul2 = rest.find(b"\x00")
    if nul2 < 0:
        return key, ""
    rest = rest[nul2 + 1:]
    nul3 = rest.find(b"\x00")
    if nul3 < 0:
        return key, ""
    text = rest[nul3 + 1:]
    if flag == 1:
        if method != 0:
            return key, ""
        try:
            text = zlib.decompress(text)
        except zlib.error:
            return key, ""
    try:
        value = text.decode("utf-8")
    except UnicodeDecodeError:
        value = text.decode("latin-1", errors="replace")
    return key, value


def _from_comfy(texts: dict[str, str]) -> dict | None:
    graph = None
    for key in ("prompt", "Prompt"):
        raw = texts.get(key)
        if isinstance(raw, str) and raw.strip().startswith("{"):
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                parsed = None
            if isinstance(parsed, dict):
                graph = parsed
                break
    if graph is None:
        return None
    by_id = {str(nid): node for nid, node in graph.items() if isinstance(node, dict)}
    if not by_id:
        return None
    prompt = _comfy_prompt(by_id) or ""
    model = _comfy_model(by_id)
    stack = _comfy_loras(by_id)
    first = stack[0] if stack else None
    lora = {"mode": "off"}
    if isinstance(first, dict):
        lora = {
            "mode": "override",
            "name": first["name"],
            "strength_model": first["strength_model"],
            "strength_clip": first["strength_clip"],
        }
    latent = _comfy_latent(by_id)
    return {
        "prompt": prompt,
        "model": model,
        "lora": lora,
        "lora_stack": stack,
        "steps": _comfy_steps(by_id),
        "latent": latent,
        "seed": _comfy_seed(by_id),
    }


def _comfy_prompt(by_id: dict) -> str | None:
    for node in by_id.values():
        class_type = str(node.get("class_type") or "")
        if not any(marker in class_type for marker in _SAMPLER_MARKERS):
            continue
        inputs = node.get("inputs") if isinstance(node.get("inputs"), dict) else {}
        text = _follow_text(by_id, inputs.get("positive"))
        if text:
            return text
    for node in by_id.values():
        class_type = str(node.get("class_type") or "")
        if not any(marker in class_type for marker in _TEXT_NODES):
            continue
        text = _node_text(node)
        if text:
            return text
    return None


def _node_text(node: dict) -> str | None:
    inputs = node.get("inputs") if isinstance(node.get("inputs"), dict) else {}
    for key in ("text", "clip_l", "t5xxl", "prompt"):
        value = inputs.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _follow_text(by_id: dict, link, depth: int = 8) -> str | None:
    nid = _link_id(link)
    if not nid or depth < 0 or nid not in by_id:
        return None
    node = by_id[nid]
    class_type = str(node.get("class_type") or "")
    if any(marker in class_type for marker in _TEXT_NODES):
        return _node_text(node)
    inputs = node.get("inputs") if isinstance(node.get("inputs"), dict) else {}
    for key in ("conditioning", "conditioning_1", "positive", "text"):
        if key in inputs:
            hit = _follow_text(by_id, inputs.get(key), depth - 1)
            if hit:
                return hit
    for key, value in inputs.items():
        if key in ("clip", "model", "vae", "pixels", "image", "latent"):
            continue
        if isinstance(value, list) and value:
            hit = _follow_text(by_id, value, depth - 1)
            if hit:
                return hit
    return None


def _comfy_model(by_id: dict) -> dict:
    for node in by_id.values():
        class_type = str(node.get("class_type") or "")
        if not any(marker == class_type or marker in class_type for marker in _MODEL_NODES):
            continue
        inputs = node.get("inputs") if isinstance(node.get("inputs"), dict) else {}
        for key in ("ckpt_name", "unet_name", "model_name", "diffusion_model"):
            name = _safe_filename(inputs.get(key))
            if name:
                return {"mode": "override", "name": name}
    return {"mode": "inherit"}


def _comfy_loras(by_id: dict) -> list[dict]:
    found = []
    for node in by_id.values():
        class_type = str(node.get("class_type") or "")
        inputs = node.get("inputs") if isinstance(node.get("inputs"), dict) else {}
        if "Power Lora Loader" in class_type:
            slots = []
            for key, value in inputs.items():
                if not isinstance(key, str) or not key.startswith("lora_"):
                    continue
                try:
                    index = int(key.split("_", 1)[1])
                except ValueError:
                    continue
                slots.append((index, value))
            for _index, value in sorted(slots):
                item = _lora_from_power(value)
                if item:
                    found.append(item)
            continue
        if any(marker == class_type or marker in class_type for marker in _LORA_NODES):
            item = _lora_from_loader(inputs)
            if item:
                found.append(item)
    return found[:10]


def _lora_from_power(value) -> dict | None:
    if not isinstance(value, dict) or value.get("on") is not True:
        return None
    name = _safe_filename(value.get("lora") or value.get("name"))
    if not name:
        return None
    strength = _as_float(value.get("strength"), 1.0)
    return {
        "name": name,
        "strength_model": _as_float(value.get("strength_model"), strength),
        "strength_clip": _as_float(value.get("strength_clip"), strength),
    }


def _lora_from_loader(inputs: dict) -> dict | None:
    name = _safe_filename(inputs.get("lora_name") or inputs.get("lora"))
    if not name:
        return None
    strength = _as_float(inputs.get("strength"), 1.0)
    return {
        "name": name,
        "strength_model": _as_float(inputs.get("strength_model"), strength),
        "strength_clip": _as_float(inputs.get("strength_clip"), strength),
    }


def _comfy_steps(by_id: dict) -> int | None:
    for node in by_id.values():
        class_type = str(node.get("class_type") or "")
        inputs = node.get("inputs") if isinstance(node.get("inputs"), dict) else {}
        if any(marker in class_type for marker in _SAMPLER_MARKERS) or "Scheduler" in class_type:
            steps = _as_int(inputs.get("steps"))
            if steps is not None:
                return steps
    return None


def _comfy_seed(by_id: dict) -> int | None:
    for node in by_id.values():
        class_type = str(node.get("class_type") or "")
        inputs = node.get("inputs") if isinstance(node.get("inputs"), dict) else {}
        if any(marker in class_type for marker in _SAMPLER_MARKERS) or class_type == "RandomNoise":
            for key in ("seed", "noise_seed"):
                seed = _as_seed(inputs.get(key))
                if seed is not None:
                    return seed
    return None


def _comfy_latent(by_id: dict) -> dict | None:
    for node in by_id.values():
        class_type = str(node.get("class_type") or "")
        if not any(marker == class_type or marker in class_type for marker in _LATENT_NODES):
            continue
        inputs = node.get("inputs") if isinstance(node.get("inputs"), dict) else {}
        width = _as_int(inputs.get("width"))
        height = _as_int(inputs.get("height"))
        if width and height:
            return {"width": width, "height": height}
    return None


def _from_a1111(texts: dict[str, str]) -> dict | None:
    raw = None
    for key in ("parameters", "Parameters"):
        if isinstance(texts.get(key), str) and texts[key].strip():
            raw = texts[key]
            break
    if raw is None:
        return None
    text = raw.replace("\r\n", "\n").replace("\r", "\n")
    cut = len(text)
    for marker in ("\nNegative prompt:", "\nNegative Prompt:", "\nSteps:"):
        idx = text.find(marker)
        if idx >= 0:
            cut = min(cut, idx)
    prompt = text[:cut].strip()
    steps = _search_int(text, r"Steps:\s*(\d+)")
    seed = _as_seed(_search_int(text, r"Seed:\s*(\d+)"))
    size = re.search(r"Size:\s*(\d+)\s*x\s*(\d+)", text)
    latent = None
    if size:
        latent = {"width": int(size.group(1)), "height": int(size.group(2))}
    model_name = None
    model_hit = re.search(r"Model:\s*([^,\n]+)", text)
    if model_hit:
        model_name = _safe_filename(model_hit.group(1).strip())
    stack = []
    for match in _LORA_TAG.finditer(text):
        name = _safe_filename(match.group(1).strip())
        if not name:
            continue
        strength = _as_float(match.group(2), 1.0)
        stack.append({"name": name, "strength_model": strength, "strength_clip": strength})
    first = stack[0] if stack else None
    lora = {"mode": "off"}
    if isinstance(first, dict):
        lora = {
            "mode": "override",
            "name": first["name"],
            "strength_model": first["strength_model"],
            "strength_clip": first["strength_clip"],
        }
    if not prompt and steps is None and seed is None and not model_name and not stack:
        return None
    return {
        "prompt": prompt,
        "model": {"mode": "override", "name": model_name} if model_name else {"mode": "inherit"},
        "lora": lora,
        "lora_stack": stack[:10],
        "steps": steps,
        "latent": latent,
        "seed": seed,
    }


def _link_id(link) -> str | None:
    if isinstance(link, list) and link:
        return str(link[0])
    if isinstance(link, (str, int)):
        return str(link)
    return None


def _safe_filename(value) -> str | None:
    if not isinstance(value, str):
        return None
    name = value.strip().replace("\\", "/").split("/")[-1]
    if not name or name in (".", "..") or _UNSAFE_NAME.search(name) or ".." in name:
        return None
    return name[:180]


def _as_int(value) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value.strip())
    return None


def _as_seed(value) -> int | None:
    number = _as_int(value)
    if number is None or number < 0 or number > _SEED_MAX:
        return None
    return number


def _as_float(value, default: float) -> float:
    if isinstance(value, bool) or value is None:
        return float(default)
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return float(default)
    return float(default)


def _search_int(text: str, pattern: str) -> int | None:
    matched = re.search(pattern, text)
    if not matched:
        return None
    return _as_int(matched.group(1))
