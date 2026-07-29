# 业务服务器同步 API

HLS 管理服务器通过 5 个 HTTP 接口把剧 / 集 / 翻译 / 标签 / 演员 / 字幕 / 封面 / 海报 / DRM，以及四个有序运营分类和一个跨剧精选集列表推送给业务服务器。媒体字节由 HLS 端在编码/上传阶段直接写入 TOS prod 前缀；同步时业务服务器只接 JSON。

---

## 通用

| 项 | 值 |
|---|---|
| Content-Type | `application/json`（DELETE 无 body） |
| 鉴权 | 每个请求带 `X-API-Key: <共享密钥>`；不匹配 → **401** |
| 编码 | UTF-8 |
| 时间戳 | ISO 8601 UTC，例如 `2026-05-19T01:23:45Z` |
| TOS bucket | `coocent-drama` @ `tos-ap-southeast-1.volces.com`（HLS 端写 prod，业务端只读 prod） |
| TOS prod 前缀 | `Drama/prod/{slug}/...` |

**乱序保护**：所有 upsert 请求带 `client_updated_at`；业务服务器对比 DB 里已存的版本，若收到的 `client_updated_at` ≤ 已存的 → 返回 **409** `{"error":"stale payload","stored_client_updated_at":"..."}`，HLS 端不会自动重试，由操作员手动触发。

**幂等**：所有 DELETE 端点对"目标不存在"返回 **204**（不要 404）。

**错误回显**：业务服务器 ≥400 响应的 body（≤512 字节）会原样落到 HLS 端 `sync_error` 列，操作员鼠标 hover 红色徽章能看到。

### 关键约定：媒体引用一律是 object key，不是 URL

为了 CDN 友好，sync payload 里**所有**指向 TOS 对象的字段都是**对象 key**（不含 host），形如 `Drama/prod/ly/poster/zh-rCN.jpg`。业务服务器自己持有一个 `MEDIA_BASE_URL` 配置，默认 `https://coocent-drama.tos-ap-southeast-1.volces.com`，上 CDN 后改成 CDN 域名（例如 `https://cdn.example.com`）。

给客户端返数据时：

- 静态资产（poster / cover / 字幕）：`f"{MEDIA_BASE_URL}/{key}"` 拼成完整 URL 返给 SDK。
- m3u8：拿到 sync 推过来的 m3u8 文本 → 行级 rewrite：跳过 `#` 开头注释和 `#EXT-X-KEY:URI`（相对路径，由业务端自己 host），把其它行（即 `#EXT-X-MAP:URI="..."` 的 URI 内容 + 裸的 segment 行）前缀拼 `MEDIA_BASE_URL/` 后再返给客户端。

**例外**（保持不变）：

| 字段 | 形态 | 原因 |
|---|---|---|
| `drm.key_uri` / m3u8 `#EXT-X-KEY:URI` | `/drm/{slug}/ep-{n}/key` 相对路径 | 由业务端自己 host，跟着 m3u8 host 解析；inline 缓存友好 |
| `drm.key_base64` / `drm.iv_hex` | inline | 业务端直接下发给客户端，少一次请求，秒开友好 |

---

## 1. `POST /sync/dramas` — upsert 一部剧

**Body**：

