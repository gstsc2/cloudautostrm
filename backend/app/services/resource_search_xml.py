"""Torznab / RSS 2.0 / Atom XML 磁力解析器与内置磁力源预设。"""

from __future__ import annotations

import logging
import re
from typing import Any
from urllib.parse import quote
import xml.etree.ElementTree as ET

logger = logging.getLogger(__name__)

_MAGNET_LINK_RE = re.compile(r"magnet:\?xt=urn:btih:[a-zA-Z0-9]{32,40}[^\s\"'<>]*", re.IGNORECASE)
_BTIH_BASE32_IN_PATH_RE = re.compile(r"/([A-Z2-7]{32})\.torrent\b", re.I)
_BTIH_HEX_RE = re.compile(r"\b([a-fA-F0-9]{40})\b")

MAGNET_RSS_PRESETS: list[dict[str, str]] = [
    {
        "id": "dmhy",
        "name": "动漫花园（DMHY 关键词 RSS）",
        "url": "https://share.dmhy.org/topics/rss/rss.xml?keyword={q}",
        "kind": "magnet_rss",
        "note": "适合日番/国漫新番磁力搜索与自动追更",
    },
    {
        "id": "nyaa",
        "name": "Nyaa（动漫/日剧磁力 RSS）",
        "url": "https://nyaa.si/?page=rss&q={q}&c=0_0&f=0",
        "kind": "magnet_rss",
        "note": "国际开源 BT 磁力源，需容器可访问外网或配置出站代理",
    },
    {
        "id": "acgnx",
        "name": "末日动漫（AcgnX 磁力 RSS）",
        "url": "https://share.acgnx.se/rss.xml?keyword={q}",
        "kind": "magnet_rss",
        "note": "中文动画/字幕组磁力源",
    },
    {
        "id": "prowlarr",
        "name": "Prowlarr / Jackett Torznab 聚合",
        "url": "http://192.168.1.100:9696/1/api",
        "kind": "torznab",
        "note": "对接自建 Prowlarr 或 Jackett（请改为局域网地址；若同机使用 127.0.0.1 需配置 OUTBOUND_ALLOW_LOOPBACK=true）",
    },
]


