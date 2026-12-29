# 自动化测试

所有测试都从仓库根目录运行；它们不会读写主仓库其他目录，集成测试使用唯一 Compose 项目名并在结束时清理。

## 1. 契约与诊断单元测试（不需要 Docker）

```bash
uv sync
uv run pytest tests/test_health_and_diagnostics.py -v
```

覆盖：
- `/api/v1/health` 在数据库可用/不可用时分别返回固定响应体（200/503），响应体逐字节稳定且不含凭据、路径或堆栈字样；
- 仅 `/api/v1/health` 公开，其余 `/api/v1/healthz`、`/api/v1/status`、`/api/v1/ready`、`/api/v1/live` 返回 404；
- 私有卷诊断分别识别正常、缺失、不可写目录；
- 诊断汇总能分别标记 PostgreSQL、pgvector 与私有卷故障。

## 2. Docker Compose 端到端测试（需要 Docker 与本地基础镜像）

需要本机已存在 `pgvector/pgvector:pg16`、`python:3.15-slim`、`node:24-alpine`（构建阶段可联网安装依赖）。

```bash
uv run pytest tests/test_bootstrap_stack.py -v
```

测试行为：
- 用唯一的 Compose 项目名（`listai-it-<随机>`）和独立命名卷启动一份全新栈，叠加 `tests/compose.test.yaml`：撤销宿主端口发布并把默认网络设为 internal，模拟无外网运行；
- 数据库容器就绪后，按与 DevFlow 流水线相同的方式在 API 容器内定位并执行 `alembic upgrade head`；
- 断言公开探针响应、仅一个探针 200、其余 404；
- 断言在空库迁移后再次迁移、重启 API 后再次迁移，`public` 表数量与 `alembic_version` 行数不变，已写入数据保留；
- 停止数据库（`docker compose stop db`）后断言 API 容器仍在运行、探针在 8 秒内返回 503 且响应体表明不可用；`start db` 恢复后响应逐字节回到原值；
- 断言数据库命名卷在停止/启动后保留数据，API 私有命名卷在重启后保留文件；
- 在 API 容器内运行 `python -m app.diagnostics`，分别注入 PostgreSQL 停止、`vector` 扩展缺失、私有目录未挂载三种故障，断言能区分定位；
- 从 API 容器跨容器访问 Web 前端页面与 `/api/v1/health` 代理，断言页面状态数据与 API 实际状态一致（数据库断开时返回 503 不可用响应，恢复后回到 200 固定响应）。

注意：端到端测试不会驱动真实浏览器，页面渲染逻辑由 Vue 组件基于同一 `/api/v1/health` 状态映射；浏览器层面的手工确认步骤见 `START.md`。

## 3. admin 会话契约测试（不需要 Docker）

```bash
uv sync
uv run pytest tests/test_session_contract.py -v
```

用内存替身替换会话存储，逐条断言任务 02 的接口契约：
- 登录成功下发带 `HttpOnly` 与 `SameSite` 的 Cookie，响应体与日志都不含密码、散列、会话令牌或会话摘要，服务端只保存摘要；
- 密码错误与用户名不存在返回相同的 401 错误体；未注入凭据时同样按失败处理；
- 未登录、错误 Cookie、过期会话访问 `GET /api/v1/session` 返回 401，有效会话返回非空 `csrf_token`；
- `DELETE /api/v1/session` 缺少 CSRF、CSRF 错误、来源不在允许列表或缺少 Origin 时返回 403，且不撤销会话；校验通过返回 204，之后旧 Cookie 重放返回 401；
- 同一来源连续失败 5 次后，第 6 次及之后的登录请求返回 429；
- 会话存储不可用时返回通用 503；`/api/v1/health` 契约保持不变。

## 4. admin 会话端到端测试（需要 Docker 与本地基础镜像）

```bash
uv run pytest tests/test_session_stack.py -v
```

使用唯一 Compose 项目名（`listai-session-it-<随机>`）与独立命名卷启动真实 API 与 PostgreSQL，
叠加 `tests/compose.test.yaml` 撤销宿主端口发布并把默认网络设为 internal；测试通过环境变量注入
admin 凭据与允许来源，结束后执行 `down -v` 清理。断言：
- `sessions` 表存在且包含 `token_digest`、`expires_at`、`revoked_at`；
- 登录 Cookie 保护、来源与 CSRF 校验、退出后重放被拒、过期会话被拒、登录失败提示统一；
- 数据库中不存在以原始令牌作为 `token_digest` 的记录；
- 连续失败 5 次后第 6 次返回 429；
- API 容器日志不含密码、散列与会话令牌。

## 5. 前端类型检查

```bash
pnpm install
pnpm --filter @listai/web typecheck
```

## 6. 工作台与演示实例契约测试（不需要 Docker）

```bash
uv sync
uv run pytest tests/test_workbench_contract.py -v
```

用内存替身替换会话存储与工作台存储，逐条断言任务 03 的接口契约：
- `GET /api/v1/settings` 只返回模拟美国站（`simulated`/`US`/`en`/`USD`）、非空模型模式与非空规则来源，
  响应体任何层级都不含 `token`、`secret`、`password`、`api_key`、`access_key`、`credential`、
  `shop_domain`、`private_key` 等字段名；未登录访问返回 401；
- `GET /api/v1/workbench` 返回非空 `scope_id`、恰好 8 个模块（`workspace`、`products`、`ai`、`review`、
  `listings`、`knowledge`、`lab`、`settings`），只有 `workspace` 与 `settings` 的 `enabled` 为 true；
  `todos.total` 等于 `todos.items` 长度；普通范围 `samples` 为空；`total` 为 0 时 `empty_state.actions`
  同时包含 `import` 与 `demo`；未知范围返回 404；
- `POST /api/v1/demos` 返回 201、非空 `demo_id` 与独立 `scope_id`、非空 `sample_manifest.files` 且
  `count` 等于文件数；同键同体重试返回原摘要且不新增实例，同键改体返回 409；
  缺少 `Idempotency-Key`、缺少 CSRF、来源不合法或名称为空时分别返回 400/403；
- `POST /api/v1/demos/{demo_id}/reset`：`{"confirm": false}` 只返回 `status=preview` 与 `impact`，不执行重置；
  `{"confirm": true, "scope_id": "<自身范围>"}` 返回 `status=reset` 与 `impact`，只清空该范围，实例保留；
  同键同体重试返回原摘要且不重复执行，同键改体（含改成别的范围）返回 409；
  对普通范围或另一个实例的范围一律返回 403 且不执行任何重置；未知实例返回 404；
- 切换范围后响应只反映该范围，不出现其他范围的标识或名称；重置其中一个实例后，另一个实例与普通范围保留。

## 7. 工作台与演示实例端到端测试（需要 Docker 与本地基础镜像）

```bash
uv run pytest tests/test_workbench_stack.py -v
```

使用唯一 Compose 项目名（`listai-workbench-it-<随机>`）与独立命名卷启动真实 API 与 PostgreSQL，
注入测试凭据后执行 `alembic upgrade head`，结束后 `down -v` 清理。断言：
- `demo_instances`、`demo_samples`、`idempotency_records` 三张表存在；
- 在容器内按真实 HTTP 走完：登录 → 设置 → 普通范围工作台 → 创建两个演示实例 → 预览重置 →
  确认重置其一 → 重放请求 → 改体冲突 → 拒绝普通范围与跨实例范围 → 核对另两者保留与范围切换隔离；
- 样例只登记在 `demo_samples`（本地清单），重置后该范围样例清空、另一实例样例保留；
- API 容器日志不含密码与密码散列。

## 8. 供应商契约测试（不需要 Docker）

```bash
uv sync
uv run pytest tests/test_supplier_contract.py -v
```

用内存替身替换会话、工作台与供应商存储，逐条断言任务 04 的接口契约：
- `POST /api/v1/suppliers` 返回 201、服务端生成的非空 `supplier_id`、`status=active`、`revision=1`、
  范围标识与 UTC ISO 8601 的 `created_at`/`updated_at`；缺少 `Idempotency-Key` 返回 400，
  缺少 CSRF 或来源不合法返回 403，空名称返回 422；
