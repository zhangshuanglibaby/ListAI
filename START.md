# ListAI 本地启动与运行状态检查（任务 01）

本仓库实现任务 #1 的最小可运行骨架与任务 #2 的 admin 登录与会话撤销：维护者从空库启动 ListAI，在浏览器确认本地应用是否可用，并使用唯一 admin 账号登录、刷新恢复会话与主动退出。不包含商品、导入、模型、助手或 Shopify 功能；不需要店铺、外部模型或云服务凭据。

## 目录组成

| 路径 | 说明 |
| --- | --- |
| `apps/api/` | Python 3.15 + FastAPI + SQLAlchemy 2 + psycopg 3 + Alembic。公开探针仅 `GET /api/v1/health`；会话接口为 `POST/GET/DELETE /api/v1/session`；本地故障定位使用 `python -m app.diagnostics`，凭据生成使用 `python -m app.credentials`。 |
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
| `LISTAI_ADMIN_USERNAME` | `admin` | 唯一 admin 用户名，由服务端注入 |
| `LISTAI_ADMIN_PASSWORD_SALT` | 空 | admin 密码盐；未注入时登录一律按失败处理 |
| `LISTAI_ADMIN_PASSWORD_HASH` | 空 | admin 密码散列（PBKDF2-HMAC-SHA256，迭代 600000，十六进制小写）；未注入时登录一律按失败处理 |
| `LISTAI_ALLOWED_ORIGIN` | `http://127.0.0.1:5173,http://localhost:5173` | 允许的写操作来源，多个来源用逗号分隔 |
| `LISTAI_SESSION_TTL_SECONDS` | `28800` | 会话有效期（秒） |
| `LISTAI_LOGIN_FAILURE_WINDOW_SECONDS` | `900` | 连续登录失败计数的统计窗口（秒） |

仓库不提交任何 `.env`、真实凭据或密钥；如需覆盖本地配置，请在本地 shell 中导出环境变量。

## 9. 边界与约束

- 所有宿主端口仅绑定 `127.0.0.1`；容器内服务监听 `0.0.0.0`。
- 不连接真实店铺、云对象存储、公开图链或付费模型；无外部发布。
- 运行阶段无外网依赖：镜像构建完成后，依赖已固化在镜像内。
- `compose.yaml` 不使用特权模式、宿主网络、宿主 IPC/PID、额外能力、设备映射或项目外挂载。

## 10. admin 登录与会话撤销（任务 02）

唯一账号 admin 的凭据由服务端注入；不提供注册与角色切换。

### 10.1 生成并注入凭据

仓库不提交任何密码散列；未注入凭据时登录一律按失败处理（401）。

```bash
# 在 API 容器内交互输入密码，输出可直接 export 的环境变量
docker compose exec api python -m app.credentials

# 本地开发（不进容器）
cd apps/api && uv run --project ../.. python -m app.credentials
```

把输出的三行 `export` 到启动服务的 shell，再执行第 2 节的 `docker compose up -d --build`。
散列算法为 PBKDF2-HMAC-SHA256，迭代 600000，十六进制小写；盐按注入值原样参与派生，
同时兼容按十六进制解码后的盐。

### 10.2 接口契约

| 方法与路径 | 行为 |
| --- | --- |
| `POST /api/v1/session` | 请求体 `{"username": "...", "password": "..."}`；成功返回 200，并通过 `Set-Cookie` 下发 `listai_session`（带 `HttpOnly` 与 `SameSite=Lax`）；响应体不含密码、散列或会话摘要 |
| `GET /api/v1/session` | 未登录、会话无效、已过期或已撤销返回 401；有效返回 200 且包含非空字符串 `csrf_token` |
| `DELETE /api/v1/session` | 写操作：必须同时校验 `Origin` 与 `X-CSRF-Token`；缺少或错误时返回 403；校验通过后撤销会话并返回 204 |

- 登录失败（用户名不存在或密码错误）统一返回 401，错误体的 `code` 与 `message` 完全相同；
- 同一来源连续失败 5 次后，第 6 次及之后的登录请求返回 429（含凭据正确的请求），成功登录会清空该来源计数；
- 退出、过期或撤销后，旧 Cookie 再次访问 `GET /api/v1/session` 返回 401；
- 服务端只保存会话摘要：`sessions` 表包含 `token_digest`、`expires_at`、`revoked_at`，不保存原始令牌；
- `GET /api/v1/health` 保持任务 01 的行为：最小状态、固定响应体、不含敏感内容；
- 日志只记录结果与来源，不记录密码、会话令牌或密码散列。