def _format_bytes_human(size_bytes: int | None) -> str:
    if not size_bytes or size_bytes <= 0:
        return ""
    val = float(size_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024.0 or unit == "TB":
            return f"{val:.2f} {unit}" if unit != "B" else f"{int(val)} B"
        val /= 1024.0
    return ""


def parse_xml_magnet_items(
    xml_text: str,
    *,
    source_label: str,
    keyword: str = "",
    filter_by_keyword: bool = False,
    iso_to_cst: Any = None,
) -> list[dict[str, Any]]:
    """通用解析 Torznab / RSS 2.0 / Atom XML，提取磁力链接、体积、做种数与发布时间。"""
    xml_text = xml_text.lstrip("\ufeff \r\n\t")
    if re.search(r"<!doctype\s+html|<html\b|cf-chl-|/cdn-cgi/challenge-platform", xml_text[:2048], re.I):
        raise ValueError("上游返回网页拦截页，无法读取订阅内容")
    if re.search(r"<!\s*(?:DOCTYPE|ENTITY)", xml_text, re.I):
        raise ValueError("订阅内容含不安全的文档声明")
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise ValueError("无法解析订阅内容") from exc
    if root.tag.split("}")[-1].lower() not in {"rss", "feed", "rdf"}:
        raise ValueError("返回内容不是有效的订阅源")
    entries = list(root.findall(".//item"))
    if not entries:
        entries = list(root.findall(".//{http://www.w3.org/2005/Atom}entry"))

    kw_tokens = [tok.strip().lower() for tok in re.split(r"\s+", str(keyword or "").strip()) if tok.strip()]
    out: list[dict[str, Any]] = []
    seen_urls: set[str] = set()

    for node in entries:
        title = ""
        pub_date = ""
        size_bytes = 0
        seeders = ""
        magnet_url = ""
        info_hash = ""
        desc_text = ""

        links: list[str] = []
        children = list(node)
        for child in list(node):
            if child.tag.split("}")[-1].lower() == "torrent":
                children.extend(child)
        for child in children:
            tag = str(child.tag or "").split("}")[-1].lower()
            text_val = str(child.text or "").strip()
            if tag == "title" and text_val:
                title = text_val
            elif tag == "link":
                href = str(child.attrib.get("href") or "").strip()
                cand = href or text_val
                if cand.lower().startswith("magnet:?"):
                    magnet_url = cand
                elif cand:
                    links.append(cand)
            elif tag in ("pubdate", "published", "updated") and text_val:
                pub_date = text_val
            elif tag in ("size", "contentlength") and text_val.isdigit():
                size_bytes = int(text_val)
            elif tag == "enclosure":
                enc_url = str(child.attrib.get("url") or "").strip()
                enc_len = str(child.attrib.get("length") or "").strip()
                if enc_url.lower().startswith("magnet:?"):
                    magnet_url = enc_url
                elif enc_url:
                    links.append(enc_url)
                if enc_len.isdigit() and size_bytes <= 0:
                    size_bytes = int(enc_len)
            elif tag == "attr":
                attr_name = str(child.attrib.get("name") or "").strip().lower()
                attr_val = str(child.attrib.get("value") or "").strip()
                if attr_name == "magneturl" and attr_val.lower().startswith("magnet:?"):
                    magnet_url = attr_val
                elif attr_name == "infohash" and attr_val:
                    info_hash = attr_val
                elif attr_name == "size" and attr_val.isdigit() and size_bytes <= 0:
                    size_bytes = int(attr_val)
                elif attr_name == "seeders" and attr_val:
                    seeders = attr_val
            elif tag in ("description", "summary", "guid") and text_val:
                if not magnet_url:
                    m = _MAGNET_LINK_RE.search(text_val)
                    if m:
                        magnet_url = m.group(0)
                if tag in ("description", "summary") and not desc_text:
                    desc_text = text_val[:200]

        if not magnet_url and info_hash:
            dn = quote(title or info_hash, safe="")
            magnet_url = f"magnet:?xt=urn:btih:{info_hash}&dn={dn}"
        if not magnet_url:
            paths = " ".join([*links, desc_text])
            m_hash = _BTIH_HEX_RE.search(paths) or _BTIH_BASE32_IN_PATH_RE.search(paths)
            if m_hash:
                ih = m_hash.group(1)
                magnet_url = f"magnet:?xt=urn:btih:{ih}&dn={quote(title or ih, safe='')}"

        if not magnet_url:
            continue
        if filter_by_keyword and kw_tokens:
            hay = f"{title} {desc_text}".lower()
            if not all(tok in hay for tok in kw_tokens):
                continue

        canon_key = magnet_url.split("&")[0].lower()
        if canon_key in seen_urls:
            continue
        seen_urls.add(canon_key)

        meta_parts: list[str] = []
        if size_bytes > 0:
            meta_parts.append(f"体积 {_format_bytes_human(size_bytes)}")
        if seeders:
            meta_parts.append(f"做种 {seeders}")
        meta_parts.append("115 离线磁力")

        dt_val = (iso_to_cst(pub_date) if callable(iso_to_cst) else "") or pub_date or None
        out.append(
            {
                "taskname": title[:512] or "磁力资源",
                "shareurl": magnet_url,
                "content": " · ".join(meta_parts),
                "datetime": dt_val,
                "channel": source_label,
                "source": source_label,
                "drive_type": "magnet",
                "size_bytes": size_bytes,
            }
        )
    return out


_RE0_SHARE_URL_RE = re.compile(
    r"(?:"
    r"https?://(?:pan\.quark\.cn|(?:drive|fast)\.uc\.cn|(?:pan|yun)\.baidu\.com|(?:www\.)?(?:alipan|aliyundrive)\.(?:com|cn)|(?:www\.)?(?:123pan|123684|123685|123865|123864|123912|123952|123592|123565|123242)\.(?:com|cn)|(?:[a-z0-9-]+\.)?(?:115|115cdn|anxia|115vod)\.com|pan\.xunlei\.com)/(?:s|t|ps)/[^\s\"'<>）)】]+"
    r"|https?://(?:[a-zA-Z0-9\-]+\.)?share\.(?:123pan|123684|123685|123865|123864|123912|123952|123592|123565|123242)\.(?:com|cn)/123pan/[^\s\"'<>）)】]+"
    r"|https?://(?:pan|yun)\.baidu\.com/(?:share|wap)/init\?[^\s\"'<>）)】]+"
    r"|https?://(?:(?:[a-z0-9-]+\.)?cloud\.189\.cn/(?:t/|web/share\?|share\.html)|content\.21cn\.com/)[^\s\"'<>）)】]+"
    r"|https?://(?:yun|caiyun|mcloud)\.139\.com/[^\s\"'<>）)】]+"
    r"|https?://(?:www\.|app\.)?(?:guangyapan\.com|guangya\.cn)/(?:s|share|link|download)/[^\s\"'<>）)】]+"
    r"|magnet:\?xt=urn:btih:[A-Za-z0-9]{32,40}[^\s\"'<>]*"
    r")",
    re.IGNORECASE,
)
_RE0_PWD_NEAR_RE = re.compile(r"(?:提取码|访问码|密码|pwd)\s*[:：=]\s*([A-Za-z0-9]{4,8})", re.IGNORECASE)
_RE0_MEDIA_HREF_RE = re.compile(r"""href=["'](/(?:movie|tv)/[A-Za-z0-9_\-]{6,64})["']""", re.IGNORECASE)


def append_extract_code(share_link: str, code: str) -> str:
    url = str(share_link or "").strip()
    pwd = str(code or "").strip()
    if not url or not pwd:
        return url
    if "pwd=" in url.lower() or "password=" in url.lower():
        return url
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}pwd={pwd}"


