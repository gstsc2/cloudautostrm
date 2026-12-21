"""Independent TUF-style daily rules bundle inspection, 4-gate loader, atomic swap & cross-generation guard.

Decoupled from the Pro license state machine and safe for both full and Open-Core builds.
"""
from __future__ import annotations

import base64
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import threading
import time
from typing import Any, Callable

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from app.core.errors import ApiError, bad_request
from app.core.net_safety import safe_regex_search, validate_safe_regex
from app.core.settings import settings
from app.core.version import APP_VERSION
from app.services.community_rules_bundle import (
    BUILTIN_RULES_BUNDLE,
    compile_community_rules,
    get_trad_to_simp_strings,
    match_raw_bundle_obfuscated_alias,
)

try:
    import re._parser as _sre_parser  # Python 3.11+
except ImportError:  # pragma: no cover
    import sre_parse as _sre_parser  # type: ignore[no-redef]

logger = logging.getLogger(__name__)

TUF_MANIFEST_DOMAIN = "cas-rules-tuf-v1"
DEFAULT_RULES_KEY_VERSION = "rules-2026-k1"
DEFAULT_RULES_PUBLIC_KEYS: dict[str, bytes] = {
    DEFAULT_RULES_KEY_VERSION: bytes.fromhex(
        "533470a7fd09c931c061947cda70209da29ed31b53dbf334c2b08735c30f4b84"
    ),
}

MAX_MANIFEST_ENVELOPE_BYTES = 16384
MAX_BUNDLE_CONTENT_BYTES = 65536
DEFAULT_SANDBOX_TIMEOUT_SEC = 1.5

_STATE_FILE = "rules_tuf_state.json"
_ACTIVE_BUNDLE_FILE = "active_rules_tuf.json"
_LAST_HEALTHY_FILE = "last_healthy_rules_tuf.json"
_MANUAL_RULES_FILE = "manual_rules_override.json"
_BUNDLES_DIR = "rules_tuf_bundles"

# Hard permission whitelist: rules bundles may ONLY alter identification, classification, or suggestions.
ALLOWED_BUNDLE_TOP_KEYS: frozenset[str] = frozenset({
    "schema",
    "version",
    "issued_at",
    "updated_at",
    "extra_audio_noise_tokens",
    "extra_title_prefixes",
    "anime_subgroups",
    "pt_release_groups",
    "anime_identify_rules",
    "obfuscated_aliases",
    "category_suggestions",
    "regex_rules",
    "drive_risk_hints",
    "tg_web_channels",
    "tg_web_disabled_channels",
})

# Hard forbidden capability keys (rejected at ANY nesting depth in BOTH bundles AND manual rules).
FORBIDDEN_PERMISSION_KEYS: frozenset[str] = frozenset({
    # Credentials & secrets
    "credentials", "credential", "cookie", "cookies", "token", "tokens",
    "access_token", "refresh_token", "secret", "secrets", "api_key",
    "auth_key", "client_secret", "password", "private_key", "signing_key",
    # Network egress & proxy security
    "network_egress", "egress_policy", "proxy_url", "always_proxy",
    "allow_direct_302", "force_302", "bypass_proxy", "ssrf_whitelist",
    "trusted_proxies", "outbound_proxy",
    # License & entitlement policy
    "license_policy", "entitlements", "entitlement_policy", "allow_pro",
    "bypass_license", "seat_limit", "max_seats", "license_server_url",
    # Delete-source permissions
    "delete_source", "allow_delete_source", "permanent_delete",
    "bypass_delete_guard", "force_delete", "delete_permission",
    # Auto-ingest & unattended side-effect switches
    "auto_ingest", "auto_transfer", "auto_apply", "auto_organize_execute",
    "auto_delete", "auto_approve", "auto_execute",
})

_SIDE_EFFECT_ACTIONS: frozenset[str] = frozenset({
    "transfer", "rename", "path_change", "delete_source", "organize_apply",
})

_SEMVER_RE = re.compile(r"^v?(\d+)\.(\d+)(?:\.(\d+))?(?:[-._a-zA-Z0-9+]*)?$")
_RANGE_CLAUSE_RE = re.compile(r"^(>=|<=|>|<|==|=)?\s*(v?\d+\.\d+(?:\.\d+)?)$")

# Isolated worker script executed in a killable child process (Gate 3 & shadow dry-run).
_SANDBOX_WORKER_SCRIPT = r"""
import html, json, re, sys

_RE_ZERO_WIDTH = re.compile("[\u200b-\u200f\ufeff\u2060]+")
_RE_STRIP = re.compile(r"[\s\-_:：,.·'\"!?！？()（）\[\]【】/\\|｜＊*~、丶丿丨!@#$%^&+]+")
_RE_EXPLICIT_YEAR = re.compile(r"(?<![0-9A-Za-z])((?:19|20)\d{2})(?![0-9A-Za-z])")
_RE_EXPLICIT_TMDB = re.compile(
    r"(?:\{\[[^\]]*tmdbid\s*=\s*(\d{1,10})[^\]]*\]\}|[\{\[\(（]\s*tmdb(?:id)?[\s\-_:=]+(?:(?:tv|movie)[\s\-_:=]+)?(\d{1,10})\s*[\}\]\）\)])",
    re.I,
)
_RE_MEDIA_TAIL = re.compile(
    r"(?:\.(?:mkv|mp4|avi|ts|iso|mov|wmv|flv|webm|strm))?$"
    r"|(?:[\s._\-(\[【（]+(?:(?:19|20)\d{2}|S\d{1,2}(?:E\d{1,4})?|E[Pp]?\d{1,4}|第\s*\d{1,4}\s*[集话話期季]|更新至.*|全\s*\d+\s*[集话話期]|4K|2160[pP]|1080[pP]|720[pP]|WEB-?DL|HDR\d*|DV|H\.?26[45]|x26[45]|tmdbid\b|tmdb\b).*)$",
    re.I,
)

def _norm_obf(s, trad_tbl):
    txt = _RE_ZERO_WIDTH.sub("", str(s or ""))
    if "&" in txt:
        txt = html.unescape(txt)
    if trad_tbl:
        txt = txt.translate(trad_tbl)
    return _RE_STRIP.sub("", txt).casefold()

def _match_obf(q, bundle, trad_tbl):
    entries = bundle.get("obfuscated_aliases", ())
    if not entries:
        return None
    tmdbs = [int(m.group(1) or m.group(2)) for m in _RE_EXPLICIT_TMDB.finditer(q)]
    no_tags = _RE_EXPLICIT_TMDB.sub(" ", q).strip()
    years = [int(y) for y in _RE_EXPLICIT_YEAR.findall(no_tags)]
    q_key = _norm_obf(no_tags, trad_tbl)
    head = _RE_MEDIA_TAIL.sub("", no_tags).strip()
    head_key = _norm_obf(head, trad_tbl) if (head and head != no_tags) else ""
    hit = None
    for item in entries:
        a_key = _norm_obf(item.get("alias") or "", trad_tbl)
        if a_key and (a_key == q_key or (head_key and a_key == head_key)):
            hit = item
            break
    if hit is None:
        return None
    h_tid = hit.get("tmdb_id")
    h_yr = hit.get("year")
    if any(h_tid is None or tid != h_tid for tid in tmdbs):
        return None
    if any(h_yr is None or abs(y - h_yr) > 1 for y in years):
        return None
    return {
        "source": "rules_bundle",
        "id": f"obf:{hit.get('alias')}",
        "canonical_title": hit.get("canonical_title"),
        "tmdb_id": h_tid,
        "media_type": hit.get("media_type", "tv"),
        "year": h_yr,
    }

def resolve_one(query, manual_rules, bundle, trad_tbl):
    q = str(query or "").strip()[:4096]
    q_low = q.casefold()
    if not q_low:
        return None
    bundle_hit = None
    for item in bundle.get("anime_identify_rules", ()):
        aliases = [str(a).casefold() for a in item.get("aliases", ())]
        if str(item.get("id") or "").casefold() == q_low or q_low in aliases or any(a and a in q_low for a in aliases):
            bundle_hit = {
                "source": "rules_bundle",
                "id": item.get("id"),
                "canonical_title": item.get("canonical_title"),
                "target_season": item.get("target_season", 1),
            }
            break
    if bundle_hit is None:
        bundle_hit = _match_obf(q, bundle, trad_tbl)
    if bundle_hit is None:
        for item in bundle.get("regex_rules", ()):
            flags = re.IGNORECASE if item.get("ignore_case", True) else 0
            if re.search(str(item["pattern"]), q, flags):
                bundle_hit = {
                    "source": "rules_bundle",
                    "id": item.get("id"),
                    "canonical_title": item.get("target_title", ""),
                    "category": item.get("category", ""),
                }
                break
    for mrule in manual_rules:
        mid = str(mrule.get("id") or "").casefold()
        malias = str(mrule.get("alias") or "").casefold()
        if (mid and mid == q_low) or (malias and (malias == q_low or malias in q_low)) or (
            bundle_hit is not None and mid and mid == str(bundle_hit.get("id") or "").casefold()
        ):
            return {
                "source": "manual",
                "id": mrule["id"],
                "canonical_title": mrule.get("canonical_title", ""),
                "category": mrule.get("category", ""),
                "overrode_bundle_rule": bundle_hit is not None,
            }
    return bundle_hit

def main():
    raw = sys.stdin.read()
    data = json.loads(raw)
    bundle = data["bundle"]
    probes = data["probes"]
    trad_src = data.get("trad_src") or ""
    trad_dst = data.get("trad_dst") or ""
    trad_tbl = str.maketrans(trad_src, trad_dst) if (trad_src and len(trad_src) == len(trad_dst)) else None
    matched = 0
    for rule in bundle.get("regex_rules", ()):
        pat = rule["pattern"]
        flags = re.IGNORECASE if rule.get("ignore_case", True) else 0
        compiled = re.compile(pat, flags)
        for sample in probes:
            if compiled.search(sample) is not None:
                matched += 1
    for item in bundle.get("anime_identify_rules", ()):
        for alias in item.get("aliases", ()):
            low = alias.casefold()
            for sample in probes:
                if low and low in sample.casefold():
                    matched += 1
    out = {"ok": True, "matched": matched}
    eval_samples = data.get("evaluate_samples")
    if isinstance(eval_samples, list):
        manual_rules = data.get("manual_rules") or []
        out["evaluated"] = [resolve_one(s, manual_rules, bundle, trad_tbl) for s in eval_samples]
    sys.stdout.write(json.dumps(out, ensure_ascii=False))

if __name__ == "__main__":
    main()
"""