### 10.3 页面行为

- 未登录显示登录页：用户名与密码都不预填，密码提交后立即清空；
- 登录成功后进入受保护页面，显示当前会话并提供“退出登录”；
- 退出后回到登录入口；点击“刷新重查”会重新检查存活状态与会话。

### 10.4 迁移

会话表由 `apps/api/migrations/versions/0002_sessions.py` 创建，执行第 2 节的 `alembic upgrade head` 后生效。

### 10.5 会话测试

```bash
# 不需要 Docker 的契约测试
uv run pytest tests/test_session_contract.py -v

# 需要 Docker 的端到端测试（隔离 Compose 项目，注入测试凭据）
uv run pytest tests/test_session_stack.py -v
```

## 11. 工作台导航与演示实例管理（任务 03）

登录后进入工作台：导航列出八个模块（只有工作台与设置已启用，其余标注“未启用”），
面包屑显示当前模块与当前范围，导航折叠偏好与当前范围保存在浏览器本地，
助手入口可展开并说明当前任务未启用助手能力；切换范围时重新读取服务端快照，不展示旧范围信息。

### 11.1 接口契约

除登录与 `/api/v1/health` 外，以下接口都要求同源 admin 会话；写请求必须携带 `Origin`、`X-CSRF-Token`
与 `Idempotency-Key`。

| 方法与路径 | 行为 |
| --- | --- |
| `GET /api/v1/settings` | 200；`store` 固定为 `{"mode":"simulated","market":"US","language":"en","currency":"USD"}`，`model.mode` 与 `rules_source` 为非空字符串；响应体不含任何凭据类字段名，不提供店铺连接入口 |
| `GET /api/v1/workbench` | 200；包含 `scope_id`、恰好 8 项 `modules`（顺序 `workspace`、`products`、`ai`、`review`、`listings`、`knowledge`、`lab`、`settings`；仅 `workspace` 与 `settings` 的 `enabled` 为 true）、`todos = {total, items}`（`total` 等于 `items` 长度）、`samples`（普通范围为空，演示范围为本地样例清单）；`total` 为 0 时包含 `empty_state.actions`，同时含 `import` 与 `demo`；支持 `scope_id` 查询参数切换范围，未知范围返回 404 |
| `GET /api/v1/scopes` | 200；返回可切换的范围列表（普通范围在前），仅用于导航 |
| `POST /api/v1/demos` | 请求体 `{"name": "<非空字符串>"}`；成功返回 201，包含非空 `demo_id`、独立 `scope_id` 与 `sample_manifest = {files, count}`；同键同体重试返回原摘要，同键改体返回 409 |
| `POST /api/v1/demos/{demo_id}/reset` | `{"confirm": false}` 返回 200 且 `status=preview` 与 `impact`，不执行重置；`{"confirm": true, "scope_id": "<该实例自己的 scope_id>"}` 执行重置并返回 `status=reset` 与 `impact`；同键同体重试返回原摘要，同键改体返回 409；对普通范围或另一个实例的范围一律返回 403 且不执行任何重置；未知实例返回 404 |

- 演示实例使用独立 `scope_id`，与普通导入和评测运行隔离；重置只清空该实例范围内的数据，实例本身保留；
- 样例只是本地清单（并在私有卷 `/data/private/demo/<scope_id>/` 下生成样例文件），在导入任务中接入，不写入已审批商品；
- 待办数不虚构：任务 03 不产生待办，`todos.total` 恒等于 `items` 长度；
- 表结构由 `apps/api/migrations/versions/0003_workspace_scopes.py` 创建；应用在表缺失时按需补建同样的表。

### 11.2 迁移

```bash
docker compose exec api sh -lc 'cd /app && alembic upgrade head'
```

### 11.3 工作台测试

```bash
# 不需要 Docker 的契约测试
uv run pytest tests/test_workbench_contract.py -v

# 需要 Docker 的端到端测试（隔离 Compose 项目，注入测试凭据）
uv run pytest tests/test_workbench_stack.py -v
```

## 12. 本地资料暂存与受控预览（任务 09）

通过本地文件选择器暂存 XLSX、中文文本与图片，按服务端身份预览或下载；其他范围不能读取。

### 12.1 接口契约

除登录与 `/api/v1/health` 外，以下接口都要求同源 admin 会话；写请求必须携带 `Origin`、
`X-CSRF-Token` 与 `Idempotency-Key`。

