# Media & Video API Guide (`wb-proxy`)

本文档说明 `workbuddy2api-hub`（`wb-proxy`）对外提供的媒体与视频生成 OpenAI 兼容接口、参数校验规则、异步任务生命周期与积分预估字段。

> **安全与计费提示**：
> - 所有示例中的 `http://127.0.0.1:8788` 与 `<YOUR_API_KEY>` 均为占位符，请勿在日志或仓库中写入真实凭证。
> - `GET /v1/media/models` 与 `GET /v1/media/tasks` 为**零积分只读接口**，可用于验证媒体目录与队列状态。
> - 生图按张计费，生视频在**提交成功（返回 `202` 且进入 `queued`/`running`）时即已扣费**；参数校验失败或本地排队（`waiting`）未提交上游前不扣积分。

---

## 1. 端点总览

| 方法与路径 | 别名 | 说明 | 计费 |
| --- | --- | --- | --- |
| `GET /v1/media/models` | `/media/models` | 查询当前出口可用媒体模型、能力约束与积分参考价 | 免费（0 积分） |
| `POST /v1/images/generations` | `/images/generations` | 同步文生图 | 按张计费 |
| `POST /v1/images/edits` | `/images/edits` | 同步图生图 / 改图 | 按张计费 |
| `POST /v1/videos` | `/videos` | 提交异步生视频任务（支持 `?wait=1` 阻塞等待） | 提交即扣费 |
| `GET /v1/videos/{task_id}` | — | 查询单个生视频任务状态与签名下载地址 | 免费 |
| `GET /v1/videos/{task_id}/content` | — | 下载生成的 MP4 文件（支持签名参数 `?i=0&t=...` 或 API Key） | 免费 |
| `POST /v1/videos/{task_id}/cancel` | — | 取消排队中的本地任务（仅 `waiting` / `queued`） | 免费 |
| `GET /v1/media/tasks` | — | 查看最近媒体任务列表与队列统计 | 免费 |

> 冷启动说明：当内存缓存与 `catalog/` 归档均未命中时，网关读取上游 `/v3/config` 会优先通过 `fetch_remote_product_config()` 并强制使用三段式桌面 CLI UA（`wb_media_client._get_json` 在 `media_identity is None` 时自动将 `User-Agent` 覆盖为 `wb_identity.desktop_cli_ua(account.realm)`），避免触发上游 UA 门禁 `400 code 12403`。

---

## 2. 查询媒体模型与积分预估：`GET /v1/media/models`

### 请求参数（Query）

- `realm`（可选）：`cn` 或 `intl`。未指定时优先使用 API Key 绑定的出口，否则自动选择可用出口。
- `tag`（可选）：按能力过滤：`text-to-image`、`image-to-image`、`text-to-video`、`image-to-video`。

### 示例

```bash
curl -s "http://127.0.0.1:8788/v1/media/models" \
  -H "Authorization: Bearer <YOUR_API_KEY>"
```

### 响应结构与积分预估字段

```json
{
  "realm": "cn",
  "enabled": true,
  "models": [
    {
      "id": "hy-image-3.5",
      "name": "hy-image-3.5",
      "tags": ["text-to-image", "image-to-image"],
      "creditPerImage": 6.0,
      "creditPerImageMeasured": false
    },
    {
      "id": "kling-video-v3",
      "name": "kling-video-v3",
      "tags": ["text-to-video", "image-to-video"],
      "videoGeneration": {
        "resolutions": ["720P", "1080P"],
        "defaultResolution": "720P",
        "aspectRatios": ["16:9", "9:16", "1:1"],
        "defaultAspectRatio": "16:9",
        "defaultSeconds": 5,
        "minSeconds": 5,
        "maxSeconds": 10,
        "maxPromptLength": 2500
      },
      "creditPerSecond": null,
      "creditsPerSecond": {},
      "creditsPerSecondWithReference": {},
      "creditPerSecondCeiling": 26.0
    }
  ]
}
```

- **图片积分字段**：
  - `creditPerImage`：单张预估/实测积分；未观测过实扣时返回保守上界 `6.0`。
  - `creditPerImageMeasured`：`true` 表示来自真实消费学习，`false` 表示上界估算。
- **视频积分字段**：
  - `creditPerSecond`：默认分辨率下的实测每秒积分；未观测过时为 `null`。
  - `creditsPerSecond`：各分辨率实测每秒单价映射（例如 `{"768P": 14.285, "2K": 22.857}`）。
  - `creditsPerSecondWithReference`：携带参考素材（`reference_images` / `reference_videos` / `reference_audios`）时的实测每秒单价（通常为普通档 2 倍）。
  - `creditPerSecondCeiling`：当 `creditPerSecond` 为 `null` 时附带保守上界 `26.0`。

---

## 3. 文生图与改图

### `POST /v1/images/generations`

- `prompt`（必填）：非空提示词。
- `model`（可选）：默认取当前区第一个 `text-to-image` 模型。
- `size`（可选）：`"WxH"` 或 `"auto"`，默认 `"1024x1024"`；总像素不得超过 `4,194,304`（约 `4.19 MP`，例如 `2048x2048`、`2560x1600` 可用，`2560x2560` 会被本地拦截）。
- `n`（可选）：固定仅支持 `1`（防止单次批量扣费）。
- `response_format`（可选）：`"url"`（默认，上游 COS 签名地址约 24 小时有效）或 `"b64_json"`。

