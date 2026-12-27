"""Download go2rtc and detection models for this machine."""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
import tempfile
import sys
import tarfile
from pathlib import Path

import httpx

from cctv.paths import go2rtc_bin, models_dir, vendor_dir

GO2RTC_VERSION = "v1.11.0"
YOLO_BASE = "https://github.com/ultralytics/assets/releases/download/v8.3.0"


def go2rtc_asset() -> str:
    system = platform.system().lower()
    machine = platform.machine().lower()
    arm = machine in {"arm64", "aarch64"}
    if system == "darwin" and arm:
        return f"https://github.com/AlexxIT/go2rtc/releases/download/{GO2RTC_VERSION}/go2rtc_darwin_arm64.tar.gz"
    if system == "darwin":
        return f"https://github.com/AlexxIT/go2rtc/releases/download/{GO2RTC_VERSION}/go2rtc_darwin_amd64.tar.gz"
    if system == "linux" and arm:
        return f"https://github.com/AlexxIT/go2rtc/releases/download/{GO2RTC_VERSION}/go2rtc_linux_arm64"
    if system == "linux":
        return f"https://github.com/AlexxIT/go2rtc/releases/download/{GO2RTC_VERSION}/go2rtc_linux_amd64"
    raise RuntimeError(f"Unsupported platform: {system} {machine}")


def _download(url: str, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    print(f"Downloading {url}")
    with httpx.stream("GET", url, follow_redirects=True, timeout=120.0) as response:
        response.raise_for_status()
        with tempfile.NamedTemporaryFile(dir=dest.parent, delete=False) as handle:
            temp = Path(handle.name)
            try:
                for chunk in response.iter_bytes():
                    handle.write(chunk)
                handle.flush()
                temp.replace(dest)
            finally:
                temp.unlink(missing_ok=True)


def install_go2rtc() -> Path:
    target = go2rtc_bin()
    if target.exists() and os.access(target, os.X_OK):
        print(f"go2rtc already present: {target}")
        return target
    url = go2rtc_asset()
    with tempfile.TemporaryDirectory(dir=vendor_dir()) as tmp:
        archive = Path(tmp) / Path(url).name
        cached = vendor_dir() / archive.name
        if cached.is_file() and not cached.is_symlink():
            shutil.copyfile(cached, archive)
        else:
            _download(url, archive)
        if archive.name.endswith(".tar.gz"):
            binary = archive.with_suffix("").with_suffix("")
            with tarfile.open(archive, "r:gz") as tar:
                members = [m for m in tar if m.isfile() and Path(m.name).name in {target.name, binary.name}]
                if len(members) != 1 or not 0 < members[0].size <= 100 * 1024**2:
                    raise RuntimeError("Unexpected go2rtc archive contents")
                # Only copy the selected regular file. Ignore archive paths and links.
                with tar.extractfile(members[0]) as source, binary.open("wb") as out:
                    shutil.copyfileobj(source, out)
        else:
            binary = archive
        binary.chmod(0o755)
        binary.replace(target)
    print(f"Installed go2rtc at {target}")
    return target


def install_models() -> None:
    root = models_dir()
    for name in ("yolo11n.pt", "yolo11s.pt"):
        dest = root / name
        if dest.exists() and dest.stat().st_size > 1_000_000:
            print(f"Model already present: {dest}")
            continue
        _download(f"{YOLO_BASE}/{name}", dest)
        print(f"Saved {dest}")
    if sys.platform == "darwin" and any(not (root / f"yolo11{n}.mlpackage").exists() for n in "ns"):
        # Conversion loads native libraries. Its failure must not prevent live view.
        try:
            result = subprocess.run([sys.executable, "-m", "cctv.setup_cmd"], timeout=600)
            if result.returncode:
                print("Core ML export unavailable. Detection will try MPS or CPU.")
        except subprocess.TimeoutExpired:
            print("Core ML export timed out. Detection will try MPS or CPU.")


def export_coreml() -> None:
    try:
        from ultralytics import YOLO
    except Exception as exc:
        print(f"Skipping Core ML export: {exc}")
        return
    root = models_dir()
    for name in ("yolo11n", "yolo11s"):
        package = root / f"{name}.mlpackage"
        weights = root / f"{name}.pt"
        if package.exists() or not weights.exists():
            continue
        print(f"Exporting {name} to Core ML for the Neural Engine...")
        try:
            exported = YOLO(str(weights)).export(format="coreml", nms=True, imgsz=640)
            exported_path = Path(str(exported))
            if exported_path.exists() and exported_path != package:
                if package.exists():
                    shutil.rmtree(package)
                exported_path.rename(package)
            print(f"Core ML model ready: {package}")
        except Exception as exc:
            print(f"Core ML export failed for {name}: {exc}")
            print("The app will use MPS or CPU instead.")


def run_setup() -> None:
    if not all(map(shutil.which, ("ffmpeg", "ffprobe"))):
        raise SystemExit("ffmpeg is required. On a Mac: brew install ffmpeg")
    install_go2rtc()
    if not os.environ.get("CCTV_DETECTOR"):
        install_models()
    print("Setup finished.")


if __name__ == "__main__":
    os.environ["YOLO_AUTOINSTALL"] = "false"
    os.environ["YOLO_OFFLINE"] = "true"
    export_coreml()
