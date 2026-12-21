"""v3.1.0 (Batch 4 · B-2): 监控整理跨格式/异名同槽位智能洗版引擎（从 applier.py & runner.py 抽薄）。

闭合 L0 红队 [P0-5] & [P0-6]：
1. 统一承接同名洗版与跨扩展名/异名同 `WashSlotKey` 洗版，净降 `applier.py >= 50L`、`runner.py >= 20L`；
2. 命中异名旧文件时反查 `MonitorFileRecord.name` 还原原始画质标再 `compare_for_upgrade`，防 1080p 反洗已剥标 4K；
3. 硬拦 `sample`；扁平/`in_place` 强制新旧作品标题同一性防跨剧误洗；批前预选唯一胜出 + `superseded_fids` 防二次改名；
4. 跨名洗版严格「先落盘 + verify_move_landed → 独有外挂字幕自动改名继承 → 安全移旧入冗余区（阻断迅雷/光鸭物理强删）→ .strm 双模同步」。
"""

from __future__ import annotations

from app.services import pro_engine_bridge as _pro

import logging

from app.services.drive_account_lsdir_cache import compact_lsdir_cache_fid
import os
import posixpath
import re
from typing import Any, Callable

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.drive_account import DriveAccount
from app.models.monitor_file_record import MonitorFileRecord
from app.models.monitor_source import MonitorSource
from app.services import drive_trash, operation_logs
from app.services.drama_episode_slot import (
    WashSlotKey,
    classify_upgrade_strm_relation,
    is_sample_filename,
    resolve_unified_episode_slot,
    slots_can_wash,
    sync_strm_after_cross_format_wash,
)
from app.services.media_parser import (
    is_no_vote_collection_dir,
    is_stop_root_dir,
    is_transparent_wrapper_dir,
    normalize_title_key,
    parse_media_path,
)
from app.services.media_parser.types import SUBTITLE_EXTS, is_video_filename

logger = logging.getLogger(__name__)

_SEQUEL_WORD_MAP: dict[str, int] = {
    "2": 2, "3": 3, "4": 4, "5": 5, "6": 6, "7": 7, "8": 8, "9": 9,
    "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
    "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
    "ii": 2, "iii": 3, "iv": 4, "v": 5, "vi": 6,
}
_RE_SEQUEL_CN_PART = re.compile(r"第\s*([二三四五六七八九2-9])\s*部")
_RE_SEQUEL_EN_PART = re.compile(
    r"(?:^|[\s._\-:：])(?:part|vol\.?|chapter)[\s._\-]+(two|three|four|five|six|ii|iii|iv|v|vi|[2-9])(?=$|[\s._\-:：])",
    re.IGNORECASE,
)
_RE_SEQUEL_ROMAN_TAIL = re.compile(r"(?<=[\s._\-])(II|III|IV|V|VI)$")
_RE_SEQUEL_DIGIT_TAIL = re.compile(r"(?:(?<=[\u4e00-\u9fff])|(?<=[\s._\-]))0*([2-9])$")


def _entry_fid(entry: dict[str, Any]) -> str:
    return str(entry.get("fid") or entry.get("fs_id") or entry.get("file_id") or entry.get("id") or "").strip()


def _is_flat_or_generic_dir(target_dir: str) -> bool:
    """判定目标目录是否为根目录 `/` 或无独立作品子目录的扁平分类根。"""
    norm = str(target_dir or "").strip().replace("\\", "/").strip("/")
    if not norm:
        return True
    segs = [s.strip() for s in norm.split("/") if s.strip()]
    if not segs:
        return True
    leaf = segs[-1]
    if is_stop_root_dir(leaf) or is_transparent_wrapper_dir(leaf) or is_no_vote_collection_dir(leaf):
        return True
    return False


