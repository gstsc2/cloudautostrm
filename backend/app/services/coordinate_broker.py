"""Read-only translation between cloud, STRM and media server coordinates."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
import json
import logging
from pathlib import Path, PurePosixPath
import re
from typing import Any, Literal
from urllib.parse import parse_qs, unquote, urlsplit

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.net_safety import is_path_within, scrub_sensitive_text
from app.core.playback_contract import (
    _STRM_DL_RE, Dl2InvalidPathError, normalize_dl2_path, resolve_dl2_drive_key, verify_dl2_anchor,
)
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache as Cache
from app.models.media_post import ExternalMediaTarget
from app.services.media_parser.types import VIDEO_EXTS

logger = logging.getLogger(__name__)


class CoordState(StrEnum):
    EXISTS = "exists"
    CONFIRMED_NOT_FOUND = "confirmed_not_found"
    TRANSIENT_ERROR = "transient_error"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class StrmAnchor:
    drive_key: str
    clean_path: str
    fid: str
    pick_code: str
    account_id: int
    file_size: int
    verified: bool


@dataclass(frozen=True, slots=True)
class CloudTarget:
    account_id: int
    account_name: str
    drive_type: str
    full_path: str
    fid: str
    basis: Literal["anchor", "unique_exact_path"]
    state: CoordState = CoordState.EXISTS


@dataclass(frozen=True, slots=True)
class MediaPath:
    target_id: int
    kind: str
    path: str


@dataclass(frozen=True, slots=True)
class RefreshPrecheck:
    status: str
    hit_count: int
    reason: str

    @property
    def blocked(self) -> bool:
        return self.status == "blocked_unmapped"


@dataclass(frozen=True, slots=True)
class MappingRecommendation:
    recommended_path_prefix: str | None
    recommended_strm_path_map: list[dict[str, str]]
    hit_ratio: float
    samples: list[dict[str, Any]]
    reason: str


def safe_reason(value: Any, limit: int = 400) -> str:
    text = re.sub(r"(?i)(?:https?|socks[45]h?)://[^\s]+", "[URL]", str(value or ""))
    text = re.sub(r"(?i)(?:\w*token|sig|pc|proxy|api_key)\s*=\s*[^&\s]*", "***", text)
    return scrub_sensitive_text(text, max_len=limit)


def _text(value: Any) -> str:
    return str(value).strip() if value is not None else ""


def _norm_path(value: Any) -> str:
    return _text(value).replace("\\", "/").rstrip("/")


def _apply_prefix(path: str, prefix: Any) -> str:
    """把本地/网盘路径映射成媒体服务器视角的路径（prefix 为空则原样返回）。"""
    cleaned = _norm_path(path)
    head = _norm_path(prefix)
    if not head:
        return cleaned
    if not cleaned:
        return head
    if cleaned == head or cleaned.startswith(head + "/"):
        return cleaned
    return f"{head}/{cleaned.lstrip('/')}"


def parse_strm_path_map(raw_map: Any) -> list[tuple[str, str]]:
    """v2.50.0 (B-06): 解析显式 STRM 路径替换映射（支持多行 `/strm => /vol3/strm`、dict 或 list[dict]），按源前缀长度降序。"""
    pairs: list[tuple[str, str]] = []
    if not raw_map:
        return pairs
    if isinstance(raw_map, dict):
        for k, v in raw_map.items():
            src = _norm_path(k)
            dst = _norm_path(v)
            if src and dst:
                pairs.append((src, dst))
    elif isinstance(raw_map, list):
        for item in raw_map:
            if isinstance(item, dict):
                src = _norm_path(item.get("from_prefix") or item.get("from") or item.get("src") or item.get("source"))
                dst = _norm_path(item.get("to_prefix") or item.get("to") or item.get("dst") or item.get("target"))
                if src and dst:
                    pairs.append((src, dst))
            elif isinstance(item, (list, tuple)) and len(item) >= 2:
                src = _norm_path(item[0])
                dst = _norm_path(item[1])
                if src and dst:
                    pairs.append((src, dst))
    elif isinstance(raw_map, str):
        for line in raw_map.splitlines():
            text = line.strip()
            if not text or text.startswith("#"):
                continue
            sep = "=>" if "=>" in text else ("->" if "->" in text else (":" if text.count(":") == 1 else ""))
            if not sep:
                continue
            left, right = text.split(sep, 1)
            src = _norm_path(left)
            dst = _norm_path(right)
            if src and dst:
                pairs.append((src, dst))
        # 快照兼容的等号语法优先级最低，不能覆盖显式规则。
        known = {src for src, _ in pairs}
        for line in raw_map.splitlines():
            if line.lstrip().startswith("#") or "=>" in line or "->" in line or "=" not in line:
                continue
            left, right = (p.strip().rstrip("/") for p in line.split("=", 1))
            if left and right and left not in known:
                pairs.append((left, right))
                known.add(left)
    pairs.sort(key=lambda pair: len(pair[0]), reverse=True)
    return pairs


def apply_strm_path_mapping(
    path: str,
    *,
    strm_root_dir: str | None = None,
    path_prefix: Any = None,
    strm_path_map: Any = None,
) -> str:
    """v2.50.0 (B-06): 将容器内 STRM 路径精确映射为媒体服务器视角路径（优先显式替换，次之替换 strm_root_dir，杜绝 /vol1/strm/strm/... 双拼）。"""
    cleaned = _norm_path(path)
    if not cleaned:
        return ""
    for src, dst in parse_strm_path_map(strm_path_map):
        if cleaned == src:
            return dst
        if cleaned.startswith(src + "/"):
            return f"{dst}{cleaned[len(src):]}"
    head = _norm_path(path_prefix)
    root = _norm_path(strm_root_dir)
    if head and root and root != "/":
        if cleaned == root:
            return head
        if cleaned.startswith(root + "/"):
            return f"{head}{cleaned[len(root):]}"
    return _apply_prefix(cleaned, head)


def target_extra(target: ExternalMediaTarget) -> dict[str, Any]:
    raw = getattr(target, "extra_config_json", None) or getattr(target, "extra_config", None)
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(raw or "{}")
    except (TypeError, ValueError) as exc:
        logger.debug("Invalid media target config: %s", safe_reason(exc))
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _norm_slash(raw: str) -> str:
    return re.sub("/+", "/", _text(raw).replace("\\", "/"))


def valid_relative_path(path: str) -> bool:
    return bool(path and not path.startswith("/") and ":" not in path and "\\" not in path
                and not any(part in {"", ".", ".."} for part in path.split("/"))
                and not re.search(r"[\x00-\x1f]", path))


def _map_local_strm_path(raw_path: str, *, strm_root: Path, path_mappings: list[dict[str, Any]]) -> Path | None:
    raw = _norm_slash(raw_path)
    if not raw or ".." in raw.split("/") or "\x00" in raw:
        return None
    try:
        root = strm_root.resolve()
        candidate = Path(raw)
        for item in path_mappings or ():
            if not isinstance(item, dict):
                continue
            src = _norm_path(item.get("emby_prefix"))
            dst = _norm_path(item.get("local_prefix"))
            if src and dst and (raw == src or raw.startswith(src + "/")):
                candidate = Path(dst) / raw[len(src):].lstrip("/")
                break
        if not candidate.is_symlink() and is_path_within(candidate.resolve(), root, strict_child=True):
            return candidate.resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        logger.debug("STRM path unavailable: %s", safe_reason(exc))
    return None


def verify_and_extract_dl2_anchor(url: str, *, url_token: str | None) -> dict[str, Any] | None:
    """Only accept an unambiguous signature verified with the configured secret."""
    try:
        parsed = urlsplit(_text(url))
        match = _STRM_DL_RE.search(parsed.path)
        if not match:
            return None
        key = resolve_dl2_drive_key(match[1])
        path = normalize_dl2_path(unquote(match[2], errors="strict"), decode=False)
        args = parse_qs(parsed.query, keep_blank_values=True, max_num_fields=64)
        if not key or not path or any(len(args.get(k, [])) > 1 for k in ("fid", "pc", "aid", "sz", "sig")):
            return None
        query = {k: v[0] for k, v in args.items()}
        fid, pc, aid, size, ok = verify_dl2_anchor(
            drive_key=key, clean_path=path, fid=query.get("fid"), pick_code=query.get("pc"),
            account_id=query.get("aid"), file_size=query.get("sz"), sig=query.get("sig"), url_token=url_token,
        )
    except (ValueError, OverflowError, Dl2InvalidPathError) as exc:
        logger.debug("Invalid STRM anchor: %s", safe_reason(exc))
        return None
    if not ok or not fid or not aid or aid > 2**63 - 1:
        return None
    return dict(drive_key=key, clean_path=path, fid=fid, pick_code=pc, account_id=aid, file_size=size)


_INVALID_ANCHOR = StrmAnchor("", "", "", "", 0, 0, False)


def read_strm_anchor(
    strm_file: Path, *, strm_root: Path, url_token: str | None, max_bytes: int = 16384,
) -> StrmAnchor | None:
    """None means genuinely unsigned. Unreadable or partial signatures must never enable path fallback."""
    try:
        if (strm_file.suffix.lower() != ".strm" or strm_file.is_symlink()
                or not is_path_within(strm_file.resolve(), strm_root.resolve(), strict_child=True)
                or not strm_file.is_file() or max_bytes < 1):
            return _INVALID_ANCHOR
        with strm_file.open("rb") as stream:
            raw = stream.readline(max_bytes + 1)
        if len(raw) > max_bytes or not raw.strip():
            return _INVALID_ANCHOR
        url = raw.decode("utf-8-sig").strip()
        query = parse_qs(urlsplit(url).query, keep_blank_values=True, max_num_fields=64)
        if not {"fid", "pc", "aid", "sz", "sig"}.intersection(k.casefold() for k in query):
            return None
        data = verify_and_extract_dl2_anchor(url, url_token=url_token)
        return StrmAnchor(**data, verified=True) if data else _INVALID_ANCHOR
    except FileNotFoundError:
        return _INVALID_ANCHOR
    except (OSError, ValueError, RuntimeError) as exc:
        logger.debug("STRM read failed: %s", safe_reason(exc))
        return _INVALID_ANCHOR


def resolve_cloud_full_path_from_cache(
    db: Session, *, account_id: int, fid: str, clean_path: str,
) -> tuple[str, str, str] | None:
    """A moved file keeps its fid. Never infer its current parent from the signed URL."""
    rows = db.execute(
        select(Cache.full_path, DriveAccount.name, DriveAccount.drive_type, Cache.fid)
        .join(DriveAccount, DriveAccount.id == Cache.account_id)
        .where(DriveAccount.enabled.is_(True), Cache.account_id == account_id, Cache.fid == fid,
               Cache.is_dir.is_(False)).limit(2)
    ).all()
    if len(rows) != 1 or rows[0].fid != fid or not rows[0].full_path:
        return None
    return rows[0].full_path, rows[0].name, rows[0].drive_type


def account_offsets(account: DriveAccount) -> tuple[str, list[str], list[str]]:
    from app.services.dl302_settings import (
        extract_dl302_cache_base_paths, extract_dl302_strm_output_subdir, extract_dl302_strm_scan_base_paths,
    )

    return (extract_dl302_strm_output_subdir(account), extract_dl302_strm_scan_base_paths(account),
            extract_dl302_cache_base_paths(account))


def _account_dir(account: DriveAccount) -> str:
    from app.services.dl302_strm import _sanitize_path_segment, truncate_component_utf8

    return truncate_component_utf8(_sanitize_path_segment(account.name or f"account-{account.id}"))


def cloud_to_strm_candidates(account: DriveAccount, full_path: str, cfg: dict) -> list[str]:
    """Use the writer's exact naming rules, including its UTF-8 byte budget."""
    from app.services import dl302_strm as writer

    subdir, roots, cache_roots = account_offsets(account)
    dirs = []
    if cfg.get("strm_mode") != "auto" and cfg.get("strm_layout") != "flat":
        dirs.append(_account_dir(account))
    from app.services.dl302_settings import extract_strm_preserve_scan_root
    from app.services.dl302_strm_parts.streaming_writer import scope_scan_output
    candidates = []
    for root in dict.fromkeys([*roots, *cache_roots, "/"]):
        rel = writer._to_relative_media_path(full_path, root)
        output = writer._normalize_strm_output_relative_path(rel) if rel else None
        if output:
            tail = scope_scan_output(subdir, root, writer._media_path_to_strm_relative_path(output),
                                     extract_strm_preserve_scan_root(account)).strip("/").split("/")
            for prefix in (dirs, []):
                key = "/".join(writer._safe_strm_path_parts(prefix + tail))
                if key not in candidates:
                    candidates.append(key)
    return candidates


