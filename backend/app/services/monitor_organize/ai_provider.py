"""AI 兜底识别（OpenAI 兼容 chat/completions）。

配置来源（按优先级，DB > env > 默认）：
1. 数据库 Web 配置（`system_configs.config_key = "ai_provider"`，经 Fernet 透明加密落库）；
2. 环境变量（`MONITOR_AI_ENABLED` / `MONITOR_AI_BASE_URL` / `MONITOR_AI_MODEL` / `MONITOR_AI_API_KEY` / `MONITOR_AI_API_KEY_ENV`）；
3. app settings 同名属性 → 内置默认值。

设计原则：AI 是「可选增强」，任何失败（未配置、网关 503、返回不是合法 JSON）都必须
静默降级——只记日志，不影响规则阶或 TMDB 阶的识别结果。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import json
import logging
import os
import re
import time
from typing import Any

import requests
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.net_safety import validate_outbound_url
from app.core.settings import settings
from app.models.system_config import SystemConfig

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


def normalize_base_url(raw: str | None) -> str:
    """规范化 OpenAI 兼容网关地址：去掉尾斜杠，并容忍用户误贴 `/chat/completions` 后缀。"""
    text = str(raw or "").strip().rstrip("/")
    if text.lower().endswith("/chat/completions"):
        text = text[: -len("/chat/completions")].rstrip("/")
    return text


def validate_base_url(raw: str | None) -> str:
    """校验并规范化 base_url：必须为合法 http(s):// 地址，并阻断云元数据/回环/高危管理端口。"""
    url = normalize_base_url(raw)
    if not url or not (url.startswith("http://") or url.startswith("https://")):
        raise ValueError("接口地址（base_url）必须以 http:// 或 https:// 开头")
    validate_outbound_url(url)
    return url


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
    source: str = "default"  # "db" | "env" | "default"
    api_key_source: str = "none"  # "db" | "env" | "none"
    updated_at: str | None = None
    updated_by: str | None = None

    @property
    def available(self) -> bool:
        """能不能真调：开关打开 + 三个必填项齐全。"""
        return bool(self.enabled and self.base_url and self.model and self.api_key)

    def describe(self) -> dict[str, Any]:
        """给前端/日志看的配置摘要（**不要**回显明文 api_key）。"""
        return {
            "enabled": self.enabled,
            "available": self.available,
            "source": self.source,
            "provider_preset": self.provider_preset,
            "base_url": self.base_url,
            "model": self.model,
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
            row = (
                db.execute(select(SystemConfig).where(SystemConfig.config_key == key).limit(1))
                .scalars()
                .first()
            )
        except Exception as exc:
            logger.debug("读取数据库 AI 配置失败（降级为环境变量）：%s", exc)
            return None
        if row is None or not row.config_json:
            continue
        try:
            data = json.loads(row.config_json)
        except Exception:
            continue
        if isinstance(data, dict) and data:
            return data
    return None


def load_ai_config(db: Session | None = None) -> AIConfig:
    """读取 AI 配置：优先级 DB > env > 默认值（立即生效，不依赖容器重启）。"""
    env_cfg = _load_env_ai_config()
    if db is None:
        return env_cfg

    raw = _read_db_raw(db)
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
    preset = str(raw.get("provider_preset") or DEFAULT_PROVIDER_PRESET).strip() or DEFAULT_PROVIDER_PRESET
    extra_prompt = str(raw.get("extra_prompt") or "").strip()

    return AIConfig(
        enabled=_as_bool(raw.get("enabled")) if "enabled" in raw else env_cfg.enabled,
        base_url=base_url or DEFAULT_BASE_URL,
        model=model or DEFAULT_MODEL,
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
    row = (
        db.execute(select(SystemConfig).where(SystemConfig.config_key == MONITOR_AI_CONFIG_KEY).limit(1))
        .scalars()
        .first()
    )
    if row is None:
        # 兼容旧 key 迁移
        legacy_raw = _read_db_raw(db)
        row = SystemConfig(
            config_key=MONITOR_AI_CONFIG_KEY,
            config_json=json.dumps(legacy_raw or {}, ensure_ascii=False),
        )
        db.add(row)
        db.flush()

    raw: dict[str, Any] = {}
    if row.config_json:
        try:
            parsed = json.loads(row.config_json)
            if isinstance(parsed, dict):
                raw = parsed
        except Exception:
            raw = {}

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
    if "base_url" in payload and payload["base_url"] is not None:
        raw["base_url"] = validate_base_url(str(payload["base_url"]))
    if "model" in payload and payload["model"] is not None:
        raw["model"] = str(payload["model"]).strip() or DEFAULT_MODEL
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

    row.config_json = json.dumps(raw, ensure_ascii=False)
    db.flush()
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
    except Exception:
        return None
    return parsed if isinstance(parsed, dict) else None


def _post_chat_completions(
    cfg: AIConfig,
    messages: list[dict[str, str]],
    *,
    temperature: float = 0.0,
    max_tokens: int = DEFAULT_MAX_TOKENS,
    use_response_format: bool = True,
) -> tuple[requests.Response | None, str]:
    """发一次 OpenAI 兼容 chat/completions；若网关报 response_format 不支持则自动不带它重试一次。"""
    try:
        safe_base = validate_base_url(cfg.base_url)
    except ValueError as exc:
        return None, str(exc)
    url = f"{safe_base}/chat/completions"
    headers = {
        "Authorization": f"Bearer {cfg.api_key}",
        "Content-Type": "application/json",
    }
    payload: dict[str, Any] = {
        "model": cfg.model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    if use_response_format:
        payload["response_format"] = {"type": "json_object"}
    try:
        response = requests.post(url, headers=headers, json=payload, timeout=cfg.timeout, allow_redirects=False)
    except Exception as exc:
        logger.warning("AI chat/completions 请求失败：%s", exc)
        return None, "请求失败：无法连接目标接口（请检查地址、网络或超时设置）"

    if 300 <= response.status_code < 400:
        return None, f"目标接口返回重定向 HTTP {response.status_code}（安全策略已禁止自动跳转）"

    if use_response_format and response.status_code == 400 and "response_format" in (response.text or "").lower():
        payload.pop("response_format", None)
        try:
            response = requests.post(url, headers=headers, json=payload, timeout=cfg.timeout, allow_redirects=False)
        except Exception as exc:
            logger.warning("AI chat/completions 重试失败：%s", exc)
            return None, "重试请求失败：无法连接目标接口"

    return response, ""


def chat_json(
    messages: list[dict[str, str]],
    *,
    config: AIConfig | None = None,
    temperature: float = 0.0,
    max_tokens: int = DEFAULT_MAX_TOKENS,
) -> dict[str, Any] | None:
    """调 OpenAI 兼容接口拿一个 JSON 对象；任何异常都返回 None（不抛）。"""
    cfg = config or load_ai_config()
    if not cfg.available:
        return None

    response, err = _post_chat_completions(cfg, messages, temperature=temperature, max_tokens=max_tokens)
    if response is None:
        logger.warning("AI %s（降级继续）", err)
        return None

    if response.status_code >= 400:
        logger.warning("AI 返回 %s（降级继续）：%s", response.status_code, (response.text or "")[:300])
        return None

    try:
        body = response.json()
        content = ((body.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
    except Exception as exc:
        logger.warning("AI 响应解析失败（降级继续）：%s", exc)
        return None

    parsed = _extract_json(str(content))
    if parsed is None:
        logger.warning("AI 未返回合法 JSON（降级继续）：%s", str(content)[:200])
    return parsed


def test_ai_connection(config: AIConfig) -> dict[str, Any]:
    """主动测试 AI 接口连通性与 JSON 输出能力（不受 enabled 开关限制，失败也返回 ok=False 结构）。"""
    model = (config.model or "").strip()
    api_key = (config.api_key or "").strip()
    try:
        base_url = validate_base_url(config.base_url)
    except ValueError as exc:
        msg = str(exc)
        return {"ok": False, "latency_ms": 0, "model": model, "sample": "", "error": msg, "message": msg, "raw_reply": "", "parsed": None}
    if not model:
        msg = "请先填写模型名称（Model）"
        return {"ok": False, "latency_ms": 0, "model": model, "sample": "", "error": msg, "message": msg, "raw_reply": "", "parsed": None}
    if not api_key:
        msg = "请先填写 API Key（或配置对应环境变量）"
        return {"ok": False, "latency_ms": 0, "model": model, "sample": "", "error": msg, "message": msg, "raw_reply": "", "parsed": None}

    probe_cfg = AIConfig(
        enabled=True,
        base_url=base_url,
        model=model,
        api_key=api_key,
        timeout=min(float(config.timeout or 20.0), 20.0),
    )
    probe_messages = [{"role": "user", "content": '只回 JSON：{"ping":1}'}]
    started = time.perf_counter()
    response, err = _post_chat_completions(
        probe_cfg,
        probe_messages,
        temperature=0.0,
        max_tokens=32,
        use_response_format=False,
    )
    latency_ms = int((time.perf_counter() - started) * 1000)

    if response is None:
        return {"ok": False, "latency_ms": latency_ms, "model": model, "sample": "", "error": err, "message": err, "raw_reply": "", "parsed": None}

    if response.status_code >= 400:
        # 不直接回显任意远端响应体，避免被利用为 SSRF 响应读取器
        msg = f"网关返回 HTTP {response.status_code}（请检查 API Key、模型名与接口权限）"
        return {
            "ok": False,
            "latency_ms": latency_ms,
            "model": model,
            "sample": "",
            "error": msg,
            "message": msg,
            "raw_reply": "",
            "parsed": None,
        }

    try:
        body = response.json()
        if not isinstance(body, dict) or not isinstance(body.get("choices"), list):
            raise ValueError("缺少 choices 字段")
        content = str(((body.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
    except Exception:
        msg = "目标响应不是合法的 OpenAI Chat Completions JSON 格式"
        return {
            "ok": False,
            "latency_ms": latency_ms,
            "model": model,
            "sample": "",
            "error": msg,
            "message": msg,
            "raw_reply": "",
            "parsed": None,
        }

    parsed = _extract_json(content)
    if parsed is None:
        msg = "接口已连通，但模型未返回合法 JSON 对象"
        return {
            "ok": False,
            "latency_ms": latency_ms,
            "model": str(body.get("model") or model),
            "sample": content[:120],
            "error": msg,
            "message": msg,
            "raw_reply": content[:120],
            "parsed": None,
        }

    actual_model = str(body.get("model") or model)
    return {
        "ok": True,
        "latency_ms": latency_ms,
        "model": actual_model,
        "sample": content[:120],
        "error": None,
        "message": f"连接成功（耗时 {latency_ms} ms，模型 {actual_model}）",
        "raw_reply": content[:120],
        "parsed": parsed,
    }


def fetch_ai_models(config: AIConfig) -> dict[str, Any]:
    """尝试从 OpenAI 兼容网关拉取 `/models` 列表（部分中转/服务商不支持时会温和提示）。"""
    api_key = (config.api_key or "").strip()
    try:
        base_url = validate_base_url(config.base_url)
    except ValueError as exc:
        msg = str(exc)
        return {"ok": False, "models": [], "error": msg, "message": msg}
    if not api_key:
        msg = "请先填写 API Key"
        return {"ok": False, "models": [], "error": msg, "message": msg}

    url = f"{base_url}/models"
    headers = {"Authorization": f"Bearer {api_key}"}
    try:
        response = requests.get(url, headers=headers, timeout=min(float(config.timeout or 15.0), 15.0), allow_redirects=False)
    except Exception as exc:
        logger.warning("拉取 AI 模型列表失败：%s", exc)
        msg = "拉取模型列表失败：无法连接目标网关（请检查地址与网络连通性）"
        return {"ok": False, "models": [], "error": msg, "message": msg}

    if 300 <= response.status_code < 400:
        msg = f"网关返回重定向 HTTP {response.status_code}（安全策略已禁止自动跳转）"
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
                if isinstance(item, dict) and item.get("id"):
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


SYSTEM_PROMPT = """你是影视文件名识别助手。用户会给你一个网盘里的视频文件名（可能还有目录路径）和 TMDB 候选列表。
你的任务：判断它属于哪部作品，并从候选中挑出正确的 tmdb_id。
规则：
1) 忽略字幕组/压制组名前缀（[xxx]、【xxx】）、清晰度/编码/音轨/HDR 等标记、发布组后缀（-NTb）。
2) 综艺：识别「第N期 / 第YYYYMMDD期」，输出 kind="show"，episode=期数（YYYYMMDD 原样填）。
3) 剧集：识别 SxxExx / 第N集；若是整季合集（只有 Sxx 或 COMPLETE 而无集号），kind="season_pack"，season=Sxx，episode=null。
4) 中文名和英文名混在一起时，取能对上候选的那个；简称要展开成候选里的正名。
5) 若候选中没有匹配的，tmdb_id=null，并在 reason 说明。
只输出一个 JSON 对象，不要 markdown、不要解释。字段：
{"kind":"movie|episode|season_pack|show|unknown","title":"正名","tmdb_id":"字符串或null","season":null,"episode":null,"year":null,"confidence":0.0,"reason":"一句话"}"""

# AI 输出里的 kind → 我们内部的 media_type / is_pack 映射
AI_KINDS = ("movie", "episode", "season_pack", "show", "unknown")


def build_identify_messages(
    *,
    file_name: str,
    parent_dir: str = "",
    candidates: list[dict[str, Any]] | None = None,
    extra_prompt: str = "",
) -> list[dict[str, str]]:
    """构造识别用的对话。

    刻意把候选列表一起喂进去：模型只做「选择 + 拆字段」，不让它凭记忆报 tmdb_id。
    """
    brief = [
        {
            "tmdb_id": str(item.get("tmdb_id") or item.get("id") or ""),
            "title": item.get("title") or item.get("name") or "",
            "original_title": item.get("original_title") or item.get("original_name") or "",
            "year": item.get("year") or "",
            "media_type": item.get("media_type") or "",
        }
        for item in (candidates or [])
        if isinstance(item, dict)
    ]
    base = str(file_name or "").replace("\\", "/").rsplit("/", 1)[-1]
    if parent_dir:
        user = f"文件名：{base}\n目录：{parent_dir}\nTMDB 候选：{json.dumps(brief, ensure_ascii=False)}"
    else:
        user = f"文件名：{base}\nTMDB 候选：{json.dumps(brief, ensure_ascii=False)}"
    system = SYSTEM_PROMPT
    if extra_prompt and extra_prompt.strip():
        system = f"{SYSTEM_PROMPT}\n\n补充规则：\n{extra_prompt.strip()}"
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]


def identify_with_ai(
    *,
    file_name: str,
    parent_dir: str = "",
    candidates: list[dict[str, Any]] | None = None,
    config: AIConfig | None = None,
) -> dict[str, Any] | None:
    """跑一次 AI 识别；返回 None 表示 AI 不可用或结果不可信（调用方保持原结果）。

    返回结构（内部约定）：
        {kind, media_type, is_pack, tmdb_id, season, episode, confidence, title, year, reason}
    """
    cfg = config or load_ai_config()
    if not cfg.available:
        return None

    trimmed = list(candidates or [])[: max(1, cfg.max_candidates)]
    parsed = chat_json(
        build_identify_messages(
            file_name=file_name,
            parent_dir=parent_dir,
            candidates=trimmed,
            extra_prompt=cfg.extra_prompt,
        ),
        config=cfg,
    )
    if not parsed:
        return None

    try:
        confidence = float(parsed.get("confidence") or 0)
    except (TypeError, ValueError):
        confidence = 0.0
    if confidence < cfg.min_confidence:
        logger.info("AI 置信度不足（%.2f < %.2f），保持原识别结果", confidence, cfg.min_confidence)
        return None

    kind = str(parsed.get("kind") or "").strip().lower()
    if kind not in AI_KINDS:
        legacy = str(parsed.get("media_type") or "").strip().lower()
        kind = "movie" if legacy == "movie" else ("episode" if legacy == "tv" else "unknown")

    def _int_or_none(key: str) -> int | None:
        value = parsed.get(key)
        if value in (None, "", "null", "None"):
            return None
        try:
            return int(float(value))
        except (TypeError, ValueError):
            return None

    def _str_or_none(key: str) -> str | None:
        value = parsed.get(key)
        if value in (None, "", "null", "None"):
            return None
        return str(value).strip() or None

    if kind == "movie":
        media_type: str | None = "movie"
    elif kind in ("episode", "season_pack", "show"):
        media_type = "tv"
    else:
        media_type = None

    return {
        "kind": kind,
        "media_type": media_type,
        "is_pack": kind == "season_pack",
        "is_variety": kind == "show",
        "tmdb_id": _str_or_none("tmdb_id"),
        "season": _int_or_none("season"),
        "episode": _int_or_none("episode"),
        "confidence": confidence,
        "title": _str_or_none("title"),
        "year": _int_or_none("year"),
        "reason": (parsed.get("reason") or "").strip(),
    }


__all__ = [
    "AI_KINDS",
    "AIConfig",
    "MONITOR_AI_CONFIG_KEY",
    "SYSTEM_PROMPT",
    "build_identify_messages",
    "chat_json",
    "fetch_ai_models",
    "identify_with_ai",
    "load_ai_config",
    "mask_api_key",
    "normalize_base_url",
    "save_ai_config",
    "test_ai_connection",
    "validate_base_url",
]
