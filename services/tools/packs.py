"""工具包（tool pack）：每个工具一份清单 tool.json，运行时只从清单注册工具。

目录：
- toolpacks/builtin/<name>/tool.json   内置工具，随仓库发布。
- toolpacks/backends/<name>.json       共享后端（例如 ComfyUI），工具在 requires.backends 里引用。
- toolpacks/installed/<name>/          用户安装的工具包（.gitignore 忽略；可用 MAS_TOOLPACKS_DIR 改位置，测试用）。
  安装 = 把包目录原样复制进来（加一份授权记录 .granted.json），不改仓库里任何受版本控制的文件。

entry.kind（#86）：
- host    内置工具，宿主代码执行（名单 HOST_TOOLS）。
- python  call(arguments, config)；代码一律是工具目录里的 .py。内置的（名单 BUILTIN_PYTHON）固定为
          toolpacks/builtin/<name>/tool.py，在宿主进程里跑；第三方在沙箱子进程里跑。
- module  表单工具：代码是工具目录里的 .py（契约见 docs/tool-code-contract.md：catalog / preview / run），
          内置的在宿主进程里跑（受信任），第三方的在沙箱子进程里跑。content.rating=adult 的工具不管代码写了什么，
          宿主的 content_guard 都会在调用前后强制检查。
- mcp     外部 MCP server（14.A #78，ADR 0011）：只给第三方包。transport=stdio 时默认是工具目录里的 .py，
          在 12.D 沙箱子进程里跑；策略白名单放行后才可以跑 npx 或指定命令。transport=http 时宿主经 toolpack
          渠道出站（见 services/tools/mcp_client.py）。地址类别、认证头和参数黑名单见 services/tools/policy.py。
          远端工具默认不启用，逐个启用时把描述、参数模式和当时的策略摘要绑进启用记录，变了要重新启用。

清单字段见 docs/tool-packs.md。这里负责：读清单、校验、发现、安装、卸载、导出。
配置值和密钥不在包里：它们存在数据目录的 tools.json，导出时不会带走。
"""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import sys
import tempfile
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
PACKS = os.path.join(ROOT, "toolpacks")
BUILTIN = os.path.join(PACKS, "builtin")
BACKENDS = os.path.join(PACKS, "backends")

SCHEMA = "mas.tool/1"
BACKEND_SCHEMA = "mas.backend/1"
MANIFEST = "tool.json"
LEGACY_PRESET = "pack.json"  # #86 早期的预设包（只有 pack.json）：已不再支持，安装时给出说明
GRANTS = ".granted.json"
PERMISSIONS = ("read_local_content", "network", "write_files", "send_local_to_model", "ui")
# 工具自带的网页面板（ui.panel）：只能是工具目录 ui/ 里的一个 .js 和一个可选的 .css，各不超过 PANEL_MAX_BYTES。
PANEL_FILE = re.compile(r"^ui/[A-Za-z0-9][A-Za-z0-9_-]{0,47}\.(js|css)$")
PANEL_MAX_BYTES = 256 * 1024
PANEL_MOUNTS = ("dialog",)
# ui.panel.launcher：sidebar（默认，侧栏入口）或 chat（#101：没有侧栏入口，只由对话里宿主发出的 tool.panel 事件打开）。
PANEL_LAUNCHERS = ("sidebar", "chat")
CONFIRM = ("always", "never", "by_args")
FIELD_TYPES = ("string", "int", "enum", "path", "secret")
BLOCKED_EXTERNAL = {"prompt", "text", "body", "content", "bytes", "path", "filename"}
PARAMETER_SOURCES = ("comfyui.styles",)
_NAME = re.compile(r"^[a-z][a-z0-9_]{1,47}$")
_VERSION = re.compile(r"^\d+\.\d+\.\d+$")
_FIELDS = {"schema", "name", "version", "description", "order", "parameters", "mutating", "confirm",
           "confirm_args", "entry", "config", "requires", "permissions", "parameter_sources", "mcp",
           "ui", "content", "library", "protocol", "host_execution", "tela_handoff"}
# library 操作名，和面板路由用的是同一条：小写开头，后面最多 40 个 [a-z0-9_]。
_OP_NAME = re.compile(r"^[a-z][a-z0-9_]{0,40}$")
_LIBRARY_OPS_MAX = 40
ENTRY_KINDS = ("python", "host", "module", "mcp")
MCP_TRANSPORTS = ("stdio", "http")
MCP_SEPARATOR = "__"  # 远端工具投影成 <包名>__<工具名>；第三方包名里不许出现
RATINGS = ("general", "adult")
# 「包含代码」：入口是 python/module，或包里带任何可执行的文件。安装时要单独勾选确认。
CODE_SUFFIXES = (".py", ".pyc", ".pyd", ".pyw", ".so", ".dll", ".exe", ".bat", ".cmd", ".ps1", ".sh", ".js")
ACCEPT_CODE = "code"
ACCEPT_ADULT = "rating_adult"

# 内置工具名单（12.D #60）：只有这些名字能用 entry.kind=host 或仓库里的 python 模块，在宿主进程里跑。
# 值是这个工具实际要用的权限：运行时二次核对「清单声明 ⊇ 实际需要」，清单少声明了就 permission_denied。
HOST_TOOLS = {
    "accept_local_content": frozenset({"read_local_content", "write_files"}),
    "list_local_content": frozenset({"read_local_content"}),
    "forget_local_content": frozenset({"read_local_content", "write_files"}),
    "retrieve_local": frozenset({"read_local_content"}),
    "build_skill_page": frozenset({"write_files"}),
    "plan_images": frozenset(),
    "stage_prompt": frozenset(),
    "character_image": frozenset(),
    # #101：从上传图读正向提示词，登记成本地句柄；选图对话框由宿主弹出，结果只回句柄+来源。
    "prompt_from_image": frozenset({"read_local_content", "write_files", "ui"}),
    # 14.D #81：长期记忆。recall 会在当前会话签发新句柄（写会话记录），所以也要 write_files。
    "remember": frozenset({"read_local_content", "write_files"}),
    "recall": frozenset({"read_local_content", "write_files"}),
    "forget": frozenset({"read_local_content", "write_files"}),
    # 14.E #82：定时任务。任务存在本机加密存储里；schedule_list 只回编号、名字、时间表和状态，没有正文和句柄。
    "schedule_create": frozenset({"read_local_content", "write_files"}),
    "schedule_list": frozenset({"read_local_content"}),
    "schedule_update": frozenset({"read_local_content", "write_files"}),
    "schedule_delete": frozenset({"read_local_content", "write_files"}),
}
# 14.D #81：长期记忆工具默认不给模型。只有网页宿主在记忆打开时显式放进请求（registry.external_contracts(include=...)）。
MEMORY_TOOLS = frozenset({"remember", "recall", "forget"})
MEMORY_WRITES = frozenset({"remember", "forget"})  # 每次写入都要用户确认，不记进「本轮已确认」
# 14.E #82：定时任务工具同样默认不给模型，只在调度打开、单 Agent 文字轮时由网页宿主放进 include。
SCHEDULE_TOOLS = frozenset({"schedule_create", "schedule_list", "schedule_update", "schedule_delete"})
SCHEDULE_WRITES = frozenset({"schedule_create", "schedule_update", "schedule_delete"})  # 每次都确认
BUILTIN_PYTHON = {
    "generate_image": frozenset({"network", "read_local_content", "write_files"}),
    "generate_video": frozenset({"network", "read_local_content", "write_files"}),
    "lookup_demo": frozenset(),
    "read_skill": frozenset(),
}
BUILTIN_ENTRY = "tool.py"  # 内置 python 工具的入口：只能是自己工具目录里的 tool.py（#89）
# 12.E #61：只回句柄和元数据、不联网的内置读取工具。它们读本地内容但结果里没有正文，可以 confirm=never；
# 其余凡是声明了 network 或 read_local_content 的工具（内置和第三方一样）都必须 confirm=always，校验时就拒绝。
HANDLE_ONLY_READERS = frozenset({"list_local_content", "retrieve_local", "recall", "schedule_list"})
SENSITIVE_CONFIRM_PROBLEM = "联网或读本地内容的工具必须 confirm=always（不能 never / by_args）。"
GRANT_SCHEMA = "mas.grant/2"
# 每种权限给人看的说明（安装前的权限审阅界面显示这些）。
PERMISSION_REVIEW = {
    "network": ("联网", "high", "可以连接互联网或局域网上的服务（不能连本机地址）。每次连接的主机名记进「数据出站」。"),
    "write_files": ("写文件", "medium", "可以在它自己的数据目录里写文件（data/toolpack_data/<名字>/），别处不能写。"),
    "read_local_content": ("读本地内容", "high",
                           "第三方工具包暂时拿不到本地内容：沙箱禁止它直接读会话和数据目录，句柄接口还没开放给第三方包。"),
    "send_local_to_model": ("把本地内容发给模型", "forbidden", "不允许。"),
    "ui": ("网页面板", "medium",
           "会在网页侧栏加一个入口，打开它自带的面板（ui/ 里的脚本和样式）。第三方面板只在隔离的沙箱 iframe 里运行："
           "拿不到聊天页面、Cookie、本地内容，不能联网，只能经宿主的面板接口读目录、预览提示词和发起出图；"
           "出图仍然经过宿主的内容检查和确认。"),
}
SANDBOX_FACTS = (
    "在单独的子进程里运行，超时会被停止。",
    "拿不到你电脑上的环境变量（API key、令牌）；它的配置和密钥由本程序显式传给它。",
    "不能读会话、本地内容和配置文件；本地内容只能经句柄接口。",
    "不能启动别的程序，不能加载原生库。",
    "没有联网权限时，任何联网尝试都会被拦下并记进「数据出站」。",
)

# 由 apps/web/tool_config.install 设置：name -> 生效配置（含密钥）。没有时用清单默认值。
CONFIG_SOURCE = None
_modules: dict = {}


