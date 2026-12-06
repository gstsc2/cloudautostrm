"""External Edge Protocol v1 开放边缘网关协议路由（挂载于 `/api/dl2/edge`）。"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from fastapi import APIRouter, Body, Depends, Request
from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.core.deps import CurrentUser, get_current_user, require_permissions
from app.core.errors import ApiError, bad_request
from app.core.net_safety import get_client_ip
from app.core.permissions import TASK_READ, TASK_WRITE
from app.db.session import engine as db_engine, get_db
from app.schemas.edge_gateway import (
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
    EdgeRotateSecretOut,
)
from app.services import audit
from app.services.dl2_redirect_parts.primitives import Dl2Error
from app.services.edge_gateway import (
    create_edge_node,
    create_edge_pairing,
    delete_edge_node,
    derive_or_validate_origin_url,
    get_edge_node_by_id,
    list_edge_nodes,
    register_edge_node_with_pair_code,
    resolve_edge_request_sync,
    rotate_edge_node_secret,
    serialize_edge_node,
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


def _parse_edge_resolve_body(raw_body: bytes) -> EdgeResolveIn:
    try:
        raw_obj = json.loads(raw_body.decode("utf-8"))
        return EdgeResolveIn.model_validate(raw_obj)
    except (UnicodeDecodeError, ValueError, ValidationError) as exc:
        raise bad_request("VALIDATION_ERROR", f"边缘解析请求体格式无效：{exc}") from exc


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
def post_dl2_edge_register(
    payload: EdgeRegisterIn,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    return register_edge_node_with_pair_code(
        db,
        pair_code=payload.pair_code,
        node_name=payload.node_name,
        invalidate_webhook_url=payload.invalidate_webhook_url,
        allowed_cidrs=payload.allowed_cidrs,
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
    "/nodes/{node_id}/rotate-secret",
    response_model=EdgeRotateSecretOut,
    dependencies=[Depends(require_permissions(TASK_WRITE))],
)
def post_dl2_edge_rotate_secret(
    node_id: str,
    request: Request,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    node, out = rotate_edge_node_secret(db, node_id)
    audit.audit_log(
        db,
        actor=current.user,
        action="dl2.edge.rotate_secret",
        summary=f"轮换边缘网关节点密钥：{node.name}",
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


@router.post("/resolve", include_in_schema=True)
async def post_dl2_edge_resolve(
    request: Request,
    db: Session | None = Depends(_noop_db),
) -> dict[str, Any]:
    raw_body = await request.body()
    headers = request.headers
    node_id = str(headers.get("x-edge-node") or "").strip()
    ts_str = str(headers.get("x-edge-ts") or "").strip()
    nonce = str(headers.get("x-edge-nonce") or "").strip()
    sig = str(headers.get("x-edge-sig") or "").strip()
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
