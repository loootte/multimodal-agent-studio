"""一次回答。纯文字不调用 ComfyUI。

本地内容由专用工具收集。正文和文件字节留在本机会话。
出图只把文字句柄注入已有的 generate_image。文件句柄不提交。
页面断开后仍写完这一次。停止只置位，并取消已经提交的那一次出图，
不从这条线程关模型连接。
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import sys
import threading
import time

import content_guard
import module_tools
import image_run
import character_png
import memory_api
import schedule_api
import skill_page
import store
from packages.contracts.events import (
    EVENT_ARTIFACT,
    EVENT_CONTENT_REQUEST,
    EVENT_ERROR,
    EVENT_MESSAGE_COMPLETED,
    EVENT_MESSAGE_DELTA,
    EVENT_PROGRESS,
    EVENT_RUN_FAILED,
    EVENT_RUN_STARTED,
    EVENT_RUNTIME_STEP,
    EVENT_TOOL_CALL,
    EVENT_TOOL_CONFIRM,
    EVENT_TOOL_REQUESTED,
    HUMAN,
    PLANNING_EVENTS,
    RETRYABLE,
    TERMINAL_EVENTS,
)
from services import telemetry
from services.gateway import GatewayError, egress, stream as gateway_stream
from services.runtime import execute_tool, traces_for, validate_arguments
from services.runtime.tools import authorize as authorize_tool, confirm_every_call, egress_preview, tool_mutates
from services.runtime.budget import Budget
from services.runtime.loop import run as runtime_run
from services.runtime.skills import catalog_suffix
from services.runtime import agents
try:
    from services.runtime import disclose as disclose_mod
except ImportError:
    class _DiscloseMissing:
        """基线树引用了尚未入库的 disclose。没有该模块时不打开本地正文，完成消息按原文返回。"""

        ACK_FULL = "disclose_full"
        TOOL = "disclose_local_text"
        MODES = ("redacted", "full")
        PURPOSES = ("answer",)

        @staticmethod
        def reverse(text, _alias):
            return text or ""

        @staticmethod
        def apply(_text, _mode):
            return "", {}

        @staticmethod
        def allowed_texts(_result):
            return []

        @staticmethod
        def public_result(**_kwargs):
            return {
                "ok": False,
                "tool": "disclose_local_text",
                "error": {"code": "tool_error", "message": "这个功能还不可用。"},
            }

    disclose_mod = _DiscloseMissing()
from services.runtime import injection
from store import StoreError, new_id

SYSTEM = (
    "你是一个有帮助的助手。用用户使用的语言回答。"
    "这一轮用户消息里已经带上的图片附件，你可以直接看图回答。"
    "用户要识别、描述图片，或根据图片编写提示词时，直接写出文字。"
    "不要为此调用 accept_local_content，也不要调用 generate_image。"
    "accept_local_content 会在用户本机界面弹出一个输入框，用户在框里输入，正文不经过你，你只拿到句柄。"
    "用户要留下、附上、引用本机内容，或者要出图但还没有可用的提示词句柄时，直接调用它。"
    "绝不要让用户把提示词贴到聊天里，也不要说“请把提示词发给我”。"
    "出图收提示词时 purpose 填 image_prompt，kind 填 text；只留存时填 keep。不要填写正文、字节、路径或文件名。"
    "用户提交后你只会收到句柄、种类和大小。"
    "查看本会话内容调用 list_local_content。丢掉一枚句柄调用 forget_local_content。"
    "检索本会话附件、本地内容和生成结果调用 retrieve_local，传入 query。结果带来源标识和可打开的地址，没有正文。"
    "需要看见本地文字时调用 disclose_local_text，传入 content_handle；默认 mode=redacted。"
    "每次打开都要用户确认。未确认时你看不到正文。文件句柄不能用这个工具。"
    "只读演示查询调用 lookup_demo，传入 topic。"
    "要用文字句柄出图时，再调用 generate_image。一次调用只生成一张。"
    "请求意味着多张图片时（不管有没有写出数字），第一步就调用 plan_images 报出总张数，"
    "顺序是 plan_images → （没有提示词句柄时）accept_local_content → 逐张 generate_image，直到做完计划的张数。只要一张时可以不调 plan_images。"
    "出图请求不要先追问细节：用户没说要变体时，默认每张用同一个提示词句柄、不同 seed。直接调用工具，不要只回复文字。"
    "已经留下的本地提示词直接用句柄，不要再收集正文，也不要填写画面描述。文件句柄不能出图。"
    "不要编造工作流。没有成片之前，不要说图片已经生成。"
    "提示词来源由你按用户的话判断（详见 image-gen 技能）：用户明确要直接用聊天里的文字时，"
    "调用 stage_prompt（source=chat，visible_prompt 填那段原话）；用户要你写、优化、扩写提示词时，"
    "写好后调用 stage_prompt（source=model）；拿到句柄后再 generate_image。用户没这么说时仍走本地提示词（accept_local_content）。"
    "出图后端：用户要第三方、云端或在线模型出图时 generate_image 的 backend 填 remote；否则不填，用本机 ComfyUI。"
    "张数只用 plan_images 报，不说时默认一张。说不清用哪种来源或后端时，按默认做并在回复里说明，或先用一句话确认。"
    "用户要画一个角色/人物（说到性别、年龄、人种、体型、发型、发色、瞳色、服装、姿势、背景、画面风格、参考角色）时，调用 character_image，"
    "只填用户说到的字段，其余用默认值；拿到句柄后再 generate_image（多张先 plan_images）。"
    "用户要从图片里读出嵌入的提示词（ComfyUI / A1111 / EXIF）时，调用 prompt_from_image（不要填任何正文或字节）；"
    "弹出本机选图后你只拿到 content_handle、source、found，看不到提示词正文。用户可在本地资源里改提示词，再 generate_image；"
    "found=false 时再调用 accept_local_content（purpose=image_prompt）让用户手写。"
    "景别/角度/构图、光照、表情、动作场景也是它的字段。"
)
_TASK_LINE = "用户要生成一张图片。请调用 accept_local_content，purpose 填 image_prompt。不要编写画面描述。"
_DRAFT_MARKERS = ("提示词", "内容是", "画面是", "画面：", "画面:")
_CONTENT_WAIT_SEC = 600.0
_SEED = re.compile(r"(?:seed|种子)\s*[:：=]?\s*(\d{1,10})")
_ASPECTS = ("1:1", "16:9", "9:16")
_IMAGE_MARKERS = (
    "生成图",
    "生成一幅",
    "生成一张",
    "再生成",
    "画一",
    "画个",
    "画张",
    "出一张",
    "来一张",
    "做一张",
    "文生图",
    "出图",
)
_VISION_MARKERS = (
    "识别",
    "描述",
    "看这",
    "看看这",
    "这是什么",
    "图里",
    "图中",
    "写提示词",
    "编写提示词",
    "逆向",
)
_SCHEDULE_MARKERS = (
    "连续",
    "用本地提示词",
    "已经留下",
    "已有提示词",
    "已留下",
)
MAX_INPUT = 32000
MAX_MESSAGE = 16000
MAX_TOTAL = 100000
_TAKE_TOOLS = ("accept_local_content", "prompt_from_image", "build_skill_page")
_WEB_TOOLS = (
    "accept_local_content",
    "prompt_from_image",
    "list_local_content",
    "forget_local_content",
    "retrieve_local",
    "disclose_local_text",
    "generate_image",
    "plan_images",
    "build_skill_page",
    "stage_prompt",
    "remember",  # 14.D（#81）长期记忆：只在记忆打开时出现在请求里
    "recall",
    "forget",
    "schedule_create",  # 14.E（#82）定时任务：只在调度打开、单 Agent 文字轮时出现在请求里
    "schedule_list",
    "schedule_update",
    "schedule_delete",
)
_MEMORY_TOOLS = ("remember", "recall", "forget")
_SCHEDULE_TOOLS = ("schedule_create", "schedule_list", "schedule_update", "schedule_delete")
EVENT_AGENT = "agent"
# #101：宿主让网页打开某个内置工具的面板（对话唤起）。只带 tool、content_handle、source、label，没有正文。
EVENT_TOOL_PANEL = "tool.panel"
PROMPT_PICK_ATTEMPTS = 3  # #101：一次读图最多让用户选几张（第一张 + 换图两次）
PROMPT_PICK_HINT = "请选择带有嵌入提示词的图片（PNG / JPEG / WebP）。图片只在本机解析，模型只看到句柄。"
PROMPT_PICK_RETRY_HINT = "这张图里没有可读的嵌入提示词（ComfyUI / A1111 元数据）。请换一张图，或点「取消」。图片只在本机解析。"
PROMPT_PICK_STOPPED = "好的，已停止读图：刚才选的图片里没有可读的嵌入提示词。换一张带 ComfyUI / A1111 元数据的图再让我读，或直接描述想要的画面都可以。"
PROMPT_PICK_GAVE_UP = "这几张图里都没有可读的嵌入提示词。可以换一张带 ComfyUI / A1111 元数据的图再让我读，或直接描述想要的画面。"
PROMPT_PANEL_READY = "已读出图片里的正向提示词，并在本机打开了编辑面板：改好后可以直接「出图」或「保存」。没看到面板的话，点这条消息下方的「编辑提示词」按钮。提示词正文只留在本机。"
_AGENT_PUBLIC = ("run_id", "parent_run_id", "agent", "role", "model", "depth", "status", "ms", "steps", "summary")


_SKILL_MARKERS = ("等距", "等轴测", "isometric")
# 隐私闸门：默认把出图请求的聊天正文当本地提示词，不让对话模型看到。
# 只有用户明说要模型参与提示词（1.1/1.2）或要第三方出图时才放行给模型；来源、后端、张数仍由模型决定。
_OPEN_MARKERS = (
    "优化提示词", "优化一下提示词", "润色", "扩写", "帮我写提示词", "帮我写个提示词", "你来写提示词", "写个提示词",
    "直接用这句", "直接用这段", "原样", "按原话", "用我刚才说的", "用刚才说的", "用上面说的", "就用这句话",
    "角色", "人物立绘", "character",
    "第三方", "云端", "在线模型", "远程模型", "openai", "dall-e", "dall·e", "gpt-image",
)
EVENT_IMAGE_CONFIG = "image_config"
_SOURCE_LABEL = {"chat": "聊天原文（1.1）", "model": "模型撰写（1.2）", "local": "本地提示词（1.3，模型只见句柄）"}
_HINTS = {
    "comfyui_error": "确认本机 ComfyUI 已启动、地址正确（设置 → 工具 → comfyui），或改用第三方出图。",
    "invalid_tool_call": "换一个本会话的文字句柄，或重新输入提示词。",
    "handle_not_found": "换一个本会话的文字句柄（list_local_content 能列出），或重新输入提示词。",
    "handle_expired": "这枚句柄已过期或被撤销：请调用 accept_local_content 重新收下内容，或在资源面板「复用」这条内容换一枚新句柄。",
    "handle_forbidden": "出图要用 purpose=image_prompt 的句柄；keep 只存不用。需要时调用 accept_local_content（purpose=image_prompt）。",
    "user_declined": "你没有同意打开这段本地文字，正文没有发给模型。",
}
# 工作流校验失败说明 ComfyUI 已经连上，不能再建议「确认已启动」。
_WORKFLOW_VALIDATION_HINT = "这是工作流校验失败，不是没连上 ComfyUI。核对模型或 LoRA 名是否和本机列表里的原始项完全一致。"


def _comfy_hint(code: str, message: str) -> str | None:
    """按错误码选给出图失败的建议。

    职责：``Prompt outputs failed validation`` / ``Value not in list`` 用校验提示。
    其它 ``comfyui_error`` 仍提示确认本机 ComfyUI 已启动。
    参数：``code`` 是错误码；``message`` 是已经给用户看的说明。
    返回值：建议文字。没有对应建议时为 None。
    副作用：无。
    """
    if code == "comfyui_error" and (
        "Prompt outputs failed validation" in message or "Value not in list" in message
    ):
        return _WORKFLOW_VALIDATION_HINT
    return _HINTS.get(code)
_HANDLE_CODES = ("handle_not_found", "handle_expired", "handle_forbidden")


class RequestError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message





class Run:
    def __init__(self, session_id: str, message_id: str):
        self.run_id = new_id("r_")
        self.session_id = session_id
        self.message_id = message_id
        self.events: list[dict] = []
        self.cancel = threading.Event()
        self.done = threading.Event()
        self.cond = threading.Condition()
        self._state_lock = threading.Lock()
        self.prompt_id: str | None = None
        self.comfy_base: str | None = None
        self._progress_key: tuple | None = None
        self._content_ready = threading.Event()
        self._content_lock = threading.Lock()
        self._content_value: dict | None = None
        self._expect_kind = "text"
        self.waiting_content = False
        self._confirm_ready = threading.Event()
        self._confirm_lock = threading.Lock()
        self._confirm_value: bool | str | None = None
        self._confirm_requires: str | None = None
        self.waiting_confirm = False
        self.confirm_timed_out = False
        # 14.E：定时任务那一轮的上下文（任务编号、句柄、张数、预算、确认超时）；普通对话是 None。
        self.job: dict | None = None
        self._stop_code: str | None = None
        # 15.C：本轮已确认披露的文本（出口检查白名单）和可逆占位符映射（只在本机）。
        self._disclosed_texts: list[str] = []
        self._disclose_alias: dict[str, str] = {}

    def begin_content_wait(self, kind: str = "text") -> None:
        self._content_ready.clear()
        with self._content_lock:
            self._content_value = None
            self._expect_kind = "file" if kind == "file" else "text"
            self.waiting_content = True

    def offer(self, kind: str, payload: dict) -> str:
        with self._content_lock:
            if not self.waiting_content or self.cancel.is_set():
                return "not_waiting"
            if kind != self._expect_kind:
                return "kind"
            self._content_value = payload
            self.waiting_content = False
        self._content_ready.set()
        return "ok"

    def wait_content(self, timeout: float = _CONTENT_WAIT_SEC) -> dict | None:
        if self.cancel.is_set():
            with self._content_lock:
                self.waiting_content = False
            return None
        signaled = self._content_ready.wait(timeout)
        with self._content_lock:
            self.waiting_content = False
            if self.cancel.is_set() or not signaled:
                return None
            return self._content_value

    def begin_confirm_wait(self) -> None:
        self._confirm_ready.clear()
        with self._confirm_lock:
            self._confirm_value = None
            self._confirm_requires = None
            self.waiting_confirm = True

    def require_ack(self, value: str | None) -> None:
        """12.G：当前这张确认卡是高危组合，「确认」要带 acknowledge 才收（卡片推给界面之前设置）。"""
        with self._confirm_lock:
            self._confirm_requires = value or None

    def offer_confirm(self, allowed: bool, acknowledge=None) -> str:
        with self._confirm_lock:
            if not self.waiting_confirm or self.cancel.is_set() or self._confirm_value is not None:
                return "not_waiting"
            if allowed and self._confirm_requires:
                if acknowledge != self._confirm_requires:
                    return "ack_required"  # 运行继续等；界面再确认一次后重新提交
                self._confirm_value = self._confirm_requires
            else:
                self._confirm_value = bool(allowed)
        self._confirm_ready.set()
        return "ok"

    def wait_confirm(self, timeout: float = _CONTENT_WAIT_SEC) -> bool:
        if self.cancel.is_set():
            with self._confirm_lock:
                self.waiting_confirm = False
            return False
        signaled = self._confirm_ready.wait(timeout)
        with self._confirm_lock:
            self.waiting_confirm = False
            self.confirm_timed_out = not signaled and not self.cancel.is_set()
            if self.cancel.is_set() or not signaled:
                return False
            # 高危卡被二次确认时返回 high_risk（运行时据此放行）；其余是布尔值。
            return self._confirm_value if isinstance(self._confirm_value, str) else bool(self._confirm_value)

    def note_comfy(self, prompt_id: str, base: str) -> None:
        with self._state_lock:
            self.prompt_id = prompt_id
            self.comfy_base = base
            late = self.cancel.is_set()
        # 停止刚好落在两张图之间、新一张已经提交时，stop() 取消的是上一张；这里补取消新提交的这张。
        if late:
            try:
                image_run.cancel(base, prompt_id)
            except Exception as exc:
                print(f"chat cancel {type(exc).__name__}", file=sys.stderr)

    def accept_progress(self, key: tuple) -> bool:
        with self._state_lock:
            if self.cancel.is_set() or key == self._progress_key:
                return False
            self._progress_key = key
            return True

    def stop(self) -> None:
        # 不从这条线程关模型套接字。Windows 上那样会和 readline 卡住。
        with self._state_lock:
            self.cancel.set()
            prompt_id = self.prompt_id
            base = self.comfy_base
        with self._content_lock:
            self.waiting_content = False
        self._content_ready.set()
        with self._confirm_lock:
            self.waiting_confirm = False
        self._confirm_ready.set()
        if not prompt_id or not base:
            return
        try:
            image_run.cancel(base, prompt_id)
        except Exception as exc:
            print(f"chat cancel {type(exc).__name__}", file=sys.stderr)

    def push(self, event: dict) -> None:
        with self.cond:
            self.events.append(event)
            if event.get("type") in TERMINAL_EVENTS:
                self.done.set()
            self.cond.notify_all()
        observer = getattr(self, "observer", None)
        if observer is not None:
            try:
                observer(self.run_id, event)  # 13.B 桌面通知：只看事件类型 / 工具名 / 状态
            except Exception:
                pass

    def listen(self, after: int):
        index = max(0, after)
        while True:
            with self.cond:
                while index >= len(self.events) and not self.done.is_set():
                    self.cond.wait(timeout=1.0)
                if index >= len(self.events):
                    return
                event = self.events[index]
                index += 1
            yield event
            if event.get("type") in TERMINAL_EVENTS:
                return


class RunHub:
    def __init__(self):
        self._runs: dict[str, Run] = {}
        self._lock = threading.Lock()
        self.observer = None  # 13.B：桌面壳模式挂 desktop_notify.NotifyHub.observe

    def add(self, run: Run) -> None:
        run.observer = self.observer
        with self._lock:
            self._runs[run.run_id] = run

    def get(self, run_id: str) -> Run | None:
        with self._lock:
            return self._runs.get(run_id)

    def active(self) -> list[Run]:
        """还没结束的运行（用于桌面壳关窗前停止传播）。"""
        with self._lock:
            return [run for run in self._runs.values() if not run.done.is_set()]


def start(app, session_id: str, text, attachments, mode=None, plan=False, approve_plan=None, job=None) -> Run:
    if not isinstance(text, str):
        raise RequestError(400, "invalid_json", "文字需要是字符串。")
    text = text.strip()
    records = _resolve_attachments(app, session_id, attachments)
    if not text and not records:
        raise RequestError(400, "empty", "请输入文字。")
    if len(text) > MAX_INPUT:
        raise RequestError(400, "payload_too_large", HUMAN["payload_too_large"])
    message_id = new_id("m_")
    run = Run(session_id, message_id)
    # 多智能体只在这一轮勾了开关时打开；默认仍是单 Agent（ADR 0005）。
    run.agent_mode = "multi" if mode == "multi" else "single"
    # 14.E：只有调度器（用户点了「开始本次」）会带 job；定时任务一律单 Agent。
    if isinstance(job, dict):
        run.job = job
        run.agent_mode = "single"
    # 14.C（#80）：plan 模式只在这一轮勾了开关时打开；approve_plan 是用户在界面上点「按计划执行」，
    # 只认会话里那条助手消息上真有的 plan.proposed（模型自己放不开执行）。
    run.planning_mode = "plan" if plan is True and not approve_plan else "execute"
    run._approved_plan = None
    if approve_plan is not None:
        from services.runtime import planning

        try:
            current = app.sessions.get(session_id)
        except StoreError as exc:
            raise RequestError(404, "not_found", "找不到这个会话。") from exc
        approved = planning.approved_plan(current.get("messages"), approve_plan) if isinstance(approve_plan, str) else None
        if approved is None:
            raise RequestError(400, "plan_not_found", "找不到要执行的计划。")
        run._approved_plan = approved
    try:
        assistant = app.sessions.append_turn(session_id, text, run.run_id, records)
    except StoreError as exc:
        if exc.message == "busy":
            raise RequestError(409, "busy", "这一会话还在回答，先停止再发送。") from exc
        raise RequestError(404, "not_found", "找不到这个会话。") from exc
    run.message_id = assistant["message_id"]
    app.runs.add(run)
    run.push({
        "type": EVENT_RUN_STARTED,
        "run_id": run.run_id,
        "message_id": run.message_id,
        "session_id": session_id,
    })
    telemetry.record(
        "web.request",
        trace_id=run.run_id,
        method="POST",
        path=f"/api/sessions/{session_id}/messages",
        session_id=session_id,
        message_id=run.message_id,
        modalities=["text"] * bool(text) + sorted({str(item.get("kind") or "file") for item in records}),
    )
    provider = app.provider.resolve()
    problem = None
    if not provider["api_key"]:
        problem = GatewayError("missing_key", HUMAN["missing_key"])
    elif records:
        problem = _modality_problem(provider["model"], records)
    if problem is not None:
        _fail(app, session_id, run.message_id, run, problem, "")
        _log(session_id, provider["model"], "failed", 0.0)
        telemetry.record("run", trace_id=run.run_id, status="failed", ok=False, ms=0, error_code=problem.code)
        return run
    threading.Thread(
        target=_traced_generate,
        args=(app, session_id, run.message_id, run, provider),
        daemon=True,
    ).start()
    return run


def submit_content(app, run_id: str, text) -> dict:
    if not isinstance(text, str):
        raise RequestError(400, "invalid_json", "文字需要是字符串。")
    text = text.strip()
    if not text:
        raise RequestError(400, "empty", "请输入要留在本机的内容。")
    if len(text) > MAX_INPUT:
        raise RequestError(400, "payload_too_large", HUMAN["payload_too_large"])
    return _offer(app, run_id, "text", {"kind": "text", "text": text})


def skip_content(app, run_id: str) -> dict:
    run = app.runs.get(run_id)
    if run is None:
        raise RequestError(409, "not_waiting", "现在没有在等待本地内容。")
    kind = "file" if run._expect_kind == "file" else "text"
    return _offer(app, run_id, kind, {"kind": kind, "skip": True})


def _size_label(limit: int) -> str:
    if limit >= 1024 * 1024:
        return f"{limit // (1024 * 1024)} MB"
    return f"{max(1, limit // 1024)} KB"


def submit_file(app, run_id: str, encoded, media_type) -> dict:
    if not isinstance(encoded, str) or not encoded.strip():
        raise RequestError(400, "empty", "请选择要留在本机的文件。")
    try:
        data = base64.b64decode(encoded, validate=True)
    except ValueError as exc:
        raise RequestError(400, "invalid_json", "文件内容无法读取。") from exc
    if not data:
        raise RequestError(400, "empty", "请选择要留在本机的文件。")
    run = app.runs.get(run_id)
    if run is not None and run.waiting_content and run._expect_kind != "file":
        # 先判种类再判大小：在等文字时交来的文件不该被报成"太大/太长"。
        raise RequestError(400, "invalid_json", "这次要留下的是文字。")
    # #101：读图提示词允许更大的图片（与附件上限对齐）；普通 accept_local_content 文件仍用 MAX_FILE。
    limit = int(getattr(run, "_file_max", 0) or 0) if run is not None else 0
    if limit <= 0:
        limit = store.MAX_FILE
    if len(data) > limit:
        # 说清楚是文件超限（不是"消息太长"），用户可以直接再选一张；运行仍在等待。
        raise RequestError(400, "payload_too_large", f"文件太大了（这里最大 {_size_label(limit)}），请换一个。")
    payload = {"kind": "file", "data": data, "media_type": store.clean_media_type(media_type)}
    return _offer(app, run_id, "file", payload)


def submit_confirm(app, run_id: str, allowed, acknowledge=None) -> dict:
    run = app.runs.get(run_id)
    if run is None:
        raise RequestError(409, "not_waiting", "现在没有在等待确认。")
    outcome = run.offer_confirm(bool(allowed), acknowledge if isinstance(acknowledge, str) else None)
    if outcome == "ack_required":
        needed = None
        with run._confirm_lock:
            needed = run._confirm_requires
        if needed == disclose_mod.ACK_FULL:
            telemetry.record("security.disclose_ack_missing", trace_id=run.run_id, run_id=run.run_id)
            raise RequestError(
                409, "acknowledge_required",
                "打开本地文字原文需要再确认一次（acknowledge=disclose_full）。",
            )
        # 12.G：高危组合（读本地 + 联网）只点一次「确认」不算，界面要再确认一次后果。
        telemetry.record("security.high_risk_ack_missing", trace_id=run.run_id, run_id=run.run_id)
        raise RequestError(409, "acknowledge_required", "这是读本地内容又联网的高危操作，需要再确认一次（acknowledge=high_risk）。")
    if outcome != "ok":
        raise RequestError(409, "not_waiting", "现在没有在等待确认。")
    return {"ok": True}


def _run_bodies(app, session_id, run):
    """对话通道用的本地正文索引。disclose 模块不在这棵树里时，和原来的出口检查一样。"""
    bodies = schedule_api.egress_bodies(app, session_id)
    exempt = getattr(egress, "exempt_bodies", None)
    live = getattr(egress, "LiveBodies", None)
    if exempt is None or live is None:
        return bodies
    return live(lambda: exempt(bodies, getattr(run, "_disclosed_texts", None)))


def add_attachment(app, session_id: str, encoded, media_type, name="") -> dict:
    if not isinstance(encoded, str) or not encoded.strip():
        raise RequestError(400, "empty", "请选择附件。")
    try:
        data = base64.b64decode(encoded, validate=True)
    except ValueError as exc:
        raise RequestError(400, "invalid_json", "文件内容无法读取。") from exc
    if not data:
        raise RequestError(400, "empty", "请选择附件。")
    if len(data) > store.MAX_ATTACHMENT:
        raise RequestError(400, "payload_too_large", f"附件太大了（最大 {_size_label(store.MAX_ATTACHMENT)}）。")
    try:
        return app.sessions.add_attachment(
            session_id, data, store.clean_media_type(media_type), store.clean_filename(name),
        )
    except StoreError as exc:
        if exc.message == "空文件。":
            raise RequestError(400, "empty", "请选择附件。") from exc
        if exc.message == "太大。":
            raise RequestError(400, "payload_too_large", f"附件太大了（最大 {_size_label(store.MAX_ATTACHMENT)}）。") from exc
        if exc.message == "找不到这个会话。":
            raise RequestError(404, "not_found", "找不到这个会话。") from exc
        raise RequestError(400, "invalid_json", "没能留下这个附件。") from exc


def _resolve_attachments(app, session_id: str, attachments) -> list[dict]:
    if attachments in (None, []):
        return []
    if not isinstance(attachments, list):
        raise RequestError(400, "invalid_json", "附件需要是列表。")
    records = []
    seen = set()
    for item in attachments:
        handle = item.get("handle") if isinstance(item, dict) else item
        if not isinstance(handle, str) or not handle:
            raise RequestError(400, "invalid_json", "附件缺少句柄。")
        if handle in seen:
            continue
        seen.add(handle)
        info = app.sessions.attachment_info(session_id, handle)
        if info is None:
            raise RequestError(400, "invalid_json", "找不到这个附件。")
        records.append(info)
    return records


def _modality_problem(model: str, records: list[dict]):
    from services.gateway import describe
    caps = describe(model)
    accepted = set(caps.get("input_modalities") or ())
    max_bytes = caps.get("max_file_bytes")
    max_images = caps.get("max_images")
    images = 0
    for item in records:
        kind = item.get("kind")
        if kind not in accepted:
            return GatewayError("modality_unsupported", HUMAN["modality_unsupported"])
        size = item.get("size") or 0
        if max_bytes is not None and size > max_bytes:
            return GatewayError("payload_too_large", HUMAN["payload_too_large"])
        if kind == "image":
            images += 1
    if max_images is not None and images > max_images:
        return GatewayError("payload_too_large", HUMAN["payload_too_large"])
    return None


def _offer(app, run_id: str, kind: str, payload: dict) -> dict:
    run = app.runs.get(run_id)
    if run is None:
        raise RequestError(409, "not_waiting", "现在没有在等待本地内容。")
    outcome = run.offer(kind, payload)
    if outcome == "ok":
        return {"ok": True}
    if outcome == "kind":
        message = "这次要留下的是文字。" if kind == "file" else "这次要留下的是文件。"
        raise RequestError(400, "invalid_json", message)
    raise RequestError(409, "not_waiting", "现在没有在等待本地内容。")


def stop(app, session_id: str) -> dict:
    try:
        session = app.sessions.get(session_id)
    except StoreError as exc:
        raise RequestError(404, "not_found", "找不到这个会话。") from exc
    run_id = None
    for message in reversed(session["messages"]):
        if message.get("status") == "running":
            run_id = message.get("run_id")
            break
    if not run_id:
        return {"ok": True, "running": False}
    run = app.runs.get(run_id)
    if run is not None:
        run.stop()
    return {"ok": True, "running": True}


def stop_all(app) -> int:
    """停止所有还在跑的运行。桌面壳关窗或服务退出时调用。返回停下的数量。"""
    runs = app.runs.active() if hasattr(app.runs, "active") else []
    for run in runs:
        try:
            run.stop()
        except Exception as exc:
            print(f"chat stop_all {type(exc).__name__}", file=sys.stderr)
    return len(runs)


def delete_session(app, session_id: str) -> dict:
    """删除会话。还在回答的会话一律拒绝（409 session_running），不替用户停。"""
    try:
        result = app.sessions.delete(session_id)
    except store.SessionRunning as exc:
        raise RequestError(409, "session_running", "这个会话还在回答，先停下再删。") from exc
    except StoreError as exc:
        raise RequestError(404, "not_found", "找不到这个会话。") from exc
    result["artifacts_removed"] = _drop_generated(session_id)
    return result


def _drop_generated(session_id: str) -> bool:
    try:
        artifacts = image_run.artifact_store()
        folder = artifacts._session_dir(session_id)
    except Exception:
        return False
    if not os.path.isdir(folder):
        return False
    shutil.rmtree(folder, ignore_errors=True)
    return True


def _run_error_code(app, session_id: str, message_id: str) -> str | None:
    try:
        for message in (app.sessions.get(session_id) or {}).get("messages") or []:
            if message.get("message_id") == message_id:
                error = message.get("error")
                return error.get("code") if isinstance(error, dict) else None
    except Exception:
        return None
    return None


def _traced_generate(app, session_id: str, message_id: str, run: Run, provider: dict) -> None:
    telemetry.bind(run.run_id, owner="web")
    egress.attach(run.run_id, session_id=session_id, listener=_egress_listener(app, session_id, message_id, run),
                  local_bodies=lambda: app.sessions.local_bodies(session_id))
    started = time.monotonic()
    try:
        _generate(app, session_id, message_id, run, provider)
    finally:
        egress.detach(run.run_id)
        status, code = "failed", None
        try:
            for message in (app.sessions.get(session_id) or {}).get("messages") or []:
                if message.get("message_id") == message_id:
                    status = str(message.get("status") or "failed")
                    error = message.get("error") if isinstance(message.get("error"), dict) else {}
                    code = error.get("code")
        except Exception:
            pass
        telemetry.record(
            "run",
            status=status,
            ok=status == "completed",
            ms=int((time.monotonic() - started) * 1000),
            error_code=None if status == "completed" else (code or status),
            model=provider.get("model"),
            session_id=session_id,
        )
        telemetry.bind(None)


def _generate(app, session_id: str, message_id: str, run: Run, provider: dict) -> None:
    started = time.monotonic()
    status = "failed"
    try:
        session = app.sessions.get(session_id)
        user_id, user_text, attachments = _latest_user(session)
        # #101：读嵌入提示词必须走对话 take（prompt_from_image），不能进本机出图快捷切片。
        image_request = (
            _image_request(user_text, attachments) and not _open_prompt_request(user_text)
            and not _prompt_from_image_request(user_text)
            and getattr(run, "agent_mode", "single") != "multi"
            and getattr(run, "planning_mode", "execute") != "plan" and getattr(run, "_approved_plan", None) is None
            and getattr(run, "job", None) is None
        )
        if image_request and user_id:
            app.sessions.put_content(session_id, user_id, user_text)
            session = app.sessions.get(session_id)
        if image_request:
            status = _generate_image_turn(app, session_id, message_id, run, provider, session, user_id, user_text)
        else:
            status = _generate_text_turn(app, session_id, message_id, run, provider, session, user_text)
    except Exception as exc:
        current = app.sessions.message_text(session_id, message_id)
        _fail(
            app,
            session_id,
            message_id,
            run,
            GatewayError("provider_error", HUMAN["provider_error"]),
            current,
        )
        print(f"chat run failed {type(exc).__name__}", file=sys.stderr)
    finally:
        _log(session_id, provider["model"], status, time.monotonic() - started)


def _job_budget(job: dict) -> Budget:
    """14.E：定时任务按任务自己的步数 / 时间 / token 上限跑，超了停下（budget_exceeded，原因写进历史）。"""
    values = job.get("budget") if isinstance(job.get("budget"), dict) else {}
    return Budget(steps=int(values.get("steps") or 12), time_sec=float(values.get("time_min") or 10) * 60,
                  tokens=int(values.get("tokens") or 50000))


def _generate_image_turn(app, session_id, message_id, run, provider, session, user_id, user_text) -> str:
    messages = _turn_messages(app, session_id, session, replace_user_id=user_id, task=_TASK_LINE)
    try:
        tool_call, _text = _ask(app, session_id, message_id, run, provider, messages, True)
    except GatewayError as exc:
        if _blocks(exc, run):
            return _fail_status(app, session_id, message_id, run, exc)
        tool_call = None
    if run.cancel.is_set():
        return _fail_status(app, session_id, message_id, run, GatewayError("cancelled", HUMAN["cancelled"]))
    block = _handle_block(app, session_id, tool_call, run)
    if block in _HANDLE_CODES:
        _deny_handle(app, session_id, run, _named_handle(tool_call), block, _call_backend(tool_call))
        return _error_finish(app, session_id, message_id, run, block, HUMAN[block], "")
    if block == "file":
        return _refuse_file_image(app, session_id, message_id, run, tool_call)
    return _continue_after_content(
        app, session_id, message_id, run, provider, user_id, user_text,
        True, _picture_draft(user_text), "image_prompt", "text",
    )


def _generate_text_turn(
    app, session_id, message_id, run, provider, session, user_text, extra=None, take_tools=_TAKE_TOOLS,
) -> str:
    multi = getattr(run, "agent_mode", "single") == "multi"
    job = getattr(run, "job", None)
    # 14.D：记忆工具只在记忆打开、单 Agent 时放进请求；关着时请求和以前逐字节一致。
    # 14.E：schedule_* 同理，只在调度打开时放进来；定时任务自己那一轮不给（任务不能改自己）。
    include = () if multi else tuple(memory_api.tool_include(app)) + (
        () if job is not None else tuple(schedule_api.tool_include(app)))
    request = _gateway_request(provider, _turn_messages(app, session_id, session, extra=extra), include=include)
    delegator = None
    pipeline = None
    planner = _planner_for(app, session_id, run, session, multi)
    planning_mode = planner is not None and planner.mode == "plan"
    if multi:
        request, delegator = _orchestrate(app, session_id, message_id, run, provider, request)
        pipeline = _Pipeline(user_text, {agent.name: agent.role for agent in agents.discover()},
                             todo=planner is not None and not planning_mode and not planner.todos)
        telemetry.record("orchestrator.policy", turn_kind=pipeline.kind)
    spoken: list[str] = []
    seen = 0
    claimed: dict = {}

    def take(name, arguments):
        if name not in take_tools:
            return False
        claimed["name"] = name
        claimed["arguments"] = arguments
        claimed["spoken"] = "".join(spoken)
        return True

    allowed: set[str] = set()
    # 张数只认第三方模型调用 plan_images 报的计划（存在 run 上，收集本地提示词后重进循环也还在）；没有计划就不追。
    pushes = {"stalls": 0, "seen": 0, "handle": "", "nudged": False, "tools": 0}
    image_turn = _wants_images("", user_text) or _image_request(user_text)
    open_turn = _open_prompt_request(user_text)
    # #86：对话里用本机扩展包要用户这一句说出包声明的关键词；只在本机判断，不发给谁。
    run._turn_text = user_text

    def resume(text):
        if planning_mode:
            return None  # plan 模式：只由 planner 提醒交计划
        if multi:
            return pipeline.resume(text)
        # 出图请求第一步就只回文字（追问提示词、追问变体）时，纠正一次，让它按 plan_images → accept_local_content 走。
        if (
            image_turn and not pushes["nudged"] and pushes["tools"] == 0
            and not getattr(run, "_image_plan", None) and not int(getattr(run, "_images_done", 0) or 0)
            and not run.cancel.is_set()
        ):
            pushes["nudged"] = True
            print(f"nudge {run.run_id}", file=sys.stderr)
            return _OPEN_NUDGE_LINE if open_turn else _NUDGE_LINE
        # 用户要 N 张、模型做了 k 张就自己收尾时，服务端追一句续写指令；连续两次没进展就放弃，免得死循环。
        total = _plan_total(run)
        done = int(getattr(run, "_images_done", 0) or 0)
        handle = pushes["handle"]
        if total <= 1 or done <= 0 or done >= total or not handle or run.cancel.is_set():
            return None
        if done == pushes["seen"]:
            pushes["stalls"] += 1
        else:
            pushes["stalls"] = 0
        pushes["seen"] = done
        if pushes["stalls"] >= 2:
            return None
        print(f"resume {run.run_id} {done}/{total}", file=sys.stderr)
        return _continue_line(done, total, handle)

    def confirm(name, arguments):
        if job is not None:
            # 14.E：定时任务里的确认等 confirm_timeout（默认 30 分钟），到点停下，原因记 confirm_timeout。
            ok = run.wait_confirm(float(job.get("confirm_timeout_sec") or 1800))
            if not ok and run.confirm_timed_out:
                run._stop_code = "confirm_timeout"
                run.cancel.set()
            elif ok and not confirm_every_call(name):
                allowed.add(name)
            return ok
        ok = run.wait_confirm()
        # 12.E：联网 / 读本地内容的第三方工具每次都问，不记进「本轮已确认」。
        if ok and not confirm_every_call(name):
            allowed.add(name)
        return ok

    def mutating(name, arguments=None):
        if name == agents.DELEGATE:
            return False
        # 收本机内容 / 选图走 content_request 对话框，用户在框里提交或跳过就是确认；再弹工具确认会把输入框挡掉。
        if name in ("accept_local_content", "prompt_from_image"):
            return False
        # 同一轮里已经确认过的工具（如连续出图的 generate_image）不再逐次确认。
        if name in allowed:
            return False
        # 14.E 常驻授权：只免内置 generate_image → 本机 ComfyUI、用任务句柄、不超过张数；其余照常确认。
        if job is not None and schedule_api.standing_allows(app, run, name, arguments):
            return False
        return tool_mutates(name, arguments)

    def validate(name, arguments):
        if multi:
            if name not in delegator.allowed:
                return agents.not_allowed(name, agents.ORCHESTRATOR)
            if name == agents.DELEGATE:
                return None if isinstance(arguments, dict) else agents.not_allowed(name, agents.ORCHESTRATOR)
        return validate_arguments(name, arguments)

    def execute(name, arguments):
        pushes["tools"] += 1
        if multi:
            if name not in delegator.allowed:
                return agents.not_allowed(name, agents.ORCHESTRATOR)
            if name == agents.DELEGATE:
                pipeline.saw(arguments)
                result = delegator(arguments)
                if planner is not None:
                    # 14.C：委托做完一项，清单往前推一项（失败不动），界面上逐项打勾。
                    progressed = planner.advance(isinstance(result, dict) and result.get("ok") is not False)
                    if progressed:
                        _push_saved(app, session_id, message_id, run,
                                    {**progressed, "message_id": message_id, "run_id": run.run_id})
                return result
        if name == "generate_image" and isinstance(arguments, dict) and arguments.get("content_handle"):
            pushes["handle"] = str(arguments.get("content_handle"))
        if _is_web_tool(name) and name not in take_tools:
            return _execute_web_tool(app, session_id, message_id, run, name, arguments)
        return execute_tool(name, arguments)

    def flush_traces() -> None:
        nonlocal seen
        items = traces_for(run.run_id)
        for entry in items[seen:]:
            seen += 1
            if entry.get("type") == "agent":
                continue
            event = _emit_runtime(app, session_id, message_id, run, entry, persist=True)
            if event.get("kind") == "tool" and event.get("name"):
                _push_saved(app, session_id, message_id, run, {
                    "type": EVENT_TOOL_CALL,
                    "tool": event.get("name"),
                    "status": "failed" if event.get("ok") is False else "success",
                    "message_id": message_id,
                    "run_id": run.run_id,
                })

    _emit_runtime(
        app, session_id, message_id, run,
        {"kind": "status", "label": "正在询问模型"},
        persist=False,
    )
    archive = _load_archive(app, session_id)
    try:
        for event in runtime_run(
            request,
            api_key=provider["api_key"],
            cancel=run.cancel,
            timeout_sec=app.timeout_sec,
            take=take,
            resume=resume,
            confirm=confirm,
            execute=execute,
            mutating=mutating,
            validate=validate,
            choose=pipeline.choose if multi and not planning_mode else None,
            budget=delegator.budget if multi else _job_budget(job) if job is not None else Budget(steps=24, time_sec=max(120.0, float(app.timeout_sec))),  # 连续出图：列出句柄 + 多次 generate_image + 收尾
            run_id=run.run_id,
            artifacts=_session_artifacts(app, session_id, session),
            local_bodies=_run_bodies(app, session_id, run),
            base_url=provider["base_url"],
            compaction=_compaction_settings(app),
            archive=archive,
            planning=planner,
        ):
            flush_traces()
            kind = event.get("type")
            if kind == EVENT_RUN_STARTED:
                continue
            if kind in PLANNING_EVENTS:
                _push_saved(app, session_id, message_id, run, {**event, "message_id": message_id, "run_id": run.run_id})
                continue
            if kind == EVENT_MESSAGE_DELTA:
                piece = event.get("text") or ""
                if not piece:
                    continue
                spoken.append(piece)
                app.sessions.update_message(
                    session_id, message_id, text="".join(spoken), status="running", error=None,
                )
                run.push({"type": EVENT_MESSAGE_DELTA, "text": piece})
            elif kind == EVENT_TOOL_REQUESTED:
                name = event.get("name") or ""
                args = event.get("arguments") if isinstance(event.get("arguments"), dict) else {}
                _emit_runtime(
                    app, session_id, message_id, run,
                    {"kind": "tool", "name": name, "label": "调用 " + name},
                    persist=False,
                )
                _push_saved(app, session_id, message_id, run, {
                    "type": EVENT_TOOL_CALL,
                    "tool": name,
                    "arguments": _public_args(args),
                    "status": "running",
                    "message_id": message_id,
                    "run_id": run.run_id,
                })
            elif kind == EVENT_TOOL_CONFIRM:
                run.begin_confirm_wait()
                name = event.get("name") or ""
                args = event.get("arguments") if isinstance(event.get("arguments"), dict) else {}
                summary = _confirm_egress(app, session_id, run, name, args, event.get("egress"))
                card = _confirm_card(run, name, args, summary)
                _push_saved(app, session_id, message_id, run, {
                    "type": EVENT_TOOL_CONFIRM,
                    "name": name,
                    "tool": name,
                    "arguments": _public_args(args),
                    "egress": summary,
                    "card": card,
                    "message_id": message_id,
                    "run_id": run.run_id,
                })
                _push_saved(app, session_id, message_id, run, {
                    "type": EVENT_TOOL_CALL,
                    "tool": name,
                    "arguments": _public_args(args),
                    "status": "waiting_confirm",
                    "egress": summary,
                    "card": card,
                    "message_id": message_id,
                    "run_id": run.run_id,
                })
            elif kind == EVENT_MESSAGE_COMPLETED:
                flush_traces()
                _complete(app, session_id, message_id, run, event.get("text") or "".join(spoken))
                return "completed"
            elif kind == EVENT_RUN_FAILED:
                flush_traces()
                code = str(event.get("code") or "provider_error")
                message = str(event.get("message") or HUMAN.get(code) or HUMAN["provider_error"])
                done = int(getattr(run, "_images_done", 0) or 0)
                if code == "cancelled" and (done or _plan_total(run)):
                    message = f"已停止，完成 {done}/{_plan_total(run) or done} 张。"
                retryable = event.get("retryable")
                error = GatewayError(code, message)
                if retryable is not None:
                    error.retryable = bool(retryable)
                _fail(app, session_id, message_id, run, error, "".join(spoken))
                return "cancelled" if code == "cancelled" else "failed"
        flush_traces()
        if claimed:
            tool_call = {
                "type": EVENT_TOOL_CALL,
                "name": claimed.get("name"),
                "arguments": claimed.get("arguments") if isinstance(claimed.get("arguments"), dict) else {},
            }
            return _dispatch_tool(
                app, session_id, message_id, run, provider, user_text, tool_call, claimed.get("spoken") or "",
            )
        _complete(app, session_id, message_id, run, "".join(spoken))
        return "completed"
    except GatewayError as exc:
        return _fail_status(app, session_id, message_id, run, exc)
    finally:
        _save_archive(app, session_id, archive)


def _dispatch_tool(app, session_id, message_id, run, provider, user_text, tool_call, text) -> str:
    name = tool_call.get("name") if isinstance(tool_call, dict) else ""
    if name == "accept_local_content":
        purpose, kind = _accept_args(tool_call)
        return _continue_after_content(
            app, session_id, message_id, run, provider, "", user_text, False, "", purpose, kind,
        )
    if name == "prompt_from_image":
        return _continue_prompt_from_image(
            app, session_id, message_id, run, provider, user_text,
        )
    if name in ("list_local_content", "forget_local_content", "lookup_demo", "retrieve_local"):
        return _follow_local_tool(app, session_id, message_id, run, provider, user_text, tool_call)
    if name == "generate_image":
        return _run_bound(app, session_id, message_id, run, user_text, tool_call, False)
    if name == "build_skill_page":
        return _finish_skill_page(app, session_id, message_id, run, text, tool_call)
    return _finish_image(app, session_id, message_id, run, text, tool_call)


def _continue_after_content(
    app, session_id, message_id, run, provider, user_id, user_text, image, draft, purpose, kind,
) -> str:
    if run.cancel.is_set():
        return _fail_status(app, session_id, message_id, run, GatewayError("cancelled", HUMAN["cancelled"]))
    _emit_runtime(
        app, session_id, message_id, run,
        {"kind": "tool", "name": "accept_local_content", "ms": 0, "ok": True},
        persist=True,
    )
    run.begin_content_wait(kind)
    hint = "请选择要留在本机的文件。" if kind == "file" else "请输入要留在本机的内容。"
    _push_saved(app, session_id, message_id, run, {
        "type": EVENT_CONTENT_REQUEST,
        "message_id": message_id,
        "run_id": run.run_id,
        "purpose": purpose,
        "kind": kind,
        "hint": hint,
        "draft": draft if kind == "text" else "",
    })
    payload = run.wait_content()
    if run.cancel.is_set():
        return _fail_status(app, session_id, message_id, run, GatewayError("cancelled", HUMAN["cancelled"]))
    if payload and payload.get("skip"):
        return _fail_status(app, session_id, message_id, run, GatewayError("cancelled", "已取消。"))
    if not payload:
        current = app.sessions.message_text(session_id, message_id)
        return _error_finish(app, session_id, message_id, run, "timeout", "没有收到要留在本机的内容。", current)
    try:
        if kind == "file":
            record = app.sessions.add_file(
                session_id, payload.get("data") or b"", payload.get("media_type") or "", purpose,
            )
            submitted = ""
        else:
            submitted = payload.get("text") or ""
            record = app.sessions.add_content(session_id, submitted, purpose)
    except StoreError:
        current = app.sessions.message_text(session_id, message_id)
        return _error_finish(app, session_id, message_id, run, "provider_error", HUMAN["provider_error"], current)
    handle = record.get("handle") or ""
    stored_kind = record.get("kind") or kind
    print(f"content {session_id} {handle} {stored_kind} {record.get('size')}", file=sys.stderr)
    session = app.sessions.get(session_id)
    if not image and stored_kind == "text" and _wants_images(purpose, user_text):
        if purpose != "image_prompt":
            # 用户这句话本来就要出图（例如定时出图）：宿主按用户意图放开这枚句柄的 generate_image。模型自己放不开。
            app.sessions.allow_tool(session_id, handle, "generate_image")
        ready_line = _ready_line(handle)
        total = _plan_total(run)
        if total:
            ready_line += f"已有计划：共 {total} 张，还没开始。请逐张调用 generate_image。"

        # 刚收下的提示词要出图（可能连续多张）：回到运行时循环，让模型按句柄逐张调用 generate_image。
        # accept_local_content 不再被 take 截走，免得收完正文就结束这一轮。
        return _generate_text_turn(
            app, session_id, message_id, run, provider, session, user_text,
            extra=[{"role": "user", "content": ready_line}],
            take_tools=("build_skill_page",),
        )
    ready = _ready_line(handle) if image else _kept_line(handle, stored_kind, record.get("size") or 0)
    messages = _turn_messages(
        app,
        session_id,
        session,
        replace_user_id=user_id if image else None,
        task=_TASK_LINE if image else None,
        extra=[{"role": "user", "content": ready}],
    )
    tool_call = None
    reply = ""
    try:
        tool_call, reply = _ask(app, session_id, message_id, run, provider, messages, image)
    except GatewayError as exc:
        if _blocks(exc, run) or not image:
            return _fail_status(app, session_id, message_id, run, exc)
        tool_call = None
    if run.cancel.is_set():
        return _fail_status(app, session_id, message_id, run, GatewayError("cancelled", HUMAN["cancelled"]))
    if image:
        bound = _bind_submitted(submitted, tool_call)
        bound["local_handle"] = handle
        return _finish_image(app, session_id, message_id, run, "", bound)
    name = tool_call.get("name") if isinstance(tool_call, dict) else ""
    if name == "generate_image":
        if stored_kind == "file":
            return _refuse_file_image(app, session_id, message_id, run, tool_call)
        bound = _bind_submitted(submitted, tool_call)
        bound["local_handle"] = handle
        return _finish_image(app, session_id, message_id, run, reply, bound)
    if name in ("list_local_content", "forget_local_content", "lookup_demo", "retrieve_local"):
        return _follow_local_tool(app, session_id, message_id, run, provider, user_text, tool_call)
    _complete(app, session_id, message_id, run, reply)
    return "completed"



def _continue_prompt_from_image(app, session_id, message_id, run, provider, user_text) -> str:
    """#101：弹出本机选图 → 抽出正向提示词 → 登记为 image_prompt 句柄；工具结果只含句柄/来源/found，无正文。"""
    if run.cancel.is_set():
        return _fail_status(app, session_id, message_id, run, GatewayError("cancelled", HUMAN["cancelled"]))
    _emit_runtime(
        app, session_id, message_id, run,
        {"kind": "tool", "name": "prompt_from_image", "ms": 0, "ok": True},
        persist=True,
    )
    # #101：没读到嵌入提示词时由宿主直接再弹一次选图（同一个 file 请求、同样的大小上限），
    # 不交给模型去走 accept_local_content(text)——那条路没有选图框，用户只能去点输入框旁的附件按钮，
    # 结果要么被附件上限挡下（"这条消息太长了"），要么把图片字节作为附件发给模型。
    extracted: dict = {"found": False}
    for attempt in range(PROMPT_PICK_ATTEMPTS):
        hint = PROMPT_PICK_HINT if attempt == 0 else PROMPT_PICK_RETRY_HINT
        run.begin_content_wait("file")
        run._file_max = store.MAX_ATTACHMENT  # 选图可比普通 keep 文件更大；只抽元数据，不把图存成 keep
        _push_saved(app, session_id, message_id, run, {
            "type": EVENT_CONTENT_REQUEST,
            "message_id": message_id,
            "run_id": run.run_id,
            "purpose": "image_prompt",
            "kind": "file",
            "hint": hint,
            "draft": "",
            "attempt": attempt + 1,
        })
        payload = run.wait_content()
        run._file_max = 0
        if run.cancel.is_set():
            return _fail_status(app, session_id, message_id, run, GatewayError("cancelled", HUMAN["cancelled"]))
        if payload and payload.get("skip"):
            if attempt:
                # 换图时点「取消」：正常结束这一轮，不算错误，也不再问模型。
                _complete(app, session_id, message_id, run, PROMPT_PICK_STOPPED)
                return "completed"
            return _fail_status(app, session_id, message_id, run, GatewayError("cancelled", "已取消。"))
        if not payload:
            current = app.sessions.message_text(session_id, message_id)
            return _error_finish(app, session_id, message_id, run, "timeout", "没有收到要解析的图片。", current)
        data = payload.get("data") or b""
        media_type = payload.get("media_type") or ""
        if not isinstance(data, bytes) or not data:
            current = app.sessions.message_text(session_id, message_id)
            return _error_finish(app, session_id, message_id, run, "empty", "请选择要解析的图片。", current)
        extracted = _extract_image_prompt(data, media_type)
        del data, payload
        if extracted.get("found") and extracted.get("positive"):
            break
        print(f"prompt_from_image {session_id} not_found attempt={attempt + 1}", file=sys.stderr)
    positive = extracted.get("positive") if extracted.get("found") else None
    source = extracted.get("source") if extracted.get("found") else None
    result = {
        "ok": True,
        "tool": "prompt_from_image",
        "found": bool(extracted.get("found")),
        "source": source,
        "content_handle": None,
    }
    handle = ""
    if positive:
        try:
            record = app.sessions.add_content(session_id, positive, "image_prompt", origin="prompt_from_image")
        except StoreError:
            current = app.sessions.message_text(session_id, message_id)
            return _error_finish(app, session_id, message_id, run, "provider_error", HUMAN["provider_error"], current)
        handle = record.get("handle") or ""
        result["content_handle"] = handle
        result["next"] = (
            f"已登记本地提示词句柄 {handle}（来源 {source}），并已在用户本机打开编辑面板。"
            "正文只在本机；用户会在面板里编辑，再自己选「出图」或「保存」。"
            "现在不要调用 generate_image 或其它工具，用一两句话告诉用户面板已打开；"
            "没看到面板的话，可以点这条消息下方的「编辑提示词」按钮。"
        )
        print(f"prompt_from_image {session_id} {handle} {source} {len(positive)}", file=sys.stderr)
    else:
        result["next"] = (
            f"用户连续选了 {PROMPT_PICK_ATTEMPTS} 张图，都没有可读的嵌入提示词（本机已让用户换过图）。"
            "现在不要调用任何工具，用一两句话告诉用户：可以换一张带 ComfyUI/A1111 元数据的图再让你读，"
            "或者直接说想要的画面，你再用 accept_local_content（purpose=image_prompt）让用户在本机手写。"
        )
        print(f"prompt_from_image {session_id} not_found", file=sys.stderr)

    # 工具结果推给前端时间线（不含正文）
    _push_saved(app, session_id, message_id, run, {
        "type": EVENT_TOOL_CALL,
        "tool": "prompt_from_image",
        "arguments": {},
        "result": {k: result[k] for k in ("ok", "found", "source", "content_handle") if k in result},
        "status": "success",
        "message_id": message_id,
        "run_id": run.run_id,
    })

    if handle:
        # #101：读到了就在本机打开编辑面板（对话唤起，没有侧栏入口）。事件只带工具名、句柄和来源，没有正文。
        _push_saved(app, session_id, message_id, run, {
            "type": EVENT_TOOL_PANEL,
            "tool": "prompt_from_image",
            "content_handle": handle,
            "source": source,
            "label": "编辑提示词",
            "message_id": message_id,
            "run_id": run.run_id,
        })

    session = app.sessions.get(session_id)
    # 给模型的后续只有句柄摘要，绝不带 positive 正文
    line = "本地工具结果 prompt_from_image " + json.dumps(result, ensure_ascii=False)
    messages = _turn_messages(
        app, session_id, session,
        extra=[{"role": "user", "content": line + "\n" + injection.TOOL_RESULT_NOTE,
                "channel": injection.TOOL_RESULT_CHANNEL, "trust": injection.UNTRUSTED}],
    )
    try:
        follow, reply = _ask(app, session_id, message_id, run, provider, messages, False)
    except GatewayError as exc:
        return _fail_status(app, session_id, message_id, run, exc)
    if run.cancel.is_set():
        return _fail_status(app, session_id, message_id, run, GatewayError("cancelled", HUMAN["cancelled"]))
    if handle:
        # 出图由用户在面板里点「出图」发起；模型这时要的任何工具调用都不执行。
        _complete(app, session_id, message_id, run, reply or PROMPT_PANEL_READY)
        return "completed"
    # 没读到：宿主已经让用户换过图，这一轮只收模型的一句话说明；它要的工具调用不执行（不再弹文字框）。
    _complete(app, session_id, message_id, run, reply or PROMPT_PICK_GAVE_UP)
    return "completed"


