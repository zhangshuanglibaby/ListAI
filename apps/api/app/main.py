"""ListAI API 应用。

公开接口：
- GET    /api/v1/health：最小存活检查（任务 01 行为不变，响应体固定）；
- POST   /api/v1/session：admin 登录；成功时通过 HttpOnly + SameSite Cookie 下发
  会话令牌，响应体不含密码、散列或会话摘要；
- GET    /api/v1/session：受保护的会话信息；未登录、会话无效、已过期或已撤销
  时返回 401，有效时返回非空 csrf_token；
- DELETE /api/v1/session：退出登录；写操作必须同时通过来源（Origin）与 CSRF 校验。

任务 03 的受保护接口（均要求同源 admin 会话；写请求额外校验来源与 CSRF）：
- GET    /api/v1/settings：固定的模拟美国站、模型模式与项目基础规则来源；
- GET    /api/v1/workbench：当前范围快照（八个模块、待办、样例清单）；
- GET    /api/v1/scopes：可切换的范围列表；
- POST   /api/v1/demos：创建带独立范围标识的演示实例；
- POST   /api/v1/demos/{demo_id}/reset：预览影响范围或由 admin 确认后重置。

其余 /api/v1/* 路径不注册，返回 404。
"""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict

from . import workspace
from .db import check_database
from .login_throttle import login_throttle
from .security import (
    burn_password_check,
    constant_time_equals,
    csrf_token_for,
    csrf_tokens_match,
    digest_token,
    generate_token,
    verify_password,
)
from .sessions import SessionStoreError, create_session, load_session, revoke_session
from .settings import (
    csrf_key,
    load_admin_credentials,
    login_failure_window_seconds,
    normalize_origin,
    origin_allowed,
    session_ttl_seconds,
)
from .workspace import NORMAL_SCOPE_ID

LOGGER = logging.getLogger("listai.session")

HEALTHY_BODY = b'{"status":"ok","database":"available"}'
UNAVAILABLE_BODY = b'{"status":"unavailable","database":"unavailable"}'

SESSION_COOKIE_NAME = "listai_session"
CSRF_HEADER_NAME = "X-CSRF-Token"
IDEMPOTENCY_HEADER_NAME = "Idempotency-Key"
COOKIE_PATH = "/"
COOKIE_SAMESITE = "Lax"

MAX_DEMO_NAME_LENGTH = 120

CREATE_NAMESPACE = "demos:create"

INVALID_REQUEST_ERROR = {"code": "invalid_request", "message": "请求格式不正确"}
INVALID_CREDENTIALS_ERROR = {"code": "invalid_credentials", "message": "用户名或密码错误"}
TOO_MANY_REQUESTS_ERROR = {
    "code": "too_many_requests",
    "message": "登录失败次数过多，请稍后再试",
}
UNAUTHENTICATED_ERROR = {
    "code": "unauthenticated",
    "message": "会话无效或已过期，请重新登录",
}
FORBIDDEN_ERROR = {"code": "forbidden", "message": "请求来源或校验令牌无效"}
SERVICE_UNAVAILABLE_ERROR = {"code": "service_unavailable", "message": "服务暂不可用"}
INTERNAL_ERROR = {"code": "internal_error", "message": "服务内部错误"}
MISSING_IDEMPOTENCY_KEY_ERROR = {
    "code": "missing_idempotency_key",
    "message": "写请求必须携带 Idempotency-Key 请求头",
}
CONFLICT_ERROR = {
    "code": "idempotency_conflict",
    "message": "相同 Idempotency-Key 的请求体与首次请求不一致",
}
SCOPE_NOT_FOUND_ERROR = {"code": "scope_not_found", "message": "指定的范围不存在"}
DEMO_NOT_FOUND_ERROR = {"code": "demo_not_found", "message": "指定的演示实例不存在"}
SCOPE_FORBIDDEN_ERROR = {
    "code": "scope_forbidden",
    "message": "只允许重置该演示实例自己的范围",
}

