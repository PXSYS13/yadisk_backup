"""Сводка «Режима спасения» для Главной: /api/status.rescue (schema 1).

Чистые функции от уже собранных данных: интерфейс не разбирает журналы, а читает
готовые состояние, заголовок, счётчики и признаки жизни. Их легко проверить тестом.
"""

from __future__ import annotations

import os
import re
import threading
import time
from collections import deque

from utils import files_text, hhmm, plural
from webapp.local_disk import LOW_FREE_BYTES
from webapp.tasks import SLOT_DISK, SLOT_UNLIM_COLLECT, UNLIM_SLOT_PREFIX
from webapp.texts import ru_bytes

RESCUE_SCHEMA = 1

# Действия, которых ждёт программа от человека (id → тексты; кнопку рисует интерфейс)
RESCUE_ACTIONS = {
    "setup": ("Сохраните свои файлы с Яндекс.Диска на компьютер",
              "Один раз дайте программе доступ к Диску и выберите папку — это 3–5 минут.",
              "Начать настройку"),
    "token": ("Яндекс перестал принимать ключ доступа к Диску",
              "Получите новый ключ — это минута. Скачанное не пропадёт, Безлимит продолжает качаться.",
              "Получить новый ключ"),
    "cookies": ("Нужно обновить доступ к Безлимиту",
                "Яндекс завершил вход, которым пользуется программа. Откройте disk.yandex.ru и "
                "скопируйте данные входа заново, как при настройке.",
                "Обновить доступ"),
    "free_space": ("На диске закончилось место",
                   "Освободите место или выберите папку на другом диске — продолжим с того же места.",
                   "Я освободил место — продолжить"),
    "send_logs": ("Что-то пошло не так",
                  "Скачайте отчёт для поддержки и пришлите его в Telegram — в нём нет ключа и паролей.",
                  "Скачать отчёт"),
    "overdraft": ("Диск переполнен — Яндекс закрыл программам доступ к нему",
                  "Так бывает, когда закончилась подписка на место. Скачивать файлы Яндекс разрешает "
                  "44 дня после переполнения, потом блокирует Диск. Продлите подписку хотя бы на месяц — "
                  "программа продолжит с того же места. Новый ключ доступа не поможет.",
                  "Я продлил подписку — продолжить"),
    "folders": ("Выбранных папок больше нет на Диске",
                "Их переименовали, перенесли или удалили. Выберите папки заново в «Настройках» — "
                "уже скачанное не пропадёт.",
                "Выбрать папки"),
}
# Ключ к Диску отклонён, а Безлимит не подключён или уже не качается — не обещаем, что он продолжает
TOKEN_ALONE_TEXT = "Получите новый ключ — это минута. Скачанное не пропадёт."
BUSY_STATES = ("checking", "listing", "downloading", "waiting")
# Причина ожидания, когда state.db уже качает консоль (main.py download, строка already_running)
OTHER_WINDOW = "Файлы с Диска уже скачивает другое окно программы"

# Спокойные пояснения: ничего делать не нужно
RESCUE_NOTICES = {
    "storage_down": ("Часть файлов лежит на серверах Яндекса, которые сейчас не отвечают",
                     "Они не потеряны: программа повторяет их сама. Не удаляйте эти файлы с Диска и "
                     "не нажимайте в приложении Яндекса «Освободить место»."),
    "rate_limit": ("Яндекс просит обращаться реже",
                   "Программа делает паузы и продолжает сама. Ничего делать не нужно."),
    "server_50x": ("Яндекс отвечает с перебоями",
                   "Программа повторяет запросы сама. Ничего делать не нужно."),
    "timeout": ("Яндекс отвечает медленно",
                "Программа подождёт и повторит. Ничего делать не нужно."),
    "bulk_disabled": ("Яндекс сейчас отказывает в скачивании части файлов",
                      "Программа ждёт с паузами и продолжит сама."),
}
# Скачивание стоит: «повторяет сама» было бы неправдой — повторять некому
STORAGE_DOWN_PAUSED = ("Они не потеряны: программа повторит их, когда вы продолжите скачивание. Не удаляйте "
                       "эти файлы с Диска и не нажимайте в приложении Яндекса «Освободить место».")
OF_SOURCE = {"disk": "Диска", "unlim": "Безлимита"}


