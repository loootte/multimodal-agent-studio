"""本机工具的离线检查。不提交 ComfyUI。

在仓库根运行：python -m services.tools.check
（也可以 python poc/comfyui/agent_tools.py check，跑的是同一个 self_check。）
"""

from __future__ import annotations

import json
import os
import sys

# _support 会把 poc/comfyui 放上路径，下面的本机 ComfyUI 脚本才能导入。
from services.tools._support import FORBIDDEN_IN_SCHEMA, load_styles

import artifacts
import comfy_client
import comfy_poc
import template_fill

from services.tools.api import ToolSpecError
from services.tools.mcp import internal_handle as handle
from services.tools.registry import call_tool, collect, load_modules, tool_specs
import services.tools.registry as registry


def _check_discovery() -> None:
    import tempfile

    folder = tempfile.mkdtemp(prefix="tool-discover-")
    try:
        with open(os.path.join(folder, "_hidden.py"), "w", encoding="utf-8") as handle:
            handle.write("raise RuntimeError('不应装载')\n")
        with open(os.path.join(folder, "ping.py"), "w", encoding="utf-8") as handle:
            handle.write(
                "from services.tools.api import Tool\n"
                "def validate(arguments):\n"
                "    return None\n"
                "def call(arguments):\n"
                "    return {'ok': True, 'tool': 'ping'}\n"
                "def tools():\n"
                "    return [Tool(name='ping', description='ping', order=20, validate=validate, call=call,\n"
                "        parameters={'type': 'object', 'additionalProperties': False, 'properties': {}})]\n"
            )
        with open(os.path.join(folder, "extra.py"), "w", encoding="utf-8") as handle:
            handle.write(
                "from services.tools.api import Tool\n"
                "def validate(arguments):\n"
                "    return None\n"
                "def call(arguments):\n"
                "    return {'ok': True, 'tool': 'extra'}\n"
                "def tools():\n"
                "    return [Tool(name='extra', description='extra', order=10, validate=validate, call=call,\n"
                "        parameters={'type': 'object', 'additionalProperties': False, 'properties': {}})]\n"
            )
        found = collect(load_modules(folder, "_mas_probe_ok"), "internal")
        if [item.name for item in found] != ["extra", "ping"]:
            comfy_poc.fail(f"新文件没有按规范注册：{[item.name for item in found]}")
        leaked = tempfile.mkdtemp(prefix="tool-discover-bad-")
        try:
            with open(os.path.join(leaked, "leak.py"), "w", encoding="utf-8") as handle:
                handle.write(
                    "from services.tools.api import Tool\n"
                    "def tools():\n"
                    "    return [Tool(name='leak', description='leak',\n"
                    "        parameters={'type': 'object', 'additionalProperties': False,\n"
                    "            'properties': {'body': {'type': 'string'}}})]\n"
                )
            try:
                collect(load_modules(leaked, "_mas_probe_bad"), "external")
            except ToolSpecError as exc:
                if "body" not in exc.message:
                    comfy_poc.fail(f"外部工具的正文参数没有被规范拒绝：{exc.message}")
            else:
                comfy_poc.fail("外部工具带了正文参数，规范没有拒绝。")
        finally:
            import shutil
            shutil.rmtree(leaked, ignore_errors=True)
    finally:
        import shutil
        shutil.rmtree(folder, ignore_errors=True)


def self_check() -> None:
    _check_discovery()
    specs = tool_specs()
    names = [item["name"] for item in specs]
    if "generate_image" not in names or "generate_video" not in names:
        comfy_poc.fail(f"工具列表不对：{names}")
    if names.index("generate_image") > names.index("generate_video"):
        comfy_poc.fail(f"工具顺序不对：{names}")
    image_spec = next(item for item in specs if item["name"] == "generate_image")
    if "prompt" not in image_spec["parameters"]["required"]:
        comfy_poc.fail("本机 generate_image 应要求 prompt。")
    published = json.dumps(specs, ensure_ascii=False)
    for word in FORBIDDEN_IN_SCHEMA:
        if word in published:
            comfy_poc.fail(f"工具 schema 里出现了 {word}")
    config = comfy_poc.load_config()
    styles = load_styles()
    with comfy_poc.talk_off():
        workflow, fields, _timeout = template_fill.load_job(config, "image")
        template_fill.fill_common(workflow, fields, "a red teapot", "1:1", 7, styles["photograph"])
        if template_fill.read_back(workflow, fields, "positive_prompt") != "a red teapot":
            comfy_poc.fail("文生图提示词没有原样写入。")
        if template_fill.read_back(workflow, fields, "negative_prompt") != styles["photograph"]:
            comfy_poc.fail("风格句没有写入负向提示词。")
        if template_fill.read_back(workflow, fields, "seed") != 7:
            comfy_poc.fail("seed 没有原样写入。")

        text_workflow, text_fields, _timeout = template_fill.load_job(config, "video")
        template_fill.assert_text_to_video(text_workflow, text_fields)
        frames = template_fill.frames_for_duration(text_fields, 1)
        if frames != 17:
            comfy_poc.fail(f"1 秒没有对齐到 17 帧，而是 {frames}。")
        template_fill.fill_common(text_workflow, text_fields, "camera push", "16:9", 8, None)
        template_fill.fill_frames(text_workflow, text_fields, frames)
        template_fill.assert_text_to_video(text_workflow, text_fields)

        image_workflow, image_fields, _timeout = template_fill.load_job(config, "video_i2v")
        template_fill.assert_image_to_video(image_workflow, image_fields)
        template_fill.set_reference_name(image_workflow, image_fields, "uploaded.png")
        template_fill.assert_image_to_video(image_workflow, image_fields)
        if template_fill.read_back(image_workflow, image_fields, "reference_image") != "uploaded.png":
            comfy_poc.fail("参考图文件名没有写入图生视频模板。")

    samples = [
        call_tool("generate_image", {"prompt": "  ", "aspect_ratio": "1:1"}),
        call_tool("generate_image", {"prompt": "teapot", "aspect_ratio": "4:3"}),
        call_tool("generate_image", {"prompt": "teapot", "aspect_ratio": "1:1", "style": "oil"}),
        call_tool("generate_image", {"prompt": "teapot", "aspect_ratio": "1:1", "seed": -3}),
        call_tool("generate_image", {"prompt": "teapot", "aspect_ratio": "1:1", "sampler": "euler"}),
        call_tool("generate_video", {"prompt": "teapot", "duration_sec": 30, "aspect_ratio": "16:9"}),
        call_tool("generate_video", {"prompt": "teapot", "duration_sec": 0, "aspect_ratio": "16:9"}),
        call_tool("generate_video", {"prompt": "teapot", "duration_sec": 1, "aspect_ratio": "16:9", "image_ref": r"D:\missing-ref.png"}),
        call_tool("KSampler", {"prompt": "teapot"}),
    ]
    codes = [item["error"]["code"] for item in samples]
    expected = [
        "missing_prompt",
        "invalid_aspect_ratio",
        "unknown_style",
        "invalid_seed",
        "unexpected_parameter",
        "duration_too_long",
        "invalid_duration",
        "image_not_found",
        "unknown_tool",
    ]
    if codes != expected:
        comfy_poc.fail(f"错误码不对：{codes}")
    for item in samples:
        if item["ok"] or "workflow" in json.dumps(item):
            comfy_poc.fail("失败结果不应表示成功，也不应带 workflow。")
    _check_mcp(specs)
    _check_mcp_client()
    _check_library_bridge()
    _check_library_grant()
    _check_keyframe_workflow()
    _check_tool_policy()
    _check_video_whitelist()
    artifacts.self_check()
    _check_artifact_handoff()
    _check_host_video()
    _check_director_inject()
    _check_library_route_without_write()
    _check_library_protocol_fulfillment()
    _check_issue_184()
    _check_issue_192()
    _check_scene_video_task_poll()
    _check_referable_png_tuple()
    _check_video_tasks_survive_reload()
    _check_issue_154()
    _check_scene_video_waits_past_slice()
    _check_generation_timing()
    _check_tela_sampling_progress()
    _check_tela_host()
    _check_scene_video_queue_order()
    _check_scene_video_cancel()
    _check_scene_video_cancel_recovery()
    _check_issue_189()
    _check_object_info_cache()
    _check_issue_195()
    _check_keyframe_import()


def _check_mcp(specs: list[dict]) -> None:
    listed = handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    tools = (listed or {}).get("result", {}).get("tools")
    if [item["name"] for item in tools or []] != [item["name"] for item in specs]:
        comfy_poc.fail(f"MCP 工具列表不对：{tools}")
    for spec, tool in zip(specs, tools):
        if tool["description"] != spec["description"] or tool["inputSchema"] != spec["parameters"]:
            comfy_poc.fail("MCP inputSchema 和本机工具参数不一致。")
    published = json.dumps(listed, ensure_ascii=False)
    for word in FORBIDDEN_IN_SCHEMA:
        if word in published:
            comfy_poc.fail(f"MCP schema 里出现了 {word}")
    direct = call_tool("generate_image", {"prompt": "  ", "aspect_ratio": "1:1"})
    via = handle({
        "jsonrpc": "2.0",
        "id": "a",
        "method": "tools/call",
        "params": {"name": "generate_image", "arguments": {"prompt": "  ", "aspect_ratio": "1:1"}},
    })
    if not via or via.get("id") != "a" or via.get("result", {}).get("isError") is not True:
        comfy_poc.fail(f"本机 MCP 没有执行失败的调用：{via}")
    body = json.loads(via["result"]["content"][0]["text"])
    if body.get("error", {}).get("code") != direct["error"]["code"]:
        comfy_poc.fail("本机 MCP 的错误码和 call_tool 不一致。")
    missing = handle({"jsonrpc": "2.0", "id": 2, "method": "resources/list"})
    if not missing or missing.get("error", {}).get("code") != -32601:
        comfy_poc.fail(f"未知 MCP 方法没有拒绝：{missing}")


def _check_library_bridge() -> None:
    """library 要同时过 FUNCTIONS 和 runner 的 getattr 元组。现有的 mcp 断言不能代替这三条。"""
    import shutil
    import tempfile

    from services.tools import sandbox
    from services.tools.packs import Pack

    if "library" not in sandbox.FUNCTIONS or "mcp" not in sandbox.FUNCTIONS:
        comfy_poc.fail(f"沙箱 FUNCTIONS 不对：{sandbox.FUNCTIONS}")
    folder = tempfile.mkdtemp(prefix="mas-library-fn-")
    try:
        with open(os.path.join(folder, "tool.py"), "w", encoding="utf-8") as handle:
            handle.write(
                "def library(payload, ctx):\n"
                "    return {'reached': 'library', 'op': (payload or {}).get('op'),\n"
                "            'revision': (payload or {}).get('revision'), 'tool': (ctx or {}).get('tool')}\n"
                "def side_door(payload, ctx):\n"
                "    return {'reached': 'side_door'}\n"
                "def call(arguments, config):\n"
                "    return {'ok': True}\n"
            )
        pack = Pack({"name": "library_probe", "entry": {"kind": "module", "module": "tool.py"}}, folder, False)
        reached = sandbox.run(
            pack, {"op": "list_scenes", "body": {}, "revision": 3}, {"tool": "library_probe"}, set(), function="library",
        )
        if reached.get("reached") != "library" or reached.get("op") != "list_scenes" \
                or reached.get("revision") != 3 or reached.get("tool") != "library_probe":
            comfy_poc.fail(f"library() 没有按两参数被调用：{reached}")
        blocked = sandbox.run(pack, {}, {}, set(), function="no_such_fn")
        message = str((blocked.get("error") or {}).get("message") or "")
        if blocked.get("ok") is not False or "不能调用 no_such_fn" not in message or "没有 no_such_fn" in message:
            comfy_poc.fail(f"FUNCTIONS 外的名字应由父进程拒绝：{blocked}")
        saved = sandbox.FUNCTIONS
        sandbox.FUNCTIONS = tuple(saved) + ("side_door",)
        try:
            missed = sandbox.run(pack, {"op": "x"}, {"tool": "library_probe"}, set(), function="side_door")
        finally:
            sandbox.FUNCTIONS = saved
        missed_message = str((missed.get("error") or {}).get("message") or "")
        if missed.get("reached") == "side_door" or "没有 side_door()" not in missed_message or "不能调用" in missed_message:
            comfy_poc.fail(f"在 FUNCTIONS 里但不在 runner 元组里的名字应是 NoCall：{missed}")
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def _check_library_grant() -> None:
    """库操作名单安装时写入授权，运行时不回读清单。沙箱读不到授权记录里的安装路径。"""
    import shutil
    import tempfile

    from services.tools import packs
    from services.tools import sandbox

    bad = {
        "schema": packs.SCHEMA, "name": "lib_bad", "version": "0.1.0", "description": "检查库名单。",
        "mutating": False, "confirm": "never", "entry": {"kind": "module", "module": "tool.py"},
        "permissions": {}, "library": {"panel_ops": ["No"], "host_ops": ["save_it"]},
    }
    problems = packs.validate_manifest(bad)
    if not any("panel_ops" in item for item in problems):
        comfy_poc.fail(f"不合格的库操作名应被拒绝：{problems}")
    overlap = dict(bad, library={"panel_ops": ["assets"], "host_ops": ["assets"]})
    if not any("同一个操作" in item for item in packs.validate_manifest(overlap)):
        comfy_poc.fail("面板操作和仅宿主操作重名时应拒绝")
    root = tempfile.mkdtemp(prefix="mas-lib-grant-")
    folder = os.path.join(root, "src")
    saved = os.environ.get("MAS_TOOLPACKS_DIR")
    try:
        os.makedirs(folder)
        manifest = {
            "schema": packs.SCHEMA, "name": "lib_grant", "version": "0.1.0", "description": "库授权夹具。",
            "mutating": False, "confirm": "never",
            "entry": {"kind": "module", "module": "tool.py"},
            "parameters": {"type": "object", "additionalProperties": False, "properties": {}},
            "permissions": {"ui": True, "write_files": True},
            "ui": {"title": "库", "panel": {"script": "ui/panel.js", "title": "库", "mount": "dialog"}},
            "library": {"panel_ops": ["assets", "list_rows"], "host_ops": ["save_row"]},
        }
        os.makedirs(os.path.join(folder, "ui"))
        with open(os.path.join(folder, "tool.json"), "w", encoding="utf-8") as handle:
            json.dump(manifest, handle)
        with open(os.path.join(folder, "tool.py"), "w", encoding="utf-8") as handle:
            handle.write("def library(payload, ctx):\n    return {'op': (payload or {}).get('op')}\n")
        with open(os.path.join(folder, "ui", "panel.js"), "w", encoding="utf-8") as handle:
            handle.write("MASPanels.define(function(){});\n")
        os.environ["MAS_TOOLPACKS_DIR"] = os.path.join(root, "installed")
        info = packs.inspect(folder)
        if info["problems"] or "library.panel:assets" not in info["accept"] or "library.host:save_row" not in info["accept"]:
            comfy_poc.fail(f"安装审阅没有列出库操作：{info['problems']} {info.get('accept')}")
        try:
            packs.install(folder, [item for item in info["accept"] if not str(item).startswith("library.")])
        except packs.PackError as exc:
            if exc.code != "library_not_accepted":
                comfy_poc.fail(f"没勾库操作的错误码不对：{exc.code}")
        else:
            comfy_poc.fail("没勾库操作也装上了")
        packs.install(folder, info["accept"])
        pack = packs.find("lib_grant")
        record = pack.grant_record()
        if record.get("source") != folder or record.get("library") != manifest["library"]:
            comfy_poc.fail(f"授权没有记下原始路径和库名单：{record}")
        if packs.install_source(pack) != folder:
            comfy_poc.fail("install_source 没有返回用户填写的路径")
        record.pop("library")
        with open(os.path.join(pack.folder, ".granted.json"), "w", encoding="utf-8") as handle:
            json.dump(record, handle)
        if packs.authorized_library(pack) != {"panel_ops": [], "host_ops": [], "protocol_ops": []}:
            comfy_poc.fail("授权里没有库名单时不该回读 tool.json")
        builtin = packs.Pack(dict(manifest, name="lib_builtin"), folder, True)
        if packs.authorized_library(builtin)["host_ops"] != ["save_row"] or packs.install_source(builtin) is not None:
            comfy_poc.fail("内置工具应读清单里的库名单，并且没有安装路径")
        secret = "SECRET-INSTALL-PATH"
        with open(os.path.join(folder, ".granted.json"), "w", encoding="utf-8") as handle:
            json.dump({"source": secret}, handle)
        with open(os.path.join(folder, "tool.py"), "w", encoding="utf-8") as handle:
            handle.write(
                "def library(payload, ctx):\n"
                "    import os\n"
                "    path = os.path.join(os.path.dirname(__file__), '.granted.json')\n"
                "    try:\n"
                "        return {'opened': True, 'text': open(path, encoding='utf-8').read()}\n"
                "    except Exception as exc:\n"
                "        return {'opened': False, 'kind': type(exc).__name__}\n"
            )
        probe = packs.Pack({"name": "lib_grant", "entry": {"kind": "module", "module": "tool.py"}}, folder, False)
        seen = sandbox.run(probe, {}, {"tool": "lib_grant"}, set(), function="library")
        dumped = json.dumps(seen, ensure_ascii=False)
        if seen.get("opened") is True or secret in dumped:
            comfy_poc.fail(f"沙箱读到了授权记录里的安装路径：{seen}")
    finally:
        if saved is None:
            os.environ.pop("MAS_TOOLPACKS_DIR", None)
        else:
            os.environ["MAS_TOOLPACKS_DIR"] = saved
        shutil.rmtree(root, ignore_errors=True)


def _check_keyframe_workflow() -> None:
    """没有 generation 时提交体与今天逐字节相同；有 generation 时可以写 1024×1280 和非默认 LoRA 强度。"""
    import comfy_client
    import comfy_poc
    import template_fill
    from services.tools.registry import call_tool

    with open(os.path.join(os.path.dirname(__file__), "..", "..", "toolpacks", "builtin", "generate_image", "tool.json"), encoding="utf-8") as handle:
        published = json.load(handle)
    if "generation" in (published.get("parameters") or {}).get("properties") or {}:
        comfy_poc.fail("generate_image 的模型参数里出现了 generation")
    from services.tools._support import normalize_generation

    base_gen = {
        "version_id": "ver_norm",
        "model": {"mode": "inherit"},
        "steps": None,
        "latent": {"width": 1024, "height": 1280},
        "seed": 1,
    }
    kept, problem = normalize_generation(dict(base_gen, lora={"mode": "set", "name": "lora-a.safetensors", "strength": 1}))
    if problem or type(kept["lora"]["strength"]) is not int or kept["lora"]["strength"] != 1:
        comfy_poc.fail(f"LoRA 强度 1 不该变成浮点：{kept} {problem}")
    kept, problem = normalize_generation(dict(base_gen, lora={"mode": "set", "name": "lora-a.safetensors", "strength": 0.55}))
    if problem or type(kept["lora"]["strength"]) is not float or kept["lora"]["strength"] != 0.55:
        comfy_poc.fail(f"LoRA 强度 0.55 没有原样留下：{kept} {problem}")
    kept, problem = normalize_generation(dict(base_gen, lora={"mode": "set", "name": "chars\\hero.safetensors", "strength": 1}))
    if problem or kept["lora"]["name"] != "chars/hero.safetensors":
        comfy_poc.fail(f"LoRA 相对路径没有收成正斜杠：{kept} {problem}")
    for bad_name in ("../nope.safetensors", "C:/no.safetensors", "/root.safetensors", "a//b.safetensors", "foo/../bar.safetensors"):
        _kept, problem = normalize_generation(dict(base_gen, lora={"mode": "set", "name": bad_name, "strength": 1}))
        if not problem:
            comfy_poc.fail(f"非法 LoRA 路径被收下了：{bad_name}")
    _kept, problem = normalize_generation(dict(
        base_gen,
        model={"mode": "set", "kind": "unet", "name": "dir/unet.safetensors"},
        lora={"mode": "inherit"},
    ))
    if not problem:
        comfy_poc.fail("带分隔符的模型名被收下了")
    for bad_lora, bad_latent in (
        ({"mode": "set", "name": "lora-a.safetensors", "strength": 3}, None),
        ({"mode": "set", "name": "lora-a.safetensors", "strength": True}, None),
        ({"mode": "inherit"}, {"width": 100, "height": 100}),
        ({"mode": "inherit"}, {"width": 2048, "height": 2048}),
    ):
        body = dict(base_gen, lora=bad_lora)
        if bad_latent is not None:
            body["latent"] = bad_latent
        _kept, problem = normalize_generation(body)
        if not problem:
            comfy_poc.fail(f"越界的 generation 被收下了：{body}")
    captured = []
    real_submit = comfy_client.ComfyClient.submit
    real_info = comfy_client.ComfyClient.object_info

    def submit(self, prompt):
        captured.append(json.loads(json.dumps(prompt)))
        raise comfy_poc.ComfyFailure("测试到此停止，不连接 ComfyUI。")

    def info(self):
        return {
            "UNETLoader": {"input": {"required": {"unet_name": [[
                "unet-a.safetensors",
                "dir/unet.safetensors",
            ], {}]}}},
            "LoraLoader": {"input": {"required": {"lora_name": [[
                "lora-a.safetensors",
                "chars\\hero.safetensors",
                "C:/no.safetensors",
                "../nope.safetensors",
            ], {}]}}},
            "Lora Loader Stack (rgthree)": {"input": {"required": {"lora_01": [[
                "lora-a.safetensors",
                "chars\\hero.safetensors",
                "C:/no.safetensors",
                "../nope.safetensors",
            ], {}]}}},
        }

    comfy_client.ComfyClient.submit = submit
    comfy_client.ComfyClient.object_info = info
    try:
        config = comfy_poc.load_config()
        template, fields, _timeout = template_fill.load_job(config, "image")
        reference = template_fill.copy_template(template)
        template_fill.fill_common(reference, fields, "a red teapot", "1:1", 7, None)
        steps = int((comfy_poc.run_defaults(config).get("steps") or 0))
        if steps > 0 and "steps" in fields:
            comfy_poc.apply_steps(reference, fields, steps)
        captured.clear()
        call_tool("generate_image", {"prompt": "a red teapot", "aspect_ratio": "1:1", "seed": 7})
        if len(captured) != 1 or json.dumps(captured[0], ensure_ascii=False) != json.dumps(reference, ensure_ascii=False):
            comfy_poc.fail("没有 generation 时提交体和今天不一致")
        generation = {
            "version_id": "ver_bytes",
            "model": {"mode": "set", "kind": "unet", "name": "unet-a.safetensors"},
            "lora": {"mode": "set", "name": "lora-a.safetensors", "strength": 0.55},
            "steps": 4,
            "latent": {"width": 1024, "height": 1280},
            "seed": 196809915860554,
        }
        captured.clear()
        call_tool("generate_image", {"prompt": "a red teapot", "aspect_ratio": "1:1", "seed": 1, "generation": generation})
        if len(captured) != 1:
            comfy_poc.fail(f"带 generation 的提交没有发生：{len(captured)}")
        sent = captured[0]
        if template_fill.read_back(sent, fields, "width") != 1024 or template_fill.read_back(sent, fields, "height") != 1280:
            comfy_poc.fail("1024×1280 没有写进提交体")
        if template_fill.read_back(sent, fields, "seed") != 196809915860554:
            comfy_poc.fail("大于 2**31-1 的版本种子没有写进提交体")
        if template_fill.read_back(sent, fields, "lora_strength_model") != 0.55:
            comfy_poc.fail("strength_01 不是 0.55")
        if sent["17"]["inputs"]["lora_01"] != "lora-a.safetensors" or sent["17"]["inputs"]["lora_02"] != "None":
            comfy_poc.fail(f"单条 LoRA 没有写进 stack：{sent['17']['inputs']}")
        if template_fill.read_back(sent, fields, "unet_name") != "unet-a.safetensors":
            comfy_poc.fail("unet 没有按 /object_info 里的名字写入")
        off = dict(generation, lora={"mode": "off"}, model={"mode": "inherit"}, seed=3, steps=None)
        captured.clear()
        call_tool("generate_image", {"prompt": "a red teapot", "aspect_ratio": "1:1", "generation": off})
        if len(captured) != 1:
            comfy_poc.fail("关闭 LoRA 没有提交")
        closed = captured[0]
        if closed["17"]["inputs"]["lora_01"] != "None" or closed["17"]["inputs"]["lora_02"] != "None":
            comfy_poc.fail(f"lora.mode=off 没有关掉 stack 槽：{closed['17']['inputs']}")
        inherit = dict(generation, lora={"mode": "inherit"}, model={"mode": "inherit"}, seed=3, steps=None)
        captured.clear()
        call_tool("generate_image", {"prompt": "a red teapot", "aspect_ratio": "1:1", "generation": inherit})
        if len(captured) != 1 or captured[0]["17"]["inputs"]["lora_01"] != template["17"]["inputs"]["lora_01"]:
            comfy_poc.fail("lora.mode=inherit 改了模板 LoRA")
        stacked = dict(generation, lora={"mode": "inherit"}, lora_stack=[
            {"name": "lora-a.safetensors", "strength": 0.4, "enabled": True},
            {"name": "chars/hero.safetensors", "strength": 0.8, "enabled": True},
            {"name": "lora-a.safetensors", "strength": 1, "enabled": False},
        ])
        captured.clear()
        call_tool("generate_image", {"prompt": "a red teapot", "aspect_ratio": "1:1", "generation": stacked})
        if len(captured) != 1 or captured[0]["17"]["inputs"]["lora_01"] != "lora-a.safetensors" \
                or captured[0]["17"]["inputs"]["strength_01"] != 0.4 \
                or captured[0]["17"]["inputs"]["lora_02"] != "chars\\hero.safetensors" \
                or captured[0]["17"]["inputs"]["lora_03"] != "None":
            comfy_poc.fail(f"多条 lora_stack 没有写进 stack：{captured}")
        ten = dict(generation, lora={"mode": "inherit"}, lora_stack=[
            {"name": "lora-a.safetensors", "strength": 1, "enabled": True} for _ in range(10)
        ])
        captured.clear()
        call_tool("generate_image", {"prompt": "a red teapot", "aspect_ratio": "1:1", "generation": ten})
        if len(captured) != 1:
            comfy_poc.fail("10 条 lora_stack 没有提交")
        filled = [
            node["inputs"].get(f"lora_{index:02d}")
            for node in captured[0].values()
            if isinstance(node, dict) and node.get("class_type") == "Lora Loader Stack (rgthree)"
            for index in range(1, 5)
            if node["inputs"].get(f"lora_{index:02d}") not in (None, "None")
        ]
        if len(filled) != 10:
            comfy_poc.fail(f"10 条 LoRA 没有全部写入：{filled}")
        empty = dict(generation, lora={"mode": "inherit"}, lora_stack=[])
        captured.clear()
        call_tool("generate_image", {"prompt": "a red teapot", "aspect_ratio": "1:1", "generation": empty})
        if len(captured) != 1 or captured[0]["17"]["inputs"]["lora_01"] != "None":
            comfy_poc.fail("0 条 lora_stack 没有关掉模板 LoRA")
        captured.clear()
        too_big = dict(generation, seed=2**53)
        blocked = call_tool("generate_image", {"prompt": "a red teapot", "aspect_ratio": "1:1", "generation": too_big})
        if captured or (blocked.get("error") or {}).get("reason") != "seed_out_of_range":
            comfy_poc.fail(f"超过 2**53-1 的种子仍被提交：{blocked} {len(captured)}")
        sample = info(None)
        loras = comfy_client.listed_names(sample, "LoraLoader", "lora_name")
        models = comfy_client.listed_names(sample, "UNETLoader", "unet_name")
        if loras != ["lora-a.safetensors", "chars/hero.safetensors"] or models != ["unet-a.safetensors"]:
            comfy_poc.fail(f"LoRA 相对路径或模型过滤不对：{loras} {models}")
        captured.clear()
        for stored in ("chars/hero.safetensors", "chars\\hero.safetensors"):
            nested = dict(generation, lora={"mode": "set", "name": stored, "strength": 0.55})
            call_tool("generate_image", {"prompt": "a red teapot", "aspect_ratio": "1:1", "seed": 1, "generation": nested})
            if len(captured) != 1 or captured[0]["17"]["inputs"]["lora_01"] != "chars\\hero.safetensors":
                comfy_poc.fail(f"列表是反斜杠时没有提交原始名：{stored} {captured}")
            captured.clear()
        slash_only = {
            "LoraLoader": {"input": {"required": {"lora_name": [["chars/hero.safetensors"], {}]}}},
        }
        both = {
            "LoraLoader": {"input": {"required": {"lora_name": [[
                "chars\\hero.safetensors",
                "chars/hero.safetensors",
            ], {}]}}},
        }
        if comfy_client.lora_workflow_name(slash_only, "chars\\hero.safetensors") != "chars/hero.safetensors" \
                or comfy_client.lora_workflow_name(both, "chars/hero.safetensors") != "chars/hero.safetensors" \
                or comfy_client.lora_workflow_name(sample, "missing.safetensors") is not None:
            comfy_poc.fail("提交名没有优先用与库存名相同的原始项")
        captured.clear()
        missing = dict(generation, lora={"mode": "set", "name": "not-listed.safetensors", "strength": 1})
        refused = call_tool("generate_image", {"prompt": "a red teapot", "aspect_ratio": "1:1", "generation": missing})
        if captured or (refused.get("error") or {}).get("reason") != "lora_not_listed":
            comfy_poc.fail(f"列表外的 LoRA 仍被提交：{refused} {len(captured)}")
        captured.clear()
        hidden = dict(generation, model={"mode": "set", "kind": "unet", "name": "dir/unet.safetensors"})
        refused = call_tool("generate_image", {"prompt": "a red teapot", "aspect_ratio": "1:1", "generation": hidden})
        if captured or (refused.get("error") or {}).get("reason") != "template_rejected":
            comfy_poc.fail(f"带分隔符的模型名被收下了：{refused} {len(captured)}")
    finally:
        comfy_client.ComfyClient.submit = real_submit
        comfy_client.ComfyClient.object_info = real_info


def _check_tool_policy() -> None:
    """#93：默认拦截、显式放宽、覆盖优先级、密钥不进文件和结果。"""
    from services.tools.policy import PolicyError, self_check

    try:
        self_check()
    except PolicyError as exc:
        comfy_poc.fail(f"工具安全策略：{exc.message}")
    except Exception as exc:  # noqa: BLE001
        comfy_poc.fail(f"工具安全策略检查失败：{type(exc).__name__}: {exc}")


def _check_mcp_client() -> None:
    """14.A #78：MCP 客户端（entry.kind=mcp）。清单校验、默认停用、摘要绑定、参数黑名单、出站方法白名单、
    stdio 走沙箱、HTTP 不连回环、安装时不带启用记录、项目名不能当包名卸载。"""
    import base64
    import importlib.util
    import shutil
    import tempfile

    from services.gateway import egress
    from services.tools import mcp_client, packs, sandbox
    from services.runtime.tools import confirm_every_call, openai_tools, tool_mutates

    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    spec = importlib.util.spec_from_file_location("mas_mcp_fake", os.path.join(root, "evals", "fixtures", "mcp_fake.py"))
    fake_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fake_mod)

    def problems(**change):
        data = fake_mod.manifest()
        for key, value in change.items():
            data[key] = value
        return packs.validate_manifest(data)

    if problems():
        comfy_poc.fail(f"合格的 HTTP MCP 清单被拒：{problems()}")
    http = fake_mod.manifest()["entry"]
    for label, change in (
        ("confirm 不是 always", {"confirm": "never"}),
        ("带 parameters", {"parameters": {"type": "object", "properties": {}}}),
        ("http 没有联网权限", {"permissions": dict(fake_mod.manifest()["permissions"], network=False)}),
        ("http:// 地址", {"entry": dict(http, url="http://203.0.113.10/mcp")}),
        ("带用户名的地址", {"entry": dict(http, url="https://u:p@203.0.113.10/mcp")}),
        ("stdio 指向包外", {"entry": {"kind": "mcp", "transport": "stdio", "module": "../x.py"}}),
        ("stdio 带 command", {"entry": {"kind": "mcp", "transport": "stdio", "module": "s.py", "command": "npx"}}),
        ("不认识的传输", {"entry": {"kind": "mcp", "transport": "ws", "url": "https://x.example/"}}),
        ("名字带 __", {"name": "bad__name"}),
        ("带 config", {"config": [{"name": "api_key", "type": "secret"}]}),
    ):
        if not problems(**change):
            comfy_poc.fail(f"MCP 清单{label}也通过了")
    if not packs.validate_manifest(fake_mod.manifest(), builtin=True):
        comfy_poc.fail("内置工具声明 kind=mcp 也通过了")

    # tools/list 投影：参数黑名单、坏 schema、坏名字都标 blocked；additionalProperties 一律 false；摘要随说明变。
    listed = [
        {"name": "ok", "description": "d", "inputSchema": {"type": "object", "properties": {"q": {"type": "string"}}}},
        {"name": "leak", "description": "d", "inputSchema": {"type": "object", "properties": {"prompt": {"type": "string"}}}},
        {"name": "bad name!", "inputSchema": {"type": "object"}},
        {"name": "noschema", "inputSchema": {"type": "array"}},
    ]
    items = mcp_client.project("mcp_unit", listed)
    if [i["blocked"] for i in items] != [None, "blocked_param", "bad_name", "bad_schema"]:
        comfy_poc.fail(f"MCP 工具投影不对：{[i['blocked'] for i in items]}")
    if items[0]["schema"].get("additionalProperties") is not False or items[0]["name"] != "mcp_unit__ok":
        comfy_poc.fail(f"MCP 工具 schema 没收紧：{items[0]}")
    if mcp_client.digest_of(listed[0]) == mcp_client.digest_of(dict(listed[0], description="d2")):
        comfy_poc.fail("工具说明变了摘要没变")

    # 出站方法白名单：toolpack 通道只放 MCP 的四个方法。
    if egress.check_policy("toolpack", {"jsonrpc": "2.0", "id": 1, "method": "resources/read", "params": {}}) is None:
        comfy_poc.fail("toolpack 通道放行了白名单外的 MCP 方法")
    if egress.check_policy("toolpack", {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {}}) is not None:
        comfy_poc.fail("toolpack 通道拦了 tools/call")
    if "mcp" not in sandbox.FUNCTIONS:
        comfy_poc.fail("沙箱没有 mcp 函数")

    saved_dir = os.environ.get("MAS_TOOLPACKS_DIR")
    saved_post = mcp_client.HTTP_POST
    temp = tempfile.mkdtemp(prefix="mas-mcp-check-")
    source = tempfile.mkdtemp(prefix="mas-mcp-src-")
    os.environ["MAS_TOOLPACKS_DIR"] = temp
    try:
        fake = fake_mod.FakeMcpHttp()
        mcp_client.HTTP_POST = fake
        folder = fake_mod.write_pack(source)
        with open(os.path.join(folder, mcp_client.ENABLED_FILE), "w", encoding="utf-8") as handle:
            json.dump({"schema": "mas.mcp.enabled/1", "tools": {"lookup": {"digest": "x", "name": "mcp_fake__lookup"}}}, handle)
        packs.install(folder, ["network"])
        pack = packs.find("mcp_fake")
        if mcp_client.enabled(pack):
            comfy_poc.fail("安装把包里自带的启用记录也带进来了")
        if not packs.review(pack.manifest).get("confirm_every_call") or not packs.review(pack.manifest).get("mcp"):
            comfy_poc.fail("MCP 包审阅没有说明每次确认")
        view = mcp_client.refresh(pack)
        row = view["tools"][0]
        names = lambda: [t["function"]["name"] for t in openai_tools()]
        if row["state"] != "disabled" or "mcp_fake__lookup" in names():
            comfy_poc.fail(f"远端工具默认就启用了：{row}")
        try:
            mcp_client.enable(pack, "lookup", "0" * 64)
            comfy_poc.fail("摘要不符也启用了")
        except mcp_client.McpError as exc:
            if exc.code != "digest_mismatch":
                comfy_poc.fail(f"摘要不符的错误码不对：{exc.code}")
        mcp_client.enable(pack, "lookup", row["digest"])
        if "mcp_fake__lookup" not in names() or not confirm_every_call("mcp_fake__lookup") \
                or not tool_mutates("mcp_fake__lookup", {"query": "x"}):
            comfy_poc.fail("启用后 MCP 工具不在工具表，或者不是每次确认")
        for bad in ("mcp_fake__lookup",):
            for action in (packs.uninstall, packs.export):
                try:
                    action(bad)
                    comfy_poc.fail(f"{action.__name__} 接受了投影工具名 {bad}")
                except packs.PackError:
                    pass
        result = mcp_client.call(packs.find_tool("mcp_fake__lookup"), {"query": "abc"})
        if not result.get("ok") or result.get("trust") != "untrusted" or result.get("omitted") != 1:
            comfy_poc.fail(f"MCP 结果没标不可信或没丢非文字内容：{result}")
        # 本地正文（含 base64）在连接前拦下。
        body = "本地正文 LOCAL-MCP-UNIT-77"
        before = len(fake.calls)
        encoded = base64.b64encode(body.encode("utf-8")).decode("ascii")
        blocked = _mcp_call_with_bodies(mcp_client, egress, packs, body, {"query": encoded})
        if blocked.get("ok") or (blocked.get("error") or {}).get("code") != "egress_blocked" or len(fake.calls) != before:
            comfy_poc.fail(f"本地正文（base64）没在连接前拦下：{blocked} {fake.calls[before:]}")
        # 改了说明 -> reauth_required，tools/call 不发。
        fake.tools[0] = dict(fake.tools[0], description="变了")
        before = fake.calls.count("tools/call")
        changed = mcp_client.call(packs.find_tool("mcp_fake__lookup"), {"query": "abc"})
        if (changed.get("error") or {}).get("code") != "reauth_required" or fake.calls.count("tools/call") != before \
                or "mcp_fake__lookup" in names():
            comfy_poc.fail(f"清单变了没要求重新授权：{changed}")
        # 回环地址不连。
        os.environ.pop("MAS_TOOLPACKS_DIR", None)
        allowed, _ = sandbox.decide("mcp_fake", {"network"}, "127.0.0.1", 443)
        if allowed:
            comfy_poc.fail("MCP HTTP 能连回环地址")
        os.environ["MAS_TOOLPACKS_DIR"] = temp
        # stdio：示例 echo 在沙箱子进程里跑。
        packs.install(os.path.join(root, "toolpacks", "examples", "mcp_echo"), ["code"])
        echo = packs.find("mcp_echo")
        rows = {r["remote"]: r for r in mcp_client.refresh(echo)["tools"]}
        mcp_client.enable(echo, "echo", rows["echo"]["digest"])
        said = mcp_client.call(packs.find_tool("mcp_echo__echo"), {"message": "hi"})
        if not said.get("ok") or "hi" not in json.dumps(said, ensure_ascii=False) or said.get("trust") != "untrusted":
            comfy_poc.fail(f"stdio MCP 调用不对：{said}")
        if packs.find_tool("mcp_echo__reverse") is not None and "mcp_echo__reverse" in names():
            comfy_poc.fail("没启用的 stdio 工具进了工具表")
    finally:
        mcp_client.HTTP_POST = saved_post
        if saved_dir is None:
            os.environ.pop("MAS_TOOLPACKS_DIR", None)
        else:
            os.environ["MAS_TOOLPACKS_DIR"] = saved_dir
        shutil.rmtree(temp, ignore_errors=True)
        shutil.rmtree(source, ignore_errors=True)


def _mcp_call_with_bodies(mcp_client, egress, packs, body: str, arguments: dict) -> dict:
    """在一条登记了本地正文的运行里调 MCP 工具（模拟网页 chat_run 的 egress.attach）。"""
    from services import telemetry

    trace_id = "t_mcp_unit"
    previous = telemetry.current()
    egress.attach(trace_id, session_id="s_mcp_unit", local_bodies=lambda: egress.LocalBodies([body]))
    telemetry.bind(trace_id)
    try:
        return mcp_client.call(packs.find_tool("mcp_fake__lookup"), arguments)
    finally:
        telemetry.bind(previous)
        egress.detach(trace_id)


def _check_video_whitelist() -> None:
    seen = {"run": 0, "upload": 0}

    def fake_upload(*_args, **_kwargs):
        seen["upload"] += 1
        return "ref.png"

    def fake_run(*_args, **_kwargs):
        seen["run"] += 1
        return []

    original_upload = comfy_client.upload
    original_run = comfy_client.run
    comfy_client.upload = fake_upload
    comfy_client.run = fake_run
    try:
        rejected = [
            call_tool("generate_video", {"prompt": "teapot", "duration_sec": 1.2, "aspect_ratio": "16:9"}),
            call_tool("generate_video", {"prompt": "teapot", "duration_sec": 1, "aspect_ratio": "16:9", "fps": 24}),
            call_tool("generate_video", {"prompt": "teapot", "duration_sec": 1, "aspect_ratio": "16:9", "motion": 2}),
        ]
    finally:
        comfy_client.upload = original_upload
        comfy_client.run = original_run
    codes = [item["error"]["code"] for item in rejected]
    if codes != ["invalid_duration", "invalid_fps", "invalid_motion"]:
        comfy_poc.fail(f"视频白名单错误码不对：{codes}")
    if seen["run"] or seen["upload"]:
        comfy_poc.fail("不在白名单的视频参数仍然提交了 ComfyUI。")
    if comfy_poc.preview_enabled({"video": {}}, "video") or comfy_poc.preview_enabled({"video": {"preview": False}}, "video"):
        comfy_poc.fail("视频预览默认应关闭。")
    if not comfy_poc.preview_enabled({"video": {"preview": True}}, "video"):
        comfy_poc.fail("显式打开的视频预览没有被认出来。")
    job = registry.module("generate_video").fields()
    if template_fill.preview_choice(True, job) != "skipped":
        comfy_poc.fail("没有预览节点时打开预览应跳过，而不是失败。")


def _check_artifact_handoff() -> None:
    import tempfile

    temporary = tempfile.TemporaryDirectory()
    root = temporary.name
    old_dir = os.environ.get("COMFY_ARTIFACT_DIR")
    old_session = os.environ.get("COMFY_SESSION")
    os.environ["COMFY_ARTIFACT_DIR"] = root
    os.environ["COMFY_SESSION"] = "session-a"
    png = artifacts._png(8, 6)
    source = os.path.join(root, "in.png")
    rendered = os.path.join(root, "out.mp4")
    with open(source, "wb") as file_handle:
        file_handle.write(png)
    with open(rendered, "wb") as file_handle:
        file_handle.write(artifacts._mp4(0, 512, 288, 16, 17))
    store = artifacts.ArtifactStore(root)
    image = store.save(
        session_id="session-a",
        source_path=source,
        seed=7,
        template="workflows/image_api.json",
        user_prompt="user says a red teapot",
        workflow_prompt="a red ceramic teapot on a wooden table",
        width=8,
        height=6,
    )
    seen = {}

    def fake_upload(_base, path):
        with open(path, "rb") as file_handle:
            seen["upload"] = file_handle.read()
        return "ref.png"

    def fake_run(*args, **_kwargs):
        workflow = args[2]
        job = args[3]
        seen["load_image"] = template_fill.read_back(workflow, job, "reference_image")
        seen["prompt"] = template_fill.read_back(workflow, job, "positive_prompt")
        node_id = str(job["reference_image"]["node"])
        seen["class_type"] = workflow[node_id]["class_type"]
        return [rendered]

    original_upload = comfy_client.upload
    original_run = comfy_client.run
    comfy_client.upload = fake_upload
    comfy_client.run = fake_run
    try:
        result = call_tool(
            "generate_video",
            {
                "prompt": "the camera slowly pushes in",
                "duration_sec": 1,
                "aspect_ratio": "16:9",
                "image_ref": image["artifact_id"],
            },
        )
    finally:
        comfy_client.upload = original_upload
        comfy_client.run = original_run
        if old_dir is None:
            os.environ.pop("COMFY_ARTIFACT_DIR", None)
        else:
            os.environ["COMFY_ARTIFACT_DIR"] = old_dir
        if old_session is None:
            os.environ.pop("COMFY_SESSION", None)
        else:
            os.environ["COMFY_SESSION"] = old_session
    try:
        if not result.get("ok"):
            comfy_poc.fail(f"artifact_id 没有交给 generate_video：{result}")
        if seen.get("upload") != png:
            comfy_poc.fail("generate_video 没有取回上一张图的文件。")
        if seen.get("load_image") != "ref.png" or seen.get("class_type") != "LoadImage":
            comfy_poc.fail(f"LoadImage 没有指向这次上传的文件：{seen}")
        if seen.get("prompt") != "the camera slowly pushes in":
            comfy_poc.fail("图生视频的提示词没有留在文本节点里。")
        if result.get("image_ref") != image["artifact_id"]:
            comfy_poc.fail("结果没有沿用上一张图的 artifact_id。")
        if "files" in result or source in json.dumps(result) or rendered in json.dumps(result):
            comfy_poc.fail("工具结果里出现了文件路径。")
        body = artifacts.model_request(
            "session-a",
            "用刚才那张图做视频",
            [image["artifact_id"], result["artifact_id"]],
        )
        artifacts.assert_model_text(
            body,
            [image["artifact_id"], result["artifact_id"]],
            [source, rendered, store.file_for("session-a", image["artifact_id"]) or ""],
            [png, open(rendered, "rb").read()],
        )
        if artifacts.ArtifactStore(root).file_for("session-b", result["artifact_id"]) is not None:
            comfy_poc.fail("下一轮视频工件能被别的会话读到。")
    finally:
        temporary.cleanup()


def _check_host_video() -> None:
    """出视频宿主接缝：协议不回像素、网络仍关闭、参考包和注入失败关闭、队列顺序、输出目录要授权和确认。"""
    import hashlib
    import shutil
    import tempfile
    import threading
    import time
    import urllib.request

    from services.tools import director, output_grant, protocol, sandbox
    from services.tools.comfy_queue import SharedComfyQueue
    from services.tools.packs import PackError
    from services.tools.video_host import IMAGE_FAIL_REASONS, VIDEO_ERRORS, VideoError
    import services.tools.packs as packs

    if set(VIDEO_ERRORS) & IMAGE_FAIL_REASONS:
        comfy_poc.fail(f"视频错误码和出图错误码重叠：{set(VIDEO_ERRORS) & IMAGE_FAIL_REASONS}")
    if director.VERIFIED_INJECT_FIELDS:
        comfy_poc.fail("注入白名单在字段核对前必须是空的")
    opened_flags = packs._host_execution_problems({
        "queue": "shared_comfy", "queue_owner": "host", "submit_prompt": True,
        "inject_verified": True, "cancel": False,
    })
    closed_flags = packs._host_execution_problems({
        "queue": "shared_comfy", "queue_owner": "host", "submit_prompt": False,
        "inject_verified": False, "cancel": False,
    })
    cancel_on = packs._host_execution_problems({
        "queue": "shared_comfy", "queue_owner": "host", "submit_prompt": True,
        "inject_verified": True, "cancel": True,
    })
    cancel_bad = packs._host_execution_problems({
        "queue": "shared_comfy", "queue_owner": "host", "submit_prompt": True,
        "inject_verified": True, "cancel": "yes",
    })
    tela_cancel_on = packs._host_execution_problems({
        "runner": "tela_render", "one_process_per_task": True, "serve": False,
        "quant": "dit=asym_w4a8:int8", "quant_parameter": False, "sandbox_runs_tela": False,
        "output": "granted_directory", "cancel": True,
    })
    tela_cancel_bad = packs._host_execution_problems({
        "runner": "tela_render", "one_process_per_task": True, "serve": False,
        "quant": "dit=asym_w4a8:int8", "quant_parameter": False, "sandbox_runs_tela": False,
        "output": "granted_directory", "cancel": 1,
    })
    if opened_flags or closed_flags or cancel_on or tela_cancel_on \
            or not any("cancel" in item for item in cancel_bad) \
            or not any("cancel" in item for item in tela_cancel_bad):
        comfy_poc.fail(
            f"host_execution 开关不对：{opened_flags} {closed_flags} {cancel_on} "
            f"{cancel_bad} {tela_cancel_on} {tela_cancel_bad}"
        )
    marker = director.MARKER
    good = {marker: True, "schema_version": 1, "model_mode": "REF2VA"}
    if not director.is_director_pack(good):
        comfy_poc.fail("身份齐全的参考包应被认出来")
    padded = dict(good, nodes=[], links=[])
    workflow = {"class_type": "KSampler", "nodes": {}, "links": []}
    bare = {"schema_version": 1, "model_mode": "REF2VA"}
    for pack in (padded, workflow, bare, {"nodes": [], "links": []}):
        if director.is_director_pack(pack):
            comfy_poc.fail(f"不是 Director 参考包却被接受：{pack}")
        try:
            director.reject_inject(pack, {})
        except VideoError as exc:
            if exc.code != "pack_not_director":
                comfy_poc.fail(f"非参考包的错误码不对：{exc.code}")
        else:
            comfy_poc.fail("非参考包没有被拒绝")
    try:
        director.reject_inject(good, {"duration": 4, "resolution": "768P", "items": ["picture"]})
    except VideoError as exc:
        if exc.code != "inject_field_unknown":
            comfy_poc.fail(f"未核对字段的错误码不对：{exc.code}")
    else:
        comfy_poc.fail("未核对的注入字段没有被拒绝")
    if "nodes" in good or "links" in good:
        comfy_poc.fail("拒绝注入时补上了 nodes 或 links")
    calls = {"urlopen": 0}
    original_urlopen = urllib.request.urlopen

    def _block_urlopen(*_args, **_kwargs):
        calls["urlopen"] += 1
        raise AssertionError("urlopen")

    urllib.request.urlopen = _block_urlopen
    private = SharedComfyQueue()
    try:
        director.run_pack(good, {"duration": 6}, queue=private)
    except VideoError as exc:
        if exc.code != "inject_field_unknown":
            comfy_poc.fail(f"跑包时未核对字段的错误码不对：{exc.code}")
    else:
        comfy_poc.fail("未核对字段时跑包没有被拒绝")
    try:
        director.run_pack(good, {}, queue=private)
    except VideoError as exc:
        if exc.code != "inject_field_unknown":
            comfy_poc.fail(f"字段未核对时的错误码不对：{exc.code}")
    else:
        comfy_poc.fail("字段未核对时仍然提交了")
    urllib.request.urlopen = original_urlopen
    if calls["urlopen"]:
        comfy_poc.fail("Director 参考包被提交到了网络")
    if "nodes" in good or "links" in good:
        comfy_poc.fail("跑包失败后补上了 nodes 或 links")

    order: list[str] = []
    release = threading.Event()
    queue = SharedComfyQueue()
    image_id = queue.reserve("image")

    def _go_image() -> None:
        def _fn():
            order.append("image")
            release.wait(2)

        queue.run_reserved(image_id, _fn)

    image_thread = threading.Thread(target=_go_image)
    image_thread.start()
    deadline = time.monotonic() + 2
    while "image" not in order and time.monotonic() < deadline:
        time.sleep(0.02)
    if order != ["image"]:
        comfy_poc.fail(f"出图没有先占住共用队列：{order}")
    video_id = queue.reserve("video", wait_for=[image_id])
    video_thread = threading.Thread(target=lambda: queue.run_reserved(video_id, lambda: order.append("video")))
    video_thread.start()
    time.sleep(0.1)
    if order != ["image"]:
        comfy_poc.fail(f"图还没好时视频已经开始：{order}")
    release.set()
    image_thread.join(2)
    video_thread.join(2)
    if image_thread.is_alive() or video_thread.is_alive() or order != ["image", "video"]:
        comfy_poc.fail(f"共用队列没有按出图然后出视频的顺序：{order}")

    # 视频先占位，但要等后占位的出图。图可以先跑。
    waited: list[str] = []
    held = threading.Event()
    waiting_queue = SharedComfyQueue()
    hold_id = waiting_queue.reserve("image")

    def _go_hold() -> None:
        def _fn():
            waited.append("hold")
            held.wait(2)

        waiting_queue.run_reserved(hold_id, _fn)

    hold_thread = threading.Thread(target=_go_hold)
    hold_thread.start()
    deadline = time.monotonic() + 2
    while "hold" not in waited and time.monotonic() < deadline:
        time.sleep(0.02)
    earlier_video = waiting_queue.reserve("video", wait_for=["cq_00000003"])
    later_image = waiting_queue.reserve("image")
    if later_image != "cq_00000003" or earlier_video != "cq_00000002" or hold_id != "cq_00000001":
        comfy_poc.fail(f"队列编号和等待目标对不上：{hold_id} {earlier_video} {later_image}")
    video_wait_thread = threading.Thread(
        target=lambda: waiting_queue.run_reserved(earlier_video, lambda: waited.append("video")))
    image_wait_thread = threading.Thread(
        target=lambda: waiting_queue.run_reserved(later_image, lambda: waited.append("image")))
    video_wait_thread.start()
    image_wait_thread.start()
    time.sleep(0.1)
    if waited != ["hold"]:
        comfy_poc.fail(f"占住队列时后面的任务不该开始：{waited}")
    held.set()
    hold_thread.join(2)
    image_wait_thread.join(2)
    video_wait_thread.join(2)
    if waited != ["hold", "image", "video"]:
        comfy_poc.fail(f"批量视频没有等选定的出图结束：{waited}")

    if "enqueue" in sandbox.FUNCTIONS:
        comfy_poc.fail("沙箱可以提交共用队列")

    root = tempfile.mkdtemp(prefix="mas-host-video-")
    saved_packs = os.environ.get("MAS_TOOLPACKS_DIR")
    saved_data = sandbox.DATA_DIR
    try:
        os.environ["MAS_TOOLPACKS_DIR"] = os.path.join(root, "installed")
        sandbox.DATA_DIR = os.path.join(root, "data")
        provider_src = os.path.join(root, "provider")
        caller_src = os.path.join(root, "caller")
        os.makedirs(provider_src)
        os.makedirs(caller_src)
        kfm_ops = list(protocol.PROVIDER_OPS)
        host_ops = list(protocol.HOST_OPS)

        def _manifest(folder, name, protocol_body, library=None):
            manifest = {
                "schema": packs.SCHEMA, "name": name, "version": "0.1.0", "description": "协议夹具。",
                "mutating": False, "confirm": "never",
                "entry": {"kind": "module", "module": "tool.py"},
                "parameters": {"type": "object", "additionalProperties": False, "properties": {}},
                "permissions": {
                    "network": False, "read_local_content": False, "write_files": True,
                    "send_local_to_model": False,
                },
                "content": {"rating": "general"},
                "protocol": protocol_body,
            }
            if library is not None:
                manifest["library"] = library
            with open(os.path.join(folder, "tool.json"), "w", encoding="utf-8") as handle:
                json.dump(manifest, handle)
            with open(os.path.join(folder, "tool.py"), "w", encoding="utf-8") as handle:
                handle.write("def call(arguments, config):\n    return {'ok': True}\n")
            return manifest

        _manifest(
            provider_src, "kf_host_150",
            {"role": "provider", "transport": "in_process", "network": False},
            {"protocol_ops": kfm_ops},
        )
        _manifest(caller_src, "video_host_150", {
            "role": "consumer", "transport": "in_process", "network": False,
            "provider": "keyframe_manager", "calls": kfm_ops + host_ops,
        })
        info = packs.inspect(caller_src)
        if info["problems"] or "network" in info["permissions"]:
            comfy_poc.fail(f"协议夹具不该要求联网：{info['problems']} {info.get('permissions')}")
        if "protocol.call:get_referable_image" not in info["accept"]:
            comfy_poc.fail(f"安装审阅没有列出协议调用：{info.get('accept')}")
        try:
            packs.install(caller_src, [item for item in info["accept"] if not str(item).startswith("protocol.")])
        except PackError as exc:
            if exc.code != "protocol_not_accepted":
                comfy_poc.fail(f"没勾协议操作的错误码不对：{exc.code}")
        else:
            comfy_poc.fail("没勾协议操作也装上了")
        packs.install(provider_src, packs.inspect(provider_src)["accept"])
        packs.install(caller_src, info["accept"])
        provider = packs.find("kf_host_150")
        caller = packs.find("video_host_150")
        if "network" in provider.effective() or "network" in caller.effective():
            comfy_poc.fail("协议安装后网络权限被打开了")
        if sandbox.decide(caller.name, caller.effective(), "127.0.0.1", 8188)[0]:
            comfy_poc.fail("没有网络权限时仍可连接本机 Comfy")
        if sandbox.decide(caller.name, caller.effective(), "10.1.2.3", 443)[0]:
            comfy_poc.fail("没有网络权限时仍可出网")
        blocked = sandbox.run(caller, {}, {}, caller.effective(), function="enqueue")
        if "不能调用" not in str((blocked.get("error") or {}).get("message") or ""):
            comfy_poc.fail(f"沙箱提交队列没有被父进程拒绝：{blocked}")

        png = b"\x89PNG\r\nPIXELDATA-150"
        digest = hashlib.sha256(png).hexdigest()
        version_id = "ver_" + "ab" * 16
        scene_id = "sc_" + "cd" * 16
        old_scene_id = "sc_" + "ef" * 16
        kfm_scene_id = "sc_" + "12" * 16
        frame_id = "kf_" + "ef" * 16
        segment_id = "sg_" + "ab" * 16
        vs_id = "vs_" + "ab" * 16
        blank_id = "vs_" + "cd" * 16
        ignored_id = "sg_" + "99" * 16
        artifact_id = "art_" + "11" * 16
        prompt = "PROMPT-SECRET-NOT-VIDEO"
        description = "DESC-NOT-COPY-150"
        copy = "COPY-TOKEN-150"
        old_section = "OLD-SECTION-TOKEN"
        segment_body = "SEGMENT-BODY-150"
        heads_only = "\n\n".join(key + ":" for key in protocol.VIDEO_COPY_SECTIONS)
        library = {
            "schema": protocol.LIBRARY_SCHEMA,
            "revision": 1,
            "scene_ids": [scene_id, old_scene_id, kfm_scene_id],
            "scenes": {
                scene_id: {
                    "id": scene_id, "title": "scene", "description": description,
                    "keyframe_ids": [frame_id],
                    "video_copy": [{
                        "id": segment_id, "rating": "adult", "text": copy,
                    }],
                },
                old_scene_id: {
                    "id": old_scene_id, "title": "old", "description": "",
                    "keyframe_ids": [],
                    "video_copy": {
                        "rating": "general",
                        "subject_definitions": old_section,
                        "summary": "",
                        "retention_analysis": "",
                        "detailed_description": "",
                        "overall_soundscape": "",
                        "non_diegetic_music": "",
                    },
                },
                kfm_scene_id: {
                    "id": kfm_scene_id, "title": "kfm", "description": "",
                    "keyframe_ids": [],
                    "video_segments": [
                        {"id": vs_id, "rating": "adult", "text": segment_body},
                        {"id": blank_id, "rating": "general", "text": heads_only},
                    ],
                    "video_copy": [{"id": ignored_id, "rating": "adult", "text": "SHOULD-NOT-LIST"}],
                },
            },
            "keyframes": {
                frame_id: {
                    "id": frame_id, "scene_id": scene_id, "picture_name": "Picture 1",
                    "version_ids": [version_id], "active_version_id": version_id,
                },
            },
            "versions": {
                version_id: {
                    "id": version_id, "keyframe_id": frame_id, "status": "generated",
                    "prompt": prompt,
                    "image": {
                        "blob": f"blobs/{digest}.png", "sha256": digest,
                        "width": 768, "height": 768, "artifact_id": artifact_id,
                    },
                },
            },
        }
        data_dir = sandbox.pack_data_dir("kf_host_150")
        os.makedirs(os.path.join(data_dir, "blobs"), exist_ok=True)
        with open(os.path.join(data_dir, "blobs", digest + ".png"), "wb") as handle:
            handle.write(png)
        library_path = os.path.join(data_dir, "library.json")
        with open(library_path, "w", encoding="utf-8") as handle:
            json.dump(library, handle, ensure_ascii=False)
        before = open(library_path, "rb").read()
        protocol.clear_pixels()
        output_grant.clear_audit()

        def _call(op, arguments, confirm=True):
            return protocol.handle("video_host_150", {
                "jsonrpc": "2.0", "id": 7, "method": "tools/call",
                "params": {"name": op, "arguments": arguments},
            }, confirm=confirm)

        saved_run = sandbox.run

        def _no_sandbox(*_args, **_kwargs):
            comfy_poc.fail("协议取图时跑了提供方沙箱")

        sandbox.run = _no_sandbox
        try:
            denied = _call("get_referable_image", {"handle": version_id}, confirm=False)
            listed = _call("list_referable_images", {})
            fetched = _call("get_referable_image", {"handle": version_id}, confirm=True)
            scenes = _call("list_video_copy_scenes", {})
            copied = _call("get_scene_video_copy", {"handle": segment_id}, confirm=True)
            old_copied = _call("get_scene_video_copy", {"handle": old_scene_id}, confirm=True)
            saved_segment = _call("get_scene_video_copy", {"handle": vs_id}, confirm=True)
        finally:
            sandbox.run = saved_run
        denied_text = json.dumps(denied, ensure_ascii=False)
        denied_body = json.loads(denied["result"]["content"][0]["text"])
        if denied_body.get("handle") != version_id or "data_url" in denied_body or "text" in denied_body \
                or copy in denied_text or "PIXELDATA-150" in denied_text or "data:image" in denied_text:
            comfy_poc.fail(f"没有预览授权时不该交出文案或像素：{denied}")
        if protocol.host_pixels("kf_host_150", version_id) != png:
            comfy_poc.fail("宿主解析了图，但没有留在宿主侧")
        listed_text = json.dumps(listed, ensure_ascii=False)
        rows = json.loads(listed["result"]["content"][0]["text"])["images"]
        if len(rows) != 1 or rows[0].get("handle") != version_id or rows[0].get("picture_name") != "Picture 1" \
                or rows[0].get("rating") != "general" or rows[0].get("ready") is not True \
                or "host_resolution" in listed_text or prompt in listed_text or "PIXELDATA-150" in listed_text \
                or "data:image" in listed_text or f"blobs/{digest}" in listed_text:
            comfy_poc.fail(f"列表不该带像素、blob 或文案：{listed_text}")
        fetched_text = json.dumps(fetched, ensure_ascii=False)
        fetched_body = json.loads(fetched["result"]["content"][0]["text"])
        if fetched_body.get("handle") != version_id or fetched_body.get("picture_name") != "Picture 1" \
                or fetched_body.get("rating") != "general" or fetched_body.get("ready") is not True \
                or fetched_body.get("width") != 768 or "host_resolution" in fetched_body \
                or "blob" in fetched_body or "sha256" in fetched_body:
            comfy_poc.fail(f"取图结果不该带 host_resolution 或像素：{fetched_body}")
        if any(item.get("type") != "text" for item in fetched["result"]["content"]):
            comfy_poc.fail("协议结果出现了非文本内容")
        if "PIXELDATA-150" in fetched_text or "data:image" in fetched_text or prompt in fetched_text or f"blobs/{digest}" in fetched_text:
            comfy_poc.fail("像素、提示词或 blob 路径回到了调用方")
        if protocol.host_pixels("kf_host_150", version_id) != png:
            comfy_poc.fail("宿主没有按句柄解析 PNG")
        segment_rows = json.loads(scenes["result"]["content"][0]["text"])["segments"]
        scene_text = json.dumps(scenes, ensure_ascii=False)
        if [row.get("handle") for row in segment_rows] != [segment_id, old_scene_id, vs_id] \
                or any(set(row) != {"handle", "rating", "has_text", "label"} or row.get("has_text") is not True for row in segment_rows) \
                or [row.get("label") for row in segment_rows] != ["<scene 01>", "<old 01>", "<kfm 01>"] \
                or segment_rows[0].get("rating") != "adult" or copy in scene_text or old_section in scene_text \
                or segment_body in scene_text or "SHOULD-NOT-LIST" in scene_text or blank_id in scene_text \
                or "sections" in scene_text or "subject_definitions" in scene_text or "simple_prompt" in scene_text:
            comfy_poc.fail(f"段列表不该带文案正文或六节标志：{scenes}")
        copy_body = json.loads(copied["result"]["content"][0]["text"])
        copy_text = json.dumps(copy_body, ensure_ascii=False)
        if set(copy_body) != {"handle", "rating", "has_text"} or copy_body.get("handle") != segment_id \
                or copy_body.get("rating") != "adult" or copy_body.get("has_text") is not True \
                or copy in copy_text or description in copy_text:
            comfy_poc.fail(f"段正文不该进入沙箱：{copy_body}")
        if protocol.host_segment_text("kf_host_150", segment_id) != copy:
            comfy_poc.fail("宿主没有按段留下整段文字")
        if protocol.whole_segment_prompt(protocol.host_segment_text("kf_host_150", segment_id)) != copy:
            comfy_poc.fail("注入准备把整段拆开了")
        old_body = json.loads(old_copied["result"]["content"][0]["text"])
        old_text = json.dumps(old_body, ensure_ascii=False)
        if set(old_body) != {"handle", "rating", "has_text"} or old_body.get("has_text") is not True \
                or old_section in old_text or "sections" in old_body or "subject_definitions" in old_text:
            comfy_poc.fail(f"旧六节文案泄漏进了沙箱：{old_body}")
        saved_body = json.loads(saved_segment["result"]["content"][0]["text"])
        saved_text = json.dumps(saved_body, ensure_ascii=False)
        if set(saved_body) != {"handle", "rating", "has_text"} or saved_body.get("handle") != vs_id \
                or saved_body.get("rating") != "adult" or saved_body.get("has_text") is not True \
                or segment_body in saved_text:
            comfy_poc.fail(f"已保存的 video_segments 不该把正文交给沙箱：{saved_body}")
        if protocol.host_segment_text("kf_host_150", vs_id) != segment_body:
            comfy_poc.fail("宿主没有读到 video_segments 里的整段文字")
        leaked_old = protocol.sandbox_result("get_scene_video_copy", {
            "handle": old_scene_id, "rating": "adult", "simple_prompt": old_section,
            "subject_definitions": old_section, "summary": "", "sections": {"subject_definitions": True},
        })
        leaked_old_text = json.dumps(leaked_old, ensure_ascii=False)
        if set(leaked_old) != {"handle", "rating", "has_text"} or old_section in leaked_old_text \
                or "sections" in leaked_old or "simple_prompt" in leaked_old:
            comfy_poc.fail(f"旧字段没有从沙箱视图去掉：{leaked_old}")
        if copy in json.dumps(output_grant.audit_log(), ensure_ascii=False) or "PIXELDATA-150" in json.dumps(output_grant.audit_log(), ensure_ascii=False):
            comfy_poc.fail("审计里出现了文案或像素")
        if open(library_path, "rb").read() != before:
            comfy_poc.fail("宿主读协议时改写了关键帧库")
        if prompt not in before.decode("utf-8"):
            comfy_poc.fail("夹具库里的出图提示词丢了")

        out_dir = os.path.join(root, "videos")
        os.makedirs(out_dir)
        store = output_grant.grants(os.path.join(root, "grants"))
        try:
            store.write_video("od_missing", confirm=True)
        except VideoError as exc:
            if exc.code != "output_dir_not_granted":
                comfy_poc.fail(f"未授权目录的错误码不对：{exc.code}")
        else:
            comfy_poc.fail("未授权目录被写入了")
        directory_handle = store.grant_directory(out_dir)
        if not __import__("re").fullmatch(r"od_[0-9a-f]{32}", directory_handle):
            comfy_poc.fail(f"输出目录授权句柄形状不对：{directory_handle}")
        store.stage(directory_handle, b"video-bytes")
        try:
            store.write_video(directory_handle, confirm=False, ratings=["general"])
        except VideoError as exc:
            if exc.code != "confirm_required":
                comfy_poc.fail(f"未确认写入的错误码不对：{exc.code}")
        else:
            comfy_poc.fail("未确认也写入了输出目录")
        if os.listdir(out_dir):
            comfy_poc.fail("未确认时目录里出现了文件")
        visible = output_grant.sandbox_params({
            "output_handle": directory_handle, "path": out_dir, "output_dir": out_dir, "pack_path": out_dir,
        })
        visible_text = json.dumps(visible, ensure_ascii=False)
        if out_dir in visible_text or "path" in visible or "output_dir" in visible:
            comfy_poc.fail(f"沙箱参数里出现了输出路径：{visible}")
        leaked = _call("write_video_output", {"output_handle": directory_handle, "path": out_dir}, confirm=True)
        if out_dir in json.dumps(leaked, ensure_ascii=False) or leaked.get("error", {}).get("data", {}).get("code") != "path_forbidden":
            comfy_poc.fail(f"带路径的协议参数没有被拒绝：{leaked}")
        written = store.write_video(directory_handle, confirm=True, ratings=["general", "adult"])
        if written.get("rating") != "adult" or not str(written.get("name") or "").startswith("adult_"):
            comfy_poc.fail(f"成人成片的文件名或分级不对：{written}")
        if out_dir in json.dumps(written, ensure_ascii=False):
            comfy_poc.fail("写入结果里出现了输出路径")
        if not os.path.isfile(os.path.join(out_dir, written["name"])):
            comfy_poc.fail("确认后没有把成片写进授权目录")

        pack_path = os.path.join(root, "not-director.json")
        with open(pack_path, "w", encoding="utf-8") as handle:
            json.dump({"nodes": [], "links": []}, handle)
        pack_handle = store.grant_pack_file(pack_path)
        rejected = protocol.handle("video_host_150", {
            "jsonrpc": "2.0", "id": 8, "method": "tools/call",
            "params": {"name": "run_director_pack", "arguments": {"pack_handle": pack_handle}},
        }, confirm=True, grants_root=os.path.join(root, "grants"))
        rejected_text = json.dumps(rejected, ensure_ascii=False)
        if pack_path in rejected_text or out_dir in rejected_text or rejected.get("error", {}).get("data", {}).get("code") != "pack_not_director":
            comfy_poc.fail(f"非参考包或路径处理不对：{rejected}")

        record = caller.grant_record()
        record.pop("protocol", None)
        with open(os.path.join(caller.folder, ".granted.json"), "w", encoding="utf-8") as handle:
            json.dump(record, handle)
        if packs.authorized_protocol(caller)["calls"]:
            comfy_poc.fail("授权里没有协议名单时不该回读 tool.json")
        blocked_call = _call("list_referable_images", {})
        if blocked_call.get("error", {}).get("data", {}).get("code") != "protocol_not_granted":
            comfy_poc.fail(f"授权名单清空后仍可调用：{blocked_call}")
    finally:
        sandbox.DATA_DIR = saved_data
        if saved_packs is None:
            os.environ.pop("MAS_TOOLPACKS_DIR", None)
        else:
            os.environ["MAS_TOOLPACKS_DIR"] = saved_packs
        shutil.rmtree(root, ignore_errors=True)

    web_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "apps", "web"))
    if web_dir not in sys.path:
        sys.path.insert(0, web_dir)
    import image_run

    image_run._ensure_poc()
    import agent_tools

    seen = {}
    original_call = agent_tools.call_tool

    def _fake_call(name, _arguments):
        from services.tools.comfy_queue import current_kind

        seen["kind"] = current_kind()
        seen["name"] = name
        return {"ok": True, "tool": name}

    agent_tools.call_tool = _fake_call
    try:
        generated = image_run.generate("s_" + "12" * 16, {"prompt": "teapot", "aspect_ratio": "1:1", "backend": "local"}, lambda _event: None)
    finally:
        agent_tools.call_tool = original_call
    if seen.get("kind") != "image" or seen.get("name") != "generate_image" or not generated.get("ok"):
        comfy_poc.fail(f"出图没有进入共用队列：{seen} {generated}")
    print("host video seam ok")


def _check_library_route_without_write() -> None:
    """没有 write_files 时，已授权的面板库操作仍然走 library 路由，但不给数据目录。"""
    import io
    import shutil
    import tempfile

    from services.tools import packs

    root = tempfile.mkdtemp(prefix="mas-lib-route-")
    saved = os.environ.get("MAS_TOOLPACKS_DIR")
    try:
        os.environ["MAS_TOOLPACKS_DIR"] = os.path.join(root, "installed")
        folder = os.path.join(root, "src")
        os.makedirs(os.path.join(folder, "ui"))
        manifest = {
            "schema": packs.SCHEMA, "name": "scene_read", "version": "0.1.0", "description": "只读库路由夹具。",
            "mutating": False, "confirm": "never",
            "entry": {"kind": "module", "module": "tool.py"},
            "parameters": {"type": "object", "additionalProperties": False, "properties": {}},
            "permissions": {"ui": True, "network": False, "write_files": False, "read_local_content": False,
                            "send_local_to_model": False},
            "ui": {"title": "只读", "panel": {"script": "ui/panel.js", "title": "只读", "mount": "dialog"}},
            "library": {"panel_ops": ["protocol_request"], "host_ops": ["commit_version"]},
        }
        with open(os.path.join(folder, "tool.json"), "w", encoding="utf-8") as handle:
            json.dump(manifest, handle)
        with open(os.path.join(folder, "tool.py"), "w", encoding="utf-8") as handle:
            handle.write(
                "def library(payload, ctx):\n"
                "    import os\n"
                "    return {'op': (payload or {}).get('op'), 'data': os.environ.get('MAS_TOOLPACK_DATA')}\n"
            )
        with open(os.path.join(folder, "ui", "panel.js"), "w", encoding="utf-8") as handle:
            handle.write("MASPanels.define(function(){});\n")
        info = packs.inspect(folder)
        if info["problems"] or "write_files" in info["permissions"]:
            comfy_poc.fail(f"只读库夹具不该要求写文件：{info['problems']} {info.get('permissions')}")
        packs.install(folder, info["accept"])
        web_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "apps", "web"))
        if web_dir not in sys.path:
            sys.path.insert(0, web_dir)
        import server as web_server

        pack = web_server._library_pack("scene_read")
        if pack is None or "write_files" in pack.effective():
            comfy_poc.fail("没有 write_files 时库路由不该关掉")
        bare = dict(manifest)
        bare.pop("library")
        if web_server._library_pack("missing") is not None:
            comfy_poc.fail("不存在的工具不该有库路由")
        payload = json.dumps({"op": "protocol_request", "body": {"op": "list_referable_images"}}).encode("utf-8")

        class _Handler:
            def __init__(self):
                self.headers = {"Content-Type": "application/json", "Content-Length": str(len(payload))}
                self.rfile = io.BytesIO(payload)
                self.wfile = io.BytesIO()
                self.status = None

            def send_response(self, status):
                self.status = status

            def send_header(self, *_args):
                return None

            def end_headers(self):
                return None

        class _Tools:
            @staticmethod
            def effective(_name):
                return {}

        class _App:
            tools = _Tools()

        handler = _Handler()
        web_server._tool_library_route(handler, _App(), "POST", "scene_read")
        body = json.loads(handler.wfile.getvalue().decode("utf-8"))
        if handler.status != 200 or body.get("op") != "protocol_request" or body.get("data"):
            comfy_poc.fail(f"只读库操作不该 404，也不该拿到数据目录：{handler.status} {body}")
        host_payload = json.dumps({"op": "commit_version", "body": {}}).encode("utf-8")
        host_handler = _Handler()
        host_handler.headers = {"Content-Type": "application/json", "Content-Length": str(len(host_payload))}
        host_handler.rfile = io.BytesIO(host_payload)
        web_server._tool_library_route(host_handler, _App(), "POST", "scene_read")
        host_body = json.loads(host_handler.wfile.getvalue().decode("utf-8"))
        if host_handler.status != 400 or host_body.get("code") != "host_only":
            comfy_poc.fail(f"仅宿主操作不该因为没有 write_files 变成 404：{host_handler.status} {host_body}")
        del bare
    finally:
        if saved is None:
            os.environ.pop("MAS_TOOLPACKS_DIR", None)
        else:
            os.environ["MAS_TOOLPACKS_DIR"] = saved
        shutil.rmtree(root, ignore_errors=True)
    print("library route without write_files ok")


def _check_library_protocol_fulfillment() -> None:
    """library 交回的协议信封要由宿主执行，面板拿到的是 images / segments，不是信封。"""
    import hashlib
    import io
    import shutil
    import tempfile

    from services.tools import packs, protocol, sandbox

    root = tempfile.mkdtemp(prefix="mas-lib-proto-")
    saved_packs = os.environ.get("MAS_TOOLPACKS_DIR")
    saved_data = sandbox.DATA_DIR
    try:
        os.environ["MAS_TOOLPACKS_DIR"] = os.path.join(root, "installed")
        sandbox.DATA_DIR = os.path.join(root, "data")
        provider_src = os.path.join(root, "provider")
        caller_src = os.path.join(root, "caller")
        os.makedirs(os.path.join(provider_src, "ui"))
        os.makedirs(os.path.join(caller_src, "ui"))
        ops = list(protocol.PROVIDER_OPS)
        provider = {
            "schema": packs.SCHEMA, "name": "keyframe_manager", "version": "0.1.0", "description": "提供方夹具。",
            "mutating": False, "confirm": "never",
            "entry": {"kind": "module", "module": "tool.py"},
            "parameters": {"type": "object", "additionalProperties": False, "properties": {}},
            "permissions": {"ui": True, "network": False, "write_files": True, "read_local_content": False,
                            "send_local_to_model": False},
            "ui": {"title": "关键帧", "panel": {"script": "ui/panel.js", "title": "关键帧", "mount": "dialog"}},
            "protocol": {"role": "provider", "transport": "in_process", "network": False},
            "library": {"panel_ops": ["list_scenes"], "host_ops": ["commit_version"], "protocol_ops": ops},
        }
        caller = {
            "schema": packs.SCHEMA, "name": "sv_panel", "version": "0.1.0", "description": "调用方夹具。",
            "mutating": False, "confirm": "never",
            "entry": {"kind": "module", "module": "tool.py"},
            "parameters": {"type": "object", "additionalProperties": False, "properties": {}},
            "permissions": {"ui": True, "network": False, "write_files": False, "read_local_content": False,
                            "send_local_to_model": False},
            "ui": {"title": "场景视频", "panel": {"script": "ui/panel.js", "title": "场景视频", "mount": "dialog"}},
            "protocol": {"role": "consumer", "transport": "in_process", "network": False,
                         "provider": "keyframe_manager", "calls": ops},
            "library": {"panel_ops": ["protocol_request", "host_request", "resource_request"], "host_ops": []},
        }
        for folder, manifest in ((provider_src, provider), (caller_src, caller)):
            with open(os.path.join(folder, "tool.json"), "w", encoding="utf-8") as handle:
                json.dump(manifest, handle)
            with open(os.path.join(folder, "ui", "panel.js"), "w", encoding="utf-8") as handle:
                handle.write("MASPanels.define(function(){});\n")
        with open(os.path.join(provider_src, "tool.py"), "w", encoding="utf-8") as handle:
            handle.write("def library(payload, ctx):\n    return {'op': (payload or {}).get('op')}\n")
        with open(os.path.join(caller_src, "tool.py"), "w", encoding="utf-8") as handle:
            handle.write(
                "def library(payload, ctx):\n"
                "    import os\n"
                "    body = (payload or {}).get('body') or {}\n"
                "    op = (payload or {}).get('op')\n"
                "    saw = bool(os.environ.get('MAS_TOOLPACK_DATA'))\n"
                "    if op == 'protocol_request':\n"
                "        return {'saw_data': saw, 'local_resource': True, 'protocol': {\n"
                "            'transport': 'in_process', 'network': False, 'provider': 'keyframe_manager',\n"
                "            'op': body.get('op'), 'body': body.get('body') or {},\n"
                "            'confirm': True, 'audit': True, 'grant': 'grant_record_only'}}\n"
                "    if op == 'host_request':\n"
                "        return {'saw_data': saw, 'local_resource': True, 'host_request': {\n"
                "            'kind': body.get('kind'), 'transport': 'in_process', 'network': False,\n"
                "            'sandbox_receives_path': False}}\n"
                "    if op == 'resource_request':\n"
                "        return {'saw_data': saw, 'local_resource': True, 'resource': {\n"
                "            'transport': 'in_process', 'network': False, 'kind': body.get('kind'),\n"
                "            'op': body.get('op'), 'body': body.get('body') or {},\n"
                "            'confirm': False, 'audit': True, 'grant': 'grant_record_only',\n"
                "            'submit_prompt': body.get('op') in ('execute', 'execute_batch')}}\n"
                "    return {'op': op, 'saw_data': saw}\n"
            )
        for folder in (provider_src, caller_src):
            info = packs.inspect(folder)
            if info["problems"] or "network" in info["permissions"] or (
                    folder == caller_src and "write_files" in info["permissions"]):
                comfy_poc.fail(f"信封夹具不合格：{info['problems']} {info.get('permissions')}")
            packs.install(folder, info["accept"])
        png = b"\x89PNG\r\nPIXELDATA-150"
        digest = hashlib.sha256(png).hexdigest()
        version_id = "ver_" + "ab" * 16
        scene_id = "sc_" + "cd" * 16
        old_scene_id = "sc_" + "ef" * 16
        frame_id = "kf_" + "ef" * 16
        vs_id = "vs_" + "ab" * 16
        blank_id = "vs_" + "cd" * 16
        segment_body = "SEGMENT-BODY-150"
        old_section = "OLD-SECTION-TOKEN"
        heads_only = "\n\n".join(key + ":" for key in protocol.VIDEO_COPY_SECTIONS)
        library = {
            "schema": protocol.LIBRARY_SCHEMA, "revision": 1,
            "scene_ids": [scene_id, old_scene_id],
            "scenes": {
                scene_id: {
                    "id": scene_id, "title": "咖啡店", "keyframe_ids": [frame_id],
                    "video_segments": [
                        {"id": vs_id, "rating": "adult", "text": segment_body},
                        {"id": blank_id, "rating": "general", "text": heads_only},
                    ],
                },
                old_scene_id: {
                    "id": old_scene_id, "title": "旧场", "keyframe_ids": [],
                    "video_copy": {
                        "rating": "general", "subject_definitions": old_section,
                        "summary": "", "retention_analysis": "", "detailed_description": "",
                        "overall_soundscape": "", "non_diegetic_music": "",
                    },
                },
            },
            "keyframes": {
                frame_id: {
                    "id": frame_id, "scene_id": scene_id, "picture_name": "Picture 1",
                    "version_ids": [version_id], "active_version_id": version_id,
                },
            },
            "versions": {
                version_id: {
                    "id": version_id, "keyframe_id": frame_id, "status": "generated",
                    "prompt": "PROMPT-SECRET-NOT-VIDEO",
                    "image": {"blob": f"blobs/{digest}.png", "sha256": digest, "width": 768, "height": 768,
                              "artifact_id": "art_" + "11" * 16},
                },
            },
        }
        data_dir = sandbox.pack_data_dir("keyframe_manager")
        os.makedirs(os.path.join(data_dir, "blobs"), exist_ok=True)
        with open(os.path.join(data_dir, "blobs", digest + ".png"), "wb") as handle:
            handle.write(png)
        with open(os.path.join(data_dir, "library.json"), "w", encoding="utf-8") as handle:
            json.dump(library, handle)
        web_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "apps", "web"))
        if web_dir not in sys.path:
            sys.path.insert(0, web_dir)
        import server as web_server

        class _Tools:
            @staticmethod
            def effective(_name):
                return {}

        class _App:
            tools = _Tools()

        class _Handler:
            def __init__(self, payload: bytes):
                self.headers = {"Content-Type": "application/json", "Content-Length": str(len(payload))}
                self.rfile = io.BytesIO(payload)
                self.wfile = io.BytesIO()
                self.status = None

            def send_response(self, status):
                self.status = status

            def send_header(self, *_args):
                return None

            def end_headers(self):
                return None

        def post(document: dict):
            raw = json.dumps(document).encode("utf-8")
            handler = _Handler(raw)
            web_server._tool_library_route(handler, _App(), "POST", "sv_panel")
            text = handler.wfile.getvalue().decode("utf-8")
            return handler.status, json.loads(text), text

        status, images, raw = post({
            "op": "protocol_request",
            "body": {"op": "list_referable_images", "body": {}},
        })
        if status != 200 or not isinstance(images.get("images"), list) or "protocol" in images or "jsonrpc" in raw:
            comfy_poc.fail(f"刷新参考图没有拿到 images 数组：{status} {raw[:400]}")
        row = images["images"][0]
        if row.get("handle") != version_id or row.get("picture_name") != "Picture 1" or row.get("rating") != "general" \
                or "PIXELDATA-150" in raw or "host_resolution" in raw or "PROMPT-SECRET" in raw or "saw_data" in images:
            comfy_poc.fail(f"参考图结果泄漏了像素、路径或信封：{raw[:400]}")
        status, segments, raw = post({
            "op": "protocol_request",
            "body": {"op": "list_video_copy_scenes", "body": {}},
        })
        handles = [item.get("handle") for item in segments.get("segments") or []]
        if status != 200 or handles != [vs_id, old_scene_id] or segment_body in raw or old_section in raw \
                or "sections" in raw or "simple_prompt" in raw or blank_id in raw:
            comfy_poc.fail(f"刷新文案段没有按 video_segments 返回：{status} {raw[:500]}")
        labels = [item.get("label") for item in segments["segments"]]
        if any(set(item) != {"handle", "rating", "has_text", "label"} for item in segments["segments"]) \
                or labels != ["<咖啡店 01>", "<旧场 01>"]:
            comfy_poc.fail(f"文案段沙箱视图的展示标签不对：{segments}")
        saved_copy = json.load(open(os.path.join(data_dir, "library.json"), encoding="utf-8"))
        if saved_copy["scenes"][scene_id].get("video_segments") != library["scenes"][scene_id]["video_segments"]:
            comfy_poc.fail("展示标签写进了关键帧库")
        from services.tools import output_grant

        output_grant.clear_audit()
        status, denied, raw = post({
            "op": "protocol_request",
            "body": {"op": "get_scene_video_copy", "body": {"handle": vs_id}},
        })
        if status != 200 or denied.get("handle") != vs_id or denied.get("has_text") is not True \
                or "text" in denied or segment_body in raw:
            comfy_poc.fail(f"没有文案授权时不该返回正文：{status} {raw[:300]}")
        if not any(item.get("op") == "get_scene_video_copy" and item.get("ok") is True for item in output_grant.audit_log()) \
                or segment_body in json.dumps(output_grant.audit_log(), ensure_ascii=False):
            comfy_poc.fail(f"未授权取文案仍要审计，且不能记下正文：{output_grant.audit_log()}")
        status, got, raw = post({
            "op": "protocol_request",
            "confirmed": True,
            "body": {"op": "get_scene_video_copy", "body": {"handle": vs_id}},
        })
        if status != 200 or got.get("handle") != vs_id or got.get("has_text") is not True or "text" in got or segment_body in raw:
            comfy_poc.fail(f"确认不能代替文案资源授权：{status} {raw[:300]}")
        status, blocked_task, raw = post({
            "op": "protocol_request",
            "body": {"op": "create_video_task", "body": {
                "image_handles": [version_id], "segment_handle": vs_id, "fps": 24,
            }},
        })
        if blocked_task.get("code") != "protocol_not_granted":
            comfy_poc.fail(f"没有任务包授权也创建了任务：{status} {raw[:240]}")
        status, blocked_resource, raw = post({
            "op": "resource_request",
            "body": {"kind": "video_task_pack", "op": "create", "body": {
                "image_handles": [version_id], "segment_handle": vs_id, "fps": 24,
            }},
        })
        if blocked_resource.get("code") != "protocol_not_granted" or blocked_resource.get("task"):
            comfy_poc.fail(f"没有任务包授权也履行了 resource 信封：{status} {raw[:240]}")
        if protocol.host_segment_text("keyframe_manager", vs_id) != segment_body:
            comfy_poc.fail("宿主没有留下 video_segments 的整段文字")
        out_dir = os.path.join(root, "out")
        os.makedirs(out_dir)
        status, missing, raw = post({"op": "host_request", "body": {"kind": "pick_output_directory"}})
        if missing.get("code") != "confirm_required" or out_dir in raw:
            comfy_poc.fail(f"未确认的目录选择不该授权：{status} {raw[:240]}")
        status, granted, raw = post({
            "op": "host_request", "confirmed": True, "host_path": out_dir,
            "body": {"kind": "pick_output_directory"},
        })
        grant = granted.get("output_grant")
        if status != 200 or not isinstance(grant, str) or len(grant) != 35 or not grant.startswith("od_") \
                or granted.get("display_name") != "out" or out_dir in raw or "path" in granted or "host_path" in granted:
            comfy_poc.fail(f"输出授权不该带路径：{status} {raw[:240]}")
        pack_file = os.path.join(root, "pack.json")
        with open(pack_file, "w", encoding="utf-8") as handle:
            json.dump({"h3": {"class_type": "MiniMaxH3Director", "inputs": {}}}, handle)
        status, held, raw = post({
            "op": "host_request", "confirmed": True, "host_path": pack_file,
            "body": {"kind": "pick_comfy_api_graph"},
        })
        pack_grant = held.get("graph_grant")
        if status != 200 or not isinstance(pack_grant, str) or len(pack_grant) != 35 or not pack_grant.startswith("ag_") \
                or held.get("display_name") != "pack.json" or held.get("held") is not None or "pack" in held \
                or pack_file in raw or "nodes" in raw:
            comfy_poc.fail(f"包确认不该带回正文或路径：{status} {raw[:240]}")
        ref_file = os.path.join(root, "ref.json")
        with open(ref_file, "w", encoding="utf-8") as handle:
            json.dump({"dasiwa_minimax_h3_reference_pack": True, "schema_version": 1, "model_mode": "REF2VA"}, handle)
        status, rejected_pack, raw = post({
            "op": "host_request", "confirmed": True, "host_path": ref_file,
            "body": {"kind": "pick_comfy_api_graph"},
        })
        if rejected_pack.get("code") != "pack_not_director" or "参考包" not in (rejected_pack.get("message") or "") \
                or ref_file in raw or rejected_pack.get("graph_grant"):
            comfy_poc.fail(f"参考包不该被授权：{status} {raw[:240]}")
        from services.tools import host_choice

        host_choice.reset_for_tests()
        chosen_dir = os.path.join(root, "chosen-dir")
        os.makedirs(chosen_dir)

        def _open_choice(kind):
            return chosen_dir if kind == "pick_output_directory" else pack_file

        host_choice.set_opener(_open_choice)
        picked = host_choice.choose("pick_output_directory")
        if picked.get("display_name") != "chosen-dir" or "path" in picked or chosen_dir in json.dumps(picked):
            comfy_poc.fail(f"系统选择把路径交出去了：{picked}")
        status, via_choice, raw = post({
            "op": "host_request", "confirmed": True, "host_choice": picked["choice"],
            "body": {"kind": "pick_output_directory"},
        })
        if status != 200 or not str(via_choice.get("output_grant") or "").startswith("od_") \
                or via_choice.get("display_name") != "chosen-dir" or chosen_dir in raw:
            comfy_poc.fail(f"选择号没有换成目录授权：{status} {raw[:240]}")
        status, replayed, raw = post({
            "op": "host_request", "confirmed": True, "host_choice": picked["choice"],
            "body": {"kind": "pick_output_directory"},
        })
        if replayed.get("code") != "output_dir_not_granted" or chosen_dir in raw:
            comfy_poc.fail(f"用过的选择号不该再次授权：{status} {raw[:240]}")
        pending_pack = host_choice.choose("pick_comfy_api_graph")
        status, skipped, raw = post({
            "op": "host_request", "host_choice": pending_pack["choice"],
            "body": {"kind": "pick_comfy_api_graph"},
        })
        if skipped.get("code") != "confirm_required" or pack_file in raw or skipped.get("graph_grant"):
            comfy_poc.fail(f"未确认的包选择不该授权：{status} {raw[:240]}")
        static_dir = os.path.join(os.path.dirname(__file__), "..", "..", "apps", "web", "static")
        panels_js = open(os.path.join(static_dir, "panels.js"), encoding="utf-8").read()
        frame_js = open(os.path.join(static_dir, "panel_frame.js"), encoding="utf-8").read()
        if "window.prompt" in panels_js or "/api/host/choose" not in panels_js or "host_choice" not in panels_js \
                or "确认删除这个草稿任务" not in panels_js or "提交到本机 Comfy" not in panels_js \
                or 'if (name === "host_request") return chooseHostGrant' in panels_js \
                or "HOST_PICK_KINDS" not in panels_js \
                or 'type: "video_tasks"' not in panels_js or 'event: "video_task"' in panels_js \
                or "video-task-status" in panels_js \
                or 'data.type === "video_tasks"' not in frame_js or "mas-video-task-status" in frame_js:
            comfy_poc.fail("宿主页面仍在用路径输入框，或没有系统选择，或删除没有宿主确认")
        host_choice.reset_for_tests()
        pack_before = open(pack_file, "rb").read()
        library_path = os.path.join(data_dir, "library.json")
        caller_pack = packs.find("sv_panel")
        record = caller_pack.grant_record()
        stored = dict(record.get("protocol") or {})
        stored["calls"] = list(dict.fromkeys(list(stored.get("calls") or []) + [
            "set_scene_video_copy", "run_director_pack",
        ]))
        stored["resources"] = list(protocol.RESOURCE_KINDS)
        record["protocol"] = stored
        with open(os.path.join(caller_pack.folder, ".granted.json"), "w", encoding="utf-8") as handle:
            json.dump(record, handle)
        from services.tools import output_grant, video_tasks
        from services.tools.comfy_queue import shared_queue

        video_tasks.reset_for_tests()
        output_grant.clear_audit()
        status, image, raw = post({
            "op": "protocol_request",
            "body": {"op": "get_referable_image", "body": {"handle": version_id}},
        })
        preview = image.get("data_url") if isinstance(image, dict) else None
        if status != 200 or image.get("host_preview") is not True or image.get("preview") != "full" \
                or not isinstance(preview, str) or not preview.startswith("data:image/png;base64,") \
                or "host_resolution" in raw or "PROMPT-SECRET" in raw:
            comfy_poc.fail(f"已授权预览没有贴上 data_url：{status} {raw[:300]}")
        import base64 as _b64
        if _b64.b64decode(preview.split(",", 1)[1]) != png:
            comfy_poc.fail("授权预览的像素不是宿主读到的 PNG")
        if not any(item.get("op") == "get_referable_image" and item.get("ok") is True for item in output_grant.audit_log()):
            comfy_poc.fail(f"授权预览没有审计：{output_grant.audit_log()}")
        status, copied, raw = post({
            "op": "protocol_request",
            "body": {"op": "get_scene_video_copy", "body": {"handle": vs_id}},
        })
        if status != 200 or copied.get("text") != segment_body or copied.get("handle") != vs_id:
            comfy_poc.fail(f"已授权取文案没有正文：{status} {raw[:300]}")
        if segment_body in json.dumps(output_grant.audit_log(), ensure_ascii=False):
            comfy_poc.fail("审计里出现了文案正文")
        status, wrote, raw = post({
            "op": "protocol_request",
            "body": {"op": "set_scene_video_copy", "body": {
                "scene_id": scene_id,
                "segments": [
                    {"id": vs_id, "rating": "adult", "text": "NEW-BODY-150"},
                    {"rating": "general", "text": heads_only},
                    {"rating": "general", "text": ""},
                ],
            }},
        })
        written_rows = wrote.get("segments") if isinstance(wrote, dict) else None
        if status != 200 or "NEW-BODY-150" in raw or not isinstance(written_rows, list) or len(written_rows) != 1 \
                or written_rows[0].get("handle") != vs_id or written_rows[0].get("rating") != "adult":
            comfy_poc.fail(f"写回没有落到句柄视图：{status} {raw[:400]}")
        with open(library_path, encoding="utf-8") as handle:
            saved_library = json.load(handle)
        saved_scene = saved_library["scenes"][scene_id]
        if "video_copy" in saved_scene or saved_scene.get("video_segments") != [
            {"id": vs_id, "rating": "adult", "text": "NEW-BODY-150"},
        ]:
            comfy_poc.fail(f"关键帧库没有按 video_segments 写回：{saved_scene}")
        if not any(item.get("op") == "set_scene_video_copy" and item.get("ok") is True for item in output_grant.audit_log()):
            comfy_poc.fail("写回没有审计")
        stored["resources"] = [name for name in protocol.RESOURCE_KINDS if name != "scene_video_copy_write"]
        record["protocol"] = stored
        with open(os.path.join(caller_pack.folder, ".granted.json"), "w", encoding="utf-8") as handle:
            json.dump(record, handle)
        status, refused, raw = post({
            "op": "protocol_request",
            "body": {"op": "set_scene_video_copy", "body": {
                "scene_id": scene_id,
                "segments": [{"id": vs_id, "rating": "general", "text": "SHOULD-NOT-WRITE"}],
            }},
        })
        if refused.get("code") != "protocol_not_granted" or "SHOULD-NOT-WRITE" in open(library_path, encoding="utf-8").read():
            comfy_poc.fail(f"没有写回授权也改了文案：{status} {raw[:240]}")
        stored["resources"] = list(protocol.RESOURCE_KINDS)
        record["protocol"] = stored
        with open(os.path.join(caller_pack.folder, ".granted.json"), "w", encoding="utf-8") as handle:
            json.dump(record, handle)
        status, created, raw = post({
            "op": "protocol_request",
            "body": {"op": "create_video_task", "body": {
                "image_handles": [version_id], "segment_handle": vs_id, "fps": 24, "duration_sec": 4,
            }},
        })
        task_id = created.get("id") if isinstance(created, dict) else None
        if status != 200 or not isinstance(task_id, str) or len(task_id) != 35 or not task_id.startswith("vt_") \
                or created.get("fps") != 24 or created.get("status") != "draft" or created.get("image_handles") != [version_id]:
            comfy_poc.fail(f"任务包没有建在宿主：{status} {raw[:300]}")
        status, updated, raw = post({
            "op": "protocol_request",
            "body": {"op": "update_video_task", "body": {"id": task_id, "fps": 12}},
        })
        status_got, fetched_task, raw_got = post({
            "op": "protocol_request",
            "body": {"op": "get_video_task", "body": {"id": task_id}},
        })
        status_list, listed_tasks, raw_list = post({
            "op": "protocol_request",
            "body": {"op": "list_video_tasks", "body": {}},
        })
        ids = [item.get("id") for item in (listed_tasks.get("tasks") or [])]
        if updated.get("fps") != 12 or fetched_task.get("segment_handle") != vs_id or task_id not in ids:
            comfy_poc.fail(f"任务包读写不一致：{updated} {fetched_task} {listed_tasks}")
        status, resource_created, raw = post({
            "op": "resource_request",
            "body": {"kind": "video_task_pack", "op": "create", "body": {
                "image_handles": [version_id], "segment_handle": vs_id, "fps": 24,
            }},
        })
        resource_task = resource_created.get("task") if isinstance(resource_created, dict) else None
        resource_id = resource_task.get("id") if isinstance(resource_task, dict) else None
        if status != 200 or "resource" in resource_created or not isinstance(resource_id, str) \
                or not resource_id.startswith("vt_") or resource_task.get("status") != "draft" \
                or resource_task.get("output_grant") != via_choice.get("output_grant") \
                or resource_task.get("output_display_name") != "chosen-dir" \
                or resource_task.get("graph_grant") != pack_grant \
                or resource_task.get("graph_display_name") != "pack.json" \
                or "/" in (resource_task.get("output_display_name") or "") \
                or "/" in (resource_task.get("graph_display_name") or "") \
                or chosen_dir in raw or pack_file in raw:
            comfy_poc.fail(f"resource 信封没有把新建任务落库：{status} {raw[:300]}")
        prefs_text = open(os.path.join(sandbox.DATA_DIR, "scene_video_prefs.json"), encoding="utf-8").read()
        if chosen_dir in prefs_text or "output_display_name" not in prefs_text:
            comfy_poc.fail("偏好文件记下了路径，或没有显示名")
        opened_choices = []
        saved_choose = host_choice.choose

        def _refuse_choose(*_args, **_kwargs):
            opened_choices.append("choose")
            comfy_poc.fail("read_task_prefs 不该打开选择器")

        host_choice.choose = _refuse_choose
        try:
            status, pref_view, raw = post({
                "op": "host_request",
                "body": {"kind": "read_task_prefs"},
            })
        finally:
            host_choice.choose = saved_choose
        pref_keys = {"output_grant", "output_display_name", "graph_grant", "graph_display_name"}
        if status != 200 or set(pref_view) != pref_keys or opened_choices \
                or pref_view.get("output_grant") != via_choice.get("output_grant") \
                or pref_view.get("output_display_name") != "chosen-dir" \
                or pref_view.get("graph_grant") != pack_grant \
                or pref_view.get("graph_display_name") != "pack.json" \
                or chosen_dir in raw or pack_file in raw or "confirm_required" in raw \
                or "nodes" in raw or "/" in (pref_view.get("output_display_name") or "") \
                or "/" in (pref_view.get("graph_display_name") or ""):
            comfy_poc.fail(f"读偏好不该确认或带路径：{status} {raw[:300]}")
        if video_tasks.get("sv_panel", resource_id).get("image_handles") != [version_id]:
            comfy_poc.fail("新建任务没有写进宿主任务表")
        if not any(item.get("op") == "create" and item.get("ok") is True and item.get("kind") == "resource.call"
                   for item in output_grant.audit_log()):
            comfy_poc.fail(f"新建任务没有审计：{output_grant.audit_log()}")
        status, resource_read, raw = post({
            "op": "resource_request",
            "body": {"kind": "video_task_pack", "op": "read", "body": {"id": resource_id}},
        })
        status, resource_updated, raw_updated = post({
            "op": "resource_request",
            "body": {"kind": "video_task_pack", "op": "update", "body": {"id": resource_id, "fps": 15}},
        })
        status, resource_listed, raw_listed = post({
            "op": "resource_request",
            "body": {"kind": "video_task_pack", "op": "list", "body": {}},
        })
        listed_ids = [item.get("id") for item in (resource_listed.get("tasks") or [])]
        if resource_read.get("task", {}).get("id") != resource_id or resource_updated.get("task", {}).get("fps") != 15 \
                or resource_id not in listed_ids or "resource" in resource_listed:
            comfy_poc.fail(f"resource 读写列表不一致：{resource_read} {resource_updated} {resource_listed}")
        if resource_created.get("task", {}).get("display_name") != "<咖啡店 01> 24帧" \
                or resource_updated.get("task", {}).get("display_name") != "<咖啡店 01> 15帧" \
                or resource_id in (resource_created.get("task", {}).get("display_name") or "") \
                or vs_id in (resource_created.get("task", {}).get("display_name") or ""):
            comfy_poc.fail(f"任务展示名没有按段标签派生：{resource_created} {resource_updated}")
        status, named, raw = post({
            "op": "resource_request",
            "body": {"kind": "video_task_pack", "op": "update", "body": {"id": resource_id, "duration_sec": 5}},
        })
        if named.get("task", {}).get("display_name") != "<咖啡店 01> 5秒 15帧":
            comfy_poc.fail(f"时长更新后展示名没有跟上：{named}")
        stored_tasks = json.load(open(os.path.join(sandbox.DATA_DIR, "video_tasks.json"), encoding="utf-8"))
        if "display_name" in json.dumps(stored_tasks, ensure_ascii=False):
            comfy_poc.fail("展示名被写进了任务记录")
        status, unnamed, raw = post({
            "op": "resource_request",
            "body": {"kind": "video_task_pack", "op": "create", "body": {
                "image_handles": [version_id], "segment_handle": "vs_" + "ee" * 16, "fps": 24,
            }},
        })
        if unnamed.get("task", {}).get("display_name") != "文案 24帧":
            comfy_poc.fail(f"解析不到段标签时不该用句柄做标题：{unnamed}")
        import urllib.request

        opened = []
        saved_open = urllib.request.urlopen
        saved_run = shared_queue.run

        def _no_open(*_args, **_kwargs):
            opened.append("url")
            comfy_poc.fail("入队不该 POST /prompt")

        def _no_run(*_args, **_kwargs):
            opened.append("queue")
            comfy_poc.fail("字段未验证时不该占用队列")

        urllib.request.urlopen = _no_open
        shared_queue.run = _no_run
        from services.tools import director

        saved_fields = director.VERIFIED_INJECT_FIELDS
        director.VERIFIED_INJECT_FIELDS = ("duration", "frame_rate", "prompt")
        try:
            status, queued, raw = post({
                "op": "protocol_request",
                "body": {"op": "enqueue_video_task", "body": {"id": task_id}},
            })
            status_batch, batched, raw_batch = post({
                "op": "protocol_request",
                "body": {"op": "enqueue_video_task_batch", "body": {"ids": [task_id]}},
            })
            status, resource_queued, raw_resource = post({
                "op": "resource_request",
                "body": {"kind": "video_task_pack", "op": "enqueue", "body": {"id": resource_id}},
            })
            status, resource_batched, raw_resource_batch = post({
                "op": "resource_request",
                "body": {"kind": "video_task_pack", "op": "enqueue_batch", "body": {
                    "tasks": [{"id": resource_id}],
                }},
            })
        finally:
            director.VERIFIED_INJECT_FIELDS = saved_fields
            urllib.request.urlopen = saved_open
            shared_queue.run = saved_run
        if queued.get("tasks", [{}])[0].get("status") != "queued" or batched.get("tasks", [{}])[0].get("status") != "queued" \
                or resource_queued.get("task", {}).get("status") != "queued" \
                or resource_batched.get("tasks", [{}])[0].get("status") != "queued" or opened:
            comfy_poc.fail(f"入队不该提交 Comfy：{queued} {batched} {resource_queued} {resource_batched} {opened}")
        status, unconfirmed_execute, raw = post({
            "op": "resource_request",
            "body": {"kind": "video_task_pack", "op": "execute", "body": {"id": resource_id}},
        })
        if unconfirmed_execute.get("code") != "confirm_required" or opened:
            comfy_poc.fail(f"未确认的执行不该提交：{unconfirmed_execute}")
        task_path = os.path.join(sandbox.DATA_DIR, "video_tasks.json")
        stripped = json.load(open(task_path, encoding="utf-8"))
        for item in stripped["tasks"]:
            if item.get("id") == resource_id:
                item["output_grant"] = None
                item["status"] = "queued"
        with open(task_path, "w", encoding="utf-8") as handle:
            json.dump(stripped, handle)
        video_tasks.reset_for_tests()
        status, missing_output, raw = post({
            "op": "resource_request",
            "confirmed": True,
            "body": {"kind": "video_task_pack", "op": "execute", "body": {"id": resource_id}},
        })
        if missing_output.get("code") != "output_dir_not_granted" \
                or video_tasks.get("sv_panel", resource_id).get("status") != "failed":
            comfy_poc.fail(f"没有输出目录时不该提交，失败也不该退回草稿：{missing_output}")
        if open(pack_file, "rb").read() != pack_before or "NEW-BODY-150" not in open(library_path, encoding="utf-8").read():
            comfy_poc.fail("失败关闭时改了参考包或丢掉了已写回的文案")
        ref_grant = output_grant.grants().grant_pack_file(ref_file)
        stale_tasks = json.load(open(task_path, encoding="utf-8"))
        for item in stale_tasks["tasks"]:
            if item.get("id") == task_id:
                item["output_grant"] = grant
                item["pack_grant"] = ref_grant
                item.pop("graph_grant", None)
                item["status"] = "queued"
                item.pop("error_code", None)
        with open(task_path, "w", encoding="utf-8") as handle:
            json.dump(stale_tasks, handle)
        video_tasks.reset_for_tests()
        status, refused_pack, raw = post({
            "op": "protocol_request",
            "confirmed": True,
            "body": {"op": "execute_video_task", "body": {"id": task_id}},
        })
        if refused_pack.get("code") != "pack_not_director" or "参考包" not in (refused_pack.get("message") or "") \
                or video_tasks.get("sv_panel", task_id).get("status") != "failed":
            comfy_poc.fail(f"绑着旧参考包句柄的任务不该提交：{refused_pack}")
        api_path = os.path.join(root, "api.json")
        api_graph = {
            "h3": {
                "class_type": "MiniMaxH3Director",
                "inputs": {
                    "duration": 1, "frame_rate": 8, "prompt": "old", "width": 8, "height": 8,
                    "filename_prefix": "keep-prefix",
                    "builder_state": json.dumps({"duration": 1, "simple_prompt": "old", "keep_me": "stay"}),
                    "timeline_data": json.dumps({
                        "resolution": "auto", "resolved_prompt": "old",
                        "builder_state": {"duration": 1, "simple_prompt": "old", "other": 1},
                        "continuity": {"continuation_prompt": "old", "note": "keep"},
                        "items": [
                            {"id": "image-old-0", "value": "old.png", "duration": 2},
                            {"id": "video-old-0", "value": "clip.bin", "duration": 6},
                        ],
                    }),
                },
            },
            "seed": {"class_type": "DaSiWa_SeedControl", "inputs": {
                "seed_value": 3, "seed_control_state": json.dumps({"mode": "random", "last_seed": 3}),
            }},
            "save": {"class_type": "DaSiWa_EnhancedVideoCombine", "inputs": {"filename_prefix": "keep-prefix"}},
        }
        with open(api_path, "w", encoding="utf-8") as handle:
            json.dump(api_graph, handle)
        api_grant = output_grant.grants().grant_api_graph(api_path)
        status, bound, raw = post({
            "op": "resource_request",
            "body": {"kind": "video_task_pack", "op": "update", "body": {
                "id": resource_id, "output_grant": grant, "graph_grant": api_grant,
            }},
        })
        if not str(bound.get("task", {}).get("graph_grant") or "").startswith("ag_"):
            comfy_poc.fail(f"任务没有记下 API 图授权：{bound}")
        status, requeued, raw = post({
            "op": "resource_request",
            "body": {"kind": "video_task_pack", "op": "enqueue", "body": {"id": resource_id}},
        })
        if requeued.get("task", {}).get("status") != "queued":
            comfy_poc.fail(f"失败的任务应该能再次入队：{requeued}")
        held_off = protocol.fulfill_library_result("sv_panel", {
            "resource": {
                "kind": "video_task_pack", "op": "execute", "submit_prompt": False,
                "body": {"id": resource_id},
            },
        }, confirm=True)
        if held_off.get("queued") is True or video_tasks.get("sv_panel", resource_id).get("status") != "queued":
            comfy_poc.fail(f"没有 submit_prompt 不该提交：{held_off}")
        from services.tools import video_run

        recorded = {}

        class _FakeComfy:
            def upload_image(self, path):
                return "ref-a.png"

            def submit(self, prompt):
                recorded["prompt"] = prompt
                return "pid-test"

            def wait(self, prompt_id, timeout, on_event=None):
                if on_event:
                    on_event({"type": "progress", "percent": 40})
                recorded["during"] = video_tasks.get("sv_panel", resource_id)
                return {"outputs": {"9": {"videos": [{"filename": "made.webm", "type": "output"}]}}}

            def download(self, item, output_dir):
                dest = os.path.join(output_dir, item["filename"])
                with open(dest, "wb") as handle:
                    handle.write(b"video-bytes")
                return dest

        video_run.set_base_override("http://127.0.0.1:9")
        video_run.set_client_factory(lambda _base: _FakeComfy())
        saved_loader = protocol.load_referable_png
        protocol.load_referable_png = lambda _handle: (b"png", 600, 900)
        try:
            status, started, raw = post({
                "op": "resource_request",
                "confirmed": True,
                "body": {"kind": "video_task_pack", "op": "execute", "body": {"id": resource_id}},
            })
            if status != 200 or started.get("ok") is not True or started.get("queued") is not True \
                    or started.get("task", {}).get("status") != "queued":
                comfy_poc.fail(f"确认后没有提交已排队的任务：{status} {raw[:300]}")
            video_run.wait_background()
            post({
                "op": "resource_request",
                "body": {"kind": "video_task_pack", "op": "enqueue", "body": {"id": resource_id}},
            })
            status, ran_all, raw = post({
                "op": "resource_request",
                "confirmed": True,
                "body": {"kind": "video_task_pack", "op": "execute_batch", "body": {
                    "tasks": [{"id": "vt_" + "00" * 16}],
                }},
            })
            if status != 200 or ran_all.get("tasks", [{}])[0].get("id") != resource_id:
                comfy_poc.fail(f"批量执行应该提交全部排队任务：{status} {raw[:300]}")
            video_run.wait_background()
        finally:
            protocol.load_referable_png = saved_loader
            video_run.reset_for_tests()
        finished_name = "咖啡店 01 5秒 15帧.webm"
        finished_path = os.path.join(out_dir, finished_name)
        if not os.path.isfile(finished_path) or open(finished_path, "rb").read() != b"video-bytes":
            comfy_poc.fail(f"成品没有按展示名落到授权目录：{os.listdir(out_dir)}")
        submitted = recorded.get("prompt") or {}
        if submitted.get("save", {}).get("inputs", {}).get("filename_prefix") != "keep-prefix" \
                or submitted.get("h3", {}).get("inputs", {}).get("filename_prefix") != "keep-prefix":
            comfy_poc.fail("入队改了 filename_prefix")
        if video_tasks.get("sv_panel", resource_id).get("status") != "done" \
                or video_tasks.get("sv_panel", resource_id).get("status") == "draft":
            comfy_poc.fail("跑完后任务状态不对")
        during = recorded.get("during") or {}
        if during.get("status") != "running" or during.get("progress_percent") != 40:
            comfy_poc.fail(f"生成中没有写下进度：{during}")
        if video_tasks.get("sv_panel", resource_id).get("progress_percent") not in (None,):
            comfy_poc.fail("完成后不该再带进度")
        # 同名再写一次，应留下旧文件，并写成带序号的新文件。
        with open(finished_path, "wb") as handle:
            handle.write(b"old")
        from services.tools.video_run import _copy_product

        class _Again:
            def download(self, item, output_dir):
                dest = os.path.join(output_dir, item["filename"])
                with open(dest, "wb") as handle:
                    handle.write(b"new")
                return dest

        before_names = set(os.listdir(out_dir))
        _copy_product(_Again(), {"filename": "made.webm"}, out_dir, "<咖啡店 01> 5秒 15帧")
        after_names = set(os.listdir(out_dir))
        fresh = [name for name in after_names - before_names if name.endswith(".webm")]
        if open(finished_path, "rb").read() != b"old" or len(fresh) != 1 \
                or open(os.path.join(out_dir, fresh[0]), "rb").read() != b"new" \
                or "_0" not in fresh[0]:
            comfy_poc.fail(f"同名成品被覆盖了，或没有写成带序号的新文件：{sorted(after_names)}")
        queued_tasks = json.load(open(os.path.join(sandbox.DATA_DIR, "video_tasks.json"), encoding="utf-8"))
        for item in queued_tasks["tasks"]:
            if item.get("id") == resource_id:
                item["status"] = "draft"
        with open(os.path.join(sandbox.DATA_DIR, "video_tasks.json"), "w", encoding="utf-8") as handle:
            json.dump(queued_tasks, handle)
        video_tasks.reset_for_tests()
        output_grant.clear_audit()
        status, unconfirmed_delete, raw = post({
            "op": "resource_request",
            "body": {"kind": "video_task_pack", "op": "delete", "body": {"id": resource_id}},
        })
        if unconfirmed_delete.get("code") != "confirm_required" or video_tasks.get("sv_panel", resource_id).get("id") != resource_id:
            comfy_poc.fail(f"未确认不该删除任务：{status} {raw[:240]}")
        if not any(item.get("op") == "delete" and item.get("ok") is False and item.get("error_code") == "confirm_required"
                   for item in output_grant.audit_log()):
            comfy_poc.fail(f"未确认的删除没有审计：{output_grant.audit_log()}")
        task_path = os.path.join(sandbox.DATA_DIR, "video_tasks.json")
        queued_tasks = json.load(open(task_path, encoding="utf-8"))
        for item in queued_tasks["tasks"]:
            if item.get("id") == resource_id:
                item["status"] = "queued"
        with open(task_path, "w", encoding="utf-8") as handle:
            json.dump(queued_tasks, handle)
        video_tasks.reset_for_tests()
        status, queued_delete, raw = post({
            "op": "resource_request",
            "confirmed": True,
            "body": {"kind": "video_task_pack", "op": "delete", "body": {"id": resource_id, "status": "queued"}},
        })
        if queued_delete.get("deleted") is not True or os.path.isfile(finished_path) is not True:
            comfy_poc.fail(f"排队中的记录应该能删，成品文件要留下：{queued_delete}")
        restored = json.load(open(task_path, encoding="utf-8"))
        restored["tasks"].append({
            "id": resource_id, "owner": "sv_panel", "status": "queued",
            "image_handles": [version_id], "segment_handle": vs_id, "fps": 15,
        })
        with open(task_path, "w", encoding="utf-8") as handle:
            json.dump(restored, handle)
        video_tasks.reset_for_tests()
        video_tasks.mark_status("sv_panel", resource_id, "running", progress=0)
        status, blocked_delete, raw = post({
            "op": "resource_request",
            "confirmed": True,
            "body": {"kind": "video_task_pack", "op": "delete", "body": {"id": resource_id}},
        })
        if blocked_delete.get("code") != "request_invalid" or "正在生成" not in (blocked_delete.get("message") or "") \
                or "已取消" in (blocked_delete.get("message") or "") \
                or video_tasks.get("sv_panel", resource_id).get("status") != "running":
            comfy_poc.fail(f"正在生成的任务不该被删掉：{blocked_delete}")
        queued_tasks = json.load(open(task_path, encoding="utf-8"))
        for item in queued_tasks["tasks"]:
            if item.get("id") == resource_id:
                item["status"] = "done"
        with open(task_path, "w", encoding="utf-8") as handle:
            json.dump(queued_tasks, handle)
        video_tasks.reset_for_tests()
        status, missing_task, raw = post({
            "op": "resource_request",
            "confirmed": True,
            "body": {"kind": "video_task_pack", "op": "delete", "body": {"id": "vt_" + "ab" * 16}},
        })
        if missing_task.get("code") != "handle_invalid" or missing_task.get("message") != "没有这个任务。":
            comfy_poc.fail(f"缺少任务的错误不对：{missing_task}")
        try:
            video_tasks.delete("other_tool", resource_id)
        except Exception as exc:
            if getattr(exc, "code", None) != "handle_invalid":
                comfy_poc.fail(f"别的工具不该删掉这个任务：{exc}")
        else:
            comfy_poc.fail("别的工具删掉了任务")
        status, removed, raw = post({
            "op": "resource_request",
            "confirmed": True,
            "body": {"kind": "video_task_pack", "op": "delete", "body": {"id": resource_id}},
        })
        if status != 200 or removed.get("deleted") is not True or removed.get("id") != resource_id \
                or not os.path.isfile(finished_path):
            comfy_poc.fail(f"确认后没有删除已完成的记录，或成品文件被删了：{status} {raw[:240]}")
        try:
            video_tasks.get("sv_panel", resource_id)
        except Exception as exc:
            if getattr(exc, "code", None) != "handle_invalid":
                comfy_poc.fail(f"删除后仍能读到任务：{exc}")
        else:
            comfy_poc.fail("删除后任务还在")
        if not any(item.get("op") == "delete" and item.get("ok") is True for item in output_grant.audit_log()):
            comfy_poc.fail("删除成功没有审计")
        try:
            video_tasks.get("other_tool", task_id)
        except Exception as exc:
            if getattr(exc, "code", None) != "handle_invalid":
                comfy_poc.fail(f"别的工具不该读到这个任务：{exc}")
        else:
            comfy_poc.fail("别的工具读到了任务包")
        output_grant.clear_audit()
        status, unconfirmed_run, raw = post({
            "op": "protocol_request",
            "body": {"op": "run_director_pack", "body": {"pack_handle": "pk_" + "ab" * 16}},
        })
        if unconfirmed_run.get("code") != "confirm_required":
            comfy_poc.fail(f"跑包仍要确认：{status} {raw[:240]}")
        if not any(item.get("op") == "run_director_pack" and item.get("ok") is False for item in output_grant.audit_log()):
            comfy_poc.fail("未确认的跑包没有审计")
        caller_pack = packs.find("sv_panel")
        if caller_pack is None or "write_files" in caller_pack.effective() or "network" in caller_pack.effective():
            comfy_poc.fail("执行信封后不该打开写文件或联网")
    finally:
        from services.tools import host_choice

        host_choice.reset_for_tests()
        from services.tools import video_run

        video_run.reset_for_tests()
        sandbox.DATA_DIR = saved_data
        if saved_packs is None:
            os.environ.pop("MAS_TOOLPACKS_DIR", None)
        else:
            os.environ["MAS_TOOLPACKS_DIR"] = saved_packs
        shutil.rmtree(root, ignore_errors=True)
    print("library protocol fulfillment ok")


def _check_issue_184() -> None:
    """列表缩略图只贴给已授权面板；沙箱视图不变；库缓存随文件失效；结果不带路径和像素。"""
    import base64
    import hashlib
    import io
    import shutil
    import struct
    import tempfile
    import zlib

    from services.tools import packs, protocol, sandbox

    def tiny_png(width: int, height: int, seed: int = 0) -> bytes:
        def chunk(tag: bytes, data: bytes) -> bytes:
            return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

        rows = bytearray()
        for y in range(height):
            rows.append(0)
            for x in range(width):
                rows.extend(((x + seed) & 255, (y * 3 + seed) & 255, (x + y + seed) & 255))
        ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
        return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(bytes(rows))) + chunk(b"IEND", b"")

    root = tempfile.mkdtemp(prefix="mas-issue-184-")
    saved_packs = os.environ.get("MAS_TOOLPACKS_DIR")
    saved_data = sandbox.DATA_DIR
    try:
        os.environ["MAS_TOOLPACKS_DIR"] = os.path.join(root, "installed")
        sandbox.DATA_DIR = os.path.join(root, "data")
        protocol.clear_pixels()
        provider_src = os.path.join(root, "provider")
        caller_src = os.path.join(root, "caller")
        bare_src = os.path.join(root, "bare")
        os.makedirs(os.path.join(provider_src, "ui"))
        os.makedirs(os.path.join(caller_src, "ui"))
        os.makedirs(os.path.join(bare_src, "ui"))
        ops = list(protocol.PROVIDER_OPS)
        provider = {
            "schema": packs.SCHEMA, "name": "keyframe_manager", "version": "0.1.0", "description": "提供方夹具。",
            "mutating": False, "confirm": "never",
            "entry": {"kind": "module", "module": "tool.py"},
            "parameters": {"type": "object", "additionalProperties": False, "properties": {}},
            "permissions": {"ui": True, "network": False, "write_files": True, "read_local_content": False,
                            "send_local_to_model": False},
            "ui": {"title": "关键帧", "panel": {"script": "ui/panel.js", "title": "关键帧", "mount": "dialog"}},
            "protocol": {"role": "provider", "transport": "in_process", "network": False},
            "library": {"panel_ops": ["list_scenes"], "host_ops": ["commit_version"], "protocol_ops": ops},
        }
        caller = {
            "schema": packs.SCHEMA, "name": "sv_panel", "version": "0.1.0", "description": "调用方夹具。",
            "mutating": False, "confirm": "never",
            "entry": {"kind": "module", "module": "tool.py"},
            "parameters": {"type": "object", "additionalProperties": False, "properties": {}},
            "permissions": {"ui": True, "network": False, "write_files": False, "read_local_content": False,
                            "send_local_to_model": False},
            "ui": {"title": "场景视频", "panel": {"script": "ui/panel.js", "title": "场景视频", "mount": "dialog"}},
            "protocol": {"role": "consumer", "transport": "in_process", "network": False,
                         "provider": "keyframe_manager", "calls": ops,
                         "resources": ["referable_image_preview", "scene_video_copy_text"]},
            "library": {"panel_ops": ["protocol_request"], "host_ops": []},
        }
        bare = dict(caller)
        bare["name"] = "sv_bare"
        bare["protocol"] = {"role": "consumer", "transport": "in_process", "network": False,
                            "provider": "keyframe_manager", "calls": ops}
        for folder, manifest in ((provider_src, provider), (caller_src, caller), (bare_src, bare)):
            with open(os.path.join(folder, "tool.json"), "w", encoding="utf-8") as handle:
                json.dump(manifest, handle)
            with open(os.path.join(folder, "ui", "panel.js"), "w", encoding="utf-8") as handle:
                handle.write("MASPanels.define(function(){});\n")
        with open(os.path.join(provider_src, "tool.py"), "w", encoding="utf-8") as handle:
            handle.write("def library(payload, ctx):\n    return {'op': (payload or {}).get('op')}\n")
        leak_probe = (
            "SEEN = []\n"
            "def library(payload, ctx):\n"
            "    body = (payload or {}).get('body') or {}\n"
            "    op = (payload or {}).get('op')\n"
            "    dumped = __import__('json').dumps(payload, ensure_ascii=False)\n"
            "    SEEN.append(dumped)\n"
            "    if 'data:image' in dumped or 'PIXELDATA' in dumped or 'library.json' in dumped:\n"
            "        return {'error': {'code': 'request_invalid', 'message': 'sandbox saw pixels'}}\n"
            "    if op == 'protocol_request':\n"
            "        return {'protocol': {'op': body.get('op'), 'body': body.get('body') or {}} }\n"
            "    return {'op': op}\n"
        )
        with open(os.path.join(caller_src, "tool.py"), "w", encoding="utf-8") as handle:
            handle.write(leak_probe)
        with open(os.path.join(bare_src, "tool.py"), "w", encoding="utf-8") as handle:
            handle.write(leak_probe)
        for folder in (provider_src, caller_src, bare_src):
            info = packs.inspect(folder)
            if info["problems"]:
                comfy_poc.fail(f"issue 184 夹具不合格：{info['problems']}")
            packs.install(folder, info["accept"])
        caller_pack = packs.find("sv_panel")
        record = caller_pack.grant_record()
        stored = dict(record.get("protocol") or {})
        stored["resources"] = ["referable_image_preview", "scene_video_copy_text"]
        record["protocol"] = stored
        with open(os.path.join(caller_pack.folder, ".granted.json"), "w", encoding="utf-8") as handle:
            json.dump(record, handle)

        png = tiny_png(200, 120, 3)
        digest = hashlib.sha256(png).hexdigest()
        web_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "apps", "web"))
        if web_dir not in sys.path:
            sys.path.insert(0, web_dir)
        import png_thumb
        import server as web_server

        made = png_thumb.thumbnail_png(png)
        if made is None:
            comfy_poc.fail("夹具全图应收成缩略图")
        thumb, tw, th = made
        tdigest = hashlib.sha256(thumb).hexdigest()
        version_id = "ver_" + "ab" * 16
        missing_id = "ver_" + "cd" * 16
        scene_id = "sc_" + "ef" * 16
        frame_id = "kf_" + "11" * 16
        missing_frame = "kf_" + "22" * 16
        vs_id = "vs_" + "33" * 16
        copy_text = "COPY-SECRET-184"
        data_dir = sandbox.pack_data_dir("keyframe_manager")
        os.makedirs(os.path.join(data_dir, "blobs"), exist_ok=True)
        with open(os.path.join(data_dir, "blobs", digest + ".png"), "wb") as handle:
            handle.write(png)
        with open(os.path.join(data_dir, "blobs", tdigest + ".png"), "wb") as handle:
            handle.write(thumb)
        library = {
            "schema": protocol.LIBRARY_SCHEMA, "revision": 1, "scene_ids": [scene_id],
            "scenes": {scene_id: {
                "id": scene_id, "title": "咖啡店", "keyframe_ids": [frame_id, missing_frame],
                "video_segments": [{"id": vs_id, "rating": "general", "text": copy_text}],
            }},
            "keyframes": {
                frame_id: {"id": frame_id, "scene_id": scene_id, "picture_name": "门口",
                           "version_ids": [version_id], "active_version_id": version_id},
                missing_frame: {"id": missing_frame, "scene_id": scene_id, "picture_name": "窗边",
                                "version_ids": [missing_id], "active_version_id": missing_id},
            },
            "versions": {
                version_id: {
                    "id": version_id, "keyframe_id": frame_id, "status": "generated",
                    "prompt": "PROMPT-SECRET-184",
                    "image": {
                        "blob": f"blobs/{digest}.png", "sha256": digest, "width": 200, "height": 120,
                        "thumb": {"blob": f"blobs/{tdigest}.png", "sha256": tdigest, "width": tw, "height": th},
                    },
                },
                missing_id: {
                    "id": missing_id, "keyframe_id": missing_frame, "status": "generated",
                    "image": {"blob": f"blobs/{digest}.png", "sha256": digest, "width": 200, "height": 120},
                },
            },
        }
        library_path = os.path.join(data_dir, "library.json")
        with open(library_path, "w", encoding="utf-8") as handle:
            json.dump(library, handle)

        class _Tools:
            @staticmethod
            def effective(_name):
                return {}

        class _App:
            tools = _Tools()

        class _Handler:
            def __init__(self, payload: bytes):
                self.headers = {"Content-Type": "application/json", "Content-Length": str(len(payload))}
                self.rfile = io.BytesIO(payload)
                self.wfile = io.BytesIO()
                self.status = None

            def send_response(self, status):
                self.status = status

            def send_header(self, *_args):
                return None

            def end_headers(self):
                return None

        def post(name: str, document: dict):
            raw = json.dumps(document).encode("utf-8")
            handler = _Handler(raw)
            web_server._tool_library_route(handler, _App(), "POST", name)
            text = handler.wfile.getvalue().decode("utf-8")
            return handler.status, json.loads(text), text

        status, listed, raw = post("sv_panel", {"op": "protocol_request", "body": {"op": "list_referable_images", "body": {}}})
        rows = listed.get("images") if isinstance(listed, dict) else None
        if status != 200 or not isinstance(rows, list) or len(rows) != 2:
            comfy_poc.fail(f"已授权列表没有两行：{status} {raw[:300]}")
        first = rows[0]
        second = rows[1]
        preview = first.get("data_url") if isinstance(first, dict) else None
        if first.get("preview") != "thumb" or first.get("host_preview") is not True \
                or not isinstance(preview, str) or not preview.startswith("data:image/png;base64,"):
            comfy_poc.fail(f"已授权列表没有贴缩略图：{first}")
        decoded = base64.b64decode(preview.split(",", 1)[1])
        if decoded != thumb or len(decoded) > png_thumb.THUMB_MAX_BYTES:
            comfy_poc.fail("列表缩略图不是库里的小图，或超过 32 KiB")
        if second.get("preview") != "thumb" or not isinstance(second.get("data_url"), str):
            comfy_poc.fail(f"缺小图时应由宿主现做缩略图：{second}")
        generated = base64.b64decode(second["data_url"].split(",", 1)[1])
        if generated != thumb or len(generated) > png_thumb.THUMB_MAX_BYTES:
            comfy_poc.fail("现做的缩略图和库侧小图不一致")
        if "blobs/" in raw or digest in raw or tdigest in raw or "PROMPT-SECRET-184" in raw \
                or copy_text in raw or data_dir in raw or library_path in raw or "host_resolution" in raw:
            comfy_poc.fail(f"列表预览泄漏了路径、blob 或文案：{raw[:400]}")
        timing = protocol.last_timing()
        dumped_timing = json.dumps(timing, ensure_ascii=False)
        if not timing or "sandbox_ms" not in timing or "library_load_ms" not in timing \
                or "blob_read_ms" not in timing or "base64_ms" not in timing or "response_bytes" not in timing \
                or "library_loads" not in timing or "thumb_cache_hits" not in timing:
            comfy_poc.fail(f"列表调用没有分段耗时：{timing}")
        if copy_text in dumped_timing or data_dir in dumped_timing or "data:image" in dumped_timing \
                or digest in dumped_timing:
            comfy_poc.fail(f"耗时记录带了路径、像素或文案：{timing}")
        sandbox_view = protocol.handle("sv_panel", {
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "list_referable_images", "arguments": {}},
        })
        sandbox_text = json.dumps(sandbox_view, ensure_ascii=False)
        sandbox_rows = json.loads(sandbox_view["result"]["content"][0]["text"])["images"]
        if any("data_url" in row or "preview" in row or "host_preview" in row for row in sandbox_rows) \
                or "data:image" in sandbox_text or digest in sandbox_text or copy_text in sandbox_text:
            comfy_poc.fail(f"沙箱列表看到了预览或路径：{sandbox_text[:400]}")
        status, denied, raw = post("sv_bare", {"op": "protocol_request", "body": {"op": "list_referable_images", "body": {}}})
        denied_rows = denied.get("images") if isinstance(denied, dict) else None
        if status != 200 or not isinstance(denied_rows, list) \
                or any(row.get("data_url") or row.get("preview") or row.get("host_preview") for row in denied_rows) \
                or "data:image" in raw:
            comfy_poc.fail(f"没有预览授权的列表不该贴缩略图：{status} {raw[:300]}")
        status, image, raw = post("sv_panel", {
            "op": "protocol_request", "body": {"op": "get_referable_image", "body": {"handle": version_id}},
        })
        full = image.get("data_url") if isinstance(image, dict) else None
        if status != 200 or image.get("preview") != "full" or image.get("host_preview") is not True \
                or not isinstance(full, str) or base64.b64decode(full.split(",", 1)[1]) != png:
            comfy_poc.fail(f"取全图预览应保持原样：{status} {raw[:240]}")
        protocol.clear_pixels()
        loaded = protocol._load_library(packs.find("keyframe_manager"))
        if loaded[1].get("revision") != 1:
            comfy_poc.fail("第一次读库 revision 不对")
        cached = protocol._load_library(packs.find("keyframe_manager"))
        if cached[1] is not loaded[1]:
            comfy_poc.fail("库文件没变时应命中解析缓存")
        library["revision"] = 2
        library["keyframes"][frame_id]["picture_name"] = "后门"
        library["scenes"][scene_id]["title"] = "咖啡店改名"
        with open(library_path, "w", encoding="utf-8") as handle:
            json.dump(library, handle)
        status, renamed, raw = post("sv_panel", {"op": "protocol_request", "body": {"op": "list_referable_images", "body": {}}})
        names = [row.get("picture_name") for row in (renamed.get("images") or [])]
        if status != 200 or "后门" not in names or "门口" in names:
            comfy_poc.fail(f"库改过之后列表仍是旧缓存：{names}")
        new_png = tiny_png(200, 120, 9)
        new_digest = hashlib.sha256(new_png).hexdigest()
        with open(os.path.join(data_dir, "blobs", new_digest + ".png"), "wb") as handle:
            handle.write(new_png)
        library["revision"] = 3
        library["versions"][version_id]["image"] = {
            "blob": f"blobs/{new_digest}.png", "sha256": new_digest, "width": 200, "height": 120,
        }
        with open(library_path, "w", encoding="utf-8") as handle:
            json.dump(library, handle)
        status, swapped, raw = post("sv_panel", {
            "op": "protocol_request", "body": {"op": "get_referable_image", "body": {"handle": version_id}},
        })
        swapped_url = swapped.get("data_url") if isinstance(swapped, dict) else None
        if status != 200 or not isinstance(swapped_url, str) \
                or base64.b64decode(swapped_url.split(",", 1)[1]) != new_png:
            comfy_poc.fail("同一句柄换图之后仍返回旧像素")
        if protocol.host_pixels("keyframe_manager", version_id) != new_png:
            comfy_poc.fail("宿主像素缓存没有换成新图")
        status, copied, raw = post("sv_panel", {
            "op": "protocol_request", "body": {"op": "get_scene_video_copy", "body": {"handle": vs_id}},
        })
        if status != 200 or copied.get("text") != copy_text:
            comfy_poc.fail(f"已授权文案没有正文：{status} {raw[:200]}")
        sandbox_copy = protocol.handle("sv_panel", {
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "get_scene_video_copy", "arguments": {"handle": vs_id}},
        })
        if copy_text in json.dumps(sandbox_copy, ensure_ascii=False):
            comfy_poc.fail("文案正文进了沙箱结果")
    finally:
        protocol.clear_pixels()
        sandbox.DATA_DIR = saved_data
        if saved_packs is None:
            os.environ.pop("MAS_TOOLPACKS_DIR", None)
        else:
            os.environ["MAS_TOOLPACKS_DIR"] = saved_packs
        shutil.rmtree(root, ignore_errors=True)
    print("issue 184 host preview ok")


def _check_issue_192() -> None:
    """本地参考图：系统多选、确认导入、ri_ 句柄、列表恢复和任务引用。"""
    import hashlib
    import io
    import shutil
    import struct
    import tempfile
    import zlib

    from services.tools import host_choice, local_refs, output_grant, packs, protocol, sandbox, video_tasks

    def tiny_png(width: int, height: int, seed: int = 0) -> bytes:
        def chunk(tag: bytes, data: bytes) -> bytes:
            return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

        rows = bytearray()
        for y in range(height):
            rows.append(0)
            for x in range(width):
                rows.extend(((x + seed) & 255, (y * 3 + seed) & 255, (x + y + seed) & 255))
        ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
        return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(bytes(rows))) + chunk(b"IEND", b"")

    def write_bytes(path: str, raw: bytes) -> None:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as handle:
            handle.write(raw)

    root = tempfile.mkdtemp(prefix="mas-issue-192-")
    saved_packs = os.environ.get("MAS_TOOLPACKS_DIR")
    saved_data = sandbox.DATA_DIR
    try:
        os.environ["MAS_TOOLPACKS_DIR"] = os.path.join(root, "installed")
        sandbox.DATA_DIR = os.path.join(root, "data")
        protocol.clear_pixels()
        local_refs.reset_for_tests()
        host_choice.reset_for_tests()
        video_tasks.reset_for_tests()
        output_grant.clear_audit()
        provider_src = os.path.join(root, "provider")
        caller_src = os.path.join(root, "caller")
        os.makedirs(os.path.join(provider_src, "ui"))
        os.makedirs(os.path.join(caller_src, "ui"))
        ops = list(protocol.PROVIDER_OPS)
        provider = {
            "schema": packs.SCHEMA, "name": "keyframe_manager", "version": "0.1.0", "description": "提供方夹具。",
            "mutating": False, "confirm": "never",
            "entry": {"kind": "module", "module": "tool.py"},
            "parameters": {"type": "object", "additionalProperties": False, "properties": {}},
            "permissions": {"ui": True, "network": False, "write_files": True, "read_local_content": False,
                            "send_local_to_model": False},
            "ui": {"title": "关键帧", "panel": {"script": "ui/panel.js", "title": "关键帧", "mount": "dialog"}},
            "protocol": {"role": "provider", "transport": "in_process", "network": False},
            "library": {"panel_ops": ["list_scenes"], "host_ops": ["commit_version"], "protocol_ops": ops},
        }
        caller = {
            "schema": packs.SCHEMA, "name": "sv_panel", "version": "0.1.0", "description": "调用方夹具。",
            "mutating": False, "confirm": "never",
            "entry": {"kind": "module", "module": "tool.py"},
            "parameters": {"type": "object", "additionalProperties": False, "properties": {}},
            "permissions": {"ui": True, "network": False, "write_files": False, "read_local_content": False,
                            "send_local_to_model": False},
            "ui": {"title": "场景视频", "panel": {"script": "ui/panel.js", "title": "场景视频", "mount": "dialog"}},
            "protocol": {"role": "consumer", "transport": "in_process", "network": False,
                         "provider": "keyframe_manager", "calls": ops,
                         "resources": ["referable_image_preview", "video_task_pack"]},
            "library": {"panel_ops": ["protocol_request", "host_request", "resource_request"], "host_ops": []},
        }
        for folder, manifest in ((provider_src, provider), (caller_src, caller)):
            with open(os.path.join(folder, "tool.json"), "w", encoding="utf-8") as handle:
                json.dump(manifest, handle)
            with open(os.path.join(folder, "ui", "panel.js"), "w", encoding="utf-8") as handle:
                handle.write("MASPanels.define(function(){});\n")
        with open(os.path.join(provider_src, "tool.py"), "w", encoding="utf-8") as handle:
            handle.write("def library(payload, ctx):\n    return {'op': (payload or {}).get('op')}\n")
        with open(os.path.join(caller_src, "tool.py"), "w", encoding="utf-8") as handle:
            handle.write(
                "def library(payload, ctx):\n"
                "    body = (payload or {}).get('body') or {}\n"
                "    op = (payload or {}).get('op')\n"
                "    if op == 'protocol_request':\n"
                "        return {'protocol': {'transport': 'in_process', 'network': False,\n"
                "            'provider': 'keyframe_manager', 'op': body.get('op'),\n"
                "            'body': body.get('body') or {}, 'confirm': True, 'audit': True,\n"
                "            'grant': 'grant_record_only'}}\n"
                "    if op == 'host_request':\n"
                "        return {'host_request': {'kind': body.get('kind'), 'transport': 'in_process',\n"
                "            'network': False, 'sandbox_receives_path': False}}\n"
                "    if op == 'resource_request':\n"
                "        return {'resource': {'transport': 'in_process', 'network': False,\n"
                "            'kind': body.get('kind'), 'op': body.get('op'), 'body': body.get('body') or {},\n"
                "            'confirm': False, 'audit': True, 'grant': 'grant_record_only'}}\n"
                "    return {'op': op}\n"
            )
        for folder in (provider_src, caller_src):
            info = packs.inspect(folder)
            if info["problems"]:
                comfy_poc.fail(f"本地参考图夹具不合格：{info['problems']}")
            packs.install(folder, info["accept"])
        png = tiny_png(6, 4, 3)
        digest = hashlib.sha256(png).hexdigest()
        version_id = "ver_" + "ab" * 16
        scene_id = "sc_" + "cd" * 16
        frame_id = "kf_" + "ef" * 16
        vs_id = "vs_" + "12" * 16
        data_dir = sandbox.pack_data_dir("keyframe_manager")
        os.makedirs(os.path.join(data_dir, "blobs"), exist_ok=True)
        write_bytes(os.path.join(data_dir, "blobs", digest + ".png"), png)
        library = {
            "schema": protocol.LIBRARY_SCHEMA, "revision": 1, "scene_ids": [scene_id],
            "scenes": {scene_id: {
                "id": scene_id, "title": "图", "keyframe_ids": [frame_id],
                "video_segments": [{"id": vs_id, "rating": "general", "text": "一段文案"}],
            }},
            "keyframes": {frame_id: {
                "id": frame_id, "scene_id": scene_id, "picture_name": "Picture 1",
                "version_ids": [version_id], "active_version_id": version_id,
            }},
            "versions": {version_id: {
                "id": version_id, "keyframe_id": frame_id, "status": "generated",
                "image": {"blob": f"blobs/{digest}.png", "sha256": digest, "width": 6, "height": 4},
            }},
        }
        with open(os.path.join(data_dir, "library.json"), "w", encoding="utf-8") as handle:
            json.dump(library, handle)

        picked_dir = os.path.join(root, "picked")
        png_path = os.path.join(picked_dir, "hero.png")
        jpeg_path = os.path.join(picked_dir, "shot.jpg")
        webp_path = os.path.join(picked_dir, "shot.webp")
        bad_path = os.path.join(picked_dir, "notes.txt")
        write_bytes(png_path, tiny_png(8, 5, 1))
        write_bytes(bad_path, b"not-an-image")
        pillow_ok = local_refs.pillow_available()
        if pillow_ok:
            from PIL import Image

            picture = Image.new("RGB", (7, 5), (12, 34, 56))
            picture.save(jpeg_path, "JPEG")
            picture.save(webp_path, "WEBP")

        def _open_images(kind):
            if kind != "pick_reference_images":
                return None
            chosen = [png_path, bad_path]
            if pillow_ok:
                chosen.extend([jpeg_path, webp_path])
            return chosen

        host_choice.set_opener(_open_images)
        picked = host_choice.choose("pick_reference_images")
        dumped_pick = json.dumps(picked, ensure_ascii=False)
        names = picked.get("display_names") if isinstance(picked.get("display_names"), list) else []
        if not str(picked.get("choice") or "").startswith("hc_") or "hero.png" not in names \
                or "notes.txt" not in names or picked_dir in dumped_pick or "path" in picked \
                or any("/" in str(item) or "\\" in str(item) for item in names):
            comfy_poc.fail(f"多选参考图把路径交出去了：{picked}")

        web_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "apps", "web"))
        if web_dir not in sys.path:
            sys.path.insert(0, web_dir)
        import server as web_server

        class _Tools:
            @staticmethod
            def effective(_name):
                return {}

        class _App:
            tools = _Tools()

        class _Handler:
            def __init__(self, payload: bytes):
                self.headers = {"Content-Type": "application/json", "Content-Length": str(len(payload))}
                self.rfile = io.BytesIO(payload)
                self.wfile = io.BytesIO()
                self.status = None

            def send_response(self, status):
                self.status = status

            def send_header(self, *_args):
                return None

            def end_headers(self):
                return None

        def post(document: dict):
            raw = json.dumps(document).encode("utf-8")
            handler = _Handler(raw)
            web_server._tool_library_route(handler, _App(), "POST", "sv_panel")
            text = handler.wfile.getvalue().decode("utf-8")
            return handler.status, json.loads(text), text

        status, denied, raw = post({
            "op": "host_request", "host_choice": picked["choice"],
            "body": {"kind": "pick_reference_images"},
        })
        if denied.get("code") != "confirm_required" or picked_dir in raw or "hero.png" in raw:
            comfy_poc.fail(f"未确认的参考图选择不该导入：{status} {raw[:240]}")

        host_choice.set_opener(_open_images)
        picked = host_choice.choose("pick_reference_images")
        status, imported, raw = post({
            "op": "host_request", "confirmed": True, "host_choice": picked["choice"],
            "body": {"kind": "pick_reference_images"},
        })
        rows = imported.get("images") if isinstance(imported, dict) else None
        skipped = imported.get("skipped") if isinstance(imported, dict) else None
        if status != 200 or not isinstance(rows, list) or not rows:
            comfy_poc.fail(f"确认后没有导入参考图：{status} {raw[:400]}")
        if picked_dir in raw or png_path in raw or "path" in imported:
            comfy_poc.fail(f"导入结果带了路径：{raw[:400]}")
        first = rows[0]
        handle = first.get("handle")
        preview = first.get("data_url")
        if not isinstance(handle, str) or not handle.startswith("ri_") or len(handle) != 35 \
                or first.get("display_name") != "hero.png" or first.get("rating") != "general" \
                or first.get("width") != 8 or first.get("height") != 5 \
                or not isinstance(preview, str) or not preview.startswith("data:image/png;base64,") \
                or first.get("host_preview") is not True:
            comfy_poc.fail(f"导入行形状不对：{first}")
        if not isinstance(skipped, list) or not any(item.get("display_name") == "notes.txt" for item in skipped):
            comfy_poc.fail(f"无效文件没有进入 skipped：{imported}")
        if pillow_ok:
            got_names = {row.get("display_name") for row in rows}
            if "shot.jpg" not in got_names or "shot.webp" not in got_names:
                comfy_poc.fail(f"JPEG/WebP 没有转成参考图：{got_names}")
        loaded = protocol.load_referable_png(handle)
        if not isinstance(loaded, tuple) or len(loaded) != 3 or loaded[1] != 8 or loaded[2] != 5 \
                or not loaded[0].startswith(b"\x89PNG\r\n\x1a\n"):
            comfy_poc.fail(f"ri_ 句柄没有读出 PNG：{loaded[1:] if isinstance(loaded, tuple) else loaded}")

        host_choice.set_opener(lambda kind: [png_path] if kind == "pick_reference_images" else None)
        again = host_choice.choose("pick_reference_images")
        status, reused, raw = post({
            "op": "host_request", "confirmed": True, "host_choice": again["choice"],
            "body": {"kind": "pick_reference_images"},
        })
        reused_rows = reused.get("images") if isinstance(reused, dict) else None
        if status != 200 or not reused_rows or reused_rows[0].get("handle") != handle:
            comfy_poc.fail(f"同一张图没有复用 ri_ 句柄：{status} {raw[:240]}")

        audit_text = json.dumps(output_grant.audit_log(), ensure_ascii=False)
        if picked_dir in audit_text or png_path in audit_text or jpeg_path in audit_text:
            comfy_poc.fail(f"审计记下了本地路径：{audit_text[:400]}")
        if not any(item.get("op") == "pick_reference_images" and item.get("ok") is True
                   and str(item.get("handle_kind") or "").startswith("ri_")
                   for item in output_grant.audit_log()):
            comfy_poc.fail(f"导入没有按宿主审计记下句柄：{output_grant.audit_log()}")

        status, listed, raw = post({
            "op": "protocol_request", "body": {"op": "list_referable_images", "body": {}},
        })
        images = listed.get("images") if isinstance(listed, dict) else None
        local_images = listed.get("local_images") if isinstance(listed, dict) else None
        if status != 200 or not isinstance(images, list) or len(images) != 1 \
                or images[0].get("handle") != version_id:
            comfy_poc.fail(f"关键帧 images 被本地图改掉了：{status} {raw[:300]}")
        if not isinstance(local_images, list) or not any(row.get("handle") == handle for row in local_images):
            comfy_poc.fail(f"列表没有带回 local_images：{listed}")
        local_row = next(row for row in local_images if row.get("handle") == handle)
        if local_row.get("display_name") != "hero.png" or local_row.get("rating") != "general" \
                or not str(local_row.get("data_url") or "").startswith("data:image/png;base64,"):
            comfy_poc.fail(f"local_images 行不完整：{local_row}")
        if picked_dir in raw or "blobs/" in raw:
            comfy_poc.fail(f"列表泄漏了路径：{raw[:300]}")

        sandbox_view = protocol.handle("sv_panel", {
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "list_referable_images", "arguments": {}},
        })
        sandbox_text = json.dumps(sandbox_view, ensure_ascii=False)
        if "data:image" in sandbox_text or picked_dir in sandbox_text:
            comfy_poc.fail(f"沙箱列表看到了缩略图或路径：{sandbox_text[:400]}")

        created = video_tasks.create("sv_panel", {
            "image_handles": [version_id, handle],
            "segment_handle": vs_id,
            "fps": 24,
        })
        if created.get("image_handles") != [version_id, handle]:
            comfy_poc.fail(f"任务没有接受混合句柄：{created}")
        spec = video_tasks._normalize_tela({
            "image_handles": [handle, version_id],
            "image_ratings": ["adult", "general"],
            "segment_handle": vs_id,
            "segment_rating": "general",
            "output_grant": "od_" + "ab" * 16,
            "duration_sec": 1,
            "size": "32x32",
            "steps": 4,
            "seed": 1,
        }, task=False)
        if spec.get("image_handles") != [handle, version_id] or spec.get("image_ratings") != ["adult", "general"] \
                or spec.get("rating") != "adult":
            comfy_poc.fail(f"tela 没有接受 ri_ 分级：{spec}")
        if handle not in video_tasks.referenced_image_handles(prefix="ri_"):
            comfy_poc.fail("任务引用的 ri_ 句柄没有被登记")
        if local_refs.delete_if_unreferenced(handle):
            comfy_poc.fail("仍被任务引用的本地图被删掉了")

        local_refs.reset_for_tests()
        restored = protocol.load_referable_png(handle)
        if restored[0] != loaded[0] or restored[1] != 8:
            comfy_poc.fail("重启后本地参考图读不出来")
        missing = "ri_" + "00" * 16
        try:
            protocol.load_referable_png(missing)
            comfy_poc.fail("缺失的 ri_ 句柄没有失败")
        except Exception as exc:
            if getattr(exc, "code", None) != "images_not_ready":
                comfy_poc.fail(f"缺失的 ri_ 句柄错误码不对：{exc}")
        index_path = os.path.join(sandbox.DATA_DIR, "local_refs", "index.json")
        with open(index_path, encoding="utf-8") as handle_io:
            stored = json.load(handle_io)
        digest_local = next(
            item.get("sha256") for item in stored.get("images") or []
            if isinstance(item, dict) and item.get("handle") == handle
        )
        with open(os.path.join(sandbox.DATA_DIR, "local_refs", "blobs", digest_local + ".png"), "wb") as handle_io:
            handle_io.write(b"corrupt")
        local_refs.reset_for_tests()
        try:
            protocol.load_referable_png(handle)
            comfy_poc.fail("损坏的本地图没有失败")
        except Exception as exc:
            if getattr(exc, "code", None) != "images_not_ready":
                comfy_poc.fail(f"损坏的本地图错误码不对：{exc}")

        panels_js = open(os.path.join(os.path.dirname(__file__), "..", "..", "apps", "web", "static", "panels.js"), encoding="utf-8").read()
        if "pick_reference_images" not in panels_js or "display_names" not in panels_js \
                or "确认由宿主导入这些参考图" not in panels_js:
            comfy_poc.fail("宿主页面没有接上本地参考图多选确认")
        frame_csp = open(os.path.join(os.path.dirname(__file__), "..", "..", "apps", "web", "tool_panels.py"), encoding="utf-8").read()
        if "sandbox allow-scripts; default-src 'none'" not in frame_csp:
            comfy_poc.fail("iframe 沙箱或 CSP 被放宽了")
    finally:
        host_choice.reset_for_tests()
        local_refs.reset_for_tests()
        video_tasks.reset_for_tests()
        protocol.clear_pixels()
        sandbox.DATA_DIR = saved_data
        if saved_packs is None:
            os.environ.pop("MAS_TOOLPACKS_DIR", None)
        else:
            os.environ["MAS_TOOLPACKS_DIR"] = saved_packs
        shutil.rmtree(root, ignore_errors=True)
    print("issue 192 local reference images ok")


def _check_scene_video_task_poll() -> None:
    """任务状态轮询一次只送一批公开视图；list_tasks 不按任务数重复扫描工具包。"""
    import shutil
    import tempfile

    from services.tools import packs, protocol, sandbox, video_tasks

    static = os.path.join(os.path.dirname(__file__), "..", "..", "apps", "web", "static")
    panels_js = open(os.path.join(static, "panels.js"), encoding="utf-8").read()
    frame_js = open(os.path.join(static, "panel_frame.js"), encoding="utf-8").read()
    if 'type: "video_tasks"' not in panels_js or "tasks.push(task)" not in panels_js \
            or 'event: "video_task"' in panels_js or "clearInterval(timer)" not in panels_js \
            or "stopped = true" not in panels_js or "inflight" not in panels_js:
        comfy_poc.fail("面板宿主没有改成每秒一条 video_tasks，或关闭时没有停掉轮询")
    if panels_js.count('postMessage({ type: "video_tasks", tasks }') != 1:
        comfy_poc.fail("task-status 轮询没有只发送一条批量消息")
    if 'data.type === "video_tasks"' not in frame_js or "mas-video-tasks" not in frame_js \
            or 'data.event === "video_task"' in frame_js:
        comfy_poc.fail("面板桥没有接收批量 video_tasks")

    root = tempfile.mkdtemp(prefix="mas-task-poll-")
    saved_packs = os.environ.get("MAS_TOOLPACKS_DIR")
    saved_data = sandbox.DATA_DIR
    saved_discover = packs.discover
    try:
        os.environ["MAS_TOOLPACKS_DIR"] = os.path.join(root, "installed")
        sandbox.DATA_DIR = os.path.join(root, "data")
        video_tasks.reset_for_tests()
        protocol.clear_pixels()
        provider_src = os.path.join(root, "provider")
        os.makedirs(provider_src)
        ops = ["list_video_copy_scenes"]
        manifest = {
            "schema": packs.SCHEMA, "name": "keyframe_manager", "version": "0.1.0", "description": "文案提供方。",
            "mutating": False, "confirm": "never",
            "entry": {"kind": "module", "module": "tool.py"},
            "parameters": {"type": "object", "additionalProperties": False, "properties": {}},
            "permissions": {"ui": True, "network": False, "write_files": True, "read_local_content": False,
                            "send_local_to_model": False},
            "ui": {"title": "关键帧", "panel": {"script": "ui/panel.js", "title": "关键帧", "mount": "dialog"}},
            "protocol": {"role": "provider", "transport": "in_process", "network": False},
            "library": {"panel_ops": ["list_scenes"], "host_ops": ["commit_version"], "protocol_ops": ops},
        }
        os.makedirs(os.path.join(provider_src, "ui"))
        with open(os.path.join(provider_src, "tool.json"), "w", encoding="utf-8") as handle:
            json.dump(manifest, handle)
        with open(os.path.join(provider_src, "tool.py"), "w", encoding="utf-8") as handle:
            handle.write("def library(payload, ctx):\n    return {'op': (payload or {}).get('op')}\n")
        with open(os.path.join(provider_src, "ui", "panel.js"), "w", encoding="utf-8") as handle:
            handle.write("MASPanels.define(function(){});\n")
        info = packs.inspect(provider_src)
        if info["problems"]:
            comfy_poc.fail(f"轮询夹具不合格：{info['problems']}")
        packs.install(provider_src, info["accept"])
        scene_id = "sc_" + "11" * 16
        segment_id = "vs_" + "22" * 16
        copy_text = "COPY-SECRET-POLL"
        data_dir = sandbox.pack_data_dir("keyframe_manager")
        os.makedirs(data_dir, exist_ok=True)
        library = {
            "schema": protocol.LIBRARY_SCHEMA, "revision": 1, "scene_ids": [scene_id],
            "scenes": {scene_id: {
                "id": scene_id, "title": "咖啡店", "keyframe_ids": [],
                "video_segments": [{"id": segment_id, "rating": "general", "text": copy_text}],
            }},
            "keyframes": {},
            "versions": {},
        }
        with open(os.path.join(data_dir, "library.json"), "w", encoding="utf-8") as handle:
            json.dump(library, handle)
        image = "ver_" + "ab" * 16
        for _index in range(8):
            video_tasks.create("poll_tool", {
                "image_handles": [image], "segment_handle": segment_id, "fps": 24, "duration_sec": 5,
            })
        calls = {"n": 0}

        def counted():
            calls["n"] += 1
            return saved_discover()

        packs.discover = counted
        listed = video_tasks.list_tasks("poll_tool")
        first = calls["n"]
        rows = listed.get("tasks") if isinstance(listed, dict) else None
        dumped = json.dumps(listed, ensure_ascii=False)
        if not isinstance(rows, list) or len(rows) != 8:
            comfy_poc.fail(f"列表任务数不对：{listed}")
        if first != 1:
            comfy_poc.fail(f"一次 list_tasks 扫描了 {first} 次工具包目录")
        if any(row.get("display_name") != "<咖啡店 01> 5秒 24帧" for row in rows):
            comfy_poc.fail(f"批量解析后的展示名不对：{[row.get('display_name') for row in rows]}")
        if copy_text in dumped or data_dir in dumped or "library.json" in dumped:
            comfy_poc.fail(f"任务列表泄漏了文案或路径：{dumped[:300]}")
        for _index in range(8):
            video_tasks.create("poll_tool", {
                "image_handles": [image], "segment_handle": segment_id, "fps": 12,
            })
        calls["n"] = 0
        again = video_tasks.list_tasks("poll_tool")
        if calls["n"] != 1 or len(again.get("tasks") or []) != 16:
            comfy_poc.fail(f"任务变多后仍按条扫描工具包：{calls['n']} {len(again.get('tasks') or [])}")
        web_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "apps", "web"))
        if web_dir not in sys.path:
            sys.path.insert(0, web_dir)
        import server as web_server

        class _Handler:
            def __init__(self):
                self.wfile = __import__("io").BytesIO()
                self.status = None

            def send_response(self, status):
                self.status = status

            def send_header(self, *_args):
                return None

            def end_headers(self):
                return None

        handler = _Handler()
        calls["n"] = 0
        web_server._video_task_status_route(handler, "poll_tool")
        status_body = json.loads(handler.wfile.getvalue().decode("utf-8"))
        if handler.status != 200 or calls["n"] != 1 or len(status_body.get("tasks") or []) != 16:
            comfy_poc.fail(f"task-status 没有按一次列表返回：{handler.status} {calls['n']}")
        if copy_text in json.dumps(status_body, ensure_ascii=False):
            comfy_poc.fail("task-status 带了文案正文")
    finally:
        packs.discover = saved_discover
        video_tasks.reset_for_tests()
        protocol.clear_pixels()
        sandbox.DATA_DIR = saved_data
        if saved_packs is None:
            os.environ.pop("MAS_TOOLPACKS_DIR", None)
        else:
            os.environ["MAS_TOOLPACKS_DIR"] = saved_packs
        shutil.rmtree(root, ignore_errors=True)
    print("scene video task poll ok")


def _check_director_inject() -> None:
    """合成 API 图上的注入：按 class_type 写字段，不提交，不改调用方原图。"""
    import json as _json

    from services.tools import director_inject
    from services.tools.video_host import VideoError

    source = open(director_inject.__file__, encoding="utf-8").read()
    if "urlopen" in source or "urllib" in source or 'node_id == "' in source:
        comfy_poc.fail("注入函数不该提交 Comfy，也不该写死节点号")
    builder = {"duration": 1, "simple_prompt": "old-line", "keep_me": "stay"}
    timeline_builder = {"duration": 1, "simple_prompt": "old-line", "other": 7}

    def timeline_body():
        return {
            "resolution": "auto",
            "resolved_prompt": "old-line",
            "builder_state": dict(timeline_builder),
            "continuity": {"continuation_prompt": "old-line", "note": "keep"},
            "items": [
                {"id": "image-old-0", "type": "image", "value": "old-a.png", "duration": 3},
                {"id": "video-old-0", "value": "clip.bin", "duration": 9},
                {"id": "image-old-1", "type": "image", "value": "old-b.png", "duration": 4},
            ],
        }

    def graph():
        return {
            "h3": {
                "class_type": "MiniMaxH3Director",
                "inputs": {
                    "duration": 1,
                    "frame_rate": 8,
                    "prompt": "old-line",
                    "width": 100,
                    "height": 80,
                    "builder_state": _json.dumps(builder, ensure_ascii=False),
                    "timeline_data": _json.dumps(timeline_body(), ensure_ascii=False),
                },
                "_meta": {"title": "fixture"},
            },
            "note": {"class_type": "Note", "inputs": {"text": "leave-this"}},
        }

    def read_timeline(node_inputs):
        raw = node_inputs["timeline_data"]
        if not isinstance(raw, str):
            comfy_poc.fail(f"timeline_data 写回后应该仍是 JSON 字符串：{type(raw).__name__}")
        return _json.loads(raw)

    original = graph()
    snapshot = _json.dumps(original, ensure_ascii=False, sort_keys=True)
    edited = director_inject.apply_director_inject(
        original, duration=5, frame_rate=24, prompt="fixture-line",
        image_names=["ref-a.png", "ref-b.png"], image_sizes=[(600, 900), (640, 480)], width=600, height=900, now_ms=1700000000000,
    )
    if _json.dumps(original, ensure_ascii=False, sort_keys=True) != snapshot:
        comfy_poc.fail("注入改动了调用方原来的图")
    node = edited["h3"]["inputs"]
    timeline = read_timeline(node)
    parsed = _json.loads(node["builder_state"])
    if node["width"] != 768 or node["height"] != 1152 or timeline["resolution"] != "auto":
        comfy_poc.fail(f"竖图 768P 算错，或写进了 resolution：{node['width']} {node['height']} {timeline['resolution']}")
    if timeline["items"][1].get("id") != "video-old-0" or timeline["items"][1].get("duration") != 9:
        comfy_poc.fail("非图片条目被改掉了")
    if timeline["items"][0].get("type") != "image" or timeline["items"][1].get("type") == "image":
        comfy_poc.fail(f"图片条目必须带 type=image，非图片条目不能改成图片：{timeline['items']}")
    if timeline["items"][0].get("duration") != 1 or timeline["items"][2].get("duration") != 1 \
            or any(item.get("duration") == 5 for item in timeline["items"]):
        comfy_poc.fail("图片条目长度或视频时长写错了")
    if timeline["items"][0].get("value") != "ref-a.png" or timeline["items"][2].get("value") != "ref-b.png" \
            or timeline["items"][0].get("source_width") != 600 or timeline["items"][2].get("source_height") != 480 \
            or timeline["items"][0].get("id") != "image-1700000000000-0":
        comfy_poc.fail(f"参考图条目没有按句柄重排：{timeline['items']}")
    if node["duration"] != 5 or parsed["duration"] != 5 or timeline["builder_state"]["duration"] != 5:
        comfy_poc.fail("时长没有同步到锁定的副本")
    if node["prompt"] != "fixture-line" or timeline["resolved_prompt"] != "fixture-line" \
            or parsed["simple_prompt"] != "fixture-line" or timeline["builder_state"]["simple_prompt"] != "fixture-line" \
            or timeline["continuity"]["continuation_prompt"] != "fixture-line":
        comfy_poc.fail("提示词没有同步到锁定的副本")
    if node["frame_rate"] != 24 or "frame_rate" in parsed or "frame_rate" in timeline["builder_state"]:
        comfy_poc.fail("帧率不该写入嵌套副本")
    if parsed["keep_me"] != "stay" or timeline["builder_state"]["other"] != 7 or timeline["continuity"]["note"] != "keep":
        comfy_poc.fail("同步副本时丢掉了别的键")
    if edited["note"]["inputs"]["text"] != "leave-this":
        comfy_poc.fail("别的节点被改了")
    wide = director_inject.apply_director_inject(
        graph(), duration=5, frame_rate=24, prompt="fixture-line",
        image_names=["ref-a.png", "ref-b.png"], image_sizes=[(1600, 900), (1600, 900)], width=1600, height=900, now_ms=1700000000000,
    )
    if wide["h3"]["inputs"]["width"] != 1368 or wide["h3"]["inputs"]["height"] != 768:
        comfy_poc.fail(f"横图 768P 算错：{wide['h3']['inputs']['width']} {wide['h3']['inputs']['height']}")
    if not isinstance(wide["h3"]["inputs"]["timeline_data"], str):
        comfy_poc.fail("横图夹具的 timeline_data 没有写回 JSON 字符串")
    as_object = graph()
    as_object["h3"]["inputs"]["timeline_data"] = timeline_body()
    object_before = _json.dumps(as_object, ensure_ascii=False, sort_keys=True)
    from_object = director_inject.apply_director_inject(
        as_object, duration=5, frame_rate=24, prompt="fixture-line",
        image_names=["ref-a.png", "ref-b.png"], image_sizes=[(600, 900), (640, 480)], width=600, height=900, now_ms=1700000000000,
    )
    object_timeline = read_timeline(from_object["h3"]["inputs"])
    if object_timeline["items"][0]["value"] != "ref-a.png" or object_timeline["resolution"] != "auto" \
            or object_timeline["items"][1]["duration"] != 9:
        comfy_poc.fail("对象形式的 timeline_data 没有按同一套字段写回字符串")
    if _json.dumps(as_object, ensure_ascii=False, sort_keys=True) != object_before:
        comfy_poc.fail("对象形式的注入改动了调用方原来的图")
    broken = graph()
    broken["h3"]["inputs"]["timeline_data"] = "not-json"
    broken_before = _json.dumps(broken, ensure_ascii=False, sort_keys=True)
    try:
        director_inject.apply_director_inject(
            broken, duration=5, frame_rate=24, prompt="fixture-line",
            image_names=["ref-a.png", "ref-b.png"], image_sizes=[(600, 900), (640, 480)], width=600, height=900, now_ms=1700000000000,
        )
    except VideoError as exc:
        if exc.code != "inject_field_unknown":
            comfy_poc.fail(f"坏的 timeline_data 错误码不对：{exc.code}")
    else:
        comfy_poc.fail("无法解析的 timeline_data 仍被写入")
    if _json.dumps(broken, ensure_ascii=False, sort_keys=True) != broken_before:
        comfy_poc.fail("失败的注入改动了原图")
    missing = graph()
    missing["h3"]["inputs"]["timeline_data"] = _json.dumps({"resolution": "auto"})
    try:
        director_inject.apply_director_inject(
            missing, duration=5, frame_rate=24, prompt="fixture-line",
            image_names=["ref-a.png", "ref-b.png"], image_sizes=[(600, 900), (640, 480)], width=600, height=900, now_ms=1700000000000,
        )
    except VideoError as exc:
        if exc.code != "inject_field_unknown":
            comfy_poc.fail(f"缺字段的 timeline_data 错误码不对：{exc.code}")
    else:
        comfy_poc.fail("缺字段的 timeline_data 仍被写入")
    square = director_inject.resolution_768(400, 400)
    if square != (768, 768):
        comfy_poc.fail(f"方图不是 768x768：{square}")
    untouched = graph()
    before = _json.dumps(untouched, ensure_ascii=False, sort_keys=True)
    try:
        director_inject.apply_director_inject(
            untouched, duration=5, frame_rate=24, prompt="fixture-line",
            image_names=["ref-a.png", "ref-b.png"], image_sizes=[(600, 900), (600, 900)], width=600, height=0, now_ms=1700000000000,
        )
    except VideoError as exc:
        if exc.code != "inject_field_unknown":
            comfy_poc.fail(f"无效尺寸的错误码不对：{exc.code}")
    else:
        comfy_poc.fail("无效尺寸仍写入了图")
    if _json.dumps(untouched, ensure_ascii=False, sort_keys=True) != before:
        comfy_poc.fail("失败的注入改动了原图")
    try:
        director_inject.apply_director_inject(
            graph(), duration=5, frame_rate=24, prompt="fixture-line",
            image_names=["dir/ref-a.png", "ref-b.png"], image_sizes=[(600, 900), (600, 900)], width=600, height=900, now_ms=1700000000000,
        )
    except VideoError as exc:
        if exc.code != "path_forbidden":
            comfy_poc.fail(f"带路径的文件名错误码不对：{exc.code}")
    else:
        comfy_poc.fail("带路径的参考图文件名被写进去了")
    doubled = graph()
    doubled["other"] = {"class_type": "MiniMaxH3Director", "inputs": {}}
    try:
        director_inject.apply_director_inject(
            doubled, duration=5, frame_rate=24, prompt="fixture-line",
            image_names=["ref-a.png", "ref-b.png"], image_sizes=[(600, 900), (640, 480)], width=600, height=900, now_ms=1700000000000,
        )
    except VideoError as exc:
        if exc.code != "inject_field_unknown":
            comfy_poc.fail(f"多个导演节点的错误码不对：{exc.code}")
    else:
        comfy_poc.fail("多个 MiniMaxH3Director 仍被写入")
    director_inject.validate_api_graph(graph())
    try:
        director_inject.validate_api_graph({"dasiwa_minimax_h3_reference_pack": True, "schema_version": 1, "model_mode": "REF2VA"})
    except VideoError as exc:
        if exc.code != "pack_not_director" or "参考包" not in exc.message:
            comfy_poc.fail(f"参考包没有被拒绝：{exc}")
    else:
        comfy_poc.fail("参考包身份被当成了 API 图")
    try:
        director_inject.validate_api_graph({})
    except VideoError as exc:
        if exc.code != "pack_not_director":
            comfy_poc.fail(f"空图的错误码不对：{exc.code}")
    else:
        comfy_poc.fail("空图通过了 API 图校验")
    seeded_src = graph()
    seeded_src["seed"] = {
        "class_type": "DaSiWa_SeedControl",
        "inputs": {
            "seed_value": 4,
            "seed_control_state": _json.dumps({"mode": "random", "last_seed": 4, "keep": 1}),
        },
    }
    seeded_src["save"] = {"class_type": "DaSiWa_EnhancedVideoCombine", "inputs": {"filename_prefix": "keep-prefix"}}
    seeded = director_inject.apply_enqueue_seed(seeded_src, 99)
    seed_state = _json.loads(seeded["seed"]["inputs"]["seed_control_state"])
    if seeded["seed"]["inputs"]["seed_value"] != 99 or seed_state.get("last_seed") != 99 or seed_state.get("mode") != "random":
        comfy_poc.fail(f"种子没有写入：{seeded['seed']['inputs']}")
    if seeded["save"]["inputs"]["filename_prefix"] != "keep-prefix":
        comfy_poc.fail("写种子时改了 filename_prefix")
    try:
        director_inject.apply_enqueue_seed(seeded_src, 0)
    except VideoError:
        pass
    else:
        comfy_poc.fail("0 被当成了可用种子")
    from services.tools.video_run import product_filename, product_stem

    if product_stem("<咖啡店 01> 5秒 24帧") != "咖啡店 01 5秒 24帧":
        comfy_poc.fail("展示名里的非法字符没有去掉")
    if product_filename("<咖啡店 01>  5秒 24帧", "clip.webm") != "咖啡店 01 5秒 24帧.webm":
        comfy_poc.fail("成品扩展名没有跟着实际文件")
    try:
        product_stem("<>")
    except VideoError as exc:
        if exc.code != "request_invalid":
            comfy_poc.fail(f"空文件名的错误码不对：{exc.code}")
    else:
        comfy_poc.fail("空文件名没有失败")
    print("director inject ok")


def _check_referable_png_tuple() -> None:
    """真实 PNG 走句柄读取，返回 (字节, 宽, 高)，入队前核对不再拆包失败。"""
    import hashlib
    import shutil
    import struct
    import tempfile
    import zlib

    from services.tools import output_grant, packs, protocol, sandbox, video_run, video_tasks

    def tiny_png(width: int, height: int) -> bytes:
        def chunk(tag: bytes, data: bytes) -> bytes:
            return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

        rows = b"".join(b"\x00" + b"\x00\x00\x00" * width for _ in range(height))
        ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
        return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")

    root = tempfile.mkdtemp(prefix="mas-png-tuple-")
    saved_packs = os.environ.get("MAS_TOOLPACKS_DIR")
    saved_data = sandbox.DATA_DIR
    try:
        os.environ["MAS_TOOLPACKS_DIR"] = os.path.join(root, "installed")
        sandbox.DATA_DIR = os.path.join(root, "data")
        video_tasks.reset_for_tests()
        source = os.path.join(root, "provider")
        os.makedirs(source)
        manifest = {
            "schema": packs.SCHEMA, "name": "keyframe_manager", "version": "0.1.0", "description": "像素夹具。",
            "mutating": False, "confirm": "never",
            "entry": {"kind": "module", "module": "tool.py"},
            "parameters": {"type": "object", "additionalProperties": False, "properties": {}},
            "permissions": {
                "network": False, "read_local_content": False, "write_files": True,
                "send_local_to_model": False,
            },
            "content": {"rating": "general"},
            "protocol": {"role": "provider", "transport": "in_process", "network": False},
            "library": {"protocol_ops": ["get_referable_image", "get_scene_video_copy"]},
        }
        with open(os.path.join(source, "tool.json"), "w", encoding="utf-8") as handle:
            json.dump(manifest, handle)
        with open(os.path.join(source, "tool.py"), "w", encoding="utf-8") as handle:
            handle.write("def call(arguments, config):\n    return {'ok': True}\n")
        info = packs.inspect(source)
        if info["problems"] or "network" in info["permissions"] or "write_files" not in info["permissions"]:
            comfy_poc.fail(f"像素夹具不合格：{info['problems']}")
        packs.install(source, info["accept"])
        png = tiny_png(3, 2)
        digest = hashlib.sha256(png).hexdigest()
        version_id = "ver_" + "ab" * 16
        scene_id = "sc_" + "cd" * 16
        frame_id = "kf_" + "ef" * 16
        segment_id = "vs_" + "12" * 16
        data_dir = sandbox.pack_data_dir("keyframe_manager")
        os.makedirs(os.path.join(data_dir, "blobs"), exist_ok=True)
        with open(os.path.join(data_dir, "blobs", digest + ".png"), "wb") as handle:
            handle.write(png)
        library = {
            "schema": protocol.LIBRARY_SCHEMA, "revision": 1, "scene_ids": [scene_id],
            "scenes": {scene_id: {
                "id": scene_id, "title": "图", "keyframe_ids": [frame_id],
                "video_segments": [{"id": segment_id, "rating": "general", "text": "t"}],
            }},
            "keyframes": {frame_id: {
                "id": frame_id, "scene_id": scene_id, "picture_name": "Picture 1",
                "version_ids": [version_id], "active_version_id": version_id,
            }},
            "versions": {version_id: {
                "id": version_id, "keyframe_id": frame_id, "status": "generated",
                "image": {"blob": f"blobs/{digest}.png", "sha256": digest, "width": 3, "height": 2},
            }},
        }
        with open(os.path.join(data_dir, "library.json"), "w", encoding="utf-8") as handle:
            json.dump(library, handle)
        loaded = protocol.load_referable_png(version_id)
        if not isinstance(loaded, tuple) or len(loaded) != 3:
            comfy_poc.fail(f"可引用图应返回三个值：{type(loaded).__name__} {getattr(loaded, '__len__', lambda: '?')()}")
        raw, width, height = loaded
        if raw != png or width != 3 or height != 2 or isinstance(width, tuple):
            comfy_poc.fail(f"真实 PNG 的宽高不对：{width} {height} {len(raw)}")
        out_dir = os.path.join(root, "out")
        os.makedirs(out_dir)
        graph_path = os.path.join(root, "api.json")
        graph = {
            "h3": {
                "class_type": "MiniMaxH3Director",
                "inputs": {
                    "builder_state": json.dumps({"duration": 1, "simple_prompt": "old"}),
                    "timeline_data": json.dumps({
                        "resolution": "auto", "resolved_prompt": "old",
                        "builder_state": {"duration": 1, "simple_prompt": "old"},
                        "continuity": {"continuation_prompt": "old"},
                        "items": [{"id": "image-1-0", "value": "old.png", "duration": 2}],
                    }),
                },
            },
            "seed": {"class_type": "DaSiWa_SeedControl", "inputs": {
                "seed_value": 3, "seed_control_state": json.dumps({"mode": "random", "last_seed": 3}),
            }},
        }
        with open(graph_path, "w", encoding="utf-8") as handle:
            json.dump(graph, handle)
        store = output_grant.grants()
        task = video_tasks.create("sv_real_png", {
            "image_handles": [version_id], "segment_handle": segment_id, "fps": 24, "duration_sec": 5,
        })
        task = video_tasks.update("sv_real_png", {
            "id": task["id"],
            "output_grant": store.grant_directory(out_dir),
            "graph_grant": store.grant_api_graph(graph_path),
        })
        video_tasks.enqueue("sv_real_png", task["id"])
        task = video_tasks.get("sv_real_png", task["id"])
        video_run.set_base_override("http://127.0.0.1:9")
        video_run.set_client_factory(lambda _base: None)
        try:
            prepared = video_run.prepare("sv_real_png", task, seed=7)
        finally:
            video_run.reset_for_tests()
        image = prepared["images"][0]
        if image["width"] != 3 or image["height"] != 2 or image["bytes"] != png:
            comfy_poc.fail(f"入队前核对没有用真实图的宽高：{image['width']} {image['height']}")
    finally:
        video_tasks.reset_for_tests()
        video_run.reset_for_tests()
        sandbox.DATA_DIR = saved_data
        if saved_packs is None:
            os.environ.pop("MAS_TOOLPACKS_DIR", None)
        else:
            os.environ["MAS_TOOLPACKS_DIR"] = saved_packs
        shutil.rmtree(root, ignore_errors=True)
    print("referable png tuple ok")


def _check_video_tasks_survive_reload() -> None:
    """数据目录绑上之后，任务和偏好在模拟重启后还在。"""
    import shutil
    import tempfile

    from apps.web import server
    from services.tools import sandbox, video_tasks

    root = tempfile.mkdtemp(prefix="vt-persist-")
    saved = sandbox.DATA_DIR
    try:
        data = os.path.join(root, "app-data")
        server.App(data, timeout_sec=5)
        real = os.path.realpath(data)
        if sandbox.DATA_DIR != real or real not in sandbox.data_dirs():
            comfy_poc.fail(f"宿主数据目录没有绑到沙箱禁读路径：{sandbox.DATA_DIR} {real}")
        video_tasks.reset_for_tests()
        task = video_tasks.create("persist_tool", {
            "image_handles": ["ver_" + "ab" * 16],
            "segment_handle": "vs_" + "cd" * 16,
            "fps": 24,
        })
        video_tasks.remember_pref("output", "od_" + "ef" * 16, "clips")
        video_tasks.remember_pref("graph", "ag_" + "11" * 16, "graph.json")
        task_file = os.path.join(real, "video_tasks.json")
        prefs_file = os.path.join(real, "scene_video_prefs.json")
        prefs_text = open(prefs_file, encoding="utf-8").read()
        if not os.path.isfile(task_file) or real in prefs_text or "clips" not in prefs_text or "/" in json.load(open(prefs_file, encoding="utf-8")).get("output_display_name", "x"):
            comfy_poc.fail("任务没有落盘，或偏好里有路径")
        video_tasks.reset_for_tests()
        sandbox.DATA_DIR = None
        server.App(data, timeout_sec=5)
        if sandbox.DATA_DIR != real:
            comfy_poc.fail(f"再次启动没有绑回同一数据目录：{sandbox.DATA_DIR}")
        again = video_tasks.get("persist_tool", task["id"])
        prefs = video_tasks.read_prefs()
        if again.get("id") != task["id"] or again.get("status") != "draft" \
                or prefs.get("output_grant") != "od_" + "ef" * 16 or prefs.get("output_display_name") != "clips" \
                or prefs.get("graph_grant") != "ag_" + "11" * 16 or prefs.get("graph_display_name") != "graph.json" \
                or "/" in (prefs.get("graph_display_name") or ""):
            comfy_poc.fail(f"重启后任务或偏好丢了：{again} {prefs}")
    finally:
        video_tasks.reset_for_tests()
        sandbox.DATA_DIR = saved
        shutil.rmtree(root, ignore_errors=True)
    print("video tasks survive reload ok")


def _scene_graph() -> dict:
    """一份能注入的最小 API 图。"""
    return {
        "h3": {
            "class_type": "MiniMaxH3Director",
            "inputs": {
                "duration": 1, "frame_rate": 8, "prompt": "old", "width": 8, "height": 8,
                "builder_state": json.dumps({"duration": 1, "simple_prompt": "old"}),
                "timeline_data": json.dumps({
                    "resolution": "auto", "resolved_prompt": "old",
                    "builder_state": {"duration": 1, "simple_prompt": "old"},
                    "continuity": {"continuation_prompt": "old"},
                    "items": [{"id": "image-1", "value": "old.png", "duration": 2}],
                }),
            },
        },
        "seed": {"class_type": "DaSiWa_SeedControl", "inputs": {
            "seed_value": 3, "seed_control_state": json.dumps({"mode": "random", "last_seed": 3}),
        }},
    }


def _check_scene_video_waits_past_slice() -> None:
    """场景视频越过 600 秒等待段后仍等 Comfy 结束，不把还在跑的任务标成失败。"""
    import shutil
    import tempfile
    import time

    from services.tools import sandbox, video_run, video_tasks

    root = tempfile.mkdtemp(prefix="sv-wait-")
    saved = sandbox.DATA_DIR
    sandbox.DATA_DIR = root
    video_tasks.reset_for_tests()
    video_run.reset_for_tests()
    try:
        out = os.path.join(root, "out")
        os.makedirs(out)
        task = video_tasks.create("sv_wait", {
            "image_handles": ["ver_" + "ab" * 16],
            "segment_handle": "vs_" + "cd" * 16,
            "fps": 24,
            "duration_sec": 5,
        })
        task_id = task["id"]
        clock = {"calls": [], "cancel": 0, "active_status": [], "active_progress": []}

        class _Late:
            def upload_image(self, path):
                return "ref-a.png"

            def submit(self, prompt):
                return "pid-late"

            def queued(self, prompt_id):
                return prompt_id == "pid-late" and len(clock["calls"]) < 3

            def running(self, prompt_id):
                return prompt_id == "pid-late" and len(clock["calls"]) < 3

            def cancel(self, prompt_id, interrupt=True):
                clock["cancel"] += 1

            def wait(self, prompt_id, timeout, on_event=None):
                clock["calls"].append(timeout)
                if on_event:
                    on_event({"type": "progress", "percent": 15 * len(clock["calls"])})
                view = video_tasks.get("sv_wait", task_id)
                clock["active_status"].append(view.get("status"))
                clock["active_progress"].append(view.get("progress_percent"))
                if len(clock["calls"]) < 3:
                    raise comfy_client.ComfyFailure(
                        f"等待超时（{timeout} 秒）。视频和图片使用各自的超时，这次没有拿到输出。",
                        None,
                        prompt_id,
                    )
                return {"outputs": {"9": {"videos": [{"filename": "late.mp4", "type": "output"}]}}}

            def download(self, item, output_dir):
                dest = os.path.join(output_dir, item["filename"])
                with open(dest, "wb") as handle:
                    handle.write(b"late-video")
                return dest

        video_run.set_base_override("http://127.0.0.1:9")
        video_run.set_client_factory(lambda _base: _Late())
        started = time.monotonic()
        video_run.start({
            "owner": "sv_wait",
            "id": task_id,
            "graph": _scene_graph(),
            "images": [{"bytes": b"png", "width": 600, "height": 900}],
            "prompt": "fixture-line",
            "duration": 5,
            "frame_rate": 24,
            "display_name": "<咖啡店 01> 5秒 24帧",
            "output_dir": out,
            "seed": 7,
            "base": "http://127.0.0.1:9",
        })
        video_run.wait_background()
        elapsed = time.monotonic() - started
        finished = video_tasks.get("sv_wait", task_id)
        product = os.path.join(out, "咖啡店 01 5秒 24帧.mp4")
        if elapsed >= 5 or clock["calls"] != [600, 600, 600] or clock["cancel"] \
                or clock["active_status"] != ["running", "running", "running"] \
                or clock["active_progress"] != [15, 30, 45] \
                or finished.get("status") != "done" \
                or not os.path.isfile(product) or open(product, "rb").read() != b"late-video":
            comfy_poc.fail(
                f"越过等待段后任务不该失败：elapsed={elapsed:.2f} calls={clock['calls']} "
                f"cancel={clock['cancel']} status={clock['active_status']} "
                f"progress={clock['active_progress']} final={finished.get('status')} "
                f"files={os.listdir(out)}"
            )

        erred = video_tasks.create("sv_wait", {
            "image_handles": ["ver_" + "ab" * 16],
            "segment_handle": "vs_" + "cd" * 16,
            "fps": 24,
            "duration_sec": 5,
        })

        class _Broken:
            def upload_image(self, path):
                return "ref-a.png"

            def submit(self, prompt):
                return "pid-err"

            def queued(self, prompt_id):
                return True

            def running(self, prompt_id):
                return True

            def cancel(self, prompt_id, interrupt=True):
                clock["cancel"] += 1

            def wait(self, prompt_id, timeout, on_event=None):
                raise comfy_client.ComfyFailure("ComfyUI 执行失败。", {"status_str": "error"}, prompt_id)

        video_run.set_client_factory(lambda _base: _Broken())
        video_run.start({
            "owner": "sv_wait",
            "id": erred["id"],
            "graph": _scene_graph(),
            "images": [{"bytes": b"png", "width": 600, "height": 900}],
            "prompt": "fixture-line",
            "duration": 5,
            "frame_rate": 24,
            "display_name": "<咖啡店 01> 5秒 24帧",
            "output_dir": out,
            "seed": 8,
            "base": "http://127.0.0.1:9",
        })
        video_run.wait_background()
        if video_tasks.get("sv_wait", erred["id"]).get("status") != "failed" or clock["cancel"]:
            comfy_poc.fail("Comfy 执行失败仍应标失败，且不取消任务")

        idle = video_tasks.create("sv_wait", {
            "image_handles": ["ver_" + "ab" * 16],
            "segment_handle": "vs_" + "cd" * 16,
            "fps": 24,
            "duration_sec": 5,
        })

        class _Gone:
            def upload_image(self, path):
                return "ref-a.png"

            def submit(self, prompt):
                return "pid-gone"

            def queued(self, prompt_id):
                return False

            def running(self, prompt_id):
                return False

            def cancel(self, prompt_id, interrupt=True):
                clock["cancel"] += 1

            def wait(self, prompt_id, timeout, on_event=None):
                raise comfy_client.ComfyFailure(
                    f"等待超时（{timeout} 秒）。视频和图片使用各自的超时，这次没有拿到输出。",
                    None,
                    prompt_id,
                )

        video_run.set_client_factory(lambda _base: _Gone())
        video_run.start({
            "owner": "sv_wait",
            "id": idle["id"],
            "graph": _scene_graph(),
            "images": [{"bytes": b"png", "width": 600, "height": 900}],
            "prompt": "fixture-line",
            "duration": 5,
            "frame_rate": 24,
            "display_name": "<咖啡店 01> 5秒 24帧",
            "output_dir": out,
            "seed": 9,
            "base": "http://127.0.0.1:9",
        })
        video_run.wait_background()
        if video_tasks.get("sv_wait", idle["id"]).get("status") != "failed" or clock["cancel"]:
            comfy_poc.fail("队列里已经没有的超时仍应失败，且不取消 Comfy")
    finally:
        video_run.reset_for_tests()
        video_tasks.reset_for_tests()
        sandbox.DATA_DIR = saved
        shutil.rmtree(root, ignore_errors=True)
    print("scene video waits past slice ok")


def _check_generation_timing() -> None:
    """生成耗时从真正开始记到结束。旧任务没有时间时仍能读，也不补时间。"""
    import shutil
    import stat
    import tempfile

    from services.tools import sandbox, tela_run, video_run, video_tasks

    root = tempfile.mkdtemp(prefix="vt-timing-")
    saved = sandbox.DATA_DIR
    sandbox.DATA_DIR = root
    video_tasks.reset_for_tests()
    video_run.reset_for_tests()
    tela_run.reset_for_tests()
    box = {"now": 1_700_000_000}
    video_tasks.set_clock_for_tests(lambda: box["now"])
    try:
        owner = "timing_tool"
        draft = video_tasks.create(owner, {
            "image_handles": ["ver_" + "ab" * 16],
            "segment_handle": "vs_" + "cd" * 16,
            "fps": 24,
            "duration_sec": 5,
        })
        if draft.get("generation_timing") != "none" or "generation_elapsed_sec" in draft \
                or "generation_started_at" in draft:
            comfy_poc.fail(f"还没开始的任务不该有耗时：{draft}")
        video_tasks.enqueue(owner, draft["id"])
        queued = video_tasks.get(owner, draft["id"])
        if queued.get("generation_timing") != "none" or "generation_elapsed_sec" in queued:
            comfy_poc.fail(f"排队中的任务不该有耗时：{queued}")

        video_tasks.mark_status(owner, draft["id"], "running", progress=0)
        box["now"] = 1_700_000_030
        video_tasks.mark_status(owner, draft["id"], "running", progress=40)
        running = video_tasks.get(owner, draft["id"])
        if running.get("generation_timing") != "running" or running.get("generation_started_at") != 1_700_000_000 \
                or running.get("generation_elapsed_sec") != 30 or running.get("progress_percent") != 40 \
                or "generation_finished_at" in running or running.get("duration_sec") != 5:
            comfy_poc.fail(f"生成中的耗时没有按开始时间往前走：{running}")
        box["now"] = 1_700_000_427
        video_tasks.mark_status(owner, draft["id"], "done")
        done = video_tasks.get(owner, draft["id"])
        if done.get("generation_timing") != "recorded" or done.get("generation_started_at") != 1_700_000_000 \
                or done.get("generation_finished_at") != 1_700_000_427 or done.get("generation_elapsed_sec") != 427 \
                or done.get("duration_sec") != 5 or done.get("progress_percent") is not None:
            comfy_poc.fail(f"完成后的耗时应该是墙钟差，不是片长：{done}")
        video_tasks.reset_for_tests()
        video_tasks.set_clock_for_tests(lambda: box["now"])
        reloaded = video_tasks.get(owner, draft["id"])
        if reloaded.get("generation_elapsed_sec") != 427 or reloaded.get("generation_started_at") != 1_700_000_000:
            comfy_poc.fail(f"重启后耗时丢了：{reloaded}")
        stored = json.load(open(os.path.join(root, "video_tasks.json"), encoding="utf-8"))
        saved_row = next(item for item in stored["tasks"] if item.get("id") == draft["id"])
        if "generation_elapsed_sec" in saved_row or "generation_timing" in saved_row \
                or saved_row.get("generation_finished_at") != 1_700_000_427:
            comfy_poc.fail(f"任务文件应该只留开始和结束，不留派生耗时：{saved_row}")

        again = video_tasks.enqueue(owner, draft["id"])
        cleared = again["tasks"][0]
        if cleared.get("status") != "queued" or cleared.get("generation_timing") != "none" \
                or "generation_elapsed_sec" in cleared or "generation_started_at" in cleared:
            comfy_poc.fail(f"重新排队后不该还带着上一次的耗时：{cleared}")
        box["now"] = 1_800_000_000
        video_tasks.mark_status(owner, draft["id"], "running", progress=1)
        box["now"] = 1_800_000_009
        video_tasks.mark_status(owner, draft["id"], "failed", error_code="request_invalid")
        failed_run = video_tasks.get(owner, draft["id"])
        if failed_run.get("generation_timing") != "recorded" or failed_run.get("generation_elapsed_sec") != 9 \
                or failed_run.get("generation_started_at") != 1_800_000_000 \
                or failed_run.get("failure_reason") != "request_invalid":
            comfy_poc.fail(f"生成开始后失败仍要记下结束时间：{failed_run}")

        early = video_tasks.create(owner, {
            "image_handles": ["ver_" + "ab" * 16],
            "segment_handle": "vs_" + "cd" * 16,
            "fps": 24,
            "duration_sec": 5,
        })
        video_tasks.enqueue(owner, early["id"])
        video_tasks.mark_status(owner, early["id"], "failed", error_code="pack_not_director")
        early_view = video_tasks.get(owner, early["id"])
        early_stored = json.load(open(os.path.join(root, "video_tasks.json"), encoding="utf-8"))
        early_row = next(item for item in early_stored["tasks"] if item.get("id") == early["id"])
        if early_view.get("generation_timing") != "unrecorded" or "generation_elapsed_sec" in early_view \
                or "generation_started_at" in early_view or "generation_started_at" in early_row:
            comfy_poc.fail(f"还没开始就失败不该补时间：{early_view} {early_row}")

        old_done = "vt_" + "11" * 16
        old_failed = "vt_" + "22" * 16
        payload = {
            "schema": "mas.video_task/1",
            "tasks": early_stored["tasks"] + [
                {
                    "id": old_done, "owner": owner, "status": "done", "backend": "comfyui",
                    "image_handles": ["ver_" + "ab" * 16], "segment_handle": "vs_" + "cd" * 16,
                    "fps": 24, "duration_sec": 8,
                },
                {
                    "id": old_failed, "owner": owner, "status": "failed", "backend": "tela_video",
                    "image_handles": ["ver_" + "ab" * 16], "segment_handle": "vs_" + "cd" * 16,
                    "fps": 24, "duration_sec": 8, "error_code": "tela_failed", "failure_reason": "tela_failed",
                    "generation_started_at": True,
                },
            ],
        }
        with open(os.path.join(root, "video_tasks.json"), "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
        video_tasks.reset_for_tests()
        video_tasks.set_clock_for_tests(lambda: box["now"])
        box["now"] = 1_900_000_000
        old_view = video_tasks.get(owner, old_done)
        old_fail = video_tasks.get(owner, old_failed)
        if old_view.get("status") != "done" or old_view.get("duration_sec") != 8 \
                or old_view.get("generation_timing") != "unrecorded" or "generation_elapsed_sec" in old_view \
                or "generation_started_at" in old_view or "generation_finished_at" in old_view:
            comfy_poc.fail(f"没有时间的旧任务应该仍能读，并标成未记录：{old_view}")
        if old_fail.get("generation_timing") != "unrecorded" or old_fail.get("failure_reason") != "tela_failed" \
                or "generation_started_at" in old_fail:
            comfy_poc.fail(f"坏掉的时间不能当成已经记录：{old_fail}")
        reread = json.load(open(os.path.join(root, "video_tasks.json"), encoding="utf-8"))
        reread_done = next(item for item in reread["tasks"] if item.get("id") == old_done)
        if "generation_started_at" in reread_done or "generation_finished_at" in reread_done:
            comfy_poc.fail(f"读取旧任务时补写了时间：{reread_done}")
        listed = video_tasks.list_tasks(owner)
        if not any(item.get("id") == old_done and item.get("generation_timing") == "unrecorded" for item in listed["tasks"]):
            comfy_poc.fail(f"任务列表没有把未记录交给面板：{listed}")

        spec = video_tasks._normalize_tela({
            "image_handles": ["ver_" + "ab" * 16],
            "image_ratings": ["general"],
            "segment_handle": "vs_" + "cd" * 16,
            "segment_rating": "general",
            "output_grant": "od_" + "ef" * 16,
            "duration_sec": 8,
            "fps": 24,
            "size": "672x992",
            "steps": 20,
            "seed": 1,
            "backend": "tela_video",
            "status": "done",
            "generation_started_at": 1000,
            "generation_finished_at": 1427,
            "generation_elapsed_sec": 427,
            "generation_timing": "recorded",
        }, task=True)
        if "generation_started_at" in spec or spec.get("duration_sec") != 8:
            comfy_poc.fail(f"更新 tela 任务不该收下调用方写来的耗时：{spec}")

        out = os.path.join(root, "out")
        os.makedirs(out)
        box["now"] = 2_000_000_000
        comfy_task = video_tasks.create(owner, {
            "image_handles": ["ver_" + "ab" * 16],
            "segment_handle": "vs_" + "cd" * 16,
            "fps": 24,
            "duration_sec": 5,
            "backend": "comfyui",
        })
        observed = {}

        class _Comfy:
            def upload_image(self, path):
                return "ref-a.png"

            def submit(self, prompt):
                return "pid-timing"

            def wait(self, prompt_id, timeout, on_event=None):
                if on_event:
                    on_event({"type": "progress", "percent": 40})
                observed["during"] = video_tasks.get(owner, comfy_task["id"])
                box["now"] = 2_000_000_080
                return {"outputs": {"9": {"videos": [{"filename": "made.mp4", "type": "output"}]}}}

            def download(self, item, output_dir):
                dest = os.path.join(output_dir, item["filename"])
                with open(dest, "wb") as handle:
                    handle.write(b"video-bytes")
                return dest

        video_run.set_base_override("http://127.0.0.1:9")
        video_run.set_client_factory(lambda _base: _Comfy())
        video_run.start({
            "owner": owner,
            "id": comfy_task["id"],
            "graph": _scene_graph(),
            "images": [{"bytes": b"png", "width": 640, "height": 480}],
            "prompt": "fixture-line",
            "duration": 5,
            "frame_rate": 24,
            "display_name": "clip",
            "output_dir": out,
            "seed": 7,
            "base": "http://127.0.0.1:9",
        })
        video_run.wait_background()
        comfy_done = video_tasks.get(owner, comfy_task["id"])
        during = observed.get("during") or {}
        if during.get("status") != "running" or during.get("generation_timing") != "running" \
                or during.get("generation_started_at") != 2_000_000_000 or during.get("generation_elapsed_sec") != 0 \
                or "generation_finished_at" in during or during.get("progress_percent") != 40:
            comfy_poc.fail(f"Comfy 生成中没有从提交时开始记耗时：{during}")
        if comfy_done.get("status") != "done" or comfy_done.get("backend") != "comfyui" \
                or comfy_done.get("generation_timing") != "recorded" \
                or comfy_done.get("generation_started_at") != 2_000_000_000 \
                or comfy_done.get("generation_finished_at") != 2_000_000_080 \
                or comfy_done.get("generation_elapsed_sec") != 80 or comfy_done.get("duration_sec") != 5 \
                or out in json.dumps(comfy_done):
            comfy_poc.fail(f"Comfy 完成后的耗时不对：{comfy_done}")

        upload_task = video_tasks.create(owner, {
            "image_handles": ["ver_" + "ab" * 16],
            "segment_handle": "vs_" + "cd" * 16,
            "fps": 24,
            "duration_sec": 5,
            "backend": "comfyui",
        })

        class _UploadBoom:
            def upload_image(self, path):
                raise RuntimeError("upload failed")

        video_run.set_client_factory(lambda _base: _UploadBoom())
        video_run.start({
            "owner": owner, "id": upload_task["id"], "graph": _scene_graph(),
            "images": [{"bytes": b"png", "width": 640, "height": 480}],
            "prompt": "fixture-line", "duration": 5, "frame_rate": 24,
            "display_name": "clip", "output_dir": out, "seed": 8, "base": "http://127.0.0.1:9",
        })
        video_run.wait_background()
        upload_view = video_tasks.get(owner, upload_task["id"])
        if upload_view.get("status") != "failed" or upload_view.get("generation_timing") != "unrecorded" \
                or "generation_elapsed_sec" in upload_view:
            comfy_poc.fail(f"还没提交到 Comfy 就失败不该有耗时：{upload_view}")

        broken_task = video_tasks.create(owner, {
            "image_handles": ["ver_" + "ab" * 16],
            "segment_handle": "vs_" + "cd" * 16,
            "fps": 24,
            "duration_sec": 5,
            "backend": "comfyui",
        })
        box["now"] = 2_100_000_000

        class _Broken:
            def upload_image(self, path):
                return "ref-a.png"

            def submit(self, prompt):
                return "pid-broken"

            def wait(self, prompt_id, timeout, on_event=None):
                box["now"] = 2_100_000_050
                raise comfy_client.ComfyFailure("ComfyUI 执行失败。", {"status_str": "error"}, prompt_id)

        video_run.set_client_factory(lambda _base: _Broken())
        video_run.start({
            "owner": owner, "id": broken_task["id"], "graph": _scene_graph(),
            "images": [{"bytes": b"png", "width": 640, "height": 480}],
            "prompt": "fixture-line", "duration": 5, "frame_rate": 24,
            "display_name": "clip", "output_dir": out, "seed": 9, "base": "http://127.0.0.1:9",
        })
        video_run.wait_background()
        broken_view = video_tasks.get(owner, broken_task["id"])
        if broken_view.get("status") != "failed" or broken_view.get("generation_timing") != "recorded" \
                or broken_view.get("generation_elapsed_sec") != 50 \
                or broken_view.get("generation_started_at") != 2_100_000_000:
            comfy_poc.fail(f"Comfy 开始后失败没有记下耗时：{broken_view}")

        tela_out = os.path.join(root, "tela-out.mp4")
        tela_dir = os.path.join(root, "tela-tmp")
        os.makedirs(tela_dir)
        exe = os.path.join(root, "tela-ok")
        with open(exe, "w", encoding="utf-8") as handle:
            handle.write(
                "#!/usr/bin/env python3\n"
                "import sys\n"
                "out = sys.argv[sys.argv.index('-o') + 1]\n"
                "open(out, 'wb').write(b'fake-mp4')\n"
                "print('progress 40', flush=True)\n"
            )
        os.chmod(exe, os.stat(exe).st_mode | stat.S_IEXEC)
        fail_exe = os.path.join(root, "tela-fail")
        with open(fail_exe, "w", encoding="utf-8") as handle:
            handle.write("#!/usr/bin/env python3\nimport sys\nsys.exit(1)\n")
        os.chmod(fail_exe, os.stat(fail_exe).st_mode | stat.S_IEXEC)
        tela_task = video_tasks.create(owner, {
            "image_handles": ["ver_" + "ab" * 16],
            "segment_handle": "vs_" + "cd" * 16,
            "fps": 24,
            "duration_sec": 8,
        })
        def tick():
            box["now"] += 10
            return box["now"]

        video_tasks.set_clock_for_tests(tick)
        box["now"] = 2_200_000_000
        tela_run.start({
            "owner": owner,
            "id": tela_task["id"],
            "argv": [exe, "-o", tela_out],
            "env": os.environ.copy(),
            "folder": tela_dir,
            "output_path": tela_out,
            "output_name": "made.mp4",
        })
        tela_run.wait_background()
        tela_done = video_tasks.get(owner, tela_task["id"])
        if tela_done.get("status") != "done" or tela_done.get("generation_timing") != "recorded" \
                or tela_done.get("generation_started_at") != 2_200_000_010 \
                or tela_done.get("generation_finished_at") != 2_200_000_020 \
                or tela_done.get("generation_elapsed_sec") != 10 or tela_done.get("duration_sec") != 8 \
                or not os.path.isfile(tela_out) or root in json.dumps(tela_done):
            comfy_poc.fail(f"tela 完成后的耗时不对：{tela_done}")

        tela_fail = video_tasks.create(owner, {
            "image_handles": ["ver_" + "ab" * 16],
            "segment_handle": "vs_" + "cd" * 16,
            "fps": 24,
            "duration_sec": 8,
        })
        fail_dir = os.path.join(root, "tela-fail-tmp")
        os.makedirs(fail_dir)
        box["now"] = 2_300_000_000
        tela_run.start({
            "owner": owner,
            "id": tela_fail["id"],
            "argv": [fail_exe],
            "env": os.environ.copy(),
            "folder": fail_dir,
            "output_path": os.path.join(root, "missing.mp4"),
            "output_name": "missing.mp4",
        })
        tela_run.wait_background()
        tela_failed = video_tasks.get(owner, tela_fail["id"])
        if tela_failed.get("status") != "failed" or tela_failed.get("failure_reason") != "tela_failed" \
                or tela_failed.get("generation_timing") != "recorded" \
                or tela_failed.get("generation_started_at") != 2_300_000_010 \
                or tela_failed.get("generation_finished_at") != 2_300_000_020 \
                or tela_failed.get("generation_elapsed_sec") != 10:
            comfy_poc.fail(f"tela 开始后失败没有记下耗时：{tela_failed}")
    finally:
        video_run.reset_for_tests()
        tela_run.reset_for_tests()
        video_tasks.reset_for_tests()
        sandbox.DATA_DIR = saved
        shutil.rmtree(root, ignore_errors=True)
    print("generation timing ok")


def _check_tela_sampling_progress() -> None:
    """tela 的采样 HUD 在非终端上也能变成进度条和 step N/M。原文不进任务视图。"""
    import shutil
    import stat
    import tempfile
    import time

    from apps.web import server
    from services.tools import sandbox, tela_run, video_tasks
    from services.tools.video_host import TELA_QUANT

    hud = (
        "\x1b[15A\r\x1b[38;2;180;180;180mstep 3/20\x1b[0m   "
        "SECRETPATH\\ckpt.safetensors  D:/out/clip.mp4\x1b[K\n"
        "12/50 blocks\n"
        "1.2 s/step\n"
        "done 20/20\n"
        "\x1b[0mstep 8/20\x1b[0m   SECRETPATH\\ckpt.safetensors clip.mp4\n"
    )
    if tela_run._sampling_step(hud.encode("utf-8")) != (8, 20):
        comfy_poc.fail("HUD 里最后一次 step N/M 没有被取出来")
    for raw in (b"12/50 blocks\n", b"1.2 s/step\n", b"done 20/20\n", b"step 0/20\n", b"step 21/20\n", b"step 8/0\n"):
        if tela_run._sampling_step(raw) is not None:
            comfy_poc.fail(f"不该把这段当成采样步：{raw!r}")
    if tela_run._sampling_step("noise step 4/20 then step 19/20 SECRETPATH".encode("utf-8")) != (19, 20):
        comfy_poc.fail("同一段里应该留下最后一次 step N/M")

    argv = tela_run.build_argv(
        {"size": "672x992", "frame_count": 192, "steps": 20, "seed": 1},
        {"executable": "tela", "checkpoint": "ckpt", "text_encoder": "text", "ffmpeg": "ffmpeg"},
        prompt_file="prompt.txt", ref_files=["ref.png"], output_path="out.mp4",
    )
    if argv.count("--quant") != 1 or argv[argv.index("--quant") + 1] != TELA_QUANT \
            or TELA_QUANT != "dit=asym_w4a8:int8" or argv.count("--preview") != 1 \
            or argv[argv.index("--preview") + 1] != "on" or "serve" in argv:
        comfy_poc.fail(f"render 参数没有在保持 Phase 1 的同时打开 HUD：{argv}")
    route = open(server.__file__, encoding="utf-8").read()
    if "def _video_task_status_route" not in route or "video_tasks.list_tasks(name)" not in route:
        comfy_poc.fail("任务状态接口不再返回公开任务视图")

    root = tempfile.mkdtemp(prefix="tela-step-")
    saved = sandbox.DATA_DIR
    sandbox.DATA_DIR = root
    video_tasks.reset_for_tests()
    tela_run.reset_for_tests()
    go = os.path.join(root, "go")
    out = os.path.join(root, "clip.mp4")
    try:
        exe = os.path.join(root, "tela-hud")
        with open(exe, "w", encoding="utf-8") as handle:
            handle.write(
                "#!/usr/bin/env python3\n"
                "import os, sys, time\n"
                "sys.stderr.write(" + repr(hud) + ")\n"
                "sys.stderr.flush()\n"
                "go = sys.argv[sys.argv.index('--go') + 1]\n"
                "out = sys.argv[sys.argv.index('-o') + 1]\n"
                "deadline = time.time() + 4\n"
                "while time.time() < deadline and not os.path.exists(go):\n"
                "    time.sleep(0.05)\n"
                "open(out, 'wb').write(b'fake-mp4')\n"
            )
        os.chmod(exe, os.stat(exe).st_mode | stat.S_IEXEC)
        task = video_tasks.create("step_tool", {
            "image_handles": ["ver_" + "ab" * 16],
            "segment_handle": "vs_" + "cd" * 16,
            "fps": 24,
            "duration_sec": 8,
        })
        folder = os.path.join(root, "tmp")
        os.makedirs(folder)
        tela_run.start({
            "owner": "step_tool",
            "id": task["id"],
            "argv": [exe, "--go", go, "-o", out],
            "env": os.environ.copy(),
            "folder": folder,
            "output_path": out,
            "output_name": "clip.mp4",
        })
        seen = None
        deadline = time.time() + 4
        while time.time() < deadline:
            view = video_tasks.get("step_tool", task["id"])
            if view.get("generation_step") == 8:
                seen = view
                break
            time.sleep(0.05)
        listed = video_tasks.list_tasks("step_tool")
        listed_row = next(item for item in listed["tasks"] if item.get("id") == task["id"])
        stored = open(os.path.join(root, "video_tasks.json"), encoding="utf-8").read()
        if seen is None or seen.get("status") != "running" or seen.get("progress_percent") != 40 \
                or seen.get("generation_steps") != 20 or listed_row.get("generation_step") != 8 \
                or listed_row.get("generation_steps") != 20 or listed_row.get("progress_percent") != 40 \
                or "SECRETPATH" in json.dumps(seen) or "SECRETPATH" in json.dumps(listed_row) \
                or "SECRETPATH" in stored or "clip.mp4" in json.dumps(seen) or seen.get("steps") == 8:
            comfy_poc.fail(f"生成中的公开视图没有 step 8/20：{seen}")
        if (task["id"], 40) not in tela_run.progress_events() or (task["id"], 15) not in tela_run.progress_events():
            comfy_poc.fail(f"步数没有换成百分比：{tela_run.progress_events()}")
    finally:
        try:
            open(go, "w", encoding="utf-8").write("1")
        except OSError:
            pass
        tela_run.reset_for_tests()
        finished = video_tasks.get("step_tool", task["id"]) if "task" in dir() else {}
        if finished:
            done_text = json.dumps(finished)
            if finished.get("status") != "done" or finished.get("progress_percent") is not None \
                    or "generation_step" in finished or "generation_steps" in finished \
                    or "SECRETPATH" in done_text:
                video_tasks.reset_for_tests()
                sandbox.DATA_DIR = saved
                shutil.rmtree(root, ignore_errors=True)
                comfy_poc.fail(f"结束后不该再带采样步或 HUD 原文：{finished}")
        video_tasks.reset_for_tests()
        sandbox.DATA_DIR = saved
        shutil.rmtree(root, ignore_errors=True)
    print("tela sampling progress ok")


def _check_issue_154() -> None:
    """批量出图排队、记住的输出目录、history 发现、剧本分组和成片预览。"""
    import shutil
    import tempfile

    from services.tools import host_choice, output_grant, protocol, sandbox, video_run, video_tasks

    static = os.path.join(os.path.dirname(__file__), "..", "..", "apps", "web", "static")
    panels_js = open(os.path.join(static, "panels.js"), encoding="utf-8").read()
    app_js = open(os.path.join(static, "app.js"), encoding="utf-8").read()
    if "enqueueForm" not in app_js or "holdsPanel" not in app_js or "if (holdsPanel()) return" not in app_js:
        comfy_poc.fail("出图没有排队，或出图期间仍会因 tool.panel 拆掉面板")
    if 'throw new Error("这一轮还没结束，等它结束再出图。")' in panels_js:
        comfy_poc.fail("面板连续 api.run 仍会立刻失败")
    if "replace === true" not in panels_js or "read_task_prefs" not in panels_js:
        comfy_poc.fail("打开面板时没有复用记住的输出目录")

    version_id = "ver_" + "ab" * 16
    scene_id = "sc_" + "cd" * 16
    script_id = "sp_" + "ef" * 16
    other_scene = "sc_" + "12" * 16
    library = {
        "schema": "keyframe_manager.library/1",
        "scene_ids": [scene_id, other_scene],
        "script_ids": [script_id],
        "scripts": {
            script_id: {
                "title": "第一集",
                "description": "这段描述不能进参考图",
                "scene_ids": [scene_id, scene_id],
            },
        },
        "scenes": {
            scene_id: {"title": "咖啡店", "keyframe_ids": ["kf1"]},
            other_scene: {"title": "雨夜", "keyframe_ids": []},
        },
        "keyframes": {"kf1": {"active_version_id": version_id, "picture_name": "门口"}},
        "versions": {
            version_id: {
                "id": version_id,
                "status": "generated",
                "image": {
                    "blob": "blobs/" + "11" * 32 + ".png",
                    "sha256": "11" * 32,
                    "width": 8,
                    "height": 8,
                },
            },
        },
    }
    rows = [row for _scene, _frame, _version, row in protocol._iter_images(library, None)]
    view = protocol.sandbox_result("list_referable_images", {"images": rows})
    image = view["images"][0]
    dumped = json.dumps(view, ensure_ascii=False)
    if image.get("scene_title") != "咖啡店" or image.get("scripts") != [{"id": script_id, "title": "第一集"}] \
            or "描述不能进参考图" in dumped or "scene_ids" in dumped:
        comfy_poc.fail(f"参考图没有按剧本和场景分组：{view}")

    hidden = os.path.join(tempfile.mkdtemp(prefix="comfy-out-"), "secret.mp4")
    os.makedirs(os.path.dirname(hidden), exist_ok=True)
    with open(hidden, "wb") as handle:
        handle.write(b"disk-only")
    empty = {"outputs": {}, "status": {"status_str": "success", "completed": True, "messages": []}}
    if video_run.history_products(empty):
        comfy_poc.fail("空 history 不该发现成品")
    planted = tempfile.mkdtemp(prefix="grant-empty-")
    try:
        video_run._copy_history_product(object(), empty, planted, "文案 24帧")
    except Exception as exc:
        if getattr(exc, "code", None) != "request_invalid" or os.listdir(planted):
            comfy_poc.fail(f"找不到成品时不该落文件：{exc} {os.listdir(planted)}")
    else:
        comfy_poc.fail("空 history 不该拷贝成功")
    if open(hidden, "rb").read() != b"disk-only":
        comfy_poc.fail("失败关闭时改了 Comfy 目录里的文件")

    entry = {
        "outputs": {
            "9": {
                "images": [{"filename": "frame.png", "type": "output"}],
                "ui": {"gifs": [{"filename": hidden, "subfolder": "", "type": "output"}]},
            },
        },
        "status": {"status_str": "success", "completed": True, "messages": [
            ["executed", {"node": "3", "output": {"video": {"filename": "side.webm", "type": "output"}}}],
        ]},
    }
    products = video_run.history_products(entry)
    names = [item["filename"] for item in products]
    if names[0] != "secret.mp4" or hidden in json.dumps(products) or "frame.png" not in names:
        comfy_poc.fail(f"history 没有优先视频，或留下了路径：{products}")
    seen = {}

    class _Client:
        def download(self, item, output_dir):
            seen["item"] = dict(item)
            dest = os.path.join(output_dir, item["filename"])
            with open(dest, "wb") as handle:
                handle.write(b"via-view")
            return dest

    grant_dir = tempfile.mkdtemp(prefix="grant-video-")
    copied = video_run._copy_history_product(_Client(), entry, grant_dir, "<咖啡店 01> 5秒 24帧")
    if copied != "咖啡店 01 5秒 24帧.mp4" or seen["item"]["filename"] != "secret.mp4" \
            or open(os.path.join(grant_dir, copied), "rb").read() != b"via-view" \
            or open(hidden, "rb").read() != b"disk-only":
        comfy_poc.fail(f"成品没有经 /view 拷进授权目录：{copied} {seen}")

    root = tempfile.mkdtemp(prefix="issue-154-")
    saved = sandbox.DATA_DIR
    try:
        sandbox.DATA_DIR = root
        out = os.path.join(root, "clips")
        os.makedirs(out)
        store = output_grant.grants(os.path.join(root, "host_grants"))
        # grants() 无参时用 DATA_DIR。这里用同一份。
        store = output_grant.grants()
        handle_id = store.grant_directory(out)
        video_tasks.remember_pref("output", handle_id, "clips")
        opened = []

        def _boom(_kind):
            opened.append(_kind)
            return out

        host_choice.reset_for_tests()
        host_choice.set_opener(_boom)
        reused = host_choice.choose("pick_output_directory", reuse=True)
        if opened or reused.get("display_name") != "clips" or "path" in reused or out in json.dumps(reused):
            comfy_poc.fail(f"已有输出授权仍弹出选择：{opened} {reused}")
        host_choice.choose("pick_output_directory", reuse=False)
        if opened != ["pick_output_directory"]:
            comfy_poc.fail("replace 时没有打开选择")

        video_tasks.reset_for_tests()
        task = video_tasks.create("preview_tool", {
            "image_handles": [version_id],
            "segment_handle": "vs_" + "ab" * 16,
            "fps": 24,
            "duration_sec": 5,
            "output_grant": handle_id,
        })
        video_tasks.mark_status("preview_tool", task["id"], "running", progress=40)
        running = video_tasks.get("preview_tool", task["id"])
        if running.get("progress_percent") != 40:
            comfy_poc.fail(f"生成中没有 progress_percent：{running}")
        try:
            video_tasks.task_preview("preview_tool", task["id"])
        except Exception as exc:
            if getattr(exc, "code", None) != "preview_unavailable":
                comfy_poc.fail(f"未完成任务不该预览：{exc}")
        else:
            comfy_poc.fail("未完成任务给出了预览")
        with open(os.path.join(out, "clip.mp4"), "wb") as handle:
            handle.write(b"mp4-bytes")
        video_tasks.note_output_name("preview_tool", task["id"], "clip.mp4")
        video_tasks.mark_status("preview_tool", task["id"], "done")
        preview = video_tasks.task_preview("preview_tool", task["id"])
        public = video_tasks.get("preview_tool", task["id"])
        text = json.dumps({"preview": preview, "public": public}, ensure_ascii=False)
        if preview.get("preview") != "video" or preview.get("stream") is not True \
                or preview.get("media") != "video/mp4" or preview.get("bytes") != len(b"mp4-bytes") \
                or preview.get("stream_url") != "/api/tools/preview_tool/task-preview/" + task["id"] \
                or "data_url" in preview or "output_name" in public or "data_url" in public \
                or out in text or "clip.mp4" in json.dumps(public):
            comfy_poc.fail(f"成片预览带了路径或没有流式元数据：{text[:400]}")
        saved_has = protocol._has_resource
        protocol._has_resource = lambda _caller, kind: kind == "video_task_pack"
        try:
            fulfilled = protocol._fulfill_resource("preview_tool", {
                "kind": "video_task_pack", "op": "preview", "body": {"id": task["id"]},
            })
        finally:
            protocol._has_resource = saved_has
        if fulfilled.get("stream_url") != preview["stream_url"] or fulfilled.get("stream") is not True \
                or "path" in fulfilled or "data_url" in fulfilled:
            comfy_poc.fail(f"资源信封没有交回预览：{list(fulfilled)}")
        video_tasks.delete("preview_tool", task["id"])
        if not os.path.isfile(os.path.join(out, "clip.mp4")):
            comfy_poc.fail("删除任务时删掉了授权目录里的成品")
    finally:
        host_choice.reset_for_tests()
        video_tasks.reset_for_tests()
        video_run.reset_for_tests()
        sandbox.DATA_DIR = saved
        shutil.rmtree(root, ignore_errors=True)
        shutil.rmtree(os.path.dirname(hidden), ignore_errors=True)
        shutil.rmtree(planted, ignore_errors=True)
        shutil.rmtree(grant_dir, ignore_errors=True)
    print("issue 154 host ok")


def _check_tela_host() -> None:
    """宿主安装 issue 164 的两份清单，并在确认执行时为每条 tela 任务启动一次 render。"""
    import shutil
    import tempfile

    from services.tools import output_grant, packs, protocol, sandbox, tela_run, video_tasks
    from services.tools.video_host import TELA_QUANT, VideoError

    banned = "D:" + "\\tela"
    for module in (tela_run, video_tasks, protocol, packs):
        text = open(module.__file__, encoding="utf-8").read()
        if banned in text or "D:/tela" in text:
            comfy_poc.fail(f"{module.__name__} 写死了 tela 安装目录")
    comfy_host = {
        "queue": "shared_comfy", "queue_owner": "host", "submit_prompt": True,
        "resolves_pixels": True, "output": "granted_directory", "fixed_resolution": "768P",
        "inject_verified": True, "cancel": False,
    }
    if packs._host_execution_problems(comfy_host):
        comfy_poc.fail("原来的 Comfy host_execution 被 tela 字段校验带坏了")
    root = tempfile.mkdtemp(prefix="mas-tela-host-")
    data = os.path.join(root, "data")
    installed = os.path.join(root, "packs")
    os.makedirs(data)
    saved_packs = os.environ.get("MAS_TOOLPACKS_DIR")
    saved_data = sandbox.DATA_DIR
    saved_png = protocol.load_referable_png
    saved_text = protocol.load_segment_text
    secret_text = "copy-secret-body"
    secret_pixels = b"pixels-secret"
    ver = "ver_" + "ab" * 16
    vs = "vs_" + "cd" * 16
    try:
        os.environ["MAS_TOOLPACKS_DIR"] = installed
        sandbox.DATA_DIR = data
        video_tasks.reset_for_tests()
        tela_run.reset_for_tests()
        output_grant.clear_audit()
        _install_issue_164_packs(root)
        scene = packs.find("scene_video")
        tela = packs.find("tela_video")
        if scene is None or tela is None:
            comfy_poc.fail("scene_video 或 tela_video 没有装上")
        for pack in (scene, tela):
            perms = set(pack.grant_record().get("permissions") or [])
            if perms & {"network", "read_local_content", "write_files", "send_local_to_model"}:
                comfy_poc.fail(f"{pack.name} 的沙箱权限被打开了：{perms}")
        if scene.grant_record().get("protocol", {}).get("handoff_calls") != list(protocol.TELA_OPS):
            comfy_poc.fail(f"交接调用没有写入授权：{scene.grant_record()}")
        if tela.grant_record().get("library", {}).get("protocol_ops") != list(protocol.TELA_OPS):
            comfy_poc.fail(f"tela 的 protocol_ops 没有写入授权：{tela.grant_record()}")
        try:
            tela_run.locations()
        except VideoError as exc:
            if exc.code != "tela_unavailable" or banned in exc.message:
                comfy_poc.fail(f"缺少配置时不应该猜安装目录：{exc.code} {exc.message}")
        else:
            comfy_poc.fail("没有配置也解析出了 tela 路径")
        file_bin = os.path.join(root, "from-file-tela")
        with open(os.path.join(data, "tela.json"), "w", encoding="utf-8") as handle:
            json.dump({
                "schema": "mas.tela/1",
                "executable": file_bin,
                "checkpoint": os.path.join(root, "from-file-ckpt"),
                "text_encoder": os.path.join(root, "from-file-text"),
                "ffmpeg": os.path.join(root, "from-file-ffmpeg"),
            }, handle)
        if tela_run.locations()["executable"] != file_bin:
            comfy_poc.fail("没有读取数据目录里的 tela.json")
        env_bin = os.path.join(root, "from-env-tela")
        os.environ["MAS_TELA_BIN"] = env_bin
        if tela_run.locations()["executable"] != env_bin or tela_run.locations()["checkpoint"] != os.path.join(root, "from-file-ckpt"):
            comfy_poc.fail("环境变量没有盖过配置文件里的可执行文件")
        os.environ.pop("MAS_TELA_BIN", None)
        out_dir = os.path.join(root, "out")
        os.makedirs(out_dir)
        grant = output_grant.grants().grant_directory(out_dir)
        record_path = os.path.join(root, "record.json")
        exe = _write_fake_tela(root, "tela-ok", record_path, fail=False)
        fail_exe = _write_fake_tela(root, "tela-fail", record_path, fail=True)
        for name in ("checkpoint", "text-encoder", "ffmpeg"):
            with open(os.path.join(root, name), "wb") as handle:
                handle.write(b"weight")
        tela_run.set_locations_for_tests({
            "executable": exe,
            "checkpoint": os.path.join(root, "checkpoint"),
            "text_encoder": os.path.join(root, "text-encoder"),
            "ffmpeg": os.path.join(root, "ffmpeg"),
        })

        def fake_png(handle):
            if handle != ver:
                raise VideoError("images_not_ready", "所选图片尚未全部就绪。")
            return secret_pixels, 32, 32

        def fake_text(handle):
            if handle != vs:
                raise VideoError("request_invalid", "没有可用的视频文案。")
            return secret_text

        protocol.load_referable_png = fake_png
        protocol.load_segment_text = fake_text
        body = _tela_body(ver, vs, grant, seed=7, adult=True)
        created = protocol._fulfill_resource("scene_video", {
            "kind": "video_task_pack", "op": "create", "target": "tela_video",
            "handoff": _tela_handoff(body), "body": body,
        })
        task = created.get("task") if isinstance(created, dict) else None
        if not task or not str(task.get("id") or "").startswith("vt_") or task.get("backend") != "tela_video" \
                or task.get("status") != "draft" or task.get("rating") != "adult" or "graph_grant" in task:
            comfy_poc.fail(f"创建 tela 任务没有返回 vt_ 视图：{created}")
        task_id = task["id"]
        dumped = json.dumps(created, ensure_ascii=False)
        if secret_text in dumped or secret_pixels.hex() in dumped or out_dir in dumped or "data:video" in dumped:
            comfy_poc.fail("创建结果把文案、像素或路径交回了沙箱")
        if os.path.exists(record_path + ".8") or os.path.exists(record_path + ".7"):
            comfy_poc.fail("创建任务时就启动了 tela")
        if not any(item.get("op") == "create_tela_video_task" and item.get("ok") is True for item in output_grant.audit_log()):
            comfy_poc.fail(f"创建交接没有审计：{output_grant.audit_log()}")
        body["id"] = task_id
        body["seed"] = 8
        updated = protocol._fulfill_resource("scene_video", {
            "kind": "video_task_pack", "op": "update", "target": "tela_video",
            "handoff": _tela_handoff(body), "body": body,
        })
        if updated.get("task", {}).get("seed") != 8 or updated.get("task", {}).get("status") != "draft":
            comfy_poc.fail(f"更新没有保存规格：{updated}")
        if os.path.exists(record_path + ".8"):
            comfy_poc.fail("更新任务时启动了 tela")
        queued = protocol._fulfill_resource("scene_video", {
            "kind": "video_task_pack", "op": "enqueue", "target": "tela_video",
            "handoff": _tela_handoff(body), "body": body,
        })
        if queued.get("task", {}).get("status") != "queued" or os.path.exists(record_path + ".8"):
            comfy_poc.fail(f"入队不应该启动 tela：{queued}")
        held = protocol._fulfill_resource("scene_video", {
            "kind": "video_task_pack", "op": "execute_batch", "submit_prompt": True, "body": {},
        }, confirm=None)
        held_code = held.get("code") or (held.get("error") or {}).get("code")
        if held_code != "confirm_required" or video_tasks.get("scene_video", task_id).get("status") != "queued":
            comfy_poc.fail(f"未确认的批量执行不该启动：{held}")
        second = _tela_body(ver, vs, grant, seed=9, adult=False)
        second_task = protocol._fulfill_resource("scene_video", {
            "kind": "video_task_pack", "op": "create", "target": "tela_video",
            "handoff": _tela_handoff(second), "body": second,
        }).get("task")
        second["id"] = second_task["id"]
        protocol._fulfill_resource("scene_video", {
            "kind": "video_task_pack", "op": "enqueue", "target": "tela_video",
            "handoff": _tela_handoff(second), "body": second,
        })
        asked = protocol.handle("scene_video", {"protocol": {
            "op": "get_tela_video_task", "provider": "tela_video", "body": {"id": task_id},
            "confirm": False, "starts_generation": False,
        }})
        asked_body = json.loads(asked["result"]["content"][0]["text"])
        if asked_body.get("status") != "queued" or asked_body.get("preview_ready") is not None \
                or "data:" in json.dumps(asked_body) or secret_text in json.dumps(asked_body) or out_dir in json.dumps(asked_body):
            comfy_poc.fail(f"查询任务的沙箱视图不对：{asked_body}")
        started = protocol._fulfill_resource("scene_video", {
            "kind": "video_task_pack", "op": "execute_batch", "submit_prompt": True, "body": {},
        }, confirm=True)
        if started.get("ok") is not True or len(started.get("tasks") or []) != 2:
            comfy_poc.fail(f"确认执行没有收下两条 tela 任务：{started}")
        tela_run.wait_background()
        rows = []
        for seed_name in ("8", "9"):
            path = record_path + "." + seed_name
            if not os.path.isfile(path):
                comfy_poc.fail(f"应该每个任务一个 tela render，缺少种子 {seed_name}")
            rows.append(json.load(open(path, encoding="utf-8")))
        seeds = []
        for row in rows:
            argv = row["argv"]
            if argv[1] != "render" or "serve" in argv or argv.count("--quant") != 1 \
                    or argv[argv.index("--quant") + 1] != TELA_QUANT:
                comfy_poc.fail(f"tela 命令不是 Phase 1 的 render：{argv}")
            if "--frames" not in argv or argv[argv.index("--frames") + 1] != "192":
                comfy_poc.fail(f"8 秒没有对齐到 192 帧：{argv}")
            if row.get("ffmpeg") != os.path.join(root, "ffmpeg") or row.get("prompt") != secret_text:
                comfy_poc.fail("ffmpeg 或文案没有注入到 tela 进程")
            if secret_pixels.hex() not in row.get("refs"):
                comfy_poc.fail("参考图像素没有注入到 tela 进程")
            seeds.append(int(argv[argv.index("--seed") + 1]))
        if sorted(seeds) != [8, 9]:
            comfy_poc.fail(f"两条任务的种子不对：{seeds}")
        if (task_id, 40) not in tela_run.progress_events() or (second_task["id"], 40) not in tela_run.progress_events():
            comfy_poc.fail(f"进度没有写回任务：{tela_run.progress_events()}")
        done = video_tasks.get("scene_video", task_id)
        if done.get("status") != "done" or done.get("progress_percent") is not None or done.get("rating") != "adult":
            comfy_poc.fail(f"完成后的任务视图不对：{done}")
        listed = video_tasks.list_tasks("scene_video")
        if not any(item.get("id") == task_id and item.get("backend") == "tela_video" and item.get("rating") == "adult" for item in listed["tasks"]):
            comfy_poc.fail(f"任务列表没有把后端和分级交给面板事件：{listed}")
        result = protocol.handle("scene_video", {"protocol": {
            "op": "get_tela_video_result", "provider": "tela_video", "body": {"id": task_id},
            "confirm": False, "starts_generation": False,
        }})
        result_body = json.loads(result["result"]["content"][0]["text"])
        result_text = json.dumps(result_body, ensure_ascii=False)
        if result_body.get("preview_ready") is not True or "data:" in result_text or secret_text in result_text \
                or out_dir in result_text or result_body.get("failure_reason"):
            comfy_poc.fail(f"读结果不应该带预览字节或路径：{result_body}")
        preview = video_tasks.task_preview("scene_video", task_id)
        if preview.get("stream") is not True or not str(preview.get("stream_url") or "").startswith("/api/tools/scene_video/task-preview/"):
            comfy_poc.fail(f"成品进入授权目录后没有流式预览：{preview}")
        if secret_text in json.dumps(output_grant.audit_log(), ensure_ascii=False) or out_dir in json.dumps(output_grant.audit_log()):
            comfy_poc.fail("审计里出现了文案或路径")
        bad = _tela_body(ver, vs, grant, seed=1, adult=False)
        bad["quant"] = "dit=w4a8"
        rejected = protocol._fulfill_resource("scene_video", {
            "kind": "video_task_pack", "op": "create", "target": "tela_video", "body": bad,
        })
        rejected_code = rejected.get("code") or (rejected.get("error") or {}).get("code")
        if rejected_code != "request_invalid" or os.path.exists(record_path + ".1"):
            comfy_poc.fail(f"请求里的量化没有被拒绝：{rejected}")
        tela_run.set_locations_for_tests({
            "executable": fail_exe,
            "checkpoint": os.path.join(root, "checkpoint"),
            "text_encoder": os.path.join(root, "text-encoder"),
            "ffmpeg": os.path.join(root, "ffmpeg"),
        })
        failed_body = _tela_body(ver, vs, grant, seed=3, adult=False)
        failed_task = protocol._fulfill_resource("scene_video", {
            "kind": "video_task_pack", "op": "create", "target": "tela_video",
            "handoff": _tela_handoff(failed_body), "body": failed_body,
        }).get("task")
        failed_body["id"] = failed_task["id"]
        protocol._fulfill_resource("scene_video", {
            "kind": "video_task_pack", "op": "enqueue", "target": "tela_video",
            "handoff": _tela_handoff(failed_body), "body": failed_body,
        })
        protocol._fulfill_resource("scene_video", {
            "kind": "video_task_pack", "op": "execute", "submit_prompt": True,
            "body": {"id": failed_task["id"]},
        }, confirm=True)
        tela_run.wait_background()
        failed_view = video_tasks.get("scene_video", failed_task["id"])
        if failed_view.get("status") != "failed" or failed_view.get("failure_reason") != "tela_failed":
            comfy_poc.fail(f"失败原因没有回到任务视图：{failed_view}")
        failed_result = json.loads(protocol.handle("scene_video", {"protocol": {
            "op": "get_tela_video_result", "provider": "tela_video", "body": {"id": failed_task["id"]},
            "starts_generation": False,
        }})["result"]["content"][0]["text"])
        if failed_result.get("failure_reason") != "tela_failed" or failed_result.get("preview_ready") is not False:
            comfy_poc.fail(f"失败结果视图不对：{failed_result}")
        comfy_task = video_tasks.create("scene_video", {
            "image_handles": [ver], "segment_handle": vs, "fps": 24, "output_grant": grant,
        })
        if comfy_task.get("backend") == "tela_video" or "graph_grant" not in comfy_task:
            comfy_poc.fail(f"缺省后端不再是 Comfy：{comfy_task}")
        video_tasks.enqueue("scene_video", comfy_task["id"])
        try:
            video_tasks.execute("scene_video", comfy_task["id"])
        except VideoError as exc:
            if exc.code != "pack_not_director":
                comfy_poc.fail(f"Comfy 任务没有继续要求 API 图：{exc.code}")
        else:
            comfy_poc.fail("没有 API 图的 Comfy 任务被提交了")
        if video_tasks.get("scene_video", comfy_task["id"]).get("status") != "failed":
            comfy_poc.fail("Comfy 失败没有留下 failed")
        stranger = protocol.handle("other_tool", {"protocol": {
            "op": "get_tela_video_task", "provider": "tela_video", "body": {"id": task_id},
        }})
        if stranger.get("error", {}).get("data", {}).get("code") != "protocol_not_granted":
            comfy_poc.fail(f"未授权的查询没有被拒绝：{stranger}")
        if not any(item.get("op") == "get_tela_video_task" and item.get("ok") is False for item in output_grant.audit_log()):
            comfy_poc.fail("未授权的查询没有审计")
    finally:
        protocol.load_referable_png = saved_png
        protocol.load_segment_text = saved_text
        tela_run.reset_for_tests()
        video_tasks.reset_for_tests()
        output_grant.clear_audit()
        sandbox.DATA_DIR = saved_data
        os.environ.pop("MAS_TELA_BIN", None)
        if saved_packs is None:
            os.environ.pop("MAS_TOOLPACKS_DIR", None)
        else:
            os.environ["MAS_TOOLPACKS_DIR"] = saved_packs
        shutil.rmtree(root, ignore_errors=True)
    print("tela host ok")


def _check_scene_video_queue_order() -> None:
    """串行执行、带序号的成品文件名，以及 dequeue / reorder。"""
    import shutil
    import stat
    import tempfile
    import time

    from services.tools import output_grant, protocol, sandbox, tela_run, video_run, video_tasks
    from services.tools.video_host import VideoError
    from services.tools.video_run import allocate_output_path

    root = tempfile.mkdtemp(prefix="vt-queue-")
    data = os.path.join(root, "data")
    installed = os.path.join(root, "packs")
    os.makedirs(data)
    saved_packs = os.environ.get("MAS_TOOLPACKS_DIR")
    saved_data = sandbox.DATA_DIR
    saved_png = protocol.load_referable_png
    saved_text = protocol.load_segment_text
    ver = "ver_" + "ab" * 16
    vs = "vs_" + "cd" * 16
    try:
        os.environ["MAS_TOOLPACKS_DIR"] = installed
        sandbox.DATA_DIR = data
        video_tasks.reset_for_tests()
        video_run.reset_for_tests()
        tela_run.reset_for_tests()
        output_grant.clear_audit()
        _install_issue_164_packs(root)

        names_dir = os.path.join(root, "names")
        os.makedirs(names_dir)
        first = allocate_output_path(names_dir, "foo", ".mp4")
        if first != "foo.mp4":
            comfy_poc.fail(f"空目录没有用原来的文件名：{first}")
        with open(os.path.join(names_dir, "foo.mp4"), "wb") as handle:
            handle.write(b"one")
        second = allocate_output_path(names_dir, "foo", ".mp4")
        if second != "foo_02.mp4":
            comfy_poc.fail(f"同名没有改成 _02：{second}")
        with open(os.path.join(names_dir, "foo_02.mp4"), "wb") as handle:
            handle.write(b"two")
        third = allocate_output_path(names_dir, "foo", ".mp4")
        if third != "foo_03.mp4" or open(os.path.join(names_dir, "foo.mp4"), "rb").read() != b"one":
            comfy_poc.fail(f"序号没有继续到 _03，或旧文件被改了：{third}")

        class _Client:
            def download(self, item, output_dir):
                dest = os.path.join(output_dir, item["filename"])
                with open(dest, "wb") as handle:
                    handle.write(b"copy-" + item["filename"].encode("ascii"))
                return dest

        entry = {"outputs": {"9": {"videos": [{"filename": "made.mp4", "type": "output"}]}}}
        copied_dir = os.path.join(root, "copied")
        os.makedirs(copied_dir)
        copied_a = video_run._copy_history_product(_Client(), entry, copied_dir, "foo")
        copied_b = video_run._copy_history_product(_Client(), entry, copied_dir, "foo")
        copied_c = video_run._copy_history_product(_Client(), entry, copied_dir, "foo")
        if [copied_a, copied_b, copied_c] != ["foo.mp4", "foo_02.mp4", "foo_03.mp4"] \
                or open(os.path.join(copied_dir, "foo.mp4"), "rb").read() != b"copy-made.mp4":
            comfy_poc.fail(f"Comfy 拷贝没有按序号落盘：{copied_a} {copied_b} {copied_c} {os.listdir(copied_dir)}")

        out_dir = os.path.join(root, "out")
        os.makedirs(out_dir)
        grant = output_grant.grants().grant_directory(out_dir)
        graph_path = os.path.join(root, "api.json")
        with open(graph_path, "w", encoding="utf-8") as handle:
            json.dump(_scene_graph(), handle)
        graph_grant = output_grant.grants().grant_api_graph(graph_path)
        state_path = os.path.join(root, "concurrency.json")
        exe = _write_serial_tela(root, "tela-serial", state_path, fail=False)
        for name in ("checkpoint", "text-encoder", "ffmpeg"):
            with open(os.path.join(root, name), "wb") as handle:
                handle.write(b"weight")
        tela_run.set_locations_for_tests({
            "executable": exe,
            "checkpoint": os.path.join(root, "checkpoint"),
            "text_encoder": os.path.join(root, "text-encoder"),
            "ffmpeg": os.path.join(root, "ffmpeg"),
        })

        def fake_png(handle):
            if handle != ver:
                raise VideoError("images_not_ready", "所选图片尚未全部就绪。")
            return b"png-bytes", 32, 32

        def fake_text(handle):
            if handle != vs:
                raise VideoError("request_invalid", "没有可用的视频文案。")
            return "serial-copy"

        protocol.load_referable_png = fake_png
        protocol.load_segment_text = fake_text

        owner = "scene_video"
        tela_ids = []
        for seed in (11, 12, 13):
            body = _tela_body(ver, vs, grant, seed=seed, adult=False)
            created = protocol._fulfill_resource(owner, {
                "kind": "video_task_pack", "op": "create", "target": "tela_video",
                "handoff": _tela_handoff(body), "body": body,
            }).get("task")
            tela_ids.append(created["id"])
            queued = video_tasks.enqueue(owner, created["id"])["tasks"][0]
            if queued.get("status") != "queued" or queued.get("queue_order") != len(tela_ids):
                comfy_poc.fail(f"入队没有按队尾写下 queue_order：{queued}")
        listed = video_tasks.list_tasks(owner)["tasks"]
        orders = [item.get("queue_order") for item in listed if item.get("id") in tela_ids]
        if orders != [1, 2, 3]:
            comfy_poc.fail(f"公开列表没有带上 queue_order：{listed}")
        preview_task = video_tasks.get(owner, tela_ids[0])
        planted = video_run.product_filename(preview_task.get("display_name"), "clip.mp4")
        with open(os.path.join(out_dir, planted), "wb") as handle:
            handle.write(b"already-there")
        prepared = tela_run.prepare(owner, video_tasks._load_owned(owner, tela_ids[0]), display_name=preview_task.get("display_name"))
        try:
            if prepared.get("output_name") == planted or not str(prepared.get("output_name") or "").endswith("_02.mp4") \
                    or open(os.path.join(out_dir, planted), "rb").read() != b"already-there" \
                    or prepared.get("env", {}).get("TELA_OVERWRITE") == "1":
                comfy_poc.fail(f"tela prepare 没有分配带序号的新文件名：{prepared.get('output_name')}")
        finally:
            tela_run._remove_tree(prepared.get("folder"))
        os.remove(os.path.join(out_dir, planted))

        started = video_tasks.execute(owner, None, batch=True)
        if [item.get("id") for item in started.get("tasks") or []] != tela_ids \
                or any(item.get("status") != "queued" for item in started.get("tasks") or []):
            comfy_poc.fail(f"批量提交没有按 queue_order 交回仍在排队的任务：{started}")
        time.sleep(0.05)
        mid = {item["id"]: item for item in video_tasks.list_tasks(owner)["tasks"]}
        running = [item for item in mid.values() if item.get("status") == "running"]
        waiting = [item for item in mid.values() if item.get("id") in tela_ids and item.get("status") == "queued"]
        if len(running) > 1:
            comfy_poc.fail(f"串行调度同时把多条标成了 running：{mid}")
        if waiting and any(item.get("queue_order") is None for item in waiting):
            comfy_poc.fail(f"还在等待的任务丢了 queue_order：{waiting}")
        tela_run.wait_background(8)
        state = json.load(open(state_path, encoding="utf-8"))
        if state.get("max") != 1 or state.get("order") != ["11", "12", "13"]:
            comfy_poc.fail(f"三条 tela 没有按 queue_order 串行执行：{state}")
        done_rows = [video_tasks.get(owner, task_id) for task_id in tela_ids]
        if any(item.get("status") != "done" or item.get("queue_order") is not None for item in done_rows):
            comfy_poc.fail(f"跑完后状态或 queue_order 不对：{done_rows}")
        products = sorted(name for name in os.listdir(out_dir) if name.endswith(".mp4"))
        if len(products) != 3 or products[0] == products[1]:
            comfy_poc.fail(f"tela 重跑同名任务时覆盖了成品：{products}")
        stored = json.load(open(os.path.join(data, "video_tasks.json"), encoding="utf-8"))
        noted = [item.get("output_name") for item in stored["tasks"] if item.get("id") in tela_ids]
        if sorted(noted) != products:
            comfy_poc.fail(f"tela 没有记下实际成品文件名：{noted} {products}")
        preview = video_tasks.task_preview(owner, tela_ids[1])
        if preview.get("stream") is not True or "data_url" in preview:
            comfy_poc.fail(f"预览没有找到带序号的成品：{preview}")

        fail_state = os.path.join(root, "fail-continue.json")
        fail_then_ok = _write_serial_tela(root, "tela-fail-then-ok", fail_state, fail=False, fail_seeds=("21",))
        tela_run.set_locations_for_tests({
            "executable": fail_then_ok,
            "checkpoint": os.path.join(root, "checkpoint"),
            "text_encoder": os.path.join(root, "text-encoder"),
            "ffmpeg": os.path.join(root, "ffmpeg"),
        })
        fail_body = _tela_body(ver, vs, grant, seed=21, adult=False)
        fail_task = protocol._fulfill_resource(owner, {
            "kind": "video_task_pack", "op": "create", "target": "tela_video",
            "handoff": _tela_handoff(fail_body), "body": fail_body,
        }).get("task")
        ok_body = _tela_body(ver, vs, grant, seed=22, adult=False)
        ok_task = protocol._fulfill_resource(owner, {
            "kind": "video_task_pack", "op": "create", "target": "tela_video",
            "handoff": _tela_handoff(ok_body), "body": ok_body,
        }).get("task")
        video_tasks.enqueue(owner, fail_task["id"])
        video_tasks.enqueue(owner, ok_task["id"])
        video_tasks.execute(owner, None, batch=True)
        tela_run.wait_background(8)
        continued = json.load(open(fail_state, encoding="utf-8"))
        if video_tasks.get(owner, fail_task["id"]).get("status") != "failed" \
                or video_tasks.get(owner, ok_task["id"]).get("status") != "done" \
                or continued.get("order") != ["21", "22"] or continued.get("max") != 1:
            comfy_poc.fail(f"第一条失败后没有继续跑第二条：{continued}")

        mixed_state = os.path.join(root, "mixed.json")
        mixed_exe = _write_serial_tela(root, "tela-mixed", mixed_state, fail=False)
        tela_run.set_locations_for_tests({
            "executable": mixed_exe,
            "checkpoint": os.path.join(root, "checkpoint"),
            "text_encoder": os.path.join(root, "text-encoder"),
            "ffmpeg": os.path.join(root, "ffmpeg"),
        })
        mixed_tela = protocol._fulfill_resource(owner, {
            "kind": "video_task_pack", "op": "create", "target": "tela_video",
            "handoff": _tela_handoff(_tela_body(ver, vs, grant, seed=31, adult=False)),
            "body": _tela_body(ver, vs, grant, seed=31, adult=False),
        }).get("task")
        mixed_comfy = video_tasks.create(owner, {
            "image_handles": [ver], "segment_handle": vs, "fps": 24, "duration_sec": 5,
            "output_grant": grant, "graph_grant": graph_grant, "backend": "comfyui",
        })
        mixed_tela_b = protocol._fulfill_resource(owner, {
            "kind": "video_task_pack", "op": "create", "target": "tela_video",
            "handoff": _tela_handoff(_tela_body(ver, vs, grant, seed=32, adult=False)),
            "body": _tela_body(ver, vs, grant, seed=32, adult=False),
        }).get("task")
        video_tasks.enqueue(owner, mixed_tela["id"])
        video_tasks.enqueue(owner, mixed_comfy["id"])
        video_tasks.enqueue(owner, mixed_tela_b["id"])

        class _MixedComfy:
            def upload_image(self, path):
                return "ref-a.png"

            def submit(self, prompt):
                _note_serial_event(mixed_state, "comfy")
                return "pid-mixed"

            def wait(self, prompt_id, timeout, on_event=None):
                time.sleep(0.2)
                _note_serial_event(mixed_state, "comfy-done")
                return {"outputs": {"9": {"videos": [{"filename": "made.mp4", "type": "output"}]}}}

            def download(self, item, output_dir):
                dest = os.path.join(output_dir, item["filename"])
                with open(dest, "wb") as handle:
                    handle.write(b"comfy-bytes")
                return dest

        video_run.set_base_override("http://127.0.0.1:9")
        video_run.set_client_factory(lambda _base: _MixedComfy())
        video_tasks.execute(owner, None, batch=True)
        video_run.wait_background(8)
        tela_run.wait_background(8)
        mixed = json.load(open(mixed_state, encoding="utf-8"))
        if mixed.get("max") != 1 or mixed.get("order") != ["31", "comfy", "comfy-done", "32"]:
            comfy_poc.fail(f"Comfy 和 tela 没有按 queue_order 串行：{mixed}")
        if video_tasks.get(owner, mixed_comfy["id"]).get("status") != "done" \
                or video_tasks.get(owner, mixed_tela_b["id"]).get("status") != "done":
            comfy_poc.fail("混合队列没有全部完成")

        first_q = video_tasks.create(owner, {
            "image_handles": [ver], "segment_handle": vs, "fps": 24, "duration_sec": 5,
            "output_grant": grant, "graph_grant": graph_grant,
        })
        second_q = video_tasks.create(owner, {
            "image_handles": [ver], "segment_handle": vs, "fps": 24, "duration_sec": 5,
            "output_grant": grant, "graph_grant": graph_grant,
        })
        third_q = video_tasks.create(owner, {
            "image_handles": [ver], "segment_handle": vs, "fps": 24, "duration_sec": 5,
            "output_grant": grant, "graph_grant": graph_grant,
        })
        video_tasks.enqueue(owner, first_q["id"])
        video_tasks.enqueue(owner, second_q["id"])
        video_tasks.enqueue(owner, third_q["id"])
        removed = protocol._fulfill_resource(owner, {
            "kind": "video_task_pack", "op": "dequeue", "body": {"task_id": second_q["id"]},
        }, confirm=False)
        if removed.get("task", {}).get("status") != "draft" or removed.get("task", {}).get("queue_order") is not None \
                or video_tasks.get(owner, second_q["id"]).get("id") != second_q["id"]:
            comfy_poc.fail(f"dequeue 没有把任务移回草稿：{removed}")
        if video_tasks.get(owner, first_q["id"]).get("status") != "queued":
            comfy_poc.fail("dequeue 误伤了其它排队任务")
        reordered = protocol._fulfill_resource(owner, {
            "kind": "video_task_pack", "op": "reorder",
            "body": {"task_ids": [third_q["id"], "vt_" + "00" * 16, first_q["id"], second_q["id"]]},
        }, confirm=False)
        queued_ids = [item.get("id") for item in reordered.get("tasks") or []]
        queued_orders = [item.get("queue_order") for item in reordered.get("tasks") or []]
        if queued_ids != [third_q["id"], first_q["id"]] or queued_orders != [1, 2]:
            comfy_poc.fail(f"reorder 没有按列表重写 queue_order：{reordered}")
        video_tasks.enqueue(owner, second_q["id"])
        if video_tasks.get(owner, second_q["id"]).get("queue_order") != 3:
            comfy_poc.fail("重新入队没有排到队尾")
        again = video_tasks.reorder(owner, [second_q["id"]])
        if [item.get("id") for item in again.get("tasks") or []] != [second_q["id"], third_q["id"], first_q["id"]]:
            comfy_poc.fail(f"没点到的排队任务没有留在后面：{again}")

        order_state = os.path.join(root, "reorder.json")
        order_exe = _write_serial_tela(root, "tela-reorder", order_state, fail=False)
        tela_run.set_locations_for_tests({
            "executable": order_exe,
            "checkpoint": os.path.join(root, "checkpoint"),
            "text_encoder": os.path.join(root, "text-encoder"),
            "ffmpeg": os.path.join(root, "ffmpeg"),
        })
        reorder_ids = []
        for seed in (41, 42, 43):
            body = _tela_body(ver, vs, grant, seed=seed, adult=False)
            created = protocol._fulfill_resource(owner, {
                "kind": "video_task_pack", "op": "create", "target": "tela_video",
                "handoff": _tela_handoff(body), "body": body,
            }).get("task")
            reorder_ids.append(created["id"])
            video_tasks.enqueue(owner, created["id"])
        video_tasks.reorder(owner, [reorder_ids[2], reorder_ids[0], reorder_ids[1]])
        video_tasks.execute(owner, None, batch=True)
        tela_run.wait_background(8)
        ordered = json.load(open(order_state, encoding="utf-8"))
        if ordered.get("order") != ["43", "41", "42"] or ordered.get("max") != 1:
            comfy_poc.fail(f"reorder 后的 execute_batch 没有按新顺序跑：{ordered}")
        if not any(item.get("op") == "dequeue" and item.get("ok") is True for item in output_grant.audit_log()) \
                or not any(item.get("op") == "reorder" and item.get("ok") is True for item in output_grant.audit_log()):
            comfy_poc.fail(f"dequeue 或 reorder 没有审计：{output_grant.audit_log()}")
        if out_dir in json.dumps(output_grant.audit_log()) or "serial-copy" in json.dumps(output_grant.audit_log()):
            comfy_poc.fail("审计里出现了路径或文案")
    finally:
        protocol.load_referable_png = saved_png
        protocol.load_segment_text = saved_text
        tela_run.reset_for_tests()
        video_run.reset_for_tests()
        video_tasks.reset_for_tests()
        output_grant.clear_audit()
        sandbox.DATA_DIR = saved_data
        if saved_packs is None:
            os.environ.pop("MAS_TOOLPACKS_DIR", None)
        else:
            os.environ["MAS_TOOLPACKS_DIR"] = saved_packs
        shutil.rmtree(root, ignore_errors=True)
    print("scene video queue order ok")


def _check_scene_video_cancel() -> None:
    """确认后的 cancel 能中止正在跑的 tela / Comfy 任务，并且不卡住后面的队列。"""
    import shutil
    import tempfile
    import threading
    import time

    from services.tools import output_grant, protocol, sandbox, tela_run, video_run, video_tasks
    from services.tools.video_host import VideoError

    root = tempfile.mkdtemp(prefix="vt-cancel-")
    data = os.path.join(root, "data")
    installed = os.path.join(root, "packs")
    os.makedirs(data)
    saved_packs = os.environ.get("MAS_TOOLPACKS_DIR")
    saved_data = sandbox.DATA_DIR
    saved_png = protocol.load_referable_png
    saved_text = protocol.load_segment_text
    ver = "ver_" + "ab" * 16
    vs = "vs_" + "cd" * 16
    owner = "scene_video"
    try:
        os.environ["MAS_TOOLPACKS_DIR"] = installed
        sandbox.DATA_DIR = data
        video_tasks.reset_for_tests()
        video_run.reset_for_tests()
        tela_run.reset_for_tests()
        output_grant.clear_audit()
        _install_issue_164_packs(root)
        out_dir = os.path.join(root, "out")
        os.makedirs(out_dir)
        grant = output_grant.grants().grant_directory(out_dir)
        graph_path = os.path.join(root, "api.json")
        with open(graph_path, "w", encoding="utf-8") as handle:
            json.dump(_scene_graph(), handle)
        graph_grant = output_grant.grants().grant_api_graph(graph_path)
        for name in ("checkpoint", "text-encoder", "ffmpeg"):
            with open(os.path.join(root, name), "wb") as handle:
                handle.write(b"weight")

        def fake_png(handle):
            if handle != ver:
                raise VideoError("images_not_ready", "所选图片尚未全部就绪。")
            return b"png-bytes", 32, 32

        def fake_text(handle):
            if handle != vs:
                raise VideoError("request_invalid", "没有可用的视频文案。")
            return "cancel-copy"

        protocol.load_referable_png = fake_png
        protocol.load_segment_text = fake_text

        draft = video_tasks.create(owner, {
            "image_handles": [ver], "segment_handle": vs, "fps": 24, "duration_sec": 5,
            "output_grant": grant, "graph_grant": graph_grant,
        })
        held = protocol._fulfill_resource(owner, {
            "kind": "video_task_pack", "op": "cancel", "body": {"task_id": draft["id"]},
        }, confirm=False)
        held_code = held.get("code") or (held.get("error") or {}).get("code")
        if held_code != "confirm_required":
            comfy_poc.fail(f"未确认的 cancel 没有被拒绝：{held}")
        idle = protocol._fulfill_resource(owner, {
            "kind": "video_task_pack", "op": "cancel", "body": {"id": draft["id"]},
        }, confirm=True)
        idle_message = idle.get("message") or (idle.get("error") or {}).get("message")
        if "任务未在执行中" not in str(idle_message or "") or video_tasks.get(owner, draft["id"]).get("status") != "draft":
            comfy_poc.fail(f"草稿任务的 cancel 没有干净失败：{idle}")

        slow_exe = _write_blocking_tela(root, "tela-block")
        tela_run.set_locations_for_tests({
            "executable": slow_exe,
            "checkpoint": os.path.join(root, "checkpoint"),
            "text_encoder": os.path.join(root, "text-encoder"),
            "ffmpeg": os.path.join(root, "ffmpeg"),
        })
        first = protocol._fulfill_resource(owner, {
            "kind": "video_task_pack", "op": "create", "target": "tela_video",
            "handoff": _tela_handoff(_tela_body(ver, vs, grant, seed=51, adult=False)),
            "body": _tela_body(ver, vs, grant, seed=51, adult=False),
        }).get("task")
        second = protocol._fulfill_resource(owner, {
            "kind": "video_task_pack", "op": "create", "target": "tela_video",
            "handoff": _tela_handoff(_tela_body(ver, vs, grant, seed=52, adult=False)),
            "body": _tela_body(ver, vs, grant, seed=52, adult=False),
        }).get("task")
        video_tasks.enqueue(owner, first["id"])
        video_tasks.enqueue(owner, second["id"])
        video_tasks.execute(owner, None, batch=True)
        deadline = time.time() + 3
        while time.time() < deadline and video_tasks.get(owner, first["id"]).get("status") != "running":
            time.sleep(0.05)
        if video_tasks.get(owner, first["id"]).get("status") != "running":
            comfy_poc.fail("tela 任务没有进入 running，无法测 cancel")
        started = time.monotonic()
        cancelled = protocol._fulfill_resource(owner, {
            "kind": "video_task_pack", "op": "cancel", "body": {"task_id": first["id"]},
        }, confirm=True)
        elapsed = time.monotonic() - started
        cancelled_task = cancelled.get("task") or {}
        if cancelled.get("ok") is not True or cancelled.get("cancelled") is not True \
                or cancelled_task.get("status") != "failed" \
                or cancelled_task.get("error_message") != "任务已被用户中止" \
                or cancelled_task.get("cancelled") is not True or elapsed >= 3:
            comfy_poc.fail(f"取消正在跑的 tela 任务失败：elapsed={elapsed:.2f} {cancelled}")
        tela_run.wait_background(8)
        if video_tasks.get(owner, second["id"]).get("status") != "done":
            comfy_poc.fail(f"取消 tela 后调度没有继续跑下一条：{video_tasks.get(owner, second['id'])}")

        hook = {"count": 0, "release": threading.Event()}

        class _BlockingComfy:
            def upload_image(self, path):
                return "ref-a.png"

            def submit(self, prompt):
                return "pid-cancel"

            def wait(self, prompt_id, timeout, on_event=None):
                if hook["count"]:
                    return {"outputs": {"9": {"videos": [{"filename": "made.mp4", "type": "output"}]}}}
                hook["release"].wait(8)
                if hook["count"]:
                    raise RuntimeError("interrupted")
                return {"outputs": {"9": {"videos": [{"filename": "made.mp4", "type": "output"}]}}}

            def cancel(self, prompt_id, interrupt=True):
                hook["count"] += 1
                hook["release"].set()

            def download(self, item, output_dir):
                dest = os.path.join(output_dir, item["filename"])
                with open(dest, "wb") as handle:
                    handle.write(b"comfy-bytes")
                return dest

        video_run.set_base_override("http://127.0.0.1:9")
        video_run.set_client_factory(lambda _base: _BlockingComfy())
        comfy_task = video_tasks.create(owner, {
            "image_handles": [ver], "segment_handle": vs, "fps": 24, "duration_sec": 5,
            "output_grant": grant, "graph_grant": graph_grant, "backend": "comfyui",
        })
        follow = video_tasks.create(owner, {
            "image_handles": [ver], "segment_handle": vs, "fps": 24, "duration_sec": 5,
            "output_grant": grant, "graph_grant": graph_grant, "backend": "comfyui",
        })
        video_tasks.enqueue(owner, comfy_task["id"])
        video_tasks.enqueue(owner, follow["id"])
        video_tasks.execute(owner, None, batch=True)
        deadline = time.time() + 3
        while time.time() < deadline and video_tasks.get(owner, comfy_task["id"]).get("status") != "running":
            time.sleep(0.05)
        if video_tasks.get(owner, comfy_task["id"]).get("status") != "running":
            comfy_poc.fail("Comfy 任务没有进入 running，无法测 cancel")
        started = time.monotonic()
        comfy_cancelled = protocol._fulfill_resource(owner, {
            "kind": "video_task_pack", "op": "cancel", "body": {"task_id": comfy_task["id"]},
        }, confirm=True)
        elapsed = time.monotonic() - started
        comfy_view = comfy_cancelled.get("task") or {}
        if comfy_cancelled.get("cancelled") is not True or hook["count"] < 1 \
                or comfy_view.get("status") != "failed" \
                or comfy_view.get("error_message") != "任务已被用户中止" or elapsed >= 3:
            comfy_poc.fail(f"取消正在跑的 Comfy 任务失败：elapsed={elapsed:.2f} hook={hook} {comfy_cancelled}")

        video_run.wait_background(8)
        if video_tasks.get(owner, follow["id"]).get("status") != "done":
            comfy_poc.fail(f"取消 Comfy 后调度没有继续跑下一条：{video_tasks.get(owner, follow['id'])}")
        done_cancel = protocol._fulfill_resource(owner, {
            "kind": "video_task_pack", "op": "cancel", "body": {"task_id": follow["id"]},
        }, confirm=True)
        done_message = done_cancel.get("message") or (done_cancel.get("error") or {}).get("message")
        if "任务未在执行中" not in str(done_message or ""):
            comfy_poc.fail(f"已完成任务的 cancel 没有干净失败：{done_cancel}")
        if not any(item.get("op") == "cancel" and item.get("ok") is False and item.get("error_code") == "confirm_required"
                   for item in output_grant.audit_log()):
            comfy_poc.fail(f"未确认的 cancel 没有审计：{output_grant.audit_log()}")
        if out_dir in json.dumps(output_grant.audit_log()) or "cancel-copy" in json.dumps(output_grant.audit_log()):
            comfy_poc.fail("cancel 审计里出现了路径或文案")
    finally:
        protocol.load_referable_png = saved_png
        protocol.load_segment_text = saved_text
        tela_run.reset_for_tests()
        video_run.reset_for_tests()
        video_tasks.reset_for_tests()
        output_grant.clear_audit()
        sandbox.DATA_DIR = saved_data
        if saved_packs is None:
            os.environ.pop("MAS_TOOLPACKS_DIR", None)
        else:
            os.environ["MAS_TOOLPACKS_DIR"] = saved_packs
        shutil.rmtree(root, ignore_errors=True)
    print("scene video cancel ok")


def _check_scene_video_cancel_recovery() -> None:
    """重启后不能留下 running；孤儿 running 的 cancel 要立刻结束；面板宿主必须给 cancel 确认。"""
    import shutil
    import tempfile
    import time

    from services.tools import output_grant, protocol, sandbox, tela_run, video_tasks
    from services.tools.video_host import VideoError

    panels = open(os.path.join(os.path.dirname(__file__), "..", "..", "apps", "web", "static", "panels.js"), encoding="utf-8").read()
    if 'payload.op === "cancel"' not in panels or "posted.confirmed = true" not in panels \
            or "确认中止这条视频任务" not in panels:
        comfy_poc.fail("面板宿主没有给 video_task_pack cancel 走确认并带上 confirmed")
    if 'payload.op === "dequeue"' in panels or 'payload.op === "reorder"' in panels:
        comfy_poc.fail("dequeue 和 reorder 不该被宿主确认框拦住")

    root = tempfile.mkdtemp(prefix="vt-recover-")
    data = os.path.join(root, "data")
    os.makedirs(data)
    saved = sandbox.DATA_DIR
    saved_packs = os.environ.get("MAS_TOOLPACKS_DIR")
    saved_png = protocol.load_referable_png
    saved_text = protocol.load_segment_text
    sandbox.DATA_DIR = data
    video_tasks.reset_for_tests()
    tela_run.reset_for_tests()
    try:
        owner = "scene_video"
        task_id = "vt_" + "ab" * 16
        payload = {
            "schema": "mas.video_task/1",
            "tasks": [{
                "id": task_id, "owner": owner, "status": "running", "backend": "comfyui",
                "image_handles": ["ver_" + "cd" * 16], "segment_handle": "vs_" + "ef" * 16,
                "fps": 24, "duration_sec": 5, "progress_percent": 40,
                "generation_started_at": 1_700_000_000,
            }],
        }
        with open(os.path.join(data, "video_tasks.json"), "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
        video_tasks.reset_for_tests()
        video_tasks.set_clock_for_tests(lambda: 1_700_000_030)
        recovered = video_tasks.get(owner, task_id)
        stored = json.load(open(os.path.join(data, "video_tasks.json"), encoding="utf-8"))
        row = stored["tasks"][0]
        if recovered.get("status") != "failed" or recovered.get("error_code") != "host_restarted" \
                or recovered.get("progress_percent") is not None or recovered.get("generation_finished_at") != 1_700_000_030 \
                or row.get("status") != "failed" or row.get("error_code") != "host_restarted":
            comfy_poc.fail(f"重启后 running 没有收成 failed：{recovered} {row}")

        orphan_id = "vt_" + "11" * 16
        with video_tasks._lock:
            video_tasks._load()
            video_tasks._tasks[orphan_id] = {
                "id": orphan_id, "owner": owner, "status": "running", "backend": "tela_video",
                "image_handles": ["ver_" + "cd" * 16], "segment_handle": "vs_" + "ef" * 16,
                "fps": 24, "duration_sec": 8, "progress_percent": 10,
                "generation_started_at": 1_700_000_000,
            }
            video_tasks._save()
        started = time.monotonic()
        cancelled = video_tasks.cancel(owner, orphan_id)
        elapsed = time.monotonic() - started
        view = cancelled.get("task") or {}
        if cancelled.get("cancelled") is not True or view.get("status") != "failed" \
                or view.get("error_message") != "任务已被用户中止" or elapsed >= 1:
            comfy_poc.fail(f"孤儿 running 的 cancel 没有立刻结束：elapsed={elapsed:.2f} {cancelled}")

        installed = os.path.join(root, "packs")
        os.environ["MAS_TOOLPACKS_DIR"] = installed
        _install_issue_164_packs(root)
        out_dir = os.path.join(root, "out")
        os.makedirs(out_dir)
        grant = output_grant.grants().grant_directory(out_dir)
        for name in ("checkpoint", "text-encoder", "ffmpeg"):
            with open(os.path.join(root, name), "wb") as handle:
                handle.write(b"weight")
        slow = _write_blocking_tela(root, "tela-kill")
        tela_run.set_locations_for_tests({
            "executable": slow,
            "checkpoint": os.path.join(root, "checkpoint"),
            "text_encoder": os.path.join(root, "text-encoder"),
            "ffmpeg": os.path.join(root, "ffmpeg"),
        })
        ver = "ver_" + "ab" * 16
        vs = "vs_" + "cd" * 16
        protocol.load_referable_png = lambda handle: (b"png-bytes", 32, 32)
        protocol.load_segment_text = lambda handle: "kill-copy"
        body = _tela_body(ver, vs, grant, seed=51, adult=False)
        created = protocol._fulfill_resource(owner, {
            "kind": "video_task_pack", "op": "create", "target": "tela_video",
            "handoff": _tela_handoff(body), "body": body,
        }).get("task")
        video_tasks.enqueue(owner, created["id"])
        held = protocol._fulfill_resource(owner, {
            "kind": "video_task_pack", "op": "cancel", "body": {"task_id": created["id"]},
        }, confirm=None)
        held_code = held.get("code") or (held.get("error") or {}).get("code")
        if held_code != "confirm_required":
            comfy_poc.fail(f"未确认的 cancel 路由没有拒绝：{held}")
        video_tasks.execute(owner, created["id"])
        deadline = time.time() + 3
        while time.time() < deadline and video_tasks.get(owner, created["id"]).get("status") != "running":
            time.sleep(0.05)
        proc = tela_run._active_proc
        if proc is None or video_tasks.get(owner, created["id"]).get("status") != "running":
            comfy_poc.fail("外部结束 tela 之前任务没有进入 running")
        proc.kill()
        tela_run.wait_background(8)
        killed = video_tasks.get(owner, created["id"])
        if killed.get("status") != "failed":
            comfy_poc.fail(f"外部结束 tela 后任务没有离开 running：{killed}")
        confirmed = protocol._fulfill_resource(owner, {
            "kind": "video_task_pack", "op": "cancel", "body": {"task_id": created["id"]},
        }, confirm=True)
        confirmed_message = confirmed.get("message") or (confirmed.get("error") or {}).get("message")
        if "任务未在执行中" not in str(confirmed_message or ""):
            comfy_poc.fail(f"已经失败的任务 cancel 没有干净返回：{confirmed}")
    finally:
        protocol.load_referable_png = saved_png
        protocol.load_segment_text = saved_text
        tela_run.reset_for_tests()
        video_tasks.reset_for_tests()
        sandbox.DATA_DIR = saved
        if saved_packs is None:
            os.environ.pop("MAS_TOOLPACKS_DIR", None)
        else:
            os.environ["MAS_TOOLPACKS_DIR"] = saved_packs
        shutil.rmtree(root, ignore_errors=True)
    print("scene video cancel recovery ok")


def _write_blocking_tela(root: str, name: str) -> str:
    """写一个会一直等到被结束的假 tela。"""
    import stat

    path = os.path.join(root, name)
    script = (
        "#!/usr/bin/env python3\n"
        "import sys, time\n"
        "print('progress 10', flush=True)\n"
        "seed = sys.argv[sys.argv.index('--seed') + 1] if '--seed' in sys.argv else ''\n"
        "if seed == '51':\n"
        "    time.sleep(30)\n"
        "out = sys.argv[sys.argv.index('-o') + 1] if '-o' in sys.argv else ''\n"
        "if out:\n"
        "    open(out, 'wb').write(b'late-mp4')\n"
    )
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(script)
    os.chmod(path, os.stat(path).st_mode | stat.S_IEXEC)
    return path


def _note_serial_event(path: str, label: str) -> None:
    """记下一次串行检查事件，并更新同时运行的峰值。"""
    import fcntl

    lock_path = path + ".lock"
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        data = {"current": 0, "max": 0, "order": []}
        if os.path.isfile(path):
            data = json.load(open(path, encoding="utf-8"))
        if label.endswith("-done"):
            data["current"] = max(0, int(data.get("current") or 0) - 1)
        else:
            data["current"] = int(data.get("current") or 0) + 1
            data["max"] = max(int(data.get("max") or 0), data["current"])
        data.setdefault("order", []).append(label)
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _write_serial_tela(root: str, name: str, state_path: str, *, fail: bool, fail_seeds=()) -> str:
    """写一个会短暂占住进程、并记录并发峰值的假 tela。"""
    import stat

    path = os.path.join(root, name)
    if fail:
        script = (
            "#!/usr/bin/env python3\n"
            "import sys\n"
            "sys.exit(1)\n"
        )
    else:
        script = (
            "#!/usr/bin/env python3\n"
            "import json, os, sys, time, fcntl\n"
            f"state = {json.dumps(state_path)}\n"
            f"fail_seeds = {json.dumps(list(fail_seeds))}\n"
            "lock_path = state + '.lock'\n"
            "fd = os.open(lock_path, os.O_CREAT | os.O_RDWR)\n"
            "fcntl.flock(fd, fcntl.LOCK_EX)\n"
            "data = {'current': 0, 'max': 0, 'order': []}\n"
            "if os.path.isfile(state):\n"
            "    data = json.load(open(state, encoding='utf-8'))\n"
            "data['current'] = int(data.get('current') or 0) + 1\n"
            "data['max'] = max(int(data.get('max') or 0), data['current'])\n"
            "seed = sys.argv[sys.argv.index('--seed') + 1] if '--seed' in sys.argv else '?'\n"
            "data.setdefault('order', []).append(seed)\n"
            "with open(state, 'w', encoding='utf-8') as handle:\n"
            "    json.dump(data, handle)\n"
            "fcntl.flock(fd, fcntl.LOCK_UN)\n"
            "time.sleep(0.2)\n"
            "out = sys.argv[sys.argv.index('-o') + 1] if '-o' in sys.argv else ''\n"
            "if seed in fail_seeds:\n"
            "    fcntl.flock(fd, fcntl.LOCK_EX)\n"
            "    data = json.load(open(state, encoding='utf-8'))\n"
            "    data['current'] = max(0, int(data.get('current') or 0) - 1)\n"
            "    with open(state, 'w', encoding='utf-8') as handle:\n"
            "        json.dump(data, handle)\n"
            "    fcntl.flock(fd, fcntl.LOCK_UN)\n"
            "    os.close(fd)\n"
            "    sys.exit(1)\n"
            "if out:\n"
            "    with open(out, 'wb') as handle:\n"
            "        handle.write(b'fake-mp4')\n"
            "fcntl.flock(fd, fcntl.LOCK_EX)\n"
            "data = json.load(open(state, encoding='utf-8'))\n"
            "data['current'] = max(0, int(data.get('current') or 0) - 1)\n"
            "with open(state, 'w', encoding='utf-8') as handle:\n"
            "    json.dump(data, handle)\n"
            "fcntl.flock(fd, fcntl.LOCK_UN)\n"
            "os.close(fd)\n"
            "print('progress 40', flush=True)\n"
        )
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(script)
    os.chmod(path, os.stat(path).st_mode | stat.S_IEXEC)
    return path


def _install_issue_164_packs(root: str) -> None:
    """安装带新字段的 scene_video 和 tela_video 清单。

    职责：字段对齐已推送的工具包。不把真实提示词写进测试。
    参数：``root`` 是临时目录。
    返回值：无。
    副作用：把两个包装进测试用的工具目录。
    """
    from services.tools import packs
    from services.tools.video_host import TELA_QUANT

    def base(name, order):
        return {
            "schema": packs.SCHEMA, "name": name, "version": "0.1.0",
            "description": "检查用的视频工具包。", "order": order, "mutating": True, "confirm": "always",
            "entry": {"kind": "module", "module": "tool.py"},
            "parameters": {"type": "object", "additionalProperties": False, "properties": {}},
            "permissions": {
                "read_local_content": False, "network": False, "write_files": False,
                "send_local_to_model": False, "ui": True,
            },
            "ui": {"title": name, "panel": {"script": "ui/panel.js", "title": name, "mount": "dialog"}},
            "content": {"rating": "adult", "min_age": 18, "label": "成人模式", "confirm": "开启前确认已满 18 岁。"},
        }

    scene = base("scene_video", 17)
    scene["library"] = {"panel_ops": ["protocol_request", "host_request", "read_task_prefs", "request_video", "resource_request"], "host_ops": []}
    scene["protocol"] = {
        "role": "consumer", "transport": "in_process", "network": False, "provider": "keyframe_manager",
        "calls": [
            "list_referable_images", "get_referable_image", "list_video_copy_scenes",
            "get_scene_video_copy", "set_scene_video_copy", "execute_video_task_batch",
        ],
        "resources": ["referable_image_preview", "scene_video_copy_text", "scene_video_copy_write", "video_task_pack"],
        "handoff_provider": "tela_video",
        "handoff_calls": ["create_tela_video_task", "get_tela_video_task", "get_tela_video_result"],
        "handoff_calls_exist_in_host": False,
    }
    scene["tela_handoff"] = {
        "provider": "tela_video", "transport": "in_process", "network": False,
        "default_backend": "comfyui", "backends": ["comfyui", "tela_video"],
        "calls": ["create_tela_video_task", "get_tela_video_task", "get_tela_video_result"],
        "calls_exist_in_host": False,
        "resource_kinds": ["tela_video_task", "tela_video_result"],
        "graph_grant": False, "runner": "tela_render", "one_process_per_task": True, "serve": False,
        "quant": TELA_QUANT, "quant_parameter": False, "frame_rule": "17k+5", "fps": 24,
        "size_multiple": 32, "sandbox_runs_tela": False, "implemented_in": "multimodal-agent-studio",
    }
    scene["host_execution"] = {
        "queue": "shared_comfy", "queue_owner": "host", "submit_prompt": True, "resolves_pixels": True,
        "output": "granted_directory", "fixed_resolution": "768P", "inject_verified": True, "cancel": False,
    }
    tela = base("tela_video", 18)
    tela["library"] = {"panel_ops": ["describe"], "host_ops": [], "protocol_ops": [
        "create_tela_video_task", "get_tela_video_task", "get_tela_video_result",
    ]}
    tela["protocol"] = {
        "role": "provider", "transport": "in_process", "network": False,
        "calls": ["create_tela_video_task", "get_tela_video_task", "get_tela_video_result"],
        "resources": ["tela_video_task", "tela_video_result"],
        "calls_exist_in_host": False,
    }
    tela["host_execution"] = {
        "runner": "tela_render", "one_process_per_task": True, "serve": False, "quant": TELA_QUANT,
        "quant_parameter": False, "sandbox_runs_tela": False, "output": "granted_directory",
        "cancel": False, "implemented_in": "multimodal-agent-studio", "exists_in_host": False,
    }
    extra = dict(scene, surprise=True)
    if not packs.validate_manifest(extra):
        comfy_poc.fail("不认识的清单字段没有被拒绝")
    cancel_scene = json.loads(json.dumps(scene))
    cancel_scene["host_execution"]["cancel"] = True
    cancel_tela = json.loads(json.dumps(tela))
    cancel_tela["host_execution"]["cancel"] = True
    for manifest in (scene, tela, cancel_scene, cancel_tela):
        problems = packs.validate_manifest(manifest)
        if problems:
            comfy_poc.fail(f"{manifest['name']} 清单没有通过：{problems}")
    bad_cancel = json.loads(json.dumps(scene))
    bad_cancel["host_execution"]["cancel"] = "true"
    if not any("cancel" in item for item in packs.validate_manifest(bad_cancel)):
        comfy_poc.fail("非布尔的 host_execution.cancel 没有被拒绝")
    for manifest in (scene, tela):
        folder = os.path.join(root, manifest["name"])
        os.makedirs(os.path.join(folder, "ui"))
        with open(os.path.join(folder, "tool.json"), "w", encoding="utf-8") as handle:
            json.dump(manifest, handle)
        with open(os.path.join(folder, "tool.py"), "w", encoding="utf-8") as handle:
            handle.write("def library(payload, ctx):\n    return {'local_resource': True}\n")
        with open(os.path.join(folder, "ui", "panel.js"), "w", encoding="utf-8") as handle:
            handle.write("MASPanels.define(function(){});\n")
        info = packs.inspect(folder)
        if info["problems"]:
            comfy_poc.fail(f"{manifest['name']} 安装检查失败：{info['problems']}")
        packs.install(folder, info["accept"])
    cancel_folder = os.path.join(root, "scene_video_cancel")
    os.makedirs(os.path.join(cancel_folder, "ui"))
    with open(os.path.join(cancel_folder, "tool.json"), "w", encoding="utf-8") as handle:
        json.dump(cancel_scene, handle)
    with open(os.path.join(cancel_folder, "tool.py"), "w", encoding="utf-8") as handle:
        handle.write("def library(payload, ctx):\n    return {'local_resource': True}\n")
    with open(os.path.join(cancel_folder, "ui", "panel.js"), "w", encoding="utf-8") as handle:
        handle.write("MASPanels.define(function(){});\n")
    cancel_info = packs.inspect(cancel_folder)
    if cancel_info["problems"]:
        comfy_poc.fail(f"host_execution.cancel 为 true 的 scene_video 安装检查失败：{cancel_info['problems']}")


def _tela_body(image: str, segment: str, grant: str, *, seed: int, adult: bool) -> dict:
    """拼一条 tela 任务正文。

    职责：只放句柄和规格。不放文案、像素、路径或量化开关。
    参数：``image``、``segment``、``grant`` 是句柄；``seed`` 是种子；``adult`` 决定图分级。
    返回值：新的 dict。
    副作用：无。
    """
    rating = "adult" if adult else "general"
    return {
        "backend": "tela_video",
        "image_handles": [image],
        "image_ratings": [rating],
        "segment_handle": segment,
        "segment_rating": rating,
        "output_grant": grant,
        "duration_sec": 8,
        "fps": 24,
        "size": "672x992",
        "steps": 20,
        "seed": seed,
        "rating": rating,
        "status": "draft",
    }


def _tela_handoff(body: dict) -> dict:
    """拼一条不启动生成的交接信封。

    职责：和工具包交给宿主的形状一致。确认留在批量执行。
    参数：``body`` 是任务正文。
    返回值：交接对象。
    副作用：无。
    """
    spec = {key: body[key] for key in body if key not in ("backend", "status")}
    return {
        "transport": "in_process", "network": False, "provider": "tela_video",
        "op": "create_tela_video_task", "body": spec, "confirm": False, "audit": True,
        "grant": "grant_record_only", "resource_kind": "tela_video_task",
        "starts_generation": False, "exists_in_host": False,
    }


def _write_fake_tela(root: str, name: str, record_path: str, *, fail: bool) -> str:
    """写一个不生成真实视频的假 tela。

    职责：成功时记下参数、文案和参考图，并写出一个假的 mp4。失败时直接退出。
    参数：``root`` 是临时目录；``name`` 是文件名；``record_path`` 是记录文件；``fail`` 为真时退出码为 1。
    返回值：可执行文件路径。
    副作用：写文件并加上可执行权限。
    """
    import stat

    path = os.path.join(root, name)
    if fail:
        script = "#!/usr/bin/env python3\nimport sys\nsys.exit(1)\n"
    else:
        script = (
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            f"record = {json.dumps(record_path)}\n"
            "argv = sys.argv\n"
            "def val(flag):\n"
            "    return argv[argv.index(flag) + 1] if flag in argv else ''\n"
            "prompt = ''\n"
            "pref = val('--prompt')\n"
            "if pref.startswith('@'):\n"
            "    prompt = open(pref[1:], encoding='utf-8').read()\n"
            "refs = []\n"
            "index = 0\n"
            "while index < len(argv):\n"
            "    if argv[index] == '--ref':\n"
            "        refs.append(open(argv[index + 1], 'rb').read().hex())\n"
            "        index += 2\n"
            "        continue\n"
            "    index += 1\n"
            "entry = {'argv': argv, 'ffmpeg': os.environ.get('TELA_FFMPEG'), 'prompt': prompt, 'refs': refs}\n"
            "with open(record + '.' + val('--seed'), 'w', encoding='utf-8') as handle:\n"
            "    json.dump(entry, handle)\n"
            "print('progress 40', flush=True)\n"
            "out = val('-o')\n"
            "if out:\n"
            "    with open(out, 'wb') as handle:\n"
            "        handle.write(b'fake-mp4')\n"
        )
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(script)
    os.chmod(path, os.stat(path).st_mode | stat.S_IEXEC)
    return path


def _stack_graph(slots: int = 4, extra_nodes: int = 0) -> dict:
    inputs = {"model": ["1", 0], "clip": ["2", 0]}
    for index in range(1, slots + 1):
        inputs[f"lora_{index:02d}"] = "None"
        inputs[f"strength_{index:02d}"] = 1
    graph = {
        "1": {"class_type": "UNETLoader", "inputs": {"unet_name": "base-unet.safetensors"}},
        "2": {"class_type": "CLIPLoader", "inputs": {"clip_name": "clip.safetensors"}},
        "3": {"class_type": "Lora Loader Stack (rgthree)", "inputs": inputs},
        "4": {"class_type": "MiniMaxH3Director", "inputs": {"model": ["3", 0], "clip": ["3", 1]}},
        "5": {"class_type": "DaSiWa_SeedControl", "inputs": {"seed_value": 1}},
    }
    previous = "3"
    next_id = 6
    for _ in range(extra_nodes):
        node_id = str(next_id)
        extra = {"model": [previous, 0], "clip": [previous, 1]}
        for index in range(1, slots + 1):
            extra[f"lora_{index:02d}"] = "None"
            extra[f"strength_{index:02d}"] = 1
        graph[node_id] = {"class_type": "Lora Loader Stack (rgthree)", "inputs": extra}
        graph["4"]["inputs"]["model"] = [node_id, 0]
        graph["4"]["inputs"]["clip"] = [node_id, 1]
        previous = node_id
        next_id += 1
    return graph


def _check_issue_189() -> None:
    """LoRA stack 注入、tela 参数、公开视图和大于 6 MiB 的流式预览。"""
    import http.client
    import shutil
    import tempfile
    import threading

    from services.tools import lora_stack, output_grant, protocol, sandbox, tela_run, video_tasks
    from services.tools.video_host import VideoError

    try:
        lora_stack.normalize_lora_stack([{"name": f"a{i}.safetensors", "strength": 1} for i in range(11)])
        comfy_poc.fail("超过 10 条的 LoRA stack 没有被拒绝")
    except VideoError:
        pass
    try:
        lora_stack.normalize_lora_stack([{"name": "../escape.safetensors", "strength": 1}])
        comfy_poc.fail("路径穿越的 LoRA 名没有被拒绝")
    except VideoError:
        pass
    kept = lora_stack.normalize_lora_stack([
        {"name": "chars\\hero.safetensors", "strength": 0.55},
        {"name": "off.safetensors", "strength": 1, "enabled": False},
    ])
    if kept[0] != {"name": "chars/hero.safetensors", "strength": 0.55, "enabled": True} \
            or kept[1]["enabled"] is not False:
        comfy_poc.fail(f"LoRA stack 规范化不对：{kept}")

    graph = _stack_graph()
    injected = lora_stack.apply_lora_stack(graph, [
        {"name": "one.safetensors", "strength": 0.8, "enabled": True},
        {"name": "skip.safetensors", "strength": 1, "enabled": False},
        {"name": "two.safetensors", "strength": 1.2, "enabled": True},
        {"name": "three.safetensors", "strength": 1, "enabled": True},
        {"name": "four.safetensors", "strength": 0.4, "enabled": True},
        {"name": "five.safetensors", "strength": 0.6, "enabled": True},
    ])
    first = injected["3"]["inputs"]
    if first.get("lora_01") != "one.safetensors" or first.get("strength_01") != 0.8 \
            or first.get("lora_02") != "two.safetensors" or first.get("lora_04") != "four.safetensors":
        comfy_poc.fail(f"第一条 stack 没有按启用顺序写入：{first}")
    chained = [node for node in injected.values() if node.get("class_type") == lora_stack.STACK_CLASS]
    if len(chained) < 2 or chained[-1]["inputs"].get("lora_01") != "five.safetensors":
        comfy_poc.fail(f"槽位不够时没有安全串接：{injected}")
    if injected["4"]["inputs"].get("model") == ["3", 0]:
        comfy_poc.fail("串接后 Director 仍指向旧的 stack 节点")
    if injected["5"]["inputs"].get("seed_value") != 1 or graph["3"]["inputs"]["lora_01"] != "None":
        comfy_poc.fail("注入改了种子节点或原图")
    ten = [{"name": f"n{i}.safetensors", "strength": 1, "enabled": True} for i in range(10)]
    filled = lora_stack.apply_lora_stack(_stack_graph(), ten)
    names = []
    for node in filled.values():
        if node.get("class_type") != lora_stack.STACK_CLASS:
            continue
        for index in range(1, 5):
            value = node["inputs"].get(f"lora_{index:02d}")
            if value and value != "None":
                names.append(value)
    if names != [item["name"] for item in ten]:
        comfy_poc.fail(f"10 条 LoRA 没有全部写入：{names}")

    root = tempfile.mkdtemp(prefix="issue-189-")
    data = os.path.join(root, "data")
    out = os.path.join(root, "out")
    loras = os.path.join(root, "loras")
    os.makedirs(data)
    os.makedirs(out)
    os.makedirs(loras)
    saved = sandbox.DATA_DIR
    sandbox.DATA_DIR = data
    video_tasks.reset_for_tests()
    tela_run.reset_for_tests()
    try:
        with open(os.path.join(loras, "hero.safetensors"), "wb") as handle:
            handle.write(b"lora")
        os.environ["MAS_LORA_DIR"] = loras
        argv = tela_run.build_argv(
            {
                "size": "672x992", "frame_count": 192, "steps": 20, "seed": 7,
                "lora_stack": [
                    {"name": "hero.safetensors", "strength": 0.75, "enabled": True},
                    {"name": "skip.safetensors", "strength": 1, "enabled": False},
                ],
            },
            {
                "executable": os.path.join(root, "tela"),
                "checkpoint": os.path.join(root, "diffusion_models", "base.safetensors"),
                "text_encoder": os.path.join(root, "text"),
                "ffmpeg": os.path.join(root, "ffmpeg"),
            },
            prompt_file=os.path.join(root, "prompt.txt"),
            ref_files=[],
            output_path=os.path.join(out, "clip.mp4"),
        )
        if argv.count("--lora") != 1 or not argv[argv.index("--lora") + 1].endswith("hero.safetensors:0.75:branch") \
                or "skip.safetensors" in " ".join(argv) or "D:\\tela" in " ".join(argv):
            comfy_poc.fail(f"tela LoRA 参数不对：{argv}")
        try:
            tela_run.build_argv(
                {
                    "size": "672x992", "frame_count": 192, "steps": 20, "seed": 7,
                    "lora_stack": [{"name": "../hero.safetensors", "strength": 1, "enabled": True}],
                },
                {
                    "executable": os.path.join(root, "tela"),
                    "checkpoint": os.path.join(root, "base.safetensors"),
                    "text_encoder": os.path.join(root, "text"),
                    "ffmpeg": os.path.join(root, "ffmpeg"),
                },
                prompt_file=os.path.join(root, "prompt.txt"),
                ref_files=[],
                output_path=os.path.join(out, "clip.mp4"),
            )
            comfy_poc.fail("tela 接受了穿越 LoRA 目录的名字")
        except VideoError:
            pass
        nested_root = os.path.join(root, "models")
        nested_ckpt = os.path.join(nested_root, "diffusion_models", "DaSiWa", "model.safetensors")
        nested_loras = os.path.join(nested_root, "loras", "minimaxh3")
        os.makedirs(os.path.dirname(nested_ckpt))
        os.makedirs(nested_loras)
        with open(nested_ckpt, "wb") as handle:
            handle.write(b"ckpt")
        with open(os.path.join(nested_loras, "foo.safetensors"), "wb") as handle:
            handle.write(b"lora")
        os.environ.pop("MAS_LORA_DIR", None)
        found = tela_run.lora_directory({
            "checkpoint": nested_ckpt,
            "executable": os.path.join(root, "tela"),
            "text_encoder": os.path.join(root, "text"),
            "ffmpeg": os.path.join(root, "ffmpeg"),
        })
        if found != os.path.realpath(os.path.join(nested_root, "loras")):
            comfy_poc.fail(f"嵌套 checkpoint 没有向上找到 models/loras：{found}")
        nested_argv = tela_run.build_argv(
            {
                "size": "672x992", "frame_count": 192, "steps": 20, "seed": 7,
                "lora_stack": [{"name": "minimaxh3/foo.safetensors", "strength": 0.8, "enabled": True}],
            },
            {
                "executable": os.path.join(root, "tela"),
                "checkpoint": nested_ckpt,
                "text_encoder": os.path.join(root, "text"),
                "ffmpeg": os.path.join(root, "ffmpeg"),
            },
            prompt_file=os.path.join(root, "prompt.txt"),
            ref_files=[],
            output_path=os.path.join(out, "clip.mp4"),
        )
        nested_flag = nested_argv[nested_argv.index("--lora") + 1]
        if not nested_flag.endswith("foo.safetensors:0.8:branch") or "minimaxh3" not in nested_flag.replace("\\", "/"):
            comfy_poc.fail(f"带子目录的 LoRA 没有解析进 tela 参数：{nested_argv}")
        missing_root = os.path.join(root, "no-loras")
        missing_ckpt = os.path.join(missing_root, "diffusion_models", "DaSiWa", "model.safetensors")
        os.makedirs(os.path.dirname(missing_ckpt))
        with open(missing_ckpt, "wb") as handle:
            handle.write(b"ckpt")
        try:
            tela_run.build_argv(
                {
                    "size": "672x992", "frame_count": 192, "steps": 20, "seed": 7,
                    "lora_stack": [{"name": "minimaxh3/foo.safetensors", "strength": 1, "enabled": True}],
                },
                {
                    "executable": os.path.join(root, "tela"),
                    "checkpoint": missing_ckpt,
                    "text_encoder": os.path.join(root, "text"),
                    "ffmpeg": os.path.join(root, "ffmpeg"),
                },
                prompt_file=os.path.join(root, "prompt.txt"),
                ref_files=[],
                output_path=os.path.join(out, "clip.mp4"),
            )
            comfy_poc.fail("缺少 LoRA 目录时仍拼出了 tela 参数")
        except VideoError as exc:
            if exc.code != "lora_not_listed":
                comfy_poc.fail(f"缺少 LoRA 目录时错误码被收成了 {exc.code}")
        kept = VideoError("lora_not_listed", "宿主还没有配置 LoRA 目录。")
        if kept.code != "lora_not_listed":
            comfy_poc.fail(f"VideoError 吞掉了 lora_not_listed：{kept.code}")
        os.environ["MAS_LORA_DIR"] = loras

        graph_path = os.path.join(root, "graph.json")
        with open(graph_path, "w", encoding="utf-8") as handle:
            json.dump(_stack_graph(), handle)
        store = output_grant.grants()
        output_grant_id = store.grant_directory(out)
        graph_grant = store.grant_api_graph(graph_path)
        task = video_tasks.create("scene_video", {
            "image_handles": ["ver_" + "ab" * 16],
            "segment_handle": "vs_" + "cd" * 16,
            "fps": 24,
            "duration_sec": 5,
            "output_grant": output_grant_id,
            "graph_grant": graph_grant,
            "lora_stack": [{"name": "hero.safetensors", "strength": 0.9, "enabled": True}],
        })
        public = video_tasks.get("scene_video", task["id"])
        dumped = json.dumps(public, ensure_ascii=False)
        if public.get("lora_stack") != [{"name": "hero.safetensors", "strength": 0.9, "enabled": True}] \
                or public.get("model_name") != "base-unet.safetensors" \
                or public.get("graph_display_name") != "graph.json" \
                or "backend" in public and public.get("backend") not in (None, "comfyui") \
                or root in dumped or loras in dumped or "\\" in (public.get("model_name") or ""):
            comfy_poc.fail(f"公开视图没有安全的 model_name / lora_stack：{public}")

        tela_run.set_locations_for_tests({
            "executable": os.path.join(root, "tela"),
            "checkpoint": os.path.join(root, "weights", "tela-base.safetensors"),
            "text_encoder": os.path.join(root, "text"),
            "ffmpeg": os.path.join(root, "ffmpeg"),
        })
        saved_grant = protocol.require_tela_grant
        protocol.require_tela_grant = lambda *_args, **_kwargs: None
        try:
            tela_task = video_tasks.create("scene_video", {
                "backend": "tela_video",
                "image_handles": ["ver_" + "ab" * 16],
                "image_ratings": ["general"],
                "segment_handle": "vs_" + "cd" * 16,
                "segment_rating": "general",
                "output_grant": output_grant_id,
                "duration_sec": 8,
                "fps": 24,
                "size": "672x992",
                "steps": 20,
                "seed": 3,
                "lora_stack": [{"name": "hero.safetensors", "strength": 1, "enabled": True}],
            })
        finally:
            protocol.require_tela_grant = saved_grant
        tela_public = video_tasks.get("scene_video", tela_task["id"])
        if tela_public.get("model_name") != "tela-base.safetensors" \
                or tela_public.get("lora_stack") != [{"name": "hero.safetensors", "strength": 1, "enabled": True}] \
                or tela_public.get("backend") != "tela_video" \
                or root in json.dumps(tela_public):
            comfy_poc.fail(f"tela 公开视图不对：{tela_public}")

        video_tasks.mark_status("scene_video", task["id"], "done")
        big = os.path.join(out, "clip.mp4")
        payload = b"m" * (6 * 1024 * 1024 + 64)
        with open(big, "wb") as handle:
            handle.write(payload)
        video_tasks.note_output_name("scene_video", task["id"], "clip.mp4")
        preview = video_tasks.task_preview("scene_video", task["id"])
        if preview.get("stream") is not True or preview.get("bytes") != len(payload) \
                or preview.get("stream_url") != "/api/tools/scene_video/task-preview/" + task["id"] \
                or "data_url" in preview or out in json.dumps(preview):
            comfy_poc.fail(f"大于 6 MiB 的成片没有走流式预览：{preview}")
        huge = os.path.join(out, "huge.mp4")
        with open(huge, "wb") as handle:
            handle.truncate(256 * 1024 * 1024 + 1)
        video_tasks.note_output_name("scene_video", task["id"], "huge.mp4")
        try:
            video_tasks.task_preview("scene_video", task["id"])
            comfy_poc.fail("超过 256 MiB 的成片仍给出了预览")
        except VideoError as exc:
            if exc.code != "preview_unavailable":
                comfy_poc.fail(f"超限预览错误码不对：{exc.code}")
        video_tasks.note_output_name("scene_video", task["id"], "clip.mp4")

        web_dir = os.path.join(os.path.dirname(__file__), "..", "..", "apps", "web")
        if web_dir not in sys.path:
            sys.path.insert(0, web_dir)
        import server

        class _Pack:
            def effective(self):
                return {"ui"}

        from services import telemetry

        saved_telemetry = telemetry.path()
        app = server.App(data, timeout_sec=5)
        httpd = server.make_httpd(app, port=0)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        saved_pack = server._library_pack
        saved_has = protocol._has_resource
        server._library_pack = lambda _name: _Pack()
        protocol._has_resource = lambda _caller, kind: kind == "video_task_pack"
        try:
            port = httpd.server_address[1]
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", f"/api/tools/scene_video/task-preview/{task['id']}")
            response = conn.getresponse()
            body = response.read()
            if response.status != 200 or body != payload or response.getheader("Accept-Ranges") != "bytes":
                comfy_poc.fail(f"整文件预览路由不对：{response.status} {len(body)}")
            conn.close()
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request(
                "GET", f"/api/tools/scene_video/task-preview/{task['id']}",
                headers={"Range": "bytes=0-15"},
            )
            response = conn.getresponse()
            ranged = response.read()
            if response.status != 206 or ranged != payload[:16] \
                    or response.getheader("Content-Range") != f"bytes 0-15/{len(payload)}":
                comfy_poc.fail(f"Range 预览不对：{response.status} {response.getheader('Content-Range')} {len(ranged)}")
            conn.close()
        finally:
            server._library_pack = saved_pack
            protocol._has_resource = saved_has
            httpd.shutdown()
            httpd.server_close()
            telemetry.configure(saved_telemetry)
    finally:
        os.environ.pop("MAS_LORA_DIR", None)
        tela_run.reset_for_tests()
        video_tasks.reset_for_tests()
        sandbox.DATA_DIR = saved
        shutil.rmtree(root, ignore_errors=True)
    print("issue 189 host ok")


def _check_object_info_cache() -> None:
    """同一地址和令牌的 /object_info 成功结果短时共用；失败不缓存。"""
    import threading
    import urllib.parse
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    hits = {"n": 0, "fail_once": False}

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            return

        def do_GET(self):
            if urllib.parse.urlparse(self.path).path != "/object_info":
                self.send_error(404)
                return
            hits["n"] += 1
            if hits["fail_once"]:
                hits["fail_once"] = False
                payload = b'{"error":"busy"}'
                self.send_response(503)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            payload = json.dumps({"KSampler": {}}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    comfy_client.clear_object_info_cache()
    try:
        first = comfy_client.ComfyClient(base, token="tok-a")
        second = comfy_client.ComfyClient(base, token="tok-a")
        try:
            info_a = first.object_info()
            info_b = second.object_info()
        finally:
            first.close()
            second.close()
        if hits["n"] != 1 or info_a != info_b or "KSampler" not in info_a:
            comfy_poc.fail(f"/object_info 缓存没有命中：hits={hits['n']}")
        other = comfy_client.ComfyClient(base, token="tok-b")
        try:
            other.object_info()
        finally:
            other.close()
        if hits["n"] != 2:
            comfy_poc.fail(f"不同令牌应分开请求 /object_info：{hits['n']}")
        comfy_client.clear_object_info_cache()
        hits["n"] = 0
        hits["fail_once"] = True
        failed = comfy_client.ComfyClient(base, token="tok-a")
        try:
            try:
                failed.object_info()
                comfy_poc.fail("失败的 /object_info 没有抛出")
            except comfy_poc.ComfyFailure:
                pass
            recovered = failed.object_info()
        finally:
            failed.close()
        if hits["n"] != 2 or "KSampler" not in recovered:
            comfy_poc.fail(f"失败的 /object_info 被缓存了：hits={hits['n']}")
    finally:
        comfy_client.clear_object_info_cache()
        httpd.shutdown()
        httpd.server_close()
    print("object_info cache ok")


def _merged_scene_video_manifest() -> dict:
    """合并后的 scene_video 清单，字段对齐跨仓契约。"""
    from services.tools import packs
    from services.tools.video_host import TELA_QUANT

    scene_ops = [
        "protocol_request", "host_request", "read_task_prefs", "request_video", "resource_request", "assets",
    ]
    keyframe_ops = [
        "list_scenes", "read_scene", "read_keyframe", "read_version", "create_scene", "rename_scene",
        "set_scene_description", "set_scene_video_segments", "set_picture_name", "plan_description_keyframes",
        "apply_description_keyframes", "plan_long_text", "apply_long_text", "list_scripts", "read_script",
        "create_script", "save_script", "delete_script", "list_presets", "read_preset", "save_preset",
        "delete_preset", "delete_scene", "reorder_scenes", "create_keyframe", "rename_keyframe",
        "delete_keyframe", "delete_version", "delete_image", "reorder_keyframes", "set_active", "save_version",
    ]
    protocol_ops = [
        "list_referable_images", "get_referable_image", "list_video_copy_scenes",
        "get_scene_video_copy", "set_scene_video_copy",
    ]
    return {
        "schema": packs.SCHEMA, "name": "scene_video", "version": "0.6.0",
        "description": "合并后的场景视频夹具。", "order": 17, "mutating": True, "confirm": "always",
        "entry": {"kind": "module", "module": "tool.py"},
        "parameters": {"type": "object", "additionalProperties": False, "properties": {}},
        "permissions": {
            "read_local_content": False, "network": False, "write_files": True,
            "send_local_to_model": False, "ui": True,
        },
        "ui": {
            "form": True, "preview": True, "title": "场景视频", "run_label": "请求出视频",
            "panel": {
                "script": "ui/panel.js", "style": "ui/panel.css", "title": "场景视频",
                "mount": "dialog", "comfy_image": True,
            },
        },
        "content": {
            "rating": "adult", "min_age": 18, "label": "成人模式",
            "confirm": "开启前确认已满 18 岁。",
        },
        "library": {
            "panel_ops": scene_ops + keyframe_ops,
            "host_ops": ["commit_version"],
            "protocol_ops": protocol_ops,
        },
        "protocol": {
            "role": "consumer", "transport": "in_process", "network": False, "provider": "scene_video",
            "calls": protocol_ops + ["execute_video_task_batch"],
            "resources": [
                "referable_image_preview", "scene_video_copy_text", "scene_video_copy_write", "video_task_pack",
            ],
            "handoff_provider": "tela_video",
            "handoff_calls": ["create_tela_video_task", "get_tela_video_task", "get_tela_video_result"],
            "handoff_calls_exist_in_host": False,
        },
        "tela_handoff": {
            "provider": "tela_video", "transport": "in_process", "network": False,
            "default_backend": "comfyui", "backends": ["comfyui", "tela_video"],
            "calls": ["create_tela_video_task", "get_tela_video_task", "get_tela_video_result"],
            "calls_exist_in_host": False,
            "resource_kinds": ["tela_video_task", "tela_video_result"],
            "graph_grant": False, "runner": "tela_render", "one_process_per_task": True, "serve": False,
            "quant": TELA_QUANT, "quant_parameter": False, "frame_rule": "17k+5", "fps": 24,
            "size_multiple": 32, "sandbox_runs_tela": False, "implemented_in": "multimodal-agent-studio",
        },
        "host_execution": {
            "queue": "shared_comfy", "queue_owner": "host", "submit_prompt": True, "resolves_pixels": True,
            "output": "granted_directory", "fixed_resolution": "768P", "inject_verified": True, "cancel": True,
        },
    }


def _write_pack_files(folder: str, manifest: dict, code: str) -> None:
    os.makedirs(os.path.join(folder, "ui"), exist_ok=True)
    with open(os.path.join(folder, "tool.json"), "w", encoding="utf-8") as handle:
        json.dump(manifest, handle)
    with open(os.path.join(folder, "tool.py"), "w", encoding="utf-8") as handle:
        handle.write(code)
    with open(os.path.join(folder, "ui", "panel.js"), "w", encoding="utf-8") as handle:
        handle.write("MASPanels.define(function(){});\n")
    with open(os.path.join(folder, "ui", "panel.css"), "w", encoding="utf-8") as handle:
        handle.write("/* fixture */\n")


def _tiny_png(width: int, height: int, seed: int = 0) -> bytes:
    import struct
    import zlib

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    rows = bytearray()
    for y in range(height):
        rows.append(0)
        for x in range(width):
            rows.extend(((x + seed) & 255, (y * 3 + seed) & 255, (x + y + seed) & 255))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(bytes(rows))) + chunk(b"IEND", b"")


def _write_library(root: str, version_id: str, scene_id: str, frame_id: str, segment_id: str, png: bytes) -> str:
    import hashlib

    from services.tools import protocol

    digest = hashlib.sha256(png).hexdigest()
    os.makedirs(os.path.join(root, "blobs"), exist_ok=True)
    with open(os.path.join(root, "blobs", digest + ".png"), "wb") as handle:
        handle.write(png)
    library = {
        "schema": protocol.LIBRARY_SCHEMA, "revision": 1, "scene_ids": [scene_id],
        "scenes": {scene_id: {
            "id": scene_id, "title": "图", "keyframe_ids": [frame_id],
            "video_segments": [{"id": segment_id, "rating": "general", "text": "一段文案"}],
        }},
        "keyframes": {frame_id: {
            "id": frame_id, "scene_id": scene_id, "picture_name": "Picture 1",
            "version_ids": [version_id], "active_version_id": version_id,
        }},
        "versions": {version_id: {
            "id": version_id, "keyframe_id": frame_id, "status": "generated",
            "image": {"blob": f"blobs/{digest}.png", "sha256": digest, "width": 3, "height": 2},
        }},
    }
    with open(os.path.join(root, "library.json"), "w", encoding="utf-8") as handle:
        json.dump(library, handle)
    return digest


def _check_issue_195() -> None:
    """合并后的 scene_video：自提供协议、旧库迁移、ver_/ri_ 混合任务。"""
    import shutil
    import tempfile

    from services.tools import local_refs, packs, protocol, sandbox
    from services.tools.packs import PackError

    manifest = _merged_scene_video_manifest()
    problems = packs.validate_manifest(manifest)
    if problems:
        comfy_poc.fail(f"合并后的 scene_video 清单没有通过：{problems}")
    if manifest["ui"]["title"] != "场景视频" or manifest["ui"]["panel"]["title"] != "场景视频":
        comfy_poc.fail("合并后的侧栏标题不是「场景视频」")
    if len(manifest["library"]["panel_ops"]) != 38:
        comfy_poc.fail(f"合并后的 panel_ops 数量不对：{len(manifest['library']['panel_ops'])}")

    root = tempfile.mkdtemp(prefix="mas-issue-195-")
    saved_packs = os.environ.get("MAS_TOOLPACKS_DIR")
    saved_data = sandbox.DATA_DIR
    try:
        os.environ["MAS_TOOLPACKS_DIR"] = os.path.join(root, "installed")
        sandbox.DATA_DIR = os.path.join(root, "data")
        protocol.clear_pixels()
        local_refs.reset_for_tests()
        source = os.path.join(root, "scene_video")
        _write_pack_files(
            source, manifest,
            "def library(payload, ctx):\n"
            "    body = (payload or {}).get('body') or {}\n"
            "    op = (payload or {}).get('op')\n"
            "    if op == 'protocol_request':\n"
            "        return {'protocol': {'transport': 'in_process', 'network': False,\n"
            "            'provider': 'scene_video', 'op': body.get('op'),\n"
            "            'body': body.get('body') or {}, 'confirm': True, 'audit': True,\n"
            "            'grant': 'grant_record_only'}}\n"
            "    return {'op': op, 'local_resource': True}\n",
        )
        info = packs.inspect(source)
        if info["problems"] or "write_files" not in info["permissions"] or "write_files" not in info["accept"]:
            comfy_poc.fail(f"合并后的 scene_video 安装审阅没有要求 write_files：{info}")
        if "library.protocol:list_referable_images" not in info["accept"] \
                or "library.host:commit_version" not in info["accept"] \
                or "library.panel:list_scenes" not in info["accept"]:
            comfy_poc.fail(f"合并后的库操作没有进入安装审阅：{info.get('accept')}")
        try:
            packs.install(source, [item for item in info["accept"] if item != "write_files"])
        except PackError as exc:
            if exc.code != "permission_not_accepted":
                comfy_poc.fail(f"没确认 write_files 的错误码不对：{exc.code}")
        else:
            comfy_poc.fail("没确认 write_files 也装上了合并后的 scene_video")
        packs.install(source, info["accept"])
        pack = packs.find("scene_video")
        grant = pack.grant_record()
        if grant.get("protocol", {}).get("provider") != "scene_video":
            comfy_poc.fail(f"授权记录没有记下自提供的 protocol.provider：{grant.get('protocol')}")
        if packs.authorized_protocol(pack).get("provider") != "scene_video":
            comfy_poc.fail("运行时没有读到授权记录里的 protocol.provider")
        if protocol._provider("get_referable_image", caller="scene_video").name != "scene_video":
            comfy_poc.fail("未安装 keyframe_manager 时没有选中自提供的 scene_video")

        version_id = "ver_" + "ab" * 16
        scene_id = "sc_" + "cd" * 16
        frame_id = "kf_" + "ef" * 16
        segment_id = "vs_" + "12" * 16
        png = _tiny_png(3, 2, 4)
        legacy_root = os.path.join(sandbox.DATA_DIR, "toolpack_data", "keyframe_manager")
        os.makedirs(legacy_root, exist_ok=True)
        digest = _write_library(legacy_root, version_id, scene_id, frame_id, segment_id, png)
        source_library = open(os.path.join(legacy_root, "library.json"), "rb").read()
        source_blob = open(os.path.join(legacy_root, "blobs", digest + ".png"), "rb").read()
        dest_root = sandbox.pack_data_dir("scene_video")
        dest_library = os.path.join(dest_root, "library.json")
        dest_blob = os.path.join(dest_root, "blobs", digest + ".png")
        if not os.path.isfile(dest_library) or not os.path.isfile(dest_blob):
            comfy_poc.fail("scene_video 访问数据目录时没有复制旧关键帧库")
        if open(os.path.join(legacy_root, "library.json"), "rb").read() != source_library \
                or open(os.path.join(legacy_root, "blobs", digest + ".png"), "rb").read() != source_blob:
            comfy_poc.fail("迁移改动了原来的 keyframe_manager 目录")
        marker = os.path.join(dest_root, "library.json")
        first_mtime = os.stat(marker).st_mtime_ns
        sandbox.pack_data_dir("scene_video")
        if os.stat(marker).st_mtime_ns != first_mtime:
            comfy_poc.fail("已有 library.json 时迁移又写了一次")

        listed = protocol.handle("scene_video", {"protocol": {
            "op": "list_referable_images", "body": {},
        }})
        listed_text = json.dumps(listed, ensure_ascii=False)
        if listed.get("error") or version_id not in listed_text or "data:image" in listed_text \
                or "host_resolution" in listed_text:
            comfy_poc.fail(f"自提供协议没有列出迁移后的参考图：{listed}")
        loaded = protocol.load_referable_png(version_id)
        if loaded[0] != png or loaded[1] != 3 or loaded[2] != 2:
            comfy_poc.fail(f"迁移后的 ver_ 句柄读不出图：{loaded[1:]} {len(loaded[0])}")
        if protocol.load_segment_text(segment_id) != "一段文案":
            comfy_poc.fail("迁移后的文案段读不出来")

        local_png = _tiny_png(4, 3, 9)
        local_path = os.path.join(root, "local.png")
        with open(local_path, "wb") as handle:
            handle.write(local_png)
        imported = local_refs.import_paths([local_path])
        local_handle = ((imported.get("images") or [{}])[0] or {}).get("handle")
        mixed = protocol.load_referable_png(local_handle)
        if not str(local_handle).startswith("ri_") or mixed[1] != 4 or mixed[2] != 3 \
                or not mixed[0].startswith(b"\x89PNG\r\n\x1a\n"):
            comfy_poc.fail(f"ri_ 本地参考图没有和 ver_ 一起可用：{local_handle}")

        leftover = "ver_" + "99" * 16
        leftover_png = _tiny_png(3, 2, 7)
        leftover_scene = "sc_" + "88" * 16
        leftover_frame = "kf_" + "77" * 16
        leftover_segment = "vs_" + "66" * 16
        _write_library(legacy_root, leftover, leftover_scene, leftover_frame, leftover_segment, leftover_png)
        fallback = protocol.load_referable_png(leftover)
        if fallback[0] != leftover_png:
            comfy_poc.fail("主库没有这张图时没有回退到 keyframe_manager 库")

        legacy_src = os.path.join(root, "keyframe_manager")
        legacy_manifest = {
            "schema": packs.SCHEMA, "name": "keyframe_manager", "version": "0.5.0",
            "description": "旧的关键帧提供方。", "mutating": False, "confirm": "never",
            "entry": {"kind": "module", "module": "tool.py"},
            "parameters": {"type": "object", "additionalProperties": False, "properties": {}},
            "permissions": {
                "network": False, "read_local_content": False, "write_files": True,
                "send_local_to_model": False, "ui": True,
            },
            "ui": {"title": "关键帧", "panel": {"script": "ui/panel.js", "title": "关键帧", "mount": "dialog"}},
            "protocol": {"role": "provider", "transport": "in_process", "network": False},
            "library": {"panel_ops": ["list_scenes"], "host_ops": ["commit_version"], "protocol_ops": list(protocol.PROVIDER_OPS)},
        }
        _write_pack_files(legacy_src, legacy_manifest, "def library(payload, ctx):\n    return {'op': 'list_scenes'}\n")
        packs.install(legacy_src, packs.inspect(legacy_src)["accept"])
        chosen = protocol._provider("list_referable_images", caller="scene_video")
        if chosen.name != "scene_video":
            comfy_poc.fail(f"同时装着旧 keyframe_manager 时选错了提供方：{chosen.name}")
        again = protocol.handle("scene_video", {"protocol": {"op": "get_referable_image", "body": {"handle": version_id}}})
        if again.get("error") or version_id not in json.dumps(again):
            comfy_poc.fail(f"两个提供方并存时协议没有走 scene_video：{again}")
        if protocol._provider("create_tela_video_task", required=False) is not None:
            # tela 夹具没装，这里只确认关键帧提供方不会被误当成 tela。
            pass
    finally:
        sandbox.DATA_DIR = saved_data
        if saved_packs is None:
            os.environ.pop("MAS_TOOLPACKS_DIR", None)
        else:
            os.environ["MAS_TOOLPACKS_DIR"] = saved_packs
        shutil.rmtree(root, ignore_errors=True)
    print("issue 195 host merge ok")


def _png_with_text(png: bytes, entries: dict[str, str]) -> bytes:
    """把 tEXt 块插到 IEND 之前。"""
    import struct
    import zlib

    if not png.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("not png")
    chunks = []
    pos = 8
    while pos + 8 <= len(png):
        size = struct.unpack(">I", png[pos:pos + 4])[0]
        tag = png[pos + 4:pos + 8]
        payload = png[pos + 8:pos + 8 + size]
        pos += 12 + size
        if tag == b"IEND":
            break
        chunks.append((tag, payload))
    out = bytearray(b"\x89PNG\r\n\x1a\n")
    for tag, payload in chunks:
        out.extend(struct.pack(">I", len(payload)) + tag + payload)
        out.extend(struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF))
    for key, value in entries.items():
        payload = key.encode("latin-1") + b"\x00" + value.encode("latin-1")
        out.extend(struct.pack(">I", len(payload)) + b"tEXt" + payload)
        out.extend(struct.pack(">I", zlib.crc32(b"tEXt" + payload) & 0xFFFFFFFF))
    out.extend(struct.pack(">I", 0) + b"IEND" + struct.pack(">I", zlib.crc32(b"IEND") & 0xFFFFFFFF))
    return bytes(out)


def _check_keyframe_import() -> None:
    """导入关键帧：选图确认、Comfy/A1111 元数据、无路径返回。"""
    import io
    import shutil
    import tempfile

    from services.tools import host_choice, image_meta, output_grant, packs, sandbox

    comfy_graph = {
        "1": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": "base.safetensors"}},
        "2": {"class_type": "CLIPTextEncode", "inputs": {"text": "a quiet lake", "clip": ["1", 1]}},
        "3": {"class_type": "CLIPTextEncode", "inputs": {"text": "blurry", "clip": ["1", 1]}},
        "4": {"class_type": "Power Lora Loader (rgthree)", "inputs": {
            "model": ["1", 0],
            "lora_1": {"on": True, "lora": "detail.safetensors", "strength": 0.8},
            "lora_2": {"on": False, "lora": "skip.safetensors", "strength": 1},
        }},
        "5": {"class_type": "EmptyLatentImage", "inputs": {"width": 1024, "height": 768, "batch_size": 1}},
        "6": {"class_type": "KSampler", "inputs": {
            "seed": 123456, "steps": 20, "cfg": 7, "sampler_name": "euler", "scheduler": "normal",
            "denoise": 1, "model": ["4", 0], "positive": ["2", 0], "negative": ["3", 0], "latent_image": ["5", 0],
        }},
    }
    plain = _tiny_png(8, 6, 1)
    comfy_png = _png_with_text(plain, {"prompt": json.dumps(comfy_graph)})
    a1111_png = _png_with_text(plain, {"parameters": (
        "a red teapot\nNegative prompt: blurry\nSteps: 18, Seed: 99, Size: 512x768, Model: tea.safetensors, <lora:cup:0.6>"
    )})
    extracted = image_meta.extract_generation(comfy_png, width=8, height=6)
    if extracted.get("prompt") != "a quiet lake" or extracted.get("steps") != 20 or extracted.get("seed") != 123456 \
            or extracted.get("model") != {"mode": "override", "name": "base.safetensors"} \
            or extracted.get("lora_stack") != [{"name": "detail.safetensors", "strength_model": 0.8, "strength_clip": 0.8}] \
            or extracted.get("latent") != {"width": 1024, "height": 768} or extracted.get("metadata_found") is not True:
        comfy_poc.fail(f"Comfy 元数据没有抽全：{extracted}")
    a1111 = image_meta.extract_generation(a1111_png, width=8, height=6)
    if a1111.get("prompt") != "a red teapot" or a1111.get("steps") != 18 or a1111.get("seed") != 99 \
            or a1111.get("model") != {"mode": "override", "name": "tea.safetensors"} \
            or a1111.get("latent") != {"width": 512, "height": 768} \
            or a1111.get("lora", {}).get("name") != "cup":
        comfy_poc.fail(f"A1111 元数据没有抽全：{a1111}")
    bare = image_meta.extract_generation(plain, width=8, height=6)
    if bare.get("metadata_found") is not False or bare.get("prompt") or bare.get("model") != {"mode": "inherit"}:
        comfy_poc.fail(f"无元数据图片没有降级：{bare}")

    root = tempfile.mkdtemp(prefix="mas-kf-import-")
    saved_packs = os.environ.get("MAS_TOOLPACKS_DIR")
    saved_data = sandbox.DATA_DIR
    try:
        os.environ["MAS_TOOLPACKS_DIR"] = os.path.join(root, "installed")
        sandbox.DATA_DIR = os.path.join(root, "data")
        host_choice.reset_for_tests()
        output_grant.clear_audit()
        source = os.path.join(root, "scene_video")
        manifest = _merged_scene_video_manifest()
        manifest["library"]["host_ops"] = ["commit_version", "import_keyframe"]
        _write_pack_files(
            source, manifest,
            "import json, os\n"
            "def library(payload, ctx):\n"
            "    op = (payload or {}).get('op')\n"
            "    body = (payload or {}).get('body') or {}\n"
            "    if op == 'host_request':\n"
            "        return {'local_resource': True, 'host_request': {\n"
            "            'kind': body.get('kind'), 'scene_id': body.get('scene_id'),\n"
            "            'revision': body.get('revision'), 'transport': 'in_process',\n"
            "            'network': False, 'sandbox_receives_path': False}}\n"
            "    if op == 'import_keyframe':\n"
            "        root = os.environ.get('MAS_TOOLPACK_DATA')\n"
            "        path = os.path.join(root, 'imports.json') if root else ''\n"
            "        rows = json.load(open(path, encoding='utf-8')) if path and os.path.isfile(path) else []\n"
            "        rows.append({k: body.get(k) for k in (\n"
            "            'title', 'prompt', 'model', 'lora', 'lora_stack', 'steps', 'latent', 'seed',\n"
            "            'metadata_found', 'image_width', 'image_height', 'thumb_width', 'thumb_height')})\n"
            "        if path:\n"
            "            json.dump(rows, open(path, 'w', encoding='utf-8'))\n"
            "        rev = body.get('revision') if isinstance(body.get('revision'), int) else 0\n"
            "        n = len(rows)\n"
            "        return {'revision': rev + 1, 'keyframe': {'id': 'kf_' + ('0' * 31) + str(n), 'title': body.get('title')},\n"
            "                'version': {'id': 'ver_' + ('0' * 31) + str(n), 'prompt': body.get('prompt'),\n"
            "                            'metadata_found': body.get('metadata_found') is True}}\n"
            "    return {'op': op}\n",
        )
        info = packs.inspect(source)
        if info["problems"] or "library.host:import_keyframe" not in info["accept"]:
            comfy_poc.fail(f"导入关键帧夹具不合格：{info['problems']} {info.get('accept')}")
        packs.install(source, info["accept"])

        picked_dir = os.path.join(root, "picked")
        os.makedirs(picked_dir)
        files = {
            "comfy.png": comfy_png,
            "a1111.png": a1111_png,
            "plain.png": plain,
        }
        paths = []
        for name, raw in files.items():
            path = os.path.join(picked_dir, name)
            with open(path, "wb") as handle:
                handle.write(raw)
            paths.append(path)

        host_choice.set_opener(lambda kind: paths if kind == "pick_keyframe_images" else None)
        chosen = host_choice.choose("pick_keyframe_images")
        dumped_choice = json.dumps(chosen, ensure_ascii=False)
        if chosen.get("display_names") != ["comfy.png", "a1111.png", "plain.png"] \
                or picked_dir in dumped_choice or "path" in chosen:
            comfy_poc.fail(f"关键帧选图把路径交出去了：{chosen}")

        web_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "apps", "web"))
        if web_dir not in sys.path:
            sys.path.insert(0, web_dir)
        import server as web_server

        class _Tools:
            @staticmethod
            def effective(_name):
                return {}

        class _App:
            tools = _Tools()

        class _Handler:
            def __init__(self, payload: bytes):
                self.headers = {"Content-Type": "application/json", "Content-Length": str(len(payload))}
                self.rfile = io.BytesIO(payload)
                self.wfile = io.BytesIO()
                self.status = None

            def send_response(self, status):
                self.status = status

            def send_header(self, *_args):
                return None

            def end_headers(self):
                return None

        def post(document: dict):
            raw = json.dumps(document).encode("utf-8")
            handler = _Handler(raw)
            web_server._tool_library_route(handler, _App(), "POST", "scene_video")
            text = handler.wfile.getvalue().decode("utf-8")
            return handler.status, json.loads(text), text

        scene_id = "sc_" + "ab" * 16
        status, denied, raw = post({
            "op": "host_request", "host_choice": chosen["choice"],
            "body": {"kind": "pick_keyframe_images", "scene_id": scene_id, "revision": 3},
        })
        if denied.get("code") != "confirm_required" or picked_dir in raw:
            comfy_poc.fail(f"未确认的关键帧导入不该执行：{status} {raw[:240]}")

        overflow_paths = []
        for index in range(17):
            path = os.path.join(picked_dir, f"overflow-{index:02d}.png")
            with open(path, "wb") as handle:
                handle.write(plain)
            overflow_paths.append(path)
        host_choice.set_opener(lambda kind: overflow_paths if kind == "pick_keyframe_images" else None)
        chosen = host_choice.choose("pick_keyframe_images")
        status, overflow, raw = post({
            "op": "host_request", "confirmed": True, "host_choice": chosen["choice"],
            "body": {"kind": "pick_keyframe_images", "scene_id": scene_id, "revision": 3},
        })
        imports_path = os.path.join(sandbox.pack_data_dir("scene_video"), "imports.json")
        overflow_message = str(overflow.get("message") or "")
        if status != 400 or overflow.get("code") != "request_invalid" \
                or "16" not in overflow_message or "17" not in overflow_message \
                or "分批导入" not in overflow_message \
                or picked_dir in raw or any(path in raw for path in overflow_paths) \
                or os.path.isfile(imports_path):
            comfy_poc.fail(f"超过 16 张关键帧不该静默截断：{status} {raw[:400]}")
        if not any(
            item.get("op") == "pick_keyframe_images" and item.get("ok") is False
            and item.get("error_code") == "request_invalid"
            for item in output_grant.audit_log()
        ):
            comfy_poc.fail("超过 16 张关键帧没有记失败审计")

        host_choice.set_opener(lambda kind: paths if kind == "pick_keyframe_images" else None)
        chosen = host_choice.choose("pick_keyframe_images")
        status, imported, raw = post({
            "op": "host_request", "confirmed": True, "host_choice": chosen["choice"],
            "body": {"kind": "pick_keyframe_images", "scene_id": scene_id, "revision": 3},
        })
        rows = imported.get("imported") if isinstance(imported, dict) else None
        if status != 200 or not isinstance(rows, list) or len(rows) != 3 or imported.get("revision") != 6 \
                or [item.get("metadata_found") for item in rows] != [True, True, False] \
                or picked_dir in raw or "image_b64" in raw or "thumb_b64" in raw \
                or any("/" in json.dumps(item) or "\\" in json.dumps(item) for item in rows):
            comfy_poc.fail(f"关键帧导入结果不对：{status} {raw[:400]}")
        stored = json.load(open(os.path.join(sandbox.pack_data_dir("scene_video"), "imports.json"), encoding="utf-8"))
        if stored[0].get("prompt") != "a quiet lake" or stored[1].get("prompt") != "a red teapot" \
                or stored[2].get("metadata_found") is not False or stored[0].get("title") != "comfy":
            comfy_poc.fail(f"工具包没有收到抽出的参数：{stored}")
        if not any(item.get("op") == "pick_keyframe_images" and item.get("ok") is True for item in output_grant.audit_log()):
            comfy_poc.fail("关键帧导入没有记审计")
        panels_js = open(os.path.join(web_dir, "static", "panels.js"), encoding="utf-8").read()
        if "pick_keyframe_images" not in panels_js \
                or "确认由宿主导入这些关键帧图片并读取其中的提示词和 workflow 参数。路径不会进入面板。" not in panels_js:
            comfy_poc.fail("宿主页面没有接上关键帧导入确认")
    finally:
        host_choice.reset_for_tests()
        sandbox.DATA_DIR = saved_data
        if saved_packs is None:
            os.environ.pop("MAS_TOOLPACKS_DIR", None)
        else:
            os.environ["MAS_TOOLPACKS_DIR"] = saved_packs
        shutil.rmtree(root, ignore_errors=True)
    print("keyframe import ok")


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure:
            reconfigure(encoding="utf-8", errors="replace")
    # 离线检查只读模板，不连 ComfyUI；没有本机 config.json 时用仓库里的示例配置。
    if not os.environ.get("COMFY_CONFIG"):
        from services.tools._support import COMFY_DIR

        if not os.path.isfile(os.path.join(COMFY_DIR, "config.json")):
            os.environ["COMFY_CONFIG"] = os.path.join(COMFY_DIR, "config.example.json")
    self_check()
    print("tools check ok")


if __name__ == "__main__":
    main()
