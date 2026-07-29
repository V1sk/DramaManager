# 业务服务器对接文档

本文档描述 **HLS 管理服务器**（本仓库 / staging 服务器）与**业务服务器**（独立部署 / prod）之间的同步协议。

---

## 1. 系统职责划分

| 职责 | HLS 管理服务器（本服务） | 业务服务器（你们这边） |
|---|---|---|
| 视频上传 / 切片 / DRM 加密（FFmpeg + AES-128-CBC） | ✅ | ❌ |
| 剧 / 集 / 翻译 / 标签 / 演员 / 字幕的录入和编辑 | ✅ | ❌ |
| 推荐 / 最新 / 最热 / 独家运营分类的选剧与排序 | ✅ | ❌（接收并持久化有序快照） |
| 精选集的跨剧选集与排序 | ✅ | ❌（接收并持久化有序快照） |
| 操作员管理后台（`/admin/...`） | ✅ | ❌ |
| OSS staging 前缀（`Drama/staging/...`）的写入和清理 | ✅ | ❌ |
| OSS prod 前缀（`Drama/prod/...`）的拷贝和清理 | ✅（被动，由 `/sync/*` 触发） | ❌（只读消费） |
| 持久化剧 / 集 / DRM 数据，对外提供 SDK API | ❌ | ✅ |
| 客户端 SDK（`media3-shortdrama` Android）流量入口 | ❌ | ✅ |
| 海报 / 封面 / 字幕字节的本地存储 | 临时存（直到同步） | ✅（最终态） |
| `/drm/{slug}/ep-{n}/key` 端点对客户端提供 16-byte AES key | ❌ | ✅ |

**核心交互**：操作员在 HLS 服务器编辑完成后**手动**点击"同步"按钮，HLS 服务器调用业务服务器的 `/sync/*` 端点把状态推送过去。剧 / 集同步走单 worker FIFO 队列，操作员通过状态徽章（dirty / syncing / clean / sync_failed / pending_delete）观察进度；四个按剧运营分类和跨剧精选集共享一份轻量完整快照，点击“同步运营分类”后直接等待业务服务器响应。

---

## 2. 整体拓扑

```
┌────────────────────────────┐         ┌────────────────────────────┐
│   HLS 管理服务器 (staging) │         │   业务服务器 (prod)        │
│                            │         │                            │
│  - /admin/* 操作员后台     │  POST   │  - /sync/* 接收同步         │ ←── 你们实现
│  - /api/* (调试用，可选)   │ ──────► │  - /api/* SDK 流量入口     │ ←── 你们实现
│  - /drm/* (本地预览用)     │  /sync/ │  - /drm/* SDK 取 AES key   │ ←── 你们实现
│  - /videos/* (静态切片)    │  调用   │                            │
│                            │         │                            │
└──────────┬─────────────────┘         └──────────┬─────────────────┘
           │                                      │
           │ 写 prod                              │ 读 prod
           │ Drama/prod/...                       │ Drama/prod/...
           │                                      │
           ▼                                      ▼
        ┌──────────────────────────────────────────┐
        │  阿里云 OSS (photobundle bucket)          │
        │   Drama/prod/{slug}/{ep_dir}/...         │
        └──────────────────────────────────────────┘
```

- **OSS bucket 共享**。历史 staging 和 prod 共用 `photobundle` bucket、共用一套凭证；迁移完成后，新上传资产直接写 `Drama/prod/...`。
- **同步即"生成 prod key + HTTP 通知"**。HLS 服务器在调你们 `/sync/*` 时不再逐对象查询或 `copy_object`；缺失对象通过 `scripts/audit_prod_assets.py` 离线审计。
- **m3u8 文本由 HTTP body 传给你们**，不通过 OSS。你们写到自己的本地磁盘 / OSS / CDN 都行。
- **海报 / 封面 / 字幕**（v2.0 起）：和切片同等对待，HLS 端上传时已经把它们写到 `Drama/prod/...` 前缀，sync payload 里给你们的就是绝对 OSS URL。**业务服务器 opaque 存储不主动拉**；客户端按 `EpisodeInfo` / `DramaSummary` 里的 URL 直连 OSS（CDN 友好）。

---

## 3. 鉴权

每个 `/sync/*` 请求带 header：

```
X-API-Key: <共享密钥>
```

- 密钥在两侧用环境变量配置：HLS 端 `BUSINESS_SYNC_API_KEY`，业务端命名自定（推荐同名）。
- 密钥不匹配 → 业务服务器返回 **401**。
- HLS 端不会重试 401；操作员会看到红色 `sync_failed` 徽章 + 错误信息，需要他们去检查配置。

部署建议：通过 secrets manager / env vault 注入；轮换时两边同时滚动。

---

## 4. `/sync/*` 协议（5 个端点）

所有请求 / 响应都是 `application/json`（DELETE 端点除外，无 body）。

### 4.1 `POST /sync/dramas` — upsert 一部剧

**请求 body**：

