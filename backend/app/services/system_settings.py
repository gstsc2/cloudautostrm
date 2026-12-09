from __future__ import annotations

import json
import logging
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.system_config import SystemConfig


logger = logging.getLogger(__name__)

SAVE_RULE_CONFIG_KEY = "save_rules"
MONITOR_ORGANIZE_CONFIG_KEY = "monitor_organize"
DRAMA_QUALITY_POLICY_CONFIG_KEY = "drama_quality_policy"


def _load_json(payload: str | None) -> dict[str, Any]:
    if not payload:
        return {}
    try:
        data = json.loads(payload)
    except Exception as _exc:
        logger.debug("handled exception at services/system_settings.py:24: %s", _exc)
        return {}
    return data if isinstance(data, dict) else {}


def get_or_create_system_config(db: Session, *, config_key: str) -> SystemConfig:
    item = db.execute(select(SystemConfig).where(SystemConfig.config_key == str(config_key)).limit(1)).scalars().first()
    if item is not None:
        return item
    item = SystemConfig(config_key=str(config_key), config_json=json.dumps({}, ensure_ascii=False))
    db.add(item)
    db.flush()
    return item


def load_save_rule_config(item: SystemConfig) -> dict[str, object]:
    raw = _load_json(item.config_json)
    return {
        "enable_skip_transferred_history": bool(raw.get("enable_skip_transferred_history") or False),
    }


def get_save_rule_runtime_config(db: Session) -> dict[str, object]:
    item = get_or_create_system_config(db, config_key=SAVE_RULE_CONFIG_KEY)
    return load_save_rule_config(item)


def update_save_rule_config(db: Session, *, payload: dict[str, Any]) -> SystemConfig:
    item = get_or_create_system_config(db, config_key=SAVE_RULE_CONFIG_KEY)
    raw = _load_json(item.config_json)
    if "enable_skip_transferred_history" in payload and payload.get("enable_skip_transferred_history") is not None:
        raw["enable_skip_transferred_history"] = bool(payload.get("enable_skip_transferred_history"))
    item.config_json = json.dumps(raw, ensure_ascii=False)
    db.flush()
    return item


def _read_monitor_organize_payload(db: Session) -> dict[str, Any]:
    """纯只读读取 monitor_organize SystemConfig，行不存在直接返回 {}，严禁隐式 INSERT/flush 触发写锁。"""
    item = (
        db.execute(select(SystemConfig).where(SystemConfig.config_key == MONITOR_ORGANIZE_CONFIG_KEY).limit(1))
        .scalars()
        .first()
    )
    if item is None:
        return {}
    return _load_json(item.config_json)


def _monitor_organize_payload(db: Session) -> tuple[Any, dict[str, Any]]:
    item = get_or_create_system_config(db, config_key=MONITOR_ORGANIZE_CONFIG_KEY)
    return item, _load_json(item.config_json)


def get_variety_episode_mode(db: Session) -> str:
    """F-149：读取综艺集号策略。DB 配置 > 环境变量 > 默认（per_period）。"""
    from app.services.monitor_organize.episode_seq import (
        DEFAULT_VARIETY_EPISODE_MODE,
        normalize_variety_mode,
    )

    raw = _read_monitor_organize_payload(db)
    stored = raw.get("variety_episode_mode")
    if stored:
        return normalize_variety_mode(stored)
    try:
        from app.core.settings import settings

        return normalize_variety_mode(getattr(settings, "monitor_variety_episode_mode", ""))
    except Exception as exc:  # 读环境变量失败不影响整理，回落默认
        logger.warning("读取 MONITOR_VARIETY_EPISODE_MODE 失败，使用默认值：%s", exc)
        return DEFAULT_VARIETY_EPISODE_MODE


def get_variety_episode_mode_with_source(db: Session) -> tuple[str, str]:
    """返回 (mode, source)，source ∈ {db, env, default}，供接口回显用。"""
    from app.services.monitor_organize.episode_seq import (
        DEFAULT_VARIETY_EPISODE_MODE,
        normalize_variety_mode,
    )

    raw = _read_monitor_organize_payload(db)
    if raw.get("variety_episode_mode"):
        return normalize_variety_mode(raw.get("variety_episode_mode")), "db"
    try:
        from app.core.settings import settings

        env_value = str(getattr(settings, "monitor_variety_episode_mode", "") or "").strip()
    except Exception as exc:
        logger.warning("读取 MONITOR_VARIETY_EPISODE_MODE 失败：%s", exc)
        env_value = ""
    if env_value:
        return normalize_variety_mode(env_value), "env"
    return DEFAULT_VARIETY_EPISODE_MODE, "default"


