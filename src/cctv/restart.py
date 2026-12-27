"""Retire only the original, relocated dashboard before a development launch."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import socket
import subprocess

import psutil

from cctv.paths import go2rtc_bin, project_root


def legacy_process(proc: psutil.Process) -> bool:
    args = proc.cmdline()
    return (proc.uids().real == os.getuid() and Path(proc.cwd()) == project_root()
            and len(args) >= 3 and Path(args[1]).name == "cctv"
            and args[2:] in (["start"], ["start", "--no-browser"]))


def prepare() -> None:
    from cctv.app import WEB_DIR

    if (not (WEB_DIR / "index.html").is_file() or not os.access(go2rtc_bin(), os.X_OK)
            or not all(map(shutil.which, ("ffmpeg", "ffprobe", "lsof")))):
        raise SystemExit("Missing dashboard files or dependencies. Run ./setup.sh first.")
    # Don't interrupt the existing service unless we can actually host a replacement.
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        probe.listen()
    listeners = subprocess.run(
        ["lsof", "-nP", "-t", "-iTCP:8787", "-sTCP:LISTEN"], capture_output=True, text=True,
    ).stdout.split()
    if not listeners:
        return
    if len(listeners) != 1 or not listeners[0].isdigit():
        raise SystemExit("Port 8787 is in use. Close the current dashboard before restarting.")
    try:
        old = psutil.Process(int(listeners[0]))
        if not legacy_process(old):
            raise SystemExit("A different process is listening on 8787. It was left running.")
        print("Stopping the previous DVRNest server. Close old live-view tabs if needed.", flush=True)
        old.terminate()
        old.wait(timeout=45)
    except psutil.NoSuchProcess:
        return
    except psutil.TimeoutExpired:
        raise SystemExit("Still shutting down. Close old video tabs and retry when it exits.") from None


if __name__ == "__main__":
    prepare()
