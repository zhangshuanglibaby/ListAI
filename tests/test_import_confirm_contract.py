"""五步商品导入的预检与确认契约测试（不需要 Docker）。

用内存替身替换会话、工作台、供应商、导入、商品、SKU、货源、图片、资料与任务存储，
按任务 12 的验收条件逐条断言：

- 预检按货号分组报价行、图片与说明，列出新增、疑似重复、变更、缺货号与未匹配项；
- 预检不创建任何商品；更换文件、映射或上下文使旧预检失效；
- 确认只纳入明确选择且身份已核实的完整款式，逐款原子保存；
- 演示实例提供 A 五规格重量争议与 B 资料完整的本地样例入口，重置限定所选实例；
- A 只有五条规格，缺外码的明确规格仍可入库。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Iterator

import pytest
from fastapi.testclient import TestClient

import app.assets as assets_module
import app.demo_samples as demo_samples
import app.import_confirm as confirm_module
import app.imports as imports_module
import app.main as main
import app.product_images as images_module
import app.products as products_module
import app.security as security_module
import app.skus as skus_module
import app.supplier_links as links_module
import app.suppliers as suppliers_module
import app.tasks as tasks_module
import app.workspace as workspace_module
from app.sessions import SessionRecord

ADMIN_USERNAME = "admin"
ADMIN_PASSWORD = "correct-horse-battery-staple"
ADMIN_SALT = "0f1e2d3c4b5a69788796a5b4c3d2e1f0"
ALLOWED_ORIGIN = "http://127.0.0.1:5173"
ADMIN_PASSWORD_HASH = hashlib.pbkdf2_hmac(
    "sha256",
    ADMIN_PASSWORD.encode("utf-8"),
    ADMIN_SALT.encode("utf-8"),
    security_module.PBKDF2_ITERATIONS,
).hex()

SESSION_PATH = "/api/v1/session"
PREVIEW_PATH = "/api/v1/imports/preview"
PRODUCTS_PATH = "/api/v1/products"
DEMOS_PATH = "/api/v1/demos"
NORMAL_SCOPE_ID = "normal"

XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
TEXT_MIME = "text/plain"
PNG_MIME = "image/png"


# --- 内存替身 ---------------------------------------------------------


class FakeSessionStore:
    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}

    def create_session(self, token_digest: str, username: str, ttl_seconds: int):
        record = SessionRecord(
            token_digest=token_digest,
            username=username,
            expires_at=datetime.now(timezone.utc) + timedelta(seconds=ttl_seconds),
        )
        self.rows[token_digest] = {"record": record, "revoked": False}
        return record

    def load_session(self, token_digest: str):
        row = self.rows.get(token_digest)
        if row is None or row["revoked"]:
            return None
        if row["record"].expires_at <= datetime.now(timezone.utc):
            return None
        return row["record"]

    def revoke_session(self, token_digest: str) -> bool:
        row = self.rows.get(token_digest)
        if row is None or row["revoked"]:
            return False
        row["revoked"] = True
        return True


class FakeWorkspace:
    WorkspaceStoreError = workspace_module.WorkspaceStoreError

    def __init__(self) -> None:
        self.demos: dict[str, dict[str, str]] = {}
        self.samples: dict[str, list[str]] = {}
        self.records: dict[tuple[str, str], dict[str, Any]] = {}
        self.reset_calls: list[str] = []
        self._counter = 0

    def modules_payload(self) -> list[dict[str, Any]]:
        return workspace_module.modules_payload()

    def resolve_scope(self, scope_id: str | None):
        candidate = (scope_id or "").strip()
        if not candidate or candidate == NORMAL_SCOPE_ID:
            return workspace_module.normal_scope()
        for demo in self.demos.values():
            if demo["scope_id"] == candidate:
                return workspace_module.ScopeRecord(
                    scope_id=demo["scope_id"],
                    kind=workspace_module.DEMO_SCOPE_KIND,
                    name=demo["name"],
                    demo_id=demo["demo_id"],
                )
        return None

    def get_demo(self, demo_id: str):
        demo = self.demos.get((demo_id or "").strip())
        if demo is None:
            return None
        return workspace_module.ScopeRecord(
            scope_id=demo["scope_id"],
            kind=workspace_module.DEMO_SCOPE_KIND,
            name=demo["name"],
            demo_id=demo["demo_id"],
        )

    def list_scopes(self):
        demos = [
            workspace_module.ScopeRecord(
                scope_id=demo["scope_id"],
                kind=workspace_module.DEMO_SCOPE_KIND,
                name=demo["name"],
                demo_id=demo["demo_id"],
            )
            for demo in self.demos.values()
        ]
        return [workspace_module.normal_scope(), *demos]

    def create_demo(self, name: str):
        self._counter += 1
        demo_id = f"demo-{self._counter:04d}"
        scope_id = f"scope-{self._counter:04d}"
        files = tuple(workspace_module.SAMPLE_FILE_NAMES)
        self.demos[demo_id] = {"demo_id": demo_id, "scope_id": scope_id, "name": name}
        self.samples[scope_id] = list(files)
        return workspace_module.DemoRecord(
            demo_id=demo_id, scope_id=scope_id, name=name, files=files
        )

    def list_samples(self, scope_id: str) -> list[str]:
        if (scope_id or "").strip() == NORMAL_SCOPE_ID:
            return []
        return list(self.samples.get(scope_id, []))

    def count_scope_data(self, scope_id: str) -> dict[str, int]:
        impact = {item: 0 for item in workspace_module.IMPACT_FIELDS}
        if (scope_id or "").strip() == NORMAL_SCOPE_ID:
            return impact
        impact["sample_files"] = len(self.samples.get(scope_id, []))
        return impact

    def reset_scope(self, scope_id: str) -> dict[str, int]:
        candidate = (scope_id or "").strip()
        if not candidate or candidate == NORMAL_SCOPE_ID:
            raise ValueError("normal scope cannot be reset")
        impact = self.count_scope_data(candidate)
        self.samples[candidate] = []
        self.reset_calls.append(candidate)
        return impact

    def load_idempotency(self, namespace: str, idem_key: str):
        row = self.records.get((namespace, idem_key))
        if row is None:
            return None
        return workspace_module.IdempotencyRecord(
            fingerprint=row["fingerprint"],
            status_code=row["status_code"],
            body=json.loads(row["body"]),
        )

    def save_idempotency(
        self, namespace: str, idem_key: str, fingerprint: str, status_code: int, body
    ):
        key = (namespace, idem_key)
        if key not in self.records:
            self.records[key] = {
                "fingerprint": fingerprint,
                "status_code": status_code,
                "body": json.dumps(body, ensure_ascii=False, sort_keys=True),
            }
        return self.load_idempotency(namespace, idem_key)


class FakeSuppliers:
    SupplierStoreError = suppliers_module.SupplierStoreError

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], Any] = {}
        self._counter = 0

    def create_supplier(self, scope_id: str, name: str, description: str | None = None):
        self._counter += 1
        supplier_id = f"sup-{self._counter:04d}"
        now = datetime.now(timezone.utc)
        record = suppliers_module.SupplierRecord(
            supplier_id=supplier_id,
            scope_id=scope_id,
            name=name,
            description=description,
            status=suppliers_module.ACTIVE_STATUS,
            revision=1,
            created_at=now,
            updated_at=now,
        )
        self.rows[(scope_id, supplier_id)] = record
        return record

    def get_supplier(self, scope_id: str, supplier_id: str):
        return self.rows.get((scope_id, (supplier_id or "").strip()))

    def list_suppliers(self, scope_id, status, query, cursor, limit):
        items = [
            record
            for (row_scope, _), record in self.rows.items()
            if row_scope == scope_id
        ]
        return items[: int(limit)], None


class FakeImports:
    """导入预览与模板的内存后端（按 imports.use_backend 替换）。"""

    ImportStoreError = imports_module.ImportStoreError
    InvalidCursorError = imports_module.InvalidCursorError

    def __init__(self) -> None:
        self.previews: dict[tuple[str, str], Any] = {}
        self.templates: list[Any] = []

    def next_preview_revision(self, scope_id, supplier_id, asset_id) -> int:
        return (
            sum(
                1
                for record in self.previews.values()
                if record.scope_id == scope_id
                and record.supplier_id == supplier_id
                and record.asset_id == asset_id
            )
            + 1
        )

    def insert_preview(self, record):
        self.previews[(record.scope_id, record.preview_id)] = record
        return record

    def get_preview(self, scope_id: str, preview_id: str):
        return self.previews.get((scope_id, (preview_id or "").strip()))

    def latest_template(self, scope_id, supplier_id, header_fingerprint):
        matches = [
            record
            for record in self.templates
            if record.scope_id == scope_id
            and record.supplier_id == supplier_id
            and record.header_fingerprint == header_fingerprint
        ]
        return max(matches, key=lambda item: item.version) if matches else None

    def latest_template_for_supplier(self, scope_id, supplier_id):
        matches = [
            record
            for record in self.templates
            if record.scope_id == scope_id and record.supplier_id == supplier_id
        ]
        return matches[-1] if matches else None

    def templates_for_fingerprint(self, scope_id, supplier_id, header_fingerprint):
        return [
            record
            for record in self.templates
            if record.scope_id == scope_id
            and record.supplier_id == supplier_id
            and record.header_fingerprint == header_fingerprint
        ]

    def next_template_version(self, scope_id, supplier_id, header_fingerprint) -> int:
        return (
            len(self.templates_for_fingerprint(scope_id, supplier_id, header_fingerprint))
            + 1
        )

    def insert_template(self, record):
        self.templates.append(record)
        return record

    def list_templates(self, scope_id, supplier_id, header_fingerprint, cursor, limit):
        return [], None


class FakeProducts:
    ProductStoreError = products_module.ProductStoreError
    DuplicateInternalCodeError = products_module.DuplicateInternalCodeError
    MAX_NAME_LENGTH = products_module.MAX_NAME_LENGTH
    MAX_INTERNAL_CODE_LENGTH = products_module.MAX_INTERNAL_CODE_LENGTH
    DEFAULT_LIMIT = 20
    MAX_LIMIT = 100

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], Any] = {}
        self._counter = 0
        self.fail_on_code: str | None = None

    def create_product(self, scope_id: str, name: str, internal_code: str):
        if self.fail_on_code and internal_code == self.fail_on_code:
            raise RuntimeError("injected product write failure")
        for (row_scope, code) in self.rows:
            if row_scope == scope_id and code == internal_code:
                raise products_module.DuplicateInternalCodeError(internal_code)
        self._counter += 1
        product_id = f"prd-{self._counter:04d}"
        now = datetime.now(timezone.utc)
        record = products_module.ProductRecord(
            product_id=product_id,
            scope_id=scope_id,
            internal_code=internal_code,
            name=name,
            archive_status=products_module.DRAFT_STATUS,
            revision=1,
            created_at=now,
            updated_at=now,
        )
        self.rows[(scope_id, product_id)] = record
        return record

    def get_product(self, scope_id: str, product_id: str):
        return self.rows.get((scope_id, (product_id or "").strip()))

    def delete_product(self, scope_id: str, product_id: str) -> bool:
        return self.rows.pop((scope_id, (product_id or "").strip()), None) is not None

    def list_products(self, scope_id, archive_status, internal_code, q, cursor, limit):
        items = [
            record
            for (row_scope, _), record in self.rows.items()
            if row_scope == scope_id
        ]
        return items[: int(limit)], None


class FakeSkus:
    SkuStoreError = skus_module.SkuStoreError

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], Any] = {}
        self._counter = 0

    def create_sku(
        self, scope_id, product_id, options, internal_code, external_code, registration_basis
    ):
        normalized = skus_module.normalize_options(options)
        key = skus_module.options_key(normalized)
        for (row_scope, _), record in self.rows.items():
            if (
                row_scope == scope_id
                and record.product_id == product_id
                and record.options == normalized
            ):
                raise skus_module.OptionConflictError(key)
        self._counter += 1
        sku_id = f"sku-{self._counter:04d}"
        now = datetime.now(timezone.utc)
        record = skus_module.SkuRecord(
            sku_id=sku_id,
            scope_id=scope_id,
            product_id=product_id,
            internal_code=internal_code or f"SKU-{self._counter:04d}",
            external_code=external_code or None,
            options=normalized,
            registration_basis=registration_basis,
            status=skus_module.ACTIVE_STATUS,
            revision=1,
            created_at=now,
            updated_at=now,
        )
        self.rows[(scope_id, sku_id)] = record
        return record

    def delete_sku(self, scope_id: str, sku_id: str) -> bool:
        return self.rows.pop((scope_id, (sku_id or "").strip()), None) is not None

    def list_skus(self, scope_id, product_id, status=None, cursor=None, limit=20):
        items = [
            record
            for (row_scope, _), record in self.rows.items()
            if row_scope == scope_id and record.product_id == product_id
        ]
        return items[: int(limit)], None


class FakeLinks:
    """货源款、货源规格与供货修订的内存替身。"""

    SupplierLinksStoreError = links_module.SupplierLinksStoreError
    SkuIdentityConflictError = links_module.SkuIdentityConflictError
    DuplicateSupplierProductNoError = links_module.DuplicateSupplierProductNoError
    RevisionConflictError = links_module.RevisionConflictError
    CURRENCY_CNY = links_module.CURRENCY_CNY
    MAX_LIMIT = links_module.MAX_LIMIT

    def __init__(self) -> None:
        self.products: dict[tuple[str, str], Any] = {}
        self.skus: dict[tuple[str, str], Any] = {}
        self.revisions: dict[tuple[str, str], Any] = {}
        self._counter = 0
        self.fail_on_external_code: str | None = None

    def _next(self, prefix: str) -> str:
        self._counter += 1
        return f"{prefix}-{self._counter:04d}"

    def create_supplier_product(self, scope_id, supplier_id, product_id, supplier_product_no):
        for (row_scope, _), record in self.products.items():
            if (
                row_scope == scope_id
                and record.supplier_id == supplier_id
                and record.supplier_product_no == supplier_product_no
            ):
                raise links_module.DuplicateSupplierProductNoError("duplicate")
        now = datetime.now(timezone.utc)
        record = links_module.SupplierProductRecord(
            supplier_product_id=self._next("sp"),
            scope_id=scope_id,
            supplier_id=supplier_id,
            product_id=product_id,
            supplier_product_no=supplier_product_no,
            revision=1,
            created_at=now,
            updated_at=now,
        )
        self.products[(scope_id, record.supplier_product_id)] = record
        return record

    def list_supplier_products(self, scope_id, supplier_id=None, product_id=None, cursor=None, limit=20):
        items = [
            record
            for (row_scope, _), record in self.products.items()
            if row_scope == scope_id
            and (supplier_id is None or record.supplier_id == supplier_id)
            and (product_id is None or record.product_id == product_id)
        ]
        return items[: int(limit)], None

    def delete_supplier_product(self, scope_id: str, supplier_product_id: str) -> bool:
        return (
            self.products.pop((scope_id, (supplier_product_id or "").strip()), None)
            is not None
        )

    def create_supplier_sku(self, scope_id, supplier_product_id, external_code, source_options):
        if self.fail_on_external_code and external_code == self.fail_on_external_code:
            raise RuntimeError("injected supplier sku write failure")
        normalized = tuple(links_module.normalize_source_options(source_options))
        key = links_module.source_options_key(list(normalized))
        for (row_scope, _), record in self.skus.items():
            if row_scope != scope_id or record.supplier_product_id != supplier_product_id:
                continue
            if record.options_key == key:
                raise links_module.SkuIdentityConflictError("duplicate combination")
            if external_code and record.external_code == external_code:
                raise links_module.DuplicateSupplierSkuCodeError("duplicate code")
        now = datetime.now(timezone.utc)
        record = links_module.SupplierSkuRecord(
            supplier_sku_id=self._next("ssku"),
            scope_id=scope_id,
            supplier_product_id=supplier_product_id,
            external_code=external_code or None,
            source_options=normalized,
            manual_verification_required=external_code is None,
            revision=1,
            created_at=now,
            updated_at=now,
        )
        # SupplierSkuRecord 没有 options_key 字段；用附加属性保存以便冲突判定。
        object.__setattr__(record, "options_key", key)
        self.skus[(scope_id, record.supplier_sku_id)] = record
        return record

    def get_supplier_sku(self, scope_id: str, supplier_sku_id: str):
        return self.skus.get((scope_id, (supplier_sku_id or "").strip()))

    def list_supplier_skus(self, scope_id, supplier_product_id, cursor=None, limit=20):
        items = [
            record
            for (row_scope, _), record in self.skus.items()
            if row_scope == scope_id and record.supplier_product_id == supplier_product_id
        ]
        return items[: int(limit)], None

    def delete_supplier_sku(self, scope_id: str, supplier_sku_id: str) -> bool:
        return self.skus.pop((scope_id, (supplier_sku_id or "").strip()), None) is not None

    def create_offer_revision(
        self, scope_id, supplier_sku_id, price, currency, stock, expected_revision
    ):
        record = self.skus.get((scope_id, supplier_sku_id))
        if record is None:
            return None
        if int(record.revision) != int(expected_revision):
            raise links_module.RevisionConflictError(int(record.revision))
        now = datetime.now(timezone.utc)
        revision = int(record.revision) + 1
        object.__setattr__(record, "revision", revision)
        object.__setattr__(record, "updated_at", now)
        offer = links_module.OfferRevisionRecord(
            offer_revision_id=self._next("ofr"),
            scope_id=scope_id,
            supplier_sku_id=supplier_sku_id,
            revision=revision,
            price=price,
            currency=currency,
            stock=stock,
            created_at=now,
        )
        self.revisions[(scope_id, offer.offer_revision_id)] = offer
        return offer

    def list_offer_revisions(self, scope_id, supplier_sku_id, cursor=None, limit=20):
        items = [
            record
            for (row_scope, _), record in self.revisions.items()
            if row_scope == scope_id and record.supplier_sku_id == supplier_sku_id
        ]
        items.sort(key=lambda item: int(item.revision))
        return items[: int(limit)], None

    def delete_offer_revision(self, scope_id: str, offer_revision_id: str) -> bool:
        return (
            self.revisions.pop((scope_id, (offer_revision_id or "").strip()), None)
            is not None
        )


class FakeImages:
    ImageStoreError = images_module.ImageStoreError
    TARGET_PRODUCT = images_module.TARGET_PRODUCT
    PURPOSE_MAIN = images_module.PURPOSE_MAIN

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], Any] = {}
        self._counter = 0

    def create_image_link(
        self,
        scope_id,
        product_id,
        target_type,
        sku_id,
        asset_id,
        purpose,
        digest,
        mime_type,
        original_filename,
        width,
        height,
        warnings,
        is_thumbnail=False,
    ):
        self._counter += 1
        image_id = f"img-{self._counter:04d}"
        record = images_module.ImageRecord(
            image_id=image_id,
            scope_id=scope_id,
            product_id=product_id,
            target_type=target_type,
            sku_id=sku_id,
            asset_id=asset_id,
            purpose=purpose,
            digest=digest,
            mime_type=mime_type,
            original_filename=original_filename,
            width=int(width),
            height=int(height),
            is_thumbnail=bool(is_thumbnail),
            warnings=tuple(dict(item) for item in warnings),
            created_at=datetime.now(timezone.utc),
        )
        self.rows[(scope_id, image_id)] = record
        return record

    def product_has_digest(self, scope_id, product_id, digest) -> bool:
        return any(
            row_scope == scope_id
            and record.product_id == product_id
            and record.digest == digest
            for (row_scope, _), record in self.rows.items()
        )

    def delete_image(self, scope_id: str, image_id: str) -> bool:
        return self.rows.pop((scope_id, (image_id or "").strip()), None) is not None

    def count_asset_links(self, scope_id: str, asset_id: str) -> int:
        return sum(
            1
            for (row_scope, _), record in self.rows.items()
            if row_scope == scope_id and record.asset_id == asset_id
        )


class FakeAssets:
    AssetStoreError = assets_module.AssetStoreError
    PURPOSE_IMPORT_SOURCE = assets_module.PURPOSE_IMPORT_SOURCE

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], Any] = {}
        self.promoted: list[str] = []
        self._counter = 0

    def add(self, scope_id: str, file_name: str, mime_type: str, data: bytes) -> str:
        self._counter += 1
        asset_id = f"ast-{self._counter:04d}"
        now = datetime.now(timezone.utc)
        record = assets_module.AssetRecord(
            asset_id=asset_id,
            scope_id=scope_id,
            purpose=assets_module.PURPOSE_IMPORT_SOURCE,
            digest=hashlib.sha256(data).hexdigest(),
            original_filename=file_name,
            size_bytes=len(data),
            mime_type=mime_type,
            storage_key=f"key-{self._counter:04d}",
            status=assets_module.STAGED_STATUS,
            referenced=False,
            created_at=now,
            expires_at=now + timedelta(hours=24),
        )
        self.rows[(scope_id, asset_id)] = (record, data)
        return asset_id

    def get_asset(self, scope_id: str, asset_id: str):
        row = self.rows.get((scope_id, (asset_id or "").strip()))
        return row[0] if row is not None else None

    def read_asset_content(self, record) -> bytes | None:
        row = self.rows.get((record.scope_id, record.asset_id))
        return row[1] if row is not None else None

    def promote_asset(self, scope_id: str, asset_id: str) -> bool:
        row = self.rows.get((scope_id, (asset_id or "").strip()))
        if row is None:
            return False
        record, data = row
        if record.status != assets_module.PERSISTED_STATUS:
            updated = assets_module.AssetRecord(
                asset_id=record.asset_id,
                scope_id=record.scope_id,
                purpose=record.purpose,
                digest=record.digest,
                original_filename=record.original_filename,
                size_bytes=record.size_bytes,
                mime_type=record.mime_type,
                storage_key=record.storage_key,
                status=assets_module.PERSISTED_STATUS,
                referenced=record.referenced,
                created_at=record.created_at,
                expires_at=None,
            )
            self.rows[(scope_id, record.asset_id)] = (updated, data)
        self.promoted.append(asset_id)
        return True

    def mark_referenced(self, scope_id: str, asset_id: str, referenced: bool) -> None:
        return None

    def stage_asset(self, scope_id, purpose, original_filename, mime_type, data):
        """按内容去重暂存；同范围同内容返回既有身份。"""
        digest = hashlib.sha256(data).hexdigest()
        for (row_scope, asset_id), (record, _data) in self.rows.items():
            if (
                row_scope == scope_id
                and record.digest == digest
                and record.purpose == purpose
            ):
                return record, False
        asset_id = self.add(scope_id, original_filename, mime_type, data)
        return self.get_asset(scope_id, asset_id), True

    def count_scope_data(self, scope_id: str) -> dict[str, int]:
        return {"assets": 0, "assets_cleanup_pending": 0}

    def cleanup_scope(self, scope_id: str) -> dict[str, int]:
        return {"assets": 0, "assets_cleanup_pending": 0}

    def is_valid_asset_id(self, value: Any) -> bool:
        return isinstance(value, str) and value.startswith("ast-")


class FakeTasks:
    TaskStoreError = tasks_module.TaskStoreError
    IdempotencyConflictError = tasks_module.IdempotencyConflictError
    MAX_NOTE_LENGTH = tasks_module.MAX_NOTE_LENGTH
    PENDING_STATUS = tasks_module.PENDING_STATUS

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], dict[str, Any]] = {}
        self.by_key: dict[tuple[str, str], dict[str, Any]] = {}
        self._counter = 0

    def create_task(
        self, scope_id, product_id, operation, input_revision,
        idem_namespace, idem_key, fingerprint, note=None,
    ):
        key = (idem_namespace, idem_key)
        if key in self.by_key:
            stored = self.by_key[key]
            if stored["fingerprint"] != fingerprint:
                raise tasks_module.IdempotencyConflictError("conflict")
            return tasks_module.TaskCreation(
                body=stored["body"], status_code=202, replayed=True
            )
        self._counter += 1
        task_id = f"tsk-{self._counter:04d}"
        body = {
            "task_id": task_id,
            "trace_id": f"trc-{self._counter:04d}",
            "status": tasks_module.PENDING_STATUS,
            "operation": operation,
            "product_id": product_id,
            "input_revision": int(input_revision),
        }
        self.rows[(scope_id, task_id)] = {
            "task_id": task_id,
            "product_id": product_id,
            "operation": operation,
            "input_revision": int(input_revision),
            "note": note,
            "status": tasks_module.PENDING_STATUS,
        }
        self.by_key[key] = {"fingerprint": fingerprint, "body": body}
        return tasks_module.TaskCreation(body=body, status_code=202, replayed=False)

    def delete_task(self, scope_id: str, task_id: str) -> bool:
        return self.rows.pop((scope_id, (task_id or "").strip()), None) is not None

    def finish(self, scope_id: str, task_id: str, status: str) -> None:
        """把任务推进到终态；模拟 Worker 已执行完（重置前置条件）。"""
        row = self.rows.get((scope_id, task_id))
        if row is not None:
            row["status"] = status

    def count_by_status(self, scope_id: str) -> dict[str, int]:
        return {status: 0 for status in tasks_module.VALID_STATUSES}

    def has_active_tasks(self, scope_id: str) -> bool:
        return any(
            row_scope == scope_id and row["status"] == tasks_module.PENDING_STATUS
            for (row_scope, _), row in self.rows.items()
        )

    def list_tasks(self, scope_id, status=None, product_id=None, cursor=None, limit=20):
        items = [
            record
            for (row_scope, _), record in self.rows.items()
            if row_scope == scope_id
        ]
        return items[: int(limit)], None


@dataclass
class Admin:
    client: TestClient
    csrf: str
    workspace: FakeWorkspace
    suppliers: FakeSuppliers
    imports: FakeImports
    products: FakeProducts
    skus: FakeSkus
    links: FakeLinks
    images: FakeImages
    assets: FakeAssets
    tasks: FakeTasks

    def post(self, path: str, body: dict[str, Any], idem_key: str | None = "idem-default"):
        headers = {"Origin": ALLOWED_ORIGIN, main.CSRF_HEADER_NAME: self.csrf}
        if idem_key is not None:
            headers[main.IDEMPOTENCY_HEADER_NAME] = idem_key
        return self.client.post(path, json=body, headers=headers)

    def get(self, path: str, params: dict[str, Any] | None = None):
        return self.client.get(path, params=params)

    def counts(self, scope_id: str = NORMAL_SCOPE_ID) -> dict[str, int]:
        """当前范围内的记录计数；用于预检前后与失败款的数量核对。"""
        return {
            "products": sum(
                1 for (row_scope, _) in self.products.rows if row_scope == scope_id
            ),
            "skus": sum(1 for (row_scope, _) in self.skus.rows if row_scope == scope_id),
            "supplier_products": sum(
                1 for (row_scope, _) in self.links.products if row_scope == scope_id
            ),
            "supplier_skus": sum(
                1 for (row_scope, _) in self.links.skus if row_scope == scope_id
            ),
            "offer_revisions": sum(
                1 for (row_scope, _) in self.links.revisions if row_scope == scope_id
            ),
            "images": sum(
                1 for (row_scope, _) in self.images.rows if row_scope == scope_id
            ),
            "tasks": sum(1 for (row_scope, _) in self.tasks.rows if row_scope == scope_id),
        }


@pytest.fixture(autouse=True)
def batch_store_double() -> Iterator[None]:
    """#24 在演示重置端点上多了一道批次闸门，存储不可用时按拒绝处理。

    本文件的替身环境没有批次表：注入内存替身，让这道闸门与生产一致（存储可用时
    才判定「是否仍有批次在跑」），不改变任何既有断言。
    """
    import app.batch_processing as batch_processing

    batch_processing.bind_store(batch_processing.InMemoryBatchStore())
    try:
        yield
    finally:
        batch_processing.bind_store(None)


@pytest.fixture()
def admin(monkeypatch: pytest.MonkeyPatch) -> Iterator[Admin]:
    sessions = FakeSessionStore()
    workspace = FakeWorkspace()
    fake_suppliers = FakeSuppliers()
    fake_imports = FakeImports()
    fake_products = FakeProducts()
    fake_skus = FakeSkus()
    fake_links = FakeLinks()
    fake_images = FakeImages()
    fake_assets = FakeAssets()
    fake_tasks = FakeTasks()

    monkeypatch.setattr(main, "create_session", sessions.create_session)
    monkeypatch.setattr(main, "load_session", sessions.load_session)
    monkeypatch.setattr(main, "revoke_session", sessions.revoke_session)
    monkeypatch.setattr(main, "workspace", workspace)
    monkeypatch.setattr(main, "suppliers", fake_suppliers)
    monkeypatch.setattr(main, "products", fake_products)
    monkeypatch.setattr(main, "skus", fake_skus)
    monkeypatch.setattr(main, "supplier_links", fake_links)
    monkeypatch.setattr(main, "product_images", fake_images)
    monkeypatch.setattr(main, "assets", fake_assets)
    monkeypatch.setattr(main, "tasks", fake_tasks)
    imports_module.use_backend(fake_imports)

    # 批次表用内存记录替换：契约测试不连数据库。
    batches: dict[str, list[dict[str, Any]]] = {}
    batch_scopes: dict[str, str] = {}

    def fake_insert_batch(scope_id, supplier_id, preview_id, mode):
        batch_id = f"bat-{len(batches) + 1:04d}"
        batches[batch_id] = []
        batch_scopes[batch_id] = scope_id
        return batch_id

    def fake_insert_batch_item(
        batch_id, scope_id, supplier_product_no, product_id, status, reason,
        asset_ids, task_id, sku_count,
    ):
        batches.setdefault(batch_id, []).append(
            {
                "supplier_product_no": supplier_product_no,
                "product_id": product_id,
                "status": status,
                "reason": reason,
                "asset_ids": list(asset_ids),
                "task_id": task_id,
                "sku_count": int(sku_count),
            }
        )

    def fake_delete_scope_data(scope_id: str) -> int:
        doomed = [
            batch_id
            for batch_id, row_scope in batch_scopes.items()
            if row_scope == scope_id
        ]
        for batch_id in doomed:
            batches.pop(batch_id, None)
            batch_scopes.pop(batch_id, None)
        return len(doomed)

    monkeypatch.setattr(confirm_module, "insert_batch", fake_insert_batch)
    monkeypatch.setattr(confirm_module, "insert_batch_item", fake_insert_batch_item)
    monkeypatch.setattr(confirm_module, "delete_scope_data", fake_delete_scope_data)
    monkeypatch.setattr(main, "import_confirm", confirm_module)

    monkeypatch.setenv("LISTAI_ADMIN_USERNAME", ADMIN_USERNAME)
    monkeypatch.setenv("LISTAI_ADMIN_PASSWORD_SALT", ADMIN_SALT)
    monkeypatch.setenv("LISTAI_ADMIN_PASSWORD_HASH", ADMIN_PASSWORD_HASH)
    monkeypatch.setenv("LISTAI_ALLOWED_ORIGIN", ALLOWED_ORIGIN)
    main.login_throttle.reset_all()

    client = TestClient(main.app)
    login = client.post(
        SESSION_PATH, json={"username": ADMIN_USERNAME, "password": ADMIN_PASSWORD}
    )
    assert login.status_code == 200
    csrf = client.get(SESSION_PATH).json()["csrf_token"]
    instance = Admin(
        client=client,
        csrf=csrf,
        workspace=workspace,
        suppliers=fake_suppliers,
        imports=fake_imports,
        products=fake_products,
        skus=fake_skus,
        links=fake_links,
        images=fake_images,
        assets=fake_assets,
        tasks=fake_tasks,
    )
    instance.batches = batches  # type: ignore[attr-defined]
    instance.batch_scopes = batch_scopes  # type: ignore[attr-defined]
    try:
        yield instance
    finally:
        imports_module.use_backend(None)
        main.login_throttle.reset_all()


# --- 资料准备 ---------------------------------------------------------


def _scenario_assets(admin: Admin, scenario: str, scope_id: str = NORMAL_SCOPE_ID) -> dict[str, str]:
    """把某个场景的全部样例载入资料存储；返回 {文件名: asset_id}。"""
    result: dict[str, str] = {}
    for item in demo_samples.scenario_files(scenario):
        asset_id = admin.assets.add(
            scope_id, item.file_name, item.mime_type, item.data
        )
        result[item.file_name] = asset_id
    return result


def _preview(
    admin: Admin,
    supplier_id: str,
    asset_ids: list[str],
    idem_key: str,
    scope_id: str = NORMAL_SCOPE_ID,
    mapping: dict[str, Any] | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "supplier_id": supplier_id,
        "asset_ids": asset_ids,
        "mode": "incremental",
        "scope_id": scope_id,
    }
    if mapping is not None:
        body["mapping"] = mapping
    response = admin.post(PREVIEW_PATH, body, idem_key)
    assert response.status_code == 200, response.text
    return response.json()


def _confirm_path(preview_id: str) -> str:
    return f"/api/v1/imports/{preview_id}/confirm"


def confirm(
    admin: Admin,
    preview: dict[str, Any],
    product_nos: list[str],
    idem_key: str,
    scope_id: str = NORMAL_SCOPE_ID,
    mapping: dict[str, Any] | None = None,
):
    body: dict[str, Any] = {
        "preview_id": preview["preview_id"],
        "expected_revision": preview["revision"],
        "product_nos": product_nos,
        "scope_id": scope_id,
    }
    if mapping is not None:
        body["mapping"] = mapping
    return admin.post(_confirm_path(preview["preview_id"]), body, idem_key)


def _supplier(admin: Admin, name: str = "供应商甲", scope_id: str = NORMAL_SCOPE_ID) -> str:
    return admin.suppliers.create_supplier(scope_id, name).supplier_id


# --- 预检清单 ---------------------------------------------------------


def test_preview_groups_by_product_no_and_creates_nothing(admin: Admin) -> None:
    """按货号分组报价、图片与说明；列出未匹配项；预检不创建任何商品。"""
    supplier_id = _supplier(admin)
    files = _scenario_assets(admin, "A")
    quote_id = files[demo_samples.SAMPLE_QUOTE_A]
    asset_ids = list(files.values())

    before = admin.counts()
    preview = _preview(admin, supplier_id, asset_ids, "idem-preview-a")

    assert admin.counts() == before
    assert preview["asset_id"] == quote_id
    assert preview["asset_ids"] == asset_ids

    plan = preview["plan"]
    assert plan["rule"] == "SKU_IDENTITY"
    assert plan["counts"]["groups"] == 1
    assert plan["counts"]["new"] == 1
    assert plan["counts"]["staged"] == 0
    assert plan["counts"]["missing_product_no"] == 0
    # 不带货号的图片进入未匹配项，不猜配。
    assert plan["counts"]["unmatched_assets"] == 1
    assert plan["unmatched_assets"][0]["original_filename"] == (
        demo_samples.SAMPLE_IMAGE_A_UNLABELED
    )

    group = plan["groups"][0]
    assert group["supplier_product_no"] == "BG-2026-001"
    assert group["status"] == "new"
    assert group["identity_verified"] is True
    assert group["spec_count"] == 5
    assert group["image_count"] == 3
    assert group["note_count"] == 1


def test_preview_lists_missing_product_no_and_theoretical_gap(admin: Admin) -> None:
    """缺货号的行单列；理论组合缺行只提示，不补建。"""
    supplier_id = _supplier(admin)
    rows = [
        ["演示双肩背包 A", "BG-2026-001", "BG-BLK-S", "黑色", "小号", 58.0, 100],
        ["演示双肩背包 A", "BG-2026-001", "BG-BLK-L", "黑色", "大号", 72.5, 80],
        ["演示双肩背包 A", "BG-2026-001", "BG-BLU-L", "蓝色", "大号", 72.5, 30],
        ["缺货号行", None, "X-1", "黑色", "小号", 10.0, 5],
    ]
    data = demo_samples.build_xlsx(
        [("报价表", [list(demo_samples.QUOTE_HEADERS), *rows])]
    )
    asset_id = admin.assets.add(NORMAL_SCOPE_ID, "quote.xlsx", XLSX_MIME, data)

    plan = _preview(admin, supplier_id, [asset_id], "idem-missing")["plan"]

    assert plan["counts"]["missing_product_no"] == 1
    assert plan["missing_product_no"][0]["row"] == 5
    group = plan["groups"][0]
    assert group["spec_count"] == 3
    # 蓝色只有大号：缺蓝色小号，只提示。
    assert group["missing_combinations"] == [{"color": "蓝色", "size": "小号"}]


def test_preview_keeps_sku_identity_ambiguity_in_staging(admin: Admin) -> None:
    """同一货源款下选项组合重复时留在暂存区，不猜配。"""
    supplier_id = _supplier(admin)
    rows = [
        ["演示双肩背包", "BG-2026-001", "BG-A", "黑色", "小号", 58.0, 100],
        ["演示双肩背包", "BG-2026-001", "BG-B", "黑色", "小号", 59.0, 90],
    ]
    data = demo_samples.build_xlsx(
        [("报价表", [list(demo_samples.QUOTE_HEADERS), *rows])]
    )
    asset_id = admin.assets.add(NORMAL_SCOPE_ID, "quote.xlsx", XLSX_MIME, data)

    plan = _preview(admin, supplier_id, [asset_id], "idem-staged")["plan"]

    group = plan["groups"][0]
    assert group["identity_verified"] is False
    assert plan["counts"]["staged"] == 1
    reasons = {item["reason"] for item in group["staging"]}
    assert "DUPLICATE_OPTION_COMBINATION" in reasons
    assert all(item["rule"] == "SKU_IDENTITY" for item in group["staging"])

    blocked = confirm(admin, {"preview_id": "x", "revision": 1}, [], "idem-x")
    assert blocked.status_code == 404


def test_confirm_rejects_staged_identity(admin: Admin) -> None:
    """确认不得纳入身份未核实的款式。"""
    supplier_id = _supplier(admin)
    rows = [
        ["演示双肩背包", "BG-2026-001", "BG-A", "黑色", "小号", 58.0, 100],
        ["演示双肩背包", "BG-2026-001", "BG-B", "黑色", "小号", 59.0, 90],
    ]
    data = demo_samples.build_xlsx(
        [("报价表", [list(demo_samples.QUOTE_HEADERS), *rows])]
    )
    asset_id = admin.assets.add(NORMAL_SCOPE_ID, "quote.xlsx", XLSX_MIME, data)
    preview = _preview(admin, supplier_id, [asset_id], "idem-staged-2")

    before = admin.counts()
    response = confirm(admin, preview, ["BG-2026-001"], "idem-confirm-staged")

    assert response.status_code == 422
    assert response.json()["code"] == "SKU_IDENTITY"
    assert admin.counts() == before


# --- 预检失效 ---------------------------------------------------------


def test_changing_mapping_invalidates_old_preview(admin: Admin) -> None:
    """修改映射后提交旧预检：返回 409 STALE_PREVIEW，不写入任何记录。"""
    supplier_id = _supplier(admin)
    files = _scenario_assets(admin, "A")
    preview = _preview(admin, supplier_id, list(files.values()), "idem-preview-map")

    before = admin.counts()
    stale = confirm(
        admin,
        preview,
        ["BG-2026-001"],
        "idem-confirm-stale",
        mapping={"货品名称": None},
    )

    assert stale.status_code == 409
    assert stale.json()["code"] == "STALE_PREVIEW"
    assert admin.counts() == before


def test_newer_preview_invalidates_older_one(admin: Admin) -> None:
    """同一份资料出现更新的预检后，旧预检不能再提交。"""
    supplier_id = _supplier(admin)
    files = _scenario_assets(admin, "A")
    asset_ids = list(files.values())
    first = _preview(admin, supplier_id, asset_ids, "idem-preview-1")
    second = _preview(admin, supplier_id, asset_ids, "idem-preview-2")
    assert second["revision"] > first["revision"]

    before = admin.counts()
    stale = confirm(admin, first, ["BG-2026-001"], "idem-confirm-old")
    assert stale.status_code == 409
    assert stale.json()["code"] == "STALE_PREVIEW"
    assert admin.counts() == before

    fresh = confirm(admin, second, ["BG-2026-001"], "idem-confirm-new")
    assert fresh.status_code == 202, fresh.text


def test_replacing_file_invalidates_old_preview(admin: Admin) -> None:
    """更换文件（资料摘要变化）使旧预检失效。"""
    supplier_id = _supplier(admin)
    files = _scenario_assets(admin, "A")
    preview = _preview(admin, supplier_id, list(files.values()), "idem-preview-file")

    # 预检记录里的资料被替换成另一份内容：摘要变化即失效。
    quote_id = files[demo_samples.SAMPLE_QUOTE_A]
    replaced = demo_samples.quote_workbook(demo_samples.QUOTE_B_ROWS)
    record, _data = admin.assets.rows[(NORMAL_SCOPE_ID, quote_id)]
    admin.assets.rows[(NORMAL_SCOPE_ID, quote_id)] = (
        assets_module.AssetRecord(
            asset_id=record.asset_id,
            scope_id=record.scope_id,
            purpose=record.purpose,
            digest=hashlib.sha256(replaced).hexdigest(),
            original_filename=record.original_filename,
            size_bytes=len(replaced),
            mime_type=record.mime_type,
            storage_key=record.storage_key,
            status=record.status,
            referenced=record.referenced,
            created_at=record.created_at,
            expires_at=record.expires_at,
        ),
        replaced,
    )

    before = admin.counts()
    stale = confirm(admin, preview, ["BG-2026-001"], "idem-confirm-replaced")
    assert stale.status_code == 409
    assert stale.json()["code"] == "STALE_PREVIEW"
    assert admin.counts() == before


def test_confirm_rejects_wrong_revision(admin: Admin) -> None:
    supplier_id = _supplier(admin)
    files = _scenario_assets(admin, "A")
    preview = _preview(admin, supplier_id, list(files.values()), "idem-preview-rev")

    body = {
        "preview_id": preview["preview_id"],
        "expected_revision": int(preview["revision"]) + 5,
        "product_nos": ["BG-2026-001"],
        "scope_id": NORMAL_SCOPE_ID,
    }
    response = admin.post(_confirm_path(preview["preview_id"]), body, "idem-bad-rev")
    assert response.status_code == 409
    assert response.json()["code"] == "STALE_PREVIEW"


# --- 确认导入 ---------------------------------------------------------


def test_confirm_saves_style_atomically_and_returns_batch(admin: Admin) -> None:
    """逐款保存商品、实际 SKU、资料引用、输入修订与待处理任务，返回批次与任务标识。"""
    supplier_id = _supplier(admin)
    files = _scenario_assets(admin, "A")
    preview = _preview(admin, supplier_id, list(files.values()), "idem-preview-save")

    before = admin.counts()
    response = confirm(admin, preview, ["BG-2026-001"], "idem-confirm-save")

    assert response.status_code == 202, response.text
    body = response.json()
    assert body["batch_id"].startswith("bat-")
    assert len(body["task_ids"]) == 1
    assert body["counts"] == {"confirmed": 1, "duplicate": 0, "failed": 0}
    item = body["items"][0]
    assert item["supplier_product_no"] == "BG-2026-001"
    # A 款只有五条实际规格：蓝色只有大号，不凭空多出蓝色小号。
    assert item["sku_count"] == 5

    after = admin.counts()
    assert after["products"] == before["products"] + 1
    assert after["skus"] == before["skus"] + 5
    assert after["supplier_products"] == before["supplier_products"] + 1
    assert after["supplier_skus"] == before["supplier_skus"] + 5
    assert after["offer_revisions"] == before["offer_revisions"] + 5
    assert after["images"] == before["images"] + 3
    assert after["tasks"] == before["tasks"] + 1

    # 待处理任务携带输入修订。
    task = admin.tasks.rows[(NORMAL_SCOPE_ID, body["task_ids"][0])]
    assert task["input_revision"] == 1
    assert task["operation"] == "profile_check"

    # 资料由暂存转持久。
    for asset_id in item["asset_ids"]:
        assert asset_id in admin.assets.promoted

    options = sorted(
        tuple((option["name"], option["value"]) for option in record.options)
        for (row_scope, _), record in admin.skus.rows.items()
        if row_scope == NORMAL_SCOPE_ID
    )
    assert options == sorted(
        [
            (("Color", "黑色"), ("Size", "小号")),
            (("Color", "黑色"), ("Size", "大号")),
            (("Color", "灰色"), ("Size", "小号")),
            (("Color", "灰色"), ("Size", "大号")),
            (("Color", "蓝色"), ("Size", "大号")),
        ]
    )


def test_spec_without_external_code_still_imports(admin: Admin) -> None:
    """明确规格缺外码仍可入库：只标为需人工核实，不因此拒绝。"""
    supplier_id = _supplier(admin)
    rows = [
        ["演示双肩背包", "BG-2026-001", None, "黑色", "小号", 58.0, 100],
        ["演示双肩背包", "BG-2026-001", "BG-BLK-L", "黑色", "大号", 72.5, 80],
    ]
    data = demo_samples.build_xlsx(
        [("报价表", [list(demo_samples.QUOTE_HEADERS), *rows])]
    )
    asset_id = admin.assets.add(NORMAL_SCOPE_ID, "quote.xlsx", XLSX_MIME, data)
    preview = _preview(admin, supplier_id, [asset_id], "idem-preview-nocode")

    group = preview["plan"]["groups"][0]
    assert group["identity_verified"] is True
    assert group["spec_count"] == 2

    response = confirm(admin, preview, ["BG-2026-001"], "idem-confirm-nocode")
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["counts"]["failed"] == 0, body
    assert body["items"][0]["sku_count"] == 2

    manual = [
        record
        for (row_scope, _), record in admin.links.skus.items()
        if row_scope == NORMAL_SCOPE_ID and record.external_code is None
    ]
    assert len(manual) == 1
    assert manual[0].manual_verification_required is True


def test_confirm_requires_explicit_selection(admin: Admin) -> None:
    """确认必须明确选择；空选择与未知货号都被拒绝且不写入。"""
    supplier_id = _supplier(admin)
    files = _scenario_assets(admin, "A")
    preview = _preview(admin, supplier_id, list(files.values()), "idem-preview-sel")

    before = admin.counts()
    empty = confirm(admin, preview, [], "idem-confirm-empty")
    assert empty.status_code == 422
    assert empty.json()["code"] == "EMPTY_SELECTION"

    unknown = confirm(admin, preview, ["BG-NOT-IN-PLAN"], "idem-confirm-unknown")
    assert unknown.status_code == 422
    assert unknown.json()["code"] == "UNKNOWN_PRODUCT_NO"
    assert admin.counts() == before


def test_repeat_confirm_with_same_key_applies_once(admin: Admin) -> None:
    """同键重复确认只生效一次；同键异载荷返回 409。"""
    supplier_id = _supplier(admin)
    files = _scenario_assets(admin, "A")
    preview = _preview(admin, supplier_id, list(files.values()), "idem-preview-idem")

    first = confirm(admin, preview, ["BG-2026-001"], "idem-confirm-once")
    assert first.status_code == 202, first.text
    after_first = admin.counts()

    replay = confirm(admin, preview, ["BG-2026-001"], "idem-confirm-once")
    assert replay.status_code == 202
    assert replay.json() == first.json()
    assert admin.counts() == after_first

    conflict = confirm(admin, preview, [], "idem-confirm-once")
    assert conflict.status_code == 409
    assert conflict.json()["code"] == "IDEMPOTENCY_CONFLICT"
    assert admin.counts() == after_first


def test_second_confirm_reports_duplicate_without_recreating(admin: Admin) -> None:
    """完全重复的资料展示原结果，不重复建档。"""
    supplier_id = _supplier(admin)
    files = _scenario_assets(admin, "A")
    asset_ids = list(files.values())
    preview = _preview(admin, supplier_id, asset_ids, "idem-preview-dup-1")
    first = confirm(admin, preview, ["BG-2026-001"], "idem-confirm-dup-1")
    assert first.status_code == 202, first.text
    after_first = admin.counts()

    second_preview = _preview(admin, supplier_id, asset_ids, "idem-preview-dup-2")
    group = second_preview["plan"]["groups"][0]
    assert group["status"] == "suspected_duplicate"

    second = confirm(admin, second_preview, ["BG-2026-001"], "idem-confirm-dup-2")
    assert second.status_code == 202, second.text
    body = second.json()
    assert body["counts"] == {"confirmed": 0, "duplicate": 1, "failed": 0}
    assert body["duplicates"][0]["supplier_product_no"] == "BG-2026-001"
    assert admin.counts() == after_first


def test_changed_price_is_reported_and_appends_revision(admin: Admin) -> None:
    """价格或库存变化的款式列为变更；确认只追加修订，不重复建档。"""
    supplier_id = _supplier(admin)
    rows = [
        ["演示双肩背包", "BG-2026-001", "BG-BLK-S", "黑色", "小号", 58.0, 100],
    ]
    first_data = demo_samples.build_xlsx(
        [("报价表", [list(demo_samples.QUOTE_HEADERS), *rows])]
    )
    first_asset = admin.assets.add(NORMAL_SCOPE_ID, "q1.xlsx", XLSX_MIME, first_data)
    first_preview = _preview(admin, supplier_id, [first_asset], "idem-preview-c1")
    assert confirm(admin, first_preview, ["BG-2026-001"], "idem-confirm-c1").status_code == 202

    changed_rows = [
        ["演示双肩背包", "BG-2026-001", "BG-BLK-S", "黑色", "小号", 62.0, 80],
    ]
    second_data = demo_samples.build_xlsx(
        [("报价表", [list(demo_samples.QUOTE_HEADERS), *changed_rows])]
    )
    second_asset = admin.assets.add(NORMAL_SCOPE_ID, "q2.xlsx", XLSX_MIME, second_data)
    second_preview = _preview(admin, supplier_id, [second_asset], "idem-preview-c2")

    group = second_preview["plan"]["groups"][0]
    # 预检清单按预览时刻的既有状态计算；第二次预览发生在首次确认之后。
    assert group["status"] == "changed"
    assert "supplier_purchase_price" in group["changed_fields"]
    assert "stock_quantity" in group["changed_fields"]

    before = admin.counts()
    response = confirm(admin, second_preview, ["BG-2026-001"], "idem-confirm-c2")
    assert response.status_code == 202, response.text
    after = admin.counts()
    # 不新建商品、货源款、货源规格或内部 SKU；只追加一条供货修订。
    assert after["products"] == before["products"]
    assert after["skus"] == before["skus"]
    assert after["supplier_products"] == before["supplier_products"]
    assert after["supplier_skus"] == before["supplier_skus"]
    assert after["offer_revisions"] == before["offer_revisions"] + 1
    assert after["tasks"] == before["tasks"] + 1


def test_failed_style_leaves_no_partial_records(admin: Admin) -> None:
    """单款写入失败时补偿删除该款本次新建的记录，不留半套。"""
    supplier_id = _supplier(admin)
    files = _scenario_assets(admin, "A")
    preview = _preview(admin, supplier_id, list(files.values()), "idem-preview-fail")

    # 第三条规格写入时注入失败：此时商品、货源款与两条规格已写入。
    admin.links.fail_on_external_code = "BG-GRY-S"
    before = admin.counts()

    response = confirm(admin, preview, ["BG-2026-001"], "idem-confirm-fail")

    assert response.status_code == 202, response.text
    body = response.json()
    assert body["counts"] == {"confirmed": 0, "duplicate": 0, "failed": 1}
    failure = body["failed"][0]
    assert failure["supplier_product_no"] == "BG-2026-001"
    assert failure["reason"] == "WRITE_FAILED"
    assert failure["residual"] == []
    assert body["task_ids"] == []

    # 失败款不留半套记录。
    assert admin.counts() == before
    assert admin.batches[body["batch_id"]][0]["status"] == "failed"


def test_other_style_survives_one_style_failure(admin: Admin) -> None:
    """批次保留部分失败及原因；失败款不影响同批次其他款式。"""
    supplier_id = _supplier(admin)
    rows = [
        ["A 款", "BG-A", "A-S", "黑色", "小号", 58.0, 100],
        ["B 款", "BG-B", "B-S", "黑色", "小号", 61.0, 120],
    ]
    data = demo_samples.build_xlsx(
        [("报价表", [list(demo_samples.QUOTE_HEADERS), *rows])]
    )
    asset_id = admin.assets.add(NORMAL_SCOPE_ID, "quote.xlsx", XLSX_MIME, data)
    preview = _preview(admin, supplier_id, [asset_id], "idem-preview-partial")

    admin.links.fail_on_external_code = "B-S"
    response = confirm(admin, preview, ["BG-A", "BG-B"], "idem-confirm-partial")

    assert response.status_code == 202, response.text
    body = response.json()
    assert body["counts"] == {"confirmed": 1, "duplicate": 0, "failed": 1}
    assert body["items"][0]["supplier_product_no"] == "BG-A"
    assert body["failed"][0]["supplier_product_no"] == "BG-B"

    assert len(admin.products.rows) == 1
    assert len(admin.skus.rows) == 1
    assert len(admin.links.products) == 1
    assert len(admin.links.skus) == 1
    assert len(admin.tasks.rows) == 1


# --- 演示样例入口 -----------------------------------------------------


def test_demo_sample_entry_offers_a_and_b(admin: Admin) -> None:
    """演示实例提供 A 五规格重量争议与 B 资料完整的本地样例入口。"""
    demo = admin.post(DEMOS_PATH, {"name": "演示实例甲"}, "idem-demo").json()
    demo_id = demo["demo_id"]

    listing = admin.get(f"{DEMOS_PATH}/{demo_id}/samples")
    assert listing.status_code == 200
    scenarios = {item["scenario"]: item for item in listing.json()["scenarios"]}
    assert set(scenarios) == {"A", "B"}
    assert scenarios["A"]["sku_count"] == 5
    assert scenarios["B"]["sku_count"] == 5
    assert "650 g" in scenarios["A"]["notes"]

    loaded = admin.post(
        f"{DEMOS_PATH}/{demo_id}/samples",
        {"scenario": "A", "scope_id": demo["scope_id"]},
        "idem-sample-a",
    )
    assert loaded.status_code == 201, loaded.text
    body = loaded.json()
    assert body["scope_id"] == demo["scope_id"]
    assert body["scenario"] == "A"
    assert len(body["assets"]) == len(demo_samples.scenario_files("A"))

    # 样例只写入该演示实例范围，普通范围不受影响。
    assert admin.assets.rows
    assert all(
        row_scope == demo["scope_id"] for (row_scope, _) in admin.assets.rows
    )
    assert admin.counts(NORMAL_SCOPE_ID)["products"] == 0


def test_demo_sample_round_trip_imports_five_specs(admin: Admin) -> None:
    """A 款经同一条导入入口预检并确认：只有五条规格。"""
    demo = admin.post(DEMOS_PATH, {"name": "演示实例甲"}, "idem-demo-2").json()
    scope_id = demo["scope_id"]
    loaded = admin.post(
        f"{DEMOS_PATH}/{demo['demo_id']}/samples",
        {"scenario": "A", "scope_id": scope_id},
        "idem-sample-a-2",
    ).json()

    asset_ids = [item["asset_id"] for item in loaded["assets"]]
    preview = _preview(
        admin, loaded["supplier_id"], asset_ids, "idem-demo-preview", scope_id=scope_id
    )
    group = preview["plan"]["groups"][0]
    assert group["spec_count"] == 5
    assert group["missing_combinations"] == [{"color": "蓝色", "size": "小号"}]

    response = confirm(
        admin, preview, ["BG-2026-001"], "idem-demo-confirm", scope_id=scope_id
    )
    assert response.status_code == 202, response.text
    assert response.json()["items"][0]["sku_count"] == 5
    assert admin.counts(scope_id)["skus"] == 5
    assert admin.counts(NORMAL_SCOPE_ID)["skus"] == 0


def test_demo_sample_rejects_normal_and_cross_scope(admin: Admin) -> None:
    """普通范围不是演示实例；跨实例范围一律拒绝且不写入任何资料。"""
    demo = admin.post(DEMOS_PATH, {"name": "演示实例甲"}, "idem-demo-3").json()
    other = admin.post(DEMOS_PATH, {"name": "演示实例乙"}, "idem-demo-4").json()

    normal = admin.post(
        f"{DEMOS_PATH}/normal/samples", {"scenario": "A"}, "idem-sample-normal"
    )
    assert normal.status_code == 403
    assert normal.json()["code"] == "scope_forbidden"

    cross = admin.post(
        f"{DEMOS_PATH}/{demo['demo_id']}/samples",
        {"scenario": "A", "scope_id": other["scope_id"]},
        "idem-sample-cross",
    )
    assert cross.status_code == 403
    assert cross.json()["code"] == "scope_forbidden"

    unknown_scenario = admin.post(
        f"{DEMOS_PATH}/{demo['demo_id']}/samples",
        {"scenario": "C", "scope_id": demo["scope_id"]},
        "idem-sample-c",
    )
    assert unknown_scenario.status_code == 422
    assert admin.assets.rows == {}


def test_demo_reset_touches_only_selected_instance(admin: Admin) -> None:
    """重置限定所选实例：普通导入与另一个实例都不受影响。"""
    first = admin.post(DEMOS_PATH, {"name": "演示实例甲"}, "idem-d1").json()
    second = admin.post(DEMOS_PATH, {"name": "演示实例乙"}, "idem-d2").json()

    normal_supplier = _supplier(admin, "普通供应商")
    normal_files = _scenario_assets(admin, "B")
    normal_preview = _preview(
        admin, normal_supplier, list(normal_files.values()), "idem-normal-preview"
    )
    assert confirm(
        admin, normal_preview, ["BG-2026-002"], "idem-normal-confirm"
    ).status_code == 202
    normal_before = admin.counts(NORMAL_SCOPE_ID)
    assert normal_before["products"] == 1

    for scope in (first["scope_id"], second["scope_id"]):
        loaded = admin.post(
            f"{DEMOS_PATH}/{first['demo_id'] if scope == first['scope_id'] else second['demo_id']}/samples",
            {"scenario": "A", "scope_id": scope},
            f"idem-load-{scope}",
        ).json()
        preview = _preview(
            admin,
            loaded["supplier_id"],
            [item["asset_id"] for item in loaded["assets"]],
            f"idem-pv-{scope}",
            scope_id=scope,
        )
        assert confirm(
            admin, preview, ["BG-2026-001"], f"idem-cf-{scope}", scope_id=scope
        ).status_code == 202

    assert admin.counts(first["scope_id"])["skus"] == 5
    assert admin.counts(second["scope_id"])["skus"] == 5
    assert admin.batch_scopes  # 两个实例各有一个导入批次

    # 有进行中任务时拒绝重置（演示管理模块的既有约束）。
    blocked = admin.post(
        f"{DEMOS_PATH}/{first['demo_id']}/reset",
        {"confirm": True, "scope_id": first["scope_id"]},
        "idem-reset-blocked",
    )
    assert blocked.status_code == 409
    assert blocked.json()["code"] == "DEMO_HAS_ACTIVE_TASK"
    assert admin.workspace.reset_calls == []

    # 模拟 Worker 已执行完：任务进入终态后才允许重置。
    for (row_scope, task_id), row in list(admin.tasks.rows.items()):
        if row_scope == first["scope_id"]:
            admin.tasks.finish(row_scope, task_id, tasks_module.SUCCEEDED_STATUS)

    response = admin.post(
        f"{DEMOS_PATH}/{first['demo_id']}/reset",
        {"confirm": True, "scope_id": first["scope_id"]},
        "idem-reset-first",
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "reset"
    assert response.json()["impact"]["import_batches"] == 1

    assert admin.workspace.reset_calls == [first["scope_id"]]
    assert admin.counts(NORMAL_SCOPE_ID) == normal_before
    assert admin.counts(second["scope_id"])["skus"] == 5


# --- 入口守卫 ---------------------------------------------------------


def test_confirm_requires_auth_csrf_and_idempotency_key(admin: Admin) -> None:
    supplier_id = _supplier(admin)
    files = _scenario_assets(admin, "A")
    preview = _preview(admin, supplier_id, list(files.values()), "idem-preview-guard")
    path = _confirm_path(preview["preview_id"])
    body = {
        "preview_id": preview["preview_id"],
        "expected_revision": preview["revision"],
        "product_nos": ["BG-2026-001"],
        "scope_id": NORMAL_SCOPE_ID,
    }

    missing_key = admin.post(path, body, idem_key=None)
    assert missing_key.status_code == 400
    assert missing_key.json()["code"] == "missing_idempotency_key"

    missing_csrf = admin.client.post(
        path,
        json=body,
        headers={"Origin": ALLOWED_ORIGIN, main.IDEMPOTENCY_HEADER_NAME: "idem-nocsrf"},
    )
    assert missing_csrf.status_code == 403

    anonymous = TestClient(main.app).post(path, json=body)
    assert anonymous.status_code == 401


def test_confirm_rejects_unknown_preview(admin: Admin) -> None:
    response = admin.post(
        _confirm_path("prv-does-not-exist"),
        {"preview_id": "prv-does-not-exist", "expected_revision": 1, "product_nos": ["X"]},
        "idem-unknown-preview",
    )
    assert response.status_code == 404
    assert response.json()["code"] == "PREVIEW_NOT_FOUND"


def test_preview_rejects_two_workbooks_and_missing_workbook(admin: Admin) -> None:
    """一次预检只能包含一份报价表；没有报价表时拒绝。"""
    supplier_id = _supplier(admin)
    files = _scenario_assets(admin, "A")
    quote_a = files[demo_samples.SAMPLE_QUOTE_A]
    quote_b = admin.assets.add(
        NORMAL_SCOPE_ID,
        "supplier-quote-B.xlsx",
        XLSX_MIME,
        demo_samples.quote_workbook(demo_samples.QUOTE_B_ROWS),
    )

    two = admin.post(
        PREVIEW_PATH,
        {"supplier_id": supplier_id, "asset_ids": [quote_a, quote_b], "mode": "incremental"},
        "idem-two-workbooks",
    )
    assert two.status_code == 422
    assert two.json()["code"] == "MULTIPLE_WORKBOOKS"

    notes_only = admin.post(
        PREVIEW_PATH,
        {
            "supplier_id": supplier_id,
            "asset_ids": [files[demo_samples.SAMPLE_NOTES_A]],
            "mode": "incremental",
        },
        "idem-notes-only",
    )
    assert notes_only.status_code == 422
    assert notes_only.json()["code"] == "INVALID_WORKBOOK"


def test_single_workbook_callers_stay_compatible(admin: Admin) -> None:
    """任务 11、15 的调用方只传单份 XLSX 时行为不变。"""
    supplier_id = _supplier(admin)
    data = demo_samples.quote_workbook(demo_samples.QUOTE_A_ROWS)
    asset_id = admin.assets.add(NORMAL_SCOPE_ID, "quote.xlsx", XLSX_MIME, data)

    preview = _preview(admin, supplier_id, [asset_id], "idem-single")
    assert preview["asset_id"] == asset_id
    assert preview["asset_ids"] == [asset_id]
    assert preview["plan"]["counts"]["groups"] == 1
    assert preview["plan"]["counts"]["unmatched_assets"] == 0
    # 单份 XLSX 时映射阶段的既有字段保持不变。
    assert preview["sheets"][0]["name"] == "报价表"
    assert preview["pending_items"] == []
    assert preview["template"]["applied"] is False
