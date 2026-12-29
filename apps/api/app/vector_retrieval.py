# -*- coding: utf-8 -*-
"""双语向量检索与 RRF 融合（任务 36）。

- 向量按 Doubao-Embedding-Vision 角色适配 1024 维 pgvector 精确检索：不做近似索引，
  按精确距离排序；写入与读取都验证维度、有限值与距离范围；
- 内容、模型或预处理任一变化都必须先重建索引并验证通过，再切换为可用索引；
- 关键词与向量两路都先过滤范围与版本，各取至多十条；按片段身份去重，
  RRF 从排名 1 起累加各路倒数贡献，平滑参数与并列顺序一并记录；
- 保留融合前八条，最终选三至五条；可用证据不足三条时全部保留；按需补父章节；
  重排默认关闭；
- 离线只使用内置预置匹配向量，不调用任何模型、不联网；没有查询向量时明确退化为
  关键词，不标作混合成功；真实向量请求必须逐任务授权，本模块不提供任何外部连接入口。
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any, Iterable, Sequence

from .retrieval import NOTICE_REVIEW_EXECUTION_RULES, REVIEW_NOTICE_MESSAGE

# --- 角色与维度 -------------------------------------------------------

EMBEDDING_ROLE = "Doubao-Embedding-Vision"
EMBEDDING_MODEL_ID = "doubao-embedding-vision"
EMBEDDING_DIMENSION = 1024
DISTANCE_METRIC = "cosine"
MIN_DISTANCE = 0.0
MAX_DISTANCE = 2.0
DEFAULT_PREPROCESSING_VERSION = "preset-v1"

# --- 取值与上限 -------------------------------------------------------

MAX_PATH_CANDIDATES = 10
FUSED_LIMIT = 8
FINAL_MIN_EVIDENCE = 3
FINAL_MAX_EVIDENCE = 5
RRF_SMOOTHING_K = 60
RERANK_ENABLED = False
RERANK_REASON = "默认关闭重排；融合顺序即最终顺序"

MODE_HYBRID = "hybrid"
MODE_KEYWORD_ONLY = "keyword_only"

PATH_KEYWORD = "keyword"
PATH_VECTOR = "vector"

SOURCE_PRESET = "preset"
SOURCE_STORED = "stored"
SOURCE_LIVE = "live"
VALID_VECTOR_SOURCES: tuple[str, ...] = (SOURCE_PRESET, SOURCE_STORED, SOURCE_LIVE)

# 融合并列顺序：先比融合得分，再比最好名次、关键词名次、向量名次，
# 最后按文档、版本、片段序号与片段身份排序，保证重启后顺序稳定。
TIE_BREAK_ORDER: tuple[str, ...] = (
    "fused_score_desc",
    "best_rank_asc",
    "keyword_rank_asc",
    "vector_rank_asc",
    "document_id_asc",
    "version_id_asc",
    "chunk_index_asc",
    "chunk_id_asc",
)

IDENTITY_KEY = "chunk_id"
IDENTITY_FALLBACK = "document_id+version_id+chunk_index"

# --- 校验与降级代码 ---------------------------------------------------

VALIDATION_DIMENSION_MISMATCH = "EMBEDDING_DIMENSION_MISMATCH"
VALIDATION_NON_FINITE = "EMBEDDING_NON_FINITE_VALUE"
VALIDATION_ZERO_VECTOR = "EMBEDDING_ZERO_VECTOR"
VALIDATION_NOT_NUMERIC = "EMBEDDING_NOT_NUMERIC"
VALIDATION_DISTANCE_INVALID = "EMBEDDING_DISTANCE_INVALID"

DEGRADE_NO_QUERY_VECTOR = "NO_QUERY_VECTOR"
DEGRADE_NO_CHUNK_VECTORS = "NO_CHUNK_VECTORS"
DEGRADE_NO_ACTIVE_INDEX = "NO_ACTIVE_EMBEDDING_INDEX"
DEGRADE_INDEX_STALE = "EMBEDDING_INDEX_STALE"
DEGRADE_QUERY_VECTOR_INVALID = "QUERY_VECTOR_INVALID"
DEGRADE_VECTOR_UNAVAILABLE = "VECTOR_SOURCE_UNAVAILABLE"
DEGRADE_LIVE_NOT_AUTHORIZED = "VECTOR_LIVE_NOT_AUTHORIZED"

DEGRADE_MESSAGES: dict[str, str] = {
    DEGRADE_NO_QUERY_VECTOR: "没有可用的查询向量，本次明确退化为关键词检索，不标作混合成功。",
    DEGRADE_NO_CHUNK_VECTORS: "过滤后的片段没有可用向量，本次明确退化为关键词检索，不标作混合成功。",
    DEGRADE_NO_ACTIVE_INDEX: "没有已验证并切换的向量索引，本次明确退化为关键词检索，不标作混合成功。",
    DEGRADE_INDEX_STALE: "向量索引与当前内容、模型或预处理不一致，需重建并验证后再切换；本次退化为关键词检索。",
    DEGRADE_QUERY_VECTOR_INVALID: "查询向量未通过维度、有限值或距离校验，本次退化为关键词检索。",
    DEGRADE_VECTOR_UNAVAILABLE: "向量来源不可用，本次退化为关键词检索，不标作混合成功。",
    DEGRADE_LIVE_NOT_AUTHORIZED: "真实向量请求需要逐任务授权，未获授权时不发起任何调用。",
}

LIVE_NOT_AUTHORIZED_CODE = "VECTOR_LIVE_NOT_AUTHORIZED"
LIVE_UNAVAILABLE_CODE = "VECTOR_LIVE_UNAVAILABLE"
EMBEDDING_VECTOR_INVALID_CODE = "EMBEDDING_VECTOR_INVALID"
EMBEDDING_INDEX_NOT_VERIFIED_CODE = "EMBEDDING_INDEX_NOT_VERIFIED"
EMBEDDING_REVISION_CONFLICT_CODE = "REVISION_CONFLICT"

# 预置概念词表：离线预置匹配向量由概念分量展开为 1024 维，不调用任何模型。
PRESET_CONCEPTS: tuple[tuple[str, tuple[str, ...], tuple[tuple[int, float], ...]], ...] = (
    (
        "visibility",
        ("在线商店可见性", "可见性", "published on online store", "visibility"),
        ((0, 1.0), (1, 0.5)),
    ),
    ("online_store", ("在线商店", "online store"), ((2, 1.0),)),
    ("price", ("价格", "售价", "price"), ((3, 1.0),)),
    ("compare_price", ("比较价格", "划线价", "compare at price"), ((4, 1.0),)),
    ("quantity", ("库存", "数量", "quantity", "inventory"), ((5, 1.0),)),
    ("weight", ("重量", "克重", "weight"), ((6, 1.0),)),
    ("net_weight", ("净重", "net weight"), ((6, 0.5), (7, 1.0))),
    ("gross_weight", ("毛重", "gross weight"), ((6, 0.5), (8, 1.0))),
    ("status", ("状态", "status"), ((9, 1.0),)),
    ("published", ("发布", "已发布", "published"), ((10, 1.0),)),
    ("variant", ("变体", "规格", "variant"), ((11, 1.0),)),
    ("title", ("标题", "title"), ((12, 1.0),)),
    ("description", ("描述", "正文", "body", "description"), ((13, 1.0),)),
    ("vendor", ("供应商", "厂商", "vendor"), ((14, 1.0),)),
    ("tags", ("标签", "tags"), ((15, 1.0),)),
    ("image", ("图片", "图像", "image"), ((16, 1.0),)),
    ("default_value", ("默认值", "default"), ((17, 1.0),)),
    ("condition", ("适用条件", "条件", "condition"), ((18, 1.0),)),
    ("rule_number", ("规则编号", "rule number"), ((19, 1.0),)),
)

_ASCII_TERM_CACHE: dict[str, re.Pattern[str]] = {}


class VectorValidationError(ValueError):
    """向量或距离未通过校验；code 指出具体原因。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def validate_vector(values: Any) -> tuple[float, ...]:
    """校验向量：必须是 1024 维、全部为有限数值，且不是零向量。"""
    if values is None:
        raise VectorValidationError(VALIDATION_NOT_NUMERIC, "向量缺失")
    try:
        items = list(values)
    except TypeError as exc:  # noqa: BLE001 - 统一转换为校验错误
        raise VectorValidationError(VALIDATION_NOT_NUMERIC, "向量不是数值序列") from exc

    if len(items) != EMBEDDING_DIMENSION:
        raise VectorValidationError(
            VALIDATION_DIMENSION_MISMATCH,
            f"向量维度为 {len(items)}，要求 {EMBEDDING_DIMENSION} 维",
        )
    normalized: list[float] = []
    for item in items:
        if not _is_number(item):
            raise VectorValidationError(VALIDATION_NOT_NUMERIC, "向量包含非数值分量")
        number = float(item)
        if not math.isfinite(number):
            raise VectorValidationError(VALIDATION_NON_FINITE, "向量包含非有限值")
        normalized.append(number)
    if not any(number != 0.0 for number in normalized):
        raise VectorValidationError(VALIDATION_ZERO_VECTOR, "向量是零向量，无法比较距离")
    return tuple(normalized)


