"""v2.36.0: 115 磁力搜索订阅源与自动离线下载调度服务。

能力闭环：
- 用户可创建多条「磁力搜索订阅」（关键词、来源 `torznab`/`magnet_rss`/`pansou`、包含/排除正则、体积上下限、目标 115 账号与保存目录、是否自动启用广告过滤）；
- 每次手动执行或定时调度自动检索各磁力源 → 正则/体积筛选 → 按 `info_hash` 幂等去重 → 自动创建 `offline` 任务并提交 115 离线下载；
- 115 离线完成后由 `poll_offline_tasks` 自动触发广告文件过滤并唤醒监控整理入库。
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import math
import re
from typing import Any
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import bad_request, not_found
from app.services import operation_logs
from app.services.offline_downloads import extract_info_hash, submit_offline_task
from app.services.outbound_probe_coordinator import CircuitOpenError, outbound_probe_coordinator
from app.services.resource_search import ensure_default_sources
from app.services.resource_search_providers import ProviderResult, get_provider
from app.services.system_config_store import read_config_raw, write_config_raw
from app.services.tasks import create_task

logger = logging.getLogger(__name__)

MAGNET_SUBS_CONFIG_KEY = "magnet_subscriptions"
_MAX_SUBMITTED_HASHES = 500


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _load_subs(db: Session) -> list[dict[str, Any]]:
    data = read_config_raw(db, MAGNET_SUBS_CONFIG_KEY)
    if isinstance(data, dict) and isinstance(data.get("items"), list):
        return [x for x in data["items"] if isinstance(x, dict)]
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    return []


def _save_subs(db: Session, items: list[dict[str, Any]]) -> None:
    write_config_raw(db, MAGNET_SUBS_CONFIG_KEY, {"items": items})


def _validate_regex(pattern: str, field_name: str) -> str:
    p = str(pattern or "").strip()
    if not p:
        return ""
    if len(p) > 200:
        raise bad_request("MAGNET_SUB_INVALID", f"{field_name} 长度不能超过 200 字符")
    try:
        re.compile(p)
    except re.error as exc:
        raise bad_request("MAGNET_SUB_INVALID", f"{field_name} 正则语法无效：{exc}") from exc
    return p


def _normalize_sub_fields(payload: dict[str, Any], *, existing: dict[str, Any] | None = None) -> dict[str, Any]:
    base = dict(existing) if existing else {
        "id": f"msub-{uuid.uuid4().hex[:12]}",
        "name": "",
        "keyword": "",
        "enabled": True,
        "source_keys": ["torznab", "magnet_rss"],
        "include_regex": "",
        "exclude_regex": "",
        "min_size_mb": 0.0,
        "max_size_mb": 0.0,
        "account_name": "",
        "savepath": "/离线下载",
        "ad_filter_enabled": True,
        "max_per_run": 5,
        "last_run_at": None,
        "last_matched": 0,
        "last_submitted": 0,
        "last_error": None,
        "submitted_hashes": [],
        "created_at": _now_iso(),
    }
    if "name" in payload and payload["name"] is not None:
        base["name"] = str(payload["name"]).strip()
    if "keyword" in payload and payload["keyword"] is not None:
        base["keyword"] = str(payload["keyword"]).strip()
    if not base["keyword"]:
        raise bad_request("MAGNET_SUB_INVALID", "订阅搜索关键词不能为空")
    if not base["name"]:
        base["name"] = base["keyword"]
    if "enabled" in payload and payload["enabled"] is not None:
        base["enabled"] = bool(payload["enabled"])
    if "source_keys" in payload and isinstance(payload["source_keys"], list):
        keys = [str(k).strip() for k in payload["source_keys"] if str(k).strip()]
        base["source_keys"] = keys or ["torznab", "magnet_rss"]
    if "include_regex" in payload and payload["include_regex"] is not None:
        base["include_regex"] = _validate_regex(payload["include_regex"], "包含正则")
    if "exclude_regex" in payload and payload["exclude_regex"] is not None:
        base["exclude_regex"] = _validate_regex(payload["exclude_regex"], "排除正则")
    if "min_size_mb" in payload and payload["min_size_mb"] is not None:
        base["min_size_mb"] = max(0.0, float(payload["min_size_mb"]))
    if "max_size_mb" in payload and payload["max_size_mb"] is not None:
        base["max_size_mb"] = max(0.0, float(payload["max_size_mb"]))
    if "account_name" in payload and payload["account_name"] is not None:
        base["account_name"] = str(payload["account_name"]).strip()
    if "savepath" in payload and payload["savepath"] is not None:
        sp = "/" + str(payload["savepath"]).strip().strip("/")
        base["savepath"] = sp if sp != "/" else "/离线下载"
    if "ad_filter_enabled" in payload and payload["ad_filter_enabled"] is not None:
        base["ad_filter_enabled"] = bool(payload["ad_filter_enabled"])
    if "max_per_run" in payload and payload["max_per_run"] is not None:
        base["max_per_run"] = max(1, min(50, int(payload["max_per_run"])))
    base["updated_at"] = _now_iso()
    return base


def _public_sub(item: dict[str, Any]) -> dict[str, Any]:
    out = dict(item)
    hashes = out.pop("submitted_hashes", [])
    out["submitted_count"] = len(hashes) if isinstance(hashes, list) else 0
    return out


def list_magnet_subscriptions(db: Session) -> list[dict[str, Any]]:
    return [_public_sub(x) for x in _load_subs(db)]


def create_magnet_subscription(db: Session, payload: dict[str, Any]) -> dict[str, Any]:
    items = _load_subs(db)
    sub = _normalize_sub_fields(payload)
    items.insert(0, sub)
    _save_subs(db, items)
    return _public_sub(sub)


def update_magnet_subscription(db: Session, sub_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    items = _load_subs(db)
    idx = next((i for i, x in enumerate(items) if str(x.get("id")) == str(sub_id)), None)
    if idx is None:
        raise not_found("MAGNET_SUB_NOT_FOUND", f"未找到磁力订阅 {sub_id}")
    items[idx] = _normalize_sub_fields(payload, existing=items[idx])
    _save_subs(db, items)
    return _public_sub(items[idx])


def delete_magnet_subscription(db: Session, sub_id: str) -> bool:
    items = _load_subs(db)
    kept = [x for x in items if str(x.get("id")) != str(sub_id)]
    if len(kept) == len(items):
        raise not_found("MAGNET_SUB_NOT_FOUND", f"未找到磁力订阅 {sub_id}")
    _save_subs(db, kept)
    return True


class _MagnetProbeFailure(RuntimeError):
    def __init__(
        self,
        result: ProviderResult,
        *,
        status_code: int | None = None,
        retry_after_seconds: float | None = None,
    ) -> None:
        super().__init__(str(result.error or "magnet provider failed"))
        self.result = result
        self.status_code = status_code
        self.retry_after_seconds = retry_after_seconds


def _is_non_circuit_magnet_error(res: ProviderResult) -> bool:
    cls = str(getattr(res, "error_class", "") or "")
    txt = str(getattr(res, "error", "") or "")
    if cls in {"InvalidConfig", "AuthFailed"}:
        return True
    return any(tok in txt for tok in ("未配置", "站点地址不合法"))


def _search_magnet_candidates(db: Session, *, keyword: str, source_keys: list[str]) -> tuple[list[dict[str, Any]], list[str]]:
    src_rows = ensure_default_sources(db)
    candidates: list[dict[str, Any]] = []
    errors: list[str] = []
    seen_hashes: set[str] = set()
    kw_clean = str(keyword or "").strip()

    for key in source_keys:
        provider = get_provider(key)
        row = src_rows.get(key)
        if provider is None or row is None:
            continue
        if not bool(row.enabled):
            continue
        try:
            cfg = json.loads(row.config_json or "{}")
            if not isinstance(cfg, dict):
                cfg = {}
        except Exception as exc:
            logger.debug("magnet_sub parse source config failed key=%s: %s", key, exc)
            cfg = {}

        def _call_provider(prov=provider, p_cfg=cfg) -> ProviderResult:
            r = prov.search(kw_clean, 0, drive_type="magnet", drive_types=["magnet"], config=p_cfg)
            if r.error and not _is_non_circuit_magnet_error(r):
                sc = getattr(r, "status_code", None)
                ra = getattr(r, "retry_after_seconds", None)
                if sc is None and "429" in str(r.error):
                    sc = 429
                if ra is None and (sc == 429 or getattr(r, "error_class", None) == "RateLimited"):
                    ra = 60.0
                raise _MagnetProbeFailure(r, status_code=sc, retry_after_seconds=ra)
            return r

        try:
            res = outbound_probe_coordinator.execute(
                domain="magnet_rss",
                source_key=key,
                request_key=f"magnet:{key}:{kw_clean.lower()}",
                single_flight=True,
                fn=_call_provider,
            )
        except CircuitOpenError as ce:
            rem_s = max(1, int(math.ceil(ce.remaining_seconds)))
            err_line = f"{key}: 熔断冷却中（剩余 {rem_s}s）"
            if err_line not in errors:
                errors.append(err_line)
            continue
        except _MagnetProbeFailure as pf:
            res = pf.result
        except Exception as exc:
            err_line = f"{key}: {exc}"
            if err_line not in errors:
                errors.append(err_line)
            continue

        if res.error:
            err_line = f"{key}: {res.error}"
            if err_line not in errors:
                errors.append(err_line)
        for it in res.items:
            url = str(it.get("shareurl") or "").strip()
            if not url.lower().startswith("magnet:?"):
                continue
            ih = extract_info_hash(url) or url.split("&")[0].lower()
            if ih in seen_hashes:
                continue
            seen_hashes.add(ih)
            item_copy = dict(it)
            item_copy["info_hash"] = ih
            item_copy["source_key"] = key
            candidates.append(item_copy)
    return candidates, errors


def _filter_candidates(candidates: list[dict[str, Any]], sub: dict[str, Any]) -> list[dict[str, Any]]:
    inc_re = re.compile(sub["include_regex"], re.IGNORECASE) if sub.get("include_regex") else None
    exc_re = re.compile(sub["exclude_regex"], re.IGNORECASE) if sub.get("exclude_regex") else None
    min_b = int(float(sub.get("min_size_mb") or 0) * 1024 * 1024)
    max_b = int(float(sub.get("max_size_mb") or 0) * 1024 * 1024)
    known = set(sub.get("submitted_hashes") or [])

    matched: list[dict[str, Any]] = []
    for item in candidates:
        title = str(item.get("taskname") or "")
        ih = str(item.get("info_hash") or "")
        size_b = int(item.get("size_bytes") or 0)
        if ih and ih in known:
            continue
        if inc_re and not inc_re.search(title):
            continue
        if exc_re and exc_re.search(title):
            continue
        if min_b > 0 and size_b > 0 and size_b < min_b:
            continue
        if max_b > 0 and size_b > 0 and size_b > max_b:
            continue
        matched.append(item)
    return matched


def run_magnet_subscription(
    db: Session,
    sub_id: str,
    *,
    dry_run: bool = False,
    trigger: str = "manual",
) -> dict[str, Any]:
    items = _load_subs(db)
    idx = next((i for i, x in enumerate(items) if str(x.get("id")) == str(sub_id)), None)
    if idx is None:
        raise not_found("MAGNET_SUB_NOT_FOUND", f"未找到磁力订阅 {sub_id}")
    sub = items[idx]

    candidates, errors = _search_magnet_candidates(
        db,
        keyword=str(sub.get("keyword") or ""),
        source_keys=list(sub.get("source_keys") or ["torznab", "magnet_rss"]),
    )
    matched = _filter_candidates(candidates, sub)
    limit = int(sub.get("max_per_run") or 5)
    selected = matched[:limit]

    submitted: list[dict[str, Any]] = []
    known_hashes = list(sub.get("submitted_hashes") or [])

    if not dry_run:
        for cand in selected:
            magnet_url = str(cand["shareurl"])
            title = str(cand.get("taskname") or sub["name"])[:240]
            ih = str(cand.get("info_hash") or extract_info_hash(magnet_url))
            try:
                task = create_task(
                    db,
                    task_type="offline",
                    taskname=title,
                    shareurl=magnet_url,
                    savepath=str(sub.get("savepath") or "/离线下载"),
                    account_name=str(sub.get("account_name") or "").strip() or None,
                    enabled=True,
                    force=True,
                )
                sres = submit_offline_task(db, task, trigger=f"magnet_sub:{trigger}")
                if sres.get("ok"):
                    if ih and ih not in known_hashes:
                        known_hashes.append(ih)
                    submitted.append({"task_id": int(task.id), "title": title, "info_hash": ih, "ok": True})
                else:
                    submitted.append({"task_id": int(task.id), "title": title, "info_hash": ih, "ok": False, "error": sres.get("error")})
            except Exception as exc:
                errors.append(f"{title[:40]}: {exc}")
                submitted.append({"title": title, "info_hash": ih, "ok": False, "error": str(exc)})

        prev_error = str(sub.get("last_error") or "").strip()
        dedup_errors = list(dict.fromkeys(str(e).strip() for e in errors if str(e).strip()))
        err_summary = "; ".join(dedup_errors[:3]) if dedup_errors else None
        sub["submitted_hashes"] = known_hashes[-_MAX_SUBMITTED_HASHES:]
        sub["last_run_at"] = _now_iso()
        sub["last_matched"] = len(matched)
        sub["last_submitted"] = sum(1 for s in submitted if s.get("ok"))
        sub["last_error"] = err_summary
        if err_summary and sub["last_submitted"] == 0 and prev_error == err_summary:
            sub["consecutive_error_count"] = int(sub.get("consecutive_error_count") or 1) + 1
        elif err_summary and sub["last_submitted"] == 0:
            sub["consecutive_error_count"] = 1
        else:
            sub["consecutive_error_count"] = 0
        items[idx] = sub
        _save_subs(db, items)
        suppress_dup_alert = bool(
            trigger == "scheduler"
            and err_summary
            and sub["last_submitted"] == 0
            and prev_error == err_summary
        )
        if suppress_dup_alert:
            logger.debug(
                "magnet_sub repeated consecutive failure alert suppressed sub=%s count=%s err=%s",
                sub["id"],
                sub["consecutive_error_count"],
                err_summary,
            )
        else:
            try:
                operation_logs.write_operation_log(
                    db,
                    module="magnet_subscription",
                    action="run",
                    status="success" if not dedup_errors or sub["last_submitted"] > 0 else "failed",
                    trigger=trigger,
                    target_type="magnet_subscription",
                    target_id=str(sub["id"]),
                    target_name=str(sub["name"]),
                    summary=f"磁力订阅「{sub['name']}」命中 {len(matched)} 条，提交 115 离线 {sub['last_submitted']} 条",
                    detail={"matched": len(matched), "submitted": submitted, "errors": dedup_errors[:5]},
                )
            except Exception as exc:
                logger.debug("write magnet_sub oplog failed: %s", exc)

    return {
        "ok": True,
        "dry_run": bool(dry_run),
        "subscription": _public_sub(sub),
        "total_candidates": len(candidates),
        "matched_count": len(matched),
        "submitted_count": sum(1 for s in submitted if s.get("ok")),
        "preview_items": selected if dry_run else submitted,
        "errors": errors,
    }


def poll_magnet_subscriptions(db: Session, *, trigger: str = "scheduler") -> dict[str, Any]:
    items = _load_subs(db)
    enabled_ids = [str(x["id"]) for x in items if x.get("enabled")]
    ran = 0
    total_submitted = 0
    for sid in enabled_ids:
        try:
            res = run_magnet_subscription(db, sid, dry_run=False, trigger=trigger)
            ran += 1
            total_submitted += int(res.get("submitted_count") or 0)
        except Exception as exc:
            logger.warning("poll magnet subscription %s failed: %s", sid, exc)
    db.commit()
    return {"ok": True, "ran": ran, "submitted": total_submitted}