def update_variety_episode_mode(db: Session, *, mode: str) -> str:
    """写入综艺集号策略（非法值抛 ValueError，由路由层翻成 400）。"""
    from app.services.monitor_organize.episode_seq import VARIETY_EPISODE_MODES, normalize_variety_mode

    text = str(mode or "").strip().lower()
    if text not in VARIETY_EPISODE_MODES:
        raise ValueError(f"不支持的集号策略：{mode}（可选 {'/'.join(VARIETY_EPISODE_MODES)}）")
    item, raw = _monitor_organize_payload(db)
    raw["variety_episode_mode"] = normalize_variety_mode(text)
    item.config_json = json.dumps(raw, ensure_ascii=False)
    db.flush()
    return raw["variety_episode_mode"]


def get_variety_extra_config(db: Session) -> tuple[str, list[str]]:
    """v2.38.4 (Issue #4): 读取全局综艺加更/衍生版处理策略与自定义附加关键词（零迁移存储）。"""
    from app.services.monitor_organize.episode_seq import (
        normalize_variety_extra_keywords,
        normalize_variety_extra_policy,
    )

    raw = _read_monitor_organize_payload(db)
    policy = normalize_variety_extra_policy(raw.get("variety_extra_policy"))
    keywords = normalize_variety_extra_keywords(raw.get("variety_extra_keywords"))
    return policy, keywords


def update_variety_extra_config(
    db: Session,
    *,
    policy: str | None = None,
    keywords: list[str] | str | None = None,
) -> tuple[str, list[str]]:
    """v2.38.4 (Issue #4): 更新全局综艺加更/衍生版处理策略与自定义关键词。"""
    from app.services.monitor_organize.episode_seq import (
        VARIETY_EXTRA_POLICIES,
        normalize_variety_extra_keywords,
        normalize_variety_extra_policy,
    )

    item, raw = _monitor_organize_payload(db)
    if policy is not None:
        text = str(policy or "").strip().lower()
        if text not in VARIETY_EXTRA_POLICIES:
            raise ValueError(f"不支持的综艺加更版策略：{policy}（可选 {'/'.join(VARIETY_EXTRA_POLICIES)}）")
        raw["variety_extra_policy"] = normalize_variety_extra_policy(text)
    if keywords is not None:
        raw["variety_extra_keywords"] = normalize_variety_extra_keywords(keywords)
    item.config_json = json.dumps(raw, ensure_ascii=False)
    db.flush()
    return (
        normalize_variety_extra_policy(raw.get("variety_extra_policy")),
        normalize_variety_extra_keywords(raw.get("variety_extra_keywords")),
    )


def get_task_filter_overrides(db: Session, task_id: int) -> dict[str, Any]:
    """读取单条整理任务的过滤与加更覆盖配置（零 DB 迁移）。"""
    from app.services.monitor_organize.episode_seq import (
        VARIETY_EXTRA_POLICIES,
        normalize_exclude_keywords,
        normalize_variety_extra_keywords,
    )

    raw = _read_monitor_organize_payload(db)
    overrides = raw.get("task_variety_extra_overrides")
    if not isinstance(overrides, dict):
        return {
            "variety_extra_policy": None,
            "variety_extra_keywords": [],
            "exclude_keywords": [],
            "tmdb_season_skip_unmatched": False,
        }
    entry = overrides.get(str(int(task_id)))
    if not isinstance(entry, dict):
        return {
            "variety_extra_policy": None,
            "variety_extra_keywords": [],
            "exclude_keywords": [],
            "tmdb_season_skip_unmatched": False,
        }
    raw_pol = str(entry.get("policy") or "").strip().lower()
    pol = raw_pol if raw_pol in VARIETY_EXTRA_POLICIES else None
    kws = normalize_variety_extra_keywords(entry.get("keywords"))
    ex_kws = normalize_exclude_keywords(entry.get("exclude_keywords"))
    skip_unmatched = entry.get("tmdb_season_skip_unmatched") is True
    return {
        "variety_extra_policy": pol,
        "variety_extra_keywords": kws,
        "exclude_keywords": ex_kws,
        "tmdb_season_skip_unmatched": skip_unmatched,
    }


