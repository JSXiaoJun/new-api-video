# new-api-video

Independent video upstream adapter for New API. It exposes a normalized `/v1/videos` API and routes each model to the matching upstream protocol.

## Features

- `videos`, legacy `seedance`, Volcengine Ark v3, o10 Grok, MAI Token, and AutoDL ComfyUI protocol conversion
- Seedance nested status normalization
- Automatic or forwarded `Idempotency-Key`
- Same-origin New API upload presign forwarding for the workbench
- Multiple upstreams, model routing, priority, and enable/disable controls
- Per-model media budgets (`image_count` / `video_count` / `audio_count`) enforced on every relayed request
- SQLite task ownership so polling returns to the original upstream
- Upstream task IDs, media URLs, and error details stay internal to the adapter
- Request correlation with New API logs through `upstream_request_id`
- Encrypted task audit history with original and sanitized upstream responses
- Admin-only video preview, source URL inspection, and public task link mapping
- One-click copying for request, original response, and sanitized response payloads
- Fernet-encrypted upstream API keys
- Admin login, signed sessions, CSRF protection, and login rate limiting
- Configurable persistent admin sessions (`SESSION_TTL_DAYS`, default 30 days)
- Video content proxy with Range forwarding
- Image generation and editing relay with per-request cost routing
- Image model discovery that preserves route aliases and flags upstream removals

## Run Locally

Edit `.env`, then run:

```powershell
.\run.ps1
```

Open `http://127.0.0.1:8787/admin`.

Admin sessions remain valid for 30 days by default. Set `SESSION_TTL_DAYS` to an integer from `1` to `365` to
change the signed session and persistent browser cookie lifetime. Browsers configured to clear cookies on exit
will still require a new login after closing the browser.

## New API Channel

```text
Type: Sora
Base URL: http://adapter-host:8787
Key: ADAPTER_API_KEY from .env
```

Add the PIDOI upstream in the admin page. Its base URL is `https://pidoi.com`. Model routes are edited as table rows:

```text
Public model        Request   Upstream model       Workbench profile   Duration
sora2               videos    (empty)              sora2               (default)
video-pro-10s       videos    manxue-900-10s       manxue-933          10
seedance-public     seedance  seedance-2.0-fast    default              (default)
seedance-2-public   ark-v3    doubao-seedance-2-*  ark-seedance-2       4-15
```

The public model name is returned by `/v1/models` and accepted by `/v1/videos`. The optional upstream model name is
substituted only when forwarding the request. Leaving it empty uses the public model name upstream. Synchronizing
models preserves existing aliases by upstream model name, adds newly discovered models, and removes models that have
disappeared upstream. `WORKBENCH_ORIGIN` controls which browser origin may read the public model capability endpoint.

### Reference Media Budgets

参考图片、参考视频、参考音频的数量分别由后台的「图片数量」「视频数量」「音频数量」决定，
不需要改代码。数量是唯一事实来源：留空或填 `0` 表示该模型不支持这类参考媒体。实际上限与
拒绝行为完全一致，并通过 `/v1/model-capabilities` 的 `maxImages` / `maxVideos` / `maxAudios`
暴露给工作台和对接文档。

超出上限的请求会被**直接拒绝**（HTTP 400），错误信息写明是哪种媒体、超了几个，例如
`视频数量超过上限：本次请求 4 个，当前模型最多 3 个`。配置为 0 时提示该模型不支持该媒体。
服务端绝不会静默丢掉参考素材，避免用户以为拿到的是图生视频结果、实际却是文生视频。

参考视频既可以用文档里的单数字段 `reference_video`（一个 URL），也可以用数组字段
`reference_videos` / `video_urls`（多个 URL）。单数字段属于旧格式，仍然完全兼容：只要在
预算内就原样转发，不会因为这次改动被改写。

渠道默认值写在 `app/channels/*.py` 与 `app/model_profiles.py` 的 `PROFILE_DEFINITIONS` 里，
新接入上游时把该渠道能读到的每个参考媒体字段登记到 `model_profiles.py` 的 `MEDIA_FIELD_NAMES`
（见文件顶部注释），否则调用方换个字段名就能绕开数量限制。

升级已有部署时会自动做一次迁移：把过去的「勾选 + 数量」换算成明确的三个数量，勾选了但没有
数量的路由按渠道默认值回填，因此升级后老路由的行为不变；运营之后清空的数量不会被重新回填。

### Volcengine Ark v3

Use base URL `https://ark.cn-beijing.volces.com`, protocol `ark-v3`, and profile `ark-seedance-2` for the native
`/api/v3/contents/generations/tasks` API. Ark-specific request construction and task parsing live in
`app/ark_video.py`; generic routing, auditing, and media streaming remain in `app/proxy.py`.

