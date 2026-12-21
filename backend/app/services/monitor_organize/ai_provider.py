"""AI 兜底识别（OpenAI 兼容 chat/completions）。

配置来源（按优先级，DB > env > 默认）：
1. 数据库 Web 配置（`system_configs.config_key = "ai_provider"`，经 Fernet 透明加密落库）；
2. 环境变量（`MONITOR_AI_ENABLED` / `MONITOR_AI_BASE_URL` / `MONITOR_AI_MODEL` / `MONITOR_AI_API_KEY` / `MONITOR_AI_API_KEY_ENV`）；
3. app settings 同名属性 → 内置默认值。

设计原则：AI 是「可选增强」，任何失败（未配置、网关 503、返回不是合法 JSON）都必须
静默降级——只记日志，不影响规则阶或 TMDB 阶的识别结果。
"""

from __future__ import annotations

from app.services import pro_engine_bridge as _pro

from dataclasses import dataclass
from datetime import datetime
import json
import logging
import math
import os
import re
import threading
import time
from typing import Any
from urllib.parse import urlparse

import requests
from sqlalchemy.orm import Session

from app.core.net_safety import (
    humanize_adapter_error,
    is_same_origin,
    mask_secrets,
    safe_read_bounded_response,
    scrub_sensitive_text,
    validate_outbound_url,
)
from app.core.outbound import build_proxies
from app.core.settings import settings
from app.db.session import worker_read_session
from app.services.outbound_probe_coordinator import outbound_probe_coordinator
from app.services.system_config_store import read_config_raw, write_config_raw

logger = logging.getLogger(__name__)

MONITOR_AI_CONFIG_KEY = "ai_provider"
_LEGACY_AI_CONFIG_KEYS = ("monitor_ai",)

DEFAULT_PROVIDER_PRESET = "custom"
DEFAULT_BASE_URL = "https://api.openai.com/v1"
DEFAULT_MODEL = "gpt-4o-mini"
DEFAULT_API_KEY_ENV = "ABV_API_KEY"
DEFAULT_TIMEOUT = 60.0
DEFAULT_MIN_CONFIDENCE = 0.6
DEFAULT_MAX_CANDIDATES = 5
DEFAULT_MAX_TOKENS = 400

_JSON_BLOCK_RE = re.compile(r"\{.*\}", re.S)

# v3.5.0 (F-07): AI 熔断器统一接入 OutboundProbeCoordinator（带 120s 自动冷却 TTL，在诊断与健康探针可见）
_AI_PROBE_SOURCE_KEY = "ai_provider"
_AI_CIRCUIT_THRESHOLD = 3
_AI_CIRCUIT_COOLDOWN_SECONDS = 120.0
_AI_MAX_RESPONSE_BYTES = 4 * 1024 * 1024
_AI_CIRCUIT_LOCK = threading.Lock()
_AI_CONSECUTIVE_FAILURES = 0
_AI_CIRCUIT_OPEN = False

# 1x1 透明 PNG（67 字节）用于主动探测视觉模型是否真正支持 image_url 输入
_TINY_PNG_DATA_URI = (
    "data:image/png;base64,"
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="
)

# 已知主流纯文本模型前缀（静态快速预判，最终仍以真实网关探针/返回为准）
_KNOWN_TEXT_ONLY_MODEL_TOKENS = (
    "deepseek-chat",
    "deepseek-reasoner",
    "deepseek-r1",
    "deepseek-v3",
    "qwen-turbo",
    "qwen-plus",
    "qwen-max",
    "qwen2.5-72b-instruct",
    "qwen2.5-32b-instruct",
    "qwen3-32b",
    "qwen3-235b",
    "glm-4-air",
    "glm-4-flash",
    "kimi-k2",
    "moonshot-v1",
)

_VISION_UNSUPPORTED_ERR_MARKERS = (
    "image_url",
    "does not support image",
    "doesn't support image",
    "not support vision",
    "does not support vision",
    "multimodal",
    "unsupported content type",
    "invalid content type",
    "expected a string",
    "cannot read image",
    "vision is not",
    "not a vision model",
    "不支持图片",
    "不支持图像",
    "不支持视觉",
)

_VISION_REFUSAL_TEXT_MARKERS = (
    "无法查看图片",
    "不能查看图片",
    "无法识别图片",
    "不支持看图",
    "看不到图片",
    "cannot view images",
    "can't view images",
    "unable to view images",
    "do not have the ability to view images",
    "don't have the ability to view images",
    "cannot see images",
    "i am a text-only",
)


def reset_ai_circuit_breaker() -> None:
    """重置 AI 熔断状态（保存新 AI 配置或连通测试成功时调用）。"""
    global _AI_CONSECUTIVE_FAILURES, _AI_CIRCUIT_OPEN
    with _AI_CIRCUIT_LOCK:
        _AI_CONSECUTIVE_FAILURES = 0
        _AI_CIRCUIT_OPEN = False
    outbound_probe_coordinator.reset_source(_AI_PROBE_SOURCE_KEY)


def is_ai_circuit_open() -> bool:
    is_open, _rem, _reason = outbound_probe_coordinator.is_open(_AI_PROBE_SOURCE_KEY)
    with _AI_CIRCUIT_LOCK:
        global _AI_CIRCUIT_OPEN
        _AI_CIRCUIT_OPEN = bool(is_open)
    return bool(is_open)


def _record_ai_result(ok: bool, *, status_code: int | None = None, error: str = "") -> None:
    global _AI_CONSECUTIVE_FAILURES, _AI_CIRCUIT_OPEN
    if ok:
        outbound_probe_coordinator.record_success(_AI_PROBE_SOURCE_KEY)
        with _AI_CIRCUIT_LOCK:
            _AI_CONSECUTIVE_FAILURES = 0
            _AI_CIRCUIT_OPEN = False
        return
    # 400/401/403/404/422 属于参数/审核/鉴权/模型配置问题，免计网络熔断，也不洗白已有失败计数
    if status_code is not None and int(status_code) in (400, 401, 403, 404, 422):
        return
    was_open, _rem, _reason = outbound_probe_coordinator.is_open(_AI_PROBE_SOURCE_KEY)
    safe_err = scrub_sensitive_text(mask_secrets(str(error or "")), max_len=240)
    outbound_probe_coordinator.record_failure(
        _AI_PROBE_SOURCE_KEY,
        error=safe_err or "AI 接口调用失败",
        status_code=int(status_code) if status_code else None,
        cooldown_seconds=_AI_CIRCUIT_COOLDOWN_SECONDS,
        failure_threshold=_AI_CIRCUIT_THRESHOLD,
    )
    now_open, _rem2, _reason2 = outbound_probe_coordinator.is_open(_AI_PROBE_SOURCE_KEY)
    st = outbound_probe_coordinator.get_source_status(_AI_PROBE_SOURCE_KEY)
    fail_cnt = int(st.get("consecutive_failures") or 0)
    with _AI_CIRCUIT_LOCK:
        _AI_CONSECUTIVE_FAILURES = fail_cnt
        _AI_CIRCUIT_OPEN = bool(now_open)
    if now_open and not was_open:
        logger.warning("AI 兜底连续失败 %d 次，已触发熔断冷却（%.0f 秒，规则与 TMDB 识别继续不受影响）", fail_cnt, _AI_CIRCUIT_COOLDOWN_SECONDS)


def is_known_text_only_model(model: str | None) -> bool:
    low = str(model or "").strip().lower()
    if not low:
        return False
    if any(tok in low for tok in ("vl", "vision", "4o", "4.1", "gemini", "claude-3", "claude-4", "gpt-5", "qvq", "glm-4v")):
        return False
    return any(tok in low for tok in _KNOWN_TEXT_ONLY_MODEL_TOKENS)


def is_vision_unsupported_error(err_text: str) -> bool:
    low = str(err_text or "").lower()
    return any(m in low for m in _VISION_UNSUPPORTED_ERR_MARKERS)


def is_vision_refusal_reply(reply_text: str) -> bool:
    low = str(reply_text or "").lower()
    return any(m in low for m in _VISION_REFUSAL_TEXT_MARKERS)


