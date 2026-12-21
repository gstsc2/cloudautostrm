"""Bounded, credential-free search providers and their lightweight health checks."""
from __future__ import annotations

import abc
import base64
from concurrent.futures import CancelledError, FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from html.parser import HTMLParser
import json
import logging
import os
import re
from threading import BoundedSemaphore, Lock
from time import monotonic
from typing import Any
from urllib.parse import urlsplit

from cachetools import TTLCache
import requests

from app.core import net_safety
from app.core.errors import bad_request
from app.core.net_safety import safe_http_request_bounded, validate_outbound_url
from app.core.outbound import build_proxies, load_outbound_proxy_config, _upgrade_socks_remote_dns
from app.core.subscription_http import needs_local_dns
from app.extensions.adapters.adapter_factory import AdapterFactory
from app.services.community_rules_bundle import get_compiled_community_rules, valid_tg_channel
from app.services.drive_type_aliases import normalize_drive_type


@dataclass
class ProviderResult:
    items: list[dict[str, Any]] = field(default_factory=list)
    new_token: str | None = None
    error: str | None = None
    error_class: str | None = None
    detail_debug: str | None = None
    elapsed_ms: int | None = None
    status_code: int | None = None
    retry_after_seconds: float | None = None


class SearchProvider(abc.ABC):
    """资源搜索源插件基类。

    新增搜索源时实现本类并调用 register_provider 注册，
    无需修改 fetch_task_suggestions 主流程。
    """

    key: str = ""
    display_name: str = ""
    default_enabled: bool = False
    # 允许通过 update_source 写入的配置字段（明文字段）
    config_fields: tuple[str, ...] = ()
    # 仅在非空时写入且不通过 list_sources 回显的敏感字段
    secret_fields: tuple[str, ...] = ()
    # list_sources 对外回显的配置字段
    public_fields: tuple[str, ...] = ()
    # 默认适用网盘/能力范围（空元组表示全部网盘均生效；如 ("115", "magnet") 表示仅在涉及 115 或离线磁力时调用）
    default_drive_scopes: tuple[str, ...] = ()

    @abc.abstractmethod
    def search(
        self,
        keyword: str,
        deep: int,
        *,
        drive_type: str | None = None,
        drive_types: list[str] | None = None,
        config: dict[str, Any] | None = None,
    ) -> ProviderResult:
        """执行搜索。

        drive_type：单一强制网盘类型（已指定账号或已知分享链接类型）。
        drive_types：候选网盘类型集合（通常为当前可用网盘账号类型）。
        不支持按类型检索的源可忽略这两个参数，结果会在汇总层统一过滤。
        """
        ...


@dataclass(frozen=True, slots=True)
class TgWebChannelSpec:
    username: str          # t.me/<username>（严格匹配 ^[A-Za-z][A-Za-z0-9_]{3,31}$）
    label: str             # 前端明牌展示的中文说明（零黑话）
    drives: tuple[str, ...]  # 主力覆盖网盘类型，空元组表示全网盘综合

DEFAULT_TG_WEB_CHANNEL_SPECS: tuple[TgWebChannelSpec, ...] = (
    # 1. 综合多网盘高活聚合频道（始终优先）
    TgWebChannelSpec("tgsearchers3", "综合多网盘资源聚合", ("quark", "115", "aliyun", "cloud189", "123pan", "uc", "baidu")),
    TgWebChannelSpec("sharepan", "综合影视网盘分享", ("quark", "aliyun", "baidu", "uc", "123pan")),
    TgWebChannelSpec("yunpanpan", "全网盘影视日更", ("quark", "aliyun", "baidu", "uc")),
    # 2. 115 网盘 & 原盘磁力主力频道
    TgWebChannelSpec("Channel_Shares_115", "115 影视原盘分享", ("115", "magnet")),
    TgWebChannelSpec("Lsp115", "115 热门影视合集", ("115", "magnet")),
    # 3. 夸克 & UC 网盘主力频道
    TgWebChannelSpec("ucquark", "夸克与 UC 双盘日更", ("quark", "uc")),
    TgWebChannelSpec("Quark_Movies", "夸克 4K 影视资源", ("quark",)),
    TgWebChannelSpec("pankuake_share", "夸克热门剧集分享", ("quark",)),
    # 4. 天翼 189 网盘主力频道
    TgWebChannelSpec("tianyirigeng", "天翼云盘影视日更", ("cloud189",)),
    TgWebChannelSpec("cloud189_group", "天翼云盘高清资源", ("cloud189",)),
    # 5. 123 云盘主力频道
    TgWebChannelSpec("xx123pan", "123 云盘影视分享", ("123pan",)),
    TgWebChannelSpec("zyfb123", "123 云盘综合剧集", ("123pan",)),
    # 6. 阿里云盘 / 百度网盘 / 迅雷云盘频道
    TgWebChannelSpec("Aliyun_4K_Movies", "阿里云盘 4K 影视", ("aliyun",)),
    TgWebChannelSpec("bdwpzhpd", "百度网盘影视综合", ("baidu",)),
    TgWebChannelSpec("yunpanxunlei", "迅雷云盘影视资源", ("xunlei",)),
)