def damaged_notice(names: list[str]) -> dict:
    """Базу источника не прочитать: файл повреждён. Кнопка, которая это лечит, есть в «Настройках»."""
    many = len(names) > 1
    title = f"{'Списки' if many else 'Список'} файлов {' и '.join(OF_SOURCE[n] for n in names)} " \
            f"{'повреждены' if many else 'повреждён'}"
    buttons = " и ".join(f"«Забыть список файлов {OF_SOURCE[n]}»" for n in names)
    return {"kind": "db_damaged", "title": title,
            "text": f"Так бывает, если компьютер выключился во время записи. Скачанные файлы на месте. Откройте "
                    f"«Настройки» → «Если что-то пошло не так» и нажмите {buttons}: программа соберёт список "
                    f"заново и не будет качать то, что уже лежит в папке."}


def nested_text(count: int, shown: str = "") -> str:
    """Папки внутри Безлимита: Яндекс показывает их списком, а файлы внутри программа не берёт."""
    return (f"В Безлимите есть {count} {plural(count, 'папка', 'папки', 'папок')}{shown}. Файлы внутри "
            f"{'неё' if count == 1 else 'них'} программа пока не скачивает")


class ProgressMeter:
    """Сколько файлов обработано за последние минуты — чтобы было видно, что программа жива.

    Замер — при каждом опросе /api/status: «проверено» = скачано + ждут Яндекса +
    не скачались. Скачанные почти никогда не убывают, а отложенные при повторе
    уходят обратно в работу — поэтому приросты не бывают меньше нуля.
    """

    WINDOW_SEC = 300
    MIN_SPAN_SEC = 20

    def __init__(self):
        self._lock = threading.Lock()
        self._samples: dict[str, deque] = {}

    def sample(self, name: str, checked: int, done: int, now: float | None = None) -> dict | None:
        now = time.time() if now is None else now
        with self._lock:
            q = self._samples.setdefault(name, deque())
            q.append((now, checked, done))
            while len(q) > 1 and now - q[0][0] > self.WINDOW_SEC:
                q.popleft()
            t0, c0, d0 = q[0]
        span = now - t0
        if span < self.MIN_SPAN_SEC:
            return None
        return {"window_sec": round(span), "checked": max(0, checked - c0), "done": max(0, done - d0)}

    def reset(self) -> None:
        with self._lock:
            self._samples.clear()


progress_meter = ProgressMeter()
_FOUND_RE = re.compile(r"Найдено[^:\n]*:\s*(\d+)")


def listing_found(task: dict | None) -> int | None:
    """Сколько файлов уже нашёл сбор списка — по последней строке «Найдено: N»."""
    for line in reversed((task or {}).get("log_tail") or []):
        m = _FOUND_RE.search(line)
        if m:
            return int(m.group(1))
    return None


def source_live(name: str, tasks: dict, branch_state: str | None, rate: dict | None) -> dict:
    """Признаки жизни источника: когда его задачи последний раз что-то писали и т. п."""
    if name == "disk":
        snaps = [tasks.get(SLOT_DISK)]
        listing = tasks.get(SLOT_DISK)
    else:
        snaps = [t for slot, t in tasks.items() if slot.startswith(UNLIM_SLOT_PREFIX)]
        listing = tasks.get(SLOT_UNLIM_COLLECT)
    snaps = [t for t in snaps if t]
    last = max((t.get("last_line_at") or 0 for t in snaps), default=0)
    return {
        "last_activity_at": last or None,
        "tasks_running": sum(1 for t in snaps if t.get("running")),
        "listing_found": listing_found(listing) if branch_state == "listing" else None,
        "recent": rate,
    }


# Запуск прошёл без этой части: доступа к ней не было, а теперь её подключили
CONNECTED_TEXT = {"disk": "Диск подключён — можно продолжать", "unlim": "Безлимит подключён — можно продолжать"}
RENEWED_TEXT = {"token": "Ключ обновлён — можно продолжать",
                "cookies": "Доступ к Безлимиту обновлён — можно продолжать",
                "overdraft": "Яндекс снова пускает программу к Диску — можно продолжать"}


