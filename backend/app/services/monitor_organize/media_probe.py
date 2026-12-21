"""v2.39.11: 视频头 512KB 元数据嗅探与按需 AI 看图识片（五重防护，支持本地与全 8 网盘）。

设计原则：
1. 极速嗅探（probe_video_header_metadata）：仅读取视频前 512 KB（本地直读，全 8 网盘走 `/dl2/` 统一直链 + HTTP Range），
   解析容器内嵌标题（EBML/MKV Title、MP4 ©nam、mkvinfo/exiftool）并检测伪装 `.iso` 真实封装格式；零整文件下载。
2. 按需视觉（vision_identify_media）：严禁后台批量自动跑！仅由用户在「待确认」抽屉或手动整理中点击「AI 看图识片」触发。
   五重防护：
   - 防护 1：未配置 AI 立即友好报错（AI_NOT_CONFIGURED）；
   - 防护 2：已知/已探测纯文本模型前置阻断（AI_VISION_NOT_SUPPORTED），提示去设置配置支持视觉的模型；
   - 防护 3：抽帧前校验 ffmpeg 可用性，强制 720p/120KB 压缩，且 try/finally 严格清理临时文件；
   - 防护 4：多模态请求 30s 硬超时，捕获 400/422 视觉不支持错误与模型文字拒答，回写 vision_capable="unsupported" 并清晰弹窗；
   - 防护 5：AI 返回片名后自动反查 TMDB 候选列表，绝不盲信编造 ID。
"""

from __future__ import annotations

from app.services import pro_engine_bridge as _pro

import base64
from dataclasses import dataclass, field
import logging
import os
import re
import shutil
import struct
import subprocess
import tempfile
from typing import Any
from sqlalchemy.orm import Session

from app.core.playback_contract import resolve_dl2_drive_key
from app.services import media_head_probe
from app.core.errors import bad_request
from app.core.net_safety import (
    humanize_adapter_error,
    scrub_sensitive_text,
    validate_local_organize_path,
    validate_outbound_url,
)
from app.services.media_discovery import tmdb_search
from app.services.media_tags import detect_disguised_iso_ext
from app.services.monitor_organize import ai_provider

logger = logging.getLogger(__name__)

_HEADER_PROBE_BYTES = 524288  # 512 KB
_VISION_FRAME_TIMESTAMPS = (15, 95, 240)  # 秒：跳过片头黑屏，覆盖片名/台标/正片字幕
_VISION_MAX_FRAME_BYTES = 140 * 1024  # 单张 JPEG 压缩上限 ~140 KB

_VISION_PROMPT = """你是一位影视资料识别专家。用户上传了同一个未知视频文件的 1~3 张关键帧截图（可能包含片头字幕、电视台台标、综艺花字、演员或场景画面）。
请结合提供的文件名/目录线索，识别这部影视作品的真实名称、年份、类型（movie 或 tv）以及尽可能判断的季数/集数。
严格要求：
1. 仅输出一个 JSON 对象，不要 markdown 代码块或额外说明。
2. 如果画面完全黑屏/模糊/无法辨认，请将 confidence 设为 0.0 并在 reason 中如实说明。
3. 字段格式：
{"title":"作品正名（中文优先）","alt_title":"英文或别名（可空）","media_type":"movie|tv","year":null,"season":null,"episode":null,"confidence":0.0,"reason":"依据画面中的台标/片名/花字等简述判断理由"}"""


@dataclass
class MediaHeaderProbeResult:
    ok: bool = False
    embedded_title: str = ""
    disguised_ext: str | None = None
    container: str = ""
    bytes_read: int = 0
    tool_used: str = ""
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "embedded_title": self.embedded_title,
            "disguised_ext": self.disguised_ext,
            "container": self.container,
            "bytes_read": self.bytes_read,
            "tool_used": self.tool_used,
            "error": self.error,
        }


@dataclass
class VisionIdentifyResult:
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
    candidates: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "alt_title": self.alt_title,
            "media_type": self.media_type,
            "year": self.year,
            "season": self.season,
            "episode": self.episode,
            "confidence": self.confidence,
            "reason": self.reason,
            "model_used": self.model_used,
            "frames_used": self.frames_used,
            "header_title": self.header_title,
            "disguised_ext": self.disguised_ext,
            "candidates": self.candidates,
        }


def _clean_embedded_title(raw: str | None) -> str:
    text = str(raw or "").strip().strip("\x00").strip()
    if not text or len(text) > 200:
        return ""
    low = text.lower()
    if low in ("untitled", "unknown", "video", "movie", "mkv", "mp4", "lavf", "none"):
        return ""
    # 剔除纯时间戳或编码器署名
    if re.fullmatch(r"[\d\s._:\-]+", text) or re.match(r"^(?:lavf|handbrake|ffmpeg|x26[45])\b", low):
        return ""
    return text