- 同名同描述的两个供应商身份不同，相同描述不作为合并依据；
- 同键同体重试返回原结果（同一 `supplier_id`），同键改体返回 409；
- 改名后 `supplier_id` 不变、修订递增，按新名称可查到、旧名称只命中另一个身份；
- 停用的供应商不再出现在默认列表（新导入可选范围），`status=disabled` 与 `status=all` 仍可定位，
  按身份读取仍返回 200；
- 分页按 `created_at` 与 `supplier_id` 稳定排序并给出 `next_cursor`；`limit>100`、非法 `limit`、
  非法 `status`、非法 `cursor` 返回 422；
- 过期修订写入返回 409（`code=REVISION_CONFLICT` 且含 `current_revision`）且不写入任何修改；
- 读取与写入都限定在请求范围，跨范围读取与写入返回 404；
- 未在导航中登记的范围同样可以创建、列出与按身份读取，隔离仍由按范围过滤保证；
- 供应商路径不会返回 307 重定向：带尾随斜杠的跨范围读取直接返回 404（用 `follow_redirects=False` 断言）。

## 9. 供应商端到端测试（需要 Docker 与本地基础镜像）

```bash
uv run pytest tests/test_supplier_stack.py -v
```

使用唯一 Compose 项目名（`listai-supplier-it-<随机>`）与独立命名卷启动真实 API 与 PostgreSQL，
执行 `alembic upgrade head` 后在容器内按真实 HTTP 走完：登录 → 创建两个同名供应商 →
同键重放与改体冲突 → 改名 → 停用 → 可选列表 → 历史查询 → 过期写入 → 范围隔离，结束后 `down -v` 清理。
范围隔离部分包含：未登记范围创建返回 201、从当前范围读取该供应商返回 404，
以及带尾随斜杠的跨范围读取在不跟随重定向的请求下仍然返回 404（不是 307）。
断言 `suppliers` 表存在、API 日志不含密码与密码散列。

## 10. 运行全部测试


```bash
uv run pytest tests -v
```

## 11. 商品契约测试（不需要 Docker）

```bash
uv sync
uv run pytest tests/test_product_contract.py -v
```

用内存替身替换会话、工作台与商品存储，逐条断言任务 05 的接口契约：
- `POST /api/v1/products` 返回 201、服务端生成的非空 `product_id`、`archive_status=DRAFT`（不得为 `READY`）、
  `revision=1`、范围标识与 UTC ISO 8601 的 `created_at`/`updated_at`；缺少 `Idempotency-Key` 返回 400，
  缺少 CSRF 或来源不合法返回 403，名称或内部编码为空返回 422；
- 同名的两款商品身份不同，名称不作为合并依据；按 `internal_code` 精确查询只命中其中一款；
- 内部编码只在同一范围内唯一：同范围重复返回 409，另一个范围可以独立存在；
- 同键同体重试返回原结果（同一 `product_id`），同键改体返回 409；
- 分页按 `created_at` 与 `product_id` 稳定排序并给出 `next_cursor`，翻页不重复也不遗漏，最后一页没有下一页；
  `limit>100`、非法 `limit`、非法 `archive_status`、非法 `cursor` 返回 422；
- 归档返回 200、`archive_status=ARCHIVED` 且修订递增；归档后编辑与再次归档返回 409（`code=ARCHIVED_IMMUTABLE`）
  且不写入任何修改，历史仍可按身份读取；默认列表不含已归档商品，`archive_status=all` 与 `archive_status=ARCHIVED` 仍可定位；
- 过期修订写入返回 409（`code=REVISION_CONFLICT` 且含 `current_revision`）且不写入任何修改；
- 读取与写入都限定在请求范围：跨范围读取、编辑与归档返回 404，列表不混入其他范围；
- 商品路径不会返回 307 重定向：带尾随斜杠的跨范围读取直接返回 404（用 `follow_redirects=False` 断言）。

## 12. 商品端到端测试（需要 Docker 与本地基础镜像）

```bash
uv run pytest tests/test_product_stack.py -v
```

使用唯一 Compose 项目名（`listai-product-it-<随机>`）与独立命名卷启动真实 API 与 PostgreSQL，
执行 `alembic upgrade head` 后在容器内按真实 HTTP 走完：登录 → 创建两款同名商品 → 同键重放与改体冲突 →
同范围内部编码重复 → 按内部编码精确查询 → 分页边界（`limit=1` 两页）→ 改名 → 过期写入被拒 →
归档并再次读取 → 归档后编辑被拒 → 范围隔离（含带尾随斜杠的跨范围读取在不跟随重定向时返回 404），结束后 `down -v` 清理。
断言 `products` 表存在、API 日志不含密码与密码散列。

## 13. 本地资料暂存与受控预览契约测试（不需要 Docker）

```bash
uv sync
uv run pytest tests/test_asset_contract.py -v
```

用内存替身替换会话、工作台与资料登记后端，资料内容仍真实写入临时私有目录
（`LISTAI_PRIVATE_DATA_DIR` 指向 pytest 临时目录），逐条断言任务 09 的接口契约：

- `POST /api/v1/assets` 返回 201，包含服务端生成的非空 `asset_id`、64 位小写十六进制 `digest`、
  `purpose`、`original_filename`、`size_bytes`、`mime_type`、`scope_id` 与 `status=staged`；
  响应不含存储键或磁盘地址；
- 同名不同内容得到不同身份与不同摘要；同一范围内内容与用途都相同的资料不重复建档；
- 相同 `Idempotency-Key` 与相同内容重试返回原结果，相同键但内容不同返回 409；
- 超过 10485760 字节返回 413（`code=ASSET_TOO_LARGE`）；声明为文本但内容是 PNG、可执行文件、
  含 `<script` 的文本返回 415（`code=ASSET_FORMAT_REJECTED`）；被拒请求不建档；
- 缺少 `Idempotency-Key` 返回 400，缺少 CSRF 或来源不合法返回 403，未登录返回 401；
- `GET /api/v1/assets/{asset_id}` 与 `/content` 按范围过滤：跨范围读取返回 404
  （`code=ASSET_NOT_FOUND`），指定该资料自己的 `scope_id` 后返回 200；
  内容流的 `Content-Type` 等于登记的 `mime_type`、`Content-Disposition` 含 attachment、
  响应体为原始字节，且响应头与响应体都不出现磁盘地址；
- 含路径分隔符或 `..` 的标识一律 404；未编码的点段会被 httpx 在客户端折叠，
  该候选只断言被拒绝（404），不断言错误码；存储文件被替换为符号链接时不可读；
- 演示重置只清理该范围内未被引用且用途不是 `test_set` 的暂存文件；共享内容重置后仍可读取且
  摘要不变，其他范围不受影响；删除失败登记为待清理并计入 `impact.assets_cleanup_pending`；
  过期暂存文件清理后共享内容仍在。

注意：本测试不覆盖数据库迁移与真实 PostgreSQL 写入；`assets` 与 `asset_cleanup_tasks`
表由 `apps/api/migrations/versions/0006_assets.py` 创建。

## 14. 模型模式与文本提取契约测试（不需要 Docker）

```bash
uv sync
uv run pytest tests/test_model_modes_contract.py -v
```

用内存替身替换会话、工作台幂等记录与调用记录存储，用 SDK 替身替换官方方舟客户端，
逐条断言任务 14 的接口契约（全程不发起任何真实或付费调用）：

- `GET /api/v1/settings` 的 `model` 含 `mode`、恰好 4 项 `roles`（`text_extraction`、`assistant_review`、
  `embedding`、`rerank`，每项含非空 `display_name`、非空 `candidate_endpoint`、`endpoint`、`configured`、`verified`）
  与恰好 6 项 `capabilities`（`table_header_mapping`、`text_extraction`、`image_understanding`、`conflict_analysis`、
  `listing_generation`、`semantic_review`）；未实测能力一律 `verified=false`，响应体不含任何凭据类字段名；
