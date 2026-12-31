# 工具代码契约（表单工具，`entry.kind: "module"`，issue #86）

一个工具如果一定要用 Python 实现，代码就是**工具目录里的一个 .py 文件**，由 `tool.json` 的 `entry.module` 指明。宿主（网页服务）只按本页的函数签名调用它，不再在 `apps/web/` 里为某个工具写专门的代码。内置的 `character_image` 就是这样实现的（`toolpacks/builtin/character_image/tool.py`）。

普通的模型工具（只有一个 `call(args, config)`）仍用 `entry.kind: "python"`，见 [tool-pack-guide.md](tool-pack-guide.md)。

## 目录

```
my_tool/
  tool.json      清单（schema mas.tool/1）
  tool.py        entry.module 指向的代码；必须在这个目录里（解开符号链接以后也一样）
  presets.json   可选：代码自己读的数据
  ui/            可选：工具自带的网页面板（ui.panel），只放 .js / .css
    panel.js
    panel.css
  README.md      可选
```

- `entry.module` 必须是相对路径、以 `.py` 结尾、不含 `..`；装的时候和每次发现时都用 `realpath` 核对文件确实在工具目录里，否则 `invalid_manifest`（“entry.module 指向工具目录外面。”）。
- 内置工具（`toolpacks/builtin/`）的代码是受审查的仓库代码，在宿主进程里 import（`apps/web/module_tools.load_builtin`，同样做 realpath 检查，改了文件自动重新加载）。
- 安装的工具（`toolpacks/installed/`）的代码**只在沙箱子进程里跑**（`services/tools/sandbox.py`，见 [tool-sandbox.md](tool-sandbox.md)），宿主从不 import 它。

## 清单里多出来的字段

| 字段 | 说明 |
| --- | --- |
| `entry` | `{"kind": "module", "module": "tool.py"}` |
| `ui` | 只给 module 工具。`{"form": true, "preview": true, "title": "定制角色", "run_label": "开始出图", "panel": {...}}`；`form=true` 或带 `panel` 的工具会出现在 `GET /api/tools` 的 `form_tools` 里。`panel` 见下面「网页面板」 |
| `content` | 只给 module 工具。`{"rating": "general"}`（默认）或分级：`{"rating": "adult", "min_age": 18 以上整数, "label": "中文名", "confirm": "开启前弹的确认文字", "chat_keywords": ["…"]}` |

`parameters` 仍是给对话模型的 JSON Schema（字段全是字符串）；`confirm` 一般写 `never`（工具只拼文字，出图还要再经过 `generate_image`）。

## 函数

`ctx` 是纯 JSON：`{"tool": 工具名, "config": 生效配置, "rating": "general"|"adult", "min_age"?: 数字, "label"?: 文字}`。

| 函数 | 什么时候调 | 返回 |
| --- | --- | --- |
| `catalog(ctx)` | 打开表单（`GET /api/tools/<name>/catalog`） | `{"fields": [...], "extra_fields": [...], "defaults": {...}}`。每个字段 `{"name", "label", "options": [{"key", "label", "prompt", "group"?, "minor"?}], "group"?}` |
| `preview(fields, ctx)` | 表单实时预览（`POST /api/tools/<name>/preview`） | 同 `run`；没有 `preview` 时宿主改调 `run` |
| `run(args, ctx)` | 表单出图（`POST /api/sessions/<id>/tools/<name>/run`）或对话里模型调用这个工具 | `{"prompt": 英文提示词, "summary": 中文摘要, "fields": {...}, "used_defaults": [...], "rating"?}`。可以多给 `local_resource: true`（见下） |
| `library(payload, ctx)` | 已安装面板的库（`POST /api/tools/<name>/library`） | `payload` 是 `{"op", "body", "revision"}`，两个参数，不要改成三个。见下「library」 |
| `check_config(config, ctx)` | 可选；设置页保存配置前（只调内置工具的） | `{配置字段: 问题}`，空对象表示没问题 |

- `fields` / `args` 是 `{字段名: 字符串}`：字段名要匹配 `^[a-z][a-z0-9_]{0,47}$`，值是字符串、最长 2000 字，宿主先查过再给你。
- **拒绝**时返回 `{"error": {"code": "小写下划线", "message": "给用户看的中文", "field": "字段名"}}`，不要抛异常；异常一律变成 `tool_error`“工具代码出错了。”，细节不给用户看。
- 只用标准库和工具目录里的文件；安装的工具在沙箱里，联网、写文件、读本地内容都要在 `permissions` 里声明并在安装时授权。

## 宿主守卫（工具代码改不了）

`services/runtime/content_guard.py`（`apps/web/content_guard.py` 只是兼容入口），对**任何**声明了 `content.rating=adult` 的工具都生效，不管代码是内置的还是安装的、代码自己有没有检查。级别由工具安全策略的 `content_guard` 决定，默认 `strict`：

1. 调用前（`check_inputs`）逐个字段查：未成年（中英文词表；“17岁”“16 years old”“十六岁”“age 19”、年龄栏的纯数字，低于 18 或低于 `min_age` 都算）→ `minor_unsafe`；校服 / 教室 / 学生、幼态体型 → `minor_unsafe` 并说明原因；真人、明星、熟人、版权角色（词表、《作品名》、@账号、英文人名）→ `not_original_character`“请只描述原创角色”。普通（general）工具：露骨词 → `unsafe_content`。
2. 调用后（`check_output`）再查最终提示词（同样的规则）；结果的 `rating` 一律以清单为准，工具自称 `general` 也会被改成 `adult`。普通工具拼出露骨提示词 → `unsafe_content`。
3. 表单目录（`filter_catalog`）：分级工具去掉标了 `minor` 或过不了守卫的预设；普通工具去掉露骨预设。
4. 开启：表单提交要带 `confirmed: true`（页面在选中工具时弹 `content.confirm`），否则 400 `confirm_required`；对话里只有用户**这一句**出现 `chat_keywords` 之一，模型调它才放行，否则 `confirm_required`。没写 `chat_keywords` 就只能在表单里用。
5. 只许本机出图：分级内容发第三方出图一律 400 `nsfw_backend_not_allowed`（说明可能违反服务条款），记一条 `egress.blocked`；表单把后端锁在本机 ComfyUI。
6. 结果标记：工件 `rating: "adult"`，文件名加 `adult_` 前缀，SSE `artifact` 事件带 `rating`；本地资源面板可以按分级筛选。