def parse_embedded_title_from_bytes(data: bytes) -> tuple[str, str]:
    """零依赖轻量解析视频前 512KB 中的内嵌标题与容器类型（支持 Matroska/MKV EBML Title 与 MP4 ©nam）。"""
    if not data or len(data) < 16:
        return "", ""

    container = ""
    # 1) Matroska / WebM EBML header: 1A 45 DF A3
    if data[:4] == b"\x1a\x45\xdf\xa3":
        container = "mkv"
        # 查找 EBML Title element ID: 0x7B 0xA9，后跟 VINT 长度（单字节 0x81..0xFE）
        idx = 0
        while True:
            pos = data.find(b"\x7b\xa9", idx)
            if pos < 0 or pos + 3 >= len(data):
                break
            vint = data[pos + 2]
            if vint & 0x80:
                length = vint & 0x7F
                if 1 <= length <= 180 and pos + 3 + length <= len(data):
                    raw_bytes = data[pos + 3 : pos + 3 + length]
                    try:
                        cand = _clean_embedded_title(raw_bytes.decode("utf-8"))
                    except UnicodeDecodeError as exc:
                        logger.debug("ebml title utf8 decode skipped: %s", exc)
                        cand = ""
                    if cand:
                        return cand, container
            idx = pos + 2

    # 2) ISO-BMFF / MP4 / MOV: ftyp
    if len(data) >= 12 and data[4:8] == b"ftyp":
        container = "mp4"
        pos = data.find(b"\xa9nam")
        if pos >= 0 and pos + 20 <= len(data):
            data_pos = data.find(b"data", pos, pos + 32)
            if data_pos >= 0 and data_pos + 12 <= len(data):
                atom_size = struct.unpack(">I", data[data_pos - 4 : data_pos])[0]
                payload_len = atom_size - 16
                if 1 <= payload_len <= 180 and data_pos + 12 + payload_len <= len(data):
                    try:
                        cand = _clean_embedded_title(data[data_pos + 12 : data_pos + 12 + payload_len].decode("utf-8"))
                    except UnicodeDecodeError as exc:
                        logger.debug("mp4 title utf8 decode skipped: %s", exc)
                        cand = ""
                    if cand:
                        return cand, container

    if not container:
        disguised = detect_disguised_iso_ext(data)
        if disguised:
            container = disguised.lstrip(".")
    return "", container


