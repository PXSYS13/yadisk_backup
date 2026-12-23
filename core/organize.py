"""Сортирует папку с бэкапом по полочкам.

Что делает:
  1. Сканирует папку рекурсивно
  2. Дедуп по (size, md5) — дубликаты → _duplicates/
  3. Раскладывает по типам:
     - Фото:    Фото/YYYY/YYYY-MM/
     - Видео:   Видео/YYYY/YYYY-MM/
     - Док:     Документы/
     - Архивы:  Архивы/
     - Программы: Программы/
     - Аудио:   Аудио/
     - Прочее:  Прочее/

  Дату берёт из имени файла (YYYY-MM-DD), затем из EXIF фото, иначе из mtime.

  Внимание: при перемещении папки, как на Диске, пропадают — каждый файл уезжает в общую
  папку своего типа, опустевшие папки удаляются. Сами файлы не удаляются. Отчёт
  (report-only) заранее показывает, сколько папок исчезнет, и примеры переносов.

Запуск:
  uv run core/organize.py --input "E:/папка" --action report-only
  uv run core/organize.py --input "E:/папка" --action move
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sqlite3
import stat
import struct
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path

_PROJECT_ROOT = str(Path(__file__).resolve().parent.parent)
if _PROJECT_ROOT not in sys.path:
    sys.path.append(_PROJECT_ROOT)

from utils import (  # noqa: E402
    CASE_INSENSITIVE_PATHS,
    DIR_ARCHIVE,
    DIR_AUDIO,
    DIR_DOC,
    DIR_DUP,
    DIR_OTHER,
    DIR_PHOTO,
    DIR_PROGRAM,
    DIR_VIDEO,
    EXIT_DISK_FULL,
    EXIT_OK,
    EXIT_PARTIAL,
    IS_WINDOWS,
    LINKS_DIRNAME,
    MAX_NAME_LEN,
    PREVIEW_DIRNAME,
    SET_ASIDE_DIRNAME,
    VIDEO_EXTS,
    _strip_long_prefix,
    classify_dir,
    compute_md5,
    ensure_utf8_stdio,
    files_text,
    human_bytes,
    is_local_disk_error,
    is_local_file_error,
    is_safe_dir,
    is_stale_part,
    is_symlink_or_junction,
    keep_awake,
    move_file,
    name_with_tag,
    path_key,
    remove_quiet,
    sqlite_tx,
    to_long_path,
)

log = logging.getLogger("organize")

# Папки, скачанные по ссылкам, — чужие подборки: их структуру не трогаем. Старые копии,
# отложенные проверкой скачанного, человек разбирает сам
SKIP_DIRS = {DIR_PHOTO, DIR_VIDEO, DIR_DOC, DIR_ARCHIVE, DIR_PROGRAM,
             DIR_AUDIO, DIR_OTHER, DIR_DUP, ".sync", "_unlim_tmp_zips", PREVIEW_DIRNAME, LINKS_DIRNAME,
             SET_ASIDE_DIRNAME}
_SKIP_DIRS_KEYS = {d.casefold() for d in SKIP_DIRS} if CASE_INSENSITIVE_PATHS else set(SKIP_DIRS)
# Эти не трогаем и глубже корня: человек мог выбрать папку уровнем выше папки скачивания
SERVICE_DIRS = {d.casefold() for d in (DIR_DUP, "_unlim_tmp_zips", PREVIEW_DIRNAME, LINKS_DIRNAME, SET_ASIDE_DIRNAME)}
# Недокачанные файлы и БД состояния — не трогаем
SKIP_SUFFIXES = (".part", ".db", ".db-wal", ".db-shm")

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# Где лежат state.db и unlim_state.db (тесты подменяют)
DB_DIR = Path(PROJECT_DIR)

# Столько файлов переносится между записями новых путей в базу
MOVE_BATCH = 500
# Журнал переносов рядом с базами: по строке JSON [откуда, куда, сортируемая папка] на файл пачки.
# Пишется до переноса пачки и стирается, когда новые пути уже в базе. «Остановить» обрывает
# процесс, а свет гаснет без спроса — по журналу база всё равно узнаёт, куда уехали файлы
MOVES_FILE = "organize_moves.jsonl"


def _is_skip_dir_name(name: str) -> bool:
    return (name.casefold() if CASE_INSENSITIVE_PATHS else name) in _SKIP_DIRS_KEYS


def is_project_dir(root: str) -> bool:
    """Папка проекта или её родитель: move-режим утащил бы state.db, .env и сами скрипты."""
    try:
        r = path_key(os.path.realpath(to_long_path(root)))
        p = path_key(os.path.realpath(to_long_path(PROJECT_DIR)))
        return os.path.commonpath([r, p]) == r
    except (OSError, ValueError):  # разные диски на Windows
        return False

DATE_REGEXES = [
    re.compile(r"(?<!\d)(19\d{2}|20\d{2})[-_.](\d{2})[-_.](\d{2})(?!\d)"),
    re.compile(r"(?<!\d)(19\d{2}|20\d{2})(\d{2})(\d{2})(?!\d)"),
]


def _parse_exif_date_str(val: str | bytes) -> tuple[int, int] | None:
    if isinstance(val, bytes):
        try:
            val = val.decode("utf-8", "ignore")
        except Exception:
            return None
    s = str(val).strip()
    m = re.match(r"^(19\d{2}|20\d{2})[:\-\.](\d{2})", s)
    if m:
        try:
            y, mo = int(m.group(1)), int(m.group(2))
            if 1970 <= y <= 2035 and 1 <= mo <= 12:
                return y, mo
        except (ValueError, IndexError):
            pass
    return None


# Даты EXIF по старшинству: съёмка (DateTimeOriginal), оцифровка (DateTimeDigitized), последняя
# правка файла (DateTime). Дату из GPS не берём никогда: она в UTC, и снимок сразу после полуночи
# 1-го числа уехал бы в прошлый месяц
EXIF_DATE_TAGS = (0x9003, 0x9004, 0x0132)
_EXIF_IFD_POINTER = 0x8769
_EXIF_ASCII = 2


def _exif_tiff_dates(tiff: bytes) -> dict[int, bytes]:
    """Даты EXIF_DATE_TAGS из TIFF-структуры EXIF: тег → сырое значение.

    Читает только IFD0 и Exif IFD — туда, где их пишут камеры. GPS IFD, миниатюру (IFD1) и
    MakerNote не трогает: даты там другие (UTC, правка миниатюры, внутренние счётчики камеры).
    """
    order = {b"II": "<", b"MM": ">"}.get(tiff[:2])
    if order is None or len(tiff) < 8:
        return {}
    dates: dict[int, bytes] = {}

    def walk(offset: int, inside_exif: bool) -> None:
        if offset < 8 or offset + 2 > len(tiff):
            return
        (count,) = struct.unpack_from(order + "H", tiff, offset)
        for i in range(count):
            entry = offset + 2 + 12 * i
            if entry + 12 > len(tiff):
                return
            tag, typ, n, value = struct.unpack_from(order + "HHII", tiff, entry)
            if tag == _EXIF_IFD_POINTER and not inside_exif:
                walk(value, True)
            elif tag in EXIF_DATE_TAGS and typ == _EXIF_ASCII and n > 4:
                dates.setdefault(tag, tiff[value:value + n])

    walk(struct.unpack_from(order + "I", tiff, 4)[0], False)
    return dates


def _first_exif_date(values: dict) -> tuple[int, int] | None:
    """Первая разборчивая дата по старшинству EXIF_DATE_TAGS (пустую «    :  :  » пропускает)."""
    for tag in EXIF_DATE_TAGS:
        if values.get(tag):
            d = _parse_exif_date_str(values[tag])
            if d:
                return d
    return None


def _get_exif_date_jpeg_ex(path: str) -> tuple[bool, tuple[int, int] | None]:
    """Извлекает дату съёмки из APP1 сегмента JPEG без внешних зависимостей.

    Возвращает (разобран_как_JPEG, дата). Если файл валидный JPEG, но EXIF-даты
    в нём нет — возвращает (True, None), чтобы не открывать файл второй раз через PIL.
    """
    try:
        with open(to_long_path(path), "rb") as f:
            if f.read(2) != b"\xff\xd8":
                return False, None
            while True:
                b = f.read(1)
                if not b:
                    return True, None
                if b[0] != 0xFF:
                    return False, None
                while b[0] == 0xFF:
                    b = f.read(1)
                    if not b:
                        return True, None
                code = b[0]
                if code in (0xD9, 0xDA):  # EOI или SOS (дальше сжатые данные без APP1)
                    return True, None
                if code == 0x00 or code == 0x01 or (0xD0 <= code <= 0xD8):
                    continue
                length_bytes = f.read(2)
                if len(length_bytes) < 2:
                    return False, None
                length = int.from_bytes(length_bytes, "big") - 2
                if length < 0:
                    return False, None
                if code == 0xE1:  # APP1 (Exif или XMP — ищем именно Exif)
                    data = f.read(length)
                    if len(data) < length:
                        log.debug("EXIF JPEG %s: усечённый сегмент APP1", path)
                        return False, None
                    if data.startswith(b"Exif\x00\x00"):
                        tiff = data[6:]
                        if len(tiff) < 8 or tiff[:2] not in (b"II", b"MM"):
                            log.debug("EXIF JPEG %s: повреждённый заголовок TIFF", path)
                            return False, None
                        return True, _first_exif_date(_exif_tiff_dates(tiff))
                    continue
                f.seek(length, os.SEEK_CUR)
    except Exception as e:
        log.debug("EXIF JPEG %s: %s", path, e)
        return False, None


def _get_exif_date_jpeg(path: str) -> tuple[int, int] | None:
    """Извлекает дату съёмки из APP1 сегмента JPEG без внешних зависимостей."""
    return _get_exif_date_jpeg_ex(path)[1]


def _get_exif_date_pil(path: str) -> tuple[int, int] | None:
    """Извлекает дату съёмки через Pillow для форматов HEIC, TIFF, PNG, WebP и т.д."""
    try:
        from PIL import Image
        with Image.open(to_long_path(path)) as img:
            exif = img.getexif()
            if not exif:
                return None
            values = {0x0132: exif.get(0x0132)}
            try:
                exif_ifd = exif.get_ifd(_EXIF_IFD_POINTER)
                if exif_ifd:
                    values.update({tag: exif_ifd.get(tag) for tag in (0x9003, 0x9004)})
            except Exception as e:
                log.debug("EXIF IFD %s: %s", path, e)
            return _first_exif_date(values)
    except Exception as e:
        log.debug("EXIF PIL %s: %s", path, e)
    return None


def get_exif_date(path: str) -> tuple[int, int] | None:
    """Извлекает дату съёмки из метаданных изображения (EXIF)."""
    ext = os.path.splitext(path)[1].lower()
    if ext in VIDEO_EXTS:
        return None
    if ext in (".jpg", ".jpeg"):
        is_jpeg, d = _get_exif_date_jpeg_ex(path)
        if is_jpeg:
            return d
    return _get_exif_date_pil(path)


def get_date(path: str) -> tuple[int, int]:
    name = os.path.basename(path)
    # 1. Поиск даты в имени файла
    for rx in DATE_REGEXES:
        m = rx.search(name)
        if m:
            try:
                y = int(m.group(1))
                mo = int(m.group(2))
                day = int(m.group(3))
                if 1970 <= y <= 2035 and 1 <= mo <= 12 and 1 <= day <= 31:
                    return y, mo
            except (ValueError, IndexError):
                pass
    # 2. Поиск даты съёмки в EXIF метаданных для изображений
    exif_date = get_exif_date(path)
    if exif_date:
        return exif_date
    # 3. Fallback на mtime файла
    try:
        t = time.localtime(os.path.getmtime(to_long_path(path)))
        return t.tm_year, t.tm_mon
    except OSError as e:
        log.debug("mtime %s: %s", path, e)
        return 1970, 1


def target_path(root: str, src: str, category: str) -> str:
    name = os.path.basename(src)
    if category in (DIR_PHOTO, DIR_VIDEO):
        y, mo = get_date(src)
        sub = os.path.join(root, category, str(y), f"{y}-{mo:02d}")
    else:
        sub = os.path.join(root, category)
    return os.path.join(sub, name)


def unique_path(dst: str, counters: dict[str, int] | None = None, taken: set[str] | None = None) -> str:
    """Свободное имя для dst. taken — имена (path_key), обещанные другим файлам той же пачки."""
    def free(path: str) -> bool:
        return not (taken and path_key(path) in taken) and not os.path.lexists(to_long_path(path))

    if free(dst):
        return dst
    folder, fname = os.path.split(dst)
    key = path_key(dst)
    i = counters.get(key, 1) if counters is not None else 1
    while True:
        cand = os.path.join(folder, name_with_tag(fname, f"_{i}", MAX_NAME_LEN))
        if free(cand):
            if counters is not None:
                counters[key] = i + 1
            return cand
        i += 1


def _long_root(root: str) -> str:
    r"""Корень обхода с префиксом \\?\ (Windows), даже если сам он короткий: os.walk собирает из него
    пути подпапок и папки длиннее 260 знаков без префикса молча пропускает."""
    if os.name != "nt" or root.startswith("\\\\"):
        return to_long_path(root)
    return "\\\\?\\" + os.path.abspath(root)


def _is_link_or_mount(path: str) -> bool:
    """Ссылка, junction Windows или другой диск, подключённый папкой: внутрь не ходим.

    os.walk не считает junction ссылкой: сортировка уносила бы файлы с другого диска
    (копированием, которое при нехватке места оставляет обрезанный файл) и удаляла бы там папки.
    Прочие точки повторной обработки — не ссылки: ими помечены, например, папки OneDrive
    («Рабочий стол» и «Документы» с резервным копированием), и в них сортировка ходит.
    """
    lp = to_long_path(path)
    try:
        if os.path.ismount(lp):
            return True
        st = os.lstat(lp)
    except OSError as e:
        log.debug("lstat %s: %s", path, e)
        return True
    return is_symlink_or_junction(lp, st=st)


def _is_link_or_mount_entry(entry: os.DirEntry[str], full_path: str) -> bool:
    """Проверка ссылки, junction или точки монтирования для DirEntry без лишних lstat."""
    lp = to_long_path(full_path)
    try:
        if entry.is_symlink() or os.path.ismount(lp):
            return True
        st = entry.stat(follow_symlinks=False)
    except OSError as e:
        log.debug("stat %s: %s", full_path, e)
        return True
    return is_symlink_or_junction(lp, st=st)


def scan(root: str, tree: list | None = None, *, drop_parts: bool = False) -> list[dict]:
    """Файлы для сортировки. В tree (если передан) ложится сам обход: (папка, подпапки, файлы).

    В подпапках tree — и те, куда обход не пошёл (ссылки, служебные папки): папка со ссылкой
    внутри не опустеет, и уборка её не удалит — отчёт не должен обещать обратное.
    Наши временные файлы, брошенные больше суток назад, в tree не попадают: перенос
    (drop_parts) их убирает, и папку они не держат.
    """
    files: list[dict] = []
    dropped = 0
    skip = {path_key(os.path.join(root, d)) for d in SKIP_DIRS}
    print(f"\n[1/4] Сканирую {root}...")
    stack = [_strip_long_prefix(root)]
    while stack:
        dp = stack.pop()
        dirs: list[str] = []
        fns: list[str] = []
        sub_dirs: list[str] = []
        try:
            with os.scandir(to_long_path(dp)) as it:
                entries = list(it)
        except OSError as e:
            log.debug("scandir %s: %s", dp, e)
            continue
        for entry in entries:
            name = entry.name
            full = os.path.join(dp, name)
            try:
                is_dir = entry.is_dir()
            except OSError as e:
                log.debug("is_dir %s: %s", full, e)
                continue
            if is_dir:
                dirs.append(name)
                if (path_key(full) not in skip and name.casefold() not in SERVICE_DIRS
                        and not _is_link_or_mount_entry(entry, full)):
                    sub_dirs.append(full)
                continue
            if is_stale_part(entry):
                if drop_parts:
                    remove_quiet(full)
                    dropped += not os.path.lexists(to_long_path(full))
                continue
            fns.append(name)
            if name.lower().endswith(SKIP_SUFFIXES):
                continue
            try:
                st = entry.stat(follow_symlinks=False)
                if not stat.S_ISREG(st.st_mode):
                    continue
                files.append({"path": full, "size": st.st_size})
            except OSError as e:
                log.debug("stat %s: %s", full, e)
        if tree is not None:
            tree.append((dp, dirs, fns))
        if sub_dirs:
            stack.extend(reversed(sub_dirs))
    print(f"  Найдено: {len(files)}")
    if dropped:
        print(f"  Убрано временных файлов от прерванных скачиваний: {dropped}")
    return files


def compute_md5_batch(files: list[dict]):
    print("\n[2/4] MD5 для подозреваемых...")
    by_size = defaultdict(list)
    for f in files:
        if (f.get("size") or 0) > 0:
            by_size[f["size"]].append(f)
    suspect = [f for v in by_size.values() if len(v) > 1 for f in v]
    print(f"  Подозреваемых: {len(suspect)}")
    for i, f in enumerate(suspect):
        try:
            f["md5"] = compute_md5(f["path"])
        except OSError as e:
            log.debug("md5 %s: %s", f["path"], e)
            f["md5"] = None
        if (i + 1) % 500 == 0:
            print(f"    progress: {i+1}/{len(suspect)}")


def find_dup_paths(files: list[dict]) -> set[str]:
    g = defaultdict(list)
    for f in files:
        if f.get("md5") and (f.get("size") or 0) > 0:
            g[(f["size"], f["md5"])].append(f)
    out = set()
    for grp in g.values():
        if len(grp) > 1:
            grp.sort(key=lambda x: (len(x["path"]), x["path"]))
            for d in grp[1:]:
                out.add(d["path"])
    return out


def doomed_dirs(root: str, tree: list, moving: set[str], targets) -> list[str]:
    """Папки, которые после перемещения опустеют и будут удалены уборкой в конце main().

    Повторяет уборку: корень и отсечённые служебные папки не трогаются; папка уходит, если в ней
    не осталось ни файла, ни уцелевшей подпапки. Файлы, которые сортировка не берёт (.part, .db),
    и ссылки на папки (обход в них не заходит, уборка их не удаляет) держат папку; папка, куда
    что-то переедет (на Windows «фото» и «Фото» — одна папка), остаётся. Не угадывает только
    сбои перемещения и удаления (файл занят, нет прав).
    """
    root_key = path_key(root)
    alive: set[str] = set()
    for t in targets:
        d = path_key(os.path.dirname(t))
        while len(d) > len(root_key) and d not in alive:
            alive.add(d)
            parent = os.path.dirname(d)
            if parent == d:
                break
            d = parent
    gone: set[str] = set()
    # os.walk идёт сверху вниз — задом наперёд подпапки проверяются раньше родителей
    for dp, dirs, fns in reversed(tree):
        if path_key(dp) == root_key or path_key(dp) in alive:
            continue
        if (all(os.path.join(dp, f) in moving for f in fns)
                and all(os.path.join(dp, d) in gone for d in dirs)):
            gone.add(dp)
    return sorted(gone)


# Порядок примеров в отчёте: документы первыми — их раскладка по типам удивляет сильнее всего
EXAMPLE_ORDER = [DIR_DOC, DIR_PHOTO, DIR_VIDEO, DIR_AUDIO, DIR_ARCHIVE, DIR_PROGRAM, DIR_OTHER]


def _printable(text: str) -> str:
    """Имя с непарным суррогатом уронило бы print: stdout строгий после ensure_utf8_stdio."""
    return text.encode("utf-8", "replace").decode("utf-8")


def pick_examples(root: str, plan: list, moving: set[str], limit: int = 3) -> list[dict]:
    """Примеры переносов для отчёта: по одному на полку, пути относительно root.

    Берёт самый глубоко вложенный файл — он теряет больше всего папок, при равенстве — первый
    по алфавиту. Если подпапок нет, примеры — из файлов в самой папке. Пути режутся срезом
    строки, а не relpath: на сотнях тысяч файлов relpath заметно медленнее.
    """
    deep: dict[str, tuple] = {}
    flat: dict[str, tuple] = {}
    for src, dst, is_dup in plan:
        if is_dup or src not in moving:
            continue
        rel_src = src[len(root):].lstrip("\\/")
        rel_dst = dst[len(root):].lstrip("\\/")
        depth = rel_src.count(os.sep)
        pool = deep if depth else flat
        shelf = rel_dst.split(os.sep, 1)[0]
        key = (-depth, rel_src.casefold(), rel_src)
        if shelf not in pool or key < pool[shelf][0]:
            pool[shelf] = (key, rel_src, rel_dst)
    chosen = deep or flat
    return [{"from": _printable(chosen[s][1]), "to": _printable(chosen[s][2])}
            for s in EXAMPLE_ORDER if s in chosen][:limit]


def main():
    ensure_utf8_stdio()

    ap = argparse.ArgumentParser()
    ap.add_argument("--input", required=True)
    ap.add_argument("--action", default="report-only",
                    choices=["report-only", "move"])
    args = ap.parse_args()

    root = os.path.abspath(args.input)
    if not os.path.isdir(to_long_path(root)):
        sys.exit(f"Нет папки: {root}")

    # Та же проверка, что и в Web UI: корень диска, домашняя и системные папки — нельзя
    ok, why = is_safe_dir(root, must_exist=True)
    if not ok:
        sys.exit(f"Опасный путь для сортировки: {why}")
    if is_project_dir(root):
        sys.exit("Опасный путь для сортировки: это папка самого инструмента (state.db, .env, скрипты)")

    print("=" * 60)
    print(f"  СОРТИРОВКА: {root}")
    print(f"  Действие: {args.action}")
    print("=" * 60)

    with keep_awake():
        try:
            return _run_organize(root, args.action)
        except BaseException:
            replay_moves()  # Ctrl+C посреди пачки: куда уехали её файлы, в базу ещё не записано
            raise


_SYNC_DB_SPECS = (
    ("state.db", "files", "remote_path"),
    ("unlim_state.db", "unlim_files", "file_id"),
)


def _preload_db_path_index(db_dir: Path | None = None) -> dict[str, dict[str, list[tuple[str, str]]] | None | bool]:
    """Предзагружает path_key(local_path) -> [(key_val, local_path)] из state.db и unlim_state.db."""
    base = DB_DIR if db_dir is None else Path(db_dir)
    index: dict[str, dict[str, list[tuple[str, str]]] | None | bool] = {}
    for db_name, table, key_col in _SYNC_DB_SPECS:
        db_path = base / db_name
        if not db_path.is_file():
            index[db_name] = None
            continue
        c = None
        try:
            c = sqlite3.connect(str(db_path), timeout=30, isolation_level=None)
            if not c.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone():
                index[db_name] = None
                continue
            by_pk: dict[str, list[tuple[str, str]]] = {}
            for key_val, lp in c.execute(
                f"SELECT {key_col}, local_path FROM {table} "
                f"WHERE local_path IS NOT NULL AND local_path <> ''"
            ):
                by_pk.setdefault(path_key(lp), []).append((key_val, lp))
            index[db_name] = by_pk
        except sqlite3.Error as e:
            print(_printable(f"  [warn] не удалось прочитать пути в {db_name}: {e}"))
            index[db_name] = False
        finally:
            if c is not None:
                c.close()
    return index


def sync_moved_paths_in_dbs(
    moved_pairs: list[tuple[str, str]],
    db_dir: Path | None = None,
    *,
    return_status: bool = False,
    db_index: dict[str, dict[str, list[tuple[str, str]]] | None | bool] | None = None,
) -> int | tuple[int, bool]:
    """Обновляет local_path перенесённых файлов в state.db и unlim_state.db.

    Без этого после сортировки проверка скачанного (verify) считала бы перенесённые файлы
    недостающими. Ошибки БД не прерывают сортировку. При return_status=True возвращает
    (updated_count, ok): ok=False, если хотя бы одна БД не обновилась.
    """
    if not moved_pairs:
        return (0, True) if return_status else 0
    base = DB_DIR if db_dir is None else Path(db_dir)
    moved_map: dict[str, str] | None = None
    total_updated = 0
    ok = True
    for db_name, table, key_col in _SYNC_DB_SPECS:
        db_path = base / db_name
        pre = db_index.get(db_name) if db_index is not None else False
        if pre is None:
            continue
        if isinstance(pre, dict):
            updates: list[tuple[str, str]] = []
            rekey: list[tuple[str, str, str, str]] = []
            for src, dst in moved_pairs:
                old_pk = path_key(src)
                entries = pre.get(old_pk)
                if not entries:
                    continue
                new_pk = path_key(dst)
                for key_val, lp in entries:
                    if dst != lp:
                        updates.append((dst, key_val))
                        rekey.append((old_pk, new_pk, key_val, dst))
            if not updates:
                continue
            if not db_path.is_file():
                continue
            c = None
            try:
                c = sqlite3.connect(str(db_path), timeout=30, isolation_level=None)
                for start in range(0, len(updates), 5000):
                    with sqlite_tx(c):
                        c.executemany(
                            f"UPDATE {table} SET local_path = ? WHERE {key_col} = ?",
                            updates[start:start + 5000],
                        )
                total_updated += len(updates)
                for old_pk, new_pk, key_val, dst in rekey:
                    old_list = pre.get(old_pk)
                    if old_list:
                        rem = [it for it in old_list if it[0] != key_val]
                        if rem:
                            pre[old_pk] = rem
                        else:
                            del pre[old_pk]
                    pre.setdefault(new_pk, []).append((key_val, dst))
            except sqlite3.Error as e:
                ok = False
                print(_printable(f"  [warn] не удалось обновить пути в {db_name}: {e}"))
            finally:
                if c is not None:
                    c.close()
            continue

        if not db_path.is_file():
            continue
        if moved_map is None:
            moved_map = {path_key(src): dst for src, dst in moved_pairs}
        c = None
        try:
            c = sqlite3.connect(str(db_path), timeout=30, isolation_level=None)
            if not c.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone():
                continue
            updates = []
            for key_val, lp in c.execute(
                f"SELECT {key_col}, local_path FROM {table} "
                f"WHERE local_path IS NOT NULL AND local_path <> ''"
            ):
                new_path = moved_map.get(path_key(lp))
                if new_path and new_path != lp:
                    updates.append((new_path, key_val))
            if updates:
                for start in range(0, len(updates), 5000):
                    with sqlite_tx(c):
                        c.executemany(
                            f"UPDATE {table} SET local_path = ? WHERE {key_col} = ?",
                            updates[start:start + 5000],
                        )
                total_updated += len(updates)
        except sqlite3.Error as e:
            ok = False
            print(_printable(f"  [warn] не удалось обновить пути в {db_name}: {e}"))
        finally:
            if c is not None:
                c.close()
    return (total_updated, ok) if return_status else total_updated


_REAL_SYNC_MOVED_PATHS = sync_moved_paths_in_dbs


def _flush_moved_pairs(
    moved_pairs: list[tuple[str, str]],
    db_index: dict[str, dict[str, list[tuple[str, str]]] | None | bool] | None = None,
) -> int:
    """Записывает накопленные переносы в БД и очищает список только при успешной записи."""
    if not moved_pairs:
        return 0
    if db_index is not None and sync_moved_paths_in_dbs is _REAL_SYNC_MOVED_PATHS:
        res = sync_moved_paths_in_dbs(moved_pairs, return_status=True, db_index=db_index)
    else:
        try:
            res = sync_moved_paths_in_dbs(moved_pairs, return_status=True)
        except TypeError:
            # Совместимость с подменой sync_moved_paths_in_dbs(pairs, db_dir=None) -> int в тестах
            res = sync_moved_paths_in_dbs(moved_pairs)
    if isinstance(res, tuple):
        updated, ok = res
    else:
        updated, ok = int(res), True
    if ok:
        moved_pairs.clear()
    return updated


def _write_moves(moves: list[tuple[str, str, str]], *, append: bool = False, db_dir: Path | None = None) -> None:
    """Записывает журнал переносов и дожидается, пока он ляжет на диск. Пустой список стирает его.

    Файл переписывается на месте: прежние строки к этому времени уже в базе, а оборванная запись
    значит, что перенос этой пачки не начинался. Не записался — сортируем без журнала.
    """
    path = (DB_DIR if db_dir is None else Path(db_dir)) / MOVES_FILE
    try:
        if not moves and not append:
            path.unlink(missing_ok=True)
        elif moves:
            lines = "".join(json.dumps(m, ensure_ascii=False) + "\n" for m in moves)
            with open(path, "ab" if append else "wb") as f:
                f.write(lines.encode("utf-8", "surrogatepass"))  # на Linux бывают имена не в UTF-8
                f.flush()
                os.fsync(f.fileno())
    except OSError as e:
        log.warning("журнал переносов %s: %s", path, e)


def _read_moves(db_dir: Path | None = None) -> list[tuple[str, str, str]]:
    path = (DB_DIR if db_dir is None else Path(db_dir)) / MOVES_FILE
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return []
    except OSError as e:
        log.warning("журнал переносов %s: %s", path, e)
        return []
    moves: list[tuple[str, str, str]] = []
    for line in raw.splitlines():
        try:
            src, dst, root = json.loads(line.decode("utf-8", "surrogatepass"))
        except (ValueError, TypeError):
            break  # запись оборвалась — эти файлы ещё не переносили
        moves.append((str(src), str(dst), str(root)))
    return moves


def replay_moves(db_dir: Path | None = None) -> list[tuple[str, str, str]]:
    """Дописывает в базы переносы сортировки, которую оборвали на середине пачки.

    Файла на старом месте нет, а на новом есть — записывает новое место. Иначе запись в базе верна:
    файл остался, где был, или его убрал человек. Возвращает переносы, о которых пока не узнать:
    папка недоступна (диск отключён), они остаются в журнале. Никогда не бросает.
    """
    moves = _read_moves(db_dir)
    if not moves:
        return []
    done: list[tuple[str, str]] = []
    unknown: list[tuple[str, str, str]] = []
    for src, dst, root in moves:
        if os.path.lexists(to_long_path(src)):
            continue
        if os.path.lexists(to_long_path(dst)):
            done.append((src, dst))
        elif not os.path.isdir(to_long_path(root)):
            unknown.append((src, dst, root))
    # Сразу после обрыва сортировки база может не открыться долю секунды — пробуем ещё
    deadline = time.monotonic() + 1.0
    while True:
        _n, ok = sync_moved_paths_in_dbs(done, db_dir, return_status=True)
        if ok:
            _write_moves(unknown, db_dir=db_dir)
            return unknown
        if time.monotonic() > deadline:
            return moves
        time.sleep(0.1)


def _settle(path: str) -> None:
    """Сбрасывает на диск перенесённый файл, а с ним и переименования до него: файловая система
    ведёт их общим журналом. Иначе после отключения света база знала бы новое место, а файл
    вернулся бы на старое."""
    try:
        # Windows сбрасывает только файл, открытый на запись; содержимое не меняется
        with open(to_long_path(path), "r+b" if IS_WINDOWS else "rb") as f:
            os.fsync(f.fileno())
    except OSError as e:
        log.debug("fsync %s: %s", path, e)


def _in_some_db(path: str, db_index: dict | None) -> bool:
    """Помнит ли файл хоть одна база. Базу, которую не удалось прочитать (False), считаем помнящей."""
    if db_index is None:
        return False
    key = path_key(path)
    return any(known is False or (known and key in known) for known in db_index.values())


def _run_organize(root: str, action: str) -> int:
    t0 = time.time()
    # Прошлую сортировку могли оборвать на середине пачки — сначала доделываем её записи в базе
    unknown = replay_moves() if action == "move" else []
    tree: list = []
    files = scan(root, tree, drop_parts=action == "move")
    compute_md5_batch(files)
    dups = find_dup_paths(files)

    print("\n[3/4] Раскладываю...")
    plan = []
    cat_n = Counter()
    cat_b = Counter()
    dup_b = 0
    for f in files:
        src = f["path"]
        if src in dups:
            rel = os.path.relpath(src, root)
            plan.append((src, os.path.join(root, DIR_DUP, rel), True))
            dup_b += f["size"]
        else:
            cat = classify_dir(src)
            plan.append((src, target_path(root, src, cat), False))
            cat_n[cat] += 1
            cat_b[cat] += f["size"]

    total_b = sum(f["size"] for f in files)
    # Прогноз для отчёта: какие папки опустеют и будут удалены, и пара примеров переносов
    moving = {src for src, dst, _ in plan if path_key(src) != path_key(dst)}
    gone = doomed_dirs(root, tree, moving, [dst for _, dst, _ in plan])
    examples = pick_examples(root, plan, moving)
    print("\n[4/4] СТАТИСТИКА:")
    print(f"  Всего:           {len(files)} ({human_bytes(total_b)})")
    print(f"  Дубликатов:      {len(dups)} ({human_bytes(dup_b)})")
    print(f"  Уникальных:      {len(files) - len(dups)}")
    print(f"  Папок исчезнет:  {len(gone)} (опустеют и будут удалены)")
    print("\n  По полкам:")
    for cat in [DIR_PHOTO, DIR_VIDEO, DIR_AUDIO, DIR_DOC, DIR_ARCHIVE,
                DIR_PROGRAM, DIR_OTHER]:
        if cat_n[cat]:
            print(f"    {cat:<12} {files_text(cat_n[cat]):>13} ({human_bytes(cat_b[cat])})")
    if examples:
        print("\n  Например:")
        for ex in examples:
            print(f"    {ex['from']}  →  {ex['to']}")
    print(f"\n  Скан: {time.time() - t0:.0f} сек")
    # Итог одной строкой для Web UI («Посмотреть, что получится»)
    shelves = {cat: {"count": cat_n[cat], "bytes": cat_b[cat]}
               for cat in [DIR_PHOTO, DIR_VIDEO, DIR_AUDIO, DIR_DOC, DIR_ARCHIVE, DIR_PROGRAM, DIR_OTHER]
               if cat_n[cat]}
    print("organize_summary | " + json.dumps({
        "action": action, "root": root, "total": len(files), "total_bytes": total_b,
        "duplicates": len(dups), "duplicates_bytes": dup_b, "shelves": shelves,
        "folders": len(gone), "examples": examples,
    }, ensure_ascii=False), flush=True)

    if action == "report-only":
        print("\n[INFO] Это только отчёт: файлы не перемещались. При перемещении папки, как на "
              "Диске, исчезнут: файлы разъедутся по папкам по типам, опустевшие папки удалятся.")
        return 0

    print(f"\nПеремещаю {len(plan)}...")
    db_index = _preload_db_path_index() if moving and sync_moved_paths_in_dbs is _REAL_SYNC_MOVED_PATHS else None
    moved = 0
    err = 0
    last = last_flush = time.time()
    uniq_counters: dict[str, int] = {}
    moved_pairs: list[tuple[str, str]] = []  # перенесённое, чьи новые пути ещё не в базе
    db_updated = 0
    aborted_disk = False

    def save_paths() -> int:
        if not moved_pairs:
            return 0
        if any(known is not None for known in (db_index or {}).values()):
            _settle(moved_pairs[-1][1])
        return _flush_moved_pairs(moved_pairs, db_index)

    todo = [(src, dst) for src, dst, _is_dup in plan if src in moving]
    for start in range(0, len(todo), MOVE_BATCH):
        # Имена пачки выбираем заранее: журнал с ними ложится на диск раньше, чем сдвинется первый файл
        names: set[str] = set()
        batch: list[tuple[str, str, str]] = []
        for src, dst in todo[start:start + MOVE_BATCH]:
            target = unique_path(dst, uniq_counters, names)
            names.add(path_key(target))
            batch.append((src, dst, target))
        known = [(src, target, root) for src, _dst, target in batch if _in_some_db(src, db_index)]
        # Пути прошлой пачки ещё не в базе (она была занята) — дописываем журнал, а не начинаем заново
        _write_moves(known if moved_pairs else unknown + known, append=bool(moved_pairs))
        for src, dst, target in batch:
            try:
                if os.path.lexists(to_long_path(target)):  # имя занял кто-то другой, пока дошла очередь
                    target = unique_path(dst, uniq_counters, names)
                    names.add(path_key(target))
                    if _in_some_db(src, db_index):
                        _write_moves([(src, target, root)], append=True)
                os.makedirs(to_long_path(os.path.dirname(target)), exist_ok=True)
                move_file(to_long_path(src), to_long_path(target))
                moved_pairs.append((src, target))
                moved += 1
            except Exception as e:
                err += 1
                if err <= 5:
                    print(_printable(f"  err: {src}: {e}"))
                # Файл открыт в другой программе (ERROR_SHARING_VIOLATION, ERROR_LOCK_VIOLATION) —
                # остальные переносятся
                if (is_local_disk_error(e) and not is_local_file_error(e)
                        and getattr(e, "winerror", None) not in (32, 33)):
                    print(_printable(f"local_disk | Остановлено: ошибка локального диска ({e})."), flush=True)
                    aborted_disk = True
                    break
            now = time.time()
            if moved_pairs and now - last_flush > 5.0:
                db_updated += save_paths()
                last_flush = now
            if now - last > 5:
                print(f"  progress: {moved}/{len(plan)} (err={err})")
                last = now
        db_updated += save_paths()
        if aborted_disk:
            break

    db_updated += save_paths()  # база была занята, когда пачка закончилась, — ещё одна попытка
    if not moved_pairs:
        _write_moves(unknown)
    if db_updated:
        print(f"  Обновлено путей в базе: {db_updated}")

    cleaned = 0
    root_k = path_key(root)
    walked = []  # сверху вниз, без ссылок и junction; убираем снизу вверх
    for raw_dp, dirs, _fns in os.walk(_long_root(root)):
        dp = _strip_long_prefix(raw_dp)
        is_root = path_key(dp) == root_k
        dirs[:] = [
            d for d in dirs
            if not (is_root and _is_skip_dir_name(d)) and d.casefold() not in SERVICE_DIRS
            and not _is_link_or_mount(os.path.join(dp, d))
        ]
        walked.append(dp)
    for dp in reversed(walked):
        if path_key(dp) == root_k:
            continue
        try:
            lp = to_long_path(dp)
            with os.scandir(lp) as it:
                empty = next(it, None) is None
            if empty:
                os.rmdir(lp)
                cleaned += 1
        except OSError as e:
            log.debug("rmdir %s: %s", dp, e)

    print("\n✅ ГОТОВО:")
    print(f"  Перемещено: {moved}")
    print(f"  Ошибок:     {err}")
    print(f"  Удалено пустых папок: {cleaned}")
    print("organize_result | " + json.dumps({"moved": moved, "errors": err, "cleaned": cleaned}), flush=True)
    if aborted_disk:
        return EXIT_DISK_FULL
    return EXIT_PARTIAL if err > 0 else EXIT_OK


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
