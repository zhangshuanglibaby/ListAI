-- ListAI 本地数据库首次初始化脚本。
-- 仅在 PostgreSQL 数据卷为空时执行；后续结构变更由 Alembic 迁移管理。
CREATE EXTENSION IF NOT EXISTS vector;
