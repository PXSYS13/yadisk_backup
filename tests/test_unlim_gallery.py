"""Миниатюры скачанных фото Безлимита для плиток «Чистки» (/api/unlim/thumb)."""

import io
import sqlite3
import sys

import pytest
from fastapi.testclient import TestClient

import unlim_common as uc
import webapp.gallery
import webapp.paths
import webui


@pytest.fixture()
def client():
    return TestClient(webui.app, headers={"Host": "localhost:8000"})


@pytest.fixture()
def folder(tmp_path, monkeypatch):
    """Папка скачивания и в ней «_unlim»."""
    root = tmp_path / "downloads"
    (root / "_unlim").mkdir(parents=True)
    monkeypatch.setenv("DOWNLOAD_DIR", str(root))
    return root


def _rows(rows):
    """unlim_state.db: (file_id, status, local_path)."""
    c = sqlite3.connect(webapp.paths.UNLIM_DB_FILE)
    c.executescript(uc.UNLIM_SCHEMA)
    c.executemany("INSERT INTO unlim_files (file_id, name, status, local_path, size) VALUES (?, ?, ?, ?, 1)",
                  [(fid, fid.rsplit("/", 1)[-1], st, lp) for fid, st, lp in rows])
    c.commit()
    c.close()


def _jpeg(path, size=(1200, 800)):
    image = pytest.importorskip("PIL.Image")
    buf = io.BytesIO()
    image.new("RGB", size, (200, 30, 30)).save(buf, "JPEG")
    path.write_bytes(buf.getvalue())
    return str(path)


def test_thumb_is_a_small_cached_jpeg(client, folder):
    image = pytest.importorskip("PIL.Image")
    _rows([("/photounlim/a.jpg", "downloaded", _jpeg(folder / "_unlim" / "a.jpg"))])

    r = client.get("/api/unlim/thumb", params={"id": "/photounlim/a.jpg"})

    assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg"
    assert max(image.open(io.BytesIO(r.content)).size) == webapp.gallery.SIDES["small"]
    assert len(list(webapp.paths.UNLIM_THUMBS_DIR.glob("*.jpg"))) == 1
    big = client.get("/api/unlim/thumb", params={"id": "/photounlim/a.jpg", "size": "big"})
    assert max(image.open(io.BytesIO(big.content)).size) == 1200  # меньше 1600 — не растягиваем


def test_thumb_only_for_downloaded_files_inside_the_folder(client, folder, tmp_path):
    outside = tmp_path / "secret.jpg"
    outside.write_bytes(b"x")
    _rows([("/photounlim/out.jpg", "downloaded", str(outside)),
           ("/photounlim/wait.jpg", "pending", str(folder / "_unlim" / "wait.jpg")),
           ("/photounlim/gone.jpg", "downloaded", str(folder / "_unlim" / "gone.jpg"))])
    for fid in ("/photounlim/out.jpg", "/photounlim/wait.jpg", "/photounlim/gone.jpg", "/photounlim/none.jpg"):
        assert client.get("/api/unlim/thumb", params={"id": fid}).status_code == 404, fid
    assert client.get("/api/unlim/thumb", params={"id": "/photounlim/out.jpg", "size": "huge"}).status_code == 422


def test_without_pillow_the_browser_gets_the_original(client, folder, monkeypatch):
    jpg = folder / "_unlim" / "a.jpg"
    jpg.write_bytes(b"\xff\xd8 not really a jpeg")
    heic = folder / "_unlim" / "b.heic"
    heic.write_bytes(b"heic")
    _rows([("/photounlim/a.jpg", "downloaded", str(jpg)), ("/photounlim/b.heic", "downloaded", str(heic))])
    monkeypatch.setitem(sys.modules, "PIL", None)  # базовый набор без «По людям»

    r = client.get("/api/unlim/thumb", params={"id": "/photounlim/a.jpg"})
    assert r.status_code == 200 and r.content == jpg.read_bytes()
    # HEIC и видео браузер не покажет — плитка нарисует значок
    assert client.get("/api/unlim/thumb", params={"id": "/photounlim/b.heic"}).status_code == 404


def test_failed_thumb_leaves_no_temp_file(folder, monkeypatch):
    pytest.importorskip("PIL.Image")
    src = folder / "_unlim" / "a.jpg"
    _jpeg(src)

    def busy(a, b):
        raise PermissionError("занято другим запросом")

    monkeypatch.setattr(webapp.gallery.os, "replace", busy)
    assert webapp.gallery._thumb(src, 320) is None
    assert list(webapp.paths.UNLIM_THUMBS_DIR.glob("*.tmp")) == []


def test_windows_replace_race_returns_existing_thumb_and_cleans_tmp(folder, monkeypatch):
    """Если параллельный запрос успел создать превью до os.replace, возвращаем готовый файл и удаляем .tmp."""
    pytest.importorskip("PIL.Image")
    src = folder / "_unlim" / "race.jpg"
    _jpeg(src)

    def race_replace(tmp_path, dst_path):
        # Имитируем, что второй поток уже успел записать dst_path, а наш replace получил PermissionError
        dst_path.write_bytes(b"READY_THUMB")
        raise PermissionError("занято другим запросом")

    monkeypatch.setattr(webapp.gallery.os, "replace", race_replace)
    got = webapp.gallery._thumb(src, 320)
    assert got is not None and got.read_bytes() == b"READY_THUMB"
    assert list(webapp.paths.UNLIM_THUMBS_DIR.glob("*.tmp")) == []