```json
{
  "slug": "ly",
  "default_lang": "zh-rCN",
  "free_episodes": 3,
  "is_ongoing": true,
  "total_episodes": 12,
  "client_updated_at": "2026-05-07T12:34:56Z",
  "translations": {
    "zh-rCN": {
      "name": "琅琊榜",
      "synopsis": "豪门复仇 ...",
      "poster_url": "https://photobundle.oss-ap-southeast-1.aliyuncs.com/Drama/prod/ly/poster/zh-rCN.jpg"
    },
    "en": {
      "name": "Langya Bang",
      "synopsis": null,
      "poster_url": null
    }
  },
  "tags": [
    {
      "slug": "urban",
      "default_lang": "zh-rCN",
      "translations": { "zh-rCN": "都市", "en": "Urban" }
    }
  ],
  "actors": [
    {
      "slug": "zhang-san",
      "default_lang": "zh-rCN",
      "translations": { "zh-rCN": "张三", "en": "Zhang San" }
    }
  ],
  "languages": [
    { "code": "zh-rCN", "display_label": "简体中文" },
    { "code": "en",     "display_label": "English"  }
  ]
}
```

| 字段 | 类型 | 说明 |
|---|---|---|
| `slug` | str | 剧 slug，匹配 `^[a-z0-9][a-z0-9-]*$`，主键 |
| `default_lang` | str | 默认语言 code（必须出现在 `languages` 里） |
| `free_episodes` | int | 前 N 集免费，第 N+1 集起付费；`0` = 全部付费 |
| `is_ongoing` | bool | 是否连载中；`true`=连载中，`false`=已完结 |
| `total_episodes` | int | **必填**，当前有效总集数，最小为 `0`；统计该剧全部集记录，但不含已进入 `pending_delete` 的集 |
| `client_updated_at` | str | ISO 8601 UTC，HLS 端的 `dramas.updated_at`。**用于乱序保护**：如果业务服务器侧已存的 `client_updated_at` 比这个新 → 返回 **409** |
| `translations` | object | 按 `lang_code` 索引；每个值的 `name` 必填，`synopsis` 和 `poster_url` 可空 |
| `translations[lang].poster_url` | str ∣ null | **绝对 prod OSS URL**（`https://photobundle.oss-ap-southeast-1.aliyuncs.com/Drama/prod/{slug}/poster/{lang}.{ext}`）。业务服务器**只记录不拉取**；客户端直连 OSS（v2.0 起，详见第 13 节） |
| `tags` | array | 该剧关联的全部标签；每个 tag 包含其全部语言翻译 |
| `actors` | array | 同上，演员 |
| `languages` | array | 该剧涉及的全部语言（drama 翻译 ∪ tag 翻译 ∪ actor 翻译 ∪ 字幕语言的并集） |

**处理流程**（业务服务器 SHALL 按顺序执行）：

1. 验证 `X-API-Key`，不匹配 → 401。
2. 检查 `client_updated_at`：如果 DB 里已有更新的版本 → 409。
3. Upsert `languages` 行（idempotent on `code`）。
4. Upsert `tags` 行 + tag 翻译。
5. Upsert `actors` 行 + actor 翻译。
6. Upsert `dramas` 行（含 `free_episodes` / `is_ongoing` / `total_episodes`）+ drama 翻译。`total_episodes` 以本请求为权威值持久化，不要根据业务服务器当时已有的 episode 行数重新计算（剧同步可能早于后续集同步）。把 `poster_url` **opaque 字符串**记录到 `EpisodeInfo` / `DramaSummary` 字段。**不要 GET 这个 URL**；HLS 端在调你们之前已经把对象拷到 `Drama/prod/...` 了，客户端按这个绝对 URL 直连 OSS。

**响应**：

| 状态码 | body | 含义 |
|---|---|---|
| `200` | `{"ok": true, "client_updated_at": "...", "synced_at": "..."}` | 同步成功 |
| `401` | `{"error": "..."}` | API key 不匹配 |
| `409` | `{"error": "stale payload", "stored_client_updated_at": "..."}` | 乱序保护命中 |
| `4xx/5xx` | `{"error": "..."}` | 其它错误，错误字符串会回显在 HLS 端 `sync_error` 列里 |

---

### 4.2 `DELETE /sync/dramas/{slug}` — 删除一部剧

无 body。

**处理流程**：

1. 验证 `X-API-Key`，不匹配 → 401。
2. 删除该剧的所有持久化数据：drama 行、translations、tag-drama 关联、actor-drama 关联、所有集（episodes 行 + 落盘的 m3u8 / 字幕 / 封面 / DRM key）、海报字节。
3. **幂等**：剧不存在也返回 204（不要 404）。

**响应**：

| 状态码 | 含义 |
|---|---|
| `204` | 删除成功（或目标本就不存在） |
| `401` | API key 不匹配 |

HLS 端在收到 2xx 后会**额外**调用 `unpublish_drama_from_prod(slug)` 把 OSS prod 前缀下属于这部剧的所有切片对象删掉。所以你们**不需要**触碰 OSS。

