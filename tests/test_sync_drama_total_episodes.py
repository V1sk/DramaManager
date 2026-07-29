import os
import sys
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))


def _setup_env(tmp_path: Path) -> None:
    os.environ["OUT_DIR"] = str(tmp_path / "out")
    os.environ["DB_PATH"] = str(tmp_path / "hls.db")
    os.environ["UPLOAD_TMP_DIR"] = str(tmp_path / "tmp")
    os.environ["STORAGE_PROVIDER"] = "none"
    os.environ["SESSION_SECRET_KEY"] = "test-secret-key"
    os.environ["ADMIN_INITIAL_PASSWORD"] = "test-admin-pw"


def _reset_app_modules() -> None:
    for module_name in [name for name in sys.modules if name.startswith("app")]:
        del sys.modules[module_name]


def _seed_drama(db, slug: str = "ly") -> None:
    db.init_db()
    db.create_language("zh-rCN", "简体中文")
    db.create_drama(slug, "测试剧", "zh-rCN")


def _upsert_episode(db, ep_number: int, *, slug: str = "ly") -> None:
    db.upsert_pending(
        drama_slug=slug,
        ep_number=ep_number,
        episode_id=f"{slug}-ep-{ep_number}",
        duration_ms=60_000,
        cover_url=f"/videos/{slug}/ep-{ep_number}/cover.jpg",
        source_filename=f"{slug}-ep-{ep_number}.mp4",
    )


def test_drama_payload_carries_effective_total_episode_count(tmp_path):
    _setup_env(tmp_path)
    _reset_app_modules()
    from app import db
    from app.sync import build_drama_payload

    _seed_drama(db)
    assert db.count_effective_episodes("ly") == 0
    assert build_drama_payload("ly")["total_episodes"] == 0

    for ep_number in (1, 2, 3):
        _upsert_episode(db, ep_number)
    db.set_status("ly-ep-2", "ready")
    db.set_status("ly-ep-3", "failed", error_message="encode failed")

    assert db.count_effective_episodes("ly") == 3
    assert build_drama_payload("ly")["total_episodes"] == 3

    db.set_episode_sync_status("ly", 2, "pending_delete")
    assert db.count_effective_episodes("ly") == 2
    assert build_drama_payload("ly")["total_episodes"] == 2


def test_count_changes_dirty_drama_without_reupload_or_cleanup_false_positives(
    tmp_path,
):
    _setup_env(tmp_path)
    _reset_app_modules()
    from app import db

    _seed_drama(db)
    db.set_drama_sync_status("ly", "clean")

    _upsert_episode(db, 1)
    assert db.count_effective_episodes("ly") == 1
    assert db.get_drama_with_sync("ly")["sync_status"] == "dirty"

    db.set_drama_sync_status("ly", "clean")
    _upsert_episode(db, 1)
    assert db.count_effective_episodes("ly") == 1
    assert db.get_drama_with_sync("ly")["sync_status"] == "clean"

    db.set_episode_sync_status("ly", 1, "pending_delete")
    assert db.count_effective_episodes("ly") == 0
    assert db.get_drama_with_sync("ly")["sync_status"] == "dirty"

    db.set_drama_sync_status("ly", "clean")
    _upsert_episode(db, 1)
    assert db.count_effective_episodes("ly") == 1
    assert db.get_drama_with_sync("ly")["sync_status"] == "dirty"

    db.set_episode_sync_status("ly", 1, "pending_delete")
    db.set_drama_sync_status("ly", "clean")
    db.set_episode_sync_status("ly", 1, "syncing")
    assert db.get_drama_with_sync("ly")["sync_status"] == "clean"
    assert db.physical_delete_episode("ly", 1) is True
    assert db.get_drama_with_sync("ly")["sync_status"] == "clean"

    _upsert_episode(db, 2)
    db.set_drama_sync_status("ly", "clean")
    assert db.delete_by_slug_ep("ly", 2) is True
    assert db.count_effective_episodes("ly") == 0
    assert db.get_drama_with_sync("ly")["sync_status"] == "dirty"