The adapter maps canonical prompts and reference URL arrays into Ark `content` items with `reference_image`,
`reference_video`, and `reference_audio` roles. Ark's temporary `content.video_url` is retained internally and served
through the existing public content proxy. `/new-api/v1/upload/presign` forwards workbench presign requests to New API;
the returned `public_url` is suitable as an Ark reference only when the object is publicly readable.

The admin page's model route editor keeps the discovered upstream name in `映射上游模型名`; leaving `对外模型名`
empty uses that upstream name as the public name when saving. Supported durations can be selected per route; a route
without a selection uses its profile's default list. These are the durations `/v1/model-capabilities` publishes, and a
create whose `duration`/`seconds` is not one of them is rejected with HTTP 400 instead of being forwarded. Omitting the
duration still leaves it to the upstream, and `-1` (automatic length) is still accepted for Ark and Fuyao Wan3. `请求协议`
controls the upstream endpoint, while `请求格式` independently selects the saved payload transformation profile. Model
discovery suggests a format only for new rows; editing and later synchronization preserve the saved selection.
Synchronization is non-destructive: models missing from a later discovery response remain in the editor. If an upstream
renames a model, update that route's `映射上游模型名` manually, verify its saved `请求格式`, then save the upstream.

The `拆` button at the end of a row splits it by resolution: a row listing `480p, 720p, 1080p` becomes three rows named
`<对外模型名>-480p` and so on, each with a single resolution and every other setting copied, all mapped to the same upstream
model. It is disabled when the row has fewer than two resolutions or `传分辨率` is off. Several public names may therefore
share one `映射上游模型名`; only public names must be unique.

Resolution is enforced per route, exactly like duration: the list in `支持分辨率` is what `/v1/model-capabilities` publishes
and what a create is checked against. A request asking for a tier the route does not list is rejected with HTTP 400, for
example `当前模型不支持分辨率 1080p，只支持：480p、720p`, and never reaches the upstream. Equivalent spellings are accepted
(`1080P`, `1280x720`, `720x1280`), and AutoDL's orientation suffix (`768p横`) is compared verbatim so two orientations cannot
stand in for each other. A route with `支持分辨率` empty publishes and enforces the profile default; omitting `resolution`
altogether is left to the route's own single value or to the upstream default.

A route that lists exactly one resolution is pinned to it: when the caller omits `resolution` the relay fills it in. `传分辨率`
off means the value is stripped before the request is built, for upstreams that derive the size themselves; the check above
still applies, so a route fixed at 720p answers 400 rather than returning a 720p clip to someone billed for 1080p.

Each route is edited on two lines. The first carries the routing fields and a summary of the capacity parameters; the
parameters themselves sit on a collapsible second line, opened per row or in bulk with `展开全部参数`. Below roughly
1180 px the row restacks into labelled fields instead of scrolling sideways, because a CSS Grid item cannot pin its own
column while the rest of the grid scrolls.

To review a change to the editor without a full manual pass, `python tools/preview_shot.py --open-dialog` renders the
dialog against a scratch database, and `python tools/preview_check.py` compares what the dialog would save against what
is stored.

### RollDek Seedance Channel

为 `https://rolldek.com` 新建视频上游并点击 `同步上游模型`。RollDek 使用独立的 `rolldek` 协议和
`POST /v1/videos`、`GET /v1/videos/{task_id}` 接口；适配器会按模型自动选择请求字段和能力范围。
当前适配器覆盖截图中的 `sd-2.0-ch1`（4–15 秒、9 图/3 视频/3 音频）、`sd-2.5-ch1`
（4–30 秒、30 图/10 视频/10 音频）和 `sd-2.5-ch2`（4–30 秒、10 图/10 视频/10 音频），三者固定
使用 720p。CH1 模型转发 `image_urls`、`video_urls`、`audio_urls`，CH2 模型转发
`images`、`videos`、`audios`；旧的 CH3、CH4 和 `sd-2.5-ch1-15s` 兼容路径保持不变。

### 望月号池 Channel (`wangyue`)

新建视频上游，Base URL 填 `https://1456719883-78ndn27wdv.ap-guangzhou.tencentscf.com`，API Key 填
`keyId:secret`（冒号分隔），然后点击 `同步上游模型`。模型目录是公开接口，同步时不会发送密钥。
上线前可用 `python tools/wangyue_check.py` 验证密钥：它只发一个签名的 GET，不会创建任务。

适配器在 `app/channels/wangyue/`：每个请求单独做 HMAC-SHA256 签名（`X-Wangyue-*` 请求头，每次新的
nonce），`secret` 不会离开本进程。参考图片不能直接传 URL：适配器先下载图片、申请素材租约、上传、确认，
再用素材 ID 创建任务。`taskId` 由适配器生成，因此创建结果未确认时，查询会用这个 ID 去号池核对，查到就
自动绑定（只读，从不重发创建请求）。`review_required` 按处理中对待；鉴权类错误不会把任务判失败。