DEFAULT_ADVERSARIAL_PROBES: tuple[str, ...] = (
    "[ANi] 葬送的芙莉莲 - 01 [1080P][Baha][WEB-DL][AAC AVC][CHT].mkv",
    "Movie.Name.2025.2160p.WEB-DL.DDP5.1.H265-MTeam.mkv",
    "A" * 512 + ".S01E01.2160p.HDR.mkv",
    "a" * 34 + "!",
    "e" * 34 + "!",
    "m" * 34 + "!",
    "z" * 34 + "!",
    "Z" * 34 + "!",
    "a" * 40 + "X",
    "[" + "a" * 34 + "!",
    "[" + "e" * 34 + "!",
    "0" * 36 + "Z",
    "_" * 36 + "!",
    "-." * 20 + "!",
    "番" * 34 + "!",
    " " * 40 + "a!",
)


def canonical_json_bytes(obj: Any) -> bytes:
    return json.dumps(
        obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


def b64u_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64u_decode(text: str) -> bytes:
    if not isinstance(text, str) or not text or len(text) % 4 == 1:
        raise ValueError("invalid base64url")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", text):
        raise ValueError("invalid base64url chars")
    raw = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    if b64u_encode(raw) != text:
        raise ValueError("non-canonical base64url")
    return raw


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out = dict(pairs)
    if len(out) != len(pairs):
        raise ValueError("duplicate JSON key")
    return out


def _reject_float(_val: str) -> Any:
    raise ValueError("floats are forbidden in rules payloads")


def _strict_json_loads(raw: bytes) -> dict[str, Any]:
    obj = json.loads(
        raw.decode("utf-8"),
        object_pairs_hook=_unique_pairs,
        parse_float=_reject_float,
        parse_constant=_reject_float,
    )
    if not isinstance(obj, dict):
        raise ValueError("JSON root must be object")
    return obj


def _parse_utc(ts_str: str) -> datetime:
    if not isinstance(ts_str, str) or not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z", ts_str
    ):
        raise ValueError("invalid UTC ISO-8601 timestamp")
    return datetime.fromisoformat(ts_str.replace("Z", "+00:00")).astimezone(timezone.utc)


def parse_semver_key(ver: str) -> tuple[int, int, int]:
    m = _SEMVER_RE.fullmatch(str(ver or "").strip())
    if not m:
        raise ValueError(f"invalid semver: {ver!r}")
    return (int(m.group(1)), int(m.group(2)), int(m.group(3) or 0))


def version_matches_client_range(app_version: str, client_range: str) -> bool:
    if not isinstance(client_range, str) or not client_range.strip():
        return False
    m_cur = _SEMVER_RE.fullmatch(str(app_version or "").strip())
    if not m_cur:
        return False
    cur = (int(m_cur.group(1)), int(m_cur.group(2)), int(m_cur.group(3) or 0))
    clauses = [c.strip() for c in client_range.split(",") if c.strip()]
    if not clauses:
        return False
    for clause in clauses:
        m = _RANGE_CLAUSE_RE.fullmatch(clause)
        if not m:
            return False
        op = m.group(1) or "=="
        bound = parse_semver_key(m.group(2))
        if op == ">=" and not (cur >= bound):
            return False
        if op == "<=" and not (cur <= bound):
            return False
        if op == ">" and not (cur > bound):
            return False
        if op == "<" and not (cur < bound):
            return False
        if op in ("==", "=") and not (cur == bound):
            return False
    return True


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)  # media-fs-perm: allowed-private-data
    temp = target.with_name(f".tuf-{secrets.token_hex(8)}")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(temp, flags, 0o600)  # media-fs-perm: allowed-private-data
    try:
        with os.fdopen(fd, "wb") as fp:
            fp.write(data)
            fp.flush()
            os.fsync(fp.fileno())
        os.replace(temp, target)
    finally:
        temp.unlink(missing_ok=True)


def assert_no_forbidden_permissions(obj: Any, *, path: str = "") -> None:
    """Recursively reject any forbidden permission/capability key in bundles OR manual rules."""
    if isinstance(obj, dict):
        for key, val in obj.items():
            k_norm = str(key).strip().lower()
            full = f"{path}.{key}" if path else str(key)
            if k_norm in FORBIDDEN_PERMISSION_KEYS:
                raise ApiError(
                    "RULES_PERMISSION_DENIED",
                    f"规则越权包含受禁字段 `{full}`，仅允许修改识别、分类与建议",
                    400,
                )
            assert_no_forbidden_permissions(val, path=full)
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            assert_no_forbidden_permissions(item, path=f"{path}[{idx}]")


