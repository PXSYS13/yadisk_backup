"""Общая настройка тестов: корень проекта в sys.path, изоляция от файлов проекта."""

import os
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import url2pathname

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def pytest_configure():
    """Эти модули при загрузке читают .env из корня проекта. У владельца там настоящий токен,
    а из-за YADISK_PORT в нём падала половина набора: загружаем модули с выключенным чтением."""
    os.environ["PYTHON_DOTENV_DISABLED"] = "1"
    try:
        import unlim_common  # noqa: F401
        import webapp.paths  # noqa: F401
    finally:
        os.environ.pop("PYTHON_DOTENV_DISABLED", None)


# ── Сторож: базы, .env и cookies.json в корне проекта — настоящие, тестам туда нельзя. И в интернет тоже ──
_OWNER_FILE = re.compile(r"\.env|cookies\.json|.+\.db(-\w+)?", re.IGNORECASE)
_THIS_COMPUTER = ("127.", "localhost", "::1", "0.0.0.0")
_touched: list[str] = []  # к чему обратился текущий тест
_dialed: list[str] = []   # куда он пошёл в интернет
_watching = False


def owner_file(target) -> str:
    """Имя файла, если это база, .env или cookies.json прямо в корне проекта; иначе пустая строка."""
    try:
        path = os.fsdecode(target)
    except TypeError:  # номер уже открытого файла
        return ""
    if path.startswith("file:"):  # sqlite: file:///C:/…/state.db?mode=ro
        path = url2pathname(urlsplit(path).path)
    folder, name = os.path.split(os.path.abspath(path.removeprefix("\\\\?\\")))
    here = os.path.normcase(folder) == os.path.normcase(str(ROOT))
    return name if here and _OWNER_FILE.fullmatch(name) else ""


def outside_host(event: str, args: tuple) -> str:
    """Адрес в интернете, к которому обращается программа; свой компьютер — пустая строка."""
    if event == "socket.getaddrinfo":
        host = args[0]
    else:  # socket.connect: (сокет, адрес); у сокетов Unix адрес — путь
        host = args[1][0] if isinstance(args[1], tuple) else ""
    host = host.decode("ascii", "replace") if isinstance(host, bytes) else str(host or "")
    return "" if host.startswith(_THIS_COMPUTER) else host


def _guard(event: str, args: tuple) -> None:
    if not _watching:
        return
    if event in ("socket.getaddrinfo", "socket.connect"):
        if host := outside_host(event, args):
            _dialed.append(host)
            raise RuntimeError(f"тест обращается в интернет: {host}")
        return
    if event not in ("open", "sqlite3.connect", "os.rename", "os.remove"):
        return
    n = 2 if event == "os.rename" else 1
    # После путей идут открытые папки, от которых они отсчитаны: так удаляет rmtree в Linux и macOS
    folders = args[n:n * 2] if event in ("os.rename", "os.remove") else ()
    for i, target in enumerate(args[:n]):
        fd = folders[i] if i < len(folders) else -1
        if fd >= 0 and not os.path.samestat(os.fstat(fd), os.stat(ROOT)):
            continue
        name = owner_file(target)
        if name:
            # Обрываем на месте, пока файл цел. Программа может проглотить эту ошибку,
            # поэтому имя запоминаем: тест упадёт, даже если дойдёт до конца
            _touched.append(name)
            raise RuntimeError(f"тест обращается к настоящему файлу в корне проекта: {name}")


sys.addaudithook(_guard)


@pytest.fixture(autouse=True)
def _owner_files_guard():
    """Тест, который обратился к базе, .env или cookies.json в корне проекта или вышел в интернет, падает."""
    global _watching
    _touched.clear()
    _dialed.clear()
    _watching = True
    yield _touched
    _watching = False
    assert not _touched, f"подмените в conftest.py путь к файлам: {', '.join(_touched)}"
    assert not _dialed, f"подмените запрос, который идёт в интернет: {', '.join(_dialed)}"