| 模型 | 时长 | 分辨率 | 参考图 |
| --- | --- | --- | --- |
| `seedance2.0fast` | 10 或 15 秒，必须显式传入 | 720p | 最多 9 张；首帧 / 首尾帧 / 自动参考 |
| `seedance2.0mini` | 15 秒 | 720p | 同上 |
| `vidu-q3` | 3–16 秒 | 720p / 1080p | 同上 |

三个模型都是按条计费，New API 插件里要把对外模型名加进按次计费列表，不能按秒计费。

### Pro666 Channel

Add Pro666 as a regular video upstream with `https://api.pro666.top` as its Base URL and the channel API key, then use
`同步上游模型`. The adapter recognizes the current Pro666 video catalog and assigns the correct `/v1/videos` request
profile, duration list, resolution, reference-image count, and audio/video support automatically.

The Pro666 adapter is isolated in `app/channels/pro666.py`. It supports the documented `video-v1`, `sd2-431`,
`sd2.5-480p`, `sd2.5-720p`, `sd2-mini`, Firefly Seedance 2, and `veo-omni` payload families, plus the legacy
`sd2-5-720p` name and the currently advertised `video-v1-face`, `video-900`, and `sd2-5-vref-720p` aliases.
It also recognizes `v1-seedance-2.0-480p`, `v1-seedance-2.0-720p`, and
`v1-seedance-2.0-mini-720p` as Pro666 `/v1/videos` models. These three support 4–15 seconds,
six aspect ratios, up to 9 images, 3 reference videos, and 3 reference audios; their output
resolution is fixed by the model name.
Firefly model names contain `seedance`, but they must keep
the auto-selected `videos` protocol because Pro666 exposes them through `POST /v1/videos` rather than
`POST /v1/video/generations`.

The `wan3.0-*` family is recognized by name shape (`wan<version>-<resolution>`, optional trailing
tier such as `-prime`), not by a hard-coded list, so a new tier published upstream routes to the same
capabilities after `同步上游模型` alone. These models are advertised on the Pro666 pricing page but
are missing from `pro666.top/docs`, whose matrix still lists only 13 models: they take 5–30 seconds,
480p / 720p / 1080p according to the suffix, and up to 10 images, 5 reference videos, and 5 reference
audios, using the documented multi-reference payload (`images` / `videos` / `audios`). Without this
rule the name would fall through to the generic `default` profile and inherit 5 images / 1 video /
1 audio, so a second reference clip would be rejected by the media budget.

Use `生成对接文档` in the video or image admin page to download a Markdown document generated from the currently
enabled public models and their configured capabilities.

### o10.top Grok Channel

为 `https://o10.top` 新建视频上游，填写该上游的 API key，然后使用 `同步上游模型`。o10 模型会被隔离到
`o10-grok` 请求协议和 `app/channels/o10_grok.py` 适配器，不会改变 `videos`、`seedance` 或 `ark-v3` 的请求体。
该适配器使用 `POST /v1/videos/generations` 创建任务，使用 `GET /v1/videos/{request_id}` 轮询，并将上游返回的
相对 `video.url` 转成同源内容下载；下载请求仅在同源时携带上游密钥。当前报告确认的模型为
`grok-imagine-video` 和 `grok-imagine-video-1.5`，支持 1-15 秒、480p/720p，以及单张参考图片。

### Sub2API Grok Video Channel

`https://api.pandatk.com` 必须使用独立的 `sub2api-video` 协议，不能配置为 `o10-grok`：
两者的创建接口和参考图字段不同。新增上游后点击 `同步上游模型`，即可添加
`grok-imagine-video`（文生视频，480p/720p）和 `grok-imagine-video-1.5`（文生或图生视频，
480p/720p/1080p）。虽然对接文档把 1080p 列为通用可选项，但前者的上游实测会拒绝 1080p，
因此能力配置按实际行为隔离。后者会将标准请求的 `image_urls`、`images` 或 `image_url` 转换为上游要求的
`images: ["公开图片 URL"]`，最多传 7 张；不支持参考视频和音频。任务创建、查询和视频下载分别使用
`POST /v1/videos`、`GET /v1/videos/{task_id}` 和 `GET /v1/videos/{task_id}/content`。

### XingAPI Video Channel (`xingapi`)

为 `https://xingapi.top/v1`（带不带 `/v1` 都可以）新建视频上游，填写 XingAPI Key 后点击
`同步上游模型`。模型列表来自该 Key 的 `GET /v1/models`，只保留视频模型；不同 Key 的分组和权限不同，
不要手抄别的 Key 的模型名。适配器为 `app/channels/xingapi.py`，任务创建、查询和下载分别使用
`POST /v1/videos/generations`、`GET /v1/videos/{task_id}` 和 `GET /v1/videos/{task_id}/content`，
均带 `Bearer` 密钥。

