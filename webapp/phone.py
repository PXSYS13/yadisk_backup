"""«Следить с телефона»: ход скачивания на телефоне в домашней сети — только посмотреть.

Сама программа отвечает лишь на этом компьютере (127.0.0.1), и так остаётся. Для телефона
открывается отдельный порт, на котором есть одна страница: процент, сколько скачано и сколько
осталось. Ни кнопок, ни имён файлов, ни папки, ни логина там нет. Адрес страницы содержит
длинный случайный ключ — без него на любой запрос приходит пустой ответ 404.

Выключено, пока человек не включит в «Настройках». Выключил — ключ стёрт, старая ссылка
не откроется больше никогда.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
import secrets
import socket
import threading
import time

from fastapi import APIRouter
from pydantic import BaseModel

import utils
from utils import IS_WINDOWS, files_text, hhmm
from webapp import config, paths, qr
from webapp.texts import ru_bytes, when_text

log = logging.getLogger("webui")
router = APIRouter()

KEY_ENV, PORT_ENV = "BACKUP_PHONE_KEY", "BACKUP_PHONE_PORT"
_KEY_RE = re.compile(r"[A-Za-z0-9_-]{20,64}")
# Все адреса компьютера: какой из них — домашняя сеть, заранее не узнать, и он меняется
BIND_HOST = "0.0.0.0"
FIRST_PORT, PORT_TRIES = 8021, 20
# Несколько телефонов сразу — один расчёт на всех
SNAPSHOT_SEC = 3.0
ICON_FILE = "icon-180.png"


# ── Что видно на телефоне ──

_LABELS = {"running": ("work", "Идёт скачивание"), "waiting": ("wait", "Ждём Яндекса"),
           "needs_action": ("err", "Нужно ваше действие"), "done": ("ok", "Готово"),
           "stopped": ("", "На паузе"), "idle": ("", "Скачивание не запущено")}


def _num(n) -> str:
    return f"{int(n or 0):,}".replace(",", "\u00a0")


def _percent(done: int, total: int) -> float | None:
    """100 — только когда готово всё: округление показывало бы «всё» раньше времени."""
    if total <= 0:
        return None
    if done >= total:
        return 100
    share = done * 100 / total
    return round(share, 1) if share < 1 else min(99, int(share))


def _duration(sec: float) -> str:
    sec = max(0, round(sec))
    days, hours, minutes = sec // 86400, sec % 86400 // 3600, sec % 3600 // 60
    if days:
        return f"{days} {utils.plural(days, 'день', 'дня', 'дней')}" + (f" {hours} ч" if hours else "")
    if hours:
        return f"{hours} ч" + (f" {minutes} мин" if minutes else "")
    return f"{minutes} мин" if minutes else "меньше минуты"


def _jobs(links: dict, upload: dict) -> list[dict]:
    """Что ещё делает программа: скачивание по ссылкам и загрузка в Безлимит — без имён."""
    out = []
    items = links.get("items") or []
    total = sum(int((i.get("files") or {}).get("total") or 0) for i in items)
    done = sum(int((i.get("files") or {}).get("done") or 0) for i in items)
    if links.get("running") and total:
        out.append({"name": "Скачивание по ссылкам", "percent": _percent(done, total),
                    "note": f"{_num(done)} из {files_text(total)}"})
    st = upload.get("stats") or {}
    media = int(st.get("media_files") or 0)
    if upload.get("running") and media:
        sent = sum(int(st.get(k) or 0) for k in ("uploaded", "skipped_remote", "skipped_dup_local"))
        out.append({"name": "Загрузка в Безлимит", "percent": _percent(sent, media),
                    "note": f"{_num(sent)} из {files_text(media)}"})
    return out


def build_view(status: dict, upload: dict, now: float) -> dict:
    """Страница телефона из /api/status. Сюда попадает только перечисленное здесь: числа и общие слова."""
    r = status.get("rescue") or {}
    sm = r.get("summary") or {}
    active = [s for s in (r.get("sources") or {}).values() if s.get("enabled")]
    state = r.get("state") or "idle"
    setup = (r.get("action") or {}).get("id") == "setup"
    preparing = state == "running" and bool(active) and all(s.get("state") in ("checking", "listing") for s in active)
    tone, label = _LABELS.get(state, _LABELS["idle"])
    retry = r.get("next_retry_at")
    etas = [s["eta_sec"] for s in active if s.get("eta_sec")]
    text = {
        "running": f"Осталось примерно {_duration(max(etas))}." if etas else "",
        "waiting": (f"Следующая попытка в {hhmm(retry)}. " if retry else "") +
        "Файлы не потеряны: они на серверах Яндекса, программа повторит сама.",
        "needs_action": "Подойдите к компьютеру: в программе написано, что сделать. Уже скачанное сохранено.",
        "done": f"Закончено {when_text(r['finished_at'], now)}." if r.get("finished_at") else "",
        "stopped": "Уже скачанное сохранено. Продолжить можно на компьютере.",
    }.get(state, "Запустить скачивание можно на компьютере.")
    title = str(r.get("headline") or label)
    if state == "needs_action":  # пока качается остальное, заголовок Главной — «Файлы скачиваются»
        title = str((r.get("action") or {}).get("title") or label)
    if setup:
        tone, label, title = "", "Нужна настройка", "Программа ещё не настроена"
        text = "Подключите Диск и выберите папку на компьютере."
    elif preparing:
        label, text = "Подготовка", "Программа получает у Яндекса список файлов."

    total, done = int(sm.get("selected_files") or 0), int(sm.get("downloaded_files") or 0)
    waiting, failed, left = (int(sm.get(k) or 0) for k in ("deferred_files", "failed_files", "left_files"))
    rows: list[dict] = []
    percent = None
    if preparing:
        found = sum(int(s.get("listing_found") or 0) for s in active)
        rows.append({"name": "Найдено файлов", "value": _num(found), "note": "список ещё собирается"})
    elif total and not setup and (done or state != "idle"):
        percent = _percent(done, total)
        rows.append({"name": "Скачано", "value": _num(done),
                     "note": f"{ru_bytes(sm.get('downloaded_bytes') or 0)}, всего {files_text(total)}"})
        recent = r.get("recent") or {}
        if state == "running" and recent.get("window_sec"):
            minutes = max(1, round(recent["window_sec"] / 60))
            rows.append({"name": f"За {minutes} мин", "value": f"+{_num(recent.get('done'))}", "note": "скачано"})
        if left:
            rows.append({"name": "В очереди", "value": _num(left), "note": "ждут своей очереди"})
        if waiting:
            rows.append({"name": "Ждут Яндекса", "value": _num(waiting), "note": "программа повторит сама"
                         if r.get("running") else "повторит после «Продолжить»"})
        if failed:
            rows.append({"name": "Не скачались", "value": _num(failed), "note": "повторить можно на компьютере"})
    space = r.get("space") or {}
    if space.get("short") and r.get("running"):
        rows.append({"name": "Свободно на диске", "value": ru_bytes(space.get("free") or 0),
                     "note": f"нужно ещё {ru_bytes(space.get('need') or 0)}"})
    return {"tone": tone, "label": label, "title": title, "text": text, "percent": percent,
            "busy": preparing, "waiting": _percent(waiting, total) or 0, "rows": rows,
            "jobs": _jobs(status.get("links") or {}, upload), "version": utils.APP_VERSION}


def _collect() -> dict:
    """Состояние программы сейчас — то же, что видит Главная."""
    from webapp.status import api_status

    upload: dict = {}
    try:
        from uploader.webapp import manager as up_mgr

        upload = up_mgr.manager.status_dict()
    except Exception as e:  # noqa: BLE001 — загрузчик не настроен или его база занята: страница обойдётся без него
        log.debug("страница телефона: состояние загрузки недоступно: %s", e)
    return build_view(api_status(), upload, time.time())


# ── Адреса компьютера в домашней сети ──

# Обычные адреса домашних роутеров и раздачи с телефона. Если компьютер в такой сети, система назовёт
# свой адрес в ней; UDP-«соединение» только выбирает маршрут — в сеть при этом ничего не уходит
_ROUTERS = ("192.168.0.1", "192.168.1.1", "192.168.31.1", "192.168.8.1", "192.168.100.1", "192.168.50.1",
            "192.168.88.1", "192.168.43.1", "172.20.10.1", "10.0.0.1", "8.8.8.8")


def _is_home(address: str) -> bool:
    try:
        ip = ipaddress.IPv4Address(address)
    except ValueError:
        return False
    return ip.is_private and not ip.is_loopback and not ip.is_link_local and not ip.is_unspecified


def lan_addresses() -> list[str]:
    """Адреса, по которым телефон может найти компьютер, самые вероятные — первыми."""
    found = []
    for router_ip in _ROUTERS:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect((router_ip, 9))
                found.append(s.getsockname()[0])
        except OSError:
            continue
    if IS_WINDOWS:  # остальные сетевые карты; в macOS и Linux имя компьютера бывает неизвестно и ищется долго
        try:
            found += [info[4][0] for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)]
        except OSError:
            pass
    # Адрес с .1 на конце обычно у виртуальных сетей (VirtualBox, WSL), 10.x — у VPN: телефону они не помогут
    return sorted((a for a in dict.fromkeys(found) if _is_home(a)),
                  key=lambda a: (a.endswith(".1"), not a.startswith("192.168.")))


# ── Сервер ──


class _App:
    """Крошечное веб-приложение: страница, её данные и значок. Всё остальное — пустой ответ 404."""

    def __init__(self, page: PhonePage, key: str):
        self._page = page
        base = f"/p/{key}"
        self._routes = {base: self._html, f"{base}/status": self._status, f"{base}/icon.png": self._icon}

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return
        status, headers, body = 404, [], b""
        client = (scope.get("client") or ("",))[0]
        if scope["method"] in ("GET", "HEAD") and (_is_home(client) or client == "127.0.0.1"):
            path = scope["path"].encode("utf-8", "replace")
            # Сравниваем со всеми адресами за одинаковое время: по задержке ответа ключ не подобрать
            hits = [make for url, make in self._routes.items() if secrets.compare_digest(path, url.encode())]
            if hits:
                try:
                    headers, body = await hits[0](client)
                    status = 200
                except Exception:  # noqa: BLE001 — телефону хватит «данных нет», причина — в журнале
                    log.exception("страница телефона: не удалось собрать ответ")
                    status = 503
        common = [(b"cache-control", b"no-store"), (b"x-content-type-options", b"nosniff"),
                  (b"referrer-policy", b"no-referrer"), (b"x-robots-tag", b"noindex"),
                  (b"content-length", str(len(body)).encode())]
        await send({"type": "http.response.start", "status": status, "headers": headers + common})
        await send({"type": "http.response.body", "body": b"" if scope["method"] == "HEAD" else body})

    async def _html(self, client: str):
        nonce = secrets.token_urlsafe(16)
        html = (paths.TEMPLATES_DIR / "phone.html").read_text(encoding="utf-8").replace("__NONCE__", nonce)
        csp = (f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; img-src 'self' data:; "
               "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
        return [(b"content-type", b"text/html; charset=utf-8"), (b"content-security-policy", csp.encode())], html.encode()

    async def _status(self, client: str):
        from starlette.concurrency import run_in_threadpool

        view = await run_in_threadpool(self._page.snapshot)
        self._page.seen(client)
        return [(b"content-type", b"application/json; charset=utf-8")], json.dumps(view, ensure_ascii=False).encode()

    async def _icon(self, client: str):
        return [(b"content-type", b"image/png")], (paths.TEMPLATES_DIR / "static" / ICON_FILE).read_bytes()


def _saved(name: str) -> str:
    with config.ENV_LOCK:
        config.get_config()  # перечитать .env
        return (os.getenv(name, "") or "").strip()


def _bind(preferred: int) -> tuple[socket.socket, int] | None:
    """Занимает порт для телефона: прежний, чтобы сохранённая на телефоне ссылка открывалась, иначе свободный."""
    wanted = [preferred] if 1024 <= preferred <= 65535 else []
    for port in wanted + [FIRST_PORT + i for i in range(PORT_TRIES)]:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            if IS_WINDOWS:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            else:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((BIND_HOST, port))
            return sock, port
        except OSError:
            sock.close()
    return None


class PhonePage:
    """Включает и выключает страницу; ключ и порт живут в .env и переживают перезапуск программы."""

    def __init__(self):
        self._lock = threading.RLock()
        self._server = None
        self._thread: threading.Thread | None = None
        self._key = ""
        self._port = 0
        self._error = ""
        self._seen_at: float | None = None
        self._view: tuple[float, dict] | None = None
        self._view_lock = threading.Lock()

    # ── Данные ──

    def snapshot(self) -> dict:
        with self._view_lock:
            if self._view is None or time.monotonic() - self._view[0] > SNAPSHOT_SEC:
                self._view = time.monotonic(), _collect()
            return self._view[1]

    def seen(self, client: str) -> None:
        """Страницу открыли с телефона — в «Настройках» видно, что ссылка работает."""
        if client != "127.0.0.1":
            self._seen_at = time.time()

    def brief(self) -> dict:
        """Для /api/status: без ссылки и ключа."""
        return {"on": self._server is not None, "seen_at": self._seen_at}

    def view(self) -> dict:
        """Для «Настроек»: ссылки и QR-коды к ним."""
        with self._lock:
            on, key, port = self._server is not None, self._key, self._port
            links = []
            for host in lan_addresses() if on else []:
                url = f"http://{host}:{port}/p/{key}"
                size, path = qr.svg_path(url)
                links.append({"host": host, "url": url, "size": size, "path": path})
            return {**self.brief(), "error": self._error, "links": links}

    # ── Включение ──

    def enable(self) -> None:
        with self._lock:
            if self._server is None:
                config.env_set_verified(KEY_ENV, secrets.token_urlsafe(16))
                self.start()

    def disable(self) -> None:
        self.stop()
        config.env_set_verified(KEY_ENV, "")

    def start(self) -> None:
        """Открывает страницу, если она включена. Ошибка — строкой в «Настройках», программе она не мешает."""
        import uvicorn

        with self._lock:
            key = _saved(KEY_ENV)
            if self._server is not None or not _KEY_RE.fullmatch(key):
                return
            port_text = _saved(PORT_ENV)
            bound = _bind(int(port_text) if port_text.isascii() and port_text.isdigit() else 0)
            if bound is None:
                self._error = "Не нашлось свободного порта для страницы. Закройте лишние программы и включите снова."
                log.warning("страница телефона: порты %d–%d заняты", FIRST_PORT, FIRST_PORT + PORT_TRIES - 1)
                return
            sock, port = bound
            if port_text != str(port):
                try:
                    config.env_set_verified(PORT_ENV, str(port))
                except Exception as e:  # noqa: BLE001 — порт просто не запомнится до следующего запуска
                    log.warning("страница телефона: порт не сохранился: %s", e)
            server = uvicorn.Server(uvicorn.Config(
                _App(self, key), http="h11", ws="none", lifespan="off", log_config=None, log_level="warning",
                access_log=False, proxy_headers=False, server_header=False, limit_concurrency=32, backlog=64,
                timeout_keep_alive=5, timeout_graceful_shutdown=1, h11_max_incomplete_event_size=8192))
            self._server, self._key, self._port, self._error, self._seen_at = server, key, port, "", None
            self._thread = threading.Thread(target=self._serve, args=(server, sock), name="phone-page", daemon=True)
            self._thread.start()
            log.info("страница для телефона включена, порт %d", port)

    def _serve(self, server, sock: socket.socket) -> None:
        try:
            server.run(sockets=[sock])
        except BaseException as e:  # noqa: BLE001 — uvicorn при сбое запуска выходит через SystemExit
            log.warning("страница телефона остановилась: %r", e)
            with self._lock:
                if self._server is server:
                    self._server = None
                    self._error = "Страница для телефона остановилась из-за ошибки. Выключите её и включите снова."
        finally:
            sock.close()

    def stop(self) -> None:
        with self._lock:
            server, thread = self._server, self._thread
            self._server = self._thread = None
            self._error = ""
        if server is not None:
            server.should_exit = True
            thread.join(4)
            log.info("страница для телефона выключена")


page = PhonePage()


class PhonePayload(BaseModel):
    enabled: bool


@router.get("/api/phone")
def api_phone():
    return page.view()


@router.post("/api/phone")
def api_phone_set(payload: PhonePayload):
    if payload.enabled:
        page.enable()
    else:
        page.disable()
    return page.view()
