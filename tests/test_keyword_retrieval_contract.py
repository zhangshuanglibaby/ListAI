"""知识关键词检索契约测试（不需要 Docker）。

用内存替身替换会话、工作台、资料与知识文档存储；查询扩展、打分排序与对外载荷直接复用
``app/retrieval.py`` 的真实实现，逐条断言任务 35 的验收要求：

- 检索前过滤数据范围、授权范围、有效版本、平台、市场与类目，保留适用通用规范；
  历史复盘必须显式指定旧快照；
- 保留原问题并补充双语术语，精确字段名与规则编号优先；至多十条候选，含排名、命中原因与父章节；
- 验证新索引后原子切换，失败保留旧版；文档变化只提示复查执行规则；
- 自动验证：用「在线商店可见性」与 ``Published on online store`` 查询，比较同义命中、
  新版激活失败与跨范围过滤结果。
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
import app.retrieval as retrieval_module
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
RETRIEVAL_PATH = "/api/v1/retrieval/keyword"

NORMAL_SCOPE = workspace_module.NORMAL_SCOPE_ID
OTHER_SCOPE = "devflow-scope-retrieval"

# 平台快照：在线商店可见性字段与规则编号。
PLATFORM_TEXT = "\n".join(
    [
        "# 在线商店状态",
        "| Field | Default | Condition |",
        "| --- | --- | --- |",
        "| Published on online store | TRUE | 发布后在线商店可见 |",
        "",
        "# 可见性规则",
        "VISIBILITY_RULE: 在线商店可见性由平台字段决定。",
        "在线商店可见性: 商品在在线商店是否可见。",
    ]
)

# 企业规范：内部术语，不含平台字段名。
ENTERPRISE_TEXT = "\n".join(
    [
        "# 内部刊登规范",
        "PRICE_REQUIRED: 必须人工确认有效美元售价。",
        "",
        "# 术语",
        "净重: 商品不含包装的重量。",
    ]
)

# 适用通用规范：未标注平台、市场与类目，任何过滤条件下都必须保留。
GENERAL_TEXT = "\n".join(
    [
        "# 通用规范",
        "GENERAL_RULE: Published on online store 字段在所有平台与市场通用。",
    ]
)

# 另一平台的快照：按平台过滤时必须被排除。
OTHER_PLATFORM_TEXT = "\n".join(
    [
        "# 其他平台状态",
        "| Field | Default | Condition |",
        "| --- | --- | --- |",
        "| Published on online store | FALSE | 该平台不适用 |",
    ]
)

BROKEN_TEXT = "这一段没有任何标题行\n只有正文\n"

VISIBILITY_TERM = "在线商店可见性"
VISIBILITY_FIELD = "Published on online store"
VISIBILITY_RULE_NUMBER = "VISIBILITY_RULE"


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
    """内存工作台存储：知识接口只需要幂等记录。"""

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
    """内存知识文档存储；解析、切分与对外载荷复用真实实现。

    检索读取、待复查文档与激活前的索引验证按 ``app/knowledge.py`` 的真实语义实现。
    """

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
        page = pairs[: int(limit)]
        return page, None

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
        return records[: int(limit)], None

    def get_chunk_by_index(
        self, scope_id: str, version_id: str, chunk_index: int
    ) -> knowledge_module.ChunkRecord | None:
        if chunk_index < 0:
            return None
        for record in self.chunks.get(version_id, []):
            if record.scope_id == scope_id and record.chunk_index == int(chunk_index):
                return record
        return None

    # --- 任务 35：检索读取与索引验证 ---------------------------------

    def verify_version_snapshot(
        self, scope_id: str, snapshot_version_id: str
    ) -> knowledge_module.VersionRecord | None:
        candidate = (snapshot_version_id or "").strip()
        if not candidate:
            return None
        record = self.versions.get(candidate)
        if record is None or record.scope_id != scope_id:
            return None
        return record

    def _retrieval_row(
        self, chunk: knowledge_module.ChunkRecord
    ) -> knowledge_module.RetrievalRow:
        document = self.documents[chunk.document_id]
        version = self.versions[chunk.version_id]
        return knowledge_module.RetrievalRow(
            chunk_id=chunk.chunk_id,
            document_id=chunk.document_id,
            version_id=chunk.version_id,
            scope_id=chunk.scope_id,
            chunk_index=chunk.chunk_index,
            parent_section=chunk.parent_section,
            content=chunk.content,
            language=chunk.language,
            source_type=chunk.source_type,
            source_url=chunk.source_url,
            rule_number=chunk.rule_number,
            term=chunk.term,
            document_title=document.title,
            version_label=version.version_label,
        )

    def list_retrieval_rows(
        self,
        scope_id: str,
        *,
        access_scope: str,
        platform: str | None = None,
        market: str | None = None,
        category: str | None = None,
        snapshot_version_id: str | None = None,
    ) -> list[knowledge_module.RetrievalRow]:
        snapshot = (snapshot_version_id or "").strip()
        rows: list[knowledge_module.RetrievalRow] = []
        for document in self.documents.values():
            if document.scope_id != scope_id:
                continue
            if document.access_scope != access_scope:
                continue
            if not self._matches_annotations(document, platform, market, category):
                continue

            target_version_id = snapshot or (document.active_version_id or "")
            if not target_version_id:
                continue
            version = self.versions.get(target_version_id)
            if version is None or version.document_id != document.document_id:
                continue
            if version.status == self.FAILED_STATUS:
                continue
            for chunk in self.chunks.get(target_version_id, []):
                if chunk.scope_id != scope_id:
                    continue
                rows.append(self._retrieval_row(chunk))
        rows.sort(key=lambda row: (row.document_id, row.version_id, row.chunk_index))
        return rows

    @staticmethod
    def _matches_annotations(
        document: knowledge_module.DocumentRecord,
        platform: str | None,
        market: str | None,
        category: str | None,
    ) -> bool:
        """未标注的维度是适用通用规范，任何过滤条件下都保留。"""
        for column, value in (
            ("platform", platform),
            ("market", market),
            ("category", category),
        ):
            candidate = (value or "").strip()
            if not candidate:
                continue
            annotated = getattr(document, column)
            if annotated is None:
                continue
            if annotated.lower() != candidate.lower():
                return False
        return True

    def list_documents_pending_review(
        self, scope_id: str, *, access_scope: str
    ) -> list[str]:
        pending: list[str] = []
        for document in self.documents.values():
            if document.scope_id != scope_id or document.access_scope != access_scope:
                continue
            active_number = 0
            if document.active_version_id:
                active = self.versions.get(document.active_version_id)
                if active is not None:
                    active_number = active.version_number
            for version in self.versions.values():
                if version.document_id != document.document_id:
                    continue
                if version.version_number > active_number:
                    pending.append(document.document_id)
                    break
        pending.sort()
        return pending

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

        # 先验证新索引：没有任何可用片段的版本不得成为激活版本。
        usable = [
            chunk
            for chunk in self.chunks.get(version.version_id, [])
            if chunk.scope_id == scope_id and chunk.document_id == document_id
        ]
        if not usable:
            raise self.IndexNotVerifiedError("new index has no usable chunks")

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
    title: str = "在线商店状态快照",
    source_type: str = "platform_snapshot",
    version_label: str = "v1",
    language: str = "zh-CN",
    platform: str | None = "shopify",
    market: str | None = "US",
    category: str | None = "backpack",
    access_scope: str = "admin",
    effective_from: str | None = None,
    source_url: str | None = "https://example.invalid/docs/visibility",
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
    idem_key: str,
    scope_id: str | None = None,
    **kwargs: Any,
):
    # 范围必须同时出现在「资料登记」与「请求体」里：端点按 payload.scope_id 限定范围，
    # 只登记不传会让端点回落到普通范围并把资料判成不存在。
    asset_id = fake_assets.add(scope_id or NORMAL_SCOPE, text.encode("utf-8"))
    return admin.post(
        DOCUMENTS_PATH, document_body(asset_id, scope_id=scope_id, **kwargs), idem_key
    )


def activate(
    admin: Admin,
    document_id: str,
    version_id: str,
    expected: str | None,
    key: str,
    scope_id: str | None = None,
):
    body: dict[str, Any] = {
        "version_id": version_id,
        "expected_active_version_id": expected,
    }
    if scope_id is not None:
        body["scope_id"] = scope_id
    return admin.post(f"{DOCUMENTS_PATH}/{document_id}/activate", body, key)


def search(admin: Admin, question: str, **params: Any):
    query = {"q": question}
    query.update({key: value for key, value in params.items() if value is not None})
    return admin.get(RETRIEVAL_PATH, params=query)


# --- 会话保护 ---------------------------------------------------------


def test_retrieval_requires_admin_session() -> None:
    anonymous = TestClient(main.app)
    anonymous.cookies.clear()
    response = anonymous.get(RETRIEVAL_PATH, params={"q": VISIBILITY_TERM})
    assert response.status_code == 401


def test_retrieval_rejects_empty_and_overlong_question(admin: Admin) -> None:
    assert admin.get(RETRIEVAL_PATH, params={"q": "   "}).status_code == 422
    assert admin.get(RETRIEVAL_PATH).status_code == 422
    overlong = "词" * (retrieval_module.MAX_QUESTION_LENGTH + 1)
    assert admin.get(RETRIEVAL_PATH, params={"q": overlong}).status_code == 422


# --- 同义命中：中文术语与英文字段名 -----------------------------------


def test_chinese_term_and_english_field_hit_the_same_chunk(
    admin: Admin, fake_assets: FakeAssets
) -> None:
    created = create_document(
        admin, fake_assets, PLATFORM_TEXT, idem_key="idem-platform"
    ).json()
    activated = activate(
        admin, created["document_id"], created["version_id"], None, "idem-activate"
    )
    assert activated.status_code == 200, activated.text

    chinese = search(admin, VISIBILITY_TERM).json()
    english = search(admin, VISIBILITY_FIELD).json()

    assert chinese["candidates"] and english["candidates"]
    # 原问题原样保留
    assert chinese["question"] == VISIBILITY_TERM
    assert english["question"] == VISIBILITY_FIELD

    # 补充的双语术语：中文问题补出英文字段名，英文问题补出中文术语
    assert VISIBILITY_FIELD in chinese["expanded_terms"]
    assert VISIBILITY_TERM in english["expanded_terms"]

    chinese_ids = {item["chunk_id"] for item in chinese["candidates"]}
    english_ids = {item["chunk_id"] for item in english["candidates"]}
    shared = chinese_ids & english_ids
    assert shared, "同义查询必须命中同一片段"

    # 两种问法都命中含英文字段名的表格片段
    table_chunks = [
        item
        for item in chinese["candidates"]
        if VISIBILITY_FIELD in item["content"]
    ]
    assert table_chunks
    assert table_chunks[0]["parent_section"] == "在线商店状态"
    assert table_chunks[0]["source_type"] == "platform_snapshot"
    assert table_chunks[0]["source_url"] == "https://example.invalid/docs/visibility"


def test_candidates_carry_rank_reasons_and_parent_section(
    admin: Admin, fake_assets: FakeAssets
) -> None:
    created = create_document(
        admin, fake_assets, PLATFORM_TEXT, idem_key="idem-rank"
    ).json()
    activate(admin, created["document_id"], created["version_id"], None, "idem-rank-act")

    body = search(admin, VISIBILITY_TERM).json()
    candidates = body["candidates"]
    assert 1 <= len(candidates) <= retrieval_module.MAX_CANDIDATES
    assert body["candidate_limit"] == retrieval_module.MAX_CANDIDATES
    assert [item["rank"] for item in candidates] == list(range(1, len(candidates) + 1))
    for item in candidates:
        assert item["parent_section"]
        assert item["match_reasons"]
        assert all(reason["code"] and reason["detail"] for reason in item["match_reasons"])
        assert item["document_id"] == created["document_id"]
        assert item["version_id"] == created["version_id"]
        assert item["chunk_id"]

    codes = {
        reason["code"]
        for item in candidates
        for reason in item["match_reasons"]
    }
    assert retrieval_module.REASON_FIELD_NAME_EXACT in codes
    assert retrieval_module.REASON_TERM_EXACT in codes


def test_exact_rule_number_ranks_first(
    admin: Admin, fake_assets: FakeAssets
) -> None:
    created = create_document(
        admin, fake_assets, PLATFORM_TEXT, idem_key="idem-rule"
    ).json()
    activate(admin, created["document_id"], created["version_id"], None, "idem-rule-act")

    # 同一问题里既有规则编号也有中文术语：精确规则编号必须排在最前。
    body = search(admin, f"{VISIBILITY_RULE_NUMBER} {VISIBILITY_TERM}").json()
    assert len(body["candidates"]) >= 2
    top = body["candidates"][0]
    assert top["rule_number"] == VISIBILITY_RULE_NUMBER
    assert any(
        reason["code"] == retrieval_module.REASON_RULE_NUMBER_EXACT
        for reason in top["match_reasons"]
    )
    # 精确规则编号优先于只靠术语或字段名命中的片段
    assert body["candidates"][0]["score"] > body["candidates"][1]["score"]


def test_exact_rule_number_outranks_ordinary_word_hits() -> None:
    """精确规则编号必须排在只靠普通词命中的片段之前，即使后者词命中得分更高。"""

    @dataclass(frozen=True)
    class Row:
        chunk_id: str
        document_id: str
        version_id: str
        chunk_index: int
        parent_section: str
        content: str
        rule_number: str | None = None
        term: str | None = None

    plan = retrieval_module.plan_question(f"{VISIBILITY_RULE_NUMBER} {VISIBILITY_TERM}")

    rule_row = Row(
        chunk_id="chk-rule",
        document_id="doc-1",
        version_id="ver-1",
        chunk_index=0,
        parent_section="可见性规则",
        content="VISIBILITY_RULE: 由平台字段决定。",
        rule_number=VISIBILITY_RULE_NUMBER,
    )
    word_row = Row(
        chunk_id="chk-word",
        document_id="doc-1",
        version_id="ver-1",
        chunk_index=1,
        parent_section="可见性说明",
        content="在线商店可见性由平台字段决定；在线商店与商店可见性都适用。",
    )

    rule_score, _ = retrieval_module.score_row(plan, rule_row)
    word_score, _ = retrieval_module.score_row(plan, word_row)
    assert rule_score is not None and word_score is not None
    # 普通词命中得分更高，但不得盖过精确规则编号
    assert word_score > rule_score

    candidates, total = retrieval_module.rank_candidates(plan, [word_row, rule_row])
    assert total == 2
    assert [item["chunk_id"] for item in candidates] == ["chk-rule", "chk-word"]
    assert candidates[0]["rule_number"] == VISIBILITY_RULE_NUMBER
    assert any(
        reason["code"] == retrieval_module.REASON_RULE_NUMBER_EXACT
        for reason in candidates[0]["match_reasons"]
    )
    assert candidates[0]["score"] > candidates[1]["score"]


def test_exact_field_name_outranks_ordinary_word_hits() -> None:
    """精确字段名必须排在只靠普通词命中的片段之前，即使后者词命中得分更高。"""

    @dataclass(frozen=True)
    class Row:
        chunk_id: str
        document_id: str
        version_id: str
        chunk_index: int
        parent_section: str
        content: str
        rule_number: str | None = None
        term: str | None = None

    plan = retrieval_module.plan_question(VISIBILITY_FIELD)

    field_row = Row(
        chunk_id="chk-field",
        document_id="doc-1",
        version_id="ver-1",
        chunk_index=0,
        parent_section="在线商店状态",
        content="| Published on online store | TRUE |",
    )
    word_row = Row(
        chunk_id="chk-word",
        document_id="doc-1",
        version_id="ver-1",
        chunk_index=1,
        parent_section="在线商店可见性说明",
        content="在线商店可见性 在线商店 商店可见性 可见性",
    )

    field_score, field_reasons = retrieval_module.score_row(plan, field_row)
    word_score, word_reasons = retrieval_module.score_row(plan, word_row)
    assert field_score is not None and word_score is not None
    assert any(
        reason["code"] == retrieval_module.REASON_FIELD_NAME_EXACT
        for reason in field_reasons
    )
    # 只靠补充的双语术语命中的片段不进入精确字段名层
    assert not any(
        reason["code"] == retrieval_module.REASON_FIELD_NAME_EXACT
        for reason in word_reasons
    )
    # 普通词命中得分更高，但不得盖过精确字段名
    assert word_score > field_score

    candidates, _ = retrieval_module.rank_candidates(plan, [word_row, field_row])
    assert [item["chunk_id"] for item in candidates] == ["chk-field", "chk-word"]
    assert candidates[0]["score"] > candidates[1]["score"]


def test_exact_field_name_is_reported_as_hit_reason(
    admin: Admin, fake_assets: FakeAssets
) -> None:
    created = create_document(
        admin, fake_assets, PLATFORM_TEXT, idem_key="idem-field"
    ).json()
    activate(admin, created["document_id"], created["version_id"], None, "idem-field-act")

    body = search(admin, VISIBILITY_FIELD).json()
    table = next(
        item for item in body["candidates"] if VISIBILITY_FIELD in item["content"]
    )
    assert any(
        reason["code"] == retrieval_module.REASON_FIELD_NAME_EXACT
        for reason in table["match_reasons"]
    )
    assert table["parent_section"] == "在线商店状态"


def test_at_most_ten_candidates(admin: Admin, fake_assets: FakeAssets) -> None:
    lines = ["# 可见性章节"]
    for index in range(15):
        lines.append(f"VIS_RULE_{index:02d}: 在线商店可见性规则 {index}。")
    text = "\n".join(lines)
    created = create_document(admin, fake_assets, text, idem_key="idem-many").json()
    activate(admin, created["document_id"], created["version_id"], None, "idem-many-act")

    body = search(admin, VISIBILITY_TERM).json()
    assert len(body["candidates"]) == retrieval_module.MAX_CANDIDATES
    assert body["total_matched"] >= retrieval_module.MAX_CANDIDATES
    assert [item["rank"] for item in body["candidates"]] == list(
        range(1, retrieval_module.MAX_CANDIDATES + 1)
    )


# --- 检索前过滤 -------------------------------------------------------


def test_only_active_versions_are_searched_by_default(
    admin: Admin, fake_assets: FakeAssets
) -> None:
    first = create_document(
        admin, fake_assets, PLATFORM_TEXT, idem_key="idem-v1"
    ).json()
    document_id = first["document_id"]
    activate(admin, document_id, first["version_id"], None, "idem-v1-act")

    second = create_document(
        admin,
        fake_assets,
        ENTERPRISE_TEXT,
        idem_key="idem-v2",
        document_id=document_id,
        version_label="v2",
    ).json()
    assert second["active_version_id"] == first["version_id"]

    body = search(admin, "净重").json()
    assert body["candidates"] == []

    # 显式指定旧快照才允许历史复盘
    snapshot = search(admin, "净重", snapshot_version_id=second["version_id"])
    assert snapshot.status_code == 200
    snapshot_body = snapshot.json()
    assert snapshot_body["filters"]["snapshot"] == retrieval_module.SNAPSHOT_EXPLICIT
    assert snapshot_body["filters"]["snapshot_version_id"] == second["version_id"]
    assert snapshot_body["candidates"]
    assert {
        item["version_id"] for item in snapshot_body["candidates"]
    } == {second["version_id"]}


def test_unknown_snapshot_is_rejected(admin: Admin) -> None:
    response = search(admin, VISIBILITY_TERM, snapshot_version_id="ver-missing")
    assert response.status_code == 404
    assert response.json()["code"] == "SNAPSHOT_NOT_FOUND"


def test_scope_and_access_scope_are_filtered_before_retrieval(
    admin: Admin, fake_assets: FakeAssets
) -> None:
    local = create_document(
        admin, fake_assets, PLATFORM_TEXT, idem_key="idem-local"
    ).json()
    activate(admin, local["document_id"], local["version_id"], None, "idem-local-act")

    other = create_document(
        admin,
        fake_assets,
        PLATFORM_TEXT,
        idem_key="idem-other",
        scope_id=OTHER_SCOPE,
        title="另一范围的快照",
    ).json()
    assert (
        activate(
            admin,
            other["document_id"],
            other["version_id"],
            None,
            "idem-other-act",
            scope_id=OTHER_SCOPE,
        ).status_code
        == 200
    )

    restricted = create_document(
        admin,
        fake_assets,
        PLATFORM_TEXT,
        idem_key="idem-restricted",
        access_scope="restricted",
        title="受限权限的快照",
    ).json()
    activate(
        admin, restricted["document_id"], restricted["version_id"], None, "idem-restricted-act"
    )

    body = search(admin, VISIBILITY_TERM).json()
    document_ids = {item["document_id"] for item in body["candidates"]}
    assert document_ids == {local["document_id"]}

    # 另一个范围的数据一律不出现
    cross = search(admin, VISIBILITY_TERM, scope_id=OTHER_SCOPE).json()
    assert {item["document_id"] for item in cross["candidates"]} == {other["document_id"]}

    # 显式指定授权范围时只返回该授权范围的文档
    restricted_body = search(admin, VISIBILITY_TERM, access_scope="restricted").json()
    assert {item["document_id"] for item in restricted_body["candidates"]} == {
        restricted["document_id"]
    }


def test_platform_market_and_category_filters_keep_general_norms(
    admin: Admin, fake_assets: FakeAssets
) -> None:
    shopify = create_document(
        admin, fake_assets, PLATFORM_TEXT, idem_key="idem-shopify"
    ).json()
    activate(admin, shopify["document_id"], shopify["version_id"], None, "idem-shopify-act")

    other_platform = create_document(
        admin,
        fake_assets,
        OTHER_PLATFORM_TEXT,
        idem_key="idem-other-platform",
        platform="amazon",
        title="其他平台快照",
    ).json()
    activate(
        admin,
        other_platform["document_id"],
        other_platform["version_id"],
        None,
        "idem-other-platform-act",
    )

    general = create_document(
        admin,
        fake_assets,
        GENERAL_TEXT,
        idem_key="idem-general",
        platform=None,
        market=None,
        category=None,
        title="适用通用规范",
    ).json()
    activate(admin, general["document_id"], general["version_id"], None, "idem-general-act")

    body = search(admin, VISIBILITY_FIELD, platform="shopify", market="US", category="backpack").json()
    document_ids = {item["document_id"] for item in body["candidates"]}
    assert shopify["document_id"] in document_ids
    # 未标注平台、市场与类目的适用通用规范必须保留
    assert general["document_id"] in document_ids
    # 其他平台的快照被过滤掉
    assert other_platform["document_id"] not in document_ids
    assert body["filters"]["platform"] == "shopify"
    assert body["filters"]["market"] == "US"
    assert body["filters"]["category"] == "backpack"


# --- 激活前验证新索引 -------------------------------------------------


def test_activation_requires_verified_index_and_keeps_old_version(
    admin: Admin, fake_assets: FakeAssets, fake_knowledge: FakeKnowledge
) -> None:
    first = create_document(
        admin, fake_assets, PLATFORM_TEXT, idem_key="idem-verify-1"
    ).json()
    document_id = first["document_id"]
    assert activate(
        admin, document_id, first["version_id"], None, "idem-verify-act-1"
    ).status_code == 200

    # 新版本解析失败：没有任何可用片段，新索引未通过验证
    broken = create_document(
        admin,
        fake_assets,
        BROKEN_TEXT,
        idem_key="idem-verify-2",
        document_id=document_id,
        version_label="v2",
    ).json()
    assert broken["status"] == "failed"

    rejected = activate(
        admin, document_id, broken["version_id"], first["version_id"], "idem-verify-act-2"
    )
    assert rejected.status_code == 409
    assert rejected.json()["code"] in ("DOCUMENT_PARSE_FAILED", "INDEX_NOT_VERIFIED")

    # 激活版本保持旧版
    detail = admin.get(f"{DOCUMENTS_PATH}/{document_id}").json()
    assert detail["active_version_id"] == first["version_id"]

    # 检索仍然只命中旧版本
    body = search(admin, VISIBILITY_TERM).json()
    assert {item["version_id"] for item in body["candidates"]} == {first["version_id"]}
    assert fake_knowledge.documents[document_id].active_version_id == first["version_id"]


def test_activation_without_usable_chunks_is_rejected(
    admin: Admin, fake_assets: FakeAssets, fake_knowledge: FakeKnowledge
) -> None:
    first = create_document(
        admin, fake_assets, PLATFORM_TEXT, idem_key="idem-empty-1"
    ).json()
    document_id = first["document_id"]
    activate(admin, document_id, first["version_id"], None, "idem-empty-act-1")

    # 人工清空新版本的片段，模拟索引未建立
    second = create_document(
        admin,
        fake_assets,
        ENTERPRISE_TEXT,
        idem_key="idem-empty-2",
        document_id=document_id,
        version_label="v2",
    ).json()
    fake_knowledge.chunks[second["version_id"]] = []

    rejected = activate(
        admin, document_id, second["version_id"], first["version_id"], "idem-empty-act-2"
    )
    assert rejected.status_code == 409
    assert rejected.json()["code"] == "INDEX_NOT_VERIFIED"
    assert fake_knowledge.documents[document_id].active_version_id == first["version_id"]

    body = search(admin, VISIBILITY_TERM).json()
    assert {item["version_id"] for item in body["candidates"]} == {first["version_id"]}


def test_activation_switches_atomically_after_verification(
    admin: Admin, fake_assets: FakeAssets
) -> None:
    first = create_document(
        admin, fake_assets, PLATFORM_TEXT, idem_key="idem-switch-1"
    ).json()
    document_id = first["document_id"]
    activate(admin, document_id, first["version_id"], None, "idem-switch-act-1")

    second = create_document(
        admin,
        fake_assets,
        ENTERPRISE_TEXT,
        idem_key="idem-switch-2",
        document_id=document_id,
        version_label="v2",
    ).json()
    switched = activate(
        admin, document_id, second["version_id"], first["version_id"], "idem-switch-act-2"
    )
    assert switched.status_code == 200, switched.text
    assert switched.json()["active_version_id"] == second["version_id"]
    assert switched.json()["previous_active_version_id"] == first["version_id"]

    # 切换后默认检索命中新版本；旧快照仍可显式复盘
    body = search(admin, "净重").json()
    assert {item["version_id"] for item in body["candidates"]} == {second["version_id"]}
    old = search(admin, VISIBILITY_TERM, snapshot_version_id=first["version_id"]).json()
    assert {item["version_id"] for item in old["candidates"]} == {first["version_id"]}


# --- 文档变化只提示复查执行规则 ---------------------------------------


def test_document_change_only_prompts_rule_review(
    admin: Admin, fake_assets: FakeAssets
) -> None:
    first = create_document(
        admin, fake_assets, PLATFORM_TEXT, idem_key="idem-notice-1"
    ).json()
    document_id = first["document_id"]
    activate(admin, document_id, first["version_id"], None, "idem-notice-act-1")

    before = search(admin, VISIBILITY_TERM).json()
    assert before["notices"] == []

    create_document(
        admin,
        fake_assets,
        ENTERPRISE_TEXT,
        idem_key="idem-notice-2",
        document_id=document_id,
        version_label="v2",
    )

    after = search(admin, VISIBILITY_TERM).json()
    assert after["notices"]
    notice = after["notices"][0]
    assert notice["code"] == retrieval_module.NOTICE_REVIEW_EXECUTION_RULES
    assert notice["document_id"] == document_id
    assert "复查执行规则" in notice["message"]
    assert "程序校验逻辑不变" in notice["message"]

    # 只提示，不改写任何检索结果：未激活的新版本不参与检索
    assert {item["version_id"] for item in after["candidates"]} == {first["version_id"]}


def test_broken_document_never_contributes_candidates(
    admin: Admin, fake_assets: FakeAssets
) -> None:
    created = create_document(
        admin, fake_assets, BROKEN_TEXT, idem_key="idem-broken", title="损坏文档"
    ).json()
    assert created["status"] == "failed"
    body = search(admin, VISIBILITY_TERM).json()
    assert all(item["document_id"] != created["document_id"] for item in body["candidates"])
