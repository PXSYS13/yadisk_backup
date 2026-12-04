"""Миниатюры скачанных фото Безлимита: плитки «Чистки» показывают, что человек убирает в Корзину.

Берутся из копии на компьютере, а не с Яндекса: чистка и так работает только со скачанным,
а молчащие серверы хранения не отдали бы и превью. Отдаём только файл, который записан в базе
Безлимита скачанным и лежит внутри папки скачивания, — адрес не читает произвольные файлы.
Миниатюры делает Pillow (с pillow-heif — и фото iPhone), он приходит с набором «По людям»;
без него браузер получает сам файл, если умеет его показать, иначе плитка рисует значок.
"""

from __future__ import annotations

import hashlib
import logging
import os
import sqlite3
import threading
import uuid
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse

from utils import replace_with_retry, to_long_path
from webapp import config, paths
from webapp.db_predicates import connect_ro

log = logging.getLogger("webui")
router = APIRouter()

SIDES = {"small": 320, "big": 1600}
BROWSER_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp",
                 ".gif": "image/gif", ".bmp": "image/bmp"}
CACHE_HEADERS = {"Cache-Control": "private, max-age=86400"}
_heif_lock = threading.Lock()
_heif_registered = False


def _ensure_heif_opener() -> None:
    """Регистрирует декодер HEIF/HEIC в Pillow один раз потокобезопасно."""
    global _heif_registered
    if _heif_registered:
        return
    with _heif_lock:
        if _heif_registered:
            return
        try:
            from pillow_heif import register_heif_opener
            register_heif_opener()
        except ImportError:
            pass
        _heif_registered = True


def _strip_long_prefix(path: str) -> str:
    if path.startswith("\\\\?\\UNC\\"):
        return "\\\\" + path[8:]
    if path.startswith("\\\\?\\"):
        return path[4:]
    return path


def _unlink_if_exists(path: str | os.PathLike) -> None:
    try:
        os.unlink(to_long_path(path))
    except FileNotFoundError:
        pass


def _local_file(file_id: str) -> Path:
    """Скачанная копия файла Безлимита внутри папки скачивания, иначе 404."""
    if not paths.UNLIM_DB_FILE.exists():
        raise HTTPException(404, "Список Безлимита ещё не собран")
    c = None
    try:
        c = connect_ro(paths.UNLIM_DB_FILE)
        row = c.execute("SELECT local_path FROM unlim_files WHERE file_id = ? AND status = 'downloaded'",
                        (file_id,)).fetchone()
    except sqlite3.Error as e:
        raise HTTPException(503, f"База занята: {e}") from None
    finally:
        if c is not None:
            c.close()
    if row is None or not row["local_path"]:
        raise HTTPException(404, "Файл не скачан")
    try:
        lp = to_long_path(row["local_path"])
        root_lp = to_long_path(config.get_config()["download_dir"])
        real_path = os.path.realpath(lp, strict=True)
        real_root = os.path.realpath(root_lp)
    except OSError:
        raise HTTPException(404, "Файла нет на компьютере") from None
    if not os.path.isfile(to_long_path(real_path)):
        raise HTTPException(404, "Файла нет в папке скачивания")
    rel_path = Path(_strip_long_prefix(real_path))
    rel_root = Path(_strip_long_prefix(real_root))
    if not rel_path.is_relative_to(rel_root):
        raise HTTPException(404, "Файла нет в папке скачивания")
    return Path(to_long_path(real_path))


def _thumb(src: Path, side: int) -> Path | None:
    """Миниатюра JPEG в кэше (ключ — путь, размер и время файла); None — Pillow нет или не открыл."""
    src_lp = to_long_path(src)
    st = os.stat(src_lp)
    key = hashlib.sha1(f"{_strip_long_prefix(src_lp)}|{st.st_size}|{st.st_mtime_ns}|{side}".encode()).hexdigest()
    out = paths.UNLIM_THUMBS_DIR / f"{key}.jpg"
    out_lp = to_long_path(out)
    if os.path.exists(out_lp):
        return out
    try:
        from PIL import Image, ImageOps
    except ImportError:
        return None
    _ensure_heif_opener()
    # Свой временный файл на каждый запрос: плитки одного фото просят миниатюру параллельно
    tmp = out.with_suffix(f".{uuid.uuid4().hex}.tmp")
    tmp_lp = to_long_path(tmp)
    try:
        with Image.open(src_lp) as im:
            im = ImageOps.exif_transpose(im)
            im.thumbnail((side, side))
            os.makedirs(to_long_path(out.parent), exist_ok=True)
            im.convert("RGB").save(tmp_lp, "JPEG", quality=82)
        try:
            try:
                replace_with_retry(tmp_lp, out_lp)
            except AttributeError:
                # Совместимость с тестами, где os.replace замокан под pathlib.Path
                os.replace(tmp, out)
        except PermissionError:
            # На Windows параллельный запрос мог уже записать или читать out
            _unlink_if_exists(tmp_lp)
            return out if os.path.exists(out_lp) else None
        return out
    except Exception as e:  # noqa: BLE001 — видео, битый или неизвестный формат: плитка нарисует значок
        log.debug("миниатюра не вышла для %s: %s", src.name, e)
        _unlink_if_exists(tmp_lp)
        return None


@router.get("/api/unlim/thumb")
def api_unlim_thumb(id: str = Query(max_length=4096),  # noqa: A002
                    size: Literal["small", "big"] = "small"):
    src = _local_file(id)
    thumb = _thumb(src, SIDES[size])
    if thumb is not None:
        return FileResponse(to_long_path(thumb), media_type="image/jpeg", headers=CACHE_HEADERS)
    media = BROWSER_TYPES.get(src.suffix.lower())
    if media is None:
        raise HTTPException(404, "Этот файл браузер не покажет")
    return FileResponse(to_long_path(src), media_type=media, headers=CACHE_HEADERS)