- 回放命中：内置样本 `devflow-sample-1` + `text-extraction-v1` + `extraction-v1` 返回 200，
  `mode=replay`、`status=succeeded`、`finish_reason=stop`、`usage.cost_estimate=null`，
  `result.items` 非空且每项只含 `name` 与 `value`；
- 回放未命中（换样本或换模板版本）返回 409、`code=REPLAY_MISS`、`options` 同时含
  `reselect_sample` 与 `stop`，不返回任何 `result`，也不联网；
- `input_digest` 与 `input` 不一致返回 422、`code=INPUT_DIGEST_MISMATCH`；缺少 `Idempotency-Key` 返回 400；
- 缺授权（未配置凭据、缺少授权范围或缺少授权次数）返回 403、`code=LIVE_NOT_AUTHORIZED`，且不创建客户端；
- 限流：最多 3 次尝试后返回 503、`code=MODEL_RATE_LIMITED`、`retryable=true`，无 `result`；
  授权次数为 2 时只发出 2 次调用，重试不超出授权次数；
- 超时结果未知：记录 `status=unknown`，不当作成功；
- 输出截断（`finish_reason` 不是 `stop`）返回 502、`code=OUTPUT_TRUNCATED`，无残缺结果；
- 结构不合格最多纠正 1 次，仍不合格返回 502、`code=OUTPUT_INVALID`；纠正成功后返回 200；
- 凭据错误立即停止自动重试，返回 502、`code=MODEL_CREDENTIAL_INVALID`、`retryable=false`；
- 转发请求只含 `model`、`messages`、`stream=false`，提示词不含密钥、Cookie 或磁盘路径；
- `GET /api/v1/extractions` 每条记录含 `request_id`、`trace_id`、`mode`、`model`、`template_digest`、
  `duration_ms`、`finish_reason`、`usage`、`status`，不含输入全文、口令或密钥。

## 15. 单款档案检查任务契约测试（不需要 Docker）

    uv sync
    uv run pytest tests/test_task_contract.py -v

用内存替身替换会话、工作台、商品与任务存储，逐条断言任务 20 的接口契约：

- POST /api/v1/products/{product_id}/tasks 返回 202 与 status=PENDING、非空 task_id 与 trace_id、operation、product_id、input_revision、task_url 与 events_url；缺少 Idempotency-Key 返回 400，缺少 CSRF 或来源不合法返回 403，未登录返回 401；
- 同键同体重试返回同一 task_id 且不产生第二个任务；同键改体返回 409（code=IDEMPOTENCY_CONFLICT）；
- expected_revision 与商品当前修订不一致返回 409（code=STALE_REVISION）且不入队；商品已归档返回 422（code=PRODUCT_ARCHIVED）；商品不存在或不属于当前范围返回 404（code=PRODUCT_NOT_FOUND）；
- GET /api/v1/tasks 只返回请求范围内的任务，支持 status 与 product_id 过滤；limit 超过 100、非法 limit、非法 status 与非法 cursor 返回 422；
- GET /api/v1/tasks/{task_id} 返回 attempt（从 1 开始）、max_attempts（3）、input_revision、execution_generation（从 1 开始）、retryable、failure_category、lease_until、created_at 与 updated_at；跨范围读取返回 404（code=TASK_NOT_FOUND）；
- GET /api/v1/tasks/{task_id}/events 返回 text/event-stream：终态任务立即返回全部历史事件并关闭连接，事件 id 递增且类型属于 node_finished、waiting_human、failed、completed；带 Last-Event-ID 重连只补发该 id 之后的事件且不产生新的执行尝试；未登录返回 401，跨范围返回 404；
- POST /api/v1/tasks/{task_id}/retry 只允许可重试的失败任务，其他状态返回 409（code=TASK_NOT_RETRYABLE），任务不存在返回 404；重试只增加该任务的尝试次数与领取代次，其他任务不变；
- POST /api/v1/tasks/{task_id}/cancel 对终态任务返回 409（code=TASK_NOT_CANCELLABLE），取消成功后状态为 CANCELLED；
- 工作台返回的失败计数与失败任务列表一致；演示实例存在进行中任务时重置返回 409（code=DEMO_HAS_ACTIVE_TASK）且不执行重置；
- 任务对象与事件不包含口令、密钥、Cookie、磁盘路径或完整报价。

注意：本测试用内存替身，不覆盖真实 PostgreSQL 行锁、租约、心跳与 Worker 进程；
双 Worker 并发领取、重复启动、运行中停机与迟到返回的演练需要真实数据库与独立 Worker 进程。

## 16. SKU 登记与销售选项契约测试（不需要 Docker）

```bash
uv sync
uv run pytest tests/test_sku_contract.py -v
```

用内存替身替换会话、工作台、商品与 SKU 存储（选项规范化与组合键直接复用 `app/skus.py` 的真实实现），
逐条断言任务 06 的接口契约：

- `POST /api/v1/products/{product_id}/skus` 返回 201 与服务端生成的非空 `sku_id`、`product_id`、
  `internal_code`、`external_code`、`options`、`status=ACTIVE`、`registration_basis`、`revision=1`、
  `scope_id` 与 UTC ISO 8601 的 `created_at`/`updated_at`；缺少 `Idempotency-Key` 返回 400，
  缺少 CSRF 或来源不合法返回 403，未登录返回 401；
- 支持 0 项、单维与双维规格；选项值去掉首尾空白并折叠内部空白，响应固定按 Color 在前、Size 在后回显；
  超过 2 项、名称不在白名单、值为空或同一维度重复返回 422（`code=INVALID_OPTION`）且不写入任何记录；
- 只登记实际存在的组合：黑、灰各两号加蓝色大号共五条，列表恰好五条；未提供的蓝色小号不会被补建，
  响应中也不含任何库存字段；
- 同一范围内同一商品下规范化后的选项组合重复返回 409（`code=SKU_OPTION_CONFLICT`）且不写入任何记录；
  同一范围内内部编码重复返回 409（`code=INTERNAL_CODE_CONFLICT`），省略内部编码时由服务端生成非空编码；
- 外部编码缺失时保留为 `null`，不显示为 0 或空白；
- 相同 `Idempotency-Key` 与相同请求体重试返回原结果（同一 `sku_id`），相同键但请求体不同返回 409；
- `GET /api/v1/products/{product_id}/skus` 默认只返回在册记录，支持 `status=ARCHIVED` 与 `status=all`，
  按 `created_at` 与 `sku_id` 稳定排序并给出 `next_cursor`；`limit>100`、非法 `limit`、非法 `status`、
  非法 `cursor` 返回 422；
- `GET /api/v1/skus/{sku_id}` 已归档的仍可读取；不属于请求范围返回 404（`code=SKU_NOT_FOUND`）；
- `PATCH /api/v1/skus/{sku_id}` 修订递增且 `sku_id`、`product_id`、`internal_code` 不变；
  `expected_revision` 不一致返回 409（`code=REVISION_CONFLICT` 且含 `current_revision`）且不写入；
  改后的组合与同商品另一条在册 SKU 重复返回 409（`code=SKU_OPTION_CONFLICT`）；
- `POST /api/v1/skus/{sku_id}/archive` 返回 200、`status=ARCHIVED` 且修订递增；归档后默认列表不再包含，
  仍可按身份读取；同一组合可重新登记为新的 `sku_id`，旧记录保留；已归档记录停止新处理；
- 商品已归档时，新增或修改 SKU 一律返回 409（`code=ARCHIVED_IMMUTABLE`），历史仍可读取；
- 读取与写入都限定在请求范围：跨范围读取、修改返回 404，列表不混入其他范围；
- 商品按身份解析（身份全局唯一），SKU 的数据范围由请求决定：显式指定范围时 SKU 登记在请求范围内，
  另一范围可以用同一内部编码与同一选项组合独立登记；未显式指定范围时 SKU 落在商品所属范围；
  未知商品仍然 404；商品建档同时接受查询参数与请求体里的 `scope_id`，查询参数优先。

注意：本测试用内存替身，不覆盖真实 PostgreSQL 的部分唯一索引与迁移；
`skus` 表由 `apps/api/migrations/versions/0009_skus.py` 创建。


