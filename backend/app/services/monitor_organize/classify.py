"""分类规则：按 media_type 分组、按 sort_order 顺序匹配，第一个命中的规则胜出。

规则 match 语义（PLAN §2.2）：
    {"genre_ids": [16], "original_language": ["zh"], "origin_country": ["CN"]}
三个键都是可选的命中条件，键与键是「与」，列表内部是「或」；
match 为空（None/{}）表示兜底规则，必然会命中——所以每种 media_type 的最后一条
应当是一条兜底规则（默认规则表里是「未分类」）。
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import logging
from typing import Any, Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.category_rule import CategoryRule
from app.services.media_parser.types import is_video_filename

logger = logging.getLogger(__name__)

MEDIA_TYPES = ("movie", "tv")


@dataclass(frozen=True)
class CategoryRuleSnapshot:
    """不可变分类规则快照（纯 Python 值对象，零 ORM Session 引用，可安全跨线程池共享）。"""

    id: int | None
    media_type: str
    name: str
    target: str
    match_json: str | None
    sort_order: int = 0
    enabled: bool = True


CategoryRuleLike = CategoryRule | CategoryRuleSnapshot


def snapshot_rule(rule: CategoryRuleLike) -> CategoryRuleSnapshot:
    if isinstance(rule, CategoryRuleSnapshot):
        return rule
    return CategoryRuleSnapshot(
        id=getattr(rule, "id", None),
        media_type=str(getattr(rule, "media_type", "") or ""),
        name=str(getattr(rule, "name", "") or ""),
        target=str(getattr(rule, "target", "") or ""),
        match_json=getattr(rule, "match_json", None),
        sort_order=int(getattr(rule, "sort_order", 0) or 0),
        enabled=bool(getattr(rule, "enabled", True)),
    )


def snapshot_rules_by_type(
    rules_by_type: dict[str, Sequence[CategoryRuleLike]] | None,
) -> dict[str, list[CategoryRuleSnapshot]]:
    out: dict[str, list[CategoryRuleSnapshot]] = {}
    for mt, rules in (rules_by_type or {}).items():
        out[str(mt)] = [snapshot_rule(r) for r in (rules or ())]
    return out

# 默认规则表：target 是「相对目标根的多段路径」，与通用媒体库结构一致：
#   /媒体库/电影/{动画电影, 国语电影, 外语电影}
#   /媒体库/电视剧/{综艺, 日韩剧, 欧美剧, 国漫, 国产剧, 纪录片, 日番, 儿童}
# 顺序很重要：越是特殊条件越靠前（国漫/日番要排在通用动画前面），最后一条必须是兜底规则。
DEFAULT_CATEGORY_RULES: dict[str, list[dict[str, Any]]] = {
    "movie": [
        {
            "name": "动画电影",
            "target": "电影/动画电影",
            "match": {"genre_ids": [16]},
        },
        {
            "name": "国语电影",
            "target": "电影/国语电影",
            "match": {"original_language": ["zh", "cn", "bo"], "origin_country": ["CN", "HK", "TW"]},
        },
        {
            "name": "外语电影",
            "target": "电影/外语电影",
            "match": {},
        },
    ],
    "tv": [
        {
            "name": "国漫",
            "target": "电视剧/国漫",
            "match": {"genre_ids": [16], "origin_country": ["CN", "HK", "TW"]},
        },
        {
            "name": "日番",
            "target": "电视剧/日番",
            "match": {"genre_ids": [16], "origin_country": ["JP"]},
        },
        {
            "name": "纪录片",
            "target": "电视剧/纪录片",
            "match": {"genre_ids": [99]},
        },
        {
            "name": "儿童",
            "target": "电视剧/儿童",
            "match": {"genre_ids": [10762]},
        },
        {
            "name": "综艺",
            "target": "电视剧/综艺",
            "match": {"genre_ids": [10764, 10767]},
        },
        {
            "name": "国产剧",
            "target": "电视剧/国产剧",
            "match": {"original_language": ["zh", "cn"], "origin_country": ["CN", "HK", "TW"]},
        },
        {
            "name": "日韩剧",
            "target": "电视剧/日韩剧",
            "match": {"original_language": ["ko", "ja"], "origin_country": ["KR", "JP"]},
        },
        {
            "name": "欧美剧",
            "target": "电视剧/欧美剧",
            "match": {"origin_country": ["US", "GB", "CA", "AU", "NZ", "FR", "DE", "ES", "IT", "IE"]},
        },
        {
            "name": "未分类",
            "target": "电视剧/未分类",
            "match": {},
        },
    ],
}

# 旧版默认规则（target 只有单段）：升级时用它判断「这条规则是系统种的还是用户改过的」。
LEGACY_DEFAULT_TARGETS: dict[str, set[str]] = {
    "movie": {"动画电影", "华语电影", "外语电影"},
    "tv": {"国漫", "日番", "动画剧集", "纪录片", "儿童", "综艺", "国产剧", "日韩剧", "欧美剧", "未分类"},
}


def _load_match(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except Exception:
        logger.warning("分类规则 match_json 解析失败：%s", raw)
        return {}
    return parsed if isinstance(parsed, dict) else {}


def rule_to_dict(rule: CategoryRuleLike) -> dict[str, Any]:
    return {
        "id": rule.id,
        "media_type": rule.media_type,
        "name": rule.name,
        "target": rule.target,
        "match": _load_match(rule.match_json),
        "sort_order": rule.sort_order,
        "enabled": bool(rule.enabled),
    }


def seed_default_rules(db: Session) -> int:
    """某个 media_type 下一条规则都没有时补种默认规则（保证开箱即用）。返回写入条数。"""
    created = 0
    for media_type, rules in DEFAULT_CATEGORY_RULES.items():
        existing = db.scalar(select(CategoryRule.id).where(CategoryRule.media_type == media_type).limit(1))
        if existing is not None:
            continue
        for index, item in enumerate(rules):
            db.add(
                CategoryRule(
                    media_type=media_type,
                    name=item["name"],
                    target=item["target"],
                    match_json=json.dumps(item.get("match") or {}, ensure_ascii=False),
                    sort_order=index,
                    enabled=True,
                )
            )
            created += 1
    if created:
        db.flush()
        logger.info("已写入默认分类规则 %s 条", created)
    return created


def find_rule_by_name(rules: Sequence[CategoryRuleLike], name: str) -> CategoryRuleLike | None:
    """按分类名找规则（没有 TMDB 元数据时，`is_variety` 这类强信号直接兜到「综艺」）。"""
    target = str(name or "").strip()
    if not target:
        return None
    for rule in rules:
        if (rule.name or "").strip() == target and (rule.enabled is not False):
            return rule
    return None


def find_rule_by_target(rules: Sequence[CategoryRuleLike], target: str) -> CategoryRuleLike | None:
    """按目标路径找规则（同样用于强信号兜底：知道该落 `电视剧/综艺` 时不必再看元数据）。"""
    wanted = str(target or "").strip().strip("/")
    if not wanted:
        return None
    for rule in rules:
        if (rule.target or "").strip().strip("/") == wanted and (rule.enabled is not False):
            return rule
    return None


def path_segments(*paths: str) -> set[str]:
    """把父目录/库根拆成目录名集合（用于路径强先验匹配）。"""
    segments: set[str] = set()
    for raw in paths:
        for segment in str(raw or "").replace("\\", "/").split("/"):
            key = segment.strip()
            if key:
                segments.add(key)
    return segments


_FALLBACK_PATH_PRIOR_SEGMENTS = frozenset(
    {"未分类", "未分类电影", "未分类剧集", "未分类电视剧", "uncategorized"}
)


def match_rule_by_path(rules: Sequence[CategoryRuleLike], segments: set[str]) -> CategoryRuleLike | None:
    """路径强先验：父路径里出现某规则的分类目录名（综艺/韩剧/国漫…）就按它分类。

    规则的 `target` 末段就是分类目录名（`电视剧/综艺` → 综艺），拿它和真实目录名比对。
    手动整理传完整视频路径，路径匹配是最后一步，此时才允许使用兜底分类。
    D-40: 必须跳过 `match` 条件为空的兜底规则（如「未分类」「外语电影」兜底）以及末段为「未分类/未分类电影」
    的非有效分类目录，防止落入 `/电视剧/未分类` 的作品被路径先验永久锁死、无法通过 TMDB 重新归类。
    """
    if not segments:
        return None
    fallback = None
    for rule in rules:
        if rule.enabled is False:
            continue
        match_cfg = _load_match(rule.match_json)
        if not match_cfg:
            fallback = fallback or rule
            continue
        tail = (rule.target or "").strip().strip("/").split("/")[-1]
        rule_name = (rule.name or "").strip()
        if not tail:
            continue
        if tail.lower() in _FALLBACK_PATH_PRIOR_SEGMENTS or rule_name.lower() in _FALLBACK_PATH_PRIOR_SEGMENTS:
            continue
        if tail in segments:
            return rule
    # 监控和媒体库修复只传目录，必须继续留给后续 TMDB 规则匹配。
    if rules and any(is_video_filename(s, include_cas=True) or s.lower().endswith(".strm") for s in segments):
        return fallback or _type_bucket(rules[0].media_type)
    return None


def _type_bucket(media_type: str) -> CategoryRuleSnapshot:
    name = "电影" if media_type == "movie" else "电视剧"
    return CategoryRuleSnapshot(id=None, media_type=media_type, name=name, target=name, match_json=None)


def upgrade_legacy_defaults(db: Session) -> int:
    """把「旧版单段默认规则」升级成多段目标（电影/外语电影、电视剧/综艺）。

    只有当某个 media_type 下的规则全部还是旧版默认值时才会替换，
    用户自己改过的规则一律不动（防止把人工配置冲掉）。
    """
    replaced = 0
    for media_type, legacy_targets in LEGACY_DEFAULT_TARGETS.items():
        rules = list(
            db.scalars(
                select(CategoryRule)
                .where(CategoryRule.media_type == media_type)
                .order_by(CategoryRule.sort_order.asc(), CategoryRule.id.asc())
            )
        )
        if not rules:
            continue
        if any((rule.target or "").strip() not in legacy_targets for rule in rules):
            continue
        for rule in rules:
            db.delete(rule)
        db.flush()
        for index, item in enumerate(DEFAULT_CATEGORY_RULES[media_type]):
            db.add(
                CategoryRule(
                    media_type=media_type,
                    name=item["name"],
                    target=item["target"],
                    match_json=json.dumps(item.get("match") or {}, ensure_ascii=False),
                    sort_order=index,
                    enabled=True,
                )
            )
        replaced += len(rules)
    if replaced:
        db.flush()
        logger.info("已把 %s 条旧版默认分类规则升级为多段目标", replaced)
    return replaced


def load_rules(
    db: Session, *, media_type: str | None = None, create_defaults: bool = True
) -> dict[str, list[CategoryRuleSnapshot]]:
    """按 media_type 分组返回启用的不可变规则快照（按 sort_order、id 排序，零 ORM Session 引用）。"""
    if create_defaults:
        seed_default_rules(db)

    stmt = select(CategoryRule).where(CategoryRule.enabled.is_(True))
    if media_type:
        stmt = stmt.where(CategoryRule.media_type == media_type)
    stmt = stmt.order_by(CategoryRule.media_type, CategoryRule.sort_order, CategoryRule.id)

    grouped: dict[str, list[CategoryRuleSnapshot]] = {mt: [] for mt in MEDIA_TYPES}
    for rule in db.scalars(stmt):
        grouped.setdefault(rule.media_type, []).append(snapshot_rule(rule))
    if create_defaults and media_type in MEDIA_TYPES and not grouped[media_type]:
        # 自定义规则全部禁用时，单类型请求仍保留类型目录，不回写数据库。
        grouped[media_type].append(_type_bucket(media_type))
    return grouped


def replace_rules(db: Session, media_type: str, rules: list[dict[str, Any]]) -> list[CategoryRule]:
    """整体替换某个 media_type 下的规则（PUT /category-rules 用）。"""
    if media_type not in MEDIA_TYPES:
        raise ValueError(f"不支持的 media_type：{media_type}")

    for old in db.scalars(select(CategoryRule).where(CategoryRule.media_type == media_type)):
        db.delete(old)
    db.flush()

    created: list[CategoryRule] = []
    for index, item in enumerate(rules):
        rule = CategoryRule(
            media_type=media_type,
            name=str(item.get("name") or "").strip() or f"规则{index + 1}",
            target=str(item.get("target") or "").strip() or "未分类",
            match_json=json.dumps(item.get("match") or {}, ensure_ascii=False),
            sort_order=int(item.get("sort_order", index)),
            enabled=bool(item.get("enabled", True)),
        )
        db.add(rule)
        created.append(rule)
    db.flush()
    return created


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        return list(value)
    return [value]


def _match_one(match: dict[str, Any], details: dict[str, Any] | None) -> tuple[bool, str]:
    """返回 (是否命中, 命中说明)。"""
    details = details or {}
    conditions = 0
    reasons: list[str] = []

    wanted_genres = [int(g) for g in _as_list(match.get("genre_ids")) if str(g).strip() not in ("", "None")]
    if wanted_genres:
        conditions += 1
        actual_genres = {int(g) for g in _as_list(details.get("genre_ids")) if str(g).strip() not in ("", "None")}
        hit = actual_genres & set(wanted_genres)
        if not hit:
            return False, ""
        reasons.append(f"genre={sorted(hit)}")

    wanted_langs = [str(x).lower() for x in _as_list(match.get("original_language")) if str(x).strip()]
    if wanted_langs:
        conditions += 1
        actual_lang = str(details.get("original_language") or "").lower()
        if actual_lang not in wanted_langs:
            return False, ""
        reasons.append(f"language={actual_lang}")

    wanted_countries = [str(x).upper() for x in _as_list(match.get("origin_country")) if str(x).strip()]
    if wanted_countries:
        conditions += 1
        actual_countries = {str(c).upper() for c in _as_list(details.get("origin_country"))}
        hit_countries = actual_countries & set(wanted_countries)
        if not hit_countries:
            return False, ""
        reasons.append(f"country={sorted(hit_countries)}")

    if conditions == 0:
        return True, "兜底规则"
    return True, ", ".join(reasons)


def match_rule(rules: Sequence[CategoryRuleLike], details: dict[str, Any]) -> tuple[CategoryRuleLike | None, str]:
    """按顺序匹配，第一个命中即返回。返回 (规则, 命中说明)。"""
    for rule in rules:
        matched, reason = _match_one(_load_match(rule.match_json), details)
        if matched:
            return rule, reason
    return None, ""


def match_details(details: dict[str, Any] | None) -> dict[str, Any]:
    """把识别结果里的 details 规范化成匹配器认识的形状。"""
    if not details:
        return {}
    genres = details.get("genre_ids")
    if genres is None:
        genres = [g.get("id") for g in details.get("genres") or [] if isinstance(g, dict)]
    return {
        "genre_ids": [int(g) for g in _as_list(genres) if str(g).strip() not in ("", "None")],
        "original_language": details.get("original_language"),
        "origin_country": details.get("origin_country") or [],
    }


def resolve_target_dir(target_root: str, rule: CategoryRuleLike | None) -> str:
    """把 target_root 与规则里的 target 拼成网盘目标目录（避免双斜杠）。"""
    root = (target_root or "").rstrip("/")
    if rule is None or not (rule.target or "").strip():
        return root
    child = rule.target.strip().strip("/")
    return f"{root}/{child}" if root else child


__all__ = [
    "CategoryRuleSnapshot",
    "DEFAULT_CATEGORY_RULES",
    "LEGACY_DEFAULT_TARGETS",
    "MEDIA_TYPES",
    "load_rules",
    "match_details",
    "find_rule_by_name",
    "find_rule_by_target",
    "match_rule",
    "match_rule_by_path",
    "path_segments",
    "upgrade_legacy_defaults",
    "replace_rules",
    "resolve_target_dir",
    "rule_to_dict",
    "seed_default_rules",
    "snapshot_rule",
    "snapshot_rules_by_type",
]
