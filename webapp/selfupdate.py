"""«Обновить программу»: новая версия с GitHub одной кнопкой — без риска остаться без программы.

Архивная и файловая механика вынесена в webapp/selfupdate_pkg.py и реэкспортирована здесь;
этот модуль управляет состоянием фоновой задачи обновления, перезапуском и HTTP-маршрутом.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess  # noqa: F401 — реэкспорт для monkeypatch в тестах (su.subprocess)
import sys
import tempfile
import threading
import time
from pathlib import Path

from fastapi import APIRouter

import utils
from utils import IS_WINDOWS
from webapp import config, paths, rescue as rescue_mod, selfupdate_pkg, updates
from webapp.selfupdate_pkg import (  # noqa: F401 — реэкспорт публичного и тестового API
    ASK_AUTHOR,
    BACKUP_DIRNAME,
    DOWNLOAD_DEADLINE_SEC,
    DOWNLOAD_TIMEOUT,
    GITHUB_HOSTS,
    KEEP_BACKUPS,
    LOCAL_HOSTS,
    MAX_FILES,
    MAX_REDIRECTS,
    MAX_UNPACKED_BYTES,
    MAX_ZIP_BYTES,
    PREPARE_TIMEOUT_SEC,
    PROTECTED_DIRS,
    REQUIRED_FILES,
    RESTORE_SUFFIX,
    STAGE_SUFFIX,
    UNCHANGED,
    ZIP_TOP,
    ZIP_URL,
    Change,
    NotDelivered,
    Release,
    Source,
    UpdateError,
    _allowed_url,
    _backup_sort_key,
    _bad_part,
    _clean_env,
    _cleanup,
    _deps_key,
    _download_rel,
    _err_text,
    _import_check,
    _lp,
    _mb,
    _missing_dirs,
    _optional_extras,
    _os_text,
    _remove,
    _same_file,
    _tail,
    _target_python,
    _under,
    _unique_backup_path,
    _write_manifest,
    deps_changed,
    is_protected,
    prune_backups,
    release_source,
)
from webapp.tasks import SLOT_LINKS, SLOT_ORGANIZE, tm

log = logging.getLogger("webui")
router = APIRouter()

# Оставлено для обратной совместимости conftest; в продакшене env-переменная больше не читается
URL_ENV = "YADISK_UPDATE_URL"
# Явный тестовый хук вместо переменной окружения YADISK_UPDATE_URL
_TEST_UPDATE_URL: str | None = None
_WIN_RESERVED = utils._WIN_RESERVED

NO_OFFER_TEXT = ("Ещё не известно, какая версия вышла на GitHub. Подождите минуту и нажмите "
                 "«Обновить программу» снова.")

RESTART_CODE = 75
RESTART_ENV = "YADISK_RESTART_CODE"
RESTART_DELAY_SEC = 2.5  # интерфейс успевает показать «Перезапускаю программу»
EXIT_FALLBACK_SEC = 20  # сервер так и не остановился (завис запрос) — выходим жёстко
AUTO_EVERY_SEC = 10 * 60  # как часто автообновление смотрит, не освободилась ли программа
MARKER_NAME = "update_restart.json"  # в logs/: новая версия узнаёт, что её только что поставили
MARKER_FRESH_SEC = 15 * 60
UPDATED_SHOW_SEC = 10 * 60

STEP_TEXT = {
    "download": "Скачиваю новую версию с GitHub",
    "check": "Проверяю архив",
    "prepare": "Проверяю, что новая версия запускается",
    "backup": "Сохраняю копию нынешней версии",
    "install": "Заменяю файлы программы",
    "restart": "Перезапускаю программу",
}
STOP_FIRST = ("Сначала остановите скачивание: кнопка «Остановить» на Главной. Скачанное сохранится, "
              "а после обновления запустите скачивание снова — уже скачанные файлы заново не качаются.")
UPLOAD_FIRST = "Сначала остановите загрузку в Безлимит: раздел «Загрузка» → «Остановить»."
PEOPLE_FIRST = "Сначала дождитесь конца операции в разделе «По людям» или остановите её там."
# Проверка скачанных файлов (задачи вида disk_verify, unlim_verify) идёт в слотах скачивания
VERIFY_FIRST = ("Сначала дождитесь конца проверки скачанных файлов или остановите её в «Подробнее» — "
                "потом обновите программу.")
CLEAN_FIRST = ("Сначала дождитесь конца чистки Безлимита или остановите её в «Подробнее» о Безлимите — "
               "потом обновите программу.")
FROZEN_TEXT = "Идёт обновление программы — подождите минуту"

_lock = threading.Lock()
# Последнее обновление в этом запуске программы (для /api/status.update_job), иначе None
_job: dict | None = None
_thread: threading.Thread | None = None  # поток обновления (тесты ждут его)
_restart_hook = None  # webui.main(): остановить сервер, чтобы лаунчер запустил программу снова
_port: int | None = None
# webui.main() выходит с этим кодом, когда сервер остановлен ради перезапуска
exit_code: int | None = None
# Программу только что обновили — {"from", "to", "at", "backup"} из метки, иначе None
_updated: dict | None = None
_restart_timer: threading.Timer | None = None  # отложенный вызов _exit_for_restart
_fallback: threading.Timer | None = None  # жёсткий выход, если сервер не остановился сам
# Версия, которую автообновление уже пробовало поставить в этом запуске (чтобы не крутить в цикле)
_auto_attempted_version: str | None = None
_auto_stop: threading.Event | None = None  # остановить поток автообновления (start_auto_install)


# ── Обёртки над selfupdate_pkg, учитывающие monkeypatch атрибутов webapp.selfupdate ──


def download_zip(url: str, dest: Path, progress=None, *, session=None, max_bytes: int | None = None,
                 deadline_sec: float | None = None, clock=time.monotonic, sha256: str | None = None) -> int:
    return selfupdate_pkg.download_zip(
        url, dest, progress=progress, session=session,
        max_bytes=MAX_ZIP_BYTES if max_bytes is None else max_bytes,
        deadline_sec=DOWNLOAD_DEADLINE_SEC if deadline_sec is None else deadline_sec,
        clock=clock, zip_url=ZIP_URL, sha256=sha256,
    )


def check_archive(zip_path: Path, current: str | None = None, *, top: str | None = None,
                  expect: str | None = None) -> Release:
    return selfupdate_pkg.check_archive(
        zip_path, current, top=ZIP_TOP if top is None else top, expect=expect,
        max_files=MAX_FILES, max_unpacked_bytes=MAX_UNPACKED_BYTES,
    )


def extract_archive(zip_path: Path, release: Release, dest: Path) -> None:
    selfupdate_pkg.extract_archive(zip_path, release, dest, max_unpacked_bytes=MAX_UNPACKED_BYTES)


def _find_uv() -> str | None:
    return selfupdate_pkg._find_uv(is_windows=IS_WINDOWS)


def _prepare_deps(src: Path) -> str | None:
    return selfupdate_pkg._prepare_deps(src, find_uv=_find_uv, is_windows=IS_WINDOWS)


def smoke_test(src: Path, release: Release, project: Path) -> None:
    selfupdate_pkg.smoke_test(
        src, release, project, on_step=_step, prepare_deps=_prepare_deps, import_check=_import_check,
    )


def plan_install(src: Path, release: Release, project: Path,
                 download_dir: str | None = None) -> tuple[list[Change], list[str]]:
    return selfupdate_pkg.plan_install(src, release, project, download_dir=download_dir, is_windows=IS_WINDOWS)


def _copy_file(src: Path, dst: Path, *, exec_bit: bool = False, like: Path | None = None) -> None:
    selfupdate_pkg._copy_file(src, dst, exec_bit=exec_bit, like=like, is_windows=IS_WINDOWS)


def _replace(src: Path, dst: Path, tries: int = 10) -> None:
    selfupdate_pkg._replace(src, dst, tries=tries, is_windows=IS_WINDOWS)


def install(changes: list[Change], project: Path, backup: Path, *, old: str, new: str,
            on_step=None, on_progress=None) -> None:
    selfupdate_pkg.install(
        changes, project, backup, old=old, new=new, on_step=on_step, on_progress=on_progress,
        copy_file=_copy_file, replace=_replace,
    )


def rollback(done: list[Change], backup: Path, new_dirs: list[Path]) -> list[str]:
    return selfupdate_pkg.rollback(done, backup, new_dirs, replace=_replace)


# ── Какой лаунчер и умеет ли он перезапускать ──


def launcher_name() -> str:
    """Чем человек запускает программу: его и просим запустить снова."""
    if IS_WINDOWS:
        return "webui.bat"
    return "webui.command" if sys.platform == "darwin" else "webui.sh"


def restart_mode() -> str:
    """auto — лаунчер сам запустит программу снова (код 75), manual — перезапускать человеку."""
    loops = os.environ.get(RESTART_ENV, "").strip() == str(RESTART_CODE)
    return "auto" if loops and _restart_hook is not None else "manual"


def set_restart_hook(hook, port: int | None = None) -> None:
    """webui.main(): чем остановить сервер и на каком он порту."""
    global _restart_hook, _port
    _restart_hook, _port = hook, port


def _say(text: str) -> None:
    """Строка в чёрное окно программы: там человек и будет перезапускать её."""
    try:
        print(text, flush=True)
    except (OSError, ValueError):  # окна нет или вывод закрыт
        pass


# ── Обновление целиком: фоновый поток и его состояние для интерфейса ──


def _new_job() -> dict:
    return {"state": "running", "step": "download", "text": STEP_TEXT["download"], "detail": None,
            "error": None, "rolled_back": True, "from": utils.APP_VERSION, "to": None,
            "restart": restart_mode(), "launcher": launcher_name(), "backup": None,
            "started_at": time.time(), "finished_at": None, "steps": [[k, v] for k, v in STEP_TEXT.items()]}


def _set(**fields) -> None:
    with _lock:
        if _job is not None:
            _job.update(fields)


def _step(step: str, text: str | None = None) -> None:
    _set(step=step, text=text or STEP_TEXT[step], detail=None)
    log.info("обновление: %s", text or STEP_TEXT[step])


def job_status() -> dict | None:
    """/api/status.update_job: как идёт обновление, запущенное в этом запуске программы, или None."""
    with _lock:
        return dict(_job) if _job is not None else None


def _upload_running() -> bool:
    from uploader.webapp import manager as up_mgr
    return bool(up_mgr.manager.is_running())


def _people_running() -> bool:
    from webapp import people
    return people.manager is not None and bool(people.manager.is_running())


def busy_text(
    alive: list[str],
    rescue_running: bool = False,
    upload_running: bool = False,
    people_running: bool = False,
) -> str | None:
    """Почему сейчас нельзя обновляться (что-то качается, загружается или сортируется); None — можно."""
    if rescue_running:
        return STOP_FIRST
    if upload_running:
        return UPLOAD_FIRST
    if people_running:
        return PEOPLE_FIRST
    if SLOT_LINKS in alive:
        return ("Сначала остановите скачивание по ссылкам: раздел «По ссылке» → «Остановить». "
                "Скачанное сохранится.")
    if SLOT_ORGANIZE in alive:
        return "Сначала дождитесь конца сортировки или остановите её в разделе «Сортировка»."
    if any(slot == "unlim_clean" or str(getattr(tm.get(slot), "kind", "")) == "unlim_clean" for slot in alive):
        return CLEAN_FIRST
    if any(str(getattr(tm.get(slot), "kind", "")).endswith("_verify") for slot in alive):
        return VERIFY_FIRST
    return STOP_FIRST if alive else None


def install_info(cfg: dict | None = None) -> dict:
    """Можно ли обновиться кнопкой: {ok, why, busy, restart, launcher} для /api/status.update.install."""
    project = paths.PROJECT
    why = None
    if (project / ".git").exists():
        why = "Программа запущена из копии git — обновите её командой git pull."
    else:
        download_dir = (cfg or {}).get("download_dir")
        if _download_rel(download_dir, project) == "":
            why = ("Папка для скачанных файлов — это сама папка программы, поэтому обновить её кнопкой нельзя. "
                   "Выберите в «Настройках» отдельную папку для файлов или обновите программу вручную.")
    busy = busy_text(tm.alive_slots(), rescue_mod.rescue.is_running(), _upload_running(), _people_running())
    return {"ok": why is None, "why": why, "busy": busy,
            "restart": restart_mode(), "launcher": launcher_name()}


def restart_text(launcher: str | None = None) -> str:
    return (f"Программа обновлена — перезапустите её: закройте чёрное окно программы и запустите "
            f"{launcher or launcher_name()} снова")


def start_install() -> tuple[bool, str]:
    """Кнопка «Обновить программу»: проверяет, можно ли, и запускает обновление в фоне."""
    global _job, _thread
    with _lock:
        state = _job["state"] if _job else None
        if state in ("running", "restarting"):
            return False, "Обновление уже идёт"
        if state == "restart_manual":
            return False, restart_text(_job["launcher"])
        if state == "failed" and not _job["rolled_back"]:
            return False, "Прошлое обновление не удалось откатить — сначала верните прежние файлы из копии"
        cfg = config.get_config()
        info = install_info(cfg)
        if not info["ok"]:
            return False, info["why"]
        test_url = (_TEST_UPDATE_URL or "").strip()
        offered = None if test_url else updates.offered()
        if not test_url and offered is None:
            return False, NO_OFFER_TEXT
        sources = release_sources(offered) if offered else [Source(test_url, ZIP_TOP)]
        expect = offered["version"] if offered else None
        pre_busy = busy_text([], rescue_mod.rescue.is_running(), _upload_running(), _people_running())
        if pre_busy:
            return False, pre_busy
        alive = tm.freeze(FROZEN_TEXT)
        if alive:
            return False, busy_text(alive)
        post_busy = busy_text([], rescue_mod.rescue.is_running(), _upload_running(), _people_running())
        if post_busy:  # спасение, загрузка или «По людям» запустились между проверками
            tm.unfreeze()
            return False, post_busy
        _job = _new_job()
        try:
            _thread = threading.Thread(target=_run, args=(sources, cfg.get("download_dir"), expect),
                                       name="self-update", daemon=True)
            _thread.start()
        except RuntimeError:
            _job = None
            tm.unfreeze()
            return False, "Не получилось начать обновление — попробуйте ещё раз"
    log.info("обновление: начинаю (у нас %s, архив %s)", utils.APP_VERSION, sources[0].url)
    return True, "Обновляю программу — это займёт около минуты"


def release_sources(offered: dict) -> list[Source]:
    """Где взять новую версию: ZIP релиза, а если его нет или GitHub его не отдаёт — архив того же тега."""
    url, top = release_source(offered["version"])
    sources = [Source(url, top)]
    program = offered.get("zip")
    if program:
        sources.insert(0, Source(program["url"], ZIP_TOP, program["sha256"]))
    return sources


def _download_progress(got: int, total: int | None) -> None:
    _set(detail=f"{_mb(got)} из {_mb(total)}" if total else _mb(got))


def _download(sources: list[Source], dest: Path) -> str:
    """Скачивает архив и возвращает имя его верхней папки.

    Следующий адрес — только если по этому архив не пришёл. Архив с чужой контрольной суммой
    другим не заменяем: человек должен узнать, что ему прислали не то.
    """
    for source in sources[:-1]:
        try:
            return _download_from(source, dest)
        except NotDelivered as e:
            log.warning("обновление: не скачалось с %s (%s) — беру запасной архив", source.url, e.text)
    return _download_from(sources[-1], dest)


def _download_from(source: Source, dest: Path) -> str:
    size = download_zip(source.url, dest, progress=_download_progress, sha256=source.sha256)
    log.info("обновление: архив скачан, %d байт", size)
    return source.top


def _check_writable(project: Path) -> None:
    """В папку программы можно писать — иначе отказ сразу, а не на середине."""
    try:
        with tempfile.TemporaryFile(dir=project):
            pass
    except OSError as e:
        raise UpdateError(f"Нет прав на запись в папку программы ({_os_text(e)}), поэтому обновить её кнопкой "
                          "нельзя. Перенесите папку программы, например, в «Документы» и запустите её оттуда — "
                          f"или обновите вручную. {UNCHANGED}") from None


def _run(sources: list[Source], download_dir: str | None, expect: str | None = None) -> None:
    tmp: Path | None = None
    try:
        project = paths.PROJECT
        _check_writable(project)
        try:
            tmp = Path(tempfile.mkdtemp(prefix="yadisk-update-"))
        except OSError as e:
            raise UpdateError(f"Не удалось создать временную папку для архива ({_os_text(e)}). {UNCHANGED}") from None
        zip_path = tmp / "main.zip"
        top = _download(sources, zip_path)
        _step("check")
        release = check_archive(zip_path, top=top, expect=expect)
        _set(to=release.version)
        src = tmp / "new"
        extract_archive(zip_path, release, src)
        changes, skipped = plan_install(src, release, project, download_dir)
        if skipped:
            log.info("обновление: не трогаю данные пользователя: %s", ", ".join(skipped[:20]))
        _step("prepare")
        smoke_test(src, release, project)
        backup = _unique_backup_path(project / BACKUP_DIRNAME, utils.APP_VERSION)
        _set(backup=f"{BACKUP_DIRNAME}/{backup.name}")
        install(changes, project, backup, old=utils.APP_VERSION, new=release.version, on_step=_step,
                on_progress=lambda done, total: _set(detail=f"{done} из {total}"))
    except UpdateError as e:
        _fail(e.text, e.rolled_back)
        return
    except Exception as e:  # install() откатывает сам: сюда доходят только ошибки до замены файлов
        log.exception("обновление: непредвиденная ошибка")
        _fail(f"Непредвиденная ошибка ({e.__class__.__name__}). {UNCHANGED} {ASK_AUTHOR}", True)
        return
    finally:
        if tmp is not None:
            shutil.rmtree(tmp, ignore_errors=True)
    log.info("обновление: поставлено %s, версия %s", utils.files_text(len(changes)), release.version)
    prune_backups(project / BACKUP_DIRNAME)
    _installed(release.version, f"{BACKUP_DIRNAME}/{backup.name}")


def _fail(text: str, rolled_back: bool) -> None:
    _set(state="failed", error=text, rolled_back=rolled_back, detail=None, finished_at=time.time())
    log.warning("обновление не удалось: %s", text)
    if rolled_back:
        tm.unfreeze()
    else:
        tm.freeze(text)  # программа в папке перемешана: новые задачи запускать нельзя


def _installed(version: str, backup: str) -> None:
    """Файлы на месте: перезапуск лаунчером или просьба перезапустить вручную."""
    global _restart_timer
    mode = restart_mode()
    _write_marker(version, backup, mode)
    launcher = launcher_name()
    if mode == "auto":
        _set(state="restarting", step="restart", text=STEP_TEXT["restart"], detail=None)
        _say(f"\n  Программа обновлена до версии {version} — перезапускаю её…\n")
        timer = threading.Timer(RESTART_DELAY_SEC, _exit_for_restart)
        timer.daemon = True
        _restart_timer = timer
        timer.start()
        return
    _set(state="restart_manual", step="restart", text="Перезапустите программу", detail=None,
         finished_at=time.time())
    tm.freeze(restart_text(launcher))
    _say(f"\n  Программа обновлена до версии {version}.\n"
         f"  Закройте это окно и запустите {launcher} снова — тогда заработает новая версия.\n")


def _exit_for_restart() -> None:
    global exit_code, _fallback
    exit_code = RESTART_CODE
    log.info("обновление: останавливаю сервер, лаунчер запустит новую версию (код %d)", RESTART_CODE)
    hook = _restart_hook
    if hook is not None:
        hook()
    _fallback = threading.Timer(EXIT_FALLBACK_SEC, _hard_exit)
    _fallback.daemon = True
    _fallback.start()


def _hard_exit() -> None:
    """Сервер не остановился сам (завис запрос) — выходим, чтобы лаунчер запустил новую версию."""
    logging.shutdown()
    os._exit(RESTART_CODE)


def cancel_timers(keep_exit: bool = False) -> None:
    """Отменяет таймеры автоперезапуска и жёсткого выхода при остановке сервера.

    keep_exit — сервер остановлен ради новой версии, и жёсткий выход ещё нужен: открытое окно
    «Выбрать папку» держит свой поток, и без таймера программа ждала бы, пока его не закроют.
    """
    global _restart_timer, _fallback
    if _restart_timer is not None:
        _restart_timer.cancel()
        _restart_timer = None
    if _fallback is not None and not keep_exit:
        _fallback.cancel()
        _fallback = None


def wait_for_files(timeout: float = 60.0) -> None:
    """Сервер останавливают (Ctrl+C), а обновление как раз меняет файлы — даём ему закончить."""
    t = _thread
    job = job_status()
    if t is not None and t.is_alive() and job and job.get("step") in ("backup", "install"):
        _say("  Дожидаюсь конца обновления, чтобы не оставить программу наполовину заменённой…")
        t.join(timeout)


# ── Метка «программу только что обновили» ──


def _marker_path() -> Path:
    return paths.LOG_DIR / MARKER_NAME


def _write_marker(version: str, backup: str, mode: str) -> None:
    data = {"from": utils.APP_VERSION, "to": version, "at": time.time(), "port": _port, "restart": mode,
            "backup": backup}
    try:
        paths.LOG_DIR.mkdir(parents=True, exist_ok=True)
        _marker_path().write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    except OSError as e:
        log.warning("обновление: не записал метку перезапуска: %s", e)


def take_restart_marker(now: float | None = None) -> dict | None:
    """При запуске: эту версию только что поставило обновление? Сведения из метки или None."""
    global _updated
    path = _marker_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = None
    try:
        path.unlink()
    except OSError:
        pass
    now = time.time() if now is None else now
    if not isinstance(data, dict) or not isinstance(data.get("at"), (int, float)):
        return None
    if not 0 <= now - data["at"] <= MARKER_FRESH_SEC:
        return None
    if data.get("to") != utils.APP_VERSION:
        log.warning("обновление: метка про версию %s, а запущена %s", data.get("to"), utils.APP_VERSION)
        return None
    _updated = {"from": str(data.get("from") or ""), "to": utils.APP_VERSION, "at": now,
                "backup": data.get("backup")}
    log.info("запущена новая версия %s (была %s)", utils.APP_VERSION, _updated["from"])
    return data


def updated_info(now: float | None = None) -> dict | None:
    """/api/status.updated: «Программа обновлена до версии …» — первые минуты после перезапуска."""
    now = time.time() if now is None else now
    u = _updated
    return dict(u) if u and now - u["at"] < UPDATED_SHOW_SEC else None


# ── Демо-состояния: шаги обновления без GitHub ──


def demo_install() -> dict:
    return {"ok": True, "why": None, "busy": None, "restart": "auto", "launcher": "webui.bat"}


def demo_updated() -> dict:
    major, minor, patch = updates.parse_version(utils.APP_VERSION) or (0, 0, 0)
    before = f"{major}.{minor}.{patch - 1}" if patch else f"{major}.{max(minor - 1, 0)}.0"
    return {"from": before, "to": utils.APP_VERSION, "at": time.time(),
            "backup": f"{BACKUP_DIRNAME}/{before}_20261019-213005"}


def demo_job(kind: str) -> dict | None:
    current = utils.APP_VERSION
    latest = updates.demo(current)["latest"]
    job = dict(_new_job(), restart="auto", launcher="webui.bat", to=latest,
               backup=f"{BACKUP_DIRNAME}/{current}_20261019-213005")
    if kind == "update_running":
        job.update(step="install", text=STEP_TEXT["install"], detail="18 из 42")
    elif kind == "update_manual":
        job.update(state="restart_manual", step="restart", text="Перезапустите программу", restart="manual")
    elif kind == "update_failed":
        job.update(state="failed", step="install", error=(
            "Не удалось заменить файл webapp/rescue.py (Отказано в доступе) — возможно, его держит другая "
            "программа или антивирус. Всё вернул как было, работает прежняя версия. Попробуйте ещё раз чуть позже."))
    else:
        return None
    return job


def maybe_auto_install(_found: dict | None = None) -> bool:
    """Если включено «Устанавливать обновления автоматически», запускает установку в фоне.

    Срабатывает только когда: не демо, установка возможна, лаунчер умеет автоперезапуск
    (код 75), ничего не качается/не загружается/не сортируется, и эту версию ещё не пробовали.
    """
    global _auto_attempted_version
    if os.environ.get("YADISK_DEMO") == "1":
        return False
    if not config.get_settings().get("auto_update"):
        return False
    offered = updates.offered_version()
    if not offered:
        return False
    with _lock:
        if _auto_attempted_version == offered:
            return False
        if _job is not None and _job.get("state") in ("running", "restarting", "restart_manual"):
            return False
    cfg = config.get_config()
    info = install_info(cfg)
    if not info["ok"] or info["busy"] or info["restart"] != "auto":
        return False
    with _lock:
        if _auto_attempted_version == offered:
            return False
        _auto_attempted_version = offered
    ok, msg = start_install()
    if ok:
        log.info("автообновление: запускаю установку версии %s", offered)
    else:
        _auto_attempted_version = None  # установка и не начиналась — попробуем, когда программа освободится
        log.info("автообновление пропущено (%s): %s", offered, msg)
    return ok


def start_auto_install() -> None:
    """Каждые 10 минут пробует поставить найденную версию, и страница для этого не нужна.

    GitHub отвечает раз в 6 часов. Если тогда шло скачивание, следующая попытка была бы только
    через 6 часов — у кого программа качает часами, тот не обновился бы никогда.
    """
    global _auto_stop
    stop_auto_install()
    stop = _auto_stop = threading.Event()

    def loop() -> None:
        while not stop.wait(AUTO_EVERY_SEC):
            try:
                if os.environ.get("YADISK_DEMO") != "1" and config.get_settings().get("auto_update"):
                    updates.snapshot()  # прошло 6 часов — спросит GitHub
                    maybe_auto_install()
            except Exception as e:  # ошибка одной попытки не отменяет следующих
                log.warning("автообновление: %s: %s", type(e).__name__, e)

    threading.Thread(target=loop, name="auto-update", daemon=True).start()


def stop_auto_install() -> None:
    """Программу закрывают: обновление уже не начнётся."""
    if _auto_stop is not None:
        _auto_stop.set()


updates.set_on_found(maybe_auto_install)


# ── Адреса ──


@router.post("/api/update/check")
def api_update_check():
    """«Проверить обновления»: сразу спросить GitHub о последней версии."""
    res = updates.check_now()
    if res.get("state") == "available":
        res["install"] = install_info(config.get_config())
    return res


@router.post("/api/update/install")
def api_update_install():
    """«Обновить программу»: скачать новую версию с GitHub, поставить и перезапуститься."""
    ok, msg = start_install()
    return {"ok": ok, "msg": msg}