def access_renewed(action: str, branch: dict | None, token: dict, cookies: dict) -> bool:
    """Доступ, на котором остановился запуск, уже заменён рабочим.

    Ключ к Диску проверяется у Яндекса при каждом опросе. Данные входа для Безлимита
    Яндекс проверяет при сохранении, а здесь видно только файл: годятся те, что
    сохранены позже отказа. Без этого человек сохранял новый вход, а Главная всё так же
    просила «Обновить доступ» — и вела в Настройки по кругу.
    """
    if action in ("token", "overdraft"):
        # Подписку продлили — Яндекс снова принимает тот же ключ
        return bool(token.get("ok"))
    if action == "cookies":
        since = float((branch or {}).get("state_since") or 0)
        return bool(cookies.get("ok")) and float(cookies.get("saved_at") or 0) > since
    return False


def _size_text(n: float) -> str:
    """«130 ГБ», «10 ГБ», «113,5 ГБ» — без лишнего «,0» и без переноса между числом и «ГБ»."""
    return ru_bytes(n).replace(",0 ", " ").replace(" ", " ")


def overdraft_text(token: dict, text: str) -> str:
    """Пояснение к переполненному Диску с цифрами места, если Яндекс их сообщил."""
    used, total = token.get("used"), token.get("total")
    if not (used and total):
        return text
    return f"Файлы занимают {_size_text(used)}, а на Диске есть {_size_text(total)}. {text}"


def _all_saved(src: dict) -> bool:
    """Всё, что известно о Диске, уже скачано: ждать от Яндекса нечего."""
    f = src["files"]
    return bool(f["done"]) and not (f["pending"] or f["in_progress"] or f["deferred"] or f["failed"])


def waits_for_person(branch: dict | None) -> bool:
    """Запуск остановился на этой части и ждёт человека: новый ключ, место, папки или отчёт."""
    return bool(branch) and branch.get("state") in ("needs_action", "error")


def db_checked_done(db: dict) -> tuple[int, int]:
    """(проверено, скачано) по db_stats: проверено = скачано + ждут Яндекса + не скачались."""
    excluded = int(db.get("category_skipped") or 0)
    done = int(db.get("downloaded") or 0) + max(0, int(db.get("skipped") or 0) - excluded)
    return done + int(db.get("deferred") or 0) + int(db.get("failed") or 0), done


