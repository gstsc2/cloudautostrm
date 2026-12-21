"""分享识别只读。作品证据仅对本次预览中的选定文件有效。"""
from __future__ import annotations

from dataclasses import dataclass, fields, replace
import json
import logging
import os
import re
import time
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.models.media_lineage import MediaHashFingerprint
from app.services.media_lineage import fingerprints
from app.services.media_parser.info_path import is_structural_or_library_dir
from app.services.media_parser.types import VIDEO_EXTS
from app.services import pro_engine_bridge
from app.services.monitor_organize import ai_provider, identify
from app.services.share_preview_tree import file_digests
from app.services.share_preview_outcome import is_preview_usable_for_binding

logger = logging.getLogger(__name__)
_GENERIC = ("国语", "粤语", "双语", "合集", "全集", "4k", "8k", "高清", "正片", "夸克网盘", "光鸭云盘")
_YEAR = re.compile(r"(?<![^\s._/(\[【（-])((?:19|20)\d{2})(?![^\s._/)\]】）-])")


def package_years(texts):
    return {int(year) for text in texts if text for year in _YEAR.findall(text)}


def _foreign_episode_title(names, aliases, detail):
    from app.services.drama_content_guard import masked_episode_matches
    from app.services.title_match import share_identity_conflicts

    titled = [name for name in names if re.search(r"^.{2,160}S[0-9]{1,2}E[0-9]", name, re.I)]
    # 本地任务可能把季号写入剧名，文件则用 Sxx 表示。季号由门③独立核实。
    base_names = [re.sub(r"(?i)\s*(?:第[一二三四五六七八九十百两\d]+季|Season\s*\d+|S\d+)$", "", alias)
                  for alias in aliases if alias]
    return bool(titled) and all(share_identity_conflicts(name, [*aliases, *base_names], detail)
                                and not masked_episode_matches(name, base_names) for name in titled)


def _package_year_conflict(texts, target_year, media, season, detail):
    from app.services.drama_content_guard import work_year

    target_year = target_year or work_year(detail)
    if not target_year:
        return False
    valid = {int(target_year)}
    if media == "tv" and detail:
        from app.services.monitor_organize.identify import _season_years
        valid.update(year for sn, year in _season_years(detail) if sn == season)
    return any(all(abs(year - ref) > 1 for ref in valid) for year in package_years(texts))


@dataclass(slots=True, frozen=True)
class ShareIdentifyResult:
    title: str
    tmdb_id: int | None
    media_type: str | None
    year: int | None
    stage: str
    confidence: float
    needs_confirm: bool
    reason: str = ""
    season: int | None = None
    episode: int | None = None
    target_fid: str = ""
    target_relpath: str = ""
    evidence_source: str = ""
    tmdb_score: float = 0.0
    verified_detail: bool = False
    season_years: tuple[tuple[int, int], ...] = ()
    year_matched: bool = False

    @property
    def can_auto_bind(self) -> bool:
        if (self.needs_confirm is not False or type(self.tmdb_id) is not int or self.tmdb_id <= 0
                or self.media_type not in ("tv", "movie") or not self.title.strip()):
            return False
        if self.stage in ("fingerprint", "nfo"):
            return True
        if self.verified_detail is not True:
            return False
        if self.stage == "ai":
            return self.confidence >= .82 and self.tmdb_score >= (.72 if self.year_matched else .78)
        return self.stage in {"tmdb", "learned_alias", "explicit", "rule"} and self.confidence >= .85


