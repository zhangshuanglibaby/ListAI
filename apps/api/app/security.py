"""凭据校验与会话令牌的纯函数工具。

- 密码校验：PBKDF2-HMAC-SHA256，迭代 600000，摘要为十六进制小写
  （hashlib.pbkdf2_hmac 直接返回 bytes，须用 .hex() 取十六进制，不能用 .hexdigest()）；
- 会话令牌：只在客户端 Cookie 中出现，服务端只保存 SHA-256 摘要；
- CSRF 令牌：由会话摘要经 HMAC-SHA256 派生，服务端不保存原始令牌，
  同一会话在重启后仍可校验。
"""

from __future__ import annotations

import hashlib
import hmac
import secrets

PBKDF2_HASH_NAME = "sha256"
PBKDF2_ITERATIONS = 600_000
DIGEST_HASH_NAME = "sha256"
TOKEN_BYTES = 32
SALT_BYTES = 16
CSRF_DOMAIN = b"listai-csrf-v1"


def generate_token() -> str:
    """生成一次性会话令牌（仅用于下发 Cookie，不落库）。"""
    return secrets.token_urlsafe(TOKEN_BYTES)


def generate_salt() -> str:
    """生成本地凭据工具使用的随机盐。"""
    return secrets.token_hex(SALT_BYTES)


def digest_token(token: str) -> str:
    """会话令牌的 SHA-256 摘要（十六进制小写），服务端只保存该值。"""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def constant_time_equals(provided: str, expected: str) -> bool:
    """常量时间比较两个字符串，避免通过响应时间区分账号状态。"""
    if not isinstance(provided, str) or not isinstance(expected, str):
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


def _salt_candidates(salt: str) -> list[bytes]:
    """盐的候选字节表示。

    注入的盐既可能按原样字符串使用，也可能按十六进制解码后使用；
    两种表示都参与比对，且全部计算完成后再比较，避免时序差异。
    """
    raw = (salt or "").encode("utf-8")
    candidates = [raw]
    try:
        decoded = bytes.fromhex(salt or "")
    except ValueError:
        decoded = b""
    if decoded and decoded != raw:
        candidates.append(decoded)
    return candidates


def _derive_candidates(password: str, salt: str) -> list[str]:
    secret = (password or "").encode("utf-8")
    return [
        hashlib.pbkdf2_hmac(
            PBKDF2_HASH_NAME, secret, candidate, PBKDF2_ITERATIONS
        ).hex()
        for candidate in _salt_candidates(salt)
    ]


def derive_password_hash(
    password: str, salt: str, iterations: int = PBKDF2_ITERATIONS
) -> str:
    """按原样盐字节派生密码散列（十六进制小写）。"""
    return hashlib.pbkdf2_hmac(
        PBKDF2_HASH_NAME,
        (password or "").encode("utf-8"),
        (salt or "").encode("utf-8"),
        iterations,
    ).hex()


def verify_password(password: str, salt: str, expected_hash: str) -> bool:
    """校验密码；散列格式非法时同样完成派生后返回 False。"""
    expected = (expected_hash or "").strip().lower()
    matched = False
    for derived in _derive_candidates(password, salt):
        matched = constant_time_equals(derived, expected) or matched
    return matched


def burn_password_check(password: str) -> None:
    """无法比对时执行一次等价开销的派生，避免时序差异暴露账号状态。"""
    hashlib.pbkdf2_hmac(
        PBKDF2_HASH_NAME,
        (password or "").encode("utf-8"),
        b"listai-timing-guard",
        PBKDF2_ITERATIONS,
    )


def derive_csrf_key(material: str) -> bytes:
    """由服务端注入的凭据材料派生 CSRF 密钥。"""
    return hashlib.sha256(f"listai-csrf-key:{material}".encode("utf-8")).digest()


def csrf_token_for(token_digest: str, key: bytes) -> str:
    """按会话摘要派生 CSRF 令牌；令牌与该会话一一绑定。"""
    message = CSRF_DOMAIN + b":" + (token_digest or "").encode("utf-8")
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def csrf_tokens_match(provided: str, expected: str) -> bool:
    """常量时间比较请求头中的 CSRF 令牌。"""
    if not isinstance(provided, str) or not isinstance(expected, str):
        return False
    return hmac.compare_digest(
        provided.strip().encode("utf-8"), expected.encode("utf-8")
    )
