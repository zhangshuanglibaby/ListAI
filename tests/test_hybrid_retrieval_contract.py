"""双语向量检索与 RRF 融合契约测试（不需要 Docker）。

查询扩展、打分排序直接复用 ``app/retrieval.py``，向量校验、RRF 融合与最终证据选择直接复用
``app/vector_retrieval.py`` 的真实实现；知识存储用内存替身，逐条断言任务 36 的验收要求：

- 1024 维向量校验：维度错误、非有限值、零向量与非法距离都被拒绝；
- 两路都先过滤范围与版本，各取至多十条；按片段身份去重，RRF 从排名 1 起累加倒数贡献，
  平滑参数与并列顺序随响应给出；
- 保留融合前八条，最终选三至五条，可用证据不足三条时全部保留；按需补父章节；重排默认关闭；
- 离线只用预置匹配向量；没有查询向量时明确退化为关键词且不标作混合成功；
  真实向量请求需要逐任务授权，接口不发起任何调用；
- 自动验证：用两组已知排名的夹具手算比对融合结果，覆盖重复片段、不可见版本、错误维度、
  无向量与重启后稳定排序。
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Iterator, Sequence

import pytest
from fastapi.testclient import TestClient

import app.knowledge as knowledge_module
import app.main as main
import app.retrieval as retrieval_module
import app.vector_retrieval as vector_module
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
HYBRID_PATH = "/api/v1/retrieval/hybrid"
NORMAL_SCOPE = workspace_module.NORMAL_SCOPE_ID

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

ENTERPRISE_TEXT = "\n".join(
    [
        "# 内部刊登规范",
        "PRICE_REQUIRED: 必须人工确认有效美元售价。",
        "",
        "# 术语",
        "净重: 商品不含包装的重量。",
    ]
)

VISIBILITY_TERM = "在线商店可见性"
VISIBILITY_FIELD = "Published on online store"
VISIBILITY_RULE_NUMBER = "VISIBILITY_RULE"

K = vector_module.RRF_SMOOTHING_K


def contribution(rank: int) -> float:
    return 1.0 / float(K + rank)


# --- 内存替身 ---------------------------------------------------------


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
    """内存工作台存储：只需要幂等记录。"""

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


class FakeKnowledge:
    """内存知识存储：检索读取与向量索引按 ``app/knowledge.py`` 的真实语义实现。

    向量校验与距离计算直接复用 ``app/vector_retrieval.py``；索引状态流转与
    ``knowledge_embedding_indexes`` 一致：building → verified → active。
    """

    KnowledgeStoreError = knowledge_module.KnowledgeStoreError
    InvalidCursorError = knowledge_module.InvalidCursorError
    DocumentNotFoundError = knowledge_module.DocumentNotFoundError
    RevisionConflictError = knowledge_module.RevisionConflictError
    VersionNotReadyError = knowledge_module.VersionNotReadyError
    DocumentParseFailedError = knowledge_module.DocumentParseFailedError
    IndexNotVerifiedError = knowledge_module.IndexNotVerifiedError
    EmbeddingVectorInvalidError = knowledge_module.EmbeddingVectorInvalidError
    EmbeddingIndexNotFoundError = knowledge_module.EmbeddingIndexNotFoundError
    EmbeddingIndexNotVerifiedError = knowledge_module.EmbeddingIndexNotVerifiedError
    EmbeddingRevisionConflictError = knowledge_module.EmbeddingRevisionConflictError
    EmbeddingDistanceInvalidError = knowledge_module.EmbeddingDistanceInvalidError

    FAILED_STATUS = knowledge_module.FAILED_STATUS
    DEFAULT_LIMIT = knowledge_module.DEFAULT_LIMIT
    MAX_LIMIT = knowledge_module.MAX_LIMIT

    embedding_index_payload = staticmethod(knowledge_module.embedding_index_payload)

    def __init__(self) -> None:
        self.documents: dict[str, knowledge_module.DocumentRecord] = {}
        self.versions: dict[str, knowledge_module.VersionRecord] = {}
        self.chunks: dict[str, list[knowledge_module.ChunkRecord]] = {}
        self.indexes: dict[str, knowledge_module.EmbeddingIndexRecord] = {}
        self.embeddings: dict[str, dict[str, tuple[float, ...]]] = {}
        self._counter = 0

    def _now(self) -> datetime:
        self._counter += 1
        return datetime.now(timezone.utc) + timedelta(microseconds=self._counter)

    # --- 文档与片段 ---------------------------------------------------

    def add_document(
        self,
        scope_id: str,
        *,
        title: str,
        text: str,
        source_type: str = "platform_snapshot",
        version_label: str = "v1",
        language: str = "zh-CN",
        platform: str | None = "shopify",
        market: str | None = "US",
        category: str | None = "backpack",
        access_scope: str = "admin",
        document_id: str | None = None,
        version_id: str | None = None,
        active: bool = True,
    ) -> tuple[str, str]:
        now = self._now()
        digest = knowledge_module.compute_content_digest(text.encode("utf-8"))
        outcome = knowledge_module.parse_document_text(text)
        assert outcome.failure_reason is None

        document_id = document_id or f"doc-{len(self.documents) + 1:04d}"
        version_id = version_id or f"ver-{len(self.versions) + 1:04d}"
        existing = self.documents.get(document_id)
        active_version_id = (
            version_id
            if active
            else (existing.active_version_id if existing is not None else None)
        )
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
            effective_from=None,
            source_url="https://example.invalid/docs/visibility",
            active_version_id=active_version_id,
            created_at=existing.created_at if existing is not None else now,
            updated_at=now,
        )
        version = knowledge_module.VersionRecord(
            version_id=version_id,
            document_id=document_id,
            scope_id=scope_id,
            version_number=1,
            version_label=version_label,
            status=(
                knowledge_module.ACTIVE_STATUS
                if active
                else knowledge_module.REVIEW_READY_STATUS
            ),
            content_digest=digest,
            failure_reason=None,
            asset_id=None,
            created_at=now,
            updated_at=now,
        )
        self.documents[document_id] = document
        self.versions[version_id] = version

        records: list[knowledge_module.ChunkRecord] = []
        for index, parsed in enumerate(outcome.chunks):
            records.append(
                knowledge_module.ChunkRecord(
                    chunk_id=f"chk-{version_id}-{index:04d}",
                    document_id=document_id,
                    version_id=version_id,
                    scope_id=scope_id,
                    chunk_index=index,
                    parent_section=parsed.parent_section,
                    content=parsed.content,
                    language=language,
                    source_type=source_type,
                    source_url="https://example.invalid/docs/visibility",
                    rule_number=parsed.rule_number,
                    term=parsed.term,
                    created_at=now,
                )
            )
        self.chunks[version_id] = records
        return document_id, version_id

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

    @staticmethod
    def _matches_annotations(
        document: knowledge_module.DocumentRecord,
        platform: str | None,
        market: str | None,
        category: str | None,
    ) -> bool:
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

    def list_documents_pending_review(
        self, scope_id: str, *, access_scope: str
    ) -> list[str]:
        return []

    # --- 向量索引 -----------------------------------------------------

    def _visible_versions(
        self,
        scope_id: str,
        access_scope: str,
        platform: str | None,
        market: str | None,
        category: str | None,
        snapshot_version_id: str | None,
    ) -> set[str]:
        snapshot = (snapshot_version_id or "").strip()
        visible: set[str] = set()
        for document in self.documents.values():
            if document.scope_id != scope_id or document.access_scope != access_scope:
                continue
            if not self._matches_annotations(document, platform, market, category):
                continue
            target = snapshot or (document.active_version_id or "")
            if not target:
                continue
            version = self.versions.get(target)
            if version is None or version.document_id != document.document_id:
                continue
            if version.status == self.FAILED_STATUS:
                continue
            visible.add(target)
        return visible

    def build_embedding_index(
        self,
        scope_id: str,
        document_id: str,
        version_id: str,
        *,
        model_id: str,
        preprocessing_version: str,
        vectors: dict[str, Sequence[float]],
    ) -> knowledge_module.EmbeddingIndexRecord:
        version = self.get_version(scope_id, document_id, version_id)
        if version is None:
            raise self.VersionNotReadyError("version not found")
        if version.status == self.FAILED_STATUS:
            raise self.DocumentParseFailedError("version parse failed")

        validated: dict[str, tuple[float, ...]] = {}
        for chunk_id, values in (vectors or {}).items():
            try:
                validated[str(chunk_id)] = vector_module.validate_vector(values)
            except vector_module.VectorValidationError as exc:
                raise self.EmbeddingVectorInvalidError(exc.code, exc.message) from exc

        known = {chunk.chunk_id for chunk in self.chunks.get(version_id, [])}
        for chunk_id in validated:
            if chunk_id not in known:
                raise self.EmbeddingIndexNotVerifiedError("chunk not in version")

        now = self._now()
        index_id = f"emb-{len(self.indexes) + 1:04d}"
        record = knowledge_module.EmbeddingIndexRecord(
            index_id=index_id,
            scope_id=scope_id,
            document_id=document_id,
            version_id=version_id,
            model_id=model_id,
            preprocessing_version=preprocessing_version,
            content_digest=version.content_digest,
            dimension=vector_module.EMBEDDING_DIMENSION,
            status=knowledge_module.EMBEDDING_BUILDING_STATUS,
            failure_reason=None,
            chunk_count=len(validated),
            created_at=now,
            updated_at=now,
        )
        self.indexes[index_id] = record
        self.embeddings[index_id] = validated
        return record

    def _replace_index(
        self, index_id: str, **changes: Any
    ) -> knowledge_module.EmbeddingIndexRecord:
        current = self.indexes[index_id]
        payload = {
            "index_id": current.index_id,
            "scope_id": current.scope_id,
            "document_id": current.document_id,
            "version_id": current.version_id,
            "model_id": current.model_id,
            "preprocessing_version": current.preprocessing_version,
            "content_digest": current.content_digest,
            "dimension": current.dimension,
            "status": current.status,
            "failure_reason": current.failure_reason,
            "chunk_count": current.chunk_count,
            "created_at": current.created_at,
            "updated_at": self._now(),
        }
        payload.update(changes)
        record = knowledge_module.EmbeddingIndexRecord(**payload)
        self.indexes[index_id] = record
        return record

    def verify_embedding_index(
        self, scope_id: str, index_id: str
    ) -> knowledge_module.EmbeddingIndexRecord:
        index = self.indexes.get(index_id)
        if index is None or index.scope_id != scope_id:
            raise self.EmbeddingIndexNotFoundError("embedding index not found")
        version = self.versions.get(index.version_id)
        if version is None:
            raise self.EmbeddingIndexNotVerifiedError("version not found")

        failure_reason: str | None = None
        if int(index.dimension) != vector_module.EMBEDDING_DIMENSION:
            failure_reason = "维度不符"
        elif index.content_digest != version.content_digest:
            failure_reason = "索引内容摘要与当前版本不一致，需重建后再验证"
        elif version.status == self.FAILED_STATUS:
            failure_reason = "目标版本解析失败，不能建立向量索引"
        else:
            expected = {chunk.chunk_id for chunk in self.chunks.get(index.version_id, [])}
            stored = self.embeddings.get(index_id, {})
            if not expected:
                failure_reason = "目标版本没有任何可用片段"
            elif set(stored) != expected:
                failure_reason = "向量未覆盖该版本的全部片段"
            else:
                for chunk_id, vector in stored.items():
                    try:
                        validated = vector_module.validate_vector(vector)
                        vector_module.cosine_distance(validated, validated)
                    except vector_module.VectorValidationError as exc:
                        failure_reason = (
                            f"片段 {chunk_id} 的向量未通过校验：{exc.message}"
                        )
                        break

        if failure_reason is not None:
            self._replace_index(
                index_id,
                status=knowledge_module.EMBEDDING_FAILED_STATUS,
                failure_reason=failure_reason,
            )
            raise self.EmbeddingIndexNotVerifiedError(failure_reason)

        return self._replace_index(
            index_id, status=knowledge_module.EMBEDDING_VERIFIED_STATUS, failure_reason=None
        )

    def activate_embedding_index(
        self, scope_id: str, index_id: str, expected_active_index_id: str | None
    ) -> knowledge_module.EmbeddingIndexRecord:
        index = self.indexes.get((index_id or "").strip())
        if index is None or index.scope_id != scope_id:
            raise self.EmbeddingIndexNotFoundError("embedding index not found")

        current_id: str | None = None
        for candidate in self.indexes.values():
            if (
                candidate.scope_id == scope_id
                and candidate.version_id == index.version_id
                and candidate.status == knowledge_module.EMBEDDING_ACTIVE_STATUS
            ):
                current_id = candidate.index_id
                break
        expected = (expected_active_index_id or "").strip() or None
        if current_id != expected:
            raise self.EmbeddingRevisionConflictError(current_id)

        if index.status != knowledge_module.EMBEDDING_VERIFIED_STATUS:
            raise self.EmbeddingIndexNotVerifiedError("index not verified")

        version = self.versions.get(index.version_id)
        if version is None or index.content_digest != version.content_digest:
            raise self.EmbeddingIndexNotVerifiedError(
                "索引内容摘要与当前版本不一致，需重建并验证后再切换"
            )

        if current_id is not None and current_id != index.index_id:
            self._replace_index(
                current_id, status=knowledge_module.EMBEDDING_SUPERSEDED_STATUS
            )
        return self._replace_index(
            index.index_id, status=knowledge_module.EMBEDDING_ACTIVE_STATUS
        )

    def count_vector_index_states(
        self,
        scope_id: str,
        *,
        access_scope: str,
        model_id: str,
        preprocessing_version: str,
        platform: str | None = None,
        market: str | None = None,
        category: str | None = None,
        snapshot_version_id: str | None = None,
    ) -> dict[str, int]:
        visible = self._visible_versions(
            scope_id, access_scope, platform, market, category, snapshot_version_id
        )
        usable = 0
        active = 0
        for index in self.indexes.values():
            if index.scope_id != scope_id or index.version_id not in visible:
                continue
            if index.status != knowledge_module.EMBEDDING_ACTIVE_STATUS:
                continue
            active += 1
            version = self.versions.get(index.version_id)
            if (
                version is not None
                and index.model_id == model_id
                and index.preprocessing_version == preprocessing_version
                and index.content_digest == version.content_digest
            ):
                usable += 1
        return {"usable": usable, "active": active}

    def search_vector_rows(
        self,
        scope_id: str,
        *,
        access_scope: str,
        query_vector: Sequence[float],
        model_id: str,
        preprocessing_version: str,
        platform: str | None = None,
        market: str | None = None,
        category: str | None = None,
        snapshot_version_id: str | None = None,
        limit: int = 10,
    ) -> list[knowledge_module.VectorRow]:
        try:
            validated_query = vector_module.validate_vector(query_vector)
        except vector_module.VectorValidationError as exc:
            raise self.EmbeddingVectorInvalidError(exc.code, exc.message) from exc

        visible = self._visible_versions(
            scope_id, access_scope, platform, market, category, snapshot_version_id
        )
        rows: list[tuple[float, str, str, int, knowledge_module.VectorRow]] = []
        for index in self.indexes.values():
            if index.scope_id != scope_id or index.version_id not in visible:
                continue
            if index.status != knowledge_module.EMBEDDING_ACTIVE_STATUS:
                continue
            version = self.versions.get(index.version_id)
            if version is None:
                continue
            if (
                index.model_id != model_id
                or index.preprocessing_version != preprocessing_version
                or index.content_digest != version.content_digest
            ):
                continue
            for chunk in self.chunks.get(index.version_id, []):
                vector = self.embeddings.get(index.index_id, {}).get(chunk.chunk_id)
                if vector is None:
                    continue
                distance = vector_module.cosine_distance(validated_query, vector)
                row = knowledge_module.VectorRow(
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
                    document_title=self.documents[chunk.document_id].title,
                    version_label=version.version_label,
                    index_id=index.index_id,
                    vector=vector,
                    distance=distance,
                )
                rows.append(
                    (
                        distance,
                        chunk.document_id,
                        chunk.version_id,
                        chunk.chunk_index,
                        row,
                    )
                )

        rows.sort(key=lambda entry: (entry[0], entry[1], entry[2], entry[3]))
        capped = max(0, min(int(limit), 10))
        return [entry[4] for entry in rows[:capped]]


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
def fake_knowledge(monkeypatch: pytest.MonkeyPatch) -> FakeKnowledge:
    fake = FakeKnowledge()
    monkeypatch.setattr(main, "knowledge", fake)
    return fake


@pytest.fixture()
def admin(
    monkeypatch: pytest.MonkeyPatch,
    fake_workspace: FakeWorkspace,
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


def hybrid(admin: Admin, question: str, **params: Any):
    query: dict[str, Any] = {"q": question}
    query.update({key: value for key, value in params.items() if value is not None})
    return admin.get(HYBRID_PATH, params=query)


# --- 纯函数：向量校验 -------------------------------------------------


def test_vector_validation_requires_1024_finite_non_zero_values() -> None:
    good = [0.0] * vector_module.EMBEDDING_DIMENSION
    good[0] = 1.0
    assert len(vector_module.validate_vector(good)) == vector_module.EMBEDDING_DIMENSION

    with pytest.raises(vector_module.VectorValidationError) as wrong_dimension:
        vector_module.validate_vector([1.0, 2.0])
    assert wrong_dimension.value.code == vector_module.VALIDATION_DIMENSION_MISMATCH

    non_finite = list(good)
    non_finite[1] = float("nan")
    with pytest.raises(vector_module.VectorValidationError) as non_finite_error:
        vector_module.validate_vector(non_finite)
    assert non_finite_error.value.code == vector_module.VALIDATION_NON_FINITE

    infinite = list(good)
    infinite[1] = float("inf")
    with pytest.raises(vector_module.VectorValidationError) as infinite_error:
        vector_module.validate_vector(infinite)
    assert infinite_error.value.code == vector_module.VALIDATION_NON_FINITE

    with pytest.raises(vector_module.VectorValidationError) as zero_error:
        vector_module.validate_vector([0.0] * vector_module.EMBEDDING_DIMENSION)
    assert zero_error.value.code == vector_module.VALIDATION_ZERO_VECTOR

    with pytest.raises(vector_module.VectorValidationError) as distance_error:
        vector_module.validate_distance(float("nan"))
    assert distance_error.value.code == vector_module.VALIDATION_DISTANCE_INVALID

    with pytest.raises(vector_module.VectorValidationError) as range_error:
        vector_module.validate_distance(3.5)
    assert range_error.value.code == vector_module.VALIDATION_DISTANCE_INVALID


def test_preset_vectors_are_offline_and_1024_dimensional() -> None:
    vector = vector_module.preset_matching_vector(VISIBILITY_TERM)
    assert vector is not None
    assert len(vector) == vector_module.EMBEDDING_DIMENSION
    assert all(math.isfinite(value) for value in vector)
    # 预置匹配向量不联网、不调用任何模型：同一文本结果稳定
    assert vector == vector_module.preset_matching_vector(VISIBILITY_TERM)
    # 未命中任何预置概念时没有向量
    assert vector_module.preset_matching_vector("完全无关的措辞") is None


def test_rank_vector_candidates_rejects_wrong_dimension_rows() -> None:
    query = vector_module.preset_matching_vector(VISIBILITY_TERM)
    assert query is not None

    @dataclass(frozen=True)
    class Row:
        chunk_id: str
        document_id: str
        version_id: str
        chunk_index: int
        vector: tuple[float, ...]

    good = tuple(query)
    ranking = vector_module.rank_vector_candidates(
        query,
        [
            Row("chk-good", "doc-1", "ver-1", 0, good),
            Row("chk-bad", "doc-1", "ver-1", 1, (1.0, 2.0)),
        ],
    )
    assert [item["chunk_id"] for item in ranking.candidates] == ["chk-good"]
    assert ranking.rejected and ranking.rejected[0]["chunk_id"] == "chk-bad"
    assert ranking.rejected[0]["code"] == vector_module.VALIDATION_DIMENSION_MISMATCH


# --- 纯函数：RRF 手算比对 ---------------------------------------------


def _item(chunk_id: str, document_id: str, version_id: str, chunk_index: int) -> dict[str, Any]:
    return {
        "chunk_id": chunk_id,
        "document_id": document_id,
        "version_id": version_id,
        "chunk_index": chunk_index,
        "parent_section": "章节",
        "content": "内容",
    }


def test_rrf_matches_hand_computed_fixture_group_one() -> None:
    """夹具一：关键词 [A,B,C,D]，向量 [C,A,E]；按 1/(60+rank) 手算比对。"""
    keyword = [
        _item("A", "doc-1", "ver-1", 0),
        _item("B", "doc-1", "ver-1", 1),
        _item("C", "doc-1", "ver-1", 2),
        _item("D", "doc-1", "ver-1", 3),
    ]
    vector = [
        _item("C", "doc-1", "ver-1", 2),
        _item("A", "doc-1", "ver-1", 0),
        _item("E", "doc-1", "ver-1", 4),
    ]

    fused = vector_module.fuse_rankings(keyword, vector)
    expected_scores = {
        "A": contribution(1) + contribution(2),
        "B": contribution(2),
        "C": contribution(3) + contribution(1),
        "D": contribution(4),
        "E": contribution(3),
    }
    expected_order = sorted(
        expected_scores,
        key=lambda key: (-expected_scores[key], key),
    )

    assert [item["chunk_id"] for item in fused] == expected_order
    for item in fused:
        assert item["fused_score"] == pytest.approx(expected_scores[item["chunk_id"]], abs=1e-8)

    by_id = {item["chunk_id"]: item for item in fused}
    assert by_id["A"]["keyword_rank"] == 1
    assert by_id["A"]["vector_rank"] == 2
    assert by_id["C"]["keyword_rank"] == 3
    assert by_id["C"]["vector_rank"] == 1
    assert by_id["B"]["vector_rank"] is None
    assert by_id["E"]["keyword_rank"] is None
    # 重复片段只出现一次，两路贡献各累加一次
    assert len(fused) == 5
    assert len(by_id["A"]["contributions"]) == 2
    assert {entry["path"] for entry in by_id["A"]["contributions"]} == {
        vector_module.PATH_KEYWORD,
        vector_module.PATH_VECTOR,
    }
    # 排名从 1 起
    assert all(entry["rank"] >= 1 for entry in by_id["A"]["contributions"])


def test_rrf_matches_hand_computed_fixture_group_two_with_stable_ties() -> None:
    """夹具二：关键词 [X,Y]，向量 [Y,X]；两路得分相同，按固定并列顺序决出先后。"""
    keyword = [_item("X", "doc-2", "ver-2", 0), _item("Y", "doc-2", "ver-2", 1)]
    vector = [_item("Y", "doc-2", "ver-2", 1), _item("X", "doc-2", "ver-2", 0)]

    fused = vector_module.fuse_rankings(keyword, vector)
    score = contribution(1) + contribution(2)
    assert [item["chunk_id"] for item in fused] == ["X", "Y"]
    assert fused[0]["fused_score"] == pytest.approx(score, abs=1e-8)
    assert fused[1]["fused_score"] == pytest.approx(score, abs=1e-8)
    # 并列顺序：先比最好名次，再比关键词名次；重复调用结果完全一致（重启后稳定）
    assert fused[0]["keyword_rank"] == 1
    again = vector_module.fuse_rankings(list(keyword), list(vector))
    assert [item["chunk_id"] for item in again] == ["X", "Y"]
    assert [item["fused_score"] for item in again] == [
        item["fused_score"] for item in fused
    ]


def test_tie_break_order_is_documented_and_stable() -> None:
    """并列顺序按固定规则决出先后：最好名次、关键词名次、向量名次，再按文档与片段序号。"""
    keyword = [
        _item("Z", "doc-2", "ver-2", 1),
        _item("Y", "doc-1", "ver-1", 0),
    ]
    vector = [
        _item("Y", "doc-1", "ver-1", 0),
        _item("Z", "doc-2", "ver-2", 1),
    ]
    fused = vector_module.fuse_rankings(keyword, vector)
    # 两路得分相同；关键词名次更靠前的 Z 排在前面
    assert [item["chunk_id"] for item in fused] == ["Z", "Y"]
    assert fused[0]["fused_score"] == pytest.approx(fused[1]["fused_score"], abs=1e-12)
    assert vector_module.TIE_BREAK_ORDER[0] == "fused_score_desc"
    assert vector_module.TIE_BREAK_ORDER[1] == "best_rank_asc"
    # 重复调用顺序不变
    assert [
        item["chunk_id"] for item in vector_module.fuse_rankings(keyword, vector)
    ] == ["Z", "Y"]


def test_duplicate_chunks_are_deduplicated_by_identity() -> None:
    keyword = [
        _item("A", "doc-1", "ver-1", 0),
        _item("A", "doc-1", "ver-1", 0),
        _item("B", "doc-1", "ver-1", 1),
    ]
    vector = [_item("A", "doc-1", "ver-1", 0)]

    fused = vector_module.fuse_rankings(keyword, vector)
    assert [item["chunk_id"] for item in fused] == ["A", "B"]
    # 同一路内重复片段先去重，再从排名 1 起连续编号，只计一次贡献
    by_id = {item["chunk_id"]: item for item in fused}
    assert by_id["A"]["keyword_rank"] == 1
    assert by_id["A"]["vector_rank"] == 1
    assert by_id["A"]["fused_score"] == pytest.approx(
        contribution(1) + contribution(1), abs=1e-8
    )
    assert by_id["B"]["keyword_rank"] == 2
    assert by_id["B"]["fused_score"] == pytest.approx(contribution(2), abs=1e-8)


def test_fusion_keeps_top_eight_and_final_selects_three_to_five() -> None:
    keyword = [_item(f"K{index}", "doc-1", "ver-1", index) for index in range(10)]
    vector = [_item(f"V{index}", "doc-2", "ver-2", index) for index in range(10)]

    fused = vector_module.fuse_rankings(keyword, vector)
    assert len(fused) == vector_module.FUSED_LIMIT
    assert [item["fused_rank"] for item in fused] == list(range(1, 9))

    final = vector_module.select_final_evidence(fused)
    assert final["min_count"] == vector_module.FINAL_MIN_EVIDENCE
    assert final["max_count"] == vector_module.FINAL_MAX_EVIDENCE
    assert final["selected_count"] == vector_module.FINAL_MAX_EVIDENCE
    assert final["insufficient_evidence"] is False
    assert final["rerank"]["enabled"] is False
    assert final["items"] == fused[: vector_module.FINAL_MAX_EVIDENCE]

    # 可用证据不足三条时全部保留
    few = vector_module.select_final_evidence(fused[:2])
    assert few["selected_count"] == 2
    assert few["insufficient_evidence"] is True
    assert few["items"] == fused[:2]


def test_each_path_takes_at_most_ten_candidates() -> None:
    query = vector_module.preset_matching_vector(VISIBILITY_TERM)
    assert query is not None
    rows = [
        {
            "chunk_id": f"chk-{index:02d}",
            "document_id": "doc-1",
            "version_id": "ver-1",
            "chunk_index": index,
            "vector": tuple(query),
        }
        for index in range(15)
    ]
    ranking = vector_module.rank_vector_candidates(query, rows)
    assert len(ranking.candidates) == vector_module.MAX_PATH_CANDIDATES
    assert [item["rank"] for item in ranking.candidates] == list(
        range(1, vector_module.MAX_PATH_CANDIDATES + 1)
    )


def test_parent_section_is_supplemented_when_missing_on_primary_path() -> None:
    keyword = [
        {
            "chunk_id": "A",
            "document_id": "doc-1",
            "version_id": "ver-1",
            "chunk_index": 0,
            "parent_section": "",
            "content": "内容",
        }
    ]
    vector = [
        {
            "chunk_id": "A",
            "document_id": "doc-1",
            "version_id": "ver-1",
            "chunk_index": 0,
            "parent_section": "在线商店状态",
            "content": "内容",
        }
    ]
    fused = vector_module.fuse_rankings(keyword, vector)
    assert fused[0]["parent_section"] == "在线商店状态"
    assert fused[0]["parent_section_supplemented"] is True


# --- 接口：混合检索 ---------------------------------------------------


def test_hybrid_requires_admin_session() -> None:
    anonymous = TestClient(main.app)
    anonymous.cookies.clear()
    response = anonymous.get(HYBRID_PATH, params={"q": VISIBILITY_TERM})
    assert response.status_code == 401


def test_hybrid_rejects_empty_and_overlong_question(admin: Admin) -> None:
    assert admin.get(HYBRID_PATH, params={"q": "   "}).status_code == 422
    assert admin.get(HYBRID_PATH).status_code == 422
    overlong = "词" * (retrieval_module.MAX_QUESTION_LENGTH + 1)
    assert admin.get(HYBRID_PATH, params={"q": overlong}).status_code == 422


def test_hybrid_reports_both_paths_fusion_and_final_evidence(
    admin: Admin, fake_knowledge: FakeKnowledge
) -> None:
    document_id, version_id = fake_knowledge.add_document(
        NORMAL_SCOPE, title="在线商店状态快照", text=PLATFORM_TEXT
    )

    body = hybrid(admin, VISIBILITY_TERM).json()

    assert body["mode"] == vector_module.MODE_HYBRID
    assert body["hybrid_succeeded"] is True
    assert body["degradation"] is None
    assert body["question"] == VISIBILITY_TERM
    assert VISIBILITY_FIELD in body["expanded_terms"]

    keyword = body["keyword"]
    vector = body["vector"]
    assert keyword["candidate_limit"] == vector_module.MAX_PATH_CANDIDATES
    assert vector["candidate_limit"] == vector_module.MAX_PATH_CANDIDATES
    assert 1 <= len(keyword["candidates"]) <= vector_module.MAX_PATH_CANDIDATES
    assert 1 <= len(vector["candidates"]) <= vector_module.MAX_PATH_CANDIDATES
    assert vector["role"] == vector_module.EMBEDDING_ROLE
    assert vector["dimension"] == vector_module.EMBEDDING_DIMENSION
    assert vector["distance_metric"] == vector_module.DISTANCE_METRIC
    assert vector["source"] == vector_module.SOURCE_PRESET
    assert vector["query_vector_present"] is True

    fusion = body["fusion"]
    assert fusion["smoothing_k"] == vector_module.RRF_SMOOTHING_K
    assert fusion["rank_origin"] == 1
    assert fusion["identity"] == vector_module.IDENTITY_KEY
    assert fusion["fused_limit"] == vector_module.FUSED_LIMIT
    assert fusion["tie_break"] == list(vector_module.TIE_BREAK_ORDER)
    assert len(fusion["items"]) <= vector_module.FUSED_LIMIT

    # 融合得分等于各路倒数贡献之和
    keyword_ids = [item["chunk_id"] for item in keyword["candidates"]]
    vector_ids = [item["chunk_id"] for item in vector["candidates"]]
    for item in fusion["items"]:
        expected = 0.0
        if item["chunk_id"] in keyword_ids:
            expected += contribution(keyword_ids.index(item["chunk_id"]) + 1)
        if item["chunk_id"] in vector_ids:
            expected += contribution(vector_ids.index(item["chunk_id"]) + 1)
        assert item["fused_score"] == pytest.approx(expected, abs=1e-8)

    final = body["final"]
    assert final["rerank"]["enabled"] is False
    assert 0 < final["selected_count"] <= vector_module.FINAL_MAX_EVIDENCE
    assert final["items"] == fusion["items"][: final["selected_count"]]
    assert {item["document_id"] for item in final["items"]} == {document_id}
    assert {item["version_id"] for item in final["items"]} == {version_id}


def test_hybrid_degrades_to_keyword_without_query_vector(
    admin: Admin, fake_knowledge: FakeKnowledge
) -> None:
    fake_knowledge.add_document(
        NORMAL_SCOPE, title="在线商店状态快照", text=PLATFORM_TEXT
    )

    body = hybrid(admin, VISIBILITY_RULE_NUMBER).json()

    assert body["mode"] == vector_module.MODE_KEYWORD_ONLY
    assert body["hybrid_succeeded"] is False
    assert body["degradation"]["code"] == vector_module.DEGRADE_NO_QUERY_VECTOR
    assert body["vector"]["candidates"] == []
    assert body["vector"]["query_vector_present"] is False
    # 退化为关键词时仍返回关键词候选
    assert body["keyword"]["candidates"]
    assert vector_module.preset_matching_vector(VISIBILITY_RULE_NUMBER) is None


def test_live_vector_source_requires_per_task_authorization(admin: Admin) -> None:
    response = hybrid(admin, VISIBILITY_TERM, vector_source=vector_module.SOURCE_LIVE)
    assert response.status_code == 403
    assert response.json()["code"] == vector_module.LIVE_NOT_AUTHORIZED_CODE


def test_invisible_version_never_enters_either_path(
    admin: Admin, fake_knowledge: FakeKnowledge
) -> None:
    document_id, active_version_id = fake_knowledge.add_document(
        NORMAL_SCOPE, title="在线商店状态快照", text=PLATFORM_TEXT
    )
    # 新版本未激活：默认检索只读激活版本
    hidden_version_id = "ver-hidden"
    fake_knowledge.add_document(
        NORMAL_SCOPE,
        title="在线商店状态快照",
        text=ENTERPRISE_TEXT,
        document_id=document_id,
        version_id=hidden_version_id,
        version_label="v2",
        active=False,
    )

    body = hybrid(admin, VISIBILITY_TERM).json()
    versions = {item["version_id"] for item in body["keyword"]["candidates"]}
    versions |= {item["version_id"] for item in body["vector"]["candidates"]}
    versions |= {item["version_id"] for item in body["fusion"]["items"]}
    assert versions == {active_version_id}

    # 历史复盘必须显式指定旧快照
    snapshot = hybrid(admin, "净重", snapshot_version_id=hidden_version_id).json()
    assert {item["version_id"] for item in snapshot["keyword"]["candidates"]} == {
        hidden_version_id
    }


def test_unknown_snapshot_is_rejected(admin: Admin) -> None:
    response = hybrid(admin, VISIBILITY_TERM, snapshot_version_id="ver-missing")
    assert response.status_code == 404
    assert response.json()["code"] == "SNAPSHOT_NOT_FOUND"


def test_scope_and_access_scope_are_filtered_before_both_paths(
    admin: Admin, fake_knowledge: FakeKnowledge
) -> None:
    local_document, _ = fake_knowledge.add_document(
        NORMAL_SCOPE, title="本地快照", text=PLATFORM_TEXT
    )
    other_document, _ = fake_knowledge.add_document(
        "devflow-scope-hybrid", title="另一范围快照", text=PLATFORM_TEXT
    )
    restricted_document, _ = fake_knowledge.add_document(
        NORMAL_SCOPE,
        title="受限权限快照",
        text=PLATFORM_TEXT,
        access_scope="restricted",
    )

    body = hybrid(admin, VISIBILITY_TERM).json()
    document_ids = {item["document_id"] for item in body["keyword"]["candidates"]}
    document_ids |= {item["document_id"] for item in body["vector"]["candidates"]}
    assert document_ids == {local_document}

    cross = hybrid(admin, VISIBILITY_TERM, scope_id="devflow-scope-hybrid").json()
    assert {item["document_id"] for item in cross["keyword"]["candidates"]} == {
        other_document
    }

    restricted = hybrid(admin, VISIBILITY_TERM, access_scope="restricted").json()
    assert {item["document_id"] for item in restricted["keyword"]["candidates"]} == {
        restricted_document
    }


def test_platform_filter_keeps_general_norms_in_both_paths(
    admin: Admin, fake_knowledge: FakeKnowledge
) -> None:
    shopify_document, _ = fake_knowledge.add_document(
        NORMAL_SCOPE, title="平台快照", text=PLATFORM_TEXT
    )
    other_document, _ = fake_knowledge.add_document(
        NORMAL_SCOPE, title="其他平台快照", text=PLATFORM_TEXT, platform="amazon"
    )
    general_document, _ = fake_knowledge.add_document(
        NORMAL_SCOPE,
        title="适用通用规范",
        text=PLATFORM_TEXT,
        platform=None,
        market=None,
        category=None,
    )

    body = hybrid(admin, VISIBILITY_FIELD, platform="shopify", market="US", category="backpack").json()
    document_ids = {item["document_id"] for item in body["keyword"]["candidates"]}
    document_ids |= {item["document_id"] for item in body["vector"]["candidates"]}
    assert shopify_document in document_ids
    assert general_document in document_ids
    assert other_document not in document_ids


def test_restart_keeps_stable_ordering(
    admin: Admin, fake_knowledge: FakeKnowledge
) -> None:
    fake_knowledge.add_document(
        NORMAL_SCOPE, title="在线商店状态快照", text=PLATFORM_TEXT
    )

    first = hybrid(admin, VISIBILITY_TERM).json()
    second = hybrid(admin, VISIBILITY_TERM).json()

    assert [item["chunk_id"] for item in first["fusion"]["items"]] == [
        item["chunk_id"] for item in second["fusion"]["items"]
    ]
    assert [item["fused_score"] for item in first["fusion"]["items"]] == [
        item["fused_score"] for item in second["fusion"]["items"]
    ]
    assert [item["chunk_id"] for item in first["vector"]["candidates"]] == [
        item["chunk_id"] for item in second["vector"]["candidates"]
    ]


# --- 接口：向量索引重建、验证与切换 -----------------------------------


def test_embedding_index_must_be_verified_before_activation(
    admin: Admin, fake_knowledge: FakeKnowledge
) -> None:
    document_id, version_id = fake_knowledge.add_document(
        NORMAL_SCOPE, title="在线商店状态快照", text=PLATFORM_TEXT
    )

    built = admin.post(
        f"/api/v1/documents/{document_id}/embedding-indexes",
        {"version_id": version_id},
        "idem-embuild",
    )
    assert built.status_code == 201, built.text
    index_id = built.json()["index_id"]
    assert built.json()["status"] == knowledge_module.EMBEDDING_BUILDING_STATUS
    assert built.json()["dimension"] == vector_module.EMBEDDING_DIMENSION
    assert built.json()["model_id"] == vector_module.EMBEDDING_MODEL_ID

    # 未验证的索引不得切换
    premature = admin.post(
        f"/api/v1/documents/{document_id}/embedding-indexes/{index_id}/activate",
        {"expected_active_index_id": None},
        "idem-emactivate-early",
    )
    assert premature.status_code == 409
    assert premature.json()["code"] == vector_module.EMBEDDING_INDEX_NOT_VERIFIED_CODE

    verified = admin.post(
        f"/api/v1/documents/{document_id}/embedding-indexes/{index_id}/verify",
        {},
        "idem-emverify",
    )
    assert verified.status_code == 200, verified.text
    assert verified.json()["status"] == knowledge_module.EMBEDDING_VERIFIED_STATUS

    activated = admin.post(
        f"/api/v1/documents/{document_id}/embedding-indexes/{index_id}/activate",
        {"expected_active_index_id": None},
        "idem-emactivate",
    )
    assert activated.status_code == 200, activated.text
    assert activated.json()["status"] == knowledge_module.EMBEDDING_ACTIVE_STATUS

    body = hybrid(admin, VISIBILITY_TERM, vector_source=vector_module.SOURCE_STORED).json()
    assert body["mode"] == vector_module.MODE_HYBRID
    assert body["vector"]["source"] == vector_module.SOURCE_STORED
    assert body["vector"]["candidates"]
    assert all(
        0.0 <= item["distance"] <= 2.0 for item in body["vector"]["candidates"]
    )


def test_stored_source_degrades_when_index_is_missing_or_stale(
    admin: Admin, fake_knowledge: FakeKnowledge
) -> None:
    document_id, version_id = fake_knowledge.add_document(
        NORMAL_SCOPE, title="在线商店状态快照", text=PLATFORM_TEXT
    )

    missing = hybrid(admin, VISIBILITY_TERM, vector_source=vector_module.SOURCE_STORED).json()
    assert missing["mode"] == vector_module.MODE_KEYWORD_ONLY
    assert missing["hybrid_succeeded"] is False
    assert missing["degradation"]["code"] == vector_module.DEGRADE_NO_ACTIVE_INDEX

    built = admin.post(
        f"/api/v1/documents/{document_id}/embedding-indexes",
        {"version_id": version_id},
        "idem-stale-build",
    ).json()
    admin.post(
        f"/api/v1/documents/{document_id}/embedding-indexes/{built['index_id']}/verify",
        {},
        "idem-stale-verify",
    )
    admin.post(
        f"/api/v1/documents/{document_id}/embedding-indexes/{built['index_id']}/activate",
        {"expected_active_index_id": None},
        "idem-stale-activate",
    )

    # 预处理版本变化：旧索引不再可用，必须重建并验证后再切换
    stale = hybrid(
        admin,
        VISIBILITY_TERM,
        vector_source=vector_module.SOURCE_STORED,
        preprocessing_version="preset-v2",
    ).json()
    assert stale["mode"] == vector_module.MODE_KEYWORD_ONLY
    assert stale["hybrid_succeeded"] is False
    assert stale["degradation"]["code"] == vector_module.DEGRADE_INDEX_STALE


def test_embedding_index_verification_rejects_wrong_dimension(
    admin: Admin, fake_knowledge: FakeKnowledge
) -> None:
    document_id, version_id = fake_knowledge.add_document(
        NORMAL_SCOPE, title="在线商店状态快照", text=PLATFORM_TEXT
    )
    valid_vector = [0.0] * vector_module.EMBEDDING_DIMENSION
    valid_vector[0] = 1.0
    index = fake_knowledge.build_embedding_index(
        NORMAL_SCOPE,
        document_id,
        version_id,
        model_id=vector_module.EMBEDDING_MODEL_ID,
        preprocessing_version=vector_module.DEFAULT_PREPROCESSING_VERSION,
        vectors={
            chunk.chunk_id: list(valid_vector)
            for chunk in fake_knowledge.chunks[version_id]
        },
    )
    # 人工写入错误维度的向量：验证必须失败，索引不得切换
    fake_knowledge.embeddings[index.index_id] = {
        chunk_id: (1.0, 2.0)
        for chunk_id in fake_knowledge.embeddings[index.index_id]
    }

    rejected = admin.post(
        f"/api/v1/documents/{document_id}/embedding-indexes/{index.index_id}/verify",
        {},
        "idem-wrong-dimension",
    )
    assert rejected.status_code == 409
    assert rejected.json()["code"] == vector_module.EMBEDDING_INDEX_NOT_VERIFIED_CODE
    assert (
        fake_knowledge.indexes[index.index_id].status
        == knowledge_module.EMBEDDING_FAILED_STATUS
    )

    blocked = admin.post(
        f"/api/v1/documents/{document_id}/embedding-indexes/{index.index_id}/activate",
        {"expected_active_index_id": None},
        "idem-wrong-dimension-activate",
    )
    assert blocked.status_code == 409


def test_embedding_index_build_rejects_invalid_vector(
    admin: Admin, fake_knowledge: FakeKnowledge
) -> None:
    document_id, version_id = fake_knowledge.add_document(
        NORMAL_SCOPE, title="在线商店状态快照", text=PLATFORM_TEXT
    )
    chunk_id = fake_knowledge.chunks[version_id][0].chunk_id

    with pytest.raises(knowledge_module.EmbeddingVectorInvalidError):
        fake_knowledge.build_embedding_index(
            NORMAL_SCOPE,
            document_id,
            version_id,
            model_id=vector_module.EMBEDDING_MODEL_ID,
            preprocessing_version=vector_module.DEFAULT_PREPROCESSING_VERSION,
            vectors={chunk_id: [1.0, 2.0]},
        )
    assert fake_knowledge.indexes == {}


def test_embedding_index_endpoints_require_session_and_csrf(
    admin: Admin, fake_knowledge: FakeKnowledge
) -> None:
    document_id, version_id = fake_knowledge.add_document(
        NORMAL_SCOPE, title="在线商店状态快照", text=PLATFORM_TEXT
    )
    path = f"/api/v1/documents/{document_id}/embedding-indexes"

    anonymous = TestClient(main.app)
    anonymous.cookies.clear()
    assert anonymous.post(path, json={"version_id": version_id}).status_code == 401

    no_csrf = admin.client.post(
        path,
        json={"version_id": version_id},
        headers={"Origin": ALLOWED_ORIGIN, main.IDEMPOTENCY_HEADER_NAME: "idem-nocsrf"},
    )
    assert no_csrf.status_code == 403

    no_idem = admin.post(path, {"version_id": version_id}, None)
    assert no_idem.status_code == 400
