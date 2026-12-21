"""音乐库配置和恢复共用同一组校验规则。"""
from __future__ import annotations

import re
from pathlib import Path, PurePosixPath, PureWindowsPath

from sqlalchemy import select

from app.core.net_safety import is_path_within, validate_strm_root_path
from app.db.config_store import read_config_raw, write_config_raw
from app.models.drive_account import DriveAccount
from app.models.media_post import ExternalMediaTarget
from app.services.dl302_settings import get_dl302_setting_readonly, load_dl302_config

CONFIG = "music_strm_plugin_config"
AUDIO = [".flac", ".mp3", ".m4a", ".wav", ".aac", ".ogg", ".opus", ".ape", ".alac",
         ".wma", ".dsf", ".dff", ".wv"]
ALLOWED_AUDIO = set(AUDIO) | {".aif", ".aiff", ".mka", ".mp2", ".mpc", ".oga", ".tak",
                              ".tta", ".ac3", ".dts", ".amr", ".caf", ".m4b", ".ofr"}
DEFAULTS = dict(output_dir="/strm-music", audio_extensions=AUDIO, sync_lyrics=True,
                sync_covers=True, max_companion_size_mb=15, delete_removed=False,
                interval_hours=0, refresh_media_server=False, media_server_target_id=None,
                sources=[])
SOURCE_KEYS = {"id", "account_id", "cloud_path", "subdir_name", "enabled"}


def check_separate_roots(music, video):
    music, video = Path(music).resolve(), Path(video).resolve()
    if (music.is_relative_to(video) or video.is_relative_to(music)
            or is_path_within(music, video) or is_path_within(video, music)):
        raise ValueError("音乐目录和影视目录必须分开，不能相同或互相包含。")


def check_video_change(db, video):
    music = read_config_raw(db, CONFIG, strict=True)
    if isinstance(music, dict):
        check_separate_roots(music.get("output_dir", DEFAULTS["output_dir"]), video or "/strm")


def safe_segment(value):
    return (isinstance(value, str) and value and value.strip() == value
            and not value.endswith(".") and not re.search(r'[\x00-\x1f/\\:*?"<>|]', value)
            and not re.fullmatch(r"(con|prn|aux|nul|com\d|lpt\d)(\..*)?", value, re.I)
            and len(value.encode()) <= 255)


def _source(item):
    if not isinstance(item, dict) or item.keys() - SOURCE_KEYS:
        raise ValueError("音乐来源包含无法识别的设置。")
    key, aid = item.get("id"), item.get("account_id")
    if not isinstance(key, str) or not re.fullmatch(r"[\w-]{1,64}", key):
        raise ValueError("请重新添加音乐来源。")
    if type(aid) is not int or not 0 < aid < 2**31 or not isinstance(item.get("enabled", True), bool):
        raise ValueError("请选择有效的网盘账号并检查来源开关。")
    cloud, sub = item.get("cloud_path"), item.get("subdir_name")
    if (not isinstance(cloud, str) or not cloud.startswith("/") or len(cloud) > 2048
            or "\\" in cloud or re.search(r"[\x00-\x1f]", cloud) or ".." in cloud.split("/")):
        raise ValueError("网盘目录须从 / 开始，不能跳到上一级目录。")
    if not isinstance(sub, str) or not safe_segment(sub) or PureWindowsPath(sub).drive:
        raise ValueError("本地子目录请填写单个文件夹名，不能包含盘符或斜线。")
    return {**item, "enabled": item.get("enabled", True), "cloud_path": "/" + str(PurePosixPath(cloud)).lstrip("/")}


