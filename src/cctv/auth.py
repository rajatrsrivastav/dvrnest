"""Local dashboard login. Independent of the DVR credentials."""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import time
from dataclasses import dataclass

SESSION_COOKIE = "cctv_session"
SESSION_TTL_SECONDS = 60 * 60 * 24 * 14
MAX_FAILURES = 5
LOCKOUT_SECONDS = 30


def hash_password(password: str, salt: bytes | None = None) -> str:
    if not password:
        raise ValueError("Password is required")
    salt = salt or os.urandom(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return f"scrypt${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, salt_hex, digest_hex = stored.split("$", 2)
    except ValueError:
        return False
    if scheme != "scrypt":
        return False
    salt = bytes.fromhex(salt_hex)
    expected = bytes.fromhex(digest_hex)
    actual = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return hmac.compare_digest(actual, expected)


def new_session_token() -> str:
    return secrets.token_urlsafe(32)


@dataclass
class LoginGuard:
    failures: int = 0
    locked_until: float = 0.0

    def check(self) -> str | None:
        now = time.time()
        if now < self.locked_until:
            wait = int(self.locked_until - now) + 1
            return f"Too many failed attempts. Try again in {wait}s."
        return None

    def success(self) -> None:
        self.failures = 0
        self.locked_until = 0.0

    def failure(self) -> None:
        self.failures += 1
        if self.failures >= MAX_FAILURES:
            self.locked_until = time.time() + LOCKOUT_SECONDS
            self.failures = 0
