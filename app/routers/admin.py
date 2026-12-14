import asyncio
import logging
import re
import shutil
import sqlite3
import uuid
from pathlib import Path

from fastapi import APIRouter, Body, Depends, File, Form, HTTPException, Path as PathParam, Query, Request, Response, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from .. import db, nas, remote_assets
from ..auth import require_can_delete
from ..config import settings
from ..ffmpeg_utils import (
    FfmpegError,
    extract_first_frame,
    probe_duration_ms,
    probe_video_dimensions,
)
from ..work_queue import Job, enqueue, is_tmp_source

router = APIRouter()
log = logging.getLogger("hls.admin")

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_TEMPLATES = Jinja2Templates(
    directory=str(Path(__file__).resolve().parent.parent / "templates")
)


@router.get("/admin", response_class=HTMLResponse)
async def admin_page(request: Request) -> HTMLResponse:
    """Drama cards homepage. Server-rendered using `db.list_dramas_for_homepage()`."""
    rows = db.list_dramas_for_homepage()
    return _TEMPLATES.TemplateResponse(
        request,
        "home.html",
        {"dramas": rows, "nav_active": "home"},
    )


@router.get("/admin/dramas/new", response_class=HTMLResponse)
async def admin_drama_new_page(request: Request) -> HTMLResponse:
    """Create-drama page (form). Languages / tags / actors are populated
    client-side from /api/* endpoints.
    """
    return _TEMPLATES.TemplateResponse(
        request,
        "drama_new.html",
        {"nav_active": "home"},
    )


@router.get("/admin/featured-categories", response_class=HTMLResponse)
async def admin_featured_categories_page(request: Request) -> HTMLResponse:
    """Operations editor for fixed drama categories and featured episodes."""
    groups = db.list_featured_category_overview()
    featured_episodes = db.list_featured_episode_overview()
    episode_picker_dramas = db.list_featured_episode_picker_dramas()
    sync_state = db.get_featured_category_sync_state()
    return _TEMPLATES.TemplateResponse(
        request,
        "featured_categories.html",
        {
            "groups": groups,
            "category_labels": db.FEATURED_CATEGORY_LABELS,
            "category_order": db.FEATURED_CATEGORIES,
            "dramas": db.list_dramas_for_homepage(),
            "featured_episodes": featured_episodes,
            "episode_picker_dramas": episode_picker_dramas,
            "sync_enabled": bool(settings.business_sync_base_url),
            "featured_sync_dirty": sync_state["is_dirty"],
            "nav_active": "featured",
        },
    )


@router.get("/admin/featured-categories.json")
async def admin_featured_categories_json() -> JSONResponse:
    groups = db.list_featured_category_overview()
    return JSONResponse({
        "category_order": list(db.FEATURED_CATEGORIES),
        "category_labels": db.FEATURED_CATEGORY_LABELS,
        "categories": groups,
        "dramas": db.list_dramas_for_homepage(),
        "featured_episodes": db.list_featured_episode_overview(),
        "episode_picker_dramas": db.list_featured_episode_picker_dramas(),
        "sync_state": db.get_featured_category_sync_state(),
    })


@router.put("/admin/featured-categories/{category}")
async def admin_replace_featured_category(
    category: str,
    payload: dict = Body(...),
) -> JSONResponse:
    if category not in db.FEATURED_CATEGORIES:
        raise HTTPException(
            status_code=404, detail=f"featured category '{category}' not found",
        )
    if not isinstance(payload, dict) or set(payload) != {"drama_slugs"}:
        raise HTTPException(
            status_code=400,
            detail="body must be a JSON object containing only drama_slugs",
        )
    drama_slugs = payload["drama_slugs"]
    if not isinstance(drama_slugs, list):
        raise HTTPException(status_code=400, detail="drama_slugs must be an array")
    try:
        stored = db.replace_featured_category_members(category, drama_slugs)
    except db.DramaNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except db.DramaValidationError as e:
        raise HTTPException(status_code=400, detail=f"{e.field}: {e}")
    log.info(
        "replaced featured category category=%s members=%s", category, stored,
    )
    return JSONResponse({
        "category": category,
        "drama_slugs": stored,
        "dramas": db.list_featured_category_overview()[category],
    })


@router.put("/admin/featured-episodes")
async def admin_replace_featured_episodes(
    payload: dict = Body(...),
) -> JSONResponse:
    if not isinstance(payload, dict) or set(payload) != {"episodes"}:
        raise HTTPException(
            status_code=400,
            detail="body must be a JSON object containing only episodes",
        )
    episode_refs = payload["episodes"]
    if not isinstance(episode_refs, list):
        raise HTTPException(status_code=400, detail="episodes must be an array")
    try:
        stored = db.replace_featured_episodes(episode_refs)
    except db.EpisodeNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except db.DramaValidationError as e:
        raise HTTPException(status_code=400, detail=f"{e.field}: {e}")
    log.info("replaced featured episodes members=%s", stored)
    return JSONResponse({
        "episodes": stored,
        "featured_episodes": db.list_featured_episode_overview(),
    })


@router.get("/admin/dramas/{drama_slug}", response_class=HTMLResponse)
async def admin_drama_detail_page(
    request: Request,
    drama_slug: str = PathParam(..., pattern=r"^[a-z0-9][a-z0-9-]*$"),
) -> HTMLResponse:
    """Drama detail page. Server-renders the page with `db.get_drama_full`."""
    full = db.get_drama_full(drama_slug)
    if full is None:
        raise HTTPException(status_code=404, detail=f"drama '{drama_slug}' not found")
    return _TEMPLATES.TemplateResponse(
        request,
        "drama_detail.html",
        {
            "drama": full,
            "nav_active": "home",
            "ai_translate_enabled": settings.ai_translate_enabled,
            "nas_import_enabled": settings.nas_import_enabled,
        },
    )


@router.get("/admin/dramas/{drama_slug}/full")
async def admin_drama_full(
    drama_slug: str = PathParam(..., pattern=r"^[a-z0-9][a-z0-9-]*$"),
) -> JSONResponse:
    """Aggregate read endpoint for the drama detail page. Same shape used by
    server-side rendering and any client-side post-edit refresh.
    """
    full = db.get_drama_full(drama_slug)
    if full is None:
        raise HTTPException(status_code=404, detail=f"drama '{drama_slug}' not found")
    return JSONResponse(full)


@router.put("/admin/dramas/{drama_slug}/featured-categories")
async def admin_replace_drama_featured_categories(
    drama_slug: str = PathParam(..., pattern=r"^[a-z0-9][a-z0-9-]*$"),
    payload: list[str] = Body(...),
) -> JSONResponse:
    if not isinstance(payload, list):
        raise HTTPException(status_code=400, detail="body must be a JSON array")
    try:
        categories = db.replace_drama_featured_categories(drama_slug, payload)
    except db.DramaNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except db.DramaValidationError as e:
        raise HTTPException(status_code=400, detail=f"{e.field}: {e}")
    log.info(
        "updated featured categories slug=%s categories=%s",
        drama_slug, categories,
    )
    return JSONResponse({
        "slug": drama_slug,
        "featured_categories": categories,
    })


@router.get("/admin/dramas/{drama_slug}/episodes/{ep}", response_class=HTMLResponse)
async def admin_episode_detail_page(
    request: Request,
    drama_slug: str = PathParam(..., pattern=r"^[a-z0-9][a-z0-9-]*$"),
    ep: str = PathParam(..., pattern=r"^[0-9]+$"),
) -> HTMLResponse:
    """Episode detail page with embedded hls.js player + subtitle / cover /
    re-upload / delete affordances.
    """
    ep_number = int(ep)
    if ep_number < 1:
        raise HTTPException(status_code=422, detail="ep must be >= 1")
    episode = db.get_by_slug_ep(drama_slug, ep_number)
    if episode is None:
        raise HTTPException(status_code=404, detail=f"episode '{drama_slug}/{ep_number}' not found")
    drama = db.get_drama(drama_slug)
    subtitles = db.list_subtitles_for_slug_ep(drama_slug, ep_number)
    upload_history = db.list_episode_uploads(episode["episode_id"])
    return _TEMPLATES.TemplateResponse(
        request,
        "episode_detail.html",
        {
            "drama": drama,
            "episode": episode,
            "subtitles": subtitles,
            "upload_history": upload_history,
            "nav_active": "home",
            "ai_translate_enabled": settings.ai_translate_enabled,
            "nas_import_enabled": settings.nas_import_enabled,
        },
    )


@router.get("/admin/episodes")
async def admin_episodes() -> JSONResponse:
    rows = db.list_all()
    payload = [
        {
            "drama_slug": r["drama_slug"],
            "drama_name": r["drama_name"],
            "ep_number": r["ep_number"],
            "episode_id": r["episode_id"],
            "status": r["status"],
            "duration_ms": r["duration_ms"],
            "play_url": r["play_url"],
            "cover_url": r["cover_url"],
            "error_message": r["error_message"],
            "progress": r["progress"],
            "can_retry": r["source_path"] is not None,
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
        }
        for r in rows
    ]
    return JSONResponse(payload)


@router.get("/admin/dramas")
async def admin_list_dramas() -> JSONResponse:
    rows = db.list_dramas()
    return JSONResponse([
        {
            "slug": r["slug"],
            "name": r["name"],
            "default_lang": r["default_lang"],
            "ep_count": r["ep_count"],
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
        }
        for r in rows
    ])


