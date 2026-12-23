"""Настройки программы в .env: ключ, папка скачивания, что и как качать.

Всё живёт в .env, чтобы пережить перезапуск программы. Кто хочет подменить настройки
в тесте, подменяет config.get_config: модули зовут её через модуль, а не копией.
"""

from __future__ import annotations

import logging
import os
import stat
import threading

from dotenv import dotenv_values, load_dotenv, set_key
from fastapi import HTTPException

from utils import (
    CATEGORY_LABELS,
    MAX_DISK_FOLDERS,
    atomic_write_bytes,
    decode_disk_folders,
    previews_enabled,
    resolve_download_dir,
    safe_int,
)
from webapp import paths

log = logging.getLogger("webui")

# Источники, которые умеет качать «Режим спасения»
SOURCES = ("disk", "unlim")
# python-dotenv переписывает .env целиком: два сохранения сразу (переключатели в настройках
# шлют запросы независимо) затирали бы друг друга
ENV_LOCK = threading.RLock()
_env_cache: dict = {"key": None, "saved": {}}


def _sync_dotenv() -> dict:
    """Перечитывает .env с диска только если файл изменился (mtime_ns, size) или сменился путь."""
    env_file = paths.ENV_FILE
    try:
        st = env_file.stat()
        cache_key = (str(env_file), st.st_mtime_ns, st.st_size)
    except OSError:
        cache_key = (str(env_file), None, None)
    if _env_cache["key"] == cache_key:
        return _env_cache["saved"]
    if cache_key[1] is not None:
        load_dotenv(env_file, override=True)
        try:
            saved = dict(dotenv_values(env_file))
        except Exception:
            saved = {}
    else:
        saved = {}
    _env_cache["key"] = cache_key
    _env_cache["saved"] = saved
    return saved


def get_config() -> dict:
    """Читает настройки из .env и окружения (парсинг .env кэшируется по mtime/size)."""
    with ENV_LOCK:
        saved = _sync_dotenv()
        return {
            "token": (os.getenv("YA_DISK_TOKEN", "") or "").strip(),
            "download_dir": resolve_download_dir(os.getenv("DOWNLOAD_DIR"), paths.PROJECT),
            # Папку выбирали осознанно (есть в .env), а не взяли дефолт
            "download_dir_set": bool((saved.get("DOWNLOAD_DIR") or "").strip()),
            "max_workers": safe_int(os.getenv("MAX_WORKERS"), default=4, min_val=1, max_val=16),
        }


def mask_token(token: str) -> str:
    """Маскирует токен для отображения: y0_xxxx****xxxx"""
    if not token or len(token) < 8:
        return ""
    if len(token) <= 12:
        return token[:3] + "***"
    return f"{token[:6]}…{token[-4:]} ({len(token)} симв.)"


