"""Файл .env сохранили Блокнотом не в UTF-8: программа всё равно запускается, ключ и настройки на месте."""

import codecs
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from dotenv import dotenv_values

from utils import IS_WINDOWS, repair_env_file

ROOT = Path(__file__).resolve().parent.parent
TEXT = "YA_DISK_TOKEN='y0_secret'\r\nDOWNLOAD_DIR='D:/Фото и видео'\r\nGENTLE_MODE='1'\r\n"
VALUES = {"YA_DISK_TOKEN": "y0_secret", "DOWNLOAD_DIR": "D:/Фото и видео", "GENTLE_MODE": "1"}
ANSI = TEXT.encode("cp1251")


def _copies(env: Path) -> list[Path]:
    return sorted(env.parent.glob(".env.*"))


@pytest.mark.parametrize("raw", [
    ANSI,
    codecs.BOM_UTF16_LE + TEXT.encode("utf-16-le"),
    codecs.BOM_UTF16_BE + TEXT.encode("utf-16-be"),
], ids=["ANSI", "UTF-16 LE", "UTF-16 BE"])
def test_env_in_another_encoding_is_converted(tmp_path, capsys, raw):
    env = tmp_path / ".env"
    env.write_bytes(raw)
    repair_env_file(env)
    assert dict(dotenv_values(env)) == VALUES
    copies = _copies(env)
    assert [c.read_bytes() for c in copies] == [raw]  # прежний файл остался рядом
    assert copies[0].name.startswith(".env.backup-") and copies[0].name in capsys.readouterr().out
    if not IS_WINDOWS:  # внутри ключ: другие пользователи компьютера его не прочтут
        assert (env.stat().st_mode | copies[0].stat().st_mode) & 0o077 == 0
    repair_env_file(env)  # второй раз делать нечего
    assert _copies(env) == copies and capsys.readouterr().out == ""


def test_byte_order_mark_does_not_eat_the_first_line(tmp_path):
    """С меткой BOM python-dotenv читал первый ключ как «\\ufeffYA_DISK_TOKEN»: программа просила ключ заново."""
    env = tmp_path / ".env"
    env.write_bytes(codecs.BOM_UTF8 + TEXT.encode("utf-8"))
    repair_env_file(env)
    assert dict(dotenv_values(env)) == VALUES
    assert _copies(env) == []  # настройки те же до байта: лишняя копия ключа ни к чему


def test_one_line_in_another_encoding_does_not_spoil_the_rest(tmp_path):
    """Строку дописали из PowerShell (Add-Content пишет в «ANSI»), остальной файл — в UTF-8."""
    env = tmp_path / ".env"
    env.write_bytes("BACKUP_DISK_FOLDERS='Отпуск'\r\n".encode("utf-8") + "DOWNLOAD_DIR='D:/Фото'\r\n".encode("cp1251"))
    repair_env_file(env)
    assert dict(dotenv_values(env)) == {"BACKUP_DISK_FOLDERS": "Отпуск", "DOWNLOAD_DIR": "D:/Фото"}


def test_letters_of_another_language_are_read_in_the_encoding_of_this_windows(tmp_path):
    raw = b"DOWNLOAD_DIR='D:/M\xfcller'\r\n"
    env = tmp_path / ".env"
    env.write_bytes(raw)
    repair_env_file(env)
    assert dotenv_values(env)["DOWNLOAD_DIR"] == raw.decode("mbcs" if IS_WINDOWS else "cp1251").split("'")[1]


def test_unreadable_env_is_set_aside_and_explained(tmp_path, capsys):
    env = tmp_path / ".env"
    raw = bytes(range(128, 256)) * 3
    env.write_bytes(raw)
    repair_env_file(env)
    copies = _copies(env)
    assert not env.exists() and [c.read_bytes() for c in copies] == [raw]
    out = capsys.readouterr().out
    assert copies[0].name in out and "без настроек" in out


@pytest.mark.parametrize("raw", [None, b"", TEXT.encode("utf-8"), b"# comment\n", b"\0" * 40])
def test_good_env_is_not_touched(tmp_path, capsys, raw):
    env = tmp_path / ".env"
    if raw is not None:
        env.write_bytes(raw)
    repair_env_file(env)
    assert (env.read_bytes() if env.exists() else None) == raw
    assert _copies(env) == [] and capsys.readouterr().out == ""


def test_env_that_cannot_be_rewritten_stays_as_it_was(tmp_path, monkeypatch, capsys):
    import fs_helpers

    write = fs_helpers.atomic_write_bytes

    def locked(path, data, **kwargs):
        if Path(path).name == ".env":  # файл держит другая программа, а копия рядом записалась
            raise PermissionError(13, "Access is denied")
        write(path, data, **kwargs)

    monkeypatch.setattr(fs_helpers, "atomic_write_bytes", locked)
    env = tmp_path / ".env"
    env.write_bytes(ANSI)
    repair_env_file(env)
    assert env.read_bytes() == ANSI and "UTF-8" in capsys.readouterr().out
    assert _copies(env) == []  # иначе копии с ключом копились бы с каждым запуском


def test_copy_name_is_hidden_from_git_and_updates():
    from webapp.selfupdate import is_protected

    assert ".env.*" in (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert is_protected(".env.backup-20261223-130000")


@pytest.mark.parametrize("code", [
    "import webapp.paths, os; got = os.environ['DOWNLOAD_DIR']",
    "import unlim_common; got = unlim_common.DOWNLOAD_DIR",
    "import main; got = main.load_config()['download_dir']",
    "import os, public_download; public_download.main(['--status']); got = os.environ['DOWNLOAD_DIR']",
], ids=["webui", "unlim", "main", "links"])
def test_every_way_to_start_reads_such_env(tmp_path, code):
    """Раньше любой из скриптов останавливался с UnicodeDecodeError."""
    shutil.copytree(ROOT / "core", tmp_path / "core", ignore=shutil.ignore_patterns("__pycache__"))
    (tmp_path / "webapp").mkdir()
    for name in ("utils.py", "webapp/__init__.py", "webapp/paths.py"):
        shutil.copyfile(ROOT / name, tmp_path / name)
    (tmp_path / ".env").write_bytes(ANSI)
    env = {k: v for k, v in os.environ.items() if k not in VALUES} | {"PYTHONUTF8": "1"}
    script = f"import sys; sys.path[:0] = ['core', '.']; {code}; print(ascii(got))"
    r = subprocess.run([sys.executable, "-c", script], cwd=tmp_path, env=env, capture_output=True, text=True,
                       encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr
    assert r.stdout.splitlines()[-1] == ascii("D:/Фото и видео")