def get_task_variety_extra_override(db: Session, task_id: int) -> tuple[str | None, list[str]]:
    """读取单条整理任务的综艺加更/衍生版覆盖配置（None 表示继承全局）。"""
    ov = get_task_filter_overrides(db, task_id)
    return ov["variety_extra_policy"], ov["variety_extra_keywords"]


def set_task_variety_extra_override(
    db: Session,
    task_id: int,
    *,
    policy: str | None = None,
    keywords: list[str] | str | None = None,
    policy_set: bool = False,
    keywords_set: bool = False,
    exclude_keywords: list[str] | str | None = None,
    exclude_keywords_set: bool = False,
    tmdb_season_skip_unmatched: bool | None = None,
    tmdb_season_skip_unmatched_set: bool = False,
) -> tuple[str | None, list[str]]:
    """写入单条整理任务的综艺加更/衍生版及过滤覆盖配置（零 DB 迁移）。"""
    from app.services.monitor_organize.episode_seq import (
        VARIETY_EXTRA_POLICIES,
        normalize_exclude_keywords,
        normalize_variety_extra_keywords,
    )

    item, raw = _monitor_organize_payload(db)
    overrides = raw.get("task_variety_extra_overrides")
    if not isinstance(overrides, dict):
        overrides = {}
    key = str(int(task_id))
    cur = dict(overrides.get(key) or {}) if isinstance(overrides.get(key), dict) else {}
    if policy_set:
        raw_pol = str(policy or "").strip().lower()
        if not raw_pol:
            cur.pop("policy", None)
        elif raw_pol not in VARIETY_EXTRA_POLICIES:
            raise ValueError(f"不支持的综艺加更版策略：{policy}（可选 {'/'.join(VARIETY_EXTRA_POLICIES)}，留空=继承全局）")
        else:
            cur["policy"] = raw_pol
    if keywords_set:
        kws = normalize_variety_extra_keywords(keywords)
        if kws:
            cur["keywords"] = kws
        else:
            cur.pop("keywords", None)
    if exclude_keywords_set:
        ex_kws = normalize_exclude_keywords(exclude_keywords)
        if ex_kws:
            cur["exclude_keywords"] = ex_kws
        else:
            cur.pop("exclude_keywords", None)
    if tmdb_season_skip_unmatched_set:
        if tmdb_season_skip_unmatched is not None and not isinstance(tmdb_season_skip_unmatched, bool):
            raise ValueError("tmdb_season_skip_unmatched 必须为布尔值")
        if tmdb_season_skip_unmatched is True:
            cur["tmdb_season_skip_unmatched"] = True
        else:
            cur.pop("tmdb_season_skip_unmatched", None)
    if cur:
        overrides[key] = cur
    else:
        overrides.pop(key, None)
    raw["task_variety_extra_overrides"] = overrides
    item.config_json = json.dumps(raw, ensure_ascii=False)
    db.flush()
    return get_task_variety_extra_override(db, task_id)


def delete_task_variety_extra_override(db: Session, task_id: int) -> bool:
    """删除整理任务时同步清理 task_variety_extra_overrides 残留键，防止后续 task_id 复用串配置。"""
    item, raw = _monitor_organize_payload(db)
    overrides = raw.get("task_variety_extra_overrides")
    if not isinstance(overrides, dict):
        return False
    key = str(int(task_id))
    if key not in overrides:
        return False
    overrides.pop(key, None)
    raw["task_variety_extra_overrides"] = overrides
    item.config_json = json.dumps(raw, ensure_ascii=False)
    db.flush()
    return True


def resolve_task_variety_extra_config(db: Session, task_id: int) -> tuple[str, list[str]]:
    """解析整理任务最终生效的 (variety_extra_policy, variety_extra_keywords)：任务级 > 全局。"""
    g_policy, g_kws = get_variety_extra_config(db)
    t_policy, t_kws = get_task_variety_extra_override(db, task_id)
    eff_policy = t_policy or g_policy
    eff_kws = list(g_kws)
    for kw in t_kws:
        if kw not in eff_kws:
            eff_kws.append(kw)
    return eff_policy, eff_kws


TV_SPECIAL_POLICIES = ("season00", "same_season", "exclude")
NAMING_STYLE_PRESETS = ("standard", "multi_version", "custom")
MAX_CUSTOM_NAMING_TEMPLATES = 20