def _origin_candidates(account: DriveAccount, rel: str, account_dirs: set[str]) -> set[str]:
    """Expand only configured offsets. Restrict each equality lookup to the owning account."""
    first, _, tail = rel.partition("/")
    if first in account_dirs and tail:
        if first != _account_dir(account):
            return set()
        rel = tail
    subdir, roots, cache_roots = account_offsets(account)
    if subdir:
        if not rel.startswith(subdir + "/"):
            return set()
        rel = rel[len(subdir) + 1:]
    stem = rel[:-5]
    if not stem or stem.endswith("/"):
        return set()
    from app.services.dl302_settings import extract_strm_preserve_scan_root
    from app.services.dl302_strm import _sanitize_path_segment, truncate_component_utf8
    preserve = extract_strm_preserve_scan_root(account)
    stems = set()
    for base in roots or cache_roots or ["/"]:
        base = _norm_path(base).strip("/")
        tail = stem
        if preserve and base:
            leaf = truncate_component_utf8(_sanitize_path_segment(PurePosixPath(base).name))
            if not stem.startswith(leaf + "/"):
                continue
            tail = stem[len(leaf) + 1:]
        stems.add(f"{base}/{tail}" if base else tail)
    return {f"/{path}{ext}" for path in stems for ext in VIDEO_EXTS}