@router.post("/admin/dramas")
async def admin_create_drama(
    drama_slug: str = Form(...),
    drama_name: str = Form(...),
    default_lang: str = Form(...),
    # Default 3 free episodes matches typical short-drama UX. Operators can
    # override at create time or edit later via PATCH /admin/dramas/{slug}.
    free_episodes: int = Form(3),
    is_ongoing: bool = Form(True),
) -> RedirectResponse:
    try:
        db.create_drama(
            slug=drama_slug,
            name=drama_name,
            default_lang=default_lang,
            free_episodes=free_episodes,
            is_ongoing=is_ongoing,
        )
    except db.DramaValidationError as e:
        raise HTTPException(status_code=400, detail=f"{e.field}: {e}")
    except db.LanguageNotFoundError as e:
        raise HTTPException(status_code=400, detail=f"default_lang: {e}")
    except db.DramaExistsError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except RuntimeError as e:
        # Schema-mismatch fallback raised by db.create_drama when an old
        # hls.db with the legacy `dramas.name` column is still around.
        log.error("schema mismatch on drama insert: %s", e)
        raise HTTPException(status_code=500, detail=str(e))
    log.info("created drama slug=%s name=%s default_lang=%s",
             drama_slug, drama_name.strip(), default_lang)
    return RedirectResponse(url="/admin", status_code=302)


@router.delete("/admin/dramas/{drama_slug}", dependencies=[Depends(require_can_delete)])
async def admin_delete_drama(
    drama_slug: str = PathParam(..., pattern=r"^[a-z0-9][a-z0-9-]*$"),
) -> JSONResponse:
    row = db.get_drama_with_sync(drama_slug)
    if row is None:
        raise HTTPException(status_code=404, detail="drama not found")

    # Refuse to delete a drama that still has episodes attached.
    with __import__("sqlite3").connect(settings.db_path) as raw:
        ep_count = int(raw.execute(
            "SELECT COUNT(*) FROM episodes WHERE drama_slug=?",
            (drama_slug,),
        ).fetchone()[0])
    if ep_count > 0:
        raise HTTPException(
            status_code=409,
            detail=f"drama has {ep_count} episode(s); delete them first",
        )

    drama_dir = settings.out_dir / drama_slug
    warnings: list[str] = []
    if drama_dir.exists():
        try:
            shutil.rmtree(drama_dir)
        except OSError as e:
            log.warning("failed to remove drama dir %s: %s", drama_dir, e)
            warnings.append(str(drama_dir))

    if settings.storage_enabled:
        from .. import publish
        try:
            await asyncio.to_thread(publish.unpublish_drama_from_staging, drama_slug)
        except Exception as e:  # noqa: BLE001 — OSS 失败不阻塞本地删除
            log.warning("failed to unpublish drama %s from staging OSS: %s", drama_slug, e)
            warnings.append(f"oss-staging:{drama_slug}")

    pending_sync = False
    if row["last_synced_at"] is not None:
        # Two-phase delete: keep the row in pending_delete state. The sync
        # worker will call DELETE /sync/dramas/{slug} on the business server,
        # then call physical_delete_drama once the business server confirms.
        db.set_drama_sync_status(drama_slug, "pending_delete")
        pending_sync = True
        log.info(
            "drama marked pending_delete slug=%s warnings=%d (awaiting sync)",
            drama_slug, len(warnings),
        )
    else:
        # Never synced: prod assets are not business-visible yet, so clean them
        # immediately to avoid direct-upload orphans.
        if settings.storage_enabled:
            from .. import publish
            try:
                await asyncio.to_thread(publish.unpublish_drama_from_prod, drama_slug)
            except Exception as e:  # noqa: BLE001
                log.warning("failed to unpublish unsynced drama %s from prod OSS: %s", drama_slug, e)
                warnings.append(f"oss-prod:{drama_slug}")

        # Never synced: physical delete is safe.
        deleted, _ = db.delete_drama(drama_slug)
        if not deleted:
            log.warning("delete_drama returned False for slug=%s after row check", drama_slug)
        log.info("deleted drama slug=%s warnings=%d", drama_slug, len(warnings))

    return JSONResponse({"ok": True, "warnings": warnings, "pending_sync": pending_sync})


def _ingest_episode_from_file(
    drama_slug: str,
    ep_number: int,
    src_file: Path,
    source_filename: str,
) -> int:
    """Core ingest from an on-disk source — a streamed-upload temp file OR a NAS
    file read in place (nas-source-ingest). Runs ffprobe (duration + dimensions),
    extracts the cover, mirrors it to OSS staging, and persists the row via
    `upsert_pending(source_path=src_file)`. Returns `upload_version`.

    Does NOT itself decide source lifetime: the worker keeps/deletes by location
    (`is_tmp_source`), so a NAS file is never removed. On failure it unwinds only
    a freshly-extracted cover and a TEMP `src_file` — a NAS source is left
    untouched.

    Cover.jpg follows the same versioned episode directory as the media
    artifacts (`ep-{n}` for v1, `ep-{n}-v{V}` for v2+), so sync can publish the
    current version's prod keys without looking in mixed prefixes.

    Raises HTTPException on validation/IO failure.
    """
    episode_id = f"{drama_slug}-ep-{ep_number}"

    def _drop_temp_src() -> None:
        # Never delete a NAS (or other non-temp) source on failure.
        if is_tmp_source(src_file):
            src_file.unlink(missing_ok=True)

    try:
        duration_ms = probe_duration_ms(src_file)
        width, height = probe_video_dimensions(src_file)
    except FfmpegError as e:
        _drop_temp_src()
        raise HTTPException(status_code=400, detail=f"ffprobe failed: {e}")

    temp_cover_path = settings.upload_tmp_dir / f"cover-{uuid.uuid4().hex}.jpg"
    try:
        extract_first_frame(src_file, temp_cover_path)
    except FfmpegError as e:
        temp_cover_path.unlink(missing_ok=True)
        _drop_temp_src()
        raise HTTPException(status_code=400, detail=f"cover extraction failed: {e}")

    old_source, upload_version = db.upsert_pending(
        drama_slug=drama_slug,
        ep_number=ep_number,
        episode_id=episode_id,
        duration_ms=duration_ms,
        cover_url=None,
        source_filename=source_filename,
        width=width,
        height=height,
        source_path=str(src_file),
    )
    ep_dir_name = db.episode_ep_dir(ep_number, upload_version)
    episode_dir = settings.out_dir / drama_slug / ep_dir_name
    cover_path = episode_dir / "cover.jpg"
    cover_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        shutil.move(str(temp_cover_path), cover_path)
    except OSError as e:
        temp_cover_path.unlink(missing_ok=True)
        db.set_status(episode_id, "failed", error_message=f"cover move failed: {e}")
        raise HTTPException(status_code=500, detail=f"failed to store cover: {e}")

    # Mirror cover to OSS staging (assets-to-oss). Failure unwinds the just-
    # extracted cover and a temp source before raising 500 so we don't leave a
    # half-published asset.
    if settings.storage_enabled:
        from .. import publish
        try:
            publish.upload_cover_to_staging(drama_slug, ep_dir_name, cover_path)
        except publish.PublishError as e:
            log.error("OSS staging upload failed for cover %s/%s: %s", drama_slug, ep_dir_name, e)
            cover_path.unlink(missing_ok=True)
            db.set_status(episode_id, "failed", error_message=f"cover staging upload failed: {e}")
            raise HTTPException(
                status_code=500,
                detail=f"failed to mirror cover to OSS staging: {e}",
            )
        except Exception as e:  # noqa: BLE001
            log.exception("OSS unexpected error for cover %s/%s", drama_slug, ep_dir_name)
            cover_path.unlink(missing_ok=True)
            db.set_status(episode_id, "failed", error_message=f"cover staging upload unexpected: {e}")
            raise HTTPException(
                status_code=500,
                detail=f"unexpected OSS error mirroring cover: {e}",
            )

    try:
        _copy_existing_subtitles_to_version(drama_slug, ep_number, upload_version)
    except HTTPException as e:
        db.set_status(episode_id, "failed", error_message=str(e.detail))
        raise
    # Re-ingest over a previously-failed episode leaves the prior TEMP source
    # orphaned in UPLOAD_TMP_DIR (we keep failed-episode sources around to power
    # the "重试" button). Sweep it now — but only if it was a temp file; a prior
    # NAS source must never be deleted.
    if old_source and is_tmp_source(old_source):
        try:
            Path(old_source).unlink(missing_ok=True)
        except OSError as e:
            log.warning("failed to remove orphaned source %s: %s", old_source, e)
    return upload_version


def _process_episode_upload(
    drama_slug: str,
    ep_number: int,
    video: UploadFile,
) -> tuple[Path, int]:
    """Streamed-upload variant used by the batch + single re-upload routes:
    persist the upload to UPLOAD_TMP_DIR, then delegate to
    `_ingest_episode_from_file`. Returns `(tmp_path, upload_version)`.
    """
    tmp_path = settings.upload_tmp_dir / f"upload-{uuid.uuid4().hex}.mp4"
    try:
        with tmp_path.open("wb") as out_f:
            shutil.copyfileobj(video.file, out_f, length=1024 * 1024)
    except OSError as e:
        tmp_path.unlink(missing_ok=True)
        raise HTTPException(status_code=500, detail=f"failed to persist upload: {e}")
    upload_version = _ingest_episode_from_file(
        drama_slug, ep_number, tmp_path, video.filename or "",
    )
    return tmp_path, upload_version


