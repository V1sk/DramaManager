"""本地 OUT_DIR 缺失时回落到对象存储 prod 前缀（remote-asset fallback）。

背景：编码 worker 在 `STORAGE_PROVIDER=oss|tos` 下把 init / 加密分片 / 封面 /
海报 / 字幕都直传到 `Drama/prod/{slug}/...`，桶内路径与 `OUT_DIR/{slug}/...`
一一对应（`/videos/{rel}` ↔ `{prod_base_url}/{rel}`）。本地目录被清掉（磁盘满、
误删）后，DB 仍认为资产在，预览 / SDK / 同步却全部 404。本模块让这些读路径
"本地优先、缺了读桶"：

* `/videos/` 静态挂载（`main._VideosStaticFiles`）本地 404 时调
  `fallback_response`：图片 302 到桶直链（`<img>` 不受 CORS 约束）；分片 /
  init / 字幕由服务器从桶拉取转发（桶未配 CORS，浏览器 hls.js 不能跨域直取）；
  `media-{ladder}.m3u8` 走 `ensure_local_playlist` 重建。
* m3u8 本身只在本地（以及新版 `publish_ladder` 顺手传的一份桶副本）。重建顺序：
  本地 → 桶副本 → 按桶内分片清单 + DB（`key_uri` / `iv_hex` / `duration_ms`）
  合成。结果回写到本地（几百字节），同步链路 `publish_ladder_to_prod` 也走它。
* DRM 原始 key 由 `routers/drm.py` 回落到 DB 的 `key_b64`（不经本模块）。

只读：本模块从不写桶，只在本地回写重建的 m3u8 / 读取远端字节。
"""

from __future__ import annotations

import logging
import os
import re
import tempfile
from pathlib import Path

import httpx
from starlette.background import BackgroundTask
from starlette.datastructures import Headers
from starlette.responses import FileResponse, RedirectResponse, Response, StreamingResponse
from starlette.types import Scope

from . import db, storage
from .config import ALLOWED_LADDERS, settings

log = logging.getLogger(__name__)

# encode-clear.sh: `-hls_time 2` + 2s GOP + 恒定 FPS → 除最后一段外每段恰好 2s。
SEGMENT_SECONDS = 2.0

_TIMEOUT = httpx.Timeout(60.0, connect=10.0)
_EP_DIR_RE = re.compile(r"^ep-(\d+)(?:-v(\d+))?$")
_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
_PASS_HEADERS = (
    "content-type", "content-length", "content-range", "accept-ranges",
    "etag", "last-modified",
)
_MEDIA_TYPES = {
    ".vtt": "text/vtt; charset=utf-8",
    ".m4s": "video/iso.segment",
    ".mp4": "video/mp4",
}

_async_client: httpx.AsyncClient | None = None


def enabled() -> bool:
    return settings.storage_enabled and storage.provider is not None


def remote_url(rel: str) -> str:
    """`rel` 是相对 OUT_DIR 的路径（== `/videos/` 之后那段），返回桶公网直链。"""
    return f"{storage.provider.prod_base_url}/{rel.lstrip('/')}"


def rel_from_local(path: Path) -> str | None:
    try:
        return path.resolve().relative_to(settings.out_dir).as_posix()
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# Sync helpers (worker threads / sync code paths)
# ---------------------------------------------------------------------------


def fetch_bytes(rel: str) -> bytes | None:
    """GET 桶里的对象；不存在 / 网络失败 → None。"""
    if not enabled():
        return None
    url = remote_url(rel)
    try:
        r = httpx.get(url, timeout=_TIMEOUT)
    except httpx.HTTPError as e:
        log.warning("remote fetch failed %s: %s", url, e)
        return None
    if r.status_code != 200:
        if r.status_code not in (403, 404):
            log.warning("remote fetch %s -> HTTP %s", url, r.status_code)
        return None
    return r.content


