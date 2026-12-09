"""v2.60.1 全三端自定义命名模板方案（custom_naming_templates）隔离库回归测试（零迁移）。

覆盖：
1. system_settings.resolve_custom_naming_template：命中 / 空串 / 已删除返回 None；
2. TaskExecutor.execute_task：extra.custom_naming_template_id 生效覆写 task_data 剧集/电影模板 & 模板被删安全回退全局默认；
3. task_share_preview._resolve_tmdb_preview_meta：SharePreviewIn.custom_naming_template_id 预览生效 & 模板被删回退全局默认；
4. manual_organize_ops.get_manual_organize_options：返回向后兼容的 custom_naming_templates 列表。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from app.db.base import Base
from app.extensions.runtime import task_executor as task_executor_mod
from app.models.task import Task
from app.schemas.task_browse import SharePreviewIn
from app.services import manual_organize_ops, system_settings, task_share_preview, tmdb_settings


def _make_isolated_db(tmp_path: Path, name: str):
    db_file = tmp_path / name
    engine = create_engine(
        f"sqlite:///{db_file.as_posix()}",
        future=True,
        poolclass=NullPool,
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(bind=engine)
    SessionCls = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False, future=True)
    return engine, SessionCls


def _seed_global_and_custom_templates(SessionCls) -> None:
    with SessionCls() as db:
        tmdb_settings.update_tmdb_setting(
            db,
            payload={
                "guessit_tmdb_tv_rename_template": "{title}.S{season}E{episode}{ext}",
                "guessit_tmdb_movie_rename_template": "{title_dot}.{year}{ext}",
            },
        )
        system_settings.update_naming_center_advanced_config(
            db,
            custom_naming_templates=[
                {
                    "id": "tpl_anime_fps",
                    "name": "动漫保留帧率版",
                    "tv_template": "{title}.S{season}E{episode}.{fps}.{video_codec}{ext}",
                    "movie_template": "{title_dot}.{year}.{fps}.{video_codec}{ext}",
                },
                {
                    "id": "tpl_hdr_full",
                    "name": "高码 HDR 收藏版",
                    "tv_template": "{title}.S{season}E{episode}.{screen_size}.{hdr}{ext}",
                    "movie_template": "{title_dot}.{year}.{screen_size}.{hdr}{ext}",
                },
            ],
            active_custom_template_id="tpl_anime_fps",
        )
        db.commit()


def test_resolve_custom_naming_template_and_manual_organize_options(tmp_path: Path) -> None:
    """resolve_custom_naming_template 精确查询与 get_manual_organize_options 返回 custom_naming_templates。"""
    engine, SessionCls = _make_isolated_db(tmp_path, "v2601_resolve_opts.db")
    try:
        with SessionCls() as db:
            # 空配置初始状态
            assert system_settings.resolve_custom_naming_template(db, "") is None
            assert system_settings.resolve_custom_naming_template(db, "missing") is None
            opts_empty = manual_organize_ops.get_manual_organize_options(db)
            assert opts_empty["custom_naming_templates"] == []

        _seed_global_and_custom_templates(SessionCls)

        with SessionCls() as db:
            hit = system_settings.resolve_custom_naming_template(db, "tpl_anime_fps")
            assert hit is not None
            assert hit["id"] == "tpl_anime_fps"
            assert hit["name"] == "动漫保留帧率版"
            assert hit["tv_template"] == "{title}.S{season}E{episode}.{fps}.{video_codec}{ext}"
            assert hit["movie_template"] == "{title_dot}.{year}.{fps}.{video_codec}{ext}"

            assert system_settings.resolve_custom_naming_template(db, "tpl_deleted") is None
            assert system_settings.resolve_custom_naming_template(db, None) is None

            opts = manual_organize_ops.get_manual_organize_options(db)
            tpls = opts.get("custom_naming_templates")
            assert isinstance(tpls, list) and len(tpls) == 2
            assert [t["id"] for t in tpls] == ["tpl_anime_fps", "tpl_hdr_full"]
    finally:
        engine.dispose()


def test_share_preview_custom_naming_template_override_and_deleted_fallback(tmp_path: Path) -> None:
    """SharePreviewIn.custom_naming_template_id 预览生效，模板被删后安全回退全站默认。"""
    engine, SessionCls = _make_isolated_db(tmp_path, "v2601_preview_tpl.db")
    try:
        _seed_global_and_custom_templates(SessionCls)
        with SessionCls() as db:
            # 1) 命中已保存的自定义模板方案
            p_hit = SharePreviewIn(
                shareurl="https://pan.quark.cn/s/demo123",
                custom_naming_template_id="tpl_hdr_full",
            )
            meta_hit = task_share_preview._resolve_tmdb_preview_meta(db, p_hit)
            assert meta_hit.tv_tpl == "{title}.S{season}E{episode}.{screen_size}.{hdr}{ext}"
            assert meta_hit.movie_tpl == "{title_dot}.{year}.{screen_size}.{hdr}{ext}"

            # 2) 模板 ID 不存在/已被删：不报错，回退全局默认
            p_del = SharePreviewIn(
                shareurl="https://pan.quark.cn/s/demo123",
                custom_naming_template_id="tpl_already_removed",
            )
            meta_del = task_share_preview._resolve_tmdb_preview_meta(db, p_del)
            assert meta_del.tv_tpl == "{title}.S{season}E{episode}{ext}"
            assert meta_del.movie_tpl == "{title_dot}.{year}{ext}"

            # 3) 未指定：走全局默认
            p_def = SharePreviewIn(shareurl="https://pan.quark.cn/s/demo123")
            meta_def = task_share_preview._resolve_tmdb_preview_meta(db, p_def)
            assert meta_def.tv_tpl == "{title}.S{season}E{episode}{ext}"
            assert meta_def.movie_tpl == "{title_dot}.{year}{ext}"
    finally:
        engine.dispose()


def test_task_executor_custom_naming_template_override_and_deleted_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """追剧任务执行时 extra.custom_naming_template_id 覆写 task_data 模板；模板已删时安全回退全站默认。"""
    engine, SessionCls = _make_isolated_db(tmp_path, "v2601_exec_tpl.db")
    try:
        _seed_global_and_custom_templates(SessionCls)
        with SessionCls() as db:
            t_custom = Task(
                task_uid="uid_tpl_hit",
                task_type="drama",
                taskname="追剧自定义模板",
                shareurl="https://pan.quark.cn/s/abc111",
                savepath="/剧集/测试",
                enabled=True,
                extra_json=json.dumps({"custom_naming_template_id": "tpl_anime_fps", "dedup_library_episodes": False}),
            )
            t_deleted = Task(
                task_uid="uid_tpl_del",
                task_type="drama",
                taskname="追剧已删模板回退",
                shareurl="https://pan.quark.cn/s/abc222",
                savepath="/剧集/测试2",
                enabled=True,
                extra_json=json.dumps({"custom_naming_template_id": "tpl_gone_forever", "dedup_library_episodes": False}),
            )
            db.add_all([t_custom, t_deleted])
            db.commit()
            db.refresh(t_custom)
            db.refresh(t_deleted)

        captured_task_data: list[dict[str, Any]] = []

        def _capture_and_skip(task_data: dict[str, Any], **_kw: Any) -> str:
            captured_task_data.append(dict(task_data))
            return "test_stop_after_task_data_prepared"

        monkeypatch.setattr(task_executor_mod, "SessionLocal", SessionCls)
        monkeypatch.setattr(task_executor_mod, "evaluate_drama_schedule_skip_reason", _capture_and_skip)

        class _DummyAccountMgr:
            def get_account_by_name(self, *_a: Any, **_kw: Any):
                return None

        with SessionCls() as db:
            executor = task_executor_mod.TaskExecutor(db)
            executor.run_task(t_custom, persist_execution=False, account_manager=_DummyAccountMgr(), defer_plugins=True)
            executor.run_task(t_deleted, persist_execution=False, account_manager=_DummyAccountMgr(), defer_plugins=True)

        assert len(captured_task_data) == 2
        # 第 1 条：成功覆写为 tpl_anime_fps
        assert captured_task_data[0]["guessit_tmdb_tv_rename_template"] == "{title}.S{season}E{episode}.{fps}.{video_codec}{ext}"
        assert captured_task_data[0]["guessit_tmdb_movie_rename_template"] == "{title_dot}.{year}.{fps}.{video_codec}{ext}"
        # 第 2 条：模板已删，不报错且回退全局默认
        assert captured_task_data[1]["guessit_tmdb_tv_rename_template"] == "{title}.S{season}E{episode}{ext}"
        assert captured_task_data[1]["guessit_tmdb_movie_rename_template"] == "{title_dot}.{year}{ext}"
    finally:
        engine.dispose()
