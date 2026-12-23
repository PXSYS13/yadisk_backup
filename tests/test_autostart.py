"""«Запускать вместе с компьютером»: ярлык с --no-browser в папке автозагрузки, у каждой копии программы свой."""

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import webapp.autostart as au
import webapp.control as control
import webapp.paths
import webapp.rescue
import webapp.shortcut as sc
import webui
from utils import IS_WINDOWS

pytestmark = pytest.mark.skipif(sys.platform == "darwin", reason="на macOS переключателя нет")

OFF = {"supported": True, "enabled": False, "blocked": False}
ON = {"supported": True, "enabled": True, "blocked": False}


def _program(folder: Path) -> Path:
    folder.mkdir(parents=True)
    for name in ("webui.bat", "webui.sh"):
        (folder / name).write_text("", encoding="utf-8")
    return folder.resolve()


@pytest.fixture()
def startup(tmp_path, monkeypatch):
    where = tmp_path / "Автозагрузка"
    monkeypatch.setattr(au, "folder", lambda: where)
    monkeypatch.setattr(webapp.paths, "PROJECT", _program(tmp_path / "a" / "Бэкап"))
    return where


@pytest.fixture()
def client(startup):
    return TestClient(webui.app, base_url="http://127.0.0.1:8000")


def _links(where: Path) -> list[str]:
    return sorted(p.stem for p in where.iterdir()) if where.exists() else []


def test_off_by_default_and_the_switch_creates_and_removes_the_shortcut(client, startup):
    assert client.get("/api/autostart").json() == OFF
    for _ in range(2):  # включили ещё раз — тот же ярлык, второй не появляется
        assert client.post("/api/autostart", json={"enabled": True}).json() == ON
        assert _links(startup) == [sc.SHORTCUT_TITLE]
    assert client.get("/api/autostart").json() == ON
    for _ in range(2):  # уже выключено — не ошибка
        assert client.post("/api/autostart", json={"enabled": False}).json() == OFF
        assert _links(startup) == []


def test_shortcut_starts_quietly(startup):
    au.enable()
    link = next(startup.iterdir())
    if not IS_WINDOWS:
        text = link.read_text(encoding="utf-8")
        assert '/webui.sh" --no-browser --keep-open\n' in text and "Terminal=true" in text
        return
    import ctypes

    assert sc.windows_lnk_target(link) == webapp.paths.PROJECT / "webui.bat"
    buf = ctypes.create_unicode_buffer(260)
    show = ctypes.c_int()
    with sc._shell_link() as (shell_link, persist):
        sc._vtable_fn(persist, 5, ctypes.c_long, ctypes.c_wchar_p, ctypes.c_uint32)(persist, str(link), 0)
        sc._vtable_fn(shell_link, 10, ctypes.c_long, ctypes.c_wchar_p, ctypes.c_int)(shell_link, buf, len(buf))
        sc._vtable_fn(shell_link, 14, ctypes.c_long, ctypes.POINTER(ctypes.c_int))(shell_link, ctypes.byref(show))
    assert buf.value == "--no-browser"
    assert show.value == 7  # свёрнутое окно, которое не перехватывает ввод


def test_every_copy_of_the_program_has_its_own_switch(startup, tmp_path, monkeypatch):
    first = webapp.paths.PROJECT
    au.enable()
    monkeypatch.setattr(webapp.paths, "PROJECT", _program(tmp_path / "b" / "Копия жены"))
    assert au.state() == OFF  # ярлык чужой копии — не наш
    au.enable()
    assert _links(startup) == [sc.SHORTCUT_TITLE, f"{sc.SHORTCUT_TITLE} (Копия жены)"]
    au.disable()
    assert _links(startup) == [sc.SHORTCUT_TITLE]
    monkeypatch.setattr(webapp.paths, "PROJECT", first)
    assert au.state() == ON


def test_moved_program_replaces_the_dead_shortcut(startup, tmp_path, monkeypatch):
    au.enable()
    moved = webapp.paths.PROJECT.rename(tmp_path / "moved").resolve()
    monkeypatch.setattr(webapp.paths, "PROJECT", moved)
    assert au.state() == OFF
    au.enable()
    assert _links(startup) == [sc.SHORTCUT_TITLE] and au.state() == ON


