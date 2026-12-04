"""Журналы программы и отчёт для поддержки (ZIP с логами и support-info.json без секретов)."""

from __future__ import annotations

import json
import logging
import os
import platform
import re
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Callable

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

import utils
from webapp import access, config, diagnostics, paths
from webapp import rescue as rescue_mod
from webapp.links import links_status
from webapp.local_disk import free_space
from webapp.queue_db import disk_db_stats, unlim_db_stats
from webapp.tasks import tm

log = logging.getLogger("webui")
router = APIRouter()

_LOG_NAME_RE = re.compile(r"^(tasks/)?[A-Za-z0-9_.-]+\.(log|jsonl)(\.\d+)?$")
_SECRET_PATTERNS = (
    (re.compile(r"\by0_[A-Za-z0-9_-]{8,}"), "y0_<REDACTED>"),
    (re.compile(r"\bAQAA[A-Za-z0-9_-]{8,}"), "AQAA<REDACTED>"),
    (re.compile(r"(Authorization\s*[:=]\s*(?:OAuth|Bearer)\s+)\S+", re.IGNORECASE), r"\1<REDACTED>"),
    (re.compile(r"(Cookie\s*:\s*)[^\r\n]+", re.IGNORECASE), r"\1<REDACTED>"),
    (
        re.compile(
            r"""(["']?\b(?:Session_id|sessionid2|sessguard|yandexuid|yandex_login|sk|x-csrf-token)\b["']?\s*[:=]\s*["']?)[^;\s"'&,}\]]+""",
            re.IGNORECASE,
        ),
        r"\1<REDACTED>",
    ),
    (re.compile(r"""(["']?\bL\b["']?\s*[:=]\s*["']?)[^;\s"'&,}\]]+"""), r"\1<REDACTED>"),
    (re.compile(r"""(["']?\buid\b["']?\s*[:=]\s*["']?)\d+""", re.IGNORECASE), r"\1<REDACTED>"),
    (re.compile(r"(Ключ работает:\s*)[^,\r\n]+"), r"\1<REDACTED>"),
    (re.compile(r"(\bАккаунт\s+)[^\s:\r\n][^:\r\n]*(:)"), r"\1<REDACTED>\2"),
)


def _home_re() -> re.Pattern[str] | None:
    """Компилирует регулярку домашней папки для замены на <HOME>."""
    try:
        home = str(Path.home())
    except (RuntimeError, OSError):
        return None
    if not home or home in ("/", "\\"):
        return None
    variants: list[str] = []
    for cand in (home, home.replace("\\", "/"), home.replace("\\", "\\\\")):
        if cand and cand not in variants:
            variants.append(cand)
    variants.sort(key=len, reverse=True)
    if not variants:
        return None
    flags = re.IGNORECASE if utils.IS_WINDOWS else 0
    return re.compile("|".join(re.escape(v) for v in variants), flags=flags)


def _scrub_home_paths(text: str) -> str:
    """Заменяет путь домашней папки пользователя на <HOME> (включая прямые и JSON-экранированные слеши)."""
    pat = _home_re()
    return pat.sub("<HOME>", text) if pat is not None else text


def _cached_account_secrets() -> tuple[str, ...]:
    """Логин и отображаемое имя Яндекса из кэша проверки ключа — чтобы вырезать их из отчёта."""
    with access._token_cache_lock:
        data = access._token_check_cache.get("data")
    if not isinstance(data, dict):
        return ()
    acc = data.get("account") if isinstance(data.get("account"), dict) else {}
    out: list[str] = []
    for raw in (
        data.get("login"),
        acc.get("login"),
        data.get("display_name"),
        acc.get("display_name"),
    ):
        if isinstance(raw, str):
            clean = raw.strip()
            if len(clean) >= 2 and clean not in out:
                out.append(clean)
    return tuple(out)


def _secrets_re(extra_secrets: tuple[str, ...] = ()) -> re.Pattern[str] | None:
    """Компилирует регулярку секретов (логинов/имён) один раз на отчёт."""
    secrets_to_hide: list[str] = [s for s in extra_secrets if isinstance(s, str) and len(s) >= 2]
    for secret in _cached_account_secrets():
        if secret not in secrets_to_hide:
            secrets_to_hide.append(secret)
    if not secrets_to_hide:
        return None
    secrets_to_hide.sort(key=len, reverse=True)
    joined = "|".join(re.escape(s) for s in secrets_to_hide)
    return re.compile(rf"(?i)(?<!\w)(?:{joined})(?!\w)")


