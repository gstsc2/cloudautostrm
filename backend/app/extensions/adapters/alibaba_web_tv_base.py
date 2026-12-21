"""v3.0.0: 夸克 ↔ UC 共享 Web + TV OpenAPI 播放基类（AlibabaWebTvAdapterBase）。

统一收口：
1. `tv_get_download_info` / `tv_get_streaming_info` 下沉至公共基类，零额外成本解锁 **UC TV (`open-api-drive.uc.cn`) 真 302 与多码率播放**；
2. `[GAP-05]` 识别 `"plf_invalid"` 平台错误并支持 `quark_m3u8_policy`（`"auto"` / `"allow"` / `"fallback_raw"`）：
   非 HLS 渐进式容器请求（如 `.mkv`/`.mp4`）遇 `.m3u8` 时按策略自动回退 `tv_get_download_info` 或 Web 原画流式代理。
"""

from __future__ import annotations

import hashlib
import logging
import os
import secrets
import string
import time
from typing import Any, Dict, List

from app.extensions.adapters.base_adapter import BaseCloudDriveAdapter, safe_json_dict

logger = logging.getLogger(__name__)

_PROGRESSIVE_VIDEO_EXTS = frozenset({".mkv", ".mp4", ".m4v", ".avi", ".mov", ".ts", ".m2ts", ".webm", ".flv", ".wmv"})
_VALID_M3U8_POLICIES = frozenset({"auto", "allow", "fallback_raw"})


class AlibabaPlfInvalidError(RuntimeError):
    """夸克 / UC TV OpenAPI 返回 plf_invalid（设备/平台签名或令牌失效）专用异常。"""


def normalize_m3u8_policy(raw: str | None) -> str:
    text = str(raw or "").strip().lower()
    return text if text in _VALID_M3U8_POLICIES else "auto"


