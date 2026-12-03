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
import uuid
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse

from webapp import config, paths
from webapp.db_predicates import connect_ro

log = logging.getLogger("webui")
router = APIRouter()

SIDES = {"small": 320, "big": 1600}
BROWSER_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp",
                 ".gif": "image/gif", ".bmp": "image/bmp"}
CACHE_HEADERS = {"Cache-Control": "private, max-age=86400"}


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
        path = Path(row["local_path"]).resolve(strict=True)
        root = Path(config.get_config()["download_dir"]).resolve()
    except OSError:
        raise HTTPException(404, "Файла нет на компьютере") from None
    if not path.is_file() or not path.is_relative_to(root):
        raise HTTPException(404, "Файла нет в папке скачивания")
    return path


def _thumb(src: Path, side: int) -> Path | None:
    """Миниатюра JPEG в кэше (ключ — путь, размер и время файла); None — Pillow нет или не открыл."""
    try:
        from PIL import Image, ImageOps
    except ImportError:
        return None
    try:
        from pillow_heif import register_heif_opener
        register_heif_opener()
    except ImportError:
        pass
    st = src.stat()
    key = hashlib.sha1(f"{src}|{st.st_size}|{st.st_mtime_ns}|{side}".encode()).hexdigest()
    out = paths.UNLIM_THUMBS_DIR / f"{key}.jpg"
    if out.exists():
        return out
    # Свой временный файл на каждый запрос: плитки одного фото просят миниатюру параллельно
    tmp = out.with_suffix(f".{uuid.uuid4().hex}.tmp")
    try:
        with Image.open(src) as im:
            im = ImageOps.exif_transpose(im)
            im.thumbnail((side, side))
            out.parent.mkdir(parents=True, exist_ok=True)
            im.convert("RGB").save(tmp, "JPEG", quality=82)
        os.replace(tmp, out)
        return out
    except Exception as e:  # noqa: BLE001 — видео, битый или неизвестный формат: плитка нарисует значок
        log.debug("миниатюра не вышла для %s: %s", src.name, e)
        tmp.unlink(missing_ok=True)
        return None


@router.get("/api/unlim/thumb")
def api_unlim_thumb(id: str = Query(max_length=4096),  # noqa: A002
                    size: Literal["small", "big"] = "small"):
    src = _local_file(id)
    thumb = _thumb(src, SIDES[size])
    if thumb is not None:
        return FileResponse(thumb, media_type="image/jpeg", headers=CACHE_HEADERS)
    media = BROWSER_TYPES.get(src.suffix.lower())
    if media is None:
        raise HTTPException(404, "Этот файл браузер не покажет")
    return FileResponse(src, media_type=media, headers=CACHE_HEADERS)