def _extract_work_base_and_sequel(title: str) -> tuple[str, int]:
    """提取作品基础片名键与续集号（兼容 `沙丘2` / `Dune Part Two` / `封神第二部` / `Dune II`）。"""
    raw = str(title or "").strip()
    if not raw:
        return "", 1
    seq = 1
    work = raw
    m_cn = _RE_SEQUEL_CN_PART.search(work)
    if m_cn:
        seq = _SEQUEL_WORD_MAP.get(m_cn.group(1), 1)
        work = (work[: m_cn.start()] + " " + work[m_cn.end() :]).strip()
    else:
        m_en = _RE_SEQUEL_EN_PART.search(work)
        if m_en:
            seq = _SEQUEL_WORD_MAP.get(m_en.group(1).lower(), 1)
            work = (work[: m_en.start()] + " " + work[m_en.end() :]).strip()
        else:
            m_rom = _RE_SEQUEL_ROMAN_TAIL.search(work)
            if m_rom:
                seq = _SEQUEL_WORD_MAP.get(m_rom.group(1).lower(), 1)
                work = work[: m_rom.start()].strip()
            else:
                m_dig = _RE_SEQUEL_DIGIT_TAIL.search(work)
                if m_dig:
                    seq = _SEQUEL_WORD_MAP.get(m_dig.group(1), 1)
                    work = work[: m_dig.start()].strip()
    return normalize_title_key(work), seq


def _same_work_identity(
    incoming_name: str,
    existing_name: str,
    *,
    parent_dir: str = "",
    in_place: bool = False,
    is_movie: bool = False,
) -> bool:
    """[P0-5] 强制新旧作品同一性，严防扁平/`in_place` 跨名误洗与电影续集/重拍版碰撞。"""
    flat_or_generic = bool(in_place or _is_flat_or_generic_dir(parent_dir))
    eff_parent = "" if flat_or_generic else parent_dir
    ir_in = parse_media_path(incoming_name, parent_dir=eff_parent, treat_as_path=False)
    ir_ex = parse_media_path(existing_name, parent_dir=eff_parent, treat_as_path=False)
    k_in = normalize_title_key(ir_in.clean_title)
    k_ex = normalize_title_key(ir_ex.clean_title)

    # 扁平根/分类根/in_place 严禁有片名文件洗掉无片名纯数字旧文件（如 `01.mp4` / `12.ts`）
    if flat_or_generic and (not k_in or not k_ex):
        return False

    # 明确存在不同发行年时直接隔离（防 `沙丘.1984` 洗 `沙丘.2021`）
    if ir_in.year and ir_ex.year and ir_in.year != ir_ex.year:
        return False

    base_in, seq_in = _extract_work_base_and_sequel(ir_in.clean_title)
    base_ex, seq_ex = _extract_work_base_and_sequel(ir_ex.clean_title)

    # 统一对齐严格作品同一性校验：要求 `(base, sequel)` 精确相等（或与对方 alt_title 精确相等），严防扁平/`in_place` 子串误洗
    if seq_in != seq_ex:
        return False
    if base_in and base_ex:
        if base_in == base_ex:
            return True
        alt_in, alt_seq_in = _extract_work_base_and_sequel(ir_in.alt_title)
        alt_ex, alt_seq_ex = _extract_work_base_and_sequel(ir_ex.alt_title)
        if alt_in and alt_in == base_ex and alt_seq_in == seq_ex:
            return True
        if alt_ex and alt_ex == base_in and alt_seq_ex == seq_in:
            return True
        return False
    if flat_or_generic:
        return False
    return bool(parent_dir)


def find_cross_format_wash_target(
    entries: list[dict[str, Any]],
    *,
    incoming_origin_name: str,
    final_name: str,
    source_fid: str,
    target_dir: str,
    in_place: bool,
    allow_hdr_variants_coexist: bool,
    entry_name_fn: Callable[[dict[str, Any]], str],
    entry_is_dir_fn: Callable[[dict[str, Any]], bool],
) -> dict[str, Any] | None:
    return _pro.call("quality",
        "find_cross_format_wash_target",
        None,
        entries,
        incoming_origin_name=incoming_origin_name,
        final_name=final_name,
        source_fid=source_fid,
        target_dir=target_dir,
        in_place=in_place,
        allow_hdr_variants_coexist=allow_hdr_variants_coexist,
        entry_name_fn=entry_name_fn,
        entry_is_dir_fn=entry_is_dir_fn)


