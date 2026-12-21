from __future__ import annotations

from dataclasses import dataclass
import re
from urllib.parse import urlparse

from sqlalchemy.orm import Session

from app.core.net_safety import mask_secrets
from app.core.outbound import build_telegram_proxy_url, describe_telegram_proxy
from app.models.notification_setting import NotificationSetting
from app.services.notifications.settings import DEFAULT_NOTIFICATION_SETTING_ID, load_notification_config

_TG_BOT_TOKEN_PATH_RE = re.compile(r"/bot\d+:[^/\s\"'<>]+")


def sanitize_telegram_error(raw: str | None) -> str:
    """脱敏 Telegram 请求异常中的明文 Bot Token 与代理凭据，绝不落库或透给前端。"""
    txt = str(raw or "").strip()
    if not txt:
        return ""
    txt = _TG_BOT_TOKEN_PATH_RE.sub("/bot***", txt)
    return mask_secrets(txt)


def is_telegram_local_db_error(raw: str | None) -> bool:
    """判断异常是否源自本地 SQLite/SQLAlchemy 锁竞争或连接池繁忙（与出站代理无关）。"""
    safe = sanitize_telegram_error(raw)
    if not safe:
        return False
    low = safe.lower()
    db_markers = (
        "sqlite3.operationalerror",
        "database is locked",
        "database table is locked",
        "database schema is locked",
        "sqlalchemy.exc",
        "queuepool limit",
        "lock wait timeout",
    )
    return any(m in low for m in db_markers)


def is_telegram_api_business_error(raw: str | None) -> bool:
    """判断异常是否属于 Telegram API 已连通并返回的业务/Token 错误（如 409 Conflict / 401 / chat not found）。"""
    safe = sanitize_telegram_error(raw)
    if not safe:
        return False
    low = safe.lower()
    network_markers = (
        "proxyerror",
        "unable to connect to proxy",
        "cannot connect to proxy",
        "network is unreachable",
        "network unreachable",
        "errno 101",
        "failed to establish a new connection",
        "connection refused",
        "connection aborted",
        "connection reset",
        "timed out",
        "timeout",
        "name or service not known",
        "temporary failure in name resolution",
        "gaierror",
        "sslerror",
        "max retries exceeded",
    )
    if any(m in low for m in network_markers):
        return False
    api_markers = (
        "409",
        "conflict",
        "terminated by other getupdates",
        "can't use getupdates",
        "webhook",
        "401",
        "unauthorized",
        "chat not found",
        "bot was blocked",
        "403",
        "forbidden",
        "bad request",
        "not found",
        "429",
        "too many requests",
    )
    return any(m in low for m in api_markers)


def classify_telegram_poll_error(raw: str | None) -> str:
    """将 Telegram 轮询异常归为稳定粗粒度类别，供连续失败防抖与长冷却去重。"""
    safe = sanitize_telegram_error(raw)
    low = safe.lower()
    if is_telegram_local_db_error(safe):
        return "db_busy"
    if "terminated by other getupdates" in low or "can't use getupdates" in low or "409" in low:
        return "conflict_409"
    if "unauthorized" in low or "401" in low:
        return "auth_error"
    if (
        "proxyerror" in low
        or "unable to connect to proxy" in low
        or "cannot connect to proxy" in low
        or "timed out" in low
        or "timeout" in low
        or "ssl" in low
        or "connection aborted" in low
        or "connectionreseterror" in low
        or "remote disconnected" in low
        or "remotedisconnected" in low
        or "broken pipe" in low
        or "eof occurred" in low
        or "network is unreachable" in low
        or "network unreachable" in low
        or "errno 101" in low
        or "failed to establish a new connection" in low
        or "connection refused" in low
        or "max retries exceeded" in low
    ):
        return "network_proxy"
    return "other"