def env_flag(name: str, default: bool) -> bool:
    raw = (os.getenv(name, "") or "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


AUTOCHECK_HOURS = (0, 6, 12, 24)


def _autocheck_hours() -> int:
    """Период автоматической проверки из .env. Чужое число там значит «выключено»."""
    raw = (os.getenv("BACKUP_AUTOCHECK_HOURS", "") or "").strip()
    return next((h for h in AUTOCHECK_HOURS if str(h) == raw), 0)


def portable_enabled() -> bool:
    """Портативный режим: всё (Python, библиотеки, файлы) — внутри папки программы.

    Маркер `.portable` читают лаунчеры (webui.bat/webui.sh) до запуска Python: по нему
    они кладут uv-кэш и Python в папку программы, а не в профиль пользователя.
    """
    return paths.PORTABLE_FLAG.exists()


def set_portable(on: bool) -> None:
    """Включает/выключает портативный режим (создаёт или удаляет маркер `.portable`)."""
    if on:
        paths.PORTABLE_FLAG.touch(exist_ok=True)
    else:
        try:
            paths.PORTABLE_FLAG.unlink()
        except FileNotFoundError:
            pass


def get_settings() -> dict:
    """Что и как качать — живёт в .env, чтобы пережить перезапуск программы."""
    with ENV_LOCK:
        get_config()  # перечитать .env
        raw_sources = (os.getenv("BACKUP_SOURCES", "") or "disk,unlim").split(",")
        sources = [s for s in SOURCES if s in {x.strip() for x in raw_sources}] or list(SOURCES)
        raw_cats = (os.getenv("BACKUP_CATEGORIES", "") or "").strip()
        categories = [c for c in (x.strip() for x in raw_cats.split(",")) if c in CATEGORY_LABELS] or None
        return {
            "sources": sources,
            "categories": categories,          # None — всё
            # Папки Диска: None — весь Диск. JSON в .env, см. utils.encode_disk_folders
            "disk_folders": decode_disk_folders(os.getenv("BACKUP_DISK_FOLDERS")),
            "max_disk_folders": MAX_DISK_FOLDERS,
            "gentle": env_flag("GENTLE_MODE", False),
            "previews": previews_enabled(),
            # Закрыли программу посреди скачивания — при следующем запуске продолжить самой
            "resume": env_flag("BACKUP_RESUME_ON_START", True),
            # Автоматически ставить новые версии с GitHub, когда ничего не качается
            "auto_update": env_flag("BACKUP_AUTO_UPDATE", False),
            # Раз во сколько часов самой проверять новые файлы (webapp.autocheck); 0 — не проверять
            "autocheck_hours": _autocheck_hours(),
            # Портативный режим: всё хранится в папке программы (см. config.portable_enabled)
            "portable": portable_enabled(),
            "category_labels": dict(CATEGORY_LABELS),
        }


# Скачивание шло, когда программу закрыли: стоит с запуска до «Остановить» или «Готово»
RESUME_PENDING = "BACKUP_RESUME_PENDING"


def resume_pending() -> bool:
    with ENV_LOCK:
        get_config()
        return env_flag(RESUME_PENDING, False)


def set_resume_pending(on: bool) -> None:
    """Запоминает в .env, продолжать ли скачивание после перезапуска. Ошибка записи не мешает
    скачиванию: продолжить само не получится, только и всего."""
    if resume_pending() == on:
        return
    try:
        env_set_verified(RESUME_PENDING, "1" if on else "")
    except (HTTPException, OSError) as e:
        log.warning("не удалось сохранить флаг автопродолжения: %s", e)


def owner_only(path) -> None:
    """Файл с ключом или данными входа — только владельцу: другие пользователи компьютера
    (Linux, macOS) их не прочтут. На Windows права наследуются от папки пользователя."""
    try:
        if stat.S_IMODE(os.stat(path).st_mode) & 0o077:
            os.chmod(path, 0o600)
    except OSError:
        pass


def ensure_env_file() -> None:
    with ENV_LOCK:
        if not paths.ENV_FILE.exists():
            os.close(os.open(paths.ENV_FILE, os.O_CREAT | os.O_WRONLY, 0o600))
        owner_only(paths.ENV_FILE)


def env_set(key: str, value: str, quote_mode: str = "always") -> None:
    """Пишет ключ в .env и сразу перечитывает .env в окружение программы."""
    with ENV_LOCK:
        ensure_env_file()
        set_key(str(paths.ENV_FILE), key, value, quote_mode=quote_mode)
        load_dotenv(paths.ENV_FILE, override=True)
        _env_cache["key"] = None


def env_set_many_verified(updates: dict[str, str]) -> None:
    """Пишет набор ключей в .env под одной ENV_LOCK и перечитывает их с откатом при сбое.

    python-dotenv сам экранирует \\ и ' в одинарных кавычках (с версии 1.2.3), но
    подставляет ${…} — значение с таким куском после перечитывания изменилось бы.
    """
    if not updates:
        return
    with ENV_LOCK:
        existed = paths.ENV_FILE.exists()
        prior_bytes = paths.ENV_FILE.read_bytes() if existed else None
        ensure_env_file()
        try:
            for key, value in updates.items():
                set_key(str(paths.ENV_FILE), key, value, quote_mode="always")
            try:
                saved = dotenv_values(paths.ENV_FILE)
            except Exception:  # noqa: BLE001 — нечитаемый .env тоже повод отказать
                saved = None
            if saved is None or any((saved.get(k) or "") != v for k, v in updates.items()):
                raise HTTPException(500, "Не получилось сохранить настройку: файл .env прочитался иначе. "
                                         "Скачайте отчёт для поддержки во вкладке «Помощь»")
        except Exception:
            try:
                if existed and prior_bytes is not None:
                    # Прежний .env цел — не трогаем. Иначе возвращаем через временный файл: если место
                    # на диске кончилось, обычная запись оставила бы .env пустым — без ключа и настроек
                    if not paths.ENV_FILE.exists() or paths.ENV_FILE.read_bytes() != prior_bytes:
                        atomic_write_bytes(paths.ENV_FILE, prior_bytes, mode=0o600)
                elif not existed and paths.ENV_FILE.exists():
                    paths.ENV_FILE.unlink()
            except OSError:
                pass
            _env_cache["key"] = None
            raise
        for key, value in updates.items():
            os.environ[key] = value
        _env_cache["key"] = None


def env_set_verified(key: str, value: str) -> None:
    """Пишет ключ в .env и перечитывает: то, что прочтёт программа, обязано совпасть."""
    env_set_many_verified({key: value})