def read_text(path: Path) -> str | None:
    """本地文件优先，缺失则读桶里同路径对象。都没有 → None。"""
    if path.is_file():
        return path.read_text(encoding="utf-8", errors="replace")
    rel = rel_from_local(path)
    if rel is None:
        return None
    data = fetch_bytes(rel)
    return None if data is None else data.decode("utf-8", errors="replace")


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _synthesize_playlist(slug: str, ep_dir: str, ladder: str) -> str | None:
    """按桶内分片清单 + DB 行合成与 encode-clear + encrypt-segments 等价的 m3u8。

    只能为**当前版本**合成（旧版本的 key_uri / IV 不在 DB 里）。EXTINF：前 n-1
    段固定 2s，最后一段 = duration_ms − 2·(n−1)，越界退回 2s（误差仅影响进度条
    末端几十毫秒，不影响解码）。
    """
    m = _EP_DIR_RE.match(ep_dir)
    if not m:
        return None
    ep_number, version = int(m.group(1)), int(m.group(2) or 1)
    row = db.get_by_slug_ep(slug, ep_number)
    if row is None or int(row.get("upload_version") or 1) != version:
        return None
    key_uri, iv_hex = row.get("key_uri"), row.get("iv_hex")
    if not key_uri or not iv_hex:
        return None

    prov = storage.provider
    prefix = f"{prov.prod_prefix}/{slug}/{ep_dir}/{ladder}/"
    try:
        keys = prov.list_with_prefix(prefix)
    except Exception as e:  # noqa: BLE001
        log.warning("list %s failed: %s", prefix, e)
        return None
    names = {k.rsplit("/", 1)[-1] for k in keys}
    init_name = f"init-{ladder}.mp4"
    if init_name not in names:
        return None
    seg_re = re.compile(rf"^seg-{re.escape(ladder)}-(\d+)\.m4s$")
    indices = sorted(int(mm.group(1)) for n in names if (mm := seg_re.match(n)))
    if not indices or indices != list(range(len(indices))):
        log.warning("cannot synthesize %s: segments missing or non-contiguous", prefix)
        return None

    n = len(indices)
    durations = [SEGMENT_SECONDS] * n
    duration_ms = row.get("duration_ms")
    if duration_ms:
        last = duration_ms / 1000.0 - SEGMENT_SECONDS * (n - 1)
        if 0 < last <= SEGMENT_SECONDS + 0.5:
            durations[-1] = last
    target = max(1, int(-(-max(durations) // 1)))  # ceil

    lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:7",
        f"#EXT-X-TARGETDURATION:{target}",
        "#EXT-X-MEDIA-SEQUENCE:0",
        "#EXT-X-PLAYLIST-TYPE:VOD",
        "#EXT-X-INDEPENDENT-SEGMENTS",
        f'#EXT-X-MAP:URI="{init_name}"',
        f'#EXT-X-KEY:METHOD=AES-128,URI="{key_uri}",IV=0x{iv_hex}',
    ]
    for i, d in zip(indices, durations):
        lines.append(f"#EXTINF:{d:.6f},")
        lines.append(f"seg-{ladder}-{i}.m4s")
    lines.append("#EXT-X-ENDLIST")
    return "\n".join(lines) + "\n"


def ensure_local_playlist(slug: str, ep_dir: str, ladder: str) -> Path | None:
    """保证 `OUT_DIR/{slug}/{ep_dir}/{ladder}/media-{ladder}.m3u8` 存在。

    本地有 → 直接返回；否则依次尝试桶副本、合成，成功则回写本地并返回路径。
    """
    if ladder not in ALLOWED_LADDERS:
        return None
    local = settings.out_dir / slug / ep_dir / ladder / f"media-{ladder}.m3u8"
    if local.is_file():
        return local
    if not enabled():
        return None
    rel = f"{slug}/{ep_dir}/{ladder}/media-{ladder}.m3u8"
    data = fetch_bytes(rel)
    if data is not None:
        text, how = data.decode("utf-8", errors="replace"), "bucket copy"
    else:
        text, how = _synthesize_playlist(slug, ep_dir, ladder), "synthesized"
    if text is None:
        return None
    _atomic_write(local, text)
    log.info("restored missing playlist %s (%s)", rel, how)
    return local


# ---------------------------------------------------------------------------
# /videos/ fallback (async, request path)
# ---------------------------------------------------------------------------


def _client() -> httpx.AsyncClient:
    global _async_client
    if _async_client is None:
        _async_client = httpx.AsyncClient(timeout=_TIMEOUT)
    return _async_client


async def fallback_response(path: str, scope: Scope) -> Response | None:
    """`/videos/{path}` 本地 404 时的回落。返回 None = 维持 404。"""
    if not enabled():
        return None
    parts = path.replace(os.sep, "/").strip("/").split("/")
    if len(parts) < 2 or any(p in ("", ".", "..") for p in parts) or parts[1] == "keys":
        return None
    rel = "/".join(parts)
    name = parts[-1]
    ext = os.path.splitext(name)[1].lower()

    if ext == ".m3u8":
        if len(parts) != 4 or name != f"media-{parts[2]}.m3u8":
            return None
        import anyio
        local = await anyio.to_thread.run_sync(
            ensure_local_playlist, parts[0], parts[1], parts[2],
        )
        if local is None:
            return None
        return FileResponse(local, media_type="application/vnd.apple.mpegurl")

    if ext in _IMAGE_EXTS:
        return RedirectResponse(remote_url(rel), status_code=302)

    return await _proxy(rel, ext, scope)


async def _proxy(rel: str, ext: str, scope: Scope) -> Response | None:
    method = scope["method"]
    req_headers = {"Accept-Encoding": "identity"}
    if rng := Headers(scope=scope).get("range"):
        req_headers["Range"] = rng
    client = _client()
    url = remote_url(rel)
    try:
        upstream = await client.send(
            client.build_request(method, url, headers=req_headers), stream=True,
        )
    except httpx.HTTPError as e:
        log.warning("remote proxy failed %s: %s", url, e)
        return Response(status_code=502)
    if upstream.status_code not in (200, 206):
        await upstream.aclose()
        return None

    headers = {k: upstream.headers[k] for k in _PASS_HEADERS if k in upstream.headers}
    if ext in _MEDIA_TYPES:
        headers["content-type"] = _MEDIA_TYPES[ext]
    if method == "HEAD":
        await upstream.aclose()
        return Response(status_code=upstream.status_code, headers=headers)
    return StreamingResponse(
        upstream.aiter_raw(),
        status_code=upstream.status_code,
        headers=headers,
        background=BackgroundTask(upstream.aclose),
    )
