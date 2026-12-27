"""Filesystem locations. Runtime data stays outside the source tree."""

from __future__ import annotations

import os
import sys
from pathlib import Path


def project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def data_dir() -> Path:
    override = os.environ.get("CCTV_DATA")
    if override:
        path = Path(override).expanduser()
    elif sys.platform == "darwin":
        path = Path.home() / "Library" / "Application Support" / "LocalCCTV"
    else:
        path = Path.home() / ".local" / "share" / "local-cctv"
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def vendor_dir() -> Path:
    override = os.environ.get("CCTV_VENDOR")
    path = Path(override).expanduser() if override else project_root() / "vendor"
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def default_data_dir() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "LocalCCTV"
    return Path.home() / ".local" / "share" / "local-cctv"


def models_dir() -> Path:
    override = os.environ.get("CCTV_MODELS")
    path = Path(override).expanduser() if override else data_dir() / "models"
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def model_search_dirs() -> list[Path]:
    dirs = [models_dir()]
    fallback = default_data_dir() / "models"
    if fallback not in dirs:
        dirs.append(fallback)
    project_models = project_root() / "models"
    if project_models not in dirs:
        dirs.append(project_models)
    return dirs


def snapshots_dir() -> Path:
    path = data_dir() / "snapshots"
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def clips_dir() -> Path:
    path = data_dir() / "clips"
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def db_path() -> Path:
    return data_dir() / "cctv.sqlite3"


def go2rtc_bin() -> Path:
    name = "go2rtc.exe" if sys.platform == "win32" else "go2rtc"
    return vendor_dir() / name


def go2rtc_config_path() -> Path:
    return data_dir() / "go2rtc.yaml"
