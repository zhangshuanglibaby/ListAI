# ListAI 本地启动与运行状态检查（任务 01）

本仓库只实现任务 #1 的最小可运行骨架：维护者从空库启动 ListAI，并在浏览器确认本地应用是否可用。不包含登录、商品、模型、助手或 Shopify 功能；不需要店铺、外部模型或云服务凭据。

## 目录组成

| 路径 | 说明 |
| --- | --- |
| `apps/api/` | Python 3.15 + FastAPI + SQLAlchemy 2 + psycopg 3 + Alembic。公开探针仅 `GET /api/v1/health`；本地故障定位使用 `python -m app.diagnostics`。 |
| `apps/web/` | Vue 3 + TypeScript + Vite。容器内由 `server.mjs` 提供静态页面并把 `/api` 代理到 API 服务。 |
| `infra/postgres/init.sql` | 空数据卷首次初始化时创建 `vector` 扩展。 |
| `tests/` | 可复现的自动化测试与运行步骤，详见 `tests/README.md`。 |
| `compose.yaml` | PostgreSQL（pgvector）、API、Web 三个本地服务；宿主端口仅发布到 `127.0.0.1`，容器内监听 `0.0.0.0`。 |

基础镜像仅使用本机已有的 `pgvector/pgvector:pg16`、`python:3.15-slim`、`node:24-alpine`，不引用其他镜像或 `:latest`。

## 前置条件

- Docker 与 Docker Compose v2
- 本地开发/测试另需：pnpm（Node.js 24）、uv、Python 3.15

## 1. 安装依赖

```bash
# 前端依赖（Monorepo 仅 apps/web 一个 pnpm 包）
pnpm install

# Python 依赖（uv 读取根目录 pyproject.toml）
uv sync
```

容器镜像内的依赖在 `docker compose build` 阶段安装：API 镜像通过 `pip` 安装 `apps/api/requirements.txt`，Web 镜像通过 `npm install` 安装 `apps/web/package.json`。构建阶段需要网络访问 PyPI 与 npm registry；运行阶段镜像已包含全部依赖，不依赖任何联网下载。

## 2. 启动（推荐 Docker Compose）

```bash
# 首次构建并后台启动 db、api、web
docker compose up -d --build

# 在数据库容器内（或 API 容器内）对空库执行迁移；可重复执行
docker compose exec api sh -lc 'cd /app && alembic upgrade head'
```

说明：
- API 启动时不会连接数据库或执行迁移，因此数据库尚未就绪时也能启动且不会退出；
- Alembic 在 API 镜像中的位置固定为 `/app/alembic.ini`，`alembic` 在 `PATH` 上，支持空库升级及再次启动；
- 数据库数据保存在命名卷 `listai_pgdata`；API 私有数据保存在命名卷 `listai_private`（容器内 `/data/private`）。

## 3. 访问与确认状态

- 浏览器打开 <http://127.0.0.1:5173>：页面通过同源 `/api/v1/health`（由 Web 服务代理到 API）显示“可用”或“暂不可用”，点击“刷新重查”可重新检查。
- API 探针：
  ```bash
  curl -i http://127.0.0.1:8000/api/v1/health
  ```
  - 数据库可用：HTTP 200，固定响应体 `{"status":"ok","database":"available"}`
  - 数据库不可用：HTTP 503，固定响应体 `{"status":"unavailable","database":"unavailable"}`
  - 其他探针路径 `/api/v1/healthz`、`/api/v1/status`、`/api/v1/ready`、`/api/v1/live` 未注册，返回 404。
- 公开探针响应体不含时间戳、随机值、版本、连接串、凭据或磁盘位置，因此重启与恢复前后的响应逐字节相同。

## 4. 初始化检查与故障定位

```bash
docker compose exec api python -m app.diagnostics
```

输出为 JSON，`checks` 下分别包含三项，便于定位故障来源：

- `postgres`：PostgreSQL 是否可连接（`SELECT 1`）；
- `pgvector`：`vector` 扩展是否已安装或当前 PostgreSQL 是否提供（PostgreSQL 不可用时标记为 `skipped`）；
- `private_volume`：`LISTAI_PRIVATE_DATA_DIR`（默认 `/data/private`）是否存在且可读写。

手动故障演练：
```bash
docker compose stop db          # 页面与探针应显示“暂不可用”/503（2 秒连接超时，不挂起）
docker compose start db         # 恢复后点击“刷新重查”，回到“可用”/200
```

## 5. 停止与清理

```bash
docker compose down             # 停止并删除容器，保留命名卷与已有数据
docker compose down -v          # 同时删除命名卷；下次启动即隔离空库
```

## 6. 本地开发（不把应用跑在容器里）

```bash
pnpm install
uv sync
docker compose up -d db
uv run alembic -c apps/api/alembic.ini upgrade head

# 终端 A：启动 API（监听 0.0.0.0:8000，默认连接 127.0.0.1:5432）
cd apps/api && uv run --project ../.. uvicorn app.main:app --host 0.0.0.0 --port 8000

# 终端 B：启动前端开发服务器（Vite 将 /api 代理到 127.0.0.1:8000）
pnpm --filter @listai/web dev
```

本地运行诊断（私有卷检查需要指向可写目录）：
```bash
mkdir -p ./var/private
cd apps/api && LISTAI_PRIVATE_DATA_DIR=../../var/private uv run --project ../.. python -m app.diagnostics
```

## 7. 自动化测试

```bash
# 无 Docker 的契约与诊断单元测试
uv run pytest tests/test_health_and_diagnostics.py -v

# 需要 Docker 的端到端测试（隔离 Compose 项目、空库迁移、断开/恢复、页面状态一致性）
uv run pytest tests/test_bootstrap_stack.py -v

# 全部测试
uv run pytest tests -v

# 前端类型检查
pnpm --filter @listai/web typecheck
```

端到端测试使用唯一 Compose 项目名 `listai-it-<随机>` 和独立命名卷，叠加 `tests/compose.test.yaml` 撤销宿主端口发布并将默认网络设为 `internal: true`；结束后执行 `down -v` 清理。精确覆盖项与注意事项见 `tests/README.md`。

## 8. 环境变量

| 变量 | 默认值（本地占位） | 说明 |
| --- | --- | --- |
| `POSTGRES_HOST` | `127.0.0.1`（Compose 内为 `db`） | 数据库主机 |
| `POSTGRES_PORT` | `5432` | 数据库端口 |
| `POSTGRES_USER` | `listai` | 数据库用户 |
| `POSTGRES_PASSWORD` | `listai` | 仅本地开发占位值，不是真实凭据 |
| `POSTGRES_DB` | `listai` | 数据库名 |
| `DATABASE_URL` | 空 | 可选，显式覆盖连接串（`postgresql://` 会自动改用 psycopg 3 驱动） |
| `LISTAI_PRIVATE_DATA_DIR` | `/data/private` | 私有卷挂载路径，仅本地诊断使用 |

仓库不提交任何 `.env`、真实凭据或密钥；如需覆盖本地配置，请在本地 shell 中导出环境变量。

## 9. 边界与约束

- 所有宿主端口仅绑定 `127.0.0.1`；容器内服务监听 `0.0.0.0`。
- 不连接真实店铺、云对象存储、公开图链或付费模型；无外部发布。
- 运行阶段无外网依赖：镜像构建完成后，依赖已固化在镜像内。
- `compose.yaml` 不使用特权模式、宿主网络、宿主 IPC/PID、额外能力、设备映射或项目外挂载。