@pytest.mark.skipif(not IS_WINDOWS, reason="Диспетчер задач есть только в Windows")
@pytest.mark.parametrize("value,blocked", [
    (b"\x02" + bytes(11), False), (b"\x03" + bytes(11), True), (b"\x07" + bytes(11), True), (b"", False), ("3", False),
])
def test_switched_off_in_the_task_manager_is_reported(startup, monkeypatch, value, blocked):
    import winreg

    au.enable()
    asked = []

    def query(_key, name):
        asked.append(name)
        return value, winreg.REG_BINARY

    monkeypatch.setattr(winreg, "OpenKey", lambda root, path: open(__file__, "rb"))
    monkeypatch.setattr(winreg, "QueryValueEx", query)
    assert au.state() == {**ON, "blocked": blocked}
    assert asked == [f"{sc.SHORTCUT_TITLE}.lnk"]


@pytest.mark.skipif(IS_WINDOWS, reason="так выключает автозапуск рабочий стол Linux")
def test_switched_off_in_linux_settings_can_be_switched_on_again(startup):
    au.enable()
    link = next(startup.iterdir())
    link.write_text(link.read_text(encoding="utf-8") + "X-GNOME-Autostart-enabled=false\n", encoding="utf-8")
    assert au.state() == OFF
    au.enable()
    assert au.state() == ON


def test_problems_are_told_in_words(client, startup, monkeypatch):
    startup.write_text("файл вместо папки", encoding="utf-8")
    r = client.post("/api/autostart", json={"enabled": True})
    assert r.status_code == 500 and "Не получилось изменить автозагрузку" in r.json()["detail"]
    monkeypatch.setattr(au, "folder", lambda: None)
    assert client.get("/api/autostart").json() == {**OFF, "supported": False}


def test_demo_never_touches_the_real_startup_folder(client, startup, monkeypatch):
    monkeypatch.setenv("YADISK_DEMO", "1")
    assert client.post("/api/autostart", json={"enabled": True}).status_code == 409
    assert _links(startup) == []


def test_real_startup_folder_is_known():
    """Саму папку только спрашиваем у системы: ничего в неё не пишем."""
    where = au.folder()
    assert where is not None and where.is_absolute()
    if IS_WINDOWS:
        assert where.is_dir()


# ── Тихий запуск ──

def test_quiet_start_waits_for_the_network(monkeypatch):
    """Сразу после входа Wi-Fi ещё не подключён: без ожидания первая попытка ушла бы на полчаса."""
    tries, slept = [], []

    def connect(address, timeout):
        tries.append(address[0])
        if len(tries) < 3:
            raise OSError("сеть недоступна")
        return type("Sock", (), {"close": lambda self: None})()

    monkeypatch.setattr(control.socket, "create_connection", connect)
    monkeypatch.setattr(control.time, "sleep", slept.append)
    monkeypatch.setenv("YADISK_NO_BROWSER", "")
    control.wait_for_network()
    assert tries == []  # человек запустил сам — не ждём
    monkeypatch.setenv("YADISK_NO_BROWSER", "1")
    control.wait_for_network()
    assert len(tries) == 3 and len(slept) == 2
    monkeypatch.setattr(control, "NETWORK_WAIT_SEC", 0)  # сети нет вовсе — ждём ограниченное время
    control.wait_for_network()
    assert len(tries) == 3


def test_human_who_was_faster_than_the_network_wins(monkeypatch):
    """Пока программа ждала сеть, человек сам нажал «Продолжить» или выключил настройку."""
    started, notes = [], []
    run = webapp.rescue.Rescue()
    monkeypatch.setattr(run, "note", lambda kind, text: notes.append(text))
    monkeypatch.setattr(webapp.rescue, "rescue", run)
    monkeypatch.setattr(control, "api_rescue_start", lambda: started.append(1) or {"ok": True})
    monkeypatch.setattr(control.config, "resume_pending", lambda: True)
    monkeypatch.setattr(control.config, "get_settings", lambda: {"resume": True})

    running = []
    monkeypatch.setattr(run, "is_running", lambda: bool(running))
    monkeypatch.setattr(control, "wait_for_network", lambda: running.append(1))
    assert control.resume_after_restart() is False and started == [] and notes == []

    running.clear()
    monkeypatch.setattr(control, "wait_for_network", lambda: None)
    assert control.resume_after_restart() is True and started == [1]


@pytest.mark.parametrize("quiet,said,not_said", [
    ("1", "запустите её ещё раз ярлыком", "браузер откроется"), ("", "браузер откроется автоматически", "ярлыком"),
])
def test_window_does_not_promise_a_browser(monkeypatch, capsys, quiet, said, not_said):
    monkeypatch.setenv("YADISK_NO_BROWSER", quiet)
    webui._print_banner("http://127.0.0.1:8000", 8000, 8000, False, None, False)
    out = capsys.readouterr().out
    assert said in out and not_said not in out
