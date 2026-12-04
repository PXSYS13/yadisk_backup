"""Новогодние итоги года вашего архива — только чтение локальных баз, без приватных путей.

Агрегирует сохранённые файлы, объём, категории, загрузки в Безлимит и распознанных людей
из локальных SQLite-баз программы. В ответ попадают только обезличенные счётчики,
доли категорий и даты на уровне дня/месяца: имена файлов, папок, людей и ссылки никогда
не покидают базу и не возвращаются API.
"""

from __future__ import annotations

import copy
import logging
import sqlite3
import threading
from collections import Counter
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter

from utils import CATEGORY_LABELS, categorize
from webapp import paths
from webapp.db_predicates import connect_ro, db_wal_sig
from webapp.demo import demo_on
from webapp.texts import ru_bytes

log = logging.getLogger("webui.year_summary")

router = APIRouter()

_MONTHS_RU = (
    "",
    "Январь",
    "Февраль",
    "Март",
    "Апрель",
    "Май",
    "Июнь",
    "Июль",
    "Август",
    "Сентябрь",
    "Октябрь",
    "Ноябрь",
    "Декабрь",
)

_MIN_PLAUSIBLE_YEAR = 1990

_SUMMARY_LOCK = threading.Lock()
_SUMMARY_CACHE: dict[str, Any] = {"key": None, "data": None}


def _note_day(bounds: list[str | None], day: str | None) -> None:
    """Обновляет бегущие границы min/max дня без накопления списка всех дат."""
    if not day:
        return
    if bounds[0] is None or day < bounds[0]:
        bounds[0] = day
    if bounds[1] is None or day > bounds[1]:
        bounds[1] = day


def _summary_years(now: datetime | None = None) -> tuple[int, int]:
    """Какой год подводим в итогах: в январе — только что завершившийся, иначе текущий."""
    dt = now or datetime.now()
    if dt.month == 1:
        return dt.year - 1, dt.year
    return dt.year, dt.year + 1


