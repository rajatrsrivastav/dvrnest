"""Logging helpers that strip secrets from messages."""

from __future__ import annotations

import logging
import re
from urllib.parse import quote, unquote

_USERINFO = re.compile(r"(rtsp[s]?://)([^/@\s]+)@", re.IGNORECASE)
_PASSWORD_KEYS = re.compile(
    r"(password|passwd|pwd|secret|token|authorization|otp|verify|captcha)\s*[:=]\s*\S+",
    re.IGNORECASE,
)


def redact(text: str, extra_secrets: list[str] | None = None) -> str:
    if not text:
        return text
    text = re.sub(r"xiaomi://\S+", "[Xiaomi camera]", text, flags=re.I)
    redacted = _USERINFO.sub(r"\1***@", text)
    redacted = _PASSWORD_KEYS.sub(lambda m: m.group(0).split(m.group(1))[0] + m.group(1) + "=***", redacted)
    for secret in extra_secrets or []:
        if secret:
            redacted = redacted.replace(secret, "***")
            encoded = quote(secret, safe="")
            if encoded != secret:
                redacted = redacted.replace(encoded, "***")
            decoded = unquote(secret)
            if decoded != secret:
                redacted = redacted.replace(decoded, "***")
    return redacted


class RedactingFilter(logging.Filter):
    def __init__(self, secrets_provider=None):
        super().__init__()
        self._secrets_provider = secrets_provider

    def filter(self, record: logging.LogRecord) -> bool:
        extras: list[str] = []
        if self._secrets_provider:
            try:
                value = self._secrets_provider()
                if value:
                    extras.append(value)
            except Exception:
                pass
        if isinstance(record.msg, str):
            record.msg = redact(record.msg, extras)
        if record.args:
            if isinstance(record.args, dict):
                record.args = {
                    k: redact(v, extras) if isinstance(v, str) else v
                    for k, v in record.args.items()
                }
            else:
                record.args = tuple(
                    redact(a, extras) if isinstance(a, str) else a for a in record.args
                )
        return True


def configure_logging(secrets_provider=None) -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    handler.addFilter(RedactingFilter(secrets_provider))
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
    for name in ("httpx", "httpcore", "websockets"):
        logging.getLogger(name).setLevel(logging.WARNING)


def run_worker(server, sockets) -> None:
    """Spawned reload workers need the same log filters as the parent."""
    configure_logging()
    server.run(sockets=sockets)
