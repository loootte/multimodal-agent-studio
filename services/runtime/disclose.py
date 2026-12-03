"""15.C 文字可控披露：本机脱敏、摘要、全文。不调用本地小模型。

可逆映射只留在本次运行的内存里，不进工具结果、遥测和审计。
"""

from __future__ import annotations

import re

MODES = ("redacted", "summary", "full")
PURPOSES = ("summarize", "extract", "validate", "answer")
PREVIEW_CHARS = 80
TOOL = "disclose_local_text"
ACK_FULL = "disclose_full"

_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_ID = re.compile(
    r"(?<!\d)[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?!\d)"
)
_MOBILE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_PLUS_PHONE = re.compile(r"\+\d{1,3}[-.\s]?(?:\d[-.\s]?){6,14}\d")
_CARD = re.compile(r"(?<!\d)\d{13,19}(?!\d)")

# 先邮箱和身份证，再带国家码的电话、大陆手机、长数字串，避免互相吞掉。
_KINDS = (
    ("email", _EMAIL),
    ("id", _ID),
    ("phone", _PLUS_PHONE),
    ("phone", _MOBILE),
    ("id", _CARD),
)


def redact(text: str) -> tuple[str, dict[str, str]]:
    """用占位符替换邮箱、电话、证件号和长数字串。返回（脱敏文本, 占位符→原文）。"""
    if not isinstance(text, str) or not text:
        return text or "", {}
    taken = [False] * len(text)
    spans: list[tuple[int, int, str, str]] = []
    for kind, pattern in _KINDS:
        for match in pattern.finditer(text):
            start, end = match.span()
            if any(taken[start:end]):
                continue
            for index in range(start, end):
                taken[index] = True
            spans.append((start, end, kind, match.group(0)))
    spans.sort(key=lambda item: item[0])
    aliases: dict[str, str] = {}
    counts: dict[str, int] = {}
    pieces: list[str] = []
    cursor = 0
    for start, end, kind, original in spans:
        pieces.append(text[cursor:start])
        counts[kind] = counts.get(kind, 0) + 1
        token = f"[{kind}_{counts[kind]}]"
        aliases[token] = original
        pieces.append(token)
        cursor = end
    pieces.append(text[cursor:])
    return "".join(pieces), aliases


def summarize(text: str) -> tuple[dict, dict[str, str]]:
    """字数、是否含 PII、标签、约 80 字脱敏预览。没有全文。"""
    redacted, aliases = redact(text)
    kinds = sorted({token[1:].split("_", 1)[0] for token in aliases})
    return {
        "char_count": len(text or ""),
        "preview": (redacted or "")[:PREVIEW_CHARS],
        "has_pii": bool(aliases),
        "tags": kinds,
        "alias_count": len(aliases),
    }, aliases


def apply(text: str, mode: str) -> tuple[object, dict[str, str]]:
    """按模式处理正文。full 不改写；未知模式当作 redacted。"""
    mode = mode if mode in MODES else "redacted"
    if mode == "full":
        return text or "", {}
    if mode == "summary":
        return summarize(text)
    return redact(text)


def reverse(text: str, aliases: dict | None) -> str:
    """把占位符映射回原文（只给本机展示，不发供应商）。"""
    if not isinstance(text, str) or not aliases:
        return text or ""
    out = text
    for token in sorted(aliases, key=len, reverse=True):
        original = aliases.get(token)
        if token and isinstance(original, str):
            out = out.replace(token, original)
    return out


def public_result(*, handle: str, mode: str, purpose: str, payload, aliases: dict | None) -> dict:
    """给模型的工具结果：有脱敏或摘要，没有可逆映射。"""
    mode = mode if mode in MODES else "redacted"
    purpose = purpose if purpose in PURPOSES else "answer"
    aliases = aliases or {}
    out = {
        "ok": True,
        "tool": TOOL,
        "content_handle": handle,
        "mode": mode,
        "purpose": purpose,
        "alias_count": len(aliases),
    }
    if mode == "summary" and isinstance(payload, dict):
        out.update(payload)
        return out
    body = payload if isinstance(payload, str) else ""
    out["text"] = body
    out["char_count"] = len(body)
    out["has_pii"] = bool(aliases)
    out["tags"] = sorted({token[1:].split("_", 1)[0] for token in aliases})
    return out


def allowed_texts(result: dict) -> list[str]:
    """确认后可以从出口索引里拿掉的文本（恰好是这次交给模型的那几段）。"""
    found = []
    for key in ("text", "preview"):
        value = result.get(key)
        if isinstance(value, str) and value:
            found.append(value)
    return found