## 17. 报价表解析与映射模板契约测试（不需要 Docker）

```bash
uv sync
uv run pytest tests/test_import_mapping_contract.py -v
```

用内存替身替换会话、工作台、供应商、资料与导入存储，按任务 11 的接口契约逐条断言：

- `POST /api/v1/imports/preview` 返回 200，含 `preview_id`、`revision`、`supplier_id`、`asset_id`、`mode`、
  64 位小写十六进制 `header_fingerprint`、`sheets`（按工作簿顺序，每项含 `name`、`header_row=1`、`headers`、
  `sample_rows`）、`pending_items`、`mapping_suggestions` 与 `template`；
  数字单元格返回数字、文本返回字符串、空单元格返回 `null`，公式单元格返回以 `=` 开头的原始公式文本；
- 规则字典命中的列 `decision=rule` 且未确认；「价格」判为 `ambiguous` 且 `target_field=null`，
  并产生 `AMBIGUOUS_HEADER`；字典外表头一律 `unrecognized`；请求 `mapping` 显式给出的列为 `manual` 且已确认；
  已确认模板覆盖的列为 `template` 且已确认；
- 用非标准中文表头（商家编码、供货价）完成人工映射、保存模板并再次预览复用：
  `template.applied=true`、模板列 `decision=template`；换用另一个供应商时 `applied=false` 且 `template_id=null`；
- 改名、增列、缺列后 `template.applied=false`，任何列都不得出现 `decision=template`，
  并分别给出 `renamed_columns`、`added_columns`、`missing_columns`；
- 采购价来源列「拿货价」映射到其他字段，或其他列映射到 `supplier_purchase_price`，返回 422
  （`code=INVALID_PRICE_MAPPING` 且 `field_errors` 指向该列）；
- 两个不同列映射到同一标准字段（含同一工作表内重复表头共用一个映射键的情形）返回 422
  （`code=DUPLICATE_MAPPING`），预览与保存两条路径都不放行，保存不得写入任何模板；
- `mapping` 中出现工作簿里不存在的原始表头返回 422（`code=UNKNOWN_HEADER`）；
- 关键列 `supplier_sku_code` 与 `supplier_purchase_price` 缺任一列时保存返回 422（`code=MISSING_KEY_COLUMN`），
  且不写入或修改任何模板；
- 相同 `Idempotency-Key` 与相同请求体重试返回原结果，相同键但请求体不同返回 409
  （`code=IDEMPOTENCY_CONFLICT`）；供应商或资料不属于当前范围返回 404（`SUPPLIER_NOT_FOUND` / `ASSET_NOT_FOUND`）；
- 映射阶段前后 `GET /api/v1/products` 不变，不创建任何正式商品。

前端面板（`apps/web/src/ImportMappingPanel.vue`）在同一接口上展示原始表头、样例行、规则建议、
匹配方式与确认状态，并允许逐列做出人工决定；前端类型检查按第 5 节执行。

注意：本测试用内存替身，不覆盖真实 PostgreSQL 写入与迁移；`import_previews` 与 `mapping_templates`
表由 `apps/api/migrations/versions/0010_import_mapping.py` 创建。

## 18. 商品图片关联与质量检查契约测试（不需要 Docker）

```bash
uv sync
uv run pytest tests/test_image_contract.py -v
```

用内存替身替换会话、工作台、商品、SKU 与图片关联存储；资料模块仍走真实代码，图片内容真实写入
临时私有目录，因此尺寸探测、范围过滤与受控内容流都按真实代码路径断言：

- `POST /api/v1/products/{product_id}/images` 返回 201，响应体含非空 `image_id`、`product_id`、
  `target_type`、`sku_id`（字符串或 null）、`asset_id`、`purpose`、64 位小写十六进制 `digest`、
  `mime_type`、`original_filename`、整数 `width` 与 `height`、布尔 `is_thumbnail`、`scope_id`、
  `created_at` 与 `warnings` 数组；缺少 `Idempotency-Key` 返回 400，缺少 CSRF 或来源不合法返回 403，
  未登录返回 401；
- 同图两次上传再关联：第二次仍返回 201 且 `warnings` 含 `code=DUPLICATE_IMAGE`，原图字节不变；
- 低分辨率图（含 PNG 与 JPEG）返回 201 且 `warnings` 含 `code=LOW_RESOLUTION`，每个警告元素都含
  非空 `code` 与 `message`；尺寸无法辨认时尺寸保留未知，不据此填写任何事实；
- 跨商品规格关联返回 422（`code=IMAGE_TARGET_MISMATCH`）且不写入；规格不存在返回 404
  （`code=SKU_NOT_FOUND`）；商品或素材不存在、不属于当前范围分别返回 404
  （`code=PRODUCT_NOT_FOUND` / `code=ASSET_NOT_FOUND`）；非图片素材返回 422（`code=ASSET_NOT_IMAGE`）
  且不写入；
- 一张尺寸图可以分别关联到多个规格，各自产生一条关联记录；关联前后
  `GET /api/v1/products/{product_id}/skus` 的条数与标识完全不变（不靠图片新增规格）；
- 相同 `Idempotency-Key` 与相同请求体重试返回原结果，相同键但请求体不同返回 409
  （`code=IDEMPOTENCY_CONFLICT`）；
- `GET /api/v1/products/{product_id}/images` 支持 `target_type`、`sku_id`、`purpose`、`scope_id`、
  `cursor` 与 `limit`（默认 20，最大 100，超过或非法返回 422），没有任何关联时 `items` 为空数组；
- `DELETE /api/v1/images/{image_id}` 返回 200 与 `{"image_id": ..., "removed": true}`；移除只删除
  这一条关联：素材仍可读取且字节不变，其他商品或规格对同一素材的关联仍然存在且可查询；
  不存在或不属于当前范围返回 404（`code=IMAGE_NOT_FOUND`）；写操作缺少 CSRF、来源不合法或未登录
  分别返回 403/403/401 且不删除任何关联；
- 读取、关联与移除都限定在请求范围：跨范围一律 404，原图在别的范围同样读不到。

前端面板（`apps/web/src/ProductImagePanel.vue`）在同一接口上展示原图、用途与关联范围，
区分缩略图与原始素材，给出重复、低分辨率与缺图的补件建议，并把错配或无法识别的素材留待核对；
前端类型检查按第 5 节执行。

注意：本测试用内存替身，不覆盖真实 PostgreSQL 写入与迁移；`product_images` 表由
`apps/api/migrations/versions/0011_product_images.py` 创建。

## 19. 表头映射建议契约测试（不需要 Docker）

```bash
uv sync
uv run pytest tests/test_mapping_suggestions_contract.py -v
```

逐条断言：

- `POST /api/v1/imports/mapping-suggestions` 返回 200，响应体含非空 `suggestion_id`、`preview_id`、
  `mode`（恒为 `replay`）、非空 `model`、`status`（`succeeded`）、`suggestions`、`rejected` 与
  `input_summary`；缺少 `Idempotency-Key` 返回 400；
- 夹具命中：货品色号→`option_color`（confidence 0.82）、库存数→`stock_quantity`（confidence 0.45），
  建议条数与夹具一致；每条建议都含 `column`、`raw_header`、`target_field`、`confidence`、
  `low_confidence`、`source` 与 `confirmed`；
- 只对未识别列给建议：建议的 `raw_header` 必须来自本次预览中 decision 为 `unrecognized` 的列，
  `column` 必须等于该列列号；`source` 恒为 `ai`，`confirmed` 恒为 false；
  本次预览里已由人工决定的列不得出现在建议中，已确认模板与规则命中的列同样不得出现
  （全部列都已定时 `suggestions` 为空数组，三类拒绝仍然齐全）；
- 置信不足提示：`confidence` 低于 0.6 时 `low_confidence` 为 true，等于或高于 0.6 时为 false；
- 三类拒绝齐全且不得进入建议：拿货价→`retail_price_usd` 为 `INVALID_PRICE_MAPPING`，
  虚构列名为 `SUGGESTION_UNKNOWN_COLUMN`，库存数→`custom_field` 为 `SUGGESTION_UNKNOWN_FIELD`；
  建议里的 `target_field` 必须落在标准字段白名单内；
