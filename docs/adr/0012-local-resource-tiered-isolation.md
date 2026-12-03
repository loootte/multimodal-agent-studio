# ADR 0012：本地资源分级隔离（第 15 阶段）

## 状态

提议（草稿）。对应路线图第 15 阶段父 issue [#103](https://github.com/loootte/multimodal-agent-studio/issues/103)，子 issue [#105](https://github.com/loootte/multimodal-agent-studio/issues/105)–[#108](https://github.com/loootte/multimodal-agent-studio/issues/108)。依赖 [ADR 0003](0003-local-data-isolation.md)、[ADR 0004](0004-tool-governance.md)、[ADR 0009](0009-handle-scope-and-egress-audit.md)、[ADR 0011](0011-external-capabilities-isolation.md)。

> 实现说明（15.C #107，ADR 状态不变）：文字「打开盲盒」路径已落地，见 [docs/local-resources.md](../local-resources.md) 与下文「15.C 定稿」。15.A 媒体强隔离、15.B 标签检索、15.D 本地批量处理仍待后续子 issue。本决定仍是提议。

## 背景

第 12 阶段把本地内容收成句柄、出站一律过网关、敏感调用强制确认。第三方模型默认只看到工具契约和不透明句柄。第 15 阶段要在不放松这些规则的前提下，把「分级隔离 + 基于句柄 / 标签的实用工具」写成后续工具应用的指导原则：文字可以有一条受控的打开路径；图片、音频、视频的原始字节默认不进第三方。

校验、摘要、结构化提取需要看见文字；版权、隐私和原始像素 / 波形风险更高。两条路径约束的出站渠道不同，不能用同一套「完全盲盒」或「一律放开」。

## 决定（提议）

### 不放松的机制

- 句柄仍是短时能力令牌：绑定会话、用途、过期；失败码 `handle_not_found` / `handle_expired` / `handle_forbidden`。
- 出站一律经网关：`EGRESS_POLICIES`、本地正文 / 编码 / 指纹检查、出站审计。未确认的正文不得出现在供应商请求里。
- 确认卡由宿主模板生成（`mas.confirm/1`）；`send_local_to_model` 对第三方包仍为硬禁止。
- `remote_local_prompt` 默认 `refuse`。一次 `generate_image` 出一张。
- 本阶段不实现完整的本地小模型推理栈。

### 文字：可控披露（15.C）

文字默认仍走句柄（`retrieve_local` / `list_local_content` 只回公开字段）。打开正文必须同时满足：

1. 用户确认（每次调用都问，不记进「本轮已确认」）。
2. 审计事件（只有句柄前 6 位、模式、用途，无正文）。
3. 按用途限定的句柄：`disclose_local_text` 不在默认 `allowed_tools` 里；确认之后由宿主 `allow_tool` 放开，模型没有这个入口。

披露在本机完成后再交给对话模型：

| 模式 | 本机做什么 | 进入 `chat_completion` 的内容 |
| --- | --- | --- |
| `redacted`（默认） | 正则替换邮箱、电话、身份证号、长数字串为 `[email_1]` 等可逆占位符 | 脱敏后的文字 |
| `summary` | 字数、是否含 PII、标签、约 80 字脱敏预览 | 结构化摘要，无全文 |
| `full` | 原文 | 原文；确认卡 `acknowledge=disclose_full` |

可逆映射只留在本次运行的内存里，不进工具结果、遥测和审计。助手回复展示时把占位符映射回来。

出站：`inspect` / `guard` 对 `chat_completion` 从本地正文索引里减去**已确认披露的那几段文本**（及其指纹）。其它已登记正文、其它渠道（`remote_image` / `comfyui_local` / `toolpack`）照常拦截。未确认的原文不得出现在任何供应商请求里。

第三方清单里的 `send_local_to_model` 仍必须是 `false`。宿主工具 `disclose_local_text` 是确认后的窄例外，不是该权限。

### 媒体：强隔离（15.A，本 issue 不实现）

图片、音频、视频的原始字节默认不进 `chat_completion`、`remote_image`、`toolpack`。本地理解（描述、嵌入、OCR、转写）只把公开字段或新句柄交给模型。受控生成与变体基于句柄在本机完成。导出原始文件要用户明确允许。

约束的出站路径：`chat_completion` 不得含媒体字节；`remote_image` 不得把本地文件字节当参考图发给第三方（本机 ComfyUI 除外，仍走 12.A 审计）。

### 标签检索与批量（15.B / 15.D，本 issue 不实现）

检索只回句柄和公开字段（类型、大小、标签、引用会话），无正文、无文件字节。批量处理留在沙箱内，模型只拿结果句柄。

### 延后

完整的本地小模型推理栈（本地 VLM / 摘要模型）写在 ADR 里延后：15.C 先用本机正则脱敏和结构化摘要。以后若引入本地小模型，仍只把脱敏或结构化结果交给第三方，原始正文不出本机。

## 后果

- 新增内置宿主工具 `disclose_local_text`（`confirm=always`，每次调用都确认）。
- `_GRANTABLE` 增加 `disclose_local_text`；默认 `HANDLE_PURPOSE_TOOLS` 不包含它。
- 出站检查增加「已确认披露」白名单，只作用于对话通道。
- 安全类评测增加 `security.disclose_*`，进门禁。
- 不把文字完全盲盒作为默认或强化目标；不放宽未成年、出站、句柄作用域等已有安全规则。

### 15.C 定稿

- 工具：`toolpacks/builtin/disclose_local_text/tool.json`，`entry.kind=host`，权限只有 `read_local_content`（`send_local_to_model` 仍为 false）。
- 参数：`content_handle` 必填；`mode` 为 `redacted` / `summary` / `full`；`purpose` 为 `summarize` / `extract` / `validate` / `answer`（只进审计）。
- 文件句柄拒绝（`handle_forbidden`）：打开媒体字节是 15.A 的事。
- 拒绝确认返回 `{ok:false, error:{code:user_declined}}`，记 `security.disclose_denied`。
- 同意后记 `security.disclose_granted`（`mode`、`purpose`、`handle_id_prefix`、`char_count`，无正文）。
- 实现：`services/runtime/disclose.py`（脱敏 / 摘要）、`apps/web/chat_run.py`（宿主执行）、`services/gateway/egress.py` 的 `exempt_bodies`。