| 方法与路径 | 行为 |
| --- | --- |
| `POST /api/v1/assets` | `multipart/form-data`：`file`（必填）、`purpose`（`import_source` 或 `test_set`）、`scope_id`（可选，缺省为当前范围）。成功返回 201，包含 `asset_id`、`digest`、`purpose`、`original_filename`、`size_bytes`、`mime_type`、`scope_id`、`status`（上传后为 `staged`） |
| `GET /api/v1/assets/{asset_id}` | 200 与资料元数据（字段同上传响应）；不属于请求范围返回 404（`code=ASSET_NOT_FOUND`） |
| `GET /api/v1/assets/{asset_id}/content` | 校验范围后返回 200 与受控内容流：`Content-Type` 等于登记的 `mime_type`，`Content-Disposition` 含 attachment，响应体为原始字节；不返回磁盘路径，也不重定向到外部地址 |

- 格式与上限：只接受 XLSX、纯文本（`text/plain`）与图片（`image/png`、`image/jpeg`），
  单文件最大 10485760 字节；超限返回 413（`ASSET_TOO_LARGE`），格式不支持、声明类型与实际内容不符
  （伪造格式）或文本含 `<script` 返回 415（`ASSET_FORMAT_REJECTED`），被拒请求不建档；
- 身份由服务端生成且不可猜测；原文件名只用于展示，不作为存储路径；同名不同内容得到不同身份与不同摘要；
  同一范围内内容与用途都相同的资料不重复建档（去重不替代 `Idempotency-Key`）；
- 相同 `Idempotency-Key` 与相同内容重试返回原结果；相同键但内容不同返回 409；
- 未登录返回 401；跨范围读取返回 404，指定该资料自己的 `scope_id` 后才返回 200；
  任何含路径分隔符或 `..` 的标识一律 404；
- 不执行表格公式、宏或外链：只做结构探测，不解压任何部件到磁盘；
- 暂存与清理：演示实例重置只清理该范围内未被引用的暂存文件；`purpose=test_set` 的资料视为共享内容，
  重置后仍可读取且摘要不变；其他范围不受影响；删除失败记录在 `asset_cleanup_tasks` 并计入
  `impact.assets_cleanup_pending`。

### 12.2 迁移

`assets` 与 `asset_cleanup_tasks` 表由 `apps/api/migrations/versions/0006_assets.py` 创建；
应用在表缺失时按需补建同样的表。

```bash
docker compose exec api sh -lc 'cd /app && alembic upgrade head'
```

### 12.3 页面行为

工作台面板提供“本地资料暂存”：选择本地文件并指定用途后暂存到当前范围；列表只展示原文件名、
服务端身份与内容摘要，可按身份预览（文本与图片）或下载，不展示磁盘地址或公开链接。

### 12.4 资料测试

```bash
# 不需要 Docker 的契约测试
uv run pytest tests/test_asset_contract.py -v
```

## 13. 模型模式与文本提取（任务 14）

在系统设置查看模型角色与可用状态，用一段内置背包描述执行最小结构化提取；
界面只显示配置状态，提取结果区分回放、真实调用与未验证能力。

### 13.1 接口契约

除登录与 `/api/v1/health` 外，以下接口都要求同源 admin 会话；写请求必须携带 `Origin`、
`X-CSRF-Token` 与 `Idempotency-Key`。

