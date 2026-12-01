"""F-069: 任务套装模板服务（一键克隆「监控源 + 整理任务 + 工作流 / 追剧任务」N 份）。

设计要点：
- 仅保存声明式配置，不保存凭据（账号按 account_name 引用，自动剔除 webhook_token/cookie/password/token/api_key）。
- 支持从已有对象（from_task_id / from_source_id / from_organize_task_id / from_workflow_id）反推完整套装 payload。
- instantiate 按份顺序创建、每个对象独立 db.commit()（遵循 R2-21），单份失败记 skipped 并继续，不整批回滚。
- 名称支持 {template} / {idx} / {date} / {src} 替换，重名自动追加 -2/-3...。
- 实例化默认 enabled=False；工作流 cron 自动避开整点（无 0 * * * *）且互不重叠。
- 追剧任务实例化强制 force=True，不被 R2-50 同 shareurl 防重守卫误拦。
"""

from __future__ import annotations

from datetime import datetime
import json
import logging
import re
import secrets
from typing import Any
import uuid
from zoneinfo import ZoneInfo

from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import bad_request, not_found
from app.models.item_template import ItemTemplate
from app.models.monitor_organize_task import MonitorOrganizeTask
from app.models.monitor_source import MonitorSource
from app.models.task import Task
from app.models.workflow import Workflow
from app.services import operation_logs
from app.services.monitor_organize import applier as monitor_applier
from app.services.monitor_organize import scanner as monitor_scanner
from app.services.tasks import create_task as create_drama_task
from app.services.task_share_links import load_share_links
from app.services.workflows import engine as workflow_engine
from app.services.workflows.modules import VALID_MODULE_KEYS

logger = logging.getLogger(__name__)

_SECRET_KEYS = {
    "cookie",
    "cookies",
    "password",
    "passwd",
    "token",
    "access_token",
    "refresh_token",
    "webhook_token",
    "api_key",
    "secret",
    "secret_key",
}
_VALID_PAYLOAD_SECTIONS = ("drama_task", "monitor_source", "organize_task", "workflow")

# T10: 5 个官方内置模板（通过 payload_json.__meta__.is_builtin=true 标识，不新增数据库列）
BUILTIN_TEMPLATES_SPEC: list[dict[str, Any]] = [
    {
        "uid": "builtin-movie-single",
        "name": "电影单片",
        "description": "电影单部转存与自动整理入库（生成 STRM + NFO，冲突跳过）",
        "payload": {
            "__meta__": {"is_builtin": True, "slug": "movie-single", "version": 1},
            "drama_task": {
                "task_type": "movie",
                "taskname": "电影单片",
                "shareurl": "",
                "savepath": "/转存目录/电影",
                "pattern": "",
                "replace": "",
                "extra": {"post_actions": ["strm", "nfo"], "conflict_policy": "skip"},
            },
            "monitor_source": {
                "name": "电影监控源",
                "source_type": "account",
                "account_name": "",
                "dir_path": "/转存目录/电影",
                "recursive": True,
                "poll_seconds": 600,
                "settle_scans": 1,
            },
            "organize_task": {
                "name": "电影整理入库",
                "target_root": "/媒体库/电影",
                "mode": "dry_run",
                "conflict_policy": "skip",
                "media_type": "movie",
                "use_tmdb": True,
                "ai_enabled": True,
                "post_actions": ["strm", "nfo"],
            },
        },
    },
    {
        "uid": "builtin-drama-follow",
        "name": "剧集追更",
        "description": "剧集自动追更并开启定时搜源补全/换链（每 120 分钟检测过期源）",
        "payload": {
            "__meta__": {"is_builtin": True, "slug": "drama-follow", "version": 1},
            "drama_task": {
                "task_type": "drama",
                "taskname": "剧集追更",
                "shareurl": "",
                "savepath": "/转存目录/剧集",
                "pattern": "",
                "replace": "",
                "extra": {
                    "auto_search": {
                        "enabled": True,
                        "interval_minutes": 120,
                        "trigger": "when_outdated",
                        "allow_downgrade": False,
                    }
                },
            },
        },
    },
    {
        "uid": "builtin-variety-show",
        "name": "综艺",
        "description": "综艺节目追更与期号整理（收取正片/沉浸/加更/抢鲜，冲突移入冗余区）",
        "payload": {
            "__meta__": {"is_builtin": True, "slug": "variety-show", "version": 1},
            "drama_task": {
                "task_type": "drama",
                "taskname": "综艺追更",
                "shareurl": "",
                "savepath": "/转存目录/综艺",
                "pattern": r".*(?:正片|沉浸|加更|抢鲜|第\d+期).*",
                "replace": "",
                "extra": {
                    "auto_search": {
                        "enabled": True,
                        "interval_minutes": 180,
                        "trigger": "when_outdated",
                        "allow_downgrade": False,
                    }
                },
            },
            "monitor_source": {
                "name": "综艺监控源",
                "source_type": "account",
                "account_name": "",
                "dir_path": "/转存目录/综艺",
                "recursive": True,
                "poll_seconds": 600,
                "settle_scans": 1,
            },
            "organize_task": {
                "name": "综艺整理入库",
                "target_root": "/媒体库/综艺",
                "mode": "dry_run",
                "conflict_policy": "redundant",
                "media_type": "tv",
                "use_tmdb": True,
                "ai_enabled": True,
                "period_tag": True,
                "post_actions": ["strm", "nfo"],
            },
        },
    },
    {
        "uid": "builtin-offline-115",
        "name": "离线磁力（115）",
        "description": "115 网盘离线磁力下载 + 稳定 2 次扫描后自动入库",
        "payload": {
            "__meta__": {"is_builtin": True, "slug": "offline-115", "version": 1},
            "drama_task": {
                "task_type": "offline",
                "taskname": "离线磁力（115）",
                "shareurl": "",
                "savepath": "/转存目录/离线",
                "pattern": "",
                "replace": "",
                "extra": {"settle_scans": 2, "preferred_drives": ["115"]},
            },
            "monitor_source": {
                "name": "115 离线目录监控源",
                "source_type": "account",
                "account_name": "",
                "dir_path": "/转存目录/离线",
                "recursive": True,
                "poll_seconds": 300,
                "settle_scans": 2,
            },
        },
    },
    {
        "uid": "builtin-local-ingest",
        "name": "本地目录入库",
        "description": "监听本地下载目录并自动刮削整理至 /媒体库（默认不含综艺）",
        "payload": {
            "__meta__": {"is_builtin": True, "slug": "local-ingest", "version": 1},
            "monitor_source": {
                "name": "本地目录监控源",
                "source_type": "local",
                "account_name": "",
                "dir_path": "/downloads",
                "recursive": True,
                "poll_seconds": 600,
                "settle_scans": 1,
            },
            "organize_task": {
                "name": "本地目录整理入库",
                "target_root": "/媒体库",
                "mode": "dry_run",
                "conflict_policy": "skip",
                "media_type": "auto",
                "use_tmdb": True,
                "ai_enabled": True,
                "period_tag": False,
                "post_actions": ["strm", "nfo"],
                "include_variety": False,
            },
        },
    },
]