def _copy_existing_subtitles_to_version(
    drama_slug: str,
    ep_number: int,
    upload_version: int,
) -> None:
    """Carry existing subtitles forward to the current episode version.

    Subtitles are keyed by stable episode_id + lang in SQLite, but the actual
    bucket/local path must follow the current media version so sync can publish
    a self-contained `ep-N-vV/` prefix. Missing legacy files are ignored; the
    audit script can catch any prod object gaps after migration.
    """
    ep_dir = db.episode_ep_dir(ep_number, upload_version)
    episode_id = f"{drama_slug}-ep-{ep_number}"
    for row in db.list_subtitles_for_slug_ep(drama_slug, ep_number):
        lang = row["lang_code"]
        old_path = _local_path_from_video_url(row["file_url"])
        new_path = _subtitle_path(drama_slug, ep_number, lang, upload_version)
        if old_path == new_path:
            continue
        if old_path is None:
            continue
        new_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            if old_path.is_file():
                shutil.copy2(old_path, new_path)
            else:
                # 本地 OUT_DIR 丢失：从桶里同路径对象取回旧版本字幕（remote_assets）。
                rel = remote_assets.rel_from_local(old_path)
                data = remote_assets.fetch_bytes(rel) if rel else None
                if data is None:
                    continue
                new_path.write_bytes(data)
        except OSError as e:
            raise HTTPException(
                status_code=500,
                detail=f"failed to copy subtitle '{lang}' to {ep_dir}: {e}",
            )
        if settings.storage_enabled:
            from .. import publish
            try:
                publish.upload_subtitle_to_staging(drama_slug, ep_dir, lang, new_path)
            except publish.PublishError as e:
                new_path.unlink(missing_ok=True)
                raise HTTPException(
                    status_code=500,
                    detail=f"failed to mirror subtitle '{lang}' to OSS staging: {e}",
                )
            except Exception as e:  # noqa: BLE001
                new_path.unlink(missing_ok=True)
                raise HTTPException(
                    status_code=500,
                    detail=f"unexpected OSS error mirroring subtitle '{lang}': {e}",
                )
        db.upsert_subtitle(episode_id, lang, _subtitle_url(drama_slug, ep_number, lang, upload_version))


def _next_ep_number(drama_slug: str) -> int:
    """Compute the next episode number for a drama: MAX(ep_number)+1 over rows
    that are NOT `pending_delete`.

    A synced episode the operator deleted is kept as a hidden `pending_delete`
    row until the business-server delete-sync removes it (two-phase delete).
    Counting that row here would reserve its number, so re-uploading after
    deleting the only episode would jump to ep 2 (with a 1-item list) instead
    of reusing ep 1. Excluding `pending_delete` rows keeps the number aligned
    with the visible episode list; `upsert_pending` then UPDATEs (resurrects)
    the hidden row in place when the new upload lands on its slot, so there is
    no UNIQUE collision. Connection-fresh each call so it reflects committed
    concurrent inserts."""
    with sqlite3.connect(settings.db_path) as raw:
        row = raw.execute(
            "SELECT COALESCE(MAX(ep_number), 0) + 1 FROM episodes "
            "WHERE drama_slug=? AND sync_status != 'pending_delete'",
            (drama_slug,),
        ).fetchone()
    return int(row[0])


@router.post("/admin/dramas/{drama_slug}/episodes")
async def admin_upload_next_episode(
    request: Request,
    drama_slug: str = PathParam(..., pattern=r"^[a-z0-9][a-z0-9-]*$"),
    video: UploadFile = File(...),
) -> RedirectResponse:
    """Upload a new episode with auto-incremented `ep_number`. Concurrent
    uploads colliding on the same number retry up to 3 times; persistent
    collision → 503.
    """
    if db.get_drama(drama_slug) is None:
        await video.close()
        raise HTTPException(
            status_code=404,
            detail=f"drama '{drama_slug}' not found; create it via POST /admin/dramas first",
        )
    if video is None or not video.filename:
        raise HTTPException(status_code=400, detail="video file is required")

    # Read the upload bytes ONCE so each retry can re-stream to a fresh temp file.
    try:
        body = await video.read()
    finally:
        await video.close()
    if not body:
        raise HTTPException(status_code=400, detail="video file is empty")

    last_err: Exception | None = None
    for _ in range(3):
        next_ep = _next_ep_number(drama_slug)
        episode_id = f"{drama_slug}-ep-{next_ep}"

        tmp_path = settings.upload_tmp_dir / f"upload-{uuid.uuid4().hex}.mp4"
        try:
            tmp_path.write_bytes(body)
        except OSError as e:
            raise HTTPException(status_code=500, detail=f"failed to persist upload: {e}")

        try:
            upload_version = _ingest_episode_from_file(
                drama_slug, next_ep, tmp_path, video.filename or "",
            )
        except sqlite3.IntegrityError as e:
            tmp_path.unlink(missing_ok=True)
            last_err = e
            continue  # retry with a freshly-computed next_ep

        db.record_episode_upload(
            episode_id=episode_id,
            version=upload_version,
            source_filename=video.filename or "",
            uploaded_by=request.session.get("username"),
        )
        await enqueue(Job(
            episode_id=episode_id,
            drama_slug=drama_slug,
            ep_number=next_ep,
            tmp_path=tmp_path,
            upload_version=upload_version,
        ))
        log.info(
            "enqueued auto-increment slug=%s ep=%s v=%d",
            drama_slug, episode_id, upload_version,
        )
        return RedirectResponse(url=f"/admin/dramas/{drama_slug}", status_code=302)

    raise HTTPException(
        status_code=503,
        detail=f"concurrent upload collision after 3 attempts; last error: {last_err}",
    )


_EP_PREFIX_RE = re.compile(r"^EP(\d+)", re.IGNORECASE)


@router.post("/admin/dramas/{drama_slug}/episodes/batch")
async def admin_batch_upload_episodes(
    request: Request,
    drama_slug: str = PathParam(..., pattern=r"^[a-z0-9][a-z0-9-]*$"),
    videos: list[UploadFile] = File(...),
) -> JSONResponse:
    """Batch-upload episodes. Each file's `ep_number` is derived from its
    filename `EP<n>` prefix (case-insensitive). Existing episodes are
    overwritten (re-upload semantics); episodes currently encoding are
    skipped. Returns a per-file result list — partial failure is normal.

    NOTE: declared before the `episodes/{ep}` route — FastAPI matches in
    order, and the literal `batch` segment would otherwise be captured by
    `{ep}` and 422 on the `^[0-9]+$` pattern.
    """
    if db.get_drama(drama_slug) is None:
        for v in videos:
            await v.close()
        raise HTTPException(
            status_code=404,
            detail=f"drama '{drama_slug}' not found; create it via POST /admin/dramas first",
        )

    results: list[dict] = []
    seen_eps: dict[int, str] = {}  # ep_number -> filename, dedupe within the batch

    for video in videos:
        filename = video.filename or ""
        m = _EP_PREFIX_RE.match(filename.strip())
        if not m:
            await video.close()
            results.append({
                "filename": filename, "ep_number": None, "ok": False,
                "detail": "文件名未以 EP<数字> 开头",
            })
            continue
        ep_number = int(m.group(1))
        if ep_number < 1:
            await video.close()
            results.append({
                "filename": filename, "ep_number": ep_number, "ok": False,
                "detail": "集号必须 >= 1",
            })
            continue
        if ep_number in seen_eps:
            await video.close()
            results.append({
                "filename": filename, "ep_number": ep_number, "ok": False,
                "detail": f"集号与本批次文件 '{seen_eps[ep_number]}' 重复",
            })
            continue
        seen_eps[ep_number] = filename

        row = db.get_by_slug_ep(drama_slug, ep_number)
        if row is not None and row["status"] == "encoding":
            await video.close()
            results.append({
                "filename": filename, "ep_number": ep_number, "ok": False,
                "detail": "该集正在编码中，跳过",
            })
            continue

        try:
            tmp_path, upload_version = _process_episode_upload(drama_slug, ep_number, video)
        except HTTPException as e:
            await video.close()
            results.append({
                "filename": filename, "ep_number": ep_number, "ok": False,
                "detail": str(e.detail),
            })
            continue
        await video.close()

        episode_id = f"{drama_slug}-ep-{ep_number}"
        db.record_episode_upload(
            episode_id=episode_id,
            version=upload_version,
            source_filename=filename,
            uploaded_by=request.session.get("username"),
        )
        await enqueue(Job(
            episode_id=episode_id,
            drama_slug=drama_slug,
            ep_number=ep_number,
            tmp_path=tmp_path,
            upload_version=upload_version,
        ))
        log.info(
            "enqueued batch slug=%s ep=%s v=%d file=%s",
            drama_slug, episode_id, upload_version, filename,
        )
        results.append({
            "filename": filename, "ep_number": ep_number, "ok": True,
            "detail": "已入队",
        })

    ok_count = sum(1 for r in results if r["ok"])
    return JSONResponse({
        "ok_count": ok_count,
        "error_count": len(results) - ok_count,
        "results": results,
    })


