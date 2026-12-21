"""TG approval-only workflow and content_sha256-bound Ed25519 TUF rules bundle issuer.

Security boundary:
- Telegram ONLY records admin approval/rejection for an explicit approval_id.
- The issuer signs ONLY the exact content_sha256 bound to that approved record.
- Any modification to candidate bytes after approval is hard-rejected before signing.
"""
from __future__ import annotations

from dataclasses import dataclass, asdict
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
from pathlib import Path
import secrets
import threading
from typing import Any, Callable

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app.core.errors import ApiError, bad_request
from app.core.settings import settings
from app.services.rules_bundle_tuf import (
    ALLOWED_BUNDLE_TOP_KEYS,
    DEFAULT_ADVERSARIAL_PROBES,
    DEFAULT_RULES_KEY_VERSION,
    DEFAULT_SANDBOX_TIMEOUT_SEC,
    MAX_BUNDLE_CONTENT_BYTES,
    TUF_MANIFEST_DOMAIN,
    _RANGE_CLAUSE_RE,
    _atomic_write_bytes,
    _parse_utc,
    _strict_json_loads,
    _validate_regex_and_category_fields,
    assert_no_forbidden_permissions,
    b64u_encode,
    canonical_json_bytes,
    parse_semver_key,
    run_isolated_compile_and_probe,
    validate_bundle_community_fields,
)

logger = logging.getLogger(__name__)

_APPROVALS_FILE = "rules_tuf_approvals.json"
DEFAULT_PENDING_APPROVAL_TTL_SEC = 7 * 86400


@dataclass
class RulesApprovalRequest:
    approval_id: str
    version: str
    content_sha256: str
    client_range: str
    expires_at: str
    key_version: str
    created_at: str
    status: str = "pending"  # pending | approved | rejected | issued
    approver_id: str = ""
    tg_message_id: str = ""
    decided_at: str = ""
    issued_at: str = ""


