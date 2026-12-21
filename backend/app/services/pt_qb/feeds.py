import hashlib
import logging
import math
import re
from dataclasses import dataclass, field
from urllib.parse import urljoin
from xml.etree import ElementTree as ET

from app.core.errors import ApiError
from app.services.outbound_probe_coordinator import CircuitOpenError, NeutralProbeError, outbound_probe_coordinator
from .security import MIB, magnet_hash, pt_qb_safe_request, scrub_pt_sensitive_text, torrent_infohash, upstream

logger = logging.getLogger(__name__)


@dataclass
class NormalizedTorrentCandidate:
    title: str
    source_id: str = ""
    guid: str = field(default="", repr=False)
    download_url: str = field(default="", repr=False)
    size_bytes: int = 0
    pub_date: str = ""
    seeders: int | None = None
    leechers: int | None = None
    infohash: str = ""
    promo: str = "unknown"
    is_hr: bool = False
    category_hint: str = "auto"
    categories: tuple = ()
    tmdb_id: int | None = None
    hr_field: bool = False

    @property
    def guid_hash(self):
        return hashlib.sha256(f"{self.source_id}\0{self.guid or self.download_url or self.title}".encode()).hexdigest()

    def public(self):
        return dict(title=scrub_pt_sensitive_text(self.title), guid_hash=self.guid_hash, source_id=self.source_id,
                    size_bytes=self.size_bytes, pub_date=scrub_pt_sensitive_text(self.pub_date),
                    seeders=self.seeders, leechers=self.leechers, promo=self.promo,
                    infohash=self.infohash, is_hr=self.is_hr)


def _number(value, default=None):
    if value is None or len(str(value)) > 24 or not re.fullmatch(r"\d+(?:\.\d+)?", str(value)):
        return default
    n = float(value)
    return n if math.isfinite(n) else default


def _integer(value):
    n = _number(value)
    return int(n) if n is not None else None


def _promo(attrs, text):
    if "downloadvolumefactor" in attrs:
        factor = _number(attrs["downloadvolumefactor"])
        if factor == 0:
            return "2xfree" if _number(attrs.get("uploadvolumefactor"), 1) >= 2 else "free"
        if factor == 0.5:
            return "half"
        return "normal" if factor is not None else "unknown"
    if re.search(r"\b2x\s*free\b", text, re.I):
        return "2xfree"
    if re.search(r"[\[【(]\s*free\s*[\]】)]|零下载量优惠", text, re.I):
        return "free"
    return "half" if re.search(r"(?<!\d)50%", text) else "unknown"


def _tag(node):
    return node.tag.rsplit("}", 1)[-1].lower()


def _parse_entry(entry, source, base):
    fields, categories, attrs = {}, [], {}
    link = enclosure = ""
    length = None
    for node in entry:
        tag, value = _tag(node), (node.text or "").strip()
        if tag == "attr":
            name = node.get("name", "").lower()
            attrs[name] = node.get("value", "")
            if name in ("category", "tag", "tags"):
                categories.append(attrs[name])
        elif tag in ("category", "tag"):
            categories.append(node.get("term") or value)
        elif tag == "enclosure" or (tag == "link" and node.get("rel") == "enclosure"):
            enclosure = node.get("url") or node.get("href") or ""
            length = node.get("length")
        elif tag == "link":
            link = node.get("href") or value
        else:
            fields[tag] = value
    title = fields.get("title", "")
    url = attrs.get("magneturl") or enclosure or fields.get("magneturi") or link
    if not title or len(title) > 512 or not url or len(url) > 16384:
        return None
    attrs = {**fields, **attrs}
    text = title + "".join(f"[{tag[:100]}]" for tag in categories[:32])
    is_hr = (_number(attrs.get("minimumseedtime"), 0) > 0 or _number(attrs.get("minimumratio"), 0) > 1
             or attrs.get("hitandrun", "").lower() in ("1", "true", "yes")
             or bool(re.search(r"\b(?:h\s*&?\s*r|hit\s*&\s*run)\b", text, re.I)))
    info = attrs.get("infohash", "").lower()
    if not re.fullmatch("[a-f0-9]{40}", info):
        info = ""
    if url.lstrip().lower().startswith("magnet:"):
        try:
            info = magnet_hash(url)
        except (ApiError, ValueError):
            logger.debug("已跳过磁力链接，BTIH 无效、重复或仅提供了 v2 哈希")
            return None
    return NormalizedTorrentCandidate(
        title=title, source_id=source.id, guid=fields.get("guid") or fields.get("id") or info or url,
        download_url=urljoin(base, url), size_bytes=int(_number(attrs.get("size") or length, 0)),
        pub_date=fields.get("pubdate") or fields.get("published", ""),
        seeders=_integer(attrs.get("seeders")), leechers=_integer(attrs.get("leechers")),
        infohash=info, promo=_promo(attrs, text), is_hr=is_hr, category_hint=source.category_hint,
        categories=tuple(categories), tmdb_id=_integer(attrs.get("tmdbid")),
        hr_field=bool({"minimumseedtime", "minimumratio", "hitandrun"} & attrs.keys()))


