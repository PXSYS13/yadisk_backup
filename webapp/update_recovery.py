"""Обновление прервалось посреди замены файлов (закрыли окно, пропал свет) — доводим его до конца.

webui.py вызывает это при запуске раньше остальных импортов: файлы программы сейчас от двух версий,
а библиотеки — ещё от прежней. Поэтому здесь только стандартная библиотека и ничего из программы.
Все новые файлы к этому моменту проверены и лежат рядом с прежними: остались переименования.
"""

from __future__ import annotations

import json
import os
import re
import stat
import sys
import time
from pathlib import Path

STAGE_SUFFIX = ".yadisk-new"  # как в selfupdate_pkg
UPDATER_PAUSE_SEC = 3.0  # обновление ждёт занятый файл не дольше 2 секунд


def finish_interrupted_update(root: Path) -> None:
    """Прерванного обновления нет — сразу возвращается; довела его до конца — перезапускает программу."""
    try:
        finished = _finish(root)
    except Exception:  # помочь не вышло — программа запускается так, как запускалась бы без нас
        return
    if finished:
        if os.environ.get("YADISK_RESTART_CODE") == "75":
            sys.exit(75)  # лаунчер поставит библиотеки новой версии и запустит её
        _say("  Готово. Запустите программу ещё раз.")
        sys.exit(0)


def _finish(root: Path) -> bool:
    manifests = list((root / "update_backup").glob("*/update.json"))
    if not manifests:
        return False
    manifest = max(manifests, key=lambda p: p.parent.name.partition("_")[2])  # 3.7.0_20261223-130000
    info = json.loads(manifest.read_text(encoding="utf-8"))
    if info["state"] != "committing":
        return False
    # Списки зависимостей (pyproject.toml, uv.lock) в replaced — последние: до них программа живёт
    # с прежними библиотеками, после них лаунчер ставит новые
    left = _waiting(root, info["created"] + info["replaced"])
    if left and _changed_by_hand(root, manifest.parent, info, left):
        _save_state(manifest, info, "abandoned")
        return False
    if left:
        _say("  Прошлое обновление прервалось на середине — довожу его до конца…")
    todo = left
    while todo:
        # Вдруг файлы прямо сейчас меняет ещё одна открытая копия программы: не мешаем, пока дело идёт
        time.sleep(UPDATER_PAUSE_SEC)
        still = _waiting(root, todo)
        if len(still) == len(todo):
            break
        todo = still
    for rel in todo:
        try:
            _replace(_long(_staged(root, rel)), _long(root / rel))
        except OSError as e:
            _say(f"  Не получилось заменить файл {rel} ({e.strerror}) — возможно, его держит другая программа\n"
                 "  или антивирус. Перезагрузите компьютер и запустите программу снова.")
            return False
    _save_state(manifest, info, "done")
    return bool(left)


def _staged(root: Path, rel: str) -> Path:
    return root / (rel + STAGE_SUFFIX)


def _waiting(root: Path, rels: list[str]) -> list[str]:
    """Новые файлы, которые ещё не встали на место прежних."""
    return [rel for rel in rels if os.path.exists(_long(_staged(root, rel)))]


def _changed_by_hand(root: Path, backup: Path, info: dict, left: list[str]) -> bool:
    """С тех пор человек сам поставил другую версию или вернул прежние файлы из копии — новые не подмешиваем."""
    m = re.search(r"""^APP_VERSION\s*=\s*["']([^"']+)""", (root / "utils.py").read_text(encoding="utf-8"), re.M)
    if m is None or m.group(1) not in (info["from"], info["to"]):
        return True
    return any(_same(root / rel, backup / rel) for rel in info["replaced"] if rel not in left)


def _same(a: Path, b: Path) -> bool:
    try:
        # Права тоже: в Linux и macOS обновление могло лишь сделать файл запускаемым
        return a.read_bytes() == b.read_bytes() and (a.stat().st_mode ^ b.stat().st_mode) & 0o111 == 0
    except OSError:
        return False


def _replace(src: str, dst: str) -> None:
    for attempt in range(10):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == 9:
                raise
            if os.name == "nt" and os.path.exists(dst):
                os.chmod(dst, stat.S_IWRITE | stat.S_IREAD)  # «только чтение» мешает замене
            time.sleep(0.2)  # антивирус или индексатор держат файл долю секунды


def _save_state(manifest: Path, info: dict, state: str) -> None:
    tmp = manifest.with_name("update.json.tmp")
    try:
        tmp.write_text(json.dumps({**info, "state": state}, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, manifest)
    except OSError:
        pass  # в следующий раз заменять будет уже нечего


def _long(path: Path) -> str:
    """Путь длиннее 260 знаков Windows открывает только с приставкой."""
    text = str(path)
    return "\\\\?\\" + text if os.name == "nt" and len(text) > 240 and text[1:3] == ":\\" else text


def _say(text: str) -> None:
    try:
        print(text, flush=True)
    except (OSError, ValueError):  # окна нет или в нём не показать русские буквы
        pass
