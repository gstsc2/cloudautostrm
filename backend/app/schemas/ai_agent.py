"""v2.29.0 AI 智能体（Agent）Pydantic 请求/响应模型。"""

from __future__ import annotations

from pydantic import BaseModel, Field


class AgentSettingsUpdateIn(BaseModel):
    enabled: bool | None = None
    use_shared_ai_config: bool | None = None
    provider_preset: str | None = Field(default=None, max_length=64)
    base_url: str | None = Field(default=None, max_length=512)
    model: str | None = Field(default=None, max_length=128)
    model_override: str | None = Field(default=None, max_length=128)
    api_key: str | None = Field(default=None, max_length=512)
    clear_api_key: bool = False
    timeout: float | None = Field(default=None, ge=10.0, le=300.0)
    temperature: float | None = Field(default=None, ge=0.0, le=1.5)
    max_tool_steps: int | None = Field(default=None, ge=1, le=15)
    auto_execute_medium: bool | None = None
    system_prompt_extra: str | None = Field(default=None, max_length=2000)
    mascot_skin: str | None = Field(default=None, max_length=32)
    mascot_size: int | None = Field(default=None, ge=48, le=160)
    mascot_mobile_size: int | None = Field(default=None, ge=40, le=120)


class AgentSettingsTestIn(BaseModel):
    use_shared_ai_config: bool | None = None
    base_url: str | None = Field(default=None, max_length=512)
    model: str | None = Field(default=None, max_length=128)
    model_override: str | None = Field(default=None, max_length=128)
    api_key: str | None = Field(default=None, max_length=512)


class AgentSessionCreateIn(BaseModel):
    title: str | None = Field(default=None, max_length=180)


class AgentChatIn(BaseModel):
    content: str = Field(default="", max_length=8000)
    images: list[str] = Field(default_factory=list, max_length=3)


class AgentApprovalRejectIn(BaseModel):
    reason: str | None = Field(default=None, max_length=500)