def validate_distance(value: Any) -> float:
    """校验距离：必须是有限数值且落在余弦距离的取值范围内。"""
    if not _is_number(value):
        raise VectorValidationError(VALIDATION_DISTANCE_INVALID, "距离不是数值")
    number = float(value)
    if not math.isfinite(number):
        raise VectorValidationError(VALIDATION_DISTANCE_INVALID, "距离不是有限值")
    if number < MIN_DISTANCE - 1e-9 or number > MAX_DISTANCE + 1e-9:
        raise VectorValidationError(VALIDATION_DISTANCE_INVALID, "距离超出余弦距离取值范围")
    return min(max(number, MIN_DISTANCE), MAX_DISTANCE)


def cosine_distance(left: Sequence[float], right: Sequence[float]) -> float:
    """精确余弦距离；两路向量都必须先通过维度、有限值与非零校验。"""
    first = validate_vector(left)
    second = validate_vector(right)
    dot = math.fsum(a * b for a, b in zip(first, second))
    norm_left = math.sqrt(math.fsum(a * a for a in first))
    norm_right = math.sqrt(math.fsum(b * b for b in second))
    if norm_left == 0.0 or norm_right == 0.0:
        raise VectorValidationError(VALIDATION_ZERO_VECTOR, "向量是零向量，无法比较距离")
    similarity = dot / (norm_left * norm_right)
    if not math.isfinite(similarity):
        raise VectorValidationError(VALIDATION_DISTANCE_INVALID, "相似度不是有限值")
    similarity = min(max(similarity, -1.0), 1.0)
    return validate_distance(1.0 - similarity)


