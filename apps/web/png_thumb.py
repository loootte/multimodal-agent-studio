"""把一张 PNG 收成关键帧列表用的小图。

职责：只在内存里解码、缩小、再编码。不读环境变量，不写盘，不联网。
参数：无。调用方传入 PNG 字节。
返回值：无。
副作用：无。
"""

from __future__ import annotations

import struct
import zlib

# 最长边。库侧示例是 160×200 这一档。文件仍要再压进 THUMB_MAX_BYTES，装不下就继续缩小。
THUMB_EDGE = 160
# 单张小图文件上限。200 帧 base64 之后仍低于 library 响应的 12 MiB，也不会当成全图。
THUMB_MAX_BYTES = 32 * 1024
_MAX_EDGE_PX = 8192
_MAX_PIXELS = 4_000_000
_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def thumbnail_png(data: bytes) -> tuple[bytes, int, int] | None:
    """收成小 PNG。

    职责：最长边不超过 ``THUMB_EDGE``，文件不超过 ``THUMB_MAX_BYTES``。
    已经够小就原样返回，这样内容寻址时可以和全图共用同一个 blob。
    参数：``data`` 是整张 PNG。
    返回值：``(png 字节, 宽, 高)``。认不出、隔行扫描、或缩不进上限时为 None。
    副作用：无。
    """
    decoded = decode_rgb(data)
    if decoded is None:
        return None
    rgb, width, height = decoded
    if max(width, height) <= THUMB_EDGE and len(data) <= THUMB_MAX_BYTES:
        return data, width, height
    for edge in (THUMB_EDGE, 128, 96, 64, 48, 32, 16):
        tw, th = _fit(width, height, edge)
        packed = rgb if (tw, th) == (width, height) else _resize(rgb, width, height, tw, th)
        encoded = _encode_rgb(packed, tw, th)
        if len(encoded) <= THUMB_MAX_BYTES:
            return encoded, tw, th
    tiny = _resize(rgb, width, height, 1, 1)
    encoded = _encode_rgb(tiny, 1, 1)
    if len(encoded) <= THUMB_MAX_BYTES:
        return encoded, 1, 1
    return None


def decode_rgb(data: bytes) -> tuple[bytes, int, int] | None:
    """把 8 位 PNG 解成紧密的 RGB 字节。

    职责：支持灰度、真彩、灰度和真彩带透明。透明叠在白底上。
    不支持隔行扫描、16 位和索引色。
    参数：``data`` 是整张 PNG。
    返回值：``(rgb, 宽, 高)``，失败为 None。
    副作用：无。
    """
    if not isinstance(data, bytes) or not data.startswith(_SIGNATURE):
        return None
    ihdr = None
    idat = bytearray()
    pos = 8
    saw_end = False
    while pos + 12 <= len(data):
        length = struct.unpack(">I", data[pos:pos + 4])[0]
        if length < 0 or pos + 12 + length > len(data):
            return None
        tag = data[pos + 4:pos + 8]
        chunk = data[pos + 8:pos + 8 + length]
        crc = struct.unpack(">I", data[pos + 8 + length:pos + 12 + length])[0]
        if (zlib.crc32(tag + chunk) & 0xFFFFFFFF) != crc:
            return None
        pos += 12 + length
        if tag == b"IHDR":
            if ihdr is not None or len(chunk) != 13:
                return None
            ihdr = chunk
        elif tag == b"IDAT":
            idat.extend(chunk)
        elif tag == b"IEND":
            saw_end = True
            break
    if ihdr is None or not saw_end or not idat:
        return None
    width, height, depth, color, compression, filt, interlace = struct.unpack(">IIBBBBB", ihdr)
    if compression != 0 or filt != 0 or interlace != 0 or depth != 8:
        return None
    if color not in (0, 2, 4, 6):
        return None
    if (
        not isinstance(width, int)
        or not isinstance(height, int)
        or width < 1
        or height < 1
        or width > _MAX_EDGE_PX
        or height > _MAX_EDGE_PX
        or width * height > _MAX_PIXELS
    ):
        return None
    channels = {0: 1, 2: 3, 4: 2, 6: 4}[color]
    stride = width * channels
    try:
        raw = zlib.decompress(bytes(idat))
    except zlib.error:
        return None
    rows = _unfilter(raw, height, stride, channels)
    if rows is None:
        return None
    rgb = _to_rgb(rows, width, height, color)
    if rgb is None or len(rgb) != width * height * 3:
        return None
    return rgb, width, height