def _walk_regex_ast(parsed: Any, *, inside_repeat: bool = False) -> None:
    """P0-5: Static AST guard rejecting nested quantifiers, repeated alternations, backreferences & huge bounds."""
    repeat_ops = {_sre_parser.MAX_REPEAT, _sre_parser.MIN_REPEAT}
    if hasattr(_sre_parser, "POSSESSIVE_REPEAT"):
        repeat_ops.add(_sre_parser.POSSESSIVE_REPEAT)
    for op, av in parsed:
        if op == _sre_parser.GROUPREF or op == _sre_parser.GROUPREF_EXISTS:
            raise ValueError("正则表达式禁止使用反向引用（可能导致 ReDoS）")
        if op in repeat_ops:
            min_r, max_r, sub = av
            is_multi = (max_r == _sre_parser.MAXREPEAT) or (int(max_r) > 1)
            if max_r != _sre_parser.MAXREPEAT and int(max_r) > 100:
                raise ValueError("正则表达式重复次数上限超过 100（可能导致 ReDoS）")
            if is_multi and inside_repeat:
                raise ValueError("正则表达式包含嵌套量词（如 ([e-z]+)+），存在指数级 ReDoS 风险，已拒绝")
            _walk_regex_ast(sub, inside_repeat=(inside_repeat or is_multi))
        elif op == _sre_parser.SUBPATTERN:
            _walk_regex_ast(av[3], inside_repeat=inside_repeat)
        elif op == _sre_parser.BRANCH:
            if inside_repeat:
                raise ValueError("正则表达式在重复量词内包含分支交替（可能导致指数级 ReDoS），已拒绝")
            for branch in av[1]:
                _walk_regex_ast(branch, inside_repeat=inside_repeat)
        elif op in (_sre_parser.ASSERT, _sre_parser.ASSERT_NOT):
            if inside_repeat:
                raise ValueError("正则表达式在重复量词内包含前后瞻断言（可能导致 ReDoS），已拒绝")
            _walk_regex_ast(av[1], inside_repeat=inside_repeat)


def assert_safe_regex_pattern(pattern: str) -> None:
    """P0-5: Combine validate_safe_regex + sre_parse AST check to hard-block ReDoS patterns."""
    text = str(pattern or "")
    if not text or len(text) > 512:
        raise ValueError("正则表达式为空或超过 512 字符上限")
    validate_safe_regex(text, max_length=512)
    try:
        parsed = _sre_parser.parse(text)
    except re.error as exc:
        raise ValueError(f"正则表达式语法错误：{exc}") from exc
    _walk_regex_ast(parsed, inside_repeat=False)


def _validate_regex_and_category_fields(bundle: dict[str, Any]) -> None:
    regex_rules = bundle.get("regex_rules", [])
    if not isinstance(regex_rules, list) or len(regex_rules) > 128:
        raise bad_request("RULES_BUNDLE_INVALID", "regex_rules 字段格式无效或超出条目上限")
    seen_ids: set[str] = set()
    for item in regex_rules:
        if not isinstance(item, dict):
            raise bad_request("RULES_BUNDLE_INVALID", "regex_rules 项必须为对象")
        allowed_item = {"id", "pattern", "target_title", "category", "ignore_case", "suggestion"}
        if item.keys() - allowed_item:
            raise bad_request("RULES_BUNDLE_INVALID", "regex_rules 包含未知字段")
        rid = item.get("id")
        pat = item.get("pattern")
        if not isinstance(rid, str) or not rid.strip() or rid in seen_ids:
            raise bad_request("RULES_BUNDLE_INVALID", "regex_rules 缺少有效唯一 id")
        if not isinstance(pat, str) or not pat or len(pat) > 512:
            raise bad_request("RULES_BUNDLE_INVALID", "regex_rules 正则模式无效或超长")
        target_title = item.get("target_title")
        if target_title is not None:
            if not isinstance(target_title, str) or len(target_title) > 256 or "/" in target_title or "\\" in target_title:
                raise bad_request("RULES_BUNDLE_INVALID", "regex_rules target_title 包含非法路径字符或超长")
        for str_key in ("category", "suggestion"):
            val = item.get(str_key)
            if val is not None and (not isinstance(val, str) or len(val) > 256 or not val.isprintable()):
                raise bad_request("RULES_BUNDLE_INVALID", f"regex_rules {str_key} 格式无效")
        seen_ids.add(rid)

    cat_rules = bundle.get("category_suggestions", [])
    if not isinstance(cat_rules, list) or len(cat_rules) > 128:
        raise bad_request("RULES_BUNDLE_INVALID", "category_suggestions 字段无效或超限")
    for item in cat_rules:
        if not isinstance(item, dict):
            raise bad_request("RULES_BUNDLE_INVALID", "category_suggestions 项必须为对象")
        if item.keys() - {"id", "keyword", "category", "suggestion"}:
            raise bad_request("RULES_BUNDLE_INVALID", "category_suggestions 包含未知字段")
        if not isinstance(item.get("id"), str) or not item["id"].strip():
            raise bad_request("RULES_BUNDLE_INVALID", "category_suggestions 缺少有效 id")


def validate_bundle_community_fields(bundle: dict[str, Any]) -> None:
    """P1-3: Enforce compile_community_rules() strict validation on all community fields (SSRF, bounds, path traversal)."""
    community_view: dict[str, Any] = {
        k: v for k, v in bundle.items() if k not in ("regex_rules", "category_suggestions")
    }
    community_view.setdefault("extra_audio_noise_tokens", [])
    community_view.setdefault("extra_title_prefixes", [])
    try:
        compile_community_rules(community_view)
    except (ValueError, TypeError, KeyError) as exc:
        raise bad_request("RULES_BUNDLE_INVALID", f"规则包内容安全校验未通过：{exc}") from exc


@dataclass(frozen=True, slots=True)
class SandboxProbeResult:
    ok: bool
    matched: int = 0
    timed_out: bool = False
    terminated_process: bool = False
    killed_pid: int | None = None
    error: str = ""
    evaluated: list[dict[str, Any] | None] | None = None


