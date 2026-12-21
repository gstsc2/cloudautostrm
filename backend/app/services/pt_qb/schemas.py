from typing import Annotated, Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator

Identifier = Annotated[str, Field(pattern=r"^[\w.-]{1,64}$")]


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, str_max_length=16384)


class QbConnectionConfig(Model):
    url: str = ""
    username: str = "admin"
    password: str = ""
    verify_ssl: StrictBool = True
    qb_path_prefix: str = ""
    local_path_prefix: str = ""
    managed_tag: str = Field("cas_pt", pattern=r"^[\w.-]{1,64}$")
    disk_pause_threshold_gb: int = Field(default=50, ge=1, le=50000)
    rss_poll_interval_min: int = Field(default=15, ge=5, le=720)


class PtSourceItem(Model):
    id: Identifier
    name: str = Field(..., min_length=1, max_length=64)
    protocol: Literal["rss", "torznab"] = "rss"
    url: str = ""
    rss_url: str = ""
    api_key: str = ""
    allow_lan: StrictBool = False
    category_hint: Literal["auto", "movie", "tv", "anime", "documentary", "uhd_bluray"] = "auto"
    rss_auto_push: StrictBool = True
    enabled: StrictBool = True


class CategoryRouteRule(Model):
    media_type: Literal["movie", "tv", "anime", "documentary", "uhd_bluray", "default"]
    qb_category: str = Field(default="", max_length=64)
    save_path: str = Field(default="", max_length=512)
    organize_target_dir: str = Field(default="", max_length=512)
    dl_limit_kbps: int = Field(default=0, ge=0, le=10_485_760)
    up_limit_kbps: int = Field(default=0, ge=0, le=10_485_760)


class QualityAndSafetyPolicy(Model):
    tier_order: list[str] = [
        "4k_remux", "4k_bluray", "4k_web_dv_hdr", "4k_web",
        "1080p_remux", "1080p_bluray", "1080p_web", "720p",
    ]
    allow_raw_disc: StrictBool = False
    min_tier: str = "1080p_web"
    prefer_chinese_sub: StrictBool = True
    prefer_official_group: StrictBool = True
    exclude_dv_profile5_only: StrictBool = False
    exclude_cam_and_trailer: StrictBool = True
    official_groups: list[str] = Field(default=[
        "MTeam", "FRDS", "WiKi", "CMCT", "Beast", "CHD", "HDSky",
        "OurBits", "PTer", "TTG", "DoA", "HHWEB", "ADWeb", "LeagueWEB",
    ], max_length=100)
    include_regex: str = ""
    exclude_regex: str = ""
    skip_hr: StrictBool = True
    promo_mode: Literal["free_only", "half_or_free", "any"] = "free_only"
    missing_promo_policy: Literal["skip", "allow"] = "skip"
    min_seeders: int = Field(default=2, ge=0, le=10000)
    min_size_mb: int = Field(default=300, ge=0, le=10_485_760)
    max_size_gb: int = Field(default=120, ge=1, le=2048)
    dedup_same_work_episode: StrictBool = True
    allow_quality_upgrade: StrictBool = False


class SeedingAndOrganizePolicy(Model):
    auto_hardlink_on_complete: StrictBool = False
    trigger_emby_refresh_after_link: StrictBool = True
    auto_retire_enabled: StrictBool = False
    retire_only_managed: StrictBool = True
    min_seed_hours: int = Field(default=72, ge=1, le=87600)
    hr_retire_mode: Literal["never", "after_hr_hours"] = "never"
    hr_min_seed_hours: int = Field(default=168, ge=24, le=87600)
    target_ratio: float = Field(default=2.0, ge=0.1, le=100.0)
    max_seed_days: int = Field(default=30, ge=1, le=3650)
    retire_delete_source_files: StrictBool = False


class PtNotifyPolicy(Model):
    on_download_started: StrictBool = True
    on_download_completed: StrictBool = True
    on_torrent_error: StrictBool = True
    on_disk_space_low: StrictBool = True


class PtBrushReservedConfig(Model):
    """二期保守刷流预留字段（一期默认关闭、零后台动作，读写与备份全量保活不丢字段）。"""
    enabled: StrictBool = False
    free_only_enforced: StrictBool = True
    max_concurrent_downloading: int = Field(default=2, ge=1, le=20)
    max_daily_upload_gb: int = Field(default=0, ge=0, le=100000)
    dynamic_dl_limit_kbps: int = Field(default=0, ge=0, le=10_485_760)
    dynamic_up_limit_kbps: int = Field(default=0, ge=0, le=10_485_760)
    min_leechers: int = Field(default=3, ge=0, le=10000)
    max_seeders: int = Field(default=20, ge=0, le=10000)
    min_size_gb: int = Field(default=5, ge=0, le=2048)
    max_size_gb: int = Field(default=120, ge=1, le=4096)


TIERS = tuple(QualityAndSafetyPolicy().tier_order)
Category = Literal["movie", "tv", "anime", "documentary", "uhd_bluray", "default"]


def default_category_routes():
    return [CategoryRouteRule(media_type=t) for t in get_args(Category)]


class Subscription(Model):
    id: Identifier
    title: str = Field(min_length=1, max_length=160)
    aliases: list[str] = Field(default_factory=list, max_length=32)
    season: int | None = Field(None, ge=0, le=9999)
    tmdb_id: int | None = Field(None, gt=0)
    category: Category = "tv"
    min_tier: str | None = None
    skip_hr: StrictBool = True
    promo_mode: Literal["free_only", "half_or_free", "any"] = "free_only"
    enabled: StrictBool = True


class PtQbPluginConfig(Model):
    qb: QbConnectionConfig = Field(default_factory=QbConnectionConfig)
    subscriptions: list[Subscription] = Field(default_factory=list, max_length=100)
    sources: list[PtSourceItem] = Field(default_factory=list, max_length=20)
    category_routes: list[CategoryRouteRule] = Field(default_factory=default_category_routes)
    filter_policy: QualityAndSafetyPolicy = Field(default_factory=QualityAndSafetyPolicy)
    seeding_policy: SeedingAndOrganizePolicy = Field(default_factory=SeedingAndOrganizePolicy)
    notify_policy: PtNotifyPolicy = Field(default_factory=PtNotifyPolicy)
    brush_reserved: PtBrushReservedConfig = Field(default_factory=PtBrushReservedConfig)

    @model_validator(mode="after")
    def validate_rules(self):
        p = self.filter_policy
        if sorted(p.tier_order) != sorted(TIERS) or p.min_tier not in TIERS:
            raise ValueError("画质档位配置无效")
        if any((s.min_tier is not None and s.min_tier not in TIERS) or not s.title.strip()
               for s in self.subscriptions):
            raise ValueError("订阅配置无效")
        for ids in ([s.id for s in self.sources], [s.id for s in self.subscriptions],
                    [r.media_type for r in self.category_routes]):
            if len(ids) != len(set(ids)):
                raise ValueError("标识或分类重复")
        if bool(self.qb.qb_path_prefix) != bool(self.qb.local_path_prefix):
            raise ValueError("请同时配置路径映射两端")
        return self

    def route(self, category):
        routes = {r.media_type: r for r in self.category_routes}
        return routes.get(category) or routes.get("default") or CategoryRouteRule(media_type="default")