@dataclass(slots=True, frozen=True)
class ShareWorkEvidence(ShareIdentifyResult):
    """与分享、文件和季集绑定的作品证明。"""

    shareurl: str = ""

    def matches(self, preview, target_file, tmdb_id, media_type, season, episode, target_year=None):
        if not self.can_auto_bind or not target_file or self.shareurl != str(_get(preview, "shareurl") or ""):
            return False
        if self.tmdb_id != _positive_int(tmdb_id) or self.media_type != media_type:
            return False
        if self.target_fid != _fid(target_file) or self.target_relpath != _path(target_file, preview):
            return False
        if not self.target_fid and _has_fids(preview):
            return False
        if not self.target_relpath or not year_matches(self, target_year, season):
            return False
        return media_type == "movie" or (
            self.season is not None and self.episode is not None and self.season == season and self.episode == episode
        )


def year_matches(result, target_year, season):
    year = _positive_int(target_year)
    if not year or not result.year or result.year == year:
        return True
    if result.media_type == "movie":
        return abs(year - result.year) <= 1
    return (season, year) in result.season_years


def _get(obj: Any, key: str):
    return obj.get(key) if isinstance(obj, dict) else getattr(obj, key, None)


def _positive_int(value: Any) -> int | None:
    raw = str(value or "").strip()
    return (int(raw) or None) if re.fullmatch(r"[0-9]{1,64}", raw) else None


def _latest(item):
    row = _get(item, "latest_primary_video") or _get(item, "latest_video")
    files = _get(item, "primary_files")
    if not row:
        return next(iter(files or ()), None)
    if files and not (_get(row, "relpath") or _get(row, "relative_path")):
        return resolve_target(item, row) or row
    return row


def _folder_names(values):
    if isinstance(values, str):
        values = [values]
    return [str(n).strip() for n in values or () if n and str(n).strip()]


def _fid(row):
    return str(_get(row, "fid") or _get(row, "file_id") or "").strip()


def _name(row):
    return str(_get(row, "name") or _get(row, "file_name") or "").strip()


def _path(row, preview):
    path = str(_get(row, "relpath") or _get(row, "relative_path") or "").replace("\\", "/").strip("/")
    if path:
        return path
    dirs = _get(preview, "sample_directories") or {}
    if not isinstance(dirs, dict):
        dirs = {}
    folders = _get(row, "directories") or _get(row, "parent_dir") or dirs.get(_name(row), ())
    return "/".join([*_folder_names(folders), _name(row)]).replace("\\", "/").strip("/")


def preview_files(preview):
    files = _get(preview, "primary_files")
    if files:
        return files
    rows = {}
    for key in ("latest_primary_video", "latest_video"):
        row = _get(preview, key)
        if _name(row):
            rows.setdefault((_name(row), _fid(row), _path(row, preview)), row)
    known = {_name(row) for row in rows.values()}
    names = list(_get(preview, "sample_names") or ())
    from app.services.drama_variety import period_of
    names.extend(n for n in _get(preview, "sample_directories") or {} if period_of(n))
    return [*rows.values(), *({"name": name} for name in dict.fromkeys(names) if name and name not in known)]


def _has_fids(preview):
    return any(_fid(row) for row in preview_files(preview)) or any(
        _fid(_get(preview, key)) for key in ("latest_video", "latest_primary_video", "latest_uploaded_video")
    )


def resolve_target(preview, target_file):
    """在真实清单中定位，禁止凭外部传入的文件名替换已知的文件编号或摘要。"""
    fid, name = _fid(target_file), _name(target_file)
    explicit_path = _get(target_file, "relpath") or _get(target_file, "relative_path")
    rows = [row for row in preview_files(preview)
            if (not name or name == _name(row)) and (not fid or fid == _fid(row))
            and (not explicit_path or _path(target_file, preview) == _path(row, preview))]
    if not (name or fid or explicit_path) or len(rows) != 1:
        return None
    row = rows[0]
    if any(_get(target_file, k) is not None and _get(row, k) is not None and _get(target_file, k) != _get(row, k)
           for k in ("season", "episode")):
        return None
    if not _name(row) or _path(row, preview).split("/")[-1] != _name(row):
        return None
    return row


