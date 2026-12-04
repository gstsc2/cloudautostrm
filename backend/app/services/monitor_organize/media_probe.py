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
from urllib.parse import urljoin

import requests
from sqlalchemy.orm import Session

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
    """通过全 8 网盘统一的 `dl2_redirect.resolve_for_redirect` 获取直链与必要上游请求头。"""
    from app.models.drive_account import DriveAccount
    from app.services.dl2_redirect import resolve_for_redirect

    acc: DriveAccount | None = None
    if account_id:
        acc = db.get(DriveAccount, int(account_id))
    d_key = str((acc.drive_type if acc is not None else drive_type) or "").strip().lower()
    if not d_key:
        raise ValueError("无法确定所属网盘类型，无法解析直链")

    path_norm = "/" + str(rel_path or "").strip().lstrip("/")
    direct_link, _cache_state, _res_ms, _hop_ms = resolve_for_redirect(
        db,
        d_key,
        path_norm,
    )
    url = str(getattr(direct_link, "url", "") or "").strip()
    if not url:
        raise ValueError("未能解析到可用的网盘视频直链")
    validate_outbound_url(url, resolve_dns=True)
    raw_headers = getattr(direct_link, "upstream_headers", None)
    if raw_headers is None:
        raw_headers = getattr(direct_link, "headers", None)
    headers = dict(raw_headers or ())
    return url, headers


def _safe_range_fetch_head(
    url: str,
    *,
    headers: dict[str, str],
    max_bytes: int = _HEADER_PROBE_BYTES,
    timeout: float = 15.0,
    max_redirects: int = 5,
) -> tuple[bytes | None, str | None]:
    """安全拉取视频前 max_bytes：禁盲目跳转、逐跳 SSRF 校验、try/finally 释放连接。"""
    cur_url = str(url or "").strip()
    req_headers = {**headers, "Range": f"bytes=0-{max_bytes - 1}"}
    for hop in range(max_redirects + 1):
        validate_outbound_url(cur_url, resolve_dns=True)
        resp = requests.get(
            cur_url,
            headers=req_headers,
            timeout=timeout,
            stream=True,
            allow_redirects=False,
        )
        try:
            if resp.status_code in (301, 302, 303, 307, 308):
                loc = str(resp.headers.get("Location") or "").strip()
                if not loc:
                    return None, f"网盘直链返回空重定向（HTTP {resp.status_code}）"
                if hop >= max_redirects:
                    return None, f"网盘直链重定向超过 {max_redirects} 次上限"
                cur_url = urljoin(cur_url, loc)
                continue
            if resp.status_code not in (200, 206):
                return None, f"网盘直链 Range 读取失败（HTTP {resp.status_code}）"
            chunks: list[bytes] = []
            total = 0
            for chunk in resp.iter_content(chunk_size=65536):
                if not chunk:
                    continue
                chunks.append(chunk)
                total += len(chunk)
                if total >= max_bytes:
                    break
            return b"".join(chunks)[:max_bytes], None
        finally:
            resp.close()
    return None, f"网盘直链重定向超过 {max_redirects} 次上限"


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
            fetched, fetch_err = _safe_range_fetch_head(url, headers=headers, max_bytes=_HEADER_PROBE_BYTES)
            if fetch_err or fetched is None:
                return MediaHeaderProbeResult(ok=False, error=fetch_err or "网盘直链 Range 读取失败")
            data = fetched
            # 对云盘前 512KB 也尝试落临时文件给 mkvinfo/exiftool（用完立刻删除）
            if data and (shutil.which("mkvinfo") or shutil.which("exiftool")):
                ext = os.path.splitext(file_name or rel_path)[1] or ".mkv"
                fd, temp_file = tempfile.mkstemp(prefix="probe_", suffix=ext)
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