| 方法与路径 | 行为 |
| --- | --- |
| `GET /api/v1/settings` | `model` 含 `mode`（未配置凭据时为 `replay`）、恰好 4 项 `roles`（`purpose` 依次为 `text_extraction`、`assistant_review`、`embedding`、`rerank`；每项含 `display_name`、`candidate_endpoint`、`endpoint`、`configured`、`verified`）与恰好 6 项 `capabilities`（`table_header_mapping`、`text_extraction`、`image_understanding`、`conflict_analysis`、`listing_generation`、`semantic_review`；未实测为 `false`）；响应体任何层级都不含密钥、口令或带凭据的链接 |
| `POST /api/v1/extractions` | 请求体 `{capability, mode, sample_id, input, input_digest, template_version, output_contract_version}`；`input_digest` 与 `input` 不一致返回 422（`code=INPUT_DIGEST_MISMATCH`）；成功返回 200，包含 `request_id`、`trace_id`、`mode`、`model`、`status=succeeded`、`finish_reason=stop`、`duration_ms`、`usage`（回放时 `cost_estimate` 为 null）与 `result.items` |
| 回放 | 按能力、样本、输入摘要、模板版本与输出契约版本匹配内置夹具；未命中返回 409（`code=REPLAY_MISS`，`options` 同时含 `reselect_sample` 与 `stop`），不返回 `result`、不联网、不读取评测答案。内置夹具：`sample_id=devflow-sample-1`、`template_version=text-extraction-v1`、`output_contract_version=extraction-v1` |
| 实时 | 仅在服务端已配置凭据且本次任务有明确数据范围与费用预算授权时才发送；缺项返回 403（`code=LIVE_NOT_AUTHORIZED`），不联网、不改用其他服务商。通过官方火山方舟 SDK 适配 Doubao-Seed-2.2-Turbo，只发送模型、模板版本、输出契约版本与输入文本，不使用流式输出；SDK 不可用时不退回标准库 HTTP |
| `GET /api/v1/extractions` | `{"items": [...], "next_cursor": <字符串或 null>}`；每条记录含 `request_id`、`trace_id`、`mode`、`model`、`template_digest`、`duration_ms`、`finish_reason`、`usage`、`status`，不含输入全文、口令、密钥或完整报价 |

- 临时故障（429、超时、临时网络故障）最多额外重试 2 次（共 3 次尝试），指数退避加抖动并遵守 `Retry-After`；
  全部失败返回 503（`code=MODEL_RATE_LIMITED`，`retryable=true`），不返回任何 `result`；
- 授权范围与授权次数在每次尝试前复查，重试不得超出授权次数；
- 输出被截断返回 502（`code=OUTPUT_TRUNCATED`）；结构或 Schema 不合格返回 502（`code=OUTPUT_INVALID`），
  格式纠正最多 1 次；两者都不返回残缺结果；
- 凭据错误或能力不支持立即停止自动重试，返回 502（`code=MODEL_CREDENTIAL_INVALID`，`retryable=false`）；
- 超时结果未知单独标记（记录 `status=unknown`），不当作成功；只有完整且校验通过的响应才允许保存为候选版本；
- 日志与记录不含密钥、口令、输入全文或带凭据的完整渲染提示词。

### 13.2 环境变量

| 变量 | 含义 |
| --- | --- |
| `LISTAI_ARK_BASE_URL` | 服务商地址（同时作为实际接入点回显，已去除凭据） |
| `LISTAI_ARK_API_KEY` | 服务端密钥，只在服务端注入，不回显、不记录 |
| `LISTAI_ARK_MODEL` | 模型标识，缺省为 `doubao-seed-2.2-turbo` |
| `LISTAI_MODEL_LIVE_SCOPE` | 授权数据范围 |
| `LISTAI_MODEL_LIVE_BUDGET_CALLS` | 授权调用次数（整数） |

SDK 依赖口径：PyPI 发行包名是 `volcengine-ark-runtime`（已写入 `apps/api/requirements.txt` 与 `pyproject.toml`），
导入模块名是 `volcenginesdkarkruntime`；镜像内必须能 `from volcenginesdkarkruntime import Ark`。

### 13.3 迁移

`model_call_records` 表由 `apps/api/migrations/versions/0007_model_call_records.py` 创建；
应用在表缺失时按需补建同样的表。

```bash
docker compose exec api sh -lc 'cd /app && alembic upgrade head'
```

### 13.4 页面行为

设置页显示模型角色（候选接入点、实际接入点、是否已配置、是否已实测）与能力状态；
“用内置样本执行提取”按回放模式发起一次最小结构化提取，结果区分回放与真实调用，
未产生结果时显示错误码与可选操作（换样或停止）。

### 13.5 模型模式测试

```bash
# 不需要 Docker 的契约测试（使用 SDK 替身，不发起任何真实或付费调用）
uv run pytest tests/test_model_modes_contract.py -v
```

## 14. 提交单款档案检查并恢复失效任务（任务 20）

从商品详情提交一次档案检查：入队请求只返回已受理、任务与追踪标识，检查由独立 Worker 进程完成并回报状态。

### 14.1 迁移与进程

任务、事件与诊断表由 apps/api/migrations/versions/0008_tasks.py 创建；应用在表缺失时按需补建。

    docker compose exec api sh -lc 'cd /app && alembic upgrade head'

