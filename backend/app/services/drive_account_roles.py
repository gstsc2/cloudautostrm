"""v3.1.0: 同网盘多账户主/子号分流角色模型、配置校验与删号生命周期守卫。"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import bad_request, conflict
from app.core.playback_contract import (
    CAS_BACKUP_SUPPORTED_DRIVES,
    CLOUD189_STORAGE_SPACES,
    DEFAULT_REPLICA_CACHE_DIR,
    DEFAULT_REPLICA_QUOTA_GB,
    DRIVE_ACCOUNT_ROLES,
    MASTER_PLAYBACK_POLICIES,
    NON_INGEST_DRIVE_ROLES,
    OFFLOAD_MODES,
)
from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.models.drive_account import DriveAccount

logger = logging.getLogger(__name__)

CORRUPTED_ACCOUNT_ROLE = "corrupted_role"

ACCOUNT_ROLE_CONFIG_KEYS: tuple[str, ...] = (
    "account_role",
    "master_account_id",
    "master_account_ids",
    "master_playback_policy",
    "offload_mode",
    "replica_cache_dir",
    "replica_quota_gb",
    "storage_space",
)


def normalize_master_account_ids(raw_ids: Any = None, raw_single: Any = None) -> list[int]:
    """合并并去重规范化播放子号绑定的同盘主号 ID 列表（100% 兼容旧单值 master_account_id）。"""
    out: list[int] = []
    seen: set[int] = set()

    def _add(val: Any) -> None:
        if val in (None, "", 0, "0") or isinstance(val, bool):
            return
        if isinstance(val, int):
            iv = val
        else:
            s = str(val).strip()
            if not s.isdigit():
                return
            iv = int(s)
        if iv > 0 and iv not in seen:
            seen.add(iv)
            out.append(iv)

    if isinstance(raw_ids, (list, tuple, set)):
        for item in raw_ids:
            _add(item)
    elif isinstance(raw_ids, str) and raw_ids.strip():
        for part in raw_ids.split(","):
            _add(part.strip())
    _add(raw_single)
    return out


def sub_player_binds_master(acc_or_fields: Any, master_id: int) -> bool:
    """判断某个子号配置字典或 AccountPlayMeta 是否绑定了指定主号 ID（兼容单主号与共享多主号）。"""
    mid = int(master_id or 0)
    if mid <= 0 or acc_or_fields is None:
        return False
    if isinstance(acc_or_fields, dict):
        mids = normalize_master_account_ids(
            acc_or_fields.get("master_account_ids"),
            acc_or_fields.get("master_account_id"),
        )
        return mid in mids
    mids = normalize_master_account_ids(
        getattr(acc_or_fields, "master_account_ids", None),
        getattr(acc_or_fields, "master_account_id", None),
    )
    return mid in mids


def _normalize_posix_dir_strict(raw: Any, *, field_label: str) -> str:
    text = str(raw or "").strip().replace("\\", "/")
    if not text:
        return DEFAULT_REPLICA_CACHE_DIR
    if re.search(r"[\x00-\x1f\x7f]", text):
        raise bad_request("VALIDATION_ERROR", f"{field_label}不可包含控制字符")
    if re.match(r"^[A-Za-z]:", text):
        raise bad_request("VALIDATION_ERROR", f"{field_label}应为网盘内路径（如 {DEFAULT_REPLICA_CACHE_DIR}），请勿填写本地盘符")
    while "//" in text:
        text = text.replace("//", "/")
    if not text.startswith("/"):
        text = "/" + text
    parts = [seg for seg in text.split("/") if seg]
    if any(seg in (".", "..") for seg in parts):
        raise bad_request("VALIDATION_ERROR", f"{field_label}禁止包含 . 或 .. 相对路径段")
    return "/" + "/".join(parts) if parts else "/"


def _paths_overlap(path_a: str, path_b: str) -> bool:
    a = "/" + str(path_a or "").strip().strip("/")
    b = "/" + str(path_b or "").strip().strip("/")
    if not path_a or not path_b:
        return False
    if a == "/" or b == "/":
        return True
    return a == b or a.startswith(b + "/") or b.startswith(a + "/")


def extract_account_role_fields(raw_config: dict[str, Any] | None) -> dict[str, Any]:
    """从解密后的账号配置字典中安全提取 v3.1.0 主/子号角色与分流字段（未知非空角色按 fail-closed 拦截）。"""
    cfg = raw_config if isinstance(raw_config, dict) else {}
    role = get_account_role(cfg)

    master_account_ids: list[int] = (
        normalize_master_account_ids(cfg.get("master_account_ids"), cfg.get("master_account_id"))
        if role == "sub_player"
        else []
    )
    master_account_id: int | None = master_account_ids[0] if master_account_ids else None

    raw_policy = str(cfg.get("master_playback_policy") or "").strip().lower()
    explicit_policy = raw_policy if raw_policy in MASTER_PLAYBACK_POLICIES else ""
    policy = explicit_policy or "master_fallback_only"

    offload_mode = str(cfg.get("offload_mode") or "auto").strip().lower()
    if offload_mode == "mirror_only":
        offload_mode = "existing_only"
    if offload_mode not in OFFLOAD_MODES:
        offload_mode = "auto"

    cache_dir_raw = str(cfg.get("replica_cache_dir") or "").strip().replace("\\", "/")
    while "//" in cache_dir_raw:
        cache_dir_raw = cache_dir_raw.replace("//", "/")
    if cache_dir_raw and not cache_dir_raw.startswith("/"):
        cache_dir_raw = "/" + cache_dir_raw
    cache_dir = cache_dir_raw.rstrip("/") if cache_dir_raw else DEFAULT_REPLICA_CACHE_DIR
    if not cache_dir or cache_dir == "/":
        cache_dir = DEFAULT_REPLICA_CACHE_DIR

    raw_quota = cfg.get("replica_quota_gb")
    try:
        replica_quota_gb = (
            DEFAULT_REPLICA_QUOTA_GB
            if raw_quota in (None, "") or isinstance(raw_quota, bool)
            else max(0, min(1_000_000, int(raw_quota)))
        )
    except (TypeError, ValueError):
        replica_quota_gb = DEFAULT_REPLICA_QUOTA_GB

    storage_space = str(cfg.get("storage_space") or "personal").strip().lower()
    if storage_space not in CLOUD189_STORAGE_SPACES:
        storage_space = "personal"

    return {
        "account_role": role,
        "master_account_id": master_account_id,
        "master_account_ids": master_account_ids,
        "master_playback_policy": policy,
        "master_playback_policy_explicit": explicit_policy,
        "offload_mode": offload_mode,
        "replica_cache_dir": cache_dir,
        "replica_quota_gb": replica_quota_gb,
        "storage_space": storage_space,
    }


def is_non_ingest_role(role: str | None) -> bool:
    """判断账号角色是否禁止参与追剧选号与 STRM 生成（播放子号 / 纯秒传灾备盘 / 损坏或未知角色 fail-closed）。"""
    if role is None:
        return False
    norm = str(role).strip().lower()
    if not norm:
        return False
    if norm in NON_INGEST_DRIVE_ROLES:
        return True
    return norm not in DRIVE_ACCOUNT_ROLES


def _role_sources(account: Any):
    read = account.get if isinstance(account, dict) else lambda key: getattr(account, key, None)
    yield {k: read(k) for k in ("account_role", "role", "sub_player_only")}
    raw = read("config_json")
    if read("_config_json_stored") and not raw:
        raise ValueError("unreadable account configuration")
    cookies = [read("cookie")]
    for cfg in (read("runtime_config"), read("config"), raw):
        if cfg is None or cfg == "":
            continue
        if isinstance(cfg, str):
            cfg = json.loads(cfg)
        if isinstance(cfg, dict):
            yield cfg
            cookies.append(cfg.get("cookie"))
        else:
            raise ValueError("invalid account configuration")
    for cookie in cookies:
        text = str(cookie or "").strip()
        if text.startswith("{"):
            yield json.loads(text)
        else:
            for chunk in text.split(";"):
                key, sep, value = chunk.partition("=")
                if sep and key.strip().lower() in {"role", "account_role", "sub_player_only"}:
                    yield {key.strip().lower(): value.strip()}


def get_account_role(account: Any) -> str:
    """所有来源均须允许入库，显式 standalone 不可覆盖历史限制。"""
    role = None
    try:
        for cfg in _role_sources(account):
            if str(cfg.get("sub_player_only") or "").strip().lower() in {"1", "true", "yes", "on"}:
                return "sub_player"
            for key in ("account_role", "role"):
                value = cfg.get(key)
                if value is None or not str(value).strip():
                    continue
                candidate = str(value).strip().lower()
                if candidate not in DRIVE_ACCOUNT_ROLES:
                    logger.warning("未知账号角色，禁止入库")
                    return CORRUPTED_ACCOUNT_ROLE
                if is_non_ingest_role(candidate):
                    return candidate
                role = role or candidate
    except Exception as exc:
        logger.warning("账号角色无法解析，禁止入库 (%s)", type(exc).__name__)
        return CORRUPTED_ACCOUNT_ROLE
    return role or "standalone"


def list_bound_sub_players(db: Session, master_account_id: int) -> list[DriveAccount]:
    """查询全部绑定到指定主号 ID 的播放子号。"""
    mid = int(master_account_id or 0)
    if mid <= 0:
        return []
    rows = db.execute(select(DriveAccount).order_by(DriveAccount.id.asc())).scalars().all()
    bound: list[DriveAccount] = []
    for row in rows:
        if int(row.id) == mid:
            continue
        cfg = AdapterRegistry.parse_config_json(row.drive_type, row.config_json, row.cookie)
        fields = extract_account_role_fields(cfg)
        if fields["account_role"] == "sub_player" and mid in fields["master_account_ids"]:
            bound.append(row)
    return bound


def normalize_and_validate_role_config(
    db: Session | None,
    *,
    drive_type: str,
    config: dict[str, Any],
    account_id: int | None = None,
) -> dict[str, Any]:
    """严格校验并规范化账号角色、主号绑定、主号策略、分流模式、缓存目录与配额。"""
    from app.services.dl302_settings import normalize_account_posix_paths

    dt = str(drive_type or "").strip().lower()
    raw_role = config.get("account_role")
    role = str(raw_role if raw_role not in (None, "") else "standalone").strip().lower()
    if role not in DRIVE_ACCOUNT_ROLES:
        raise bad_request("VALIDATION_ERROR", f"不支持的账号角色：{raw_role}（仅支持 standalone/master/sub_player/cas_backup）")
    if dt == "openlist" and role != "standalone":
        raise bad_request("OPENLIST_ROLE_FORBIDDEN", "OpenList 边缘网盘仅支持独立账号角色（禁止设为主号/子号/灾备盘）")
    if role == "cas_backup" and dt not in CAS_BACKUP_SUPPORTED_DRIVES:
        raise bad_request("VALIDATION_ERROR", f"当前网盘类型（{dt}）暂不支持作为纯秒传灾备盘角色")
    config["account_role"] = role
    if role == "cas_backup":
        for pkey in ("default_transfer_dir", "default_library_root", "lsdir_cache_path", "static_lsdir_cache_path", "strm_scan_path", "302_path"):
            if pkey in config:
                config[pkey] = ""

    raw_policy = config.get("master_playback_policy")
    if raw_policy in (None, "", "inherit"):
        config.pop("master_playback_policy", None)
    else:
        policy = str(raw_policy).strip().lower()
        if policy not in MASTER_PLAYBACK_POLICIES:
            raise bad_request(
                "VALIDATION_ERROR",
                f"不支持的主号播放策略：{raw_policy}（仅支持 master_fallback_only/master_storage_only/master_active）",
            )
        config["master_playback_policy"] = policy

    raw_offload = config.get("offload_mode")
    offload_mode = str(raw_offload if raw_offload not in (None, "") else "auto").strip().lower()
    if offload_mode == "mirror_only":
        offload_mode = "existing_only"
    if offload_mode not in OFFLOAD_MODES:
        raise bad_request(
            "VALIDATION_ERROR",
            f"不支持的子号供源模式：{raw_offload}（仅支持 auto/post_ingest_mirror/jit/existing_only，兼容 mirror_only）",
        )
    config["offload_mode"] = offload_mode

    raw_quota = config.get("replica_quota_gb")
    if raw_quota in (None, ""):
        quota_gb = DEFAULT_REPLICA_QUOTA_GB
    elif isinstance(raw_quota, bool):
        raise bad_request("VALIDATION_ERROR", "副本配额（replica_quota_gb）必须为非负整数")
    else:
        try:
            quota_gb = int(raw_quota)
        except (TypeError, ValueError) as exc:
            raise bad_request("VALIDATION_ERROR", "副本配额（replica_quota_gb）必须为非负整数") from exc
        if quota_gb < 0 or quota_gb > 1_000_000:
            raise bad_request("VALIDATION_ERROR", "副本配额（replica_quota_gb）范围必须为 0–1000000 GB")
    config["replica_quota_gb"] = quota_gb

    if "storage_space" in config and config.get("storage_space") not in (None, ""):
        ss = str(config.get("storage_space") or "personal").strip().lower()
        if ss not in CLOUD189_STORAGE_SPACES:
            raise bad_request("VALIDATION_ERROR", f"不支持的存储空间类型：{ss}（仅支持 personal/family）")
        if ss == "family" and dt == "cloud189":
            fam_id = str(config.get("family_id") or config.get("familyId") or "").strip()
            if not fam_id:
                raise bad_request("VALIDATION_ERROR", "启用天翼家庭云空间（storage_space=family）时必须填写有效的 family_id")
        config["storage_space"] = ss
    elif "storage_space" in config:
        config["storage_space"] = "personal"

    # replica_cache_dir 校验（严禁 "/"，且严禁与 lsdir_cache_path / static_lsdir_cache_path / strm_scan_path / default_library_root 重叠）
    cache_dir_explicit = "replica_cache_dir" in config and str(config.get("replica_cache_dir") or "").strip() != ""
    if cache_dir_explicit or role == "sub_player":
        raw_cdir = config.get("replica_cache_dir") if cache_dir_explicit else DEFAULT_REPLICA_CACHE_DIR
        norm_cdir = _normalize_posix_dir_strict(raw_cdir, field_label="播放副本缓存目录（replica_cache_dir）")
        if norm_cdir == "/":
            raise bad_request("VALIDATION_ERROR", "播放副本缓存目录（replica_cache_dir）严禁设为网盘根目录 /")
        protected_roots: list[str] = []
        for pkey in ("lsdir_cache_path", "static_lsdir_cache_path", "strm_scan_path"):
            protected_roots.extend(normalize_account_posix_paths(config.get(pkey)))
        lib_root = str(config.get("default_library_root") or "").strip()
        if lib_root:
            protected_roots.append(lib_root)
        for proot in protected_roots:
            proot_norm = "/" + str(proot or "").strip().strip("/")
            # 仅当目标保护目录不是根 "/" 或显式配置了媒体库路径时判重叠；若账号未配扫描路径则跳过
            if proot_norm == "/" and role == "sub_player":
                continue
            if _paths_overlap(norm_cdir, proot_norm):
                raise bad_request(
                    "VALIDATION_ERROR",
                    f"播放副本缓存目录 {norm_cdir} 不得与媒体库/扫描根目录 {proot_norm} 重叠",
                )
        config["replica_cache_dir"] = norm_cdir
    elif "replica_cache_dir" in config:
        config["replica_cache_dir"] = DEFAULT_REPLICA_CACHE_DIR

    # master_account_id(s) 强校验（仅 sub_player 必填：支持绑定 1 个或多个同盘 master，防自指、防成环）
    if role == "sub_player":
        raw_mids = config.get("master_account_ids")
        raw_mid = config.get("master_account_id")
        if raw_mids is not None and not isinstance(raw_mids, (list, tuple, set)):
            raise bad_request("VALIDATION_ERROR", "绑定主号列表（master_account_ids）必须为正整数数组")
        if raw_mid not in (None, "") and isinstance(raw_mid, bool):
            raise bad_request("VALIDATION_ERROR", "主号 ID（master_account_id）必须为正整数")
        if raw_mids is not None:
            for elem in raw_mids:
                if isinstance(elem, bool):
                    raise bad_request("VALIDATION_ERROR", "绑定主号列表（master_account_ids）必须为正整数数组")
                try:
                    if int(elem) <= 0:
                        raise ValueError("non-positive")
                except (TypeError, ValueError) as exc:
                    raise bad_request("VALIDATION_ERROR", "绑定主号列表（master_account_ids）必须为正整数数组") from exc
        if raw_mid not in (None, ""):
            try:
                if int(raw_mid) <= 0:
                    raise ValueError("non-positive")
            except (TypeError, ValueError) as exc:
                raise bad_request("VALIDATION_ERROR", "主号 ID（master_account_id）必须为正整数") from exc
        mids = normalize_master_account_ids(raw_mids, raw_mid)
        if not mids:
            raise bad_request("VALIDATION_ERROR", "播放子号（sub_player）必须至少绑定一个同网盘的主号（master_account_id）")
        if account_id is not None and int(account_id) in mids:
            raise bad_request("VALIDATION_ERROR", "播放子号不能将自身设为绑定主号（禁止自指）")
        if db is not None:
            _validate_and_promote_sub_player_masters(db, dt=dt, mids=mids, account_id=account_id)
        config["master_account_ids"] = mids
        config["master_account_id"] = mids[0]
    else:
        if role in ("standalone", "cas_backup") and db is not None and account_id is not None:
            bound_subs = list_bound_sub_players(db, int(account_id))
            if bound_subs:
                names = "、".join(s.name for s in bound_subs[:5])
                raise bad_request(
                    "VALIDATION_ERROR",
                    f"该主号仍绑定 {len(bound_subs)} 个播放子号（{names}），请先解绑或切换子号角色",
                )
        config["master_account_id"] = None
        config.pop("master_account_ids", None)

    return config


def _validate_and_promote_sub_player_masters(
    db: Session,
    *,
    dt: str,
    mids: list[int],
    account_id: int | None,
) -> None:
    """校验播放子号绑定的主存号列表（防自指/跨盘/成环），全部通过后原子升格同盘 standalone 常规号。"""
    if account_id is not None and list_bound_sub_players(db, int(account_id)):
        raise bad_request("VALIDATION_ERROR", "当前账号已绑定播放子号，请先解绑其子号后再修改角色")
    targets_to_promote: list[tuple[DriveAccount, dict[str, Any]]] = []
    for mid in mids:
        target = db.get(DriveAccount, mid)
        if target is None:
            raise bad_request("VALIDATION_ERROR", f"绑定的主存号 #{mid} 不存在")
        if str(target.drive_type or "").strip().lower() != dt:
            raise bad_request(
                "VALIDATION_ERROR",
                f"跨网盘绑定被拒绝：子号为 {dt}，但主存号「{target.name}」为 {target.drive_type}",
            )
        t_cfg = AdapterRegistry.parse_config_json(target.drive_type, target.config_json, target.cookie)
        t_fields = extract_account_role_fields(t_cfg)
        if t_fields["account_role"] == "standalone":
            if not bool(getattr(target, "enabled", False)):
                raise bad_request(
                    "VALIDATION_ERROR",
                    f"目标账号「{target.name}」当前未启用，请先启用后再绑定播放子号",
                )
            targets_to_promote.append((target, t_cfg))
        elif t_fields["account_role"] != "master":
            raise bad_request(
                "VALIDATION_ERROR",
                f"目标账号「{target.name}」的角色为 {t_fields['account_role']}，播放子号只能绑定同网盘常规 / 主存号",
            )
        visited = {int(account_id)} if account_id is not None else set()
        stack = [mid]
        while stack:
            cur_id = stack.pop()
            if cur_id in visited:
                raise bad_request("VALIDATION_ERROR", "检测到主/子号循环绑定，已拒绝保存")
            visited.add(cur_id)
            cur_acc = db.get(DriveAccount, cur_id)
            if cur_acc is None:
                continue
            cur_cfg = AdapterRegistry.parse_config_json(cur_acc.drive_type, cur_acc.config_json, cur_acc.cookie)
            cur_fields = extract_account_role_fields(cur_cfg)
            if cur_fields["account_role"] == "sub_player":
                stack.extend(cur_fields["master_account_ids"])
    for target, t_cfg in targets_to_promote:
        t_cfg["account_role"] = "master"
        cur_mp = str(t_cfg.get("master_playback_policy") or "").strip().lower()
        if cur_mp not in MASTER_PLAYBACK_POLICIES or cur_mp == "master_storage_only":
            t_cfg["master_playback_policy"] = "master_fallback_only"
        target.config_json = json.dumps(t_cfg, ensure_ascii=False)
    if targets_to_promote:
        db.flush()


def guard_delete_master_account(
    db: Session,
    account: DriveAccount,
    *,
    force: bool = False,
    demote_sub_players: bool = False,
) -> list[dict[str, Any]]:
    """删除主号前守卫：默认阻断存在绑定子号的主号删除；确认后将子号降级为 standalone 并返回变更清单。"""
    bound_subs = list_bound_sub_players(db, int(account.id))
    if not bound_subs:
        return []
    if not force and not demote_sub_players:
        sub_names = [str(s.name or f"#{s.id}") for s in bound_subs]
        raise conflict(
            "DRIVE_ACCOUNT_IN_USE",
            f"主号「{account.name}」仍绑定 {len(bound_subs)} 个播放子号（{'、'.join(sub_names[:5])}），请先解绑或确认降级子号后再删除",
            detail=json.dumps({"绑定播放子号": len(bound_subs), "sub_player_names": sub_names}, ensure_ascii=False),
        )
    demoted: list[dict[str, Any]] = []
    del_mid = int(account.id)
    for sub in bound_subs:
        cfg = AdapterRegistry.parse_config_json(sub.drive_type, sub.config_json, sub.cookie)
        rem_mids = [m for m in normalize_master_account_ids(cfg.get("master_account_ids"), cfg.get("master_account_id")) if m != del_mid]
        if rem_mids:
            # 共享子号仍绑定其他主号：仅摘除已删主号，不误降级为独立号
            cfg["master_account_ids"] = rem_mids
            cfg["master_account_id"] = rem_mids[0]
        else:
            cfg["account_role"] = "standalone"
            cfg.pop("master_account_id", None)
            cfg.pop("master_account_ids", None)
        sub.config_json = json.dumps(cfg, ensure_ascii=False)
        demoted.append(
            {
                "account_id": int(sub.id),
                "drive_type": str(sub.drive_type or ""),
                "account_name": str(sub.name or ""),
            }
        )
    db.flush()
    return demoted


def can_share_189_family_fid(owner_meta: Any, target_meta: Any) -> bool:
    """WP-1.4: 仅天翼 189 主号与子号显式同处 family 空间且共享同一非空 family_id 时才允许零拷贝复用 fileId。"""
    if owner_meta is None or target_meta is None:
        return False
    dt_a = str(getattr(owner_meta, "drive_type", "") or "").strip().lower()
    dt_b = str(getattr(target_meta, "drive_type", "") or "").strip().lower()
    if dt_a != "cloud189" or dt_b != "cloud189":
        return False
    ss_a = str(getattr(owner_meta, "storage_space", "personal") or "personal").strip().lower()
    ss_b = str(getattr(target_meta, "storage_space", "personal") or "personal").strip().lower()
    if ss_a != "family" or ss_b != "family":
        return False
    fam_a = str(getattr(owner_meta, "family_id", "") or "").strip()
    fam_b = str(getattr(target_meta, "family_id", "") or "").strip()
    return bool(fam_a and fam_a == fam_b)


def apply_batch_role_updates(
    db: Session,
    acc: DriveAccount,
    cfg: dict[str, Any],
    *,
    account_role: str | None = None,
    master_account_id: int | None = None,
    master_account_ids: list[int] | None = None,
    master_playback_policy: str | None = None,
    offload_mode: str | None = None,
    replica_cache_dir: str | None = None,
    replica_quota_gb: int | None = None,
    storage_space: str | None = None,
) -> dict[str, Any]:
    """在批量 update_routing 中按需写入并强校验角色与主/子号分流字段（显式替换而非残留旧多主绑定）。"""
    touched = False
    if master_account_ids is not None:
        mids = normalize_master_account_ids(master_account_ids)
        cfg["master_account_ids"] = mids
        cfg["master_account_id"] = mids[0] if mids else None
        touched = True
    elif master_account_id is not None:
        mids = normalize_master_account_ids(None, master_account_id)
        cfg["master_account_ids"] = mids
        cfg["master_account_id"] = mids[0] if mids else None
        touched = True
    for key, val in (
        ("account_role", account_role),
        ("master_playback_policy", master_playback_policy),
        ("offload_mode", offload_mode),
        ("replica_cache_dir", replica_cache_dir),
        ("replica_quota_gb", replica_quota_gb),
        ("storage_space", storage_space),
    ):
        if val is not None:
            cfg[key] = val
            touched = True
    if touched:
        normalize_and_validate_role_config(db, drive_type=str(acc.drive_type or ""), config=cfg, account_id=int(acc.id))
    return cfg


def prepare_atomic_master_promotion(
    db: Session,
    *,
    promote_master_account_id: int | None,
    drive_type: str,
    config: dict[str, Any] | None,
) -> tuple[dict[str, Any] | None, DriveAccount | None]:
    """v3.3.2 (UNI-INV-1 / UNI-INV-4): 同一事务内原子升格 standalone -> master(master_fallback_only) 供新 sub_player 绑定。

    原账号 id / name / 扫描根目录 / 凭据 100% 不变（守住 INV-37/38 零 STRM 抖动），
    调用方须在 `with db.begin_nested():` 内执行并在异常时 `db.expire(promoted)` 以确保任意子号失败整笔回滚。
    """
    if promote_master_account_id is None:
        return config, None
    cfg = dict(config or {}) if isinstance(config, dict) else {}
    role = str(cfg.get("account_role") or "").strip().lower()
    if role != "sub_player":
        raise bad_request("VALIDATION_ERROR", "仅新建播放子号（sub_player）时支持 promote_master_account_id 原子升格主号")
    mid = int(promote_master_account_id)
    target = db.get(DriveAccount, mid)
    if target is None:
        raise bad_request("VALIDATION_ERROR", f"待升格的目标主号 #{mid} 不存在")
    if not bool(getattr(target, "enabled", False)):
        raise bad_request("VALIDATION_ERROR", f"目标账号「{target.name}」已禁用，无法升格为主号")
    dt = str(drive_type or "").strip().lower()
    if str(target.drive_type or "").strip().lower() != dt:
        raise bad_request(
            "VALIDATION_ERROR",
            f"跨网盘升格被拒绝：新子号为 {dt}，但目标账号「{target.name}」为 {target.drive_type}",
        )
    t_cfg = AdapterRegistry.parse_config_json(target.drive_type, target.config_json, target.cookie)
    t_role = extract_account_role_fields(t_cfg)["account_role"]
    if t_role in NON_INGEST_DRIVE_ROLES:
        raise bad_request("VALIDATION_ERROR", f"目标账号「{target.name}」为播放子号或纯秒传灾备盘，不可升格为主号")
    promoted: DriveAccount | None = None
    if t_role == "standalone":
        t_cfg["account_role"] = "master"
        # 无条件强制覆写为 master_fallback_only，清除历史残留 master_storage_only 防 503 断播
        t_cfg["master_playback_policy"] = "master_fallback_only"
        target.config_json = json.dumps(t_cfg, ensure_ascii=False)
        db.flush()
        promoted = target
    cfg["master_account_id"] = mid
    return cfg, promoted


def demote_orphaned_masters_if_unbound(
    db: Session,
    detached_master_ids: set[int] | list[int] | tuple[int, ...],
    *,
    exclude_sub_account_id: int | None = None,
) -> list[tuple[int, str]]:
    """子号解绑或删除后，若原主号已无任何剩余播放子号且未显式锁定纯存储禁播，则自动回归常规号（standalone），消除误导性“0 子号空主号”。"""
    candidate_ids = sorted({int(x) for x in (detached_master_ids or ()) if int(x) > 0})
    if not candidate_ids:
        return []
    all_rows = db.execute(select(DriveAccount).order_by(DriveAccount.id.asc())).scalars().all()
    by_id: dict[int, DriveAccount] = {int(r.id): r for r in all_rows}
    bound_counts: dict[int, int] = {}
    for row in all_rows:
        rid = int(row.id)
        if exclude_sub_account_id is not None and rid == int(exclude_sub_account_id):
            continue
        r_cfg = AdapterRegistry.parse_config_json(row.drive_type, row.config_json, row.cookie)
        r_fields = extract_account_role_fields(r_cfg if isinstance(r_cfg, dict) else {})
        if r_fields["account_role"] == "sub_player":
            for mid in r_fields["master_account_ids"]:
                bound_counts[int(mid)] = bound_counts.get(int(mid), 0) + 1
    demoted: list[tuple[int, str]] = []
    for mid in candidate_ids:
        if bound_counts.get(mid, 0) > 0:
            continue
        master_acc = by_id.get(mid)
        if master_acc is None:
            continue
        stored_raw = str(getattr(master_acc, "_config_json_stored", "") or "").strip()
        decrypted = str(master_acc.config_json or "").strip()
        if stored_raw and not decrypted:
            continue
        try:
            m_cfg = json.loads(decrypted) if decrypted else {}
        except (TypeError, ValueError) as exc:
            logger.debug("demote_orphaned_masters skip corrupt config id=%s err=%s", mid, exc)
            continue
        if not isinstance(m_cfg, dict):
            continue
        m_fields = extract_account_role_fields(m_cfg)
        if m_fields["account_role"] != "master":
            continue
        # 保留显式设为 master_storage_only 的主号（交由全拓扑护栏校验是否具备跨盘 CAS 兜底）
        if m_fields.get("master_playback_policy_explicit") == "master_storage_only":
            continue
        m_cfg["account_role"] = "standalone"
        m_cfg.pop("master_playback_policy", None)
        master_acc.config_json = json.dumps(m_cfg, ensure_ascii=False)
        demoted.append((mid, str(master_acc.name or f"#{mid}")))
    if demoted:
        db.flush()
    return demoted


def demote_detached_sub_masters(
    db: Session,
    old_cfg: dict[str, Any] | None,
    new_cfg: dict[str, Any] | None,
    *,
    exclude_sub_account_id: int | None = None,
) -> list[tuple[int, str]]:
    """对比变更前后的子号配置，自动释放已无任何绑定子号的原主号（未显式锁定纯存储禁播时回归 standalone）。"""
    old_f = extract_account_role_fields(old_cfg if isinstance(old_cfg, dict) else {})
    if old_f["account_role"] != "sub_player":
        return []
    old_mids = set(old_f["master_account_ids"])
    new_f = extract_account_role_fields(new_cfg if isinstance(new_cfg, dict) else {}) if isinstance(new_cfg, dict) else None
    new_mids = set(new_f["master_account_ids"]) if (new_f and new_f["account_role"] == "sub_player") else set()
    detached = old_mids - new_mids
    if not detached:
        return []
    db.flush()
    return demote_orphaned_masters_if_unbound(db, detached, exclude_sub_account_id=exclude_sub_account_id)


def build_role_invalidation_accounts(
    account: DriveAccount | None,
    *,
    account_id: int | None = None,
    drive_type: str | None = None,
    account_name: str | None = None,
    old_account_name: str | None = None,
    account_deleted: bool = False,
    extra_accounts: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """构造主/子号变更时的 Go 数据面即时驱逐清单（含 sub_player 对应 master_account_id 与降级子号）。"""
    items: list[dict[str, Any]] = []
    seen_ids: set[int] = set()
    eff_aid = (int(getattr(account, "id", 0) or 0) or None) if account is not None else (int(account_id) if account_id else None)
    eff_dt = (str(getattr(account, "drive_type", "") or "").strip() or None) if account is not None else (str(drive_type or "").strip() or None)
    eff_name = (str(getattr(account, "name", "") or "").strip() or None) if account is not None else (str(account_name or "").strip() or None)
    if eff_aid is not None:
        seen_ids.add(eff_aid)
        items.append({
            "account_id": eff_aid,
            "drive_type": eff_dt,
            "account_name": eff_name,
            "old_account_name": str(old_account_name or "").strip() or None,
            "evict_account_links": True,
            "account_deleted": bool(account_deleted),
        })
    if account is not None:
        cfg = AdapterRegistry.parse_config_json(str(account.drive_type or ""), account.config_json, account.cookie)
        fields = extract_account_role_fields(cfg)
        for mid in fields.get("master_account_ids") or []:
            if int(mid) not in seen_ids:
                seen_ids.add(int(mid))
                items.append({
                    "account_id": int(mid),
                    "drive_type": eff_dt,
                    "evict_account_links": True,
                    "account_deleted": False,
                })
    for ex in extra_accounts or []:
        ex_id = int(ex.get("account_id") or 0)
        if ex_id > 0 and ex_id not in seen_ids:
            seen_ids.add(ex_id)
            items.append({
                "account_id": ex_id,
                "drive_type": ex.get("drive_type") or eff_dt,
                "account_name": ex.get("account_name"),
                "evict_account_links": True,
                "account_deleted": False,
            })
    return items


def ensure_account_allows_ingest(
    db: Session,
    *,
    account_name: str | None = None,
    account: DriveAccount | None = None,
    scene: str = "该功能",
) -> None:
    """统一拦截纯秒传灾备盘（cas_backup）与只读播放子号（sub_player）参与入库/监控/离线/同步源。"""
    row = account
    if row is None:
        clean_name = str(account_name or "").strip()
        if not clean_name:
            return
        row = db.execute(select(DriveAccount).where(DriveAccount.name == clean_name)).scalars().first()
    if row is None:
        return
    role = get_account_role(row)
    if is_non_ingest_role(role):
        role_label = "纯秒传灾备盘" if role == "cas_backup" else "只读播放子号"
        raise bad_request(
            "DRIVE_ACCOUNT_ROLE_FORBIDDEN",
            f"账号「{row.name}」为{role_label}，不可用于{scene}；如需启用请先在网盘账号页切换为主力盘",
        )