DEFAULT_MIKAN_MIRRORS = ("https://mikanime.tv", "https://mikanani.me")
MAX_TG_WEB_CHANNELS_PER_SEARCH = 12
_PROXY_HINT = "国内网络直连无法访问 Telegram 公开频道，请在「系统设置 → 出站代理」开启代理，或停用此搜索源"
_STATE_LOCK = Lock()
_DEAD_TG_WEB_CHANNELS = TTLCache(maxsize=256, ttl=6 * 3600)
_NET_ENDPOINT_PROTO_CACHE = TTLCache(maxsize=64, ttl=6 * 3600)
_PREFERRED_MIKAN_MIRROR = DEFAULT_MIKAN_MIRRORS[0]
_FETCH_SLOTS = BoundedSemaphore(6)  # includes outstanding reads after a caller leaves


def clear_tg_web_dead_channels():
    with _STATE_LOCK:
        _DEAD_TG_WEB_CHANNELS.clear()


def reset_builtin_search_state():
    global _PREFERRED_MIKAN_MIRROR
    with _STATE_LOCK:
        _DEAD_TG_WEB_CHANNELS.clear()
        _NET_ENDPOINT_PROTO_CACHE.clear()
        _PREFERRED_MIKAN_MIRROR = DEFAULT_MIKAN_MIRRORS[0]


def _channel_tokens(raw):
    if not raw.startswith(("[", "{")):
        return re.split(r"[\s,，;；]+", raw)
    entries = json.loads(raw)
    if isinstance(entries, dict):
        entries = next((entries[k] for k in ("channels", "list", "data") if k in entries), None)
    if not isinstance(entries, list) or not entries:
        raise ValueError("Expected channels")
    return [(x.get("id") or x.get("username") or x.get("channel")) if isinstance(x, dict) else x
            for x in entries]


def parse_tg_web_channels_config(raw_server: str | None, *, validate_strict: bool = False) -> tuple[list[str], set[str], str]:
    raw = str(raw_server or "").strip()
    if not raw:
        return [], set(), "default"
    try:
        tokens = [x for x in _channel_tokens(raw) if x != ""]
        if not tokens or not all(isinstance(t, str) and t.strip() for t in tokens):
            raise ValueError("Empty channel")
        delta = all(t.startswith(("+", "-")) for t in tokens)
        names, excluded = {}, set()
        for token in tokens:
            name = token[1:] if token.startswith(("+", "-")) else token
            link = re.fullmatch(r"(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me)/(?:s/)?([^/]+)/?", name, re.I)
            name = link[1] if link else name.removeprefix("@")
            if not valid_tg_channel(name):
                raise ValueError("Invalid channel")
            if token.startswith("-"):
                excluded.add(name.lower())
            else:
                names.setdefault(name.lower(), name)
            if len(names) + len(excluded) > 30:
                raise ValueError("Too many channels")
        if not delta and not names.keys() - excluded:
            raise ValueError("Empty channel list")
        return list(names.values()), excluded, "delta" if delta else "explicit"
    except (ValueError, RecursionError) as exc:
        if validate_strict:
            raise bad_request("RESOURCE_SEARCH_SOURCE_INVALID", "请填写有效的公开频道名、@频道名、t.me 链接或 CloudSaver 频道清单，最多 30 个") from exc
        return [], set(), "explicit"