请求只下发文档里的公共字段：`model`、`prompt`、`duration`、`ratio`、`resolution` 以及
`images` / `videos` / `audios` URL 数组；`seconds`、`image_urls`、`aspect_ratio` 等写法会被换成这些
字段，不会原样透传。上游要求必须带 `duration`，调用方没传时只有单一时长的路由（如 `快乐马1.1-5S`）
会自动补上，其余直接返回 400。参考素材必须是公网 `http(s)` 直链。模型名决定后端：
`seedance2.0-mini`（纯900）最多 10 张图、3 段音频；`seedance-2.0-933x` / `seedance-2.0-mini`（喵呜）
支持图片和音频；两者都不支持参考视频，同步出来的路由默认 `video_count = 0`。比例 `16:9` / `9:16`，
分辨率 `480p` / `720p`。查询返回 401/403（换 Key、权限变化）时任务保持进行中，不会判失败退款。

### MAI Token Seedance Channel

为 `https://api.mai-token.com` 新建视频上游并点击 `同步上游模型`。MAI Token 使用独立的 `mai-token`
协议和 `app/channels/mai_token.py` 适配器，不会改动其他渠道的请求体。它按
`POST /v1/videos` 创建任务、`GET /v1/videos/{task_id}` 轮询、`GET /v1/videos/{task_id}/content`
下载视频。模型列表通过上游的 `GET /v1/models` 实时获取，不在本地写死，因此上游新增档位后
点一次 `同步上游模型` 即可看到；只有在探测返回 `404`（确认没有该接口）时才回退到文档里的
十四个模型。请求格式按模型名自动分配：`-1080p` → `mai-token-1080p`，`-720p` →
`mai-token-720p`，`-480p` → `mai-token-480p`，未知后缀的模型不会被认成该渠道。

#### MAI Token · SDJ 与 HappyWan 分组

`sdj分组` 的 5 个模型和 `happywan官方` 的 2 个模型（共 7 个）不把分辨率写进模型名：
一个公开名通过 `resolution` 参数切档，因此按**精确模型名**识别，不走后缀规则。规格来自
上游文档（`/docs?category=video&model=...`）：

| 公开模型名 | 请求格式 | 分辨率 | 时长 | 图片 / 视频 / 音频 | 编辑 / 延长 |
| --- | --- | --- | --- | --- | --- |
| `sdj-2.5` | `mai-token-sdj-2.5` | 480p/720p/1080p/4k | 4–30 秒 | 9 / 3 / 3 | `edit` + `extend` |
| `sdj-2.5-flash` | `mai-token-sdj-2.5-flash` | 480p/720p | 4–30 秒 | 9 / 3 / 3 | 只支持 `edit` |
| `sdj-2.0` | `mai-token-sdj-2.0` | 480p/720p/1080p/4k | 4–15 秒 | 9 / 3 / 3 | 不支持 |
| `sdj-2.0-fast` | `mai-token-sdj-2.0-lite` | 480p/720p | 4–15 秒 | 9 / 3 / 3 | 不支持 |
| `sdj-2.0-mini` | `mai-token-sdj-2.0-lite` | 480p/720p | 4–15 秒（带参考视频 ≥5 秒） | 9 / 3 / 3 | 不支持 |
| `happywan` | `mai-token-happywan` | 480p/720p/1080p | 4–45 秒 | 50 / 10 / 10 | `edit` + `extend` |
| `happywan-prime` | `mai-token-happywan` | 480p/720p/1080p | 4–45 秒 | 50 / 10 / 10 | `edit` + `extend` |

这 7 个模型的规则与旧档位模型不同，适配器逐条执行文档而不是"帮你改好"：

- **时长必须是明确整数**，`-1`（自动时长）会被拒绝；`sdj-*` 4–15 或 4–30 秒，`happywan` 4–45 秒。
- **`resolution` 作为请求字段下发**，`4K` / `3840x2160` / `2160p` 都归一成 SDJ 文档里的 `4k`；
  `happywan` 不接受 `4k`。
- **比例**：SDJ 只认 `16:9`、`9:16`、`1:1`、`4:3`、`3:4`、`21:9`，传 `adaptive` 直接 400；
  `happywan` 额外支持 `adaptive`，但**只在带参考视频时可用**。SDJ 用首帧/首尾帧时必须显式传 `ratio`。
- **首尾帧**：`last_frame` 必须搭配 `first_frame`，各最多 1 张；首尾帧模式不能与参考图、参考视频、
  参考音频混用。顶层 `image` 在这 7 个模型上是首帧别名，不是参考图。
