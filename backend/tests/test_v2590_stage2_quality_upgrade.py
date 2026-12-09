"""v2.59.0 Stage 2 隔离库对抗回归测试：
自动洗版升级（Cutoff）+ 四道防假 4K/防互洗护栏 + 10 盘先落地校验再安全删旧 + 搜源复查与 AI 工具观测。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select

from app.db.session import SessionLocal
from app.extensions.runtime.task_executor import TaskExecutor
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.monitor_file_record import MonitorFileRecord
from app.models.monitor_source import MonitorSource
from app.models.soft_delete_item import SoftDeleteItem
from app.models.task import Task
from app.models.task_savepath_snapshot import TaskSavepathSnapshot
from app.models.tmdb_media_cache import TMDBMediaCache
from app.services import (
    drama_quality_policy as dqp,
    drama_share_autoupdate,
    system_settings,
    task_drama_ops,
    tmdb_settings,
)
from app.services.ai_agent.tool_groups.tasks_workflows import _tool_list_drama_tasks
from app.services.library_episode_dedup import (
    ExistingEpisodeMeta,
    collect_library_existing_episodes,
    collect_library_existing_episodes_detailed,
)
from app.services.task_transfer_plan import plan_drama_task_transfer

UTC = timezone.utc


@pytest.fixture(autouse=True)
def _restore_global_quality_policy():
    yield
    with SessionLocal() as db:
        system_settings.update_drama_quality_policy(db, payload=dqp.default_drama_quality_policy())
        tmdb_settings.update_tmdb_setting(db, payload={"api_key": ""})
        db.commit()


class _FakeUpgradeAdapter:
    """支持真实转存、重命名、安全回收/软删除的隔离网盘适配器。"""

    def __init__(
        self,
        *,
        drive_type: str = "quark",
        account_name: str = "quark_s2_main",
        share_files: list[dict[str, Any]] | None = None,
        dest_files: list[dict[str, Any]] | None = None,
        save_returns_fids: list[str] | None = None,
        save_should_fail: bool = False,
        delete_semantics: str | None = None,
        supports_move: bool | None = None,
    ) -> None:
        self.DRIVE_TYPE = drive_type
        self.account_name = account_name
        self.nickname = account_name
        self.is_active = True
        self.savepath_fid: dict[str, str] = {"/": "0"}
        if delete_semantics is not None:
            self.delete_semantics = delete_semantics
        elif drive_type == "cloud189":
            self.delete_semantics = "permanent"
        elif drive_type == "xunlei":
            self.delete_semantics = "permanent"
        elif drive_type == "guangya":
            self.delete_semantics = "unknown"
        else:
            self.delete_semantics = "recycle"
        if supports_move is not None:
            self.supports_move = supports_move
        else:
            self.supports_move = drive_type in ("quark", "uc", "115", "aliyun", "123pan", "cloud189")
        self._share_files = list(share_files or [])
        self._dest_files = list(dest_files or [])
        self._save_returns_fids = save_returns_fids
        self._save_should_fail = save_should_fail
        self.saved_calls: list[dict[str, Any]] = []
        self.renamed_calls: list[tuple[str, str]] = []
        self.deleted_fids: list[str] = []
        self.moved_calls: list[tuple[list[str], str]] = []
        self._mkdir_seq = 100

    def init(self) -> bool:
        self.is_active = True
        return True

    def extract_url(self, url: str) -> tuple[str, str, str, str]:
        return "pwd_s2", "", "root_share", str(url or "")

    def get_stoken(self, pwd_id: str, passcode: str = "") -> dict[str, Any]:
        return {"status": 200, "code": 0, "data": {"stoken": f"tok_{pwd_id}"}}

    def get_detail(self, pwd_id: str, stoken: str, pdir_fid: str = "") -> dict[str, Any]:
        return {"status": 200, "code": 0, "data": {"list": list(self._share_files)}}

    def get_fids(self, paths: list[str]) -> list[dict[str, Any]]:
        out = []
        for p in paths:
            norm = "/" + str(p or "").strip().strip("/")
            fid = self.savepath_fid.get(norm)
            if fid:
                out.append({"file_path": p, "path": p, "fid": fid})
            elif norm.startswith("/媒体库") or norm.startswith("/转存目录"):
                out.append({"file_path": p, "path": p, "fid": "dest_dir_fid"})
        return out

    def mkdir(self, path: str) -> dict[str, Any]:
        self._mkdir_seq += 1
        fid = f"dir_{self._mkdir_seq}"
        norm = "/" + str(path or "").strip().strip("/")
        self.savepath_fid[norm] = fid
        return {"status": 200, "code": 0, "data": {"fid": fid}}

    def ls_dir(self, dir_fid: str, max_items: int = 0) -> dict[str, Any]:
        if dir_fid == "dest_dir_fid":
            return {"status": 200, "code": 0, "data": {"list": list(self._dest_files)}}
        return {"status": 200, "code": 0, "data": {"list": []}}

    def save_file(
        self,
        fid_list: list[str],
        fid_token_list: list[str],
        to_pdir_fid: str,
        pwd_id: str,
        stoken: str,
        file_names: list[str] | None = None,
    ) -> dict[str, Any]:
        self.saved_calls.append(
            {
                "fids": list(fid_list),
                "to_pdir_fid": to_pdir_fid,
                "file_names": list(file_names or []),
            }
        )
        if self._save_should_fail:
            return {"status": 500, "code": 500, "message": "模拟转存上游失败"}
        if self._save_returns_fids is not None:
            ret_fids = list(self._save_returns_fids)
        else:
            ret_fids = [f"new_saved_{i + 1}_{fid}" for i, fid in enumerate(fid_list)]
        return {
            "status": 200,
            "code": 0,
            "data": {"_sync": True, "save_as_top_fids": ret_fids},
        }

    def rename(self, fid: str, new_name: str) -> dict[str, Any]:
        self.renamed_calls.append((fid, new_name))
        return {"status": 200, "code": 0, "data": {"fid": fid}}

    def delete(self, fids: list[str]) -> dict[str, Any]:
        self.deleted_fids.extend(list(fids))
        return {"status": 200, "code": 0, "data": {"deleted": list(fids)}}

    def move_files(self, fids: list[str], dst_dir_fid: str) -> dict[str, Any]:
        self.moved_calls.append((list(fids), str(dst_dir_fid)))
        return {"status": 200, "code": 0, "data": {"moved": list(fids)}}


class _FakeAccountManager:
    def __init__(self, adapter: _FakeUpgradeAdapter) -> None:
        self._adapter = adapter

    def init_for_tasks(self, tasks: list[dict[str, Any]]) -> None:
        return None

    def get_default_adapter(self) -> _FakeUpgradeAdapter:
        return self._adapter

    def get_adapter_for_task(self, task_data: dict[str, Any], exclude: set[str] | None = None) -> _FakeUpgradeAdapter:
        return self._adapter


def _enable_global_upgrade_policy(
    db,
    *,
    old_file_action: str = "recycle",
    mode: str = "upgrade",
    cutoff_quality: str = "4k",
    upgrade_recent_days: int = 7,
    upgrade_cooldown_hours: int = 24,
    hdr_preference: str = "any",
) -> dict[str, Any]:
    cfg = dqp.default_drama_quality_policy()
    cfg["enabled"] = True
    cfg["scope"] = "all"
    cfg["defaults"]["mode"] = mode
    cfg["defaults"]["old_file_action"] = old_file_action
    cfg["defaults"]["cutoff_quality"] = cutoff_quality
    cfg["defaults"]["upgrade_recent_days"] = upgrade_recent_days
    cfg["defaults"]["upgrade_cooldown_hours"] = upgrade_cooldown_hours
    cfg["defaults"]["hdr_preference"] = hdr_preference
    cfg["profiles"]["tv"]["enabled"] = True
    cfg["profiles"]["tv"]["mode"] = mode
    cfg["profiles"]["tv"]["cutoff_quality"] = cutoff_quality
    cfg["profiles"]["tv"]["wait_max_hours"] = 0
    cfg["profiles"]["tv"]["wait_cutoff_time"] = ""
    cfg["profiles"]["movie"]["enabled"] = True
    cfg["profiles"]["movie"]["mode"] = mode
    cfg["profiles"]["movie"]["cutoff_quality"] = cutoff_quality
    return system_settings.update_drama_quality_policy(db, payload=cfg)


def test_stage2_four_guardrails_anti_fake_4k_cooldown_cutoff_and_recent_window():
    """PoC 1 & 2: 验证四道自动洗版安全护栏（防假 4K/未知体积/24h 冷却/Cutoff 封顶/超期老剧/入库时间未知）。"""
    now = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    cfg = dqp.default_drama_quality_policy()
    cfg["enabled"] = True
    cfg["scope"] = "all"
    cfg["profiles"]["tv"]["mode"] = "upgrade"
    cfg["profiles"]["tv"]["cutoff_quality"] = "4k"
    policy = dqp.resolve_effective_quality_policy(cfg, task_or_data={"tmdb_media_type": "tv", "extra": {}})
    state = dqp.normalize_quality_state(None)

    old_1080_3gb = ExistingEpisodeMeta(
        ep_key="S01E01",
        file_name="三体.S01E01.1080p.mkv",
        size=3 * 1024**3,
        resolution_rank=3,
        hdr_tag="sdr",
        full_path="/媒体库/剧集/三体/Season 1/三体.S01E01.1080p.mkv",
        fid="old_fid_1080",
        account_id=1,
        account_name="quark_main",
        drive_type="quark",
        ingested_at=now - timedelta(days=2),
        quality_label="1080p",
    )

    # 1a. 300MB 假 4K 绝不洗掉 3GB 真 1080p（低于 800MB 下限且低于 3GB * 1.25）
    dec_fake = dqp.evaluate_episode_quality_decision(
        "三体.S01E01.2160p.4K.mkv",
        file_size=300 * 1024**2,
        policy=policy,
        quality_state=state,
        now_utc=now,
        existing_in_library=True,
        existing_metas=[old_1080_3gb],
    )
    assert dec_fake.action == "skip_existing_quality_ok"
    assert dec_fake.replace_target is None

    # 1b. 3.1GB 4K（高于 800MB 下限但低于 3GB * 1.25 = 3.75GB）被体积比例护栏拦截
    dec_ratio = dqp.evaluate_episode_quality_decision(
        "三体.S01E01.2160p.4K.mkv",
        file_size=int(3.1 * 1024**3),
        policy=policy,
        quality_state=state,
        now_utc=now,
        existing_in_library=True,
        existing_metas=[old_1080_3gb],
    )
    assert dec_ratio.action == "skip_existing_quality_ok"

    # 1c. 未知体积 file_size=None 保守拒绝自动洗版（不得绕过防假 4K 护栏）
    dec_unknown_size = dqp.evaluate_episode_quality_decision(
        "三体.S01E01.2160p.4K.mkv",
        file_size=None,
        policy=policy,
        quality_state=state,
        now_utc=now,
        existing_in_library=True,
        existing_metas=[old_1080_3gb],
    )
    assert dec_unknown_size.action == "skip_existing_quality_ok"
    assert "体积未知" in dec_unknown_size.reason

    # 1d. 4GB 真 4K 放行洗版并返回 replace_target
    dec_real_4k = dqp.evaluate_episode_quality_decision(
        "三体.S01E01.2160p.4K.mkv",
        file_size=4 * 1024**3,
        policy=policy,
        quality_state=state,
        now_utc=now,
        existing_in_library=True,
        existing_metas=[old_1080_3gb],
    )
    assert dec_real_4k.action == "upgrade_replace"
    assert dec_real_4k.replace_target is not None
    assert dec_real_4k.replace_target.fid == "old_fid_1080"

    # 2a. 同集 24h 冷却防互洗
    dqp.record_upgraded_episode(
        state,
        "S01E01",
        from_quality="1080p",
        to_quality="4K",
        old_deleted=True,
        now_utc=now - timedelta(hours=6),
    )
    dec_cooldown = dqp.evaluate_episode_quality_decision(
        "三体.S01E01.2160p.4K.mkv",
        file_size=4 * 1024**3,
        policy=policy,
        quality_state=state,
        now_utc=now,
        existing_in_library=True,
        existing_metas=[old_1080_3gb],
    )
    assert dec_cooldown.action == "skip_existing_quality_ok"
    assert "冷却" in dec_cooldown.reason

    # 超过 24h 冷却后恢复放行
    dec_after_cd = dqp.evaluate_episode_quality_decision(
        "三体.S01E01.2160p.4K.mkv",
        file_size=4 * 1024**3,
        policy=policy,
        quality_state=state,
        now_utc=now + timedelta(hours=25),
        existing_in_library=True,
        existing_metas=[old_1080_3gb],
    )
    assert dec_after_cd.action == "upgrade_replace"

    # 2b. 已达 cutoff_quality (4K) 封顶不再洗版
    fresh_state = dqp.normalize_quality_state(None)
    old_4k_sdr = ExistingEpisodeMeta(
        ep_key="S01E01",
        file_name="三体.S01E01.2160p.mkv",
        size=4 * 1024**3,
        resolution_rank=4,
        hdr_tag="sdr",
        full_path="/媒体库/剧集/三体/Season 1/三体.S01E01.2160p.mkv",
        fid="old_fid_4k",
        account_id=1,
        account_name="quark_main",
        drive_type="quark",
        ingested_at=now - timedelta(days=1),
        quality_label="4K",
    )
    dec_cutoff = dqp.evaluate_episode_quality_decision(
        "三体.S01E01.2160p.HDR10.mkv",
        file_size=6 * 1024**3,
        policy=policy,
        quality_state=fresh_state,
        now_utc=now,
        existing_in_library=True,
        existing_metas=[old_4k_sdr],
    )
    assert dec_cutoff.action == "skip_existing_quality_ok"
    assert "封顶" in dec_cutoff.reason

    # 开启 prefer_hdr_dv 时同 4K 档 SDR -> HDR 允许洗版（且体积不可缩水）
    cfg_hdr = dqp.default_drama_quality_policy()
    cfg_hdr["enabled"] = True
    cfg_hdr["defaults"]["hdr_preference"] = "prefer_hdr_dv"
    cfg_hdr["profiles"]["tv"]["mode"] = "upgrade"
    policy_hdr = dqp.resolve_effective_quality_policy(cfg_hdr, task_or_data={"tmdb_media_type": "tv", "extra": {}})
    dec_hdr_shrink = dqp.evaluate_episode_quality_decision(
        "三体.S01E01.2160p.HDR10.mkv",
        file_size=3 * 1024**3,
        policy=policy_hdr,
        quality_state=fresh_state,
        now_utc=now,
        existing_in_library=True,
        existing_metas=[old_4k_sdr],
    )
    assert dec_hdr_shrink.action == "skip_existing_quality_ok"
    dec_hdr_ok = dqp.evaluate_episode_quality_decision(
        "三体.S01E01.2160p.HDR10.mkv",
        file_size=5 * 1024**3,
        policy=policy_hdr,
        quality_state=fresh_state,
        now_utc=now,
        existing_in_library=True,
        existing_metas=[old_4k_sdr],
    )
    assert dec_hdr_ok.action == "upgrade_replace"

    # 2c. 超 upgrade_recent_days（>7天老剧）不自动洗版；manual_full_upgrade=True 显式放行
    old_show_meta = ExistingEpisodeMeta(
        ep_key="S01E01",
        file_name="三体.S01E01.1080p.mkv",
        size=2 * 1024**3,
        resolution_rank=3,
        hdr_tag="sdr",
        full_path="/媒体库/剧集/三体/Season 1/三体.S01E01.1080p.mkv",
        fid="old_fid_aged",
        account_id=1,
        account_name="quark_main",
        drive_type="quark",
        ingested_at=now - timedelta(days=30),
        quality_label="1080p",
    )
    dec_aged = dqp.evaluate_episode_quality_decision(
        "三体.S01E01.2160p.mkv",
        file_size=4 * 1024**3,
        policy=policy,
        quality_state=fresh_state,
        now_utc=now,
        existing_in_library=True,
        existing_metas=[old_show_meta],
    )
    assert dec_aged.action == "skip_existing_quality_ok"
    dec_manual = dqp.evaluate_episode_quality_decision(
        "三体.S01E01.2160p.mkv",
        file_size=4 * 1024**3,
        policy=policy,
        quality_state=fresh_state,
        now_utc=now,
        existing_in_library=True,
        existing_metas=[old_show_meta],
        manual_full_upgrade=True,
    )
    assert dec_manual.action == "upgrade_replace"

    # 2d. ingested_at=None 保守不洗
    unknown_age_meta = ExistingEpisodeMeta(
        ep_key="S01E01",
        file_name="三体.S01E01.1080p.mkv",
        size=2 * 1024**3,
        resolution_rank=3,
        hdr_tag="sdr",
        full_path="/媒体库/剧集/三体/Season 1/三体.S01E01.1080p.mkv",
        fid="old_fid_none_ts",
        account_id=1,
        account_name="quark_main",
        drive_type="quark",
        ingested_at=None,
        quality_label="1080p",
    )
    dec_none_ts = dqp.evaluate_episode_quality_decision(
        "三体.S01E01.2160p.mkv",
        file_size=4 * 1024**3,
        policy=policy,
        quality_state=fresh_state,
        now_utc=now,
        existing_in_library=True,
        existing_metas=[unknown_age_meta],
    )
    assert dec_none_ts.action == "skip_existing_quality_ok"
    assert "入库时间未知" in dec_none_ts.reason


def test_stage2_collect_library_existing_episodes_detailed_exclusions_and_compat():
    """验证 collect_library_existing_episodes_detailed 排除 /_回收、/冗余、.trash、BDMV/VIDEO_TS 且保持旧接口 100% 兼容。"""
    now = datetime.now(UTC)
    with SessionLocal() as db:
        acc = DriveAccount(
            name="s2_collect_quark",
            drive_type="quark",
            cookie="mock_ck",
            enabled=True,
        )
        db.add(acc)
        db.flush()
        acc_id = int(acc.id)

        rows = [
            DriveAccountLsdirCache(
                account_id=acc_id,
                drive_type="quark",
                fid="fid_real_e01",
                full_path="/媒体库/剧集/深海迷航/Season 1/深海迷航.S01E01.1080p.mkv",
                name="深海迷航.S01E01.1080p.mkv",
                is_dir=False,
                size=2 * 1024**3,
                updated_at_remote=now - timedelta(hours=12),
            ),
            DriveAccountLsdirCache(
                account_id=acc_id,
                drive_type="quark",
                fid="fid_trash_e02",
                full_path="/_回收/2026-12-08/深海迷航/深海迷航.S01E02.1080p.mkv",
                name="深海迷航.S01E02.1080p.mkv",
                is_dir=False,
                size=2 * 1024**3,
                updated_at_remote=now - timedelta(hours=2),
            ),
            DriveAccountLsdirCache(
                account_id=acc_id,
                drive_type="quark",
                fid="fid_red_e03",
                full_path="/冗余/深海迷航/深海迷航.S01E03.1080p.mkv",
                name="深海迷航.S01E03.1080p.mkv",
                is_dir=False,
                size=2 * 1024**3,
                updated_at_remote=now - timedelta(hours=2),
            ),
            DriveAccountLsdirCache(
                account_id=acc_id,
                drive_type="quark",
                fid="fid_dottrash_e04",
                full_path="/媒体库/.trash/深海迷航.S01E04.1080p.mkv",
                name="深海迷航.S01E04.1080p.mkv",
                is_dir=False,
                size=2 * 1024**3,
                updated_at_remote=now - timedelta(hours=2),
            ),
            DriveAccountLsdirCache(
                account_id=acc_id,
                drive_type="quark",
                fid="fid_bdmv_e05",
                full_path="/媒体库/剧集/深海迷航/BDMV/STREAM/深海迷航.S01E05.1080p.m2ts",
                name="深海迷航.S01E05.1080p.m2ts",
                is_dir=False,
                size=2 * 1024**3,
                updated_at_remote=now - timedelta(hours=2),
            ),
            DriveAccountLsdirCache(
                account_id=acc_id,
                drive_type="quark",
                fid="fid_vts_e06",
                full_path="/媒体库/剧集/深海迷航/VIDEO_TS/深海迷航.S01E06.1080p.vob",
                name="深海迷航.S01E06.1080p.vob",
                is_dir=False,
                size=2 * 1024**3,
                updated_at_remote=now - timedelta(hours=2),
            ),
        ]
        db.add_all(rows)
        db.commit()

        legacy_keys = collect_library_existing_episodes(
            db,
            account_name="s2_collect_quark",
            taskname="深海迷航",
            media_type="tv",
        )
        assert ("se", "1", "1", "", "") in legacy_keys

        detailed = collect_library_existing_episodes_detailed(
            db,
            account_name="s2_collect_quark",
            taskname="深海迷航",
            media_type="tv",
        )
        assert list(detailed.keys()) == ["S01E01"]
        meta = detailed["S01E01"][0]
        assert meta.fid == "fid_real_e01"
        assert meta.account_id == acc_id
        assert meta.account_name == "s2_collect_quark"
        assert meta.drive_type == "quark"
        assert meta.resolution_rank == 3
        assert meta.size == 2 * 1024**3
        assert meta.ingested_at is not None


def test_stage2_e2e_safe_recycle_landing_check_and_failure_safety():
    """PoC 3: 真实隔离库洗版闭环：先验证新文件落地再安全移旧入回收站；转存失败绝不删旧；同 fid 防自删；跨账号不删旧；暂存目录不提前删旧。"""
    now = datetime.now(UTC)

    with SessionLocal() as db:
        _enable_global_upgrade_policy(db, old_file_action="recycle", mode="upgrade")
        acc_a = DriveAccount(name="s2_quark_a", drive_type="quark", cookie="ck_a", enabled=True)
        acc_b = DriveAccount(name="s2_quark_b", drive_type="quark", cookie="ck_b", enabled=True)
        db.add_all([acc_a, acc_b])
        db.flush()
        acc_a_id = int(acc_a.id)
        acc_b_id = int(acc_b.id)

        # 库内旧 1080p 文件（2GB，2天前入库）
        old_path = "/媒体库/剧集/风起陇西/Season 1/风起陇西.S01E01.1080p.mkv"
        db.add(
            DriveAccountLsdirCache(
                account_id=acc_a_id,
                drive_type="quark",
                fid="old_1080_fid",
                full_path=old_path,
                name="风起陇西.S01E01.1080p.mkv",
                is_dir=False,
                size=2 * 1024**3,
                updated_at_remote=now - timedelta(days=2),
            )
        )
        task = Task(
            task_uid="s2_upgrade_ok_uid",
            taskname="风起陇西",
            task_type="drama",
            shareurl="https://pan.quark.cn/s/s2upgradeok",
            savepath="/媒体库/剧集/风起陇西/Season 1",
            account_name="s2_quark_a",
            tmdb_id=99001,
            tmdb_media_type="tv",
            enabled=True,
            extra_json=json.dumps({}, ensure_ascii=False),
        )
        db.add(task)
        db.commit()
        task_id = int(task.id)

    share_4k = [
        {
            "fid": "share_4k_fid",
            "share_fid_token": "tok_4k",
            "file_name": "风起陇西.S01E01.2160p.4K.mkv",
            "size": 4 * 1024**3,
            "dir": False,
        }
    ]

    # 3a. 新文件转存失败时绝不删旧！
    adapter_fail = _FakeUpgradeAdapter(
        drive_type="quark",
        account_name="s2_quark_a",
        share_files=share_4k,
        save_should_fail=True,
    )
    with SessionLocal() as db:
        t_row = db.get(Task, task_id)
        db.expunge(t_row)
    exec_fail = TaskExecutor(None).run_task(
        t_row,
        account_manager=_FakeAccountManager(adapter_fail),
        persist_execution=True,
        audit_enabled=False,
        quality_now_utc=now,
    )
    assert exec_fail.status == "failed"
    assert adapter_fail.deleted_fids == []
    with SessionLocal() as db:
        still_there = db.execute(
            select(DriveAccountLsdirCache).where(DriveAccountLsdirCache.fid == "old_1080_fid")
        ).scalars().first()
        assert still_there is not None

    # 3b. 同 fid 返回（模拟异常驱动回传旧 fid）触发防自删拦截，绝不删除！
    adapter_same_fid = _FakeUpgradeAdapter(
        drive_type="quark",
        account_name="s2_quark_a",
        share_files=share_4k,
        save_returns_fids=["old_1080_fid"],
    )
    with SessionLocal() as db:
        t_row = db.get(Task, task_id)
        db.expunge(t_row)
    exec_same = TaskExecutor(None).run_task(
        t_row,
        account_manager=_FakeAccountManager(adapter_same_fid),
        persist_execution=True,
        audit_enabled=False,
        quality_now_utc=now,
    )
    assert exec_same.status == "success"
    assert adapter_same_fid.deleted_fids == []
    assert "防误删刚落盘新文件" in (exec_same.run_log or "")

    # 3c. 暂存目录分流：savepath 为 /转存目录/... 时，不提前删媒体库旧文件！
    with SessionLocal() as db:
        task_staging = Task(
            task_uid="s2_upgrade_staging_uid",
            taskname="风起陇西",
            task_type="drama",
            shareurl="https://pan.quark.cn/s/s2upgradestaging",
            savepath="/转存目录/风起陇西",
            account_name="s2_quark_a",
            tmdb_id=99001,
            tmdb_media_type="tv",
            enabled=True,
            extra_json=json.dumps({}, ensure_ascii=False),
        )
        db.add(task_staging)
        db.commit()
        db.refresh(task_staging)
        db.expunge(task_staging)
    adapter_staging = _FakeUpgradeAdapter(
        drive_type="quark",
        account_name="s2_quark_a",
        share_files=share_4k,
    )
    exec_staging = TaskExecutor(None).run_task(
        task_staging,
        account_manager=_FakeAccountManager(adapter_staging),
        persist_execution=True,
        audit_enabled=False,
        quality_now_utc=now,
    )
    assert exec_staging.status == "success"
    assert len(adapter_staging.saved_calls) == 1
    assert adapter_staging.deleted_fids == []
    assert "暂存目录" in (exec_staging.run_log or "")

    # 3d. 跨账号保护：旧文件归属账号 A，当前任务在账号 B 运行 -> 严禁拿 B 适配器删 A 的 fid！
    with SessionLocal() as db:
        task_cross = Task(
            task_uid="s2_upgrade_cross_uid",
            taskname="风起陇西",
            task_type="drama",
            shareurl="https://pan.quark.cn/s/s2upgradecross",
            savepath="/媒体库/剧集/风起陇西/Season 1",
            account_name="s2_quark_b",
            tmdb_id=99001,
            tmdb_media_type="tv",
            enabled=True,
            extra_json=json.dumps({"preferred_accounts": ["s2_quark_a", "s2_quark_b"]}, ensure_ascii=False),
        )
        db.add(task_cross)
        db.commit()
        db.refresh(task_cross)
        db.expunge(task_cross)
    adapter_cross = _FakeUpgradeAdapter(
        drive_type="quark",
        account_name="s2_quark_b",
        share_files=share_4k,
    )
    exec_cross = TaskExecutor(None).run_task(
        task_cross,
        account_manager=_FakeAccountManager(adapter_cross),
        persist_execution=True,
        audit_enabled=False,
        quality_now_utc=now,
    )
    assert exec_cross.status == "success"
    assert len(adapter_cross.saved_calls) == 1
    assert adapter_cross.deleted_fids == []
    assert "跨账号保护" in (exec_cross.run_log or "")

    # 3e. 正常直存媒体库闭环：新文件落地校验通过 -> 走 trash_drive_files(permanent=False) 移旧入回收站并写 upgraded_episodes + 清 lsdir_cache
    adapter_ok = _FakeUpgradeAdapter(
        drive_type="quark",
        account_name="s2_quark_a",
        share_files=share_4k,
    )
    with SessionLocal() as db:
        t_row = db.get(Task, task_id)
        db.expunge(t_row)
    exec_ok = TaskExecutor(None).run_task(
        t_row,
        account_manager=_FakeAccountManager(adapter_ok),
        persist_execution=True,
        audit_enabled=False,
        quality_now_utc=now,
    )
    assert exec_ok.status == "success"
    assert "洗版升级 1 项" in (exec_ok.message or "")
    assert len(adapter_ok.saved_calls) == 1
    assert adapter_ok.deleted_fids == ["old_1080_fid"]

    with SessionLocal() as db:
        # lsdir_cache 旧记录已清理
        old_cache = db.execute(
            select(DriveAccountLsdirCache).where(
                DriveAccountLsdirCache.account_id == acc_a_id,
                DriveAccountLsdirCache.fid == "old_1080_fid",
            )
        ).scalars().first()
        assert old_cache is None
        # Task.extra_json.quality_state.upgraded_episodes 已落库
        refreshed = db.get(Task, task_id)
        extra_saved = json.loads(refreshed.extra_json or "{}")
        up_ep = extra_saved.get("quality_state", {}).get("upgraded_episodes", {}).get("S01E01")
        assert isinstance(up_ep, dict)
        assert up_ep["from"] == "1080p"
        assert up_ep["to"] == "4K"
        assert up_ep["old_deleted"] is True


def test_stage2_xunlei_guangya_block_physical_delete_and_keep_policy_and_cloud189_soft_delete():
    """PoC 4: 迅雷/光鸭严格前置阻断物理强删；old_file_action='keep' 保留旧文件；天翼云盘走 /_回收 隔离区软删除。"""
    now = datetime.now(UTC)
    share_4k = [
        {
            "fid": "share_4k_x",
            "share_fid_token": "tok_4k_x",
            "file_name": "漫长的季节.S01E02.2160p.4K.mkv",
            "size": 4 * 1024**3,
            "dir": False,
        }
    ]

    # 4a. 迅雷 & 光鸭：绝对不能调用 adapter.delete！
    for drv in ("xunlei", "guangya"):
        acc_name = f"s2_{drv}_acc"
        with SessionLocal() as db:
            _enable_global_upgrade_policy(db, old_file_action="recycle", mode="upgrade")
            acc = DriveAccount(name=acc_name, drive_type=drv, cookie="ck", enabled=True)
            db.add(acc)
            db.flush()
            db.add(
                DriveAccountLsdirCache(
                    account_id=int(acc.id),
                    drive_type=drv,
                    fid=f"old_{drv}_fid",
                    full_path="/媒体库/剧集/漫长的季节/Season 1/漫长的季节.S01E02.1080p.mkv",
                    name="漫长的季节.S01E02.1080p.mkv",
                    is_dir=False,
                    size=2 * 1024**3,
                    updated_at_remote=now - timedelta(days=1),
                )
            )
            task = Task(
                task_uid=f"s2_{drv}_uid",
                taskname="漫长的季节",
                task_type="drama",
                shareurl="https://pan.quark.cn/s/s2unsafe",
                savepath="/媒体库/剧集/漫长的季节/Season 1",
                account_name=acc_name,
                tmdb_id=99002,
                tmdb_media_type="tv",
                enabled=True,
                extra_json=json.dumps({}, ensure_ascii=False),
            )
            db.add(task)
            db.commit()
            db.refresh(task)
            db.expunge(task)

        adapter_unsafe = _FakeUpgradeAdapter(drive_type=drv, account_name=acc_name, share_files=share_4k)
        res = TaskExecutor(None).run_task(
            task,
            account_manager=_FakeAccountManager(adapter_unsafe),
            persist_execution=True,
            audit_enabled=False,
            quality_now_utc=now,
        )
        assert res.status == "success"
        assert len(adapter_unsafe.saved_calls) == 1
        assert adapter_unsafe.deleted_fids == []
        assert adapter_unsafe.moved_calls == []
        assert "阻断物理强删" in (res.run_log or "")

    # 4b. old_file_action="keep"：即使是夸克也保留旧文件不删
    with SessionLocal() as db:
        _enable_global_upgrade_policy(db, old_file_action="keep", mode="upgrade")
        acc_keep = DriveAccount(name="s2_keep_quark", drive_type="quark", cookie="ck", enabled=True)
        db.add(acc_keep)
        db.flush()
        db.add(
            DriveAccountLsdirCache(
                account_id=int(acc_keep.id),
                drive_type="quark",
                fid="old_keep_fid",
                full_path="/媒体库/剧集/漫长的季节/Season 1/漫长的季节.S01E02.1080p.mkv",
                name="漫长的季节.S01E02.1080p.mkv",
                is_dir=False,
                size=2 * 1024**3,
                updated_at_remote=now - timedelta(days=1),
            )
        )
        task_keep = Task(
            task_uid="s2_keep_uid",
            taskname="漫长的季节",
            task_type="drama",
            shareurl="https://pan.quark.cn/s/s2keep",
            savepath="/媒体库/剧集/漫长的季节/Season 1",
            account_name="s2_keep_quark",
            tmdb_id=99002,
            tmdb_media_type="tv",
            enabled=True,
            extra_json=json.dumps({}, ensure_ascii=False),
        )
        db.add(task_keep)
        db.commit()
        db.refresh(task_keep)
        db.expunge(task_keep)
    adapter_keep = _FakeUpgradeAdapter(drive_type="quark", account_name="s2_keep_quark", share_files=share_4k)
    res_keep = TaskExecutor(None).run_task(
        task_keep,
        account_manager=_FakeAccountManager(adapter_keep),
        persist_execution=True,
        audit_enabled=False,
        quality_now_utc=now,
    )
    assert res_keep.status == "success"
    assert len(adapter_keep.saved_calls) == 1
    assert adapter_keep.deleted_fids == []

    # 4c. 天翼云盘 (cloud189)：不调物理 delete，而是走 /_回收 软删隔离区 move_files + SoftDeleteItem 台账
    with SessionLocal() as db:
        _enable_global_upgrade_policy(db, old_file_action="recycle", mode="upgrade")
        acc_189 = DriveAccount(name="s2_189_acc", drive_type="cloud189", cookie="ck", enabled=True)
        db.add(acc_189)
        db.flush()
        acc_189_id = int(acc_189.id)
        db.add(
            DriveAccountLsdirCache(
                account_id=acc_189_id,
                drive_type="cloud189",
                fid="old_189_fid",
                full_path="/媒体库/剧集/漫长的季节/Season 1/漫长的季节.S01E02.1080p.mkv",
                name="漫长的季节.S01E02.1080p.mkv",
                is_dir=False,
                size=2 * 1024**3,
                updated_at_remote=now - timedelta(days=1),
            )
        )
        task_189 = Task(
            task_uid="s2_189_uid",
            taskname="漫长的季节",
            task_type="drama",
            shareurl="https://cloud.189.cn/t/s2softdel",
            savepath="/媒体库/剧集/漫长的季节/Season 1",
            account_name="s2_189_acc",
            tmdb_id=99002,
            tmdb_media_type="tv",
            enabled=True,
            extra_json=json.dumps({}, ensure_ascii=False),
        )
        db.add(task_189)
        db.commit()
        db.refresh(task_189)
        db.expunge(task_189)
    adapter_189 = _FakeUpgradeAdapter(drive_type="cloud189", account_name="s2_189_acc", share_files=share_4k)
    res_189 = TaskExecutor(None).run_task(
        task_189,
        account_manager=_FakeAccountManager(adapter_189),
        persist_execution=True,
        audit_enabled=False,
        quality_now_utc=now,
    )
    assert res_189.status == "success"
    assert adapter_189.deleted_fids == []
    assert len(adapter_189.moved_calls) == 1
    assert adapter_189.moved_calls[0][0] == ["old_189_fid"]
    with SessionLocal() as db:
        sd_row = db.execute(
            select(SoftDeleteItem).where(SoftDeleteItem.account_id == acc_189_id, SoftDeleteItem.fid == "old_189_fid")
        ).scalars().first()
        assert sd_row is not None
        assert sd_row.dst_path.startswith("/_回收/")


def test_stage2_transfer_plan_upgrade_autoupdate_recheck_and_observability(monkeypatch):
    """PoC 5: plan_drama_task_transfer 只读输出 upgrade_replace + upgrade_count；drama_share_autoupdate 追平后因 pending/近48h未达标持续复查；progress_summary 与 AI tools 观测字段透出。"""
    now = datetime.now(UTC)

    with SessionLocal() as db:
        _enable_global_upgrade_policy(db, old_file_action="recycle", mode="wait_then_upgrade", cutoff_quality="4k")
        acc = DriveAccount(name="s2_obs_quark", drive_type="quark", cookie="ck", enabled=True)
        db.add(acc)
        db.flush()
        acc_id = int(acc.id)

        # 库内已有近 12h 入库的 1080p 第 1 集（2GB）
        db.add(
            DriveAccountLsdirCache(
                account_id=acc_id,
                drive_type="quark",
                fid="obs_old_e01",
                full_path="/媒体库/剧集/繁花/Season 1/繁花.S01E01.1080p.mkv",
                name="繁花.S01E01.1080p.mkv",
                is_dir=False,
                size=2 * 1024**3,
                updated_at_remote=now - timedelta(hours=12),
            )
        )
        # TMDB 配置与缓存显示已播至 S01E01（集数已追平）
        tmdb_settings.update_tmdb_setting(db, payload={"api_key": "s2_dummy_tmdb_key"})
        db.add(
            TMDBMediaCache(
                media_type="tv",
                tmdb_id=99003,
                language="zh-CN",
                poster_language="zh-CN",
                expires_at=(now + timedelta(days=7)).replace(tzinfo=None),
                payload_json=json.dumps(
                    {
                        "id": 99003,
                        "name": "繁花",
                        "status": "Returning Series",
                        "number_of_episodes": 1,
                        "last_episode_to_air": {"season_number": 1, "episode_number": 1},
                        "seasons": [{"season_number": 1, "episode_count": 1}],
                        "genres": [{"id": 18, "name": "剧情"}],
                    },
                    ensure_ascii=False,
                ),
            )
        )
        task_obs = Task(
            task_uid="s2_obs_uid",
            taskname="繁花",
            task_type="drama",
            shareurl="https://pan.quark.cn/s/s2obs",
            savepath="/媒体库/剧集/繁花/Season 1",
            account_name="s2_obs_quark",
            tmdb_id=99003,
            tmdb_media_type="tv",
            enabled=True,
            extra_json=json.dumps(
                {
                    "auto_search": {
                        "enabled": True,
                        "trigger": "when_outdated",
                        "min_interval_minutes": 180,
                        "last_auto_search_at": (now - timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    },
                    "quality_state": {
                        "pending_episodes": {
                            "S01E02": {
                                "first_seen_at": (now - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                                "deadline_at": (now + timedelta(hours=4)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                                "best_seen_quality": "1080p",
                                "best_seen_size": 1500 * 1024**2,
                                "best_seen_name": "繁花.S01E02.1080p.mkv",
                            }
                        },
                        "upgraded_episodes": {
                            "S01E01": {"at": (now - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ"), "from": "720p", "to": "1080p"}
                        },
                        "miss_high_streak": 0,
                        "high_quality_unavailable_hint": False,
                    },
                },
                ensure_ascii=False,
            ),
        )
        db.add(task_obs)
        db.flush()
        # 快照已记录 S01E01，确保 _is_drama_task_caught_up_with_tmdb 判为追平
        db.add(
            TaskSavepathSnapshot(
                task_uid="s2_obs_uid",
                drive_account_id=acc_id,
                savepath="/媒体库/剧集/繁花/Season 1",
                file_count=1,
                files_json=json.dumps([{"file_name": "繁花.S01E01.1080p.mkv", "dir": False}], ensure_ascii=False),
                saved_latest_season=1,
                saved_latest_episode=1,
                saved_latest_name="繁花.S01E01.1080p.mkv",
            )
        )
        db.commit()
        task_obs_id = int(task_obs.id)

        # 5a. plan_drama_task_transfer 只读输出 upgrade_replace + upgrade_count=1
        plan_adapter = _FakeUpgradeAdapter(
            drive_type="quark",
            account_name="s2_obs_quark",
            share_files=[
                {
                    "fid": "plan_4k_e01",
                    "share_fid_token": "tok_p4k",
                    "file_name": "繁花.S01E01.2160p.4K.mkv",
                    "size": 4 * 1024**3,
                    "dir": False,
                },
                {
                    "fid": "plan_fake_4k_e01",
                    "share_fid_token": "tok_pfake",
                    "file_name": "繁花.S01E01.4K.mini.mkv",
                    "size": 250 * 1024**2,
                    "dir": False,
                },
            ],
        )
        plan_res = plan_drama_task_transfer(
            db,
            task_obs,
            adapter_override=plan_adapter,
            dest_file_names_override=[],
            now_utc=now,
        )
        assert plan_res["dry_run"] is True
        assert plan_res["upgrade_count"] == 1
        assert plan_res["transfer_count"] == 1
        assert plan_res["items_to_transfer"][0]["action"] == "upgrade_replace"
        assert plan_res["items_to_transfer"][0]["replace_old_name"] == "繁花.S01E01.1080p.mkv"
        assert plan_res["items_to_transfer"][0]["replace_old_quality"] == "1080p"
        assert plan_adapter.saved_calls == []
        assert plan_adapter.deleted_fids == []

        # 5b. drama_share_autoupdate：集数已追平 TMDB，但存在 pending_episodes / 近 48h 未达标集数，必须继续复查不跳过
        rechecked_ids: list[int] = []

        def _fake_resolve(rdb, t_obj, *, respect_toggle=True, trigger="scheduler", quality_recheck=False, **kwargs):
            rechecked_ids.append(int(t_obj.id))
            assert quality_recheck is True
            return {"checked": True, "updated": False, "reason": "no_better_candidate"}

        monkeypatch.setattr(drama_share_autoupdate, "resolve_drama_shareurl_update", _fake_resolve)
        batch_res = drama_share_autoupdate.run_auto_search_drama_tasks(db, now_utc=now)
        assert task_obs_id in rechecked_ids
        assert batch_res["quality_rechecked"] >= 1

        # 清空 pending_episodes，但保留近 12h 入库未达 4K cutoff 的 1080p：仍不得跳过复查
        t_reload = db.get(Task, task_obs_id)
        ex_no_pending = json.loads(t_reload.extra_json or "{}")
        saved_pending_backup = dict(ex_no_pending["quality_state"]["pending_episodes"])
        ex_no_pending["quality_state"]["pending_episodes"] = {}
        ex_no_pending["auto_search"]["last_auto_search_at"] = (now - timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
        t_reload.extra_json = json.dumps(ex_no_pending, ensure_ascii=False)
        db.commit()

        rechecked_ids.clear()
        batch_under_cutoff = drama_share_autoupdate.run_auto_search_drama_tasks(db, now_utc=now)
        assert task_obs_id in rechecked_ids
        assert batch_under_cutoff["quality_rechecked"] >= 1

        # 恢复 pending 并设置 high_quality_unavailable_hint=True：3 小时内进入 12h 降频冷却，不再刷源
        t_reload = db.get(Task, task_obs_id)
        ex_hint = json.loads(t_reload.extra_json or "{}")
        ex_hint["quality_state"]["pending_episodes"] = saved_pending_backup
        ex_hint["quality_state"]["high_quality_unavailable_hint"] = True
        ex_hint["auto_search"]["last_auto_search_at"] = (now - timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
        t_reload.extra_json = json.dumps(ex_hint, ensure_ascii=False)
        db.commit()

        rechecked_ids.clear()
        batch_hint = drama_share_autoupdate.run_auto_search_drama_tasks(db, now_utc=now)
        assert task_obs_id not in rechecked_ids
        assert batch_hint["skipped_cooldown"] >= 1

        # 5c. build_drama_progress_summary 与 AI tool list_drama_tasks 观测字段
        prog_summary = task_drama_ops.build_drama_progress_summary(db)
        assert prog_summary["summary"]["quality_waiting_tasks"] >= 1
        obs_item = next(x for x in prog_summary["items"] if x["id"] == task_obs_id)
        assert obs_item["quality_mode"] == "wait_then_upgrade"
        assert obs_item["pending_wait_count"] == 1
        assert obs_item["upgraded_count"] == 1
        assert obs_item["high_quality_unavailable_hint"] is True

        ai_res = _tool_list_drama_tasks(db, SimpleNamespace(user=None, permissions=set()), {})
        assert ai_res["ok"] is True
        assert ai_res["quality_waiting_tasks"] >= 1
        ai_item = next(x for x in ai_res["tasks"] if x["id"] == task_obs_id)
        assert ai_item["quality_mode"] == "wait_then_upgrade"
        assert ai_item["pending_wait_count"] == 1
        assert ai_item["upgraded_count"] == 1
        assert ai_item["high_quality_unavailable_hint"] is True


def test_stage2_same_target_name_deferred_rename_after_safe_recycle():
    """PoC 6: 正则/TMDB 规范重命名目标名与库内旧文件同名时，必须先落地新文件 -> 移旧入回收站 -> 再重命名新文件（严禁删新或覆盖旧）。"""
    now = datetime.now(UTC)
    with SessionLocal() as db:
        _enable_global_upgrade_policy(db, old_file_action="recycle", mode="upgrade")
        acc = DriveAccount(name="s2_rename_quark", drive_type="quark", cookie="ck", enabled=True)
        db.add(acc)
        db.flush()
        acc_id = int(acc.id)
        db.add(
            DriveAccountLsdirCache(
                account_id=acc_id,
                drive_type="quark",
                fid="old_same_name_fid",
                full_path="/媒体库/剧集/狂飙/Season 1/狂飙.S01E01.mkv",
                name="狂飙.S01E01.mkv",
                is_dir=False,
                size=1800 * 1024**2,
                updated_at_remote=now - timedelta(hours=10),
            )
        )
        task = Task(
            task_uid="s2_rename_uid",
            taskname="狂飙",
            task_type="drama",
            shareurl="https://pan.quark.cn/s/s2rename",
            savepath="/媒体库/剧集/狂飙/Season 1",
            pattern=r".*(S\d+E\d+).*\.mkv$",
            replace=r"狂飙.\1.mkv",
            account_name="s2_rename_quark",
            tmdb_id=99004,
            tmdb_media_type="tv",
            enabled=True,
            extra_json=json.dumps({}, ensure_ascii=False),
        )
        db.add(task)
        db.commit()
        db.refresh(task)
        db.expunge(task)

    op_log: list[str] = []

    class _OrderedAdapter(_FakeUpgradeAdapter):
        def save_file(self, *args, **kwargs):
            op_log.append("save")
            return super().save_file(*args, **kwargs)

        def delete(self, fids):
            op_log.append(f"delete:{','.join(fids)}")
            return super().delete(fids)

        def rename(self, fid, new_name):
            op_log.append(f"rename:{fid}->{new_name}")
            return super().rename(fid, new_name)

    adapter = _OrderedAdapter(
        drive_type="quark",
        account_name="s2_rename_quark",
        share_files=[
            {
                "fid": "share_4k_kb",
                "share_fid_token": "tok_kb",
                "file_name": "狂飙.S01E01.2160p.4K.mkv",
                "size": 4 * 1024**3,
                "dir": False,
            }
        ],
        dest_files=[{"fid": "old_same_name_fid", "file_name": "狂飙.S01E01.mkv", "dir": False}],
    )
    res = TaskExecutor(None).run_task(
        task,
        account_manager=_FakeAccountManager(adapter),
        persist_execution=True,
        audit_enabled=False,
        quality_now_utc=now,
    )
    assert res.status == "success"
    # 严格验证执行顺序：save -> delete(旧 fid) -> rename(新 fid -> 狂飙.S01E01.mkv)
    assert op_log == [
        "save",
        "delete:old_same_name_fid",
        "rename:new_saved_1_share_4k_kb->狂飙.S01E01.mkv",
    ]


def test_stage2_r_s2_f1_unknown_old_protection_and_s2_f4_cutoff_hdr():
    """Stage 2-R [S2-F1 + S2-F4]: 保护无分辨率标签旧文件不被 720p/1080p 反洗；cutoff < 4K 严禁越顶再洗 4K HDR。"""
    now = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    cfg = dqp.default_drama_quality_policy()
    cfg["enabled"] = True
    cfg["scope"] = "all"
    cfg["defaults"]["hdr_preference"] = "prefer_hdr_dv"
    cfg["profiles"]["tv"]["mode"] = "upgrade"
    cfg["profiles"]["tv"]["cutoff_quality"] = "4k"
    policy_tv = dqp.resolve_effective_quality_policy(cfg, task_or_data={"tmdb_media_type": "tv", "extra": {}})
    state = dqp.normalize_quality_state(None)

    def _unknown_old(size: int | None) -> ExistingEpisodeMeta:
        return ExistingEpisodeMeta(
            ep_key="S01E05",
            file_name="三体.S01E05.mkv",
            size=size,
            resolution_rank=1,
            hdr_tag="sdr",
            full_path="/媒体库/剧集/三体/Season 1/三体.S01E05.mkv",
            fid="old_unknown_fid",
            account_id=1,
            account_name="quark_main",
            drive_type="quark",
            ingested_at=now - timedelta(days=1),
            quality_label="unknown",
        )

    # S2-F1(a): 严禁用 720p 洗掉 unknown 旧文件（即便旧文件仅 300MB、720p 有 900MB）
    dec_720 = dqp.evaluate_episode_quality_decision(
        "三体.S01E05.720p.mkv",
        file_size=900 * 1024**2,
        policy=policy_tv,
        quality_state=state,
        now_utc=now,
        existing_in_library=True,
        existing_metas=[_unknown_old(300 * 1024**2)],
    )
    assert dec_720.action == "skip_existing_quality_ok"

    # S2-F1(b): unknown 且 old_size 未知/0 时保守拒绝洗版（连 4K 也不删旧）
    for bad_old_size in (None, 0):
        dec_both_unknown = dqp.evaluate_episode_quality_decision(
            "三体.S01E05.2160p.4K.mkv",
            file_size=4 * 1024**3,
            policy=policy_tv,
            quality_state=state,
            now_utc=now,
            existing_in_library=True,
            existing_metas=[_unknown_old(bad_old_size)],
        )
        assert dec_both_unknown.action == "skip_existing_quality_ok"

    # S2-F1(c): unknown 旧文件体积已达 4K 下限（如 1600 MiB），禁止被 1080p 反洗，但允许 4K 且达比例升级
    big_unknown = _unknown_old(1600 * 1024**2)
    dec_1080_against_big = dqp.evaluate_episode_quality_decision(
        "三体.S01E05.1080p.mkv",
        file_size=2500 * 1024**2,
        policy=policy_tv,
        quality_state=state,
        now_utc=now,
        existing_in_library=True,
        existing_metas=[big_unknown],
    )
    assert dec_1080_against_big.action == "skip_existing_quality_ok"

    dec_4k_against_big = dqp.evaluate_episode_quality_decision(
        "三体.S01E05.2160p.4K.mkv",
        file_size=3000 * 1024**2,
        policy=policy_tv,
        quality_state=state,
        now_utc=now,
        existing_in_library=True,
        existing_metas=[big_unknown],
    )
    assert dec_4k_against_big.action == "upgrade_replace"

    # 小体积 unknown 旧文件（400 MiB < 800 MiB 4K 下限）允许真 1080p（1500 MiB）升级
    dec_1080_against_small = dqp.evaluate_episode_quality_decision(
        "三体.S01E05.1080p.mkv",
        file_size=1500 * 1024**2,
        policy=policy_tv,
        quality_state=state,
        now_utc=now,
        existing_in_library=True,
        existing_metas=[_unknown_old(400 * 1024**2)],
    )
    assert dec_1080_against_small.action == "upgrade_replace"

    # S2-F4: cutoff_quality="1080p"/"720p" + prefer_hdr_dv 时，绝不越过封顶把 4K SDR 洗成 4K HDR
    old_4k_sdr = ExistingEpisodeMeta(
        ep_key="S01E05",
        file_name="三体.S01E05.2160p.mkv",
        size=4 * 1024**3,
        resolution_rank=4,
        hdr_tag="sdr",
        full_path="/媒体库/剧集/三体/Season 1/三体.S01E05.2160p.mkv",
        fid="old_4k_sdr_fid",
        account_id=1,
        account_name="quark_main",
        drive_type="quark",
        ingested_at=now - timedelta(days=1),
        quality_label="4K",
    )
    for low_cutoff in ("1080p", "720p"):
        cfg_low = dqp.default_drama_quality_policy()
        cfg_low["enabled"] = True
        cfg_low["defaults"]["hdr_preference"] = "prefer_hdr_dv"
        cfg_low["profiles"]["tv"]["mode"] = "upgrade"
        cfg_low["profiles"]["tv"]["cutoff_quality"] = low_cutoff
        pol_low = dqp.resolve_effective_quality_policy(cfg_low, task_or_data={"tmdb_media_type": "tv", "extra": {}})
        dec_over = dqp.evaluate_episode_quality_decision(
            "三体.S01E05.2160p.HDR10.mkv",
            file_size=6 * 1024**3,
            policy=pol_low,
            quality_state=state,
            now_utc=now,
            existing_in_library=True,
            existing_metas=[old_4k_sdr],
        )
        assert dec_over.action == "skip_existing_quality_ok"
        assert "封顶" in dec_over.reason


def test_stage2_r_s2_f2_monitor_record_cross_account_path_fid_and_local_isolation(tmp_path):
    """Stage 2-R [S2-F2]: 跨账号整理置空目标 fid；路径型 fid 取目标路径；指定云盘账号时忽略 local 监控记录。"""
    now = datetime.now(UTC)
    local_file = tmp_path / "雪中悍刀行.S01E03.1080p.mkv"
    local_file.write_bytes(b"fake_video_bytes")

    with SessionLocal() as db:
        acc_src = DriveAccount(name="s2r_src_quark", drive_type="quark", cookie="ck1", enabled=True)
        acc_dst = DriveAccount(name="s2r_dst_quark", drive_type="quark", cookie="ck2", enabled=True)
        acc_bd = DriveAccount(name="s2r_baidu_acc", drive_type="baidu", cookie="ck3", enabled=True)
        db.add_all([acc_src, acc_dst, acc_bd])
        db.flush()

        src_cross = MonitorSource(name="src_cross", source_type="account", account_name="s2r_src_quark", dir_path="/转存目录")
        src_bd = MonitorSource(name="src_bd", source_type="account", account_name="s2r_baidu_acc", dir_path="/转存目录")
        src_local = MonitorSource(name="src_local", source_type="local", account_name="", dir_path=str(tmp_path))
        db.add_all([src_cross, src_bd, src_local])
        db.flush()

        # 1. 跨账号整理：源账号 s2r_src_quark -> 目标账号 s2r_dst_quark，rec.fid 属源账号，必须置空 ""
        db.add(
            MonitorFileRecord(
                source_id=int(src_cross.id),
                fid="source_account_only_fid_999",
                name="雪中悍刀行.S01E01.1080p.mkv",
                rel_path="雪中悍刀行.S01E01.1080p.mkv",
                size=2 * 1024**3,
                status="applied",
                dest_path="/媒体库/剧集/雪中悍刀行/Season 1/雪中悍刀行.S01E01.1080p.mkv",
                identified_json=json.dumps({"title": "雪中悍刀行", "media_type": "tv", "season": 1, "episode": 1}),
                plan_json=json.dumps({"target_account_name": "s2r_dst_quark"}),
                processed_at=now,
            )
        )
        # 2. 路径型网盘（baidu）：源 fid 为 /转存目录/...，目标 fid 必须改为 norm_tp (/媒体库/...)
        db.add(
            MonitorFileRecord(
                source_id=int(src_bd.id),
                fid="/转存目录/雪中悍刀行.S01E02.1080p.mkv",
                name="雪中悍刀行.S01E02.1080p.mkv",
                rel_path="雪中悍刀行.S01E02.1080p.mkv",
                size=2 * 1024**3,
                status="applied",
                dest_path="/媒体库/剧集/雪中悍刀行/Season 1/雪中悍刀行.S01E02.1080p.mkv",
                identified_json=json.dumps({"title": "雪中悍刀行", "media_type": "tv", "season": 1, "episode": 2}),
                plan_json=json.dumps({"target_account_name": "s2r_baidu_acc"}),
                processed_at=now,
            )
        )
        # 3. 本地监控记录：指定云盘账号查询时严禁混入
        db.add(
            MonitorFileRecord(
                source_id=int(src_local.id),
                fid=str(local_file),
                name=local_file.name,
                rel_path=local_file.name,
                size=2 * 1024**3,
                status="applied",
                dest_path=str(local_file),
                identified_json=json.dumps({"title": "雪中悍刀行", "media_type": "tv", "season": 1, "episode": 3}),
                processed_at=now,
            )
        )
        db.commit()

        dst_map = collect_library_existing_episodes_detailed(
            db,
            account_name="s2r_dst_quark",
            taskname="雪中悍刀行",
            media_type="tv",
        )
        assert "S01E01" in dst_map
        assert dst_map["S01E01"][0].fid == ""
        assert dst_map["S01E01"][0].account_name == "s2r_dst_quark"
        # 本地 S01E03 不得污染云盘账号索引
        assert "S01E03" not in dst_map

        bd_map = collect_library_existing_episodes_detailed(
            db,
            account_name="s2r_baidu_acc",
            taskname="雪中悍刀行",
            media_type="tv",
        )
        assert "S01E02" in bd_map
        assert bd_map["S01E02"][0].fid == "/媒体库/剧集/雪中悍刀行/Season 1/雪中悍刀行.S01E02.1080p.mkv"
        assert "S01E03" not in bd_map


def test_stage2_r_s2_f3_cloud189_grace_path_hints_and_strm_sync_fid(monkeypatch):
    """Stage 2-R [S2-F3]: 宽限期 lsdir_cache 未命中时，path_hints 保证 cloud189 SoftDeleteItem 路径真实且保护根目录。"""
    from app.core.errors import ApiError
    from app.services import drive_trash

    now = datetime.now(UTC)
    with SessionLocal() as db:
        _enable_global_upgrade_policy(db, old_file_action="recycle", mode="upgrade")
        acc_189 = DriveAccount(name="s2r_189_grace", drive_type="cloud189", cookie="ck", enabled=True)
        db.add(acc_189)
        db.flush()
        acc_189_id = int(acc_189.id)
        # 故意不写入 DriveAccountLsdirCache，模拟宽限期仅由 MonitorFileRecord 命中的条目
        src_189 = MonitorSource(name="src_189_grace", source_type="account", account_name="s2r_189_grace", dir_path="/转存目录")
        db.add(src_189)
        db.flush()
        real_old_path = "/媒体库/剧集/长安十二时辰/Season 1/长安十二时辰.S01E01.1080p.mkv"
        db.add(
            MonitorFileRecord(
                source_id=int(src_189.id),
                fid="grace_189_fid_001",
                name="长安十二时辰.S01E01.1080p.mkv",
                rel_path="长安十二时辰.S01E01.1080p.mkv",
                size=2 * 1024**3,
                status="applied",
                dest_path=real_old_path,
                identified_json=json.dumps({"title": "长安十二时辰", "media_type": "tv", "season": 1, "episode": 1}),
                plan_json=json.dumps({"target_account_name": "s2r_189_grace"}),
                processed_at=now - timedelta(minutes=1),
            )
        )
        task_189 = Task(
            task_uid="s2r_189_grace_uid",
            taskname="长安十二时辰",
            task_type="drama",
            shareurl="https://cloud.189.cn/t/s2rgrace",
            savepath="/媒体库/剧集/长安十二时辰/Season 1",
            account_name="s2r_189_grace",
            tmdb_id=99008,
            tmdb_media_type="tv",
            enabled=True,
            extra_json=json.dumps({}, ensure_ascii=False),
        )
        db.add(task_189)
        db.commit()
        db.refresh(task_189)
        db.expunge(task_189)

        # path_hints 命中受保护根目录必须被拦截
        adapter_guard = _FakeUpgradeAdapter(drive_type="cloud189", account_name="s2r_189_grace")
        with pytest.raises(ApiError) as exc_info:
            drive_trash.trash_drive_files(
                db,
                account_id=acc_189_id,
                fids=["grace_189_fid_001"],
                dry_run=True,
                adapter_override=adapter_guard,
                path_hints={"grace_189_fid_001": "/媒体库"},
            )
        assert exc_info.value.code == "DRIVE_TRASH_PROTECTED_PATH"

    synced_calls: list[list[dict[str, Any]]] = []
    from app.services.dl302_strm_parts import delete_sync

    def _capture_sync(rdb, *, account, deleted_items, trigger=""):
        synced_calls.append(list(deleted_items))
        return {"ok": True, "applied": True, "removed": 0}

    monkeypatch.setattr(delete_sync, "apply_instant_cloud_delete_strm_sync", _capture_sync)

    adapter_grace = _FakeUpgradeAdapter(
        drive_type="cloud189",
        account_name="s2r_189_grace",
        share_files=[
            {
                "fid": "share_4k_ca",
                "share_fid_token": "tok_ca",
                "file_name": "长安十二时辰.S01E01.2160p.4K.mkv",
                "size": 4 * 1024**3,
                "dir": False,
            }
        ],
    )
    res = TaskExecutor(None).run_task(
        task_189,
        account_manager=_FakeAccountManager(adapter_grace),
        persist_execution=True,
        audit_enabled=False,
        quality_now_utc=now,
    )
    assert res.status == "success"
    assert len(adapter_grace.moved_calls) == 1
    with SessionLocal() as db:
        sd = db.execute(
            select(SoftDeleteItem).where(
                SoftDeleteItem.account_id == acc_189_id,
                SoftDeleteItem.fid == "grace_189_fid_001",
            )
        ).scalars().first()
        assert sd is not None
        assert sd.src_path == real_old_path
        assert sd.dst_path.endswith("/Season 1/长安十二时辰.S01E01.1080p.mkv")
    assert len(synced_calls) == 1
    assert synced_calls[0][0]["fid"] == "grace_189_fid_001"
    assert synced_calls[0][0]["path"] == real_old_path


def test_stage2_r_s2_f5_tmdb_title_pref_accounts_and_s2_m1_same_ep_hq_preview():
    """Stage 2-R [S2-F5 + S2-m1]: 预演与搜源复查透传 tmdb_series_title + preferred_accounts；高集低清不遮蔽同集 4K。"""
    now = datetime.now(UTC)
    with SessionLocal() as db:
        _enable_global_upgrade_policy(db, old_file_action="recycle", mode="upgrade", cutoff_quality="4k")
        acc_main = DriveAccount(name="s2r_f5_main", drive_type="quark", cookie="ck1", enabled=True)
        acc_pref = DriveAccount(name="s2r_f5_pref", drive_type="quark", cookie="ck2", enabled=True)
        db.add_all([acc_main, acc_pref])
        db.flush()
        # 媒体库文件存放在 preferred_accounts 中的 s2r_f5_pref，且目录名为 TMDB 中文名「庆余年」（与 taskname 英文别名不同）
        db.add(
            DriveAccountLsdirCache(
                account_id=int(acc_pref.id),
                drive_type="quark",
                fid="pref_old_qyn_e01",
                full_path="/媒体库/剧集/庆余年/Season 1/庆余年.S01E01.1080p.mkv",
                name="庆余年.S01E01.1080p.mkv",
                is_dir=False,
                size=2 * 1024**3,
                updated_at_remote=now - timedelta(hours=10),
            )
        )
        db.add(
            TMDBMediaCache(
                media_type="tv",
                tmdb_id=99009,
                language="zh-CN",
                poster_language="zh-CN",
                expires_at=(now + timedelta(days=7)).replace(tzinfo=None),
                payload_json=json.dumps(
                    {
                        "id": 99009,
                        "name": "庆余年",
                        "genres": [{"id": 18, "name": "剧情"}],
                    },
                    ensure_ascii=False,
                ),
            )
        )
        task_alias = Task(
            task_uid="s2r_f5_alias_uid",
            taskname="JoyOfLife_CustomAlias",
            task_type="drama",
            shareurl="https://pan.quark.cn/s/s2rf5",
            savepath="/媒体库/剧集/庆余年/Season 1",
            account_name="s2r_f5_main",
            tmdb_id=99009,
            tmdb_media_type="tv",
            enabled=True,
            extra_json=json.dumps({"preferred_accounts": ["s2r_f5_main", "s2r_f5_pref"]}, ensure_ascii=False),
        )
        db.add(task_alias)
        db.commit()

        # S2-F5a: plan_drama_task_transfer 通过 tmdb_series_title + preferred_accounts 准确识别库内旧 1080p 并输出 upgrade_replace
        plan_adapter = _FakeUpgradeAdapter(
            drive_type="quark",
            account_name="s2r_f5_main",
            share_files=[
                {
                    "fid": "qyn_4k_e01",
                    "share_fid_token": "tok_qyn",
                    "file_name": "庆余年.S01E01.2160p.4K.mkv",
                    "size": 4 * 1024**3,
                    "dir": False,
                }
            ],
        )
        plan_res = plan_drama_task_transfer(
            db,
            task_alias,
            adapter_override=plan_adapter,
            dest_file_names_override=[],
            now_utc=now,
        )
        assert plan_res["upgrade_count"] == 1
        assert plan_res["items_to_transfer"][0]["action"] == "upgrade_replace"
        assert plan_res["items_to_transfer"][0]["replace_old_name"] == "庆余年.S01E01.1080p.mkv"

        # S2-F5b: _task_needs_quality_recheck 通过 tmdb_series_title 识别近 48h 未达 4K cutoff 集数
        needs, reason, _hint = drama_share_autoupdate._task_needs_quality_recheck(
            db,
            task_alias,
            global_policy=system_settings.get_drama_quality_policy(db),
            now_utc=now,
        )
        assert needs is True
        assert "under_cutoff_48h:S01E01" in reason

    # S2-m1: 存在更高集但低清（S01E11 720p）候选时，仍保留同集更高画质（S01E10 4K）进入预览且总数 <= 10
    suggestions = [
        {"shareurl": f"https://pan.quark.cn/s/e11_{i}", "taskname": f"庆余年 S01E11 720p #{i}", "datetime": f"2026-12-08 10:0{i}:00"}
        for i in range(9)
    ] + [
        {"shareurl": "https://pan.quark.cn/s/e10_4k_a", "taskname": "庆余年 S01E10 4K 2160p HDR", "datetime": "2026-12-08 11:00:00"},
        {"shareurl": "https://pan.quark.cn/s/e10_4k_b", "taskname": "庆余年 S01E10 2160p", "datetime": "2026-12-08 10:50:00"},
        {"shareurl": "https://pan.quark.cn/s/e10_4k_c", "taskname": "庆余年 S01E10 4K", "datetime": "2026-12-08 10:40:00"},
        {"shareurl": "https://pan.quark.cn/s/e10_4k_d", "taskname": "庆余年 S01E10 4K old", "datetime": "2026-12-08 10:30:00"},
    ]
    picked = drama_share_autoupdate._pick_suggestions_for_preview(
        suggestions,
        current_season=1,
        current_episode=10,
        allow_same_episode_higher_quality=True,
        current_resolution_rank=3,
    )
    picked_urls = [item["shareurl"] for item in picked]
    assert len(picked) <= 10
    assert "https://pan.quark.cn/s/e10_4k_a" in picked_urls
    assert "https://pan.quark.cn/s/e10_4k_b" in picked_urls
    assert "https://pan.quark.cn/s/e10_4k_c" in picked_urls
    assert "https://pan.quark.cn/s/e10_4k_d" not in picked_urls