def _resolve_exact(db: Session, rel: str, cfg: dict) -> tuple[CloudTarget | None, str]:
    if str(cfg.get("strm_layout") or "").strip().lower() == "flat":
        return None, "flat_without_anchor"
    if not valid_relative_path(rel) or not rel.lower().endswith(".strm"):
        return None, "unmapped"
    accounts = list(db.scalars(select(DriveAccount).where(DriveAccount.enabled.is_(True))))
    names = {_account_dir(a) for a in accounts} if cfg.get("strm_mode") != "auto" else set()
    found = None
    for account in accounts:
        candidates = sorted(_origin_candidates(account, rel, names))
        for start in range(0, len(candidates), 400):
            batch = candidates[start:start + 400]
            rows = db.execute(
                select(Cache.full_path, Cache.fid).where(
                    Cache.account_id == account.id, Cache.is_dir.is_(False), Cache.full_path.in_(batch)
                ).limit(2)
            ).all()
            if not rows:
                continue
            if (found is not None or len(rows) != 1 or rows[0].full_path not in batch
                    or sum(a.drive_type == account.drive_type for a in accounts) != 1):
                return None, "ambiguous_skip"
            found = CloudTarget(account.id, account.name, account.drive_type, rows[0].full_path,
                                rows[0].fid, "unique_exact_path")
    if found is None:
        return None, "transient_error"
    return found, found.basis