# ---------------------------------------------------------------------------
# nas-source-ingest: encode 片源 straight from the shared NAS mount, no re-upload.
# The pipeline reads the file IN PLACE; the worker keeps it (only UPLOAD_TMP_DIR
# files are deleted post-encode). Literal routes are declared BEFORE
# `episodes/{ep}` so their segments aren't captured by the numeric `{ep}` pattern
# (same convention as the `batch` route).
# ---------------------------------------------------------------------------


def _require_nas() -> None:
    if not nas.is_enabled():
        raise HTTPException(
            status_code=503,
            detail="NAS 源导入未启用或源目录不可访问（检查 SOURCE_NAS_DIR / 挂载）",
        )


@router.get("/admin/nas/browse")
async def admin_nas_browse(path: str = Query("")) -> JSONResponse:
    """List one directory under SOURCE_NAS_DIR for the in-page browser. `path`
    is relative to the NAS root (''=root). 503 if disabled; 400 on bad path."""
    _require_nas()
    try:
        return JSONResponse(nas.list_dir(path))
    except nas.NasPathError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/admin/dramas/{drama_slug}/episodes/nas")
async def admin_nas_next_episode(
    request: Request,
    drama_slug: str = PathParam(..., pattern=r"^[a-z0-9][a-z0-9-]*$"),
    payload: dict = Body(...),
) -> JSONResponse:
    """Ingest a single NAS file as the next auto-incremented episode, read in
    place (no upload). Body `{path}` is relative to SOURCE_NAS_DIR. Mirrors the
    auto-increment + collision-retry of the upload route."""
    _require_nas()
    if db.get_drama(drama_slug) is None:
        raise HTTPException(status_code=404, detail=f"drama '{drama_slug}' not found")
    rel = (payload.get("path") or "").strip() if isinstance(payload, dict) else ""
    try:
        src = nas.resolve(rel, must_be="file")
    except nas.NasPathError as e:
        raise HTTPException(status_code=400, detail=str(e))

    last_err: Exception | None = None
    for _ in range(3):
        next_ep = _next_ep_number(drama_slug)
        episode_id = f"{drama_slug}-ep-{next_ep}"
        try:
            upload_version = _ingest_episode_from_file(drama_slug, next_ep, src, src.name)
        except sqlite3.IntegrityError as e:
            last_err = e
            continue  # retry with a freshly-computed next_ep
        db.record_episode_upload(
            episode_id=episode_id, version=upload_version,
            source_filename=src.name, uploaded_by=request.session.get("username"),
        )
        await enqueue(Job(
            episode_id=episode_id, drama_slug=drama_slug, ep_number=next_ep,
            tmp_path=src, upload_version=upload_version,
        ))
        log.info("enqueued NAS next-ep slug=%s ep=%s v=%d src=%s",
                 drama_slug, episode_id, upload_version, rel)
        return JSONResponse({"ok": True, "ep_number": next_ep, "source_filename": src.name})

    raise HTTPException(
        status_code=503,
        detail=f"concurrent ep-number collision after 3 attempts; last error: {last_err}",
    )


@router.post("/admin/dramas/{drama_slug}/episodes/batch-nas")
async def admin_nas_batch_import(
    request: Request,
    drama_slug: str = PathParam(..., pattern=r"^[a-z0-9][a-z0-9-]*$"),
    payload: dict = Body(...),
) -> JSONResponse:
    """Batch-ingest a multi-selected list of NAS files, each read in place (no
    upload). Body `{paths}` is a list of file paths relative to SOURCE_NAS_DIR
    (the operator multi-selects them in the browser). Each file's `ep_number`
    comes from its `EP<n>` filename prefix. Existing episodes are overwritten
    (re-upload semantics); encoding episodes skipped. Returns a per-file result
    list — partial failure is normal."""
    _require_nas()
    if db.get_drama(drama_slug) is None:
        raise HTTPException(status_code=404, detail=f"drama '{drama_slug}' not found")
    paths = payload.get("paths") if isinstance(payload, dict) else None
    if not isinstance(paths, list) or not paths or not all(isinstance(p, str) for p in paths):
        raise HTTPException(status_code=400, detail="paths 必须是非空的文件路径数组")

    results: list[dict] = []
    seen_eps: dict[int, str] = {}  # ep_number -> filename, dedupe within the selection
    for rel in paths:
        filename = Path(rel).name
        m = _EP_PREFIX_RE.match(filename.strip())
        if not m:
            results.append({"filename": filename, "ep_number": None, "ok": False,
                            "detail": "文件名未以 EP<数字> 开头"})
            continue
        ep_number = int(m.group(1))
        if ep_number < 1:
            results.append({"filename": filename, "ep_number": ep_number, "ok": False,
                            "detail": "集号必须 >= 1"})
            continue
        if ep_number in seen_eps:
            results.append({"filename": filename, "ep_number": ep_number, "ok": False,
                            "detail": f"集号与本批次文件 '{seen_eps[ep_number]}' 重复"})
            continue
        seen_eps[ep_number] = filename

        try:
            src = nas.resolve(rel, must_be="file")
        except nas.NasPathError as e:
            results.append({"filename": filename, "ep_number": ep_number, "ok": False, "detail": str(e)})
            continue

        row = db.get_by_slug_ep(drama_slug, ep_number)
        if row is not None and row["status"] == "encoding":
            results.append({"filename": filename, "ep_number": ep_number, "ok": False,
                            "detail": "该集正在编码中，跳过"})
            continue

        try:
            upload_version = _ingest_episode_from_file(drama_slug, ep_number, src, filename)
        except HTTPException as e:
            results.append({"filename": filename, "ep_number": ep_number, "ok": False, "detail": str(e.detail)})
            continue

        episode_id = f"{drama_slug}-ep-{ep_number}"
        db.record_episode_upload(
            episode_id=episode_id, version=upload_version,
            source_filename=filename, uploaded_by=request.session.get("username"),
        )
        await enqueue(Job(
            episode_id=episode_id, drama_slug=drama_slug, ep_number=ep_number,
            tmp_path=src, upload_version=upload_version,
        ))
        log.info("enqueued NAS batch slug=%s ep=%s v=%d file=%s",
                 drama_slug, episode_id, upload_version, filename)
        results.append({"filename": filename, "ep_number": ep_number, "ok": True, "detail": "已入队"})

    ok_count = sum(1 for r in results if r["ok"])
    return JSONResponse({
        "ok_count": ok_count,
        "error_count": len(results) - ok_count,
        "results": results,
    })


@router.post("/admin/dramas/{drama_slug}/episodes/{ep}")
async def admin_reupload_episode(
    request: Request,
    drama_slug: str = PathParam(..., pattern=r"^[a-z0-9][a-z0-9-]*$"),
    ep: str = PathParam(..., pattern=r"^[0-9]+$"),
    video: UploadFile = File(...),
) -> RedirectResponse:
    """Re-encode an existing episode with a new source file. Requires the
    episode to exist; rejects 409 if currently `status=encoding`.
    """
    ep_number = int(ep)
    if ep_number < 1:
        await video.close()
        raise HTTPException(status_code=422, detail="ep must be >= 1")
    row = db.get_by_slug_ep(drama_slug, ep_number)
    if row is None:
        await video.close()
        raise HTTPException(
            status_code=404,
            detail=f"episode '{drama_slug}/{ep_number}' not found",
        )
    if row["status"] == "encoding":
        await video.close()
        raise HTTPException(
            status_code=409,
            detail="episode is currently encoding; wait for it to finish before re-uploading",
        )
    if video is None or not video.filename:
        raise HTTPException(status_code=400, detail="video file is required")

    tmp_path, upload_version = _process_episode_upload(drama_slug, ep_number, video)
    await video.close()

    episode_id = f"{drama_slug}-ep-{ep_number}"
    db.record_episode_upload(
        episode_id=episode_id,
        version=upload_version,
        source_filename=video.filename or "",
        uploaded_by=request.session.get("username"),
    )
    await enqueue(Job(
        episode_id=episode_id,
        drama_slug=drama_slug,
        ep_number=ep_number,
        tmp_path=tmp_path,
        upload_version=upload_version,
    ))
    log.info(
        "enqueued re-upload slug=%s ep=%s v=%d",
        drama_slug, episode_id, upload_version,
    )
    return RedirectResponse(
        url=f"/admin/dramas/{drama_slug}/episodes/{ep_number}",
        status_code=302,
    )


@router.post("/admin/dramas/{drama_slug}/episodes/{ep}/nas")
async def admin_nas_reupload_episode(
    request: Request,
    drama_slug: str = PathParam(..., pattern=r"^[a-z0-9][a-z0-9-]*$"),
    ep: str = PathParam(..., pattern=r"^[0-9]+$"),
    payload: dict = Body(...),
) -> JSONResponse:
    """Re-encode an existing episode from a NAS file (new version, read in
    place). Body `{path}` is relative to SOURCE_NAS_DIR. 404 if missing; 409 if
    encoding."""
    _require_nas()
    ep_number = int(ep)
    if ep_number < 1:
        raise HTTPException(status_code=422, detail="ep must be >= 1")
    row = db.get_by_slug_ep(drama_slug, ep_number)
    if row is None:
        raise HTTPException(status_code=404, detail=f"episode '{drama_slug}/{ep_number}' not found")
    if row["status"] == "encoding":
        raise HTTPException(status_code=409, detail="该集正在编码中，等编码结束再换源")
    rel = (payload.get("path") or "").strip() if isinstance(payload, dict) else ""
    try:
        src = nas.resolve(rel, must_be="file")
    except nas.NasPathError as e:
        raise HTTPException(status_code=400, detail=str(e))

    upload_version = _ingest_episode_from_file(drama_slug, ep_number, src, src.name)
    episode_id = f"{drama_slug}-ep-{ep_number}"
    db.record_episode_upload(
        episode_id=episode_id, version=upload_version,
        source_filename=src.name, uploaded_by=request.session.get("username"),
    )
    await enqueue(Job(
        episode_id=episode_id, drama_slug=drama_slug, ep_number=ep_number,
        tmp_path=src, upload_version=upload_version,
    ))
    log.info("enqueued NAS re-import slug=%s ep=%s v=%d src=%s",
             drama_slug, episode_id, upload_version, rel)
    return JSONResponse({"ok": True, "ep_number": ep_number, "upload_version": upload_version})