```json
{
  "slug": "ly",
  "default_lang": "zh-rCN",
  "free_episodes": 3,
  "is_ongoing": true,
  "total_episodes": 12,
  "client_updated_at": "2026-05-19T01:23:45Z",
  "translations": {
    "zh-rCN": {
      "name": "琅琊榜",
      "synopsis": "豪门复仇 ...",
      "poster_key": "Drama/prod/ly/poster/zh-rCN.jpg",
      "poster_landscape_key": "Drama/prod/ly/poster-landscape/zh-rCN.jpg"
    },
    "en": {
      "name": "Langya Bang",
      "synopsis": null,
      "poster_key": null,
      "poster_landscape_key": null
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
| `slug` | str | 剧主键，`^[a-z0-9][a-z0-9-]*$` |
| `default_lang` | str | 默认语言 code（必须在 `languages` 里） |
| `free_episodes` | int | 前 N 集免费，第 N+1 集起付费；`0` = 全部付费 |
| `is_ongoing` | bool | 是否连载中；`true`=连载中，`false`=已完结 |
| `total_episodes` | int | **必填**，当前有效总集数，最小为 `0`；统计该剧全部集记录，但不含已进入 `pending_delete` 的集 |
| `client_updated_at` | str | HLS 端 `dramas.updated_at`，乱序保护 |
| `translations` | object | 按 `lang_code` 索引；`name` 必填，`synopsis` / `poster_key` / `poster_landscape_key` 可空 |
| `translations[lang].poster_key` | str ∣ null | **TOS prod 对象 key**，例如 `Drama/prod/ly/poster/zh-rCN.jpg`；业务端存进 DB，给客户端时拼 `MEDIA_BASE_URL` |
| `translations[lang].poster_landscape_key` | str ∣ null | 横版海报 **TOS prod 对象 key**，例如 `Drama/prod/ly/poster-landscape/zh-rCN.jpg`；没有上传横版时为 `null` |
| `tags[]` / `actors[]` | array | 各自含 `slug` + `default_lang` + 全部语言翻译 |
| `languages[]` | array | 该剧涉及的全部语言（drama / tag / actor / 字幕语言的并集） |

**处理顺序**：upsert `languages` → `tags` → `actors` → `dramas`（含 `free_episodes` / `is_ongoing` / `total_episodes`）+ 翻译。`total_episodes` 以本请求为权威值持久化，不要根据业务服务器当时已有的 episode 行数重新计算（剧同步可能早于后续集同步）。`poster_key` / `poster_landscape_key` opaque 存进 DB；给客户端拼 URL = `f"{MEDIA_BASE_URL}/{key}"`。

> **接收端升级要求**：`total_episodes` 是新增必填字段。业务服务器须先给 dramas 表增加非负整数字段并部署新版 parser，再升级 HLS 端；首次重新同步各剧后即可获得权威总集数。

**响应**：

| 状态码 | Body | 含义 |
|---|---|---|
| `200` | `{"ok":true,"client_updated_at":"...","synced_at":"..."}` | 同步成功 |
| `401` | `{"error":"..."}` | API key 不匹配 |
| `409` | `{"error":"stale payload","stored_client_updated_at":"..."}` | 乱序保护命中 |
| `4xx`/`5xx` | `{"error":"..."}` | 其它错误（HLS 端 sync_failed） |

---

## 2. `DELETE /sync/dramas/{slug}` — 删一部剧

无 body。

**处理**：删除该剧全部本地数据（drama 行、translations、tag/actor 关联、所有 episodes 行 + m3u8 / 字幕 / 封面 / DRM key）。

**响应**：

| 状态码 | 含义 |
|---|---|
| `204` | 删除成功（或本就不存在） |
| `401` | API key 不匹配 |

> HLS 端在收到 2xx 后会自动调 TOS `unpublish_drama_from_prod(slug)` 扫除该剧 prod 前缀全部对象，**业务端不需要触碰 TOS**。

---

## 3. `POST /sync/episodes` — upsert 一集

**前置**：该剧必须先成功同步过 `POST /sync/dramas` 至少一次，否则 HLS 端不会发出本请求；如果业务端先收到 episode 请求但找不到剧 → 返回 **409** `{"error":"drama not synced first"}`。

**Body**：

```json
{
  "drama_slug": "ly",
  "ep_number": 3,
  "episode_id": "ly-ep-3",
  "client_updated_at": "2026-05-19T01:23:45Z",
  "duration_ms": 150000,
  "drm": {
    "key_uri": "/drm/ly/ep-3/key",
    "key_base64": "QUJDREVGR0hJSktMTU5PUA==",
    "iv_hex": "0f1e2d3c4b5a69788796a5b4c3d2e1f0"
  },
  "video_tracks": [
    {
      "id": "high",
      "ladder": "1080p",
      "width": 608,
      "height": 1080,
      "playlist": "#EXTM3U\n#EXT-X-VERSION:7\n..."
    },
    {
      "id": "mid",
      "ladder": "720p",
      "width": 406,
      "height": 720,
      "playlist": "#EXTM3U\n#EXT-X-VERSION:7\n..."
    },
    {
      "id": "low",
      "ladder": "540p",
      "width": 304,
      "height": 540,
      "playlist": "#EXTM3U\n#EXT-X-VERSION:7\n..."
    }
  ],
  "cover_key": "Drama/prod/ly/ep-3/cover.jpg",
  "subtitles": [
    {
      "lang_code": "en",
      "label": "English",
      "key": "Drama/prod/ly/ep-3/subtitles/en.vtt"
    }
  ]
}
```

> **`video_tracks` 直接对齐 SDK 的 `EpisodeInfo.videoTracks`**：3 档数组，排序 `high`(1080p) → `mid`(720p) → `low`(540p)，每档自带 `id` + 该档**编码后**的 `width`/`height` + 该档的完整 m3u8 文本（`playlist`）。业务端给客户端拼 `videoTracks` 时**直接搬** `id`/`width`/`height`，不需要自己按源尺寸再推导逐档宽高。
>
> ⚠️ **协议变更**：旧版用顶层单个 `width`/`height`（只是**源视频**尺寸，对单档不准）+ 按 ladder 名索引的 `playlists` map。现已改成逐档 `video_tracks`。业务端解析器**必须同步改**：不能再读 `payload.playlists.{ladder}` / `payload.width` / `payload.height`，改读 `payload.video_tracks[].{playlist,id,width,height,ladder}`。`width`/`height` 在老剧集（升级前没记源尺寸）三档均为 `null`。

每档 `video_tracks[].playlist` 的 m3u8 文本举例（三档同构，这里贴 `mid`/720p）：

```m3u8
#EXTM3U
#EXT-X-VERSION:7
#EXT-X-TARGETDURATION:2
#EXT-X-PLAYLIST-TYPE:VOD
#EXT-X-MAP:URI="Drama/prod/ly/ep-3/720p/init-720p.mp4"
#EXT-X-KEY:METHOD=AES-128,URI="/drm/ly/ep-3/key",IV=0x0f1e2d3c4b5a69788796a5b4c3d2e1f0
#EXTINF:2.000000,
Drama/prod/ly/ep-3/720p/seg-720p-0.m4s
#EXTINF:2.000000,
Drama/prod/ly/ep-3/720p/seg-720p-1.m4s
#EXT-X-ENDLIST
```

业务端把这段文本存盘 / 入库时**不要改**。客户端来取时按行 rewrite：

- `#` 开头的注释行：原样输出。
- `#EXT-X-KEY:URI="/drm/..."`：相对路径，**不动**（播放器按业务端自己的 host 解析）。
- `#EXT-X-MAP:URI="Drama/prod/..."` 的 URI 内容 + **裸 segment 行**（不带 `#` 前缀的那种）：前缀拼 `MEDIA_BASE_URL/`。

