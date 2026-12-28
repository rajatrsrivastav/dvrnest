"""HTTP and WebSocket policy for the local UI and optional Tailscale Serve."""
import os
import re

from starlette.requests import HTTPConnection
from starlette.responses import JSONResponse

_LOCAL = re.compile(r"(?:localhost|127\.0\.0\.1|\[::1\])(?::[0-9]{1,5})?")


def remote(conn: HTTPConnection) -> bool:
    return not _LOCAL.fullmatch(conn.headers.get("host", "").lower())


def allowed(conn: HTTPConnection) -> bool:
    if not conn.client or conn.client.host not in {"127.0.0.1", "::1"}:
        return False
    if len(conn.headers.getlist("host")) != 1 or len(conn.headers.getlist("origin")) > 1:
        return False
    host = conn.headers["host"].lower()
    origin = conn.headers.get("origin")
    if remote(conn):
        if not host.endswith(".ts.net") or host != os.getenv("CCTV_TAILSCALE_HOST", "").lower():
            return False
        if conn.url.path.startswith(("/api/setup", "/api/xiaomi")):
            return False
        scheme = "https"
    else:
        scheme = "http"
        if conn.url.path.startswith(("/api/setup", "/api/xiaomi")) and any(k in conn.headers for k in (
            "forwarded", "x-forwarded-for", "x-forwarded-host", "tailscale-user-login"
        )):
            return False
    if conn.headers.get("sec-fetch-site") in {"cross-site", "same-site"}:
        # Allow opening the public shell via a normal link from another app.
        return (conn.scope.get("method") == "GET" and conn.url.path == "/"
                and conn.headers.get("sec-fetch-mode") == "navigate"
                and conn.headers.get("sec-fetch-dest") == "document" and origin is None)
    if origin is not None:
        return origin.lower() == f"{scheme}://{host}"
    return conn.scope.get("method") in {"GET", "HEAD"}


async def protect(request, call_next):
    if not allowed(request):
        return JSONResponse({"detail": "Use the dashboard from its own address."}, status_code=403)
    response = await call_next(request)
    response.headers.update({
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Referrer-Policy": "no-referrer",
        "Content-Security-Policy": (
            "default-src 'self'; base-uri 'none'; frame-ancestors 'none'; object-src 'none'; "
            "form-action 'self'; media-src 'self' blob:; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; connect-src 'self' "
            + ("wss://" if remote(request) else "ws://") + request.headers["host"]
        ),
    })
    return response