def probe_vision_capability(config: AIConfig) -> tuple[str, str]:
    """向视觉模型发送 1x1 PNG 轻量探针，返回 (vision_capable, note)。"""
    target_model = config.effective_vision_model
    if not target_model or not config.api_key:
        return "unknown", ""
    try:
        base_url = _validate_ai_url(config.base_url)
    except ValueError as exc:
        logger.debug("vision probe skipped invalid base_url: %s", exc)
        return "unknown", ""

    probe_messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": '这是一张 1x1 测试图。如果你能接收图像输入，请仅回复 JSON {"vision":true}'},
                {"type": "image_url", "image_url": {"url": _TINY_PNG_DATA_URI}},
            ],
        }
    ]
    body, err, meta = post_openai_compatible(
        base_url=base_url,
        api_key=config.api_key,
        model=target_model,
        messages=probe_messages,
        timeout=min(float(config.timeout or 15.0), 15.0),
        temperature=0.0,
        max_tokens=24,
        use_response_format=False,
    )
    if body is None:
        status_code = meta.get("status_code")
        if status_code in (400, 422) or is_vision_unsupported_error(err):
            return "unsupported", f"模型 {target_model} 仅支持文本（不支持看图：{err[:80]}）"
        if is_known_text_only_model(target_model):
            return "unsupported", f"模型 {target_model} 为纯文本模型，不支持看图"
        return "unknown", f"视觉能力探测未完成（{err[:80]}）"

    reply = str(((body.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
    if is_vision_refusal_reply(reply):
        return "unsupported", f"模型 {target_model} 明确声明无法识别图像"
    return "supported", f"模型 {target_model} 支持看图识片"


def normalize_base_url(raw: str | None) -> str:
    """规范化 OpenAI 兼容网关地址：去掉尾斜杠，并容忍用户误贴 `/chat/completions`、`/responses` 或 `/messages` 后缀。"""
    text = str(raw or "").strip().rstrip("/")
    low = text.lower()
    for suffix in ("/chat/completions", "/responses", "/messages"):
        if low.endswith(suffix):
            text = text[: -len(suffix)].rstrip("/")
            break
    return text


def _is_opencode_url(base_url: str) -> bool:
    low = str(base_url or "").lower()
    return "opencode.ai" in low


def _default_opencode_session_id(base_url: str, model: str = "") -> str:
    import hashlib

    seed = f"{str(base_url or '').strip().lower()}|{str(model or '').strip().lower()}"
    digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:12]
    return f"cloudautostrm-{digest}"


def _apply_opencode_headers(
    headers: dict[str, str],
    *,
    base_url: str,
    model: str = "",
    session_id: str | None = None,
) -> None:
    """OpenCode Go (`https://opencode.ai/zen/go/v1`) 强制要求稳定 `x-opencode-session` 会话头与客户端标识，缺省将报 400 MissingSessionID。"""
    sid = str(session_id or "").strip() or _default_opencode_session_id(base_url, model)
    headers.setdefault("x-opencode-session", sid)
    headers.setdefault("x-opencode-client", "cloudautostrm")
    headers.setdefault("User-Agent", "opencode/1.20.0")


_UNSET_PROXIES: Any = object()

def _proxy_resolves_dns_remotely(url: str, proxies: dict[str, str] | None) -> bool:
    selected = requests.utils.select_proxy(url, proxies or {})
    return (urlparse(str(selected or "").strip()).scheme or "").lower() in ("http", "https", "socks5h", "socks4a")

def _resolve_ai_proxies(target_url: str | None, *, db: Session | None = None) -> dict[str, str] | None:
    if not target_url:
        return None
    if db is not None:
        try:
            return build_proxies("ai", target_url=target_url, db=db)
        except TypeError as exc:
            if "db" not in str(exc) and "keyword" not in str(exc):
                raise
    return build_proxies("ai", target_url=target_url)

def validate_base_url(raw: str | None, *, proxies: dict[str, str] | None = _UNSET_PROXIES, resolve_dns: bool | None = None) -> str:
    """校验并规范化 base_url：必须为合法 http(s):// 地址，并阻断云元数据/回环/高危管理端口。"""
    url = normalize_base_url(raw)
    if not url or not (url.startswith("http://") or url.startswith("https://")):
        raise ValueError("接口地址（base_url）必须以 http:// 或 https:// 开头")
    eff_proxies = _resolve_ai_proxies(url) if proxies is _UNSET_PROXIES else proxies
    eff_resolve = bool(resolve_dns) if resolve_dns is not None else (False if _proxy_resolves_dns_remotely(url, eff_proxies) else None)
    validate_outbound_url(url, resolve_dns=eff_resolve)
    return url

def _validate_ai_url(raw: str | None, *, db: Session | None = None) -> str:
    proxies = _resolve_ai_proxies(normalize_base_url(raw), db=db)
    try:
        return validate_base_url(raw, proxies=proxies)
    except TypeError as exc:
        if "proxies" not in str(exc) and "keyword" not in str(exc):
            raise
        return validate_base_url(raw)


def mask_api_key(api_key: str | None) -> str:
    """前端展示用掩码（绝不回显明文密钥）。"""
    key = str(api_key or "").strip()
    if not key:
        return ""
    if len(key) <= 8:
        return "****"
    return f"{key[:4]}****{key[-4:]}"


def _is_masked_placeholder(raw: str) -> bool:
    """判断入参 api_key 是否为空串 / `***` / 脱敏掩码（均表示保持原值不变）。"""
    val = raw.strip()
    if not val:
        return True
    if val in ("***", "****") or set(val) == {"*"}:
        return True
    if "****" in val:
        return True
    return False


@dataclass(slots=True)
class AIConfig:
    """AI provider 的运行时配置。"""

    enabled: bool = False
    base_url: str = DEFAULT_BASE_URL
    model: str = DEFAULT_MODEL
    api_key: str = ""
    timeout: float = DEFAULT_TIMEOUT
    min_confidence: float = DEFAULT_MIN_CONFIDENCE
    max_candidates: int = DEFAULT_MAX_CANDIDATES
    extra_prompt: str = ""
    provider_preset: str = DEFAULT_PROVIDER_PRESET
    vision_model: str = ""
    vision_capable: str = "unknown"  # "unknown" | "supported" | "unsupported"
    source: str = "default"  # "db" | "env" | "default"
    api_key_source: str = "none"  # "db" | "env" | "none"
    updated_at: str | None = None
    updated_by: str | None = None

    @property
    def available(self) -> bool:
        """能不能真调：开关打开 + 三个必填项齐全。"""
        return bool(self.enabled and self.base_url and self.model and self.api_key)

    @property
    def effective_vision_model(self) -> str:
        return (self.vision_model or "").strip() or (self.model or "").strip()

    def describe(self) -> dict[str, Any]:
        """给前端/日志看的配置摘要（**不要**回显明文 api_key）。"""
        return {
            "enabled": self.enabled,
            "available": self.available,
            "source": self.source,
            "provider_preset": self.provider_preset,
            "base_url": self.base_url,
            "model": self.model,
            "vision_model": self.vision_model,
            "effective_vision_model": self.effective_vision_model,
            "vision_capable": self.vision_capable,
            "has_api_key": bool(self.api_key),
            "api_key_masked": mask_api_key(self.api_key),
            "api_key_source": self.api_key_source,
            "timeout": self.timeout,
            "min_confidence": self.min_confidence,
            "max_candidates": self.max_candidates,
            "extra_prompt": self.extra_prompt,
            "updated_at": self.updated_at,
            "updated_by": self.updated_by,
        }


def _pick(*, env_names: tuple[str, ...], attr_name: str, default: Any) -> Any:
    """先读环境变量，再读 settings 属性，最后用默认值。"""
    for name in env_names:
        raw = os.getenv(name)
        if raw is not None and str(raw).strip() != "":
            return raw.strip()
    value = getattr(settings, attr_name, None)
    if value is not None and str(value).strip() != "":
        return value
    return default


def _as_bool(raw: Any) -> bool:
    if isinstance(raw, bool):
        return raw
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


def _as_float(raw: Any, default: float, *, low: float, high: float) -> float:
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, val))


def _as_int(raw: Any, default: int, *, low: int, high: int) -> int:
    try:
        val = int(float(raw))
    except (TypeError, ValueError):
        return default
    return max(low, min(high, val))


def _load_env_api_key() -> str:
    direct = os.getenv("MONITOR_AI_API_KEY", "").strip()
    if direct:
        return direct
    api_key_env = str(
        _pick(env_names=("MONITOR_AI_API_KEY_ENV",), attr_name="monitor_ai_api_key_env", default=DEFAULT_API_KEY_ENV)
    )
    return os.getenv(api_key_env, "").strip()