def _make_support_scrubber(*, extra_secrets: tuple[str, ...] = ()) -> Callable[[str], str]:
    """Готовит предкомпилированную функцию очистки строк для сборки архива логов."""
    home_pat = _home_re()
    sec_pat = _secrets_re(extra_secrets)

    def _scrub(text: str) -> str:
        out = utils.scrub_urls(text)
        for pattern, repl in _SECRET_PATTERNS:
            out = pattern.sub(repl, out)
        if home_pat is not None:
            out = home_pat.sub("<HOME>", out)
        if sec_pat is not None:
            out = sec_pat.sub("<REDACTED>", out)
        return out

    return _scrub


def _scrub_support_text(text: str, *, extra_secrets: tuple[str, ...] = ()) -> str:
    """Убирает подписанные ссылки, секреты (токены, куки, uid), логин/имя Яндекса и путь <HOME>."""
    return _make_support_scrubber(extra_secrets=extra_secrets)(text)


def log_path(name: str) -> Path:
    """Путь к файлу лога по имени из API. Только внутри logs/, только логи."""
    if not _LOG_NAME_RE.match(name or ""):
        raise HTTPException(400, "Недопустимое имя лога")
    p = (paths.LOG_DIR / name).resolve()
    if paths.LOG_DIR.resolve() not in p.parents:
        raise HTTPException(400, "Недопустимое имя лога")
    if not p.is_file():
        raise HTTPException(404, "Лог не найден")
    return p


def list_logs() -> list[dict]:
    out = []
    if not paths.LOG_DIR.exists():
        return out
    root = paths.LOG_DIR.resolve()
    for p in sorted(paths.LOG_DIR.rglob("*")):
        if p.is_symlink() or not p.is_file():
            continue
        try:
            resolved = p.resolve()
            if root not in resolved.parents:
                continue
            rel = p.relative_to(paths.LOG_DIR).as_posix()
        except (OSError, ValueError):
            continue
        if not _LOG_NAME_RE.match(rel):
            continue
        try:
            st = p.lstat()
        except OSError:
            continue
        out.append({"name": rel, "size": st.st_size, "mtime": st.st_mtime})
    out.sort(key=lambda x: x["mtime"], reverse=True)
    return out


def tail_file(path: Path, lines: int) -> list[str]:
    """Последние N строк файла без чтения всего файла в память."""
    lines = max(1, min(lines, 2000))
    chunk = 64 * 1024
    data = b""
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        pos = f.tell()
        while pos > 0 and data.count(b"\n") <= lines:
            step = min(chunk, pos)
            pos -= step
            f.seek(pos)
            data = f.read(step) + data
    text = data.decode("utf-8", errors="replace")
    return text.splitlines()[-lines:]


def _extra_subsystem_stats() -> dict:
    """Безопасная сводка счётчиков подсистем загрузки в Безлимит и сортировки по людям (без путей)."""
    extra: dict = {}
    if paths.UPLOAD_DB_FILE.exists():
        try:
            from uploader.state import UploadState

            extra["upload_unlim"] = UploadState(paths.UPLOAD_DB_FILE).stats()
        except Exception as exc:  # noqa: BLE001
            log.warning("Не удалось прочитать статистику БД загрузки для отчёта: %s", exc)
            extra["upload_unlim_error"] = _scrub_support_text(f"{type(exc).__name__}: {exc}")[:200]
    if paths.PEOPLE_DB_FILE.exists():
        try:
            from sorter.state import SorterState

            with SorterState(paths.PEOPLE_DB_FILE) as st:
                extra["people_sorter"] = st.get_stats()
        except Exception as exc:  # noqa: BLE001
            log.warning("Не удалось прочитать статистику БД сортировки по людям для отчёта: %s", exc)
            extra["people_sorter_error"] = _scrub_support_text(f"{type(exc).__name__}: {exc}")[:200]
    return extra