def is_builtin_template(tpl: ItemTemplate) -> bool:
    payload = parse_template_payload(tpl)
    meta = payload.get("__meta__")
    return isinstance(meta, dict) and bool(meta.get("is_builtin"))


def ensure_builtin_templates(db: Session) -> int:
    """T10: 幂等初始化 5 个内置官方模板，已存在则跳过，不产生重复行。"""
    existing_uids = {
        str(u)
        for u in db.scalars(
            select(ItemTemplate.uid).where(ItemTemplate.uid.in_([spec["uid"] for spec in BUILTIN_TEMPLATES_SPEC]))
        ).all()
    }
    inserted = 0
    for spec in BUILTIN_TEMPLATES_SPEC:
        if spec["uid"] in existing_uids:
            continue
        row = ItemTemplate(
            uid=spec["uid"],
            name=spec["name"],
            description=spec["description"],
            payload_json=json.dumps(spec["payload"], ensure_ascii=False),
        )
        db.add(row)
        inserted += 1
    if inserted > 0:
        db.commit()
    return inserted


def _strip_secrets(obj: Any) -> Any:
    if isinstance(obj, dict):
        cleaned: dict[str, Any] = {}
        for k, v in obj.items():
            if str(k or "").strip().lower() in _SECRET_KEYS:
                continue
            cleaned[k] = _strip_secrets(v)
        return cleaned
    if isinstance(obj, list):
        return [_strip_secrets(x) for x in obj]
    return obj


def _parse_json_safe(raw: str | None, default: Any) -> Any:
    text = str(raw or "").strip()
    if not text:
        return default
    try:
        return json.loads(text)
    except Exception:
        return default


def _extract_source_dict(src: MonitorSource) -> dict[str, Any]:
    return {
        "name": str(src.name or ""),
        "source_type": str(src.source_type or "account"),
        "account_name": str(src.account_name or ""),
        "dir_path": str(src.dir_path or ""),
        "recursive": bool(src.recursive),
        "poll_seconds": int(src.poll_seconds or 0),
        "settle_scans": int(src.settle_scans or 0),
        "video_exts": src.video_exts or "",
        "exclude_keywords": src.exclude_keywords or "",
    }


def _extract_organize_dict(task: MonitorOrganizeTask) -> dict[str, Any]:
    post_actions = _parse_json_safe(task.post_actions_json, [])
    if not isinstance(post_actions, list):
        post_actions = []
    redundant_cfg = _parse_json_safe(task.redundant_config, None)
    words_replace = _parse_json_safe(task.words_replace, None)
    return {
        "name": str(task.name or ""),
        "target_root": str(task.target_root or ""),
        "mode": str(task.mode or "dry_run"),
        "conflict_policy": str(task.conflict_policy or "skip"),
        "action_type": str(task.action_type or "move"),
        "media_type": str(task.media_type or "auto"),
        "dir_layout": str(task.dir_layout or "auto"),
        "no_new_dirs": bool(task.no_new_dirs),
        "use_tmdb": bool(task.use_tmdb),
        "max_works_per_run": int(task.max_works_per_run or 0),
        "movie_dir_template": task.movie_dir_template,
        "tv_dir_template": task.tv_dir_template,
        "season_folder_template": task.season_folder_template,
        "tv_rename_template": task.tv_rename_template,
        "movie_rename_template": task.movie_rename_template,
        "ai_enabled": bool(task.ai_enabled),
        "period_tag": bool(task.period_tag),
        "clean_empty_dirs": bool(task.clean_empty_dirs),
        "dedupe_policy": str(task.dedupe_policy or "off"),
        "move_sidecars": bool(task.move_sidecars),
        "sidecar_exts": task.sidecar_exts,
        "words_replace": words_replace,
        "post_actions": post_actions,
        "redundant_config": redundant_cfg,
    }