---

### 4.3 `POST /sync/episodes` — upsert 一集

**前置条件**：必须先调过该剧的 `POST /sync/dramas` 至少一次，否则 HLS 端不会发出这个请求（HLS 端拦在 409）。

**请求 body**：

```json
{
  "drama_slug": "ly",
  "ep_number": 3,
  "episode_id": "ly-ep-3",
  "client_updated_at": "2026-05-07T12:34:56Z",
  "duration_ms": 150000,
  "drm": {
    "key_uri": "/drm/ly/ep-3/key",
    "key_base64": "QUJDREVGR0hJSktMTU5PUA==",
    "iv_hex": "0f1e2d3c4b5a69788796a5b4c3d2e1f0"
  },
  "video_tracks": [
    { "id": "high", "ladder": "1080p", "width": 608, "height": 1080, "playlist": "#EXTM3U\n#EXT-X-VERSION:7\n..." },
    { "id": "mid",  "ladder": "720p",  "width": 406, "height": 720,  "playlist": "#EXTM3U\n#EXT-X-VERSION:7\n..." },
    { "id": "low",  "ladder": "540p",  "width": 304, "height": 540,  "playlist": "#EXTM3U\n#EXT-X-VERSION:7\n..." }
  ],
  "cover_url": "https://photobundle.oss-ap-southeast-1.aliyuncs.com/Drama/prod/ly/ep-3/cover.jpg",
  "subtitles": [
    {
      "lang_code": "en",
      "label": "English",
      "url": "https://photobundle.oss-ap-southeast-1.aliyuncs.com/Drama/prod/ly/ep-3/subtitles/en.vtt"
    }
  ]
}
```

> **`video_tracks` 对齐 SDK 的 `EpisodeInfo.videoTracks`**：3 档数组 high(1080p)→mid(720p)→low(540p)，每档自带 `id` + 该档**编码后**的 `width`/`height` + 该档完整 m3u8 文本（`playlist`）。业务端拼 `videoTracks` 时直接搬 `id`/`width`/`height`，不再按源尺寸推导。⚠️ 旧版的顶层单个 `width`/`height`（只是源尺寸）+ 按 ladder 名索引的 `playlists` map 已废弃 —— 解析器改读 `video_tracks[].{playlist,id,width,height,ladder}`。

| 字段 | 类型 | 说明 |
|---|---|---|
| `drama_slug` / `ep_number` | str / int | 联合定位一集；`episode_id` 是 `"{drama_slug}-ep-{ep_number}"`，由 HLS 端生成，verbatim 透传 |
| `client_updated_at` | str | 该集 `episodes.updated_at`，乱序保护，规则同 drama |
| `duration_ms` | int | 视频时长（毫秒），FFmpeg 探测 |
| `drm.key_uri` | str | **相对路径** `/drm/{slug}/ep-{n}/key`。业务服务器需要在自己的 host 上**实现这个端点**，返回 16 字节 raw 二进制；播放器按 m3u8 自身 host 解析这条 URI |
| `drm.key_base64` | str | 16 字节 AES key 的 base64。`base64.b64decode(key_base64)` MUST 得到正好 16 字节 |
| `drm.iv_hex` | str ∣ null | 32 字符的 hex IV。可空（播放器从 m3u8 的 `#EXT-X-KEY:IV` fallback） |
| `video_tracks[]` | array | 逐档数组，排序 high → mid → low，对齐 SDK `EpisodeInfo.videoTracks` |
| `video_tracks[].id` | str | 档位身份 `high`=1080p / `mid`=720p / `low`=540p，透传 SDK `videoTracks[].id` |
| `video_tracks[].ladder` | str | 该档 ladder 名 `1080p`/`720p`/`540p`，写盘路径段用 |
| `video_tracks[].width` / `.height` | int ∣ null | 该档**编码后**分辨率（非源尺寸），与 SDK `videoTracks[].width/height` 同口径；老数据可能是 null（升级前已存在的行） |
| `video_tracks[].playlist` | str | 该档**完整 m3u8 文本**。`#EXT-X-MAP:URI` 和 segment 行是**绝对的 OSS prod URL**（`https://photobundle.oss-ap-southeast-1.aliyuncs.com/Drama/prod/...`）。`#EXT-X-KEY:URI` 是 `/drm/{slug}/ep-{n}/key` 相对路径 |
| `cover_url` | str | **绝对 prod OSS URL**。业务服务器只记录不拉取；客户端直连 OSS |
| `subtitles[].url` | str | 同上，每条字幕的绝对 prod OSS URL |

**处理流程**（业务服务器 SHALL 按顺序执行）：

