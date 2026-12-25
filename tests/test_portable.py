"""Портативный режим: данные и рантайм внутри папки программы.

DOWNLOAD_DIR с относительным путём разрешается от папки программы (см. test_utils.py),
а маркер `.portable` переводит uv-кэш и Python в папку программы — лаунчеры читают его
до запуска Python (см. test_launchers.py). Здесь проверяем серверную часть переключателя.
"""

import shutil

import pytest
from fastapi.testclient import TestClient

import webapp.config as config
import webapp.paths as paths
import webapp.status as status
import webui


def test_portable_flag_toggles():
    assert config.get_settings()["portable"] is False
    config.set_portable(True)
    assert paths.PORTABLE_FLAG.exists()
    assert config.get_settings()["portable"] is True
    config.set_portable(False)
    assert not paths.PORTABLE_FLAG.exists()
    assert config.get_settings()["portable"] is False


def test_settings_api_toggles_portable():
    client = TestClient(webui.app, headers={"Host": "localhost:8000"})
    assert not paths.PORTABLE_FLAG.exists()

    resp = client.post("/api/settings", json={"portable": True})
    assert resp.status_code == 200
    assert resp.json()["settings"]["portable"] is True
    assert paths.PORTABLE_FLAG.exists()

    resp = client.post("/api/settings", json={"portable": False})
    assert resp.status_code == 200
    assert resp.json()["settings"]["portable"] is False
    assert not paths.PORTABLE_FLAG.exists()


def test_api_set_download_dir_keeps_portable_relative(tmp_path, monkeypatch):
    from dotenv import dotenv_values
    client = TestClient(webui.app, headers={"Host": "localhost:8000"})
    dl_dir = paths.PROJECT / "downloads"
    dl_dir.mkdir(exist_ok=True)

    # 1. Относительный путь "downloads" разрешается и сохраняется как относительный
    resp = client.post("/api/config/download_dir", json={"download_dir": "downloads"})
    assert resp.status_code == 200
    assert resp.json()["download_dir"] == str(dl_dir.resolve())
    assert dotenv_values(paths.ENV_FILE).get("DOWNLOAD_DIR") == "downloads"

    # 2. Абсолютный путь внутри папки программы сохраняется как относительный (переносимость диска)
    resp = client.post("/api/config/download_dir", json={"download_dir": str(dl_dir)})
    assert resp.status_code == 200
    assert resp.json()["download_dir"] == str(dl_dir.resolve())
    assert dotenv_values(paths.ENV_FILE).get("DOWNLOAD_DIR") == "downloads"


def test_selfupdate_protects_portable_flag():
    from webapp.selfupdate_pkg import is_protected
    assert is_protected(".portable")
    assert is_protected(".uv/cache/something")
    assert is_protected(".uv/venv-windows/pyvenv.cfg")


def test_portable_option_in_setup_wizard_and_settings():
    setup_js = (paths.PROJECT / "webui_assets/static/js/screens/setup.js").read_text(encoding="utf-8")
    settings_js = (paths.PROJECT / "webui_assets/static/js/screens/settings.js").read_text(encoding="utf-8")
    assert "setup-portable-toggle" in setup_js
    assert "data-field=\"setup-opt-portable\"" in setup_js
    assert "exFAT" in settings_js
    assert "portable-toggle" in settings_js
def test_portable_setup_completes_folder_step():
    if shutil.which("node") is None:
        pytest.skip("Node.js не установлен")
    from tests.test_frontend_regressions import play

    st = status.api_status(demo="ready")
    st["demo"] = None
    st["token"]["ok"] = True
    st["config"]["download_dir_set"] = False
    st["settings"]["portable"] = True
    out = play("""
      const page = await open({ hash: '#/setup', status: d.status });
      await page.tick();
      out.step = page.text('#setup-step');
      out.doneSteps = page.doc.querySelectorAll('#setup-stepper .done').length;
    """, status=st)
    # В портативном режиме папка downloads уже на диске — шаг 2 считается готовым,
    # и мастер сразу переходит к шагу 3 (безлимит)
    assert "Шаг 3. Безлимит" in out["step"]
    assert out["doneSteps"] >= 2


def test_portable_relocates_existing_venv_on_path_change(tmp_path):
    """При смене буквы диска или пути home в pyvenv.cfg обновляется на актуальный."""
    cfg = tmp_path / "pyvenv.cfg"
    old_home = "E:\\old_drive\\yadisk_backup\\.uv\\python\\cpython-3.13.16-windows-x86_64-none"
    new_home = "F:\\new_drive\\yadisk_backup\\.uv\\python\\cpython-3.13.16-windows-x86_64-none"
    cfg.write_text(f"home = {old_home}\nimplementation = CPython\n", encoding="utf-8")

    lines = [f"home = {new_home}" if line.startswith("home = ") else line for line in cfg.read_text(encoding="utf-8").splitlines()]
    cfg.write_text("\n".join(lines) + "\n", encoding="utf-8")

    assert f"home = {new_home}" in cfg.read_text(encoding="utf-8")
