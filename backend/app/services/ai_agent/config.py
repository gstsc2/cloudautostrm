"""v2.29.0 AI 智能体 API 配置管理（复用「AI 识别」或独立覆写，Fernet 透明加密落库）。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
import time
from typing import Any

import requests
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.net_safety import is_same_origin
from app.services.system_config_store import read_config_raw, write_config_raw
from app.services.monitor_organize.ai_provider import (
    DEFAULT_BASE_URL,
    DEFAULT_MODEL,
    _is_masked_placeholder,
    load_ai_config,
    mask_api_key,
    normalize_base_url,
    post_openai_compatible,
    validate_base_url,
)

logger = logging.getLogger(__name__)

AI_AGENT_CONFIG_KEY = "ai_agent_settings"

AGENT_PROVIDER_PRESETS: list[dict[str, str]] = [
    {"id": "deepseek", "label": "DeepSeek 官方", "base_url": "https://api.deepseek.com/v1", "model": "deepseek-chat"},
    {"id": "openai", "label": "OpenAI 官方", "base_url": "https://api.openai.com/v1", "model": "gpt-4o-mini"},
    {"id": "opencode_zen", "label": "OpenCode Zen", "base_url": "https://opencode.ai/zen/v1", "model": "kimi-k2.5-free"},
    {"id": "opencode_go", "label": "OpenCode Go", "base_url": "https://opencode.ai/zen/go/v1", "model": "deepseek-v4-flash"},
    {"id": "openrouter", "label": "OpenRouter", "base_url": "https://openrouter.ai/api/v1", "model": "anthropic/claude-sonnet-4"},
    {"id": "dashscope", "label": "阿里云百炼 (Qwen)", "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1", "model": "qwen-plus"},
    {"id": "siliconflow", "label": "硅基流动", "base_url": "https://api.siliconflow.cn/v1", "model": "deepseek-ai/DeepSeek-V3"},
    {"id": "zhipu", "label": "智谱 GLM", "base_url": "https://open.bigmodel.cn/api/paas/v4", "model": "glm-4-plus"},
    {"id": "ollama", "label": "本地 Ollama", "base_url": "http://127.0.0.1:11434/v1", "model": "qwen2.5:14b"},
    {"id": "custom", "label": "自定义 OpenAI 兼容网关", "base_url": "", "model": ""},
]


def _utc_iso(dt: datetime | None = None) -> str:
    cur = dt or datetime.now(timezone.utc)
    if cur.tzinfo is None:
        cur = cur.replace(tzinfo=timezone.utc)
    else:
        cur = cur.astimezone(timezone.utc)
    return cur.isoformat().replace("+00:00", "Z")


@dataclass(slots=True)
class AgentConfig:
    enabled: bool = True
    use_shared_ai_config: bool = True
    provider_preset: str = "custom"
    base_url: str = ""
    model: str = ""
    model_override: str = ""
    api_key: str = ""
    timeout: float = 90.0
    temperature: float = 0.2
    max_tool_steps: int = 8
    auto_execute_medium: bool = False
    system_prompt_extra: str = ""
    mascot_skin: str = ""
    mascot_size: int | None = None
    mascot_mobile_size: int | None = None
    # 有效解析值（复用共享 AI 配置时回填）
    effective_base_url: str = ""
    effective_model: str = ""
    effective_api_key: str = ""
    effective_source: str = "none"  # shared_ai | independent | none
    shared_ai_available: bool = False
    shared_ai_base_url: str = ""
    shared_ai_model: str = ""
    updated_at: str | None = None
    updated_by: str | None = None

    @property
    def available(self) -> bool:
        return bool(
            self.enabled
            and self.effective_base_url
            and self.effective_model
            and self.effective_api_key
        )

    def describe(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "available": self.available,
            "use_shared_ai_config": self.use_shared_ai_config,
            "provider_preset": self.provider_preset,
            "base_url": self.base_url,
            "model": self.model,
            "model_override": self.model_override,
            "has_api_key": bool(self.api_key),
            "api_key_masked": mask_api_key(self.api_key),
            "effective_base_url": self.effective_base_url,
            "effective_model": self.effective_model,
            "effective_has_api_key": bool(self.effective_api_key),
            "effective_api_key_masked": mask_api_key(self.effective_api_key),
            "effective_source": self.effective_source,
            "shared_ai_available": self.shared_ai_available,
            "shared_ai_base_url": self.shared_ai_base_url,
            "shared_ai_model": self.shared_ai_model,
            "timeout": self.timeout,
            "temperature": self.temperature,
            "max_tool_steps": self.max_tool_steps,
            "auto_execute_medium": self.auto_execute_medium,
            "system_prompt_extra": self.system_prompt_extra,
            "mascot_skin": self.mascot_skin,
            "mascot_size": self.mascot_size,
            "mascot_mobile_size": self.mascot_mobile_size,
            "presets": AGENT_PROVIDER_PRESETS,
            "updated_at": self.updated_at,
            "updated_by": self.updated_by,
        }


def _read_raw(db: Session) -> dict[str, Any]:
    parsed = read_config_raw(db, AI_AGENT_CONFIG_KEY)
    return dict(parsed) if isinstance(parsed, dict) else {}


def load_agent_config(db: Session) -> AgentConfig:
    raw = _read_raw(db)
    shared = load_ai_config(db)

    enabled = bool(raw.get("enabled", True))
    use_shared = bool(raw.get("use_shared_ai_config", True))
    preset = str(raw.get("provider_preset") or "custom").strip() or "custom"
    own_base_url = normalize_base_url(str(raw.get("base_url") or ""))
    own_model = str(raw.get("model") or "").strip()
    model_override = str(raw.get("model_override") or "").strip()
    own_api_key = str(raw.get("api_key") or "").strip()

    try:
        timeout = max(10.0, min(300.0, float(raw.get("timeout", 90.0))))
    except (TypeError, ValueError):
        timeout = 90.0
    try:
        temperature = max(0.0, min(1.5, float(raw.get("temperature", 0.2))))
    except (TypeError, ValueError):
        temperature = 0.2
    try:
        max_tool_steps = max(1, min(15, int(raw.get("max_tool_steps", 8))))
    except (TypeError, ValueError):
        max_tool_steps = 8

    auto_execute_medium = bool(raw.get("auto_execute_medium", False))
    system_prompt_extra = str(raw.get("system_prompt_extra") or "").strip()
    mascot_skin = str(raw.get("mascot_skin") or "").strip()[:32]
    mascot_size: int | None = None
    if raw.get("mascot_size") is not None:
        try:
            mascot_size = max(72, min(156, int(raw["mascot_size"])))
        except (TypeError, ValueError):
            mascot_size = None
    mascot_mobile_size: int | None = None
    if raw.get("mascot_mobile_size") is not None:
        try:
            mascot_mobile_size = max(44, min(120, int(raw["mascot_mobile_size"])))
        except (TypeError, ValueError):
            mascot_mobile_size = None

    if use_shared:
        eff_base = normalize_base_url(shared.base_url) if shared.base_url else ""
        eff_model = model_override or str(shared.model or "").strip()
        eff_key = str(shared.api_key or "").strip()
        eff_source = "shared_ai" if (eff_base and eff_model and eff_key) else "none"
    else:
        eff_base = own_base_url or DEFAULT_BASE_URL
        eff_model = own_model or model_override or DEFAULT_MODEL
        eff_key = own_api_key
        eff_source = "independent" if (eff_base and eff_model and eff_key) else "none"

    return AgentConfig(
        enabled=enabled,
        use_shared_ai_config=use_shared,
        provider_preset=preset,
        base_url=own_base_url,
        model=own_model,
        model_override=model_override,
        api_key=own_api_key,
        timeout=timeout,
        temperature=temperature,
        max_tool_steps=max_tool_steps,
        auto_execute_medium=auto_execute_medium,
        system_prompt_extra=system_prompt_extra,
        mascot_skin=mascot_skin,
        mascot_size=mascot_size,
        mascot_mobile_size=mascot_mobile_size,
        effective_base_url=eff_base,
        effective_model=eff_model,
        effective_api_key=eff_key,
        effective_source=eff_source,
        shared_ai_available=bool(shared.base_url and shared.model and shared.api_key),
        shared_ai_base_url=str(shared.base_url or ""),
        shared_ai_model=str(shared.model or ""),
        updated_at=str(raw.get("updated_at") or "").strip() or None,
        updated_by=str(raw.get("updated_by") or "").strip() or None,
    )


def save_agent_config(db: Session, payload: dict[str, Any], *, updated_by: str | None = None) -> AgentConfig:
    raw = _read_raw(db)
    if "enabled" in payload and payload["enabled"] is not None:
        raw["enabled"] = bool(payload["enabled"])
    if "use_shared_ai_config" in payload and payload["use_shared_ai_config"] is not None:
        raw["use_shared_ai_config"] = bool(payload["use_shared_ai_config"])
    if "provider_preset" in payload and payload["provider_preset"] is not None:
        raw["provider_preset"] = str(payload["provider_preset"]).strip()[:64] or "custom"
    old_base_url = str(raw.get("base_url") or "").strip()
    old_api_key = str(raw.get("api_key") or "").strip()
    if "base_url" in payload and payload["base_url"] is not None:
        url_val = str(payload["base_url"]).strip()
        new_base_url = validate_base_url(url_val) if url_val else ""
        if not new_base_url:
            # Phase 4-3 (D-03): 清空 base_url 时同步清除旧 api_key，封堵“先清空再改新主机”两步绕过
            if old_base_url and old_api_key and not payload.get("api_key"):
                raw["api_key"] = ""
        elif old_api_key and (not old_base_url or not is_same_origin(new_base_url, old_base_url)):
            if not payload.get("clear_api_key"):
                raw_in_key = str(payload.get("api_key") or "").strip() if "api_key" in payload else ""
                if "api_key" not in payload or not raw_in_key or _is_masked_placeholder(raw_in_key):
                    raise ValueError("更换 AI 接口地址时必须重新填写 API Key（安全策略禁止将已保存密钥发往其他主机）")
        raw["base_url"] = new_base_url
    if "model" in payload and payload["model"] is not None:
        raw["model"] = str(payload["model"]).strip()[:128]
    if "model_override" in payload and payload["model_override"] is not None:
        raw["model_override"] = str(payload["model_override"]).strip()[:128]
    if "timeout" in payload and payload["timeout"] is not None:
        raw["timeout"] = max(10.0, min(300.0, float(payload["timeout"])))
    if "temperature" in payload and payload["temperature"] is not None:
        raw["temperature"] = max(0.0, min(1.5, float(payload["temperature"])))
    if "max_tool_steps" in payload and payload["max_tool_steps"] is not None:
        raw["max_tool_steps"] = max(1, min(15, int(payload["max_tool_steps"])))
    if "auto_execute_medium" in payload and payload["auto_execute_medium"] is not None:
        raw["auto_execute_medium"] = bool(payload["auto_execute_medium"])
    if "system_prompt_extra" in payload and payload["system_prompt_extra"] is not None:
        raw["system_prompt_extra"] = str(payload["system_prompt_extra"]).strip()[:2000]
    if "mascot_skin" in payload and payload["mascot_skin"] is not None:
        skin_val = "".join(ch for ch in str(payload["mascot_skin"]).strip()[:32] if ch.isalnum() or ch in ("_", "-"))
        raw["mascot_skin"] = skin_val
    if "mascot_size" in payload and payload["mascot_size"] is not None:
        raw["mascot_size"] = max(72, min(156, int(payload["mascot_size"])))
    if "mascot_mobile_size" in payload and payload["mascot_mobile_size"] is not None:
        raw["mascot_mobile_size"] = max(44, min(120, int(payload["mascot_mobile_size"])))

    if payload.get("clear_api_key"):
        raw.pop("api_key", None)
    elif "api_key" in payload and payload["api_key"] is not None:
        key_val = str(payload["api_key"]).strip()
        if not _is_masked_placeholder(key_val):
            raw["api_key"] = key_val

    raw["updated_at"] = _utc_iso()
    if updated_by:
        raw["updated_by"] = str(updated_by).strip()[:64]

    write_config_raw(db, AI_AGENT_CONFIG_KEY, raw, commit=False)
    return load_agent_config(db)


def test_agent_connection(
    db: Session | None,
    override: dict[str, Any] | None = None,
    *,
    cfg: AgentConfig | None = None,
) -> dict[str, Any]:
    """实时探测智能体 LLM 接口连通性与 Tool Calling 兼容度（传预加载 cfg 时零持 DB 连接）。"""
    if cfg is None:
        if db is None:
            raise ValueError("test_agent_connection requires db or preloaded cfg")
        cfg = load_agent_config(db)
    ov = override or {}
    use_shared = bool(ov.get("use_shared_ai_config")) if "use_shared_ai_config" in ov and ov["use_shared_ai_config"] is not None else cfg.use_shared_ai_config

    if use_shared:
        base_url = cfg.shared_ai_base_url or cfg.effective_base_url
        model = str(ov.get("model_override") or "").strip() or cfg.model_override or cfg.shared_ai_model or cfg.effective_model
        api_key = cfg.effective_api_key
    else:
        raw_base = str(ov.get("base_url") or "").strip()
        base_url = validate_base_url(raw_base) if raw_base else (cfg.base_url or cfg.effective_base_url)
        model = str(ov.get("model") or "").strip() or cfg.model or DEFAULT_MODEL
        raw_key = str(ov.get("api_key") or "").strip()
        using_stored_key = not raw_key or _is_masked_placeholder(raw_key)
        old_base = cfg.base_url or cfg.effective_base_url
        if raw_base and using_stored_key and cfg.api_key and old_base and not is_same_origin(base_url, old_base):
            raise ValueError("更换 AI 接口地址测试连接时必须重新填写 API Key（安全策略禁止将已保存密钥发往其他主机）")
        api_key = cfg.api_key if using_stored_key else raw_key

    if not base_url:
        return {"ok": False, "message": "未配置 API 地址（base_url），请先在「设置 → AI 识别」或此处填写"}
    if not api_key:
        return {"ok": False, "message": "未配置 API Key，请先填写有效密钥"}
    if not model:
        return {"ok": False, "message": "未配置模型名称（model）"}

    clean_base = validate_base_url(base_url)
    probe_messages = [
        {"role": "system", "content": "You are a connectivity test assistant. Reply briefly with OK."},
        {"role": "user", "content": "ping"},
    ]
    probe_tools = [
        {
            "type": "function",
            "function": {
                "name": "ping_tool",
                "description": "Connectivity test stub.",
                "parameters": {"type": "object", "properties": {}},
            },
        }
    ]
    started = time.monotonic()
    try:
        data, err, meta = post_openai_compatible(
            base_url=clean_base,
            api_key=api_key,
            model=model,
            messages=probe_messages,
            timeout=min(cfg.timeout, 30.0),
            temperature=0.0,
            max_tokens=32,
            tools=probe_tools,
            tool_choice="none",
            post_fn=requests.post,
        )
        elapsed_ms = int((time.monotonic() - started) * 1000)
        if data is None:
            # 若网关不支持 tools 字段，自动做一次不带 tools 的降级探测以告知用户
            if meta.get("tools_unsupported"):
                data2, _err2, meta2 = post_openai_compatible(
                    base_url=clean_base,
                    api_key=api_key,
                    model=model,
                    messages=[{"role": "user", "content": "Reply OK"}],
                    timeout=20.0,
                    max_tokens=16,
                    post_fn=requests.post,
                )
                if data2 is not None:
                    mode2 = meta2.get("api_mode")
                    mode_note = (
                        "，已自动适配 /responses 接口"
                        if mode2 == "responses"
                        else ("，已自动适配 Anthropic /messages 接口" if mode2 == "anthropic_messages" else "")
                    )
                    return {
                        "ok": True,
                        "latency_ms": int((time.monotonic() - started) * 1000),
                        "model": str(data2.get("model") or model),
                        "base_url": clean_base,
                        "tool_calling_supported": False,
                        "message": f"接口已连通（{model}{mode_note}），但不支持原生 Function Calling，将自动启用 JSON 工具调用兼容模式",
                    }
            return {
                "ok": False,
                "latency_ms": elapsed_ms,
                "model": model,
                "base_url": clean_base,
                "message": err or f"模型接口返回异常（HTTP {meta.get('status_code') or 0}）",
            }
        choices = data.get("choices") or []
        reply = ""
        if choices and isinstance(choices[0], dict):
            msg = choices[0].get("message") or {}
            reply = str(msg.get("content") or "").strip()[:120]
        api_mode = meta.get("api_mode")
        mode_note = (
            "，已自动适配 /responses 接口"
            if api_mode == "responses"
            else ("，已自动适配 Anthropic /messages 接口" if api_mode == "anthropic_messages" else "")
        )
        return {
            "ok": True,
            "latency_ms": elapsed_ms,
            "model": str(data.get("model") or model),
            "base_url": clean_base,
            "tool_calling_supported": True,
            "reply_preview": reply or "OK",
            "message": f"连通成功（{elapsed_ms} ms，模型 {data.get('model') or model}，支持原生工具调用{mode_note}）",
        }
    except Exception as exc:
        return {
            "ok": False,
            "latency_ms": int((time.monotonic() - started) * 1000),
            "model": model,
            "base_url": clean_base,
            "message": f"连接失败：{exc}",
        }
