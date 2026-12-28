"""生成 admin 登录凭据的环境变量（仅本地命令行使用，不注册 HTTP 路由）。

用法：python -m app.credentials [--username admin]
密码从终端交互读取，不经过命令行参数，也不会写入仓库。
"""

from __future__ import annotations

import argparse
import getpass
import sys

from .security import PBKDF2_ITERATIONS, derive_password_hash, generate_salt


def build_exports(username: str, password: str, salt: str | None = None) -> dict[str, str]:
    chosen_salt = salt or generate_salt()
    return {
        "LISTAI_ADMIN_USERNAME": username,
        "LISTAI_ADMIN_PASSWORD_SALT": chosen_salt,
        "LISTAI_ADMIN_PASSWORD_HASH": derive_password_hash(password, chosen_salt),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="生成 ListAI admin 登录凭据的环境变量")
    parser.add_argument("--username", default="admin")
    parser.add_argument("--salt", default="")
    args = parser.parse_args(argv)

    password = getpass.getpass("admin 密码: ")
    confirm = getpass.getpass("再次输入以确认: ")
    if not password or password != confirm:
        print("两次输入不一致或为空，未生成凭据", file=sys.stderr)
        return 1

    for key, value in build_exports(args.username, password, args.salt or None).items():
        print(f"export {key}={value}")
    print(
        f"# PBKDF2-HMAC-SHA256，迭代 {PBKDF2_ITERATIONS}，十六进制小写",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