def _term_matches(text: str, term: str) -> bool:
    """英文按词边界匹配，中文按子串匹配；大小写不敏感。"""
    if not text or not term:
        return False
    if term.isascii():
        pattern = _ASCII_TERM_CACHE.get(term)
        if pattern is None:
            pattern = re.compile(
                r"(?<![A-Za-z0-9_])" + re.escape(term) + r"(?![A-Za-z0-9_])",
                re.IGNORECASE,
            )
            _ASCII_TERM_CACHE[term] = pattern
        return pattern.search(text) is not None
    return term in text


def preset_concepts(text: str) -> tuple[str, ...]:
    """文本命中的预置概念；按词表顺序返回，未命中任何概念时为空。"""
    normalized = (text or "").strip()
    if not normalized:
        return ()
    return tuple(
        name
        for name, terms, _components in PRESET_CONCEPTS
        if any(_term_matches(normalized, term) for term in terms)
    )


def preset_matching_vector(text: str) -> tuple[float, ...] | None:
    """离线预置匹配向量：由内置概念分量展开为 1024 维，不调用任何模型、不联网。

    未命中任何预置概念时返回 None，调用方必须按「无查询向量」处理。
    """
    normalized = (text or "").strip()
    if not normalized:
        return None
    values = [0.0] * EMBEDDING_DIMENSION
    matched = False
    for _name, terms, components in PRESET_CONCEPTS:
        if not any(_term_matches(normalized, term) for term in terms):
            continue
        matched = True
        for index, value in components:
            values[index] += value
    if not matched:
        return None
    return validate_vector(values)


def _field(item: Any, name: str, default: Any = None) -> Any:
    if isinstance(item, dict):
        return item.get(name, default)
    return getattr(item, name, default)