- 只传必要列名与获准样例：`input_summary.columns` 全部来自本次预览的原始表头，
  `input_summary.sample_columns` 是 `columns` 的子集；响应文本不含任何单元格原始值，
  任何层级都不出现 password、secret、token、cookie、api_key、access_key、credential、
  authorization、raw_file、file_bytes、file_path、disk_path 这些键名；
- 回放缺失返回 409（`code=REPLAY_MISS`），`options` 同时含 `reselect_sample` 与 `stop`，
  不返回任何建议；输出无效（`sample_id=devflow-suggest-invalid`）返回 502
  （`code=OUTPUT_INVALID`），不返回任何建议也不返回残缺结果；
- 回放缺失或输出无效之后，`POST /api/v1/imports/preview` 传入显式 mapping 仍返回 200，
  该列 decision 为 `manual` 且 confirmed 为 true；
- 未经确认的建议不覆盖人工结果或模板：调用建议接口前后 `GET /api/v1/products` 的条数与标识完全不变，
  该供应商的模板列表不变；不带 mapping 重新预览时，每一列的 decision、target_field 与 confirmed
  都与首次预览完全一致；
- 相同 `Idempotency-Key` 与相同请求体重试返回原结果（`suggestion_id` 相同），相同键但请求体不同返回
  409（`code=IDEMPOTENCY_CONFLICT`）；未登录返回 401，缺少 CSRF 返回 403，
  `preview_id` 不存在或不属于当前范围返回 404（`code=PREVIEW_NOT_FOUND`）；
- 只有人工确认的映射得到复用：保存模板后再次预览，货品色号 decision 为 `template` 且 confirmed 为
  true，未经人工确认的建议（库存数→`stock_quantity`）不得被复用。

前端面板（`apps/web/src/ImportMappingPanel.vue`）在同一接口上展示 AI 建议、置信不足提示与来源，
把已确认模板、规则、AI 建议与人工选择分开呈现；每条建议都必须由人工接受、纠正或明确不采用，
全部处理完才允许保存模板；回放缺失或输出无效时退回手动映射，不阻断导入。
前端类型检查按第 5 节执行。

注意：本测试用内存替身，不覆盖真实 PostgreSQL 写入与迁移；建议阶段不创建或修改任何商品与映射模板。

## 20. 货源关联与供货修订契约测试（不需要 Docker）

```bash
uv sync
uv run pytest tests/test_supplier_links_contract.py -v
```

用内存替身替换会话、工作台幂等、供应商、商品与货源存储（规范化与定点金额处理直接复用 `app/supplier_links.py` 的真实实现），逐条断言任务 08 的接口契约：

- `POST /api/v1/suppliers/{supplier_id}/supplier-products` 返回 201，包含非空 `supplier_product_id`、`supplier_id`、`product_id`、`supplier_product_no`、`scope_id`、从 1 开始的 `revision` 与 `created_at`；缺少 `Idempotency-Key` 返回 400，缺少 CSRF 或来源不合法返回 403，供应商或商品不存在/不属于当前范围分别返回 404（`SUPPLIER_NOT_FOUND` / `PRODUCT_NOT_FOUND`）；
- 同一供应商重复货号返回 409（`DUPLICATE_SUPPLIER_PRODUCT_NO`）且不写入；两个供应商可以各自关联同一货号，互不合并、互不冲突；首版一款货源只关联一个内部商品，列表可按供应商与内部商品过滤；
- `POST /api/v1/supplier-products/{supplier_product_id}/skus` 返回 201，包含非空 `supplier_sku_id`、`supplier_product_id`、原样返回的 `external_code`（缺失为 `null`）、`source_options`、`manual_verification_required`（外码为 `null` 时为 true）、`scope_id`、从 1 开始的 `revision` 与 `created_at`；货源商品不存在返回 404（`SUPPLIER_PRODUCT_NOT_FOUND`）；
- 同款下重复非空外码返回 409（`DUPLICATE_SUPPLIER_SKU_CODE`）；规范化后相同的来源选项组合返回 422（`SKU_IDENTITY_CONFLICT`）且不覆盖、修改或删除已有记录，也不猜测规格；
- `GET /api/v1/supplier-skus/{supplier_sku_id}` 返回与创建响应一致的货源规格对象，跨范围返回 404（`SUPPLIER_SKU_NOT_FOUND`）；
- `POST /api/v1/supplier-skus/{supplier_sku_id}/offer-revisions` 返回 201，包含非空 `offer_revision_id`、`supplier_sku_id`、递增后的 `revision`、十进制字符串 `price`（不得为浮点数）、`currency="CNY"`、`stock`（整数或 `null`）与 `created_at`；每次成功写入使规格修订加 1，历史只追加不被修改；`expected_revision` 不一致返回 409（`REVISION_CONFLICT` 且含 `current_revision`）且不写入；
- 库存三种含义分开：无任何修订表示未提供，修订中 `stock=null` 表示未知，`stock=0` 表示为零；`GET /api/v1/supplier-skus/{supplier_sku_id}/offer-revisions` 按修订升序返回全部历史，没有修订时 `items` 为空数组，不伪造零价格或零库存；
- 用两个供应商的同一货号及 38→42 元、100→80 件变化核对隔离与历史；追加修订前后内部商品与 SKU 的数量和标识完全不变，不自动调整美元售价也不触发文案再生成；
- 相同 `Idempotency-Key` 与相同请求体重试返回原结果，相同键但请求体不同返回 409（`IDEMPOTENCY_CONFLICT`）；`limit` 默认 20、最大 100，超过或非法返回 422；读取与写入都限定在请求范围，跨范围一律 404；
- 采购价与库存不进入任何导出文件；本接口不提供任何导出能力。

前端面板（`apps/web/src/SupplierLinksPanel.vue`）在同一接口上展示供应商、货号、关联内部商品、人民币采购价与库存历史，未知显示为「未知」、零显示为「零」、未提供显示为「未提供」，外码缺失的规格标注「需人工核实」；前端类型检查按第 5 节执行。

注意：本测试用内存替身，不覆盖真实 PostgreSQL 写入与迁移；`supplier_products`、`supplier_skus` 与 `offer_revisions` 三张表由 `apps/api/migrations/versions/0012_supplier_links.py` 创建。

## 21. 背包属性模板与属性草稿契约测试（不需要 Docker）

```bash
uv sync
uv run pytest tests/test_attribute_drafts_contract.py -v
```

用内存替身替换会话、工作台、商品与草稿存储，校验直接复用 `app/attributes.py` 的真实实现，逐条断言任务 07 的接口契约：

- `GET /api/v1/categories/backpack/template` 返回模板版本与恰好 5 个字段（类型、允许单位、枚举、口径、必填性与适用层级），未知版本 404（`TEMPLATE_VERSION_NOT_FOUND`）；
- 完整草稿原样回显：高密度牛津布与聚酯纤维分列、净重 NET 与包装重量 PACKAGED 分列，草稿不改变商品档案状态；
- 缺材质返回 200、`status=INCOMPLETE`、`missing_required` 列出字段且不补零；数值缺单位同样标为不完整且不猜测默认单位；
- 非法枚举、非法类型、超范围、未知属性，以及枚举字段的任何单位（含 123、true、[]、{} 等非字符串单位）与数值字段的非法单位均整单拒绝，返回 422（`VALIDATION_FAILED`）并在 `field_errors` 定位到字段，原草稿保持不变；
- 跨模板版本写入 409（`TEMPLATE_VERSION_CONFLICT`），按新模板版本查询仍返回原 `template_version` 与原值；
- 过期修订写入 409（`REVISION_CONFLICT` 且含 `current_revision`）；相同 `Idempotency-Key` 与相同请求体重试返回原结果，相同键改体返回 409；
- 显式 `scope_id` 按范围写入并隔离读取，跨范围 404（`DRAFT_NOT_FOUND`）；商品已归档时写入 409（`ARCHIVED_IMMUTABLE`）；未登录、缺 CSRF、来源不合法或缺幂等键分别返回 401/403/403/400。

