"""Live-наблюдалка прогресса скачивания.

Каждые 2 секунды читает state.db, перерисовывает экран:
проценты, скорость, ETA, последние скачанные файлы.

Запуск: двойной клик по tools/watch.bat или `uv run core/watch.py` в терминале.
Закрыть: Ctrl+C или просто закрыть окно.
"""

from __future__ import annotations

import os
import sqlite3
import sys
import time
from collections import deque
from pathlib import Path

_PROJECT_ROOT = str(Path(__file__).resolve().parent.parent)
if _PROJECT_ROOT not in sys.path:
    sys.path.append(_PROJECT_ROOT)

from state import DEFERRED_MARKER  # noqa: E402
from utils import (  # noqa: E402
    TELEGRAM_CHANNEL,
    ensure_utf8_stdio,
    human_bytes,
    human_duration_ru as human_duration,  # noqa: E402
    sqlite_ro_uri,
)

REFRESH_SEC = 2.0
HISTORY_LEN = 30   # храним последние N измерений для скорости / ETA
RECENT_LIMIT = 6   # сколько последних файлов показывать

DB_FILE = Path(__file__).resolve().parent.parent / "state.db"


def clear_screen() -> None:
    os.system("cls" if os.name == "nt" else "clear")


def progress_bar(pct: float, width: int = 40) -> str:
    pct = max(0.0, min(100.0, pct))
    filled = int(width * pct / 100)
    return "[" + "█" * filled + "░" * (width - filled) + f"] {pct:5.1f}%"


