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


def _keychain(value: str | None = None, *, delete: bool = False) -> str | None:
    """Use native Security.framework for compatibility with existing Keychain items."""
    security = ct.CDLL("/System/Library/Frameworks/Security.framework/Security")
    cf = ct.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
    length, data, item = ct.c_uint32(), ct.c_void_p(), ct.c_void_p()
    key = (None, len(_SERVICE), _SERVICE, len(_ACCOUNT), _ACCOUNT)
    status = security.SecKeychainFindGenericPassword(
        *key, ct.byref(length), ct.byref(data), ct.byref(item)
    )
    try:
        if delete:
            if status == 0:
                security.SecKeychainItemDelete(item)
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
    with _LOCK:
        path = data_dir() / "dvr.password"
        if _macos() and _keychain(password):
            path.unlink(missing_ok=True)
            return "keychain"
        _atomic(path, _cipher().encrypt(password.encode()))
        return "encrypted-file"


def load_dvr_password() -> str | None:
    with _LOCK:
        path = data_dir() / "dvr.password"
        if path.exists():
            try:
                return _cipher().decrypt(path.read_bytes()).decode()
            except (InvalidToken, ValueError):
                # Keep Settings usable so the operator can supply the device login again.
                return None
        return _keychain() if _macos() else None


def clear_dvr_password() -> None:
    with _LOCK:
        if _macos():
            _keychain(delete=True)
        (data_dir() / "dvr.password").unlink(missing_ok=True)


def password_backend() -> str:
    if (data_dir() / "dvr.password").exists():
        return "encrypted-file"
    return "keychain" if _macos() and load_dvr_password() else "none"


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
