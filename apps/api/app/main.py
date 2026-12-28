"""ListAI API 最小应用。

仅公开 /api/v1/health 一个探针，响应体为固定字节串：
- 数据库可用：200 {"status":"ok","database":"available"}
- 数据库不可用：503 {"status":"unavailable","database":"unavailable"}
其余 /api/v1/* 探针路径不注册，因此返回 404。
"""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.responses import Response

from .db import check_database

HEALTHY_BODY = b'{"status":"ok","database":"available"}'
UNAVAILABLE_BODY = b'{"status":"unavailable","database":"unavailable"}'

app = FastAPI(
    title="ListAI API",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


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