class AlibabaWebTvAdapterBase(BaseCloudDriveAdapter):
    """夸克与 UC 网盘共享的 Web + TV OpenAPI 基类。"""

    def lookup_savepath_fid(self, path: str) -> str | None:
        """Unlike best-effort batch get_fids, only a successful empty list means absent."""
        from app.extensions.adapters.quark_tasks import error_code

        requested = self._unescape_file_name(path)
        try:
            response = self._send_request(
                "POST", f"{self.BASE_URL}/1/clouddrive/file/info/path_list",
                json={"file_path": [requested], "namespace": "0"},
                params={"pr": "UCBrowser" if self.DRIVE_TYPE == "uc" else "ucpro", "fr": "pc"},
            )
        except Exception as exc:
            raise RuntimeError("查询保存目录失败，请检查网络和账号状态") from exc
        if response.status_code != 200:
            raise RuntimeError("网盘未能读取保存目录，请检查网络和账号状态")
        body = safe_json_dict(response, required_keys=("code", "data"), context=self.DRIVE_NAME)
        rows = body["data"]
        if error_code(body) or body.get("error") or not isinstance(rows, list):
            raise RuntimeError("网盘未能读取保存目录，请检查账号权限")
        if not rows:
            return None
        if len(rows) != 1 or not isinstance(rows[0], dict):
            raise RuntimeError("网盘返回的保存目录信息不完整")
        item = rows[0]
        returned = item.get("file_path") or item.get("path") or item.get("filePath")
        fid = item.get("fid")
        if (returned is not None and self._unescape_file_name(returned).strip("/") != requested.strip("/")
                or type(fid) not in (str, int) or not str(fid).strip() or str(fid).strip() == "0"
                or item.get("dir") is False or item.get("file") is True):
            raise RuntimeError("网盘返回的保存目录信息与请求不符")
        return str(fid).strip()

    TV_DRIVE_LABEL: str = "阿里系网盘"
    supports_create_share: bool = True
    _QUARK_QUALITY_ALIASES: Dict[str, str] = {
        "4k": "4k",
        "2160p": "4k",
        "uhd": "4k",
        "super": "super",
        "2k": "super",
        "1080p": "super",
        "fhd": "super",
        "high": "high",
        "720p": "high",
        "hd": "high",
        "low": "low",
        "480p": "low",
        "360p": "low",
        "sd": "low",
        "normal": "low",
    }
    _QUARK_QUALITY_FALLBACK: Dict[str, tuple[str, ...]] = {
        "4k": ("4k", "super", "high", "low"),
        "super": ("super", "high", "low", "4k"),
        "high": ("high", "low", "super", "4k"),
        "low": ("low", "high", "super", "4k"),
    }

    @staticmethod
    def _clean_message(payload: dict[str, Any] | None, default: str) -> str:
        body = payload or {}
        for key in ("message", "msg", "error_info", "error", "status_text"):
            value = str(body.get(key) or "").strip()
            if value:
                return value
        data = body.get("data")
        if isinstance(data, dict):
            for key in ("message", "msg", "error_info", "error"):
                value = str(data.get(key) or "").strip()
                if value:
                    return value
        return default

    @staticmethod
    def _normalize_device_id(value: Any) -> str:
        return str(value or "").strip()

    @classmethod
    def _ensure_tv_device_id(cls, config: dict[str, Any] | None) -> str:
        device_id = cls._normalize_device_id((config or {}).get("device_id"))
        if device_id:
            return device_id
        raw = f"{time.time_ns()}:{cls.DRIVE_TYPE}"
        return hashlib.md5(raw.encode("utf-8")).hexdigest()

    @classmethod
    def _tv_req_sign(cls, method: str, pathname: str, device_id: str) -> tuple[str, str, str]:
        timestamp = str(int(time.time() * 1000))
        req_id = hashlib.md5(f"{device_id}{timestamp}".encode("utf-8")).hexdigest()
        token_raw = f"{method.upper()}&{pathname}&{timestamp}&{cls.TV_SIGN_KEY}"
        token = hashlib.sha256(token_raw.encode("utf-8")).hexdigest()
        return timestamp, token, req_id

    @classmethod
    def _tv_base_query(cls, *, device_id: str, access_token: str = "") -> dict[str, str]:
        return {
            "req_id": hashlib.md5(f"{device_id}{int(time.time() * 1000)}".encode("utf-8")).hexdigest(),
            "access_token": access_token,
            "app_ver": cls.TV_APP_VER,
            "device_id": device_id,
            "device_brand": cls.TV_DEVICE_BRAND,
            "platform": cls.TV_PLATFORM,
            "device_name": cls.TV_DEVICE_NAME,
            "device_model": cls.TV_DEVICE_MODEL,
            "build_device": cls.TV_BUILD_DEVICE,
            "build_product": cls.TV_BUILD_PRODUCT,
            "device_gpu": cls.TV_DEVICE_GPU,
            "activity_rect": cls.TV_ACTIVITY_RECT,
            "channel": cls.TV_CHANNEL,
        }

    @classmethod
    def _normalize_quark_quality(cls, raw: str | None) -> str:
        text = str(raw or "").strip().lower()
        return cls._QUARK_QUALITY_ALIASES.get(text, "")

    @staticmethod
    def is_plf_invalid_error(exc_or_payload: Any) -> bool:
        if isinstance(exc_or_payload, AlibabaPlfInvalidError):
            return True
        text = str(exc_or_payload or "").lower()
        return "plf_invalid" in text or "platform_invalid" in text

    def _can_use_tv_download(self) -> bool:
        return bool(
            str(getattr(self, "refresh_token", "") or "").strip()
            or str(getattr(self, "access_token", "") or "").strip()
        )

    def _ensure_tv_access_token(
        self,
        *,
        force_refresh: bool = False,
        failed_access_token: str = "",
    ) -> tuple[str, str]:
        device_id = self._ensure_tv_device_id(self.config)
        if force_refresh or not str(getattr(self, "access_token", "") or "").strip():
            if not str(getattr(self, "refresh_token", "") or "").strip():
                raise RuntimeError(f"{self.TV_DRIVE_LABEL} TV API 缺少 refresh_token，请先完成 TV 扫码登录")
            expected_old = failed_access_token if force_refresh else ""
            self._refresh_tv_token_once(expected_old_access_token=expected_old)
        tok = str(getattr(self, "access_token", "") or "").strip()
        if not tok:
            raise RuntimeError(f"{self.TV_DRIVE_LABEL} TV access_token 获取失败")
        return device_id, tok

    def _tv_file_api_with_refresh(self, *, method_param: str, fid: str) -> Dict[str, Any]:
        """调用夸克/UC TV OpenAPI `/file`（`method=download` 或 `method=streaming`），支持令牌续期与 `plf_invalid` 识别。"""
        device_id, access_token = self._ensure_tv_access_token(force_refresh=False)
        tv_sess = getattr(self, "_session", None)
        try:
            payload = self._tv_api_request(
                "GET",
                "/file",
                device_id=device_id,
                access_token=access_token,
                params={"method": method_param, "fid": fid},
                session=tv_sess,
            )
            if self.is_plf_invalid_error(payload):
                raise AlibabaPlfInvalidError(f"{self.TV_DRIVE_LABEL} TV API 返回 plf_invalid（method={method_param}）")
            return payload
        except Exception as first_exc:
            if self.is_plf_invalid_error(first_exc):
                raise AlibabaPlfInvalidError(str(first_exc)) from first_exc
            msg = str(first_exc).lower()
            is_auth_err = any(
                k in msg
                for k in (
                    "401", "token", "expired", "auth", "login", "invalid",
                    "40001", "40002", "40100", "410002", "未登录", "令牌", "失效", "过期", "鉴权",
                )
            )
            if not is_auth_err or not str(getattr(self, "refresh_token", "") or "").strip():
                raise
            logger.info("[%s-tv] /file?method=%s 令牌疑似过期，自动续期重试: %s", self.TV_DRIVE_LABEL, method_param, first_exc)
            device_id, access_token = self._ensure_tv_access_token(
                force_refresh=True,
                failed_access_token=access_token,
            )
            payload = self._tv_api_request(
                "GET",
                "/file",
                device_id=device_id,
                access_token=access_token,
                params={"method": method_param, "fid": fid},
                session=tv_sess,
            )
            if self.is_plf_invalid_error(payload):
                raise AlibabaPlfInvalidError(f"{self.TV_DRIVE_LABEL} TV API 重试后仍返回 plf_invalid")
            return payload

    def tv_get_download_info(self, file_id: str) -> Dict[str, Any]:
        """通过夸克/UC TV OpenAPI (`GET /file?method=download&fid=...`) 获取无 Cookie 绑定真 302 直链。"""
        fid = str(file_id or "").strip()
        if not fid:
            raise RuntimeError("file_id 不能为空")
        payload = self._tv_file_api_with_refresh(method_param="download", fid=fid)
        data = payload.get("data")
        entry: Dict[str, Any] = {}
        if isinstance(data, dict):
            if isinstance(data.get("list"), list) and data["list"]:
                entry = data["list"][0] if isinstance(data["list"][0], dict) else {}
            else:
                entry = data
        elif isinstance(data, list) and data and isinstance(data[0], dict):
            entry = data[0]
        else:
            entry = payload if isinstance(payload, dict) else {}
        dl_url = str(entry.get("download_url") or entry.get("url") or payload.get("download_url") or "").strip()
        if not dl_url:
            raise RuntimeError(f"{self.TV_DRIVE_LABEL} TV API 未返回有效 download_url（fid={fid}）")
        unescape = getattr(self, "_unescape_file_name", lambda x: str(x or ""))
        return {
            "fid": fid,
            "url": dl_url,
            "file_name": unescape(entry.get("file_name") or entry.get("name") or ""),
            "size": int(entry.get("size") or 0),
            "headers": {},
            "mode": "redirect",
            "api_source": "tv",
        }

    def tv_get_streaming_info(
        self,
        file_id: str,
        quality: str = "super",
        *,
        m3u8_policy: str = "auto",
        requested_ext: str = "",
        allow_raw_fallback: bool = True,
    ) -> Dict[str, Any]:
        """通过夸克/UC TV OpenAPI (`GET /file?method=streaming&fid=...`) 获取多码率 4K/MP4 或 HLS(m3u8) 真 302 直链。

        [GAP-05] 支持 `m3u8_policy` (`auto` / `allow` / `fallback_raw`)：
        - `fallback_raw`：遇到 `.m3u8` 时自动回退 `tv_get_download_info(fid)` 获取原画渐进式直链；
        - `auto`：当 `requested_ext` 为渐进式容器（如 `.mkv`/`.mp4`）且选中流为 `.m3u8` 时优先选非 m3u8 同级流，否则回退 `tv_get_download_info(fid)`；
        - `allow`：始终允许返回 `.m3u8` 流。
        """
        fid = str(file_id or "").strip()
        if not fid:
            raise RuntimeError("file_id 不能为空")
        want_q = self._normalize_quark_quality(quality) or "super"
        policy = normalize_m3u8_policy(m3u8_policy or self.config.get("quark_m3u8_policy") or os.getenv("QUARK_M3U8_POLICY"))
        req_ext = str(requested_ext or "").strip().lower()
        if req_ext and not req_ext.startswith("."):
            req_ext = "." + req_ext

        payload = self._tv_file_api_with_refresh(method_param="streaming", fid=fid)
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload

        candidates: Dict[str, Dict[str, Any]] = {}
        non_m3u8_candidates: Dict[str, Dict[str, Any]] = {}
        raw_videos = []
        if isinstance(data, dict):
            for key in ("video_info", "video_list", "streams", "list"):
                val = data.get(key)
                if isinstance(val, list) and val:
                    raw_videos = val
                    break
        for item in raw_videos:
            if not isinstance(item, dict):
                continue
            vinfo = item.get("video_info") if isinstance(item.get("video_info"), dict) else item
            stream_url = str(vinfo.get("url") or item.get("url") or "").strip()
            if not stream_url:
                continue
            raw_res = str(
                item.get("resolution") or item.get("resolution_name") or item.get("quality") or vinfo.get("resolution") or ""
            ).strip().lower()
            canon = self._normalize_quark_quality(raw_res)
            width = int(vinfo.get("width") or item.get("width") or 0)
            height = int(vinfo.get("height") or item.get("height") or 0)
            if not canon:
                canon = "4k" if width >= 2560 else ("super" if width >= 1200 else ("high" if width >= 800 else "low"))
            fmt = str(vinfo.get("format") or item.get("format") or ("m3u8" if ".m3u8" in stream_url.lower() else "mp4")).lower()
            is_hls = fmt == "m3u8" or ".m3u8" in stream_url.lower()
            rec = {
                "url": stream_url,
                "quality": canon,
                "format": fmt,
                "is_m3u8": is_hls,
                "width": width,
                "height": height,
                "size": int(vinfo.get("size") or item.get("size") or 0),
                "bitrate": int(vinfo.get("bitrate") or item.get("bitrate") or 0),
            }
            if canon not in candidates:
                candidates[canon] = rec
            if not is_hls and canon not in non_m3u8_candidates:
                non_m3u8_candidates[canon] = rec

        if not candidates:
            raise RuntimeError(f"{self.TV_DRIVE_LABEL} TV streaming 接口未返回可用转码/直连流（fid={fid}）")

        order = self._QUARK_QUALITY_FALLBACK.get(want_q, ("super", "high", "low", "4k"))
        chosen: Dict[str, Any] | None = None
        for q_try in order:
            if q_try in candidates:
                chosen = candidates[q_try]
                break
        if chosen is None:
            chosen = next(iter(candidates.values()))

        # GAP-05: m3u8 policy enforcement
        need_avoid_m3u8 = bool(chosen.get("is_m3u8")) and (
            policy == "fallback_raw" or (policy == "auto" and req_ext in _PROGRESSIVE_VIDEO_EXTS)
        )
        if need_avoid_m3u8:
            # Prefer a non-m3u8 progressive stream if available
            alt = next((non_m3u8_candidates[q_try] for q_try in order if q_try in non_m3u8_candidates), None)
            if alt is not None:
                chosen = alt
            else:
                # Fall back to tv_get_download_info (raw progressive direct link)
                raw_dl = self.tv_get_download_info(fid)
                raw_dl["quality"] = "fallback-raw"
                raw_dl["m3u8_fallback_applied"] = True
                return raw_dl

        # 画质底线守卫：请求 4K/1080p(super) 且允许回退原画时，若云端转码最高只提供标清/低清档
        # （无 4k/super，或实际宽度 < 1200px 如 960x402 糊片），禁止静默喂糊片，自动回退原画真 302。
        if allow_raw_fallback and want_q in {"4k", "super"}:
            chosen_w = int(chosen.get("width") or 0)
            chosen_h = int(chosen.get("height") or 0)
            below_hd_tier = chosen["quality"] not in {"4k", "super"}
            below_hd_pixels = chosen_w > 0 and chosen_w < 1200
            if below_hd_tier or below_hd_pixels:
                try:
                    raw_dl = self.tv_get_download_info(fid)
                    raw_dl["quality"] = "fallback-raw"
                    raw_dl["low_res_fallback_applied"] = True
                    logger.warning(
                        "[%s] TV 转码仅提供 %s（%dx%d），低于目标画质 %s，自动回退原画直链（fid=%s）",
                        self.TV_DRIVE_LABEL,
                        chosen["quality"],
                        chosen_w,
                        chosen_h,
                        want_q,
                        fid,
                    )
                    return raw_dl
                except Exception as raw_exc:
                    logger.warning(
                        "[%s] 低清转码回退原画直链失败，降级返回当前转码流 fid=%s err=%s",
                        self.TV_DRIVE_LABEL,
                        fid,
                        raw_exc,
                    )

        unescape = getattr(self, "_unescape_file_name", lambda x: str(x or ""))
        return {
            "fid": fid,
            "url": chosen["url"],
            "file_name": unescape((data or {}).get("file_name") or ""),
            "size": int(chosen.get("size") or 0),
            "headers": {},
            "mode": "redirect",
            "api_source": "tv_streaming",
            "quality": chosen["quality"],
            "format": chosen["format"],
            "is_streaming_link": bool(chosen.get("is_m3u8")),
            "available_qualities": list(candidates.keys()),
        }

    def _web_share_query_params(self) -> Dict[str, str]:
        pr = "UCBrowser" if str(getattr(self, "DRIVE_TYPE", "") or "").lower() == "uc" else "ucpro"
        return {"pr": pr, "fr": "pc", "uc_param_str": ""}

    def _web_share_base_url(self) -> str:
        return "https://drive.uc.cn" if str(getattr(self, "DRIVE_TYPE", "") or "").lower() == "uc" else "https://pan.quark.cn"

    def create_share(
        self,
        fids: List[str],
        *,
        expire_days: int = 1,
        password: str = "",
        on_share_id=None,
    ) -> Dict[str, Any]:
        """夸克 / UC 统一短效加密临时分享创建（/1/clouddrive/share + /task + /share/password）。"""
        clean_fids = [str(x or "").strip() for x in (fids or []) if str(x or "").strip()]
        if not clean_fids:
            raise ValueError(f"{self.DRIVE_TYPE} create_share requires non-empty fids")
        alphabet = string.ascii_lowercase + string.digits
        passcode = str(password or "").strip()[:8] or "".join(secrets.choice(alphabet) for _ in range(4))
        days = max(1, min(7, int(expire_days or 1)))
        expired_type = 2 if days <= 1 else 3  # 2=1天, 3=7天（严禁长期外链）
        params = self._web_share_query_params()
        base_api = str(getattr(self, "BASE_URL", "") or "").rstrip("/")
        resp = self._send_request(
            "POST",
            f"{base_api}/1/clouddrive/share",
            params=params, idempotent=False,
            json={
                "fid_list": clean_fids,
                "title": f"play_{clean_fids[0][:8]}",
                "url_type": 2,
                "expired_type": expired_type,
                "passcode": passcode,
            },
        )
        body = resp.json() if hasattr(resp, "json") else {}
        if not isinstance(body, dict) or getattr(resp, "status_code", 200) >= 500:
            raise RuntimeError("share receipt uncertain")
        if body.get("code") not in (0, None) or body.get("status") not in (200, None):
            from .drive_share_ops import ShareRejected
            raise ShareRejected(f"{self.DRIVE_TYPE} 创建临时分享被拒绝")
        data = body.get("data") if isinstance(body.get("data"), dict) else {}
        share_id = str(data.get("share_id") or "").strip()
        task_id = str(data.get("task_id") or "").strip()
        if not share_id and task_id:
            for retry_idx in range(20):
                t_resp = self._send_request(
                    "GET",
                    f"{base_api}/1/clouddrive/task",
                    params={**params, "task_id": task_id, "retry_index": str(retry_idx)},
                )
                t_body = t_resp.json() if hasattr(t_resp, "json") else {}
                t_data = t_body.get("data") if isinstance(t_body, dict) and isinstance(t_body.get("data"), dict) else {}
                share_id = str(t_data.get("share_id") or "").strip()
                if share_id or int(t_data.get("status") or 0) in (2, -1, 3):
                    break
                time.sleep(0.25)
        if not share_id:
            raise RuntimeError(f"{self.DRIVE_TYPE} 创建临时分享未返回 share_id: {body}")
        if on_share_id is not None:
            on_share_id(share_id)
        p_resp = self._send_request(
            "POST",
            f"{base_api}/1/clouddrive/share/password",
            params=params,
            json={"share_id": share_id},
        )
        p_body = p_resp.json() if hasattr(p_resp, "json") else {}
        p_data = p_body.get("data") if isinstance(p_body, dict) and isinstance(p_body.get("data"), dict) else {}
        pwd_id = str(p_data.get("pwd_id") or share_id).strip()
        share_url = str(p_data.get("share_url") or f"{self._web_share_base_url()}/s/{pwd_id}").strip()
        final_code = str(p_data.get("passcode") or passcode).strip()
        return {
            "code": 0,
            "message": "success",
            "data": {
                "share_id": share_id,
                "pwd_id": pwd_id,
                "share_url": share_url,
                "password": final_code,
            },
        }

    def delete_share(self, share_id: str) -> Dict[str, Any]:
        """夸克 / UC 统一撤销临时分享（/1/clouddrive/share/delete）。"""
        sid = str(share_id or "").strip()
        if not sid:
            raise ValueError("empty share_id")
        base_api = str(getattr(self, "BASE_URL", "") or "").rstrip("/")
        resp = self._send_request(
            "POST",
            f"{base_api}/1/clouddrive/share/delete",
            params=self._web_share_query_params(),
            json={"share_ids": [sid]},
        )
        body = resp.json() if hasattr(resp, "json") else {}
        data = body.get("data") if isinstance(body, dict) else None
        flags = [obj[key] for obj in (body, data) if isinstance(obj, dict)
                 for key in ("success", "deleted", "ok", "state") if key in obj]
        if (not isinstance(body, dict) or getattr(resp, "status_code", 200) != 200
                or body.get("status", 200) not in (200, "200") or body.get("code") not in (None, 0, "0")
                or any(v is not True for v in flags) or data is False
                or not (flags or body.get("code") in (0, "0"))):
            raise RuntimeError(f"{self.DRIVE_TYPE} 撤销临时分享失败")
        return {"code": 0, "message": "success", "data": {"share_id": sid, "deleted": True}}

    @classmethod
    def _maybe_start_tv_qrcode(
        cls,
        config: Dict[str, Any] | None,
        client_type: str | None,
    ) -> Dict[str, Any] | None:
        """v3.3.0: 夸克 / UC 统一 TV 扫码分流（client_type='tv' 时复用既有 start_tv_qrcode_auth，零增肥子类）。"""
        if str(client_type or "").strip().lower() != "tv":
            return None
        resp = cls.start_tv_qrcode_auth(config)
        if not isinstance(resp, dict) or not resp.get("success"):
            return resp
        data = dict(resp.get("data") or {})
        proxy_url = str((config or {}).get("proxy_url") or "").strip() or None
        qr_img = str(data.get("qrcode_image") or data.get("qrcode_url") or "")
        data["qrcode_image"] = qr_img
        data["qrcode_url"] = qr_img
        data["auth_mode"] = "tv"
        data["client_type"] = "tv"
        data.setdefault("message", f"请使用手机{cls.TV_DRIVE_LABEL} App 扫描 TV 二维码（确认后自动填入 TV 令牌，不影响已有网页 Cookie）")
        data["_session_meta"] = {
            "auth_channel": "tv",
            "device_id": str(data.get("device_id") or ""),
            "query_token": str(data.get("query_token") or ""),
            "proxy_url": proxy_url or "",
        }
        return {"success": True, "data": data}

    @classmethod
    def _maybe_poll_tv_qrcode(cls, session_meta: Dict[str, Any] | None) -> Dict[str, Any] | None:
        """v3.3.0: 夸克 / UC 统一 TV 扫码轮询；确认后仅回写 TV 令牌字段，绝不覆写/清空已有网页 Cookie。"""
        meta = dict(session_meta or {})
        if str(meta.get("auth_channel") or "").strip().lower() != "tv":
            return None
        resp = cls.poll_tv_qrcode_auth(meta)
        if not isinstance(resp, dict) or not resp.get("success"):
            return resp
        data = dict(resp.get("data") or {})
        status = str(data.get("status") or "").strip().upper()
        if status == "CONFIRMED":
            patch: Dict[str, Any] = {}
            if str(data.get("refresh_token") or "").strip():
                patch["refresh_token"] = str(data["refresh_token"]).strip()
            if str(data.get("device_id") or "").strip():
                patch["device_id"] = str(data["device_id"]).strip()
            if str(data.get("query_token") or "").strip():
                patch["query_token"] = str(data["query_token"]).strip()
            data["config_patch"] = patch
            data["client_type"] = "tv"
            data["message"] = f"{cls.TV_DRIVE_LABEL} TV 令牌已获取（已保留原有网页 Cookie）"
        return {"success": True, "data": data}