def _extract_workflow_dict(wf: Workflow) -> dict[str, Any]:
    raw_steps = workflow_engine.parse_steps(wf)
    steps: list[dict[str, Any]] = []
    for st in raw_steps:
        if not isinstance(st, dict):
            continue
        mod = str(st.get("module") or st.get("type") or "").strip()
        if not mod:
            continue
        cfg = _strip_secrets(st.get("config") if isinstance(st.get("config"), dict) else {})
        steps.append(
            {
                "module": mod,
                "name": st.get("name"),
                "enabled": bool(st.get("enabled", True)),
                "config": cfg,
            }
        )
    return {
        "name": str(wf.name or ""),
        "description": wf.description,
        "trigger_type": str(wf.trigger_type or "manual"),
        "crontab": wf.crontab,
        "timezone": str(wf.timezone or "Asia/Shanghai"),
        "hook_require_new_files": bool(wf.hook_require_new_files),
        "on_failure": str(wf.on_failure or "stop"),
        "steps": steps,
    }


def _extract_drama_task_dict(task: Task) -> dict[str, Any]:
    share_links = [str(x.get("url") or "").strip() for x in load_share_links(task) if x.get("url")]
    extra = _strip_secrets(_parse_json_safe(task.extra_json, {}))
    addition = _strip_secrets(_parse_json_safe(task.addition_json, {}))
    return {
        "task_type": str(task.task_type or "drama"),
        "taskname": str(task.taskname or ""),
        "shareurl": str(task.shareurl or ""),
        "shareurls": share_links,
        "savepath": str(task.savepath or ""),
        "pattern": str(task.pattern or ""),
        "replace": str(task.replace or ""),
        "enddate": task.enddate,
        "ignore_extension": bool(task.ignore_extension),
        "account_name": str(task.account_name or ""),
        "update_subdir": task.update_subdir,
        "tmdb_id": task.tmdb_id,
        "tmdb_media_type": task.tmdb_media_type,
        "addition": addition if isinstance(addition, dict) else {},
        "extra": extra if isinstance(extra, dict) else {},
    }


def _find_workflow_for_organize_task(db: Session, organize_task_id: int) -> Workflow | None:
    rows = db.scalars(select(Workflow).order_by(Workflow.id.asc())).all()
    for wf in rows:
        for st in workflow_engine.parse_steps(wf):
            if not isinstance(st, dict):
                continue
            mod = str(st.get("module") or st.get("type") or "").strip()
            if mod != "monitor_organize":
                continue
            cfg = st.get("config") if isinstance(st.get("config"), dict) else {}
            ids = cfg.get("task_ids")
            if isinstance(ids, list) and int(organize_task_id) in [int(x) for x in ids if str(x).isdigit()]:
                return wf
    return None


def _find_workflow_for_drama_task(db: Session, task: Task) -> Workflow | None:
    rows = db.scalars(select(Workflow).order_by(Workflow.id.asc())).all()
    for wf in rows:
        hook_uids = workflow_engine.parse_hook_task_uids(wf)
        if task.task_uid and task.task_uid in hook_uids:
            return wf
        for st in workflow_engine.parse_steps(wf):
            if not isinstance(st, dict):
                continue
            if str(st.get("module") or "").strip() == "drama_tasks":
                cfg = st.get("config") if isinstance(st.get("config"), dict) else {}
                ids = cfg.get("task_ids")
                if isinstance(ids, list) and int(task.id) in [int(x) for x in ids if str(x).isdigit()]:
                    return wf
    return None