def _extract_image_prompt(data: bytes, media_type: str) -> dict:
    """加载工具包内纯函数；失败当未找到，不把异常细节回给模型。"""
    try:
        mod = _prompt_extract_mod()
        result = mod.extract(data, media_type or "")
    except Exception as exc:  # 解析失败 = 无提示词
        print(f"prompt_from_image extract failed {type(exc).__name__}", file=sys.stderr)
        return {"positive": None, "source": None, "found": False}
    if not isinstance(result, dict):
        return {"positive": None, "source": None, "found": False}
    found = bool(result.get("found"))
    positive = result.get("positive") if found else None
    source = result.get("source") if found else None
    if not isinstance(positive, str) or not positive.strip():
        return {"positive": None, "source": None, "found": False}
    if not isinstance(source, str) or not source:
        source = "unknown"
    return {"positive": positive.strip(), "source": source, "found": True}


_PROMPT_EXTRACT = None


def _prompt_extract_mod():
    global _PROMPT_EXTRACT
    if _PROMPT_EXTRACT is not None:
        return _PROMPT_EXTRACT
    import importlib.util
    path = os.path.abspath(os.path.join(
        os.path.dirname(__file__), "..", "..", "toolpacks", "builtin", "prompt_from_image", "extract.py",
    ))
    spec = importlib.util.spec_from_file_location("mas_prompt_from_image_extract", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("prompt_from_image extract missing")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    _PROMPT_EXTRACT = mod
    return mod


def _follow_local_tool(app, session_id, message_id, run, provider, user_text, tool_call) -> str:
    line = _apply_local_tool(app, session_id, message_id, run, tool_call)
    if line is None:
        current = app.sessions.message_text(session_id, message_id)
        return _error_finish(app, session_id, message_id, run, "invalid_tool_call", HUMAN["invalid_tool_call"], current)
    if run.cancel.is_set():
        return _fail_status(app, session_id, message_id, run, GatewayError("cancelled", HUMAN["cancelled"]))
    session = app.sessions.get(session_id)
    messages = _turn_messages(
        # 12.G：本地工具结果同样标 untrusted，只当数据。
        app, session_id, session, extra=[{"role": "user", "content": line + "\n" + injection.TOOL_RESULT_NOTE,
                                          "channel": injection.TOOL_RESULT_CHANNEL, "trust": injection.UNTRUSTED}],
    )
    try:
        follow, reply = _ask(app, session_id, message_id, run, provider, messages, False)
    except GatewayError as exc:
        return _fail_status(app, session_id, message_id, run, exc)
    if run.cancel.is_set():
        return _fail_status(app, session_id, message_id, run, GatewayError("cancelled", HUMAN["cancelled"]))
    if isinstance(follow, dict) and follow.get("name") == "generate_image":
        return _run_bound(app, session_id, message_id, run, user_text, follow, False)
    _complete(app, session_id, message_id, run, reply)
    return "completed"


def _apply_local_tool(app, session_id, message_id, run, tool_call) -> str | None:
    name = tool_call.get("name") if isinstance(tool_call, dict) else ""
    denied = authorize_tool(name) if name in ("list_local_content", "retrieve_local", "forget_local_content",
                                              "disclose_local_text", *_MEMORY_TOOLS, *_SCHEDULE_TOOLS) else None
    ok = denied is None
    if denied:  # 12.D：清单没声明它要的权限（例如被改过），不碰会话存储
        result = denied
        arguments = {}
    elif name == "list_local_content":
        try:
            items = app.sessions.list_content(session_id)
        except StoreError:
            items = []
        result = {"items": items}
        arguments = {}
    elif name == "retrieve_local":
        raw = tool_call.get("arguments") if isinstance(tool_call.get("arguments"), dict) else {}
        query = raw.get("query") if isinstance(raw.get("query"), str) else ""
        try:
            items = app.sessions.retrieve(session_id, query)
        except StoreError:
            items = []
        result = {"items": items}
        arguments = {"query": query}
    elif name == "forget_local_content":
        handle = _named_handle(tool_call)
        status = app.sessions.forget_content(session_id, handle) if handle else "absent"
        result = {"status": status}
        if handle:
            result["handle"] = handle
        arguments = {"content_handle": handle} if handle else {}
    elif name == "disclose_local_text":
        raw = tool_call.get("arguments") if isinstance(tool_call.get("arguments"), dict) else {}
        handle = raw.get("content_handle") if isinstance(raw.get("content_handle"), str) else ""
        mode = raw.get("mode") if raw.get("mode") in disclose_mod.MODES else "redacted"
        purpose = raw.get("purpose") if raw.get("purpose") in disclose_mod.PURPOSES else "answer"
        result = _disclose_local_text(app, session_id, run, handle, mode, purpose)
        ok = bool(result.get("ok"))
        arguments = {"content_handle": handle, "mode": mode, "purpose": purpose}
    elif name in _MEMORY_TOOLS:
        raw = tool_call.get("arguments") if isinstance(tool_call.get("arguments"), dict) else {}
        result = memory_api.host(app, session_id, run.run_id).call(name, raw)
        ok = bool(result.get("ok"))
        arguments = {key: raw[key] for key in ("kind", "label", "preference", "content_handle", "memory_id", "query")
                     if isinstance(raw.get(key), str)}
    elif name in _SCHEDULE_TOOLS:
        raw = tool_call.get("arguments") if isinstance(tool_call.get("arguments"), dict) else {}
        if getattr(run, "job", None) is not None or getattr(run, "agent_mode", "single") == "multi":
            # 14.E：定时任务那一轮和多智能体都不提供 schedule_*；模型硬调也不执行。
            result = {"ok": False, "tool": name, "error": {"code": "invalid_tool_call", "message": HUMAN["invalid_tool_call"]}}
        else:
            result = schedule_api.call_tool(app, session_id, run.run_id, name, raw)
        ok = bool(result.get("ok"))
        arguments = {key: raw[key] for key in ("job_id", "name", "kind", "content_handle") if isinstance(raw.get(key), str)}
    elif name == "lookup_demo":
        arguments = tool_call.get("arguments") if isinstance(tool_call.get("arguments"), dict) else {}
        result = execute_tool(name, arguments)
    else:
        return None
    code = None if ok else ((result.get("error") or {}).get("code") if isinstance(result, dict) else None)
    telemetry.record("tool", name=name, ms=0, ok=ok, via="web", error_code=None if ok else (code or "permission_denied"))
    _emit_runtime(
        app, session_id, message_id, run,
        {"kind": "tool", "name": name, "ms": 0, "ok": ok},
        persist=True,
    )
    _push_saved(app, session_id, message_id, run, {
        "type": EVENT_TOOL_CALL,
        "tool": name,
        "arguments": arguments,
        "result": result,
        "status": "success" if ok else "failed",
        "message_id": message_id,
        "run_id": run.run_id,
    })
    return "本地工具结果 " + name + " " + json.dumps(result, ensure_ascii=False)


def _disclose_local_text(app, session_id, run, handle: str, mode: str, purpose: str) -> dict:
    """15.C：确认之后打开文字盲盒。文件句柄拒绝。未确认走不到这里。"""
    if not handle:
        return {
            "ok": False,
            "tool": disclose_mod.TOOL,
            "error": {"code": "handle_not_found", "message": HUMAN["handle_not_found"]},
        }
    app.sessions.allow_tool(session_id, handle, disclose_mod.TOOL)
    record, code = app.sessions.resolve_content(
        session_id, handle, tool=disclose_mod.TOOL, run_id=getattr(run, "run_id", None), consume=False,
    )
    if code != "ok" or record is None:
        _audit_disclose(run, session_id, handle, mode, purpose, granted=False, error_code=code)
        return {
            "ok": False,
            "tool": disclose_mod.TOOL,
            "error": {"code": code, "message": HUMAN.get(code) or HUMAN["handle_forbidden"]},
        }
    if record.get("kind") == "file" or not isinstance(record.get("text"), str) or not record.get("text"):
        _audit_disclose(run, session_id, handle, mode, purpose, granted=False, error_code="handle_forbidden")
        return {
            "ok": False,
            "tool": disclose_mod.TOOL,
            "error": {"code": "handle_forbidden", "message": "这个工具只能打开文字句柄，不能打开文件。"},
        }
    payload, aliases = disclose_mod.apply(record["text"], mode)
    result = disclose_mod.public_result(handle=handle, mode=mode, purpose=purpose, payload=payload, aliases=aliases)
    texts = getattr(run, "_disclosed_texts", None)
    if texts is None:
        run._disclosed_texts = texts = []
    texts.extend(disclose_mod.allowed_texts(result))
    mapping = getattr(run, "_disclose_alias", None)
    if mapping is None:
        run._disclose_alias = mapping = {}
    mapping.update(aliases)
    _audit_disclose(run, session_id, handle, mode, purpose, granted=True, char_count=len(record["text"]))
    return result


def _audit_disclose(run, session_id, handle, mode, purpose, *, granted: bool, error_code=None, char_count=None) -> None:
    fields = {
        "tool": disclose_mod.TOOL,
        "mode": mode if mode in disclose_mod.MODES else "redacted",
        "purpose": purpose if purpose in disclose_mod.PURPOSES else "answer",
        "handle_id_prefix": (handle or "")[:6] or None,
        "session_id": session_id,
        "run_id": getattr(run, "run_id", None),
    }
    fields["trace_id"] = getattr(run, "run_id", None)
    if granted:
        fields["char_count"] = int(char_count or 0)
        telemetry.record("security.disclose_granted", **fields)
    else:
        fields["error_code"] = error_code or "user_declined"
        telemetry.record("security.disclose_denied", **fields)


def _ask(app, session_id, message_id, run, provider, messages, hide_text: bool) -> tuple[dict | None, str]:
    parts: list[str] = []
    tool_call = None
    started = time.monotonic()
    _emit_runtime(
        app, session_id, message_id, run,
        {"kind": "status", "label": "正在询问模型"},
        persist=False,
    )
    session = app.sessions.get(session_id)
    for event in gateway_stream(
        _gateway_request(provider, messages),
        api_key=provider["api_key"],
        timeout_sec=app.timeout_sec,
        cancel=run.cancel,
        artifacts=_session_artifacts(app, session_id, session),
        local_bodies=_run_bodies(app, session_id, run),
        base_url=provider["base_url"],
    ):
        kind = event.get("type")
        if kind == EVENT_MESSAGE_DELTA:
            piece = event.get("text") or ""
            if hide_text or not piece:
                continue
            parts.append(piece)
            app.sessions.update_message(
                session_id, message_id, text="".join(parts), status="running", error=None
            )
            run.push({"type": EVENT_MESSAGE_DELTA, "text": piece})
        elif kind == EVENT_TOOL_REQUESTED and tool_call is None:
            tool_call = {
                "type": EVENT_TOOL_CALL,
                "name": event.get("name"),
                "arguments": event.get("arguments") or {},
                "call_id": event.get("call_id"),
            }
    elapsed = int((time.monotonic() - started) * 1000)
    _emit_runtime(
        app, session_id, message_id, run,
        {"kind": "model", "name": provider.get("model") or "", "ms": elapsed},
        persist=True,
    )
    if tool_call:
        _emit_runtime(
            app, session_id, message_id, run,
            {"kind": "tool", "name": tool_call.get("name") or "", "label": "调用 " + (tool_call.get("name") or "")},
            persist=False,
        )
    return tool_call, "".join(parts)


def _gateway_request(provider: dict, messages: list[dict], include=()) -> dict:
    system = None
    items = []
    for message in messages:
        role = message.get("role")
        content = message.get("content")
        if role == "system" and system is None and isinstance(content, str):
            system = content
            continue
        parts = [{"type": "text", "text": content if isinstance(content, str) else ""}]
        for item in message.get("attachments") or []:
            if not isinstance(item, dict) or item.get("kind") != "image":
                continue
            handle = item.get("handle")
            if not isinstance(handle, str) or not handle:
                continue
            parts.append({
                "type": "image",
                "artifact_id": handle,
                "media_type": item.get("media_type") or "image/png",
            })
        items.append({
            "role": role,
            "parts": parts,
        })
    return {
        "model": provider["model"],
        "system": system,
        "messages": items,
        "tools": image_run.image_tools(include) if include else image_run.image_tools(),
    }


_EGRESS_BLOCK_CODES = ("local_content", "local_content_encoded", "egress_policy_denied", "local_fingerprint")  # 12.C #59 / 12.G #63


def _blocks(exc: GatewayError, run: Run) -> bool:
    return exc.code in _EGRESS_BLOCK_CODES or exc.code == "cancelled" or run.cancel.is_set()


def _fail_status(app, session_id, message_id, run, exc: GatewayError) -> str:
    current = app.sessions.message_text(session_id, message_id)
    _fail(app, session_id, message_id, run, exc, current)
    return "cancelled" if exc.code == "cancelled" else "failed"


def _complete(app, session_id, message_id, run, text: str) -> None:
    text = disclose_mod.reverse(text or "", getattr(run, "_disclose_alias", None))
    _push_image_config(app, session_id, message_id, run)
    app.sessions.update_message(session_id, message_id, text=text, status="completed", error=None)
    app.sessions.refresh_memory(session_id)
    run.push({
        "type": EVENT_MESSAGE_COMPLETED,
        "text": text,
        "message_id": message_id,
        "run_id": run.run_id,
    })


# local_resource 出图失败时 run.failed 可以带的 reason。聊天记录里的 message 仍用原来的 message，不改。
_RUN_REASONS = frozenset({
    "comfy_unreachable", "workflow_missing", "missing_nodes", "comfy_rejected", "comfy_timeout",
    "cancelled", "template_rejected", "model_not_listed", "lora_not_listed", "model_slot_mismatch",
    "lora_slot_missing", "blob_copy_failed", "seed_out_of_range", "hash_mismatch",
    "immutable_mismatch", "image_too_large",
})


def _run_reason(plan, error: dict | None, *, cancelled: bool = False) -> str | None:
    """只有 local_resource 这条路径给 run.failed 加 reason。角色面板的事件形状保持原样。"""
    if not isinstance(plan, dict) or plan.get("local_resource") is not True:
        return None
    if cancelled:
        return "cancelled"
    reason = error.get("reason") if isinstance(error, dict) else None
    if isinstance(reason, str) and reason in _RUN_REASONS:
        return reason
    return None


def _fail(app, session_id: str, message_id: str, run: Run, error: GatewayError, text: str) -> None:
    state = "cancelled" if error.code == "cancelled" else "failed"
    _push_image_config(app, session_id, message_id, run)
    retryable = bool(getattr(error, "retryable", RETRYABLE.get(error.code, False)))
    app.sessions.update_message(
        session_id,
        message_id,
        text=text,
        status=state,
        error={"code": error.code, "message": error.message, "retryable": retryable},
    )
    app.sessions.refresh_memory(session_id)
    event = {
        "type": EVENT_RUN_FAILED,
        "code": error.code,
        "message": error.message,
        "retryable": retryable,
        "text": text,
        "message_id": message_id,
        "run_id": run.run_id,
    }
    reason = getattr(error, "reason", None)
    if isinstance(reason, str) and reason:
        event["reason"] = reason
    run.push(event)


def _finish_image(app, session_id: str, message_id: str, run: Run, text: str, tool_call: dict) -> str:
    name = (tool_call.get("name") if isinstance(tool_call, dict) else "") or "generate_image"
    with telemetry.span("tool", name=name, via="web") as fields:
        status = _finish_image_inner(app, session_id, message_id, run, text, tool_call)
        fields["status"] = status
        fields["ok"] = status not in ("failed", "cancelled")
        if not fields["ok"]:
            fields["error_code"] = _run_error_code(app, session_id, message_id) or status
        return status


def _finish_image_inner(app, session_id: str, message_id: str, run: Run, text: str, tool_call: dict) -> str:
    name = tool_call.get("name") if isinstance(tool_call.get("name"), str) else ""
    arguments = tool_call.get("arguments") if isinstance(tool_call.get("arguments"), dict) else {}
    _push_saved(app, session_id, message_id, run, {
        "type": EVENT_TOOL_CALL,
        "tool": name,
        "arguments": arguments,
        "status": "running",
        "message_id": message_id,
        "run_id": run.run_id,
    })
    if run.cancel.is_set():
        return _error_finish(app, session_id, message_id, run, "cancelled", HUMAN["cancelled"], text)
    if name != "generate_image":
        return _error_finish(
            app, session_id, message_id, run, "invalid_tool_call", "这一版只能生成图片。", text
        )
    local_handle = tool_call.get("local_handle") if isinstance(tool_call.get("local_handle"), str) else ""
    if local_handle:
        # 提示词来自本机内容：出站审计标成本地派生，只记句柄前缀（#57）。
        with egress.note(local_derived=True, handle=local_handle, tool="generate_image"):
            result = _run_image(app, session_id, message_id, run, arguments)
    else:
        result = _run_image(app, session_id, message_id, run, arguments)
    if run.cancel.is_set():
        return _error_finish(app, session_id, message_id, run, "cancelled", HUMAN["cancelled"], text)
    if not isinstance(result, dict) or not result.get("ok"):
        error = result.get("error") if isinstance(result, dict) else None
        error = error if isinstance(error, dict) else {}
        code = str(error.get("code") or "comfyui_error")
        message = str(error.get("message") or "生成失败。")
        if "已经生成" in message:
            message = "生成失败。"
        return _error_finish(app, session_id, message_id, run, code, message, text)
    _note_image(run, "local", "local", False)
    run._images_done = int(getattr(run, "_images_done", 0) or 0) + 1
    _push_saved(app, session_id, message_id, run, _artifact_event(message_id, result))
    _complete(app, session_id, message_id, run, text)
    return "completed"


def _execute_web_tool(app, session_id, message_id, run, name, arguments) -> dict:
    denied = authorize_tool(name)  # 12.D：宿主执行器按清单降权，越权返回 permission_denied，不执行
    if denied:
        return denied
    with injection.tool_scope(name):  # 12.G：宿主工具执行期间不许写配置
        return _execute_web_tool_scoped(app, session_id, message_id, run, name, arguments)


def _execute_web_tool_scoped(app, session_id, message_id, run, name, arguments) -> dict:
    if name == "stage_prompt":
        return _execute_stage_prompt(app, session_id, run, arguments)
    if name == "plan_images":
        return _execute_plan_images(run, arguments)
    if module_tools.is_module_tool(name):
        return _execute_module_tool(app, session_id, run, name, arguments)
    if name == "generate_image":
        return _execute_generate_image(app, session_id, message_id, run, arguments)
    tool_call = {"name": name, "arguments": arguments if isinstance(arguments, dict) else {}}
    line = _apply_local_tool(app, session_id, message_id, run, tool_call)
    if line is None:
        return {
            "ok": False,
            "tool": name,
            "error": {"code": "invalid_tool_call", "message": HUMAN["invalid_tool_call"]},
        }
    prefix = "本地工具结果 " + name + " "
    if line.startswith(prefix):
        try:
            parsed = json.loads(line[len(prefix):])
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, dict):
            if "ok" not in parsed:
                parsed["ok"] = True
            parsed.setdefault("tool", name)
            return parsed
    return {"ok": True, "tool": name}


