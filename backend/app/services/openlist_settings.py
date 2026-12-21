from __future__ import annotations

import logging
import posixpath
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import bad_request, forbidden
from app.core.net_safety import (
    is_masked_secret_placeholder,
    is_same_origin,
    validate_outbound_url,
)
from app.db.config_store import read_config_raw, write_config_raw
from app.models.openlist_setting import OpenListSetting
from app.services import pro_engine_bridge as _pro
from app.services.openlist_mount_mappings import MAPPINGS_KEY

logger = logging.getLogger(__name__)

OPENLIST_FALLBACK_MAPPINGS_CONFIG_KEY = "openlist.fallback_mappings"


def _norm_mount_path(raw: str) -> str:
    s = str(raw or "").strip().replace("\\", "/")
    if not s:
        return "/"
    if not s.startswith("/"):
        s = "/" + s
    out = posixpath.normpath(s)
    return "/" if out == "." else out


def normalize_openlist_fallback_mappings(raw: Any) -> dict[str, str]:
    """规范化 OpenList 播放兜底回退路径映射（dict[drive_or_prefix, openlist_mount_path]）。"""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("openlist fallback_mappings 必须为 JSON 对象（dict[str, str]）")
    out: dict[str, str] = {}
    for k, v in raw.items():
        key = str(k or "").strip()
        val = str(v or "").strip()
        if not key or not val:
            continue
        out[key] = _norm_mount_path(val)
    return out


def get_openlist_setting_readonly(db: Session) -> OpenListSetting | None:
    """纯只读查询 OpenListSetting，绝不触发 db.add / db.flush 写锁。"""
    return db.execute(select(OpenListSetting).order_by(OpenListSetting.id.asc())).scalars().first()


def get_or_create_openlist_setting(db: Session) -> OpenListSetting:
    item = get_openlist_setting_readonly(db)
    if item is None:
        item = OpenListSetting(url=None, token=None)
        db.add(item)
        db.flush()
    return item


def get_openlist_fallback_mappings(db: Session) -> dict[str, str]:
    """纯只读查询 OpenList 播放回退映射，绝不写库。"""
    try:
        raw = read_config_raw(db, OPENLIST_FALLBACK_MAPPINGS_CONFIG_KEY)
        if not isinstance(raw, dict):
            return {}
        return normalize_openlist_fallback_mappings(raw)
    except Exception as exc:
        logger.debug("get_openlist_fallback_mappings skipped: %s", exc)
        return {}


def save_openlist_fallback_mappings(db: Session, mappings: Any) -> dict[str, str]:
    normalized = normalize_openlist_fallback_mappings(mappings)
    write_config_raw(db, OPENLIST_FALLBACK_MAPPINGS_CONFIG_KEY, normalized, commit=False)
    return normalized


def load_openlist_config(item: OpenListSetting, db: Session | None = None) -> dict[str, object]:
    url = str(getattr(item, "url", "") or "").strip() or None
    token = str(getattr(item, "token", "") or "").strip()
    mappings = get_openlist_fallback_mappings(db) if db is not None else {}
    return {
        "url": url,
        "has_token": bool(token),
        "fallback_mappings": mappings,
        "fallback_pro_licensed": bool(_pro.enabled("openlist")),
    }


def update_openlist_setting(db: Session, *, payload: dict[str, object]) -> OpenListSetting:
    item = get_or_create_openlist_setting(db)
    prev_url = str(getattr(item, "url", "") or "").strip()
    prev_token = item.token
    cross_origin_changed = False

    if "url" in payload:
        url = payload.get("url")
        if url is None or not str(url).strip():
            if prev_url:
                cross_origin_changed = True
            item.url = None
        else:
            cleaned = str(url).strip()
            try:
                safe_url = validate_outbound_url(
                    cleaned,
                    allow_private_networks=True,
                    allow_loopback=True,
                    resolve_dns=True,
                )
            except ValueError as exc:
                raise bad_request("OPENLIST_URL_INVALID", str(exc)) from exc
            if prev_url and not is_same_origin(prev_url, safe_url):
                cross_origin_changed = True
            item.url = safe_url

    explicit_new_token: str | None = None
    if "token" in payload:
        raw_token = payload.get("token")
        if raw_token is not None:
            t = str(raw_token).strip()
            if t and not is_masked_secret_placeholder(t):
                explicit_new_token = t

    if explicit_new_token is not None:
        item.token = explicit_new_token
    elif cross_origin_changed:
        # INV-43: 跨源修改 OpenList URL 时必须自动清空旧 Token，防止凭据泄露至新源
        item.token = None
    if (item.url or "").rstrip("/") != prev_url.rstrip("/") or item.token != prev_token:
        write_config_raw(db, MAPPINGS_KEY, [], commit=False)

    if "fallback_mappings" in payload:
        try:
            normalized_mappings = normalize_openlist_fallback_mappings(payload.get("fallback_mappings"))
        except ValueError as exc:
            raise bad_request("OPENLIST_URL_INVALID", str(exc)) from exc
        if normalized_mappings and not _pro.enabled("openlist"):
            raise forbidden(
                "LICENSE_PRO_REQUIRED",
                "OpenList 播放兜底回退属于 Pro 进阶能力，请在「设置 → 授权」激活后使用（跨盘同步连接不受影响）",
            )
        write_config_raw(db, OPENLIST_FALLBACK_MAPPINGS_CONFIG_KEY, normalized_mappings, commit=False)

    db.flush()
    return item