def support_info() -> dict:
    """Диагностика для поддержки: версия, окружение, конфиг без секретов, состояние БД и задач."""
    cfg = config.get_config()
    # Последняя проверка ключа, а не новая: отчёт нужен как раз тогда, когда Яндекс не отвечает
    token = access.token_snapshot(cfg["token"])
    acc = token.get("account") or {}
    fs_info = free_space(cfg["download_dir"])
    if isinstance(fs_info, dict) and isinstance(fs_info.get("path"), str):
        fs_info = dict(fs_info, path=_scrub_home_paths(fs_info["path"]))
    return {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "app_version": utils.APP_VERSION,
        "python": platform.python_version(),
        "platform": platform.platform(),
        "config": {
            "download_dir": _scrub_home_paths(cfg["download_dir"]),
            "download_dir_set": cfg["download_dir_set"],
            "max_workers": cfg["max_workers"],
            "token_masked": config.mask_token(cfg["token"]),
            "token_ok": token.get("ok"),
            "token_msg": token.get("msg"),
            "login": "<REDACTED>" if acc.get("login") else None,
            "disk_used": acc.get("used"),
            "disk_total": acc.get("total"),
            "photo_unlim": acc.get("photo_unlim"),
            "is_paid": acc.get("is_paid"),
        },
        "cookies": access.check_cookies(),
        "free_space": fs_info,
        "disk_db": disk_db_stats(),
        "unlim_db": unlim_db_stats(),
        # Ссылки — только состояния и счётчики: ни адресов, ни имён папок
        "links": [{"id": i["id"], "state": i["state"], "files": i["files"]}
                  for i in links_status(cfg, tm.status())["items"]],
        "tasks": tm.status(),
        "pipeline": rescue_mod.rescue.status(),
        "diagnostics": diagnostics.diagnose_tasks(),
        "yandex_health": diagnostics.health_snapshot(),
        **_extra_subsystem_stats(),
    }


def build_support_bundle() -> Path:
    """ZIP со всеми логами и support-info.json — одним файлом в поддержку."""
    paths.LOG_DIR.mkdir(parents=True, exist_ok=True)
    # Старые архивы не копим
    for old in paths.LOG_DIR.glob("yadisk-logs-*.zip"):
        try:
            if time.time() - old.stat().st_mtime > 3600:
                old.unlink()
        except OSError:
            pass
    name = f"yadisk-logs-{time.strftime('%Y%m%d-%H%M%S')}.zip"
    bundle = paths.LOG_DIR / name
    fd, tmp_name = tempfile.mkstemp(prefix=".bundle-", suffix=".tmp", dir=str(paths.LOG_DIR))
    os.close(fd)
    tmp = Path(tmp_name)
    scrubber = _make_support_scrubber()
    try:
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zf:
            for entry in list_logs():
                try:
                    _add_scrubbed(zf, paths.LOG_DIR / entry["name"], entry["name"], scrub=scrubber)
                except OSError as e:
                    log.warning("пропущен журнал %s при сборке отчёта: %s", entry["name"], e)
            info = json.dumps(support_info(), ensure_ascii=False, indent=2, default=str)
            zf.writestr("support-info.json", scrubber(info))
        os.replace(tmp, bundle)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
    log.info("собран архив логов для поддержки: %s", name)
    return bundle


def _add_scrubbed(
    zf: zipfile.ZipFile,
    path: Path,
    name: str,
    *,
    scrub: Callable[[str], str] = _scrub_support_text,
) -> None:
    """Журнал в архив построчно, без путей, параметров ссылок и секретов.

    Подписанная ссылка на файл Яндекса — сама по себе доступ к нему; журналы прежних версий
    их ещё содержат, а отчёт люди выкладывают в чат и на GitHub.
    """
    # ZipInfo из файла — со временем изменения журнала: иначе в архиве у всех стоит 1980-01-01
    entry = zipfile.ZipInfo.from_file(path, name)
    entry.compress_type = zf.compression
    with open(path, "rb") as src, zf.open(entry, "w") as dst:
        for line in src:
            dst.write(scrub(line.decode("utf-8", errors="replace")).encode("utf-8"))


@router.get("/api/logs")
def api_logs():
    return {"logs": list_logs(), "dir": str(paths.LOG_DIR)}


@router.get("/api/logs/tail")
def api_logs_tail(name: str, lines: int = 200):
    p = log_path(name)
    return {"name": name, "lines": tail_file(p, lines), "size": p.stat().st_size}


@router.get("/api/logs/bundle")
def api_logs_bundle():
    bundle = build_support_bundle()
    return FileResponse(str(bundle), media_type="application/zip", filename=bundle.name)
