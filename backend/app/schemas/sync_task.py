from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, Field


SyncEndpointType = Literal["local", "openlist", "netdisk"]
SyncMode = Literal["one_way", "two_way"]


class SyncEndpoint(BaseModel):
    type: SyncEndpointType
    path: str = Field(min_length=1)
    account_id: int | None = None
    account_name: str | None = None
    drive_type: str | None = None


class SyncStrategy(BaseModel):
    overwrite: bool = False
    one_way_delete_extras: bool = False
    force_refresh: bool = False
    concurrency: int = Field(default=4, ge=1, le=32)
    request_interval_seconds: float = Field(default=0.0, ge=0.0, le=5.0)
    openlist_copy_batch_size: int = Field(default=200, ge=1, le=5000)
    # 自动洗码：仅当目标网盘为移动云盘(cloud139)时生效。上传后检测文件是否被和谐，
    auto_wash: bool = True
    # v2.40.0: 同步成功后安全删除源网盘/源本地文件（仅单向同步生效，跳过/失败/取消绝不删源）
    delete_source_after_sync: bool = False
    # v2.40.0: 防和谐假后缀（如 ".iso"，仅对视频文件在目标端追加，如 Movie.mkv -> Movie.mkv.iso）
    fake_ext: str = Field(default="", max_length=16)
    # v2.40.0: 强制洗码（上传视频文件时在尾部追加 32 字节无害随机填充，彻底改写 MD5/SHA1 绕开哈希和谐）
    force_wash_md5: bool = False
    # v2.40.0: 仅重试指定相对路径列表（由「一键重试失败文件」传入）
    only_paths: list[str] | None = None


def _check_delete_options(strategy: SyncStrategy) -> SyncStrategy:
    if strategy.delete_source_after_sync and strategy.one_way_delete_extras:
        raise ValueError("不能同时开启“同步后删除源文件”和“删除目标端多余文件”，否则下次同步会删除唯一副本。请只选一项。")
    return strategy


# 仅校验输入，保留旧任务的读取和修正能力。
SyncStrategyIn = Annotated[SyncStrategy, AfterValidator(_check_delete_options)]


class SyncTaskBase(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    enabled: bool = True
    source: SyncEndpoint
    target: SyncEndpoint
    mode: SyncMode = "one_way"
    strategy: SyncStrategyIn = Field(default_factory=SyncStrategy)
    drama_task_uids: list[str] = Field(default_factory=list)
    addition: dict[str, Any] = Field(default_factory=dict)


class SyncTaskCreateIn(SyncTaskBase):
    pass


class SyncTaskUpdateIn(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    enabled: bool | None = None
    source: SyncEndpoint | None = None
    target: SyncEndpoint | None = None
    mode: SyncMode | None = None
    strategy: SyncStrategyIn | None = None
    drama_task_uids: list[str] | None = None
    addition: dict[str, Any] | None = None


class SyncExecutionOut(BaseModel):
    id: int
    sync_task_id: int
    status: str
    started_at: datetime
    finished_at: datetime | None = None
    stage: str | None = None
    run_log: str | None = None
    stats: dict[str, Any] = {}
    message: str | None = None
    cancel_requested_at: datetime | None = None
    cancel_requested_by: int | None = None
    cancel_message: str | None = None


class SyncTaskOut(BaseModel):
    id: int
    uid: str
    name: str
    enabled: bool
    source: SyncEndpoint
    target: SyncEndpoint
    mode: SyncMode
    strategy: SyncStrategy
    drama_task_uids: list[str] = Field(default_factory=list)
    addition: dict[str, Any] = Field(default_factory=dict)
    is_running: bool = False
    running_execution_id: int | None = None
    latest_execution: dict[str, Any] | None = None
    created_at: datetime
    updated_at: datetime


class SyncRunIn(BaseModel):
    strategy: SyncStrategyIn | None = None


class SyncCancelIn(BaseModel):
    message: str | None = Field(default=None, max_length=2000)