def prepare_same_name_upgrade(
    adapter: Any,
    *,
    fid: str,
    origin_name: str,
    final_name: str,
    dest_path: str,
    dir_fid: str,
    entries: list[dict[str, Any]],
    source_size: int | None,
    existing_origin_name: str | None,
    wash_rules: Any,
    rel_dir: str,
    redundant_root: str,
    redundant_layout: str,
    redundant_task_name: str,
    cache: dict[str, str],
    retries: int,
    entry_name_fn: Callable[[dict[str, Any]], str],
    entry_is_dir_fn: Callable[[dict[str, Any]], bool],
    entry_size_fn: Callable[[dict[str, Any]], int],
    move_to_redundant_fn: Callable[..., Any],
    outcome_cls: Any,
) -> tuple[Any | None, dict[str, Any] | None, str]:
    return _pro.call("quality",
        "prepare_same_name_upgrade",
        (outcome_cls(status="skipped",
        message="已保留同名文件"),
        None,
        ""),
        adapter,
        fid=fid,
        origin_name=origin_name,
        final_name=final_name,
        dest_path=dest_path,
        dir_fid=dir_fid,
        entries=entries,
        source_size=source_size,
        existing_origin_name=existing_origin_name,
        wash_rules=wash_rules,
        rel_dir=rel_dir,
        redundant_root=redundant_root,
        redundant_layout=redundant_layout,
        redundant_task_name=redundant_task_name,
        cache=cache,
        retries=retries,
        entry_name_fn=entry_name_fn,
        entry_is_dir_fn=entry_is_dir_fn,
        entry_size_fn=entry_size_fn,
        move_to_redundant_fn=move_to_redundant_fn,
        outcome_cls=outcome_cls)


def inherit_unique_subtitles_for_wash(
    adapter: Any,
    *,
    entries: list[dict[str, Any]],
    old_video_name: str,
    new_video_name: str,
    entry_name_fn: Callable[[dict[str, Any]], str],
    entry_is_dir_fn: Callable[[dict[str, Any]], bool],
    call_with_retry_fn: Callable[..., Any],
) -> int:
    """跨名洗版后，自动将仅归属旧 stem 的独有外挂字幕改名继承给新 stem（同语种不覆盖已有）。"""
    old_stem = os.path.splitext(old_video_name)[0]
    new_stem = os.path.splitext(new_video_name)[0]
    if not old_stem or not new_stem or old_stem.lower() == new_stem.lower():
        return 0
    if not callable(getattr(adapter, "rename", None)):
        return 0
    existing_lower = {entry_name_fn(e).lower() for e in entries if not entry_is_dir_fn(e) and entry_name_fn(e)}
    inherited = 0
    old_prefix = old_stem.lower()
    for entry in entries:
        if entry_is_dir_fn(entry):
            continue
        sname = entry_name_fn(entry)
        sfid = _entry_fid(entry)
        if not sname or not sfid:
            continue
        ext = os.path.splitext(sname)[1].lower()
        if ext not in SUBTITLE_EXTS:
            continue
        low_s = sname.lower()
        if not low_s.startswith(old_prefix):
            continue
        rest = sname[len(old_stem) :]
        if not rest or rest[0] not in (".", "_", "-"):
            continue
        target_sub = f"{new_stem}{rest}"
        if target_sub.lower() in existing_lower:
            continue
        try:
            resp = call_with_retry_fn(adapter.rename, sfid, target_sub, retries=1)
            if not isinstance(resp, dict) or resp.get("code") in (None, 0, "0"):
                existing_lower.add(target_sub.lower())
                inherited += 1
        except Exception as exc:
            logger.warning("跨格式洗版继承外挂字幕失败 sub=%s -> %s err=%s", sname, target_sub, exc)
    return inherited