def resolve_builtin_tg_web_channels():
    rules = get_compiled_community_rules()
    blocked = {n.lower() for n in rules.tg_web_disabled_channels}
    names = {}
    for name in [*(s.username for s in DEFAULT_TG_WEB_CHANNEL_SPECS), *rules.tg_web_channels]:
        if name.lower() not in blocked:
            names.setdefault(name.lower(), name)
    return list(names.values())


def resolve_effective_tg_web_channels(raw_server=None, *, drive_type=None, drive_types=None):
    names, excluded, mode = parse_tg_web_channels_config(raw_server)
    active = {dt for dt in (normalize_drive_type(x) for x in (drive_types or ())) if dt}
    if drive_type:
        norm_dt = normalize_drive_type(drive_type)
        if norm_dt:
            active.add(norm_dt)
    if mode != "explicit":
        drives = {s.username.lower(): s.drives for s in DEFAULT_TG_WEB_CHANNEL_SPECS}
        defaults = resolve_builtin_tg_web_channels()
        if active:
            # Prefer the broad aggregator followed by drive-specific channels.
            # General channels still cover drives with no dedicated entry.
            def priority(name):
                tags = drives.get(name.lower(), ())
                if not tags or len(tags) >= 6:
                    return 0
                if len(tags) > 2:
                    return 2
                return 1 if active.intersection(tags) else 3

            defaults = sorted((n for n in defaults if priority(n) < 3), key=priority)
        names = names + defaults
    out = {}
    for n in names:
        if n.lower() not in excluded:
            out.setdefault(n.lower(), n)
    return list(out.values())


def normalize_builtin_server(key, raw):
    if key == "tg_web":
        names, excluded, mode = parse_tg_web_channels_config(raw, validate_strict=True)
        return "\n".join([*(("+" if mode == "delta" else "") + n for n in names),
                          *("-" + n for n in sorted(excluded))])
    addresses = [s.strip() for s in re.split(r"[\r\n,，;；]+", raw) if s.strip()]
    if not 1 <= len(addresses) <= (5 if key == "net" else 1):
        raise bad_request("RESOURCE_SEARCH_SOURCE_INVALID", "请填写一个镜像地址或最多五个聚合地址")
    try:
        for url in addresses:
            parts = urlsplit(url)
            if parts.username is not None or parts.query or parts.fragment or "\\" in url:
                raise ValueError("Expected public address")
            validate_outbound_url(url, allow_loopback=False)
    except ValueError as exc:
        raise bad_request("RESOURCE_SEARCH_SOURCE_INVALID", "请检查公开服务地址，地址中不能包含账号、密码或额外参数") from exc
    return "\n".join(dict.fromkeys(s.rstrip("/") for s in addresses))


def _tg_proxy(cfg):
    target = "https://t.me"
    if cfg is None:
        cfg = load_outbound_proxy_config()
    proxies = build_proxies("", target_url=target, override_cfg=cfg)
    if proxies:
        return proxies, "outbound_proxy", "已使用系统出站代理"
    if not cfg.get("enabled") and not requests.utils.should_bypass_proxies(target, no_proxy=None):
        for key in ("HTTPS_PROXY", "ALL_PROXY", "HTTP_PROXY"):
            raw = (os.getenv(key.lower()) or os.getenv(key) or "").strip()
            if raw:
                return {"https": _upgrade_socks_remote_dns(raw)}, "env_proxy", "已使用容器代理"
    return None, "direct", "当前为直连网络"


def detect_tg_web_proxy_status(outbound_cfg=None):
    return _tg_proxy(outbound_cfg)[1:]


def tg_web_metadata(server, outbound_cfg):
    mode, summary = detect_tg_web_proxy_status(outbound_cfg)
    return dict(default_channels=resolve_builtin_tg_web_channels(),
                default_channel_labels={s.username: s.label for s in DEFAULT_TG_WEB_CHANNEL_SPECS},
                effective_channels_count=len(resolve_effective_tg_web_channels(server)),
                proxy_mode=mode, proxy_summary=summary)


_HARD_SPAM_RE = re.compile(
    r"澳门新葡京|开云体育|亚博体育|六合彩|USDT\s*跑分|同城约炮|"
    r"(?:解压(?:码|密码)|提取密码).{0,12}(?:关注公众号|加微信|付费获取|群公告)|"
    r"(?:关注公众号|加微信|付费获取).{0,12}(?:解压(?:码|密码)|提取密码)", re.I | re.S)
