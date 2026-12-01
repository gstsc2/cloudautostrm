from __future__ import annotations

from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base


class MonitorOrganizeTask(Base):
    """整理任务：把某个监控源扫到的文件，按分类规则整理到 target_root 下的分类目录。

    mode=dry_run 只出计划表（默认），mode=apply 才真动网盘。

    字段命名尽量对齐现网 `/api/media-organize/tasks` 的 config 键，方便将来侧车与 fork
    两条线共用同一套前端与日志；命名模板留空表示「继承全局默认」（与现网约定一致）。
    """

    __tablename__ = "monitor_organize_tasks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    source_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("monitor_sources.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    # 目标根目录（网盘内绝对路径）：分类规则的 target 是相对它的子目录
    target_root: Mapped[str] = mapped_column(Text, nullable=False)
    # dry_run / apply
    mode: Mapped[str] = mapped_column(String(16), nullable=False, server_default="dry_run")
    # 冲突策略：skip / replace / coexist（MVP 实现 skip、coexist）
    conflict_policy: Mapped[str] = mapped_column(String(16), nullable=False, server_default="skip")
    # move（移动+改名）/ rename（原地改名：目标目录恒为源文件所在目录）
    action_type: Mapped[str] = mapped_column(String(16), nullable=False, server_default="move")
    # auto（自动判断影视）/ movie / tv（强制）
    media_type: Mapped[str] = mapped_column(String(16), nullable=False, server_default="auto")
    # 目录布局：
    #   auto          = 分类目录/作品目录(/季目录)（默认）
    #   flat          = 作品目录(/季目录) 直接放在 target_root 下（忽略分类）
    #   source        = 完全沿用文件在源目录里的相对目录，只改文件名
    #   keep_category = 保留源相对路径第一层目录名，其后接作品目录(/季目录)
    dir_layout: Mapped[str] = mapped_column(String(16), nullable=False, server_default="auto")
    # 是否允许新建目标目录；true 时目标目录不存在就跳过该文件
    no_new_dirs: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="0")
    # 是否用 TMDB 识别（关掉就只剩规则阶）
    use_tmdb: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="1")
    # 单次运行最多处理多少个作品（0=不限）
    max_works_per_run: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")

    # 目录模板（空=继承全局默认）
    movie_dir_template: Mapped[str | None] = mapped_column(String(255), nullable=True)
    tv_dir_template: Mapped[str | None] = mapped_column(String(255), nullable=True)
    season_folder_template: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # 文件名模板（空=用站点 TMDB 设置里的 guessit 模板；变量与站点既有模板一致）
    tv_rename_template: Mapped[str | None] = mapped_column(String(255), nullable=True)
    movie_rename_template: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # 是否允许调用 AI 兜底识别（全局 AI 未配置时本开关无意义）
    ai_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="1")
    # 是否在文件名里输出「第N期」标签（综艺）；关掉就只剩集号 + 版本词 + 上/下
    period_tag: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="1")
    # F-149：综艺集号策略的任务级覆盖（空=继承全局；per_period=每期一集 / per_file=每文件一集）
    variety_episode_mode: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # apply 成功后是否清空「被搬空」的源目录（只清本次移动涉及的路径，非空即停）
    clean_empty_dirs: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="0")
    # 洗版择优策略：off（不处理）/ keep_best（同作品同季同集只留最优一个）
    dedupe_policy: Mapped[str] = mapped_column(String(16), nullable=False, server_default="off")
    # 是否联动搬移/改名同名字幕等伴随文件（默认关，兼容老任务）
    move_sidecars: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="0")
    # 伴随文件扩展名白名单（逗号分隔，留空使用默认 .srt,.ass,.ssa,.sub,.vtt,.sup,.idx）
    sidecar_exts: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # 自定义识别词（JSON 数组，rule_type 语义对齐现网：replace / regex_replace / ignore）
    words_replace: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 刷库钩子配置（JSON：{"enabled": true, "plugin": "plex", "config": {...}, "path_map": {...}}）
    refresh_config: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 后处理动作（JSON 数组字符串，如 ["strm","nfo","refresh","notify"]），由 media_post 流水线消费
    post_actions_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    # F-059: 冗余区配置（JSON：{"root":"/冗余","layout":"month","keep_days":0,"dedupe_by":["target_name","size"],"redundant_on_dedupe":false}）
    redundant_config: Mapped[str | None] = mapped_column(Text, nullable=True)

    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="1")
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    source = relationship("MonitorSource", back_populates="tasks")
    runs = relationship(
        "MonitorOrganizeRun",
        back_populates="task",
        lazy="selectin",
        cascade="all, delete-orphan",
    )
    overrides = relationship(
        "MonitorOrganizeOverride",
        back_populates="task",
        lazy="selectin",
        cascade="all, delete-orphan",
    )


__all__ = ["MonitorOrganizeTask"]