def explicit_work_conflict(preview, row, tmdb_id, media_type):
    path = _path(row, preview)
    tag = identify.extract_embedded_meta_tag(file_name=_name(row), parent_dir=path.rpartition("/")[0])
    return bool(tag and ((tag.tmdb_id and _positive_int(tag.tmdb_id) != _positive_int(tmdb_id))
                         or (tag.media_type and tag.media_type != media_type)))


def _subject(stem):
    stem = re.sub(r"^(?:\s*(?:\[[^\]]+\]|【[^】]+】)[ ._-]*)+", "", stem)
    stem = re.split(
        r"(?i)S\d{1,3}[ ._-]*EP?\d|(?:^|[ ._-])(?:EP?\d+|Season[ ._-]*\d+|S\d+\b)"
        r"|第\s*[零〇一二三四五六七八九十百两\d]+\s*[季集期话話]"
        r"|(?:^|[ ._\[\(-])(?:2160p|1080[pi]|720p|[48]k|web[- .]?dl|bluray|hdr|x26[45]|tmdb(?:id)?[= -])",
        stem, maxsplit=1,
    )[0]
    stem = re.sub(r"[\[【(（][^\]】)）]*[\]】)）]", " ", stem)
    stem = re.sub(r"(?:19|20)\d{2}[\W_]*$", "", stem)
    # 无 SxxExx 的数字集号（片名 - 01）也不能当作不同电影。
    if re.search(r"[ ._-]\d{2,3}[\W_]*$", stem):
        from app.services.title_match import parse_title
        subjects = parse_title(stem).subjects
        if subjects:
            stem = subjects[0]
    key = re.sub(r"[\W_]+", "", stem).casefold()
    return "" if key.isdigit() or key in _GENERIC else key


def _package_fingerprints(db, preview, rows):
    """按批检查有效指纹，缺少标题仍能证明包内存在不同作品。"""
    drive = str(_get(preview, "drive_type") or "").lower()
    keys = {}
    for row in rows:
        size = _positive_int(_get(row, "size")) or 0
        for algo, value in file_digests(row):
            if key := fingerprints.hash_key(drive, value, size, algo=algo):
                keys[key.digest] = key
    hashes = list(keys)
    model = MediaHashFingerprint
    for start in range(0, len(hashes), 500):
        query = select(model.fingerprint_hash, model.hash_algo, model.hash_value, model.file_size,
                       model.tmdb_id, model.media_type).where(
            model.fingerprint_hash.in_(hashes[start:start + 500]), model.status == "active", model.conflict_count == 0,
        )
        try:
            with db.no_autoflush:
                hits = db.execute(query).all()
        except SQLAlchemyError as exc:
            logger.debug("分享包指纹查询失败 (%s)", type(exc).__name__)
            return
        for hit in hits:
            key = keys[hit.fingerprint_hash]
            if (hit.hash_algo, hit.hash_value, hit.file_size) == (key.algo, key.value, key.size):
                yield hit


def mixed_files(preview, db=None):
    """同一目录显式出现多部作品或不同作品编号时，不能借用正片的识别结果。"""
    if _get(preview, "mixed_files") is True:
        return True
    # 多个非季目录时扫描器只会进入一个分支，不能把它视为整包。
    if "unvisited_branches" in (_get(preview, "incomplete_reasons") or ()):
        roots = _folder_names(_get(preview, "root_dir_names"))
        if len({_subject(n) for n in roots if not is_structural_or_library_dir(n, extra_skip=_GENERIC)} - {""}) > 1:
            return True
    subjects, ids, works = set(), set(), set()
    rows = preview_files(preview)
    for row in rows:
        name = _name(row)
        path = _path(row, preview)
        ids.update(int(tid) for tid in re.findall(r"(?i)tmdb(?:id)?[=\- ]+(\d{1,18})", path))
        if tid := _positive_int(_get(row, "tmdb_id")):
            ids.add(tid)
        for folder in path.split("/")[:-1]:
            if not is_structural_or_library_dir(folder, extra_skip=_GENERIC):
                work = _subject(folder)
                if work:
                    works.add(work)
                    break
        stem, ext = os.path.splitext(name)
        if ext.lower() in VIDEO_EXTS and (title := _subject(stem)):
            subjects.add(title)
        if len(subjects) > 1 or len(works) > 1 or len(ids) > 1:
            return True
    if db is not None and len(rows) > 1:
        media = set()
        for hit in _package_fingerprints(db, preview, rows):
            if tid := _positive_int(hit.tmdb_id):
                ids.add(tid)
                media.add(hit.media_type)
                if len(ids) > 1 or len(media) > 1:
                    return True
    return False


