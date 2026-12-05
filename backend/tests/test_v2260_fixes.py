"""v2.26.0 自测：作品级删除管线（A）+ Emby 反向对账（C）+ webhook 入口（B）。

原则：全部离线——网盘适配器、Emby HTTP、STRM 重建都用 monkeypatch 替身，
只验证「判定逻辑」与「护栏是否真的拦得住」。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.core.errors import ApiError
from app.services import emby_webhook, library_delete


# ---------------------------------------------------------------- A：路径护栏


@pytest.mark.parametrize(
    "path",
    ["/", "/_回收", "/_回收/2026-11-29", "/媒体库"],
)
def test_delete_path_guard_rejects_shallow_or_protected(path):
    with pytest.raises(ApiError) as exc:
        library_delete._validate_work_path(path)
    assert exc.value.code in {"LIBRARY_DELETE_PROTECTED_PATH", "LIBRARY_DELETE_INVALID_PATH"}


def test_delete_path_guard_accepts_work_level():
    assert library_delete._validate_work_path("/媒体库/电视剧/未分类/夜曲 (2026)") == "/媒体库/电视剧/未分类/夜曲 (2026)"
    assert library_delete._validate_work_path("媒体库/电视剧/未分类/夜曲 (2026)/") == "/媒体库/电视剧/未分类/夜曲 (2026)"


# ---------------------------------------------------------------- A：dry_run 不落任何写操作


def test_delete_work_dry_run_does_not_touch_drive(monkeypatch, db_session, tmp_path):
    calls: list[dict] = []

    monkeypatch.setattr(library_delete, "resolve_write_adapter", lambda db, name="", **kw: (object(), "夸克"))
    monkeypatch.setattr(
        library_delete,
        "load_effective_strm_config",
        lambda db, **kw: {"strm_root_dir": str(tmp_path)},
    )
    monkeypatch.setattr(
        library_delete,
        "drive_trash",
        type("T", (), {"trash_drive_files": staticmethod(lambda *a, **k: calls.append(k) or {}),
                       "get_adapter_delete_semantics": staticmethod(lambda *a, **k: "recycle")}),
    )

    result = library_delete.delete_work(db_session, work_path="/媒体库/电视剧/未分类/夜曲 (2026)", dry_run=True)
    assert result["ok"] is True and result["dry_run"] is True
    assert calls == []  # dry_run 绝不能调删除
    assert "预览" in result["message"]


# ---------------------------------------------------------------- B：webhook 护栏


class _FakeConfig:
    def __init__(self, payload):
        self.config_json = payload


def _patch_cfg(monkeypatch, cfg: dict):
    monkeypatch.setattr(emby_webhook, "get_emby_webhook_config", lambda db: cfg)
    monkeypatch.setattr(emby_webhook, "update_emby_webhook_config", lambda db, payload: cfg)


def test_webhook_ignored_when_disabled(monkeypatch, db_session):
    _patch_cfg(monkeypatch, {**emby_webhook._defaults(), "enabled": False, "token": "t0"})
    out = emby_webhook.handle_emby_event(db_session, {"Event": "library.deleted"}, token="t0")
    assert out["action"] == "ignored"


def test_webhook_rejects_bad_token(monkeypatch, db_session):
    _patch_cfg(monkeypatch, {**emby_webhook._defaults(), "enabled": True, "token": "secret"})
    out = emby_webhook.handle_emby_event(db_session, {"Event": "library.deleted"}, token="wrong")
    assert out["action"] == "rejected"


def test_webhook_ignores_non_delete_event(monkeypatch, db_session):
    _patch_cfg(monkeypatch, {**emby_webhook._defaults(), "enabled": True, "token": "secret"})
    out = emby_webhook.handle_emby_event(db_session, {"Event": "library.new"}, token="secret")
    assert out["action"] == "ignored"


def test_webhook_skips_when_strm_already_gone(monkeypatch, db_session, tmp_path):
    """核心安全判据：`.strm` 已不在 ⇒ 是我们自己清的库 ⇒ 绝不删网盘。"""
    _patch_cfg(monkeypatch, {**emby_webhook._defaults(), "enabled": True, "token": "secret"})
    monkeypatch.setattr(emby_webhook, "load_effective_strm_config", lambda db, **kw: {"strm_root_dir": str(tmp_path)})
    called: list[str] = []
    monkeypatch.setattr(emby_webhook, "delete_work", lambda *a, **k: called.append("x") or {})
    out = emby_webhook.handle_emby_event(
        db_session,
        {"Event": "library.deleted", "Item": {"FileName": "夜曲.S01E01.strm", "Path": "/media/x/夜曲.S01E01.strm"}},
        token="secret",
    )
    assert out["action"] == "skipped"
    assert called == []


def test_webhook_deletes_when_strm_still_present(monkeypatch, db_session, tmp_path):
    """`.strm` 还在 ⇒ 用户在 Emby 里主动删的条目 ⇒ 允许联动（且强制非永久删除）。"""
    work = tmp_path / "电视剧" / "未分类" / "夜曲 (2026)" / "Season 01"
    work.mkdir(parents=True)
    strm = work / "夜曲.S01E01.strm"
    strm.write_text("http://x/dl/quark/a.mkv", encoding="utf-8")

    _patch_cfg(
        monkeypatch,
        {**emby_webhook._defaults(), "enabled": True, "mode": "delete_drive", "token": "secret", "dry_run": False},
    )
    monkeypatch.setattr(emby_webhook, "load_effective_strm_config", lambda db, **kw: {"strm_root_dir": str(tmp_path)})
    monkeypatch.setattr(
        emby_webhook,
        "_resolve_drive_path_checked",
        lambda db, parts: ("/媒体库/电视剧/未分类/夜曲 (2026)", "夸克", ""),
    )
    emby_webhook._LAST_SEEN.clear()
    captured: dict = {}

    def _fake_delete(db, **kw):
        captured.update(kw)
        return {"message": "ok", "drive": {"trashed_count": 1}}

    monkeypatch.setattr(emby_webhook, "delete_work", _fake_delete)

    out = emby_webhook.handle_emby_event(
        db_session,
        {"Event": "library.deleted", "Item": {"FileName": "夜曲.S01E01.strm"}},
        token="secret",
    )
    assert out["action"] == "deleted"
    assert captured["work_path"] == "/媒体库/电视剧/未分类/夜曲 (2026)"
    assert captured["permanent"] is False  # 红线：webhook 永不永久删除

    # 第二次立刻再来 → 去抖拦住
    again = emby_webhook.handle_emby_event(
        db_session,
        {"Event": "library.deleted", "Item": {"FileName": "夜曲.S01E01.strm"}},
        token="secret",
    )
    assert again["action"] == "debounced"


# ---------------------------------------------------------------- C：反向对账


def test_emby_drift_skips_without_target(db_session, monkeypatch):
    from app.services import emby_drift

    monkeypatch.setattr(emby_drift, "load_effective_strm_config", lambda db, **kw: {"strm_root_dir": "/tmp"})
    report = emby_drift.build_emby_drift_report(db_session)
    assert report["ok"] is True
    assert report["targets"] == []
    assert "跳过" in report["message"]


def test_emby_drift_reports_diff(monkeypatch, db_session, tmp_path):
    from app.services import emby_drift

    (tmp_path / "电视剧" / "未分类").mkdir(parents=True)
    for name in ("a.S01E01.strm", "b.S01E02.strm"):
        (tmp_path / "电视剧" / "未分类" / name).write_text("http://x", encoding="utf-8")

    class _Target:
        id = 1
        name = "小猫影视"
        kind = "emby"
        url = "http://127.0.0.1:8096"
        token = "k"

    class _Q:
        def scalars(self):
            return self

        def all(self):
            return [_Target()]

    monkeypatch.setattr(emby_drift, "load_effective_strm_config", lambda db, **kw: {"strm_root_dir": str(tmp_path)})
    monkeypatch.setattr(db_session, "execute", lambda *a, **k: _Q())
    monkeypatch.setattr(emby_drift, "validate_outbound_url", lambda url: None)
    monkeypatch.setattr(
        emby_drift,
        "_emby_libraries",
        lambda url, token, timeout: [{"id": "380", "name": "综艺", "locations": ["/media/strm/cloudautostrm"]}],
    )
    monkeypatch.setattr(
        emby_drift,
        "_emby_items",
        lambda url, token, lib, timeout: [
            {"Path": "/media/strm/cloudautostrm/电视剧/未分类/b.S01E02.strm"},
            {"Path": "/media/strm/cloudautostrm/电视剧/未分类/c.S01E03.strm"},
        ],
    )
    report = emby_drift.build_emby_drift_report(db_session)
    assert report["strm_only_total"] == 1
    assert report["emby_only_total"] == 1
    assert report["strm_only_samples"] == ["电视剧/未分类/a.S01E01.strm"]
    assert report["emby_only_samples"] == ["电视剧/未分类/c.S01E03.strm"]


# ---------------------------------------------------------------- 错误码登记


def test_new_error_codes_registered():
    from app.core.error_catalog import CATALOG

    for code in (
        "LIBRARY_DELETE_INVALID_PATH",
        "LIBRARY_DELETE_PROTECTED_PATH",
        "DRIVE_ACCOUNT_UNAVAILABLE",
        "DRIVE_ACCOUNT_INIT_FAILED",
    ):
        assert code in CATALOG


# ---------------------------------------------------------------- 回归：percent-encoded 路径匹配


def test_find_strm_dirs_matches_percent_encoded_url(tmp_path):
    """作品名里带 `&`/空格时，URL 是 percent-encoded 的，定位不能靠原样字符串。"""
    season = tmp_path / "电视剧" / "综艺" / "H&M-dynastin (2026)" / "Season 01"
    season.mkdir(parents=True)
    (season / "H&M-dynastin.S01E07.第7期.strm").write_text(
        "http://192.168.9.117:5116/dl/quark/电视剧/综艺/H%26M-dynastin%20%282026%29/Season%2001/x.mkv",
        encoding="utf-8",
    )
    hits = library_delete._find_strm_dirs(tmp_path, "/媒体库/电视剧/综艺/H&M-dynastin (2026)")
    assert hits == [season]


def test_emby_drift_maps_deeper_library_location(monkeypatch, db_session, tmp_path):
    """媒体库 Locations 指向 strm 子目录时，条目相对路径比本地少几级，必须后缀对齐。"""
    from app.services import emby_drift

    d = tmp_path / "电影" / "外语电影" / "沙丘2 (2024)"
    d.mkdir(parents=True)
    (d / "沙丘2.2024.strm").write_text("http://x", encoding="utf-8")

    class _Target:
        id = 1
        name = "小猫影视"
        kind = "emby"
        url = "http://127.0.0.1:8096"
        token = "k"

    class _Q:
        def scalars(self):
            return self

        def all(self):
            return [_Target()]

    monkeypatch.setattr(emby_drift, "load_effective_strm_config", lambda db, **kw: {"strm_root_dir": str(tmp_path)})
    monkeypatch.setattr(db_session, "execute", lambda *a, **k: _Q())
    monkeypatch.setattr(emby_drift, "validate_outbound_url", lambda url: None)
    monkeypatch.setattr(
        emby_drift,
        "_emby_libraries",
        lambda url, token, timeout: [
            {"id": "1", "name": "外语电影", "locations": ["/media/strm/cloudautostrm/电影/外语电影"]}
        ],
    )
    monkeypatch.setattr(
        emby_drift,
        "_emby_items",
        lambda url, token, lib, timeout: [{"Path": "/media/strm/cloudautostrm/电影/外语电影/沙丘2 (2024)/沙丘2.2024.strm"}],
    )
    report = emby_drift.build_emby_drift_report(db_session)
    assert report["strm_only_total"] == 0
    assert report["emby_only_total"] == 0


# ---------------------------------------------------------------- 单集级删除


def _make_strm_tree(tmp_path, *episodes, work="后会友期 (2026)", cat="综艺"):
    """造 season 目录：每集一个 .strm + .nfo + -mediainfo.json。"""
    from urllib.parse import quote

    season = tmp_path / "电视剧" / cat / work / "Season 01"
    season.mkdir(parents=True, exist_ok=True)
    for ep in episodes:
        stem = ep.rsplit(".", 1)[0]
        (season / f"{stem}.strm").write_text(
            f"http://h:5116/dl/quark/电视剧/{quote(cat)}/{quote(work)}/Season%2001/{quote(ep)}",
            encoding="utf-8",
        )
        (season / f"{stem}.nfo").write_text("<movie/>", encoding="utf-8")
        (season / f"{stem}-mediainfo.json").write_text("{}", encoding="utf-8")
    return season


def test_detect_scope_and_validate(tmp_path):
    assert library_delete.detect_scope("/媒体库/电视剧/综艺/后会友期 (2026)") == "work"
    assert library_delete.detect_scope("/媒体库/电视剧/综艺/后会友期 (2026)/Season 01/后会友期.S01E01.上.mp4") == "episode"
    assert library_delete._validate_work_path("/a/b/剧/Season 01/x.mkv") == "/a/b/剧/Season 01/x.mkv"
    with pytest.raises(Exception):
        library_delete._validate_work_path("/媒体库")
    with pytest.raises(Exception):
        library_delete._validate_work_path("/媒体库/_回收/x")


def test_episode_cleanup_only_touches_target_episode(tmp_path):
    season = _make_strm_tree(tmp_path, "后会友期.S01E01.上.mp4", "后会友期.S01E02.上.mp4")
    target = "/媒体库/电视剧/综艺/后会友期 (2026)/Season 01/后会友期.S01E01.上.mp4"
    hits = library_delete._find_strm_files(tmp_path, target)
    assert [p.name for p in hits] == ["后会友期.S01E01.上.strm"]

    stats = library_delete._cleanup_episode_sidecars(hits)
    assert stats["removed_files"] == 3  # .strm + .nfo + -mediainfo.json
    left = sorted(p.name for p in season.iterdir())
    assert left == ["后会友期.S01E02.上-mediainfo.json", "后会友期.S01E02.上.nfo", "后会友期.S01E02.上.strm"]


def test_work_cleanup_removes_whole_dir(tmp_path):
    season = _make_strm_tree(tmp_path, "后会友期.S01E01.上.mp4", "后会友期.S01E02.上.mp4")
    dirs = library_delete._find_strm_dirs(tmp_path, "/媒体库/电视剧/综艺/后会友期 (2026)")
    assert dirs == [season]
    stats = library_delete._cleanup_sidecars(dirs, strm_root=tmp_path)
    assert stats["removed_files"] == 4  # 两个 .nfo + 两个 mediainfo（.strm 留给 prune）


def test_work_cleanup_also_clears_work_level_artifacts(tmp_path):
    """作品目录这一层的 poster/fanart/tvshow.nfo 也要清，清了目录能删掉。"""
    season = _make_strm_tree(tmp_path, "后会友期.S01E01.上.mp4")
    work = season.parent
    (work / "poster.jpg").write_bytes(b"x")
    (work / "fanart.jpg").write_bytes(b"x")
    (work / "tvshow.nfo").write_text("<tvshow/>", encoding="utf-8")

    dirs = library_delete._find_strm_dirs(tmp_path, "/媒体库/电视剧/综艺/后会友期 (2026)")
    assert dirs == [season]
    (season / "后会友期.S01E01.上.strm").unlink()  # 模拟 rebuild + prune 已把 .strm 清掉
    stats = library_delete._cleanup_sidecars(dirs, strm_root=tmp_path)
    extra = library_delete._cleanup_work_level(dirs, strm_root=tmp_path)
    # _cleanup_sidecars 在清完空季目录时已联动调用 _cleanup_work_level，合计清 5 个产物且目录已删
    assert stats["removed_files"] + extra["removed_files"] == 5
    assert not work.exists()


def test_episode_cleanup_works_after_strm_pruned(tmp_path):
    """prune 把 .strm 删掉后，单集清理仍要能按 stem 清掉同名前缀产物（不能因文件不存在就跳过）。"""
    season = _make_strm_tree(tmp_path, "后会友期.S01E01.上.mp4")
    strm = season / "后会友期.S01E01.上.strm"
    hits = [strm]
    strm.unlink()  # 模拟 rebuild + prune 之后的现场
    stats = library_delete._cleanup_episode_sidecars(hits)
    assert stats["removed_files"] == 2  # .nfo + -mediainfo.json
    assert not season.exists()
