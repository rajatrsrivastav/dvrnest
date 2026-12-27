import os
from pathlib import Path

import pytest


@pytest.fixture()
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("CCTV_DATA", str(tmp_path / "data"))
    monkeypatch.setenv("CCTV_VENDOR", str(tmp_path / "vendor"))
    Path(os.environ["CCTV_DATA"]).mkdir(parents=True, exist_ok=True)
    from cctv import db, recording

    db.init_db()
    recording.init_db()
    return Path(os.environ["CCTV_DATA"])