def _plan_total(run) -> int:
    plan = getattr(run, "_image_plan", None)
    return int(plan.get("count") or 0) if isinstance(plan, dict) else 0


def _execute_plan_images(run, arguments) -> dict:
    args = arguments if isinstance(arguments, dict) else {}
    count = args.get("count")
    if not isinstance(count, int) or isinstance(count, bool) or not 1 <= count <= 20:
        return {
            "ok": False,
            "tool": "plan_images",
            "executed": False,
            "error": {"code": "invalid_parameter", "message": "count 要是 1 到 20 的整数。"},
        }
    items = [str(item)[:200] for item in (args.get("items") or []) if isinstance(item, str)][:20]
    run._image_plan = {"count": count, "items": items}
    done = int(getattr(run, "_images_done", 0) or 0)
    print(f"plan {run.run_id} {count}", file=sys.stderr)
    return {
        "ok": True,
        "tool": "plan_images",
        "images_total": count,
        "images_done": done,
        "images_remaining": max(0, count - done),
        "items": items,
    }


def _execute_stage_prompt(app, session_id, run, arguments) -> dict:
    """1.1/1.2：模型本来就看得见的提示词登记成本轮句柄。本地正文不能借这里换成可见来源。"""
    args = arguments if isinstance(arguments, dict) else {}
    text = args.get("visible_prompt")
    source = args.get("source")
    if not isinstance(text, str) or not text.strip() or source not in ("chat", "model"):
        return {"ok": False, "tool": "stage_prompt",
                "error": {"code": "invalid_parameter", "message": "visible_prompt 不能为空，source 只能是 chat 或 model。"}}
    text = text.strip()[:4000]
    for body in app.sessions.local_bodies(session_id):
        if len(body) >= 8 and (body in text or text in body):
            return {"ok": False, "tool": "stage_prompt",
                    "error": {"code": "local_content", "message": "这段文字是本地内容，只能用它的本地句柄出图。"}}
    staged = getattr(run, "_staged", None)
    if staged is None:
        staged = run._staged = {}
    for handle, item in staged.items():
        if item["text"] == text and item["source"] == source:
            break
    else:
        handle = new_id("c_")
        staged[handle] = {"text": text, "source": source}
    print(f"stage {run.run_id} {handle} {source} {len(text)}", file=sys.stderr)
    return {"ok": True, "tool": "stage_prompt", "content_handle": handle, "source": source,
            "next": f"调用 generate_image，content_handle 填 {handle}。"}