def finalize_cross_format_post_land(
    adapter: Any,
    *,
    old_entry: dict[str, Any],
    old_actual_name: str,
    old_label_name: str,
    old_dest_path: str,
    old_size: int,
    final_name: str,
    dest_path: str,
    dir_fid: str,
    applied_file_fid: str,
    upgrade_cmp_detail: str,
    entries: list[dict[str, Any]],
    rel_dir: str,
    redundant_root: str,
    redundant_layout: str,
    redundant_task_name: str,
    cache: dict[str, str],
    retries: int,
    entry_name_fn: Callable[[dict[str, Any]], str],
    entry_is_dir_fn: Callable[[dict[str, Any]], bool],
    call_with_retry_fn: Callable[..., Any],
    move_to_redundant_fn: Callable[..., Any],
    outcome_cls: Any,
) -> Any:
    """[P0-6] 跨名洗版新文件确认落盘后：独有字幕继承 → 安全移旧入冗余区（绝不物理硬删、移旧失败保双份不回滚新片）。"""
    old_fid = _entry_fid(old_entry)
    if not applied_file_fid or applied_file_fid == old_fid:
        return outcome_cls(
            status="applied",
            dest_path=dest_path,
            dest_fid=dir_fid,
            applied_file_fid=applied_file_fid,
            message=f"新文件已落盘（洗版防自删拦截，保留旧文件）：{dest_path}",
        )

    sub_cnt = inherit_unique_subtitles_for_wash(
        adapter,
        entries=entries,
        old_video_name=old_actual_name,
        new_video_name=final_name,
        entry_name_fn=entry_name_fn,
        entry_is_dir_fn=entry_is_dir_fn,
        call_with_retry_fn=call_with_retry_fn,
    )
    sub_note = f"（已自动继承 {sub_cnt} 个外挂字幕）" if sub_cnt else ""

    drive_type = str(getattr(adapter, "DRIVE_TYPE", "") or "").strip().lower()
    if drive_type:
        can_safe, semantics, _supports_move = drive_trash.get_drive_safe_trash_capability(drive_type)
        if not can_safe and semantics == "permanent" and getattr(adapter, "supports_move", True) is False:
            return outcome_cls(
                status="applied",
                dest_path=dest_path,
                dest_fid=dir_fid,
                applied_file_fid=applied_file_fid,
                message=f"新文件已落盘{sub_note}；网盘 {drive_type} 阻断物理强删，已保留旧版 {old_actual_name}",
            )

    old_red = move_to_redundant_fn(
        adapter,
        fid=old_fid,
        origin_name=old_actual_name,
        final_name=old_actual_name,
        rel_dir=rel_dir,
        redundant_root=redundant_root,
        layout=redundant_layout,
        task_name=redundant_task_name,
        dir_cache=cache,
        retries=retries,
    )
    if old_red.status != "redundant":
        logger.warning("跨格式洗版移旧入冗余区失败（保留新旧双份，绝不回滚新片）old=%s err=%s", old_actual_name, old_red.message)
        return outcome_cls(
            status="applied",
            dest_path=dest_path,
            dest_fid=dir_fid,
            applied_file_fid=applied_file_fid,
            message=f"跨格式洗版新片已落盘{sub_note}（旧版移入冗余区失败，已保留双份防丢片：{old_red.message}）",
        )
    return outcome_cls(
        status="applied",
        dest_path=dest_path,
        dest_fid=dir_fid,
        applied_file_fid=applied_file_fid,
        message=f"跨格式智能洗版升级成功（{upgrade_cmp_detail}）{sub_note}，旧版 {old_actual_name} 已移入冗余区：{old_red.dest_path}",
        old_redundant_path=str(old_red.dest_path or ""),
        old_redundant_fid=str(old_red.dest_fid or old_fid),
        old_origin_name=old_label_name or old_actual_name,
        old_actual_name=old_actual_name,
        old_dest_path=old_dest_path,
        replaced_old_fid=old_fid,
        old_size=old_size,
    )


def preselect_batch_wash_winners(
    items: list[Any],
    *,
    db: Session,
    wash_rules: Any,
    allow_hdr_variants_coexist: bool,
) -> None:
    return _pro.call("quality",
        "preselect_batch_wash_winners",
        None,
        items,
        db=db,
        wash_rules=wash_rules,
        allow_hdr_variants_coexist=allow_hdr_variants_coexist)


def _source_scope(db, source_id):
    source = db.get(MonitorSource, source_id)
    if not source or not source.account_name or source.source_type == "local":
        return MonitorFileRecord.source_id == source_id
    return MonitorFileRecord.source_id.in_(select(MonitorSource.id).where(
        MonitorSource.account_name == source.account_name, MonitorSource.source_type != "local"))


def lookup_existing_record_origin_name(
    db: Session,
    *,
    source_id: int,
    old_dest_path: str,
    old_fid: str = "",
) -> str | None:
    """[P0-5] 按 `(source_id, dest_path, status='applied')` 或 `fid` 反查已剥标库内文件的真实原始名。"""
    if old_dest_path:
        rec = db.scalars(
            select(MonitorFileRecord)
            .where(
                _source_scope(db, int(source_id)),
                MonitorFileRecord.dest_path == old_dest_path,
                MonitorFileRecord.status == "applied",
            )
            .order_by(MonitorFileRecord.id.desc())
            .limit(1)
        ).first()
        if rec is not None and str(rec.name or "").strip():
            return str(rec.name).strip()
    if old_fid:
        rec2 = db.scalars(
            select(MonitorFileRecord)
            .where(
                _source_scope(db, int(source_id)),
                MonitorFileRecord.fid == compact_lsdir_cache_fid(old_fid),
            )
            .order_by(MonitorFileRecord.id.desc())
            .limit(1)
        ).first()
        if rec2 is not None and str(rec2.name or "").strip():
            return str(rec2.name).strip()
    return None