def juying_resource_to_item(
    res: dict[str, Any],
    *,
    movie_title: str = "",
    source_label: str = "聚影（jying.top）",
    iso_to_cst: Any = None,
) -> dict[str, Any] | None:
    from app.services.drive_type_aliases import KNOWN_DRIVE_TYPES, normalize_drive_type

    if not isinstance(res, dict):
        return None
    raw_link = str(res.get("share_link") or res.get("url") or "").strip()
    if not raw_link:
        return None
    pwd = str(res.get("extraction_code") or res.get("pwd") or res.get("password") or "").strip()
    shareurl = append_extract_code(raw_link, pwd)
    title = str(res.get("movie_title") or movie_title or res.get("title") or "").strip()
    desc = str(res.get("description") or "").strip()
    file_size = str(res.get("file_size") or "").strip()
    rtype = str(res.get("resource_type") or res.get("drive_type") or "").strip()
    norm_rt = normalize_drive_type(rtype)
    dt = norm_rt if (norm_rt in KNOWN_DRIVE_TYPES) else None
    if not dt:
        low_u = shareurl.lower()
        if any(h in low_u for h in ("115.com", "115cdn.com", "anxia.com", "115vod.com")):
            dt = "115"
        elif "pan.quark.cn" in low_u:
            dt = "quark"
        elif "drive.uc.cn" in low_u or "fast.uc.cn" in low_u:
            dt = "uc"
        elif "cloud.189.cn" in low_u or "content.21cn.com" in low_u:
            dt = "cloud189"
        elif "pan.baidu.com" in low_u or "yun.baidu.com" in low_u:
            dt = "baidu"
        elif "alipan.com" in low_u or "alipan.cn" in low_u or "aliyundrive.com" in low_u or "aliyundrive.cn" in low_u:
            dt = "aliyun"
        elif any(h in low_u for h in ("123pan", "123684", "123685", "123865", "123864", "123912", "123952", "123592", "123565", "123242")):
            dt = "123pan"
        elif any(h in low_u for h in ("caiyun.139.com", "yun.139.com", "mcloud.139.com")):
            dt = "cloud139"
        elif "pan.xunlei.com" in low_u:
            dt = "xunlei"
        elif "guangyapan.com" in low_u or "guangya.cn" in low_u:
            dt = "guangya"
        elif low_u.startswith("magnet:?"):
            dt = "magnet"
    display_title = title or desc or shareurl
    if desc and title and desc not in title:
        display_title = f"{title} {desc}"[:220]
    if file_size and file_size not in display_title:
        display_title = f"{display_title} [{file_size}]"[:240]
    raw_tm = res.get("added_at") or res.get("updated_at") or res.get("created_at")
    return {
        "taskname": display_title,
        "shareurl": shareurl,
        "content": desc or file_size or None,
        "datetime": iso_to_cst(raw_tm) if callable(iso_to_cst) else "",
        "channel": str(res.get("provider") or "juying").strip() or "juying",
        "source": source_label,
        "source_key": "juying",
        "drive_type": dt,
    }