def _read_root_dirs(db, preview, deadline, share_pwd):
    """批量预览只保留前八个目录名。重新读取同一账号、同一层的完整目录以确认唯一性和编号。"""
    from app.core.deadline import run_with_deadline
    from app.extensions.adapters.preview_budget import DirectoryBudget
    from app.extensions.runtime.account_manager import DatabaseAccountManager
    from app.services.share_preview_tree import _bool_is_dir, _listing, _pick_fid, _pick_name, incomplete_response

    engine = db.get_bind().engine
    url, account, drive = preview.shareurl, preview.suggested_account_name, preview.drive_type
    expires = min(deadline, time.monotonic() + 5)

    def read():
        with Session(bind=engine, autoflush=False) as reader:
            manager = DatabaseAccountManager(reader, no_login=True)
            adapter = manager.get_adapter_for_task({"shareurl": url, "account_name": account}, allow_inactive=True)
            if adapter is None:
                return []
            pwd_id, code, start, _ = adapter.extract_url(url)
            if not pwd_id:
                return []
            budget = DirectoryBudget(lambda: time.monotonic() >= expires)
            response = budget.token(adapter, pwd_id, share_pwd or code or "", drive)
            if incomplete_response(response) or response.get("success") is False:
                return []
            token = (response.get("data") or {}).get("stoken")
            if not token:
                return []
            rows = _listing(budget, adapter, pwd_id, token, start or "")
            if budget.truncated:
                return []
            return [(_pick_name(row), _pick_fid(row)) for row in rows if _bool_is_dir(row)]

    entries, _ = run_with_deadline(read, deadline_mono=expires)
    return entries or []


def unique_collection_child(db, preview, names, deadline, share_pwd=None):
    from app.services.drama_content_guard import matches_work_name

    roots = _get(preview, "root_dir_names") or ()
    entries = _get(preview, "root_dirs") or _get(preview, "subdirs") or ()
    if not entries and roots and not isinstance(roots[0], str):
        entries, roots = roots, ()
    if max(len(roots), len(entries)) < 2 or time.monotonic() >= deadline:
        return None
    matches = sum(matches_work_name([name], names) for name in roots)
    if matches > 1 or (not matches and 0 < len(roots) < 8 and not entries):
        return None
    dirs = [(_name(row), _fid(row)) for row in entries if _get(row, "is_dir") is not False]
    if not dirs:
        dirs = _read_root_dirs(db, preview, deadline, share_pwd)
    if len(dirs) < 2 or any(not name for name, _ in dirs) or not set(roots).issubset(name for name, _ in dirs):
        return None
    hits = [(name, fid.strip()) for name, fid in dirs if matches_work_name([name], names)]
    if len(hits) != 1:
        return None
    name, fid = hits[0]
    if (fid.lower() in {"0", "root", "none", "null", "true", "false"} or not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", fid)
            or sum(f.strip() == fid for _, f in dirs) != 1):
        return None
    return name, fid