def _identity(item: Any) -> str:
    chunk_id = _field(item, "chunk_id")
    if chunk_id:
        return str(chunk_id)
    return "|".join(
        [
            str(_field(item, "document_id", "")),
            str(_field(item, "version_id", "")),
            str(int(_field(item, "chunk_index", 0) or 0)),
        ]
    )


def _vector_payload(item: Any, rank: int, distance: float) -> dict[str, Any]:
    return {
        "rank": rank,
        "distance": round(float(distance), 6),
        "chunk_id": _field(item, "chunk_id"),
        "document_id": _field(item, "document_id"),
        "document_title": _field(item, "document_title"),
        "version_id": _field(item, "version_id"),
        "version_label": _field(item, "version_label"),
        "chunk_index": int(_field(item, "chunk_index", 0) or 0),
        "parent_section": _field(item, "parent_section"),
        "rule_number": _field(item, "rule_number"),
        "term": _field(item, "term"),
        "content": _field(item, "content"),
        "language": _field(item, "language"),
        "source_type": _field(item, "source_type"),
        "source_url": _field(item, "source_url"),
    }


@dataclass(frozen=True)
class VectorRanking:
    """一路向量召回结果：至多十条候选，以及被校验拒绝的片段。"""

    candidates: tuple[dict[str, Any], ...]
    rejected: tuple[dict[str, Any], ...]


def rank_vector_candidates(
    query_vector: Sequence[float],
    items: Iterable[Any],
    limit: int = MAX_PATH_CANDIDATES,
) -> VectorRanking:
    """按精确余弦距离排序并截断到至多十条；按片段身份去重，并列顺序稳定。

    未通过维度、有限值或距离校验的片段不进入候选，只记录拒绝原因。
    """
    validated_query = validate_vector(query_vector)
    seen: set[str] = set()
    scored: list[tuple[float, str, str, int, str, Any]] = []
    rejected: list[dict[str, Any]] = []

    for item in items:
        identity = _identity(item)
        if identity in seen:
            continue
        seen.add(identity)
        try:
            distance = cosine_distance(validated_query, _field(item, "vector"))
        except VectorValidationError as exc:
            rejected.append({"chunk_id": identity, "code": exc.code, "message": exc.message})
            continue
        scored.append(
            (
                distance,
                str(_field(item, "document_id", "")),
                str(_field(item, "version_id", "")),
                int(_field(item, "chunk_index", 0) or 0),
                identity,
                item,
            )
        )

    scored.sort(key=lambda entry: (entry[0], entry[1], entry[2], entry[3], entry[4]))
    capped = max(0, min(int(limit), MAX_PATH_CANDIDATES))
    candidates = tuple(
        _vector_payload(entry[5], index + 1, entry[0])
        for index, entry in enumerate(scored[:capped])
    )
    return VectorRanking(candidates=candidates, rejected=tuple(rejected))


def reciprocal_rank_contribution(rank: int, smoothing_k: int = RRF_SMOOTHING_K) -> float:
    """RRF 单路贡献：排名从 1 起，贡献为 1 / (k + rank)。"""
    if rank < 1:
        raise ValueError("rank must start at 1")
    if smoothing_k < 0:
        raise ValueError("smoothing parameter must not be negative")
    return 1.0 / float(smoothing_k + rank)


def _merged_payload(keyword_item: Any, vector_item: Any) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    for source in (keyword_item, vector_item):
        if source is None:
            continue
        for key, value in (
            ("chunk_id", _field(source, "chunk_id")),
            ("document_id", _field(source, "document_id")),
            ("document_title", _field(source, "document_title")),
            ("version_id", _field(source, "version_id")),
            ("version_label", _field(source, "version_label")),
            ("chunk_index", int(_field(source, "chunk_index", 0) or 0)),
            ("rule_number", _field(source, "rule_number")),
            ("term", _field(source, "term")),
            ("content", _field(source, "content")),
            ("language", _field(source, "language")),
            ("source_type", _field(source, "source_type")),
            ("source_url", _field(source, "source_url")),
        ):
            if merged.get(key) in (None, "") and value not in (None, ""):
                merged[key] = value
        if "match_reasons" not in merged:
            reasons = _field(source, "match_reasons")
            if reasons:
                merged["match_reasons"] = list(reasons)

    # 按需补父章节：只有一路给出父章节时用该路补齐，并标记为已补。
    keyword_parent = _field(keyword_item, "parent_section") if keyword_item else None
    vector_parent = _field(vector_item, "parent_section") if vector_item else None
    parent = keyword_parent or vector_parent or ""
    merged["parent_section"] = parent
    merged["parent_section_supplemented"] = bool(parent) and not (
        keyword_parent and vector_parent
    )
    return merged


