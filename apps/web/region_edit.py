"""上一张图上的一块区域。只处理像素和本机标记，不连接 ComfyUI，也不保存提示词。"""

from __future__ import annotations

import json
import math
import os
import re
import struct
import threading
import zlib

PNG_SIG = b"\x89PNG\r\n\x1a\n"
MIN_SPAN = 0.04
MIN_PIXELS = 32
FEATHER = 8
MAX_SIDE = 8192
_TOOL = "character_image_adult"
_ARTIFACT = re.compile(r"^art_[0-9a-f]{32}$")
_CHARACTER = re.compile(r"^k_[0-9a-f]{8}$")
_SEED_MAX = 2**31 - 1
_ACTIONS = {"redraw_region", "pose"}
_BANNED = {"prompt", "summary", "text", "label", "description", "negative", "fields"}
_ASPECTS = (("1:1", 1.0), ("16:9", 16 / 9), ("9:16", 9 / 16))
_MARK_LOCK = threading.Lock()


class RegionError(Exception):
    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


def normalize_edit(raw) -> dict:
    """只留下动作、工件编号和区域。多出来的键丢掉。"""
    if not isinstance(raw, dict):
        raise RegionError("改图资料要是对象。")
    action = raw.get("action")
    if action not in _ACTIONS:
        raise RegionError("改图只能重画一块，或标姿势不对。")
    artifact_id = raw.get("artifact_id")
    if not isinstance(artifact_id, str) or not _ARTIFACT.fullmatch(artifact_id):
        raise RegionError("要改的图不在这一轮里。")
    edit = {"action": action, "artifact_id": artifact_id}
    if action == "redraw_region":
        edit["region"] = _region(raw.get("region"))
    return edit


def pixel_box(width: int, height: int, region: dict) -> tuple[int, int, int, int]:
    if width < MIN_PIXELS or height < MIN_PIXELS:
        raise RegionError("这张图太小，没法只重画一块。")
    x = int(region["x"] * width)
    y = int(region["y"] * height)
    box_w = int(round(region["w"] * width))
    box_h = int(round(region["h"] * height))
    if x < 0 or y < 0 or x >= width or y >= height:
        raise RegionError("重画区域要落在图里。")
    box_w = min(box_w, width - x)
    box_h = min(box_h, height - y)
    if box_w < MIN_PIXELS or box_h < MIN_PIXELS:
        raise RegionError("重画的一块太小了。")
    return x, y, box_w, box_h


def nearest_aspect(width: int, height: int) -> str:
    if width < 1 or height < 1:
        return "1:1"
    ratio = width / height
    name, _value = min(_ASPECTS, key=lambda item: abs(math.log(ratio / item[1])))
    return name


def decode_png(data: bytes) -> tuple[int, int, bytes]:
    """返回宽、高和展平后的 RGB。只接受 8 位、无交错的真彩色 PNG。"""
    if not isinstance(data, (bytes, bytearray)) or not bytes(data).startswith(PNG_SIG):
        raise RegionError("这张图读不了。")
    data = bytes(data)
    offset = 8
    width = height = None
    channels = 0
    idat = bytearray()
    while offset + 12 <= len(data):
        length = int.from_bytes(data[offset:offset + 4], "big")
        if offset + 12 + length > len(data):
            raise RegionError("这张图读不了。")
        kind = data[offset + 4:offset + 8]
        chunk = data[offset + 8:offset + 8 + length]
        crc = int.from_bytes(data[offset + 8 + length:offset + 12 + length], "big")
        if (zlib.crc32(kind + chunk) & 0xFFFFFFFF) != crc:
            raise RegionError("这张图读不了。")
        if kind == b"IHDR":
            if width is not None or len(chunk) != 13:
                raise RegionError("这张图读不了。")
            width, height = struct.unpack(">II", chunk[:8])
            bit, color, comp, filt, inter = chunk[8:13]
            if bit != 8 or color not in (2, 6) or comp != 0 or filt != 0 or inter != 0:
                raise RegionError("这张图的格式不能重画。")
            if not (1 <= width <= MAX_SIDE and 1 <= height <= MAX_SIDE):
                raise RegionError("这张图的尺寸不能重画。")
            channels = 4 if color == 6 else 3
        elif kind == b"IDAT":
            idat.extend(chunk)
        elif kind == b"IEND":
            break
        offset += 12 + length
    if width is None or not idat:
        raise RegionError("这张图读不了。")
    stride = width * channels
    limit = height * (stride + 1)
    try:
        decoder = zlib.decompressobj()
        raw = decoder.decompress(bytes(idat), limit + 1)
        if decoder.unconsumed_tail or len(raw) != limit:
            raise RegionError("这张图读不了。")
    except zlib.error as exc:
        raise RegionError("这张图读不了。") from exc
    pixels = _unfilter(raw, height, stride, channels)
    if channels == 4:
        pixels = _flatten(pixels, width, height)
    return width, height, pixels