def source_block(name: str, db: dict, branch: dict | None, configured: bool, folder: str,
                 local: dict | None, window_sec: float | None, live: dict | None = None,
                 now: float | None = None) -> dict:
    db = db or {}
    live = live or {}
    # «За последние N минут» — не дольше, чем идёт текущий этап: иначе сразу после
    # сбора списка вышло бы «за 5 минут новых файлов нет»
    recent = live.get("recent")
    since = (branch or {}).get("state_since")
    if recent and since is not None and now is not None:
        span = min(float(recent.get("window_sec") or 0), now - since)
        recent = dict(recent, window_sec=round(span)) if span >= ProgressMeter.MIN_SPAN_SEC else None
    total = int(db.get("total") or 0)
    excluded = int(db.get("category_skipped") or 0)
    deferred = int(db.get("deferred") or 0)
    pending_all = int(db.get("pending") or 0)
    files = {
        "total": total,
        "selected": max(0, total - excluded),
        "done": int(db.get("downloaded") or 0) + max(0, int(db.get("skipped") or 0) - excluded),
        "pending": max(0, pending_all - deferred),
        "in_progress": int(db.get("in_progress") or 0),
        "deferred": deferred,
        "failed": int(db.get("failed") or 0),
        "excluded": excluded,
        "preview_only": int(db.get("previews") or 0),
    }
    bytes_ = {
        "total": int(db.get("bytes_total") or 0),
        "selected": int(db.get("bytes_selected_total") or 0),
        "done": int(db.get("bytes_done") or 0),
        "pending": max(0, int(db.get("bytes_pending") or 0) - int(db.get("bytes_deferred") or 0)),
        "in_progress": int(db.get("bytes_in_progress") or 0),
        "deferred": int(db.get("bytes_deferred") or 0),
        "failed": int(db.get("bytes_failed") or 0),
        "excluded": int(db.get("category_skipped_bytes") or 0),
    }
    # Скорость и «осталось» — только по честной выборке: первые минуты Диск качает
    # крошечные файлы (очередь идёт от маленьких к большим), и прогноз был бы бредом
    speed = None
    # Делим на время от первого файла этих 10 минут, а не от запуска: после «Остановить» → «Продолжить»
    # в них входит скачанное до паузы, а после долгого сбора списка — только минуты скачивания
    now = time.time() if now is None else now
    span = min(600.0, now - (db.get("first_10m_at") or now - window_sec)) if window_sec else 0
    if span >= 120 and (db.get("bytes_10m") or 0) >= 20 * 1024 * 1024:
        speed = float(db["bytes_10m"]) / span
    left = bytes_["pending"] + bytes_["in_progress"]
    eta = (left / speed) if speed and left else None
    if eta is not None and eta > 14 * 86400:
        eta = None
    branch = branch or {}
    state = branch.get("state") or ("idle" if configured else "off")
    if state == "off" and configured:
        state = "idle"
    return {
        "configured": configured,
        "enabled": configured and branch.get("state") != "off",
        "state": state,
        "activity": branch.get("activity") or "",
        "reason": branch.get("reason") or "",
        "action": branch.get("action"),
        "round": branch.get("round") or 0,
        "next_retry_at": branch.get("next_retry_at"),
        "wait_kind": branch.get("wait_kind"),
        "last_exit": branch.get("last_exit"),
        "files": files,
        "bytes": bytes_,
        "storage_hosts_down": int(db.get("deferred_hosts") or 0),
        "speed_bps": speed,
        "eta_sec": eta,
        # size_partial — папку не успели обойти целиком: в ней больше, чем size_bytes
        "folder": {"path": folder, "size_bytes": int((local or {}).get("bytes") or 0),
                   "size_partial": bool((local or {}).get("partial"))},
        # Признаки жизни: последние скачанные файлы, отклик задач, прирост за минуты
        "recent_files": [
            {"name": str(r.get("path") or "").replace("\\", "/").rsplit("/", 1)[-1],
             "size": int(r.get("size") or 0), "at": r.get("at")}
            for r in (db.get("recent") or []) if r.get("status") == "downloaded"][:5],
        "last_activity_at": live.get("last_activity_at"),
        "tasks_running": int(live.get("tasks_running") or 0),
        "listing_found": live.get("listing_found"),
        "recent": recent,
        # Когда собран список: на карточке «Список файлов собран в 14:05 · Обновить список»
        "listed_at": db.get("listed_at"),
        # Последний сбор не дошёл до конца: в списке не все файлы, программа соберёт его ещё раз
        "list_incomplete": bool(branch.get("list_partial")),
        # Папки внутри Безлимита, файлы которых программа не скачивает (сколько их)
        "nested_folders": int(db.get("nested_folders") or 0),
    }


def need_bytes(blocks) -> int:
    """Сколько ещё ляжет на диск: очередь, начатое, ждущее Яндекса и упавшее."""
    return sum(s["bytes"][k] for s in blocks if s["enabled"] for k in ("pending", "in_progress", "deferred", "failed"))


def _resolve_screen_state(running: bool, started: float | None, rescue_st: dict, active: list[dict]) -> str:
    """Общее состояние главного экрана: idle | running | waiting | needs_action | done | stopped."""
    branch_states = {s["state"] for s in active}
    if running:
        if "needs_action" in branch_states or "error" in branch_states:
            return "needs_action"
        if branch_states and branch_states <= {"waiting", "done", "off"} and "waiting" in branch_states:
            return "waiting"
        return "running"
    if not started:
        return "idle"
    return {"done": "done", "failed": "needs_action", "stopped": "stopped"}.get(rescue_st.get("state"), "idle")