def build_payload_from_existing(
    db: Session,
    *,
    from_task_id: int | None = None,
    from_source_id: int | None = None,
    from_organize_task_id: int | None = None,
    from_workflow_id: int | None = None,
    explicit_payload: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], str]:
    """从已有对象反推套装 payload，并返回 (payload, suggested_name)。"""
    payload: dict[str, Any] = {}
    suggested_name = ""

    if from_source_id is not None:
        src = db.get(MonitorSource, int(from_source_id))
        if src is None:
            raise not_found("MONITOR_SOURCE_NOT_FOUND", f"监控源 #{from_source_id} 不存在")
        payload["monitor_source"] = _extract_source_dict(src)
        suggested_name = suggested_name or f"{src.name} 模板"
        org = db.scalars(
            select(MonitorOrganizeTask)
            .where(MonitorOrganizeTask.source_id == src.id)
            .order_by(MonitorOrganizeTask.id.asc())
            .limit(1)
        ).first()
        if org is not None:
            payload["organize_task"] = _extract_organize_dict(org)
            wf = _find_workflow_for_organize_task(db, org.id)
            if wf is not None:
                payload["workflow"] = _extract_workflow_dict(wf)

    if from_organize_task_id is not None:
        org = db.get(MonitorOrganizeTask, int(from_organize_task_id))
        if org is None:
            raise not_found("MONITOR_TASK_NOT_FOUND", f"整理任务 #{from_organize_task_id} 不存在")
        payload["organize_task"] = _extract_organize_dict(org)
        suggested_name = suggested_name or f"{org.name} 模板"
        if "monitor_source" not in payload and org.source_id:
            src = db.get(MonitorSource, int(org.source_id))
            if src is not None:
                payload["monitor_source"] = _extract_source_dict(src)
        if "workflow" not in payload:
            wf = _find_workflow_for_organize_task(db, org.id)
            if wf is not None:
                payload["workflow"] = _extract_workflow_dict(wf)

    if from_task_id is not None:
        task = db.get(Task, int(from_task_id))
        if task is not None:
            payload["drama_task"] = _extract_drama_task_dict(task)
            suggested_name = suggested_name or f"{task.taskname} 模板"
            # 顺带尝试关联同账号/同目录的监控源与整理链
            if "monitor_source" not in payload and task.savepath:
                src = db.scalars(
                    select(MonitorSource)
                    .where(MonitorSource.dir_path == task.savepath)
                    .order_by(MonitorSource.id.asc())
                    .limit(1)
                ).first()
                if src is not None:
                    payload["monitor_source"] = _extract_source_dict(src)
                    if "organize_task" not in payload:
                        org = db.scalars(
                            select(MonitorOrganizeTask)
                            .where(MonitorOrganizeTask.source_id == src.id)
                            .order_by(MonitorOrganizeTask.id.asc())
                            .limit(1)
                        ).first()
                        if org is not None:
                            payload["organize_task"] = _extract_organize_dict(org)
            if "workflow" not in payload:
                wf = _find_workflow_for_drama_task(db, task)
                if wf is not None:
                    payload["workflow"] = _extract_workflow_dict(wf)
        else:
            # 兼容：若传的 from_task_id 是整理任务 ID 且未命中追剧任务，则回落查 MonitorOrganizeTask
            org = db.get(MonitorOrganizeTask, int(from_task_id))
            if org is None:
                raise not_found("TASK_NOT_FOUND", f"任务 #{from_task_id} 不存在")
            payload["organize_task"] = _extract_organize_dict(org)
            suggested_name = suggested_name or f"{org.name} 模板"
            if "monitor_source" not in payload and org.source_id:
                src = db.get(MonitorSource, int(org.source_id))
                if src is not None:
                    payload["monitor_source"] = _extract_source_dict(src)
            if "workflow" not in payload:
                wf = _find_workflow_for_organize_task(db, org.id)
                if wf is not None:
                    payload["workflow"] = _extract_workflow_dict(wf)

    if from_workflow_id is not None:
        wf = db.get(Workflow, int(from_workflow_id))
        if wf is None:
            raise not_found("WORKFLOW_NOT_FOUND", f"工作流 #{from_workflow_id} 不存在")
        payload["workflow"] = _extract_workflow_dict(wf)
        suggested_name = suggested_name or f"{wf.name} 模板"
        # 尝试关联工作流里引用的首个整理任务与监控源
        if "organize_task" not in payload:
            for st in workflow_engine.parse_steps(wf):
                if not isinstance(st, dict):
                    continue
                if str(st.get("module") or "").strip() == "monitor_organize":
                    cfg = st.get("config") if isinstance(st.get("config"), dict) else {}
                    ids = cfg.get("task_ids")
                    if isinstance(ids, list) and ids:
                        first_id = int(ids[0]) if str(ids[0]).isdigit() else None
                        if first_id:
                            org = db.get(MonitorOrganizeTask, first_id)
                            if org is not None:
                                payload["organize_task"] = _extract_organize_dict(org)
                                if "monitor_source" not in payload and org.source_id:
                                    src = db.get(MonitorSource, int(org.source_id))
                                    if src is not None:
                                        payload["monitor_source"] = _extract_source_dict(src)
                                break

    if isinstance(explicit_payload, dict) and explicit_payload:
        for k, v in explicit_payload.items():
            if k in _VALID_PAYLOAD_SECTIONS and isinstance(v, dict):
                payload[k] = _strip_secrets(v)

    payload = _strip_secrets(payload)
    if not any(k in payload for k in _VALID_PAYLOAD_SECTIONS):
        raise bad_request(
            "TEMPLATE_PAYLOAD_EMPTY",
            "模板 payload 不能为空，需至少包含 monitor_source / organize_task / workflow / drama_task 之一，或传入 from_*_id",
        )
    return payload, suggested_name


def parse_template_payload(tpl: ItemTemplate) -> dict[str, Any]:
    raw = _parse_json_safe(tpl.payload_json, {})
    return raw if isinstance(raw, dict) else {}


def list_templates(db: Session, *, builtin: bool | None = None) -> list[ItemTemplate]:
    ensure_builtin_templates(db)
    rows = list(db.scalars(select(ItemTemplate).order_by(ItemTemplate.id.desc())).all())
    if builtin is True:
        return [r for r in rows if is_builtin_template(r)]
    if builtin is False:
        return [r for r in rows if not is_builtin_template(r)]
    return rows


def get_template(db: Session, template_ref: int | str) -> ItemTemplate:
    ensure_builtin_templates(db)
    raw = str(template_ref).strip()
    row: ItemTemplate | None = None
    if raw.isdigit():
        row = db.get(ItemTemplate, int(raw))
    if row is None:
        row = db.scalars(select(ItemTemplate).where(ItemTemplate.uid == raw).limit(1)).first()
    if row is None:
        raise not_found("TEMPLATE_NOT_FOUND", "模板不存在")
    return row


