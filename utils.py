"""Утилиты: санитизация путей, MD5, длинные пути Windows, общие лимиты и хелперы."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
import unicodedata
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path

_CORE_DIR = str(Path(__file__).resolve().parent / "core")
if _CORE_DIR not in sys.path:
    sys.path.insert(0, _CORE_DIR)

from error_classify import (  # noqa: E402, F401 — реэкспорт для обратной совместимости
    DONATION_URL,
    TELEGRAM_CHANNEL,
    TELEGRAM_HANDLE,
    YOUTUBE_VIDEO_URL,
    classify_yandex_error,
    scrub_urls,
)
from fs_helpers import (  # noqa: E402, F401 — общие ОС-примитивы для всех подсистем
    WindowsSafeRotatingFileHandler,
    atomic_write_bytes,
    atomic_write_json,
    atomic_write_text,
    close_logger_handlers,
    file_lock,
    is_symlink_or_junction,
    pick_folder_dialog,
    repair_env_file,
    replace_with_retry,
)
from text_fmt import (  # noqa: E402, F401 — реэкспорт чистых форматтеров
    csv_safe,
    deferred_round_text,
    files_text,
    hhmm,
    human_bytes,
    human_duration,
    human_duration_ru,
    plural,
    utc_ts,
)

# Символы, запрещённые в именах файлов на Windows.
# Слеши тоже сюда: имя файла с '\' или '/' на Яндекс.Диске легально, а локально
# превратилось бы в разделитель пути и увело файл мимо DOWNLOAD_DIR.
_WIN_FORBIDDEN = '<>:"|?*\\/'
# Зарезервированные имена Windows (и с любым расширением: «NUL.txt» — тоже устройство)
_WIN_RESERVED = {
    "CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$",
    *(f"COM{i}" for i in "0123456789¹²³"),
    *(f"LPT{i}" for i in "0123456789¹²³"),
}
# Имя файла или папки длиннее не создать: 255 байт UTF-8 (ext4, APFS) или 255 знаков UTF-16 (NTFS)
MAX_NAME_LEN = 255

IS_WINDOWS = sys.platform.startswith("win")
# Windows и macOS (APFS по умолчанию) не различают регистр: Docs/a.txt и docs/a.txt — один файл
CASE_INSENSITIVE_PATHS = IS_WINDOWS or sys.platform == "darwin"
# Порог, после которого включаем префикс \\?\ для длинных путей
WIN_LONG_PATH_THRESHOLD = 240

APP_VERSION = "3.7.0"

# ── Общие лимиты (единое место для CLI, Web UI и pipeline) ──────────────────

# Больше 5 параллельных скачиваний через REST API — Яндекс режет по rate limit.
MAX_DISK_WORKERS = 5
# Воркеры безлимита качают ZIP-пачки — это тяжелее для серверов архивации.
MAX_UNLIM_WORKERS = 6
DEFAULT_UNLIM_BATCH = 25
MAX_UNLIM_BATCH = 80

# ── Страховочные превью ─────────────────────────────────────────────────────
# Пока оригинал фото лежит на молчащем сервере Яндекса, сохраняем его превью
# (JPEG до 1280 px) — чтобы у человека было хоть что-то уже сейчас.
PREVIEW_DIRNAME = "_превью"
# Папки и файлы, скачанные по публичным ссылкам: <папка скачивания>/_ссылки/<имя ссылки>
LINKS_DIRNAME = "_ссылки"
# Копии, которые проверка скачанного нашла испорченными: «Заменить повреждённые» не затирает их,
# а перекладывает сюда — вдруг это правка самого человека (повёрнутое фото, исправленный документ)
SET_ASIDE_DIRNAME = "_заменённые"


def previews_enabled() -> bool:
    """Превью включены, пока YADISK_PREVIEWS не выключен явно (0/false/no/off)."""
    return os.environ.get("YADISK_PREVIEWS", "1").strip().lower() not in ("0", "false", "no", "off")


def preview_path_for(download_dir: str, original_path: str) -> str:
    """<папка>/_превью/<путь оригинала относительно папки>.jpg — рядом не перепутать с оригиналом."""
    base_dir = _strip_long_prefix(download_dir)
    orig = _strip_long_prefix(original_path)
    try:
        rel = os.path.relpath(orig, base_dir)
    except ValueError:  # другой диск на Windows
        rel = os.path.basename(orig)
    if rel.startswith(".."):
        rel = os.path.basename(orig)
    sub_dir, fname = os.path.split(rel)
    # Запас на ".jpg" (4) и временный ".part" (5) в fetch_preview: имя не превысит MAX_NAME_LEN
    if name_len(fname + ".jpg") > MAX_NAME_LEN - 5:
        fname = name_with_tag(fname, f"_{short_hash(orig)}", MAX_NAME_LEN - 9) + ".jpg"
    else:
        fname = fname + ".jpg"
    return os.path.join(base_dir, PREVIEW_DIRNAME, sub_dir, fname) if sub_dir else os.path.join(base_dir, PREVIEW_DIRNAME, fname)


def move_file(src: str, dst: str) -> None:
    """Переносит файл в пределах диска переименованием.

    shutil.move, не сумев переименовать открытый в другой программе файл (Windows), копирует его
    и только потом спотыкается об удаление: рядом остаётся лишняя копия, и так при каждой попытке.
    Копирование — только между разными дисками.
    """
    try:
        os.rename(src, dst)
    except OSError as e:
        if e.errno != errno.EXDEV and getattr(e, "winerror", None) != 17:  # ERROR_NOT_SAME_DEVICE
            raise
        shutil.move(src, dst)


def set_aside(download_dir: str, path: str) -> str | None:
    """Перекладывает файл в <папка скачивания>/_заменённые/<тот же путь>; занятое имя получает « (2)».

    Возвращает новый путь. None — перекладывать нечего: файла нет, на его месте папка, или он лежит
    вне папки скачивания (её сменили после скачивания — новая копия ляжет в новую папку и старую
    не заденет). OSError — переложить не вышло (файл открыт в другой программе, нет прав).
    """
    base_dir = _strip_long_prefix(download_dir)
    src = _strip_long_prefix(path)
    try:
        rel = os.path.relpath(src, base_dir)
    except ValueError:  # другой диск на Windows
        return None
    if rel.split(os.sep, 1)[0] in (os.curdir, os.pardir) or not os.path.isfile(to_long_path(src)):
        return None
    target = os.path.join(base_dir, SET_ASIDE_DIRNAME, rel)
    os.makedirs(to_long_path(os.path.dirname(target)), exist_ok=True)
    folder, fname = os.path.split(target)
    cand, n = target, 1
    while os.path.lexists(to_long_path(cand)):
        n += 1
        cand = os.path.join(folder, name_with_tag(fname, f" ({n})", MAX_NAME_LEN))
    move_file(to_long_path(src), to_long_path(cand))
    return cand


def remove_preview(preview_path: str | None, download_dir: str) -> bool:
    """Удаляет страховочное превью, когда оригинал уже сохранён. True — превью больше нет.

    Трогает только записанный в базе путь внутри <download_dir>/_превью (и после
    разворота ссылок и junction тоже) и только файл .jpg. Если папку скачивания сменили,
    превью лежит в «_превью» прежней папки — тогда граница та «_превью», где оно лежит.
    Опустевшие подпапки до _превью убирает, саму _превью и чужие файлы — никогда.
    Не бросает: False — путь чужой или файл не удалился (например, открыт в программе
    просмотра); запись в базе тогда остаётся, и уборка попробует снова при следующем запуске.
    """
    if not preview_path:
        return True
    if not download_dir:
        return False
    try:
        root = os.path.abspath(os.path.join(_strip_long_prefix(download_dir), PREVIEW_DIRNAME))
        target = os.path.abspath(_strip_long_prefix(preview_path))
        if not is_inside(target, root):
            root = _own_previews_root(target) or root
        if not target.lower().endswith(".jpg") or not is_inside(target, root):
            return False
        long_target = to_long_path(target)  # без \\?\ realpath глубокого пути в Windows падает
        if not is_inside(_strip_long_prefix(os.path.realpath(long_target)),
                       _strip_long_prefix(os.path.realpath(to_long_path(root)))):
            return False  # подпапка _превью ведёт ссылкой в другое место
        if os.path.lexists(long_target):
            if not os.path.isfile(long_target):
                return False  # там папка, а не наше превью
            os.remove(long_target)
    except (OSError, ValueError):
        return False
    _remove_empty_dirs(os.path.dirname(target), root)
    return True


def _own_previews_root(target: str) -> str | None:
    """Самая внешняя папка «_превью» на пути target — превью из прежней папки скачивания.

    Человек сменил папку (например, на внешний диск), а оригинал докачался уже в новую:
    превью осталось там, куда программа его записала, и убирать его надо там же.
    """
    head, parts = target, []
    while True:
        head, tail = os.path.split(head)
        if not tail:
            break
        parts.append((head, tail))
    for head, tail in reversed(parts):  # от корня диска вглубь
        if path_key(tail) == path_key(PREVIEW_DIRNAME):
            return os.path.join(head, tail)
    return None


def is_inside(path: str, root: str) -> bool:
    """path лежит внутри root, но не равен ему (регистр — как у файловой системы)."""
    p, r = path_key(path), path_key(root)
    try:
        return p != r and os.path.commonpath([p, r]) == r
    except ValueError:  # разные диски на Windows
        return False


def _remove_empty_dirs(start: str, root: str) -> None:
    """Удаляет пустые папки от start вверх, не доходя до root. Первая непустая — стоп."""
    d = start
    while is_inside(d, root):
        try:
            os.rmdir(to_long_path(d))
        except FileNotFoundError:
            pass  # её уже нет — выше могут быть пустые
        except OSError:
            return  # в папке есть файлы (или она занята) — значит, и выше не пусто
        d = os.path.dirname(d)


@contextmanager
def keep_awake() -> Iterator[None]:
    """Не даёт компьютеру уснуть, пока идёт скачивание (Windows и macOS).

    На Windows флаг действует для вызывающего потока — звать из потока, который живёт
    всё время скачивания. Экран при этом гаснуть может, засыпать система — нет.
    """
    caffeinate = None
    if IS_WINDOWS:
        try:
            import ctypes
            ctypes.windll.kernel32.SetThreadExecutionState(0x80000000 | 0x00000001)  # CONTINUOUS | SYSTEM
        except Exception:  # noqa: BLE001 — не получилось — просто качаем дальше
            pass
    elif sys.platform == "darwin":
        try:
            caffeinate = subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())],
                                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:  # noqa: BLE001
            caffeinate = None
    try:
        yield
    finally:
        if IS_WINDOWS:
            try:
                import ctypes
                ctypes.windll.kernel32.SetThreadExecutionState(0x80000000)
            except Exception:  # noqa: BLE001
                pass
        if caffeinate is not None:
            try:
                caffeinate.terminate()
                caffeinate.wait(timeout=2)
            except subprocess.TimeoutExpired:
                try:
                    caffeinate.kill()
                    caffeinate.wait(timeout=2)
                except (subprocess.TimeoutExpired, OSError):
                    pass
            except OSError:
                pass


# ── Выбор папок Диска ───────────────────────────────────────────────────────

# Корзину не сканируем и выбрать не даём
SKIP_PATH_PREFIXES = ("disk:/Корзина", "disk:/Trash")
# Все выбранные папки уходят аргументами в `main.py scan`, а командная строка
# Windows ограничена 32 767 символами: 50 × 400 с запасом в неё помещаются
MAX_DISK_FOLDERS = 50
MAX_DISK_FOLDER_LEN = 400


def to_disk_path(path: str) -> str:
    """Приводит путь к виду 'disk:/foo/bar' — так пути возвращает API."""
    if path.startswith("disk:"):
        return path
    if path.startswith("/"):
        return "disk:" + path
    return "disk:/" + path


def in_trash(path: str) -> bool:
    """Путь лежит в корзине (папки вроде «Корзина2» не задевает)."""
    norm = to_disk_path(path)
    return any(norm == p or norm.startswith(p + "/") for p in SKIP_PATH_PREFIXES)


def path_in_folders(path: str, folders: Iterable[str]) -> bool:
    """Путь совпадает с одной из папок или лежит внутри неё. «Фото2» не входит в «Фото»."""
    return any(path == f or path.startswith(f + "/") for f in folders)


def normalize_disk_folders(paths: Iterable[str]) -> list[str]:
    """Чистит выбор папок: вид 'disk:/…', без хвостового '/', дублей и вложенных.

    Папка внутри уже выбранной лишняя: родитель и так скачается целиком.
    Ошибки — ValueError с текстом, который можно показать человеку.
    """
    clean: set[str] = set()
    for raw in paths:
        if not isinstance(raw, str):
            raise ValueError("Непонятный путь к папке")
        text = raw.strip()
        if not text:
            continue
        if any(ord(ch) < 32 for ch in text):
            raise ValueError("Непонятный путь к папке")
        parts = [p for p in to_disk_path(text).removeprefix("disk:").split("/") if p]
        if not parts:
            raise ValueError("Чтобы скачать весь Диск, выберите «Весь Диск»")
        path = "disk:/" + "/".join(parts)
        if in_trash(path):
            raise ValueError("Корзину скачать нельзя")
        if len(path) > MAX_DISK_FOLDER_LEN:
            raise ValueError(f"Слишком длинный путь к папке: {path.removeprefix('disk:')[:60]}…")
        clean.add(path)
    kept: list[str] = []
    for path in sorted(clean, key=lambda p: (len(p), p)):
        if not path_in_folders(path, kept):
            kept.append(path)
    if len(kept) > MAX_DISK_FOLDERS:
        raise ValueError(f"Можно выбрать не больше {MAX_DISK_FOLDERS} папок — "
                         f"отметьте папки уровнем выше")
    return sorted(kept, key=lambda p: (p.casefold(), p))


def encode_disk_folders(paths: Iterable[str]) -> str:
    r"""Выбор папок → строка для .env.

    JSON, а не запятые: в именах папок бывают запятые. '$' прячем в $ —
    python-dotenv подставляет ${…} даже внутри одинарных кавычек.
    """
    return json.dumps(list(paths), ensure_ascii=False).replace("$", "\\u0024")


def decode_disk_folders(raw: str | None) -> list[str] | None:
    """Строка из .env → список папок. Пусто или испорчено — None: качаем весь Диск."""
    text = (raw or "").strip()
    if not text:
        return None
    try:
        data = json.loads(text)
        if not isinstance(data, list):
            return None
        return normalize_disk_folders(data) or None
    except ValueError:
        return None


# ── Коды выхода скриптов (их читают Rescue в webapp/rescue.py и фронтенд) ──
EXIT_OK = 0
EXIT_PARTIAL = 1      # скачивание закончилось, часть файлов упала
EXIT_AUTH = 2         # токен или cookies действительно недействительны
EXIT_OUTAGE = 3       # Яндекс не отвечает или отказывает — повторить позже
EXIT_DISK_FULL = 4    # локальный диск переполнен или недоступен для записи
EXIT_DEFERRED = 5     # всё доступное скачано, остальное лежит на молчащих серверах Яндекса
EXIT_OVERDRAFT = 6    # Диск переполнен: Яндекс закрыл программам доступ по ключу (нужна подписка)
EXIT_INTERRUPTED = 130

# Web UI ставит её своим процессам. Подсказки «запустите снова» и «--wait» нужны только
# в консоли: под Web UI раунды повторов ведёт сам интерфейс
UNDER_WEBUI_ENV = "YADISK_WEBUI"


def under_webui() -> bool:
    """Скрипт запущен из Web UI, а не человеком в консоли."""
    return os.environ.get(UNDER_WEBUI_ENV) == "1"


def retry_every_sec() -> int:
    """Пауза между раундами повторов отложенных файлов: 30 минут.

    Общая для Web UI и консольного --wait. YADISK_RETRY_EVERY_SEC — для живых проверок.
    """
    return safe_int(os.environ.get("YADISK_RETRY_EVERY_SEC"), 1800, 60, 24 * 3600)

# ── Расширения файлов по категориям ─────────────────────────────────────────

PHOTO_EXTS = {
    ".jpg", ".jpeg", ".png", ".heic", ".heif", ".webp", ".gif",
    ".bmp", ".tiff", ".tif", ".raw", ".arw", ".cr2", ".nef", ".dng", ".orf",
}
VIDEO_EXTS = {
    ".mp4", ".mov", ".avi", ".mkv", ".m4v", ".webm", ".3gp", ".3g2",
    ".mpg", ".mpeg", ".wmv", ".flv", ".vob", ".mts", ".m2ts",
}
AUDIO_EXTS = {
    ".mp3", ".wav", ".m4a", ".flac", ".ogg", ".oga", ".aac", ".wma",
    ".opus", ".aiff", ".alac",
}
DOC_EXTS = {
    ".doc", ".docx", ".pdf", ".txt", ".rtf", ".odt",
    ".xls", ".xlsx", ".ods", ".csv",
    ".ppt", ".pptx", ".odp",
}
ARCHIVE_EXTS = {
    ".zip", ".rar", ".7z", ".tar", ".gz", ".bz2", ".xz", ".iso",
    ".cab", ".tgz", ".tbz", ".lz", ".lzma",
}
PROGRAM_EXTS = {
    ".exe", ".dll", ".msi", ".bat", ".cmd", ".sys", ".com",
    ".scr", ".vbs", ".ps1", ".sh", ".jar",
}
MEDIA_EXTS = PHOTO_EXTS | VIDEO_EXTS

CATEGORIES = {
    "photos": PHOTO_EXTS,
    "videos": VIDEO_EXTS,
    "audio": AUDIO_EXTS,
    "documents": DOC_EXTS,
    "archives": ARCHIVE_EXTS,
    "programs": PROGRAM_EXTS,
}

CATEGORY_LABELS = {
    "photos": "Фото",
    "videos": "Видео",
    "audio": "Аудио",
    "documents": "Документы",
    "archives": "Архивы",
    "programs": "Программы",
    "other": "Прочее",
}

# Директории-назначения для organize.py
DIR_PHOTO = "Фото"
DIR_VIDEO = "Видео"
DIR_DOC = "Документы"
DIR_ARCHIVE = "Архивы"
DIR_PROGRAM = "Программы"
DIR_AUDIO = "Аудио"
DIR_OTHER = "Прочее"
DIR_DUP = "_duplicates"

# Маппинг категория → имя DIR_*
_CATEGORY_TO_DIR = {
    "photos": DIR_PHOTO,
    "videos": DIR_VIDEO,
    "audio": DIR_AUDIO,
    "documents": DIR_DOC,
    "archives": DIR_ARCHIVE,
    "programs": DIR_PROGRAM,
    "other": DIR_OTHER,
}


def categorize(path: str) -> str:
    """Определяет категорию файла по расширению."""
    ext = os.path.splitext(path)[1].lower()
    for cat, exts in CATEGORIES.items():
        if ext in exts:
            return cat
    return "other"


def is_media(path: str) -> bool:
    """Проверяет, является ли файл медиа (фото или видео) по расширению."""
    ext = os.path.splitext(path)[1].lower()
    return ext in MEDIA_EXTS


def classify_dir(path: str) -> str:
    """Определяет целевую директорию (Фото, Видео, ...) для файла по расширению."""
    return _CATEGORY_TO_DIR.get(categorize(path), DIR_OTHER)


# ── Санитизация путей ────────────────────────────────────────────────────────


@lru_cache(maxsize=4096)
def _sanitize_component_cached(name: str, is_windows: bool, max_name_len: int) -> str:
    if not name:
        return "_"
    cleaned = []
    for ch in name:
        if ch in _WIN_FORBIDDEN or ord(ch) < 32:
            cleaned.append("_")
        else:
            cleaned.append(ch)
    out = "".join(cleaned).rstrip(" .")  # Windows не любит хвостовые пробелы и точки
    if not out or out in (".", ".."):
        out = "_"
    # Зарезервированные имена: «CON .txt» Windows тоже считает устройством
    stem = out.split(".", 1)[0].rstrip(" ").upper()
    if stem in _WIN_RESERVED:
        out = "_" + out
    if name_len(out) > max_name_len:
        # Такое имя не создать ни на одной системе — укорачиваем. Хеш полного имени: два длинных
        # имени с общим началом не сольются в одно. Запас — под хвосты, которые допишет программа
        out = name_with_tag(out, "_" + _short_hash(name), max_name_len - 16)
    return out


def sanitize_component(name: str) -> str:
    """Чистит ОДИН компонент пути (имя файла или папки) от запрещённых символов."""
    return _sanitize_component_cached(name, IS_WINDOWS, MAX_NAME_LEN)


def name_len(name: str) -> int:
    """Длина имени по меркам файловой системы: знаки UTF-16 на Windows, байты UTF-8 — на остальных."""
    if IS_WINDOWS:
        return len(name.encode("utf-16-le", "surrogatepass")) // 2
    return len(name.encode("utf-8", "surrogateescape"))


def name_with_tag(name: str, tag: str = "", limit: int = MAX_NAME_LEN) -> str:
    """Имя с хвостом tag перед расширением: «отчёт.pdf» + «_a1b2c3» → «отчёт_a1b2c3.pdf».

    Не длиннее limit (name_len): лишнее срезается с конца основной части имени, тип файла остаётся.
    """
    stem, ext = os.path.splitext(name)
    out = f"{stem}{tag}{ext}"
    if name_len(out) <= limit:
        return out
    if name_len(ext) > 16:  # «расширение» в 17+ знаков — часть имени, а не тип файла
        stem, ext = name, ""
    room = limit - name_len(tag + ext)
    while stem and name_len(stem) > room:
        stem = stem[:-1]
    return f"{stem.rstrip(' .')}{tag}{ext}"


def sanitize_remote_path(remote_path: str) -> str:
    """Превращает /disk/foo:bar/file?.jpg → foo_bar/file_.jpg (относительный путь)."""
    p = remote_path.removeprefix("disk:").lstrip("/")
    parts = [sanitize_component(part) for part in p.split("/") if part]
    return "/".join(parts)


def remote_parts(remote_path: str) -> tuple[list[str], list[str]]:
    """Части пути на Диске (без 'disk:' и пустых частей): как есть и после санитизации."""
    raw = [part for part in remote_path.removeprefix("disk:").split("/") if part]
    return raw, [sanitize_component(part) for part in raw]


def remote_path_is_clean(remote_path: str) -> bool:
    """Путь ложится на диск как есть: ни одну его часть не пришлось чистить."""
    raw, clean = remote_parts(remote_path)
    return raw == clean


def legacy_local_path(download_dir: str, remote_path: str) -> str | None:
    """Путь по правилу до 2.3.1 — если он отличается от нынешнего, иначе None.

    Раньше хеш дописывался к имени файла, даже если чистить пришлось только папку
    («Встреча: итоги/SomeDox.docx» → «Встреча_ итоги/SomeDox_a1b2c3.docx»). Такой файл
    может уже лежать на диске: его надо узнать, а не скачать второй раз под новым именем.
    """
    raw, clean = remote_parts(remote_path)
    if raw == clean or raw[-1:] != clean[-1:]:
        return None
    return resolve_local_path(download_dir, remote_path)  # без набора — прежнее правило


def resolve_download_dir(value: str | os.PathLike | None, base: str | os.PathLike) -> str:
    """Абсолютный путь папки скачивания из настройки DOWNLOAD_DIR.

    Пустое значение — папка `downloads` внутри приложения (`base`). Относительный
    путь (`downloads`, `backup/файлы`) разрешается относительно `base`, а не текущего
    каталога, — приложение, скопированное на внешний диск, качает в свою папку на
    любом компьютере. Абсолютный путь возвращается как есть.
    """
    import ntpath

    base_str = os.fspath(base)
    text = (os.fspath(value) if value is not None else "").strip()
    if not text:
        return os.path.abspath(os.path.join(base_str, "downloads"))
    if os.path.isabs(text) or ntpath.isabs(text):
        return os.path.normpath(text)
    return os.path.abspath(os.path.join(base_str, text))


def ensure_dir(path: str | os.PathLike) -> None:
    """Создаёт директорию и все родительские, если их нет."""
    os.makedirs(to_long_path(str(path)), exist_ok=True)


def to_long_path(path: str | os.PathLike[str]) -> str:
    r"""Для Windows — добавляет префикс \\?\ если путь длинный.
    На других платформах возвращает тот же путь строкой.
    """
    if not IS_WINDOWS:
        # Всегда строка, как и на Windows: с Path вызывающий код падал на .startswith (миниатюры — ошибка 500)
        return os.fspath(path)
    abs_path = os.path.abspath(path)
    # Windows считает длину в UTF-16: эмодзи — две единицы, а len() Python — одна
    extra = 0 if abs_path.isascii() or max(abs_path) <= "\uffff" else sum(c > "\uffff" for c in abs_path)
    if len(abs_path) + extra < WIN_LONG_PATH_THRESHOLD:
        return abs_path
    if abs_path.startswith("\\\\?\\"):
        return abs_path
    # UNC-пути (\\server\share\...) требуют другой префикс
    if abs_path.startswith("\\\\"):
        return "\\\\?\\UNC\\" + abs_path[2:]
    return "\\\\?\\" + abs_path


def _strip_long_prefix(path: str) -> str:
    r"""Обратное к to_long_path: \\?\C:\a → C:\a, \\?\UNC\srv\a → \\srv\a."""
    if path.startswith("\\\\?\\UNC\\"):
        return "\\\\" + path[8:]
    if path.startswith("\\\\?\\"):
        return path[4:]
    return path


def short_hash(remote_path: str, n: int = 6) -> str:
    """Короткий устойчивый хеш пути — хвост имени, когда имя пришлось чистить или оно занято."""
    return hashlib.sha256(remote_path.encode("utf-8", errors="replace")).hexdigest()[:n]


_short_hash = short_hash  # прежнее имя


def path_key(path: str) -> str:
    r"""Ключ занятого пути: пути, которые ФС считает одним файлом, дают один ключ.

    На Windows 'D:/YAD-bak\a_b\x.txt' и 'D:\YAD-bak\A_B\x.txt' — один и тот же файл. На macOS
    к тому же «ё» одной буквой и «е» с двумя точками (NFC и NFD) — одно имя.
    """
    p = os.path.normpath(_strip_long_prefix(path))
    if sys.platform == "darwin":
        p = unicodedata.normalize("NFC", p)
    return p.lower() if CASE_INSENSITIVE_PATHS else p


def resolve_local_path(
    download_dir: str,
    remote_path: str,
    existing_paths: set[str] | None = None,
) -> str:
    """Собирает локальный путь для удалённого файла с санитизацией и поддержкой длинных путей.

    Если при санитизации изменилось имя самого файла (были запрещённые символы вроде : ? * или
    зарезервированные имена), добавляет короткий детерминированный хеш remote_path для
    исключения коллизий (a:b.jpg vs a?b.jpg vs a_b.jpg).

    С набором занятых путей existing_paths (ключи path_key) хеш получает только такой файл или
    путь, который уже занят. Если чистить пришлось только папку, имена файлов внутри остаются
    прежними: «Встреча: итоги/SomeDox.docx» → «Встреча_ итоги/SomeDox.docx» — ссылки между
    файлами проекта не ломаются. Без набора столкновения не видны, поэтому хеш, как до 2.3.1,
    добавляется при любой чистке пути (ссылки public_download, запасной путь downloader).
    """
    raw_parts, clean_parts = remote_parts(remote_path)
    if existing_paths is None:
        changed = raw_parts != clean_parts
    else:
        changed = raw_parts[-1:] != clean_parts[-1:]
    if clean_parts and changed:
        clean_parts[-1] = name_with_tag(clean_parts[-1], f"_{_short_hash(remote_path)}")

    rel = "/".join(clean_parts)
    local = os.path.join(download_dir, rel.replace("/", os.sep))

    if existing_paths is not None:
        if path_key(local) in existing_paths:
            folder, name = os.path.split(local)
            h = _short_hash(remote_path)
            local, n = os.path.join(folder, name_with_tag(name, f"_{h}")), 1
            while path_key(local) in existing_paths:  # занято и имя с хешем — почти невозможно
                n += 1
                local = os.path.join(folder, name_with_tag(name, f"_{h}_{n}"))
        existing_paths.add(path_key(local))

    return local


def part_path_for(local_path: str) -> str:
    """Где качать файл до проверки: в той же папке, под именем, которого не бывает у файлов Диска.

    «имя.part» совпадало с настоящим файлом той же папки (недокачанная загрузка браузера
    «видео.mp4.part») и затирало его, а к длинному имени хвост «.part» добавлял лишние знаки.
    """
    return os.path.join(os.path.dirname(local_path), f".yadisk-{_short_hash(local_path, 16)}.part")


_PART_NAME_RE = re.compile(r"\.yadisk-[0-9a-f]{16}\.part")
# Временный файл, который столько времени никто не трогал, брошен сбоем или выключением
STALE_PART_SEC = 86_400.0


def is_stale_part(entry: os.DirEntry[str]) -> bool:
    """Наш временный файл (точное имя part_path_for), брошенный больше суток назад: его можно убрать.

    Скачивание убирает остаток само, когда снова берётся за тот же файл. Если файл исчез с Диска
    или лёг под другим именем, убрать остаток больше некому, а весит он бывает гигабайты.
    Чужие «.part» (недокачанное браузером) — не наши, их не трогаем.
    """
    if not _PART_NAME_RE.fullmatch(entry.name):
        return False
    try:
        st = entry.stat(follow_symlinks=False)
    except OSError:
        return False
    # Дату с Яндекса временный файл получает ещё до переименования: одного mtime мало
    return stat.S_ISREG(st.st_mode) and time.time() - max(st.st_mtime, st.st_ctime) > STALE_PART_SEC


def safe_int(val: object, default: int = 4, min_val: int = 1, max_val: int = 16) -> int:
    """Безопасный парсер целых чисел с дефолтом и ограничением диапазона."""
    try:
        n = int(val)  # type: ignore[arg-type]
        return max(min_val, min(max_val, n))
    except (ValueError, TypeError):
        return default


# ── Проверка безопасности целевой папки ─────────────────────────────────────

_WIN_SYSTEM_DIR_RE = re.compile(
    r"^[a-z]:\\(windows|program files|program files \(x86\)|programdata"
    r"|\$recycle\.bin|users\\all users)(\\|$)"
)
_WIN_USERS_ROOT_RE = re.compile(r"^[a-z]:\\users\\?$")
_WIN_DEVICE_PREFIX_RE = re.compile(r"^(?:\\\\\.\\|\\+\?\?\\|//\./|/+\?\?/)", re.IGNORECASE)
_WIN_UNC_PREFIX_RE = re.compile(r"^(?:\\\\\?\\unc\\|\\\\|//)", re.IGNORECASE)
_WIN_SYSTEM_ENV_VARS = ("SystemRoot", "ProgramFiles", "ProgramFiles(x86)", "ProgramData")
_POSIX_SYSTEM_DIRS = (
    "/etc", "/private/etc", "/usr", "/bin", "/sbin", "/var", "/lib",
    "/system", "/library", "/applications", "/boot", "/dev", "/proc", "/sys", "/root",
)
_POSIX_USERS_ROOTS = frozenset({"/home", "/users"})
_UNC_ROOT_RE = re.compile(r"^\\\\[^\\]+\\[^\\]+\\?$")


def _is_drive_root(path: str) -> bool:
    return (len(path) <= 3 and path.endswith((":\\", ":/"))) or bool(_UNC_ROOT_RE.match(path.replace("/", "\\")))


def _check_forbidden_path(cand: str, original: str) -> str | None:
    """Проверяет один нормализованный абсолютный путь против корней, HOME и системных папок."""
    norm = cand.lower().replace("/", "\\")
    if _is_drive_root(cand) or norm in ("\\", "/"):
        return "Нельзя использовать корень диска целиком (укажите конкретную папку)"
    if _WIN_USERS_ROOT_RE.match(norm):
        return "Нельзя использовать общую папку профилей целиком (укажите конкретную папку бэкапа)"
    home_dir = os.path.expanduser("~")
    if home_dir and home_dir != "~":
        home_norm = os.path.abspath(home_dir).lower().replace("/", "\\")
        if norm == home_norm:
            return (
                "Нельзя использовать домашнюю папку пользователя целиком "
                "(укажите конкретную папку бэкапа)"
            )
    for var in _WIN_SYSTEM_ENV_VARS:
        val = os.environ.get(var)
        if val:
            val_norm = os.path.abspath(val).lower().replace("/", "\\")
            if norm == val_norm or norm.startswith(val_norm + "\\"):
                return f"Системная папка запрещена: {val}"
    if _WIN_SYSTEM_DIR_RE.match(norm):
        return f"Системная папка запрещена: {original}"
    norm_posix = cand.replace("\\", "/").lower().rstrip("/") or "/"
    if norm_posix in _POSIX_USERS_ROOTS:
        return "Нельзя использовать общую папку профилей целиком (укажите конкретную папку бэкапа)"
    for bad in _POSIX_SYSTEM_DIRS:
        if norm_posix == bad or norm_posix.startswith(bad + "/"):
            return f"Системная папка запрещена: {bad}"
    return None


def is_safe_dir(path: str, *, must_exist: bool = False, allow_unc: bool = False) -> tuple[bool, str]:
    r"""Проверяет, можно ли использовать папку как цель скачивания или сортировки.

    Запрещены:
    - пустые или относительные пути
    - корни дисков (C:\, D:\, /, \\server\share)
    - домашняя папка пользователя целиком (C:\Users\username или /home/user) и корни профилей (C:\Users, /home, /Users)
    - системные папки (Windows, Program Files, ProgramData, Recycle Bin, /etc, /usr, ...)
    - Windows device paths (\\.\, \??\, \\??\) и сетевые UNC-пути (по умолчанию)
    - симлинки и junction, ведущие в запрещённые папки

    must_exist=False — папку можно создать: достаточно, чтобы существовал
    ближайший существующий предок (целевая папка скачивания).
    must_exist=True — папка обязана существовать (сортировка organize).
    """
    if not path or not path.strip():
        return False, "Пустой путь"
    # Путь ложится в .env: управляющие символы ломают файл, а ${…} python-dotenv подставил бы
    # при чтении — программа писала бы в другую папку, не в проверенную
    if any(ord(ch) < 32 for ch in path) or "${" in path:
        return False, "Недопустимые символы в пути"
    raw_stripped = path.strip()
    if _WIN_DEVICE_PREFIX_RE.match(raw_stripped):
        return False, "Недопустимый системный путь устройства"
    raw_lower = raw_stripped.lower()
    is_unc = raw_lower.startswith("\\\\?\\unc\\") or (
        bool(_WIN_UNC_PREFIX_RE.match(raw_stripped)) and not raw_lower.startswith("\\\\?\\")
    )
    if not allow_unc and is_unc:
        return False, "Сетевые UNC-пути (\\\\server\\share) не поддерживаются — подключите диск как букву (например Z:\\)"
    # Префикс длинных путей Windows не должен обходить проверки: \\?\C:\Windows — это C:\Windows
    p_str = _strip_long_prefix(raw_stripped)
    raw_norm = p_str.lower().replace("/", "\\")

    # Текстовые проверки Windows-путей — до is_absolute(), чтобы 'C:\' и 'C:\Windows'
    # отклонялись одинаково на любой платформе (CI гоняет тесты и на Linux)
    if _is_drive_root(raw_norm):
        return False, "Нельзя использовать корень диска целиком (укажите конкретную папку)"
    if _WIN_USERS_ROOT_RE.match(raw_norm):
        return False, "Нельзя использовать общую папку профилей целиком (укажите конкретную папку бэкапа)"
    if _WIN_SYSTEM_DIR_RE.match(raw_norm):
        return False, f"Системная папка запрещена: {p_str}"

    try:
        if not Path(p_str).is_absolute():
            return False, "Путь должен быть абсолютным"
        abs_path = os.path.abspath(p_str)
    except (OSError, ValueError):
        return False, "Невалидный путь"

    err = _check_forbidden_path(abs_path, abs_path)
    if err:
        return False, err

    # Разворачиваем симлинки/junction: ссылка на C:\Windows или /etc не должна проходить проверку
    try:
        real_path = _strip_long_prefix(os.path.realpath(to_long_path(abs_path)))
    except OSError:
        real_path = abs_path
    if real_path != abs_path:
        err = _check_forbidden_path(real_path, abs_path)
        if err:
            return False, err

    if must_exist:
        if not os.path.isdir(to_long_path(abs_path)):
            return False, "Папка не существует"
        return True, "OK"

    # Папки ещё нет — должен существовать ближайший предок
    parent = Path(abs_path).parent
    while not os.path.exists(to_long_path(str(parent))) and parent != parent.parent:
        parent = parent.parent
    if not os.path.exists(to_long_path(str(parent))):
        return False, "Родительская директория недоступна"
    return True, "OK"


def is_safe_download_dir(path: str) -> tuple[bool, str]:
    """Проверка целевой папки скачивания (может ещё не существовать)."""
    return is_safe_dir(path, must_exist=False)


# ── Коллизии регистра на Windows ────────────────────────────────────────────


def avoid_case_collision(
    local_path: str,
    dir_cache: dict[str, set[str]] | None = None,
) -> str:
    """На Windows и macOS два файла foo.txt и FOO.txt — одно и то же.
    Если файл с таким именем (без учёта регистра) уже занят другим регистром — добавляем суффикс _1, _2 и т.д.
    Учитываем только реально существующие файлы.
    """
    if not CASE_INSENSITIVE_PATHS:
        return local_path
    if not os.path.lexists(to_long_path(local_path)):
        return local_path  # такого имени нет ни в каком регистре: папку можно не читать
    parent = os.path.dirname(local_path)
    name = os.path.basename(local_path)
    long_parent = to_long_path(parent) if parent else ""
    if not parent or not os.path.isdir(long_parent):
        return local_path
    cache_key = path_key(parent) if dir_cache is not None else ""
    existing = dir_cache.get(cache_key) if dir_cache is not None else None
    if existing is None:
        try:
            existing = set(os.listdir(long_parent))
        except OSError:
            return local_path
        if dir_cache is not None:
            dir_cache[cache_key] = existing
    if name in existing:
        return local_path
    existing_lower = {e.lower(): e for e in existing}
    if name.lower() not in existing_lower and dir_cache is not None:
        try:
            existing = set(os.listdir(long_parent))
        except OSError:
            return local_path
        dir_cache[cache_key] = existing
        if name in existing:
            return local_path
        existing_lower = {e.lower(): e for e in existing}
    if name.lower() in existing_lower:
        cand = _suffix_path(local_path, existing_lower)
        if dir_cache is not None and os.path.lexists(to_long_path(cand)) and os.path.basename(cand) not in existing:
            try:
                existing = set(os.listdir(long_parent))
            except OSError:
                return cand
            dir_cache[cache_key] = existing
            existing_lower = {e.lower(): e for e in existing}
            cand = _suffix_path(local_path, existing_lower)
        return cand
    return local_path


def _suffix_path(local_path: str, existing_lower: dict[str, str]) -> str:
    parent, name = os.path.split(local_path)
    i = 1
    while True:
        cand_name = name_with_tag(name, f"_{i}", MAX_NAME_LEN)
        if cand_name.lower() not in existing_lower:
            return os.path.join(parent, cand_name)
        i += 1


# ── SQLite ──────────────────────────────────────────────────────────────────


def sqlite_ro_uri(db_path: str | os.PathLike) -> str:
    """URI для read-only подключения к SQLite.

    Экранирует спецсимволы пути: '#' в URI начинает фрагмент, и sqlite молча
    открыл бы ПУСТУЮ базу вместо нашей (проверено на Windows-пути с решёткой).
    """
    return Path(db_path).resolve().as_uri() + "?mode=ro"


@contextmanager
def sqlite_tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Явная транзакция: BEGIN IMMEDIATE → COMMIT, при любой ошибке (вкл. COMMIT) — ROLLBACK.

    BEGIN IMMEDIATE сразу берёт блокировку на запись — в WAL-режиме это
    спасает от `database is locked` при нескольких писателях.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise


WAL_WAIT_SEC = 15.0  # базу держит соседний поток или другое окно программы: столько ждём


def switch_to_wal(conn: sqlite3.Connection) -> None:
    """Режим WAL: чтение и запись не мешают друг другу. Уже переключённую базу не трогает.

    Новую переводит первое открытие, и соседей SQLite в этот момент не ждёт (timeout не действует),
    а сразу отвечает «database is locked» — поэтому ждём сами.
    """
    deadline = time.monotonic() + WAL_WAIT_SEC
    while True:
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            return
        except sqlite3.OperationalError as e:
            if "locked" not in str(e).lower() or time.monotonic() >= deadline:
                raise
        time.sleep(0.05)


# ── Файлы и форматирование ──────────────────────────────────────────────────


def compute_md5(local_path: str, chunk: int = 1024 * 1024) -> str:
    """Считает MD5 локального файла стримом — не грузит файл целиком в память.

    MD5 здесь — контрольная сумма для сверки с Яндексом и поиска дубликатов, не защита.
    """
    h = hashlib.md5(usedforsecurity=False)
    path = to_long_path(local_path)
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(chunk), b""):
            h.update(block)
    return h.hexdigest()


def file_size_safe(local_path: str) -> int | None:
    """Размер локального файла или None если файла нет."""
    try:
        return os.path.getsize(to_long_path(local_path))
    except OSError:
        return None


def local_copy_matches(local_path: str, size: int | None, md5: str | None) -> bool:
    """Докачка: на месте уже лежит файл того же размера (и MD5, если он известен)."""
    existing = file_size_safe(local_path)
    if existing is None or size is None or existing != size:
        return False
    if not md5:
        return True
    try:
        return compute_md5(local_path).lower() == md5.lower()
    except OSError:
        return False


def remove_quiet(path: str) -> None:
    """Удаляет файл, если он есть. Ошибки глотает — это уборка, не бизнес-логика."""
    try:
        os.remove(to_long_path(path))
    except OSError:
        pass


# Ошибки записи, в которых виноват сам файл, а не диск: имя длиннее, чем разрешает файловая
# система, недопустимое для неё имя (Linux на FAT и SMB отвечает EINVAL) или файл больше 4 ГБ
# для FAT32. Такой файл не запишется в эту папку никогда, а остальные пишутся — качать дальше
LOCAL_FILE_ERRNOS = frozenset({errno.ENAMETOOLONG, errno.EINVAL, errno.EFBIG})
# На Windows виноват файл только при этих кодах Win32: недопустимое имя (123), слишком длинное
# имя или путь (206), файл больше, чем принимает диск (223). В EINVAL Python превращает любой код
# Win32 без своего errno: выдернутую флешку (1167), отвалившийся сетевой диск (64, 59, 121), сбой
# устройства (1117), print в закрытый вывод. Если считать их ошибкой файла, вся живая очередь
# уходит в ошибки, а не останавливается с «диск не принимает файлы»
WIN_FILE_ERRORS = frozenset({123, 206, 223})
# Ошибки локального диска: кончилось место или квота, нет прав, путь занят файлом, диск
# отключён или сбоит. Сколько ни повторяй запрос к Яндексу — они не пройдут.
LOCAL_DISK_ERRNOS = frozenset({
    errno.ENOSPC, errno.EACCES, errno.EPERM, errno.EROFS, errno.EEXIST,
    errno.EISDIR, errno.ENOTDIR, errno.ENOENT, errno.EIO,
    *(e for e in (getattr(errno, "EDQUOT", None),) if e is not None),
}) | LOCAL_FILE_ERRNOS


def is_local_disk_error(exc: BaseException) -> bool:
    """OSError локальной файловой системы (не сеть): место, права, отсутствующий диск, имя файла."""
    return (
        isinstance(exc, OSError)
        and not isinstance(exc, (ConnectionError, TimeoutError))
        and getattr(exc, "errno", None) in LOCAL_DISK_ERRNOS
    )


def is_local_file_error(exc: BaseException) -> bool:
    """Локальная ошибка из-за самого файла: диск тут ни при чём, остальные файлы запишутся.

    На Windows решает код Win32 (WIN_FILE_ERRORS), а не errno: EINVAL там значит что угодно.
    Ошибка без кода Win32 (open и write идут через библиотеку C) с EINVAL — тоже диск.
    """
    if not is_local_disk_error(exc):
        return False
    code = getattr(exc, "errno", None)
    if IS_WINDOWS:
        if getattr(exc, "winerror", None) in WIN_FILE_ERRORS:
            return True
        return code != errno.EINVAL and code in LOCAL_FILE_ERRNOS
    return code in LOCAL_FILE_ERRNOS


def local_error_kind(exc: BaseException) -> str:
    """Вид сбоя записи для строки «вид | текст»: local_file — виноват файл, local_disk — диск."""
    return "local_file" if is_local_file_error(exc) else "local_disk"


def is_sqlite_disk_error(exc: BaseException) -> bool:
    """sqlite не смог записать базу: кончилось место, диск отвалился или только чтение.

    Это та же «проблема локального диска», что и у файлов, — код выхода 4, а не падение.
    """
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    text = str(exc).lower()
    return any(t in text for t in ("disk is full", "disk i/o error", "readonly database",
                                   "unable to open database"))


# ── Файловая система папки скачивания ───────────────────────────────────────

# На FAT не записать файл больше 4 ГБ, даже если место есть. Так часто размечены флешки
# и внешние диски для телевизоров; Windows тогда отвечает «на диске нет места»
_FAT_FILESYSTEMS = frozenset({"fat", "fat12", "fat16", "fat32", "vfat", "msdos"})


# Самый большой файл, который принимает FAT32
FAT_MAX_FILE_BYTES = 4 * 1024 ** 3 - 1


def is_fat_filesystem(fs: str | None) -> bool:
    return bool(fs) and fs.strip().lower() in _FAT_FILESYSTEMS


def too_big_for_folder(folder: str, size: int | None) -> str | None:
    """Почему файл такого размера не записать в эту папку (FAT32 и файл больше 4 ГБ), иначе None.

    Проверка до скачивания: иначе гигабайты качались бы впустую, а запись падала бы в самом конце.
    """
    if not size or size <= FAT_MAX_FILE_BYTES:
        return None
    fs = filesystem_type(folder)
    if not is_fat_filesystem(fs):
        return None
    return (f"файл {human_bytes(size)} больше 4 ГБ, а папка для файлов — на диске {fs}: такой файл "
            f"туда не записать. Выберите в настройках папку на диске NTFS или exFAT")


def fs_type_from_mounts(path: str, mounts: str) -> str | None:
    """Тип файловой системы для path по тексту /proc/mounts: самая длинная точка монтирования."""
    best, fs = None, None
    for line in mounts.splitlines():
        fields = line.split()
        if len(fields) < 3:
            continue
        # Пробелы и прочее в точке монтирования записаны восьмеричными кодами: \040
        mount = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), fields[1])
        inside = path == mount or path.startswith(mount.rstrip("/") + "/")
        if inside and (best is None or len(mount) > len(best)):
            best, fs = mount, fields[2]
    return fs


def filesystem_type(path: str) -> str | None:
    """Файловая система тома, где лежит папка path: NTFS, exFAT, FAT32, vfat… None — не узнать.

    Папки может ещё не быть — смотрим ближайшую существующую. На macOS не определяем.
    """
    try:
        p = os.path.abspath(_strip_long_prefix(path))
        while not os.path.exists(to_long_path(p)):
            parent = os.path.dirname(p)
            if parent == p:
                return None
            p = parent
        if IS_WINDOWS:
            return _windows_fs_type(to_long_path(p))
        if sys.platform.startswith("linux"):
            with open("/proc/mounts", encoding="utf-8", errors="replace") as f:
                return fs_type_from_mounts(os.path.realpath(p), f.read())
    except (OSError, ValueError):
        return None
    return None


_WIN_KERNEL32 = None


def _windows_fs_type(path: str) -> str | None:
    global _WIN_KERNEL32
    import ctypes
    from ctypes import wintypes

    if _WIN_KERNEL32 is None:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.GetVolumePathNameW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
        k32.GetVolumePathNameW.restype = wintypes.BOOL
        k32.GetVolumeInformationW.argtypes = [
            wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD),
            wintypes.LPWSTR, wintypes.DWORD,
        ]
        k32.GetVolumeInformationW.restype = wintypes.BOOL
        _WIN_KERNEL32 = k32
    volume = ctypes.create_unicode_buffer(1024)
    if not _WIN_KERNEL32.GetVolumePathNameW(path, volume, len(volume)):
        return None
    name = ctypes.create_unicode_buffer(64)
    if not _WIN_KERNEL32.GetVolumeInformationW(volume.value, None, 0, None, None, None, name, len(name)):
        return None
    return name.value or None


def ensure_utf8_stdio() -> None:
    """Переключает stdout/stderr в UTF-8 с errors='replace' — без падений на суррогатах и крякозябр."""
    for stream in (sys.stdout, sys.stderr):
        try:
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