# 设置页只展示固定的模拟站点、模型模式与规则来源；不收集任何店铺凭据。
SETTINGS_PAYLOAD: dict[str, Any] = {
    "store": {"mode": "simulated", "market": "US", "language": "en", "currency": "USD"},
    "model": {"mode": "replay"},
    "rules_source": "项目基础规则（CLAUDE.md 与 .scratch/listai-mvp 任务说明）",
}

app = FastAPI(
    title="ListAI API",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


class LoginRequest(BaseModel):
    """登录请求体；多余字段忽略，字段值不会被回显或写入日志。"""

    model_config = ConfigDict(extra="ignore")

    username: str
    password: str


class DemoCreateRequest(BaseModel):
    """创建演示实例的请求体；多余字段忽略。"""

    model_config = ConfigDict(extra="ignore")

    name: str


class DemoResetRequest(BaseModel):
    """重置请求体；confirm 缺省视为 false，只返回影响范围。"""

    model_config = ConfigDict(extra="ignore")

    confirm: bool = False
    scope_id: str | None = None


def _json(payload: dict, status_code: int, headers: dict | None = None) -> JSONResponse:
    merged = {"Cache-Control": "no-store"}
    if headers:
        merged.update(headers)
    return JSONResponse(payload, status_code=status_code, headers=merged)


def _client_source(request: Request) -> str:
    client = request.client
    host = getattr(client, "host", None) if client is not None else None
    return host or "unknown"


def _secure_cookie(request: Request) -> bool:
    return request.url.scheme == "https"


def _authenticate(request: Request) -> tuple[str, Response | None]:
    """校验同源 admin 会话；通过时返回会话摘要，否则返回错误响应。"""
    token = request.cookies.get(SESSION_COOKIE_NAME)
    if not token:
        return "", _json(UNAUTHENTICATED_ERROR, 401)

    token_digest = digest_token(token)
    try:
        record = load_session(token_digest)
    except SessionStoreError:
        LOGGER.error("session lookup failed: session storage unavailable")
        return "", _json(SERVICE_UNAVAILABLE_ERROR, 503)

    if record is None:
        return "", _json(UNAUTHENTICATED_ERROR, 401)
    return token_digest, None


def _write_origin_allowed(origin: str | None, fallback_origin: str) -> bool:
    """写请求来源校验：命中允许列表或与请求自身来源一致时通过。"""
    if origin_allowed(origin, fallback_origin):
        return True
    normalized = normalize_origin(origin)
    return bool(normalized) and normalized == normalize_origin(fallback_origin)


def _authorize_write(request: Request, token_digest: str) -> Response | None:
    """写请求必须同时通过来源与 CSRF 校验。"""
    fallback_origin = f"{request.url.scheme}://{request.headers.get('host', '')}"
    if not _write_origin_allowed(request.headers.get("origin"), fallback_origin):
        LOGGER.warning("write rejected: origin not allowed")
        return _json(FORBIDDEN_ERROR, 403)

    provided_csrf = request.headers.get(CSRF_HEADER_NAME)
    if not provided_csrf:
        LOGGER.warning("write rejected: missing CSRF token")
        return _json(FORBIDDEN_ERROR, 403)

    expected_csrf = csrf_token_for(token_digest, csrf_key())
    if not csrf_tokens_match(provided_csrf, expected_csrf):
        LOGGER.warning("write rejected: invalid CSRF token")
        return _json(FORBIDDEN_ERROR, 403)
    return None


def _fingerprint(namespace: str, payload: dict[str, Any]) -> str:
    """请求指纹：同一命名空间下相同请求体得到相同指纹。"""
    canonical = json.dumps(
        {"namespace": namespace, "payload": payload},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _replay_idempotent(
    namespace: str, idem_key: str, fingerprint: str
) -> Response | None:
    """已存在同键记录时返回原摘要或 409；不存在返回 None。"""
    try:
        stored = workspace.load_idempotency(namespace, idem_key)
    except workspace.WorkspaceStoreError:
        LOGGER.error("idempotency lookup failed: workspace storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    if stored is None:
        return None
    if stored.fingerprint != fingerprint:
        return _json(CONFLICT_ERROR, 409)
    return _json(stored.body, stored.status_code)


def _finish_idempotent(
    namespace: str,
    idem_key: str,
    fingerprint: str,
    status_code: int,
    body: dict[str, Any],
) -> Response:
    """保存首次响应摘要并返回；并发同键写入时以先写入的记录为准。"""
    try:
        stored = workspace.save_idempotency(
            namespace, idem_key, fingerprint, status_code, body
        )
    except workspace.WorkspaceStoreError:
        LOGGER.error("idempotency write failed: workspace storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    if stored.fingerprint != fingerprint:
        return _json(CONFLICT_ERROR, 409)
    return _json(stored.body, stored.status_code)


@app.exception_handler(RequestValidationError)
async def _validation_error_handler(
    request: Request, exc: RequestValidationError
) -> Response:
    """请求体不合法时只返回固定错误，不回显任何输入值。"""
    return _json(INVALID_REQUEST_ERROR, 400)


@app.exception_handler(Exception)
async def _unexpected_error_handler(request: Request, exc: Exception) -> Response:
    """兜底错误响应：只记录异常类型，不记录请求内容或异常详情。"""
    LOGGER.error(
        "unhandled error on %s %s: %s",
        request.method,
        request.url.path,
        type(exc).__name__,
    )
    return _json(INTERNAL_ERROR, 500)


@app.get("/api/v1/health")
def health() -> Response:
    database_ok = check_database()
    body = HEALTHY_BODY if database_ok else UNAVAILABLE_BODY
    status_code = 200 if database_ok else 503
    return Response(
        content=body,
        status_code=status_code,
        media_type="application/json",
        headers={"Cache-Control": "no-store"},
    )


@app.post("/api/v1/session")
def login(payload: LoginRequest, request: Request) -> Response:
    source = _client_source(request)
    window = login_failure_window_seconds()
    if login_throttle.is_blocked(source, window):
        LOGGER.warning("login rejected: too many consecutive failures (source=%s)", source)
        return _json(TOO_MANY_REQUESTS_ERROR, 429, {"Retry-After": str(window)})

    credentials = load_admin_credentials()
    if credentials is None:
        burn_password_check(payload.password)
        login_throttle.record_failure(source, window)
        LOGGER.error("login rejected: admin credentials are not injected")
        return _json(INVALID_CREDENTIALS_ERROR, 401)

    username_ok = constant_time_equals(payload.username, credentials.username)
    password_ok = verify_password(
        payload.password, credentials.salt, credentials.password_hash
    )
    if not (username_ok and password_ok):
        login_throttle.record_failure(source, window)
        LOGGER.info("login failed (source=%s)", source)
        return _json(INVALID_CREDENTIALS_ERROR, 401)

    login_throttle.reset(source)
    token = generate_token()
    token_digest = digest_token(token)
    ttl = session_ttl_seconds()
    try:
        record = create_session(token_digest, credentials.username, ttl)
    except SessionStoreError:
        LOGGER.error("login failed: session storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    response = _json(
        {
            "username": record.username,
            "csrf_token": csrf_token_for(token_digest, csrf_key()),
            "expires_at": record.expires_at.isoformat(),
        },
        200,
    )
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        max_age=ttl,
        path=COOKIE_PATH,
        httponly=True,
        samesite=COOKIE_SAMESITE,
        secure=_secure_cookie(request),
    )
    LOGGER.info("login succeeded (source=%s)", source)
    return response


@app.get("/api/v1/session")
def read_session(request: Request) -> Response:
    token = request.cookies.get(SESSION_COOKIE_NAME)
    if not token:
        return _json(UNAUTHENTICATED_ERROR, 401)

    token_digest = digest_token(token)
    try:
        record = load_session(token_digest)
    except SessionStoreError:
        LOGGER.error("session lookup failed: session storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    if record is None:
        return _json(UNAUTHENTICATED_ERROR, 401)

    return _json(
        {
            "username": record.username,
            "csrf_token": csrf_token_for(token_digest, csrf_key()),
            "expires_at": record.expires_at.isoformat(),
        },
        200,
    )


@app.delete("/api/v1/session")
def delete_session(request: Request) -> Response:
    fallback_origin = f"{request.url.scheme}://{request.headers.get('host', '')}"
    if not origin_allowed(request.headers.get("origin"), fallback_origin):
        LOGGER.warning("logout rejected: origin not allowed")
        return _json(FORBIDDEN_ERROR, 403)

    provided_csrf = request.headers.get(CSRF_HEADER_NAME)
    if not provided_csrf:
        LOGGER.warning("logout rejected: missing CSRF token")
        return _json(FORBIDDEN_ERROR, 403)

    token = request.cookies.get(SESSION_COOKIE_NAME)
    if not token:
        return _json(UNAUTHENTICATED_ERROR, 401)

    token_digest = digest_token(token)
    try:
        record = load_session(token_digest)
        if record is None:
            return _json(UNAUTHENTICATED_ERROR, 401)
        expected_csrf = csrf_token_for(token_digest, csrf_key())
        if not csrf_tokens_match(provided_csrf, expected_csrf):
            LOGGER.warning("logout rejected: invalid CSRF token")
            return _json(FORBIDDEN_ERROR, 403)
        revoke_session(token_digest)
    except SessionStoreError:
        LOGGER.error("logout failed: session storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    response = Response(status_code=204, headers={"Cache-Control": "no-store"})
    response.delete_cookie(
        key=SESSION_COOKIE_NAME,
        path=COOKIE_PATH,
        httponly=True,
        samesite=COOKIE_SAMESITE,
        secure=_secure_cookie(request),
    )
    LOGGER.info("session revoked")
    return response


@app.get("/api/v1/settings")
def read_settings(request: Request) -> Response:
    """设置页只读快照：模拟美国站、模型模式与规则来源。"""
    _token_digest, error = _authenticate(request)
    if error is not None:
        return error
    return _json(SETTINGS_PAYLOAD, 200)


@app.get("/api/v1/workbench")
def read_workbench(request: Request, scope_id: str | None = None) -> Response:
    """当前范围的工作台快照；响应只反映该范围。"""
    _token_digest, error = _authenticate(request)
    if error is not None:
        return error

    try:
        scope = workspace.resolve_scope(scope_id)
        if scope is None:
            return _json(SCOPE_NOT_FOUND_ERROR, 404)
        samples = workspace.list_samples(scope.scope_id)
    except workspace.WorkspaceStoreError:
        LOGGER.error("workbench snapshot failed: workspace storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    # 任务 03 不产生任何待办；待办数必须等于条目数，不虚构数量。
    todo_items: list[dict[str, Any]] = []
    payload: dict[str, Any] = {
        "scope_id": scope.scope_id,
        "scope": {
            "scope_id": scope.scope_id,
            "kind": scope.kind,
            "name": scope.name,
            "demo_id": scope.demo_id,
        },
        "modules": workspace.modules_payload(),
        "todos": {"total": len(todo_items), "items": todo_items},
        "samples": samples,
    }
    if not todo_items:
        payload["empty_state"] = {"actions": ["import", "demo"]}
    return _json(payload, 200)


@app.get("/api/v1/scopes")
def read_scopes(request: Request) -> Response:
    """可切换的范围列表，仅用于导航，不进入工作台快照。"""
    _token_digest, error = _authenticate(request)
    if error is not None:
        return error

    try:
        scopes = workspace.list_scopes()
    except workspace.WorkspaceStoreError:
        LOGGER.error("scope listing failed: workspace storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    return _json(
        {
            "scopes": [
                {
                    "scope_id": item.scope_id,
                    "kind": item.kind,
                    "name": item.name,
                    "demo_id": item.demo_id,
                }
                for item in scopes
            ]
        },
        200,
    )


@app.post("/api/v1/demos")
def create_demo_endpoint(payload: DemoCreateRequest, request: Request) -> Response:
    """创建带独立范围标识的演示实例与本地样例清单。"""
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    idem_key = (request.headers.get(IDEMPOTENCY_HEADER_NAME) or "").strip()
    if not idem_key:
        return _json(MISSING_IDEMPOTENCY_KEY_ERROR, 400)

    fingerprint = _fingerprint(CREATE_NAMESPACE, payload.model_dump())
    replay = _replay_idempotent(CREATE_NAMESPACE, idem_key, fingerprint)
    if replay is not None:
        return replay

    name = payload.name.strip()
    if not name or len(name) > MAX_DEMO_NAME_LENGTH:
        return _json(INVALID_REQUEST_ERROR, 400)

    try:
        demo = workspace.create_demo(name)
    except workspace.WorkspaceStoreError:
        LOGGER.error("demo creation failed: workspace storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    files = list(demo.files)
    body = {
        "demo_id": demo.demo_id,
        "scope_id": demo.scope_id,
        "sample_manifest": {"files": files, "count": len(files)},
    }
    LOGGER.info("demo instance created (scope=%s)", demo.scope_id)
    return _finish_idempotent(CREATE_NAMESPACE, idem_key, fingerprint, 201, body)


@app.post("/api/v1/demos/{demo_id}/reset")
def reset_demo_endpoint(
    demo_id: str, payload: DemoResetRequest, request: Request
) -> Response:
    """预览影响范围，或在 admin 确认后只重置该实例自己的范围。"""
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    idem_key = (request.headers.get(IDEMPOTENCY_HEADER_NAME) or "").strip()
    if not idem_key:
        return _json(MISSING_IDEMPOTENCY_KEY_ERROR, 400)

    namespace = f"demos:reset:{demo_id}"
    fingerprint = _fingerprint(namespace, payload.model_dump())
    replay = _replay_idempotent(namespace, idem_key, fingerprint)
    if replay is not None:
        return replay

    # 对普通范围发起重置一律拒绝（403）：路径或请求体指向普通范围时都不查询、
    # 也不执行任何重置，普通范围不是演示实例。
    requested_scope_id = (payload.scope_id or "").strip()
    if demo_id.strip() == NORMAL_SCOPE_ID or requested_scope_id == NORMAL_SCOPE_ID:
        LOGGER.warning("reset rejected: normal scope cannot be reset")
        return _json(SCOPE_FORBIDDEN_ERROR, 403)

    try:
        demo = workspace.get_demo(demo_id)
    except workspace.WorkspaceStoreError:
        LOGGER.error("demo lookup failed: workspace storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    if demo is None:
        return _json(DEMO_NOT_FOUND_ERROR, 404)

    # 普通范围与跨实例范围一律拒绝，且不执行任何重置。
    if payload.scope_id is not None and payload.scope_id != demo.scope_id:
        LOGGER.warning("reset rejected: scope does not belong to the demo instance")
        return _json(SCOPE_FORBIDDEN_ERROR, 403)

    if not payload.confirm:
        try:
            impact = workspace.count_scope_data(demo.scope_id)
        except workspace.WorkspaceStoreError:
            LOGGER.error("reset preview failed: workspace storage unavailable")
            return _json(SERVICE_UNAVAILABLE_ERROR, 503)
        body = {"status": "preview", "scope_id": demo.scope_id, "impact": impact}
        return _finish_idempotent(namespace, idem_key, fingerprint, 200, body)

    if payload.scope_id is None:
        return _json(INVALID_REQUEST_ERROR, 400)

    try:
        impact = workspace.reset_scope(demo.scope_id)
    except workspace.WorkspaceStoreError:
        LOGGER.error("reset failed: workspace storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    body = {"status": "reset", "scope_id": demo.scope_id, "impact": impact}
    LOGGER.info("demo instance reset (scope=%s)", demo.scope_id)
    return _finish_idempotent(namespace, idem_key, fingerprint, 200, body)