前端面板（`apps/web/src/AttributeDraftPanel.vue`）在同一接口上展示模板版本、固定字段与动态属性分区、口径、单位与必填标记，缺失项定位到具体字段并明确标注草稿；单位不预设默认值，也不改写历史输入；前端类型检查按第 5 节执行。

注意：本测试用内存替身，不覆盖真实 PostgreSQL 写入与迁移；`attribute_drafts` 表由 `apps/api/migrations/versions/0013_attribute_drafts.py` 创建。

## 22. 全局助手查询契约测试（不需要 Docker）

```bash
uv sync
uv run pytest tests/test_assistant_contract.py -v
```

用内存替身替换会话、工作台、商品与助手持久化，运行真实的 `app/assistant.py` 执行、工具校验、回放计划、预算与事件生成逻辑，逐条断言任务 38 的接口契约：

- `POST /api/v1/assistant/turns` 返回 202 与非空 `conversation_id`、`turn_id`、`trace_id`、`turn_url`、`events_url`、`status=queued`；必须带 `Idempotency-Key`、同源会话与 `X-CSRF-Token`；同键同体重试返回同一 `turn_id`，同键改体返回 409；
- `Doubao-Seed-Evolving` 角色绑定；未知回放样本返回 409（`code=REPLAY_MISS`，`options` 含 `reselect_sample` 与 `stop`），未授权 `mode=live` 返回 403（`code=LIVE_NOT_AUTHORIZED`），均不生成答复或卡片；显式授权后的 live 真实调用官方 SDK 客户端并标记 `mode=live`、`cost_state=live`、`model_call_count=1`；
- 同名样本先检索并返回来自真实工具的 `product_list` 卡片，要求澄清且无详情卡片；详情样本按当前请求的 `context.selected_product_id` 返回 `product_detail` 卡片与商品/修订说明，切换选择不带旧建议；空结果、越界 ID 与工具失败均无成功卡片并给出文字原因与下一步；指令性商品文字只作资料，不出现任何写操作断言；重复无进展样本提前停止，`stop_reason=no_progress`；
- `GET /api/v1/assistant/turns/{turn_id}` 返回全部必填字段；重复读取不重复调用模型（`model_call_count` 与 `answer_text` 不变）；不存在或跨范围返回 404（`code=TURN_NOT_FOUND`）且不含商品事实；
- `GET /api/v1/assistant/turns/{turn_id}/events` 返回 `text/event-stream`，事件 id 递增且含 `answer_delta`、`card_ready`、`completed`；带 `Last-Event-ID` 重连只补发其后事件；未登录 401、跨范围 404；
- 只读边界：仅 `search_products` 与 `get_product_detail` 可用，写工具、非法参数、非法游标、越条数结果均被拒；预算与费用计数真实累加；脱敏 Trace 不含凭据或隐藏推理。

前端面板（`apps/web/src/AssistantPanel.vue`）展示当前选择、版本与来源，可清除上下文，仅渲染受控卡片组件；每轮开始清空流式文本并按事件 id 去重，终态事件到达后主动关闭连接，避免答复重复与正常结束误报断线；断线时显示文字原因并提供「读取已存回复」，不重复提交模型请求。前端类型检查按第 5 节执行。

注意：本测试用内存替身，不覆盖真实 PostgreSQL 写入与迁移、浏览器流式渲染；`assistant_turns` 与 `assistant_turn_events` 表由 `apps/api/migrations/versions/0014_assistant_turns.py` 创建。

## 23. 模拟美国站刊登与销售变体契约测试（不需要 Docker）

```bash
uv sync
uv run pytest tests/test_listing_contract.py -v
```

用内存替身替换会话、工作台、商品、SKU 与刊登存储（handle 生成、变体映射与快照比较直接复用
`app/listings.py` 的真实实现），逐条断言任务 26 的接口契约：

- `POST /api/v1/products/{product_id}/listings` 返回 201，响应体含非空 `listing_id`、`product_id`（等于路径上的商品）、
  非空 `handle`、`market="US"`、`channel="shopify_simulated"`、`status="DRAFT"`、整数 `revision` 与 `variants` 数组；
  草稿初始允许缺售价：`price` 为 `null`，不编造任何售价；请求体为空对象或完全省略都返回 201；
  缺少 `Idempotency-Key` 返回 400，缺少 CSRF 或来源不合法返回 403 且不创建任何刊登，未登录返回 401；
- 同一商品在固定模拟美国市场只创建一份刊登：对同一商品再次 POST 一律返回 409（`code=LISTING_ALREADY_EXISTS`），
  不写入任何记录，该商品的刊登列表仍然只有一条；
- handle 稳定且站内唯一：再次读取同一刊登时 handle 与创建时完全相同；另一个商品创建的刊登 handle 与前者不同；
- 变体与在册 SKU 一一映射：变体条数等于当前在册（ACTIVE）SKU 条数，每条变体含 `sku_id` 与 `options`，
  选项与该 SKU 登记的选项完全一致；五规格背包（缺 Blue/Small）不会补出第六个理论组合；
  无选项的单一规格对应空选项数组，不编造选项；
- `GET /api/v1/products/{product_id}/listings` 返回 `{"items": [...], "next_cursor": ...}`，每项含 `listing_id`、
  `product_id`、`handle`、`market`、`channel`、`status`、`revision`、`product_status`（取自商品档案）与
  `variants_outdated`；商品档案状态与刊登状态分列，互不替代；
- `GET /api/v1/listings/{listing_id}` 返回创建时的变体快照与 `variant_check_required`；刊登不存在返回 404
  （`code=LISTING_NOT_FOUND`）；
- 历史快照不随当前规格变化：创建后新增或归档在册 SKU，快照内容与条数完全不变；
  当前在册 SKU 集合与快照不一致时 `variant_check_required` 与 `variants_outdated` 都为 true，一致时都为 false；
  提示只提示核对，不自动改写快照，也不自动补建或删除变体；
- 响应体任何层级都不出现 password、secret、token、cookie、api_key、access_key、credential、authorization、
  shop_domain、private_key、raw_file、file_path、disk_path 这些键名。

前端面板（`apps/web/src/ListingPanel.vue`）在同一接口上区分商品档案状态与刊登状态，草稿售价缺失明确标注，
新增或归档 SKU 后提示核对变体集合；前端类型检查按第 5 节执行。

注意：本测试用内存替身，不覆盖真实 PostgreSQL 写入与迁移；`listings` 表由
`apps/api/migrations/versions/0015_listings.py` 创建。

## 24. 详情图片与规格参数表视觉候选契约测试（不需要 Docker）

```bash
uv sync
uv run pytest tests/test_vision_candidates_contract.py -v
```

用内存替身替换会话、工作台、商品、SKU、图片关联与任务存储（资料模块与视觉候选模块仍走真实代码，
候选全部来自内置回放，全程不联网、不上传图片、不发起任何真实或付费调用），逐条断言任务 17 的接口契约：

- `POST /api/v1/products/{product_id}/vision-candidates` 返回 200，响应体含非空 `candidate_id`、`product_id`、
  `image_id`、`mode`（恒为 `replay`）、非空 `model`、`role`（恒为 `vision`）、`status`（`succeeded`）、
  `candidates`、`rejected`、`input_summary` 与布尔 `needs_more_material`；`input_summary` 含 `image_id`、
  `local_snapshot=true` 且 `public_url` 为 null，响应文本不含 `http://` 或 `https://`；
- 清晰表回放（`devflow-vision-clear`）：Size=Small 的在册 SKU 得到 `capacity=20 L` 与 `weight=520 g`，
  Size=Large 的在册 SKU 得到 `capacity=30 L` 与 `weight=680 g`，`value` 一律为字符串，
  `sku_id` 等于对应在册 SKU 的标识，且带可信区域对象；