def scoped_preview_matches(preview, url, fid, db):
    if not is_preview_usable_for_binding(preview) or preview.shareurl != url or mixed_files(preview, db):
        return False
    parents = (_get(preview, "pdir_fid"), _get(preview, "resolved_pdir_fid"))
    if not str(fid or "").strip() or not any(str(parent or "").strip() for parent in parents):
        return False
    # 单链扫描可能继续进入下一层，在根层直接看到文件时，返回目录必须就是所选目录。
    for parent in parents:
        if parent is None or parent == fid:
            continue
        if str(parent).strip().lower() in {"", "0", "root", "/"}:
            return False
        rows = preview_files(preview)
        if not rows or not all("/" in _path(row, preview) for row in rows):
            return False
    return True


def _post_hint(raw_text):
    text = str(raw_text or "").strip()
    if (not 2 <= len(text) <= 80 or not re.fullmatch(r"[\w .·、()（）《》-]+", text)
            or re.search(r"(?i)https?|www\.|提取码|密码|分享|网盘|tmdb|passcode|pwd", text)
            or is_structural_or_library_dir(text, extra_skip=_GENERIC)):
        return ""
    return text.strip("《》 ")


def _pick_share_identify_inputs(preview_item, raw_text="", target_file=None):
    latest = target_file if target_file is not None else _latest(preview_item)
    file_name = _name(latest)
    if not file_name and target_file is None:
        samples = (str(n).strip() for n in _get(preview_item, "sample_names") or ())
        file_name = next((n for n in samples if os.path.splitext(n)[1].lower() in VIDEO_EXTS), "")
    share_title = str(_get(preview_item, "share_title") or "").strip() if target_file is None else ""
    paths = _path(latest or {"name": file_name}, preview_item).split("/")[:-1]
    roots = _folder_names(_get(preview_item, "root_dir_names")) if target_file is None else []
    folders = [*reversed(paths), *(roots if len(roots) == 1 or not file_name else []), share_title]
    usable = (n for n in folders if n and not is_structural_or_library_dir(n, extra_skip=_GENERIC))

    def score(name):
        return (name in paths, bool(re.search(r"tmdb(?:id)?[=\- ]\d+", name, re.I)),
                bool(re.search(r"(?:19|20)\d{2}", name)), name in roots)

    parent = max(usable, key=score, default="")
    if not file_name and parent:
        file_name = f"{parent}.mp4"
    fallback = share_title if share_title != parent else ""
    # 帖子只能为没有作品名的裸集号提供线索，不能替代包内作品名或充当年份证据。
    if (raw_text and target_file is None and file_name and not parent and not fallback and len(roots) <= 1
            and not any(_subject(os.path.splitext(_name(row))[0]) for row in preview_files(preview_item)
                        if os.path.splitext(_name(row))[1].lower() in VIDEO_EXTS)):
        fallback = _post_hint(raw_text)
    return file_name, parent, fallback, file_digests(latest)


def _package_context(preview, target, name):
    parent = _path(target or {"name": name}, preview).rpartition("/")[0]
    siblings, paths, files = [], [parent] if parent else [], [name]
    for row in preview_files(preview):
        other = _name(row)
        if os.path.splitext(other)[1].lower() not in VIDEO_EXTS:
            continue
        folder = _path(row, preview).rpartition("/")[0]
        if folder == parent and other != name and other not in siblings and len(siblings) < 5:
            siblings.append(other)
        if folder and len(paths) < 8 and folder not in paths:
            paths.append(folder)
        if other not in files and len(files) < 8:
            files.append(other)
    if not paths:
        paths = _folder_names(_get(preview, "root_dir_names"))[:8]
    return parent, siblings, paths, files


def _title_path(path, name):
    # 谐音提取从末级向上拼接，遇语言标签或重复季号会停止。原路径另传 path_hint。
    from app.extensions.runtime.drama_orchestrator.season_subdir import explicit_season, season_dir_number

    while "/" in path:
        prefix, _, tail = path.rpartition("/")
        number = season_dir_number(tail)
        if tail not in ("国语", "粤语", "双语") and (number is None or number != explicit_season(name)):
            break
        path = prefix
    return path


