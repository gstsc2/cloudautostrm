"""Workflow wire format, action allowlists and built-in templates."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import re
from typing import Annotated, Any, Literal

from apscheduler.triggers.cron import CronTrigger
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from app.core.errors import bad_request
from app.core.net_safety import mask_secrets, scrub_sensitive_text

Id = Annotated[int, Field(gt=0, le=2147483647)]
RunStatus = Literal["running", "success", "partial", "failed", "cancelled"]


class _Config(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)


class Drama(_Config):
    task_id: Id | None = None
    skip_post_process: bool = False


class Organize(_Config):
    task_id: Id | None = None
    source_id: Id | None = None
    source_filter: Literal["local", "offline", "all_enabled"] | None = None
    skip_post_actions: bool = False

    @model_validator(mode="after")
    def require_target(self):
        if not self.task_id and not self.source_id and not self.source_filter:
            raise ValueError("请选择整理任务、监控源或自动匹配范围")
        return self


class Strm(_Config):
    mode: Literal["incremental", "rebuild_0api"] = "incremental"
    account_ids: list[Id] | None = Field(default=None, min_length=1)
    refresh_first: bool = True


class MediaInfo(_Config):
    root: str = "/"
    probe_missing: bool = False
    max_probe: int = Field(default=15, ge=1, le=30)
    rescan_health: bool = False


class Health(_Config):
    root: str = "/"
    send_notify: bool = False


class Refresh(_Config):
    target_id: Id | None = None
    paths: list[str] | None = None


class Replica(_Config):
    limit: int = Field(default=5, ge=1, le=50)


class Notify(_Config):
    title: str = Field(min_length=1, max_length=200)
    content: str = Field(min_length=1, max_length=2000)
    channels: list[str] | None = None
    event_category: Literal["subscription", "transfer", "organize", "strm_sync", "health", "risk_alert", "system"] = "system"


class PtSearchPush(_Config):
    mode: Literal["missing_drama", "rss_poll"] = "missing_drama"
    keyword: str = Field(default="", max_length=128)
    max_push: int = Field(default=5, ge=1, le=20)


class PtSafeRetire(_Config):
    preview_only: bool = False
    delete_files_if_hardlinked: bool = False


class MetadataPosterComplete(_Config):
    dir_prefix: str = Field(default="", max_length=512)
    refresh_index_first: bool = True
    download_posters: bool = True
    download_episode_thumbs: bool = False
    notify_emby: bool = False


class CasReplicaSlim(_Config):
    preview_only: bool = False
    cold_days: int = Field(default=30, ge=7, le=3650)
    max_space_gb: int = Field(default=0, ge=0, le=100000)
    account_ids: list[Id] | None = Field(default=None, min_length=1)


class SubCacheSlim(_Config):
    pass


class CrossDriveSyncMigrate(_Config):
    sync_task_id: Id | None = None
    force_refresh: bool = False


class DeadlinkReviewClean(_Config):
    clean_mode: Literal["review_only", "clean_owned"] = "review_only"


class DriveCacheRefresh(_Config):
    account_ids: list[Id] | None = Field(default=None, min_length=1)
    target_path: str = Field(default="/", min_length=1, max_length=512)
    recursive: bool = True

    @model_validator(mode="after")
    def prevent_unbounded_full_root_storm(self):
        parts = [p.strip() for p in self.target_path.replace("\\", "/").split("/") if p.strip()]
        if any(p in (".", "..") for p in parts):
            raise ValueError("目录路径无效")
        self.target_path = "/" + "/".join(parts)
        if not parts and not self.account_ids:
            raise ValueError("刷新根目录时请至少指定一个网盘账号编号")
        return self


class SystemCheckOrBackup(_Config):
    operation: Literal["safe_backup", "selfcheck", "both"] = "safe_backup"


GateMetric = Literal[
    "new_files", "issues_count", "missing_mediainfo", "strm_written", "seeded_replicas",
    "freed_space_mb", "deadlinks_found", "pt_pushed_count", "pt_retired_count",
]


class Gate(_Config):
    metric: GateMetric = "new_files"
    op: Literal[">", ">=", "==", "!=", "<", "<="] = ">"
    threshold: int = 0


_ACTIONS = {
    "drama_run_task": (Drama, "执行追剧任务"),
    "pt_search_push": (PtSearchPush, "PT 搜新集推送下载"),
    "pt_safe_retire": (PtSafeRetire, "PT 达标安全退种"),
    "organize_run_task": (Organize, "执行整理入库"),
    "strm_generate": (Strm, "生成影音快捷文件"),
    "mediainfo_sync": (MediaInfo, "补齐媒体编码信息"),
    "metadata_poster_complete": (MetadataPosterComplete, "增量刮削资料与海报"),
    "media_library_refresh": (Refresh, "刷新外部媒体库"),
    "cas_replica_slim": (CasReplicaSlim, "冷门秒传副本瘦身"),
    "sub_cache_slim": (SubCacheSlim, "子号播放缓存瘦身"),
    "replica_seed_batch": (Replica, "子号预铺补片"),
    "cross_drive_sync_migrate": (CrossDriveSyncMigrate, "执行跨盘同步搬迁"),
    "library_health_scan": (Health, "媒体库健康巡检"),
    "deadlink_review_clean": (DeadlinkReviewClean, "疑似死链复核与清理"),
    "drive_cache_refresh": (DriveCacheRefresh, "精准刷新网盘目录缓存"),
    "system_check_or_backup": (SystemCheckOrBackup, "系统体检或安全备份"),
    "notify_dispatch": (Notify, "发送消息通知"),
    "condition_gate": (Gate, "条件判断"),
}


class EventConfig(_Config):
    event_type: Literal[
        "tg_capture", "ingest_done", "risk_freeze", "pt_download_done", "replica_space_high",
        "deadlink_confirmed", "offline_done", "playback_error_spike",
    ]
    cooldown_sec: int = Field(default=60, ge=0, le=2147483647)


class CronConfig(_Config):
    cron: str = Field(default="", max_length=256)
    timezone: str = "Asia/Shanghai"


def _weekday(value: str) -> str:
    # The panel uses Sunday=0/7. APScheduler uses Monday=0.
    if value == "*" or not re.fullmatch(r"[0-7*/,\-]+", value):
        return value
    days = set()
    for part in value.split(","):
        span, _, stride = part.partition("/")
        start, _, end = span.partition("-")
        lo = 0 if span == "*" else int(start)
        hi = 6 if span == "*" else int(end or ("7" if stride else start))
        if lo > hi or hi > 7 or ("/" in part and not stride) or span.endswith("-"):
            raise ValueError("星期范围无效")
        days.update((day - 1) % 7 for day in range(lo, hi + 1, int(stride or 1)))
    return ",".join(map(str, sorted(days)))


def workflow_cron_trigger(config: dict) -> CronTrigger:
    if not config.get("cron"):
        raise bad_request("WORKFLOW_CRON_REQUIRED", "请输入定时表达式")
    try:
        fields = config["cron"].split()
        fields[-1] = _weekday(fields[-1])
        trigger = CronTrigger.from_crontab(" ".join(fields), timezone=config["timezone"])
        first = trigger.get_next_fire_time(None, datetime.now(timezone.utc))
        second = trigger.get_next_fire_time(first, first) if first else None
        if not second:
            raise ValueError("没有下次执行时间")
    except (ValueError, TypeError, LookupError, OverflowError) as exc:
        raise bad_request("WORKFLOW_CRON_INVALID", "定时表达式或时区无效") from exc
    if (second - first).total_seconds() < 300:
        raise bad_request("WORKFLOW_CRON_TOO_FREQUENT", "执行间隔至少为 5 分钟")
    trigger.jitter = 15
    return trigger


def _trigger(kind: str, config: dict) -> dict:
    schema = {"manual": _Config, "event": EventConfig, "cron": CronConfig}.get(kind)
    if schema is None:
        raise bad_request("WORKFLOW_TRIGGER_INVALID", "触发方式无效")
    try:
        result = schema.model_validate(config).model_dump()
    except ValidationError as exc:
        raise bad_request("WORKFLOW_TRIGGER_INVALID", "触发条件无效") from exc
    if kind == "cron":
        workflow_cron_trigger(result)
    return result


class WorkflowStep(_Config):
    id: str = Field(default="", max_length=64)
    type: str
    name: str = Field(default="", max_length=128)
    enabled: bool = True
    on_error: Literal["abort", "continue"] = "abort"
    config: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def normalize(self):
        if self.type not in _ACTIONS:
            raise bad_request("WORKFLOW_MODULE_INVALID", "不支持该工作流步骤")
        schema, label = _ACTIONS[self.type]
        self.name = self.name or label
        try:
            self.config = schema.model_validate(self.config).model_dump()
        except ValidationError as exc:
            raise bad_request("WORKFLOW_STEP_CONFIG_INVALID", f"{label}的配置无效") from exc
        return self


class WorkflowStepTrialIn(_Config):
    step: WorkflowStep
    mock_metrics: dict[GateMetric, int] | None = None


class WorkflowStepTrialOut(BaseModel):
    job_id: str
    status: Literal["running", "success", "skipped", "failed", "cancelled"]
    duration_ms: int
    summary: str
    error_message: str | None
    metrics: dict[str, int | bool]


class WorkflowCreate(_Config):
    name: str = Field(min_length=1, max_length=128)
    description: str | None = Field(default=None, max_length=512)
    enabled: bool = True
    trigger_type: str = "manual"
    trigger_config: dict[str, Any] = Field(default_factory=dict)
    steps: list[WorkflowStep] = Field(default_factory=list)

    @model_validator(mode="after")
    def normalize(self):
        if len(self.steps) > 12:
            raise bad_request("WORKFLOW_STEPS_LIMIT", "每个工作流最多 12 步")
        for i, step in enumerate(self.steps, 1):
            step.id = step.id or f"step_{i}"
        if len({s.id for s in self.steps}) != len(self.steps):
            raise bad_request("WORKFLOW_STEP_CONFIG_INVALID", "步骤编号重复")
        self.trigger_config = _trigger(self.trigger_type, self.trigger_config)
        return self


class WorkflowUpdate(_Config):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    description: str | None = Field(default=None, max_length=512)
    enabled: bool | None = None
    trigger_type: str | None = None
    trigger_config: dict[str, Any] | None = None
    steps: list[WorkflowStep] | None = None

    def merge(self, original: WorkflowCreate) -> WorkflowCreate:
        changes = self.model_dump(exclude_unset=True)
        if changes.get("trigger_type", original.trigger_type) != original.trigger_type:
            changes.setdefault("trigger_config", {})
        try:
            return WorkflowCreate.model_validate({**original.model_dump(include=set(WorkflowCreate.model_fields)), **changes})
        except ValidationError as exc:
            raise bad_request("VALIDATION_ERROR", "工作流配置无效") from exc


class WorkflowToggle(_Config):
    enabled: bool


class WorkflowFromPreset(_Config):
    preset_key: str
    enabled: bool = True


class WorkflowPresetOut(WorkflowCreate):
    description: str
    preset_key: str


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


class WorkflowDefinitionOut(WorkflowCreate):
    id: int
    preset_key: str | None
    last_run_status: RunStatus | None
    last_run_at: datetime | None
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_row(cls, row):
        data = {k: getattr(row, k) for k in cls.model_fields if k not in ("steps", "trigger_config")}
        for ts_field in ("last_run_at", "created_at", "updated_at"):
            data[ts_field] = _as_utc(data.get(ts_field))
        steps = json.loads(row.steps_json)
        # 旧版只在执行时限制批量大小。读取旧记录时沿用当时的实际执行范围。
        limits = {"mediainfo_sync": ("max_probe", 30), "replica_seed_batch": ("limit", 50)}
        for step in steps:
            if step.get("type") in limits:
                key, maximum = limits[step["type"]]
                cfg = step.get("config", {})
                if type(cfg.get(key)) is int:
                    cfg[key] = max(1, min(maximum, cfg[key]))
        return cls(**data, steps=steps, trigger_config=json.loads(row.trigger_config_json))


class WorkflowListOut(BaseModel):
    items: list[WorkflowDefinitionOut]
    presets: list[WorkflowPresetOut]


class WorkflowStarted(BaseModel):
    ok: bool = True
    run_id: int
    job_id: str
    status: Literal["running"] = "running"


def scrub(value: Any) -> str:
    return mask_secrets(scrub_sensitive_text(str(value), max_len=1000))[:1000]


class WorkflowRunOut(BaseModel):
    id: int
    workflow_id: int
    trigger_source: str
    status: RunStatus
    started_at: datetime
    finished_at: datetime | None
    duration_ms: int
    step_results: list[dict[str, Any]]
    error_message: str | None

    @classmethod
    def from_row(cls, row):
        data = {k: getattr(row, k) for k in cls.model_fields if k != "step_results"}
        for ts_field in ("started_at", "finished_at"):
            data[ts_field] = _as_utc(data.get(ts_field))
        if row.error_message:
            data["error_message"] = scrub(row.error_message)
        return cls(**data, step_results=json.loads(row.step_results_json))


def _preset(key, name, config, *steps, description="") -> WorkflowPresetOut:
    return WorkflowPresetOut(
        preset_key=key, name=name, description=description,
        trigger_type="cron" if "cron" in config else "event", trigger_config=config,
        steps=[WorkflowStep(type=kind, config=params, on_error=policy[0] if policy else "abort")
               for kind, params, *policy in steps],
    )


def _notify(category, title, content):
    return "notify_dispatch", dict(event_category=category, title=title, content=content)


_LEGACY_PRESET_MAP = {preset.preset_key: preset for preset in (
    _preset("tg_to_emby", "电报频道捕获新片自动入库并刷新媒体库", dict(event_type="tg_capture", cooldown_sec=30),
            ("drama_run_task", dict(skip_post_process=True)), ("condition_gate", dict(metric="new_files", op=">")),
            ("strm_generate", dict(mode="incremental")), ("media_library_refresh", {}),
            _notify("strm_sync", "🎬 工作流完成：{workflow_name}", "本次生成 {strm_written} 个影音快捷文件并已刷新媒体库")),
    _preset("ingest_to_seed", "入库后补齐媒体编码信息并预铺子号", dict(event_type="ingest_done", cooldown_sec=60),
            ("condition_gate", dict(metric="new_files", op=">")), ("mediainfo_sync", dict(probe_missing=False)),
            ("replica_seed_batch", dict(limit=10)),
            _notify("transfer", "🚀 子号预铺完成：{workflow_name}", "已同步媒体编码信息 {mediainfo_written} 项，子号铺片处理 {seeded_replicas} 项")),
    _preset("weekly_health_mediainfo", "每周一媒体库体检与异常周报", dict(cron="15 8 * * 1", timezone="Asia/Shanghai"),
            ("mediainfo_sync", dict(probe_missing=True, max_probe=15)), ("library_health_scan", dict(send_notify=False)),
            ("condition_gate", dict(metric="issues_count", op=">")),
            _notify("health", "📊 媒体库巡检发现 {issues_count} 项待处理", "工作流 {workflow_name} 检测出 {issues_count} 项需处理问题，请前往媒体库巡检查看")),
    _preset("risk_freeze_alert", "播放风控冻结自动补片与告警", dict(event_type="risk_freeze", cooldown_sec=120),
            ("replica_seed_batch", dict(limit=8)),
            ("condition_gate", dict(metric="seeded_replicas", op=">", threshold=0)),
            _notify("risk_alert", "🛡️ 播放风控冻结应急处置", "检测到账号触发风控冷却保护，已自动推进 {seeded_replicas} 项子号补片任务")),
)}


PRESETS = (
    _preset("pt_auto_loop", "PT 全自动下载入库退种闭环", dict(event_type="pt_download_done", cooldown_sec=30),
            ("organize_run_task", dict(source_filter="local", skip_post_actions=True)),
            ("metadata_poster_complete", {}), ("media_library_refresh", {}),
            ("pt_safe_retire", {}, "continue"), ("condition_gate", {}),
            _notify("organize", "{工作流名称}", "新增 {新增文件数} 个文件，安全退种 {安全退种数} 个"),
            description="下载完成后整理本地文件，补齐资料并刷新媒体库，最后移除达标的做种任务。"),
    _preset("sunday_space_slim", "每周日空间自动大瘦身", dict(cron="0 4 * * 0"),
            ("cas_replica_slim", dict(cold_days=30)), ("sub_cache_slim", {}, "continue"),
            ("pt_safe_retire", dict(delete_files_if_hardlinked=True), "continue"),
            ("system_check_or_backup", dict(operation="safe_backup"), "continue"),
            ("condition_gate", dict(metric="freed_space_mb")),
            _notify("system", "{工作流名称}", "释放 {释放空间MB} 兆字节，安全退种 {安全退种数} 个"),
            description="每周日清理冷门副本与播放缓存，核验硬链接后清理达标种子的源文件，并生成脱敏备份。"),
    _preset("dawn_self_heal_patrol", "凌晨全库自愈巡检（仅异常告警）", dict(cron="20 3 * * *"),
            ("deadlink_review_clean", dict(clean_mode="clean_owned")),
            ("mediainfo_sync", dict(probe_missing=True, max_probe=15)), ("library_health_scan", {}),
            ("system_check_or_backup", dict(operation="selfcheck"), "continue"),
            ("condition_gate", dict(metric="issues_count")),
            _notify("health", "{工作流名称}", "发现 {问题条数} 项问题，待补媒体信息 {待补媒体信息数} 项"),
            description="每天凌晨清理本系统生成的失效快捷文件，补齐编码信息并巡检，仅在发现问题时通知。"),
    _preset("risk_freeze_self_rescue", "账号风控冻结自救", dict(event_type="risk_freeze", cooldown_sec=120),
            ("sub_cache_slim", {}, "continue"), ("replica_seed_batch", dict(limit=12)),
            _notify("risk_alert", "{工作流名称}", "账号进入冷却期，已处理 {子号播种数} 项子号补片任务"),
            description="账号进入风控冷却期后清理子号冷门缓存，尝试补片并发送提醒。"),
    _preset("offline_auto_ingest", "网盘离线全自动入库", dict(event_type="offline_done", cooldown_sec=45),
            ("organize_run_task", dict(source_filter="offline", skip_post_actions=True)),
            ("strm_generate", {}), ("metadata_poster_complete", {}, "continue"),
            ("media_library_refresh", {}), ("condition_gate", {}),
            _notify("organize", "{工作流名称}", "新增 {新增文件数} 个文件，生成 {新生成快捷文件数} 个影音快捷文件"),
            description="网盘离线下载完成后整理入库，生成影音快捷文件，补齐资料并刷新媒体库。"),
    _preset("dual_source_drama_fill", "网盘与 PT 双源追剧补位联动", dict(cron="35 */6 * * *"),
            ("drama_run_task", dict(skip_post_process=True)),
            ("pt_search_push", dict(mode="missing_drama", max_push=5), "continue"),
            ("strm_generate", {}), ("media_library_refresh", {}), ("condition_gate", {}),
            _notify("subscription", "{工作流名称}", "新增 {新增文件数} 个文件，推送 {新推下载数} 项下载"),
            description="每六小时执行网盘追剧，按片名搜索并推送新集，生成影音快捷文件后刷新媒体库。"),
)