def _load_env_ai_config() -> AIConfig:
    api_key = _load_env_api_key()
    env_touched = any(
        bool(os.getenv(k, "").strip())
        for k in (
            "MONITOR_AI_ENABLED",
            "MONITOR_AI_BASE_URL",
            "MONITOR_AI_MODEL",
            "MONITOR_AI_API_KEY",
            "MONITOR_AI_TIMEOUT",
            "MONITOR_AI_MIN_CONFIDENCE",
            "MONITOR_AI_MAX_CANDIDATES",
        )
    ) or bool(api_key)

    return AIConfig(
        enabled=_as_bool(_pick(env_names=("MONITOR_AI_ENABLED",), attr_name="monitor_ai_enabled", default="0")),
        base_url=normalize_base_url(
            str(_pick(env_names=("MONITOR_AI_BASE_URL",), attr_name="monitor_ai_base_url", default=DEFAULT_BASE_URL))
        ),
        model=str(_pick(env_names=("MONITOR_AI_MODEL",), attr_name="monitor_ai_model", default=DEFAULT_MODEL)).strip(),
        api_key=api_key,
        timeout=_as_float(
            _pick(env_names=("MONITOR_AI_TIMEOUT",), attr_name="monitor_ai_timeout", default=DEFAULT_TIMEOUT),
            DEFAULT_TIMEOUT,
            low=5.0,
            high=300.0,
        ),
        min_confidence=_as_float(
            _pick(
                env_names=("MONITOR_AI_MIN_CONFIDENCE",),
                attr_name="monitor_ai_min_confidence",
                default=DEFAULT_MIN_CONFIDENCE,
            ),
            DEFAULT_MIN_CONFIDENCE,
            low=0.0,
            high=1.0,
        ),
        max_candidates=_as_int(
            _pick(
                env_names=("MONITOR_AI_MAX_CANDIDATES",),
                attr_name="monitor_ai_max_candidates",
                default=DEFAULT_MAX_CANDIDATES,
            ),
            DEFAULT_MAX_CANDIDATES,
            low=1,
            high=20,
        ),
        extra_prompt="",
        provider_preset=DEFAULT_PROVIDER_PRESET,
        source="env" if env_touched else "default",
        api_key_source="env" if api_key else "none",
    )


def _read_db_raw(db: Session) -> dict[str, Any] | None:
    keys = (MONITOR_AI_CONFIG_KEY, *_LEGACY_AI_CONFIG_KEYS)
    for key in keys:
        try:
            data = read_config_raw(db, key)
        except Exception as exc:
            logger.debug("读取数据库 AI 配置失败（降级为环境变量）：%s", exc)
            return None
        if isinstance(data, dict) and data:
            return data
    return None


def load_ai_config(db: Session | None = None) -> AIConfig:
    """读取 AI 配置：优先级 DB > env > 默认值（立即生效，不依赖容器重启）。"""
    env_cfg = _load_env_ai_config()
    if db is None:
        return env_cfg

    with worker_read_session(db) as reader:
        raw = _read_db_raw(reader)
    if not raw:
        return env_cfg

    db_key = str(raw.get("api_key") or "").strip()
    if db_key:
        api_key = db_key
        api_key_source = "db"
    elif env_cfg.api_key:
        api_key = env_cfg.api_key
        api_key_source = "env"
    else:
        api_key = ""
        api_key_source = "none"

    base_url = normalize_base_url(str(raw.get("base_url") if "base_url" in raw else env_cfg.base_url))
    model = str(raw.get("model") if "model" in raw else env_cfg.model).strip()
    vision_model = str(raw.get("vision_model") or "").strip()
    vision_capable = str(raw.get("vision_capable") or "unknown").strip().lower()
    if vision_capable not in ("unknown", "supported", "unsupported"):
        vision_capable = "unknown"
    preset = str(raw.get("provider_preset") or DEFAULT_PROVIDER_PRESET).strip() or DEFAULT_PROVIDER_PRESET
    extra_prompt = str(raw.get("extra_prompt") or "").strip()

    return AIConfig(
        enabled=_as_bool(raw.get("enabled")) if "enabled" in raw else env_cfg.enabled,
        base_url=base_url or DEFAULT_BASE_URL,
        model=model or DEFAULT_MODEL,
        vision_model=vision_model,
        vision_capable=vision_capable,
        api_key=api_key,
        timeout=_as_float(raw.get("timeout", env_cfg.timeout), env_cfg.timeout, low=5.0, high=300.0),
        min_confidence=_as_float(
            raw.get("min_confidence", env_cfg.min_confidence), env_cfg.min_confidence, low=0.0, high=1.0
        ),
        max_candidates=_as_int(
            raw.get("max_candidates", env_cfg.max_candidates), env_cfg.max_candidates, low=1, high=20
        ),
        extra_prompt=extra_prompt,
        provider_preset=preset,
        source="db",
        api_key_source=api_key_source,
        updated_at=str(raw.get("updated_at") or "").strip() or None,
        updated_by=str(raw.get("updated_by") or "").strip() or None,
    )