def _normalize_custom_naming_templates(raw_list: Any) -> list[dict[str, str]]:
    """规范化自定义命名模板集合，确保每条均有唯一 id、非空名称与模板字符串。"""
    if not isinstance(raw_list, list):
        return []
    result: list[dict[str, str]] = []
    seen_ids: set[str] = set()
    for idx, entry in enumerate(raw_list):
        if len(result) >= MAX_CUSTOM_NAMING_TEMPLATES:
            break
        if not isinstance(entry, dict):
            continue
        tpl_id = str(entry.get("id") or f"custom_{idx + 1}").strip()[:64]
        if not tpl_id or tpl_id in seen_ids:
            continue
        name = str(entry.get("name") or "").strip()[:60]
        tv_tpl = str(entry.get("tv_template") or "").strip()[:240]
        movie_tpl = str(entry.get("movie_template") or "").strip()[:240]
        if not name or (not tv_tpl and not movie_tpl):
            continue
        seen_ids.add(tpl_id)
        result.append(
            {
                "id": tpl_id,
                "name": name,
                "tv_template": tv_tpl or "{title}.S{season}E{episode}{ext}",
                "movie_template": movie_tpl or "{title_dot}.{year}{ext}",
            }
        )
    return result


def get_naming_center_advanced_config(db: Session) -> dict[str, Any]:
    """v2.39.11 / v2.42.0: 读取「识别与命名中心」扩展策略（零 DB 迁移，复用 monitor_organize_settings JSON）。"""
    raw = _read_monitor_organize_payload(db)
    tv_sp = str(raw.get("tv_special_policy") or "season00").strip().lower()
    if tv_sp not in TV_SPECIAL_POLICIES:
        tv_sp = "season00"
    style = str(raw.get("naming_style_preset") or "standard").strip().lower()
    if style not in NAMING_STYLE_PRESETS:
        style = "standard"
    custom_templates = _normalize_custom_naming_templates(raw.get("custom_naming_templates"))
    active_custom_id = str(raw.get("active_custom_template_id") or "").strip() or None
    if active_custom_id and not any(t["id"] == active_custom_id for t in custom_templates):
        active_custom_id = None
    return {
        "naming_style_preset": style,
        "tv_special_policy": tv_sp,
        "allow_hdr_variants_coexist": bool(raw.get("allow_hdr_variants_coexist", False)),
        "restore_disguised_iso": bool(raw.get("restore_disguised_iso", False)),
        "custom_naming_templates": custom_templates,
        "active_custom_template_id": active_custom_id,
    }


def resolve_custom_naming_template(db: Session, template_id: str | None) -> dict[str, str] | None:
    """v2.60.1: 按 ID 精确查询「识别与命名中心 → 我的自定义模板方案」；空串或已删除返回 None。"""
    tid = str(template_id or "").strip()
    if not tid:
        return None
    cfg = get_naming_center_advanced_config(db)
    for tpl in cfg.get("custom_naming_templates") or []:
        if isinstance(tpl, dict) and str(tpl.get("id") or "").strip() == tid:
            return {
                "id": str(tpl["id"]),
                "name": str(tpl["name"]),
                "tv_template": str(tpl["tv_template"]),
                "movie_template": str(tpl["movie_template"]),
            }
    return None


def update_naming_center_advanced_config(
    db: Session,
    *,
    naming_style_preset: str | None = None,
    tv_special_policy: str | None = None,
    allow_hdr_variants_coexist: bool | None = None,
    restore_disguised_iso: bool | None = None,
    custom_naming_templates: list[dict[str, Any]] | None = None,
    active_custom_template_id: str | None = None,
    clear_active_custom_template_id: bool = False,
) -> dict[str, Any]:
    """v2.39.11 / v2.42.0: 保存「识别与命名中心」扩展策略（含多套自定义命名模板与重命名）。"""
    item, raw = _monitor_organize_payload(db)
    if naming_style_preset is not None:
        st = str(naming_style_preset or "").strip().lower()
        if st not in NAMING_STYLE_PRESETS:
            raise ValueError(f"不支持的命名风格预设：{naming_style_preset}（可选 {'/'.join(NAMING_STYLE_PRESETS)}）")
        raw["naming_style_preset"] = st
    if tv_special_policy is not None:
        sp = str(tv_special_policy or "").strip().lower()
        if sp not in TV_SPECIAL_POLICIES:
            raise ValueError(f"不支持的剧集/动漫特别篇策略：{tv_special_policy}（可选 {'/'.join(TV_SPECIAL_POLICIES)}）")
        raw["tv_special_policy"] = sp
    if allow_hdr_variants_coexist is not None:
        raw["allow_hdr_variants_coexist"] = bool(allow_hdr_variants_coexist)
    if restore_disguised_iso is not None:
        raw["restore_disguised_iso"] = bool(restore_disguised_iso)
    if custom_naming_templates is not None:
        raw["custom_naming_templates"] = _normalize_custom_naming_templates(custom_naming_templates)
    if clear_active_custom_template_id:
        raw["active_custom_template_id"] = None
    elif active_custom_template_id is not None:
        raw["active_custom_template_id"] = str(active_custom_template_id or "").strip()[:64] or None
    item.config_json = json.dumps(raw, ensure_ascii=False)
    db.flush()
    return get_naming_center_advanced_config(db)