### `library`

沙箱有两道门，都要放行 `library`：`services/tools/sandbox.py` 的 `FUNCTIONS`，以及 `sandbox_runner.py` 里对 `call` / `catalog` / `preview` / `run` / `library` 做 `getattr` 的那个元组。`mcp` 仍走单独的 `_serve_mcp`，不要放进这个元组。名字不在 `FUNCTIONS` 里时，父进程直接返回「不能调用」。在 `FUNCTIONS` 里但不在 runner 元组里时，子进程回 `NoCall`。

调用形式是 `library({"op", "body", "revision"}, ctx)`。面板经 `api.library(op, body)` 发到 `POST /api/tools/<name>/library`。这条路由写在现有 `server._dispatch` 里，桌面令牌仍只在进路由前检查一次。路由自己记 `telemetry.record("web.request", ..., op=op)`，不记 body，不记提示词。

路由在工具具备生效的 `permissions.ui`，并且授权记录里有 `panel_ops` 或 `host_ops` 时存在，否则 404。不要求 `write_files` 才开放这条路由。往该工具数据目录写文件仍然要 `write_files`，沙箱没这项权限就不会给数据目录。宿主不 import 已安装的 `tool.py`。内置 module 工具没有声明库操作时也不开放这条路由。

沙箱的 `protocol_request` 只交回本机协议信封，不读关键帧库。`resource_request` 只交回 `resource` 信封，由宿主落到任务表。宿主收到信封后在本进程执行，再把去掉包装的结果交回面板。列表不弹确认。已授权的资源种类可以在这次面板响应里带上预览像素或文案正文，并且不再逐次确认，但网关每次都记审计。没有授权的调用方仍然只有句柄。选择输出目录和 Director 包仍要确认。响应里没有路径和包正文。

### 库操作名单（`library`）

`tool.json` 可以多一个对象 `library`，只有两个键：

| 键 | 说明 |
| --- | --- |
| `panel_ops` | 面板可以调用的操作名。字符串列表，可省略，省略当作空列表 |
| `host_ops` | 只有宿主能调用的操作名。面板来调是 400 `host_only`，不起沙箱。出图写回库时，宿主调用这份名单里的**第一项** |

操作名和路由用的是同一条：`^[a-z][a-z0-9_]{0,40}$`。每一边最多 40 个，不能重复，两边也不能有同一个名字。其它键是 `invalid_manifest`。