_URL = re.compile(r'(?:https?://|magnet:\?)[^\s<>"，。；【】]+', re.I)
_BOUNDARY = re.compile(r"https?://|magnet:\?|\n\s*\n|(?:夸克|阿里|百度|115|天翼|移动|123|UC|迅雷|光鸭|磁力)\s*(?:网盘|云盘)?\s*[:：]", re.I)
_PROMO = re.compile(r"📢|关注(?:频道|公众号)|防失联|商务合作|投稿(?:机器人|联系)|备用群")


def is_hard_spam_search_entry(title: str, content: str) -> bool:
    return bool(_HARD_SPAM_RE.search(f"{title} {content}"))


class _TelegramWebPageParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.has_channel_container = False
        self.posts = []
        self.depth = self.message = self.text_depth = 0
        self.href = self.stamp = ""
        self.parts = []

    def handle_starttag(self, tag, attrs):
        attr = dict(attrs)
        classes = set((attr.get("class") or "").split())
        if classes & {"tgme_channel_history", "tgme_channel_info", "tgme_widget_message"}:
            self.has_channel_container = True
        if tag == "div":
            self.depth += 1
            if "tgme_widget_message" in classes:
                self.message, self.parts, self.stamp = self.depth, [], ""
            if self.message and "tgme_widget_message_text" in classes:
                self.text_depth = self.depth
        if self.message and tag == "time":
            self.stamp = attr.get("datetime") or ""
        if self.text_depth:
            if tag == "br":
                self.parts.append("\n")
            elif tag == "a":
                url = attr.get("href") or ""
                if _URL.fullmatch(url) and AdapterFactory.get_drive_type_by_url(url):
                    self.href = url
                    self.anchor = len(self.parts)

    def handle_data(self, data):
        if self.text_depth:
            self.parts.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self.href:
            label = "".join(self.parts[self.anchor:])
            if _URL.search(label):
                del self.parts[self.anchor:]
            self.parts.append(f" {self.href} ")
            self.href = ""
        if self.text_depth and tag in ("p", "div"):
            self.parts.append("\n")
        if tag == "div":
            if self.depth == self.text_depth:
                self.text_depth = 0
            if self.message and self.depth == self.message:
                self.posts.append(("".join(self.parts), self.stamp))
                self.message, self.href = 0, ""
            self.depth = max(0, self.depth - 1)


def parse_tg_web_html(html_text: str, *, channel: str, keyword: str = "") -> tuple[bool, list[dict[str, Any]]]:
    from app.services.resource_search_providers import _iso_to_cst
    from app.services.resource_share_identity import sanitize_share_url

    parser = _TelegramWebPageParser()
    parser.feed(html_text)
    parser.close()
    items = []
    for body, stamp in parser.posts:
        if is_hard_spam_search_entry("", body):
            continue
        text = "\n".join(line.strip() for line in body.splitlines() if not _PROMO.search(line))
        match = re.search(r"(?:名称|片名|剧名|标题)\s*[:：]\s*([^\n]+)", text)
        lines = _URL.sub("", text).splitlines()
        title = match[1] if match else next((s.strip() for s in lines if s.strip()), keyword)
        title = _URL.sub("", title).strip() or keyword
        for link in _URL.finditer(text):
            tail = _BOUNDARY.split(text[link.end():link.end()+64], 1)[0]
            url = sanitize_share_url(f"{link[0]} {tail}")
            drive = AdapterFactory.get_drive_type_by_url(url)
            if drive and len(url) <= 2048:
                items.append(dict(taskname=title[:512], shareurl=url, content=text[:2048],
                                  datetime=_iso_to_cst(stamp), channel=f"@{channel}",
                                  source="Telegram 公开频道", source_key="tg_web", drive_type=drive))
            if len(items) >= 150:
                return True, items
    return parser.has_channel_container, items


