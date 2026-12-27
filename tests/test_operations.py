import io
import os
import plistlib
import tarfile
from pathlib import Path

import pytest

from cctv import service, setup_cmd
from cctv.__main__ import main


@pytest.mark.parametrize("name", ["go2rtc", "go2rtc_darwin_arm64"])
def test_mac_archive_with_platform_binary(data_dir, monkeypatch, name):
    vendor = setup_cmd.vendor_dir()
    archive = vendor / "go2rtc_darwin_arm64.tar.gz"
    monkeypatch.setattr(setup_cmd, "go2rtc_asset", lambda: "https://example.invalid/" + archive.name)
    with tarfile.open(archive, "w:gz") as tar:
        for member in (name, "../unexpected"):
            info = tarfile.TarInfo(member)
            info.size = 3
            tar.addfile(info, io.BytesIO(b"bin"))
    exe = setup_cmd.install_go2rtc()
    assert exe.read_bytes() == b"bin" and os.access(exe, os.X_OK)
    assert not (vendor.parent / "unexpected").exists()


def test_service_definitions(tmp_path, monkeypatch):
    monkeypatch.setattr(service.shutil, "which", lambda name: "/usr/local/bin/ffmpeg")
    monkeypatch.setenv("TELEGRAM_TOKEN", "never-copy-this")
    root = tmp_path / "Project With Spaces"
    path, content = service.definition("darwin", root, tmp_path)
    config = plistlib.loads(content)
    assert config["ProgramArguments"] == [str(root / "start.sh"), "--no-browser"]
    assert config["KeepAlive"]["SuccessfulExit"] is False
    assert b"never-copy-this" not in content
    path, content = service.definition("linux", root, tmp_path)
    assert b"Restart=on-failure" in content
    assert b"never-copy-this" not in content
    assert f'ExecStart="{root}/start.sh" --no-browser' in content.decode()


def test_no_public_bind():
    with pytest.raises(SystemExit) as error:
        main(["start", "--host", "0.0.0.0"])
    assert error.value.code == 2


def test_reload_reserves_port_and_only_watches_app(monkeypatch):
    import uvicorn
    from unittest.mock import MagicMock

    listener = MagicMock()
    listener.getsockname.return_value = ("127.0.0.1", 8787)
    monkeypatch.setattr(uvicorn.Config, "bind_socket", lambda config: listener)
    supervisor = MagicMock()
    monkeypatch.setattr("uvicorn.supervisors.ChangeReload", supervisor)
    monkeypatch.setattr("cctv.__main__.configure_logging", lambda: None)
    main(["start", "--reload", "--no-browser"])
    config = supervisor.call_args.args[0]
    assert config.reload_dirs == [Path(setup_cmd.__file__).parent]
    assert config.host == "127.0.0.1" and not config.proxy_headers and not config.access_log
    assert supervisor.call_args.kwargs["sockets"] == [listener.__enter__.return_value]
    supervisor.return_value.run.assert_called_once()


def test_launcher_checks_identity_and_drains_one_server(monkeypatch):
    from unittest.mock import MagicMock
    from cctv import restart

    proc = MagicMock()
    proc.uids.return_value.real = os.getuid()
    proc.cwd.return_value = str(restart.project_root())
    proc.cmdline.return_value = ["python", "/old/path/.venv/bin/cctv", "start", "--no-browser"]
    monkeypatch.setattr(restart, "go2rtc_bin", lambda: Path("/bin/sh"))
    monkeypatch.setattr(restart.shutil, "which", lambda name: "/bin/" + name)
    listener = MagicMock()
    monkeypatch.setattr(restart.socket, "socket", lambda: listener)
    monkeypatch.setattr(restart.subprocess, "run", lambda *a, **kw: MagicMock(stdout="100\n"))
    monkeypatch.setattr(restart.psutil, "Process", lambda pid: proc)
    listener.__enter__.return_value.bind.side_effect = PermissionError
    with pytest.raises(PermissionError):
        restart.prepare()
    proc.terminate.assert_not_called()
    listener.__enter__.return_value.bind.side_effect = None
    proc.cwd.return_value = "/some/other/project"
    with pytest.raises(SystemExit):
        restart.prepare()
    proc.terminate.assert_not_called()
    proc.cwd.return_value = str(restart.project_root())
    restart.prepare()
    proc.terminate.assert_called_once()
    proc.wait.assert_called_once_with(timeout=45)


def test_open_only_when_ready(monkeypatch):
    from unittest.mock import MagicMock
    from cctv import __main__ as cli

    http = MagicMock()
    http.getresponse.side_effect = [ConnectionRefusedError(), MagicMock(status=500), MagicMock(status=200)]
    browser = MagicMock()
    monkeypatch.setattr(cli, "HTTPConnection", lambda *a, **kw: http)
    monkeypatch.setattr(cli.time, "sleep", lambda _: None)
    monkeypatch.setattr(cli.webbrowser, "open", browser)
    cli._open_when_ready("127.0.0.1", 8787, "http://127.0.0.1:8787")
    assert http.close.call_count == 3
    browser.assert_called_once_with("http://127.0.0.1:8787")
