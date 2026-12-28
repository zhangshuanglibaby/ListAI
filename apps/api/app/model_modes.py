"""模型模式：角色与能力状态、回放夹具、实时调用适配与输出校验（任务 14）。

- 回放（replay）只匹配内置夹具，按能力、样本、输入摘要、模板版本与输出契约版本；
  未命中不联网、不读取任何评测答案，直接返回 REPLAY_MISS；
- 实时（live）只通过官方火山方舟 SDK 适配 Doubao-Seed-2.2-Turbo，发送最少必要字段，
  不使用流式输出；SDK 不可用时不退回标准库 HTTP；
- 数据范围与费用预算授权在每次尝试前复查，重试不得超出授权次数；
- 任何错误响应都不返回 result；超时结果未知单独标记，不当作成功。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import random
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit, urlunsplit

LOGGER = logging.getLogger("listai.model")

TEXT_EXTRACTION_CAPABILITY = "text_extraction"

# 设置页展示的角色顺序固定；用途依次为文本提取、助手复核、向量化、重排。
ROLE_PURPOSES: tuple[str, ...] = (
    "text_extraction",
    "assistant_review",
    "embedding",
    "rerank",
)

# 能力顺序固定；未实测的能力 verified 恒为 false，回放不得冒充已验证。
CAPABILITIES: tuple[str, ...] = (
    "table_header_mapping",
    "text_extraction",
    "image_understanding",
    "conflict_analysis",
    "listing_generation",
    "semantic_review",
)

ROLE_DISPLAY_NAMES: dict[str, str] = {
    "text_extraction": "文本提取",
    "assistant_review": "助手复核",
    "embedding": "向量化",
    "rerank": "重排",
}

# 联调候选接入点：只是候选地址，不代表已配置或已实测。
ROLE_CANDIDATE_ENDPOINTS: dict[str, str] = {
    "text_extraction": "https://ark.cn-beijing.volces.com/api/v3/chat/completions",
    "assistant_review": "https://ark.cn-beijing.volces.com/api/v3/chat/completions",
    "embedding": "https://ark.cn-beijing.volces.com/api/v3/embeddings",
    "rerank": "https://ark.cn-beijing.volces.com/api/v3/rerank",
}

CAPABILITY_DISPLAY_NAMES: dict[str, str] = {
    "table_header_mapping": "表头映射",
    "text_extraction": "文本提取",
    "image_understanding": "图片理解",
    "conflict_analysis": "冲突分析",
    "listing_generation": "刊登生成",
    "semantic_review": "语义复核",
}

ARK_BASE_URL_ENV = "LISTAI_ARK_BASE_URL"
ARK_API_KEY_ENV = "LISTAI_ARK_API_KEY"
ARK_MODEL_ENV = "LISTAI_ARK_MODEL"
LIVE_SCOPE_ENV = "LISTAI_MODEL_LIVE_SCOPE"
LIVE_BUDGET_ENV = "LISTAI_MODEL_LIVE_BUDGET_CALLS"

DEFAULT_ARK_MODEL = "doubao-seed-2.2-turbo"

REPLAY_MODE = "replay"
LIVE_MODE = "live"
VALID_MODES: tuple[str, ...] = (REPLAY_MODE, LIVE_MODE)

MAX_ATTEMPTS = 3
MAX_FORMAT_CORRECTIONS = 1
BASE_BACKOFF_SECONDS = 0.5
MAX_BACKOFF_SECONDS = 8.0
JITTER_SECONDS = 0.25
MAX_RETRY_AFTER_SECONDS = 30.0
REQUEST_TIMEOUT_SECONDS = 30.0

REPLAY_MISS_CODE = "REPLAY_MISS"
LIVE_NOT_AUTHORIZED_CODE = "LIVE_NOT_AUTHORIZED"
MODEL_RATE_LIMITED_CODE = "MODEL_RATE_LIMITED"
OUTPUT_TRUNCATED_CODE = "OUTPUT_TRUNCATED"
OUTPUT_INVALID_CODE = "OUTPUT_INVALID"
MODEL_CREDENTIAL_INVALID_CODE = "MODEL_CREDENTIAL_INVALID"
MODEL_CALL_FAILED_CODE = "MODEL_CALL_FAILED"
MODEL_SDK_UNAVAILABLE_CODE = "MODEL_SDK_UNAVAILABLE"
INPUT_DIGEST_MISMATCH_CODE = "INPUT_DIGEST_MISMATCH"
UNSUPPORTED_CAPABILITY_CODE = "UNSUPPORTED_CAPABILITY"

REPLAY_MISS_OPTIONS: tuple[str, ...] = ("reselect_sample", "stop")

STATUS_SUCCEEDED = "succeeded"
STATUS_FAILED = "failed"
STATUS_UNKNOWN = "unknown"

FINISH_REASON_STOP = "stop"

# --- 内置回放夹具 ------------------------------------------------------

FIXTURE_SAMPLE_ID = "devflow-sample-1"
FIXTURE_TEMPLATE_VERSION = "text-extraction-v1"
FIXTURE_OUTPUT_CONTRACT_VERSION = "extraction-v1"
FIXTURE_INPUT = "双肩背包，尼龙材质，容量 20 升，重量 0.9 千克，颜色 黑色。"

# 同一段样本描述允许带或不带句末句号，两种写法都按同一夹具回放。
FIXTURE_INPUT_VARIANTS: tuple[str, ...] = (
    FIXTURE_INPUT,
    "双肩背包，尼龙材质，容量 20 升，重量 0.9 千克，颜色 黑色",
)

# 夹具输出来自样本描述本身，不是任何评测标准答案。
FIXTURE_ITEMS: tuple[dict[str, Any], ...] = (
    {"name": "品类", "value": "双肩背包"},
    {"name": "材质", "value": "尼龙"},
    {"name": "容量", "value": "20 升"},
    {"name": "重量", "value": "0.9 千克"},
    {"name": "颜色", "value": "黑色"},
)

REPLAY_MODEL_ID = "replay-fixture:text-extraction-v1"


class ModelSdkUnavailable(RuntimeError):
    """官方 SDK 不可用；不得退回标准库 HTTP 兜底。"""


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


FIXTURE_INPUT_DIGESTS: tuple[str, ...] = tuple(
    _digest(item) for item in FIXTURE_INPUT_VARIANTS
)


@dataclass(frozen=True)
class LiveAuthorization:
    """一次实时调用的授权快照：服务商地址、模型、授权范围与授权次数。"""

    base_url: str
    model: str
    scope: str
    budget_calls: int


@dataclass(frozen=True)
class ExtractionOutcome:
    """一次提取的完整结果：HTTP 状态码、响应体与调用记录。"""

    status_code: int
    body: dict[str, Any]
    record: dict[str, Any]
    succeeded: bool


_STATE_LOCK = threading.Lock()
_BUDGET_USED = 0
_VERIFIED_CAPABILITIES: set[str] = set()


def reset_live_state() -> None:
    """清空进程内的预算计数与已实测能力（仅供测试与本地重置使用）。"""
    global _BUDGET_USED
    with _STATE_LOCK:
        _BUDGET_USED = 0
        _VERIFIED_CAPABILITIES.clear()


def budget_used() -> int:
    with _STATE_LOCK:
        return _BUDGET_USED


def mark_verified(capability: str) -> None:
    """只有完整且校验通过的实时响应才允许标记为已实测。"""
    with _STATE_LOCK:
        _VERIFIED_CAPABILITIES.add(capability)


def is_verified(capability: str) -> bool:
    with _STATE_LOCK:
        return capability in _VERIFIED_CAPABILITIES


# --- 配置状态 ----------------------------------------------------------


def _env(name: str) -> str:
    return (os.environ.get(name) or "").strip()


def _sanitized_endpoint(base_url: str) -> str:
    """只回显不含凭据的服务商地址；无法解析时返回空串。"""
    candidate = (base_url or "").strip()
    if not candidate:
        return ""
    try:
        parsed = urlsplit(candidate)
    except ValueError:
        return ""
    if not parsed.scheme or not parsed.netloc:
        return ""
    host = parsed.hostname or ""
    if not host:
        return ""
    netloc = host if parsed.port is None else f"{host}:{parsed.port}"
    return urlunsplit((parsed.scheme, netloc, parsed.path, "", ""))


def credentials_configured() -> bool:
    """是否已配置凭据：服务商地址与密钥都存在才算配置完成。"""
    return bool(_env(ARK_BASE_URL_ENV)) and bool(_env(ARK_API_KEY_ENV))


def current_model_id() -> str:
    return _env(ARK_MODEL_ENV) or DEFAULT_ARK_MODEL


def settings_model_payload() -> dict[str, Any]:
    """设置页的模型状态：只显示配置状态，不含任何密钥或口令。"""
    configured = credentials_configured()
    endpoint = _sanitized_endpoint(_env(ARK_BASE_URL_ENV)) if configured else ""
    roles = [
        {
            "purpose": purpose,
            "display_name": ROLE_DISPLAY_NAMES[purpose],
            "candidate_endpoint": ROLE_CANDIDATE_ENDPOINTS[purpose],
            "endpoint": endpoint,
            "configured": configured,
            "verified": is_verified(TEXT_EXTRACTION_CAPABILITY)
            if purpose == TEXT_EXTRACTION_CAPABILITY
            else False,
        }
        for purpose in ROLE_PURPOSES
    ]
    capabilities = [
        {
            "capability": capability,
            "display_name": CAPABILITY_DISPLAY_NAMES[capability],
            "verified": is_verified(capability),
        }
        for capability in CAPABILITIES
    ]
    return {
        "mode": LIVE_MODE if configured else REPLAY_MODE,
        "roles": roles,
        "capabilities": capabilities,
    }


# --- 授权与预算 --------------------------------------------------------


def live_authorization() -> LiveAuthorization | None:
    """读取实时授权；凭据、授权范围或授权次数缺项时返回 None。"""
    base_url = _env(ARK_BASE_URL_ENV)
    api_key = _env(ARK_API_KEY_ENV)
    scope = _env(LIVE_SCOPE_ENV)
    raw_budget = _env(LIVE_BUDGET_ENV)
    if not (base_url and api_key and scope and raw_budget):
        return None
    try:
        budget_calls = int(raw_budget)
    except ValueError:
        return None
    if budget_calls <= 0:
        return None
    return LiveAuthorization(
        base_url=base_url,
        model=current_model_id(),
        scope=scope,
        budget_calls=budget_calls,
    )


def _authorize_attempt() -> LiveAuthorization | None:
    """每次尝试前复查授权与剩余次数；超出授权次数时不再发起调用。"""
    global _BUDGET_USED
    authorization = live_authorization()
    if authorization is None:
        return None
    with _STATE_LOCK:
        if _BUDGET_USED >= authorization.budget_calls:
            return None
        _BUDGET_USED += 1
    return authorization


# --- 输入与输出校验 ----------------------------------------------------


def compute_input_digest(text: str) -> str:
    return _digest(text)


def digest_matches(text: str, provided: str) -> bool:
    expected = _digest(text)
    candidate = (provided or "").strip()
    if len(candidate) != 64:
        return False
    if candidate != candidate.lower():
        return False
    return candidate == expected


def template_digest(template_version: str, output_contract_version: str) -> str:
    """模板摘要：只覆盖模板与输出契约版本，不包含输入文本。"""
    material = f"{template_version}:{output_contract_version}"
    return _digest(material)


def _is_scalar(value: Any) -> bool:
    if value is None or isinstance(value, (str, bool)):
        return True
    if isinstance(value, int):
        return True
    if isinstance(value, float):
        return value == value and value not in (float("inf"), float("-inf"))
    return False


def validate_result(payload: Any) -> dict[str, Any] | None:
    """校验输出契约；不合格返回 None，调用方不得返回残缺结果。"""
    if not isinstance(payload, dict):
        return None
    if set(payload.keys()) != {"items"}:
        return None
    items = payload.get("items")
    if not isinstance(items, list) or not items:
        return None
    normalized: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            return None
        if set(item.keys()) != {"name", "value"}:
            return None
        name = item.get("name")
        if not isinstance(name, str) or not name.strip():
            return None
        value = item.get("value")
        if not _is_scalar(value):
            return None
        normalized.append({"name": name, "value": value})
    return {"items": normalized}


def parse_model_content(content: Any) -> dict[str, Any] | None:
    """把模型返回的文本解析为 JSON 对象；解析失败返回 None。"""
    if not isinstance(content, str) or not content.strip():
        return None
    text = content.strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:]
        text = text.strip()
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def build_prompt(template_version: str, output_contract_version: str, text: str) -> str:
    """只发送最少必要字段：模板版本、输出契约版本与输入文本。"""
    return (
        f"模板版本：{template_version}\n"
        f"输出契约版本：{output_contract_version}\n"
        "任务：从输入文本中提取结构化字段，只输出一个 JSON 对象，"
        '形状为 {"items":[{"name":"<字段名>","value":<字符串|数字|布尔|null>}]}，'
        "items 不能为空，每项只包含 name 与 value。\n"
        f"输入文本：{text}"
    )


def build_correction_prompt(base_prompt: str) -> str:
    return (
        base_prompt
        + "\n上一次输出不符合输出契约，请只输出符合契约的完整 JSON 对象。"
    )


# --- 回放 --------------------------------------------------------------


def _usage_payload(
    prompt_tokens: int | None = None,
    completion_tokens: int | None = None,
    total_tokens: int | None = None,
) -> dict[str, Any]:
    return {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
        "cost_estimate": None,
    }


def _record(
    *,
    request_id: str,
    trace_id: str,
    mode: str,
    model: str,
    capability: str,
    sample_id: str,
    template_version: str,
    output_contract_version: str,
    duration_ms: int,
    finish_reason: str,
    usage: dict[str, Any],
    status: str,
) -> dict[str, Any]:
    return {
        "request_id": request_id,
        "trace_id": trace_id,
        "mode": mode,
        "model": model,
        "capability": capability,
        "sample_id": sample_id,
        "template_digest": template_digest(template_version, output_contract_version),
        "duration_ms": duration_ms,
        "finish_reason": finish_reason,
        "usage": usage,
        "status": status,
    }


def _fixture_match(
    capability: str,
    sample_id: str,
    input_digest: str,
    template_version: str,
    output_contract_version: str,
) -> bool:
    return (
        capability == TEXT_EXTRACTION_CAPABILITY
        and sample_id == FIXTURE_SAMPLE_ID
        and template_version == FIXTURE_TEMPLATE_VERSION
        and output_contract_version == FIXTURE_OUTPUT_CONTRACT_VERSION
        and input_digest in FIXTURE_INPUT_DIGESTS
    )


def run_replay(
    *,
    capability: str,
    sample_id: str,
    text: str,
    input_digest: str,
    template_version: str,
    output_contract_version: str,
) -> ExtractionOutcome:
    """按能力、样本、输入摘要、模板版本与输出契约版本匹配内置夹具。"""
    started = time.monotonic()
    request_id = f"req-{uuid.uuid4().hex}"
    trace_id = f"trace-{uuid.uuid4().hex}"
    usage = _usage_payload()

    if not _fixture_match(
        capability, sample_id, input_digest, template_version, output_contract_version
    ):
        duration_ms = int((time.monotonic() - started) * 1000)
        record = _record(
            request_id=request_id,
            trace_id=trace_id,
            mode=REPLAY_MODE,
            model=REPLAY_MODEL_ID,
            capability=capability,
            sample_id=sample_id,
            template_version=template_version,
            output_contract_version=output_contract_version,
            duration_ms=duration_ms,
            finish_reason="replay_miss",
            usage=usage,
            status=STATUS_FAILED,
        )
        body = {
            "code": REPLAY_MISS_CODE,
            "message": "没有匹配的回放夹具，请更换样本或停止",
            "request_id": request_id,
            "trace_id": trace_id,
            "options": list(REPLAY_MISS_OPTIONS),
        }
        return ExtractionOutcome(409, body, record, False)

    result = validate_result({"items": [dict(item) for item in FIXTURE_ITEMS]})
    assert result is not None  # 内置夹具由本模块维护，形状固定
    duration_ms = int((time.monotonic() - started) * 1000)
    record = _record(
        request_id=request_id,
        trace_id=trace_id,
        mode=REPLAY_MODE,
        model=REPLAY_MODEL_ID,
        capability=capability,
        sample_id=sample_id,
        template_version=template_version,
        output_contract_version=output_contract_version,
        duration_ms=duration_ms,
        finish_reason=FINISH_REASON_STOP,
        usage=usage,
        status=STATUS_SUCCEEDED,
    )
    body = {
        "request_id": request_id,
        "trace_id": trace_id,
        "mode": REPLAY_MODE,
        "model": REPLAY_MODEL_ID,
        "capability": capability,
        "sample_id": sample_id,
        "template_digest": record["template_digest"],
        "status": STATUS_SUCCEEDED,
        "finish_reason": FINISH_REASON_STOP,
        "duration_ms": duration_ms,
        "usage": usage,
        "result": result,
    }
    return ExtractionOutcome(200, body, record, True)


# --- 实时调用 ----------------------------------------------------------


def _attr(source: Any, name: str) -> Any:
    if source is None:
        return None
    if isinstance(source, dict):
        return source.get(name)
    return getattr(source, name, None)


def _status_code_of(exc: BaseException) -> int | None:
    for name in ("status_code", "http_status", "status"):
        value = _attr(exc, name)
        if isinstance(value, int):
            return value
    response = _attr(exc, "response")
    value = _attr(response, "status_code")
    return value if isinstance(value, int) else None


def _retry_after_seconds(exc: BaseException) -> float | None:
    headers = _attr(exc, "headers")
    if headers is None:
        response = _attr(exc, "response")
        headers = _attr(response, "headers")
    if headers is None:
        return None
    try:
        raw = headers.get("retry-after") or headers.get("Retry-After")
    except AttributeError:
        return None
    if raw is None:
        return None
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return value if value >= 0 else None


def classify_error(exc: BaseException) -> str:
    """把 SDK 异常归类：限流、超时、临时网络故障、凭据或能力不支持、其他。"""
    name = type(exc).__name__.lower()
    status = _status_code_of(exc)
    if status == 429 or "ratelimit" in name:
        return "rate_limited"
    if "timeout" in name or "timedout" in name:
        return "timeout"
    if status in (401, 403) or "authentication" in name or "permission" in name:
        return "credential"
    if status in (404, 405) or "notfound" in name or "unsupported" in name:
        return "credential"
    if "connection" in name or "network" in name or "apierror" in name and status is None:
        return "transient"
    if status is not None and status >= 500:
        return "transient"
    if status is None and isinstance(exc, (OSError,)):
        return "transient"
    return "failed"


def _sleep_backoff(attempt: int, retry_after: float | None) -> None:
    delay = min(BASE_BACKOFF_SECONDS * (2 ** (attempt - 1)), MAX_BACKOFF_SECONDS)
    delay += random.uniform(0.0, JITTER_SECONDS)
    if retry_after is not None:
        delay = max(delay, min(retry_after, MAX_RETRY_AFTER_SECONDS))
    time.sleep(delay)


def _create_client(authorization: LiveAuthorization) -> Any:
    """只使用官方火山方舟 SDK；导入或构造失败即视为不可用，不做标准库兜底。

    关闭 SDK 自带重试（max_retries=0）：重试次数与退避完全由本模块控制，
    保证总尝试次数不超过上限，也不超出授权次数。
    """
    try:
        from volcenginesdkarkruntime import Ark  # noqa: PLC0415 - 按需导入官方 SDK

        return Ark(
            api_key=_env(ARK_API_KEY_ENV),
            base_url=authorization.base_url,
            max_retries=0,
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
    except Exception as exc:  # noqa: BLE001 - 统一转换为 SDK 不可用
        raise ModelSdkUnavailable("ark sdk unavailable") from exc


def _invoke(client: Any, model: str, prompt: str) -> Any:
    return client.chat.completions.create(
        model=model,
        messages=[{"role": "user", "content": prompt}],
        stream=False,
    )


def _response_parts(response: Any) -> tuple[str | None, Any, dict[str, Any]]:
    choices = _attr(response, "choices") or []
    choice = choices[0] if choices else None
    finish_reason = _attr(choice, "finish_reason")
    message = _attr(choice, "message")
    content = _attr(message, "content")
    usage_obj = _attr(response, "usage")
    usage = _usage_payload(
        prompt_tokens=_attr(usage_obj, "prompt_tokens"),
        completion_tokens=_attr(usage_obj, "completion_tokens"),
        total_tokens=_attr(usage_obj, "total_tokens"),
    )
    normalized_finish = finish_reason if isinstance(finish_reason, str) else None
    return normalized_finish, content, usage


def _error_outcome(
    *,
    status_code: int,
    code: str,
    message: str,
    retryable: bool,
    request_id: str,
    trace_id: str,
    record: dict[str, Any],
) -> ExtractionOutcome:
    body = {
        "code": code,
        "message": message,
        "request_id": request_id,
        "trace_id": trace_id,
        "retryable": retryable,
    }
    return ExtractionOutcome(status_code, body, record, False)


def run_live(
    *,
    capability: str,
    sample_id: str,
    text: str,
    template_version: str,
    output_contract_version: str,
) -> ExtractionOutcome:
    """通过官方 SDK 发起一次实时提取；缺授权、限流、截断与无效结构分别处理。"""
    started = time.monotonic()
    request_id = f"req-{uuid.uuid4().hex}"
    trace_id = f"trace-{uuid.uuid4().hex}"
    model_id = current_model_id()

    def elapsed_ms() -> int:
        return int((time.monotonic() - started) * 1000)

    def build_record(
        finish_reason: str, usage: dict[str, Any], status: str
    ) -> dict[str, Any]:
        return _record(
            request_id=request_id,
            trace_id=trace_id,
            mode=LIVE_MODE,
            model=model_id,
            capability=capability,
            sample_id=sample_id,
            template_version=template_version,
            output_contract_version=output_contract_version,
            duration_ms=elapsed_ms(),
            finish_reason=finish_reason,
            usage=usage,
            status=status,
        )

    authorization = _authorize_attempt()
    if authorization is None:
        record = build_record("not_authorized", _usage_payload(), STATUS_FAILED)
        return _error_outcome(
            status_code=403,
            code=LIVE_NOT_AUTHORIZED_CODE,
            message="本次任务没有实时调用的数据范围或费用预算授权",
            retryable=False,
            request_id=request_id,
            trace_id=trace_id,
            record=record,
        )

    prompt = build_prompt(template_version, output_contract_version, text)
    corrections = 0
    attempt = 0
    last_usage = _usage_payload()
    client: Any | None = None

    while True:
        if client is None:
            try:
                client = _create_client(authorization)
            except ModelSdkUnavailable:
                LOGGER.error("live call rejected: official ark sdk unavailable")
                record = build_record("sdk_unavailable", last_usage, STATUS_FAILED)
                return _error_outcome(
                    status_code=503,
                    code=MODEL_SDK_UNAVAILABLE_CODE,
                    message="官方方舟 SDK 不可用，未发起任何调用",
                    retryable=False,
                    request_id=request_id,
                    trace_id=trace_id,
                    record=record,
                )

        try:
            response = _invoke(client, authorization.model, prompt)
        except Exception as exc:  # noqa: BLE001 - 按 SDK 异常归类
            kind = classify_error(exc)
            retry_after = _retry_after_seconds(exc)
            if kind in ("rate_limited", "timeout", "transient"):
                if attempt + 1 >= MAX_ATTEMPTS:
                    status = STATUS_UNKNOWN if kind == "timeout" else STATUS_FAILED
                    record = build_record(kind, last_usage, status)
                    LOGGER.warning(
                        "live call failed after %d attempts (reason=%s)",
                        attempt + 1,
                        kind,
                    )
                    return _error_outcome(
                        status_code=503,
                        code=MODEL_RATE_LIMITED_CODE,
                        message="模型服务暂时不可用，请稍后重试",
                        retryable=True,
                        request_id=request_id,
                        trace_id=trace_id,
                        record=record,
                    )
                attempt += 1
                # 重试前再次复查授权与剩余次数；超出授权次数立即停止。
                next_authorization = _authorize_attempt()
                if next_authorization is None:
                    status = STATUS_UNKNOWN if kind == "timeout" else STATUS_FAILED
                    record = build_record(kind, last_usage, status)
                    return _error_outcome(
                        status_code=503,
                        code=MODEL_RATE_LIMITED_CODE,
                        message="模型服务暂时不可用，授权次数已用尽",
                        retryable=True,
                        request_id=request_id,
                        trace_id=trace_id,
                        record=record,
                    )
                authorization = next_authorization
                _sleep_backoff(attempt, retry_after)
                continue
            if kind == "credential":
                LOGGER.warning("live call stopped: credential or capability rejected")
                record = build_record("credential_invalid", last_usage, STATUS_FAILED)
                return _error_outcome(
                    status_code=502,
                    code=MODEL_CREDENTIAL_INVALID_CODE,
                    message="模型凭据无效或能力不受支持，已停止自动重试",
                    retryable=False,
                    request_id=request_id,
                    trace_id=trace_id,
                    record=record,
                )
            LOGGER.warning("live call failed: non retryable model error")
            record = build_record("call_failed", last_usage, STATUS_FAILED)
            return _error_outcome(
                status_code=502,
                code=MODEL_CALL_FAILED_CODE,
                message="模型调用失败，未产生可用结果",
                retryable=False,
                request_id=request_id,
                trace_id=trace_id,
                record=record,
            )

        finish_reason, content, usage = _response_parts(response)
        last_usage = usage
        if finish_reason != FINISH_REASON_STOP:
            record = build_record(
                finish_reason or "truncated", usage, STATUS_FAILED
            )
            return _error_outcome(
                status_code=502,
                code=OUTPUT_TRUNCATED_CODE,
                message="模型输出被截断，未返回任何结果",
                retryable=False,
                request_id=request_id,
                trace_id=trace_id,
                record=record,
            )

        result = validate_result(parse_model_content(content))
        if result is not None:
            record = build_record(FINISH_REASON_STOP, usage, STATUS_SUCCEEDED)
            mark_verified(capability)
            body = {
                "request_id": request_id,
                "trace_id": trace_id,
                "mode": LIVE_MODE,
                "model": authorization.model,
                "capability": capability,
                "sample_id": sample_id,
                "template_digest": record["template_digest"],
                "status": STATUS_SUCCEEDED,
                "finish_reason": FINISH_REASON_STOP,
                "duration_ms": record["duration_ms"],
                "usage": usage,
                "result": result,
            }
            return ExtractionOutcome(200, body, record, True)

        if corrections >= MAX_FORMAT_CORRECTIONS:
            record = build_record("invalid_structure", usage, STATUS_FAILED)
            return _error_outcome(
                status_code=502,
                code=OUTPUT_INVALID_CODE,
                message="模型输出结构不合格，未返回任何结果",
                retryable=False,
                request_id=request_id,
                trace_id=trace_id,
                record=record,
            )

        corrections += 1
        correction_authorization = _authorize_attempt()
        if correction_authorization is None:
            record = build_record("invalid_structure", usage, STATUS_FAILED)
            return _error_outcome(
                status_code=502,
                code=OUTPUT_INVALID_CODE,
                message="模型输出结构不合格，未返回任何结果",
                retryable=False,
                request_id=request_id,
                trace_id=trace_id,
                record=record,
            )
        authorization = correction_authorization
        prompt = build_correction_prompt(
            build_prompt(template_version, output_contract_version, text)
        )
