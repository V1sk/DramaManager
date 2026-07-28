import asyncio
import json
import os
import sqlite3
import sys
from pathlib import Path

import pytest
from fastapi import HTTPException


REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))


def _setup_env(tmp_path: Path, *, sync_enabled: bool = True) -> None:
    os.environ["OUT_DIR"] = str(tmp_path / "out")
    os.environ["DB_PATH"] = str(tmp_path / "hls.db")
    os.environ["UPLOAD_TMP_DIR"] = str(tmp_path / "tmp")
    os.environ["STORAGE_PROVIDER"] = "none"
    os.environ["SESSION_SECRET_KEY"] = "test-secret-key"
    os.environ["ADMIN_INITIAL_PASSWORD"] = "test-admin-pw"
    os.environ["BUSINESS_SYNC_BASE_URL"] = (
        "https://business.invalid" if sync_enabled else ""
    )
    os.environ["BUSINESS_SYNC_API_KEY"] = "test-sync-key" if sync_enabled else ""


def _reset_app_modules() -> None:
    for module_name in [name for name in sys.modules if name.startswith("app")]:
        del sys.modules[module_name]


def _seed_drama(db, slug: str) -> None:
    db.init_db()
    if db.get_language("zh-rCN") is None:
        db.create_language("zh-rCN", "简体中文")
    if db.get_drama(slug) is None:
        db.create_drama(slug, f"剧-{slug}", "zh-rCN")


def _seed_episode(db, slug: str, ep_number: int, *, status: str = "ready") -> None:
    _seed_drama(db, slug)
    episode_id = f"{slug}-ep-{ep_number}"
    db.upsert_pending(
        drama_slug=slug,
        ep_number=ep_number,
        episode_id=episode_id,
        duration_ms=60_000,
        cover_url=f"/videos/{slug}/ep-{ep_number}/cover.jpg",
        source_filename=f"{episode_id}.mp4",
    )
    if status == "ready":
        db.set_status(
            episode_id,
            "ready",
            play_url=f"/videos/{slug}/ep-{ep_number}/720p/media-720p.m3u8",
        )
    else:
        db.set_status(episode_id, status, error_message="test failure")


def _request_scope() -> dict:
    from fastapi import FastAPI

    return {
        "type": "http",
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/admin/featured-categories",
        "raw_path": b"/admin/featured-categories",
        "query_string": b"",
        "headers": [],
        "client": ("test", 123),
        "server": ("testserver", 80),
        "app": FastAPI(),
    }


def test_featured_episode_storage_is_ordered_atomic_ready_only_and_cascading(tmp_path):
    _setup_env(tmp_path)
    _reset_app_modules()
    from app import db
    from app.config import settings

    _seed_episode(db, "a", 1)
    _seed_episode(db, "a", 2)
    _seed_episode(db, "b", 1)
    _seed_episode(db, "b", 2, status="failed")

    with sqlite3.connect(settings.db_path) as conn:
        columns = {
            row[1] for row in conn.execute("PRAGMA table_info(featured_episodes)")
        }
        foreign_keys = conn.execute(
            "PRAGMA foreign_key_list(featured_episodes)"
        ).fetchall()
    assert columns == {"drama_slug", "ep_number", "sort_order", "updated_at"}
    assert len(foreign_keys) == 2
    assert {row[6] for row in foreign_keys} == {"CASCADE"}

    stored = db.replace_featured_episodes([
        {"drama_slug": "b", "ep_number": 1},
        {"drama_slug": "a", "ep_number": 2},
        {"drama_slug": "b", "ep_number": 1},
    ])
    assert stored == [
        {"drama_slug": "b", "ep_number": 1},
        {"drama_slug": "a", "ep_number": 2},
    ]
    assert db.list_featured_episode_refs() == stored
    assert db.get_featured_category_sync_state()["is_dirty"] is True

    db.mark_featured_categories_synced()
    db.replace_featured_episodes(stored)
    assert db.get_featured_category_sync_state()["is_dirty"] is False

    with pytest.raises(db.EpisodeNotFoundError):
        db.replace_featured_episodes([
            {"drama_slug": "a", "ep_number": 1},
            {"drama_slug": "missing", "ep_number": 9},
        ])
    assert db.list_featured_episode_refs() == stored
    assert db.get_featured_category_sync_state()["is_dirty"] is False

    with pytest.raises(db.DramaValidationError):
        db.replace_featured_episodes([
            {"drama_slug": "b", "ep_number": 2},
        ])
    assert db.list_featured_episode_refs() == stored

    picker = db.list_featured_episode_picker_dramas()
    picker_refs = {
        (drama["slug"], episode["ep_number"])
        for drama in picker
        for episode in drama["episodes"]
    }
    assert picker_refs == {("a", 1), ("a", 2), ("b", 1)}
    assert [(row["drama_slug"], row["ep_number"]) for row in db.list_featured_episode_overview()] == [
        ("b", 1),
        ("a", 2),
    ]

    db.set_episode_sync_status("b", 1, "pending_delete")
    assert db.list_featured_episode_refs() == [
        {"drama_slug": "a", "ep_number": 2},
    ]
    assert db.get_featured_category_sync_state()["is_dirty"] is True

    db.mark_featured_categories_synced()
    assert db.delete_by_slug_ep("a", 2) is True
    assert db.list_featured_episode_refs() == []
    assert db.get_featured_category_sync_state()["is_dirty"] is True