def _probe_title_with_cli(file_path: str) -> tuple[str, str]:
    """优先调用容器内已装工具（mkvinfo / exiftool）读取内嵌标题，失败自动降级（加 `--` 防选项注入）。"""
    mkvinfo = shutil.which("mkvinfo")
    if mkvinfo:
        try:
            proc = subprocess.run(
                [mkvinfo, "--output-charset", "UTF-8", "--", file_path],
                capture_output=True,
                text=True,
                timeout=6,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout:
                m = re.search(r"Title:\s*(.+)", proc.stdout)
                if m:
                    cand = _clean_embedded_title(m.group(1))
                    if cand:
                        return cand, "mkvinfo"
        except Exception as exc:
            logger.debug("mkvinfo probe failed: %s", exc)

    exiftool = shutil.which("exiftool")
    if exiftool:
        try:
            proc = subprocess.run(
                [exiftool, "-s3", "-Title", "--", file_path],
                capture_output=True,
                text=True,
                timeout=6,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout:
                cand = _clean_embedded_title(proc.stdout.splitlines()[0])
                if cand:
                    return cand, "exiftool"
        except Exception as exc:
            logger.debug("exiftool probe failed: %s", exc)

    return "", ""


def _resolve_cloud_stream_target(
    db: Session,
    *,
    account_id: int | None,
    drive_type: str | None,
    rel_path: str,
) -> tuple[str, dict[str, str]]:
    """通过 core_client 统一入口获取直链与必要上游请求头。"""
    from app.models.drive_account import DriveAccount
    from app.services import core_client

    acc: DriveAccount | None = None
    if account_id:
        acc = db.get(DriveAccount, int(account_id))
    d_key = str((acc.drive_type if acc is not None else drive_type) or "").strip().lower()
    if not d_key:
        raise ValueError("无法确定所属网盘类型，无法解析直链")

    if db.info.get("short_worker_reads"):
        db.commit()
    path_norm = "/" + str(rel_path or "").strip().lstrip("/")
    resolved = core_client.resolve_direct_link(
        resolve_dl2_drive_key(d_key),
        path_norm,
        db=db,
        strict_account_id=account_id or None,
    )
    url = str(resolved.get("url") or "").strip()
    if not url:
        raise ValueError("未能解析到可用的网盘视频直链")
    validate_outbound_url(url, resolve_dns=True)
    raw_headers = resolved.get("headers")
    if raw_headers is None:
        raw_headers = resolved.get("upstream_headers")
    headers = dict(raw_headers or ())
    return url, headers


def _safe_range_fetch_head(
    url: str,
    *,
    headers: dict[str, str],
    max_bytes: int = _HEADER_PROBE_BYTES,
    timeout: float = 15.0,
    max_redirects: int = 5,
    proxies: dict[str, str] | None = None,
) -> tuple[bytes | None, str | None]:
    return media_head_probe.safe_range_fetch(
        url, headers=headers, max_bytes=max_bytes, proxies=proxies, timeout=timeout, max_redirects=max_redirects,
    )


def probe_video_header_metadata(
    db: Session | None,
    *,
    local_path: str = "",
    account_id: int | None = None,
    drive_type: str | None = None,
    rel_path: str = "",
    file_name: str = "",
) -> MediaHeaderProbeResult:
    """读取本地或全 8 网盘视频前 512 KB，解析内嵌 Title 并识别伪装 `.iso`。"""
    data = b""
    temp_file: str | None = None
    try:
        if local_path and os.path.isfile(local_path):
            validate_local_organize_path(local_path, field_name="local_path")
            with open(local_path, "rb") as fh:
                data = fh.read(_HEADER_PROBE_BYTES)
            cli_title, cli_tool = _probe_title_with_cli(local_path)
            if cli_title:
                disguised = detect_disguised_iso_ext(data) if file_name.lower().endswith(".iso") else None
                return MediaHeaderProbeResult(
                    ok=True,
                    embedded_title=cli_title,
                    disguised_ext=disguised,
                    container=os.path.splitext(local_path)[1].lstrip(".").lower(),
                    bytes_read=len(data),
                    tool_used=cli_tool,
                )
        elif db is not None and rel_path:
            url, headers = _resolve_cloud_stream_target(
                db,
                account_id=account_id,
                drive_type=drive_type,
                rel_path=rel_path,
            )
            proxies = media_head_probe.account_proxies(db, account_id)
            if db.info.get("short_worker_reads") and db.in_transaction():
                db.commit()
            fetched, fetch_err = _safe_range_fetch_head(
                url, headers=headers, max_bytes=_HEADER_PROBE_BYTES,
                proxies=proxies,
            )
            if fetch_err or fetched is None:
                return MediaHeaderProbeResult(ok=False, error=fetch_err or "网盘直链 Range 读取失败")
            data = fetched
            # 对云盘前 512KB 也尝试落临时文件给 mkvinfo/exiftool（用完立刻删除）
            if data and (shutil.which("mkvinfo") or shutil.which("exiftool")):
                ext = os.path.splitext(file_name or rel_path)[1] or ".mkv"
                fd, temp_file = tempfile.mkstemp(prefix="probe_", suffix=ext)  # media-fs-perm: allowed-private-data
                with os.fdopen(fd, "wb") as tf:
                    tf.write(data)
                cli_title, cli_tool = _probe_title_with_cli(temp_file)
                if cli_title:
                    disguised = detect_disguised_iso_ext(data) if (file_name or rel_path).lower().endswith(".iso") else None
                    return MediaHeaderProbeResult(
                        ok=True,
                        embedded_title=cli_title,
                        disguised_ext=disguised,
                        container=ext.lstrip(".").lower(),
                        bytes_read=len(data),
                        tool_used=cli_tool,
                    )
        else:
            return MediaHeaderProbeResult(ok=False, error="缺少可探测的本地路径或网盘路径")

        py_title, container = parse_embedded_title_from_bytes(data)
        disguised = detect_disguised_iso_ext(data) if (file_name or rel_path or local_path).lower().endswith(".iso") else None
        return MediaHeaderProbeResult(
            ok=True,
            embedded_title=py_title,
            disguised_ext=disguised,
            container=container,
            bytes_read=len(data),
            tool_used="builtin_header_parser",
        )
    except Exception as exc:
        safe_err = scrub_sensitive_text(humanize_adapter_error(exc), max_len=200)
        logger.warning("probe_video_header_metadata failed path=%s err=%s", local_path or rel_path, safe_err)
        return MediaHeaderProbeResult(ok=False, error=f"视频头嗅探失败：{safe_err}")
    finally:
        if temp_file and os.path.exists(temp_file):
            try:
                os.remove(temp_file)
            except OSError as exc:
                logger.debug("cleanup temp probe file failed: %s", exc)




def vision_identify_media(
    db: Session,
    *,
    local_path: str = "",
    account_id: int | None = None,
    drive_type: str | None = None,
    rel_path: str = "",
    file_name: str = "",
    parent_dir: str = "",
) -> VisionIdentifyResult:
    return _pro.call("identify",
        "vision_identify_media",
        VisionIdentifyResult(reason="未启用 AI 看图识片"),
        db,
        local_path=local_path,
        account_id=account_id,
        drive_type=drive_type,
        rel_path=rel_path,
        file_name=file_name,
        parent_dir=parent_dir)