def is_cloudflare_challenge_response(resp: Any, *, body_bytes: bytes | None = None) -> bool:
    """检测是否命中 Cloudflare Turnstile / 防护挑战页（绝不绕过，如实提示）。"""
    status = int(getattr(resp, "status_code", 0) or 0)
    hdrs = getattr(resp, "headers", None) or {}
    cf_mit = str(hdrs.get("cf-mitigated") or hdrs.get("CF-Mitigated") or "").lower()
    if "challenge" in cf_mit:
        return True
    if status not in (403, 503) and not (status == 0 and body_bytes is not None):
        return False
    text = ""
    if body_bytes is not None:
        text = bytes(body_bytes[:4096]).decode("utf-8", errors="ignore").lower()
    else:
        try:
            raw_content = getattr(resp, "_content", None)
            if isinstance(raw_content, (bytes, bytearray)):
                text = bytes(raw_content[:4096]).decode("utf-8", errors="ignore").lower()
            else:
                text = str(getattr(resp, "text", "") or "")[:4096].lower()
        except Exception as exc:
            logger.debug("is_cloudflare_challenge_response body read fallback: %s", exc)
            text = ""
    return any(
        sig in text
        for sig in (
            "challenges.cloudflare.com",
            "cf-turnstile",
            "just a moment",
            "正在进行安全验证",
            "attention required! | cloudflare",
        )
    )


def looks_like_cookie_header(secret: str) -> bool:
    s = str(secret or "").strip()
    if not s:
        return False
    return ("=" in s and ";" in s) or any(k in s.lower() for k in ("cf_clearance=", "session=", "token=", "__secure-"))


def extract_re0_links_from_html(
    html_text: str,
    *,
    page_title: str = "",
    source_label: str = "RE0 / 影巢 (re0.me)",
    iso_to_cst: Any = None,
) -> list[dict[str, Any]]:
    text = str(html_text or "")
    if not text:
        return []
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    from app.services.resource_share_identity import sanitize_share_url

    for m in _RE0_SHARE_URL_RE.finditer(text):
        raw_url = sanitize_share_url(m.group(0))
        if not raw_url:
            continue
        snippet = text[m.end() : min(len(text), m.end() + 80)]
        pwd_m = _RE0_PWD_NEAR_RE.search(snippet)
        pwd = pwd_m.group(1) if pwd_m else ""
        full_url = append_extract_code(raw_url, pwd)
        if full_url in seen:
            continue
        seen.add(full_url)
        item = juying_resource_to_item(
            {"share_link": full_url, "movie_title": page_title or "RE0 资源", "provider": "re0"},
            movie_title=page_title,
            source_label=source_label,
            iso_to_cst=iso_to_cst,
        )
        if item:
            item["source_key"] = "re0"
            item["channel"] = "re0"
            out.append(item)
    return out