def identify_share_package_with_ai(db, *, share_title, folder_paths, filenames, preliminary, media_type_hint):
    """只发一次包摘要。模型给出检索线索，作品编号及分数由只读 TMDB 核验产生。"""
    identify.check_identify_budget(db)
    config = ai_provider.load_ai_config(db)
    if not config.available or not filenames:
        return None

    def compact(value):
        return re.split(r"(?i)https?://|提取码|密码|passcode|pwd=", str(value or ""), maxsplit=1)[0].strip()[:160]

    summary = dict(share_title=compact(share_title), folder_paths=[compact(p) for p in folder_paths[:8]],
                   filenames=[compact(n) for n in filenames[:8]])
    candidates = list(_get(preliminary, "candidates") or [])[:config.max_candidates]
    identify.check_identify_budget(db)
    answer = ai_provider.identify_with_ai(
        file_name=summary["filenames"][0], parent_dir=json.dumps(summary, ensure_ascii=False, separators=(",", ":")),
        candidates=candidates, config=config,
    )
    if not answer or isinstance(answer.get("confidence"), bool) or not .82 <= float(answer.get("confidence") or 0) <= 1:
        return None
    identify.check_identify_budget(db)
    result = identify.IdentifyResult(media_type=media_type_hint if media_type_hint in ("tv", "movie") else None,
                                     season=_get(preliminary, "season"), episode=_get(preliminary, "episode"))
    pro_engine_bridge.call("identify", "apply_ai_result_with_tmdb", None, db, result, ai_result=answer,
                           config=config, input_candidates=candidates, read_only=True)
    if (not result.verified_detail or result.stage != "ai" or result.ai_verified_tmdb_score < .72
            or (media_type_hint in ("tv", "movie") and result.media_type != media_type_hint)):
        return None
    if parsed := _get(preliminary, "parse"):
        identify._check_external_detail(db, result, parsed, write_cache=False)
        identify._preserve_explicit_season(result, parsed, use_tmdb=True)
    return result


def _fingerprint_hit(db, item, target, digests):
    size = _positive_int(_get(target, "size")) or 0
    drive = str(_get(item, "drive_type") or "").lower()
    for algo, digest in digests:
        key = fingerprints.hash_key(drive, digest, size, algo=algo)
        if not key:
            continue
        try:
            with db.no_autoflush:
                row = fingerprints.lookup_fingerprint(db, key)
        except SQLAlchemyError as exc:
            logger.debug("分享文件指纹查询失败 (%s)", type(exc).__name__)
            continue
        tid = _positive_int(_get(row, "tmdb_id"))
        title = str(_get(row, "title") or "").strip()
        if tid and title and _get(row, "media_type") in ("movie", "tv"):
            return ShareIdentifyResult(
                title, tid, _get(row, "media_type"), _positive_int(_get(row, "year")),
                "fingerprint", .97, False, "命中本地文件指纹", _get(row, "season"), _get(row, "episode"),
                _fid(target), _path(target, item), "fingerprint",
            )
    return None