- **参考音频**：`happywan` 的参考音频不能单独传，必须同时有参考图或参考视频。
- **编辑 / 延长**：通过 `omni_reference_task_type`（也认 `reference_task_type`）下发 `auto` /
  `reference` / `edit` / `extend`；`edit`、`extend` 必须带参考视频，`extend` 的 `duration`
  表示新增片段秒数。`sdj-2.0` 系列传这个字段会被拒绝（文档说明上游返回 400），并提示改用
  `sdj-2.5` / `sdj-2.5-flash`。
- **样片模式**：只有 `sdj-2.5` 接受 `draft` / `draft_task_id`，其他模型传了直接 400。
- **提示词**：`happywan` 必填且最多 20000 字符。

顶层兼容别名（`referenceImages`、`referenceVideos`、`referenceAudios`、`image_urls`、
`video_urls`、`audio_urls` 等）都会读取；同一素材在 `content[]` 与顶层别名重复出现只计一次。
`seed`、`watermark`、`return_last_frame`、`generate_audio` 按文档透传。模型数量或素材超限一律
返回 400 并写明超了哪一类、差多少。

上游只接受 `content[]` 多模态请求体，因此适配器会把标准请求转换为
`{text, image_url, audio_url, video_url}` 元素数组：顶层 `prompt` 与首条 `content[].text`
同时下发，`image_urls` / `images` / `image_url` 转成 `reference_image`，`audio_urls` 转成
`reference_audio`，`reference_video` 转成 `reference_video`，首尾帧分别使用 `first_frame`
和 `last_frame` 角色并计入 9 张图片总额。每个任务最多 9 张图片、3 段音频和 3 段视频，
比例支持 `16:9`、`9:16`、`1:1`、`4:3`、`3:4`、`21:9`，文档默认时长 `4`–`15` 秒；路由上
配置了别的范围（例如 `4`–`30`）时以路由为准，适配器按路由公布的范围放行。

上游要求请求体里必须带 `resolution`，只靠模型名不够，因此适配器**总是**下发它：调用方
传了就按传的（`720P`、`1280x720` 都归一成 `720p`），没传就取模型名里的档位
（`sdg-2.5-1080p` → `1080p`）。早期版本把它当冗余字段丢掉，导致 1080p 的路由实际按上游
默认档位出片。超出范围的请求一律**明确报错**而不是改写：图片/音频/视频超过 9/3/3 会报
`sd-2.0-720p 模型每个任务最多 9 张图片，本次请求 11 张`，时长不在路由公布的范围、比例不在上面的清单、
分辨率不是 480p/720p/1080p 都会返回 400。截断或替换会把用户付过钱的素材与时长悄悄换成
另一个任务，因此这里不做任何"帮你修好"的兼容。

### 扶摇 API（Fuyao）Channel

为 `https://fuyao47.xyz` 新建视频上游并点击 `同步上游模型`。扶摇使用独立的 `fuyao` 协议和
`app/channels/fuyao/` 适配器包：`catalog.py` 负责域名识别、模型家族和请求格式，`payload.py`
按家族生成请求体，`tasks.py` 负责任务路径与状态解析。任务按 `POST /v1/videos` 创建、
`GET /v1/videos/{id}` 轮询；完成后固定走 `GET /v1/videos/{id}/content` 下载，不使用上游返回的临时地址。
模型列表来自 `GET /v1/models`，同一令牌下的聊天和图片模型会被过滤掉。

请求格式按模型名自动分配，运营也可以在路由上手动改：

- `grok-imagine-video-1.5`（含 `（zj）`）→ `fuyao-grok`：`seconds` 以整数下发，4–15 秒，480p/720p，
  最多 7 张参考图；单图转成 `image: {"url"}`，多图转成 `reference_images`；不支持参考视频和尾帧，
  `first_frame` 不能与其他参考图混用。
- `Minimax-H3-*` → `fuyao-minimax-h3`：分辨率和时长由模型 ID 固定，`seconds` 必须与 ID 里的
  `10s`/`15s` 一致（单一时长会自动补齐），不下发 `resolution`。
- `【官方稳定版】sd2.0-{480p,720p}-*` → `fuyao-sd2`：4–15 秒，分辨率由模型 ID 固定；`mini` 不支持纯文生视频。
- `wan3.0-video*` → `fuyao-wan3`：2–30 秒（`-1` 为自动时长），480p/720p/1080p，最多 10 张图、5 段视频、
  5 段音频。按扶摇 2026-11-09 的 Wan3 专用说明，参数全部作为顶层字段下发：`duration` / `resolution` /
  `aspect_ratio` / `mode` / `generate_audio`，参考素材用顶层 `images` / `videos` / `audios`，首尾帧用
  `first_frame` / `last_frame`；`adaptive` 比例显式下发，交给模型决定。旧版 `metadata.parameters`
  （`duration` / `resolution` / `ratio` / `audio`）会被网关按字段拒绝——`audio` 会报
  `This protocol does not document audio`——所以不再使用；`seed`、`watermark`、`prompt_extend` 上游已声明
  不支持，传了直接 400。尾帧必须配合首帧，首尾帧模式不能与参考图、参考视频、参考音频混用。
  `wan3.0官方` 分组里的别名（`wan3.0-video-Q`、`happywan-Q`、`happywan-prime-Q` 等）落到同一家族：
  模型名带 `wan3` 的直接认，`happywan*` 只认 `happywan` / `happywan-prime` / 带 `-Q` 后缀的写法，
  其余 `happywan-*` 仍按通用视频处理，避免把未公布上限的档位当成 Wan 3.0。