def save_ai_config(db: Session, payload: dict[str, Any], *, updated_by: str | None = None) -> AIConfig:
    """将 Web 页面提交的 AI 兜底配置持久化到 system_configs['ai_provider']（自动 Fernet 加密落库）。"""
    parsed = read_config_raw(db, MONITOR_AI_CONFIG_KEY)
    if isinstance(parsed, dict):
        raw: dict[str, Any] = dict(parsed)
    else:
        # 兼容旧 key 迁移
        legacy_raw = _read_db_raw(db)
        raw = dict(legacy_raw) if isinstance(legacy_raw, dict) else {}

    if not raw:
        base = _load_env_ai_config()
        raw = {
            "enabled": base.enabled,
            "provider_preset": base.provider_preset,
            "base_url": base.base_url,
            "model": base.model,
            "timeout": base.timeout,
            "min_confidence": base.min_confidence,
            "max_candidates": base.max_candidates,
            "extra_prompt": base.extra_prompt,
        }

    if "enabled" in payload and payload["enabled"] is not None:
        raw["enabled"] = bool(payload["enabled"])
    if "provider_preset" in payload and payload["provider_preset"] is not None:
        raw["provider_preset"] = str(payload["provider_preset"]).strip() or DEFAULT_PROVIDER_PRESET
    old_base_url = str(raw.get("base_url") or "").strip()
    old_api_key = str(raw.get("api_key") or "").strip()
    if "base_url" in payload and payload["base_url"] is not None:
        new_base_url = _validate_ai_url(str(payload["base_url"]), db=db)
        if new_base_url and old_base_url and old_api_key and not is_same_origin(new_base_url, old_base_url):
            if not payload.get("clear_api_key"):
                raw_in_key = str(payload.get("api_key") or "").strip() if "api_key" in payload else ""
                if "api_key" not in payload or not raw_in_key or _is_masked_placeholder(raw_in_key):
                    raise ValueError("更换 AI 接口地址时必须重新填写 API Key（安全策略禁止将已保存密钥发往其他主机）")
        raw["base_url"] = new_base_url
    if "model" in payload and payload["model"] is not None:
        new_model = str(payload["model"]).strip() or DEFAULT_MODEL
        if new_model != str(raw.get("model") or "").strip():
            raw["vision_capable"] = "unknown"
        raw["model"] = new_model
    if "vision_model" in payload and payload["vision_model"] is not None:
        new_vm = str(payload["vision_model"]).strip()
        if new_vm != str(raw.get("vision_model") or "").strip():
            raw["vision_capable"] = "unknown"
        raw["vision_model"] = new_vm
    if "vision_capable" in payload and payload["vision_capable"] is not None:
        vc = str(payload["vision_capable"]).strip().lower()
        if vc in ("unknown", "supported", "unsupported"):
            raw["vision_capable"] = vc
    if "timeout" in payload and payload["timeout"] is not None:
        raw["timeout"] = _as_float(payload["timeout"], DEFAULT_TIMEOUT, low=5.0, high=300.0)
    if "min_confidence" in payload and payload["min_confidence"] is not None:
        raw["min_confidence"] = _as_float(payload["min_confidence"], DEFAULT_MIN_CONFIDENCE, low=0.0, high=1.0)
    if "max_candidates" in payload and payload["max_candidates"] is not None:
        raw["max_candidates"] = _as_int(payload["max_candidates"], DEFAULT_MAX_CANDIDATES, low=1, high=20)
    if "extra_prompt" in payload and payload["extra_prompt"] is not None:
        raw["extra_prompt"] = str(payload["extra_prompt"]).strip()[:2000]

    if payload.get("clear_api_key"):
        raw.pop("api_key", None)
    elif "api_key" in payload and payload["api_key"] is not None:
        key_val = str(payload["api_key"]).strip()
        if not _is_masked_placeholder(key_val):
            raw["api_key"] = key_val

    raw["updated_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
    if updated_by:
        raw["updated_by"] = str(updated_by).strip()

    write_config_raw(db, MONITOR_AI_CONFIG_KEY, raw)
    reset_ai_circuit_breaker()
    return load_ai_config(db)


def _extract_json(text: str) -> dict[str, Any] | None:
    """从模型输出里抠出 JSON 对象（容忍 ```json 包裹和前后废话）。"""
    if not text:
        return None
    candidate = text.strip()
    if candidate.startswith("```"):
        candidate = re.sub(r"^```[a-zA-Z]*\s*", "", candidate)
        candidate = re.sub(r"\s*```$", "", candidate)
    match = _JSON_BLOCK_RE.search(candidate)
    if not match:
        return None
    try:
        parsed = json.loads(match.group(0))
    except Exception as exc:
        logger.debug("ai_provider extract json parse failed: %s", exc)
        return None
    return parsed if isinstance(parsed, dict) else None


def _read_bounded_ai_response(resp: Any, *, max_bytes: int = _AI_MAX_RESPONSE_BYTES) -> None:
    """有界读取 AI HTTP 响应流并回填至 requests.Response，超限即中止防 OOM。"""
    try:
        raw_bytes = safe_read_bounded_response(resp, max_bytes=max_bytes)
        if isinstance(resp, requests.Response):
            resp._content = raw_bytes
            resp._content_consumed = True
    finally:
        if isinstance(resp, requests.Response):
            try:
                resp.close()
            except Exception as exc:
                logger.debug("ai_provider close response warning: %s", exc)


def _scrub_ai_text(text: Any, *, api_key: str = "", max_len: int = 240) -> str:
    raw = str(text or "")
    key = str(api_key or "").strip()
    if key and len(key) >= 6 and key in raw:
        raw = raw.replace(key, "***")
    return scrub_sensitive_text(mask_secrets(raw), max_len=max_len).strip()


def extract_openai_error_detail(response: requests.Response, *, api_key: str = "") -> str:
    """安全提取 OpenAI 兼容网关报错明细（仅取结构化 error.message/code/param，全量脱敏密钥与内网 IP）。"""
    raw_text = str(getattr(response, "text", "") or "").strip()
    detail = ""
    body = None
    json_fn = getattr(response, "json", None)
    if callable(json_fn):
        try:
            body = json_fn()
        except (ValueError, TypeError):
            body = None
    if isinstance(body, dict):
        err_obj = body.get("error")
        if isinstance(err_obj, dict):
            msg = str(err_obj.get("message") or "").strip()
            code = str(err_obj.get("code") or err_obj.get("type") or "").strip()
            param = str(err_obj.get("param") or "").strip()
            parts = [p for p in (msg, f"param={param}" if param else "", f"code={code}" if code else "") if p]
            detail = " | ".join(parts)
        elif isinstance(err_obj, str) and err_obj.strip():
            detail = err_obj.strip()
        if not detail:
            for key in ("message", "detail", "msg"):
                val = body.get(key)
                if isinstance(val, str) and val.strip():
                    detail = val.strip()
                    break
    elif raw_text and not raw_text.lstrip().startswith("<"):
        detail = re.sub(r"\s+", " ", raw_text)[:180]
    detail = _scrub_ai_text(detail, api_key=api_key, max_len=240)
    return (detail[:220] + "...") if len(detail) > 220 else detail


def _format_ai_http_error(status_code: int, detail: str = "") -> str:
    safe_detail = _scrub_ai_text(detail, max_len=220)
    low = safe_detail.lower()
    if status_code == 402 or "insufficient balance" in low or "insufficient_balance" in low or "quota" in low and status_code == 429:
        return "API 账户余额不足或额度已用尽（HTTP 402/429），请前往服务商控制台充值后重试"
    if status_code == 401:
        return "API Key 无效或已过期（HTTP 401），请重新检查并保存密钥"
    if status_code == 403:
        return "API Key 无当前模型访问权限或被接口拦截（HTTP 403）"
    if status_code == 429:
        return "AI 接口请求过于频繁（HTTP 429），请稍后再试"
    return f"网关返回 HTTP {status_code}：{safe_detail}" if safe_detail else f"网关返回 HTTP {status_code}（请检查 API Key、模型名与接口权限）"


def _needs_responses_endpoint(status_code: int, err_lower: str, base_url: str) -> bool:
    if status_code in (400, 404, 422):
        markers = (
            "/responses",
            "responses api",
            "responses endpoint",
            "use the responses",
            "not a chat model",
            "not supported in the v1/chat/completions",
            "does not support chat completions",
            "only supported in v1/responses",
        )
        if any(m in err_lower for m in markers):
            return True
    if status_code == 404 and "opencode.ai/zen" in base_url.lower():
        return True
    return False


_DATA_IMAGE_URI_RE = re.compile(
    r"^data:(image/(?:png|jpeg|jpg|webp|gif));base64,([A-Za-z0-9+/=\s]+)$",
    re.I,
)


def _parse_data_image_uri(url: str) -> tuple[str, str] | None:
    m = _DATA_IMAGE_URI_RE.match(str(url or "").strip())
    if not m:
        return None
    mime = m.group(1).lower()
    if mime == "image/jpg":
        mime = "image/jpeg"
    b64 = re.sub(r"\s+", "", m.group(2))
    return mime, b64


def _openai_content_to_responses_parts(content: Any) -> str | list[dict[str, Any]]:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return json.dumps(content, ensure_ascii=False) if content else ""
    parts: list[dict[str, Any]] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        btype = str(block.get("type") or "").strip().lower()
        if btype in ("text", "input_text"):
            t = str(block.get("text") or "")
            if t:
                parts.append({"type": "input_text", "text": t})
        elif btype == "image_url":
            iu = block.get("image_url")
            url = str(iu.get("url") if isinstance(iu, dict) else (iu or "")).strip()
            if url:
                parts.append({"type": "input_image", "image_url": url})
        elif btype == "input_image" and block.get("image_url"):
            parts.append({"type": "input_image", "image_url": str(block.get("image_url"))})
    return parts if parts else ""


def _openai_content_to_anthropic_blocks(content: Any) -> list[dict[str, Any]]:
    if isinstance(content, str):
        t = content.strip()
        return [{"type": "text", "text": t}] if t else []
    if not isinstance(content, list):
        raw = json.dumps(content, ensure_ascii=False) if content else ""
        return [{"type": "text", "text": raw}] if raw else []
    blocks: list[dict[str, Any]] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        btype = str(block.get("type") or "").strip().lower()
        if btype in ("text", "input_text"):
            t = str(block.get("text") or "").strip()
            if t:
                blocks.append({"type": "text", "text": t})
        elif btype in ("image_url", "input_image"):
            iu = block.get("image_url")
            url = str(iu.get("url") if isinstance(iu, dict) else (iu or "")).strip()
            if not url:
                continue
            parsed_data = _parse_data_image_uri(url)
            if parsed_data is not None:
                mime, b64 = parsed_data
                blocks.append(
                    {
                        "type": "image",
                        "source": {"type": "base64", "media_type": mime, "data": b64},
                    }
                )
            else:
                blocks.append({"type": "image", "source": {"type": "url", "url": url}})
    return blocks


def _messages_to_responses_input(messages: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
    """将标准 OpenAI chat messages 转换为 OpenAI Responses API 的 (instructions, input)。"""
    system_parts: list[str] = []
    items: list[dict[str, Any]] = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "user").strip().lower()
        content = msg.get("content")
        text = content if isinstance(content, str) else (json.dumps(content, ensure_ascii=False) if content else "")
        if role == "system":
            if text.strip():
                system_parts.append(text.strip())
            continue
        if role == "tool":
            call_id = str(msg.get("tool_call_id") or "").strip()
            if call_id:
                items.append(
                    {
                        "type": "function_call_output",
                        "call_id": call_id,
                        "output": text or "{}",
                    }
                )
            else:
                items.append({"role": "user", "content": text})
            continue
        if role == "assistant":
            if text.strip():
                items.append({"role": "assistant", "content": text})
            tcs = msg.get("tool_calls")
            if isinstance(tcs, list):
                for tc in tcs:
                    if not isinstance(tc, dict):
                        continue
                    fn = tc.get("function") or {}
                    name = str(fn.get("name") or "").strip()
                    if not name:
                        continue
                    raw_args = fn.get("arguments")
                    args_str = raw_args if isinstance(raw_args, str) else json.dumps(raw_args or {}, ensure_ascii=False)
                    items.append(
                        {
                            "type": "function_call",
                            "call_id": str(tc.get("id") or f"call_{len(items)}"),
                            "name": name,
                            "arguments": args_str,
                        }
                    )
            continue
        if isinstance(content, list):
            parts = _openai_content_to_responses_parts(content)
            items.append({"role": "user", "content": parts if parts else text})
        else:
            items.append({"role": "user", "content": text})
    return "\n\n".join(system_parts), items


def _chat_tools_to_responses_tools(tools: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for t in tools or []:
        if not isinstance(t, dict):
            continue
        if t.get("type") == "function" and isinstance(t.get("function"), dict):
            fn = t["function"]
            out.append(
                {
                    "type": "function",
                    "name": str(fn.get("name") or ""),
                    "description": str(fn.get("description") or ""),
                    "parameters": fn.get("parameters") or {"type": "object", "properties": {}},
                }
            )
        elif t.get("type") == "function" and t.get("name"):
            out.append(dict(t))
    return out


def _normalize_responses_body(body: dict[str, Any], *, fallback_model: str) -> dict[str, Any]:
    """将 OpenAI Responses API 响应统一转换为标准 Chat Completions `choices` 结构。"""
    text_parts: list[str] = []
    tool_calls: list[dict[str, Any]] = []

    output = body.get("output")
    if isinstance(output, list):
        for item in output:
            if not isinstance(item, dict):
                continue
            itype = str(item.get("type") or "").strip().lower()
            if itype == "message":
                for part in item.get("content") or []:
                    if not isinstance(part, dict):
                        continue
                    ptype = str(part.get("type") or "").strip().lower()
                    if ptype in ("output_text", "text") and part.get("text"):
                        text_parts.append(str(part.get("text")))
            elif itype == "function_call":
                name = str(item.get("name") or "").strip()
                if not name:
                    continue
                raw_args = item.get("arguments")
                args_str = raw_args if isinstance(raw_args, str) else json.dumps(raw_args or {}, ensure_ascii=False)
                tool_calls.append(
                    {
                        "id": str(item.get("call_id") or item.get("id") or f"call_{len(tool_calls)}"),
                        "type": "function",
                        "function": {"name": name, "arguments": args_str},
                    }
                )
    if not text_parts and isinstance(body.get("output_text"), str) and body["output_text"].strip():
        text_parts.append(body["output_text"].strip())

    return {
        "model": str(body.get("model") or fallback_model),
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": "\n".join(text_parts).strip(),
                    "tool_calls": tool_calls,
                }
            }
        ],
        "usage": body.get("usage") if isinstance(body.get("usage"), dict) else {},
        "_api_mode": "responses",
    }