def test_featured_episode_admin_api_and_json_context(tmp_path):
    _setup_env(tmp_path)
    _reset_app_modules()
    from app import db
    from app.routers import admin

    _seed_episode(db, "a", 1)
    _seed_episode(db, "b", 2)

    response = asyncio.run(admin.admin_replace_featured_episodes({
        "episodes": [
            {"drama_slug": "b", "ep_number": 2},
            {"drama_slug": "a", "ep_number": 1},
        ],
    }))
    body = json.loads(response.body)
    assert response.status_code == 200
    assert body["episodes"] == [
        {"drama_slug": "b", "ep_number": 2},
        {"drama_slug": "a", "ep_number": 1},
    ]
    assert [row["episode_id"] for row in body["featured_episodes"]] == [
        "b-ep-2", "a-ep-1",
    ]

    json_response = asyncio.run(admin.admin_featured_categories_json())
    context = json.loads(json_response.body)
    assert [row["episode_id"] for row in context["featured_episodes"]] == [
        "b-ep-2", "a-ep-1",
    ]
    assert [drama["slug"] for drama in context["episode_picker_dramas"]] == [
        "a", "b",
    ]

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(admin.admin_replace_featured_episodes({
            "episodes": [{"drama_slug": "missing", "ep_number": 1}],
        }))
    assert exc_info.value.status_code == 404
    assert db.list_featured_episode_refs() == body["episodes"]


def test_featured_episode_operations_page_has_module_picker_and_sort_hooks(tmp_path):
    _setup_env(tmp_path)
    _reset_app_modules()
    from starlette.requests import Request

    from app import db
    from app.routers import admin

    _seed_episode(db, "a", 1)
    _seed_episode(db, "b", 2)
    db.replace_featured_episodes([
        {"drama_slug": "a", "ep_number": 1},
        {"drama_slug": "b", "ep_number": 2},
    ])

    html = asyncio.run(
        admin.admin_featured_categories_page(Request(_request_scope()))
    ).body.decode()

    assert "推荐、最新、最热、独家，以及跨剧挑选的高光精选集" in html
    assert "data-featured-episode-section" in html
    assert 'data-sort-list="featured-episodes"' in html
    assert "剧-a · 第 1 集" in html
    assert "剧-b · 第 2 集" in html
    assert html.count('data-category="featured-episodes"') == 2
    assert 'data-action="remove-featured-episode"' in html
    assert 'data-action="manage-featured-episodes"' in html
    assert "data-featured-episode-picker" in html
    assert "EPISODE_PICKER_DRAMAS" in html
    assert "data-episode-drama" in html
    assert "picker-episode" in html
    assert "function openEpisodePicker()" in html
    assert "function persistFeaturedEpisodes(" in html
    assert "FEATURED_EPISODE_STATE.filter" in html
    assert "EPISODE_PICKER_DRAMAS.flatMap" in html
    assert "category === 'featured-episodes'" in html
    assert "restoreSortOrder(sortList, previousOrder)" in html
    assert "['ArrowUp', 'ArrowDown']" in html


def test_featured_episode_snapshot_and_sync_success_or_failure(tmp_path, monkeypatch):
    _setup_env(tmp_path)
    _reset_app_modules()
    from app import db, sync_client
    from app.sync import build_featured_categories_payload
    from app.routers import sync as sync_router

    _seed_episode(db, "a", 1)
    db.replace_featured_category_members("recommend", ["a"])
    db.replace_featured_episodes([
        {"drama_slug": "a", "ep_number": 1},
    ])
    expected = {
        "categories": {
            "recommend": ["a"],
            "new": [],
            "hot": [],
            "exclusive": [],
        },
        "featured_episodes": [
            {"drama_slug": "a", "ep_number": 1},
        ],
    }
    assert build_featured_categories_payload() == expected

    async def rejected_call_business(method, path, *, json=None):
        raise sync_client.SyncError(409, "episode not synced")

    monkeypatch.setattr(sync_client, "call_business", rejected_call_business)
    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(sync_router.sync_featured_categories())
    assert exc_info.value.status_code == 502
    assert db.get_featured_category_sync_state()["is_dirty"] is True
    assert db.list_featured_episode_refs() == expected["featured_episodes"]

    captured = {}

    async def accepted_call_business(method, path, *, json=None):
        captured.update(method=method, path=path, json=json)
        return {"ok": True}

    monkeypatch.setattr(sync_client, "call_business", accepted_call_business)
    response = asyncio.run(sync_router.sync_featured_categories())
    body = json.loads(response.body)
    assert captured == {
        "method": "PUT",
        "path": "/sync/featured-categories",
        "json": expected,
    }
    assert body["featured_episodes"] == expected["featured_episodes"]
    assert body["sync_state"]["is_dirty"] is False
