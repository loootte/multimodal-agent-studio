"""用户选定的 DaSiWa MiniMaxH3 Director 参考包。

职责：只认出已经写明的身份（标记、schema_version、model_mode）。字段还没核对时，不替换包内字段，不补 nodes/links，不把包提交给 Comfy ``/prompt``。
参数：无。本模块没有进程入口。
返回值：无。
副作用：跑包时只占用宿主的共用队列，不打开网络连接。
"""

from __future__ import annotations

import json

from services.tools.comfy_queue import shared_queue
from services.tools.video_host import VideoError

# 身份。这三项是已记下的标记，不是注入字段。
MARKER = "dasiwa_minimax_h3_reference_pack"
SCHEMA_VERSION = 1
MODEL_MODE = "REF2VA"

# 已核对、允许替换的 Save/Load 参考包字段。必须保持为空。
# 它不是提交开关。API 图的写入在 director_inject，参考图文件落点未验证时入队仍失败关闭。
VERIFIED_INJECT_FIELDS: tuple[str, ...] = ()


def is_director_pack(pack) -> bool:
    """这份 JSON 是不是 Director 参考包。

    职责：顶层标记 ``dasiwa_minimax_h3_reference_pack`` 的值必须是 true，``schema_version`` 是整数 1，
    ``model_mode`` 是 ``REF2VA``。有 ``nodes`` 或 ``links``（包括空数组）就不是。
    参数：``pack`` 是 JSON 值。
    返回值：对得上时为 True。
    副作用：不修改 ``pack``。
    """
    if not isinstance(pack, dict):
        return False
    if pack.get(MARKER) is not True:
        return False
    version = pack.get("schema_version")
    if version != SCHEMA_VERSION or isinstance(version, bool):
        return False
    if pack.get("model_mode") != MODEL_MODE:
        return False
    if "nodes" in pack or "links" in pack:
        return False
    return True


def reject_inject(pack, fields=None) -> None:
    """拒绝尚未核对的注入。

    职责：不是 Director 包时用 ``pack_not_director``。身份相符时字段仍未核对，用 ``inject_field_unknown``。
    不改包，不补 nodes/links。
    参数：``pack`` 是包对象；``fields`` 是调用方想替换的字段。可以缺省。
    返回值：无。不合格时抛 ``VideoError``。
    副作用：无。
    """
    if not is_director_pack(pack):
        raise VideoError("pack_not_director", "这不是 DaSiWa MiniMaxH3 Director 参考包。")
    if fields is not None and not isinstance(fields, dict):
        raise VideoError("request_invalid", "注入字段必须是对象。")
    # VERIFIED_INJECT_FIELDS 仍是空的，没有可以写入的字段名。
    raise VideoError("inject_field_unknown", "768P、时长、参考图和提示词的包内字段尚未验证，拒绝写入。")


def run_pack(pack, fields=None, *, wait_for=(), queue=None):
    """在共用队列里尝试跑包。

    职责：先等声明的出图任务结束，再核对身份和注入字段。跑法还没核对，所以不会提交到 Comfy。
    参数：``pack`` 是包对象；``fields`` 是想替换的字段；``wait_for`` 是出图任务编号；``queue`` 缺省用进程内那一条。
    返回值：无。当前一定会抛 ``VideoError``。
    副作用：占用宿主队列的一个视频名额。不打开网络，不修改 ``pack``。
    """
    target = queue if queue is not None else shared_queue
    snapshot = json.dumps(pack, ensure_ascii=False, sort_keys=True) if isinstance(pack, dict) else None

    def job():
        reject_inject(pack, fields if fields is not None else {})
        if snapshot is not None and json.dumps(pack, ensure_ascii=False, sort_keys=True) != snapshot:
            raise VideoError("inject_field_unknown", "参考包被改动了，已停止。")

    return target.run("video", job, wait_for=wait_for)