def _resolve_action(
    state: str,
    running: bool,
    sources: dict[str, dict],
    branches: dict,
    token: dict,
    cookies: dict,
    free_space: dict | None,
    disk_on: bool,
    unlim_on: bool,
    disk_selected: bool,
) -> tuple[str, dict | None, str]:
    """Определяет действие от пользователя (setup/token/cookies/overdraft/free_space/folders/send_logs)."""
    action_id, action_source = None, None
    key_renewed = ""  # «… обновлён — можно продолжать», когда отклонённый доступ уже заменили
    for name in ("disk", "unlim"):
        a = sources[name].get("action")
        if a and sources[name]["state"] in ("needs_action", "error"):
            if not running and access_renewed(a, branches.get(name), token, cookies):
                # Запуск закончился на отклонённом ключе или входе, а человек уже ввёл новый: дальше —
                # «Продолжить», а не снова «Обновить доступ» по кругу
                key_renewed = RENEWED_TEXT[a]
                sources[name].update(state="stopped", action=None, reason=key_renewed)
                continue
            action_id, action_source = a, name
            break
    if (action_id is None and not running and not key_renewed and token.get("overdraft") and state != "done"
            and disk_selected and not _all_saved(sources["disk"])):
        # Диск переполнен ещё до запуска (или после паузы): объяснить сразу, а не после сбора списка
        action_id, action_source, state = "overdraft", "disk", "needs_action"
    if action_id is None and state == "needs_action":
        if key_renewed:
            state = "stopped"
        else:
            action_id, action_source = "send_logs", "all"
    # Первая настройка — только когда не подключено ничего: часть, на которой запуск
    # остановился, считается подключённой, и её действие не заменяется рассказом о настройке
    if not running and not (disk_on or unlim_on):
        action_id, action_source = "setup", "all"
    action = None
    if action_id in RESCUE_ACTIONS:
        title, text, button = RESCUE_ACTIONS[action_id]
        variant = None
        if action_id == "token" and not (running and sources["unlim"]["state"] in BUSY_STATES):
            text = TOKEN_ALONE_TEXT
        if action_id == "overdraft":
            text = overdraft_text(token, text)
        if action_id == "free_space":
            free = (free_space or {}).get("free")
            if free is not None and (free < LOW_FREE_BYTES or need_bytes(sources.values()) > free):
                text = f"Свободно {ru_bytes(free)}. {text}"
            else:
                # Место есть — значит, папка недоступна: диск отключён, путь неверный или нет прав
                variant = "folder"
                title = "Не получается записать файлы в папку"
                text = ("Проверьте, что диск с папкой подключён и папка доступна, или выберите другую "
                        "папку — продолжим с того же места.")
                button = "Попробовать снова"
        action = {"id": action_id, "source": action_source, "title": title, "text": text, "button": button,
                  "variant": variant}
    return state, action, key_renewed


def auto_new_files(rescue_st: dict, disk_db: dict, unlim_db: dict) -> int:
    """Сколько новых файлов скачала автоматическая проверка (0 — запуск начал человек)."""
    if not rescue_st.get("auto"):
        return 0
    done = sum(int((db or {}).get("downloaded") or 0) for db in (disk_db, unlim_db))
    return max(0, done - int(rescue_st.get("auto_base") or 0))


def _nothing_to_download(total: int, forgotten: int, unlim_left: int) -> tuple[str, str]:
    """Запуск закончился, а скачивать нечего: всё снял выбор человека или Яндекс отдал пустой список."""
    if total:
        back = " Забытые файлы можно вернуть в «Подробнее» → «Не выбраны»." if forgotten else ""
        return (
            "По вашему выбору скачивать нечего",
            f"В списке {files_text(total)}, но ваш выбор не включает ни одного. Типы файлов и папки "
            f"отмечаются в «Настройках» → «Что скачивать».{back}",
        )
    if unlim_left:
        return (
            f"На Диске файлов нет. В Безлимите ещё {ru_bytes(unlim_left)}",
            "Фото и видео из Безлимита пока не скачаны: подключите его, и программа сохранит их.",
        )
    return (
        "Файлов для скачивания не нашлось",
        "Яндекс вернул пустой список. Если файлы у вас там есть, обновите доступ в «Настройках», а потом нажмите "
        "«Проверить новые файлы».",
    )


