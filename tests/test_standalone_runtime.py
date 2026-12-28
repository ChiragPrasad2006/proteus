"""Offline checks for the source and frozen launcher entry points."""

import multiprocessing
import os
import sys
from pathlib import Path
from types import ModuleType
from unittest.mock import Mock

import pytest
import uvicorn

import launcher
from mcp_server import proteus_mcp
from mcp_server.version import VERSION


def test_version_matches_release_and_mcp():
    release = (Path(__file__).resolve().parents[1] / "VERSION").read_text(encoding="utf-8")
    assert VERSION == release.strip()
    assert proteus_mcp.mcp.version == VERSION


@pytest.mark.parametrize("portable", [False, True])
def test_backend_uses_writable_data_and_runs_in_process(tmp_path, monkeypatch, portable):
    install = tmp_path / "Program Files" / "Proteus"
    install.mkdir(parents=True)
    local = tmp_path / "AppData" / "Local"
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    monkeypatch.setattr(launcher, "APP_ROOT", install)
    monkeypatch.setattr(launcher, "FROZEN", True)
    monkeypatch.setattr(sys, "argv", ["Proteus.exe", "--backend"])
    if portable:
        (install / "portable.flag").touch()
    expected = (install if portable else local / "Proteus") / "local_user_data"

    backend = ModuleType("backend.main")
    backend.app = object()
    monkeypatch.setitem(sys.modules, "backend.main", backend)
    run = Mock()
    monkeypatch.setattr(uvicorn, "run", run)
    monkeypatch.setattr(os, "environ", os.environ.copy())
    assert launcher.main() == 0
    run.assert_called_once_with(backend.app, host="127.0.0.1", port=8000)
    assert expected.is_dir()
    assert os.environ["EMAIL_WRITER_LOCAL_DATA_DIR"] == str(expected)
    assert os.environ["EMAIL_WRITER_LANCEDB_DIR"] == str(expected / "lancedb")
    assert os.environ["HF_HOME"] == str(expected / "huggingface")


def test_mcp_takes_priority_after_freeze_support(monkeypatch, capsys):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "argv", ["Proteus.exe", "--backend", "--mcp"])
    calls = []
    monkeypatch.setattr(multiprocessing, "freeze_support", lambda: calls.append("freeze"))
    monkeypatch.setattr(proteus_mcp, "main", lambda: calls.append("mcp"))
    monkeypatch.setattr(launcher, "setup_environment", Mock(side_effect=AssertionError))
    assert launcher.main() == 0
    assert calls == ["freeze", "mcp"]
    assert capsys.readouterr().out == ""


def test_frozen_gui_spawns_itself(monkeypatch, tmp_path):
    monkeypatch.setattr(launcher, "FROZEN", True)
    monkeypatch.setattr(launcher, "APP_ROOT", tmp_path)
    monkeypatch.setattr(launcher, "backend_process", None)
    spawn = Mock()
    monkeypatch.setattr(launcher, "run_cmd", spawn)
    monkeypatch.setattr(launcher, "wait_for_url", Mock(return_value=(True, {"status": "ok"})))
    assert launcher.start_backend()
    spawn.assert_called_once_with([sys.executable, "--backend"], cwd=tmp_path)