def _unfilter(raw: bytes, height: int, stride: int, bpp: int) -> bytes | None:
    """去掉每行的过滤器。

    职责：只接受 None / Sub / Up / Average / Paeth。
    参数：``raw`` 是解压后的扫描线；``stride`` 不含过滤器字节；``bpp`` 是每像素字节数。
    返回值：紧密像素。长度不对时为 None。
    副作用：无。
    """
    row_bytes = stride + 1
    if len(raw) != height * row_bytes:
        return None
    out = bytearray(height * stride)
    prev = bytearray(stride)
    for y in range(height):
        start = y * row_bytes
        kind = raw[start]
        scan = raw[start + 1:start + row_bytes]
        cur = bytearray(stride)
        if kind == 0:
            cur[:] = scan
        elif kind == 1:
            for x in range(stride):
                left = cur[x - bpp] if x >= bpp else 0
                cur[x] = (scan[x] + left) & 255
        elif kind == 2:
            for x in range(stride):
                cur[x] = (scan[x] + prev[x]) & 255
        elif kind == 3:
            for x in range(stride):
                left = cur[x - bpp] if x >= bpp else 0
                cur[x] = (scan[x] + ((left + prev[x]) // 2)) & 255
        elif kind == 4:
            for x in range(stride):
                left = cur[x - bpp] if x >= bpp else 0
                up = prev[x]
                ul = prev[x - bpp] if x >= bpp else 0
                cur[x] = (scan[x] + _paeth(left, up, ul)) & 255
        else:
            return None
        out[y * stride:(y + 1) * stride] = cur
        prev = cur
    return bytes(out)


def _paeth(left: int, up: int, upper_left: int) -> int:
    """PNG Paeth 预测。

    职责：按规范选左、上、左上里最近的一个。
    参数：三个相邻字节。
    返回值：0 到 255。
    副作用：无。
    """
    estimate = left + up - upper_left
    dl = abs(estimate - left)
    du = abs(estimate - up)
    dul = abs(estimate - upper_left)
    if dl <= du and dl <= dul:
        return left
    if du <= dul:
        return up
    return upper_left


def _to_rgb(rows: bytes, width: int, height: int, color: int) -> bytes | None:
    """统一成 RGB。透明像素叠在白底上。

    职责：列表小图不保留透明通道，文件更小。
    参数：``rows`` 是已去掉过滤器的像素；``color`` 是 IHDR 颜色类型。
    返回值：长度为宽乘高乘 3 的字节。长度不对时为 None。
    副作用：无。
    """
    count = width * height
    if color == 2:
        if len(rows) != count * 3:
            return None
        return rows
    out = bytearray(count * 3)
    if color == 0:
        if len(rows) != count:
            return None
        for index, gray in enumerate(rows):
            out[index * 3:index * 3 + 3] = bytes((gray, gray, gray))
        return bytes(out)
    if color == 4:
        if len(rows) != count * 2:
            return None
        for index in range(count):
            gray = rows[index * 2]
            alpha = rows[index * 2 + 1]
            value = _over_white(gray, alpha)
            out[index * 3:index * 3 + 3] = bytes((value, value, value))
        return bytes(out)
    if len(rows) != count * 4:
        return None
    for index in range(count):
        red, green, blue, alpha = rows[index * 4:index * 4 + 4]
        base = index * 3
        out[base] = _over_white(red, alpha)
        out[base + 1] = _over_white(green, alpha)
        out[base + 2] = _over_white(blue, alpha)
    return bytes(out)


def _over_white(channel: int, alpha: int) -> int:
    """一个通道叠在白底上。

    职责：避免透明像素变成黑色。
    参数：``channel`` 和 ``alpha`` 都是 0 到 255。
    返回值：0 到 255。
    副作用：无。
    """
    return (channel * alpha + 255 * (255 - alpha) + 127) // 255


def _fit(width: int, height: int, edge: int) -> tuple[int, int]:
    """把最长边收到 ``edge``，另一边按比例四舍五入，至少 1。

    职责：不放大。
    参数：原宽高和目标最长边。
    返回值：目标宽高。
    副作用：无。
    """
    longest = max(width, height)
    if longest <= edge:
        return width, height
    if width >= height:
        tw = edge
        th = max(1, int(round(height * edge / width)))
    else:
        th = edge
        tw = max(1, int(round(width * edge / height)))
    return tw, th


def _resize(rgb: bytes, sw: int, sh: int, tw: int, th: int) -> bytes:
    """按块平均缩小。

    职责：每个目标像素取它盖住的源像素平均值。
    参数：紧密 RGB 和源、目标尺寸。
    返回值：目标 RGB。
    副作用：无。
    """
    if tw == sw and th == sh:
        return rgb
    out = bytearray(tw * th * 3)
    for y in range(th):
        y0 = (y * sh) // th
        y1 = max(y0 + 1, ((y + 1) * sh) // th)
        for x in range(tw):
            x0 = (x * sw) // tw
            x1 = max(x0 + 1, ((x + 1) * sw) // tw)
            total = [0, 0, 0]
            count = 0
            for sy in range(y0, y1):
                row = sy * sw * 3
                for sx in range(x0, x1):
                    index = row + sx * 3
                    total[0] += rgb[index]
                    total[1] += rgb[index + 1]
                    total[2] += rgb[index + 2]
                    count += 1
            base = (y * tw + x) * 3
            out[base] = total[0] // count
            out[base + 1] = total[1] // count
            out[base + 2] = total[2] // count
    return bytes(out)


def _encode_rgb(rgb: bytes, width: int, height: int) -> bytes:
    """编码成无过滤的 8 位 RGB PNG。

    职责：一个 IDAT。给内容寻址用，不写文本块。
    参数：紧密 RGB 和尺寸。
    返回值：PNG 字节。
    副作用：无。
    """

    def chunk(tag: bytes, payload: bytes) -> bytes:
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF)

    raw = bytearray()
    stride = width * 3
    for y in range(height):
        raw.append(0)
        raw.extend(rgb[y * stride:(y + 1) * stride])
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return _SIGNATURE + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(bytes(raw), 9)) + chunk(b"IEND", b"")
