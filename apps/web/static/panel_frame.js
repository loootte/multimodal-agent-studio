// 沙箱 iframe 里的面板桥（宿主自己的代码）。/api/tools/<name>/ui/frame 把它和第三方面板脚本按哈希内联进同一个文档。
// 面板照样调用 MASPanels.define(mount)，拿到的 api 和同源面板一样，只是每个调用都经 postMessage 交给宿主页面
// （apps/web/static/panels.js）去做。iframe 不同源、没有 Cookie、CSP 禁止联网，面板没有别的路可走。
(() => {
  const host = window.parent;
  const HANDLE = /^(c|a|art)_[0-9a-f]{32}$/;
  // 授权名单由宿主在 panel-init 里给出。没有名单就不能调用库操作。
  let libraryOps = new Set();
  let hostOps = new Set();
  let protocolCall = new Set();
  const pending = new Map();
  let seq = 0;
  let info = null;
  let mountFn = null;
  let started = false;

  function attachFrameVideo(result, buffer) {
    if (!(buffer instanceof ArrayBuffer) || !result || typeof result !== "object" || result.preview !== "video") {
      return result;
    }
    const media = typeof result.media === "string" && result.media.startsWith("video/") ? result.media : "video/mp4";
    const previewUrl = URL.createObjectURL(new Blob([buffer], { type: media }));
    return { ...result, preview_url: previewUrl, data_url: previewUrl };
  }

  function call(method, ...args) {
    return new Promise((resolve, reject) => {
      const id = ++seq;
      pending.set(id, { resolve, reject });
      host.postMessage({ mas: "panel-call", id, method, args }, "*");
    });
  }

  window.addEventListener("message", (event) => {
    if (event.source !== host) return;
    const data = event.data;
    if (!data || typeof data !== "object") return;
    if (data.mas === "panel-init" && !info && data.tool && typeof data.tool === "object") {
      info = Object.freeze({ ...data.tool });
      libraryOps = new Set(Array.isArray(data.library_ops) ? data.library_ops.filter((name) => typeof name === "string") : []);
      hostOps = new Set(Array.isArray(data.host_ops) ? data.host_ops.filter((name) => typeof name === "string") : []);
      protocolCall = new Set(Array.isArray(data.protocol_call) ? data.protocol_call.filter((name) => typeof name === "string") : []);
      start();
    } else if (data.type === "video_tasks" && Array.isArray(data.tasks)) {
      // 宿主每秒只送一批公开任务视图。面板自己听这条消息；这里只补一条批量事件，不再拆成逐条。
      window.dispatchEvent(new CustomEvent("mas-video-tasks", { detail: data.tasks }));
    } else if (data.mas === "panel-reply" && pending.has(data.id)) {
      const waiter = pending.get(data.id);
      pending.delete(data.id);
      if (data.ok) {
        waiter.resolve(attachFrameVideo(data.result, data.buffer));
      } else {
        const error = new Error((data.error && data.error.message) || "出错了。");
        error.code = data.error && data.error.code;
        waiter.reject(error);
      }
    }
  });

  window.MASPanels = Object.freeze({
    define(mount) {
      if (typeof mount !== "function" || mountFn) return;
      mountFn = mount;
      start();
    },
  });

  function start() {
    if (started || !info || !mountFn) return;
    started = true;
    const api = Object.freeze({
      tool: info,
      catalog: () => call("catalog"),
      preview: (fields) => call("preview", fields),
      run: (request) => call("run", request),
      library(op, body) {
        const name = typeof op === "string" ? op : "";
        if (hostOps.has(name)) {
          const error = new Error("这个操作只能由宿主调用。");
          error.code = "host_only";
          return Promise.reject(error);
        }
        if (!libraryOps.has(name)) {
          const error = new Error("不认识的操作。");
          error.code = "invalid_parameter";
          return Promise.reject(error);
        }
        const payload = body && typeof body === "object" && !Array.isArray(body) ? body : {};
        return call("library", name, payload);
      },
      protocol(message) {
        const msg = message && typeof message === "object" ? message : {};
        const method = typeof msg.method === "string" ? msg.method : "";
        const params = msg.params && typeof msg.params === "object" ? msg.params : {};
        const name = typeof params.name === "string" ? params.name : "";
        if (method !== "tools/list" && method !== "tools/call") {
          const error = new Error("这个协议方法没有实现。");
          error.code = "protocol_not_implemented";
          return Promise.reject(error);
        }
        if (method === "tools/call" && !protocolCall.has(name)) {
          const error = new Error("这项协议能力没有授权。");
          error.code = "protocol_not_granted";
          return Promise.reject(error);
        }
        return call("protocol", msg);
      },
      confirm: (text) => call("confirm", String(text || "")),
      notify: (text) => call("notify", String(text || "")),
      close: () => call("close"),
      handle: Object.freeze({ is: (value) => HANDLE.test(String(value || "")) }),
    });
    const root = document.getElementById("mas-panel-root");
    mountFn(root, api);
    const report = () => {
      const layout = root && root.dataset.layout === "split" ? "split" : "";
      host.postMessage({ mas: "panel-size", height: document.documentElement.scrollHeight, layout }, "*");
    };
    if (window.ResizeObserver) new ResizeObserver(report).observe(document.body);
    report();
  }

  host.postMessage({ mas: "panel-ready" }, "*");
})();