`assets` 若在 `panel_ops` 里，仍由宿主直接回答，不起沙箱：列出 Comfy 模型名和 LoRA 名，响应里没有地址、令牌和工作流路径。相对路径（含子目录）允许，一次定死：LoRA 的 `listed_names` 保留 Comfy 相对子目录并把 `\` 收成 `/`；模型名仍丢掉带分隔符的项。不在这份列表里的 LoRA 名仍是 `lora_not_listed`。写进工作流的 `lora_name` 用 `/object_info` 里的原始字符串：优先与库存的 `/` 名完全相同的项，否则用第一条把 `\` 换成 `/` 后相等的原始项。`assets` 不在授权的 `panel_ops` 里时，宿主不回答。

安装审阅把这些操作逐项列出来（面板操作、仅宿主操作各要勾选）。用户接受后，宿主把当时的两份名单原样抄进 `.granted.json` 的 `library`。运行时白名单**只读这份授权记录**。之后改磁盘上的 `tool.json` 不会让新操作生效；授权记录里没有 `library` 的已安装包，面板库操作都不能调用（包括以前装的包，不会偷偷沿用旧名单）。新操作要改清单并重新安装、重新勾选。内置 module 工具没有安装授权文件，名单来自仓库里的 `tool.json`。

`comfy_image` 出图前，宿主若要核对版本，会调用授权名单里的 `read_version`（body 为 `{version_id}`），从返回的 `version` 取 `prompt`、`model`、`lora`、`steps`、`latent`、`seed` 六个不可变字段。这个名字是 `comfy_image` 契约的一部分。它不在授权名单里时，宿主不调用，按 `library_conflict` 拒绝，也不提交。

### 请宿主贴预览

不要按操作名分支。库的读结果里，一个对象同时满足下面两点，就是「请宿主贴预览」的标记：

- `blob` 匹配 `blobs/<64 位小写十六进制>.png`
- `preview` 是 `full`（全图）或 `thumb`（小图）

宿主先丢掉沙箱结果里每一层 `data_url`，再按先序（对象自身，然后按键的顺序；数组按顺序）走这棵树，把 `data_url` 贴在**标记对象自己**上。全图最多一张，文件不超过 8 MiB；小图可以多张，每张不超过 32 KiB。文件不在，标记上 `image_state` 为 `missing`；超过上限为 `too_large`；都不编码。第一张 `full` 用掉全图名额（即使文件不在或太大），后面的 `full` 不再贴。没有标记的对象，宿主不加 `data_url`，也不改它自己的 `image_state`。

没有宿主实际贴上的预览时，响应不超过 1 MiB，沙箱自己的 `data_url` 不能把上限放到 12 MiB。只有宿主贴上了预览，整段响应才可以到 12 MiB。请求仍是 256 KiB。其它键上的 `data_url` 不算宿主预览。

Key Frame Manager 要在自己的读结果里把全图标在版本图片对象上（`preview: "full"`），把行小图标在小图对象上（`preview: "thumb"`）。宿主不认识 `version.image.blob` 或 `keyframes[i].thumb` 这些路径。

### 出图写回库

任何 `local_resource` 且要写回库的工具走同一套，不按工具名分支：宿主把这一次的新图写入该工具数据目录的 `blobs/<sha256>.png`（先 fsync，再核对哈希），可选再写一份小 PNG（最长边 160，同一套内容寻址）。小图记录是 `{blob, sha256, width, height}`。写失败、文件不在或哈希对不上就省略 `thumb`，仍提交全图。然后调用授权记录 `host_ops` 的第一项，正文仍是：

`{version_id, expect, status, reason, resolved_seed, image}`

`status` 为 `generated`、`cancelled` 或 `failed`。`image` 成功时带 `blob`、`sha256`、`width`、`height`、`artifact_id`、`session_id`、`prompt_id`，以及可选的 `thumb`。失败和取消的 `reason` 只能是：`comfy_unreachable`、`workflow_missing`、`missing_nodes`、`comfy_rejected`、`comfy_timeout`、`cancelled`、`template_rejected`、`model_not_listed`、`lora_not_listed`、`model_slot_mismatch`、`lora_slot_missing`、`blob_copy_failed`、`seed_out_of_range`、`hash_mismatch`、`immutable_mismatch`、`image_too_large`。不在这张表里的失败，提交时收成 `template_rejected`。库若不认识 `thumb` 而返回 `invalid_parameter`，宿主去掉小图再提交一次。`unlink` 里引用计数降到 0 的全图和小图都是 `blobs/<sha>.png`，由工具在写库成功后按原路径删除。`Prompt outputs failed validation` 或 `Value not in list` 的建议不再是「确认 ComfyUI 已启动」。

`ui.panel.comfy_image` 仍只把 generation 交给本机 `generate_image`，不放宽。没有 `host_ops` 时，宿主不调用提交操作。

### 跨工具协议（`protocol`）

出视频工具和关键帧工具不互相读库文件。合并后的 `scene_video` 可以自己提供 `library.protocol_ops`，`protocol.role` 仍是 `consumer`，`protocol.provider` 等于 `scene_video`。宿主提供本机协议：消息形状对齐 MCP 的 `tools/list` 和 `tools/call`，传输只在宿主进程内。已安装工具的沙箱不是网络 MCP 客户端，`network` 保持 false，也不能连接本机 Comfy。运行时优先选调用方授权记录里的 `protocol.provider`；即使同时还装着旧的 `keyframe_manager`，也不因两个提供方冲突。`scene_video` 访问自己的数据目录时，若还没有 `library.json` 而旧的 `keyframe_manager` 库存在，宿主把 `library.json` 和 `blobs/` 非破坏性复制过来。`ver_` 句柄先查主提供方，找不到再回退旧库。

`tool.json` 可以多一个对象 `protocol`。调用方用 `calls` 列出能调用的操作，用 `resources` 列出授权的资源种类。提供方能力写在 `library.protocol_ops`。

| 键 | 说明 |
| --- | --- |
| `calls` | 这个工具被允许调用的操作。字符串列表。调用方必须有 |
| `resources` | 授权的资源种类。字符串列表，可省略。只能是下面四种 |

操作名和库操作用同一条：`^[a-z][a-z0-9_]{0,40}$`。每一边最多 40 个，不能重复，两边也不能有同一个名字。其它键是 `invalid_manifest`。

安装审阅逐项列出 `protocol.provide:<操作名>` 和 `protocol.call:<操作名>`。用户接受后，宿主把两份名单原样抄进 `.granted.json` 的 `protocol`。运行时白名单**只读这份授权记录**。新操作要改清单并重新安装、重新勾选。授权记录里没有 `protocol` 时，协议调用都不放行。

提供方把这四项写在 `library.protocol_ops`（不暴露任意库读写、出图、改卡、`commit_version`）。调用方把同一批名字写在 `protocol.calls`。运行时两份名单都只读授权记录：

| 操作 | 调用方沙箱看见的结果 |
| --- | --- |
| `list_referable_images` | 句柄、`picture_name`、`rating`（现有图为 `general`）、`ready`、尺寸和所属 id。只含该关键帧的激活版本。沙箱没有像素，没有 blob。调用方有 `referable_image_preview` 时，宿主在面板响应的每一行贴 `preview: "thumb"`、`host_preview: true` 和不超过 32 KiB 的缩略图 `data_url`。没有小图的行不贴预览，面板可以再调 `get_referable_image` |
| `get_referable_image` | 同上，并带同一个 `picture_name`。宿主另用 `host_resolution`（`blob` 与 `sha256`）读取 PNG。没有 `referable_image_preview` 授权时，面板只有句柄和元数据。有这项授权时，面板响应仍带全图宿主预览 `data_url`（`preview: "full"`），不放宽 CSP，面板自己不拉取 |
| `list_video_copy_scenes` | 按场景、再按段。每段有句柄、`rating`、`has_text`，以及宿主派生的展示标签 `label`。没有正文，没有六节标志 |
| `get_scene_video_copy` | 没有 `scene_video_copy_text` 授权时只有句柄、分级和是否有字。有这项授权时，面板响应带这段 `text` |
| `set_scene_video_copy` | 把一段或多段写回关键帧场景的 `video_segments`。要同时勾选这项调用和 `scene_video_copy_write`。空段和只有小节头的段丢掉。每场最多 32 段，每段最多 8000 字。分级只能是 `general` / `adult`。返回值不带正文 |

`picture_name` 写在关键帧上，是标识，可以给沙箱看。没有合格名称时按场内顺序用 `Picture N`。关键帧管理器保存后，段在场景的 `video_segments` 里：有序列表，每段是 `id`（`vs_` 加 32 位小写 hex）、`rating` 和一整段 `text`。宿主优先读这份列表。没有它时，才把旧的 `video_copy` 收成段：数组里的 `sg_` 句柄仍认，六节对象合成一段并用场景 id（`sc_`）。没有正文授权时，面板只看句柄、分级、`has_text` 和展示标签。空段和只有小节头的段不列出。`label` 的形状是 `<{场景标题} {两位序号}>`，序号按该场景内有正文的段从 01 起。它由宿主按 `scene.title` 和段序派生，不写入 `video_segments`，不当提示词标记，宿主也不改写用户文案。注入时用这一整段，不在宿主侧把六节重新拼进包。它不是场景 `description`，也不写入版本的 `prompt`。图句柄是 `ver_` 加 32 位小写 hex。输出目录授权是 `od_` 加 32 位小写 hex。场景视频的 API 图授权是 `ag_` 加 32 位小写 hex，字段名是 `graph_grant`。`run_director_pack` 仍用 `pk_`。任务包是 `vt_` 加 32 位小写 hex。分级只用 `general` / `adult`。墨水原则：有 adult 则结果是 adult。

资源授权按种类勾选，写在 `protocol.resources`，安装时抄进授权记录。运行时只认记录里的种类，不表示可以拿任意宿主资源。种类是 `referable_image_preview`、`scene_video_copy_text`、`scene_video_copy_write`、`video_task_pack`。勾了的种类不再逐次弹确认，网关仍审计每一次。没勾的种类拒绝或只给句柄。审计不记路径、文案正文和像素。

任务包由宿主持有，不进关键帧库，也不进调用方自己的库文件。字段是有序图片句柄、段句柄、帧率意图、可选时长意图、输出目录授权 `od_`、API 图授权 `ag_` 和状态。状态是 `draft`、`queued`、`running`、`done`、`failed`。公开列表和读取返回真实状态，不把完成、失败或生成中收成草稿。`running` 才带 `progress_percent`。`failed` 带短的 `error_code`，没有路径和文案。沙箱用 `resource` 信封请求 `video_task_pack` 的 `create` / `read` / `update` / `list` / `delete` / `enqueue` / `enqueue_batch` / `dequeue` / `reorder` / `cancel` / `execute` / `execute_batch`。宿主必须真正写入任务表，并回含 `vt_` 的公开视图。公开视图另有展示时派生的 `display_name`，形状是 `<{场景标题} {两位序号}> {时长}秒 {帧率}帧`；没有时长就写成 `<咖啡店 01> 24帧` 这种。前半段就是该任务 `segment_handle` 对应的文案段 `label`。解析不到时用「文案」，不用 `vs_` 做标题。这个名字不另存，也不写入 API 图。同一条还带 `output_display_name` 和 `graph_display_name`，只有文件夹名或文件名。段、时长或帧率一改，下次读到的展示名跟着变。新建要已选参考图句柄、段句柄和帧率意图。没有自带授权时，用数据目录里 `scene_video_prefs.json` 记下的上次 `od_` / `ag_` 和显示名补上。这份偏好没有路径。面板打开时用 `host_request` 的 `read_task_prefs` 读取这四项，不确认，也不打开文件选择。网页宿主启动时把 `sandbox.DATA_DIR` 设成数据目录的真实路径，任务和偏好在重启后还在。沙箱仍然不能读这个目录。`enqueue` 只把 `draft`、`done`、`failed` 标成 `queued`，不确认，不提交，并给该任务分配队尾的 `queue_order`。公开视图带 `queue_order`；不在排队时为 `null`。`dequeue` 的正文是 `{task_id}`，把排队任务移回 `draft` 并清掉序号，不删除记录，不确认。`reorder` 的正文是 `{task_ids}`，按列表重写该调用方排队任务的 `queue_order` 为 1、2、3；没点到的排队任务留在后面并保持原来的相对顺序；未知或非排队句柄忽略。`reorder` 也不确认。`running` 不能入队。`execute` 和 `execute_batch` 要确认。批量执行提交当前全部排队任务，不看选择子集，并按 `queue_order` 从小到大进入同一条串行调度。ComfyUI 和 tela 共用这条调度，同一时刻只跑一条；轮到才标成 `running`，上一条 `done` 或 `failed` 之后才开始下一条。一条失败仍继续后面的任务。同一条 `vt_` 可以完成后再次入队再执行，不另建任务。`delete` 的正文是 `{id}`。可以删草稿、排队中、已完成和失败的记录。排队中只是拿掉记录，不是取消。正在生成的不能删。只删 `vt_` 记录，不删输出目录里的文件。宿主页面确认后才删，并记审计。`cancel` 的正文是 `{task_id}`，也接受 `{id}`，必须确认。正在生成的任务中止后标成 `failed`，`error_code` 为 `user_cancelled`，并带 `cancelled: true` 和 `error_message`「任务已被用户中止」。还在串行调度里等待的排队任务中止后回到 `draft`，清掉 `queue_order`。草稿、已完成、失败，以及只入队还没提交执行的任务，返回「任务未在执行中」。协议操作另有 `execute_video_task`、`execute_video_task_batch`、`get_video_task_prefs`。

输出目录和 Comfy API 图由宿主页面弹出系统文件选择（文件夹，或单个 JSON 文件），不是路径输入框，也不在面板 iframe 里选。选 API 图的种类是 `pick_comfy_api_graph`。选后仍要确认，并写入授权记录、记审计。路径只留在宿主。回给面板的只有 `output_grant` 或 `graph_grant`，外加 `display_name`（只有文件夹名或文件名），没有路径，也没有图正文。`host_execution.submit_prompt`、`inject_verified` 和 `cancel` 都可以是 true 或 false。`cancel` 为 true 表示这个工具包使用宿主的任务中止。勾了它们也不会打开 `network` 或 `write_files`。真正跑参考包（`run_director_pack`，`confirm: always`）保持不变。加入队列不弹确认，也不提交 Comfy。提交到本机 Comfy 的执行才要确认。勾了预览、文案或任务包，也不能跳过输出目录、选图和执行的确认。

另有由宿主执行、调用方 `calls` 里要勾上的：`run_director_pack`、`write_video_output`、`set_scene_video_copy`。写盘和跑包仍要确认。`set_scene_video_copy` 在有写回授权时不逐次确认，但仍审计。

面板经 `api.protocol(message)` 发到 `POST /api/tools/<name>/protocol`，仍走 `postMessage`，不新增 `fetch`。名单来自 `panel-init` 的 `protocol_call`。

### Director 参考包和输出目录

跑视频用的是用户选定的 DaSiWa MiniMaxH3 Director **参考包**，不是 Comfy 工作流。身份是顶层标记 `dasiwa_minimax_h3_reference_pack`、`schema_version` 为 1、`model_mode` 为 `REF2VA`，并且没有 `nodes` / `links`。空的 `nodes` / `links` 也不补。不把参考包 POST 到 Comfy `/prompt`。

场景视频提交用的是 Comfy API 图，不是 Save/Load 参考包。选文件时顶层必须是节点映射，且只有一个 `MiniMaxH3Director`；参考包身份直接拒绝。`enqueue` 只改状态。确认执行后，后台一次只跑一条：轮到时标成 `running`，把图外层包成 `{"prompt": ...}`，经本机 Comfy 提交，并和出图共用队列。进度写回任务。宿主页面每秒轮询一次任务状态，再向面板送一条 `{type: "video_tasks", tasks}`，`tasks` 是这一次的全部公开任务视图。面板不自己拉取，也不连接 Comfy。拷进授权目录成功后标成 `done`。失败标成 `failed`，不退回草稿。`run_director_pack` 仍不提交参考包。`VERIFIED_INJECT_FIELDS` 保持为空，不作为这条执行的开关。

API 图按 `class_type` 写入，不写死节点号。`inputs.timeline_data` 与 `inputs.builder_state` 一样是 JSON 字符串：先解析，改完再写回字符串。进来若已是对象，写回同样是 JSON 字符串。短边锁定 768，另一边按第一张参考图的像素比例计算，长边收到 8 的倍数。时长、帧率和提示词写入 `inputs`，并同步已锁定的副本。图片条目按任务句柄增删，新条目带 `type` 为 `image`、长度是 1，并写入该 PNG 的实际像素；非图片条目保留，不改成图片。参考图经已有的 `/upload/image` 上传，不猜 Comfy 的磁盘目录。每次入队给 `DaSiWa_SeedControl` 写一个非 0 的种子。不改 `filename_prefix`。跑完后若 history 能列出成品，就按展示名去掉 Windows 非法字符后的文件名拷到 `od_` 目录，扩展名跟成品。同名已存在时改用 `_02`、`_03` 这种两位序号，不覆盖、不删除已有文件。宿主记下实际文件名，预览按这个名字找成片。history 列不出文件时失败，不猜路径。确认后的 `cancel` 会打断当前 Comfy 或 tela 渲染，调度线程继续跑后面的任务。

`run_director_pack` 的参考包句柄仍是 `pk_`。场景视频选中的 API 图句柄是 `ag_`。成片目录是 `od_`。沙箱参数里没有路径，沙箱不能列目录，也不能任意写。成片由宿主写入已确认的目录。`rating` 为 adult 时，旧的写目录文件名仍使用 `adult_` 前缀。场景视频成品文件名另按展示名清理。

### issue 154 的宿主协议

同一面板的 `api.run`（`inline: true`）由宿主页面排队。上一轮还在出图时等待它结束，不再立刻抛「这一轮还没结束，等它结束再出图。」排队期间 `tool.panel` 事件不重新打开面板，避免拆掉当前 iframe。草稿出图 `api.draft.generate` 仍是忙则拒绝。

`host_request` 的 `read_task_prefs` 仍然不弹系统选择。`pick_output_directory` 在已有且目录还在的 `od_` 时直接复用，不弹文件夹框。面板要换目录时，`body.replace` 必须是 `true`，宿主才调用 `POST /api/host/choose`，正文是 `{kind: "pick_output_directory", replace: true}`。没有 `replace: true` 时，这条接口也不弹窗，沿用记住的目录。`pick_comfy_api_graph` 仍每次弹文件框。

成品发现仍只走 Comfy history、`/view` 和已有的 `save_outputs`。history 里除了 `images` / `gifs` / `videos` / `audio`，也认 `video`、`gif`、`animated`、`files`，以及包在 `ui` 里或 `status.messages` 的 `executed.output` 里的同样结构。文件名如果带目录，只取最后一段交给 `/view`，不打开那个路径。找不到或下载失败就失败关闭，不扫描 Comfy 的输出目录。`running` 的任务仍只带已有的 `progress_percent`，没有新的进度消息。

`list_referable_images` 和 `get_referable_image` 的每一行在原有句柄、`picture_name`、预览之外，增加 `scene_title`（字符串）和 `scripts`（`[{id, title}]`）。`id` 是 `sp_` 加 32 位小写 hex。宿主从关键帧库的 `scripts` 和有序的 `script_ids` 读取：每份剧本是 `{title, description, scene_ids}`。描述不进参考图列表。没有剧本时 `scripts` 是空数组。

成片预览：面板经已有的 `resource_request` 发送 `{kind: "video_task_pack", op: "preview", body: {id}}`。沙箱应原样交回 `resource` 信封，`confirm` 为 false。宿主只在任务 `done` 且文件已在授权目录时返回 `{id, preview: "video", media, bytes, stream: true, stream_url}`。`stream_url` 是同源的 `/api/tools/<tool_name>/task-preview/<task_id>`。`media` 是 `video/mp4`、`video/webm`、`video/x-matroska`、`video/quicktime` 或 `video/x-msvideo`。没有路径，也不再把整段视频编成 base64。未完成、文件不在或超过 256 MiB 时返回 `preview_unavailable`。宿主页面用同源请求拉取 `stream_url`，再把字节交给已授权面板；面板用 `blob:` 播放。这条 GET 支持 `Range` / `206`，并继续做工具权限、owner、`done` 和授权目录校验。删除任务仍不删除授权目录里的文件。面板不自己 `fetch`。

任务公开视图另有 `lora_stack`（最多 10 条 `{name, strength, enabled}`，默认 `[]`）和 `model_name`（底模文件名，不含路径）。Comfy 任务可从绑定的 API 图提取 unet / checkpoint 文件名；tela 任务取 `MAS_TELA_CHECKPOINT` 的文件名。已有的 `graph_display_name` 和 `backend` 保持不变。`scene_video` 面板在 `assets` 进入授权 `panel_ops` 后，仍由宿主直接回答模型和 LoRA 名单。

出图和这条出视频共用宿主的一条 Comfy 队列（`services/tools/comfy_queue.py`）。沙箱不能提交。批量视频可以等指定的出图任务结束后再占队列。现有内置 `generate_video` 的单图参数不变。

### `local_resource`

`run()` 可以返回 `local_resource: true`。`compose()` 看到这个布尔值就附在结果上，不看 `comfy_image`。其它未知键仍然丢掉。`generation` 只在 `comfy_image` 为真时校验并附上，见下一节。

对话里模型调用这种工具时，宿主返回 `panel_only`，响应里没有 `prompt`，不 `_stage`，不 `add_content`。表单出图则强制 `privacy=local`、`backend=local`、`count=1`：`backend=remote` 在 `start_form_tool` 里直接 400 `local_prompt_remote_refused`（不看 `remote_local_prompt` 的 confirm 开关）；`count` 不是 1 则 400 `invalid_parameter`。传来的 `privacy=chat` 改成 `local`，不因此 400。提示词只作为内部 `generate()` 参数，跳过 `add_content` 和 `_bind_image`。聊天记录固定写成 `{title}出图（1 张，本机 ComfyUI）`，不含提示词，也不含「本地提示词」四字。

### `comfy_image`

`ui.panel` 可以多一个可选布尔键 `comfy_image`。不写这个键时当作 `false`。`true` 和 `false` 都合法；其它类型是 `invalid_manifest`。它不改变 `local_resource` 的处理。只有它为 `true` 时，`compose()` 才校验并附上 `generation`，宿主再把它交给 `generate()`。没有 `generation` 时，提交给 ComfyUI 的工作流与今天逐字节相同。

## 安装

“工具 → 安装工具包”填工具目录或 .zip 的路径 → 检查 → 审阅 → 逐项勾选 → 安装。装到仓库的 `toolpacks/installed/<name>/`（已在 `.gitignore` 里，装完 `git status` 不变；环境变量 `MAS_TOOLPACKS_DIR` 可以换目录，检查和评测用临时目录）。

审阅里除了权限，还有两项各要单独勾选（接口里写进 `accept_permissions`，少一项多一项都不装）：

| 项 | 什么时候出现 | 没勾的错误码 |
| --- | --- | --- |
| `code`“包含代码” | 包里有 .py 等代码（任何 python / module 工具） | `code_not_accepted` |
| `ui`“网页面板” | 清单声明了 `ui.panel`（就是一项普通权限，和 `network` 等一样写在 `permissions`） | `permission_not_accepted` |
| `rating_adult`“成人分级” | `content.rating=adult`；审阅里写明年龄下限、只能本机出图、确认文字 | `rating_not_accepted` |

`POST /api/toolpacks/inspect` 返回 `code`、`rating`、`min_age`、`label`、`confirm`、`ui`、`target`（装到哪）和 `accept`（要勾的全部项）。声明了 `library` 时，`accept` 里还会多出 `library.panel:<操作名>` 和 `library.host:<操作名>`，审阅里逐项列出，少一项多一项都不装（`library_not_accepted`）。授权记录 `.granted.json` 记下代码、分级、包内容摘要、当时接受的库操作名单，以及用户填写的原始 `source` 字符串。装好后改了任何文件（包括把分级或库操作改掉），授权作废，工具不可用（`permission_denied`），要重新安装。设置里的工具详情能看到这条安装路径；用它重新安装仍要先检查、再逐项勾选，不能跳过审阅。路径只在本机授权记录里：不发给对话模型，不进沙箱参数或标准输出，不给面板当可取的地址。导出的 zip 仍不含授权记录。以前装的、记录里没有路径的，不猜、不扫盘。

只有 `pack.json` 的旧“预设包”不再支持：检查和安装都返回 400 `preset_pack_unsupported`，请改成本页的工具包。

## 例子：最小的表单工具

`tool.json`：

```json
{
  "schema": "mas.tool/1", "name": "hello_form", "version": "0.1.0",
  "description": "示例表单工具：按选项拼一句英文提示词。",
  "parameters": {"type": "object", "additionalProperties": false,
                 "properties": {"color": {"type": "string", "maxLength": 200}}},
  "mutating": false, "confirm": "never",
  "entry": {"kind": "module", "module": "tool.py"},
  "ui": {"form": true, "preview": true, "title": "示例"},
  "content": {"rating": "general"},
  "permissions": {}
}
```

`tool.py`：

```python
COLORS = [{"key": "red", "label": "红色", "prompt": "a red umbrella"},
          {"key": "blue", "label": "蓝色", "prompt": "a blue umbrella"}]