- 其他视频模型 → `fuyao-video`：上游未公布上限，默认只开放 1 张参考图，按实测在路由上放宽。

手写路由（上游 `/v1/models` 异常、没法用 `同步上游模型` 时）只要**请求格式**选对了，
时长、分辨率、参考图/视频/音频的数量就沿用该格式的默认值：数量编辑框留空表示“沿用格式默认”，
只有运营显式写上 `0` 才是“不支持”。`/v1/model-capabilities` 公布的和代理拒绝时用的是同一组数字。

除 Wan3 外，参考素材统一以公网 URL 下发：图片为 `reference_images: [{"url", "role"}]`（`reference_image` /
`first_frame` / `last_frame`），视频为 `reference_videos`，音频为 `reference_audios`。
家族不支持的组合会直接返回 400，不会裁剪后提交。每次创建都带一个新的 `Idempotency-Key`，避免重试时重复扣费。

输出分辨率由模型名决定，所以 `resolution` 不会被转发，避免与模型档位冲突；`seconds` 会按文档
格式化为字符串，`generate_audio` 和 `seed` 原样保留。上游声明的 `video_url` 会经过现有的
内容代理与鉴权隔离，未声明该字段时回退到 `/v1/videos/{task_id}/content`。

### FunAI Channel

为 `https://api.funai.works` 新建视频上游，填写 API key 后使用 `同步上游模型`。FunAI 接入使用独立的
`funai` 协议和 `app/channels/funai.py`，不会修改通用 `videos`、`seedance`、`ark-v3` 或 `o10-grok`
请求体。模型同步只保留 FunAI 视频模型，避免把同一个 `/v1/models` 返回的图片模型加入视频路由。

适配器把工作台的 `duration` 映射为 FunAI 的 `seconds`，保留其支持的 `aspect_ratio` / `resolution`，并按
MiniMax、Kling、Runway、Sora、Gemini Omni 和 Veo 的要求分别映射参考图片、参考视频与参考音频字段。
轮询会读取 FunAI 完成响应中的 `url` 或 `content_url`，视频下载仍经过现有的内容代理与鉴权隔离。

文档里的兼容模型名（`sora-pro`、`veo-3.1-generate-001`、`veo:3.1-lite-generate`、
`kling:kling-o3-pro-v2v-reference` 等）会先归一化到规范模型名再决定画像与参考字段，因此它们在
`同步上游模型` 里不会被漏掉，也不会落错模型族。例外是 `veo-3.1-fl` 与 `veo-3.1-fast-fl`：
`-fl` 后缀本身就是首尾帧模式的开关，保留为独立名称。

结果音轨开关按模型收敛：MiniMax H3 固定生成原生音频（只发 `true`，`false` 直接省略），
Gemini Omni 与 Runway 不接受该字段（不下发）。参考音频（`audio_reference`）与结果音轨是两回事，
前者仍按 MiniMax H3 的规则单独处理。

### AutoDL.Art ComfyUI Channel

在管理后台新建视频上游，Base URL 填写 `https://autodl.art`，API Key 填写 AutoDL 的 ComfyUI 分组令牌，
然后点击 `同步上游模型`。AutoDL 没有 OpenAI 风格的模型列表接口，因此适配器会展示内置的 10 个
视频工作流；选中需要的工作流后保存即可。同步出的路由会自动使用 `autodl-comfyui` 协议和同名请求格式。

适配代码独立位于 `app/channels/autodl_comfyui.py`。它把标准 `/v1/videos` 请求转换成 AutoDL 的
`POST /api/v1/comfyui/comfyui_workflow/{workflow_id}` 请求，并通过
`GET /api/v1/comfyui/comfyui_workflow/result/{task_id}` 查询结果。AutoDL 的 `Authorization` 直接使用令牌，
不添加 `Bearer` 前缀。适配器支持文生视频、多图参考、首尾帧、多图多音频、自动对口型和动作迁移工作流，
并将外部工作台的 `resolution` 与 `aspect_ratio` 组合成 AutoDL 使用的 `480p竖`、`768p横`、
`768p(1:1)` 等枚举值。