def run_isolated_compile_and_probe(
    bundle: dict[str, Any],
    *,
    probes: tuple[str, ...] = DEFAULT_ADVERSARIAL_PROBES,
    timeout_sec: float = DEFAULT_SANDBOX_TIMEOUT_SEC,
    enforce_static_ast: bool = True,
    evaluate_samples: list[str] | None = None,
    manual_rules: list[dict[str, Any]] | None = None,
) -> SandboxProbeResult:
    """Gate 3: Static AST ReDoS guard + isolated killable child process compile & probe."""
    if enforce_static_ast:
        for rule in bundle.get("regex_rules", ()):
            pat = str(rule.get("pattern") or "")
            try:
                assert_safe_regex_pattern(pat)
            except ValueError as exc:
                return SandboxProbeResult(ok=False, error=f"redos_static_rejected:{exc}")

    req_obj: dict[str, Any] = {"bundle": bundle, "probes": list(probes)}
    if evaluate_samples is not None:
        trad_src, trad_dst = get_trad_to_simp_strings()
        req_obj["evaluate_samples"] = list(evaluate_samples)
        req_obj["manual_rules"] = list(manual_rules or [])
        req_obj["trad_src"] = trad_src
        req_obj["trad_dst"] = trad_dst
    payload = json.dumps(req_obj, ensure_ascii=False).encode("utf-8")
    proc = subprocess.Popen(
        [sys.executable, "-S", "-c", _SANDBOX_WORKER_SCRIPT],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        stdout, stderr = proc.communicate(input=payload, timeout=max(0.1, float(timeout_sec)))
    except subprocess.TimeoutExpired:
        killed_pid = proc.pid
        proc.kill()
        try:
            proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            logger.warning("Sandbox worker pid=%s did not exit promptly after kill", killed_pid)
        return SandboxProbeResult(
            ok=False,
            timed_out=True,
            terminated_process=(proc.poll() is not None),
            killed_pid=killed_pid,
            error="sandbox_timeout_killed",
        )
    finally:
        if proc.poll() is None:
            proc.kill()
            try:
                proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired as exc:
                logger.warning("Sandbox cleanup wait timed out: %s", exc)

    if proc.returncode != 0:
        err_msg = (stderr or b"").decode("utf-8", errors="replace").strip()[:240]
        return SandboxProbeResult(ok=False, error=err_msg or f"exit_code={proc.returncode}")
    try:
        res = json.loads(stdout.decode("utf-8"))
        if not isinstance(res, dict) or not res.get("ok"):
            return SandboxProbeResult(ok=False, error="invalid_sandbox_output")
        return SandboxProbeResult(
            ok=True,
            matched=int(res.get("matched", 0)),
            evaluated=res.get("evaluated"),
        )
    except (ValueError, UnicodeDecodeError) as exc:
        return SandboxProbeResult(ok=False, error=f"parse_error:{type(exc).__name__}")


def _default_state() -> dict[str, Any]:
    builtin_sha = hashlib.sha256(canonical_json_bytes(BUILTIN_RULES_BUNDLE)).hexdigest()
    empty_manual_sha = hashlib.sha256(canonical_json_bytes([])).hexdigest()
    return {
        "schema": 1,
        "max_accepted_version": "0.0.0",
        "active_version": "0.0.0",
        "active_sha256": builtin_sha,
        "manual_rules_sha256": empty_manual_sha,
        "active_generation": 1,
        "last_healthy_version": "0.0.0",
        "last_healthy_sha256": builtin_sha,
        "bad_bundles": {},
        "switching_intent": None,
        "last_warning": "",
    }


class RulesBundleTUFManager:
    """Four-gate TUF rules bundle manager with dual-version persistence, crash recovery, and plan guards."""

    def __init__(
        self,
        data_dir: str | Path,
        *,
        public_keys: dict[str, bytes] | None = None,
        app_version: str = APP_VERSION,
        clock: Callable[[], datetime] | None = None,
        sandbox_timeout_sec: float = DEFAULT_SANDBOX_TIMEOUT_SEC,
    ) -> None:
        self.root = Path(data_dir)
        self.public_keys = dict(public_keys if public_keys is not None else DEFAULT_RULES_PUBLIC_KEYS)
        self.app_version = app_version
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self.sandbox_timeout_sec = float(sandbox_timeout_sec)
        self._lock = threading.RLock()
        self.recover_if_interrupted()

    def _state_path(self) -> Path:
        return self.root / _STATE_FILE

    def _active_path(self) -> Path:
        return self.root / _ACTIVE_BUNDLE_FILE

    def _last_healthy_path(self) -> Path:
        return self.root / _LAST_HEALTHY_FILE

    def _manual_path(self) -> Path:
        return self.root / _MANUAL_RULES_FILE

    def _bundles_dir(self) -> Path:
        return self.root / _BUNDLES_DIR

    def load_state(self) -> dict[str, Any]:
        with self._lock:
            p = self._state_path()
            if not p.is_file():
                return _default_state()
            try:
                doc = json.loads(p.read_text(encoding="utf-8"))
                if not isinstance(doc, dict):
                    return _default_state()
                merged = _default_state()
                merged.update(doc)
                if not isinstance(merged.get("bad_bundles"), dict):
                    merged["bad_bundles"] = {}
                return merged
            except (OSError, ValueError) as exc:
                logger.warning("Corrupt rules_tuf_state.json, using defaults: %s", type(exc).__name__)
                return _default_state()

    def _save_state(self, state: dict[str, Any]) -> None:
        _atomic_write_bytes(self._state_path(), canonical_json_bytes(state))

    def active_bundle(self) -> dict[str, Any]:
        with self._lock:
            p = self._active_path()
            if p.is_file():
                try:
                    return json.loads(p.read_text(encoding="utf-8"))
                except (OSError, ValueError) as exc:
                    logger.warning("Active rules bundle unreadable, falling back to builtin: %s", type(exc).__name__)
            return deepcopy(BUILTIN_RULES_BUNDLE)

    def current_generation_info(self) -> dict[str, Any]:
        st = self.load_state()
        ver = str(st["active_version"])
        sha = str(st["active_sha256"])
        manual_sha = str(st.get("manual_rules_sha256") or hashlib.sha256(canonical_json_bytes(self.load_manual_rules())).hexdigest())
        gen = int(st["active_generation"])
        return {
            "rules_generation": gen,
            "rules_version": ver,
            "rules_sha256": sha,
            "manual_rules_sha256": manual_sha,
            "rules_fingerprint": f"{ver}:{sha[:12]}:{manual_sha[:8]}:g{gen}",
            "max_accepted_version": str(st["max_accepted_version"]),
        }

    def recover_if_interrupted(self) -> bool:
        """Startup recovery: if process crashed mid-switch, roll back to last healthy bundle and quarantine candidate."""
        with self._lock:
            state = self.load_state()
            intent = state.get("switching_intent")
            if not isinstance(intent, dict):
                return False
            bad_ver = str(intent.get("version") or "")
            bad_sha = str(intent.get("sha256") or "")
            prev_ver = str(intent.get("prev_version") or state["last_healthy_version"])
            prev_sha = str(intent.get("prev_sha256") or state["last_healthy_sha256"])
            if self._last_healthy_path().is_file():
                _atomic_write_bytes(self._active_path(), self._last_healthy_path().read_bytes())
            elif self._active_path().is_file() and prev_ver == "0.0.0":
                self._active_path().unlink(missing_ok=True)
            state["active_version"] = prev_ver
            state["active_sha256"] = prev_sha
            state["active_generation"] = int(state["active_generation"]) + 1
            if bad_ver and bad_sha:
                state["bad_bundles"][f"{bad_ver}:{bad_sha}"] = {
                    "version": bad_ver,
                    "sha256": bad_sha,
                    "reason": "interrupted_during_switch",
                    "failed_at": self._clock().isoformat(timespec="seconds").replace("+00:00", "Z"),
                }
            state["switching_intent"] = None
            state["last_warning"] = f"recovered_from_interrupted_switch:{bad_ver}"
            self._save_state(state)
            return True

    def record_poll_warning(self, warning: str) -> dict[str, Any]:
        """Record poll/network/expiry warning while keeping active rules untouched (anti-freeze)."""
        with self._lock:
            state = self.load_state()
            state["last_warning"] = str(warning)[:256]
            self._save_state(state)
            return {
                "ok": False,
                "kept_active": True,
                "warning": state["last_warning"],
                "active_version": state["active_version"],
                "max_accepted_version": state["max_accepted_version"],
            }

    def _gate1_verify_manifest_and_content(
        self,
        signed_package: dict[str, Any],
        state: dict[str, Any],
    ) -> tuple[dict[str, Any], bytes, bool]:
        """Gate 1: verify Ed25519 signature, size caps, sha256, expiry, rollback & quarantine."""
        if not isinstance(signed_package, dict):
            raise bad_request("RULES_BUNDLE_INVALID", "规则包信封格式无效")
        env = signed_package.get("manifest_envelope")
        content_b64 = signed_package.get("content_b64")
        if not isinstance(env, dict) or not isinstance(content_b64, str):
            raise bad_request("RULES_BUNDLE_INVALID", "缺少签名清单或规则内容")
        env_raw = canonical_json_bytes(env)
        if len(env_raw) > MAX_MANIFEST_ENVELOPE_BYTES:
            raise bad_request("RULES_BUNDLE_INVALID", "规则签名清单超过体积上限")
        if set(env.keys()) != {"schema", "domain", "key_version", "payload_b64", "sig"}:
            raise bad_request("RULES_BUNDLE_INVALID", "签名清单字段不完整或含多余字段")
        if env["schema"] != 1 or env["domain"] != TUF_MANIFEST_DOMAIN:
            raise bad_request("RULES_BUNDLE_INVALID", "签名清单域或版本不匹配")
        key_ver = str(env["key_version"])
        pub_bytes = self.public_keys.get(key_ver)
        if not pub_bytes:
            raise bad_request("RULES_BUNDLE_INVALID", f"未知规则签名密钥版本：{key_ver}")
        try:
            manifest_bytes = b64u_decode(env["payload_b64"])
            sig_bytes = b64u_decode(env["sig"])
            msg = f"{TUF_MANIFEST_DOMAIN}:{key_ver}:".encode("ascii") + manifest_bytes
            Ed25519PublicKey.from_public_bytes(pub_bytes).verify(sig_bytes, msg)
            manifest = _strict_json_loads(manifest_bytes)
            content_bytes = b64u_decode(content_b64)
        except (ValueError, InvalidSignature, UnicodeDecodeError) as exc:
            raise bad_request("RULES_BUNDLE_INVALID", "规则包签名或编码校验失败") from exc
        if len(content_bytes) == 0 or len(content_bytes) > MAX_BUNDLE_CONTENT_BYTES:
            raise bad_request("RULES_BUNDLE_INVALID", "规则包内容体积超限")
        required = {"schema", "version", "content_sha256", "client_range", "expires_at", "key_version", "issued_at"}
        if not required.issubset(manifest.keys()) or manifest["key_version"] != key_ver:
            raise bad_request("RULES_BUNDLE_INVALID", "签名清单缺少必要绑定字段")
        actual_sha = hashlib.sha256(content_bytes).hexdigest()
        if actual_sha != str(manifest["content_sha256"]):
            raise ApiError("RULES_CONTENT_TAMPERED", "规则包内容摘要与签名清单不一致", 400)
        try:
            expires_at = _parse_utc(str(manifest["expires_at"]))
            cand_ver = parse_semver_key(str(manifest["version"]))
            max_ver = parse_semver_key(str(state["max_accepted_version"]))
        except ValueError as exc:
            raise bad_request("RULES_BUNDLE_INVALID", "规则包版本或过期时间格式无效") from exc
        if expires_at <= self._clock():
            return manifest, content_bytes, True
        bad_key = f"{manifest['version']}:{actual_sha}"
        if bad_key in state.get("bad_bundles", {}):
            raise ApiError("RULES_BAD_BUNDLE_QUARANTINED", "该坏规则包已被隔离，拒绝重复加载", 409)
        if cand_ver < max_ver:
            raise ApiError("RULES_ROLLBACK_REJECTED", "规则包版本低于已接受最高版本，已拦截回放", 409)
        return manifest, content_bytes, False

    def _gate2_validate_schema_and_permissions(
        self, manifest: dict[str, Any], content_bytes: bytes
    ) -> dict[str, Any]:
        """Gate 2: client_range compatibility, strict schema, and hard permission whitelist."""
        if not version_matches_client_range(self.app_version, str(manifest["client_range"])):
            raise bad_request("RULES_BUNDLE_INVALID", f"规则包不兼容当前版本 {self.app_version}")
        try:
            bundle = _strict_json_loads(content_bytes)
        except (ValueError, UnicodeDecodeError) as exc:
            raise bad_request("RULES_BUNDLE_INVALID", "规则包 JSON 格式非法") from exc
        assert_no_forbidden_permissions(bundle)
        unknown_top = set(bundle.keys()) - ALLOWED_BUNDLE_TOP_KEYS
        if unknown_top:
            raise ApiError(
                "RULES_PERMISSION_DENIED",
                f"规则包包含白名单外字段：{sorted(unknown_top)}",
                400,
            )
        if bundle.get("schema") != 2 or str(bundle.get("version") or "") != str(manifest["version"]):
            raise bad_request("RULES_BUNDLE_INVALID", "规则包 schema 或版本号与清单不一致")
        # P1-3: Validate all community fields via compile_community_rules (SSRF, bounds, path traversal).
        validate_bundle_community_fields(bundle)
        _validate_regex_and_category_fields(bundle)
        return bundle

    def _quarantine_bad_bundle(self, state: dict[str, Any], version: str, sha256_hex: str, reason: str) -> None:
        state["bad_bundles"][f"{version}:{sha256_hex}"] = {
            "version": version,
            "sha256": sha256_hex,
            "reason": reason,
            "failed_at": self._clock().isoformat(timespec="seconds").replace("+00:00", "Z"),
        }
        self._save_state(state)

    def apply_signed_bundle(
        self,
        signed_package: dict[str, Any],
        *,
        health_check: Callable[[dict[str, Any]], bool] | None = None,
        inject_crash_mid_switch: Callable[[], None] | None = None,
        probes: tuple[str, ...] = DEFAULT_ADVERSARIAL_PROBES,
    ) -> dict[str, Any]:
        """Execute all 4 gates and atomically switch active bundle with rollback on health failure."""
        with self._lock:
            state = self.load_state()
            manifest, content_bytes, expired = self._gate1_verify_manifest_and_content(signed_package, state)
            if expired:
                return self.record_poll_warning(f"manifest_expired:{manifest['version']}")
            ver = str(manifest["version"])
            sha = str(manifest["content_sha256"])
            # P2-1: Idempotent re-poll of the exact same active bundle must NOT bump generation or write disk.
            if ver == str(state["active_version"]) and sha == str(state["active_sha256"]):
                return {
                    "ok": True,
                    "updated": False,
                    "not_modified": True,
                    "active_version": ver,
                    "max_accepted_version": state["max_accepted_version"],
                    "active_generation": state["active_generation"],
                    "content_sha256": sha,
                }
            bundle = self._gate2_validate_schema_and_permissions(manifest, content_bytes)

            # Gate 3: isolated compile & adversarial sample probe in killable child process.
            probe = run_isolated_compile_and_probe(
                bundle, probes=probes, timeout_sec=self.sandbox_timeout_sec
            )
            if not probe.ok:
                self._quarantine_bad_bundle(state, ver, sha, probe.error or "sandbox_failed")
                if probe.timed_out:
                    raise ApiError(
                        "RULES_SANDBOX_TIMEOUT",
                        f"规则试跑超时并已强杀隔离进程(pid={probe.killed_pid})，已保留当前规则",
                        400,
                    )
                raise bad_request("RULES_BUNDLE_INVALID", f"规则隔离试跑失败：{probe.error}")

            # Gate 4: stage -> backup last healthy -> write switching intent -> atomic swap -> health observe.
            prev_ver = str(state["active_version"])
            prev_sha = str(state["active_sha256"])
            staging_path = self._bundles_dir() / f"bundle_{ver}_{sha[:12]}.json"
            _atomic_write_bytes(staging_path, content_bytes)
            if self._active_path().is_file():
                _atomic_write_bytes(self._last_healthy_path(), self._active_path().read_bytes())

            state["switching_intent"] = {
                "version": ver,
                "sha256": sha,
                "staging_file": staging_path.name,
                "prev_version": prev_ver,
                "prev_sha256": prev_sha,
            }
            # Advance max_accepted_version monotonically; local rollback NEVER lowers it.
            if parse_semver_key(ver) > parse_semver_key(str(state["max_accepted_version"])):
                state["max_accepted_version"] = ver
            self._save_state(state)

            if inject_crash_mid_switch is not None:
                inject_crash_mid_switch()

            _atomic_write_bytes(self._active_path(), content_bytes)
            state["active_version"] = ver
            state["active_sha256"] = sha
            state["active_generation"] = int(state["active_generation"]) + 1
            self._save_state(state)

            healthy = True
            fail_reason = ""
            try:
                loaded = self.active_bundle()
                if hashlib.sha256(self._active_path().read_bytes()).hexdigest() != sha:
                    healthy = False
                    fail_reason = "active_digest_mismatch"
                elif health_check is not None and not bool(health_check(loaded)):
                    healthy = False
                    fail_reason = "health_observer_rejected"
            except Exception as exc:
                healthy = False
                fail_reason = f"health_exception:{type(exc).__name__}"

            if not healthy:
                if self._last_healthy_path().is_file():
                    _atomic_write_bytes(self._active_path(), self._last_healthy_path().read_bytes())
                elif prev_ver == "0.0.0":
                    self._active_path().unlink(missing_ok=True)
                state["active_version"] = prev_ver
                state["active_sha256"] = prev_sha
                state["active_generation"] = int(state["active_generation"]) + 1
                state["switching_intent"] = None
                state["last_warning"] = f"rolled_back_bad_bundle:{ver}:{fail_reason}"
                self._quarantine_bad_bundle(state, ver, sha, fail_reason)
                raise ApiError(
                    "RULES_HEALTH_CHECK_FAILED",
                    f"新规则包 {ver} 健康观察失败（{fail_reason}），已自动回退至 {prev_ver}",
                    500,
                )

            state["last_healthy_version"] = ver
            state["last_healthy_sha256"] = sha
            state["switching_intent"] = None
            state["last_warning"] = ""
            self._save_state(state)
            return {
                "ok": True,
                "updated": True,
                "active_version": ver,
                "max_accepted_version": state["max_accepted_version"],
                "active_generation": state["active_generation"],
                "content_sha256": sha,
                "sandbox_matched": probe.matched,
            }

    def rollback_to_last_healthy(self) -> dict[str, Any]:
        """Explicitly roll back active bundle to last_healthy without lowering max_accepted_version."""
        with self._lock:
            state = self.load_state()
            cur_ver = str(state["active_version"])
            cur_sha = str(state["active_sha256"])
            lh_ver = str(state["last_healthy_version"])
            lh_sha = str(state["last_healthy_sha256"])
            if cur_ver == lh_ver and cur_sha == lh_sha:
                return {
                    "ok": True,
                    "rolled_back": False,
                    "active_version": cur_ver,
                    "max_accepted_version": state["max_accepted_version"],
                    "active_generation": state["active_generation"],
                }
            if self._last_healthy_path().is_file():
                _atomic_write_bytes(self._active_path(), self._last_healthy_path().read_bytes())
            elif lh_ver == "0.0.0":
                self._active_path().unlink(missing_ok=True)
            state["active_version"] = lh_ver
            state["active_sha256"] = lh_sha
            state["active_generation"] = int(state["active_generation"]) + 1
            state["last_warning"] = f"manual_rollback_from:{cur_ver}"
            self._save_state(state)
            return {
                "ok": True,
                "rolled_back": True,
                "active_version": lh_ver,
                "max_accepted_version": state["max_accepted_version"],
                "active_generation": state["active_generation"],
            }

    def shadow_dry_run(
        self,
        signed_package: dict[str, Any],
        sample_inputs: list[str],
        *,
        probes: tuple[str, ...] = DEFAULT_ADVERSARIAL_PROBES,
    ) -> dict[str, Any]:
        """Zero-write shadow dry-run: validate Gates 1-3 and evaluate candidate samples INSIDE killable child process."""
        state = self.load_state()
        manifest, content_bytes, expired = self._gate1_verify_manifest_and_content(signed_package, state)
        if expired:
            return {"ok": False, "expired": True, "version": manifest["version"], "diffs": []}
        bundle = self._gate2_validate_schema_and_permissions(manifest, content_bytes)
        manual = self.load_manual_rules()
        probe = run_isolated_compile_and_probe(
            bundle,
            probes=probes,
            timeout_sec=self.sandbox_timeout_sec,
            evaluate_samples=list(sample_inputs),
            manual_rules=manual,
        )
        if not probe.ok:
            return {
                "ok": False,
                "timed_out": probe.timed_out,
                "terminated_process": probe.terminated_process,
                "error": probe.error,
                "diffs": [],
            }
        active = self.active_bundle()
        after_list = probe.evaluated if isinstance(probe.evaluated, list) else []
        diffs: list[dict[str, Any]] = []
        for idx, sample in enumerate(sample_inputs):
            before = resolve_effective_identification(sample, manual_rules=manual, bundle=active)
            after = after_list[idx] if idx < len(after_list) else None
            diffs.append({"sample": sample, "before": before, "after": after, "changed": before != after})
        return {
            "ok": True,
            "zero_write": True,
            "candidate_version": manifest["version"],
            "active_version": state["active_version"],
            "diffs": diffs,
        }

    # --- Manual Rules (independent storage, explicit precedence, same hard permission guard) ---
    def load_manual_rules(self) -> list[dict[str, Any]]:
        with self._lock:
            p = self._manual_path()
            if not p.is_file():
                return []
            try:
                doc = json.loads(p.read_text(encoding="utf-8"))
                return list(doc.get("rules", [])) if isinstance(doc, dict) else []
            except (OSError, ValueError) as exc:
                logger.warning("Manual rules file unreadable: %s", type(exc).__name__)
                return []

    def save_manual_rule(self, rule: dict[str, Any]) -> dict[str, Any]:
        """Persist an independent manual rule; enforces identical hard forbidden permission limits and advances generation."""
        if not isinstance(rule, dict):
            raise bad_request("RULES_BUNDLE_INVALID", "人工规则必须为对象")
        assert_no_forbidden_permissions(rule)
        allowed = {"id", "alias", "canonical_title", "category", "suggestion", "target_season", "episode_offset"}
        if rule.keys() - allowed:
            raise ApiError("RULES_PERMISSION_DENIED", "人工规则包含受限或未知字段", 400)
        rid = str(rule.get("id") or "").strip()
        if not rid:
            raise bad_request("RULES_BUNDLE_INVALID", "人工规则缺少 id")
        ct = rule.get("canonical_title")
        if ct is not None and (not isinstance(ct, str) or "/" in ct or "\\" in ct or len(ct) > 256):
            raise bad_request("RULES_BUNDLE_INVALID", "人工规则 canonical_title 包含非法路径字符或超长")
        clean = dict(rule, id=rid)
        with self._lock:
            existing = [r for r in self.load_manual_rules() if r.get("id") != rid]
            existing.append(clean)
            _atomic_write_bytes(self._manual_path(), canonical_json_bytes({"schema": 1, "rules": existing}))
            # P2-1: Mutating higher-priority manual rules MUST advance generation & fingerprint to invalidate stale plans.
            state = self.load_state()
            new_manual_sha = hashlib.sha256(canonical_json_bytes(existing)).hexdigest()
            if new_manual_sha != state.get("manual_rules_sha256"):
                state["manual_rules_sha256"] = new_manual_sha
                state["active_generation"] = int(state["active_generation"]) + 1
                self._save_state(state)
        return clean

    def delete_manual_rule(self, rule_id: str) -> bool:
        rid = str(rule_id or "").strip()
        if not rid:
            return False
        with self._lock:
            prev = self.load_manual_rules()
            kept = [r for r in prev if r.get("id") != rid]
            if len(kept) == len(prev):
                return False
            _atomic_write_bytes(self._manual_path(), canonical_json_bytes({"schema": 1, "rules": kept}))
            state = self.load_state()
            state["manual_rules_sha256"] = hashlib.sha256(canonical_json_bytes(kept)).hexdigest()
            state["active_generation"] = int(state["active_generation"]) + 1
            self._save_state(state)
            return True

    def resolve_effective(self, query: str) -> dict[str, Any] | None:
        return resolve_effective_identification(
            query, manual_rules=self.load_manual_rules(), bundle=self.active_bundle()
        )

    # --- Cross-generation side-effect preview plan guard ---
    def create_preview_plan(self, action_type: str, items: list[dict[str, Any]]) -> dict[str, Any]:
        if action_type not in _SIDE_EFFECT_ACTIONS:
            raise bad_request("RULES_BUNDLE_INVALID", f"不支持的计划动作类型：{action_type}")
        gen = self.current_generation_info()
        return {
            "plan_id": f"plan_{secrets.token_hex(8)}",
            "action_type": action_type,
            "items": deepcopy(items),
            "rules_generation": gen["rules_generation"],
            "rules_version": gen["rules_version"],
            "rules_fingerprint": gen["rules_fingerprint"],
            "created_at": self._clock().isoformat(timespec="seconds").replace("+00:00", "Z"),
        }

    def verify_plan_generation_before_commit(
        self,
        plan: dict[str, Any],
        *,
        reevaluate_item: Callable[[dict[str, Any], dict[str, Any], list[dict[str, Any]]], dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Cross-generation preview plan guard (auto vs manually edited plans).

        - Same generation: allow commit immediately.
        - Auto plan (not manually edited) across generations: 409 RULES_GENERATION_MISMATCH.
        - Manually edited plan across generations: re-verify source identity, target path, conflict & safety:
          * Unrelated rule update (0 affected items): allow commit preserving all manual edits.
          * Affected non-destructive items: reject 409 returning ONLY affected items (before -> after) while preserving all edits.
          * Delete-source / overwrite / batch-wide safety hazard: halt whole batch (0 executed) while preserving all edits.
        """
        if not isinstance(plan, dict) or plan.get("action_type") not in _SIDE_EFFECT_ACTIONS:
            raise bad_request("RULES_BUNDLE_INVALID", "无效的带副作用预览计划")
        cur = self.current_generation_info()
        if (
            plan.get("rules_generation") == cur["rules_generation"]
            and plan.get("rules_fingerprint") == cur["rules_fingerprint"]
        ):
            return {**cur, "status": "matched", "preserved_edits_count": len(plan.get("items") or [])}

        manually_edited = bool(plan.get("manually_edited"))
        items = list(plan.get("items") or [])
        if not manually_edited or reevaluate_item is None:
            raise ApiError(
                "RULES_GENERATION_MISMATCH",
                f"规则包已热更新（预览代际 {plan.get('rules_fingerprint')} != 当前 {cur['rules_fingerprint']}），请重新预览后再提交",
                409,
            )

        active_bundle = self.active_bundle()
        manual_rules = self.load_manual_rules()
        affected_items: list[dict[str, Any]] = []
        preserved_edits: list[dict[str, Any]] = []
        batch_safety_hazard = plan.get("action_type") == "delete_source"

        for idx, item in enumerate(items):
            item_copy = deepcopy(item)
            preserved_edits.append(item_copy)
            rechecked = reevaluate_item(item_copy, active_bundle, manual_rules)
            old_dst = str(item_copy.get("dst") or item_copy.get("dst_path") or "")
            new_dst = str(rechecked.get("dst") or rechecked.get("dst_path") or old_dst)
            old_src = str(item_copy.get("src") or item_copy.get("src_path") or "")
            new_src = str(rechecked.get("src") or rechecked.get("src_path") or old_src)
            has_conflict = bool(rechecked.get("conflict"))
            has_safety_risk = bool(
                rechecked.get("delete_source")
                or rechecked.get("overwrite")
                or rechecked.get("safety_violation")
                or item_copy.get("delete_source")
                or item_copy.get("overwrite")
            )
            changed = (new_dst != old_dst) or (new_src != old_src) or has_conflict or bool(rechecked.get("changed"))
            if changed or has_safety_risk:
                if has_safety_risk:
                    batch_safety_hazard = True
                affected_items.append({
                    "item_id": item_copy.get("id", idx),
                    "before": {"src": old_src, "dst": old_dst, "action": item_copy.get("action", plan.get("action_type"))},
                    "after": {
                        "src": new_src,
                        "dst": new_dst,
                        "conflict": has_conflict,
                        "delete_source": bool(rechecked.get("delete_source") or item_copy.get("delete_source")),
                        "overwrite": bool(rechecked.get("overwrite") or item_copy.get("overwrite")),
                    },
                    "reason": str(rechecked.get("reason") or "规则热更新导致目标路径或安全校验结果变化"),
                })

        if not affected_items:
            return {
                **cur,
                "status": "allowed_unaffected_manual_edits",
                "preserved_edits_count": len(preserved_edits),
                "affected_count": 0,
            }

        detail_payload = {
            "batch_halted": batch_safety_hazard,
            "executed_count": 0,
            "preserved_edits_count": len(preserved_edits),
            "preserved_edits": preserved_edits,
            "requires_review_items": affected_items,
            "previous_fingerprint": plan.get("rules_fingerprint"),
            "current_fingerprint": cur["rules_fingerprint"],
        }
        msg = (
            f"规则热更新触发删源/覆盖安全拦截，已暂停整批执行并完整保留全部 {len(preserved_edits)} 项人工校对"
            if batch_safety_hazard
            else f"规则热更新仅影响 {len(affected_items)} 项结果，其余 {len(preserved_edits) - len(affected_items)} 项人工校对已完整保留，请复核受影响项"
        )
        raise ApiError(
            "RULES_GENERATION_MISMATCH",
            msg,
            409,
            detail=json.dumps(detail_payload, ensure_ascii=False),
        )


_MANAGER_CACHE_LOCK = threading.RLock()
_MANAGER_CACHE: dict[str, RulesBundleTUFManager] = {}


def get_tuf_rules_manager(data_dir: str | Path | None = None) -> RulesBundleTUFManager:
    """Production accessor returning a per-data_dir RulesBundleTUFManager bound to APP_DATA_DIR."""
    root = str(Path(data_dir or settings.resolved_app_data_dir).resolve())
    with _MANAGER_CACHE_LOCK:
        mgr = _MANAGER_CACHE.get(root)
        if mgr is None:
            mgr = RulesBundleTUFManager(root)
            _MANAGER_CACHE[root] = mgr
        return mgr


def reset_tuf_rules_manager_cache() -> None:
    with _MANAGER_CACHE_LOCK:
        _MANAGER_CACHE.clear()


def stamp_preview_rules_generation(target_dict: dict[str, Any]) -> dict[str, Any]:
    """Stamp current TUF rules generation fields onto a preview detail/response dict in-place."""
    gen = get_tuf_rules_manager().current_generation_info()
    target_dict["rules_generation"] = gen["rules_generation"]
    target_dict["rules_version"] = gen["rules_version"]
    target_dict["rules_fingerprint"] = gen["rules_fingerprint"]
    return gen


def verify_library_repair_plan_generation(
    *,
    pdetail: dict[str, Any] | None,
    plan_items: list[dict[str, Any]],
    rules_generation: int | None = None,
    rules_fingerprint: str | None = None,
    manually_edited: bool = False,
    cleanup_empty_dirs: bool = False,
    dry_run: bool = False,
) -> None:
    """Shared P0-4/#483 cross-generation guard for library_repair apply (sync & async)."""
    if dry_run:
        return
    plan_gen = rules_generation
    plan_fp = rules_fingerprint
    if isinstance(pdetail, dict):
        if plan_gen is None and pdetail.get("rules_generation") is not None:
            plan_gen = int(pdetail["rules_generation"])
        if not plan_fp and pdetail.get("rules_fingerprint"):
            plan_fp = str(pdetail["rules_fingerprint"])
    if plan_gen is None and not plan_fp:
        return

    def _reeval(it: dict[str, Any], active_bundle: dict[str, Any], manual_rules: list[dict[str, Any]]) -> dict[str, Any]:
        src_name = str(it.get("src_name") or it.get("src_path") or "").rsplit("/", 1)[-1]
        hit = resolve_effective_identification(src_name, manual_rules=manual_rules, bundle=active_bundle)
        old_title = str(it.get("title") or "").strip()
        new_title = str(hit.get("canonical_title") or "").strip() if hit else ""
        changed = bool(new_title and old_title and new_title != old_title)
        dst_path = str(it.get("dst_path") or "")
        new_dst = dst_path.replace(old_title, new_title) if changed and old_title in dst_path else dst_path
        return {
            "src_path": it.get("src_path", ""),
            "dst_path": new_dst,
            "changed": changed,
            "delete_source": bool(it.get("delete_source") or cleanup_empty_dirs),
            "overwrite": bool(it.get("overwrite")),
            "reason": f"规则热更新将片名 {old_title} 调整为 {new_title}" if changed else "",
        }

    get_tuf_rules_manager().verify_plan_generation_before_commit(
        {
            "action_type": "delete_source" if cleanup_empty_dirs else "organize_apply",
            "rules_generation": plan_gen,
            "rules_fingerprint": plan_fp,
            "manually_edited": bool(manually_edited),
            "items": plan_items,
        },
        reevaluate_item=_reeval if manually_edited else None,
    )


def stamp_monitor_run_rules_generation(run: Any) -> None:
    """Stamp current TUF rules generation onto MonitorOrganizeRun.stats_json (0 DDL)."""
    try:
        stats = json.loads(run.stats_json) if getattr(run, "stats_json", None) else {}
        if not isinstance(stats, dict):
            stats = {}
    except ValueError as exc:
        logger.debug("monitor_run stats_json invalid, resetting dict: %s", exc)
        stats = {}
    stamp_preview_rules_generation(stats)
    run.stats_json = json.dumps(stats, ensure_ascii=False)


def verify_monitor_apply_rules_generation(
    db: Any,
    task_id: int,
    *,
    preview_run_id: int | None = None,
    rules_generation: int | None = None,
    rules_fingerprint: str | None = None,
) -> None:
    """Enforce TUF cross-generation plan guard on monitor_organize apply when bound to a preview run/generation."""
    from app.core.errors import not_found
    from app.models.monitor_organize_run import MonitorOrganizeRun

    plan_gen = rules_generation
    plan_fp = rules_fingerprint
    if preview_run_id is not None:
        prev_run = db.get(MonitorOrganizeRun, int(preview_run_id))
        if prev_run is None or prev_run.task_id != task_id:
            raise not_found("MONITOR_RUN_NOT_FOUND", "指定的预览运行记录不存在")
        try:
            prev_stats = json.loads(prev_run.stats_json) if prev_run.stats_json else {}
        except ValueError as exc:
            logger.debug("preview_run stats_json invalid: %s", exc)
            prev_stats = {}
        if isinstance(prev_stats, dict):
            if plan_gen is None and prev_stats.get("rules_generation") is not None:
                plan_gen = int(prev_stats["rules_generation"])
            if not plan_fp and prev_stats.get("rules_fingerprint"):
                plan_fp = str(prev_stats["rules_fingerprint"])
    if plan_gen is not None or plan_fp:
        get_tuf_rules_manager().verify_plan_generation_before_commit(
            {"action_type": "organize_apply", "rules_generation": plan_gen, "rules_fingerprint": plan_fp}
        )


def resolve_effective_identification(
    query: str,
    *,
    manual_rules: list[dict[str, Any]],
    bundle: dict[str, Any],
) -> dict[str, Any] | None:
    """Resolve identification/category rule: independent manual rules explicitly override bundle rules."""
    q = str(query or "").strip()
    q_low = q.casefold()
    if not q_low:
        return None
    bundle_hit: dict[str, Any] | None = None
    for item in bundle.get("anime_identify_rules", ()):
        aliases = [str(a).casefold() for a in item.get("aliases", ())]
        if str(item.get("id") or "").casefold() == q_low or q_low in aliases or any(a and a in q_low for a in aliases):
            bundle_hit = {
                "source": "rules_bundle",
                "id": item.get("id"),
                "canonical_title": item.get("canonical_title"),
                "target_season": item.get("target_season", 1),
            }
            break
    if bundle_hit is None:
        bundle_hit = match_raw_bundle_obfuscated_alias(q, bundle.get("obfuscated_aliases", ()))
    if bundle_hit is None:
        for item in bundle.get("regex_rules", ()):
            pat = str(item.get("pattern") or "")
            try:
                assert_safe_regex_pattern(pat)
                flags = re.IGNORECASE if item.get("ignore_case", True) else 0
                compiled = re.compile(pat, flags)
            except (ValueError, re.error) as exc:
                logger.warning("Skipping unsafe rules bundle regex id=%s: %s", item.get("id"), exc)
                continue
            if safe_regex_search(compiled, q, max_input_len=4096):
                bundle_hit = {
                    "source": "rules_bundle",
                    "id": item.get("id"),
                    "canonical_title": item.get("target_title", ""),
                    "category": item.get("category", ""),
                }
                break

    for mrule in manual_rules:
        mid = str(mrule.get("id") or "").casefold()
        malias = str(mrule.get("alias") or "").casefold()
        if (mid and mid == q_low) or (malias and (malias == q_low or malias in q_low)) or (
            bundle_hit is not None and mid and mid == str(bundle_hit.get("id") or "").casefold()
        ):
            return {
                "source": "manual",
                "id": mrule["id"],
                "canonical_title": mrule.get("canonical_title", ""),
                "category": mrule.get("category", ""),
                "overrode_bundle_rule": bundle_hit is not None,
            }
    return bundle_hit
