"""v2.47.1 Phase 3 回归测试：STRM 伴随元数据（字幕/NFO/海报）限速去重镜像 + Emby/Jellyfin 变动目录精准局部刷新。"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db.base import Base
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.media_post import ExternalMediaTarget, MediaRefreshLog


def _make_isolated_db(tmp_path: Path):
    db_file = tmp_path / "v2471_test.db"
    engine = create_engine(f"sqlite:///{db_file.as_posix()}", future=True)
    Base.metadata.create_all(engine)
    SessionCls = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    return engine, SessionCls


def test_sidecar_filename_filter():
    from app.services.dl302_strm_parts.sidecar_mirror import is_allowed_sidecar_filename

    for good in (
        "Inception.chs.ass",
        "Episode01.srt",
        "sub.vtt",
        "track.sup",
        "tvshow.nfo",
        "poster.jpg",
        "fanart.png",
        "Inception-poster.jpg",
        "season01-poster.jpg",
        "backdrop.webp",
    ):
        assert is_allowed_sidecar_filename(good) is True, good

    for bad in (
        "Movie.mkv",
        "Movie.mp4",
        "IMG_20260101.jpg",
        "DSC00123.png",
        ".poster.jpg",
        "readme.txt",
    ):
        assert is_allowed_sidecar_filename(bad) is False, bad


def test_sidecar_mirror_dedup_size_cap_dir_guard_and_budget(tmp_path, monkeypatch):
    from app.services import dl302_settings
    from app.services.dl302_strm_parts import sidecar_mirror

    strm_root = tmp_path / "strm_root"
    strm_root.mkdir(parents=True, exist_ok=True)
    # Windows tmp_path 在 validate_strm_root_path 下需放行测试目录
    monkeypatch.setattr(sidecar_mirror, "validate_strm_root_path", lambda p: str(p))

    engine, SessionCls = _make_isolated_db(tmp_path)
    with SessionCls() as db:
        dl302_settings.update_dl302_setting(
            db,
            payload={
                "strm_enabled": True,
                "strm_mode": "independent",
                "strm_layout": "account",
                "strm_mirror_sidecars": True,
                "strm_auto_refresh_media": True,
            },
        )
        # 直接覆盖 strm_root_dir 指向隔离临时目录
        st = dl302_settings.get_or_create_dl302_setting(db)
        kv = dl302_settings.parse_dl302_config_kv(st.config_kv)
        kv["StrmRootDir"] = str(strm_root)
        st.config_kv = dl302_settings.serialize_dl302_config_kv(kv)
        db.commit()

        cfg = dl302_settings.load_dl302_config(st)
        assert cfg["strm_mirror_sidecars"] is True
        assert cfg["strm_auto_refresh_media"] is True

        acc = DriveAccount(
            name="115_a",
            drive_type="115",
            cookie="UID=1; CID=2; SEID=3",
            config_json=json.dumps({"cookie": "UID=1; CID=2; SEID=3", "strm_scan_path": "/video"}),
            enabled=True,
            runtime_status="active",
        )
        db.add(acc)
        db.flush()

        # 仅在本地创建 Movies/Inception 目录（未创建 UnrelatedAlbum 目录）
        movie_dir = strm_root / "115_a" / "Movies" / "Inception"
        movie_dir.mkdir(parents=True, exist_ok=True)
        (movie_dir / "Inception.strm").write_text("http://127.0.0.1:5115/dl2/115/Movies/Inception/Inception.mkv", encoding="utf-8")

        now = datetime.now(timezone.utc).replace(tzinfo=None)
        db.add_all(
            [
                DriveAccountLsdirCache(
                    account_id=int(acc.id),
                    drive_type="115",
                    parent_fid="10",
                    fid="f_ass",
                    pick_code="pc_ass",
                    full_path="/video/Movies/Inception/Inception.chs.ass",
                    name="Inception.chs.ass",
                    is_dir=False,
                    size=11,
                    scanned_at=now,
                ),
                DriveAccountLsdirCache(
                    account_id=int(acc.id),
                    drive_type="115",
                    parent_fid="10",
                    fid="f_nfo",
                    pick_code="pc_nfo",
                    full_path="/video/Movies/Inception/Inception.nfo",
                    name="Inception.nfo",
                    is_dir=False,
                    size=11,
                    scanned_at=now,
                ),
                DriveAccountLsdirCache(
                    account_id=int(acc.id),
                    drive_type="115",
                    parent_fid="10",
                    fid="f_poster",
                    pick_code="pc_poster",
                    full_path="/video/Movies/Inception/poster.jpg",
                    name="poster.jpg",
                    is_dir=False,
                    size=11,
                    scanned_at=now,
                ),
                # 超体积上限（>20 MiB）应被忽略
                DriveAccountLsdirCache(
                    account_id=int(acc.id),
                    drive_type="115",
                    parent_fid="10",
                    fid="f_huge",
                    full_path="/video/Movies/Inception/huge.sup",
                    name="huge.sup",
                    is_dir=False,
                    size=30 * 1024 * 1024,
                    scanned_at=now,
                ),
                # 无本地 .strm 目录的伴随文件应被跳过
                DriveAccountLsdirCache(
                    account_id=int(acc.id),
                    drive_type="115",
                    parent_fid="20",
                    fid="f_orphan",
                    full_path="/video/NoStrmDir/tvshow.nfo",
                    name="tvshow.nfo",
                    is_dir=False,
                    size=11,
                    scanned_at=now,
                ),
            ]
        )
        db.commit()

        dl_calls: list[str] = []

        def fake_downloader(db_sess, *, drive_key, url_path, fid, pick_code, target_path: Path, max_bytes):
            dl_calls.append(f"{drive_key}:{fid}:{target_path.name}")
            payload = b"hello_world"  # len == 11
            target_path.write_bytes(payload)
            return len(payload)

        # 1) dry_run 不落盘
        dry = sidecar_mirror.mirror_strm_sidecars(db, dry_run=True, pace_seconds=0.0, downloader=fake_downloader)
        assert dry["mirrored_files"] == 3
        assert dry["skipped_no_strm_dir"] == 1
        assert dl_calls == []

        # 2) 单批预算 max_files=2 截断保护
        r1 = sidecar_mirror.mirror_strm_sidecars(db, dry_run=False, max_files=2, pace_seconds=0.0, downloader=fake_downloader)
        assert r1["mirrored_files"] == 2
        assert r1["budget_reached"] is True
        assert len(dl_calls) == 2

        # 3) 再次运行自动跳过已存在 2 个，仅补齐剩余 1 个
        r2 = sidecar_mirror.mirror_strm_sidecars(db, dry_run=False, max_files=10, pace_seconds=0.0, downloader=fake_downloader)
        assert r2["skipped_existing"] == 2
        assert r2["mirrored_files"] == 1
        assert len(dl_calls) == 3

        # 4) 第三次运行全量去重（0 次下载）
        r3 = sidecar_mirror.mirror_strm_sidecars(db, dry_run=False, max_files=10, pace_seconds=0.0, downloader=fake_downloader)
        assert r3["skipped_existing"] == 3
        assert r3["mirrored_files"] == 0
        assert len(dl_calls) == 3
        assert (movie_dir / "Inception.chs.ass").read_bytes() == b"hello_world"
        assert (movie_dir / "Inception.nfo").read_bytes() == b"hello_world"
        assert (movie_dir / "poster.jpg").read_bytes() == b"hello_world"

    engine.dispose()


def test_dirty_dir_collapse_and_emby_jellyfin_targeted_refresh(tmp_path, monkeypatch):
    from app.services.dl302_strm_parts.media_refresh import collapse_dirty_dirs, refresh_media_for_strm_dirty_dirs
    from app.services.media_post import refresh as media_refresh

    # 1) 折叠测试：冗余子目录去重 + 超 max_dirs 自动收敛到父目录且不越过 root_dir
    collapsed = collapse_dirty_dirs(
        "/strm",
        [
            "115/ShowA/Season 01",
            "115/ShowA/Season 02",
            "115/ShowB/Season 01",
            "115/ShowB/Season 02",
            "115/ShowC/Season 01",
        ],
        max_dirs=3,
    )
    assert collapsed == ["/strm/115/ShowA", "/strm/115/ShowB", "/strm/115/ShowC"]

    # 2) Emby/Jellyfin 精准局部刷新（支持 Created + Deleted + Jellyfin 404 回退 /Library/Media/Updated，绝不打全库 Refresh）
    engine, SessionCls = _make_isolated_db(tmp_path)
    posted: list[tuple[str, dict]] = []

    class _Resp:
        def __init__(self, status_code: int):
            self.status_code = status_code

    def fake_post(url, headers=None, json=None, timeout=15, allow_redirects=False):
        posted.append((url, json or {}))
        assert "/Library/Refresh" not in url  # 严禁退化全库扫描
        assert "/Items/" not in url
        if "jellyfin.example" in url and "/emby/" in url:
            return _Resp(404)
        return _Resp(204)

    monkeypatch.setattr(media_refresh.requests, "post", fake_post)
    monkeypatch.setattr("app.core.net_safety.validate_outbound_url", lambda *a, **kw: None)

    with SessionCls() as db:
        t_emby = ExternalMediaTarget(
            name="EmbyMain",
            kind="emby",
            url="http://emby.example:8096",
            token="tok_e",
            library_id_or_path="lib_1,lib_2",  # 即使配了 item_ids 也必须走精准局部路径而非全库
            path_prefix="/media",
            enabled=True,
        )
        t_jf = ExternalMediaTarget(
            name="JellyfinSub",
            kind="emby",
            url="http://jellyfin.example:8096",
            token="tok_j",
            path_prefix="",
            enabled=True,
        )
        db.add_all([t_emby, t_jf])
        db.commit()

        res = refresh_media_for_strm_dirty_dirs(
            db,
            root_dir="/strm",
            changed_dirs=["115/Movies/Inception"],
            removed_dirs=["115/Movies/OldMovie"],
            trigger="test_sync",
        )
        db.commit()

        assert res["ok"] is True
        assert res["total"] == 2
        assert res["success"] == 2
        # Emby 命中 /emby/Library/Media/Updated 且正确将容器内 /strm 根替换为 path_prefix=/media（v2.50.0 B-06 修复双前缀）
        assert posted[0][0] == "http://emby.example:8096/emby/Library/Media/Updated"
        assert posted[0][1] == {
            "Updates": [
                {"Path": "/media/115/Movies/Inception", "UpdateType": "Created"},
                {"Path": "/media/115/Movies/OldMovie", "UpdateType": "Deleted"},
            ]
        }
        # Jellyfin 先试 /emby/Library/Media/Updated 得 404 后自动回退 /Library/Media/Updated
        assert posted[1][0] == "http://jellyfin.example:8096/emby/Library/Media/Updated"
        assert posted[2][0] == "http://jellyfin.example:8096/Library/Media/Updated"
        assert posted[2][1]["Updates"][0]["Path"] == "/strm/115/Movies/Inception"

        logs = db.query(MediaRefreshLog).all()
        assert len(logs) == 2 and all(row.success for row in logs)

    engine.dispose()