新增支持 `minimax_h3_zm_u24`（升级画质版）和 `minimax_h3_zm_u08`（高速版）：
均支持 1-15 秒、480p/768p、最多 9 张参考图和 3 段参考音频，不支持参考视频。
`prompt` 和第一张参考图必填；标准 `image_urls` / `audio_urls` 会映射到上游
`ref_image_0` 至 `ref_image_8` / `ref_audio_0` 至 `ref_audio_2`，也支持直接传这些原生字段。
`seed` 可选，范围为 `0-999999999999999`。省略时长、分辨率和 seed 时保留上游默认行为。
更新部署后，在已有 AutoDL 上游中同步并选中这两个模型，保存后刷新工作台模型列表；
New API 侧需另行添加对应的对外模型名称及计费配置。参数细节见 `autodl-comfyui-workflows.md`。

The customer-facing video document uses `API_PUBLIC_BASE_URL` for all authenticated New API requests and the
admin-selected public media domain for downloads. It never includes the middleware admin domain, adapter address, or
the internal New API gateway target. The workbench separately uses `data[].id` from `/v1/model-capabilities` as its complete model list, cache
the response locally, and refresh it only after an explicit user action. This request does not use an API key. Set
`WORKBENCH_ORIGIN` to the exact browser origin that may read the catalog.

The workbench sends authenticated video requests to `/new-api/v1/videos` on this service. The gateway forwards only
the video create, task query, and content routes to `NEW_API_GATEWAY_BASE_URL`, preserving the user's `Authorization`
header so New API remains responsible for authentication, quota, and billing. New API then calls the regular
`/v1/videos` adapter route with `ADAPTER_API_KEY`; keeping the gateway under `/new-api` prevents a proxy loop.

## Docker

Pushes to `main` automatically build the `linux/amd64` image and publish both `latest` and `sha-<commit>` tags to:

```text
ghcr.io/jsxiaojun/new-api-video
```

Set `DATA_DIR=./data` in `.env`, then deploy:

```bash
docker compose pull
docker compose up -d
```

For later updates, back up the database first and run the same two commands:

```bash
cp data/adapter.db "data/adapter.db.$(date +%Y%m%d-%H%M%S).bak"
docker compose pull
docker compose up -d
```

The `./data:/app/data` volume keeps the database outside the image, so replacing the container does not remove it.
Compose exposes port `8787` on all interfaces. To bind only to localhost, change the mapping to `127.0.0.1:8787:8787`.
Set `API_PUBLIC_BASE_URL` to the customer-facing New API address. `PUBLIC_BASE_URL` is the middleware's own
admin/workbench address and must not be published as the customer API endpoint.

To roll back, replace `latest` in `docker-compose.yml` with a previously published `sha-<commit>` tag, then run `docker compose pull` and `docker compose up -d` again.

## API

Model discovery, video, and image-generation requests require:

```http
Authorization: Bearer <ADAPTER_API_KEY>
```

```text
GET  /v1/models
GET  /v1/model-capabilities  (public capability metadata, readable from any browser origin)
POST /new-api/v1/videos  (workbench gateway to New API; user API key)
GET  /new-api/v1/videos/{task_id}
GET  /new-api/v1/videos/{task_id}/content
POST /v1/videos
GET  /v1/videos/{task_id}
GET  /v1/videos/{task_id}/content
POST /v1/images/generations
POST /v1/images/edits
GET  /public/images/assets/{asset_id}  (public image asset, no adapter key)
GET  /healthz
```

Image generation and editing responses replace upstream image URLs with
`/public/images/assets/{asset_id}` links. These links do not require the adapter API key and are retained for 7
days; `b64_json` response data is returned unchanged.

Image upstreams are configured on `/admin/images`. Each route maps a public model to an upstream model and a
per-request cost. `获取模型` reads `/v1/models` from the upstream and opens a sync dialog: routes whose upstream model is
still returned keep their existing public alias and cost, newly discovered models are listed as additions, and routes
whose upstream model disappeared are pre-selected as removals (clear the checkbox to keep one). Nothing changes until
the upstream is saved.

Task polling responses intentionally omit upstream `id`, `task_id`, and raw `video_url` fields. New API sends its
opaque task ID to the adapter in `X-Public-Task-ID` when creating a video. The adapter binds that ID after successful
creation and returns `/public/videos/{public_task_id}/content` on the selected public media domain. This public link is
valid for 24 hours and defaults to 50 download starts per video; the limit can be changed from the admin page
(1-10,000). Video bytes are served directly by the adapter and do not pass through New API.

### 透传返回链接

有的上游返回的是官方直链（例如官方 CDN），链接本身不暴露中间层。在编辑上游时勾选 `透传返回链接` 后，任务完成时
`video_url` 直接使用上游返回的原始链接，不再改写为 `/public/videos/{task_id}/content`：调用方拿到的就是官方地址，
没有 24 小时有效期和下载次数限制。任务审计的「用户侧链接」显示的就是这条实际返回的链接，标签也从「脱敏链接」变成
「透传链接」。默认关闭；上游链接需要鉴权（例如只认 `Bearer` 密钥的 `/content` 接口）或会暴露上游域名时不要开启。
上游没有返回链接时仍回退到脱敏链接。