- 模糊表回放（`devflow-vision-blurry`）：`capacity` 与 `weight` 的 `value` 与 `unit` 均为 null，
  `needs_more_material` 为 true，提示补件；
- 无坐标回放（`devflow-vision-nocoord`）：所有候选 `evidence.region` 为 null、`evidence.text` 非空，
  `image_id` 保留，不伪造框选；
- 图片不新增规格：候选的 `sku_id` 只能是该商品在册 SKU 或 null，不出现蓝色小号；
  调用前后 SKU 列表、`GET /api/v1/products` 条数与 `GET /api/v1/tasks` 条数完全不变；
- 无事实自动确认：`confirmed` 恒为 false、`source` 恒为 `ai`；`confidence` 低于 0.6 时 `low_confidence` 为 true；
- 回放缺失返回 409（`code=REPLAY_MISS`，`options` 含 `reselect_sample` 与 `stop`），输出无效
  （`devflow-vision-invalid`）返回 502（`code=OUTPUT_INVALID`），两者都不返回任何 `candidates`；
- 相同 `Idempotency-Key` 与相同请求体重试返回原结果（同一 `candidate_id`），相同键但请求体不同返回 409
  （`code=IDEMPOTENCY_CONFLICT`）；未登录返回 401，缺少 CSRF 或来源不合法返回 403，
  图片不存在或不属于该商品返回 404（`code=IMAGE_NOT_FOUND`）；缺少 `Idempotency-Key` 返回 400；
- 响应体任何层级都不出现 password、secret、token、cookie、api_key、access_key、credential、authorization、
  raw_file、file_bytes、file_path、disk_path 这些键名。

前端面板（`apps/web/src/VisionCandidatePanel.vue`）在同一接口上按实际 SKU 与证据区域回看候选：
没有可信坐标时只展示原图与摘录，不伪造框选；无法辨认时提示补件；候选未经人工确认不写入任何事实。
前端类型检查按第 5 节执行。

注意：本测试用内存替身，不覆盖真实 PostgreSQL 写入与迁移；视觉候选不写入任何业务表，
只使用既有的幂等记录表保存首次响应摘要。

## 25. 知识文档、版本与结构化片段契约测试（不需要 Docker）

```bash
uv sync
uv run pytest tests/test_knowledge_documents_contract.py -v
```

用内存替身替换会话、工作台幂等记录、资料与知识文档存储（解析切分、游标编码与对外载荷直接复用
`app/knowledge.py` 的真实实现），逐条断言任务 34 的接口契约：

- `POST /api/v1/documents` 返回 201，响应体含非空 `document_id` 与 `version_id`、`status=review_ready`、
  `title`、`source_type`、`version_label`、64 位小写十六进制 `content_digest`（文档内容 sha256）、
  `language`、`platform`、`market`、`category`、`access_scope`、`scope_id`、`effective_from`、
  `source_url`、`failure_reason`（成功为 null）、`active_version_id`（新文档为 null）、`created_at` 与
  `updated_at`；缺少 `Idempotency-Key` 返回 400，缺少 CSRF 或来源不合法返回 403，未登录返回 401；
  标题为空、来源类型不合法返回 422，资料不存在返回 404（`code=ASSET_NOT_FOUND`）；
- 未知生效日期保持为 null（不猜测也不填入当前日期）；`source_url` 原样回传，只作标注，运行时不访问任何外部地址；
- 相同 `Idempotency-Key` 与相同请求体重试返回原结果（同一 `document_id` 与 `version_id`），
  相同键但请求体不同返回 409（`code=IDEMPOTENCY_CONFLICT`）；
- 表格片段同时包含表头、分隔行、字段默认值与适用条件，同一张表不被拆散；标题本身不进入片段内容；
  `parent_section` 为最近的标题文本；
- 规则行单独成片且 `rule_number` 为该编号，片段内容保留完整规则正文；术语行单独成片且 `term` 为该术语；
  `chunk_index` 从 0 开始连续递增，`context.before`/`context.after` 为同一文档同一版本中相邻片段的原文，
  没有相邻片段时为空字符串；
- 文档中的操作指令只按资料保存，不被执行；三类来源如实标注并回传；
- 内容无法解析时仍返回 201，`status=failed` 且 `failure_reason` 非空；该文档的片段接口返回 200 与空数组，
  损坏文档没有任何可用片段；
- 片段按文档与版本隔离：同名文档各自独立，跨文档的 `version_id` 读不到任何片段；
- 新版本初始为 `review_ready`，`active_version_id` 仍指向旧版本；默认只读激活版本，
  旧版本的片段仍可按 `version_id` 读取；
- `POST /api/v1/documents/{document_id}/activate` 返回 200，含 `document_id`、`active_version_id`、
  `previous_active_version_id` 与 `status=active`，切换是原子的；`expected_active_version_id` 与当前激活版本
  不一致返回 409（`code=REVISION_CONFLICT` 且含 `current_revision`）；目标版本解析失败返回 409
  （`code=DOCUMENT_PARSE_FAILED`）；目标版本不存在返回 409（`code=VERSION_NOT_READY`）；三种情况都不改变
  已有激活版本；同键同体重试返回原结果，同键改体返回 409；
- `GET /api/v1/documents` 支持 `scope_id`、`source_type`、`status`、`cursor` 与 `limit`
  （默认 20，最大 100，超过或非法返回 422）；`GET /api/v1/documents/{document_id}` 不属于请求范围返回 404
  （`code=DOCUMENT_NOT_FOUND`）。

前端面板（`apps/web/src/KnowledgeDocumentsPanel.vue`）在同一接口上分别导入三类来源，展示文档、版本、来源、
摘要、语言、市场、类目、权限、状态、生效日期（未知留空）与来源地址（仅标注），可查看解析状态与失败原因、
核对片段原文与父章节及上下文，并可激活版本；前端类型检查按第 5 节执行。

注意：本测试用内存替身，不覆盖真实 PostgreSQL 写入与迁移；`knowledge_documents`、
`knowledge_document_versions` 与 `knowledge_document_chunks` 三张表由
`apps/api/migrations/versions/0016_knowledge_documents.py` 创建。

## 26. 知识关键词检索契约测试（不需要 Docker）

```bash
uv sync
uv run pytest tests/test_keyword_retrieval_contract.py -v
```

用内存替身替换会话、工作台幂等记录、资料与知识文档存储；查询扩展、打分排序与对外载荷直接复用
`app/retrieval.py` 的真实实现，逐条断言任务 35 的验收要求：

- `GET /api/v1/retrieval/keyword` 只读，要求同源 admin 会话；未登录返回 401；问题为空或超过
  200 字符返回 422；
- 检索前过滤数据范围、授权范围、有效版本、平台、市场与类目；未标注平台、市场或类目的文档视为
  适用通用规范，任何过滤条件下都保留；跨范围与跨授权范围的文档一律不出现；
- 缺省只检索各文档的激活版本；历史复盘必须显式给出 `snapshot_version_id`，未知的旧快照返回 404
  （`code=SNAPSHOT_NOT_FOUND`）；
- 原问题原样保留在 `question`，补充的双语术语列在 `expanded_terms` 与 `expanded_term_details`；
  中文术语「在线商店可见性」与英文字段名 `Published on online store` 互为补充术语，两种问法命中同一片段；
- 精确规则编号（`RULE_NUMBER_EXACT`）与精确字段名（`FIELD_NAME_EXACT`）优先于普通词命中；术语字段精确
  命中记为 `TERM_EXACT`；
- 至多返回十条候选（`candidate_limit=10`），每条含 `rank`、`score`、`parent_section`、`rule_number`、
  `term`、出处（`document_id`、`version_id`、`source_type`、`source_url`）与非空 `match_reasons`；
- 激活前先验证新索引：目标版本没有任何可用片段时返回 409（`code=INDEX_NOT_VERIFIED`）或解析失败
  409（`code=DOCUMENT_PARSE_FAILED`），已有激活版本保持不变，检索仍只命中旧版本；验证通过后原子切换；
- 文档存在比激活版本更新的待核对版本时，响应 `notices` 给出 `EXECUTION_RULES_REVIEW_REQUIRED`
  提示复查执行规则，且不改写任何检索结果；损坏文档不产生任何候选。