def identify_share_preview(
    db: Session, *, preview_item: Any, raw_text: str = "", media_type_hint: str = "auto",
    allow_ai: bool = False, persist_learned: bool = False, write_cache: bool = False,
    target_file: dict | Any | None = None, target_year: int | None = None, deadline_mono: float | None = None,
) -> ShareIdentifyResult | None:
    try:
        if deadline_mono is not None and time.monotonic() >= deadline_mono:
            return None
        if mixed_files(preview_item, db):
            return None
        if target_file is not None:
            target_file = resolve_target(preview_item, target_file)
            if not target_file:
                return None
        target = target_file or _latest(preview_item)
        name, parent, fallback, digests = _pick_share_identify_inputs(preview_item, raw_text, target_file)
        hit = _fingerprint_hit(db, preview_item, target, digests)
        if hit or not name:
            return hit
        path, siblings, paths, files = _package_context(preview_item, target, name)
        title_path = _title_path(path, name) or parent

        def lookup(reader):
            if deadline_mono is not None and time.monotonic() >= deadline_mono:
                return None
            first = identify.identify_file(
                reader, file_name=name, path_hint=path, parent_dir=title_path,
                directory_title="" if "/" in title_path else parent, fallback_title=fallback,
                sibling_names=siblings, media_type_hint=media_type_hint, use_tmdb=True, ai_enabled=False,
                persist_learned=False, write_cache=False,
            )
            if (not allow_ai or _get(first, "is_extra") or _get(first, "episode_range")
                    or _get(first, "stage") in ("ai", "nfo", "explicit", "fingerprint")
                    or _get(first, "learned_alias_hit") or _get(first, "evidence_source") in ("explicit", "rule", "nfo")
                    or (_positive_int(_get(first, "tmdb_id")) and _get(first, "verified_detail")
                        and not _get(first, "needs_confirm") and float(_get(first, "confidence") or 0) >= .85)
                    or (deadline_mono is not None and time.monotonic() >= deadline_mono)):
                return first
            return identify_share_package_with_ai(
                reader, share_title=_get(preview_item, "share_title"), folder_paths=paths, filenames=files,
                preliminary=first, media_type_hint=media_type_hint,
            )

        if deadline_mono is None or db.info.get("identify_deadline_mono") == deadline_mono:
            result = lookup(db)
        else:
            from app.core.deadline import run_with_deadline
            bind = db.get_bind().engine

            def isolated_lookup():
                info = {"short_worker_reads": True, "identify_deadline_mono": deadline_mono}
                with Session(bind=bind, autoflush=False, info=info) as reader:
                    return lookup(reader)

            result, _ = run_with_deadline(isolated_lookup, deadline_mono=deadline_mono)
        if result is None or (deadline_mono is not None and time.monotonic() >= deadline_mono):
            return None
        title = str(result.title or "").strip()
        tid = _positive_int(result.tmdb_id)
        if not title or not tid or result.needs_confirm is not False:
            return None
        stage = "learned_alias" if getattr(result, "learned_alias_hit", False) else result.stage
        years = package_years([name, path, parent, _get(preview_item, "share_title"),
                               *_folder_names(_get(preview_item, "root_dir_names"))])
        # 任务年份只能限定包内证据，不能用 TMDB 自身的年份补齐缺失证据。
        if expected_year := _positive_int(target_year):
            years.intersection_update({expected_year})
        season_years = _get(result, "season_years") or ()
        year = _positive_int(result.year)
        matched = year in years or any(sn == _get(result, "season") and y in years for sn, y in season_years)
        score = _get(result, "ai_verified_tmdb_score" if stage == "ai" else "tmdb_score")
        return ShareIdentifyResult(
            title, tid, result.media_type, year, stage, float(result.confidence or 0),
            False, str(getattr(result, "reason", "") or ""), _get(result, "season"), _get(result, "episode"),
            _fid(target), _path(target or {"name": name}, preview_item), _get(result, "evidence_source") or stage,
            float(score or 0),
            _get(result, "verified_detail") is True, season_years, matched,
        )
    except Exception as exc:
        logger.debug("分享识别失败 (%s)", type(exc).__name__)
        return None


