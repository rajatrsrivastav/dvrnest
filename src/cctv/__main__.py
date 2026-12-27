"""CLI: setup and start."""

from __future__ import annotations

import argparse
import sys
import threading
import time
from http.client import HTTPConnection, HTTPException
import webbrowser
from pathlib import Path

from cctv.logutil import configure_logging


def _open_when_ready(host: str, port: int, url: str) -> None:
    # A bound socket is not yet accepting connections during application startup.
    for _ in range(100):
        conn = HTTPConnection(host, port, timeout=1)
        try:
            conn.request("GET", "/")
            if conn.getresponse().status == 200:
                webbrowser.open(url)
                return
        except (OSError, HTTPException, webbrowser.Error):
            pass
        finally:
            conn.close()
        time.sleep(0.25)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="cctv", description="DVRNest dashboard")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("setup", help="Download go2rtc and detection models")
    autostart = sub.add_parser("service", help="Manage the user autostart service")
    autostart.add_argument("action", choices=["show", "install", "remove"])
    start = sub.add_parser("start", help="Start the dashboard")
    start.add_argument("--host", default="127.0.0.1")
    start.add_argument("--port", type=int, default=8787)
    start.add_argument("--no-browser", action="store_true")
    start.add_argument("--reload", action="store_true",
                       help="Restart on Python source changes during local testing")
    args = parser.parse_args(argv)

    configure_logging()
    command = args.command or "start"
    if command == "service":
        from cctv.service import service

        service(args.action)
        return
    if command == "setup":
        from cctv.setup_cmd import run_setup

        run_setup()
        return

    host = getattr(args, "host", None) or "127.0.0.1"
    port = getattr(args, "port", None) or 8787
    if host not in {"127.0.0.1", "localhost", "::1"}:
        parser.error("Use localhost. For private HTTPS access, configure Tailscale Serve.")

    import uvicorn

    reload = getattr(args, "reload", False)
    config = uvicorn.Config("cctv.app:app", host=host, port=port, log_level="info",
                            proxy_headers=False, access_log=False, log_config=None,
                            reload=reload, reload_delay=1.0,
                            reload_dirs=[str(Path(__file__).resolve().parent)] if reload else None,
                            ws_max_size=65536, timeout_graceful_shutdown=5)
    # Claim the port before starting any camera process or touching the database.
    with config.bind_socket() as listener:
        listener.set_inheritable(False)
        address = "[::1]" if host == "::1" else host
        url = f"http://{address}:{listener.getsockname()[1]}"
        print(f"DVRNest dashboard: {url}")
        if not getattr(args, "no_browser", False) and sys.stdout.isatty():
            threading.Thread(target=_open_when_ready, args=(host, listener.getsockname()[1], url),
                             daemon=True).start()
        server = uvicorn.Server(config)
        if reload:
            from uvicorn.supervisors import ChangeReload
            from functools import partial
            from cctv.logutil import run_worker

            # Retain the bound socket while the old worker drains all camera readers.
            ChangeReload(config, target=partial(run_worker, server), sockets=[listener]).run()
            return
        server.run(sockets=[listener])
        if not server.started:
            raise SystemExit(1)


if __name__ == "__main__":
    main()