def fetch_state() -> dict | None:
    """Читает текущее состояние из БД. None если БД ещё не создана."""
    if not DB_FILE.exists():
        return None
    conn = None
    try:
        conn = sqlite3.connect(sqlite_ro_uri(DB_FILE), uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        # Статистика
        stats = {
            "pending": 0,
            "downloaded": 0,
            "skipped": 0,
            "failed": 0,
            "total": 0,
            "bytes_total": 0,
            "bytes_done": 0,
            "not_selected": 0,
        }
        # skipped с ошибкой — сняты выбором папок и типов или дубликаты: их не качают, это
        # не «уже было локально» и не часть того, что осталось скачать
        for row in conn.execute(
            "SELECT status, (status = 'skipped' AND error IS NOT NULL) AS excluded, "
            "COUNT(*) AS n, COALESCE(SUM(size), 0) AS b FROM files GROUP BY status, excluded"
        ):
            if row["excluded"]:
                stats["not_selected"] += row["n"]
                continue
            stats[row["status"]] = stats.get(row["status"], 0) + row["n"]
            stats["total"] += row["n"]
            stats["bytes_total"] += row["b"] or 0
            if row["status"] in ("downloaded", "skipped"):
                stats["bytes_done"] += row["b"] or 0

        # Отложенные: pending, чьи серверы хранения Яндекса молчат. Их не качают, а ждут
        stats["deferred"] = stats["deferred_hosts"] = 0
        try:
            row = conn.execute(
                "SELECT COUNT(*) AS n, COUNT(DISTINCT storage_host) AS h FROM files "
                "WHERE status='pending' AND error LIKE ?", (DEFERRED_MARKER + "%",)).fetchone()
            stats["deferred"], stats["deferred_hosts"] = row["n"], row["h"]
        except sqlite3.OperationalError as e:  # база версии до 1.2: колонки storage_host нет
            if "no such column" not in str(e).lower():
                raise

        # Последние скачанные
        recent = list(
            conn.execute(
                "SELECT remote_path, size, status, downloaded_at "
                "FROM files "
                "WHERE downloaded_at IS NOT NULL "
                "ORDER BY downloaded_at DESC LIMIT ?",
                (RECENT_LIMIT,),
            )
        )

        # Последние fail
        recent_fail = list(
            conn.execute(
                "SELECT remote_path, error FROM files "
                "WHERE status='failed' ORDER BY rowid DESC LIMIT 3"
            )
        )

        return {"stats": stats, "recent": recent, "fail": recent_fail}
    except sqlite3.Error as e:
        return {"error": str(e)}
    finally:
        if conn is not None:
            conn.close()


def main() -> int:
    ensure_utf8_stdio()  # кириллица в Windows-консоли

    history: deque[tuple[float, int, int]] = deque(maxlen=HISTORY_LEN)
    started_at = time.monotonic()

    try:
        print("Жду появления state.db...")
        while not DB_FILE.exists():
            time.sleep(1)

        while True:
            data = fetch_state()
            now = time.monotonic()

            clear_screen()
            print("=" * 70)
            print("  ЯНДЕКС.ДИСК — ПРОГРЕСС СКАЧИВАНИЯ (by Davron)")
            print(f"  Канал проекта: {TELEGRAM_CHANNEL} | Обновление: каждые {REFRESH_SEC:.0f} сек")
            print("=" * 70)

            if not data:
                print("\nБаза данных не найдена. Запусти scan/download.")
                time.sleep(REFRESH_SEC)
                continue
            if "error" in data:
                print(f"\nОшибка чтения БД: {data['error']}")
                time.sleep(REFRESH_SEC)
                continue

            s = data["stats"]
            total = s["total"]
            done = s["downloaded"] + s["skipped"]
            pct_files = (done / total * 100) if total else 0
            bytes_done = s["bytes_done"]
            bytes_total = s["bytes_total"]
            pct_bytes = (bytes_done / bytes_total * 100) if bytes_total else 0

            history.append((now, done, bytes_done))

            # Скорость считаем по окну истории (примерно за последние N*REFRESH сек)
            if len(history) >= 2:
                t0, f0, b0 = history[0]
                dt = now - t0
                if dt > 0:
                    files_per_sec = max(0.0, (done - f0) / dt)
                    bytes_per_sec = max(0.0, (bytes_done - b0) / dt)
                else:
                    files_per_sec = 0
                    bytes_per_sec = 0
            else:
                files_per_sec = 0
                bytes_per_sec = 0

            # Прогноз — только по тем, что ещё не пробовали: отложенные ждут Яндекса, а не очереди
            untried = max(0, s["pending"] - s["deferred"])
            eta_sec = (untried / files_per_sec) if files_per_sec > 0 and untried else None

            print("\n  ФАЙЛЫ:")
            print(f"  {progress_bar(pct_files)}  {done} / {total}")

            print("\n  ОБЪЁМ:")
            print(
                f"  {progress_bar(pct_bytes)}  "
                f"{human_bytes(bytes_done)} / {human_bytes(bytes_total)}"
            )

            print("\n  СТАТУСЫ:")
            print(f"     скачано:   {s['downloaded']:>6}")
            print(f"     пропущено: {s['skipped']:>6}  (уже было локально)")
            print(f"     в очереди: {untried:>6}  (ещё не пробовали)")
            print(f"     ждут Яндекса: {s['deferred']:>3}  (серверов хранения: {s['deferred_hosts']})")
            print(f"     ОШИБОК:    {s['failed']:>6}")
            if s["not_selected"]:
                print(f"     не выбрано: {s['not_selected']:>5}  (сняты в «Настройках» или дубликаты — не качаются)")

            print("\n  СКОРОСТЬ:")
            print(f"     {files_per_sec:6.2f} файл/сек   {human_bytes(bytes_per_sec)}/сек")
            print(f"     осталось:  ~{human_duration(eta_sec)}")
            print(f"     работает:  {human_duration(now - started_at)}")

            if data["recent"]:
                print("\n  ПОСЛЕДНИЕ:")
                for r in data["recent"]:
                    name = r["remote_path"].rsplit("/", 1)[-1]
                    if len(name) > 55:
                        name = name[:52] + "..."
                    tag = "OK " if r["status"] == "downloaded" else "skip"
                    print(f"     [{tag}] {name}")

            if data["fail"]:
                print("\n  ПОСЛЕДНИЕ ЗАМЕЧАНИЯ (СЕРВЕРЫ ЯНДЕКСА / СЕТЬ):")
                for f in data["fail"]:
                    name = f["remote_path"].rsplit("/", 1)[-1]
                    if len(name) > 40:
                        name = name[:37] + "..."
                    err = (f["error"] or "")[:45]
                    tag = "ЯНДЕКС" if any(w in err.lower() for w in ("сервер", "50", "429", "timeout", "reset")) else "FAIL"
                    print(f"     [{tag}] {name} — {err}")
                print(f"     (Новости о сбоях дата-центров Яндекса: {TELEGRAM_CHANNEL})")

            if s["deferred"] and not untried:
                print("\n  Всё, что Яндекс отдаёт сейчас, уже скачано. Остальные файлы лежат на серверах,")
                print("  которые молчат, — новые попытки почти все неудачные, это не поломка.")
                print("  Повторять их сам будет:  uv run core/main.py download --wait")

            # Если всё доделано — мигаем и выходим
            if total > 0 and s["pending"] == 0:
                print("\n" + "=" * 70)
                print("  ✅ ГОТОВО! Все файлы обработаны.")
                if s["failed"] > 0:
                    print(f"  ⚠️  Недокачано файлов: {s['failed']} (обычно сбои узлов Яндекса).")
                    print("     Запустите повтор:  uv run core/main.py retry-failed")
                    print(f"     Статус работы серверов и помощь:  {TELEGRAM_CHANNEL}")
                print("=" * 70)
                break

            time.sleep(REFRESH_SEC)
    except KeyboardInterrupt:
        print("\nЗакрываю.")
        return 0

    return 0


if __name__ == "__main__":
    sys.exit(main())
