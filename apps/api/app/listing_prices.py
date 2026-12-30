"""变体美元售价：校验、汇总、批量计划与接口路由（任务 27）。

- 只处理 admin 显式录入的美元金额：不读取采购价，不做任何币种换算，
  也不随供货修订自动改动；供货变更无法静默改价。
- 保存金额与确认决定是两个独立动作：保存只写金额，确认才记录确认人、时间与版本；
  金额一旦变更，原确认立即失效，必须重新确认。
- 批量操作只影响被选中的变体，未选变体不被写入。
- 草稿允许缺价：空值、未确认金额与非法价格都不能放行。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Iterable, Sequence

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, ConfigDict

# 规范化与校验金额时使用本地常量，不依赖热点文件。

PRICE_CURRENCY = "USD"
PRICE_REQUIRED_RULE = "PRICE_REQUIRED"
PRICE_CENT = Decimal("0.01")
# 金额字符串长度上限：保证定点量化不会超出默认十进制精度。
MAX_AMOUNT_LENGTH = 20

LISTINGS_PATH = "/api/v1/listings"
PRICE_SAVE_NAMESPACE = "listing-variant-prices:save"
PRICE_CONFIRM_NAMESPACE = "listing-variant-prices:confirm"

REASON_EMPTY = "PRICE_REQUIRED"
REASON_NOT_SAVED = "PRICE_NOT_SAVED"
REASON_NOT_DECIMAL = "PRICE_NOT_DECIMAL"
REASON_NOT_POSITIVE = "PRICE_NOT_POSITIVE"
REASON_TOO_MANY_DECIMALS = "PRICE_TOO_MANY_DECIMALS"
REASON_CURRENCY = "CURRENCY_NOT_USD"
REASON_UNKNOWN_VARIANT = "UNKNOWN_VARIANT"
REASON_DUPLICATE_VARIANT = "DUPLICATE_VARIANT"
REASON_EMPTY_SELECTION = "EMPTY_SELECTION"

CODE_PRICE_REQUIRED = "PRICE_REQUIRED"
CODE_INVALID_PRICE = "INVALID_PRICE"
CODE_INVALID_CURRENCY = "INVALID_CURRENCY"
CODE_UNKNOWN_VARIANT = "UNKNOWN_VARIANT"
CODE_DUPLICATE_VARIANT = "DUPLICATE_VARIANT"
CODE_EMPTY_SELECTION = "EMPTY_SELECTION"
CODE_REVISION_CONFLICT = "REVISION_CONFLICT"

LISTING_NOT_FOUND_ERROR = {"code": "LISTING_NOT_FOUND", "message": "指定的刊登不存在"}
MISSING_IDEMPOTENCY_KEY_ERROR = {
    "code": "missing_idempotency_key",
    "message": "写请求必须携带 Idempotency-Key 请求头",
}
SERVICE_UNAVAILABLE_ERROR = {"code": "service_unavailable", "message": "服务暂不可用"}

# 只接受普通十进制写法：不接受货币符号、千分位、指数与空白以外的任何修饰。
_DECIMAL_SHAPE = re.compile(r"^[+-]?\d+(?:\.\d+)?$")


class InvalidPriceError(ValueError):
    """金额或币种不合法；``str(exc)`` 是不含输入值的规则编号。"""


class PricePlanError(ValueError):
    """批量计划无法生成；逐条给出变体与规则编号，不回显任何输入金额。"""

    def __init__(self, field_errors: Sequence[dict[str, Any]]) -> None:
        super().__init__("price plan rejected")
        self.field_errors = [dict(item) for item in field_errors]


class EmptySelectionError(ValueError):
    """批量操作没有选中任何变体。"""


@dataclass(frozen=True)
class VariantPriceState:
    """一条变体售价记录：金额与确认决定分列，便于区分保存与确认。"""

    sku_id: str
    price: str | None
    currency: str = PRICE_CURRENCY
    confirmed_by: str | None = None
    confirmed_at: datetime | None = None
    confirmed_revision: int | None = None
    revision: int = 0

    @property
    def has_amount(self) -> bool:
        return self.price is not None

    @property
    def is_confirmed(self) -> bool:
        """只有同时具备有效金额与确认决定时才算已确认售价。"""
        return self.price is not None and self.confirmed_by is not None


@dataclass(frozen=True)
class AmountChange:
    """一条保存金额的目标：旧值、新值，以及是否需要重新确认。"""

    sku_id: str
    old_price: str | None
    new_price: str
    changed: bool
    requires_reconfirm: bool


@dataclass(frozen=True)
class AmountPlan:
    """批量保存金额的计划：目标、数量、旧值与新值，未选变体保持不动。"""

    changes: tuple[AmountChange, ...]
    untouched_sku_ids: tuple[str, ...]

    @property
    def changed_count(self) -> int:
        return sum(1 for change in self.changes if change.changed)

    def to_payload(self) -> dict[str, Any]:
        return {
            "mode": "save",
            "currency": PRICE_CURRENCY,
            "target_count": len(self.changes),
            "changed_count": self.changed_count,
            "targets": [
                {
                    "sku_id": change.sku_id,
                    "old_price": change.old_price,
                    "new_price": change.new_price,
                    "changed": change.changed,
                    "requires_reconfirm": change.requires_reconfirm,
                }
                for change in self.changes
            ],
            "requires_reconfirm_sku_ids": [
                change.sku_id for change in self.changes if change.requires_reconfirm
            ],
            "untouched_sku_ids": list(self.untouched_sku_ids),
        }


@dataclass(frozen=True)
class ConfirmTarget:
    """一条确认决定的目标：确认的是当前已保存的金额。"""

    sku_id: str
    price: str
    already_confirmed: bool


@dataclass(frozen=True)
class ConfirmPlan:
    """批量确认计划：只确认已保存有效金额的变体。"""

    targets: tuple[ConfirmTarget, ...]
    untouched_sku_ids: tuple[str, ...]

    @property
    def changed_count(self) -> int:
        return sum(1 for target in self.targets if not target.already_confirmed)

    def to_payload(self) -> dict[str, Any]:
        return {
            "mode": "confirm",
            "currency": PRICE_CURRENCY,
            "target_count": len(self.targets),
            "changed_count": self.changed_count,
            "targets": [
                {
                    "sku_id": target.sku_id,
                    "old_price": target.price,
                    "new_price": target.price,
                    "changed": not target.already_confirmed,
                    "already_confirmed": target.already_confirmed,
                }
                for target in self.targets
            ],
            "requires_reconfirm_sku_ids": [],
            "untouched_sku_ids": list(self.untouched_sku_ids),
        }


def _iso_utc(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def classify_amount(raw: Any) -> str:
    """判定金额是否合法；合法返回空串，否则返回不含输入值的规则编号。"""
    if raw is None:
        return REASON_EMPTY
    if isinstance(raw, bool) or not isinstance(raw, str):
        return REASON_NOT_DECIMAL
    text_value = raw.strip()
    if not text_value:
        return REASON_EMPTY
    if len(text_value) > MAX_AMOUNT_LENGTH:
        return REASON_NOT_DECIMAL
    if not _DECIMAL_SHAPE.match(text_value):
        return REASON_NOT_DECIMAL
    try:
        amount = Decimal(text_value)
    except InvalidOperation:
        return REASON_NOT_DECIMAL
    if not amount.is_finite():
        return REASON_NOT_DECIMAL
    # 首版只接受正数：零与负数一律拒绝，不以空值默认零。
    if amount <= 0:
        return REASON_NOT_POSITIVE
    try:
        quantized = amount.quantize(PRICE_CENT)
    except InvalidOperation:
        return REASON_NOT_DECIMAL
    if quantized != amount:
        return REASON_TOO_MANY_DECIMALS
    return ""


def normalize_usd_price(raw: Any) -> str:
    """把人工录入的美元金额规范化为两位小数的定点字符串。"""
    reason = classify_amount(raw)
    if reason:
        raise InvalidPriceError(reason)
    return format(Decimal(str(raw).strip()).quantize(PRICE_CENT), "f")


def normalize_currency(raw: Any) -> str:
    """售价必须明确标注为美元；其他币种或缺失一律拒绝，不做任何换算。"""
    if not isinstance(raw, str) or raw.strip().upper() != PRICE_CURRENCY:
        raise InvalidPriceError(REASON_CURRENCY)
    return PRICE_CURRENCY


def snapshot_sku_ids(variants: Iterable[Any]) -> tuple[str, ...]:
    """按快照顺序取出变体的 SKU 标识。"""
    ids: list[str] = []
    for variant in variants or ():
        if isinstance(variant, dict):
            ids.append(str(variant.get("sku_id") or ""))
        else:
            ids.append(str(getattr(variant, "sku_id", "") or ""))
    return tuple(ids)


def states_by_sku(rows: Iterable[Any]) -> dict[str, VariantPriceState]:
    """把售价记录按 SKU 归集；快照之外的记录忽略。"""
    return {str(getattr(row, "sku_id", "")): row for row in rows or ()}


def summarize(variants: Sequence[Any], rows: Iterable[Any]) -> dict[str, Any]:
    """汇总整款售价状态：逐条列出金额与确认情况，并指出缺价的具体 SKU。"""
    states = states_by_sku(rows)
    entries: list[dict[str, Any]] = []
    missing: list[str] = []
    unpriced: list[str] = []
    unconfirmed: list[str] = []
    for variant in variants or ():
        if isinstance(variant, dict):
            sku_id = str(variant.get("sku_id") or "")
            options = variant.get("options") or []
        else:
            sku_id = str(getattr(variant, "sku_id", "") or "")
            options = getattr(variant, "options", ()) or ()
        state = states.get(sku_id)
        price = getattr(state, "price", None) if state is not None else None
        confirmed_by = getattr(state, "confirmed_by", None) if state is not None else None
        confirmed_at = getattr(state, "confirmed_at", None) if state is not None else None
        confirmed_revision = (
            getattr(state, "confirmed_revision", None) if state is not None else None
        )
        row_revision = int(getattr(state, "revision", 0) or 0) if state is not None else 0
        confirmed = price is not None and confirmed_by is not None
        if not confirmed:
            missing.append(sku_id)
            if price is None:
                unpriced.append(sku_id)
            else:
                unconfirmed.append(sku_id)
        entries.append(
            {
                "sku_id": sku_id,
                "options": [dict(option) for option in options if isinstance(option, dict)],
                "price": price,
                "currency": PRICE_CURRENCY,
                "price_confirmed": confirmed,
                "confirmed_by": confirmed_by,
                "confirmed_at": _iso_utc(confirmed_at),
                "confirmed_revision": (
                    None if confirmed_revision is None else int(confirmed_revision)
                ),
                "revision": row_revision,
            }
        )
    return {
        "rule": PRICE_REQUIRED_RULE,
        "currency": PRICE_CURRENCY,
        "total_variants": len(entries),
        "confirmed_count": len(entries) - len(missing),
        "missing_sku_ids": missing,
        "unpriced_sku_ids": unpriced,
        "unconfirmed_sku_ids": unconfirmed,
        "price_complete": not missing,
        "blocking_rule": None if not missing else PRICE_REQUIRED_RULE,
        "variants": entries,
    }


def _check_selection(
    known: tuple[str, ...], sku_ids: Sequence[str]
) -> list[dict[str, Any]]:
    """校验选中的 SKU：必须属于快照且不得重复。"""
    errors: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in sku_ids:
        sku_id = str(raw or "")
        if sku_id not in known:
            errors.append({"sku_id": sku_id, "reason": REASON_UNKNOWN_VARIANT})
            continue
        if sku_id in seen:
            errors.append({"sku_id": sku_id, "reason": REASON_DUPLICATE_VARIANT})
            continue
        seen.add(sku_id)
    return errors


def _untouched(known: tuple[str, ...], selected: Sequence[str]) -> tuple[str, ...]:
    chosen = {str(item or "") for item in selected}
    return tuple(sku_id for sku_id in known if sku_id not in chosen)


def plan_amounts(
    variants: Sequence[Any],
    states: dict[str, VariantPriceState],
    entries: Sequence[tuple[str, Any]],
) -> AmountPlan:
    """生成批量保存金额的计划；任何一条不合法则整批拒绝，不写入任何变体。"""
    if not entries:
        raise EmptySelectionError("empty selection")
    known = snapshot_sku_ids(variants)
    errors = _check_selection(known, [sku_id for sku_id, _ in entries])
    changes: list[AmountChange] = []
    for sku_id, raw_amount in entries:
        if any(item["sku_id"] == sku_id for item in errors):
            continue
        reason = classify_amount(raw_amount)
        if reason:
            errors.append({"sku_id": sku_id, "reason": reason})
            continue
        new_price = normalize_usd_price(raw_amount)
        current = states.get(sku_id)
        old_price = getattr(current, "price", None) if current is not None else None
        was_confirmed = (
            getattr(current, "confirmed_by", None) is not None
            if current is not None
            else False
        )
        changed = old_price != new_price
        changes.append(
            AmountChange(
                sku_id=sku_id,
                old_price=old_price,
                new_price=new_price,
                changed=changed,
                # 金额变更即作废原确认：必须重新确认。
                requires_reconfirm=changed and was_confirmed,
            )
        )
    if errors:
        raise PricePlanError(errors)
    return AmountPlan(
        changes=tuple(changes),
        untouched_sku_ids=_untouched(known, [sku_id for sku_id, _ in entries]),
    )


def plan_confirmations(
    variants: Sequence[Any],
    states: dict[str, VariantPriceState],
    sku_ids: Sequence[str],
) -> ConfirmPlan:
    """生成批量确认计划：没有已保存有效金额的变体不能确认。"""
    if not sku_ids:
        raise EmptySelectionError("empty selection")
    known = snapshot_sku_ids(variants)
    errors = _check_selection(known, sku_ids)
    targets: list[ConfirmTarget] = []
    for raw in sku_ids:
        sku_id = str(raw or "")
        if any(item["sku_id"] == sku_id for item in errors):
            continue
        current = states.get(sku_id)
        price = getattr(current, "price", None) if current is not None else None
        if price is None:
            errors.append({"sku_id": sku_id, "reason": REASON_NOT_SAVED})
            continue
        targets.append(
            ConfirmTarget(
                sku_id=sku_id,
                price=str(price),
                already_confirmed=getattr(current, "confirmed_by", None) is not None,
            )
        )
    if errors:
        raise PricePlanError(errors)
    return ConfirmPlan(
        targets=tuple(targets),
        untouched_sku_ids=_untouched(known, sku_ids),
    )


def apply_amount_plan(
    states: dict[str, VariantPriceState], plan: AmountPlan
) -> dict[str, VariantPriceState]:
    """按计划计算需要写入的金额记录；金额变更时清除原确认决定。"""
    updates: dict[str, VariantPriceState] = {}
    for change in plan.changes:
        if not change.changed:
            continue
        current = states.get(change.sku_id)
        updates[change.sku_id] = VariantPriceState(
            sku_id=change.sku_id,
            price=change.new_price,
            currency=PRICE_CURRENCY,
            confirmed_by=None,
            confirmed_at=None,
            confirmed_revision=None,
            revision=(int(getattr(current, "revision", 0) or 0) + 1)
            if current is not None
            else 1,
        )
    return updates


def apply_confirm_plan(
    states: dict[str, VariantPriceState],
    plan: ConfirmPlan,
    *,
    confirmed_by: str,
    confirmed_at: datetime,
    listing_revision: int,
) -> dict[str, VariantPriceState]:
    """按计划计算需要写入的确认记录；已确认的金额不重复确认。"""
    updates: dict[str, VariantPriceState] = {}
    for target in plan.targets:
        if target.already_confirmed:
            continue
        current = states.get(target.sku_id)
        if current is None:
            continue
        updates[target.sku_id] = VariantPriceState(
            sku_id=target.sku_id,
            price=str(getattr(current, "price", None)),
            currency=PRICE_CURRENCY,
            confirmed_by=confirmed_by,
            confirmed_at=confirmed_at,
            confirmed_revision=int(listing_revision),
            revision=int(getattr(current, "revision", 0) or 0) + 1,
        )
    return updates


def plan_error_body(exc: PricePlanError) -> dict[str, Any]:
    """批量计划被拒的统一响应：只给规则编号，不回显任何输入金额。"""
    reasons = {str(item.get("reason")) for item in exc.field_errors}
    if reasons & {REASON_EMPTY, REASON_NOT_SAVED}:
        code = CODE_PRICE_REQUIRED
        message = "每个变体必须有人工确认的有效美元金额：空值与未确认金额不能放行"
    elif REASON_UNKNOWN_VARIANT in reasons:
        code = CODE_UNKNOWN_VARIANT
        message = "请求包含不属于该刊登快照的 SKU"
    elif REASON_DUPLICATE_VARIANT in reasons:
        code = CODE_DUPLICATE_VARIANT
        message = "同一 SKU 在一次批量操作中只能出现一次"
    else:
        code = CODE_INVALID_PRICE
        message = "美元售价必须是正数、至多两位小数，并明确标注 USD"
    return {"code": code, "message": message, "field_errors": list(exc.field_errors)}


def currency_error_body(reason: str) -> dict[str, Any]:
    return {
        "code": CODE_INVALID_CURRENCY,
        "message": "售价必须明确标注为 USD；本项目不做任何币种换算",
        "field_errors": [{"sku_id": None, "reason": reason}],
    }


def empty_selection_body() -> dict[str, Any]:
    return {
        "code": CODE_EMPTY_SELECTION,
        "message": "批量操作必须至少选择一个变体",
        "field_errors": [{"sku_id": None, "reason": REASON_EMPTY_SELECTION}],
    }


def revision_conflict_body(
    listing_id: str, expected_revision: int, current_revision: int
) -> dict[str, Any]:
    return {
        "code": CODE_REVISION_CONFLICT,
        "message": "刊登修订已变化，本次售价写入未生效",
        "listing_id": listing_id,
        "expected_revision": int(expected_revision),
        "current_revision": int(current_revision),
        "retryable": False,
    }


class PriceEntry(BaseModel):
    """一条待保存的金额；金额原样交给业务校验，非法值不会被回显。"""

    model_config = ConfigDict(extra="ignore")

    sku_id: str
    price: Any = None


class VariantPriceSaveRequest(BaseModel):
    """保存变体金额的请求体；保存不等于确认。"""

    model_config = ConfigDict(extra="ignore")

    expected_revision: int
    currency: Any = None
    prices: list[PriceEntry] = []
    scope_id: str | None = None


class VariantPriceConfirmRequest(BaseModel):
    """确认变体售价的请求体；确认的是当前已保存的金额。"""

    model_config = ConfigDict(extra="ignore")

    expected_revision: int
    currency: Any = None
    sku_ids: list[str] = []
    scope_id: str | None = None


class VariantPricePreviewRequest(BaseModel):
    """批量操作预览的请求体；只读，不写入任何记录。"""

    model_config = ConfigDict(extra="ignore")

    mode: str = "save"
    expected_revision: int | None = None
    currency: Any = None
    prices: list[PriceEntry] = []
    sku_ids: list[str] = []
    scope_id: str | None = None


@dataclass(frozen=True)
class PriceRouterDeps:
    """路由依赖：由 main 注入，避免本模块反向依赖热点文件。"""

    authenticate: Callable[[Any], tuple[str, Any]]
    authorize_write: Callable[[Any, str], Any]
    json_response: Callable[..., Any]
    task_replay: Callable[[str, str, str], Any]
    task_finish: Callable[[str, str, str, int, dict[str, Any]], Any]
    fingerprint: Callable[[str, dict[str, Any]], str]
    session_username: Callable[[str], str]
    listings_module: Callable[[], Any]
    idempotency_header: str


def _load_listing(
    deps: PriceRouterDeps, listing_id: str, scope_id: str | None
) -> tuple[Any, Any]:
    """按身份读取刊登；返回 (记录, 错误响应)。"""
    store = deps.listings_module()
    candidate = (listing_id or "").strip()
    explicit = (scope_id or "").strip()
    try:
        if explicit:
            record = store.get_listing(explicit, candidate)
        else:
            own_scope = store.get_listing_scope(candidate)
            record = store.get_listing(own_scope, candidate) if own_scope else None
    except store.ListingStoreError:
        return None, deps.json_response(SERVICE_UNAVAILABLE_ERROR, 503)
    if record is None:
        return None, deps.json_response(LISTING_NOT_FOUND_ERROR, 404)
    return record, None


def _load_rows(deps: PriceRouterDeps, record: Any) -> tuple[Any, Any]:
    """读取该刊登的全部变体售价记录；返回 (记录元组, 错误响应)。"""
    store = deps.listings_module()
    try:
        rows = store.get_variant_prices(record.scope_id, record.listing_id)
    except store.ListingStoreError:
        return None, deps.json_response(SERVICE_UNAVAILABLE_ERROR, 503)
    return rows, None


def _listing_body(record: Any, rows: Iterable[Any]) -> dict[str, Any]:
    body = record.to_payload()
    body["price_summary"] = summarize(record.variants, rows)
    return body


def build_router(deps: PriceRouterDeps) -> APIRouter:
    """构造变体售价路由；只暴露 admin 业务操作，不提供任何助手可调用的确认入口。"""

    router = APIRouter()

    def _write_guard(request: Request) -> tuple[str, Any]:
        token_digest, error = deps.authenticate(request)
        if error is not None:
            return "", error
        write_error = deps.authorize_write(request, token_digest)
        if write_error is not None:
            return "", write_error
        idem_key = (request.headers.get(deps.idempotency_header) or "").strip()
        if not idem_key:
            return "", deps.json_response(MISSING_IDEMPOTENCY_KEY_ERROR, 400)
        return token_digest, None

    def _revision_guard(record: Any, expected_revision: int) -> Any:
        if int(record.revision) != int(expected_revision):
            return deps.json_response(
                revision_conflict_body(
                    record.listing_id, expected_revision, int(record.revision)
                ),
                409,
            )
        return None

    @router.post(LISTINGS_PATH + "/{listing_id}/variant-prices/preview")
    def preview_variant_prices(
        listing_id: str,
        payload: VariantPricePreviewRequest,
        request: Request,
        scope_id: str | None = None,
    ) -> Response:
        """展示批量操作的目标、数量、旧值与新值；只读，不写入任何记录。"""
        _token_digest, error = deps.authenticate(request)
        if error is not None:
            return error

        explicit_scope = (scope_id if scope_id is not None else payload.scope_id) or ""
        record, load_error = _load_listing(deps, listing_id, explicit_scope)
        if load_error is not None:
            return load_error
        rows, rows_error = _load_rows(deps, record)
        if rows_error is not None:
            return rows_error

        states = states_by_sku(rows)
        mode = (payload.mode or "save").strip().lower()
        try:
            if mode == "confirm":
                plan_body = plan_confirmations(
                    record.variants, states, list(payload.sku_ids)
                ).to_payload()
            elif mode == "save":
                normalize_currency(payload.currency)
                plan_body = plan_amounts(
                    record.variants,
                    states,
                    [(entry.sku_id, entry.price) for entry in payload.prices],
                ).to_payload()
            else:
                return deps.json_response(
                    {
                        "code": "invalid_request",
                        "message": "mode 只能是 save 或 confirm",
                    },
                    422,
                )
        except EmptySelectionError:
            return deps.json_response(empty_selection_body(), 422)
        except InvalidPriceError as exc:
            return deps.json_response(currency_error_body(str(exc)), 422)
        except PricePlanError as exc:
            return deps.json_response(plan_error_body(exc), 422)

        summary = summarize(record.variants, rows)
        plan_body["listing_id"] = record.listing_id
        plan_body["revision"] = int(record.revision)
        plan_body["expected_revision"] = payload.expected_revision
        plan_body["stale"] = (
            payload.expected_revision is not None
            and int(payload.expected_revision) != int(record.revision)
        )
        plan_body["price_complete"] = summary["price_complete"]
        plan_body["missing_sku_ids"] = summary["missing_sku_ids"]
        return deps.json_response(plan_body, 200)

    @router.patch(LISTINGS_PATH + "/{listing_id}/variant-prices")
    def save_variant_prices(
        listing_id: str,
        payload: VariantPriceSaveRequest,
        request: Request,
        scope_id: str | None = None,
    ) -> Response:
        """保存所选变体的美元金额；保存不等于确认，金额变更会作废原确认。"""
        _token_digest, guard_error = _write_guard(request)
        if guard_error is not None:
            return guard_error

        explicit_scope = (scope_id if scope_id is not None else payload.scope_id) or ""
        record, load_error = _load_listing(deps, listing_id, explicit_scope)
        if load_error is not None:
            return load_error

        namespace = f"{PRICE_SAVE_NAMESPACE}:{record.scope_id}:{record.listing_id}"
        fingerprint = deps.fingerprint(namespace, payload.model_dump())
        # 同键重放先于任何校验与写入：重放不会再次保存或覆盖新版本。
        replay = deps.task_replay(namespace, _idem_key(request, deps), fingerprint)
        if replay is not None:
            return replay

        rows, rows_error = _load_rows(deps, record)
        if rows_error is not None:
            return rows_error
        states = states_by_sku(rows)

        try:
            normalize_currency(payload.currency)
            plan = plan_amounts(
                record.variants,
                states,
                [(entry.sku_id, entry.price) for entry in payload.prices],
            )
        except EmptySelectionError:
            return deps.json_response(empty_selection_body(), 422)
        except InvalidPriceError as exc:
            return deps.json_response(currency_error_body(str(exc)), 422)
        except PricePlanError as exc:
            return deps.json_response(plan_error_body(exc), 422)

        stale_error = _revision_guard(record, payload.expected_revision)
        if stale_error is not None:
            return stale_error

        updates = apply_amount_plan(states, plan)
        if not updates:
            body = _listing_body(record, rows)
            body["saved_sku_ids"] = []
            return deps.task_finish(
                namespace, _idem_key(request, deps), fingerprint, 200, body
            )

        try:
            result = deps.listings_module().write_variant_prices(
                record.scope_id,
                record.listing_id,
                expected_revision=int(payload.expected_revision),
                states=updates,
            )
        except deps.listings_module().ListingRevisionConflictError as exc:
            return deps.json_response(
                revision_conflict_body(
                    record.listing_id, payload.expected_revision, exc.current_revision
                ),
                409,
            )
        except deps.listings_module().ListingStoreError:
            return deps.json_response(SERVICE_UNAVAILABLE_ERROR, 503)

        body = _listing_body(result.listing, result.prices)
        body["saved_sku_ids"] = sorted(updates)
        return deps.task_finish(
            namespace, _idem_key(request, deps), fingerprint, 200, body
        )

    @router.post(LISTINGS_PATH + "/{listing_id}/variant-prices/confirm")
    def confirm_variant_prices(
        listing_id: str,
        payload: VariantPriceConfirmRequest,
        request: Request,
        scope_id: str | None = None,
    ) -> Response:
        """确认所选变体当前已保存的美元金额；记录确认人、时间与版本。"""
        token_digest, guard_error = _write_guard(request)
        if guard_error is not None:
            return guard_error

        explicit_scope = (scope_id if scope_id is not None else payload.scope_id) or ""
        record, load_error = _load_listing(deps, listing_id, explicit_scope)
        if load_error is not None:
            return load_error

        namespace = f"{PRICE_CONFIRM_NAMESPACE}:{record.scope_id}:{record.listing_id}"
        fingerprint = deps.fingerprint(namespace, payload.model_dump())
        # 同键重放不重复确认：重放直接返回首次结果。
        replay = deps.task_replay(namespace, _idem_key(request, deps), fingerprint)
        if replay is not None:
            return replay

        rows, rows_error = _load_rows(deps, record)
        if rows_error is not None:
            return rows_error
        states = states_by_sku(rows)

        try:
            normalize_currency(payload.currency)
            plan = plan_confirmations(record.variants, states, list(payload.sku_ids))
        except EmptySelectionError:
            return deps.json_response(empty_selection_body(), 422)
        except InvalidPriceError as exc:
            return deps.json_response(currency_error_body(str(exc)), 422)
        except PricePlanError as exc:
            return deps.json_response(plan_error_body(exc), 422)

        stale_error = _revision_guard(record, payload.expected_revision)
        if stale_error is not None:
            return stale_error

        confirmed_by = deps.session_username(token_digest)
        if not confirmed_by:
            return deps.json_response(SERVICE_UNAVAILABLE_ERROR, 503)

        updates = apply_confirm_plan(
            states,
            plan,
            confirmed_by=confirmed_by,
            confirmed_at=datetime.now(timezone.utc),
            listing_revision=int(payload.expected_revision) + 1,
        )
        if not updates:
            body = _listing_body(record, rows)
            body["confirmed_sku_ids"] = []
            return deps.task_finish(
                namespace, _idem_key(request, deps), fingerprint, 200, body
            )

        try:
            result = deps.listings_module().write_variant_prices(
                record.scope_id,
                record.listing_id,
                expected_revision=int(payload.expected_revision),
                states=updates,
            )
        except deps.listings_module().ListingRevisionConflictError as exc:
            return deps.json_response(
                revision_conflict_body(
                    record.listing_id, payload.expected_revision, exc.current_revision
                ),
                409,
            )
        except deps.listings_module().ListingStoreError:
            return deps.json_response(SERVICE_UNAVAILABLE_ERROR, 503)

        body = _listing_body(result.listing, result.prices)
        body["confirmed_sku_ids"] = sorted(updates)
        return deps.task_finish(
            namespace, _idem_key(request, deps), fingerprint, 200, body
        )

    return router


def _idem_key(request: Request, deps: PriceRouterDeps) -> str:
    return (request.headers.get(deps.idempotency_header) or "").strip()
