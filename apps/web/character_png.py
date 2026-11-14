"""把角色资料写进 PNG 的 iTXt（关键字 mas.character），再读出来。

未压缩的 UTF-8 JSON。不写拼好的提示词。
格式和 character_image_adult 工具包里的 png_meta.py 一致。
出图落盘后由宿主写入，已安装的工具在沙箱里写不了工件目录。
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import zlib

KEYWORD = "mas.character"
TOOL = "character_image_adult"
PNG_SIG = b"\x89PNG\r\n\x1a\n"
SEED_MAX = 2**31 - 1
META_MAX = 16384
KEY = re.compile(r"^[a-z][a-z0-9_]{0,47}$")
CHARACTER_ID = re.compile(r"^k_[0-9a-f]{8}$")
CFG = re.compile(r"^\d{1,2}(\.\d{1,2})?$")
GRAPHS = ("portrait", "full_body", "scene")
AXES = ("expression", "scene", "shot")
CONTROL = ("outcome", "seed", "parent_seed", "character_id", "graph", "steps", "cfg", "negative", "axis", "lock")
DROPPED = set(CONTROL) | {"prompt", "summary", "text", "label", "description"}


class MetaError(ValueError):
    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


def build_meta(character: dict, scanned_fields: dict | None) -> dict:
    """用已经检查过的表单文字重做一份资料。角色对象里的 fields、提示词都不采用。"""
    if not isinstance(character, dict):
        raise MetaError("角色资料要是对象。")
    meta = {
        "v": 1,
        "tool": TOOL,
        "character_id": _character_id(character.get("character_id")),
        "seed": _seed(character.get("seed"), "seed", required=True),
        "graph": _choice(character.get("graph"), GRAPHS, "图只能是人像、全身或带场景。"),
        "steps": _steps(character.get("steps")),
        "cfg": _cfg(character.get("cfg")),
        "axis": _choice(character.get("axis"), AXES, "变体轴只能是表情、场景或镜头。"),
    }
    parent = _seed(character.get("parent_seed"), "parent_seed", required=False)
    if parent is not None:
        meta["parent_seed"] = parent
    lock = _lock(character.get("lock"))
    if lock:
        meta["lock"] = lock
    negative = _negative(scanned_fields.get("negative") if isinstance(scanned_fields, dict) else None)
    if negative:
        meta["negative"] = negative
    meta["fields"] = _fields(scanned_fields)
    encoded = json.dumps(meta, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(encoded) > META_MAX:
        raise MetaError("角色资料太大。")
    return meta


def embed(png: bytes, meta: dict) -> bytes:
    """换成（或插入）一块 mas.character。原来的 IDAT 原样保留。"""
    if not isinstance(png, (bytes, bytearray)) or not bytes(png).startswith(PNG_SIG):
        raise MetaError("不是 PNG。")
    if not isinstance(meta, dict) or any(key in meta for key in ("prompt", "summary", "text")):
        raise MetaError("角色资料不能带提示词。")
    payload = _chunk(b"iTXt", _itxt_data(meta))
    raw = bytes(png)
    out = bytearray(PNG_SIG)
    offset = 8
    inserted = False
    while offset + 12 <= len(raw):
        length = int.from_bytes(raw[offset:offset + 4], "big")
        ctype = raw[offset + 4:offset + 8]
        end = offset + 12 + length
        if end > len(raw):
            raise MetaError("PNG 不完整。")
        data = raw[offset + 8:offset + 8 + length]
        if ctype == b"iTXt" and _keyword(data) == KEYWORD:
            offset = end
            continue
        if ctype == b"IEND" and not inserted:
            out += payload
            inserted = True
        out += raw[offset:end]
        offset = end
        if ctype == b"IEND":
            break
    if not inserted:
        raise MetaError("PNG 没有结束块。")
    return bytes(out)


def embed_file(path: str, meta: dict) -> None:
    with open(path, "rb") as handle:
        stamped = embed(handle.read(), meta)
    folder = os.path.dirname(path) or "."
    fd, temporary = tempfile.mkstemp(prefix=".char-", suffix=".png", dir=folder)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(stamped)
        os.replace(temporary, path)
    except Exception:
        try:
            os.remove(temporary)
        except OSError:
            pass
        raise


def read(png: bytes) -> dict | None:
    if not isinstance(png, (bytes, bytearray)) or not bytes(png).startswith(PNG_SIG):
        return None
    raw = bytes(png)
    found = None
    offset = 8
    while offset + 12 <= len(raw):
        length = int.from_bytes(raw[offset:offset + 4], "big")
        ctype = raw[offset + 4:offset + 8]
        end = offset + 12 + length
        if end > len(raw):
            break
        data = raw[offset + 8:offset + 8 + length]
        crc = int.from_bytes(raw[end - 4:end], "big")
        if ctype == b"iTXt" and _crc(ctype, data) == crc and _keyword(data) == KEYWORD:
            meta = _parse_itxt(data)
            if meta is not None:
                found = meta
        offset = end
        if ctype == b"IEND":
            break
    return found


def _itxt_data(meta: dict) -> bytes:
    text = json.dumps(meta, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return KEYWORD.encode("latin-1") + b"\x00\x00\x00\x00\x00" + text


def _chunk(ctype: bytes, data: bytes) -> bytes:
    return len(data).to_bytes(4, "big") + ctype + data + _crc(ctype, data).to_bytes(4, "big")


def _crc(ctype: bytes, data: bytes) -> int:
    return zlib.crc32(ctype + data) & 0xFFFFFFFF


def _keyword(data: bytes) -> str:
    end = data.find(b"\x00")
    if end <= 0:
        return ""
    try:
        return data[:end].decode("latin-1")
    except UnicodeError:
        return ""


def _parse_itxt(data: bytes) -> dict | None:
    end = data.find(b"\x00")
    if end <= 0 or _keyword(data) != KEYWORD:
        return None
    cursor = end + 1
    if cursor + 2 > len(data) or data[cursor] != 0 or data[cursor + 1] != 0:
        return None
    cursor += 2
    for _part in (0, 1):
        nxt = data.find(b"\x00", cursor)
        if nxt < 0:
            return None
        cursor = nxt + 1
    try:
        meta = json.loads(data[cursor:].decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError):
        return None
    if not isinstance(meta, dict):
        return None
    if any(key in meta for key in ("prompt", "summary", "text")):
        return None
    if meta.get("v") != 1 or meta.get("tool") != TOOL:
        return None
    if not isinstance(meta.get("character_id"), str) or not CHARACTER_ID.match(meta["character_id"]):
        return None
    seed = meta.get("seed")
    if isinstance(seed, bool) or not isinstance(seed, int) or not 0 <= seed <= SEED_MAX:
        return None
    fields = meta.get("fields")
    if not isinstance(fields, dict):
        return None
    return meta


def _fields(values) -> dict:
    out = {}
    if not isinstance(values, dict):
        return out
    for name, value in values.items():
        if not isinstance(name, str) or name in DROPPED or not KEY.match(name):
            continue
        if not isinstance(value, str):
            continue
        text = value.strip()
        if not text:
            continue
        if len(text) > 2000:
            raise MetaError(f"{name} 太长了。")
        out[name] = text
        if len(out) > 64:
            raise MetaError("角色字段太多了。")
    return out


def _character_id(value) -> str:
    if not isinstance(value, str) or not CHARACTER_ID.match(value):
        raise MetaError("角色编号无效。")
    return value


def _seed(value, field: str, required: bool) -> int | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise MetaError("种子要是非负整数。")
        return None
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise MetaError("种子要是非负整数。")
    text = str(value).strip()
    if not text.isdigit():
        raise MetaError("种子要是非负整数。")
    number = int(text)
    if number > SEED_MAX:
        raise MetaError("种子太大了。")
    return number


def _choice(value, allowed: tuple, message: str) -> str:
    if not isinstance(value, str) or value not in allowed:
        raise MetaError(message)
    return value


def _steps(value) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, str)) or not str(value).strip().isdigit():
        raise MetaError("步数要是 1 到 40 的整数。")
    number = int(str(value).strip())
    if not 1 <= number <= 40:
        raise MetaError("步数要是 1 到 40 的整数。")
    return number


def _cfg(value) -> float:
    if isinstance(value, bool) or value is None:
        raise MetaError("CFG 要是 0 到 20 的数，最多两位小数。")
    if isinstance(value, float):
        text = f"{value:.2f}".rstrip("0").rstrip(".")
    elif isinstance(value, (int, str)):
        text = str(value).strip()
    else:
        raise MetaError("CFG 要是 0 到 20 的数，最多两位小数。")
    if not CFG.match(text):
        raise MetaError("CFG 要是 0 到 20 的数，最多两位小数。")
    number = float(text)
    if number > 20:
        raise MetaError("CFG 要是 0 到 20 的数，最多两位小数。")
    return number


def _lock(value) -> str:
    if value is None or (isinstance(value, str) and not value.strip()):
        return ""
    if value != "appearance":
        raise MetaError("锁定只能锁外貌。")
    return "appearance"


def _negative(value) -> str:
    if value is None or (isinstance(value, str) and not value.strip()):
        return ""
    if not isinstance(value, str):
        raise MetaError("负面条件要是文字。")
    text = value.strip()
    if len(text) > 400:
        raise MetaError("负面条件最多 400 字。")
    return text