Worker 是独立进程，不在入队请求内执行检查。compose 中只有 `api` 一个服务构建自 apps/api，
Worker 由该容器内的独立子进程执行（`app.serve` 拉起 `python -m app.worker`，与 API 进程各自持有数据库连接）：

    # 容器内：随 api 服务自动启动，无需第二个服务
    docker compose up -d --build api

    # 需要人工控制时关闭自动拉起，再单独启动 Worker 子进程
    LISTAI_WORKER_ENABLED=0 docker compose up -d --build api
    docker compose exec api python -m app.worker

    # 本地开发（不进容器）
    cd apps/api && uv run --project ../.. python -m app.worker

档案检查是纯规则检查，不调用任何模型，不产生费用。

### 14.2 接口契约

除登录与 /api/v1/health 外，以下接口都要求同源 admin 会话；写请求必须携带 Origin、X-CSRF-Token 与 Idempotency-Key。

| 方法与路径 | 行为 |
| --- | --- |
| POST /api/v1/products/{product_id}/tasks | 请求体 operation=profile_check、expected_revision、可选 note 与 scope_id；成功返回 202，包含 task_id、trace_id、status=PENDING、operation、product_id、input_revision、task_url 与 events_url；同键同体返回原结果且不产生第二个任务，同键改体返回 409（IDEMPOTENCY_CONFLICT）；修订不一致返回 409（STALE_REVISION）且不入队；商品已归档返回 422（PRODUCT_ARCHIVED）；商品不存在或不属于当前范围返回 404（PRODUCT_NOT_FOUND） |
| GET /api/v1/tasks | 支持 scope_id、status、product_id、cursor 与 limit（默认 20，最大 100，超过返回 422）；返回 items 与 next_cursor，只包含请求范围内的任务 |
| GET /api/v1/tasks/{task_id} | 返回任务对象，含 attempt（从 1 开始）、max_attempts（3）、input_revision、execution_generation、retryable、failure_category、lease_until、created_at 与 updated_at；不存在或不属于当前范围返回 404（TASK_NOT_FOUND） |
| GET /api/v1/tasks/{task_id}/events | 返回 text/event-stream；终态任务立即返回全部历史事件并关闭连接；带 Last-Event-ID 重连只补发该 id 之后的事件，不产生新的执行尝试 |
| POST /api/v1/tasks/{task_id}/retry | 只允许重试可重试的失败任务；其他状态返回 409（TASK_NOT_RETRYABLE），任务不存在返回 404；重试只增加该任务的尝试次数与领取代次 |
| POST /api/v1/tasks/{task_id}/cancel | 已处于终态的任务返回 409（TASK_NOT_CANCELLABLE）；取消成功后状态为 CANCELLED，被取消的任务不再写回结果 |

- 领取任务使用 PostgreSQL 短事务行锁并跳过已锁任务，领取后立即提交，检查在锁外进行；
- Worker 维护心跳（5 秒）与租约（30 秒）；写回要求任务仍在运行、领取代次匹配、租约持有者匹配、输入修订未变且任务未被取消；
- 失去租约的迟到结果只留作诊断（task_diagnostics），不推进业务状态，也不覆盖新的人工确认；
- 过期运行中任务按预算回收重新入队；技术故障最多额外重试 2 次（共 3 次尝试）；
- 演示实例存在进行中任务时拒绝重置（POST /api/v1/demos/{demo_id}/reset 返回 409，code 为 DEMO_HAS_ACTIVE_TASK）；
- 任务详情、事件与日志不包含口令、密钥、Cookie、磁盘路径或完整报价。

### 14.3 页面行为

工作台面板显示失败计数并可切换到筛选后的失败任务列表；任务详情展示排队、运行、成功、失败、取消与重试条件，
每个状态都有文字原因与下一步，不只靠颜色；断线后先取最新任务快照再重连，不把断线显示为处理失败。

### 14.4 任务测试

    # 不需要 Docker 的契约测试
    uv run pytest tests/test_task_contract.py -v

## 15. 激活知识版本并按关键词检索（任务 35）

知识维护者在检索调试页用中文术语、英文字段名或规则编号查找有出处的片段；检索只读，不改写任何业务数据。

### 15.1 接口契约

除登录与 /api/v1/health 外，以下接口都要求同源 admin 会话；本接口为只读查询，不写任何记录。

| 方法与路径 | 行为 |
| --- | --- |
| GET /api/v1/retrieval/keyword | 查询参数 q（必填，原问题）、scope_id、access_scope、platform、market、category、snapshot_version_id；返回 question（原问题原样保留）、expanded_terms 与 expanded_term_details（补充的双语术语）、filters、candidate_limit（固定 10）、total_matched、candidates 与 notices |

