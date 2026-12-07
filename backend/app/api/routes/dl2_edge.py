"""External Edge Protocol v1 开放边缘网关协议路由（挂载于 `/api/dl2/edge`）。"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

from fastapi import APIRouter, Body, Depends, Request
from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.core.deps import (
    CurrentUser,
    get_current_user,
    get_current_user_scoped,
    require_permissions,
    require_permissions_scoped,
)
from app.core.errors import ApiError, bad_request, unauthorized
from app.core.net_safety import get_client_ip
from app.core.permissions import TASK_READ, TASK_WRITE
from app.db.session import engine as db_engine, get_db, session_scope
from app.schemas.edge_gateway import (
    EdgeBatchToggleIn,
    EdgeBatchToggleOut,
    EdgeHeartbeatIn,
    EdgeHeartbeatOut,
    EdgeInvalidateAllIn,
    EdgeInvalidateAllOut,
    EdgeNodeCreatedOut,
    EdgeNodeCreateIn,
    EdgeNodeDeleteOut,
    EdgeNodeListOut,
    EdgeNodeOut,
    EdgeNodeUpdateIn,
    EdgePairIn,
    EdgePairOut,
    EdgeRegisterIn,
    EdgeRegisterOut,
    EdgeResolveIn,
    EdgeRotateSecretIn,
    EdgeRotateSecretOut,
    EdgeWebhookTestOut,
)
from app.services import audit
from app.services.dl2_redirect_parts.primitives import Dl2Error
from app.services.edge_gateway import (
    batch_toggle_edge_nodes,
    create_edge_node,
    create_edge_pairing,
    delete_edge_node,
    derive_or_validate_origin_url,
    dispatch_edge_invalidation,
    get_edge_node_by_id,
    heartbeat_edge_request_sync,
    list_edge_nodes,
    register_edge_node_with_pair_code,
    resolve_edge_request_sync,
    rotate_edge_node_secret,
    serialize_edge_node,
    test_edge_node_webhook_sync,
    update_edge_node,
)

router = APIRouter()


def _noop_db() -> Session | None:
    """高频边缘解析路由不通过 Depends(get_db) 预占连接池，按需走短会话。"""
    return None


def _run_with_override_db(request: Request, explicit_db: Session | None, fn: Any) -> Any:
    if explicit_db is not None:
        return fn(explicit_db)
    overrides = getattr(getattr(request, "app", None), "dependency_overrides", None) or {}
    override_fn = overrides.get(get_db)
    if callable(override_fn):
        res = override_fn()
        if hasattr(res, "__next__"):
            try:
                test_db = next(res)
                return fn(test_db)
            finally:
                next(res, None)
        return fn(res)
    return fn(None)


_EDGE_RESOLVE_MAX_BODY_BYTES = 64 * 1024
_EDGE_HEARTBEAT_MAX_BODY_BYTES = 16 * 1024


async def _read_bounded_edge_body(
    request: Request,
    *,
    max_bytes: int,
) -> tuple[bytes, str, str, str, str]:
    """M-04: 先校验 HMAC 必填头与 Content-Length，再有界流式读取请求体，拒绝超大无鉴权载荷 OOM。"""
    headers = request.headers
    node_id = str(headers.get("x-edge-node") or "").strip()
    ts_str = str(headers.get("x-edge-ts") or "").strip()
    nonce = str(headers.get("x-edge-nonce") or "").strip()
    sig = str(headers.get("x-edge-sig") or "").strip()
    if not node_id or not ts_str or not nonce or not sig:
        from app.services.edge_gateway import _record_telemetry_auth_failure

        _record_telemetry_auth_failure()
        raise unauthorized("EDGE_AUTH_INVALID", "缺少必要的边缘网关认证请求头")

    cl_raw = str(headers.get("content-length") or "").strip()
    if cl_raw.isdigit() and int(cl_raw) > max_bytes:
        raise ApiError(
            code="EDGE_PAYLOAD_TOO_LARGE",
            message=f"边缘网关请求体超过 {max_bytes} 字节上限",
            http_status=413,
        )

    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        if not chunk:
            continue
        total += len(chunk)
        if total > max_bytes:
            raise ApiError(
                code="EDGE_PAYLOAD_TOO_LARGE",
                message=f"边缘网关请求体超过 {max_bytes} 字节上限",
                http_status=413,
            )
        chunks.append(chunk)
    return b"".join(chunks), node_id, ts_str, nonce, sig


def _parse_edge_resolve_body(raw_body: bytes) -> EdgeResolveIn:
    try:
        raw_obj = json.loads(raw_body.decode("utf-8"))
        return EdgeResolveIn.model_validate(raw_obj)
    except (UnicodeDecodeError, ValueError, ValidationError) as exc:
        raise bad_request("VALIDATION_ERROR", f"边缘解析请求体格式无效：{exc}") from exc


def _parse_edge_heartbeat_body(raw_body: bytes) -> EdgeHeartbeatIn:
    if not raw_body or not raw_body.strip():
        return EdgeHeartbeatIn()
    try:
        raw_obj = json.loads(raw_body.decode("utf-8"))
        return EdgeHeartbeatIn.model_validate(raw_obj)
    except (UnicodeDecodeError, ValueError, ValidationError) as exc:
        raise bad_request("VALIDATION_ERROR", f"边缘心跳请求体格式无效：{exc}") from exc


@router.post("/pair", response_model=EdgePairOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_dl2_edge_pair(
    request: Request,
    payload: EdgePairIn | None = Body(default=None),
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    body = payload or EdgePairIn()
    origin_url = derive_or_validate_origin_url(request, body.origin_url)
    res = create_edge_pairing(origin_url=origin_url, scope=body.scope)
    audit.audit_log(
        db,
        actor=current.user,
        action="dl2.edge.pair",
        summary=f"生成边缘网关配对码（scope={res['scope']}）",
        target_type="edge_gateway_node",
        target_id="pairing",
        target_name=origin_url,
        ip=get_client_ip(request),
    )
    db.commit()
    return res


@router.post("/register", response_model=EdgeRegisterOut)
async def post_dl2_edge_register(
    request: Request,
    payload: EdgeRegisterIn,
    db: Session | None = Depends(_noop_db),
) -> dict[str, Any]:
    """M-03: 去除 Depends(get_db) 预占连接池，在服务层先限流并只读校验配对码，再执行 DNS 与短会话落库。"""
    caller_ip = get_client_ip(request)
    overrides = getattr(getattr(request, "app", None), "dependency_overrides", None) or {}
    use_override_db = (db is not None) or (get_db in overrides)

    if use_override_db:
        def _run_override(sdb: Session | None) -> dict[str, Any]:
            return register_edge_node_with_pair_code(
                sdb,
                pair_code=payload.pair_code,
                node_name=payload.node_name,
                invalidate_webhook_url=payload.invalidate_webhook_url,
                allowed_cidrs=payload.allowed_cidrs,
                admin_url=payload.admin_url,
                group_name=payload.group_name,
                caller_ip=caller_ip,
                db_engine=db_engine,
            )

        return _run_with_override_db(request, db, _run_override)

    return await asyncio.to_thread(
        register_edge_node_with_pair_code,
        None,
        pair_code=payload.pair_code,
        node_name=payload.node_name,
        invalidate_webhook_url=payload.invalidate_webhook_url,
        allowed_cidrs=payload.allowed_cidrs,
        admin_url=payload.admin_url,
        group_name=payload.group_name,
        caller_ip=caller_ip,
        db_engine=db_engine,
    )


@router.get("/nodes", response_model=EdgeNodeListOut, dependencies=[Depends(require_permissions(TASK_READ))])
def get_dl2_edge_nodes(db: Session = Depends(get_db)) -> dict[str, Any]:
    return list_edge_nodes(db)


@router.get("/nodes/{node_id}", response_model=EdgeNodeOut, dependencies=[Depends(require_permissions(TASK_READ))])
def get_dl2_edge_node(node_id: str, db: Session = Depends(get_db)) -> dict[str, Any]:
    return serialize_edge_node(get_edge_node_by_id(db, node_id))


@router.post("/nodes", response_model=EdgeNodeCreatedOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_dl2_edge_node(
    request: Request,
    payload: EdgeNodeCreateIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    node, out = create_edge_node(
        db,
        name=payload.name,
        scope=payload.scope,
        invalidate_webhook_url=payload.invalidate_webhook_url,
        allowed_cidrs=payload.allowed_cidrs,
        group_name=payload.group_name,
        admin_url=payload.admin_url,
        allowed_drives=payload.allowed_drives,
        max_resolve_qps=payload.max_resolve_qps,
        enabled=payload.enabled,
    )
    audit.audit_log(
        db,
        actor=current.user,
        action="dl2.edge.create",
        summary=f"创建边缘网关节点：{node.name}（scope={node.scope}）",
        target_type="edge_gateway_node",
        target_id=node.node_id,
        target_name=node.name,
        ip=get_client_ip(request),
    )
    db.commit()
    return out


@router.patch("/nodes/{node_id}", response_model=EdgeNodeOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def patch_dl2_edge_node(
    node_id: str,
    request: Request,
    payload: EdgeNodeUpdateIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    updates = payload.model_dump(exclude_unset=True)
    node, out = update_edge_node(db, node_id, updates=updates)
    audit.audit_log(
        db,
        actor=current.user,
        action="dl2.edge.update",
        summary=f"更新边缘网关节点：{node.name}",
        target_type="edge_gateway_node",
        target_id=node.node_id,
        target_name=node.name,
        ip=get_client_ip(request),
    )
    db.commit()
    return out


@router.post(
    "/nodes/batch-toggle",
    response_model=EdgeBatchToggleOut,
    dependencies=[Depends(require_permissions(TASK_WRITE))],
)
def post_dl2_edge_batch_toggle(
    request: Request,
    payload: EdgeBatchToggleIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """edge-v1.1: 批量启用或停用选中的边缘网关节点。"""
    updated = batch_toggle_edge_nodes(db, node_ids=payload.node_ids, enabled=payload.enabled)
    audit.audit_log(
        db,
        actor=current.user,
        action="dl2.edge.batch_toggle",
        summary=f"批量{'启用' if payload.enabled else '停用'}边缘网关节点（请求 {len(payload.node_ids)}，变更 {updated}）",
        target_type="edge_gateway_node",
        target_id="batch",
        target_name=f"{len(payload.node_ids)} nodes",
        ip=get_client_ip(request),
    )
    db.commit()
    return {"ok": True, "updated": updated, "enabled": bool(payload.enabled)}


@router.post(
    "/nodes/{node_id}/rotate-secret",
    response_model=EdgeRotateSecretOut,
    dependencies=[Depends(require_permissions(TASK_WRITE))],
)
def post_dl2_edge_rotate_secret(
    node_id: str,
    request: Request,
    payload: EdgeRotateSecretIn | None = Body(default=None),
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    grace = int(payload.grace_seconds) if payload is not None else 0
    node, out = rotate_edge_node_secret(db, node_id, grace_seconds=grace)
    grace_label = f"（双密钥宽限 {out['grace_seconds']}s）" if out.get("grace_seconds") else "（立即吊销旧密钥）"
    audit.audit_log(
        db,
        actor=current.user,
        action="dl2.edge.rotate_secret",
        summary=f"轮换边缘网关节点密钥：{node.name}{grace_label}",
        target_type="edge_gateway_node",
        target_id=node.node_id,
        target_name=node.name,
        ip=get_client_ip(request),
    )
    db.commit()
    return out


@router.delete("/nodes/{node_id}", response_model=EdgeNodeDeleteOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def delete_dl2_edge_node(
    node_id: str,
    request: Request,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    name = delete_edge_node(db, node_id)
    audit.audit_log(
        db,
        actor=current.user,
        action="dl2.edge.delete",
        summary=f"吊销边缘网关节点：{name or node_id}",
        target_type="edge_gateway_node",
        target_id=node_id,
        target_name=name or node_id,
        ip=get_client_ip(request),
    )
    db.commit()
    return {"ok": True, "node_id": node_id}


@router.post(
    "/nodes/{node_id}/test-webhook",
    response_model=EdgeWebhookTestOut,
    dependencies=[Depends(require_permissions_scoped(TASK_WRITE))],
)
async def post_dl2_edge_test_webhook(
    node_id: str,
    request: Request,
    current: CurrentUser = Depends(get_current_user_scoped),
    db: Session | None = Depends(_noop_db),
) -> dict[str, Any]:
    """edge-v1.1 / M-05: 切 scoped 短会话依赖释放连接池，纯标量 actor 跨线程安全写审计。"""
    caller_ip = get_client_ip(request)
    actor_id = getattr(current.user, "id", None)
    actor_username = getattr(current.user, "username", None)
    scalar_actor = SimpleNamespace(id=actor_id, username=actor_username)
    overrides = getattr(getattr(request, "app", None), "dependency_overrides", None) or {}
    use_override_db = (db is not None) or (get_db in overrides)

    if use_override_db:
        def _run_override(sdb: Session | None) -> dict[str, Any]:
            res = test_edge_node_webhook_sync(node_id, db=sdb, db_engine=db_engine)
            if sdb is not None:
                audit.audit_log(
                    sdb,
                    actor=scalar_actor,
                    action="dl2.edge.test_webhook",
                    summary=f"探测边缘节点 Webhook：{node_id}（ok={res['ok']}, {res['latency_ms']}ms）",
                    target_type="edge_gateway_node",
                    target_id=node_id,
                    target_name=node_id,
                    ip=caller_ip,
                )
                sdb.commit()
            return res

        return _run_with_override_db(request, db, _run_override)

    def _work() -> dict[str, Any]:
        res = test_edge_node_webhook_sync(node_id, db=None, db_engine=db_engine)
        with session_scope(bind=db_engine, auto_commit=False) as sdb:
            audit.audit_log(
                sdb,
                actor=scalar_actor,
                action="dl2.edge.test_webhook",
                summary=f"探测边缘节点 Webhook：{node_id}（ok={res['ok']}, {res['latency_ms']}ms）",
                target_type="edge_gateway_node",
                target_id=node_id,
                target_name=node_id,
                ip=caller_ip,
            )
            sdb.commit()
        return res

    return await asyncio.to_thread(_work)


@router.post(
    "/invalidate-all",
    response_model=EdgeInvalidateAllOut,
    dependencies=[Depends(require_permissions_scoped(TASK_WRITE))],
)
async def post_dl2_edge_invalidate_all(
    request: Request,
    payload: EdgeInvalidateAllIn | None = Body(default=None),
    current: CurrentUser = Depends(get_current_user_scoped),
    db: Session | None = Depends(_noop_db),
) -> dict[str, Any]:
    """edge-v1.1 / M-05: 切 scoped 短会话依赖释放连接池，纯标量 actor 跨线程安全写审计。"""
    body = payload or EdgeInvalidateAllIn()
    caller_ip = get_client_ip(request)
    actor_id = getattr(current.user, "id", None)
    actor_username = getattr(current.user, "username", None)
    scalar_actor = SimpleNamespace(id=actor_id, username=actor_username)
    overrides = getattr(getattr(request, "app", None), "dependency_overrides", None) or {}
    use_override_db = (db is not None) or (get_db in overrides)

    if use_override_db:
        def _run_override(sdb: Session | None) -> dict[str, Any]:
            res = dispatch_edge_invalidation(
                event="policy_changed",
                drive_type=body.drive,
                account_id=0,
                paths=[],
                clear_all=bool(body.clear_all),
                group_name=body.group_name,
                node_ids=body.node_ids,
                db=sdb,
                db_engine=db_engine,
            )
            if sdb is not None:
                audit.audit_log(
                    sdb,
                    actor=scalar_actor,
                    action="dl2.edge.invalidate_all",
                    summary=f"手动推送边缘节点清缓存（成功 {res['sent']}，失败 {res['failed']}）",
                    target_type="edge_gateway_node",
                    target_id=body.group_name or "all",
                    target_name=body.group_name or "全部启用节点",
                    ip=caller_ip,
                )
                sdb.commit()
            return res

        return _run_with_override_db(request, db, _run_override)

    def _work() -> dict[str, Any]:
        res = dispatch_edge_invalidation(
            event="policy_changed",
            drive_type=body.drive,
            account_id=0,
            paths=[],
            clear_all=bool(body.clear_all),
            group_name=body.group_name,
            node_ids=body.node_ids,
            db=None,
            db_engine=db_engine,
        )
        with session_scope(bind=db_engine, auto_commit=False) as sdb:
            audit.audit_log(
                sdb,
                actor=scalar_actor,
                action="dl2.edge.invalidate_all",
                summary=f"手动推送边缘节点清缓存（成功 {res['sent']}，失败 {res['failed']}）",
                target_type="edge_gateway_node",
                target_id=body.group_name or "all",
                target_name=body.group_name or "全部启用节点",
                ip=caller_ip,
            )
            sdb.commit()
        return res

    return await asyncio.to_thread(_work)


@router.post("/heartbeat", response_model=EdgeHeartbeatOut, include_in_schema=True)
async def post_dl2_edge_heartbeat(
    request: Request,
    db: Session | None = Depends(_noop_db),
) -> dict[str, Any]:
    """edge-v1.1 / M-04: 先鉴权头与 16 KiB 体积限制再流式读体。"""
    raw_body, node_id, ts_str, nonce, sig = await _read_bounded_edge_body(
        request,
        max_bytes=_EDGE_HEARTBEAT_MAX_BODY_BYTES,
    )
    method = str(getattr(request, "method", "POST") or "POST").upper()
    url_path = str(request.url.path)
    caller_ip = get_client_ip(request)

    overrides = getattr(getattr(request, "app", None), "dependency_overrides", None) or {}
    use_override_db = (db is not None) or (get_db in overrides)

    if use_override_db:
        def _run_override(sdb: Session | None) -> dict[str, Any]:
            return heartbeat_edge_request_sync(
                method=method,
                url_path=url_path,
                node_id=node_id,
                ts_str=ts_str,
                nonce=nonce,
                sig=sig,
                caller_ip=caller_ip,
                raw_body=raw_body,
                parse_payload_fn=_parse_edge_heartbeat_body,
                db=sdb,
                db_engine=db_engine,
            )

        return _run_with_override_db(request, db, _run_override)

    return await asyncio.to_thread(
        heartbeat_edge_request_sync,
        method=method,
        url_path=url_path,
        node_id=node_id,
        ts_str=ts_str,
        nonce=nonce,
        sig=sig,
        caller_ip=caller_ip,
        raw_body=raw_body,
        parse_payload_fn=_parse_edge_heartbeat_body,
        db=None,
        db_engine=db_engine,
    )


@router.post("/resolve", include_in_schema=True)
async def post_dl2_edge_resolve(
    request: Request,
    db: Session | None = Depends(_noop_db),
) -> dict[str, Any]:
    raw_body, node_id, ts_str, nonce, sig = await _read_bounded_edge_body(
        request,
        max_bytes=_EDGE_RESOLVE_MAX_BODY_BYTES,
    )
    method = str(getattr(request, "method", "POST") or "POST").upper()
    url_path = str(request.url.path)
    caller_ip = get_client_ip(request)

    overrides = getattr(getattr(request, "app", None), "dependency_overrides", None) or {}
    use_override_db = (db is not None) or (get_db in overrides)

    try:
        if use_override_db:
            def _run_override(sdb: Session | None) -> dict[str, Any]:
                return resolve_edge_request_sync(
                    method=method,
                    url_path=url_path,
                    node_id=node_id,
                    ts_str=ts_str,
                    nonce=nonce,
                    sig=sig,
                    caller_ip=caller_ip,
                    raw_body=raw_body,
                    parse_payload_fn=_parse_edge_resolve_body,
                    db=sdb,
                    db_engine=db_engine,
                )

            return _run_with_override_db(request, db, _run_override)

        return await asyncio.to_thread(
            resolve_edge_request_sync,
            method=method,
            url_path=url_path,
            node_id=node_id,
            ts_str=ts_str,
            nonce=nonce,
            sig=sig,
            caller_ip=caller_ip,
            raw_body=raw_body,
            parse_payload_fn=_parse_edge_resolve_body,
            db=None,
            db_engine=db_engine,
        )
    except Dl2Error as exc:
        raise ApiError(
            code=exc.code,
            message=exc.message,
            http_status=exc.http_status,
            detail=exc.detail,
        ) from exc
