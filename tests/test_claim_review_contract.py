"""#30 核验商品声明并审批指定刊登版本的接口契约测试（不需要 Docker）。

用内存替身替换会话、工作台、商品、SKU、图片与任务存储；#30 的审批存储、#29 的修订存储、
#28 的生成存储、#22 的核实存储与 #21 的检查点存储都使用模块自带的内存替身
（PostgreSQL 实现与之逐条对应，真实迁移未在本机执行）。全部候选与语义判断只来自内置
回放，不联网、不调用付费模型。

本文件同时钉住四条边界：

- **只有人工 admin 能置真** ``approved``：写端点要求 admin 会话、来源校验、CSRF 与幂等键；
  机器、模型与评分都不能替人批准；``approved_for_export`` 在本模块恒为假；
- **审批刊登稿不等于确认商品事实**：本模块对核实存储只有读权限，不新增任何
  ``confirmed`` 置真路径；
- **后端拒绝绕过阻断直接批准**：阻断项、必检失败、警告缺理由或上下文不是当前时，
  服务层零写入拒绝，评分不能放行必检失败；
- **批准绑定完整上下文**：事实修订、刊登修订、规则集、完整变体集合与确认售价集合任一
  变化后，旧批准被 ``REVIEW_CURRENT`` 阻断。
"""

from __future__ import annotations

import importlib.util
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import app.claim_review as claim_review
import app.listing_generation as listing_generation
import app.listing_revisions as listing_revisions
import app.main as main
from app import conflict_analysis
from test_image_contract import ALLOWED_ORIGIN, Admin
from test_listing_generation_contract import (  # 复用 #28 的夹具与人工确认路径
    COMPLETE_SAMPLE_ID,
    DEFAULT_SKUS,
    IMAGE_ID,
    LISTING_ID,
    OUTPUT_CONTRACT_VERSION,
    PRODUCT_ID,
    SCOPE_ID,
    TASK_ID,
    TEMPLATE_VERSION,
    FakeListingSource,
    FakeTasks,
    ListableProducts,
    _NO_RECORD,
    admin,  # noqa: F401  pytest 夹具
    fake_assets,  # noqa: F401  pytest 夹具
    fake_images,  # noqa: F401  pytest 夹具
    fake_products,  # noqa: F401  pytest 夹具
    fake_skus,  # noqa: F401  pytest 夹具
    generation_store,  # noqa: F401  pytest 夹具
    http_seed_confirmed,
    http_setup,
    private_root,  # noqa: F401  pytest 夹具
    ready,
    review_store,  # noqa: F401  pytest 夹具
    run_http_workflow,
    workflow_store,  # noqa: F401  pytest 夹具
)
from test_listing_revisions_contract import (  # 复用 #29 的播种路径
    make_draft,
    seed_revision,
    statements_of,
)

PRODUCTS_PATH = "/api/v1/products"
CLAIM_REVIEWS_PATH = PRODUCTS_PATH + "/{product_id}/claim-reviews"
DRAFTS_PATH = PRODUCTS_PATH + "/{product_id}/listing-generation/drafts"
REVISIONS_PATH = PRODUCTS_PATH + "/{product_id}/listing-revisions"
SESSIONS_PATH = PRODUCTS_PATH + "/{product_id}/evidence-review/sessions"
WORKFLOW_PATH = PRODUCTS_PATH + "/{product_id}/understanding-workflow"

WARNING_REASON = "该重量适用范围未知且未被文案采用，按企业规范记录理由后继续。"

FORBIDDEN_KEYS = (
    "password",
    "secret",
    "token",
    "cookie",
    "api_key",
    "access_key",
    "credential",
    "authorization",
    "raw_file",
    "file_bytes",
    "file_path",
    "disk_path",
    "storage_key",
)

# 本模块源码层面不得出现的写入口、外呼入口与历史改写入口。
FORBIDDEN_SOURCE_TOKENS = (
    "apply_decision",
    "write_variant_prices",
    "create_listing",
    "insert_observation",
    "ingest_observation",
    "record_call",
    "ReplayNodeRunner",
    "extractions",
    "open(",
    "write_text",
    "write_bytes",
    "Path(",
    "mkdir",
    "requests",
    "httpx",
    "urllib",
    "UPDATE claim_review_records",
    "DELETE FROM claim_review_records",
    "UPDATE listing_revision_versions",
    "DELETE FROM listing_revision_versions",
    "UPDATE listing_revision_events",
    "DELETE FROM listing_revision_events",
)


# --- 替身 ---------------------------------------------------------------


@dataclass
class PriceRecord:
    """#26/#27 的变体美元售价记录：金额与人工确认决定分列。"""

    sku_id: str
    price: str | None = None
    currency: str = "USD"
    confirmed_by: str | None = "admin"
    confirmed_at: datetime | None = field(
        default_factory=lambda: datetime(2027, 1, 1, tzinfo=timezone.utc)
    )
    confirmed_revision: int | None = 1
    revision: int = 1

    def to_payload(self) -> dict[str, Any]:
        return {"sku_id": self.sku_id, "price": self.price, "currency": self.currency}


class ReviewListingSource(FakeListingSource):
    """只读刊登来源，外加只读的变体售价读取；#30 不得创建或修改任何刊登或金额。"""

    def __init__(self, record: Any = _NO_RECORD) -> None:
        super().__init__(record)
        self.price_rows: list[PriceRecord] | None = None
        self.price_reads = 0

    def _sku_ids(self) -> list[str]:
        if self.variants is not None:
            return [str(item.get("sku_id") or "") for item in self.variants]
        return [str(item.get("sku_id") or "") for item in (self.record.variants or ())]

    def get_variant_prices(self, scope_id: str, listing_id: str) -> tuple[PriceRecord, ...]:
        self.price_reads += 1
        if self.price_rows is not None:
            return tuple(self.price_rows)
        return tuple(
            PriceRecord(sku_id, f"{38 + index}.00")
            for index, sku_id in enumerate(sorted(self._sku_ids()))
        )


@pytest.fixture()
def claim_store() -> Any:
    memory = claim_review.InMemoryClaimReviewStore()
    claim_review.bind_store(memory)
    try:
        yield memory
    finally:
        claim_review.bind_store(None)


@pytest.fixture()
def revision_store() -> Any:
    memory = listing_revisions.InMemoryRevisionStore()
    listing_revisions.bind_store(memory)
    try:
        yield memory
    finally:
        listing_revisions.bind_store(None)


@pytest.fixture()
def listing_source() -> Any:
    return ReviewListingSource()


