"""投影、投递和只读查询契约。不要把扫描游标、网盘参数混入落盘请求。"""

from __future__ import annotations

import unicodedata
from collections.abc import Sequence
from pathlib import Path
from typing import Annotated, Literal, Protocol, Self

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, field_validator, model_validator

MAX_ITEMS = 512
MAX_BYTES = 1 << 20


class NeedsResync(RuntimeError):
    """数据面要求按当前数据库版本重新建立清单。"""


Int64 = Annotated[int, Field(ge=-(1 << 63), lt=1 << 63)]
AccountID = Annotated[int, Field(gt=0, lt=1 << 63)]
Epoch = Annotated[int, Field(ge=0, lt=1 << 64)]


def _identifier(value: str) -> str:
    if not value.strip() or "\x00" in value or len(value.encode()) > 256:
        raise ValueError("标识为空或过长")
    return value


def validate_relative_path(path: str, *, directory: bool = False) -> str:
    """和落盘端一样逐段检查，不把危险路径清洗成另一个合法路径。"""
    if directory and path == ".":
        return path
    if (not directory and not path.endswith(".strm")) or len(path.encode()) > 4096:
        raise ValueError("文件类型不对或路径过长")
    if any(c in '\\:<>"|?*' or unicodedata.category(c) == "Cc" for c in path):
        raise ValueError("路径包含非法字符")
    for part in path.split("/"):
        if not part or part.endswith((".", " ")) or part.startswith(".strmtmp.") or len(part.encode()) > 255:
            raise ValueError("目录或文件名无效")
    return path


Identifier = Annotated[str, AfterValidator(_identifier)]
RelativePath = Annotated[str, AfterValidator(validate_relative_path)]


class _Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)


class RankTuple(_Contract):
    account_priority: Int64
    quality_score: Int64
    size: Int64
    updated_unix: Int64


class StrmProjectionItem(_Contract):
    rel_key_hash: Identifier
    rel_path: RelativePath
    strm_content: str = Field(repr=False)
    account_id: AccountID
    source_id: Identifier
    source_epoch: Epoch
    rank_tuple: RankTuple
    op: Literal["upsert", "delete"]

    @model_validator(mode="after")
    def _check_content(self) -> Self:
        if ((self.op == "upsert" and not self.strm_content.strip())
                or len(self.strm_content.encode()) > 8192 or any(c in self.strm_content for c in "\x00\r\n")):
            raise ValueError("播放地址为空、过长或含有换行")
        return self

    def rank_key(self) -> tuple:
        r = self.rank_tuple
        return (r.account_priority, -r.quality_score, -r.size, -r.updated_unix, self.account_id, self.source_id)


class DatabaseIdentity(_Contract):
    database_instance_uuid: Identifier
    restore_generation_id: Identifier


def json_byte_count(model: BaseModel) -> int:
    """Go encoding/json 还会转义 HTML 字符和两种 Unicode 分行符。"""
    raw = model.model_dump_json().encode()
    return len(raw) + 5 * sum(raw.count(c) for c in b"<>&") + 3 * sum(
        raw.count(c.encode()) for c in ("\u2028", "\u2029")
    )


class RootMutation(DatabaseIdentity):
    expected_root_dir: str = Field(min_length=1, max_length=4096)

    @field_validator("expected_root_dir")
    @classmethod
    def _root(cls, value):
        if not value.strip() or "\x00" in value:
            raise ValueError("STRM 根目录无效")
        return str(Path(value))


class ApplyBatchPayload(RootMutation):
    batch_id: Identifier
    items: tuple[StrmProjectionItem, ...] = Field(min_length=1, max_length=MAX_ITEMS)

    @field_validator("items", mode="before")
    @classmethod
    def _freeze_items(cls, value):
        return tuple(value) if isinstance(value, list) else value

    @model_validator(mode="after")
    def _check_size(self) -> Self:
        if json_byte_count(self) > MAX_BYTES:
            raise ValueError("这批文件过大，请拆分后再试")
        return self


class QuarantinePayload(RootMutation):
    """一条请求只对应一个已点查的稳定身份和版本。"""

    batch_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")
    rel_path: RelativePath
    account_id: AccountID
    source_id: Identifier
    source_epoch: Epoch
    confirmation: Literal["CONFIRMED_NOT_FOUND"]


class BatchAck(_Contract):
    batch_id: Identifier
    durable: bool
    accepted: int = Field(default=0, ge=0)
    ignored: int = Field(default=0, ge=0)
    committed_dirs: tuple[str, ...] = ()
    needs_resync: bool = False

    @field_validator("committed_dirs", mode="before")
    @classmethod
    def _freeze_dirs(cls, value):
        return tuple(value) if isinstance(value, list) else value

    @field_validator("committed_dirs")
    @classmethod
    def _check_dirs(cls, dirs):
        for path in dirs:
            validate_relative_path(path, directory=True)
        return dirs


class StrmManifestReader(Protocol):
    """只查询给定范围和候选集的归属，空候选集不得退化为全表扫描。"""

    def query_owned_paths(
        self, *, root_dir: Path, mode: str, account_id: int, rel_paths: Sequence[str],
    ) -> set[str]: ...


class ScanScope(DatabaseIdentity):
    """一个扫描周期绑定一个账号、一棵目录树和一个数据库恢复代次。"""

    scan_id: Identifier
    account_id: AccountID
    root_id: str = Field(min_length=1)
    root_path: str = "/"
    snapshot: bool = False


class ScopeScanReader(Protocol):
    def is_complete(self, scope: ScanScope) -> bool: ...


def get_scope_scan_completeness(reader: ScopeScanReader, scope: ScanScope) -> bool:
    """只读。未扫完、待确认、范围不匹配或正在重建时均不允许清理孤儿。"""
    return not scope.snapshot and not getattr(reader, "skipped_invalid", 0) and reader.is_complete(scope) is True