class _Budget:
    """Also bound DNS, queueing and trickling responses beyond socket timeouts."""
    def __init__(self, cfg):
        self.cancel = cfg.get("_cancel_event")
        self.end = min(monotonic() + 9.95, cfg.get("_deadline") or float("inf"))
        self.stopped = False
        self.started = False

    def check(self):
        if self.stopped or (self.cancel is not None and self.cancel.is_set()):
            raise CancelledError()
        if monotonic() >= self.end:
            raise TimeoutError("搜索超时")

    def submit(self, pool, fn, *args):
        self.check()
        while not _FETCH_SLOTS.acquire(timeout=.03):
            self.check()
        try:
            self.check()
            future = pool.submit(fn, self, *args)
        except BaseException:
            _FETCH_SLOTS.release()
            raise
        future.add_done_callback(lambda _: _FETCH_SLOTS.release())
        return future

    def completed(self, futures):
        pending = set(futures)
        try:
            while pending:
                self.check()
                ready, pending = wait(pending, timeout=.03, return_when=FIRST_COMPLETED)
                for fut in ready:
                    self.check()
                    yield fut.result()
        finally:
            for fut in pending:
                fut.cancel()


def _get(budget, url, proxies, *, tg=False, probe=False, params=None, read=6, redirects=0):
    budget.check()
    if tg and urlsplit(url).hostname != "t.me":
        raise ValueError("无效频道地址")
    budget.started = True
    return safe_http_request_bounded(
        requests, "GET", url, params=params, proxies=proxies or ({"https": ""} if tg else None), timeout=(3.5, read),
        headers={"User-Agent": "Mozilla/5.0", "Accept": "text/html" if tg else "application/json, application/rss+xml, application/xml, */*"},
        max_bytes=(1 if tg and probe else 2) * 1024 * 1024, max_redirects=redirects,
        return_redirect=tg, check_active=budget.check, allow_loopback=False,
        allow_private_networks=False, resolve_dns=needs_local_dns(url, proxies),
    )


def _limited(response):
    from app.services.resource_search_providers import _extract_retry_after_from_response

    return ProviderResult(error="请求过于频繁，已暂停一段时间", error_class="RateLimited", status_code=429,
                          retry_after_seconds=_extract_retry_after_from_response(response) or 60.0)


def _tg_fetch(budget, channel, keyword, proxies):
    try:
        response, data = _get(budget, f"https://t.me/s/{channel}", proxies, tg=True, probe=not keyword,
                              params={"q": keyword} if keyword else None, read=6 if keyword else 5)
    except (requests.RequestException, ValueError) as exc:
        network = isinstance(exc, (requests.ConnectionError, requests.Timeout)) or "地址" in str(exc) or "域名" in str(exc)
        return channel, ProviderResult(error="频道暂时无法访问", error_class="Network" if network else "InvalidResponse")
    budget.check()
    status = response.status_code
    if status == 429:
        return channel, _limited(response)
    if status == 304:
        return channel, ProviderResult(status_code=status)
    if status == 200:
        text = data.decode("utf-8", "replace")
        valid, items = parse_tg_web_html(text, channel=channel, keyword=keyword)
        if valid:
            return channel, ProviderResult(items=items, status_code=status)
        dead = "tgme_page" in text
    elif status in (301, 302, 303, 307, 308):
        # US-P2-02: 带 ?q= 搜索触发的临时 302 跳转不宜直接封禁频道 6 小时，仅在无关键词探活时判为未开放预览
        if keyword:
            dead = False
        else:
            location = response.headers.get("Location") or response.headers.get("location", "")
            try:
                dest = urlsplit(location)
                dead = bool(location) and dest.hostname in (None, "t.me") and not dest.path.startswith("/s/")
            except ValueError:
                dead = False
    else:
        dead = status == 404
    if dead:
        return channel, ProviderResult(error="频道暂未开放预览，请检查频道清单", error_class="InvalidConfig", status_code=status)
    return channel, ProviderResult(error="暂时无法读取公开频道", error_class="InvalidResponse", status_code=status)