1. 验证 `X-API-Key`，不匹配 → 401。
2. 检查该剧是否已存在（前置同步过）：找不到 → **409** `{"error": "drama not synced first"}`。
3. 检查 `client_updated_at` 乱序 → 409。
4. 解码 `drm.key_base64` 得 16 字节，写入业务服务器自己的 keys 目录（推荐 `<biz_OUT_DIR>/{slug}/keys/ep-{n}.key`）。
5. 遍历 `video_tracks`，把每档的 `playlist` 文本写到 `<biz_OUT_DIR>/{slug}/ep-{n}/{ladder}/media-{ladder}.m3u8`（`{ladder}` 取该档的 `video_tracks[].ladder`）。
6. Upsert `episodes` 行（drama_slug, ep_number 联合主键）：把每档 `video_tracks[].{id,width,height}` 存进 DB（给客户端时直接拼 `videoTracks`），`cover_url` / `subtitles[].url` 的 OSS 绝对 URL 作为 opaque 字符串存。

**注意**：m3u8 里引用的 `init-{ladder}.mp4` 和 `seg-{ladder}-N.m4s`、payload 里的 `cover_url` / `subtitles[].url` 已经由 HLS 端上传/编码路径放在了 `Drama/prod/{slug}/ep-{n}/...` 下。**你们什么都不用做** —— 客户端按 m3u8 / `EpisodeInfo` 里的绝对 OSS URL 直接走 OSS（CDN）拿。

**响应**：

| 状态码 | body | 含义 |
|---|---|---|
| `200` | `{"ok": true, "client_updated_at": "...", "synced_at": "..."}` | 同步成功 |
| `401` | `{"error": "..."}` | API key 不匹配 |
| `409` | `{"error": "drama not synced first"}` 或 `{"error": "stale payload"}` | 前置缺失或乱序 |

---

### 4.4 `DELETE /sync/episodes/{slug}/{ep}` — 删除一集

无 body。

**处理流程**：

1. 验证 `X-API-Key`，不匹配 → 401。
2. 删除该集的本地数据：episode 行、m3u8 文件、字幕、封面、DRM key 文件。
3. **不**删除剧行（即使是该剧最后一集）；剧的删除由 `DELETE /sync/dramas/{slug}` 单独触发。
4. **幂等**：集不存在也返回 204。

**响应**：

| 状态码 | 含义 |
|---|---|
| `204` | 删除成功（或目标本就不存在） |
| `401` | API key 不匹配 |

HLS 端在收到 2xx 后会调用 `unpublish_episode_from_prod(slug, ep_dir)` 一次（前缀级 sweep）把 OSS prod 端该集的全部对象（三档 ladder + cover + 字幕）删掉。

---

### 4.5 `PUT /sync/featured-categories` — 整体替换运营分类

运营分类通过独立接口同步，**不再**包含在 `POST /sync/dramas` 的单剧 payload 中。HLS 端发送四个按剧分类和一个跨剧精选集列表的完整有序快照：

```json
{
  "categories": {
    "recommend": ["ly", "nirvana-in-fire"],
    "new": ["new-drama"],
    "hot": ["ly", "hot-drama"],
    "exclusive": []
  },
  "featured_episodes": [
    {"drama_slug": "ly", "ep_number": 12},
    {"drama_slug": "new-drama", "ep_number": 3}
  ]
}
```

数组顺序就是客户端展示顺序；同一部剧可以同时出现在多个分类中。`categories` 必须且只能包含以下四个 key：

| key | 中文 | 值 |
|---|---|---|
| `recommend` | 推荐 | 有序 drama slug 数组 |
| `new` | 最新 | 有序 drama slug 数组 |
| `hot` | 最热 | 有序 drama slug 数组 |
| `exclusive` | 独家 | 有序 drama slug 数组；`[]` 表示清空 |

`featured_episodes` 是有序对象数组；每项必须且只能包含：

| 字段 | 类型 | 说明 |
|---|---|---|
| `drama_slug` | str | 已同步到业务端的剧 slug |
| `ep_number` | int | 该剧下已同步的正整数集号 |

数组顺序就是客户端精选集展示顺序；同一 `(drama_slug, ep_number)` 不得重复，`[]` 表示清空精选集。

**处理流程**（业务服务器 MUST 在一个事务内完成）：

1. 验证 `X-API-Key`，不匹配 → 401。
2. 验证顶层同时包含 `categories` 和 `featured_episodes`；验证四个固定分类 key 全部存在且没有额外 key。格式错误 → 400。
3. 验证分类数组内 slug 不重复；验证精选集每项字段、slug 格式、正整数集号及复合引用不重复。格式错误 → 400。
4. 验证每个分类 slug 对应的 drama 已存在，并验证每个精选集引用对应的 drama 和 episode 已存在；任一不存在 → 409，并且五个集合均不得改变。
5. 整体删除旧关系并按数组下标写入新关系：
   - 分类表建议为 `featured_category_items(category, drama_slug, sort_order)`，对 `(category, drama_slug)` 和 `(category, sort_order)` 建唯一约束。
   - 精选集表建议为 `featured_episode_items(drama_slug, ep_number, sort_order)`，对 `(drama_slug, ep_number)` 和 `sort_order` 建唯一约束，并使用复合外键关联 episodes。