def resolve_cloud_target(
    db: Session, *, strm_rel_path: str, anchor: StrmAnchor | None, strm_cfg: dict,
) -> tuple[CloudTarget | None, str]:
    try:
        if anchor is None:
            result, reason = _resolve_exact(db, strm_rel_path, strm_cfg)
            return result, safe_reason(reason)
        if not anchor.verified or not anchor.fid or not anchor.account_id:
            return None, safe_reason("anchor_invalid")
        drive = db.scalar(select(DriveAccount.drive_type).where(
            DriveAccount.id == anchor.account_id, DriveAccount.enabled.is_(True),
        ))
        if not drive or resolve_dl2_drive_key(drive) != anchor.drive_key:
            return None, safe_reason("anchor_account_mismatch")
        live = resolve_cloud_full_path_from_cache(
            db, account_id=anchor.account_id, fid=anchor.fid, clean_path=anchor.clean_path,
        )
        if not live:
            return None, safe_reason(CoordState.TRANSIENT_ERROR)
        path, name, dtype = live
        if resolve_dl2_drive_key(dtype) != anchor.drive_key or not valid_relative_path(path.removeprefix("/")):
            return None, safe_reason("anchor_account_mismatch")
        return CloudTarget(anchor.account_id, name, dtype, path, anchor.fid, "anchor"), safe_reason("anchor")
    except SQLAlchemyError as exc:
        logger.warning("Cloud lookup failed: %s", safe_reason(type(exc).__name__))
        return None, safe_reason(CoordState.TRANSIENT_ERROR)


def map_strm_to_media_paths(
    strm_rel_path: str, *, targets: list[ExternalMediaTarget], strm_root: str,
) -> list[MediaPath]:
    absolute = f"{_norm_path(strm_root)}/{strm_rel_path.lstrip('/')}"
    return [
        MediaPath(target.id, target.kind, apply_strm_path_mapping(
            absolute, strm_root_dir=strm_root, path_prefix=target.path_prefix,
            strm_path_map=target_extra(target).get("strm_path_map"),
        ))
        for target in targets
    ]


def media_to_strm_paths(path: str, *, target: ExternalMediaTarget, strm_root: str) -> set[str]:
    root = _norm_path(strm_root)
    pairs = parse_strm_path_map(target_extra(target).get("strm_path_map"))
    pairs.append((root, _norm_path(target.path_prefix) or root))
    result = set()
    for src, dst in pairs:
        if not path.startswith(dst + "/"):
            continue
        local = src + path[len(dst):]
        if local.startswith(root + "/"):
            rel = local[len(root) + 1:]
            if valid_relative_path(rel) and map_strm_to_media_paths(
                rel, targets=[target], strm_root=root,
            )[0].path == path:
                result.add(rel)
    return result