class TgWebProvider(SearchProvider):
    key = "tg_web"
    display_name = "Telegram 公开频道"
    default_enabled = False
    config_fields = public_fields = ("server",)
    default_drive_scopes = ()

    def search(self, keyword, deep, *, drive_type=None, drive_types=None, config=None):
        cfg = config or {}
        budget = _Budget(cfg)
        channels = resolve_effective_tg_web_channels(cfg.get("server"), drive_type=drive_type, drive_types=drive_types)
        with _STATE_LOCK:
            healthy = [n for n in channels if n.lower() not in _DEAD_TG_WEB_CHANNELS]
        limit = (MAX_TG_WEB_CHANNELS_PER_SEARCH if deep else 6) if keyword else 1
        targets = healthy[:limit]
        if not targets:
            if not channels and keyword:
                return ProviderResult()
            return ProviderResult(error="暂无可访问的公开频道，请检查频道清单", error_class="InvalidConfig")
        proxies, _, label = _tg_proxy(cfg.get("_outbound_proxy_cfg"))
        deadline = budget.end
        pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="tg-web-fetch")
        entries, failures = {}, []
        unavailable = None
        rate_limited = None
        try:
            for start in range(0, len(targets), 3):
                wave = targets[start:start+3]
                if not start and not proxies:
                    budget.end = min(deadline, monotonic() + 4.15)
                futures = [budget.submit(pool, _tg_fetch, n, keyword, proxies) for n in wave]
                for channel, result in budget.completed(futures):
                    if result.error_class == "InvalidConfig":
                        unavailable = result
                        with _STATE_LOCK:
                            _DEAD_TG_WEB_CHANNELS[channel.lower()] = "unavailable"
                    elif result.status_code == 429:
                        # US-P0-03: 记录 429 并等本波其余在途频道收口后停止后续波次，保留同波已成功频道结果
                        rate_limited = rate_limited or result
                    elif result.error:
                        failures.append(result)
                    else:
                        entries[channel] = result
                if rate_limited is not None:
                    break
                if not start and len(failures) == len(wave) and all(f.error_class == "Network" for f in failures):
                    break
                budget.end = deadline
        except TimeoutError:
            if not budget.started:
                return ProviderResult(error="搜索繁忙，请稍后重试", error_class="Busy")
            failures.append(ProviderResult(error="公开频道访问超时", error_class="Network"))
        finally:
            budget.stopped = True
            pool.shutdown(wait=False, cancel_futures=True)
        if entries:
            cfg["_probe_message"] = f"连接正常（生效 {len(channels)} 个频道 · {label}）"
            items = [item for n in targets if n in entries for item in entries[n].items]
            status = 304 if all(r.status_code == 304 for r in entries.values()) else 200
            return ProviderResult(items=items, status_code=status)
        if rate_limited is not None:
            return rate_limited
        if failures:
            if not proxies and all(f.error_class == "Network" for f in failures):
                return ProviderResult(error=_PROXY_HINT, error_class="ProxyRequired", retry_after_seconds=180.0)
            return failures[0]
        return unavailable


def _feed_call(cfg, fn, *args):
    budget = _Budget(cfg)
    pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="builtin-feed")
    try:
        future = budget.submit(pool, fn, cfg, *args)
        return next(budget.completed([future]))
    except TimeoutError:
        return ProviderResult(error="搜索超时，请稍后重试", error_class="timeout" if budget.started else "Busy")
    finally:
        budget.stopped = True
        pool.shutdown(wait=False, cancel_futures=True)