def validate_config(payload, *, video_root="/strm"):
    if not isinstance(payload, dict) or payload.keys() - DEFAULTS.keys():
        raise ValueError("音乐库包含无法识别的设置。")
    cfg = {**DEFAULTS, **payload}
    for key, default in DEFAULTS.items():
        if isinstance(default, bool) and not isinstance(cfg[key], bool):
            raise ValueError("音乐库开关只能选择开启或关闭。")
    limit, hours, target = (cfg[k] for k in ("max_companion_size_mb", "interval_hours", "media_server_target_id"))
    if type(limit) is not int or not 1 <= limit <= 30:
        raise ValueError("歌词和封面大小上限应为 1 至 30 兆。")
    if type(hours) is not int or hours not in (0, 1, 6, 12, 24):
        raise ValueError("请选择手动同步或每隔 1、6、12、24 小时同步。")
    if target is not None and (type(target) is not int or not 0 < target < 2**31):
        raise ValueError("请选择有效的媒体服务器。")
    extensions = cfg["audio_extensions"]
    if not isinstance(extensions, list) or not extensions or not all(
        isinstance(ext, str) and ext in ALLOWED_AUDIO for ext in extensions
    ):
        raise ValueError("请只填写小写音频后缀，例如 .flac 和 .mp3。")
    cfg["audio_extensions"] = list(dict.fromkeys(extensions))
    root = cfg["output_dir"]
    if (not isinstance(root, str) or root.strip() != root or not root or len(root) > 2048
            or re.search(r"[\x00-\x1f]", root) or root.startswith(("//", "\\"))
            or not (root.startswith("/") or Path(root).is_absolute())
            or ".." in root.replace("\\", "/").split("/") or Path(root).resolve().parent == Path(root).resolve()):
        raise ValueError("音乐输出目录须为完整路径，不能使用根目录或跳到上一级目录。")
    root = Path(root).as_posix()
    check_separate_roots(root, video_root)
    try:
        validate_strm_root_path(root, default_root=DEFAULTS["output_dir"])
    except (OSError, ValueError, RuntimeError) as exc:
        raise ValueError("请选择允许写入的独立音乐目录，默认使用 /strm-music。") from exc
    cfg["output_dir"] = root
    if not isinstance(cfg["sources"], list) or len(cfg["sources"]) > 50:
        raise ValueError("音乐来源应为列表，最多添加 50 个。")
    sources = cfg["sources"] = [_source(item) for item in cfg["sources"]]
    for field in ("id", "subdir_name"):
        if len({s[field].casefold() for s in sources}) != len(sources):
            raise ValueError("每个来源须使用不同的本地子目录，请检查重复项。")
    return cfg


def video_settings(db):
    return load_dl302_config(get_dl302_setting_readonly(db))


def load_config(db):
    raw = read_config_raw(db, CONFIG, strict=True)
    # An unconfigured draft must remain editable even if the video library uses the suggested path.
    if raw is None:
        return validate_config({})
    return validate_config(raw, video_root=video_settings(db)["strm_root_dir"])


def targets_query():
    return select(ExternalMediaTarget).where(ExternalMediaTarget.kind.in_(("emby", "jellyfin")))


def validate_draft(db, payload):
    cfg = validate_config(payload, video_root=video_settings(db)["strm_root_dir"])
    ids = {s["account_id"] for s in cfg["sources"] if s["enabled"]}
    if ids and ids != set(db.scalars(select(DriveAccount.id).where(
        DriveAccount.id.in_(ids), DriveAccount.enabled.is_(True)
    ))):
        raise ValueError("部分网盘账号已停用或不存在，请重新选择。")
    target = cfg["media_server_target_id"]
    if cfg["refresh_media_server"]:
        query = targets_query().where(ExternalMediaTarget.enabled.is_(True))
        if target is not None:
            query = query.where(ExternalMediaTarget.id == target)
        if db.scalar(query.limit(1)) is None:
            raise ValueError("请先添加并启用 Emby 或 Jellyfin 服务器。")
    return cfg


def save_config(db, payload):
    cfg = validate_draft(db, payload)
    write_config_raw(db, CONFIG, cfg)
    return cfg


def config_options(db):
    accounts = db.execute(select(DriveAccount.id, DriveAccount.name, DriveAccount.drive_type,
                                 DriveAccount.enabled).order_by(DriveAccount.name))
    targets = db.execute(targets_query().with_only_columns(ExternalMediaTarget.id, ExternalMediaTarget.name,
                                                           ExternalMediaTarget.kind, ExternalMediaTarget.enabled))
    return {"config": load_config(db), "accounts": [dict(a._mapping) for a in accounts],
            "targets": [dict(t._mapping) for t in targets]}