**rewrite 前后对照**（假设业务端 `MEDIA_BASE_URL = "https://cdn.example.com"`）：

```diff
  #EXTM3U
  #EXT-X-VERSION:7
  #EXT-X-TARGETDURATION:2
  #EXT-X-PLAYLIST-TYPE:VOD
- #EXT-X-MAP:URI="Drama/prod/ly/ep-3/720p/init-720p.mp4"
+ #EXT-X-MAP:URI="https://cdn.example.com/Drama/prod/ly/ep-3/720p/init-720p.mp4"
  #EXT-X-KEY:METHOD=AES-128,URI="/drm/ly/ep-3/key",IV=0x0f1e2d3c4b5a69788796a5b4c3d2e1f0
  #EXTINF:2.000000,
- Drama/prod/ly/ep-3/720p/seg-720p-0.m4s
+ https://cdn.example.com/Drama/prod/ly/ep-3/720p/seg-720p-0.m4s
  #EXTINF:2.000000,
- Drama/prod/ly/ep-3/720p/seg-720p-1.m4s
+ https://cdn.example.com/Drama/prod/ly/ep-3/720p/seg-720p-1.m4s
  #EXT-X-ENDLIST
```

注意 `#EXT-X-KEY` 那行**没动** —— `/drm/...` 是相对路径，跟业务端自家 host 解析，命中你们自己的 DRM key 端点。每条 `#EXTINF:` 后**紧跟着的那行**就是 segment URI，容易因为它"看起来不像 URL"被漏掉，这里 3 条 segment 全部要拼前缀。Python 伪代码：

```python
def rewrite_m3u8(text: str, media_base: str) -> str:
    out = []
    for line in text.splitlines(keepends=True):
        s = line.rstrip('\r\n')
        if s.startswith('#EXT-X-MAP:'):
            # 只替换 URI="..." 里相对路径的那部分
            out.append(re.sub(
                r'URI="(Drama/[^"]+)"',
                lambda m: f'URI="{media_base}/{m.group(1)}"',
                line,
            ))
        elif s.startswith('#') or s == '':
            out.append(line)             # 注释 / 空行 / #EXT-X-KEY 全部原样
        else:
            out.append(f"{media_base}/{line}")   # 裸 segment 行
    return ''.join(out)
```

