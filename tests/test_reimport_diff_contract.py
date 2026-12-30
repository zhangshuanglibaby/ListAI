"""再次导入的重复识别与增量更新契约测试（不需要 Docker）。

用内存替身替换会话、工作台、供应商、导入、商品、SKU、货源、图片、资料与任务存储，
按任务 13 的验收条件逐条断言：

- 请求重放（同键同载荷）、键复用冲突（同键异载荷）、文件重复（换键同资料）
  三类"重复"分别覆盖，都不重复建档或排任务；
- 按供应商 + 货号 + 已核实规格比较，区分全量与增量；缺少旧 SKU 仅提示，
  身份冲突不自动合并或删除；换供应商同号不是同一款；
- 38→42 元、100→80 件只追加供货修订，不触发无关文案再生成；
  520→580 g 保留两份证据并列出受影响属性，等待复核；
- A 款始终五条实际 SKU：蓝色只有大号，不凭空多出蓝色小号。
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
import app.reimport_diff as reimport_module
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
NORMAL_SCOPE_ID = "normal"

XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
TEXT_MIME = "text/plain"
PNG_MIME = "image/png"

PRODUCT_NO_A = "BG-2026-001"
SPEC_BLK_S = "BG-BLK-S"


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

    def create_product(self, scope_id: str, name: str, internal_code: str):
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

    def list_supplier_products(
        self, scope_id, supplier_id=None, product_id=None, cursor=None, limit=20
    ):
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

    def create_supplier_sku(
        self, scope_id, supplier_product_id, external_code, source_options
    ):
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
        self,
        scope_id,
        product_id,
        operation,
        input_revision,
        idem_namespace,
        idem_key,
        fingerprint,
        note=None,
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


class FakeReimportStore:
    """再次导入台账与属性观测的内存替身（不连数据库）。"""

    def __init__(self) -> None:
        self.ledgers: dict[tuple[str, str, str], dict[str, Any]] = {}
        self.observations: list[dict[str, Any]] = []
        self._counter = 0

    def find_material_ledger(self, scope_id, supplier_id, digest):
        return self.ledgers.get((scope_id, supplier_id, digest))

    def save_material_ledger(
        self, scope_id, supplier_id, digest, preview_id, product_nos, result
    ):
        self._counter += 1
        self.ledgers[(scope_id, supplier_id, digest)] = {
            "ledger_id": f"rml-{self._counter:04d}",
            "scope_id": scope_id,
            "supplier_id": supplier_id,
            "materials_digest": digest,
            "preview_id": preview_id,
            "product_nos": list(product_nos),
            "result": json.loads(json.dumps(result, ensure_ascii=False)),
            "created_at": datetime.now(timezone.utc).isoformat(),
        }

    def list_observations(self, scope_id, supplier_id):
        return [
            dict(record)
            for record in self.observations
            if record["scope_id"] == scope_id
            and record["supplier_id"] == supplier_id
        ]

    def insert_observation(
        self,
        scope_id,
        supplier_id,
        supplier_product_no,
        supplier_sku_id,
        attribute_code,
        value,
        unit,
        status,
        conflicts_with,
        asset_id,
        locator,
        preview_id,
    ):
        self._counter += 1
        observation_id = f"aob-{self._counter:04d}"
        self.observations.append(
            {
                "observation_id": observation_id,
                "scope_id": scope_id,
                "supplier_id": supplier_id,
                "supplier_product_no": supplier_product_no,
                "supplier_sku_id": supplier_sku_id,
                "attribute_code": attribute_code,
                "value": value,
                "unit": unit,
                "status": status,
                "conflicts_with": conflicts_with,
                "asset_id": asset_id,
                "locator": locator,
                "preview_id": preview_id,
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
        )
        return observation_id

    def delete_scope_data(self, scope_id: str) -> int:
        doomed = [
            key for key in self.ledgers if key[0] == scope_id
        ]
        for key in doomed:
            self.ledgers.pop(key, None)
        self.observations = [
            record for record in self.observations if record["scope_id"] != scope_id
        ]
        return len(doomed)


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
    reimport: FakeReimportStore
    batches: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    batch_scopes: dict[str, str] = field(default_factory=dict)

    def post(self, path: str, body: dict[str, Any], idem_key: str | None = "idem-default"):
        headers = {"Origin": ALLOWED_ORIGIN, main.CSRF_HEADER_NAME: self.csrf}
        if idem_key is not None:
            headers[main.IDEMPOTENCY_HEADER_NAME] = idem_key
        return self.client.post(path, json=body, headers=headers)

    def counts(self, scope_id: str = NORMAL_SCOPE_ID) -> dict[str, int]:
        """当前范围内的记录计数；用于重复上传与更新前后的数量核对。"""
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
            "observations": sum(
                1
                for record in self.reimport.observations
                if record["scope_id"] == scope_id
            ),
        }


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
    fake_reimport = FakeReimportStore()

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

    # 批次表与再次导入表都用内存记录替换：契约测试不连数据库。
    batches: dict[str, list[dict[str, Any]]] = {}
    batch_scopes: dict[str, str] = {}

    def fake_insert_batch(scope_id, supplier_id, preview_id, mode):
        batch_id = f"bat-{len(batches) + 1:04d}"
        batches[batch_id] = []
        batch_scopes[batch_id] = scope_id
        return batch_id

    def fake_insert_batch_item(
        batch_id,
        scope_id,
        supplier_product_no,
        product_id,
        status,
        reason,
        asset_ids,
        task_id,
        sku_count,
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
    for name in (
        "find_material_ledger",
        "save_material_ledger",
        "list_observations",
        "insert_observation",
        "delete_scope_data",
    ):
        monkeypatch.setattr(
            reimport_module, name, getattr(fake_reimport, name)
        )
    monkeypatch.setattr(main, "import_confirm", confirm_module)
    monkeypatch.setattr(main, "reimport_diff", reimport_module)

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
        reimport=fake_reimport,
        batches=batches,
        batch_scopes=batch_scopes,
    )
    try:
        yield instance
    finally:
        imports_module.use_backend(None)
        main.login_throttle.reset_all()


# --- 资料与请求准备 ---------------------------------------------------


def _scenario_assets(
    admin: Admin, scenario: str, scope_id: str = NORMAL_SCOPE_ID
) -> dict[str, str]:
    result: dict[str, str] = {}
    for item in demo_samples.scenario_files(scenario):
        asset_id = admin.assets.add(
            scope_id, item.file_name, item.mime_type, item.data
        )
        result[item.file_name] = asset_id
    return result


def _quote_asset(
    admin: Admin,
    rows: list[list[Any]],
    file_name: str = "quote.xlsx",
    scope_id: str = NORMAL_SCOPE_ID,
) -> str:
    data = demo_samples.build_xlsx(
        [("报价表", [list(demo_samples.QUOTE_HEADERS), *rows])]
    )
    return admin.assets.add(scope_id, file_name, XLSX_MIME, data)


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


def _confirm(
    admin: Admin,
    preview: dict[str, Any],
    product_nos: list[str],
    idem_key: str,
    scope_id: str = NORMAL_SCOPE_ID,
):
    return admin.post(
        f"/api/v1/imports/{preview['preview_id']}/confirm",
        {
            "preview_id": preview["preview_id"],
            "expected_revision": preview["revision"],
            "product_nos": product_nos,
            "scope_id": scope_id,
        },
        idem_key,
    )


def _diff(
    admin: Admin,
    preview: dict[str, Any],
    product_nos: list[str],
    idem_key: str,
    attribute_observations: list[dict[str, Any]] | None = None,
    scope_id: str = NORMAL_SCOPE_ID,
):
    body: dict[str, Any] = {
        "expected_revision": preview["revision"],
        "product_nos": product_nos,
        "scope_id": scope_id,
    }
    if attribute_observations is not None:
        body["attribute_observations"] = attribute_observations
    return admin.post(
        f"/api/v1/imports/{preview['preview_id']}/diff", body, idem_key
    )


def _reimport(
    admin: Admin,
    preview: dict[str, Any],
    product_nos: list[str],
    update_scope: str,
    idem_key: str,
    attribute_observations: list[dict[str, Any]] | None = None,
    scope_id: str = NORMAL_SCOPE_ID,
):
    body: dict[str, Any] = {
        "expected_revision": preview["revision"],
        "product_nos": product_nos,
        "update_scope": update_scope,
        "scope_id": scope_id,
    }
    if attribute_observations is not None:
        body["attribute_observations"] = attribute_observations
    return admin.post(
        f"/api/v1/imports/{preview['preview_id']}/reimport", body, idem_key
    )


def _supplier(admin: Admin, name: str = "供应商甲", scope_id: str = NORMAL_SCOPE_ID) -> str:
    return admin.suppliers.create_supplier(scope_id, name).supplier_id


def _weight_observation(value: str, spec_code: str | None = SPEC_BLK_S) -> dict[str, Any]:
    return {
        "supplier_product_no": PRODUCT_NO_A,
        "spec_code": spec_code,
        "options": [
            {"name": "Color", "value": "黑色"},
            {"name": "Size", "value": "小号"},
        ],
        "attribute_code": "net_weight",
        "value": value,
        "unit": "g",
        "locator": f"尺码表 净重 {value} g",
    }


def _import_a(admin: Admin, idem_suffix: str, scope_id: str = NORMAL_SCOPE_ID) -> dict[str, Any]:
    """按 A 款样例走一遍确认导入：五条实际 SKU。"""
    supplier_id = _supplier(admin, "供应商甲", scope_id)
    files = _scenario_assets(admin, "A", scope_id)
    preview = _preview(
        admin, supplier_id, list(files.values()), f"idem-pv-{idem_suffix}", scope_id
    )
    response = _confirm(
        admin, preview, [PRODUCT_NO_A], f"idem-cf-{idem_suffix}", scope_id
    )
    assert response.status_code == 202, response.text
    return {
        "supplier_id": supplier_id,
        "preview": preview,
        "asset_ids": list(files.values()),
        "body": response.json(),
    }


# --- 路由与入口守卫 ---------------------------------------------------


def test_diff_and_reimport_routes_are_registered() -> None:
    """两个端点都在 /api/v1/imports 下；助手没有任何再次导入入口。"""
    paths = main.app.openapi()["paths"]
    assert "/api/v1/imports/{preview_id}/diff" in paths
    assert "/api/v1/imports/{preview_id}/reimport" in paths
    assert not any("assistant" in path and "reimport" in path for path in paths)


def test_diff_and_reimport_require_auth_csrf_and_idempotency_key(admin: Admin) -> None:
    """写请求必须同时通过会话、来源、CSRF 与幂等键校验。"""
    setup = _import_a(admin, "guard")
    preview = setup["preview"]

    no_key = admin.post(
        f"/api/v1/imports/{preview['preview_id']}/reimport",
        {"expected_revision": preview["revision"], "product_nos": [PRODUCT_NO_A]},
        None,
    )
    assert no_key.status_code == 400

    bad_csrf = admin.client.post(
        f"/api/v1/imports/{preview['preview_id']}/diff",
        json={"expected_revision": preview["revision"]},
        headers={
            "Origin": ALLOWED_ORIGIN,
            main.CSRF_HEADER_NAME: "wrong",
            main.IDEMPOTENCY_HEADER_NAME: "idem-guard-csrf",
        },
    )
    assert bad_csrf.status_code == 403

    no_session = TestClient(main.app).post(
        f"/api/v1/imports/{preview['preview_id']}/diff",
        json={"expected_revision": preview["revision"]},
        headers={"Origin": ALLOWED_ORIGIN},
    )
    assert no_session.status_code == 401


def test_reimport_rejects_unknown_preview_and_bad_scope(admin: Admin) -> None:
    """未知预检返回 404；更新范围非法返回 422 且不写入任何记录。"""
    before = admin.counts()
    missing = admin.post(
        "/api/v1/imports/prv-unknown/diff",
        {"expected_revision": 1, "product_nos": []},
        "idem-unknown",
    )
    assert missing.status_code == 404

    setup = _import_a(admin, "scope")
    after_import = admin.counts()
    bad_scope = _reimport(
        admin,
        setup["preview"],
        [PRODUCT_NO_A],
        "supply",
        "idem-bad-scope",
        scope_id="other-scope",
    )
    assert bad_scope.status_code == 404

    bad_update_scope = _reimport(
        admin, setup["preview"], [PRODUCT_NO_A], "everything", "idem-bad-update"
    )
    assert bad_update_scope.status_code == 422
    assert bad_update_scope.json()["code"] == "INVALID_UPDATE_SCOPE"
    assert admin.counts() == after_import


# --- 三类"重复" -------------------------------------------------------


def test_request_replay_same_key_same_payload_returns_original_batch(admin: Admin) -> None:
    """请求重放：同键同载荷返回原批次，不重复建档也不排任务。"""
    setup = _import_a(admin, "replay")
    preview = setup["preview"]

    first = _reimport(admin, preview, [PRODUCT_NO_A], "supply", "idem-ri-replay")
    assert first.status_code == 200, first.text
    after_first = admin.counts()

    replay = _reimport(admin, preview, [PRODUCT_NO_A], "supply", "idem-ri-replay")
    assert replay.status_code == 200
    assert replay.json() == first.json()
    assert admin.counts() == after_first


def test_key_reuse_with_different_payload_returns_409(admin: Admin) -> None:
    """键复用冲突：同键异载荷返回 409，不写入任何记录。"""
    setup = _import_a(admin, "conflict")
    preview = setup["preview"]

    first = _reimport(admin, preview, [PRODUCT_NO_A], "supply", "idem-ri-conflict")
    assert first.status_code == 200, first.text
    after_first = admin.counts()

    conflict = _reimport(
        admin, preview, [PRODUCT_NO_A], "all", "idem-ri-conflict"
    )
    assert conflict.status_code == 409
    assert conflict.json()["code"] == "IDEMPOTENCY_CONFLICT"
    assert admin.counts() == after_first


def test_file_duplicate_with_new_key_creates_nothing(admin: Admin) -> None:
    """文件重复：换操作键重传相同资料，展示原结果，不重复建档或排任务。"""
    setup = _import_a(admin, "filedup")
    supplier_id = setup["supplier_id"]

    first = _reimport(
        admin, setup["preview"], [PRODUCT_NO_A], "supply", "idem-ri-filedup-1"
    )
    assert first.status_code == 200, first.text
    original_batch = first.json()["batch_id"]
    after_first = admin.counts()

    # 换操作键重传相同资料：重新预检（内容相同），再走再次导入。
    second_preview = _preview(
        admin, supplier_id, setup["asset_ids"], "idem-pv-filedup-2"
    )
    second = _reimport(
        admin, second_preview, [PRODUCT_NO_A], "supply", "idem-ri-filedup-2"
    )
    assert second.status_code == 200, second.text
    body = second.json()
    assert body["file_duplicate"] is True
    assert body["duplicate_of_batch_id"] == original_batch
    assert body["applied"] == {"offer_revisions": [], "observations": []}
    assert body["task_ids"] == []
    assert body["counts"]["offer_revisions"] == 0
    assert body["counts"]["observations"] == 0
    assert body["counts"]["tasks"] == 0
    # 不重复建档、不排任务、不追加任何修订。
    assert admin.counts() == after_first


def test_file_duplicate_with_new_key_and_new_asset_id_creates_nothing(admin: Admin) -> None:
    """文件重复按内容摘要识别：换 asset_id 与文件名、但内容相同，同样拦下。"""
    setup = _import_a(admin, "filedup-content")
    supplier_id = setup["supplier_id"]
    original_assets = setup["asset_ids"]

    # 内容完全相同的资料再上传一遍（不同 asset_id、不同文件名）。
    reuploaded: list[str] = []
    for item in demo_samples.scenario_files("A"):
        reuploaded.append(
            admin.assets.add(
                NORMAL_SCOPE_ID, f"copy-{item.file_name}", item.mime_type, item.data
            )
        )
    assert set(reuploaded).isdisjoint(original_assets)

    first = _reimport(
        admin, setup["preview"], [PRODUCT_NO_A], "supply", "idem-ri-content-1"
    )
    assert first.status_code == 200, first.text
    after_first = admin.counts()

    second_preview = _preview(admin, supplier_id, reuploaded, "idem-pv-content-2")
    second = _reimport(
        admin, second_preview, [PRODUCT_NO_A], "supply", "idem-ri-content-2"
    )
    assert second.status_code == 200, second.text
    assert second.json()["file_duplicate"] is True
    assert second.json()["duplicate_of_batch_id"] == first.json()["batch_id"]
    assert admin.counts() == after_first


# --- 全量与增量 -------------------------------------------------------


def test_diff_distinguishes_full_from_incremental(admin: Admin) -> None:
    """按供应商 + 货号 + 已核实规格比较：全覆盖为全量，缺行为增量。"""
    supplier_id = _supplier(admin)
    full_rows = [
        ["演示双肩背包 A", PRODUCT_NO_A, "BG-BLK-S", "黑色", "小号", 38.00, 100],
        ["演示双肩背包 A", PRODUCT_NO_A, "BG-BLK-L", "黑色", "大号", 72.50, 80],
    ]
    first_asset = _quote_asset(admin, full_rows, "full.xlsx")
    first_preview = _preview(admin, supplier_id, [first_asset], "idem-pv-full")
    assert _confirm(admin, first_preview, [PRODUCT_NO_A], "idem-cf-full").status_code == 202

    # 完全相同的资料：全量。
    full_again = _preview(admin, supplier_id, [first_asset], "idem-pv-full-2")
    diff = _diff(admin, full_again, [PRODUCT_NO_A], "idem-diff-full")
    assert diff.status_code == 200, diff.text
    plan = diff.json()["diff"]
    assert plan["classification"] == "full"
    style = plan["styles"][0]
    assert style["classification"] == "full"
    assert style["missing_existing_specs"] == []
    assert style["new_spec_count"] == 0
    assert all(spec["action"] == "same" for spec in style["specs"])

    # 只给一条行：增量，缺的那条只提示。
    partial_rows = [
        ["演示双肩背包 A", PRODUCT_NO_A, "BG-BLK-S", "黑色", "小号", 38.00, 100],
    ]
    partial_asset = _quote_asset(admin, partial_rows, "partial.xlsx")
    partial_preview = _preview(admin, supplier_id, [partial_asset], "idem-pv-partial")
    partial = _diff(admin, partial_preview, [PRODUCT_NO_A], "idem-diff-partial")
    assert partial.status_code == 200, partial.text
    partial_plan = partial.json()["diff"]
    assert partial_plan["classification"] == "incremental"
    partial_style = partial_plan["styles"][0]
    assert partial_style["classification"] == "incremental"
    assert len(partial_style["missing_existing_specs"]) == 1
    hint = partial_style["missing_existing_specs"][0]
    assert hint["external_code"] == "BG-BLK-L"
    assert hint["action"] == "hint_only"
    assert hint["reason"] == "MISSING_OLD_SKU"


def test_missing_old_sku_is_only_a_hint(admin: Admin) -> None:
    """缺少旧 SKU 只提示：不删除、不归档、不改写既有规格。"""
    supplier_id = _supplier(admin)
    rows = [
        ["演示双肩背包 A", PRODUCT_NO_A, "BG-BLK-S", "黑色", "小号", 38.00, 100],
        ["演示双肩背包 A", PRODUCT_NO_A, "BG-BLK-L", "黑色", "大号", 72.50, 80],
    ]
    first_asset = _quote_asset(admin, rows, "first.xlsx")
    first_preview = _preview(admin, supplier_id, [first_asset], "idem-pv-hint-1")
    assert _confirm(admin, first_preview, [PRODUCT_NO_A], "idem-cf-hint-1").status_code == 202
    before = admin.counts()

    partial_rows = [
        ["演示双肩背包 A", PRODUCT_NO_A, "BG-BLK-S", "黑色", "小号", 38.00, 100],
    ]
    partial_asset = _quote_asset(admin, partial_rows, "partial.xlsx")
    partial_preview = _preview(admin, supplier_id, [partial_asset], "idem-pv-hint-2")

    response = _reimport(
        admin, partial_preview, [PRODUCT_NO_A], "all", "idem-ri-hint"
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert len(body["hints"]) == 1
    assert body["hints"][0]["kind"] == "MISSING_OLD_SKU"
    assert body["hints"][0]["external_code"] == "BG-BLK-L"
    # 既有规格、SKU、商品与修订数量全部不变。
    assert admin.counts() == before


def test_identity_conflict_stays_in_staging_and_merges_nothing(admin: Admin) -> None:
    """身份冲突留在暂存区：不自动合并、不删除，且拒绝应用。"""
    supplier_id = _supplier(admin)
    rows = [
        ["演示双肩背包 A", PRODUCT_NO_A, "BG-BLK-S", "黑色", "小号", 38.00, 100],
    ]
    first_asset = _quote_asset(admin, rows, "first.xlsx")
    first_preview = _preview(admin, supplier_id, [first_asset], "idem-pv-id-1")
    assert _confirm(admin, first_preview, [PRODUCT_NO_A], "idem-cf-id-1").status_code == 202
    before = admin.counts()

    # 同一外码但选项不同：编码命中而规格冲突。
    conflict_rows = [
        ["演示双肩背包 A", PRODUCT_NO_A, "BG-BLK-S", "黑色", "大号", 38.00, 100],
    ]
    conflict_asset = _quote_asset(admin, conflict_rows, "conflict.xlsx")
    conflict_preview = _preview(admin, supplier_id, [conflict_asset], "idem-pv-id-2")

    diff = _diff(admin, conflict_preview, [PRODUCT_NO_A], "idem-diff-id")
    assert diff.status_code == 200, diff.text
    style = diff.json()["diff"]["styles"][0]
    assert style["identity_verified"] is False
    assert style["staging"][0]["rule"] == "SKU_IDENTITY"
    assert style["staging"][0]["reason"] == "SPEC_CODE_OPTIONS_MISMATCH"
    assert style["specs"][0]["action"] == "identity_conflict"

    blocked = _reimport(
        admin, conflict_preview, [PRODUCT_NO_A], "all", "idem-ri-id"
    )
    assert blocked.status_code == 422
    assert blocked.json()["code"] == "SKU_IDENTITY"
    assert blocked.json()["field_errors"][0]["rule"] == "SKU_IDENTITY"
    # 身份冲突不自动合并或删除。
    assert admin.counts() == before


def test_duplicate_option_combination_in_file_stays_in_staging(admin: Admin) -> None:
    """新资料内部选项组合重复：留在暂存区，不猜配。"""
    supplier_id = _supplier(admin)
    rows = [
        ["演示双肩背包 A", PRODUCT_NO_A, "BG-A", "黑色", "小号", 38.00, 100],
        ["演示双肩背包 A", PRODUCT_NO_A, "BG-B", "黑色", "小号", 39.00, 90],
    ]
    asset_id = _quote_asset(admin, rows, "dupe.xlsx")
    preview = _preview(admin, supplier_id, [asset_id], "idem-pv-dupe")

    diff = _diff(admin, preview, [PRODUCT_NO_A], "idem-diff-dupe")
    assert diff.status_code == 200, diff.text
    style = diff.json()["diff"]["styles"][0]
    assert style["identity_verified"] is False
    assert {item["reason"] for item in style["staging"]} >= {
        "DUPLICATE_OPTION_COMBINATION"
    }
    assert admin.counts()["skus"] == 0


def test_same_product_no_from_another_supplier_is_not_the_same_style(admin: Admin) -> None:
    """换供应商同号不是同一款：既有状态按供应商限定，不合并。"""
    supplier_one = _supplier(admin, "供应商甲")
    supplier_two = _supplier(admin, "供应商乙")
    rows = [
        ["演示双肩背包 A", PRODUCT_NO_A, "BG-BLK-S", "黑色", "小号", 38.00, 100],
    ]
    first_asset = _quote_asset(admin, rows, "one.xlsx")
    first_preview = _preview(admin, supplier_one, [first_asset], "idem-pv-sup-1")
    assert _confirm(admin, first_preview, [PRODUCT_NO_A], "idem-cf-sup-1").status_code == 202
    before = admin.counts()

    # 另一供应商用同一货号与同一外码。
    second_asset = _quote_asset(admin, rows, "two.xlsx")
    second_preview = _preview(admin, supplier_two, [second_asset], "idem-pv-sup-2")

    diff = _diff(admin, second_preview, [PRODUCT_NO_A], "idem-diff-sup")
    assert diff.status_code == 200, diff.text
    style = diff.json()["diff"]["styles"][0]
    assert style["classification"] == "new"
    assert style["product_id"] is None
    assert style["specs"][0]["action"] == "unmatched_new"
    assert style["specs"][0]["reason"] == "NO_EXISTING_STYLE"

    # 再次导入不新建任何记录。
    response = _reimport(
        admin, second_preview, [PRODUCT_NO_A], "all", "idem-ri-sup"
    )
    assert response.status_code == 200, response.text
    assert response.json()["counts"]["unmatched"] == 1
    assert admin.counts() == before


def test_unmatched_new_spec_is_reported_without_creating_anything(admin: Admin) -> None:
    """新资料含既有档案之外的规格：只列出，不新建（新建走确认导入）。"""
    supplier_id = _supplier(admin)
    rows = [
        ["演示双肩背包 A", PRODUCT_NO_A, "BG-BLK-S", "黑色", "小号", 38.00, 100],
    ]
    first_asset = _quote_asset(admin, rows, "first.xlsx")
    first_preview = _preview(admin, supplier_id, [first_asset], "idem-pv-new-1")
    assert _confirm(admin, first_preview, [PRODUCT_NO_A], "idem-cf-new-1").status_code == 202
    before = admin.counts()

    extra_rows = [
        ["演示双肩背包 A", PRODUCT_NO_A, "BG-BLK-S", "黑色", "小号", 38.00, 100],
        ["演示双肩背包 A", PRODUCT_NO_A, "BG-BLU-L", "蓝色", "大号", 72.50, 30],
    ]
    extra_asset = _quote_asset(admin, extra_rows, "extra.xlsx")
    extra_preview = _preview(admin, supplier_id, [extra_asset], "idem-pv-new-2")

    response = _reimport(admin, extra_preview, [PRODUCT_NO_A], "all", "idem-ri-new")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["counts"]["unmatched"] == 1
    assert body["unmatched"][0]["spec_code"] == "BG-BLU-L"
    assert body["applied"] == {"offer_revisions": [], "observations": []}
    assert admin.counts() == before


# --- AC3：供货修订与属性证据 -----------------------------------------


def test_price_and_stock_change_only_appends_offer_revision(admin: Admin) -> None:
    """38→42 元、100→80 件只追加供货修订，不触发无关文案再生成。"""
    supplier_id = _supplier(admin)
    rows = [
        ["演示双肩背包 A", PRODUCT_NO_A, "BG-BLK-S", "黑色", "小号", 38.00, 100],
    ]
    first_asset = _quote_asset(admin, rows, "first.xlsx")
    first_preview = _preview(admin, supplier_id, [first_asset], "idem-pv-supply-1")
    assert _confirm(
        admin, first_preview, [PRODUCT_NO_A], "idem-cf-supply-1"
    ).status_code == 202
    before = admin.counts()

    changed_rows = [
        ["演示双肩背包 A", PRODUCT_NO_A, "BG-BLK-S", "黑色", "小号", 42.00, 80],
    ]
    changed_asset = _quote_asset(admin, changed_rows, "changed.xlsx")
    changed_preview = _preview(admin, supplier_id, [changed_asset], "idem-pv-supply-2")

    diff = _diff(admin, changed_preview, [PRODUCT_NO_A], "idem-diff-supply")
    assert diff.status_code == 200, diff.text
    spec = diff.json()["diff"]["styles"][0]["specs"][0]
    assert spec["action"] == "supply_change"
    assert spec["old"] == {"price": "38.00", "stock": 100}
    assert spec["new"] == {"price": "42.00", "stock": 80}
    assert {item["field"] for item in spec["changes"]} == {
        "supplier_purchase_price",
        "stock_quantity",
    }

    response = _reimport(
        admin, changed_preview, [PRODUCT_NO_A], "supply", "idem-ri-supply"
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["counts"]["offer_revisions"] == 1
    assert body["counts"]["tasks"] == 0
    assert body["task_ids"] == []
    assert body["regeneration"]["triggered"] is False

    after = admin.counts()
    # 只追加一条供货修订：不新建商品、SKU、货源款、货源规格，也不排任何任务。
    assert after["products"] == before["products"]
    assert after["skus"] == before["skus"]
    assert after["supplier_products"] == before["supplier_products"]
    assert after["supplier_skus"] == before["supplier_skus"]
    assert after["offer_revisions"] == before["offer_revisions"] + 1
    assert after["tasks"] == before["tasks"]

    revision = body["applied"]["offer_revisions"][0]
    assert revision["changes"][0]["old"] == "38.00"
    assert revision["changes"][0]["new"] == "42.00"
    stored = admin.links.revisions[(NORMAL_SCOPE_ID, revision["offer_revision_id"])]
    assert stored.price == "42.00"
    assert stored.stock == 80


def test_supply_scope_does_not_touch_attribute_observations(admin: Admin) -> None:
    """只选供货范围时，属性证据一条都不写。"""
    setup = _import_a(admin, "supply-only")
    supplier_id = setup["supplier_id"]
    before = admin.counts()

    changed_rows = [list(row) for row in demo_samples.QUOTE_A_ROWS]
    changed_rows[0][5] = 42.00
    changed_rows[0][6] = 80
    changed_asset = _quote_asset(admin, changed_rows, "changed.xlsx")
    changed_preview = _preview(
        admin, supplier_id, [changed_asset], "idem-pv-supply-only-2"
    )

    response = _reimport(
        admin,
        changed_preview,
        [PRODUCT_NO_A],
        "supply",
        "idem-ri-supply-only",
        attribute_observations=[_weight_observation("580")],
    )
    assert response.status_code == 200, response.text
    assert response.json()["counts"]["offer_revisions"] == 1
    assert response.json()["counts"]["observations"] == 0
    assert admin.counts()["observations"] == before["observations"]


def test_weight_change_keeps_both_evidence_and_waits_for_review(admin: Admin) -> None:
    """520→580 g 保留两份证据并列出受影响属性，等待复核，不自动覆盖。"""
    setup = _import_a(admin, "weight")
    supplier_id = setup["supplier_id"]

    # 先记录一条 520 g 的已确认取值。
    first = _reimport(
        admin,
        setup["preview"],
        [PRODUCT_NO_A],
        "attributes",
        "idem-ri-weight-1",
        attribute_observations=[_weight_observation("520")],
    )
    assert first.status_code == 200, first.text
    assert first.json()["counts"]["observations"] == 1
    recorded = admin.reimport.observations[0]
    assert recorded["value"] == "520"
    assert recorded["status"] == "recorded"

    # 新资料给 580 g：两份证据都保留，等待复核。
    changed_rows = [list(row) for row in demo_samples.QUOTE_A_ROWS]
    changed_rows[0][5] = 42.00
    changed_rows[0][6] = 80
    changed_asset = _quote_asset(admin, changed_rows, "changed.xlsx")
    changed_preview = _preview(admin, supplier_id, [changed_asset], "idem-pv-weight-2")

    second = _reimport(
        admin,
        changed_preview,
        [PRODUCT_NO_A],
        "all",
        "idem-ri-weight-2",
        attribute_observations=[_weight_observation("580")],
    )
    assert second.status_code == 200, second.text
    body = second.json()

    # 两份证据都保留：520 g 未被覆盖。
    values = [
        record["value"]
        for record in admin.reimport.observations
        if record["attribute_code"] == "net_weight"
    ]
    assert sorted(values) == ["520", "580"]
    statuses = {
        record["value"]: record["status"]
        for record in admin.reimport.observations
        if record["attribute_code"] == "net_weight"
    }
    assert statuses == {"520": "recorded", "580": "pending_review"}

    # 列出受影响属性并等待复核。
    assert body["counts"]["pending_review"] == 1
    conflict = body["pending_review"][0]
    assert conflict["rule"] == "ATTRIBUTE_EVIDENCE"
    assert conflict["reason"] == "ATTRIBUTE_CONFLICT"
    assert conflict["requires_review"] is True
    assert conflict["action"] == "keep_both"
    assert conflict["affected_attributes"] == ["net_weight"]
    assert conflict["existing"]["value"] == "520"
    assert conflict["incoming"]["value"] == "580"
    assert conflict["status"] == "pending_review"

    # 不触发任何再生成任务。
    assert body["task_ids"] == []
    assert body["regeneration"]["triggered"] is False


def test_same_weight_evidence_is_not_recorded_twice(admin: Admin) -> None:
    """同一取值与口径的证据重复上传：不重复登记，也不报冲突。"""
    setup = _import_a(admin, "weight-same")

    first = _reimport(
        admin,
        setup["preview"],
        [PRODUCT_NO_A],
        "attributes",
        "idem-ri-ws-1",
        attribute_observations=[_weight_observation("520")],
    )
    assert first.status_code == 200, first.text
    assert first.json()["counts"]["observations"] == 1
    after_first = admin.counts()

    second = _reimport(
        admin,
        setup["preview"],
        [PRODUCT_NO_A],
        "attributes",
        "idem-ri-ws-2",
        attribute_observations=[_weight_observation("520")],
    )
    assert second.status_code == 200, second.text
    assert second.json()["counts"]["observations"] == 0
    assert second.json()["counts"]["pending_review"] == 0
    assert admin.counts() == after_first


def test_numeric_equivalent_weight_is_not_a_conflict(admin: Admin) -> None:
    """520 与 520.0 是同一取值：不报冲突，也不重复登记。"""
    setup = _import_a(admin, "weight-numeric")

    first = _reimport(
        admin,
        setup["preview"],
        [PRODUCT_NO_A],
        "attributes",
        "idem-ri-wn-1",
        attribute_observations=[_weight_observation("520")],
    )
    assert first.status_code == 200, first.text

    second = _reimport(
        admin,
        setup["preview"],
        [PRODUCT_NO_A],
        "attributes",
        "idem-ri-wn-2",
        attribute_observations=[_weight_observation("520.0")],
    )
    assert second.status_code == 200, second.text
    assert second.json()["counts"]["pending_review"] == 0
    assert second.json()["counts"]["observations"] == 0
    assert len(admin.reimport.observations) == 1


def test_attribute_observation_scope_unresolved_is_not_guessed(admin: Admin) -> None:
    """属性观测无法唯一匹配到既有规格：不猜配，应用被拒绝。"""
    setup = _import_a(admin, "weight-unresolved")
    before = admin.counts()

    unresolved = _reimport(
        admin,
        setup["preview"],
        [PRODUCT_NO_A],
        "attributes",
        "idem-ri-unresolved",
        attribute_observations=[
            {
                "supplier_product_no": PRODUCT_NO_A,
                "spec_code": "NOT-EXIST",
                "options": [],
                "attribute_code": "net_weight",
                "value": "600",
                "unit": "g",
            }
        ],
    )
    assert unresolved.status_code == 422
    assert unresolved.json()["code"] == "ATTRIBUTE_EVIDENCE"
    assert unresolved.json()["field_errors"][0]["reason"] == "ATTRIBUTE_SCOPE_UNRESOLVED"
    assert admin.counts() == before


def test_style_level_observation_is_recorded_without_sku(admin: Admin) -> None:
    """款式通用属性不落到具体规格：仍可记录，且不猜配到任何 SKU。"""
    setup = _import_a(admin, "weight-style")

    response = _reimport(
        admin,
        setup["preview"],
        [PRODUCT_NO_A],
        "attributes",
        "idem-ri-style",
        attribute_observations=[
            {
                "supplier_product_no": PRODUCT_NO_A,
                "spec_code": None,
                "options": [],
                "attribute_code": "material",
                "value": "尼龙",
                "unit": None,
            }
        ],
    )
    assert response.status_code == 200, response.text
    assert response.json()["counts"]["observations"] == 1
    record = admin.reimport.observations[-1]
    assert record["supplier_sku_id"] is None
    assert record["attribute_code"] == "material"


# --- AC4：自动验证场景 -----------------------------------------------


def test_duplicate_upload_partial_update_and_other_supplier_keep_five_skus(
    admin: Admin,
) -> None:
    """重复上传 A、部分行更新、换供应商同号之后：仍为五条实际 SKU，无额外重复任务。"""
    setup = _import_a(admin, "ac4")
    supplier_id = setup["supplier_id"]
    after_import = admin.counts()
    assert after_import["skus"] == 5
    assert after_import["tasks"] == 1
    assert setup["body"]["items"][0]["sku_count"] == 5

    # 1. 重复上传 A（同键重放）。
    replay = _reimport(
        admin, setup["preview"], [PRODUCT_NO_A], "supply", "idem-ac4-replay"
    )
    assert replay.status_code == 200, replay.text
    assert admin.counts() == after_import

    # 2. 换键重传相同资料（文件重复）。
    duplicate_preview = _preview(admin, supplier_id, setup["asset_ids"], "idem-pv-ac4-dup")
    duplicate = _reimport(
        admin, duplicate_preview, [PRODUCT_NO_A], "supply", "idem-ac4-dup"
    )
    assert duplicate.status_code == 200, duplicate.text
    assert duplicate.json()["file_duplicate"] is True
    assert admin.counts() == after_import

    # 3. 部分行更新：只有黑色小号变化，其余四行不变。
    changed_rows = [list(row) for row in demo_samples.QUOTE_A_ROWS]
    changed_rows[0][5] = 42.00
    changed_rows[0][6] = 80
    changed_asset = _quote_asset(admin, changed_rows, "partial-update.xlsx")
    changed_preview = _preview(admin, supplier_id, [changed_asset], "idem-pv-ac4-change")

    diff = _diff(admin, changed_preview, [PRODUCT_NO_A], "idem-diff-ac4")
    assert diff.status_code == 200, diff.text
    specs = diff.json()["diff"]["styles"][0]["specs"]
    changed = [spec for spec in specs if spec["action"] == "supply_change"]
    same = [spec for spec in specs if spec["action"] == "same"]
    assert len(changed) == 1
    assert changed[0]["spec_code"] == SPEC_BLK_S
    assert len(same) == 4
    assert diff.json()["diff"]["counts"]["supply_changes"] == 1

    applied = _reimport(
        admin, changed_preview, [PRODUCT_NO_A], "supply", "idem-ac4-change"
    )
    assert applied.status_code == 200, applied.text
    assert applied.json()["counts"]["offer_revisions"] == 1
    assert applied.json()["counts"]["tasks"] == 0

    # 仅变化范围产生新修订：只有黑色小号多一条修订。
    after_change = admin.counts()
    assert after_change["skus"] == 5
    assert after_change["products"] == after_import["products"]
    assert after_change["supplier_skus"] == after_import["supplier_skus"]
    assert after_change["offer_revisions"] == after_import["offer_revisions"] + 1
    assert after_change["tasks"] == after_import["tasks"]
    revision = applied.json()["applied"]["offer_revisions"][0]
    assert revision["supplier_sku_id"] == changed[0]["supplier_sku_id"]
    assert revision["changes"][0]["old"] == "58.00"
    assert revision["changes"][0]["new"] == "42.00"

    # 4. 换供应商同号：不是同一款，不合并、不新建。
    other_supplier = _supplier(admin, "供应商乙")
    other_asset = _quote_asset(admin, [list(row) for row in demo_samples.QUOTE_A_ROWS], "other.xlsx")
    other_preview = _preview(admin, other_supplier, [other_asset], "idem-pv-ac4-other")
    other = _reimport(admin, other_preview, [PRODUCT_NO_A], "all", "idem-ac4-other")
    assert other.status_code == 200, other.text
    assert other.json()["counts"]["unmatched"] == 5
    assert other.json()["counts"]["offer_revisions"] == 0

    final = admin.counts()
    assert final["skus"] == 5
    assert final["products"] == after_import["products"]
    assert final["supplier_products"] == after_import["supplier_products"]
    assert final["supplier_skus"] == after_import["supplier_skus"]
    # 没有额外重复任务：始终只有确认导入那一条。
    assert final["tasks"] == after_import["tasks"] == 1

    # 蓝色只有大号：从未凭空多出蓝色小号。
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


def test_diff_is_read_only(admin: Admin) -> None:
    """差异核对只读：不创建或修改任何记录。"""
    setup = _import_a(admin, "readonly")
    before = admin.counts()

    response = _diff(
        admin,
        setup["preview"],
        [PRODUCT_NO_A],
        "idem-diff-readonly",
        attribute_observations=[_weight_observation("580")],
    )
    assert response.status_code == 200, response.text
    assert response.json()["note"]
    assert admin.counts() == before
    assert admin.reimport.observations == []
    assert admin.reimport.ledgers == {}


def test_reimport_with_none_scope_writes_nothing(admin: Admin) -> None:
    """更新范围为 none：只核对，不写入任何记录，也不产生批次。"""
    setup = _import_a(admin, "none-scope")
    before = admin.counts()

    response = _reimport(
        admin, setup["preview"], [PRODUCT_NO_A], "none", "idem-ri-none"
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["batch_id"] is None
    assert body["counts"]["offer_revisions"] == 0
    assert body["counts"]["tasks"] == 0
    assert admin.counts() == before
    assert admin.reimport.ledgers == {}


def test_reimport_requires_explicit_selection(admin: Admin) -> None:
    """再次导入必须至少明确选择一个款式。"""
    setup = _import_a(admin, "selection")
    before = admin.counts()

    response = _reimport(admin, setup["preview"], [], "all", "idem-ri-empty")
    assert response.status_code == 422
    assert response.json()["code"] == "EMPTY_SELECTION"
    assert admin.counts() == before

    unknown = _reimport(
        admin, setup["preview"], ["NOT-IN-PLAN"], "all", "idem-ri-unknown-no"
    )
    assert unknown.status_code == 422
    assert unknown.json()["code"] == "UNKNOWN_PRODUCT_NO"
    assert admin.counts() == before


def test_reimport_rejects_stale_revision(admin: Admin) -> None:
    """预检修订过期时拒绝，不写入任何记录。"""
    setup = _import_a(admin, "stale")
    before = admin.counts()

    response = admin.post(
        f"/api/v1/imports/{setup['preview']['preview_id']}/reimport",
        {
            "expected_revision": int(setup["preview"]["revision"]) + 1,
            "product_nos": [PRODUCT_NO_A],
            "update_scope": "all",
        },
        "idem-ri-stale",
    )
    assert response.status_code == 409
    assert response.json()["code"] == "STALE_PREVIEW"
    assert admin.counts() == before