class MikanProvider(SearchProvider):
    key = "mikan"
    display_name = "蜜柑动漫"
    default_enabled = False
    config_fields = public_fields = ("server",)
    default_drive_scopes = ("115", "magnet")

    def search(self, keyword, deep, *, drive_type=None, drive_types=None, config=None):
        from app.services.resource_search_providers import _effective_provider_scopes, _provider_drive_allowed

        if not _provider_drive_allowed(drive_type, drive_types, _effective_provider_scopes(self, config)):
            return ProviderResult()
        return _feed_call(config or {}, self._fetch, keyword)

    def _fetch(self, budget, cfg, keyword):
        global _PREFERRED_MIKAN_MIRROR
        from app.services.resource_search_providers import _parse_xml_magnet_items

        custom = str(cfg.get("server") or "").strip().rstrip("/")
        mirrors = [custom] if custom else sorted(DEFAULT_MIKAN_MIRRORS, key=lambda m: m != _PREFERRED_MIKAN_MIRROR)
        error = "蜜柑动漫连接失败，请检查镜像地址或网络"
        status = None
        for mirror in mirrors:
            proxies = build_proxies("subreq", target_url=mirror, override_cfg=cfg.get("_outbound_proxy_cfg"))
            try:
                response, data = _get(budget, mirror + "/RSS/Search", proxies, redirects=1,
                                      params={"searchstr": keyword})
                status = response.status_code
                if status in (204, 304):
                    return ProviderResult(status_code=status)
                if status == 429:
                    return _limited(response)
                if "challenge" in str(getattr(response, "headers", {}).get("cf-mitigated", "")).lower():
                    error = "上游返回网页拦截页，无法读取订阅内容"
                    continue
                if status != 200:
                    continue
                budget.check()
                try:
                    items = _parse_xml_magnet_items(data.decode("utf-8-sig", "replace"), source_label=self.display_name)
                except ValueError as exc:
                    error = str(exc) if str(exc).startswith(("上游返回", "订阅内容")) else "蜜柑动漫返回的订阅格式异常"
                    continue
                budget.check()
                if not custom:
                    with _STATE_LOCK:
                        _PREFERRED_MIKAN_MIRROR = mirror
                cfg["_probe_message"] = f"连接正常（镜像 {urlsplit(mirror).hostname}）"
                return ProviderResult(items=items[:300], status_code=status)
            except (requests.RequestException, ValueError) as exc:
                logging.getLogger(__name__).debug("Mikan mirror unavailable: %s", type(exc).__name__)
                continue
        return ProviderResult(error=error, error_class="MirrorUnavailable", status_code=status)


def _endpoints(cfg):
    raw = str(cfg.get("server") or "").strip()
    if not raw:
        raw = base64.b64decode("aHR0cHM6Ly9wYW5zZWFyY2guMTIzY2YudG9w").decode()
        raw += "\n" + os.getenv("RESOURCE_SEARCH_NET_ENDPOINTS", "")
    return list(dict.fromkeys(x.strip().rstrip("/") for x in re.split(r"[,，;；\r\n]+", raw) if x.strip()))[:5]


def _protocols(endpoint):
    for suffix in ("/api/search", "/task_suggestions"):
        if endpoint.endswith(suffix):
            return [(endpoint, suffix)]
    with _STATE_LOCK:
        preferred = _NET_ENDPOINT_PROTO_CACHE.get(endpoint, "/task_suggestions")
    return [(endpoint + suffix, suffix) for suffix in sorted(("/task_suggestions", "/api/search"), key=lambda x: x != preferred)]


class NetSearchProvider(SearchProvider):
    key = "net"
    display_name = "内置聚合"
    default_enabled = False
    config_fields = public_fields = ("server",)
    default_drive_scopes = ()

    def search(self, keyword, deep, *, drive_type=None, drive_types=None, config=None):
        return _feed_call(config or {}, self._fetch, keyword, deep, [drive_type] if drive_type else drive_types)

    def _fetch(self, budget, cfg, keyword, deep, drives):
        from app.services.resource_search_providers import (
            DEFAULT_PANSOU_CLOUD_TYPES, _pansou_cloud_types, _sanitize_provider_error, extract_net_search_items,
        )
        from app.services.resource_share_identity import sanitize_share_url

        cloud_types = _pansou_cloud_types(drives) or list(DEFAULT_PANSOU_CLOUD_TYPES)
        params = {"/task_suggestions": {"q": keyword.lower(), "d": str(deep)},
                  "/api/search": {"kw": keyword, "cloud_types": ",".join(cloud_types),
                                  "res": "merge", "refresh": deep == 1}}
        empty_status = limited = status = None
        error, cls = "内置聚合连接失败，请检查服务地址或网络", "ConnectionError"
        for endpoint in _endpoints(cfg):
            proxies = build_proxies("subreq", target_url=endpoint, override_cfg=cfg.get("_outbound_proxy_cfg"))
            for url, protocol in _protocols(endpoint):
                try:
                    response, data = _get(budget, url, proxies, params=params[protocol], read=8)
                except (requests.RequestException, ValueError) as exc:
                    logging.getLogger(__name__).debug("Net endpoint unavailable: %s", type(exc).__name__)
                    break
                status = response.status_code
                if status in (204, 304):
                    empty_status = empty_status or status
                    break
                if status in (404, 405):
                    continue
                if status == 429:
                    limited = _limited(response)
                    break
                if status != 200:
                    break
                budget.check()
                try:
                    payload = json.loads(data.decode("utf-8-sig"))
                except (ValueError, RecursionError):
                    error, cls = "内置聚合响应格式异常（非 JSON）", "InvalidJsonResponse"
                    continue
                items = extract_net_search_items(payload)
                budget.check()
                if items is None:
                    error, cls = "内置聚合响应格式异常", "InvalidResponseSchema"
                    continue
                with _STATE_LOCK:
                    _NET_ENDPOINT_PROTO_CACHE[endpoint] = protocol
                clean = []
                for item in items:
                    budget.check()
                    if is_hard_spam_search_entry(item.get("taskname"), item.get("content")):
                        continue
                    link = sanitize_share_url(item.get("shareurl"))
                    if link and len(link) <= 2048:
                        item.update(shareurl=link, source=self.display_name, source_key=self.key,
                                    taskname=str(item.get("taskname") or item.get("content") or "")[:512])
                        clean.append(item)
                        if len(clean) == 300:
                            break
                if clean:
                    return ProviderResult(items=clean, status_code=status)
                empty_status = status
                break
        if empty_status:
            return ProviderResult(status_code=empty_status)
        if limited:
            return limited
        message, cls, _ = _sanitize_provider_error(self.display_name, error, key=self.key, error_class=cls)
        return ProviderResult(error=message, error_class=cls, status_code=status)