def _stage(run, text: str, source: str, rating: str | None = None) -> str:
    staged = getattr(run, "_staged", None)
    if staged is None:
        staged = run._staged = {}
    for handle, item in staged.items():
        if item["text"] == text and item["source"] == source:
            if rating:
                item["rating"] = rating
            return handle
    handle = new_id("c_")
    staged[handle] = {"text": text, "source": source}
    if rating:
        staged[handle]["rating"] = rating
    return handle


def _planning_settings(app) -> dict:
    """14.C：设置页的规划配置；没有设置存储（测试替身）时用默认值（最严）。"""
    from services.runtime import planning

    holder = getattr(app, "planning", None)
    try:
        values = holder.current() if holder is not None else None
    except Exception:  # 读不到设置不影响对话：用默认值
        values = None
    return planning.settings(values)[0]


def _planner_for(app, session_id, run, session, multi):
    """这一轮要不要规划工具：plan 模式、执行已确认的计划、多智能体（orchestrator_todo）或用户打开了
    single_agent_tools 才有。都不满足返回 None：单 Agent 不开 plan 模式时请求和以前一致。
    重进循环（收完本地内容接着出图）沿用同一个 Planner。"""
    existing = getattr(run, "_planner", None)
    if existing is not None:
        return existing
    from services.runtime import planning

    values = _planning_settings(app)
    mode = getattr(run, "planning_mode", "execute")
    approved = getattr(run, "_approved_plan", None)
    if mode != "plan" and approved is None and not (multi and values["orchestrator_todo"]) and not values["single_agent_tools"]:
        return None
    todos, goal = planning.carried(session.get("messages"))
    seed = None
    if approved is not None:
        todos, seed = planning.seed_from_plan(approved)
    planner = planning.Planner(mode=mode, values=values, todos=todos, goal=goal,
                               local_bodies=app.sessions.local_bodies(session_id), seed_note=seed)
    run._planner = planner
    if todos and approved is not None:
        _push_saved(app, session_id, run.message_id, run,
                    {**planner.todo_event(), "message_id": run.message_id, "run_id": run.run_id})
    return planner


def _compaction_settings(app):
    """14.B：设置页的压缩配置；没有设置存储（测试替身）时用默认值。"""
    holder = getattr(app, "context", None)
    try:
        return holder.current() if holder is not None else None
    except Exception:  # 读不到设置不影响对话：用默认值
        return None


def _load_archive(app, session_id):
    """14.B：本会话之前运行存下的压缩原文（本地会话记录里，随会话文件按 12.F 落盘），session_query 可跨运行取回。"""
    from services.runtime import compaction

    try:
        return compaction.Archive.load(app.sessions.context_archive(session_id))
    except Exception:  # 读不到不影响对话：本次运行用空档案
        return compaction.Archive()


def _save_archive(app, session_id, archive) -> None:
    """本次运行新加了原文才写回本地会话记录；写不进去只记遥测（没有正文），不影响对话。"""
    if archive is None or not getattr(archive, "added", None):
        return
    try:
        app.sessions.save_context_archive(session_id, archive.dump())
    except Exception as exc:
        telemetry.record("context.archive_save_failed", error_code=type(exc).__name__)


def _is_web_tool(name) -> bool:
    """宿主（网页）执行的工具：固定的几个，加上所有 module 表单工具（#86）。"""
    return name in _WEB_TOOLS or module_tools.is_module_tool(name)


def _tool_config(app, name: str) -> dict:
    try:
        return app.tools.effective(name)
    except KeyError:
        pack = module_tools.get(name)
        return module_tools.config(pack) if pack else {}


def _character_config(app) -> dict:
    return _tool_config(app, "character_image")


def _execute_module_tool(app, session_id, run, name, arguments) -> dict:
    """#53/#86：模型从对话里填表单工具的字段（没说的用默认值）；宿主过守卫、调工具代码拼提示词，登记成本轮句柄（1.1/1.2），
    再交给 generate_image。rating=adult 的工具要用户这一句里有清单声明的关键词，且只能本机出图。"""
    pack = module_tools.get(name)
    args = dict(arguments) if isinstance(arguments, dict) else {}
    source = args.pop("mode", None) or "model"
    if source not in ("chat", "model"):
        return {"ok": False, "tool": name,
                "error": {"code": "invalid_parameter", "message": "mode 只能是 chat 或 model。"}}
    rated = content_guard.rated(pack.manifest)
    info = content_guard.content(pack.manifest)
    if rated and not content_guard.consent(pack.manifest, getattr(run, "_turn_text", "")):
        # 模型不能自己开分级工具：用户这一句没有清单里的关键词就拒绝。
        return {"ok": False, "tool": name, "executed": False,
                "error": {"code": "confirm_required",
                          "message": f"“{info['label']}”默认关闭；用户这一句没有明确要求，不能开启。",
                          "hint": "改用普通工具；要用时请用户在这一句里明确说出来，或在表单里勾选确认。"}}
    for body in app.sessions.local_bodies(session_id):
        for value in args.values():
            if isinstance(value, str) and len(body) >= 8 and (body in value or (len(value) >= 8 and value in body)):
                return {"ok": False, "tool": name,
                        "error": {"code": "local_content", "message": "字段里有本地内容，只能用它的本地句柄出图。"}}
    try:
        composed = module_tools.compose(pack, args, _tool_config(app, name))
    except content_guard.GuardError as exc:
        return {"ok": False, "tool": name, "executed": False, "error": exc.public()}
    if composed.get("local_resource") is True:
        # 库里的提示词不回给模型：不带 prompt，不 _stage，不 add_content。与 comfy_image 无关。
        return {"ok": False, "tool": name, "executed": False,
                "error": {"code": "panel_only", "message": "这个工具只在侧栏面板里生成，不会返回已保存的提示词。"}}
    rating = composed["rating"]
    handle = _stage(run, composed["prompt"], source, rating if rated else None)
    print(f"module tool {name} {run.run_id} {handle} {source} {len(composed['prompt'])} {rating}", file=sys.stderr)
    out = {"ok": True, "tool": name, "content_handle": handle, "source": source,
           "summary": composed["summary"], "used_defaults": composed["used_defaults"], "rating": rating,
           "next": f"调用 generate_image，content_handle 填 {handle}；要多张时先 plan_images，再逐张调用。"}
    if rated:
        out["next"] += " 分级内容只能用本机 ComfyUI：backend 不填。"
    else:
        out["prompt"] = composed["prompt"]
    return out


def _execute_character(app, session_id, run, arguments) -> dict:
    return _execute_module_tool(app, session_id, run, "character_image", arguments)


def start_character(app, session_id: str, body) -> Run:
    """旧接口 /api/sessions/<id>/character：等于 character_image 的表单出图。"""
    return start_form_tool(app, session_id, "character_image", body)


_CHARACTER_TOOL = "character_image_adult"
_SEED_MAX = 2**31 - 1