@pytest.fixture()
def review_admin(
    admin: Admin,  # noqa: F811
    fake_products: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    workflow_store: Any,  # noqa: F811
    review_store: Any,  # noqa: F811
    generation_store: Any,  # noqa: F811
    revision_store: Any,  # noqa: F811
    claim_store: Any,  # noqa: F811
) -> Admin:
    source = ReviewListingSource()
    monkeypatch.setattr(main, "products", ListableProducts())
    monkeypatch.setattr(main, "tasks", FakeTasks())
    monkeypatch.setattr(listing_generation, "listings", source)
    monkeypatch.setattr(listing_revisions, "listings", source)
    monkeypatch.setattr(claim_review, "listings", source)
    return admin


# --- 直接调用 -----------------------------------------------------------


def prepare(
    revision_store: Any,
    generation_store: Any,
    review_store: Any,
    workflow_store: Any,
    listing_source: Any,
) -> dict[str, Any]:
    """确认事实 → 生成候选版本 → 建立第一版手稿；返回第一版修订。"""
    ready(review_store, workflow_store)
    draft = make_draft(generation_store, review_store, listing_source)
    return seed_revision(
        revision_store, generation_store, review_store, listing_source, draft
    )


def decide(
    claim_store: Any,
    revision_store: Any,
    review_store: Any,
    listing_source: Any,
    *,
    decision: str,
    key: str,
    expected_version: int,
    revision_version: int | None = None,
    reason: str | None = None,
    warning_reasons: dict[str, str] | None = None,
    score: int | None = None,
):
    return claim_review.record_decision(
        scope_id=SCOPE_ID,
        product_id=PRODUCT_ID,
        decision=decision,
        idempotency_key=key,
        actor="admin",
        expected_version=expected_version,
        revision_version=revision_version,
        reason=reason,
        warning_reasons=warning_reasons,
        score=score,
        store=claim_store,
        revision_store=revision_store,
        review_store=review_store,
        listing_source=listing_source,
    )


def read_state(
    claim_store: Any,
    revision_store: Any,
    review_store: Any,
    listing_source: Any,
    **extra: Any,
) -> dict[str, Any]:
    return claim_review.read_review_state(
        scope_id=SCOPE_ID,
        product_id=PRODUCT_ID,
        store=claim_store,
        revision_store=revision_store,
        review_store=review_store,
        listing_source=listing_source,
        **extra,
    )


def fact_id_of(review_store: Any, attribute: str, value: str) -> str:
    rows = [
        row
        for row in review_store.list_facts(SCOPE_ID, PRODUCT_ID)
        if str(row["attribute"]) == attribute and str(row["value"]) == value
    ]
    assert rows, f"未找到事实 {attribute}={value}"
    return str(rows[-1]["fact_id"])


