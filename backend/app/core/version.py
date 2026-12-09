"""cloudautostrm 应用版本与品牌元数据单一来源。"""

from __future__ import annotations

import os
import re
from urllib.parse import urlparse

APP_BRAND = "cloudautostrm"
APP_VERSION = "v2.61.0"
APP_GITHUB_REPO = "hufangchao123/cloudautostrm"
APP_GITHUB_URL = f"https://github.com/{APP_GITHUB_REPO}"
APP_TELEGRAM_GROUP_URL = "https://t.me/cloudautostrm"
APP_TELEGRAM_GROUP_HANDLE = "@cloudautostrm"

_GITHUB_SEG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$")
_TG_HANDLE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{3,31}$")
_TG_INVITE_PLUS_RE = re.compile(r"^\+[A-Za-z0-9_-]{8,64}$")
_TG_INVITE_JOINCHAT_RE = re.compile(r"^joinchat/[A-Za-z0-9_-]{8,64}$")
_TG_ALLOWED_HOSTS = frozenset({"t.me", "telegram.me"})
_MAX_TG_URL_LEN = 128


def _has_control_or_space(val: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in val)


def _is_valid_github_segment(seg: str) -> bool:
    if not seg or seg in (".", "..") or ".." in seg or seg.startswith(".") or seg.endswith("."):
        return False
    return bool(_GITHUB_SEG_RE.match(seg))


def get_github_repo() -> str:
    """返回项目 GitHub 仓库（owner/repo），支持环境变量 APP_GITHUB_REPO 覆盖（严格防穿越与大小写规范化）。"""
    raw = str(os.getenv("APP_GITHUB_REPO") or "").strip()
    if not raw or len(raw) > 256 or _has_control_or_space(raw):
        return APP_GITHUB_REPO

    path_part = raw
    if "://" in raw:
        parsed = urlparse(raw)
        if (
            parsed.scheme.lower() not in ("http", "https")
            or parsed.netloc.lower() != "github.com"
            or parsed.query
            or parsed.fragment
            or parsed.params
        ):
            return APP_GITHUB_REPO
        path_part = parsed.path

    cleaned = path_part.strip("/")
    if cleaned.lower().endswith(".git"):
        cleaned = cleaned[:-4]
    parts = cleaned.split("/")
    if len(parts) != 2:
        return APP_GITHUB_REPO
    owner, repo = parts[0], parts[1]
    if _is_valid_github_segment(owner) and _is_valid_github_segment(repo):
        return f"{owner}/{repo}"
    return APP_GITHUB_REPO


def get_github_url() -> str:
    return f"https://github.com/{get_github_repo()}"


def get_telegram_group_url() -> str:
    """返回项目 Telegram 交流群地址，支持环境变量 APP_TELEGRAM_GROUP_URL 覆盖（设为空串或 none 可关闭）。

    仅放行 `https://t.me/` 或 `https://telegram.me/` 单段公开 handle 或合法私密邀请路径，
    拒绝空白/换行/控制符/query/fragment/多段路径欺骗与超长输入。
    """
    env_raw = os.getenv("APP_TELEGRAM_GROUP_URL")
    if env_raw is None:
        return APP_TELEGRAM_GROUP_URL

    val = env_raw.strip()
    if not val or val.lower() in ("none", "off", "0", "false"):
        return ""
    if len(val) > _MAX_TG_URL_LEN or _has_control_or_space(val):
        return ""
    if val.startswith("@"):
        handle = val[1:]
        return f"https://t.me/{handle}" if _TG_HANDLE_RE.match(handle) else ""

    parsed = urlparse(val)
    host = parsed.netloc.lower()
    if (
        parsed.scheme.lower() != "https"
        or host not in _TG_ALLOWED_HOSTS
        or parsed.params
        or parsed.query
        or parsed.fragment
        or "//" in parsed.path
    ):
        return ""

    path = parsed.path.strip("/")
    if not path:
        return ""
    if _TG_HANDLE_RE.match(path) or _TG_INVITE_PLUS_RE.match(path) or _TG_INVITE_JOINCHAT_RE.match(path):
        return f"https://{host}/{path}"
    return ""


def get_telegram_group_handle() -> str:
    """从群地址提取 @handle（仅单段公开群返回 @xxx，私密邀请链接返回原 URL，关闭或非法时返回空串）。"""
    url = get_telegram_group_url()
    if not url:
        return ""
    path = urlparse(url).path.strip("/")
    if path and "/" not in path and _TG_HANDLE_RE.match(path):
        return f"@{path}"
    return url
