"""Где работать и кого пускать: выбор порта при запуске и защита от чужих сайтов.

Если 8000 держит чужая программа (в Linux — служба печати ghostscript-printer-app),
программа берёт следующий свободный порт. Если там уже работает её копия, вторая
не запускается: две копии мешали бы друг другу в одних и тех же базах.
"""

from __future__ import annotations

import errno
import json
import logging
import os
import socket
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

from fastapi.responses import JSONResponse

from utils import IS_WINDOWS
from webapp import config, paths

log = logging.getLogger("webui")

HOST = "127.0.0.1"
# Так вторая копия узнаёт первую на занятом порте (/api/hello)
APP_ID = "yadisk-backup"
PORT_TRIES = 20
# Сколько ждать ответа портов дальше первого свободного. Их спрашиваем все сразу: чужие
# программы, которые молчат, задержат запуск на это время, а не на это время каждая
HELLO_TIMEOUT_SEC = 2.0


def _env_port() -> int | None:
    """YADISK_PORT (для разработки и второй копии программы), если это допустимый порт."""
    try:
        port = int(os.environ.get("YADISK_PORT") or 0)
    except ValueError:
        return None
    return port if 1024 <= port <= 65535 else None


# paths уже прочитал .env: YADISK_PORT оттуда тоже учитывается
PORT = _env_port() or 8000
# Порт задан явно — не подменяем его, даже если он занят. Ошибочный YADISK_PORT=abc — не «явно»:
# программа взяла 8000 и должна уметь уйти с него, если он занят
PORT_FIXED = _env_port() is not None

# ── Защита от чужих сайтов: Host и Origin ──

_ALLOWED_ORIGINS = {f"http://localhost:{PORT}", f"http://127.0.0.1:{PORT}"}
_ALLOWED_HOSTS = {f"localhost:{PORT}", f"127.0.0.1:{PORT}", "localhost", "127.0.0.1"}


def use_port(port: int) -> None:
    """Порт выбран при запуске: проверка Host и Origin должна пускать именно его."""
    global PORT, _ALLOWED_ORIGINS, _ALLOWED_HOSTS
    PORT = port
    _ALLOWED_ORIGINS = {f"http://localhost:{port}", f"http://127.0.0.1:{port}"}
    _ALLOWED_HOSTS = {f"localhost:{port}", f"127.0.0.1:{port}", "localhost", "127.0.0.1"}


_FORM_CONTENT_TYPES = frozenset({
    "application/x-www-form-urlencoded",
    "multipart/form-data",
    "text/plain",
})


def _origin_of(url: str) -> str:
    """Извлекает origin (scheme://netloc) из заголовка Referer или пустую строку."""
    parts = urlsplit(url)
    if not parts.scheme or not parts.netloc:
        return ""
    return f"{parts.scheme.lower()}://{parts.netloc.lower()}"


async def csrf_guard(request, call_next):
    """Блокирует запросы с чужих сайтов (CSRF) и DNS-rebinding.

    Host проверяется для ВСЕХ методов: иначе страница с чужого домена, перепривязанного
    на 127.0.0.1, прочитала бы /api/status (логин, пути, имена файлов, логи).
    Origin и Referer — для state-changing методов; простые HTML-формы без подтверждённого
    Origin/Sec-Fetch-Site/X-Yadisk-UI отклоняются. Sec-Fetch-Site — для всех /api/: GET тоже
    бывает не только чтением (отчёт для поддержки пишет архив, дерево папок тратит лимит
    запросов к Яндексу), а <img src="http://127.0.0.1:8000/api/…"> с чужого сайта Origin не шлёт.
    """
    host = (request.headers.get("host") or "").strip().lower()
    if not host or host not in _ALLOWED_HOSTS:
        return JSONResponse({"detail": "Forbidden host"}, status_code=403)
    # Браузер ставит этот заголовок сам; same-site — это и копия программы на соседнем порте
    site = (request.headers.get("sec-fetch-site") or "").strip().lower()
    if site and site not in ("same-origin", "none") and request.url.path.startswith("/api/"):
        return JSONResponse({"detail": "Forbidden site"}, status_code=403)
    if request.method in ("POST", "PUT", "DELETE", "PATCH"):
        origin = (request.headers.get("origin") or "").strip().lower()
        if origin and origin not in _ALLOWED_ORIGINS:
            return JSONResponse({"detail": "Forbidden origin"}, status_code=403)
        referer = (request.headers.get("referer") or "").strip()
        if referer and _origin_of(referer) not in _ALLOWED_ORIGINS:
            return JSONResponse({"detail": "Forbidden referer"}, status_code=403)
        ctype = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
        if ctype in _FORM_CONTENT_TYPES:
            trusted = (
                origin in _ALLOWED_ORIGINS
                or site == "same-origin"
                or (request.headers.get("x-yadisk-ui") or "").strip() == "1"
            )
            if not trusted:
                return JSONResponse({"detail": "Forbidden content type"}, status_code=403)
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    return response