@router.post("/admin/dramas/{drama_slug}/episodes/{ep}/retry")
async def admin_retry_episode(
    drama_slug: str = PathParam(..., pattern=r"^[a-z0-9][a-z0-9-]*$"),
    ep: str = PathParam(..., pattern=r"^[0-9]+$"),
) -> JSONResponse:
    """One-click retry for a `failed` episode. Re-enqueues the previously
    uploaded source (kept on disk by the worker on failure) without requiring
    the operator to re-pick the file. 409 if the episode is not `failed` or
    the retained source has gone missing.
    """
    ep_number = int(ep)
    if ep_number < 1:
        raise HTTPException(status_code=422, detail="ep must be >= 1")
    row = db.get_by_slug_ep(drama_slug, ep_number)
    if row is None:
        raise HTTPException(
            status_code=404,
            detail=f"episode '{drama_slug}/{ep_number}' not found",
        )
    if row["status"] != "failed":
        raise HTTPException(
            status_code=409,
            detail=f"只能重试 failed 状态的集，当前状态: {row['status']}",
        )
    source_path = row["source_path"]
    if not source_path or not Path(source_path).is_file():
        raise HTTPException(
            status_code=409,
            detail="源文件已不存在，请重新上传视频",
        )

    episode_id = row["episode_id"]
    db.set_status(episode_id, "pending")
    # Retry reuses the existing upload_version — same source file, same paths.
    await enqueue(Job(
        episode_id=episode_id,
        drama_slug=drama_slug,
        ep_number=ep_number,
        tmp_path=Path(source_path),
        upload_version=int(row.get("upload_version") or 1),
    ))
    log.info(
        "enqueued retry slug=%s ep=%s v=%d",
        drama_slug, episode_id, int(row.get("upload_version") or 1),
    )
    return JSONResponse({"ok": True})


@router.delete("/admin/episodes/{drama_slug}/{ep}", dependencies=[Depends(require_can_delete)])
async def admin_delete_episode(
    drama_slug: str = PathParam(..., pattern=r"^[a-z0-9][a-z0-9-]*$"),
    ep: str = PathParam(..., pattern=r"^[0-9]+$"),
) -> JSONResponse:
    ep_number = int(ep)
    if ep_number < 1:
        raise HTTPException(status_code=422, detail="ep must be >= 1")

    row = db.get_by_slug_ep(drama_slug, ep_number)
    if row is None:
        raise HTTPException(status_code=404, detail="episode not found")
    if row["status"] == "encoding":
        raise HTTPException(
            status_code=409,
            detail="can't delete while encoding; wait until status is ready/failed",
        )

    # reupload-versioning: collect every version this episode ever produced so
    # we sweep all of them (v1 `ep-{n}/` + v2+ `ep-{n}-v{V}/`). Legacy rows
    # without an episode_uploads entry fall back to the row's upload_version.
    upload_versions = {u["version"] for u in db.list_episode_uploads(row["episode_id"])}
    upload_versions.add(int(row.get("upload_version") or 1))
    ep_dir_names = [db.episode_ep_dir(ep_number, v) for v in sorted(upload_versions)]
    keys_dir_path = settings.out_dir / drama_slug / "keys"
    warnings: list[str] = []

    for ep_dir_name in ep_dir_names:
        ep_dir_path = settings.out_dir / drama_slug / ep_dir_name
        try:
            shutil.rmtree(ep_dir_path)
        except FileNotFoundError:
            pass
        except OSError as e:
            log.warning("failed to remove ep dir %s: %s", ep_dir_path, e)
            warnings.append(str(ep_dir_path))

        for ext in ("key", "iv", "key.b64"):
            key_file = keys_dir_path / f"{ep_dir_name}.{ext}"
            try:
                key_file.unlink(missing_ok=True)
            except OSError as e:
                log.warning("failed to remove key file %s: %s", key_file, e)
                warnings.append(str(key_file))

    # If the row was failed with a retained source (for retry), drop the tmp
    # upload file too so a deleted episode never leaves disk leakage behind.
    source_path = row.get("source_path")
    if source_path:
        try:
            Path(source_path).unlink(missing_ok=True)
        except OSError as e:
            log.warning("failed to remove retained source %s: %s", source_path, e)
            warnings.append(source_path)

    # Drama directory cleanup is no longer triggered here. Drama row outlives
    # its last episode; cleanup of OUT_DIR/{slug}/ happens only when the drama
    # itself is deleted via DELETE /admin/dramas/{slug}.

    if settings.storage_enabled:
        from .. import publish
        for ep_dir_name in ep_dir_names:
            try:
                await asyncio.to_thread(
                    publish.unpublish_episode_from_staging, drama_slug, ep_dir_name,
                )
            except Exception as e:  # noqa: BLE001
                log.warning(
                    "failed to unpublish episode %s/%s from staging OSS: %s",
                    drama_slug, ep_dir_name, e,
                )
                warnings.append(f"oss-staging:{drama_slug}/{ep_dir_name}")

    pending_sync = False
    if row["last_synced_at"] is not None:
        # Two-phase delete: keep the row, mark pending_delete; the sync worker
        # propagates the DELETE to the business server and then physically
        # removes the row.
        db.set_episode_sync_status(drama_slug, ep_number, "pending_delete")
        pending_sync = True
        log.info(
            "episode marked pending_delete slug=%s ep=%s warnings=%d (awaiting sync)",
            drama_slug, row["episode_id"], len(warnings),
        )
    else:
        # Never synced: prod assets are not business-visible yet, so direct
        # uploads can be removed immediately. Synced rows keep prod cleanup for
        # the sync worker after the business DELETE succeeds.
        if settings.storage_enabled:
            from .. import publish
            for ep_dir_name in ep_dir_names:
                try:
                    await asyncio.to_thread(
                        publish.unpublish_episode_from_prod, drama_slug, ep_dir_name,
                    )
                except Exception as e:  # noqa: BLE001
                    log.warning(
                        "failed to unpublish unsynced episode %s/%s from prod OSS: %s",
                        drama_slug, ep_dir_name, e,
                    )
                    warnings.append(f"oss-prod:{drama_slug}/{ep_dir_name}")

        # Never synced: physical delete is safe.
        db.delete_by_slug_ep(drama_slug, ep_number)
        log.info(
            "deleted slug=%s ep=%s warnings=%d",
            drama_slug, row["episode_id"], len(warnings),
        )

    return JSONResponse(
        {"ok": True, "warnings": warnings, "pending_sync": pending_sync},
    )


# ---------------------------------------------------------------------------
# drama-meta-translations: PATCH default_lang, translation upsert/delete,
# poster upload/delete, full per-lang content listing.
# ---------------------------------------------------------------------------

_LANG_PATTERN = r"^[a-z]{2,3}(-[A-Za-z0-9]{2,8})?$"

# MIME type → file extension. Keep these in sync with the spec.
_POSTER_MIME_EXT = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/webp": "webp",
}
_POSTER_VARIANTS = {
    "portrait": {
        "dir": "poster",
        "field": "poster",
        "label": "poster",
    },
    "landscape": {
        "dir": "poster-landscape",
        "field": "poster_landscape",
        "label": "landscape poster",
    },
}


def _poster_variant_dir_name(variant: str) -> str:
    return _POSTER_VARIANTS[variant]["dir"]


def _poster_dir(drama_slug: str, variant: str = "portrait") -> Path:
    return settings.out_dir / drama_slug / _poster_variant_dir_name(variant)


def _poster_filename(lang_code: str, version: int, ext: str) -> str:
    return f"{lang_code}.{ext}" if version <= 1 else f"{lang_code}-v{version}.{ext}"


def _poster_url(drama_slug: str, filename: str, variant: str = "portrait") -> str:
    return f"/videos/{drama_slug}/{_poster_variant_dir_name(variant)}/{filename}"


def _get_drama_poster_url(drama_slug: str, lang_code: str, variant: str) -> str | None:
    if variant == "landscape":
        return db.get_drama_landscape_poster_url(drama_slug, lang_code)
    return db.get_drama_poster_url(drama_slug, lang_code)


def _upsert_drama_poster_url(
    drama_slug: str,
    lang_code: str,
    url: str,
    variant: str,
) -> None:
    if variant == "landscape":
        db.upsert_drama_landscape_poster(drama_slug, lang_code, url)
    else:
        db.upsert_drama_poster(drama_slug, lang_code, url)


def _delete_drama_poster_url(drama_slug: str, lang_code: str, variant: str) -> bool:
    if variant == "landscape":
        return db.delete_drama_landscape_poster(drama_slug, lang_code)
    return db.delete_drama_poster(drama_slug, lang_code)