| 字段 | 类型 | 说明 |
|---|---|---|
| `drama_slug` / `ep_number` | str / int | 联合主键 |
| `episode_id` | str | `"{drama_slug}-ep-{ep_number}"`，HLS 端生成，verbatim 透传给 SDK |
| `client_updated_at` | str | `episodes.updated_at`，乱序保护 |
| `duration_ms` | int | FFmpeg 探测的视频时长 |
| `drm.key_uri` | str | **相对路径** `/drm/{slug}/ep-{n}/key`；与 SDK `EpisodeInfo.drm.keyUri` verbatim 一致 |
| `drm.key_base64` | str | base64 编码的 16 字节 AES key；`base64.b64decode` 后 MUST 恰好 16 字节 |
| `drm.iv_hex` | str ∣ null | 32 字符 hex IV；可空（播放器从 m3u8 `#EXT-X-KEY:IV` fallback） |
| `video_tracks[]` | array | 逐档数组，排序 high → mid → low，对齐 SDK `EpisodeInfo.videoTracks` |
| `video_tracks[].id` | str | 档位身份：`high` = 1080p / `mid` = 720p / `low` = 540p（透传给 SDK `videoTracks[].id`） |
| `video_tracks[].ladder` | str | 该档 ladder 名 `1080p` / `720p` / `540p`（写盘路径段用） |
| `video_tracks[].width` / `.height` | int ∣ null | 该档**编码后**分辨率（非源尺寸）；老数据为 null。直接搬给 SDK `videoTracks[].width/height` |
| `video_tracks[].playlist` | str | 该档完整 m3u8 文本；`#EXT-X-MAP:URI` + segment 行是**对象 key**（`Drama/prod/...`，无 host），`#EXT-X-KEY:URI` 是 `/drm/...` 相对路径 |
| `cover_key` | str | TOS prod 对象 key |
| `subtitles[].key` | str | TOS prod 对象 key |

**处理顺序**：
1. 验证该剧已 upsert 过 → 否则 409。
2. 检查 `client_updated_at` 乱序 → 否则 409。
3. base64 解码 `drm.key_base64` 写到 keys 目录（建议 `<biz_out>/{slug}/keys/ep-{n}.key`）。
4. 遍历 `video_tracks`，把每档的 `playlist` 文本**原样**写到 `<biz_out>/{slug}/ep-{n}/{ladder}/media-{ladder}.m3u8`（`{ladder}` 取该档的 `video_tracks[].ladder`；不要在写盘时 rewrite，rewrite 推迟到给客户端时做，方便 `MEDIA_BASE_URL` 切 CDN 不用回填）。
5. Upsert `episodes` 行：把每档 `video_tracks[].{id,width,height}` 存进 DB（给客户端时直接拼成 `videoTracks`），`cover_key` / `subtitles[].key` 作为 opaque 字符串存。

> m3u8 引用的 `init-*.mp4` / `seg-*.m4s`、payload 里的 `cover_key` / `subtitles[].key` 对应的 TOS 对象已经由 HLS 端放在 prod 前缀；**业务端不需要任何 TOS 出站**。客户端按 `MEDIA_BASE_URL` 拼好的 URL（或解析 m3u8 行 rewrite 后的绝对 URL）直接拿数据，CDN 命中走 CDN，回源到 TOS。

**响应**：

| 状态码 | Body | 含义 |
|---|---|---|
| `200` | `{"ok":true,"client_updated_at":"...","synced_at":"..."}` | 同步成功 |
| `401` | `{"error":"..."}` | API key 不匹配 |
| `409` | `{"error":"drama not synced first"}` ∣ `{"error":"stale payload",...}` | 前置缺失或乱序 |

---

## 4. `DELETE /sync/episodes/{slug}/{ep}` — 删一集

无 body。`{ep}` 是纯数字（无 `ep-` 前缀）。

**处理**：删除该集本地数据（episodes 行 + m3u8 + 字幕 + 封面 + DRM key 文件）。**不**级联删剧。

**响应**：

| 状态码 | 含义 |
|---|---|
| `204` | 删除成功（或本就不存在） |
| `401` | API key 不匹配 |

> HLS 端在收到 2xx 后会自动调 TOS `unpublish_episode_from_prod(slug, ep_dir)` 扫除该集 prod 前缀全部对象（三档 ladder + cover + 字幕）。

---

## 5. `PUT /sync/featured-categories` — 整体替换运营分类

运营分类不再放在 `POST /sync/dramas` 的单剧 payload 中。操作员在 HLS 后台点击“同步运营分类”时，HLS 端独立发送四个按剧分类和一个跨剧精选集列表的**完整有序快照**：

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

| 字段 | 类型 | 说明 |
|---|---|---|
| `categories` | object | 必须且只能包含下面四个固定 key |
| `categories.recommend` | array[str] | 推荐剧目 slug，数组顺序就是客户端展示顺序 |
| `categories.new` | array[str] | 最新剧目 slug，有序 |
| `categories.hot` | array[str] | 最热剧目 slug，有序 |
| `categories.exclusive` | array[str] | 独家剧目 slug，有序；空数组表示清空该分类 |
| `featured_episodes` | array[object] | 跨剧精选集；数组顺序就是客户端展示顺序，`[]` 表示清空 |
| `featured_episodes[].drama_slug` | str | 已同步到业务服务器的剧 slug |
| `featured_episodes[].ep_number` | int | 该剧下已同步的正整数集号 |

