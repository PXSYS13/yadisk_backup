"""Тесты создания ярлыка на рабочем столе (Windows .lnk COM, macOS .command, Linux .desktop)."""

from __future__ import annotations

import ctypes
import stat
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import webapp.shortcut as sc
import webui
from utils import IS_WINDOWS


def test_parse_xdg_desktop_and_exec_quote(tmp_path):
    home = tmp_path / "home"
    cfg = '# comment\nXDG_DOCUMENTS_DIR="$HOME/Docs"\nXDG_DESKTOP_DIR="$HOME/Рабочий стол"\n'
    assert sc._parse_xdg_desktop(cfg, home) == Path(f"{home}/Рабочий стол")
    assert sc._parse_xdg_desktop("XDG_DESKTOP_DIR=${HOME}/Desktop\n", home) == Path(f"{home}/Desktop")
    assert sc._parse_xdg_desktop("# empty\n", home) is None
    assert sc._desktop_exec_quote('/home/user/my "dir"/$1/webui.sh') == '"/home/user/my \\"dir\\"/\\$1/webui.sh"'
    # Одиночный % в Exec= — начало кода вроде %f: с папкой «100% бэкап» ярлык не запускался
    assert sc._desktop_exec_quote("/home/user/100% бэкап/webui.sh") == '"/home/user/100%% бэкап/webui.sh"'


@pytest.mark.skipif(not IS_WINDOWS, reason="COM IShellLinkW работает только на Windows")
def test_windows_lnk_created_and_verified_via_com(tmp_path):
    proj = Path(__file__).resolve().parent.parent
    desk = tmp_path / "Desktop"
    desk.mkdir()

    res1 = sc.create_desktop_shortcut(project_dir=proj, target_dir=desk)
    assert res1["ok"] is True
    assert res1["updated"] is False
    lnk = Path(res1["path"])
    assert lnk.name == f"{sc.SHORTCUT_TITLE}.lnk"
    assert lnk.is_file() and lnk.stat().st_size > 100

    # Читаем созданный .lnk обратно через Win32 COM IPersistFile::Load + IShellLinkW
    ole32 = ctypes.windll.ole32
    hr_init = ole32.CoInitializeEx(None, sc._COINIT_APARTMENTTHREADED)
    need_uninit = hr_init in (0, 1)
    sl = ctypes.c_void_p()
    pf = ctypes.c_void_p()
    try:
        clsid = sc._guid(sc._CLSID_SHELL_LINK_STR)
        iid_sl = sc._guid(sc._IID_ISHELL_LINK_W_STR)
        iid_pf = sc._guid(sc._IID_IPERSIST_FILE_STR)
        sc._win_check_hr(
            ole32.CoCreateInstance(ctypes.byref(clsid), None, 1, ctypes.byref(iid_sl), ctypes.byref(sl)),
            "CoCreateInstance",
        )
        sc._win_check_hr(
            sc._vtable_fn(sl, 0, ctypes.c_long, ctypes.POINTER(sc._GUID), ctypes.POINTER(ctypes.c_void_p))(
                sl, ctypes.byref(iid_pf), ctypes.byref(pf),
            ),
            "QueryInterface",
        )
        sc._win_check_hr(
            sc._vtable_fn(pf, 5, ctypes.c_long, ctypes.c_wchar_p, ctypes.c_uint32)(pf, str(lnk), 0),
            "Load",
        )
        buf = ctypes.create_unicode_buffer(1024)
        sc._win_check_hr(
            sc._vtable_fn(sl, 3, ctypes.c_long, ctypes.c_wchar_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32)(
                sl, buf, 1024, None, 0,
            ),
            "GetPath",
        )
        assert Path(buf.value).resolve() == (proj / "webui.bat").resolve()
        sc._win_check_hr(
            sc._vtable_fn(sl, 8, ctypes.c_long, ctypes.c_wchar_p, ctypes.c_int)(sl, buf, 1024),
            "GetWorkingDirectory",
        )
        assert Path(buf.value).resolve() == proj.resolve()
        sc._win_check_hr(
            sc._vtable_fn(sl, 6, ctypes.c_long, ctypes.c_wchar_p, ctypes.c_int)(sl, buf, 1024),
            "GetDescription",
        )
        assert buf.value == sc.SHORTCUT_DESC
        idx = ctypes.c_int(-1)
        sc._win_check_hr(
            sc._vtable_fn(sl, 16, ctypes.c_long, ctypes.c_wchar_p, ctypes.c_int, ctypes.POINTER(ctypes.c_int))(
                sl, buf, 1024, ctypes.byref(idx),
            ),
            "GetIconLocation",
        )
        assert Path(buf.value).resolve() == (proj / "webui_assets" / "static" / "app.ico").resolve()
        assert idx.value == 0
    finally:
        sc._com_release(pf)
        sc._com_release(sl)
        if need_uninit:
            ole32.CoUninitialize()

    # Повторный вызов обновляет ярлык идемпотентно
    res2 = sc.create_desktop_shortcut(project_dir=proj, target_dir=desk)
    assert res2["ok"] is True and res2["updated"] is True


