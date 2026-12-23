"""Управление фоновой задачей сканирования/загрузки и живой лентой событий для Web UI."""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
from collections import deque
from collections.abc import Callable
from typing import Any

from uploader import paths
from uploader.cookies import (
    CookieJarDict,
    CookiesFormatError,
    get_sk_uid,
    load_cookies,
    make_session,
)
from uploader.engine import (
    PROGRAM_FOLDER_NOTE,
    LiveProgress,
    UploadEngine,
    db_error_text,
    scan_source_folder,
)
from uploader.quota_guard import QuotaSnapshot, fetch_quota_snapshot
from uploader.state import UploadState, set_aside_damaged_db
from uploader.utils import (
    EXIT_AUTH,
    EXIT_INTERRUPTED,
    EXIT_OK,
    CancelledError,
    hhmm,
    human_bytes,
    is_damaged_db,
    to_long_path,
    validate_source_dir_safe,
)
from uploader.webapp import config as cfg_mod
from utils import pick_folder_dialog as _shared_pick_folder_dialog

log = logging.getLogger("unlim_uploader.webui")


def _default_frozen_check() -> str | None:
    try:
        from webapp.tasks import tm

        return tm.frozen()
    except Exception:  # noqa: BLE001
        return None


class UploadManager:
    """Потокобезопасный менеджер фоновой операции и сводки для GET /api/status."""

    def __init__(self, *, frozen_check: Callable[[], str | None] | None = None) -> None:
        self._lock = threading.RLock()  # add_event зовут и те, кто уже держит замок
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._frozen_check = frozen_check if frozen_check is not None else _default_frozen_check
        self._progress = LiveProgress()
        self._mode: str = "idle"
        self._running: bool = False
        self._exit_code: int | None = None
        self._message: str = ""
        self._events: deque[dict[str, str]] = deque(maxlen=120)
        self._account: dict[str, Any] | None = None
        self._account_checked_at: float = 0.0
        self._cookies_error: str | None = None
        self._cookies_sig: tuple[int, int] | None = None
        self._cookies_file_cache: tuple[tuple[str, int, int], dict[str, Any]] | None = None
        self._db_status_cache: dict[str, Any] = {"sig": None, "data": None}

    @staticmethod
    def _current_cookies_sig() -> tuple[int, int] | None:
        try:
            st = os.stat(paths.COOKIES_FILE)
            return (int(st.st_mtime_ns), int(st.st_size))
        except OSError:
            return None

    @staticmethod
    def _db_wal_sig(db_file: os.PathLike | str) -> tuple[Any, ...] | None:
        p = os.fspath(db_file)
        try:
            st = os.stat(p)
        except OSError:
            return None
        try:
            wst = os.stat(f"{p}-wal")
            wal_sig = (int(wst.st_mtime_ns), int(wst.st_size))
        except OSError:
            wal_sig = (None, None)
        return (p, int(st.st_ino), int(st.st_mtime_ns), int(st.st_size), wal_sig[0], wal_sig[1])

    def add_event(self, kind: str, text: str) -> None:
        with self._lock:
            self._events.appendleft({"at": hhmm(), "kind": kind, "text": text})

    def is_running(self) -> bool:
        with self._lock:
            return self._running

    def check_cookies_file(self) -> dict[str, Any]:
        sig = self._current_cookies_sig()
        if sig is None:
            with self._lock:
                self._cookies_file_cache = None
            return {"present": False, "ok": False, "error": "Данные входа ещё не добавлены"}
        full_sig = (os.fspath(paths.COOKIES_FILE), sig[0], sig[1])
        with self._lock:
            cached = self._cookies_file_cache
        if cached is not None and cached[0] == full_sig:
            return dict(cached[1])
        try:
            jar = load_cookies(paths.COOKIES_FILE)
            res: dict[str, Any] = {"present": True, "ok": True, "base_url": jar.base_url, "error": None}
        except (CookiesFormatError, OSError, UnicodeDecodeError) as e:
            res = {"present": True, "ok": False, "error": str(e)}
        with self._lock:
            self._cookies_file_cache = (full_sig, dict(res))
        return res

    def verify_account_live(self, jar: CookieJarDict | None = None) -> dict[str, Any]:
        """Живая проверка кук и квоты аккаунта Яндекса (с обязательным закрытием HTTP-сессии)."""
        session = (
            make_session(cookies=jar)
            if jar is not None
            else make_session(cookies_file=paths.COOKIES_FILE)
        )
        try:
            sk, uid = get_sk_uid(session)
            snap: QuotaSnapshot = fetch_quota_snapshot(session, sk, uid)
            info = snap.to_dict()
            info["base_url"] = getattr(session, "yadisk_base", "https://disk.yandex.ru")
        finally:
            session.close()
        with self._lock:
            self._account = info
            self._account_checked_at = time.time()
            self._cookies_error = None
            self._cookies_sig = self._current_cookies_sig()
        return info

    def set_account_cache(self, info: dict[str, Any] | None, error: str | None = None) -> None:
        with self._lock:
            self._account = info
            self._account_checked_at = time.time() if info else 0.0
            self._cookies_error = error
            self._cookies_sig = self._current_cookies_sig() if (info or error) else None

    def _open_queue(self) -> UploadState:
        """Очередь загрузки. Испорченную (сбой питания, полный диск) откладывает и начинает новую."""
        try:
            state = UploadState(paths.DB_FILE)
            state.check_health()
            return state
        except sqlite3.DatabaseError as e:
            if not is_damaged_db(e):
                raise
            log.warning("База очереди загрузки не читается: %s", e)
        kept = set_aside_damaged_db(paths.DB_FILE)
        self.add_event(
            "warn",
            f"Файл очереди загрузки был повреждён: сохранил его как {kept} и начал новую очередь. "
            "Уже загруженное повторно не загрузится — программа сверит папку с Безлимитом",
        )
        return UploadState(paths.DB_FILE)

    def start_scan(self, source_dir: str) -> str:
        clean_dir = validate_source_dir_safe(source_dir)
        if not os.path.isdir(to_long_path(clean_dir)):
            raise ValueError("Указанная папка на компьютере не найдена")

        stop_ev = threading.Event()
        prog = LiveProgress()
        prog.set_phase("scanning")

        with self._lock:
            frozen = self._frozen_check()
            if frozen:
                raise RuntimeError(str(frozen))
            if self._running:
                raise RuntimeError("Сейчас уже идёт другая операция")
            self._running = True
            self._stop_event = stop_ev
            self._progress = prog
            self._mode = "scan"
            self._exit_code = None
            self._message = f"Сканирую папку {clean_dir}…"

        self.add_event("run", f"Начинаю проверку папки {clean_dir} (файлы не меняются)")

        def _worker() -> None:
            try:
                state = self._open_queue()

                def _on_prog(n: int) -> None:
                    with prog.lock:
                        prog.scanned_files = n

                res = scan_source_folder(
                    clean_dir,
                    state,
                    stop_event=stop_ev,
                    on_progress=_on_prog,
                )
                st = state.stats(clean_dir)
                msg = (
                    f"Проверка завершена: найдено {res.photos} фото и {res.videos} видео "
                    f"({human_bytes(st['media_bytes'])}), пропущено неподходящих: {res.unsupported}"
                )
                if res.program_folder:
                    self.add_event("info", PROGRAM_FOLDER_NOTE)
                if res.unreadable_dirs or res.unreadable_files:
                    self.add_event("warn", res.unreadable_text())
                    msg += f" (не прочитано папок: {res.unreadable_dirs}, файлов: {res.unreadable_files})"
                    self.add_event("warn", msg)
                else:
                    self.add_event("ok", msg)
                prog.set_phase("done")
                with self._lock:
                    self._exit_code = EXIT_OK
                    self._message = msg
            except CancelledError:
                msg = "Проверка папки остановлена пользователем"
                self.add_event("info", msg)
                prog.set_phase("idle")
                with self._lock:
                    self._exit_code = EXIT_INTERRUPTED
                    self._message = msg
            except Exception as e:  # noqa: BLE001
                log.exception("Сбой сканирования папки")
                text = db_error_text(e) if isinstance(e, sqlite3.Error) else str(e)
                self.add_event("err", f"Ошибка сканирования: {text}")
                prog.set_phase("error")
                with self._lock:
                    self._exit_code = 1
                    self._message = text
            finally:
                with self._lock:
                    self._running = False

        t = threading.Thread(target=_worker, name="webui-scan", daemon=True)
        try:
            with self._lock:
                self._thread = t
            t.start()
        except BaseException:
            with self._lock:
                self._running = False
                self._thread = None
            raise
        return clean_dir

    def start_upload(
        self,
        *,
        source_dir: str,
        allow_quota_count: bool = False,
        refresh_index: bool = False,
        watch_mode: bool | None = None,
    ) -> str:
        clean_dir = validate_source_dir_safe(source_dir)
        if not os.path.isdir(to_long_path(clean_dir)):
            raise ValueError("Выберите существующую папку на компьютере")
        ck = self.check_cookies_file()
        if not ck["ok"]:
            raise ValueError(ck["error"] or "Сначала добавьте данные входа (cookies)")

        cfg = cfg_mod.get_config()
        use_watch = cfg["watch_mode"] if watch_mode is None else bool(watch_mode)

        stop_ev = threading.Event()
        prog = LiveProgress()

        with self._lock:
            frozen = self._frozen_check()
            if frozen:
                raise RuntimeError(str(frozen))
            if self._running:
                raise RuntimeError("Загрузка уже запущена")
            self._running = True
            self._stop_event = stop_ev
            self._progress = prog
            self._mode = "watch" if use_watch else "upload"
            self._exit_code = None
            self._message = "Запускаю загрузку в Безлимит…"

        self.add_event("run", f"Старт загрузки из папки {clean_dir}")

        def _worker() -> None:
            try:
                state = self._open_queue()
                engine = UploadEngine(
                    state,
                    workers=cfg["max_workers"],
                    chunk_mb=cfg["chunk_mb"],
                    strict_quota_guard=cfg["strict_quota_guard"],
                    allow_quota_count=allow_quota_count,
                    refresh_remote_index=refresh_index,
                    cookies_file=paths.COOKIES_FILE,
                    on_event=self.add_event,
                    progress=prog,
                    stop_event=stop_ev,
                )
                try:
                    if use_watch:
                        summary = engine.run_watch(
                            clean_dir, interval_sec=cfg["watch_interval_sec"]
                        )
                    else:
                        summary = engine.run_once(clean_dir)
                finally:
                    engine.close()

                if summary.exit_code == EXIT_AUTH:
                    self.set_account_cache(None, summary.message)
                elif summary.quota_after is not None:
                    self.set_account_cache(summary.quota_after.to_dict(), None)
                elif summary.quota_before is not None:
                    self.set_account_cache(summary.quota_before.to_dict(), None)

                with self._lock:
                    self._exit_code = summary.exit_code
                    self._message = summary.message
            except Exception as e:  # noqa: BLE001
                log.exception("Сбой фоновой загрузки")
                text = db_error_text(e) if isinstance(e, sqlite3.Error) else str(e)
                self.add_event("err", f"Непредвиденная ошибка: {text}")
                prog.set_phase("error")
                with self._lock:
                    self._exit_code = 1
                    self._message = text
            finally:
                with self._lock:
                    self._running = False

        t = threading.Thread(target=_worker, name="webui-upload", daemon=True)
        try:
            with self._lock:
                self._thread = t
            t.start()
        except BaseException:
            with self._lock:
                self._running = False
                self._thread = None
            raise
        return clean_dir

    def stop(self) -> bool:
        with self._lock:
            if not self._running:
                return False
            ev = self._stop_event
        ev.set()
        self.add_event("info", "Запрошена остановка — завершаю текущий шаг…")
        return True

    def shutdown(self, timeout: float = 10.0) -> None:
        """Корректно останавливает фоновую задачу и ждёт её завершения при закрытии сервера."""
        with self._lock:
            ev = self._stop_event
            t = self._thread
        ev.set()
        if t is not None and t.is_alive():
            t.join(timeout=timeout)
            if t.is_alive():
                log.warning(
                    "Фоновый поток загрузки не завершился за %.1f с при остановке сервера", timeout
                )

    def retry_failed(self) -> tuple[bool, int | str]:
        """Потокобезопасно возвращает failed-файлы выбранной папки в очередь под self._lock."""
        with self._lock:
            if self._running:
                return False, "Сначала остановите текущую загрузку"
            if paths.DB_FILE.exists():
                state = self._open_queue()
                count = state.retry_failed(state.get_meta("source_dir"))
            else:
                count = 0
            self._events.appendleft(
                {
                    "at": hhmm(),
                    "kind": "info",
                    "text": f"Возвращено в очередь для повтора: {count}",
                }
            )
            return True, count

    def clear_queue(self) -> tuple[bool, str]:
        """Потокобезопасно очищает локальную очередь загрузки под self._lock."""
        with self._lock:
            if self._running:
                return False, "Сначала остановите текущую загрузку"
            if paths.DB_FILE.exists():
                self._open_queue().clear_queue()
            msg = "Локальная очередь загрузки очищена (оригиналы на диске и облако не затронуты)"
            self._events.appendleft({"at": hhmm(), "kind": "info", "text": msg})
            return True, msg

    def status_dict(self) -> dict[str, Any]:
        cfg = cfg_mod.get_config()
        db_file = paths.DB_FILE
        db_sig = self._db_wal_sig(db_file)
        if db_sig is None:
            with self._lock:
                self._db_status_cache = {"sig": None, "data": None}
            stats = UploadState.empty_stats()
            source_saved = None
            last_scan_at = None
            remote_indexed_at = None
        else:
            with self._lock:
                cached_db = (
                    self._db_status_cache["data"]
                    if self._db_status_cache["sig"] == db_sig
                    else None
                )
            if cached_db is not None:
                stats_raw, source_saved, last_scan_at, remote_indexed_at = cached_db
                stats = dict(stats_raw)
            else:
                stats, source_saved, last_scan_at, remote_indexed_at = UploadState.read_status_snapshot(
                    db_file
                )
                with self._lock:
                    self._db_status_cache = {
                        "sig": db_sig,
                        "data": (dict(stats), source_saved, last_scan_at, remote_indexed_at),
                    }
        ck = self.check_cookies_file()
        cur_sig = self._current_cookies_sig()
        with self._lock:
            if (self._account is not None or self._cookies_error is not None) and (
                cur_sig != self._cookies_sig
            ):
                self._account = None
                self._account_checked_at = 0.0
                self._cookies_error = None
                self._cookies_sig = None
            running = self._running
            mode = self._mode
            exit_code = self._exit_code
            message = self._message
            events = list(self._events)
            account = dict(self._account) if self._account else None
            cookies_err = self._cookies_error
            live_snap = self._progress.snapshot()
        if cookies_err and ck["ok"]:
            ck["ok"] = False
            ck["error"] = cookies_err
        return {
            "running": running,
            "mode": mode,
            "exit_code": exit_code,
            "message": message,
            "config": cfg,
            "cookies": ck,
            "account": account,
            "stats": stats,
            "live": live_snap,
            "events": events,
            "source_saved": source_saved,
            "last_scan_at": last_scan_at,
            "remote_indexed_at": remote_indexed_at,
        }


manager = UploadManager()


def pick_folder_dialog(initial_dir: str = "") -> tuple[str | None, str | None]:
    """Открывает системное окно выбора папки: (путь | None, ошибка | None)."""
    res = _shared_pick_folder_dialog(
        initial_dir=initial_dir, title="Выберите папку с фото и видео"
    )
    if not res.get("ok"):
        err = str(res.get("error") or "Не удалось открыть системное окно выбора папки")
        log.warning("%s", err)
        return None, err
    chosen = str(res.get("path") or "").strip()
    return (chosen or None), None