```bash
curl -X POST "http://127.0.0.1:8788/v1/images/generations" \
  -H "Authorization: Bearer <YOUR_API_KEY>" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "hy-image-3.5",
    "prompt": "a minimalist geometric poster in teal and amber",
    "size": "1024x1024",
    "response_format": "url"
  }'
```

### `POST /v1/images/edits`

在文生图参数基础上增加 `image`（单个字符串或数组）：
- 仅接受 `data:image/*;base64,...` 或公网 `http(s)://` URL（禁止本地路径与 `file://`，禁止 3xx 重定向与内网/环回 IP，防 SSRF）。
- 单张输入图解码后体积上限为 **8 MB**。

```bash
curl -X POST "http://127.0.0.1:8788/v1/images/edits" \
  -H "Authorization: Bearer <YOUR_API_KEY>" \
  -H "Content-Type: application/json" \
  -d '{
    "prompt": "change background to twilight sky",
    "image": ["data:image/png;base64,<BASE64_DATA>"],
    "size": "1024x1024"
  }'
```

---

## 4. 生视频异步流程

### 4.1 提交任务：`POST /v1/videos`

- **常用字段**：
  - `prompt`（必填，受模型 `maxPromptLength` 限制，默认上限 `2500`）
  - `model`（可选，含首帧/参考图时自动匹配 `image-to-video` 组，否则 `text-to-video` 组）
  - `negative_prompt`（可选）
  - `seconds`（可选整数或数字字符串，受 `minSeconds` / `maxSeconds` 及后台 `video_max_seconds` 约束）
  - `resolution`（可选，如 `"720P"`、`"768P"`、`"1080P"`、`"2K"`）或 `size`（按短边向下匹配可用档位）
  - `aspect_ratio`（仅文生视频生效，如 `"16:9"`、`"9:16"`、`"1:1"`；图生视频由首帧决定）
  - `enable_audio`（可选布尔值；若模型 `audioMode=always-on` 则忽略关闭并附带告警）
- **图生视频与参考素材**：
  - `image` / `input_reference`（首帧）与 `last_image`（尾帧）：支持 `data:image/*;base64,...` 或公网 `http(s)://` URL。
  - `reference_images`、`reference_videos`、`reference_audios`：支持公网 URL、data URL（视频/音频 data URL 会自动预签名上传至 COS 后再提交）或对象数组；数量、总量与首尾帧互斥规则按模型 `videoGeneration` 声明校验。
  - 网关统一固定 `watermark: false`（不带水印），不接受调用方覆盖。
- **阻塞等待**：追加 `?wait=1`（或请求体 `"wait": true`）可阻塞等待最多 600 秒直到终态。

```bash
curl -X POST "http://127.0.0.1:8788/v1/videos" \
  -H "Authorization: Bearer <YOUR_API_KEY>" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "kling-video-v3",
    "prompt": "slow camera orbit around a ceramic vase",
    "seconds": 5,
    "resolution": "720P",
    "aspect_ratio": "16:9"
  }'
```

成功返回 HTTP `202`：

```json
{
  "id": "vid_0123456789abcdef",
  "object": "video",
  "status": "queued",
  "model": "kling-video-v3",
  "created_at": 1766390000,
  "seconds": "5",
  "resolution": "720P"
}
```

若当前在跑任务已达到本地并发上限（默认 `3`，最多排队 `20` 条），任务会先以本地 `waiting` 排队并返回 `202`（包含 `queue_position` 与 `hint`），此时**尚未提交上游、未扣积分**。

### 4.2 轮询与下载

- **查询任务状态**：`GET /v1/videos/{task_id}`
  - `status`：`queued` → `in_progress` → `completed` / `failed`。
  - 失败时 `error.code` 区分是否扣费：
    - `invalid_request` / `cancelled`（排队阶段）：**未扣费，可安全重试**。
    - `upstream_error` / `task_lost`（已提交或网关重启中断）：**可能已扣费，请核实后再试**。
  - 完成后响应包含 `credit`（实际消耗积分）与带签名令牌的下载地址 `url`（如 `/v1/videos/vid_.../content?i=0&t=...`）。
- **下载成品 MP4**：`GET /v1/videos/{task_id}/content?i=0&t=...`
  - 签名令牌 `t` 有效期 1 小时，适合直接交给浏览器或播放器；也可不带 `t` 而改用 `Authorization: Bearer <YOUR_API_KEY>` 下载。
- **取消排队任务**：`POST /v1/videos/{task_id}/cancel`
  - 仅允许取消尚未进入上游轮询的 `waiting` / `queued` 任务；已处于 `running` 的任务返回 `409`。
- **任务列表与队列统计**：`GET /v1/media/tasks?limit=50`
  - 返回当前 Key（或面板会话）可见的任务列表及 `stats`（`concurrency`、`active`、`waiting`、`pending`、`busy_accounts`）。
