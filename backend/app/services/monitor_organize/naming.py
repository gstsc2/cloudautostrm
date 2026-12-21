"""命名：模板渲染 + 自定义识别词替换。

命名模板分两类，与现网 `/api/media-organize/settings` 保持一致：
- 目录模板：movie_dir_template / tv_dir_template 默认 `{title} ({year})`；
            season_folder_template 默认 `Season {season:02d}`；
            整理任务里留空表示「继承全局默认」。
- 文件名模板：沿用站点既有的 guessit 模板（TMDB 设置里的 guessit_tmdb_*_rename_template），
            变量集合与既有模板完全一致，不另造一套。

自定义识别词（words_replace）语义对齐现网规则：
    {"rule_type": "replace",       "pattern": "原样字符串", "replacement": "替换"}
    {"rule_type": "regex_replace", "pattern": "正则",       "replacement": "替换"}
    {"rule_type": "ignore",        "pattern": "正则"}          # 命中即删除
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass, field
from typing import Any, Iterable

from sqlalchemy.orm import Session

from app.services.media_tags import escape_tmdb_id_wrapper, template_tmdb_id
from app.services.tmdb_settings import (
    DEFAULT_GUESSIT_TMDB_MOVIE_RENAME_TEMPLATE,
    DEFAULT_GUESSIT_TMDB_TV_RENAME_TEMPLATE,
    get_or_create_tmdb_setting,
    load_tmdb_config,
)

logger = logging.getLogger(__name__)

DEFAULT_MOVIE_DIR_TEMPLATE = "{title} ({year})"
DEFAULT_TV_DIR_TEMPLATE = "{title} ({year})"
DEFAULT_SEASON_FOLDER_TEMPLATE = "Season {season:02d}"

# 目录布局（MonitorOrganizeTask.dir_layout）：
#   auto          = 分类目录/作品目录(/季目录)（默认，现状行为）
#   flat          = 作品目录(/季目录) 直接放在 target_root 下，忽略分类规则
#   source        = 完全沿用文件在源目录里的相对目录（rel_path 的目录部分），只改文件名
#   keep_category = 保留源相对路径的第一层目录名（如 电视剧/电影），其后接作品目录(/季目录)
DIR_LAYOUTS: tuple[str, ...] = ("auto", "flat", "source", "keep_category")
DEFAULT_DIR_LAYOUT = "auto"

# 文件名/目录名里不能出现的字符（网盘与 Windows 双重保守）
_ILLEGAL_CHARS_RE = re.compile(r'[\\/:*?"<>|\r\n\t]')
_MULTI_SPACE_RE = re.compile(r"\s+")
_EMPTY_BRACKET_RE = re.compile(r"[\(（]\s*[\)）]|\[\s*\]")

IDENTIFY_RULE_TYPES = ("replace", "regex_replace", "ignore")


@dataclass(slots=True)
class NamingTemplates:
    """一套命名模板（目录模板来自任务/全局，文件名模板来自站点 TMDB 设置）。"""

    movie_dir: str = DEFAULT_MOVIE_DIR_TEMPLATE
    tv_dir: str = DEFAULT_TV_DIR_TEMPLATE
    season_folder: str = DEFAULT_SEASON_FOLDER_TEMPLATE
    movie_file: str = DEFAULT_GUESSIT_TMDB_MOVIE_RENAME_TEMPLATE
    tv_file: str = DEFAULT_GUESSIT_TMDB_TV_RENAME_TEMPLATE
    append_folder_tmdb_id: bool = False


@dataclass(slots=True)
class NamePlan:
    """一个文件的最终落位：分类目录 + 作品目录 + （剧集）季目录 + 文件名。"""

    dir_parts: list[str] = field(default_factory=list)
    file_name: str = ""
    folder_name: str = ""
    season_folder: str = ""

    @property
    def rel_dir(self) -> str:
        return "/".join(part for part in self.dir_parts if part)


def sanitize_name(value: str, *, fallback: str = "未命名") -> str:
    """清掉文件名非法字符、空括号并压缩空白。"""
    text = _ILLEGAL_CHARS_RE.sub("", str(value or ""))
    text = _EMPTY_BRACKET_RE.sub("", text)
    text = _MULTI_SPACE_RE.sub(" ", text).strip()
    text = text.strip(". ")
    return text or fallback


def load_site_templates(db: Session) -> NamingTemplates:
    """读取站点既有文件名模板（TMDB 设置里的 guessit 模板）。读不到就用内置默认值。"""
    try:
        setting = get_or_create_tmdb_setting(db)
        config = load_tmdb_config(setting)
    except Exception as exc:  # 读配置失败不应该阻断整理
        logger.warning("读取 TMDB 命名配置失败，使用默认模板：%s", exc)
        return NamingTemplates()
    return NamingTemplates(
        movie_file=str(config.get("guessit_tmdb_movie_rename_template") or DEFAULT_GUESSIT_TMDB_MOVIE_RENAME_TEMPLATE),
        tv_file=str(config.get("guessit_tmdb_tv_rename_template") or DEFAULT_GUESSIT_TMDB_TV_RENAME_TEMPLATE),
        append_folder_tmdb_id=config.get("append_folder_tmdb_id") is True,
    )


def resolve_templates(
    db: Session,
    *,
    movie_dir_template: str | None = None,
    tv_dir_template: str | None = None,
    season_folder_template: str | None = None,
    movie_file_template: str | None = None,
    tv_file_template: str | None = None,
) -> NamingTemplates:
    """任务级模板覆盖全局：留空（None/""）表示继承。"""
    base = load_site_templates(db)
    return NamingTemplates(
        movie_dir=(movie_dir_template or "").strip() or DEFAULT_MOVIE_DIR_TEMPLATE,
        tv_dir=(tv_dir_template or "").strip() or DEFAULT_TV_DIR_TEMPLATE,
        season_folder=(season_folder_template or "").strip() or DEFAULT_SEASON_FOLDER_TEMPLATE,
        movie_file=(movie_file_template or "").strip() or base.movie_file,
        tv_file=(tv_file_template or "").strip() or base.tv_file,
        append_folder_tmdb_id=base.append_folder_tmdb_id,
    )


def normalize_identify_rules(raw: Any) -> list[dict[str, str]]:
    """把自定义识别词规范成 [{"rule_type", "pattern", "replacement"}]。

    兼容三种输入：结构化列表、JSON 字符串、"原样 => 替换" 文本行（旧写法按 regex_replace 处理）。
    """
    if not raw:
        return []
    if isinstance(raw, dict):
        return normalize_identify_rules([raw])
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        if text.startswith("[") or text.startswith("{"):
            try:
                return normalize_identify_rules(json.loads(text))
            except Exception:
                logger.warning("识别词 JSON 解析失败，按文本行处理")
        rules: list[dict[str, str]] = []
        for line in text.splitlines():
            line = line.strip()
            if not line or "=>" not in line:
                continue
            pattern, _, replacement = line.partition("=>")
            if pattern.strip():
                rules.append({"rule_type": "regex_replace", "pattern": pattern.strip(), "replacement": replacement.strip()})
        return rules

    rules = []
    for item in raw:
        if isinstance(item, str):
            rules.extend(normalize_identify_rules(item))
            continue
        if not isinstance(item, dict):
            continue
        rule_type = str(item.get("rule_type") or "").strip().lower()
        pattern = str(item.get("pattern") or "")
        replacement = str(item.get("replacement") or item.get("replace") or "")
        if not pattern:
            continue
        if rule_type not in IDENTIFY_RULE_TYPES:
            # 老写法只给 pattern/replace，按正则替换处理
            rule_type = "regex_replace"
        if rule_type == "ignore":
            replacement = ""
        rules.append({"rule_type": rule_type, "pattern": pattern, "replacement": replacement})
    return rules


def apply_identify_rules(text: str, rules: Iterable[dict[str, str]]) -> str:
    """按识别词改写文本；拒绝超长或含嵌套量词的高危正则（防 ReDoS），单条写错跳过。"""
    from app.core.net_safety import validate_safe_regex

    result = str(text or "")
    if len(result) > 4096:
        result = result[:4096]
    for rule in rules:
        rule_type = rule.get("rule_type") or "regex_replace"
        pattern = rule.get("pattern") or ""
        replacement = rule.get("replacement") or ""
        if not pattern:
            continue
        try:
            if rule_type == "replace":
                result = result.replace(pattern, replacement)
            elif rule_type == "ignore":
                validate_safe_regex(pattern)
                result = re.sub(pattern, "", result)
            else:
                validate_safe_regex(pattern)
                result = re.sub(pattern, replacement, result)
        except (re.error, ValueError) as exc:
            logger.warning("识别词正则无效或不安全已跳过：%s (%s)", pattern[:80], exc)
    return result


class _SafeFormatDict(dict):
    """模板渲染容错字典：遇到未知占位符时优雅回落为空串，避免整条模板因单个未识别变量而报废。"""

    def __missing__(self, key: object) -> str:
        return ""


def build_template_values(
    *,
    title: str,
    year: int | None = None,
    season: int | None = None,
    episode: int | None = None,
    episode_end: int | None = None,
    ext: str = "",
    tmdb_id: int | str | None = None,
    category: str = "",
    period: int | None = None,
    part: str = "",
    variant: str = "",
    cut_edition: str = "",
    slot_episode: bool = False,
    origin_name: str = "",
) -> tuple[dict[str, Any], dict[str, Any]]:
    """返回 (零填充字符串版, 原始整型版) 两套模板变量（全量对齐 TMDB / MoviePilot / 监控整理变量口径）。

    站点既有文件名模板用的是「已零填充的字符串」({season}→"01")，
    而现网目录模板用的是格式说明符（{season:02d}，需要整型），所以两套都要有。
    槽位模式（slot_episode=True）下集号按至少 4 位零填充（如 S01E0001 / S01E0301 / S01E112601），
    普通剧集维持 2 位零填充（S01E03）。
    """
    from app.services.media_tags import extract_media_tags

    safe_title = sanitize_name(title)
    normalized_ext = ext if str(ext).startswith(".") or not ext else f".{ext}"
    if isinstance(episode, int):
        use_slot_pad = bool(slot_episode) or (episode >= 100 and period is not None)
        ep_formatted = f"{episode:04d}" if use_slot_pad else f"{episode:02d}"
    else:
        ep_formatted = ""

    media_tags = extract_media_tags(origin_name) if origin_name else extract_media_tags("")
    season_str = f"{season:02d}" if isinstance(season, int) else ""
    is_two_ep = isinstance(episode, int) and isinstance(episode_end, int) and episode_end == episode + 1
    if season_str and ep_formatted:
        se_tag = f"S{season_str}E{ep_formatted}-E{episode_end:02d}" if is_two_ep else f"S{season_str}E{ep_formatted}"
    else:
        se_tag = ""
    variety_suffix = " ".join(p for p in (part or "", variant or "") if p)
    safe_cut_edition = sanitize_name(cut_edition) if cut_edition else ""
    edition_tag = f"{{edition-{safe_cut_edition}}}" if safe_cut_edition else ""

    common_extras: dict[str, Any] = {
        **media_tags,
        "tmdb_id": template_tmdb_id(tmdb_id),
        "category": category or "",
        "part": part or "",
        "variant": variant or "",
        "version_tag": variant or "",
        "cut_edition": safe_cut_edition,
        "edition_tag": edition_tag,
        "variety_suffix": variety_suffix,
        "variant_suffix": f".{variant}" if variant else "",
        "season_episode": se_tag,
    }
    string_values: dict[str, Any] = {
        **common_extras,
        "title": safe_title,
        "title_dot": safe_title.replace(" ", "."),
        "title_clean": safe_title.replace(" ", ""),
        "year": str(year) if year else "",
        "ext": normalized_ext,
        "season": season_str,
        "episode": ep_formatted,
        "season_num": str(season) if isinstance(season, int) else "",
        "episode_num": str(episode) if isinstance(episode, int) else "",
        "period": f"{period:02d}" if isinstance(period, int) else "",
        "period_num": str(period) if isinstance(period, int) else "",
    }
    int_values: dict[str, Any] = {
        **common_extras,
        "title": safe_title,
        "title_dot": safe_title.replace(" ", "."),
        "title_clean": safe_title.replace(" ", ""),
        "year": year or 0,
        "ext": normalized_ext,
        "season": season if isinstance(season, int) else 0,
        "episode": episode if isinstance(episode, int) else 0,
        "season_num": season if isinstance(season, int) else 0,
        "episode_num": episode if isinstance(episode, int) else 0,
        "period": period if isinstance(period, int) else 0,
        "period_num": period if isinstance(period, int) else 0,
    }
    return string_values, int_values


def render_template(template: str, values: tuple[dict[str, Any], dict[str, Any]]) -> str | None:
    """渲染模板：先按字符串变量试，失败再按整型变量试（兼容 {season:02d}）；未知变量优雅置空不报废整条模板。"""
    if not template:
        return None
    template = escape_tmdb_id_wrapper(str(template))
    string_values, int_values = values
    for candidate in (string_values, int_values):
        try:
            return template.format_map(_SafeFormatDict(candidate))
        except (IndexError, ValueError) as exc:
            logger.debug("命名模板候选格式尝试失败 template=%r err=%s", template, exc)
            continue
    logger.warning("命名模板渲染失败：%s", template)
    return None


def normalize_dir_layout(layout: str | None) -> str:
    """非法/空值一律回落到 auto（老任务读出来是 auto，行为不变）。"""
    text = str(layout or "").strip().lower()
    return text if text in DIR_LAYOUTS else DEFAULT_DIR_LAYOUT


def split_rel_dir(source_parent_rel: str | None) -> list[str]:
    """把源相对目录拆成路径段（兼容 Windows 反斜杠、忽略空段与 `.`）。"""
    parts = [
        piece.strip()
        for piece in str(source_parent_rel or "").replace("\\", "/").split("/")
        if piece.strip() and piece.strip() != "."
    ]
    return parts


def derive_dir_parts(
    *,
    layout: str | None,
    category: str,
    folder_name: str,
    season_folder: str = "",
    source_parent_rel: str = "",
) -> list[str]:
    """按 dir_layout 推导「相对 target_root」的目标目录分段。

    - auto：`[分类, 作品, 季]`（分类可能是多级，如 `电视剧/综艺`，调用方传入的 category 原样保留）
    - flat：`[作品, 季]`
    - source：源相对目录原样（源根下的文件没有目录 → 空列表，即落到 target_root 根）
    - keep_category：`[源相对目录第一层, 作品, 季]`；源相对目录为空时退化成 auto
    """
    key = normalize_dir_layout(layout)
    rel_parts = split_rel_dir(source_parent_rel)

    if key == "source":
        return rel_parts
    if key == "flat":
        return [part for part in (folder_name, season_folder) if part]
    if key == "keep_category":
        head = rel_parts[0] if rel_parts else ""
        base = head or category
        return [part for part in (base, folder_name, season_folder) if part]
    # auto
    return [part for part in (category, folder_name, season_folder) if part]


def _render_magic_regex_filename(
    rule_key: str,
    *,
    origin_name: str,
    title: str,
    ext: str,
    magic_regex_map: dict[str, dict[str, str]] | None = None,
) -> str:
    """在监控整理中直接应用「设置 → 重命名正则规则」的内置/自定义 `$XXX` 规则。"""
    from app.extensions.runtime.magic_rename import MagicRename
    from app.services.media_tags import clean_rendered_filename

    mr = MagicRename(magic_regex=magic_regex_map or None)
    mr.set_taskname(title)
    pat, rep = mr.magic_regex_conv(rule_key, "")
    if not pat or not rep:
        return ""
    sample_name = str(origin_name or "").strip()
    if not sample_name:
        norm_ext = ext if (not ext or str(ext).startswith(".")) else f".{ext}"
        sample_name = f"{title}{norm_ext}"
    rendered = mr.sub(pat, rep, sample_name)
    cleaned = clean_rendered_filename(rendered, ext=ext)
    return sanitize_name(cleaned) if cleaned else ""


def build_name_plan(
    *,
    media_type: str,
    title: str,
    year: int | None = None,
    season: int | None = None,
    episode: int | None = None,
    episode_end: int | None = None,
    ext: str = "",
    category: str = "",
    tmdb_id: int | str | None = None,
    templates: NamingTemplates | None = None,
    identify_rules: Iterable[dict[str, str]] = (),
    suffix_tags: Iterable[str] = (),
    # F-149 / v2.38.3：综艺多版本占位符来源（{period}/{part}/{variant}/{variant_suffix}）及 Emby 槽位 4 位补零
    period_no: int | None = None,
    part: str = "",
    variant: str = "",
    cut_edition: str = "",
    slot_episode: bool = False,
    origin_name: str = "",
    magic_regex_map: dict[str, dict[str, str]] | None = None,
) -> NamePlan:
    """生成「分类目录/作品目录/季目录/文件名」。

    - 电影：<分类>/<作品 (年份)>/<作品.年份.ext>
    - 剧集：<分类>/<作品 (年份)>/Season NN/<作品.SxxExx.ext>
    - 支持 `movie_file`/`tv_file` 直接填写 `$XXX` 魔法正则规则（如 `$AUTO_MEDIA_TAGS`、`$VARIETY_SLOT` 或用户自定义规则），
      与「设置 → 重命名正则规则」及追剧任务完全同步。

    `suffix_tags` 是文件名后缀（综艺的「沉浸版/加更版/上/下」），
    插在扩展名之前，否则同一期的多个版本会算出同一个目标名。
    """
    from app.services.media_tags import clean_rendered_filename

    tpl = templates or NamingTemplates()
    rules = list(identify_rules or [])

    # 识别词只作用在标题上，模板本身不动
    display_title = apply_identify_rules(title, rules) if rules else title
    display_title = sanitize_name(display_title)

    values = build_template_values(
        title=display_title,
        year=year,
        season=season,
        episode=episode,
        episode_end=episode_end,
        ext=ext,
        tmdb_id=tmdb_id,
        category=category,
        period=period_no,
        part=part,
        variant=variant,
        cut_edition=cut_edition,
        slot_episode=slot_episode,
        origin_name=origin_name,
    )

    dir_template = tpl.tv_dir if media_type == "tv" else tpl.movie_dir
    folder_name = sanitize_name(render_template(dir_template, values) or "")
    if not folder_name:
        folder_name = sanitize_name(f"{display_title} ({year})" if year else display_title)
    if tpl.append_folder_tmdb_id and re.fullmatch(r"[1-9][0-9]*", str(tmdb_id)):
        if not re.search(r"tmdb(?:_?id|-)", f"{dir_template} {folder_name}", re.I):
            folder_name += f" [tmdbid={tmdb_id}]"

    season_folder = ""
    if media_type == "tv" and isinstance(season, int):
        season_folder = sanitize_name(render_template(tpl.season_folder, values) or "")
        if not season_folder:
            season_folder = f"Season {season:02d}"

    file_template = (tpl.tv_file if media_type == "tv" else tpl.movie_file).strip()
    used_magic_rule = False
    if file_template.startswith("$") and " " not in file_template:
        file_name = _render_magic_regex_filename(
            file_template,
            origin_name=origin_name,
            title=display_title,
            ext=ext,
            magic_regex_map=magic_regex_map,
        )
        used_magic_rule = bool(file_name)
    else:
        rendered = render_template(file_template, values)
        if media_type == "tv" and episode is None and rendered:
            # v2.39.13: 剧集缺有效集号时杜绝输出 `宝珠.S01E.iso` 等空集号残缺预览名
            rendered = re.sub(r"([.\s_-]S\d{1,2})E(?=[.\s_-]|$)", r"\1", rendered, flags=re.I)
        elif (
            media_type == "tv"
            and rendered
            and isinstance(season, int)
            and isinstance(episode, int)
            and isinstance(episode_end, int)
            and episode_end == episode + 1
        ):
            # v3.3.0 WP-2.7: 双集连播标准模板自动渲染为 S01E01-E02（保持 {episode} 独立语义不变）
            old_se = f"S{season:02d}E{episode:02d}"
            new_se = f"{old_se}-E{episode_end:02d}"
            if old_se in rendered and new_se not in rendered:
                rendered = rendered.replace(old_se, new_se, 1)
        file_name = sanitize_name(clean_rendered_filename(rendered or "", ext=ext)) if rendered else ""

    if not file_name:
        if media_type == "tv":
            season_text = values[0]["season"] or "00"
            episode_text = values[0]["episode"] or "00"
            file_name = sanitize_name(f"{values[0]['title']}.S{season_text}E{episode_text}{values[0]['ext']}")
        else:
            year_text = f".{year}" if year else ""
            file_name = sanitize_name(f"{values[0]['title']}{year_text}{values[0]['ext']}")

    tags = [sanitize_name(tag) for tag in (suffix_tags or ()) if str(tag or "").strip()]
    if tags and file_name and not used_magic_rule:
        stem, file_ext = os.path.splitext(file_name)
        dedup_tags: list[str] = []
        for t in tags:
            tl = t.lower()
            if tl in stem.lower():
                continue
            # 避免 CD1/DISC1 同时出现 `.CD1` 与 `- cd1` 双拼
            if re.fullmatch(r"(?:cd|disc|part)\d+", tl) and re.search(rf"(?:^|[.\s_-]){re.escape(tl)}(?:$|[.\s_-])", stem, re.I):
                continue
            dedup_tags.append(t)
        if dedup_tags:
            file_name = f"{stem}.{'.'.join(dedup_tags)}{file_ext}"

    dir_parts = [part for part in (category, folder_name, season_folder) if part]
    file_name = truncate_filename_utf8(file_name)
    return NamePlan(dir_parts=dir_parts, file_name=file_name, folder_name=folder_name, season_folder=season_folder)


MAX_FILENAME_UTF8_BYTES = 220


def truncate_filename_utf8(file_name: str, *, max_bytes: int = MAX_FILENAME_UTF8_BYTES) -> str:
    """按 UTF-8 字节上限安全截断单段文件名，严禁截断 SxxExx、版本后缀与扩展名（兼容云盘/Linux 255 字节上限）。"""
    raw = str(file_name or "")
    if len(raw.encode("utf-8")) <= max_bytes:
        return raw
    stem, ext = os.path.splitext(raw)
    # 保护末尾季集/版本/画质后缀（从第一个 SxxExx 或第一个 `.` 分隔符起的尾缀）
    m_se = re.search(r"([.\s_-]S\d{2}E\d{2,6}.*)$", stem, re.I)
    if m_se and len((m_se.group(1) + ext).encode("utf-8")) < max_bytes - 12:
        prefix = stem[: m_se.start()]
        tail = m_se.group(1) + ext
    else:
        prefix = stem
        tail = ext
    budget = max(12, max_bytes - len(tail.encode("utf-8")))
    encoded_chars: list[str] = []
    used = 0
    for ch in prefix:
        cb = len(ch.encode("utf-8"))
        if used + cb > budget:
            break
        encoded_chars.append(ch)
        used += cb
    trimmed = "".join(encoded_chars).rstrip(". -_")
    if not trimmed:
        trimmed = "media"
    return f"{trimmed}{tail}"


def add_variety_template_id(file_name: str, template: str | None, tmdb_id: int | str | None = None) -> str:
    """全季匹配等固定命名保留分集标题和版本信息，仅在模板指定时补上编号。"""
    if not file_name or not template:
        return file_name
    marker = re.search(r"\[tmdbid[=-]\{tmdb_id\}\]|\{tmdbid[=-]\{tmdb_id\}\}|\{tmdb_id\}", template)
    id_text = template_tmdb_id(tmdb_id)
    if not marker or not id_text:
        return file_name
    tag = marker.group().replace("{tmdb_id}", id_text)
    stem, ext = os.path.splitext(file_name)
    separator = " " if template[:marker.start()].endswith(" ") else "."
    if stem.endswith(separator + tag):
        return file_name
    return truncate_filename_utf8(f"{stem}{separator}{tag}{ext}")


__all__ = [
    "DEFAULT_MOVIE_DIR_TEMPLATE",
    "DEFAULT_SEASON_FOLDER_TEMPLATE",
    "DEFAULT_TV_DIR_TEMPLATE",
    "IDENTIFY_RULE_TYPES",
    "MAX_FILENAME_UTF8_BYTES",
    "NamePlan",
    "NamingTemplates",
    "add_variety_template_id",
    "apply_identify_rules",
    "build_name_plan",
    "build_template_values",
    "load_site_templates",
    "normalize_identify_rules",
    "render_template",
    "resolve_templates",
    "sanitize_name",
    "truncate_filename_utf8",
]