def _needs_anthropic_messages_endpoint(status_code: int, err_lower: str, base_url: str) -> bool:
    if status_code in (400, 404, 422):
        markers = (
            "/messages",
            "v1/messages",
            "anthropic",
            "messages api",
            "use messages",
        )
        if any(m in err_lower for m in markers):
            return True
    if status_code == 404 and "opencode.ai/zen/go" in base_url.lower():
        return True
    return False


def _messages_to_anthropic_payload(
    messages: list[dict[str, Any]],
    *,
    model: str,
    max_tokens: int | None,
    temperature: float | None,
    tools: list[dict[str, Any]] | None,
) -> dict[str, Any]:
    """将标准 OpenAI chat messages/tools 转换为 Anthropic `/messages` 请求体（适配 OpenCode Go 中 MiniMax/Claude/Qwen 模型）。"""
    system_parts: list[str] = []
    out_msgs: list[dict[str, Any]] = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "user").strip().lower()
        content = msg.get("content")
        text = content if isinstance(content, str) else (json.dumps(content, ensure_ascii=False) if content else "")
        if role == "system":
            if text.strip():
                system_parts.append(text.strip())
            continue
        if role == "tool":
            call_id = str(msg.get("tool_call_id") or "").strip() or "tool_call"
            result_block = {"type": "tool_result", "tool_use_id": call_id, "content": text or "{}"}
            # Anthropic /messages 协议要求同一轮并行 tool_calls 的多个 tool_result 必须合并在同一条 user 消息内
            if out_msgs and out_msgs[-1].get("role") == "user":
                prev_content = out_msgs[-1].get("content")
                if isinstance(prev_content, list):
                    prev_content.append(result_block)
                elif isinstance(prev_content, str) and prev_content.strip():
                    out_msgs[-1]["content"] = [{"type": "text", "text": prev_content}, result_block]
                else:
                    out_msgs[-1]["content"] = [result_block]
            else:
                out_msgs.append({"role": "user", "content": [result_block]})
            continue
        if role == "assistant":
            blocks: list[dict[str, Any]] = []
            if text.strip():
                blocks.append({"type": "text", "text": text})
            tcs = msg.get("tool_calls")
            if isinstance(tcs, list):
                for tc in tcs:
                    if not isinstance(tc, dict):
                        continue
                    fn = tc.get("function") or {}
                    name = str(fn.get("name") or "").strip()
                    if not name:
                        continue
                    raw_args = fn.get("arguments")
                    if isinstance(raw_args, str):
                        try:
                            parsed_in = json.loads(raw_args) if raw_args.strip() else {}
                        except ValueError:
                            parsed_in = {}
                    elif isinstance(raw_args, dict):
                        parsed_in = raw_args
                    else:
                        parsed_in = {}
                    blocks.append(
                        {
                            "type": "tool_use",
                            "id": str(tc.get("id") or f"call_{len(blocks)}"),
                            "name": name,
                            "input": parsed_in if isinstance(parsed_in, dict) else {},
                        }
                    )
            # Anthropic 拒绝空 text 块；无有效文本且无 tool_use 时跳过该空 assistant 轮次
            if blocks:
                out_msgs.append({"role": "assistant", "content": blocks})
            continue
        if isinstance(content, list):
            user_blocks = _openai_content_to_anthropic_blocks(content) or [{"type": "text", "text": "ping"}]
            if out_msgs and out_msgs[-1].get("role") == "user":
                prev_content = out_msgs[-1].get("content")
                if isinstance(prev_content, list):
                    prev_content.extend(user_blocks)
                elif isinstance(prev_content, str) and prev_content.strip():
                    out_msgs[-1]["content"] = [{"type": "text", "text": prev_content}, *user_blocks]
                else:
                    out_msgs[-1]["content"] = user_blocks
            else:
                out_msgs.append({"role": "user", "content": user_blocks})
            continue
        user_text = text.strip() or "ping"
        if out_msgs and out_msgs[-1].get("role") == "user":
            prev_content = out_msgs[-1].get("content")
            if isinstance(prev_content, list):
                prev_content.append({"type": "text", "text": user_text})
            elif isinstance(prev_content, str):
                out_msgs[-1]["content"] = f"{prev_content}\n{user_text}" if prev_content else user_text
            else:
                out_msgs[-1]["content"] = user_text
        else:
            out_msgs.append({"role": "user", "content": user_text})

    payload: dict[str, Any] = {
        "model": model,
        "max_tokens": int(max_tokens) if (max_tokens is not None and max_tokens > 0) else 1024,
        "messages": out_msgs or [{"role": "user", "content": "ping"}],
    }
    if system_parts:
        payload["system"] = "\n\n".join(system_parts)
    if temperature is not None:
        payload["temperature"] = temperature
    if tools:
        a_tools: list[dict[str, Any]] = []
        for t in tools:
            if not isinstance(t, dict):
                continue
            fn = t.get("function") if t.get("type") == "function" else None
            if isinstance(fn, dict) and fn.get("name"):
                a_tools.append(
                    {
                        "name": str(fn.get("name")),
                        "description": str(fn.get("description") or ""),
                        "input_schema": fn.get("parameters") or {"type": "object", "properties": {}},
                    }
                )
        if a_tools:
            payload["tools"] = a_tools
    return payload


def _normalize_anthropic_body(body: dict[str, Any], *, fallback_model: str) -> dict[str, Any]:
    """将 Anthropic `/messages` 响应统一转换为标准 OpenAI Chat Completions `choices` 结构。"""
    text_parts: list[str] = []
    tool_calls: list[dict[str, Any]] = []
    for block in body.get("content") or []:
        if not isinstance(block, dict):
            continue
        btype = str(block.get("type") or "").strip().lower()
        if btype == "text" and block.get("text"):
            text_parts.append(str(block.get("text")))
        elif btype == "tool_use":
            name = str(block.get("name") or "").strip()
            if not name:
                continue
            inp = block.get("input")
            args_str = inp if isinstance(inp, str) else json.dumps(inp if isinstance(inp, dict) else {}, ensure_ascii=False)
            tool_calls.append(
                {
                    "id": str(block.get("id") or f"call_{len(tool_calls)}"),
                    "type": "function",
                    "function": {"name": name, "arguments": args_str},
                }
            )
    return {
        "model": str(body.get("model") or fallback_model),
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": "\n".join(text_parts).strip(),
                    "tool_calls": tool_calls,
                }
            }
        ],
        "usage": body.get("usage") if isinstance(body.get("usage"), dict) else {},
        "_api_mode": "anthropic_messages",
    }