### 请求被网关拒绝时

时长、分辨率、画面比例、参考素材数量等校验都在发往上游之前执行。被拒绝的请求不会创建任务、不会扣费，
但会在「任务审计」里以「请求拒绝」状态留档，详情页直接显示拒绝原因。它和「失败」分开：前者表示请求
根本没离开网关，后者表示请求已经到达上游、是任务本身失败或上游报错。没有匹配到任何路由的请求（模型名
不存在或路由被停用）连上游都选不出来，仍只返回 404，不写审计。

### 创建结果不确定时

视频创建请求一旦发出，只有上游明确答复才会把任务判为失败。超时、连接中途断开、网关 502/504/520/524 这类情况，上游可能已经建好任务并扣费，适配器不会再回 502 让 New API 退款，而是：

- 对调用方返回 `200`，`id` 为本次的 `vrq_...` 关联 ID，状态 `queued`；用这个 ID 轮询会在上游任务找到后自动接到真实任务上。
- 所有渠道都不会自动重发：请求一旦可能到达上游，重发就可能多建一个计费任务。
- 任务列表和详情里显示「待核对」：到上游后台查到任务 ID 后点「绑定上游任务」，或确认上游没有这个任务后再「标记失败」。
- 超过 `VIDEO_CREATE_UNCONFIRMED_TTL_HOURS`（默认 24 小时）仍无法确认的，按失败处理。

连接根本没建立（拒绝连接、DNS 失败、连接超时）时请求没有到达上游，会重试 3 次，仍失败才返回 502。单次创建请求最长等待 `VIDEO_CREATE_TIMEOUT_SECONDS`（默认 1200 秒，即 20 分钟）；调用方最多等 `VIDEO_CREATE_WAIT_SECONDS`（默认 50 秒），之后先拿到临时 ID，提交在后台继续。

### 查询与下载不稳定时

部分上游的任务查询接口时快时慢，个别请求会一直不回。查询只读不写，可以放心重试：

- 每次轮询最多尝试 3 次，每次最多等 25 秒，取到第一个有效答复为止。
- 3 次都没答复时，对调用方返回原状态（排队中 / 处理中，已完成的保持已完成），不会返回 502，避免 New API 误判失败并退款。只有上游明确说任务不存在（如 404）才判失败。
- 下载时向上游取视频链接同样会重试；视频开始传输后不限时长。
- 后台每 15 秒自动刷新一次未完成任务，管理页面的刷新也放到后台执行，不会因为上游慢而卡住页面。

## Task Audit

Set the initial public New API address in `.env`:

```env
NEW_API_PUBLIC_BASE_URL=https://media.yyapi.cloud
```

After the first startup, the admin page can switch the returned sanitized link domain between
`https://media.yyapi.cloud`, `https://www.yyapi.cloud`, and `https://zl.yyapi.cloud`. Use the dedicated media domain for
new deployments. The selection is stored in `data/adapter.db`; the environment variable is only used as the initial
value when the setting has not been created yet.

The adapter returns `X-Oneapi-Request-Id: vrq_...` on create and poll responses. New API `v1.0.0-rc.22`
records this value as `upstream_request_id` without any New API code changes. Search that value in the adapter's
admin task audit page to inspect the encrypted request history, upstream task ID, original responses, sanitized
responses, and the real video source URL.

Updated New API versions pass the public `task_...` ID automatically. The audit page still supports manual binding for
legacy tasks. For completed tasks, the audit view adds the public media URL to `url`, `video_url`, `result_url`, and
`download_url` in the sanitized response. Audit payloads and source URLs are stored encrypted with `ENCRYPTION_KEY`;
keep that key and `data/adapter.db` backed up together.

## Console Logs

The video console (`任务审计`) and the image console (`使用日志`) page through their history: ten rows per page by
default, switchable to 20 or 50, with the row range and the filter result count shown above the controls. Search and
status/outcome filters apply across the whole history, not just the current page. A page number past the end resolves
to the last page instead of an empty table, so a stale tab cannot look like "no records".

Both views are trimmed automatically on the retention sweep (`IMAGE_CLEANUP_INTERVAL_SECONDS`, default every 10
minutes):

- Video `tasks` / `audit_requests` / `audit_events` older than `HISTORY_RETENTION_HOURS` (default 72, i.e. three days)
  are deleted. Only settled work is removed: a task still queued or processing is kept so an in-flight poll can resolve,
  and a request whose public video link is still alive is kept until that link expires (at most 24 hours past the
  window).
- Image request logs older than `IMAGE_REQUEST_LOG_RETENTION_HOURS` (default 72 hours) are deleted, alongside the image
  asset sweep.

Both variables are clamped to a minimum of one hour.