def create_template(
    db: Session,
    *,
    name: str | None = None,
    description: str | None = None,
    payload: dict[str, Any] | None = None,
    from_task_id: int | None = None,
    from_source_id: int | None = None,
    from_organize_task_id: int | None = None,
    from_workflow_id: int | None = None,
) -> ItemTemplate:
    resolved_payload, suggested_name = build_payload_from_existing(
        db,
        from_task_id=from_task_id,
        from_source_id=from_source_id,
        from_organize_task_id=from_organize_task_id,
        from_workflow_id=from_workflow_id,
        explicit_payload=payload,
    )
    final_name = str(name or "").strip() or suggested_name or f"任务套装模板 {datetime.now(ZoneInfo('Asia/Shanghai')).strftime('%Y%m%d')}"
    row = ItemTemplate(
        uid=uuid.uuid4().hex,
        name=final_name[:255],
        description=str(description).strip()[:1000] if description else None,
        payload_json=json.dumps(resolved_payload, ensure_ascii=False),
    )
    db.add(row)
    db.flush()
    return row


def delete_template(db: Session, template_ref: int | str) -> None:
    row = get_template(db, template_ref)
    if is_builtin_template(row):
        raise bad_request("TEMPLATE_BUILTIN_READONLY", "内置官方模板为只读，不允许删除")
    db.delete(row)
    db.flush()


_SUPPORTED_PLACEHOLDERS = {"template", "idx", "date", "src"}
_PLACEHOLDER_RE = re.compile(r"\{([^{}\s]+)\}")


def _find_unsupported_placeholders(pattern: str | None) -> list[str]:
    if not pattern:
        return []
    found: list[str] = []
    for m in _PLACEHOLDER_RE.finditer(str(pattern)):
        tok = m.group(1)
        if tok not in _SUPPORTED_PLACEHOLDERS and f"{{{tok}}}" not in found:
            found.append(f"{{{tok}}}")
    return found


def _render_pattern(pattern: str, *, template: str, idx: int, date_str: str, src: str = "") -> str:
    text = str(pattern or "{template} - {idx}")
    text = text.replace("{template}", template)
    text = text.replace("{idx}", str(idx))
    text = text.replace("{date}", date_str)
    text = text.replace("{src}", src or template)
    return text.strip() or f"{template} - {idx}"


def _ensure_unique_name(candidate: str, existing: set[str]) -> str:
    base = candidate.strip() or "未命名"
    if base not in existing:
        existing.add(base)
        return base
    suffix = 2
    while f"{base}-{suffix}" in existing:
        suffix += 1
    unique = f"{base}-{suffix}"
    existing.add(unique)
    return unique


def _shift_minute_field(minute_expr: str, offset: int) -> str:
    """将 cron 分钟段平移 offset 分钟并避开整点 0，保证合法 5 段 crontab。"""
    expr = str(minute_expr or "").strip()
    if not expr or expr == "*":
        m = ((7 + offset) % 59) + 1
        return str(m)
    if expr.startswith("*/"):
        try:
            step = max(5, min(30, int(expr[2:])))
        except ValueError:
            step = 15
        start = ((3 + offset) % step) or 1
        vals: list[int] = []
        v = start
        while v < 60:
            if v == 0:
                v = 1
            if v not in vals:
                vals.append(v)
            v += step
        return ",".join(str(x) for x in vals[:12])
    # 逗号分隔数字列表或单数字
    parts = [p.strip() for p in expr.split(",") if p.strip()]
    if parts and all(p.isdigit() for p in parts):
        shifted: list[int] = []
        for p in parts:
            nv = (int(p) + offset) % 60
            if nv == 0:
                nv = 1 if (1 not in shifted) else 2
            while nv in shifted:
                nv = (nv + 1) % 60 or 1
            shifted.append(nv)
        shifted.sort()
        return ",".join(str(x) for x in shifted)
    # 其他范围表达式回退为错峰单分钟
    m = ((7 + offset) % 59) + 1
    return str(m)


def _has_top_of_hour(crontab: str) -> bool:
    fields = str(crontab or "").strip().split()
    if len(fields) != 5:
        return True
    m_tokens = [t.strip() for t in fields[0].split(",")]
    return "0" in m_tokens or fields[0] in {"*", "*/1"}


def _allocate_safe_crontab(base_cron: str | None, used_crons: set[str], idx: int, timezone_name: str = "Asia/Shanghai") -> str:
    """为实例化工作流分配合法、不撞车、非整点（无 0 * * * *）的 crontab。"""
    raw = str(base_cron or "").strip()
    fields = raw.split()
    if len(fields) != 5:
        fields = ["7", "*", "*", "*", "*"]
    m_expr, h_expr, dom_expr, mon_expr, dow_expr = fields

    # 即使 idx=1，若原 cron 在整点或已被占用，也必须错开
    step_offsets = [((idx - 1) * 7) + k * 3 for k in range(40)]
    for off in step_offsets:
        new_m = _shift_minute_field(m_expr, off)
        candidate = f"{new_m} {h_expr} {dom_expr} {mon_expr} {dow_expr}"
        if _has_top_of_hour(candidate):
            continue
        if candidate in used_crons:
            continue
        try:
            CronTrigger.from_crontab(candidate, timezone=timezone_name)
        except Exception:
            continue
        used_crons.add(candidate)
        return candidate

    # 极端兜底：按分钟 1..59 找一个未占用的错峰时间
    for m in range(1, 60):
        candidate = f"{m} * * * *"
        if candidate not in used_crons:
            used_crons.add(candidate)
            return candidate
    fallback = f"{(idx * 7) % 58 + 1} * * * *"
    used_crons.add(fallback)
    return fallback


