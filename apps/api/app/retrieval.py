# -*- coding: utf-8 -*-
"""知识关键词检索（任务 35）。

- 检索前先过滤：数据范围与授权范围、有效版本、平台、市场与类目；
  平台/市场/类目未标注的文档视为适用通用规范，任何过滤条件下都保留；
- 历史复盘必须显式指定旧快照版本，缺省只检索各文档的激活版本；
- 原问题原样保留，并补充双语术语；精确字段名与规则编号优先于普通词命中；
- 至多返回十条关键词候选，每条给出排名、命中原因与父章节；
- 文档变化只提示复查执行规则，检索与激活都不改写任何程序校验逻辑。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable, Sequence

MAX_CANDIDATES = 10
MAX_QUESTION_LENGTH = 200
DEFAULT_ACCESS_SCOPE = "admin"

SNAPSHOT_ACTIVE = "active_versions"
SNAPSHOT_EXPLICIT = "explicit_snapshot"

REASON_RULE_NUMBER_EXACT = "RULE_NUMBER_EXACT"
REASON_RULE_NUMBER_IN_CONTENT = "RULE_NUMBER_IN_CONTENT"
REASON_TERM_EXACT = "TERM_EXACT"
REASON_FIELD_NAME_EXACT = "FIELD_NAME_EXACT"
REASON_PHRASE_MATCH = "PHRASE_MATCH"
REASON_BILINGUAL_MATCH = "BILINGUAL_MATCH"
REASON_TOKEN_MATCH = "TOKEN_MATCH"
REASON_SECTION_MATCH = "SECTION_MATCH"

# 分层优先级：数值越小越靠前。精确规则编号排第一层，精确字段名与精确术语排第二层，
# 只靠普通词、短语、双语术语或父章节命中的片段排第三层。
TIER_RULE_NUMBER_EXACT = 0
TIER_EXACT_FIELD_OR_TERM = 1
TIER_ORDINARY_WORD = 2

# 分层权重保证精确规则编号永远排在精确字段名与精确术语之前，后两者又永远排在普通词之前；
# 同一层内仍按命中得分排序。
_TIER_SCORE_OFFSET = {
    TIER_RULE_NUMBER_EXACT: 200000.0,
    TIER_EXACT_FIELD_OR_TERM: 100000.0,
    TIER_ORDINARY_WORD: 0.0,
}

_TIER_BY_REASON = {
    REASON_RULE_NUMBER_EXACT: TIER_RULE_NUMBER_EXACT,
    REASON_RULE_NUMBER_IN_CONTENT: TIER_EXACT_FIELD_OR_TERM,
    REASON_FIELD_NAME_EXACT: TIER_EXACT_FIELD_OR_TERM,
    REASON_TERM_EXACT: TIER_EXACT_FIELD_OR_TERM,
}

NOTICE_REVIEW_EXECUTION_RULES = "EXECUTION_RULES_REVIEW_REQUIRED"
REVIEW_NOTICE_MESSAGE = "文档已变化，请复查执行规则；程序校验逻辑不变。"

RULE_NUMBER_PATTERN = re.compile(r"\b[A-Z][A-Z0-9_]{1,}\b")
ASCII_PHRASE_PATTERN = re.compile(
    r"[A-Za-z][A-Za-z0-9_\-]*(?:[ \t]+[A-Za-z][A-Za-z0-9_\-]*)*"
)
ASCII_WORD_PATTERN = re.compile(r"[A-Za-z][A-Za-z0-9_\-]*")
CJK_PATTERN = re.compile(r"[\u4e00-\u9fff]{2,}")

# 双语术语表：任一侧出现在问题里，另一侧作为补充术语参与检索。
# 只用于检索扩展，不改变任何业务事实，也不替代原始证据。
BILINGUAL_GLOSSARY: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
    (
        ("在线商店可见性", "在线商店", "商店可见性", "可见性"),
        ("Published on online store", "online store", "visibility"),
    ),
    (("价格", "售价", "标价"), ("Price",)),
    (("比较价格", "划线价"), ("Compare at price",)),
    (("库存", "数量"), ("Quantity", "Inventory")),
    (("重量", "克重"), ("Weight",)),
    (("状态",), ("Status",)),
    (("发布", "已发布"), ("Published",)),
    (("变体", "规格"), ("Variant",)),
    (("标题",), ("Title",)),
    (("描述", "正文"), ("Body", "Description")),
    (("供应商", "厂商"), ("Vendor",)),
    (("标签",), ("Tags",)),
    (("图片", "图像"), ("Image",)),
    (("类型",), ("Type",)),
    (("字段",), ("Field",)),
    (("默认值",), ("Default",)),
    (("适用条件", "条件"), ("Condition",)),
    (("净重",), ("net weight",)),
    (("毛重",), ("gross weight",)),
    (("尺码", "尺寸"), ("Size",)),
    (("颜色",), ("Color",)),
    (("防水",), ("waterproof",)),
    (("防泼水",), ("water resistant",)),
)


@dataclass(frozen=True)
class QueryTerm:
    """一个参与匹配的检索词；source 区分原问题与补充的双语术语。"""

    text: str
    kind: str
    language: str
    source: str


@dataclass(frozen=True)
class QueryPlan:
    """检索计划：原问题原样保留，补充术语单独列出。"""

    question: str
    terms: tuple[QueryTerm, ...]  # 原问题词与补充的双语术语


def _language_of(text: str) -> str:
    return "zh" if CJK_PATTERN.search(text) else "en"


def _contains(haystack: str | None, needle: str) -> bool:
    """英文按词边界匹配，中文按子串匹配；大小写不敏感。"""
    if not haystack or not needle:
        return False
    if needle.isascii():
        pattern = r"(?<![A-Za-z0-9_])" + re.escape(needle) + r"(?![A-Za-z0-9_])"
        return re.search(pattern, haystack, re.IGNORECASE) is not None
    return needle in haystack


def _add(terms: list[QueryTerm], seen: set[str], text: str, kind: str, source: str) -> None:
    candidate = text.strip()
    if not candidate:
        return
    key = candidate.lower()
    if key in seen:
        return
    seen.add(key)
    terms.append(
        QueryTerm(
            text=candidate,
            kind=kind,
            language=_language_of(candidate),
            source=source,
        )
    )


def plan_question(question: str) -> QueryPlan:
    """保留原问题并补充双语术语；规则编号与精确字段名优先保留为独立检索词。"""
    original = (question or "").strip()
    terms: list[QueryTerm] = []
    seen: set[str] = set()

    for match in RULE_NUMBER_PATTERN.findall(original):
        _add(terms, seen, match, "rule_number", "original")

    for phrase in ASCII_PHRASE_PATTERN.findall(original):
        _add(terms, seen, phrase, "phrase", "original")
        for word in ASCII_WORD_PATTERN.findall(phrase):
            if len(word) >= 3:
                _add(terms, seen, word, "token", "original")

    for run in CJK_PATTERN.findall(original):
        _add(terms, seen, run, "phrase", "original")

    if len(original) >= 2:
        _add(terms, seen, original, "phrase", "original")

    for zh_terms, en_terms in BILINGUAL_GLOSSARY:
        matched = any(term in original for term in zh_terms) or any(
            _contains(original, term) for term in en_terms
        )
        if not matched:
            continue
        for term in en_terms:
            _add(terms, seen, term, "field_name", "bilingual")
        for term in zh_terms:
            _add(terms, seen, term, "term", "bilingual")

    return QueryPlan(question=original, terms=tuple(terms))


def score_row(plan: QueryPlan, row: Any) -> tuple[float, list[dict[str, str]]] | None:
    """按精确规则号、精确字段名、短语、双语术语与普通词的顺序打分。"""
    score = 0.0
    reasons: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def add(code: str, detail: str, weight: float) -> None:
        nonlocal score
        key = (code, detail)
        if key in seen:
            return
        seen.add(key)
        score += weight
        reasons.append({"code": code, "detail": detail})

    content = getattr(row, "content", "") or ""
    section = getattr(row, "parent_section", "") or ""
    rule_number = (getattr(row, "rule_number", None) or "").strip()
    term_value = (getattr(row, "term", None) or "").strip()

    for term in plan.terms:
        text = term.text
        if term.kind == "rule_number":
            if rule_number and rule_number.upper() == text.upper():
                add(
                    REASON_RULE_NUMBER_EXACT,
                    f"规则编号 {rule_number} 与问题中的编号完全一致",
                    100.0,
                )
            elif _contains(content, text):
                add(
                    REASON_RULE_NUMBER_IN_CONTENT,
                    f"片段正文包含规则编号 {text}",
                    60.0,
                )
            if _contains(section, text):
                add(
                    REASON_SECTION_MATCH,
                    f"父章节「{section}」包含规则编号 {text}",
                    15.0,
                )
            continue

        if term_value and term_value.lower() == text.lower():
            add(REASON_TERM_EXACT, f"术语字段与「{text}」完全一致", 80.0)
        elif _contains(content, text):
            if term.kind == "field_name":
                add(
                    REASON_FIELD_NAME_EXACT,
                    f"精确字段名「{text}」命中片段正文",
                    70.0,
                )
            elif term.source == "bilingual":
                add(
                    REASON_BILINGUAL_MATCH,
                    f"补充的双语术语「{text}」命中片段正文",
                    45.0,
                )
            elif term.kind == "phrase":
                add(REASON_PHRASE_MATCH, f"问题短语「{text}」命中片段正文", 50.0)
            else:
                add(REASON_TOKEN_MATCH, f"关键词「{text}」命中片段正文", 20.0)

        if _contains(section, text):
            add(
                REASON_SECTION_MATCH,
                f"父章节「{section}」包含「{text}」",
                15.0,
            )

    if score <= 0:
        return None
    return score, reasons


def _priority_tier(reasons: list[dict[str, str]]) -> int:
    """按命中原因给出分层优先级；精确规则编号优先于精确字段名与精确术语，再优先于普通词。"""
    tiers = [
        _TIER_BY_REASON[reason["code"]]
        for reason in reasons
        if reason["code"] in _TIER_BY_REASON
    ]
    return min(tiers) if tiers else TIER_ORDINARY_WORD


def _effective_score(tier: int, score: float) -> float:
    """分层权重叠加原始得分；仅用于排序与对外展示，保证得分与排名一致。"""
    return score + _TIER_SCORE_OFFSET[tier]


def _row_payload(
    row: Any,
    rank: int,
    score: float,
    reasons: list[dict[str, str]],
) -> dict[str, Any]:
    return {
        "rank": rank,
        "score": round(float(score), 4),
        "chunk_id": getattr(row, "chunk_id", None),
        "document_id": getattr(row, "document_id", None),
        "document_title": getattr(row, "document_title", None),
        "version_id": getattr(row, "version_id", None),
        "version_label": getattr(row, "version_label", None),
        "chunk_index": int(getattr(row, "chunk_index", 0) or 0),
        "parent_section": getattr(row, "parent_section", None),
        "rule_number": getattr(row, "rule_number", None),
        "term": getattr(row, "term", None),
        "content": getattr(row, "content", None),
        "language": getattr(row, "language", None),
        "source_type": getattr(row, "source_type", None),
        "source_url": getattr(row, "source_url", None),
        "match_reasons": reasons,
    }


def rank_candidates(
    plan: QueryPlan, rows: Iterable[Any], limit: int = MAX_CANDIDATES
) -> tuple[list[dict[str, Any]], int]:
    """按分层优先级与得分排序并截断到至多十条；返回候选与命中总数。

    精确规则编号永远排在精确字段名与精确术语之前，后两者又永远排在只靠普通词命中的片段之前；
    同一层内仍按命中得分从高到低排序，因此普通词命中再多也不会盖过精确规则编号或精确字段名。
    """
    scored: list[tuple[int, float, Any, list[dict[str, str]]]] = []
    for row in rows:
        outcome = score_row(plan, row)
        if outcome is None:
            continue
        match_score, reasons = outcome
        tier = _priority_tier(reasons)
        scored.append((tier, _effective_score(tier, match_score), row, reasons))

    scored.sort(
        key=lambda item: (
            item[0],
            -item[1],
            str(getattr(item[2], "document_id", "")),
            str(getattr(item[2], "version_id", "")),
            int(getattr(item[2], "chunk_index", 0) or 0),
        )
    )

    total = len(scored)
    capped = max(0, min(int(limit), MAX_CANDIDATES))
    candidates = [
        _row_payload(row, index + 1, score, reasons)
        for index, (tier, score, row, reasons) in enumerate(scored[:capped])
    ]
    return candidates, total


def build_search_response(
    *,
    question: str,
    rows: Sequence[Any],
    filters: dict[str, Any],
    review_document_ids: Sequence[str] = (),
    limit: int = MAX_CANDIDATES,
) -> dict[str, Any]:
    """组装检索响应：原问题、补充术语、应用的过滤条件、候选与提示。"""
    plan = plan_question(question)
    candidates, total = rank_candidates(plan, rows, limit)
    notices = [
        {
            "code": NOTICE_REVIEW_EXECUTION_RULES,
            "document_id": document_id,
            "message": REVIEW_NOTICE_MESSAGE,
        }
        for document_id in sorted({str(item) for item in review_document_ids if item})
    ]
    return {
        "question": plan.question,
        "expanded_terms": [term.text for term in plan.terms],
        "expanded_term_details": [
            {
                "term": term.text,
                "kind": term.kind,
                "language": term.language,
                "source": term.source,
            }
            for term in plan.terms
        ],
        "filters": filters,
        "candidate_limit": min(int(limit), MAX_CANDIDATES),
        "total_matched": total,
        "candidates": candidates,
        "notices": notices,
    }