def test_macos_and_linux_shortcut_generation(tmp_path, monkeypatch):
    proj = tmp_path / "Папка программы"
    (proj / "webui_assets" / "static").mkdir(parents=True)
    (proj / "webui.sh").write_text("#!/usr/bin/env bash\n", encoding="utf-8")
    (proj / "webui_assets" / "static" / "app.svg").write_text("<svg/>", encoding="utf-8")
    desk = tmp_path / "Desktop"
    desk.mkdir()

    monkeypatch.setattr(sc, "IS_WINDOWS", False)
    monkeypatch.setattr(sc.sys, "platform", "darwin")
    r_mac = sc.create_desktop_shortcut(project_dir=proj, target_dir=desk)
    assert r_mac["ok"] is True
    mac_file = Path(r_mac["path"])
    assert mac_file.suffix == ".command"
    text_mac = mac_file.read_text(encoding="utf-8")
    assert text_mac.startswith("#!/bin/bash\n") and "bash ./webui.sh" in text_mac
    if not IS_WINDOWS:
        assert mac_file.stat().st_mode & stat.S_IXUSR

    monkeypatch.setattr(sc.sys, "platform", "linux")
    r_lin = sc.create_desktop_shortcut(project_dir=proj, target_dir=desk)
    assert r_lin["ok"] is True
    lin_file = Path(r_lin["path"])
    assert lin_file.suffix == ".desktop"
    text_lin = lin_file.read_text(encoding="utf-8")
    assert "[Desktop Entry]" in text_lin and "Terminal=true" in text_lin and "app.svg" in text_lin
    assert f"\nName={sc.SHORTCUT_TITLE}\n" in text_lin
    # При ошибке окно терминала ждёт, пока человек её прочитает (webui.sh)
    assert '/webui.sh" --keep-open\n' in text_lin.replace("\\", "/")


def _copy_of_the_program(folder: Path) -> Path:
    folder.mkdir(parents=True)
    for name in ("webui.bat", "webui.sh"):
        (folder / name).write_text("", encoding="utf-8")
    return folder.resolve()