def _resolve_headline(
    state: str,
    running: bool,
    action: dict | None,
    key_renewed: str,
    sources: dict[str, dict],
    active: list[dict],
    totals: dict[str, int],
    done_bytes: int,
    download_dir: str,
    next_retry: float | None,
    complete: bool,
    unlim_left: int = 0,
    auto: bool = False,
) -> tuple[str, str]:
    """Заголовок и подзаголовок главного экрана по состоянию и действию."""
    if action and action["id"] == "setup":
        return action["title"], action["text"]
    if state == "idle":
        what = [n for n, s in (("Диск", sources["disk"]), ("Безлимит", sources["unlim"])) if s["configured"]]
        return "Всё готово к скачиванию", f"Скачаем {' и '.join(what) or 'ваши файлы'} в папку {download_dir}"
    if state == "running" and auto and active and all(s["state"] in ("checking", "listing") for s in active):
        return (
            "Проверка новых файлов",
            "Программа получает у Яндекса свежий список и докачает то, чего ещё нет в вашей папке. "
            "Ничего делать не нужно.",
        )
    if state == "running" and active and all(s["state"] in ("checking", "listing") for s in active):
        # Большой Диск Яндекс перечисляет долго: люди видели «минута-две» и думали, что программа зависла
        return (
            "Готовлюсь к скачиванию",
            "Проверяю доступ и получаю у Яндекса список ваших файлов. Обычно это несколько минут, "
            "а если файлов сотни тысяч — до часа. Счётчик показывает, сколько уже найдено.",
        )
    if state == "running":
        return (
            "Скачиваем ваши файлы",
            "Ничего делать не нужно: программа сама скачивает файлы и повторяет те, что Яндекс "
            "пока не отдаёт. Только не закрывайте окно программы.",
        )
    if state == "waiting" and OTHER_WINDOW in {s.get("reason") for s in active}:
        return (
            OTHER_WINDOW,
            f"Здесь программа попробует снова в {hhmm(next_retry)}. Чтобы не ждать, остановите скачивание "
            "в том окне и нажмите «Попробовать сейчас».",
        )
    waits = {s.get("wait_kind") for s in active if s["state"] == "waiting"}
    if state == "waiting" and "crash" in waits:
        return (
            "Скачивание прервалось — пробую ещё раз",
            f"Программа запустит скачивание снова в {hhmm(next_retry)}. Уже скачанное сохранено. "
            "Если это повторится, она попросит прислать отчёт для поддержки.",
        )
    if state == "waiting" and waits == {"list"}:
        return (
            "Список файлов пока собран не весь",
            f"Всё, что в нём есть, уже скачано. Яндекс не отдал список до конца — программа соберёт его снова "
            f"в {hhmm(next_retry)}. Оставьте её открытой.",
        )
    if state == "waiting" and "outage" in waits and waits <= {"outage", "list"}:
        return (
            "Яндекс сейчас не отвечает",
            f"Программа попробует снова в {hhmm(next_retry)}. Уже скачанное сохранено — "
            "оставьте программу открытой.",
        )
    if state == "waiting":
        previews = (f" Для {files_text(totals['preview_only'])} уже сохранены превью — уменьшенные копии."
                    if totals["preview_only"] else "")
        return (
            "Всё, что Яндекс отдаёт сейчас, уже скачано",
            f"Ждут Яндекса: {files_text(totals['deferred'])}. Следующая попытка в {hhmm(next_retry)}."
            f"{previews} Оставьте программу открытой.",
        )
    if state == "needs_action" and action and running:
        # Действие — в баннере над карточкой; здесь — что продолжает качаться
        return (
            "Скачиваем ваши файлы",
            "Часть файлов ждёт вашего действия — оно описано выше. Остальное продолжает качаться.",
        )
    if state == "needs_action" and action:
        return action["title"], action["text"]
    if state == "done" and not totals["selected"]:
        return _nothing_to_download(totals["total"], totals["forgotten"], unlim_left)
    if state == "done":
        if complete and unlim_left:
            return (
                f"Диск сохранён. В Безлимите ещё {ru_bytes(unlim_left)}",
                f"{files_text(totals['done'])}, {ru_bytes(done_bytes)} — в папке {download_dir}. Фото и видео из "
                "Безлимита пока не скачаны: подключите его, и программа сохранит и их.",
            )
        if complete:
            return (
                "Готово! Все ваши файлы сохранены",
                f"{files_text(totals['done'])}, {ru_bytes(done_bytes)} — в папке {download_dir}",
            )
        nested = sum(s["nested_folders"] for s in active)
        text = f"Сохранено {files_text(totals['done'])}."
        if totals["failed"] or totals["deferred"] or not nested:
            text += f" Не скачались: {files_text(totals['failed'])}"
            text += f", ждут Яндекса: {files_text(totals['deferred'])}" if totals["deferred"] else ""
        if nested:
            text = f"{text.rstrip('.')}. {nested_text(nested)}"
        return "Скачано почти всё", text
    if state == "stopped" and key_renewed:
        return (
            key_renewed,
            "Нажмите «Продолжить»: программа докачает остальное с того же места. Уже скачанное сохранено.",
        )
    if state == "stopped":
        return (
            "Скачивание на паузе",
            "Уже скачанное сохранено. «Продолжить» докачает остальное без повторов.",
        )
    return "Скачиваем ваши файлы", ""


