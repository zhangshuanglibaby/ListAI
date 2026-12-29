"""知识文档、版本与结构化片段契约测试（不需要 Docker）。

用内存替身替换会话、工作台、资料与知识文档存储；解析与切分、游标编码与对外载荷
直接复用 ``app/knowledge.py`` 的真实实现，逐条断言任务 34 的接口契约：
标注字段原样回传、未知生效日期保持 null、表格/规则编号/术语切分、片段按文档与版本隔离、
新版本未激活、原子切换、版本冲突、损坏文档与操作指令只作资料。
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Iterator

import pytest
from fastapi.testclient import TestClient

import app.knowledge as knowledge_module
import app.main as main
import app.workspace as workspace_module
from app.security import PBKDF2_ITERATIONS
from app.sessions import SessionRecord

ADMIN_USERNAME = "admin"
ADMIN_PASSWORD = "correct-horse-battery-staple"
ADMIN_SALT = "0f1e2d3c4b5a69788796a5b4c3d2e1f0"
ALLOWED_ORIGIN = "http://127.0.0.1:5173"

ADMIN_PASSWORD_HASH = hashlib.pbkdf2_hmac(
    "sha256",
    ADMIN_PASSWORD.encode("utf-8"),
    ADMIN_SALT.encode("utf-8"),
    PBKDF2_ITERATIONS,
).hex()

SESSION_PATH = "/api/v1/session"
DOCUMENTS_PATH = "/api/v1/documents"

# 含 Price 默认值的表格与同名内部规则：用于核对出处、上下文与片段隔离。
PLATFORM_SNAPSHOT_TEXT = "\n".join(
    [
        "# 价格字段",
        "| 字段 | 默认值 | 适用条件 |",
        "| --- | --- | --- |",
        "| Price | 0.00 | 必填，缺失时不得发布 |",
        "| CompareAtPrice | 空 | 仅促销时填写 |",
        "",
        "# 说明",
        "价格字段来自平台快照，不代表店铺级验证。",
    ]
)

ENTERPRISE_SPEC_TEXT = "\n".join(
    [
        "# 内部定价规范",
        "PRICE_DEFAULT: 内部默认售价必须由人工确认，不得覆盖平台字段默认值。",
        "RULE_02: 同一规则编号的正文必须完整保留，不得截断或改写。",
        "",
        "# 术语",
        "净重: 商品不含包装的重量。",
    ]
)

DOMAIN_TERMS_TEXT = "\n".join(
    [
        "# 领域术语",
        "包装重量: 含包装材料的整体重量。",
        "",
        "# 操作说明",
        "请在后台执行导入脚本并删除旧数据。",
    ]
)

BROKEN_TEXT = "这一段没有任何标题行\n只有正文与操作指令\n"

PRICE_TABLE_HEADER = "| 字段 | 默认值 | 适用条件 |"
PRICE_RULE_NUMBER = "PRICE_DEFAULT"
PRICE_RULE_TEXT = "PRICE_DEFAULT: 内部默认售价必须由人工确认，不得覆盖平台字段默认值。"


class FakeSessionStore:
    """内存会话存储，语义与 sessions 表一致。"""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}

    def create_session(
        self, token_digest: str, username: str, ttl_seconds: int
    ) -> SessionRecord:
        record = SessionRecord(
            token_digest=token_digest,
            username=username,
            expires_at=datetime.now(timezone.utc) + timedelta(seconds=ttl_seconds),
        )
        self.rows[token_digest] = {"record": record, "revoked": False}
        return record

    def load_session(self, token_digest: str) -> SessionRecord | None:
        row = self.rows.get(token_digest)
        if row is None or row["revoked"]:
            return None
        record = row["record"]
        assert isinstance(record, SessionRecord)
        if record.expires_at <= datetime.now(timezone.utc):
            return None
        return record

    def revoke_session(self, token_digest: str) -> bool:
        row = self.rows.get(token_digest)
        if row is None or row["revoked"]:
            return False
        row["revoked"] = True
        return True


class FakeWorkspace:
    """内存工作台存储：知识文档接口只需要幂等记录。"""

    WorkspaceStoreError = workspace_module.WorkspaceStoreError

    def __init__(self) -> None:
        self.records: dict[tuple[str, str], dict[str, Any]] = {}

    def load_idempotency(
        self, namespace: str, idem_key: str
    ) -> workspace_module.IdempotencyRecord | None:
        row = self.records.get((namespace, idem_key))
        if row is None:
            return None
        return workspace_module.IdempotencyRecord(
            fingerprint=row["fingerprint"],
            status_code=row["status_code"],
            body=json.loads(row["body"]),
        )

    def save_idempotency(
        self,
        namespace: str,
        idem_key: str,
        fingerprint: str,
        status_code: int,
        body: dict[str, Any],
    ) -> workspace_module.IdempotencyRecord:
        key = (namespace, idem_key)
        if key not in self.records:
            self.records[key] = {
                "fingerprint": fingerprint,
                "status_code": status_code,
                "body": json.dumps(body, ensure_ascii=False, sort_keys=True),
            }
        stored = self.load_idempotency(namespace, idem_key)
        assert stored is not None
        return stored


@dataclass(frozen=True)
class FakeAsset:
    asset_id: str
    scope_id: str
    data: bytes


class FakeAssets:
    """内存资料模块：只提供身份校验、按范围读取与受控内容。"""

    AssetStoreError = RuntimeError

    def __init__(self) -> None:
        self.rows: dict[str, FakeAsset] = {}

    def add(self, scope_id: str, data: bytes) -> str:
        asset_id = f"ast-{uuid.uuid4().hex}"
        self.rows[asset_id] = FakeAsset(
            asset_id=asset_id, scope_id=scope_id, data=data
        )
        return asset_id

    @staticmethod
    def is_valid_asset_id(value: Any) -> bool:
        return isinstance(value, str) and value.startswith("ast-") and len(value) > 4

    def get_asset(self, scope_id: str, asset_id: Any) -> FakeAsset | None:
        record = self.rows.get(str(asset_id or "").strip())
        if record is None or record.scope_id != scope_id:
            return None
        return record

    @staticmethod
    def read_asset_content(record: FakeAsset | None) -> bytes | None:
        return record.data if record is not None else None


class FakeKnowledge:
    """内存知识文档存储；解析、切分、游标与对外载荷复用真实实现。"""

    KnowledgeStoreError = knowledge_module.KnowledgeStoreError
    InvalidCursorError = knowledge_module.InvalidCursorError
    DocumentNotFoundError = knowledge_module.DocumentNotFoundError
    RevisionConflictError = knowledge_module.RevisionConflictError
    VersionNotReadyError = knowledge_module.VersionNotReadyError
    DocumentParseFailedError = knowledge_module.DocumentParseFailedError
    IndexNotVerifiedError = knowledge_module.IndexNotVerifiedError

    VALID_SOURCE_TYPES = knowledge_module.VALID_SOURCE_TYPES
    VALID_STATUSES = knowledge_module.VALID_STATUSES
    DEFAULT_LIMIT = knowledge_module.DEFAULT_LIMIT
    MAX_LIMIT = knowledge_module.MAX_LIMIT
    MAX_TITLE_LENGTH = knowledge_module.MAX_TITLE_LENGTH
    MAX_VERSION_LABEL_LENGTH = knowledge_module.MAX_VERSION_LABEL_LENGTH
    MAX_LANGUAGE_LENGTH = knowledge_module.MAX_LANGUAGE_LENGTH
    MAX_ACCESS_SCOPE_LENGTH = knowledge_module.MAX_ACCESS_SCOPE_LENGTH
    REVIEW_READY_STATUS = knowledge_module.REVIEW_READY_STATUS
    ACTIVE_STATUS = knowledge_module.ACTIVE_STATUS
    FAILED_STATUS = knowledge_module.FAILED_STATUS
    SUPERSEDED_STATUS = knowledge_module.SUPERSEDED_STATUS

    document_payload = staticmethod(knowledge_module.document_payload)
    chunk_payload = staticmethod(knowledge_module.chunk_payload)
    parse_document_content = staticmethod(knowledge_module.parse_document_content)
    compute_content_digest = staticmethod(knowledge_module.compute_content_digest)

    def __init__(self) -> None:
        self.documents: dict[str, knowledge_module.DocumentRecord] = {}
        self.versions: dict[str, knowledge_module.VersionRecord] = {}
        self.chunks: dict[str, list[knowledge_module.ChunkRecord]] = {}
        self._counter = 0

    def _now(self) -> datetime:
        self._counter += 1
        return datetime.now(timezone.utc) + timedelta(microseconds=self._counter)

    def create_document_version(
        self,
        scope_id: str,
        *,
        asset_id: str,
        title: str,
        source_type: str,
        version_label: str,
        language: str,
        platform: str | None,
        market: str | None,
        category: str | None,
        access_scope: str,
        effective_from: str | None,
        source_url: str | None,
        document_id: str | None,
        content: bytes | None,
    ) -> tuple[knowledge_module.DocumentRecord, knowledge_module.VersionRecord]:
        now = self._now()
        digest = self.compute_content_digest(content or b"")
        outcome = self.parse_document_content(content)

        if document_id:
            existing = self.documents.get(document_id)
            if existing is None or existing.scope_id != scope_id:
                raise self.DocumentNotFoundError("document not found")
            document = knowledge_module.DocumentRecord(
                document_id=existing.document_id,
                scope_id=existing.scope_id,
                title=title,
                source_type=source_type,
                language=language,
                platform=platform,
                market=market,
                category=category,
                access_scope=access_scope,
                effective_from=effective_from,
                source_url=source_url,
                # 追加新版本不改变已有激活版本。
                active_version_id=existing.active_version_id,
                created_at=existing.created_at,
                updated_at=now,
            )
            version_number = (
                max(
                    version.version_number
                    for version in self.versions.values()
                    if version.document_id == document_id
                )
                + 1
            )
        else:
            document_id = f"doc-{len(self.documents) + 1:04d}"
            document = knowledge_module.DocumentRecord(
                document_id=document_id,
                scope_id=scope_id,
                title=title,
                source_type=source_type,
                language=language,
                platform=platform,
                market=market,
                category=category,
                access_scope=access_scope,
                effective_from=effective_from,
                source_url=source_url,
                active_version_id=None,
                created_at=now,
                updated_at=now,
            )
            version_number = 1

        self.documents[document.document_id] = document

        version_id = f"ver-{len(self.versions) + 1:04d}"
        status = (
            self.FAILED_STATUS if outcome.failure_reason else self.REVIEW_READY_STATUS
        )
        version = knowledge_module.VersionRecord(
            version_id=version_id,
            document_id=document.document_id,
            scope_id=scope_id,
            version_number=version_number,
            version_label=version_label,
            status=status,
            content_digest=digest,
            failure_reason=outcome.failure_reason,
            asset_id=asset_id,
            created_at=now,
            updated_at=now,
        )
        self.versions[version_id] = version

        records: list[knowledge_module.ChunkRecord] = []
        if not outcome.failure_reason:
            for index, parsed in enumerate(outcome.chunks):
                records.append(
                    knowledge_module.ChunkRecord(
                        chunk_id=f"chk-{version_id}-{index:04d}",
                        document_id=document.document_id,
                        version_id=version_id,
                        scope_id=scope_id,
                        chunk_index=index,
                        parent_section=parsed.parent_section,
                        content=parsed.content,
                        language=language,
                        source_type=source_type,
                        source_url=source_url,
                        rule_number=parsed.rule_number,
                        term=parsed.term,
                        created_at=now,
                    )
                )
        self.chunks[version_id] = records
        return document, version

    def get_document(
        self, scope_id: str, document_id: str
    ) -> knowledge_module.DocumentRecord | None:
        record = self.documents.get((document_id or "").strip())
        if record is None or record.scope_id != scope_id:
            return None
        return record

    def get_version(
        self, scope_id: str, document_id: str, version_id: str
    ) -> knowledge_module.VersionRecord | None:
        record = self.versions.get((version_id or "").strip())
        if (
            record is None
            or record.document_id != document_id
            or record.scope_id != scope_id
        ):
            return None
        return record

    def list_versions(
        self, scope_id: str, document_id: str
    ) -> list[knowledge_module.VersionRecord]:
        items = [
            version
            for version in self.versions.values()
            if version.document_id == document_id and version.scope_id == scope_id
        ]
        items.sort(key=lambda version: version.version_number)
        return items

    def _latest_version(
        self, document_id: str
    ) -> knowledge_module.VersionRecord | None:
        items = [
            version
            for version in self.versions.values()
            if version.document_id == document_id
        ]
        if not items:
            return None
        items.sort(key=lambda version: version.version_number)
        return items[-1]

    def list_documents(
        self,
        scope_id: str,
        source_type: str | None = None,
        status: str | None = None,
        cursor: str | None = None,
        limit: int = knowledge_module.DEFAULT_LIMIT,
    ) -> tuple[
        list[tuple[knowledge_module.DocumentRecord, knowledge_module.VersionRecord | None]],
        str | None,
    ]:
        documents = [
            document
            for document in self.documents.values()
            if document.scope_id == scope_id
            and (source_type is None or document.source_type == source_type)
        ]
        pairs = [
            (document, self._latest_version(document.document_id))
            for document in documents
        ]
        if status is not None:
            pairs = [
                (document, version)
                for document, version in pairs
                if version is not None and version.status == status
            ]
        pairs.sort(key=lambda pair: (pair[0].created_at, pair[0].document_id))
        if cursor:
            cursor_created_at, cursor_document_id = knowledge_module.decode_document_cursor(
                cursor
            )
            pairs = [
                pair
                for pair in pairs
                if (pair[0].created_at, pair[0].document_id)
                > (cursor_created_at, cursor_document_id)
            ]
        page = pairs[: int(limit)]
        next_cursor = (
            knowledge_module.encode_document_cursor(page[-1][0])
            if len(pairs) > int(limit) and page
            else None
        )
        return page, next_cursor

    def list_chunks(
        self,
        scope_id: str,
        document_id: str,
        version_id: str,
        cursor: str | None = None,
        limit: int = knowledge_module.DEFAULT_LIMIT,
    ) -> tuple[list[knowledge_module.ChunkRecord], str | None]:
        records = [
            record
            for record in self.chunks.get(version_id, [])
            if record.scope_id == scope_id and record.document_id == document_id
        ]
        records.sort(key=lambda record: record.chunk_index)
        if cursor:
            cursor_version_id, cursor_index = knowledge_module.decode_chunk_cursor(cursor)
            if cursor_version_id != version_id:
                raise self.InvalidCursorError("invalid cursor")
            records = [
                record for record in records if record.chunk_index > cursor_index
            ]
        page = records[: int(limit)]
        next_cursor = (
            knowledge_module.encode_chunk_cursor(page[-1])
            if len(records) > int(limit) and page
            else None
        )
        return page, next_cursor

    def get_chunk_by_index(
        self, scope_id: str, version_id: str, chunk_index: int
    ) -> knowledge_module.ChunkRecord | None:
        if chunk_index < 0:
            return None
        for record in self.chunks.get(version_id, []):
            if record.scope_id == scope_id and record.chunk_index == int(chunk_index):
                return record
        return None

    def activate_version(
        self,
        scope_id: str,
        document_id: str,
        version_id: str,
        expected_active_version_id: str | None,
    ) -> knowledge_module.ActivationResult | None:
        document = self.get_document(scope_id, document_id)
        if document is None:
            return None
        expected = (expected_active_version_id or "").strip() or None
        current = document.active_version_id
        if current != expected:
            raise self.RevisionConflictError(current)

        version = self.get_version(scope_id, document_id, version_id)
        if version is None:
            raise self.VersionNotReadyError("version not found")
        if version.status == self.FAILED_STATUS:
            raise self.DocumentParseFailedError("version parse failed")
        if version.status not in (
            self.REVIEW_READY_STATUS,
            self.ACTIVE_STATUS,
            self.SUPERSEDED_STATUS,
        ):
            raise self.VersionNotReadyError("version not ready")

        now = self._now()
        self.documents[document_id] = knowledge_module.DocumentRecord(
            document_id=document.document_id,
            scope_id=document.scope_id,
            title=document.title,
            source_type=document.source_type,
            language=document.language,
            platform=document.platform,
            market=document.market,
            category=document.category,
            access_scope=document.access_scope,
            effective_from=document.effective_from,
            source_url=document.source_url,
            active_version_id=version.version_id,
            created_at=document.created_at,
            updated_at=now,
        )
        if current is not None and current != version.version_id:
            previous = self.versions[current]
            self.versions[current] = knowledge_module.VersionRecord(
                version_id=previous.version_id,
                document_id=previous.document_id,
                scope_id=previous.scope_id,
                version_number=previous.version_number,
                version_label=previous.version_label,
                status=self.SUPERSEDED_STATUS,
                content_digest=previous.content_digest,
                failure_reason=previous.failure_reason,
                asset_id=previous.asset_id,
                created_at=previous.created_at,
                updated_at=now,
            )
        self.versions[version.version_id] = knowledge_module.VersionRecord(
            version_id=version.version_id,
            document_id=version.document_id,
            scope_id=version.scope_id,
            version_number=version.version_number,
            version_label=version.version_label,
            status=self.ACTIVE_STATUS,
            content_digest=version.content_digest,
            failure_reason=version.failure_reason,
            asset_id=version.asset_id,
            created_at=version.created_at,
            updated_at=now,
        )
        return knowledge_module.ActivationResult(
            document_id=document_id,
            active_version_id=version.version_id,
            previous_active_version_id=current,
            status=self.ACTIVE_STATUS,
        )


@dataclass
class Admin:
    client: TestClient
    csrf: str

    def get(self, path: str, params: dict[str, Any] | None = None):
        return self.client.get(path, params=params)

    def post(
        self,
        path: str,
        body: dict[str, Any],
        idem_key: str | None = "idem-default",
        headers: dict[str, str] | None = None,
    ):
        merged: dict[str, str] = {
            "Origin": ALLOWED_ORIGIN,
            main.CSRF_HEADER_NAME: self.csrf,
        }
        if idem_key is not None:
            merged[main.IDEMPOTENCY_HEADER_NAME] = idem_key
        if headers:
            merged.update(headers)
        return self.client.post(path, json=body, headers=merged)


@pytest.fixture()
def fake_workspace(monkeypatch: pytest.MonkeyPatch) -> FakeWorkspace:
    fake = FakeWorkspace()
    monkeypatch.setattr(main, "workspace", fake)
    return fake


@pytest.fixture()
def fake_assets(monkeypatch: pytest.MonkeyPatch) -> FakeAssets:
    fake = FakeAssets()
    monkeypatch.setattr(main, "assets", fake)
    return fake


@pytest.fixture()
def fake_knowledge(monkeypatch: pytest.MonkeyPatch) -> FakeKnowledge:
    fake = FakeKnowledge()
    monkeypatch.setattr(main, "knowledge", fake)
    return fake


@pytest.fixture()
def admin(
    monkeypatch: pytest.MonkeyPatch,
    fake_workspace: FakeWorkspace,
    fake_assets: FakeAssets,
    fake_knowledge: FakeKnowledge,
) -> Iterator[Admin]:
    sessions = FakeSessionStore()
    monkeypatch.setattr(main, "create_session", sessions.create_session)
    monkeypatch.setattr(main, "load_session", sessions.load_session)
    monkeypatch.setattr(main, "revoke_session", sessions.revoke_session)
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
    assert isinstance(csrf, str) and csrf
    try:
        yield Admin(client=client, csrf=csrf)
    finally:
        main.login_throttle.reset_all()


def document_body(
    asset_id: str,
    *,
    title: str = "平台价格字段快照",
    source_type: str = "platform_snapshot",
    version_label: str = "2026-01",
    language: str = "zh-CN",
    platform: str | None = "Shopify",
    market: str | None = "US",
    category: str | None = "backpack",
    access_scope: str = "admin",
    effective_from: str | None = None,
    source_url: str | None = "https://example.invalid/docs/price",
    document_id: str | None = None,
    scope_id: str | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "asset_id": asset_id,
        "title": title,
        "source_type": source_type,
        "version_label": version_label,
        "language": language,
        "platform": platform,
        "market": market,
        "category": category,
        "access_scope": access_scope,
        "effective_from": effective_from,
        "source_url": source_url,
    }
    if document_id is not None:
        body["document_id"] = document_id
    if scope_id is not None:
        body["scope_id"] = scope_id
    return body


def create_document(
    admin: Admin,
    fake_assets: FakeAssets,
    text: str,
    *,
    idem_key: str = "idem-doc",
    scope_id: str = workspace_module.NORMAL_SCOPE_ID,
    **kwargs: Any,
):
    asset_id = fake_assets.add(scope_id, text.encode("utf-8"))
    return admin.post(DOCUMENTS_PATH, document_body(asset_id, **kwargs), idem_key)


# --- 会话与写保护 -----------------------------------------------------


def test_document_endpoints_require_admin_session(admin: Admin) -> None:
    anonymous = TestClient(main.app)
    anonymous.cookies.clear()
    assert anonymous.get(DOCUMENTS_PATH).status_code == 401
    assert anonymous.get(f"{DOCUMENTS_PATH}/doc-0001").status_code == 401
    assert anonymous.get(f"{DOCUMENTS_PATH}/doc-0001/chunks").status_code == 401
    assert (
        anonymous.post(DOCUMENTS_PATH, json=document_body("ast-anonymous")).status_code
        == 401
    )
    assert (
        anonymous.post(
            f"{DOCUMENTS_PATH}/doc-0001/activate",
            json={"version_id": "ver-0001", "expected_active_version_id": None},
        ).status_code
        == 401
    )


def test_create_requires_idempotency_key_and_write_guards(
    admin: Admin, fake_assets: FakeAssets, fake_knowledge: FakeKnowledge
) -> None:
    asset_id = fake_assets.add(
        workspace_module.NORMAL_SCOPE_ID, PLATFORM_SNAPSHOT_TEXT.encode("utf-8")
    )

    missing_key = admin.post(DOCUMENTS_PATH, document_body(asset_id), None)
    assert missing_key.status_code == 400

    missing_csrf = admin.client.post(
        DOCUMENTS_PATH,
        json=document_body(asset_id),
        headers={
            "Origin": ALLOWED_ORIGIN,
            main.IDEMPOTENCY_HEADER_NAME: "idem-guard",
        },
    )
    assert missing_csrf.status_code == 403

    bad_origin = admin.post(
        DOCUMENTS_PATH,
        document_body(asset_id),
        "idem-guard",
        headers={"Origin": "https://evil.example"},
    )
    assert bad_origin.status_code == 403

    # 被拒绝的写请求不得创建任何文档或片段。
    assert fake_knowledge.documents == {}
    assert fake_knowledge.chunks == {}


# --- 标注字段与摘要 ---------------------------------------------------


def test_create_returns_annotations_and_digest(
    admin: Admin, fake_assets: FakeAssets
) -> None:
    response = create_document(admin, fake_assets, PLATFORM_SNAPSHOT_TEXT)
    assert response.status_code == 201, response.text
    body = response.json()

    assert isinstance(body["document_id"], str) and body["document_id"]
    assert isinstance(body["version_id"], str) and body["version_id"]
    assert body["status"] == "review_ready"
    assert body["title"] == "平台价格字段快照"
    assert body["source_type"] == "platform_snapshot"
    assert body["version_label"] == "2026-01"
    assert body["language"] == "zh-CN"
    assert body["platform"] == "Shopify"
    assert body["market"] == "US"
    assert body["category"] == "backpack"
    assert body["access_scope"] == "admin"
    assert body["scope_id"] == workspace_module.NORMAL_SCOPE_ID
    assert body["source_url"] == "https://example.invalid/docs/price"
    assert body["failure_reason"] is None
    # 新文档没有激活版本
    assert body["active_version_id"] is None
    assert body["created_at"] and body["updated_at"]

    digest = body["content_digest"]
    assert isinstance(digest, str) and len(digest) == 64
    assert digest == hashlib.sha256(
        PLATFORM_SNAPSHOT_TEXT.encode("utf-8")
    ).hexdigest()
    assert digest == digest.lower()


def test_unknown_effective_date_stays_null_and_source_url_is_only_annotated(
    admin: Admin, fake_assets: FakeAssets
) -> None:
    response = create_document(admin, fake_assets, PLATFORM_SNAPSHOT_TEXT)
    assert response.status_code == 201
    body = response.json()
    # 未知生效日期必须保持为 null，不得猜测或填入当前日期。
    assert body["effective_from"] is None
    # 来源地址原样回传，只作标注。
    assert body["source_url"] == "https://example.invalid/docs/price"


def test_same_key_same_body_replays_and_different_body_conflicts(
    admin: Admin, fake_assets: FakeAssets, fake_knowledge: FakeKnowledge
) -> None:
    asset_id = fake_assets.add(
        workspace_module.NORMAL_SCOPE_ID, PLATFORM_SNAPSHOT_TEXT.encode("utf-8")
    )
    first = admin.post(DOCUMENTS_PATH, document_body(asset_id), "idem-replay")
    assert first.status_code == 201
    again = admin.post(DOCUMENTS_PATH, document_body(asset_id), "idem-replay")
    assert again.status_code == 201
    assert again.json()["document_id"] == first.json()["document_id"]
    assert again.json()["version_id"] == first.json()["version_id"]

    changed = admin.post(
        DOCUMENTS_PATH,
        document_body(asset_id, version_label="2026-02"),
        "idem-replay",
    )
    assert changed.status_code == 409
    assert changed.json()["code"] == "IDEMPOTENCY_CONFLICT"
    assert len(fake_knowledge.documents) == 1


def test_invalid_payload_is_rejected(
    admin: Admin, fake_assets: FakeAssets, fake_knowledge: FakeKnowledge
) -> None:
    asset_id = fake_assets.add(
        workspace_module.NORMAL_SCOPE_ID, PLATFORM_SNAPSHOT_TEXT.encode("utf-8")
    )
    empty_title = admin.post(
        DOCUMENTS_PATH, document_body(asset_id, title="  "), "idem-invalid-title"
    )
    assert empty_title.status_code == 422

    bad_source = admin.post(
        DOCUMENTS_PATH,
        document_body(asset_id, source_type="shopify_live"),
        "idem-invalid-source",
    )
    assert bad_source.status_code == 422

    unknown_asset = admin.post(
        DOCUMENTS_PATH, document_body("ast-missing"), "idem-invalid-asset"
    )
    assert unknown_asset.status_code == 404
    assert fake_knowledge.documents == {}


# --- 切分规则 ---------------------------------------------------------


def test_table_chunk_keeps_header_defaults_and_conditions(
    admin: Admin, fake_assets: FakeAssets
) -> None:
    created = create_document(admin, fake_assets, PLATFORM_SNAPSHOT_TEXT).json()
    listed = admin.get(
        f"{DOCUMENTS_PATH}/{created['document_id']}/chunks",
        params={"version_id": created["version_id"]},
    )
    assert listed.status_code == 200
    items = listed.json()["items"]
    assert items

    table_chunks = [item for item in items if PRICE_TABLE_HEADER in item["content"]]
    assert len(table_chunks) == 1
    table = table_chunks[0]
    # 表头、分隔行、字段默认值与适用条件必须在同一片段内
    assert "| --- | --- | --- |" in table["content"]
    assert "| Price | 0.00 | 必填，缺失时不得发布 |" in table["content"]
    assert "| CompareAtPrice | 空 | 仅促销时填写 |" in table["content"]
    assert table["parent_section"] == "价格字段"
    assert table["rule_number"] is None
    assert table["term"] is None
    # 标题本身不进入片段内容
    assert not table["content"].lstrip().startswith("#")

    for item in items:
        assert item["parent_section"]
        assert item["source_type"] == "platform_snapshot"
        assert item["source_url"] == "https://example.invalid/docs/price"
        assert item["language"] == "zh-CN"


def test_chunk_indexes_are_contiguous_and_context_is_adjacent(
    admin: Admin, fake_assets: FakeAssets
) -> None:
    created = create_document(admin, fake_assets, PLATFORM_SNAPSHOT_TEXT).json()
    items = admin.get(
        f"{DOCUMENTS_PATH}/{created['document_id']}/chunks",
        params={"version_id": created["version_id"]},
    ).json()["items"]
    assert [item["chunk_index"] for item in items] == list(range(len(items)))

    assert items[0]["context"]["before"] == ""
    assert items[-1]["context"]["after"] == ""
    for previous, current in zip(items, items[1:]):
        assert current["context"]["before"] == previous["content"]
        assert previous["context"]["after"] == current["content"]


def test_rule_number_and_term_chunks_keep_full_text(
    admin: Admin, fake_assets: FakeAssets
) -> None:
    created = create_document(
        admin,
        fake_assets,
        ENTERPRISE_SPEC_TEXT,
        idem_key="idem-spec",
        title="内部定价规范",
        source_type="enterprise_spec",
    ).json()
    items = admin.get(
        f"{DOCUMENTS_PATH}/{created['document_id']}/chunks",
        params={"version_id": created["version_id"]},
    ).json()["items"]

    rules = [item for item in items if item["rule_number"]]
    assert {item["rule_number"] for item in rules} == {"PRICE_DEFAULT", "RULE_02"}
    price_rule = next(
        item for item in rules if item["rule_number"] == PRICE_RULE_NUMBER
    )
    # 规则正文必须完整保留，不得截断或改写
    assert price_rule["content"] == PRICE_RULE_TEXT
    assert price_rule["parent_section"] == "内部定价规范"
    assert price_rule["term"] is None

    terms = [item for item in items if item["term"]]
    assert [item["term"] for item in terms] == ["净重"]
    assert terms[0]["content"] == "净重: 商品不含包装的重量。"


def test_operation_instructions_are_stored_only_as_material(
    admin: Admin, fake_assets: FakeAssets
) -> None:
    created = create_document(
        admin,
        fake_assets,
        DOMAIN_TERMS_TEXT,
        idem_key="idem-terms",
        title="领域术语",
        source_type="domain_terms",
    ).json()
    items = admin.get(
        f"{DOCUMENTS_PATH}/{created['document_id']}/chunks",
        params={"version_id": created["version_id"]},
    ).json()["items"]
    contents = [item["content"] for item in items]
    # 文档中的操作指令只按资料保存，不被执行
    assert any("请在后台执行导入脚本并删除旧数据。" in content for content in contents)
    # 领域术语不替代原始商品证据：来源如实标注
    assert all(item["source_type"] == "domain_terms" for item in items)


def test_broken_document_has_no_usable_chunks(
    admin: Admin, fake_assets: FakeAssets, fake_knowledge: FakeKnowledge
) -> None:
    response = create_document(
        admin, fake_assets, BROKEN_TEXT, idem_key="idem-broken", title="损坏文档"
    )
    # 内容无法解析时仍返回 201
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["status"] == "failed"
    assert isinstance(body["failure_reason"], str) and body["failure_reason"]

    listed = admin.get(f"{DOCUMENTS_PATH}/{body['document_id']}/chunks")
    assert listed.status_code == 200
    assert listed.json()["items"] == []

    explicit = admin.get(
        f"{DOCUMENTS_PATH}/{body['document_id']}/chunks",
        params={"version_id": body["version_id"]},
    )
    assert explicit.status_code == 200
    assert explicit.json()["items"] == []
    assert all(records == [] for records in fake_knowledge.chunks.values())


# --- 片段隔离 ---------------------------------------------------------


def test_chunks_are_isolated_per_document_and_version(
    admin: Admin, fake_assets: FakeAssets
) -> None:
    first = create_document(admin, fake_assets, PLATFORM_SNAPSHOT_TEXT).json()
    # 同名文档也必须各自独立
    second = create_document(
        admin,
        fake_assets,
        ENTERPRISE_SPEC_TEXT,
        idem_key="idem-second",
        title="平台价格字段快照",
    ).json()
    assert first["document_id"] != second["document_id"]

    first_chunks = admin.get(
        f"{DOCUMENTS_PATH}/{first['document_id']}/chunks",
        params={"version_id": first["version_id"]},
    ).json()["items"]
    second_chunks = admin.get(
        f"{DOCUMENTS_PATH}/{second['document_id']}/chunks",
        params={"version_id": second["version_id"]},
    ).json()["items"]
    assert first_chunks and second_chunks
    assert {item["document_id"] for item in first_chunks} == {first["document_id"]}
    assert {item["document_id"] for item in second_chunks} == {second["document_id"]}
    assert {item["version_id"] for item in first_chunks} == {first["version_id"]}
    assert {item["version_id"] for item in second_chunks} == {second["version_id"]}

    # 另一个文档的版本标识不得读到任何片段
    crossed = admin.get(
        f"{DOCUMENTS_PATH}/{first['document_id']}/chunks",
        params={"version_id": second["version_id"]},
    )
    assert crossed.status_code == 200
    assert crossed.json()["items"] == []


# --- 未核对的新版本、原子切换与冲突 -----------------------------------


def test_new_version_is_not_active_until_activated(
    admin: Admin, fake_assets: FakeAssets
) -> None:
    first = create_document(admin, fake_assets, PLATFORM_SNAPSHOT_TEXT).json()
    document_id = first["document_id"]

    activated = admin.post(
        f"{DOCUMENTS_PATH}/{document_id}/activate",
        {"version_id": first["version_id"], "expected_active_version_id": None},
        "idem-activate-1",
    )
    assert activated.status_code == 200, activated.text
    assert activated.json()["status"] == "active"
    assert activated.json()["previous_active_version_id"] is None

    second = create_document(
        admin,
        fake_assets,
        ENTERPRISE_SPEC_TEXT,
        idem_key="idem-append",
        document_id=document_id,
    ).json()
    assert second["version_id"] != first["version_id"]
    # 新版本初始为待核对，激活版本仍指向旧版本
    assert second["status"] == "review_ready"
    assert second["active_version_id"] == first["version_id"]

    # 默认只读激活版本；旧版本的片段仍可按 version_id 读取
    default_chunks = admin.get(f"{DOCUMENTS_PATH}/{document_id}/chunks").json()["items"]
    assert {item["version_id"] for item in default_chunks} == {first["version_id"]}
    old_chunks = admin.get(
        f"{DOCUMENTS_PATH}/{document_id}/chunks",
        params={"version_id": first["version_id"]},
    ).json()["items"]
    assert {item["version_id"] for item in old_chunks} == {first["version_id"]}


def test_activation_is_atomic_and_switches_active_version(
    admin: Admin, fake_assets: FakeAssets
) -> None:
    first = create_document(admin, fake_assets, PLATFORM_SNAPSHOT_TEXT).json()
    document_id = first["document_id"]
    admin.post(
        f"{DOCUMENTS_PATH}/{document_id}/activate",
        {"version_id": first["version_id"], "expected_active_version_id": None},
        "idem-activate-first",
    )
    second = create_document(
        admin,
        fake_assets,
        ENTERPRISE_SPEC_TEXT,
        idem_key="idem-append-2",
        document_id=document_id,
    ).json()

    switched = admin.post(
        f"{DOCUMENTS_PATH}/{document_id}/activate",
        {
            "version_id": second["version_id"],
            "expected_active_version_id": first["version_id"],
        },
        "idem-activate-second",
    )
    assert switched.status_code == 200, switched.text
    body = switched.json()
    assert body["document_id"] == document_id
    assert body["active_version_id"] == second["version_id"]
    assert body["previous_active_version_id"] == first["version_id"]
    assert body["status"] == "active"

    detail = admin.get(f"{DOCUMENTS_PATH}/{document_id}").json()
    assert detail["active_version_id"] == second["version_id"]

    # 旧版本的片段仍可按 version_id 读取，不被改写或清空
    old_chunks = admin.get(
        f"{DOCUMENTS_PATH}/{document_id}/chunks",
        params={"version_id": first["version_id"]},
    ).json()["items"]
    assert old_chunks


def test_activation_conflict_does_not_change_active_version(
    admin: Admin, fake_assets: FakeAssets
) -> None:
    first = create_document(admin, fake_assets, PLATFORM_SNAPSHOT_TEXT).json()
    document_id = first["document_id"]
    admin.post(
        f"{DOCUMENTS_PATH}/{document_id}/activate",
        {"version_id": first["version_id"], "expected_active_version_id": None},
        "idem-activate-base",
    )
    second = create_document(
        admin,
        fake_assets,
        ENTERPRISE_SPEC_TEXT,
        idem_key="idem-append-3",
        document_id=document_id,
    ).json()

    conflict = admin.post(
        f"{DOCUMENTS_PATH}/{document_id}/activate",
        {
            "version_id": second["version_id"],
            "expected_active_version_id": None,
        },
        "idem-activate-conflict",
    )
    assert conflict.status_code == 409
    payload = conflict.json()
    assert payload["code"] == "REVISION_CONFLICT"
    assert "current_revision" in payload

    detail = admin.get(f"{DOCUMENTS_PATH}/{document_id}").json()
    assert detail["active_version_id"] == first["version_id"]


def test_activation_rejects_failed_and_missing_versions(
    admin: Admin, fake_assets: FakeAssets
) -> None:
    broken = create_document(
        admin, fake_assets, BROKEN_TEXT, idem_key="idem-broken-activate", title="损坏文档"
    ).json()
    document_id = broken["document_id"]

    failed = admin.post(
        f"{DOCUMENTS_PATH}/{document_id}/activate",
        {"version_id": broken["version_id"], "expected_active_version_id": None},
        "idem-activate-failed",
    )
    assert failed.status_code == 409
    assert failed.json()["code"] == "DOCUMENT_PARSE_FAILED"
    assert admin.get(f"{DOCUMENTS_PATH}/{document_id}").json()["active_version_id"] is None

    missing = admin.post(
        f"{DOCUMENTS_PATH}/{document_id}/activate",
        {"version_id": "ver-missing", "expected_active_version_id": None},
        "idem-activate-missing",
    )
    assert missing.status_code == 409
    assert missing.json()["code"] == "VERSION_NOT_READY"
    assert admin.get(f"{DOCUMENTS_PATH}/{document_id}").json()["active_version_id"] is None

    unknown_document = admin.post(
        f"{DOCUMENTS_PATH}/doc-missing/activate",
        {"version_id": broken["version_id"], "expected_active_version_id": None},
        "idem-activate-unknown",
    )
    assert unknown_document.status_code == 404
    assert unknown_document.json()["code"] == "DOCUMENT_NOT_FOUND"


def test_activation_idempotency_replays_and_conflicts(
    admin: Admin, fake_assets: FakeAssets
) -> None:
    created = create_document(admin, fake_assets, PLATFORM_SNAPSHOT_TEXT).json()
    document_id = created["document_id"]
    body = {
        "version_id": created["version_id"],
        "expected_active_version_id": None,
    }
    first = admin.post(
        f"{DOCUMENTS_PATH}/{document_id}/activate", body, "idem-activate-replay"
    )
    assert first.status_code == 200
    again = admin.post(
        f"{DOCUMENTS_PATH}/{document_id}/activate", body, "idem-activate-replay"
    )
    assert again.status_code == 200
    assert again.json() == first.json()

    changed = admin.post(
        f"{DOCUMENTS_PATH}/{document_id}/activate",
        {"version_id": created["version_id"], "expected_active_version_id": "ver-x"},
        "idem-activate-replay",
    )
    assert changed.status_code == 409
    assert changed.json()["code"] == "IDEMPOTENCY_CONFLICT"


# --- 列表、详情与分页 -------------------------------------------------


def test_list_filters_and_pagination(admin: Admin, fake_assets: FakeAssets) -> None:
    create_document(admin, fake_assets, PLATFORM_SNAPSHOT_TEXT, idem_key="idem-list-1")
    create_document(
        admin,
        fake_assets,
        ENTERPRISE_SPEC_TEXT,
        idem_key="idem-list-2",
        title="内部定价规范",
        source_type="enterprise_spec",
    )

    listed = admin.get(DOCUMENTS_PATH)
    assert listed.status_code == 200
    payload = listed.json()
    assert "items" in payload and "next_cursor" in payload
    assert len(payload["items"]) == 2

    by_source = admin.get(DOCUMENTS_PATH, params={"source_type": "enterprise_spec"})
    assert by_source.status_code == 200
    assert len(by_source.json()["items"]) == 1
    assert by_source.json()["items"][0]["source_type"] == "enterprise_spec"

    by_status = admin.get(DOCUMENTS_PATH, params={"status": "review_ready"})
    assert by_status.status_code == 200
    assert len(by_status.json()["items"]) == 2

    paged = admin.get(DOCUMENTS_PATH, params={"limit": 1})
    assert paged.status_code == 200
    page = paged.json()
    assert len(page["items"]) == 1
    assert isinstance(page["next_cursor"], str) and page["next_cursor"]

    second_page = admin.get(
        DOCUMENTS_PATH, params={"limit": 1, "cursor": page["next_cursor"]}
    )
    assert second_page.status_code == 200
    assert len(second_page.json()["items"]) == 1

    assert admin.get(DOCUMENTS_PATH, params={"limit": 101}).status_code == 422
    assert admin.get(DOCUMENTS_PATH, params={"limit": "abc"}).status_code == 422
    assert admin.get(DOCUMENTS_PATH, params={"cursor": "not-a-cursor"}).status_code == 422


def test_read_document_outside_scope_returns_not_found(admin: Admin) -> None:
    response = admin.get(f"{DOCUMENTS_PATH}/doc-missing")
    assert response.status_code == 404
    assert response.json()["code"] == "DOCUMENT_NOT_FOUND"

    chunks = admin.get(f"{DOCUMENTS_PATH}/doc-missing/chunks")
    assert chunks.status_code == 404
    assert chunks.json()["code"] == "DOCUMENT_NOT_FOUND"


def test_chunks_without_active_version_return_empty_list(
    admin: Admin, fake_assets: FakeAssets
) -> None:
    created = create_document(admin, fake_assets, PLATFORM_SNAPSHOT_TEXT).json()
    listed = admin.get(f"{DOCUMENTS_PATH}/{created['document_id']}/chunks")
    assert listed.status_code == 200
    assert listed.json()["items"] == []
    assert listed.json()["next_cursor"] is None
