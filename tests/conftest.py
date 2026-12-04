import importlib

import pytest


@pytest.fixture()
def app_env(tmp_path, monkeypatch):
    """Fresh data dir + reloaded config so each test gets an empty database."""
    monkeypatch.setenv("TRIAGE_DATA_DIR", str(tmp_path / "data"))
    slicer = tmp_path / "slicer"
    slicer.mkdir()
    monkeypatch.setenv("TRIAGE_SLICER_PROFILE_DIRS", str(slicer))
    from app import config
    importlib.reload(config)
    from app import db
    db.init()
    return {"slicer_dir": slicer}