def _build_summary(
    active: list[dict],
    sources: dict[str, dict],
    totals: dict[str, int],
    done_bytes: int,
    complete: bool,
    token: dict,
    unlim_left: int = 0,
) -> dict:
    """Сводка счётчиков для /api/status.rescue.summary."""
    return {
        "complete": complete,
        "selected_files": totals["selected"],
        "left_files": totals["pending"] + totals["in_progress"],
        "selected_bytes": sum(s["bytes"]["selected"] or s["bytes"]["total"] for s in active),
        "downloaded_files": totals["done"],
        "downloaded_bytes": done_bytes,
        "deferred_files": totals["deferred"],
        "failed_files": totals["failed"],
        "preview_only_files": totals["preview_only"],
        "skipped_sources": [n for n, s in sources.items() if not s["configured"]],
        "photo_unlim_bytes": int((token.get("account") or {}).get("photo_unlim") or 0),
        # Безлимит выбран, но не подключён, а в нём лежат фото: «все файлы сохранены» было бы неправдой
        "unlim_left_bytes": unlim_left,
    }


def build_rescue_status(rescue_st: dict, disk_db: dict, unlim_db: dict, token: dict, cookies: dict,
                        cfg: dict, diag: dict | None = None, free_space: dict | None = None,
                        disk_local: dict | None = None, unlim_local: dict | None = None,
                        now: float | None = None, live: dict | None = None,
                        disk_folders: dict | None = None, disk_selected: bool = True,
                        unlim_selected: bool = True) -> dict:
    """Всё, что нужно главному экрану, одним объектом: без разбора логов во фронтенде.

    Чистая функция от уже собранных данных — её легко проверить тестом. live —
    признаки жизни по источникам (см. source_live), их собирает /api/status.
    disk_folders — сводка disk_folders_summary: сколько папок Диска скачано целиком.
    disk_selected — Диск выбран в «Настройках» (иначе его переполнение главную не занимает).
    """
    now = time.time() if now is None else now
    live = live or {}
    branches = rescue_st.get("branches") or {}
    running = bool(rescue_st.get("running"))
    started = rescue_st.get("started_at")
    window = (now - started) if (running and started) else None
    download_dir = cfg.get("download_dir", "")
    disk_branch = branches.get("disk") if started else None
    unlim_branch = branches.get("unlim") if started else None
    # Часть подключена, если доступ к ней работает — или если запуск остановился на ней и ждёт
    # человека. Яндекс перестал принимать ключ: проверка ключа больше не проходит, но скачанное
    # Диском никуда не делось, а кнопку «Получить новый ключ» даёт действие этой части
    disk_on = (bool(token.get("ok") or token.get("unreachable") or token.get("overdraft"))
               or waits_for_person(disk_branch))
    unlim_on = bool(cookies.get("ok")) or waits_for_person(unlim_branch)
    sources = {
        "disk": source_block("disk", disk_db, disk_branch, disk_on, download_dir, disk_local, window,
                             live.get("disk"), now),
        "unlim": source_block("unlim", unlim_db, unlim_branch, unlim_on,
                              os.path.join(download_dir, "_unlim") if download_dir else "",
                              unlim_local, window, live.get("unlim"), now),
    }
    sources["disk"]["folders"] = ({"total": int(disk_folders.get("total") or 0),
                                   "complete": int(disk_folders.get("complete") or 0)} if disk_folders else None)
    active = [s for s in sources.values() if s["enabled"]]

    state = _resolve_screen_state(running, started, rescue_st, active)
    state, action, key_renewed = _resolve_action(
        state, running, sources, branches, token, cookies, free_space, disk_on, unlim_on, disk_selected,
    )

    # Запуск закончился, а в очереди снова есть файлы: их вернула проверка или «Вернуть» в списке, либо в
    # «Настройках» выбрали больше. «Готово: все файлы сохранены» было бы неправдой — показываем «Продолжить»
    if state == "done":
        for src in active:
            if src["state"] == "done" and (src["files"]["pending"] or src["files"]["in_progress"]):
                src["state"], state = "stopped", "stopped"

    # Запуск закончился без части, которую просили скачать: доступа к ней не было, а теперь он есть
    selected = {"disk": disk_selected, "unlim": unlim_selected}
    connected = [n for n in rescue_st.get("left_out") or [] if selected[n] and sources[n]["configured"]]
    if state == "done" and connected:
        state, key_renewed = "stopped", CONNECTED_TEXT[connected[0]]

    # Базу не прочитать: цифры по ней — нули, и «всё сохранено» или «файлов не нашлось» было бы неправдой
    dbs = {"disk": disk_db or {}, "unlim": unlim_db or {}}
    unreadable = any(dbs[n].get("error") for n in dbs if sources[n]["enabled"])
    if state == "done" and unreadable:
        state = "stopped"

    # Спокойное пояснение
    notice = None
    damaged = [n for n in dbs if dbs[n].get("damaged")]
    if damaged:
        notice = damaged_notice(damaged)
    elif not action:
        kind = "storage_down" if any(s["files"]["deferred"] for s in active) else (diag or {}).get("kind")
        if kind in RESCUE_NOTICES and (running or kind == "storage_down"):
            title, text = RESCUE_NOTICES[kind]
            if not running:
                text = STORAGE_DOWN_PAUSED
            notice = {"kind": kind, "title": title, "text": text}

    totals = {k: sum(s["files"][k] for s in active) for k in
              ("total", "selected", "done", "pending", "in_progress", "deferred", "failed", "preview_only")}
    totals["forgotten"] = sum(int(dbs[n].get("user_skipped") or 0) for n in dbs if sources[n]["enabled"])
    done_bytes = sum(s["bytes"]["done"] for s in active)
    next_retry = rescue_st.get("next_retry_at")
    complete = (bool(totals["selected"]) and not connected and not unreadable
                and not (totals["pending"] or totals["in_progress"] or totals["deferred"] or totals["failed"])
                and not any(s["list_incomplete"] or s["nested_folders"] for s in active))
    unlim_left = (int((token.get("account") or {}).get("photo_unlim") or 0)
                  if unlim_selected and not sources["unlim"]["configured"] else 0)
    run_dir = rescue_st.get("download_dir") or download_dir
    headline, subline = _resolve_headline(
        state, running, action, key_renewed, sources, active, totals, done_bytes,
        run_dir if state == "done" else download_dir, next_retry, complete, unlim_left,
        auto=bool(rescue_st.get("auto")),
    )
    if state == "done" and run_dir != download_dir:
        subline += f". Теперь выбрана папка {download_dir} — в неё лягут только новые файлы"

    windows = [s["recent"] for s in active if s.get("recent")]
    recent = ({"window_sec": max(w["window_sec"] for w in windows),
               "checked": sum(w["checked"] for w in windows),
               "done": sum(w["done"] for w in windows)} if windows else None)

    # Хватит ли места: всё, что ещё не скачано (и то, что ждёт Яндекса), против свободного
    free_bytes = (free_space or {}).get("free")
    need = need_bytes(active)
    space = {"free": free_bytes, "need": need, "short": free_bytes is not None and need > free_bytes,
             "fs": (free_space or {}).get("fs"), "fat": bool((free_space or {}).get("fat"))}

    return {
        "schema": RESCUE_SCHEMA,
        "state": state,
        "running": running,
        "now": now,
        "headline": headline,
        "subline": subline,
        "started_at": started,
        "finished_at": None if running else rescue_st.get("finished_at"),
        "next_retry_at": next_retry,
        "can_retry_now": any(s["state"] == "waiting" for s in active),
        "action": action,
        "notice": notice,
        "space": space,
        "sources": sources,
        # Лента «Что происходит» — новые сверху; признаки жизни — по всем источникам. До запуска в ней
        # бывает одна строка: почему не получилось продолжить скачивание после перезапуска
        "events": list(reversed(rescue_st.get("events") or []))[:12],
        "last_activity_at": max((s.get("last_activity_at") or 0 for s in active), default=0) or None,
        "recent": recent,
        "summary": _build_summary(active, sources, totals, done_bytes, complete, token, unlim_left),
        # Запуск начала автоматическая проверка, а не человек; auto_new — сколько файлов она докачала
        "auto": bool(rescue_st.get("auto")),
        "auto_new": auto_new_files(rescue_st, disk_db, unlim_db),
    }