def fuse_rankings(
    keyword_items: Sequence[Any],
    vector_items: Sequence[Any],
    *,
    smoothing_k: int = RRF_SMOOTHING_K,
    fused_limit: int = FUSED_LIMIT,
) -> list[dict[str, Any]]:
    """按片段身份去重并做 RRF 融合；保留融合前八条。

    两路名次都从 1 起；同一片段在两路都命中时各累加一次倒数贡献。
    并列顺序按 TIE_BREAK_ORDER 固定，保证重启后顺序稳定。
    """
    entries: dict[str, dict[str, Any]] = {}

    def accumulate(items: Sequence[Any], path: str) -> None:
        # 先按片段身份去重，再从排名 1 起连续编号；重复片段只计一次贡献。
        deduped: list[Any] = []
        seen_in_path: set[str] = set()
        for item in items:
            identity = _identity(item)
            if identity in seen_in_path:
                continue
            seen_in_path.add(identity)
            deduped.append(item)

        for index, item in enumerate(deduped):
            rank = index + 1
            identity = _identity(item)
            entry = entries.get(identity)
            if entry is None:
                entry = {
                    "identity": identity,
                    "keyword_item": None,
                    "vector_item": None,
                    "keyword_rank": None,
                    "vector_rank": None,
                    "contributions": [],
                    "score": 0.0,
                }
                entries[identity] = entry
            contribution = reciprocal_rank_contribution(rank, smoothing_k)
            entry["score"] += contribution
            entry["contributions"].append(
                {"path": path, "rank": rank, "contribution": round(contribution, 8)}
            )
            if path == PATH_KEYWORD:
                entry["keyword_item"] = item
                entry["keyword_rank"] = rank
            else:
                entry["vector_item"] = item
                entry["vector_rank"] = rank

    accumulate(list(keyword_items), PATH_KEYWORD)
    accumulate(list(vector_items), PATH_VECTOR)

    def sort_key(entry: dict[str, Any]) -> tuple[Any, ...]:
        keyword_rank = entry["keyword_rank"]
        vector_rank = entry["vector_rank"]
        ranks = [rank for rank in (keyword_rank, vector_rank) if rank is not None]
        best_rank = min(ranks) if ranks else 0
        merged = _merged_payload(entry["keyword_item"], entry["vector_item"])
        return (
            -entry["score"],
            best_rank,
            keyword_rank if keyword_rank is not None else MAX_PATH_CANDIDATES + 1,
            vector_rank if vector_rank is not None else MAX_PATH_CANDIDATES + 1,
            str(merged.get("document_id") or ""),
            str(merged.get("version_id") or ""),
            int(merged.get("chunk_index") or 0),
            entry["identity"],
        )

    ordered = sorted(entries.values(), key=sort_key)
    capped = max(0, min(int(fused_limit), FUSED_LIMIT))

    fused: list[dict[str, Any]] = []
    for index, entry in enumerate(ordered[:capped]):
        merged = _merged_payload(entry["keyword_item"], entry["vector_item"])
        fused.append(
            {
                "fused_rank": index + 1,
                "fused_score": round(entry["score"], 8),
                "keyword_rank": entry["keyword_rank"],
                "vector_rank": entry["vector_rank"],
                "contributions": list(entry["contributions"]),
                **merged,
            }
        )
    return fused