@pytest.fixture(autouse=True)
def _isolate_project_files(_owner_files_guard, tmp_path, monkeypatch):
    """Web UI читает/пишет .env, cookies.json и БД в корне проекта.

    Тесты не должны ни зависеть от них, ни портить их: подменяем пути на tmp.
    """
    import dedupe
    import main
    import organize
    import public_download
    import supporters
    import unlim_clean
    import unlim_common
    import unlim_download
    import unlim_worker
    import watch
    import webapp.paths
    import webapp.updates

    monkeypatch.setattr(webapp.paths, "ENV_FILE", tmp_path / ".env")
    monkeypatch.setattr(webapp.paths, "PORTABLE_FLAG", tmp_path / ".portable")
    monkeypatch.setattr(webapp.paths, "COOKIES_FILE", tmp_path / "cookies.json")
    monkeypatch.setattr(webapp.paths, "DB_FILE", tmp_path / "state.db")
    monkeypatch.setattr(webapp.paths, "UNLIM_DB_FILE", tmp_path / "unlim_state.db")
    monkeypatch.setattr(webapp.paths, "LINKS_DB_FILE", tmp_path / "links_state.db")
    monkeypatch.setattr(webapp.paths, "UPLOAD_DB_FILE", tmp_path / "upload_unlim_state.db")
    monkeypatch.setattr(webapp.paths, "UPLOAD_CONFIG_FILE", tmp_path / "upload_unlim_config.json")
    monkeypatch.setattr(webapp.paths, "PEOPLE_DB_FILE", tmp_path / "people_sorter.db")
    monkeypatch.setattr(webapp.paths, "PEOPLE_CONFIG_FILE", tmp_path / "people_sorter_config.json")
    monkeypatch.setattr(webapp.paths, "PEOPLE_MODELS_DIR", tmp_path / ".models")
    monkeypatch.setattr(webapp.paths, "PEOPLE_CACHE_DIR", tmp_path / ".cache")
    monkeypatch.setattr(webapp.paths, "PEOPLE_CROPS_DIR", tmp_path / ".cache" / "crops")
    monkeypatch.setattr(webapp.paths, "PEOPLE_THUMBS_DIR", tmp_path / ".cache" / "thumbs")
    monkeypatch.setattr(webapp.paths, "UNLIM_THUMBS_DIR", tmp_path / ".cache" / "unlim_thumbs")
    monkeypatch.setattr(organize, "DB_DIR", tmp_path)
    monkeypatch.setattr(public_download, "DB_FILE", tmp_path / "links_state.db")
    monkeypatch.setattr(public_download, "ENV_FILE", tmp_path / ".env")
    # У консольных скриптов свои копии путей
    monkeypatch.setattr(main, "PROJECT_DIR", tmp_path)
    monkeypatch.setattr(main, "DB_FILE", tmp_path / "state.db")
    monkeypatch.setattr(watch, "DB_FILE", tmp_path / "state.db")
    monkeypatch.setattr(dedupe, "DB", str(tmp_path / "state.db"))
    for script in (unlim_common, unlim_worker, unlim_download, unlim_clean):
        monkeypatch.setattr(script, "DB_FILE", str(tmp_path / "unlim_state.db"), raising=False)
        monkeypatch.setattr(script, "UNLIM_DB_FILE", str(tmp_path / "unlim_state.db"), raising=False)
        monkeypatch.setattr(script, "COOKIES_FILE", str(tmp_path / "cookies.json"), raising=False)
    # «Сортировка» ищет базы от своего __file__, чтобы записать в них новые места файлов
    monkeypatch.setattr(organize, "__file__", str(tmp_path / "project" / "core" / "organize.py"))
    monkeypatch.setattr(webapp.paths, "LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(webapp.paths, "TASK_LOG_DIR", tmp_path / "logs" / "tasks")
    monkeypatch.setattr(webapp.paths, "WEBUI_LOG", tmp_path / "logs" / "webui.log")
    monkeypatch.setattr(webapp.paths, "HEALTH_LOG", tmp_path / "logs" / "yandex_health.jsonl")
    # «Нас поддерживают»: без похода на GitHub и без настоящего supporters.json
    monkeypatch.setattr(supporters, "REMOTE_URL", "")
    monkeypatch.setattr(supporters, "LOCAL_FILE", tmp_path / "supporters.json")
    monkeypatch.setattr(supporters, "_cache", None)
    # Проверка новой версии: без похода на GitHub, память о прошлых ответах — с нуля
    monkeypatch.setattr(webapp.updates, "RELEASES_URL", "")
    monkeypatch.setattr(
        webapp.updates,
        "_state",
        {"asked_at": None, "latest": None, "busy": False, "checked_at": None, "last_ok": None},
    )
    monkeypatch.setattr(webapp.updates, "_thread", None)
    # «Обновить программу»: никакого обновления, перезапуска и запрета задач из прошлых тестов
    import webapp.selfupdate
    import webapp.tasks

    for name in (
        "_job",
        "_thread",
        "_restart_hook",
        "_port",
        "exit_code",
        "_updated",
        "_restart_timer",
        "_fallback",
        "_auto_attempted_version",
        "_auto_stop",
    ):
        monkeypatch.setattr(webapp.selfupdate, name, None)
    monkeypatch.setattr(webapp.tasks.tm, "_frozen", None)
    monkeypatch.delenv(webapp.selfupdate.RESTART_ENV, raising=False)
    monkeypatch.delenv(webapp.selfupdate.URL_ENV, raising=False)
    # Сохранение кук спрашивает Яндекс, пускает ли он с ними: в тестах — без сети, «пускает»
    import webapp.access
    monkeypatch.setattr(webapp.access, "get_sk_uid", lambda s: ("sk", "1"))
    # Настройки, которые программа пишет прямо в os.environ: после теста — как было.
    # Пустое значение = «по умолчанию» (всё качать, превью включены, демо выключено)
    for key in ("BACKUP_SOURCES", "BACKUP_CATEGORIES", "BACKUP_DISK_FOLDERS", "GENTLE_MODE",
                "YADISK_PREVIEWS", "YADISK_DEMO", "YADISK_RETRY_EVERY_SEC", "YA_DISK_TOKEN",
                "YADISK_WEBUI", "BACKUP_RESUME_ON_START", "BACKUP_RESUME_PENDING",
                "BACKUP_AUTO_UPDATE", "BACKUP_AUTOCHECK_HOURS", "BACKUP_PHONE_KEY", "BACKUP_PHONE_PORT"):
        monkeypatch.setenv(key, "")
    # Страница для телефона в тестах слушает только этот компьютер: иначе спросил бы брандмауэр Windows
    import webapp.phone

    monkeypatch.setattr(webapp.phone, "BIND_HOST", "127.0.0.1")
    monkeypatch.setattr(webapp.phone, "page", webapp.phone.PhonePage())
    monkeypatch.setenv("DOWNLOAD_DIR", str(tmp_path / "downloads"))
    import uploader.webapp.manager as upload_mgr_mod
    import webapp.people as people_mod

    fresh_upload_mgr = upload_mgr_mod.UploadManager()
    monkeypatch.setattr(upload_mgr_mod, "manager", fresh_upload_mgr)
    fresh_people_mgr = None
    if people_mod.PEOPLE_AVAILABLE:  # библиотеки распознавания лиц (extra people) необязательны
        import sorter.paths as sorter_paths
        import sorter.webapp.manager as sorter_mgr_mod

        sorter_paths.configure_data_dir(None)
        fresh_people_mgr = sorter_mgr_mod.TaskManager()
        monkeypatch.setattr(sorter_mgr_mod, "manager", fresh_people_mgr)
        monkeypatch.setattr(people_mod, "manager", fresh_people_mgr)
    yield
    # Таймеры перезапуска / жёсткого выхода не должны сработать посреди следующих тестов
    webapp.selfupdate.cancel_timers()
    fresh_upload_mgr.shutdown(timeout=5.0)
    if fresh_people_mgr is not None:
        fresh_people_mgr.shutdown(timeout=5.0)
        sorter_paths.configure_data_dir(None)
    # unlim_download держит соединение с базой на поток: закрываем то, что открыл тест
    ud = sys.modules.get("unlim_download")
    conn = getattr(getattr(ud, "_tls", None), "c", None)
    if conn is not None:
        conn.close()
        ud._tls.c = None
