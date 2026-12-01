"""cloudautostrm 应用版本与品牌元数据单一来源。"""

from __future__ import annotations

import os
import re

APP_BRAND = "cloudautostrm"
APP_VERSION = "v2.37.15"
APP_GITHUB_REPO = "hufangchao123/cloudautostrm"
APP_GITHUB_URL = f"https://github.com/{APP_GITHUB_REPO}"

_GITHUB_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def get_github_repo() -> str:
    """返回项目 GitHub 仓库（owner/repo），支持环境变量 APP_GITHUB_REPO 覆盖。"""
    raw = str(os.getenv("APP_GITHUB_REPO") or "").strip().strip("/")
    if raw.lower().startswith(("https://github.com/", "http://github.com/")):
        raw = raw.split("github.com/", 1)[1].strip("/")
    if raw.endswith(".git"):
        raw = raw[:-4]
    if _GITHUB_REPO_RE.match(raw):
        return raw
    return APP_GITHUB_REPO


def get_github_url() -> str:
    return f"https://github.com/{get_github_repo()}"