def select_final_evidence(
    fused_items: Sequence[dict[str, Any]],
    *,
    min_count: int = FINAL_MIN_EVIDENCE,
    max_count: int = FINAL_MAX_EVIDENCE,
) -> dict[str, Any]:
    """从融合结果中选最终证据：三至五条；可用证据不足三条时全部保留。"""
    available = list(fused_items)
    selected = available[: max(0, int(max_count))]
    insufficient = len(available) < int(min_count)
    if insufficient:
        reason = "ALL_AVAILABLE_INSUFFICIENT"
    elif len(available) <= int(max_count):
        reason = "ALL_AVAILABLE_WITHIN_RANGE"
    else:
        reason = "TOP_N"
    return {
        "min_count": int(min_count),
        "max_count": int(max_count),
        "available_count": len(available),
        "selected_count": len(selected),
        "insufficient_evidence": insufficient,
        "selection_reason": reason,
        "rerank": {"enabled": RERANK_ENABLED, "reason": RERANK_REASON},
        "items": selected,
    }


@dataclass(frozen=True)
class VectorPathOutcome:
    """一路向量召回的结果；不可用时 degradation 非空且 candidates 为空。"""

    source: str
    available: bool
    query_vector_present: bool
    candidates: tuple[dict[str, Any], ...]
    degradation: dict[str, str] | None
    rejected: tuple[dict[str, Any], ...]
    skipped_chunks: int

    def payload(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "available": self.available,
            "query_vector_present": self.query_vector_present,
            "role": EMBEDDING_ROLE,
            "model_id": EMBEDDING_MODEL_ID,
            "dimension": EMBEDDING_DIMENSION,
            "distance_metric": DISTANCE_METRIC,
            "candidate_limit": MAX_PATH_CANDIDATES,
            "candidates": list(self.candidates),
            "rejected": list(self.rejected),
            "skipped_chunks": self.skipped_chunks,
            "degradation": self.degradation,
        }


def degrade(source: str, code: str, *, query_vector_present: bool = False) -> VectorPathOutcome:
    """明确降级：不返回任何向量候选，hybrid_succeeded 必须为 false。"""
    return VectorPathOutcome(
        source=source,
        available=False,
        query_vector_present=query_vector_present,
        candidates=(),
        degradation={"code": code, "message": DEGRADE_MESSAGES.get(code, code)},
        rejected=(),
        skipped_chunks=0,
    )


def run_preset_vector_path(
    question: str,
    rows: Iterable[Any],
    *,
    limit: int = MAX_PATH_CANDIDATES,
) -> VectorPathOutcome:
    """离线预置匹配向量召回；两路都先按范围与版本过滤后再取向量。"""
    query_vector = preset_matching_vector(question)
    if query_vector is None:
        return degrade(SOURCE_PRESET, DEGRADE_NO_QUERY_VECTOR)

    prepared: list[dict[str, Any]] = []
    skipped = 0
    for row in rows:
        content = _field(row, "content") or ""
        vector = preset_matching_vector(content)
        if vector is None:
            skipped += 1
            continue
        prepared.append(
            {
                "chunk_id": _field(row, "chunk_id"),
                "document_id": _field(row, "document_id"),
                "document_title": _field(row, "document_title"),
                "version_id": _field(row, "version_id"),
                "version_label": _field(row, "version_label"),
                "chunk_index": int(_field(row, "chunk_index", 0) or 0),
                "parent_section": _field(row, "parent_section"),
                "rule_number": _field(row, "rule_number"),
                "term": _field(row, "term"),
                "content": _field(row, "content"),
                "language": _field(row, "language"),
                "source_type": _field(row, "source_type"),
                "source_url": _field(row, "source_url"),
                "vector": vector,
            }
        )

    if not prepared:
        return degrade(
            SOURCE_PRESET, DEGRADE_NO_CHUNK_VECTORS, query_vector_present=True
        )

    try:
        ranking = rank_vector_candidates(query_vector, prepared, limit)
    except VectorValidationError:
        return degrade(
            SOURCE_PRESET, DEGRADE_QUERY_VECTOR_INVALID, query_vector_present=True
        )

    if not ranking.candidates:
        return degrade(
            SOURCE_PRESET, DEGRADE_NO_CHUNK_VECTORS, query_vector_present=True
        )

    return VectorPathOutcome(
        source=SOURCE_PRESET,
        available=True,
        query_vector_present=True,
        candidates=ranking.candidates,
        degradation=None,
        rejected=ranking.rejected,
        skipped_chunks=skipped,
    )


