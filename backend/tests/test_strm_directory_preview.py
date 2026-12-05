"""测试 STRM 生成目录预览、缓存刷新状态诊断与文件详情安全边界。"""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from app.core.errors import ApiError
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.services.dl302_settings import update_dl302_setting
from app.services.dl302_strm import (
    _invalidate_strm_derived_caches,
    preview_strm_directory,
    preview_strm_file,
    rebuild_dl302_strm,
)


@pytest.fixture(autouse=True)
def _reset_preview_caches():
    _invalidate_strm_derived_caches()
    yield
    _invalidate_strm_derived_caches()


def _create_account(
    db_session,
    *,
    name: str,
    drive_type: str,
    config: dict,
) -> DriveAccount:
    acc = DriveAccount(
        name=name,
        drive_type=drive_type,
        cookie=str(config.get("cookies") or ""),
        config_json=json.dumps(config, ensure_ascii=False),
        enabled=True,
        runtime_status="active",
        is_default=False,
    )
    db_session.add(acc)
    db_session.flush()
    return acc


def test_strm_directory_preview_dual_views_cache_diagnostics_and_file_security(db_session, tmp_path, monkeypatch):
    from app.services import dl302_strm as strm_mod

    strm_root = tmp_path / "strm_out"
    update_dl302_setting(
        db_session,
        payload={
            "strm_enabled": True,
            "strm_mode": "independent",
            "strm_layout": "flat",
            "strm_prefix_url": "http://192.168.9.117:5116",
            "dl2_strm_drives": ["cloud189", "115"],
        },
    )
    orig_load = strm_mod.load_effective_strm_config

    def _patched_load(db, *, mode=None):
        cfg = orig_load(db, mode=mode)
        cfg["strm_root_dir"] = str(strm_root)
        return cfg

    monkeypatch.setattr(strm_mod, "load_effective_strm_config", _patched_load)

    acc_ready = _create_account(
        db_session,
        name="天翼主号",
        drive_type="cloud189",
        config={
            "cookies": "COOKIE_LOGIN_USER=demo_cookie",
            "strm_scan_path": "/媒体库",
        },
    )
    acc_empty = _create_account(
        db_session,
        name="115空缓存号",
        drive_type="115",
        config={
            "cookies": "UID=123_A1_1; CID=abc; SEID=def",
            "strm_scan_path": "/媒体库",
        },
    )
    acc_no_path = _create_account(
        db_session,
        name="123未配路径号",
        drive_type="123pan",
        config={
            "access_token": "tok_123",
        },
    )

    now = datetime.now(timezone.utc)
    db_session.add_all(
        [
            DriveAccountLsdirCache(
                account_id=acc_ready.id,
                drive_type="cloud189",
                parent_fid="dir1",
                fid="f1",
                full_path="/媒体库/电影/科幻/流浪地球 (2023)/流浪地球.mkv",
                name="流浪地球.mkv",
                is_dir=False,
                size=1024 * 1024 * 800,
                scanned_at=now,
            ),
            DriveAccountLsdirCache(
                account_id=acc_ready.id,
                drive_type="cloud189",
                parent_fid="dir2",
                fid="f2",
                full_path="/媒体库/电影/动作/红海行动 (2018)/红海行动.mp4",
                name="红海行动.mp4",
                is_dir=False,
                size=1024 * 1024 * 600,
                scanned_at=now,
            ),
        ]
    )
    db_session.commit()

    # 1) 生成前：planned 视图能预览完整虚拟目录树，缓存诊断精确区分 3 种账号状态
    pre_planned = preview_strm_directory(db_session, view="planned", dir_path="")
    assert pre_planned["diff_summary"]["planned_total"] == 2
    assert pre_planned["diff_summary"]["disk_total"] == 0
    assert pre_planned["diff_summary"]["pending_add_count"] == 2
    assert pre_planned["diff_summary"]["in_sync"] is False
    assert [d["name"] for d in pre_planned["directories"]] == ["电影"]
    assert pre_planned["directories"][0]["strm_count"] == 2
    assert pre_planned["directories"][0]["pending_add_count"] == 2

    cache_by_id = {c["account_id"]: c for c in pre_planned["accounts_cache"]}
    assert cache_by_id[acc_ready.id]["status"] == "ready"
    assert cache_by_id[acc_ready.id]["cache_media_count"] == 2
    assert cache_by_id[acc_ready.id]["route_tag"] == "/dl2/189"
    assert cache_by_id[acc_ready.id]["last_scanned_at"] is not None
    assert cache_by_id[acc_empty.id]["status"] == "empty_cache"
    assert cache_by_id[acc_no_path.id]["status"] == "no_scan_path"

    # 逐级进入 planned 子目录，核对 URL 解码与 pending_add 状态
    sub_planned = preview_strm_directory(db_session, view="planned", dir_path="电影/科幻/流浪地球 (2023)")
    assert len(sub_planned["files"]) == 1
    f_plan = sub_planned["files"][0]
    assert f_plan["name"] == "流浪地球.strm"
    assert f_plan["sync_state"] == "pending_add"
    assert f_plan["route_tag"] == "/dl2/189"
    assert "流浪地球.mkv" in f_plan["decoded_url"]

    # 2) 执行真实生成后，制造：1 个完全一致 + 1 个旧前缀待更新 + 1 个磁盘孤儿 + 伴随侧车（NFO/海报/MediaInfo）
    res = rebuild_dl302_strm(db_session, trigger="test_preview", persist_prefix_if_empty=False)
    assert res["ok"] is True
    assert res["generated_files"] == 2

    sci_dir = strm_root / "电影" / "科幻" / "流浪地球 (2023)"
    (sci_dir / "movie.nfo").write_text("<movie><title>流浪地球</title></movie>", encoding="utf-8")
    (sci_dir / "poster.jpg").write_bytes(b"\xff\xd8\xff\xe0fakejpg")
    (sci_dir / "流浪地球-mediainfo.json").write_text('{"MediaSources":[{"Bitrate":12345}]}', encoding="utf-8")

    # 故意把动作片的 .strm 改成旧前缀，制造 pending_update + prefix_ok=False
    act_strm = strm_root / "电影" / "动作" / "红海行动 (2018)" / "红海行动.strm"
    act_strm.write_text("http://192.168.1.99:5115/dl2/189/old.mp4", encoding="utf-8")
    # 故意放一个孤儿 .strm
    orphan_strm = strm_root / "电影" / "旧片.strm"
    orphan_strm.write_text("http://192.168.9.117:5116/dl2/189/orphan.mp4", encoding="utf-8")

    # 默认磁盘视图逐层浏览不重复全扫，先走 planned 视图算一次整库差异缓存，再验证 disk 视图复用
    full_view = preview_strm_directory(db_session, view="planned", dir_path="")
    assert full_view["diff_summary"]["computed"] is True

    post_disk = preview_strm_directory(db_session, view="disk", dir_path="电影/科幻/流浪地球 (2023)")
    assert post_disk["diff_summary"]["computed"] is True
    assert post_disk["diff_summary"]["planned_total"] == 2
    assert post_disk["diff_summary"]["disk_total"] == 3
    assert post_disk["diff_summary"]["matched_count"] == 1
    assert post_disk["diff_summary"]["pending_update_count"] == 1
    assert post_disk["diff_summary"]["disk_only_count"] == 1
    assert post_disk["diff_summary"]["in_sync"] is False

    strm_row = next(item for item in post_disk["files"] if item["kind"] == "strm")
    assert strm_row["sync_state"] == "unchecked"
    sci_planned = preview_strm_directory(db_session, view="planned", dir_path="电影/科幻/流浪地球 (2023)")
    assert sci_planned["files"][0]["sync_state"] == "matched"
    assert strm_row["prefix_ok"] is True
    assert strm_row["has_nfo"] is True
    assert strm_row["has_poster"] is True
    assert strm_row["has_mediainfo"] is True

    # 跨目录关键字搜索
    search_res = preview_strm_directory(db_session, view="disk", q="红海")
    assert search_res["total_files_in_dir"] == 1
    assert search_res["files"][0]["sync_state"] == "pending_update"
    assert search_res["files"][0]["prefix_ok"] is False

    # 3) 文件内容详情预览（.strm 与 .nfo）
    detail_strm = preview_strm_file(db_session, rel_path="电影/动作/红海行动 (2018)/红海行动.strm")
    assert detail_strm["sync_state"] == "pending_update"
    assert detail_strm["prefix_ok"] is False
    assert detail_strm["planned_url"] is not None
    assert detail_strm["planned_url"].startswith("http://192.168.9.117:5116/dl2/189/")

    detail_sci = preview_strm_file(db_session, rel_path="电影/科幻/流浪地球 (2023)/流浪地球.strm")
    assert detail_sci["sync_state"] == "matched"
    assert "流浪地球.mkv" in (detail_sci["decoded_url"] or "")
    sib_names = {s["name"] for s in detail_sci["siblings"]}
    assert {"流浪地球.strm", "movie.nfo", "poster.jpg", "流浪地球-mediainfo.json"} <= sib_names

    detail_nfo = preview_strm_file(db_session, rel_path="电影/科幻/流浪地球 (2023)/movie.nfo")
    assert "<title>流浪地球</title>" in detail_nfo["content"]

    # 4) 安全边界：目录穿越 / 隐藏 manifest / 非文本二进制 / 不存在文件
    with pytest.raises(ValueError):
        preview_strm_directory(db_session, view="disk", dir_path="../outside")

    with pytest.raises(ApiError) as exc_oob:
        preview_strm_file(db_session, rel_path="../secret.txt")
    assert exc_oob.value.code == "STRM_ROOT_OUT_OF_BOUNDS"

    with pytest.raises(ApiError) as exc_manifest:
        preview_strm_file(db_session, rel_path=".dl302_strm_manifest_independent.json")
    assert exc_manifest.value.code == "STRM_ROOT_OUT_OF_BOUNDS"

    with pytest.raises(ApiError) as exc_img:
        preview_strm_file(db_session, rel_path="电影/科幻/流浪地球 (2023)/poster.jpg")
    assert exc_img.value.code == "STRM_PREVIEW_UNSUPPORTED_FILE"

    with pytest.raises(ApiError) as exc_404:
        preview_strm_file(db_session, rel_path="电影/不存在.strm")
    assert exc_404.value.code == "STRM_PREVIEW_FILE_NOT_FOUND"