def get_drama_quality_policy(db: Session) -> dict[str, Any]:
    """v2.59.0 Stage 1: 读取全局与分档画质策略（只读无副作用，缺失时返回默认关闭配置）。"""
    from app.services.drama_quality_policy import normalize_drama_quality_policy

    item = (
        db.execute(select(SystemConfig).where(SystemConfig.config_key == DRAMA_QUALITY_POLICY_CONFIG_KEY).limit(1))
        .scalars()
        .first()
    )
    raw = _load_json(item.config_json) if item is not None else {}
    return normalize_drama_quality_policy(raw, strict=False)


def update_drama_quality_policy(db: Session, *, payload: dict[str, Any]) -> dict[str, Any]:
    """v2.59.0 Stage 1: 校验并保存全局与分档画质策略（保留未触碰子字段，拒绝未知键/显式 null/非整型 float）。"""
    from app.services.drama_quality_policy import VALID_PROFILES, normalize_drama_quality_policy

    if not isinstance(payload, dict):
        raise ValueError("drama_quality_policy 配置必须为 JSON 对象")

    allowed_top = {"enabled", "scope", "defaults", "profiles"}
    unknown_top = sorted(str(k) for k in payload.keys() if k not in allowed_top)
    if unknown_top:
        raise ValueError(f"drama_quality_policy 包含未知字段：{', '.join(unknown_top)}")

    existing_item = (
        db.execute(select(SystemConfig).where(SystemConfig.config_key == DRAMA_QUALITY_POLICY_CONFIG_KEY).limit(1))
        .scalars()
        .first()
    )
    current = normalize_drama_quality_policy(
        _load_json(existing_item.config_json) if existing_item is not None else {},
        strict=False,
    )
    merged: dict[str, Any] = dict(current)

    for top_key in ("enabled", "scope"):
        if top_key in payload:
            merged[top_key] = payload[top_key]

    if "defaults" in payload:
        in_defaults = payload.get("defaults")
        if not isinstance(in_defaults, dict):
            raise ValueError("defaults 必须为 JSON 对象")
        next_defaults = dict(current["defaults"])
        for dk, dv in in_defaults.items():
            if dk in ("upgrade_min_bytes_mb", "max_file_size_gb"):
                if not isinstance(dv, dict):
                    raise ValueError(f"defaults.{dk} 必须为 JSON 对象")
                sub = dict(next_defaults.get(dk) or {})
                sub.update(dv)
                next_defaults[dk] = sub
            else:
                next_defaults[dk] = dv
        merged["defaults"] = next_defaults

    if "profiles" in payload:
        in_profiles = payload.get("profiles")
        if not isinstance(in_profiles, dict):
            raise ValueError("profiles 必须为 JSON 对象")
        next_profiles = {k: dict(v) for k, v in current["profiles"].items()}
        for pk, pv in in_profiles.items():
            if pk not in VALID_PROFILES:
                raise ValueError(f"不支持的分档键：{pk!r}（允许：{', '.join(VALID_PROFILES)}）")
            if not isinstance(pv, dict):
                raise ValueError(f"profiles.{pk} 必须为 JSON 对象")
            next_profiles[pk].update(pv)
        merged["profiles"] = next_profiles

    validated = normalize_drama_quality_policy(merged, strict=True)
    item = existing_item or get_or_create_system_config(db, config_key=DRAMA_QUALITY_POLICY_CONFIG_KEY)
    item.config_json = json.dumps(validated, ensure_ascii=False)
    db.flush()
    return validated