def gated_out(name: str, include=()) -> bool:
    """这个工具现在该不该对模型隐藏（14.D：三个记忆工具默认隐藏，宿主按记忆设置显式放进 include 才出现；
    14.E：四个 schedule_* 同理，按调度总开关）。"""
    return (name in MEMORY_TOOLS or name in SCHEDULE_TOOLS) and name not in include


class PackError(Exception):
    """稳定错误码 + 给人看的说明。"""

    def __init__(self, code: str, message: str, problems: list | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.problems = problems or []

    def payload(self) -> dict:
        out = {"code": self.code, "message": self.message}
        if self.problems:
            out["problems"] = self.problems
        return out


def installed_dir() -> str:
    return os.environ.get("MAS_TOOLPACKS_DIR") or os.path.join(PACKS, "installed")


# ---------- 校验 ----------

def validate_manifest(data, *, builtin: bool = False) -> list[str]:
    """返回问题列表；空列表表示合格。"""
    if not isinstance(data, dict):
        return ["清单必须是 JSON 对象。"]
    problems = []
    if data.get("schema") != SCHEMA:
        problems.append(f"schema 必须是 {SCHEMA}。")
    extra = sorted(set(data) - _FIELDS)
    if extra:
        problems.append(f"不认识的字段：{', '.join(extra)}。")
    name = data.get("name")
    if not isinstance(name, str) or not _NAME.match(name):
        problems.append("name 必须是小写字母开头的 2-48 位 [a-z0-9_]。")
    elif not builtin and MCP_SEPARATOR in name:
        problems.append("第三方工具包的 name 不能含连续两个下划线（留给 MCP 远端工具的投影名）。")
    if not isinstance(data.get("version"), str) or not _VERSION.match(data.get("version") or ""):
        problems.append("version 必须是 主.次.修 三段数字。")
    if not isinstance(data.get("description"), str) or not data.get("description", "").strip():
        problems.append("description 必填。")
    order = data.get("order", 1000)
    if not isinstance(order, int) or isinstance(order, bool):
        problems.append("order 必须是整数。")
    params = data.get("parameters")
    if params is not None:
        if not isinstance(params, dict) or params.get("type") != "object":
            problems.append("parameters 必须是 type=object 的 JSON Schema，或 null（不提供给模型）。")
        else:
            if params.get("additionalProperties") is not False:
                problems.append("parameters 必须写 additionalProperties: false。")
            props = params.get("properties") or {}
            leaked = BLOCKED_EXTERNAL.intersection(props)
            if leaked:
                problems.append(f"给模型的参数里不能有 {'、'.join(sorted(leaked))}（本地正文不经过模型）。")
            for key, source in (data.get("parameter_sources") or {}).items():
                if key not in props or source not in PARAMETER_SOURCES:
                    problems.append(f"parameter_sources.{key} 不可用。")
    if not isinstance(data.get("mutating"), bool):
        problems.append("mutating 必须是 true/false。")
    confirm = data.get("confirm")
    if confirm not in CONFIRM:
        problems.append(f"confirm 只能是 {'、'.join(CONFIRM)}。")
    if confirm == "never" and data.get("mutating") is True and not builtin:
        problems.append("改外部状态的工具不能 confirm=never。")
    if confirm in CONFIRM and confirm != "always" and _sensitive(data, builtin=builtin):
        problems.append(SENSITIVE_CONFIRM_PROBLEM)
    if confirm == "by_args":
        args = data.get("confirm_args")
        if not isinstance(args, list) or not args or not all(isinstance(a, str) for a in args):
            problems.append("confirm=by_args 时 confirm_args 必须是非空的参数名列表。")
    entry = data.get("entry")
    if not isinstance(entry, dict) or entry.get("kind") not in ENTRY_KINDS:
        problems.append("entry.kind 只能是 python、host、module 或 mcp。")
    elif entry["kind"] == "host" and not builtin:
        problems.append("只有内置工具可以用 entry.kind=host。")
    elif entry["kind"] == "host" and data.get("name") not in HOST_TOOLS:
        problems.append("entry.kind=host 只限内置工具名单（packs.HOST_TOOLS）。")
    elif entry["kind"] == "python" and builtin and (
            data.get("name") not in BUILTIN_PYTHON or entry.get("module") != BUILTIN_ENTRY):
        problems.append(f"内置 python 工具只限名单（packs.BUILTIN_PYTHON），入口必须是工具目录里的 {BUILTIN_ENTRY}。")
    elif entry["kind"] == "mcp":
        problems.extend(_mcp_problems(data, entry, builtin))
    elif entry["kind"] == "module" and builtin and data.get("name") not in HOST_TOOLS:
        problems.append("内置 module 工具只限内置工具名单（packs.HOST_TOOLS）。")
    elif entry["kind"] in ("python", "module"):
        module = entry.get("module")
        if not isinstance(module, str) or not module.endswith(".py"):
            problems.append("entry.module 必须是 .py 文件。")
        elif not _relative_inside(module):
            problems.append("entry.module 必须是工具目录里的相对路径（不能是绝对路径，不能有 ..）。")
    if entry and isinstance(entry, dict) and entry.get("kind") == "python" and params is None and not builtin:
        problems.append("第三方工具必须声明 parameters。")
    kind = entry.get("kind") if isinstance(entry, dict) else None
    problems.extend(_ui_problems(data.get("ui"), kind, data.get("permissions")))
    problems.extend(_content_problems(data.get("content"), kind))
    config = data.get("config", [])
    if not isinstance(config, list):
        problems.append("config 必须是列表。")
    else:
        seen = set()
        for field in config:
            problems.extend(_field_problems(field, seen))
    requires = data.get("requires", {})
    if not isinstance(requires, dict):
        problems.append("requires 必须是对象。")
    else:
        for key in ("backends", "python"):
            value = requires.get(key, [])
            if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
                problems.append(f"requires.{key} 必须是字符串列表。")
    perms = data.get("permissions")
    if not isinstance(perms, dict) or set(perms) - set(PERMISSIONS) or not all(isinstance(v, bool) for v in perms.values()):
        problems.append(f"permissions 只能包含布尔值的 {'、'.join(PERMISSIONS)}。")
    elif perms.get("send_local_to_model"):
        problems.append("send_local_to_model 必须是 false：本地内容不能交给第三方模型。")
    problems.extend(_library_problems(data.get("library") if isinstance(data, dict) else None))
    problems.extend(_protocol_problems(data.get("protocol") if isinstance(data, dict) else None))
    problems.extend(_host_execution_problems(data.get("host_execution") if isinstance(data, dict) else None))
    problems.extend(_tela_handoff_problems(data.get("tela_handoff") if isinstance(data, dict) else None))
    return problems


def _mcp_problems(data: dict, entry: dict, builtin: bool) -> list[str]:
    """14.A：kind=mcp 的清单。远端工具的说明和参数来自 tools/list，所以 parameters 必须是 null；
    远端工具做什么宿主看不见，所以一律 confirm=always（比 12.E 只要求联网 / 读本地的更严）。"""
    out = []
    if builtin:
        return ["内置工具不能是 entry.kind=mcp。"]
    if data.get("confirm") != "always":
        out.append("MCP 工具包必须 confirm=always（远端工具每次调用都要确认）。")
    if data.get("parameters") is not None:
        out.append("MCP 工具包的 parameters 必须是 null（远端工具的参数来自 tools/list，逐个启用）。")
    if data.get("config"):
        out.append("MCP 工具包暂不支持 config（密钥、请求头见 docs/mcp-client.md 的待定项）。")
    transport = entry.get("transport")
    if transport not in MCP_TRANSPORTS:
        return out + ["entry.transport 只能是 stdio 或 http。"]
    if transport == "stdio":
        if entry.get("command"):
            if set(entry) - {"kind", "transport", "command", "args"}:
                out.append("stdio 命令模式只能有 kind、transport、command、args（不能再写 module）。")
            command = entry.get("command")
            if not isinstance(command, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,39}", command):
                out.append("stdio 的 command 只能是命令名，不能是路径。")
            args = entry.get("args") or []
            if not isinstance(args, list) or len(args) > 16 or not all(
                    isinstance(arg, str) and arg and len(arg) <= 400 and not any(ch in "\n\r\x00&|;<>`" for ch in arg)
                    for arg in args):
                out.append("stdio 的 args 必须是字符串列表，不能含换行或 shell 符号。")
        else:
            if set(entry) - {"kind", "transport", "module"}:
                out.append("stdio 的 entry 只能有 kind、transport、module（不能写任意命令）。")
            module = entry.get("module")
            if not isinstance(module, str) or not module.endswith(".py"):
                out.append("stdio 的 entry.module 必须是工具目录里的 .py（在 12.D 沙箱里跑）。")
            elif not _relative_inside(module):
                out.append("entry.module 必须是工具目录里的相对路径（不能是绝对路径，不能有 ..）。")
    else:
        if set(entry) - {"kind", "transport", "url"}:
            out.append("http 的 entry 只能有 kind、transport、url。")
        url = entry.get("url")
        problem = mcp_url_problem(url)
        if problem:
            out.append(problem)
        perms = data.get("permissions") if isinstance(data.get("permissions"), dict) else {}
        if perms.get("network") is not True:
            out.append("http 传输的 MCP 工具包必须声明 permissions.network=true。")
    return out


def mcp_url_problem(url) -> str | None:
    """HTTP MCP server 的地址：只许 https、不带用户名密码和片段；本机 / 回环地址在连接时另行拒绝。"""
    import urllib.parse

    if not isinstance(url, str) or not url or len(url) > 512 or any(ord(ch) < 33 or ord(ch) == 127 for ch in url):
        return "entry.url 必须是 512 字以内、不含空白和控制字符的地址。"
    try:
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname
        parts.port
    except ValueError:
        return "entry.url 不是合法地址。"
    if parts.scheme != "https":
        return "entry.url 只能是 https://（不支持明文 http）。"
    if not host or parts.username or parts.password or parts.fragment:
        return "entry.url 要有主机名，不能带用户名、密码或 # 片段。"
    return None


def is_mcp(pack) -> bool:
    return bool(pack is not None and (pack.manifest.get("entry") or {}).get("kind") == "mcp")


def _relative_inside(module: str) -> bool:
    parts = module.replace("\\", "/").split("/")
    return bool(module) and not os.path.isabs(module) and not module.startswith(("/", "\\")) \
        and ":" not in module and ".." not in parts


def _ui_problems(ui, kind, perms=None) -> list[str]:
    """ui：网页上的通用表单（#86）和工具自带的面板（ui.panel）。只给 entry.kind=module 的工具。
    声明了 ui.panel 就必须声明 permissions.ui=true（内置也一样），反过来也是。"""
    wants_ui = isinstance(perms, dict) and perms.get("ui") is True
    if ui is None:
        return ["permissions.ui 只给声明了 ui.panel 的工具。"] if wants_ui else []
    if kind != "module" and not (kind == "host" and isinstance(ui, dict) and set(ui) <= {"title", "panel"}):
        # #101：宿主工具（内置名单）只能带对话唤起的面板，不能有表单。
        return ["ui 只能用在 entry.kind=module 的工具上（宿主工具只能有 title 和 panel）。"]
    if not isinstance(ui, dict) or set(ui) - {"form", "preview", "title", "run_label", "panel"}:
        return ["ui 只能有 form、preview、title、run_label、panel。"]
    out = _panel_problems(ui.get("panel"))
    if "panel" in ui and not wants_ui:
        out.append("声明了 ui.panel 就要声明 permissions.ui=true（安装时要单独确认）。")
    if "panel" not in ui and wants_ui:
        out.append("permissions.ui 只给声明了 ui.panel 的工具。")
    for key in ("form", "preview"):
        if key in ui and not isinstance(ui[key], bool):
            out.append(f"ui.{key} 必须是 true/false。")
    for key in ("title", "run_label"):
        if key in ui and (not isinstance(ui[key], str) or not ui[key].strip() or len(ui[key]) > 40):
            out.append(f"ui.{key} 必须是 1-40 字的文字。")
    return out


def _panel_problems(panel) -> list[str]:
    if panel is None:
        return []
    if not isinstance(panel, dict) or set(panel) - {"script", "style", "title", "mount", "launcher", "local_draft", "comfy_image"} \
            or "script" not in panel:
        return ["ui.panel 只能有 script（必填）、style、title、mount、launcher、local_draft、comfy_image。"]
    out = []
    for key, suffix in (("script", ".js"), ("style", ".css")):
        if key in panel and (not isinstance(panel[key], str) or not PANEL_FILE.match(panel[key])
                             or not panel[key].endswith(suffix)):
            out.append(f"ui.panel.{key} 必须是 ui/ 目录里的 {suffix} 文件（形如 ui/panel{suffix}，不能有子目录和 ..）。")
    if "title" in panel and (not isinstance(panel["title"], str) or not panel["title"].strip() or len(panel["title"]) > 40):
        out.append("ui.panel.title 必须是 1-40 字的文字。")
    if panel.get("mount", "dialog") not in PANEL_MOUNTS:
        out.append(f"ui.panel.mount 只能是 {'、'.join(PANEL_MOUNTS)}。")
    if panel.get("launcher", "sidebar") not in PANEL_LAUNCHERS:
        out.append(f"ui.panel.launcher 只能是 {'、'.join(PANEL_LAUNCHERS)}。")
    if "local_draft" in panel and not isinstance(panel["local_draft"], bool):
        out.append("ui.panel.local_draft 必须是 true/false。")
    # comfy_image 可选。缺省当作 false；只有 true/false 合法，不要求必须写。
    if "comfy_image" in panel and not isinstance(panel["comfy_image"], bool):
        out.append("ui.panel.comfy_image 必须是 true/false。")
    return out


def _library_problems(library) -> list[str]:
    """检查清单里的 library。

    职责：panel_ops 是面板可调用的操作，host_ops 是只有宿主能调用的操作。名字用现有的操作名格式。
    参数：``library`` 是 tool.json 的 library；没有这个字段时为 None。
    返回值：问题列表。空列表表示合格或未声明。
    副作用：无。
    """
    if library is None:
        return []
    if not isinstance(library, dict):
        return ["library 必须是对象。"]
    extra = sorted(set(library) - {"panel_ops", "host_ops", "protocol_ops"})
    if extra:
        return ["library 只能有 panel_ops、host_ops、protocol_ops。"]
    problems = []
    panel = _op_list_problems(library.get("panel_ops", []), "panel_ops", problems)
    host = _op_list_problems(library.get("host_ops", []), "host_ops", problems)
    offered = _op_list_problems(library.get("protocol_ops", []), "protocol_ops", problems)
    overlap = sorted(set(panel) & set(host))
    if overlap:
        problems.append("library 的 panel_ops 和 host_ops 不能有同一个操作：" + "、".join(overlap) + "。")
    crossed = sorted((set(panel) | set(host)) & set(offered))
    if crossed:
        problems.append("library 的 protocol_ops 不能和面板或仅宿主操作重名：" + "、".join(crossed) + "。")
    return problems


def _op_list_problems(value, key: str, problems: list[str]) -> list[str]:
    """读一份操作名列表，把不合格的写进 problems。

    职责：类型、条数、名字格式和重复都在这里查。
    参数：``value`` 是清单里的列表；``key`` 是 panel_ops 或 host_ops；``problems`` 用来追加说明。
    返回值：合格的名字，顺序与清单一致。不合格时可能是空列表。
    副作用：往 ``problems`` 里追加文字。
    """
    if not isinstance(value, list):
        problems.append(f"library.{key} 必须是字符串列表。")
        return []
    if len(value) > _LIBRARY_OPS_MAX:
        problems.append(f"library.{key} 最多 {_LIBRARY_OPS_MAX} 个。")
        return []
    out = []
    for item in value:
        if not isinstance(item, str) or not _OP_NAME.fullmatch(item):
            problems.append(f"library.{key} 里的操作名不合格。")
            continue
        if item in out:
            problems.append(f"library.{key} 有重复的操作。")
            continue
        out.append(item)
    return out


def _protocol_names(value, key: str, problems: list[str]) -> list[str]:
    """读一份协议操作名。

    职责：格式和库操作名相同。不合格的写进 problems。
    参数：``value`` 是清单里的列表；``key`` 是 provide 或 call；``problems`` 用来追加说明。
    返回值：合格的名字，顺序与清单一致。
    副作用：往 ``problems`` 里追加文字。
    """
    if not isinstance(value, list):
        problems.append(f"protocol.{key} 必须是字符串列表。")
        return []
    if len(value) > _LIBRARY_OPS_MAX:
        problems.append(f"protocol.{key} 最多 {_LIBRARY_OPS_MAX} 个。")
        return []
    out = []
    for item in value:
        if not isinstance(item, str) or not _OP_NAME.fullmatch(item):
            problems.append(f"protocol.{key} 里的操作名不合格。")
            continue
        if item in out:
            problems.append(f"protocol.{key} 有重复的操作。")
            continue
        out.append(item)
    return out


def _protocol_problems(protocol) -> list[str]:
    """检查清单里的 protocol。

    职责：提供方把能力写在 ``library.protocol_ops``。调用方把可调用的名字写在 ``protocol.calls``。
    传给 tela 的名字写在 ``handoff_calls``，提供方写在 ``handoff_provider``。
    ``calls_exist_in_host`` 只说明工具包编写时宿主是否已经有这些调用，false 仍然可以安装。
    传输只能是本机，``network`` 必须是 false。运行时不看这份清单，只看授权记录。
    参数：``protocol`` 是 tool.json 的 protocol；没有这个字段时为 None。
    返回值：问题列表。空列表表示合格或未声明。
    副作用：无。
    """
    if protocol is None:
        return []
    if not isinstance(protocol, dict):
        return ["protocol 必须是对象。"]
    allowed = {
        "role", "transport", "network", "provider", "calls", "resources",
        "calls_exist_in_host", "handoff_provider", "handoff_calls", "handoff_calls_exist_in_host",
    }
    extra = sorted(set(protocol) - allowed)
    if extra:
        return ["protocol 只能有 role、transport、network、provider、calls、resources、calls_exist_in_host、handoff_provider、handoff_calls、handoff_calls_exist_in_host。"]
    problems = []
    if protocol.get("role") not in ("provider", "consumer"):
        problems.append("protocol.role 只能是 provider 或 consumer。")
    if protocol.get("transport") != "in_process":
        problems.append("protocol.transport 只能是 in_process。")
    if protocol.get("network") is not False:
        problems.append("protocol.network 必须是 false。")
    provider = protocol.get("provider")
    if "provider" in protocol and (not isinstance(provider, str) or not _NAME.fullmatch(provider)):
        problems.append("protocol.provider 必须是工具名。")
    if "calls" in protocol:
        _protocol_names(protocol.get("calls"), "calls", problems)
    elif protocol.get("role") == "consumer":
        problems.append("protocol.calls 必须是字符串列表。")
    if "resources" in protocol:
        from services.tools.protocol import RESOURCE_KINDS

        names = _protocol_names(protocol.get("resources"), "resources", problems)
        unknown = [item for item in names if item not in RESOURCE_KINDS]
        if unknown:
            problems.append("protocol.resources 有不能识别的资源。")
    if "calls_exist_in_host" in protocol and not isinstance(protocol.get("calls_exist_in_host"), bool):
        problems.append("protocol.calls_exist_in_host 必须是 true 或 false。")
    if "handoff_calls_exist_in_host" in protocol and not isinstance(protocol.get("handoff_calls_exist_in_host"), bool):
        problems.append("protocol.handoff_calls_exist_in_host 必须是 true 或 false。")
    handoff_provider = protocol.get("handoff_provider")
    if "handoff_provider" in protocol and (not isinstance(handoff_provider, str) or not _NAME.fullmatch(handoff_provider)):
        problems.append("protocol.handoff_provider 必须是工具名。")
    if "handoff_calls" in protocol:
        _protocol_names(protocol.get("handoff_calls"), "handoff_calls", problems)
    return problems


def _host_execution_problems(value) -> list[str]:
    """检查清单里的 host_execution。

    职责：ComfyUI 出视频由宿主排队。``submit_prompt`` 和 ``inject_verified`` 可以为 true，表示宿主可以提交 API 图。
    tela 的执行声明使用 ``runner=tela_render``，不要求 Comfy 队列。两种形状的 ``cancel`` 都必须是布尔值。
    沙箱不会因此获得 ``network`` 或 ``write_files``。
    参数：``value`` 是 tool.json 的 host_execution；没有这个字段时为 None。
    返回值：问题列表。
    副作用：无。
    """
    if value is None:
        return []
    if not isinstance(value, dict):
        return ["host_execution 必须是对象。"]
    if any(key in value for key in ("runner", "one_process_per_task", "sandbox_runs_tela")):
        return _tela_execution_problems(value)
    allowed = {
        "queue", "queue_owner", "submit_prompt", "resolves_pixels", "output",
        "fixed_resolution", "inject_verified", "cancel",
    }
    extra = sorted(set(value) - allowed)
    if extra:
        return ["host_execution 有不能识别的字段：" + "、".join(extra) + "。"]
    problems = []
    if value.get("queue") != "shared_comfy":
        problems.append("host_execution.queue 只能是 shared_comfy。")
    if value.get("queue_owner") != "host":
        problems.append("host_execution.queue_owner 只能是 host。")
    if value.get("submit_prompt") not in (True, False):
        problems.append("host_execution.submit_prompt 必须是 true 或 false。")
    if "inject_verified" in value and value.get("inject_verified") not in (True, False):
        problems.append("host_execution.inject_verified 必须是 true 或 false。")
    if "cancel" in value and not isinstance(value.get("cancel"), bool):
        problems.append("host_execution.cancel 必须是 true 或 false。")
    if "resolves_pixels" in value and not isinstance(value.get("resolves_pixels"), bool):
        problems.append("host_execution.resolves_pixels 必须是 true/false。")
    if "fixed_resolution" in value and value.get("fixed_resolution") != "768P":
        problems.append("host_execution.fixed_resolution 只能是 768P。")
    if "output" in value and value.get("output") != "granted_directory":
        problems.append("host_execution.output 只能是 granted_directory。")
    return problems


def _tela_execution_problems(value: dict) -> list[str]:
    """检查 tela 的 host_execution。

    职责：只接受每次任务一个 ``tela render``、不常驻服务、量化固定为 Phase 1。
    ``exists_in_host`` 为 false 表示工具包编写时宿主还没有这条接缝，仍然可以安装。
    参数：``value`` 是声明了 runner 的 host_execution。
    返回值：问题列表。
    副作用：无。
    """
    from services.tools.video_host import TELA_QUANT

    allowed = {
        "runner", "one_process_per_task", "serve", "quant", "quant_parameter",
        "sandbox_runs_tela", "output", "cancel", "implemented_in", "exists_in_host",
    }
    extra = sorted(set(value) - allowed)
    if extra:
        return ["host_execution 有不能识别的字段：" + "、".join(extra) + "。"]
    problems = []
    if value.get("runner") != "tela_render":
        problems.append("host_execution.runner 只能是 tela_render。")
    if value.get("one_process_per_task") is not True:
        problems.append("host_execution.one_process_per_task 必须是 true。")
    if value.get("serve") is not False:
        problems.append("host_execution.serve 必须是 false。")
    if value.get("quant") != TELA_QUANT:
        problems.append("host_execution.quant 只能是 Phase 1 的 dit=asym_w4a8:int8。")
    if value.get("quant_parameter") is not False:
        problems.append("host_execution.quant_parameter 必须是 false。")
    if value.get("sandbox_runs_tela") is not False:
        problems.append("host_execution.sandbox_runs_tela 必须是 false。")
    if value.get("output") != "granted_directory":
        problems.append("host_execution.output 只能是 granted_directory。")
    if not isinstance(value.get("cancel"), bool):
        problems.append("host_execution.cancel 必须是 true 或 false。")
    if "exists_in_host" in value and not isinstance(value.get("exists_in_host"), bool):
        problems.append("host_execution.exists_in_host 必须是 true 或 false。")
    implemented = value.get("implemented_in")
    if "implemented_in" in value and (
        not isinstance(implemented, str) or not implemented.strip() or len(implemented) > 80
        or "/" in implemented or "\\" in implemented
    ):
        problems.append("host_execution.implemented_in 必须是不含路径的短名字。")
    return problems


def _tela_handoff_problems(value) -> list[str]:
    """检查清单里的 tela_handoff。

    职责：场景视频用它声明默认后端仍是 ComfyUI，以及交给 tela 的调用。不因此放行沙箱启动进程。
    参数：``value`` 是 tool.json 的 tela_handoff；没有这个字段时为 None。
    返回值：问题列表。空列表表示合格或未声明。
    副作用：无。
    """
    from services.tools.protocol import RESOURCE_KINDS
    from services.tools.video_host import TELA_QUANT

    if value is None:
        return []
    if not isinstance(value, dict):
        return ["tela_handoff 必须是对象。"]
    allowed = {
        "provider", "transport", "network", "default_backend", "backends", "calls",
        "calls_exist_in_host", "resource_kinds", "graph_grant", "runner",
        "one_process_per_task", "serve", "quant", "quant_parameter", "frame_rule",
        "fps", "size_multiple", "sandbox_runs_tela", "implemented_in",
    }
    extra = sorted(set(value) - allowed)
    if extra:
        return ["tela_handoff 有不能识别的字段：" + "、".join(extra) + "。"]
    problems = []
    if value.get("provider") != "tela_video":
        problems.append("tela_handoff.provider 只能是 tela_video。")
    if value.get("transport") != "in_process":
        problems.append("tela_handoff.transport 只能是 in_process。")
    if value.get("network") is not False:
        problems.append("tela_handoff.network 必须是 false。")
    if value.get("default_backend") != "comfyui":
        problems.append("tela_handoff.default_backend 只能是 comfyui。")
    backends = value.get("backends")
    if backends != ["comfyui", "tela_video"]:
        problems.append("tela_handoff.backends 只能是 comfyui 和 tela_video。")
    names = _protocol_names(value.get("calls"), "handoff_calls", problems)
    known = {"create_tela_video_task", "get_tela_video_task", "get_tela_video_result"}
    if names and not set(names) <= known:
        problems.append("tela_handoff.calls 只能是 tela 的三个协议调用。")
    if "calls_exist_in_host" in value and not isinstance(value.get("calls_exist_in_host"), bool):
        problems.append("tela_handoff.calls_exist_in_host 必须是 true 或 false。")
    kinds = value.get("resource_kinds")
    if not isinstance(kinds, list) or not kinds or any(item not in RESOURCE_KINDS for item in kinds):
        problems.append("tela_handoff.resource_kinds 有不能识别的资源。")
    elif set(kinds) - {"tela_video_task", "tela_video_result"}:
        problems.append("tela_handoff.resource_kinds 只能是 tela 的任务和结果。")
    if value.get("graph_grant") is not False:
        problems.append("tela_handoff.graph_grant 必须是 false。")
    if value.get("runner") != "tela_render":
        problems.append("tela_handoff.runner 只能是 tela_render。")
    if value.get("one_process_per_task") is not True:
        problems.append("tela_handoff.one_process_per_task 必须是 true。")
    if value.get("serve") is not False:
        problems.append("tela_handoff.serve 必须是 false。")
    if value.get("quant") != TELA_QUANT:
        problems.append("tela_handoff.quant 只能是 Phase 1 的 dit=asym_w4a8:int8。")
    if value.get("quant_parameter") is not False:
        problems.append("tela_handoff.quant_parameter 必须是 false。")
    if value.get("frame_rule") != "17k+5":
        problems.append("tela_handoff.frame_rule 只能是 17k+5。")
    if value.get("fps") != 24:
        problems.append("tela_handoff.fps 只能是 24。")
    if value.get("size_multiple") != 32:
        problems.append("tela_handoff.size_multiple 只能是 32。")
    if value.get("sandbox_runs_tela") is not False:
        problems.append("tela_handoff.sandbox_runs_tela 必须是 false。")
    implemented = value.get("implemented_in")
    if not isinstance(implemented, str) or not implemented.strip() or len(implemented) > 80 or "/" in implemented or "\\" in implemented:
        problems.append("tela_handoff.implemented_in 必须是不含路径的短名字。")
    return problems


def protocol_declaration(data: dict) -> dict | None:
    """清单里声明的协议调用。

    职责：安装审阅和写入授权时用 ``calls``、``resources`` 和 tela 交接名单。提供方能力在 ``library.protocol_ops``，不在这里。
    参数：``data`` 是 tool.json。
    返回值：``{"calls", "resources"}``，有交接时再加 ``handoff_calls`` 和 ``handoff_provider``。没有 protocol 或不合格时为 None。
    副作用：无。
    """
    if not isinstance(data, dict) or "protocol" not in data:
        return None
    if _protocol_problems(data.get("protocol")):
        return None
    protocol = data.get("protocol") if isinstance(data.get("protocol"), dict) else {}
    declared = {
        "calls": list(protocol.get("calls") or []),
        "resources": list(protocol.get("resources") or []),
    }
    if "handoff_calls" in protocol:
        declared["handoff_calls"] = list(protocol.get("handoff_calls") or [])
    if isinstance(protocol.get("handoff_provider"), str):
        declared["handoff_provider"] = protocol["handoff_provider"]
    provider = protocol.get("provider")
    if isinstance(provider, str) and _NAME.fullmatch(provider):
        declared["provider"] = provider
    return declared


def authorized_protocol(pack: "Pack") -> dict:
    """这个工具当前允许调用的协议操作。

    职责：已安装工具只读授权记录里的 ``calls``。记录里没有就是空名单，不回读 tool.json。
    内置工具没有安装授权文件，名单来自仓库里的 tool.json。
    参数：``pack`` 是工具包。
    返回值：``{"calls", "resources"}``。授权里有交接时再加 ``handoff_calls`` 和 ``handoff_provider``。
    副作用：可能读取授权文件。
    """
    from services.tools.protocol import RESOURCE_KINDS

    if pack.builtin:
        declared = protocol_declaration(pack.manifest)
        if not declared:
            return {"calls": [], "resources": []}
        return declared
    protocol = pack.grant_record().get("protocol")
    if not isinstance(protocol, dict):
        return {"calls": [], "resources": []}
    resources = [name for name in _names_from_grant(protocol.get("resources")) if name in RESOURCE_KINDS]
    found = {"calls": _names_from_grant(protocol.get("calls")), "resources": resources}
    if "handoff_calls" in protocol:
        found["handoff_calls"] = _names_from_grant(protocol.get("handoff_calls"))
    handoff_provider = protocol.get("handoff_provider")
    if isinstance(handoff_provider, str) and _NAME.fullmatch(handoff_provider):
        found["handoff_provider"] = handoff_provider
    provider = protocol.get("provider")
    if isinstance(provider, str) and _NAME.fullmatch(provider):
        found["provider"] = provider
    return found


def library_declaration(data: dict) -> dict | None:
    """清单里声明的库操作。

    职责：安装审阅和写入授权时用这份，不在运行时再读一遍清单当白名单。
    参数：``data`` 是 tool.json。
    返回值：``{"panel_ops", "host_ops", "protocol_ops"}``。没有 library 或不合格时为 None。
    副作用：无。
    """
    if not isinstance(data, dict) or "library" not in data:
        return None
    problems = _library_problems(data.get("library"))
    if problems:
        return None
    library = data.get("library") if isinstance(data.get("library"), dict) else {}
    return {
        "panel_ops": list(library.get("panel_ops") or []),
        "host_ops": list(library.get("host_ops") or []),
        "protocol_ops": list(library.get("protocol_ops") or []),
    }


def _names_from_grant(value) -> list[str]:
    """从授权记录里取出合格的操作名。

    职责：运行时只信授权记录里的名字。格式不对的丢掉，不回退去读 tool.json。
    参数：``value`` 是授权里的 panel_ops 或 host_ops。
    返回值：去重后的名字，顺序保留。
    副作用：无。
    """
    if not isinstance(value, list):
        return []
    out = []
    for item in value:
        if isinstance(item, str) and _OP_NAME.fullmatch(item) and item not in out:
            out.append(item)
    return out


def authorized_library(pack: "Pack") -> dict:
    """这个工具当前允许的库操作。

    职责：已安装工具只读授权记录。记录里没有 library 就是空名单，面板操作都不能调用。
    内置 module 工具没有安装授权文件，名单来自仓库里的 tool.json（和代码一起审查）。
    参数：``pack`` 是工具包。
    返回值：``{"panel_ops", "host_ops", "protocol_ops"}``。重名留在 host_ops，protocol_ops 不再重复它们。
    副作用：可能读取授权文件。
    """
    empty = {"panel_ops": [], "host_ops": [], "protocol_ops": []}
    if pack.builtin:
        declared = library_declaration(pack.manifest)
        if not declared:
            return empty
        return declared
    library = pack.grant_record().get("library")
    if not isinstance(library, dict):
        return empty
    host = _names_from_grant(library.get("host_ops"))
    panel = [name for name in _names_from_grant(library.get("panel_ops")) if name not in set(host)]
    taken = set(host) | set(panel)
    offered = [name for name in _names_from_grant(library.get("protocol_ops")) if name not in taken]
    return {"panel_ops": panel, "host_ops": host, "protocol_ops": offered}


def install_source(pack: "Pack") -> str | None:
    """安装时用户填写的原始路径。

    职责：只返回授权记录里的 source。没有这条、或是空的，就不猜、不扫盘。
    参数：``pack`` 是工具包。
    返回值：路径字符串。内置工具、旧安装、记录里没有时为 None。
    副作用：可能读取授权文件。
    """
    if pack.builtin:
        return None
    source = pack.grant_record().get("source")
    if isinstance(source, str) and source:
        return source
    return None


def panel_spec(data: dict) -> dict | None:
    ui = data.get("ui") if isinstance(data, dict) else None
    panel = ui.get("panel") if isinstance(ui, dict) else None
    return panel if isinstance(panel, dict) else None


def panel_files(folder: str, data: dict) -> dict:
    """声明的面板文件：清单里的相对路径 -> 真实路径。只有这几个文件能被网页取到（白名单）。
    解开符号链接以后必须还在工具目录的 ui/ 里，是普通文件，不超过 PANEL_MAX_BYTES；否则抛 PackError。"""
    panel = panel_spec(data)
    if not panel:
        return {}
    root = os.path.realpath(os.path.join(folder, "ui"))
    out = {}
    for key in ("script", "style"):
        rel = panel.get(key)
        if not rel:
            continue
        if not isinstance(rel, str) or not PANEL_FILE.match(rel):
            raise PackError("invalid_manifest", f"ui.panel.{key} 不合格。")
        path = os.path.realpath(os.path.join(folder, rel))
        try:
            inside = os.path.normcase(os.path.commonpath([root, path])) == os.path.normcase(root)
        except ValueError:
            inside = False
        if not inside or path == root:
            raise PackError("invalid_manifest", f"ui.panel.{key} 指向 ui/ 目录外面。")
        if not os.path.isfile(path):
            raise PackError("invalid_manifest", f"ui.panel.{key} 指向的文件不存在：{rel}。")
        if os.path.getsize(path) > PANEL_MAX_BYTES:
            raise PackError("invalid_manifest", f"ui.panel.{key} 太大（上限 {PANEL_MAX_BYTES // 1024} KB）。")
        out[rel] = path
    return out


def panel_listing(folder: str, data: dict) -> list[dict]:
    """安装审阅里给人看的面板文件：名字、大小、sha256。"""
    items = []
    for rel, path in panel_files(folder, data).items():
        with open(path, "rb") as handle:
            raw = handle.read()
        items.append({"file": rel, "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()})
    return items


def _content_problems(content, kind) -> list[str]:
    """content：工具产出的内容分级（#86）。rating=adult 只能本机出图，安装和每次使用都要明确确认。"""
    if content is None:
        return []
    if kind != "module":
        return ["content 只能用在 entry.kind=module 的工具上。"]
    if not isinstance(content, dict) or set(content) - {"rating", "min_age", "label", "confirm", "chat_keywords"}:
        return ["content 只能有 rating、min_age、label、confirm、chat_keywords。"]
    out = []
    rating = content.get("rating", "general")
    if rating not in RATINGS:
        out.append(f"content.rating 只能是 {'、'.join(RATINGS)}。")
    if "label" in content and (not isinstance(content["label"], str) or not content["label"].strip() or len(content["label"]) > 20):
        out.append("content.label 必须是 1-20 字的文字。")
    if "confirm" in content and (not isinstance(content["confirm"], str) or len(content["confirm"]) > 1000):
        out.append("content.confirm 必须是 1000 字以内的文字。")
    words = content.get("chat_keywords", [])
    if not isinstance(words, list) or len(words) > 32 or not all(isinstance(w, str) and 2 <= len(w.strip()) <= 20 for w in words):
        out.append("content.chat_keywords 必须是最多 32 个、每个 2-20 字的词。")
    if rating == "adult":
        age = content.get("min_age")
        if not isinstance(age, int) or isinstance(age, bool) or not 18 <= age <= 99:
            out.append("rating=adult 要写 min_age（18 到 99 的整数）。")
        if not str(content.get("confirm") or "").strip():
            out.append("rating=adult 要写 confirm（开启前给用户看的确认文字）。")
        if not str(content.get("label") or "").strip():
            out.append("rating=adult 要写 label（例如「成人模式」）。")
    elif "min_age" in content and (not isinstance(content["min_age"], int) or isinstance(content["min_age"], bool)
                                    or not 0 <= content["min_age"] <= 99):
        out.append("content.min_age 必须是 0 到 99 的整数。")
    return out


def entry_problem(folder: str, data: dict, builtin: bool = False) -> str | None:
    """入口代码必须是工具目录里真实存在的文件（解开符号链接以后也还在目录里）。
    内置和第三方一样按工具目录查（#89：内置 python 工具的代码也在自己的目录里）。"""
    entry = data.get("entry") or {}
    if _mcp_command(data):
        try:
            panel_files(folder, data)
        except PackError as exc:
            return exc.message
        return None
    if entry.get("kind") not in ("python", "module") and not _mcp_stdio(data):
        return None
    try:
        panel_files(folder, data)
    except PackError as exc:
        return exc.message
    root = os.path.realpath(folder)
    module = os.path.realpath(os.path.join(root, entry["module"]))
    try:
        inside = os.path.normcase(os.path.commonpath([root, module])) == os.path.normcase(root)
    except ValueError:  # Windows 上不同盘符
        inside = False
    if not inside or module == root:
        return "entry.module 指向工具目录外面。"
    if not os.path.isfile(module):
        return "entry.module 指向的文件不在工具目录里。"
    return None


def _mcp_stdio(data: dict) -> bool:
    entry = data.get("entry") if isinstance(data, dict) else None
    return isinstance(entry, dict) and entry.get("kind") == "mcp" and entry.get("transport") == "stdio"


def _mcp_command(data: dict) -> bool:
    entry = data.get("entry") if isinstance(data, dict) else None
    return _mcp_stdio(data) and bool(entry.get("command"))


def has_code(folder: str, data: dict) -> bool:
    if _mcp_command(data) or ((data.get("entry") or {}).get("kind")) in ("python", "module") or _mcp_stdio(data):
        return True
    for _base, dirs, files in os.walk(folder):
        dirs[:] = [d for d in dirs if d != "__pycache__"]
        if any(f.lower().endswith(CODE_SUFFIXES) for f in files):
            return True
    return False


def rating(data: dict) -> str:
    content = data.get("content") if isinstance(data, dict) else None
    if not isinstance(content, dict):
        return "general"
    return content.get("rating") or "general"


def _sensitive(data, *, builtin: bool = False) -> bool:
    """12.E：会联网，或会读本地内容（读完结果回到模型就可能出站）的工具。只回句柄的内置读取工具除外。"""
    perms = data.get("permissions") if isinstance(data, dict) else None
    if not isinstance(perms, dict):
        return False
    if perms.get("network") is True:
        return True
    if perms.get("read_local_content") is True:
        return not (builtin and data.get("name") in HANDLE_ONLY_READERS)
    return False


def sensitive(pack: "Pack") -> bool:
    return _sensitive(pack.manifest, builtin=pack.builtin)


def _field_problems(field, seen: set) -> list[str]:
    if not isinstance(field, dict):
        return ["config 里每一项必须是对象。"]
    out = []
    name = field.get("name")
    if not isinstance(name, str) or not _NAME.match(name) or name in seen:
        out.append(f"config 字段名不合格或重复：{name!r}。")
    seen.add(name)
    if field.get("type") not in FIELD_TYPES:
        out.append(f"config.{name}.type 只能是 {'、'.join(FIELD_TYPES)}。")
    for key in ("default", "required", "secret", "description"):
        if key not in field:
            out.append(f"config.{name} 缺 {key}。")
    if field.get("secret") and field.get("default") not in ("", None):
        out.append(f"config.{name} 是密钥，不能在包里写默认值。")
    if field.get("type") == "enum" and not field.get("choices"):
        out.append(f"config.{name} 是 enum，要写 choices。")
    return out


def validate_backend(data) -> list[str]:
    if not isinstance(data, dict) or data.get("schema") != BACKEND_SCHEMA:
        return [f"后端声明的 schema 必须是 {BACKEND_SCHEMA}。"]
    problems = []
    if not isinstance(data.get("name"), str) or not _NAME.match(data.get("name") or ""):
        problems.append("后端 name 不合格。")
    if not isinstance(data.get("title"), str):
        problems.append("后端 title 必填。")
    return problems


# ---------- 发现 ----------

class Pack:
    def __init__(self, manifest: dict, folder: str, builtin: bool):
        self.manifest = manifest
        self.folder = folder
        self.builtin = builtin

    @property
    def name(self) -> str:
        return self.manifest["name"]

    def declared(self) -> set:
        return {key for key, value in self.manifest["permissions"].items() if value is True}

    def grant_record(self) -> dict:
        try:
            with open(os.path.join(self.folder, GRANTS), encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def grant_state(self) -> str:
        """ok / missing（没有授权记录）/ outdated（12.D 之前装的，没有指纹）/ changed（装好后包被改过）。"""
        if self.builtin:
            return "ok"
        record = self.grant_record()
        if not record:
            return "missing"
        if not record.get("digest"):
            return "outdated"
        if record.get("digest") != pack_digest(self.folder):
            return "changed"
        from services.tools import policy

        if not policy.grant_ok(self.name, record.get("policy")):
            return "policy"
        return "ok"

    def granted(self) -> set:
        if self.builtin:
            return self.declared()
        if self.grant_state() != "ok":
            return set()
        perms = self.grant_record().get("permissions") or []
        return {p for p in perms if p in PERMISSIONS} if isinstance(perms, list) else set()

    def effective(self) -> set:
        """生效权限 = 清单声明 ∩ 授权记录。沙箱只按这个放行。"""
        return self.declared() & self.granted()

    def module_path(self) -> str | None:
        entry = self.manifest["entry"]
        if entry["kind"] not in ("python", "module") and not (_mcp_stdio(self.manifest) and not _mcp_command(self.manifest)):
            return None
        # 代码一律在工具自己的目录里（内置 python 工具也是，#89）。
        return os.path.normpath(os.path.join(self.folder, entry["module"]))

    @property
    def rating(self) -> str:
        return rating(self.manifest)

    @property
    def content(self) -> dict:
        return dict(self.manifest.get("content") or {})


def pack_digest(folder: str) -> str:
    """包内容指纹：除授权记录、缓存和点文件以外所有文件的相对路径和字节。装好后改了任何文件（包括 tool.json）都会变。"""
    digest = hashlib.sha256()
    for base, dirs, files in os.walk(folder):
        dirs[:] = sorted(d for d in dirs if d not in _export_ignore(base, dirs))
        for filename in sorted(files):
            if filename in _export_ignore(base, [filename]):
                continue
            full = os.path.join(base, filename)
            digest.update(os.path.relpath(full, folder).replace(os.sep, "/").encode("utf-8") + b"\0")
            with open(full, "rb") as handle:
                digest.update(hashlib.sha256(handle.read()).digest())
    return digest.hexdigest()


def _read(path: str):
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def backends() -> dict:
    found = {}
    if not os.path.isdir(BACKENDS):
        return found
    for entry in sorted(os.listdir(BACKENDS)):
        if not entry.endswith(".json"):
            continue
        data = _read(os.path.join(BACKENDS, entry))
        problems = validate_backend(data)
        if problems:
            raise PackError("invalid_backend", f"{entry}：{'；'.join(problems)}")
        found[data["name"]] = data
    return found


def _scan(folder: str, builtin: bool) -> list[Pack]:
    packs = []
    if not os.path.isdir(folder):
        return packs
    for entry in sorted(os.listdir(folder)):
        path = os.path.join(folder, entry, MANIFEST)
        if entry.startswith((".", "_")) or not os.path.isfile(path):
            continue
        try:
            data = _read(path)
        except ValueError as exc:
            raise PackError("invalid_manifest", f"{path} 不是合法 JSON：{exc}") from exc
        problems = validate_manifest(data, builtin=builtin)
        if problems:
            raise PackError("invalid_manifest", f"{entry}：{'；'.join(problems)}", problems)
        if data["name"] != entry:
            raise PackError("invalid_manifest", f"{entry}：目录名要和 name 一致。")
        problem = entry_problem(os.path.join(folder, entry), data, builtin)
        if problem:
            raise PackError("invalid_manifest", f"{entry}：{problem}", [problem])
        packs.append(Pack(data, os.path.join(folder, entry), builtin))
    return packs


def discover() -> list[Pack]:
    """内置 + 已安装。名字不能重复，也不能和后端重名。"""
    packs = _scan(BUILTIN, True) + _scan(installed_dir(), False)
    seen = set(backends())
    for pack in packs:
        if pack.name in seen:
            raise PackError("duplicate_tool", f"工具 {pack.name} 重名了。")
        seen.add(pack.name)
    packs.sort(key=lambda p: (p.manifest.get("order", 1000), p.name))
    return packs


def find(name: str) -> Pack | None:
    for pack in discover():
        if pack.name == name:
            return pack
    return None


def find_tool(name: str) -> Pack | None:
    """按工具名找：普通工具就是它的包；MCP 远端工具（<包名>__<工具名>）给一个只读的派生 Pack，
    清单是宿主按启用记录生成的（confirm=always、mutating=true），授权仍看服务端包本身。没启用或摘要变了返回 None。"""
    pack = find(name)
    if pack is not None or not isinstance(name, str) or MCP_SEPARATOR not in name:
        return pack
    server = find(name.split(MCP_SEPARATOR, 1)[0])
    if not is_mcp(server):
        return None
    from services.tools import mcp_client

    return mcp_client.tool_pack(server, name)


# ---------- 运行时检查 ----------

def config_for(pack: Pack) -> dict:
    values = {f["name"]: f["default"] for f in pack.manifest.get("config") or []}
    if callable(CONFIG_SOURCE):
        try:
            values.update(CONFIG_SOURCE(pack.name) or {})
        except KeyError:
            pass
    return values


def missing_dependencies(pack: Pack) -> list[str]:
    requires = pack.manifest.get("requires") or {}
    known = backends()
    missing = [f"后端 {name}" for name in requires.get("backends") or [] if name not in known]
    for module in requires.get("python") or []:
        if importlib.util.find_spec(module) is None:
            missing.append(f"Python 包 {module}")
    return missing


def denied_permissions(pack: Pack) -> list[str]:
    return sorted(pack.declared() - pack.granted())


GRANT_TEXT = {
    "missing": "没有授权记录，请重新安装并确认权限。",
    "outdated": "这个包是旧版本装的，授权没有绑定包内容，请重新安装并确认权限。",
    "changed": "装好以后包里的文件被改过，授权作废，请重新安装并确认权限。",
    "policy": "安全策略变了，请重新安装并确认放宽项。",
}


def needed_permissions(pack: Pack) -> set:
    """内置工具实际要用的权限（名单里写死）。第三方包的需要就是它声明的。"""
    if pack.builtin:
        return set(HOST_TOOLS.get(pack.name, BUILTIN_PYTHON.get(pack.name, frozenset({"__unlisted__"}))))
    return pack.declared()


def authorize(pack: Pack) -> dict | None:
    """12.D 运行时二次核对：要用的权限 ⊆ 清单声明 ⊆ 授权记录，授权绑定的包内容没变。不过关返回 permission_denied。"""
    state = pack.grant_state()
    if state != "ok":
        return {"ok": False, "tool": pack.name, "executed": False,
                "error": {"code": "permission_denied", "message": GRANT_TEXT[state], "grant": state}}
    needed = needed_permissions(pack)
    over = sorted(needed - pack.declared())
    if over:
        return {"ok": False, "tool": pack.name, "executed": False,
                "error": {"code": "permission_denied",
                          "message": f"清单没有声明 {'、'.join(over)}，不能执行。", "denied": over}}
    denied = denied_permissions(pack)
    if denied:
        return {"ok": False, "tool": pack.name, "executed": False,
                "error": {"code": "permission_denied", "message": f"没有授权：{'、'.join(denied)}。", "denied": denied}}
    return None


def review(data: dict, code: bool = False, panel: list | None = None) -> dict:
    """安装前的权限审阅：每个权限的白话说明和风险，加上沙箱会怎样限制它。
    #86：包含代码、成人分级也各是一项，要单独勾选（permission 分别是 code / rating_adult）。"""
    perms = data.get("permissions") if isinstance(data.get("permissions"), dict) else {}
    wanted = sorted(k for k, v in perms.items() if v is True and k in PERMISSIONS)
    items = []
    for key in wanted:
        label, risk, effect = PERMISSION_REVIEW[key]
        if key == "ui" and panel:
            effect += " 面板文件：" + "、".join(f"{p['file']}（{p['bytes']} 字节，sha256 {p['sha256'][:12]}…）" for p in panel) + "。"
        items.append({"permission": key, "label": label, "risk": risk, "effect": effect})
    if code:
        module = ((data.get("entry") or {}).get("module")) or "（包里的 .py 文件）"
        items.append({"permission": ACCEPT_CODE, "label": "包含代码", "risk": "high",
                      "effect": f"会运行包里的 Python 代码（{module}）。第三方代码只在沙箱子进程里跑，"
                                "但它能决定这个工具产出的文字；只装你信任来源的包。"})
    if rating(data) == "adult":
        content = data.get("content") or {}
        items.append({"permission": ACCEPT_ADULT, "label": f"成人分级（{content.get('label') or 'adult'}）", "risk": "high",
                      "effect": f"这个工具会产出成人内容（{content.get('min_age')} 岁以上）。只能用本机 ComfyUI 出图，"
                                "结果标记为成人内容；每次使用还要再确认。宿主强制：不能画未成年或像未成年的角色、"
                                "校服/学生、幼态体型，不能参考真人或版权角色，不能发给第三方出图服务。"
                                + (" 作者说明：" + str(content.get("confirm")) if content.get("confirm") else "")})
    denied = [PERMISSION_REVIEW[k][0] for k in PERMISSIONS if k not in wanted and k not in ("send_local_to_model", "ui")]
    out = {"permissions": items, "not_granted": denied, "sandbox": list(SANDBOX_FACTS), "mode": "subprocess"}
    # 12.E：联网 / 读本地内容的包每次调用都弹确认，同一轮里也不复用上一次的同意。
    out["confirm_every_call"] = _sensitive(data)
    entry = data.get("entry") if isinstance(data.get("entry"), dict) else {}
    if entry.get("kind") == "mcp":
        from services.tools import mcp_client, policy

        out["confirm_every_call"] = policy.resolve(data.get("name") if isinstance(data.get("name"), str) else None)["confirm_every_call"]
        out["mcp"] = mcp_client.review_facts(entry)
        if entry.get("transport") == "http":
            out["mode"] = "host_http"
    from services.tools import policy as tool_policy

    pack_name = data.get("name") if isinstance(data.get("name"), str) else None
    for item in tool_policy.relaxations(pack_name):
        items.append({"permission": item["permission"], "label": item["label"], "risk": "high", "effect": item["effect"]})
    declared = library_declaration(data)
    if declared:
        for name in declared["panel_ops"]:
            effect = "面板可以调用这个库操作。"
            if name == "assets":
                effect = "面板可以请求模型名和 LoRA 名。由宿主直接列出，不起沙箱，相对路径（含子目录）保留。"
            items.append({"permission": "library.panel:" + name, "label": "面板库操作 " + name, "risk": "medium",
                          "effect": effect})
        for name in declared["host_ops"]:
            items.append({"permission": "library.host:" + name, "label": "仅宿主库操作 " + name, "risk": "medium",
                          "effect": "面板不能调用。出图结束时由宿主调用，用来把图片写回这个工具自己的库。"})
        for name in declared["protocol_ops"]:
            items.append({"permission": "library.protocol:" + name, "label": "协议提供 " + name, "risk": "medium",
                          "effect": "其他工具可以经宿主协议调用这项能力。运行时只认授权记录里的 protocol_ops。像素和路径不进调用方沙箱。"})
    protocol = protocol_declaration(data)
    if protocol:
        for name in protocol["calls"]:
            items.append({"permission": "protocol.call:" + name, "label": "协议调用 " + name, "risk": "medium",
                          "effect": "这个工具可以经宿主协议调用这项能力。不因此获得联网，也不能读另一个工具的库文件。"})
        for name in protocol.get("handoff_calls") or []:
            items.append({"permission": "protocol.handoff:" + name, "label": "协议交接 " + name, "risk": "medium",
                          "effect": "这个工具可以经宿主把这项调用交给另一个工具。沙箱不直接调用对方，也不因此获得联网。"})
        for name in protocol["resources"]:
            items.append({"permission": "protocol.resource:" + name, "label": "协议资源 " + name, "risk": "medium",
                          "effect": "勾选这一类宿主资源后，面板响应可以带上对应内容。不再逐次确认，但每次仍记审计。没有勾选的种类仍只有句柄。"})
    return out


def gate(pack: Pack) -> dict | None:
    """调用前的依赖和权限检查。返回 None 表示放行；否则是带稳定错误码的结果。"""
    missing = missing_dependencies(pack)
    if missing:
        return {"ok": False, "tool": pack.name, "executed": False,
                "error": {"code": "dependency_missing", "message": f"缺少依赖：{'、'.join(missing)}。", "missing": missing}}
    return authorize(pack)


def needs_confirm(pack: Pack, arguments=None) -> bool:
    # 12.E：敏感工具不论清单写了什么都要确认（校验已经拒绝了别的写法，这里是第二道）。
    if sensitive(pack):
        return True
    policy = pack.manifest["confirm"]
    if policy == "always":
        return True
    if policy == "never":
        return False
    if not isinstance(arguments, dict):
        return True
    return any(key in arguments for key in pack.manifest.get("confirm_args") or [])


def load_module(pack: Pack):
    """只装载内置工具的模块。第三方包的代码一律不进宿主进程（12.D），由 services/tools/sandbox.py 在子进程里跑。"""
    if not pack.builtin:
        raise PackError("sandbox_required", f"{pack.name} 是第三方工具包，只能在沙箱子进程里运行。")
    path = pack.module_path()
    if not path or not os.path.isfile(path):
        raise PackError("dependency_missing", f"{pack.name} 的入口文件不存在。")
    key = (path, os.path.getmtime(path))
    if key in _modules:
        return _modules[key]
    # 每个内置工具的入口都叫 tool.py，模块名按工具名区分，免得互相覆盖。
    full_name = f"_mas_builtin_tool_{pack.name}"
    if full_name in sys.modules:
        loaded = sys.modules[full_name]
    else:
        spec = importlib.util.spec_from_file_location(full_name, path)
        if spec is None or spec.loader is None:
            raise PackError("invalid_manifest", f"无法装载 {path}。")
        loaded = importlib.util.module_from_spec(spec)
        sys.modules[full_name] = loaded
        try:
            spec.loader.exec_module(loaded)
        except Exception:
            sys.modules.pop(full_name, None)
            raise
    _modules[key] = loaded
    return loaded


def resolve_parameters(pack: Pack) -> dict | None:
    params = pack.manifest.get("parameters")
    if params is None:
        return None
    sources = pack.manifest.get("parameter_sources") or {}
    if not sources:
        return params
    params = json.loads(json.dumps(params))
    for key, source in sources.items():
        if source == "comfyui.styles":
            from services.tools._support import load_styles

            styles = sorted(load_styles())
            if styles:
                params["properties"][key]["enum"] = styles
            else:
                params["properties"].pop(key, None)
    return params


# ---------- 安装 / 卸载 / 导出 ----------

LEGACY_TEXT = "预设包（pack.json）已不再支持：请改成工具包（tool.json + 工具目录里的 .py，见 docs/tool-code-contract.md）。"


def _unpack(source: str) -> tuple[str, str | None]:
    """source 是目录或 .zip。返回（包目录, 需要清理的临时目录）。"""
    manifest = MANIFEST
    if os.path.isdir(source):
        return source, None
    if os.path.isfile(source) and source.lower().endswith(".zip"):
        temp = tempfile.mkdtemp(prefix="toolpack-")
        try:
            with zipfile.ZipFile(source) as archive:
                for info in archive.infolist():
                    target = os.path.normpath(os.path.join(temp, info.filename))
                    if not target.startswith(temp + os.sep) and target != temp:
                        raise PackError("invalid_package", "压缩包里有越界路径。")
                archive.extractall(temp)
        except zipfile.BadZipFile as exc:
            shutil.rmtree(temp, ignore_errors=True)
            raise PackError("invalid_package", "不是合法的 .zip 文件。") from exc
        except PackError:
            shutil.rmtree(temp, ignore_errors=True)
            raise
        if os.path.isfile(os.path.join(temp, manifest)):
            return temp, temp
        inner = [d for d in os.listdir(temp) if os.path.isfile(os.path.join(temp, d, manifest))]
        if len(inner) == 1:
            return os.path.join(temp, inner[0]), temp
        legacy = os.path.isfile(os.path.join(temp, LEGACY_PRESET)) or any(
            os.path.isfile(os.path.join(temp, d, LEGACY_PRESET)) for d in os.listdir(temp))
        shutil.rmtree(temp, ignore_errors=True)
        if legacy:
            raise PackError("preset_pack_unsupported", LEGACY_TEXT)
        raise PackError("invalid_package", f"压缩包里找不到 {manifest}。")
    raise PackError("invalid_package", "要给一个工具包目录或 .zip 文件。")


def inspect(source: str) -> dict:
    """装之前看一眼：清单摘要、要的权限、缺的依赖、问题。"""
    folder, temp = _unpack(source)
    try:
        path = os.path.join(folder, MANIFEST)
        if not os.path.isfile(path):
            if os.path.isfile(os.path.join(folder, LEGACY_PRESET)):
                raise PackError("preset_pack_unsupported", LEGACY_TEXT)
            raise PackError("invalid_package", "目录里没有 tool.json。")
        try:
            data = _read(path)
        except ValueError as exc:
            raise PackError("invalid_manifest", f"tool.json 不是合法 JSON：{exc}") from exc
        if not isinstance(data, dict):
            raise PackError("invalid_manifest", "清单必须是 JSON 对象。")
        problems = validate_manifest(data)
        panel = []
        if not problems:
            problem = entry_problem(folder, data)
            if problem:
                problems.append(problem)
            else:
                from services.tools import policy as tool_policy

                problems.extend(tool_policy.manifest_problems(data))
                panel = panel_listing(folder, data)
        permissions = sorted(k for k, v in (data.get("permissions") or {}).items() if v is True) \
            if isinstance(data, dict) and isinstance(data.get("permissions"), dict) else []
        code = isinstance(data, dict) and has_code(folder, data)
        level = rating(data) if isinstance(data, dict) else "general"
        content = data.get("content") if isinstance(data, dict) and isinstance(data.get("content"), dict) else {}
        from services.tools import policy as tool_policy

        relaxed = [item["permission"] for item in tool_policy.relaxations(data.get("name"))] \
            if isinstance(data, dict) and isinstance(data.get("name"), str) else []
        declared = library_declaration(data) if isinstance(data, dict) else None
        library_accept = []
        if declared:
            library_accept = ["library.panel:" + name for name in declared["panel_ops"]]
            library_accept += ["library.host:" + name for name in declared["host_ops"]]
            library_accept += ["library.protocol:" + name for name in declared["protocol_ops"]]
        protocol = protocol_declaration(data) if isinstance(data, dict) else None
        protocol_accept = []
        if protocol:
            protocol_accept = ["protocol.call:" + name for name in protocol["calls"]]
            protocol_accept += ["protocol.handoff:" + name for name in protocol.get("handoff_calls") or []]
            protocol_accept += ["protocol.resource:" + name for name in protocol["resources"]]
        accept = sorted(permissions + ([ACCEPT_CODE] if code else []) + ([ACCEPT_ADULT] if level == "adult" else [])
                        + relaxed + library_accept + protocol_accept)
        summary = {"name": data.get("name"), "version": data.get("version"), "description": data.get("description"),
                   "permissions": permissions, "code": code, "rating": level,
                   "min_age": content.get("min_age"), "label": content.get("label"), "confirm": content.get("confirm"),
                   "accept": accept, "ui": data.get("ui") if isinstance(data.get("ui"), dict) else {},
                   "target": os.path.join(installed_dir(), str(data.get("name") or "")),
                   "requires": data.get("requires") or {}, "problems": problems,
                   "panel": panel,
                   "review": review(data, code=code, panel=panel) if isinstance(data, dict) else None}
        if not problems:
            if find(data["name"]) is not None and not os.path.isdir(os.path.join(installed_dir(), data["name"])):
                summary["problems"] = problems = ["和内置工具重名。"]
            elif data["name"] in backends():
                summary["problems"] = problems = ["和后端重名。"]
            else:
                pack = Pack(data, folder, False)
                summary["missing"] = missing_dependencies(pack)
        return summary
    finally:
        if temp:
            shutil.rmtree(temp, ignore_errors=True)


def install(source: str, accept_permissions) -> dict:
    """复制到 installed_dir()（默认仓库的 toolpacks/installed/，已被 .gitignore 忽略）。
    accept_permissions 必须正好列出 inspect 给的 accept：清单要的权限，加上 "code"（包里有代码）
    和 "rating_adult"（content.rating=adult）。少一项、多一项都不装。"""
    summary = inspect(source)
    if summary["problems"]:
        raise PackError("invalid_manifest", "工具包不合格：" + "；".join(summary["problems"]), summary["problems"])
    wanted = summary["accept"]
    given = sorted(set(accept_permissions)) if isinstance(accept_permissions, list) else None
    if given != wanted:
        given = given or []
        if summary["code"] and ACCEPT_CODE not in given:
            raise PackError("code_not_accepted", "这个工具包含代码（.py），安装前要勾选确认「包含代码」。")
        if summary["rating"] == "adult" and ACCEPT_ADULT not in given:
            raise PackError("rating_not_accepted",
                            f"这个工具声明了成人分级（rating=adult，{summary.get('min_age')} 岁以上），安装前要勾选确认。")
        missing_policy = [item for item in wanted if item.startswith("policy:") and item not in given]
        if missing_policy:
            raise PackError("policy_not_accepted", "安装前要确认放宽的安全策略：" + "、".join(missing_policy) + "。")
        missing_library = [item for item in wanted if item.startswith("library.") and item not in given]
        if missing_library:
            raise PackError("library_not_accepted", "安装前要确认库操作。重新安装也要逐项勾选，不能跳过审阅。")
        missing_protocol = [item for item in wanted if item.startswith("protocol.") and item not in given]
        if missing_protocol:
            raise PackError("protocol_not_accepted", "安装前要确认协议操作。重新安装也要逐项勾选，不能跳过审阅。")
        perms = summary["permissions"]
        raise PackError("permission_not_accepted", f"安装前要确认权限：{'、'.join(perms) or '无'}。")
    folder, temp = _unpack(source)
    try:
        target = os.path.join(installed_dir(), summary["name"])
        os.makedirs(installed_dir(), exist_ok=True)
        staging = target + ".installing"
        shutil.rmtree(staging, ignore_errors=True)
        shutil.copytree(folder, staging, ignore=_export_ignore)
        from services.tools import policy as tool_policy

        record = {"schema": GRANT_SCHEMA, "permissions": summary["permissions"], "version": summary["version"],
                  "code": summary["code"], "rating": summary["rating"], "digest": pack_digest(staging),
                  "policy": tool_policy.fingerprint(summary["name"]),
                  "source": source if isinstance(source, str) else ""}
        # 运行时白名单只认这里的副本。之后改 tool.json 不会自动多出操作，要重新安装。
        manifest_path = os.path.join(staging, MANIFEST)
        try:
            staged_manifest = _read(manifest_path)
        except (OSError, ValueError):
            staged_manifest = None
        declared = library_declaration(staged_manifest) if isinstance(staged_manifest, dict) else None
        if declared:
            stored_library = {"panel_ops": list(declared["panel_ops"]), "host_ops": list(declared["host_ops"])}
            raw_library = staged_manifest.get("library") if isinstance(staged_manifest, dict) else None
            if isinstance(raw_library, dict) and "protocol_ops" in raw_library:
                stored_library["protocol_ops"] = list(declared["protocol_ops"])
            record["library"] = stored_library
        protocol = protocol_declaration(staged_manifest) if isinstance(staged_manifest, dict) else None
        if protocol and (
            protocol["calls"] or protocol["resources"] or protocol.get("handoff_calls") or protocol.get("provider")
        ):
            stored_protocol = {}
            if protocol["calls"]:
                stored_protocol["calls"] = list(protocol["calls"])
            if protocol["resources"]:
                stored_protocol["resources"] = list(protocol["resources"])
            if protocol.get("handoff_calls"):
                stored_protocol["handoff_calls"] = list(protocol["handoff_calls"])
            if protocol.get("handoff_provider"):
                stored_protocol["handoff_provider"] = protocol["handoff_provider"]
            if protocol.get("provider"):
                stored_protocol["provider"] = protocol["provider"]
            record["protocol"] = stored_protocol
        tool_policy.audit(summary["name"])
        with open(os.path.join(staging, GRANTS), "w", encoding="utf-8") as handle:
            json.dump(record, handle)
        shutil.rmtree(target, ignore_errors=True)
        os.replace(staging, target)
    finally:
        if temp:
            shutil.rmtree(temp, ignore_errors=True)
    return summary


def uninstall(name: str) -> None:
    pack = find(name)
    if pack is None:
        raise PackError("not_found", "没有这个工具。")
    if pack.builtin:
        raise PackError("builtin_tool", "内置工具不能卸载。")
    shutil.rmtree(pack.folder)


def _export_ignore(_folder, names):
    return [n for n in names if n.startswith(".") or n in ("__pycache__", "tools.json") or n.endswith(".pyc")]


def export(name: str) -> bytes:
    """打成 zip：只有清单和代码，没有授权记录、配置和密钥。"""
    pack = find(name)
    if pack is None:
        raise PackError("not_found", "没有这个工具。")
    if pack.builtin:
        raise PackError("not_exportable", "内置工具依赖本仓库代码，不导出。")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for base, dirs, files in os.walk(pack.folder):
            dirs[:] = [d for d in dirs if d not in _export_ignore(base, dirs)]
            for filename in files:
                if filename in _export_ignore(base, [filename]):
                    continue
                full = os.path.join(base, filename)
                archive.write(full, os.path.join(name, os.path.relpath(full, pack.folder)))
    return buffer.getvalue()


def summary(pack: Pack) -> dict:
    m = pack.manifest
    return {
        "name": pack.name, "version": m["version"], "description": m["description"],
        "builtin": pack.builtin, "exposed": m.get("parameters") is not None,
        "mutating": m["mutating"], "confirm": m["confirm"], "entry": m["entry"]["kind"],
        "sensitive": sensitive(pack),
        "permissions": sorted(k for k, v in m["permissions"].items() if v),
        "denied": denied_permissions(pack), "missing": missing_dependencies(pack),
        "backends": list((m.get("requires") or {}).get("backends") or []),
        "configurable": bool(m.get("config")),
        "sandbox": "host" if pack.builtin else "subprocess",
        "grant": pack.grant_state(),
        "rating": pack.rating,
        "form": bool((m.get("ui") or {}).get("form")),
        "code": (m["entry"]["kind"] in ("python", "module") or _mcp_stdio(m)) and not pack.builtin,
        **({"mcp": _mcp_summary(pack)} if is_mcp(pack) else {}),
    }


def _mcp_summary(pack: Pack) -> dict:
    from services.tools import mcp_client

    return mcp_client.summary(pack)