def catalog(ctx):
    return {"fields": [{"name": "color", "label": "颜色", "options": COLORS}],
            "extra_fields": [], "defaults": {"color": "red"}}


def run(args, ctx):
    value = args.get("color") or "red"
    prompt = next((o["prompt"] for o in COLORS if value in (o["key"], o["label"])), value)
    return {"prompt": prompt + ", simple background", "summary": f"颜色：{value}",
            "fields": {}, "used_defaults": [] if args.get("color") else ["color"]}


def preview(fields, ctx):
    return run(fields, ctx)
```

## 网页面板（`ui.panel`，issue #89）

工具的前端也放在工具自己的目录里。网页（`apps/web/static/`）只有一个通用的面板宿主 `panels.js`，不含任何具体工具的代码；内置的角色定制面板在 `toolpacks/builtin/character_image/ui/panel.js`、`panel.css`。

清单：

```json
"ui": {"form": true, "preview": true, "title": "定制角色", "run_label": "开始出图",
       "panel": {"script": "ui/panel.js", "style": "ui/panel.css", "title": "定制角色", "mount": "dialog"}},
"permissions": {"ui": true}
```

- 可选 `launcher`：`sidebar`（默认，侧栏有入口）或 `chat`（没有侧栏入口，只能由对话里宿主发出的 `tool.panel` 事件打开，见 [prompt-from-image.md](prompt-from-image.md)）。
- 可选 `local_draft: true`：只对**内置**面板生效，从对话打开时多给 `api.draft`（见下表）。已安装面板的 iframe 永远没有它。
- 可选 `comfy_image`：`true` 或 `false`，缺省当作 `false`。见上面「comfy_image」。不要求必须声明。
- 内置宿主工具（`entry.kind=host`，只限 `HOST_TOOLS` 名单）也可以带 `ui.panel`（只能有 `title`、`panel`，不能有表单）。
- `script` 必填、`style` 可选，都要匹配 `^ui/[A-Za-z0-9][A-Za-z0-9_-]{0,47}\.(js|css)$`（扩展名要对得上），解开符号链接以后必须在工具目录的 `ui/` 里，文件存在，单个不超过 256 KB；否则 `invalid_manifest`。`title` 是侧栏入口的文字，`mount` 目前只有 `dialog`。
- 声明了 `panel` 就必须声明 `permissions.ui: true`，反过来也一样。安装时审阅里有一项“网页面板”（`ui`），列出面板文件、大小和 sha256，要单独勾选，没勾 `permission_not_accepted`。授权后改了面板文件，授权作废，面板和工具一起不可用。

### 路由 `GET /api/tools/<name>/ui/<file>`

- 只给清单里声明的文件（`script`、`style`）；其他任何路径（没声明的文件、`..`、`%2e%2e`、编码的斜杠、空段、符号链接指出目录）一律 404，不读盘上别的文件。只接受 GET（其他方法 405）。响应带 `Cache-Control: no-store`、`X-Content-Type-Options: nosniff`。
- 内置工具：`.js` 是 `text/javascript`，`.css` 是 `text/css`，页面同源加载。
- 已安装工具：文件只按 `text/plain` 给（CSP `sandbox; default-src 'none'`），不能被当作脚本加载；面板只能通过 `GET /api/tools/<name>/ui/frame` 运行。这个文档把宿主的桥 `panel_frame.js`、面板脚本和样式内联进去，响应头 CSP：
  `sandbox allow-scripts; default-src 'none'; script-src 'sha256-…'; style-src 'sha256-…'; img-src data:; base-uri 'none'; form-action 'none'; frame-ancestors 'self'`。
  只有哈希对得上的这几段能执行；不能联网（`connect-src` 落到 `none`）、不能加载别的文件、不能提交表单。内置工具没有 `frame`（404）。

### 面板接口

面板脚本只做一件事：`MASPanels.define(mount)`。宿主打开面板时调用 `mount(el, api)`，`el` 是给面板的空容器；`mount` 可以返回一个清理函数，关面板时调用。

| `api` | 作用 |
| --- | --- |
| `api.tool` | 只读的工具简介：`name`、`title`、`run_label`、`rating`、`label`、`min_age`、`local_only` |
| `api.catalog()` | → 表单目录（工具 `catalog()` 的结果，已过宿主守卫） |
| `api.preview(fields)` | → `{prompt, summary, fields, used_defaults, rating}`；拒绝时抛错，`error.code` / `error.field` |
| `api.run({fields, count, aspect_ratio, backend, privacy, seed?, character?, inline?})` | 在当前会话里出图（`count` 1–20）；宿主自己加分级确认标记、强制只能本机、拼对话里的标签。`inline: true` 时面板保持打开，返回 `{images:[{data_url}]}`（宿主页面去取图，面板自己不取）；否则关掉面板，返回是否已提交。`character` 只给角色图：宿主把检查过的表单文字写进 PNG 的 `mas.character`，不写拼好的提示词 |
| `api.confirm(text)` | → true / false，宿主弹的确认框 |
| `api.notify(text)` | 在对话框底部显示一行宿主提示 |
| `api.library(op, body)` | 已安装面板的库操作，`POST /api/tools/<name>/library`。`op` 必须在宿主下发的授权名单里；仅宿主操作是 400 `host_only`。iframe 与其它方法一样走 `postMessage`，不新增 `fetch`。名单来自 `panel-init` 的 `library_ops` / `host_ops`，源码里不写死某个工具的操作名 |
| `api.protocol(message)` | 本机协议，`POST /api/tools/<name>/protocol`。`message` 是 `tools/list` 或 `tools/call`。名字必须在 `protocol_call` 里。会读像素、文案或写盘的调用由宿主确认。iframe 只走 `postMessage` |
| `api.close()` | 关面板 |
| `api.handle.is(value)` | 是不是本地内容句柄 |
| `api.draft`（只有内置 + `local_draft` + 从对话打开） | `handle`；`read()` → 草稿正文；`save(text)` 原句柄保存；`generate({text, count, aspect_ratio, backend})` 先保存再出图。正文只在本机网页和宿主之间，不经对话模型 |

面板**拿不到本地内容本身**：接口里没有读资源、读文件、取会话正文的方法，最多看到句柄（唯一例外是上面的 `api.draft`：只给内置面板，只能读写这个工具自己登记、用户刚在对话里交给它的那一份草稿）。面板也不应该自己 `fetch`；内置面板的检查会确认 `panel.js` 里没有 `fetch` 和 `/api/`。

分级工具（`content.rating=adult`）：打开面板前宿主先弹 `content.confirm`，用户确认后才挂载；`api.run` 的 `confirmed` 只来自这次宿主确认，面板传不进来；后端锁在本机。服务端的 `content_guard`、`confirm_required`、`nsfw_backend_not_allowed` 照旧生效，面板绕不过去。

### 为什么内置同源、安装的放沙箱 iframe

- 内置面板是受审查的仓库代码，同源加载最简单，和宿主页面共用样式。
- 安装的面板是第三方代码。同源跑就能读页面上的对话、本地资源、会话标识，调用任何接口。所以它只在 `<iframe sandbox="allow-scripts">` 里跑：不同源（opaque origin）、没有 Cookie 和存储、不能导航顶层页面、不能弹窗、CSP 禁止联网。它能做的只有经 `postMessage` 调上面这张表里的方法，宿主核对消息来自这个 iframe（`event.source`），只接受白名单里的方法，参数再校验一遍。iframe 的高度由面板报给宿主（`panel-size`）。
- 面板的文件和工具代码一样计入安装摘要；改了就要重新安装。

## 通用接口

| 接口 | 作用 |
| --- | --- |
| `GET /api/tools` | 多了 `form_tools`：`[{name, title, builtin, form, preview, run_label, rating, version, label?, min_age?, confirm?, local_only?, unavailable?, panel?}]`；`panel` 是 `{title, mount, isolated, launcher, local_draft?, script?, style?, frame?, library_ops, host_ops, protocol_call, protocol_confirm}`（内置给 `script`/`style`，安装的给 `frame`）。`library_ops` / `host_ops` / `protocol_call` 是授权名单，不是磁盘上后来改过的清单 |
| `GET /api/tools/<name>/ui/<file>`、`/ui/frame` | 面板文件 / 沙箱文档，见上面「网页面板」 |
| `GET /api/tools/<name>/catalog` | 表单目录（已过守卫）+ 上面的简介 |
| `POST /api/tools/<name>/preview` | `{fields}` → `{prompt, summary, fields, used_defaults, rating}`；拒绝时 400 + `code` |
| `GET/POST /api/sessions/<id>/tools/<name>/drafts/<c_…>`、`POST …/generate` | 内置 `local_draft` 面板的草稿读 / 存 / 出图（#101），只认这个工具登记的有效句柄 |
| `POST /api/tools/<name>/library` | `{op, body}`。给有 `ui`、且授权记录里有库操作的工具；不因没有 `write_files` 而 404。往工具数据目录写仍要 `write_files`。没有库声明的内置工具仍是 404。授权里的 `host_ops` 为 400 `host_only`。`panel_ops` 之外的操作是 400 `invalid_parameter`。授权记录没有库名单时，这条路由不存在。`assets` 在 `panel_ops` 里才由宿主直答。先丢掉沙箱 `data_url`，再按 `preview` 为 `full` / `thumb` 的 blob 标记贴图。协议列表上的宿主缩略图同样算宿主预览。没有宿主预览时响应 1 MiB；12 MiB 只在宿主实际贴了预览时使用。请求 256 KiB |
| `POST /api/tools/<name>/protocol` | 本机 JSON-RPC（`tools/list`、`tools/call`）。白名单只读该工具授权记录的 `protocol.call`。不因此声明 `network`。像素不进响应 |
| `POST /api/host/grants/directory`、`POST /api/host/grants/pack` | 宿主记下用户选定的目录或参考包文件，响应只有句柄，没有路径 |
| `POST /api/sessions/<id>/tools/<name>/run` | `{fields, count, aspect_ratio, seed?, backend, privacy, confirmed?}`，返回和发消息相同的事件流。`local_resource` 时强制本机、一张，见上 |

旧接口 `/api/character`、`/api/character/preview`、`/api/sessions/<id>/character` 保留，等于 `character_image` 的这三个。

## 代码

- 契约调用和值检查：`apps/web/module_tools.py`
- 分级守卫：`apps/web/content_guard.py`
- 清单校验、安装确认、授权：`services/tools/packs.py`（`entry_problem`、`has_code`、`inspect`、`install`）
- 沙箱里按函数名调用：`services/tools/sandbox.py`、`sandbox_runner.py`（`function` = `call` / `catalog` / `preview` / `run` / `library`；`mcp` 另走 `_serve_mcp`）
- 表单和对话：`apps/web/chat_run.py`（`start_form_tool`、`_execute_module_tool`）
- 网页面板：`services/tools/packs.py`（`panel_spec`、`panel_files`、`ui` 权限）、`apps/web/tool_panels.py`（`/api/tools/<name>/ui/` 路由、iframe 文档和 CSP）、`apps/web/static/panels.js`（通用宿主、面板接口）、`apps/web/static/panel_frame.js`（iframe 里的桥）。`apps/web/static/` 里没有任何具体工具的代码
- 检查：`apps/web/check.py` 的 `_pack_character_cases`、`_tool_install_cases`、`_tool_ui_cases`；评测 `image.form_tool_*`、`image.install_*form_tool*`、`image.install_legacy_preset_pack_rejected`、`*.tool_ui_*`
