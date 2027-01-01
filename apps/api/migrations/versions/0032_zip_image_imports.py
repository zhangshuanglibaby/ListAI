"""zip image import (batch link local images by supplier product number)

Revision ID: 0032_zip_image_imports
Revises: 0031_local_tracing
Create Date: 2027-01-01

"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op

revision: str = "0032_zip_image_imports"
down_revision: Union[str, None] = "0031_local_tracing"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# 与 app/zip_image_import.py 的按需补建语句保持一致；使用 IF NOT EXISTS，
# 保证应用先于迁移创建表后，迁移仍可重复执行。
#
# 这张表只承载「一次导入运行」本身，不承载任何业务决定：
# - 只登记运行范围、状态、修订、归档摘要、上下文摘要与匹配清单；
# - 不写 products / skus / supplier_products / supplier_skus / product_images /
#   assets / listing_* / claim_review_records / evidence_* / draft_csv_exports /
#   export_download_records；图片关联仍只经商品图片模块的公开入口建立；
# - plan_json 里的 staged 段是「本次暂存范围」标识：取消与失败只回收其中
#   本次新建、仍未被引用且仍是暂存状态的内容；
# - 状态取值刻意不含任何业务确认语义，避免与事实确认、审批或导出放行混淆。
UPGRADE_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS zip_image_import_runs (
        run_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        supplier_id TEXT,
        status TEXT NOT NULL
            CHECK (status IN ('previewed', 'applied', 'cancelled', 'failed')),
        revision INTEGER NOT NULL DEFAULT 1 CHECK (revision >= 1),
        archive_digest TEXT NOT NULL,
        context_digest TEXT NOT NULL,
        plan_json TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_zip_image_import_runs_scope "
    "ON zip_image_import_runs (scope_id, created_at, run_id)",
)


DOWNGRADE_STATEMENTS = (
    "DROP INDEX IF EXISTS ix_zip_image_import_runs_scope",
    "DROP TABLE IF EXISTS zip_image_import_runs",
)


def upgrade() -> None:
    for statement in UPGRADE_STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE_STATEMENTS:
        op.execute(statement)