# ── Выбор порта ──

_ADDR_IN_USE = {errno.EADDRINUSE, getattr(errno, "WSAEADDRINUSE", errno.EADDRINUSE)}


def bind_port(port: int) -> socket.socket | None:
    """Занимает 127.0.0.1:port так же, как занял бы uvicorn; None — порт занят или запрещён.

    SO_REUSEADDR — только не в Windows: в Linux и macOS без него порт после перезапуска
    держали бы старые соединения, а в Windows с ним можно сесть на порт чужой программы.
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if not IS_WINDOWS:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((HOST, port))
        # Сразу и слушаем: если программу запустили дважды подряд, вторая копия подключится
        # к ещё не готовой первой, дождётся её ответа и не станет работать рядом с ней
        sock.listen()
    except OSError:
        sock.close()
        return None
    return sock


def _ipv6_port_taken(port: int) -> bool:
    """Порт на ::1 держит другая программа — адрес localhost:порт в браузере открыл бы её."""
    try:
        sock = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
    except OSError:  # IPv6 выключен
        return False
    try:
        if not IS_WINDOWS:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("::1", port))
    except OSError as e:
        return e.errno in _ADDR_IN_USE
    finally:
        sock.close()
    return False


def _ask_port(port: int, path: str, timeout: float) -> dict | None:
    """GET http://127.0.0.1:port/path: JSON-объект при ответе 200, иначе None."""
    import http.client
    conn = http.client.HTTPConnection(HOST, port, timeout=timeout)
    try:
        conn.request("GET", path)
        resp = conn.getresponse()
        if resp.status != 200:
            return None
        data = json.loads(resp.read(65536))
    except (OSError, ValueError, http.client.HTTPException):
        return None
    finally:
        conn.close()
    return data if isinstance(data, dict) else None


def _our_copy_on(port: int) -> dict | None:
    """Порт держит другая копия этой программы? Её /api/hello или None."""
    hello = _ask_port(port, "/api/hello", 2)
    if hello is not None:
        return hello if hello.get("app") == APP_ID else None
    # Версии до 2.6.1 не знают /api/hello — узнаём их по /api/status
    status = _ask_port(port, "/api/status", 5)
    if status is None or "tasks" not in status:
        return None
    info = {"app": APP_ID}
    # Свою папку они не сообщают, а папку для скачивания — да: по ней видно копию из другой папки
    cfg = status.get("config")
    download_dir = cfg.get("download_dir") if isinstance(cfg, dict) else None
    if isinstance(download_dir, str) and download_dir.strip():
        info["download_dir"] = download_dir
    return info


def _same_path(a: str, b: str) -> bool:
    return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def same_folder(info: dict | None) -> bool:
    """Копия программы на порту запущена из этой же папки, то есть над этими же базами.

    Версии до 2.6.1 папку не сообщают. Тогда сравниваем папку для скачивания: копия из той же
    папки читает тот же .env, а у копии из другой папки она своя (по умолчанию — downloads внутри
    неё). Если не сообщают и её — считаем, что из этой: лучше не запуститься, чем открыть вторую
    копию над теми же базами.
    """
    folder = str((info or {}).get("folder") or "")
    if folder:
        return _same_path(folder, str(paths.PROJECT))
    download_dir = str((info or {}).get("download_dir") or "")
    if download_dir:
        return _same_path(download_dir, config.get_config()["download_dir"])
    return True