def _parse_iso_day(raw: Any) -> str | None:
    """Достаёт дату YYYY-MM-DD из текстового timestamp или unix-времени."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        if raw < 946684800 or raw > 4102444800:  # 2000..2100
            return None
        return datetime.fromtimestamp(float(raw), tz=timezone.utc).strftime("%Y-%m-%d")
    s = str(raw).strip()
    if len(s) >= 10 and s[4] == "-" and s[7] == "-":
        day = s[:10]
        if day[:4].isdigit() and day[5:7].isdigit() and day[8:10].isdigit():
            try:
                date.fromisoformat(day)
            except ValueError:
                return None
            return day
    return None


def _plausible_year_from_ts(raw: Any, max_year: int) -> int | None:
    """Извлекает правдоподобный год съёмки из unix-времени (1990..max_year)."""
    if raw is None or isinstance(raw, bool):
        return None
    try:
        ts = float(raw)
    except (TypeError, ValueError):
        return None
    if ts <= 0:
        return None
    try:
        year = datetime.fromtimestamp(ts, tz=timezone.utc).year
    except (OSError, OverflowError, ValueError):
        return None
    if _MIN_PLAUSIBLE_YEAR <= year <= max_year:
        return year
    return None


def _month_label(ym: str) -> str:
    """Превращает '2026-11' в 'Ноябрь 2026'."""
    parts = ym.split("-")
    if len(parts) != 2 or not parts[0].isdigit() or not parts[1].isdigit():
        return ym
    month_idx = int(parts[1])
    if 1 <= month_idx <= 12:
        return f"{_MONTHS_RU[month_idx]} {parts[0]}"
    return ym


def _categorize_unlim(name: str | None, mime: str | None) -> str:
    """Определяет категорию файла Безлимита по MIME или расширению."""
    m = (mime or "").lower()
    if m.startswith("image/"):
        return "photos"
    if m.startswith("video/"):
        return "videos"
    if m.startswith("audio/"):
        return "audio"
    return categorize(name or "")


def _rank_for_archive(total_files: int, total_bytes: int, uploaded_files: int) -> dict[str, str]:
    """Тёплое праздничное звание по масштабу сохранённого архива."""
    gb = total_bytes / (1024 ** 3)
    if total_files <= 0 and uploaded_files <= 0:
        return {
            "title": "Готов к первому бэкапу",
            "subtitle": "Запустите сохранение, и здесь появятся живые итоги вашего архива.",
        }
    if gb >= 500 or total_files >= 100_000:
        return {
            "title": "Хранитель большого архива",
            "subtitle": "Огромная коллекция файлов, фото и видео надёжно защищена на локальном диске.",
        }
    if gb >= 50 or total_files >= 10_000:
        return {
            "title": "Хранитель семейного архива",
            "subtitle": "Ваши фотографии, видео и документы надёжно сохранены локально.",
        }
    if gb >= 5 or total_files >= 1_000:
        return {
            "title": "Бережный коллекционер",
            "subtitle": "Тысячи важных моментов и документов уже лежат в безопасности рядом с вами.",
        }
    return {
        "title": "Надёжный старт",
        "subtitle": "Первые файлы уже сохранены — архив растёт с каждым запуском.",
    }


def _scan_disk_db(
    db_file: Path,
    cat_files: Counter[str],
    cat_bytes: Counter[str],
    month_files: Counter[str],
    day_bounds: list[str | None],
    *,
    errors: list[bool] | None = None,
) -> tuple[int, int, int]:
    """Читает статистику скачанного из state.db (только чтение)."""
    if not db_file.exists():
        return 0, 0, 0
    files_count = 0
    bytes_total = 0
    largest = 0
    conn: sqlite3.Connection | None = None
    try:
        conn = connect_ro(db_file)
        cur = conn.execute(
            "SELECT remote_path, COALESCE(size, 0) AS sz, downloaded_at "
            "FROM files WHERE status = 'downloaded' OR (status = 'skipped' AND error IS NULL)"
        )
        for row in cur:
            sz = max(0, int(row["sz"] or 0))
            files_count += 1
            bytes_total += sz
            if sz > largest:
                largest = sz
            cat = categorize(row["remote_path"] or "")
            cat_files[cat] += 1
            cat_bytes[cat] += sz
            day = _parse_iso_day(row["downloaded_at"])
            if day:
                _note_day(day_bounds, day)
                month_files[day[:7]] += 1
    except (sqlite3.Error, OSError) as exc:
        log.debug("year_summary: не удалось прочитать %s: %s", db_file.name, exc)
        if errors is not None:
            errors.append(True)
    finally:
        if conn is not None:
            conn.close()
    return files_count, bytes_total, largest


def _scan_unlim_db(
    db_file: Path,
    cat_files: Counter[str],
    cat_bytes: Counter[str],
    month_files: Counter[str],
    day_bounds: list[str | None],
    max_year: int,
    *,
    errors: list[bool] | None = None,
) -> tuple[int, int, int, int | None]:
    """Читает статистику скачанного из unlim_state.db (только чтение)."""
    if not db_file.exists():
        return 0, 0, 0, None
    files_count = 0
    bytes_total = 0
    largest = 0
    oldest_year: int | None = None
    conn: sqlite3.Connection | None = None
    try:
        conn = connect_ro(db_file)
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(unlim_files)")}
        has_file_time = "file_time" in cols
        has_mime = "mime" in cols
        sql = (
            "SELECT name, COALESCE(size, 0) AS sz, downloaded_at"
            + (", mime" if has_mime else ", NULL AS mime")
            + (", file_time" if has_file_time else ", NULL AS file_time")
            + " FROM unlim_files WHERE status = 'downloaded'"
        )
        for row in conn.execute(sql):
            sz = max(0, int(row["sz"] or 0))
            files_count += 1
            bytes_total += sz
            if sz > largest:
                largest = sz
            cat = _categorize_unlim(row["name"], row["mime"])
            cat_files[cat] += 1
            cat_bytes[cat] += sz
            day = _parse_iso_day(row["downloaded_at"])
            if day:
                _note_day(day_bounds, day)
                month_files[day[:7]] += 1
            if has_file_time:
                y = _plausible_year_from_ts(row["file_time"], max_year)
                if y is not None and (oldest_year is None or y < oldest_year):
                    oldest_year = y
    except (sqlite3.Error, OSError) as exc:
        log.debug("year_summary: не удалось прочитать %s: %s", db_file.name, exc)
        if errors is not None:
            errors.append(True)
    finally:
        if conn is not None:
            conn.close()
    return files_count, bytes_total, largest, oldest_year


def _scan_links_db(
    db_file: Path,
    cat_files: Counter[str],
    cat_bytes: Counter[str],
    month_files: Counter[str],
    day_bounds: list[str | None],
    max_year: int,
    *,
    errors: list[bool] | None = None,
) -> tuple[int, int, int, int, int | None]:
    """Читает статистику скачанного по публичным ссылкам (links_state.db)."""
    if not db_file.exists():
        return 0, 0, 0, 0, None
    link_ids: set[int] = set()
    files_count = 0
    bytes_total = 0
    largest = 0
    oldest_year: int | None = None
    conn: sqlite3.Connection | None = None
    try:
        conn = connect_ro(db_file)
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(link_files)")}
        has_file_time = "file_time" in cols
        sql = (
            "SELECT link_id, path, COALESCE(size, 0) AS sz, downloaded_at"
            + (", file_time" if has_file_time else ", NULL AS file_time")
            + " FROM link_files WHERE status = 'downloaded'"
        )
        for row in conn.execute(sql):
            sz = max(0, int(row["sz"] or 0))
            link_ids.add(int(row["link_id"]))
            files_count += 1
            bytes_total += sz
            if sz > largest:
                largest = sz
            cat = categorize(row["path"] or "")
            cat_files[cat] += 1
            cat_bytes[cat] += sz
            day = _parse_iso_day(row["downloaded_at"])
            if day:
                _note_day(day_bounds, day)
                month_files[day[:7]] += 1
            if has_file_time:
                y = _plausible_year_from_ts(row["file_time"], max_year)
                if y is not None and (oldest_year is None or y < oldest_year):
                    oldest_year = y
    except (sqlite3.Error, OSError) as exc:
        log.debug("year_summary: не удалось прочитать %s: %s", db_file.name, exc)
        if errors is not None:
            errors.append(True)
    finally:
        if conn is not None:
            conn.close()
    return len(link_ids), files_count, bytes_total, largest, oldest_year


def _scan_upload_db(
    db_file: Path,
    day_bounds: list[str | None],
    *,
    errors: list[bool] | None = None,
) -> tuple[int, int]:
    """Читает статистику загруженного в Безлимит (upload_unlim_state.db)."""
    if not db_file.exists():
        return 0, 0
    files_count = 0
    bytes_total = 0
    conn: sqlite3.Connection | None = None
    try:
        conn = connect_ro(db_file)
        row = conn.execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(size), 0) AS b, "
            "MIN(uploaded_at) AS first_at, MAX(uploaded_at) AS last_at "
            "FROM upload_files WHERE status = 'uploaded'"
        ).fetchone()
        if row:
            files_count = int(row["n"] or 0)
            bytes_total = max(0, int(row["b"] or 0))
            for raw_ts in (row["first_at"], row["last_at"]):
                day = _parse_iso_day(raw_ts)
                if day:
                    _note_day(day_bounds, day)
    except (sqlite3.Error, OSError) as exc:
        log.debug("year_summary: не удалось прочитать %s: %s", db_file.name, exc)
        if errors is not None:
            errors.append(True)
    finally:
        if conn is not None:
            conn.close()
    return files_count, bytes_total


def _scan_people_db(
    db_file: Path,
    max_year: int,
    *,
    errors: list[bool] | None = None,
) -> tuple[dict[str, int], int | None]:
    """Читает обезличенную статистику распознавания лиц (people_sorter.db)."""
    out = {"named": 0, "total_persons": 0, "faces": 0, "scanned_media": 0}
    oldest_year: int | None = None
    if not db_file.exists():
        return out, oldest_year
    conn: sqlite3.Connection | None = None
    try:
        conn = connect_ro(db_file)
        p_row = conn.execute(
            "SELECT COUNT(*) AS total, "
            "COALESCE(SUM(CASE WHEN is_named = 1 THEN 1 ELSE 0 END), 0) AS named "
            "FROM persons WHERE is_ignored = 0"
        ).fetchone()
        if p_row:
            out["total_persons"] = int(p_row["total"] or 0)
            out["named"] = int(p_row["named"] or 0)
        f_row = conn.execute(
            "SELECT COUNT(*) AS n FROM faces WHERE is_rejected = 0"
        ).fetchone()
        if f_row:
            out["faces"] = int(f_row["n"] or 0)
        min_ts_bound = datetime(_MIN_PLAUSIBLE_YEAR, 1, 1, tzinfo=timezone.utc).timestamp()
        max_ts_bound = datetime(max_year, 12, 31, 23, 59, 59, 999999, tzinfo=timezone.utc).timestamp()
        m_row = conn.execute(
            "SELECT COUNT(*) AS n, "
            "MIN(CASE WHEN typeof(shot_ts) IN ('integer', 'real') "
            "AND shot_ts >= ? AND shot_ts <= ? THEN shot_ts END) AS min_ts "
            "FROM media_files WHERE scan_status = 'done'",
            (min_ts_bound, max_ts_bound),
        ).fetchone()
        if m_row:
            out["scanned_media"] = int(m_row["n"] or 0)
            oldest_year = _plausible_year_from_ts(m_row["min_ts"], max_year)
    except (sqlite3.Error, OSError) as exc:
        log.debug("year_summary: не удалось прочитать %s: %s", db_file.name, exc)
        if errors is not None:
            errors.append(True)
    finally:
        if conn is not None:
            conn.close()
    return out, oldest_year


def _demo_year_summary(year: int, next_year: int) -> dict[str, Any]:
    """Праздничный демо-снимок итогов года для ?demo=... под YADISK_DEMO=1."""
    gb = 1024 ** 3
    disk_bytes = int(24.8 * gb)
    unlim_bytes = int(55.7 * gb)
    links_bytes = int(1.2 * gb)
    upload_bytes = int(2.3 * gb)
    total_files = 19_765
    total_bytes = disk_bytes + unlim_bytes + links_bytes
    categories = [
        {"key": "photos", "label": "Фото", "files": 15_200, "bytes": int(36.4 * gb),
         "bytes_text": ru_bytes(int(36.4 * gb)), "pct": 77},
        {"key": "videos", "label": "Видео", "files": 1_480, "bytes": int(35.8 * gb),
         "bytes_text": ru_bytes(int(35.8 * gb)), "pct": 7},
        {"key": "documents", "label": "Документы", "files": 1_940, "bytes": int(4.6 * gb),
         "bytes_text": ru_bytes(int(4.6 * gb)), "pct": 10},
        {"key": "archives", "label": "Архивы", "files": 420, "bytes": int(3.1 * gb),
         "bytes_text": ru_bytes(int(3.1 * gb)), "pct": 2},
        {"key": "audio", "label": "Аудио", "files": 510, "bytes": int(1.3 * gb),
         "bytes_text": ru_bytes(int(1.3 * gb)), "pct": 3},
        {"key": "other", "label": "Прочее", "files": 215, "bytes": int(0.5 * gb),
         "bytes_text": ru_bytes(int(0.5 * gb)), "pct": 1},
    ]
    return {
        "year": year,
        "next_year": next_year,
        "demo": True,
        "has_data": True,
        "total_files": total_files,
        "total_bytes": total_bytes,
        "total_bytes_text": ru_bytes(total_bytes),
        "rank": _rank_for_archive(total_files, total_bytes, 420),
        "sources": {
            "disk": {"files": 6_015, "bytes": disk_bytes, "bytes_text": ru_bytes(disk_bytes)},
            "unlim": {"files": 13_602, "bytes": unlim_bytes, "bytes_text": ru_bytes(unlim_bytes)},
            "links": {"links": 3, "files": 148, "bytes": links_bytes, "bytes_text": ru_bytes(links_bytes)},
            "uploads": {"files": 420, "bytes": upload_bytes, "bytes_text": ru_bytes(upload_bytes)},
        },
        "categories": categories,
        "people": {
            "named": 14,
            "total_persons": 18,
            "faces": 8_420,
            "scanned_media": 12_480,
        },
        "highlights": {
            "top_category_label": "Фото",
            "top_category_pct": 77,
            "largest_file_bytes": 4 * gb,
            "largest_file_text": ru_bytes(4 * gb),
            "busiest_month": f"{year}-11",
            "busiest_month_label": f"Ноябрь {year}",
            "busiest_month_files": 4_812,
            "oldest_photo_year": 2014,
            "first_backup_date": f"{year}-02-14",
            "last_backup_date": f"{year}-12-03",
        },
    }


def build_year_summary(demo: str | None = None, *, now: datetime | None = None) -> dict[str, Any]:
    """Собирает новогоднюю сводку архива из локальных баз (без модификации файлов)."""
    year, next_year = _summary_years(now)
    if demo_on(demo):
        return _demo_year_summary(year, next_year)

    max_year = (now or datetime.now()).year
    db_files = (
        paths.DB_FILE,
        paths.UNLIM_DB_FILE,
        paths.LINKS_DB_FILE,
        paths.UPLOAD_DB_FILE,
        paths.PEOPLE_DB_FILE,
    )
    cache_key = (year, next_year, max_year, tuple((str(p), db_wal_sig(p)) for p in db_files))
    with _SUMMARY_LOCK:
        if _SUMMARY_CACHE["key"] == cache_key and _SUMMARY_CACHE["data"] is not None:
            return copy.deepcopy(_SUMMARY_CACHE["data"])

    cat_files: Counter[str] = Counter()
    cat_bytes: Counter[str] = Counter()
    month_files: Counter[str] = Counter()
    day_bounds: list[str | None] = [None, None]
    scan_errors: list[bool] = []

    disk_files, disk_bytes, disk_max = _scan_disk_db(
        paths.DB_FILE, cat_files, cat_bytes, month_files, day_bounds, errors=scan_errors
    )
    unlim_files, unlim_bytes, unlim_max, unlim_oldest = _scan_unlim_db(
        paths.UNLIM_DB_FILE, cat_files, cat_bytes, month_files, day_bounds, max_year, errors=scan_errors
    )
    links_count, links_files, links_bytes, links_max, links_oldest = _scan_links_db(
        paths.LINKS_DB_FILE, cat_files, cat_bytes, month_files, day_bounds, max_year, errors=scan_errors
    )
    up_files, up_bytes = _scan_upload_db(paths.UPLOAD_DB_FILE, day_bounds, errors=scan_errors)
    people, people_oldest = _scan_people_db(paths.PEOPLE_DB_FILE, max_year, errors=scan_errors)

    total_files = disk_files + unlim_files + links_files
    total_bytes = disk_bytes + unlim_bytes + links_bytes
    largest_file = max(disk_max, unlim_max, links_max)

    oldest_candidates = [y for y in (unlim_oldest, links_oldest, people_oldest) if y is not None]
    oldest_photo_year = min(oldest_candidates) if oldest_candidates else None

    categories: list[dict[str, Any]] = []
    if total_files > 0:
        for key, count in cat_files.most_common():
            if count <= 0:
                continue
            b = int(cat_bytes.get(key, 0))
            pct = max(1, round(count * 100 / total_files)) if count > 0 else 0
            categories.append({
                "key": key,
                "label": CATEGORY_LABELS.get(key, "Прочее"),
                "files": count,
                "bytes": b,
                "bytes_text": ru_bytes(b),
                "pct": pct,
            })
        excess = sum(c["pct"] for c in categories) - 100
        while excess > 0:
            candidates = [c for c in categories if c["pct"] > 1]
            if not candidates:
                break
            victim = max(candidates, key=lambda c: c["pct"])
            victim["pct"] -= 1
            excess -= 1

    busiest_month: str | None = None
    busiest_month_label: str | None = None
    busiest_month_files = 0
    if month_files:
        busiest_month, busiest_month_files = month_files.most_common(1)[0]
        busiest_month_label = _month_label(busiest_month)

    top_cat = categories[0] if categories else None
    has_data = bool(total_files > 0 or up_files > 0 or people["faces"] > 0)

    result = {
        "year": year,
        "next_year": next_year,
        "demo": False,
        "has_data": has_data,
        "total_files": total_files,
        "total_bytes": total_bytes,
        "total_bytes_text": ru_bytes(total_bytes),
        "rank": _rank_for_archive(total_files, total_bytes, up_files),
        "sources": {
            "disk": {"files": disk_files, "bytes": disk_bytes, "bytes_text": ru_bytes(disk_bytes)},
            "unlim": {"files": unlim_files, "bytes": unlim_bytes, "bytes_text": ru_bytes(unlim_bytes)},
            "links": {
                "links": links_count,
                "files": links_files,
                "bytes": links_bytes,
                "bytes_text": ru_bytes(links_bytes),
            },
            "uploads": {"files": up_files, "bytes": up_bytes, "bytes_text": ru_bytes(up_bytes)},
        },
        "categories": categories,
        "people": people,
        "highlights": {
            "top_category_label": top_cat["label"] if top_cat else None,
            "top_category_pct": top_cat["pct"] if top_cat else 0,
            "largest_file_bytes": largest_file,
            "largest_file_text": ru_bytes(largest_file) if largest_file > 0 else None,
            "busiest_month": busiest_month,
            "busiest_month_label": busiest_month_label,
            "busiest_month_files": busiest_month_files,
            "oldest_photo_year": oldest_photo_year,
            "first_backup_date": day_bounds[0],
            "last_backup_date": day_bounds[1],
        },
    }
    if not scan_errors:
        with _SUMMARY_LOCK:
            _SUMMARY_CACHE["key"] = cache_key
            _SUMMARY_CACHE["data"] = copy.deepcopy(result)
    return result


@router.get("/api/year_summary")
def api_year_summary(demo: str | None = None):
    """Возвращает обезличенные новогодние итоги года архива (только чтение)."""
    return build_year_summary(demo)
