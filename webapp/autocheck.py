"""Автоматическая проверка новых файлов: раз в несколько часов программа сама просит у Яндекса
свежий список и докачивает то, чего ещё нет.

Включается в «Настройках», по умолчанию выключена. Работает, пока программа открыта: вместе с
«Запускать вместе с компьютером» получается бэкап, о котором можно не вспоминать.

Сама проверка — обычный запуск скачивания (control.api_rescue_start): список старше шести часов он
собирает заново, а скачанное второй раз не качает. Здесь решается только одно — когда запускать.
Программа не начинает за человека то, чего он не просил: первое скачивание, остановленное вручную и
то, что ждёт его действия, автоматическая проверка не трогает.
"""

from __future__ import annotations

import logging
import os
import threading
import time

from webapp import config, paths, rescue as rescue_mod
from webapp.listing import RESCUE_RELIST_SEC, read_listing
from webapp.queue_db import db_has_pending, disk_db_stats, unlim_db_stats

log = logging.getLogger("webui")

TICK_SEC = 30
# После запуска программы: сначала продолжается прерванное скачивание (control.resume_after_restart)
FIRST_TICK_SEC = 120
# Попытка не началась (Яндекс не ответил, нет доступа) — следующая через полчаса
RETRY_SEC = 30 * 60
# Включили в «Настройках» — не бросаемся сразу: пока идёт скачивание, остальной выбор там закрыт
AFTER_SWITCH_SEC = 10 * 60
# Список считается старым, когда ему БОЛЬШЕ шести часов: минута запаса, чтобы не прийти раньше
MARGIN_SEC = 60
# /api/status опрашивают каждые 1,5 с — время следующей проверки пересчитываем реже
VIEW_TTL_SEC = 5

NOTE_FIRST = "Заработает после первого скачивания — запустите его на Главной"
NOTE_PAUSED = "Ждёт, пока вы продолжите скачивание, которое стоит на паузе"
NOTE_ACTION = "Ждёт вашего действия — оно описано на Главной"

_TABLES = {"disk": ("DB_FILE", "files"), "unlim": ("UNLIM_DB_FILE", "unlim_files")}


def _has_queue(sources: list[str]) -> bool:
    return any(db_has_pending(getattr(paths, attr), table)
               for name, (attr, table) in _TABLES.items() if name in sources)


def downloaded_now() -> int:
    """Сколько файлов скачано всего: разница после проверки — сколько нашлось и скачалось нового."""
    return sum(int(st.get("downloaded") or 0) for st in (disk_db_stats(), unlim_db_stats()))


class AutoCheck:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._not_before = 0.0  # раньше этого времени не пробуем: недавняя неудача или только что включили
        self._last_fail = ""    # о чём уже написали в ленте: одно и то же каждые полчаса не повторяем
        self._view: tuple[float, int, float | None, str] | None = None

    # ── когда ──

    def plan(self) -> tuple[float | None, str]:
        """Когда следующая проверка: (время, "") или (None, почему её пока не будет)."""
        st = config.get_settings()
        hours = st["autocheck_hours"]
        r = rescue_mod.rescue
        if not hours or r.is_running():  # пока идёт скачивание, список и так обновляется сам
            return None, ""
        if r.state == "failed":
            return None, NOTE_ACTION
        if r.state == "stopped" and not r.choice_changed:
            return None, NOTE_PAUSED
        listed = [rec["at"] for name in st["sources"] if (rec := read_listing(name))]
        if not listed:
            return None, NOTE_FIRST
        if _has_queue(st["sources"]):
            return None, NOTE_PAUSED
        # Диск и Безлимит собирают список не минута в минуту: ждём более поздний, иначе вышло бы два запуска
        # подряд. Но сильно отставший источник соседа не ждёт
        period = max(hours * 3600, RESCUE_RELIST_SEC)
        first = min(listed)
        at = max(t for t in listed if t - first < period / 2) + period + MARGIN_SEC
        return max(at, self._not_before), ""

    # ── запуск ──

    def tick(self, now: float | None = None) -> bool:
        """Пора ли проверять: если да — запускает. True — проверка началась."""
        now = time.time() if now is None else now
        at, _why = self.plan()
        if at is None or now < at:
            return False
        return self._go(now)

    def _go(self, now: float) -> bool:
        from webapp import control
        from webapp.tasks import organize_moving, tm

        if tm.frozen() or organize_moving() or control.busy_msg():
            return False  # обновление, сортировка или проверка файлов закончится — начнём на следующем шаге
        r = rescue_mod.rescue
        before = downloaded_now()
        res = control.api_rescue_start()
        self._not_before = now + RETRY_SEC
        if res.get("ok"):
            self._last_fail = ""
            r.mark_auto(before)
            r.note("run", "Автоматическая проверка: смотрю, не появились ли новые файлы")
            log.info("автоматическая проверка новых файлов началась")
            return True
        msg = str(res.get("msg") or "неизвестная причина")
        log.info("автоматическая проверка новых файлов не началась: %s", msg)
        if msg != self._last_fail:
            self._last_fail = msg
            r.note("warn", f"Автоматическая проверка новых файлов не началась: {msg}")
        return False

    # ── для интерфейса ──

    def switched(self) -> None:
        """Период только что выбрали в «Настройках»."""
        with self._lock:
            self._not_before = max(self._not_before, time.time() + AFTER_SWITCH_SEC)
            self._view = None

    def view(self, hours: int) -> dict:
        """/api/status.autocheck: {hours — период или 0, next_at — когда следующая, note — чего ждёт}."""
        now = time.time()
        with self._lock:
            hit = self._view
        if hit is None or hit[1] != hours or not 0 <= now - hit[0] < VIEW_TTL_SEC:
            at, note = self.plan() if hours else (None, "")
            hit = (now, hours, at, note)
            with self._lock:
                self._view = hit
        return {"hours": hours, "next_at": hit[2], "note": hit[3]}

    # ── фоновый поток ──

    def start(self) -> None:
        if self._thread is not None or os.environ.get("YADISK_DEMO") == "1":
            return
        self._thread = threading.Thread(target=self._loop, name="autocheck", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        wait = FIRST_TICK_SEC
        while not self._stop.wait(wait):
            wait = TICK_SEC
            try:
                self.tick()
            except Exception:  # noqa: BLE001 — проверка не должна остановиться навсегда из-за одного сбоя
                log.exception("автоматическая проверка новых файлов")


auto = AutoCheck()


def demo_view(kind: str) -> dict:
    """Демо: проверка включена, следующая — через пять с половиной часов."""
    done = kind in ("done", "done_partial")
    return {"hours": 12 if done else 0, "next_at": time.time() + 5.5 * 3600 if done else None, "note": ""}