def verify_share_work_via_pyramid(
    db: Session, *, preview: Any, target_tmdb_id: int | str | None, tmdb_names: list[str],
    media_type: str = "tv", allow_ai: bool = False, target_file: dict | Any | None = None,
    target_year: int | None = None, target_season: int | None = None, target_episode: int | None = None,
    deadline_mono: float | None = None, mapper=None,
) -> tuple[ShareWorkEvidence | None, str]:
    if deadline_mono is not None and time.monotonic() >= deadline_mono:
        return None, "transient_error"
    tid = _positive_int(target_tmdb_id)
    if not tid or media_type not in ("tv", "movie") or not is_preview_usable_for_binding(preview):
        return None, "unconfirmed"
    files = preview_files(preview)
    if target_file is None and len(files) == 1:
        target_file = files[0]
    selected = resolve_target(preview, target_file)
    if not selected or mixed_files(preview) or (not _fid(selected) and _has_fids(preview)):
        return None, "unconfirmed"
    if explicit_work_conflict(preview, selected, tid, media_type):
        return None, "confirmed_conflict"
    if media_type == "tv":
        from app.services.drama_content_guard import preview_episode_files
        pairs = {(sn, ep) for sn, ep, row in preview_episode_files(preview, mapper)
                 if row == selected and sn is not None and ep is not None}
        if len(pairs) != 1:
            return None, "unconfirmed"
        sn, ep = pairs.pop()
        if target_season not in (None, sn) or target_episode not in (None, ep):
            return None, "unconfirmed"
        target_season, target_episode = sn, ep
    if deadline_mono is not None and time.monotonic() >= deadline_mono:
        return None, "transient_error"
    found = identify_share_preview(db, preview_item=preview, media_type_hint=media_type, target_file=selected,
                                   target_year=target_year, allow_ai=allow_ai, persist_learned=False,
                                   write_cache=False, deadline_mono=deadline_mono)
    if not found or (deadline_mono is not None and time.monotonic() >= deadline_mono):
        return None, "transient_error"
    if not found.can_auto_bind:
        return None, "transient_error" if not found.verified_detail else "unconfirmed"
    if media_type == "tv":
        if found.season not in (None, target_season) or found.episode not in (None, target_episode):
            return None, "confirmed_conflict"
        found = replace(found, season=target_season, episode=target_episode)
    evidence = ShareWorkEvidence(
        **{f.name: getattr(found, f.name) for f in fields(ShareIdentifyResult)},
        shareurl=str(_get(preview, "shareurl") or ""),
    )
    if not evidence.matches(preview, selected, tid, media_type, target_season, target_episode, target_year):
        return None, "confirmed_conflict"
    return evidence, "verified"


def _is_masked_share_alias(alias: str) -> bool:
    from app.services.drama_content_guard import _looks_like_obfuscated_name

    return (re.fullmatch(r"[\w .·・。、丨丶【】()（）-]{2,80}", alias) is not None
            and _looks_like_obfuscated_name(alias)
            and not re.search(r"(?i)https?|www\.|提取码|密码|分享|网盘|合集|tmdb|(?:qk|bd|uc)-\d", alias))


def _learn_confirmed_share_alias(db, task, preview, selected, names, year):
    from app.db.session import after_session_commit
    from app.services.monitor_organize import learned_aliases
    from app.services.media_parser.normalizers import extract_homophone_dir_hint

    tid = _positive_int(getattr(task, "tmdb_id", None))
    media = str(getattr(task, "tmdb_media_type", "") or "").strip().lower()
    if not tid or media not in ("tv", "movie") or not names:
        return
    parent = _title_path(_path(selected, preview).rpartition("/")[0], _name(selected))
    joined = extract_homophone_dir_hint(parent) if "/" in parent else ""
    roots = getattr(preview, "root_dir_names", None) or []
    candidates = [joined, parent.rsplit("/", 1)[-1], *(roots if len(roots) == 1 else []), getattr(preview, "share_title", None)]
    for value in candidates:
        alias = str(value or "").strip()
        if not _is_masked_share_alias(alias) or not learned_aliases.can_learn_alias_key(alias, canonical_titles=names)[0]:
            continue
        engine, title = db.get_bind().engine, names[0]

        def persist():
            with Session(bind=engine) as writer:
                learned_aliases.learn_alias_from_user_approval(
                    writer, file_name="", parent_dir=alias, tmdb_id=tid, media_type=media, title=title, year=year,
                )

        if not db.in_transaction():
            db.begin()
        after_session_commit(db, persist)
        return
