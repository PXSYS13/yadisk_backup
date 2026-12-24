"""Архивная и файловая механика самообновления программы (чистые операции без состояния UI).

Используется из webapp.selfupdate: скачивание архива с проверкой хостов и лимитов,
валидация и распаковка ZIP, smoke-тест (компиляция, uv sync, импорт webui),
безопасная установка в 3 шага (бэкап → .yadisk-new → os.replace) и откат при ошибке.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import sys
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import requests

import utils
from utils import (
    CASE_INSENSITIVE_PATHS,
    IS_WINDOWS,
    TELEGRAM_CHANNEL,
    atomic_write_text,
    to_long_path,
)
from webapp import paths, updates

log = logging.getLogger("webui")

ZIP_URL = f"https://github.com/{updates.REPO}/archive/refs/heads/main.zip"
ZIP_TOP = "yadisk_backup-main"
# С github.com архивы тега перенаправляются на codeload, а файлы релиза — на githubusercontent
GITHUB_HOSTS = ("github.com", "codeload.github.com", "release-assets.githubusercontent.com",
                "objects.githubusercontent.com")
LOCAL_HOSTS = ("127.0.0.1", "localhost")
# Сейчас архив ~1 МБ, распакованный ~3 МБ: потолки с запасом, но архив-бомбу не пропустят
MAX_ZIP_BYTES = 30 * 1024 * 1024
MAX_FILES = 3000
MAX_UNPACKED_BYTES = 100 * 1024 * 1024
DOWNLOAD_TIMEOUT = (10, 30)  # соединение; ожидание следующего куска
DOWNLOAD_DEADLINE_SEC = 300  # весь архив
PREPARE_TIMEOUT_SEC = 900.0  # общий бюджет времени на uv sync (все 3 варианта)
MAX_REDIRECTS = 5
REQUIRED_FILES = ("webui.py", "utils.py", "pyproject.toml", "webapp/__init__.py")
# Меняются последними: прервётся обновление раньше — лаунчер запустит программу с прежними библиотеками,
# и webapp/update_recovery.py доставит остальное
DEPS_FILES = (".python-version", "pyproject.toml", "uv.lock")
_VERSION_LINE = re.compile(r"""^APP_VERSION\s*=\s*["']([^"'\r\n]+)["']""", re.M)
_LOCK_VERSION = re.compile(r'name = "yadisk-backup"\nversion = "([^"\n]*)"')  # номер самой программы в uv.lock

BACKUP_DIRNAME = "update_backup"
KEEP_BACKUPS = 3
STAGE_SUFFIX = ".yadisk-new"
RESTORE_SUFFIX = ".yadisk-restore"
_BACKUP_NAME = re.compile(r"^\d{1,6}\.\d{1,6}\.\d{1,6}_\d{8}-\d{6}(?:-\d{1,6})?$")

# Данные пользователя и локальные кеши: сюда обновление не пишет, даже если такое имя окажется в архиве
PROTECTED_DIRS = frozenset({
    ".git", ".venv", "venv", "env", ".uv", "logs", "downloads", "__pycache__",
    "_unlim_tmp_zips", BACKUP_DIRNAME, ".models", ".cache",
    ".pytest_cache", ".ruff_cache", ".mypy_cache", ".claude", ".idea", ".vscode",
})
_PROTECTED_FILES = frozenset({
    "upload_unlim_config.json",
    "people_sorter_config.json",
    "cookies.json.tmp",
})

UNCHANGED = "Программа не изменилась."
ASK_AUTHOR = f"Напишите автору в Telegram ({TELEGRAM_CHANNEL}) — поможем."
_WIN_BAD_CHARS = set('<>:"|?*\\')
_IMPORT_CHECK = "import sys; sys.path.insert(0, sys.argv[1]); import webui; print(webui.APP_VERSION)"

_BACKUP_README = """Копия программы до обновления

Здесь лежат файлы версии {old}, которые программа заменила, когда обновлялась до версии {new}
({when}). Ваши скачанные файлы, ключ, данные входа и настройки обновление не трогает — их здесь нет.