def finalize_runner_wash_outcome(
    db: Session,
    ctx: Any,
    *,
    item: Any,
    result: Any,
    acc_id_meta: int,
    effective_redundant_root: str | None,
    src_size: int | None,
    cas_upgraded_paths: list[str],
    superseded_fids: set[str],
) -> None:
    """[P0-5]/[P0-6] 监控整理洗版后置联动（归档旧台账、写冗余日志、CAS 标孤儿、同步 .strm 与缓存）。"""
    old_dest = str(getattr(result, "old_dest_path", "") or result.dest_path or "")
    old_actual = str(getattr(result, "old_actual_name", "") or result.old_origin_name or os.path.basename(old_dest))
    replaced_fid = str(getattr(result, "replaced_old_fid", "") or "")
    if replaced_fid:
        superseded_fids.add(compact_lsdir_cache_fid(replaced_fid))

    # 1. 归档被替换旧文件的 MonitorFileRecord
    if old_dest or replaced_fid:
        q = select(MonitorFileRecord).where(_source_scope(db, int(ctx.source.id)))
        if replaced_fid:
            old_recs = list(db.scalars(q.where((MonitorFileRecord.fid == compact_lsdir_cache_fid(replaced_fid)) | (MonitorFileRecord.dest_path == old_dest))).all())
        else:
            old_recs = list(db.scalars(q.where(MonitorFileRecord.dest_path == old_dest)).all())
        for orec in old_recs:
            if orec.id != getattr(item, "file_record_id", None) and orec.status == "applied":
                orec.status = "upgraded_replaced"

    # 2. 写冗余区台账 OperationLog（精确记 old_dest_path 与 old_actual_name）
    try:
        operation_logs.write_operation_log(
            db,
            module="organize_redundant",
            action="move",
            status="success",
            trigger="apply",
            target_type="file",
            target_id=str(result.old_redundant_fid or item.fid),
            target_name=old_actual or item.target_name or item.origin_name,
            summary=f"智能洗版旧版移入冗余区：{old_dest} → {result.old_redundant_path}",
            detail={
                "task_id": int(ctx.task.id),
                "source_id": int(ctx.source.id),
                "account_name": ctx.source.account_name,
                "origin_name": old_actual,
                "src_path": old_dest,
                "new_path": result.dest_path or "",
                "src_fid": str(replaced_fid or result.old_redundant_fid or ""),
                "dst_fid": str(result.old_redundant_fid or ""),
                "dst_path": result.old_redundant_path,
                "redundant_root": effective_redundant_root or "/冗余",
                "size": int(result.old_size or 0),
            },
        )
    except Exception:
        logger.warning("写入智能洗版旧版冗余台账失败", exc_info=True)
        raise

    # 3. 云盘：CAS 标记旧路径孤儿 + .strm 双模同步 + cache_freshness_coordinator
    if not ctx.is_local and acc_id_meta > 0:
        from app.services.cache_freshness_coordinator import notify_mutation

        if old_dest and old_dest not in cas_upgraded_paths:
            cas_upgraded_paths.append(old_dest)
        acc_row = db.get(DriveAccount, int(acc_id_meta))
        if acc_row is not None and old_dest and result.dest_path:
            applied_fid = str(getattr(result, "applied_file_fid", "") or item.fid or "")
            try:
                record = db.get(MonitorFileRecord, item.file_record_id) if getattr(item, "file_record_id", None) else None
                sync_strm_after_cross_format_wash(
                    db,
                    updated_at_remote=record.updated_at_raw if record else None,
                    account=acc_row,
                    old_full_path=old_dest,
                    old_fid=replaced_fid,
                    new_full_path=str(result.dest_path),
                    new_fid=applied_fid,
                    new_size=int(src_size or 0),
                    trigger="monitor_organize_cross_wash",
                )
            except Exception as strm_exc:
                logger.warning("monitor_organize cross_format_wash strm sync skipped: %s", strm_exc)
            try:
                notify_mutation(
                    acc_row,
                    [posixpath.dirname(str(result.dest_path)) or "/"],
                    write_through_done=True,
                    invalidate_adapter_cache=True,
                    source=f"monitor_organize_wash:task={ctx.task.id}",
                    wake_monitor=False,
                )
            except Exception as mut_exc:
                logger.debug("monitor_organize cross_format_wash notify_mutation skipped: %s", mut_exc)