def export_openlist_declarative_section(db: Session, *, include_secrets: bool = False) -> dict[str, Any]:
    """供 backup_restore 声明式导出 OpenList 配置（默认脱敏 token 与 URL 账密）。"""
    from app.core.net_safety import mask_url_credentials

    item = get_openlist_setting_readonly(db)
    raw_url = str(getattr(item, "url", "") or "").strip() or None
    url = (raw_url if include_secrets else (mask_url_credentials(raw_url) if raw_url else None))
    token = str(getattr(item, "token", "") or "").strip()
    return {
        "url": url,
        "token": (token if include_secrets else ("***" if token else "")),
        "fallback_mappings": get_openlist_fallback_mappings(db),
    }


def import_openlist_declarative_section(
    db: Session,
    raw_cfg: Any,
    *,
    dry_run: bool,
    diff_entry: dict[str, int],
) -> None:
    """供 backup_restore 声明式导入 OpenList 配置（强制 SSRF 校验 + 跨源改 URL 自动清空旧 Token）。"""
    if not isinstance(raw_cfg, dict):
        return
    item = get_openlist_setting_readonly(db)
    prev_url = str(getattr(item, "url", "") or "").strip()
    prev_tok = str(getattr(item, "token", "") or "").strip()
    prev_map = get_openlist_fallback_mappings(db)

    next_url: str | None = prev_url or None
    cross_origin_changed = False
    if "url" in raw_cfg:
        u = raw_cfg.get("url")
        if u is None or not str(u).strip():
            if prev_url:
                cross_origin_changed = True
            next_url = None
        else:
            from app.core.settings import settings

            safe_url = validate_outbound_url(
                str(u).strip(),
                allow_private_networks=True,
                allow_loopback=bool(settings.outbound_allow_loopback),
                resolve_dns=True,
            )
            if prev_url and not is_same_origin(prev_url, safe_url):
                cross_origin_changed = True
            next_url = safe_url

    explicit_new_token: str | None = None
    if "token" in raw_cfg:
        t_raw = raw_cfg.get("token")
        if t_raw is not None:
            t = str(t_raw).strip()
            if t and not is_masked_secret_placeholder(t):
                explicit_new_token = t

    next_tok = explicit_new_token if explicit_new_token is not None else (None if cross_origin_changed else (prev_tok or None))
    next_map = normalize_openlist_fallback_mappings(raw_cfg["fallback_mappings"]) if "fallback_mappings" in raw_cfg else prev_map

    changed = (next_url != (prev_url or None)) or (next_tok != (prev_tok or None)) or (next_map != prev_map)
    if not changed:
        diff_entry["unchanged"] += 1
        return
    diff_entry["create" if item is None else "update"] += 1
    if dry_run:
        return
    target = get_or_create_openlist_setting(db)
    target.url = next_url
    target.token = next_tok
    if (next_url or "").rstrip("/") != prev_url.rstrip("/") or (next_tok or "") != prev_tok:
        write_config_raw(db, MAPPINGS_KEY, [], commit=False)
    if "fallback_mappings" in raw_cfg:
        save_openlist_fallback_mappings(db, next_map)
    db.flush()