def folder_locations(folders: list[dict] | None) -> list[str]:
    return list(dict.fromkeys(
        _norm_path(loc) or "/" for f in folders or [] for loc in f.get("paths") or f.get("Locations") or []
        if isinstance(loc, str) and loc.strip()
    ))


def path_matches_location(mapped_path: str, location: str) -> bool:
    path, root = _norm_path(mapped_path).casefold(), _norm_path(location).casefold()
    if location == "/":
        return path.startswith("/")
    return bool(root and path and (path == root or path.startswith(root + "/")))


def recommend_virtual_folder_mapping(
    *, strm_root: str, sample_rel_dirs: list[str], locations: list[str],
) -> MappingRecommendation:
    root = _norm_path(strm_root)
    samples = list(dict.fromkeys(_norm_path(s).strip("/") for s in sample_rel_dirs if s and valid_relative_path(s) and s != "."))[:50]
    locs = [_norm_path(loc) for loc in locations[:50] if _norm_path(loc)]
    candidates: dict[str, int] = {}
    for loc in locs:
        parts = loc.strip("/").split("/")
        for sample in samples:
            # Libraries can stop at a parent of a season or work directory.
            segments = sample.split("/")
            for count in range(min(len(parts), len(segments)), 0, -1):
                if parts[-count:] == segments[:count]:
                    prefix = loc[:-(len("/".join(parts[-count:])) + 1)]
                    if prefix:
                        candidates[prefix] = max(count, candidates.get(prefix, 0))
                    break

    def score(prefix: str) -> tuple[int, int]:
        hits = sum(any(path_matches_location(f"{prefix}/{s}", loc) for loc in locs) for s in samples)
        return hits, candidates[prefix]

    ranked = sorted(candidates, key=score, reverse=True)
    best = ranked[0] if ranked else None
    ratio = score(best)[0] / len(samples) if best and samples else 0.0
    rows = [
        {"rel_dir": s, "hit": any(path_matches_location(f"{best}/{s}", loc) for loc in locs)}
        for s in samples if best
    ]
    if len(samples) < 3 or not best or ratio < .8:
        return MappingRecommendation(None, [], ratio, rows, safe_reason("目录样本不足或命中率低于 80%，请核对挂载目录"))
    if len(ranked) > 1 and score(best) == score(ranked[1]):
        return MappingRecommendation(None, [], ratio, rows, safe_reason("多个挂载目录命中率相同，请手动核对"))
    return MappingRecommendation(best, [{"from_prefix": root, "to_prefix": best}], ratio, rows,
                                 safe_reason(f"抽样 {len(samples)} 个目录，命中率 {ratio:.0%}"))


def selected_virtual_folders(folders, library_id_or_path):
    raw = str(library_id_or_path or "").strip()
    if not raw or folders is None:
        return folders
    keys = {key.strip() for key in raw.replace(";", ",").split(",") if key.strip()}
    return [f for f in folders or [] if
            str(f.get("id") or f.get("ItemId") or f.get("Id") or "") in keys
            or any(_norm_path(k) == loc for k in keys for loc in folder_locations([f]))]


def precheck_media_refresh(
    target: ExternalMediaTarget, mapped_paths: list[str], *, virtual_folders: list[dict] | None,
) -> RefreshPrecheck:
    library = str(getattr(target, "library_id_or_path", "") or "").strip()
    virtual_folders = selected_virtual_folders(virtual_folders, library)
    if virtual_folders is None:
        return RefreshPrecheck("unverified", 0, safe_reason("无法读取媒体库目录，已跳过路径验证"))
    locations = folder_locations(virtual_folders)
    hits = sum(any(path_matches_location(p, loc) for loc in locations) for p in mapped_paths)
    if not mapped_paths:
        return RefreshPrecheck("unverified", 0, "缺少待验证的映射目录")
    if hits == len(mapped_paths):
        return RefreshPrecheck("verified", hits, "")
    extra = target_extra(target)
    guard = extra.get("coordinate_guard")
    warn = not library and isinstance(guard, str) and guard == "warn"
    prefix = _norm_path(getattr(target, "path_prefix", None))
    lead = "" if prefix or extra.get("strm_path_map") else "未配置 Emby 路径前缀或 STRM 路径映射，"
    reason = safe_reason(f"{lead}部分或全部映射路径未命中 Emby 媒体库目录，请核对挂载路径（{', '.join(locations[:4])}）")
    return RefreshPrecheck("warn" if warn else "blocked_unmapped", hits, reason)