def probe_builtin_or_feed_provider_health(provider, cfg, entry):
    """Use the same protocol, validation, deadlines and mirror selection as search."""
    if provider.key in ("torznab", "magnet_rss"):
        torznab = provider.key == "torznab"
        server = str(cfg.get("server") or "").strip()
        params = {"t": "caps"} if torznab else {}
        if torznab and cfg.get("token"):
            params["apikey"] = cfg["token"]
        if not torznab:
            server = next(u.strip().replace("{q}", "1080p") for u in re.split(r"[,;\r\n]+", server)
                          if u.strip().lower().startswith(("http://", "https://")))
        proxies = build_proxies("subreq", target_url=server, override_cfg=cfg.get("_outbound_proxy_cfg"))
        resp, body = net_safety.safe_http_request_bounded(
            requests, "GET", server, params=params, proxies=proxies, timeout=6,
            max_bytes=2 * 1024 * 1024, max_redirects=0, allow_loopback=None,
            resolve_dns=needs_local_dns(server, proxies),
        )
        code = int(getattr(resp, "status_code", 0) or 0)
        if code == 429:
            return _limited(resp)
        if code >= 500:
            resp.raise_for_status()
        if code in (401, 403):
            entry.update(ok=False, error="认证失败或 API Key 无效", error_class="AuthFailed")
            return None
        if code >= 400 or code < 200:
            entry.update(ok=False, error=f"接口返回异常（HTTP {code}）", error_class="InvalidResponse")
            return None
        text = body.decode("utf-8", "replace")[:4096]
        low = text.lower()
        if re.search(r"<!doctype\s+html|<html\b|cf-chl-|/cdn-cgi/challenge-platform", low, re.I):
            entry.update(ok=False, error="上游返回网页拦截页，无法读取订阅内容", error_class="CloudflareChallenge")
            return None
        if torznab and re.search(r"<error\b[^>]*code=", low, re.I):
            m_code = re.search(r"<error\b[^>]*code=[\"']?(\d+)", low, re.I)
            err_num = int(m_code.group(1)) if m_code else 0
            if 100 <= err_num < 200:
                entry.update(ok=False, error="Torznab API Key 无效或未授权", error_class="AuthFailed")
            else:
                entry.update(ok=False, error="Torznab 接口返回错误响应", error_class="InvalidResponse")
            return None
        entry.update(ok=True, message="连接正常")
        return None
    query = {"tg_web": "", "mikan": "1080p", "net": "沙丘"}[provider.key]
    result = provider.search(query, 0, config=cfg)
    if result.error:
        if result.error_class in ("InvalidConfig", "Busy"):
            entry.update(ok=False, error=result.error)
            return None
        return result
    count = len(result.items)
    entry.update(ok=True, message=cfg.get("_probe_message") or f"连接正常（{count} 条）")
    if provider.key == "net":
        entry["item_count"] = count
    return None
