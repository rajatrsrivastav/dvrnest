"""Generate and optionally install per-user restart services for this checkout."""
from __future__ import annotations

import os
import plistlib
import shutil
import subprocess
import sys
from pathlib import Path

from cctv.paths import project_root

LABEL = "local.local-cctv.dashboard"
UNIT = "local-cctv.service"


def _quote(value: str) -> str:
    if any(c in value for c in "\n\r\0"):
        raise ValueError("Invalid service path")
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%") + '"'


def definition(platform: str, root: Path, home: Path) -> tuple[Path, bytes]:
    binary = shutil.which("ffmpeg")
    if not binary:
        raise SystemExit("Install ffmpeg first.")
    env = {"PATH": f"{Path(binary).parent}:/usr/local/bin:/usr/bin:/bin"}
    # Preserve explicit operator choices, never inherit the entire shell environment.
    for name in ("CCTV_DATA", "CCTV_MODELS", "CCTV_VENDOR", "CCTV_TAILSCALE_HOST",
                 "CCTV_DETECTOR", "CCTV_MAX_CHANNELS"):
        if os.environ.get(name):
            env[name] = os.environ[name]
    start = str(root / "start.sh")
    if platform == "darwin":
        path = home / "Library" / "LaunchAgents" / f"{LABEL}.plist"
        return path, plistlib.dumps({
            "Label": LABEL, "ProgramArguments": [start, "--no-browser"],
            "WorkingDirectory": str(root), "EnvironmentVariables": env,
            "RunAtLoad": True, "KeepAlive": {"SuccessfulExit": False},
            "ThrottleInterval": 15, "ProcessType": "Background",
        })
    if platform != "linux":
        raise SystemExit("Autostart is supported on macOS and Linux.")
    path = home / ".config" / "systemd" / "user" / UNIT
    lines = [
        "[Unit]", "Description=DVRNest dashboard", "After=network.target",
        "", "[Service]", "Type=simple", "UMask=0077",
        "WorkingDirectory=" + str(root).replace("%", "%%"),
        "ExecStart=" + _quote(start.replace("$", "$$")) + " --no-browser",
        *["Environment=" + _quote(f"{k}={v}") for k, v in env.items()],
        "Restart=on-failure", "RestartSec=15", "TimeoutStopSec=60",
        "", "[Install]", "WantedBy=default.target", "",
    ]
    return path, "\n".join(lines).encode()


def service(action: str) -> None:
    path, content = definition(sys.platform, project_root(), Path.home())
    if action == "show":
        print(content.decode())
        return
    mac = sys.platform == "darwin"
    domain = f"gui/{os.getuid()}"
    if path.is_symlink():
        raise SystemExit("Refusing to overwrite a service symlink.")
    if action == "remove":
        if path.exists():
            if mac:
                subprocess.run(["launchctl", "bootout", domain, str(path)], check=True)
            else:
                subprocess.run(["systemctl", "--user", "disable", "--now", UNIT], check=True)
            path.unlink()
            if not mac:
                subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and path.read_bytes() != content:
        raise SystemExit(f"Existing service differs. Review and remove it first: {path}")
    path.write_bytes(content)
    if mac:
        subprocess.run(["launchctl", "bootstrap", domain, str(path)], check=True)
    else:
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
        subprocess.run(["systemctl", "--user", "enable", "--now", UNIT], check=True)
    print(f"Enabled {path}")