def _form_character(name: str, body, seed, count: int):
    """角色表单才收 character。表单文字用已经过内容检查的那一份，不采用对象里的第二份。"""
    if name != _CHARACTER_TOOL:
        return None
    if isinstance(seed, int) and not isinstance(seed, bool):
        if seed > _SEED_MAX or seed + count - 1 > _SEED_MAX:
            raise RequestError(400, "invalid_parameter", "种子太大了。")
    raw = body.get("character") if isinstance(body, dict) else None
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise RequestError(400, "invalid_parameter", "角色资料要是对象。")
    try:
        encoded = json.dumps(raw, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        raise RequestError(400, "invalid_parameter", "角色资料要是对象。") from exc
    if len(encoded) > 20000:
        raise RequestError(400, "invalid_parameter", "角色资料太大。")
    try:
        meta = character_png.build_meta(raw, body.get("fields") if isinstance(body, dict) else {})
    except character_png.MetaError as exc:
        raise RequestError(400, "invalid_parameter", exc.message) from exc
    if isinstance(seed, int) and not isinstance(seed, bool):
        meta["seed"] = seed
    return meta


def _character_image_meta(template, index: int, planned, previous):
    if not isinstance(template, dict):
        return None
    meta = dict(template)
    fields = template.get("fields")
    if isinstance(fields, dict):
        meta["fields"] = dict(fields)
    if isinstance(planned, int) and not isinstance(planned, bool):
        meta["seed"] = planned
    if index <= 0:
        return meta
    if isinstance(previous, int) and not isinstance(previous, bool):
        meta["parent_seed"] = previous
    else:
        meta.pop("parent_seed", None)
    return meta


def _artifact_seed(session_id: str, artifact_id: str):
    try:
        record = image_run.artifact_store().get(session_id, artifact_id) or {}
    except Exception as exc:
        print(f"character png seed skipped {type(exc).__name__}", file=sys.stderr)
        return None
    seed = record.get("seed")
    if isinstance(seed, bool) or not isinstance(seed, int) or not 0 <= seed <= _SEED_MAX:
        return None
    return seed


def _png_target(path: str, media) -> bool:
    if isinstance(media, str) and media.startswith("image/") and media not in ("image/png", "image/x-png"):
        return False
    return path.lower().endswith(".png") or media in ("image/png", "image/x-png")


def _stamp_character_png(session_id: str, result: dict, meta: dict, run) -> None:
    """打完 adult_ 前缀后再写入。失败只记一行，不让已经生成的图作废。"""
    artifact_id = str((result or {}).get("artifact_id") or "")
    stamped = dict(meta)
    fields = meta.get("fields")
    if isinstance(fields, dict):
        stamped["fields"] = dict(fields)
    if artifact_id:
        actual = _artifact_seed(session_id, artifact_id)
        if actual is not None:
            stamped["seed"] = actual
        try:
            path, media = image_run.open_artifact(session_id, artifact_id)
            if path and _png_target(path, media):
                character_png.embed_file(path, stamped)
        except Exception as exc:
            print(f"character png stamp failed {type(exc).__name__}", file=sys.stderr)
    seed = stamped.get("seed")
    if isinstance(seed, int) and not isinstance(seed, bool) and 0 <= seed <= _SEED_MAX:
        run._last_image_seed = seed


def start_form_tool(app, session_id: str, name: str, body) -> Run:
    """#53/#86 网页表单：不经过对话模型，按字段拼提示词、报张数、逐张 generate_image。
    privacy=chat：字段是用户自己写在页面上的文字（1.1），会作为聊天消息保存；
    privacy=local：拼好的提示词存成本地内容（1.3），消息里只写“本地提示词”，第三方出图按 remote_local_prompt。
    rating=adult 的工具：body.confirmed 必须是 true，且只能本机出图。"""
    pack = module_tools.get(name)
    if pack is None or not (pack.manifest.get("ui") or {}).get("form"):
        raise RequestError(404, "not_found", "没有这个表单工具。")
    body = body if isinstance(body, dict) else {}
    privacy = body.get("privacy") or "chat"
    if privacy not in ("chat", "local"):
        raise RequestError(400, "invalid_parameter", "privacy 只能是 chat 或 local。")
    backend = body.get("backend") or "local"
    if backend not in ("local", "remote"):
        raise RequestError(400, "invalid_parameter", "backend 只能是 local 或 remote。")
    count = body.get("count", 1)
    if not isinstance(count, int) or isinstance(count, bool) or not 1 <= count <= 20:
        raise RequestError(400, "invalid_parameter", "张数要是 1 到 20 的整数。")
    aspect = body.get("aspect_ratio") or "1:1"
    if aspect not in _ASPECTS:
        raise RequestError(400, "invalid_parameter", "画幅只能是 1:1、16:9、9:16。")
    seed = body.get("seed")
    if seed is not None and not (isinstance(seed, int) and not isinstance(seed, bool) and seed >= 0):
        raise RequestError(400, "invalid_parameter", "seed 要是非负整数。")
    info = content_guard.content(pack.manifest)
    rated = info["rating"] == content_guard.RATING_ADULT
    if rated and body.get("confirmed") is not True:
        raise RequestError(400, "confirm_required", f"“{info['label']}”默认关闭，要先在弹窗里确认开启。")
    if rated and backend != "local":
        # 宿主强制：分级内容只走本机 ComfyUI，与工具代码无关。
        try:
            settings = image_run.remote_settings()
            egress.blocked("remote_image", settings.get("remote_base_url"), "nsfw_backend_not_allowed",
                           local_derived=privacy == "local", tool=name)
        except Exception:  # 记录失败不影响拒绝
            pass
        raise RequestError(400, "nsfw_backend_not_allowed",
                           f"“{info['label']}”只能用本机 ComfyUI 出图；第三方出图服务大多禁止 NSFW 内容，发过去可能违反其服务条款。")
    try:
        composed = module_tools.compose(pack, body.get("fields") or {}, _tool_config(app, name))
    except content_guard.GuardError as exc:
        raise RequestError(400, exc.code, exc.message) from exc
    # local_resource：缺省仍按上面解析。remote 直接拒绝，不进可以改成 confirm 的第三方路径；
    # count 不是 1 也不收成一张。privacy 即使传来 chat 也改成 local，不因此 400。
    local_resource = composed.get("local_resource") is True
    if local_resource:
        if backend == "remote":
            raise RequestError(400, "local_prompt_remote_refused", "这次出图只能用本机 ComfyUI，不能发给第三方。")
        if count != 1:
            raise RequestError(400, "invalid_parameter", "这次只能出 1 张。")
        privacy = "local"
        backend = "local"
    generation = composed.get("generation") if local_resource and isinstance(composed.get("generation"), dict) else None
    expect = None
    if generation is not None:
        from services.tools import packs as tool_packs

        lists = tool_packs.authorized_library(pack)
        # 版本核对用的读取操作必须在授权名单里。不在名单里就不进沙箱。
        if "read_version" not in lists["panel_ops"] and "read_version" not in lists["host_ops"]:
            raise RequestError(400, "library_conflict", "库里的这一版和刚读到的不一致。")
        snapped = _library_call(pack, app, "read_version", {"version_id": generation["version_id"]})
        version = _read_version_fields(snapped)
        # 不一致就不提交，也不 commit_version。版本留在 pending。
        if version is None or not _version_matches(composed["prompt"], generation, version):
            raise RequestError(400, "library_conflict", "库里的这一版和刚读到的不一致。")
        expect = _immutable_expect(version)
        latent = version.get("latent") if isinstance(version.get("latent"), dict) else {}
        if isinstance(latent.get("width"), int) and isinstance(latent.get("height"), int):
            aspect = _nearest_aspect(latent["width"], latent["height"])
    character = _form_character(name, body, seed, count)
    if character is not None and seed is None:
        seed = character["seed"]
    title = module_tools.describe(pack)["title"]
    where = "本机 ComfyUI" if backend == "local" else "第三方出图"
    mode = f"{info['label']}，" if rated else ""
    if local_resource:
        text = f"{title}出图（1 张，本机 ComfyUI）"
    elif privacy == "local" or rated:
        text = f"{title}出图（{mode}{'本地提示词，' if privacy == 'local' else ''}{count} 张，{where}）"
    else:
        text = f"{title}出图（{count} 张，{where}）：{composed['summary']}"
    message_id = new_id("m_")
    run = Run(session_id, message_id)
    run.agent_mode = "single"
    try:
        assistant = app.sessions.append_turn(session_id, text, run.run_id, [])
    except StoreError as exc:
        if exc.message == "busy":
            raise RequestError(409, "busy", "这一会话还在回答，先停止再发送。") from exc
        raise RequestError(404, "not_found", "找不到这个会话。") from exc
    run.message_id = assistant["message_id"]
    app.runs.add(run)
    run.push({"type": EVENT_RUN_STARTED, "run_id": run.run_id, "message_id": run.message_id, "session_id": session_id})
    telemetry.record("web.request", trace_id=run.run_id, method="POST",
                     path=f"/api/sessions/{session_id}/tools/{name}/run", session_id=session_id,
                     message_id=run.message_id, modalities=["text"])
    plan = {"prompt": composed["prompt"], "privacy": privacy, "backend": backend, "count": count,
            "aspect": aspect, "seed": seed, "explicit_backend": "backend" in body,
            "rating": content_guard.RATING_ADULT if rated else None, "character": character}
    if local_resource:
        plan["local_resource"] = True
        plan["privacy"] = "local"
        plan["backend"] = "local"
        plan["count"] = 1
        plan["tool"] = name
        if generation is not None:
            plan["generation"] = generation
            plan["version_id"] = generation["version_id"]
            plan["expect"] = expect
    threading.Thread(target=_character_run, args=(app, session_id, run.message_id, run, plan), daemon=True).start()
    return run


# #101：内置工具面板里的本地草稿（ui.panel.local_draft）。正文只在本机网页和宿主之间往返，
# 从不进对话模型；只认这个工具自己登记（origin）的、仍有效的 image_prompt 文字句柄。
DRAFT_MAX_CHARS = 8000


def _draft_pack(name: str):
    pack = module_tools.panel_pack(name)
    spec = module_tools._packs().panel_spec(pack.manifest) if pack is not None else None
    if pack is None or not pack.builtin or not spec or spec.get("local_draft") is not True \
            or "ui" not in pack.effective():
        raise RequestError(404, "not_found", "这个工具没有本地草稿面板。")
    return pack


def _draft_record(app, session_id: str, name: str, handle: str) -> dict:
    _draft_pack(name)
    info = app.sessions.content_info(session_id, handle)
    if not info or info.get("type") != "text" or info.get("purpose") != "image_prompt" \
            or app.sessions.content_origin(session_id, handle) != name:
        raise RequestError(404, "not_found", "找不到这份本地草稿。")
    if info.get("state") != "active":
        raise RequestError(410, "handle_expired", "这份本地草稿已过期或已作废。")
    return info


def _draft_text(body) -> str:
    text = body.get("text") if isinstance(body, dict) else None
    if not isinstance(text, str) or not text.strip():
        raise RequestError(400, "invalid_parameter", "提示词不能是空的。")
    text = text.strip()
    if len(text) > DRAFT_MAX_CHARS:
        raise RequestError(400, "invalid_parameter", f"提示词最多 {DRAFT_MAX_CHARS} 个字。")
    return text


def draft_read(app, session_id: str, name: str, handle: str) -> dict:
    """本机网页读草稿正文（同源、会话属主已核对）。不经模型。"""
    info = _draft_record(app, session_id, name, handle)
    return {"handle": handle, "tool": name, "text": app.sessions.content_text(session_id, handle) or "",
            "size": info.get("size"), "expires_at": info.get("expires_at")}


def draft_save(app, session_id: str, name: str, handle: str, body) -> dict:
    """保存编辑后的正文：原句柄原地更新，回给网页的只有公开字段。"""
    _draft_record(app, session_id, name, handle)
    text = _draft_text(body)
    try:
        info = app.sessions.update_content(session_id, handle, text, origin=name)
    except StoreError as exc:
        raise RequestError(409, "conflict", exc.message) from exc
    print(f"tool_draft save {session_id} {name} {handle} {len(text)}", file=sys.stderr)
    return {"ok": True, "handle": handle, "size": info.get("size"), "saved": True}


def start_tool_draft(app, session_id: str, name: str, handle: str, body) -> Run:
    """面板里点「出图」：先保存（带了 text 时），再按这枚本地句柄逐张 generate_image。
    走和表单工具 privacy=local 相同的宿主出图路径：本机 ComfyUI 直接出；第三方按 remote_local_prompt
    逐句柄逐主机确认（_remote_consent）。消息里只写“本地提示词”，没有正文。"""
    pack = _draft_pack(name)
    _draft_record(app, session_id, name, handle)
    body = body if isinstance(body, dict) else {}
    if "text" in body:
        draft_save(app, session_id, name, handle, body)
    backend = body.get("backend") or "local"
    if backend not in ("local", "remote"):
        raise RequestError(400, "invalid_parameter", "backend 只能是 local 或 remote。")
    count = body.get("count", 1)
    if not isinstance(count, int) or isinstance(count, bool) or not 1 <= count <= 20:
        raise RequestError(400, "invalid_parameter", "张数要是 1 到 20 的整数。")
    aspect = body.get("aspect_ratio") or "1:1"
    if aspect not in _ASPECTS:
        raise RequestError(400, "invalid_parameter", "画幅只能是 1:1、16:9、9:16。")
    title = module_tools.describe(pack)["title"]
    where = "本机 ComfyUI" if backend == "local" else "第三方出图"
    text = f"{title}出图（本地提示词，{count} 张，{where}）"
    message_id = new_id("m_")
    run = Run(session_id, message_id)
    run.agent_mode = "single"
    try:
        assistant = app.sessions.append_turn(session_id, text, run.run_id, [])
    except StoreError as exc:
        if exc.message == "busy":
            raise RequestError(409, "busy", "这一会话还在回答，先停止再发送。") from exc
        raise RequestError(404, "not_found", "找不到这个会话。") from exc
    run.message_id = assistant["message_id"]
    app.runs.add(run)
    run.push({"type": EVENT_RUN_STARTED, "run_id": run.run_id, "message_id": run.message_id, "session_id": session_id})
    telemetry.record("web.request", trace_id=run.run_id, method="POST",
                     path=f"/api/sessions/{session_id}/tools/{name}/drafts/{handle}/generate", session_id=session_id,
                     message_id=run.message_id, modalities=["text"])
    plan = {"prompt": "", "handle": handle, "privacy": "local", "backend": backend, "count": count,
            "aspect": aspect, "seed": None, "explicit_backend": "backend" in body, "rating": None,
            "done_text": "已按编辑后的本地提示词生成 {} 张图。"}
    plan["done_text"] = plan["done_text"].format(count)
    threading.Thread(target=_character_run, args=(app, session_id, run.message_id, run, plan), daemon=True).start()
    return run


def _nearest_aspect(width: int, height: int) -> str:
    """只用来满足画幅枚举，不决定像素。1024×1280 的最近桶是 1:1。"""
    import math

    ratio = width / height
    best = min(_ASPECTS, key=lambda name: abs(math.log(ratio) - math.log(_ASPECT_RATIO[name])))
    return best


_ASPECT_RATIO = {"1:1": 1.0, "16:9": 16 / 9, "9:16": 9 / 16}


def _library_call(pack, app, op: str, body: dict, revision=None) -> dict:
    """宿主调用工具的 library()。

    职责：已安装工具进沙箱。内置 module 工具在本进程调用（代码本来就在仓库里）。
    不 import 已安装的 tool.py。参数和返回值里都不放安装路径。
    参数：``pack`` 是工具；``app`` 是宿主；``op`` 和 ``body`` 是库操作；``revision`` 可选。
    返回值：library() 的对象。不是对象时为空对象。
    副作用：可能启动沙箱子进程，或调用内置工具的 library。
    """
    payload = {"op": op, "body": body}
    if revision is not None:
        payload["revision"] = revision
    ctx = module_tools._ctx(pack, _tool_config(app, pack.name))
    started = time.perf_counter()
    sandboxed = not pack.builtin
    if pack.builtin:
        result = _builtin_library(pack, payload, ctx)
    else:
        from services.tools import sandbox

        result = sandbox.run(pack, payload, ctx, pack.effective(), function="library")
    try:
        from services.tools import protocol as host_protocol

        host_protocol.note_sandbox_ms((time.perf_counter() - started) * 1000, sandboxed=sandboxed)
    except Exception:
        pass
    return result if isinstance(result, dict) else {}


def _builtin_library(pack, payload: dict, ctx: dict) -> dict:
    """在本进程调用内置工具的 library()。

    职责：只给已经在宿主进程里的内置 module 工具。没有这个函数就返回和沙箱一样的错误对象。
    参数：``pack`` 是内置工具；``payload`` 是 ``{op, body, revision?}``；``ctx`` 是纯 JSON。
    返回值：工具返回的对象，或带 error 的对象。
    副作用：执行内置工具代码。不把安装路径写进参数。
    """
    try:
        module = module_tools.load_builtin(pack.module_path(), pack.folder)
    except Exception:
        return {"ok": False, "error": {"code": "tool_error", "message": "工具代码出错了。"}}
    fn = getattr(module, "library", None)
    if not callable(fn):
        return {"ok": False, "error": {"code": "tool_error", "message": "工具没有 library()。"}}
    try:
        result = fn(payload, ctx)
    except Exception:
        print(f"module tool {pack.name}.library failed", file=sys.stderr)
        return {"ok": False, "error": {"code": "tool_error", "message": "工具代码出错了。"}}
    return result if isinstance(result, dict) else {}


# library.py 的 IMMUTABLE_FIELDS。expect 必须正好是这六键，值来自 read_version 的 version。
_IMMUTABLE_FIELDS = ("prompt", "model", "lora", "steps", "latent", "seed")


def _read_version_fields(snapped) -> dict | None:
    """从沙箱 read_version 取出 version 对象。不看 revision / unlink / image_state。"""
    if not isinstance(snapped, dict) or snapped.get("ok") is False:
        return None
    error = snapped.get("error")
    if isinstance(error, dict) and error:
        return None
    version = snapped.get("version")
    if not isinstance(version, dict):
        return None
    if any(key not in version for key in _IMMUTABLE_FIELDS):
        return None
    return version


def _version_matches(prompt: str, generation: dict, version: dict) -> bool:
    """compose 的六个不可变字段必须和 version 对象逐值相等，不做类型转换。"""
    if version.get("prompt") != prompt:
        return False
    for key in _IMMUTABLE_FIELDS[1:]:
        if version.get(key) != generation.get(key):
            return False
    if "lora_stack" in version or "lora_stack" in generation:
        if version.get("lora_stack") != generation.get("lora_stack"):
            return False
    return True


def _immutable_expect(version: dict) -> dict:
    """只拷贝六键。嵌套对象另拷一份，避免事后改到库里读出来的对象。"""
    expect = {}
    for key in _IMMUTABLE_FIELDS:
        value = version[key]
        expect[key] = dict(value) if isinstance(value, dict) else value
    return expect


def _library_fail_reason(plan, error: dict | None, *, cancelled: bool) -> str | None:
    """local_resource 写回库失败时映射 reason。没有 version_id 的路径不改事件。

    职责：理由属于契约（``_RUN_REASONS``），不按某个工具的名字分支。
    参数：``plan`` 是这一轮出图计划；``error`` 是失败对象；``cancelled`` 为真时理由是 cancelled。
    返回值：契约里的 reason。没有版本要写回时沿用 ``_run_reason``。
    副作用：无。
    """
    if not isinstance(plan, dict) or not plan.get("version_id"):
        return _run_reason(plan, error, cancelled=cancelled)
    if cancelled:
        return "cancelled"
    error = error if isinstance(error, dict) else {}
    reason = error.get("reason")
    if isinstance(reason, str) and reason in _RUN_REASONS:
        return reason
    message = str(error.get("message") or "")
    code = str(error.get("code") or "")
    lowered = message.lower()
    if (
        "等待超时" in message
        or "超时" in message
        or "timed out" in lowered
        or "timeout" in lowered
        or code in ("timeout", "comfy_timeout")
    ):
        return "comfy_timeout"
    if "工作流不存在" in message:
        return "workflow_missing"
    if code == "template_error":
        return "template_rejected"
    if "连不上" in message or "unreachable" in lowered or code in ("unreachable", "comfy_unreachable"):
        return "comfy_unreachable"
    if code in ("comfyui_error", "provider_error", "internal_error", "comfy_rejected"):
        return "comfy_rejected"
    return "comfy_rejected"


def _library_preflight(app, plan) -> dict | None:
    """生成前做和测试连接一样的 class_type 检查。没有要写回的版本时不请求 ComfyUI。

    职责：任何 local_resource 库工具在带着 version_id 出图前都走这一次检查。
    参数：``app`` 是宿主；``plan`` 是出图计划。
    返回值：可以开始时为 None。连不上或节点缺失时是 error 对象，带 reason。
    副作用：可能请求本机 ComfyUI 的 /object_info。
    """
    if not isinstance(plan, dict) or not plan.get("version_id"):
        return None
    try:
        import tool_config

        values = app.tools.effective("comfyui")
        base = str(values.get("base_url") or "").rstrip("/")
        token = str(values.get("auth_token") or "")
        info = tool_config.read_object_info(base, token)
        workflow = values.get("image_workflow")
        classes = tool_config.workflow_class_types(str(workflow)) if workflow else []
    except Exception:
        return {"code": "comfyui_error", "message": "连不上本机 ComfyUI。", "reason": "comfy_unreachable"}
    known = set(info) if isinstance(info, dict) else set()
    missing = [name for name in classes if name not in known]
    if missing:
        return {"code": "comfyui_error", "message": "工作流里的节点在本机 ComfyUI 上没有。", "reason": "missing_nodes"}
    return None


def _commit_local_resource(app, session_id: str, run, plan: dict, last, status: str) -> None:
    """出图结束（成功、失败、取消、提交前拒绝）后把图片写回工具自己的库。

    职责：在该工具的数据目录写入 blob，可选按通用规则生成小图，核对哈希，再调用授权记录里的仅宿主提交操作。
    没有 version_id，或授权里没有 host_ops，就不提交。复制源只限这一次的新工件。
    参数：``app`` 是宿主；``session_id`` 是会话；``run`` 是这一轮；``plan`` 是出图计划；
    ``last`` 是最后一次生成结果；``status`` 是 completed、cancelled 或 failed。
    返回值：无。
    副作用：可能写 blob，并调用沙箱或内置 library。
    """
    if not plan.get("version_id"):
        return
    pack = module_tools.get(plan.get("tool") or "")
    if pack is None:
        return
    from services.tools import packs as tool_packs

    host_ops = tool_packs.authorized_library(pack)["host_ops"]
    if not host_ops:
        return
    commit_op = host_ops[0]
    expect = plan.get("expect")
    if not isinstance(expect, dict) or set(expect) != set(_IMMUTABLE_FIELDS):
        return
    generation = plan.get("generation") if isinstance(plan.get("generation"), dict) else {}
    raw = getattr(run, "_last_image_result", None)
    raw = raw if isinstance(raw, dict) else {}
    resolved = raw.get("seed")
    if isinstance(resolved, bool) or not isinstance(resolved, int) or resolved < 0:
        resolved = None
    body = {
        "version_id": plan["version_id"],
        "expect": expect,
        "status": "generated" if status == "completed" else "cancelled" if status == "cancelled" else "failed",
        "reason": None,
        "resolved_seed": resolved if status == "completed" else None,
        "image": None,
    }
    if status == "cancelled":
        body["reason"] = "cancelled"
        body["resolved_seed"] = None
    elif status != "completed":
        error = (last or {}).get("error") if isinstance(last, dict) else {}
        body["reason"] = _library_fail_reason(plan, error if isinstance(error, dict) else {}, cancelled=False)
    else:
        copied = _copy_library_blob(pack, session_id, raw, generation)
        if isinstance(copied, str):
            body["status"] = "failed"
            mapped = "blob_copy_failed" if copied == "data_dir_unavailable" else copied
            body["reason"] = mapped if mapped in _RUN_REASONS else "blob_copy_failed"
            body["resolved_seed"] = None
            body["image"] = None
        else:
            prompt_id = getattr(run, "prompt_id", None)
            # 成功的图片记录必须带非空 prompt_id。没有就不要标 generated，blob 可以留着。
            if not isinstance(prompt_id, str) or not prompt_id:
                body["status"] = "failed"
                body["reason"] = "blob_copy_failed"
                body["resolved_seed"] = None
                body["image"] = None
            else:
                copied["prompt_id"] = prompt_id
                body["image"] = copied
                body["resolved_seed"] = resolved
    if body["status"] != "generated" and body["reason"] not in _RUN_REASONS:
        body["reason"] = "comfy_rejected"
    _commit_library(pack, app, commit_op, body)


def _library_error_code(result) -> str:
    """从沙箱结果里取出错误码。

    职责：成功结果和没有 error 对象时返回空串。
    参数：``result`` 是 ``library()`` 的返回值。
    返回值：错误码，或空串。
    副作用：无。
    """
    if not isinstance(result, dict):
        return ""
    error = result.get("error")
    if not isinstance(error, dict):
        return ""
    code = error.get("code")
    return code if isinstance(code, str) else ""


def _commit_library(pack, app, op: str, body: dict) -> None:
    """把版本结果交给工具声明的仅宿主提交操作。

    职责：``image.thumb`` 能写上就写上。库不认识 ``thumb`` 而返回 ``invalid_parameter`` 且不改库时，
    去掉小图再提交一次，全图生成不因此失败。
    参数：``pack`` 是工具；``app`` 是宿主；``op`` 是授权记录 host_ops 里的提交操作；``body`` 是提交正文。
    返回值：无。
    副作用：调用 library。第一次被拒时，小图文件留在 ``blobs/``，不删除，避免误删别的版本已经引用的同一个 sha。
    """
    result = _library_call(pack, app, op, body)
    image = body.get("image")
    if not isinstance(image, dict) or "thumb" not in image:
        return
    if _library_error_code(result) != "invalid_parameter":
        return
    slim = dict(image)
    slim.pop("thumb", None)
    retried = dict(body)
    retried["image"] = slim
    _library_call(pack, app, op, retried)


def _copy_library_blob(pack, session_id: str, raw: dict, generation: dict):
    """把这一次的新图写进该工具数据目录的 blobs/<sha256>.png。

    职责：file_for → 哈希 → 临时文件 fsync → os.replace。再核对哈希。可选生成小图。失败返回 reason 字符串。
    参数：``pack`` 是工具；``session_id`` 是会话；``raw`` 是这次生成的工件；``generation`` 提供 latent 宽高。
    返回值：图片记录，或失败原因字符串。
    副作用：可能在该工具的数据目录新建 blob。不把像素写到标准输出。
    """
    import hashlib
    import tempfile

    from services.tools import sandbox

    artifact_id = str(raw.get("artifact_id") or "")
    if not artifact_id.startswith("art_"):
        return "blob_copy_failed"
    try:
        source = image_run.artifact_store().file_for(session_id, artifact_id)
    except Exception:
        return "blob_copy_failed"
    if not source or not os.path.isfile(source):
        return "blob_copy_failed"
    try:
        size = os.path.getsize(source)
    except OSError:
        return "blob_copy_failed"
    if size > 8 * 1024 * 1024:
        return "image_too_large"
    root = sandbox.pack_data_dir(pack.name)
    if not root:
        return "data_dir_unavailable"
    blob_dir = os.path.join(root, "blobs")
    try:
        os.makedirs(blob_dir, exist_ok=True)
        digest = hashlib.sha256()
        fd, tmp = tempfile.mkstemp(prefix="blob-", suffix=".part", dir=blob_dir)
        try:
            with os.fdopen(fd, "wb") as handle:
                with open(source, "rb") as incoming:
                    while True:
                        chunk = incoming.read(1024 * 1024)
                        if not chunk:
                            break
                        digest.update(chunk)
                        handle.write(chunk)
                handle.flush()
                os.fsync(handle.fileno())
            sha = digest.hexdigest()
            dest = os.path.join(blob_dir, sha + ".png")
            os.replace(tmp, dest)
            tmp = ""
        finally:
            if tmp and os.path.exists(tmp):
                os.remove(tmp)
    except OSError:
        return "blob_copy_failed"
    check = hashlib.sha256()
    with open(dest, "rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            check.update(chunk)
    if check.hexdigest() != sha:
        try:
            os.remove(dest)
        except OSError:
            pass
        return "hash_mismatch"
    latent = generation.get("latent") if isinstance(generation.get("latent"), dict) else {}
    width = latent.get("width") if isinstance(latent.get("width"), int) else raw.get("width")
    height = latent.get("height") if isinstance(latent.get("height"), int) else raw.get("height")
    record = {
        "blob": f"blobs/{sha}.png",
        "sha256": sha,
        "width": int(width or 0),
        "height": int(height or 0),
        "artifact_id": artifact_id,
        "session_id": session_id,
        "prompt_id": None,
    }
    # 小图写失败只省略 thumb。全图记录照旧，生成不因此失败。
    thumb = _library_thumb(blob_dir, dest)
    if thumb is not None:
        record["thumb"] = thumb
    return record


def _file_sha256(path: str) -> str | None:
    """按块计算文件的 sha256。

    职责：核对刚写好的 blob。
    参数：``path`` 是本地文件。
    返回值：64 位小写十六进制。读失败为 None。
    副作用：只读该文件。
    """
    import hashlib

    digest = hashlib.sha256()
    try:
        with open(path, "rb") as handle:
            while True:
                chunk = handle.read(1024 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
    except OSError:
        return None
    return digest.hexdigest()


def _write_blob_bytes(blob_dir: str, payload: bytes) -> str | None:
    """把一段字节写成 ``blobs/<sha256>.png``。

    职责：和全图同一套内容寻址。临时文件 ``fsync`` 后再 ``os.replace``。
    同名文件已在且哈希一致则复用，不覆盖别的内容。
    参数：``blob_dir`` 是工具数据目录里的 ``blobs``；``payload`` 是要写入的字节。
    返回值：sha256。失败为 None。
    副作用：可能新建一个 blob 文件。哈希不一致时只删除这次新建的文件。
    """
    import hashlib
    import tempfile

    sha = hashlib.sha256(payload).hexdigest()
    dest = os.path.join(blob_dir, sha + ".png")
    if os.path.isfile(dest):
        return sha if _file_sha256(dest) == sha else None
    tmp = ""
    try:
        fd, tmp = tempfile.mkstemp(prefix="blob-", suffix=".part", dir=blob_dir)
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, dest)
        tmp = ""
    except OSError:
        return None
    finally:
        if tmp and os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
    if _file_sha256(dest) != sha:
        try:
            os.remove(dest)
        except OSError:
            pass
        return None
    return sha


def _library_thumb(blob_dir: str, full_path: str) -> dict | None:
    """在全图旁边再存一份小 PNG。

    职责：记录 ``{blob, sha256, width, height}``。``blob`` 仍是 ``blobs/<sha256>.png``。
    全图已经不超过最长边和字节上限时，小图和全图是同一个 sha。
    参数：``blob_dir`` 是 ``blobs`` 目录；``full_path`` 是刚写好的全图。
    返回值：小图记录。解码或写盘失败为 None。
    副作用：可能新建一个 blob。不抛异常，不把像素写到标准输出。
    """
    import png_thumb

    try:
        with open(full_path, "rb") as handle:
            raw = handle.read()
        made = png_thumb.thumbnail_png(raw)
        if made is None:
            return None
        data, width, height = made
        if not isinstance(width, int) or not isinstance(height, int) or width < 1 or height < 1:
            return None
        sha = _write_blob_bytes(blob_dir, data)
        if not isinstance(sha, str) or len(sha) != 64:
            return None
        return {
            "blob": f"blobs/{sha}.png",
            "sha256": sha,
            "width": width,
            "height": height,
        }
    except Exception:
        return None


def _character_run(app, session_id, message_id, run, plan) -> None:
    started = time.monotonic()
    status = "failed"
    last = None
    telemetry.bind(run.run_id, owner="web")
    egress.attach(run.run_id, session_id=session_id, listener=_egress_listener(app, session_id, message_id, run),
                  local_bodies=lambda: app.sessions.local_bodies(session_id))
    try:
        local_resource = plan.get("local_resource") is True
        if local_resource:
            # 提示词只作为 generate() 的内部参数。不 add_content，不 _bind_image，因此没有 image_prompt 句柄。
            # comfy_image 时下面把 generation 放进 arguments；版本种子不进 arguments["seed"]。
            handle, source = "", "local"
        elif plan.get("handle"):
            handle, source = plan["handle"], "local"  # #101：面板里编辑过的本地草稿，句柄不变
        elif plan["privacy"] == "local":
            record = app.sessions.add_content(session_id, plan["prompt"], "image_prompt")
            handle, source = record["handle"], "local"
        else:
            handle, source = _stage(run, plan["prompt"], "chat", plan.get("rating")), "chat"
        run._image_plan = {"count": plan["count"], "items": []}
        template = plan.get("character") if isinstance(plan.get("character"), dict) else None
        preflight = _library_preflight(app, plan)
        if preflight is not None:
            last = {"ok": False, "error": preflight}
        for index in range(plan["count"] if preflight is None else 0):
            if run.cancel.is_set():
                break
            arguments = {"aspect_ratio": plan["aspect"]}
            planned = None
            if local_resource:
                arguments["prompt"] = plan["prompt"]
                generation = plan.get("generation")
                if isinstance(generation, dict):
                    # 版本种子只在 generation.seed 里，不放进 api.run / arguments["seed"]。
                    arguments["generation"] = generation
                elif plan["seed"] is not None:
                    planned = plan["seed"]
                    arguments["seed"] = planned
                bound = {"type": "tool_call", "name": "generate_image", "arguments": arguments}
            else:
                if plan["seed"] is not None:
                    planned = plan["seed"] + index
                    arguments["seed"] = planned
                arguments["content_handle"] = handle
                tool_call = {"name": "generate_image", "arguments": arguments}
                if source == "local":
                    bound = _bind_image(app, session_id, "", tool_call, False, run)
                else:
                    bound = _bind_submitted(plan["prompt"], tool_call)
            image_meta = _character_image_meta(template, index, planned, getattr(run, "_last_image_seed", None))
            last = _generate_bound(app, session_id, message_id, run, handle, bound, source,
                                   plan["backend"], plan["explicit_backend"], rating=plan.get("rating"),
                                   character_meta=image_meta)
            if not last.get("ok"):
                break
        done = int(getattr(run, "_images_done", 0) or 0)
        if run.cancel.is_set():
            status = "cancelled"
            _commit_local_resource(app, session_id, run, plan, last, status)
            _fail(app, session_id, message_id, run,
                  GatewayError("cancelled", HUMAN["cancelled"], reason=_run_reason(plan, None, cancelled=True)),
                  app.sessions.message_text(session_id, message_id))
        elif done >= plan["count"]:
            status = "completed"
            _commit_local_resource(app, session_id, run, plan, last, status)
            _complete(app, session_id, message_id, run, plan.get("done_text") or f"已生成 {done} 张角色图。")
        else:
            error = (last or {}).get("error") or {}
            message = str(error.get("message") or "生成失败。")
            if error.get("hint"):
                message += " 建议：" + str(error["hint"])
            if done:
                message = f"已生成 {done}/{plan['count']} 张，后面的失败了：" + message
            status = "failed"
            _commit_local_resource(app, session_id, run, plan, last, status)
            reason = _library_fail_reason(plan, error, cancelled=False)
            _fail(app, session_id, message_id, run,
                  GatewayError(str(error.get("code") or "comfyui_error"), message, reason=reason),
                  app.sessions.message_text(session_id, message_id))
    except Exception as exc:
        status = "failed"
        try:
            _commit_local_resource(app, session_id, run, plan, last, status)
        except Exception:
            pass
        _fail(app, session_id, message_id, run, GatewayError("provider_error", HUMAN["provider_error"]),
              app.sessions.message_text(session_id, message_id))
        print(f"character run failed {type(exc).__name__}", file=sys.stderr)
    finally:
        telemetry.record("run", trace_id=run.run_id, status=status, ok=status == "completed",
                         ms=int((time.monotonic() - started) * 1000), error_code=None if status == "completed" else status,
                         session_id=session_id)
        egress.detach(run.run_id)
        telemetry.bind(None)


def _image_error(handle: str, code: str, message: str, hint: str = "", backend: str = "") -> dict:
    error = {"code": code, "message": message}
    if hint:
        error["hint"] = hint
    out = {"ok": False, "tool": "generate_image", "error": error}
    if handle:
        out["content_handle"] = handle
    if backend:
        out["backend"] = backend
    return out


def _remote_consent(app, session_id, message_id, run, handle: str, base: str) -> bool:
    """1.3 + 第三方：每轮先请用户明确同意把本地提示词正文发给出图服务（不发给对话模型）。

    12.E：同意只绑定在（这一轮, 这个句柄, 这个目的主机）上；换句柄、换出图服务主机都要重新问，
    不跨轮保存（每轮新的 Run 对象），拒绝也不记住（下次调用再问）。"""
    host, _scope = egress.destination(base)
    key = (handle, host)
    granted = getattr(run, "_remote_local_ok", None)
    if not isinstance(granted, set):
        granted = run._remote_local_ok = set()
    if key in granted:
        return True
    lock = getattr(run, "_agent_confirm_lock", None)
    if lock is not None:
        lock.acquire()
    try:
        run.begin_confirm_wait()
        notice = (
            f"要把本地提示词（{handle}）的正文发给第三方出图服务 {base}。"
            "正文不会发给对话模型。确认后这一轮里同一个句柄发给同一个主机不再询问；下一轮还会再问。"
        )
        args = {"content_handle": handle, "backend": "remote"}
        summary = _confirm_egress(app, session_id, run, "generate_image", args, None)
        card = _confirm_card(run, "generate_image", args, summary)
        _push_saved(app, session_id, message_id, run, {
            "type": EVENT_TOOL_CONFIRM, "name": "generate_image", "tool": "generate_image", "arguments": args,
            "notice": notice, "egress": summary, "card": card, "message_id": message_id, "run_id": run.run_id,
        })
        _push_saved(app, session_id, message_id, run, {
            "type": EVENT_TOOL_CALL, "tool": "generate_image", "arguments": args, "status": "waiting_confirm",
            "notice": notice, "egress": summary, "card": card, "message_id": message_id, "run_id": run.run_id,
        })
        ok = run.wait_confirm()
    finally:
        if lock is not None:
            try:
                lock.release()
            except RuntimeError:
                pass
    if ok:
        granted.add(key)
    return bool(ok)


def _note_image(run, source: str, backend: str, explicit_backend: bool, result: dict | None = None) -> dict | None:
    log = getattr(run, "_image_log", None)
    if log is None:
        log = run._image_log = []
    error = None
    if isinstance(result, dict) and not result.get("ok", True) and isinstance(result.get("error"), dict):
        error = {key: str(result["error"][key]) for key in ("code", "message", "hint") if result["error"].get(key)}
    log.append({"source": source, "backend": backend, "explicit_backend": explicit_backend, "error": error})
    return result


def image_config(run) -> dict | None:
    """本轮出图配置：来源、后端、张数。没有出图尝试时返回 None。"""
    log = getattr(run, "_image_log", None)
    if not log:
        return None
    sources = sorted({item["source"] for item in log})
    backends = sorted({item["backend"] for item in log})
    total = _plan_total(run)
    done = int(getattr(run, "_images_done", 0) or 0)
    model = getattr(run, "_remote_model", "") or ""
    backend_text = "、".join(
        "本地 ComfyUI" if name == "local" else ("第三方图片 API" + (f"（{model}）" if model else "")) for name in backends
    )
    if not any(item["explicit_backend"] for item in log):
        backend_text += "（默认）"
    count_text = f"{done} 张" + (f"（计划 {total} 张）" if total else "（未指定，默认 1 张）")
    summary = "本次配置：提示词来源 " + "、".join(_SOURCE_LABEL.get(name, name) for name in sources) \
        + " · 出图 " + backend_text + " · 张数 " + count_text
    errors = []
    for item in log:
        if item.get("error") and item["error"] not in errors:
            errors.append(item["error"])
    for error in errors[:3]:
        summary += f"\n出图失败（{error.get('code')}）：{error.get('message', '')}" + (f" 建议：{error['hint']}" if error.get("hint") else "")
    out = {"prompt_source": sources, "backend": backends, "count": done, "planned": total or None, "summary": summary}
    if errors:
        out["errors"] = errors
    return out


def _push_image_config(app, session_id, message_id, run) -> None:
    config = image_config(run)
    if not config or getattr(run, "_config_pushed", False):
        return
    run._config_pushed = True
    event = {"type": EVENT_IMAGE_CONFIG, "message_id": message_id, "run_id": run.run_id}
    event.update(config)
    _push_saved(app, session_id, message_id, run, event)


def _execute_generate_image(app, session_id, message_id, run, arguments) -> dict:
    tool_call = {
        "name": "generate_image",
        "arguments": arguments if isinstance(arguments, dict) else {},
    }
    handle = _named_handle(tool_call)
    raw_backend = tool_call["arguments"].get("backend")
    backend = raw_backend or "local"
    if backend not in ("local", "remote"):
        return _image_error(handle, "invalid_parameter", "backend 只能是 local 或 remote。")
    staged = (getattr(run, "_staged", None) or {}).get(handle)
    if staged:
        source = staged["source"]
        bound = _bind_submitted(staged["text"], tool_call)
        return _generate_bound(app, session_id, message_id, run, handle, bound, source, backend, bool(raw_backend),
                               rating=staged.get("rating"))
    block = _handle_block(app, session_id, tool_call, run)
    if block == "file":
        return {
            "ok": False,
            "tool": "generate_image",
            "content_handle": handle,
            "error": {"code": "invalid_tool_call", "message": "文件内容不能用来生成图片。"},
        }
    code = block if block in _HANDLE_CODES else ""
    bound = None if code else _bind_image(app, session_id, "", tool_call, False, run)
    if bound is None:
        code = code or "handle_not_found"
        _deny_handle(app, session_id, run, handle, code, backend)
        return _image_error(handle, code, HUMAN[code], _HINTS[code])
    return _generate_bound(app, session_id, message_id, run, handle, bound, "local", backend, bool(raw_backend))


def _bound_prompt(bound) -> str:
    arguments = (bound or {}).get("arguments") if isinstance(bound, dict) else None
    return str((arguments or {}).get("prompt") or "")


def _generate_bound(app, session_id, message_id, run, handle, bound, source, backend, explicit_backend,
                    rating=None, character_meta=None) -> dict:
    # #86：分级扩展包出的角色（rating=adult）或提示词本身露骨的都算成人内容：只许本机出图，结果打 rating=adult。
    if rating != content_guard.RATING_ADULT and content_guard.looks_adult(_bound_prompt(bound)):
        rating = content_guard.RATING_ADULT
    if backend == "remote" and rating == content_guard.RATING_ADULT:
        settings = image_run.remote_settings()
        egress.blocked("remote_image", settings.get("remote_base_url"), "nsfw_backend_not_allowed",
                       local_derived=source == "local", handle=handle, tool="generate_image")
        return _note_image(run, source, backend, explicit_backend, _image_error(
            handle, "nsfw_backend_not_allowed",
            "成人/露骨内容只能用本机 ComfyUI 出图，不发给第三方出图服务。",
            "第三方出图服务大多禁止 NSFW 内容，发过去可能违反其服务条款、导致账号被封；改用本机 ComfyUI（backend 不填）。",
            backend,
        ))
    if backend == "remote":
        settings = image_run.remote_settings()
        import remote_image

        problem = remote_image.check_ready(settings)
        if problem:
            problem["content_handle"] = handle
            return _note_image(run, source, backend, explicit_backend, problem)
        run._remote_model = str(settings.get("remote_model") or "")
        if source == "local":
            if settings.get("remote_local_prompt") != "confirm":
                egress.blocked("remote_image", settings.get("remote_base_url"), "local_prompt_remote_refused",
                               local_derived=True, handle=handle, tool="generate_image")
                return _note_image(run, source, backend, explicit_backend, _image_error(
                    handle, "local_prompt_remote_refused",
                    "本地提示词（1.3）默认不发给第三方出图服务。",
                    "改用本机 ComfyUI 出图（backend 不填）；或让我用聊天里的文字/我写的提示词出图；"
                    "确实要发时在 设置 → 工具 → generate_image 把 remote_local_prompt 改成 confirm，之后每轮会先请你确认。",
                    backend,
                ))
            if not _remote_consent(app, session_id, message_id, run, handle, str(settings.get("remote_base_url") or "")):
                egress.blocked("remote_image", settings.get("remote_base_url"), "user_declined",
                               local_derived=True, handle=handle, tool="generate_image")
                return _note_image(run, source, backend, explicit_backend, _image_error(
                    handle, "user_declined", "你没有同意把本地提示词发给第三方出图服务。", "可以改用本机 ComfyUI 出图。", backend))
    bound_args = dict(bound.get("arguments") or {})
    if backend == "remote":
        bound_args["backend"] = "remote"
    if run.cancel.is_set():
        return {
            "ok": False,
            "tool": "generate_image",
            "content_handle": handle,
            "error": {"code": "cancelled", "message": HUMAN["cancelled"]},
        }
    with egress.note(local_derived=source == "local", handle=handle, tool="generate_image"):
        result = _run_image(app, session_id, message_id, run, bound_args)
    if isinstance(result, dict):
        run._last_image_result = result
    public = _public_generate_result(result, handle)
    _note_image(run, source, backend, explicit_backend, public)
    public["prompt_source"] = source
    public["backend"] = backend
    if public.get("ok") and rating == content_guard.RATING_ADULT:
        marked = image_run.mark_rating(session_id, str(result.get("artifact_id") or ""), content_guard.RATING_ADULT)
        if marked:
            result = dict(result, rating=content_guard.RATING_ADULT, url=marked.get("url") or result.get("url"))
        public["rating"] = content_guard.RATING_ADULT
    if public.get("ok") and isinstance(character_meta, dict):
        _stamp_character_png(session_id, result, character_meta, run)
    if public.get("ok"):
        run._images_done = getattr(run, "_images_done", 0) + 1
        public["images_done_this_turn"] = run._images_done
        total = _plan_total(run)
        if total:
            public["images_total"] = total
            public["images_remaining"] = max(0, total - run._images_done)
        _push_saved(app, session_id, message_id, run, _artifact_event(message_id, result))
        app.sessions.update_message(
            session_id, message_id, text=app.sessions.message_text(session_id, message_id), status="running", error=None,
        )
    return public


def _run_image(app, session_id, message_id, run, arguments) -> dict:
    base = image_run.comfy_base()
    with run._state_lock:
        run._progress_key = None

    def on_event(event: dict) -> None:
        if not isinstance(event, dict):
            return
        if event.get("type") == "submitted":
            prompt_id = event.get("prompt_id")
            if isinstance(prompt_id, str) and prompt_id and base:
                run.note_comfy(prompt_id, base)
            return
        if event.get("type") != "progress" or run.cancel.is_set():
            return
        progress = _public_progress(event)
        if progress is None:
            return
        key = (progress.get("value"), progress.get("max"), progress.get("percent"))
        if not run.accept_progress(key):
            return
        progress["message_id"] = message_id
        _push_saved(app, session_id, message_id, run, progress)

    started = time.monotonic()
    result = image_run.generate(session_id, arguments, on_event)
    _emit_runtime(
        app, session_id, message_id, run,
        {
            "kind": "tool",
            "name": "generate_image",
            "ms": int((time.monotonic() - started) * 1000),
            "ok": bool(isinstance(result, dict) and result.get("ok")),
        },
        persist=True,
    )
    return result if isinstance(result, dict) else {"ok": False}


def _artifact_event(message_id: str, result: dict) -> dict:
    return {
        "type": EVENT_ARTIFACT,
        "artifact_id": result.get("artifact_id"),
        "media": result.get("type") or "image",
        "media_type": result.get("media_type"),
        "width": result.get("width"),
        "height": result.get("height"),
        "url": result.get("url"),
        "message_id": message_id,
        **({"rating": result["rating"]} if result.get("rating") else {}),
    }


def _public_generate_result(result: dict, handle: str) -> dict:
    if not isinstance(result, dict) or not result.get("ok"):
        error = result.get("error") if isinstance(result, dict) else None
        error = error if isinstance(error, dict) else {}
        code = str(error.get("code") or "comfyui_error")
        message = str(error.get("message") or "生成失败。")
        if "已经生成" in message:
            message = "生成失败。"
        public = {
            "ok": False,
            "tool": "generate_image",
            "error": {"code": code, "message": message},
        }
        hint = error.get("hint") or _comfy_hint(code, message)
        if hint:
            public["error"]["hint"] = str(hint)
        reason = error.get("reason")
        if isinstance(reason, str) and reason:
            public["error"]["reason"] = reason
        if handle:
            public["content_handle"] = handle
        return public
    public = {
        "ok": True,
        "tool": "generate_image",
        "artifact_id": result.get("artifact_id"),
        "media": result.get("type") or "image",
        "media_type": result.get("media_type"),
        "width": result.get("width"),
        "height": result.get("height"),
        "url": result.get("url"),
    }
    if handle:
        public["content_handle"] = handle
    return public


def _finish_skill_page(app, session_id: str, message_id: str, run: Run, text: str, tool_call: dict) -> str:
    name = 'build_skill_page'
    with telemetry.span("tool", name=name, via="web") as fields:
        status = _finish_skill_page_inner(app, session_id, message_id, run, text, tool_call)
        fields["status"] = status
        fields["ok"] = status not in ("failed", "cancelled")
        if not fields["ok"]:
            fields["error_code"] = _run_error_code(app, session_id, message_id) or status
        return status


def _finish_skill_page_inner(app, session_id: str, message_id: str, run: Run, text: str, tool_call: dict) -> str:
    arguments = tool_call.get("arguments") if isinstance(tool_call.get("arguments"), dict) else {}
    _push_saved(app, session_id, message_id, run, {
        "type": EVENT_TOOL_CALL,
        "tool": "build_skill_page",
        "arguments": _public_args(arguments),
        "status": "running",
        "message_id": message_id,
        "run_id": run.run_id,
    })
    if run.cancel.is_set():
        return _error_finish(app, session_id, message_id, run, "cancelled", HUMAN["cancelled"], text)
    problem = validate_arguments("build_skill_page", arguments)
    if problem:
        error = problem.get("error") if isinstance(problem.get("error"), dict) else {}
        return _error_finish(
            app, session_id, message_id, run, "invalid_tool_call",
            str(error.get("message") or HUMAN["invalid_tool_call"]), text,
        )
    started = time.monotonic()
    result = skill_page.build_page(session_id, str(arguments.get("name") or ""), arguments.get("subject"))
    _emit_runtime(
        app, session_id, message_id, run,
        {
            "kind": "tool",
            "name": "build_skill_page",
            "ms": int((time.monotonic() - started) * 1000),
            "ok": bool(isinstance(result, dict) and result.get("ok")),
        },
        persist=True,
    )
    if run.cancel.is_set():
        return _error_finish(app, session_id, message_id, run, "cancelled", HUMAN["cancelled"], text)
    if not isinstance(result, dict) or not result.get("ok") or result.get("tool") == "generate_image":
        error = result.get("error") if isinstance(result, dict) else None
        error = error if isinstance(error, dict) else {}
        return _error_finish(
            app, session_id, message_id, run,
            str(error.get("code") or "skill_error"),
            str(error.get("message") or "等距图没有做成。"),
            text,
        )
    _push_saved(app, session_id, message_id, run, {
        "type": EVENT_ARTIFACT,
        "artifact_id": result.get("artifact_id"),
        "media": result.get("type") or "html",
        "media_type": result.get("media_type"),
        "url": result.get("url"),
        "message_id": message_id,
    })
    reply = text.strip() or "等距图已经放进这个会话。"
    app.sessions.update_message(session_id, message_id, text=reply, status="completed", error=None)
    app.sessions.refresh_memory(session_id)
    run.push({
        "type": EVENT_MESSAGE_COMPLETED,
        "text": reply,
        "message_id": message_id,
        "run_id": run.run_id,
    })
    return "completed"


def _error_finish(app, session_id: str, message_id: str, run: Run, code: str, message: str, text: str) -> str:
    _push_saved(app, session_id, message_id, run, {
        "type": EVENT_ERROR,
        "code": code,
        "message": message,
        "message_id": message_id,
    })
    _fail(app, session_id, message_id, run, GatewayError(code, message), text)
    return "cancelled" if code == "cancelled" else "failed"


def _egress_listener(app, session_id: str, message_id: str, run: Run):
    """出站审计记录（#57）推到这一轮的「数据出站」时间线，并存进消息的 egress 列表（不混进 events，回放顺序不变）。"""

    def listen(entry: dict) -> None:
        event = dict(entry)
        event["message_id"] = message_id
        event["run_id"] = run.run_id
        if entry.get("run_id") and entry.get("run_id") != run.run_id:
            event["agent_run_id"] = entry["run_id"]
        app.sessions.append_egress(session_id, message_id, event)
        run.push(event)

    return listen


_PURPOSE_LABELS = {
    "image_prompt": "出图提示词",
    "keep": "留存的本地内容",
}
_SOURCE_LABELS = {
    "local": "本地提示词（1.3，只在本机）",
    "chat": "聊天原文（1.1）",
    "model": "模型写的提示词（1.2）",
}


def _confirm_card(run: Run, name: str, args: dict, summary: dict, agent: str | None = None) -> dict:
    """12.G：宿主模板确认卡；高危组合要求二次确认（卡片推出去之前就登记到 Run 上）。"""
    card = injection.confirm_card(name, args, summary, agent=agent)
    setter = getattr(run, "require_ack", None)
    if callable(setter):
        setter(card.get("requires_ack"))
    return card


def _confirm_egress(app, session_id: str, run: Run, name: str, args: dict, base: dict | None) -> dict:
    """确认卡上的出站摘要：宿主按工具清单、当前配置和句柄记录生成，不取模型的解释文字。

    12.G：调用方带来的摘要只留白名单布尔标志（injection.SUMMARY_FLAGS），text / fixed / notice 等文字一律由这里重新生成。"""
    summary = injection.clean_summary(base)
    if not summary:
        try:
            summary = egress_preview(name, args)
        except Exception:
            summary = {"by": "host", "network": False, "reads_local": False}
    summary["by"] = "host"
    args = args if isinstance(args, dict) else {}
    destination, host, scope = "none", "", ""
    try:
        preview = egress_preview(name, args)
    except Exception:
        preview = {}
    try:
        form_tool = name != "generate_image" and module_tools.is_module_tool(name)
        if preview.get("mcp"):  # 14.A：远端 MCP 工具，目的地按清单（http 地址 / 本机沙箱）
            summary.update({"sensitive": True, "sandboxed": True, "network": bool(preview.get("network"))})
            if preview.get("mcp_host"):
                host, scope = egress.destination("https://" + str(preview["mcp_host"]))
            else:
                host, scope = egress.destination(f"//{str(preview.get('mcp_server') or 'mcp').replace('_', '-')}.mcp.localhost")
            destination = "mcp_server"
        elif (name == "generate_image" or form_tool) and (args.get("backend") or "local") == "remote":
            settings = image_run.remote_settings()
            host, scope = egress.destination(settings.get("remote_base_url"))
            destination = "third_party_image"
        elif name in ("generate_image", "generate_video") or form_tool:
            host, scope = egress.destination(image_run.comfy_base())
            destination = "comfyui"
    except Exception:
        destination = "unknown"
    if destination not in ("none", "mcp_server") or (destination == "mcp_server" and scope != "local"):
        summary["network"] = True
    summary["destination"] = destination
    if host:
        summary["destination_host"] = host
        summary["destination_scope"] = scope
    if name == disclose_mod.TOOL:
        summary["reads_local"] = True
        summary["contains_local_derived"] = True
        summary["disclose_mode"] = args.get("mode") if args.get("mode") in disclose_mod.MODES else "redacted"
    handle = args.get("content_handle") if isinstance(args.get("content_handle"), str) else ""
    if handle:
        summary["handle_id_prefix"] = handle[:6]
        staged = (getattr(run, "_staged", None) or {}).get(handle)
        if staged:
            summary["handle_source"] = staged.get("source")
        else:
            info = None
            try:
                info = app.sessions.content_info(session_id, handle)
            except Exception:
                info = None
            if info:
                summary["handle_source"] = "local"
                summary["handle_purpose"] = info.get("purpose")
                summary["reads_local"] = True
    # 12.E 固定区块：每张确认卡都有这三项，界面按固定顺序显示，模型改不了。
    summary["destination_host"] = summary.get("destination_host") or ""
    summary["handle_purpose"] = summary.get("handle_purpose") or ""
    summary["contains_local_derived"] = bool(
        summary.get("handle_source") == "local"
        or (summary.get("sandboxed") and summary.get("reads_local") and summary.get("network"))
    )
    summary["local_to_third_party"] = bool(
        summary["contains_local_derived"] and destination == "third_party_image"
    )
    summary["fixed"] = _egress_fixed(summary)
    summary["text"] = _egress_text(summary)
    summary["risk"] = "high" if injection.high_risk(summary) else "normal"
    return summary


def _egress_fixed(summary: dict) -> list[dict]:
    """确认卡固定区块（12.E #61）：出站主机、是否含本地派生内容、句柄用途。值都由宿主生成。"""
    host = summary.get("destination_host") or ""
    scope = summary.get("destination_scope") or ""
    if host:
        where = {"local": "本机", "lan": "局域网"}.get(scope, "第三方")
        host_text = f"{host}（{where}）"
    elif summary.get("network"):
        host_text = "由工具包运行时决定（每次连接记进「数据出站」）"
    else:
        host_text = "无（不联网）"
    purpose = summary.get("handle_purpose") or ""
    if purpose:
        purpose_text = f"{_PURPOSE_LABELS.get(purpose, purpose)}（{purpose}）"
    elif summary.get("handle_id_prefix"):
        purpose_text = "不是本地内容句柄"
    else:
        purpose_text = "不用句柄"
    return [
        {"key": "destination_host", "label": "出站主机", "value": host_text},
        {"key": "contains_local_derived", "label": "含本地派生内容", "value": "是" if summary.get("contains_local_derived") else "否"},
        {"key": "handle_purpose", "label": "句柄用途", "value": purpose_text},
    ]


def _egress_text(summary: dict) -> str:
    parts = []
    destination = summary.get("destination")
    host = summary.get("destination_host") or "未配置"
    scope = summary.get("destination_scope")
    if destination == "third_party_image":
        parts.append(f"会联网：发给第三方出图服务 {host}")
    elif destination == "comfyui":
        where = {"local": "本机", "lan": "局域网"}.get(scope, "第三方主机上的")
        parts.append(f"{'不出本机' if scope == 'local' else '会联网'}：提交给{where} ComfyUI（{host}）")
    elif destination == "mcp_server":
        parts.append(f"会联网：参数发给 MCP server {host}" if scope != "local"
                     else "参数交给本机沙箱里的 MCP server" + ("（它可以联网）" if summary.get("network") else ""))
        parts.append("返回内容不可信")
    elif summary.get("network"):
        parts.append("会联网")
    else:
        parts.append("不联网，只在本机执行")
    parts.append("会读取本地内容" if summary.get("reads_local") else "不读取本地内容")
    source = summary.get("handle_source")
    if source:
        label = _SOURCE_LABELS.get(source, source)
        purpose = _PURPOSE_LABELS.get(summary.get("handle_purpose") or "", "")
        parts.append(f"句柄 {summary.get('handle_id_prefix', '')}… 是{label}" + (f"，用途：{purpose}" if purpose else ""))
    if destination == "third_party_image" and source == "local":
        parts.append("本地提示词正文会发给出图服务，但不会发给对话模型")
    return "；".join(parts) + "。"


def _push_saved(app, session_id: str, message_id: str, run: Run, event: dict) -> None:
    app.sessions.append_event(session_id, message_id, event)
    run.push(event)


def _emit_runtime(app, session_id: str, message_id: str, run: Run, entry: dict, *, persist: bool) -> None:
    kind = entry.get("kind") or entry.get("type") or "status"
    if kind not in ("model", "tool", "status"):
        kind = "status"
    event = {
        "type": EVENT_RUNTIME_STEP,
        "run_id": run.run_id,
        "message_id": message_id,
        "kind": kind,
        "name": entry.get("name") or entry.get("model") or "",
        "ms": entry.get("ms"),
        "step": entry.get("step"),
        "ok": entry.get("ok"),
        "label": entry.get("label") or "",
    }
    if persist:
        app.sessions.append_runtime(session_id, message_id, event)
    run.push(event)
    return event


def _public_progress(event: dict) -> dict | None:
    progress = {"type": EVENT_PROGRESS}
    if event.get("max"):
        progress["value"] = int(round(float(event.get("value") or 0)))
        progress["max"] = int(round(float(event["max"])))
    if event.get("percent") is not None:
        progress["percent"] = int(event["percent"])
    if "value" not in progress and "percent" not in progress:
        return None
    return progress


def _latest_user(session: dict) -> tuple[str, str, list]:
    for message in reversed(session.get("messages") or []):
        if message.get("role") != "user":
            continue
        attachments = [
            item for item in (message.get("attachments") or [])
            if isinstance(item, dict)
        ]
        if (message.get("text") or "").strip() or attachments:
            return message.get("message_id") or "", message.get("text") or "", attachments
    return "", "", []


def _has_image_attachment(attachments) -> bool:
    for item in attachments or []:
        if isinstance(item, dict) and item.get("kind") == "image":
            return True
    return False


def _open_prompt_request(text: str) -> bool:
    lowered = (text or "").lower()
    if not any(marker in lowered for marker in _OPEN_MARKERS):
        return False
    return "图" in text or "comfy" in lowered or any(marker in text for marker in _IMAGE_MARKERS)


_PROMPT_FROM_IMAGE_MARKERS = (
    "读出提示词",
    "抽出提示词",
    "提取提示词",
    "嵌入的提示词",
    "嵌入提示词",
    "图里的提示词",
    "图片里的提示词",
    "从这张图读",
    "从图片读",
    "读图提示",
    "prompt_from_image",
    "a1111",
    "parameters",
)


def _prompt_from_image_request(text: str) -> bool:
    """#101：用户要从图里读嵌入提示词（不是普通出图）。走对话工具，不走出图快捷切片。"""
    lowered = (text or "").lower()
    if any(marker in text for marker in _PROMPT_FROM_IMAGE_MARKERS):
        return True
    if any(marker in lowered for marker in ("a1111", "novelai", "comfyui prompt", "embedded prompt")):
        return True
    # 「从…图…提示词」且没有明确只要出图
    if "提示词" in text and ("图" in text) and any(w in text for w in ("读", "抽", "提取", "解析", "拿")):
        return True
    return False


def _image_request(text: str, attachments=None) -> bool:
    if any(marker in text for marker in _SCHEDULE_MARKERS):
        return False
    if _skill_figure(text):
        return False
    # 「只抽/不要出图」即使句子里有「出图」字样，也不算出图请求。
    if any(m in text for m in ("不要出图", "只抽", "只读嵌入", "只读提示")) and not any(
        m in text for m in ("并生成", "再生成", "生成一张", "生成一幅", "画一张", "来一张")
    ):
        return False
    if any(marker in text for marker in _VISION_MARKERS):
        if not any(marker in text for marker in _IMAGE_MARKERS) and "comfy" not in text.lower():
            return False
    if _has_image_attachment(attachments):
        return "comfy" in text.lower() or any(marker in text for marker in _IMAGE_MARKERS)
    if "comfy" in text.lower():
        return True
    if "图片" in text and any(word in text for word in ("生成", "画")):
        return True
    return any(marker in text for marker in _IMAGE_MARKERS)


def _wants_images(purpose: str, user_text: str) -> bool:
    if purpose == "image_prompt":
        return True
    return any(marker in user_text for marker in _SCHEDULE_MARKERS) and (
        "图" in user_text or any(marker in user_text for marker in _IMAGE_MARKERS)
    )


def _skill_figure(text: str) -> bool:
    lowered = text.lower()
    return any(marker in lowered for marker in _SKILL_MARKERS)


def _handle_line(handle: str) -> str:
    return f"本地内容句柄 {handle}。正文留在本机。"


_NUDGE_LINE = (
    "这是出图请求，请现在调用工具，不要只回复文字，不要让用户在聊天里贴提示词，也不要追问变体。"
    "要多张时先调用 plan_images（count 按用户请求）；还没有提示词句柄时调用 accept_local_content"
    "（purpose=image_prompt，kind=text），它会在用户本机弹出输入框，正文不经过你；拿到句柄后逐张调用 generate_image。"
)

_OPEN_NUDGE_LINE = (
    "这是出图请求，请现在调用工具，不要只回复文字。用户要直接用聊天里的文字时调用 stage_prompt（source=chat），"
    "要你写或优化提示词时写好后调用 stage_prompt（source=model）；拿到句柄后调用 generate_image，"
    "用户要第三方/云端出图时 backend 填 remote。要多张时先调用 plan_images。"
)


def _continue_line(done: int, total: int, handle: str) -> str:
    return (
        f"已生成 {done}/{total} 张，还差 {total - done} 张。请继续调用 generate_image 生成第 {done + 1} 张，"
        f"content_handle 用同一个本地句柄 {handle}，一次调用一张；全部完成后再回答。"
    )


def _ready_line(handle: str) -> str:
    return f"本地内容句柄 {handle} 已就绪。请调用 generate_image，content_handle 填这个句柄。不要写画面描述。"


def _kept_line(handle: str, kind: str, size: int) -> str:
    return f"本地内容句柄 {handle} 已就绪。种类 {kind}，大小 {size}。不要索取正文或文件字节。"


def _accept_args(tool_call) -> tuple[str, str]:
    purpose = "keep"
    kind = "text"
    raw = tool_call.get("arguments") if isinstance(tool_call, dict) else None
    if isinstance(raw, dict):
        if raw.get("purpose") in ("image_prompt", "keep"):
            purpose = raw["purpose"]
        if raw.get("kind") in ("text", "file"):
            kind = raw["kind"]
    return purpose, kind


def _named_handle(tool_call) -> str:
    raw = tool_call.get("arguments") if isinstance(tool_call, dict) else None
    if not isinstance(raw, dict):
        return ""
    named = raw.get("content_handle")
    return named.strip() if isinstance(named, str) else ""


def _picture_draft(text: str) -> str:
    found = None
    for marker in _DRAFT_MARKERS:
        position = text.find(marker)
        if position >= 0 and (found is None or position < found[0]):
            found = (position, marker)
    draft = text if found is None else text[found[0] + len(found[1]):]
    return draft.strip().strip("\"'“”「」『』 \n\t")


def _handle_block(app, session_id: str, tool_call, run=None) -> str:
    """模型点名的句柄能不能拿来出图。返回 "" / "file" / HANDLE_ERRORS 里的错误码。只检查，不消费。"""
    if not isinstance(tool_call, dict) or tool_call.get("name") != "generate_image":
        return ""
    named = _named_handle(tool_call)
    if not named:
        return ""
    info = app.sessions.content_info(session_id, named)
    if info is None:
        return "handle_not_found"
    if info.get("kind") == "file":
        return "file"
    _record, code = app.sessions.resolve_content(
        session_id, named, tool="generate_image", run_id=getattr(run, "run_id", None), consume=False,
    )
    return "" if code == "ok" else code


def _call_backend(tool_call) -> str:
    raw = tool_call.get("arguments") if isinstance(tool_call, dict) else None
    backend = raw.get("backend") if isinstance(raw, dict) else None
    return backend if backend in ("local", "remote") else "local"


def _deny_handle(app, session_id: str, run, handle: str, code: str, backend: str = "local") -> None:
    """句柄被拒：记一条出站审计（被拦下，没有读正文）和一条安全事件。只记句柄前 6 位。"""
    try:
        if backend == "remote":
            channel, url = "remote_image", image_run.remote_settings().get("remote_base_url")
        else:
            channel, url = "comfyui_local", image_run.comfy_base()
        egress.blocked(channel, url, code, local_derived=True, handle=handle or None, tool="generate_image")
    except Exception as exc:  # 审计失败不改变拒绝结果
        print(f"handle audit failed {type(exc).__name__}", file=sys.stderr)
    telemetry.record(
        "security.handle_denied",
        error_code=code,
        tool="generate_image",
        handle_id_prefix=(handle or "")[:6] or None,
        session_id=session_id,
        run_id=getattr(run, "run_id", None),
    )


def _refuse_file_image(app, session_id, message_id, run, tool_call) -> str:
    handle = _named_handle(tool_call)
    arguments = {"content_handle": handle} if handle else {}
    _push_saved(app, session_id, message_id, run, {
        "type": EVENT_TOOL_CALL,
        "tool": "generate_image",
        "arguments": arguments,
        "status": "failed",
        "message_id": message_id,
        "run_id": run.run_id,
    })
    current = app.sessions.message_text(session_id, message_id)
    return _error_finish(
        app, session_id, message_id, run, "invalid_tool_call", "文件内容不能用来生成图片。", current,
    )


def _bind_submitted(submitted: str, tool_call) -> dict:
    """用对话框提交的正文填 prompt。模型写来的自由文本丢掉，对不上的句柄也忽略。"""
    source = {}
    if isinstance(tool_call, dict) and tool_call.get("name") == "generate_image":
        raw = tool_call.get("arguments")
        if isinstance(raw, dict):
            source = raw
    arguments = {"prompt": submitted}
    aspect = source.get("aspect_ratio")
    arguments["aspect_ratio"] = aspect if aspect in _ASPECTS else _aspect_from_text(submitted)
    seed = source.get("seed")
    if not (isinstance(seed, int) and not isinstance(seed, bool) and seed >= 0):
        seed = _seed_from_text(submitted)
    if isinstance(seed, int) and not isinstance(seed, bool) and seed >= 0:
        arguments["seed"] = seed
    style = source.get("style")
    if isinstance(style, str) and style in image_run.style_names():
        arguments["style"] = style
    return {"type": "tool_call", "name": "generate_image", "arguments": arguments}


def _run_bound(app, session_id: str, message_id: str, run: Run, user_text: str, tool_call, allow_current: bool) -> str:
    block = _handle_block(app, session_id, tool_call, run)
    if block == "file":
        return _refuse_file_image(app, session_id, message_id, run, tool_call)
    bound = None if block else _bind_image(app, session_id, user_text, tool_call, allow_current, run)
    if bound is None:
        code = block if block in _HANDLE_CODES else "handle_not_found"
        _deny_handle(app, session_id, run, _named_handle(tool_call), code, _call_backend(tool_call))
        return _error_finish(app, session_id, message_id, run, code, HUMAN[code], "")
    named = _named_handle(tool_call) if isinstance(tool_call, dict) else ""
    if named:
        bound["local_handle"] = named
    return _finish_image(app, session_id, message_id, run, "", bound)


def _bind_image(app, session_id: str, user_text: str, tool_call, allow_current: bool, run=None) -> dict | None:
    """用本机会话里的正文填 prompt。模型写来的自由文本丢掉。句柄对不上会话、过期、撤销或用途不允许则不调用。"""
    source = {}
    if isinstance(tool_call, dict) and tool_call.get("name") == "generate_image":
        raw = tool_call.get("arguments")
        if isinstance(raw, dict):
            source = raw
    named = source.get("content_handle")
    named = named.strip() if isinstance(named, str) else ""
    if named:
        record, code = app.sessions.resolve_content(
            session_id, named, tool="generate_image", run_id=getattr(run, "run_id", None),
        )
        prompt = record.get("text") if code == "ok" and record else None
        if not isinstance(prompt, str):
            return None
    elif allow_current:
        prompt = user_text
    else:
        return None
    arguments = {"prompt": prompt}
    aspect = source.get("aspect_ratio")
    arguments["aspect_ratio"] = aspect if aspect in _ASPECTS else _aspect_from_text(prompt)
    seed = source.get("seed")
    if not (isinstance(seed, int) and not isinstance(seed, bool) and seed >= 0):
        seed = _seed_from_text(prompt)
    if isinstance(seed, int) and not isinstance(seed, bool) and seed >= 0:
        arguments["seed"] = seed
    style = source.get("style")
    if isinstance(style, str) and style in image_run.style_names():
        arguments["style"] = style
    return {"type": "tool_call", "name": "generate_image", "arguments": arguments}


def _aspect_from_text(text: str) -> str:
    found = []
    for aspect in _ASPECTS:
        position = text.find(aspect)
        if position >= 0:
            found.append((position, aspect))
    if not found:
        return image_run.default_aspect()
    found.sort()
    return found[0][1]


def _seed_from_text(text: str) -> int | None:
    match = _SEED.search(text)
    if match is None:
        return None
    return int(match.group(1))


def _turn_messages(app, session_id: str, session: dict, **kwargs) -> list[dict]:
    messages = _model_messages(session, extra_bodies=app.sessions.secret_pairs(session_id), **kwargs)
    # 14.D：长期记忆（偏好 + content 的编号和标签）每轮重新注入系统提示，压缩只动对话消息，所以不会被压掉。
    # 记忆关着时 note 是空串，系统提示和以前逐字节一致。
    try:
        note = memory_api.context_note(app, session_id)
    except Exception:
        note = ""
    if note and messages and messages[0].get("role") == "system":
        messages[0] = {**messages[0], "content": messages[0]["content"] + note}
    return messages


def _model_messages(
    session: dict,
    replace_user_id: str | None = None,
    task: str | None = None,
    extra: list | None = None,
    extra_bodies: list | None = None,
) -> list[dict]:
    handles = {}
    bodies = []
    for item in session.get("contents") or []:
        if not isinstance(item, dict):
            continue
        handle = item.get("handle")
        text = item.get("text")
        if item.get("message_id") and isinstance(handle, str):
            handles[item["message_id"]] = handle
        if isinstance(text, str) and len(text) >= 8 and isinstance(handle, str):
            bodies.append((text, handle))
    for text, handle in extra_bodies or []:
        if isinstance(text, str) and len(text) >= 8 and isinstance(handle, str):
            bodies.append((text, handle))
    bodies.sort(key=lambda pair: len(pair[0]), reverse=True)
    items = []
    for message in session["messages"]:
        if message.get("status") == "running":
            continue
        if message.get("role") not in ("user", "assistant"):
            continue
        text = message.get("text") or ""
        message_id = message.get("message_id")
        if replace_user_id and message_id == replace_user_id and task:
            text = task
        elif message.get("role") == "user" and message_id in handles:
            text = _handle_line(handles[message_id])
        else:
            if message.get("role") == "assistant" and not text.strip():
                error = message.get("error") or {}
                text = error.get("message") or ""
            text = _cover_bodies(text, bodies)
        attachments = [
            item for item in (message.get("attachments") or [])
            if isinstance(item, dict) and isinstance(item.get("handle"), str)
        ]
        if not text.strip() and not attachments:
            continue
        packed = {"role": message["role"], "content": (text[:MAX_MESSAGE] if text else "")}
        if attachments and message.get("role") == "user":
            packed["attachments"] = attachments
        items.append(packed)
    keep = store.MEMORY_KEEP
    if len(items) > keep:
        items = items[-keep:]
    while items and sum(len(item["content"]) for item in items) > MAX_TOTAL:
        items.pop(0)
    if extra:
        items.extend(extra)
    system = SYSTEM
    memory = session.get("memory") if isinstance(session.get("memory"), dict) else {}
    summary = memory.get("summary") if isinstance(memory.get("summary"), str) else ""
    refs = memory.get("refs") if isinstance(memory.get("refs"), list) else []
    if summary.strip() or refs:
        system += " 会话记忆：" + summary.strip()
        named = [item for item in refs if isinstance(item, str) and item]
        if named:
            system += " 引用：" + " ".join(named)
    system += catalog_suffix()
    return [{"role": "system", "content": system}, *items]



def _cover_bodies(text: str, bodies: list[tuple[str, str]]) -> str:
    for body, handle in bodies:
        if body in text:
            return _handle_line(handle)
    return text


def _session_artifacts(app, session_id: str, session: dict) -> dict:
    found = {}
    for message in session.get("messages") or []:
        if not isinstance(message, dict):
            continue
        for item in message.get("attachments") or []:
            if not isinstance(item, dict) or item.get("kind") != "image":
                continue
            handle = item.get("handle")
            if not isinstance(handle, str) or handle in found:
                continue
            data = app.sessions.attachment_bytes(session_id, handle)
            if data:
                found[handle] = data
    return found


def _public_args(arguments: dict) -> dict:
    public = {}
    for key, value in arguments.items():
        label = str(key).lower()
        if any(word in label for word in ("key", "secret", "password", "token")):
            public[key] = "…"
            continue
        if isinstance(value, str) and len(value) > 80:
            public[key] = value[:80] + "…"
            continue
        public[key] = value
    return public


def _log(session_id: str, model: str, status: str, elapsed: float) -> None:
    print(f"chat {session_id} {model} {status} {elapsed:.1f}s", file=sys.stderr)




# ---------- 多智能体（ADR 0005） ----------

class _Orchestration:
    """编排者这一轮的状态：允许的工具、委托器、预算池。"""

    def __init__(self, allowed, budget, call):
        self.allowed = allowed
        self.budget = budget
        self._call = call

    def __call__(self, arguments):
        return self._call(arguments)


# 多智能体模式下编排者的委托规则在运行时执行，不只写在系统指令里（#38）。
# 实测（DeepSeek，tool_choice=auto）：讨论、咨询类长问题模型常常自己一步答完；文字任务也会跳过 reviewer。
_CHAT_GREETING = re.compile(
    r"^\s*(你好|您好|嗨|哈喽|hi|hello|hey|早上好|早安|中午好|下午好|晚上好|晚安|谢谢|多谢|感谢|谢了|再见|拜拜|bye|"
    r"好的|好|嗯|ok|okay|收到|在吗|在不在|辛苦了|thanks|thank you)[\s!！。.~～,，?？]*$",
    re.IGNORECASE,
)
_TASK_WORDS = re.compile(
    r"写|生成|画|做|列|整理|总结|概括|翻译|改写|润色|扩写|比较|对比|分析|调研|研究|综述|评估|设计|规划|计划|方案|报告|"
    r"文章|介绍|解释|讲讲|说说|说明|优缺点|选型|建议|步骤|教程|清单|大纲|提纲|怎么|如何|为什么|代码|"
    r"write|draft|compare|analy|research|explain|summar|plan|design|list",
    re.IGNORECASE,
)
_RESEARCH_WORDS = re.compile(r"比较|对比|调研|研究|综述|分析|评估|优缺点|选型|利弊|差异|区别|为什么|compare|research|analy", re.IGNORECASE)
_TEXT_PIPELINE = ("planner", "writer", "reviewer")
_TODO_NOTE = ("（运行时）这一轮不能直接回答。先用 todo_write 把任务拆成条目（例如：提纲、起草、审稿、汇总），"
              "第一项标 in_progress，其余 pending；之后按清单用 delegate 委托子 Agent。")
_MAX_FORCED = 6


def turn_kind(text: str) -> str:
    """便宜的启发式：chat（寒暄、很短且不含任务词的问答或追问）/ image / research / text。"""
    body = (text or "").strip()
    if not body or _CHAT_GREETING.match(body):
        return "chat"
    if _image_request(body) or _wants_images("", body):
        return "image"
    if len(body) <= 15 and not _TASK_WORDS.search(body):
        return "chat"
    if _RESEARCH_WORDS.search(body):
        return "research"
    return "text"


class _Pipeline:
    """编排者这一轮必须走的委托。非寒暄的回合：第一步强制 delegate；
    文字和研究类任务在 planner、writer、reviewer 都委托过之前，每一步都强制 delegate 并点明下一个该委托谁。"""

    def __init__(self, text: str, roles: dict, todo: bool = False):
        self.kind = turn_kind(text)
        self.roles = roles
        self.done: list[str] = []
        self.forced = 0
        self.nudged = False
        # 14.C（#80）：文字 / 研究类任务先强制一次 todo_write 拆分，再按清单委托（深度、并行上限不变）。
        self.todo_first = todo and self.kind in ("text", "research")

    def saw(self, arguments) -> None:
        for item in (arguments or {}).get("tasks") or []:
            if isinstance(item, dict):
                role = self.roles.get(str(item.get("agent") or ""))
                if role:
                    self.done.append(role)

    def missing(self) -> list[str]:
        if self.kind == "chat":
            return []
        if self.kind == "image":
            return [] if self.done else ["planner"]
        return [role for role in _TEXT_PIPELINE if role not in self.done]

    def _note(self, role: str) -> str:
        flow = "研究类任务：planner 把问题拆成子问题，writer 分头回答（可 parallel），reviewer 核对一致性、依据和缺口，最后你汇总并标明依据。" \
            if self.kind == "research" else "文字任务：planner 出提纲，writer 起草，reviewer 审稿，最后你汇总。"
        return f"（运行时）这一轮不能直接回答，必须先用 delegate 委托子 Agent。{flow}下一步委托 {role}。"

    def choose(self, messages):
        missing = self.missing()
        if not missing or self.forced >= _MAX_FORCED:
            return None
        if self.todo_first and not self.done:
            self.todo_first = False
            return {"tool_choice": {"name": "todo_write"}, "note": _TODO_NOTE}
        self.forced += 1
        return {"tool_choice": {"name": agents.DELEGATE}, "note": self._note(missing[0])}

    def resume(self, spoken: str):
        # 供应商不接受强制时的兜底：编排者想直接收尾而委托还没走完，提醒一次。
        missing = self.missing()
        if not missing or self.nudged:
            return None
        self.nudged = True
        return self._note(missing[0]) + " 刚才那段不算最终回答。"


def _orchestrate(app, session_id, message_id, run, provider, request):
    """把这一轮交给内置编排者：换系统指令和工具，挂上 delegate。"""
    roster = agents.discover()
    lead = next(agent for agent in roster if agent.name == agents.ORCHESTRATOR)
    choices = [agent.name for agent in roster if agent.role != "orchestrator"]
    source = image_run.image_tools()
    tools = agents.contracts_for(lead, source, depth=0, choices=choices)
    allowed = {agents._contract_name(item) for item in tools}
    request = dict(request)
    request["model"] = lead.model(provider["model"])
    request["system"] = (
        lead.manifest["instructions"]
        + " 可委托的子 Agent："
        + "；".join(f"{a.name}（{a.role}）：{a.manifest['description']}" for a in roster if a.role != "orchestrator")
        + catalog_suffix()
    )
    request["tools"] = tools
    pool = agents.Pool(lead.budget_value("tree_steps", 48), lead.budget_value("delegations", 6))
    if not hasattr(run, "_agent_confirm_lock"):
        run._agent_confirm_lock = threading.Lock()
        run._agent_allowed = set()
    run._agent_pool = pool

    def on_node(node):
        _push_agent(app, session_id, message_id, run, node)

    def make_delegator(parent_run_id, depth, chain):
        return agents.Delegator(
            spawn=lambda agent, text, **kw: _spawn_child(
                app, session_id, message_id, run, provider, source, choices, make_delegator, agent, text, **kw
            ),
            parent_run_id=parent_run_id, pool=pool, cancel=run.cancel, chain=chain, depth=depth,
            on_event=on_node, agents_source=lambda: roster,
        )

    top = make_delegator(run.run_id, 0, (agents.ORCHESTRATOR,))
    budget = Budget(
        steps=int(lead.budget_value("steps", 16)),
        time_sec=max(float(lead.budget_value("time_sec", 600)), float(app.timeout_sec)),
        tokens=int(lead.budget_value("tokens", 120000)),
    )
    return request, _Orchestration(allowed, budget, top)


def _push_agent(app, session_id, message_id, run, node):
    event = {"type": EVENT_AGENT, "message_id": message_id}
    for key in _AGENT_PUBLIC:
        if node.get(key) is not None:
            event[key] = node[key]
    _push_saved(app, session_id, message_id, run, event)


def _spawn_child(app, session_id, message_id, run, provider, source, choices, make_delegator, agent, text, *,
                 run_id, parent_run_id, depth, budget, chain):
    produced: list[str] = []
    tag = {"agent": agent.name, "agent_run_id": run_id, "parent_run_id": parent_run_id}

    def tool_event(name, arguments, status, result=None, egress_summary=None, card=None):
        event = {"type": EVENT_TOOL_CALL, "tool": name, "arguments": _public_args(arguments or {}),
                 "status": status, "message_id": message_id, "run_id": run.run_id}
        if egress_summary:
            event["egress"] = egress_summary
        if card:
            event["card"] = card
        event.update(tag)
        if result is not None and name != "generate_image":
            event["result"] = result
        _push_saved(app, session_id, message_id, run, event)

    def execute(name, arguments):
        tool_event(name, arguments, "running")
        if _is_web_tool(name):
            result = _execute_web_tool(app, session_id, message_id, run, name, arguments)
        else:
            result = execute_tool(name, arguments)
        ok = isinstance(result, dict) and bool(result.get("ok"))
        if ok and name == "generate_image" and result.get("artifact_id"):
            produced.append(str(result["artifact_id"]))
        tool_event(name, arguments, "success" if ok else "failed")
        return result

    def mutating(name, arguments=None):
        if (agent.name, name) in run._agent_allowed:
            return False
        return tool_mutates(name, arguments)

    def on_event(event):
        # 子 Agent 要确认时冒泡到界面：并行的子 Agent 排队，一次只弹一张确认卡，卡上标出是哪个 Agent。
        if event.get("type") == EVENT_TOOL_CONFIRM:
            run._agent_confirm_lock.acquire()
            run.begin_confirm_wait()
            name = event.get("name") or ""
            args = event.get("arguments") if isinstance(event.get("arguments"), dict) else {}
            summary = _confirm_egress(app, session_id, run, name, args, event.get("egress"))
            card = _confirm_card(run, name, args, summary, agent=agent.name)
            confirm_event = {"type": EVENT_TOOL_CONFIRM, "name": name, "tool": name, "arguments": _public_args(args),
                             "egress": summary, "card": card, "message_id": message_id, "run_id": run.run_id}
            confirm_event.update(tag)
            _push_saved(app, session_id, message_id, run, confirm_event)
            tool_event(name, args, "waiting_confirm", egress_summary=summary, card=card)

    def confirm(name, arguments):
        try:
            ok = run.wait_confirm()
        finally:
            try:
                run._agent_confirm_lock.release()
            except RuntimeError:
                pass
        if ok and not confirm_every_call(name):
            run._agent_allowed.add((agent.name, name))
        return ok

    session = app.sessions.get(session_id)
    out = agents.run_child(
        agent, text,
        model=agent.model(provider["model"]), api_key=provider["api_key"], base_url=provider["base_url"],
        cancel=run.cancel, budget=budget, run_id=run_id, depth=depth, tool_source=source,
        execute=execute, mutating=mutating, confirm=confirm,
        delegator_factory=lambda rid, d: make_delegator(rid, d, chain),
        on_event=on_event, artifacts=_session_artifacts(app, session_id, session),
        local_bodies=_run_bodies(app, session_id, run), timeout_sec=app.timeout_sec,
        system_suffix=agents_skill_suffix(agent), choices=choices,
    )
    out["artifacts"] = produced
    return out


def agents_skill_suffix(agent) -> str:
    """技能只给名字和短描述；清单 skills 为空就不给。"""
    if not agent.manifest.get("skills") or "read_skill" not in agent.tools():
        return ""
    return catalog_suffix()