def _http_request_ai_bounded(
    http_fn: Any,
    target_url: str,
    *,
    headers: dict[str, str],
    timeout: float,
    json_body: dict[str, Any] | None = None,
) -> Any:
    """统一 AI 出网请求：注入 build_proxies('ai') + stream=True 有界防 OOM + 严禁 TypeError 回退丢弃 allow_redirects=False。"""
    req_kw: dict[str, Any] = {
        "headers": headers,
        "timeout": timeout,
        "allow_redirects": False,
        "stream": True,
        "proxies": build_proxies("ai", target_url=target_url),
    }
    if json_body is not None:
        req_kw["json"] = json_body
    try:
        resp = http_fn(target_url, **req_kw)
    except TypeError as exc:
        err_s = str(exc)
        if "allow_redirects" in err_s or ("proxies" not in err_s and "stream" not in err_s):
            raise
        req_kw.pop("proxies", None)
        req_kw.pop("stream", None)
        resp = http_fn(target_url, **req_kw)
    _read_bounded_ai_response(resp, max_bytes=_AI_MAX_RESPONSE_BYTES)
    return resp


def _format_ai_post_exc(endpoint_label: str, exc: Exception, *, api_key: str) -> str:
    if isinstance(exc, ValueError):
        logger.warning("AI %s 响应异常：%s", endpoint_label, _scrub_ai_text(exc, api_key=api_key))
        return "请求失败：AI 接口响应体超过安全上限，已中止读取"
    logger.warning("AI %s 请求失败：%s", endpoint_label, _scrub_ai_text(humanize_adapter_error(exc), api_key=api_key))
    return "请求失败：无法连接目标接口（请检查地址、网络或超时设置）"


def post_openai_compatible(
    *,
    base_url: str,
    api_key: str,
    model: str,
    messages: list[dict[str, Any]],
    timeout: float = DEFAULT_TIMEOUT,
    temperature: float | None = None,
    max_tokens: int | None = None,
    use_response_format: bool = False,
    tools: list[dict[str, Any]] | None = None,
    tool_choice: Any = None,
    session_id: str | None = None,
    post_fn: Any = None,
) -> tuple[dict[str, Any] | None, str, dict[str, Any]]:
    """统一 OpenAI 兼容请求器（兼容 OpenCode Zen / OpenCode Go / 推理模型 / `/responses` 与 `/messages` 端点）。

    自动处理常见 HTTP 400/404 兼容差异：
    1. OpenCode Go 网关自动（及遇到 400 `MissingSessionID` / `x-opencode-session` 时被动自愈）注入稳定 `x-opencode-session` 与客户端标识头；
    2. `response_format` 不支持 → 自动移除后重试；
    3. `max_tokens` 不支持 → 自动切换 `max_completion_tokens`（或移除）重试；
    4. `temperature` 不支持（如推理模型拒绝 `0.0`）→ 自动移除后重试；
    5. `tool_choice` 不支持 → 自动移除后重试；`tools` 本身不支持时标记 `meta["tools_unsupported"]=True`；
    6. 模型强制 `/responses` 或 Anthropic `/messages` 端点 → 自动转换并回退。
    """
    meta: dict[str, Any] = {
        "api_mode": "chat_completions",
        "status_code": 0,
        "tools_unsupported": False,
        "error_detail": "",
        "adapted": [],
    }
    try:
        safe_base = _validate_ai_url(base_url)
    except ValueError as exc:
        return None, str(exc), meta

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    if _is_opencode_url(safe_base):
        _apply_opencode_headers(headers, base_url=safe_base, model=model, session_id=session_id)
    http_post = post_fn or requests.post

    def _do_post(target_url: str, body_json: dict[str, Any], *, extra_headers: dict[str, str] | None = None):
        req_headers = {**headers, **(extra_headers or {})} if extra_headers else headers
        return _http_request_ai_bounded(http_post, target_url, headers=req_headers, timeout=timeout, json_body=body_json)

    def _call_anthropic_messages(
        *,
        include_temp: bool,
        include_tools: bool,
    ) -> tuple[dict[str, Any] | None, str]:
        msg_url = f"{safe_base}/messages"
        a_payload = _messages_to_anthropic_payload(
            messages,
            model=model,
            max_tokens=max_tokens,
            temperature=temperature if include_temp else None,
            tools=tools if include_tools else None,
        )
        extra_h = {
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
        }
        for _attempt in range(3):
            try:
                r = _do_post(msg_url, a_payload, extra_headers=extra_h)
            except Exception as exc:
                return None, _format_ai_post_exc("/messages", exc, api_key=api_key)
            meta["status_code"] = r.status_code
            if 300 <= r.status_code < 400:
                return None, f"目标接口返回重定向 HTTP {r.status_code}（安全策略已禁止自动跳转）"
            if r.status_code < 400:
                try:
                    raw_body = r.json()
                    if not isinstance(raw_body, dict) or not isinstance(raw_body.get("content"), list):
                        raise ValueError("缺少 content 列表")
                except (ValueError, TypeError) as exc:
                    logger.debug("AI /messages JSON 解析失败：%s", exc)
                    return None, "目标响应不是合法的 Anthropic Messages JSON 格式"
                meta["api_mode"] = "anthropic_messages"
                return _normalize_anthropic_body(raw_body, fallback_model=model), ""

            detail = extract_openai_error_detail(r, api_key=api_key)
            meta["error_detail"] = detail
            err_low = (detail or r.text or "").lower()
            retried = False
            if r.status_code == 400 and ("x-opencode-session" in err_low or "missingsessionid" in err_low) and "x-opencode-session" not in headers:
                _apply_opencode_headers(headers, base_url=safe_base, model=model, session_id=session_id)
                meta["adapted"].append("opencode_session_header")
                retried = True
            elif r.status_code == 400 and "temperature" in a_payload and "temperature" in err_low:
                a_payload.pop("temperature", None)
                meta["adapted"].append("drop_temperature")
                retried = True
            elif r.status_code == 400 and "tools" in a_payload and ("tool" in err_low or "function" in err_low):
                meta["tools_unsupported"] = True
                break
            if not retried:
                break
        return None, _format_ai_http_error(int(meta["status_code"] or 0), str(meta.get("error_detail") or ""))

    def _call_responses(
        *,
        include_temp: bool,
        include_tools: bool,
    ) -> tuple[dict[str, Any] | None, str]:
        resp_url = f"{safe_base}/responses"
        instructions, inp = _messages_to_responses_input(messages)
        r_payload: dict[str, Any] = {
            "model": model,
            "input": inp if inp else [{"role": "user", "content": "ping"}],
        }
        if instructions:
            r_payload["instructions"] = instructions
        if max_tokens is not None and max_tokens > 0:
            r_payload["max_output_tokens"] = int(max_tokens)
        if include_temp and temperature is not None:
            r_payload["temperature"] = temperature
        if include_tools and tools:
            r_tools = _chat_tools_to_responses_tools(tools)
            if r_tools:
                r_payload["tools"] = r_tools
                if tool_choice is not None:
                    r_payload["tool_choice"] = tool_choice

        for _attempt in range(3):
            try:
                r = _do_post(resp_url, r_payload)
            except Exception as exc:
                return None, _format_ai_post_exc("/responses", exc, api_key=api_key)
            meta["status_code"] = r.status_code
            if 300 <= r.status_code < 400:
                return None, f"目标接口返回重定向 HTTP {r.status_code}（安全策略已禁止自动跳转）"
            if r.status_code < 400:
                try:
                    raw_body = r.json()
                    if not isinstance(raw_body, dict):
                        raise ValueError("non-dict")
                except (ValueError, TypeError) as exc:
                    logger.debug("AI /responses JSON 解析失败：%s", exc)
                    return None, "目标响应不是合法的 OpenAI Responses JSON 格式"
                meta["api_mode"] = "responses"
                return _normalize_responses_body(raw_body, fallback_model=model), ""

            detail = extract_openai_error_detail(r, api_key=api_key)
            meta["error_detail"] = detail
            err_low = (detail or r.text or "").lower()
            retried = False
            if (
                r.status_code == 400
                and ("x-opencode-session" in err_low or "missingsessionid" in err_low)
                and "x-opencode-session" not in headers
            ):
                _apply_opencode_headers(headers, base_url=safe_base, model=model, session_id=session_id)
                meta["adapted"].append("opencode_session_header")
                retried = True
            elif r.status_code == 400 and "temperature" in r_payload and "temperature" in err_low:
                r_payload.pop("temperature", None)
                meta["adapted"].append("drop_temperature")
                retried = True
            elif r.status_code == 400 and "max_output_tokens" in r_payload and ("max_output_tokens" in err_low or "max_tokens" in err_low):
                r_payload.pop("max_output_tokens", None)
                meta["adapted"].append("drop_max_output_tokens")
                retried = True
            elif r.status_code == 400 and "tool_choice" in r_payload and "tool_choice" in err_low:
                r_payload.pop("tool_choice", None)
                meta["adapted"].append("drop_tool_choice")
                retried = True
            elif r.status_code == 400 and "tools" in r_payload and ("tool" in err_low or "function" in err_low):
                meta["tools_unsupported"] = True
                break
            if not retried:
                break
        return None, _format_ai_http_error(int(meta["status_code"] or 0), str(meta.get("error_detail") or ""))

    url = f"{safe_base}/chat/completions"
    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
    }
    if temperature is not None:
        payload["temperature"] = temperature
    if max_tokens is not None and max_tokens > 0:
        payload["max_tokens"] = int(max_tokens)
    if use_response_format:
        payload["response_format"] = {"type": "json_object"}
    if tools:
        payload["tools"] = tools
        if tool_choice is not None:
            payload["tool_choice"] = tool_choice

    response: requests.Response | None = None
    for _attempt in range(5):
        try:
            response = _do_post(url, payload)
        except Exception as exc:
            return None, _format_ai_post_exc("chat/completions", exc, api_key=api_key), meta

        meta["status_code"] = response.status_code
        if 300 <= response.status_code < 400:
            return None, f"目标接口返回重定向 HTTP {response.status_code}（安全策略已禁止自动跳转）", meta

        if response.status_code < 400:
            try:
                body = response.json()
                if not isinstance(body, dict) or not isinstance(body.get("choices"), list):
                    raise ValueError("缺少 choices 字段")
            except (ValueError, TypeError) as exc:
                logger.debug("AI chat/completions JSON 解析失败：%s", exc)
                return None, "目标响应不是合法的 OpenAI Chat Completions JSON 格式", meta
            return body, "", meta

        detail = extract_openai_error_detail(response, api_key=api_key)
        meta["error_detail"] = detail
        err_low = (detail or response.text or "").lower()

        # 优先处理 OpenCode Go 缺失会话头（即便通过自建中转域名转发也可自动自愈）
        if (
            response.status_code == 400
            and ("x-opencode-session" in err_low or "missingsessionid" in err_low)
            and "x-opencode-session" not in headers
        ):
            _apply_opencode_headers(headers, base_url=safe_base, model=model, session_id=session_id)
            meta["adapted"].append("opencode_session_header")
            continue

        # 优先检测是否需要切换到 Anthropic /messages 端点（如 OpenCode Go 的 MiniMax/Claude/Qwen 模型）
        if _needs_anthropic_messages_endpoint(response.status_code, err_low, safe_base):
            meta["adapted"].append("anthropic_messages_api")
            norm_data, msg_err = _call_anthropic_messages(
                include_temp=("temperature" in payload),
                include_tools=bool(tools),
            )
            if norm_data is not None:
                return norm_data, msg_err, meta
            # OpenCode Go 404 时再尝试 /responses 兜底
            if response.status_code == 404 and _needs_responses_endpoint(response.status_code, err_low, safe_base):
                meta["adapted"].append("responses_api")
                norm_data2, resp_err2 = _call_responses(
                    include_temp=("temperature" in payload),
                    include_tools=bool(tools),
                )
                return norm_data2, resp_err2, meta
            return norm_data, msg_err, meta

        # 检测是否需要切换到 /responses 端点（OpenCode Zen / OpenAI 新推理模型）
        if _needs_responses_endpoint(response.status_code, err_low, safe_base):
            meta["adapted"].append("responses_api")
            norm_data, resp_err = _call_responses(
                include_temp=("temperature" in payload),
                include_tools=bool(tools),
            )
            return norm_data, resp_err, meta

        if response.status_code in (400, 422):
            if "response_format" in payload and "response_format" in err_low:
                payload.pop("response_format", None)
                meta["adapted"].append("drop_response_format")
                continue
            if "max_tokens" in payload and ("max_tokens" in err_low or "max_completion_tokens" in err_low):
                val = payload.pop("max_tokens")
                if "max_completion_tokens" in err_low:
                    payload["max_completion_tokens"] = val
                    meta["adapted"].append("max_completion_tokens")
                else:
                    meta["adapted"].append("drop_max_tokens")
                continue
            if "max_completion_tokens" in payload and "max_completion_tokens" in err_low:
                payload.pop("max_completion_tokens", None)
                meta["adapted"].append("drop_max_completion_tokens")
                continue
            if "temperature" in payload and "temperature" in err_low:
                payload.pop("temperature", None)
                meta["adapted"].append("drop_temperature")
                continue
            if "tool_choice" in payload and "tool_choice" in err_low:
                payload.pop("tool_choice", None)
                meta["adapted"].append("drop_tool_choice")
                continue
            if "tools" in payload and ("tool" in err_low or "function" in err_low):
                meta["tools_unsupported"] = True
                break
        break

    return None, _format_ai_http_error(int(meta["status_code"] or 0), str(meta.get("error_detail") or "")), meta