def other_copy_on(port: int) -> dict | None:
    """На порту работает эта же программа, но из другой папки — например, для второго аккаунта."""
    info = _our_copy_on(port)
    return info if info is not None and not same_folder(info) else None


def neighbour_text(info: dict) -> str:
    """Чем назвать соседнюю копию в окне: её папка, а у старых версий — куда она качает."""
    if info.get("folder"):
        return str(info["folder"])
    if info.get("download_dir"):
        return f"старая версия, качает в {info['download_dir']}"
    return "старая версия программы"


def _this_copy_among(ports: list[int]) -> tuple[int, dict] | None:
    """На каком из занятых портов уже работает программа из этой же папки: (порт, /api/hello) или None."""
    if not ports:
        return None
    with ThreadPoolExecutor(max_workers=len(ports)) as pool:
        answers = list(pool.map(lambda port: _ask_port(port, "/api/hello", HELLO_TIMEOUT_SEC), ports))
    for port, hello in zip(ports, answers, strict=True):
        if hello is not None and hello.get("app") == APP_ID and same_folder(hello):
            return port, hello
    return None


def choose_port(first: int, tries: int) -> tuple[socket.socket | None, int, dict | None]:
    """Где запускаться.

    (сокет, порт, None) — порт свободен и уже занят нами; (None, порт, сведения) — там
    работает эта программа из этой же папки; (None, first, None) — все порты заняты.
    Вторую копию над теми же базами не запускаем: их воркеры писали бы в одни и те же
    временные файлы, и фотографии портились бы. Поэтому смотрим и порты после первого
    свободного: копия могла занять соседний, пока этот держала другая программа. Копия
    из другой папки — это другой аккаунт со своими ключом, базами и папкой для файлов:
    рядом с ней можно работать, поэтому просто берём следующий порт.
    """
    free: tuple[socket.socket, int] | None = None
    later: list[int] = []
    for port in range(first, min(first + tries, 65536)):
        sock = bind_port(port)
        if sock is not None:
            if free is None and not _ipv6_port_taken(port):
                free = sock, port  # держим, пока не убедимся, что эта копия ещё не запущена
            else:
                sock.close()
            continue
        if free is not None:
            later.append(port)
            continue
        ours = _our_copy_on(port)
        if ours is not None and same_folder(ours):
            return None, port, ours
    if free is None:
        return None, first, None
    running = _this_copy_among(later)
    if running is not None:
        free[0].close()
        return None, *running
    return *free, None


def show_running_copy(port: int, info: dict) -> None:
    """Программа из этой папки уже запущена — показываем её, а не запускаем вторую."""
    url = f"http://{HOST}:{port}"
    print(f"  Программа уже работает в другом окне: {url}")
    print("  Открываю её в браузере. Это окно можно закрыть.")
    if not info.get("folder"):
        # Старая версия не сообщает свою папку: вдруг это копия для другого аккаунта
        print("  Это старая версия программы. Если вы запускали эту копию из другой папки —")
        print("  например, для второго аккаунта, — закройте окно старой программы и запустите эту снова.")
    log.info("порт %d: уже работает копия программы из этой папки (%s), вторую не запускаю", port,
             info.get("version") or "версия до 2.6.1")
    if os.getenv("YADISK_NO_BROWSER") != "1":
        try:
            import webbrowser
            webbrowser.open(url)
        except Exception:
            pass


def open_browser_when_ready(host: str, port: int):
    """Открывает браузер только когда сервер начал отвечать."""
    import http.client
    import webbrowser
    url = f"http://{host}:{port}"
    for _ in range(60):  # ждём до ~30 сек
        time.sleep(0.5)
        conn = None
        try:
            conn = http.client.HTTPConnection(host, port, timeout=1)
            conn.request("GET", "/api/hello")
            resp = conn.getresponse()
            if resp.status == 200:
                break
        except Exception:
            pass
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
    try:
        webbrowser.open(url)
    except Exception:
        pass