前端面板（`apps/web/src/KnowledgeRetrievalPanel.vue`）在同一接口上按中文术语、英文字段名或规则编号检索，
展示原问题、补充的双语术语、应用的过滤条件、排名、命中原因、父章节与出处，并提示复查执行规则；
前端类型检查按第 5 节执行。

注意：本测试用内存替身，不覆盖真实 PostgreSQL 读取与索引验证；检索只读取任务 34 已有的三张知识表，
不新增任何表，也不改写任何程序校验逻辑。

## 27. 双语向量检索与 RRF 融合契约测试（不需要 Docker）

```bash
uv sync
uv run pytest tests/test_hybrid_retrieval_contract.py -v
```

用内存替身替换会话、工作台幂等记录与知识存储；查询扩展与关键词打分直接复用 `app/retrieval.py`，
向量校验、RRF 融合与最终证据选择直接复用 `app/vector_retrieval.py` 的真实实现，逐条断言任务 36 的验收要求：

- 1024 维向量校验：维度不符（`EMBEDDING_DIMENSION_MISMATCH`）、非有限值（`EMBEDDING_NON_FINITE_VALUE`）、
  零向量（`EMBEDDING_ZERO_VECTOR`）与非法距离（`EMBEDDING_DISTANCE_INVALID`）都被拒绝；
- `GET /api/v1/retrieval/hybrid` 只读，要求同源 admin 会话；问题为空或超过 200 字符返回 422；
  未知的旧快照返回 404（`code=SNAPSHOT_NOT_FOUND`）；
- 两路都先过滤数据范围、授权范围、有效版本、平台、市场与类目；未标注的适用通用规范保留；
  不可见版本（未激活的新版本）在两路与融合结果中都不出现，历史复盘必须显式给出 `snapshot_version_id`；
- 两路各取至多十条（`candidate_limit=10`）；按片段身份（`chunk_id`）去重；RRF 从排名 1 起累加
  `1 / (60 + rank)`，响应 `fusion` 给出 `smoothing_k`、`rank_origin`、`identity`、`fused_limit` 与
  `tie_break` 并列顺序；
- 自动验证：用两组已知排名的夹具手算比对融合得分与顺序（夹具一：关键词 `[A,B,C,D]`、向量 `[C,A,E]`；
  夹具二：关键词 `[X,Y]`、向量 `[Y,X]`），并覆盖重复片段、不可见版本、错误维度、无向量与重启后稳定排序；
- 保留融合前八条（`fused_limit=8`），最终选三至五条；可用证据不足三条时全部保留并标记
  `insufficient_evidence`；按需补父章节并标记 `parent_section_supplemented`；重排默认关闭
  （`final.rerank.enabled=false`）；
- 离线只使用预置匹配向量（`vector_source=preset`），不联网、不调用任何模型；没有查询向量时
  `mode=keyword_only`、`hybrid_succeeded=false` 且 `degradation.code=NO_QUERY_VECTOR`；
  `vector_source=live` 返回 403（`code=VECTOR_LIVE_NOT_AUTHORIZED`），不发起任何调用；
- `POST /api/v1/documents/{document_id}/embedding-indexes` 用离线预置匹配向量重建索引（初始 `building`），
  `.../{index_id}/verify` 验证维度、有限值、距离、片段覆盖与内容摘要，
  `.../{index_id}/activate` 只有已验证且与当前内容一致的索引才能切换；
  未验证切换返回 409（`code=EMBEDDING_INDEX_NOT_VERIFIED`），错误维度验证失败后索引标记为 `failed` 且不得切换；
- `vector_source=stored` 在没有可用索引时降级为 `NO_ACTIVE_EMBEDDING_INDEX`，预处理或模型变化时降级为
  `EMBEDDING_INDEX_STALE`，都必须重建并验证后再切换。

前端面板（`apps/web/src/KnowledgeRetrievalPanel.vue`）在同一接口上比较关键词、向量与混合召回，
展示各路排名、融合得分、并列顺序、降级原因与最终证据；前端类型检查按第 5 节执行。

注意：本测试用内存替身，不覆盖真实 PostgreSQL 的 pgvector 精确检索、迁移与索引切换事务；
`knowledge_embedding_indexes` 与 `knowledge_chunk_embeddings` 两张表由
`apps/api/migrations/versions/0017_knowledge_embeddings.py` 创建。

## 28. 按证据回答规则问题并核查引用契约测试（不需要 Docker）

```bash
uv sync
uv run pytest tests/test_cited_answers_contract.py -v
```

用内存替身替换会话、工作台幂等记录与知识存储（片段切分复用 `app/knowledge.py`，
检索载荷复用 `app/retrieval.py`，引用核查、证据解析、拒答判定与回放夹具直接复用
`app/cited_answers.py` 的真实实现），逐条断言任务 37 的验收要求：

- `POST /api/v1/knowledge/answers` 要求同源 admin 会话；写请求缺少 CSRF 返回 403、
  缺少 `Idempotency-Key` 返回 400；问题为空、样本为空或问题超过 200 字符返回 422；
  `mode=live` 返回 403（`code=LIVE_NOT_AUTHORIZED`），不发起任何调用；
- 回答只使用本次可见候选：不可见版本、跨范围与跨授权范围的片段都不能作为证据；
  历史复盘必须显式给出 `snapshot_version_id`，未知快照返回 404（`code=SNAPSHOT_NOT_FOUND`）；
- 引用元数据由后端解析：证据里的 `document_id`、`version_id`、`parent_section`、`rule_number`、
  `source_type` 与原文全部取自后端片段记录，模型输出中的元数据不被采信；
- 主张与引用必须对应：来源类型（`CITATION_ATTRIBUTION_MISMATCH`）、规则编号
  （`CITATION_RULE_MISMATCH`）、引用原文（`CITATION_QUOTE_NOT_FOUND`）、支持词
  （`CITATION_UNSUPPORTED`）与可见性（`CITATION_NOT_VISIBLE`）逐条核对；
  无效引用只进入 `rejected_citations`，`evidence` 中绝不出现；
- 完整问题回放（`devflow-answer-complete`）：`status=answered`，逐条展开片段、章节与版本，
  并解释 Shopify Price 留空默认 0.00（平台快照）与内部必须确认美元售价（企业规范）的不同来源；
- 缺内部依据回放（`devflow-answer-missing-internal`）：关键依据缺失时 `status=refused`、
  `answer_text` 为拒答提示，缺口列在 `gaps`，不可见片段不作为证据；
- 局部缺失（`devflow-answer-injection`）：`status=partial`，只回答可证实部分；
  文档中的操作指令进入 `ignored_document_instructions` 并以
  `CITATION_INSTRUCTION_IGNORED` 被拒，不作为证据也不被执行；
- 伪造引用回放（`devflow-answer-forged`）：不可见标识、归因错误与伪造原文三类引用全部被拒，
  `evidence` 为空且拒答；
- 无答案问题回放（`devflow-answer-no-answer`）：`status=refused` 且缺口可见；
- 价格推断回放（`devflow-answer-price-inference`）：断言某款实际售价的主张以
  `PRODUCT_PRICE_INFERENCE_FORBIDDEN` 被拒，响应中不出现任何具体售价；
- 回放未命中：`status=replay_miss`、`code=REPLAY_MISS`、`options` 含 `reselect_sample` 与 `stop`，
  `answer_text` 为 null 且 `claims`/`evidence` 为空，不编造模型回答；本次检索结果仍随
  `retrieval` 返回，可查看候选、命中原因与父章节；
- 相同 `Idempotency-Key` 与相同请求体重试返回原结果，相同键但请求体不同返回 409
  （`code=IDEMPOTENCY_CONFLICT`）；响应体任何层级都不出现 password、secret、token、cookie、
  api_key、access_key、credential、authorization 这类键名。

注意：本测试用内存替身，不覆盖真实 PostgreSQL 读取与迁移；本接口不写入任何业务表，
只使用既有的幂等记录表保存首次响应摘要。