def _normalize_workflow_steps(
    raw_steps: Any,
    *,
    organize_task_id: int | None,
    drama_task_id: int | None,
) -> list[dict[str, Any]]:
    steps_in = raw_steps if isinstance(raw_steps, list) else []
    normalized: list[dict[str, Any]] = []
    for st in steps_in:
        if not isinstance(st, dict):
            continue
        mod = str(st.get("module") or st.get("type") or "").strip()
        if mod not in VALID_MODULE_KEYS:
            continue
        cfg = dict(st.get("config") or {}) if isinstance(st.get("config"), dict) else {}
        if mod == "monitor_organize" and organize_task_id is not None:
            cfg["task_ids"] = [int(organize_task_id)]
        elif mod == "drama_tasks" and drama_task_id is not None:
            cfg["task_ids"] = [int(drama_task_id)]
        normalized.append(
            {
                "module": mod,
                "name": st.get("name"),
                "enabled": bool(st.get("enabled", True)),
                "config": cfg,
            }
        )
    if not normalized:
        default_cfg: dict[str, Any] = {"task_ids": [int(organize_task_id)]} if organize_task_id is not None else {}
        normalized = [{"module": "monitor_organize", "name": "监控整理", "enabled": True, "config": default_cfg}]
    return normalized


def _reload_workflow_crons_safe() -> None:
    try:
        from app.extensions.runtime.task_scheduler import task_scheduler_manager

        if task_scheduler_manager.scheduler is not None:
            workflow_engine.apply_workflow_cron_jobs(task_scheduler_manager.scheduler)
    except Exception:
        logger.debug("实例化模板后刷新工作流定时调度失败", exc_info=True)