6. 提交事务并返回 200。同一快照重复提交必须幂等；空数组必须清空对应集合。

**响应**：

| 状态码 | body | 含义 |
|---|---|---|
| `200` | `{"ok": true}` | 四个分类和精选集已原子替换 |
| `400` | `{"error": "invalid featured categories payload"}` | key / 数组 / 重复 slug 或集引用不合法 |
| `401` | `{"error": "..."}` | API key 不匹配 |
| `409` | `{"error": "drama or episode not synced", ...}` | 引用了业务端不存在的剧或集；不得部分写入 |
| `5xx` | `{"error": "..."}` | 内部错误；事务必须回滚 |

HLS 管理端触发入口是 `POST /admin/featured-categories/sync`。本地分类或精选集成员/顺序有实际变化时按钮高亮；业务服务器返回 2xx 后恢复普通样式。非 2xx / 网络错误会在 HLS 管理接口表现为 502，按钮保持高亮，操作员可重试完整快照。

业务端给客户端返回精选集时，必须按 `featured_episode_items.sort_order ASC` 查询，并关联 drama / episode 组装剧名、封面、播放和付费信息；不要按集号或更新时间二次排序。

删除剧时建议通过业务端外键级联移除其分类和精选集关系，删除集时级联移除对应精选集关系。HLS 端删除已选剧或集后也会标记运营快照 dirty，下一次完整快照会重新收敛两端状态。

---

## 5. 资产分发拓扑（v2.0）

> v1.0 → v2.0 BREAKING：海报 / 封面 / 字幕从"业务服务器主动拉 HLS 服务器"改为"OSS 直发"。详见 §13。

四类资产由 HLS 端直接写入 OSS prod 前缀；sync 阶段只把 prod object key 推给业务服务器。迁移完成后，sync 阶段不再逐对象检查 prod/staging，也不再做 staging fallback copy。

| 资产 | OSS prod 路径 | sync 时如何处理 |
|---|---|---|
| init / segment | `Drama/prod/{slug}/{ep_dir}/{ladder}/...` | 生成 prod-flavored m3u8 |
| 海报 | `Drama/prod/{slug}/poster/{lang}[-vN].{ext}` | 返回 prod object key |
| 集封面 | `Drama/prod/{slug}/{ep_dir}/cover.jpg` | 返回 prod object key |
| 字幕 | `Drama/prod/{slug}/{ep_dir}/subtitles/{lang}.vtt` | 返回 prod object key |

业务服务器在 `/sync/*` 收到的 `poster_url` / `cover_url` / `subtitles[].url` 都是**已经在 prod 前缀就位**的绝对 OSS URL：

- **绝对**（含 `https://photobundle.oss-ap-southeast-1.aliyuncs.com/Drama/prod/...`），不是相对路径。
- **opaque**：业务服务器存进 DB / 透传给 SDK 客户端就行；**MUST NOT 主动 GET** 这些 URL。
- 客户端按 m3u8 / `EpisodeInfo` 里的绝对 URL 直连 OSS（CDN 友好）。

**业务服务器侧不需要任何 HTTP 出站**到 HLS 服务器或到 OSS。整个 `/sync/*` 流程是"接收 JSON → 写 DB → 200"。

---

## 6. DRM 密钥处理

### 6.1 业务服务器需要实现 `GET /drm/{slug}/{ep_dir}/key`

- 入参：路径 `slug` / `ep_dir`（形如 `ep-3`）。
- 出参：**16 字节 raw binary**，`Content-Type: application/octet-stream`。
- 鉴权：暂未要求（按 SDK 部署形态决定；如果客户端走业务服务器认证，可在这里检查会话 token）。

### 6.2 关键 verbatim 契约

m3u8 里的 `#EXT-X-KEY:URI="/drm/{slug}/ep-{n}/key"` 与业务服务器实际暴露的 `/drm/{slug}/ep-{n}/key` 路径**必须字节级一致**。播放器（ExoPlayer / hls.js）会按 m3u8 自身的 host 解析这条相对 URI，因此该 host 必须由业务服务器提供。

### 6.3 16 字节校验

落盘 key 文件之前请校验：

```python
key = base64.b64decode(payload["drm"]["key_base64"])
assert len(key) == 16, f"invalid AES key length: {len(key)}"
```

### 6.4 IV 处理

- `iv_hex` 非空 → 32 字符 hex，对应 16 字节 IV。播放器解密时用这个。
- `iv_hex` 为 null → 播放器从 m3u8 的 `#EXT-X-KEY:IV` 字段 fallback。

业务服务器无须解密；DRM key + IV 是给客户端的，业务服务器只是把它们按客户端的 fetch 路径准备好。

---

## 7. OSS 访问

### 7.1 OSS 凭证

目前 staging 和 prod 共用 bucket `photobundle`、共用一套 access key（硬编码在 HLS 端 `app/oss_upload.py`）。业务服务器**只读** prod 前缀，不需要 access key —— 所有 prod 端 m3u8 / .mp4 / .m4s 都在 OSS bucket 公开可读，按绝对 URL 直接 GET。