def encode_png(width: int, height: int, pixels: bytes) -> bytes:
    if width < 1 or height < 1 or len(pixels) != width * height * 3:
        raise RegionError("这张图写不了。")
    stride = width * 3
    raw = bytearray()
    for y in range(height):
        raw.append(0)
        raw.extend(pixels[y * stride:(y + 1) * stride])
    ihdr = struct.pack(">II", width, height) + bytes((8, 2, 0, 0, 0))
    return b"".join((
        PNG_SIG,
        _chunk(b"IHDR", ihdr),
        _chunk(b"IDAT", zlib.compress(bytes(raw), 9)),
        _chunk(b"IEND", b""),
    ))


def crop_rgb(pixels: bytes, width: int, box: tuple[int, int, int, int]) -> bytes:
    x, y, box_w, box_h = box
    out = bytearray(box_w * box_h * 3)
    for row in range(box_h):
        start = ((y + row) * width + x) * 3
        out[row * box_w * 3:(row + 1) * box_w * 3] = pixels[start:start + box_w * 3]
    return bytes(out)


def paste_rgb(base: bytes, width: int, height: int, patch: bytes, patch_w: int, patch_h: int,
               box: tuple[int, int, int, int], feather: int = FEATHER) -> bytes:
    """把重画结果缩回圈中的矩形。圈外的像素保持原样，边缘做一点过渡。"""
    x, y, box_w, box_h = box
    if len(base) != width * height * 3 or len(patch) != patch_w * patch_h * 3:
        raise RegionError("这张图写不了。")
    if x < 0 or y < 0 or box_w < 1 or box_h < 1 or x + box_w > width or y + box_h > height:
        raise RegionError("重画区域要落在图里。")
    scaled = patch if (patch_w, patch_h) == (box_w, box_h) else _scale(patch, patch_w, patch_h, box_w, box_h)
    out = bytearray(base)
    span = feather if box_w > feather * 2 and box_h > feather * 2 and feather > 0 else 0
    for row in range(box_h):
        for col in range(box_w):
            if span:
                edge = min(col, row, box_w - 1 - col, box_h - 1 - row)
                alpha = 1.0 if edge >= span else (edge + 0.5) / span
            else:
                alpha = 1.0
            dest = ((y + row) * width + (x + col)) * 3
            src = (row * box_w + col) * 3
            for channel in range(3):
                mixed = scaled[src + channel] * alpha + out[dest + channel] * (1 - alpha)
                value = int(round(mixed))
                out[dest + channel] = 0 if value < 0 else 255 if value > 255 else value
    return bytes(out)


def mark_line(edit: dict, seed, character_id=None, parent_seed=None) -> dict:
    """本机标记：动作、区域、种子、工件编号。没有提示词。"""
    action = edit.get("action")
    artifact_id = edit.get("artifact_id")
    if action not in _ACTIONS or not isinstance(artifact_id, str) or not _ARTIFACT.fullmatch(artifact_id):
        raise RegionError("改图资料不对。")
    if isinstance(seed, bool) or not isinstance(seed, int) or not 0 <= seed <= _SEED_MAX:
        raise RegionError("种子不对。")
    record = {"action": action, "artifact_id": artifact_id, "seed": seed}
    if action == "redraw_region":
        record["region"] = _region(edit.get("region"))
    if isinstance(character_id, str) and _CHARACTER.fullmatch(character_id):
        record["character_id"] = character_id
    if isinstance(parent_seed, int) and not isinstance(parent_seed, bool) and 0 <= parent_seed <= _SEED_MAX:
        record["parent_seed"] = parent_seed
    return record


def mark_directory() -> str | None:
    try:
        from services.tools import sandbox
    except ImportError:
        return None
    base = sandbox.pack_data_dir(_TOOL)
    if not isinstance(base, str) or not base:
        return None
    return base


def append_mark(directory: str, record: dict) -> None:
    if not isinstance(record, dict) or not record or _BANNED & set(record):
        raise RegionError("标记里不能有提示词。")
    line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
    if "\n" in line or "\r" in line:
        raise RegionError("标记里不能有提示词。")
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, "edits.jsonl")
    with _MARK_LOCK:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(line + "\n")