def parse_feed(data, source, base=""):
    if len(data) > 2 * MIB or b"\0" in data or re.search(rb"<!\s*(?:DOCTYPE|ENTITY)", data, re.I):
        raise upstream()
    try:
        root = ET.fromstring(data)
        if _tag(root) not in {"rss", "feed", "rdf"}:
            raise upstream()
        result = []
        for entry in root.iter():
            if _tag(entry) in ("item", "entry"):
                item = _parse_entry(entry, source, base or source.rss_url or source.url)
                if item:
                    result.append(item)
                if len(result) >= 500:
                    break
        return result
    except (ET.ParseError, ValueError, LookupError, OverflowError):
        raise upstream() from None


def _run_pt_probe(source, *, request_key: str, fn, single_flight: bool = True, force_half_open: bool = False):
    source_key = f"pt_qb:{source.id}"

    def _wrapped():
        try:
            return fn()
        except ApiError as exc:
            if exc.code == "PT_QB_SSRF_BLOCKED":
                raise NeutralProbeError(exc.message, result=exc, error_class="SSRFBlocked") from None
            raise

    try:
        return outbound_probe_coordinator.execute(
            domain="magnet_rss",
            source_key=source_key,
            request_key=request_key,
            single_flight=single_flight,
            force_half_open=force_half_open,
            fn=_wrapped,
        )
    except NeutralProbeError as ne:
        if isinstance(ne.result, ApiError):
            raise ne.result from None
        raise upstream() from None
    except CircuitOpenError as ce:
        rem = max(1, int(round(ce.remaining_seconds)))
        err = ApiError("PT_QB_UPSTREAM_ERROR", f"PT 站点连续失败已熔断冷却（约 {rem} 秒后重试）", 502)
        err.circuit_open = True
        raise err from None


def fetch(source, query="", *, force_half_open: bool = False):
    url = source.rss_url or source.url
    params = {}
    if source.protocol == "torznab":
        params = {"t": "search", "q": query, "apikey": source.api_key}

    def _do_fetch():
        result = pt_qb_safe_request(url, anchor=url, allow_lan=source.allow_lan, params=params)
        if isinstance(result, str):
            raise upstream()
        return parse_feed(result.content, source, result.url)

    return _run_pt_probe(
        source,
        request_key=f"pt_qb:fetch:{source.id}:{query}",
        fn=_do_fetch,
        single_flight=True,
        force_half_open=force_half_open,
    )


def download(source, candidate):
    url = candidate.download_url
    if not url.lower().startswith("magnet:?"):
        def _do_download():
            response = pt_qb_safe_request(
                url,
                anchor=source.rss_url or source.url,
                allow_lan=source.allow_lan,
                max_bytes=4 * MIB,
            )
            if not isinstance(response, str):
                return torrent_infohash(response.content), response.content
            return magnet_hash(response), response

        return _run_pt_probe(
            source,
            request_key=f"pt_qb:dl:{source.id}:{candidate.guid_hash}",
            fn=_do_download,
            single_flight=False,
            force_half_open=False,
        )
    return magnet_hash(url), url


def preview(source):
    items = fetch(source, force_half_open=True)
    return {"items": [c.public() for c in items[:5]], "has_promo_fields": any(c.promo != "unknown" for c in items),
            "has_hr_fields": any(c.is_hr or c.hr_field for c in items)}