def _next_poster_version(
    drama_slug: str,
    lang_code: str,
    variant: str = "portrait",
) -> int:
    pattern = re.compile(rf"^{re.escape(lang_code)}(?:-v(\d+))?\.[^.]+$")
    max_seen = 0
    current = _get_drama_poster_url(drama_slug, lang_code, variant)
    if current:
        name = current.rsplit("/", 1)[-1]
        if m := pattern.match(name):
            max_seen = max(max_seen, int(m.group(1) or "1"))
    poster_dir = _poster_dir(drama_slug, variant)
    if poster_dir.is_dir():
        for p in poster_dir.iterdir():
            if not p.is_file():
                continue
            if m := pattern.match(p.name):
                max_seen = max(max_seen, int(m.group(1) or "1"))
    return max_seen + 1 if max_seen else 1


def _remove_existing_poster_files(
    drama_slug: str,
    lang_code: str,
    variant: str = "portrait",
) -> list[str]:
    """Remove any poster variant file for `lang_code` regardless of extension.

    Returns a list of paths that failed to delete (warnings).
    Tolerates missing files.
    """
    warnings: list[str] = []
    poster_dir = _poster_dir(drama_slug, variant)
    if not poster_dir.is_dir():
        return warnings
    pattern = re.compile(rf"^{re.escape(lang_code)}(?:-v\d+)?\.[^.]+$")
    for p in poster_dir.iterdir():
        if not p.is_file() or not pattern.match(p.name):
            continue
        try:
            p.unlink()
        except OSError as e:
            log.warning("failed to remove poster file %s: %s", p, e)
            warnings.append(str(p))
    return warnings


def _remove_all_poster_variant_files(drama_slug: str, lang_code: str) -> list[str]:
    warnings: list[str] = []
    for variant in _POSTER_VARIANTS:
        warnings.extend(_remove_existing_poster_files(drama_slug, lang_code, variant))
    return warnings


@router.patch("/admin/dramas/{drama_slug}")
async def admin_patch_drama(
    drama_slug: str = PathParam(..., pattern=r"^[a-z0-9][a-z0-9-]*$"),
    payload: dict = Body(...),
) -> JSONResponse:
    """Partial update of a drama row. Supported fields: `default_lang`,
    `free_episodes`, `is_ongoing`. At least one must be present; multiple can
    be set in one call.
    """
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="body must be a JSON object")
    allowed = {"default_lang", "free_episodes", "is_ongoing"}
    extra = set(payload.keys()) - allowed
    if extra:
        raise HTTPException(
            status_code=400,
            detail=f"unknown / immutable fields: {sorted(extra)}",
        )
    if not payload:
        raise HTTPException(
            status_code=400,
            detail=f"at least one of {sorted(allowed)} required",
        )

    existing = db.get_drama(drama_slug)
    if existing is None:
        raise HTTPException(status_code=404, detail=f"drama '{drama_slug}' not found")

    row = existing
    changed = False

    if "default_lang" in payload:
        new_default = payload.get("default_lang")
        if not new_default:
            raise HTTPException(status_code=400, detail="default_lang must be non-empty")
        try:
            updated = db.update_drama_default_lang(drama_slug, new_default)
        except db.LanguageNotFoundError as e:
            raise HTTPException(status_code=400, detail=f"default_lang: {e}")
        except db.DramaDefaultLangNotCoveredError as e:
            raise HTTPException(status_code=400, detail=str(e))
        if updated is None:
            # Drama existed at the top of this handler; vanishing here means
            # it was deleted concurrently. Surface as 404.
            raise HTTPException(status_code=404, detail=f"drama '{drama_slug}' not found")
        if updated["default_lang"] != existing["default_lang"]:
            changed = True
        row = updated

    if "free_episodes" in payload:
        try:
            updated = db.update_drama_free_episodes(drama_slug, payload["free_episodes"])
        except db.DramaValidationError as e:
            raise HTTPException(status_code=400, detail=f"{e.field}: {e}")
        if updated is None:
            raise HTTPException(status_code=404, detail=f"drama '{drama_slug}' not found")
        if updated["free_episodes"] != existing["free_episodes"]:
            changed = True
        row = updated

    if "is_ongoing" in payload:
        try:
            updated = db.update_drama_is_ongoing(drama_slug, payload["is_ongoing"])
        except db.DramaValidationError as e:
            raise HTTPException(status_code=400, detail=f"{e.field}: {e}")
        if updated is None:
            raise HTTPException(status_code=404, detail=f"drama '{drama_slug}' not found")
        if updated["is_ongoing"] != existing["is_ongoing"]:
            changed = True
        row = updated

    # Only mark dirty when something actually changed — a no-op write shouldn't
    # add work for the sync queue.
    if changed:
        db.mark_drama_dirty(drama_slug)
    log.info(
        "patched drama slug=%s fields=%s changed=%s",
        drama_slug, sorted(payload.keys()), changed,
    )
    return JSONResponse(row)


@router.get("/admin/dramas/{drama_slug}/translations")
async def admin_list_drama_translations(
    drama_slug: str = PathParam(..., pattern=r"^[a-z0-9][a-z0-9-]*$"),
) -> JSONResponse:
    try:
        out = db.list_drama_translations(drama_slug)
    except db.DramaNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return JSONResponse(out)


@router.put("/admin/dramas/{drama_slug}/translations/{lang_code}")
async def admin_upsert_drama_translation(
    drama_slug: str = PathParam(..., pattern=r"^[a-z0-9][a-z0-9-]*$"),
    lang_code: str = PathParam(..., pattern=_LANG_PATTERN),
    payload: dict = Body(...),
) -> JSONResponse:
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="body must be a JSON object")
    extra = set(payload.keys()) - {"name", "synopsis"}
    if extra:
        raise HTTPException(
            status_code=400,
            detail=f"unknown fields: {sorted(extra)} (allowed: name, synopsis)",
        )
    name = payload.get("name")
    synopsis = payload.get("synopsis")
    if name is not None and not isinstance(name, str):
        raise HTTPException(status_code=400, detail="name must be a string")
    if synopsis is not None and not isinstance(synopsis, str):
        raise HTTPException(status_code=400, detail="synopsis must be a string")
    try:
        result = db.upsert_drama_translation(
            drama_slug, lang_code, name=name, synopsis=synopsis,
        )
    except db.DramaNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except db.DramaValidationError as e:
        raise HTTPException(status_code=400, detail=f"{e.field}: {e}")
    except db.DramaTranslationFreshNameRequiredError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except db.LanguageNotFoundError as e:
        raise HTTPException(status_code=400, detail=f"lang_code: {e}")
    db.mark_drama_dirty(drama_slug)
    log.info("upserted drama translation slug=%s lang=%s fields=%s",
             drama_slug, lang_code,
             [f for f, v in (("name", name), ("synopsis", synopsis)) if v is not None])
    return JSONResponse(result)


@router.delete("/admin/dramas/{drama_slug}/translations/{lang_code}")
async def admin_delete_drama_translation(
    drama_slug: str = PathParam(..., pattern=r"^[a-z0-9][a-z0-9-]*$"),
    lang_code: str = PathParam(..., pattern=_LANG_PATTERN),
) -> JSONResponse:
    try:
        db.delete_drama_translation(drama_slug, lang_code)
    except db.DramaNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except db.DramaDefaultTranslationProtectedError as e:
        raise HTTPException(status_code=409, detail=str(e))
    # Translation rows are gone; now remove both poster variants on disk.
    warnings = _remove_all_poster_variant_files(drama_slug, lang_code)
    if settings.storage_enabled:
        from .. import publish
        for variant, meta in _POSTER_VARIANTS.items():
            try:
                await asyncio.to_thread(
                    publish.unpublish_poster_from_staging,
                    drama_slug, lang_code, meta["dir"],
                )
            except Exception as e:  # noqa: BLE001 — best-effort cleanup
                log.warning(
                    "OSS staging cleanup failed for %s %s/%s: %s",
                    meta["label"], drama_slug, lang_code, e,
                )
    db.mark_drama_dirty(drama_slug)
    log.info("deleted drama translation slug=%s lang=%s warnings=%d",
             drama_slug, lang_code, len(warnings))
    return JSONResponse({"ok": True, "warnings": warnings})


