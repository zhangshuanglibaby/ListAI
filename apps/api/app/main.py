"""ListAI API 应用。

公开接口：
- GET    /api/v1/health：最小存活检查（任务 01 行为不变，响应体固定）；
- POST   /api/v1/session：admin 登录；成功时通过 HttpOnly + SameSite Cookie 下发
  会话令牌，响应体不含密码、散列或会话摘要；
- GET    /api/v1/session：受保护的会话信息；未登录、会话无效、已过期或已撤销
  时返回 401，有效时返回非空 csrf_token；
- DELETE /api/v1/session：退出登录；写操作必须同时通过来源（Origin）与 CSRF 校验。

其余 /api/v1/* 路径不注册，返回 404。
"""

from __future__ import annotations

import logging

from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict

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
    origin_allowed,
    session_ttl_seconds,
)

LOGGER = logging.getLogger("listai.session")

HEALTHY_BODY = b'{"status":"ok","database":"available"}'
UNAVAILABLE_BODY = b'{"status":"unavailable","database":"unavailable"}'

SESSION_COOKIE_NAME = "listai_session"
CSRF_HEADER_NAME = "X-CSRF-Token"
COOKIE_PATH = "/"
COOKIE_SAMESITE = "Lax"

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