**校验与落库要求**：

1. 验证 `X-API-Key`，失败返回 401。
2. 顶层必须同时包含 `categories` 和 `featured_episodes`；`categories` 必须恰好包含 `recommend / new / hot / exclusive` 四个 key。格式错误返回 400。
3. 每个分类值必须是数组，同一数组内不能有重复 slug。`featured_episodes` 必须是数组；每项必须且只能包含合法 `drama_slug` 和正整数 `ep_number`，同一 `(drama_slug, ep_number)` 组合不能重复。
4. 在写入前检查所有分类 slug 对应的 drama 都已存在，并检查每个精选集引用对应的 drama 和 episode 都已存在。任一引用缺失返回 **409**，四个分类和精选集均不得发生变化。
5. 在**同一个数据库事务**中整体替换四个分类、精选集及其顺序：
   - 分类表建议为 `featured_category_items(category, drama_slug, sort_order)`，对 `(category, drama_slug)` 与 `(category, sort_order)` 建唯一约束。
   - 精选集表建议为 `featured_episode_items(drama_slug, ep_number, sort_order)`，对 `(drama_slug, ep_number)` 与 `sort_order` 建唯一约束，并以 `(drama_slug, ep_number)` 外键关联 episodes。
6. 全部成功后提交事务并返回 200。相同快照重复提交必须幂等；空数组必须清空对应集合。

**响应**：

| 状态码 | Body | 含义 |
|---|---|---|
| `200` | `{"ok":true}` | 四个分类和精选集已原子替换 |
| `400` | `{"error":"invalid featured categories payload"}` | key、数组、重复 slug / 集引用等格式错误 |
| `401` | `{"error":"..."}` | API key 不匹配 |
| `409` | `{"error":"drama or episode not synced",...}` | 至少一部剧或一集尚未同步；不得部分写入 |
| `5xx` | `{"error":"..."}` | 业务端内部失败；事务必须回滚 |

业务端给客户端返回精选集时，必须按 `featured_episode_items.sort_order ASC` 查询，并关联 drama / episode 组装客户端需要的剧名、封面、播放和付费信息；不要再按集号或更新时间二次排序。

> 删除剧时建议级联移除分类和精选集关系，删除集时建议级联移除对应精选集关系。HLS 端在删除已选剧或集时也会把运营快照标记为待同步，下一次完整快照会再次收敛两端状态。

---

## 6. 业务端必须实现的 DRM 端点：`GET /drm/{slug}/{ep_dir}/key`

业务端给客户端怎么暴露剧 / 集 / 字幕等数据是你们自己的事（自由组织 API），但 **DRM key 端点是 sync 协议强制约束** —— 因为 m3u8 里 `#EXT-X-KEY:URI` 是 `/drm/{slug}/ep-{n}/key` 相对路径，播放器按 m3u8 自身 host 解析这条 URI，所以这个 host 必须由业务端提供并实现：

- `{ep_dir}` 形如 `ep-3`（带 `ep-` 前缀）。
- 返回：**16 字节 raw binary**，`Content-Type: application/octet-stream`。
- URL 必须与 m3u8 里 `#EXT-X-KEY:URI` **字节级一致**。
- key 字节本身从 `POST /sync/episodes` 的 `drm.key_base64` 解码而来（解码后 MUST 是 16 字节）。

---

## 7. 失败 & 重试

- 业务端 ≥400 / 网络超时 → HLS 端 row 置 `sync_failed`，红色徽章 + 错误文本。
- **没有自动重试**：操作员点"重试本集"或"同步整部剧"再触发一次。
- 同步顺序：drama 先同步（更新 `last_synced_at`），再串行同步该剧名下全部 dirty / pending_delete 集。
- `pending_delete` 状态：HLS 端"删除一集"后行不立刻消失，等同步 `DELETE /sync/episodes/{slug}/{ep}` 收到 2xx 才物理删行 + 清 TOS prod。
- 四个按剧分类和精选集共享独立 dirty 状态：任一成员或顺序实际变化时“同步运营分类”按钮高亮；业务端接受完整 `PUT /sync/featured-categories` 后按钮恢复普通样式。
- 运营快照同步失败不会修改本地分类或精选集，也不会清除 dirty 状态；操作员可再次点击同一按钮重试完整快照。