def instantiate_template(
    db: Session,
    template_ref: int | str,
    *,
    count: int = 1,
    name_pattern: str = "{template} - {idx}",
    dir_path_override: str | None = None,
    target_root_override: str | None = None,
    enable: bool = False,
) -> dict[str, Any]:
    """按模板批量实例化 N 份套装对象；每个对象独立 commit，单条失败记 skipped 不整批回滚。"""
    tpl = get_template(db, template_ref)
    tpl_id = int(tpl.id)
    tpl_name = str(tpl.name or f"模板#{tpl_id}")
    payload = parse_template_payload(tpl)
    cnt = max(1, min(20, int(count or 1)))
    pattern = str(name_pattern or "{template} - {idx}").strip() or "{template} - {idx}"
    date_str = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y%m%d")
    warnings: list[str] = []
    for field_name, raw_val in (
        ("name_pattern", pattern),
        ("dir_path_override", dir_path_override),
        ("target_root_override", target_root_override),
    ):
        bad_vars = _find_unsupported_placeholders(raw_val)
        if bad_vars:
            warnings.append(
                f"{field_name} 含不支持的变量 {' / '.join(bad_vars)}（可用变量：{{template}} / {{idx}} / {{date}} / {{src}}）"
            )

    existing_drama_names = {str(x) for x in db.scalars(select(Task.taskname)).all() if x}
    existing_source_names = {str(x) for x in db.scalars(select(MonitorSource.name)).all() if x}
    existing_org_names = {str(x) for x in db.scalars(select(MonitorOrganizeTask.name)).all() if x}
    existing_wf_names = {str(x) for x in db.scalars(select(Workflow.name)).all() if x}
    used_crons = {
        str(x).strip()
        for x in db.scalars(select(Workflow.crontab).where(Workflow.crontab.is_not(None))).all()
        if str(x or "").strip()
    }
    # 释放初始读事务，避免后续独立提交前持有旧快照
    db.commit()

    created: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    any_cron_enabled = False

    drama_cfg = payload.get("drama_task") if isinstance(payload.get("drama_task"), dict) else None
    source_cfg = payload.get("monitor_source") if isinstance(payload.get("monitor_source"), dict) else None
    org_cfg = payload.get("organize_task") if isinstance(payload.get("organize_task"), dict) else None
    wf_cfg = payload.get("workflow") if isinstance(payload.get("workflow"), dict) else None

    for idx in range(1, cnt + 1):
        base_name = _render_pattern(pattern, template=tpl_name, idx=idx, date_str=date_str)
        entry: dict[str, Any] = {"index": idx, "name": base_name}
        created_drama_id: int | None = None
        created_source_id: int | None = None
        created_org_id: int | None = None
        created_wf_id: int | None = None

        # 1) 追剧任务（独立 commit；force=True 绕过 R2-50 同 shareurl 防重）
        if drama_cfg is not None:
            try:
                t_name = _ensure_unique_name(base_name, existing_drama_names)
                savepath = str(dir_path_override or drama_cfg.get("savepath") or "").strip()
                if dir_path_override:
                    savepath = _render_pattern(dir_path_override, template=tpl_name, idx=idx, date_str=date_str, src=base_name)
                shareurls = drama_cfg.get("shareurls")
                if not isinstance(shareurls, list):
                    shareurls = None
                task_row = create_drama_task(
                    db,
                    task_type=str(drama_cfg.get("task_type") or "drama"),
                    taskname=t_name,
                    shareurl=str(drama_cfg.get("shareurl") or ""),
                    shareurls=shareurls,
                    savepath=savepath or "/转存目录",
                    pattern=str(drama_cfg.get("pattern") or ""),
                    replace=str(drama_cfg.get("replace") or ""),
                    enddate=drama_cfg.get("enddate"),
                    ignore_extension=bool(drama_cfg.get("ignore_extension", False)),
                    startfid=None,
                    account_name=str(drama_cfg.get("account_name") or "") or None,
                    update_subdir=drama_cfg.get("update_subdir"),
                    tmdb_id=drama_cfg.get("tmdb_id"),
                    tmdb_media_type=drama_cfg.get("tmdb_media_type"),
                    enabled=bool(enable),
                    addition=drama_cfg.get("addition") if isinstance(drama_cfg.get("addition"), dict) else {},
                    extra=drama_cfg.get("extra") if isinstance(drama_cfg.get("extra"), dict) else {},
                    force=True,
                )
                db.commit()
                created_drama_id = int(task_row.id)
                entry["task_id"] = created_drama_id
                entry["task_name"] = task_row.taskname
            except Exception as exc:
                db.rollback()
                skipped.append({"index": idx, "kind": "drama_task", "name": base_name, "reason": str(exc)})

        # 2) 监控源（独立 commit）
        if source_cfg is not None:
            try:
                s_name = _ensure_unique_name(base_name, existing_source_names)
                source_type = str(source_cfg.get("source_type") or "account").strip() or "account"
                raw_dir = str(dir_path_override if dir_path_override else (source_cfg.get("dir_path") or "/转存目录")).strip()
                dir_path = _render_pattern(raw_dir, template=tpl_name, idx=idx, date_str=date_str, src=base_name) if "{" in raw_dir else raw_dir
                account_name = "" if source_type == "local" else str(source_cfg.get("account_name") or "").strip()
                src_row = MonitorSource(
                    name=s_name,
                    source_type=source_type,
                    account_name=account_name,
                    dir_path=dir_path or "/转存目录",
                    recursive=bool(source_cfg.get("recursive", True)),
                    poll_seconds=max(0, int(source_cfg.get("poll_seconds") or 0)),
                    settle_scans=max(0, int(source_cfg.get("settle_scans") or 0)),
                    video_exts=str(source_cfg.get("video_exts") or "") or None,
                    exclude_keywords=str(source_cfg.get("exclude_keywords") or "") or None,
                    enabled=bool(enable),
                )
                db.add(src_row)
                db.commit()
                db.refresh(src_row)
                created_source_id = int(src_row.id)
                entry["source_id"] = created_source_id
                entry["source_name"] = src_row.name
            except Exception as exc:
                db.rollback()
                skipped.append({"index": idx, "kind": "monitor_source", "name": base_name, "reason": str(exc)})

        # 3) 整理任务（独立 commit）
        if org_cfg is not None:
            try:
                bind_source_id = created_source_id or (
                    int(org_cfg["source_id"]) if org_cfg.get("source_id") and str(org_cfg["source_id"]).isdigit() else None
                )
                if bind_source_id is None:
                    raise ValueError("缺少可绑定的监控源 source_id")
                src_obj = db.get(MonitorSource, bind_source_id)
                if src_obj is None:
                    raise ValueError(f"绑定的监控源 #{bind_source_id} 不存在")
                raw_org_name = str(org_cfg.get("name") or "").strip()
                if any(tok in raw_org_name for tok in ("{src}", "{template}", "{idx}", "{date}")):
                    rendered_org = _render_pattern(raw_org_name, template=tpl_name, idx=idx, date_str=date_str, src=base_name)
                else:
                    rendered_org = base_name
                o_name = _ensure_unique_name(rendered_org, existing_org_names)
                raw_target = str(target_root_override if target_root_override else (org_cfg.get("target_root") or "/媒体库")).strip()
                target_root = _render_pattern(raw_target, template=tpl_name, idx=idx, date_str=date_str, src=base_name) if "{" in raw_target else raw_target

                conflict_policy = str(org_cfg.get("conflict_policy") or "skip").strip() or "skip"
                rc_in = org_cfg.get("redundant_config")
                redundant_json: str | None = None
                if isinstance(rc_in, dict) and rc_in:
                    red_root = str(rc_in.get("root") or monitor_applier.default_redundant_root(target_root)).strip()
                    validated_root = monitor_applier.validate_redundant_root(
                        red_root,
                        source_root=str(src_obj.dir_path or ""),
                        target_root=target_root,
                        local=monitor_scanner.is_local_source(src_obj),
                    )
                    merged_rc = dict(rc_in)
                    merged_rc["root"] = validated_root
                    redundant_json = json.dumps(merged_rc, ensure_ascii=False)
                elif conflict_policy == "redundant":
                    validated_root = monitor_applier.validate_redundant_root(
                        monitor_applier.default_redundant_root(target_root),
                        source_root=str(src_obj.dir_path or ""),
                        target_root=target_root,
                        local=monitor_scanner.is_local_source(src_obj),
                    )
                    redundant_json = json.dumps({"root": validated_root}, ensure_ascii=False)

                post_actions_in = org_cfg.get("post_actions")
                post_actions_json = (
                    json.dumps([str(x).strip() for x in post_actions_in if str(x).strip()], ensure_ascii=False)
                    if isinstance(post_actions_in, list) and post_actions_in
                    else None
                )
                words_in = org_cfg.get("words_replace")
                words_json = (
                    json.dumps(words_in, ensure_ascii=False)
                    if isinstance(words_in, (list, dict))
                    else (str(words_in) if isinstance(words_in, str) and words_in.strip() else None)
                )

                org_row = MonitorOrganizeTask(
                    name=o_name,
                    source_id=bind_source_id,
                    target_root=target_root or "/媒体库",
                    mode=str(org_cfg.get("mode") or "dry_run"),
                    conflict_policy=conflict_policy,
                    action_type=str(org_cfg.get("action_type") or "move"),
                    media_type=str(org_cfg.get("media_type") or "auto"),
                    dir_layout=str(org_cfg.get("dir_layout") or "auto"),
                    no_new_dirs=bool(org_cfg.get("no_new_dirs", False)),
                    use_tmdb=bool(org_cfg.get("use_tmdb", True)),
                    max_works_per_run=max(0, int(org_cfg.get("max_works_per_run") or 0)),
                    movie_dir_template=org_cfg.get("movie_dir_template"),
                    tv_dir_template=org_cfg.get("tv_dir_template"),
                    season_folder_template=org_cfg.get("season_folder_template"),
                    tv_rename_template=org_cfg.get("tv_rename_template"),
                    movie_rename_template=org_cfg.get("movie_rename_template"),
                    ai_enabled=bool(org_cfg.get("ai_enabled", True)),
                    period_tag=bool(org_cfg.get("period_tag", True)),
                    clean_empty_dirs=bool(org_cfg.get("clean_empty_dirs", False)),
                    dedupe_policy=str(org_cfg.get("dedupe_policy") or "off"),
                    move_sidecars=bool(org_cfg.get("move_sidecars", False)),
                    sidecar_exts=org_cfg.get("sidecar_exts"),
                    words_replace=words_json,
                    post_actions_json=post_actions_json,
                    redundant_config=redundant_json,
                    enabled=bool(enable),
                )
                db.add(org_row)
                db.commit()
                db.refresh(org_row)
                created_org_id = int(org_row.id)
                entry["organize_task_id"] = created_org_id
                entry["organize_task_name"] = org_row.name
            except Exception as exc:
                db.rollback()
                skipped.append({"index": idx, "kind": "organize_task", "name": base_name, "reason": str(exc)})

        # 4) 工作流（独立 commit；cron 自动错峰去整点且互不重叠）
        if wf_cfg is not None:
            try:
                raw_wf_name = str(wf_cfg.get("name") or "").strip()
                if any(tok in raw_wf_name for tok in ("{src}", "{template}", "{idx}", "{date}")):
                    rendered_wf = _render_pattern(raw_wf_name, template=tpl_name, idx=idx, date_str=date_str, src=base_name)
                else:
                    rendered_wf = base_name
                w_name = _ensure_unique_name(rendered_wf, existing_wf_names)
                trigger_type = str(wf_cfg.get("trigger_type") or "manual").strip() or "manual"
                if trigger_type not in ("cron", "drama_hook", "webhook", "manual"):
                    trigger_type = "manual"
                tz_name = str(wf_cfg.get("timezone") or "Asia/Shanghai").strip() or "Asia/Shanghai"
                crontab_val: str | None = None
                if trigger_type == "cron" or wf_cfg.get("crontab"):
                    crontab_val = _allocate_safe_crontab(wf_cfg.get("crontab"), used_crons, idx, tz_name)
                steps = _normalize_workflow_steps(
                    wf_cfg.get("steps"),
                    organize_task_id=created_org_id,
                    drama_task_id=created_drama_id,
                )
                on_failure = str(wf_cfg.get("on_failure") or "stop").strip()
                if on_failure not in ("stop", "continue"):
                    on_failure = "stop"
                wf_row = Workflow(
                    uid=uuid.uuid4().hex,
                    name=w_name,
                    description=str(wf_cfg.get("description") or "").strip() or f"由模板「{tpl_name}」实例化",
                    enabled=bool(enable),
                    trigger_type=trigger_type,
                    crontab=crontab_val,
                    timezone=tz_name,
                    hook_task_uids_json=None,
                    hook_require_new_files=bool(wf_cfg.get("hook_require_new_files", True)),
                    on_failure=on_failure,
                    steps_json=json.dumps(steps, ensure_ascii=False),
                    webhook_token=secrets.token_urlsafe(24) if trigger_type == "webhook" else None,
                )
                db.add(wf_row)
                db.commit()
                db.refresh(wf_row)
                created_wf_id = int(wf_row.id)
                entry["workflow_id"] = created_wf_id
                entry["workflow_name"] = wf_row.name
                entry["crontab"] = wf_row.crontab
                if bool(enable) and trigger_type == "cron":
                    any_cron_enabled = True
            except Exception as exc:
                db.rollback()
                skipped.append({"index": idx, "kind": "workflow", "name": base_name, "reason": str(exc)})

        if any(k in entry for k in ("task_id", "source_id", "organize_task_id", "workflow_id")):
            created.append(entry)

    if any_cron_enabled:
        _reload_workflow_crons_safe()

    status = "success" if (created and not skipped) else ("partial" if created else "failed")
    operation_logs.write_operation_log(
        db,
        module="template",
        action="instantiate",
        status=status,
        trigger="manual",
        target_type="item_template",
        target_id=str(tpl_id),
        target_name=tpl_name,
        summary=f"模板「{tpl_name}」批量实例化 {cnt} 份：成功 {len(created)} 组 / 跳过 {len(skipped)} 项",
        detail={
            "template_id": tpl_id,
            "count": cnt,
            "enable": bool(enable),
            "ids": created,
            "skipped": skipped,
        },
    )
    db.commit()

    return {
        "ok": bool(created) or not skipped,
        "template_id": tpl_id,
        "template_name": tpl_name,
        "count": cnt,
        "created": created,
        "skipped": skipped,
        "warnings": warnings,
    }
