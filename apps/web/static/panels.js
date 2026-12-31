// 工具面板宿主（ui.panel，见 docs/tool-code-contract.md「网页面板」）。这里没有任何具体工具的代码：
// 读 /api/tools 的 form_tools，凡是带 panel 的工具都在侧栏加一个入口，打开时把面板挂进通用对话框 #tool-panel。
//
// 面板接口（mount(el, api) 拿到的 api）：
//   api.tool              工具简介（name、title、rating、label、min_age、local_only、run_label），只读
//   api.catalog()         → 表单目录（工具 catalog() 的结果，宿主守卫过）
//   api.preview(fields)   → {prompt, summary, ...}（宿主守卫过）
//   api.run({fields, count, aspect_ratio, backend, privacy, seed?, character?, inline?})
//                         在当前会话里出图；宿主补上分级确认、强制只能本机。
//                         inline:true 时不关面板，返回 {images:[{data_url}]}；否则关掉面板，返回是否已提交。
//   api.confirm(text)     → true/false（宿主弹的确认框）
//   api.notify(text)      在对话框底部显示一行宿主提示
//   api.library(op, body) 已安装面板的库操作 → POST /api/tools/<name>/library。能调用哪些 op 由宿主给的授权名单决定。
//   api.protocol(message) 本机协议（MCP 形状的 JSON-RPC）→ POST /api/tools/<name>/protocol。
//                         能调用哪些名字由授权记录里的 protocol.call 决定。需要确认的调用由宿主弹窗。
//                         不把路径和像素交给面板。iframe 只经 postMessage，不自己 fetch。
//   api.close()           关掉面板
//   api.handle.is(value)  value 是不是本地内容句柄（面板只会见到句柄，拿不到本地内容本身）
//   api.draft             只给内置、声明了 ui.panel.local_draft、并且是从对话里（tool.panel 事件）打开的面板：
//     .handle             这份本地草稿的句柄
//     .read()             → 草稿正文（本机网页 ↔ 宿主，不经对话模型）
//     .save(text)         原句柄保存编辑后的正文
//     .generate({text, count, aspect_ratio, backend})  先保存再按这枚句柄出图（宿主出图路径，规则同表单 privacy=local）
//   已安装工具的面板（iframe）永远没有 draft，FRAME_CALLS 里也没有。
//
// ui.panel.launcher=chat 的面板不在侧栏加入口，只能由对话里的 tool.panel 事件经 MASPanels.openFor 打开。
//
// 内置工具的面板同源加载：<script src="/api/tools/<name>/ui/<file>" data-tool="<name>">，
// 面板调用 MASPanels.define(mount)，宿主按 data-tool 认领。已安装（第三方）工具的面板只在
// <iframe sandbox="allow-scripts"> 里运行（不同源、没有 Cookie、CSP 禁止联网），api 经 postMessage 转过来。
(() => {
  const registry = new Map();
  const waiting = new Map();
  const HANDLE = /^(c|a|art)_[0-9a-f]{32}$/;
  const FIELD = /^[a-z][a-z0-9_]{0,47}$/;
  const SESSION = /^s_[0-9a-f]{32}$/;
  const DRAFT_MAX = 8000;
  const FRAME_CALLS = new Set(["catalog", "preview", "run", "confirm", "notify", "close", "library", "protocol"]);
  const dialog = document.querySelector("#tool-panel");
  const body = document.querySelector("#tool-panel-body");
  const hostNote = document.querySelector("#tool-panel-note");
  const launchers = document.querySelector("#tool-panels");
  let active = null;

  window.MASPanels = Object.freeze({
    define(mount) {
      const script = document.currentScript;
      const name = script && script.dataset ? script.dataset.tool : "";
      if (!name || typeof mount !== "function" || registry.has(name)) return;
      registry.set(name, mount);
      const done = waiting.get(name);
      if (done) done.resolve();
    },
    // 宿主页面（app.js）在收到 tool.panel 事件时调用；context 只认 {handle, session_id}。
    openFor(name, context) {
      if (typeof name !== "string" || !name) return;
      const ctx = context && typeof context === "object" ? context : {};
      const handle = HANDLE.test(String(ctx.handle || "")) && String(ctx.handle).startsWith("c_") ? String(ctx.handle) : "";
      const sessionId = SESSION.test(String(ctx.session_id || "")) ? String(ctx.session_id) : "";
      open({ name, title: name }, handle && sessionId ? { handle, sessionId } : null);
    },
  });

  async function call(method, path, payload) {
    const response = await fetch(path, {
      method,
      headers: payload ? { "Content-Type": "application/json" } : {},
      body: payload ? JSON.stringify(payload) : undefined,
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) {
      const error = new Error(data.message || "出错了。");
      error.code = data.code;
      throw error;
    }
    return data;
  }

  function say(text) {
    hostNote.textContent = text ? String(text).slice(0, 500) : "";
    hostNote.hidden = !text;
  }

  function choiceError(kind, message, code) {
    const error = new Error(message);
    const fallback = kind === "pick_comfy_api_graph" ? "pack_not_director"
      : (kind === "pick_reference_images" || kind === "pick_keyframe_images") ? "request_invalid" : "output_dir_not_granted";
    error.code = code || fallback;
    return error;
  }

  const HOST_PICK_KINDS = new Set(["pick_output_directory", "pick_comfy_api_graph", "pick_reference_images", "pick_keyframe_images"]);

  function pathlessName(value) {
    return typeof value === "string" && value && !/[\\/]/.test(value) && !value.includes("..");
  }

  async function chooseHostGrant(kind, posted, base) {
    // 只有选目录、选 API 图和选本地参考图才走系统选择。读偏好不弹窗。路径只留在宿主进程。
    // 已记住的输出目录直接复用。只有 body.replace === true 才再弹系统文件夹框。
    if (!HOST_PICK_KINDS.has(kind)) {
      throw choiceError(kind, "未知的宿主请求。", "request_invalid");
    }
    const replace = Boolean(posted.body && posted.body.replace === true);
    if (kind === "pick_output_directory" && !replace) {
      const prefs = await call("POST", `${base}/library`, {
        op: "host_request",
        body: { kind: "read_task_prefs" },
      });
      const grant = prefs && prefs.output_grant;
      if (typeof grant === "string" && /^od_[0-9a-f]{32}$/.test(grant)) {
        const shown = typeof prefs.output_display_name === "string" ? prefs.output_display_name : "";
        return { output_grant: grant, display_name: shown };
      }
    }
    const which = kind;
    const chosen = await call("POST", "/api/host/choose", { kind: which, replace });
    const name = chosen && typeof chosen.display_name === "string" ? chosen.display_name : "";
    const listed = chosen && Array.isArray(chosen.display_names) ? chosen.display_names : [name];
    if (!chosen || typeof chosen.choice !== "string" || !pathlessName(name)
        || listed.some((item) => !pathlessName(item))
        || chosen.path || chosen.host_path) {
      throw choiceError(which, "还没有选择。");
    }
    const confirmText = which === "pick_keyframe_images"
      ? ("确认由宿主导入这些关键帧图片并读取其中的提示词和 workflow 参数。路径不会进入面板。\n" + listed.join("\n"))
      : which === "pick_reference_images"
      ? ("确认由宿主导入这些参考图。路径不会进入面板。\n" + listed.join("\n"))
      : "确认由宿主保存这项授权。路径不会进入面板。";
    if (!window.confirm(confirmText)) {
      await call("POST", "/api/host/choose/cancel", { choice: chosen.choice }).catch(() => {});
      throw choiceError(which, "这次选择需要确认。", "confirm_required");
    }
    posted.host_choice = chosen.choice;
    posted.confirmed = true;
    return call("POST", `${base}/library`, posted);
  }

  function characterPayload(value) {
    if (!value || typeof value !== "object" || Array.isArray(value)) return null;
    let copy;
    try {
      copy = JSON.parse(JSON.stringify(value));
    } catch (_error) {
      return null;
    }
    if (!copy || typeof copy !== "object" || Array.isArray(copy)) return null;
    if (JSON.stringify(copy).length > 20000) throw new Error("角色资料太大。");
    return copy;
  }

  function cleanFields(fields) {
    const out = {};
    if (!fields || typeof fields !== "object") return out;
    for (const [key, value] of Object.entries(fields).slice(0, 64)) {
      if (FIELD.test(key) && typeof value === "string" && value.length <= 2000) out[key] = value;
    }
    return out;
  }

  function toolInfo(tool) {
    const keys = ["name", "title", "rating", "label", "min_age", "local_only", "run_label", "version"];
    const out = {};
    for (const key of keys) if (tool[key] !== undefined) out[key] = tool[key];
    return Object.freeze(out);
  }

  function draftText(text) {
    const value = typeof text === "string" ? text.trim() : "";
    if (!value) throw new Error("提示词不能是空的。");
    if (value.length > DRAFT_MAX) throw new Error(`提示词最多 ${DRAFT_MAX} 个字。`);
    return value;
  }

  function makeDraft(tool, draft) {
    const path = `/api/sessions/${draft.sessionId}/tools/${encodeURIComponent(tool.name)}/drafts/${draft.handle}`;
    return Object.freeze({
      handle: draft.handle,
      async read() {
        const data = await call("GET", path);
        return typeof data.text === "string" ? data.text : "";
      },
      async save(text) {
        const data = await call("POST", path, { text: draftText(text) });
        return { ok: data.ok === true, size: data.size };
      },
      async generate(request) {
        const r = request && typeof request === "object" ? request : {};
        const n = Number(r.count);
        if (!Number.isInteger(n) || n < 1 || n > 20) throw new Error("张数要是 1 到 20。");
        const backend = r.backend === "remote" ? "remote" : "local";
        const payload = {
          text: draftText(r.text),
          count: n,
          aspect_ratio: typeof r.aspect_ratio === "string" ? r.aspect_ratio.slice(0, 10) : "1:1",
          backend,
        };
        if (!window.MASHost || typeof window.MASHost.runToolDraft !== "function") throw new Error("页面还没准备好。");
        if (window.MASHost.busy()) throw new Error("这一轮还没结束，等它结束再出图（可以先保存）。");
        const where = backend === "local" ? "本机 ComfyUI" : "第三方出图";
        const label = `${tool.title}出图（本地提示词，${n} 张，${where}）`;
        dialog.close();
        return Boolean(await window.MASHost.runToolDraft(draft.sessionId, `${path}/generate`, payload, label));
      },
    });
  }

  function makeApi(tool, session, draft) {
    const base = `/api/tools/${encodeURIComponent(tool.name)}`;
    const rated = tool.rating === "adult";
    const extra = draft && tool.panel && tool.panel.local_draft === true && !tool.panel.isolated && tool.builtin === true
      ? { draft: makeDraft(tool, draft) } : {};
    return Object.freeze({
      ...extra,
      tool: toolInfo(tool),
      catalog: () => call("GET", `${base}/catalog`),
      preview: (fields) => call("POST", `${base}/preview`, { fields: cleanFields(fields) }),
      async run(request) {
        const r = request && typeof request === "object" ? request : {};
        const n = Number(r.count);
        if (!Number.isInteger(n) || n < 1 || n > 20) throw new Error("张数要是 1 到 20。");
        const backend = r.backend === "remote" ? "remote" : "local";
        if ((rated || tool.local_only) && backend !== "local") throw new Error(`“${tool.label || tool.title}”只能用本机 ComfyUI 出图。`);
        const inline = r.inline === true;
        const payload = {
          fields: cleanFields(r.fields),
          count: n,
          aspect_ratio: typeof r.aspect_ratio === "string" ? r.aspect_ratio.slice(0, 10) : "1:1",
          backend,
          privacy: r.privacy === "local" ? "local" : "chat",
        };
        if (Number.isInteger(r.seed) && r.seed >= 0 && r.seed <= 2147483647) payload.seed = r.seed;
        if (r.character !== undefined) {
          const character = characterPayload(r.character);
          if (character) payload.character = character;
        }
        if (inline) payload.inline = true;
        if (rated) payload.confirmed = session.confirmed === true; // 只认宿主自己弹的确认
        const where = backend === "local" ? "本机 ComfyUI" : "第三方出图";
        const mode = rated ? `${tool.label}，` : "";
        const label = payload.privacy === "local"
          ? `${tool.title}出图（${mode}本地提示词，${n} 张，${where}）`
          : `${tool.title}出图（${mode}${n} 张，${where}）`;
        if (!window.MASHost || typeof window.MASHost.runFormTool !== "function") throw new Error("页面还没准备好。");
        // 连续出图在宿主里排队。忙着时等待，不把这一张立刻标失败，也不关掉面板。
        if (!inline) dialog.close();
        const result = await window.MASHost.runFormTool(tool.name, payload, label);
        if (!inline) return Boolean(result);
        return result && Array.isArray(result.images) ? { images: result.images } : { images: [] };
      },
      library(op, body) {
        const name = typeof op === "string" ? op : "";
        const allowed = new Set(Array.isArray(tool.panel && tool.panel.library_ops) ? tool.panel.library_ops : []);
        const hostOnly = new Set(Array.isArray(tool.panel && tool.panel.host_ops) ? tool.panel.host_ops : []);
        if (hostOnly.has(name)) {
          const error = new Error("这个操作只能由宿主调用。");
          error.code = "host_only";
          throw error;
        }
        if (!allowed.has(name)) {
          const error = new Error("不认识的操作。");
          error.code = "invalid_parameter";
          throw error;
        }
        const payload = body && typeof body === "object" && !Array.isArray(body) ? body : {};
        const posted = { op: name, body: payload };
        if (name === "host_request" && HOST_PICK_KINDS.has(payload.kind)) {
          return chooseHostGrant(payload.kind, posted, base);
        }
        if (name === "resource_request" && payload.op === "delete") {
          const status = payload.body && payload.body.status;
          let text = "确认删除这条任务记录。正在生成的任务不能删除，输出目录里的成品会保留。";
          if (status === "draft") text = "确认删除这个草稿任务。";
          if (status === "queued") text = "确认把这条任务移出队列并删除记录。这不会取消正在生成的视频。";
          if (status === "done" || status === "failed") text = "确认删除这条任务记录。输出目录里的成品会保留。";
          if (!window.confirm(text)) {
            const error = new Error("这次删除需要确认。");
            error.code = "confirm_required";
            throw error;
          }
          posted.confirmed = true;
        }
        if (name === "resource_request" && (payload.op === "execute" || payload.op === "execute_batch")) {
          if (!window.confirm("确认提交到本机 Comfy。像素只发给本机 Comfy。")) {
            const error = new Error("提交到本机 Comfy 需要确认。");
            error.code = "confirm_required";
            throw error;
          }
          posted.confirmed = true;
        }
        if (name === "resource_request" && payload.op === "cancel") {
          if (!window.confirm("确认中止这条视频任务。正在生成的会被停下。")) {
            const error = new Error("这次中止需要确认。");
            error.code = "confirm_required";
            throw error;
          }
          posted.confirmed = true;
        }
        return call("POST", `${base}/library`, posted).then((result) => {
          if (tool.panel && tool.panel.isolated) return result;
          return attachHostVideoPreview(tool.name, result);
        });
      },
      protocol(message) {
        const msg = message && typeof message === "object" ? message : {};
        const method = typeof msg.method === "string" ? msg.method : "";
        const params = msg.params && typeof msg.params === "object" ? msg.params : {};
        const name = typeof params.name === "string" ? params.name : "";
        const allowed = new Set(Array.isArray(tool.panel && tool.panel.protocol_call) ? tool.panel.protocol_call : []);
        const needsConfirm = new Set(Array.isArray(tool.panel && tool.panel.protocol_confirm) ? tool.panel.protocol_confirm : []);
        if (method !== "tools/list" && method !== "tools/call") {
          const error = new Error("这个协议方法没有实现。");
          error.code = "protocol_not_implemented";
          throw error;
        }
        if (method === "tools/call" && !allowed.has(name)) {
          const error = new Error("这项协议能力没有授权。");
          error.code = "protocol_not_granted";
          throw error;
        }
        const payload = { jsonrpc: "2.0", id: msg.id == null ? 1 : msg.id, method };
        if (method === "tools/call") {
          const args = params.arguments && typeof params.arguments === "object" && !Array.isArray(params.arguments) ? params.arguments : {};
          payload.params = { name, arguments: args };
          if (needsConfirm.has(name)) {
            if (!window.confirm("这次会在本机读取或写入。像素和目录不会交给面板。")) {
              const error = new Error("这次协议调用需要确认。");
              error.code = "confirm_required";
              throw error;
            }
            payload.confirmed = true;
          }
        }
        return call("POST", `${base}/protocol`, payload);
      },
      confirm: (text) => window.confirm(String(text || "").slice(0, 1000)),
      notify: (text) => say(text),
      close: () => dialog.close(),
      handle: Object.freeze({ is: (value) => HANDLE.test(String(value || "")) }),
    });
  }

  function videoStreamTarget(toolName, result) {
    if (!result || typeof result !== "object" || result.preview !== "video" || result.stream !== true) return null;
    const media = typeof result.media === "string" ? result.media : "";
    const url = typeof result.stream_url === "string" ? result.stream_url : "";
    const allowed = `/api/tools/${encodeURIComponent(toolName)}/task-preview/`;
    if (!media.startsWith("video/") || !url.startsWith(allowed) || url.includes("..") || url.includes("\\")) return null;
    return { media, url };
  }

  async function fetchVideoBuffer(toolName, result) {
    const target = videoStreamTarget(toolName, result);
    if (!target) return null;
    const response = await fetch(target.url, { credentials: "same-origin" });
    if (!response.ok) {
      const error = new Error("成片预览读取失败。");
      error.code = "preview_unavailable";
      throw error;
    }
    return { media: target.media, buffer: await response.arrayBuffer() };
  }

  async function fetchPanelVideo(toolName, result) {
    const fetched = await fetchVideoBuffer(toolName, result);
    if (!fetched) return { result, buffer: null };
    return { result, buffer: fetched.buffer };
  }

  async function attachHostVideoPreview(toolName, result) {
    const fetched = await fetchVideoBuffer(toolName, result);
    if (!fetched) return result;
    const blob = new Blob([fetched.buffer], { type: fetched.media });
    const previewUrl = URL.createObjectURL(blob);
    return { ...result, preview_url: previewUrl, data_url: previewUrl };
  }

  function loadStyle(url) {
    if (!url || document.querySelector(`link[data-panel-style="${CSS.escape(url)}"]`)) return;
    const link = document.createElement("link");
    link.rel = "stylesheet";
    link.href = url;
    link.dataset.panelStyle = url;
    document.head.append(link);
  }

  function loadScript(tool) {
    if (registry.has(tool.name)) return Promise.resolve();
    if (waiting.has(tool.name)) return waiting.get(tool.name).promise;
    const entry = {};
    entry.promise = new Promise((resolve, reject) => {
      entry.resolve = resolve;
      const script = document.createElement("script");
      script.src = tool.panel.script;
      script.dataset.tool = tool.name;
      script.addEventListener("error", () => {
        waiting.delete(tool.name);
        script.remove();
        reject(new Error("面板脚本加载失败。"));
      });
      script.addEventListener("load", () => {
        if (!registry.has(tool.name)) {
          waiting.delete(tool.name);
          reject(new Error("面板没有调用 MASPanels.define。"));
        }
      });
      document.body.append(script);
    });
    waiting.set(tool.name, entry);
    return entry.promise;
  }

  function mountFrame(tool, api) {
    const frame = document.createElement("iframe");
    frame.setAttribute("sandbox", "allow-scripts");
    frame.setAttribute("referrerpolicy", "no-referrer");
    frame.className = "tool-panel-frame";
    frame.title = tool.panel.title || tool.title;
    const listener = (event) => {
      if (event.source !== frame.contentWindow) return;
      const data = event.data;
      if (!data || typeof data !== "object") return;
      if (data.mas === "panel-ready") {
        const panel = tool.panel || {};
        frame.contentWindow.postMessage({
          mas: "panel-init",
          tool: { ...api.tool },
          library_ops: Array.isArray(panel.library_ops) ? panel.library_ops : [],
          host_ops: Array.isArray(panel.host_ops) ? panel.host_ops : [],
          protocol_call: Array.isArray(panel.protocol_call) ? panel.protocol_call : [],
          protocol_confirm: Array.isArray(panel.protocol_confirm) ? panel.protocol_confirm : [],
        }, "*");
      } else if (data.mas === "panel-size") {
        const height = Math.max(120, Math.min(2000, Number(data.height) || 0));
        frame.style.height = `${height}px`;
        dialog.classList.toggle("tool-panel-split", data.layout === "split");
      } else if (data.mas === "panel-call" && FRAME_CALLS.has(data.method)) {
        const args = Array.isArray(data.args) ? data.args.slice(0, 2) : [];
        Promise.resolve().then(() => api[data.method](...args)).then(
          async (result) => {
            if (!frame.contentWindow) return;
            const packed = await fetchPanelVideo(tool.name, result);
            if (packed.buffer) {
              frame.contentWindow.postMessage(
                { mas: "panel-reply", id: data.id, ok: true, result: packed.result, buffer: packed.buffer },
                "*",
                [packed.buffer],
              );
              return;
            }
            frame.contentWindow.postMessage({ mas: "panel-reply", id: data.id, ok: true, result: packed.result }, "*");
          },
          (error) => frame.contentWindow && frame.contentWindow.postMessage(
            { mas: "panel-reply", id: data.id, ok: false, error: { code: error.code || "error", message: error.message || "出错了。" } }, "*"),
        );
      }
    };
    window.addEventListener("message", listener);
    frame.src = tool.panel.frame;
    body.append(frame);
    let stopped = false;
    let inflight = false;
    const timer = window.setInterval(() => {
      if (stopped || inflight || !frame.contentWindow) return;
      inflight = true;
      call("GET", `/api/tools/${encodeURIComponent(tool.name)}/task-status`).then((data) => {
        if (stopped || !frame.contentWindow) return;
        const tasks = [];
        const rows = data && Array.isArray(data.tasks) ? data.tasks : [];
        for (const task of rows) {
          if (task && typeof task === "object") tasks.push(task);
        }
        frame.contentWindow.postMessage({ type: "video_tasks", tasks }, "*");
      }).catch(() => {}).finally(() => {
        inflight = false;
      });
    }, 1000);
    return () => {
      stopped = true;
      inflight = false;
      window.clearInterval(timer);
      window.removeEventListener("message", listener);
    };
  }

  async function lookup(name) {
    const tools = (await call("GET", "/api/tools")).form_tools || [];
    return tools.find((item) => item.name === name) || null;
  }

  function showBlocked(tool, text) {
    say("");
    body.replaceChildren();
    active = { tool, cleanup: null };
    dialog.setAttribute("aria-label", (tool.panel && (tool.panel.title || tool.title)) || tool.title || "工具");
    if (!dialog.open) dialog.showModal();
    say(text || "这个工具现在不可用。");
  }

  // 同步收尾：跑面板自己的 cleanup，清空正文。dialog 的 close 事件是异步派发的，
  // 不能靠它在「关掉旧的、马上打开新的」时收尾，否则它会晚到、把刚挂上的新面板清空（#101）。
  function teardown() {
    if (active && typeof active.cleanup === "function") {
      try { active.cleanup(); } catch (_error) { /* 面板自己的收尾出错不影响关闭 */ }
    }
    active = null;
    body.replaceChildren();
    dialog.classList.remove("tool-panel-split");
    say("");
  }

  let opening = 0; // 每次 open 领一个号；await 回来发现号变了（又开了别的/用户关了）就放弃，不往正文里挂旧面板
  let selfClosed = 0; // open() 自己关掉旧面板的次数；对应的 close 事件晚到时只认领、不收尾

  async function open(tool, draft) {
    const ticket = ++opening;
    if (dialog.open) {
      selfClosed += 1;
      dialog.close();
    }
    teardown();
    let fresh = tool;
    try {
      fresh = (await lookup(tool.name)) || tool;
    } catch (_error) {
      fresh = tool;
    }
    if (ticket !== opening) return;
    if (!fresh.panel || fresh.unavailable) {
      showBlocked(fresh, fresh.unavailable || "这个工具现在不可用。");
      return;
    }
    const session = { confirmed: false };
    if (fresh.rating === "adult") {
      if (!window.confirm(fresh.confirm || `开启“${fresh.label || fresh.title}”？`)) return;
      session.confirmed = true;
    }
    if (ticket !== opening) return;
    say("");
    body.replaceChildren();
    if (fresh.panel.launcher === "chat" && !draft) {
      showBlocked(fresh, "这个面板只能从对话里打开。");
      return;
    }
    const api = makeApi(fresh, session, draft);
    const current = { tool: fresh, cleanup: null, ticket };
    active = current;
    dialog.setAttribute("aria-label", fresh.panel.title || fresh.title);
    if (!dialog.open) dialog.showModal();
    try {
      if (fresh.panel.isolated) {
        current.cleanup = mountFrame(fresh, api);
      } else {
        loadStyle(fresh.panel.style);
        await loadScript(fresh);
        if (ticket !== opening || active !== current || !dialog.open) return;
        const result = registry.get(fresh.name)(body, api);
        if (typeof result === "function") current.cleanup = result;
      }
    } catch (error) {
      if (ticket === opening) say(error.message || "面板打不开。");
    }
  }

  dialog.addEventListener("close", () => {
    if (selfClosed > 0) {
      selfClosed -= 1; // open() 换面板时自己关的，已经同步收尾过
      return;
    }
    if (dialog.open) return; // 保险：新面板已经打开了，别清掉它
    opening += 1; // 用户关掉后，还在加载中的 open 不再挂上来
    teardown();
  });

  async function refresh() {
    let tools = [];
    try {
      tools = (await call("GET", "/api/tools")).form_tools || [];
    } catch (_error) {
      tools = [];
    }
    launchers.replaceChildren();
    for (const tool of tools) {
      if (!tool.panel || tool.unavailable) continue;
      if (tool.panel.launcher === "chat") continue; // 对话唤起的面板没有侧栏入口
      const button = document.createElement("button");
      button.type = "button";
      button.className = "ghost";
      button.dataset.tool = tool.name;
      const title = tool.panel.title || tool.title;
      button.textContent = tool.rating === "adult" ? `${title}（${tool.label || "成人"}，仅本机）` : title;
      button.addEventListener("click", () => open(tool));
      launchers.append(button);
    }
  }

  document.querySelector("#close-tool-panel").addEventListener("click", () => dialog.close());
  document.addEventListener("mas:tools-changed", refresh);
  refresh();
})();