如果未来要把 prod 切到独立 bucket / 独立凭证 / 私有 ACL，需要新开 spec 升级协议。

### 7.2 OSS CORS

OSS bucket CORS 必须允许 GET 来自客户端 host 的 Origin（浏览器播放器走 hls.js 时需要 CORS；ExoPlayer / iOS 原生不走 CORS）。Staging 和 prod 共用 bucket 共用 CORS。

如果 SDK 客户端通过业务服务器域名播放，CORS 规则里需要加业务服务器的 Origin。

### 7.3 OSS 路径常量（信息）

| 常量 | 值 |
|---|---|
| Bucket | `photobundle` |
| Endpoint | `https://oss-ap-southeast-1.aliyuncs.com` |
| Public base | `https://photobundle.oss-ap-southeast-1.aliyuncs.com` |
| Staging 前缀 | `Drama/staging/{slug}/{ep_dir}/{ladder}/` |
| Prod 前缀 | `Drama/prod/{slug}/{ep_dir}/{ladder}/` |
| Init 文件名约定 | `init-{ladder}.mp4` |
| Segment 文件名约定 | `seg-{ladder}-{N}.m4s` |

---

## 8. 业务服务器对外的 SDK API（建议形态）

HLS 端的 `/api/*` 端点是给本地调试用的；**业务服务器需要实现自己的同形 SDK API**，因为：
- 客户端只跟业务服务器通信（HLS 服务器在内网）；
- m3u8 引用的 `Drama/prod/...` URL 只有业务服务器同步过来的数据才会指向它；
- 区域 / 用户 / 鉴权 / 并发 / 限流策略是业务服务器侧的。

建议至少实现：

| 端点 | 用途 |
|---|---|
| `GET /api/dramas` | 剧目录（`DramaSummary[]`） |
| `GET /api/dramas/{slug}/episodes` | 一部剧的全部 ready 集（`EpisodeInfo[]`） |
| `GET /api/episodes/{slug}/{ep}` | 单集的 `EpisodeInfo` |
| `GET /api/languages` | 可用语言列表（按 SDK 字幕选择器消费） |
| `GET /api/tags` | 标签列表（带 `?lang=` 解析 —— 这是 follow-up 的 `sdk-search-and-localization` capability） |
| `GET /api/actors` | 演员列表（同上） |

`EpisodeInfo` schema 见 HLS 仓库的 [`episode-info-schema.json`](../episode-info-schema.json)。**关键字段**：

- `playUrl`：业务服务器侧建议指向自己的 m3u8 路径（不是 HLS 端的 `/videos/...`）。
- `coverUrl` / `posterUrl`：业务服务器自己 host 的相对路径。
- `initUrl` / `firstSegUrl`：可以是 OSS prod 绝对 URL（client warmup 用）。
- `drm.keyUri`：业务服务器侧 `/drm/{slug}/ep-{n}/key`，与 m3u8 里的 `#EXT-X-KEY:URI` 字节级一致。
- `drm.keyBase64`：可选 —— SDK 用 `keyUri` 主动拉，或者在 `EpisodeInfo` 里嵌 `keyBase64` 直接预热（看你们设计）。
- `subtitles`：每条 `{langCode, label, url}`，url 指向业务服务器 host 上的 vtt 文件。

---

## 9. 状态机（HLS 端的同步状态，仅供参考）

业务服务器**不需要**关心 HLS 端的状态机；这部分仅说明 HLS 端如何观察同步结果，方便排错。

```
dirty   ──► syncing ──► clean
              │
              └──► sync_failed
pending_delete ──► syncing ──► (HLS 端的行物理删除)
                       │
                       └──► sync_failed
```

- HLS 端调你们的 `/sync/*` 后，根据返回码：
  - **2xx** → HLS 端把行翻成 `clean`（或在 delete 流程里物理删除该行）。
  - **非 2xx** → HLS 端把行翻成 `sync_failed`，错误回显在管理后台徽章上。
- HLS 端**没有**自动重试。操作员看到红色徽章后会点"重试"，重新发同样的 payload。
- 因此你们的 `/sync/*` 必须**幂等**：同一个 payload 重复调用，结果应该和调一次一样。

四个按剧分类和精选集共享独立于 drama / episode 行状态机的 dirty 位：

- 添加、移除或调整分类/精选集顺序 → dirty，同步按钮高亮。
- 重复保存相同的最终有序数组 → 状态不变，不会误高亮。
- `PUT /sync/featured-categories` 返回 2xx → clean；失败 → 保持 dirty。

---

## 10. 部署 / 网络

### 10.1 网络（v2.0）