def run_stored_vector_path(
    question: str,
    rows: Iterable[Any],
    *,
    limit: int = MAX_PATH_CANDIDATES,
) -> VectorPathOutcome:
    """已验证并切换的 pgvector 索引召回；距离由数据库精确计算，本模块只做校验与稳定排序。

    查询向量同样来自离线预置匹配向量，不发起任何外部调用；没有查询向量时明确降级。
    """
    query_vector = preset_matching_vector(question)
    if query_vector is None:
        return degrade(SOURCE_STORED, DEGRADE_NO_QUERY_VECTOR)

    try:
        validate_vector(query_vector)
    except VectorValidationError:
        return degrade(
            SOURCE_STORED, DEGRADE_QUERY_VECTOR_INVALID, query_vector_present=True
        )

    seen: set[str] = set()
    scored: list[tuple[float, str, str, int, str, Any]] = []
    rejected: list[dict[str, Any]] = []

    for row in rows:
        identity = _identity(row)
        if identity in seen:
            continue
        seen.add(identity)
        try:
            validate_vector(_field(row, "vector"))
            distance = validate_distance(_field(row, "distance"))
        except VectorValidationError as exc:
            rejected.append({"chunk_id": identity, "code": exc.code, "message": exc.message})
            continue
        scored.append(
            (
                distance,
                str(_field(row, "document_id", "")),
                str(_field(row, "version_id", "")),
                int(_field(row, "chunk_index", 0) or 0),
                identity,
                row,
            )
        )

    if not scored:
        return degrade(
            SOURCE_STORED, DEGRADE_NO_CHUNK_VECTORS, query_vector_present=True
        )

    scored.sort(key=lambda entry: (entry[0], entry[1], entry[2], entry[3], entry[4]))
    capped = max(0, min(int(limit), MAX_PATH_CANDIDATES))
    candidates = tuple(
        _vector_payload(entry[5], index + 1, entry[0])
        for index, entry in enumerate(scored[:capped])
    )
    return VectorPathOutcome(
        source=SOURCE_STORED,
        available=True,
        query_vector_present=True,
        candidates=candidates,
        degradation=None,
        rejected=tuple(rejected),
        skipped_chunks=0,
    )


def build_hybrid_response(
    *,
    question: str,
    expanded_terms: Sequence[str],
    expanded_term_details: Sequence[dict[str, Any]],
    filters: dict[str, Any],
    keyword_candidates: Sequence[dict[str, Any]],
    keyword_total_matched: int,
    vector_outcome: VectorPathOutcome,
    review_document_ids: Sequence[str] = (),
) -> dict[str, Any]:
    """组装混合检索响应：各路排名、融合得分、降级原因与最终证据。"""
    keyword_list = list(keyword_candidates)
    vector_list = list(vector_outcome.candidates)
    fused = fuse_rankings(keyword_list, vector_list)
    final = select_final_evidence(fused)

    hybrid_succeeded = bool(vector_outcome.available and vector_list)
    degradation = vector_outcome.degradation
    if not hybrid_succeeded and degradation is None:
        degradation = {
            "code": DEGRADE_NO_CHUNK_VECTORS,
            "message": DEGRADE_MESSAGES[DEGRADE_NO_CHUNK_VECTORS],
        }

    notices = [
        {
            "code": NOTICE_REVIEW_EXECUTION_RULES,
            "document_id": document_id,
            "message": REVIEW_NOTICE_MESSAGE,
        }
        for document_id in sorted({str(item) for item in review_document_ids if item})
    ]

    return {
        "question": question,
        "expanded_terms": list(expanded_terms),
        "expanded_term_details": list(expanded_term_details),
        "filters": filters,
        "mode": MODE_HYBRID if hybrid_succeeded else MODE_KEYWORD_ONLY,
        "hybrid_succeeded": hybrid_succeeded,
        "degradation": degradation,
        "keyword": {
            "candidate_limit": MAX_PATH_CANDIDATES,
            "total_matched": int(keyword_total_matched),
            "candidates": keyword_list,
        },
        "vector": vector_outcome.payload(),
        "fusion": {
            "smoothing_k": RRF_SMOOTHING_K,
            "rank_origin": 1,
            "identity": IDENTITY_KEY,
            "identity_fallback": IDENTITY_FALLBACK,
            "fused_limit": FUSED_LIMIT,
            "tie_break": list(TIE_BREAK_ORDER),
            "items": fused,
        },
        "final": final,
        "notices": notices,
    }