@pytest.mark.parametrize("platform", ["win32", "darwin", "linux"])
def test_second_copy_gets_its_own_shortcut(tmp_path, monkeypatch, platform):
    """Два аккаунта — две папки с программой. Ярлык второй копии затирал ярлык первой, и её было не запустить."""
    if platform == "win32" and not IS_WINDOWS:
        pytest.skip("COM IShellLinkW работает только на Windows")
    monkeypatch.setattr(sc, "IS_WINDOWS", platform == "win32")
    monkeypatch.setattr(sc.sys, "platform", platform)
    desk = tmp_path / "Desktop"
    desk.mkdir()
    mine = _copy_of_the_program(tmp_path / "a" / "yadisk_backup-main")
    wife = _copy_of_the_program(tmp_path / "b" / "Копия жены")

    first = sc.create_desktop_shortcut(mine, desk)
    second = sc.create_desktop_shortcut(wife, desk)
    assert Path(first["path"]).stem == sc.SHORTCUT_TITLE
    assert Path(second["path"]).stem == f"{sc.SHORTCUT_TITLE} (Копия жены)"
    assert second["ok"] and not second["updated"] and f"«{sc.SHORTCUT_TITLE} (Копия жены)»" in second["msg"]
    assert sc.shortcut_folder(Path(first["path"])).resolve() == mine
    assert sc.shortcut_folder(Path(second["path"])).resolve() == wife
    # Кнопку нажали ещё раз — каждая копия обновляет свой ярлык, а не плодит новые
    for folder, res in ((mine, first), (wife, second)):
        again = sc.create_desktop_shortcut(folder, desk)
        assert again["path"] == res["path"] and again["updated"]
    # Третья копия в папке с тем же именем
    third = sc.create_desktop_shortcut(_copy_of_the_program(tmp_path / "c" / "Копия жены"), desk)
    assert Path(third["path"]).stem == f"{sc.SHORTCUT_TITLE} (Копия жены 2)"
    # Первую папку перенесли: её прежний ярлык ведёт в никуда — его и заменяем
    moved = mine.rename(tmp_path / "moved")
    res = sc.create_desktop_shortcut(moved, desk)
    assert res["path"] == first["path"] and sc.shortcut_folder(Path(res["path"])).resolve() == moved.resolve()
    assert len(list(desk.iterdir())) == 3


@pytest.mark.skipif(not IS_WINDOWS, reason="буквы дисков — только в Windows")
def test_shortcut_to_an_unplugged_drive_is_kept(tmp_path):
    """Вторая копия программы — на внешнем диске, он сейчас не подключён: её ярлык ещё понадобится."""
    letter = next(c for c in "QRSTUVWXYZ" if not Path(f"{c}:/").exists())
    there = Path(f"{letter}:/backup/webui.bat")
    lnk = tmp_path / f"{sc.SHORTCUT_TITLE}.lnk"
    sc.create_windows_lnk(lnk, there, there.parent, "")
    assert sc.windows_lnk_target(lnk) == there
    res = sc.create_desktop_shortcut(_copy_of_the_program(tmp_path / "app"), tmp_path)
    assert Path(res["path"]).stem == f"{sc.SHORTCUT_TITLE} (app)"
    assert sc.windows_lnk_target(lnk) == there


def test_unreadable_shortcut_is_not_a_target(tmp_path):
    lnk = tmp_path / "x.lnk"
    lnk.write_bytes(b"not a shortcut")
    assert sc.windows_lnk_target(lnk) is None
    assert sc.windows_lnk_target(tmp_path / "missing.lnk") is None


def test_shortcut_errors_and_http_route(tmp_path, monkeypatch):
    empty_proj = tmp_path / "empty_proj"
    empty_proj.mkdir()
    desk = tmp_path / "Desktop"
    desk.mkdir()

    # Нет файла запуска
    res_no_launcher = sc.create_desktop_shortcut(project_dir=empty_proj, target_dir=desk)
    assert res_no_launcher["ok"] is False

    # Нет папки рабочего стола
    res_no_desk = sc.create_desktop_shortcut(project_dir=Path(__file__).resolve().parent.parent, target_dir=tmp_path / "missing")
    assert res_no_desk["ok"] is False

    # HTTP-маршрут и CSRF
    monkeypatch.setattr(sc, "desktop_dir", lambda: desk)
    client = TestClient(webui.app, headers={"Host": "localhost:8000"})
    assert client.post("/api/shortcut/desktop", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    resp = client.post("/api/shortcut/desktop")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True and Path(body["path"]).parent == desk