def seed_raw_revision(
    revision_store: Any,
    review_store: Any,
    listing_source: Any,
    *,
    fields: list[dict[str, Any]],
    version: int,
    parent: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """直接向修订存储写入一版手稿。

    生成层与 #29 的编辑入口在**写入时**就拒绝越界文案，所以「完全防水」「整款 30 L」
    这类内容无法经业务入口产生。这里直接写存储，用来验证 #30 **不信任落库结论**：
    落库内容仍会在审批前被整束重跑并拒绝。
    """
    profile = review_store.get_profile(SCOPE_ID, PRODUCT_ID) or {}
    record = listing_source.find_listing_by_product(SCOPE_ID, PRODUCT_ID)
    snapshot = listing_revisions._listing_snapshot(listing_source, record, SCOPE_ID)
    row = listing_revisions._revision_row_payload(
        scope_id=SCOPE_ID,
        product_id=PRODUCT_ID,
        listing_id=LISTING_ID,
        version=version,
        parent=parent,
        source_kind=listing_revisions.SOURCE_MANUAL_EDIT,
        source_id="raw-seed",
        fact_revision=int(profile.get("revision") or 0),
        listing_revision=int(getattr(record, "revision", 0) or 0),
        input_version=None,
        fields=fields,
        field_sources={},
        changed_fields=[str(item["field"]) for item in fields],
        listing_snapshot=snapshot,
    )
    revision_store.commit({"revisions": [row]})
    stored = revision_store.find_revision(SCOPE_ID, row["revision_id"])
    assert stored is not None
    return stored


def statements_with(fields: list[dict[str, Any]], name: str, index: int, **changes: Any):
    """复制整束字段并改写指定字段的第 ``index`` 条句子。"""
    copied: list[dict[str, Any]] = []
    for block in fields:
        statements = [dict(item) for item in block.get("statements") or []]
        if block["field"] == name:
            statements[index] = {**statements[index], **changes}
        copied.append({"field": block["field"], "statements": statements})
    return copied


def keys_of(payload: Any) -> set[str]:
    found: set[str] = set()
    if isinstance(payload, dict):
        for key, value in payload.items():
            found.add(str(key).lower())
            found |= keys_of(value)
    elif isinstance(payload, list):
        for item in payload:
            found |= keys_of(item)
    return found


def findings_of(verification: dict[str, Any], classification: str) -> list[dict[str, Any]]:
    return [
        item
        for item in verification["findings"]
        if item["classification"] == classification
    ]


def warning_reasons_for(verification: dict[str, Any]) -> dict[str, str]:
    return {item["finding_id"]: WARNING_REASON for item in verification["warnings"]}


# --- 路由、迁移与行映射 -------------------------------------------------


def test_routes_are_registered() -> None:
    paths = main.app.openapi()["paths"]
    reviews = CLAIM_REVIEWS_PATH.format(product_id="{product_id}")
    assert reviews in paths
    assert "post" in paths[reviews]
    assert "get" in paths[reviews]


def test_migration_matches_module_schema() -> None:
    """迁移与模块按需补建语句必须覆盖同一组表，避免应用先建表后迁移漂移。"""
    path = (
        Path(__file__).resolve().parents[1]
        / "apps"
        / "api"
        / "migrations"
        / "versions"
        / "0026_claim_review.py"
    )
    spec = importlib.util.spec_from_file_location("m0026", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    name = "claim_review_records"
    assert any(
        f"CREATE TABLE IF NOT EXISTS {name}" in statement
        for statement in module.UPGRADE_STATEMENTS
    )
    assert any(
        f"CREATE TABLE IF NOT EXISTS {name}" in statement
        for statement in claim_review.SCHEMA_STATEMENTS
    )
    assert module.down_revision == "0025_listing_revisions"

    # 库层面钉住「只有 approve 决定能置真」，导出批准恒为假。
    for statements in (module.UPGRADE_STATEMENTS, claim_review.SCHEMA_STATEMENTS):
        joined = " ".join(statements)
        assert "CHECK ((decision = 'approve') = approved)" in joined
        assert "CHECK ((decision = 'approve') = listing_approved)" in joined
        assert "CHECK (approved_for_export = FALSE)" in joined


def test_module_has_no_duplicate_top_level_names() -> None:
    """#21 踩过的坑：同名函数互相覆盖，PostgreSQL 路径 TypeError 而测试全绿。"""
    source = Path(claim_review.__file__).read_text(encoding="utf-8")
    names = re.findall(r"^(?:def|class)\s+([A-Za-z_][A-Za-z0-9_]*)", source, re.MULTILINE)
    duplicates = sorted({name for name in names if names.count(name) > 1})
    assert duplicates == []


def test_postgres_row_mappers_match_the_select_columns() -> None:
    """PostgreSQL 路径本机跑不了：至少钉住行映射与 SELECT 列顺序一致。"""
    now = datetime.now(timezone.utc)
    assert len(claim_review._RECORD_COLUMNS.split(", ")) == 31

    record = claim_review._record_row(
        (
            "crv-1", "normal", "prd", "lst-1", "lrv-1", 2, "approve", True, True, False,
            "理由", "admin", "key-1", "fp-1", 7, 3, "claim-review-rules-v1", "rd-1",
            "vd-1", "pd-1", "cd-1", "xd-1", "[]", "[]", "{}", 0, 1, 2, 88, 100, now,
        )
    )
    assert record["revision_version"] == 2
    assert record["approved"] is True
    assert record["listing_approved"] is True
    assert record["approved_for_export"] is False
    assert record["fact_revision"] == 7
    assert record["listing_revision"] == 3
    assert record["checks"] == []
    assert record["findings"] == []
    assert record["warning_reasons"] == {}
    assert record["blocking_count"] == 0
    assert record["warning_count"] == 1
    assert record["advisory_count"] == 2
    assert record["score"] == 88
    assert record["submitted_score"] == 100
    assert record["created_at"] is not None


def test_source_never_writes_facts_listings_prices_or_updates_records() -> None:
    source = Path(claim_review.__file__).read_text(encoding="utf-8")
    for token in FORBIDDEN_SOURCE_TOKENS:
        assert token not in source, f"源码不得出现 {token}"

    # 核实存储只有读权限：不新增任何 confirmed 置真路径。
    review_calls = set(re.findall(r"evidence_review\.([A-Za-z_][A-Za-z0-9_]*)", source))
    assert review_calls <= {"_resolve_store", "ReviewStoreError"}

    # 售价模块只有读权限：不写任何金额。
    price_calls = set(re.findall(r"listing_prices\.([A-Za-z_][A-Za-z0-9_]*)", source))
    assert price_calls <= {
        "summarize",
        "classify_amount",
        "PRICE_CURRENCY",
        "PRICE_REQUIRED_RULE",
        "REASON_CURRENCY",
    }

    # 修订存储只有读权限：不写任何修订或事件。
    revision_calls = set(re.findall(r"listing_revisions\.([A-Za-z_][A-Za-z0-9_]*)", source))
    assert revision_calls <= {
        "_resolve_store",
        "_current_facts",
        "_verify",
        "_statements",
        "_revision_view",
        "_listing_snapshot",
        "FIELD_LABELS",
    }


def test_approved_is_only_ever_set_on_the_human_approve_path() -> None:
    """``approved`` 的唯一置真点是人工批准这一条路径；没有任何硬编码的真值。"""
    source = Path(claim_review.__file__).read_text(encoding="utf-8")
    assert source.count('"approved": name == DECISION_APPROVE') == 1
    assert source.count('"listing_approved": name == DECISION_APPROVE') == 1
    assert '"approved": True' not in source
    assert '"listing_approved": True' not in source
    assert '"approved_for_export": True' not in source
    assert "AUTO_APPROVE = False" in source
    assert "AUTO_CONFIRM = False" in source
    guarantees = claim_review._guarantees(True)
    assert guarantees["machine_may_approve"] is False
    assert guarantees["machine_may_confirm"] is False
    assert guarantees["auto_approve"] is False
    assert guarantees["approved_for_export"] is False


def test_rules_expose_source_and_version() -> None:
    state_rules = claim_review.rule_catalogue()
    by_name = {item["rule"]: item for item in state_rules}
    assert set(by_name) == {
        claim_review.RULE_FACT_SCOPE,
        claim_review.RULE_CLAIM_SUPPORT,
        claim_review.RULE_MEDIA_QUALITY,
        claim_review.RULE_PRICE_REQUIRED,
        claim_review.RULE_REVIEW_CURRENT,
        claim_review.RULE_COPY_STYLE,
    }
    assert by_name[claim_review.RULE_CLAIM_SUPPORT]["declared_level"] == "blocking"
    assert by_name[claim_review.RULE_FACT_SCOPE]["declared_level"] == "conditional_blocking"
    assert by_name[claim_review.RULE_MEDIA_QUALITY]["declared_level"] == "warning"
    assert by_name[claim_review.RULE_REVIEW_CURRENT]["declared_level"] == "blocking"
    assert by_name[claim_review.RULE_COPY_STYLE]["declared_level"] == "advisory"
    for item in state_rules:
        assert item["source"]
        assert item["version"]
        assert item["summary"]
    # 生成层与本模块对同一规则给同一版本标识。
    assert (
        by_name[claim_review.RULE_CLAIM_SUPPORT]["version"]
        == conflict_analysis.RULE_BY_NAME[conflict_analysis.RULE_CLAIM_SUPPORT]["version"]
    )


# --- 核验：程序核对与语义分类 -------------------------------------------


def test_verification_classifies_statements_and_keeps_fragments_fact_ids_and_reasons(
    claim_store: Any,
    revision_store: Any,
    generation_store: Any,
    review_store: Any,
    workflow_store: Any,
    listing_source: Any,
) -> None:
    prepare(revision_store, generation_store, review_store, workflow_store, listing_source)
    state = read_state(claim_store, revision_store, review_store, listing_source)
    verification = state["review"]
    assert verification is not None

    assert verification["classifications"] == [
        "SUPPORTED",
        "CONTRADICTED",
        "UNSUPPORTED",
        "SCOPE_ERROR",
        "NON_OBJECTIVE",
    ]
    supported = findings_of(verification, claim_review.CLASS_SUPPORTED)
    assert supported, "正常手稿的声明必须被归为有依据"
    for item in supported:
        assert item["text"]
        assert item["fact_ids"]
        assert item["reason"]
        assert item["classification_label"] == "有依据"

    # 每条句子都保留片段、事实 ID 与理由。
    statement_count = sum(
        len(block["statements"]) for block in verification["revision"]["fields"]
    )
    statement_findings = [
        item for item in verification["findings"] if item["field"] != "facts"
    ]
    assert len(statement_findings) == statement_count
    for item in statement_findings:
        assert item["finding_id"]
        assert item["text"]
        assert isinstance(item["fact_ids"], list)
        assert item["reason"]
        assert item["rule"]
        assert item["rule_source"]
        assert item["rule_version"]

    # 必检六项都在，且逐项带规则来源与版本。
    assert [item["check"] for item in verification["checks"]] == list(
        claim_review.REQUIRED_CHECKS
    )
    for check in verification["checks"]:
        assert check["required"] is True
        assert check["rule"]
        assert check["rule_source"]
        assert check["rule_version"]
    assert verification["required_checks_passed"] is True
    assert verification["blocking_count"] == 0


def test_programmatic_checks_cover_numbers_scope_variants_price_and_version(
    claim_store: Any,
    revision_store: Any,
    generation_store: Any,
    review_store: Any,
    workflow_store: Any,
    listing_source: Any,
) -> None:
    prepare(revision_store, generation_store, review_store, workflow_store, listing_source)
    verification = read_state(
        claim_store, revision_store, review_store, listing_source
    )["review"]
    checks = {item["check"]: item for item in verification["checks"]}
    assert set(checks) == {
        "numeric",
        "scope",
        "variants",
        "price",
        "version",
        "copy",
    }
    assert checks["numeric"]["passed"] is True
    assert checks["scope"]["passed"] is True
    assert checks["variants"]["passed"] is True
    assert checks["price"]["passed"] is True
    assert checks["version"]["passed"] is True
    assert checks["copy"]["passed"] is True

    # 版本核对钉住被审修订、当前版本、事实修订与刊登修订。
    context = verification["context"]
    assert context["fact_revision"] == verification["revision"]["fact_revision"]
    assert context["listing_revision"] == verification["revision"]["listing_revision"]
    assert verification["current_version"] == verification["revision"]["version"]
    assert context["variant_sku_ids"]
    assert verification["price_summary"]["price_complete"] is True

    # 完整变体：每个在册变体都被规格句子覆盖。
    assert verification["coverage"]["complete"] is True


def test_fully_waterproof_is_blocked_by_claim_support(
    claim_store: Any,
    revision_store: Any,
    generation_store: Any,
    review_store: Any,
    workflow_store: Any,
    listing_source: Any,
) -> None:
    """把防泼水改成完全防水：阻断，且批准被服务层拒绝。"""
    first = prepare(
        revision_store, generation_store, review_store, workflow_store, listing_source
    )
    claim_fact = fact_id_of(review_store, "water_resistance", "防泼水")
    fields = statements_with(
        first["fields"], "title", 0, text="Fully waterproof backpack"
    )
    seed_raw_revision(
        revision_store,
        review_store,
        listing_source,
        fields=fields,
        version=int(first["version"]) + 1,
        parent=first,
    )

    verification = read_state(
        claim_store, revision_store, review_store, listing_source
    )["review"]
    contradicted = findings_of(verification, claim_review.CLASS_CONTRADICTED)
    assert contradicted, verification["findings"]
    hit = contradicted[0]
    assert hit["rule"] == claim_review.RULE_CLAIM_SUPPORT
    assert hit["level"] == claim_review.LEVEL_BLOCKING
    assert hit["fact_ids"] == [claim_fact]
    assert "Fully waterproof" in hit["text"]
    assert hit["reason"]
    assert verification["blocking_count"] >= 1

    outcome = decide(
        claim_store,
        revision_store,
        review_store,
        listing_source,
        decision="approve",
        key="approve-waterproof",
        expected_version=int(first["version"]) + 1,
    )
    assert outcome.status_code == 409
    assert outcome.body["code"] == claim_review.BLOCKING_FINDINGS_OPEN_CODE
    assert claim_store.writes == []
    assert claim_store.records == {}


def test_capacity_of_one_variant_used_for_whole_product_is_blocked(
    claim_store: Any,
    revision_store: Any,
    generation_store: Any,
    review_store: Any,
    workflow_store: Any,
    listing_source: Any,
) -> None:
    """把 30 L 用于全款：范围错误，CLAIM_SUPPORT 阻断。"""
    first = prepare(
        revision_store, generation_store, review_store, workflow_store, listing_source
    )
    capacity_fact = fact_id_of(review_store, "capacity", "30")
    fields = statements_with(
        first["fields"],
        "body",
        0,
        text="Capacity: 30 L.",
        fact_ids=[capacity_fact],
        applies_to_kind="product",
        applies_to_sku_ids=[],
    )
    seed_raw_revision(
        revision_store,
        review_store,
        listing_source,
        fields=fields,
        version=int(first["version"]) + 1,
        parent=first,
    )

    verification = read_state(
        claim_store, revision_store, review_store, listing_source
    )["review"]
    scope_errors = findings_of(verification, claim_review.CLASS_SCOPE_ERROR)
    assert scope_errors, verification["findings"]
    hit = scope_errors[0]
    assert hit["rule"] == claim_review.RULE_CLAIM_SUPPORT
    assert hit["level"] == claim_review.LEVEL_BLOCKING
    assert "30 L" in hit["text"]
    assert hit["reason"]
    checks = {item["check"]: item for item in verification["checks"]}
    assert checks["scope"]["passed"] is False

    outcome = decide(
        claim_store,
        revision_store,
        review_store,
        listing_source,
        decision="approve",
        key="approve-capacity",
        expected_version=int(first["version"]) + 1,
    )
    assert outcome.status_code == 409
    assert outcome.body["code"] == claim_review.BLOCKING_FINDINGS_OPEN_CODE
    assert claim_store.writes == []


def test_unsupported_promises_are_blocked_and_reachable_through_the_editor(
    claim_store: Any,
    revision_store: Any,
    generation_store: Any,
    review_store: Any,
    workflow_store: Any,
    listing_source: Any,
) -> None:
    """防盗、销量、认证与终身保修承诺：生成层不拦，本模块按 CLAIM_SUPPORT 阻断。

    这条路径**可以**经 #29 的编辑入口产生：生成层的越界校验只覆盖已确认声明的强度
    阶梯，不覆盖这些没有任何事实可以支撑的承诺。
    """
    first = prepare(
        revision_store, generation_store, review_store, workflow_store, listing_source
    )
    promises = {
        "anti_theft": "Anti-theft lock keeps your gear safe.",
        "sales": "Best selling backpack of the season.",
        "certification": "ISO 9001 quality management.",
        "lifetime_warranty": "Lifetime replacement for every order.",
    }
    for index, (group, sentence) in enumerate(promises.items()):
        bullets = statements_of(first, "bullets")
        edited = [dict(item) for item in bullets]
        edited[0] = {**edited[0], "text": sentence}
        outcome = listing_revisions.apply_manual_edit(
            scope_id=SCOPE_ID,
            product_id=PRODUCT_ID,
            expected_version=int(first["version"]) + index,
            edits=[{"field": "bullets", "statements": edited}],
            edit_id=f"promise-{group}",
            store=revision_store,
            review_store=review_store,
            listing_source=listing_source,
        )
        assert outcome.status_code == 201, outcome.body

        verification = read_state(
            claim_store, revision_store, review_store, listing_source
        )["review"]
        unsupported = findings_of(verification, claim_review.CLASS_UNSUPPORTED)
        hits = [item for item in unsupported if item["kind"] == "claim"]
        assert hits, (group, verification["findings"])
        assert hits[0]["rule"] == claim_review.RULE_CLAIM_SUPPORT
        assert hits[0]["level"] == claim_review.LEVEL_BLOCKING
        assert hits[0]["text"] == sentence
        assert hits[0]["reason"]

        refused = decide(
            claim_store,
            revision_store,
            review_store,
            listing_source,
            decision="approve",
            key=f"approve-{group}",
            expected_version=int(first["version"]) + index + 1,
            warning_reasons=warning_reasons_for(verification),
        )
        assert refused.status_code == 409, (group, refused.body)
        assert refused.body["code"] == claim_review.BLOCKING_FINDINGS_OPEN_CODE
    assert claim_store.writes == []


def test_missing_confirmed_price_blocks_the_whole_product(
    claim_store: Any,
    revision_store: Any,
    generation_store: Any,
    review_store: Any,
    workflow_store: Any,
    listing_source: Any,
) -> None:
    """漏确认一个售价：整款阻断，列出受影响的 SKU。"""
    first = prepare(
        revision_store, generation_store, review_store, workflow_store, listing_source
    )
    rows = list(listing_source.get_variant_prices(SCOPE_ID, LISTING_ID))
    rows[0] = PriceRecord(rows[0].sku_id, rows[0].price, confirmed_by=None, confirmed_at=None)
    listing_source.price_rows = rows

    verification = read_state(
        claim_store, revision_store, review_store, listing_source
    )["review"]
    checks = {item["check"]: item for item in verification["checks"]}
    assert checks["price"]["passed"] is False
    assert checks["price"]["rule"] == claim_review.RULE_PRICE_REQUIRED
    reasons = {item["sku_id"]: item["reason"] for item in checks["price"]["items"]}
    assert reasons[rows[0].sku_id] == "PRICE_NOT_CONFIRMED"
    assert verification["required_checks_passed"] is False

    outcome = decide(
        claim_store,
        revision_store,
        review_store,
        listing_source,
        decision="approve",
        key="approve-missing-price",
        expected_version=int(first["version"]),
        warning_reasons=warning_reasons_for(verification),
    )
    assert outcome.status_code == 409
    assert outcome.body["code"] == claim_review.REQUIRED_CHECK_FAILED_CODE
    assert outcome.body["failed_checks"] == ["price"]
    assert claim_store.writes == []


def test_copy_style_is_advisory_only_and_never_blocks(
    claim_store: Any,
    revision_store: Any,
    generation_store: Any,
    review_store: Any,
    workflow_store: Any,
    listing_source: Any,
) -> None:
    first = prepare(
        revision_store, generation_store, review_store, workflow_store, listing_source
    )
    bullets = statements_of(first, "bullets")
    edited = [dict(item) for item in bullets]
    edited[0] = {**edited[0], "text": f"{edited[0]['text']} The perfect everyday choice."}
    outcome = listing_revisions.apply_manual_edit(
        scope_id=SCOPE_ID,
        product_id=PRODUCT_ID,
        expected_version=int(first["version"]),
        edits=[{"field": "bullets", "statements": edited}],
        edit_id="style-1",
        store=revision_store,
        review_store=review_store,
        listing_source=listing_source,
    )
    assert outcome.status_code == 201, outcome.body

    verification = read_state(
        claim_store, revision_store, review_store, listing_source
    )["review"]
    subjective = findings_of(verification, claim_review.CLASS_NON_OBJECTIVE)
    assert subjective, verification["findings"]
    assert subjective[0]["rule"] == claim_review.RULE_COPY_STYLE
    assert subjective[0]["level"] == claim_review.LEVEL_ADVISORY
    assert verification["blocking_count"] == 0
    assert verification["advisory_count"] >= 1
    assert verification["required_checks_passed"] is True

    approved = decide(
        claim_store,
        revision_store,
        review_store,
        listing_source,
        decision="approve",
        key="approve-style",
        expected_version=int(first["version"]) + 1,
        warning_reasons=warning_reasons_for(verification),
    )
    assert approved.status_code == 201, approved.body
    assert approved.body["record"]["approved"] is True


def test_warnings_require_a_recorded_reason(
    claim_store: Any,
    revision_store: Any,
    generation_store: Any,
    review_store: Any,
    workflow_store: Any,
    listing_source: Any,
) -> None:
    first = prepare(
        revision_store, generation_store, review_store, workflow_store, listing_source
    )
    verification = read_state(
        claim_store, revision_store, review_store, listing_source
    )["review"]
    assert verification["warning_count"] >= 1
    warning = verification["warnings"][0]
    assert warning["level"] == claim_review.LEVEL_WARNING
    assert warning["reason"]

    refused = decide(
        claim_store,
        revision_store,
        review_store,
        listing_source,
        decision="approve",
        key="approve-no-reason",
        expected_version=int(first["version"]),
    )
    assert refused.status_code == 422
    assert refused.body["code"] == claim_review.WARNING_REASON_REQUIRED_CODE
    assert refused.body["missing_warning_reasons"] == [warning["finding_id"]]
    assert claim_store.writes == []

    approved = decide(
        claim_store,
        revision_store,
        review_store,
        listing_source,
        decision="approve",
        key="approve-with-reason",
        expected_version=int(first["version"]),
        warning_reasons={warning["finding_id"]: WARNING_REASON},
    )
    assert approved.status_code == 201, approved.body
    assert approved.body["record"]["warning_reasons"] == {
        warning["finding_id"]: WARNING_REASON
    }


def test_score_cannot_clear_a_failed_required_check(
    claim_store: Any,
    revision_store: Any,
    generation_store: Any,
    review_store: Any,
    workflow_store: Any,
    listing_source: Any,
) -> None:
    """满分也放行不了必检失败：评分只影响建议。"""
    first = prepare(
        revision_store, generation_store, review_store, workflow_store, listing_source
    )
    rows = list(listing_source.get_variant_prices(SCOPE_ID, LISTING_ID))
    rows[0] = PriceRecord(rows[0].sku_id, None)
    listing_source.price_rows = rows

    verification = read_state(
        claim_store, revision_store, review_store, listing_source
    )["review"]
    assert verification["required_checks_passed"] is False
    assert verification["score_cannot_clear_blocking"] is True
    assert verification["score_effect"] == "advisory_only"

    outcome = decide(
        claim_store,
        revision_store,
        review_store,
        listing_source,
        decision="approve",
        key="approve-perfect-score",
        expected_version=int(first["version"]),
        warning_reasons=warning_reasons_for(verification),
        score=100,
    )
    assert outcome.status_code == 409
    assert outcome.body["code"] == claim_review.REQUIRED_CHECK_FAILED_CODE
    assert outcome.body["score_ignored"] is True
    assert claim_store.writes == []


# --- 批准、退回与重放 ---------------------------------------------------


def test_return_records_reason_and_old_reviews_are_kept(
    claim_store: Any,
    revision_store: Any,
    generation_store: Any,
    review_store: Any,
    workflow_store: Any,
    listing_source: Any,
) -> None:
    first = prepare(
        revision_store, generation_store, review_store, workflow_store, listing_source
    )
    without_reason = decide(
        claim_store,
        revision_store,
        review_store,
        listing_source,
        decision="return",
        key="return-no-reason",
        expected_version=int(first["version"]),
    )
    assert without_reason.status_code == 422
    assert without_reason.body["code"] == claim_review.REASON_REQUIRED_CODE
    assert claim_store.writes == []

    returned = decide(
        claim_store,
        revision_store,
        review_store,
        listing_source,
        decision="return",
        key="return-1",
        expected_version=int(first["version"]),
        reason="标题缺少容量说明，请补充后重新提审。",
    )
    assert returned.status_code == 201, returned.body
    assert returned.body["record"]["decision"] == "return"
    assert returned.body["record"]["approved"] is False
    assert returned.body["record"]["reason"]

    # 修正后重新核验：产生新修订，旧审记录原样保留。
    bullets = statements_of(first, "bullets")
    edited = [dict(item) for item in bullets]
    edited[0] = {**edited[0], "text": f"{edited[0]['text']} Light and compact."}
    revision = listing_revisions.apply_manual_edit(
        scope_id=SCOPE_ID,
        product_id=PRODUCT_ID,
        expected_version=int(first["version"]),
        edits=[{"field": "bullets", "statements": edited}],
        edit_id="fix-1",
        store=revision_store,
        review_store=review_store,
        listing_source=listing_source,
    )
    assert revision.status_code == 201, revision.body
    verification = read_state(
        claim_store, revision_store, review_store, listing_source
    )["review"]
    approved = decide(
        claim_store,
        revision_store,
        review_store,
        listing_source,
        decision="approve",
        key="approve-after-fix",
        expected_version=int(first["version"]) + 1,
        warning_reasons=warning_reasons_for(verification),
    )
    assert approved.status_code == 201, approved.body

    state = read_state(claim_store, revision_store, review_store, listing_source)
    decisions = [item["decision"] for item in state["records"]]
    assert decisions == ["return", "approve"]
    assert state["records"][0]["reason"]
    assert state["records"][0]["approved"] is False
    assert state["records"][1]["approved"] is True
    assert state["records_append_only"] is True


def test_same_approval_replayed_takes_effect_only_once(
    claim_store: Any,
    revision_store: Any,
    generation_store: Any,
    review_store: Any,
    workflow_store: Any,
    listing_source: Any,
) -> None:
    first = prepare(
        revision_store, generation_store, review_store, workflow_store, listing_source
    )
    verification = read_state(
        claim_store, revision_store, review_store, listing_source
    )["review"]
    reasons = warning_reasons_for(verification)

    first_call = decide(
        claim_store,
        revision_store,
        review_store,
        listing_source,
        decision="approve",
        key="approve-once",
        expected_version=int(first["version"]),
        warning_reasons=reasons,
    )
    assert first_call.status_code == 201, first_call.body
    assert first_call.body["replayed"] is False
    review_id = first_call.body["record"]["review_id"]

    # 同键同体重放：返回原记录，不再写第二行。
    replayed = decide(
        claim_store,
        revision_store,
        review_store,
        listing_source,
        decision="approve",
        key="approve-once",
        expected_version=int(first["version"]),
        warning_reasons=reasons,
    )
    assert replayed.status_code == 200
    assert replayed.body["replayed"] is True
    assert replayed.body["writes"] == 0
    assert replayed.body["record"]["review_id"] == review_id

    # 换键但绑定同一上下文：仍是同一次批准，不产生第二条记录。
    other_key = decide(
        claim_store,
        revision_store,
        review_store,
        listing_source,
        decision="approve",
        key="approve-once-again",
        expected_version=int(first["version"]),
        warning_reasons=reasons,
    )
    assert other_key.status_code == 200
    assert other_key.body["replayed"] is True
    assert other_key.body["record"]["review_id"] == review_id

    # 同键异体：冲突，不写任何记录。
    conflict = decide(
        claim_store,
        revision_store,
        review_store,
        listing_source,
        decision="return",
        key="approve-once",
        expected_version=int(first["version"]),
        reason="改主意了。",
    )
    assert conflict.status_code == 409
    assert conflict.body["code"] == claim_review.REVIEW_KEY_REUSED_CODE

    assert len(claim_store.records) == 1
    assert len(claim_store.writes) == 1


def test_stale_page_submission_writes_nothing(
    claim_store: Any,
    revision_store: Any,
    generation_store: Any,
    review_store: Any,
    workflow_store: Any,
    listing_source: Any,
) -> None:
    first = prepare(
        revision_store, generation_store, review_store, workflow_store, listing_source
    )
    bullets = statements_of(first, "bullets")
    edited = [dict(item) for item in bullets]
    edited[0] = {**edited[0], "text": f"{edited[0]['text']} Light and compact."}
    revision = listing_revisions.apply_manual_edit(
        scope_id=SCOPE_ID,
        product_id=PRODUCT_ID,
        expected_version=int(first["version"]),
        edits=[{"field": "bullets", "statements": edited}],
        edit_id="stale-1",
        store=revision_store,
        review_store=review_store,
        listing_source=listing_source,
    )
    assert revision.status_code == 201, revision.body

    stale = decide(
        claim_store,
        revision_store,
        review_store,
        listing_source,
        decision="approve",
        key="approve-stale",
        expected_version=int(first["version"]),
    )
    assert stale.status_code == 409
    assert stale.body["code"] == claim_review.REVISION_VERSION_CONFLICT_CODE
    assert stale.body["writes"] == 0
    assert claim_store.writes == []

    missing = decide(
        claim_store,
        revision_store,
        review_store,
        listing_source,
        decision="approve",
        key="approve-no-version",
        expected_version=None,
    )
    assert missing.status_code == 422
    assert missing.body["code"] == claim_review.EXPECTED_VERSION_REQUIRED_CODE


def test_review_targets_the_specified_revision_not_the_latest(
    claim_store: Any,
    revision_store: Any,
    generation_store: Any,
    review_store: Any,
    workflow_store: Any,
    listing_source: Any,
) -> None:
    first = prepare(
        revision_store, generation_store, review_store, workflow_store, listing_source
    )
    bullets = statements_of(first, "bullets")
    edited = [dict(item) for item in bullets]
    edited[0] = {**edited[0], "text": f"{edited[0]['text']} Light and compact."}
    revision = listing_revisions.apply_manual_edit(
        scope_id=SCOPE_ID,
        product_id=PRODUCT_ID,
        expected_version=int(first["version"]),
        edits=[{"field": "bullets", "statements": edited}],
        edit_id="second-1",
        store=revision_store,
        review_store=review_store,
        listing_source=listing_source,
    )
    assert revision.status_code == 201, revision.body

    older = read_state(
        claim_store, revision_store, review_store, listing_source, revision_version=1
    )["review"]
    assert older["revision"]["version"] == 1
    assert older["current_version"] == 2
    checks = {item["check"]: item for item in older["checks"]}
    assert checks["version"]["passed"] is False
    assert any(
        item["kind"] == "REVISION_NOT_CURRENT" for item in checks["version"]["items"]
    )

    # 批准旧版本：必检失败，拒绝。
    refused = decide(
        claim_store,
        revision_store,
        review_store,
        listing_source,
        decision="approve",
        key="approve-old",
        expected_version=2,
        revision_version=1,
        warning_reasons=warning_reasons_for(older),
    )
    assert refused.status_code == 409
    assert refused.body["code"] == claim_review.REQUIRED_CHECK_FAILED_CODE
    assert "version" in refused.body["failed_checks"]
    assert claim_store.writes == []


def test_approval_binds_context_and_review_current_blocks_it_after_change(
    claim_store: Any,
    revision_store: Any,
    generation_store: Any,
    review_store: Any,
    workflow_store: Any,
    listing_source: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """修正通过后改变规则、事实或价格：旧批准被 REVIEW_CURRENT 阻断，必须复审。"""
    first = prepare(
        revision_store, generation_store, review_store, workflow_store, listing_source
    )
    verification = read_state(
        claim_store, revision_store, review_store, listing_source
    )["review"]
    approved = decide(
        claim_store,
        revision_store,
        review_store,
        listing_source,
        decision="approve",
        key="approve-bind",
        expected_version=int(first["version"]),
        warning_reasons=warning_reasons_for(verification),
    )
    assert approved.status_code == 201, approved.body
    record = approved.body["record"]
    assert record["approved"] is True
    assert record["listing_approved"] is True
    assert record["approved_for_export"] is False
    assert record["fact_revision"] == verification["context"]["fact_revision"]
    assert record["listing_revision"] == verification["context"]["listing_revision"]
    assert record["rule_set_version"] == claim_review.RULE_SET_VERSION
    assert record["rule_set_digest"] == verification["context"]["rule_set_digest"]
    assert record["variant_set_digest"] == verification["context"]["variant_set_digest"]
    assert record["price_digest"] == verification["context"]["price_digest"]
    assert record["content_digest"] == verification["revision"]["content_digest"]

    eligible = read_state(claim_store, revision_store, review_store, listing_source)
    assert [item["version"] for item in eligible["queue"]["eligible"]] == [1]
    assert eligible["queue"]["needs_update"] == []

    # 1) 改变规则：规则集版本变化，旧批准失效。
    monkeypatch.setattr(claim_review, "RULE_SET_VERSION", "claim-review-rules-v2")
    after_rules = read_state(claim_store, revision_store, review_store, listing_source)
    assert [item["version"] for item in after_rules["queue"]["needs_update"]] == [1]
    currency = after_rules["queue"]["needs_update"][0]["approval_currency"]
    assert currency["rule"] == claim_review.RULE_REVIEW_CURRENT
    assert currency["current"] is False
    assert "rules" in currency["drift_dimensions"]
    monkeypatch.undo()

    # 2) 改变价格：确认售价集合变化，旧批准失效。
    rows = list(listing_source.get_variant_prices(SCOPE_ID, LISTING_ID))
    rows[0] = PriceRecord(rows[0].sku_id, "99.00")
    listing_source.price_rows = rows
    after_price = read_state(claim_store, revision_store, review_store, listing_source)
    assert [item["version"] for item in after_price["queue"]["needs_update"]] == [1]
    assert "prices" in after_price["queue"]["needs_update"][0]["approval_currency"][
        "drift_dimensions"
    ]
    listing_source.price_rows = None

    # 3) 改变事实：事实修订变化，旧批准失效。
    original_revision = int(
        (review_store.get_profile(SCOPE_ID, PRODUCT_ID) or {}).get("revision") or 0
    )
    review_store.commit(
        {
            "profile": {
                "scope_id": SCOPE_ID,
                "product_id": PRODUCT_ID,
                "expected_revision": original_revision,
                "profile_status": "READY",
            }
        }
    )
    after_facts = read_state(claim_store, revision_store, review_store, listing_source)
    assert [item["version"] for item in after_facts["queue"]["needs_update"]] == [1]
    assert "facts" in after_facts["queue"]["needs_update"][0]["approval_currency"][
        "drift_dimensions"
    ]


def test_queue_distinguishes_needs_update_pending_review_and_eligible(
    claim_store: Any,
    revision_store: Any,
    generation_store: Any,
    review_store: Any,
    workflow_store: Any,
    listing_source: Any,
) -> None:
    first = prepare(
        revision_store, generation_store, review_store, workflow_store, listing_source
    )
    pending = read_state(claim_store, revision_store, review_store, listing_source)
    assert [item["version"] for item in pending["queue"]["pending_review"]] == [1]
    assert pending["queue"]["eligible"] == []
    assert pending["queue"]["needs_update"] == []
    assert pending["queue"]["state_labels"][claim_review.STATE_ELIGIBLE]

    verification = pending["review"]
    approved = decide(
        claim_store,
        revision_store,
        review_store,
        listing_source,
        decision="approve",
        key="approve-queue",
        expected_version=int(first["version"]),
        warning_reasons=warning_reasons_for(verification),
    )
    assert approved.status_code == 201, approved.body

    # 新修订出现后：旧版本待更新，新版本待审。
    bullets = statements_of(first, "bullets")
    edited = [dict(item) for item in bullets]
    edited[0] = {**edited[0], "text": f"{edited[0]['text']} Light and compact."}
    revision = listing_revisions.apply_manual_edit(
        scope_id=SCOPE_ID,
        product_id=PRODUCT_ID,
        expected_version=int(first["version"]),
        edits=[{"field": "bullets", "statements": edited}],
        edit_id="queue-1",
        store=revision_store,
        review_store=review_store,
        listing_source=listing_source,
    )
    assert revision.status_code == 201, revision.body

    state = read_state(claim_store, revision_store, review_store, listing_source)
    assert [item["version"] for item in state["queue"]["needs_update"]] == [1]
    assert [item["version"] for item in state["queue"]["pending_review"]] == [2]
    assert state["queue"]["eligible"] == []
    assert state["rules"]
    assert state["rule_set_version"] == claim_review.RULE_SET_VERSION


def test_store_error_becomes_503(
    claim_store: Any,
    revision_store: Any,
    generation_store: Any,
    review_store: Any,
    workflow_store: Any,
    listing_source: Any,
) -> None:
    class BrokenStore:
        def find_by_key(self, *args: Any, **kwargs: Any) -> Any:
            raise claim_review.ClaimReviewStoreError("boom")

        def find_record(self, *args: Any, **kwargs: Any) -> Any:
            raise claim_review.ClaimReviewStoreError("boom")

        def list_records(self, *args: Any, **kwargs: Any) -> Any:
            raise claim_review.ClaimReviewStoreError("boom")

        def commit(self, *args: Any, **kwargs: Any) -> Any:
            raise claim_review.ClaimReviewStoreError("boom")

    first = prepare(
        revision_store, generation_store, review_store, workflow_store, listing_source
    )
    with pytest.raises(claim_review.ClaimReviewStoreError):
        decide(
            BrokenStore(),
            revision_store,
            review_store,
            listing_source,
            decision="submit",
            key="broken",
            expected_version=int(first["version"]),
        )


# --- HTTP ---------------------------------------------------------------


def _http_prepare(admin: Admin, key: str) -> tuple[str, dict[str, Any]]:
    product_id, image_id, asset_ids, _variants = http_setup(admin, key)
    snapshot = run_http_workflow(admin, product_id, image_id, asset_ids, f"{key}-run")
    opened = admin.post(
        SESSIONS_PATH.format(product_id=product_id),
        {"thread_id": snapshot["thread_id"]},
        f"{key}-session",
    )
    assert opened.status_code == 200, opened.text
    http_seed_confirmed(admin, product_id, snapshot)

    generated = admin.post(DRAFTS_PATH.format(product_id=product_id), {}, f"{key}-draft")
    assert generated.status_code == 200, generated.text
    draft = generated.json()["draft"]

    seeded = admin.post(
        REVISIONS_PATH.format(product_id=product_id),
        {"draft_id": draft["draft_id"]},
        f"{key}-seed",
    )
    assert seeded.status_code == 201, seeded.text
    return product_id, seeded.json()["revision"]


def test_http_submit_return_approve_and_read(review_admin: Admin) -> None:
    product_id, first = _http_prepare(review_admin, "http-c")
    path = CLAIM_REVIEWS_PATH.format(product_id=product_id)

    listed = review_admin.get(path)
    assert listed.status_code == 200, listed.text
    state = listed.json()
    assert state["review"]["revision"]["version"] == 1
    assert state["review"]["blocking_count"] == 0
    assert state["rules"]
    assert not (keys_of(state) & set(FORBIDDEN_KEYS))

    submitted = review_admin.post(
        path, {"decision": "submit", "expected_version": 1}, "http-c-submit"
    )
    assert submitted.status_code == 201, submitted.text
    assert submitted.json()["record"]["approved"] is False

    returned = review_admin.post(
        path,
        {
            "decision": "return",
            "expected_version": 1,
            "reason": "请补充容量说明后重新提审。",
        },
        "http-c-return",
    )
    assert returned.status_code == 201, returned.text
    assert returned.json()["record"]["reason"]

    # 缺警告理由：422，零写入。
    no_reason = review_admin.post(
        path, {"decision": "approve", "expected_version": 1}, "http-c-approve-bare"
    )
    assert no_reason.status_code == 422
    assert no_reason.json()["code"] == claim_review.WARNING_REASON_REQUIRED_CODE

    reasons = {
        item["finding_id"]: WARNING_REASON for item in state["review"]["warnings"]
    }
    approved = review_admin.post(
        path,
        {"decision": "approve", "expected_version": 1, "warning_reasons": reasons},
        "http-c-approve",
    )
    assert approved.status_code == 201, approved.text
    record = approved.json()["record"]
    assert record["approved"] is True
    assert record["listing_approved"] is True
    assert record["approved_for_export"] is False

    # 同一批准重放：HTTP 幂等记录直接返回原结果。
    replayed = review_admin.post(
        path,
        {"decision": "approve", "expected_version": 1, "warning_reasons": reasons},
        "http-c-approve",
    )
    assert replayed.status_code == 201
    assert replayed.json()["record"]["review_id"] == record["review_id"]

    final = review_admin.get(path)
    assert final.status_code == 200
    body = final.json()
    assert [item["decision"] for item in body["records"]] == ["submit", "return", "approve"]
    assert body["records"][0]["approved"] is False
    assert body["records"][-1]["approved"] is True
    assert [item["version"] for item in body["queue"]["eligible"]] == [1]


def test_http_auth_csrf_and_validation(review_admin: Admin) -> None:
    product_id, _first = _http_prepare(review_admin, "http-v")
    path = CLAIM_REVIEWS_PATH.format(product_id=product_id)
    body: dict[str, Any] = {"decision": "approve", "expected_version": 1}

    anonymous = TestClient(main.app)
    unauthenticated = anonymous.post(path, json=body, headers={"Origin": ALLOWED_ORIGIN})
    assert unauthenticated.status_code == 401

    missing_key = review_admin.post(path, body, None)
    assert missing_key.status_code == 400

    no_csrf = review_admin.client.post(
        path,
        json=body,
        headers={
            "Origin": ALLOWED_ORIGIN,
            main.IDEMPOTENCY_HEADER_NAME: "http-v-nocsrf",
        },
    )
    assert no_csrf.status_code == 403

    bad_origin = review_admin.client.post(
        path,
        json=body,
        headers={
            "Origin": "http://evil.example",
            main.CSRF_HEADER_NAME: review_admin.csrf,
            main.IDEMPOTENCY_HEADER_NAME: "http-v-origin",
        },
    )
    assert bad_origin.status_code == 403

    invalid = review_admin.post(
        path, {"decision": "publish", "expected_version": 1}, "http-v-invalid"
    )
    assert invalid.status_code == 422
    assert invalid.json()["code"] == claim_review.DECISION_INVALID_CODE

    no_version = review_admin.post(
        path, {"decision": "approve"}, "http-v-noversion"
    )
    assert no_version.status_code == 422
    assert no_version.json()["code"] == claim_review.EXPECTED_VERSION_REQUIRED_CODE

    unknown = review_admin.post(
        path,
        {"decision": "submit", "expected_version": 1, "revision_version": 99},
        "http-v-unknown",
    )
    assert unknown.status_code == 404
    assert unknown.json()["code"] == claim_review.REVISION_NOT_FOUND_CODE