Если новая версия не работает: закройте окно программы, скопируйте всё из этой папки, кроме
update.json и этого файла, в папку программы с заменой файлов и запустите программу снова.
И напишите автору в Telegram: {telegram}
"""


class UpdateError(Exception):
    """Обновление не удалось. text — для человека; rolled_back=False — вернуть всё как было не вышло."""

    def __init__(self, text: str, *, rolled_back: bool = True):
        super().__init__(text)
        self.text = text
        self.rolled_back = rolled_back


class NotDelivered(UpdateError):
    """GitHub не отдал архив: можно попробовать другой его адрес."""


@dataclass
class Source:
    url: str
    top: str  # верхняя папка в архиве
    sha256: str | None = None  # контрольная сумма, которую назвал GitHub


@dataclass
class Release:
    version: str
    files: dict  # путь внутри программы ("webapp/rescue.py") → zipfile.ZipInfo


@dataclass
class Change:
    rel: str  # "webapp/rescue.py"
    src: Path  # файл новой версии во временной папке
    dst: Path  # файл в папке программы
    existed: bool  # заменяем прежний (копия — в update_backup) или добавляем новый
    exec_bit: bool  # в архиве помечен исполняемым (webui.sh, webui.command)


# ── Что обновление не трогает ──


def is_protected(rel: str) -> bool:
    """Путь внутри папки программы ("webapp/rescue.py") — данные пользователя, а не программа."""
    parts = [p.lower() for p in rel.replace("\\", "/").split("/") if p]
    if not parts:
        return True
    if any(p in PROTECTED_DIRS for p in parts):
        return True
    name = parts[-1]
    if name in _PROTECTED_FILES:
        return True
    if name == ".env" or (name.startswith(".env.") and name != ".env.example"):
        return True
    if name.startswith("cookies") and name.endswith(".json"):
        return True
    if fnmatch.fnmatchcase(name, "*.db*"):
        return True
    return name.endswith((".pyc", ".pyo", STAGE_SUFFIX, RESTORE_SUFFIX))


def _download_rel(download_dir: str | None, project: Path) -> str | None:
    """Папка скачивания внутри папки программы — её путь от папки программы ("downloads").

    "" — это сама папка программы; None — папка скачивания где-то снаружи (или не задана).
    """
    if not download_dir or not str(download_dir).strip():
        return None
    try:
        rel = os.path.relpath(os.path.realpath(download_dir), os.path.realpath(project))
    except ValueError:  # другой диск в Windows
        return None
    if rel == os.curdir:
        return ""
    if rel == os.pardir or rel.startswith(os.pardir + os.sep) or os.path.isabs(rel):
        return None
    return rel.replace(os.sep, "/")


def _under(rel: str, prefix: str) -> bool:
    if CASE_INSENSITIVE_PATHS:
        rel, prefix = rel.lower(), prefix.lower()
    return rel == prefix or rel.startswith(prefix + "/")


# ── Шаг 1: скачать архив ──


def _allowed_url(url: str, extra_host: str | None) -> bool:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if parts.scheme == "https":
        return host in GITHUB_HOSTS or (extra_host is not None and host == extra_host)
    return parts.scheme == "http" and host in LOCAL_HOSTS and host == extra_host


def _mb(n: int) -> str:
    return f"{n / 1024 / 1024:.1f}".replace(".", ",") + " МБ"


def download_zip(url: str, dest: Path, progress=None, *, session=None, max_bytes: int = MAX_ZIP_BYTES,
                 deadline_sec: float = DOWNLOAD_DEADLINE_SEC, clock=time.monotonic,
                 zip_url: str = ZIP_URL, sha256: str | None = None) -> int:
    """Скачивает архив в dest и возвращает его размер; любая беда — UpdateError с понятным текстом.

    Только https с GitHub (и локальный http для тестов), каждое перенаправление
    проверяется заново. Не больше max_bytes и не дольше deadline_sec на весь архив.
    Архив не пришёл — NotDelivered; пришёл не тот (sha256) — просто UpdateError.
    """
    extra = None if url == zip_url else (urlsplit(url).hostname or "").lower() or None
    http = session or requests.Session()
    deadline = clock() + deadline_sec
    too_big = (f"Архив оказался больше {max_bytes // (1024 * 1024)} МБ — это не похоже на программу. "
               f"Обновление отменено. {UNCHANGED}")
    try:
        for _hop in range(MAX_REDIRECTS + 1):
            if not _allowed_url(url, extra):
                raise NotDelivered(f"Архив предлагают скачать с чужого адреса ({urlsplit(url).hostname or url}). "
                                   f"Обновление отменено. {UNCHANGED}")
            with http.get(url, stream=True, timeout=DOWNLOAD_TIMEOUT, allow_redirects=False,
                          headers={"User-Agent": f"yadisk_backup/{utils.APP_VERSION}"}) as r:
                if r.status_code in (301, 302, 303, 307, 308) and r.headers.get("Location"):
                    url = urljoin(url, r.headers["Location"])
                    continue
                if r.status_code != 200:
                    raise NotDelivered(f"GitHub ответил ошибкой {r.status_code}. Попробуйте позже. {UNCHANGED}")
                try:
                    total = int(r.headers.get("Content-Length") or 0) or None
                except ValueError:
                    total = None
                if total and total > max_bytes:
                    raise UpdateError(too_big)
                got = 0
                digest = hashlib.sha256()
                with open(dest, "wb") as f:
                    for chunk in r.iter_content(64 * 1024):
                        if not chunk:
                            continue
                        got += len(chunk)
                        if got > max_bytes:
                            raise UpdateError(too_big)
                        if clock() > deadline:
                            raise NotDelivered("GitHub отдаёт архив слишком медленно. Попробуйте позже. "
                                               + UNCHANGED)
                        f.write(chunk)
                        digest.update(chunk)
                        if progress:
                            progress(got, total)
                if not got:
                    raise NotDelivered(f"GitHub прислал пустой ответ. Попробуйте позже. {UNCHANGED}")
                if sha256 is not None and digest.hexdigest() != sha256:
                    log.warning("обновление: SHA-256 архива %s, а GitHub назвал %s", digest.hexdigest(), sha256)
                    raise UpdateError("Скачанный архив отличается от того, что выложен на GitHub: он повредился "
                                      f"или его подменили по дороге. Обновление отменено. {UNCHANGED} "
                                      "Попробуйте ещё раз.")
                return got
        raise NotDelivered(f"GitHub слишком долго перенаправлял на архив. Попробуйте позже. {UNCHANGED}")
    except UpdateError:
        raise
    except requests.exceptions.RequestException as e:
        log.warning("обновление: не скачалось: %s", e)
        raise NotDelivered("Не удалось скачать новую версию: GitHub не ответил "
                           f"({e.__class__.__name__}). Проверьте интернет и попробуйте ещё раз. {UNCHANGED}") from None
    except OSError as e:
        raise UpdateError(f"Не удалось сохранить архив во временную папку ({_os_text(e)}). {UNCHANGED}") from None
    finally:
        if session is None:
            http.close()


# ── Шаг 2: проверить и распаковать ──


def _bad_part(part: str) -> bool:
    """Имя, которое нельзя создать в Windows или которое уводит из папки программы."""
    stem = part.split(".")[0].rstrip(" ").upper()
    return (part in ("", ".", "..") or any(c in _WIN_BAD_CHARS or ord(c) < 32 for c in part)
            or part.endswith((" ", ".")) or stem in utils._WIN_RESERVED)


def release_source(version: str) -> tuple[str, str]:
    """Адрес архива релиза vX.Y.Z на GitHub и его верхняя папка (GitHub убирает «v»: yadisk_backup-3.1.0)."""
    repo = updates.REPO.split("/")[-1]
    return f"https://github.com/{updates.REPO}/archive/refs/tags/v{version}.zip", f"{repo}-{version}"


def check_archive(zip_path: Path, current: str | None = None, *, top: str = ZIP_TOP,
                  expect: str | None = None, max_files: int = MAX_FILES,
                  max_unpacked_bytes: int = MAX_UNPACKED_BYTES) -> Release:
    """Это та программа и она новее нашей? Release — номер версии и файлы; иначе UpdateError."""
    current = utils.APP_VERSION if current is None else current
    broken = f"Скачанный файл повреждён или это не архив программы. Попробуйте ещё раз. {UNCHANGED}"
    try:
        zf = zipfile.ZipFile(zip_path)
    except (zipfile.BadZipFile, OSError, ValueError):
        raise UpdateError(broken) from None
    prefix = top + "/"
    with zf:
        infos = zf.infolist()
        if not infos or len(infos) > max_files:
            raise UpdateError(f"В архиве {len(infos)} файлов — это не похоже на программу. {UNCHANGED}")
        files: dict = {}
        seen: set[str] = set()
        total = 0
        for info in infos:
            name = info.filename
            if not name.startswith(prefix):
                raise UpdateError(f"В архиве не та программа: нет папки {top}. {UNCHANGED}")
            rel = name[len(prefix):].rstrip("/")
            if not rel:
                continue
            if any(_bad_part(p) for p in rel.split("/")):
                raise UpdateError(f"В архиве есть файл с недопустимым именем ({rel[:80]}) — такой архив "
                                  f"программа не ставит. {UNCHANGED}")
            if info.is_dir():
                continue
            if stat.S_ISLNK(info.external_attr >> 16):
                raise UpdateError(f"В архиве есть ссылка на другой файл ({rel[:80]}) — такой архив программа "
                                  f"не ставит. {UNCHANGED}")
            if info.flag_bits & 0x1:
                raise UpdateError(f"В архиве есть зашифрованные файлы — это не архив программы. {UNCHANGED}")
            key = rel.lower()
            if key in seen:
                raise UpdateError(f"В архиве два файла с одним именем ({rel[:80]}). {UNCHANGED}")
            seen.add(key)
            total += info.file_size
            if total > max_unpacked_bytes:
                raise UpdateError(f"Распакованный архив больше {max_unpacked_bytes // (1024 * 1024)} МБ — "
                                  f"это не похоже на программу. {UNCHANGED}")
            files[rel] = info
        missing = [f for f in REQUIRED_FILES if f not in files]
        if missing:
            raise UpdateError(f"В архиве не та программа: нет файла {missing[0]}. {UNCHANGED}")
        try:
            text = zf.read(files["utils.py"]).decode("utf-8")
            lock = zf.read(files["uv.lock"]).decode("utf-8") if "uv.lock" in files else ""
        except (zipfile.BadZipFile, OSError, UnicodeDecodeError, EOFError):
            raise UpdateError(broken) from None
    m = _VERSION_LINE.search(text)
    parsed = updates.parse_version(m.group(1)) if m else None
    if parsed is None:
        raise UpdateError(f"В архиве нет номера версии — обновление отменено. {UNCHANGED}")
    version = "%d.%d.%d" % parsed
    if not updates.is_newer(version, current):
        raise UpdateError(f"На GitHub сейчас версия {version}, а у вас {current} — обновлять нечего.")
    if expect is not None and version != expect:
        raise UpdateError(f"В архиве версия {version}, а обещана {expect}. Попробуйте позже. {UNCHANGED}")
    own = _LOCK_VERSION.search(lock.replace("\r\n", "\n"))
    if own and updates.parse_version(own.group(1)) != parsed:
        raise UpdateError(f"Версия {version} выпущена с ошибкой: список библиотек в ней остался от версии "
                          f"{own.group(1)[:20]}. Попробуйте обновить программу позже. {UNCHANGED}")
    return Release(version, files)


def extract_archive(zip_path: Path, release: Release, dest: Path, *,
                    max_unpacked_bytes: int = MAX_UNPACKED_BYTES) -> None:
    """Распаковывает проверенные файлы во временную папку dest (не в папку программы!)."""
    too_big = (f"Распакованный архив больше {max_unpacked_bytes // (1024 * 1024)} МБ — "
               f"это не похоже на программу. {UNCHANGED}")
    total = 0
    try:
        with zipfile.ZipFile(zip_path) as zf:
            for rel, info in release.files.items():
                out = dest.joinpath(*rel.split("/"))
                out.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info) as src, open(to_long_path(str(out)), "wb") as dst:
                    while True:
                        chunk = src.read(min(256 * 1024, max_unpacked_bytes - total + 1))
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > max_unpacked_bytes:
                            raise UpdateError(too_big)
                        dst.write(chunk)
    except UpdateError:
        raise
    except (zipfile.BadZipFile, EOFError):
        raise UpdateError(f"Скачанный архив повреждён. Попробуйте ещё раз. {UNCHANGED}") from None
    except OSError as e:
        raise UpdateError(f"Не удалось распаковать архив во временную папку ({_os_text(e)}). {UNCHANGED}") from None


# ── Шаг 3: новая версия здесь вообще запускается? ──


def _deps_key(root: Path) -> bytes | None:
    """Зависимости программы и версия Python без её собственного номера версии: он меняется в каждом выпуске."""
    try:
        py = (root / "pyproject.toml").read_bytes().replace(b"\r\n", b"\n")
        lock = (root / "uv.lock").read_bytes().replace(b"\r\n", b"\n") if (root / "uv.lock").exists() else b""
        pyver_path = root / ".python-version"
        pyver = pyver_path.read_bytes().replace(b"\r\n", b"\n").strip() if pyver_path.exists() else b""
    except OSError:
        return None
    py = re.sub(rb'(?m)^version\s*=\s*"[^"\n]*"', b'version = ""', py)
    lock = re.sub(rb'(name = "yadisk-backup"\nversion = )"[^"\n]*"', rb'\1""', lock)
    return py + b"\0" + lock + b"\0" + pyver


def deps_changed(new_root: Path, project: Path) -> bool:
    """Новой версии нужны другие библиотеки (pyproject.toml, uv.lock или .python-version не те)."""
    new, old = _deps_key(new_root), _deps_key(project)
    return new is None or old is None or new != old


def _tail(text: str) -> str:
    lines = [ln.strip() for ln in (text or "").strip().splitlines() if ln.strip()]
    return (lines[-1] if lines else "без подробностей")[:200]


def _clean_env(*drop: str) -> dict:
    env = {k: v for k, v in os.environ.items()
           if k not in ("PYTHONPATH", "PYTHONHOME", "YA_DISK_TOKEN", *drop)}
    env.update(PYTHONIOENCODING="utf-8", PYTHONUTF8="1", YADISK_NO_BROWSER="1")
    return env


def _import_check(python: str, src: Path) -> None:
    """Новая версия импортируется: синтаксис, файлы на месте, библиотеки подходят."""
    try:
        r = subprocess.run([python, "-I", "-X", "utf8", "-c", _IMPORT_CHECK, str(src)], cwd=str(src), env=_clean_env(),
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise UpdateError(f"Не удалось проверить новую версию ({e.__class__.__name__}). {UNCHANGED}") from None
    if r.returncode != 0:
        log.warning("обновление: новая версия не импортируется:\n%s", (r.stderr or "")[-3000:])
        raise UpdateError(f"Новая версия не запускается на этом компьютере ({_tail(r.stderr)}). "
                          f"{UNCHANGED} {ASK_AUTHOR}")


def _find_uv(*, is_windows: bool = IS_WINDOWS) -> str | None:
    """Находит uv: из переменной UV (относительный путь — от папки программы), PATH, .uv/ или ~/.local/bin."""
    env_uv = (os.environ.get("UV") or "").strip()
    if env_uv:
        p = Path(env_uv)
        if p.is_absolute():
            return str(p)
        resolved = paths.PROJECT / p
        if resolved.exists() or "/" in env_uv or "\\" in env_uv:
            return str(resolved)
        return shutil.which(env_uv) or str(resolved)
    found = shutil.which("uv")
    if found:
        return found
    exe = "uv.exe" if is_windows else "uv"
    for candidate in (paths.PROJECT / ".uv" / exe, Path.home() / ".local" / "bin" / exe):
        if candidate.is_file():
            return str(candidate)
    return None


def _optional_extras(pyproject_path: Path) -> set[str]:
    """Имена optional-dependencies в pyproject.toml (работает и на Python 3.10 без tomllib)."""
    try:
        text = pyproject_path.read_text(encoding="utf-8")
    except OSError:
        return set()
    try:
        import tomllib
        data = tomllib.loads(text)
        opt = data.get("project", {}).get("optional-dependencies", {})
        return set(opt.keys()) if isinstance(opt, dict) else set()
    except ImportError:
        pass
    except ValueError:
        return set()
    extras: set[str] = set()
    in_opt = False
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("["):
            in_opt = stripped == "[project.optional-dependencies]"
            continue
        if in_opt:
            m = re.match(r"^([A-Za-z0-9_-]+)\s*=", stripped)
            if m:
                extras.add(m.group(1))
    return extras


def _target_python(src: Path) -> str:
    """Версия Python из src/.python-version, если задана, иначе текущий sys.executable."""
    pyver_file = src / ".python-version"
    if pyver_file.is_file():
        try:
            lines = [ln.strip() for ln in pyver_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
            if lines:
                return lines[0]
        except OSError:
            pass
    return sys.executable


def _prepare_deps(src: Path, *, find_uv=None, is_windows: bool = IS_WINDOWS) -> str | None:
    """Новые библиотеки — заранее, во временную папку (3 уровня: people → people-legacy → core)."""
    uv = (find_uv or (lambda: _find_uv(is_windows=is_windows)))()
    if not uv:
        log.info("обновление: uv не найден — новые библиотеки поставит перезапуск")
        return None
    py_ver = _target_python(src)
    extras = _optional_extras(src / "pyproject.toml")
    tiers: list[tuple[str, list[str]]] = []
    if "people" in extras:
        tiers.append(("people", ["--extra", "people", "--python", py_ver]))
    if "people-legacy" in extras:
        tiers.append(("people-legacy", ["--extra", "people-legacy", "--python", "3.12"]))
    tiers.append(("core", ["--python", py_ver]))

    deadline = time.monotonic() + PREPARE_TIMEOUT_SEC
    env = _clean_env("VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT")
    for idx, (label, extra_args) in enumerate(tiers):
        is_last = idx == len(tiers) - 1
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise UpdateError("Новой версии нужны новые компоненты, а поставить их не удалось "
                              f"(TimeoutExpired). Проверьте интернет и попробуйте ещё раз. {UNCHANGED}")
        cmd = [uv, "sync", "--frozen", "--no-dev", "--no-progress", "--project", str(src), *extra_args]
        try:
            r = subprocess.run(cmd, cwd=str(src), env=env,
                               capture_output=True, text=True, encoding="utf-8", errors="replace",
                               timeout=remaining)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise UpdateError("Новой версии нужны новые компоненты, а поставить их не удалось "
                              f"({e.__class__.__name__}). Проверьте интернет и попробуйте ещё раз. "
                              f"{UNCHANGED}") from None
        if r.returncode == 0:
            venv_python = src / ".venv" / ("Scripts/python.exe" if is_windows else "bin/python")
            return str(venv_python) if venv_python.exists() else None
        err_tail = _tail(r.stderr)
        if not is_last:
            log.info("обновление: uv sync (%s) не удался (%s) — пробую следующий вариант", label, err_tail)
            continue
        log.warning("обновление: uv sync не удался:\n%s", (r.stderr or "")[-3000:])
        raise UpdateError("Новой версии нужны новые компоненты, а скачать их не удалось "
                          f"({err_tail}). Проверьте интернет и попробуйте ещё раз. {UNCHANGED}")
    return None


def smoke_test(src: Path, release: Release, project: Path, *,
               on_step=None, prepare_deps=None, import_check=None) -> None:
    """Новая версия хотя бы запускается на этом компьютере. Иначе UpdateError — до любой замены."""
    for rel in sorted(release.files):
        if not rel.endswith(".py"):
            continue
        try:
            compile((src / rel).read_bytes(), rel, "exec", dont_inherit=True)
        except (SyntaxError, ValueError) as e:
            where = f"{rel}, строка {e.lineno}" if getattr(e, "lineno", None) else rel
            raise UpdateError(f"Новая версия не запускается на этом компьютере: ошибка в {where}. "
                              f"{UNCHANGED} {ASK_AUTHOR}") from None
        except OSError as e:
            raise UpdateError(f"Не удалось прочитать распакованный файл ({_os_text(e)}). {UNCHANGED}") from None
    python: str | None = sys.executable
    if deps_changed(src, project):
        if on_step is not None:
            on_step("prepare", "Ставлю новые компоненты программы")
        python = (prepare_deps or _prepare_deps)(src)
    if python:
        (import_check or _import_check)(python, src)


# ── Шаг 4: копия, новые файлы рядом, переименования; ошибка — откат ──


def _lp(path: Path) -> str:
    """Путь для файловых операций: длинные пути Windows — с префиксом \\\\?\\."""
    return to_long_path(str(path))


def _os_text(e: OSError) -> str:
    text = e.strerror or e.__class__.__name__
    name = getattr(e, "filename", None)
    return f"{text}: {os.path.basename(str(name))}" if name else text


def _err_text(e: BaseException) -> str:
    return _os_text(e) if isinstance(e, OSError) else e.__class__.__name__


def plan_install(src: Path, release: Release, project: Path,
                 download_dir: str | None = None, *, is_windows: bool = IS_WINDOWS) -> tuple[list[Change], list[str]]:
    """Что заменить и что добавить. Второй список — пропущенные пути (данные пользователя)."""
    dl_rel = _download_rel(download_dir, project)
    if dl_rel == "":
        raise UpdateError("Папка для скачанных файлов — это сама папка программы, и обновлять её кнопкой "
                          f"небезопасно. Выберите в «Настройках» отдельную папку для файлов. {UNCHANGED}")
    root = os.path.normcase(os.path.realpath(project))
    changes: list[Change] = []
    skipped: list[str] = []
    for rel in sorted(release.files, key=lambda r: (r in DEPS_FILES, r)):
        if is_protected(rel) or (dl_rel is not None and _under(rel, dl_rel)):
            skipped.append(rel)
            continue
        dst = project.joinpath(*rel.split("/"))
        real = os.path.normcase(os.path.realpath(dst))
        if os.path.islink(dst) or not (real == root or real.startswith(root.rstrip(os.sep) + os.sep)):
            raise UpdateError(f"В папке программы {rel} — ссылка на другую папку или файл. Обновлять кнопкой "
                              f"небезопасно — обновите вручную. {UNCHANGED}")
        if dst.is_dir():
            raise UpdateError(f"В папке программы вместо файла {rel} лежит папка. Обновлять кнопкой "
                              f"небезопасно — обновите вручную. {UNCHANGED}")
        new = src.joinpath(*rel.split("/"))
        exec_bit = bool((release.files[rel].external_attr >> 16) & 0o111)
        existed = dst.exists()
        if existed and _same_file(new, dst, exec_bit, is_windows=is_windows):
            continue
        changes.append(Change(rel, new, dst, existed, exec_bit))
    return changes, skipped


def _same_file(new: Path, old: Path, exec_bit: bool, *, is_windows: bool = IS_WINDOWS) -> bool:
    try:
        if new.stat().st_size != old.stat().st_size:
            return False
        if not is_windows and exec_bit and not os.access(old, os.X_OK):
            return False
        return new.read_bytes() == old.read_bytes()
    except OSError:
        return False


def _copy_file(src: Path, dst: Path, *, exec_bit: bool = False, like: Path | None = None,
               is_windows: bool = IS_WINDOWS) -> None:
    """Копирует содержимое и сбрасывает его на диск; права — как у прежнего файла, +x из архива."""
    with open(_lp(src), "rb") as fin, open(_lp(dst), "wb") as fout:
        shutil.copyfileobj(fin, fout, 256 * 1024)
        fout.flush()
        try:
            os.fsync(fout.fileno())
        except OSError:
            pass
    if not is_windows:
        mode = stat.S_IMODE(os.stat(like).st_mode) if like is not None else stat.S_IMODE(os.stat(dst).st_mode)
        if exec_bit:
            mode |= (mode & 0o444) >> 2  # исполнять может тот, кто может читать
        os.chmod(dst, mode)


def _replace(src: Path, dst: Path, tries: int = 10, *, is_windows: bool = IS_WINDOWS) -> None:
    """os.replace с повторами: антивирус или индексатор Windows держат файл долю секунды."""
    for attempt in range(tries):
        try:
            os.replace(_lp(src), _lp(dst))
            return
        except PermissionError:
            if attempt == tries - 1:
                raise
            if is_windows and os.path.exists(_lp(dst)) and not os.access(_lp(dst), os.W_OK):
                try:
                    os.chmod(_lp(dst), stat.S_IWRITE | stat.S_IREAD)  # «только чтение» мешает замене
                except OSError:
                    pass
            time.sleep(0.2)


def _remove(path: Path) -> None:
    try:
        os.remove(_lp(path))
    except FileNotFoundError:
        pass


def _missing_dirs(folder: Path, project: Path) -> list[Path]:
    """Папки, которых ещё нет на пути к folder (от верхней к нижней)."""
    out: list[Path] = []
    while folder != project and not folder.exists():
        out.append(folder)
        folder = folder.parent
    return list(reversed(out))


def _write_manifest(backup: Path, state: str, info: dict) -> None:
    info["state"] = state
    try:
        # Со сбросом на диск: после внезапного выключения по этому файлу обновление доводится до конца
        atomic_write_text(backup / "update.json", json.dumps(info, ensure_ascii=False, indent=1))
    except OSError as e:
        log.warning("обновление: не записал update.json: %s", e)


def _unique_backup_path(root: Path, version: str, stamp: str | None = None) -> Path:
    """Уникальное имя папки бэкапа: при повторном запуске в ту же секунду добавляет -2, -3, ..."""
    base = f"{version}_{stamp or time.strftime('%Y%m%d-%H%M%S')}"
    cand = root / base
    if not cand.exists():
        return cand
    for n in range(2, 1000):
        cand = root / f"{base}-{n}"
        if not cand.exists():
            return cand
    return root / f"{base}-{int(time.time() * 1000) % 1000000}"


def install(changes: list[Change], project: Path, backup: Path, *, old: str, new: str,
            on_step=None, on_progress=None, copy_file=None, replace=None) -> None:
    """Ставит файлы новой версии. Любая ошибка — всё как было и UpdateError."""
    on_step = on_step or (lambda step: None)
    on_progress = on_progress or (lambda done, total: None)
    copy_fn = copy_file or _copy_file
    replace_fn = replace or _replace
    info = {"from": old, "to": new, "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "replaced": [c.rel for c in changes if c.existed], "created": [c.rel for c in changes if not c.existed]}
    on_step("backup")
    made_backup = False
    try:
        backup.mkdir(parents=True, exist_ok=False)
        made_backup = True
        (backup / "README.txt").write_text(_BACKUP_README.format(
            old=old, new=new, when=info["started_at"], telegram=TELEGRAM_CHANNEL), encoding="utf-8")
        for c in changes:
            if c.existed:
                copy = backup.joinpath(*c.rel.split("/"))
                copy.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(_lp(c.dst), _lp(copy))
        _write_manifest(backup, "backup", info)
    except Exception as e:
        if made_backup:
            shutil.rmtree(_lp(backup), ignore_errors=True)
        log.warning("обновление: копия не сохранилась: %r", e)
        raise UpdateError(f"Не удалось сохранить копию нынешней версии ({_err_text(e)}). {UNCHANGED}") from None

    on_step("install")
    staged: list[Path] = []
    new_dirs: list[Path] = []
    try:
        for i, c in enumerate(changes, 1):
            for folder in _missing_dirs(c.dst.parent, project):
                folder.mkdir()
                new_dirs.append(folder)
            tmp = c.dst.with_name(c.dst.name + STAGE_SUFFIX)
            staged.append(tmp)
            copy_fn(c.src, tmp, exec_bit=c.exec_bit, like=c.dst if c.existed else None)
            on_progress(i, len(changes))
    except Exception as e:
        _cleanup(staged, new_dirs)
        shutil.rmtree(_lp(backup), ignore_errors=True)
        log.warning("обновление: новые файлы не записались: %r", e)
        raise UpdateError(f"Не удалось записать новые файлы ({_err_text(e)}). {UNCHANGED}") from None

    _write_manifest(backup, "committing", info)
    done: list[Change] = []
    for c in changes:
        try:
            replace_fn(c.dst.with_name(c.dst.name + STAGE_SUFFIX), c.dst)
        except Exception as e:
            log.error("обновление: не заменился %s: %r — откатываю", c.rel, e)
            _cleanup(staged, [])
            failed = rollback(done, backup, new_dirs, replace=replace_fn)
            detail = (e.strerror or e.__class__.__name__) if isinstance(e, OSError) else e.__class__.__name__
            if failed:
                info["failed"] = failed
                _write_manifest(backup, "rollback_failed", info)
                where = backup.relative_to(project).as_posix() if backup.is_relative_to(project) else str(backup)
                raise UpdateError(
                    f"Не удалось заменить файл {c.rel} ({detail}), и вернуть всё как было тоже не вышло "
                    f"({len(failed)} из {len(done)} файлов). Прежние файлы лежат в папке {where}: закройте окно "
                    f"программы, скопируйте их в папку программы с заменой и запустите программу снова. "
                    f"{ASK_AUTHOR}", rolled_back=False) from None
            shutil.rmtree(_lp(backup), ignore_errors=True)
            try:
                backup.parent.rmdir()
            except OSError:
                pass
            raise UpdateError(f"Не удалось заменить файл {c.rel} ({detail}) — возможно, его держит другая "
                              f"программа или антивирус. Всё вернул как было, работает прежняя версия. "
                              f"Попробуйте ещё раз чуть позже.") from None
        done.append(c)
    _write_manifest(backup, "done", info)


def rollback(done: list[Change], backup: Path, new_dirs: list[Path], *, replace=None) -> list[str]:
    """Возвращает заменённые файлы из копии и убирает добавленные. Возвращает то, что не вышло."""
    replace_fn = replace or _replace
    failed: list[str] = []
    for c in reversed(done):
        tmp = c.dst.with_name(c.dst.name + RESTORE_SUFFIX)
        try:
            if c.existed:
                shutil.copy2(_lp(backup.joinpath(*c.rel.split("/"))), _lp(tmp))
                replace_fn(tmp, c.dst)
            else:
                _remove(c.dst)
        except OSError as e:
            log.error("обновление: откат %s не удался: %s", c.rel, e)
            failed.append(c.rel)
            try:
                _remove(tmp)
            except OSError:
                pass
    for folder in reversed(new_dirs):
        try:
            folder.rmdir()
        except OSError:
            pass
    return failed


def _cleanup(staged: list[Path], new_dirs: list[Path]) -> None:
    """Убирает недоставленные новые файлы (.yadisk-new) и созданные для них пустые папки."""
    for tmp in staged:
        try:
            _remove(tmp)
        except OSError:
            pass
    for folder in reversed(new_dirs):
        try:
            folder.rmdir()
        except OSError:
            pass


def _backup_sort_key(d: Path) -> tuple[str, int]:
    tail = d.name.split("_", 1)[1]
    parts = tail.split("-")
    return (f"{parts[0]}-{parts[1]}", int(parts[2]) if len(parts) > 2 else 1)


def prune_backups(root: Path, keep: int = KEEP_BACKUPS) -> None:
    """Оставляет keep последних копий прежних версий; чужие папки не трогает. Не бросает."""
    try:
        dirs = [d for d in root.iterdir() if _BACKUP_NAME.match(d.name) and d.is_dir() and not d.is_symlink()]
    except OSError:
        return
    dirs.sort(key=_backup_sort_key)
    for d in dirs[:-keep] if keep > 0 else dirs:
        shutil.rmtree(_lp(d), ignore_errors=True)
