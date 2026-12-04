"""Чистые функции форматирования текста, размеров, времени и безопасных CSV-ячеек."""

from __future__ import annotations

import calendar
import math
import time

_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r", "\n")


def human_bytes(n: float) -> str:
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024:
            return f"{n:.2f} {unit}"
        n /= 1024
    return f"{n:.2f} PB"


def human_duration(seconds: float | None) -> str:
    """Форматирует длительность в формат HH:MM:SS."""
    if seconds is None or seconds < 0 or math.isnan(seconds):
        return "00:00:00"
    seconds = int(seconds)
    h = seconds // 3600
    m = (seconds % 3600) // 60
    s = seconds % 60
    return f"{h:02d}:{m:02d}:{s:02d}"


def human_duration_ru(seconds: float | None) -> str:
    """Форматирует длительность в читаемый русский вид (1ч 02м 03с)."""
    if seconds is None or seconds < 0 or math.isnan(seconds):
        return "—"
    seconds = int(seconds)
    h = seconds // 3600
    m = (seconds % 3600) // 60
    s = seconds % 60
    if h > 0:
        return f"{h}ч {m:02d}м {s:02d}с"
    if m > 0:
        return f"{m}м {s:02d}с"
    return f"{s}с"


def plural(n: int, one: str, few: str, many: str) -> str:
    """Форма слова для числа: plural(3, "файл", "файла", "файлов") → «файла»."""
    n = abs(int(n))
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


def files_text(n: int) -> str:
    """«1 234 файла»: тысячи разделены пробелом, слово — в нужной форме."""
    return f"{int(n):,}".replace(",", " ") + " " + plural(n, "файл", "файла", "файлов")


def hhmm(ts: float | None) -> str:
    """Местное время «14:05»; пустая строка, если времени нет."""
    return time.strftime("%H:%M", time.localtime(ts)) if ts else ""


def deferred_round_text(waited: int, downloaded: int) -> str:
    """Итог повтора отложенных файлов — по нему видно, оживают ли серверы Яндекса.

    waited — сколько файлов ждали Яндекса перед попыткой, downloaded — сколько скачалось за неё.
    Доля успешных попыток падает, когда живые файлы уже скачаны: остаются те, чьи серверы
    молчат. Эта строка показывает именно повторы, а не общую долю.
    """
    of = f"{int(waited):,}".replace(",", " ") + " " + plural(waited, "файла", "файлов", "файлов")
    if not downloaded:
        return f"Яндекс пока не отдал ни одного из {of}, ждавших его: их серверы хранения ещё молчат"
    got = f"{int(downloaded):,}".replace(",", " ")
    share = f" ({downloaded * 100 // waited}%)" if 0 < downloaded <= waited else ""
    return f"Из {of}, ждавших Яндекса, скачано {got}{share}"


def utc_ts(value) -> float | None:
    """downloaded_at из баз ('YYYY-MM-DD HH:MM:SS' или с 'T', время UTC) → секунды эпохи."""
    if not value:
        return None
    try:
        return float(calendar.timegm(time.strptime(str(value)[:19].replace("T", " "), "%Y-%m-%d %H:%M:%S")))
    except ValueError:
        return None


def csv_safe(value: object) -> str:
    """Защита от CSV-инъекции формул в Excel/LibreOffice (=, +, -, @, tab, CR, LF, вкл. после пробелов)."""
    text = "" if value is None else str(value)
    stripped = text.lstrip(" \t\r\n")
    if (text and text[0] in _CSV_FORMULA_PREFIXES) or (stripped and stripped[0] in _CSV_FORMULA_PREFIXES):
        return "'" + text
    return text