def _post_chat_completions(
    cfg: AIConfig, messages: list[dict[str, str]], *, temperature: float = 0.0, max_tokens: int = DEFAULT_MAX_TOKENS, use_response_format: bool = True,
) -> tuple[requests.Response | None, str]:
    """保留旧内部签名兼容；新逻辑统一走 `post_openai_compatible`。"""
    try:
        safe_base = _validate_ai_url(cfg.base_url)
    except ValueError as exc:
        return None, str(exc)
    url = f"{safe_base}/chat/completions"
    headers = {"Authorization": f"Bearer {cfg.api_key}", "Content-Type": "application/json"}
    payload: dict[str, Any] = {"model": cfg.model, "messages": messages, "temperature": temperature, "max_tokens": max_tokens}
    if use_response_format:
        payload["response_format"] = {"type": "json_object"}
    try:
        response = _http_request_ai_bounded(requests.post, url, headers=headers, timeout=cfg.timeout, json_body=payload)
    except ValueError as exc:
        logger.warning("AI chat/completions 响应异常：%s", _scrub_ai_text(exc, api_key=cfg.api_key))
        return None, "请求失败：AI 接口响应体超过安全上限，已中止读取"
    except Exception as exc:
        logger.warning("AI chat/completions 请求失败：%s", _scrub_ai_text(humanize_adapter_error(exc), api_key=cfg.api_key))
        return None, "请求失败：无法连接目标接口（请检查地址、网络或超时设置）"
    if 300 <= response.status_code < 400:
        return None, f"目标接口返回重定向 HTTP {response.status_code}（安全策略已禁止自动跳转）"
    if use_response_format and response.status_code == 400 and "response_format" in (response.text or "").lower():
        payload.pop("response_format", None)
        try:
            response = _http_request_ai_bounded(requests.post, url, headers=headers, timeout=cfg.timeout, json_body=payload)
        except ValueError as exc:
            logger.warning("AI chat/completions 重试响应异常：%s", _scrub_ai_text(exc, api_key=cfg.api_key))
            return None, "重试请求失败：AI 接口响应体超过安全上限，已中止读取"
        except Exception as exc:
            logger.warning("AI chat/completions 重试失败：%s", _scrub_ai_text(humanize_adapter_error(exc), api_key=cfg.api_key))
            return None, "重试请求失败：无法连接目标接口"
    return response, ""


def chat_json(
    messages: list[dict[str, str]],
    *,
    config: AIConfig | None = None,
    temperature: float = 0.0,
    max_tokens: int = DEFAULT_MAX_TOKENS,
) -> dict[str, Any] | None:
    """调 OpenAI 兼容接口拿一个 JSON 对象；任何异常都返回 None（不抛），并接入带冷却 TTL 的统一熔断器。"""
    cfg = config or load_ai_config()
    if not cfg.available or is_ai_circuit_open():
        return None

    body, err, _meta = post_openai_compatible(
        base_url=cfg.base_url,
        api_key=cfg.api_key,
        model=cfg.model,
        messages=messages,
        timeout=cfg.timeout,
        temperature=temperature,
        max_tokens=max_tokens,
        use_response_format=True,
    )
    if body is None:
        raw_status = (_meta or {}).get("status_code") if isinstance(_meta, dict) else None
        status_code = int(raw_status) if isinstance(raw_status, int) and raw_status > 0 else None
        safe_err = _scrub_ai_text(err, api_key=cfg.api_key)
        _record_ai_result(False, status_code=status_code, error=safe_err)
        logger.warning("AI %s（降级继续）", safe_err)
        return None

    try:
        choices = body.get("choices")
        first_choice = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
        content = (first_choice.get("message") or {}).get("content") or ""
    except Exception as exc:
        logger.warning("AI 响应解析失败（降级继续）：%s", _scrub_ai_text(exc, api_key=cfg.api_key))
        return None

    parsed = _extract_json(str(content))
    if parsed is None:
        # 脏 200 / 空 choices / 拒答非 JSON 绝不调用 _record_ai_result(True) 反清零熔断计数
        logger.warning("AI 未返回合法 JSON（降级继续）：%s", _scrub_ai_text(str(content)[:200], api_key=cfg.api_key))
        return None
    _record_ai_result(True)
    return parsed