def _extract_video_frames_b64(
    input_source: str,
    *,
    headers: dict[str, str] | None = None,
) -> list[str]:
    """用 ffmpeg 抽取 1~3 张 <=720p 的低体积 JPEG 帧并转为 base64 data URI（强制 protocol_whitelist + try/finally 清理）。"""
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        raise bad_request(
            "AI_VISION_FFMPEG_UNAVAILABLE",
            "当前运行环境未安装 ffmpeg，无法抽取视频关键帧（Docker 镜像默认已内置，请重建镜像或在宿主机安装 ffmpeg）",
        )

    is_remote = input_source.startswith(("http://", "https://"))
    proto_whitelist = "http,https,tcp,tls,crypto" if is_remote else "file"

    header_str = ""
    if headers and is_remote:
        lines = [f"{k}: {v}" for k, v in headers.items() if k and v and "\r" not in str(v) and "\n" not in str(v)]
        if lines:
            header_str = "\r\n".join(lines) + "\r\n"

    tmp_dir = tempfile.mkdtemp(prefix="vision_frames_")
    frames: list[str] = []
    try:
        for idx, ts in enumerate(_VISION_FRAME_TIMESTAMPS):
            out_jpg = os.path.join(tmp_dir, f"frame_{idx}.jpg")
            cmd = [ffmpeg_bin, "-hide_banner", "-loglevel", "error", "-y", "-protocol_whitelist", proto_whitelist]
            if header_str and is_remote:
                cmd.extend(["-headers", header_str])
            cmd.extend(
                [
                    "-ss",
                    str(ts),
                    "-i",
                    input_source,
                    "-frames:v",
                    "1",
                    "-vf",
                    "scale='min(1280,iw)':-2",
                    "-q:v",
                    "6",
                    out_jpg,
                ]
            )
            try:
                subprocess.run(cmd, capture_output=True, timeout=18, check=False)
            except subprocess.TimeoutExpired:
                logger.debug("ffmpeg frame extract timeout at ss=%s", ts)
                continue
            if os.path.isfile(out_jpg) and os.path.getsize(out_jpg) > 1024:
                with open(out_jpg, "rb") as jf:
                    raw_jpg = jf.read()
                if len(raw_jpg) <= _VISION_MAX_FRAME_BYTES * 2:
                    b64 = base64.b64encode(raw_jpg).decode("ascii")
                    frames.append(f"data:image/jpeg;base64,{b64}")
        # 若片长较短（如 <15s）导致三点全空，退回 1 秒处抓 1 帧
        if not frames:
            out_jpg = os.path.join(tmp_dir, "frame_fallback.jpg")
            cmd = [ffmpeg_bin, "-hide_banner", "-loglevel", "error", "-y", "-protocol_whitelist", proto_whitelist]
            if header_str and is_remote:
                cmd.extend(["-headers", header_str])
            cmd.extend(["-ss", "1", "-i", input_source, "-frames:v", "1", "-vf", "scale='min(1280,iw)':-2", "-q:v", "6", out_jpg])
            try:
                subprocess.run(cmd, capture_output=True, timeout=18, check=False)
            except subprocess.TimeoutExpired:
                logger.debug("ffmpeg fallback frame extract timeout")
            if os.path.isfile(out_jpg) and os.path.getsize(out_jpg) > 1024:
                with open(out_jpg, "rb") as jf:
                    raw_jpg = jf.read()
                frames.append(f"data:image/jpeg;base64,{base64.b64encode(raw_jpg).decode('ascii')}")
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
    return frames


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
    """按需 AI 看图识片（含 5 重防护 + 视频头嗅探协同 + TMDB 二次交叉验证）。"""
    cfg = ai_provider.load_ai_config(db)
    if not cfg.api_key or not cfg.base_url:
        raise bad_request("AI_NOT_CONFIGURED", "尚未配置 AI 模型接口，请先前往「设置 → AI 助手」填写接口地址与 API Key")

    target_model = cfg.effective_vision_model
    # 防护 2：前置拦截明确已知不支持看图的纯文本模型
    if cfg.vision_capable == "unsupported" or (cfg.vision_capable == "unknown" and ai_provider.is_known_text_only_model(target_model)):
        raise bad_request(
            "AI_VISION_NOT_SUPPORTED",
            f"当前视觉模型「{target_model}」仅支持文本、不支持看图识片。请前往「设置 → AI 助手」填写支持视觉的模型（如 gpt-4o-mini / qwen-vl-plus / gemini-2.5-flash）后重试。",
        )

    # 先极速读前 512KB 元数据作为额外上下文（零全量下载）
    header_probe = probe_video_header_metadata(
        db,
        local_path=local_path,
        account_id=account_id,
        drive_type=drive_type,
        rel_path=rel_path,
        file_name=file_name,
    )

    if local_path and os.path.isfile(local_path):
        try:
            validate_local_organize_path(local_path, field_name="local_path")
        except ValueError as exc:
            raise bad_request("AI_VISION_FAILED", f"本地路径不合法或超出白名单：{exc}") from exc
        input_src = local_path
        req_headers: dict[str, str] = {}
    elif rel_path:
        try:
            input_src, req_headers = _resolve_cloud_stream_target(
                db,
                account_id=account_id,
                drive_type=drive_type,
                rel_path=rel_path,
            )
        except Exception as exc:
            safe_err = scrub_sensitive_text(humanize_adapter_error(exc), max_len=200)
            raise bad_request("AI_VISION_FAILED", f"无法获取视频流用于截帧：{safe_err}") from exc
    else:
        raise bad_request("AI_VISION_FAILED", "缺少视频路径，无法执行 AI 看图识片")

    frames = _extract_video_frames_b64(input_src, headers=req_headers)
    if not frames:
        raise bad_request("AI_VISION_FAILED", "未能从视频中抽取到有效画面帧（可能是加密文件、损坏文件或网盘直链拒绝拖动）")

    clues = [f"文件名：{file_name or os.path.basename(local_path or rel_path)}"]
    if parent_dir:
        clues.append(f"所在目录：{parent_dir}")
    if header_probe.embedded_title:
        clues.append(f"视频内嵌元数据标题：{header_probe.embedded_title}")

    content_blocks: list[dict[str, Any]] = [
        {"type": "text", "text": "\n".join(clues) + "\n请根据下方画面识别影片信息并输出 JSON。"}
    ]
    for data_uri in frames:
        content_blocks.append({"type": "image_url", "image_url": {"url": data_uri}})

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": _VISION_PROMPT},
        {"role": "user", "content": content_blocks},
    ]

    body, err, meta = ai_provider.post_openai_compatible(
        base_url=cfg.base_url,
        api_key=cfg.api_key,
        model=target_model,
        messages=messages,
        timeout=min(float(cfg.timeout or 30.0), 30.0),
        temperature=0.0,
        max_tokens=360,
        use_response_format=False,
    )
    if body is None:
        status_code = meta.get("status_code")
        if status_code in (400, 422) or ai_provider.is_vision_unsupported_error(err):
            try:
                ai_provider.save_ai_config(db, {"vision_capable": "unsupported"})
                db.commit()
            except Exception as save_exc:
                logger.debug("persist vision_capable=unsupported skipped: %s", save_exc)
            raise bad_request(
                "AI_VISION_NOT_SUPPORTED",
                f"模型「{target_model}」拒绝接收图像输入（{err[:120]}）。请在「设置 → AI 助手」更换或单独指定支持视觉的模型。",
            )
        raise bad_request("AI_VISION_FAILED", f"AI 看图识片调用失败：{err}")

    reply = str(((body.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
    if ai_provider.is_vision_refusal_reply(reply):
        try:
            ai_provider.save_ai_config(db, {"vision_capable": "unsupported"})
            db.commit()
        except Exception as save_exc:
            logger.debug("persist vision_capable=unsupported on refusal skipped: %s", save_exc)
        raise bad_request(
            "AI_VISION_NOT_SUPPORTED",
            f"模型「{target_model}」回复称无法查看图片。请在「设置 → AI 助手」指定多模态视觉模型（如 gpt-4o-mini / qwen-vl-plus / gemini-2.5-flash）。",
        )

    parsed = ai_provider._extract_json(reply)
    if not parsed:
        raise bad_request("AI_VISION_FAILED", f"视觉模型未返回合法 JSON：{reply[:160]}")

    # 标记支持视觉，下次免探针
    if cfg.vision_capable != "supported":
        try:
            ai_provider.save_ai_config(db, {"vision_capable": "supported"})
            db.commit()
        except Exception as save_exc:
            logger.debug("persist vision_capable=supported skipped: %s", save_exc)

    title = str(parsed.get("title") or "").strip()
    alt_title = str(parsed.get("alt_title") or "").strip()
    mt_raw = str(parsed.get("media_type") or "").strip().lower()
    mt = mt_raw if mt_raw in ("movie", "tv") else "tv"

    def _opt_int(v: Any) -> int | None:
        if v in (None, "", "null"):
            return None
        try:
            return int(float(v))
        except (TypeError, ValueError) as exc:
            logger.debug("vision opt_int skipped for %r: %s", v, exc)
            return None

    try:
        conf = float(parsed.get("confidence") or 0.0)
    except (TypeError, ValueError) as exc:
        logger.debug("vision confidence parse fallback: %s", exc)
        conf = 0.0

    # 防护 5：用 AI 看到的片名自动检索 TMDB 候选，供前端抽屉一键点选确认
    candidates: list[dict[str, Any]] = []
    if title:
        try:
            _configured, sr_items, _page, _tp, _tr = tmdb_search(db, q=title, search_type=mt, page=1)
            for item in (sr_items or [])[:6]:
                if isinstance(item, dict):
                    candidates.append(
                        {
                            "tmdb_id": item.get("tmdb_id") or item.get("id"),
                            "title": item.get("title") or item.get("name") or "",
                            "original_title": item.get("original_title") or item.get("original_name") or "",
                            "year": item.get("year") or "",
                            "media_type": item.get("media_type") or mt,
                            "poster_url": item.get("poster_url") or "",
                        }
                    )
        except Exception as tmdb_exc:
            logger.debug("vision tmdb cross-check skipped: %s", tmdb_exc)

    return VisionIdentifyResult(
        title=title,
        alt_title=alt_title,
        media_type=mt,
        year=_opt_int(parsed.get("year")),
        season=_opt_int(parsed.get("season")),
        episode=_opt_int(parsed.get("episode")),
        confidence=conf,
        reason=str(parsed.get("reason") or "").strip(),
        model_used=target_model,
        frames_used=len(frames),
        header_title=header_probe.embedded_title,
        disguised_ext=header_probe.disguised_ext,
        candidates=candidates,
    )