class RulesApprovalIssuer:
    """Separates TG human approval from Ed25519 manifest signing bound strictly to content_sha256."""

    def __init__(
        self,
        state_dir: str | Path,
        *,
        clock: Callable[[], datetime] | None = None,
        sandbox_timeout_sec: float = DEFAULT_SANDBOX_TIMEOUT_SEC,
        pending_ttl_sec: int = DEFAULT_PENDING_APPROVAL_TTL_SEC,
    ) -> None:
        self.state_dir = Path(state_dir)
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self.sandbox_timeout_sec = float(sandbox_timeout_sec)
        self.pending_ttl_sec = max(60, int(pending_ttl_sec))
        self._lock = threading.RLock()

    def _store_path(self) -> Path:
        return self.state_dir / _APPROVALS_FILE

    def _load(self) -> dict[str, dict[str, Any]]:
        """GLM P2: Distinguish missing file (empty dict) vs existing corrupt/unreadable file (Fail-Closed)."""
        p = self._store_path()
        if not p.exists():
            return {}
        if not p.is_file():
            raise ApiError("RULES_BUNDLE_INVALID", "审批存储路径无效，已拒绝操作以保护审计记录", 500)
        try:
            doc = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError) as exc:
            logger.error("Approval store corrupted or unreadable: %s", type(exc).__name__)
            raise ApiError("RULES_BUNDLE_INVALID", "审批存储文件损坏或不可读，已拒绝写入以保护历史审批记录", 500) from exc
        if not isinstance(doc, dict):
            raise ApiError("RULES_BUNDLE_INVALID", "审批存储格式损坏，已拒绝覆写", 500)
        return dict(doc)

    def _save(self, records: dict[str, dict[str, Any]]) -> None:
        _atomic_write_bytes(self._store_path(), canonical_json_bytes(records))

    def _now_iso(self) -> str:
        return self._clock().astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")

    def create_approval_request(
        self,
        candidate_bytes: bytes,
        *,
        version: str,
        client_range: str,
        expires_at: str,
        key_version: str = DEFAULT_RULES_KEY_VERSION,
        probes: tuple[str, ...] = DEFAULT_ADVERSARIAL_PROBES,
    ) -> tuple[RulesApprovalRequest, str]:
        """Pre-validate candidate bundle (whitelist + isolated probe) and build TG approval prompt."""
        if not isinstance(candidate_bytes, (bytes, bytearray)) or not (0 < len(candidate_bytes) <= MAX_BUNDLE_CONTENT_BYTES):
            raise bad_request("RULES_BUNDLE_INVALID", "候选规则包体积无效")
        try:
            parse_semver_key(version)
            exp_dt = _parse_utc(expires_at)
            bundle = _strict_json_loads(bytes(candidate_bytes))
        except (ValueError, UnicodeDecodeError) as exc:
            raise bad_request("RULES_BUNDLE_INVALID", "候选规则包格式或时间无效") from exc
        if exp_dt <= self._clock():
            raise bad_request("RULES_BUNDLE_INVALID", "候选规则包过期时间已失效")
        clauses = [c.strip() for c in str(client_range or "").split(",") if c.strip()]
        if not clauses or not all(_RANGE_CLAUSE_RE.fullmatch(c) for c in clauses):
            raise bad_request("RULES_BUNDLE_INVALID", "适用客户端版本范围格式无效")
        assert_no_forbidden_permissions(bundle)
        if set(bundle.keys()) - ALLOWED_BUNDLE_TOP_KEYS:
            raise ApiError("RULES_PERMISSION_DENIED", "候选规则包包含白名单外字段", 400)
        if bundle.get("schema") != 2 or str(bundle.get("version") or "") != version:
            raise bad_request("RULES_BUNDLE_INVALID", "候选规则包版本号不一致")
        validate_bundle_community_fields(bundle)
        _validate_regex_and_category_fields(bundle)
        probe = run_isolated_compile_and_probe(
            bundle, probes=probes, timeout_sec=self.sandbox_timeout_sec
        )
        if not probe.ok:
            if probe.timed_out:
                raise ApiError("RULES_SANDBOX_TIMEOUT", "候选规则预检超时，已终止隔离进程", 400)
            raise bad_request("RULES_BUNDLE_INVALID", f"候选规则预检失败：{probe.error}")

        digest = hashlib.sha256(bytes(candidate_bytes)).hexdigest()
        req = RulesApprovalRequest(
            approval_id=f"apr_{secrets.token_hex(8)}",
            version=version,
            content_sha256=digest,
            client_range=client_range,
            expires_at=expires_at,
            key_version=key_version,
            created_at=self._now_iso(),
        )
        with self._lock:
            records = self._load()
            records[req.approval_id] = asdict(req)
            self._save(records)
        tg_prompt = (
            f"[规则包发布审批] approval_id={req.approval_id}\n"
            f"版本: {req.version} | 适用客户端: {req.client_range}\n"
            f"SHA-256: {req.content_sha256}\n"
            f"有效期至: {req.expires_at} | 密钥版本: {req.key_version}"
        )
        return req, tg_prompt

    def _assert_not_expired(self, raw: dict[str, Any]) -> None:
        now = self._clock().astimezone(timezone.utc)
        try:
            exp_dt = _parse_utc(str(raw.get("expires_at") or ""))
            created_dt = _parse_utc(str(raw.get("created_at") or ""))
        except ValueError as exc:
            raise bad_request("RULES_BUNDLE_INVALID", "审批记录时间字段损坏") from exc
        if exp_dt <= now:
            raise bad_request("RULES_BUNDLE_INVALID", "候选规则包已超过有效期，请重新发起审批")
        if created_dt + timedelta(seconds=self.pending_ttl_sec) <= now:
            raise bad_request("RULES_APPROVAL_REQUIRED", "审批请求已超过待处理有效期（TTL），请重新发起审批")

    def record_tg_decision(
        self,
        approval_id: str,
        *,
        approved: bool,
        approver_id: str,
        tg_message_id: str = "",
    ) -> RulesApprovalRequest:
        """TG callback ONLY flips approval state; it can never supply or mutate bundle content."""
        with self._lock:
            records = self._load()
            raw = records.get(approval_id)
            if not isinstance(raw, dict):
                raise bad_request("RULES_APPROVAL_REQUIRED", "审批记录不存在")
            if raw.get("status") != "pending":
                raise bad_request("RULES_APPROVAL_REQUIRED", f"该审批已处理（{raw.get('status')}）")
            self._assert_not_expired(raw)
            raw["status"] = "approved" if approved else "rejected"
            raw["approver_id"] = str(approver_id)
            raw["tg_message_id"] = str(tg_message_id)
            raw["decided_at"] = self._now_iso()
            records[approval_id] = raw
            self._save(records)
            return RulesApprovalRequest(**raw)

    def issue_signed_package(
        self,
        approval_id: str,
        candidate_bytes: bytes,
        *,
        private_key: Ed25519PrivateKey,
        key_version: str = DEFAULT_RULES_KEY_VERSION,
    ) -> dict[str, Any]:
        """Sign TUF manifest strictly bound to approved content_sha256; reject any post-approval tampering or expiry."""
        with self._lock:
            records = self._load()
            raw = records.get(approval_id)
            if not isinstance(raw, dict) or raw.get("status") != "approved":
                raise ApiError("RULES_APPROVAL_REQUIRED", "规则包未获审批或审批状态无效", 403)
            self._assert_not_expired(raw)
            if str(raw.get("key_version")) != key_version:
                raise bad_request("RULES_BUNDLE_INVALID", "签发密钥版本与审批记录不一致")
            actual_sha = hashlib.sha256(bytes(candidate_bytes)).hexdigest()
            if actual_sha != str(raw.get("content_sha256")):
                raise ApiError(
                    "RULES_CONTENT_TAMPERED",
                    "检测到规则包内容在审批后被篡改（SHA-256 不匹配），已拒绝签发，请重新发起审批",
                    400,
                )
            issued_at = self._now_iso()
            manifest = {
                "schema": 1,
                "version": str(raw["version"]),
                "content_sha256": actual_sha,
                "client_range": str(raw["client_range"]),
                "expires_at": str(raw["expires_at"]),
                "key_version": key_version,
                "issued_at": issued_at,
            }
            manifest_bytes = canonical_json_bytes(manifest)
            msg = f"{TUF_MANIFEST_DOMAIN}:{key_version}:".encode("ascii") + manifest_bytes
            sig = private_key.sign(msg)
            envelope = {
                "schema": 1,
                "domain": TUF_MANIFEST_DOMAIN,
                "key_version": key_version,
                "payload_b64": b64u_encode(manifest_bytes),
                "sig": b64u_encode(sig),
            }
            raw["status"] = "issued"
            raw["issued_at"] = issued_at
            records[approval_id] = raw
            self._save(records)
            return {
                "manifest_envelope": envelope,
                "content_b64": b64u_encode(bytes(candidate_bytes)),
            }


def get_rules_approval_issuer(state_dir: str | Path | None = None) -> RulesApprovalIssuer:
    """Production accessor returning RulesApprovalIssuer bound to APP_DATA_DIR."""
    return RulesApprovalIssuer(Path(state_dir or settings.resolved_app_data_dir).resolve())
