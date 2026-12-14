import base64
import binascii
import re

from fastapi import APIRouter, HTTPException, Path
from fastapi.responses import Response

from .. import db
from ..config import settings

router = APIRouter(prefix="/drm")


@router.get("/{drama_slug}/{episode_id}/key")
async def get_key(
    drama_slug: str = Path(..., pattern=r"^[a-z0-9][a-z0-9-]*$"),
    # 放宽以兼容两种历史格式：
    #   短形式   `ep-{n}`               — 新代码 (sdk-drama-listing D8 之后)
    #   完整形式 `{slug}-ep-{n}`        — 旧代码 (hls-management-server 初版)
    # 文件名直接等于 URL 段，两种布局的磁盘产物都能命中对应 key 文件；
    # pattern 仍然保持 slug-like ASCII，阻止任何 `/` 或 `..` 的路径穿越。
    episode_id: str = Path(..., pattern=r"^[a-z0-9][a-z0-9-]*$"),
) -> Response:
    key_path = settings.out_dir / drama_slug / "keys" / f"{episode_id}.key"
    if key_path.is_file():
        data = key_path.read_bytes()
    else:
        # 本地 keys/ 丢失（OUT_DIR 被清）时回落到 DB 的 key_b64。只覆盖当前版本：
        # 行的 key_uri 必须与请求路径逐字一致（同 #EXT-X-KEY:URI 契约）。
        data = _key_from_db(drama_slug, episode_id)
        if data is None:
            raise HTTPException(status_code=404, detail="key not found")
    if len(data) != 16:
        raise HTTPException(status_code=500, detail="key file must be exactly 16 bytes")
    return Response(
        content=data,
        media_type="application/octet-stream",
        headers={"Cache-Control": "no-store"},
    )


_EP_DIR_RE = re.compile(r"^ep-(\d+)(?:-v\d+)?$")


def _key_from_db(drama_slug: str, episode_id: str) -> bytes | None:
    seg = episode_id.removeprefix(f"{drama_slug}-")  # 兼容旧 `{slug}-ep-{n}` 形式
    m = _EP_DIR_RE.match(seg)
    if not m:
        return None
    row = db.get_by_slug_ep(drama_slug, int(m.group(1)))
    if row is None or not row.get("key_b64"):
        return None
    if row.get("key_uri") != f"/drm/{drama_slug}/{episode_id}/key":
        return None
    try:
        return base64.b64decode(row["key_b64"], validate=True)
    except (binascii.Error, ValueError):
        return None