@router.post("/admin/dramas/{drama_slug}/poster")
async def admin_upload_drama_poster(
    drama_slug: str = PathParam(..., pattern=r"^[a-z0-9][a-z0-9-]*$"),
    lang: str = Query(..., pattern=_LANG_PATTERN),
    variant: str = Query("portrait", pattern=r"^(portrait|landscape)$"),
    file: UploadFile = File(...),
) -> JSONResponse:
    # Drama must exist
    if db.get_drama(drama_slug) is None:
        await file.close()
        raise HTTPException(status_code=404, detail=f"drama '{drama_slug}' not found")
    lang_row = db.get_language(lang)
    if lang_row is None:
        await file.close()
        raise HTTPException(status_code=400, detail=f"lang '{lang}' is not a registered language")
    # Drama must already have a name translation in this lang
    if db.get_drama_name_translation(drama_slug, lang) is None:
        await file.close()
        raise HTTPException(
            status_code=400,
            detail=f"drama '{drama_slug}' has no name translation in '{lang}'; "
                   f"upsert it first via PUT /admin/dramas/{drama_slug}/translations/{lang}",
        )
    # Validate MIME
    content_type = file.content_type or ""
    if content_type not in _POSTER_MIME_EXT:
        await file.close()
        raise HTTPException(
            status_code=400,
            detail=f"unsupported content type {content_type!r}; "
                   f"accepted: {sorted(_POSTER_MIME_EXT.keys())}",
        )
    new_ext = _POSTER_MIME_EXT[content_type]

    # Versioned write: keep prior poster files around so already-synced prod
    # keys remain valid until the business server receives the new key.
    poster_dir = _poster_dir(drama_slug, variant)
    poster_dir.mkdir(parents=True, exist_ok=True)
    poster_version = _next_poster_version(drama_slug, lang, variant)
    poster_filename = _poster_filename(lang, poster_version, new_ext)
    target_path = poster_dir / poster_filename
    try:
        with target_path.open("wb") as out_f:
            shutil.copyfileobj(file.file, out_f, length=1024 * 1024)
    except OSError as e:
        await file.close()
        # best-effort cleanup
        target_path.unlink(missing_ok=True)
        raise HTTPException(status_code=500, detail=f"failed to write poster file: {e}")
    finally:
        await file.close()

    # Mirror to OSS staging if enabled. Versioned filenames avoid overwriting
    # already-synced prod keys; stale staging objects are kept for compatibility.
    if settings.storage_enabled:
        from .. import publish
        try:
            await asyncio.to_thread(
                publish.upload_poster_to_staging,
                drama_slug, lang, target_path, poster_filename,
                _poster_variant_dir_name(variant),
            )
        except publish.PublishError as e:
            log.error(
                "OSS staging upload failed for %s %s/%s: %s",
                _POSTER_VARIANTS[variant]["label"], drama_slug, lang, e,
            )
            target_path.unlink(missing_ok=True)
            raise HTTPException(
                status_code=500,
                detail=f"failed to mirror poster to OSS staging: {e}",
            )
        except Exception as e:  # noqa: BLE001
            log.exception(
                "OSS unexpected error for %s %s/%s",
                _POSTER_VARIANTS[variant]["label"], drama_slug, lang,
            )
            target_path.unlink(missing_ok=True)
            raise HTTPException(
                status_code=500,
                detail=f"unexpected OSS error mirroring poster: {e}",
            )

    url = _poster_url(drama_slug, poster_filename, variant)
    _upsert_drama_poster_url(drama_slug, lang, url, variant)
    db.mark_drama_dirty(drama_slug)
    log.info(
        "uploaded drama %s slug=%s lang=%s ext=%s",
        _POSTER_VARIANTS[variant]["label"], drama_slug, lang, new_ext,
    )
    return JSONResponse({
        "slug": drama_slug,
        "lang_code": lang,
        "variant": variant,
        "poster_url": url,
    })


@router.delete("/admin/dramas/{drama_slug}/poster")
async def admin_delete_drama_poster(
    drama_slug: str = PathParam(..., pattern=r"^[a-z0-9][a-z0-9-]*$"),
    lang: str = Query(..., pattern=_LANG_PATTERN),
    variant: str = Query("portrait", pattern=r"^(portrait|landscape)$"),
) -> Response:
    if db.get_drama(drama_slug) is None:
        raise HTTPException(status_code=404, detail=f"drama '{drama_slug}' not found")
    if _get_drama_poster_url(drama_slug, lang, variant) is None:
        raise HTTPException(
            status_code=404,
            detail=(
                f"drama '{drama_slug}' has no "
                f"{_POSTER_VARIANTS[variant]['label']} in '{lang}'"
            ),
        )
    _delete_drama_poster_url(drama_slug, lang, variant)
    _remove_existing_poster_files(drama_slug, lang, variant)
    if settings.storage_enabled:
        from .. import publish
        try:
            await asyncio.to_thread(
                publish.unpublish_poster_from_staging,
                drama_slug, lang, _poster_variant_dir_name(variant),
            )
        except Exception as e:  # noqa: BLE001 — best-effort, don't fail the API
            log.warning(
                "OSS staging cleanup failed for %s %s/%s: %s",
                _POSTER_VARIANTS[variant]["label"], drama_slug, lang, e,
            )
    db.mark_drama_dirty(drama_slug)
    log.info(
        "deleted drama %s slug=%s lang=%s",
        _POSTER_VARIANTS[variant]["label"], drama_slug, lang,
    )
    return Response(status_code=204)


# ---------------------------------------------------------------------------
# episode-subtitles: WebVTT-only upload / list / delete per (episode, lang).
# Files live at OUT_DIR/{slug}/{ep_dir}/subtitles/{lang}.vtt and are served
# by the existing /videos/ static mount (no extra router-level handling).
# ---------------------------------------------------------------------------

_VTT_ALLOWED_MIME = {"text/vtt", "text/plain"}
_VTT_MAGIC = b"WEBVTT"
_UTF8_BOM = b"\xef\xbb\xbf"


def _local_path_from_video_url(url: str | None) -> Path | None:
    if not url or not url.startswith("/videos/"):
        return None
    rel = url.removeprefix("/videos/")
    return settings.out_dir / rel


def _ep_dir_from_video_url(url: str | None, drama_slug: str) -> str | None:
    if not url or not url.startswith("/videos/"):
        return None
    parts = url.removeprefix("/videos/").split("/")
    if len(parts) < 2 or parts[0] != drama_slug:
        return None
    return parts[1]


def _subtitle_path(
    drama_slug: str,
    ep_number: int,
    lang_code: str,
    upload_version: int = 1,
) -> Path:
    ep_dir = db.episode_ep_dir(ep_number, upload_version)
    return settings.out_dir / drama_slug / ep_dir / "subtitles" / f"{lang_code}.vtt"


def _subtitle_url(
    drama_slug: str,
    ep_number: int,
    lang_code: str,
    upload_version: int = 1,
) -> str:
    ep_dir = db.episode_ep_dir(ep_number, upload_version)
    return f"/videos/{drama_slug}/{ep_dir}/subtitles/{lang_code}.vtt"


@router.post("/admin/episodes/{drama_slug}/{ep}/subtitles")
async def admin_upload_subtitle(
    drama_slug: str = PathParam(..., pattern=r"^[a-z0-9][a-z0-9-]*$"),
    ep: str = PathParam(..., pattern=r"^[0-9]+$"),
    lang: str = Query(..., pattern=_LANG_PATTERN),
    file: UploadFile = File(...),
) -> JSONResponse:
    ep_number = int(ep)
    if ep_number < 1:
        await file.close()
        raise HTTPException(status_code=422, detail="ep must be >= 1")

    # Episode exists (any status — subtitle can be uploaded before pipeline reaches ready)
    ep_row = db.get_by_slug_ep(drama_slug, ep_number)
    if ep_row is None:
        await file.close()
        raise HTTPException(status_code=404, detail=f"episode '{drama_slug}/{ep_number}' not found")

    lang_row = db.get_language(lang)
    if lang_row is None:
        await file.close()
        raise HTTPException(status_code=400, detail=f"lang '{lang}' is not a registered language")

    # MIME gate
    content_type = (file.content_type or "").lower()
    if content_type not in _VTT_ALLOWED_MIME:
        await file.close()
        raise HTTPException(
            status_code=400,
            detail=f"unsupported content type {content_type!r}; accepted: {sorted(_VTT_ALLOWED_MIME)}",
        )

    # Read body, strip BOM if present, verify WEBVTT magic
    try:
        body = await file.read()
    finally:
        await file.close()

    if body.startswith(_UTF8_BOM):
        body = body[len(_UTF8_BOM):]
    if not body.startswith(_VTT_MAGIC):
        raise HTTPException(
            status_code=400,
            detail="file does not start with the WEBVTT magic bytes; expected a WebVTT (.vtt) file",
        )

    upload_version = int(ep_row.get("upload_version") or 1)
    target_path = _subtitle_path(drama_slug, ep_number, lang, upload_version)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        target_path.write_bytes(body)
    except OSError as e:
        raise HTTPException(status_code=500, detail=f"failed to write subtitle file: {e}")

    # Mirror to OSS staging. Failure unwinds the local write so DB doesn't get
    # a row pointing at half-published content.
    if settings.storage_enabled:
        from .. import publish
        ep_dir = db.episode_ep_dir(ep_number, upload_version)
        try:
            await asyncio.to_thread(
                publish.upload_subtitle_to_staging,
                drama_slug, ep_dir, lang, target_path,
            )
        except publish.PublishError as e:
            log.error(
                "OSS staging upload failed for subtitle %s/%s/%s: %s",
                drama_slug, ep_dir, lang, e,
            )
            target_path.unlink(missing_ok=True)
            raise HTTPException(
                status_code=500,
                detail=f"failed to mirror subtitle to OSS staging: {e}",
            )
        except Exception as e:  # noqa: BLE001
            log.exception(
                "OSS unexpected error for subtitle %s/%s/%s",
                drama_slug, ep_dir, lang,
            )
            target_path.unlink(missing_ok=True)
            raise HTTPException(
                status_code=500,
                detail=f"unexpected OSS error mirroring subtitle: {e}",
            )

    episode_id = ep_row["episode_id"]
    file_url = _subtitle_url(drama_slug, ep_number, lang, upload_version)
    upserted = db.upsert_subtitle(episode_id, lang, file_url)
    db.mark_episode_dirty(drama_slug, ep_number)
    log.info("uploaded subtitle slug=%s ep=%s lang=%s bytes=%d",
             drama_slug, ep_number, lang, len(body))

    return JSONResponse({
        "lang_code": lang,
        "label": lang_row["display_label"],
        "url": file_url,
        "uploaded_at": upserted["uploaded_at"],
    })