def test_ai_connection(config: AIConfig, *, probe_vision: bool = False) -> dict[str, Any]:
    """主动测试 AI 接口连通性与 JSON 输出能力（不受 enabled 开关限制，失败也返回 ok=False 结构）。"""
    model = (config.model or "").strip()
    api_key = (config.api_key or "").strip()
    try:
        base_url = _validate_ai_url(config.base_url)
    except ValueError as exc:
        msg = str(exc)
        return {"ok": False, "latency_ms": 0, "model": model, "sample": "", "error": msg, "message": msg, "raw_reply": "", "parsed": None}
    if not model:
        msg = "请先填写模型名称（Model）"
        return {"ok": False, "latency_ms": 0, "model": model, "sample": "", "error": msg, "message": msg, "raw_reply": "", "parsed": None}
    if not api_key:
        msg = "请先填写 API Key（或配置对应环境变量）"
        return {"ok": False, "latency_ms": 0, "model": model, "sample": "", "error": msg, "message": msg, "raw_reply": "", "parsed": None}

    probe_messages = [{"role": "user", "content": '只回 JSON：{"ping":1}'}]
    started = time.perf_counter()
    body, err, meta = post_openai_compatible(
        base_url=base_url,
        api_key=api_key,
        model=model,
        messages=probe_messages,
        timeout=min(float(config.timeout or 20.0), 20.0),
        temperature=0.0,
        max_tokens=32,
        use_response_format=False,
    )
    latency_ms = int((time.perf_counter() - started) * 1000)

    if body is None:
        return {
            "ok": False,
            "latency_ms": latency_ms,
            "model": model,
            "sample": "",
            "error": err,
            "message": err,
            "raw_reply": "",
            "parsed": None,
        }

    content = str(((body.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
    parsed = _extract_json(content)
    actual_model = str(body.get("model") or model)
    if parsed is None:
        msg = "接口已连通，但模型未返回合法 JSON 对象"
        return {
            "ok": False,
            "latency_ms": latency_ms,
            "model": actual_model,
            "sample": content[:120],
            "error": msg,
            "message": msg,
            "raw_reply": content[:120],
            "parsed": None,
        }

    mode_note = (
        "，已自动适配 /responses 接口"
        if meta.get("api_mode") == "responses"
        else ("，已自动适配 /messages 接口" if meta.get("api_mode") == "anthropic_messages" else "")
    )
    if probe_vision:
        vision_capable, vision_note = probe_vision_capability(config)
    else:
        vision_capable = "unsupported" if is_known_text_only_model(config.effective_vision_model) else config.vision_capable
        vision_note = ""
    vision_suffix = f"；{vision_note}" if vision_note else ""
    reset_ai_circuit_breaker()
    return {
        "ok": True,
        "latency_ms": latency_ms,
        "model": actual_model,
        "vision_model": config.effective_vision_model,
        "vision_capable": vision_capable,
        "vision_note": vision_note,
        "sample": content[:120],
        "error": None,
        "message": f"连接成功（耗时 {latency_ms} ms，模型 {actual_model}{mode_note}{vision_suffix}）",
        "raw_reply": content[:120],
        "parsed": parsed,
    }


def fetch_ai_models(config: AIConfig) -> dict[str, Any]:
    """尝试从 OpenAI 兼容网关拉取 `/models` 列表（部分中转/服务商不支持时会温和提示）。"""
    api_key = (config.api_key or "").strip()
    try:
        base_url = _validate_ai_url(config.base_url)
    except ValueError as exc:
        msg = str(exc)
        return {"ok": False, "models": [], "error": msg, "message": msg}
    if not api_key:
        msg = "请先填写 API Key"
        return {"ok": False, "models": [], "error": msg, "message": msg}

    url = f"{base_url}/models"
    headers = {"Authorization": f"Bearer {api_key}"}
    if _is_opencode_url(base_url):
        _apply_opencode_headers(headers, base_url=base_url)
    req_timeout = min(float(config.timeout or 15.0), 15.0)
    try:
        response = _http_request_ai_bounded(requests.get, url, headers=headers, timeout=req_timeout)
    except ValueError as exc:
        logger.warning("拉取 AI 模型列表响应异常：%s", _scrub_ai_text(exc, api_key=api_key))
        msg = "拉取模型列表失败：响应体超过安全上限，已中止读取"
        return {"ok": False, "models": [], "error": msg, "message": msg}
    except Exception as exc:
        logger.warning("拉取 AI 模型列表失败：%s", _scrub_ai_text(humanize_adapter_error(exc), api_key=api_key))
        msg = "拉取模型列表失败：无法连接目标网关（请检查地址与网络连通性）"
        return {"ok": False, "models": [], "error": msg, "message": msg}

    if 300 <= response.status_code < 400:
        msg = f"网关返回重定向 HTTP {response.status_code}（安全策略已禁止自动跳转）"
        return {"ok": False, "models": [], "error": msg, "message": msg}

    if response.status_code in (401, 403):
        msg = _format_ai_http_error(response.status_code, extract_openai_error_detail(response, api_key=api_key))
        return {"ok": False, "models": [], "error": msg, "message": msg}

    if response.status_code >= 400:
        msg = f"网关返回 HTTP {response.status_code}（若不支持 /models，可直接手动填写模型名）"
        return {"ok": False, "models": [], "error": msg, "message": msg}

    try:
        body = response.json()
        raw_items = body.get("data") if isinstance(body, dict) else body
        models: list[str] = []
        if isinstance(raw_items, list):
            for item in raw_items:
                if isinstance(item, dict) and str(item.get("id") or "").strip():
                    models.append(str(item["id"]).strip())
                elif isinstance(item, str) and item.strip():
                    models.append(item.strip())
        models = sorted(set(models))
    except Exception:
        msg = "解析模型列表失败：网关返回内容不是标准 OpenAI /models JSON"
        return {"ok": False, "models": [], "error": msg, "message": msg}

    if not models:
        msg = "网关返回空模型列表，请手动填写模型名"
        return {"ok": False, "models": [], "error": msg, "message": msg}
    return {"ok": True, "models": models, "error": None, "message": f"已拉取 {len(models)} 个可用模型"}


def build_identify_messages(
    *,
    file_name: str,
    parent_dir: str = "",
    candidates: list[dict[str, Any]] | None = None,
    extra_prompt: str = "",
    sibling_names: list[str] | None = None,
) -> list[dict[str, str]]:
    return _pro.call("identify",
        "build_identify_messages",
        [],
        file_name=file_name,
        parent_dir=parent_dir,
        candidates=candidates,
        extra_prompt=extra_prompt,
        sibling_names=sibling_names)


def identify_with_ai(
    *,
    file_name: str,
    parent_dir: str = "",
    candidates: list[dict[str, Any]] | None = None,
    config: AIConfig | None = None,
    sibling_names: list[str] | None = None,
) -> dict[str, Any] | None:
    return _pro.call("identify",
        "identify_with_ai",
        None,
        file_name=file_name,
        parent_dir=parent_dir,
        candidates=candidates,
        config=config,
        sibling_names=sibling_names)


AI_KINDS = ("movie", "episode", "season_pack", "show", "unknown")

__all__ = [
    "AI_KINDS",
    "AIConfig",
    "MONITOR_AI_CONFIG_KEY",
    "build_identify_messages",
    "chat_json",
    "fetch_ai_models",
    "identify_with_ai",
    "is_ai_circuit_open",
    "is_known_text_only_model",
    "is_vision_refusal_reply",
    "is_vision_unsupported_error",
    "load_ai_config",
    "mask_api_key",
    "normalize_base_url",
    "probe_vision_capability",
    "reset_ai_circuit_breaker",
    "save_ai_config",
    "test_ai_connection",
    "validate_base_url",
]