def test_openlist_escape_hatch_scoped(
    *,
    url: str | None = None,
    token: str | None = None,
    fallback_mappings: dict[str, str] | None = None,
) -> dict[str, Any]:
    """v3.3.0 WP-8: 零长持 DB 会话验证 OpenList 连通性与播放兜底回退映射可读性（INV-50）。

    安全红线：
    - 全程 `validate_outbound_url` + 10s 超时 + 只读 `/api/fs/list`；
    - 草稿 URL 与已保存地址跨源时，严禁复用库内旧 Token；
    - 响应脱敏，绝不回显签名 `raw_url`、请求 `headers` 或 Token。
    """
    from app.core.net_safety import mask_url_credentials
    from app.db.session import session_scope
    from app.thirdparty.openlist_client import OpenListClient

    with session_scope(auto_commit=False) as db:
        saved_item = get_openlist_setting_readonly(db)
        saved_url = str(getattr(saved_item, "url", "") or "").strip() if saved_item is not None else ""
        saved_token = str(getattr(saved_item, "token", "") or "").strip() if saved_item is not None else ""
        saved_mappings = get_openlist_fallback_mappings(db)

    draft_url = str(url or "").strip()
    target_url_raw = draft_url or saved_url
    if not target_url_raw:
        raise bad_request("OPENLIST_NOT_CONFIGURED", "请先填写或保存 OpenList 服务地址")

    try:
        safe_url = validate_outbound_url(
            target_url_raw,
            allow_private_networks=True,
            allow_loopback=True,
            resolve_dns=True,
        )
    except ValueError as exc:
        raise bad_request("OPENLIST_URL_INVALID", str(exc)) from exc

    draft_token = str(token or "").strip()
    if draft_token and not is_masked_secret_placeholder(draft_token):
        eff_token = draft_token
    else:
        if draft_url and saved_url and not is_same_origin(saved_url, safe_url):
            raise bad_request(
                "OPENLIST_CROSS_ORIGIN_TOKEN_REQUIRED",
                "草稿地址与已保存 OpenList 地址跨源，出于凭据防泄漏策略禁止复用库内旧 Token，请重新填写目标实例的只读 Token",
            )
        eff_token = saved_token

    if not eff_token:
        raise bad_request("OPENLIST_NOT_CONFIGURED", "请先填写或保存 OpenList 只读 Token")

    try:
        eff_mappings = (
            normalize_openlist_fallback_mappings(fallback_mappings)
            if fallback_mappings is not None
            else dict(saved_mappings)
        )
    except ValueError as exc:
        raise bad_request("OPENLIST_URL_INVALID", str(exc)) from exc

    if eff_mappings and not _pro.enabled("openlist"):
        raise forbidden(
            "LICENSE_PRO_REQUIRED",
            "OpenList 播放兜底回退属于 Pro 进阶能力，请在「设置 → 授权」激活后使用（跨盘同步基础连通测试不受影响）",
        )

    client = OpenListClient(safe_url, token=eff_token, timeout_seconds=10.0, max_retries=1)

    def _probe_dir(mount_path: str) -> tuple[bool, int, str]:
        try:
            resp = client.fs_list(mount_path, refresh=False, page=1, per_page=1)
        except Exception as exc:
            safe_err = mask_url_credentials(str(exc))[:120]
            return False, 0, f"访问失败：{safe_err}"
        if not isinstance(resp, dict):
            return False, 0, "OpenList 返回非 JSON 对象"
        code = resp.get("code")
        if code not in (200, 0, None):
            msg = mask_url_credentials(str(resp.get("message") or resp.get("msg") or f"code={code}"))[:120]
            return False, 0, msg
        data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
        content = data.get("content") if isinstance(data.get("content"), list) else []
        total = int(data.get("total") or len(content) or 0)
        return True, total, f"可读（约 {total} 项）"

    root_ok, root_cnt, root_msg = _probe_dir("/")
    mapping_results: list[dict[str, Any]] = []
    for k, mpath in eff_mappings.items():
        mok, mcnt, mmsg = _probe_dir(mpath)
        mapping_results.append(
            {"key": k, "mount_path": mpath, "ok": mok, "entry_count": mcnt, "message": mmsg}
        )

    all_ok = root_ok and all(m["ok"] for m in mapping_results)
    if not root_ok:
        summary = f"根路径连通失败：{root_msg}"
    elif not mapping_results:
        summary = f"OpenList 连通正常（根目录约 {root_cnt} 项），尚未配置播放兜底回退映射"
    elif all_ok:
        summary = f"OpenList 连通与全部 {len(mapping_results)} 条播放兜底回退映射均验证通过"
    else:
        failed_n = sum(1 for m in mapping_results if not m["ok"])
        summary = f"根路径正常，但有 {failed_n}/{len(mapping_results)} 条映射不可读，请核对挂载路径与只读权限"

    return {
        "ok": all_ok,
        "root_ok": root_ok,
        "message": summary,
        "mappings": mapping_results,
    }