def _region(raw) -> dict:
    if not isinstance(raw, dict):
        raise RegionError("重画区域要落在图里。")
    found = {}
    for key in ("x", "y", "w", "h"):
        value = raw.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise RegionError("重画区域要落在图里。")
        number = float(value)
        if not math.isfinite(number):
            raise RegionError("重画区域要落在图里。")
        found[key] = number
    if not (0 <= found["x"] <= 1 and 0 <= found["y"] <= 1):
        raise RegionError("重画区域要落在图里。")
    if found["w"] < MIN_SPAN or found["h"] < MIN_SPAN or found["w"] > 1 or found["h"] > 1:
        raise RegionError("重画的一块太小了。")
    if found["x"] + found["w"] > 1.0001 or found["y"] + found["h"] > 1.0001:
        raise RegionError("重画区域要落在图里。")
    found["w"] = min(found["w"], 1 - found["x"])
    found["h"] = min(found["h"], 1 - found["y"])
    if found["w"] < MIN_SPAN or found["h"] < MIN_SPAN:
        raise RegionError("重画的一块太小了。")
    return {key: round(found[key], 4) for key in ("x", "y", "w", "h")}


def _chunk(kind: bytes, data: bytes) -> bytes:
    body = kind + data
    return len(data).to_bytes(4, "big") + body + (zlib.crc32(body) & 0xFFFFFFFF).to_bytes(4, "big")


def _paeth(left: int, up: int, upper_left: int) -> int:
    estimate = left + up - upper_left
    left_span = abs(estimate - left)
    up_span = abs(estimate - up)
    diag_span = abs(estimate - upper_left)
    if left_span <= up_span and left_span <= diag_span:
        return left
    if up_span <= diag_span:
        return up
    return upper_left


def _unfilter(raw: bytes, height: int, stride: int, channels: int) -> bytes:
    out = bytearray(height * stride)
    prev = bytearray(stride)
    offset = 0
    for y in range(height):
        kind = raw[offset]
        row = raw[offset + 1:offset + 1 + stride]
        offset += 1 + stride
        current = bytearray(stride)
        for index, value in enumerate(row):
            left = current[index - channels] if index >= channels else 0
            up = prev[index]
            upper_left = prev[index - channels] if index >= channels else 0
            if kind == 0:
                current[index] = value
            elif kind == 1:
                current[index] = (value + left) & 255
            elif kind == 2:
                current[index] = (value + up) & 255
            elif kind == 3:
                current[index] = (value + ((left + up) // 2)) & 255
            elif kind == 4:
                current[index] = (value + _paeth(left, up, upper_left)) & 255
            else:
                raise RegionError("这张图的格式不能重画。")
        out[y * stride:(y + 1) * stride] = current
        prev = current
    return bytes(out)


def _flatten(pixels: bytes, width: int, height: int) -> bytes:
    rgb = bytearray(width * height * 3)
    for index in range(width * height):
        alpha = pixels[index * 4 + 3] / 255
        for channel in range(3):
            mixed = pixels[index * 4 + channel] * alpha + 255 * (1 - alpha)
            rgb[index * 3 + channel] = int(round(mixed))
    return bytes(rgb)


def _scale(pixels: bytes, src_w: int, src_h: int, dest_w: int, dest_h: int) -> bytes:
    out = bytearray(dest_w * dest_h * 3)
    for y in range(dest_h):
        src_y = (y + 0.5) * src_h / dest_h - 0.5
        y0 = math.floor(src_y)
        if y0 < 0:
            y0 = 0
            frac_y = 0.0
        else:
            frac_y = src_y - y0
        y1 = y0 + 1 if y0 + 1 < src_h else y0
        for x in range(dest_w):
            src_x = (x + 0.5) * src_w / dest_w - 0.5
            x0 = math.floor(src_x)
            if x0 < 0:
                x0 = 0
                frac_x = 0.0
            else:
                frac_x = src_x - x0
            x1 = x0 + 1 if x0 + 1 < src_w else x0
            for channel in range(3):
                p00 = pixels[(y0 * src_w + x0) * 3 + channel]
                p10 = pixels[(y0 * src_w + x1) * 3 + channel]
                p01 = pixels[(y1 * src_w + x0) * 3 + channel]
                p11 = pixels[(y1 * src_w + x1) * 3 + channel]
                top = p00 * (1 - frac_x) + p10 * frac_x
                bottom = p01 * (1 - frac_x) + p11 * frac_x
                value = int(round(top * (1 - frac_y) + bottom * frac_y))
                out[(y * dest_w + x) * 3 + channel] = 0 if value < 0 else 255 if value > 255 else value
    return bytes(out)
