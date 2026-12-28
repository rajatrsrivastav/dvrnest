"""Private, per-data-directory secrets. Keep credentials out of process arguments."""
from __future__ import annotations

import ctypes as ct
import json
import os
import sys
import tempfile
from pathlib import Path
from threading import RLock

from cryptography.fernet import Fernet, InvalidToken

from cctv.paths import data_dir

_LOCK = RLock()
_SERVICE = b"local-cctv"
_ACCOUNT = b"dvr-password"
# Settings must stay available even when a Keychain prompt was declined.
# Remember only whether the last explicit read or write succeeded.
_keychain_available = False


def _atomic(path: Path, content: bytes) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        temp = Path(out.name)
        try:
            out.write(content)
            out.flush()
            os.fsync(out.fileno())
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


def _cipher() -> Fernet:
    key = data_dir() / "secret.key"
    if not key.exists():
        _atomic(key, Fernet.generate_key())
    return Fernet(key.read_bytes())


def _macos() -> bool:
    # A test or another installation must never modify the default user's Keychain.
    return sys.platform == "darwin" and not os.environ.get("CCTV_DATA")


def _keychain(value: str | None = None, *, delete: bool = False, account: bytes = _ACCOUNT) -> str | None:
    """Use native Security.framework for compatibility with existing Keychain items."""
    security = ct.CDLL("/System/Library/Frameworks/Security.framework/Security")
    cf = ct.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
    length, data, item = ct.c_uint32(), ct.c_void_p(), ct.c_void_p()
    key = (None, len(_SERVICE), _SERVICE, len(account), account)
    status = security.SecKeychainFindGenericPassword(
        *key, ct.byref(length), ct.byref(data), ct.byref(item)
    )
    try:
        if delete:
            if status == 0:
                status = security.SecKeychainItemDelete(item)
            if status not in (0, -25300):
                raise RuntimeError("Keychain deletion failed")
            return None
        if value is None:
            if status == 0:
                return ct.string_at(data, length.value).decode()
            return None
        raw = value.encode()
        if status == 0:
            status = security.SecKeychainItemModifyAttributesAndData(item, None, len(raw), raw)
        elif status == -25300:  # errSecItemNotFound
            status = security.SecKeychainAddGenericPassword(*key, len(raw), raw, None)
        return value if status == 0 else None
    finally:
        if data:
            security.SecKeychainItemFreeContent(None, data)
        if item:
            cf.CFRelease(item)


def store_dvr_password(password: str) -> str:
    global _keychain_available
    with _LOCK:
        path = data_dir() / "dvr.password"
        if _macos() and _keychain(password):
            _keychain_available = True
            path.unlink(missing_ok=True)
            return "keychain"
        _atomic(path, _cipher().encrypt(password.encode()))
        return "encrypted-file"


def load_dvr_password() -> str | None:
    global _keychain_available
    with _LOCK:
        path = data_dir() / "dvr.password"
        if path.exists():
            try:
                return _cipher().decrypt(path.read_bytes()).decode()
            except (InvalidToken, ValueError):
                # Keep Settings usable so the operator can supply the device login again.
                return None
        password = _keychain() if _macos() else None
        _keychain_available = bool(password)
        return password


def clear_dvr_password() -> None:
    global _keychain_available
    with _LOCK:
        _keychain_available = False
        if _macos():
            _keychain(delete=True)
        (data_dir() / "dvr.password").unlink(missing_ok=True)


def password_backend() -> str:
    if (data_dir() / "dvr.password").exists():
        return "encrypted-file" if load_dvr_password() else "none"
    return "keychain" if _macos() and _keychain_available else "none"


def load_notification_secrets() -> dict[str, str]:
    with _LOCK:
        path = data_dir() / "notifications.enc"
        if not path.exists():
            return {}
        return json.loads(_cipher().decrypt(path.read_bytes()))


def save_notification_secrets(values: dict[str, str]) -> None:
    with _LOCK:
        secrets = load_notification_secrets()
        for name in ("webhook_url", "telegram_token"):
            if name in values:
                secrets[name] = values[name]
        _atomic(data_dir() / "notifications.enc", _cipher().encrypt(json.dumps(secrets).encode()))


def xiaomi_token(uid: str, value: str | None = None, *, delete=False) -> str | None:
    """One Keychain item per UID, with the existing encrypted backend elsewhere."""
    if not uid.isascii() or not uid.isdigit():
        raise ValueError("Invalid account")
    with _LOCK:
        if _macos():
            result = _keychain(value, delete=delete, account=f"xiaomi-{uid}".encode())
            if value and not result:
                raise RuntimeError("Keychain unavailable")
            return result
        path = data_dir() / f"xiaomi-{uid}.enc"
        if delete:
            path.unlink(missing_ok=True)
            return None
        if value:
            _atomic(path, _cipher().encrypt(value.encode()))
        if path.exists():
            try:
                return _cipher().decrypt(path.read_bytes()).decode()
            except InvalidToken:
                return None
        return None
