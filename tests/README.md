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

## 3. 前端类型检查

```bash
pnpm install
pnpm --filter @listai/web typecheck
```

## 4. 运行全部测试

```bash
uv run pytest tests -v
```