@router.get("/admin/episodes/{drama_slug}/{ep}/subtitles")
async def admin_list_subtitles(
    drama_slug: str = PathParam(..., pattern=r"^[a-z0-9][a-z0-9-]*$"),
    ep: str = PathParam(..., pattern=r"^[0-9]+$"),
) -> JSONResponse:
    ep_number = int(ep)
    if ep_number < 1:
        raise HTTPException(status_code=422, detail="ep must be >= 1")
    ep_row = db.get_by_slug_ep(drama_slug, ep_number)
    if ep_row is None:
        raise HTTPException(status_code=404, detail=f"episode '{drama_slug}/{ep_number}' not found")
    rows = db.list_subtitles_for_slug_ep(drama_slug, ep_number)
    return JSONResponse([
        {
            "lang_code": r["lang_code"],
            "label": r["label"],
            "url": r["file_url"],
            "uploaded_at": r["uploaded_at"],
        }
        for r in rows
    ])


@router.delete("/admin/episodes/{drama_slug}/{ep}/subtitles")
async def admin_delete_subtitle(
    drama_slug: str = PathParam(..., pattern=r"^[a-z0-9][a-z0-9-]*$"),
    ep: str = PathParam(..., pattern=r"^[0-9]+$"),
    lang: str = Query(..., pattern=_LANG_PATTERN),
) -> JSONResponse:
    ep_number = int(ep)
    if ep_number < 1:
        raise HTTPException(status_code=422, detail="ep must be >= 1")
    ep_row = db.get_by_slug_ep(drama_slug, ep_number)
    if ep_row is None:
        raise HTTPException(status_code=404, detail=f"episode '{drama_slug}/{ep_number}' not found")

    deleted, file_url = db.delete_subtitle(ep_row["episode_id"], lang)
    if not deleted:
        raise HTTPException(
            status_code=404,
            detail=f"episode '{drama_slug}/{ep_number}' has no subtitle in '{lang}'",
        )

    warnings: list[str] = []
    target_path = _local_path_from_video_url(file_url) or _subtitle_path(
        drama_slug, ep_number, lang, int(ep_row.get("upload_version") or 1),
    )
    try:
        target_path.unlink(missing_ok=True)
    except OSError as e:
        log.warning("failed to remove subtitle file %s: %s", target_path, e)
        warnings.append(str(target_path))

    if settings.storage_enabled:
        from .. import publish
        ep_dir = _ep_dir_from_video_url(file_url, drama_slug) or db.episode_ep_dir(
            ep_number, int(ep_row.get("upload_version") or 1),
        )
        try:
            await asyncio.to_thread(
                publish.unpublish_subtitle_from_staging, drama_slug, ep_dir, lang,
            )
        except Exception as e:  # noqa: BLE001 — best-effort
            log.warning(
                "OSS staging cleanup failed for subtitle %s/%s/%s: %s",
                drama_slug, ep_dir, lang, e,
            )
            warnings.append(f"oss-staging:{drama_slug}/{ep_dir}/subtitles/{lang}.vtt")

    db.mark_episode_dirty(drama_slug, ep_number)
    log.info("deleted subtitle slug=%s ep=%s lang=%s warnings=%d",
             drama_slug, ep_number, lang, len(warnings))
    return JSONResponse({"ok": True, "warnings": warnings})


# Batch subtitle filename: `EP<n>` (EP case-insensitive), optionally followed by
# a `-`/`_`/space-separated description for human readability (ignored). The
# language is no longer encoded in the filename — every batch-uploaded subtitle
# targets the drama's default language (the normal authoring flow).
_SUBTITLE_BATCH_RE = re.compile(r"^EP(\d+)(?:[-_ ].*)?$", re.IGNORECASE)


def _subtitle_to_vtt_bytes(filename: str, body: bytes) -> bytes:
    """Normalize an uploaded .vtt or .srt subtitle to WebVTT bytes. SRT is
    converted in place (comma→period in timecodes + WEBVTT header) since
    everything downstream — local path, OSS, DB — assumes `.vtt`. Raises
    ValueError with a human-readable message on bad extension / content."""
    ext = Path(filename).suffix.lower()
    if body.startswith(_UTF8_BOM):
        body = body[len(_UTF8_BOM):]
    if ext == ".vtt":
        if not body.startswith(_VTT_MAGIC):
            raise ValueError("扩展名是 .vtt 但内容不以 WEBVTT 开头")
        return body
    if ext == ".srt":
        text = body.decode("utf-8", errors="replace")
        if "-->" not in text:
            raise ValueError("扩展名是 .srt 但内容不含时间轴 '-->'")
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        text = re.sub(r"(\d{2}:\d{2}:\d{2}),(\d{3})", r"\1.\2", text)
        return ("WEBVTT\n\n" + text.lstrip()).encode("utf-8")
    raise ValueError(f"不支持的字幕扩展名 {ext!r}；仅支持 .vtt / .srt")


@router.post("/admin/dramas/{drama_slug}/subtitles/batch")
async def admin_batch_upload_subtitles(
    drama_slug: str = PathParam(..., pattern=r"^[a-z0-9][a-z0-9-]*$"),
    files: list[UploadFile] = File(...),
) -> JSONResponse:
    """Batch-upload subtitles. Each filename must be `EP<n>.vtt|srt` (EP prefix
    case-insensitive; an optional `-`/`_`/space-separated description after the
    episode number is allowed but ignored). Every file targets the drama's
    default language — the normal authoring flow only uploads default-language
    subtitles, and AI translation fans the rest out from there. SRT files are
    converted to WebVTT. Existing (episode, default-lang) subtitles are
    overwritten. Returns a per-file result list — partial failure is normal.
    """
    drama = db.get_drama(drama_slug)
    if drama is None:
        for f in files:
            await f.close()
        raise HTTPException(status_code=404, detail=f"drama '{drama_slug}' not found")

    lang = drama["default_lang"]
    results: list[dict] = []
    seen: dict[int, str] = {}  # ep -> filename, dedupe within the batch

    for file in files:
        filename = file.filename or ""
        m = _SUBTITLE_BATCH_RE.match(Path(filename).stem.strip())
        if not m:
            await file.close()
            results.append({
                "filename": filename, "ep_number": None, "lang_code": None,
                "ok": False, "detail": "文件名须形如 EP<集号>.vtt/srt",
            })
            continue
        ep_number = int(m.group(1))
        if ep_number < 1:
            await file.close()
            results.append({
                "filename": filename, "ep_number": ep_number, "lang_code": None,
                "ok": False, "detail": "集号必须 >= 1",
            })
            continue
        key = ep_number
        if key in seen:
            await file.close()
            results.append({
                "filename": filename, "ep_number": ep_number, "lang_code": lang,
                "ok": False, "detail": f"与本批次文件 '{seen[key]}' 的集号重复",
            })
            continue
        seen[key] = filename

        ep_row = db.get_by_slug_ep(drama_slug, ep_number)
        if ep_row is None:
            await file.close()
            results.append({
                "filename": filename, "ep_number": ep_number, "lang_code": lang,
                "ok": False, "detail": f"该剧下不存在第 {ep_number} 集",
            })
            continue

        try:
            body = await file.read()
        finally:
            await file.close()
        try:
            vtt_bytes = _subtitle_to_vtt_bytes(filename, body)
        except ValueError as e:
            results.append({
                "filename": filename, "ep_number": ep_number, "lang_code": lang,
                "ok": False, "detail": str(e),
            })
            continue

        upload_version = int(ep_row.get("upload_version") or 1)
        target_path = _subtitle_path(drama_slug, ep_number, lang, upload_version)
        target_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            target_path.write_bytes(vtt_bytes)
        except OSError as e:
            results.append({
                "filename": filename, "ep_number": ep_number, "lang_code": lang,
                "ok": False, "detail": f"写入字幕文件失败: {e}",
            })
            continue

        if settings.storage_enabled:
            from .. import publish
            ep_dir = db.episode_ep_dir(ep_number, upload_version)
            try:
                await asyncio.to_thread(
                    publish.upload_subtitle_to_staging,
                    drama_slug, ep_dir, lang, target_path,
                )
            except Exception as e:  # noqa: BLE001 — PublishError or unexpected
                log.exception(
                    "OSS staging upload failed for subtitle %s/%s/%s",
                    drama_slug, ep_dir, lang,
                )
                target_path.unlink(missing_ok=True)
                results.append({
                    "filename": filename, "ep_number": ep_number, "lang_code": lang,
                    "ok": False, "detail": f"OSS staging 上传失败: {e}",
                })
                continue

        file_url = _subtitle_url(drama_slug, ep_number, lang, upload_version)
        db.upsert_subtitle(ep_row["episode_id"], lang, file_url)
        db.mark_episode_dirty(drama_slug, ep_number)
        log.info("batch subtitle slug=%s ep=%s lang=%s bytes=%d file=%s",
                 drama_slug, ep_number, lang, len(vtt_bytes), filename)
        results.append({
            "filename": filename, "ep_number": ep_number, "lang_code": lang,
            "ok": True, "detail": "已上传",
        })

    ok_count = sum(1 for r in results if r["ok"])
    return JSONResponse({
        "ok_count": ok_count,
        "error_count": len(results) - ok_count,
        "results": results,
    })