- HLS 服务器 → 业务服务器：HTTP `/sync/*` 调用。
- 业务服务器 → HLS 服务器：**0 出站**（v2.0 起业务服务器不再拉任何字节）。
- 业务服务器 → 阿里云 OSS：**0 出站**（除非你们想做 prod 切片镜像 / CDN 主动预热，那是优化场景）。
- 客户端 → 业务服务器：SDK API + DRM key（16 字节）。
- 客户端 → 阿里云 OSS：m3u8 / cover / poster / subtitle / init / segment 全部直连 OSS prod 前缀（`Drama/prod/...`），可经 CDN。

整体上业务服务器只承担"元数据 + DRM key"职责；所有大字节资源都不经过它。这意味着业务服务器可以无状态地横向扩展，HLS 服务器可以纯内网部署（业务服务器无需访问它）。

### 10.2 业务服务器侧的环境变量（建议）

| 变量 | 作用 |
|---|---|
| `BUSINESS_SYNC_API_KEY` | 与 HLS 端共享的 API key；从 `X-API-Key` 取出来比对 |
| `BIZ_OUT_DIR` | 落盘根目录（m3u8 / DRM key 文件；v2.0 起不再含 cover / poster / subtitle —— 那三类直走 OSS） |
| `BIZ_DB_PATH` | 业务侧 DB（持久化 dramas / episodes 行 + 三类资产的 OSS 绝对 URL） |

---

## 11. 错误码总结

| HTTP 码 | 出现场景 | HLS 端如何呈现 |
|---|---|---|
| 200 / 204 | 成功 | 行 → `clean`（或物理删除） |
| 401 | `X-API-Key` 不匹配 | 行 → `sync_failed`，错误："业务 sync HTTP 401: ..." |
| 409 | `client_updated_at` 乱序 / 剧未先同步 / 分类快照引用不存在的剧 | 剧集行 → `sync_failed`；分类按钮保持高亮，先同步缺失剧后重试 |
| 5xx 其它 | 业务服务器内部错误 | 行 → `sync_failed`，错误字符串截断到 ~512 字符回显 |

> 注：v1.0 协议曾有 502（业务服务器拉海报/封面/字幕字节失败）；v2.0 资产直走 OSS 后该路径不复存在，502 已从协议中移除。

---

## 12. 端到端示例时序

操作员上传一集 + 同步整部剧的完整链路：

```
操作员                HLS 服务器              业务服务器               OSS
  │                      │                        │                    │
  │ 上传 mp4 + 海报 + 字幕                        │                    │
  ├─────────────────────►│                        │                    │
  │                      │ pipeline.sh 切片+加密  │                    │
  │                      │ publish_ladder × 3     │                    │
  │                      │ upload_cover_to_staging│                    │
  │                      │ upload_poster_to_staging × N                │
  │                      │ upload_subtitle_to_staging × N              │
  │                      ├──────────────────────────────────────────►  │ Drama/prod/...
  │                      │ episode / drama 行 sync_status=dirty        │
  │                      │                        │                    │
  │ 点击"[同步整部剧]"   │                        │                    │
  ├─────────────────────►│                        │                    │
  │                      │ publish_*_to_prod (生成 prod key / m3u8)    │
  │                      │                        │                    │
  │                      │ POST /sync/dramas      │                    │
  │                      │   (含 prod 海报绝对 URL) │                  │
  │                      ├───────────────────────►│                    │
  │                      │   200 OK               │                    │
  │                      │◄───────────────────────┤                    │
  │                      │ drama 行 sync_status=clean                  │
  │                      │                        │                    │
  │                      │ POST /sync/episodes    │                    │
  │                      │   (含 prod m3u8 文本 + prod cover/字幕 URL) │
  │                      ├───────────────────────►│                    │
  │                      │   200 OK (业务服务器 0 出站)                │
  │                      │◄───────────────────────┤                    │
  │                      │ episode 行 sync_status=clean                │
  │                      │                        │                    │
  │ 徽章变绿 (clean)     │                        │                    │
  │◄─────────────────────┤                        │                    │
  │                                                                    │
  │ ......（一段时间后，客户端来访问）                                 │
  │                                                                    │
客户端                                          业务服务器              OSS
  │                                                │                    │
  │ GET /api/episodes/ly/3                         │                    │
  ├───────────────────────────────────────────────►│                    │
  │   EpisodeInfo (含 playUrl + 绝对 OSS cover/poster/subtitle URL)    │
  │◄───────────────────────────────────────────────┤                    │
  │                                                │                    │
  │ GET m3u8                                       │                    │
  ├───────────────────────────────────────────────►│                    │
  │ GET /drm/ly/ep-3/key (16 bytes)                │                    │
  ├───────────────────────────────────────────────►│                    │
  │                                                │                    │
  │ GET cover.jpg / poster.jpg / subtitle.vtt      │                    │
  ├──────────────────────────────────────────────────────────────────► │ (Drama/prod/)
  │ GET init-720p.mp4                              │                    │
  ├──────────────────────────────────────────────────────────────────► │
  │ GET seg-720p-N.m4s × N                         │                    │
  ├──────────────────────────────────────────────────────────────────► │
  │                                                │                    │
  │ AES-128-CBC 解密 → 播放                                              │
```

