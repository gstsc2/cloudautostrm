"""Reverse-proxy entries and forwarding trust for runtime snapshots."""
import json
import logging
import os
from typing import Any

from app.core.settings import settings

logger = logging.getLogger(__name__)


def trusted_proxies_config():
    from app.core.settings import Settings

    env_trusted = os.getenv("TRUSTED_PROXIES")
    configured = str(getattr(settings, "trusted_proxies", "") or "").strip()
    trusted_raw = env_trusted.strip() if env_trusted is not None else configured
    trusted_proxies_explicit = bool(trusted_raw) and (
        env_trusted is not None or "trusted_proxies" in getattr(settings, "model_fields_set", ())
        or configured != Settings.model_fields["trusted_proxies"].default
    )
    trusted_raw = trusted_raw or "127.0.0.0/8,::1/128"
    trusted_proxies = [c.strip() for c in trusted_raw.split(",") if c.strip()]
    return trusted_proxies, trusted_proxies_explicit


def _is_reverse_proxy_env_disabled() -> bool:
    raw = str(os.getenv("REVERSE_PROXY_302_ENABLED") or "auto").strip().lower()
    return raw in {"0", "false", "no", "off"}


def _parse_snapshot_strm_path_map(raw_spm: Any) -> dict[str, str]:
    """统一复用 media_post.refresh.parse_strm_path_map（兼容 => / -> / : / = 与 # 注释）。"""
    from app.services.media_post.refresh import parse_strm_path_map

    out: dict[str, str] = {}
    if isinstance(raw_spm, dict):
        return {str(k).strip(): str(v).strip() for k, v in raw_spm.items() if str(k).strip() and str(v).strip()}
    for src, dst in parse_strm_path_map(raw_spm):
        out[src] = dst
    if isinstance(raw_spm, str) and raw_spm.strip():
        for ln in raw_spm.replace("\r\n", "\n").splitlines():
            line = ln.strip()
            if not line or line.startswith("#") or "=>" in line or "->" in line:
                continue
            if "=" in line:
                k, v = line.split("=", 1)
                ks, vs = k.strip().rstrip("/"), v.strip().rstrip("/")
                if ks and vs and ks not in out:
                    out[ks] = vs
    return out


def _build_snapshot_proxy_targets(setting_row: Any, strm_root: str) -> list[dict[str, Any]]:
    from app.services.dl302_settings import parse_proxy_targets_json

    if _is_reverse_proxy_env_disabled() or not setting_row or not setting_row.proxy_targets_json:
        return []
    raw_by_id: dict[str, dict[str, Any]] = {}
    try:
        raw_list = json.loads(setting_row.proxy_targets_json)
        if isinstance(raw_list, list):
            for entry in raw_list:
                if isinstance(entry, dict) and str(entry.get("id") or "").strip():
                    raw_by_id[str(entry.get("id")).strip()] = entry
    except Exception as exc:
        logger.debug("build_runtime_snapshot raw proxy_targets_json inspect failed: %s", exc)

    out: list[dict[str, Any]] = []
    for item in parse_proxy_targets_json(setting_row.proxy_targets_json):
        tid = str(item.get("id") or "")
        raw_extra = raw_by_id.get(tid) or {}
        raw_fp = raw_extra.get("strm_first_play_guard")
        if isinstance(raw_fp, str):
            fp_guard = raw_fp.strip().lower() in {"1", "true", "yes", "on"}
        else:
            fp_guard = bool(raw_fp)
        out.append({
            "id": tid,
            "ws_insecure_skip_verify": item["ws_insecure_skip_verify"],
            "media_account_id": item["media_account_id"],
            "media_drive_type": item["media_drive_type"],
            "name": str(item.get("name") or ""),
            "type": str(item.get("type") or "generic").lower(),
            "target_url": str(item.get("target_url") or ""),
            "listen_addr": str(item.get("listen_addr") or ""),
            "listen_port": int(raw_extra.get("listen_port") or 0),
            "enabled": bool(item.get("enabled", True)),
            "rewrite_playback_info": bool(item.get("rewrite_playback_info", True)),
            "path_offset": max(0, int(item.get("path_offset") or 0)),
            "bypass_intranet": bool(item.get("bypass_intranet", False)),
            "bypass_cidrs": list(item.get("bypass_cidrs") or []),
            "block_download_endpoints": bool(item.get("block_download_endpoints", False)),
            "strm_first_play_guard": fp_guard,
            "strm_path_map": _parse_snapshot_strm_path_map(item.get("strm_path_map")),
            "strm_root_dir": str(raw_extra.get("strm_root_dir") or strm_root),
        })
    return out