def humanize_telegram_error(raw: str | None) -> str:
    """将底层 Telegram / requests / 代理错误翻译为可操作的中文诊断说明（先判网络/代理错误再判业务码）。"""
    safe = sanitize_telegram_error(raw)
    if not safe:
        return ""
    low = safe.lower()
    if is_telegram_local_db_error(safe):
        return f"本地数据库写入繁忙（常见于后台正在执行全量扫盘或 STRM 同步），与出站代理无关，稍后将自动重试恢复。（详情：{safe[:160]}）"
    if "proxyerror" in low or "unable to connect to proxy" in low or "cannot connect to proxy" in low:
        return f"代理服务器连接失败：请检查代理协议（http / socks5h）、主机 IP、端口及认证是否正确，以及代理软件是否开启「允许局域网连接」。（详情：{safe[:180]}）"
    if (
        "connection aborted" in low
        or "connectionreseterror" in low
        or "remote disconnected" in low
        or "remotedisconnected" in low
        or "broken pipe" in low
        or "eof occurred" in low
    ):
        return "代理或网络中途断开连接：请检查出站代理节点稳定性，后台将自动退避重连。"
    if "network is unreachable" in low or "network unreachable" in low or "errno 101" in low or "failed to establish a new connection" in low or "connection refused" in low:
        return f"无法连接 Telegram 服务器（网络不可达/连接被拒）：如宿主机未配置透明代理，请前往「设置 → 出站代理」开启代理（SOCKS5 推荐 socks5h:// 走远端 DNS 防污染）。（详情：{safe[:180]}）"
    if "timed out" in low or "timeout" in low or "ssl" in low:
        return f"连接 Telegram 超时或 TLS 握手失败：请检查代理节点是否可用，若使用 SOCKS5 代理请确认支持远端域名解析（socks5h://）。（详情：{safe[:180]}）"
    if "chat not found" in low:
        return "Bot Token 与网络均正常，但发送给管理员失败（chat not found）：请先在 Telegram 里搜索打开你的机器人并发送一次 /start，再重新点击测试。"
    if "bot was blocked by the user" in low:
        return "Bot 连接正常，但被管理员账号拉黑：请在 Telegram 中解除对该机器人的屏蔽并发送 /start。"
    if "unauthorized" in low or "401" in low:
        return "已连通 Telegram API，但 Bot Token 无效或已被撤销（401 Unauthorized）：请核对 @BotFather 生成的完整 Token。"
    if "terminated by other getupdates" in low or "can't use getupdates" in low or "409" in low:
        return "轮询冲突（409 Conflict）：已连通 Telegram API，但同一个 Bot Token 正在被其他实例/程序使用或仍设置了 Webhook，请停止旧实例或执行 /deleteWebhook 后重试。"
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
    proxy_summary_override: str = ""

    @property
    def enabled(self) -> bool:
        return bool(self.channel_enabled and self.token and self.user_id)

    @property
    def proxy_summary(self) -> str:
        if self.proxy_summary_override:
            return self.proxy_summary_override
        if self.proxy_source == "outbound_proxy" and self.fallback_proxy_url:
            p = urlparse(self.fallback_proxy_url)
            host_port = f"{p.hostname}:{p.port}" if p.port else (p.hostname or "")
            return f"出站代理（{p.scheme}://{host_port}）"
        return "直连（沿用容器/宿主机网络，兼容透明代理）"


def load_telegram_bot_config(db: Session) -> TelegramBotConfig:
    setting = db.get(NotificationSetting, DEFAULT_NOTIFICATION_SETTING_ID)
    config = load_notification_config(setting) if setting else {}
    token = str(config.get("TG_BOT_TOKEN") or "").strip()
    user_id_raw = str(config.get("TG_USER_ID") or "").strip()
    api_host = (str(config.get("TG_API_HOST") or "").strip() or "https://api.telegram.org").rstrip("/")
    channel_enabled_map = config.get("__channel_enabled")
    channel_enabled = True
    if isinstance(channel_enabled_map, dict) and "telegram" in channel_enabled_map:
        channel_enabled = bool(channel_enabled_map.get("telegram"))

    # 统一使用全局「设置 → 出站代理」，不再使用 Telegram 独立代理配置
    fallback_proxy_url = build_telegram_proxy_url(db, target_url=api_host)
    proxy_source, proxy_summary_text = describe_telegram_proxy(db, target_url=api_host)

    try:
        user_id = int(user_id_raw)
    except Exception:
        user_id = 0
    return TelegramBotConfig(
        token=token,
        user_id=user_id,
        api_host=api_host,
        channel_enabled=channel_enabled,
        proxy_scheme="",
        proxy_host="",
        proxy_port="",
        proxy_auth="",
        fallback_proxy_url=fallback_proxy_url,
        proxy_source=proxy_source,
        proxy_summary_override=proxy_summary_text,
    )
