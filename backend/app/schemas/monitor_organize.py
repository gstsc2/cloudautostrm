"""监控整理模块的请求/响应模型（Pydantic v2）。"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, StrictBool, model_validator


RunMode = Literal["dry_run", "apply"]
ConflictPolicy = Literal["skip", "replace", "coexist", "redundant", "upgrade"]
TaskMediaType = Literal["auto", "movie", "tv"]
TaskActionType = Literal["move", "rename"]
TaskDirLayout = Literal["auto", "flat", "source", "keep_category"]
DedupePolicy = Literal["off", "keep_best"]
MonitorSourceType = Literal["account", "local", "offline"]
MonitorMode = Literal["auto", "life_event", "local_watch", "mtime_prune", "fast_listall", "recent_poll", "full_poll"]
CategoryMediaType = Literal["movie", "tv"]
PostActionName = Literal["strm", "nfo", "refresh", "notify"]


class _Out(BaseModel):
    model_config = ConfigDict(from_attributes=True)


# ---------------------------------------------------------------- 监控源


_DEFAULT_EXTRA_EXCLUDE_KEYWORDS = "预告,预告片,先导片,花絮,制作特辑,彩蛋,trailer,teaser,featurette,behind"
_DEFAULT_OFFLINE_EXCLUDE_KEYWORDS = (
    ".td,.!qb,.!ut,.part,.downloading,.tmp,.bt.td,.xltd,.aria2,.cfg,.torrent,.bc!,.___,"
    + _DEFAULT_EXTRA_EXCLUDE_KEYWORDS
)


class MonitorSourceBase(BaseModel):
    source_type: MonitorSourceType = "account"
    name: str = Field(min_length=1, max_length=255)
    # 本地源不需要网盘账号：account_name 留空即可
    account_name: str = Field(default="", max_length=128)
    dir_path: str = Field(min_length=1)
    recursive: bool = True
    poll_seconds: int = Field(default=600, ge=0, le=86400)
    monitor_mode: MonitorMode = "auto"
    settle_scans: int = Field(default=0, ge=0, le=20)
    video_exts: str | None = None
    exclude_keywords: str | None = None
    enabled: bool = True

    @model_validator(mode="after")
    def _check_source_type(self) -> "MonitorSourceBase":
        if self.source_type == "local":
            if not str(self.dir_path).startswith("/"):
                raise ValueError("本地源的 dir_path 必须是容器内绝对路径（以 / 开头）")
            from app.core.net_safety import validate_local_organize_path

            validate_local_organize_path(self.dir_path, field_name="dir_path")
            self.account_name = ""  # 本地源与网盘账号无关，强制清空避免误用
            if self.exclude_keywords is None:
                self.exclude_keywords = _DEFAULT_EXTRA_EXCLUDE_KEYWORDS
        else:
            if not str(self.account_name or "").strip():
                raise ValueError("网盘/离线源必须填写 account_name")
            if self.source_type == "offline":
                if self.settle_scans <= 0:
                    self.settle_scans = 2
                if not str(self.exclude_keywords or "").strip():
                    self.exclude_keywords = _DEFAULT_OFFLINE_EXCLUDE_KEYWORDS
            elif self.exclude_keywords is None:
                self.exclude_keywords = _DEFAULT_EXTRA_EXCLUDE_KEYWORDS
        return self


class MonitorSourceCreateIn(MonitorSourceBase):
    pass


class MonitorSourceUpdateIn(BaseModel):
    source_type: MonitorSourceType | None = None
    name: str | None = Field(default=None, min_length=1, max_length=255)
    account_name: str | None = Field(default=None, max_length=128)
    dir_path: str | None = Field(default=None, min_length=1)
    recursive: bool | None = None
    poll_seconds: int | None = Field(default=None, ge=0, le=86400)
    monitor_mode: MonitorMode | None = None
    settle_scans: int | None = Field(default=None, ge=0, le=20)
    video_exts: str | None = None
    exclude_keywords: str | None = None
    enabled: bool | None = None


class MonitorSourceOut(_Out):
    id: int
    source_type: str = "account"
    name: str
    account_name: str
    dir_path: str
    recursive: bool
    poll_seconds: int
    monitor_mode: str = "auto"
    drive_type: str | None = None
    effective_strategy: str = "full_poll"
    effective_strategy_label: str = "标准全树轮询"
    effective_strategy_hint: str = ""
    # v2.50.0 (UX-06): 单源增量策略实时运行遥测（由 strategy_state 与本地/115监听器动态拼装）
    last_strategy_used: str | None = None
    last_strategy_detail: str | None = None
    last_pruned_dirs: int = 0
    last_fast_skipped: bool = False
    next_full_reconcile_at: int | None = None
    local_watch_active: bool = False
    life_active_channel: str | None = None
    settle_scans: int = 0
    video_exts: str | None = None
    exclude_keywords: str | None = None
    enabled: bool
    last_scan_at: datetime | None = None
    last_scan_summary: str | None = None
    last_error: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


class ScanPreviewFile(BaseModel):
    fid: str
    name: str
    rel_path: str
    size: int = 0
    status: str = "pending"


class ScanPreviewOut(BaseModel):
    source_id: int
    scanned_files: int = 0
    dirs_scanned: int = 0
    strategy_used: str = "full_poll"
    strategy_detail: str = ""
    pruned_dirs: int = 0
    fast_skipped: bool = False
    truncated: bool = False
    max_walk_dirs: int = 2000
    new_files: list[ScanPreviewFile] = Field(default_factory=list)
    changed_files: list[ScanPreviewFile] = Field(default_factory=list)
    unchanged: int = 0
    errors: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------- 整理任务


class OrganizeTaskBase(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    source_id: int
    target_root: str = Field(default="", max_length=2000)
    mode: RunMode = "dry_run"
    conflict_policy: ConflictPolicy = "skip"
    action_type: TaskActionType = "move"
    media_type: TaskMediaType = "auto"
    dir_layout: TaskDirLayout = "auto"
    no_new_dirs: bool = False
    use_tmdb: bool = True
    max_works_per_run: int = Field(default=0, ge=0, le=10000)
    movie_dir_template: str | None = Field(default=None, max_length=255)
    tv_dir_template: str | None = Field(default=None, max_length=255)
    season_folder_template: str | None = Field(default=None, max_length=255)
    movie_rename_template: str | None = Field(default=None, max_length=255)
    tv_rename_template: str | None = Field(default=None, max_length=255)
    ai_enabled: bool = True
    period_tag: bool = True
    # F-149：综艺集号策略（None=继承全局）
    variety_episode_mode: str | None = Field(default=None, max_length=16)
    variety_extra_policy: str | None = Field(default=None, max_length=16)
    variety_extra_keywords: list[str] | None = None
    exclude_keywords: list[str] | str | None = None
    tmdb_season_skip_unmatched: StrictBool = False
    clean_empty_dirs: bool = False
    dedupe_policy: DedupePolicy = "off"
    move_sidecars: bool = False
    sidecar_exts: str | None = Field(default=None, max_length=255)
    words_replace: str | None = None
    refresh_config: str | None = None
    # 后处理动作（存库为 JSON 数组字符串 post_actions_json，schema 层给列表；R2-90 默认开启 strm + nfo）
    post_actions: list[PostActionName] | None = Field(default_factory=lambda: ["strm", "nfo"])
    # F-059: 冗余区配置（可选）
    redundant_config: dict[str, Any] | None = None
    # v2.51.0: 可视化自定义洗版规则（零迁移，序列化在 redundant_config._wash_rules）
    wash_rules: dict[str, Any] | None = None
    enabled: bool = True


class OrganizeTaskCreateIn(OrganizeTaskBase):
    pass


class OrganizeTaskUpdateIn(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    source_id: int | None = None
    target_root: str | None = Field(default=None, max_length=2000)
    mode: RunMode | None = None
    conflict_policy: ConflictPolicy | None = None
    action_type: TaskActionType | None = None
    media_type: TaskMediaType | None = None
    dir_layout: TaskDirLayout | None = None
    no_new_dirs: bool | None = None
    use_tmdb: bool | None = None
    max_works_per_run: int | None = Field(default=None, ge=0, le=10000)
    movie_dir_template: str | None = Field(default=None, max_length=255)
    tv_dir_template: str | None = Field(default=None, max_length=255)
    season_folder_template: str | None = Field(default=None, max_length=255)
    movie_rename_template: str | None = Field(default=None, max_length=255)
    tv_rename_template: str | None = Field(default=None, max_length=255)
    ai_enabled: bool | None = None
    period_tag: bool | None = None
    variety_episode_mode: str | None = Field(default=None, max_length=16)
    variety_extra_policy: str | None = Field(default=None, max_length=16)
    variety_extra_keywords: list[str] | None = None
    exclude_keywords: list[str] | str | None = None
    tmdb_season_skip_unmatched: StrictBool | None = None
    clean_empty_dirs: bool | None = None
    dedupe_policy: DedupePolicy | None = None
    move_sidecars: bool | None = None
    sidecar_exts: str | None = Field(default=None, max_length=255)
    words_replace: str | None = None
    refresh_config: str | None = None
    post_actions: list[PostActionName] | None = None
    redundant_config: dict[str, Any] | None = None
    wash_rules: dict[str, Any] | None = None
    enabled: bool | None = None


class OrganizeTaskOut(_Out):
    id: int
    name: str
    source_id: int
    target_root: str
    mode: str
    conflict_policy: str
    action_type: str
    media_type: str
    dir_layout: str
    no_new_dirs: bool
    use_tmdb: bool
    max_works_per_run: int
    movie_dir_template: str | None = None
    tv_dir_template: str | None = None
    season_folder_template: str | None = None
    movie_rename_template: str | None = None
    tv_rename_template: str | None = None
    ai_enabled: bool
    period_tag: bool
    variety_episode_mode: str | None = None
    variety_extra_policy: str | None = None
    variety_extra_keywords: list[str] = Field(default_factory=list)
    exclude_keywords: list[str] = Field(default_factory=list)
    tmdb_season_skip_unmatched: bool = False
    clean_empty_dirs: bool = False
    dedupe_policy: str = "off"
    move_sidecars: bool = False
    sidecar_exts: str | None = None
    words_replace: str | None = None
    refresh_config: str | None = None
    # 列表形态（存库列是 post_actions_json，由路由层序列化/反序列化）
    post_actions: list[str] | None = None
    redundant_config: dict[str, Any] | None = None
    wash_rules: dict[str, Any] | None = None
    enabled: bool
    last_run_at: datetime | None = None
    last_error: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


# ---------------------------------------------------------------- 运行与计划


class PlanItemOut(_Out):
    id: int
    run_id: int
    file_record_id: int | None = None
    fid: str
    origin_name: str
    origin_path: str | None = None
    action: str
    status: str
    media_type: str | None = None
    title: str | None = None
    year: int | None = None
    season: int | None = None
    episode: int | None = None
    tmdb_id: int | None = None
    category: str | None = None
    target_dir: str | None = None
    target_name: str | None = None
    identify_stage: str | None = None
    is_override: bool = False
    quality_flag: str | None = None
    reason: str | None = None
    error: str | None = None


class PlanItemOverrideIn(BaseModel):
    """看板单条目人工修正（换绑 TMDB / 改标题季集 / 改分类 / 跳过 / 锁定）。"""

    media_type: TaskMediaType | None = None
    title: str | None = Field(default=None, max_length=500)
    year: int | None = Field(default=None, ge=1900, le=2200)
    season: int | None = Field(default=None, ge=0, le=999)
    episode: int | None = Field(default=None, ge=0, le=9999)
    tmdb_id: int | None = Field(default=None, ge=1)
    category: str | None = Field(default=None, max_length=128)
    skip: bool | None = None
    locked: bool = True
    note: str | None = Field(default=None, max_length=500)


class PlanItemIdentifyOverrideIn(BaseModel):
    """F-046 + v2.39.11: 待确认计划项人工纠正入参（支持一键同步写入全局片名纠正词 & TMDB未收录原名归档）。"""

    title: str = Field(min_length=1, max_length=500)
    year: int | None = Field(default=None, ge=1900, le=2200)
    tmdb_id: int | None = Field(default=None, ge=1)
    media_type: TaskMediaType | None = None
    season: int | None = Field(default=None, ge=0, le=999)
    episode: int | None = Field(default=None, ge=0, le=9999)
    save_as_identify_word: bool = False
    identify_word_pattern: str | None = Field(default=None, max_length=256)
    archive_unindexed_as_is: bool = False


class BatchOverrideIn(BaseModel):
    """看板批量修正：批量换绑 TMDB / 批量改季（含 Season 0 特别篇）/ 批量跳过或恢复。"""

    item_ids: list[int] = Field(min_length=1)
    media_type: TaskMediaType | None = None
    title: str | None = Field(default=None, max_length=500)
    year: int | None = Field(default=None, ge=1900, le=2200)
    season: int | None = Field(default=None, ge=0, le=999)
    tmdb_id: int | None = Field(default=None, ge=1)
    category: str | None = Field(default=None, max_length=128)
    skip: bool | None = None
    locked: bool = True
    note: str | None = Field(default=None, max_length=500)


class BatchOverrideOut(BaseModel):
    updated: int
    items: list[PlanItemOut] = Field(default_factory=list)


class MonitorOverrideOut(_Out):
    id: int
    task_id: int
    file_record_id: int | None = None
    fid: str
    origin_name: str | None = None
    media_type: str | None = None
    title: str | None = None
    year: int | None = None
    season: int | None = None
    episode: int | None = None
    tmdb_id: int | None = None
    category: str | None = None
    skip: bool = False
    locked: bool = True
    note: str | None = None
    updated_at: datetime | None = None


class TaskRuntimeStatusOut(BaseModel):
    task_id: int
    running: bool = False
    active_run_id: int | None = None


class StopTaskOut(BaseModel):
    task_id: int
    stopped: bool = False
    run_id: int | None = None
    message: str = ""


class BoardSeasonOut(BaseModel):
    season: int
    items: list[PlanItemOut] = Field(default_factory=list)


class BoardWorkOut(BaseModel):
    work_key: str
    media_type: str
    title: str
    year: int | None = None
    tmdb_id: int | None = None
    category: str | None = None
    file_count: int = 0
    needs_confirm: int = 0
    override_count: int = 0
    quality_flags: list[str] = Field(default_factory=list)
    seasons: list[BoardSeasonOut] = Field(default_factory=list)


class BoardPrecheckOut(BaseModel):
    total: int = 0
    planned: int = 0
    needs_confirm: int = 0
    skipped: int = 0
    override_count: int = 0
    unmatched: int = 0
    tmdb_unmatched: int = 0
    unmatched_label: str = "TMDB 未匹配"
    ambiguous: int = 0
    mismatch: int = 0
    warnings: list[str] = Field(default_factory=list)


class RunBoardOut(BaseModel):
    run_id: int
    task_id: int
    status: str
    mode: str
    works: list[BoardWorkOut] = Field(default_factory=list)
    precheck: BoardPrecheckOut = Field(default_factory=BoardPrecheckOut)


class RunOut(_Out):
    id: int
    task_id: int
    source_id: int | None = None
    mode: str
    status: str
    trigger: str | None = None
    message: str | None = None
    stats_json: str | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None


class RunDetailOut(RunOut):
    log_text: str | None = None
    items: list[PlanItemOut] = Field(default_factory=list)


# ---------------------------------------------------------------- 分类规则


class CategoryRuleItem(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    target: str = Field(default="", max_length=500)
    match: dict[str, Any] | None = None


class CategoryRulesOut(BaseModel):
    movie: list[CategoryRuleItem] = Field(default_factory=list)
    tv: list[CategoryRuleItem] = Field(default_factory=list)


class CategoryRulesIn(BaseModel):
    """PUT 请求体：整组替换（movie / tv 可只传其中一组）。"""

    movie: list[CategoryRuleItem] | None = None
    tv: list[CategoryRuleItem] | None = None


# ---------------------------------------------------------------- 识别测试


class IdentifyCacheMetaOut(BaseModel):
    """F-145: 识别缓存命中元信息。"""

    hit: bool = False
    source: str | None = None


class IdentifyTestIn(BaseModel):
    """兼容多种入参写法：filename / file_name / name，parent_dir / folder / directory。"""

    model_config = ConfigDict(populate_by_name=True)

    filename: str = Field(min_length=1)
    parent_dir: str = ""
    media_type: str = "auto"
    use_tmdb: bool = True
    ai_enabled: bool = True
    # 是否在识别结果里带「第N期」后缀（与 MonitorOrganizeTask.period_tag 同义）
    period_tag: bool = True

    @model_validator(mode="before")
    @classmethod
    def _normalize_aliases(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        data = dict(value)
        if not data.get("filename"):
            for alt in ("file_name", "name"):
                if data.get(alt):
                    data["filename"] = data[alt]
                    break
        if not data.get("parent_dir"):
            for alt in ("folder", "directory"):
                if data.get(alt):
                    data["parent_dir"] = data[alt]
                    break
        return data


class IdentifyTestOut(BaseModel):
    filename: str
    cleaned_name: str = ""
    title: str | None = None
    title_alt: str | None = None
    type: str = ""  # "movie" | "episode"，识别不出类型时为空
    year: int | None = None
    season: int | None = None
    episode: int | None = None
    episode_range: str | None = None
    screen_size: str | None = None
    media_type: str | None = None
    tmdb_id: str | None = None
    stage: str | None = None
    confidence: float = 0.0
    needs_confirm: bool = False
    is_pack: bool = False
    is_variety: bool = False
    period_no: int | None = None
    version_tag: str = ""
    part: str = ""
    reason: str = ""
    folder_name: str = ""
    file_name: str = ""
    candidates: list[dict[str, Any]] = Field(default_factory=list)
    cache: IdentifyCacheMetaOut = Field(default_factory=lambda: IdentifyCacheMetaOut())


# ---------------------------------------------------------------- AI 兜底识别配置


class AIConfigOut(BaseModel):
    enabled: bool = False
    available: bool = False
    source: str = "default"
    provider_preset: str = "custom"
    base_url: str = ""
    model: str = ""
    vision_model: str = ""
    effective_vision_model: str = ""
    vision_capable: str = "unknown"
    has_api_key: bool = False
    api_key_masked: str = ""
    api_key_source: str = "none"
    timeout: float = 60.0
    min_confidence: float = 0.6
    max_candidates: int = 5
    extra_prompt: str = ""
    updated_at: str | None = None
    updated_by: str | None = None


class AIConfigUpdateIn(BaseModel):
    enabled: bool | None = None
    provider_preset: str | None = Field(default=None, max_length=64)
    base_url: str | None = Field(default=None, max_length=500)
    model: str | None = Field(default=None, max_length=200)
    vision_model: str | None = Field(default=None, max_length=200)
    api_key: str | None = Field(default=None, max_length=1000)
    clear_api_key: bool = False
    timeout: float | None = Field(default=None, ge=5.0, le=300.0)
    min_confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    max_candidates: int | None = Field(default=None, ge=1, le=20)
    extra_prompt: str | None = Field(default=None, max_length=2000)


class AIConfigTestIn(BaseModel):
    base_url: str | None = Field(default=None, max_length=500)
    model: str | None = Field(default=None, max_length=200)
    vision_model: str | None = Field(default=None, max_length=200)
    api_key: str | None = Field(default=None, max_length=1000)
    timeout: float | None = Field(default=None, ge=5.0, le=120.0)
    extra_prompt: str | None = Field(default=None, max_length=2000)
    probe_vision: bool = True


class AIConfigTestOut(BaseModel):
    ok: bool
    latency_ms: int = 0
    model: str = ""
    vision_model: str = ""
    vision_capable: str = "unknown"
    vision_note: str = ""
    sample: str = ""
    error: str | None = None
    message: str = ""
    raw_reply: str = ""
    parsed: dict[str, Any] | None = None


class AIModelsFetchIn(BaseModel):
    base_url: str | None = Field(default=None, max_length=500)
    api_key: str | None = Field(default=None, max_length=1000)
    timeout: float | None = Field(default=None, ge=5.0, le=60.0)


class AIModelsFetchOut(BaseModel):
    ok: bool
    models: list[str] = Field(default_factory=list)
    error: str | None = None
    message: str = ""


class IdentifyCacheStatsOut(BaseModel):
    """F-046: 识别缓存统计响应。"""

    total: int = 0
    total_hits: int = 0
    hit_rate: float = 0.0
    oldest_at: datetime | None = None
    ttl_days: int = 90
    session_hits: int = 0
    session_misses: int = 0


class IdentifyCachePurgeIn(BaseModel):
    """F-046: 识别缓存按天数清理入参（0 表示清空全部）。"""

    older_than_days: int = Field(default=90, ge=0, le=3650)


class IdentifyCachePurgeOut(BaseModel):
    """F-046: 识别缓存清理结果。"""

    deleted: int = 0
    remaining: int = 0
    older_than_days: int = 90


class GlobalIdentifyWordItem(BaseModel):
    id: str = ""
    enabled: bool = True
    rule_type: Literal["ignore", "replace", "regex_replace", "tmdb_bind", "ep_offset"] = "replace"
    pattern: str = Field(..., min_length=1, max_length=256)
    replacement: str = Field(default="", max_length=256)
    tmdb_id: int | None = Field(default=None, ge=1)
    media_type: Literal["auto", "tv", "movie"] = "auto"
    season: int | None = Field(default=None, ge=0, le=99)
    episode_offset: int = Field(default=0, ge=-5000, le=5000)
    note: str = Field(default="", max_length=120)


class GlobalIdentifyWordsUpdateIn(BaseModel):
    rules: list[GlobalIdentifyWordItem] = Field(default_factory=list, max_length=300)


class GlobalIdentifyWordsOut(BaseModel):
    rules: list[GlobalIdentifyWordItem] = Field(default_factory=list)


class CustomNamingTemplateItem(BaseModel):
    id: str = Field(..., min_length=1, max_length=64)
    name: str = Field(..., min_length=1, max_length=60)
    tv_template: str = Field(..., min_length=1, max_length=240)
    movie_template: str = Field(..., min_length=1, max_length=240)


class NamingCenterAdvancedOut(BaseModel):
    naming_style_preset: Literal["standard", "multi_version", "custom"] = "standard"
    tv_special_policy: Literal["season00", "same_season", "exclude"] = "season00"
    allow_hdr_variants_coexist: bool = False
    restore_disguised_iso: bool = False
    custom_naming_templates: list[CustomNamingTemplateItem] = Field(default_factory=list)
    active_custom_template_id: str | None = None


class NamingCenterAdvancedIn(BaseModel):
    naming_style_preset: Literal["standard", "multi_version", "custom"] | None = None
    tv_special_policy: Literal["season00", "same_season", "exclude"] | None = None
    allow_hdr_variants_coexist: bool | None = None
    restore_disguised_iso: bool | None = None
    custom_naming_templates: list[CustomNamingTemplateItem] | None = None
    active_custom_template_id: str | None = None


class MediaHeaderProbeOut(BaseModel):
    ok: bool = False
    embedded_title: str = ""
    disguised_ext: str | None = None
    container: str = ""
    bytes_read: int = 0
    tool_used: str = ""
    error: str = ""


class VisionIdentifyOut(BaseModel):
    title: str = ""
    alt_title: str = ""
    media_type: str = "tv"
    year: int | None = None
    season: int | None = None
    episode: int | None = None
    confidence: float = 0.0
    reason: str = ""
    model_used: str = ""
    frames_used: int = 0
    header_title: str = ""
    disguised_ext: str | None = None
    candidates: list[dict[str, Any]] = Field(default_factory=list)


__all__ = [
    "AIConfigOut",
    "AIConfigTestIn",
    "AIConfigTestOut",
    "AIConfigUpdateIn",
    "AIModelsFetchIn",
    "AIModelsFetchOut",
    "BatchOverrideIn",
    "BatchOverrideOut",
    "BoardPrecheckOut",
    "BoardSeasonOut",
    "BoardWorkOut",
    "CategoryRuleItem",
    "CategoryRulesIn",
    "CategoryRulesOut",
    "GlobalIdentifyWordItem",
    "GlobalIdentifyWordsOut",
    "GlobalIdentifyWordsUpdateIn",
    "IdentifyCacheMetaOut",
    "IdentifyCachePurgeIn",
    "IdentifyCachePurgeOut",
    "IdentifyCacheStatsOut",
    "IdentifyTestIn",
    "IdentifyTestOut",
    "MediaHeaderProbeOut",
    "MonitorOverrideOut",
    "MonitorSourceCreateIn",
    "MonitorSourceOut",
    "MonitorSourceUpdateIn",
    "CustomNamingTemplateItem",
    "NamingCenterAdvancedIn",
    "NamingCenterAdvancedOut",
    "OrganizeTaskCreateIn",
    "OrganizeTaskOut",
    "OrganizeTaskUpdateIn",
    "PlanItemIdentifyOverrideIn",
    "PlanItemOut",
    "PlanItemOverrideIn",
    "RunBoardOut",
    "RunDetailOut",
    "RunOut",
    "ScanPreviewFile",
    "ScanPreviewOut",
    "StopTaskOut",
    "TaskRuntimeStatusOut",
    "VisionIdentifyOut",
]