---

## 13. 协议变更历史

| 版本 | 日期 | 变更 |
|---|---|---|
| v1.0 | 2026-05-07 | 首版：4 个 `/sync/*` 端点 + URL 拉取 contract + 双 OSS 前缀 |
| **v2.0 BREAKING** | 2026-05-07 | 海报 / 封面 / 字幕从"业务服务器主动拉 HLS 服务器"改为"OSS 直发"。`poster_url` / `cover_url` / `subtitles[].url` 从相对路径变为**绝对 prod OSS URL**（业务服务器 opaque 存储不拉取）。`502` 状态码从协议中**移除**。业务服务器侧 `HLS_STAGING_HOST` env 不再需要。 |
| **v3.0 BREAKING** | 2026-07-20 | 运营分类从 `POST /sync/dramas` 拆出，新增 `PUT /sync/featured-categories` 完整有序快照；固定分类扩展为推荐 / 最新 / 最热 / 独家。 |
| **v4.0 BREAKING** | 2026-07-28 | `PUT /sync/featured-categories` 顶层新增必填 `featured_episodes` 有序数组；四个按剧分类和跨剧精选集必须在同一事务内原子替换。 |
| **v5.0 BREAKING** | 2026-07-29 | `POST /sync/dramas` 新增必填非负整数 `total_episodes`；由 HLS 端统计有效集数，排除 `pending_delete`。 |

### v4.0 → v5.0 业务服务器迁移

1. 给 `dramas` 表增加非负整数 `total_episodes`；上线前可用现有 episode 行数回填，无法确认时先使用 `0`。
2. 更新 `POST /sync/dramas` parser，把 `total_episodes` 设为必填并校验 `>= 0`。
3. Upsert 剧时直接持久化 payload 中的权威值；不要用业务服务器当前的 episode 行数覆盖它，因为剧同步可能早于集同步。
4. 客户端剧摘要/详情需要总集数时读取 `dramas.total_episodes`，不要临时关联 episodes 计算。
5. 先部署 v5 接收端，再升级 HLS 管理服务器；随后重新同步各剧，完成线上数据校准。

### v3.0 → v4.0 业务服务器迁移

1. 新增有序关系表 `featured_episode_items(drama_slug, ep_number, sort_order)`；对复合集引用和顺序分别建立唯一约束，并关联现有 episodes 表。
2. 更新 `PUT /sync/featured-categories` parser：顶层同时接收 `categories` 和必填 `featured_episodes`，校验每个精选集引用的剧与集已存在。
3. 将原先“四类原子替换”的事务扩大为“四类 + 精选集原子替换”；任一剧/集缺失时返回 409，五个集合全部保持原值。
4. 客户端精选集查询严格按 `sort_order ASC` 返回，并关联 drama / episode 元数据；不得按集号或更新时间重新排序。
5. 先部署 v4 接收端，再由运营人员点击一次“同步运营分类”；旧 v3 接收端若严格校验顶层字段，会拒绝新增字段。

### v2.0 → v3.0 业务服务器迁移

1. 从 `POST /sync/dramas` parser 中删除 `featured_categories` 字段；单剧同步不再修改运营分类关系。
2. 新增有序关系表（建议 `featured_category_items(category, drama_slug, sort_order)`）以及 `PUT /sync/featured-categories`。
3. 接口必须先验证全部 slug，再在一个事务内替换四类，避免只更新部分分类。
4. 客户端查询推荐 / 最新 / 最热 / 独家时按 `sort_order ASC` 返回。
5. 部署接收端后，由运营人员在 HLS 后台点击一次“同步运营分类”发布初始快照。

### v1.0 → v2.0 业务服务器迁移

1. 把 `/sync/*` 处理流程里的"GET poster_url / cover_url / subtitle_url 拉字节"步骤删掉。
2. 把 `poster_url` / `cover_url` / `subtitles[].url` 当 opaque 字符串存进 DB；`EpisodeInfo` / `DramaSummary` 输出时 verbatim 透传。
3. 删除业务服务器侧的 `HLS_STAGING_HOST` env / 配置。
4. 删除 v1.0 在 `<biz_OUT_DIR>/{slug}/poster/`、`<biz_OUT_DIR>/{slug}/{ep_dir}/cover.jpg`、`<biz_OUT_DIR>/{slug}/{ep_dir}/subtitles/` 留下的本地文件（迁移完后业务服务器不再拥有这些字节，HLS 端 + OSS 是唯一来源）。
5. 502 异常分支 / 错误处理代码可以删了。

HLS 端配套：升级前如果已经有线上数据，需要跑一次 `OSS_ENABLED=true ./venv/bin/python scripts/backfill_assets_to_oss.py` 把现存的本地海报/封面/字幕回填到 OSS staging，然后操作员点"[同步全部]"把 prod 端推上去。

未来变更建议走 OpenSpec change（`openspec/changes/` 下新建一个 change，proposal 描述协议改动，业务服务器侧同步升级）。