- 检索前先过滤数据范围、授权范围、有效版本、平台、市场与类目；未标注平台、市场或类目的文档视为适用通用规范，任何过滤条件下都保留；
- 缺省只检索各文档的激活版本；历史复盘必须显式给出 `snapshot_version_id`，未知的旧快照返回 404（`code=SNAPSHOT_NOT_FOUND`）；
- 问题为空或超过 200 字符返回 422；
- 精确规则编号与精确字段名优先于普通词命中；至多返回十条候选，每条含 `rank`、`score`、`parent_section`、`rule_number`、`term`、出处与非空 `match_reasons`；
- 激活前先验证新索引：`POST /api/v1/documents/{document_id}/activate` 在目标版本没有任何可用片段时返回 409（`code=INDEX_NOT_VERIFIED`），已有激活版本保持不变；验证通过后在同一事务内原子切换；
- 文档存在比激活版本更新的待核对版本时，检索响应 `notices` 给出 `EXECUTION_RULES_REVIEW_REQUIRED`，只提示复查执行规则，不改程序校验逻辑。

### 15.2 页面行为

检索调试页展示原问题、补充的双语术语、应用的过滤条件、排名、命中原因、父章节与出处；
历史复盘必须显式填写旧快照版本；文档变化时提示复查执行规则。

### 15.3 检索测试

    # 不需要 Docker 的契约测试
    uv run pytest tests/test_keyword_retrieval_contract.py -v

检索只读取任务 34 已有的三张知识表，不新增任何表。

## 16. 双语向量检索与 RRF 融合（任务 36）

在检索调试页比较关键词、向量与混合召回，查看同一问题的各路排名、融合得分与降级原因；检索只读，
不改写任何业务数据。

### 16.1 接口契约

除登录与 /api/v1/health 外，以下接口都要求同源 admin 会话；写请求必须携带 Origin、X-CSRF-Token 与 Idempotency-Key。

| 方法与路径 | 行为 |
| --- | --- |
| GET /api/v1/retrieval/hybrid | 查询参数 q（必填）、scope_id、access_scope、platform、market、category、snapshot_version_id、vector_source（preset/stored/live）、model_id、preprocessing_version；返回 question、expanded_terms、filters、mode、hybrid_succeeded、degradation、keyword、vector、fusion、final 与 notices |
| POST /api/v1/documents/{document_id}/embedding-indexes | 为一个版本重建向量索引（向量来自离线预置匹配向量）；任何向量未通过维度、有限值或距离校验时整批拒绝，返回 422（code=EMBEDDING_VECTOR_INVALID） |
| POST /api/v1/documents/{document_id}/embedding-indexes/{index_id}/verify | 验证维度、有限值、距离、片段覆盖与内容摘要；不通过返回 409（code=EMBEDDING_INDEX_NOT_VERIFIED）且索引标记为 failed |
| POST /api/v1/documents/{document_id}/embedding-indexes/{index_id}/activate | 只有已验证且与当前内容一致的索引才能原子切换；否则返回 409 |

- 向量按 Doubao-Embedding-Vision 角色适配 1024 维 pgvector 精确检索，不建立也不使用近似索引；
- 内容摘要、模型或预处理版本任一变化时，旧索引不再参与检索，必须先重建并验证再切换；
- 两路都先过滤范围、授权范围、有效版本、平台、市场与类目，各取至多十条；按片段身份去重，
  RRF 从排名 1 起累加 1 / (60 + rank)，响应记录平滑参数与并列顺序；
- 保留融合前八条，最终选三至五条，可用证据不足三条时全部保留；按需补父章节；重排默认关闭；
- 离线只使用预置匹配向量；没有查询向量时明确退化为关键词（mode=keyword_only、hybrid_succeeded=false）；
  vector_source=live 返回 403（code=VECTOR_LIVE_NOT_AUTHORIZED），不发起任何调用。

### 16.2 迁移

向量索引与片段向量表由 apps/api/migrations/versions/0017_knowledge_embeddings.py 创建；应用在表缺失时按需补建。

    docker compose exec api sh -lc 'cd /app && alembic upgrade head'

### 16.3 页面行为

检索调试页可切换「关键词检索」与「混合检索」，展示各路排名、距离、融合得分、并列顺序、
降级原因与最终证据；重排保持关闭。

### 16.4 混合检索测试

    # 不需要 Docker 的契约测试
    uv run pytest tests/test_hybrid_retrieval_contract.py -v