def prepare_cross_format_upgrade(
    adapter: Any,
    *,
    fid: str,
    origin_name: str,
    final_name: str,
    target_dir: str,
    in_place: bool,
    entries: list[dict[str, Any]],
    source_size: int | None,
    wash_rules: Any,
    rel_dir: str,
    redundant_root: str,
    redundant_layout: str,
    redundant_task_name: str,
    cache: dict[str, str],
    retries: int,
    allow_hdr_variants_coexist: bool,
    lookup_origin_name_fn: Any,
    norm_join_fn: Callable[..., str],
    entry_name_fn: Callable[[dict[str, Any]], str],
    entry_is_dir_fn: Callable[[dict[str, Any]], bool],
    entry_size_fn: Callable[[dict[str, Any]], int],
    move_to_redundant_fn: Callable[..., Any],
) -> tuple[Any | None, dict[str, Any] | None, str]:
    return _pro.call("quality",
        "prepare_cross_format_upgrade",
        (None,
        None,
        ""),
        adapter,
        fid=fid,
        origin_name=origin_name,
        final_name=final_name,
        target_dir=target_dir,
        in_place=in_place,
        entries=entries,
        source_size=source_size,
        wash_rules=wash_rules,
        rel_dir=rel_dir,
        redundant_root=redundant_root,
        redundant_layout=redundant_layout,
        redundant_task_name=redundant_task_name,
        cache=cache,
        retries=retries,
        allow_hdr_variants_coexist=allow_hdr_variants_coexist,
        lookup_origin_name_fn=lookup_origin_name_fn,
        norm_join_fn=norm_join_fn,
        entry_name_fn=entry_name_fn,
        entry_is_dir_fn=entry_is_dir_fn,
        entry_size_fn=entry_size_fn,
        move_to_redundant_fn=move_to_redundant_fn)


def restore_upgrade_backup_best_effort(
    adapter: Any,
    *,
    upgraded_old_backup: dict[str, Any] | None,
    call_with_retry_fn: Callable[..., Any],
    derive_renamed_fid_fn: Callable[..., str],
) -> list[str]:
    """同名洗版新片落盘失败时，将已移入冗余区的旧版按 `orig_name` 改名并移回原目录。"""
    if upgraded_old_backup is None:
        return []
    errs: list[str] = []
    try:
        rb_fid = str(upgraded_old_backup["red_fid"])
        rb_name = str(upgraded_old_backup["orig_name"])
        r_ren = call_with_retry_fn(adapter.rename, rb_fid, rb_name, retries=1)
        ren_code = r_ren.get("code") if isinstance(r_ren, dict) else None
        if ren_code not in (None, 0, "0"):
            rmsg = (r_ren or {}).get("message") if isinstance(r_ren, dict) else ""
            errs.append(f"旧版改回原名失败（code={ren_code} {rmsg}）")
        else:
            r_data = r_ren.get("data") if isinstance(r_ren, dict) else None
            rb_move_fid = derive_renamed_fid_fn(rb_fid, rb_name, r_data)
            r_mv = call_with_retry_fn(adapter.move_files, [rb_move_fid], upgraded_old_backup["orig_dir_fid"], retries=1)
            mv_code = r_mv.get("code") if isinstance(r_mv, dict) else None
            if mv_code not in (None, 0, "0"):
                mmsg = (r_mv or {}).get("message") if isinstance(r_mv, dict) else ""
                errs.append(f"旧版移回原目录失败（code={mv_code} {mmsg}）")
    except Exception as rb_upg_exc:
        errs.append(f"旧版恢复异常（{rb_upg_exc}）")
        logger.warning("upgrade 失败后恢复旧版失败 red_path=%s err=%s", upgraded_old_backup.get("red_path"), rb_upg_exc)
    return errs


__all__ = [
    "classify_upgrade_strm_relation",
    "finalize_cross_format_post_land",
    "finalize_runner_wash_outcome",
    "find_cross_format_wash_target",
    "inherit_unique_subtitles_for_wash",
    "lookup_existing_record_origin_name",
    "prepare_cross_format_upgrade",
    "prepare_same_name_upgrade",
    "preselect_batch_wash_winners",
    "restore_upgrade_backup_best_effort",
]
