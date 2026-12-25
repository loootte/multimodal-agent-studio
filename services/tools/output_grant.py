"""用户选定目录和 Director 包文件的宿主授权。

职责：文件夹和包文件由宿主收下路径，记成按目录（或按文件）的授权记录。沙箱只看见句柄。写入前要确认，并记审计。
参数：无。本模块没有进程入口。
返回值：无。
副作用：授权记录写在宿主数据目录。成片写到用户选定的目录。
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import uuid

from services.tools.video_host import VideoError, ink, known_rating

_GRANT_SCHEMA = "mas.host_grant/1"
_HANDLE_DIR = "od_"
_HANDLE_PACK = "pk_"
_HANDLE_GRAPH = "ag_"
_lock = threading.Lock()
_by_root: dict[str, "HostGrants"] = {}

# 审计只留这些字段。不记路径、文案和像素。
_AUDIT_FIELDS = ("kind", "op", "caller", "provider", "rating", "ok", "error_code", "handle_kind", "bytes")
_audit_log: list[dict] = []


def audit(kind: str, **fields) -> None:
    """记一条宿主审计。

    职责：路径、文案正文和像素都不进记录。
    参数：``kind`` 是事件名；其余只保留白名单字段。
    返回值：无。
    副作用：追加内存记录，并在遥测已配置时写一条。
    """
    entry = {"kind": kind}
    for key in _AUDIT_FIELDS:
        if key == "kind":
            continue
        value = fields.get(key)
        if isinstance(value, str) and value:
            entry[key] = value[:80]
        elif isinstance(value, bool):
            entry[key] = value
        elif isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            entry[key] = value
    _audit_log.append(entry)
    if len(_audit_log) > 200:
        del _audit_log[:-200]
    try:
        from services import telemetry

        telemetry.record(kind, trace_id=telemetry.current() or "host-video", **{
            key: value for key, value in entry.items() if key != "kind"
        })
    except Exception:
        return


def audit_log() -> list[dict]:
    """最近的宿主审计。

    职责：给检查看。调用方不应把这份列表交给沙箱。
    参数：无。
    返回值：记录的副本。
    副作用：无。
    """
    return [dict(item) for item in _audit_log]


def clear_audit() -> None:
    """清空内存里的审计。

    职责：检查开始时用。
    参数：无。
    返回值：无。
    副作用：清空进程内列表。不删磁盘上的遥测文件。
    """
    _audit_log.clear()


def confirmed(confirm, kind: str) -> bool:
    """这次宿主写入有没有得到确认。

    职责：``True`` 表示调用方已经确认。可调用对象返回 True 也算。其它都算没确认。
    参数：``confirm`` 是确认标记；``kind`` 会传给回调。
    返回值：可以继续时为 True。
    副作用：可能调用回调。
    """
    if confirm is True:
        return True
    if callable(confirm):
        try:
            return confirm(kind) is True
        except Exception:
            return False
    return False


def sandbox_params(payload) -> dict:
    """交给沙箱之前拿掉路径。

    职责：句柄可以留。路径、目录、包文件位置、像素和 data URL 都不留。
    参数：``payload`` 是准备交给沙箱或面板的对象。
    返回值：新的对象。
    副作用：无。
    """
    if not isinstance(payload, dict):
        return {}
    blocked = {
        "path", "output_dir", "directory", "pack_path", "filename", "blob",
        "data_url", "bytes", "png", "video_bytes",
    }
    out = {}
    for key, value in payload.items():
        if key in blocked:
            continue
        if isinstance(value, str) and _looks_like_path(value):
            continue
        out[key] = value
    return out


def _looks_like_path(value: str) -> bool:
    """这段文字像不像本机路径。

    职责：绝对路径和带分隔符的相对路径都不进沙箱参数。
    参数：``value`` 是字符串。
    返回值：像路径时为 True。
    副作用：无。
    """
    if value.startswith(("/", "\\")) or (len(value) >= 3 and value[1] == ":" and value[2] in "\\/"):
        return True
    if "/" in value or "\\" in value:
        return True
    return False


def _handle(prefix: str) -> str:
    """造一个句柄。

    职责：前缀加 32 位小写 hex。不含路径。
    参数：``prefix`` 是 ``od_`` 或 ``pk_``。
    返回值：句柄。
    副作用：无。
    """
    return prefix + uuid.uuid4().hex


def _safe_name(rating: str) -> str:
    """成片文件名。

    职责：名字由宿主决定。adult 加 ``adult_`` 前缀。不接受调用方传来的路径。
    参数：``rating`` 已按墨水原则合并。
    返回值：文件名。
    副作用：无。
    """
    if rating == "adult":
        return "adult_clip.mp4"
    return "clip.mp4"


class HostGrants:
    """按目录、按包文件的授权记录。

    职责：路径只留在这份记录里。对外只给句柄。
    参数：``root`` 是授权记录文件所在目录。
    返回值：无。
    副作用：可能读写 ``grants.json``。
    """

    def __init__(self, root: str):
        self.root = os.path.realpath(root)
        os.makedirs(self.root, exist_ok=True)
        self.path = os.path.join(self.root, "grants.json")
        self._dirs: dict[str, str] = {}
        self._packs: dict[str, str] = {}
        self._staged: dict[str, bytes] = {}
        self._load()

    def _load(self) -> None:
        """读授权记录。

        职责：文件不在或坏了就从空记录开始，不扫盘猜测。
        参数：无。
        返回值：无。
        副作用：填内存表。
        """
        if not os.path.isfile(self.path):
            return
        try:
            with open(self.path, encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            return
        if not isinstance(data, dict) or data.get("schema") != _GRANT_SCHEMA:
            return
        for item in data.get("directories") or []:
            if isinstance(item, dict) and isinstance(item.get("handle"), str) and isinstance(item.get("path"), str):
                self._dirs[item["handle"]] = item["path"]
        for item in data.get("packs") or []:
            if isinstance(item, dict) and isinstance(item.get("handle"), str) and isinstance(item.get("path"), str):
                self._packs[item["handle"]] = item["path"]

    def _save(self) -> None:
        """原子替换授权记录。

        职责：只写句柄和宿主自己的路径。
        参数：无。
        返回值：无。
        副作用：替换 ``grants.json``。
        """
        payload = {
            "schema": _GRANT_SCHEMA,
            "directories": [{"handle": key, "path": value} for key, value in self._dirs.items()],
            "packs": [{"handle": key, "path": value} for key, value in self._packs.items()],
        }
        temporary = self.path + ".tmp"
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, self.path)

    def grant_directory(self, path: str) -> str:
        """记下用户选定的输出目录。

        职责：目录必须已经存在。同一真实路径复用原来的句柄。不列出父目录。
        参数：``path`` 是宿主拿到的目录。
        返回值：``od_`` 句柄。
        副作用：更新授权记录。
        """
        if not isinstance(path, str) or not path:
            raise VideoError("output_dir_not_granted", "还没有选定输出目录。")
        real = os.path.realpath(path)
        if not os.path.isdir(real):
            raise VideoError("output_dir_not_granted", "选定的输出目录不存在。")
        for handle, saved in self._dirs.items():
            if os.path.realpath(saved) == real:
                return handle
        handle = _handle(_HANDLE_DIR)
        self._dirs[handle] = real
        self._save()
        audit("output.grant", op="grant_directory", ok=True, handle_kind="directory")
        return handle

    def grant_pack_file(self, path: str) -> str:
        """记下用户选定的 Director 包文件。

        职责：只核对这一个文件存在，不扫盘找包，也不把文件拷进仓库。
        参数：``path`` 是宿主拿到的文件。
        返回值：``pk_`` 句柄。
        副作用：更新授权记录。
        """
        if not isinstance(path, str) or not path:
            raise VideoError("pack_not_director", "还没有选定参考包。")
        real = os.path.realpath(path)
        if not os.path.isfile(real):
            raise VideoError("pack_not_director", "选定的参考包不存在。")
        for handle, saved in self._packs.items():
            if os.path.realpath(saved) == real:
                return handle
        handle = _handle(_HANDLE_PACK)
        self._packs[handle] = real
        self._save()
        audit("output.grant", op="grant_pack_file", ok=True, handle_kind="pack")
        return handle

    def grant_api_graph(self, path: str) -> str:
        """记下用户选定的 Comfy API 图。

        职责：只核对这一个文件存在。句柄是 ``ag_``。不把旧的 ``pk_`` 参考包句柄当成 API 图。
        参数：``path`` 是宿主拿到的文件。
        返回值：``ag_`` 句柄。
        副作用：更新授权记录。
        """
        if not isinstance(path, str) or not path:
            raise VideoError("pack_not_director", "还没有选择 API 图。")
        real = os.path.realpath(path)
        if not os.path.isfile(real):
            raise VideoError("pack_not_director", "选定的 API 图不存在。")
        for handle, saved in self._packs.items():
            if handle.startswith(_HANDLE_GRAPH) and os.path.realpath(saved) == real:
                return handle
        handle = _handle(_HANDLE_GRAPH)
        self._packs[handle] = real
        self._save()
        audit("output.grant", op="grant_api_graph", ok=True, handle_kind="graph")
        return handle

    def label_for(self, handle) -> str | None:
        """给面板看的授权显示名。

        职责：只返回文件夹名或文件名。没有分隔符，也不返回完整路径。
        参数：``handle`` 是 ``od_`` 或 ``ag_`` 句柄。
        返回值：显示名。句柄不存在时为 None。
        副作用：无。
        """
        if not isinstance(handle, str):
            return None
        path = self._dirs.get(handle) if handle.startswith("od_") else self._packs.get(handle)
        if not isinstance(path, str) or not path:
            return None
        name = os.path.basename(path.rstrip("/\\"))
        if not name or name in (".", "..") or "/" in name or "\\" in name or ".." in name:
            return None
        return name[:80]

    def directory(self, handle: str) -> str:
        """宿主自己解析输出目录。

        职责：沙箱不能调用。句柄对不上就是没授权。
        参数：``handle`` 是 ``od_`` 句柄。
        返回值：真实路径。
        副作用：无。
        """
        path = self._dirs.get(handle)
        if not path or not os.path.isdir(path):
            raise VideoError("output_dir_not_granted", "这个输出目录没有授权。")
        return path

    def read_pack(self, handle: str) -> dict:
        """宿主读取已授权的参考包。

        职责：只读这一个文件。读出来的对象不带路径。
        参数：``handle`` 是 ``pk_`` 句柄。
        返回值：JSON 对象。
        副作用：读文件。
        """
        if not isinstance(handle, str) or not handle.startswith(_HANDLE_PACK):
            raise VideoError("pack_not_director", "这个参考包没有授权。")
        path = self._packs.get(handle)
        if not path or not os.path.isfile(path):
            raise VideoError("pack_not_director", "这个参考包没有授权。")
        try:
            with open(path, encoding="utf-8") as handle_io:
                data = json.load(handle_io)
        except (OSError, ValueError) as exc:
            raise VideoError("pack_not_director", "参考包读不出来。") from exc
        if not isinstance(data, dict):
            raise VideoError("pack_not_director", "参考包不是 JSON 对象。")
        return data

    def read_graph(self, handle: str) -> dict:
        """宿主读取已授权的 Comfy API 图。

        职责：只接受 ``ag_`` 句柄。``pk_`` 参考包句柄不能拿来当 API 图。
        参数：``handle`` 是 ``ag_`` 句柄。
        返回值：JSON 对象。
        副作用：读文件。
        """
        if not isinstance(handle, str) or not handle.startswith(_HANDLE_GRAPH):
            raise VideoError("pack_not_director", "还没有 Comfy API 图授权。")
        path = self._packs.get(handle)
        if not path or not os.path.isfile(path):
            raise VideoError("pack_not_director", "这个 API 图没有授权。")
        try:
            with open(path, encoding="utf-8") as handle_io:
                data = json.load(handle_io)
        except (OSError, ValueError) as exc:
            raise VideoError("pack_not_director", "API 图读不出来。") from exc
        if not isinstance(data, dict):
            raise VideoError("pack_not_director", "API 图不是 JSON 对象。")
        return data

    def stage(self, handle: str, payload: bytes) -> None:
        """宿主暂存已经生成的成片字节。

        职责：沙箱不能调用，也不能通过协议传入字节。
        参数：``handle`` 是输出目录句柄；``payload`` 是成片字节。
        返回值：无。
        副作用：字节留在宿主内存。
        """
        if handle not in self._dirs:
            raise VideoError("output_dir_not_granted", "这个输出目录没有授权。")
        if not isinstance(payload, (bytes, bytearray)) or not payload:
            raise VideoError("request_invalid", "还没有可以写入的成片。")
        self._staged[handle] = bytes(payload)

    def write_video(self, handle: str, *, confirm, ratings=()) -> dict:
        """把成片写入已授权的目录。

        职责：没有授权或没有确认就不写。文件名和分级走墨水原则。返回值里没有路径。
        参数：``handle`` 是目录句柄；``confirm`` 是确认；``ratings`` 是要合并的分级。
        返回值：``{"ok", "rating", "name", "sha256"}``。
        副作用：确认通过后在该目录写一个文件，并记审计。
        """
        try:
            directory = self.directory(handle)
        except VideoError:
            audit("output.write", op="write_video_output", ok=False, error_code="output_dir_not_granted")
            raise
        payload = self._staged.get(handle)
        if not payload:
            audit("output.write", op="write_video_output", ok=False, error_code="request_invalid")
            raise VideoError("request_invalid", "还没有可以写入的成片。")
        if not confirmed(confirm, "write_video_output"):
            audit("output.write", op="write_video_output", ok=False, error_code="confirm_required")
            raise VideoError("confirm_required", "写入输出目录需要确认。")
        rating = ink(*ratings)
        if known_rating(rating) is None:
            rating = "general"
        name = _safe_name(rating)
        target = os.path.join(directory, name)
        real_dir = os.path.realpath(directory)
        real_target = os.path.realpath(target)
        if os.path.dirname(real_target) != real_dir:
            audit("output.write", op="write_video_output", ok=False, error_code="output_dir_not_granted")
            raise VideoError("output_dir_not_granted", "这个输出目录没有授权。")
        temporary = target + ".part"
        with open(temporary, "wb") as handle_io:
            handle_io.write(payload)
            handle_io.flush()
            os.fsync(handle_io.fileno())
        os.replace(temporary, target)
        digest = hashlib.sha256(payload).hexdigest()
        audit("output.write", op="write_video_output", ok=True, rating=rating, handle_kind="directory")
        return {"ok": True, "rating": rating, "name": name, "sha256": digest}


def grants(root: str | None = None) -> HostGrants:
    """进程内的授权记录。

    职责：同一目录复用同一份记录，暂存的成片才不会丢。检查可以传入自己的目录。
    参数：``root`` 可选。没传时用数据目录下的 ``host_grants``。
    返回值：``HostGrants``。
    副作用：可能创建目录。
    """
    if not root:
        base = os.environ.get("MAS_DATA_DIR")
        if not base:
            from services.tools import sandbox

            base = sandbox.DATA_DIR or os.path.join(
                os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")), "data")
        root = os.path.join(base, "host_grants")
    key = os.path.realpath(root)
    with _lock:
        found = _by_root.get(key)
        if found is None:
            found = HostGrants(key)
            _by_root[key] = found
        return found
