from __future__ import annotations

from dataclasses import dataclass
import re
from urllib.parse import urlparse

from sqlalchemy.orm import Session

from app.core.net_safety import mask_secrets
from app.core.outbound import build_proxies
from app.services.notifications.settings import get_runtime_notification_config

_TG_BOT_TOKEN_PATH_RE = re.compile(r"/bot\d+:[^/\s\"'<>]+")


def sanitize_telegram_error(raw: str | None) -> str:
    """脱敏 Telegram 请求异常中的明文 Bot Token 与代理凭据，绝不落库或透给前端。"""
    txt = str(raw or "").strip()
    if not txt:
        return ""
    txt = _TG_BOT_TOKEN_PATH_RE.sub("/bot***", txt)
    return mask_secrets(txt)


def humanize_telegram_error(raw: str | None) -> str:
    """将底层 Telegram / requests / 代理错误翻译为可操作的中文诊断说明。"""
    safe = sanitize_telegram_error(raw)
    if not safe:
        return ""
    low = safe.lower()
    if "chat not found" in low:
        return "Bot Token 与网络均正常，但发送给管理员失败（chat not found）：请先在 Telegram 里搜索打开你的机器人并发送一次 /start，再重新点击测试。"
    if "bot was blocked by the user" in low:
        return "Bot 连接正常，但被管理员账号拉黑：请在 Telegram 中解除对该机器人的屏蔽并发送 /start。"
    if "unauthorized" in low or "401" in low:
        return "Bot Token 无效或已被撤销（401 Unauthorized）：请核对 @BotFather 生成的完整 Token。"
    if "terminated by other getupdates" in low or "409" in low:
        return "轮询冲突（409 Conflict）：同一个 Bot Token 正在被其他实例/程序使用，请停止另一处运行。"
    if "proxyerror" in low or "unable to connect to proxy" in low or "cannot connect to proxy" in low:
        return f"代理服务器连接失败：请检查代理协议（http/socks5）、主机 IP、端口是否正确，以及代理软件是否开启「允许局域网连接」。（详情：{safe[:180]}）"
    if "network is unreachable" in low or "network unreachable" in low or "errno 101" in low or "failed to establish a new connection" in low or "connection refused" in low:
        return f"无法连接 Telegram 服务器（网络不可达/连接被拒）：国内网络需配置可用代理（可在下方单独填写，或留空自动继承「设置 → 出站代理」）。（详情：{safe[:180]}）"
    if "timed out" in low or "timeout" in low:
        return f"连接 Telegram 超时：请检查代理节点是否可用或尝试更换代理协议/端口。（详情：{safe[:180]}）"
    return safe[:260]


@dataclass(frozen=True)
class TelegramBotConfig:
    token: str
    user_id: int
    api_host: str
    channel_enabled: bool
    proxy_scheme: str
    proxy_host: str
    proxy_port: str
    proxy_auth: str
    fallback_proxy_url: str = ""
    proxy_source: str = "direct"

    @property
    def enabled(self) -> bool:
        return bool(self.channel_enabled and self.token and self.user_id)

    @property
    def proxy_summary(self) -> str:
        if self.proxy_source == "telegram" and self.proxy_host and self.proxy_port:
            sch = self.proxy_scheme or "http"
            return f"专属代理（{sch}://{self.proxy_host}:{self.proxy_port}）"
        if self.proxy_source == "outbound_proxy" and self.fallback_proxy_url:
            p = urlparse(self.fallback_proxy_url)
            host_port = f"{p.hostname}:{p.port}" if p.port else (p.hostname or "")
            return f"全局出站代理（{p.scheme}://{host_port}）"
        return "直连（未配置代理）"


def load_telegram_bot_config(db: Session) -> TelegramBotConfig:
    config = get_runtime_notification_config(db)
    token = str(config.get("TG_BOT_TOKEN") or "").strip()
    user_id_raw = str(config.get("TG_USER_ID") or "").strip()
    api_host = (str(config.get("TG_API_HOST") or "").strip() or "https://api.telegram.org").rstrip("/")
    channel_enabled_map = config.get("__channel_enabled")
    channel_enabled = True
    if isinstance(channel_enabled_map, dict) and "telegram" in channel_enabled_map:
        channel_enabled = bool(channel_enabled_map.get("telegram"))
    proxy_scheme = str(config.get("TG_PROXY_SCHEME") or "").strip()
    proxy_host = str(config.get("TG_PROXY_HOST") or "").strip()
    proxy_port = str(config.get("TG_PROXY_PORT") or "").strip()
    proxy_auth = str(config.get("TG_PROXY_AUTH") or "").strip()

    fallback_proxy_url = ""
    proxy_source = "direct"
    if proxy_host and proxy_port:
        proxy_source = "telegram"
    else:
        global_proxies = build_proxies("", target_url=api_host, db=db)
        if global_proxies and global_proxies.get("https"):
            fallback_proxy_url = str(global_proxies["https"])
            proxy_source = "outbound_proxy"

    try:
        user_id = int(user_id_raw)
    except Exception:
        user_id = 0
    return TelegramBotConfig(
        token=token,
        user_id=user_id,
        api_host=api_host,
        channel_enabled=channel_enabled,
        proxy_scheme=proxy_scheme,
        proxy_host=proxy_host,
        proxy_port=proxy_port,
        proxy_auth=proxy_auth,
        fallback_proxy_url=fallback_proxy_url,
        proxy_source=proxy_source,
    )
